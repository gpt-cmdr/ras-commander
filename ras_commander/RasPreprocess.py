"""
RasPreprocess - Windows preprocessing for Linux HEC-RAS execution.

This module provides a public API for Phase 1 (Windows preprocessing) of the
two-phase Linux execution workflow. It automates running HEC-RAS on Windows
with early termination to generate the prerequisite files needed by the Linux
RasUnsteady binary.

Attribution: Core preprocessing logic (BCO monitoring, process tree termination)
derived from TECH WARMS Dam Break Dashboard by CLB Engineering Corporation.
Adapted to ras-commander static class conventions.

Windows preprocessing is required for ALL HEC-RAS Linux versions (6.3.1+).
The Linux binaries cannot produce the .tmp.hdf or .b## files needed to begin
execution. This module automates the Windows-side preprocessing step.

Classes:
    RasPreprocess: Static class for Windows preprocessing operations.
"""

import dataclasses
import hashlib
import ntpath
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from numbers import Number
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, Union

from ._legal_dialogs import (
    TCU_BLOCKING_ERROR,
    TCU_DIALOG_TITLE,
    legal_dialog_blocking_reason,
)
from .ComputeResults import GeometryPreprocessResult, PreprocessResult
from .Decorators import log_call
from .LoggingConfig import get_logger
from .RasBco import BcoMonitor
from .RasDialogWatchdog import _blocking_form_reason, _start_launch_dialog_watchdog
from ._native_stall import (
    DEFAULT_STALL_WINDOW,
    STALL_ERROR,
    STALL_SIGNAL,
    start_stall_check,
)
from ._time_budget import (
    as_limit,
    deadline_after,
    describe_limit,
    remaining_budget,
    validate_time_limit,
)
from .RasPlan import RasPlan
from .RasPrj import ras
from ._geometry_exclusion import (
    GeometryExclusionHeldError,
    GeometryExclusionUnavailableError,
    acquire_launch_gate,
)
from ._single_plan_project import (
    SinglePlanLaunchLifecycle,
    SinglePlanProjectError,
    SinglePlanProjectTransaction,
    ensure_project_available,
    release_label,
    single_plan_project_required,
)

logger = get_logger(__name__)

_BRIDGE_REPROCESS_DIALOG = (
    "RAS",
    "The option to convert energy method bridges to cross sections with lids "
    "at runtime has been discontinued (The geometry preprocessor will be "
    "rerun in order to create the internal bridge curves).",
)


