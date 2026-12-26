"""
GeomPreprocessor - Geometry preprocessor file operations

This module provides functionality for managing HEC-RAS geometry preprocessor
files. Geometry preprocessor files contain computed hydraulic properties
derived from the geometry.

All methods are static and designed to be used without instantiation.

List of Functions:
- run_geometry_preprocessor() - Execute the native geometry preprocessor
- clear_geompre_files() - Clear geometry preprocessor files for plan files
- invalidate_legacy_geometry_hdf_preprocessor_cache() - Backup-first,
  explicitly acknowledged recovery for exact HEC-RAS 5.x/6.x schemas
- clear_geompre_hdf() - Deprecated compatibility wrapper for guarded recovery
- compute_rust_experimental() - EXPERIMENTAL Rust geometry preprocessing into a geometry HDF copy
- validate_rust_equivalence() - EXPERIMENTAL native vs Rust equivalence harness

Example Usage:
    >>> from ras_commander import GeomPreprocessor, RasPlan
    >>>
    >>> # Clone a plan and geometry
    >>> new_plan_number = RasPlan.clone_plan("01")
    >>> new_geom_number = RasPlan.clone_geom("01")
    >>>
    >>> # Set the new geometry for the cloned plan
    >>> RasPlan.set_geom(new_plan_number, new_geom_number)
    >>> plan_path = RasPlan.get_plan_path(new_plan_number)
    >>>
    >>> # Clear geometry preprocessor files to ensure clean results
    >>> GeomPreprocessor.clear_geompre_files(plan_path)
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional, Sequence, Union

from .._data_errors import (
    data_errors_identity,
    log_data_errors,
    read_data_errors,
    summarize_data_errors,
)
from .._geometry_exclusion import (
    GeometryExclusion,
    GeometryExclusionHeldError,
    GeometryExclusionUnavailableError,
    acquire_launch_gate,
)
from .._ras_text import _write_ras_text
from .._time_budget import (
    as_limit,
    deadline_after,
    describe_limit,
    remaining_budget,
    validate_time_limit,
    wait_timeout,
)
from .._rasprocess_messages import iter_native_lines, native_warning_messages
from ..ComputeResults import GeometryPreprocessResult
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from ..RasDialogWatchdog import (
    RasBlockingDialogError,
    _blocking_form_reason,
    _DialogWatchdogRequiredError,
    _start_launch_dialog_watchdog,
)
from ..fast_hdf import read_attr, reraise_required
from ..RasBco import BcoMonitor
from ..RasPlan import RasPlan
from ..RasPrj import ras
from ..RasUtils import RasUtils
from .._single_plan_project import (
    SinglePlanProjectError,
    SinglePlanProjectTransaction,
    _write_file_atomically,
    active_project_launches,
    ensure_project_available,
    release_label,
    describe_launch_blockers,
    single_plan_project_required,
)
from ..results.ResultsParser import ResultsParser

if TYPE_CHECKING:
    from ._rust_preprocess import RustEquivalenceReport, RustPreprocessResult

logger = get_logger(__name__)


GEOMETRY_PREPROCESSOR_FLOW_START_SIGNALS = [
    "Starting Steady Flow Computations",
    "Steady Flow Simulation Version",
    "Starting Unsteady Flow Computations",
    "Unsteady Flow Computations",
    "Quasi-Unsteady Flow Computations",
    "Sediment Computations",
]

GEOMETRY_PREPROCESSOR_BLOCKING_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in [
        r"\bDSS path needs correction\b",
        r"\bterrain\b.*\b(not found|missing|unable|cannot|failed)\b",
        r"\bland\s+cover\b.*\b(not found|missing|unable|cannot|failed)\b",
        r"\bprojection\b.*\b(not found|missing|unable|cannot|failed)\b",
        r"\b(could not find|file not found|not found|missing file)\b",
        r"\b(unable|cannot)\s+(open|read|load)\b",
        r"\bfatal\b",
    ]
]

GEOMETRY_PREPROCESSOR_GEOMETRY_ONLY_RUN_FLAGS = {
    "Run UNet": "0",
    "Run PostProcess": "0",
    "Run RASMapper": "0",
    "Run Sediment": "0",
    "Run WQNet": "0",
}


class _NativeExitHandle:
    """A Windows process handle held from discovery until the exit code is read.

    The handle keeps the process object, and so its exit code, alive after the
    process exits. Its creation time is checked against the psutil identity so
    a reused PID is never mistaken for the original child.
    """

    _SYNCHRONIZE = 0x00100000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102
    _ERROR_INVALID_PARAMETER = 87
    _STILL_ACTIVE = 259
    _INFINITE = 0xFFFFFFFF
    # psutil (>= 5.7.0, the declared floor) reports Windows creation times from
    # the same FILETIME at 1 microsecond precision; allow its float rounding but
    # not a different process. psutil < 5.7.0 truncated to whole seconds.
    _CREATE_TIME_TOLERANCE = 0.01

    def __init__(self, kernel32, handle):
        self._kernel32 = kernel32
        self._handle = handle

    @classmethod
    def open(cls, pid: int, create_time: float) -> "_NativeExitHandle":
        import ctypes
        from ctypes import wintypes

        import psutil

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (
            ctypes.POINTER(wintypes.FILETIME),
        ) * 4
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(
            cls._SYNCHRONIZE | cls._PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            error = ctypes.get_last_error()
            if error == cls._ERROR_INVALID_PARAMETER:
                raise psutil.NoSuchProcess(
                    pid, msg="exited before its exit-status handle could be opened"
                )
            raise ctypes.WinError(error)
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(error)
        created = (times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) / 1e7 - 11644473600
        if abs(created - float(create_time)) > cls._CREATE_TIME_TOLERANCE:
            kernel32.CloseHandle(handle)
            raise psutil.NoSuchProcess(pid, msg="PID now belongs to a different process")
        return cls(kernel32, handle)

    def wait(self, timeout: Optional[float]) -> tuple:
        """Return ``(exit_code, timed_out)`` after waiting up to ``timeout`` seconds.

        ``None`` (no time limit, see ``_time_budget.wait_timeout``) or an
        infinite value waits with ``INFINITE``.
        """
        import ctypes
        from ctypes import wintypes

        self._kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
        )
        if timeout is None or math.isinf(timeout):
            milliseconds = self._INFINITE
        else:
            # Finite waits stay strictly below INFINITE.
            milliseconds = min(int(max(0.0, float(timeout)) * 1000), self._INFINITE - 1)
        result = self._kernel32.WaitForSingleObject(self._handle, milliseconds)
        if result == self._WAIT_TIMEOUT:
            return None, True
        if result != self._WAIT_OBJECT_0:
            raise ctypes.WinError(ctypes.get_last_error())
        code = wintypes.DWORD()
        if not self._kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value == self._STILL_ACTIVE:
            raise OSError("process handle signaled but reports STILL_ACTIVE")
        return int(code.value), False

    def close(self) -> None:
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


class GeomPreprocessor:
    """
    A class for managing HEC-RAS geometry preprocessor files.

    All methods are static and designed to be used without instantiation.
    """

    # Windows: hold a native process handle from discovery so a short-lived
    # child's exit code survives its exit (see _watch_preprocess_child).
    _NATIVE_EXIT_HANDLES = os.name == "nt"

    @staticmethod
    @log_call
    def run_geometry_preprocessor(
        plan_number: Union[str, int, float, Path],
        ras_object=None,
        max_wait: Optional[float] = None,
        force: bool = True,
        clear_messages: bool = True,
        clear_geompre: bool = False,
        geometry_only: bool = True,
        restore_plan_settings: bool = True,
        flow_start_signals: Optional[List[str]] = None,
        dialog_watchdog: bool = True,
        native_worker_threads: int | None = 1,
        require_complete_products: bool = False,
        engine: str = "native",
        rust_engine_path: Optional[Union[str, Path]] = None,
        *,
        require_dialog_watchdog: bool = False,
    ) -> GeometryPreprocessResult:
        """
        Run HEC-RAS geometry preprocessing and review detailed compute messages.

        Launches the selected engine on the caller's writable project copy and
        waits for normal launcher and preprocessing-child exit. Compute messages
        are diagnostic signals, never permission to terminate a successful run.
        A timeout terminates owned work and returns failure. HDF inspection occurs
        only before launch and after process completion; all handles opened by
        this method are closed before engine execution.

        Before touching geometry, wait up to 30 seconds within ``max_wait`` for
        the same plan's previous native tree and temporary-HDF handles to close.
        An unverified handoff returns failure with
        ``GEOMETRY_PREPROCESS_HANDOFF_TIMEOUT`` and never starts another engine.
        It does not terminate a previous caller's processes.

        Authored geometry inputs must survive unchanged. Native products must be
        freshly generated and complete for the current mesh; obsolete incoming
        parent products may be replaced. Geometry text, HDF-only associations,
        Projection and Manning calibration define the retained inputs. Known
        native product tables are invalidated before launch. Completion checking
        does not establish hydraulic acceptance. This method emits a result and
        captured stdout, modifies native artifacts in the project copy, and
        restores temporary plan flags when requested. It changes no CRS or units.

        Args:
            plan_number: Plan number or path to a plan file.
            ras_object (RasPrj, optional): Optional RasPrj instance. If None, uses the global ras.
            max_wait: Optional time budget in seconds, including setup and all
                observed native children. ``None`` (default) sets no time
                limit: the call waits until HEC-RAS and every observed
                preprocessing child exit, because large models can
                legitimately preprocess for hours. A positive number bounds
                the call; expiry terminates owned work and returns a failed
                result. Zero, negative and non-numeric values are rejected.
            force: If True, set ``Run HTab=-1`` and
                ``UNET Use Existing IB Tables=0`` to recompute rating curves
                at all internal boundaries.
            clear_messages: Delete stale compute-message files before running.
            clear_geompre: Delete stale ``.c##`` files before running.
            geometry_only: If True, temporarily disables unsteady flow,
                post-processing, RAS Mapper, sediment, and water-quality run
                flags where those plan settings exist. This keeps validation
                focused on geometry preprocessing. On HEC-RAS 7.0.2, whose
                command line computes every plan listed in the project, the
                project is temporarily reduced to the selected plan for the
                launch (as ``RasCmdr.compute_plan`` does) so no other plan is
                preprocessed or run; the original project bytes are restored
                after the owned processes exit.
            restore_plan_settings: Restore original ``Run HTab`` and
                related run flag values after the run.
            flow_start_signals: Optional diagnostic message strings. Detection
                does not shorten the normal-exit wait.
            dialog_watchdog: Monitor and dismiss recognized native dialogs
                of the Ras.exe this call starts and its children only.
                A native launch in Windows session 0 without an active watchdog logs a warning.
            require_dialog_watchdog: Raise ``RuntimeError`` before launching Ras.exe
                if the dialog watchdog cannot run (default False).
            native_worker_threads: Managed preprocessing worker-pool limit.
                Defaults to a requested limit of one for geometry-only work;
                it does not guarantee deterministic native products.
                Positive integers are allowed; None retains the inherited pool
                settings. Hydraulic solver core settings are unchanged. The
                override applies only when geometry_only=True.
            require_complete_products: If True, refuse unqualified structure-bearing
                2D geometry before cache invalidation. Defaults to False for
                compatibility: structures run with the normal lifecycle checks,
                but report completion contract not qualified for structures.
                For them, a Manning's n calibration override that HEC-RAS
                changes or drops is logged as a WARNING and listed in
                ``completion_contract["calibration_table"]["issues"]``; it
                does not fail the call.
                Structure-free geometry always receives the complete product checks.
            engine: Geometry-preprocessing engine. ``"native"`` (default):
                HEC-RAS preprocesses the geometry, as before. ``"rust"``
                (EXPERIMENTAL, not for regulatory use): the ``ras-preprocess``
                engine writes the tables into the existing HEC-RAS 7.0.2
                geometry HDF in place; a refused component, a geometry or
                runtime other than HEC-RAS 7.0.2, a missing, incomplete or
                stale geometry HDF, or a missing engine raises (see Raises).
                ``"auto"``: try the Rust engine and fall back to native
                preprocessing when it refuses, is unavailable or fails without
                changing the geometry HDF. Outputs of the two engines are
                never mixed in one geometry. The choice, any fallback reason
                and the refused components are in ``result.preprocess_engine``
                and logged at INFO. One ``max_wait`` budget covers the handoff
                wait, the Rust attempt and any native fallback, and
                ``elapsed_seconds`` is measured from the start of the call.
                The Rust route writes the geometry HDF that ``geom_df``
                records for the plan's ``Geom File=`` and holds the
                geometry's advisory exclusion through the write-back. It
                honours ``clear_messages``; ``clear_geompre=True`` is a native
                request (``"rust"`` raises ``ValueError``, ``"auto"``
                preprocesses natively).
            rust_engine_path: ``ras-preprocess`` executable for ``"rust"`` and
                ``"auto"``. Default: ``RAS_COMMANDER_PREPROCESS_ENGINE``, then
                ``ras-preprocess`` on ``PATH``. Ignored for ``"native"``.

        Returns:
            GeometryPreprocessResult: Bool-compatible validation result. When
            the run writes ``<project>.p##.data_errors.txt`` (HEC-RAS rejected
            the model data), its entries lead ``error`` as
            ``HEC_RAS_DATA_ERRORS: ...`` and are kept in ``data_errors``.
            ``preprocess_engine`` records the requested and used engine.

        Raises:
            RuntimeError: If ``require_dialog_watchdog=True`` and a native launch
                needs a dialog watchdog that cannot run.
            ValueError: ``engine`` is not ``"native"``, ``"rust"`` or ``"auto"``,
                or ``engine="rust"`` with ``require_complete_products=True``
                (a native completion check), ``geometry_only=False`` (a
                native plan run) or ``clear_geompre=True`` (a native
                ``.c##`` rebuild); ``"auto"`` then preprocesses natively.
            RustPreprocessRefusedError: ``engine="rust"`` and the geometry is
                outside the engine's qualified scope; ``exc.components`` lists
                the refused components and ``exc.reason`` the reason id.
            RustPreprocessNotFoundError: ``engine="rust"`` and no engine was found.
            RustPreprocessError: ``engine="rust"`` and the engine failed, or
                (``"rust"`` or ``"auto"``) the geometry HDF changed although the
                Rust write did not complete.
        """
        from ._preprocess_engine import (
            PreprocessEngineSelection,
            normalize_engine,
            rust_geometry_hdf,
        )

        engine = normalize_engine(engine)
        native_kwargs = dict(
            ras_object=ras_object, max_wait=max_wait, force=force,
            clear_messages=clear_messages, clear_geompre=clear_geompre,
            geometry_only=geometry_only, restore_plan_settings=restore_plan_settings,
            flow_start_signals=flow_start_signals, dialog_watchdog=dialog_watchdog,
            native_worker_threads=native_worker_threads,
            require_complete_products=require_complete_products,
            require_dialog_watchdog=require_dialog_watchdog,
        )
        if engine == "native":
            result = GeomPreprocessor._run_native_geometry_preprocessor(plan_number, **native_kwargs)
            result.preprocess_engine = {"requested": "native", "engine_used": "native"}
            return result

        start_time = time.time()
        unrun = {"requested": engine, "engine_used": None}
        # One time budget covers the handoff, engine discovery, the Rust
        # attempt and any native fallback.
        try:
            max_wait = validate_time_limit(max_wait, "max_wait")
        except ValueError:
            return GeometryPreprocessResult(
                success=False, preprocess_engine=unrun,
                error="GEOMETRY_PREPROCESS_INVALID_TIMEOUT: max_wait must be positive or None",
            )
        deadline = deadline_after(start_time, max_wait)
        # Requests only native preprocessing can honour: the completion
        # contract is a native product check, and geometry_only=False asks for
        # the plan itself to run, which the tables-only Rust route never does.
        native_only = (
            "require_complete_products=True requests the native completion contract"
            if require_complete_products else
            "geometry_only=False runs the plan with native HEC-RAS"
            if not geometry_only else
            # Deleting .c## files is a native preprocessing request; the Rust
            # route writes the geometry HDF only and leaves them untouched.
            "clear_geompre=True asks native HEC-RAS to rebuild the .c## preprocessor files"
            if clear_geompre else None
        )
        if native_only:
            if engine == "rust":
                raise ValueError(
                    f"engine='rust' cannot honour this request: {native_only}; use engine='native' "
                    "(or 'auto', which then preprocesses natively)"
                )
            result = GeomPreprocessor._run_native_geometry_preprocessor(plan_number, **native_kwargs)
            result.preprocess_engine = PreprocessEngineSelection(
                requested=engine, engine_used="native", fallback_reason=native_only,
            ).to_dict()
            logger.info("Geometry preprocessing engine: native HEC-RAS (requested 'auto'; %s)", native_only)
            return result

        ras_obj = ras_object or ras
        try:
            ras_obj.check_initialized()
            plan_path = GeomPreprocessor._resolve_plan_path(plan_number, ras_obj)
            plan_num = GeomPreprocessor._extract_plan_number(plan_path)
            geometry_number = GeomPreprocessor._resolve_geometry_number(plan_path, plan_num, ras_obj)
            flow_type = GeomPreprocessor._resolve_flow_type(plan_num, ras_obj)
        except Exception as exc:
            return GeometryPreprocessResult(
                success=False, error=f"Cannot resolve plan {plan_number}: {exc}",
                elapsed_seconds=time.time() - start_time,
                preprocess_engine=unrun,
            )
        project_folder = Path(ras_obj.project_folder)
        # The write target comes from project metadata (geom_df), reconciled
        # with the plan's live Geom File= reference by the engine selector.
        geometry_hdf_path = rust_geometry_hdf(ras_obj, geometry_number)
        # Held from the in-use check through the write-back, so no native
        # launch of a plan on this geometry can start in between.
        exclusion = GeometryExclusion(
            project_folder, ras_obj.project_name, geometry_number,
            owner="GeomPreprocessor.run_geometry_preprocessor",
            purpose=f"Rust geometry preprocessing for plan {plan_num}",
            wait=as_limit(max(0.0, deadline - time.time())),
        )
        try:
            return GeomPreprocessor._run_rust_route(
                plan_number, engine, rust_engine_path, ras_obj, plan_path, plan_num,
                geometry_number, flow_type, project_folder, geometry_hdf_path, exclusion,
                start_time, deadline, unrun, native_kwargs,
                clear_messages=clear_messages, restore_plan_settings=restore_plan_settings,
            )
        finally:
            exclusion.release()

    @staticmethod
    def _run_rust_route(
        plan_number, engine, rust_engine_path, ras_obj, plan_path, plan_num,
        geometry_number, flow_type, project_folder, geometry_hdf_path, exclusion,
        start_time, deadline, unrun, native_kwargs, *, clear_messages, restore_plan_settings,
    ) -> GeometryPreprocessResult:
        """The ``"rust"``/``"auto"`` route of :meth:`run_geometry_preprocessor`."""
        from ._preprocess_engine import (
            _sha256,
            ensure_geometry_not_in_use,
            select_and_run_rust,
            unlocked_fallback,
        )

        # The same bounded handoff as the native route: a previous native
        # writer of this plan must have exited, and no caller may hold the
        # geometry HDF open, before the Rust route reads or writes it.
        try:
            try:
                exclusion.acquire()
            except GeometryExclusionUnavailableError as exc:
                if engine != "auto" or not exc.unsupported:
                    raise
                selection = unlocked_fallback(engine, exc)
                result = GeomPreprocessor._run_native_geometry_preprocessor(
                    plan_number, **{**native_kwargs, "max_wait": as_limit(max(0.0, deadline - time.time()))})
                result.elapsed_seconds = time.time() - start_time
                selection.elapsed_seconds = result.elapsed_seconds
                result.preprocess_engine = selection.to_dict()
                return result
            message_paths = (
                GeomPreprocessor._compute_message_paths(project_folder, ras_obj.project_name, plan_num)
                if clear_messages else []
            )
            GeomPreprocessor._wait_for_previous_native_exit(
                Path(ras_obj.prj_file),
                plan_path,
                project_folder / f"{ras_obj.project_name}.p{plan_num}.tmp.hdf",
                # clear_messages: stale compute messages of an earlier native
                # run must not be read as evidence about these tables.
                paths_to_clear=message_paths,
                timeout_seconds=min(30.0, max(0.0, deadline - time.time())),
            )
            GeomPreprocessor._require_closed_geometry_hdf(geometry_hdf_path)
            # Any other plan that uses this geometry must not be running.
            ensure_geometry_not_in_use(ras_obj, geometry_number, plan_num)
            if restore_plan_settings:
                # A previous native call that had to defer restoring this
                # plan's temporary run flags left a verified backup; with its
                # processes now proved gone, restore it as the native route does.
                deferred = GeomPreprocessor._adopt_deferred_plan_backup(plan_path)
                if deferred is not None:
                    GeomPreprocessor._restore_plan_file(plan_path, deferred)
                    if plan_path.read_bytes() != deferred:
                        raise RuntimeError("GEOMETRY_PLAN_RESTORE_FAILED: original plan bytes differ")
                    GeomPreprocessor._discard_plan_backup(plan_path)
                    logger.info("Restored the deferred original settings of %s", plan_path.name)
        except (RuntimeError, OSError) as exc:
            return GeometryPreprocessResult(
                success=False, plan_number=plan_num, geometry_number=geometry_number,
                flow_type=flow_type, error=str(exc), elapsed_seconds=time.time() - start_time,
                timed_out=GeomPreprocessor._is_time_limit_error(exc),
                preprocess_engine=unrun,
            )
        remaining = deadline - time.time()
        if remaining <= 0:
            return GeometryPreprocessResult(
                success=False, plan_number=plan_num, geometry_number=geometry_number,
                flow_type=flow_type, timed_out=True, elapsed_seconds=time.time() - start_time,
                error="GEOMETRY_PREPROCESS_TIMEOUT: max_wait was used up before the Rust engine could start",
                preprocess_engine=unrun,
            )
        selection = select_and_run_rust(
            plan_num, geometry_number, geometry_hdf_path, ras_obj,
            engine=engine, rust_engine_path=rust_engine_path, timeout=as_limit(remaining),
        )
        if selection.engine_used == "native":
            left = deadline - time.time()
            if left <= 0:
                selection.elapsed_seconds = time.time() - start_time
                return GeometryPreprocessResult(
                    success=False, plan_number=plan_num, geometry_number=geometry_number,
                    flow_type=flow_type, timed_out=True, elapsed_seconds=time.time() - start_time,
                    error=("GEOMETRY_PREPROCESS_TIMEOUT: the max_wait budget was used up before "
                           "the native fallback could start"),
                    preprocess_engine=selection.to_dict(),
                )
            # The native route takes the exclusion for its own launch; holding
            # it here would block other launches for the whole native run.
            exclusion.release()
            result = GeomPreprocessor._run_native_geometry_preprocessor(
                plan_number, **{**native_kwargs, "max_wait": as_limit(left)})
            result.elapsed_seconds = time.time() - start_time
            selection.elapsed_seconds = result.elapsed_seconds
            result.preprocess_engine = selection.to_dict()
            return result

        rust = selection.rust_result
        after = _sha256(geometry_hdf_path)
        return GeometryPreprocessResult(
            success=True,
            plan_number=plan_num,
            geometry_number=geometry_number,
            flow_type=flow_type,
            elapsed_seconds=time.time() - start_time,
            command=subprocess.list2cmdline([str(c) for c in rust.command]),
            return_code=0,
            executable_path=Path(rust.engine.path),
            executable_sha256=rust.engine.sha256,
            input_hdf_path=geometry_hdf_path,
            input_hdf_sha256_before=rust.source_sha256,
            input_hdf_sha256_after=after,
            output_changed=after != rust.source_sha256,
            hdf_readable=True,
            geometry_group_present=True,
            artifact_paths=[geometry_hdf_path],
            preprocess_engine=selection.to_dict(),
        )

    @staticmethod
    def _run_native_geometry_preprocessor(
        plan_number: Union[str, int, float, Path],
        ras_object=None,
        max_wait: Optional[float] = None,
        **kwargs,
    ) -> GeometryPreprocessResult:
        """Run native preprocessing and check the land-cover association.

        HEC-RAS can rebuild a deleted geometry HDF without its land-cover
        association. A lost association is logged as a warning and recorded in
        ``GeometryPreprocessResult.landcover_association``.
        """
        from .._landcover_association_guard import capture_for_plan, check_for_plan

        landcover_before = capture_for_plan(
            plan_number, ras_object if ras_object is not None else ras
        )
        result = GeomPreprocessor._run_native_geometry_preprocessor_impl(
            plan_number, ras_object=ras_object, max_wait=max_wait, **kwargs
        )
        record = check_for_plan(landcover_before, operation="geometry preprocessing")
        if record is not None:
            result.landcover_association = record
        return result

    @staticmethod
    def _run_native_geometry_preprocessor_impl(
        plan_number: Union[str, int, float, Path],
        ras_object=None,
        max_wait: Optional[float] = None,
        force: bool = True,
        clear_messages: bool = True,
        clear_geompre: bool = False,
        geometry_only: bool = True,
        restore_plan_settings: bool = True,
        flow_start_signals: Optional[List[str]] = None,
        dialog_watchdog: bool = True,
        native_worker_threads: int | None = 1,
        require_complete_products: bool = False,
        *,
        require_dialog_watchdog: bool = False,
    ) -> GeometryPreprocessResult:
        """Native HEC-RAS implementation of :meth:`run_geometry_preprocessor`."""
        start_time = time.time()
        ras_obj = ras_object or ras
        stdio = None
        process = None
        plan_num = ""
        geometry_number = None
        flow_type = "Unknown"
        command_text = ""
        process = None
        completion_contract = {}
        owned_registry = {"children": {}, "parent_identity": None}
        single_plan_guard = None
        launch_gate = None
        if not isinstance(require_complete_products, bool):
            return GeometryPreprocessResult(success=False, error="GEOMETRY_PREPROCESS_INVALID_CONTRACT: require_complete_products must be boolean")
        try:
            max_wait = validate_time_limit(max_wait, "max_wait")
        except ValueError:
            return GeometryPreprocessResult(
                success=False,
                error="GEOMETRY_PREPROCESS_INVALID_TIMEOUT: max_wait must be positive or None",
            )
        if native_worker_threads is not None and (
            isinstance(native_worker_threads, bool)
            or not isinstance(native_worker_threads, int)
            or native_worker_threads < 1
        ):
            return GeometryPreprocessResult(success=False, error="GEOMETRY_PREPROCESS_INVALID_WORKERS: native_worker_threads must be positive or None")

        try:
            ras_obj.check_initialized()
        except Exception as exc:
            return GeometryPreprocessResult(
                success=False,
                error=f"Project not initialized: {exc}",
                elapsed_seconds=time.time() - start_time,
            )

        try:
            plan_path = GeomPreprocessor._resolve_plan_path(plan_number, ras_obj)
            plan_num = GeomPreprocessor._extract_plan_number(plan_path)
            geometry_number = GeomPreprocessor._resolve_geometry_number(
                plan_path, plan_num, ras_obj
            )
            flow_type = GeomPreprocessor._resolve_flow_type(plan_num, ras_obj)

            project_folder = Path(ras_obj.project_folder)
            project_name = ras_obj.project_name
            prj_file = Path(ras_obj.prj_file)
            ras_exe_path = Path(ras_obj.ras_exe_path)

            if not plan_path.exists():
                return GeometryPreprocessResult(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    flow_type=flow_type,
                    error=f"Plan file not found: {plan_path}",
                    elapsed_seconds=time.time() - start_time,
                )

            if not prj_file.exists():
                return GeometryPreprocessResult(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    flow_type=flow_type,
                    error=f"Project file not found: {prj_file}",
                    elapsed_seconds=time.time() - start_time,
                )

            if not ras_exe_path.exists():
                return GeometryPreprocessResult(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    flow_type=flow_type,
                    error=f"HEC-RAS executable not found: {ras_exe_path}",
                    elapsed_seconds=time.time() - start_time,
                )

            # Refuse a project that another launch has reduced to its own plan,
            # before this call changes the plan or its messages.
            ensure_project_available(prj_file)

            message_paths = GeomPreprocessor._compute_message_paths(
                project_folder, project_name, plan_num
            )
            hdf_message_path = project_folder / f"{project_name}.p{plan_num}.hdf"
            tmp_hdf_path = project_folder / f"{project_name}.p{plan_num}.tmp.hdf"

            # The geometry's advisory exclusion: never read, mutate or launch
            # on a geometry the experimental Rust route is writing. It is taken
            # before the geometry snapshot and any project change, and held
            # until Ras.exe is visible to the Rust route's process inventory.
            launch_gate = acquire_launch_gate(
                project_folder, project_name, geometry_number,
                owner="GeomPreprocessor.run_geometry_preprocessor",
                purpose=f"native launch of plan {plan_num}",
                wait=as_limit(remaining_budget(max_wait, time.time() - start_time)),
            )

            # A previous preprocessing call may return before a detached native
            # process or Wine releases the temporary HDF. Do not inspect or
            # invalidate geometry, change the plan, or launch into that handoff.
            handoff_deadline = time.monotonic() + min(
                30.0, remaining_budget(max_wait, time.time() - start_time)
            )
            GeomPreprocessor._wait_for_previous_native_exit(
                prj_file,
                plan_path,
                tmp_hdf_path,
                paths_to_clear=[],
                timeout_seconds=max(0.0, handoff_deadline - time.monotonic()),
            )

            # A previous call that had to defer its plan restoration left the
            # original plan bytes in a durable backup; the plan on disk still
            # holds that call's temporary run flags.
            original_plan_text = None
            plan_backup_path = None
            if restore_plan_settings:
                original_plan_text = GeomPreprocessor._adopt_deferred_plan_backup(plan_path)
                if original_plan_text is not None:
                    plan_backup_path = GeomPreprocessor._plan_backup_paths(plan_path)[0]
                else:
                    original_plan_text = plan_path.read_bytes()

            geometry_hdf_path = (
                project_folder / f"{project_name}.g{geometry_number}.hdf"
            )
            GeomPreprocessor._require_closed_geometry_hdf(geometry_hdf_path)
            GeomPreprocessor._geometry_hdf_inventory(
                geometry_hdf_path
            )
            from ._preprocess_contract import snapshot, invalidate_products, validate

            geometry_text_path = geometry_hdf_path.with_suffix("")
            expected_contract = snapshot(
                geometry_text_path, geometry_hdf_path,
                require_complete_products=require_complete_products,
            )
            qualified_areas = expected_contract["areas"] if expected_contract["contract_qualified"] else {}
            completion_contract = {
                "schema": "ras-geometry-completion/v1",
                "text_sha256": expected_contract["text_sha256"],
                "inputs_preserved": None,
                "products_complete": False,
                "invalidated_products": [],
                "geometry_backup_path": None,
                "native_worker_threads": native_worker_threads if geometry_only else None,
                "lifecycle_verified": False,
                "plan_restored": False,
                "plan_backup_path": None,
            }
            invalidated_products = []
            geometry_backup_path = None
            if (clear_geompre or qualified_areas) and geometry_hdf_path.exists():
                import shutil
                import uuid

                geometry_backup_path = geometry_hdf_path.with_name(
                    geometry_hdf_path.name + f".preprocess-{uuid.uuid4().hex}.bak"
                )
                shutil.copy2(geometry_hdf_path, geometry_backup_path)
                completion_contract["geometry_backup_path"] = str(geometry_backup_path)
            if clear_messages:
                # Retain the backup-first contract even when a handoff fails.
                GeomPreprocessor._wait_for_previous_native_exit(
                    prj_file,
                    plan_path,
                    tmp_hdf_path,
                    paths_to_clear=message_paths + [tmp_hdf_path],
                    timeout_seconds=max(
                        0.0,
                        min(
                            handoff_deadline - time.monotonic(),
                            remaining_budget(max_wait, time.time() - start_time),
                        ),
                    ),
                )
            process = None
            prior_data_errors = None
            _watchdog = None
            stdio = tempfile.TemporaryFile()  # noqa: SIM115 - closed by the outer finally
            child_monitor = {
                "saw_child": False,
                "timed_out": False,
                "tmp_hdf_path": None,
                "errors": [],
            }

            if restore_plan_settings and plan_backup_path is None:
                # Keep the original plan durably before any run flag changes,
                # so a restoration deferred past this call can still use it.
                plan_backup_path = GeomPreprocessor._write_plan_backup(
                    plan_path, original_plan_text
                )

            try:
                _watchdog = _start_launch_dialog_watchdog(
                    enabled=dialog_watchdog,
                    required=require_dialog_watchdog,
                    operation="geometry preprocessing",
                    plan_number=plan_num,
                )
                BcoMonitor.enable_detailed_logging(plan_path)

                if force:
                    RasPlan._update_geom_preprocessor_file(
                        plan_path, run_htab=-1, use_ib_tables=0,
                    )

                if geometry_only:
                    GeomPreprocessor._set_plan_run_flags(
                        plan_path,
                        GEOMETRY_PREPROCESSOR_GEOMETRY_ONLY_RUN_FLAGS,
                    )

                from ..RasCmdr import RasCmdr

                command_text = RasCmdr._build_compute_command(
                    ras_obj, prj_file, plan_path
                )
                logger.debug("Running HEC-RAS geometry preprocessor validation:")
                logger.debug(command_text)

                # HEC-RAS 7.0.2+ computes every plan listed in the project and
                # ignores the plan argument and Current Plan. Expose only the
                # selected plan for this owned launch.
                if single_plan_project_required(
                    ras_exe_path=ras_exe_path,
                    ras_version=getattr(ras_obj, "ras_version", None),
                ):
                    single_plan_guard = SinglePlanProjectTransaction(
                        prj_file,
                        plan_num,
                        launch_owner="GeomPreprocessor.run_geometry_preprocessor",
                    )
                    try:
                        single_plan_guard.apply()
                    except SinglePlanProjectError as guard_error:
                        release = release_label(
                            ras_exe_path=ras_exe_path,
                            ras_version=getattr(ras_obj, "ras_version", None),
                        )
                        raise RuntimeError(
                            "GEOMETRY_SINGLE_PLAN_GUARD: could not expose plan "
                            f"{plan_num} as the only HEC-RAS {release} project plan: "
                            f"{guard_error}"
                        ) from guard_error
                    completion_contract["single_plan_project"] = single_plan_guard.to_dict()

                if GeomPreprocessor._resolve_geometry_number(plan_path, plan_num, ras_obj) != geometry_number:
                    raise RuntimeError(
                        "GEOMETRY_PLAN_REFERENCE_CHANGED: selected plan geometry changed before launch"
                    )
                if clear_geompre or qualified_areas:
                    if qualified_areas:
                        invalidated_products = invalidate_products(geometry_hdf_path)
                        completion_contract["invalidated_products"] = invalidated_products
                    GeomPreprocessor.clear_geompre_files(plan_path, ras_object=ras_obj)
                # A report an earlier run left must never explain this one.
                prior_data_errors = data_errors_identity(
                    project_folder, project_name, plan_num
                )
                if remaining_budget(max_wait, time.time() - start_time) <= 0:
                    raise RuntimeError(
                        "GEOMETRY_PREPROCESS_TIMEOUT: max_wait was used up before "
                        "HEC-RAS could start"
                    )
                process = subprocess.Popen(
                    command_text,
                    cwd=str(project_folder),
                    executable=str(ras_exe_path),
                    shell=False,
                    stdout=stdio,
                    stderr=subprocess.STDOUT,
                    env=GeomPreprocessor._native_worker_environment(
                        native_worker_threads if geometry_only else None
                    ),
                )
                import psutil

                # Capture ownership before watchdogs or monitoring hooks can raise.
                owned_registry["parent_identity"] = (
                    process.pid, psutil.Process(process.pid).create_time()
                )
                # Ras.exe is now visible to the Rust route's process inventory.
                if launch_gate is not None:
                    launch_gate.release()
                if _watchdog:
                    _watchdog.add_pid(process.pid)

                monitor_result = GeomPreprocessor._monitor_compute_messages(
                    process=process,
                    message_paths=message_paths,
                    start_time=start_time,
                    max_wait=max_wait,
                    signals=flow_start_signals
                    or GEOMETRY_PREPROCESSOR_FLOW_START_SIGNALS,
                    owned_registry=owned_registry,
                    watchdog=_watchdog,
                )

                timed_out = monitor_result["timed_out"]
                signal_detected = monitor_result["signal_detected"]

                lifecycle_errors = monitor_result.get("errors", [])
                if timed_out or lifecycle_errors:
                    logger.error("Geometry preprocessing timed out; terminating HEC-RAS.")
                    lifecycle_errors.extend(GeomPreprocessor._terminate_process_tree(
                        process, parent_identity=owned_registry["parent_identity"]
                    ) or [])
                    child_monitor = GeomPreprocessor._wait_for_preprocess_child(
                        tmp_hdf_path=tmp_hdf_path,
                        start_time=start_time,
                        max_wait=0,
                        tracked_children=monitor_result.get("children", ()),
                        owned_registry=owned_registry,
                    )
                else:
                    process.wait()
                    child_monitor = GeomPreprocessor._wait_for_preprocess_child(
                        tmp_hdf_path=tmp_hdf_path,
                        start_time=start_time,
                        max_wait=max_wait,
                        tracked_children=monitor_result.get("children", ()),
                        owned_registry=owned_registry,
                    )
            except BaseException as exc:
                cleanup_errors = []
                if process is not None:
                    cleanup_errors.extend(GeomPreprocessor._terminate_process_tree(
                        process, parent_identity=owned_registry["parent_identity"]
                    ) or [])
                    cleanup_errors.extend(GeomPreprocessor._terminate_tracked_children(
                        tuple(owned_registry["children"].values())
                    ))
                if isinstance(exc, Exception) and process is not None:
                    raise RuntimeError(
                        "GEOMETRY_PROCESS_COMPLETION_UNVERIFIED: " + str(exc)
                        + ("; " + "; ".join(cleanup_errors) if cleanup_errors else "")
                    ) from exc
                raise
            finally:
                try:
                    if _watchdog:
                        _watchdog.stop()
                finally:
                    # Run both restorations even when the first one fails, so
                    # a failed project restore never leaves the plan's run
                    # flags disabled; report every failure together.
                    restore_errors = []
                    engines_active = False
                    try:
                        if single_plan_guard is not None and single_plan_guard.applied:
                            # Restore the full plan list only once no engine is
                            # using the project; otherwise keep the recoverable
                            # backup and claim and fail with the recovery path.
                            conflicts, inventory_complete = active_project_launches(prj_file)
                            engines_active = bool(conflicts) or not inventory_complete
                            restore_outcome = single_plan_guard.restore(
                                owned_quiescent=not engines_active,
                                blocking_detail=describe_launch_blockers(
                                    conflicts, inventory_complete
                                ),
                            )
                            completion_contract["single_plan_project"] = single_plan_guard.to_dict()
                            if not restore_outcome.ok:
                                restore_errors.append(
                                    "GEOMETRY_SINGLE_PLAN_RESTORE_FAILED: "
                                    f"{restore_outcome.detail}"
                                )
                    except Exception as restore_exc:
                        restore_errors.append(
                            f"GEOMETRY_SINGLE_PLAN_RESTORE_FAILED: {restore_exc}"
                        )
                    finally:
                        if restore_plan_settings and original_plan_text is not None:
                            completion_contract["plan_restored"] = False
                            if engines_active:
                                # Never write project files while an engine
                                # may still read them. The original plan stays
                                # in its durable backup for the next call.
                                kept = GeomPreprocessor._keep_plan_backup(
                                    plan_path, plan_backup_path, original_plan_text
                                )
                                completion_contract["plan_backup_path"] = kept
                                restore_errors.append(
                                    "GEOMETRY_PLAN_RESTORE_DEFERRED: HEC-RAS engines "
                                    "still use the project or could not be ruled "
                                    "out; plan settings were not "
                                    f"restored in {plan_path.name}"
                                    + (
                                        f"; the original plan is kept in {kept} and "
                                        "is restored by the next geometry "
                                        "preprocessor run of this plan"
                                        if kept else ""
                                    )
                                )
                            else:
                                try:
                                    GeomPreprocessor._restore_plan_file(
                                        plan_path, original_plan_text
                                    )
                                    completion_contract["plan_restored"] = (
                                        plan_path.read_bytes() == original_plan_text
                                    )
                                    if not completion_contract["plan_restored"]:
                                        restore_errors.append(
                                            "GEOMETRY_PLAN_RESTORE_FAILED: original "
                                            "plan bytes differ"
                                        )
                                except Exception as plan_exc:
                                    detail = str(plan_exc)
                                    restore_errors.append(
                                        detail
                                        if detail.startswith("GEOMETRY_PLAN_RESTORE_FAILED")
                                        else f"GEOMETRY_PLAN_RESTORE_FAILED: {detail}"
                                    )
                                if completion_contract["plan_restored"]:
                                    GeomPreprocessor._discard_plan_backup(plan_path)
                                else:
                                    kept = GeomPreprocessor._keep_plan_backup(
                                        plan_path, plan_backup_path, original_plan_text
                                    )
                                    completion_contract["plan_backup_path"] = kept
                                    if kept:
                                        restore_errors.append(
                                            f"the original plan is kept in {kept}"
                                        )
                        if restore_errors:
                            raise RuntimeError("; ".join(restore_errors))

            if process is None:
                raise RuntimeError("HEC-RAS process was not started")

            stdio.seek(0)
            stdout = stdio.read().decode("utf-8", errors="replace")
            stdio.close()
            if stdout:
                logger.debug(stdout)

            if timed_out or child_monitor["timed_out"]:
                return GeometryPreprocessResult(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    flow_type=flow_type,
                    elapsed_seconds=time.time() - start_time,
                    command=command_text,
                    return_code=process.returncode,
                    timed_out=True,
                    stdout=stdout,
                    completion_contract=completion_contract,
                    signal_detected=signal_detected,
                    error=f"GEOMETRY_PREPROCESS_TIMEOUT: timed out after {describe_limit(max_wait)}"
                    + ("; " + "; ".join(lifecycle_errors + child_monitor.get("errors", []))
                       if lifecycle_errors or child_monitor.get("errors") else ""),
                )

            if lifecycle_errors or child_monitor.get("errors"):
                return GeometryPreprocessResult(
                    success=False,
                    plan_number=plan_num,
                    geometry_number=geometry_number,
                    flow_type=flow_type,
                    elapsed_seconds=time.time() - start_time,
                    command=command_text,
                    return_code=process.returncode,
                    error="GEOMETRY_PROCESS_COMPLETION_UNVERIFIED: "
                    + "; ".join(lifecycle_errors + child_monitor.get("errors", [])),
                    completion_contract=completion_contract,
                )

            existing_message_paths, messages = (
                GeomPreprocessor._read_compute_messages(
                    message_paths,
                    hdf_message_path=hdf_message_path,
                    modified_after=start_time,
                )
            )
            artifact_paths = GeomPreprocessor._preprocessor_artifacts(
                project_folder,
                project_name,
                plan_num,
                geometry_number,
                tmp_hdf_path=tmp_hdf_path,
                modified_after=start_time,
            )

            native_messages = (
                GeomPreprocessor._join_message_sources(messages, stdout)
                if expected_contract["contract_qualified"] else messages
            )
            native_warnings = list(dict.fromkeys(native_warning_messages(native_messages)))
            if native_warnings:
                logger.warning(
                    "HEC-RAS reported %d geometry warning(s): %s",
                    len(native_warnings),
                    "; ".join(native_warnings),
                )
            parsed = ResultsParser.parse_compute_messages(native_messages)
            blocking_lines = GeomPreprocessor._find_blocking_message_lines(native_messages)
            # HEC-RAS records why it rejected the model data only in
            # <project>.p##.data_errors.txt; compute messages stay silent.
            data_errors_file, data_errors = read_data_errors(
                project_folder,
                project_name,
                plan_num,
                modified_after=start_time,
                prior_identity=prior_data_errors,
            )

            errors = []
            if data_errors:
                log_data_errors(data_errors_file, data_errors)
                errors.append("HEC_RAS_DATA_ERRORS: " + summarize_data_errors(data_errors))
            if timed_out:
                errors.append(f"Timed out after {describe_limit(max_wait)}")
            if child_monitor["timed_out"]:
                errors.append(
                    f"Timed out after {describe_limit(max_wait)} waiting for RasProcess.exe"
                )
            if process.returncode != 0:
                errors.append(f"HEC-RAS exited with code {process.returncode}")
            if parsed["has_errors"]:
                errors.append(parsed["first_error_line"] or "Compute messages contain errors")
            if blocking_lines:
                errors.append(blocking_lines[0])
            if not artifact_paths:
                errors.append(
                    "No geometry preprocessor artifacts found "
                    f"(.c{geometry_number}, .g{geometry_number}.hdf, .x{geometry_number}, or .b{plan_num})"
                )
            missing_inventory = []
            missing_products = []
            lifecycle_evidence = {
                "lifecycle_verified": process.returncode == 0,
                "plan_restored": completion_contract.get("plan_restored", False),
            }
            if "single_plan_project" in completion_contract:
                lifecycle_evidence["single_plan_project"] = completion_contract["single_plan_project"]
            if not timed_out and not child_monitor["timed_out"]:
                missing_inventory, missing_products, completion_contract = validate(
                    geometry_text_path, geometry_hdf_path, expected_contract, start_time
                )
                completion_contract["invalidated_products"] = invalidated_products
                completion_contract["geometry_backup_path"] = (
                    str(geometry_backup_path) if geometry_backup_path is not None else None
                )
                completion_contract["native_worker_threads"] = native_worker_threads if geometry_only else None
                completion_contract.update(lifecycle_evidence)
                calibration_issues = completion_contract.get("calibration_table", {}).get("issues")
                if calibration_issues and not expected_contract["contract_qualified"]:
                    # Geometry with 2D structures has no qualified contract to
                    # fail, so report every affected class and column instead.
                    logger.warning(
                        "The Manning's n calibration table of %s was not preserved, "
                        "or could not be checked, after HEC-RAS geometry preprocessing "
                        "(%d issue(s)): %s. A lost override leaves the land-cover "
                        "layer's base value in effect. Review the roughness before "
                        "using results.",
                        geometry_hdf_path.name,
                        len(calibration_issues),
                        "; ".join(calibration_issues),
                    )
                if missing_inventory:
                    errors.append("GEOMETRY_INPUT_CHANGED: " + "; ".join(missing_inventory))
                if missing_products:
                    errors.append("GEOMETRY_PRODUCTS_INCOMPLETE: " + "; ".join(missing_products))
            geometry_hdf_ready, geometry_hdf_reason = (
                GeomPreprocessor._geometry_hdf_readiness(
                    geometry_hdf_path,
                    flow_type=flow_type,
                )
            )
            if geometry_only and not geometry_hdf_ready:
                errors.append(
                    "Geometry HDF is not semantically ready: "
                    f"{geometry_hdf_reason}"
                )
            if not existing_message_paths and not (geometry_only and artifact_paths):
                errors.append("No compute messages were produced")

            elapsed = time.time() - start_time
            return GeometryPreprocessResult(
                success=not errors,
                plan_number=plan_num,
                geometry_number=geometry_number,
                flow_type=flow_type,
                elapsed_seconds=elapsed,
                command=command_text,
                return_code=process.returncode,
                timed_out=timed_out or child_monitor["timed_out"],
                stdout=stdout,
                missing_geometry_inventory=missing_inventory,
                missing_geometry_products=missing_products,
                completion_contract=completion_contract,
                signal_detected=signal_detected,
                compute_message_paths=existing_message_paths,
                warnings=native_warnings,
                artifact_paths=artifact_paths,
                error_count=parsed["error_count"] + len(blocking_lines) + len(data_errors),
                warning_count=parsed["warning_count"],
                first_error_line=(data_errors[0] if data_errors else None)
                or parsed["first_error_line"]
                or (blocking_lines[0] if blocking_lines else None),
                error="; ".join(errors) if errors else None,
                data_errors=data_errors,
                data_errors_path=data_errors_file,
            )

        except _DialogWatchdogRequiredError:
            raise
        except Exception as exc:
            logger.exception("Geometry preprocessor validation failed")
            return GeometryPreprocessResult(
                success=False,
                plan_number=plan_num,
                geometry_number=geometry_number,
                flow_type=flow_type,
                command=command_text,
                return_code=getattr(process, "returncode", None),
                error=str(exc),
                timed_out=GeomPreprocessor._is_time_limit_error(exc),
                elapsed_seconds=time.time() - start_time,
                completion_contract=completion_contract,
            )
        finally:
            if launch_gate is not None:
                launch_gate.release()
            if stdio is not None:
                stdio.close()

    @staticmethod
    def _is_time_limit_error(exc: BaseException) -> bool:
        """Whether a failure before launch means that ``max_wait`` expired."""
        return isinstance(exc, GeometryExclusionHeldError) or str(exc).startswith(
            ("GEOMETRY_PREPROCESS_HANDOFF_TIMEOUT:", "GEOMETRY_PREPROCESS_TIMEOUT:")
        )

    @staticmethod
    def _native_worker_environment(worker_threads: int | None) -> dict:
        """Bound the managed worker pool without changing caller environment."""
        from .._native_worker_environment import worker_environment

        return worker_environment(worker_threads)

    @staticmethod
    def _resolve_plan_path(
        plan_number: Union[str, int, float, Path],
        ras_obj,
    ) -> Path:
        """Resolve a plan selector to a plan path."""
        if isinstance(plan_number, Path) and plan_number.exists():
            return plan_number
        if isinstance(plan_number, str):
            candidate = Path(plan_number)
            if candidate.exists():
                return candidate
        plan_path = RasPlan.get_plan_path(plan_number, ras_obj)
        if plan_path is None:
            raise FileNotFoundError(f"Plan not found: {plan_number}")
        return Path(plan_path)

    @staticmethod
    def _extract_plan_number(plan_path: Path) -> str:
        """Extract a two-digit plan number from a .p## path."""
        match = re.search(r"\.p(\d+)$", plan_path.name, re.IGNORECASE)
        if not match:
            raise ValueError(f"Could not determine plan number from {plan_path}")
        return RasUtils.normalize_ras_number(match.group(1))

    @staticmethod
    def _resolve_geometry_number(plan_path: Path, plan_num: str, ras_obj) -> str:
        """Resolve the exact on-disk plan reference, never a cached geometry."""
        reference = RasPlan.get_plan_value(plan_path, "Geom File", ras_object=ras_obj)
        match = re.fullmatch(r"g(\d{1,2})", str(reference or "").strip(), re.IGNORECASE)
        if not match:
            raise ValueError(
                f"GEOMETRY_PLAN_REFERENCE_INVALID: {plan_path} has Geom File={reference!r}"
            )
        return RasUtils.normalize_ras_number(match.group(1))

    @staticmethod
    def _resolve_flow_type(plan_num: str, ras_obj) -> str:
        """Return the canonical steady, unsteady, or quasi-unsteady type."""
        try:
            from ..RasPlan import RasPlan

            return RasPlan.get_plan_flow_type(plan_num, ras_obj)
        except Exception:
            return "Unknown"

    @staticmethod
    def _compute_message_paths(
        project_folder: Path,
        project_name: str,
        plan_num: str,
    ) -> List[Path]:
        """Return all detailed compute-message paths ras-commander should inspect."""
        return [
            project_folder / f"{project_name}.bco{plan_num}",
            project_folder / f"{project_name}.p{plan_num}.comp_msgs.txt",
            project_folder / f"{project_name}.p{plan_num}.computeMsgs.txt",
            project_folder / f"{project_name}.p{plan_num}.data_errors.txt",
            project_folder / f"{project_name}.p{plan_num}.data_warnings.txt",
        ]

    @staticmethod
    def _delete_files(paths: list[Path]) -> None:
        """Delete stale files, propagating a locked or inaccessible artifact."""
        for path in paths:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _probe_temporary_file_release(path: Path) -> None:
        """Acquire and release an exclusive handle without reading HDF bytes."""
        if not path.exists():
            return
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            # OPEN_EXISTING; no sharing, creation, truncation or HDF inspection.
            handle = create(str(path), 0xC0000000, 0, None, 3, 0, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            if not close(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            import fcntl

            with path.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)

    @staticmethod
    def _wait_for_previous_native_exit(
        project_file: Path,
        plan_file: Path,
        tmp_hdf: Path,
        *,
        paths_to_clear: list[Path],
        timeout_seconds: float,
    ) -> None:
        """Wait for this plan's native tree and file handles; never kill it.

        Exact path matches establish scope; retained PID/create-time pairs also
        cover children after their parent exits. Unknown ownership fails closed.
        The caller bounds this handoff to 30 seconds within its overall budget.
        """
        import psutil

        from ..RasPreprocess import RasPreprocess

        normalize = RasPreprocess._normalized_preprocess_path
        project, plan, temporary = map(normalize, (project_file, plan_file, tmp_hdf))
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        tracked = {}
        detail = "native process ownership is unverified"
        while True:
            try:
                inventory = RasPreprocess._preprocess_process_inventory()
                if inventory is None:
                    raise RuntimeError("native process ownership is unverified")
                for candidate, info in inventory:
                    arguments = {normalize(argument) for argument in info["cmdline"]}
                    if not (temporary in arguments or {project, plan} <= arguments):
                        continue
                    for process in [candidate, *candidate.children(recursive=True)]:
                        if (
                            process is not candidate
                            and GeomPreprocessor._is_wine_display_child(process)
                        ):
                            continue
                        tracked[(process.pid, process.create_time())] = process
                active = []
                for (pid, created), process in tuple(tracked.items()):
                    try:
                        alive = (
                            process.create_time() == created and process.is_running()
                        )
                        alive = alive and process.status() != psutil.STATUS_ZOMBIE
                    except psutil.NoSuchProcess:
                        alive = False
                    if alive:
                        active.append(pid)
                    else:
                        del tracked[(pid, created)]
                if active:
                    detail = "previous native processes still active: " + ", ".join(
                        map(str, active)
                    )
                else:
                    GeomPreprocessor._probe_temporary_file_release(tmp_hdf)
                    GeomPreprocessor._delete_files(paths_to_clear)
                    return
            except psutil.NoSuchProcess:
                # A root may exit between inventory and child discovery. Its
                # already retained children still need verification next pass.
                detail = "native process exited during handoff inventory"
            except (OSError, psutil.Error, RuntimeError) as exc:
                detail = f"{tmp_hdf.name}: {exc}"
            if time.monotonic() >= deadline:
                raise RuntimeError("GEOMETRY_PREPROCESS_HANDOFF_TIMEOUT: " + detail)
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    @staticmethod
    def _read_plan_preprocessor_settings(plan_path: Path) -> dict:
        """Read plan preprocessor flags so temporary force settings can be restored."""
        settings = {}
        content = plan_path.read_text(encoding="utf-8", errors="ignore")
        for line in content.splitlines():
            stripped = line.lstrip()
            for key in (
                "Run HTab",
                "UNET Use Existing IB Tables",
                "Run UNet",
                "Run PostProcess",
                "Run RASMapper",
                "Run Sediment",
                "Run WQNet",
            ):
                if stripped.startswith(f"{key}="):
                    settings[key] = stripped.split("=", 1)[1].strip()
        return settings

    @staticmethod
    def _set_plan_run_flags(plan_path: Path, settings: dict[str, str]) -> None:
        """Temporarily set optional plan run flags when they exist."""
        lines = plan_path.read_text(encoding="utf-8", errors="ignore").splitlines(
            keepends=True
        )
        updated = []
        for line in lines:
            stripped = line.lstrip()
            replacement = None
            for key, value in settings.items():
                if stripped.startswith(f"{key}="):
                    prefix = line[: len(line) - len(stripped)]
                    replacement = f"{prefix}{key}= {value} \n"
                    break
            updated.append(replacement if replacement is not None else line)
        _write_ras_text(plan_path, "".join(updated), encoding="utf-8")

    @staticmethod
    def _restore_plan_preprocessor_settings(plan_path: Path, settings: dict) -> None:
        """Restore selected plan preprocessor flags."""
        if not settings:
            return
        lines = plan_path.read_text(encoding="utf-8", errors="ignore").splitlines(
            keepends=True
        )
        restored = []
        for line in lines:
            stripped = line.lstrip()
            replacement = None
            for key, value in settings.items():
                if stripped.startswith(f"{key}="):
                    prefix = line[: len(line) - len(stripped)]
                    replacement = f"{prefix}{key}= {value}\n"
                    break
            restored.append(replacement if replacement is not None else line)
        _write_ras_text(plan_path, "".join(restored), encoding="utf-8")

    @staticmethod
    def _plan_backup_paths(plan_path: Path) -> tuple[Path, Path]:
        """Return the durable original-plan backup and its manifest."""
        backup = plan_path.with_name(plan_path.name + ".geompre-backup")
        return backup, backup.with_name(backup.name + ".json")

    @staticmethod
    def _write_plan_backup(plan_path: Path, original: bytes) -> Path:
        """Durably keep the original plan before its run flags change.

        Any manifest left beside an older backup is removed: the manifest is
        written only when this call cannot restore the plan itself.
        """
        backup, manifest = GeomPreprocessor._plan_backup_paths(plan_path)
        try:
            manifest.unlink()
        except FileNotFoundError:
            pass
        _write_file_atomically(backup, original, None)
        return backup

    @staticmethod
    def _keep_plan_backup(
        plan_path: Path, backup: Optional[Path], original: bytes
    ) -> Optional[str]:
        """Record which plan state a kept backup restores; return its path.

        The manifest names the plan bytes this call left on disk. A later
        call reuses the backup only while the plan still has exactly those
        bytes, so a plan edited in the meantime is never overwritten.
        """
        if backup is None:
            return None
        _, manifest = GeomPreprocessor._plan_backup_paths(plan_path)
        try:
            if not backup.is_file() or backup.read_bytes() != original:
                _write_file_atomically(backup, original, None)
            record = {
                "schema": "ras-geometry-plan-backup/v1",
                "plan": plan_path.name,
                "original_sha256": hashlib.sha256(original).hexdigest(),
                "modified_sha256": hashlib.sha256(plan_path.read_bytes()).hexdigest(),
                "created": time.time(),
            }
            _write_file_atomically(
                manifest, json.dumps(record, indent=2).encode("utf-8"), None
            )
        except OSError as exc:
            logger.error(
                "Could not record the original-plan backup %s: %s", backup, exc
            )
        return str(backup)

    @staticmethod
    def _discard_plan_backup(plan_path: Path) -> None:
        """Remove the backup once the plan is proved restored."""
        for path in GeomPreprocessor._plan_backup_paths(plan_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("Could not remove plan backup %s: %s", path, exc)

    @staticmethod
    def _adopt_deferred_plan_backup(plan_path: Path) -> Optional[bytes]:
        """Return the original plan bytes a deferred restoration kept.

        The backup is reused only when its manifest proves the plan on disk
        is exactly the state the deferring call left. A backup that matches
        the plan is simply removed; any other leftover backup is renamed
        aside (never deleted) and the plan on disk is treated as original.
        """
        backup, manifest = GeomPreprocessor._plan_backup_paths(plan_path)
        if not backup.exists() and not manifest.exists():
            return None
        current = plan_path.read_bytes()
        original = None
        try:
            original = backup.read_bytes()
            record = json.loads(manifest.read_text(encoding="utf-8"))
            if (
                record.get("plan") == plan_path.name
                and record.get("original_sha256") == hashlib.sha256(original).hexdigest()
                and record.get("modified_sha256") == hashlib.sha256(current).hexdigest()
            ):
                logger.warning(
                    "Plan %s still holds the temporary run flags of an earlier "
                    "geometry preprocessor run whose restoration was deferred; "
                    "its original settings are restored from %s after this run",
                    plan_path.name,
                    backup,
                )
                return original
        except (OSError, ValueError, AttributeError):
            pass
        if original is not None and original == current:
            GeomPreprocessor._discard_plan_backup(plan_path)
            return None
        stamp = time.strftime("%Y%m%dT%H%M%S")
        for path in (backup, manifest):
            if path.exists():
                aside = path.with_name(f"{path.name}.stale-{stamp}")
                if path is manifest:
                    aside = backup.with_name(f"{backup.name}.stale-{stamp}.json")
                os.replace(path, aside)
        logger.warning(
            "Plan %s changed since an earlier deferred restoration kept %s; the "
            "current plan is used and the old backup was renamed with a "
            ".stale-%s suffix",
            plan_path.name,
            backup,
            stamp,
        )
        return None

    @staticmethod
    def _restore_plan_file(plan_path: Path, original_text: bytes) -> None:
        """Restore the plan file exactly after temporary validation edits."""
        from .._ras_text import _replace_ras_bytes

        try:
            _replace_ras_bytes(plan_path, original_text)
        except OSError as exc:
            raise RuntimeError(f"GEOMETRY_PLAN_RESTORE_FAILED: {exc}") from exc

    @staticmethod
    def _monitor_compute_messages(
        process: subprocess.Popen,
        message_paths: List[Path],
        start_time: float,
        max_wait: Optional[float],
        signals: List[str],
        owned_registry: Optional[dict] = None,
        watchdog=None,
    ) -> dict:
        """Wait for normal exit, retaining message signals as diagnostics.

        Raises ``RasBlockingDialogError`` when ``watchdog`` recorded an error
        form that stops this launch; the caller then ends the owned processes.

        Never inspect the geometry HDF while the engine may own it. Quiet file
        statistics and nonempty topology cannot establish flush/close completion.
        """
        positions = {path: 0 for path in message_paths}
        signal_detected = None
        deadline = deadline_after(time.monotonic(), remaining_budget(max_wait, time.time() - start_time))
        owned_registry = owned_registry if owned_registry is not None else {"children": {}}
        children = owned_registry["children"]
        import psutil

        try:
            parent = psutil.Process(process.pid)
            identity = (process.pid, parent.create_time())
            if owned_registry.get("parent_identity") not in (None, identity):
                return {"signal_detected": None, "timed_out": False,
                        "children": tuple(children.values()),
                        "errors": ["launcher identity changed before monitoring"]}
            owned_registry["parent_identity"] = identity
        except psutil.NoSuchProcess:
            return {"signal_detected": None, "timed_out": False, "children": (),
                    "errors": [] if process.poll() is not None else
                    ["launcher disappeared before its exit was observed"]}
        while process.poll() is None:
            blocked_reason = _blocking_form_reason(watchdog)
            if blocked_reason:
                raise RasBlockingDialogError(blocked_reason)
            if time.monotonic() >= deadline:
                return {"signal_detected": signal_detected, "timed_out": True,
                        "children": tuple(children.values()), "errors": []}
            try:
                for child in parent.children(recursive=True):
                    try:
                        # Desktop, console and plot-display helpers may remain
                        # alive under Wine after all geometry writers exit.
                        # Unknown children still require a confirmed exit.
                        if not child.is_running():
                            continue
                        identity = (child.pid, child.create_time())
                        if identity not in children:
                            # Retain ownership before optional role queries can fail.
                            children[identity] = {
                                "identity": identity, "process": child,
                                "finished": False, "exit_code": None, "error": None,
                                "timed_out": False, "unwatched": True,
                            }
                        if GeomPreprocessor._is_wine_display_child(child):
                            children.pop(identity, None)
                            continue
                        if children[identity].get("unwatched"):
                            children[identity] = GeomPreprocessor._watch_preprocess_child(child, deadline)
                    except psutil.NoSuchProcess:
                        continue
            except psutil.NoSuchProcess:
                if process.poll() is None:
                    return {"signal_detected": signal_detected, "timed_out": False,
                            "children": tuple(children.values()),
                            "errors": ["launcher disappeared before its exit was observed"]}
            except (psutil.Error, OSError) as exc:
                return {"signal_detected": signal_detected, "timed_out": False,
                        "children": tuple(children.values()), "errors": [str(exc)]}
            for path in message_paths:
                try:
                    if path.stat().st_mtime < start_time - 1:
                        continue
                    with path.open("r", encoding="utf-8", errors="ignore") as handle:
                        handle.seek(positions[path])
                        chunk = handle.read()
                        positions[path] = handle.tell()
                    for signal in signals:
                        if signal.lower() in chunk.lower():
                            signal_detected = signal
                except OSError:
                    continue
            time.sleep(0.5)
        return {"signal_detected": signal_detected, "timed_out": False,
                "children": tuple(children.values()), "errors": []}

    @staticmethod
    def _is_wine_display_child(child: Any) -> bool:
        """Identify Wine display processes by their exact non-file invocation."""
        from .._native_helper import _is_wine_helper_runtime

        if not _is_wine_helper_runtime():
            return False
        try:
            name = child.name().casefold()
            if name not in {"explorer.exe", "conhost.exe", "rasplotdriver.exe"}:
                return False
            arguments = child.cmdline()[1:]
        except OSError as exc:
            # Wine can report invalid handles during a short-lived child's
            # optional role query. An unknown role remains supervised.
            if getattr(exc, "winerror", None) == 6:
                return False
            raise
        if name == "explorer.exe":
            return arguments == ["/desktop"]
        if name == "rasplotdriver.exe":
            return len(arguments) == 1 and arguments[0].isdigit()
        return (
            len(arguments) == 3 and arguments[0] == "--server"
            and re.fullmatch(r"0x[0-9a-fA-F]+", arguments[1]) is not None
            and arguments[2:] == ["--headless"]
        )

    @staticmethod
    def _require_closed_geometry_hdf(path: Path) -> None:
        """Reject caller-owned h5py file handles rather than closing them silently."""
        import h5py

        resolved = path.resolve()
        for file_id in h5py.h5f.get_obj_ids(types=h5py.h5f.OBJ_FILE):
            filename = h5py.h5f.get_name(file_id).decode("utf-8")
            if Path(filename).resolve() == resolved:
                raise RuntimeError(
                    "GEOMETRY_HDF_OPEN: close the geometry HDF handle before preprocessing"
                )

    @staticmethod
    def _geometry_hdf_inventory(path: Path) -> dict:
        """Snapshot object kinds and attribute names, closing the file on return."""
        import h5py

        if not path.exists():
            return {}
        result = {}
        with h5py.File(path, "r") as handle:
            def capture(name, obj):
                result[name] = {
                    "kind": "dataset" if isinstance(obj, h5py.Dataset) else "group",
                    "attributes": tuple(sorted(obj.attrs)),
                }
            capture("/", handle)
            handle.visititems(capture)
        return result

    @staticmethod
    def _missing_geometry_inventory(expected: dict, actual: dict) -> list[str]:
        """List missing objects, changed kinds, and lost attribute names."""
        missing = []
        for name, spec in expected.items():
            if name not in actual or spec["kind"] != actual[name]["kind"]:
                missing.append(name)
                continue
            missing.extend(
                f"{name}@{attribute}"
                for attribute in spec["attributes"]
                if attribute not in actual[name]["attributes"]
            )
        return sorted(missing)

    @staticmethod
    def _geometry_hdf_readiness(
        geometry_hdf_path: Path,
        flow_type: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Return whether a compiled geometry HDF contains usable geometry.

        HEC-RAS creates a small HDF placeholder containing only an empty
        ``/Geometry`` group before it imports the text geometry.  File
        existence, non-zero size, and a quiet modification time therefore do
        not prove preprocessing is complete.

        For a classified 2D plan, require at least one flow area with non-empty
        cell and face topology.  For other plan types, require a recognized,
        non-empty geometry feature collection.  The check is read-only and
        returns a diagnostic instead of raising while HEC-RAS still owns the
        file.
        """
        path = Path(geometry_hdf_path)
        if not path.is_file():
            return False, f"missing file: {path}"
        try:
            if path.stat().st_size <= 0:
                return False, f"empty file: {path}"
        except OSError as exc:
            return False, f"could not stat {path}: {exc}"

        try:
            import h5py

            with h5py.File(path, "r") as hdf:
                if not read_attr(hdf, "File Type", None):
                    return False, "root File Type attribute is absent"
                if "Geometry" not in hdf:
                    return False, "/Geometry group is absent"

                normalized_flow_type = str(flow_type or "").casefold()
                if "2d" in normalized_flow_type:
                    collection_path = "Geometry/2D Flow Areas"
                    if collection_path not in hdf:
                        return False, "/Geometry/2D Flow Areas is absent"
                    collection = hdf[collection_path]
                    attributes = collection.get("Attributes")
                    if attributes is None or attributes.shape[0] == 0:
                        return False, "2D Flow Areas/Attributes is empty"

                    ready_areas = []
                    for name, item in collection.items():
                        if name == "Attributes" or not isinstance(item, h5py.Group):
                            continue
                        cells = item.get("Cells Center Coordinate")
                        faces = item.get("Faces FacePoint Indexes")
                        if (
                            cells is not None
                            and faces is not None
                            and cells.shape[0] > 0
                            and faces.shape[0] > 0
                        ):
                            ready_areas.append(name)
                    if not ready_areas:
                        return False, "no 2D flow area has non-empty cell/face topology"
                    return True, f"2D geometry ready: {', '.join(ready_areas)}"

                collection_paths = (
                    "Geometry/Cross Sections/Attributes",
                    "Geometry/River Centerlines/Attributes",
                    "Geometry/Storage Areas/Attributes",
                    "Geometry/Structures/Attributes",
                    "Geometry/SA 2D Area Conn/Attributes",
                    "Geometry/2D Flow Areas/Attributes",
                )
                populated = []
                for collection_path in collection_paths:
                    dataset = hdf.get(collection_path)
                    if dataset is not None and getattr(dataset, "shape", (0,))[0] > 0:
                        populated.append(collection_path)
                if not populated:
                    return False, "no recognized geometry feature collection is populated"
                return True, f"geometry ready: {', '.join(populated)}"
        except Exception as exc:
            reraise_required(exc)
            return False, f"could not inspect geometry HDF: {type(exc).__name__}: {exc}"

    @staticmethod
    def _wait_for_preprocess_child(
        tmp_hdf_path: Path,
        start_time: float,
        max_wait: Optional[float],
        tracked_children: tuple = (),
        owned_registry: Optional[dict] = None,
    ) -> dict[str, Any]:
        """Wait for tracked and exact-path preprocessing children; never infer file quietness."""
        import psutil

        deadline = deadline_after(time.monotonic(), remaining_budget(max_wait, time.time() - start_time))
        children = owned_registry["children"] if owned_registry is not None else {}
        children.update({tuple(record["identity"]): record for record in tracked_children})
        errors = []
        timed_out = False
        exit_codes = {}
        try:
            while True:
                for pid in GeomPreprocessor._ras_processes_using_path(tmp_hdf_path):
                    try:
                        child = psutil.Process(pid)
                        identity = (pid, child.create_time())
                        if identity not in children:
                            children[identity] = GeomPreprocessor._watch_preprocess_child(child, deadline)
                    except psutil.NoSuchProcess:
                        continue
                active = []
                for identity, record in tuple(children.items()):
                    if identity in exit_codes:
                        continue
                    if not record["finished"]:
                        child = record["process"]
                        try:
                            if (child.is_running() and child.create_time() == identity[1]
                                    and GeomPreprocessor._is_wine_display_child(child)):
                                # A transient role-query failure on the last launcher
                                # poll must not retain a now-confirmed display helper.
                                del children[identity]
                                continue
                        except psutil.NoSuchProcess:
                            pass  # The retained wait still establishes its exit status.
                        active.append(record["process"])
                        continue
                    code = record["exit_code"]
                    exit_codes[identity] = code
                    timed_out = timed_out or record.get("timed_out", False)
                    if record["error"]:
                        errors.append(record["error"])
                    elif code != 0:
                        errors.append(f"preprocessing child {identity[0]} exit status {code!r}")
                if not active:
                    break
                if errors:
                    # A failed child makes the run a failure. Stop waiting on
                    # the remaining owned children; they are terminated below.
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.5)
        except (psutil.Error, RuntimeError, OSError) as exc:
            errors.append(str(exc))
        if timed_out or errors:
            errors.extend(GeomPreprocessor._terminate_tracked_children(tuple(children.values())))
        return {
            "saw_child": bool(children), "timed_out": timed_out,
            "tmp_hdf_path": tmp_hdf_path, "errors": errors,
        }

    @staticmethod
    def _watch_preprocess_child(child: Any, deadline: float) -> dict:
        """Begin an owned-process wait while the native exit handle is available.

        On Windows the exit-status handle is opened synchronously, before the
        waiter thread starts. ``psutil.Process.wait()`` opens a handle by PID
        only when it runs, and returns ``None`` when the process has already
        exited and no other handle keeps its kernel object. Short-lived HEC-RAS
        helpers (``PipeServer.exe``, ``conhost.exe``, ``RasPlotDriver.exe``) can
        exit in that gap, which used to report ``exit status None`` for a
        successful run. A child that exits before the handle is opened is still
        reported as unverified rather than assumed successful.
        """
        import threading

        import psutil

        record = {
            "identity": (child.pid, child.create_time()), "process": child,
            "finished": False, "exit_code": None, "error": None, "timed_out": False,
        }
        if GeomPreprocessor._NATIVE_EXIT_HANDLES:
            try:
                handle = _NativeExitHandle.open(child.pid, record["identity"][1])
            except (psutil.Error, OSError) as exc:
                record["error"] = (
                    f"preprocessing child {child.pid} exit status unobservable: {exc}"
                )
                record["finished"] = True
                return record

            def wait_native():
                try:
                    # An infinite deadline (no time limit) waits with INFINITE.
                    code, timed_out = handle.wait(wait_timeout(deadline, time.monotonic()))
                    if timed_out:
                        record["timed_out"] = True
                        record["error"] = (
                            f"preprocessing child timed out: pid={child.pid}"
                        )
                    else:
                        record["exit_code"] = code
                except Exception as exc:
                    # Any failure is an observed error, never a silent
                    # ``exit_code=None``.
                    record["error"] = (
                        f"preprocessing child wait failed: {type(exc).__name__}: {exc}"
                    )
                finally:
                    handle.close()
                    record["finished"] = True

            try:
                threading.Thread(target=wait_native, daemon=True).start()
            except BaseException:
                handle.close()
                raise
            return record

        def wait():
            try:
                # An infinite deadline (no time limit) waits for the exit itself.
                record["exit_code"] = child.wait(timeout=wait_timeout(deadline, time.monotonic()))
            except psutil.TimeoutExpired as exc:
                record["timed_out"] = True
                record["error"] = "preprocessing child timed out: " + str(exc)
            except (psutil.Error, OSError) as exc:
                record["error"] = "preprocessing child wait failed: " + str(exc)
            finally:
                record["finished"] = True
        threading.Thread(target=wait, daemon=True).start()
        return record

    @staticmethod
    def _ras_processes_using_path(path: Path) -> List[int]:
        """Find exact-path native preprocessing processes; unknown inspection fails."""
        import ntpath

        import psutil

        def normalize(value):
            return ntpath.normcase(ntpath.normpath(str(value).strip('"')))

        target = normalize(path)
        pids = []
        for process in psutil.process_iter():
            try:
                name = process.name().casefold()
                if name not in ("rasprocess.exe", "rasgeompreprocess.exe"):
                    continue
                tokens = process.cmdline()
                if any(normalize(token) == target for token in tokens):
                    pids.append(process.pid)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except psutil.AccessDenied as exc:
                raise RuntimeError("GEOMETRY_PROCESS_INSPECTION_FAILED: " + str(exc)) from exc
        return pids

    @staticmethod
    def _terminate_tracked_children(records: tuple) -> list[str]:
        """Cancel retained identities after failure within one cleanup wait budget."""
        import psutil

        errors = []
        deadline = time.monotonic() + 10
        killed = []
        for record in records:
            child = record["process"]
            try:
                if child.is_running() and child.create_time() == record["identity"][1]:
                    child.kill()
                    killed.append(child)
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, OSError) as exc:
                errors.append(f"owned child cleanup failed: {exc}")
        for child in killed:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, OSError) as exc:
                errors.append(f"owned child reap failed: {exc}")
        return errors

    @staticmethod
    def _terminate_process_tree(
        process: subprocess.Popen, parent_identity: Optional[tuple] = None,
    ) -> list[str]:
        """Cancel owned work after failure, retaining inspection and cleanup errors."""
        import psutil
        errors = []
        deadline = time.monotonic() + 10
        children = []
        if parent_identity is None:
            errors.append("owned tree cleanup unverified: launcher identity unavailable")
        try:
            if parent_identity is not None:
                parent = psutil.Process(process.pid)
                if parent.is_running() and parent.create_time() == parent_identity[1]:
                    children = parent.children(recursive=True)
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError) as exc:
            errors.append(f"owned tree inspection failed: {exc}")
        for child in children:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, OSError) as exc:
                errors.append(f"owned child cleanup failed: {exc}")
        try:
            try:
                active = process.poll() is None
            except OSError as exc:
                errors.append(f"owned launcher inspection failed: {exc}")
                active = True  # Popen's retained native handle still owns the launcher.
            if active:
                process.kill()
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"owned launcher cleanup failed: {exc}")
        for child in children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, OSError) as exc:
                errors.append(f"owned child reap failed: {exc}")
        return errors

    @staticmethod
    def _read_compute_messages(
        message_paths: List[Path],
        hdf_message_path: Optional[Path] = None,
        modified_after: Optional[float] = None,
    ) -> tuple[List[Path], str]:
        """Read available compute-message files."""
        existing_paths = []
        chunks = []
        for path in message_paths:
            if not path.exists() or path.stat().st_size == 0:
                continue
            if not GeomPreprocessor._path_is_fresh(path, modified_after):
                continue
            existing_paths.append(path)
            try:
                chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError as exc:
                logger.warning(f"Could not read compute messages from {path}: {exc}")

        if (
            hdf_message_path
            and hdf_message_path.exists()
            and hdf_message_path.stat().st_size > 0
            and GeomPreprocessor._path_is_fresh(hdf_message_path, modified_after)
        ):
            try:
                from ..hdf.HdfResultsPlan import HdfResultsPlan

                hdf_messages = HdfResultsPlan.get_compute_messages_hdf_only(
                    hdf_message_path
                )
                if hdf_messages:
                    existing_paths.append(hdf_message_path)
                    chunks.append(hdf_messages)
            except Exception as exc:
                reraise_required(exc)
                logger.debug(
                    f"Could not read HDF compute messages from {hdf_message_path}: {exc}"
                )
        return existing_paths, GeomPreprocessor._join_message_sources(*chunks)

    @staticmethod
    def _join_message_sources(*sources: str) -> str:
        """Join independently read message sources with a blank line.

        A blank line ends a HEC-RAS ``WARNING:`` record. The indented first
        line of one source therefore cannot become a detail line of a warning
        that ends the previous source and escape the blocking-message check.
        """
        return "\n\n".join(source for source in sources if source)

    @staticmethod
    def _preprocessor_artifacts(
        project_folder: Path,
        project_name: str,
        plan_num: str,
        geometry_number: str,
        tmp_hdf_path: Optional[Path] = None,
        modified_after: Optional[float] = None,
    ) -> List[Path]:
        """Collect non-empty artifacts that prove geometry preprocessing ran."""
        candidates = [
            project_folder / f"{project_name}.c{geometry_number}",
            project_folder / f"{project_name}.g{geometry_number}.hdf",
            project_folder / f"{project_name}.x{geometry_number}",
            project_folder / f"{project_name}.b{plan_num}",
        ]
        if tmp_hdf_path is not None:
            candidates.append(tmp_hdf_path)
        return [
            path
            for path in candidates
            if path.exists()
            and path.is_file()
            and path.stat().st_size > 0
            and GeomPreprocessor._path_is_fresh(path, modified_after)
        ]

    @staticmethod
    def _path_is_fresh(path: Path, modified_after: Optional[float]) -> bool:
        """Return True when a path is absent from staleness checks or recently written."""
        if modified_after is None:
            return True
        try:
            return path.exists() and path.stat().st_mtime >= modified_after - 1
        except OSError:
            return False

    @staticmethod
    def _find_blocking_message_lines(messages: str) -> List[str]:
        """Find message lines that indicate broken project assembly.

        Lines in a record HEC-RAS labels ``WARNING:`` are warnings, not
        blocking failures.
        """
        blocking_lines = []
        for stripped, warning_block in iter_native_lines(messages):
            if not stripped or warning_block is not None:
                continue
            if any(pattern.search(stripped) for pattern in GEOMETRY_PREPROCESSOR_BLOCKING_PATTERNS):
                # Avoid common non-blocking metric text.
                if re.search(r"volume\s+accounting\s+error", stripped, re.IGNORECASE):
                    continue
                blocking_lines.append(stripped[:300])
        return blocking_lines

    # Solver-owned datasets removed by the legacy selective-invalidation
    # recovery. This list is intentionally closed: an unfamiliar schema must
    # be handled by native HEC-RAS recomputation, not broader deletion.
    _LEGACY_GEOMPRE_HDF_ABSOLUTE_PATHS = (
        "Geometry/GeomPreprocess",
        "Geometry/Cross Sections/Property Tables",
        "Geometry/Cross Sections/Flow Distribution",
        "Geometry/Boundary Condition Lines/External Faces",
        "Geometry/Storage Areas/Polygon Area",
        "Geometry/Land Cover (Manning's n)/External Faces",
        "Geometry/Land Cover (Manning's n)/Internal Cells",
        "Geometry/Land Cover (Manning's n)/Internal Faces",
    )
    _LEGACY_GEOMPRE_HDF_AREA_DATASETS = (
        "Cells Center Manning's n",
        "Cells Minimum Elevation",
        "Cells Surface Area",
        "Cells Volume Elevation Info",
        "Cells Volume Elevation Values",
        "Faces Area Elevation Info",
        "Faces Area Elevation Values",
        "Faces Low Elevation Centroid",
        "Faces Minimum Elevation",
    )
    _LEGACY_GEOMPRE_HDF_AREA_DATASET_PAIRS = (
        ("Cells Volume Elevation Info", "Cells Volume Elevation Values"),
        ("Faces Area Elevation Info", "Faces Area Elevation Values"),
    )
    _LEGACY_GEOMETRY_HDF_PATTERN = re.compile(
        r"\.g\d+\.hdf$",
        re.IGNORECASE,
    )
    _LEGACY_HECRAS_VERSION_PATTERN = re.compile(
        r"^HEC-RAS\s+(?P<major>\d+)\.(?P<minor>\d+)(?:\.\d+)?\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _decode_hdf_attribute(value: Any) -> str:
        """Decode a scalar HDF attribute for strict role/version checks."""
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").strip("\x00")
        if hasattr(value, "decode"):
            return value.decode("utf-8", errors="replace").strip("\x00")
        return str(value).strip("\x00")

    @staticmethod
    def _legacy_recovery_backup_path(
        geom_hdf_path: Path,
        backup_path: Optional[Union[str, Path]],
    ) -> Path:
        """Resolve a non-overwriting backup path for legacy recovery."""
        if backup_path is None:
            backup_path = geom_hdf_path.with_name(
                f"{geom_hdf_path.stem}.legacy-recovery.bak.hdf"
            )
        resolved = Path(backup_path)
        if resolved.resolve(strict=False) == geom_hdf_path.resolve(strict=False):
            raise ValueError("backup_path must differ from geom_hdf_path.")
        if not resolved.parent.exists():
            raise FileNotFoundError(
                f"Backup directory does not exist: {resolved.parent}"
            )
        if resolved.exists():
            raise FileExistsError(
                f"Legacy recovery backup already exists: {resolved}. "
                "Provide a new backup_path rather than overwriting it."
            )
        return resolved

    @staticmethod
    def _validate_legacy_geometry_hdf_recovery(
        hdf: Any,
        geom_hdf_path: Path,
        expected_file_version: str,
    ) -> List[str]:
        """Validate the known HEC-RAS 5/6 geometry-HDF recovery schema."""
        import h5py

        if not GeomPreprocessor._LEGACY_GEOMETRY_HDF_PATTERN.search(
            geom_hdf_path.name
        ):
            raise ValueError(
                "Legacy recovery accepts only geometry HDF filenames matching "
                "'*.g##.hdf'."
            )

        file_type = GeomPreprocessor._decode_hdf_attribute(
            read_attr(hdf, "File Type", None)
        )
        file_version = GeomPreprocessor._decode_hdf_attribute(
            read_attr(hdf, "File Version", None)
        )
        if file_type != "HEC-RAS Geometry":
            raise ValueError(
                "Legacy recovery requires root File Type='HEC-RAS Geometry'; "
                f"observed {file_type!r}."
            )
        if file_version != expected_file_version:
            raise ValueError(
                "Legacy recovery file-version guard failed: expected "
                f"{expected_file_version!r}, observed {file_version!r}."
            )
        version_match = GeomPreprocessor._LEGACY_HECRAS_VERSION_PATTERN.match(
            file_version
        )
        if version_match is None or int(version_match.group("major")) not in {5, 6}:
            raise ValueError(
                "Selective geometry-HDF invalidation is restricted to legacy "
                "HEC-RAS 5.x/6.x artifacts. Use native recomputation for "
                f"{file_version!r}."
            )
        if "Geometry" not in hdf or not isinstance(hdf["Geometry"], h5py.Group):
            raise ValueError("Geometry HDF is missing the /Geometry group.")

        targets: List[str] = []
        for path in GeomPreprocessor._LEGACY_GEOMPRE_HDF_ABSOLUTE_PATHS:
            if path in hdf:
                targets.append(path)

        areas_path = "Geometry/2D Flow Areas"
        if areas_path in hdf:
            areas = hdf[areas_path]
            if not isinstance(areas, h5py.Group):
                raise ValueError(f"{areas_path!r} is not an HDF group.")
            for area_name, area in areas.items():
                if not isinstance(area, h5py.Group):
                    continue
                for left, right in (
                    GeomPreprocessor._LEGACY_GEOMPRE_HDF_AREA_DATASET_PAIRS
                ):
                    if (left in area) != (right in area):
                        raise ValueError(
                            f"Mesh {area_name!r} has an incomplete legacy "
                            f"property-table pair: {left!r}/{right!r}."
                        )
                for dataset_name in (
                    GeomPreprocessor._LEGACY_GEOMPRE_HDF_AREA_DATASETS
                ):
                    if dataset_name not in area:
                        continue
                    if not isinstance(area[dataset_name], h5py.Dataset):
                        raise ValueError(
                            f"Expected dataset at {areas_path}/{area_name}/"
                            f"{dataset_name}."
                        )
                    targets.append(
                        f"{areas_path}/{area_name}/{dataset_name}"
                    )
        return targets

    @staticmethod
    @log_call
    def invalidate_legacy_geometry_hdf_preprocessor_cache(
        geom_hdf_path: Union[str, Path],
        *,
        expected_file_version: str,
        acknowledge_legacy_recovery: bool = False,
        backup_path: Optional[Union[str, Path]] = None,
    ) -> List[str]:
        """Selectively invalidate a known HEC-RAS 5/6 geometry-HDF cache.

        This is an opt-in recovery utility for legacy projects where native
        property-table recomputation is unavailable or has already failed. It
        is not the normal preprocessing path. Prefer
        ``RasMap.recompute_property_tables()`` or a completed native plan
        recompute.

        The method accepts only ``*.g##.hdf`` files whose root attributes are
        exactly ``File Type='HEC-RAS Geometry'`` and the caller-supplied
        ``expected_file_version``. HEC-RAS 7.x and unfamiliar schemas fail
        closed. A non-overwriting full-file backup is created before any
        dataset is removed.

        ``force_geompre`` does not call this recovery utility. It preserves the
        geometry HDF, bypasses the smart results skip, clears ``.c##`` files,
        and requests native complete-geometry processing instead.

        Args:
            geom_hdf_path: Existing HEC-RAS geometry HDF.
            expected_file_version: Exact root ``File Version`` attribute,
                including the release month/year text.
            acknowledge_legacy_recovery: Must be explicitly ``True``.
            backup_path: Optional backup destination. By default, writes
                ``<stem>.legacy-recovery.bak.hdf`` beside the source and
                refuses to overwrite an existing backup.

        Returns:
            HDF paths removed from the source file. An already-invalidated,
            otherwise valid file returns an empty list without creating a
            backup.
        """
        if not acknowledge_legacy_recovery:
            raise RuntimeError(
                "Legacy geometry-HDF invalidation requires "
                "acknowledge_legacy_recovery=True. Prefer native "
                "RasMap.recompute_property_tables() or plan recomputation."
            )
        if not expected_file_version:
            raise ValueError("expected_file_version must be provided exactly.")

        import h5py

        geom_hdf_path = Path(geom_hdf_path)
        if not geom_hdf_path.exists():
            raise FileNotFoundError(geom_hdf_path)
        if not geom_hdf_path.is_file():
            raise ValueError(f"Geometry HDF path is not a file: {geom_hdf_path}")

        with h5py.File(geom_hdf_path, "r") as hdf:
            targets = GeomPreprocessor._validate_legacy_geometry_hdf_recovery(
                hdf,
                geom_hdf_path,
                expected_file_version,
            )
        if not targets:
            logger.info(
                "No recognized legacy preprocessor datasets remain in %s",
                geom_hdf_path.name,
            )
            return []

        resolved_backup = GeomPreprocessor._legacy_recovery_backup_path(
            geom_hdf_path,
            backup_path,
        )
        shutil.copy2(geom_hdf_path, resolved_backup)

        try:
            with h5py.File(geom_hdf_path, "r+") as hdf:
                for path in targets:
                    if path in hdf:
                        del hdf[path]
            with h5py.File(geom_hdf_path, "r") as hdf:
                remaining = [path for path in targets if path in hdf]
                GeomPreprocessor._validate_legacy_geometry_hdf_recovery(
                    hdf,
                    geom_hdf_path,
                    expected_file_version,
                )
            if remaining:
                raise RuntimeError(
                    "Legacy invalidation readback found undeleted paths: "
                    + ", ".join(remaining)
                )
        except Exception as exc:
            raise RuntimeError(
                "Legacy geometry-HDF invalidation failed. The original backup "
                f"is available at {resolved_backup}: {exc}"
            ) from exc

        logger.warning(
            "Legacy recovery removed %d solver-owned path(s) from %s; "
            "backup=%s",
            len(targets),
            geom_hdf_path.name,
            resolved_backup,
        )
        return targets

    @staticmethod
    @log_call
    def clear_geompre_hdf(
        geom_hdf_path: Union[str, Path],
        *,
        expected_file_version: Optional[str] = None,
        acknowledge_legacy_recovery: bool = False,
        backup_path: Optional[Union[str, Path]] = None,
    ) -> List[str]:
        """Deprecated compatibility wrapper for guarded legacy recovery.

        Prefer native ``RasMap.recompute_property_tables()`` or plan
        recomputation. To intentionally retain the historical selective
        invalidation behavior, callers must provide the exact file version and
        set ``acknowledge_legacy_recovery=True``.
        """
        warnings.warn(
            "GeomPreprocessor.clear_geompre_hdf() is deprecated. Prefer "
            "RasMap.recompute_property_tables() or a native plan recompute; "
            "for legacy recovery use "
            "invalidate_legacy_geometry_hdf_preprocessor_cache(). The "
            "compatibility name is retained through v1.1.x and will be "
            "removed no earlier than v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        if not acknowledge_legacy_recovery:
            raise RuntimeError(
                "clear_geompre_hdf() no longer mutates silently. Pass "
                "acknowledge_legacy_recovery=True and expected_file_version, "
                "or use native HEC-RAS recomputation."
            )
        if not expected_file_version:
            raise ValueError("expected_file_version must be provided exactly.")
        return GeomPreprocessor.invalidate_legacy_geometry_hdf_preprocessor_cache(
            geom_hdf_path,
            expected_file_version=expected_file_version,
            acknowledge_legacy_recovery=True,
            backup_path=backup_path,
        )

    @staticmethod
    @log_call
    def clear_geompre_files(
        plan_files: Union[str, Path, List[Union[str, Path]]] = None,
        ras_object=None
    ) -> None:
        """
        Clear HEC-RAS geometry preprocessor files for specified plan files.

        Geometry preprocessor files (.c* extension) contain computed hydraulic properties derived
        from the geometry. These should be cleared when the geometry changes to ensure that
        HEC-RAS recomputes all hydraulic tables with updated geometry information.

        This deletes the `.c##` geometry-preprocessor file only. It deliberately
        does not mutate the `.g##.hdf`; use a native HEC-RAS geometry or plan
        computation to refresh solver-owned HDF datasets.

        Limitations/Future Work:
        - It does not clear the IB (internal boundary) tables.

        Parameters:
            plan_files (Union[str, Path, List[Union[str, Path]]], optional):
                Full path(s) to the HEC-RAS plan file(s) (.p*).
                If None, clears all plan files in the project directory.
            ras_object (RasPrj, optional): An optional RAS object instance.

        Returns:
            None: The function deletes files and updates the ras object's geometry dataframe

        Example:
            >>> # Clone a plan and geometry
            >>> new_plan_number = RasPlan.clone_plan("01")
            >>> new_geom_number = RasPlan.clone_geom("01")
            >>>
            >>> # Set the new geometry for the cloned plan
            >>> RasPlan.set_geom(new_plan_number, new_geom_number)
            >>> plan_path = RasPlan.get_plan_path(new_plan_number)
            >>>
            >>> # Clear geometry preprocessor files to ensure clean results
            >>> GeomPreprocessor.clear_geompre_files(plan_path)
            >>> print(f"Cleared geometry preprocessor files for plan {new_plan_number}")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        def _resolve_geompre_candidates(plan_path: Path, ras_obj) -> List[Path]:
            """Resolve only the .c## belonging to the exact on-disk plan geometry."""
            plan_number = GeomPreprocessor._extract_plan_number(plan_path)
            geometry_number = GeomPreprocessor._resolve_geometry_number(
                plan_path, plan_number, ras_obj
            )
            return [plan_path.with_suffix(f".c{geometry_number}")]

        def clear_single_file(plan_file: Union[str, Path], ras_obj) -> None:
            plan_path = Path(plan_file)
            cleared_any = False
            for geom_preprocessor_file in _resolve_geompre_candidates(plan_path, ras_obj):
                if not geom_preprocessor_file.exists():
                    continue
                try:
                    geom_preprocessor_file.unlink()
                    logger.debug(f"Deleted geometry preprocessor file: {geom_preprocessor_file}")
                    cleared_any = True
                    break
                except PermissionError:
                    logger.error(f"Permission denied: Unable to delete geometry preprocessor file: {geom_preprocessor_file}")
                    raise PermissionError(f"Unable to delete geometry preprocessor file: {geom_preprocessor_file}. Permission denied.")
                except OSError as e:
                    logger.error(f"Error deleting geometry preprocessor file: {geom_preprocessor_file}. {str(e)}")
                    raise OSError(f"Error deleting geometry preprocessor file: {geom_preprocessor_file}. {str(e)}")

            if not cleared_any:
                logger.debug("No geometry preprocessor artifacts found for plan: %s", plan_path.name)

        if plan_files is None:
            logger.info("Clearing all geometry preprocessor files in the project directory.")
            plan_files_to_clear = [
                path for path in ras_obj.project_folder.glob(r'*.p*')
                if re.fullmatch(r"\.p\d{1,2}", path.suffix, re.IGNORECASE)
            ]
        elif isinstance(plan_files, (str, Path)):
            plan_files_to_clear = [plan_files]
            logger.debug(
                "Clearing geometry preprocessor file for single plan: %s",
                Path(plan_files).name,
            )
            logger.debug(f"Clearing geometry preprocessor file for single plan path: {plan_files}")
        elif isinstance(plan_files, list):
            plan_files_to_clear = plan_files
            plan_file_names = [Path(plan_file).name for plan_file in plan_files]
            logger.debug(
                "Clearing geometry preprocessor files for multiple plans: %s",
                plan_file_names,
            )
            logger.debug(f"Clearing geometry preprocessor files for multiple plan paths: {plan_files}")
        else:
            logger.error("Invalid input type for plan_files.")
            raise ValueError("Invalid input. Please provide a string, Path, list of paths, or None.")

        for plan_file in plan_files_to_clear:
            clear_single_file(plan_file, ras_obj)

        try:
            ras_obj.geom_df = ras_obj.get_geom_entries()
            logger.debug("Geometry dataframe updated successfully.")
        except Exception as e:
            logger.error(f"Failed to update geometry dataframe: {str(e)}")
            raise

    # ------------------------------------------------------------------
    # Experimental: Rust 2D geometry preprocessor
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def compute_rust_experimental(
        geom: Union[str, Path],
        *,
        engine_exe: Union[str, Path, None] = None,
        out_path: Union[str, Path, None] = None,
        in_place: bool = False,
        threads: Optional[int] = None,
        native_compatible: Optional[bool] = None,
        sort: str = "introsort",
        units: Optional[str] = None,
        restore_mtime: bool = True,
        restamp_currency: bool = True,
        timeout: Optional[float] = None,
        keep_bundle: bool = False,
        require_supported_version: bool = False,
        allow_file_version_mismatch: Optional[bool] = None,
        correct_rotated_ellipse_crossings: bool = False,
        correct_composite_mask: bool = False,
        correct_face_mann_overrides: bool = False,
        hecras_network_share_mfn_drop: bool = False,
        hecras_workers: Optional[int] = None,
        hecras_processors: Optional[int] = None,
        correct_green_ampt_optional: bool = False,
        correct_node_terrain_mods: bool = False,
    ) -> "RustPreprocessResult":
        """Compute qualified geometry tables with the experimental Rust preprocessor.

        Writes 2D property tables for HEC-RAS 7.0.1 and 7.0.2 geometry HDFs.
        In 7.0.2 the engine also supports 1D-only geometry (river reaches,
        cross sections, junctions, storage areas, lateral structures and
        SA/SA connections, with the compiled solver connectivity and the
        storage-area ``Polygon Area``), and pipe networks, conduits, nodes and
        their pump stations (``Inlet Cells`` / ``Outlet Cells``). The engine's
        scope is in ``result.qualified_components``. Run
        :meth:`validate_rust_equivalence` on the model before production use.
        Every call emits :class:`ExperimentalWarning`.

        The engine reads the input without modifying it and resolves layers
        relative to it. The 2D writer validates and updates existing datasets.
        The engine's 1D and pipe writers validate and write their native HDF
        layouts on a copy. Set ``RAS_COMMANDER_PREPROCESS_SCRIPTS`` to the
        matching engine scripts directory if it is outside the build tree.

        With ``restamp_currency=True``, the 2D writer updates existing
        ``Property Tables Last Computed`` stamps and retains the source's
        ``Property Tables LC Hash``. The pipe writer stamps rebuilt networks.

        The engine refuses inline structures, bridges, culverts, multiple
        openings, SA/2D connections, SA/SA connections with a rating family,
        pump stations outside a 7.0.2 pipe geometry, mixed 1D/2D geometry, and
        older 1D and pipe layouts. :class:`RustPreprocessRefusedError` exposes
        its reason and refused components (``exc.report`` holds the engine's
        ``components``). Use :meth:`run_geometry_preprocessor` for native
        fallback.

        User Manning's n regions (``Geometry/Land Cover (Manning's n)``) are
        computed by the engine but not written: the stored tables are kept and
        ``result.land_cover_regions`` compares the engine's tables with them.

        HEC-RAS version: the engine reproduces HEC-RAS 7.0.1 and 7.0.2
        preprocessing. Geometry labeled ``"HEC-RAS 7.0.1 June 2026"`` or
        ``"HEC-RAS 7.0.2 October 2026"`` (root ``File Version``) runs without
        a warning. Any other label, or none, runs with a WARNING (logged and
        emitted as :class:`ExperimentalWarning`) that names the file and its
        label and says the results may differ from that version's native
        preprocessing; it is recorded in ``result.file_version`` and
        ``result.version_warning``. ``require_supported_version=True`` refuses
        such a file before the engine runs instead. The label records the
        HEC-RAS version that created the geometry HDF, not the preprocessor
        that last ran. :meth:`validate_rust_equivalence` against a version's
        native preprocessing is the way to establish equivalence.

        Where HEC-RAS 7.0.2 fixed a 7.0.1 defect, the engine always follows
        7.0.2. Today that is defect V-1 (line terrain modifications grouped
        by ``System Name``): when the fix changes this geometry's result the
        engine reports a notice (id ``hecras-7.0.1-groundline-system-name``)
        that names the affected layers. Notices are in ``result.notices``
        and are logged once at WARNING; the results then match 7.0.2 and can
        differ from 7.0.1 output on those layers.

        Native defects HEC-RAS has not fixed (in 7.0.1 or 7.0.2) are copied
        by default, so the output matches native. Each has its own opt-in
        correction:

        - ``correct_rotated_ellipse_crossings=True``: defect W-1 (rotated
          non-circular ellipse modifications: native takes the face
          crossing in the ellipse's rotated frame). Recorded as
          ``hecras-rotated-ellipse-face-crossings`` with the ``layers`` it
          changed.
        - ``correct_composite_mask=True``: defect D-4 (Composite LC: native
          never clears its per-worker cell mask, so composite Manning's n
          and land-cover parameters depend on cell order and on the RAS
          Mapper worker count). Recorded as ``hecras-composite-mask-stale``
          with the 2D ``areas`` it changed.
        - ``hecras_network_share_mfn_drop=True`` approximates the D-5
          override loss observed on network shares when the calibration row
          count differs from the class count. The engine applies the
          overrides by default, following local-disk native preprocessing.
        - ``correct_green_ampt_optional=True``: defect D-2 (Green-Ampt
          ``Residual Soil Water Content`` and ``Pore Size Distribution
          Index`` treated as mandatory; native fails and writes no tables).
          Missing values are written as -9999. Recorded as
          ``hecras-green-ampt-optional-mandatory``.
        - ``correct_node_terrain_mods=True``: pipe defect P1-7 (native
          classifies pipe-node surface connections on the terrain without its
          modifications). Recorded as ``hecras-pipe-node-terrain-mods`` with
          the ``networks`` it changed.

        Without the D-4 correction, the engine reproduces native for
        ``hecras_workers`` RAS Mapper worker threads (default 1, the count
        RAS Commander's native recompute uses) on a host with
        ``hecras_processors`` logical processors (default: this host's) and
        gives the notice
        ``hecras-composite-mask-worker-dependent`` (with ``areas`` and
        ``hecras_workers``) on each Composite LC area. Corrected tables
        depart from native HEC-RAS on purpose: the corrections that changed
        the result are in ``result.corrections``, logged at WARNING, and
        the written HDF gets the root attribute ``ras-commander
        Corrections`` (the ``;``-separated correction ids). A write without
        a correction removes a stale mark.

        Args:
            geom: Geometry HDF (``.g##.hdf``) or plain-text ``.g##`` path.
                It must be a complete geometry HDF with 2D areas, normally
                written by HEC-RAS 7.0.1 or 7.0.2 (see
                ``require_supported_version``).
            engine_exe: ``ras-preprocess`` executable. Default: the
                ``RAS_COMMANDER_PREPROCESS_ENGINE`` environment variable (legacy
                ``RAS_COMMANDER_PREPROCESS_EXE``), then
                ``PATH``. The engine is not distributed with RAS Commander.
            out_path: New geometry HDF to write. Required unless ``in_place``.
            in_place: Write the products into ``geom`` itself (a backup is
                kept beside it as ``<name>.<random>.pre-rust.bak``, named in
                ``result.writeback["backup"]``).
            threads: Engine worker threads (default: all logical CPUs; the
                output does not depend on the thread count).
            native_compatible: Deprecated (emits :class:`DeprecationWarning`
                when given). Native HEC-RAS is now the default and each
                correction is its own argument. ``False`` means
                ``correct_composite_mask=True``,
                ``correct_face_mann_overrides=True`` and ``units="root"``
                (unless ``units`` is given), exactly the engine's former
                corrected mode; ``True`` adds nothing.
            sort: Stage 1 sort tie order, ``introsort`` (fresh RASMapper and
                plan-compute producers) or ``legacy``. A HEC-RAS 6.6 geometry
                HDF requires ``legacy``: 6.6 does not store the face profiles
                or ``FacePoints Elevation``, so the write-back skips them
                (listed in ``result.writeback["hecras_66_writeback"]``) and
                writes the other 2D tables, which matched native 6.6 only with
                ``legacy``. Any other sort on 6.6 geometry is refused before
                the file is written.
            units: Stage 3 conveyance constant: ``None`` (the engine
                default, ``us``, which native HEC-RAS applies), ``us``,
                ``si`` or ``root``.
            restore_mtime: Restore the geometry HDF's modification time after
                writing.
            restamp_currency: Restamp ``Property Tables Last Computed`` on
                each written area (default ``True``). The choice, the stamp
                and each area's before/after value are recorded in
                ``result.currency`` and ``result.options``.
            timeout: Optional engine time limit in seconds. ``None``
                (default) sets no time limit.
            keep_bundle: Keep the engine's raw output bundle.
            require_supported_version: ``False`` (default) runs a geometry
                HDF with an unsupported or missing ``File Version`` with a
                WARNING. ``True`` refuses it with :class:`RustPreprocessError`
                before the engine runs (and passes the engine's
                ``--require-supported-version``).
            allow_file_version_mismatch: Deprecated spelling, kept for
                compatibility (emits :class:`DeprecationWarning`). ``False``
                means ``require_supported_version=True``; ``True`` means the
                default.
            correct_rotated_ellipse_crossings: Pass the engine's
                ``--correct-rotated-ellipse-crossings`` (defect W-1). Default
                ``False`` (native-equivalent). The harness qualifies only the
                uncorrected output.
            correct_composite_mask: Pass the engine's
                ``--correct-composite-mask`` (defect D-4). Default ``False``.
            correct_face_mann_overrides: Legacy keyword. Current builds
                apply the overrides by default.
            hecras_network_share_mfn_drop: Pass the D-5 network-share
                approximation. Defaults to local-disk behavior.
            hecras_workers: The RAS Mapper worker-thread limit whose D-4
                (Composite LC) result to reproduce, passed as
                ``--hecras-workers``. ``None`` (default) uses the engine's
                default, 1. Current engines reproduce any count from 1 to
                1024 (the .NET ``Parallel.For`` schedule, engine workstream
                R2). It has no other effect on the output.
            hecras_processors: The logical processor count of the host whose
                D-4 result to reproduce, passed as ``--hecras-processors``.
                ``None`` (default) uses this host's count
                (``os.cpu_count()``), which is what native HEC-RAS sees when
                RAS Commander runs it here. Ignored with
                ``correct_composite_mask=True``.
            correct_green_ampt_optional: Pass the engine's
                ``--correct-green-ampt-optional`` (defect D-2). Default
                ``False`` (native: the run fails as HEC-RAS does).
            correct_node_terrain_mods: Pass the engine's
                ``--correct-node-terrain-mods`` (pipe defect P1-7). Default
                ``False`` (native).

        Returns:
            RustPreprocessResult: Output path and provenance: engine path,
                version and SHA-256, options, command, engine report, write-back
                receipt (per-dataset validation and before/after hashes),
                currency-attribute provenance, the source SHA-256, the
                source ``file_version`` with any ``version_warning``, the
                engine's ``notices`` and its ``corrections`` (empty for
                native-equivalent output).

        Raises:
            RustPreprocessNotFoundError: The engine executable was not found.
            RustPreprocessRefusedError: The engine refused the input: a
                geometry with 1D, storage-area or pipe-network components
                (``exc.components`` lists each component's ``id`` and
                ``count``; ``exc.reason`` is
                ``"unqualified-geometry-components"``), a geometry without 2D
                flow areas (``exc.reason == "no-2d-flow-areas"``), or an
                unsupported terrain-modification form. The message names what
                was refused. There is no automatic fallback: run native
                preprocessing (:meth:`run_geometry_preprocessor`) instead.
            RustPreprocessError: Unsupported geometry ``File Version`` with
                ``require_supported_version=True``, engine failure, or output
                that failed validation.

        Example:
            >>> from ras_commander import GeomPreprocessor
            >>> result = GeomPreprocessor.compute_rust_experimental(
            ...     "copy/BaldEagleDamBrk.g09.hdf",
            ...     out_path="copy/rust/BaldEagleDamBrk.g09.hdf",
            ...     engine_exe=r"D:/tools/ras-preprocess.exe",
            ... )
            >>> result.engine.sha256
        """
        from ._rust_preprocess import compute_rust_experimental

        return compute_rust_experimental(
            geom, engine_exe=engine_exe, out_path=out_path, in_place=in_place,
            threads=threads, native_compatible=native_compatible, sort=sort,
            units=units, restore_mtime=restore_mtime,
            restamp_currency=restamp_currency, timeout=timeout,
            keep_bundle=keep_bundle,
            require_supported_version=require_supported_version,
            allow_file_version_mismatch=allow_file_version_mismatch,
            correct_rotated_ellipse_crossings=correct_rotated_ellipse_crossings,
            correct_composite_mask=correct_composite_mask,
            correct_face_mann_overrides=correct_face_mann_overrides,
            hecras_network_share_mfn_drop=hecras_network_share_mfn_drop,
            hecras_workers=hecras_workers,
            hecras_processors=hecras_processors,
            correct_green_ampt_optional=correct_green_ampt_optional,
            correct_node_terrain_mods=correct_node_terrain_mods,
        )

    @staticmethod
    @log_call
    def validate_rust_equivalence(
        project: Union[str, Path],
        geom: Union[str, int, Path],
        *,
        work_dir: Union[str, Path],
        engine_exe: Union[str, Path, None] = None,
        hecras_version: Optional[str] = None,
        plan_number: Optional[str] = None,
        tolerance: Union[None, float, dict] = None,
        native_repeats: int = 1,
        include_corrected: bool = False,
        engine_compare: bool = True,
        threads: Optional[int] = None,
        sort: str = "introsort",
        units: Optional[str] = None,
        isolate_inputs: bool = True,
        max_ids: int = 20,
        keep_work: bool = True,
        timeout: Optional[float] = None,
        require_supported_version: bool = False,
        allow_file_version_mismatch: Optional[bool] = None,
        correct_rotated_ellipse_crossings: bool = False,
        correct_composite_mask: bool = False,
        correct_face_mann_overrides: bool = False,
        hecras_network_share_mfn_drop: bool = False,
        allow_unqualified_components: Sequence[str] = (),
        hecras_workers: Optional[int] = None,
        hecras_processors: Optional[int] = None,
        correct_green_ampt_optional: bool = False,
        correct_node_terrain_mods: bool = False,
    ) -> "RustEquivalenceReport":
        """EXPERIMENTAL: prove Rust/native preprocessing equivalence on your model.

        This is the qualification step for the experimental Rust
        preprocessor. It runs native HEC-RAS preprocessing and the Rust engine
        side by side on separate copies of the project and compares every
        2D flow-area dataset and each 1D, connectivity, pipe and pump dataset
        written by the engine (``area`` ``1d``, ``connectivity``, ``pipes``
        or ``pumps`` in the comparisons), and the attributes of every
        connectivity group.

        1. **Stage.** Copy the project into ``work_dir/staged`` (plan result
           HDFs are not copied). If its geometry HDF is not a complete
           HEC-RAS 7.0.1 or 7.0.2 HDF, convert it with native
           ``hecras_version`` through :meth:`run_geometry_preprocessor`
           (``plan_number`` or the first plan that uses the geometry). The
           source project is never written. On HEC-RAS 7.0.2, which ignores
           the ``-c`` plan argument, that conversion relies on the
           single-plan guard of :meth:`run_geometry_preprocessor`.
        2. **Rust.** Copy the staged project to ``work_dir/rust``, overwrite
           its stored float products with NaN (``isolate_inputs``, so the
           engine provably uses none of them; stored solver connectivity is
           removed and pump cells are seeded with an invalid cell for the
           same reason), run the engine without any correction (native
           HEC-RAS defects copied) and write its products back, restamping
           ``Property Tables Last Computed`` as
           :meth:`compute_rust_experimental` does.
        3. **Native.** Copy the staged project to ``work_dir/native`` and
           recompute its 2D products through RAS Mapper, 1D products and the
           solver connectivity through a geometry-only plan compute, and pipe
           and pump products through a forced native mesh rebuild. With
           ``isolate_inputs`` the same products are poisoned, removed or
           seeded first, and a native run that leaves any of them in place
           raises. Each repeat starts from the same staged HDF.
        4. **Compare.** Per dataset: bitwise flag, values differing, maximum
           absolute difference, maximum float32 ulp, and the count and first
           IDs of differing cells, faces or face points (``Info``/``Values``
           tables are compared per owner). Topology datasets are compared
           too and must be identical.

        Known native behaviours are labeled, never hidden: D-4 (Composite LC,
        reproduced for RAS Commander's 1-worker recompute) and local D-5
        (Multiple Face Mann n) are followed by the compared engine run.
        With ``include_corrected=True`` the departure from native of the
        corrected Composite LC mask (with ``units="root"`` unless ``units`` is
        given, the engine's former corrected mode) is reported separately
        and does not affect the verdict. With
        ``native_repeats > 1``, datasets on which native runs disagree are
        labeled N-1/N-2. A 2D Rust dataset equal to any native run passes.
        Faces with more than 1,000 profile points (L-1) are listed.

        User Manning's n regions are compared with native run 1 in
        ``report.land_cover_regions`` (informational; not written, not in the
        verdict). ``same_set`` marks the known ``Internal Cells`` order
        difference (R2-1).

        Coverage limits stated in every report: the engine's own
        ``--compare`` checks Stage 2 only through ``Cells Center Manning's
        n``, so Infiltration and Percent Impervious arrays are not in it (the
        engine's workstream P, in progress, adds them). Family datasets the
        engine does not compute keep the staged input and are listed as not
        compared. The native reference is RAS Mapper recomputation only;
        comparison against the plan-compute preprocessor is out of scope here.

        HEC-RAS version: the native side is ``hecras_version``; by default
        the newest checked HEC-RAS installed (7.0.2 when present, otherwise
        7.0.1), recorded in the notes. A staged geometry HDF labeled HEC-RAS
        7.0.1 or 7.0.2 is used as is. Any other label is first converted with
        native ``hecras_version``, unless it already names that version (then
        it is used with a WARNING recorded in ``report.version_warning``, the
        notes and both written reports). ``require_supported_version=True``
        always converts such a label and raises if the result is still
        unsupported. The label records the HEC-RAS version that created the
        geometry HDF, not the preprocessor that last ran.

        Engine notices are in ``report.notices``, logged once at WARNING.
        Against a native HEC-RAS 7.0.1 oracle, when the engine's V-1 notice
        (``hecras-7.0.1-groundline-system-name``) fired, the differences that
        defect can produce are reported as expected differences ("HEC-RAS
        7.0.1 defect V-1, fixed in 7.0.2", with HEC's release-notes link) in
        ``report.expected_differences``, separate from real mismatches. Only
        face-profile differences on faces within reach of a ground-line
        feature 7.0.1 skipped, and the face tables, face points and cells
        that derive from those faces, are explained; a dataset whose
        differences are all explained has status ``expected_difference`` and
        passes. Anything else still fails. Against native 7.0.2 nothing is
        expected to differ.

        The harness always compares the uncorrected engine output with
        native. With any of ``correct_rotated_ellipse_crossings`` (W-1),
        ``correct_composite_mask`` (D-4) or ``hecras_network_share_mfn_drop``
        (D-5) it also runs the engine once with every requested correction
        and reports, separately and without effect on the verdict, what they
        changed relative to the uncorrected output:
        ``report.correction_effect`` (per dataset, the differing faces or
        cells and the largest difference), ``report.corrections`` (the
        engine's records, with ``layers`` or ``areas``) and
        ``report.corrections_requested``.

        Args:
            project: Project folder or ``.prj`` file. Not modified.
            geom: Geometry number (``"09"``), or ``.g##`` / ``.g##.hdf`` name.
            work_dir: New or empty folder for the copies and reports, outside
                the project folder.
            engine_exe: ``ras-preprocess`` executable (else
                ``RAS_COMMANDER_PREPROCESS_ENGINE``, then ``PATH``).
            hecras_version: Native HEC-RAS version. ``None`` (default) uses
                the newest checked version installed: ``"7.0.2"`` when
                present, otherwise ``"7.0.1"``. Other versions are allowed and
                noted as unchecked.
            plan_number: Plan used for native conversion, if needed.
            tolerance: ``None`` (bitwise, the default), an absolute tolerance
                for floating-point values in dataset units (for example
                ``0.01`` ft), or a mapping by dataset path or leaf name with an
                optional ``"*"`` default. Integer datasets are always exact.
            native_repeats: Native runs (>= 1); more runs detect native
                nondeterminism.
            include_corrected: Also run with the corrected D-4 mask and
                report its departure from native (informational).
            engine_compare: Also run the engine's ``--compare`` against native
                run 1 and attach its per-stage parity report.
            threads: Engine worker threads (see :meth:`compute_rust_experimental`).
            sort: Stage 1 sort tie order (see :meth:`compute_rust_experimental`).
            units: Stage 3 conveyance constant (see :meth:`compute_rust_experimental`).
            isolate_inputs: Overwrite stored float products with NaN in both
                copies before each side runs. On the Rust side this proves the
                engine reads none of them; on the native side, any value
                RASMapper leaves unrecomputed (a skipped area reported as
                success) raises instead of being compared as native output.
            max_ids: Differing IDs listed per dataset.
            keep_work: Keep the project copies (the geometry HDFs and reports
                are always kept).
            timeout: Optional engine time limit in seconds per run; also the
                time budget (``max_wait``) of each native geometry-only compute
                (conversion and 1D tables). ``None`` (default) sets no time
                limit on either.
            require_supported_version: ``True`` refuses a staged geometry HDF
                whose ``File Version`` is still not HEC-RAS 7.0.1 or 7.0.2
                after native conversion. ``False`` (default) proceeds with a
                WARNING recorded in the report.
            allow_file_version_mismatch: Deprecated spelling (emits
                :class:`DeprecationWarning`); ``False`` means
                ``require_supported_version=True``.
            correct_rotated_ellipse_crossings: Also run the engine with
                ``--correct-rotated-ellipse-crossings`` and report its effect
                (informational).
            correct_composite_mask: Also run the engine with
                ``--correct-composite-mask`` (D-4) and report its effect
                (informational).
            correct_face_mann_overrides: Legacy keyword. Current builds
                apply the overrides by default.
            hecras_network_share_mfn_drop: Run the engine's D-5 share
                approximation separately and report its effect.
            allow_unqualified_components: Qualification only. Engine
                component ids (for example ``("cross-sections",
                "river-reaches", "lateral-structures")``, or ``"all"``) that the
                engine may bypass for qualification
                (``--allow-unqualified-component``). The comparison covers
                the products actually written by the engine.
                :meth:`compute_rust_experimental` has no such option. Default:
                none, so a geometry with unqualified components gives
                ``verdict="refused"`` with ``refused_components``.
            hecras_workers: RAS Mapper worker threads whose D-4 result the
                compared run reproduces (``None``: the engine default, 1, as
                RAS Commander's native recompute uses).
            hecras_processors: Logical processors of the native host
                (``None``: this host's count, the native side's).
            correct_green_ampt_optional: Also run the engine with
                ``--correct-green-ampt-optional`` (D-2) and report its effect
                (informational).
            correct_node_terrain_mods: Also run the engine with
                ``--correct-node-terrain-mods`` (P1-7) (informational; the
                effect table covers the 2D tables only).

        Returns:
            RustEquivalenceReport: ``verdict`` (``"equivalent"``,
                ``"not equivalent"`` or ``"refused"``, with
                ``refused_components`` for the geometry scope check), per-dataset comparisons
                (``to_dataframe()``), labels, provenance, and the paths of the
                JSON and markdown reports written to ``work_dir``.

        Raises:
            RustPreprocessNotFoundError: The engine executable was not found.
            RustPreprocessError: Staging, conversion or engine failure, or no
                checked HEC-RAS installed when ``hecras_version`` is ``None``.
            RuntimeError: Native recomputation failed.
        """
        from ._rust_preprocess import validate_rust_equivalence

        return validate_rust_equivalence(
            project, geom, work_dir=work_dir, engine_exe=engine_exe,
            hecras_version=hecras_version, plan_number=plan_number,
            tolerance=tolerance, native_repeats=native_repeats,
            include_corrected=include_corrected, engine_compare=engine_compare,
            threads=threads, sort=sort, units=units, isolate_inputs=isolate_inputs,
            max_ids=max_ids, keep_work=keep_work, timeout=timeout,
            require_supported_version=require_supported_version,
            allow_file_version_mismatch=allow_file_version_mismatch,
            correct_rotated_ellipse_crossings=correct_rotated_ellipse_crossings,
            correct_composite_mask=correct_composite_mask,
            correct_face_mann_overrides=correct_face_mann_overrides,
            hecras_network_share_mfn_drop=hecras_network_share_mfn_drop,
            allow_unqualified_components=allow_unqualified_components,
            hecras_workers=hecras_workers,
            hecras_processors=hecras_processors,
            correct_green_ampt_optional=correct_green_ampt_optional,
            correct_node_terrain_mods=correct_node_terrain_mods,
        )
