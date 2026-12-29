"""
RasCmdr - Execution operations for running HEC-RAS simulations

This module is part of the ras-commander library and uses a centralized logging configuration.

Logging Configuration:
- The logging is set up in the logging_config.py file.
- A @log_call decorator is available to automatically log function calls.
- Log levels: DEBUG, INFO, WARNING, ERROR, CRITICAL
- Logs are written to both console and a rotating file handler.
- The default log file is 'ras_commander.log' in the 'logs' directory.
- The default log level is INFO.

To use logging in this module:
1. Use the @log_call decorator for automatic function call logging.
2. For additional logging, use logger.[level]() calls (e.g., logger.info(), logger.debug()).

Example:
    @log_call
    def my_function():
        
        logger.debug("Additional debug information")
        # Function logic here
        
        
-----

All of the methods in this class are static and are designed to be used without instantiation.

List of Functions in RasCmdr:
- compute_plan()
- cancel_plan()
- compute_parallel()
- compute_test_mode()
        
        
        
"""
import hashlib
import json
import math
import ntpath
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from itertools import cycle
from numbers import Number
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Union

import pandas as pd

from .ComputeResults import (
    ComputeParallelResult,
    ComputeResult,
    PlanCancellationResult,
    PlanProcessInventory,
    RasProcessQueryError,
    RasProcessRecord,
    RustEnsembleResult,
)
from .Decorators import log_call
from .fast_hdf import release_native_sessions
from .ExecutionEvidence import (
    ExecutionEvidence,
    inspect_execution_evidence as _inspect_execution_evidence,
)
from .ExecutionArtifacts import (
    PlanExecutionCleanup,
    RemovalFormat,
    ResultFormat,
    finalize_plan_execution_artifacts,
    get_plan_result_artifact_paths,
    infer_execution_result_format,
    prepare_plan_execution_artifacts,
    remove_plan_execution_artifacts as _remove_plan_execution_artifacts,
)
from .LoggingConfig import get_logger
from ._optional_deps import require_module
from .RasBco import BcoMonitor
from .RasDialogWatchdog import _DialogWatchdogRequiredError, _start_launch_dialog_watchdog
from ._destination_lease import (
    DestinationInUseError,
    DestinationLease,
    DestinationLeaseUnavailableError,
)
from ._time_budget import validate_time_limit
from .RasPlan import RasPlan
from .RasPrj import (
    RasPrj,
    _copied_prj_init_kwargs,
    _inherit_ras_version,
    _matching_copied_prj_file,
    init_ras_project,
    ras,
)
from .RasTcu import RasTcu
from .RasUtils import RasUtils
from ._single_plan_project import (
    SinglePlanProjectError,
    SinglePlanProjectTransaction,
    copy_project_folder,
    ensure_project_available,
    single_plan_project_required,
)

logger = get_logger(__name__)

_WINDOWS_PROCESS_CONTROL = os.name == "nt"
_MAX_SUBPROCESS_WAIT_SECONDS = (2**32 - 2) / 1000.0

# Module code starts here


class _RuntimeDeadlineExceeded(TimeoutError):
    """Internal marker for the public ``max_runtime`` deadline."""


class IncompletePlanResultError(RuntimeError):
    """Internal marker: HEC-RAS exited but left no complete plan result."""


class HecRasDataError(RuntimeError):
    """HEC-RAS wrote a ``.p##.data_errors.txt`` report and did not compute."""


class PlanResultMissingError(RuntimeError):
    """The launcher stopped, and no plan result file exists."""



def _require_process_supervision(api_name: str) -> None:
    """Fail before launch when psutil, required to supervise Ras.exe, is absent."""
    require_module("psutil", f"{api_name} process supervision")


class RasCmdr:
    """
    Static class for HEC-RAS plan execution operations.

    All methods are static and designed to be used without instantiation.

    Methods:
        compute_plan(): Execute a single HEC-RAS plan
        compute_parallel(): Execute multiple plans in parallel using worker folders
        compute_test_mode(): Execute multiple plans sequentially in a test folder
    """

    _RAS_VERSION_PATTERN = re.compile(
        r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?"
    )

    @staticmethod
    def _is_windows() -> bool:
        """Return whether the current host uses Windows process semantics."""
        return os.name == "nt"

    @staticmethod
    def _current_windows_session_id() -> Optional[int]:
        """Return this process's Windows session ID, or None if unknown."""
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            session_id = wintypes.DWORD()
            if not kernel32.ProcessIdToSessionId(
                kernel32.GetCurrentProcessId(),
                ctypes.byref(session_id),
            ):
                return None
            return int(session_id.value)
        except Exception as exc:  # pragma: no cover - platform-specific
            logger.debug("Could not read the Windows session ID: %s", exc)
            return None

    @staticmethod
    def _ras_version_tuple(ras_object: 'RasPrj') -> Optional[tuple[int, int, int]]:
        """Resolve a numeric release from an initialized RAS object."""
        candidates = []
        ras_exe_path = getattr(ras_object, "ras_exe_path", None)
        if ras_exe_path:
            candidates.append(Path(str(ras_exe_path)).parent.name)
        ras_version = getattr(ras_object, "ras_version", None)
        if ras_version:
            candidates.append(str(ras_version))

        for candidate in candidates:
            match = RasCmdr._RAS_VERSION_PATTERN.search(candidate)
            if match is None:
                continue
            major, minor, patch = match.groups()
            return int(major), int(minor), int(patch or 0)
        return None

    @staticmethod
    def _uses_legacy_project_cli(ras_object: 'RasPrj') -> bool:
        """Return whether Ras.exe expects ``project.prj -c`` syntax.

        Installed-version probes establish this layout for HEC-RAS 5.x. Live
        6.0 probes accept the modern full project/plan layout, so the boundary
        is the major release rather than the help text's visual grouping.
        """
        version = RasCmdr._ras_version_tuple(ras_object)
        return version is not None and version[0] == 5

    @staticmethod
    def _build_compute_command(
        ras_object: 'RasPrj',
        project_path: Union[str, Path],
        plan_path: Union[str, Path],
    ) -> str:
        """Build the version-compatible Windows Ras.exe batch command."""
        ras_exe_path = getattr(ras_object, "ras_exe_path")
        return RasCmdr._direct_windows_compute_command(
            ras_exe_path, project_path, plan_path,
            project_only=RasCmdr._uses_legacy_project_cli(ras_object),
        )

    @staticmethod
    def _openmp_subprocess_env(
        environment: Optional[dict[str, str]], disable_omp_affinity: bool,
    ) -> Optional[dict[str, str]]:
        """Disable Intel affinity queries only in the selected engine tree.

        Intel documents ``disabled`` as disabling low-level affinity interfaces;
        ``none`` still queries topology and is insufficient for Wine NUMA gaps.
        Preserve an existing WMIC PATH shim and never mutate caller state.
        """
        if type(disable_omp_affinity) is not bool:
            raise TypeError("disable_omp_affinity must be a bool")
        if not disable_omp_affinity:
            return environment
        result = dict(os.environ if environment is None else environment)
        for key in list(result):
            if key.upper() == "KMP_AFFINITY":
                del result[key]
        result["KMP_AFFINITY"] = "disabled"
        return result

    @staticmethod
    def _legacy_wmic_subprocess_env(
        ras_object: 'RasPrj',
    ) -> tuple[Optional[dict[str, str]], Optional[tempfile.TemporaryDirectory]]:
        """Supply the CPU-only WMIC surface required by HEC-RAS 6.0-6.3.1.

        Current Windows releases can omit ``wmic.exe``.  The HEC-RAS 6.3
        unsteady solver and executable qualification of 6.0, 6.1 and 6.2 invoke five
        read-only ``wmic CPU get`` queries before starting numerical work and
        abort when the resulting ``systemInfo.txt`` is empty.  Provide those
        fields from CIM through a process-local PATH shim; do not install a
        system component or mutate the caller's environment.

        Returns:
            A subprocess environment and its temporary-directory owner.  The
            caller must keep the owner alive for the complete solver run and
            call ``cleanup()`` afterwards.  ``(None, None)`` means no shim is
            required.
        """
        version = RasCmdr._ras_version_tuple(ras_object)
        if (
            not RasCmdr._is_windows()
            or version is None
            or version not in {(6, 0, 0), (6, 1, 0), (6, 2, 0), (6, 3, 0), (6, 3, 1)}
            or shutil.which("wmic") is not None
        ):
            return None, None

        shim_dir = tempfile.TemporaryDirectory(prefix="ras_commander_wmic_")
        shim_path = Path(shim_dir.name)
        (shim_path / "wmic.cmd").write_text(
            "@echo off\n"
            'if /I not "%~1"=="CPU" exit /b 1\n'
            'if /I not "%~2"=="get" exit /b 1\n'
            'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass '
            '-File "%~dp0wmic.ps1" "%~3"\n'
            "exit /b %ERRORLEVEL%\n",
            encoding="ascii",
        )
        (shim_path / "wmic.ps1").write_text(
            "param([string]$Property)\n"
            "$names = @{\n"
            "  'numberofcores' = 'NumberOfCores'\n"
            "  'numberoflogicalprocessors' = 'NumberOfLogicalProcessors'\n"
            "  'socketdesignation' = 'SocketDesignation'\n"
            "  'deviceid' = 'DeviceID'\n"
            "  'name' = 'Name'\n"
            "}\n"
            "$canonical = $names[$Property.ToLowerInvariant()]\n"
            "if (-not $canonical) { exit 1 }\n"
            "try {\n"
            "  $processors = @(Get-CimInstance -ClassName Win32_Processor "
            "-ErrorAction Stop)\n"
            "} catch { exit 1 }\n"
            "if (-not $processors) { exit 1 }\n"
            "Write-Output $canonical\n"
            "foreach ($processor in $processors) {\n"
            "  $value = $processor.$canonical\n"
            "  if ($null -ne $value) { Write-Output ([string]$value) }\n"
            "}\n",
            encoding="ascii",
        )

        env = os.environ.copy()
        env["PATH"] = f"{shim_path}{os.pathsep}{env.get('PATH', '')}"
        logger.warning(
            "HEC-RAS %d.%d requires WMIC CPU queries, but wmic.exe is unavailable; "
            "using a process-local CIM compatibility shim.",
            version[0],
            version[1],
        )
        return env, shim_dir

    @staticmethod
    def _tcu_blocks_launch(ras_object: 'RasPrj') -> bool:
        """Fail closed only when a real installed Ras.exe has a negative TCU state."""
        ras_exe_path = Path(str(getattr(ras_object, "ras_exe_path", "")))
        if not ras_exe_path.is_file():
            return False
        status = RasTcu.status(ras_object=ras_object)
        if status.accepted is not False:
            return False
        logger.error(
            "HEC-RAS %s cannot be launched because its Terms & Conditions for "
            "Use have not been accepted for this Windows user (state: %s). "
            "Open that installed version once and accept the TCU, then retry.",
            status.version or ras_exe_path.parent.name,
            status.reason,
        )
        return True

    @staticmethod
    def _resolve_executable_provenance(
        executable: Union[str, Path],
    ) -> tuple[Path, str]:
        """Resolve and stably hash the exact executable selected for a plan run."""
        candidate = Path(executable).expanduser()
        if not candidate.is_absolute():
            resolved_command = shutil.which(str(candidate))
            if resolved_command is None:
                raise FileNotFoundError(
                    f"HEC-RAS executable could not be resolved: {executable}"
                )
            candidate = Path(resolved_command)
        resolved = candidate.resolve(strict=True)
        if not resolved.is_file():
            raise FileNotFoundError(f"HEC-RAS executable is not a file: {resolved}")
        digest = hashlib.sha256()
        with resolved.open("rb") as stream:
            before = RasCmdr._file_identity(os.fstat(stream.fileno()))
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            after = RasCmdr._file_identity(os.fstat(stream.fileno()))
        path_after = RasCmdr._file_identity(resolved.stat())
        # Windows can report a slightly different ctime for the open handle
        # and a fresh path lookup. The replacement-sensitive device, inode,
        # size, and mtime fields must still identify the same path target.
        if before != after or after[:4] != path_after[:4]:
            raise RuntimeError(
                f"HEC-RAS executable changed while hashing: {resolved}"
            )
        return resolved, digest.hexdigest()

    @staticmethod
    def _file_identity(stat_result: os.stat_result) -> tuple[int, ...]:
        """Return fields that must remain stable while hashing an executable."""
        return (
            int(stat_result.st_dev),
            int(stat_result.st_ino),
            int(stat_result.st_size),
            int(stat_result.st_mtime_ns),
            int(stat_result.st_ctime_ns),
        )

    @staticmethod
    def _launcher_create_time(pid: int) -> float:
        """Capture PID-reuse-resistant launcher identity immediately after launch."""
        import psutil

        return float(psutil.Process(pid).create_time())

    @staticmethod
    def _normalize_max_runtime(max_runtime: Optional[float]) -> Optional[float]:
        """Validate an optional public execution deadline in seconds."""
        if max_runtime is None:
            return None
        if isinstance(max_runtime, bool) or not isinstance(max_runtime, (int, float)):
            raise ValueError(
                "max_runtime must be a positive finite number of seconds or None"
            )
        try:
            normalized = float(max_runtime)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "max_runtime must be a positive finite number of seconds or None"
            ) from exc
        if (
            not math.isfinite(normalized)
            or normalized <= 0
            or normalized > _MAX_SUBPROCESS_WAIT_SECONDS
        ):
            raise ValueError(
                "max_runtime must be a positive finite number of seconds no "
                f"greater than {_MAX_SUBPROCESS_WAIT_SECONDS}, or None"
            )
        return normalized

    @staticmethod
    def _remaining_runtime(
        deadline_monotonic: Optional[float],
        *,
        plan_number: Union[str, Number, Path],
        max_runtime_seconds: Optional[float],
    ) -> Optional[float]:
        """Return the remaining bounded runtime or raise at the one deadline."""
        if deadline_monotonic is None:
            return None
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise _RuntimeDeadlineExceeded(
                f"Plan {plan_number} exceeded max_runtime="
                f"{max_runtime_seconds} seconds"
            )
        return remaining

    @staticmethod
    def _wait_for_launcher(
        process,
        watchdog,
        deadline_monotonic: Optional[float],
        *,
        plan_number: Union[str, Number, Path],
        max_runtime_seconds: Optional[float],
        execution_details: Optional[dict] = None,
        poll_seconds: float = 1.0,
    ) -> int:
        """Wait for the launcher, failing fast on a blocking HEC-RAS error dialog.

        HEC-RAS 6.x can report a fatal input error (for example a missing DSS
        file while preparing unsteady flow data) in a VB6 form and then wait
        indefinitely, even after the form is closed. When the dialog watchdog
        records such a form, raise ``RasBlockingDialogError`` so compute_plan
        cancels the exact plan and returns a failure with the dialog text.
        """
        if watchdog is None:
            return process.wait(
                timeout=RasCmdr._remaining_runtime(
                    deadline_monotonic,
                    plan_number=plan_number,
                    max_runtime_seconds=max_runtime_seconds,
                )
            )

        while True:
            # A recorded form explains the failure better than the deadline
            # or the launcher's exit code, so it is checked before either.
            RasCmdr._raise_for_blocking_dialog(
                watchdog, plan_number, execution_details
            )
            remaining = RasCmdr._remaining_runtime(
                deadline_monotonic,
                plan_number=plan_number,
                max_runtime_seconds=max_runtime_seconds,
            )
            wait_seconds = (
                poll_seconds if remaining is None else min(poll_seconds, remaining)
            )
            try:
                return_code = process.wait(timeout=wait_seconds)
            except subprocess.TimeoutExpired:
                continue
            RasCmdr._raise_for_blocking_dialog(
                watchdog, plan_number, execution_details
            )
            return return_code

    @staticmethod
    def _raise_for_blocking_dialog(
        watchdog,
        plan_number: Union[str, Number, Path],
        execution_details: Optional[dict] = None,
    ) -> None:
        """Raise ``RasBlockingDialogError`` when the watchdog recorded a form."""
        read_records = getattr(watchdog, "_blocking_error_records", None)
        blocking = read_records() if read_records is not None else []
        if not blocking:
            return
        from .RasDialogWatchdog import RasBlockingDialogError

        records = [record.to_dict() for record in blocking]
        if execution_details is not None:
            execution_details["blocking_dialogs"] = records
        first = records[0]
        detail = first["body"] or "(no dialog text was readable)"
        raise RasBlockingDialogError(
            f"HEC-RAS showed a blocking error dialog for plan "
            f"{plan_number}: {first['title']!r}: {detail}"
        )

    @staticmethod
    def _direct_windows_compute_command(
        executable: Union[str, Path],
        project_path: Union[str, Path],
        plan_path: Union[str, Path],
        *,
        project_only: bool = False,
    ) -> str:
        """Build the direct raw Windows command line expected by ``Ras.exe``.

        Filesystem arguments are quoted unconditionally, including the two
        paths in the legacy project-only form. Windows paths cannot contain a
        literal double quote, so accepting one here would make the command
        ambiguous and is rejected before launch.
        """
        arguments = tuple(
            str(value) for value in (executable, project_path, plan_path)
        )
        if any('"' in value for value in arguments):
            raise ValueError("HEC-RAS execution paths cannot contain a double quote")
        executable_text, project_text, plan_text = arguments
        if project_only:
            return f'"{executable_text}" "{project_text}" -c'
        return (
            f'"{executable_text}" -c "{project_text}" "{plan_text}"'
        )

    @staticmethod
    def _get_hdf_path(plan_number: Union[str, Number], ras_object: 'RasPrj') -> Path:
        """
        Get the expected HDF results path for a plan.

        Args:
            plan_number: Plan number (e.g., "01", 1)
            ras_object (RasPrj, optional): RasPrj instance

        Returns:
            Path to the expected HDF file
        """
        plan_num_str = RasUtils.normalize_ras_number(plan_number)

        return Path(ras_object.project_folder) / f"{ras_object.project_name}.p{plan_num_str}.hdf"

    @staticmethod
    @log_call
    def inspect_execution_evidence(
        plan_number: Union[str, Number, Path],
        *,
        ras_object=None,
        result_modified_after: Optional[datetime] = None,
        hash_files: bool = False,
    ) -> ExecutionEvidence:
        """Inspect existing execution evidence without running HEC-RAS or COM.

        The returned record keeps filesystem, HDF, stored-message, process,
        and COM observations distinct.  It derives mechanical completion only;
        parsed errors and warnings remain independent health observations and
        hydraulic acceptance is deliberately outside this contract.

        Args:
            plan_number: Plan number or an existing ``.p##`` plan path.
            ras_object (RasPrj, optional): Explicit initialized :class:`RasPrj`. Uses the package
                global project only when omitted.
            result_modified_after: Optional timezone-aware filesystem
                timestamp threshold. This is not a full RAS input-currency
                check.
            hash_files: Stream-hash inspected source artifacts for provenance.

        Returns:
            Immutable :class:`ExecutionEvidence` with a fixed observation
            registry and JSON-serializable ``to_dict()`` representation.

        Notes:
            This method is read-only. It does not execute or preprocess a plan,
            launch a COM controller, or evaluate hydraulic acceptability.
        """
        return _inspect_execution_evidence(
            plan_number,
            ras_object=ras_object,
            result_modified_after=result_modified_after,
            hash_files=hash_files,
        )

    @staticmethod
    @log_call
    def remove_plan_execution_artifacts(
        plan_number: Union[str, Number, Path],
        *,
        result_format: RemovalFormat,
        include_message_sidecars: bool = False,
        ras_object=None,
    ) -> PlanExecutionCleanup:
        """Permanently remove exact result artifacts owned by one plan.

        Args:
            plan_number: Plan number or existing ``.p##`` plan path.
            result_format: Required selection: ``"hdf"``, ``"legacy"``, or
                ``"both"``. This names the result family to remove.
            include_message_sidecars: Also remove the plan's exact
                ``.comp_msgs.txt``, ``.computeMsgs.txt``, and ``.bco##`` files.
            ras_object (RasPrj, optional): Explicit initialized :class:`RasPrj`. Uses the package
                global project only when omitted.

        Returns:
            Immutable :class:`PlanExecutionCleanup` listing removed and
            already-missing paths.

        Warning:
            Removal is permanent. Geometry HDF, DSS, terrain, and Linux
            ``.tmp.hdf`` preprocessing files are never included.
        """
        return _remove_plan_execution_artifacts(
            plan_number,
            result_format=result_format,
            include_message_sidecars=include_message_sidecars,
            ras_object=ras_object,
        )

    @staticmethod
    def _plan_entries_with_expected_hdf_paths(
        plan_entries: Optional[pd.DataFrame],
        project_folder: Union[str, Path],
        project_name: str,
        plan_numbers: List[Union[str, Number]],
    ) -> pd.DataFrame:
        """
        Return plan metadata with expected HDF paths without rereading the .prj.
        """
        normalized_plan_numbers = [
            RasUtils.normalize_ras_number(plan_number)
            for plan_number in plan_numbers
        ]
        project_folder = Path(project_folder)

        if plan_entries is None or plan_entries.empty:
            cached_plan_entries = pd.DataFrame(
                {"plan_number": normalized_plan_numbers}
            )
        else:
            cached_plan_entries = plan_entries.copy()

        if "plan_number" not in cached_plan_entries.columns:
            cached_plan_entries["plan_number"] = normalized_plan_numbers[:len(
                cached_plan_entries
            )]

        cached_plan_entries["plan_number"] = cached_plan_entries[
            "plan_number"
        ].map(RasUtils.normalize_ras_number)

        for column_name in ("HDF_Results_Path", "full_path"):
            if column_name not in cached_plan_entries.columns:
                cached_plan_entries[column_name] = None

        missing_plan_numbers = [
            plan_number
            for plan_number in normalized_plan_numbers
            if plan_number not in set(cached_plan_entries["plan_number"])
        ]
        if missing_plan_numbers:
            cached_plan_entries = pd.concat(
                [
                    cached_plan_entries,
                    pd.DataFrame(
                        {"plan_number": missing_plan_numbers}
                    ),
                ],
                ignore_index=True,
            )

        for plan_number in normalized_plan_numbers:
            plan_mask = cached_plan_entries["plan_number"] == plan_number
            expected_plan_path = project_folder / f"{project_name}.p{plan_number}"
            expected_hdf_path = Path(f"{expected_plan_path}.hdf")
            cached_plan_entries.loc[
                plan_mask, "full_path"
            ] = str(expected_plan_path)
            cached_plan_entries.loc[
                plan_mask, "HDF_Results_Path"
            ] = str(expected_hdf_path)

        return cached_plan_entries

    @staticmethod
    def _update_results_from_cached_plan_entries(
        ras_object: 'RasPrj',
        plan_numbers: List[Union[str, Number]],
        project_folder: Union[str, Path, None] = None,
        project_name: Optional[str] = None,
        plan_entries: Optional[pd.DataFrame] = None,
    ) -> pd.DataFrame:
        """
        Update results_df using cached plan metadata when the .prj is unavailable.
        """
        normalized_plan_numbers = [
            RasUtils.normalize_ras_number(plan_number)
            for plan_number in plan_numbers
        ]
        project_folder = Path(project_folder or ras_object.project_folder)
        project_name = project_name or ras_object.project_name
        cached_plan_entries = (
            plan_entries
            if plan_entries is not None
            else getattr(ras_object, "plan_df", None)
        )

        ras_object.plan_df = RasCmdr._plan_entries_with_expected_hdf_paths(
            cached_plan_entries,
            project_folder,
            project_name,
            normalized_plan_numbers,
        )
        return ras_object.update_results_df(
            plan_numbers=normalized_plan_numbers
        )

    @staticmethod
    def _normalize_requested_plan_numbers(
        plan_number: Union[str, Number, List[Union[str, Number]], None]
    ) -> Optional[List[str]]:
        """
        Normalize user-supplied plan selectors to two-digit plan numbers.
        """
        if plan_number is None:
            return None

        if isinstance(plan_number, (str, Number)):
            requested_plan_numbers = [plan_number]
        else:
            requested_plan_numbers = list(plan_number)

        return [
            RasUtils.normalize_ras_number(requested_plan)
            for requested_plan in requested_plan_numbers
        ]

    @staticmethod
    def _filter_plan_entries(
        plan_entries: pd.DataFrame,
        plan_number: Union[str, Number, List[Union[str, Number]], None]
    ) -> pd.DataFrame:
        """
        Filter plan entries using normalized two-digit plan numbers.
        """
        if plan_number is None:
            return plan_entries

        requested_plan_numbers = RasCmdr._normalize_requested_plan_numbers(
            plan_number
        )
        filtered_plan_entries = plan_entries[
            plan_entries["plan_number"].isin(requested_plan_numbers)
        ].copy()
        available_plan_numbers = set(filtered_plan_entries["plan_number"])
        missing_plan_numbers = [
            requested_plan
            for requested_plan in requested_plan_numbers
            if requested_plan not in available_plan_numbers
        ]

        if missing_plan_numbers:
            logger.warning(
                "Requested plan numbers not found in plan_df after "
                f"normalization: {missing_plan_numbers}"
            )

        filtered_plan_list = list(filtered_plan_entries["plan_number"])
        if len(filtered_plan_list) > 10:
            logger.info(
                "Filtered plans to execute: %s plan(s) (%s ... %s)",
                len(filtered_plan_list),
                ", ".join(map(str, filtered_plan_list[:5])),
                ", ".join(map(str, filtered_plan_list[-3:])),
            )
            logger.debug("Full filtered plan list: %s", filtered_plan_list)
        else:
            logger.info("Filtered plans to execute: %s", filtered_plan_list)
        return filtered_plan_entries

    @staticmethod
    def _get_plan_geometry_number(
        plan_entries: pd.DataFrame,
        plan_number: Union[str, Number]
    ) -> Optional[str]:
        """
        Resolve the geometry number associated with a plan entry.
        """
        normalized_plan_number = RasUtils.normalize_ras_number(plan_number)
        matching_rows = plan_entries[
            plan_entries["plan_number"] == normalized_plan_number
        ]
        if matching_rows.empty:
            return None

        plan_row = matching_rows.iloc[0]
        for column_name in ("geometry_number", "Geom File"):
            value = plan_row.get(column_name)
            if pd.isna(value):
                continue

            digits = "".join(ch for ch in str(value) if ch.isdigit())
            if digits:
                return digits.zfill(2)

        return None

    @staticmethod
    def _get_worker_plan_artifacts(
        worker_folder: Path,
        project_name: str,
        plan_number: str,
        geometry_number: Optional[str] = None
    ) -> List[Path]:
        """
        Collect plan-owned worker artifacts that are safe to consolidate.
        """
        artifact_patterns = [
            f"{project_name}.p{plan_number}",
            f"{project_name}.p{plan_number}.*",
            f"{project_name}.bco{plan_number}",
            f"{project_name}.O{plan_number}",
            f"{project_name}.c{plan_number}",
        ]
        if geometry_number:
            artifact_patterns.append(f"{project_name}.g{geometry_number}.hdf")

        artifact_paths = {}
        for pattern in artifact_patterns:
            for artifact_path in worker_folder.glob(pattern):
                if artifact_path.is_file():
                    artifact_paths[artifact_path.name] = artifact_path

        return [artifact_paths[name] for name in sorted(artifact_paths)]

    @staticmethod
    def _log_execution_results(execution_results: Dict[str, bool]) -> None:
        """
        Log a concise execution summary with per-plan detail at DEBUG.
        """
        if not execution_results:
            logger.info("Execution results: no plans executed")
            return

        successful_plans = [
            str(plan_num)
            for plan_num, success in execution_results.items()
            if success
        ]
        failed_plans = [
            str(plan_num)
            for plan_num, success in execution_results.items()
            if not success
        ]
        total_plans = len(execution_results)

        logger.info(
            "Execution results: %s/%s plan(s) successful",
            len(successful_plans),
            total_plans,
        )
        for plan_num in successful_plans:
            logger.debug("Plan %s: Successful", plan_num)
        if failed_plans:
            logger.warning("Failed plan(s): %s", ", ".join(failed_plans))
            for plan_num in failed_plans:
                logger.debug("Plan %s: Failed", plan_num)

    @staticmethod
    def _copy_worker_artifact(source_path: Path, dest_path: Path) -> bool:
        """
        Atomically replace a destination with a validated worker artifact.

        Copied-folder timestamps are not execution provenance. Once the caller
        has established that a worker plan succeeded, its artifact must win
        regardless of the destination mtime.
        """
        if not source_path.exists() or not source_path.is_file():
            return False
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = dest_path.with_name(
            f".{dest_path.name}.{uuid.uuid4().hex}.ras-commander.tmp"
        )
        try:
            shutil.copy2(source_path, temp_path)
            release_native_sessions(temp_path, dest_path)
            os.replace(temp_path, dest_path)
        finally:
            if temp_path.exists():
                temp_path.unlink()
        return True

    @staticmethod
    def _artifact_sha256(path: Path) -> str:
        """Hash one staged/published artifact for transaction verification."""
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _snapshot_result_artifact(
        path: Path,
    ) -> Optional[tuple[tuple[int, ...], str]]:
        """Capture a stable identity and digest for a pre-existing result."""
        if not path.exists():
            return None
        if not path.is_file():
            raise IsADirectoryError(f"Result artifact is not a file: {path}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            before = RasCmdr._file_identity(os.fstat(stream.fileno()))
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            after = RasCmdr._file_identity(os.fstat(stream.fileno()))
        path_after = RasCmdr._file_identity(path.stat())
        if before != after or after[:4] != path_after[:4]:
            raise RuntimeError(
                f"Result artifact changed while fingerprinting: {path}"
            )
        return path_after, digest.hexdigest()

    @staticmethod
    def _raise_for_new_data_errors(
        compute_ras: 'RasPrj',
        plan_number: Union[str, Number, Path],
        start_time: float,
        execution_details: Dict[str, Any],
        prior_identity: Optional[tuple] = None,
    ) -> None:
        """Record and raise when this run wrote a non-empty data-errors report.

        A report that still has its pre-launch identity (mtime, size and
        SHA-256) belongs to an earlier run and is ignored. A rewrite by this
        run counts even when its text matches the earlier report: a repeated
        failure writes the same errors, so the check compares file identity,
        not content.
        """
        from ._data_errors import summarize_data_errors

        messages = RasCmdr._record_data_errors(
            compute_ras,
            plan_number,
            start_time,
            execution_details,
            prior_identity=prior_identity,
        )
        if messages:
            raise HecRasDataError(
                f"HEC-RAS reported data errors for plan {plan_number} and did "
                f"not compute: {summarize_data_errors(messages)}"
            )

    @staticmethod
    def _raise_for_missing_result(
        plan_number: Union[str, Number, Path],
        result_path: Path,
        result_format: Optional[str],
    ) -> None:
        """Raise when no result file exists after the launcher stopped."""
        if result_path.is_file():
            return
        logger.error(
            "No %s result for plan %s: %s was not written before the "
            "launcher stopped.",
            result_format,
            plan_number,
            result_path.name,
        )
        raise PlanResultMissingError(
            f"HEC-RAS exited without writing a {result_format} result for "
            f"plan {plan_number}: {result_path.name} was not written"
        )

    @staticmethod
    def _result_artifact_changed_since(
        path: Path,
        prior_snapshot: Optional[tuple[tuple[int, ...], str]],
    ) -> bool:
        """Return whether a result is new or differs from its pre-run state."""
        if not path.is_file():
            return False
        if prior_snapshot is None:
            return True
        prior_identity, prior_sha256 = prior_snapshot
        try:
            current_identity = RasCmdr._file_identity(path.stat())
        except OSError as exc:
            logger.debug(
                "Could not inspect result artifact %s: %s",
                path,
                exc,
            )
            return False
        if current_identity == prior_identity:
            return False
        try:
            current_snapshot = RasCmdr._snapshot_result_artifact(path)
        except (OSError, RuntimeError) as exc:
            logger.debug(
                "Could not fingerprint result artifact %s: %s",
                path,
                exc,
            )
            return False
        return (
            current_snapshot is not None
            and current_snapshot[1] != prior_sha256
        )

    @staticmethod
    def _publish_plan_artifacts_transaction(
        plan_number: str,
        *,
        source_primary: Path,
        source_sidecars: List[Path],
        geometry_source: Optional[Path],
        output_format: ResultFormat,
        ras_object: 'RasPrj',
        destination_folder: Union[str, Path],
        project_name: str,
    ) -> tuple[bool, Dict[str, Any]]:
        """Publish one plan's same-run evidence as a recoverable transaction."""
        destination = RasUtils.safe_resolve(Path(destination_folder))
        normalized_plan = RasUtils.normalize_ras_number(plan_number)
        # Keep the hidden transaction path short enough for non-long-path
        # Windows installations. The destination promotion lock serializes
        # callers, and 64 random bits still make stale-name collision remote.
        token = uuid.uuid4().hex[:16]
        transaction_path = destination / (
            f".rcp-{normalized_plan}-{token}"
        )
        stage_folder = transaction_path / "s"
        backup_folder = transaction_path / "b"
        failed_new_folder = transaction_path / "f"
        transaction_created = False
        failure_stage = "destination_promotion_staging"
        committed_paths: List[Path] = []
        mutated_paths: set[Path] = set()
        rollback_errors: List[Dict[str, Any]] = []
        current_source_path: Optional[Path] = None
        current_destination_path: Optional[Path] = None

        destination_paths = get_plan_result_artifact_paths(
            normalized_plan,
            project_folder=destination,
            project_name=project_name,
        )
        primary_destination = (
            destination_paths.hdf
            if output_format == "hdf"
            else destination_paths.legacy_output
        )
        opposing_destination = (
            destination_paths.legacy_output
            if output_format == "hdf"
            else destination_paths.hdf
        )
        known_sidecars = {
            path.name: path for path in destination_paths.message_sidecars
        }

        source_primary = Path(source_primary)
        if not source_primary.is_file():
            failure_detail = (
                f"Expected {output_format} primary result is missing: "
                f"{source_primary}"
            )
            return False, {
                "failure_stage": "destination_promotion_missing_result",
                "failure_detail": failure_detail,
                "exception_type": "FileNotFoundError",
                "source_path": str(source_primary),
                "destination_path": str(primary_destination),
                "transaction_path": None,
                "retained_transaction_path": None,
                "copied_destination_paths": [],
                "rollback_attempted": False,
                "rollback_confirmed": True,
                "rollback_errors": [],
                "partial_promotion_possible": False,
            }

        publication_entries: List[Dict[str, Any]] = []
        for source in source_sidecars:
            destination_sidecar = known_sidecars.get(source.name)
            if destination_sidecar is None:
                return False, {
                    "failure_stage": "destination_promotion_selection",
                    "failure_detail": (
                        "Worker message sidecar is not in the exact plan "
                        f"allowlist: {source}"
                    ),
                    "exception_type": "ValueError",
                    "source_path": str(source),
                    "destination_path": None,
                    "transaction_path": None,
                    "retained_transaction_path": None,
                    "copied_destination_paths": [],
                    "rollback_attempted": False,
                    "rollback_confirmed": True,
                    "rollback_errors": [],
                    "partial_promotion_possible": False,
                }
            publication_entries.append(
                {
                    "role": "message_sidecar",
                    "source": Path(source),
                    "destination": destination_sidecar,
                }
            )
        if geometry_source is not None:
            geometry_source = Path(geometry_source)
            publication_entries.append(
                {
                    "role": "geometry",
                    "source": geometry_source,
                    "destination": destination / geometry_source.name,
                }
            )
        publication_entries.append(
            {
                "role": "primary",
                "source": source_primary,
                "destination": primary_destination,
            }
        )

        destination_names = [
            entry["destination"].name for entry in publication_entries
        ]
        if len(destination_names) != len(set(destination_names)):
            return False, {
                "failure_stage": "destination_promotion_selection",
                "failure_detail": "Duplicate publication destination selected",
                "exception_type": "ValueError",
                "source_path": None,
                "destination_path": None,
                "transaction_path": None,
                "retained_transaction_path": None,
                "copied_destination_paths": [],
                "rollback_attempted": False,
                "rollback_confirmed": True,
                "rollback_errors": [],
                "partial_promotion_possible": False,
            }

        quarantine_targets = [
            destination_paths.hdf,
            destination_paths.legacy_output,
            *destination_paths.message_sidecars,
        ]
        if geometry_source is not None:
            quarantine_targets.append(destination / geometry_source.name)
        quarantine_targets = list(dict.fromkeys(quarantine_targets))
        prior_state: Dict[Path, Dict[str, Any]] = {}
        backup_paths: Dict[Path, Path] = {}
        staged_paths: Dict[Path, Path] = {}

        def rollback_destination() -> bool:
            if not mutated_paths:
                return True
            try:
                failed_new_folder.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                rollback_errors.append(
                    {
                        "path": str(failed_new_folder),
                        "exception_type": type(exc).__name__,
                        "detail": str(exc),
                    }
                )
                return False

            # First remove every newly published artifact from recognized
            # destination names. Never restore an old primary while any fresh
            # sidecar might remain visible.
            for index, target in enumerate(quarantine_targets):
                if target not in mutated_paths or not target.exists():
                    continue
                try:
                    failed_path = (
                        failed_new_folder / f"{index:02d}-{target.name}"
                    )
                    release_native_sessions(target, failed_path)
                    os.replace(target, failed_path)
                    if target.exists() or not failed_path.is_file():
                        raise RuntimeError(
                            f"Could not quarantine failed publication: {target}"
                        )
                except Exception as exc:
                    rollback_errors.append(
                        {
                            "path": str(target),
                            "exception_type": type(exc).__name__,
                            "detail": str(exc),
                        }
                    )
            if rollback_errors:
                return False

            # Restore both primary families first, then supporting evidence.
            # If either group cannot be restored completely, re-quarantine
            # everything restored so far. This prevents one primary from
            # becoming readable with ambiguous or partial sidecars.
            primary_targets = {
                destination_paths.hdf,
                destination_paths.legacy_output,
            }
            restoration_groups = (
                [
                    target
                    for target in quarantine_targets
                    if (
                        target in mutated_paths
                        and target in primary_targets
                    )
                ],
                [
                    target
                    for target in quarantine_targets
                    if (
                        target in mutated_paths
                        and target not in primary_targets
                    )
                ],
            )
            restored_targets: List[Path] = []

            def requarantine_restored_targets() -> None:
                for target in reversed(restored_targets):
                    backup_path = backup_paths.get(target)
                    try:
                        if backup_path is None:
                            raise FileNotFoundError(
                                f"Backup path unavailable for {target}"
                            )
                        if not target.is_file():
                            raise FileNotFoundError(
                                "Restored artifact disappeared before "
                                f"re-quarantine: {target}"
                            )
                        release_native_sessions(target, backup_path)
                        os.replace(target, backup_path)
                        if target.exists() or not backup_path.is_file():
                            raise RuntimeError(
                                "Could not re-quarantine restored artifact: "
                                f"{target}"
                            )
                    except Exception as exc:
                        rollback_errors.append(
                            {
                                "path": str(target),
                                "exception_type": type(exc).__name__,
                                "detail": str(exc),
                            }
                        )

            for targets in restoration_groups:
                for target in targets:
                    original = prior_state[target]
                    backup_path = backup_paths.get(target)
                    try:
                        if original["existed"]:
                            if (
                                backup_path is None
                                or not backup_path.is_file()
                            ):
                                raise FileNotFoundError(
                                    "Original backup unavailable for "
                                    f"{target}"
                                )
                            release_native_sessions(backup_path, target)
                            os.replace(backup_path, target)
                            restored_targets.append(target)
                            if (
                                not target.is_file()
                                or RasCmdr._artifact_sha256(target)
                                != original["sha256"]
                            ):
                                raise RuntimeError(
                                    "Restored artifact verification failed: "
                                    f"{target}"
                                )
                        elif target.exists():
                            raise RuntimeError(
                                "Originally absent artifact is visible: "
                                f"{target}"
                            )
                    except Exception as exc:
                        rollback_errors.append(
                            {
                                "path": str(target),
                                "exception_type": type(exc).__name__,
                                "detail": str(exc),
                            }
                        )
                if rollback_errors:
                    requarantine_restored_targets()
                    return False

            for target, original in prior_state.items():
                if original["existed"]:
                    if (
                        not target.is_file()
                        or RasCmdr._artifact_sha256(target)
                        != original["sha256"]
                    ):
                        rollback_errors.append(
                            {
                                "path": str(target),
                                "exception_type": "RuntimeError",
                                "detail": (
                                    "Final restored-state verification failed"
                                ),
                            }
                        )
                elif target.exists():
                    rollback_errors.append(
                        {
                            "path": str(target),
                            "exception_type": "RuntimeError",
                            "detail": (
                                "Originally absent artifact is visible after "
                                "rollback"
                            ),
                        }
                    )
            return not rollback_errors

        try:
            destination.mkdir(parents=True, exist_ok=True)
            for target in quarantine_targets:
                if not RasUtils._same_location(
                    target.resolve(strict=False).parent, destination
                ):
                    raise ValueError(
                        f"Promotion artifact escapes destination: {target}"
                    )
                if target.exists() and not target.is_file():
                    raise IsADirectoryError(
                        f"Promotion artifact is not a file: {target}"
                    )
                prior_state[target] = {
                    "existed": target.is_file(),
                    "sha256": (
                        RasCmdr._artifact_sha256(target)
                        if target.is_file()
                        else None
                    ),
                }

            transaction_path.mkdir(parents=False, exist_ok=False)
            transaction_created = True
            stage_folder.mkdir()
            backup_folder.mkdir()

            for index, entry in enumerate(publication_entries):
                source = entry["source"]
                current_source_path = source
                current_destination_path = entry["destination"]
                if not source.is_file():
                    raise FileNotFoundError(
                        f"Selected publication source is missing: {source}"
                    )
                before = source.stat()
                before_hash = RasCmdr._artifact_sha256(source)
                stage_path = stage_folder / f"{index:02d}"
                copied = RasCmdr._copy_worker_artifact(source, stage_path)
                if not copied:
                    raise RuntimeError(
                        "Artifact staging copy returned False for "
                        f"{source} -> {stage_path}"
                    )
                after = source.stat()
                after_hash = RasCmdr._artifact_sha256(source)
                if (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before_hash,
                ) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after_hash,
                ):
                    raise RuntimeError(
                        f"Publication source changed while staging: {source}"
                    )
                if RasCmdr._artifact_sha256(stage_path) != before_hash:
                    raise RuntimeError(
                        f"Staged artifact hash mismatch: {source}"
                    )
                entry["sha256"] = before_hash
                entry["stage_path"] = stage_path
                staged_paths[entry["destination"]] = stage_path

            failure_stage = "destination_promotion_quarantine"
            current_source_path = None
            for index, target in enumerate(quarantine_targets):
                current_destination_path = target
                if not prior_state[target]["existed"]:
                    continue
                backup_path = backup_folder / f"{index:02d}-{target.name}"
                backup_paths[target] = backup_path
                release_native_sessions(target, backup_path)
                os.replace(target, backup_path)
                mutated_paths.add(target)
                if target.exists() or not backup_path.is_file():
                    raise RuntimeError(
                        f"Could not prove artifact quarantine: {target}"
                    )
                if (
                    RasCmdr._artifact_sha256(backup_path)
                    != prior_state[target]["sha256"]
                ):
                    raise RuntimeError(
                        f"Quarantined artifact hash mismatch: {target}"
                    )

            failure_stage = "destination_promotion_commit"
            for entry in publication_entries:
                target = entry["destination"]
                stage_path = entry["stage_path"]
                current_source_path = entry["source"]
                current_destination_path = target
                mutated_paths.add(target)
                release_native_sessions(stage_path, target)
                os.replace(stage_path, target)
                committed_paths.append(target)
                if not target.is_file():
                    raise FileNotFoundError(
                        f"Committed artifact is missing: {target}"
                    )
                if RasCmdr._artifact_sha256(target) != entry["sha256"]:
                    raise RuntimeError(
                        f"Committed artifact hash mismatch: {target}"
                    )

            failure_stage = "destination_promotion_finalization"
            current_source_path = None
            current_destination_path = opposing_destination
            mutated_paths.add(opposing_destination)
            finalize_plan_execution_artifacts(
                normalized_plan,
                output_format=output_format,
                ras_object=ras_object,
                project_folder=destination,
                project_name=project_name,
            )

            failure_stage = "destination_promotion_verification"
            for entry in publication_entries:
                target = entry["destination"]
                if (
                    not target.is_file()
                    or RasCmdr._artifact_sha256(target) != entry["sha256"]
                ):
                    raise RuntimeError(
                        f"Published artifact verification failed: {target}"
                    )
            source_sidecar_names = {
                source.name for source in source_sidecars
            }
            for sidecar in destination_paths.message_sidecars:
                if sidecar.name not in source_sidecar_names and sidecar.exists():
                    raise RuntimeError(
                        f"Stale message sidecar remains visible: {sidecar}"
                    )
            if opposing_destination.exists():
                raise RuntimeError(
                    "Opposing result remains visible after finalization: "
                    f"{opposing_destination}"
                )

            try:
                release_native_sessions(transaction_path)
                shutil.rmtree(transaction_path)
            except OSError as exc:
                logger.warning(
                    "Plan %s promotion committed, but transaction cleanup "
                    "failed at %s: %s",
                    normalized_plan,
                    transaction_path,
                    exc,
                )
            return True, {
                "failure_stage": None,
                "failure_detail": None,
                "exception_type": None,
                "source_path": None,
                "destination_path": None,
                "transaction_path": str(transaction_path),
                "retained_transaction_path": (
                    str(transaction_path)
                    if transaction_path.exists()
                    else None
                ),
                "copied_destination_paths": [
                    str(path) for path in committed_paths
                ],
                "rollback_attempted": False,
                "rollback_confirmed": None,
                "rollback_errors": [],
                "partial_promotion_possible": False,
            }
        except Exception as exc:
            rollback_attempted = bool(mutated_paths)
            rollback_confirmed = rollback_destination()
            if rollback_confirmed and transaction_created:
                try:
                    release_native_sessions(transaction_path)
                    shutil.rmtree(transaction_path)
                except OSError as cleanup_exc:
                    rollback_errors.append(
                        {
                            "path": str(transaction_path),
                            "exception_type": type(cleanup_exc).__name__,
                            "detail": str(cleanup_exc),
                        }
                    )
            retained_transaction_path = (
                str(transaction_path)
                if transaction_path.exists()
                else None
            )
            artifact_manifest = [
                {
                    "role": entry["role"],
                    "source_path": str(entry["source"]),
                    "destination_path": str(entry["destination"]),
                    "staged_path": (
                        str(entry["stage_path"])
                        if "stage_path" in entry
                        else None
                    ),
                }
                for entry in publication_entries
            ]
            quarantine_manifest = [
                {
                    "destination_path": str(target),
                    "prior_existed": prior_state.get(target, {}).get(
                        "existed"
                    ),
                    "prior_sha256": prior_state.get(target, {}).get(
                        "sha256"
                    ),
                    "backup_path": (
                        str(backup_paths[target])
                        if target in backup_paths
                        else None
                    ),
                }
                for target in quarantine_targets
            ]
            return False, {
                "failure_stage": failure_stage,
                "failure_detail": f"{type(exc).__name__}: {exc}",
                "exception_type": type(exc).__name__,
                "source_path": (
                    str(current_source_path)
                    if current_source_path is not None
                    else None
                ),
                "destination_path": (
                    str(current_destination_path)
                    if current_destination_path is not None
                    else None
                ),
                "transaction_path": (
                    str(transaction_path) if transaction_created else None
                ),
                "retained_transaction_path": retained_transaction_path,
                "copied_destination_paths": [
                    str(path) for path in committed_paths
                ],
                "staged_paths_remaining": [
                    str(path)
                    for path in staged_paths.values()
                    if path.exists()
                ],
                "backup_paths_remaining": [
                    str(path)
                    for path in backup_paths.values()
                    if path.exists()
                ],
                "failed_new_paths_remaining": [
                    str(path)
                    for path in failed_new_folder.glob("*")
                    if path.is_file()
                ] if failed_new_folder.is_dir() else [],
                "artifact_manifest": artifact_manifest,
                "quarantine_manifest": quarantine_manifest,
                "rollback_attempted": rollback_attempted,
                "rollback_confirmed": rollback_confirmed,
                "rollback_errors": rollback_errors,
                "partial_promotion_possible": not rollback_confirmed,
            }

    @staticmethod
    def _destination_promotion_process_gate(
        plan_numbers: List[str],
        *,
        project_folder: Union[str, Path],
        project_name: str,
    ) -> tuple[bool, Dict[str, Any]]:
        """Prove exact-plan destination quiescence before batch promotion.

        A single strict host snapshot is matched against every plan that would
        be promoted.  Reusing one snapshot makes this a batch gate: no plan is
        copied when any destination plan is occupied or when process inventory
        is incomplete.  The returned evidence is detached and JSON-safe so a
        refused promotion can be retained in ``execution_details_by_plan``.
        """
        from ._process_inspection import match_plan_processes, scan_ras_processes

        normalized_plans = sorted(
            {
                RasUtils.normalize_ras_number(plan_number)
                for plan_number in plan_numbers
            }
        )
        destination = RasUtils.safe_resolve(Path(project_folder))
        project_path = RasUtils.safe_resolve(
            destination / f"{project_name}.prj"
        )
        resolution_errors = []
        if not project_path.is_file():
            resolution_errors.append(
                {
                    "plan_number": None,
                    "path": str(project_path),
                    "reason": "destination project file is missing",
                }
            )

        try:
            import psutil

            inventory = scan_ras_processes(psutil_module=psutil)
        except Exception as exc:
            evidence = {
                "complete": False,
                "quiescence_confirmed": None,
                "destination_folder": str(destination),
                "project_path": str(project_path),
                "plan_inventories": {},
                "blocked_plan_numbers": [],
                "global_processes": [],
                "query_errors": [
                    {
                        "pid": None,
                        "operation": "scan_destination_processes",
                        "reason_code": "process_query_failed",
                        "exception_type": type(exc).__name__,
                        "detail": str(exc),
                    }
                ],
                "resolution_errors": resolution_errors,
            }
            return False, evidence

        plan_inventories = {}
        blocked_plan_numbers = []
        plan_inventories_complete = True
        aggregated_query_errors = [
            error.to_dict() for error in inventory.query_errors
        ]
        for plan_number in normalized_plans:
            plan_path = RasUtils.safe_resolve(
                destination / f"{project_name}.p{plan_number}"
            )
            tmp_hdf_path = RasUtils.safe_resolve(
                destination / f"{project_name}.p{plan_number}.tmp.hdf"
            )
            if not plan_path.is_file():
                resolution_errors.append(
                    {
                        "plan_number": plan_number,
                        "path": str(plan_path),
                        "reason": "destination plan file is missing",
                    }
                )
            try:
                plan_inventory = match_plan_processes(
                    inventory,
                    plan_number=plan_number,
                    project_path=project_path,
                    plan_path=plan_path,
                    tmp_hdf_path=tmp_hdf_path,
                )
            except Exception as exc:
                match_error = RasProcessQueryError(
                    pid=None,
                    operation="match_destination_plan_processes",
                    reason_code="process_query_failed",
                    exception_type=type(exc).__name__,
                    detail=str(exc),
                )
                plan_inventory = PlanProcessInventory(
                    observed_at=inventory.observed_at,
                    plan_number=plan_number,
                    project_path=str(project_path),
                    plan_path=str(plan_path),
                    tmp_hdf_path=str(tmp_hdf_path),
                    complete=False,
                    query_errors=(match_error,),
                )
            plan_inventories[plan_number] = plan_inventory.to_dict()
            plan_inventories_complete = bool(
                plan_inventories_complete and plan_inventory.complete
            )
            for error in plan_inventory.query_errors:
                serialized_error = error.to_dict()
                if serialized_error not in aggregated_query_errors:
                    aggregated_query_errors.append(serialized_error)
            if plan_inventory.matched:
                blocked_plan_numbers.append(plan_number)

        complete = bool(
            inventory.complete
            and plan_inventories_complete
            and not resolution_errors
        )
        global_processes = [
            process.to_dict() for process in inventory.processes
        ]
        if global_processes:
            quiescence_confirmed: Optional[bool] = False
        elif complete:
            quiescence_confirmed = True
        else:
            quiescence_confirmed = None
        evidence = {
            "complete": complete,
            "quiescence_confirmed": quiescence_confirmed,
            "destination_folder": str(destination),
            "project_path": str(project_path),
            "plan_inventories": plan_inventories,
            "blocked_plan_numbers": blocked_plan_numbers,
            "global_processes": global_processes,
            "query_errors": aggregated_query_errors,
            "resolution_errors": resolution_errors,
        }
        return quiescence_confirmed is True, evidence

    @staticmethod
    def _acquire_destination_promotion_lock(
        *,
        project_folder: Union[str, Path],
        project_name: str,
    ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Acquire one cooperative exact-create lock for shared promotion."""
        destination = RasUtils.safe_resolve(Path(project_folder))
        lock_path = destination / (
            f".{project_name}.ras-commander-promotion.lock"
        )
        token = uuid.uuid4().hex
        owner_pid = os.getpid()
        created_at = time.time()
        payload = (
            "ras_commander_destination_promotion_lock_v1\n"
            f"token={token}\n"
            f"pid={owner_pid}\n"
            f"created_at={created_at:.9f}\n"
        ).encode("ascii")
        flags = (
            os.O_CREAT
            | os.O_EXCL
            | os.O_RDWR
            | getattr(os, "O_BINARY", 0)
        )
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except FileExistsError:
            try:
                existing_owner = lock_path.read_text(
                    encoding="utf-8",
                    errors="replace",
                )[:4096]
            except OSError as exc:
                existing_owner = f"<unreadable: {type(exc).__name__}: {exc}>"
            return None, {
                "acquired": False,
                "lock_path": str(lock_path),
                "owner_token": None,
                "owner_pid": None,
                "created_at": None,
                "reason_code": "lock_exists",
                "reason": "destination promotion lock already exists",
                "existing_owner": existing_owner,
            }
        except OSError as exc:
            return None, {
                "acquired": False,
                "lock_path": str(lock_path),
                "owner_token": None,
                "owner_pid": None,
                "created_at": None,
                "reason_code": "lock_creation_failed",
                "reason": f"lock creation failed: {type(exc).__name__}: {exc}",
                "existing_owner": None,
            }
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        except Exception as exc:
            os.close(descriptor)
            removed = False
            try:
                if lock_path.read_bytes() == payload:
                    lock_path.unlink()
                    removed = True
            except OSError:
                pass
            return None, {
                "acquired": False,
                "lock_path": str(lock_path),
                "owner_token": token,
                "owner_pid": owner_pid,
                "created_at": created_at,
                "reason_code": "lock_initialization_failed",
                "reason": (
                    "lock initialization failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "existing_owner": None,
                "partial_lock_removed": removed,
            }
        lease = {
            "descriptor": descriptor,
            "path": lock_path,
            "token": token,
            "payload": payload,
        }
        return lease, {
            "acquired": True,
            "lock_path": str(lock_path),
            "owner_token": token,
            "owner_pid": owner_pid,
            "created_at": created_at,
            "reason_code": None,
            "reason": None,
            "existing_owner": None,
        }

    @staticmethod
    def _release_destination_promotion_lock(
        lease: Dict[str, Any],
    ) -> bool:
        """Remove only the still-identical lock owned by ``lease``."""
        descriptor = lease["descriptor"]
        lock_path = Path(lease["path"])
        expected_payload = lease["payload"]
        owned = False
        descriptor_identity = None
        try:
            descriptor_stat = os.fstat(descriptor)
            path_stat = lock_path.stat()
            same_identity = (
                descriptor_stat.st_dev == path_stat.st_dev
                and descriptor_stat.st_ino == path_stat.st_ino
            )
            os.lseek(descriptor, 0, os.SEEK_SET)
            observed_payload = os.read(
                descriptor,
                len(expected_payload) + 1,
            )
            owned = bool(
                same_identity and observed_payload == expected_payload
            )
            descriptor_identity = (
                descriptor_stat.st_dev,
                descriptor_stat.st_ino,
            )
        except OSError:
            owned = False
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass
            lease["descriptor"] = -1
        if not owned or descriptor_identity is None:
            return False
        try:
            current_stat = lock_path.stat()
            current_identity = (
                current_stat.st_dev,
                current_stat.st_ino,
            )
            if current_identity != descriptor_identity:
                return False
            if lock_path.read_bytes() != expected_payload:
                return False
            lock_path.unlink()
        except OSError:
            return False
        return True

    @staticmethod
    def _verify_legacy_result(
        plan_number: Union[str, Number],
        ras_object: 'RasPrj',
        *,
        check_errors: bool = True,
        modified_after: Optional[float] = None,
        prior_artifact_snapshot: Optional[
            tuple[tuple[int, ...], str]
        ] = None,
        require_artifact_change: bool = False,
        project_folder: Optional[Union[str, Path]] = None,
        project_name: Optional[str] = None,
    ) -> bool:
        """Verify a legacy run from a fresh ``.O##`` and exact completion record."""
        paths = get_plan_result_artifact_paths(
            plan_number,
            ras_object=ras_object,
            project_folder=project_folder,
            project_name=project_name,
        )
        output_path = paths.legacy_output
        if not output_path.is_file():
            logger.debug("Legacy result file does not exist: %s", output_path)
            return False
        if (
            modified_after is not None
            and output_path.stat().st_mtime < float(modified_after) - 2.0
        ):
            logger.debug(
                "Verification rejected stale legacy result %s",
                output_path.name,
            )
            return False
        if require_artifact_change and not RasCmdr._result_artifact_changed_since(
            output_path,
            prior_artifact_snapshot,
        ):
            logger.debug(
                "Verification rejected unchanged legacy result %s",
                output_path.name,
            )
            return False
        from .results.ResultsParser import ResultsParser

        selected_message: Optional[str] = None
        selected_path: Optional[Path] = None
        for message_path in paths.message_sidecars:
            if not message_path.is_file():
                continue
            try:
                before = message_path.stat()
                raw = message_path.read_bytes()
                after = message_path.stat()
                if (before.st_size, before.st_mtime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                ):
                    logger.warning(
                        "Legacy messages changed while reading: %s",
                        message_path,
                    )
                    return False
                if raw.startswith(b"\xef\xbb\xbf"):
                    selected_message = raw.decode("utf-8-sig", errors="replace")
                else:
                    try:
                        selected_message = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        selected_message = raw.decode("cp1252")
                selected_path = message_path
                break
            except OSError as exc:
                logger.warning(
                    "Could not inspect legacy messages %s: %s",
                    message_path,
                    exc,
                )
                return False
        if selected_message is None or not ResultsParser._has_complete_process_record(
            selected_message
        ):
            logger.warning(
                "Legacy verification requires an exact Complete Process "
                "record in a stored message sidecar for plan %s",
                paths.plan_number,
            )
            return False
        parsed = ResultsParser.parse_compute_messages(selected_message)
        if check_errors and parsed["has_errors"]:
            logger.warning("Verification found errors in %s", selected_path.name)
            return False
        return True

    @staticmethod
    def _fresh_compute_messages(
        compute_ras: 'RasPrj',
        plan_number: Union[str, Number],
        start_time: float,
        prior_result_snapshot: Optional[tuple] = None,
    ) -> str:
        """Return compute messages this run wrote, or ``""``.

        Reads ``Results/Summary/Compute Messages (text)`` from the plan HDF
        when the HDF is new or changed since launch, else a compute-message
        text file modified during the run. An HDF that cannot be read falls
        through to the text files. Never raises.
        """
        plan = RasUtils.normalize_ras_number(plan_number)
        folder = Path(compute_ras.project_folder)
        name = compute_ras.project_name
        hdf_path = folder / f"{name}.p{plan}.hdf"
        try:
            import h5py

            if (
                hdf_path.is_file()
                and hdf_path.stat().st_mtime >= float(start_time) - 2.0
                and RasCmdr._result_artifact_changed_since(hdf_path, prior_result_snapshot)
            ):
                with h5py.File(hdf_path, "r") as hdf:
                    dataset = hdf.get("Results/Summary/Compute Messages (text)")
                    if dataset is not None:
                        raw = dataset[()]
                        if hasattr(raw, "__len__") and not isinstance(raw, (bytes, str)):
                            raw = raw[0] if len(raw) else b""
                        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                        if text.strip():
                            return text
        except Exception as exc:  # an unreadable HDF must not hide the text report
            logger.debug("Could not read HDF compute messages for plan %s: %s", plan, exc)
        try:
            for suffix in (".computeMsgs.txt", ".comp_msgs.txt"):
                path = folder / f"{name}.p{plan}{suffix}"
                if path.is_file() and path.stat().st_mtime >= float(start_time) - 1.0:
                    return path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # diagnostics must not mask the run outcome
            logger.debug("Could not read compute messages for plan %s: %s", plan, exc)
        return ""

    @staticmethod
    def _record_terminal_failures(
        compute_ras: 'RasPrj',
        plan_number: Union[str, Number],
        start_time: float,
        execution_details: Dict[str, Any],
        prior_result_snapshot: Optional[tuple] = None,
    ) -> list[str]:
        """Attach HEC-RAS's own termination records to a run. Never raises.

        HEC-RAS can stop an unsteady run early (for example
        ``Pipe Flow Solution went unstable in system: ...`` followed by
        ``Unsteady Flow Simulation Terminated``), write a complete-looking
        plan HDF and exit 0. These exact records (``ResultsParser``
        ``CLASSIFIED_ERROR_PATTERNS``) in messages this run wrote are added
        to ``execution_details["terminal_messages"]`` and ``failure_detail``
        and logged at ERROR.
        """
        from .results.ResultsParser import ResultsParser

        messages = RasCmdr._fresh_compute_messages(
            compute_ras, plan_number, start_time, prior_result_snapshot
        )
        if not messages:
            return []
        try:
            diagnostics = ResultsParser.parse_compute_messages(messages)["diagnostics"]
        except Exception as exc:
            logger.debug("Could not parse compute messages: %s", exc)
            return []
        terminal = [
            item["message"]
            for item in diagnostics
            if item.get("severity") == "error"
            and item.get("reason_code") in ResultsParser.CLASSIFIED_ERROR_PATTERNS
        ]
        if not terminal:
            return []
        summary = "HEC-RAS terminated the computation: " + "; ".join(terminal)
        logger.error("Plan %s: %s", RasUtils.normalize_ras_number(plan_number), summary)
        execution_details["terminal_messages"] = list(terminal)
        detail = execution_details.get("failure_detail")
        execution_details["failure_detail"] = f"{detail}; {summary}" if detail else summary
        return terminal

    @staticmethod
    def _record_preprocess_failure(
        compute_ras: 'RasPrj',
        plan_number: Union[str, Number],
        start_time: float,
        execution_details: Dict[str, Any],
        prior_result_snapshot: Optional[tuple] = None,
    ) -> list[str]:
        """Attach the reason HEC-RAS stopped while preparing the plan. Never raises.

        When RasProcess fails while writing the geometry or event conditions
        (for example a gridded DSS precipitation record with no project
        projection), Ras.exe leaves a partial plan HDF whose compute messages
        are the only record of the cause; its console output and the ``.bco``
        file do not contain it. The error lines of messages this run wrote
        (``ResultsParser.preprocessing_failure``) are added to
        ``execution_details["preprocess_errors"]`` and ``failure_detail`` and
        logged at ERROR.
        """
        from .results.ResultsParser import ResultsParser

        messages = RasCmdr._fresh_compute_messages(
            compute_ras, plan_number, start_time, prior_result_snapshot
        )
        if not messages:
            return []
        try:
            failure = ResultsParser.preprocessing_failure(messages)
        except Exception as exc:
            logger.debug("Could not parse compute messages: %s", exc)
            return []
        if not failure:
            return []
        lines = list(failure["messages"])
        summary = "HEC-RAS stopped while preparing the plan: " + "; ".join(lines)
        logger.error("Plan %s: %s", RasUtils.normalize_ras_number(plan_number), summary)
        execution_details["preprocess_errors"] = lines
        detail = execution_details.get("failure_detail")
        execution_details["failure_detail"] = f"{detail}; {summary}" if detail else summary
        return lines

    @staticmethod
    def _snapshot_data_errors(
        compute_ras: 'RasPrj', plan_number: Union[str, Number]
    ) -> Optional[tuple]:
        """Snapshot an existing ``.p##.data_errors.txt`` before a launch. Never raises."""
        from ._data_errors import data_errors_identity

        try:
            return data_errors_identity(
                Path(compute_ras.project_folder),
                compute_ras.project_name,
                RasUtils.normalize_ras_number(plan_number),
            )
        except Exception as exc:
            logger.debug("Could not snapshot HEC-RAS data errors: %s", exc)
            return None

    @staticmethod
    def _record_data_errors(
        compute_ras: 'RasPrj',
        plan_number: Union[str, Number],
        start_time: float,
        execution_details: Dict[str, Any],
        prior_identity: Optional[tuple] = None,
    ) -> list[str]:
        """Attach a fresh ``.p##.data_errors.txt`` report to a failed run.

        HEC-RAS records why it rejected the model data only in that file, so
        a failed run otherwise reports just a verification failure. Adds
        ``data_errors`` to ``execution_details``, appends a summary to
        ``failure_detail`` and logs it at ERROR. Never raises.

        ``prior_identity`` is the report's identity before the launch (from
        ``_snapshot_data_errors``); a report this run did not rewrite is
        ignored, so a quick retry never inherits an earlier failure.
        """
        from ._data_errors import log_data_errors, read_data_errors, summarize_data_errors

        try:
            path, messages = read_data_errors(
                Path(compute_ras.project_folder),
                compute_ras.project_name,
                RasUtils.normalize_ras_number(plan_number),
                modified_after=start_time,
                prior_identity=prior_identity,
            )
        except Exception as exc:  # diagnostics must not mask the failure
            logger.debug("Could not read HEC-RAS data errors: %s", exc)
            return []
        if not messages:
            return []
        log_data_errors(path, messages)
        execution_details["data_errors"] = list(messages)
        summary = "HEC-RAS data errors: " + summarize_data_errors(messages)
        detail = execution_details.get("failure_detail")
        execution_details["failure_detail"] = f"{detail}; {summary}" if detail else summary
        return messages

    @staticmethod
    def _verify_result(
        plan_number: Union[str, Number],
        ras_object: 'RasPrj',
        *,
        output_format: ResultFormat,
        check_errors: bool = True,
        modified_after: Optional[float] = None,
        prior_artifact_snapshot: Optional[
            tuple[tuple[int, ...], str]
        ] = None,
        require_artifact_change: bool = False,
    ) -> bool:
        """Verify the result family produced by the selected execution engine."""
        if output_format == "legacy":
            return RasCmdr._verify_legacy_result(
                plan_number,
                ras_object,
                check_errors=check_errors,
                modified_after=modified_after,
                prior_artifact_snapshot=prior_artifact_snapshot,
                require_artifact_change=require_artifact_change,
            )
        return RasCmdr._verify_completion(
            RasCmdr._get_hdf_path(plan_number, ras_object),
            check_errors=check_errors,
            modified_after=modified_after,
            prior_artifact_snapshot=prior_artifact_snapshot,
            require_artifact_change=require_artifact_change,
        )

    @staticmethod
    def _verify_completion(
        hdf_path: Path,
        check_errors: bool = True,
        modified_after: Optional[float] = None,
        prior_artifact_snapshot: Optional[
            tuple[tuple[int, ...], str]
        ] = None,
        require_artifact_change: bool = False,
    ) -> bool:
        """
        Verify that a HEC-RAS computation completed successfully (HDF-only).

        Checks three conditions:
        1. 'Complete Process' present in compute messages
        2. '/Plan Data/Plan Information' HDF group exists (structural integrity)
        3. No error patterns in compute messages (when check_errors=True)

        Args:
            hdf_path: Path to plan HDF file
            check_errors: If True, also fail verification if errors detected
                         in compute messages (default: True)
            modified_after: Optional execution start timestamp. When provided,
                reject an otherwise valid HDF whose modification time predates
                this execution. This prevents a failed forced rerun from being
                credited with a copied or stale successful result.
            prior_artifact_snapshot: Stable identity and SHA-256 captured before
                launch when a result already existed.
            require_artifact_change: Require the result to be new or different
                from ``prior_artifact_snapshot``.

        Returns:
            bool: True if verification passed
        """
        if not hdf_path.exists():
            logger.debug(f"HDF file does not exist: {hdf_path}")
            return False

        if modified_after is not None:
            # A two-second tolerance accommodates filesystems with coarse
            # timestamp resolution while still excluding pre-existing HDFs.
            if hdf_path.stat().st_mtime < float(modified_after) - 2.0:
                logger.debug(
                    "Verification rejected stale HDF %s (modified before this run)",
                    hdf_path.name,
                )
                return False

        if require_artifact_change and not RasCmdr._result_artifact_changed_since(
            hdf_path,
            prior_artifact_snapshot,
        ):
            logger.debug(
                "Verification rejected unchanged pre-run HDF %s",
                hdf_path.name,
            )
            return False

        try:
            import h5py
            from .hdf.HdfResultsPlan import HdfResultsPlan

            compute_msgs = HdfResultsPlan.get_compute_messages_hdf_only(hdf_path)

            from .results.ResultsParser import ResultsParser

            if not compute_msgs or not ResultsParser._has_complete_process_record(
                compute_msgs
            ):
                logger.debug(f"Verification failed: 'Complete Process' not found in {hdf_path.name}")
                return False

            # Structural check: /Plan Data/Plan Information must exist
            with h5py.File(str(hdf_path), 'r') as hdf:
                from .RasFastUnsteady import _PRODUCER, _UNSTEADY

                unsteady = hdf.get(_UNSTEADY)
                if unsteady is not None and _PRODUCER in unsteady.attrs:
                    return False
                if hdf.get('Plan Data/Plan Information') is None:
                    logger.warning(f"Verification failed: '/Plan Data/Plan Information' missing in {hdf_path.name} (partial HDF)")
                    return False

            if check_errors:
                parsed = ResultsParser.parse_compute_messages(compute_msgs)
                if parsed['has_errors']:
                    logger.warning(f"Verification failed: {parsed['error_count']} errors found in {hdf_path.name}")
                    return False

            # A run that stops early can still leave a readable HDF and a
            # completion line. The stored output clock must reach the
            # simulation end, within one output interval.
            window = RasCmdr._inspect_simulation_window(hdf_path)
            if window["window_complete"] is False:
                logger.warning(
                    "Verification failed: results in %s %s",
                    hdf_path.name,
                    window["detail"],
                )
                return False

            logger.debug(f"Verification passed for {hdf_path.name}")
            return True
        except Exception as e:
            logger.warning(f"Error verifying completion for {hdf_path}: {e}")
            return False

    @staticmethod
    def _ras_interval_seconds(value: Any) -> Optional[float]:
        """Parse a HEC-RAS interval token such as ``5MIN`` into seconds."""
        if isinstance(value, bytes):
            value = bytes(value).decode("utf-8", errors="replace")
        if not isinstance(value, str):
            return None
        match = re.fullmatch(
            r"\s*(\d+(?:\.\d+)?)\s*(SEC|MIN|HOUR|DAY|WEEK)S?\s*",
            value.upper(),
        )
        if match is None:
            return None
        unit_seconds = {
            "SEC": 1.0,
            "MIN": 60.0,
            "HOUR": 3600.0,
            "DAY": 86400.0,
            "WEEK": 604800.0,
        }[match.group(2)]
        seconds = float(match.group(1)) * unit_seconds
        return seconds if seconds > 0 else None

    @staticmethod
    def _inspect_simulation_window(hdf_source: Any) -> Dict[str, Any]:
        """Compare the stored output clock with the declared simulation window.

        ``hdf_source`` is a plan-HDF path or an open ``h5py.File``. The run is
        short when the last stored output time is earlier than the declared
        end by more than one output interval. That allowance keeps a
        completed run whose end time falls between output times. The
        interval is the configured ``Base Output Interval`` when HEC-RAS
        recorded one; otherwise it is inferred from the distinct stored
        output times. When neither establishes an interval, for example a
        short run that stored only its first row, the window is not judged.

        A clock that starts after the declared start is still checked for an
        early end. A late start alone is not evidence that the solver
        stopped early, so it is recorded but not judged.

        Returns:
            dict: JSON-safe fields ``status`` and ``reason`` (from
            ``HdfCompletion.inspect_time_coverage``), ``declared_end``,
            ``observed_end``, ``row_count``, ``output_interval_seconds``,
            ``output_interval_source``, ``shortfall_seconds``,
            ``window_complete`` (True, False, or None when the clock cannot
            be judged) and ``detail``.
        """
        import numpy as np

        from .hdf.HdfCompletion import HdfCompletion

        evidence: Dict[str, Any] = {
            "status": None,
            "reason": None,
            "declared_end": None,
            "observed_end": None,
            "row_count": 0,
            "output_interval_seconds": None,
            "output_interval_source": None,
            "shortfall_seconds": None,
            "window_complete": None,
            "detail": None,
        }
        if isinstance(hdf_source, (str, Path)):
            import h5py

            with h5py.File(str(hdf_source), "r") as hdf_file:
                return RasCmdr._inspect_simulation_window(hdf_file)

        coverage = HdfCompletion.inspect_time_coverage(hdf_source)
        declared_start = coverage.get("declared_start")
        declared_end = coverage.get("declared_end")
        observed_start = coverage.get("observed_start")
        observed_end = coverage.get("observed_end")
        row_count = int(coverage.get("row_count") or 0)
        reason = coverage.get("reason")
        evidence.update(
            status=coverage.get("status"),
            reason=reason,
            declared_end=(
                declared_end.isoformat() if declared_end is not None else None
            ),
            observed_end=(
                observed_end.isoformat() if observed_end is not None else None
            ),
            row_count=row_count,
        )
        if coverage.get("status") == "covered":
            evidence.update(
                window_complete=True,
                shortfall_seconds=0.0,
                detail="output clock reaches the simulation end",
            )
            return evidence
        if coverage.get("status") != "not_covered":
            # Steady results have no clock; malformed or absent clocks are
            # not evidence either way.
            evidence["detail"] = f"output clock not judged ({reason})"
            return evidence
        if reason not in ("end_not_observed", "start_not_observed") or None in (
            declared_start,
            declared_end,
            observed_start,
            observed_end,
        ):
            evidence["detail"] = f"output clock not judged ({reason})"
            return evidence

        shortfall = (declared_end - observed_end).total_seconds()
        evidence["shortfall_seconds"] = round(shortfall, 3)
        if shortfall <= 0:
            # Only a late start: the clock reaches the declared end.
            evidence["detail"] = (
                f"output clock starts after the simulation start ({reason}) "
                "but reaches the simulation end"
            )
            return evidence

        interval = None
        info = hdf_source.get("Plan Data/Plan Information")
        if info is not None and hasattr(info, "attrs"):
            interval = RasCmdr._ras_interval_seconds(
                info.attrs.get("Base Output Interval")
            )
            if interval is not None:
                evidence["output_interval_source"] = "Base Output Interval"
        if interval is None:
            # Seconds-only clocks can repeat a timestamp; only distinct
            # output times establish the cadence.
            distinct = row_count
            clock_source = coverage.get("clock_source")
            clock = hdf_source.get(clock_source) if clock_source else None
            if clock is not None and hasattr(clock, "shape"):
                distinct = int(np.unique(clock[()]).size)
            if distinct > 1:
                interval = (
                    (observed_end - observed_start).total_seconds()
                    / (distinct - 1)
                )
                evidence["output_interval_source"] = "stored output times"
        if interval is None or interval <= 0:
            evidence["detail"] = (
                f"output clock ends {shortfall:.0f} s before the simulation "
                "end, but the output interval is unknown, so it is not judged"
            )
            return evidence
        evidence["output_interval_seconds"] = round(interval, 3)
        if shortfall <= interval:
            if reason == "end_not_observed":
                evidence.update(
                    window_complete=True,
                    detail=(
                        "output clock ends within one output interval of the "
                        "simulation end"
                    ),
                )
            else:
                evidence["detail"] = (
                    "output clock starts after the simulation start but ends "
                    "within one output interval of the simulation end"
                )
            return evidence
        simulated = (observed_end - declared_start).total_seconds()
        requested = (declared_end - declared_start).total_seconds()
        evidence.update(
            window_complete=False,
            detail=(
                f"end at {observed_end.isoformat()}, "
                f"{simulated / 3600.0:.2f} h of the "
                f"{requested / 3600.0:.2f} h simulation window ending "
                f"{declared_end.isoformat()}"
            ),
        )
        return evidence

    @staticmethod
    def _redact_result_path(text: str, hdf_path: Path) -> str:
        """Replace a result path in an error message with its file name.

        ``h5py`` open errors embed the full file name. Completion evidence
        is returned to callers, so it keeps only the file name.
        """
        name = Path(hdf_path).name
        candidates = {str(hdf_path), str(Path(hdf_path).parent)}
        try:
            resolved = Path(hdf_path).resolve()
            candidates.update({str(resolved), str(resolved.parent)})
        except OSError:
            pass
        for candidate in sorted(candidates, key=len, reverse=True):
            if not candidate or candidate in (".", name):
                continue
            for form in {candidate, candidate.replace("\\", "/")}:
                if form.endswith(name):
                    text = text.replace(form, name)
                else:
                    text = text.replace(form, "<result folder>")
        return re.sub(
            r"(name = ')[^']*(')",
            lambda match: f"{match.group(1)}{name}{match.group(2)}",
            text,
        )

    @staticmethod
    def _inspect_hdf_completion_evidence(hdf_path: Path) -> Dict[str, Any]:
        """Collect read-only evidence that a modern plan run finished.

        Used by ``compute_plan`` after the launcher exits and the solver is
        confirmed stopped, whether or not ``verify`` was requested. A zero
        launcher exit code is not enough on its own: HEC-RAS can exit
        normally after the solver stopped early and left a truncated plan
        HDF. The run is incomplete (``complete`` is False) when any of these
        hold:

        - the plan HDF cannot be opened, for example a truncated file;
        - ``Plan Data/Plan Information`` is missing or is not a group;
        - HEC-RAS 7.0.2 wrote incomplete 2D reference-line connectivity;
        - compute messages exist but have no ``Complete Process`` record;
        - the stored output clock stops short of the simulation end by more
          than one output interval.

        A missing plan HDF gives ``complete`` None with a ``note``: without
        ``verify=True``, ``compute_plan`` has always accepted a zero exit
        with no HDF, and ``verify=True`` still rejects it. Missing compute
        messages, steady results and clocks that cannot be judged are
        recorded but do not fail the run, because they are not evidence of
        an incomplete run. Expected compute-message read errors are recorded
        in ``compute_messages_error``; unexpected errors propagate.
        ``compute_plan`` also fails a pre-existing plan HDF that the run did
        not change (``result_hdf_not_updated``). ``verify=True`` adds the
        stricter checks of ``_verify_completion``. Error text keeps only the
        plan HDF file name, never its folder.

        Returns:
            dict: JSON-safe evidence. ``complete`` is True, False or None;
            ``failure_reason`` is a short code (``result_hdf_unreadable``,
            ``plan_information_missing``, ``complete_process_missing`` or
            ``simulation_window_incomplete``) or None; ``failure_detail``
            explains it.
        """
        hdf_path = Path(hdf_path)
        evidence: Dict[str, Any] = {
            "result_hdf": hdf_path.name,
            "hdf_exists": hdf_path.is_file(),
            "hdf_size_bytes": None,
            "hdf_readable": None,
            "hdf_open_error": None,
            "plan_information_present": None,
            "compute_messages_present": None,
            "compute_messages_error": None,
            "complete_process_record": None,
            "simulation_window": None,
            "complete": False,
            "failure_reason": None,
            "failure_detail": None,
            "note": None,
        }

        def incomplete(reason: str, detail: str) -> Dict[str, Any]:
            evidence.update(
                complete=False,
                failure_reason=reason,
                failure_detail=detail,
            )
            return evidence

        if not evidence["hdf_exists"]:
            evidence["complete"] = None
            evidence["note"] = (
                f"no plan HDF ({hdf_path.name}) to judge; verify=True "
                "requires one"
            )
            return evidence
        try:
            evidence["hdf_size_bytes"] = int(hdf_path.stat().st_size)
        except OSError:
            pass

        import h5py

        try:
            hdf_file = h5py.File(str(hdf_path), "r")
        except Exception as exc:
            open_error = RasCmdr._redact_result_path(str(exc), hdf_path)
            evidence.update(hdf_readable=False, hdf_open_error=open_error)
            return incomplete(
                "result_hdf_unreadable",
                f"plan HDF {hdf_path.name} cannot be opened, so HEC-RAS did "
                f"not finish writing it: {open_error}",
            )
        try:
            evidence["hdf_readable"] = True
            plan_info = hdf_file.get("Plan Data/Plan Information")
            evidence["plan_information_present"] = isinstance(
                plan_info, h5py.Group
            )
            if not evidence["plan_information_present"]:
                return incomplete(
                    "plan_information_missing",
                    f"plan HDF {hdf_path.name} has no "
                    "'Plan Data/Plan Information' group (partial HDF)",
                )
            file_version = hdf_file.attrs.get("File Version", "")
            if RasCmdr._ras_release_tuple(file_version) == (7, 0, 2):
                from .geom._reference_line_connectivity import reference_line_bundle_errors

                errors = reference_line_bundle_errors(hdf_file)
                if errors:
                    return incomplete(
                        "reference_line_connectivity_incomplete", ". ".join(errors)
                    )
            try:
                evidence["simulation_window"] = (
                    RasCmdr._inspect_simulation_window(hdf_file)
                )
            except Exception as exc:
                evidence["simulation_window"] = {
                    "window_complete": None,
                    "detail": (
                        "output clock not judged "
                        f"({RasCmdr._redact_result_path(str(exc), hdf_path)})"
                    ),
                }
        finally:
            hdf_file.close()

        from .hdf.HdfResultsPlan import HdfResultsPlan
        from .results.ResultsParser import ResultsParser

        try:
            messages = HdfResultsPlan.get_compute_messages_hdf_only(hdf_path)
        except (OSError, KeyError, ValueError, UnicodeError) as exc:
            # Expected read failures are recorded. Any other exception
            # propagates, so compute_plan fails at result_completion
            # instead of treating the messages as absent.
            evidence["compute_messages_error"] = RasCmdr._redact_result_path(
                f"{type(exc).__name__}: {exc}", hdf_path
            )
            logger.debug(
                "Could not read compute messages for %s: %s",
                hdf_path.name,
                evidence["compute_messages_error"],
            )
            messages = ""
        if messages and messages.strip():
            evidence["compute_messages_present"] = True
            evidence["complete_process_record"] = (
                ResultsParser._has_complete_process_record(messages)
            )
        else:
            evidence["compute_messages_present"] = False

        if evidence["complete_process_record"] is False:
            last_lines = [
                line.strip() for line in messages.splitlines() if line.strip()
            ]
            last_line = last_lines[-1] if last_lines else ""
            return incomplete(
                "complete_process_missing",
                "compute messages have no 'Complete Process' record; the "
                f"last message line is {last_line[:200]!r}",
            )

        window = evidence["simulation_window"] or {}
        if window.get("window_complete") is False:
            return incomplete(
                "simulation_window_incomplete",
                f"stored results {window.get('detail')}",
            )

        evidence.update(complete=True, failure_reason=None, failure_detail=None)
        return evidence

    @staticmethod
    def _rasunsteady_process_running_for_tmp_hdf(
        tmp_hdf_path: Path,
    ) -> Optional[bool]:
        """Return solver state: running, stopped, or unknown on query failure."""
        if os.name != "nt":
            return False

        try:
            import psutil

            from ._process_inspection import scan_ras_processes

            # Share the strict public inventory's OS-name recovery and stable
            # identity checks. A second raw psutil name scan can otherwise
            # mistake an identified Windows system process for an unknown RAS
            # solver and reject an already complete result.
            inventory = scan_ras_processes(psutil_module=psutil)
            if not inventory.complete:
                logger.debug(
                    "Incomplete process inventory while checking %s: %s",
                    tmp_hdf_path.name,
                    [error.reason_code for error in inventory.query_errors],
                )
                return None
            processes = (
                SimpleNamespace(info={
                    "name": process.name,
                    "cmdline": process.command_line,
                    "cwd": process.working_directory,
                })
                for process in inventory.processes
            )
            return RasCmdr._rasunsteady_processes_reference_tmp_hdf(
                tmp_hdf_path,
                processes,
            )
        except Exception as exc:
            logger.debug(
                "Could not query RasUnsteady process state for %s: %s",
                tmp_hdf_path.name,
                exc,
            )
            return None

    @staticmethod
    def _finished_tmp_hdf_differs_from_live(
        candidate: Path,
        target_path: Path,
    ) -> bool:
        """Return True when a live solver's tmp HDF provably is not ours.

        ``os.path.samefile`` cannot compare a path that no longer exists, and
        HEC-RAS renames ``.p##.tmp.hdf`` to the final HDF when a solve ends.
        If our tmp HDF is absent from its existing folder while the other
        solver's tmp HDF exists, and the two paths name a different file
        (another file name, or a folder that is provably not ours), the other
        solver is unrelated -- typically a parallel worker still running.
        The same name in the same folder reached through another spelling
        stays uncertain: a network share's negative-lookup cache can briefly
        report our live tmp HDF as missing. Any failure to prove the
        difference (for example an unreachable alias) also stays uncertain.
        A different file name is taken as a different file; an 8.3 short name
        or hard link to our own tmp HDF would defeat that, but RasUnsteady is
        launched with long-name arguments for its own tmp HDF.
        """
        try:
            if not (
                target_path.parent.is_dir()
                and candidate.exists()
                and not target_path.exists()
            ):
                return False
            if candidate.name.casefold() != target_path.name.casefold():
                return True
            return not os.path.samefile(candidate.parent, target_path.parent)
        except (OSError, ValueError, TypeError):
            return False

    @staticmethod
    def _rasunsteady_processes_reference_tmp_hdf(
        tmp_hdf_path: Path,
        processes,
    ) -> Optional[bool]:
        """Match a solver to one tmp HDF without wildcard path comparison.

        ``psutil`` supplies already-tokenized command lines and process working
        directories. File-identity comparison therefore handles mapped/UNC,
        short/long, and symlink spellings when both paths are accessible. Any
        relevant access, parsing, or identity uncertainty returns ``None`` so
        callers cannot mistake an unproven nonmatch for solver quiescence.
        """
        import psutil

        from ._process_inspection import (
            _same_windows_path,
            normalize_windows_path_token,
        )

        target_path = Path(tmp_hdf_path)
        target_text = os.path.normcase(os.path.abspath(str(target_path)))
        target_cwd = normalize_windows_path_token(
            str(target_path.parent),
            cwd=None,
        )
        target_name = target_path.name.casefold()
        plan_marker = None
        marker_index = target_name.rfind(".p")
        marker_suffix = ".tmp.hdf"
        if marker_index >= 0 and target_name.endswith(marker_suffix):
            plan_token = target_name[
                marker_index + 2 : -len(marker_suffix)
            ]
            if plan_token.isdigit():
                plan_marker = f"b{plan_token.zfill(2)}"
        uncertain = False

        try:
            for process in processes:
                try:
                    info = process.info
                    raw_name = info.get("name")
                    name = str(raw_name or "").casefold()
                    cmdline = info.get("cmdline")
                    if name != "rasunsteady.exe" and not raw_name:
                        if not isinstance(cmdline, (list, tuple)) or not cmdline:
                            uncertain = True
                            continue
                        raw_executable = cmdline[0]
                        if not isinstance(raw_executable, (str, os.PathLike)):
                            uncertain = True
                            continue
                        executable = os.fspath(raw_executable).strip()
                        if (
                            len(executable) >= 2
                            and executable[0] == '"'
                            and executable[-1] == '"'
                        ):
                            executable = executable[1:-1]
                        if not executable:
                            uncertain = True
                            continue
                        # RasUnsteady is Windows-only. Use Windows basename
                        # rules even when this helper is exercised by tests on
                        # another host OS.
                        name = ntpath.basename(executable).casefold()
                    if name != "rasunsteady.exe":
                        continue

                    if not isinstance(cmdline, (list, tuple)) or not cmdline:
                        uncertain = True
                        continue

                    cwd = info.get("cwd")
                    found_tmp_argument = False
                    process_uncertain = False
                    normalized_arguments = []

                    for raw_argument in cmdline:
                        if not isinstance(raw_argument, (str, os.PathLike)):
                            process_uncertain = True
                            continue
                        argument = os.fspath(raw_argument).strip()
                        if (
                            len(argument) >= 2
                            and argument[0] == '"'
                            and argument[-1] == '"'
                        ):
                            argument = argument[1:-1]
                        normalized_arguments.append(argument.casefold())
                        if not argument.casefold().endswith(".tmp.hdf"):
                            continue

                        found_tmp_argument = True
                        candidate = Path(argument)
                        if not candidate.is_absolute():
                            if not cwd:
                                process_uncertain = True
                                continue
                            candidate = Path(cwd) / candidate

                        candidate_text = os.path.normcase(
                            os.path.abspath(str(candidate))
                        )
                        if candidate_text == target_text:
                            return True

                        try:
                            if os.path.samefile(candidate, target_path):
                                return True
                        except (OSError, ValueError, TypeError):
                            if RasCmdr._finished_tmp_hdf_differs_from_live(
                                candidate,
                                target_path,
                            ):
                                # Another plan's solver (e.g. a parallel
                                # worker) holds an existing tmp HDF, while
                                # ours is gone from its existing folder.
                                continue
                            # A path alias may be equivalent even when one
                            # spelling cannot currently be opened. That is not
                            # evidence that the solver is unrelated.
                            process_uncertain = True

                    process_cwd = (
                        normalize_windows_path_token(str(cwd), cwd=None)
                        if cwd
                        else ""
                    )
                    has_batch_marker = any(
                        value.startswith("b") and value[1:].isdigit()
                        for value in normalized_arguments
                    )
                    if (
                        plan_marker is not None
                        and _same_windows_path(process_cwd, target_cwd)
                        and plan_marker in normalized_arguments
                    ):
                        return True

                    # A complete cwd+bNN signature for another plan/project is
                    # a proven nonmatch. Missing identity fields remain
                    # uncertain and therefore cannot establish quiescence.
                    if (
                        process_uncertain
                        or (
                            not found_tmp_argument
                            and not (process_cwd and has_batch_marker)
                        )
                    ):
                        uncertain = True
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    # A process that vanished during enumeration is stopped.
                    continue
                except (psutil.AccessDenied, OSError, ValueError, TypeError):
                    uncertain = True
        except Exception as exc:
            logger.debug(
                "RasUnsteady process enumeration became uncertain for %s: %s",
                target_path.name,
                exc,
            )
            return None

        return None if uncertain else False

    @staticmethod
    def _terminate_launched_process_tree(process: subprocess.Popen) -> None:
        """Stop a launched command and its descendants before final cleanup."""
        try:
            import psutil

            parent = psutil.Process(process.pid)
            children = parent.children(recursive=True)
            for child in children:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            _gone, alive = psutil.wait_procs(children, timeout=10)
            if alive:
                raise RuntimeError(
                    "HEC-RAS child processes did not terminate: "
                    f"{[child.pid for child in alive]}"
                )
            try:
                parent.kill()
            except psutil.NoSuchProcess:
                pass
            process.wait(timeout=10)
            if process.poll() is None:
                raise RuntimeError("HEC-RAS launcher did not terminate")
        except Exception as exc:
            logger.warning(
                "Could not terminate the complete HEC-RAS process tree (%s); "
                "falling back to the launcher process",
                exc,
            )
            try:
                process.kill()
                process.wait(timeout=10)
            except Exception as fallback_exc:
                raise RuntimeError(
                    "Could not confirm HEC-RAS process termination"
                ) from fallback_exc
            raise RuntimeError(
                "HEC-RAS launcher stopped, but descendant termination could "
                "not be confirmed"
            ) from exc

    # Consecutive RasUnsteady process-inspection failures tolerated while a
    # partial .tmp.hdf remains. A retry bound on supervision errors only; a
    # positively identified running solver is waited on without a time limit.
    _ASYNC_SOLVER_INSPECTION_FAILURE_LIMIT = 12

    @staticmethod
    def _execution_left_folder_unsafe(details: Dict[str, Any]) -> bool:
        """Return True when a plan run may have left a solver in its folder.

        A folder is unsafe to delete or reuse when solver shutdown was not
        confirmed: quiescence was reported False, an exact-plan cancellation
        did not confirm quiescence, or a runtime limit expired without a
        confirmed cancellation.
        """
        cancellation = details.get("cancellation_details")
        return bool(
            details.get("solver_quiescence_confirmed") is False
            or (
                isinstance(cancellation, dict)
                and cancellation.get("quiescence_confirmed") is not True
            )
            or (
                details.get("runtime_timed_out") is True
                and not (
                    isinstance(cancellation, dict)
                    and cancellation.get("quiescence_confirmed") is True
                )
            )
        )

    @staticmethod
    def _wait_for_async_plan_completion(
        plan_number: Union[str, Number],
        ras_object: 'RasPrj',
        check_errors: bool = True,
        poll_interval: float = 5.0,
        timeout_seconds: Optional[float] = None,
        modified_after: Optional[float] = None,
        prior_artifact_snapshot: Optional[
            tuple[tuple[int, ...], str]
        ] = None,
        require_artifact_change: bool = False,
        deadline_monotonic: Optional[float] = None,
        max_runtime_seconds: Optional[float] = None,
        stage_callback: Optional[Callable[[str], None]] = None,
        blocking_check: Optional[Callable[[], None]] = None,
    ) -> Optional[bool]:
        """
        Wait for a solver child process that outlives ``Ras.exe -c``.

        HEC-RAS 7 can return from the command launcher before the child
        ``RasUnsteady.exe`` process has finished writing ``.p##.tmp.hdf``.
        Returning before that child exits lets parallel workers reuse the same
        folder early and can create false failure logs.  This helper only waits
        when there is concrete evidence of an active or partial async solve.

        ``blocking_check`` runs at every poll and raises to end the wait, for
        example when a child process shows a blocking HEC-RAS error form.

        Returns
        -------
        True
            Final plan HDF verified.
        False
            An async solve was observed, but no verified final HDF appeared.
        None
            No async solve evidence was present; callers should keep their
            normal success/failure behavior.

        Raises
        ------
        RuntimeError
            Process inspection failed ``_ASYNC_SOLVER_INSPECTION_FAILURE_LIMIT``
            consecutive times while the partial ``.tmp.hdf`` remained, so the
            solver state could not be supervised. This does not assert that
            the solver stopped.
        """
        plan_num = RasUtils.normalize_ras_number(plan_number)
        caller_deadline = deadline_monotonic is not None
        deadline = (
            float(deadline_monotonic)
            if caller_deadline
            else (
                float("inf")
                if timeout_seconds is None
                else time.monotonic() + float(timeout_seconds)
            )
        )
        if caller_deadline:
            RasCmdr._remaining_runtime(
                deadline,
                plan_number=plan_num,
                max_runtime_seconds=max_runtime_seconds,
            )
        hdf_path = RasCmdr._get_hdf_path(plan_num, ras_object)
        tmp_hdf_path = (
            Path(ras_object.project_folder)
            / f"{ras_object.project_name}.p{plan_num}.tmp.hdf"
        )

        def verify_completion() -> bool:
            if stage_callback is not None:
                stage_callback("result_verification")
            verified_result = RasCmdr._verify_completion(
                hdf_path,
                check_errors=check_errors,
                modified_after=modified_after,
                prior_artifact_snapshot=prior_artifact_snapshot,
                require_artifact_change=require_artifact_change,
            )
            if stage_callback is not None:
                stage_callback("async_solver_completion")
            return verified_result

        verified = verify_completion()
        active = RasCmdr._rasunsteady_process_running_for_tmp_hdf(tmp_hdf_path)
        partial_exists = tmp_hdf_path.exists()
        if verified and active is False and not partial_exists:
            if caller_deadline:
                RasCmdr._remaining_runtime(
                    deadline,
                    plan_number=plan_num,
                    max_runtime_seconds=max_runtime_seconds,
                )
            return True
        if active is False and not partial_exists:
            if caller_deadline:
                RasCmdr._remaining_runtime(
                    deadline,
                    plan_number=plan_num,
                    max_runtime_seconds=max_runtime_seconds,
                )
            return None
        if active is None and not partial_exists:
            if caller_deadline:
                RasCmdr._remaining_runtime(
                    deadline,
                    plan_number=plan_num,
                    max_runtime_seconds=max_runtime_seconds,
                )
            return False

        logger.debug(
            "Waiting for RasUnsteady to finish plan %s after Ras.exe returned",
            plan_num,
        )
        observed_async = True
        # The wait has no time limit while a running solver is positively
        # identified. Unknown process state (an incomplete inventory) cannot
        # prove the solver is alive, so a bounded count of consecutive
        # supervision failures ends the wait. This bounds retries of a failing
        # inspection, not the length of the run.
        inspection_failures = 0

        while time.monotonic() < deadline:
            if blocking_check is not None:
                blocking_check()
            verified = verify_completion()
            active = RasCmdr._rasunsteady_process_running_for_tmp_hdf(tmp_hdf_path)
            partial_exists = tmp_hdf_path.exists()
            if active is None and partial_exists:
                inspection_failures += 1
                if (
                    inspection_failures
                    >= RasCmdr._ASYNC_SOLVER_INSPECTION_FAILURE_LIMIT
                ):
                    raise RuntimeError(
                        "ASYNC_SOLVER_SUPERVISION_FAILED: could not inspect "
                        f"RasUnsteady process state for plan {plan_num} in "
                        f"{inspection_failures} consecutive attempts while "
                        f"{tmp_hdf_path.name} remains. The solver state is "
                        "unknown; it was not confirmed to have stopped."
                    )
            else:
                inspection_failures = 0
            if verified and active is False and not partial_exists:
                if caller_deadline:
                    RasCmdr._remaining_runtime(
                        deadline,
                        plan_number=plan_num,
                        max_runtime_seconds=max_runtime_seconds,
                    )
                return True
            if active is False and not partial_exists:
                if caller_deadline:
                    RasCmdr._remaining_runtime(
                        deadline,
                        plan_number=plan_num,
                        max_runtime_seconds=max_runtime_seconds,
                    )
                return False
            if active is None and not partial_exists:
                if caller_deadline:
                    RasCmdr._remaining_runtime(
                        deadline,
                        plan_number=plan_num,
                        max_runtime_seconds=max_runtime_seconds,
                    )
                return False

            if active is False and partial_exists:
                # Give HEC-RAS a short grace window to rename/close files after
                # the solver process exits, then verify one final time.
                remaining = max(0.0, deadline - time.monotonic())
                time.sleep(min(poll_interval, 2.0, remaining))
                verified = verify_completion()
                active = RasCmdr._rasunsteady_process_running_for_tmp_hdf(
                    tmp_hdf_path
                )
                partial_exists = tmp_hdf_path.exists()
                if verified and active is False and not partial_exists:
                    if caller_deadline:
                        RasCmdr._remaining_runtime(
                            deadline,
                            plan_number=plan_num,
                            max_runtime_seconds=max_runtime_seconds,
                        )
                    return True
                if active is False:
                    if caller_deadline:
                        RasCmdr._remaining_runtime(
                            deadline,
                            plan_number=plan_num,
                            max_runtime_seconds=max_runtime_seconds,
                        )
                    return False

            remaining = max(0.0, deadline - time.monotonic())
            time.sleep(min(poll_interval, remaining))

        if blocking_check is not None:
            blocking_check()
        logger.warning(
            "Timed out waiting for RasUnsteady to finish plan %s after %.0f seconds",
            plan_num,
            (
                max_runtime_seconds
                if caller_deadline and max_runtime_seconds is not None
                else timeout_seconds
            ),
        )
        if caller_deadline:
            raise _RuntimeDeadlineExceeded(
                f"Plan {plan_num} exceeded max_runtime="
                f"{max_runtime_seconds} seconds while waiting for asynchronous "
                "solver completion"
            )
        return False if observed_async else None

    @staticmethod
    def _confirm_plan_solver_quiescence(
        plan_number: Union[str, Number],
        ras_object: 'RasPrj',
    ) -> bool:
        """Prove exact-plan launcher/solver absence with strict inventory."""
        try:
            inventory = RasCmdr.inspect_plan_processes(
                plan_number,
                ras_object=ras_object,
            )
        except Exception as exc:
            logger.warning(
                "Could not inspect exact-plan processes for plan %s: %s",
                plan_number,
                exc,
            )
            return False
        if not inventory.complete:
            logger.warning(
                "Exact-plan process inventory is incomplete for plan %s",
                plan_number,
            )
            return False
        if inventory.matched:
            logger.warning(
                "Exact-plan HEC-RAS process still active for plan %s: %s",
                plan_number,
                [process.pid for process in inventory.matched],
            )
            return False
        plan_num = RasUtils.normalize_ras_number(plan_number)
        tmp_hdf_path = (
            Path(ras_object.project_folder)
            / f"{ras_object.project_name}.p{plan_num}.tmp.hdf"
        )
        if tmp_hdf_path.exists():
            logger.warning(
                "Temporary result HDF remains for plan %s after launcher exit",
                plan_number,
            )
            return False
        return True

    @staticmethod
    @log_call
    def inspect_plan_processes(
        plan_number: Union[str, Number],
        ras_object=None,
    ) -> PlanProcessInventory:
        """Return strict process evidence narrowed to one project plan.

        Matching uses complete command-line tokens after Windows path
        normalization. A launcher must contain the exact project and plan
        paths. A steady solver must contain the exact project ``.rNN`` run
        file. An unsteady solver must contain either the exact plan
        ``.tmp.hdf`` path or the exact project working directory plus complete
        ``bNN`` plan token used by native unsteady launches. When the plan's
        geometry reference is readable, that form must also contain the exact
        project ``.cNN`` computation-file path. Basenames and substrings are
        never sufficient. The host-wide inventory also covers
        exact legacy and modern compute/preprocess names whose plan-specific
        command signature is not established.
        """
        _require_process_supervision("RasCmdr.inspect_plan_processes()")
        import psutil

        from ._process_inspection import (
            match_plan_processes,
            scan_ras_processes,
        )

        ras_obj = ras_object if ras_object is not None else ras
        ras_obj.check_initialized()
        plan_num, project_path, plan_path, tmp_hdf_path = (
            RasCmdr._resolve_plan_process_paths(plan_number, ras_obj)
        )
        inventory = scan_ras_processes(psutil_module=psutil)
        return match_plan_processes(
            inventory,
            plan_number=plan_num,
            project_path=project_path,
            plan_path=plan_path,
            tmp_hdf_path=tmp_hdf_path,
        )

    @staticmethod
    @log_call
    def inspect_plan_windows(
        plan_number: Union[str, Number],
        ras_object=None,
        max_text_chars: int = 4096,
    ) -> Dict[str, Any]:
        """Read bounded Windows/Wine dialog text for one exact plan.

        Complete process inventory is required before querying any window.
        Only exact-plan matched PIDs with revalidated creation times may
        contribute visible titles, static/button captions, list-box strings
        and read-only, non-password edit text. Editable/password values and
        other processes' text are excluded; no UI action is performed. Skipped
        owned controls retain only class/style/identity metadata.

        ``max_text_chars`` is a total title/caption budget (1..65536). The
        JSON-safe result has explicit ``complete``, ``inventory``, ``windows``
        and ``query_errors`` fields. An incomplete result grants no execution,
        cancellation or result-file inspection permission. This diagnostic
        does not change solver quiescence or completion requirements.

        Args:
            plan_number: Plan number resolved through project metadata.
            ras_object: Optional initialized project.
            max_text_chars: Total text budget from 1 through 65536 characters.

        Returns:
            JSON-safe ownership inventory, bounded windows and query errors.

        Raises:
            ValueError: The budget is invalid or the plan cannot be resolved.

        """
        if (
            isinstance(max_text_chars, bool) or not isinstance(max_text_chars, int)
            or not 1 <= max_text_chars <= 65536
        ):
            raise ValueError("max_text_chars must be an integer from 1 to 65536")
        inventory = RasCmdr.inspect_plan_processes(plan_number, ras_object=ras_object)
        from ._plan_windows import inspect_owned_plan_windows

        return inspect_owned_plan_windows(inventory, max_text_chars)

    @staticmethod
    def _resolve_plan_process_paths(
        plan_number: Union[str, Number],
        ras_object,
    ):
        """Resolve canonical process-matching paths for one plan."""
        plan_num = RasUtils.normalize_ras_number(plan_number)
        project_path = RasUtils.safe_resolve(Path(ras_object.prj_file))
        resolved_plan_path = RasPlan.get_plan_path(plan_num, ras_object)
        if resolved_plan_path is None:
            raise FileNotFoundError(f"Plan file not found: {plan_num}")
        plan_path = RasUtils.safe_resolve(Path(resolved_plan_path))
        tmp_hdf_path = RasUtils.safe_resolve(
            Path(ras_object.project_folder)
            / f"{ras_object.project_name}.p{plan_num}.tmp.hdf"
        )
        return plan_num, project_path, plan_path, tmp_hdf_path

    @staticmethod
    def _process_error(
        process: Any,
        operation: str,
        error: BaseException,
    ) -> RasProcessQueryError:
        """Create JSON-safe cancellation query evidence."""
        pid = getattr(process, "pid", None)
        try:
            normalized_pid = None if pid is None else int(pid)
        except (TypeError, ValueError):
            normalized_pid = None
        exception_type = type(error).__name__
        normalized_type = exception_type.casefold()
        if "accessdenied" in normalized_type:
            reason_code = "access_denied"
        elif "nosuchprocess" in normalized_type:
            reason_code = "process_exited_during_operation"
        else:
            reason_code = "process_operation_failed"
        return RasProcessQueryError(
            pid=normalized_pid,
            operation=operation,
            reason_code=reason_code,
            exception_type=exception_type,
            detail=str(error),
        )

    @staticmethod
    def _record_process_for_cancellation(
        process: Any,
        *,
        tracked: bool = False,
    ) -> RasProcessRecord:
        """Capture a child process using the same strong identity contract."""
        info = getattr(process, "info", {})

        def read(field: str):
            if isinstance(info, dict) and info.get(field) is not None:
                return info[field]
            if field == "pid":
                return process.pid
            return getattr(process, field)()

        pid = int(read("pid"))
        create_time = float(read("create_time"))
        name = str(read("name")).strip()
        raw_command_line = read("cmdline")
        if pid <= 0:
            raise ValueError("process pid must be positive")
        if not 0 < create_time < float("inf"):
            raise ValueError("process create_time must be finite and positive")
        if not name:
            raise ValueError("process name is empty")
        if not isinstance(raw_command_line, (list, tuple)) or not raw_command_line:
            raise ValueError("process command line is missing or malformed")
        exe = read("exe")
        cwd = read("cwd")
        return RasProcessRecord(
            pid=pid,
            create_time=create_time,
            name=name,
            executable_path=None if exe is None else str(exe),
            command_line=tuple(str(token) for token in raw_command_line),
            working_directory=None if cwd is None else str(cwd),
            tracked=tracked,
            session_id=None,
        )

    @staticmethod
    def _same_process_identity(process: Any, record: RasProcessRecord) -> bool:
        """Return false when the captured process exited or its PID was reused."""
        # Do not reuse ``process.info`` here: it is the cached snapshot that
        # created ``record`` and therefore cannot detect later PID reuse.
        current = process.create_time()
        return float(current) == record.create_time

    @staticmethod
    @log_call
    def cancel_plan_exact(
        plan_number: Union[str, Number],
        ras_object=None,
        timeout_seconds: float = 10.0,
    ) -> PlanCancellationResult:
        """Stop only one exact plan process tree and prove final quiescence.

        The result is deliberately tri-state: ``quiescence_confirmed=True``
        proves all matched identities stopped and a complete final scan found
        no exact plan process; ``False`` reports a known survivor; ``None``
        reports query uncertainty. The structured result cannot be coerced to
        bool. ``cancellation_attempted`` records whether a terminate or kill
        method was invoked; ``matched_count`` records initial exact matches.
        """
        if not _WINDOWS_PROCESS_CONTROL:
            raise NotImplementedError(
                "RasCmdr.cancel_plan_exact() currently supports Windows "
                "HEC-RAS process trees only."
            )

        if isinstance(timeout_seconds, bool) or not isinstance(
            timeout_seconds, (int, float)
        ):
            raise ValueError("timeout_seconds must be a positive number of seconds")
        timeout_value = float(timeout_seconds)
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError(
                "timeout_seconds must be a positive finite number of seconds"
            )
        cancellation_started_at = time.time()

        import psutil

        from ._process_inspection import (
            _scan_ras_process_handles,
            match_plan_processes,
        )

        ras_obj = ras_object if ras_object is not None else ras
        ras_obj.check_initialized()
        plan_num, project_path, plan_path, tmp_hdf_path = (
            RasCmdr._resolve_plan_process_paths(plan_number, ras_obj)
        )
        initial_scan = _scan_ras_process_handles(psutil_module=psutil)
        initial_plan = match_plan_processes(
            initial_scan.inventory,
            plan_number=plan_num,
            project_path=project_path,
            plan_path=plan_path,
            tmp_hdf_path=tmp_hdf_path,
        )
        matched = initial_plan.matched
        errors = list(initial_plan.query_errors)
        if not initial_plan.complete:
            if not errors:
                errors.append(
                    RasProcessQueryError(
                        pid=None,
                        operation="match_initial_plan_processes",
                        reason_code="incomplete_plan_inventory",
                        exception_type="IncompletePlanProcessInventory",
                        detail=(
                            "The initial exact-plan process inventory was "
                            "incomplete"
                        ),
                    )
                )
            logger.warning(
                "Refusing to signal plan %s because its initial exact-plan "
                "process inventory is incomplete",
                plan_num,
            )
            return PlanCancellationResult(
                plan_number=plan_num,
                project_path=str(project_path),
                plan_path=str(plan_path),
                tmp_hdf_path=str(tmp_hdf_path),
                cancellation_attempted=False,
                pre_scan_complete=False,
                post_scan_complete=False,
                matched=matched,
                query_errors=tuple(errors),
                quiescence_confirmed=None,
                started_at=cancellation_started_at,
                finished_at=time.time(),
            )

        target_records = {record.identity: record for record in matched}
        target_handles = {
            identity: initial_scan.handles[identity]
            for identity in target_records
            if identity in initial_scan.handles
        }
        child_query_uncertain = False
        for root in matched:
            process = target_handles.get(root.identity)
            if process is None:
                child_query_uncertain = True
                errors.append(
                    RasProcessQueryError(
                        pid=root.pid,
                        operation="resolve_process_handle",
                        reason_code="process_handle_missing",
                        exception_type="ProcessHandleMissing",
                        detail="No process handle was retained for captured identity",
                    )
                )
                continue
            try:
                children = process.children(recursive=True)
            except Exception as error:
                child_query_uncertain = True
                errors.append(
                    RasCmdr._process_error(
                        process,
                        "query_process_children",
                        error,
                    )
                )
                continue
            for child in children:
                try:
                    record = RasCmdr._record_process_for_cancellation(child)
                except Exception as error:
                    child_query_uncertain = True
                    errors.append(
                        RasCmdr._process_error(
                            child,
                            "query_child_identity",
                            error,
                        )
                    )
                    continue
                target_records[record.identity] = record
                target_handles[record.identity] = child

        termination_requested = []
        kill_requested = []
        stopped = []
        known_survivors = []
        signalled = []
        cancellation_attempted = False

        # Children are returned before their root after reversal, minimizing
        # the chance that a launcher loses track of a still-running solver.
        ordered_targets = list(target_records.values())
        for record in reversed(ordered_targets):
            process = target_handles.get(record.identity)
            if process is None:
                continue
            try:
                if not RasCmdr._same_process_identity(process, record):
                    stopped.append(record)
                    continue
                cancellation_attempted = True
                process.terminate()
                termination_requested.append(record)
                signalled.append(process)
            except psutil.NoSuchProcess:
                stopped.append(record)
            except Exception as error:
                errors.append(
                    RasCmdr._process_error(
                        process,
                        "terminate_process",
                        error,
                    )
                )

        alive = []
        if signalled:
            try:
                _, alive = psutil.wait_procs(
                    signalled,
                    timeout=timeout_value,
                )
            except Exception as error:
                child_query_uncertain = True
                errors.append(
                    RasCmdr._process_error(
                        signalled[0],
                        "wait_after_terminate",
                        error,
                    )
                )
                alive = list(signalled)

        record_by_identity = target_records
        for process in alive:
            candidates = [
                record
                for identity, record in record_by_identity.items()
                if identity[0] == getattr(process, "pid", None)
            ]
            if not candidates:
                continue
            record = candidates[0]
            try:
                if not RasCmdr._same_process_identity(process, record):
                    stopped.append(record)
                    continue
                cancellation_attempted = True
                process.kill()
                kill_requested.append(record)
            except psutil.NoSuchProcess:
                stopped.append(record)
            except Exception as error:
                errors.append(
                    RasCmdr._process_error(
                        process,
                        "kill_process",
                        error,
                    )
                )

        if kill_requested:
            killed_handles = [
                target_handles[item.identity] for item in kill_requested
            ]
            try:
                psutil.wait_procs(killed_handles, timeout=3.0)
            except Exception as error:
                child_query_uncertain = True
                errors.append(
                    RasCmdr._process_error(
                        killed_handles[0],
                        "wait_after_kill",
                        error,
                    )
                )

        survivor_identities = {item.identity for item in known_survivors}
        stopped_identities = {item.identity for item in stopped}
        for identity, record in target_records.items():
            if identity in survivor_identities or identity in stopped_identities:
                continue
            process = target_handles.get(identity)
            if process is None:
                continue
            try:
                if not RasCmdr._same_process_identity(process, record):
                    stopped.append(record)
                    stopped_identities.add(identity)
                    continue
                is_running = getattr(process, "is_running", None)
                if is_running is None:
                    child_query_uncertain = True
                    errors.append(
                        RasProcessQueryError(
                            pid=record.pid,
                            operation="verify_process_stopped",
                            reason_code="process_status_unavailable",
                            exception_type="ProcessStatusUnavailable",
                            detail="Process handle has no is_running() method",
                        )
                    )
                elif bool(is_running()):
                    known_survivors.append(record)
                    survivor_identities.add(identity)
                else:
                    stopped.append(record)
                    stopped_identities.add(identity)
            except psutil.NoSuchProcess:
                stopped.append(record)
                stopped_identities.add(identity)
            except Exception as error:
                child_query_uncertain = True
                errors.append(
                    RasCmdr._process_error(
                        process,
                        "verify_process_stopped",
                        error,
                    )
                )

        final_scan = _scan_ras_process_handles(psutil_module=psutil)
        final_plan = match_plan_processes(
            final_scan.inventory,
            plan_number=plan_num,
            project_path=project_path,
            plan_path=plan_path,
            tmp_hdf_path=tmp_hdf_path,
        )
        errors.extend(final_plan.query_errors)

        final_matches = final_plan.matched
        all_survivors = {
            item.identity: item for item in (*known_survivors, *final_matches)
        }
        if all_survivors:
            quiescence_confirmed: Optional[bool] = False
        elif (
            not initial_plan.complete
            or not final_plan.complete
            or child_query_uncertain
            or errors
        ):
            quiescence_confirmed = None
        else:
            quiescence_confirmed = True

        result = PlanCancellationResult(
            plan_number=plan_num,
            project_path=str(project_path),
            plan_path=str(plan_path),
            tmp_hdf_path=str(tmp_hdf_path),
            cancellation_attempted=cancellation_attempted,
            pre_scan_complete=initial_plan.complete,
            post_scan_complete=final_plan.complete,
            matched=matched,
            stopped=tuple(
                sorted(
                    {item.identity: item for item in stopped}.values(),
                    key=lambda item: item.identity,
                )
            ),
            survivors=tuple(
                sorted(all_survivors.values(), key=lambda item: item.identity)
            ),
            query_errors=tuple(errors),
            quiescence_confirmed=quiescence_confirmed,
            started_at=cancellation_started_at,
            finished_at=time.time(),
        )
        if result.quiescence_confirmed is True:
            logger.info(
                "Confirmed HEC-RAS process quiescence for plan %s "
                "(%s exact match(es))",
                plan_num,
                result.matched_count,
            )
        elif result.quiescence_confirmed is False:
            logger.warning(
                "HEC-RAS process survivor(s) remain for plan %s: %s",
                plan_num,
                [item.pid for item in result.survivors],
            )
        else:
            logger.warning(
                "Could not prove HEC-RAS process quiescence for plan %s",
                plan_num,
            )
        return result

    @staticmethod
    @log_call
    def cancel_plan(
        plan_number: Union[str, Number],
        ras_object=None,
        timeout_seconds: float = 10.0,
    ) -> bool:
        """Stop only the active Windows process tree for one project plan.

        Process matching is deliberately strict: a ``Ras.exe`` launcher must
        contain both the initialized project path and resolved plan path, or
        the exact project-only ``project.prj -c`` signature with an unambiguous
        matching Current Plan declaration. A steady solver must contain the
        exact project ``.rNN`` file. An
        unsteady solver must contain either the exact plan ``.tmp.hdf`` path or
        the jointly exact project directory, ``.cNN`` computation file, and
        complete ``bNN`` plan marker used by native launches. Unrelated RAS
        sessions are never selected by executable name alone.

        Args:
            plan_number: Plan number to cancel (for example, ``"01"``).
            ras_object (RasPrj, optional): Initialized :class:`RasPrj` object. Uses the global
                project when omitted.
            timeout_seconds: Grace period before force-killing only the already
                matched processes.

        Returns:
            ``True`` when a matching process tree was found and stopped;
            ``False`` when no matching active process existed.
        """
        try:
            legacy_timeout = max(0.1, float(timeout_seconds))
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout_seconds must be numeric") from exc
        if not math.isfinite(legacy_timeout):
            raise ValueError("timeout_seconds must be finite")

        result = RasCmdr.cancel_plan_exact(
            plan_number,
            ras_object=ras_object,
            timeout_seconds=legacy_timeout,
        )
        return result.matched_count > 0 and result.quiescence_confirmed is True
    
    @staticmethod
    def _acquire_launch_gate(ras_obj, plan_path, plan_number, wait=None):
        """Hold the advisory exclusion of the plan's geometry for a launch.

        Returns the held :class:`GeometryExclusion`, or ``None`` when the
        plan's geometry cannot be resolved (the launch then proceeds as
        before). Waits for another live owner (such as the experimental Rust
        preprocessing route) until it releases the geometry; with ``wait``
        seconds, raises :class:`GeometryExclusionHeldError` when they expire.
        """
        from ._geometry_exclusion import acquire_launch_gate
        from .geom import GeomPreprocessor

        try:
            geometry_number = GeomPreprocessor._resolve_geometry_number(
                Path(plan_path), str(plan_number), ras_obj,
            )
        except Exception as exc:
            logger.debug("No geometry exclusion for plan %s: %s", plan_number, exc)
            return None
        return acquire_launch_gate(
            ras_obj.project_folder,
            ras_obj.project_name,
            geometry_number,
            owner="RasCmdr.compute_plan",
            purpose=f"launch of plan {plan_number}",
            wait=wait,
        )

    #: Suffix of the record that binds a plan result to the experimental Rust
    #: preprocessing check of the run that wrote it.
    RUST_CHECK_SUFFIX = ".ras-commander-preprocess.json"

    @staticmethod
    def _result_identity(path: Path) -> Dict[str, Any]:
        import hashlib

        stat = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        return {"sha256": digest.hexdigest(), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}

    @staticmethod
    def _plan_result_path(plan_number, ras_obj, output_format: str) -> Path:
        paths = get_plan_result_artifact_paths(plan_number, ras_object=ras_obj)
        return Path(paths.hdf if output_format == "hdf" else paths.legacy_output)

    @staticmethod
    def _record_rust_check(plan_number, ras_obj, output_format: str, *, rust_tables_used: bool,
                           selection=None) -> Optional[Path]:
        """Bind the Rust preprocessing check outcome to the result it judged.

        Writes ``<result>.ras-commander-preprocess.json`` with the result's
        SHA-256, mtime and size. A later ``skip_existing=True`` resume with
        ``preprocess_engine="rust"`` reads it (see
        :meth:`_rust_resume_eligible`). Returns the record path, or ``None``
        when there is no result to bind.
        """
        try:
            result_path = RasCmdr._plan_result_path(plan_number, ras_obj, output_format)
            if not result_path.is_file():
                return None
            record = {
                "schema": 1,
                "preprocess_engine": "rust",
                "rust_tables_used": bool(rust_tables_used),
                "result": result_path.name,
                **RasCmdr._result_identity(result_path),
                "geometry_number": getattr(selection, "geometry_number", None),
                "changed_by_run": list(getattr(selection, "changed_by_run", None) or []),
                "hecras_geometry_preprocessor_ran": getattr(
                    selection, "hecras_geometry_preprocessor_ran", None
                ),
                "recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            record_path = result_path.with_name(result_path.name + RasCmdr.RUST_CHECK_SUFFIX)
            tmp = record_path.with_name(record_path.name + ".tmp")
            tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
            os.replace(tmp, record_path)
            return record_path
        except Exception as exc:
            logger.warning("Could not record the Rust preprocessing check of plan %s: %s",
                           plan_number, exc)
            return None

    @staticmethod
    def _rust_resume_eligible(plan_number, ras_obj, preprocess_engine: str, output_format: str) -> bool:
        """Whether ``skip_existing`` may accept the existing result.

        Only a ``preprocess_engine="rust"`` resume is restricted: it does not
        accept a result whose bound Rust check record (same SHA-256, mtime and
        size) says HEC-RAS did not use the Rust tables. A result without a
        record, or whose record no longer matches it, stays eligible.
        """
        if preprocess_engine != "rust":
            return True
        try:
            result_path = RasCmdr._plan_result_path(plan_number, ras_obj, output_format)
            record_path = result_path.with_name(result_path.name + RasCmdr.RUST_CHECK_SUFFIX)
            if not record_path.is_file():
                return True
            record = json.loads(record_path.read_text(encoding="utf-8"))
            identity = RasCmdr._result_identity(result_path)
        except Exception as exc:
            logger.warning(
                "Plan %s: the Rust preprocessing check record could not be read (%s); "
                "rerunning instead of skipping", plan_number, exc,
            )
            return False
        if any(record.get(k) != identity[k] for k in ("sha256", "mtime_ns", "size")):
            return True  # the result changed since: the record does not describe it
        if record.get("rust_tables_used") is True:
            return True
        logger.info(
            "Plan %s: the existing result was rejected by the Rust preprocessing check "
            "(HEC-RAS did not use the Rust tables); skip_existing reruns it",
            plan_number,
        )
        return False

    @staticmethod
    @log_call
    def compute_plan(
        plan_number: Union[str, Number, Path],
        dest_folder=None,
        ras_object=None,
        clear_geompre=False,
        force_geompre: bool = False,
        force_rerun: bool = False,
        num_cores=None,
        overwrite_dest=False,
        skip_existing: bool = False,
        verify: bool = False,
        stream_callback: Optional[Callable] = None,
        use_optimal_hdf_settings: bool = False,
        hdf_settings_profile: str = "balanced",
        hdf_additional_variables: Optional[List[str]] = None,
        hdf_output_variables: Optional[List[str]] = None,
        hdf_output_options: Optional[Dict[str, Any]] = None,
        hdf_output_profile: Optional[str] = None,
        dialog_watchdog: bool = True,
        max_runtime: Optional[float] = None,
        disable_omp_affinity: bool = False,
        preprocess_engine: str = "native",
        rust_engine_path: Optional[Union[str, Path]] = None,
        *,
        require_dialog_watchdog: bool = False,
        engine: str = "native",
        rust_executable: str | Path | None = None,
        intel_libm: str | Path | None = None,
        rust_accept_omitted_outputs: Optional[Iterable[str]] = None,
        rust_no_dss: bool = False,
        rust_solver: Optional[str] = None,
        rust_threads: Optional[int] = None,
        rust_allow_unqualified_features: Optional[Sequence[str]] = None,
        rust_write_reference_output: Optional[bool] = None,
        rust_extra_args: Optional[Sequence[str]] = None,
        rust_linear_solver: str | None = None,
        rust_output_profile: str | None = None,
        rust_slim_deflate_level: int | None = None,
        rust_shared_geometry: str | Path | None = None,
        rust_mesh_cache: str | Path | None = None,
        rust_stage_dir: str | Path | None = None,
        rust_qualified_only: bool | None = None,
        rust_follow_ras_exactly: bool = False,
        acknowledge_bridge_reprocess: bool = False,
    ) -> 'ComputeResult':
        """
        Execute a single HEC-RAS plan in a specified location.

        This function runs a HEC-RAS plan by launching the HEC-RAS executable through command line,
        allowing for destination folder specification, core count control, and geometry preprocessor management.

        Args:
            plan_number (Union[str, Number, Path]): The plan number to execute (e.g., "01", 1, 1.0) or the full path to the plan file.
                Recommended to use two-digit strings for plan numbers for consistency (e.g., "01" instead of 1).
            dest_folder (str, Path, optional): Name of the folder or full path for computation.
                If a string is provided, it will be created in the same parent directory as the project folder.
                If a full path is provided, it will be used as is.
                If None, computation occurs in the original project folder, modifying the original project.
                The copy is re-initialized against the same .prj file name as the source project, so a
                project folder holding several projects (several .prj files) computes the project that
                ``ras_object`` points to rather than the first .prj found.
            ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
                Useful when working with multiple projects simultaneously.
            clear_geompre (bool, optional): Whether to clear geometry preprocessor files (.c## files). Defaults to False.
                Set to True when geometry has been modified to force recomputation of preprocessor files.
            force_geompre (bool, optional): Force full geometry reprocessing. Defaults to False.
                Clears .c## files and requests native complete-geometry processing via
                RasProcess.exe before running the plan. During the plan run, HEC-RAS
                recomputes all internal-boundary rating curves. The original plan
                flags are restored after the run.
                Implies force_rerun: the currency check compares only .p##/.g##/.u## and inflow
                DSS mtimes against the results HDF, so it cannot detect changes to land-cover
                sidecars. Skipping would silently drop the reprocessing request. The
                RasProcess.exe request is best effort; if unavailable, the plan still runs
                after .c## clearing.
            force_rerun (bool, optional): Force execution even if results are current. Defaults to False.
                When False (default), checks file modification times and skips if results are current.
                When a DSS file is the only possible reason to rerun:

                - No input DSS file is newer, but one is missing or cannot be opened: the results are kept, with a warning.
                - An input DSS file is newer and the run can read all of them: the plan reruns.
                - An input DSS file is newer but the run cannot read all of them: the plan fails and the project is not changed.

                See ``RasCurrency.are_plan_results_current()`` for the files that are checked.
                When True, always executes regardless of result currency.
            num_cores (int, optional): Number of cores to use for the plan execution.
                If None, the current setting in the plan file is not changed.
                Generally, 2-4 cores provides good performance for most models.
            overwrite_dest (bool, optional): If True, overwrite the destination folder if it exists. Defaults to False.
                Set to True to replace an existing destination folder with the same name.
            skip_existing (bool, optional): If True, skip computation when the
                selected engine's sole result family already verifies. Modern
                HDF uses ``Complete Process``; legacy execution requires its
                ``.O##`` output and checks available messages for errors.
                Defaults to False. Native engine only: ``engine="rust"``
                rejects ``skip_existing=True`` with ``ValueError``.
                Useful for resuming interrupted batch runs or incremental workflows.
            verify (bool, optional): If True, verify the selected result family
                after execution. Defaults to False.
                Returns False if verification fails even if subprocess returned success.
                Without verify, a modern (HDF) run still fails when its plan
                HDF shows the run did not finish: the file cannot be opened
                (for example truncated), it lacks Plan Information, its
                compute messages lack ``Complete Process``, or its output
                clock stops short of the simulation end by more than one
                output interval. See ``execution_details["completion_evidence"]``.
            stream_callback (Callable, optional): Callback object for real-time execution progress monitoring.
                Must implement ExecutionCallback protocol methods (all methods optional):
                - on_prep_start(plan_number): Called before geometry preprocessing
                - on_prep_complete(plan_number): Called after preprocessing
                - on_exec_start(plan_number, command): Called when HEC-RAS subprocess starts
                - on_exec_launched(plan_number, launch_details): Optional
                  duck-typed hook called after exact launcher identity and
                  executable provenance are captured. This additive hook is
                  intentionally not part of the exported callback protocol.
                - on_exec_message(plan_number, message): Called for each .bco file message (real-time)
                - on_exec_complete(plan_number, success, duration): Called when execution finishes
                - on_verify_result(plan_number, verified): Called after verification (if verify=True)
                IMPORTANT: Must be thread-safe when used with compute_parallel().
                See ras_commander.callbacks for example implementations.
            use_optimal_hdf_settings (bool, optional): If True, apply ras-commander's
                recommended HDF write settings to the plan before currency checks and execution.
                Defaults to False.
            hdf_settings_profile (str, optional): HDF settings profile to apply when
                use_optimal_hdf_settings=True. Options are "balanced", "speed", "size",
                and "nas". Defaults to "balanced".
            hdf_additional_variables (List[str], optional): Additional HDF output variables
                to enable when use_optimal_hdf_settings=True. Baseline 2D result names
                "Water Surface" and "Face Velocity" are accepted no-ops: they are
                always written for computed 2D results and add no plan line.
            hdf_output_variables (List[str], optional): Additional HDF output variables
                to enable before execution. The same baseline-name no-op policy
                applies; existing baseline-name lines are preserved. Unknown labels raise.
                Version-limited labels (HEC-RAS 7.0 secondary-flow outputs) are gated on
                the executing HEC-RAS version when it is newer than the plan's declared
                Program Version (for example a 6.x-declared plan run with 7.0.1);
                otherwise the declared-version gate applies. Same for
                hdf_additional_variables.
            hdf_output_options (Dict[str, Any], optional): Explicit HDF output options
                passed to ``RasPlan.set_hdf_output_options()`` before execution.
            hdf_output_profile (str, optional): Named HDF output profile to apply before
                execution. Equivalent to ``use_optimal_hdf_settings=True`` with a profile.
            max_runtime (float, optional): Maximum elapsed execution time in
                seconds, measured against one monotonic deadline spanning the
                direct launcher wait, callback monitoring, and asynchronous
                solver completion. Values above 4,294,967.294 seconds are
                rejected because the Windows subprocess wait cannot represent
                them. ``None`` adds no caller-wide deadline and preserves the
                historical launcher/callback behavior plus the existing
                7,200-second asynchronous-solver bound. A timeout uses
                exact-plan structured cancellation.
            disable_omp_affinity (bool, optional): Set Intel ``KMP_AFFINITY=disabled``
                only in the launched engine environment. Defaults to False.
                Useful when Wine lacks NUMA/affinity APIs used by Intel OpenMP.
                This preserves the scheduler CPU allocation and plan core count.
            preprocess_engine (str, optional): Geometry-preprocessing engine.
                ``"native"`` (default) leaves preprocessing to HEC-RAS, as before.
                ``"rust"`` (EXPERIMENTAL, not for regulatory use) has the
                ``ras-preprocess`` engine write the geometry tables into the
                (destination) project's HEC-RAS 7.0.2 geometry HDF before the
                launch, then runs the plan with ``Run HTab=0`` and
                ``UNET Use Existing IB Tables=-1`` so HEC-RAS uses those tables
                (the original plan flags are restored afterwards). After the
                run the Rust-written datasets are hashed again; a run in which
                HEC-RAS changed any of them fails with ``failure_stage``
                ``"rust_preprocess_tables_recomputed"``. A refused component, a
                geometry or runtime other than HEC-RAS 7.0.2, a missing,
                incomplete or stale geometry HDF, or a missing engine fails the
                run before launch (``failure_stage`` ``"rust_preprocess"``) with
                the refused components in ``failure_detail``. ``"auto"`` tries
                the Rust engine and falls back to the normal native run when
                it refuses, is unavailable or fails without changing the
                geometry HDF. Engine outputs are never mixed in one geometry.
                For ``"rust"`` and ``"auto"``,
                ``execution_details["preprocess_engine"]`` records the
                requested and used engine, the fallback reason, the refused
                components and the engine provenance; the choice is logged at
                INFO. The smart skip and ``skip_existing`` are evaluated first,
                so a skipped run does not preprocess. The geometry's advisory
                exclusion (``<project>.ras-commander-g##.lock``) is held from
                the check that no other plan on the geometry is running
                through this plan's launch. Launches by ``compute_plan``,
                ``GeomPreprocessor.run_geometry_preprocessor`` and
                ``RasPreprocess.preprocess_plan`` honour it: they wait for
                another owner without a time limit, or for at most
                ``max_runtime`` (``max_wait``) seconds when the caller sets
                it. The write target is the geometry HDF that
                ``geom_df`` records for the plan's ``Geom File=``. The
                pre-attempt geometry backup is kept until the run proves
                HEC-RAS used the Rust tables and is otherwise reported in
                ``execution_details["preprocess_engine"]["geometry_backup"]``.
                The check outcome is bound to the result in
                ``<result>.ras-commander-preprocess.json``, so a later
                ``skip_existing=True`` resume with ``preprocess_engine="rust"``
                reruns a result that HEC-RAS computed on recomputed tables.
            rust_engine_path (str or Path, optional): ``ras-preprocess``
                executable for ``"rust"`` and ``"auto"``. Default:
                ``RAS_COMMANDER_PREPROCESS_ENGINE``, then ``ras-preprocess`` on
                ``PATH``.
            dialog_watchdog: Start an owned Windows dialog watchdog (default True).
                When it cannot run, HEC-RAS is still launched and a warning is logged.
                Launching in Windows session 0 without a running watchdog also
                logs a warning when the watchdog was disabled.
            require_dialog_watchdog: Raise ``RuntimeError`` before launching HEC-RAS
                if the dialog watchdog cannot run (default False).
            engine: Use "native" for HEC-RAS or "rust" for fast-unsteady.
                Rust uses native preprocessing and always computes fresh results.
                ``engine`` selects the unsteady solver and ``preprocess_engine``
                the geometry preprocessor; ``engine="rust"`` runs native
                preprocessing and cannot be combined with a non-native
                ``preprocess_engine``.
            rust_executable: fast-unsteady CLI path when engine="rust".
                Defaults to fast-unsteady on PATH.
            intel_libm: Optional Intel libm DLL path for the Rust child process.
                Defaults to its FAST_UNSTEADY_INTEL_LIBM environment setting.
            rust_accept_omitted_outputs: Output families (``"dss_output"``) or
                ``"family/output"`` names that an ``engine="rust"`` run may
                omit. fast-unsteady writes the results HDF and, in builds after
                0.6.0, the project DSS file; a plan that requests another output (DSS file, restart file, detailed
                output, additional HDF variables) exits 4 and lists it in its
                omitted-outputs record. Each listed output, and each family
                the engine could not check, must be named here, or the run
                fails before solving (stage ``capabilities``) or before
                publication (stage ``omitted_outputs``). Accepted omissions
                are logged and returned in
                ``execution_details["omitted_outputs"]``. Default: none.
            rust_no_dss: True passes ``--no-dss``, so that an ``engine="rust"``
                run does not write the project DSS file, and accepts the
                ``"dss_output"`` omission. The flag needs a build after 0.6.0;
                0.6.0 never writes that file and stops with "unknown flag".
                Default: False, which adds no argument.
            rust_solver: fast-unsteady ``--solver``, such as ``"mkl"``,
                ``"faer"``, ``"amg"``, ``"gpu-amg"`` or ``"gpu-amg-vram"``. The
                engine refuses a solver that its build or the plan does not
                support. This and the eleven options below require
                ``engine="rust"``. Each defaults to the engine's own default.
            rust_threads: fast-unsteady ``--threads`` for the Rust solve.
                ``num_cores`` sets only the cores of native preprocessing.
            rust_allow_unqualified_features: Feature keys, each passed as
                ``--allow-unqualified-feature``. The results of such a run are
                unqualified.
            rust_write_reference_output: Set the engine's
                ``FAST_UNSTEADY_WRITE_REFERENCE_OUTPUT`` to 1 or 0. With True,
                reference line and point series that the engine writes need no
                entry in ``rust_accept_omitted_outputs``; the run fails if it
                does not write them. None keeps the environment's setting, or
                else the engine's default, which is 1 from version 0.6.
            rust_extra_args: Further arguments, passed to ``fast-unsteady
                solve`` unchanged, such as ``["--physics", "auto"]``.
            rust_linear_solver: fast-unsteady ``--linear-solver``, ``"auto"``
                or ``"direct"``. This and the five options below need an engine
                build with the flag; other builds stop with "unknown flag".
            rust_output_profile: fast-unsteady ``--output-profile``:
                ``"full"``, ``"envelope-only"`` (summary extrema only),
                ``"fim-slim"`` (mapping geometry and the series for flood maps)
                or ``"fim-slim-full-geom"``. All but ``"full"`` need a 2D-only
                plan and a separate ``dest_folder``.
            rust_slim_deflate_level: ``--slim-deflate-level``, 0 to 9, for the
                compact profiles.
            rust_shared_geometry: ``--shared-geometry``, an existing geometry
                HDF of the same mesh that an ``"envelope-only"`` or
                ``"fim-slim"`` result links to instead of holding a copy. The
                link stores the absolute path, and nothing checks the mesh.
                It must be outside ``dest_folder``, which the run clears.
            rust_mesh_cache: ``--mesh-cache``, a folder for prepared mesh
                tables that later runs reuse.
            rust_stage_dir: ``--stage-dir``, a local folder where the engine
                writes the result before it copies it to a slower destination.
            rust_follow_ras_exactly: True asks fast-unsteady to accept unconverged
                2D steps as HEC-RAS does. By default 0.7.0 retries them with
                smaller steps. Only builds advertising the switch receive it.
                Version 0.6.0 already accepts these steps without a switch.
            rust_qualified_only: True refuses a plan that uses a feature not
                qualified against HEC-RAS, unless
                ``rust_allow_unqualified_features`` names it
                (``--qualified-only``). Without it, builds after 0.6.0 run a
                plan with features that nobody has compared, and
                ``execution_details["run_with_warning"]`` lists them. Version
                0.6.0 has no such flag and always refuses them. Every
                unqualified feature of a run is in
                ``execution_details["unqualified_features_used"]``.
            acknowledge_bridge_reprocess: Explicitly acknowledge the HEC-RAS
                7.0.2 notice that the geometry preprocessor will be rerun to
                create the internal bridge curves (default False), as in
                ``RasPreprocess.preprocess_plan``. The launch watchdog answers
                that exact dialog with its OK button, and
                ``execution_details["bridge_reprocess_acknowledgement"]``
                records whether the notice appeared and was acknowledged.
                Without this flag the watchdog still dismisses the notice like
                any other owned dialog, but records no acknowledgement.
                Requires ``dialog_watchdog=True``. It does not override the
                ``LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE`` refusal in a
                non-interactive Windows session. ``engine="rust"`` already
                acknowledges the notice whenever ``dialog_watchdog=True`` and
                does not write this record.

        Returns:
            ComputeResult: Result object with ``success`` bool and ``results_df_row`` (pd.Series or None).
                Backward compatible with bool: ``if RasCmdr.compute_plan("01"):`` still works.
                Access execution metrics via ``result.results_df_row`` (e.g., runtime, volume accounting).
                ``results_df_row`` is None when dest_folder is used, execution fails, or extraction errors.
                With the native engine, when skip_existing=True and results exist,
                returns ComputeResult(success=True).
                ``completion_verified`` is None unless ``verify=True``.
                ``execution_details`` is always JSON-safe and distinguishes
                selected executable identity, calculation attempts, launcher
                PID/create-time identity, solver quiescence, and result-family
                finalization, including exact preparation and finalization
                cleanup records. In those records, ``result_format`` names the
                family targeted for deletion. Calculated success requires
                every terminal gate. For modern runs, ``completion_evidence``
                records the plan-HDF completion check; a run that fails it
                has ``failure_stage`` ``"result_completion"``, and
                ``ComputeResult.failure_reason`` states the cause.

        Raises:
            RuntimeError: If ``require_dialog_watchdog=True`` and no watchdog can run.
            TypeError: If ``disable_omp_affinity`` is not a bool.
            ValueError: If ``acknowledge_bridge_reprocess`` is not a bool or is
                combined with ``dialog_watchdog=False``; if ``max_runtime`` is not a positive finite number
                within the Windows subprocess-wait range, or ``None``; if
                ``preprocess_engine`` is not ``"native"``, ``"rust"`` or
                ``"auto"``; or if ``force_geompre=True`` is combined with a
                non-native ``preprocess_engine``.

        Other setup, launch, verification, and filesystem failures after
        runtime validation return ``ComputeResult(success=False)`` with
        structured ``execution_details``.

        Examples:
            # Run a plan in the original project folder
            RasCmdr.compute_plan("01")

            # Run a plan in a separate folder
            RasCmdr.compute_plan("01", dest_folder="computation_folder")

            # Run a plan with a specific number of cores
            RasCmdr.compute_plan("01", num_cores=4)

            # Run a plan in a specific folder, overwriting if it exists
            RasCmdr.compute_plan("01", dest_folder="computation_folder", overwrite_dest=True)

            # Skip computation if results already exist
            RasCmdr.compute_plan("01", skip_existing=True)

            # Run with verification of successful completion
            RasCmdr.compute_plan("01", verify=True)

            # Run with real-time progress monitoring
            from ras_commander.callbacks import ConsoleCallback
            callback = ConsoleCallback()
            RasCmdr.compute_plan("01", stream_callback=callback)

            # Run with recommended HDF write parameters
            RasCmdr.compute_plan("01", use_optimal_hdf_settings=True)

            # Run a plan in a specific folder with multiple options
            RasCmdr.compute_plan(
                "01",
                dest_folder="computation_folder",
                num_cores=2,
                clear_geompre=True,
                overwrite_dest=True,
                verify=True
            )

        Notes:
            - For executing multiple plans, consider using compute_parallel() or compute_test_mode().
            - Setting num_cores appropriately is important for performance:
                * 1-2 cores: Highest efficiency per core, good for small models
                * 3-8 cores: Good balance for most models
                * >8 cores: May have diminishing returns due to overhead
            - This function updates the RAS object's dataframes (plan_df, geom_df, etc.) after execution.
            - When skip_existing=True with dest_folder, the check happens AFTER copying to destination.
            - A run with dest_folder leases that folder from before it is cleared until the run
                ends. If another RAS Commander run uses the folder, for any project, nothing is
                deleted and the result is a failure with
                ``failure_stage="destination_lease"``. Runs in other folders are independent.
            - Verification is version-aware: modern plans inspect HDF completion;
                legacy plans require a fresh ``.O##`` and inspect available stored
                messages for errors.
            - Execution failures are returned as
                ``ComputeResult(success=False)`` with structured failure evidence.
                A fresh ``<project>.p##.data_errors.txt`` written by the run
                (HEC-RAS rejected the model data) fails the run regardless of
                ``verify``; its entries are in ``execution_details["data_errors"]``
                and ``failure_detail``. After a zero exit it is checked before
                the plan HDF completion evidence, so the run is reported once,
                with ``failure_stage="hec_ras_data_errors"``. With
                ``verify=False``, a zero exit that writes no result file fails
                with ``failure_stage="result_missing"``. Both report
                ``on_exec_complete(..., False, ...)``.
            - On Windows, when the dialog watchdog sees a HEC-RAS error form
                that blocks the run, the plan is cancelled with
                ``failure_type="RasBlockingDialogError"`` and the form text in
                ``execution_details["blocking_dialogs"]``. Without pywin32 the
                watchdog cannot run: each launch logs a warning and such a form
                blocks until ``max_runtime``, or indefinitely without one. Pass
                ``require_dialog_watchdog=True`` to refuse the launch instead.
            - ``execution_details["dialog_watchdog"]`` records whether the
                watchdog was ``requested``, whether it was ``active`` at launch,
                and the ``reason`` when it was not. It is ``None`` when no
                launch was reached.
            - Actual runs permanently remove the opposing result family and
                stale compute-message sidecars before launch, then remove any
                opposing result recreated by HEC-RAS after completion. Skipped
                runs do not mutate execution artifacts.
            - Exact-plan cancellation and final evidence collection happen
                after the engine deadline when necessary, so wall-clock return
                time can exceed ``max_runtime`` while ras-commander proves a
                safe terminal state.
            - Unpatched HEC-RAS 7.0.2 and later temporarily receives a project declaration containing
                only this plan because its launcher runs every listed plan.
                The original project is restored after owned processes stop.
                An unproved stop retains the single-plan file and original
                backup; inspect ``execution_details["single_plan_project"]``.
                An exact recognized local CLI patch bypasses this transaction;
                see the single-plan execution guide for its SHA-256 and scope.

        HEC-RAS 7.0.x reference-line connectivity:
            When a HEC-RAS 7.0.1 or 7.0.2 plan computation imports new or
            changed 2D reference lines (including 6.x reference-line tables
            upgraded during the run), HEC-RAS can write
            ``Geometry/Reference Lines/Internal Cells`` without
            ``Internal Faces`` (observed for projects on a mapped network
            drive). The unsteady solver then stops in
            ``READ_UN_HDF_REF_PROF2`` before the first time step. When a
            quiescent native run fails with that compute message and the
            7.x-written geometry HDF lacks the dataset, ``compute_plan``
            requests HEC-RAS's own geometry completion
            (``RasProcess.compute_geometry``) on that geometry HDF, confirms
            that ``Internal Faces`` now exists, and relaunches the plan once
            in the same folder. On a mapped network drive HEC-RAS 7.0.2 can
            instead fail to create the geometry HDF at all (``H5Fcreate``
            ``Permission denied`` in the captured console output) and stop
            with the same message. When the geometry text has 2D reference
            lines and that diagnostic names the plan's geometry HDF,
            ``compute_plan`` relaunches once so HEC-RAS creates the file. In
            both forms the geometry HDF must afterwards hold
            ``Internal Faces``. If recovery fails, the result is a failure
            whose ``failure_detail`` gives platform-specific guidance.
            Under Wine with 7.0.2, recovery uses the isolated RAS Mapper
            worker and verifies each 2D line before replacing the working
            geometry HDF. ``execution_details["reference_line_connectivity"]``
            records the failure form, the first failure, the native
            completion report, and the relaunch. ``stream_callback`` receives the
            events of both launches. Native completion is skipped while
            another plan that uses the same geometry may be running. A
            ``max_runtime`` budget spans both launches: the first launch's
            execution and the recovery count against it, and the relaunch
            receives only what remains (no relaunch once it is spent).

            Land-cover association: HEC-RAS can rebuild a deleted geometry
            HDF without ``Land Cover Filename``, so Manning's n falls back to
            the 2D flow area defaults. ``compute_plan`` records the
            association before launch (from the geometry HDF, or from the
            ``.rasmap`` land-cover layers when the geometry HDF is missing)
            and logs a warning when the run leaves none.
            ``execution_details["landcover_association"]`` records the check;
            the result's ``success`` is unchanged.
        """
        attempt_kwargs = dict(
            dest_folder=dest_folder,
            ras_object=ras_object,
            clear_geompre=clear_geompre,
            force_geompre=force_geompre,
            force_rerun=force_rerun,
            num_cores=num_cores,
            overwrite_dest=overwrite_dest,
            skip_existing=skip_existing,
            verify=verify,
            stream_callback=stream_callback,
            use_optimal_hdf_settings=use_optimal_hdf_settings,
            hdf_settings_profile=hdf_settings_profile,
            hdf_additional_variables=hdf_additional_variables,
            hdf_output_variables=hdf_output_variables,
            hdf_output_options=hdf_output_options,
            hdf_output_profile=hdf_output_profile,
            dialog_watchdog=dialog_watchdog,
            require_dialog_watchdog=require_dialog_watchdog,
            max_runtime=max_runtime,
            disable_omp_affinity=disable_omp_affinity,
            preprocess_engine=preprocess_engine,
            rust_engine_path=rust_engine_path,
            engine=engine,
            rust_executable=rust_executable,
            intel_libm=intel_libm,
            rust_accept_omitted_outputs=rust_accept_omitted_outputs,
            rust_no_dss=rust_no_dss,
            rust_solver=rust_solver,
            rust_threads=rust_threads,
            rust_allow_unqualified_features=rust_allow_unqualified_features,
            rust_write_reference_output=rust_write_reference_output,
            rust_extra_args=rust_extra_args,
            rust_linear_solver=rust_linear_solver,
            rust_output_profile=rust_output_profile,
            rust_slim_deflate_level=rust_slim_deflate_level,
            rust_shared_geometry=rust_shared_geometry,
            rust_mesh_cache=rust_mesh_cache,
            rust_stage_dir=rust_stage_dir,
            rust_qualified_only=rust_qualified_only,
            rust_follow_ras_exactly=rust_follow_ras_exactly,
            acknowledge_bridge_reprocess=acknowledge_bridge_reprocess,
        )
        # The attempt leases a separate destination before clearing it. The
        # lease also covers the relaunch, which runs in that folder.
        with DestinationLease("RasCmdr.compute_plan") as destination_lease:
            attempt_kwargs["destination_lease"] = destination_lease
            native_plans = []
            attempt_kwargs["native_plans"] = native_plans
            result = RasCmdr._compute_plan_attempt(plan_number, **attempt_kwargs)
            if (
                not result.success
                and engine == "native"
                and str(preprocess_engine).strip().lower() == "native"
            ):
                result = RasCmdr._retry_after_reference_line_completion(
                    result,
                    ras_object=ras_object,
                    dest_folder=dest_folder,
                    attempt_kwargs=attempt_kwargs,
                )
            # A successful relaunch can still fail geometry readback. Only
            # the final result supersedes an earlier Rust run.
            if result.success and native_plans:
                from .RasFastUnsteady import _set_plan_tag

                plan, number, project = native_plans[-1]
                _set_plan_tag(plan, number, project, None)
            return result

    @staticmethod
    def _retry_after_reference_line_completion(
        result: 'ComputeResult',
        ras_object,
        dest_folder,
        attempt_kwargs: Dict[str, Any],
    ) -> 'ComputeResult':
        """Recover the HEC-RAS 7.0.x reference-line geometry failure and relaunch once.

        Acts only on a quiescent native run whose compute messages report
        ``READ_UN_HDF_REF_PROF2``, in one of two observed forms:

        ``internal_faces_missing``
            The HEC-RAS 7.x geometry HDF has 2D reference lines without
            ``Internal Faces``. HEC-RAS's own geometry completion
            (``RasProcess.compute_geometry``) writes the dataset, then the
            plan is relaunched once.
        ``geometry_hdf_not_created``
            The geometry HDF does not exist, or is still listed in a
            delete-pending state that cannot be opened, the plan HDF was
            written by HEC-RAS 7.x, the geometry text assigns reference lines
            to a 2D area, and the captured console output shows HEC-RAS's
            ``H5Fcreate`` failure for exactly that geometry HDF (observed as
            ``Permission denied`` on a mapped network drive). Native
            completion needs an existing file, so after the delete-pending
            file clears (up to 30 s) the plan is relaunched once and HEC-RAS
            creates the geometry HDF itself.

        After the relaunch the geometry HDF must exist with reference-line
        ``Internal Faces``. If completion or the relaunch fails, the result
        includes platform-specific guidance in its failure detail. Other
        failures retain their original diagnostics.
        """
        from .geom import _reference_line_connectivity as _rlc

        # Recovery time, including the inspection below, counts against the
        # caller's max_runtime budget.
        recovery_started = time.monotonic()
        details = dict(result.execution_details or {})
        launch = details.get("launch_details")
        if (
            details.get("calculation_attempted") is not True
            or details.get("solver_quiescence_confirmed") is not True
            or details.get("runtime_timed_out") is True
            or not isinstance(launch, dict)
            or not launch.get("project_path")
            or not launch.get("plan_path")
        ):
            return result
        create_failure = None
        try:
            project_path = Path(launch["project_path"])
            plan_path = Path(launch["plan_path"])
            plan_number = RasUtils.normalize_ras_number(
                launch.get("plan_number") or plan_path.suffix[2:]
            )
            geom_number = RasCmdr._plan_geometry_number(plan_path)
            if geom_number is None:
                logger.debug("Reference-line recovery skipped: plan names no geometry")
                return result
            stem = project_path.stem
            geom_hdf = project_path.with_name(f"{stem}.g{geom_number}.hdf")
            skip_reason = None
            connectivity_incomplete = (details.get("completion_evidence") or {}).get(
                "failure_reason"
            ) == "reference_line_connectivity_incomplete"
            if not connectivity_incomplete and not _rlc.compute_messages_report_failure(
                project_path.parent, stem, plan_number
            ):
                skip_reason = f"no {_rlc.SOLVER_FAILURE_SIGNATURE} compute message"
            elif _rlc.geometry_hdf_state(geom_hdf) == "present":
                status = _rlc.reference_line_connectivity(geom_hdf)
                needs_completion = status["needs_native_completion"]
                source = ras_object if ras_object is not None else ras
                if _rlc.uses_guarded_wine_completion(getattr(source, "ras_exe_path", None)):
                    needs_completion = bool(_rlc.wine_reference_line_errors(
                        geom_hdf, geom_hdf.with_suffix("")
                    ))
                if not (needs_completion and _rlc.is_hec_ras_7_file(status)):
                    skip_reason = (
                        f"{geom_hdf.name} needs no completion or is not a 7.x file"
                    )
                failure_form = "internal_faces_missing"
            else:
                plan_hdf = project_path.with_name(f"{stem}.p{plan_number}.hdf")
                plan_version = _rlc.hdf_file_version(plan_hdf)
                failure_form = "geometry_hdf_not_created"
                if not _rlc.is_hec_ras_7_file({"file_version": plan_version}):
                    skip_reason = f"{plan_hdf.name} version {plan_version!r} is not 7.x"
                elif not _rlc.geometry_text_has_2d_reference_lines(
                    project_path.with_name(f"{stem}.g{geom_number}")
                ):
                    skip_reason = "geometry text has no 2D reference lines"
                else:
                    create_failure = _rlc.geometry_hdf_create_failure(
                        project_path.parent / f"_compute_p{plan_number}.log", geom_hdf
                    )
                    if create_failure is None:
                        skip_reason = (
                            f"{geom_hdf.name} is absent without an H5Fcreate "
                            "failure for it in the console output"
                        )
            if skip_reason is not None:
                logger.debug("Reference-line recovery skipped: %s", skip_reason)
                return result
        except Exception as inspect_error:
            logger.debug(
                "Reference-line connectivity check skipped: %s", inspect_error
            )
            return result

        source_ras = ras_object if ras_object is not None else ras
        if dest_folder is None:
            compute_ras = source_ras
        else:
            compute_ras = RasPrj()
            compute_ras.initialize(
                project_path.parent,
                source_ras.ras_exe_path,
                **_copied_prj_init_kwargs(project_path.parent, source_ras.prj_file),
            )
            _inherit_ras_version(compute_ras, source_ras)
        record: Dict[str, Any] = {
            "failure_form": failure_form,
            "first_attempt": {
                key: details.get(key)
                for key in ("failure_stage", "failure_type", "failure_detail")
            },
            "solver_signature": None if connectivity_incomplete else _rlc.SOLVER_FAILURE_SIGNATURE,
            "completion_evidence_triggered": connectivity_incomplete,
            "relaunched": False,
        }

        def _guided_failure(base_result, base_details, first_attempt):
            guidance = (
                _rlc.WINE_GUIDANCE
                if _rlc.uses_guarded_wine_completion(getattr(compute_ras, "ras_exe_path", None))
                else _rlc.LOCAL_NTFS_GUIDANCE
            )
            record["guidance"] = guidance
            base_details = dict(base_details)
            detail = base_details.get("failure_detail")
            base_details["failure_detail"] = (
                f"{detail}. {guidance}"
                if detail
                else guidance
            )
            base_details["reference_line_connectivity"] = record
            logger.error(
                "Plan %s: reference-line geometry recovery failed (%s). %s",
                plan_number,
                failure_form,
                guidance,
            )
            keep_row = first_attempt or dest_folder is None
            return ComputeResult(
                success=False,
                results_df_row=base_result.results_df_row if keep_row else None,
                completion_verified=base_result.completion_verified,
                execution_details=base_details,
            )

        def _stopped(reason_key, message):
            # Recovery stopped for a reason unrelated to the drive: return the
            # first failure, with the reason recorded and no relaunch.
            record[reason_key] = message
            stopped_details = dict(details)
            stopped_details["reference_line_connectivity"] = record
            logger.warning(
                "Plan %s: reference-line recovery not attempted: %s",
                plan_number,
                message,
            )
            return ComputeResult(
                success=False,
                results_df_row=result.results_df_row,
                completion_verified=result.completion_verified,
                execution_details=stopped_details,
            )

        # The caller-wide max_runtime budget spans both launches. The first
        # attempt's deadline-governed execution and all recovery work (from
        # the start of this method) count; each attempt's preparation and
        # terminal cleanup stay excluded as documented.
        max_runtime_seconds = RasCmdr._normalize_max_runtime(
            attempt_kwargs.get("max_runtime")
        )
        started = details.get("execution_started_monotonic")
        ended = details.get("execution_ended_monotonic")
        first_execution_seconds = (
            max(0.0, float(ended) - float(started))
            if started is not None and ended is not None
            else 0.0
        )

        def _budget_left() -> Optional[float]:
            if max_runtime_seconds is None:
                return None
            return (
                max_runtime_seconds
                - first_execution_seconds
                - (time.monotonic() - recovery_started)
            )

        def _budget_exhausted() -> bool:
            left = _budget_left()
            if left is None or left > 0:
                return False
            record["runtime_budget_exhausted"] = True
            return True

        if failure_form == "internal_faces_missing":
            from ._geometry_exclusion import (
                GeometryExclusionHeldError,
                GeometryExclusionUnavailableError,
                acquire_launch_gate,
            )
            from .geom._preprocess_engine import (
                GeometryInUseError,
                ensure_geometry_not_in_use,
            )

            # CompleteGeometry rewrites the geometry HDF in place; never do
            # that while another plan that uses this geometry may be running.
            # The geometry's exclusion is held from the check through the
            # rewrite; the relaunch below takes it again.
            gate = None
            try:
                gate = acquire_launch_gate(
                    project_path.parent,
                    stem,
                    geom_number,
                    owner="RasCmdr.compute_plan",
                    purpose=f"reference-line completion for plan {plan_number}",
                    wait=_budget_left(),
                )
                ensure_geometry_not_in_use(compute_ras, geom_number, plan_number)
                if _budget_exhausted():
                    return _stopped(
                        "runtime_budget_message",
                        f"max_runtime={max_runtime_seconds} s was used by the first launch",
                    )
                logger.warning(
                    "Plan %s has incomplete 2D reference-line connectivity in %s. "
                    "Requesting native geometry completion before relaunching once.",
                    plan_number,
                    geom_hdf.name,
                )
                left = _budget_left()
                completion_timeout = (
                    None if left is None else max(1, int(left))
                )
                completion = _rlc.complete_reference_line_connectivity(
                    geom_hdf, ras_object=compute_ras, timeout=completion_timeout
                )
            except (
                GeometryInUseError,
                GeometryExclusionHeldError,
                GeometryExclusionUnavailableError,
            ) as in_use_error:
                return _stopped("geometry_in_use", str(in_use_error))
            finally:
                if gate is not None:
                    gate.release()
            record["native_completion"] = completion
            if not completion["success"]:
                return _guided_failure(result, details, True)
        else:
            logger.warning(
                "Plan %s stopped in %s: HEC-RAS 7.x could not create %s (%s). "
                "Relaunching once so HEC-RAS creates the geometry HDF.",
                plan_number,
                _rlc.SOLVER_FAILURE_SIGNATURE,
                geom_hdf.name,
                create_failure,
            )
            record["geometry_hdf_create_failure"] = create_failure
            # A delete-pending geometry HDF on a network share must clear
            # before HEC-RAS can create the file again.
            left = _budget_left()
            record["geometry_hdf_state_before_relaunch"] = (
                _rlc.wait_for_geometry_hdf_release(
                    geom_hdf,
                    timeout=30.0 if left is None else max(0.0, min(30.0, left)),
                )
            )
            record["native_completion"] = {
                "attempted": False,
                "reason": (
                    "geometry HDF absent; RasProcess CompleteGeometry needs an "
                    "existing file, and HEC-RAS creates it on relaunch"
                ),
            }

        retry_kwargs = dict(attempt_kwargs)
        retry_kwargs.update(
            dest_folder=None,
            ras_object=compute_ras,
            clear_geompre=False,
            force_geompre=False,
            force_rerun=True,
            overwrite_dest=False,
            skip_existing=False,
        )
        if _budget_exhausted():
            return _stopped(
                "runtime_budget_message",
                f"max_runtime={max_runtime_seconds} s was used before the relaunch",
            )
        left = _budget_left()
        if left is not None:
            # The relaunch gets only what remains of the caller's budget.
            retry_kwargs["max_runtime"] = left
            record["relaunch_max_runtime_seconds"] = left
        retried = RasCmdr._compute_plan_attempt(plan_number, **retry_kwargs)
        record["relaunched"] = True
        record["relaunch_success"] = bool(retried.success)
        try:
            after = (
                _rlc.reference_line_connectivity(geom_hdf)
                if _rlc.geometry_hdf_state(geom_hdf) == "present"
                else None
            )
        except Exception as readback_error:
            # Diagnostics must never discard the relaunch's own outcome.
            after = None
            record["geometry_readback_error"] = (
                f"{type(readback_error).__name__}: {readback_error}"
            )
        record["geometry_after_relaunch"] = after
        record["geometry_verified"] = bool(after and after["has_internal_faces"])
        if record["geometry_verified"] and _rlc.uses_guarded_wine_completion(
            getattr(compute_ras, "ras_exe_path", None)
        ):
            try:
                errors_after = _rlc.wine_reference_line_errors(
                    geom_hdf, geom_hdf.with_suffix("")
                )
            except (OSError, ValueError, TypeError) as exc:
                errors_after = [str(exc)]
            record["geometry_verified"] = not errors_after
            record["reference_line_validation_errors"] = errors_after
        retried_details = dict(retried.execution_details or {})
        if not (retried.success and record["geometry_verified"]):
            return _guided_failure(retried, retried_details, False)
        retried_details["reference_line_connectivity"] = record
        return ComputeResult(
            success=retried.success,
            # With dest_folder, results_df rows describe the copy, not the
            # caller's project, exactly as for a single attempt.
            results_df_row=retried.results_df_row if dest_folder is None else None,
            completion_verified=retried.completion_verified,
            execution_details=retried_details,
        )

    @staticmethod
    def _plan_geometry_number(plan_path: Path) -> Optional[str]:
        """Return the two-digit geometry number named by a plan file."""
        try:
            text = Path(plan_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("Geom File="):
                value = line.split("=", 1)[1].strip()
                if value[:1].lower() == "g" and value[1:].isdigit():
                    return value[1:].zfill(2)
                return None
        return None

    @staticmethod
    def _bridge_reprocess_record(watchdog) -> Dict[str, Any]:
        """Return the JSON-safe bridge-reprocess acknowledgement of one launch."""
        dialogs = [
            {
                "pid": record.pid,
                "process_name": record.process_name,
                "title": record.title,
                "body": record.body,
                "button": record.button,
            }
            for record in (watchdog.dismissed if watchdog is not None else ())
            if record.acknowledged
        ]
        return {
            "requested": True,
            "watchdog_active": watchdog is not None,
            "acknowledged": bool(dialogs),
            "dialogs": dialogs,
        }

    @staticmethod
    @log_call
    def compute_ensemble_rust(
        bundles: Union[Mapping[str, Union[str, Path]], Sequence[Union[str, Path]]],
        output_folder: Union[str, Path],
        *,
        rust_executable: Optional[Union[str, Path]] = None,
        intel_libm: Optional[Union[str, Path]] = None,
        rust_solver: Optional[str] = None,
        rust_threads: Optional[int] = None,
        rust_allow_unqualified_features: Optional[Sequence[str]] = None,
        rust_write_reference_output: Optional[bool] = None,
        rust_accept_omitted_outputs: Optional[Iterable[str]] = None,
        rust_extra_args: Optional[Sequence[str]] = None,
        warmup_fork: Optional[bool] = None,
        cluster_storms: bool = False,
        envelope_only: bool = False,
        check_bundles: bool = True,
        max_runtime: Optional[float] = None,
        rust_linear_solver: str | None = None,
        rust_output_profile: str | None = None,
        rust_slim_deflate_level: int | None = None,
        rust_shared_geometry: str | Path | None = None,
        rust_mesh_cache: str | Path | None = None,
        rust_stage_dir: str | Path | None = None,
        rust_qualified_only: bool | None = None,
        rust_follow_ras_exactly: bool = False,
        campaign_pack: str | Path | None = None,
        writer_threads: int | None = None,
    ) -> 'RustEnsembleResult':
        """Solve several preprocessed plans on one mesh with fast-unsteady.

        EXPERIMENTAL. Calls ``RasFastUnsteady.solve_ensemble``, which documents
        the arguments and the result; the ``rust_`` options have the meaning
        they have in :meth:`compute_plan`. ``bundles`` are pre-solve plan HDFs,
        by plan name or in order. Save each one with
        ``RasFastUnsteady.save_bundle`` before preprocessing the next plan:
        plans of one geometry share a sidecar file name.

        Example:
            ```python
            bundles = {}
            for plan in ["01", "02", "03"]:
                prepared = RasPreprocess.preprocess_plan(plan, ras_object=project)
                bundles[plan] = RasFastUnsteady.save_bundle(
                    prepared, f"runs/bundles/{plan}"
                )
            # Native preprocessing turns on Write Detailed in the plan file.
            sweep = RasCmdr.compute_ensemble_rust(
                bundles, "runs/sweep", rust_accept_omitted_outputs=["write_detailed"]
            )
            for plan, ok in sweep.items():
                print(plan, ok, sweep.execution_details_by_plan[plan]["result_hdf"])
            ```
        """
        from .RasFastUnsteady import RasFastUnsteady

        return RasFastUnsteady.solve_ensemble(
            bundles,
            output_folder,
            executable=rust_executable,
            intel_libm=intel_libm,
            solver=rust_solver,
            threads=rust_threads,
            allow_unqualified_features=rust_allow_unqualified_features,
            write_reference_output=rust_write_reference_output,
            accept_omitted_outputs=rust_accept_omitted_outputs,
            extra_args=rust_extra_args,
            warmup_fork=warmup_fork,
            cluster_storms=cluster_storms,
            envelope_only=envelope_only,
            check_bundles=check_bundles,
            max_runtime=max_runtime,
            linear_solver=rust_linear_solver,
            output_profile=rust_output_profile,
            slim_deflate_level=rust_slim_deflate_level,
            shared_geometry=rust_shared_geometry,
            mesh_cache=rust_mesh_cache,
            stage_dir=rust_stage_dir,
            qualified_only=rust_qualified_only,
            follow_ras_exactly=rust_follow_ras_exactly,
            campaign_pack=campaign_pack,
            writer_threads=writer_threads,
        )

    @staticmethod
    def _compute_plan_attempt(
        plan_number: Union[str, Number, Path],
        dest_folder=None,
        ras_object=None,
        clear_geompre=False,
        force_geompre: bool = False,
        force_rerun: bool = False,
        num_cores=None,
        overwrite_dest=False,
        skip_existing: bool = False,
        verify: bool = False,
        stream_callback: Optional[Callable] = None,
        use_optimal_hdf_settings: bool = False,
        hdf_settings_profile: str = "balanced",
        hdf_additional_variables: Optional[List[str]] = None,
        hdf_output_variables: Optional[List[str]] = None,
        hdf_output_options: Optional[Dict[str, Any]] = None,
        hdf_output_profile: Optional[str] = None,
        dialog_watchdog: bool = True,
        max_runtime: Optional[float] = None,
        disable_omp_affinity: bool = False,
        preprocess_engine: str = "native",
        rust_engine_path: Optional[Union[str, Path]] = None,
        *,
        require_dialog_watchdog: bool = False,
        engine: str = "native",
        rust_executable: str | Path | None = None,
        intel_libm: str | Path | None = None,
        rust_accept_omitted_outputs: Optional[Iterable[str]] = None,
        rust_no_dss: bool = False,
        rust_solver: Optional[str] = None,
        rust_threads: Optional[int] = None,
        rust_allow_unqualified_features: Optional[Sequence[str]] = None,
        rust_write_reference_output: Optional[bool] = None,
        rust_extra_args: Optional[Sequence[str]] = None,
        rust_linear_solver: str | None = None,
        rust_output_profile: str | None = None,
        rust_slim_deflate_level: int | None = None,
        rust_shared_geometry: str | Path | None = None,
        rust_mesh_cache: str | Path | None = None,
        rust_stage_dir: str | Path | None = None,
        rust_qualified_only: bool | None = None,
        rust_follow_ras_exactly: bool = False,
        acknowledge_bridge_reprocess: bool = False,
        destination_lease: DestinationLease,
        native_plans: list[tuple[Path, str, RasPrj]],
    ) -> 'ComputeResult':
        """Run one plan execution attempt. ``compute_plan`` documents the arguments.

        ``destination_lease`` receives the lease on ``dest_folder``; the caller
        releases it.
        """
        if type(disable_omp_affinity) is not bool:
            raise TypeError("disable_omp_affinity must be a bool")
        if not isinstance(acknowledge_bridge_reprocess, bool):
            raise ValueError("acknowledge_bridge_reprocess must be a bool")
        if acknowledge_bridge_reprocess and not dialog_watchdog:
            raise ValueError(
                "acknowledge_bridge_reprocess=True requires dialog_watchdog=True: "
                "the bridge-reprocess notice is answered by the launch dialog "
                "watchdog"
            )
        from .geom._preprocess_engine import normalize_engine as _normalize_preprocess_engine
        preprocess_engine = _normalize_preprocess_engine(preprocess_engine, "preprocess_engine")
        if force_geompre and preprocess_engine != "native":
            raise ValueError(
                "force_geompre=True requests native geometry processing; it cannot be "
                f"combined with preprocess_engine={preprocess_engine!r}"
            )
        from .fast_hdf import close_sessions
        close_sessions()
        max_runtime_seconds = RasCmdr._normalize_max_runtime(max_runtime)
        if engine == "rust":
            from .RasFastUnsteady import RasFastUnsteady

            unsupported = {
                "clear_geompre": clear_geompre,
                "force_geompre": force_geompre,
                "skip_existing": skip_existing,
                "stream_callback": stream_callback is not None,
                "use_optimal_hdf_settings": use_optimal_hdf_settings,
                "hdf_additional_variables": hdf_additional_variables is not None,
                "hdf_output_variables": hdf_output_variables is not None,
                "hdf_output_options": hdf_output_options is not None,
                "hdf_output_profile": hdf_output_profile is not None,
                "disable_omp_affinity": disable_omp_affinity,
                # fast-unsteady runs native geometry preprocessing.
                "preprocess_engine": preprocess_engine != "native",
                "rust_engine_path": rust_engine_path is not None,
            }
            requested = [name for name, selected in unsupported.items() if selected]
            if requested:
                raise ValueError("The Rust engine does not accept: " + ", ".join(requested))
            return RasFastUnsteady._compute(
                plan_number, ras_object if ras_object is not None else ras, dest_folder,
                executable=rust_executable, intel_libm=intel_libm, num_cores=num_cores,
                overwrite_dest=overwrite_dest, verify=verify,
                max_runtime=max_runtime_seconds, dialog_watchdog=dialog_watchdog,
                require_dialog_watchdog=require_dialog_watchdog,
                accept_omitted_outputs=rust_accept_omitted_outputs,
                no_dss=rust_no_dss,
                solver=rust_solver,
                threads=rust_threads,
                allow_unqualified_features=rust_allow_unqualified_features,
                write_reference_output=rust_write_reference_output,
                extra_args=rust_extra_args,
                linear_solver=rust_linear_solver,
                output_profile=rust_output_profile,
                slim_deflate_level=rust_slim_deflate_level,
                shared_geometry=rust_shared_geometry,
                mesh_cache=rust_mesh_cache,
                stage_dir=rust_stage_dir,
                qualified_only=rust_qualified_only,
                follow_ras_exactly=rust_follow_ras_exactly,
            )
        if engine != "native":
            raise ValueError('engine must be "native" or "rust"')
        rust_only = {
            "rust_executable": rust_executable,
            "intel_libm": intel_libm,
            "rust_accept_omitted_outputs": rust_accept_omitted_outputs,
            "rust_no_dss": rust_no_dss or None,
            "rust_solver": rust_solver,
            "rust_threads": rust_threads,
            "rust_allow_unqualified_features": rust_allow_unqualified_features,
            "rust_write_reference_output": rust_write_reference_output,
            "rust_extra_args": rust_extra_args,
            "rust_linear_solver": rust_linear_solver,
            "rust_output_profile": rust_output_profile,
            "rust_slim_deflate_level": rust_slim_deflate_level,
            "rust_shared_geometry": rust_shared_geometry,
            "rust_mesh_cache": rust_mesh_cache,
            "rust_stage_dir": rust_stage_dir,
            "rust_qualified_only": rust_qualified_only,
            "rust_follow_ras_exactly": rust_follow_ras_exactly or None,
        }
        requested = [name for name, value in rust_only.items() if value is not None]
        if requested:
            raise ValueError(
                'These options require engine="rust": ' + ", ".join(requested)
            )
        _require_process_supervision("RasCmdr.compute_plan()")
        _success = False
        _results_df_row = None
        _ras_obj = None
        _did_execute = False  # Track if we actually ran HEC-RAS (vs skip/early exit)
        _execution_quiesced = False
        _execution_result_format = None
        _result_artifacts_finalized = False
        _completion_verified: Optional[bool] = None
        _watchdog = None
        _launch_observed = False
        _post_launch_failure_handled = False
        _active_failure_stage = None
        _deadline_monotonic = None
        _prior_result_artifact_snapshot = None
        _prior_data_errors_identity = None
        _single_plan_guard = None
        _original_preprocessor_plan = None
        _original_preprocessor_plan_stat = None
        _preprocess_selection = None
        _geometry_exclusion = None
        _launch_gate = None
        _landcover_before = None

        def _check_blocking_dialogs() -> None:
            RasCmdr._raise_for_blocking_dialog(
                _watchdog, plan_number, _execution_details
            )

        def _record_async_stage(stage: str) -> None:
            nonlocal _active_failure_stage
            _active_failure_stage = stage

        _execution_details: Dict[str, Any] = {
            "execution_api": "ras_cmdr",
            "engine_kind": "executable",
            "selected_result_format": None,
            "calculation_attempted": False,
            "solver_quiescence_confirmed": None,
            "result_artifacts_finalized": False,
            "actual_engine_provenance_confirmed": False,
            "selected_executable_path": None,
            "selected_executable_sha256": None,
            "launcher_pid": None,
            "launcher_create_time": None,
            "launcher_returncode": None,
            "max_runtime_seconds": max_runtime_seconds,
            "execution_started_monotonic": None,
            "execution_ended_monotonic": None,
            "launch_details": None,
            "dialog_watchdog": None,
            "runtime_timed_out": False,
            "failure_stage": None,
            "failure_type": None,
            "failure_detail": None,
            "cancellation_details": None,
            "artifact_preparation_cleanup": None,
            "artifact_finalization_cleanup": None,
            "artifact_finalization_failure": None,
            "completion_evidence": None,
        }

        def _require_complete_hdf_result() -> Dict[str, Any]:
            """Fail the run unless the plan HDF shows that HEC-RAS finished."""
            nonlocal _active_failure_stage
            _active_failure_stage = "result_completion"
            hdf_path = Path(RasCmdr._get_hdf_path(plan_number, compute_ras))
            evidence = RasCmdr._inspect_hdf_completion_evidence(hdf_path)
            evidence["hdf_updated_by_run"] = None
            if evidence["hdf_exists"]:
                # A plan HDF that existed before launch must be new or
                # different afterwards; otherwise its completion evidence
                # belongs to an earlier run.
                evidence["hdf_updated_by_run"] = (
                    RasCmdr._result_artifact_changed_since(
                        hdf_path,
                        _prior_result_artifact_snapshot,
                    )
                )
                if (
                    evidence["hdf_updated_by_run"] is False
                    and evidence["complete"] is not False
                ):
                    evidence.update(
                        complete=False,
                        failure_reason="result_hdf_not_updated",
                        failure_detail=(
                            f"plan HDF {hdf_path.name} is unchanged since "
                            "before this run, so the run wrote no new results"
                        ),
                    )
            _execution_details["completion_evidence"] = evidence
            if evidence["complete"] is False:
                logger.error(
                    "Plan %s did not complete: %s",
                    plan_number,
                    evidence["failure_detail"],
                )
                raise IncompletePlanResultError(
                    f"Plan {plan_number} did not complete "
                    f"({evidence['failure_reason']}): "
                    f"{evidence['failure_detail']}"
                )
            return evidence

        if disable_omp_affinity:
            _execution_details["openmp_environment_overrides"] = {"KMP_AFFINITY": "disabled"}
        _compute_env = None
        _wmic_compat_dir = None
        try:
            ras_obj = ras_object if ras_object is not None else ras
            _ras_obj = ras_obj
            logger.debug(f"Using ras_object with project folder: {ras_obj.project_folder}")
            ras_obj.check_initialized()

            if RasCmdr._tcu_blocks_launch(ras_obj):
                _execution_details.update(
                    {
                        "failure_stage": "tcu_preflight",
                        "failure_type": "TcuAcceptanceRequired",
                        "failure_detail": (
                            "HEC-RAS Terms and Conditions acceptance was not "
                            "confirmed"
                        ),
                    }
                )
                return ComputeResult(
                    success=False,
                    results_df_row=None,
                    completion_verified=False if verify else None,
                    execution_details=dict(_execution_details),
                )

            if dest_folder is not None:
                dest_folder = Path(ras_obj.project_folder).parent / dest_folder if isinstance(dest_folder, str) else Path(dest_folder)

                # Identity check: compare real locations. safe_resolve()
                # keeps a mapped drive letter, so H:\Model and its UNC
                # target would compare unequal and overwrite_dest=True would
                # delete the source project.
                if RasUtils._same_location(dest_folder, ras_obj.project_folder):
                    logger.info("Destination folder matches the active project folder; executing in place.")
                    dest_folder = None
                    compute_ras = ras_obj
                    compute_prj_path = ras_obj.prj_file
                else:
                    try:
                        destination_lease.acquire(dest_folder, clearing=overwrite_dest)
                    except Exception as lease_error:
                        _execution_details.update(
                            failure_stage="destination_lease",
                            failure_type=type(lease_error).__name__,
                            failure_detail=str(lease_error),
                        )
                        raise
                    if not force_rerun and not skip_existing and not force_geompre:
                        # Refuse a run that cannot read its DSS files before the
                        # destination is touched. The copy is checked again below.
                        from .RasCurrency import RasCurrency
                        RasCurrency._are_plan_results_current_for_execution(
                            plan_number,
                            ras_obj,
                            output_format=infer_execution_result_format(ras_obj),
                            run_folder=dest_folder,
                            warn=False,
                        )
                    if dest_folder.exists():
                        if overwrite_dest:
                            if not RasUtils.remove_with_retry(dest_folder, ras_object=ras_obj):
                                raise PermissionError(f"Unable to remove destination folder: {dest_folder}")
                            logger.info("Destination folder exists; overwriting as requested: %s", dest_folder.name)
                            logger.debug(f"Overwriting destination folder: {dest_folder}")
                        elif any(dest_folder.iterdir()):
                            error_msg = f"Destination folder '{dest_folder}' exists and is not empty. Use overwrite_dest=True to overwrite."
                            logger.error(error_msg)
                            raise ValueError(error_msg)

                    dest_folder.mkdir(parents=True, exist_ok=True)
                    copy_project_folder(
                        ras_obj.project_folder, dest_folder, ras_obj.prj_file,
                        dirs_exist_ok=True,
                    )
                    logger.info("Copied project folder to destination: %s", dest_folder.name)
                    logger.debug(f"Copied project folder to destination path: {dest_folder}")

                    # Re-initialize against the copy of the SAME project. A
                    # folder search would pick an arbitrary .prj when the
                    # project folder holds several projects.
                    compute_ras = RasPrj()
                    compute_ras.initialize(
                        dest_folder,
                        ras_obj.ras_exe_path,
                        **_copied_prj_init_kwargs(
                            dest_folder, ras_obj.prj_file
                        ),
                    )
                    _inherit_ras_version(compute_ras, ras_obj)
                    compute_prj_path = compute_ras.prj_file
            if dest_folder is None:
                compute_ras = ras_obj
                compute_prj_path = ras_obj.prj_file

            # Resolve a plan in the staged project even when the caller gave a source path.
            if dest_folder is not None:
                compute_plan_path = RasPlan.get_plan_path(
                    RasUtils.normalize_ras_number(plan_number), compute_ras,
                )
            elif isinstance(plan_number, (str, Path)) and Path(plan_number).is_file():
                compute_plan_path = Path(plan_number)
            else:
                compute_plan_path = RasPlan.get_plan_path(plan_number, compute_ras)

            if not compute_prj_path or not compute_plan_path:
                logger.error(f"Could not find project file or plan file for plan {plan_number}")
                _success = False
                return ComputeResult(
                    success=False,
                    results_df_row=None,
                    completion_verified=False if verify else None,
                    execution_details=dict(_execution_details),
                )

            # Resolve the actual selected engine before making any skip or
            # cleanup decision. An unresolved version fails closed and leaves
            # both result families untouched.
            _execution_result_format = infer_execution_result_format(compute_ras)
            _execution_details["selected_result_format"] = (
                _execution_result_format
            )

            # Skip existing check - runs regardless of force_rerun (for resume capability)
            if skip_existing:
                artifact_paths = get_plan_result_artifact_paths(
                    plan_number, ras_object=compute_ras
                )
                mixed_results = (
                    artifact_paths.hdf.is_file()
                    and artifact_paths.legacy_output.is_file()
                )
                if mixed_results:
                    logger.warning(
                        "Plan %s has both HDF and legacy results; "
                        "skip_existing will rerun it with the selected HEC-RAS "
                        "version and normalize its result artifacts.",
                        plan_number,
                    )
                elif RasCmdr._verify_result(
                    plan_number,
                    compute_ras,
                    output_format=_execution_result_format,
                    check_errors=False,
                ) and RasCmdr._rust_resume_eligible(
                    plan_number,
                    compute_ras,
                    preprocess_engine,
                    _execution_result_format,
                ):
                    logger.info(
                        "Skipping plan %s: verified %s results already exist",
                        plan_number,
                        _execution_result_format,
                    )
                    _success = True
                    return ComputeResult(
                        success=True,
                        results_df_row=None,
                        completion_verified=True if verify else None,
                        execution_details=dict(_execution_details),
                    )

            # Smart skip: check file modification times (unless force_rerun or skip_existing)
            # Note: Smart skip is bypassed when skip_existing=True since that provides explicit skip logic
            # force_geompre also bypasses the skip: currency only compares
            # .p##/.g##/.u## and inflow DSS mtimes against the results HDF, so it cannot
            # see sidecar-only changes. Skipping would silently drop the native
            # reprocessing request and return success.
            if not force_rerun and not skip_existing and not force_geompre:
                from .RasCurrency import RasCurrency
                is_current, reason = (
                    RasCurrency._are_plan_results_current_for_execution(
                        plan_number,
                        compute_ras,
                        output_format=_execution_result_format,
                        source_folder=(
                            Path(ras_obj.project_folder) if dest_folder is not None else None
                        ),
                    )
                )
                if is_current:
                    logger.info(f"Skipping plan {plan_number}: {reason}")
                    _success = True
                    return ComputeResult(
                        success=True,
                        results_df_row=None,
                        completion_verified=True if verify else None,
                        execution_details=dict(_execution_details),
                    )
                else:
                    logger.debug(f"Plan {plan_number} needs execution: {reason}")

            # Another launch may have reduced the project file to its own plan.
            # Refuse here, before this run changes any file.
            try:
                ensure_project_available(compute_prj_path)
            except SinglePlanProjectError as in_use_error:
                _execution_details.update(
                    failure_stage="single_plan_project_guard",
                    failure_type=type(in_use_error).__name__,
                    failure_detail=str(in_use_error),
                )
                logger.error("Plan %s not run: %s", plan_number, in_use_error)
                raise

            if dest_folder is not None:
                from .RasCurrency import RasCurrency
                RasCurrency._warn_unreachable_staged_dss(plan_number, ras_obj, dest_folder)

            # A plan that requests legacy energy-bridge conversion makes
            # HEC-RAS 7 show a modal notice that nobody can answer in a
            # non-interactive session; refuse before any mutation or launch.
            from ._legacy_bridge_preflight import legacy_bridge_conversion_blocker
            _bridge_blocker = legacy_bridge_conversion_blocker(
                compute_plan_path,
                ras_exe=getattr(compute_ras, "ras_exe_path", None),
                acknowledge_bridge_reprocess=acknowledge_bridge_reprocess,
            )
            if _bridge_blocker:
                raise RuntimeError(_bridge_blocker)

            # Record the geometry's land-cover association before anything can
            # rebuild the geometry HDF; it is checked after the run.
            from ._landcover_association_guard import capture_for_plan
            _landcover_before = capture_for_plan(plan_number, compute_ras)

            # Plan-file execution settings are mutations. Apply them only
            # after every skip path has committed to an actual run.
            # Gate version-limited HDF labels on the engine that will run when
            # it is newer than the plan's declared Program Version.
            hdf_target_version = None
            if hdf_additional_variables or hdf_output_variables:
                hdf_target_version = RasPlan._engine_hdf_target_version(
                    compute_plan_path, getattr(compute_ras, "ras_exe_path", None)
                )
            if use_optimal_hdf_settings or hdf_output_profile:
                profile_to_apply = hdf_output_profile or hdf_settings_profile
                variables_to_apply = hdf_additional_variables or hdf_output_variables
                hdf_settings_success = RasPlan.use_optimal_hdf_settings(
                    compute_plan_path,
                    profile=profile_to_apply,
                    additional_variables=variables_to_apply,
                    ras_object=compute_ras,
                    target_ras_version=hdf_target_version,
                )
                if hdf_settings_success:
                    logger.info(
                        f"Applied '{profile_to_apply}' HDF settings profile "
                        f"to plan: {compute_plan_path.name}"
                    )
                else:
                    logger.warning(
                        f"Could not apply '{profile_to_apply}' HDF settings profile "
                        f"to plan: {compute_plan_path.name}"
                    )

            if hdf_output_options:
                hdf_options_success = RasPlan.set_hdf_output_options(
                    compute_plan_path,
                    ras_object=compute_ras,
                    **hdf_output_options
                )
                if not hdf_options_success:
                    logger.warning(f"Could not apply explicit HDF output options to {compute_plan_path.name}")

            if hdf_output_variables and not (use_optimal_hdf_settings or hdf_output_profile):
                RasPlan.set_hdf_output_variables(
                    compute_plan_path,
                    hdf_output_variables,
                    enabled=True,
                    ras_object=compute_ras,
                    target_ras_version=hdf_target_version,
                )

            # Always enable Write Detailed= 1 to ensure .computeMsgs.txt is written
            # This is critical for results_df fallback on pre-6.4 HEC-RAS versions
            BcoMonitor.enable_detailed_logging(compute_plan_path)
            logger.debug(f"Enabled Write Detailed= 1 for plan {plan_number}")

            # Enable .bco monitoring if callback provided
            bco_monitor = None
            if stream_callback:
                # Create monitor with callback wrapper
                bco_monitor = BcoMonitor(
                    project_path=Path(compute_ras.project_folder),
                    plan_number=RasUtils.normalize_ras_number(plan_number),
                    project_name=compute_ras.project_name,
                    message_callback=lambda msg: (
                        stream_callback.on_exec_message(str(plan_number), msg)
                        if hasattr(stream_callback, 'on_exec_message') else None
                    )
                )
                logger.debug(f"BcoMonitor initialized for plan {plan_number}")

            # Callback: preprocessing start
            if stream_callback and hasattr(stream_callback, 'on_prep_start'):
                stream_callback.on_prep_start(str(plan_number))

            # Experimental Rust geometry preprocessing (opt-in). It runs only
            # after every skip path has committed to an actual run, on the
            # (destination) project, before any geometry cache is cleared
            # (the ownership check must precede that mutation too) and before
            # the launch. A refusal or
            # failure in "rust" mode stops here; "auto" falls back to the
            # normal native run with the geometry untouched.
            if preprocess_engine != "native":
                from .geom import GeomPreprocessor
                from .geom._preprocess_engine import select_and_run_rust

                _active_failure_stage = "rust_preprocess"
                _rust_geom_number = GeomPreprocessor._resolve_geometry_number(
                    Path(compute_plan_path), str(plan_number), compute_ras,
                )
                # The write target comes from project metadata (geom_df); the
                # engine selector refuses one that does not match it.
                from .geom._preprocess_engine import rust_geometry_hdf
                _rust_geom_hdf = rust_geometry_hdf(compute_ras, _rust_geom_number)
                try:
                    # The geometry's advisory exclusion is held from the
                    # in-use check through this plan's own launch, so no
                    # other RAS Commander launch on the geometry can start
                    # while the Rust tables are written.
                    from ._geometry_exclusion import (
                        GeometryExclusion,
                        GeometryExclusionUnavailableError,
                    )
                    _geometry_exclusion = GeometryExclusion(
                        compute_ras.project_folder,
                        compute_ras.project_name,
                        _rust_geom_number,
                        owner="RasCmdr.compute_plan",
                        purpose=f"Rust geometry preprocessing for plan {plan_number}",
                        wait=max_runtime_seconds,
                    )
                    try:
                        _geometry_exclusion.acquire()
                    except GeometryExclusionUnavailableError as unlocked:
                        if preprocess_engine != "auto" or not unlocked.unsupported:
                            raise
                        from .geom._preprocess_engine import unlocked_fallback
                        _preprocess_selection = unlocked_fallback(
                            preprocess_engine, unlocked
                        )
                    # Every plan that uses this geometry (this one included)
                    # must be proved idle before the shared geometry HDF is
                    # read or written; unknown ownership refuses.
                    if _geometry_exclusion.held:
                        from .geom._preprocess_engine import ensure_geometry_not_in_use
                        ensure_geometry_not_in_use(
                            compute_ras,
                            _rust_geom_number,
                            RasUtils.normalize_ras_number(plan_number),
                        )
                        _preprocess_selection = select_and_run_rust(
                            RasUtils.normalize_ras_number(plan_number),
                            _rust_geom_number,
                            _rust_geom_hdf,
                            compute_ras,
                            engine=preprocess_engine,
                            rust_engine_path=rust_engine_path,
                            # Kept until the run proves HEC-RAS used the tables.
                            keep_backup=True,
                        )
                except Exception as rust_error:
                    detail = str(rust_error)
                    _execution_details["preprocess_engine"] = {
                        "requested": preprocess_engine,
                        "engine_used": None,
                        "geometry_number": _rust_geom_number,
                        "geometry_hdf": str(_rust_geom_hdf),
                        "refusal_reason": getattr(rust_error, "reason", None),
                        "refused_components": [
                            dict(c) for c in getattr(rust_error, "components", None) or ()
                        ],
                        "error_type": type(rust_error).__name__,
                    }
                    _execution_details.update(
                        failure_stage="rust_preprocess",
                        failure_type=type(rust_error).__name__,
                        failure_detail=detail,
                    )
                    logger.error(
                        "Plan %s not run: Rust geometry preprocessing (%s) failed: %s",
                        plan_number, preprocess_engine, detail,
                    )
                    raise
                _execution_details["preprocess_engine"] = _preprocess_selection.to_dict()
                _active_failure_stage = None

            # The geometry's advisory exclusion, held from here (geometry
            # cache clearing) until the launcher is visible to the process
            # inventory: a launch never starts while the experimental Rust
            # route writes this geometry. Reentrant when the Rust section
            # above already holds it.
            try:
                _launch_gate = RasCmdr._acquire_launch_gate(
                    compute_ras, compute_plan_path, plan_number,
                    wait=max_runtime_seconds,
                )
            except Exception as exclusion_error:
                _execution_details.update(
                    failure_stage="geometry_exclusion",
                    failure_type=type(exclusion_error).__name__,
                    failure_detail=str(exclusion_error),
                )
                logger.error("Plan %s not run: %s", plan_number, exclusion_error)
                raise

            # Handle geometry preprocessor clearing
            if force_geompre:
                # Preserve the geometry HDF and its associations. Clear only .c##
                # files, then ask HEC-RAS to perform complete geometry processing.
                from .geom import GeomPreprocessor
                try:
                    GeomPreprocessor.clear_geompre_files(compute_plan_path, ras_object=compute_ras)
                    geometry_number = GeomPreprocessor._resolve_geometry_number(
                        Path(compute_plan_path), str(plan_number), compute_ras,
                    )
                    geom_hdf_path = Path(compute_plan_path).with_suffix(f".g{geometry_number}.hdf")
                    logger.debug(f"Force-cleared .c## geometry preprocessor files for plan: {plan_number}")

                    # Best effort: RasProcess.exe may be absent, or CompleteGeometry
                    # may differ on other HEC-RAS versions. The plan run still
                    # proceeds after .c## clearing if this native request is unavailable.
                    if geom_hdf_path is not None and Path(geom_hdf_path).exists():
                        try:
                            from .RasProcess import RasProcess
                            geometry_result = RasProcess.compute_geometry(
                                geom_hdf_path, ras_object=compute_ras
                            )
                            if not geometry_result.get("success", False):
                                # The plan run below repeats full geometry
                                # writing because .c## files were cleared.
                                # Compute messages are checked only when
                                # verify=True, so promise that check only then.
                                logger.warning(
                                    "RasProcess geometry rebuild failed for plan %s: %s. "
                                    "Continuing; %s",
                                    plan_number,
                                    geometry_result.get("error"),
                                    "the plan's own geometry preprocessing and "
                                    "compute-message verification decide the run."
                                    if verify else
                                    "the plan's own geometry preprocessing decides the "
                                    "run. Pass verify=True to also check its compute "
                                    "messages.",
                                )
                        except Exception as e:
                            logger.debug(
                                f"RasProcess geometry rebuild unavailable for plan {plan_number} "
                                f"({e}); continuing with the plan run."
                            )
                except Exception as e:
                    logger.error(f"Error force-clearing geometry preprocessor files for plan {plan_number}: {str(e)}")
            elif clear_geompre:
                # Original behavior - only clear .c## files
                from .geom import GeomPreprocessor
                try:
                    GeomPreprocessor.clear_geompre_files(compute_plan_path, ras_object=compute_ras)
                    logger.debug(f"Cleared geometry preprocessor files for plan: {plan_number}")
                except Exception as e:
                    logger.error(f"Error clearing geometry preprocessor files for plan {plan_number}: {str(e)}")

            # Set the number of cores if specified
            if num_cores is not None:
                try:
                    RasPlan.set_num_cores(compute_plan_path, num_cores=num_cores, ras_object=compute_ras)
                    logger.debug(f"Set number of cores to {num_cores} for plan: {plan_number}")
                except Exception as e:
                    logger.error(f"Error setting number of cores for plan {plan_number}: {str(e)}")

            # Callback: preprocessing complete
            if stream_callback and hasattr(stream_callback, 'on_prep_complete'):
                stream_callback.on_prep_complete(str(plan_number))

            # Prepare a display-only command for callbacks. The executable is
            # resolved and hashed again immediately before result cleanup and
            # launch, and execution always uses the fully quoted raw Windows
            # command line with the exact executable and no shell.
            _callback_executable, _ = RasCmdr._resolve_executable_provenance(
                compute_ras.ras_exe_path
            )
            cmd = RasCmdr._direct_windows_compute_command(
                _callback_executable,
                RasUtils.safe_resolve(Path(compute_prj_path)),
                RasUtils.safe_resolve(Path(compute_plan_path)),
                project_only=RasCmdr._uses_legacy_project_cli(compute_ras),
            )
            logger.debug("Running Ras.exe with -c command line flag for plan %s", plan_number)
            logger.debug(f"Running command: {cmd}")

            _compute_env, _wmic_compat_dir = RasCmdr._legacy_wmic_subprocess_env(
                compute_ras
            )
            _compute_env = RasCmdr._openmp_subprocess_env(
                _compute_env, disable_omp_affinity
            )
            if disable_omp_affinity:
                logger.info("Disabling Intel OpenMP affinity interfaces for this engine tree")

            # Per-plan stdio log. HEC-RAS stdout/stderr are redirected to this file
            # rather than a PIPE to avoid an inherited-pipe deadlock (CLB-880): with
            # shell=True the pipe's write handle is inherited by the whole
            # cmd.exe -> Ras.exe -> RasUnsteady.exe tree, and the parent blocks on
            # pipe EOF until EVERY descendant closes it. If a solver grandchild
            # lingers past compute completion (intermittent, and far more likely
            # under CPU contention) the read end never reaches EOF and the call
            # hangs forever. HEC-RAS emits no compute messages to stdio -- they go
            # to .bco##/.computeMsgs.txt, which the library already parses -- so a
            # file loses no diagnostics while removing the EOF dependency entirely.
            _run_log_path = (
                Path(compute_ras.project_folder)
                / f"_compute_p{RasUtils.normalize_ras_number(plan_number)}.log"
            )

            # Callback: execution start
            if stream_callback and hasattr(stream_callback, 'on_exec_start'):
                stream_callback.on_exec_start(str(plan_number), cmd)

            # Execute the HEC-RAS command
            start_time = None
            try:
                _watchdog_options = {}
                if acknowledge_bridge_reprocess:
                    from .RasPreprocess import _BRIDGE_REPROCESS_DIALOG

                    _watchdog_options = dict(
                        allowed_dialog=_BRIDGE_REPROCESS_DIALOG, dismiss_others=True
                    )
                _execution_details["dialog_watchdog"] = {}
                _watchdog = _start_launch_dialog_watchdog(
                    status=_execution_details["dialog_watchdog"],
                    enabled=dialog_watchdog,
                    required=require_dialog_watchdog,
                    operation="compute",
                    plan_number=plan_number,
                    **_watchdog_options,
                )

                # Both callback and non-callback runs use one exact launch
                # path. This avoids cmd.exe identity ambiguity and keeps the
                # recorded launcher PID tied to the selected Ras.exe bytes.
                with open(
                    _run_log_path,
                    "w",
                    encoding="utf-8",
                    errors="ignore",
                ) as _run_log_fh:
                    # The plan's previous launcher/solver tree must be proved
                    # absent before result-family cleanup. A stale exact-plan
                    # process could otherwise keep writing the files this run
                    # is about to remove or replace.
                    pre_run_inventory = RasCmdr.inspect_plan_processes(
                        plan_number,
                        ras_object=compute_ras,
                    )
                    if not pre_run_inventory.complete:
                        raise RuntimeError(
                            "Exact-plan process inventory was incomplete before "
                            "execution; result artifacts were preserved"
                        )
                    if pre_run_inventory.matched:
                        raise RuntimeError(
                            "An exact-plan HEC-RAS process was already active "
                            "before execution; result artifacts were preserved"
                        )

                    # Legacy 5.x reads Current Plan from the project instead of
                    # accepting a plan argument. Do not change that declaration
                    # until prior project-only launchers have been ruled out.
                    if RasCmdr._uses_legacy_project_cli(compute_ras):
                        legacy_plan_number = RasUtils.normalize_ras_number(
                            compute_plan_path.suffix.lstrip(".pP")
                        )
                        compute_ras.set_current_plan(legacy_plan_number)
                        logger.debug(
                            "Set Current Plan=p%s for legacy project-only Ras.exe launch",
                            legacy_plan_number,
                        )

                    # HEC-RAS 7.0.2+ computes the project's listed plans in
                    # order and ignores both the plan argument and Current
                    # Plan. Expose only the requested plan for this owned
                    # launch; the original bytes are restored after
                    # quiescence in the finally block below.
                    if single_plan_project_required(
                        ras_exe_path=compute_ras.ras_exe_path,
                        ras_version=getattr(compute_ras, "ras_version", None),
                    ):
                        _active_failure_stage = "single_plan_project_guard"
                        _single_plan_guard = SinglePlanProjectTransaction(
                            compute_prj_path,
                            RasUtils.normalize_ras_number(
                                compute_plan_path.suffix.lstrip(".pP")
                            ),
                            launch_owner="RasCmdr.compute_plan",
                        )
                        try:
                            _single_plan_guard.apply()
                        except SinglePlanProjectError as guard_error:
                            _execution_details.update(
                                {
                                    "failure_stage": "single_plan_project_guard",
                                    "failure_type": type(guard_error).__name__,
                                    "failure_detail": str(guard_error),
                                    "single_plan_project": (
                                        _single_plan_guard.to_dict()
                                    ),
                                }
                            )
                            raise
                        _execution_details["single_plan_project"] = (
                            _single_plan_guard.to_dict()
                        )

                    if force_geompre:
                        _active_failure_stage = "force_geometry_plan_flags"
                        _original_preprocessor_plan_stat = Path(compute_plan_path).stat()
                        _original_preprocessor_plan = Path(compute_plan_path).read_bytes()
                        RasPlan._update_geom_preprocessor_file(
                            compute_plan_path, run_htab=-1, use_ib_tables=0,
                        )
                    elif (
                        _preprocess_selection is not None
                        and _preprocess_selection.engine_used == "rust"
                    ):
                        # Run on the Rust tables: no geometry preprocessor and
                        # reuse of the existing internal-boundary tables. The
                        # original plan bytes are restored after the run.
                        _active_failure_stage = "rust_preprocess_plan_flags"
                        _original_preprocessor_plan_stat = Path(compute_plan_path).stat()
                        _original_preprocessor_plan = Path(compute_plan_path).read_bytes()
                        RasPlan._update_geom_preprocessor_file(
                            compute_plan_path, run_htab=0, use_ib_tables=-1,
                        )

                    # Re-prove the selected executable after process preflight
                    # so the digest-to-launch interval contains only the
                    # targeted result cleanup and immediate Popen call.
                    selected_executable, executable_sha256 = (
                        RasCmdr._resolve_executable_provenance(
                            compute_ras.ras_exe_path
                        )
                    )
                    resolved_project_path = RasUtils.safe_resolve(
                        Path(compute_prj_path)
                    )
                    resolved_plan_path = RasUtils.safe_resolve(
                        Path(compute_plan_path)
                    )
                    command_line = RasCmdr._direct_windows_compute_command(
                        selected_executable,
                        resolved_project_path,
                        resolved_plan_path,
                        project_only=RasCmdr._uses_legacy_project_cli(compute_ras),
                    )
                    launch_working_directory = str(compute_ras.project_folder)
                    _execution_details.update(
                        {
                            "selected_executable_path": str(selected_executable),
                            "selected_executable_sha256": executable_sha256,
                        }
                    )

                    # Destructive result-family cleanup is coupled to this
                    # exact, freshly proven launch attempt.
                    preparation_cleanup = prepare_plan_execution_artifacts(
                        plan_number,
                        output_format=_execution_result_format,
                        ras_object=compute_ras,
                    )
                    _execution_details["artifact_preparation_cleanup"] = (
                        preparation_cleanup.to_dict()
                    )
                    result_artifact_paths = get_plan_result_artifact_paths(
                        plan_number,
                        ras_object=compute_ras,
                    )
                    selected_result_path = (
                        result_artifact_paths.hdf
                        if _execution_result_format == "hdf"
                        else result_artifact_paths.legacy_output
                    )
                    _prior_result_artifact_snapshot = (
                        RasCmdr._snapshot_result_artifact(selected_result_path)
                    )
                    # A report left by an earlier run must never be read as
                    # this run's failure, even when it is seconds old.
                    _prior_data_errors_identity = RasCmdr._snapshot_data_errors(
                        compute_ras, plan_number
                    )
                    # The public max_runtime budget measures the engine launch
                    # and completion path. Executable hashing, exact-plan
                    # preflight, and artifact preparation above must finish
                    # before this clock starts, so a small remaining budget
                    # can never launch Ras.exe and immediately expire.
                    start_time = time.time()
                    execution_started_monotonic = time.monotonic()
                    _execution_details[
                        "execution_started_monotonic"
                    ] = execution_started_monotonic
                    _deadline_monotonic = (
                        execution_started_monotonic + max_runtime_seconds
                        if max_runtime_seconds is not None
                        else None
                    )
                    _did_execute = True
                    _execution_details["calculation_attempted"] = True
                    _active_failure_stage = "launcher_start"
                    process = subprocess.Popen(
                        command_line,
                        executable=str(selected_executable),
                        stdout=_run_log_fh,
                        stderr=subprocess.STDOUT,
                        cwd=launch_working_directory,
                        env=_compute_env,
                        shell=False,
                    )
                    _launch_observed = True
                    # The launcher is now visible to every process inventory.
                    for _held in (_launch_gate, _geometry_exclusion):
                        if _held is not None:
                            _held.release()
                    _active_failure_stage = "launcher_identity"
                    launcher_pid = process.pid
                    if (
                        not isinstance(launcher_pid, int)
                        or isinstance(launcher_pid, bool)
                        or launcher_pid <= 0
                    ):
                        raise ValueError(
                            "launcher PID must be a positive integer"
                        )
                    launcher_create_time = RasCmdr._launcher_create_time(
                        launcher_pid
                    )
                    if (
                        isinstance(launcher_create_time, bool)
                        or not isinstance(launcher_create_time, (int, float))
                        or not math.isfinite(float(launcher_create_time))
                        or float(launcher_create_time) <= 0
                    ):
                        raise ValueError(
                            "launcher create_time must be finite and positive"
                        )
                    launch_details = {
                        "plan_number": RasUtils.normalize_ras_number(
                            plan_number
                        ),
                        "command": command_line,
                        "executable_path": str(selected_executable),
                        "executable_sha256": executable_sha256,
                        "project_path": str(resolved_project_path),
                        "plan_path": str(resolved_plan_path),
                        "working_directory": launch_working_directory,
                        "launcher_pid": launcher_pid,
                        "launcher_create_time": float(launcher_create_time),
                        "max_runtime_seconds": max_runtime_seconds,
                    }
                    _execution_details["launcher_pid"] = launcher_pid
                    _execution_details["launcher_create_time"] = float(
                        launcher_create_time
                    )
                    _execution_details[
                        "actual_engine_provenance_confirmed"
                    ] = True
                    _execution_details["launch_details"] = dict(
                        launch_details
                    )

                    if _watchdog:
                        _watchdog.add_pid(process.pid)

                    _active_failure_stage = "on_exec_launched_callback"
                    if stream_callback and hasattr(
                        stream_callback, "on_exec_launched"
                    ):
                        stream_callback.on_exec_launched(
                            str(plan_number),
                            dict(launch_details),
                        )
                    RasCmdr._remaining_runtime(
                        _deadline_monotonic,
                        plan_number=plan_number,
                        max_runtime_seconds=max_runtime_seconds,
                    )

                    if stream_callback and bco_monitor:
                        # Bound the existing synchronous message-monitor loop
                        # by the same monotonic deadline used for the launcher
                        # and asynchronous solver completion.
                        _active_failure_stage = "callback_monitoring"
                        remaining = RasCmdr._remaining_runtime(
                            _deadline_monotonic,
                            plan_number=plan_number,
                            max_runtime_seconds=max_runtime_seconds,
                        )
                        if remaining is not None:
                            bco_monitor.max_wait_seconds = (
                                remaining
                                if bco_monitor.max_wait_seconds is None
                                else min(
                                    float(bco_monitor.max_wait_seconds),
                                    remaining,
                                )
                            )
                        if hasattr(_watchdog, "_blocking_error_records"):
                            # Stop monitoring as soon as HEC-RAS reports a
                            # blocking error dialog; the check after the
                            # monitor then raises with the dialog text.
                            bco_monitor.blocking_condition = lambda: (
                                "HEC-RAS showed a blocking error dialog"
                                if _watchdog._blocking_error_records()
                                else None
                            )
                        bco_monitor.monitor_until_signal(process)
                        _check_blocking_dialogs()
                        RasCmdr._remaining_runtime(
                            _deadline_monotonic,
                            plan_number=plan_number,
                            max_runtime_seconds=max_runtime_seconds,
                        )

                    _active_failure_stage = "launcher_wait"
                    try:
                        return_code = RasCmdr._wait_for_launcher(
                            process,
                            _watchdog,
                            _deadline_monotonic,
                            plan_number=plan_number,
                            max_runtime_seconds=max_runtime_seconds,
                            execution_details=_execution_details,
                        )
                        RasCmdr._remaining_runtime(
                            _deadline_monotonic,
                            plan_number=plan_number,
                            max_runtime_seconds=max_runtime_seconds,
                        )
                        _execution_details["launcher_returncode"] = return_code
                    except subprocess.TimeoutExpired as timeout_error:
                        raise _RuntimeDeadlineExceeded(
                            f"Plan {plan_number} exceeded max_runtime="
                            f"{max_runtime_seconds} seconds while waiting for "
                            "the HEC-RAS launcher"
                        ) from timeout_error

                if return_code != 0:
                    raise subprocess.CalledProcessError(
                        return_code,
                        command_line,
                    )

                end_time = time.time()
                run_time = end_time - start_time
                logger.debug(
                    f"HEC-RAS execution completed for plan {plan_number} "
                    f"in {run_time:.2f} seconds"
                )

                _active_failure_stage = "async_solver_completion"
                async_verified = (
                    RasCmdr._wait_for_async_plan_completion(
                        plan_number,
                        compute_ras,
                        check_errors=verify,
                        modified_after=start_time,
                        prior_artifact_snapshot=(
                            _prior_result_artifact_snapshot
                        ),
                        require_artifact_change=True,
                        # No time limit when max_runtime is omitted: wait
                        # until the solver exits.  An explicit max_runtime
                        # supplies the caller deadline; the helper then
                        # consumes only its remaining budget.
                        timeout_seconds=None,
                        deadline_monotonic=_deadline_monotonic,
                        max_runtime_seconds=max_runtime_seconds,
                        stage_callback=_record_async_stage,
                        blocking_check=_check_blocking_dialogs,
                    )
                    if _execution_result_format == "hdf"
                    else None
                )
                _active_failure_stage = "solver_quiescence"
                _execution_quiesced = (
                    RasCmdr._confirm_plan_solver_quiescence(
                        plan_number,
                        compute_ras,
                    )
                )
                # A form shown by a process that outlived the launcher is the
                # reason the plan did not finish or quiesce.
                _check_blocking_dialogs()
                if not _execution_quiesced:
                    raise RuntimeError(
                        "Could not confirm exact-plan solver quiescence after "
                        f"plan {plan_number} launcher completion"
                    )
                RasCmdr._remaining_runtime(
                    _deadline_monotonic,
                    plan_number=plan_number,
                    max_runtime_seconds=max_runtime_seconds,
                )
                # The max_runtime deadline governs execution up to here.
                # Data-error checks, verification, and artifact
                # finalization below are terminal work outside the budget.
                _execution_details["execution_ended_monotonic"] = (
                    time.monotonic()
                )
                # HEC-RAS writes .p##.data_errors.txt and exits 0 without
                # computing when plan input is invalid. That file names the
                # cause, so check it before judging the plan HDF: a rejected
                # run is reported once, as data errors, not also as an
                # incomplete or missing result.
                _active_failure_stage = "hec_ras_data_errors"
                try:
                    RasCmdr._raise_for_new_data_errors(
                        compute_ras,
                        plan_number,
                        start_time,
                        _execution_details,
                        prior_identity=_prior_data_errors_identity,
                    )
                except HecRasDataError:
                    # HEC-RAS rejected the input and computed nothing, so the
                    # execution phase failed despite the zero exit.
                    if stream_callback and hasattr(
                        stream_callback, "on_exec_complete"
                    ):
                        _active_failure_stage = "on_exec_complete_callback"
                        stream_callback.on_exec_complete(
                            str(plan_number), False, run_time
                        )
                    if verify:
                        _completion_verified = False
                        if stream_callback and hasattr(
                            stream_callback, "on_verify_result"
                        ):
                            _active_failure_stage = "on_verify_result_callback"
                            stream_callback.on_verify_result(
                                str(plan_number), False
                            )
                    _active_failure_stage = "hec_ras_data_errors"
                    raise
                if _execution_result_format == "hdf":
                    # A zero launcher exit code does not prove completion:
                    # HEC-RAS can exit normally after the solver stopped and
                    # left a truncated or partial plan HDF.
                    try:
                        _require_complete_hdf_result()
                    except IncompletePlanResultError:
                        if stream_callback and hasattr(
                            stream_callback, "on_exec_complete"
                        ):
                            # The flag reports the launcher exit, which was 0.
                            _active_failure_stage = "on_exec_complete_callback"
                            stream_callback.on_exec_complete(
                                str(plan_number), True, run_time
                            )
                        if verify:
                            _completion_verified = False
                            if stream_callback and hasattr(
                                stream_callback, "on_verify_result"
                            ):
                                _active_failure_stage = (
                                    "on_verify_result_callback"
                                )
                                stream_callback.on_verify_result(
                                    str(plan_number), False
                                )
                        _active_failure_stage = "result_completion"
                        raise
                if async_verified is not True and not verify:
                    # verify=True already requires a complete, current result.
                    # The completion check above judges an HDF that exists;
                    # this one rejects a zero exit that left no result file.
                    _active_failure_stage = "result_missing"
                    try:
                        RasCmdr._raise_for_missing_result(
                            plan_number,
                            selected_result_path,
                            _execution_result_format,
                        )
                    except PlanResultMissingError:
                        # No result was written, so the execution phase
                        # failed despite the zero exit.
                        if stream_callback and hasattr(
                            stream_callback, "on_exec_complete"
                        ):
                            _active_failure_stage = "on_exec_complete_callback"
                            stream_callback.on_exec_complete(
                                str(plan_number), False, run_time
                            )
                        _active_failure_stage = "result_missing"
                        raise
                if async_verified is True:
                    if verify:
                        _completion_verified = True
                    logger.debug(
                        "Verified final HDF for plan %s after Ras.exe returned",
                        plan_number,
                    )
                    if stream_callback and hasattr(stream_callback, 'on_exec_complete'):
                        _active_failure_stage = "on_exec_complete_callback"
                        stream_callback.on_exec_complete(str(plan_number), True, run_time)
                    if verify and stream_callback and hasattr(stream_callback, 'on_verify_result'):
                        _active_failure_stage = "on_verify_result_callback"
                        stream_callback.on_verify_result(str(plan_number), True)
                    _success = True
                elif async_verified is False and verify:
                    _completion_verified = False
                    logger.error(
                        "Verification failed for plan %s after Ras.exe returned. "
                        "See: https://rascommander.info/ras/user-guide/plan-execution/",
                        plan_number,
                    )
                    _success = False
                    if stream_callback and hasattr(stream_callback, 'on_verify_result'):
                        _active_failure_stage = "on_verify_result_callback"
                        stream_callback.on_verify_result(str(plan_number), False)
                    _active_failure_stage = "result_verification"
                    raise RuntimeError(
                        "Plan result verification failed after exact-plan "
                        f"quiescence for plan {plan_number}"
                    )
                else:
                    # Callback: execution complete
                    if stream_callback and hasattr(stream_callback, 'on_exec_complete'):
                        _active_failure_stage = "on_exec_complete_callback"
                        stream_callback.on_exec_complete(str(plan_number), True, run_time)

                    # Verify completion if requested
                    if verify:
                        _active_failure_stage = "result_verification"
                        verified = (
                            async_verified is True
                            or RasCmdr._verify_result(
                                plan_number,
                                compute_ras,
                                output_format=_execution_result_format,
                                modified_after=start_time,
                                prior_artifact_snapshot=(
                                    _prior_result_artifact_snapshot
                                ),
                                require_artifact_change=True,
                            )
                        )
                        _completion_verified = bool(verified)

                        # Callback: verification result
                        if stream_callback and hasattr(stream_callback, 'on_verify_result'):
                            _active_failure_stage = "on_verify_result_callback"
                            stream_callback.on_verify_result(str(plan_number), verified)

                        if verified:
                            logger.debug(f"Verification passed for plan {plan_number}")
                            _success = True
                        else:
                            logger.error(
                                f"Verification failed for plan {plan_number}: no complete, current {_execution_result_format} result was found. "
                                f"See: https://rascommander.info/ras/user-guide/plan-execution/"
                            )
                            _active_failure_stage = "result_verification"
                            raise RuntimeError(
                                "Plan result verification failed after "
                                "exact-plan quiescence for plan "
                                f"{plan_number}"
                            )
                    else:
                        _success = True

            except subprocess.CalledProcessError as e:
                _execution_details.update(
                    {
                        "launcher_returncode": e.returncode,
                        "failure_stage": "launcher_exit",
                        "failure_type": type(e).__name__,
                        "failure_detail": str(e),
                    }
                )
                end_time = time.time()
                run_time = end_time - start_time
                _active_failure_stage = "async_solver_completion"
                async_verified = (
                    RasCmdr._wait_for_async_plan_completion(
                        plan_number,
                        compute_ras,
                        check_errors=True,
                        modified_after=start_time,
                        prior_artifact_snapshot=(
                            _prior_result_artifact_snapshot
                        ),
                        require_artifact_change=True,
                        # No time limit when max_runtime is omitted: wait
                        # until the solver exits.  An explicit max_runtime
                        # supplies the caller deadline; the helper then
                        # consumes only its remaining budget.
                        timeout_seconds=None,
                        deadline_monotonic=_deadline_monotonic,
                        max_runtime_seconds=max_runtime_seconds,
                        stage_callback=_record_async_stage,
                        blocking_check=_check_blocking_dialogs,
                    )
                    if _execution_result_format == "hdf"
                    else None
                )
                _active_failure_stage = "solver_quiescence"
                _execution_quiesced = (
                    RasCmdr._confirm_plan_solver_quiescence(
                        plan_number,
                        compute_ras,
                    )
                )
                # A form shown by a process that outlived the launcher is the
                # reason the plan did not finish or quiesce.
                _check_blocking_dialogs()
                if not _execution_quiesced:
                    raise RuntimeError(
                        "Could not confirm exact-plan solver quiescence after "
                        f"plan {plan_number} launcher completion"
                    )
                RasCmdr._remaining_runtime(
                    _deadline_monotonic,
                    plan_number=plan_number,
                    max_runtime_seconds=max_runtime_seconds,
                )
                # The max_runtime deadline governs execution up to here.
                # Data-error checks, verification, and artifact
                # finalization below are terminal work outside the budget.
                _execution_details["execution_ended_monotonic"] = (
                    time.monotonic()
                )
                _incomplete_after_nonzero_exit = None
                if _execution_result_format == "hdf":
                    # Record completion evidence for every nonzero exit, so
                    # an incomplete HDF is reported as the cause even when
                    # the asynchronous solver gave no evidence.
                    try:
                        _require_complete_hdf_result()
                    except IncompletePlanResultError as incomplete_error:
                        async_verified = False
                        _incomplete_after_nonzero_exit = incomplete_error
                if async_verified is True:
                    if verify:
                        _completion_verified = True
                    # A modern Ras.exe launcher may exit nonzero even though
                    # its delegated solver completes and produces a verified
                    # final HDF. Preserve the launcher code as evidence, but
                    # do not mislabel this established success path as a
                    # terminal execution failure.
                    _execution_details.update(
                        {
                            "failure_stage": None,
                            "failure_type": None,
                            "failure_detail": None,
                        }
                    )
                    logger.info(
                        "Ras.exe returned exit code %s for plan %s, but the final HDF verified after solver completion",
                        e.returncode,
                        plan_number,
                    )
                    if stream_callback and hasattr(stream_callback, 'on_exec_complete'):
                        _active_failure_stage = "on_exec_complete_callback"
                        # ExecutionCallback defines this flag as the direct
                        # subprocess exit outcome. The overall ComputeResult
                        # can still succeed because the delegated solver's HDF
                        # verified after a nonzero launcher exit.
                        stream_callback.on_exec_complete(str(plan_number), False, run_time)
                    if verify and stream_callback and hasattr(
                        stream_callback, "on_verify_result"
                    ):
                        _active_failure_stage = "on_verify_result_callback"
                        stream_callback.on_verify_result(
                            str(plan_number),
                            True,
                        )
                    _success = True
                else:
                    logger.error(f"Error running plan: {plan_number} (exit code {e.returncode})")
                    logger.info(f"Total run time for plan {plan_number}: {run_time:.2f} seconds")

                    # stdout/stderr were redirected to a file (no PIPE), so e.output is
                    # None; surface the tail of the run log for context. The substantive
                    # compute messages are read from the .bco/.computeMsgs files below.
                    try:
                        if _run_log_path.exists():
                            _log_text = _run_log_path.read_text(encoding="utf-8", errors="ignore").strip()
                            if _log_text:
                                logger.error(f"HEC-RAS console output ({_run_log_path.name}):\n{_log_text[-2000:]}")
                    except Exception as _log_err:
                        logger.debug(f"Could not read run log {_run_log_path}: {_log_err}")

                    # Read compute message files (.bco## for 5.x, .computeMsgs.txt/.comp_msgs.txt for 6.x+)
                    plan_num_str = RasUtils.normalize_ras_number(plan_number)
                    try:
                        bco_path = Path(compute_ras.project_folder) / f"{compute_ras.project_name}.bco{plan_num_str}"
                        if bco_path.exists():
                            bco_content = bco_path.read_text(encoding='utf-8', errors='ignore')
                            if bco_content.strip():
                                logger.error(f"Compute messages from {bco_path.name}:\n{bco_content}")
                            else:
                                logger.debug(f"BCO file {bco_path.name} exists but is empty")
                    except Exception as bco_err:
                        logger.debug(f"Could not read .bco file: {bco_err}")

                    try:
                        for suffix in [f".p{plan_num_str}.computeMsgs.txt", f".p{plan_num_str}.comp_msgs.txt"]:
                            msg_path = Path(compute_ras.project_folder) / f"{compute_ras.project_name}{suffix}"
                            if msg_path.exists():
                                msg_content = msg_path.read_text(encoding='utf-8', errors='ignore')
                                if msg_content.strip():
                                    logger.error(f"Compute messages from {msg_path.name}:\n{msg_content}")
                                break
                    except Exception as msg_err:
                        logger.debug(f"Could not read compute messages file: {msg_err}")

                    # Callback: execution complete (failure case)
                    if stream_callback and hasattr(stream_callback, 'on_exec_complete'):
                        _active_failure_stage = "on_exec_complete_callback"
                        stream_callback.on_exec_complete(str(plan_number), False, run_time)

                    _active_failure_stage = "launcher_exit"
                    completion_evidence = (
                        _execution_details.get("completion_evidence") or {}
                    )
                    if _incomplete_after_nonzero_exit is not None and (
                        completion_evidence.get("failure_reason")
                        != "result_hdf_not_updated"
                    ):
                        # The plan HDF itself shows the run did not finish;
                        # report that, with the launcher error as context.
                        _active_failure_stage = "result_completion"
                        raise _incomplete_after_nonzero_exit from e
                    raise e
        except _DialogWatchdogRequiredError:
            raise
        except BaseException as e:
            runtime_timed_out = isinstance(e, _RuntimeDeadlineExceeded)
            failure_type = (
                "TimeoutError" if runtime_timed_out else type(e).__name__
            )
            from .RasCurrency import DssInputUnavailableError
            if isinstance(e, DssInputUnavailableError):
                _execution_details.update(
                    {
                        "failure_stage": "dss_input_check",
                        "failure_type": failure_type,
                        "failure_detail": str(e),
                    }
                )
            if _did_execute and not _launch_observed:
                _execution_details.update(
                    {
                        "runtime_timed_out": runtime_timed_out,
                        "failure_stage": (
                            _active_failure_stage or "launcher_start"
                        ),
                        "failure_type": failure_type,
                        "failure_detail": str(e),
                    }
                )
            if (
                _did_execute
                and _execution_details.get("execution_ended_monotonic") is None
            ):
                # Execution ended in an exception: stamp before exact-plan
                # cancellation, which is terminal work outside the budget.
                _execution_details["execution_ended_monotonic"] = (
                    time.monotonic()
                )
            if _launch_observed and not _post_launch_failure_handled:
                _execution_details.update(
                    {
                        "runtime_timed_out": runtime_timed_out,
                        "failure_stage": (
                            _active_failure_stage or "post_launch_execution"
                        ),
                        "failure_type": failure_type,
                        "failure_detail": str(e),
                    }
                )
                try:
                    cancellation = RasCmdr.cancel_plan_exact(
                        plan_number,
                        ras_object=compute_ras,
                    )
                    cancellation_details = cancellation.to_dict()
                    cancellation_quiesced = (
                        cancellation.quiescence_confirmed is True
                    )
                except Exception as cancellation_error:
                    _execution_details["cancellation_details"] = {
                        "error_type": type(cancellation_error).__name__,
                        "error_detail": str(cancellation_error),
                        "quiescence_confirmed": None,
                    }
                    _execution_quiesced = False
                    logger.critical(
                        "Exact-plan cancellation failed for plan %s after %s: %s",
                        plan_number,
                        _execution_details["failure_stage"],
                        cancellation_error,
                    )
                else:
                    _execution_details[
                        "cancellation_details"
                    ] = cancellation_details
                    _execution_quiesced = cancellation_quiesced
                _post_launch_failure_handled = True

            if isinstance(e, Exception):
                logger.critical(f"Error in compute_plan: {str(e)}")
                _success = False
            else:
                raise
        finally:
            for _held in (_launch_gate, _geometry_exclusion):
                if _held is not None:
                    _held.release()
            if _watchdog:
                _watchdog.stop()
            if acknowledge_bridge_reprocess and _did_execute:
                _execution_details["bridge_reprocess_acknowledgement"] = (
                    RasCmdr._bridge_reprocess_record(_watchdog)
                )
            if _wmic_compat_dir is not None:
                try:
                    _wmic_compat_dir.cleanup()
                except Exception as compatibility_cleanup_error:
                    # A transient Windows file lock must not bypass result
                    # finalization or mask an original execution exception.
                    _execution_details["compatibility_cleanup_error"] = {
                        "error_type": type(compatibility_cleanup_error).__name__,
                        "error_detail": str(compatibility_cleanup_error),
                    }
                    logger.warning(
                        "Could not remove the temporary WMIC compatibility "
                        "directory after plan %s: %s",
                        plan_number,
                        compatibility_cleanup_error,
                    )

            if (
                _did_execute
                and _execution_quiesced
                and _execution_result_format is not None
                and 'compute_ras' in locals()
            ):
                try:
                    # Modern HEC-RAS 1D engines recreate .O## after writing the
                    # HDF. Final cleanup is therefore required in addition to
                    # the pre-run stale-artifact cleanup.
                    finalization_cleanup = finalize_plan_execution_artifacts(
                        plan_number,
                        output_format=_execution_result_format,
                        ras_object=compute_ras,
                    )
                    _execution_details["artifact_finalization_cleanup"] = (
                        finalization_cleanup.to_dict()
                    )
                    _result_artifacts_finalized = True
                except Exception as cleanup_error:
                    logger.error(
                        "Could not normalize result artifacts after plan %s: %s",
                        plan_number,
                        cleanup_error,
                    )
                    finalization_failure = {
                        "failure_stage": "result_artifact_finalization",
                        "failure_type": type(cleanup_error).__name__,
                        "failure_detail": str(cleanup_error),
                    }
                    _execution_details[
                        "artifact_finalization_failure"
                    ] = finalization_failure
                    if _execution_details["failure_stage"] is None:
                        _execution_details.update(finalization_failure)
                    if _launch_observed and not _post_launch_failure_handled:
                        try:
                            cancellation = RasCmdr.cancel_plan_exact(
                                plan_number,
                                ras_object=compute_ras,
                            )
                            cancellation_details = cancellation.to_dict()
                            _execution_quiesced = (
                                _execution_quiesced
                                and cancellation.quiescence_confirmed is True
                            )
                        except Exception as cancellation_error:
                            _execution_details["cancellation_details"] = {
                                "error_type": type(cancellation_error).__name__,
                                "error_detail": str(cancellation_error),
                                "quiescence_confirmed": None,
                            }
                            _execution_quiesced = False
                        else:
                            _execution_details[
                                "cancellation_details"
                            ] = cancellation_details
                        _post_launch_failure_handled = True
                    _success = False
            elif _did_execute and not _execution_quiesced:
                logger.critical(
                    "Skipped final result normalization for plan %s because "
                    "solver termination could not be confirmed; opposing "
                    "artifacts were left visible rather than racing an active run.",
                    plan_number,
                )
                _success = False

            _execution_details.update(
                {
                    "selected_result_format": _execution_result_format,
                    "calculation_attempted": _did_execute,
                    "solver_quiescence_confirmed": (
                        bool(_execution_quiesced) if _did_execute else None
                    ),
                    "result_artifacts_finalized": (
                        _result_artifacts_finalized
                    ),
                }
            )
            if (
                _did_execute
                and _execution_details.get("execution_ended_monotonic") is None
            ):
                # Fallback for a path that left neither stamp above.
                _execution_details["execution_ended_monotonic"] = (
                    time.monotonic()
                )
            if _did_execute and not all(
                (
                    _execution_details[
                        "actual_engine_provenance_confirmed"
                    ] is True,
                    _execution_quiesced,
                    _result_artifacts_finalized,
                )
            ):
                logger.error(
                    "Plan %s did not prove all execution provenance and "
                    "terminal-safety gates",
                    plan_number,
                )
                _success = False

            if _original_preprocessor_plan is not None and not (
                not _did_execute or not _launch_observed or _execution_quiesced
            ):
                # A surviving launcher could read restored reuse-enabled flags
                # before the forced run ends. Keep the forced flags in place,
                # save the original plan bytes, and report the recovery path.
                _plan_recovery_path = Path(compute_plan_path).with_name(
                    Path(compute_plan_path).name + ".force_geompre.original"
                )
                try:
                    _plan_recovery_path.write_bytes(_original_preprocessor_plan)
                    _plan_recovery_detail = (
                        f"HEC-RAS processes for plan {plan_number} could not be proved "
                        "stopped, so the forced geometry plan flags remain in place. "
                        "Confirm all owned processes have stopped, then restore "
                        f"{compute_plan_path} from {_plan_recovery_path}."
                    )
                    _execution_details["force_geometry_plan_recovery_path"] = str(
                        _plan_recovery_path
                    )
                except OSError as recovery_error:
                    _plan_recovery_detail = (
                        f"HEC-RAS processes for plan {plan_number} could not be proved "
                        "stopped, so the forced geometry plan flags remain in place, "
                        f"and the original plan could not be saved to "
                        f"{_plan_recovery_path}: {recovery_error}"
                    )
                _success = False
                if _execution_details["failure_stage"] is None:
                    _execution_details.update(
                        failure_stage="force_geometry_plan_restore",
                        failure_type="UnprovedQuiescence",
                        failure_detail=_plan_recovery_detail,
                    )
                logger.critical(_plan_recovery_detail)
            elif _original_preprocessor_plan is not None:
                try:
                    GeomPreprocessor._restore_plan_file(
                        Path(compute_plan_path), _original_preprocessor_plan,
                    )
                    # Temporary flags do not make computed results older than the plan.
                    os.utime(compute_plan_path, ns=(
                        _original_preprocessor_plan_stat.st_atime_ns,
                        _original_preprocessor_plan_stat.st_mtime_ns,
                    ))
                except (OSError, RuntimeError) as restore_error:
                    _success = False
                    if _execution_details["failure_stage"] is None:
                        _execution_details.update(
                            failure_stage="force_geometry_plan_restore",
                            failure_type=type(restore_error).__name__,
                            failure_detail=str(restore_error),
                        )
                    logger.error("Could not restore forced geometry plan flags: %s", restore_error)

            if (
                _preprocess_selection is not None
                and _preprocess_selection.engine_used == "rust"
                and _did_execute
                and _execution_quiesced
            ):
                from .geom._preprocess_engine import verify_rust_tables_unchanged
                _rust_messages = None
                try:
                    # Only messages this run wrote count as evidence.
                    _rust_messages = RasCmdr._fresh_compute_messages(
                        compute_ras, plan_number, start_time, _prior_result_artifact_snapshot,
                    ) or None
                except Exception as messages_error:
                    logger.warning(
                        "Could not read compute messages to confirm the Rust tables were used: %s",
                        messages_error,
                    )
                try:
                    _rust_tables_kept = verify_rust_tables_unchanged(
                        _preprocess_selection, _rust_messages
                    )
                except Exception as check_error:
                    _rust_tables_kept = False
                    _preprocess_selection.tables_unchanged_by_run = None
                    logger.error("Could not check the Rust-written geometry tables: %s", check_error)
                if _rust_tables_kept:
                    from .geom._preprocess_engine import discard_geometry_backup
                    try:
                        discard_geometry_backup(_preprocess_selection)
                    except Exception as discard_error:
                        # The run is verified. A backup that cannot be deleted
                        # (a Windows file lock, for example) is kept and
                        # reported below; the project restore must still run.
                        _execution_details["geometry_backup_cleanup_error"] = {
                            "error_type": type(discard_error).__name__,
                            "error_detail": str(discard_error),
                        }
                RasCmdr._record_rust_check(
                    plan_number,
                    compute_ras,
                    _execution_result_format,
                    rust_tables_used=_rust_tables_kept,
                    selection=_preprocess_selection,
                )
                _execution_details["preprocess_engine"] = _preprocess_selection.to_dict()
                if not _rust_tables_kept:
                    _success = False
                    if _execution_details["failure_stage"] is None:
                        changed = _preprocess_selection.changed_by_run
                        _execution_details.update(
                            failure_stage="rust_preprocess_tables_recomputed",
                            failure_type="RustTablesNotUsed",
                            failure_detail=(
                                f"HEC-RAS changed {len(changed)} Rust-written geometry "
                                f"dataset(s) during the run (first: {changed[0]})"
                                if changed else
                                "HEC-RAS ran its geometric preprocessor during the run"
                                if _preprocess_selection.hecras_geometry_preprocessor_ran else
                                "the run's compute messages could not be read, so it is not "
                                "confirmed that HEC-RAS used the Rust tables"
                                if _preprocess_selection.hecras_geometry_preprocessor_ran is None
                                and _preprocess_selection.tables_unchanged_by_run is not None else
                                "the Rust-written geometry tables could not be checked after the run"
                            ),
                        )

            if (
                _preprocess_selection is not None
                and _preprocess_selection.geometry_backup
            ):
                # The run did not prove that HEC-RAS used the Rust tables, or
                # the backup could not be deleted. Keep the pre-attempt
                # geometry for recovery; it is never restored automatically
                # while solver quiescence is unproved.
                _backup_note = (
                    "The geometry HDF as it was before the Rust attempt is kept at "
                    f"{_preprocess_selection.geometry_backup}"
                )
                _execution_details["preprocess_engine"] = _preprocess_selection.to_dict()
                _discard_error = _execution_details.get("geometry_backup_cleanup_error")
                if _discard_error:
                    _backup_note += (
                        "; the run used the Rust tables, but the backup could not be "
                        f"deleted: {_discard_error['error_detail']}"
                    )
                elif _execution_details.get("failure_detail"):
                    _execution_details["failure_detail"] = (
                        f"{_execution_details['failure_detail']}. {_backup_note}"
                    )
                logger.warning("Plan %s: %s", plan_number, _backup_note)

            if verify and _did_execute and _completion_verified is None:
                _completion_verified = False

            # HEC-RAS stops on rejected model data and explains why only in a
            # fresh .p##.data_errors.txt. Without verify=True such a run would
            # otherwise be reported as an unverified success.
            # HEC-RAS's own diagnosis (rejected data, terminated run) explains
            # a failure more precisely than the generic result-completion
            # check, so it replaces that stage; any other earlier failure
            # stage is kept.
            def _hec_ras_diagnosis_may_set_stage() -> bool:
                return _success or _execution_details.get("failure_stage") in (
                    None,
                    "result_completion",
                )

            def _set_hec_ras_diagnosis(stage: str, failure_type: str) -> None:
                previous = _execution_details.get("failure_stage")
                if previous is not None and previous != stage:
                    _execution_details["superseded_failure_stage"] = previous
                _execution_details["failure_stage"] = stage
                _execution_details["failure_type"] = failure_type

            if _did_execute and 'compute_ras' in locals():
                # The zero-exit path may already have recorded and raised for
                # the report; record it once.
                if "data_errors" not in _execution_details and RasCmdr._record_data_errors(
                    compute_ras,
                    plan_number,
                    start_time,
                    _execution_details,
                    prior_identity=_prior_data_errors_identity,
                ) and _hec_ras_diagnosis_may_set_stage():
                    _success = False
                    _set_hec_ras_diagnosis("hec_ras_data_errors", "HecRasDataError")
                # An unstable run that HEC-RAS stopped early still writes a
                # plan HDF and exits 0; its own termination record decides.
                # Data errors, when present, stay the reported stage.
                if RasCmdr._record_terminal_failures(
                    compute_ras,
                    plan_number,
                    start_time,
                    _execution_details,
                    prior_result_snapshot=_prior_result_artifact_snapshot,
                ) and _hec_ras_diagnosis_may_set_stage():
                    _success = False
                    _set_hec_ras_diagnosis(
                        "hec_ras_simulation_terminated", "HecRasSimulationTerminated"
                    )
                # A failed preprocessing step leaves a partial plan HDF whose
                # messages are the only record of the cause. Report them for
                # a run that already failed; success is never changed here.
                if (
                    not _success
                    and RasCmdr._record_preprocess_failure(
                        compute_ras,
                        plan_number,
                        start_time,
                        _execution_details,
                        prior_result_snapshot=_prior_result_artifact_snapshot,
                    )
                    and _execution_details.get("failure_stage")
                    in (None, "result_completion")
                ):
                    _set_hec_ras_diagnosis(
                        "hec_ras_preprocessing_failed", "HecRasPreprocessingError"
                    )

            if _single_plan_guard is not None and _single_plan_guard.applied:
                # Restore the full plan list only after the launch's processes
                # are proved stopped; otherwise keep the recoverable backup and
                # claim and fail closed with the recovery path.
                _owned_quiescent = (
                    not _did_execute
                    or not _launch_observed
                    or bool(_execution_quiesced)
                )
                _restore_outcome = _single_plan_guard.restore(
                    owned_quiescent=_owned_quiescent
                )
                _execution_details["single_plan_project"] = (
                    _single_plan_guard.to_dict()
                )
                if not _restore_outcome.ok:
                    _success = False
                    if _execution_details["failure_stage"] is None:
                        _execution_details.update(
                            {
                                "failure_stage": "single_plan_project_restore",
                                "failure_type": "SinglePlanProjectRestoreError",
                                "failure_detail": _restore_outcome.detail,
                            }
                        )

            if _success and _did_execute:
                # Keep the actual project (possibly a copy) for final tag cleanup.
                native_plans.append(
                    (Path(compute_plan_path), RasUtils.normalize_ras_number(plan_number), compute_ras)
                )

            # Update the RAS object's dataframes ONLY if executing in original folder
            # When dest_folder is used, the original project is unchanged
            if (
                _ras_obj
                and dest_folder is None
                and (
                    not _did_execute
                    or not _launch_observed
                    or _execution_quiesced
                )
            ):
                try:
                    _ras_obj.plan_df = _ras_obj.get_plan_entries()
                    _ras_obj.geom_df = _ras_obj.get_geom_entries()
                    _ras_obj.flow_df = _ras_obj.get_flow_entries()
                    _ras_obj.unsteady_df = _ras_obj.get_unsteady_entries()
                    if _did_execute and _result_artifacts_finalized:
                        normalized_plan_number = RasUtils.normalize_ras_number(
                            plan_number
                        )
                        _ras_obj.update_results_df(
                            plan_numbers=[normalized_plan_number]
                        )
                        # Capture results_df row for the executed plan
                        try:
                            plan_num_str = normalized_plan_number
                            mask = _ras_obj.results_df['plan_number'] == plan_num_str
                            if mask.any():
                                _results_df_row = _ras_obj.results_df[mask].iloc[0].copy()
                        except Exception as e:
                            logger.debug(f"Could not extract results_df_row: {e}")
                except Exception as e_refresh:
                    logger.warning(f"Error refreshing DataFrames after compute_plan: {e_refresh}")
                    if _did_execute and _result_artifacts_finalized:
                        try:
                            normalized_plan_number = RasUtils.normalize_ras_number(
                                plan_number
                            )
                            RasCmdr._update_results_from_cached_plan_entries(
                                _ras_obj,
                                [normalized_plan_number],
                            )
                            mask = (
                                _ras_obj.results_df["plan_number"]
                                == normalized_plan_number
                            )
                            if mask.any():
                                _results_df_row = (
                                    _ras_obj.results_df[mask].iloc[0].copy()
                                )
                        except Exception as e_results:
                            logger.warning(
                                "Could not summarize plan %s after refresh "
                                "failure: %s",
                                plan_number,
                                e_results,
                            )
            elif (
                _ras_obj
                and dest_folder is None
                and _did_execute
                and _launch_observed
                and not _execution_quiesced
            ):
                logger.critical(
                    "Skipped DataFrame/result refresh for plan %s because "
                    "post-launch solver quiescence was not confirmed",
                    plan_number,
                )

        if _landcover_before and _launch_observed:
            # HEC-RAS can rebuild a deleted geometry HDF without its land-cover
            # association; warn instead of silently using default Manning's n.
            from ._landcover_association_guard import check_for_plan
            _landcover_record = check_for_plan(
                _landcover_before, operation=f"computing plan {plan_number}"
            )
            if _landcover_record is not None:
                _execution_details["landcover_association"] = _landcover_record

        return ComputeResult(
            success=_success,
            results_df_row=_results_df_row,
            completion_verified=(
                _completion_verified if verify else None
            ),
            execution_details=dict(_execution_details),
        )



    @staticmethod
    @log_call
    def compute_parallel(
        plan_number: Union[str, Number, List[Union[str, Number]], None] = None,
        max_workers: int = 2,
        num_cores: int = 2,
        clear_geompre: bool = False,
        force_geompre: bool = False,
        force_rerun: bool = False,
        ras_object: Optional['RasPrj'] = None,
        dest_folder: Union[str, Path, None] = None,
        overwrite_dest: bool = False,
        skip_existing: bool = False,
        verify: bool = False,
        max_runtime: Optional[float] = None,
        *,
        acknowledge_bridge_reprocess: bool = False,
    ) -> 'ComputeParallelResult':
        """
        Execute multiple HEC-RAS plans in parallel using multiple worker instances.

        This method creates separate worker folders for each parallel process, runs plans
        in those folders, and then consolidates results to a final destination folder.
        It's ideal for running independent plans simultaneously to make better use of system resources.

        Destination publication is fail closed. A cooperative destination
        lock and complete, globally empty HEC-RAS process inventory are
        required for the whole promotion batch. Each successful plan is then
        published as a recoverable transaction: every source is first copied
        and verified under a hidden destination stage, existing recognized
        result/message/geometry artifacts are quarantined, and the same-run
        set is committed before finalization. A provable failure restores the
        exact prior destination state; otherwise the transaction backups and
        worker folder are retained and later publication is refused. The
        corresponding paths and failure evidence are available in
        ``execution_details_by_plan``.

        Args:
            plan_number (Union[str, List[str], None]): Plan number(s) to compute.
                If None, all plans in the project are computed.
                If string, only that plan will be computed.
                If list, all specified plans will be computed.
                Recommended to use two-digit strings for plan numbers for consistency (e.g., "01" instead of 1).
            max_workers (int): Maximum number of parallel workers (separate HEC-RAS instances).
                Each worker gets a separate folder with a copy of the project.
                Optimal value depends on CPU cores and memory available.
                A good starting point is: max_workers = floor(physical_cores / num_cores).
            num_cores (int): Number of cores to use per plan computation.
                Controls computational resources allocated to each individual HEC-RAS instance.
                For parallel execution, 2-4 cores per worker often provides the best balance.
            clear_geompre (bool): Whether to clear geometry preprocessor files (.c## files) before computation.
                Set to True when geometry has been modified to force recomputation.
            force_geompre (bool): Force full geometry reprocessing. Defaults to False.
                Clears the cached preprocessor tables inside each plan's .g##.hdf (in place,
                preserving the land cover / terrain association) and the .c## files, then
                rebuilds the tables via RasProcess.exe. Best effort: if RasProcess.exe is
                unavailable the cleared tables are re-derived by the solver during the run.
                Implies force_rerun for each plan, since the currency check cannot detect changes
                to the cached .g##.hdf or to the land cover sidecars that feed it.
            force_rerun (bool): Force execution even if results are current. Defaults to False.
                When False (default), checks file modification times and skips if results are current.
            ras_object (Optional[RasPrj]): RAS project object. If None, uses global 'ras' instance.
                Useful when working with multiple projects simultaneously.
            dest_folder (Union[str, Path, None]): Destination folder for computed results.
                If None, results are consolidated back to the original project folder.
                If string, creates folder in the project's parent directory.
                If Path, uses the exact path provided.
                Worker folders and the destination are re-initialized against the source
                project's .prj file name, so multi-project folders stay on the same project.
            overwrite_dest (bool): Whether to overwrite existing destination folder.
                Set to True to replace an existing destination folder with the same name.
            skip_existing (bool): If True, skip computation for plans whose
                selected engine result family already verifies. Defaults to False.
                Skipped plans are marked as successful (True) in results. Checked on source folder.
            verify (bool): If True, verify each selected result family after
                execution. Defaults to False.
                Plans that fail verification are marked False in results.
            acknowledge_bridge_reprocess (bool): Passed to ``compute_plan`` for
                every plan. Defaults to False.

        Returns:
            ComputeParallelResult: Result object backward compatible with Dict[str, bool].
                ``execution_results``: Dict of plan numbers to success booleans.
                ``results_df``: DataFrame with results_df rows for executed plans.
                ``execution_details_by_plan``: JSON-safe execution details
                keyed by plan number, or an empty object when unavailable.
                Existing code like ``for plan, ok in results.items():`` still works.
                When skip_existing=True, skipped plans return True.
                When verify=True, plans failing verification return False.

        Raises:
            ValueError: If the destination folder already exists, is not empty, and overwrite_dest is False.
            RuntimeError: If another RAS Commander run uses the destination folder or, without
                dest_folder, the project folder that the worker folders are named after.
                Nothing is deleted.
            FileNotFoundError: If project files cannot be found.
            PermissionError: If there are issues accessing or writing to folders.
            RuntimeError: If the project object is not initialized.

        Examples:
            # Run all plans in parallel with default settings
            RasCmdr.compute_parallel()

            # Run all plans with 4 workers, 2 cores per worker
            RasCmdr.compute_parallel(max_workers=4, num_cores=2)

            # Run specific plans in parallel
            RasCmdr.compute_parallel(plan_number=["01", "03"], max_workers=2)

            # Resume interrupted parallel run - skip already completed plans
            RasCmdr.compute_parallel(skip_existing=True)

            # Run with verification of successful completion
            RasCmdr.compute_parallel(verify=True)

            # Run all plans with dynamic worker allocation based on system resources
            import psutil
            physical_cores = psutil.cpu_count(logical=False)
            cores_per_worker = 2
            max_workers = max(1, physical_cores // cores_per_worker)
            RasCmdr.compute_parallel(max_workers=max_workers, num_cores=cores_per_worker)

            # Run all plans in a specific destination folder
            RasCmdr.compute_parallel(dest_folder="parallel_results", overwrite_dest=True)

        Notes:
            - Error reporting: The errors listed under Raises, and an invalid
                ``plan_number`` filter (``ValueError``), are raised before any worker
                starts. Once workers are running, failures are reported per plan in the
                returned result instead of being raised. That includes a worker whose
                project fails to initialize, which marks that worker's plans
                unsuccessful.

            - Worker Assignment: Plans are assigned to workers in a round-robin fashion.
                For example, with 3 workers and 5 plans, assignment would be:
                Worker 1: Plans 1 & 4, Worker 2: Plans 2 & 5, Worker 3: Plan 3.

            - Resource Management: Each HEC-RAS instance (worker) typically requires:
                * 2-4 GB of RAM
                * 2-4 cores for optimal performance

            - When to use parallel vs. sequential:
                * Parallel: For independent plans, faster overall completion
                * Sequential: For dependent plans, consistent resource usage, easier debugging

            - The function creates worker folders during execution and consolidates results
                to the destination folder upon completion.

            - Promotion is an all-or-none safety gate for the successful
                candidate plans. Before copying any plan or shared geometry
                artifact, ras-commander holds a cooperative destination lock and
                requires a complete, globally empty strict HEC-RAS process
                inventory. A refusal marks every candidate unsuccessful and
                retains each computed worker folder; its exact recovery path and
                gate evidence are recorded in ``execution_details_by_plan``.
                The lock coordinates ras-commander promotions, but an external
                GUI or process can still start after the inventory snapshot. Do
                not run HEC-RAS manually against the destination during
                promotion.

            - Missing worker results, rejected/failed artifact copies, and
                finalization errors also retain the affected worker folder and
                mark unpromoted plans unsuccessful with exact failure evidence.
                Supporting artifacts are copied before the primary result. If a
                later step fails, ``promotion_failure`` records whether partial
                promotion is possible and lists every copied destination path.

            - This function updates the RAS object's dataframes (plan_df, geom_df, etc.) after execution.

            - skip_existing checks the SOURCE folder before creating workers. Plans with existing
                results are not assigned to workers at all.

            - verify is passed through to compute_plan() for each worker execution.
            - max_runtime bounds each plan's engine execution in seconds using
              compute_plan's monotonic deadline and exact cancellation. It starts
              when the engine launches, excluding worker setup and preprocessing.
              None preserves existing execution limits. Each worker executes its
              assigned plans sequentially. Uncertain cancellation blocks reuse
              and retains that worker's artifacts instead of publishing them.
        """
        if not isinstance(acknowledge_bridge_reprocess, bool):
            raise ValueError("acknowledge_bridge_reprocess must be a bool")
        max_runtime = RasCmdr._normalize_max_runtime(max_runtime)
        _require_process_supervision("RasCmdr.compute_parallel()")
        execution_results: Dict[str, bool] = {}
        execution_details_by_plan: Dict[str, Dict[str, Any]] = {}
        filtered_plan_numbers: List[str] = []
        destination_lease = DestinationLease("RasCmdr.compute_parallel")
        promotion_lock_lease: Optional[Dict[str, Any]] = None
        # False until the first worker task is submitted for execution.
        # Errors before that point are caller/setup errors with no per-plan
        # outcome to report, so they propagate instead of being converted
        # into an empty result.
        workers_started = False

        try:
            ras_obj = ras_object or ras
            ras_obj.check_initialized()
            execution_result_format = infer_execution_result_format(ras_obj)

            project_folder = Path(ras_obj.project_folder)

            if dest_folder is not None:
                dest_folder_path = Path(dest_folder)
                if RasUtils._same_location(dest_folder_path, project_folder):
                    error_msg = (
                        f"Destination folder '{dest_folder_path}' is the active "
                        "project folder. Choose a different dest_folder; the "
                        "project folder is never removed or overwritten."
                    )
                    logger.error(error_msg)
                    raise ValueError(error_msg)
                destination_lease.acquire(dest_folder_path, clearing=overwrite_dest)
                if dest_folder_path.exists():
                    if overwrite_dest:
                        if not RasUtils.remove_with_retry(dest_folder_path, ras_object=None):
                            raise PermissionError(f"Unable to remove destination folder: {dest_folder_path}")
                        logger.info("Destination folder exists; overwriting as requested: %s", dest_folder_path.name)
                        logger.debug(f"Overwriting destination folder: {dest_folder_path}")
                    elif any(dest_folder_path.iterdir()):
                        error_msg = f"Destination folder '{dest_folder_path}' exists and is not empty. Use overwrite_dest=True to overwrite."
                        logger.error(error_msg)
                        raise ValueError(error_msg)
                dest_folder_path.mkdir(parents=True, exist_ok=True)
                copy_project_folder(
                    project_folder, dest_folder_path, ras_obj.prj_file,
                    dirs_exist_ok=True,
                )
                logger.info("Copied project folder to destination: %s", dest_folder_path.name)
                logger.debug(f"Copied project folder to destination path: {dest_folder_path}")
                project_folder = dest_folder_path

            # Store filtered plan numbers separately to ensure only these are executed
            filtered_plan_entries = RasCmdr._filter_plan_entries(
                ras_obj.plan_df,
                plan_number
            )
            filtered_plan_numbers = list(filtered_plan_entries["plan_number"])

            # Filter out plans with existing results if skip_existing is True
            if skip_existing:
                plans_to_skip = []
                plans_to_compute = []
                for plan_num in filtered_plan_numbers:
                    artifact_paths = get_plan_result_artifact_paths(
                        plan_num,
                        ras_object=ras_obj,
                    )
                    mixed_results = (
                        artifact_paths.hdf.is_file()
                        and artifact_paths.legacy_output.is_file()
                    )
                    if not mixed_results and RasCmdr._verify_result(
                        plan_num,
                        ras_obj,
                        output_format=execution_result_format,
                        check_errors=False,
                    ):
                        plans_to_skip.append(plan_num)
                        execution_results[plan_num] = True  # Mark as successful (results exist)
                        execution_details_by_plan[plan_num] = {
                            "execution_api": "ras_cmdr",
                            "engine_kind": "executable",
                            "selected_result_format": execution_result_format,
                            "calculation_attempted": False,
                            "solver_quiescence_confirmed": None,
                            "result_artifacts_finalized": False,
                            "actual_engine_provenance_confirmed": False,
                            "selected_executable_path": None,
                            "selected_executable_sha256": None,
                            "launcher_pid": None,
                            "launcher_create_time": None,
                        }
                    else:
                        if mixed_results:
                            logger.warning(
                                "Plan %s has both HDF and legacy results; "
                                "parallel skip_existing will rerun it to "
                                "normalize artifacts.",
                                plan_num,
                            )
                        plans_to_compute.append(plan_num)
                if plans_to_skip:
                    logger.info(f"Skipping {len(plans_to_skip)} plans with existing results: {plans_to_skip}")
                filtered_plan_numbers = plans_to_compute

            num_plans = len(filtered_plan_numbers)

            # If all plans were skipped, return early
            if num_plans == 0:
                if execution_results:
                    logger.info("All plans skipped (existing results found). No computation needed.")
                else:
                    logger.warning("No plans matched the requested plan filter. No computation needed.")
                # Try to populate results_df from existing results
                _results_df = pd.DataFrame()
                try:
                    if hasattr(ras_obj, 'results_df') and ras_obj.results_df is not None:
                        mask = ras_obj.results_df['plan_number'].isin(list(execution_results.keys()))
                        if mask.any():
                            _results_df = ras_obj.results_df[mask].copy()
                except Exception:
                    pass
                return ComputeParallelResult(
                    execution_results=execution_results,
                    results_df=_results_df,
                    execution_details_by_plan=execution_details_by_plan,
                )

            if dest_folder is None:
                # Existing worker folders are cleared below. Their names come
                # from this folder, so its lease covers them; a destination is
                # already leased.
                destination_lease.acquire(project_folder, clearing=False)

            max_workers = min(max_workers, num_plans)
            logger.info(f"Adjusted max_workers to {max_workers} based on the number of plans to compute: {num_plans}")

            worker_ras_objects = {}
            worker_plan_numbers: Dict[int, List[str]] = defaultdict(list)
            for worker_id in range(1, max_workers + 1):
                worker_folder = project_folder.parent / f"{project_folder.name} [Worker {worker_id}]"
                if worker_folder.exists():
                    if not RasUtils.remove_with_retry(worker_folder, ras_object=None):
                        raise PermissionError(f"Unable to remove existing worker folder: {worker_folder}")
                    logger.debug(f"Removed existing worker folder: {worker_folder}")
                copy_project_folder(project_folder, worker_folder, ras_obj.prj_file)
                logger.debug(f"Created worker folder {worker_id}: {worker_folder}")

                try:
                    worker_ras = RasPrj()
                    worker_prj = _matching_copied_prj_file(
                        worker_folder, ras_obj.prj_file
                    )
                    worker_ras_object = init_ras_project(
                        ras_project_folder=worker_prj or worker_folder,
                        ras_version=ras_obj.ras_exe_path,
                        ras_object=worker_ras,
                        hide_intro=True,
                    )
                    _inherit_ras_version(worker_ras_object, ras_obj)
                    worker_ras_objects[worker_id] = worker_ras_object
                except Exception as e:
                    logger.critical(f"Failed to initialize RAS project for worker {worker_id}: {str(e)}")
                    worker_ras_objects[worker_id] = None
            logger.info(f"Prepared {max_workers} worker folder(s) for parallel execution")

            # Explicitly use the filtered plan numbers for assignments
            worker_cycle = cycle(range(1, max_workers + 1))
            plan_assignments = [(next(worker_cycle), plan_num) for plan_num in filtered_plan_numbers]
            for worker_id, plan_num in plan_assignments:
                worker_plan_numbers[worker_id].append(plan_num)

            # These plans are now known to execute. Remove both copied final
            # result families and stale messages inside the disposable worker
            # folders so a zero-exit/no-output run cannot promote source data
            # as a fresh worker result. Preserve .tmp.hdf preprocessing input.
            from .RasCurrency import RasCurrency
            for worker_id, plan_num in plan_assignments:
                worker_ras = worker_ras_objects[worker_id]
                if worker_ras is None:
                    continue
                _remove_plan_execution_artifacts(
                    plan_num,
                    result_format="both",
                    include_message_sidecars=True,
                    ras_object=worker_ras,
                )
                RasCurrency._warn_unreachable_staged_dss(
                    plan_num, ras_obj, worker_ras.project_folder
                )

            def run_worker(worker_id):
                # One executor task owns one folder for its entire plan queue.
                # Per-plan futures with round-robin folders could overlap when
                # an earlier task on another worker finished first.
                outcomes = {}
                if worker_ras_objects[worker_id] is None:
                    return ({plan: (False, {
                        "calculation_attempted": False,
                        "failure_stage": "worker_initialization_failed",
                    }) for plan in worker_plan_numbers[worker_id]}, True)
                blocked = False
                for plan_num in worker_plan_numbers[worker_id]:
                    if blocked:
                        outcomes[plan_num] = (False, {
                            "calculation_attempted": False,
                            "failure_stage": "worker_reuse_blocked",
                            "failure_detail": "Prior execution did not confirm worker quiescence",
                        })
                        continue
                    kwargs = dict(
                        ras_object=worker_ras_objects[worker_id],
                        clear_geompre=clear_geompre,
                        force_geompre=force_geompre,
                        force_rerun=True,
                        num_cores=num_cores,
                        verify=verify,
                    )
                    if max_runtime is not None:
                        kwargs["max_runtime"] = max_runtime
                    if acknowledge_bridge_reprocess:
                        kwargs["acknowledge_bridge_reprocess"] = True
                    try:
                        computed = RasCmdr.compute_plan(plan_num, **kwargs)
                        details = getattr(computed, "execution_details", None)
                        details = dict(details) if isinstance(details, dict) else {}
                        outcomes[plan_num] = (bool(computed), details)
                        blocked = RasCmdr._execution_left_folder_unsafe(details)
                    except Exception as exc:
                        # An unexpected escape cannot establish whether this
                        # folder is safe to reuse; leave subsequent plans alone.
                        outcomes[plan_num] = (False, {
                            "failure_stage": "worker_execution_exception",
                            "failure_type": type(exc).__name__,
                            "failure_detail": str(exc),
                        })
                        blocked = True
                return outcomes, blocked

            unsafe_worker_ids = set()
            retained_timeout_worker_ids = set()
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {}
                for worker_id in worker_plan_numbers:
                    futures[executor.submit(run_worker, worker_id)] = worker_id
                    # Set only once a worker is actually running: a failed
                    # first submit (e.g. no thread could start) means nothing
                    # executed and the error should reach the caller.
                    workers_started = True
                for future in as_completed(futures):
                    worker_id = futures[future]
                    outcomes, blocked = future.result()
                    if blocked:
                        unsafe_worker_ids.add(worker_id)
                    if any(details.get("runtime_timed_out") is True
                           for _, details in outcomes.values()):
                        retained_timeout_worker_ids.add(worker_id)
                    for plan_num, (success, details) in outcomes.items():
                        execution_results[plan_num] = success
                        execution_details_by_plan[plan_num] = details
                        logger.info("Plan %s in worker %s: %s", plan_num, worker_id,
                                    "Successful" if success else "Failed")

            # Consolidate results: use dest_folder if provided, otherwise back to original folder
            # This eliminates the [Computed] folder anti-pattern - results go directly to original project
            if dest_folder is not None:
                final_dest_folder = dest_folder_path
                final_dest_folder.mkdir(parents=True, exist_ok=True)
                logger.info(
                    "Consolidating worker artifacts to destination folder: %s",
                    final_dest_folder.name,
                )
                logger.debug(f"Consolidating worker artifacts to destination path: {final_dest_folder}")
            else:
                final_dest_folder = project_folder
                logger.info(
                    "Consolidating worker artifacts back to original project folder: %s",
                    final_dest_folder.name,
                )
                logger.debug(f"Consolidating worker artifacts back to original project path: {final_dest_folder}")

            consolidated_artifact_count = 0
            promoted_geometry_numbers: set[str] = set()
            promoted_plan_numbers: set[str] = set()
            promotion_candidates = sorted(
                {
                    plan_num
                    for _, plan_num in plan_assignments
                    if execution_results.get(plan_num, False)
                }
            )
            promotion_allowed = True
            promotion_gate_evidence: Dict[str, Any] = {}
            promotion_lock_evidence: Dict[str, Any] = {}
            if promotion_candidates:
                (
                    promotion_lock_lease,
                    promotion_lock_evidence,
                ) = RasCmdr._acquire_destination_promotion_lock(
                    project_folder=final_dest_folder,
                    project_name=ras_obj.project_name,
                )
                if promotion_lock_lease is None:
                    promotion_allowed = False
                    promotion_gate_evidence = {
                        "complete": False,
                        "quiescence_confirmed": None,
                        "destination_folder": str(final_dest_folder),
                        "project_path": str(
                            final_dest_folder / f"{ras_obj.project_name}.prj"
                        ),
                        "plan_inventories": {},
                        "blocked_plan_numbers": [],
                        "global_processes": [],
                        "query_errors": [],
                        "resolution_errors": [],
                        "promotion_lock": promotion_lock_evidence,
                    }
                else:
                    (
                        promotion_allowed,
                        promotion_gate_evidence,
                    ) = RasCmdr._destination_promotion_process_gate(
                        promotion_candidates,
                        project_folder=final_dest_folder,
                        project_name=ras_obj.project_name,
                    )
                    promotion_gate_evidence["promotion_lock"] = (
                        promotion_lock_evidence
                    )
            if not promotion_allowed:
                retained_worker_folders = {
                    plan_num: str(
                        Path(worker_ras_objects[worker_id].project_folder)
                    )
                    for worker_id, plan_num in plan_assignments
                    if worker_ras_objects.get(worker_id) is not None
                }
                promotion_candidate_set = set(promotion_candidates)
                for plan_num, retained_folder in (
                    retained_worker_folders.items()
                ):
                    details = dict(
                        execution_details_by_plan.get(plan_num, {})
                    )
                    details["retained_worker_folder"] = retained_folder
                    if plan_num in promotion_candidate_set:
                        execution_results[plan_num] = False
                        details["failure_stage"] = (
                            "destination_promotion_process_gate"
                        )
                        details["destination_promotion_process_gate"] = (
                            promotion_gate_evidence
                        )
                    execution_details_by_plan[plan_num] = details
                logger.error(
                    "Refused the entire worker-result promotion because "
                    "destination exact-plan quiescence was not proved: %s",
                    promotion_gate_evidence,
                )
            promotion_integrity_lost = False
            promotion_integrity_failure: Dict[str, Any] = {}
            for worker_id, worker_ras in worker_ras_objects.items():
                if worker_ras is None:
                    continue
                worker_folder = Path(worker_ras.project_folder)
                assigned_plan_numbers = worker_plan_numbers.get(worker_id, [])
                retained_worker_folder = str(
                    RasUtils.safe_resolve(worker_folder)
                )
                worker_must_be_retained = (not promotion_allowed
                    or worker_id in unsafe_worker_ids
                    or worker_id in retained_timeout_worker_ids)
                current_plan_number: Optional[str] = None
                current_failure_stage = "destination_promotion_preparation"
                current_source_path: Optional[Path] = None
                current_destination_path: Optional[Path] = None
                copied_destinations_by_plan: Dict[str, List[str]] = {
                    plan_num: [] for plan_num in assigned_plan_numbers
                }
                try:
                    # First, close any open resources in the worker RAS object
                    worker_ras.close() if hasattr(worker_ras, 'close') else None
                    
                    # Add a small delay to ensure file handles are released
                    time.sleep(1)

                    if worker_id in unsafe_worker_ids:
                        for plan_num in assigned_plan_numbers:
                            execution_results[plan_num] = False
                            details = execution_details_by_plan.setdefault(plan_num, {})
                            details["retained_worker_folder"] = retained_worker_folder
                            details["worker_folder_unsafe"] = True
                            details.setdefault("failure_stage", "worker_not_quiescent")
                        logger.warning("Retained non-quiescent worker folder: %s", worker_folder)
                        continue
                    if not promotion_allowed:
                        logger.warning(
                            "Retained computed worker folder after promotion "
                            "refusal: %s",
                            worker_folder,
                        )
                        continue
                    if promotion_integrity_lost:
                        worker_must_be_retained = True
                        failure_detail = (
                            "A prior plan promotion could not prove exact "
                            "destination rollback; refusing later publication"
                        )
                        for plan_num in assigned_plan_numbers:
                            if (
                                execution_results.get(plan_num, False)
                                and plan_num not in promoted_plan_numbers
                            ):
                                execution_results[plan_num] = False
                                details = dict(
                                    execution_details_by_plan.get(
                                        plan_num,
                                        {},
                                    )
                                )
                                details.update(
                                    {
                                        "failure_stage": (
                                            "destination_promotion_aborted_unrestored"
                                        ),
                                        "failure_detail": failure_detail,
                                        "promotion_failure": (
                                            promotion_integrity_failure
                                        ),
                                    }
                                )
                                execution_details_by_plan[plan_num] = details
                        continue

                    # Move files with retry mechanism
                    max_retries = 3
                    for retry in range(max_retries):
                        try:
                            for plan_num in assigned_plan_numbers:
                                if (
                                    not execution_results.get(plan_num, False)
                                    or plan_num in promoted_plan_numbers
                                ):
                                    continue
                                current_plan_number = plan_num
                                current_failure_stage = (
                                    "destination_promotion_inventory"
                                )
                                current_source_path = None
                                current_destination_path = None
                                artifact_paths = get_plan_result_artifact_paths(
                                    plan_num,
                                    ras_object=worker_ras,
                                )
                                primary_result = (
                                    artifact_paths.hdf
                                    if execution_result_format == "hdf"
                                    else artifact_paths.legacy_output
                                )
                                source_sidecars = [
                                    path
                                    for path in artifact_paths.message_sidecars
                                    if path.is_file()
                                ]
                                geometry_number = RasCmdr._get_plan_geometry_number(
                                    filtered_plan_entries,
                                    plan_num
                                )
                                promote_geometry = bool(
                                    geometry_number
                                    and geometry_number
                                    not in promoted_geometry_numbers
                                )
                                geometry_source = None
                                if promote_geometry:
                                    geometry_hdf = (
                                        worker_folder
                                        / f"{worker_ras.project_name}.g"
                                        f"{geometry_number}.hdf"
                                    )
                                    if geometry_hdf.is_file():
                                        geometry_source = geometry_hdf
                                (
                                    promotion_succeeded,
                                    promotion_evidence,
                                ) = RasCmdr._publish_plan_artifacts_transaction(
                                    plan_num,
                                    source_primary=primary_result,
                                    source_sidecars=source_sidecars,
                                    geometry_source=geometry_source,
                                    output_format=execution_result_format,
                                    ras_object=ras_obj,
                                    destination_folder=final_dest_folder,
                                    project_name=worker_ras.project_name,
                                )
                                if not promotion_succeeded:
                                    execution_results[plan_num] = False
                                    worker_must_be_retained = True
                                    details = dict(
                                        execution_details_by_plan.get(
                                            plan_num,
                                            {},
                                        )
                                    )
                                    details.update(
                                        {
                                            "failure_stage": (
                                                promotion_evidence[
                                                    "failure_stage"
                                                ]
                                            ),
                                            "failure_detail": (
                                                promotion_evidence[
                                                    "failure_detail"
                                                ]
                                            ),
                                            "retained_worker_folder": (
                                                retained_worker_folder
                                            ),
                                            "promotion_failure": (
                                                promotion_evidence
                                            ),
                                        }
                                    )
                                    execution_details_by_plan[plan_num] = (
                                        details
                                    )
                                    if not promotion_evidence.get(
                                        "rollback_confirmed",
                                        False,
                                    ):
                                        promotion_integrity_lost = True
                                        promotion_integrity_failure = (
                                            promotion_evidence
                                        )
                                        break
                                    continue
                                copied_destinations_by_plan[plan_num] = list(
                                    promotion_evidence[
                                        "copied_destination_paths"
                                    ]
                                )
                                consolidated_artifact_count += len(
                                    copied_destinations_by_plan[plan_num]
                                )
                                if geometry_source is not None:
                                    promoted_geometry_numbers.add(
                                        geometry_number
                                    )
                                promoted_plan_numbers.add(plan_num)

                            if promotion_integrity_lost:
                                worker_must_be_retained = True
                                failure_detail = (
                                    "A plan promotion could not prove exact "
                                    "destination rollback; refusing later "
                                    "publication"
                                )
                                for plan_num in assigned_plan_numbers:
                                    if (
                                        execution_results.get(plan_num, False)
                                        and plan_num
                                        not in promoted_plan_numbers
                                    ):
                                        execution_results[plan_num] = False
                                        details = dict(
                                            execution_details_by_plan.get(
                                                plan_num,
                                                {},
                                            )
                                        )
                                        details.update(
                                            {
                                                "failure_stage": (
                                                    "destination_promotion_aborted_unrestored"
                                                ),
                                                "failure_detail": (
                                                    failure_detail
                                                ),
                                                "retained_worker_folder": (
                                                    retained_worker_folder
                                                ),
                                                "promotion_failure": (
                                                    promotion_integrity_failure
                                                ),
                                            }
                                        )
                                        execution_details_by_plan[
                                            plan_num
                                        ] = details
                             
                            # Add another small delay before removal
                            time.sleep(1)

                            if worker_must_be_retained:
                                logger.warning(
                                    "Retained worker folder after a plan "
                                    "promotion failure: %s",
                                    worker_folder,
                                )
                                break

                            # Try to remove the worker folder
                            current_failure_stage = "worker_folder_cleanup"
                            current_plan_number = None
                            if worker_folder.exists():
                                if not RasUtils.remove_with_retry(worker_folder, ras_object=None):
                                    raise PermissionError(f"Unable to remove worker folder: {worker_folder}")
                            break  # If successful, break the retry loop
                            
                        except PermissionError as pe:
                            if retry == max_retries - 1:  # If this was the last retry
                                logger.error(f"Failed to move/remove files after {max_retries} attempts: {str(pe)}")
                                raise
                            time.sleep(2 ** retry)  # Exponential backoff
                            continue
                            
                except Exception as e:
                    worker_must_be_retained = True
                    failure_detail = f"{type(e).__name__}: {e}"
                    for plan_num in assigned_plan_numbers:
                        details = dict(
                            execution_details_by_plan.get(plan_num, {})
                        )
                        details["retained_worker_folder"] = (
                            retained_worker_folder
                        )
                        if (
                            execution_results.get(plan_num, False)
                            and plan_num not in promoted_plan_numbers
                        ):
                            execution_results[plan_num] = False
                            plan_failure_stage = (
                                current_failure_stage
                                if plan_num == current_plan_number
                                else "destination_promotion_aborted"
                            )
                            details.update(
                                {
                                    "failure_stage": plan_failure_stage,
                                    "failure_detail": failure_detail,
                                    "promotion_failure": {
                                        "exception_type": type(e).__name__,
                                        "detail": failure_detail,
                                        "source_path": (
                                            str(current_source_path)
                                            if plan_num
                                            == current_plan_number
                                            and current_source_path is not None
                                            else None
                                        ),
                                        "destination_path": (
                                            str(current_destination_path)
                                            if plan_num
                                            == current_plan_number
                                            and current_destination_path
                                            is not None
                                            else None
                                        ),
                                        "copied_destination_paths": list(
                                            copied_destinations_by_plan.get(
                                                plan_num,
                                                [],
                                            )
                                        ),
                                        "partial_promotion_possible": bool(
                                            copied_destinations_by_plan.get(
                                                plan_num,
                                                [],
                                            )
                                        ),
                                    },
                                }
                            )
                        elif current_failure_stage == "worker_folder_cleanup":
                            details["worker_cleanup_failure"] = {
                                "exception_type": type(e).__name__,
                                "detail": failure_detail,
                            }
                        execution_details_by_plan[plan_num] = details
                    logger.error(f"Error moving results from {worker_folder} to {final_dest_folder}: {str(e)}")
                finally:
                    if worker_must_be_retained:
                        for plan_num in assigned_plan_numbers:
                            details = dict(
                                execution_details_by_plan.get(plan_num, {})
                            )
                            details["retained_worker_folder"] = (
                                retained_worker_folder
                            )
                            execution_details_by_plan[plan_num] = details

            if promotion_lock_lease is not None:
                if not RasCmdr._release_destination_promotion_lock(
                    promotion_lock_lease
                ):
                    logger.warning(
                        "Did not remove destination promotion lock because "
                        "ownership could not be reverified: %s",
                        promotion_lock_evidence.get("lock_path"),
                    )
                promotion_lock_lease = None

            logger.info(
                "Consolidated %s worker artifact(s) to %s",
                consolidated_artifact_count,
                final_dest_folder.name
            )
            logger.debug(f"Consolidated worker artifacts to destination path: {final_dest_folder}")

            # When dest_folder is used, re-initialize ras_obj from dest_folder
            # This ensures results_df reflects results in the destination folder
            if dest_folder is not None:
                try:
                    ras_obj.initialize(
                        final_dest_folder,
                        ras_obj.ras_exe_path,
                        **_copied_prj_init_kwargs(
                            final_dest_folder, ras_obj.prj_file
                        ),
                    )
                    logger.info("Re-initialized ras_object from destination folder: %s", final_dest_folder.name)
                    logger.debug(f"Re-initialized ras_object from destination path: {final_dest_folder}")
                except Exception as e:
                    logger.critical(f"Failed to re-initialize ras_object from destination folder: {str(e)}")

            RasCmdr._log_execution_results(execution_results)

            ras_obj = ras_object or ras
            try:
                ras_obj.plan_df = ras_obj.get_plan_entries()
                ras_obj.geom_df = ras_obj.get_geom_entries()
                ras_obj.flow_df = ras_obj.get_flow_entries()
                ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
                ras_obj.update_results_df(plan_numbers=list(execution_results.keys()))
            except Exception as e_refresh:
                logger.warning(
                    "Error refreshing DataFrames after compute_parallel: %s. "
                    "Using cached plan metadata and expected result paths.",
                    e_refresh,
                )
                try:
                    RasCmdr._update_results_from_cached_plan_entries(
                        ras_obj,
                        list(execution_results.keys()),
                        project_folder=final_dest_folder,
                        project_name=ras_obj.project_name,
                        plan_entries=filtered_plan_entries,
                    )
                except Exception as e_results:
                    logger.error(
                        "Could not summarize parallel results after refresh "
                        "failure: %s",
                        e_results,
                    )

            # Extract results_df rows for executed plans
            _results_df = pd.DataFrame()
            try:
                plan_nums = list(execution_results.keys())
                if hasattr(ras_obj, 'results_df') and ras_obj.results_df is not None and len(ras_obj.results_df) > 0:
                    mask = ras_obj.results_df['plan_number'].isin(plan_nums)
                    if mask.any():
                        _results_df = ras_obj.results_df[mask].copy()
            except Exception as e:
                logger.debug(f"Could not extract results_df for parallel plans: {e}")

            for plan_num in execution_results:
                execution_details_by_plan.setdefault(plan_num, {})
            return ComputeParallelResult(
                execution_results=execution_results,
                results_df=_results_df,
                execution_details_by_plan=execution_details_by_plan,
            )

        except Exception as e:
            if not workers_started:
                # Documented pre-flight errors (ValueError, FileNotFoundError,
                # PermissionError, ...) must reach the caller; returning an
                # empty result would look like "no plan failed".
                logger.error(f"compute_parallel failed before execution: {str(e)}")
                raise
            logger.critical(f"Error in compute_parallel: {str(e)}")
            for plan_num in filtered_plan_numbers:
                execution_results.setdefault(plan_num, False)
                execution_details_by_plan.setdefault(plan_num, {})
            return ComputeParallelResult(
                execution_results=execution_results,
                execution_details_by_plan=execution_details_by_plan,
            )
        finally:
            try:
                if promotion_lock_lease is not None:
                    if not RasCmdr._release_destination_promotion_lock(
                        promotion_lock_lease
                    ):
                        logger.warning(
                            "Preserved destination promotion lock after ownership "
                            "verification failed: %s",
                            promotion_lock_lease.get("path"),
                        )
            finally:
                destination_lease.release()

    @staticmethod
    @log_call
    def compute_test_mode(
        plan_number: Union[str, Number, List[Union[str, Number]], None] = None,
        dest_folder_suffix="[Test]",
        clear_geompre=False,
        force_geompre: bool = False,
        force_rerun: bool = False,
        num_cores=None,
        ras_object=None,
        overwrite_dest=False,
        skip_existing: bool = False,
        verify: bool = False,
        *,
        acknowledge_bridge_reprocess: bool = False,
    ) -> 'ComputeParallelResult':
        """
        Execute HEC-RAS plans sequentially in a separate test folder.

        This function creates a separate test folder, copies the project there, and executes
        the specified plans in sequential order. It's useful for batch processing plans that
        need to be run in a specific order or when you want to ensure consistent resource usage.

        Result publication uses the same fail-closed global process gate,
        cooperative destination lock, and per-plan staged transaction as
        ``compute_parallel``. On refusal or failure, the fresh test folder is
        retained and its exact recovery path is recorded in
        ``execution_details_by_plan``. If exact destination rollback cannot be
        proved, later plan publication is refused and the hidden transaction
        backups remain available for recovery.

        Args:
            plan_number (Union[str, Number, List[Union[str, Number]], None], optional): Plan number or list of plan numbers to execute (e.g., "01", 1, 1.0, or ["01", 2]).
                If None, all plans will be executed. Default is None.
                Recommended to use two-digit strings for plan numbers for consistency (e.g., "01" instead of 1).
            dest_folder_suffix (str, optional): Suffix to append to the test folder name.
                Defaults to "[Test]".
                The test folder is always created in the project folder's parent directory.
            clear_geompre (bool, optional): Whether to clear geometry preprocessor files (.c## files).
                Defaults to False.
                Set to True when geometry has been modified to force recomputation.
            force_geompre (bool, optional): Force full geometry reprocessing. Defaults to False.
                Clears the cached preprocessor tables inside each plan's .g##.hdf (in place,
                preserving the land cover / terrain association) and the .c## files, then
                rebuilds the tables via RasProcess.exe. Best effort: if RasProcess.exe is
                unavailable the cleared tables are re-derived by the solver during the run.
                Implies force_rerun for each plan, since the currency check cannot detect changes
                to the cached .g##.hdf or to the land cover sidecars that feed it.
            force_rerun (bool, optional): Force execution even if results are current. Defaults to False.
                When False (default), checks file modification times and skips if results are current.
            num_cores (int, optional): Number of cores to use for each plan.
                If None, the current setting in the plan file is not changed. Default is None.
                For sequential execution, 4-8 cores often provides good performance.
            ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
                Useful when working with multiple projects simultaneously.
            overwrite_dest (bool, optional): If True, overwrite the destination folder if it exists.
                Defaults to False.
                Set to True to replace an existing test folder with the same name.
            skip_existing (bool, optional): If True, skip plans whose selected
                engine result family already verifies. Defaults to False.
                Skipped plans are marked as successful (True) in results. Check happens in test folder.
            verify (bool, optional): If True, verify each selected result family
                after execution. Defaults to False.
                Plans that fail verification are marked False in results.
            acknowledge_bridge_reprocess (bool, optional): Passed to
                ``compute_plan`` for every plan. Defaults to False.

        Returns:
            ComputeParallelResult: Result object backward compatible with Dict[str, bool].
                ``execution_results``: Dict of plan numbers to success booleans.
                ``results_df``: DataFrame with results_df rows for executed plans.
                ``execution_details_by_plan``: JSON-safe execution details
                keyed by plan number, or an empty object when unavailable.
                Existing code like ``for plan, ok in results.items():`` still works.
                When skip_existing=True, skipped plans return True.
                When verify=True, plans failing verification return False.

        Raises:
            ValueError: If the destination folder already exists, is not empty, and overwrite_dest is False.
            RuntimeError: If another RAS Commander run uses the test folder. Nothing is deleted.
            FileNotFoundError: If project files cannot be found.
            PermissionError: If there are issues accessing or writing to folders.

        Examples:
            # Run all plans sequentially
            RasCmdr.compute_test_mode()

            # Run a specific plan
            RasCmdr.compute_test_mode(plan_number="01")

            # Run multiple specific plans
            RasCmdr.compute_test_mode(plan_number=["01", "03", "05"])

            # Run plans with a custom folder suffix
            RasCmdr.compute_test_mode(dest_folder_suffix="[SequentialRun]")

            # Run plans with a specific number of cores
            RasCmdr.compute_test_mode(num_cores=4)

            # Resume interrupted test run - skip completed plans
            RasCmdr.compute_test_mode(skip_existing=True)

            # Run with verification of successful completion
            RasCmdr.compute_test_mode(verify=True)

            # Run specific plans with multiple options
            RasCmdr.compute_test_mode(
                plan_number=["01", "02"],
                dest_folder_suffix="[SpecificSequential]",
                clear_geompre=True,
                num_cores=6,
                overwrite_dest=True,
                verify=True
            )

        Notes:
            - This function was created to replicate the original HEC-RAS command line -test flag,
                which does not work in recent versions of HEC-RAS.

            - Key differences from other compute functions:
                * compute_plan: Runs a single plan, with option for destination folder
                * compute_parallel: Runs multiple plans simultaneously in worker folders
                * compute_test_mode: Runs multiple plans sequentially in a single test folder

            - Use cases:
                * Running plans in a specific order
                * Ensuring consistent resource usage
                * Easier debugging (one plan at a time)
                * Isolated test environment

            - Performance considerations:
                * Sequential execution is generally slower overall than parallel execution
                * Each plan gets consistent resource usage
                * Execution time scales linearly with the number of plans

            - Promotion is all-or-none for the successful candidate plans.
                Before copying any plan or shared geometry artifact,
                ras-commander holds a cooperative destination lock and requires
                a complete, globally empty strict HEC-RAS process inventory. A
                refusal marks every candidate unsuccessful and retains the test
                folder; its exact recovery path and gate evidence are recorded
                in ``execution_details_by_plan``. The lock coordinates
                ras-commander promotions, but cannot close the race with a
                manually launched HEC-RAS GUI/process after the process scan.

            - Missing results, rejected/failed copies, and finalization errors
                retain the test folder and record its exact path plus structured
                failure evidence. Supporting artifacts are copied before the
                primary result; any already copied paths are reported when a
                later failure makes partial promotion possible.

            - This function updates the RAS object's dataframes (plan_df, geom_df, etc.) after execution.

            - skip_existing checks the TEST folder after copying. This allows resuming interrupted test runs.

            - verify is passed through to compute_plan() for each plan execution.
        """
        if not isinstance(acknowledge_bridge_reprocess, bool):
            raise ValueError("acknowledge_bridge_reprocess must be a bool")
        bridge_options = (
            {"acknowledge_bridge_reprocess": True}
            if acknowledge_bridge_reprocess else {}
        )
        _require_process_supervision("RasCmdr.compute_test_mode()")
        destination_lease = DestinationLease("RasCmdr.compute_test_mode")
        promotion_lock_lease: Optional[Dict[str, Any]] = None
        try:
            ras_obj = ras_object or ras
            ras_obj.check_initialized()
            
            logger.info("Starting the compute_test_mode...")
               
            project_folder = Path(ras_obj.project_folder)

            if not project_folder.exists():
                logger.error(f"Project folder '{project_folder}' does not exist.")
                return ComputeParallelResult()

            compute_folder = project_folder.parent / f"{project_folder.name} {dest_folder_suffix}"
            logger.info("Creating test folder: %s", compute_folder.name)
            logger.debug(f"Creating test folder path: {compute_folder}")

            if RasUtils._same_location(compute_folder, project_folder):
                error_msg = (
                    f"Compute folder '{compute_folder}' is the active project "
                    "folder. Choose a non-empty dest_folder_suffix; the "
                    "project folder is never removed or overwritten."
                )
                logger.error(error_msg)
                raise ValueError(error_msg)

            destination_lease.acquire(compute_folder, clearing=overwrite_dest)
            if compute_folder.exists():
                if overwrite_dest:
                    release_native_sessions(compute_folder)
                    shutil.rmtree(compute_folder)
                    logger.info("Compute folder exists; overwriting as requested: %s", compute_folder.name)
                    logger.debug(f"Overwriting compute folder: {compute_folder}")
                elif any(compute_folder.iterdir()):
                    error_msg = (
                        f"Compute folder '{compute_folder}' exists and is not empty. "
                        "Use overwrite_dest=True to overwrite."
                    )
                    logger.error(error_msg)
                    raise ValueError(error_msg)

            try:
                copy_project_folder(project_folder, compute_folder, ras_obj.prj_file)
                logger.info("Copied project folder to compute folder: %s", compute_folder.name)
                logger.debug(f"Copied project folder to compute folder path: {compute_folder}")
            except Exception as e:
                logger.critical(f"Error occurred while copying project folder: {str(e)}")
                return ComputeParallelResult()

            try:
                compute_ras = RasPrj()
                compute_ras.initialize(
                    compute_folder,
                    ras_obj.ras_exe_path,
                    **_copied_prj_init_kwargs(
                        compute_folder, ras_obj.prj_file
                    ),
                )
                _inherit_ras_version(compute_ras, ras_obj)
                compute_prj_path = compute_ras.prj_file
                execution_result_format = infer_execution_result_format(
                    compute_ras
                )
                logger.info("Initialized RAS project in compute folder: %s", compute_folder.name)
                logger.debug(f"Initialized RAS project file in compute folder: {compute_prj_path}")
            except Exception as e:
                logger.critical(f"Error initializing RAS project in compute folder: {str(e)}")
                return ComputeParallelResult()

            if not compute_prj_path:
                logger.error("Project file not found.")
                return ComputeParallelResult()

            logger.debug("Getting plan entries...")
            try:
                ras_compute_plan_entries = compute_ras.plan_df
                logger.debug("Retrieved plan entries successfully.")
            except Exception as e:
                logger.critical(f"Error retrieving plan entries: {str(e)}")
                return ComputeParallelResult()

            ras_compute_plan_entries = RasCmdr._filter_plan_entries(
                ras_compute_plan_entries,
                plan_number
            )

            execution_results = {}
            execution_details_by_plan: Dict[str, Dict[str, Any]] = {}
            # Set when a plan run cannot prove its solver stopped. The test
            # folder is then never reused, published from, or deleted.
            test_folder_unsafe_plan: Optional[str] = None
            logger.info("Running selected plans sequentially...")
            for _, plan in ras_compute_plan_entries.iterrows():
                current_plan_number = plan["plan_number"]
                if test_folder_unsafe_plan is not None:
                    execution_results[current_plan_number] = False
                    execution_details_by_plan[current_plan_number] = {
                        "calculation_attempted": False,
                        "failure_stage": "worker_reuse_blocked",
                        "failure_detail": (
                            f"Plan {test_folder_unsafe_plan} did not confirm "
                            "solver shutdown in the shared test folder"
                        ),
                    }
                    continue
                artifact_paths = get_plan_result_artifact_paths(
                    current_plan_number,
                    ras_object=compute_ras,
                )
                mixed_results = (
                    artifact_paths.hdf.is_file()
                    and artifact_paths.legacy_output.is_file()
                )
                verified_skip = (
                    skip_existing
                    and not mixed_results
                    and RasCmdr._verify_result(
                        current_plan_number,
                        compute_ras,
                        output_format=execution_result_format,
                        check_errors=False,
                    )
                )
                if not verified_skip:
                    _remove_plan_execution_artifacts(
                        current_plan_number,
                        result_format="both",
                        include_message_sidecars=True,
                        ras_object=compute_ras,
                    )
                    from .RasCurrency import RasCurrency
                    RasCurrency._warn_unreachable_staged_dss(
                        current_plan_number, ras_obj, compute_folder
                    )
                start_time = time.time()
                try:
                    compute_result = RasCmdr.compute_plan(
                        current_plan_number,
                        ras_object=compute_ras,
                        clear_geompre=clear_geompre,
                        force_geompre=force_geompre,
                        force_rerun=True,  # Always force execution in test folder - bypass broken smart skip from copytree timestamp preservation
                        num_cores=num_cores,
                        skip_existing=skip_existing,  # Still respected (skip_existing check happens before force_rerun check)
                        verify=verify,
                        **bridge_options,
                    )
                    # Extract bool from ComputeResult for execution_results dict
                    execution_results[current_plan_number] = bool(compute_result)
                    details = getattr(compute_result, "execution_details", None)
                    execution_details_by_plan[current_plan_number] = (
                        dict(details) if isinstance(details, dict) else {}
                    )
                    if RasCmdr._execution_left_folder_unsafe(
                        execution_details_by_plan[current_plan_number]
                    ):
                        test_folder_unsafe_plan = current_plan_number
                    if compute_result:
                        logger.debug(f"Successfully computed plan {current_plan_number}")
                    else:
                        logger.error(f"Failed to compute plan {current_plan_number}")
                except Exception as e:
                    # An unexpected escape cannot establish whether the
                    # folder is safe to reuse.
                    execution_results[current_plan_number] = False
                    execution_details_by_plan[current_plan_number] = {
                        "failure_stage": "worker_execution_exception",
                        "failure_type": type(e).__name__,
                        "failure_detail": str(e),
                    }
                    test_folder_unsafe_plan = current_plan_number
                    logger.error(f"Error computing plan {current_plan_number}: {str(e)}")
                finally:
                    end_time = time.time()
                    run_time = end_time - start_time
                    logger.debug(f"Total run time for plan {current_plan_number}: {run_time:.2f} seconds")

            logger.info("All selected plans have been executed.")

            # Promote only artifacts owned by plans that actually succeeded.
            # The previous broad *.hdf copy could publish unrelated or stale
            # results from the copied test project.
            logger.info(
                "Consolidating successful plan artifacts from test folder "
                "back to original project folder"
            )
            logger.debug(
                "Consolidating plan artifacts from %s back to %s",
                compute_folder,
                project_folder,
            )
            artifact_files_copied = 0
            retained_test_folder = str(
                RasUtils.safe_resolve(compute_folder)
            )
            if test_folder_unsafe_plan is not None:
                for current_plan_number in execution_results:
                    execution_results[current_plan_number] = False
                    details = execution_details_by_plan.setdefault(
                        current_plan_number, {}
                    )
                    details["retained_test_folder"] = retained_test_folder
                    details["worker_folder_unsafe"] = True
                    details.setdefault("failure_stage", "worker_not_quiescent")
                logger.critical(
                    "Retained unsafe test folder because plan %s did not "
                    "confirm solver shutdown; no results were published and "
                    "no further plans ran there: %s",
                    test_folder_unsafe_plan,
                    compute_folder,
                )
            promotion_candidates = sorted(
                plan_number
                for plan_number, succeeded in execution_results.items()
                if succeeded
            )
            promotion_allowed = True
            promotion_gate_evidence: Dict[str, Any] = {}
            promotion_lock_evidence: Dict[str, Any] = {}
            if promotion_candidates:
                (
                    promotion_lock_lease,
                    promotion_lock_evidence,
                ) = RasCmdr._acquire_destination_promotion_lock(
                    project_folder=project_folder,
                    project_name=ras_obj.project_name,
                )
                if promotion_lock_lease is None:
                    promotion_allowed = False
                    promotion_gate_evidence = {
                        "complete": False,
                        "quiescence_confirmed": None,
                        "destination_folder": str(project_folder),
                        "project_path": str(
                            project_folder / f"{ras_obj.project_name}.prj"
                        ),
                        "plan_inventories": {},
                        "blocked_plan_numbers": [],
                        "global_processes": [],
                        "query_errors": [],
                        "resolution_errors": [],
                        "promotion_lock": promotion_lock_evidence,
                    }
                else:
                    (
                        promotion_allowed,
                        promotion_gate_evidence,
                    ) = RasCmdr._destination_promotion_process_gate(
                        promotion_candidates,
                        project_folder=project_folder,
                        project_name=ras_obj.project_name,
                    )
                    promotion_gate_evidence["promotion_lock"] = (
                        promotion_lock_evidence
                    )
            retain_test_folder = (
                not promotion_allowed or test_folder_unsafe_plan is not None
            )
            if not promotion_allowed:
                promotion_candidate_set = set(promotion_candidates)
                for current_plan_number in execution_results:
                    details = dict(
                        execution_details_by_plan.get(
                            current_plan_number,
                            {},
                        )
                    )
                    details["retained_test_folder"] = retained_test_folder
                    if current_plan_number in promotion_candidate_set:
                        execution_results[current_plan_number] = False
                        details["failure_stage"] = (
                            "destination_promotion_process_gate"
                        )
                        details["destination_promotion_process_gate"] = (
                            promotion_gate_evidence
                        )
                    execution_details_by_plan[current_plan_number] = details
                logger.error(
                    "Refused the entire test-mode result promotion because "
                    "destination exact-plan quiescence was not proved: %s",
                    promotion_gate_evidence,
                )
            promotion_integrity_lost = False
            promotion_integrity_failure: Dict[str, Any] = {}
            promoted_geometry_numbers: set[str] = set()
            for current_plan_number, succeeded in execution_results.items():
                if not succeeded:
                    continue
                if promotion_integrity_lost:
                    execution_results[current_plan_number] = False
                    retain_test_folder = True
                    failure_detail = (
                        "A prior plan promotion could not prove exact "
                        "destination rollback; refusing later publication"
                    )
                    details = dict(
                        execution_details_by_plan.get(
                            current_plan_number,
                            {},
                        )
                    )
                    details.update(
                        {
                            "failure_stage": (
                                "destination_promotion_aborted_unrestored"
                            ),
                            "failure_detail": failure_detail,
                            "retained_test_folder": retained_test_folder,
                            "promotion_failure": (
                                promotion_integrity_failure
                            ),
                        }
                    )
                    execution_details_by_plan[
                        current_plan_number
                    ] = details
                    continue

                try:
                    artifact_paths = get_plan_result_artifact_paths(
                        current_plan_number,
                        ras_object=compute_ras,
                    )
                    primary_result = (
                        artifact_paths.hdf
                        if execution_result_format == "hdf"
                        else artifact_paths.legacy_output
                    )
                    source_sidecars = [
                        path
                        for path in artifact_paths.message_sidecars
                        if path.is_file()
                    ]
                    geometry_number = RasCmdr._get_plan_geometry_number(
                        ras_compute_plan_entries,
                        current_plan_number,
                    )
                    geometry_source = None
                    if (
                        geometry_number
                        and geometry_number not in promoted_geometry_numbers
                    ):
                        geometry_hdf = (
                            compute_folder
                            / f"{compute_ras.project_name}.g"
                            f"{geometry_number}.hdf"
                        )
                        if geometry_hdf.is_file():
                            geometry_source = geometry_hdf
                    (
                        promotion_succeeded,
                        promotion_evidence,
                    ) = RasCmdr._publish_plan_artifacts_transaction(
                        current_plan_number,
                        source_primary=primary_result,
                        source_sidecars=source_sidecars,
                        geometry_source=geometry_source,
                        output_format=execution_result_format,
                        ras_object=ras_obj,
                        destination_folder=project_folder,
                        project_name=compute_ras.project_name,
                    )
                except Exception as exc:
                    promotion_succeeded = False
                    promotion_evidence = {
                        "failure_stage": (
                            "destination_promotion_inventory"
                        ),
                        "failure_detail": f"{type(exc).__name__}: {exc}",
                        "exception_type": type(exc).__name__,
                        "source_path": None,
                        "destination_path": None,
                        "transaction_path": None,
                        "retained_transaction_path": None,
                        "copied_destination_paths": [],
                        "rollback_attempted": False,
                        "rollback_confirmed": True,
                        "rollback_errors": [],
                        "partial_promotion_possible": False,
                    }
                if not promotion_succeeded:
                    execution_results[current_plan_number] = False
                    retain_test_folder = True
                    details = dict(
                        execution_details_by_plan.get(
                            current_plan_number,
                            {},
                        )
                    )
                    details.update(
                        {
                            "failure_stage": promotion_evidence[
                                "failure_stage"
                            ],
                            "failure_detail": promotion_evidence[
                                "failure_detail"
                            ],
                            "retained_test_folder": retained_test_folder,
                            "promotion_failure": promotion_evidence,
                        }
                    )
                    execution_details_by_plan[
                        current_plan_number
                    ] = details
                    if not promotion_evidence.get(
                        "rollback_confirmed",
                        False,
                    ):
                        promotion_integrity_lost = True
                        promotion_integrity_failure = promotion_evidence
                    logger.error(
                        "Failed to promote plan %s artifacts: %s",
                        current_plan_number,
                        promotion_evidence["failure_detail"],
                    )
                    continue
                artifact_files_copied += len(
                    promotion_evidence["copied_destination_paths"]
                )
                if geometry_source is not None:
                    promoted_geometry_numbers.add(geometry_number)

            if promotion_lock_lease is not None:
                if not RasCmdr._release_destination_promotion_lock(
                    promotion_lock_lease
                ):
                    logger.warning(
                        "Did not remove destination promotion lock because "
                        "ownership could not be reverified: %s",
                        promotion_lock_evidence.get("lock_path"),
                    )
                promotion_lock_lease = None

            logger.info(
                "Consolidated %s plan artifact file(s) to the original project",
                artifact_files_copied,
            )

            # A refused promotion retains the only freshly computed copy for
            # explicit user recovery/review.
            if not retain_test_folder:
                try:
                    release_native_sessions(compute_folder)
                    shutil.rmtree(compute_folder)
                    logger.info("Removed test folder: %s", compute_folder.name)
                    logger.debug(f"Removed test folder path: {compute_folder}")
                except Exception as e:
                    logger.warning(f"Failed to remove test folder {compute_folder}: {str(e)}")
            else:
                logger.warning(
                    "Retained computed test folder after promotion refusal "
                    "or failure: %s",
                    compute_folder,
                )

            logger.info("compute_test_mode completed.")

            RasCmdr._log_execution_results(execution_results)

            # Refresh DataFrames from original folder - HDF files are now there
            ras_obj.plan_df = ras_obj.get_plan_entries()
            ras_obj.geom_df = ras_obj.get_geom_entries()
            ras_obj.flow_df = ras_obj.get_flow_entries()
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
            if execution_result_format == "hdf":
                ras_obj.update_results_df(
                    plan_numbers=list(execution_results.keys())
                )

            # Extract results_df rows for executed plans
            _results_df = pd.DataFrame()
            try:
                plan_nums = list(execution_results.keys())
                if hasattr(ras_obj, 'results_df') and ras_obj.results_df is not None and len(ras_obj.results_df) > 0:
                    mask = ras_obj.results_df['plan_number'].isin(plan_nums)
                    if mask.any():
                        _results_df = ras_obj.results_df[mask].copy()
            except Exception as e:
                logger.debug(f"Could not extract results_df for test mode plans: {e}")

            for current_plan_number in execution_results:
                execution_details_by_plan.setdefault(current_plan_number, {})
            return ComputeParallelResult(
                execution_results=execution_results,
                results_df=_results_df,
                execution_details_by_plan=execution_details_by_plan,
            )

        except (DestinationInUseError, DestinationLeaseUnavailableError) as e:
            # An empty result would look like "no plan failed".
            logger.error(f"compute_test_mode failed before execution: {str(e)}")
            raise
        except Exception as e:
            logger.critical(f"Error in compute_test_mode: {str(e)}")
            return ComputeParallelResult()
        finally:
            try:
                if promotion_lock_lease is not None:
                    if not RasCmdr._release_destination_promotion_lock(
                        promotion_lock_lease
                    ):
                        logger.warning(
                            "Preserved destination promotion lock after ownership "
                            "verification failed: %s",
                            promotion_lock_lease.get("path"),
                        )
            finally:
                destination_lease.release()

    @staticmethod
    @log_call
    def compute_plan_precompiled(
        plan_number: Union[str, Number],
        dest_folder: Union[str, Path],
        ras_object: Optional['RasPrj'] = None,
        *,
        num_cores: Optional[int] = None,
        max_runtime: Optional[float] = None,
        disable_omp_affinity: bool = False,
    ) -> 'ComputeResult':
        """Run the HEC-RAS 7.0.2 Windows unsteady solver on compiled plan inputs.

        The source project must contain the plan's completed `.p##.tmp.hdf`
        and its `.b##` and `.x##` files. The solver reads the settings,
        geometry, and event conditions embedded in that bundle. A bundle older
        than the plan, geometry, or flow text file is rejected, so prepare a
        fresh one after editing them. Changes to other inputs, such as DSS
        records or the geometry HDF, are not detected.
        Use a portable clear-water plan with output paths relative to the
        project folder. The result contains the unsteady solver output. Use
        standard plan execution for detailed 1D post-processed profiles and
        launcher-level compute records.

        Inputs are checked before anything is copied, and a failed check raises.
        Once the isolated copy starts, a failure in staging, the solver, its
        verification, or publication returns an unsuccessful result instead.
        `execution_details` then names the `failure_stage` and the retained
        staging directory (`work_dir`).

        Args:
            plan_number: Unsteady plan number in the initialized project.
            dest_folder: New directory outside the source project. After
                verification it receives the staged project and solver output.
            ras_object: Initialized project. Defaults to the active project.
            num_cores: Override the solver core count in the staged HDF.
                Defaults to the counts recorded in the compiled HDF.
            max_runtime: Optional limit in seconds for the solver process.
            disable_omp_affinity: Disable Intel OpenMP affinity queries in the
                solver process, for example under Wine.

        Returns:
            ComputeResult: Solver completion status, with the engine identity,
            result path, and log path in `execution_details`. `result_scope`
            is always `unsteady_solver`. `completion_verified` is `None` on
            success because HEC-RAS did not run its complete process.
            `failure_stage` is `tcu_preflight` (the HEC-RAS Terms and
            Conditions are not accepted for this Windows user; nothing is
            checked or copied), `project_staging`, `unsteady_solver`, or
            `result_publication`.

        Raises:
            OSError: The Windows solver or a required input file is unavailable,
                or the staging directory cannot be created.
            ValueError: An argument is invalid, the destination exists, the
                runtime is unsupported, another HEC-RAS launch holds the source
                project, or the compiled bundle is incomplete, outdated,
                mismatched, or invalid.
        """
        import h5py

        from .RasApptainer import check_solver_ready
        from .RasPlan import _iter_plan_key_lines
        from ._single_plan_project import BACKUP_SUFFIX, CLAIM_SUFFIX, ras_release_tuple
        from .geom import GeomPreprocessor

        if not RasCmdr._is_windows():
            raise OSError("The compiled Windows solver requires Windows or Windows Python under Wine")
        timeout = RasCmdr._normalize_max_runtime(max_runtime)
        environment = RasCmdr._openmp_subprocess_env(None, disable_omp_affinity)
        cores = None if num_cores is None else RasCmdr._effective_linux_core_count(num_cores)
        project = ras_object if ras_object is not None else ras
        project.check_initialized()
        if RasCmdr._tcu_blocks_launch(project):
            # The same Terms and Conditions gate as compute_plan().
            return ComputeResult(False, completion_verified=False, execution_details={
                "engine": "precompiled_windows", "result_scope": "unsteady_solver",
                "failure_stage": "tcu_preflight", "failure_type": "TcuAcceptanceRequired",
                "failure_detail": "HEC-RAS Terms and Conditions acceptance was not confirmed",
            })
        ras_exe = Path(project.ras_exe_path)
        release = ras_release_tuple(ras_exe_path=ras_exe, ras_version=project.ras_version)
        if release != (7, 0, 2):
            raise ValueError("Compiled Windows execution requires HEC-RAS 7.0.2")
        executable, solver_hash = RasCmdr._resolve_executable_provenance(
            ras_exe.parent / "x64" / "RasUnsteady.exe"
        )

        number = RasUtils.normalize_ras_number(plan_number)
        plan = RasPlan.get_plan_path(number, ras_object=project)
        if plan is None:
            raise FileNotFoundError(f"Plan {number} was not found in the active project")
        if RasPlan.get_plan_flow_type(number, ras_object=project) != "Unsteady":
            raise ValueError(f"Plan {number} must be an unsteady flow plan")
        geometry = GeomPreprocessor._resolve_geometry_number(plan, number, project)
        flags = {
            "".join(key.casefold().split()): value.strip()
            for _, key, value in _iter_plan_key_lines(plan.read_text(encoding="latin-1").splitlines())
            if key.casefold().startswith("run ")
        }
        if any(flags.get(key, "0") != "0" for key in ("runsediment", "runwqnet", "runrasmapper")):
            raise ValueError("Compiled Windows execution requires clear-water flow with mapping disabled")
        root = Path(project.project_folder).resolve()
        destination = Path(dest_folder).resolve()
        if destination == root or root in destination.parents or destination.exists():
            raise ValueError("Use a new destination directory outside the source project")

        name = project.project_name

        def launch_marker(folder: Path) -> Optional[Path]:
            # HEC-RAS 7.0.2 launches temporarily list one plan in the project file.
            for suffix in (CLAIM_SUFFIX, BACKUP_SUFFIX):
                marker = folder / f"{name}.prj{suffix}"
                if marker.exists():
                    return marker
            return None

        marker = launch_marker(root)
        if marker is not None:
            raise ValueError(
                f"{marker.name} shows an active or unrecovered HEC-RAS launch in the source project"
            )
        compiled = root / f"{plan.name}.tmp.hdf"
        boundary = root / f"{name}.b{number}"
        geometry_input = root / f"{name}.x{geometry}"
        bundle = (compiled, boundary, geometry_input)
        for path in bundle:
            if not path.is_file() or not path.stat().st_size:
                raise FileNotFoundError(f"Required compiled plan input is missing or empty: {path.name}")

        def identity(path: Path) -> tuple[int, int]:
            status = path.stat()
            return status.st_size, status.st_mtime_ns

        bundle_identity = {path.name: identity(path) for path in bundle}
        flow = str(RasPlan.get_plan_value(plan, "Flow File", ras_object=project) or "").strip()
        geom_name, flow_name = f"{name}.g{geometry}", f"{name}.{flow}"
        oldest = min(bundle, key=lambda path: bundle_identity[path.name][1])
        text_inputs = (plan, root / geom_name, root / flow_name)
        for path in text_inputs:
            if not path.is_file():
                raise FileNotFoundError(f"Project file is missing: {path.name}")
        # Recorded once: the freshness check and the post-copy check use the
        # same identities, so an edit between them cannot pass either one.
        watched = [*bundle, root / f"{name}.prj", *text_inputs]
        watched_identity = {
            **bundle_identity,
            **{path.name: identity(path) for path in (root / f"{name}.prj", *text_inputs)},
        }
        for path in text_inputs:
            if watched_identity[path.name][1] > bundle_identity[oldest.name][1]:
                raise ValueError(f"{path.name} is newer than {oldest.name}. Preprocess the plan again.")
        for path in (boundary, geometry_input):
            with path.open(encoding="latin-1") as stream:
                if RasCmdr._ras_release_tuple(stream.readline()) != release:
                    raise ValueError(f"{path.name} must be compiled using HEC-RAS 7.0.2")
        for line in boundary.read_text(encoding="latin-1").splitlines():
            value = line.strip().strip('"')
            if value.casefold().endswith(".dss"):
                dss_path = Path(value)
                if dss_path.anchor or ".." in dss_path.parts:
                    raise ValueError(f"{boundary.name} requires project-relative DSS paths")
        if RasCmdr._tmp_hdf_ras_release(compiled) != release:
            raise ValueError(f"{compiled.name} must be compiled using HEC-RAS 7.0.2")
        with h5py.File(compiled, "r") as hdf:
            if "Results" in hdf:
                raise ValueError(f"{compiled.name} contains results already. Use a pre-solve HDF.")
            info = hdf.get("Plan Data/Plan Information")
            if info is None or info.attrs.get("Plan Filename") not in (plan.name, plan.name.encode()):
                raise ValueError(f"{compiled.name} does not identify the selected plan")
            if info.attrs.get("Geometry Filename") not in (geom_name, geom_name.encode()):
                raise ValueError(f"{compiled.name} does not identify the selected geometry")
            if info.attrs.get("Flow Filename") not in (flow_name, flow_name.encode()):
                raise ValueError(f"{compiled.name} does not identify the selected flow file")
            # Every plan that uses this geometry writes the same .x## file. Its
            # third line holds the short identifier of the plan that wrote it.
            short_id = info.attrs.get("Plan ShortID", b"")
            short_id = short_id.decode("latin-1") if isinstance(short_id, bytes) else str(short_id)
            lines = geometry_input.read_text(encoding="latin-1").splitlines()
            if len(lines) < 3 or lines[2].strip() != short_id.strip():
                raise ValueError(
                    f"{geometry_input.name} was compiled for another plan. Preprocess the plan again."
                )
            # Read again: a plan relabelled since initialization must count.
            reader = getattr(project, "get_plan_entries", None)
            plans = reader() if callable(reader) else getattr(project, "plan_df", None)
            if plans is not None and {"plan_number", "Geom File", "Short Identifier"} <= set(plans.columns):
                # The label is all .x## records; another plan with it is indistinguishable.
                def suffix(value: Any) -> str:
                    # "02" or "Project.g02" names the same geometry.
                    match = re.search(r"(\d+)\s*$", str(value))
                    return match.group(1).zfill(2) if match else ""

                sharing = [
                    suffix(row["plan_number"]) for _, row in plans.iterrows()
                    if suffix(row["plan_number"]) != number
                    and suffix(row["Geom File"]) == geometry
                    and str(row["Short Identifier"]).strip() == short_id.strip()
                ]
                if sharing:
                    raise ValueError(
                        f"Plans {', '.join([number, *sharing])} share geometry {geometry} and the "
                        f"short identifier {short_id.strip()!r}, so {geometry_input.name} cannot be "
                        "tied to one plan. Give each plan a unique short identifier."
                    )
            parameters = hdf.get("Plan Data/Plan Parameters")
            if parameters is None:
                raise ValueError(f"{compiled.name} is missing the compiled plan parameters")
            if cores is not None and not any(
                name in parameters.attrs for name in ("1D Cores", "2D Cores (per mesh)")
            ):
                raise ValueError(f"{compiled.name} has no solver core settings for num_cores to change")
        try:
            problems = check_solver_ready(compiled)
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError(f"{compiled.name} is not a readable compiled plan: {exc}") from exc
        if problems:
            raise ValueError(f"{compiled.name} is not ready for the unsteady solver: " + "; ".join(problems))

        destination.parent.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix=".ras-pre-", dir=destination.parent))
        result_hdf = work_dir / f"{plan.name}.hdf"
        staged = work_dir / compiled.name
        log = work_dir / f"_compute_precompiled_p{number}.log"
        details = {
            "engine": "precompiled_windows",
            "result_scope": "unsteady_solver",
            "selected_executable_path": str(executable),
            "selected_executable_sha256": solver_hash,
            "log_path": str(log),
            "work_dir": str(work_dir),
        }

        stage = "project_staging"
        try:
            shutil.copytree(root, work_dir, dirs_exist_ok=True, ignore=RasUtils.ignore_windows_reserved)
            for folder in (root, work_dir):
                marker = launch_marker(folder)
                if marker is not None:
                    raise RuntimeError(f"A HEC-RAS launch started while the project was being copied ({marker.name})")
            for path in watched:
                if any(identity(item) != watched_identity[path.name] for item in (path, work_dir / path.name)):
                    raise RuntimeError(f"{path.name} changed while the project was being copied")
            # Results and messages of an earlier run would read as part of this one.
            for stale in (
                result_hdf.name, f"{name}.O{number}", f"{name}.r{number}", f"{name}.bco{number}",
                f"{plan.name}.comp_msgs.txt", f"{plan.name}.computeMsgs.txt",
                f"{plan.name}.data_errors.txt", f"{plan.name}.data_warnings.txt",
                f"_compute_p{number}.log",
            ):
                (work_dir / stale).unlink(missing_ok=True)
            if cores is not None:
                details["compiled_cores"] = RasCmdr._set_linux_hdf_num_cores(staged, cores)
            solver_arguments = RasCmdr._native_solver_arguments(
                RasCmdr._linux_solver_arguments_for_release(release),
                tmp_hdf=staged, project_name=name, plan_number=number, geom_number=geometry,
            )

            stage = "unsteady_solver"
            with log.open("wb") as output:
                completed = subprocess.run(
                    [str(executable), *solver_arguments],
                    cwd=work_dir, env=environment, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout, check=False,
                )
            details["returncode"] = completed.returncode
            if completed.returncode:
                raise RuntimeError(f"RasUnsteady exited with code {completed.returncode}")
            success, reason = RasCmdr._validate_linux_solve(log, staged, number)
            if not success:
                raise RuntimeError(reason)
            with h5py.File(staged, "r") as hdf:
                summary = hdf.get("Results/Unsteady/Summary")
                if summary is None or summary.attrs.get("Solution") not in (
                    "Unsteady Finished Successfully", b"Unsteady Finished Successfully",
                ):
                    raise RuntimeError("The unsteady summary does not report successful completion")
                window = RasCmdr._inspect_simulation_window(hdf)
                if window["window_complete"] is not True:
                    raise RuntimeError(window["detail"])

            stage = "result_publication"
            release_native_sessions(work_dir)
            staged.replace(result_hdf)
            work_dir.rename(destination)
        except (
            AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError,
            subprocess.TimeoutExpired,
        ) as exc:
            detail = f"Missing entry {exc}" if isinstance(exc, KeyError) else str(exc)
            logger.error("Precompiled unsteady plan %s failed at %s. %s", number, stage, detail)
            details.update(failure_stage=stage, failure_detail=detail)
            return ComputeResult(False, completion_verified=False, execution_details=details)

        if "compiled_cores" in details:
            details["compiled_cores"]["path"] = str(destination / result_hdf.name)
        details.update(
            result_hdf=str(destination / result_hdf.name),
            log_path=str(destination / log.name),
            work_dir=str(destination),
        )
        return ComputeResult(True, execution_details=details)

    @staticmethod
    def _postprocess_precompiled(
        replay_folder: Union[str, Path],
        run_file: Union[str, Path],
        dest_folder: Union[str, Path],
        plan_number: Union[str, Number],
        ras_exe_path: Union[str, Path],
        *,
        generate_post_process: bool = True,
        max_runtime: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Replay HEC-RAS 7.0.2 1D post-processing on a precompiled result copy.

        Qualification helper for :meth:`compute_plan_precompiled`. It starts
        ``RasSteady.exe`` on the ``.r##`` run file and then, unless disabled,
        ``RasProcess.exe GeneratePostProcess``, as the HEC-RAS launcher does.
        ``RasSteady.exe`` opens ``.p##.hdf``; it does not read ``.p##.tmp.hdf``.
        It returns 0 when it cannot open that file.
        The launcher writes ``.r##`` after the unsteady solve and stores the
        computed flows in it. ``run_file`` must therefore come from a complete
        HEC-RAS run with the same solution. This helper cannot create it and
        does not check that the two solutions match.

        Returns:
            dict: ``result_hdf``, ``log_path``, and the arguments and return
            code of each entry in ``steps``. The replay folder is not changed.

        Raises:
            OSError: A required file is missing.
            ValueError: The destination exists, the release is not 7.0.2, the
                run file names an absolute path, or the result already holds
                post-processed profiles.
            RuntimeError: A step failed or wrote no post-processed profiles.
            subprocess.TimeoutExpired: A step exceeded ``max_runtime``.
        """
        import h5py

        from ._single_plan_project import ras_release_tuple

        timeout = RasCmdr._normalize_max_runtime(max_runtime)
        ras_exe = Path(ras_exe_path)
        if ras_release_tuple(ras_exe_path=ras_exe) != (7, 0, 2):
            raise ValueError("Post-processing replay requires HEC-RAS 7.0.2")
        steady, _ = RasCmdr._resolve_executable_provenance(ras_exe.parent / "x64" / "RasSteady.exe")
        process, _ = RasCmdr._resolve_executable_provenance(ras_exe.parent / "RasProcess.exe")
        number = RasUtils.normalize_ras_number(plan_number)
        replay, destination = Path(replay_folder).resolve(), Path(dest_folder).resolve()
        if destination == replay or replay in destination.parents or destination.exists():
            raise ValueError("Use a new destination directory outside the replay folder")
        results = sorted(replay.glob(f"*.p{number}.hdf"))
        if len(results) != 1:
            raise FileNotFoundError(f"Expected one plan {number} result HDF, found {len(results)}")
        with h5py.File(results[0], "r") as hdf:
            # RasSteady.exe can exit 0 without writing; old profiles would then pass.
            if "Results/Post Process" in hdf:
                raise ValueError(f"{results[0].name} already holds post-processed profiles")
        content = Path(run_file).read_bytes()
        if RasCmdr._ras_release_tuple(content[:80].decode("latin-1")) != (7, 0, 2):
            raise ValueError("The run file must be written by HEC-RAS 7.0.2")
        if re.search(rb"(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\[A-Za-z0-9]", content):
            raise ValueError("The run file names an absolute path and cannot be replayed elsewhere")

        shutil.copytree(replay, destination, ignore=RasUtils.ignore_windows_reserved)
        result_hdf = destination / results[0].name
        name = result_hdf.name[: -len(f".p{number}.hdf")]
        staged_run = destination / f"{name}.r{number}"
        staged_run.write_bytes(content)
        log = destination / f"_postprocess_precompiled_p{number}.log"
        steps: List[Dict[str, Any]] = []

        def run_step(executable: Path, *arguments: str) -> None:
            with log.open("ab") as output:
                completed = subprocess.run(
                    [str(executable), *arguments], cwd=destination, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout, check=False,
                )
            steps.append({
                "executable": executable.name, "arguments": list(arguments),
                "returncode": completed.returncode,
            })
            if completed.returncode:
                raise RuntimeError(f"{executable.name} exited with code {completed.returncode}")

        run_step(steady, str(staged_run))
        with h5py.File(result_hdf, "r") as hdf:
            if "Results/Post Process/Steady/Output" not in hdf:
                raise RuntimeError("RasSteady.exe wrote no post-processed profiles")
            units = hdf.attrs["Units System"]
        units = units.decode("latin-1") if isinstance(units, bytes) else str(units)
        if generate_post_process:
            run_step(process, "GeneratePostProcess", str(result_hdf), f"Units={units}")
        return {"result_hdf": str(result_hdf), "log_path": str(log), "steps": steps}

    @staticmethod
    @log_call
    def compute_plan_linux(
        plan_number: Union[str, Number],
        ras_exe_dir: Union[str, Path],
        ras_object=None,
        timeout_sec: Optional[int] = None,
        dos2unix: bool = True,
        num_cores: int = None,
        retry: bool = True,
        retry_delay_sec: int = 30,
    ) -> 'ComputeResult':
        """
        Execute a HEC-RAS plan using the native Linux RasUnsteady binary.

        Attribution: Execution pattern derived from ras-agent
        (https://github.com/gheistand/ras-agent) by Glenn Heistand / CHAMP —
        Illinois State Water Survey. See runner.py:run_job() for the original
        Linux RasUnsteady invocation pattern (subprocess, LD_LIBRARY_PATH,
        .tmp.hdf preparation, retry logic).

        This is Phase 2 of a two-phase Linux execution workflow:

        **Phase 1 (Windows)**: Preprocess the plan on Windows to generate
        .tmp.hdf, .b##, and .x## files. Use ``RasPreprocess.preprocess_plan()``
        to automate this step, or manually run HEC-RAS on Windows and kill
        after "Starting Unsteady Flow Computations" appears in the .bco log.

        **Phase 2 (Linux — this method)**: Execute the preprocessed plan
        using the native RasUnsteady binary.

        Prerequisites (must exist in project folder before calling):
            - {project}.p{plan_num}.tmp.hdf — preprocessed plan HDF
            - {project}.b{plan_num} — boundary conditions file
            - {project}.x{geom_num} — cross-section preprocessor file
            - {project}.c{geom_num} — non-empty computed-geometry file
              (releases before 6.3.1 only; see "Solver argument convention")

        Supported native Linux install (library) layouts, auto-detected from
        ``ras_exe_dir``:

        * **canonical (6.1, 6.3.1-7.x)** — ``RasUnsteady`` in ``ras_exe_dir`` with a
          ``libs/`` tree (``libs/``, ``libs/mkl/``, ``libs/rhel_8/``) beside it, in
          its parent, or — for HEC's 6.1 ``RAS_Linux_test_setup/Ras_v61/Release``
          layout — two levels up. When both ``libs/rhel_8`` and ``libs/centos_7``
          exist only ``rhel_8`` is used, matching HEC's ``run_unsteady.sh``.
        * **bin_ras (5.0.7)** — ``bin_ras/rasUnsteady64`` with libraries colocated
          in ``bin_ras/`` (no ``libs/`` tree). (CLB-886)

        Solver argument convention (independent of the library layout), selected
        from the plan ``*.tmp.hdf`` root ``File Version`` attribute (e.g.
        ``'HEC-RAS 6.1 ...'``), falling back to the install layout (``bin_ras`` →
        ``cfile``, otherwise ``tmphdf``) when the attribute is absent or unreadable:

        * **cfile** — releases before 6.3.1 (5.0.7, 6.1; 6.2/6.3 are treated the
          same): ``<engine> {proj}.c{geom} b{plan}`` with cwd = project folder.
          The non-empty ``.c{geom}`` file is required, and the compiled-HDF core
          attributes are not rewritten (``OMP_NUM_THREADS``/``MKL_NUM_THREADS``
          still carry ``num_cores``).
        * **tmphdf** — 6.3.1 and later: ``RasUnsteady {proj}.p{plan}.tmp.hdf x{geom}``.

        A ``bin_ras`` (5.0.7) engine refuses a tmp.hdf whose File Version is 6.3.1
        or later. Both conventions write results into the tmp.hdf, which is then
        promoted to ``{proj}.p{plan}.hdf``.

        Detection and binary resolution mirror
        :meth:`RasUtils._scan_native_linux_ras` (root ``RasUnsteady`` →
        ``bin_ras/{rasUnsteady64,RasUnsteady,rasUnsteady}``).

        The Linux RasUnsteady binary uses Fortran I/O conventions that require
        files to be accessible with a base name of "io" (e.g., io.b, io.X).
        This method creates temporary symlinks to satisfy this requirement.

        On a Windows host, the WSL adapter fails before solver launch unless
        Bash, ``setsid --wait``, ``/proc`` identity, durable sync, and process-
        group signalling are available. It atomically acquires a per-plan
        lease, launches the solver as a session/process-group leader, and
        publishes the lease token, its Linux PID, ``/proc`` start time, and
        process-group ID before ``exec``. Timeout or Python interruption starts
        a separate WSL recovery command that revalidates that exact identity
        before TERM/KILL and then proves the group empty. Opposing result
        families are deliberately not precleaned or finalized until
        quiescence is positive.
        Uncertain recovery preserves all outputs and the lease so a duplicate
        execution fails closed.

        Args:
            plan_number (Union[str, Number]): Plan number to execute (e.g., "01").
            ras_exe_dir (Union[str, Path]): HEC-RAS Linux install directory. For the
                canonical layout this holds ``RasUnsteady`` (with ``libs/`` beside it,
                in its parent, or two levels up for HEC's 6.1 distribution); for the
                5.0.7 layout it holds ``bin_ras/rasUnsteady64`` + its libraries.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ras.
            timeout_sec (int, optional): Maximum execution time in seconds.
                ``None`` (default) sets no time limit; a positive value bounds the run.
            dos2unix (bool): Convert CRLF→LF in text files before execution (default True).
            num_cores (int, optional): Number of cores. If specified, updates the
                plan file, sets OMP/MKL threads and, for 6.3.1+ (``tmphdf``) releases,
                the compiled ``*.tmp.hdf`` core attributes.
            retry (bool): Retry once on failure after retry_delay_sec (default True).
            retry_delay_sec (int): Seconds to wait before retry (default 30).

        Returns:
            ComputeResult: Result object with success bool and results_df_row.

        Raises:
            FileNotFoundError: If the RasUnsteady binary, .tmp.hdf, .b, or .x files
                are missing, or (pre-6.3.1 releases) the .c file is missing or empty.
            ValueError: If a ``bin_ras`` (5.0.7) engine is given a 6.3.1+ tmp.hdf.

        Example:
            >>> # Phase 1: Preprocess on Windows (generates .tmp.hdf, .b, .x)
            >>> # Phase 2: Execute on Linux
            >>> from ras_commander import init_ras_project, RasCmdr
            >>> init_ras_project("/home/user/model")
            >>> result = RasCmdr.compute_plan_linux(
            ...     "01", ras_exe_dir="/opt/hecras/6.7-beta5"
            ... )
        """
        # Reject an invalid explicit limit before any process or file work.
        timeout_sec = validate_time_limit(timeout_sec, "timeout_sec")
        ras_obj = ras_object if ras_object is not None else ras
        ras_obj.check_initialized()

        plan_num_str = RasUtils.normalize_ras_number(plan_number)

        ras_exe_dir_raw = str(ras_exe_dir)
        ras_exe_dir_posix = ras_exe_dir_raw.replace("\\", "/").rstrip("/")
        run_via_wsl = os.name == "nt" and ras_exe_dir_posix.startswith("/mnt/")

        if run_via_wsl:
            ras_exe = f"{ras_exe_dir_posix}/RasUnsteady"
            # WSL supports the canonical 6.x/7.x layout. Keep the same adapter
            # shape used by native Linux so prerequisite checks below do not
            # depend on which host launches RasUnsteady.
            layout = {
                "ras_exe": ras_exe,
                "needs_c_file": False,
                "lib_dirs": [],
                "label": "canonical (WSL)",
            }
            probe = subprocess.run(
                ["wsl", "test", "-x", ras_exe],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            if probe.returncode != 0:
                raise FileNotFoundError(
                    f"RasUnsteady binary not found or not executable in WSL at {ras_exe}. "
                    "Ensure HEC-RAS Linux binaries are installed and WSL can access them."
                )
        else:
            ras_exe_dir = Path(ras_exe_dir)
            layout = RasCmdr._resolve_linux_layout(ras_exe_dir)
            ras_exe = layout["ras_exe"]
            if not ras_exe.exists():
                raise FileNotFoundError(
                    f"Linux RasUnsteady binary not found under {ras_exe_dir} "
                    f"(looked for {ras_exe}). Ensure HEC-RAS Linux binaries are installed."
                )

        project_dir = Path(ras_obj.project_folder)
        project_name = ras_obj.project_name

        # Determine geometry number from plan file
        plan_path = RasPlan.get_plan_path(plan_num_str, ras_obj)
        # Resolve the geometry number from the plan file. Fail fast rather than
        # silently defaulting to "01" — running an unknown/wrong geometry would
        # produce results for the wrong model (CLB-884).
        geom_num = None
        try:
            plan_text = Path(plan_path).read_text(errors='replace')
            for line in plan_text.splitlines():
                if line.startswith("Geom File="):
                    geom_ref = line.split("=", 1)[1].strip()
                    # Extract number: "g04" → "04"
                    import re
                    m = re.search(r'(\d+)', geom_ref)
                    if m:
                        geom_num = m.group(1)
                    break
        except Exception as e:
            raise RuntimeError(
                f"Could not read the geometry reference from plan file {plan_path}: {e}. "
                f"Refusing to run Linux compute without a resolved geometry."
            )
        if geom_num is None:
            raise RuntimeError(
                f"Could not resolve a geometry number from plan file {plan_path} "
                f"(no parseable 'Geom File=' entry). Refusing to fall back to a default "
                f"geometry for Linux compute — that could silently run the wrong geometry."
            )

        # Verify prerequisite files exist
        tmp_hdf = project_dir / f"{project_name}.p{plan_num_str}.tmp.hdf"
        b_file = project_dir / f"{project_name}.b{plan_num_str}"
        x_file = project_dir / f"{project_name}.x{geom_num}"
        # Releases before 6.3.1 (5.0.7, 6.1) consume the computed-geometry ".c{geom}"
        # binary file and are invoked as `<engine> {proj}.c{geom} b{plan}` rather than
        # the 6.3.1+ `RasUnsteady {tmp.hdf} x{geom}` convention (CLB-886). The
        # convention follows the release that wrote the tmp.hdf, not the lib layout.
        c_file = project_dir / f"{project_name}.c{geom_num}"
        solver_arguments, solver_arguments_source = RasCmdr._select_linux_solver_arguments(
            tmp_hdf, layout
        )
        logger.info(
            "Plan %s: native solver argument convention %r (from %s)",
            plan_num_str,
            solver_arguments,
            solver_arguments_source,
        )

        missing = []
        if not tmp_hdf.exists():
            missing.append(f".p{plan_num_str}.tmp.hdf")
        if not b_file.exists():
            missing.append(f".b{plan_num_str}")
        if not x_file.exists():
            missing.append(f".x{geom_num}")
        if solver_arguments == "cfile":
            if not c_file.exists():
                missing.append(f".c{geom_num}")
            elif c_file.stat().st_size == 0:
                missing.append(f".c{geom_num} (empty)")

        if missing:
            raise FileNotFoundError(
                f"Missing prerequisite files for Linux execution ({layout['label']} layout, "
                f"{solver_arguments} solver arguments): "
                f"{', '.join(missing)}. "
                f"Run RasPreprocess.preprocess_plan() on Windows first (Phase 1). "
                f"See examples/510_linux_execution.ipynb for the complete workflow."
            )

        effective_num_cores = None
        # Set num_cores in both the text plan and the compiled execution HDF.
        # Native RasUnsteady reads the latter; changing only .p## leaves the
        # Phase-1 core count in force.
        if num_cores is not None:
            try:
                effective_num_cores = RasCmdr._effective_linux_core_count(num_cores)
                RasPlan.set_num_cores(
                    plan_path,
                    num_cores=effective_num_cores,
                    ras_object=ras_obj,
                )
                hdf_core_evidence = None
                # Pre-6.3.1 (cfile) releases are not known to carry the compiled-HDF
                # core attributes; their threads come from OMP/MKL_NUM_THREADS only.
                if solver_arguments == "tmphdf":
                    hdf_core_evidence = RasCmdr._set_linux_hdf_num_cores(
                        tmp_hdf,
                        effective_num_cores,
                    )
                logger.info(
                    "Configured %d native solver core(s) for plan %s%s",
                    effective_num_cores,
                    plan_num_str,
                    (
                        f" in {len(hdf_core_evidence['updated_attributes'])} "
                        "compiled-HDF attribute(s)"
                        if hdf_core_evidence is not None
                        else ""
                    ),
                )
            except Exception as e:
                raise RuntimeError(
                    f"Could not configure native solver cores for plan "
                    f"{plan_num_str}: {e}"
                ) from e

        if run_via_wsl:
            return RasCmdr._compute_plan_linux_via_wsl(
                ras_exe=str(ras_exe),
                ras_exe_dir=ras_exe_dir_posix,
                plan_number=plan_num_str,
                geom_num=geom_num,
                project_dir=project_dir,
                project_name=project_name,
                tmp_hdf=tmp_hdf,
                timeout_sec=timeout_sec,
                dos2unix=dos2unix,
                retry=retry,
                retry_delay_sec=retry_delay_sec,
                ras_obj=ras_obj,
                solver_arguments=solver_arguments,
            )

        # Build LD_LIBRARY_PATH — auto-detect library locations per layout:
        #   5.0.7:     libs live alongside the binary in bin_ras/
        #   6.3.1-6.5: libs/, libs/mkl/
        #   6.6-6.7:   libs/, libs/mkl/, libs/rhel_8/
        ld_path = RasCmdr._build_linux_ld_path(ras_exe_dir, layout)
        logger.info("Configured Linux library path for RasUnsteady")
        logger.debug(f"LD_LIBRARY_PATH: {ld_path}")

        # dos2unix text files
        if dos2unix:
            try:
                count = RasUtils.dos2unix(project_dir)
                logger.debug(f"dos2unix converted {count} files")
            except Exception as e:
                logger.warning(f"dos2unix failed: {e}")

        # Create Fortran io.* symlinks
        # RasUnsteady uses Fortran I/O that expects files named io.b, io.X, io.g, etc.
        io_links = []

        def _create_io_link(source: Path, io_name: str):
            """Create io.* symlink and track for cleanup."""
            link_path = project_dir / io_name
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            link_path.symlink_to(source.name)
            io_links.append(link_path)

        try:
            _create_io_link(b_file, "io.b")
            _create_io_link(x_file, "io.X")
            _create_io_link(x_file, "io.x")
            # Symlink all project files to io.* equivalents
            for f in project_dir.iterdir():
                if f.name.startswith(project_name + ".") and not f.name.startswith("io."):
                    suffix = f.name[len(project_name) + 1:]  # everything after "ProjectName."
                    io_name = f"io.{suffix}"
                    io_path = project_dir / io_name
                    if not io_path.exists() and not io_path.is_symlink():
                        _create_io_link(f, io_name)
            logger.debug(f"Created {len(io_links)} io.* symlinks")
        except OSError as e:
            logger.warning(f"Could not create io.* symlinks (may not be needed): {e}")

        max_attempts = 2 if retry else 1
        for attempt in range(1, max_attempts + 1):
            logger.info(f"Linux execution attempt {attempt}/{max_attempts} for plan {plan_num_str}")

            # Remove any leftover io.tmp.hdf from previous run
            io_tmp_hdf = project_dir / "io.tmp.hdf"
            if io_tmp_hdf.exists():
                io_tmp_hdf.unlink()

            env = os.environ.copy()
            env["LD_LIBRARY_PATH"] = ld_path
            if effective_num_cores is not None:
                env["OMP_NUM_THREADS"] = str(effective_num_cores)
                env["MKL_NUM_THREADS"] = str(effective_num_cores)

            log_path = project_dir / f"compute_linux_{plan_num_str}.log"
            success = False
            err_msg = ""
            attempt_launched = False
            proc = None

            try:
                start_time = time.time()
                ras_args = RasCmdr._native_solver_arguments(
                    solver_arguments,
                    tmp_hdf=tmp_hdf,
                    project_name=project_name,
                    plan_number=plan_num_str,
                    geom_number=geom_num,
                )
                with open(log_path, "w") as log_fh:
                    # Reassert modern result ownership immediately before
                    # every solver attempt, after log creation succeeds.
                    prepare_plan_execution_artifacts(
                        plan_num_str,
                        output_format="hdf",
                        ras_object=ras_obj,
                    )
                    proc = subprocess.Popen(
                        [str(ras_exe), *ras_args],
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        env=env,
                        cwd=str(project_dir),
                    )
                    attempt_launched = True
                try:
                    rc = proc.wait(timeout=timeout_sec)
                    end_time = time.time()
                    run_time = end_time - start_time
                    if rc == 0:
                        # RasUnsteady can exit 0 even when the solve failed in-band
                        # (e.g. "Unsteady flow encountered an error"). Validate the
                        # solver log and result HDF before declaring success so a bad
                        # result HDF is never promoted .tmp.hdf -> .hdf (CLB-882).
                        ok, reason = RasCmdr._validate_linux_solve(
                            log_path, tmp_hdf, plan_num_str
                        )
                        if ok:
                            success = True
                            logger.info(
                                f"RasUnsteady completed for plan {plan_num_str} "
                                f"in {run_time:.1f}s (exit code 0, validated)"
                            )
                        else:
                            success = False
                            err_msg = (
                                f"RasUnsteady exited 0 but the solve did not produce a "
                                f"valid result: {reason}"
                            )
                            logger.error(f"Plan {plan_num_str}: {err_msg}")
                    else:
                        try:
                            tail = log_path.read_text(errors='replace')[-500:]
                        except OSError:
                            tail = "(log unreadable)"
                        err_msg = f"RasUnsteady exited with code {rc}. Log tail: {tail}"
                        logger.error(f"Plan {plan_num_str}: {err_msg}")
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    err_msg = f"Timeout after {timeout_sec}s"
                    logger.error(f"Plan {plan_num_str}: {err_msg}")
            except FileNotFoundError:
                raise RuntimeError(
                    f"RasUnsteady binary not found at {ras_exe}."
                )
            finally:
                if attempt_launched:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    finalize_plan_execution_artifacts(
                        plan_num_str,
                        output_format="hdf",
                        ras_object=ras_obj,
                    )

            if success:
                # Move results from .tmp.hdf → .hdf
                if tmp_hdf.exists():
                    plan_hdf = RasCmdr._get_hdf_path(plan_num_str, ras_obj)
                    release_native_sessions(tmp_hdf, plan_hdf)
                    shutil.move(str(tmp_hdf), str(plan_hdf))
                    logger.debug(f"Renamed {tmp_hdf.name} → {plan_hdf.name}")

                # Clean up io.* symlinks
                for link in io_links:
                    try:
                        if link.is_symlink():
                            link.unlink()
                    except OSError:
                        pass

                # Refresh DataFrames
                try:
                    ras_obj.plan_df = ras_obj.get_plan_entries()
                    ras_obj.update_results_df(plan_numbers=[plan_num_str])
                    mask = ras_obj.results_df['plan_number'] == plan_num_str
                    results_row = ras_obj.results_df[mask].iloc[0].copy() if mask.any() else None
                except Exception as e:
                    logger.debug(f"Could not extract results_df_row: {e}")
                    results_row = None

                return ComputeResult(success=True, results_df_row=results_row)
            else:
                if attempt < max_attempts:
                    logger.info(f"Retrying in {retry_delay_sec}s...")
                    time.sleep(retry_delay_sec)
                    continue

                # Clean up io.* symlinks on final failure
                for link in io_links:
                    try:
                        if link.is_symlink():
                            link.unlink()
                    except OSError:
                        pass

                return ComputeResult(success=False, results_df_row=None)

    @staticmethod
    def _resolve_linux_layout(ras_exe_dir: Path) -> dict:
        """Detect the HEC-RAS Linux install layout and return its execution adapter (CLB-886).

        Two native layouts are supported:

        * **canonical (6.3.1-7.0)** — ``RasUnsteady`` at the install root, with a
          sibling ``libs/`` (plus ``libs/mkl/``, ``libs/rhel_8/``). Invoked as
          ``RasUnsteady {proj}.p{plan}.tmp.hdf x{geom}``.
        * **bin_ras (5.0.7)** — ``bin_ras/rasUnsteady64`` with the shared libraries
          alongside the binary in ``bin_ras/`` (no ``libs/`` tree). Invoked as
          ``rasUnsteady64 {proj}.c{geom} b{plan}`` and additionally requires the
          computed-geometry ``.c{geom}`` file.

        Resolution prefers a root ``RasUnsteady`` (canonical) and otherwise falls
        back to ``bin_ras/rasUnsteady64`` / ``bin_ras/RasUnsteady`` — mirroring the
        binary names :meth:`RasUtils._scan_native_linux_ras` recognizes.

        Returns:
            dict: ``ras_exe`` (Path), ``needs_c_file`` (bool), ``lib_dirs``
            (list[Path] explicit lib dirs, or ``[]`` to auto-detect ``libs/``),
            and ``label`` (str).
        """
        ras_exe_dir = Path(ras_exe_dir)
        # Canonical layout: RasUnsteady at the install root.
        root_exe = ras_exe_dir / "RasUnsteady"
        if root_exe.exists():
            return {
                "ras_exe": root_exe,
                "needs_c_file": False,
                "lib_dirs": [],          # auto-detect libs/ tree
                "label": "canonical",
            }
        # bin_ras layout (5.0.7): rasUnsteady64 (or RasUnsteady) under bin_ras/,
        # libraries colocated in the same bin_ras/ directory.
        bin_ras = ras_exe_dir / "bin_ras"
        for binname in ("rasUnsteady64", "RasUnsteady", "rasUnsteady"):
            cand = bin_ras / binname
            if cand.exists():
                return {
                    "ras_exe": cand,
                    "needs_c_file": True,
                    "lib_dirs": [bin_ras],
                    "label": "bin_ras (5.0.7)",
                }
        # Nothing matched — return the canonical guess so the caller raises a
        # clear FileNotFoundError pointing at the expected location.
        return {
            "ras_exe": root_exe,
            "needs_c_file": False,
            "lib_dirs": [],
            "label": "canonical",
        }

    # Native Linux solver argument conventions (independent of the library layout).
    LINUX_SOLVER_ARGUMENTS = ("cfile", "tmphdf")
    # First release invoked as ``RasUnsteady <proj>.p##.tmp.hdf x##``.
    _LINUX_TMPHDF_FIRST_RELEASE = (6, 3, 1)

    @staticmethod
    def _ras_release_tuple(value: Any) -> Optional[tuple]:
        """Parse a HEC-RAS release into ``(major, minor, patch)``.

        Accepts a version/folder name (``'6.1'``, ``'6.3.1'``, ``'7.0.1'``,
        ``'6.7 Beta 5'``) or a ``File Version`` attribute value
        (``'HEC-RAS 5.0.7 March 2019'``, ``b'HEC-RAS 6.6 September 2024'``).
        Returns ``None`` when no release can be parsed.
        """
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", "replace")
        if not isinstance(value, str):
            try:
                import numpy as np

                arr = np.asarray(value)
                if arr.shape == () or arr.size == 1:
                    return RasCmdr._ras_release_tuple(arr.reshape(-1)[0].item())
            except Exception:
                pass
            return None
        text = value.replace("\x00", "").strip()
        match = re.search(r"hec-ras\s+(\d+)\.(\d+)(?:\.(\d+))?", text, re.IGNORECASE)
        if match is None:
            match = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?(?![\d.])", text)
        if match is None:
            return None
        return tuple(int(group or 0) for group in match.groups())

    @staticmethod
    def _linux_solver_arguments_for_release(release: Any) -> Optional[str]:
        """Return ``'cfile'`` for releases before 6.3.1, ``'tmphdf'`` otherwise.

        ``release`` may be anything :meth:`_ras_release_tuple` accepts (or such a
        tuple). 5.0.7 and 6.1 are verified ``cfile`` releases; 6.2/6.3 are treated
        the same (no HEC Linux builds of those are known). Returns ``None`` when
        the release cannot be parsed.
        """
        parsed = release if isinstance(release, tuple) else RasCmdr._ras_release_tuple(release)
        if not parsed:
            return None
        padded = (tuple(parsed) + (0, 0, 0))[:3]
        return "cfile" if padded < RasCmdr._LINUX_TMPHDF_FIRST_RELEASE else "tmphdf"

    @staticmethod
    def _native_solver_arguments(
        convention: str,
        *,
        tmp_hdf: Union[str, Path],
        project_name: str,
        plan_number: str,
        geom_number: str,
    ) -> List[str]:
        """Return the arguments that follow the native unsteady solver executable.

        ``cfile`` (before 6.3.1, e.g. 5.0.7, 6.1) takes the computed-geometry file
        and the boundary token, both relative to the project folder (CLB-886).
        ``tmphdf`` (6.3.1 and later) takes the compiled plan HDF and the geometry
        token. Select ``convention`` with :meth:`_linux_solver_arguments_for_release`
        or :meth:`_select_linux_solver_arguments`.

        Raises:
            ValueError: If ``convention`` is not a known convention.
        """
        if convention == "cfile":
            return [f"{project_name}.c{geom_number}", f"b{plan_number}"]
        if convention == "tmphdf":
            return [str(tmp_hdf), f"x{geom_number}"]
        raise ValueError(f"Unknown native solver argument convention: {convention!r}")

    @staticmethod
    def _tmp_hdf_ras_release(tmp_hdf: Union[str, Path]) -> Optional[tuple]:
        """Read the release from a plan HDF root ``File Version``; ``None`` if unknown."""
        try:
            import h5py

            from .fast_hdf import read_attr, reraise_required

            with h5py.File(str(tmp_hdf), "r", locking=False) as hdf:
                return RasCmdr._ras_release_tuple(read_attr(hdf, "File Version", None))
        except Exception as exc:
            reraise_required(exc)
            return None

    @staticmethod
    def _select_linux_solver_arguments(tmp_hdf: Union[str, Path], layout: dict) -> tuple:
        """Choose the native solver argument convention for one plan.

        The tmp.hdf ``File Version`` release wins; when it is absent or unreadable
        the install layout decides (``bin_ras`` → ``cfile``, else ``tmphdf``).

        Returns:
            tuple[str, str]: ``(convention, source)`` where ``source`` describes
            the evidence used.

        Raises:
            ValueError: If a ``bin_ras`` (HEC-RAS 5.0.7) engine would be given a
                6.3.1+ tmp.hdf, which it cannot run.
        """
        release = RasCmdr._tmp_hdf_ras_release(tmp_hdf)
        from_release = RasCmdr._linux_solver_arguments_for_release(release)
        if from_release is not None:
            if layout.get("needs_c_file") and from_release != "cfile":
                raise ValueError(
                    f"{Path(tmp_hdf).name} was written by HEC-RAS "
                    f"{'.'.join(str(part) for part in release)}, but the "
                    f"{layout.get('label', 'bin_ras')} engine runs only HEC-RAS 5.0.7 "
                    "plans; use a matching HEC-RAS Linux install"
                )
            return from_release, (
                "tmp.hdf File Version " + ".".join(str(part) for part in release)
            )
        fallback = "cfile" if layout.get("needs_c_file") else "tmphdf"
        return fallback, f"{layout.get('label', 'install')} layout (no File Version)"

    @staticmethod
    def _effective_linux_core_count(requested_cores: int) -> int:
        """Cap a requested solver core count to the process affinity envelope."""
        if (
            isinstance(requested_cores, bool)
            or not isinstance(requested_cores, Number)
            or (isinstance(requested_cores, float) and not math.isfinite(requested_cores))
            or int(requested_cores) != requested_cores
            or int(requested_cores) < 1
        ):
            raise ValueError("num_cores must be a positive integer")
        requested = int(requested_cores)

        available = None
        affinity_reader = getattr(os, "sched_getaffinity", None)
        if callable(affinity_reader):
            try:
                available = len(affinity_reader(0))
            except (OSError, TypeError):
                available = None
        if not available:
            cpu_reader = getattr(os, "cpu_count", None)
            if callable(cpu_reader):
                available = cpu_reader()
        if not available:
            return requested

        effective = min(requested, int(available))
        if effective < requested:
            logger.warning(
                "Capped requested native solver cores from %d to %d based on "
                "the process affinity envelope",
                requested,
                effective,
            )
        return effective

    @staticmethod
    def _set_linux_hdf_num_cores(tmp_hdf: Path, num_cores: int) -> dict:
        """Write the effective core count into a canonical plan ``*.tmp.hdf``."""
        import h5py
        import numpy as np

        tmp_hdf = Path(tmp_hdf)
        if not tmp_hdf.name.casefold().endswith(".tmp.hdf"):
            raise ValueError("Core control target must be a '*.tmp.hdf' file")
        if not tmp_hdf.is_file():
            raise FileNotFoundError(f"Compiled plan HDF not found: {tmp_hdf}")

        updated_attributes = []
        with h5py.File(tmp_hdf, "r+") as hdf_file:
            parameters = hdf_file.get("Plan Data/Plan Parameters")
            if parameters is None:
                raise ValueError("Compiled plan HDF lacks /Plan Data/Plan Parameters")
            for attribute_name in ("1D Cores", "2D Cores (per mesh)"):
                if attribute_name not in parameters.attrs:
                    continue
                prior = np.asarray(parameters.attrs[attribute_name])
                replacement = np.full(prior.shape, num_cores, dtype=prior.dtype)
                if prior.shape == ():
                    replacement = replacement[()]
                parameters.attrs.modify(attribute_name, replacement)
                updated_attributes.append(
                    {
                        "attribute": attribute_name,
                        "before": prior.tolist(),
                        "after": np.asarray(
                            parameters.attrs[attribute_name]
                        ).tolist(),
                    }
                )
            if not updated_attributes:
                raise ValueError(
                    "Compiled plan HDF contains no supported solver-core attributes"
                )
            hdf_file.flush()
        return {
            "path": str(tmp_hdf),
            "effective_cores": num_cores,
            "updated_attributes": updated_attributes,
        }

    @staticmethod
    def _build_linux_ld_path(ras_exe_dir: Path, layout: dict) -> str:
        """Build LD_LIBRARY_PATH for a Linux RasUnsteady run, per layout (CLB-886)."""
        ras_exe_dir = Path(ras_exe_dir)
        ld_path_parts = []
        # Explicit lib dirs (e.g. 5.0.7 bin_ras/) take precedence.
        for d in layout.get("lib_dirs") or []:
            if Path(d).exists():
                ld_path_parts.append(str(d))
        if ld_path_parts:
            return ":".join(ld_path_parts)
        # Canonical: auto-detect a libs/ tree next to the binary, in its parent,
        # or two levels up (HEC's 6.1 RAS_Linux_test_setup/Ras_v61/Release layout).
        lib_base = ras_exe_dir / "libs"
        if not lib_base.exists():
            lib_base = ras_exe_dir.parent / "libs"
        if not lib_base.exists() and (ras_exe_dir.parent.parent / "libs").exists():
            lib_base = ras_exe_dir.parent.parent / "libs"
        if lib_base.exists():
            ld_path_parts.append(str(lib_base))
            # 6.1 ships both rhel_8 and centos_7 variants of the same libraries;
            # HEC's run_unsteady.sh uses libs:libs/mkl:libs/rhel_8 only.
            skip_centos_7 = (lib_base / "rhel_8").is_dir()
            for subdir in sorted(lib_base.iterdir()):
                if subdir.is_dir():
                    if skip_centos_7 and subdir.name == "centos_7":
                        continue
                    ld_path_parts.append(str(subdir))
                    logger.debug(f"Added library path: {subdir}")
        else:
            logger.warning(f"No libs/ directory found near {ras_exe_dir}")
            ld_path_parts.append(str(ras_exe_dir))
        return ":".join(ld_path_parts)

    @staticmethod
    def _validate_linux_solve(log_path, result_hdf, plan_num_str: str):
        """Validate a Linux RasUnsteady solve beyond exit-code 0 (CLB-882).

        RasUnsteady can exit 0 even when the unsteady solve failed in-band
        (convergence failure, "encountered an error", etc.), leaving an
        unpopulated result HDF. This scans the solver log for error markers and
        confirms the result HDF actually contains an Unsteady results group
        (not just the skeleton groups carried over from Phase-1 preprocessing).

        Returns:
            tuple[bool, str]: ``(ok, reason)`` — ``ok`` is False with a
            human-readable reason when the solve did not produce a valid result.
        """
        error_markers = [
            "encountered an error",
            "did not complete",
            "failed to converge",
            "computations were stopped",
            "fatal error",
        ]
        try:
            log_text = Path(log_path).read_text(errors="replace")
        except OSError:
            return False, "solver log unreadable"
        low = log_text.lower()
        for marker in error_markers:
            if marker in low:
                return False, f"solver log reports failure ('{marker}')"
        import re

        explicit_error = re.search(
            r"(?im)^\s*(?:error\s*:|hdf_error\b)",
            log_text,
        )
        if explicit_error:
            return False, (
                "solver log reports failure "
                f"('{explicit_error.group(0).strip()}')"
            )
        if "finished unsteady flow simulation" not in low:
            return False, "solver log missing 'Finished Unsteady Flow Simulation' banner"
        try:
            import h5py
            with h5py.File(str(result_hdf), "r") as hf:
                results = hf.get("Results")
                if results is None:
                    return False, "result HDF missing /Results group"
                unsteady = results.get("Unsteady")
                if unsteady is None:
                    return False, "result HDF missing /Results/Unsteady group"
                populated_datasets = 0

                def _count_populated(_name, item):
                    nonlocal populated_datasets
                    if isinstance(item, h5py.Dataset) and item.size > 0:
                        populated_datasets += 1

                unsteady.visititems(_count_populated)
                if populated_datasets == 0:
                    return False, "result HDF has no populated /Results/Unsteady datasets"
        except Exception as e:
            return False, f"result HDF unreadable or invalid: {e}"
        return True, "ok"

    @staticmethod
    @log_call
    def preprocess_geometry_linux(
        plan_number: Union[str, Number],
        ras_exe_dir: Union[str, Path],
        ras_object=None,
        timeout_sec: Optional[int] = None,
        dos2unix: bool = True,
    ) -> 'ComputeResult':
        """Run the native Linux ``RasGeomPreprocess`` geometry preprocessor (CLB-885).

        This regenerates the geometry preprocessor tables (1D cross-section
        property tables and 2D cell/face HTab property tables) inside an
        existing ``{project}.p{plan}.tmp.hdf``, headlessly on Linux — mirroring
        :meth:`compute_plan_linux` (LD_LIBRARY_PATH auto-detect, dos2unix,
        output validation).

        **Scope / honest limitation:** the native ``RasGeomPreprocess`` binary
        operates *in place* on an existing ``.tmp.hdf`` that already contains the
        raw ``/Geometry`` group. It does **not** build the ``.tmp.hdf`` skeleton
        (nor the ``.b##``/``.x##`` files) from raw ``.prj``/``.g##``/``.u##``
        text — that initial assembly is still the Windows Phase-1 step. Use this
        to (re)compute geometry HTab tables on Linux after a geometry-only change,
        or to refresh ``/Geometry/GeomPreprocess`` before
        :meth:`compute_plan_linux` without round-tripping to Windows.

        Args:
            plan_number: Plan number whose ``.tmp.hdf`` to preprocess (e.g. "04").
            ras_exe_dir: Directory containing the ``RasGeomPreprocess`` binary and
                sibling ``libs/`` directory (e.g. ``/opt/hecras/6.6``).
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.
            timeout_sec: Optional maximum preprocessing time in seconds. ``None``
                (default) sets no time limit; a positive value bounds the run.
            dos2unix: Convert CRLF->LF in text files first (default True).

        Returns:
            ComputeResult: ``success`` True when the preprocessor finished and the
            ``.tmp.hdf`` contains a populated ``/Geometry/GeomPreprocess`` group.

        Raises:
            FileNotFoundError: If the ``RasGeomPreprocess`` binary or the
                ``.tmp.hdf``/``.x##`` prerequisites are missing.
        """
        # Reject an invalid explicit limit before the in-place .tmp.hdf run.
        timeout_sec = validate_time_limit(timeout_sec, "timeout_sec")
        ras_obj = ras_object if ras_object is not None else ras
        ras_obj.check_initialized()

        plan_num_str = RasUtils.normalize_ras_number(plan_number)

        ras_exe_dir = Path(str(ras_exe_dir).replace("\\", "/").rstrip("/"))
        geom_exe = ras_exe_dir / "RasGeomPreprocess"
        if not geom_exe.exists():
            raise FileNotFoundError(
                f"RasGeomPreprocess binary not found at {geom_exe}. "
                "Native Linux geometry preprocessing requires HEC-RAS 6.x Linux "
                "binaries (RasGeomPreprocess is bundled alongside RasUnsteady)."
            )

        project_dir = Path(ras_obj.project_folder)
        project_name = ras_obj.project_name

        # Resolve geometry number from the plan file (mirror compute_plan_linux).
        geom_num = "01"
        try:
            plan_path = RasPlan.get_plan_path(plan_num_str, ras_obj)
            if plan_path is None:
                raise ValueError(
                    f"Could not resolve plan path for plan {plan_num_str}; "
                    "ensure the project is initialized and the plan exists."
                )
            plan_text = Path(plan_path).read_text(errors="replace")
            for line in plan_text.splitlines():
                if line.startswith("Geom File="):
                    import re as _re
                    m = _re.search(r"(\d+)", line.split("=", 1)[1])
                    if m:
                        geom_num = m.group(1)
                    break
        except Exception as e:
            logger.warning(f"Could not read geom number from plan file: {e}")

        tmp_hdf = project_dir / f"{project_name}.p{plan_num_str}.tmp.hdf"
        x_file = project_dir / f"{project_name}.x{geom_num}"
        missing = []
        if not tmp_hdf.exists():
            missing.append(f".p{plan_num_str}.tmp.hdf")
        if not x_file.exists():
            missing.append(f".x{geom_num}")
        if missing:
            raise FileNotFoundError(
                f"Missing prerequisites for Linux geometry preprocessing: "
                f"{', '.join(missing)}. The .tmp.hdf (with raw /Geometry) and .x## "
                f"must already exist (Windows Phase-1 builds these). "
                f"See examples/510_linux_execution.ipynb."
            )

        # Build LD_LIBRARY_PATH — auto-detect library subdirectories (mirror compute_plan_linux).
        lib_base = ras_exe_dir / "libs"
        if not lib_base.exists():
            lib_base = ras_exe_dir.parent / "libs"
        ld_path_parts = []
        if lib_base.exists():
            ld_path_parts.append(str(lib_base))
            for subdir in sorted(lib_base.iterdir()):
                if subdir.is_dir():
                    ld_path_parts.append(str(subdir))
        else:
            logger.warning(f"No libs/ directory found near {ras_exe_dir}")
            ld_path_parts.append(str(ras_exe_dir))
        ld_path = ":".join(ld_path_parts)
        logger.info(f"LD_LIBRARY_PATH: {ld_path}")

        if dos2unix:
            try:
                RasUtils.dos2unix(project_dir)
            except Exception as e:
                logger.warning(f"dos2unix failed: {e}")

        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = ld_path

        log_path = project_dir / f"geompre_linux_{plan_num_str}.log"
        try:
            start_time = time.time()
            with open(log_path, "w") as log_fh:
                proc = subprocess.Popen(
                    [str(geom_exe), str(tmp_hdf), f"x{geom_num}"],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    env=env,
                    cwd=str(project_dir),
                )
            try:
                rc = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                logger.error(f"Plan {plan_num_str}: geometry preprocessing timed out after {timeout_sec}s")
                return ComputeResult(success=False, results_df_row=None)
            run_time = time.time() - start_time
        except FileNotFoundError:
            raise RuntimeError(f"RasGeomPreprocess binary not found at {geom_exe}.")

        if rc != 0:
            try:
                tail = log_path.read_text(errors="replace")[-500:]
            except OSError:
                tail = "(log unreadable)"
            logger.error(
                f"Plan {plan_num_str}: RasGeomPreprocess exited with code {rc}. Log tail: {tail}"
            )
            return ComputeResult(success=False, results_df_row=None)

        ok, reason = RasCmdr._validate_geom_preprocess(log_path, tmp_hdf)
        if ok:
            logger.info(
                f"RasGeomPreprocess completed for plan {plan_num_str} "
                f"in {run_time:.1f}s (exit code 0, validated)"
            )
            return ComputeResult(success=True, results_df_row=None)
        logger.error(
            f"Plan {plan_num_str}: RasGeomPreprocess exited 0 but did not produce "
            f"a valid geometry preprocess result: {reason}"
        )
        return ComputeResult(success=False, results_df_row=None)

    @staticmethod
    def _validate_geom_preprocess(log_path, tmp_hdf):
        """Validate a Linux RasGeomPreprocess run beyond exit-code 0 (CLB-885).

        RasGeomPreprocess can exit 0 even when it failed in-band. This scans the
        log for error markers and confirms the .tmp.hdf gained a populated
        ``/Geometry/GeomPreprocess`` group (the 1D/2D hydraulic property tables
        the unsteady solver consumes).

        Returns:
            tuple[bool, str]: ``(ok, reason)``.
        """
        error_markers = [
            "encountered an error",
            "fatal error",
            "must be closed if it is being used",
            "hdf_error",
        ]
        try:
            log_low = Path(log_path).read_text(errors="replace").lower()
        except OSError:
            return False, "geompre log unreadable"
        for marker in error_markers:
            if marker in log_low:
                return False, f"geompre log reports failure ('{marker}')"
        # The "Finished Processing Geometry" banner is the success signal.
        if "finished processing geometry" not in log_low:
            return False, "geompre log missing 'Finished Processing Geometry' banner"
        try:
            import h5py
            with h5py.File(str(tmp_hdf), "r") as hf:
                geom = hf.get("Geometry")
                if geom is None:
                    return False, "tmp.hdf missing /Geometry group"
                gp = geom.get("GeomPreprocess")
                if gp is None or len(list(gp.keys())) == 0:
                    return False, "tmp.hdf missing/empty /Geometry/GeomPreprocess group"
        except Exception as e:
            return False, f"tmp.hdf unreadable or invalid: {e}"
        return True, "ok"

    @staticmethod
    def _windows_path_to_wsl(path: Union[str, Path]) -> str:
        """Translate a Windows path to its WSL path using the active distro."""
        path_arg = str(path).replace("\\", "/")
        proc = subprocess.run(
            ["wsl", "wslpath", "-a", path_arg],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"wslpath failed for {path}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout.strip()

    @staticmethod
    def _parse_wsl_solver_exit_proof(stdout: str) -> Dict[str, Any]:
        """Parse the shell's exact Linux solver process-group exit receipt."""
        marker = "__RAS_COMMANDER_WSL_EXIT_PROOF__"
        proof_line = None
        for line in str(stdout).splitlines():
            if line.startswith(f"{marker} "):
                proof_line = line
        if proof_line is None:
            return {
                "quiescence_confirmed": None,
                "solver_pid": None,
                "start_time_ticks": None,
                "process_group_id": None,
                "reported_returncode": None,
            }

        try:
            fields = dict(
                token.split("=", 1)
                for token in proof_line[len(marker) + 1 :].split()
            )
            solver_pid = int(fields["pid"])
            start_time_ticks = int(fields["start"])
            process_group_id = int(fields["pgid"])
            reported_returncode = int(fields["rc"])
            quiescent_value = fields["quiescent"]
            if (
                solver_pid <= 0
                or start_time_ticks <= 0
                or process_group_id != solver_pid
            ):
                raise ValueError("invalid solver process-group identity")
            if not 0 <= reported_returncode <= 255:
                raise ValueError("invalid shell return code")
            if quiescent_value not in {"0", "1"}:
                raise ValueError("invalid quiescence value")
        except (KeyError, TypeError, ValueError):
            return {
                "quiescence_confirmed": None,
                "solver_pid": None,
                "start_time_ticks": None,
                "process_group_id": None,
                "reported_returncode": None,
            }
        return {
            "quiescence_confirmed": quiescent_value == "1",
            "solver_pid": solver_pid,
            "start_time_ticks": start_time_ticks,
            "process_group_id": process_group_id,
            "reported_returncode": reported_returncode,
        }

    @staticmethod
    def _read_wsl_supervision_identity(
        state_path: Union[str, Path],
        *,
        expected_owner_token: Optional[str] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Read one atomically published Linux ``/proc`` identity receipt."""
        path = Path(state_path)
        try:
            before = path.stat()
            text = path.read_text(encoding="ascii")
            after = path.stat()
        except OSError as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            return None, "supervision identity changed while reading"
        try:
            (
                schema,
                token_field,
                pid_field,
                start_field,
                pgid_field,
            ) = text.strip().split()
            if schema != "ras_commander_wsl_identity_v2":
                raise ValueError("unsupported supervision identity schema")
            if not token_field.startswith("token="):
                raise ValueError("missing owner token field")
            owner_token = token_field.removeprefix("token=")
            if uuid.UUID(owner_token).hex != owner_token:
                raise ValueError("invalid owner token")
            if (
                expected_owner_token is not None
                and owner_token != expected_owner_token
            ):
                raise ValueError("supervision identity owner token mismatch")
            solver_pid = int(pid_field.removeprefix("pid="))
            start_time_ticks = int(start_field.removeprefix("start="))
            process_group_id = int(pgid_field.removeprefix("pgid="))
            if not pid_field.startswith("pid="):
                raise ValueError("missing pid field")
            if not start_field.startswith("start="):
                raise ValueError("missing start field")
            if not pgid_field.startswith("pgid="):
                raise ValueError("missing pgid field")
            if (
                solver_pid <= 0
                or start_time_ticks <= 0
                or process_group_id != solver_pid
            ):
                raise ValueError("invalid exact Linux process identity")
        except (TypeError, ValueError) as exc:
            return None, str(exc)
        return {
            "owner_token": owner_token,
            "solver_pid": solver_pid,
            "start_time_ticks": start_time_ticks,
            "process_group_id": process_group_id,
        }, None

    @staticmethod
    def _wsl_supervision_preflight() -> tuple[bool, Dict[str, Any]]:
        """Prove WSL exposes every primitive required for exact supervision."""
        script = (
            "command -v bash >/dev/null 2>&1 && "
            "command -v setsid >/dev/null 2>&1 && "
            "setsid --help 2>&1 | grep -q -- '--wait' && "
            "command -v cat >/dev/null 2>&1 && "
            "command -v sync >/dev/null 2>&1 && "
            "type kill >/dev/null 2>&1 && "
            "[ -r /proc/self/stat ]"
        )
        try:
            result = subprocess.run(
                ["wsl", "bash", "-lc", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
        except Exception as exc:
            return False, {
                "complete": False,
                "available": False,
                "returncode": None,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        available = result.returncode == 0
        detail = (result.stderr or result.stdout or "").strip()
        return available, {
            "complete": True,
            "available": available,
            "returncode": result.returncode,
            "detail": detail[:1000] or None,
        }

    @staticmethod
    def _recover_wsl_solver_identity(
        identity: Dict[str, int],
    ) -> Dict[str, Any]:
        """Revalidate and quiesce only one exact Linux solver process group."""
        solver_pid = int(identity["solver_pid"])
        start_time_ticks = int(identity["start_time_ticks"])
        process_group_id = int(identity["process_group_id"])
        script = fr"""
set +e
expected_pid={solver_pid}
expected_start={start_time_ticks}
expected_pgid={process_group_id}
term_sent=0
kill_sent=0
read_exact_identity() {{
    [ -r "/proc/$expected_pid/stat" ] || return 1
    stat_text=$(cat "/proc/$expected_pid/stat") || return 2
    stat_tail="${{stat_text##*) }}"
    set -- $stat_tail
    actual_pgid=$3
    actual_start=${{20}}
    case "$actual_pgid:$actual_start" in
        *[!0-9:]*) return 2 ;;
    esac
    [ "$actual_pgid" = "$expected_pgid" ] && [ "$actual_start" = "$expected_start" ] || return 3
    return 0
}}
group_exists() {{
    kill -0 -- "-$expected_pgid" 2>/dev/null
}}
read_exact_identity
identity_rc=$?
if [ "$identity_rc" -eq 0 ]; then
    if kill -TERM -- "-$expected_pgid" 2>/dev/null; then
        term_sent=1
    elif group_exists; then
        status=uncertain
    else
        status=quiescent
    fi
    if [ -z "$status" ]; then
        for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
            group_exists || {{ status=quiescent; break; }}
            sleep 0.1
        done
    fi
    if [ -z "$status" ]; then
        if kill -KILL -- "-$expected_pgid" 2>/dev/null; then
            kill_sent=1
        elif group_exists; then
            status=uncertain
        else
            status=quiescent
        fi
    fi
    if [ -z "$status" ]; then
        for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
            group_exists || {{ status=quiescent; break; }}
            sleep 0.1
        done
    fi
    [ -n "$status" ] || status=survivor
elif [ "$identity_rc" -eq 1 ]; then
    if group_exists; then
        status=identity_unavailable
    else
        status=quiescent
    fi
elif [ "$identity_rc" -eq 3 ]; then
    status=identity_mismatch
else
    status=uncertain
fi
printf '__RAS_COMMANDER_WSL_RECOVERY__ status=%s term=%s kill=%s pid=%s start=%s pgid=%s\n' "$status" "$term_sent" "$kill_sent" "$expected_pid" "$expected_start" "$expected_pgid"
"""
        try:
            result = subprocess.run(
                ["wsl", "bash", "-lc", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
        except Exception as exc:
            return {
                "attempted": True,
                "status": "uncertain",
                "quiescence_confirmed": None,
                "term_sent": False,
                "kill_sent": False,
                "solver_pid": solver_pid,
                "start_time_ticks": start_time_ticks,
                "process_group_id": process_group_id,
                "returncode": None,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        marker = "__RAS_COMMANDER_WSL_RECOVERY__"
        receipt_line = next(
            (
                line
                for line in reversed(result.stdout.splitlines())
                if line.startswith(f"{marker} ")
            ),
            None,
        )
        try:
            if result.returncode != 0 or receipt_line is None:
                raise ValueError("recovery receipt missing or command failed")
            fields = dict(
                token.split("=", 1)
                for token in receipt_line[len(marker) + 1 :].split()
            )
            status = fields["status"]
            term_sent = fields["term"] == "1"
            kill_sent = fields["kill"] == "1"
            if fields["term"] not in {"0", "1"}:
                raise ValueError("invalid TERM receipt")
            if fields["kill"] not in {"0", "1"}:
                raise ValueError("invalid KILL receipt")
            if int(fields["pid"]) != solver_pid:
                raise ValueError("recovery pid mismatch")
            if int(fields["start"]) != start_time_ticks:
                raise ValueError("recovery start-time mismatch")
            if int(fields["pgid"]) != process_group_id:
                raise ValueError("recovery process-group mismatch")
            if status not in {
                "quiescent",
                "survivor",
                "identity_mismatch",
                "identity_unavailable",
                "uncertain",
            }:
                raise ValueError("invalid recovery status")
        except (KeyError, TypeError, ValueError) as exc:
            return {
                "attempted": True,
                "status": "uncertain",
                "quiescence_confirmed": None,
                "term_sent": False,
                "kill_sent": False,
                "solver_pid": solver_pid,
                "start_time_ticks": start_time_ticks,
                "process_group_id": process_group_id,
                "returncode": result.returncode,
                "detail": str(exc),
            }
        quiescence_confirmed = (
            True
            if status == "quiescent"
            else False
            if status == "survivor"
            else None
        )
        return {
            "attempted": True,
            "status": status,
            "quiescence_confirmed": quiescence_confirmed,
            "term_sent": term_sent,
            "kill_sent": kill_sent,
            "solver_pid": solver_pid,
            "start_time_ticks": start_time_ticks,
            "process_group_id": process_group_id,
            "returncode": result.returncode,
            "detail": None,
        }

    @staticmethod
    def _clear_wsl_supervision_state(
        state_path: Union[str, Path],
        identity: Dict[str, Any],
    ) -> bool:
        """Remove only a supervision record that still names ``identity``."""
        observed, _ = RasCmdr._read_wsl_supervision_identity(state_path)
        if observed != identity:
            return False
        try:
            Path(state_path).unlink()
        except OSError:
            return False
        return True

    @staticmethod
    def _acquire_wsl_plan_lease(
        state_path: Union[str, Path],
    ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Atomically reserve one plan's stable WSL supervision identity."""
        lease_path = Path(f"{state_path}.lease")
        token = uuid.uuid4().hex
        owner_pid = os.getpid()
        created_at = time.time()
        payload = (
            "ras_commander_wsl_plan_lease_v1\n"
            f"token={token}\n"
            f"pid={owner_pid}\n"
            f"created_at={created_at:.9f}\n"
        ).encode("ascii")
        try:
            descriptor = os.open(
                lease_path,
                os.O_CREAT
                | os.O_EXCL
                | os.O_RDWR
                | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except FileExistsError:
            try:
                existing_owner = lease_path.read_text(
                    encoding="utf-8",
                    errors="replace",
                )[:4096]
            except OSError as exc:
                existing_owner = f"<unreadable: {type(exc).__name__}: {exc}>"
            return None, {
                "acquired": False,
                "lease_path": str(lease_path),
                "owner_token": None,
                "owner_pid": None,
                "created_at": None,
                "reason_code": "lease_exists",
                "reason": "WSL plan supervision lease already exists",
                "existing_owner": existing_owner,
            }
        except OSError as exc:
            return None, {
                "acquired": False,
                "lease_path": str(lease_path),
                "owner_token": None,
                "owner_pid": None,
                "created_at": None,
                "reason_code": "lease_creation_failed",
                "reason": f"lease creation failed: {type(exc).__name__}: {exc}",
                "existing_owner": None,
            }
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        except Exception as exc:
            os.close(descriptor)
            removed = False
            try:
                if lease_path.read_bytes() == payload:
                    lease_path.unlink()
                    removed = True
            except OSError:
                pass
            return None, {
                "acquired": False,
                "lease_path": str(lease_path),
                "owner_token": token,
                "owner_pid": owner_pid,
                "created_at": created_at,
                "reason_code": "lease_initialization_failed",
                "reason": (
                    "lease initialization failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "existing_owner": None,
                "partial_lease_removed": removed,
            }
        lease = {
            "descriptor": descriptor,
            "path": lease_path,
            "token": token,
            "payload": payload,
        }
        return lease, {
            "acquired": True,
            "lease_path": str(lease_path),
            "owner_token": token,
            "owner_pid": owner_pid,
            "created_at": created_at,
            "reason_code": None,
            "reason": None,
            "existing_owner": None,
        }

    @staticmethod
    def _retain_wsl_plan_lease(lease: Dict[str, Any]) -> None:
        """Close our handle while deliberately retaining a fail-closed lease."""
        descriptor = lease.get("descriptor")
        if isinstance(descriptor, int) and descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        lease["descriptor"] = -1

    @staticmethod
    def _recover_wsl_from_state(
        state_path: Union[str, Path],
        *,
        expected_owner_token: str,
    ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any], bool]:
        """Recover an interrupted WSL run from its durable exact identity."""
        identity, identity_error = RasCmdr._read_wsl_supervision_identity(
            state_path,
            expected_owner_token=expected_owner_token,
        )
        if identity is None:
            return None, {
                "attempted": False,
                "status": "identity_unavailable",
                "quiescence_confirmed": None,
                "term_sent": False,
                "kill_sent": False,
                "solver_pid": None,
                "start_time_ticks": None,
                "process_group_id": None,
                "returncode": None,
                "detail": identity_error,
            }, False
        recovery = RasCmdr._recover_wsl_solver_identity(identity)
        state_cleared = False
        if recovery["quiescence_confirmed"] is True:
            state_cleared = RasCmdr._clear_wsl_supervision_state(
                state_path,
                identity,
            )
        return identity, recovery, state_cleared

    @staticmethod
    def _compute_plan_linux_via_wsl(
        ras_exe: str,
        ras_exe_dir: str,
        plan_number: str,
        geom_num: str,
        project_dir: Path,
        project_name: str,
        tmp_hdf: Path,
        timeout_sec: Optional[int],
        dos2unix: bool,
        retry: bool,
        retry_delay_sec: int,
        ras_obj,
        solver_arguments: str = "tmphdf",
    ) -> 'ComputeResult':
        """Run native Linux RasUnsteady from a Windows Python session via WSL.

        ``solver_arguments`` is the release convention chosen by
        :meth:`compute_plan_linux`: ``'tmphdf'`` (6.3.1+, default) runs
        ``RasUnsteady <tmp.hdf> x<geom>``; ``'cfile'`` (pre-6.3.1, e.g. 6.1) runs
        ``RasUnsteady <proj>.c<geom> b<plan>`` from the project folder.
        """
        if solver_arguments not in RasCmdr.LINUX_SOLVER_ARGUMENTS:
            raise ValueError(
                f"solver_arguments must be one of {list(RasCmdr.LINUX_SOLVER_ARGUMENTS)}"
            )
        state_path = project_dir / (
            f".{project_name}.p{plan_number}.ras-commander-wsl.identity"
        )
        initial_execution_details: Dict[str, Any] = {
            "execution_api": "ras_cmdr",
            "engine_kind": "native_linux_wsl",
            "selected_result_format": "hdf",
            "calculation_attempted": False,
            "solver_quiescence_confirmed": None,
            "result_artifacts_finalized": False,
            "selected_executable_path": ras_exe,
            "wsl_launcher_pid": None,
            "linux_solver_pid": None,
            "linux_solver_start_time_ticks": None,
            "linux_process_group_id": None,
            "linux_reported_returncode": None,
            "wsl_supervision_state_path": str(state_path),
            "wsl_supervision_lease": None,
            "wsl_supervision_lease_released": False,
            "wsl_supervision_preflight": None,
            "wsl_supervision_recovery": None,
        }
        wsl_plan_lease, lease_evidence = RasCmdr._acquire_wsl_plan_lease(
            state_path
        )
        initial_execution_details["wsl_supervision_lease"] = lease_evidence
        if wsl_plan_lease is None:
            initial_execution_details["failure_stage"] = (
                "wsl_supervision_lease"
            )
            initial_execution_details["duplicate_execution_blocked"] = bool(
                lease_evidence.get("reason_code") == "lease_exists"
            )
            if initial_execution_details["duplicate_execution_blocked"]:
                logger.error(
                    "Plan %s: refusing duplicate WSL execution because its "
                    "supervision lease is held: %s",
                    plan_number,
                    lease_evidence["lease_path"],
                )
            else:
                logger.error(
                    "Plan %s: refusing WSL execution because its supervision "
                    "lease could not be acquired: %s",
                    plan_number,
                    lease_evidence.get("reason"),
                )
            return ComputeResult(
                success=False,
                results_df_row=None,
                execution_details=initial_execution_details,
            )
        if state_path.exists():
            RasCmdr._retain_wsl_plan_lease(wsl_plan_lease)
            initial_execution_details["failure_stage"] = (
                "existing_wsl_supervision_state"
            )
            initial_execution_details["duplicate_execution_blocked"] = True
            logger.error(
                "Plan %s: refusing duplicate WSL execution because durable "
                "supervision state still exists: %s",
                plan_number,
                state_path,
            )
            return ComputeResult(
                success=False,
                results_df_row=None,
                execution_details=initial_execution_details,
            )

        preflight_ok, preflight_evidence = (
            RasCmdr._wsl_supervision_preflight()
        )
        initial_execution_details["wsl_supervision_preflight"] = (
            preflight_evidence
        )
        if not preflight_ok:
            initial_execution_details[
                "wsl_supervision_lease_released"
            ] = RasCmdr._release_destination_promotion_lock(wsl_plan_lease)
            initial_execution_details["failure_stage"] = (
                "wsl_supervision_preflight"
            )
            logger.error(
                "Plan %s: exact WSL supervision capabilities are unavailable; "
                "the solver was not launched",
                plan_number,
            )
            return ComputeResult(
                success=False,
                results_df_row=None,
                execution_details=initial_execution_details,
            )

        try:
            project_dir_wsl = RasCmdr._windows_path_to_wsl(project_dir)
            tmp_hdf_wsl = RasCmdr._windows_path_to_wsl(tmp_hdf)
            log_path = project_dir / f"compute_linux_{plan_number}.log"
            log_path_wsl = RasCmdr._windows_path_to_wsl(log_path)
        except BaseException:
            RasCmdr._release_destination_promotion_lock(wsl_plan_lease)
            raise

        if dos2unix:
            try:
                count = RasUtils.dos2unix(project_dir)
                logger.debug(f"dos2unix converted {count} files")
            except Exception as e:
                logger.warning(f"dos2unix failed before WSL execution: {e}")

        project_q = shlex.quote(project_dir_wsl)
        project_name_q = shlex.quote(project_name)
        ras_exe_q = shlex.quote(ras_exe)
        ras_exe_dir_q = shlex.quote(ras_exe_dir)
        tmp_hdf_q, geom_arg_q = map(shlex.quote, RasCmdr._native_solver_arguments(
            solver_arguments,
            tmp_hdf=tmp_hdf_wsl,
            project_name=project_name,
            plan_number=plan_number,
            geom_number=geom_num,
        ))
        log_path_q = shlex.quote(log_path_wsl)
        state_file_q = shlex.quote(state_path.name)
        lease_token_q = shlex.quote(str(wsl_plan_lease["token"]))

        cleanup_script = (
            f"cd {project_q} && "
            "find . -maxdepth 1 -type l -name 'io.*' -delete"
        )

        script = fr"""
set -e
cd {project_q}
find . -maxdepth 1 -type l -name 'io.*' -delete
link_or_copy() {{
    ln -sfn "$1" "$2" 2>/dev/null || cp -f "$1" "$2"
}}
prefix={project_name_q}.
link_or_copy {shlex.quote(f'{project_name}.b{plan_number}')} io.b
link_or_copy {shlex.quote(f'{project_name}.x{geom_num}')} io.X
link_or_copy {shlex.quote(f'{project_name}.x{geom_num}')} io.x
for f in {project_name_q}.*; do
    [ -e "$f" ] || continue
    suffix="${{f#$prefix}}"
    [ -e "io.$suffix" ] || link_or_copy "$f" "io.$suffix"
done
lib_base=""
if [ -d {ras_exe_dir_q}/libs ]; then
    lib_base={ras_exe_dir_q}/libs
elif [ -d "$(dirname {ras_exe_dir_q})/libs" ]; then
    lib_base="$(dirname {ras_exe_dir_q})/libs"
fi
if [ -n "$lib_base" ]; then
    ld_path="$lib_base"
    for d in "$lib_base"/*; do
        if [ -d "$d" ]; then
            ld_path="$ld_path:$d"
        fi
    done
else
    ld_path={ras_exe_dir_q}
fi
set +e
state_file={state_file_q}
owner_token={lease_token_q}
setsid --wait bash -c 'state_file=$1; owner_token=$2; shift 2; command_args=("$@"); stat_text=$(cat /proc/$$/stat) || exit 125; stat_tail="${{stat_text##*) }}"; set -- $stat_tail; solver_pgid=$3; solver_start=${{20}}; [ "$solver_pgid" = "$$" ] || exit 125; set -o noclobber; printf "ras_commander_wsl_identity_v2 token=%s pid=%s start=%s pgid=%s\n" "$owner_token" "$$" "$solver_start" "$solver_pgid" > "$state_file" || exit 125; sync "$state_file" || exit 125; exec env "${{command_args[@]}}"' ras-commander-wsl "$state_file" "$owner_token" "LD_LIBRARY_PATH=$ld_path" {ras_exe_q} {tmp_hdf_q} {geom_arg_q} > {log_path_q} 2>&1 &
wrapper_pid=$!
wait "$wrapper_pid"
solver_rc=$?
solver_pid=""
solver_start=""
solver_pgid=""
state_owner_token=""
if IFS=' ' read -r schema token_field pid_field start_field pgid_field < "$state_file"; then
    state_owner_token="${{token_field#token=}}"
    solver_pid="${{pid_field#pid=}}"
    solver_start="${{start_field#start=}}"
    solver_pgid="${{pgid_field#pgid=}}"
fi
case "$solver_pid:$solver_start:$solver_pgid" in
    *[!0-9:]*) solver_pid="" ;;
esac
if [ "$state_owner_token" = "$owner_token" ] && [ -n "$solver_pid" ] && [ "$solver_pid" = "$solver_pgid" ]; then
    if kill -0 -- "-$solver_pgid" 2>/dev/null; then
        group_quiescent=0
    else
        group_quiescent=1
    fi
    printf '__RAS_COMMANDER_WSL_EXIT_PROOF__ pid=%s start=%s pgid=%s rc=%s quiescent=%s\n' "$solver_pid" "$solver_start" "$solver_pgid" "$solver_rc" "$group_quiescent"
else
    printf '__RAS_COMMANDER_WSL_EXIT_PROOF__ invalid_identity=1 rc=%s\n' "$solver_rc"
fi
exit "$solver_rc"
"""

        max_attempts = 2 if retry else 1
        last_execution_details: Dict[str, Any] = {}

        def settle_plan_lease(*, release: bool) -> bool:
            if release:
                return RasCmdr._release_destination_promotion_lock(
                    wsl_plan_lease
                )
            RasCmdr._retain_wsl_plan_lease(wsl_plan_lease)
            return False

        for attempt in range(1, max_attempts + 1):
            logger.info(
                f"WSL Linux execution attempt {attempt}/{max_attempts} for plan {plan_number}"
            )

            # Remove any leftover io.tmp.hdf from previous run
            io_tmp_hdf = project_dir / "io.tmp.hdf"
            if io_tmp_hdf.exists():
                io_tmp_hdf.unlink()

            proc = None
            launcher_pid = None
            try:
                proc = subprocess.Popen(
                    ["wsl", "bash", "-lc", script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                )
                launcher_pid = getattr(proc, "pid", None)
                if (
                    isinstance(launcher_pid, bool)
                    or not isinstance(launcher_pid, int)
                    or launcher_pid <= 0
                ):
                    launcher_pid = None
                stdout, stderr = proc.communicate(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.communicate(timeout=5)
                except BaseException:
                    pass
                identity, recovery, state_cleared = (
                    RasCmdr._recover_wsl_from_state(
                        state_path,
                        expected_owner_token=wsl_plan_lease["token"],
                    )
                )
                last_execution_details = dict(initial_execution_details)
                last_execution_details.update(
                    {
                        "calculation_attempted": proc is not None,
                        "solver_quiescence_confirmed": recovery[
                            "quiescence_confirmed"
                        ],
                        "wsl_launcher_pid": launcher_pid,
                        "linux_solver_pid": (
                            None
                            if identity is None
                            else identity["solver_pid"]
                        ),
                        "linux_solver_start_time_ticks": (
                            None
                            if identity is None
                            else identity["start_time_ticks"]
                        ),
                        "linux_process_group_id": (
                            None
                            if identity is None
                            else identity["process_group_id"]
                        ),
                        "wsl_supervision_recovery": recovery,
                        "wsl_supervision_state_cleared": state_cleared,
                        "failure_stage": "solver_timeout",
                    }
                )
                last_execution_details["wsl_supervision_lease_released"] = (
                    settle_plan_lease(
                        release=bool(
                            recovery["quiescence_confirmed"] is True
                            and state_cleared
                        )
                    )
                )
                logger.error(
                    "Plan %s: WSL RasUnsteady timed out after %ss; exact "
                    "recovery status=%s",
                    plan_number,
                    timeout_sec,
                    recovery["status"],
                )
                return ComputeResult(
                    success=False,
                    results_df_row=None,
                    execution_details=last_execution_details,
                )
            except BaseException as exc:
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.communicate(timeout=5)
                    except BaseException:
                        pass
                identity, recovery, state_cleared = (
                    RasCmdr._recover_wsl_from_state(
                        state_path,
                        expected_owner_token=wsl_plan_lease["token"],
                    )
                )
                interrupted_details = dict(initial_execution_details)
                interrupted_details.update(
                    {
                        "calculation_attempted": proc is not None,
                        "solver_quiescence_confirmed": recovery[
                            "quiescence_confirmed"
                        ],
                        "wsl_launcher_pid": launcher_pid,
                        "linux_solver_pid": (
                            None
                            if identity is None
                            else identity["solver_pid"]
                        ),
                        "linux_solver_start_time_ticks": (
                            None
                            if identity is None
                            else identity["start_time_ticks"]
                        ),
                        "linux_process_group_id": (
                            None
                            if identity is None
                            else identity["process_group_id"]
                        ),
                        "wsl_supervision_recovery": recovery,
                        "wsl_supervision_state_cleared": state_cleared,
                        "failure_stage": "solver_interrupted",
                    }
                )
                interrupted_details["wsl_supervision_lease_released"] = (
                    settle_plan_lease(
                        release=bool(
                            recovery["quiescence_confirmed"] is True
                            and state_cleared
                        )
                    )
                )
                try:
                    setattr(exc, "execution_details", interrupted_details)
                except Exception:
                    pass
                raise
            else:
                rc = proc.returncode
            proof = RasCmdr._parse_wsl_solver_exit_proof(stdout)
            identity, identity_error = (
                RasCmdr._read_wsl_supervision_identity(
                    state_path,
                    expected_owner_token=wsl_plan_lease["token"],
                )
            )
            proof_matches_identity = bool(
                identity is not None
                and proof["solver_pid"] == identity["solver_pid"]
                and proof["start_time_ticks"]
                == identity["start_time_ticks"]
                and proof["process_group_id"]
                == identity["process_group_id"]
                and proof["reported_returncode"] == rc
                and proof["quiescence_confirmed"] is True
            )
            recovery: Optional[Dict[str, Any]] = None
            state_cleared = False
            if proof_matches_identity:
                state_cleared = RasCmdr._clear_wsl_supervision_state(
                    state_path,
                    identity,
                )
                quiescence_confirmed: Optional[bool] = True
            else:
                identity, recovery, state_cleared = (
                    RasCmdr._recover_wsl_from_state(
                        state_path,
                        expected_owner_token=wsl_plan_lease["token"],
                    )
                )
                quiescence_confirmed = recovery[
                    "quiescence_confirmed"
                ]
            last_execution_details = dict(initial_execution_details)
            last_execution_details.update(
                {
                    "calculation_attempted": True,
                    "solver_quiescence_confirmed": quiescence_confirmed,
                    "wsl_launcher_pid": launcher_pid,
                    "linux_solver_pid": (
                        proof["solver_pid"]
                        if identity is None
                        else identity["solver_pid"]
                    ),
                    "linux_solver_start_time_ticks": (
                        proof["start_time_ticks"]
                        if identity is None
                        else identity["start_time_ticks"]
                    ),
                    "linux_process_group_id": (
                        proof["process_group_id"]
                        if identity is None
                        else identity["process_group_id"]
                    ),
                    "linux_reported_returncode": proof[
                        "reported_returncode"
                    ],
                    "wsl_exit_proof": proof,
                    "wsl_supervision_identity_error": identity_error,
                    "wsl_supervision_recovery": recovery,
                    "wsl_supervision_state_cleared": state_cleared,
                }
            )
            if quiescence_confirmed is not True:
                last_execution_details["failure_stage"] = (
                    "solver_quiescence"
                )
                logger.error(
                    "Plan %s: WSL solver process-group exit was not proved; "
                    "preserving all visible result families and refusing "
                    "validation, promotion, finalization, and retry",
                    plan_number,
                )
                last_execution_details[
                    "wsl_supervision_lease_released"
                ] = settle_plan_lease(release=False)
                return ComputeResult(
                    success=False,
                    results_df_row=None,
                    execution_details=last_execution_details,
                )
            if not state_cleared:
                last_execution_details["failure_stage"] = (
                    "wsl_supervision_state_release"
                )
                last_execution_details[
                    "wsl_supervision_lease_released"
                ] = settle_plan_lease(release=False)
                logger.error(
                    "Plan %s: solver quiescence was proved but its owned "
                    "supervision state could not be cleared; refusing "
                    "finalization and retaining the duplicate-run lease",
                    plan_number,
                )
                return ComputeResult(
                    success=False,
                    results_df_row=None,
                    execution_details=last_execution_details,
                )

            # The Linux shell waited for the exact solver process and proved
            # its process group empty. Only this positive receipt authorizes
            # removal of an opposing result recreated by HEC-RAS.
            try:
                finalize_plan_execution_artifacts(
                    plan_number,
                    output_format="hdf",
                    ras_object=ras_obj,
                )
            except Exception:
                last_execution_details["failure_stage"] = (
                    "result_artifact_finalization"
                )
                last_execution_details[
                    "wsl_supervision_lease_released"
                ] = settle_plan_lease(release=True)
                raise
            last_execution_details["result_artifacts_finalized"] = True

            if rc == 0:
                ok, reason = RasCmdr._validate_linux_solve(
                    log_path,
                    tmp_hdf,
                    plan_number,
                )
                if ok:
                    subprocess.run(
                        ["wsl", "bash", "-lc", cleanup_script],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    plan_hdf = RasCmdr._get_hdf_path(plan_number, ras_obj)
                    release_native_sessions(tmp_hdf, plan_hdf)
                    shutil.move(str(tmp_hdf), str(plan_hdf))
                    logger.debug(
                        f"Renamed {tmp_hdf.name} -> {plan_hdf.name}"
                    )

                    try:
                        ras_obj.plan_df = ras_obj.get_plan_entries()
                        ras_obj.update_results_df(plan_numbers=[plan_number])
                        mask = ras_obj.results_df['plan_number'] == plan_number
                        results_row = (
                            ras_obj.results_df[mask].iloc[0].copy()
                            if mask.any()
                            else None
                        )
                    except Exception as e:
                        logger.debug(
                            f"Could not extract results_df_row: {e}"
                        )
                        results_row = None

                    return ComputeResult(
                        success=True,
                        results_df_row=results_row,
                        execution_details={
                            **last_execution_details,
                            "wsl_supervision_lease_released": (
                                settle_plan_lease(release=True)
                            ),
                        },
                    )

                logger.error(
                    f"Plan {plan_number}: WSL RasUnsteady exited 0 but the "
                    f"solve did not produce a valid result: {reason}"
                )
            else:
                try:
                    tail = (
                        log_path.read_text(errors='replace')[-800:]
                        if log_path.exists()
                        else ""
                    )
                except OSError:
                    tail = "(log unreadable)"
                logger.error(
                    f"Plan {plan_number}: WSL RasUnsteady exited with code "
                    f"{rc}. stdout={stdout.strip()} stderr={stderr.strip()} "
                    f"log tail={tail}"
                )

            if attempt < max_attempts:
                logger.info(f"Retrying in {retry_delay_sec}s...")
                time.sleep(retry_delay_sec)

        subprocess.run(
            ["wsl", "bash", "-lc", cleanup_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return ComputeResult(
            success=False,
            results_df_row=None,
            execution_details={
                **last_execution_details,
                "wsl_supervision_lease_released": settle_plan_lease(
                    release=True
                ),
            },
        )