class RasPreprocess:
    """
    Static class for Windows preprocessing of HEC-RAS plans for Linux execution.

    Automates Phase 1 of the two-phase Linux execution workflow:
    1. Launches HEC-RAS on Windows
    2. Monitors the .bco log or owned process tree for compute-engine startup
    3. Terminates HEC-RAS at that point (preprocessing complete)
    4. Verifies .tmp.hdf, .b##, .x## files were generated

    All methods are static — do not instantiate this class.

    Example:
        >>> from ras_commander import RasPreprocess, init_ras_project
        >>> init_ras_project("/path/to/project", "7.0")
        >>> result = RasPreprocess.preprocess_plan("01")
        >>> if result:
        ...     print(f"Ready for Linux in {result.elapsed_seconds:.1f}s")
    """

    @staticmethod
    @log_call
    def write_event_conditions(
        plan_hdf: Union[str, Path], geom_hdf: Union[str, Path],
        flow_file: Union[str, Path], *, start_time: datetime, end_time: datetime,
        units: str, target_ras_version: str,
    ) -> Path:
        """Write experimental 7.0.1 2D boundary forcing from flow text.

        Args:
            plan_hdf: Existing staged HDF without boundary forcing, containing
                the same area order, mesh and boundary tables as geom_hdf.
            geom_hdf: Compiled geometry with External Faces and BC Length.
                When boundaries were repaired, both HDFs must retain matching,
                current repair provenance. Flow-file types must agree with every
                flow/normal-depth tie decision recorded by the repair.
            flow_file: Unsteady text containing flow hydrographs or normal depth.
            start_time: Naive local datetime defining hydrograph day zero.
            end_time: Naive local simulation end datetime.
            units: ``Metric`` or ``English``; must match both HDF unit labels.
                Hydrograph ordinates retain the caller-declared flow-file units.
            target_ras_version: Must be ``7.0.1``.

        Returns:
            Path: Updated plan HDF. A sibling .events.bak retains the original.

        Raises:
            ValueError: Unsupported forcing, associations, units, or time basis.
            FileExistsError: Backup already exists.
            OSError: File access or atomic replacement failed.

        Prevalidates all forcing, writes a temporary sibling, then backs up and
        atomically replaces the destination. Unrelated content is preserved.
        Both HDF files must declare 7.0.1. Does not mark preprocessing complete
        or write initial conditions, mesh,
        plan data, .x or .b files. Native solver equivalence remains unqualified.
        Call only while no other process is modifying these files.
        """
        from ._event_conditions import _write_events
        return _write_events(plan_hdf, geom_hdf, flow_file, start_time,
                             end_time, units, target_ras_version)

    _TCU_DIALOG_TITLE = TCU_DIALOG_TITLE
    _TCU_BLOCKING_ERROR = TCU_BLOCKING_ERROR
    _TCU_SUPERVISION_ERROR = (
        "HEC-RAS legal-dialog supervision could not establish the launched "
        "process tree. ras-commander refused to continue without a scoped "
        "first-run TCU check."
    )
    _UNSTEADY_PROCESS_NAMES = frozenset(
        {
            "rasunsteady",
            "rasunsteady.exe",
            "rasunsteady64",
            "rasunsteady64.exe",
        }
    )
    _GRIDDED_PRECIPITATION_GROUP = "Event Conditions/Meteorology/Precipitation"
    _GRIDDED_PRECIPITATION_INTERPOLATION_DATASETS = (
        "Cell Indexes",
        "Cell Info",
        "Cell Weights",
        "Face Indexes",
        "Face Info",
        "Face Weights",
    )
    _GRIDDED_PRECIPITATION_STABLE_SECONDS = 2.0
    # Consecutive failed process inventories tolerated while waiting for the
    # writer handoff, whether or not the launcher has exited. One successful
    # inventory resets the count. A retry bound on supervision errors only;
    # live preprocessing is waited on without a time limit.
    _HANDOFF_INSPECTION_FAILURE_LIMIT = 50
    # Process-list reads attempted before cleanup reports that it cannot
    # verify which launch-owned processes remain.
    _CLEANUP_INVENTORY_ATTEMPTS = 5
    _CLEANUP_INVENTORY_RETRY_SECONDS = 0.2
    _PROCESS_ENUMERATION_UNAVAILABLE = "PROCESS_ENUMERATION_UNAVAILABLE"
    _PROCESS_ENUMERATION_SIGNAL = "process_enumeration_unavailable"

    @staticmethod
    def _ras_compute_command_line(
        ras_exe: Union[str, Path],
        project_file: Union[str, Path],
        plan_file: Union[str, Path],
    ) -> str:
        """Build the fully quoted command line required by ``Ras.exe -c``.

        HEC-RAS parses the optional plan path from the raw Windows command
        line and requires it to be quoted even when the path has no spaces.
        Passing an argument vector through ``subprocess`` is therefore not
        equivalent to the documented command-line contract.
        """
        values = tuple(str(value) for value in (ras_exe, project_file, plan_file))
        if any('"' in value for value in values):
            raise ValueError("HEC-RAS command paths cannot contain a double quote")
        executable, project, plan = values
        return f'"{executable}" -c "{project}" "{plan}"'

    @staticmethod
    @log_call
    def preprocess_plan(
        plan_number: Union[str, Number],
        ras_object=None,
        max_wait: Optional[float] = None,
        clear_existing: bool = True,
        fix_line_endings: bool = True,
        require_linux_solver_ready: bool = True,
        *,
        keep_mesh: bool = False,
        accept_tcu: bool = False,
        precipitation_repair_attempts: int = 6,
        precipitation_repair_timeout: Optional[int] = None,
        dialog_watchdog: bool = True,
        require_dialog_watchdog: bool = False,
        acknowledge_bridge_reprocess: bool = False,
        require_pre_solve: bool = False,
        pre_solve_stop: Literal["poll", "solver_create"] = "poll",
        stall_window: Optional[float] = DEFAULT_STALL_WINDOW,
    ) -> PreprocessResult:
        """
        Preprocess a plan on Windows for Linux execution.

        Runs HEC-RAS with early termination to generate .tmp.hdf, .b##, and .x##
        files required by the Linux RasUnsteady binary. The process is killed when
        the .bco log indicates preprocessing is complete ("Starting Unsteady Flow
        Computations" signal), or when an owned ``RasUnsteady.exe`` descendant has
        started and all three prerequisite files are non-empty. The process-tree
        fallback supports releases that create an empty ``.bco`` file.

        Before either stop mode launches, RAS Commander applies
        ``Write Detailed= 1`` to the plan file. Pre-solve references come
        from the staged plan with detailed logging enabled. Use a project
        copy to preserve the stock plan text.

        The experimental Windows-only ``solver_create`` mode uses the Windows
        debug API to pause at creation of an owned RasUnsteady descendant,
        before it executes. Success requires fresh, quiescent artifacts at
        that event. It records their SHA-256 hashes before any line-ending
        conversion and rejects a run that never creates a solver descendant
        with ``signal_source="no_solver_child"``. This mode requires a native
        temporary handoff and skips point-precipitation repair.

        Before launch, check the selected plan's geometry and flow text files,
        enabled boundary DSS files, enabled initial-condition sources, and
        enabled gridded precipitation sources. A missing required path fails
        with its setting name before preprocessing modifies the project.
        Missing observed-data DSS files produce warnings.

        Small models can finish the simulation before the monitor captures
        the pre-solve handoff. By default a fresh final HDF can substitute
        for the temporary HDF. Set ``require_pre_solve=True`` to require a
        readiness signal and capture of the native temporary HDF.

        Set require_linux_solver_ready=False for native Windows computation:
        that mode stops after the observed event writer exits, checks file
        quiescence after owned cleanup, and validates materialized meteorology.
        The default additionally requires Linux-specific geometry input tables.

        After owned writers stop, success also requires Event Conditions to
        report ``Completed Successfully=True``. Enabled point or gridded rain
        requires a non-empty two-dimensional precipitation ``Values`` dataset.
        Missing completion evidence is rejected, including when copying a fresh
        final HDF. Failure retains artifact paths and readiness-signal details.

        HEC-RAS's own event-condition writer, ``RasProcess.exe
        CompletePreProcess``, can intermittently write no point precipitation
        for identical inputs. It reports "No valid precipitation time-series
        data found for this time-window" and "Error processing Precipitation
        data, exiting...", and Ras.exe then exits 0 before the unsteady
        computation. This was observed in 8 of 47 processes (17%) with HEC-RAS
        6.6 under Wine, and also with 6.4.1; it is not caused by the
        early-stop logic. When a point-precipitation plan fails Event
        Conditions validation and the temporary HDF, ``.b##`` and ``.x##`` are
        all present, this method re-runs only ``RasProcess.exe
        CompletePreProcess <project>.rasmap <plan>.tmp.hdf`` on the same
        temporary HDF, from the project folder, and re-validates after each
        attempt. A repaired file matched a first-try success exactly. Gridded
        precipitation is not repaired this way.

        With HEC-RAS before 6.3, fails without launching HEC-RAS when the plan's
        geometry HDF references a land-cover, infiltration, or sediment file that
        does not exist. Those releases would otherwise skip the geometry and
        write no 2D mesh.

        Unpatched HEC-RAS 7.0.2 and later temporarily receives a project declaration containing only
        this plan. The original project bytes are restored after owned processes
        stop. An unproved stop retains the single-plan file, original backup,
        and claim and fails the result with a recovery diagnostic.
        An exact recognized local CLI patch skips the project transaction;
        the single-plan execution guide records its SHA-256 and tested scope.

        Args:
            plan_number: Plan number to preprocess (e.g., "01", 1).
            ras_object (RasPrj, optional): Optional RasPrj instance. If None, uses global ras.
            max_wait: Optional maximum seconds to wait for preprocessing.
                ``None`` (default) sets no time limit: the call waits until
                HEC-RAS signals readiness, exits, reports a blocking
                error, or stalls (see ``stall_window``), because large
                models can legitimately preprocess for hours. A positive
                number keeps the previous bounded behavior; zero and
                negative values are rejected.
            require_pre_solve: Require a readiness signal and fresh temporary
                HDF, boundary, and geometry preprocessing files from this
                launch. If HEC-RAS finishes first, return failure without
                copying the final HDF to the temporary path (default False).
            pre_solve_stop: Use the default readiness polling (``"poll"``) or
                the experimental Windows-only pause at solver creation
                (``"solver_create"``).
            keep_mesh: Lock all stored 2D meshes before launch. This changes
                the caller's geometry text and geometry HDF in place, even
                if preprocessing later fails. Areas without cells are skipped.
                An inconsistent mesh or no mesh at all prevents launch.
                Check ``result.mesh_locked`` for the lock
                operation and ``result.success`` for preprocessing. A new
                breakline does not reshape a locked mesh.
            clear_existing: Delete stale preprocessing files before running (default True).
            fix_line_endings: Convert .x file CRLF to LF for Linux (default True).
            accept_tcu: Explicitly authorize accepting an exact owned TCU wizard
                during this launch. False by default; acceptance failures block
                preprocessing and receipts are retained in the result.
            acknowledge_bridge_reprocess: Explicitly acknowledge the HEC-RAS
                7.0.2 notice that the geometry preprocessor will be rerun to
                create the internal bridge curves (default False). The same
                owned-only watchdog that ``dialog_watchdog`` starts answers
                that exact dialog with its OK button and records it with
                ``acknowledged=True``; no second watchdog is started. Without
                this flag the watchdog still dismisses the notice like any
                other owned dialog, but does not record it as acknowledged.
                Requires ``dialog_watchdog=True``; combining it with
                ``dialog_watchdog=False`` raises ``ValueError``.
            precipitation_repair_attempts: Maximum ``CompletePreProcess``
                re-runs used to complete point precipitation (default 6; 0
                disables the repair). Repairs stop early on a timeout, a
                legal-dialog block, a launch failure, or surviving processes.
            precipitation_repair_timeout: Seconds allowed for each repair
                attempt. Defaults to ``max_wait``; when both are ``None`` a
                repair attempt has no time limit.
            dialog_watchdog: Run a :class:`DialogWatchdog` from just before
                the HEC-RAS launch until preprocessing returns, as
                ``RasCmdr.compute_plan`` does (default True). It logs and
                dismisses modal Windows dialogs (``#32770``) raised by
                HEC-RAS processes, such as the HEC-RAS 7.0.2 notice that
                runtime conversion of energy-method bridges to lidded cross
                sections has been discontinued, which otherwise blocks
                preprocessing until ``max_wait`` expires. It watches only the
                processes this call launches and their descendants, never
                other HEC-RAS sessions on the host. It never accepts
                the TCU wizard. The watchdog requires pywin32. A launch in
                Windows session 0 without an active watchdog logs a warning.
                psutil is a separate requirement of every preprocessing run,
                whatever this setting: without it ``preprocess_plan`` returns
                a failed result before launching HEC-RAS.
            require_dialog_watchdog: Raise ``RuntimeError`` before launching HEC-RAS
                if the dialog watchdog cannot run (default False).
            stall_window: Seconds without any activity after which a live
                HEC-RAS launch counts as stalled (default 1800, 30 minutes).
                This is not a time limit: a working run never reaches it.
                For the whole window the processes of this launch must stay
                the same, use at most 0.1% of one CPU core (0.05 s for short
                windows), transfer at most 1 MiB and show no window, and no
                file below the project folder may change. Activity, or a
                signal that cannot be read, restarts the window. On a stall
                the call stops only its own processes and fails with
                ``signal_source="native_process_stalled"``. ``None`` turns
                the check off. It is inactive under Wine.

        Returns:
            PreprocessResult: Result with success flag, file paths, and timing.
                Bool-compatible: ``if preprocess_plan("01"):`` works.
                ``precipitation_repair_attempts`` records each repair attempt,
                and ``signal_source`` is ``"completepreprocess_repair"`` when
                a repair completed the temporary HDF. When the process list
                stays unreadable for a bounded number of consecutive attempts,
                ``signal_source`` is ``"process_enumeration_unavailable"`` and
                ``error`` starts with ``PROCESS_ENUMERATION_UNAVAILABLE``.

        Raises:
            ValueError: Invalid options, including a ``stall_window`` that is
                not positive, or ``pre_solve_stop="solver_create"`` outside
                Windows.

        Note:
            Operational errors are captured in PreprocessResult.error.

        Example:
            >>> result = RasPreprocess.preprocess_plan("01")
            >>> if result:
            ...     print(f"tmp.hdf: {result.tmp_hdf_path}")
            ...     print(f".b file: {result.b_file_path}")
            ...     print(f".x file: {result.x_file_path}")
        """
        # A HEC-RAS 7.0.2 single-plan project declaration must be restored on
        # every exit, including exceptions, so the launch lifecycle runs inside
        # one owned try/finally. Result paths release it through make_result;
        # this finally covers only exits that never built a result.
        if not isinstance(keep_mesh, bool):
            raise ValueError("keep_mesh must be a bool")
        if not isinstance(require_pre_solve, bool):
            raise ValueError("require_pre_solve must be a bool")
        if pre_solve_stop not in ("poll", "solver_create"):
            raise ValueError("pre_solve_stop must be 'poll' or 'solver_create'")
        if pre_solve_stop == "solver_create" and sys.platform != "win32":
            raise ValueError("pre_solve_stop='solver_create' is available on Windows only")
        if not isinstance(dialog_watchdog, bool):
            raise ValueError("dialog_watchdog must be a bool")
        if not isinstance(acknowledge_bridge_reprocess, bool):
            raise ValueError("acknowledge_bridge_reprocess must be a bool")
        if acknowledge_bridge_reprocess and not dialog_watchdog:
            raise ValueError(
                "acknowledge_bridge_reprocess=True requires dialog_watchdog=True: "
                "the bridge-reprocess notice is answered by the preprocessing "
                "dialog watchdog"
            )
        stall_window = validate_time_limit(stall_window, "stall_window")
        from ._landcover_association_guard import capture_for_plan, check_for_plan

        # Preprocessing can rebuild the geometry HDF; record its land-cover
        # association first and check it once every owned process has stopped.
        landcover_before = capture_for_plan(
            plan_number, ras_object if ras_object is not None else ras
        )
        lifecycle = SinglePlanLaunchLifecycle()
        with ExitStack() as cleanup:
            try:
                result = RasPreprocess._preprocess_plan_lifecycle(
                    plan_number,
                    ras_object,
                    max_wait,
                    clear_existing,
                    fix_line_endings,
                    require_linux_solver_ready,
                    keep_mesh=keep_mesh,
                    accept_tcu=accept_tcu,
                    precipitation_repair_attempts=precipitation_repair_attempts,
                    precipitation_repair_timeout=precipitation_repair_timeout,
                    require_pre_solve=require_pre_solve,
                    pre_solve_stop=pre_solve_stop,
                    stall_window=stall_window,
                    lifecycle=lifecycle,
                    cleanup=cleanup,
                    dialog_watchdog=dialog_watchdog,
                    require_dialog_watchdog=require_dialog_watchdog,
                    acknowledge_bridge_reprocess=acknowledge_bridge_reprocess,
                )
            finally:
                if lifecycle.pending:
                    lifecycle.finish()
        landcover_record = check_for_plan(landcover_before, operation="preprocessing")
        if landcover_record is not None:
            result.landcover_association = landcover_record
        return result

    @staticmethod
    def _release_gate_when_visible(gate, launcher_pid: int) -> bool:
        """Release a launch gate once the launcher has started HEC-RAS.

        The owned launcher is a Python process, which the Rust route's process
        inventory does not list. The gate therefore stays held until a process
        that the inventory lists exists below the launcher. Without that proof
        the gate is kept; the caller releases it when the launch has ended.
        """
        if gate is None or not gate.held:
            return False
        from ._process_inspection import _RAS_PROCESS_NAMES

        try:
            import psutil

            children = psutil.Process(launcher_pid).children(recursive=True)
        except Exception as exc:
            logger.debug("Could not list the HEC-RAS launcher's processes: %s", exc)
            return False
        for child in children:
            try:
                name = child.name()
            except Exception:
                continue
            if name.casefold() in _RAS_PROCESS_NAMES:
                gate.release()
                return True
        return False

    @staticmethod
    def _owned_dialog_blocking_reason(watchdog) -> Optional[str]:
        """Report an owned dialog that survived repeated dismissal scans."""
        if watchdog is None or not hasattr(watchdog, "blocking_dialogs"):
            return None
        try:
            dialogs = watchdog.blocking_dialogs()
        except Exception as exc:
            logger.debug("Could not read owned blocking dialogs: %s", exc)
            return None
        if not dialogs:
            return None
        from ._legacy_bridge_preflight import blocking_dialog_message

        return blocking_dialog_message(tuple(dialogs))

    @staticmethod
    def _preprocess_plan_lifecycle(
        plan_number: Union[str, Number],
        ras_object=None,
        max_wait: Optional[float] = None,
        clear_existing: bool = True,
        fix_line_endings: bool = True,
        require_linux_solver_ready: bool = True,
        *,
        keep_mesh: bool = False,
        accept_tcu: bool = False,
        precipitation_repair_attempts: int = 6,
        precipitation_repair_timeout: Optional[int] = None,
        require_pre_solve: bool = False,
        pre_solve_stop: Literal["poll", "solver_create"] = "poll",
        stall_window: Optional[float] = DEFAULT_STALL_WINDOW,
        lifecycle: SinglePlanLaunchLifecycle,
        cleanup: ExitStack,
        dialog_watchdog: bool,
        require_dialog_watchdog: bool,
        acknowledge_bridge_reprocess: bool,
    ) -> PreprocessResult:
        """Run one owned preprocessing launch; see :meth:`preprocess_plan`."""
        if not isinstance(require_linux_solver_ready, bool):
            raise ValueError("require_linux_solver_ready must be a bool")
        if not isinstance(accept_tcu, bool):
            raise ValueError("accept_tcu must be a bool")
        max_wait = validate_time_limit(max_wait, "max_wait")
        start_time = time.time()
        started_monotonic = time.monotonic() if accept_tcu else 0.0
        tcu_receipts = []
        solver_evidence = {}
        stop_at_creation = pre_solve_stop == "solver_create"

        mesh_locked = False

        def make_result(**values):
            values['mesh_locked'] = mesh_locked
            values.update(solver_evidence)
            if accept_tcu:
                result = PreprocessResult(**values, tcu_acceptance_receipts=list(tcu_receipts))
            else:
                result = PreprocessResult(**values)
            if lifecycle.pending:
                # Every result path passes here, so the HEC-RAS 7.0.2
                # single-plan declaration is restored before the caller sees
                # the result. A restoration that cannot be proved fails the
                # result and carries the recovery path.
                outcome = lifecycle.finish()
                if outcome is not None and not outcome.ok:
                    error = outcome.detail
                    if result.error:
                        error = f"{result.error}. {error}"
                    result = dataclasses.replace(result, success=False, error=error)
            return result

        ras_obj = ras_object if ras_object is not None else ras

        # Normalize plan number
        if isinstance(plan_number, Number):
            plan_num = f"{int(plan_number):02d}"
        else:
            plan_num = str(plan_number).zfill(2)

        try:
            ras_obj.check_initialized()
        except Exception as e:
            return make_result(
                success=False, plan_number=plan_num,
                error=f"Project not initialized: {e}",
                elapsed_seconds=time.time() - start_time,
            )

        project_folder = Path(ras_obj.project_folder)
        project_name = ras_obj.project_name

        # Get geometry number from plan_df (DataFrame-first), fallback to file parsing
        geometry_number = None
        flow_path = None
        # A missing (None) or empty plan_df is a normal state for partially
        # initialized ras objects; fall back to parsing the plan file instead.
        plan_df = getattr(ras_obj, 'plan_df', None)
        try:
            if plan_df is None or plan_df.empty:
                plan_rows = None
            else:
                plan_rows = plan_df[plan_df['plan_number'] == plan_num]
            if plan_rows is not None and not plan_rows.empty:
                plan_row = plan_rows.iloc[0]
                geom_ref = str(plan_row.get('Geom File'))
                m = re.search(r'(\d+)', geom_ref)
                if m:
                    geometry_number = m.group(1)
                flow_ref = plan_row.get('Flow Path')
                if isinstance(flow_ref, (str, Path)) and flow_ref:
                    flow_path = Path(flow_ref)
        except (AttributeError, KeyError):
            pass

        if geometry_number is None:
            plan_path = RasPlan.get_plan_path(plan_num, ras_obj)
            if plan_path:
                geometry_number = RasPreprocess._extract_geometry_number(Path(plan_path))
            if geometry_number is None:
                return make_result(
                    success=False, plan_number=plan_num,
                    error=f"Could not determine geometry number for plan {plan_num}",
                    elapsed_seconds=time.time() - start_time,
                )

        logger.debug(f"Plan {plan_num} uses geometry g{geometry_number}")

        # Build file paths
        tmp_hdf = project_folder / f"{project_name}.p{plan_num}.tmp.hdf"
        hdf_file = project_folder / f"{project_name}.p{plan_num}.hdf"
        b_file = project_folder / f"{project_name}.b{plan_num}"
        x_file = project_folder / f"{project_name}.x{geometry_number}"
        plan_file = project_folder / f"{project_name}.p{plan_num}"
        prj_file = project_folder / f"{project_name}.prj"

        # Validate plan file exists
        if not plan_file.exists():
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                error=f"Plan file not found: {plan_file}",
                elapsed_seconds=time.time() - start_time,
            )

        # Validate project file exists
        if not prj_file.exists():
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                error=f"Project file not found: {prj_file}",
                elapsed_seconds=time.time() - start_time,
            )

        # Another launch may have reduced the project file to its own plan.
        try:
            ensure_project_available(prj_file)
        except SinglePlanProjectError as e:
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                error=f"Could not launch HEC-RAS preprocessing: {e}",
                elapsed_seconds=time.time() - start_time,
            )

        from ._preprocess_inputs import _missing_preprocess_inputs

        try:
            missing_inputs = _missing_preprocess_inputs(
                prj_file, plan_file,
                project_folder / f"{project_name}.g{geometry_number}",
                flow_path,
            )
        except OSError as exc:
            return make_result(
                success=False, plan_number=plan_num, geometry_number=geometry_number,
                error=f"Could not check preprocessing input files. {exc}",
                elapsed_seconds=time.time() - start_time,
            )
        if missing_inputs:
            return make_result(
                success=False, plan_number=plan_num, geometry_number=geometry_number,
                error="Missing preprocessing input files. Restore " + ", ".join(missing_inputs),
                elapsed_seconds=time.time() - start_time,
            )

        precipitation_mode = (
            RasPreprocess._plan_precipitation_mode(
                plan_file,
                project_folder,
                project_name,
            )
        )
        requires_gridded_precipitation = precipitation_mode == "gridded"

        hdf_state_before = None
        if hdf_file.is_file():
            hdf_stat = hdf_file.stat()
            hdf_state_before = (hdf_stat.st_size, hdf_stat.st_mtime_ns)

        # Get HEC-RAS executable
        ras_exe = ras_obj.ras_exe_path
        if not ras_exe or not Path(ras_exe).exists():
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                error=f"HEC-RAS executable not found: {ras_exe}",
                elapsed_seconds=time.time() - start_time,
            )

        # Before 6.3, HEC-RAS skips the geometry without an error when a
        # referenced land-classification file is missing, leaving no 2D mesh
        # in the plan HDF. Refuse to run rather than report that as success.
        if RasPreprocess._skips_geometry_without_land_classification(ras_exe):
            geom_hdf = project_folder / f"{project_name}.g{geometry_number}.hdf"
            missing_files = RasPreprocess._missing_land_classification_files(geom_hdf)
            if missing_files:
                return make_result(
                    success=False, plan_number=plan_num,
                    geometry_number=geometry_number,
                    error=(
                        f"Geometry g{geometry_number} references files that do not "
                        f"exist: {'; '.join(missing_files)}. HEC-RAS "
                        f"{Path(ras_exe).parent.name} skips the geometry when they "
                        "are missing. Restore them or update the geometry's "
                        "associations before preprocessing."
                    ),
                    elapsed_seconds=time.time() - start_time,
                )

        from ._legacy_bridge_preflight import legacy_bridge_conversion_blocker
        bridge_blocker = legacy_bridge_conversion_blocker(plan_file, ras_exe=ras_exe)
        if bridge_blocker:
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                error=bridge_blocker,
                elapsed_seconds=time.time() - start_time,
            )

        supervision_error = RasPreprocess._tcu_supervision_availability_error()
        if supervision_error:
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                error=supervision_error,
                elapsed_seconds=time.time() - start_time,
            )

        # The same owned watchdog handles the launch and any repair processes.
        watchdog_options = {}
        if acknowledge_bridge_reprocess:
            watchdog_options = dict(allowed_dialog=_BRIDGE_REPROCESS_DIALOG, dismiss_others=True)
        watchdog = _start_launch_dialog_watchdog(
            enabled=dialog_watchdog,
            required=require_dialog_watchdog,
            operation="preprocessing",
            plan_number=plan_num,
            **watchdog_options,
        )
        if watchdog is not None:
            cleanup.callback(watchdog.stop)

        # The geometry's advisory exclusion: never launch while the
        # experimental Rust preprocessing route writes this geometry. It is
        # taken before any project file changes and held until Ras.exe is
        # visible to the Rust route's process inventory (see
        # _release_gate_when_visible), or until this call returns.
        launch_gate = None
        try:
            launch_gate = acquire_launch_gate(
                project_folder, project_name, geometry_number,
                owner="RasPreprocess.preprocess_plan",
                purpose=f"preprocessing launch of plan {plan_num}",
                wait=as_limit(remaining_budget(max_wait, time.time() - start_time)),
            )
        except (GeometryExclusionHeldError, GeometryExclusionUnavailableError) as e:
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                timed_out=isinstance(e, GeometryExclusionHeldError),
                error=f"Could not launch HEC-RAS preprocessing: {e}",
                elapsed_seconds=time.time() - start_time,
            )
        launch_limit = max_wait
        if launch_gate is not None:
            cleanup.callback(launch_gate.release)
            if max_wait is not None and launch_gate.waited_seconds:
                # Waiting for another owner spends the caller's budget.
                launch_limit = max_wait - launch_gate.waited_seconds
                if launch_limit <= 0:
                    return make_result(
                        success=False,
                        plan_number=plan_num,
                        geometry_number=geometry_number,
                        timed_out=True,
                        error=(
                            f"Preprocessing used its {describe_limit(max_wait)} waiting "
                            f"for geometry g{geometry_number}; HEC-RAS was not launched"
                        ),
                        elapsed_seconds=time.time() - start_time,
                    )

        if keep_mesh:
            from .geom import GeomStorage

            try:
                if RasPreprocess._extract_geometry_number(plan_file) != geometry_number:
                    raise ValueError("Plan geometry differs from project metadata. Reload the project.")
                GeomStorage.lock_2d_mesh(project_folder / f"{project_name}.g{geometry_number}")
                mesh_locked = True
            except (OSError, ValueError, ImportError) as exc:
                return make_result(
                    success=False, plan_number=plan_num, geometry_number=geometry_number,
                    error=f"Cannot lock the stored 2D mesh: {exc}",
                    elapsed_seconds=time.time() - start_time,
                )

        # HEC-RAS 7.0.2+ computes the project's listed plans in order and
        # ignores the plan argument and Current Plan. Expose only the
        # requested plan for this owned launch; make_result and the enclosing
        # finally restore the original project bytes.
        if single_plan_project_required(
            ras_exe_path=ras_exe,
            ras_version=getattr(ras_obj, "ras_version", None),
        ):
            lifecycle.transaction = SinglePlanProjectTransaction(
                prj_file,
                plan_num,
                launch_owner="RasPreprocess.preprocess_plan",
            )
            try:
                lifecycle.transaction.apply()
            except SinglePlanProjectError as e:
                release = release_label(
                    ras_exe_path=ras_exe,
                    ras_version=getattr(ras_obj, "ras_version", None),
                )
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    error=(
                        f"Could not expose plan {plan_num} as the only HEC-RAS "
                        f"{release} project plan: {e}"
                    ),
                    elapsed_seconds=time.time() - start_time,
                )

        # Clear existing preprocessing files
        if clear_existing:
            RasPreprocess._clear_preprocessing_files(
                project_folder, project_name, plan_num, geometry_number
            )

        artifact_baseline = {
            path: RasPreprocess._artifact_state(path)
            for path in (tmp_hdf, b_file, x_file, hdf_file)
        }

        BcoMonitor.enable_detailed_logging(plan_file)

        # Keep a Python launcher alive while the GUI-subsystem Ras.exe runs.
        # This provides a stable job-owned ancestry under native Windows and
        # Windows Python hosted by Wine.
        launcher = (
            "import subprocess,sys; "
            "ras_exe,command_line=sys.argv[1:3]; "
            "raise SystemExit(subprocess.call(command_line, "
            "executable=ras_exe, shell=False))"
        )
        try:
            compute_command_line = RasPreprocess._ras_compute_command_line(
                ras_exe,
                prj_file,
                plan_file,
            )
        except ValueError as e:
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                error=f"Could not launch HEC-RAS preprocessing: {e}",
                elapsed_seconds=time.time() - start_time,
            )
        cmd = [
            sys.executable,
            "-c",
            launcher,
            str(ras_exe),
            compute_command_line,
        ]
        logger.info("Starting HEC-RAS preprocessing for plan %s", plan_num)
        logger.debug("Command: %s", compute_command_line if stop_at_creation else cmd)

        # Exact launch-owned processes seen by earlier successful
        # inventories, so cleanup can still stop them if the process list
        # later becomes unreadable.
        known_owned: Dict[Tuple[int, float], object] = {}

        def remember_owned(inventory) -> List[object]:
            exact = [
                (candidate, info) for candidate, info in inventory
                if RasPreprocess._is_exact_preprocess_root(
                    info, prj_file, plan_file, tmp_hdf, start_time,
                )
            ]
            for candidate, info in exact:
                known_owned[(int(info["pid"]), float(info["create_time"]))] = candidate
            return [candidate for candidate, _info in exact]

        def exact_roots() -> Optional[List[object]]:
            inventory = RasPreprocess._preprocess_process_inventory()
            return None if inventory is None else remember_owned(inventory)

        def stall_check(process, executable=ras_exe):
            return start_stall_check(
                stall_window,
                root_pid=process.pid,
                started_at=start_time,
                project_folder=project_folder,
                executable=executable,
                exact_roots=exact_roots,
            )

        def launch_dialog_probe(process, *, direct_ras_launch=False):
            if watchdog is not None:
                watchdog.add_pid(process.pid)
            launch_create_time = None
            if accept_tcu:
                try:
                    import psutil

                    launch_create_time = float(psutil.Process(process.pid).create_time())
                except Exception as exc:
                    # A missing identity never authorizes assent.
                    logger.warning("Could not capture explicit TCU launch identity: %s", exc)
            tcu_acceptance_state = {}
            tcu_options = {"direct_ras_launch": True} if direct_ras_launch else {}

            def probe():
                return (
                    RasPreprocess._preprocessing_tcu_probe(
                        process, accept_tcu=accept_tcu,
                        launch_create_time=launch_create_time, ras_exe=ras_exe,
                        deadline=deadline_after(started_monotonic, max_wait),
                        receipts=tcu_receipts, acceptance_state=tcu_acceptance_state,
                        **tcu_options,
                    )
                    or _blocking_form_reason(watchdog)
                    # An active TCU acceptance owns its own window.
                    or (None if accept_tcu else RasPreprocess._owned_dialog_blocking_reason(watchdog))
                )

            return probe

        if stop_at_creation:
            from ._solver_creation_debug import _SolverCreationRun

            debug_run = _SolverCreationRun()
            lifecycle.prove_quiescent = lambda: debug_run.shutdown_confirmed
            artifacts = (tmp_hdf, b_file, x_file)
            captured_states = None

            def supervise_direct_launch(process):
                # Ras.exe itself is the launched process, so it is visible.
                if launch_gate is not None:
                    launch_gate.release()
                dialog_condition = launch_dialog_probe(process, direct_ras_launch=True)
                stalled = stall_check(process)
                return lambda: dialog_condition() or stalled()

            def capture(deadline, cancelled=None):
                nonlocal captured_states
                hashes, captured_states = RasPreprocess._hash_solver_creation_handoff(
                    artifacts, artifact_baseline, deadline, cancelled,
                )
                return hashes

            try:
                debug_stop = debug_run.run(
                    compute_command_line, str(ras_exe), str(project_folder),
                    deadline_after(time.monotonic(), launch_limit),
                    supervise_direct_launch,
                    capture,
                )
            except OSError as exc:
                return make_result(
                    success=False, plan_number=plan_num, geometry_number=geometry_number,
                    signal_source="solver_create_debug_error",
                    shutdown_confirmed=debug_run.shutdown_confirmed,
                    error=f"Windows solver-creation supervision failed: {exc}",
                    elapsed_seconds=time.time() - start_time,
                )
            solver_evidence.update(
                solver_pid=debug_stop.solver_pid,
                solver_created_at=debug_stop.solver_created_at,
                artifact_sha256=debug_stop.artifact_sha256 or {},
                shutdown_confirmed=debug_run.shutdown_confirmed,
            )
            if debug_stop.error:
                return make_result(
                    success=False, plan_number=plan_num, geometry_number=geometry_number,
                    signal_source=debug_stop.signal_source,
                    timed_out=debug_stop.timed_out,
                    error=debug_stop.error,
                    elapsed_seconds=time.time() - start_time,
                )
            if captured_states != tuple(RasPreprocess._artifact_state(path) for path in artifacts):
                return make_result(
                    success=False, plan_number=plan_num, geometry_number=geometry_number,
                    signal_source=debug_stop.signal_source,
                    error="Preprocessing artifacts changed between solver creation and owned shutdown",
                    elapsed_seconds=time.time() - start_time,
                )
            signal_source = debug_stop.signal_source
            signal_detected = True
            logger.debug(
                "Captured preprocessing artifacts for plan %s at solver creation (PID %s)",
                plan_num, debug_stop.solver_pid,
            )
        else:
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    cwd=str(project_folder),
                    shell=False,
                )
            except OSError as e:
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    error=f"Could not launch HEC-RAS preprocessing: {e}",
                    elapsed_seconds=time.time() - start_time,
                )

            def stop_exact_residue():
                return RasPreprocess._terminate_exact_preprocess_residue(
                    project_file=prj_file,
                    plan_file=plan_file,
                    tmp_hdf=tmp_hdf,
                    started_at=start_time,
                    known_processes=tuple(known_owned.values()),
                )

            def _owned_launch_quiescent() -> bool:
                # Restore the project only after the owned launcher and any
                # exact-plan residue from this launch window are stopped.
                if process.poll() is None:
                    RasPreprocess._terminate_process_tree(process)
                _stopped, surviving = stop_exact_residue()
                return process.poll() is not None and not surviving

            def stop_exact_launch(error: str) -> Tuple[bool, str]:
                # A failed handoff must not leave a detached exact-plan
                # writer holding model files. Stop only processes proven to
                # belong to this launch, and report when that cannot be
                # proved (for example, when process inventory keeps failing).
                if process.poll() is None:
                    RasPreprocess._terminate_process_tree(process)
                stopped, surviving = stop_exact_residue()
                if stopped:
                    logger.warning(
                        "Stopped exact-plan preprocessing residue for plan "
                        "%s after a failed handoff: %s",
                        plan_num,
                        ", ".join(str(pid) for pid in stopped),
                    )
                if surviving or process.poll() is None:
                    detail = (
                        RasPreprocess._describe_surviving_processes(surviving)
                        if surviving else "the launcher did not exit"
                    )
                    error = (
                        f"{error.rstrip('.')}. PREPROCESS_SHUTDOWN_UNCONFIRMED: "
                        "shutdown of exact launch-owned HEC-RAS processes could "
                        f"not be proved ({detail})."
                    )
                    return False, error
                return True, error

            lifecycle.prove_quiescent = _owned_launch_quiescent
            dialog_condition = launch_dialog_probe(process)
            stalled = stall_check(process)

            gridded_stability_state: Dict[str, object] = {}

            def blocking_condition() -> Optional[str]:
                RasPreprocess._release_gate_when_visible(launch_gate, process.pid)
                return dialog_condition() or (
                    RasPreprocess._enumeration_failure_reason(
                        gridded_stability_state
                    )
                ) or stalled()

            solver_started = lambda: RasPreprocess._unsteady_compute_started(
                process.pid,
                tmp_hdf,
                b_file,
                x_file,
                artifact_baseline=artifact_baseline,
            )
            if requires_gridded_precipitation:
                alternate_signal_condition = lambda: (
                    RasPreprocess._completepreprocess_handoff_ready(
                        tmp_hdf,
                        b_file,
                        x_file,
                        gridded_stability_state,
                        started_at=start_time,
                        artifact_baseline=artifact_baseline,
                        solver_started=solver_started,
                        defer_stat_quiescence=not require_linux_solver_ready,
                        observe_inventory=remember_owned,
                    )
                )
                alternate_signal_description = (
                    "an exited native writer or a witnessed owned solver start; "
                    "stopping before post-cleanup artifact quiescence"
                )
            else:
                alternate_signal_condition = lambda: (
                    RasPreprocess._unsteady_compute_started(
                        process.pid,
                        tmp_hdf,
                        b_file,
                        x_file,
                        artifact_baseline=artifact_baseline,
                    )
                )
                alternate_signal_description = (
                    "owned RasUnsteady.exe startup with complete preprocessing "
                    "artifacts"
                )

            # Monitor .bco file for preprocessing completion signal
            monitor = BcoMonitor(
                project_path=project_folder,
                plan_number=plan_num,
                project_name=project_name,
                signal_string="Starting Unsteady Flow Computations",
                max_wait_seconds=launch_limit,
                blocking_condition=blocking_condition,
                alternate_signal_condition=alternate_signal_condition,
                alternate_signal_description=alternate_signal_description,
            )

            # The bridge-reprocess acknowledgement, when requested, is handled
            # by the single launch watchdog started above.
            try:
                signal_detected = monitor.monitor_until_signal(process)
            except BaseException:
                # BcoMonitor re-raises probe programming errors (and an
                # interrupt can arrive here). Stop the owned launch before the
                # exception leaves, so a failed probe never orphans HEC-RAS.
                try:
                    _owned_launch_quiescent()
                except Exception as cleanup_exc:
                    logger.error(
                        "Could not stop the owned HEC-RAS launch for plan %s "
                        "after a monitoring failure: %s",
                        plan_num,
                        cleanup_exc,
                    )
                raise
            blocked_reason = getattr(monitor, "blocked_reason", None)
            if not blocked_reason and not signal_detected:
                # HEC-RAS can exit between the last probe and the exit check.
                blocked_reason = _blocking_form_reason(watchdog)
            monitor_source = getattr(monitor, "signal_source", None)
            signal_source = (
                (
                    "completepreprocess_writer_quiescent"
                    if requires_gridded_precipitation
                    else "owned_process_artifacts"
                )
                if monitor_source == "alternate"
                else monitor_source
            )
            if signal_detected and signal_source is None:
                signal_source = "bco"

            if blocked_reason and blocked_reason.startswith(
                (RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE, STALL_ERROR)
            ):
                shutdown_confirmed, error = stop_exact_launch(blocked_reason)
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    signal_source=(
                        STALL_SIGNAL
                        if blocked_reason.startswith(STALL_ERROR)
                        else RasPreprocess._PROCESS_ENUMERATION_SIGNAL
                    ),
                    error=error,
                    shutdown_confirmed=shutdown_confirmed,
                    elapsed_seconds=time.time() - start_time,
                )

            if blocked_reason:
                if process.poll() is None:
                    RasPreprocess._terminate_process_tree(process)
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    signal_source="blocked_legal_dialog",
                    error=blocked_reason,
                    elapsed_seconds=time.time() - start_time,
                )

            # The BCO marker is written before the owned RasUnsteady process is
            # guaranteed to have started. That distinction matters for gridded
            # precipitation: the BCO marker is telemetry, not proof that it is
            # safe to open or stop around the temporary HDF.  A native
            # CompletePreProcess writer can continue after it.  Keep polling only
            # process metadata and filesystem stat state until an observed writer
            # exits; no HDF inspection occurs in this active-engine loop.
            if (
                signal_detected
                and signal_source == "bco"
                and requires_gridded_precipitation
                and process.poll() is None
            ):
                readiness_deadline = deadline_after(start_time, max_wait)
                # A fast launcher can exit during the required writer/stat quiet
                # period. Keep checking the observed writer's quiescence after
                # that exit; launcher lifetime is not the readiness criterion.
                handoff_ready, handoff_failure = (
                    RasPreprocess._wait_for_bco_writer_handoff(
                        process,
                        readiness_deadline,
                        lambda launcher_exited: (
                            RasPreprocess._completepreprocess_handoff_ready(
                                tmp_hdf,
                                b_file,
                                x_file,
                                gridded_stability_state,
                                started_at=start_time,
                                artifact_baseline=artifact_baseline,
                                solver_started=solver_started,
                                allow_completed_hdf=launcher_exited,
                                defer_stat_quiescence=True,
                                observe_inventory=remember_owned,
                            )
                        ),
                        lambda: RasPreprocess._exact_launch_processes_alive(
                            project_file=prj_file,
                            plan_file=plan_file,
                            tmp_hdf=tmp_hdf,
                            started_at=start_time,
                        ),
                        inspection_failure=lambda: (
                            RasPreprocess._enumeration_failure_reason(
                                gridded_stability_state
                            )
                            or stalled()
                        ),
                    )
                )
                if handoff_ready:
                    signal_source = "bco_completepreprocess_writer_quiescent"
                    logger.info(
                        "Observed CompletePreProcess writer exited; stopping "
                        "before post-cleanup artifact quiescence"
                    )
                elif handoff_failure is not None:
                    shutdown_confirmed, error = stop_exact_launch(handoff_failure)
                    return make_result(
                        success=False,
                        plan_number=plan_num,
                        geometry_number=geometry_number,
                        signal_source=(
                            RasPreprocess._PROCESS_ENUMERATION_SIGNAL
                            if handoff_failure.startswith(
                                RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE
                            )
                            else STALL_SIGNAL
                            if handoff_failure.startswith(STALL_ERROR)
                            else "launch_exited_without_handoff"
                        ),
                        error=error,
                        shutdown_confirmed=shutdown_confirmed,
                        elapsed_seconds=time.time() - start_time,
                    )

                if signal_source == "bco":
                    shutdown_confirmed, error = stop_exact_launch(
                        "HEC-RAS reported the BCO computation-start marker, but an "
                        "exact launch-owned CompletePreProcess writer was not "
                        "observed to exit with quiescent artifacts before the "
                        f"preprocessing timeout ({describe_limit(max_wait)})."
                    )
                    return make_result(
                        success=False,
                        plan_number=plan_num,
                        geometry_number=geometry_number,
                        signal_source="timeout",
                        timed_out=True,
                        error=error,
                        shutdown_confirmed=shutdown_confirmed,
                        elapsed_seconds=time.time() - start_time,
                    )

            # Terminate process tree
            process_was_running = process.poll() is None
            if process_was_running:
                RasPreprocess._terminate_process_tree(process)
                if not signal_detected:
                    return make_result(
                        success=False,
                        plan_number=plan_num,
                        geometry_number=geometry_number,
                        signal_source="timeout",
                        timed_out=True,
                        error=(
                            "Preprocessing timed out after "
                            f"{describe_limit(max_wait)} before a readiness signal"
                        ),
                        elapsed_seconds=time.time() - start_time,
                    )
                logger.debug("Preprocessing signal detected; terminating HEC-RAS")
            elif signal_detected:
                logger.debug("Preprocessing complete; HEC-RAS process already exited")
            else:
                logger.warning(f"Process exited with code {process.returncode} before signal detected")
                signal_source = "natural_completion"
                if process.returncode not in (0, None):
                    return make_result(
                        success=False,
                        plan_number=plan_num,
                        geometry_number=geometry_number,
                        signal_source=signal_source,
                        error=(
                            "HEC-RAS exited with code "
                            f"{process.returncode} before a readiness signal"
                        ),
                        elapsed_seconds=time.time() - start_time,
                    )

            # Ras.exe is a GUI-subsystem launcher. On some HEC-RAS 7.x runs the
            # Python-owned launcher exits after spawning CompletePreProcess even
            # though an exact-plan Ras.exe/RasProcess.exe tree is still alive. In
            # that state ``process.poll()`` cannot prove quiescence, and the next
            # compute correctly refuses to replace artifacts that may still be
            # open. Clean only processes from this launch window whose command
            # lines contain the exact project+plan pair or the exact temporary HDF.
            stopped_residue, surviving_residue = stop_exact_residue()
            if stopped_residue:
                logger.info(
                    "Stopped detached HEC-RAS preprocessing residue for plan %s: %s",
                    plan_num,
                    ", ".join(str(pid) for pid in stopped_residue),
                )
            if -1 in surviving_residue:
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    signal_source=RasPreprocess._PROCESS_ENUMERATION_SIGNAL,
                    error=(
                        f"{RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE}: "
                        "the process list could not be read after "
                        "preprocessing, so shutdown of the exact launch-owned "
                        "HEC-RAS processes could not be verified ("
                        + RasPreprocess._describe_surviving_processes(
                            surviving_residue
                        )
                        + ")"
                    ),
                    shutdown_confirmed=False,
                    elapsed_seconds=time.time() - start_time,
                )
            if surviving_residue:
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    signal_source=signal_source,
                    error=(
                        "Exact-plan HEC-RAS preprocessing processes remained active "
                        "after cleanup: "
                        + ", ".join(str(pid) for pid in surviving_residue)
                    ),
                    elapsed_seconds=time.time() - start_time,
                )

        if (
            not stop_at_creation
            and requires_gridded_precipitation
            and not RasPreprocess._wait_stopped_artifacts_quiet(
                (tmp_hdf if tmp_hdf.is_file() else hdf_file, b_file, x_file),
            )
        ):
            return make_result(
                success=False, plan_number=plan_num, geometry_number=geometry_number,
                signal_source=signal_source,
                error="Stopped preprocessing artifacts did not become quiescent before HDF validation",
                elapsed_seconds=time.time() - start_time,
            )

        # If the process completed fully and wrote a new/changed final HDF but
        # no .tmp.hdf, use that fresh file as the Linux preprocessing input.
        # Never mistake an unchanged pre-existing final result for new output.
        full_result_copied = False
        hdf_state_after = None
        if hdf_file.is_file():
            hdf_stat = hdf_file.stat()
            hdf_state_after = (hdf_stat.st_size, hdf_stat.st_mtime_ns)
        fresh_final_hdf = (
            hdf_state_after is not None
            and hdf_state_after[0] > 0
            and hdf_state_after != hdf_state_before
        )
        use_full_result = not stop_at_creation and not tmp_hdf.exists() and fresh_final_hdf
        if require_pre_solve and (use_full_result or not signal_detected):
            exit_detail = (
                "HEC-RAS completed before the pre-solve signal could be used"
                if fresh_final_hdf else "HEC-RAS exited before a pre-solve signal"
            )
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                signal_source=signal_source,
                error=f"{exit_detail}, so no strict pre-solve bundle was captured.",
                elapsed_seconds=time.time() - start_time,
            )
        if require_pre_solve and not RasPreprocess._preprocessing_artifacts_ready(
            tmp_hdf, b_file, x_file, artifact_baseline=artifact_baseline,
        ):
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                signal_source=signal_source,
                error="The readiness signal arrived without fresh pre-solve artifacts.",
                elapsed_seconds=time.time() - start_time,
            )
        if use_full_result:
            logger.warning(
                "Full simulation completed before early termination; copying %s to %s",
                hdf_file.name,
                tmp_hdf.name,
            )
            shutil.copy2(hdf_file, tmp_hdf)
            full_result_copied = True
            signal_source = "full_result_copy"

        # Verify all three prerequisite files exist and are non-empty
        missing = []
        if not tmp_hdf.exists() or tmp_hdf.stat().st_size == 0:
            missing.append(f".p{plan_num}.tmp.hdf")
        if not b_file.exists() or b_file.stat().st_size == 0:
            missing.append(f".b{plan_num}")
        if not x_file.exists() or x_file.stat().st_size == 0:
            missing.append(f".x{geometry_number}")

        if missing:
            return make_result(
                success=False, plan_number=plan_num,
                geometry_number=geometry_number,
                signal_source=signal_source,
                full_result_copied=full_result_copied,
                error=f"Preprocessing did not generate: {', '.join(missing)}",
                elapsed_seconds=time.time() - start_time,
            )

        if requires_gridded_precipitation:
            materialized, detail = (
                RasPreprocess._validate_materialized_gridded_precipitation(
                    tmp_hdf
                )
            )
            if not materialized:
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    tmp_hdf_path=tmp_hdf,
                    b_file_path=b_file,
                    x_file_path=x_file,
                    signal_source=signal_source,
                    full_result_copied=full_result_copied,
                    error=(
                        "Gridded precipitation is configured, but HEC-RAS "
                        "preprocessing did not create structurally materialized "
                        f"precipitation in {tmp_hdf.name}: {detail}. Imported "
                        "Raster Data alone is not solver-ready."
                    ),
                    elapsed_seconds=time.time() - start_time,
                )

        # Read only after owned writers have stopped, including natural exits.
        # Non-empty prerequisite files alone do not prove completed event data.
        try:
            import h5py
            from ._preprocess_validation import _event_condition_errors
            from ._preprocess_validation import _hdf_ras_major_version

            with h5py.File(tmp_hdf, "r") as hdf:
                event_errors = _event_condition_errors(hdf, precipitation_mode)
                ras_major = _hdf_ras_major_version(hdf)
            hdf_readable = True
            compatibility_errors = []
            if ras_major is not None and ras_major < 6:
                c_file = project_folder / f"{project_name}.c{geometry_number}"
                if not c_file.is_file() or c_file.stat().st_size == 0:
                    compatibility_errors.append(
                        f"HEC-RAS {ras_major}.x preprocessing did not write {c_file.name}"
                    )
        except Exception as exc:
            from .fast_hdf import reraise_required

            reraise_required(exc)
            event_errors = [f"could not validate Event Conditions: {exc}"]
            hdf_readable = False
            compatibility_errors = []

        repair_attempts: List[Dict[str, Any]] = []
        repair_note = None
        if (
            event_errors
            and not stop_at_creation
            and precipitation_mode == "point"
            and int(precipitation_repair_attempts or 0) > 0
            and hdf_readable
            and not full_result_copied
            and RasPreprocess._preprocessing_artifacts_ready(tmp_hdf, b_file, x_file)
        ):
            repaired, repair_attempts, repair_errors, repair_note = (
                RasPreprocess._repair_point_precipitation(
                    ras_exe=Path(ras_exe),
                    project_folder=project_folder,
                    project_name=project_name,
                    prj_file=prj_file,
                    plan_file=plan_file,
                    tmp_hdf=tmp_hdf,
                    precipitation_mode=precipitation_mode,
                    max_attempts=int(precipitation_repair_attempts),
                    watchdog=watchdog,
                    stall_check=stall_check,
                    timeout_seconds=(
                        max_wait
                        if precipitation_repair_timeout is None
                        else precipitation_repair_timeout
                    ),
                )
            )
            if repaired:
                logger.info(
                    "Point precipitation for plan %s completed by "
                    "CompletePreProcess repair attempt %d (initial signal: %s)",
                    plan_num,
                    len(repair_attempts),
                    signal_source,
                )
                event_errors = []
                signal_source = "completepreprocess_repair"
            elif repair_attempts:
                event_errors = repair_errors or event_errors

        reference_line_errors = []
        reference_line_timed_out = False
        if hdf_readable and not event_errors and not compatibility_errors:
            from .geom import _reference_line_connectivity as connectivity

            if connectivity.uses_guarded_wine_completion(ras_exe):
                geom_text = project_folder / f"{project_name}.g{geometry_number}"
                remaining = None if max_wait is None else max_wait - (time.time() - start_time)
                try:
                    completion = connectivity.complete_wine_reference_lines(
                        tmp_hdf, geom_text, Path(ras_exe), timeout=remaining
                    )
                    reference_line_errors = completion["after_errors"]
                    if completion["attempted"] and not reference_line_errors:
                        logger.info("Repaired 2D reference-line connectivity in %s", tmp_hdf.name)
                except TimeoutError as exc:
                    reference_line_errors = [f"reference-line completion timed out: {exc}"]
                    reference_line_timed_out = True
                except Exception as exc:
                    reference_line_errors = [f"reference-line completion failed: {exc}"]
                if reference_line_errors:
                    reference_line_errors.append(connectivity.WINE_GUIDANCE)

        validation_errors = [*event_errors, *compatibility_errors, *reference_line_errors]
        if validation_errors:
            error = "Preprocessing is incomplete: " + "; ".join(validation_errors)
            if repair_attempts:
                error += ". " + RasPreprocess._describe_failed_repair(
                    repair_attempts, repair_note
                )
            elif repair_note:
                error += f". Point-precipitation repair not attempted: {repair_note}"
            return make_result(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                tmp_hdf_path=tmp_hdf,
                b_file_path=b_file,
                x_file_path=x_file,
                signal_source=signal_source,
                full_result_copied=full_result_copied,
                error=error,
                timed_out=reference_line_timed_out,
                elapsed_seconds=time.time() - start_time,
                precipitation_repair_attempts=repair_attempts,
            )

        if requires_gridded_precipitation and require_linux_solver_ready:
            solver_ready, detail = (
                RasPreprocess._validate_completed_gridded_preprocessing(
                    tmp_hdf
                )
            )
            if not solver_ready:
                return make_result(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    tmp_hdf_path=tmp_hdf,
                    b_file_path=b_file,
                    x_file_path=x_file,
                    signal_source=signal_source,
                    full_result_copied=full_result_copied,
                    error=(
                        "Gridded precipitation is configured, but HEC-RAS "
                        "preprocessing did not create a completed Linux "
                        f"solver-ready temporary HDF in {tmp_hdf.name}: {detail}. "
                        "Imported Raster Data or partial interpolation mappings "
                        "alone are not solver-ready."
                    ),
                    elapsed_seconds=time.time() - start_time,
                )

        # Fix line endings on .x file for Linux compatibility
        if fix_line_endings:
            RasPreprocess._fix_x_file_line_endings(x_file)

        elapsed = time.time() - start_time
        logger.info(
            "Preprocessing complete for plan %s in %.1fs: tmp.hdf=%.1fMB, b=%.0fKB, x=%.0fKB",
            plan_num,
            elapsed,
            tmp_hdf.stat().st_size / 1024 / 1024,
            b_file.stat().st_size / 1024,
            x_file.stat().st_size / 1024,
        )
        logger.debug(
            "Generated preprocessing files for plan %s: tmp_hdf=%s, b_file=%s, x_file=%s",
            plan_num,
            tmp_hdf,
            b_file,
            x_file,
        )

        return make_result(
            success=True,
            plan_number=plan_num,
            geometry_number=geometry_number,
            tmp_hdf_path=tmp_hdf,
            b_file_path=b_file,
            x_file_path=x_file,
            elapsed_seconds=elapsed,
            signal_source=signal_source,
            full_result_copied=full_result_copied,
            precipitation_repair_attempts=repair_attempts,
        )

    @staticmethod
    def _read_event_condition_errors(
        tmp_hdf: Path,
        precipitation_mode: Optional[str],
    ) -> Tuple[List[str], bool]:
        """Validate Event Conditions in a writer-free temporary HDF.

        Returns the problems and whether the HDF could be opened at all.
        """
        try:
            import h5py
            from ._preprocess_validation import _event_condition_errors

            with h5py.File(tmp_hdf, "r") as hdf:
                return list(_event_condition_errors(hdf, precipitation_mode)), True
        except Exception as exc:
            from .fast_hdf import reraise_required

            reraise_required(exc)
            return [f"could not validate Event Conditions: {exc}"], False

    @staticmethod
    def _repair_point_precipitation(
        *,
        ras_exe: Path,
        project_folder: Path,
        project_name: str,
        prj_file: Path,
        plan_file: Path,
        tmp_hdf: Path,
        precipitation_mode: str,
        max_attempts: int,
        timeout_seconds: Optional[float],
        watchdog=None,
        stall_check: Optional[Callable[..., Callable[[], Optional[str]]]] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], List[str], Optional[str]]:
        """Re-run ``RasProcess.exe CompletePreProcess`` until Event Conditions validate.

        HEC-RAS's ``PointPrecipitationLayer`` can write no point precipitation
        for identical inputs ("No valid precipitation time-series data found
        for this time-window"). A fresh ``CompletePreProcess`` process on the
        same temporary HDF writes it on a later attempt. The gauge DSS paths
        in the HDF are relative (``.\\Hydrology\\<file>.dss``) and resolve
        against the process working directory, so each attempt runs from the
        project folder.

        Returns ``(repaired, attempts, last_validation_errors, note)``. ``note``
        explains why no attempt ran, or why attempts stopped before
        ``max_attempts``.
        """
        rasprocess = Path(ras_exe).parent / "RasProcess.exe"
        rasmap = Path(project_folder) / f"{project_name}.rasmap"
        if not rasprocess.is_file():
            return False, [], [], f"{rasprocess.name} not found beside {Path(ras_exe).name}"
        if not rasmap.is_file():
            return False, [], [], f"project file {rasmap.name} not found"

        attempts: List[Dict[str, Any]] = []
        errors: List[str] = []
        for attempt in range(1, int(max_attempts) + 1):
            logger.warning(
                "Event Conditions incomplete in %s; re-running RasProcess.exe "
                "CompletePreProcess (attempt %d of %d)",
                tmp_hdf.name,
                attempt,
                max_attempts,
            )
            attempt_started = time.time()
            run = RasPreprocess._run_completepreprocess(
                rasprocess,
                rasmap,
                tmp_hdf,
                working_dir=Path(project_folder),
                timeout_seconds=timeout_seconds,
                watchdog=watchdog,
                stall_check=stall_check,
            )
            stop_reason = run["error"]
            _stopped, surviving = RasPreprocess._terminate_exact_preprocess_residue(
                project_file=prj_file,
                plan_file=plan_file,
                tmp_hdf=tmp_hdf,
                started_at=attempt_started,
            )
            if -1 in surviving:
                stop_reason = (
                    f"{RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE}: "
                    "CompletePreProcess shutdown could not be verified ("
                    + RasPreprocess._describe_surviving_processes(surviving)
                    + ")"
                )
                errors = [stop_reason]
            elif surviving:
                stop_reason = (
                    "CompletePreProcess processes remained active after cleanup: "
                    + ", ".join(str(pid) for pid in surviving)
                )
                errors = [stop_reason]
            else:
                errors, _readable = RasPreprocess._read_event_condition_errors(
                    tmp_hdf, precipitation_mode
                )
            output = run["output"]
            record = {
                "attempt": attempt,
                "return_code": run["return_code"],
                "elapsed_seconds": round(time.time() - attempt_started, 1),
                "no_valid_precipitation": (
                    "no valid precipitation" in output.casefold()
                ),
                "validation_errors": list(errors),
                "timed_out": run["timed_out"],
                "error": stop_reason,
            }
            attempts.append(record)
            if stop_reason is None and not errors and run["return_code"] == 0:
                return True, attempts, [], None
            if stop_reason is not None:
                return False, attempts, errors, stop_reason
        return False, attempts, errors, None

    @staticmethod
    def _run_completepreprocess(
        rasprocess: Path,
        rasmap: Path,
        tmp_hdf: Path,
        *,
        working_dir: Path,
        timeout_seconds: Optional[float],
        watchdog=None,
        stall_check: Optional[Callable[..., Callable[[], Optional[str]]]] = None,
    ) -> Dict[str, Any]:
        """Run one owned ``RasProcess.exe CompletePreProcess`` to completion.

        Uses an argument vector, file-backed output (no pipe can fill while
        polling) and the same scoped legal-dialog check and process-tree
        termination as the Ras.exe launch. ``preprocess_plan`` already requires
        Windows-hosted Python, including Windows Python under Wine, so
        ``RasProcess.exe`` is launched directly.
        """
        import tempfile

        command = [str(rasprocess), "CompletePreProcess", str(rasmap), str(tmp_hdf)]
        result: Dict[str, Any] = {
            "return_code": None,
            "output": "",
            "timed_out": False,
            "error": None,
        }
        with tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        ) as output_file:
            try:
                process = subprocess.Popen(
                    command,
                    cwd=str(working_dir),
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    shell=False,
                )
            except OSError as exc:
                result["error"] = f"could not launch {Path(rasprocess).name}: {exc}"
                return result
            if watchdog is not None:
                watchdog.add_pid(process.pid)

            stalled = (
                stall_check(process, rasprocess) if stall_check else lambda: None
            )
            # None (no time limit) waits for the exit, a blocking dialog or a stall.
            deadline = deadline_after(
                time.monotonic(),
                None if timeout_seconds is None else max(float(timeout_seconds), 1.0),
            )
            while process.poll() is None:
                blocked = (
                    RasPreprocess._detect_first_run_tcu_dialog(process.pid) or stalled()
                )
                if blocked and process.poll() is None:
                    RasPreprocess._terminate_process_tree(process)
                    result["error"] = blocked
                    break
                if time.monotonic() >= deadline:
                    RasPreprocess._terminate_process_tree(process)
                    result["timed_out"] = True
                    result["error"] = (
                        "CompletePreProcess timed out after "
                        f"{describe_limit(timeout_seconds)}"
                    )
                    break
                time.sleep(0.5)

            result["return_code"] = process.poll()
            try:
                output_file.seek(0)
                result["output"] = output_file.read()
            except (OSError, ValueError):
                pass
        return result

    @staticmethod
    def _describe_failed_repair(
        attempts: List[Dict[str, Any]],
        stop_note: Optional[str],
    ) -> str:
        """Summarize unsuccessful CompletePreProcess repair attempts for an error."""
        details = []
        for record in attempts:
            detail = f"attempt {record['attempt']}: exit {record['return_code']}"
            if record.get("no_valid_precipitation"):
                detail += ", 'No valid precipitation' reported"
            if record.get("error"):
                detail += f", {record['error']}"
            details.append(detail)
        summary = (
            f"Re-running RasProcess.exe CompletePreProcess {len(attempts)} "
            f"time(s) did not complete point precipitation ({'; '.join(details)})"
        )
        if stop_note:
            summary += f". Repair stopped early: {stop_note}"
        return summary

    @staticmethod
    @log_call
    def run_ras_geom_preprocess(
        plan_number: Union[str, Number],
        ras_object=None,
        input_hdf_path: Optional[Union[str, Path]] = None,
        x_file_path: Optional[Union[str, Path]] = None,
        executable_path: Optional[Union[str, Path]] = None,
        timeout_sec: Optional[int] = None,
        require_hdf_change: bool = False,
    ) -> GeometryPreprocessResult:
        """Run vendor ``RasGeomPreprocess.exe`` for one staged plan.

        :meth:`preprocess_plan` creates the plan ``*.tmp.hdf`` and geometry
        ``.x##`` inputs. This method executes the matching standalone geometry
        preprocessor using an argument vector, applies any requested timeout, and
        records executable and before/after HDF fingerprints. It is intended for
        Windows Python, including Windows Python hosted by Wine.

        Args:
            plan_number: Plan number (for example ``"06"``).
            ras_object (RasPrj, optional): Initialized :class:`RasPrj`; defaults to the global project.
            input_hdf_path: Optional explicit plan ``*.tmp.hdf`` input.
            x_file_path: Optional explicit project ``.x##`` file.
            executable_path: Optional explicit ``RasGeomPreprocess.exe`` path.
                The default is the ``x64`` directory beside ``Ras.exe``.
            timeout_sec: Optional maximum execution time in seconds. ``None``
                (default) waits until the preprocessor exits.
            require_hdf_change: Require the input HDF fingerprint to change.
                Leave False for idempotent reruns; qualification of a fresh input
                should set this to True.

        Returns:
            GeometryPreprocessResult: Bool-compatible execution evidence.
        """
        start_time = time.time()
        ras_obj = ras_object if ras_object is not None else ras

        if isinstance(plan_number, Number):
            plan_num = f"{int(plan_number):02d}"
        else:
            plan_num = str(plan_number).zfill(2)

        try:
            ras_obj.check_initialized()
        except Exception as e:
            return GeometryPreprocessResult(
                success=False,
                plan_number=plan_num,
                error=f"Project not initialized: {e}",
                elapsed_seconds=time.time() - start_time,
            )

        project_folder = Path(ras_obj.project_folder)
        project_name = ras_obj.project_name
        plan_path = project_folder / f"{project_name}.p{plan_num}"
        geometry_number = None
        try:
            plan_row = ras_obj.plan_df[ras_obj.plan_df["plan_number"] == plan_num]
            if not plan_row.empty and "Geom File" in plan_row.columns:
                match = re.search(r"(\d+)", str(plan_row["Geom File"].iloc[0]))
                if match:
                    geometry_number = match.group(1)
        except Exception:
            pass
        if geometry_number is None and plan_path.is_file():
            geometry_number = RasPreprocess._extract_geometry_number(plan_path)
        if geometry_number is None:
            return GeometryPreprocessResult(
                success=False,
                plan_number=plan_num,
                error=f"Could not determine geometry number for plan {plan_num}",
                elapsed_seconds=time.time() - start_time,
            )

        input_hdf = (
            Path(input_hdf_path)
            if input_hdf_path is not None
            else project_folder / f"{project_name}.p{plan_num}.tmp.hdf"
        )
        x_file = (
            Path(x_file_path)
            if x_file_path is not None
            else project_folder / f"{project_name}.x{geometry_number}"
        )
        if executable_path is None:
            ras_exe_path = Path(str(getattr(ras_obj, "ras_exe_path", "")))
            executable = ras_exe_path.parent / "x64" / "RasGeomPreprocess.exe"
        else:
            executable = Path(executable_path)

        missing = [
            str(path)
            for path in (executable, input_hdf, x_file)
            if not path.is_file() or path.stat().st_size == 0
        ]
        if missing:
            return GeometryPreprocessResult(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                executable_path=executable,
                input_hdf_path=input_hdf,
                x_file_path=x_file,
                error=(
                    "Missing or empty geometry-preprocessor input: "
                    + ", ".join(missing)
                ),
                elapsed_seconds=time.time() - start_time,
            )

        expected_x_name = f"{project_name}.x{geometry_number}".casefold()
        try:
            same_parent = x_file.parent.resolve() == input_hdf.parent.resolve()
        except OSError:
            same_parent = x_file.parent.absolute() == input_hdf.parent.absolute()
        if not same_parent or x_file.name.casefold() != expected_x_name:
            return GeometryPreprocessResult(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                executable_path=executable,
                input_hdf_path=input_hdf,
                x_file_path=x_file,
                error=(
                    "RasGeomPreprocess requires the project execution file "
                    f"{project_name}.x{geometry_number} beside the input HDF"
                ),
                elapsed_seconds=time.time() - start_time,
            )

        executable_sha256 = RasPreprocess._file_sha256(executable)
        before_sha256 = RasPreprocess._file_sha256(input_hdf)
        command = [str(executable), str(input_hdf), f"x{geometry_number}"]
        command_text = subprocess.list2cmdline(command)
        process = None
        stdout = ""
        stderr = ""
        timed_out = False
        launch_error = None

        try:
            process = subprocess.Popen(
                command,
                cwd=str(input_hdf.parent),
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                stdout, stderr = process.communicate(
                    timeout=None if timeout_sec is None else int(timeout_sec)
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                RasPreprocess._terminate_process_tree(process)
                try:
                    stdout, stderr = process.communicate(timeout=2)
                except Exception:
                    stdout, stderr = "", ""
        except OSError as e:
            launch_error = str(e)

        after_sha256 = (
            RasPreprocess._file_sha256(input_hdf)
            if input_hdf.is_file() and input_hdf.stat().st_size > 0
            else None
        )
        output_changed = bool(
            before_sha256 and after_sha256 and before_sha256 != after_sha256
        )
        return_code = process.returncode if process is not None else None

        hdf_readable = False
        geometry_group_present = False
        hdf_error = None
        if after_sha256 is not None:
            try:
                import h5py

                with h5py.File(input_hdf, "r") as handle:
                    hdf_readable = True
                    geometry_group_present = "Geometry" in handle
            except Exception as e:
                hdf_error = str(e)

        errors = []
        if launch_error:
            errors.append(f"Could not launch RasGeomPreprocess: {launch_error}")
        if timed_out:
            errors.append(
                f"RasGeomPreprocess timed out after {describe_limit(timeout_sec)}"
            )
        if return_code is None:
            errors.append("RasGeomPreprocess did not report a final return code")
        elif return_code != 0:
            errors.append(f"RasGeomPreprocess exited with code {return_code}")
        if after_sha256 is None:
            errors.append("RasGeomPreprocess did not leave a non-empty input HDF")
        elif not hdf_readable:
            errors.append(f"RasGeomPreprocess output HDF is unreadable: {hdf_error}")
        elif not geometry_group_present:
            errors.append("RasGeomPreprocess output HDF has no Geometry group")
        if require_hdf_change and not output_changed:
            errors.append("RasGeomPreprocess did not change the input HDF fingerprint")

        combined_output = "\n".join(item for item in (stdout, stderr) if item)
        from .results import ResultsParser

        parsed = ResultsParser.parse_compute_messages(combined_output)
        operational_error_count = len(errors)
        if parsed["has_errors"]:
            errors.append(
                "RasGeomPreprocess reported an error: "
                f"{parsed['first_error_line']}"
            )

        return GeometryPreprocessResult(
            success=not errors,
            plan_number=plan_num,
            geometry_number=geometry_number,
            elapsed_seconds=time.time() - start_time,
            command=command_text,
            return_code=return_code,
            executable_path=executable,
            executable_sha256=executable_sha256,
            input_hdf_path=input_hdf,
            x_file_path=x_file,
            input_hdf_sha256_before=before_sha256,
            input_hdf_sha256_after=after_sha256,
            output_changed=output_changed,
            hdf_readable=hdf_readable,
            geometry_group_present=geometry_group_present,
            timed_out=timed_out,
            stdout=stdout or "",
            stderr=stderr or "",
            artifact_paths=[input_hdf, x_file],
            error_count=operational_error_count + parsed["error_count"],
            warning_count=parsed["warning_count"],
            first_error_line=parsed["first_error_line"],
            error="; ".join(errors) if errors else None,
        )

    @staticmethod
    @log_call
    def verify_preprocessing(
        plan_number: Union[str, Number],
        ras_object=None,
    ) -> bool:
        """
        Check if prerequisite files for Linux execution exist.

        Verifies that .tmp.hdf, .b##, and .x## files exist and are non-empty.
        Useful before calling ``RasCmdr.compute_plan_linux()``.

        Args:
            plan_number: Plan number to check (e.g., "01", 1).
            ras_object (RasPrj, optional): Optional RasPrj instance. If None, uses global ras.

        Returns:
            bool: True if all three files exist and are non-empty.

        Example:
            >>> if RasPreprocess.verify_preprocessing("01"):
            ...     RasCmdr.compute_plan_linux("01", ras_exe_dir="/opt/hecras/6.6")
            ... else:
            ...     RasPreprocess.preprocess_plan("01")
        """
        ras_obj = ras_object if ras_object is not None else ras

        if isinstance(plan_number, Number):
            plan_num = f"{int(plan_number):02d}"
        else:
            plan_num = str(plan_number).zfill(2)

        try:
            ras_obj.check_initialized()
        except Exception:
            return False

        project_folder = Path(ras_obj.project_folder)
        project_name = ras_obj.project_name

        # Determine geometry number
        geometry_number = None
        try:
            plan_row = ras_obj.plan_df[ras_obj.plan_df['plan_number'] == plan_num]
            if not plan_row.empty and 'Geom File' in plan_row.columns:
                geom_ref = str(plan_row['Geom File'].iloc[0])
                m = re.search(r'(\d+)', geom_ref)
                if m:
                    geometry_number = m.group(1)
        except Exception:
            pass

        if geometry_number is None:
            plan_path = RasPlan.get_plan_path(plan_num, ras_obj)
            if plan_path:
                geometry_number = RasPreprocess._extract_geometry_number(Path(plan_path))
            if geometry_number is None:
                return False

        tmp_hdf = project_folder / f"{project_name}.p{plan_num}.tmp.hdf"
        b_file = project_folder / f"{project_name}.b{plan_num}"
        x_file = project_folder / f"{project_name}.x{geometry_number}"

        for f in [tmp_hdf, b_file, x_file]:
            if not f.exists() or f.stat().st_size == 0:
                logger.debug(f"Missing or empty: {f.name}")
                return False

        logger.debug("All preprocessing files verified for plan %s", plan_num)
        return True

    @staticmethod
    def _extract_geometry_number(plan_path: Path) -> Optional[str]:
        """
        Extract geometry number from a plan file.

        Parses the ``Geom File=g##`` line in a HEC-RAS plan file.

        Args:
            plan_path: Path to the plan file (.p##).

        Returns:
            Geometry number as string (e.g., "04"), or None if not found.
        """
        try:
            from ._preprocess_inputs import _file_records, _input_lines

            for key, geom_ref in _file_records(_input_lines(plan_path)):
                if key == "geom file":
                    m = re.search(r'(\d+)', geom_ref)
                    if m:
                        return m.group(1)
        except Exception as e:
            logger.debug(f"Could not read geometry number from {plan_path}: {e}")
        return None

    @staticmethod
    def _file_sha256(path: Path) -> str:
        """Return a streaming SHA-256 digest for a preprocessing artifact."""
        digest = hashlib.sha256()
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _file_sha256_bounded(
        path: Path,
        deadline: float,
        cancelled: Optional[Callable[[], bool]] = None,
        chunk_size: int = 1024 * 1024,
    ) -> str:
        """Stream a SHA-256 digest, stopping between chunks at a deadline or cancel.

        Raises ``TimeoutError`` once ``deadline`` (a ``time.monotonic()`` value;
        ``math.inf`` means unlimited) has passed and ``InterruptedError`` when
        ``cancelled()`` reports true. Both are checked before the file is opened
        and before every chunk, so an explicit time limit is overrun by at most
        one open or one chunk read.
        """
        def check():
            if cancelled is not None and cancelled():
                raise InterruptedError("Solver handoff hashing was cancelled")
            if time.monotonic() >= deadline:
                raise TimeoutError("Preprocessing timed out while hashing the solver handoff")

        digest = hashlib.sha256()
        # Check before opening too: an open on a slow drive must not start
        # after cancellation or an expired deadline.
        check()
        with Path(path).open("rb") as handle:
            while True:
                check()
                chunk = handle.read(chunk_size)
                if not chunk:
                    return digest.hexdigest()
                digest.update(chunk)

    @staticmethod
    def _artifact_state(path: Path) -> Optional[Tuple[int, int]]:
        """Return a size/mtime fingerprint, or None when an artifact is absent."""
        try:
            stat = Path(path).stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _normalized_preprocess_path(value: object) -> str:
        """Normalize a command-line path for exact process ownership checks."""
        text = str(value).strip().strip('"')
        try:
            return os.path.normcase(os.path.abspath(text))
        except (OSError, ValueError):
            return os.path.normcase(text)

    @staticmethod
    def _is_exact_complete_preprocess_process(
        info: Dict[str, object],
        tmp_hdf: Path,
        started_at: float,
    ) -> bool:
        """Match this launch's event writer, including older runtime verbs."""
        try:
            if float(info.get("create_time") or 0.0) < float(started_at) - 2.0:
                return False
            if str(info.get("name") or "").casefold() != "rasprocess.exe":
                return False
            arguments = tuple(info.get("cmdline") or ())
        except (TypeError, ValueError):
            return False
        return (
            bool({"completepreprocess", "completeeventconditions"} & {
                str(argument).strip().casefold() for argument in arguments
            })
            and RasPreprocess._normalized_preprocess_path(tmp_hdf)
            in {
                RasPreprocess._normalized_preprocess_path(argument)
                for argument in arguments
            }
        )

    @staticmethod
    def _preprocess_process_inventory() -> Optional[List[Tuple[object, Dict[str, object]]]]:
        """Inspect RAS candidates without querying unrelated command lines.

        ``None`` means ownership could not be established. Callers must refuse
        handoff and artifact inspection in that case. A process which vanished
        while being queried is harmless; an unreadable name or RAS candidate
        is not evidence of absence.
        """
        try:
            import psutil

            candidates = []
            # On Wine, prefetching every process's command line can raise
            # OSError(87) in the iterator itself, before its body runs.
            for candidate in psutil.process_iter(["pid", "name"]):
                try:
                    info = dict(candidate.info)
                    name = info.get("name")
                    if not isinstance(name, str) or not name.strip():
                        # Windows kernel minimal processes ("Secure System" under
                        # virtualization-based security, "Memory Compression")
                        # report no image name. Their parent is the kernel
                        # (PID 0 or 4); they cannot be a RAS engine.
                        if os.name == "nt" and candidate.ppid() in (0, 4):
                            continue
                        from ._process_inspection import _recover_empty_process_name

                        name, recovered_created = _recover_empty_process_name(
                            candidate, int(info["pid"]), psutil,
                        )
                        info.update(name=name, create_time=recovered_created)
                    if name.casefold() not in {"ras.exe", "rasprocess.exe"}:
                        continue
                    # Reuse explicitly cached fields when available. Normally
                    # process_iter above supplies only PID and name.
                    arguments = (
                        info["cmdline"] if "cmdline" in info else candidate.cmdline()
                    )
                    created = float(
                        info["create_time"]
                        if "create_time" in info else candidate.create_time()
                    )
                    pid = int(info["pid"])
                    if (
                        pid <= 0 or not 0.0 < created < float("inf")
                        or not isinstance(arguments, (list, tuple))
                        or not arguments
                        or any(not isinstance(argument, str) for argument in arguments)
                    ):
                        raise ValueError("RAS process identity is incomplete")
                    info.update(cmdline=arguments, create_time=created, pid=pid)
                    candidates.append((candidate, info))
                except psutil.NoSuchProcess:
                    continue
            return candidates
        except Exception as exc:
            logger.warning("Could not establish preprocessing process ownership: %s", exc)
            return None

    @staticmethod
    def _enumeration_failure_reason(state: Dict[str, object]) -> Optional[str]:
        """Describe a process list that stayed unreadable for the whole bound."""
        failures = int(state.get("enumeration_failures") or 0)
        if failures < RasPreprocess._HANDOFF_INSPECTION_FAILURE_LIMIT:
            return None
        return (
            f"{RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE}: the process "
            f"list could not be read in {failures} consecutive attempts, so "
            "the CompletePreProcess writer could not be supervised and the "
            "preprocessing handoff was not verified"
        )

    @staticmethod
    def _describe_surviving_processes(surviving: Tuple[int, ...]) -> str:
        """Describe cleanup survivors without reporting the ``-1`` sentinel."""
        details = []
        if -1 in surviving:
            details.append("process inventory failed")
        pids = [str(pid) for pid in surviving if pid != -1]
        if pids:
            details.append("surviving PIDs: " + ", ".join(pids))
        return "; ".join(details)

    @staticmethod
    def _active_complete_preprocess_writers(
        tmp_hdf: Path,
        started_at: float,
        observe_inventory: Optional[Callable[[List[Any]], None]] = None,
    ) -> Tuple[int, ...]:
        """Return exact launch-owned native event-writer PIDs.

        HDF size/mtime stability alone cannot prove that the detached Windows
        writer is done.  This intentionally excludes similarly named RAS
        processes and only reports a process with the exact temporary HDF,
        ``CompletePreProcess`` or ``CompleteEventConditions`` action, and
        launch-window creation time. CompleteGeometry is not an event writer.
        ``(-1,)`` means the process list could not be read; it is not a PID.
        ``observe_inventory`` receives each successful inventory.
        """
        processes = RasPreprocess._preprocess_process_inventory()
        if processes is None:
            return (-1,)
        if observe_inventory is not None:
            observe_inventory(processes)
        writers = []
        for _candidate, info in processes:
            if RasPreprocess._is_exact_complete_preprocess_process(
                info, tmp_hdf, started_at,
            ):
                writers.append(int(info["pid"]))
        return tuple(sorted(set(writers)))

    @staticmethod
    def _detect_first_run_tcu_dialog(
        root_pid: Optional[int] = None,
    ) -> Optional[str]:
        """Return a diagnostic for a TCU modal in one launched process tree."""
        try:
            titles = RasPreprocess._get_visible_window_titles(root_pid=root_pid)
        except Exception as e:
            return f"{RasPreprocess._TCU_SUPERVISION_ERROR} Detail: {e}"
        for title in titles:
            reason = legal_dialog_blocking_reason(title=title)
            if reason:
                return reason
        return None

    _LAND_CLASSIFICATION_ASSOCIATIONS = (
        ("landcover", "land cover (Manning's n)"),
        ("infiltration", "infiltration"),
        ("sediment_soils", "sediment bed material"),
    )

    @staticmethod
    def _skips_geometry_without_land_classification(ras_exe: Union[str, Path]) -> bool:
        """Return whether this HEC-RAS release skips the geometry when a
        referenced land-classification file is missing.

        6.0-6.2 do; 6.3 and later still preprocess the mesh. The release is read
        from the install folder name (e.g. ``...\\HEC-RAS\\6.2\\Ras.exe``); when it
        cannot be determined, the check is applied.
        """
        match = re.search(r"(\d+)\.(\d+)", Path(str(ras_exe)).parent.name)
        if match is None:
            return True
        return (int(match.group(1)), int(match.group(2))) < (6, 3)

    @staticmethod
    def _missing_land_classification_files(geom_hdf: Path) -> List[str]:
        """Describe land-classification files the geometry HDF references but that do not exist.

        Returns an empty list when the geometry HDF is absent or unreadable;
        HEC-RAS then compiles the geometry from text and this check does not apply.
        """
        if not geom_hdf.is_file():
            return []
        try:
            from ._geometry_association import read_geometry_association

            association = read_geometry_association(geom_hdf)
        except Exception as exc:
            from .fast_hdf import reraise_required

            # Required-native mode must not pass the pre-launch guard on a refusal.
            reraise_required(exc)
            logger.debug(f"Could not read associations from {geom_hdf.name}: {exc}")
            return []

        missing = []
        for key, label in RasPreprocess._LAND_CLASSIFICATION_ASSOCIATIONS:
            resolved = association.get(f"{key}_hdf_path")
            if resolved and not Path(resolved).is_file():
                raw = association.get(f"{key}_raw_filename")
                missing.append(f"{label} '{raw}' (resolved to {resolved})")
        return missing

    @staticmethod
    def _owned_tcu_ras_process(
        launcher_pid: int,
        launcher_create_time: float,
        ras_exe: Union[str, Path],
        *,
        direct_ras_launch: bool = False,
    ) -> Tuple[int, float]:
        """Select one exact-runtime RAS process from the owned launch."""
        import psutil

        root = psutil.Process(launcher_pid)
        if float(root.create_time()) != launcher_create_time:
            raise RuntimeError("Preprocessing launcher PID was reused")
        expected_name = ntpath.basename(str(ras_exe)).casefold()
        normalize = lambda value: ntpath.normcase(ntpath.normpath(str(value)))
        expected_exe = normalize(ras_exe)
        matches = []
        candidates = root.children(recursive=True)
        if direct_ras_launch:
            candidates = [root, *candidates]
        for candidate in candidates:
            try:
                name = candidate.name()
                if not isinstance(name, str) or not name:
                    raise RuntimeError("A launcher descendant name is unavailable")
                if name.casefold() != expected_name:
                    continue
                created = float(candidate.create_time())
                if not launcher_create_time <= created < float("inf"):
                    raise RuntimeError("RAS descendant creation time is inconsistent")
                fresh = psutil.Process(candidate.pid)
                if float(fresh.create_time()) != created:
                    raise RuntimeError("RAS descendant PID was reused")
                if normalize(fresh.exe()) != expected_exe:
                    continue
                # children() witnesses ancestry; a second live parent-chain
                # query must still bind the exact child to this exact launcher.
                if fresh.pid != launcher_pid and not any(
                    parent.pid == launcher_pid
                    and float(parent.create_time()) == launcher_create_time
                    for parent in fresh.parents()
                ):
                    raise RuntimeError("RAS descendant ancestry changed")
                if float(psutil.Process(candidate.pid).create_time()) != created:
                    raise RuntimeError("RAS descendant PID changed during ancestry inspection")
                matches.append((int(candidate.pid), created))
            except psutil.NoSuchProcess:
                continue
        if float(psutil.Process(launcher_pid).create_time()) != launcher_create_time:
            raise RuntimeError("Preprocessing launcher identity changed")
        if len(matches) != 1:
            raise RuntimeError("Expected exactly one witnessed exact-runtime RAS process")
        return matches[0]

    # The TCU wizard action keeps its own bound when preprocessing has none.
    _TCU_ACCEPTANCE_DEFAULT_SECONDS = 30.0

    @staticmethod
    def _tcu_acceptance_budget(deadline: float) -> float:
        """Seconds available for one owned TCU acceptance action."""
        if deadline == float("inf"):
            return RasPreprocess._TCU_ACCEPTANCE_DEFAULT_SECONDS
        return float(deadline) - time.monotonic()

    @staticmethod
    def _preprocessing_tcu_probe(
        process,
        *,
        accept_tcu: bool,
        launch_create_time: Optional[float],
        ras_exe: Union[str, Path],
        deadline: float,
        receipts: list,
        acceptance_state: dict,
        direct_ras_launch: bool = False,
    ) -> Optional[str]:
        """Keep default blocking; allow one explicitly authorized owned action."""
        reason = RasPreprocess._detect_running_tcu_dialog(process)
        if not accept_tcu or reason != RasPreprocess._TCU_BLOCKING_ERROR:
            return reason
        if acceptance_state.get("attempted"):
            return reason + " The TCU dialog remained after explicit acceptance."
        acceptance_state["attempted"] = True
        audit = {
            "preprocess_launcher_pid": process.pid,
            "preprocess_launcher_create_time": launch_create_time,
            "executable": str(ras_exe), "operator_acceptance": True,
        }
        try:
            if launch_create_time is None or not 0 < launch_create_time < float("inf"):
                raise RuntimeError("Exact preprocessing launcher creation time is unavailable")
            remaining = RasPreprocess._tcu_acceptance_budget(deadline)
            if not 0 < remaining < float("inf"):
                raise TimeoutError("No bounded preprocessing time remains for TCU acceptance")
            from .RasTcu import RasTcu

            tcu_options = {"direct_ras_launch": True} if direct_ras_launch else {}
            ras_pid, ras_created = RasPreprocess._owned_tcu_ras_process(
                process.pid, launch_create_time, ras_exe, **tcu_options,
            )
            # Scope inspection consumes time too; never extend the caller's
            # preprocessing limit to make room for a legal-dialog action.
            remaining = RasPreprocess._tcu_acceptance_budget(deadline)
            if not 0 < remaining < float("inf"):
                raise TimeoutError("Preprocessing time expired during TCU ownership inspection")
            audit.update(ras_pid=ras_pid, ras_create_time=ras_created)
            audit["requested_timeout_seconds"] = remaining
            receipt = RasTcu.accept_running_terms(
                ras_pid, expected_create_time=ras_created,
                ras_version=str(ras_exe), operator_acceptance=True, timeout=remaining,
            )
            if not isinstance(receipt, dict):
                raise RuntimeError("Owned TCU acceptance returned no action receipt")
            audit.update(receipt)
            if receipt.get("dialog_closed") is not True:
                raise RuntimeError("Owned TCU wizard closure was not verified")
            audit["success"] = True
            receipts.append(audit)
            logger.info("Explicit preprocessing TCU acceptance receipt: %s", audit)
            return None
        except Exception as exc:
            audit.update(success=False, error=str(exc))
            receipts.append(audit)
            logger.warning("Explicit preprocessing TCU acceptance failed: %s", audit)
            return reason + f" Explicit owned TCU acceptance failed: {exc}"

    @staticmethod
    def _detect_running_tcu_dialog(process) -> Optional[str]:
        """Retain scoped supervision while the owned launcher is alive.

        The launcher can exit between BcoMonitor's poll and window enumeration.
        A scope-query failure in that race is not evidence of a legal dialog.
        Natural-exit cleanup and artifact validation still run; live query
        failures and any actually detected legal dialog remain blocking.
        """
        if process.poll() is not None:
            return None
        reason = RasPreprocess._detect_first_run_tcu_dialog(process.pid)
        if (
            reason and reason.startswith(RasPreprocess._TCU_SUPERVISION_ERROR)
            and process.poll() is not None
        ):
            logger.debug("Preprocessing launcher exited during scoped TCU inspection")
            return None
        return reason

    @staticmethod
    def _tcu_supervision_availability_error() -> Optional[str]:
        """Return a prelaunch diagnostic when scoped TCU detection is unavailable."""
        if os.name != "nt":
            return (
                f"{RasPreprocess._TCU_SUPERVISION_ERROR} "
                "A Windows-hosted Python process is required for this Ras.exe path."
            )
        try:
            import psutil  # noqa: F401
        except Exception as e:
            return (
                f"{RasPreprocess._TCU_SUPERVISION_ERROR} "
                f"psutil is unavailable: {e}"
            )
        return None

    @staticmethod
    def _get_visible_window_titles(
        root_pid: Optional[int] = None,
    ) -> List[str]:
        """Enumerate visible titles, optionally scoped to one process tree."""
        if os.name != "nt":
            return []

        try:
            import ctypes
            from ctypes import wintypes

            allowed_pids = None
            if root_pid is not None:
                allowed_pids = {int(root_pid)}
                try:
                    import psutil

                    root = psutil.Process(int(root_pid))
                    allowed_pids.update(
                        child.pid for child in root.children(recursive=True)
                    )
                except Exception as e:
                    raise RuntimeError(
                        "Could not enumerate descendants for TCU window scope "
                        f"PID {root_pid}: {e}"
                    ) from e

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            enum_windows_proc = ctypes.WINFUNCTYPE(
                wintypes.BOOL,
                wintypes.HWND,
                wintypes.LPARAM,
            )
            user32.EnumWindows.argtypes = [enum_windows_proc, wintypes.LPARAM]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [
                wintypes.HWND,
                wintypes.LPWSTR,
                ctypes.c_int,
            ]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD

            titles: List[str] = []

            @enum_windows_proc
            def collect_title(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                if allowed_pids is not None:
                    window_pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(
                        hwnd,
                        ctypes.byref(window_pid),
                    )
                    if int(window_pid.value) not in allowed_pids:
                        return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                if user32.GetWindowTextW(hwnd, buffer, length + 1):
                    title = buffer.value.strip()
                    if title:
                        titles.append(title)
                return True

            user32.EnumWindows(collect_title, 0)
            return titles
        except Exception as e:
            if root_pid is not None:
                raise RuntimeError(
                    f"Could not enumerate scoped visible window titles: {e}"
                ) from e
            logger.debug(f"Could not enumerate visible window titles: {e}")
            return []

    @staticmethod
    def _plan_uses_gridded_precipitation(
        plan_file: Path,
        project_folder: Path,
        project_name: str,
    ) -> bool:
        """Return whether a plan's active unsteady file enables gridded rain."""
        return RasPreprocess._plan_precipitation_mode(
            plan_file, project_folder, project_name
        ) == "gridded"

    @staticmethod
    def _plan_precipitation_mode(
        plan_file: Path,
        project_folder: Path,
        project_name: str,
    ) -> Optional[str]:
        """Read enabled rainfall mode, 'none' when disabled, or None if unavailable.

        This is intentionally read from the text inputs that HEC-RAS consumes,
        rather than inferred from an existing sidecar or temporary HDF. A stale
        HDF can be the artifact that preprocessing is supposed to replace.
        """
        try:
            plan_text = Path(plan_file).read_text(
                encoding="utf-8",
                errors="ignore",
            )
            match = re.search(
                r"^Flow File\s*=\s*[uU](\d{1,2})\s*$",
                plan_text,
                flags=re.MULTILINE,
            )
            if match is None:
                return None
            unsteady_number = match.group(1).zfill(2)
            unsteady_file = (
                Path(project_folder)
                / f"{project_name}.u{unsteady_number}"
            )
            if not unsteady_file.is_file():
                return None

            precipitation_mode = ""
            met_mode = ""
            with unsteady_file.open(
                "r",
                encoding="utf-8",
                errors="ignore",
            ) as handle:
                for line in handle:
                    stripped = line.strip()
                    if stripped.startswith("Precipitation Mode="):
                        precipitation_mode = stripped.split("=", 1)[1].strip()
                    elif stripped.startswith("Met BC=Precipitation|Mode="):
                        met_mode = stripped.split("=", 2)[-1].strip()
            if precipitation_mode.casefold() == "enable":
                return met_mode.casefold() or None
            return "none" if precipitation_mode else None
        except OSError as exc:
            logger.debug(
                "Could not inspect precipitation mode for %s: %s",
                Path(plan_file).name,
                exc,
            )
            return None

    @staticmethod
    def _validate_materialized_gridded_precipitation(
        tmp_hdf: Path,
    ) -> Tuple[bool, str]:
        """Check a completed temporary HDF's gridded-rainfall structure.

        This inexpensive predicate is deliberately *not* a solver-readiness
        check, but it still opens the HDF.  Call it only after all owned native
        writers are stopped and the file is quiescent.  ``check_solver_ready``
        performs the final completed-file numerical checks afterward.
        """
        precipitation = RasPreprocess._GRIDDED_PRECIPITATION_GROUP
        values_path = f"{precipitation}/Values"
        timestamp_path = f"{precipitation}/Timestamp"
        try:
            import h5py

            from .fast_hdf import read_typed

            with h5py.File(tmp_hdf, "r") as hdf:
                missing = [
                    path
                    for path in (values_path, timestamp_path)
                    if path not in hdf
                ]
                if missing:
                    return False, "missing " + ", ".join(missing)
                values = hdf[values_path]
                timestamps = hdf[timestamp_path]
                if values.ndim != 2 or not all(values.shape):
                    return False, f"invalid Values shape {values.shape}"
                if timestamps.ndim != 1 or not timestamps.shape[0]:
                    return False, f"invalid Timestamp shape {timestamps.shape}"
                if values.shape[0] != timestamps.shape[0]:
                    return (
                        False,
                        "Values and Timestamp lengths differ "
                        f"({values.shape[0]} != {timestamps.shape[0]})",
                    )

                areas_path = "Geometry/2D Flow Areas"
                areas_group = hdf.get(areas_path)
                if areas_group is None:
                    return True, "ready (no 2D flow areas)"
                attributes = areas_group.get("Attributes")
                if (
                    attributes is not None
                    and attributes.dtype.names
                    and "Name" in attributes.dtype.names
                ):
                    area_names = []
                    for name in read_typed(attributes)["Name"]:
                        if isinstance(name, bytes):
                            name = name.decode("utf-8", "replace")
                        name = str(name).strip()
                        if name:
                            area_names.append(name)
                else:
                    area_names = [
                        name
                        for name, node in areas_group.items()
                        if isinstance(node, h5py.Group)
                    ]

                missing_interpolation = []
                for area_name in area_names:
                    area_path = f"{precipitation}/2D Flow Areas/{area_name}"
                    area_group = hdf.get(area_path)
                    if area_group is None:
                        missing_interpolation.append(f"{area_path}/")
                        continue
                    for dataset_name in (
                        RasPreprocess._GRIDDED_PRECIPITATION_INTERPOLATION_DATASETS
                    ):
                        dataset_path = f"{area_path}/{dataset_name}"
                        dataset = hdf.get(dataset_path)
                        if (
                            dataset is None
                            or not getattr(dataset, "shape", None)
                            or dataset.shape[0] == 0
                        ):
                            missing_interpolation.append(dataset_path)
                if missing_interpolation:
                    return (
                        False,
                        "missing or empty gridded interpolation dataset(s): "
                        + ", ".join(missing_interpolation),
                    )
        except Exception as exc:
            from .fast_hdf import reraise_required

            reraise_required(exc)
            return False, f"could not inspect {Path(tmp_hdf).name}: {exc}"
        return True, "ready"

    @staticmethod
    def _hash_solver_creation_handoff(
        paths: Tuple[Path, Path, Path],
        artifact_baseline: Dict[Path, Optional[Tuple[int, int]]],
        deadline: float,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Tuple[Dict[str, str], Tuple[Optional[Tuple[int, int]], ...]]:
        """Check and hash fresh artifacts while the solver creation is paused.

        The deadline and ``cancelled`` are checked between files and between
        chunks, so an explicit ``max_wait`` cannot be overrun by hashing a large
        artifact and owned shutdown never waits for a full hash to finish.
        """
        if not RasPreprocess._preprocessing_artifacts_ready(*paths, artifact_baseline=artifact_baseline):
            raise ValueError("Solver creation arrived without all three fresh preprocessing artifacts")
        states = tuple(RasPreprocess._artifact_state(path) for path in paths)
        quiet_timeout = min(10.0, deadline - time.monotonic())
        if not RasPreprocess._wait_stopped_artifacts_quiet(
            paths, timeout=quiet_timeout, cancelled=cancelled,
        ):
            if cancelled is not None and cancelled():
                raise InterruptedError("Solver handoff hashing was cancelled")
            if time.monotonic() >= deadline:
                raise TimeoutError("Preprocessing timed out waiting for quiescence at solver creation")
            raise ValueError("Preprocessing artifacts did not become quiescent at solver creation")
        hashes = {
            path.name: RasPreprocess._file_sha256_bounded(path, deadline, cancelled)
            for path in paths
        }
        if states != tuple(RasPreprocess._artifact_state(path) for path in paths):
            raise ValueError("Preprocessing artifacts changed while the solver creation was paused")
        if time.monotonic() >= deadline:
            raise TimeoutError("Preprocessing timed out while hashing the solver handoff")
        return hashes, states

    @staticmethod
    def _wait_stopped_artifacts_quiet(
        paths: Tuple[Path, ...],
        timeout: float = 10.0,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Wait for preprocessing file metadata to remain stable."""
        deadline = time.monotonic() + timeout
        previous = None
        stable_since = time.monotonic()
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                return False
            current = tuple(RasPreprocess._artifact_state(path) for path in paths)
            now = time.monotonic()
            if current != previous:
                previous, stable_since = current, now
            elif now - stable_since >= RasPreprocess._GRIDDED_PRECIPITATION_STABLE_SECONDS:
                return True
            time.sleep(0.1)
        return False

    @staticmethod
    def _wait_for_bco_writer_handoff(
        process: subprocess.Popen,
        readiness_deadline: float,
        handoff_ready: Callable[[bool], bool],
        launch_alive: Callable[[], Optional[bool]],
        poll_interval: float = 0.1,
        inspection_failure: Optional[Callable[[], Optional[str]]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Wait after the BCO marker for the gridded-precipitation handoff.

        Returns ``(True, None)`` when ``handoff_ready`` reports the handoff,
        ``(False, None)`` when an explicit ``readiness_deadline`` passes, and
        ``(False, reason)`` when the handoff can no longer be reached.

        There is no time limit while preprocessing is alive. The launcher's
        exit alone is not terminal, because a detached writer or solver can
        outlive it. After the launcher exits, ``launch_alive`` reports whether
        an exact launch-owned ``Ras.exe``, ``CompletePreProcess`` writer or
        solver remains (``None`` when the process inventory failed). The wait
        fails when nothing remains and the handoff is still not ready for the
        whole writer/stat quiescence window, or after
        ``_HANDOFF_INSPECTION_FAILURE_LIMIT`` consecutive inventory failures.
        ``inspection_failure`` applies the same bound to the inventories made
        by ``handoff_ready``, including while the launcher is still running.
        """
        quiet_window = RasPreprocess._GRIDDED_PRECIPITATION_STABLE_SECONDS
        none_alive_since: Optional[float] = None
        inventory_failures = 0
        while time.time() < readiness_deadline:
            launcher_exited = process.poll() is not None
            if handoff_ready(launcher_exited):
                return True, None
            failure = inspection_failure() if inspection_failure else None
            if failure:
                return False, failure
            if launcher_exited:
                alive = launch_alive()
                if alive is None:
                    none_alive_since = None
                    inventory_failures += 1
                    if (
                        inventory_failures
                        >= RasPreprocess._HANDOFF_INSPECTION_FAILURE_LIMIT
                    ):
                        return False, (
                            f"{RasPreprocess._PROCESS_ENUMERATION_UNAVAILABLE}: "
                            "HEC-RAS reported the BCO computation-start marker "
                            "and the launcher exited, but launch-owned "
                            "preprocessing processes could not be inspected in "
                            f"{inventory_failures} consecutive attempts. The "
                            "CompletePreProcess handoff was not verified."
                        )
                elif alive:
                    none_alive_since = None
                    inventory_failures = 0
                else:
                    inventory_failures = 0
                    now = time.monotonic()
                    if none_alive_since is None:
                        none_alive_since = now
                    elif now - none_alive_since >= quiet_window:
                        return False, (
                            "HEC-RAS reported the BCO computation-start marker, "
                            "but the launch exited and no launch-owned Ras.exe, "
                            "CompletePreProcess writer or solver remains, and "
                            "the writer handoff never became ready (no exited "
                            "writer with complete preprocessing artifacts and "
                            "no owned solver start was observed)."
                        )
            time.sleep(poll_interval)
        return False, None

    @staticmethod
    def _exact_launch_processes_alive(
        project_file: Path,
        plan_file: Path,
        tmp_hdf: Path,
        started_at: float,
    ) -> Optional[bool]:
        """Return whether any exact process of one preprocess launch is alive.

        Matches the same exact-plan ``Ras.exe`` and ``CompletePreProcess``
        identities as :meth:`_terminate_exact_preprocess_residue`, plus a
        ``RasUnsteady`` solver for the exact temporary HDF. ``None`` means the
        process inventory failed, which is not evidence of absence.
        """
        processes = RasPreprocess._preprocess_process_inventory()
        if processes is None:
            return None
        for _candidate, info in processes:
            if RasPreprocess._is_exact_preprocess_root(
                info, project_file, plan_file, tmp_hdf, started_at,
            ):
                return True
        from .RasCmdr import RasCmdr

        solver = RasCmdr._rasunsteady_process_running_for_tmp_hdf(Path(tmp_hdf))
        if solver is None:
            return None
        return bool(solver)

    @staticmethod
    def _is_exact_preprocess_root(
        info: Dict[str, object],
        project_file: Path,
        plan_file: Path,
        tmp_hdf: Path,
        started_at: float,
    ) -> bool:
        """Match an exact-plan ``Ras.exe`` or event writer from one launch."""
        try:
            if float(info["create_time"]) < float(started_at) - 2.0:
                return False
            name = str(info["name"]).casefold()
            normalized_arguments = {
                RasPreprocess._normalized_preprocess_path(argument)
                for argument in info["cmdline"]
            }
        except (KeyError, TypeError, ValueError):
            return False
        if (
            name == "ras.exe"
            and RasPreprocess._normalized_preprocess_path(project_file)
            in normalized_arguments
            and RasPreprocess._normalized_preprocess_path(plan_file)
            in normalized_arguments
        ):
            return True
        return RasPreprocess._is_exact_complete_preprocess_process(
            info, tmp_hdf, started_at,
        )

    @staticmethod
    def _completepreprocess_handoff_ready(
        tmp_hdf: Path,
        b_file: Path,
        x_file: Path,
        stability_state: Dict[str, object],
        *,
        started_at: float,
        artifact_baseline: Optional[
            Dict[Path, Optional[Tuple[int, int]]]
        ] = None,
        solver_started: Optional[Callable[[], bool]] = None,
        allow_completed_hdf: bool = False,
        defer_stat_quiescence: bool = False,
        observe_inventory: Optional[Callable[[List[Any]], None]] = None,
    ) -> bool:
        """Return when an observed native writer has ended and artifacts are quiet.

        Also return once no writer is active and ``solver_started`` reports this
        launch's own unsteady solver running: HEC-RAS starts the solver only
        after preprocessing has written the event conditions, and the solver's
        own writes would otherwise keep the artifacts from ever going quiet.
        Some releases (6.1) run no separate writer at all.

        This is an active-engine predicate.  It intentionally never opens the
        temporary HDF: HDF5 readers can deny Windows writer access.  The caller
        must stop its owned process tree and run completed-file structural and
        solver-readiness validation separately after this method returns true.

        ``stability_state["enumeration_failures"]`` counts consecutive failed
        inventories for :meth:`_enumeration_failure_reason`.
        """
        writers = RasPreprocess._active_complete_preprocess_writers(
            tmp_hdf,
            started_at,
            observe_inventory,
        )
        if writers != (-1,):
            stability_state.pop("enumeration_failures", None)
        if writers:
            if writers == (-1,):
                logger.warning(
                    "Could not enumerate CompletePreProcess writers; refusing "
                    "gridded-preprocessing handoff for this poll"
                )
                stability_state["enumeration_failures"] = (
                    int(stability_state.get("enumeration_failures") or 0) + 1
                )
                # A failed current query cannot authorize handoff, but does
                # not invalidate a previously observed exact writer. Require
                # a later successful inventory and new quiescence checks.
                for key in (
                    "active_completepreprocess_pids", "writer_absent_since",
                    "fingerprint", "observed_at",
                ):
                    stability_state.pop(key, None)
                return False
            if stability_state.get("active_completepreprocess_pids") != writers:
                logger.info(
                    "Waiting for exact CompletePreProcess writer(s) before "
                    "stopping gridded preprocessing: %s",
                    ", ".join(str(pid) for pid in writers),
                )
            stability_state["completepreprocess_seen"] = True
            stability_state["active_completepreprocess_pids"] = writers
            stability_state.pop("writer_absent_since", None)
            stability_state.pop("fingerprint", None)
            stability_state.pop("observed_at", None)
            return False

        # HEC-RAS starts its unsteady solver only after preprocessing; with no
        # writer running (a successful scan), the solver's start is the handoff.
        # Some releases (6.1) never run a separate CompletePreProcess writer.
        # Completed-file validation still requires the materialized precipitation.
        if solver_started is not None and solver_started():
            stability_state.pop("active_completepreprocess_pids", None)
            stability_state["writer_observation"] = (
                "solver_started" if stability_state.get("completepreprocess_seen")
                else "solver_started_no_writer_observed")
            logger.info(
                "No CompletePreProcess writer is active and the owned unsteady "
                "solver started; stopping before it advances"
            )
            return True

        # The narrow process matcher may not have observed a writer yet.  That
        # absence is not evidence that no writer can still start, so it cannot
        # authorize an early stop or any HDF read.
        if not stability_state.get("completepreprocess_seen"):
            stability_state.pop("active_completepreprocess_pids", None)
            stability_state.pop("writer_absent_since", None)
            stability_state.pop("fingerprint", None)
            stability_state.pop("observed_at", None)
            return False

        readiness_hdf = tmp_hdf
        if allow_completed_hdf and not tmp_hdf.is_file():
            # A completed native run may consume/rename .tmp.hdf before the
            # quiet period ends. Only a changed final file from this launch
            # can serve as the existing post-stop full-result-copy fallback.
            final_hdf = tmp_hdf.with_name(tmp_hdf.name.replace(".tmp.hdf", ".hdf"))
            final_state = RasPreprocess._artifact_state(final_hdf)
            before = (artifact_baseline or {}).get(final_hdf)
            if final_state is not None and final_state != before:
                readiness_hdf = final_hdf

        if not RasPreprocess._preprocessing_artifacts_ready(
            readiness_hdf,
            b_file,
            x_file,
            artifact_baseline=artifact_baseline,
        ):
            stability_state.pop("writer_absent_since", None)
            stability_state.pop("fingerprint", None)
            stability_state.pop("observed_at", None)
            return False

        if defer_stat_quiescence:
            # Stop the owned launcher before it consumes .tmp.hdf for the
            # solver. The native writer has already exited. Stat quiescence
            # is checked after all owned processes stop and before HDF reads.
            stability_state["writer_observation"] = "writer_exited"
            return True

        now = time.monotonic()
        stability_state.pop("active_completepreprocess_pids", None)
        if "writer_absent_since" not in stability_state:
            stability_state["writer_absent_since"] = now
            stability_state["writer_observation"] = "writer_quiescent"
            logger.info(
                "Observed CompletePreProcess writer is no longer active; "
                "requiring %.1fs writer/stat quiescence",
                RasPreprocess._GRIDDED_PRECIPITATION_STABLE_SECONDS,
            )
            return False
        writer_absent_since = stability_state["writer_absent_since"]
        if (
            not isinstance(writer_absent_since, Number)
            or now - float(writer_absent_since)
            < RasPreprocess._GRIDDED_PRECIPITATION_STABLE_SECONDS
        ):
            return False
        current = (str(readiness_hdf), RasPreprocess._artifact_state(readiness_hdf))
        if stability_state.get("fingerprint") != current:
            stability_state["fingerprint"] = current
            stability_state["observed_at"] = now
            return False
        observed_at = stability_state.get("observed_at")
        return (
            isinstance(observed_at, Number)
            and now - float(observed_at)
            >= RasPreprocess._GRIDDED_PRECIPITATION_STABLE_SECONDS
        )

    @staticmethod
    def _validate_completed_gridded_preprocessing(
        tmp_hdf: Path,
    ) -> Tuple[bool, str]:
        """Run the expensive Linux input gate once after the writer is stopped."""
        before = RasPreprocess._artifact_state(tmp_hdf)
        if before is None:
            return False, f"missing {Path(tmp_hdf).name}"
        try:
            # This check reads property-table chunks to reject NaNs and also
            # verifies Geometry/GeomPreprocess.  Do not call it while the
            # Windows engine may still be writing the temporary HDF.
            from .RasApptainer import check_solver_ready

            problems = check_solver_ready(tmp_hdf, geom_preprocess=False)
        except Exception as exc:
            return False, f"could not validate completed {Path(tmp_hdf).name}: {exc}"
        after = RasPreprocess._artifact_state(tmp_hdf)
        if after != before:
            return False, f"{Path(tmp_hdf).name} changed during solver-readiness validation"
        if problems:
            return False, "; ".join(problems)
        return True, "ready"

    @staticmethod
    def _preprocessing_artifacts_ready(
        tmp_hdf: Path,
        b_file: Path,
        x_file: Path,
        artifact_baseline: Optional[
            Dict[Path, Optional[Tuple[int, int]]]
        ] = None,
    ) -> bool:
        """Return whether all preprocessing artifacts exist and are fresh."""
        artifacts = (Path(tmp_hdf), Path(b_file), Path(x_file))
        if any(
            not path.is_file() or path.stat().st_size == 0
            for path in artifacts
        ):
            return False
        if artifact_baseline is not None:
            for path in artifacts:
                before = artifact_baseline.get(path)
                if (
                    before is not None
                    and RasPreprocess._artifact_state(path) == before
                ):
                    return False
        return True

    @staticmethod
    def _materialized_gridded_precipitation_ready(
        tmp_hdf: Path,
        b_file: Path,
        x_file: Path,
        artifact_baseline: Optional[
            Dict[Path, Optional[Tuple[int, int]]]
        ] = None,
    ) -> bool:
        """Inspect a completed, writer-free HDF for gridded-rain structure.

        This is not safe while an owned HEC-RAS process may be writing the
        temporary HDF.  Active preprocessing uses
        :meth:`_completepreprocess_handoff_ready` instead.
        """
        if not RasPreprocess._preprocessing_artifacts_ready(
            tmp_hdf,
            b_file,
            x_file,
            artifact_baseline=artifact_baseline,
        ):
            return False
        materialized, _detail = (
            RasPreprocess._validate_materialized_gridded_precipitation(
                tmp_hdf
            )
        )
        return materialized

    @staticmethod
    def _preprocessing_ready(
        root_pid: int,
        tmp_hdf: Path,
        b_file: Path,
        x_file: Path,
        artifact_baseline: Optional[
            Dict[Path, Optional[Tuple[int, int]]]
        ] = None,
        require_materialized_gridded_precipitation: bool = False,
    ) -> bool:
        """Return whether owned preprocessing reached a safe handoff point.

        With gridded precipitation this method deliberately does not inspect
        the HDF while the owned process may still write it.  It therefore
        refuses the materialized-rain option; callers must use the dedicated
        CompletePreProcess lifecycle handoff and validate only after cleanup.
        """
        if not RasPreprocess._unsteady_compute_started(
            root_pid,
            tmp_hdf,
            b_file,
            x_file,
            artifact_baseline=artifact_baseline,
        ):
            return False
        if not require_materialized_gridded_precipitation:
            return True
        return False

    @staticmethod
    def _unsteady_compute_started(
        root_pid: int,
        tmp_hdf: Path,
        b_file: Path,
        x_file: Path,
        artifact_baseline: Optional[
            Dict[Path, Optional[Tuple[int, int]]]
        ] = None,
    ) -> bool:
        """Return True when this launch owns a ready unsteady compute process."""
        if not RasPreprocess._preprocessing_artifacts_ready(
            tmp_hdf,
            b_file,
            x_file,
            artifact_baseline=artifact_baseline,
        ):
            return False

        try:
            import psutil

            descendants = psutil.Process(int(root_pid)).children(recursive=True)
        except Exception:
            return False

        for child in descendants:
            candidates = []
            try:
                candidates.append(child.name())
            except Exception:
                pass
            try:
                command = child.cmdline()
                if command:
                    candidates.append(Path(command[0]).name)
            except Exception:
                pass
            if any(
                str(candidate).casefold() in RasPreprocess._UNSTEADY_PROCESS_NAMES
                for candidate in candidates
            ):
                return True
        return False

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen) -> None:
        """
        Kill a process and all its children.

        Uses psutil for reliable process tree termination. Falls back to
        process.kill() if psutil is unavailable or fails.

        Args:
            process: Running subprocess to terminate.
        """
        try:
            import psutil
        except Exception as e:
            logger.warning(
                f"psutil unavailable ({e}); falling back to process.kill()"
            )
            try:
                process.kill()
                process.wait(timeout=10)
            except Exception:
                pass
            return

        try:
            parent = psutil.Process(process.pid)
            # Killing only the launcher orphans HEC-RAS, so retry a transient
            # process-list failure before falling back to process.kill().
            attempts = RasPreprocess._CLEANUP_INVENTORY_ATTEMPTS
            for attempt in range(1, attempts + 1):
                try:
                    children = parent.children(recursive=True)
                    break
                except OSError:
                    if attempt == attempts:
                        raise
                    time.sleep(RasPreprocess._CLEANUP_INVENTORY_RETRY_SECONDS)

            # Kill children first, then parent
            for child in reversed(children):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass

            try:
                parent.kill()
            except psutil.NoSuchProcess:
                pass

            _, survivors = psutil.wait_procs(
                [*children, parent],
                timeout=10,
            )
            for survivor in survivors:
                try:
                    survivor.kill()
                except psutil.NoSuchProcess:
                    pass
            if survivors:
                _, survivors = psutil.wait_procs(survivors, timeout=2)
            if survivors:
                logger.warning(
                    "Owned HEC-RAS processes survived termination: %s",
                    ", ".join(str(item.pid) for item in survivors),
                )
            try:
                process.wait(timeout=2)
            except Exception:
                pass
            logger.debug("HEC-RAS process tree terminated")
        except psutil.NoSuchProcess:
            # GUI-subsystem Ras.exe can detach its exact-plan replacement and
            # allow the Python-owned launcher to exit before readiness is
            # observed. The exact-plan residue cleanup immediately following
            # this call handles that scoped handoff.
            try:
                process.wait(timeout=2)
            except Exception:
                pass
            logger.debug(
                "HEC-RAS launcher exited before process-tree termination"
            )
        except Exception as e:
            # GUI-subsystem launchers can disappear between psutil discovery
            # and termination. A successful direct fallback is an expected
            # cleanup race, not a user-actionable preprocessing warning.
            logger.debug(
                "psutil process-tree termination was unavailable (%s); "
                "falling back to process.kill()",
                e,
            )
            try:
                process.kill()
                process.wait(timeout=10)
            except Exception as fallback_error:
                logger.warning(
                    "Unable to terminate the owned HEC-RAS launcher after "
                    "psutil fallback: %s",
                    fallback_error,
                )

    @staticmethod
    def _terminate_exact_preprocess_residue(
        project_file: Path,
        plan_file: Path,
        tmp_hdf: Path,
        started_at: float,
        timeout_seconds: float = 10.0,
        known_processes: Tuple[object, ...] = (),
    ) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
        """Stop detached processes proven to belong to one preprocess launch.

        ``Ras.exe`` can return control to its parent while a replacement
        ``Ras.exe`` and ``RasProcess.exe CompletePreProcess`` continue in the
        background. Process ancestry is no longer sufficient after that
        handoff, so matching is deliberately narrow:

        * ``Ras.exe`` must contain the exact project and plan path arguments.
        * ``RasProcess.exe`` must request ``CompletePreProcess`` for the exact
          temporary plan HDF.
        * the process must have started within this preprocessing launch.

        Descendants of those exact roots are included, then children are
        terminated before parents. The returned tuples contain stopped and
        surviving PIDs respectively.

        A failed process inventory is retried a bounded number of times. If it
        keeps failing, only ``known_processes`` (exact launch-owned processes
        from an earlier successful inventory) are stopped, and the surviving
        tuple contains the sentinel ``-1``: shutdown was not verified. The
        sentinel is never a PID.
        """
        try:
            import psutil
        except Exception as exc:
            logger.warning(
                "Could not inspect detached preprocessing processes: %s",
                exc,
            )
            return (), (-1,)

        earliest_create_time = float(started_at) - 2.0
        roots = []

        attempts = RasPreprocess._CLEANUP_INVENTORY_ATTEMPTS
        for attempt in range(1, attempts + 1):
            processes = RasPreprocess._preprocess_process_inventory()
            if processes is not None or attempt == attempts:
                break
            time.sleep(RasPreprocess._CLEANUP_INVENTORY_RETRY_SECONDS)
        unverified = processes is None
        if unverified:
            roots.extend(known_processes)
        for candidate, info in processes or ():
            if RasPreprocess._is_exact_preprocess_root(
                info, project_file, plan_file, tmp_hdf, started_at,
            ):
                roots.append(candidate)

        targets = {}
        for root in roots:
            try:
                root_created = float(root.create_time())
                targets[(int(root.pid), root_created)] = root
                for child in root.children(recursive=True):
                    child_created = float(child.create_time())
                    if child_created >= earliest_create_time:
                        targets[(int(child.pid), child_created)] = child
            except psutil.NoSuchProcess:
                continue
            except (psutil.AccessDenied, OSError):
                # The root is proven launch-owned and is still stopped, but
                # its descendants are unknown.
                unverified = True

        if not targets:
            return (), ((-1,) if unverified else ())

        ordered = sorted(
            targets.items(),
            key=lambda item: item[1].pid,
            reverse=True,
        )
        requested = []
        refused = []
        stopped = []
        for (pid, create_time), target in ordered:
            try:
                if abs(float(target.create_time()) - create_time) > 1e-6:
                    continue
                target.terminate()
                requested.append(target)
            except psutil.NoSuchProcess:
                stopped.append(pid)
            except (psutil.AccessDenied, OSError):
                # Not waited on, but still checked as a survivor below.
                refused.append(target)
                logger.warning(
                    "Could not stop preprocessing PID %s",
                    pid,
                )

        alive = []
        if requested:
            gone, alive = psutil.wait_procs(
                requested,
                timeout=max(0.1, float(timeout_seconds)),
            )
            stopped.extend(int(item.pid) for item in gone)

        for target in alive:
            try:
                target.kill()
            except psutil.NoSuchProcess:
                stopped.append(int(target.pid))
            except (psutil.AccessDenied, OSError):
                logger.warning(
                    "Could not kill preprocessing PID %s",
                    target.pid,
                )

        if alive:
            gone, alive = psutil.wait_procs(alive, timeout=2.0)
            stopped.extend(int(item.pid) for item in gone)

        survivors = []
        for target in [*alive, *refused]:
            try:
                if target.is_running():
                    survivors.append(int(target.pid))
                else:
                    stopped.append(int(target.pid))
            except psutil.NoSuchProcess:
                stopped.append(int(target.pid))
            except (psutil.AccessDenied, OSError):
                survivors.append(int(target.pid))
        if unverified:
            survivors.append(-1)

        return tuple(sorted(set(stopped))), tuple(sorted(set(survivors)))

    @staticmethod
    def _clear_preprocessing_files(
        project_folder: Path,
        project_name: str,
        plan_num: str,
        geom_num: str,
    ) -> None:
        """
        Delete stale preprocessing files to force regeneration.

        Removes .tmp.hdf, .b##, .x##, and .bco## files. Final plan HDF and
        legacy .O## results are deliberately preserved.

        Args:
            project_folder: Path to the project folder.
            project_name: Project name (without extension).
            plan_num: Plan number (e.g., "01").
            geom_num: Geometry number (e.g., "04").
        """
        patterns = [
            f"{project_name}.p{plan_num}.tmp.hdf",
            f"{project_name}.b{plan_num}",
            f"{project_name}.x{geom_num}",
            f"{project_name}.bco{plan_num}",
        ]
        for pattern in patterns:
            target = project_folder / pattern
            if target.exists():
                try:
                    target.unlink()
                    logger.debug(f"Deleted: {target.name}")
                except Exception as e:
                    logger.warning(f"Could not delete {target.name}: {e}")

    @staticmethod
    def _fix_x_file_line_endings(x_file_path: Path) -> None:
        """
        Convert CRLF to LF in the .x## file for Linux compatibility.

        Only modifies the .x file — other project files are handled by
        ``RasCmdr.compute_plan_linux()`` via dos2unix.

        Args:
            x_file_path: Path to the .x## file.
        """
        try:
            content = x_file_path.read_bytes()
            if b'\r\n' in content:
                fixed = content.replace(b'\r\n', b'\n')
                x_file_path.write_bytes(fixed)
                logger.debug(f"Fixed CRLF→LF in {x_file_path.name}")
        except Exception as e:
            logger.warning(f"Could not fix line endings in {x_file_path.name}: {e}")
