"""
PsexecWorker - Windows remote execution via Microsoft Sysinternals PsExec.

This module implements the PsexecWorker class for executing HEC-RAS on remote
Windows machines using PsExec over network shares.

IMPLEMENTATION STATUS: ✓ FULLY IMPLEMENTED
"""

import subprocess
import shutil
import time
import uuid
import urllib.request
import zipfile
from copy import copy
from dataclasses import dataclass, field
from numbers import Integral, Real
from pathlib import Path, PureWindowsPath
from typing import Dict

from .RasWorker import RasWorker
from .Utils import (
    authenticate_network_share,
    clear_worker_plan_hdf_artifacts,
    convert_unc_to_local_path,
    copy_geometry_outputs_back,
)
from ..LoggingConfig import get_logger
from ..ExecutionArtifacts import (
    finalize_plan_execution_artifacts,
    get_plan_result_artifact_paths,
    infer_execution_result_format,
)
from ..RasCurrency import RasCurrency
from ..RasPlan import RasPlan
from ..RasPrj import _matching_copied_prj_file
from ..RasUtils import RasUtils
from .._single_plan_project import (
    SinglePlanProjectError,
    SinglePlanProjectTransaction,
    filter_project_declaration,
    single_plan_project_required,
)
from ..geom import GeomPreprocessor
from ..fast_hdf import release_native_sessions

logger = get_logger(__name__)


