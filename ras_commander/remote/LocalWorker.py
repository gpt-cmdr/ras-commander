"""
LocalWorker - Local parallel execution worker.

This module implements the LocalWorker class for local parallel execution
using RasCmdr.compute_plan() internally.

IMPLEMENTATION STATUS: ✓ FULLY IMPLEMENTED
"""

import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from .RasWorker import RasWorker
from .Utils import (
    clear_worker_plan_hdf_artifacts,
    copy_geometry_outputs_back,
    copy_plan_hdf_back,
    copy_plan_result_back,
)
from ..ExecutionArtifacts import (
    get_plan_result_artifact_paths,
    infer_execution_result_format,
)
from ..LoggingConfig import get_logger
from ..RasCurrency import RasCurrency
from ..RasUtils import RasUtils
from .._single_plan_project import copy_project_folder
from ..fast_hdf import release_native_sessions

logger = get_logger(__name__)


@dataclass
class LocalWorker(RasWorker):
    """
    Local parallel execution worker (uses RasCmdr.compute_plan internally).

    IMPLEMENTATION STATUS: ✓ FULLY IMPLEMENTED

    This worker provides a unified interface for local execution that matches
    the remote worker interface. It creates temporary worker folders, copies
    projects, executes using RasCmdr.compute_plan(), and copies results back.

    Attributes:
        worker_folder: Local path where worker folders are created (e.g., C:\\RasRemote)
        process_priority: OS process priority ("low", "below normal", "normal")
        queue_priority: Execution queue priority (0-9, lower executes first)
        cores_total: Total CPU cores available for this worker
        cores_per_plan: Cores to allocate per HEC-RAS plan
        max_parallel_plans: Max plans to run in parallel (calculated: cores_total/cores_per_plan)

    Example:
        worker = init_ras_worker(
            "local",
            worker_folder=r"C:\\RasRemote",
            process_priority="low",
            queue_priority=0,
            cores_total=8,
            cores_per_plan=2
        )
    """
    worker_folder: str = None
    process_priority: str = "low"
    queue_priority: int = 0
    cores_total: int = None
    cores_per_plan: int = 4
    max_parallel_plans: int = None

    def __post_init__(self):
        """Validate LocalWorker configuration."""
        super().__post_init__()
        self.worker_type = "local"
        self.hostname = "localhost"

        if not self.worker_folder:
            # Default to C:\RasRemote
            self.worker_folder = "C:\\RasRemote"
            logger.debug(f"Using default worker_folder: {self.worker_folder}")

        if self.process_priority not in ["low", "below normal", "normal"]:
            raise ValueError(
                f"process_priority must be 'low', 'below normal', or 'normal' "
                f"(got '{self.process_priority}'). 'low' is recommended."
            )

        if not isinstance(self.queue_priority, int) or self.queue_priority < 0 or self.queue_priority > 9:
            raise ValueError(
                f"queue_priority must be an integer from 0 to 9 (got {self.queue_priority}). "
                f"Lower values execute first. Default is 0."
            )

        # Calculate max parallel plans if cores_total specified
        if self.cores_total is not None:
            self.max_parallel_plans = self.cores_total // self.cores_per_plan
            if self.max_parallel_plans < 1:
                self.max_parallel_plans = 1
        else:
            self.max_parallel_plans = 1


def init_local_worker(**kwargs) -> LocalWorker:
    """
    Initialize local worker.

    Args:
        worker_folder: Local path where worker folders are created (default: C:\\RasRemote)
        process_priority: OS process priority ("low", "below normal", "normal")
        queue_priority: Execution queue priority (0-9)
        cores_total: Total CPU cores available
        cores_per_plan: Cores per plan (default 4)
        worker_id: Unique identifier (auto-generated if not provided)
        ras_exe_path: Path to HEC-RAS executable (obtained from ras object if not provided)

    Returns:
        LocalWorker: Configured worker ready for execution
    """
    logger.debug("Initializing local worker")

    kwargs['worker_type'] = 'local'
    worker = LocalWorker(**kwargs)

    # Create worker folder if it doesn't exist
    worker_folder_path = Path(worker.worker_folder)
    worker_folder_path.mkdir(parents=True, exist_ok=True)

    if worker.max_parallel_plans > 1:
        capacity = f"slots={worker.max_parallel_plans}"
    else:
        capacity = "mode=sequential"
    logger.info(
        "Local worker configured: "
        f"priority={worker.process_priority}, queue={worker.queue_priority}, {capacity}"
    )
    logger.debug(f"Local worker folder: {worker.worker_folder}")
    logger.debug(f"Local worker Ras.exe path: {worker.ras_exe_path}")

    return worker