@dataclass
class PsexecWorker(RasWorker):
    """
    PsExec-based Windows remote execution worker.

    Uses Microsoft Sysinternals PsExec to execute HEC-RAS on remote Windows machines
    via network share deployment.

    IMPLEMENTATION STATUS: ✓ FULLY IMPLEMENTED

    Attributes:
        share_path: UNC path to accessible network share (e.g., \\\\hostname\\RasRemote)
        worker_folder: Local path on remote machine that corresponds to share_path.
                      This is the actual folder path on the remote machine's filesystem.
                      Example: If share_path is \\\\hostname\\RasRemote and the share points
                      to C:\\RasRemote on the remote machine, set worker_folder="C:\\RasRemote".
                      If not specified, defaults to "C:\\{share_name}" (e.g., C:\\RasRemote).
        credentials: Dict with 'username' and 'password' for remote authentication.
                    OPTIONAL for trusted networks. When omitted (empty dict or None),
                    PsExec uses the current user's Windows authentication, which:
                    - Works on domain-joined machines with proper trust
                    - Avoids the "secondary logon" issue that prevents GUI access
                    - Is RECOMMENDED for most internal network setups
                    When credentials ARE provided, the specified user must be the same
                    user logged into the remote desktop session, or have
                    "Replace a process level token" (SeAssignPrimaryTokenPrivilege) right.
        session_id: Session ID to run in (default 2 - typical for single-user workstations)
        process_priority: OS process priority for HEC-RAS execution on remote machine.
                         Valid values: "low" (default), "below normal", "normal".
                         Recommended: "low" to minimize impact on remote user operations.
                         Note: Higher priorities (above normal, high, realtime) are NOT
                         supported to avoid impacting remote user operations.
        queue_priority: Execution queue priority level (0-9). Lower values execute first.
                       Workers at queue level 0 are fully utilized before queue level 1.
                       Default: 0. Use for tiered bursting (local=0, remote=1, cloud=2).
        system_account: Run as SYSTEM account (default False)
        psexec_path: Path to PsExec.exe (auto-detected from PATH if not specified)
        remote_temp_folder: Temporary folder name on remote machine
        cores_total: Total CPU cores available on remote machine (optional)
        cores_per_plan: Cores to allocate per HEC-RAS plan (default 4)
        max_parallel_plans: Max plans to run in parallel (calculated: cores_total/cores_per_plan)

    CRITICAL: HEC-RAS is a GUI application and REQUIRES session-based execution.
    - system_account=False (default) - Runs in the configured user desktop session
    - system_account=True - Uses SYSTEM in the configured interactive session;
      generally not recommended for HEC-RAS

    Multi-Core Parallelism:
    - Set cores_total (e.g., 16) and cores_per_plan (e.g., 4) for parallel execution
    - Worker will run cores_total/cores_per_plan plans simultaneously (e.g., 4 plans)
    - Each plan gets cores_per_plan cores allocated
    - If not specified, executes plans sequentially (legacy behavior)

    Session-based execution requires additional Group Policy configuration on the remote machine.
    See REMOTE_WORKER_SETUP_GUIDE.md for complete setup instructions.

    Example:
        # RECOMMENDED: No credentials (uses Windows authentication, avoids GUI issues)
        worker = init_ras_worker(
            "psexec",
            hostname="WORKSTATION-01",
            share_path=r"\\\\WORKSTATION-01\\RasRemote",
            worker_folder=r"C:\\RasRemote",
            ras_exe_path=r"C:\\Program Files\\HEC\\HEC-RAS\\6.3\\RAS.exe",
            session_id=2
        )

        # With explicit credentials (only if required by network policy)
        worker = init_ras_worker(
            "psexec",
            hostname="WORKSTATION-01",
            share_path=r"\\\\WORKSTATION-01\\RasRemote",
            worker_folder=r"C:\\RasRemote",
            credentials={"username": "DOMAIN\\\\user", "password": "YOUR_PASSWORD"},
            ras_exe_path=r"C:\\Program Files\\HEC\\HEC-RAS\\6.3\\RAS.exe",
            session_id=2,
            process_priority="low",
            queue_priority=0
        )
    """
    share_path: str = None
    worker_folder: str = None
    credentials: Dict[str, str] = field(default_factory=dict)
    session_id: int = 2
    process_priority: str = "low"
    queue_priority: int = 0
    system_account: bool = False
    psexec_path: str = None
    remote_temp_folder: str = None
    cores_total: int = None
    cores_per_plan: int = 4
    max_parallel_plans: int = None
    max_runtime_minutes: int = 600  # per-plan PsExec subprocess timeout (default 10h; heavy 2D models can take 4-6h)

    def __post_init__(self):
        """Validate PsExec worker configuration."""
        super().__post_init__()

        if not self.share_path:
            raise ValueError("share_path is required for PsExec workers")
        if not self.hostname:
            raise ValueError("hostname is required for PsExec workers")
        if (
            isinstance(self.session_id, bool)
            or not isinstance(self.session_id, Integral)
            or self.session_id < 1
        ):
            raise ValueError("session_id must be a positive integer")
        self.session_id = int(self.session_id)
        if (
            isinstance(self.max_runtime_minutes, bool)
            or not isinstance(self.max_runtime_minutes, Real)
            or self.max_runtime_minutes <= 0
        ):
            raise ValueError("max_runtime_minutes must be a positive number")
        # Credentials are optional - if provided, must have both username and password
        if self.credentials:
            if "username" not in self.credentials or "password" not in self.credentials:
                raise ValueError("credentials must contain both 'username' and 'password' keys")
        if self.process_priority not in ["low", "below normal", "normal"]:
            raise ValueError(
                f"process_priority must be 'low', 'below normal', or 'normal' "
                f"(got '{self.process_priority}'). 'low' is recommended to minimize "
                f"impact on remote user operations."
            )
        if not isinstance(self.queue_priority, int) or self.queue_priority < 0 or self.queue_priority > 9:
            raise ValueError(
                f"queue_priority must be an integer from 0 to 9 (got {self.queue_priority}). "
                f"Lower values execute first. Default is 0."
            )

        # Auto-derive worker_folder from share_path if not specified
        if not self.worker_folder:
            share_parts = self.share_path.strip('\\').split('\\')
            if len(share_parts) >= 2:
                share_name = share_parts[1]
                self.worker_folder = f"C:\\{share_name}"
            else:
                raise ValueError(
                    f"Cannot auto-derive worker_folder from share_path '{self.share_path}'. "
                    f"Please specify worker_folder explicitly."
                )

        # Calculate max parallel plans if cores_total specified
        if self.cores_total is not None:
            self.max_parallel_plans = self.cores_total // self.cores_per_plan
            if self.max_parallel_plans < 1:
                self.max_parallel_plans = 1
        else:
            self.max_parallel_plans = 1


# =============================================================================
# PSEXEC HELPER FUNCTIONS
# =============================================================================

def find_psexec() -> str:
    """
    Find PsExec.exe on the system.

    Search order:
    1. System PATH
    2. User profile directory
    3. Common installation locations
    4. Auto-download from Microsoft Sysinternals

    Returns:
        str: Path to PsExec.exe

    Raises:
        FileNotFoundError: PsExec.exe not found and download failed
    """
    logger.debug("Searching for PsExec.exe")

    # Check PATH
    psexec_in_path = shutil.which("PsExec.exe") or shutil.which("psexec.exe")
    if psexec_in_path:
        logger.debug(f"Found PsExec in PATH: {psexec_in_path}")
        return psexec_in_path

    # Check common locations
    common_locations = [
        Path.home() / "PSTools" / "PsExec.exe",
        Path.home() / "Downloads" / "PSTools" / "PsExec.exe",
        Path("C:/PSTools/PsExec.exe"),
        Path("C:/Tools/PSTools/PsExec.exe"),
        Path("C:/Program Files/PSTools/PsExec.exe"),
        Path("C:/Program Files (x86)/PSTools/PsExec.exe"),
    ]

    for loc in common_locations:
        if loc.exists():
            logger.debug(f"Found PsExec at: {loc}")
            return str(loc)

    # Try to download
    logger.info("PsExec.exe not found. Attempting to download from Microsoft Sysinternals...")
    target_dir = Path.home() / "PSTools"
    try:
        psexec_path = download_psexec(target_dir)
        logger.info("Downloaded PsExec.exe from Microsoft Sysinternals")
        logger.debug("Downloaded PsExec to: %s", psexec_path)
        return str(psexec_path)
    except Exception as e:
        logger.error(f"Failed to download PsExec: {e}")
        raise FileNotFoundError(
            "PsExec.exe not found. Please download from "
            "https://docs.microsoft.com/en-us/sysinternals/downloads/psexec "
            "and add to PATH or specify psexec_path parameter."
        )


def download_psexec(target_dir: Path) -> Path:
    """
    Download PsExec from Microsoft Sysinternals.

    Args:
        target_dir: Directory to extract PSTools to

    Returns:
        Path: Path to PsExec.exe

    Raises:
        Exception: Download or extraction failed
    """
    url = "https://download.sysinternals.com/files/PSTools.zip"
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    zip_path = target_dir / "PSTools.zip"

    try:
        logger.debug(f"Downloading {url}")
        urllib.request.urlretrieve(url, zip_path)

        logger.debug(f"Extracting to {target_dir}")
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            zip_ref.extractall(target_dir)

        zip_path.unlink()

        psexec_exe = target_dir / "PsExec.exe"
        if not psexec_exe.exists():
            psexec_exe = target_dir / "psexec.exe"

        if not psexec_exe.exists():
            raise FileNotFoundError("PsExec.exe not found after extraction")

        return psexec_exe

    except Exception as e:
        if zip_path.exists():
            zip_path.unlink()
        raise e