def execute_local_plan(
    worker: LocalWorker,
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
    Execute a plan on a local worker using RasCmdr.compute_plan().

    Execution flow:
    1. Create temporary worker folder
    2. Copy project to worker folder
    3. Execute using RasCmdr.compute_plan()
    4. Copy results back
    5. Cleanup temporary folder (if autoclean=True)

    Args:
        worker: LocalWorker instance
        plan_number: Plan number to execute
        ras_obj: RAS project object
        num_cores: Number of cores
        clear_geompre: Clear geompre files (.c## only)
        force_geompre: Clear cached geometry products in place and force execution
        force_rerun: Force execution even if results are current
        sub_worker_id: Sub-worker ID for parallel execution (default 1)
        autoclean: Delete temporary worker folder after execution (default True)
        copy_geometry_outputs: Copy geometry HDF and preprocessor outputs back to
            the source project (default True for backward compatibility).
            Concurrent plans sharing a geometry can race during copyback; use
            False for scenario ensembles that share preprocessed geometry.

    Returns:
        bool: True if successful
    """
    plan_number = RasUtils.normalize_ras_number(plan_number)
    logger.debug(f"Starting local execution of plan {plan_number} (sub-worker #{sub_worker_id})")

    project_folder = Path(ras_obj.project_folder)
    project_name = ras_obj.project_name

    # Step 1: Create temporary worker folder
    worker_folder_path = Path(worker.worker_folder)
    worker_folder_path.mkdir(parents=True, exist_ok=True)

    worker_temp_folder = worker_folder_path / f"{project_name}_{plan_number}_SW{sub_worker_id}_{uuid.uuid4().hex[:8]}"
    worker_temp_folder.mkdir(parents=True, exist_ok=True)
    logger.debug(f"Created worker folder: {worker_temp_folder}")

    try:
        # Step 2: Copy project to worker folder
        logger.debug(f"Copying project for plan {plan_number} to local worker folder: {worker_temp_folder}")
        worker_project_path = worker_temp_folder / project_name
        copy_project_folder(
            project_folder, worker_project_path,
            getattr(ras_obj, "prj_file", None), dirs_exist_ok=True,
        )
        staged_results_cleared = force_rerun or force_geompre
        if staged_results_cleared:
            clear_worker_plan_hdf_artifacts(worker_project_path, plan_number, ras_obj)

        # Step 3: Execute using RasCmdr.compute_plan()
        from ..RasCmdr import RasCmdr
        from ..RasPrj import RasPrj, _inherit_ras_version, _matching_copied_prj_file, init_ras_project

        # Initialize project in worker folder
        logger.debug("Initializing project in local worker folder")
        temp_ras = RasPrj()
        prj_files = list(worker_project_path.glob("*.prj"))
        if not prj_files:
            logger.error(f"No .prj file found in {worker_project_path}")
            return False

        # The worker-selected executable is authoritative for the staged run.
        # Fall back to source-project configuration only when no worker path
        # was supplied.
        execution_engine = getattr(worker, "ras_exe_path", None) or getattr(
            ras_obj, "ras_exe_path", None
        ) or getattr(ras_obj, "ras_version", None)
        if not execution_engine:
            raise ValueError(
                "Local worker requires an explicit HEC-RAS version or executable"
            )
        worker_prj = _matching_copied_prj_file(
            worker_project_path, getattr(ras_obj, "prj_file", None)
        )
        init_ras_project(
            str(worker_prj or worker_project_path),
            execution_engine,
            ras_object=temp_ras,
            hide_intro=True,
        )
        if execution_engine == getattr(ras_obj, "ras_exe_path", None):
            _inherit_ras_version(temp_ras, ras_obj)
        output_format = infer_execution_result_format(temp_ras)

        is_current = False
        if not staged_results_cleared:
            is_current, reason = RasCurrency._are_plan_results_current_for_execution(
                plan_number,
                temp_ras,
                output_format=output_format,
                source_folder=project_folder,
            )
            if not is_current:
                clear_worker_plan_hdf_artifacts(
                    worker_project_path,
                    plan_number,
                    ras_obj,
                )

        if is_current:
            logger.debug(f"Skipping plan {plan_number}: {reason}")
            success = True
        else:
            RasCurrency._warn_unreachable_staged_dss(plan_number, ras_obj, worker_project_path)
            logger.debug(f"Executing plan {plan_number} with RasCmdr.compute_plan()")
            success = RasCmdr.compute_plan(
                plan_number=plan_number,
                ras_object=temp_ras,
                clear_geompre=clear_geompre,
                force_geompre=force_geompre,
                force_rerun=force_rerun,
                num_cores=num_cores
            )

        if not success:
            logger.error(
                "RasCmdr.compute_plan() returned False for plan "
                f"{plan_number} in local worker project: {worker_project_path}"
            )
            return False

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
        result_valid = (
            RasCurrency.check_plan_hdf_complete(result_file)
            if output_format == "hdf"
            else RasCmdr._verify_legacy_result(
                plan_number,
                temp_ras,
                check_errors=True,
            )
        )
        if not result_valid:
            logger.error(
                "%s result was not created or is incomplete for plan %s",
                output_format,
                plan_number,
            )
            return False

        logger.debug(
            "%s result created successfully for plan %s",
            output_format,
            plan_number,
        )

        # Step 4: Copy the selected result family back.
        copied_result = (
            copy_plan_hdf_back(worker_project_path, plan_number, ras_obj)
            if output_format == "hdf"
            else copy_plan_result_back(
                worker_project_path,
                plan_number,
                ras_obj,
                output_format=output_format,
            )
        )
        if copied_result is None:
            return False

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
                logger.error(
                    f"Geometry output copyback failed for plan {plan_number}: {e}. "
                    f"worker_project={worker_project_path}; destination_project={project_folder}"
                )
                return False

        # Also copy any other result files (.computeMsgs.txt, etc.)
        for result_file in worker_project_path.glob(f"{project_name}.p{plan_number}.*"):
            if result_file.suffix not in ['.hdf']:  # HDF already copied
                dest_file = project_folder / result_file.name
                if not dest_file.exists() or result_file.stat().st_mtime > dest_file.stat().st_mtime:
                    shutil.copy2(result_file, dest_file)
                    logger.debug(f"Copied result file: {result_file.name}")

        # Step 5: Cleanup (if autoclean enabled)
        if autoclean:
            release_native_sessions(worker_temp_folder)
            shutil.rmtree(worker_temp_folder, ignore_errors=True)
            logger.debug(f"Cleaned up worker folder: {worker_temp_folder}")
        else:
            logger.info(
                f"Preserving local worker folder for plan {plan_number} for debugging; "
                "enable DEBUG logging for the path"
            )
            logger.debug(f"Preserved worker folder: {worker_temp_folder}")

        return True

    except Exception as e:
        logger.error(
            f"Error in local execution for plan {plan_number}: {e}. "
            f"worker_folder={worker_temp_folder}; source_project={project_folder}"
        )
        import traceback
        logger.debug(traceback.format_exc())

        if autoclean:
            try:
                if worker_temp_folder.exists():
                    release_native_sessions(worker_temp_folder)
                    shutil.rmtree(worker_temp_folder, ignore_errors=True)
            except:
                pass
        else:
            logger.info(
                f"Preserving local worker folder for plan {plan_number} for debugging; "
                "enable DEBUG logging for the path"
            )
            logger.debug(f"Preserved worker folder: {worker_temp_folder}")
        return False