def init_psexec_worker(**kwargs) -> PsexecWorker:
    """
    Initialize PsExec worker.

    NOTE: Full validation (share access, remote connectivity) is deferred until
    execution time. This prevents false failures during initialization due to
    authentication and UAC complexities.

    Validation performed:
    1. Check PsExec.exe is available locally

    Validation deferred to execution:
    2. Network share accessibility (requires authenticated session)
    3. Remote execution permissions (depends on UAC, firewall, services)
    4. HEC-RAS.exe existence on remote machine

    Returns:
        PsexecWorker: Configured worker ready for execution

    Raises:
        FileNotFoundError: PsExec.exe not found locally
    """
    logger.info(
        "Initializing PsExec worker for %s",
        kwargs.get("hostname", "unknown"),
    )

    kwargs['worker_type'] = 'psexec'
    worker = PsexecWorker(**kwargs)

    # Find or validate PsExec.exe locally
    if not worker.psexec_path:
        worker.psexec_path = find_psexec()
    else:
        if not Path(worker.psexec_path).exists():
            raise FileNotFoundError(f"PsExec.exe not found at {worker.psexec_path}")

    logger.debug("Using PsExec at: %s", worker.psexec_path)

    auth_mode = (
        "explicit credentials"
        if worker.credentials
        else "Windows authentication"
    )
    logger.info(
        "PsExec worker configured: host=%s, auth=%s, system_account=%s, "
        "session=%s, priority=%s, queue=%s, slots=%s; validation deferred "
        "to execution",
        worker.hostname,
        auth_mode,
        worker.system_account,
        worker.session_id,
        worker.process_priority,
        worker.queue_priority,
        worker.max_parallel_plans,
    )
    logger.debug(
        "PsExec worker paths: share_path=%s, worker_folder=%s, psexec_path=%s",
        worker.share_path,
        worker.worker_folder,
        worker.psexec_path,
    )
    if worker.credentials:
        logger.debug(
            "PsExec worker username: %s",
            worker.credentials.get("username", "<unknown>"),
        )

    return worker


def execute_psexec_plan(
    worker: PsexecWorker,
    plan_number: str,
    ras_obj,
    num_cores: int,
    clear_geompre: bool,
    force_geompre: bool = False,
    force_rerun: bool = False,
    sub_worker_id: int = 1,
    autoclean: bool = True,
    copy_geometry_outputs: bool = True,
) -> bool:
    """
    Execute a plan on a PsExec worker.

    Execution flow:
    0. Check if results are current (skip if so, unless force_rerun=True)
    1. Authenticate to network share (if credentials provided)
    2. Create temporary worker folder in network share
    3. Copy project to worker folder
    4. Generate batch file for HEC-RAS execution
    5. Execute batch file via PsExec
    6. Monitor execution (poll for .hdf file)
    7. Copy results back
    8. Cleanup temporary folder (if autoclean=True)

    Args:
        worker: PsexecWorker instance
        plan_number: Plan number to execute
        ras_obj: RAS project object
        num_cores: Number of cores
        clear_geompre: Clear geompre files (.c## only)
        force_geompre: Clear the staged geometry preprocessor file, recompute all
            internal-boundary rating curves, and force execution.
        force_rerun: Force execution even if results are current
        sub_worker_id: Sub-worker ID for parallel execution (default 1)
        autoclean: Delete temporary worker folder after execution (default True).
                   Set to False for debugging to preserve worker folders.
        copy_geometry_outputs: Copy geometry HDF and preprocessor outputs back to
            the source project (default True for backward compatibility).
            Concurrent plans sharing a geometry can race during copyback; use
            False for scenario ensembles that share preprocessed geometry.

    Returns:
        bool: True if successful

    Notes:
        PsExec supports the Ras.exe command-line interface in HEC-RAS 5.x
        and later. HEC-RAS 4.x requires controller-based execution and is
        rejected before staging; it is not a supported PsExec runtime.
    """
    if isinstance(num_cores, bool) or not isinstance(num_cores, Integral) or num_cores < 1:
        raise ValueError("num_cores must be an integer greater than or equal to 1")
    num_cores = int(num_cores)

    plan_number = RasUtils.normalize_ras_number(plan_number)
    logger.debug(
        "Starting PsExec execution of plan %s (sub-worker #%s)",
        plan_number,
        sub_worker_id,
    )

    project_folder = Path(ras_obj.project_folder)
    project_name = ras_obj.project_name
    execution_engine = type(
        "PsexecExecutionEngine",
        (),
        {"ras_version": None, "ras_exe_path": worker.ras_exe_path},
    )()
    output_format = infer_execution_result_format(execution_engine)
    from ..RasCmdr import RasCmdr

    if output_format == "legacy":
        logger.error(
            "PsExec cannot execute HEC-RAS versions before 5.0: %s. "
            "HEC-RAS 4.x requires COM controller execution; no worker "
            "project has been staged.",
            worker.ras_exe_path,
        )
        return False

    # Step 0a: force_geompre implies execution because the currency check cannot
    # see changes to cached geometry-HDF tables or their land-cover sidecars.
    if not force_rerun and not force_geompre:
        is_current, reason = RasCurrency._are_plan_results_current_for_execution(
            plan_number,
            ras_obj,
            output_format=output_format,
        )
        if is_current:
            logger.debug(
                "Skipping remote execution of plan %s: %s",
                plan_number,
                reason,
            )
            return True
        else:
            logger.debug(f"Plan {plan_number} needs execution: {reason}")

    # Step 1: Authenticate to network share
    if worker.credentials:
        auth_success = authenticate_network_share(
            worker.share_path,
            worker.credentials["username"],
            worker.credentials["password"]
        )
        if not auth_success:
            logger.error(
                f"Failed to authenticate to share {worker.share_path}. "
                f"See remote setup guide: https://rascommander.info/ras/user-guide/remote-execution/"
            )
            return False

    # Step 1: Create temporary worker folder
    worker_temp_folder = Path(worker.share_path) / f"{project_name}_{plan_number}_SW{sub_worker_id}_{uuid.uuid4().hex[:8]}"
    worker_temp_folder.mkdir(parents=True, exist_ok=True)
    logger.debug(f"Created worker folder: {worker_temp_folder}")
    psexec_launch_attempted = False
    worker_results_published = False

    try:
        # Step 2: Copy project to worker folder
        logger.debug(
            "Copying project for plan %s to worker folder: %s",
            plan_number,
            worker_temp_folder,
        )
        shutil.copytree(project_folder, worker_temp_folder / project_name, dirs_exist_ok=True, ignore=RasUtils.ignore_windows_reserved)

        worker_project_path = worker_temp_folder / project_name
        clear_worker_plan_hdf_artifacts(worker_project_path, plan_number, ras_obj)
        worker_artifacts = get_plan_result_artifact_paths(
            plan_number,
            ras_object=ras_obj,
            project_folder=worker_project_path,
            project_name=project_name,
        )
        result_file = (
            worker_artifacts.hdf
            if output_format == "hdf"
            else worker_artifacts.legacy_output
        )
        tmp_result_file = (
            worker_project_path / f"{project_name}.p{plan_number}.tmp.hdf"
        )

        prj_file = (
            _matching_copied_prj_file(worker_project_path, getattr(ras_obj, "prj_file", None))
            or list(worker_project_path.glob("*.prj"))[0]
        )
        plan_file = worker_project_path / f"{project_name}.p{plan_number}"

        # Clear the .c## file in the staged project. The native preprocessor
        # owns the geometry HDF and its rating curves.
        if force_geompre or clear_geompre:
            try:
                GeomPreprocessor.clear_geompre_files(plan_file, ras_object=ras_obj)
                logger.debug(
                    "Cleared staged geometry preprocessor products for plan %s",
                    plan_number,
                )
            except Exception as e:
                logger.error(
                    f"Error clearing staged geometry preprocessor products for "
                    f"plan {plan_number}: {e}"
                )
                return False

        RasPlan.set_num_cores(
            plan_file,
            num_cores,
            ras_object=ras_obj,
            refresh_dataframes=False,
        )
        logger.debug(
            "Set staged plan %s to use %s core(s)",
            plan_number,
            num_cores,
        )

        # Enable Write Detailed= 1 to ensure .computeMsgs.txt is written
        # This is critical for results_df fallback on pre-6.4 HEC-RAS versions
        from ..RasBco import BcoMonitor
        BcoMonitor.enable_detailed_logging(plan_file)
        logger.debug(f"Enabled Write Detailed= 1 for plan {plan_number}")

        # Step 3: Generate batch file
        if RasCmdr._uses_legacy_project_cli(execution_engine):
            # HEC-RAS 5.x selects the plan from the project file. Use the
            # established project API on a shallow metadata copy so only
            # the staged project is edited.
            staged_ras = copy(ras_obj)
            staged_ras.prj_file = prj_file
            staged_ras.set_current_plan(plan_number)
        # HEC-RAS 7.0.2+ ignores the plan argument and computes every listed
        # plan. The staged project is a disposable worker copy whose .prj is
        # never copied back, so declare only the requested plan in it. PsExec
        # runs the worker's Ras.exe pathname, so decide from its release
        # folder alone (a controller file at that path proves nothing).
        if single_plan_project_required(
            ras_version=PureWindowsPath(str(worker.ras_exe_path)).parent.name,
        ):
            try:
                filtered_prj, summary = filter_project_declaration(
                    prj_file.read_bytes(), plan_number, project_name=prj_file.name
                )
                prj_file.write_bytes(filtered_prj)
            except (SinglePlanProjectError, OSError) as e:
                logger.error(
                    "Could not expose plan %s as the only staged project plan: %s",
                    plan_number,
                    e,
                )
                return False
            logger.debug(
                "Staged project declares only %s (hid %s)",
                summary["exposed_plan"],
                ", ".join(summary["removed_plan_entries"]) or "nothing",
            )
        prj_file_local = convert_unc_to_local_path(str(prj_file), worker.share_path, worker.worker_folder)
        plan_file_local = convert_unc_to_local_path(str(plan_file), worker.share_path, worker.worker_folder)

        batch_file = worker_temp_folder / f"run_plan_{plan_number}.bat"
        batch_content = RasCmdr._build_compute_command(
            execution_engine, prj_file_local, plan_file_local
        )
        batch_file.write_text(batch_content)
        logger.debug(f"Created batch file: {batch_file}")
        logger.debug(f"Batch file content: {batch_content}")

        # Step 4: Build PsExec command
        psexec_cmd = [
            worker.psexec_path,
            f"\\\\{worker.hostname}",
        ]

        # Add credentials only if provided (otherwise uses Windows authentication)
        if worker.credentials:
            psexec_cmd.extend(["-u", worker.credentials["username"]])
            psexec_cmd.extend(["-p", worker.credentials["password"]])

        psexec_cmd.extend(["-accepteula", "-h"])

        # Unique PSEXESVC instance name per concurrent call. PsExec's default
        # shared service name ("PSEXESVC") races when several calls hit the same
        # host in parallel -- one call removes the service while another starts
        # it, producing "Could not start PSEXESVC service ... marked for
        # deletion" and a fast-fail with no result HDF. -r gives each call its
        # own service instance, eliminating the race. A uniquely-named service
        # also can't be left in a blocking half-deleted state by an abrupt kill,
        # because the next call uses a different name.
        _svc_raw = f"RasRemote_{plan_number}_{worker_temp_folder.name}"
        service_name = "".join(
            c if (c.isalnum() or c == "_") else "_" for c in _svc_raw
        )[:100]
        psexec_cmd.extend(["-r", service_name])

        if worker.system_account:
            psexec_cmd.append("-s")
        psexec_cmd.extend(["-i", str(worker.session_id)])

        priority_flags = {
            "low": "-low",
            "below normal": "-belownormal",
            "normal": ""
        }
        priority_flag = priority_flags.get(worker.process_priority, "")
        if priority_flag:
            psexec_cmd.append(priority_flag)

        batch_file_local = convert_unc_to_local_path(str(batch_file), worker.share_path, worker.worker_folder)
        psexec_cmd.append(batch_file_local)

        if worker.credentials:
            cmd_display = ' '.join(psexec_cmd[:2]) + " -u <user> -p <password> -accepteula -h ..."
        else:
            cmd_display = ' '.join(psexec_cmd[:2]) + " -accepteula -h ..."
        logger.debug(
            "Executing PsExec command in session %s: %s",
            worker.session_id,
            cmd_display,
        )

        # Step 5: Execute PsExec command. Ras.exe can return before its solver
        # child has finished, so normalization belongs after the result wait
        # and verification phase, not merely after the PsExec parent returns.
        result_complete = False
        original_plan = None
        single_plan_guard = None
        execution_deadline = (
            time.monotonic() + worker.max_runtime_minutes * 60
        )
        try:
            if force_geompre:
                # PsExec runs this pathname on the worker host. A controller
                # file at the same path proves nothing about the remote bytes,
                # so decide from the release folder alone, without the
                # patched-executable exemption.
                if single_plan_project_required(
                    ras_version=PureWindowsPath(str(worker.ras_exe_path)).parent.name,
                ):
                    single_plan_guard = SinglePlanProjectTransaction(
                        prj_file, plan_number, launch_owner="execute_psexec_plan",
                    )
                    single_plan_guard.apply()
                original_plan = plan_file.read_bytes()
                RasPlan._update_geom_preprocessor_file(
                    plan_file, run_htab=-1, use_ib_tables=0,
                )
            psexec_launch_attempted = True
            result = subprocess.run(
                psexec_cmd,
                capture_output=True,
                text=True,
                timeout=worker.max_runtime_minutes * 60
            )
            if result.returncode != 0:
                logger.error(f"PsExec failed with return code {result.returncode}")
                logger.error(f"PsExec stdout: {result.stdout}")
                logger.error(f"PsExec stderr: {result.stderr}")
                return False

            # Step 6: Wait for a complete result, not only the first appearance
            # of its pathname. This covers a solver child that outlives Ras.exe.
            def _result_is_complete() -> bool:
                if not result_file.is_file():
                    return False
                if output_format == "hdf":
                    return (
                        RasCurrency.check_plan_hdf_complete(result_file)
                        and not tmp_result_file.exists()
                    )

                from ..RasCmdr import RasCmdr

                return RasCmdr._verify_legacy_result(
                    plan_number,
                    ras_obj,
                    check_errors=True,
                    project_folder=worker_project_path,
                    project_name=project_name,
                )

            wait_interval = 5
            wait_started = time.monotonic()
            result_complete = _result_is_complete()
            while not result_complete and time.monotonic() < execution_deadline:
                remaining = execution_deadline - time.monotonic()
                time.sleep(min(wait_interval, max(0.0, remaining)))
                elapsed = time.monotonic() - wait_started
                logger.debug(
                    "Waiting for complete %s result... (%.0fs)",
                    output_format,
                    elapsed,
                )
                result_complete = _result_is_complete()

            if not result_complete:
                if result_file.is_file():
                    logger.error(
                        "%s result did not become complete: %s",
                        output_format,
                        result_file,
                    )
                else:
                    logger.error(
                        "%s result not created: %s",
                        output_format,
                        result_file,
                    )
                logger.error(f"PsExec stdout: {result.stdout}")
                logger.error(f"PsExec stderr: {result.stderr}")
                logger.error(
                    "Ensure session_id is set correctly (typically 2) and remote machine is configured. "
                    "See: https://rascommander.info/ras/user-guide/remote-execution/"
                )
                return False
        finally:
            safe_to_restore = result_complete or not psexec_launch_attempted
            try:
                if original_plan is not None and safe_to_restore:
                    GeomPreprocessor._restore_plan_file(plan_file, original_plan)
            finally:
                if single_plan_guard is not None and single_plan_guard.applied:
                    restored = single_plan_guard.restore(owned_quiescent=safe_to_restore)
                    if not restored.ok and safe_to_restore:
                        raise RuntimeError(restored.detail)
            if result_complete:
                # Run only after result waiting/verification confirms the
                # asynchronous solver reached a completed output state.
                finalize_plan_execution_artifacts(
                    plan_number,
                    output_format=output_format,
                    ras_object=ras_obj,
                    project_folder=worker_project_path,
                    project_name=project_name,
                )
            else:
                logger.error(
                    "PsExec solver completion was not confirmed for plan %s; "
                    "leaving the staged project and opposing artifacts intact "
                    "to avoid racing an active remote calculation.",
                    plan_number,
                )

        logger.debug(
            "%s result created successfully for plan %s: %s",
            output_format,
            plan_number,
            result_file,
        )

        # Step 7: Copy results back
        # Every staged sidecar was removed before launch. Publish only the
        # exact allowlist now present with its verified result. An empty set
        # also clears stale destination messages from earlier executions.
        lease, lock_evidence = RasCmdr._acquire_destination_promotion_lock(
            project_folder=project_folder, project_name=project_name
        )
        if lease is None:
            logger.error("PsExec result publication is locked: %s", lock_evidence)
            return False
        try:
            allowed, gate_evidence = RasCmdr._destination_promotion_process_gate(
                [plan_number], project_folder=project_folder,
                project_name=project_name,
            )
            if not allowed:
                logger.error("PsExec destination is not quiescent: %s", gate_evidence)
                return False
            published, publication_evidence = RasCmdr._publish_plan_artifacts_transaction(
                plan_number,
                source_primary=result_file,
                source_sidecars=[
                    path for path in worker_artifacts.message_sidecars
                    if path.is_file()
                ],
                geometry_source=None,
                output_format=output_format,
                ras_object=ras_obj,
                destination_folder=project_folder,
                project_name=project_name,
            )
            if not published:
                logger.error(
                    "PsExec result publication failed; preserving worker evidence: %s",
                    publication_evidence,
                )
                return False
        finally:
            if not RasCmdr._release_destination_promotion_lock(lease):
                logger.warning("Could not release PsExec publication lock: %s", lease["path"])

        if copy_geometry_outputs:
            try:
                copy_geometry_outputs_back(
                    worker_project_path=worker_project_path,
                    project_folder=project_folder,
                    project_name=project_name,
                    plan_number=plan_number,
                    ras_obj=ras_obj,
                )
            except FileNotFoundError as e:
                logger.error(f"Geometry output copyback failed for plan {plan_number}: {e}")
                return False

        worker_results_published = True

        # Step 8: Cleanup (if autoclean enabled)
        if autoclean:
            release_native_sessions(worker_temp_folder)
            shutil.rmtree(worker_temp_folder, ignore_errors=True)
            logger.debug(f"Cleaned up worker folder: {worker_temp_folder}")
        else:
            logger.info(
                "Preserving PsExec worker folder for plan %s for debugging; "
                "enable DEBUG logging for the path",
                plan_number,
            )
            logger.debug("Preserved worker folder: %s", worker_temp_folder)

        return True

    except Exception as e:
        logger.error(f"Error in PsExec execution: {e}")
        if autoclean and (
            not psexec_launch_attempted or worker_results_published
        ):
            try:
                if worker_temp_folder.exists():
                    release_native_sessions(worker_temp_folder)
                    shutil.rmtree(worker_temp_folder, ignore_errors=True)
            except BaseException:
                pass
        else:
            logger.info(
                "Preserving PsExec worker folder for plan %s because result "
                "publication was not confirmed or debugging was requested; "
                "enable DEBUG logging for the path",
                plan_number,
            )
            logger.debug("Preserved worker folder: %s", worker_temp_folder)
        return False
