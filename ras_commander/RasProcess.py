"""
RasProcess - Wrapper for RasProcess.exe CLI automation

This module provides functionality to automate HEC-RAS mapping operations through
the undocumented RasProcess.exe command-line interface. It enables headless
generation of stored maps, preprocessing, and other RASMapper operations.

Key Features:
- Generate stored maps (WSE, Depth, Velocity, etc.) without GUI
- Support for Max/Min profiles and specific timesteps
- Automatic .rasmap modification for stored map configuration
- Georeferencing fix for StoreMap command bug
- **Linux support via Wine** (headless, no display required)

Classes:
    RasProcess: Static class for RasProcess.exe CLI operations

Note:
    RasProcess.exe is an undocumented CLI tool bundled with HEC-RAS that exposes
    RASMapper automation functionality. See rasmapper_docs/16_rasprocess_cli_reference.md
    for complete documentation.

Linux/Wine Support:
    On Linux, RasProcess.exe runs under Wine with .NET Framework 4.8.
    Requirements:
    - Wine 8.0+ (64-bit prefix)
    - winetricks: dotnet48, gdiplus, corefonts
    - HEC-RAS DLLs copied into Wine prefix (see setup_wine_environment())

    The module auto-detects Linux and wraps commands with Wine automatically.
    No code changes needed for users — just install the Wine environment.
"""

import fnmatch
import functools
import hashlib
import inspect
import json
import ntpath
import os
import re
import socket
import struct
import sys
import subprocess
import tempfile
import threading
import time
import uuid
import warnings
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Union, Optional, List, Dict, Any, Sequence, Tuple
from datetime import datetime
import shutil
import platform
import numpy as np
import pandas as pd


class StoredMapProductsIncompleteError(RuntimeError):
    """Raised when StoreAllMaps ran but did not produce every requested product.

    Successfully generated products are preserved on disk before this error is
    raised. ``frame`` holds the complete per-product DataFrame (including the
    ``status`` column) and ``missing`` lists the missing product rows.
    """

    def __init__(self, message: str, frame: pd.DataFrame):
        super().__init__(message)
        self.frame = frame
        missing = frame[frame["status"] != "generated"].astype(object)
        self.missing = missing.where(pd.notna(missing), None).to_dict(orient="records")


@dataclass
class ProjectionInfo:
    """
    Terrain projection information extracted from .rasmap XML.

    Attributes:
        prj_path: Path to projection file (.prj) if found, None otherwise
        terrain_path: First terrain TIF file if found, None otherwise
        terrain_paths: All terrain TIF files referenced by rasmap terrain layers
    """

    prj_path: Optional[Path]
    terrain_path: Optional[Path]
    terrain_paths: Tuple[Path, ...] = ()


@dataclass
class WineConfig:
    """
    Configuration for Wine-based execution on Linux.

    Attributes:
        wine_prefix: Path to the Wine prefix directory (WINEPREFIX)
        wine_executable: Path to the wine binary (default: 'wine')
        ras_install_dir: Path to HEC-RAS DLLs within the Wine prefix drive_c
    """

    wine_prefix: Path
    wine_executable: str = "wine"
    ras_install_dir: Optional[Path] = None


from ._ras_text import _normalize_ras_newlines, _write_ras_text, _write_ras_xml
from ._rasprocess_messages import native_failure_message, native_warning_messages
from .RasPrj import ras
from .RasMap import RasMap
from ._execution_types import BenefitAreaConfig
from .RasUtils import RasUtils
from .LoggingConfig import get_logger
from .Decorators import log_call
from .fast_hdf import read_attr, read_typed, release_native_sessions, reraise_required
from ._native_helper import (
    _is_wine_helper_runtime,
    normalize_store_map_render_mode,
    run_store_all_maps_helper,
    run_store_map_helper,
    store_maps_runtime_provenance,
)
from .RasterPerformance import (
    ProcessTreeProfiler,
    StoreMapPerformanceOptions,
    StoreMapProfileResult,
    StoreMapResourceEstimate,
    TerrainResourceEstimate,
    get_system_memory_snapshot,
)

# Optional rasterio for georeferencing fix
try:
    import rasterio
    from rasterio.crs import CRS

    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False

logger = get_logger(__name__)

# Detect platform once at import time
IS_LINUX = platform.system() == "Linux"
IS_WINDOWS = platform.system() == "Windows"

_STORE_MAPS_LOCKS: Dict[str, threading.RLock] = {}
_STORE_MAPS_LOCKS_GUARD = threading.Lock()
_STORE_MAPS_LOCK_STATE = threading.local()

_STORE_MAP_HELPER_TYPES = {
    "elevation": "WSEL",
    "depth": "Depth",
    "velocity": "Velocity",
}


class _PerformanceUnset:
    """Stable repr for omitted deprecated keyword aliases in API signatures."""

    def __repr__(self) -> str:
        return "UNSET"


_PERFORMANCE_UNSET = _PerformanceUnset()


def _resolve_store_map_worker_count(
    max_workers: Optional[int],
    job_count: int,
    memory_per_worker_mb: int,
    reserve_memory_mb: int,
) -> int:
    """Return a conservative CPU- and memory-bounded helper count."""
    if max_workers is not None and max_workers < 1:
        raise ValueError(f"max_workers must be positive or None, got: {max_workers}")
    if memory_per_worker_mb < 1:
        raise ValueError(
            "memory_per_worker_mb must be positive, got: " f"{memory_per_worker_mb}"
        )
    if reserve_memory_mb < 0:
        raise ValueError(
            f"reserve_memory_mb must be non-negative, got: {reserve_memory_mb}"
        )
    if job_count < 1:
        return 1

    cpu_limit = max(1, os.cpu_count() or 1)
    requested_limit = cpu_limit if max_workers is None else max_workers
    memory_limit = job_count

    try:
        import psutil

        memory = psutil.virtual_memory()
        reserve_bytes = max(
            reserve_memory_mb * 1024 * 1024,
            int(memory.total * 0.25),
        )
        usable_bytes = max(0, int(memory.available) - reserve_bytes)
        worker_bytes = memory_per_worker_mb * 1024 * 1024
        memory_limit = max(1, usable_bytes // worker_bytes)
    except (ImportError, OSError, AttributeError):
        logger.debug(
            "Could not inspect available memory; StoreMap worker count will "
            "use the requested and CPU limits only.",
            exc_info=True,
        )

    return max(
        1,
        min(job_count, requested_limit, cpu_limit, int(memory_limit)),
    )


def _estimate_store_map_worker_memory_mb(
    terrain_paths: Tuple[Path, ...],
    configured_floor_mb: int,
) -> int:
    """Estimate per-helper memory from active terrain raster dimensions.

    Compressed TIFF file size substantially understates peak StoreMap memory
    for large watersheds.  RASMapperLib processes Float32 terrain tiles with
    up to 32 parallel workers, reusable tile buffers, result/HDF caches, and a
    queued TIFF writer.  Spring River measurements reached roughly 2.5 times
    one uncompressed output surface per helper, so use four surfaces plus
    512 MiB of process overhead as a conservative concurrency budget.  This is
    an empirical scheduling guard, not a claim that TiffAssist allocates four
    full-grid arrays.  The caller's configured value remains a minimum for
    small or unreadable data.
    """
    if configured_floor_mb < 1:
        raise ValueError(
            "configured_floor_mb must be positive, got: " f"{configured_floor_mb}"
        )
    if not HAS_RASTERIO or not terrain_paths:
        return configured_floor_mb

    uncompressed_surface_bytes = 0
    inspected_paths = 0
    for terrain_path in terrain_paths:
        try:
            with rasterio.open(_windows_extended_length_path(terrain_path)) as src:
                # Stored results are Float32 even when terrain storage is narrower.
                bytes_per_cell = max(4, np.dtype(src.dtypes[0]).itemsize)
                uncompressed_surface_bytes += src.width * src.height * bytes_per_cell
                inspected_paths += 1
        except (OSError, ValueError, TypeError):
            logger.debug(
                "Could not inspect terrain dimensions for StoreMap memory "
                "estimation: %s",
                terrain_path,
                exc_info=True,
            )

    if not inspected_paths:
        return configured_floor_mb

    overhead_bytes = 512 * 1024 * 1024
    estimated_bytes = uncompressed_surface_bytes * 4 + overhead_bytes
    estimated_mb = (estimated_bytes + 1024 * 1024 - 1) // (1024 * 1024)
    return max(configured_floor_mb, estimated_mb)


def _coerce_store_map_performance_options(
    performance: Optional[StoreMapPerformanceOptions],
    max_workers: Any = _PERFORMANCE_UNSET,
    memory_per_worker_mb: Any = _PERFORMANCE_UNSET,
    reserve_memory_mb: Any = _PERFORMANCE_UNSET,
) -> Tuple[StoreMapPerformanceOptions, bool]:
    """Resolve the stable options object and keyword-only migration aliases."""
    aliases_used = any(
        value is not _PERFORMANCE_UNSET
        for value in (max_workers, memory_per_worker_mb, reserve_memory_mb)
    )
    if performance is not None and aliases_used:
        raise ValueError(
            "performance cannot be combined with max_workers, "
            "memory_per_worker_mb, or reserve_memory_mb"
        )
    if performance is not None:
        if not isinstance(performance, StoreMapPerformanceOptions):
            raise TypeError("performance must be a StoreMapPerformanceOptions")
        return performance, True
    if not aliases_used:
        return StoreMapPerformanceOptions(), False

    warnings.warn(
        "max_workers, memory_per_worker_mb, and reserve_memory_mb are "
        "deprecated StoreMap keywords; use StoreMapPerformanceOptions via "
        "performance= instead.",
        DeprecationWarning,
        stacklevel=3,
    )
    return (
        StoreMapPerformanceOptions(
            max_workers=(1 if max_workers is _PERFORMANCE_UNSET else max_workers),
            minimum_worker_memory_mb=(
                600
                if memory_per_worker_mb is _PERFORMANCE_UNSET
                else memory_per_worker_mb
            ),
            reserve_memory_mb=(
                4096 if reserve_memory_mb is _PERFORMANCE_UNSET else reserve_memory_mb
            ),
        ),
        True,
    )


def _terrain_resource_estimates(
    terrain_paths: Sequence[Path],
) -> Tuple[Tuple[TerrainResourceEstimate, ...], Tuple[str, ...]]:
    estimates = []
    warnings_found = []
    if not HAS_RASTERIO:
        return (), ("rasterio is unavailable; terrain dimensions were not inspected",)
    if not terrain_paths:
        return (), ("no active terrain rasters were discovered in the .rasmap",)
    for terrain_path in terrain_paths:
        try:
            with rasterio.open(_windows_extended_length_path(terrain_path)) as source:
                cell_count = int(source.width * source.height)
                estimates.append(
                    TerrainResourceEstimate(
                        path=Path(terrain_path),
                        width=int(source.width),
                        height=int(source.height),
                        dtype=str(source.dtypes[0]),
                        cell_count=cell_count,
                        float32_surface_mb=round(
                            cell_count * 4 / (1024 * 1024),
                            3,
                        ),
                    )
                )
        except (OSError, ValueError, TypeError) as exc:
            warnings_found.append(f"could not inspect terrain {terrain_path}: {exc}")
    return tuple(estimates), tuple(warnings_found)


def _store_map_admission_reasons(
    estimate: StoreMapResourceEstimate,
) -> Tuple[str, ...]:
    snapshot = get_system_memory_snapshot()
    required_mb = estimate.effective_reserve_mb + estimate.estimated_worker_private_mb
    reasons = []
    if snapshot.available_physical_mb < required_mb:
        reasons.append(
            "available physical memory "
            f"{snapshot.available_physical_mb} MiB is below required "
            f"{required_mb} MiB"
        )
    if (
        snapshot.commit_headroom_mb is not None
        and snapshot.commit_headroom_mb < required_mb
    ):
        reasons.append(
            f"commit headroom {snapshot.commit_headroom_mb} MiB is below "
            f"required {required_mb} MiB"
        )
    return tuple(reasons)


def _wait_for_store_map_admission(
    estimate: StoreMapResourceEstimate,
    performance: StoreMapPerformanceOptions,
) -> None:
    """Apply the configured policy immediately before one helper launch."""
    deadline = time.monotonic() + performance.admission_wait_timeout_seconds
    while True:
        reasons = _store_map_admission_reasons(estimate)
        if not reasons or performance.memory_policy == "ignore":
            return
        if performance.memory_policy == "warn":
            logger.warning(
                "Launching StoreMap helper despite memory warning: %s",
                "; ".join(reasons),
            )
            return
        if time.monotonic() >= deadline:
            raise MemoryError(
                "Timed out waiting for StoreMap memory admission: " + "; ".join(reasons)
            )
        time.sleep(performance.admission_poll_interval_seconds)


def _validate_native_job_cap_route(performance, map_types, *, wine_runtime=None):
    """Refuse unsupported cap routes before output or project-file mutation."""
    if performance.native_job_memory_limit_mb is None:
        return
    if (platform.system() != "Windows"
            or (wine_runtime if wine_runtime is not None else _is_wine_helper_runtime())):
        raise ValueError("native_job_memory_limit_mb requires the direct native Windows helper")
    if (tuple(map_types) != ("inundation_boundary",)
            or performance.native_polygon_serial is not True
            or performance.max_workers != 1 or performance.memory_policy != "enforce"
            or performance.worker_memory_override_mb is not None):
        raise ValueError("native_job_memory_limit_mb requires serial boundary-only, max_workers=1 and enforce policy without an override")


def _preflight_native_job_cap(limit_mib):
    """Verify the packaged helper's OS job cap without loading HEC-RAS/model data."""
    from ._native_helper import probe_native_job_memory_limit
    proof = probe_native_job_memory_limit(limit_mib, timeout=15)
    expected = f"NATIVE_JOB_MEMORY_LIMIT_EFFECTIVE_MIB={limit_mib}"
    if (not isinstance(proof, dict) or type(proof.get("limit_mib")) is not int
            or proof["limit_mib"] != limit_mib
            or expected not in str(proof.get("stdout", "")).splitlines()
            or not isinstance(proof.get("helper_sha256"), str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", proof["helper_sha256"])):
        raise RuntimeError("Native job memory limit preflight proof is missing or inconsistent")
    return proof


def _run_memory_admitted_store_map_jobs(
    jobs: Sequence[Tuple[str, str, Path]],
    worker_count: int,
    performance: StoreMapPerformanceOptions,
    estimate: StoreMapResourceEstimate,
    runner,
) -> Dict[str, subprocess.CompletedProcess]:
    """Run helper jobs with a live check immediately before each launch."""
    pending = list(jobs)
    active = {}
    results: Dict[str, subprocess.CompletedProcess] = {}
    deadline = time.monotonic() + performance.admission_wait_timeout_seconds
    warning_keys = set()

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        while pending or active:
            while pending and len(active) < worker_count:
                admission_reasons = _store_map_admission_reasons(estimate)
                if admission_reasons and performance.memory_policy == "enforce":
                    if active:
                        break
                    if time.monotonic() >= deadline:
                        raise MemoryError(
                            "Timed out waiting for StoreMap memory admission: "
                            + "; ".join(admission_reasons)
                        )
                    time.sleep(performance.admission_poll_interval_seconds)
                    continue
                if admission_reasons and performance.memory_policy == "warn":
                    warning_key = tuple(admission_reasons)
                    if warning_key not in warning_keys:
                        warning_keys.add(warning_key)
                        logger.warning(
                            "Launching StoreMap helper despite memory warning: %s",
                            "; ".join(admission_reasons),
                        )

                map_key, helper_map_type, output_base = pending.pop(0)
                future = executor.submit(
                    runner,
                    map_key,
                    helper_map_type,
                    output_base,
                )
                active[future] = map_key

            if not active:
                continue
            completed, _ = wait(
                active,
                timeout=performance.admission_poll_interval_seconds,
                return_when=FIRST_COMPLETED,
            )
            for future in completed:
                map_key = active.pop(future)
                try:
                    result = future.result()
                except Exception:
                    # Do not admit any further work after an execution failure.
                    # The executor context still waits for helpers that were already
                    # launched, preserving their cleanup and result-HDF safeguards.
                    pending.clear()
                    raise
                results[map_key] = result
                if result.returncode != 0:
                    # Stop scheduling pending map types after the first native
                    # helper failure. Already-running helpers are allowed to finish.
                    pending.clear()

    return results


def _windows_extended_length_path(path: Union[str, Path]) -> str:
    """Return an extended-length path on Windows and a normal path elsewhere."""
    path_str = os.fspath(path)
    if not IS_WINDOWS or path_str.startswith("\\\\?\\"):
        return path_str

    absolute_path = ntpath.abspath(path_str)
    if absolute_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute_path[2:]
    return "\\\\?\\" + absolute_path


def _iterdir_paths(directory: Union[str, Path]) -> List[Path]:
    """List a directory while preserving normal Path values for callers."""
    directory_path = Path(directory)
    with os.scandir(_windows_extended_length_path(directory_path)) as entries:
        return [directory_path / entry.name for entry in entries]


def _glob_paths(directory: Union[str, Path], pattern: str) -> List[Path]:
    """Match direct children using extended-length-safe directory scanning."""
    return sorted(
        (
            path
            for path in _iterdir_paths(directory)
            if fnmatch.fnmatch(path.name, pattern)
        ),
        key=lambda path: path.name.casefold(),
    )


def _serialize_store_maps(func):
    """Serialize rasmap mutation for one project across threads/processes.

    ``StoreAllMaps`` temporarily edits the project's shared ``.rasmap``.  A
    re-entrant in-process lock protects threads and nested BenefitArea calls;
    an atomically created directory extends the same exclusion to other Python
    processes using the project.  A lock left by a killed process is preserved
    for diagnosis rather than guessed stale and deleted behind another host.
    """
    signature = inspect.signature(func)

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        bound = signature.bind_partial(*args, **kwargs)
        ras_obj = bound.arguments.get("ras_object") or ras
        project_folder = getattr(ras_obj, "project_folder", None)
        project_name = getattr(ras_obj, "project_name", None)
        if not project_folder or not project_name:
            return func(*args, **kwargs)

        lock_dir = Path(project_folder) / f".{project_name}.storemaps.lock"
        lock_key = os.path.normcase(os.path.abspath(lock_dir))
        with _STORE_MAPS_LOCKS_GUARD:
            thread_lock = _STORE_MAPS_LOCKS.setdefault(
                lock_key,
                threading.RLock(),
            )

        timeout = max(float(bound.arguments.get("timeout", 600)), 0.0)
        deadline = time.monotonic() + timeout
        if not thread_lock.acquire(timeout=timeout):
            raise TimeoutError(
                "Timed out waiting for another StoreMaps call in this Python "
                f"process to release project {project_name!r}"
            )
        try:
            depths = getattr(_STORE_MAPS_LOCK_STATE, "depths", None)
            if depths is None:
                depths = {}
                _STORE_MAPS_LOCK_STATE.depths = depths

            depth = depths.get(lock_key, 0)
            owns_directory = depth == 0
            if owns_directory:
                while True:
                    try:
                        os.mkdir(_windows_extended_length_path(lock_dir))
                        break
                    except FileExistsError:
                        if time.monotonic() >= deadline:
                            owner_path = lock_dir / "owner.txt"
                            try:
                                owner = owner_path.read_text(
                                    encoding="utf-8",
                                ).strip()
                            except OSError:
                                owner = "owner metadata unavailable"
                            raise TimeoutError(
                                "Timed out waiting for StoreMaps project lock "
                                f"{lock_dir} ({owner}). If no mapping process is "
                                "running, remove this stale lock directory and retry."
                            )
                        time.sleep(0.1)

                owner_path = lock_dir / "owner.txt"
                try:
                    owner_path.write_text(
                        f"host={socket.gethostname()} pid={os.getpid()} "
                        f"thread={threading.get_ident()}",
                        encoding="utf-8",
                    )
                except OSError as exc:
                    logger.warning(
                        "Could not write StoreMaps lock owner metadata %s: %s",
                        owner_path,
                        exc,
                    )

            depths[lock_key] = depth + 1
            try:
                return func(*args, **kwargs)
            finally:
                remaining = depths[lock_key] - 1
                if remaining:
                    depths[lock_key] = remaining
                else:
                    depths.pop(lock_key, None)
                    if owns_directory:
                        try:
                            os.remove(
                                _windows_extended_length_path(lock_dir / "owner.txt")
                            )
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            logger.warning(
                                "Could not remove StoreMaps lock metadata %s: %s",
                                lock_dir / "owner.txt",
                                exc,
                            )
                        try:
                            os.rmdir(_windows_extended_length_path(lock_dir))
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            logger.warning(
                                "Could not release StoreMaps project lock %s: %s",
                                lock_dir,
                                exc,
                            )
        finally:
            thread_lock.release()

    return wrapper


class RasProcess:
    """
    Static class for automating HEC-RAS operations via RasProcess.exe CLI.

    This class provides methods to:
    - Find RasProcess.exe in standard HEC-RAS installation paths
    - Generate stored maps using StoreAllMaps command
    - Configure stored maps in .rasmap files
    - Fix georeferencing issues in generated TIFs
    - **Run on Linux via Wine** (auto-detected, no code changes needed)

    All methods are static and follow the ras-commander pattern of accepting
    an optional ras_object parameter for multi-project support.

    Example (Windows - unchanged):
        >>> from ras_commander import init_ras_project, RasProcess
        >>> init_ras_project("path/to/project", "7.0")
        >>> results = RasProcess.store_maps(
        ...     plan_number="01",
        ...     output_folder="Maps",
        ...     wse=True,
        ...     depth=True,
        ...     velocity=True
        ... )

    Example (Linux with Wine):
        >>> from ras_commander import init_ras_project, RasProcess
        >>> # Auto-detects Linux and uses default Wine prefix
        >>> init_ras_project("/path/to/project", "7.0")
        >>> results = RasProcess.store_maps(plan_number="01")
        >>>
        >>> # Or configure Wine explicitly:
        >>> RasProcess.configure_wine(
        ...     wine_prefix="/opt/hecras-wine",
        ...     ras_install_dir="/opt/hecras-wine/drive_c/HEC-RAS/6.6"
        ... )
    """

    @staticmethod
    @log_call
    def get_store_maps_runtime_provenance(ras_object=None) -> Dict[str, Any]:
        """Return content identities for the actual StoreMaps runtime."""

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        hecras_dir = Path(str(ras_obj.ras_exe_path)).parent
        if not hecras_dir.is_dir():
            raise FileNotFoundError(f"HEC-RAS directory not found: {hecras_dir}")
        return store_maps_runtime_provenance(hecras_dir)

    # Map type definitions: (xml_name, display_name, needs_profile)
    MAP_TYPES = {
        "wse": ("elevation", "WSE", True),
        "depth": ("depth", "Depth", True),
        "velocity": ("velocity", "Velocity", True),
        "froude": ("froude", "Froude", True),
        "shear_stress": ("Shear", "Shear Stress", True),
        "depth_x_velocity": ("depth and velocity", "D * V", True),
        "depth_x_velocity_sq": ("depth and velocity squared", "D * V^2", True),
        "flow": ("flow", "Flow", True),
        # XML names verified against the RasMapperLib.dll MapTypes table
        # (identical in 6.6 and 7.0.1): "arrival time" (with space) and
        # "fraction inundated". These types use the ArrivalDepth threshold
        # attribute and label outputs "(<depth><unit> hrs)" instead of the
        # profile name.
        "arrival_time": ("arrival time", "Arrival Time", False),
        "duration": ("duration", "Duration", False),
        "percent_inundated": ("fraction inundated", "Percent Time Inundated", False),
        # NOTE: RasMapperLib has no 'recession' MapType (verified 6.6/7.0.1).
        # Recession time = arrival_time + duration; derive it downstream.
        "inundation_boundary": ("depth", "Inundation Boundary", False),
    }

    # Standard HEC-RAS installation paths (Windows)
    RAS_INSTALL_PATHS = [
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.6",
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.5",
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.4.1",
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.4",
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.3.1",
        r"C:\Program Files (x86)\HEC\HEC-RAS\6.3",
        r"C:\Program Files\HEC\HEC-RAS\6.6",
        r"C:\Program Files\HEC\HEC-RAS\6.5",
    ]

    # Default Wine prefix paths to search on Linux
    WINE_PREFIX_PATHS = [
        "/opt/hecras-wine",
        os.path.expanduser("~/.wine"),
        os.path.expanduser("~/hecras-wine"),
    ]

    # Wine configuration (class-level, set via configure_wine())
    _wine_config: Optional[WineConfig] = None

    # ------------------------------------------------------------------ #
    #  Wine / Linux Support Methods
    # ------------------------------------------------------------------ #

    @staticmethod
    def configure_wine(
        wine_prefix: Union[str, Path] = None,
        wine_executable: str = "wine",
        ras_install_dir: Union[str, Path] = None,
    ) -> WineConfig:
        """
        Configure Wine environment for Linux execution.

        Call this once before using RasProcess on Linux if the defaults
        don't match your setup. If not called, auto-detection is used.

        Args:
            wine_prefix: Path to WINEPREFIX (default: auto-detect from WINE_PREFIX_PATHS)
            wine_executable: Wine binary name or path used to launch
                            Windows executables under Wine. Auxiliary tools
                            such as ``winepath`` are resolved automatically.
            ras_install_dir: Path to directory containing RasProcess.exe and DLLs.
                           Can be a Linux path (under drive_c/) or left None for auto-detect.

        Returns:
            WineConfig instance that was set.

        Example:
            >>> RasProcess.configure_wine(
            ...     wine_prefix="/opt/hecras-wine",
            ...     ras_install_dir="/opt/hecras-wine/drive_c/HEC-RAS"
            ... )
        """
        if wine_prefix is None:
            wine_prefix = RasProcess._find_wine_prefix()
            if wine_prefix is None:
                raise FileNotFoundError(
                    "No Wine prefix found. Searched: "
                    + ", ".join(RasProcess.WINE_PREFIX_PATHS)
                    + ". Set WINEPREFIX or call configure_wine(wine_prefix=...)"
                )

        wine_prefix = Path(wine_prefix)
        if not wine_prefix.exists():
            raise FileNotFoundError(f"Wine prefix not found: {wine_prefix}")

        ras_dir = Path(ras_install_dir) if ras_install_dir else None

        config = WineConfig(
            wine_prefix=wine_prefix,
            wine_executable=wine_executable,
            ras_install_dir=ras_dir,
        )
        RasProcess._wine_config = config
        ras_dir_state = "configured" if ras_dir is not None else "not configured"
        logger.info(
            "Wine configured for RasProcess: executable=%s, ras_dir=%s",
            wine_executable,
            ras_dir_state,
        )
        logger.debug(
            "Wine configuration paths: prefix=%s, ras_dir=%s", wine_prefix, ras_dir
        )
        return config

    @staticmethod
    def _find_wine_prefix() -> Optional[Path]:
        """Find an existing Wine prefix from standard locations or WINEPREFIX env."""
        # Check environment variable first
        env_prefix = os.environ.get("WINEPREFIX")
        if env_prefix and Path(env_prefix).exists():
            return Path(env_prefix)

        # Check standard paths
        for prefix_path in RasProcess.WINE_PREFIX_PATHS:
            p = Path(prefix_path)
            if p.exists() and (p / "drive_c").exists():
                return p

        return None

    @staticmethod
    def _get_wine_config() -> Optional[WineConfig]:
        """Get Wine config, auto-detecting if not explicitly configured."""
        if RasProcess._wine_config is not None:
            return RasProcess._wine_config

        if not IS_LINUX:
            return None

        # Auto-detect
        prefix = RasProcess._find_wine_prefix()
        if prefix is None:
            return None

        config = WineConfig(wine_prefix=prefix)
        RasProcess._wine_config = config
        logger.debug(f"Auto-detected Wine prefix: {prefix}")
        return config

    @staticmethod
    def _build_wine_env(
        wine_config: WineConfig = None,
        include_winedebug: bool = True,
    ) -> Dict[str, str]:
        """Build environment variables for Wine subprocess execution."""
        config = wine_config or RasProcess._get_wine_config()

        env = {**os.environ, "DISPLAY": ""}
        if config and config.wine_prefix:
            env["WINEPREFIX"] = str(config.wine_prefix)
        if include_winedebug:
            env["WINEDEBUG"] = "-all"

        return env

    @staticmethod
    def _resolve_wine_tool_executable(
        tool_name: str,
        wine_config: WineConfig = None,
    ) -> str:
        """
        Resolve an auxiliary Wine tool for the configured Wine install.

        For the main Wine runner, returns the configured ``wine_executable``.
        For tools like ``winepath``, prefer a sibling binary next to a
        path-based executable (for example ``/opt/wine/bin/wine64`` ->
        ``/opt/wine/bin/winepath``). Otherwise fall back to the generic tool
        name on ``PATH``.
        """
        config = wine_config or RasProcess._get_wine_config()
        if config is None:
            return tool_name

        if tool_name == "wine":
            return str(config.wine_executable)

        wine_executable = Path(str(config.wine_executable))
        if wine_executable.parent != Path(".") or wine_executable.is_absolute():
            sibling_tool = wine_executable.with_name(tool_name)
            if sibling_tool.exists():
                return str(sibling_tool)

        return tool_name

    @staticmethod
    def _linux_to_wine_path(linux_path: Union[str, Path]) -> str:
        """
        Convert a Linux filesystem path to a Wine/Windows path.

        Examples:
            /opt/hecras-wine/drive_c/projects/test → C:\\projects\\test
            /home/user/.wine/drive_c/HEC-RAS/6.6  → C:\\HEC-RAS\\6.6

        Args:
            linux_path: Path on the Linux filesystem (must be under drive_c/)

        Returns:
            Windows-style path string for use with Wine
        """
        linux_path = Path(linux_path).resolve()
        path_str = str(linux_path)

        # Find drive_c in the path
        drive_c_marker = "/drive_c/"
        idx = path_str.find(drive_c_marker)
        if idx == -1:
            # Try to use winepath if available
            wine_config = RasProcess._get_wine_config()
            if wine_config:
                try:
                    winepath_executable = RasProcess._resolve_wine_tool_executable(
                        "winepath",
                        wine_config,
                    )
                    result = subprocess.run(
                        [winepath_executable, "-w", str(linux_path)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        env=RasProcess._build_wine_env(
                            wine_config,
                            include_winedebug=False,
                        ),
                    )
                    if result.returncode == 0:
                        return result.stdout.strip()
                except (OSError, subprocess.TimeoutExpired):
                    pass
            # Fallback: return as-is (Wine can sometimes handle Unix paths)
            logger.warning(
                f"Cannot convert to Wine path (no drive_c/ found): {linux_path}"
            )
            return str(linux_path)

        # Extract the part after drive_c/
        relative = path_str[idx + len(drive_c_marker) :]
        # Convert to Windows path format
        win_path = "C:\\" + relative.replace("/", "\\")
        return win_path

    @staticmethod
    def _wine_to_linux_path(wine_path: str, wine_config: WineConfig = None) -> Path:
        """
        Convert a Wine/Windows path to a Linux filesystem path.

        Examples:
            C:\\projects\\test → /opt/hecras-wine/drive_c/projects/test

        Args:
            wine_path: Windows-style path
            wine_config: Optional WineConfig (auto-detected if None)

        Returns:
            Linux Path object
        """
        config = wine_config or RasProcess._get_wine_config()
        if config is None:
            raise RuntimeError("No Wine config available for path conversion")

        # Handle common Windows path formats
        wine_path = wine_path.replace("/", "\\")

        # Extract drive letter and path
        if len(wine_path) >= 2 and wine_path[1] == ":":
            drive = wine_path[0].lower()
            remainder = wine_path[2:].lstrip("\\").replace("\\", "/")
            return config.wine_prefix / f"drive_{drive}" / remainder
        else:
            # Relative path — return relative to drive_c
            remainder = wine_path.lstrip("\\.").replace("\\", "/")
            return config.wine_prefix / "drive_c" / remainder

    @staticmethod
    def _build_wine_command(
        exe_path: Union[str, Path],
        args: List[str],
        wine_config: WineConfig = None,
        working_dir: Path = None,
    ) -> Tuple[List[str], Dict[str, str], Optional[str]]:
        """
        Build a Wine-wrapped command line.

        Args:
            exe_path: Path to the .exe (Linux path or Wine path)
            args: Command arguments (should use Windows-style paths)
            wine_config: Optional WineConfig
            working_dir: Optional working directory (Linux path)

        Returns:
            Tuple of (cmd_list, env_dict, cwd) ready for subprocess.run()
        """
        config = wine_config or RasProcess._get_wine_config()
        if config is None:
            raise RuntimeError(
                "Wine not configured. Call configure_wine() or set WINEPREFIX."
            )

        # Convert exe path to Wine path if it's a Linux path
        exe_str = str(exe_path)
        if "/" in exe_str and "/drive_c/" in exe_str:
            exe_wine_path = RasProcess._linux_to_wine_path(exe_path)
        elif "\\" in exe_str or ":" in exe_str:
            exe_wine_path = exe_str  # Already a Windows path
        else:
            exe_wine_path = exe_str  # Bare filename, let Wine find it

        cmd = [
            RasProcess._resolve_wine_tool_executable("wine", config),
            exe_wine_path,
        ] + args

        env = RasProcess._build_wine_env(config)

        cwd = str(working_dir) if working_dir else None

        return cmd, env, cwd

    @staticmethod
    @log_call
    def check_wine_environment() -> Dict[str, Any]:
        """
        Verify the Wine environment is properly configured for RasProcess.

        Uses the configured ``wine_executable`` when one was provided via
        ``configure_wine()``.

        Returns a dict with status of each component:
        - wine_found: bool
        - wine_version: str or None
        - wine_prefix: str or None
        - dotnet48: bool (checks for .NET 4.8 marker files)
        - gdiplus: bool (checks for native gdiplus override)
        - rasprocess_found: bool
        - hdf5_found: bool

        Example:
            >>> status = RasProcess.check_wine_environment()
            >>> if all(status.values()):
            ...     print("Wine environment ready!")
            >>> else:
            ...     print("Missing:", [k for k,v in status.items() if not v])
        """
        result = {
            "wine_found": False,
            "wine_version": None,
            "wine_prefix": None,
            "prefix_exists": False,
            "dotnet48": False,
            "gdiplus": False,
            "corefonts": False,
            "rasprocess_found": False,
            "hdf5_found": False,
        }

        config = RasProcess._get_wine_config()
        wine_executable = RasProcess._resolve_wine_tool_executable(
            "wine",
            config,
        )

        # Check wine binary
        try:
            proc = subprocess.run(
                [wine_executable, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                env=RasProcess._build_wine_env(
                    config,
                    include_winedebug=False,
                ),
            )
            if proc.returncode == 0:
                result["wine_found"] = True
                result["wine_version"] = proc.stdout.strip()
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        # Check Wine prefix
        if config and config.wine_prefix:
            result["wine_prefix"] = str(config.wine_prefix)
            result["prefix_exists"] = config.wine_prefix.exists()

            drive_c = config.wine_prefix / "drive_c"
            if drive_c.exists():
                # Check .NET 4.8
                dotnet_markers = [
                    drive_c
                    / "windows"
                    / "Microsoft.NET"
                    / "Framework64"
                    / "v4.0.30319"
                    / "mscorlib.dll",
                    drive_c
                    / "windows"
                    / "Microsoft.NET"
                    / "Framework"
                    / "v4.0.30319"
                    / "mscorlib.dll",
                ]
                result["dotnet48"] = any(m.exists() for m in dotnet_markers)

                # Check gdiplus native override
                gdiplus_path = drive_c / "windows" / "system32" / "gdiplus.dll"
                result["gdiplus"] = gdiplus_path.exists()

                # Check fonts
                fonts_path = drive_c / "windows" / "Fonts" / "arial.ttf"
                result["corefonts"] = fonts_path.exists()

                # Check RasProcess.exe
                rasprocess = RasProcess.find_rasprocess()
                result["rasprocess_found"] = rasprocess is not None

                # Check HDF5 DLLs
                # Search in common locations
                for search_dir in [drive_c]:
                    for hdf5 in search_dir.rglob("hdf5.dll"):
                        result["hdf5_found"] = True
                        break
                    if result["hdf5_found"]:
                        break

        return result

    @staticmethod
    @log_call
    def setup_wine_environment(
        wine_prefix: Union[str, Path] = "/opt/hecras-wine",
        ras_version: str = "7.0",
    ) -> None:
        """
        Print setup instructions for the Wine environment.

        This does NOT automatically install — it prints the commands needed.
        Actual installation requires root/sudo and takes ~20 minutes.

        Args:
            wine_prefix: Target Wine prefix path
            ras_version: HEC-RAS version to configure for
        """
        instructions = f"""
=== Wine Environment Setup for RasProcess.exe ===

Prerequisites: Debian/Ubuntu Linux with sudo access.
Estimated time: ~20 minutes (mostly .NET 4.8 install).

Step 1: Install Wine and winetricks
    sudo dpkg --add-architecture i386
    sudo apt update
    sudo apt install -y wine wine64 wine32 winetricks cabextract

Step 2: Create Wine prefix with .NET 4.8
    export WINEPREFIX={wine_prefix}
    export WINEARCH=win64
    export DISPLAY=
    wineboot --init
    winetricks -q dotnet48     # ~15 min, installs .NET Framework 4.8
    winetricks -q gdiplus      # Native GDI+ (required for System.Drawing)
    winetricks -q corefonts    # Arial, Times New Roman, etc.

Step 3: Copy HEC-RAS DLLs from a Windows installation
    # From a Windows machine with HEC-RAS {ras_version} installed:
    # Copy the following from C:\\Program Files (x86)\\HEC\\HEC-RAS\\{ras_version}\\
    # to {wine_prefix}/drive_c/HEC-RAS/{ras_version}/

    Required files (from HEC-RAS install root):
        RasProcess.exe
        H5Assist.dll
        HDF.PInvoke.dll
        Geospatial.Core.dll
        Geospatial.GDALAssist.dll
        Geospatial.IO.dll
        Geospatial.Rendering.dll
        BitMiracle.LibTiff.NET.dll
        Hec.Dss.dll
        HecCs.dll
        MathNet.Numerics.dll
        (and all other DLLs in the root folder)

    Required files (from HEC-RAS x64/ subfolder):
        hdf5.dll
        hdf5_hl.dll
        hdf5_tools.dll
        libifcoremd.dll
        libiomp5md.dll
        libmmd.dll

    Required folder:
        GDAL/ (entire folder with bin64/ contents)

Step 4: Verify installation
    >>> from ras_commander import RasProcess
    >>> status = RasProcess.check_wine_environment()
    >>> print(status)

Step 5: Configure (optional — auto-detection usually works)
    >>> RasProcess.configure_wine(
    ...     wine_prefix="{wine_prefix}",
    ...     ras_install_dir="{wine_prefix}/drive_c/HEC-RAS/{ras_version}"
    ... )
"""
        print(instructions)
        logger.debug(
            "Wine setup instructions printed. Follow steps to configure environment."
        )

    # ------------------------------------------------------------------ #
    #  Original Methods (with Wine support integrated)
    # ------------------------------------------------------------------ #

    @staticmethod
    @log_call
    def find_rasprocess(ras_version: Optional[Union[str, Path]] = None) -> Optional[Path]:
        """
        Find RasProcess.exe beside an explicit executable or discovered runtime.

        On Windows, resolves the requested release before searching Program Files.
        On Linux, searches within the Wine prefix drive_c/ directory.

        Args:
            ras_version: Release (e.g., "7.0.2"), executable path, or install directory.
                        If None, searches all known paths.

        Returns:
            Path to RasProcess.exe if found, None otherwise.
            On Linux, returns the Linux filesystem path (under drive_c/).
        """
        if ras_version:
            requested = Path(ras_version)
            if requested.is_dir():
                candidate = requested / "RasProcess.exe"
                return candidate if candidate.is_file() else None
            if requested.is_file():
                candidate = requested.parent / "RasProcess.exe"
                return candidate if candidate.is_file() else None

        if IS_WINDOWS:
            if ras_version:
                from .RasPrj import get_ras_exe

                executable = get_ras_exe(ras_version)
                if executable != "Ras.exe":
                    candidate = Path(executable).parent / "RasProcess.exe"
                    # Never substitute another installation when discovery found
                    # the requested engine but its companion is missing.
                    return candidate if candidate.is_file() else None
            # Original Windows behavior
            if ras_version:
                paths = [
                    Path(
                        f"C:/Program Files (x86)/HEC/HEC-RAS/{ras_version}/RasProcess.exe"
                    ),
                    Path(f"C:/Program Files/HEC/HEC-RAS/{ras_version}/RasProcess.exe"),
                ]
            else:
                paths = [
                    Path(p) / "RasProcess.exe" for p in RasProcess.RAS_INSTALL_PATHS
                ]

            for path in paths:
                if path.exists():
                    logger.debug(f"Found RasProcess.exe at: {path}")
                    return path

        elif IS_LINUX:
            config = RasProcess._get_wine_config()
            if config is None:
                logger.warning("No Wine prefix found on Linux")
                return None

            drive_c = config.wine_prefix / "drive_c"

            # Check explicitly configured ras_install_dir first
            if config.ras_install_dir:
                exe = Path(config.ras_install_dir) / "RasProcess.exe"
                if exe.exists():
                    logger.debug(f"Found RasProcess.exe at configured path: {exe}")
                    return exe

            # Search common locations under drive_c
            search_dirs = []

            if ras_version:
                search_dirs.extend(
                    [
                        drive_c
                        / "Program Files (x86)"
                        / "HEC"
                        / "HEC-RAS"
                        / ras_version,
                        drive_c / "Program Files" / "HEC" / "HEC-RAS" / ras_version,
                        drive_c / "HEC-RAS" / ras_version,
                        drive_c / "HEC-RAS",
                    ]
                )
            else:
                # Search all known version paths
                for win_path in RasProcess.RAS_INSTALL_PATHS:
                    # Convert Windows path to Linux path under drive_c
                    relative = win_path.replace("C:\\", "").replace("\\", "/")
                    search_dirs.append(drive_c / relative)

                # Also search common custom locations
                search_dirs.extend(
                    [
                        drive_c / "HEC-RAS",
                        drive_c / "hecras",
                    ]
                )

            for search_dir in search_dirs:
                exe = search_dir / "RasProcess.exe"
                if exe.exists():
                    logger.debug(f"Found RasProcess.exe at: {exe}")
                    return exe

            # Last resort: recursive search under drive_c (slow but thorough)
            logger.debug("Searching drive_c recursively for RasProcess.exe...")
            for exe in drive_c.rglob("RasProcess.exe"):
                logger.debug(f"Found RasProcess.exe at: {exe}")
                return exe

        logger.warning("RasProcess.exe not found in standard installation paths")
        return None

    @staticmethod
    def _run_rasprocess(
        rasprocess_path: Path,
        args: List[str],
        timeout: Optional[int] = 600,
        working_dir: Path = None,
    ) -> subprocess.CompletedProcess:
        """
        Run RasProcess.exe, handling Wine wrapping on Linux automatically.

        Args:
            rasprocess_path: Path to RasProcess.exe (Linux or Windows path)
            args: Command-line arguments (use Windows-style paths on Linux)
            timeout: Timeout in seconds
            working_dir: Optional working directory

        Returns:
            subprocess.CompletedProcess
        """
        if IS_LINUX:
            wine_config = RasProcess._get_wine_config()
            if wine_config is None:
                raise RuntimeError(
                    "Wine not configured on Linux. "
                    "Call RasProcess.configure_wine() or set WINEPREFIX environment variable."
                )

            cmd, env, cwd = RasProcess._build_wine_command(
                rasprocess_path, args, wine_config, working_dir=working_dir
            )

            logger.debug(f"Wine command: {' '.join(cmd[:3])}...")
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
                env=env,
            )

            # Filter Wine debug noise from stderr
            if result.stderr:
                filtered_stderr = "\n".join(
                    line
                    for line in result.stderr.splitlines()
                    if not line.startswith(("0", "wine: ")) and "err:" not in line[:20]
                )
                result = subprocess.CompletedProcess(
                    result.args, result.returncode, result.stdout, filtered_stderr
                )

            return result

        else:
            # Windows: direct execution
            cmd = [str(rasprocess_path)] + args
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(working_dir) if working_dir else None,
            )

    @staticmethod
    def _geometry_hdf_state(path: Path) -> Optional[Tuple[int, int]]:
        """Return size and modification time for a geometry HDF."""
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _complete_geometry_flag(value: Any) -> bool:
        """Decode the scalar ``Complete Geometry`` attribute of ``/Geometry``.

        HEC-RAS stores this flag as a boolean or as ``True``/``False`` text.
        Any other value raises ``ValueError`` so completion validation fails
        instead of guessing.
        """
        raw = np.asarray(value)
        if raw.ndim != 0:
            raise ValueError("Complete Geometry attribute must be a scalar")
        item = raw.item()
        if isinstance(item, bytes):
            item = item.decode("ascii", errors="replace")
        if isinstance(item, str):
            item = item.strip().casefold()
        if isinstance(item, bool):
            return item
        if item in ("true", "1") or (isinstance(item, int) and item == 1):
            return True
        if item in ("false", "0") or (isinstance(item, int) and item == 0):
            return False
        raise ValueError(f"Unrecognized Complete Geometry attribute value: {item!r}")

    @staticmethod
    def _geometry_completion_semantics(geom_hdf_path: Path) -> Dict[str, Any]:
        """Inspect 1D completion layers and 2D property-table readiness.

        When ``/Geometry`` carries a ``Complete Geometry`` attribute, a false
        value fails validation even if the 1D and 2D products exist. When the
        attribute is absent, the product checks alone decide success.
        """
        evidence: Dict[str, Any] = {
            "readable": False,
            "has_1d_geometry": False,
            "has_2d_geometry": False,
            "edge_lines_written": False,
            "interpolation_surface_written": False,
            "two_d_flow_areas": {},
            "complete_geometry": None,
            "success": False,
            "error": None,
        }
        try:
            import h5py

            with h5py.File(geom_hdf_path, "r") as hdf:
                evidence["readable"] = True
                geometry = hdf.get("Geometry")
                if isinstance(geometry, h5py.Group) and (
                    "Complete Geometry" in geometry.attrs
                ):
                    evidence["complete_geometry"] = (
                        RasProcess._complete_geometry_flag(
                            geometry.attrs["Complete Geometry"]
                        )
                    )
                evidence["edge_lines_written"] = (
                    "Geometry/River Edge Lines" in hdf
                )
                evidence["interpolation_surface_written"] = (
                    "Geometry/Cross Section Interpolation Surfaces" in hdf
                )
                cross_sections = hdf.get("Geometry/Cross Sections/Attributes")
                evidence["has_1d_geometry"] = bool(
                    cross_sections is not None and cross_sections.shape[0] > 0
                )

                collection = hdf.get("Geometry/2D Flow Areas")
                attributes = (
                    collection.get("Attributes") if collection is not None else None
                )
                evidence["has_2d_geometry"] = bool(
                    attributes is not None and attributes.shape[0] > 0
                )
                if collection is not None:
                    for name, area in collection.items():
                        if name == "Attributes" or not isinstance(area, h5py.Group):
                            continue
                        cells = area.get("Cells Center Coordinate")
                        faces = area.get("Faces FacePoint Indexes")
                        cell_info = area.get("Cells Volume Elevation Info")
                        cell_values = area.get("Cells Volume Elevation Values")
                        face_info = area.get("Faces Area Elevation Info")
                        face_values = area.get("Faces Area Elevation Values")
                        cell_rows = int(cells.shape[0]) if cells is not None else 0
                        face_rows = int(faces.shape[0]) if faces is not None else 0
                        area_ready = bool(
                            cell_rows > 0
                            and face_rows > 0
                            and cell_info is not None
                            and cell_info.shape[0] == cell_rows
                            and cell_values is not None
                            and cell_values.shape[0] > 0
                            and face_info is not None
                            and face_info.shape[0] == face_rows
                            and face_values is not None
                            and face_values.shape[0] > 0
                        )
                        evidence["two_d_flow_areas"][name] = {
                            "cell_rows": cell_rows,
                            "face_rows": face_rows,
                            "cell_property_info_rows": (
                                int(cell_info.shape[0])
                                if cell_info is not None
                                else 0
                            ),
                            "cell_property_value_rows": (
                                int(cell_values.shape[0])
                                if cell_values is not None
                                else 0
                            ),
                            "face_property_info_rows": (
                                int(face_info.shape[0])
                                if face_info is not None
                                else 0
                            ),
                            "face_property_value_rows": (
                                int(face_values.shape[0])
                                if face_values is not None
                                else 0
                            ),
                            "ready": area_ready,
                        }

                one_d_ready = (
                    not evidence["has_1d_geometry"]
                    or evidence["edge_lines_written"]
                )
                two_d_ready = (
                    not evidence["has_2d_geometry"]
                    or (
                        bool(evidence["two_d_flow_areas"])
                        and all(
                            item["ready"]
                            for item in evidence["two_d_flow_areas"].values()
                        )
                    )
                )
                evidence["success"] = bool(
                    (evidence["has_1d_geometry"] or evidence["has_2d_geometry"])
                    and one_d_ready
                    and two_d_ready
                    and evidence["complete_geometry"] is not False
                )
                if evidence["complete_geometry"] is False:
                    evidence["error"] = (
                        "Geometry HDF reports Complete Geometry=False after "
                        "geometry preprocessing"
                    )
        except Exception as exc:
            evidence["error"] = f"{type(exc).__name__}: {exc}"
        return evidence

    @staticmethod
    def _terminate_owned_process_tree(process: subprocess.Popen) -> Dict[str, Any]:
        """Terminate only the process tree rooted at *process*."""
        evidence = {
            "root_pid": int(process.pid),
            "observed_pids": [],
            "terminated_pids": [],
            "killed_pids": [],
            "survivor_pids": [],
        }
        try:
            import psutil

            try:
                root = psutil.Process(int(process.pid))
                owned = [root, *root.children(recursive=True)]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                owned = []
            evidence["observed_pids"] = sorted(int(item.pid) for item in owned)
            alive = []
            for item in reversed(owned):
                try:
                    if item.is_running() and item.status() != psutil.STATUS_ZOMBIE:
                        evidence["terminated_pids"].append(int(item.pid))
                        item.terminate()
                        alive.append(item)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            _gone, alive = psutil.wait_procs(alive, timeout=3)
            for item in alive:
                try:
                    evidence["killed_pids"].append(int(item.pid))
                    item.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            _gone, survivors = psutil.wait_procs(alive, timeout=3)
            evidence["survivor_pids"] = sorted(
                int(item.pid) for item in survivors
            )
        except Exception:
            if process.poll() is None:
                process.kill()
        try:
            process.wait(timeout=10)
        except Exception:
            pass
        return evidence

    @staticmethod
    def _run_complete_geometry_supervised(
        rasprocess_path: Path,
        args: List[str],
        geom_hdf_path: Path,
        timeout: Optional[int],
        working_dir: Path,
        semantic_stable_seconds: float,
    ) -> Tuple[subprocess.CompletedProcess, str, Dict[str, Any]]:
        """Wait for exit, or witnessed completion plus fresh stable geometry.

        Existing tables and a pause between processing stages cannot establish
        completion. The Wine fallback also requires this invocation's terminal
        geometry message and a changed file signature.
        """
        if IS_LINUX:
            wine_config = RasProcess._get_wine_config()
            if wine_config is None:
                raise RuntimeError(
                    "Wine not configured on Linux. Call RasProcess.configure_wine() "
                    "or set WINEPREFIX."
                )
            command, env, cwd = RasProcess._build_wine_command(
                rasprocess_path,
                args,
                wine_config,
                working_dir=working_dir,
            )
        else:
            command = [str(rasprocess_path), *args]
            env = None
            cwd = str(working_dir) if working_dir else None

        if semantic_stable_seconds < 0:
            raise ValueError("semantic_stable_seconds must be non-negative")

        initial_signature = RasProcess._geometry_hdf_state(geom_hdf_path)

        with tempfile.TemporaryDirectory(prefix="ras-geometry-") as log_directory, open(
            Path(log_directory) / "stdout.log", "w+", encoding="utf-8", errors="replace"
        ) as stdout_file, open(
            Path(log_directory) / "stderr.log", "w+", encoding="utf-8", errors="replace"
        ) as stderr_file:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdout=stdout_file,
                stderr=stderr_file,
                text=True,
            )
            deadline = (
                float("inf") if timeout is None else time.monotonic() + timeout
            )
            ready_since = None
            ready_signature = None
            completion_mode = "process_exit"
            cleanup = {
                "root_pid": int(process.pid),
                "observed_pids": [int(process.pid)],
                "terminated_pids": [],
                "killed_pids": [],
                "survivor_pids": [],
            }
            while process.poll() is None:
                semantics = RasProcess._geometry_completion_semantics(
                    geom_hdf_path
                )
                # Reopen independently: seeking the handle shared with the
                # writer would change its output offset and corrupt its log.
                with (Path(log_directory) / "stdout.log").open("rb") as reader:
                    reader.seek(0, os.SEEK_END)
                    reader.seek(max(0, reader.tell() - 65536))
                    tail = reader.read().decode("utf-8", errors="replace")
                terminal_message = tail.rstrip().endswith("Completed Writing Geometry")
                signature = RasProcess._geometry_hdf_state(geom_hdf_path)
                # An unknown starting state is not evidence of an update: the
                # stable fallback requires a known, changed signature.
                fresh_geometry = (
                    initial_signature is not None
                    and signature is not None
                    and signature != initial_signature
                )
                if semantics["success"] and terminal_message and fresh_geometry:
                    if signature == ready_signature:
                        ready_since = ready_since or time.monotonic()
                    else:
                        ready_signature = signature
                        ready_since = time.monotonic()
                    if (
                        ready_since is not None
                        and time.monotonic() - ready_since
                        >= semantic_stable_seconds
                    ):
                        completion_mode = "semantic_hdf_stable"
                        cleanup = RasProcess._terminate_owned_process_tree(process)
                        break
                else:
                    ready_since = None
                    ready_signature = None

                if time.monotonic() >= deadline:
                    cleanup = RasProcess._terminate_owned_process_tree(process)
                    raise subprocess.TimeoutExpired(command, timeout)
                time.sleep(1)

            if process.poll() is None:
                process.wait(timeout=10)
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout = stdout_file.read()
            stderr = stderr_file.read()
            if IS_LINUX and stderr:
                stderr = "\n".join(
                    line
                    for line in stderr.splitlines()
                    if not line.startswith(("0", "wine: "))
                    and "err:" not in line[:20]
                )
            completed = subprocess.CompletedProcess(
                command,
                process.returncode,
                stdout,
                stderr,
            )
            return completed, completion_mode, cleanup

    @staticmethod
    def _resolve_path_for_rasprocess(path: Path) -> str:
        """
        Convert a path to the format RasProcess.exe expects.

        On Windows: returns the path as-is (string).
        On Linux: converts Linux path to Wine/Windows path.

        Args:
            path: Path object (native OS path)

        Returns:
            String path suitable for RasProcess.exe command arguments
        """
        if IS_LINUX:
            return RasProcess._linux_to_wine_path(path)
        else:
            return str(path)

    @staticmethod
    @log_call
    def validate_geometry_association_cli(
        hdf_path: Union[str, Path],
        terrain_hdf_path: Optional[Union[str, Path]] = None,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        infiltration_hdf_path: Optional[Union[str, Path]] = None,
        sediment_soils_hdf_path: Optional[Union[str, Path]] = None,
        ras_version: str = None,
        timeout: int = 600,
        ras_object=None,
    ) -> Dict[str, Any]:
        """
        Validate geometry association behavior against RasProcess.exe.

        Warning:
            This method runs RasProcess.exe ``SetGeometryAssociation`` in-place
            and mutates the supplied geometry HDF. It is a reference/validation
            path only. Normal workflows should call
            ``RasMap.associate_geometry_layers(...)``, which delegates to the
            selected HEC-RAS generation's native geometry-association API and
            validates its readback.

        Args:
            hdf_path: Existing geometry HDF to mutate and validate.
            terrain_hdf_path: Optional terrain HDF to associate.
            landcover_hdf_path: Optional land-cover/Manning's n HDF.
            infiltration_hdf_path: Optional infiltration HDF.
            sediment_soils_hdf_path: Optional sediment bed-material soils HDF.
            ras_version: Optional HEC-RAS version for RasProcess.exe lookup.
            timeout: Command timeout in seconds.
            ras_object (RasPrj, optional): Optional RasPrj object. Present for API consistency.

        Returns:
            Dict containing command args, return code, stdout/stderr,
            before/after association attrs, expected attrs, mismatches, and
            ``passed``.
        """
        from ._geometry_association import (
            build_expected_geometry_association_attrs,
            build_set_geometry_association_args,
            compare_expected_geometry_association_attrs,
            read_geometry_association,
            safe_resolve_path,
        )

        hdf_path = safe_resolve_path(hdf_path)
        if not hdf_path.exists():
            raise FileNotFoundError(f"Geometry HDF not found: {hdf_path}")

        supplied = {
            "terrain_hdf_path": terrain_hdf_path,
            "landcover_hdf_path": landcover_hdf_path,
            "infiltration_hdf_path": infiltration_hdf_path,
            "sediment_soils_hdf_path": sediment_soils_hdf_path,
        }
        if all(path is None for path in supplied.values()):
            raise ValueError("Provide at least one geometry association path.")

        resolved_paths: Dict[str, Path] = {}
        for key, path_value in supplied.items():
            if path_value is None:
                continue
            resolved_path = safe_resolve_path(path_value)
            if not resolved_path.exists():
                raise FileNotFoundError(
                    f"Association artifact not found for {key}: {resolved_path}"
                )
            resolved_paths[key] = resolved_path

        before = read_geometry_association(hdf_path, resolve_paths=True)
        expected_attrs = build_expected_geometry_association_attrs(
            hdf_path,
            resolved_paths,
            project_folder=hdf_path.parent,
        )

        rasprocess = RasProcess.find_rasprocess(ras_version)
        if rasprocess is None:
            raise FileNotFoundError("RasProcess.exe not found")

        command_args = build_set_geometry_association_args(
            hdf_path,
            resolved_paths,
            path_formatter=RasProcess._resolve_path_for_rasprocess,
        )
        result = RasProcess._run_rasprocess(
            rasprocess,
            command_args,
            timeout=timeout,
            working_dir=hdf_path.parent,
        )

        after = read_geometry_association(hdf_path, resolve_paths=True)
        mismatches = compare_expected_geometry_association_attrs(
            hdf_path,
            after,
            expected_attrs,
        )
        passed = (
            result.returncode == 0
            and native_failure_message(result.stdout or "", result.stderr or "") is None
            and not mismatches
        )

        return {
            "rasprocess_path": str(rasprocess),
            "command_args": command_args,
            "return_code": result.returncode,
            "stdout": result.stdout or "",
            "stderr": result.stderr or "",
            "before": before,
            "after": after,
            "expected_attrs": expected_attrs,
            "mismatches": mismatches,
            "passed": passed,
        }

    @staticmethod
    @log_call
    def compute_geometry(
        geom_hdf_path: Union[str, Path],
        rasmap_path: Optional[Union[str, Path]] = None,
        ras_object=None,
        ras_version: str = None,
        timeout: Optional[int] = None,
        semantic_stable_seconds: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Run HEC-RAS's headless geometry completion (RasProcess.exe CompleteGeometry).

        This is the GUI-free equivalent of RASMapper's *Compute Geometry* action.
        It wraps ``RASGeometry.CompleteForComputations()``, the same pipeline the
        RASMapper GUI runs, so it authors HEC-RAS's own **River Edge Lines**
        ("Create Edge Lines at XS Limits") and **XS Interpolation Surface**, plus
        bank lines, ineffective areas, blocked obstructions, storage-area and
        structure connectivity, and 2D property tables. The edge lines it produces
        use HEC-RAS's bank-line-anchored offset-curve algorithm and carry the
        group-level ``Source Data Hash``, so HEC-RAS treats them as authoritative
        and will not silently recompute them. (Flow paths are not part of this
        pipeline.)

        Platform guidance
        -----------------
        This runs ``RasProcess.exe`` as a subprocess and works on both Windows
        (native) and Linux (via Wine, auto-detected). **On Windows, prefer
        ``RasGeometryCompute.compute_geometry()``** — it runs the same pipeline
        in-process via pythonnet (no subprocess), exposes each layer separately
        (edge lines / interpolation surface / flow paths), and returns structured
        ``ValidateGeometry`` diagnostics. This subprocess method remains the only
        supported geometry-completion path for **Linux/Wine** execution.

        Warning
        -------
        This runs the **entire** geometry-completion pipeline (there is no
        narrower "just edge lines" RasProcess subcommand) and **mutates the
        geometry HDF in place**. Point it at a disposable copy unless you intend
        to complete the original geometry. On models with large 2D flow areas the
        pipeline also (re)builds 2D property tables and can take minutes.

        Notes
        -----
        HEC-RAS 7.0 exposes a ``ComputePropertyTables`` command, but its
        ``ExecuteWith`` implementation raises ``NotImplementedException``.
        ``CompleteGeometry`` is the working command. Its CLI key is
        ``GeomFilename`` (not the .NET property name ``GeometryFilename``).
        RasProcess.exe can report a native failure on either output stream
        while returning exit code zero.

        Parameters
        ----------
        geom_hdf_path : str or Path
            Geometry HDF (``.g##.hdf``) to complete, mutated in place.
        rasmap_path : str or Path, optional
            ``.rasmap`` used to resolve the spatial reference. When None and a
            ``ras_object`` is available, it is discovered via
            ``RasMap.get_rasmap_path``.
        ras_object : RasPrj, optional
            RAS project object used to locate the ``.rasmap`` and version-matched
            RasProcess.exe when not supplied.
        ras_version : str, optional
            HEC-RAS release, executable path, or installation directory for the
            RasProcess.exe lookup. An explicit path keeps completion on that runtime.
        timeout : int, optional
            Optional command timeout in seconds. ``None`` (default) sets no
            time limit: the call waits for RasProcess to exit (or, under Wine,
            for witnessed semantic completion). A positive value bounds it.
        semantic_stable_seconds : float, optional
            Under Wine, terminate only the owned ``RasProcess.exe`` tree after
            this invocation reports ``Completed Writing Geometry``, changes the
            geometry file, and leaves valid HDF semantics and size/mtime stable
            for this many seconds (default 10). Preexisting tables cannot trigger
            this fallback. Native Windows waits for normal process exit.

        Returns
        -------
        dict
            ``rasprocess_path``, ``command_args``, ``return_code``, ``stdout``,
            ``stderr``, ``edge_lines_written``, ``interpolation_surface_written``,
            ``completion_mode``, ``semantic_validation``, ``owned_process_cleanup``,
            ``success``, ``error`` (``None`` on success), and ``warnings``.
            Success requires a completed command, no native failure diagnostics,
            and valid geometry completion artifacts in an updated HDF. A
            ``Complete Geometry`` attribute that reads false, or that cannot be
            decoded, fails the call. ``PROGRESS=-100`` is a native failure.
            ``warnings`` lists each record HEC-RAS labels ``WARNING:``, with its
            detail lines joined by `` | ``; warnings do not fail the call.

        Raises
        ------
        FileNotFoundError
            If the geometry HDF or RasProcess.exe cannot be found.
        """
        geom_hdf_path = Path(geom_hdf_path)
        if not geom_hdf_path.exists():
            raise FileNotFoundError(f"Geometry HDF not found: {geom_hdf_path}")

        # Resolve the .rasmap for the spatial reference when not supplied.
        if rasmap_path is None:
            ras_obj = ras_object or ras
            try:
                if getattr(ras_obj, "initialized", False) or getattr(
                    ras_obj, "project_folder", None
                ):
                    rasmap_path = RasMap.get_rasmap_path(ras_obj)
            except Exception as e:
                logger.debug(f"Could not auto-resolve .rasmap: {e}")
        rasmap_path = Path(rasmap_path) if rasmap_path else None

        # Prefer the RasProcess.exe shipped beside the project's own Ras.exe.
        # This keeps preprocessing aligned with the HEC-RAS version that will
        # compute the plan; fall back to normal version discovery otherwise.
        ras_obj = ras_object or ras
        rasprocess = None
        if ras_version is None:
            ras_exe_path = getattr(ras_obj, "ras_exe_path", None)
            if ras_exe_path:
                candidate = Path(ras_exe_path).parent / "RasProcess.exe"
                if candidate.exists():
                    rasprocess = candidate

        if rasprocess is None:
            rasprocess = RasProcess.find_rasprocess(ras_version)
        if rasprocess is None:
            raise FileNotFoundError("RasProcess.exe not found")

        args = [
            "CompleteGeometry",
            f"GeomFilename={RasProcess._resolve_path_for_rasprocess(geom_hdf_path)}",
        ]
        if rasmap_path is not None and rasmap_path.exists():
            args.append(
                f"RasMapFilename={RasProcess._resolve_path_for_rasprocess(rasmap_path)}"
            )

        logger.info(f"Running RasProcess.exe CompleteGeometry on {geom_hdf_path.name}")
        initial_hdf_state = RasProcess._geometry_hdf_state(geom_hdf_path)
        completion_mode = "process_exit"
        owned_process_cleanup = None
        if _is_wine_helper_runtime():
            result, completion_mode, owned_process_cleanup = (
                RasProcess._run_complete_geometry_supervised(
                    rasprocess,
                    args,
                    geom_hdf_path,
                    timeout=timeout,
                    working_dir=geom_hdf_path.parent,
                    semantic_stable_seconds=semantic_stable_seconds,
                )
            )
        else:
            result = RasProcess._run_rasprocess(
                rasprocess,
                args,
                timeout=timeout,
                working_dir=geom_hdf_path.parent,
            )
        stdout = result.stdout or ""
        stderr = result.stderr or ""

        semantic_validation = RasProcess._geometry_completion_semantics(
            geom_hdf_path
        )
        edge_lines_written = semantic_validation["edge_lines_written"]
        interp_surface_written = semantic_validation[
            "interpolation_surface_written"
        ]

        error = native_failure_message(stdout, stderr)
        if error is None:
            final_hdf_state = RasProcess._geometry_hdf_state(geom_hdf_path)
            if result.returncode != 0 and completion_mode != "semantic_hdf_stable":
                detail = (stderr.strip() or stdout.strip()).splitlines()
                error = f"RasProcess exited with code {result.returncode}"
                if detail:
                    error += f". {detail[-1]}"
            elif not semantic_validation["success"]:
                error = (
                    semantic_validation["error"]
                    or "Geometry HDF lacks required completion artifacts"
                )
            elif completion_mode != "semantic_hdf_stable" and (
                initial_hdf_state is None
                or final_hdf_state is None
                or final_hdf_state == initial_hdf_state
            ):
                error = "Geometry HDF was not updated"
        if error is not None:
            logger.warning("CompleteGeometry failed. %s", error)
        native_warnings = native_warning_messages(stderr, stdout)
        if native_warnings:
            logger.warning(
                "CompleteGeometry reported %d HEC-RAS warning(s): %s",
                len(native_warnings),
                "; ".join(native_warnings),
            )

        return {
            "rasprocess_path": str(rasprocess),
            "command_args": args,
            "return_code": result.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "edge_lines_written": edge_lines_written,
            "interpolation_surface_written": interp_surface_written,
            "completion_mode": completion_mode,
            "semantic_validation": semantic_validation,
            "owned_process_cleanup": owned_process_cleanup,
            "success": error is None,
            "error": error,
            "warnings": native_warnings,
        }

    @staticmethod
    @log_call
    def complete_geometry(
        geom_hdf_path: Union[str, Path],
        rasmap_path: Optional[Union[str, Path]] = None,
        ras_object=None,
        ras_version: str = None,
        timeout: Optional[int] = None,
        semantic_stable_seconds: float = 10.0,
    ) -> Dict[str, Any]:
        """Deprecated alias for :meth:`compute_geometry`. Use ``compute_geometry``."""
        warnings.warn(
            "RasProcess.complete_geometry() is renamed to compute_geometry(); "
            "the old name will be removed in a future release.",
            DeprecationWarning,
            stacklevel=2,
        )
        return RasProcess.compute_geometry(
            geom_hdf_path,
            rasmap_path=rasmap_path,
            ras_object=ras_object,
            ras_version=ras_version,
            timeout=timeout,
            semantic_stable_seconds=semantic_stable_seconds,
        )

    @staticmethod
    @log_call
    def get_plan_timestamps(plan_number: str, ras_object=None) -> List[str]:
        """
        Get available output timestamps for a plan in RASMapper format.

        Args:
            plan_number: Plan number (e.g., "01", "06")
            ras_object (RasPrj, optional): Optional RAS object instance

        Returns:
            List of timestamp strings in format "DDMMMYYYY HH:MM:SS" (e.g., "10SEP2018 02:30:00")
        """
        from .hdf.HdfPlan import HdfPlan

        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Get HDF path for plan
        plan_num = RasUtils.normalize_ras_number(plan_number)
        hdf_path = ras_obj.project_folder / f"{ras_obj.project_name}.p{plan_num}.hdf"

        if not hdf_path.exists():
            logger.error(f"Plan HDF not found: {hdf_path}")
            return []

        try:
            timestamps = HdfPlan.get_plan_timestamps_list(hdf_path)
            # Convert to RASMapper format: "DDMMMYYYY HH:MM:SS"
            rasmap_timestamps = []
            for ts in timestamps:
                # Format: 10SEP2018 02:30:00
                formatted = ts.strftime("%d%b%Y %H:%M:%S").upper()
                rasmap_timestamps.append(formatted)
            return rasmap_timestamps
        except Exception as e:
            reraise_required(e)
            logger.error(f"Failed to get timestamps from {hdf_path}: {e}")
            return []

    @staticmethod
    @log_call
    def estimate_store_map_resources(
        plan_number: str,
        map_types: Sequence[str] = ("wse", "depth", "velocity"),
        *,
        terrain_name: Optional[str] = None,
        performance: Optional[StoreMapPerformanceOptions] = None,
        ras_object=None,
    ) -> StoreMapResourceEstimate:
        """Estimate StoreMap worker limits without modifying the project.

        The estimate is deliberately conservative and reports its formula and
        limiters. It does not edit the `.rasmap`, create output directories, or
        launch HEC-RAS helpers. An explicit native job cap plans combined
        private commit plus the OS reserve and verifies the pinned runtime
        identity; the actual helper cap is probed only by ``store_maps``.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        options = performance or StoreMapPerformanceOptions()
        if not isinstance(options, StoreMapPerformanceOptions):
            raise TypeError("performance must be a StoreMapPerformanceOptions")

        normalized_plan = RasUtils.normalize_ras_number(plan_number)
        plan_hdf = (
            ras_obj.project_folder / f"{ras_obj.project_name}.p{normalized_plan}.hdf"
        )
        if not plan_hdf.exists():
            raise FileNotFoundError(f"Plan HDF not found: {plan_hdf}")
        rasmap_path = RasMap.get_rasmap_path(ras_obj)
        if rasmap_path is None:
            raise FileNotFoundError("No .rasmap file found in project folder")

        normalized_maps = tuple(
            dict.fromkeys(str(item).strip().casefold() for item in map_types)
        )
        if not normalized_maps or any(not item for item in normalized_maps):
            raise ValueError("map_types must contain at least one non-empty value")
        _validate_native_job_cap_route(options, normalized_maps)
        cap_terrain = None
        cap_runtime = None
        if options.native_job_memory_limit_mb is not None:
            from ._native_helper import validate_native_job_memory_runtime
            cap_runtime = validate_native_job_memory_runtime(Path(str(ras_obj.ras_exe_path)).parent)
            layers = RasMap.list_terrain_layers(ras_obj.project_folder, ras_object=ras_obj)
            selected = layers if terrain_name is None else layers.loc[layers["name"] == terrain_name]
            if len(selected) != 1:
                raise ValueError("native job cap requires exactly one selected registered terrain")
            cap_terrain = {"name": str(selected.iloc[0]["name"]),
                           "terrain_hdf": str(Path(selected.iloc[0]["resolved_path"]).resolve(strict=True))}
        supported_maps = {"wse", "depth", "velocity"}
        fallback_reasons = []
        unsupported = sorted(set(normalized_maps) - supported_maps)
        if unsupported:
            fallback_reasons.append(
                "parallel helper is unavailable for map types " + ", ".join(unsupported)
            )
        if terrain_name is not None:
            fallback_reasons.append(
                "parallel helper is unavailable with explicit terrain selection"
            )
        if len(normalized_maps) < 2:
            fallback_reasons.append("fewer than two independent map jobs")

        projection = RasProcess._get_projection_info(Path(rasmap_path))
        terrain_paths = projection.terrain_paths
        if not terrain_paths and projection.terrain_path is not None:
            terrain_paths = (projection.terrain_path,)
        terrain_estimates, estimate_warnings = _terrain_resource_estimates(
            terrain_paths
        )
        if (not terrain_estimates and options.worker_memory_override_mb is None
                and options.native_job_memory_limit_mb is None):
            fallback_reasons.append(
                "active terrain dimensions are unavailable for memory estimation"
            )

        raw_surface_mb = sum(item.float32_surface_mb for item in terrain_estimates)
        if options.native_job_memory_limit_mb is not None:
            base_worker_mb = options.native_job_memory_limit_mb
            estimate_source = "native_job_cap"
        elif options.worker_memory_override_mb is not None:
            base_worker_mb = options.worker_memory_override_mb
            estimate_source = "override"
        elif terrain_estimates:
            base_worker_mb = max(
                options.minimum_worker_memory_mb,
                int(raw_surface_mb * 4 + 512 + 0.999),
            )
            estimate_source = "heuristic"
        else:
            base_worker_mb = options.minimum_worker_memory_mb
            estimate_source = "floor"
        # GDAL_CACHEMAX is a per-helper cap. Conservatively include an explicit
        # cap in admission so large per-process caches cannot oversubscribe RAM.
        estimated_gdal_cache_mb = options.gdal_cachemax_mb or 0
        estimated_worker_mb = (base_worker_mb if options.native_job_memory_limit_mb is not None
                               else base_worker_mb + estimated_gdal_cache_mb)
        if options.native_job_memory_limit_mb is not None:
            warnings_list_cap = ("Windows job cap reserves combined helper/merge private commit; "
                                 "GDAL is included, and this is not an RSS or output-size estimate")

        memory = get_system_memory_snapshot()
        effective_reserve_mb = max(
            options.reserve_memory_mb,
            int(memory.total_physical_mb * options.reserve_memory_fraction),
        )
        physical_budget_mb = max(
            0,
            memory.available_physical_mb - effective_reserve_mb,
        )
        usable_budget_mb = physical_budget_mb
        if memory.commit_headroom_mb is not None:
            usable_budget_mb = min(
                usable_budget_mb,
                max(0, memory.commit_headroom_mb - effective_reserve_mb),
            )
        raw_memory_limit = usable_budget_mb // estimated_worker_mb
        memory_limit = max(1, int(raw_memory_limit))
        cpu_limit = max(1, os.cpu_count() or 1)
        request_limit = (
            cpu_limit if options.max_workers is None else options.max_workers
        )
        job_limit = len(normalized_maps)
        parallel_eligible = not fallback_reasons
        warnings_list = list(estimate_warnings)
        if options.native_job_memory_limit_mb is not None:
            warnings_list.append(warnings_list_cap)
        if raw_memory_limit < 1:
            warnings_list.append(
                "current memory headroom is below one estimated worker plus reserve"
            )

        selection_limits = [job_limit, cpu_limit, request_limit]
        if options.memory_policy == "enforce":
            selection_limits.append(memory_limit)
        selected_workers = max(1, min(selection_limits))
        if not parallel_eligible:
            selected_workers = 1
        if options.memory_policy == "warn" and selected_workers > memory_limit:
            warnings_list.append(
                f"requested selection {selected_workers} exceeds memory limit "
                f"{memory_limit}; memory_policy='warn' permits launch"
            )
        if options.memory_policy == "ignore":
            warnings_list.append("memory limit ignored by explicit policy")

        estimate = StoreMapResourceEstimate(
            plan_number=normalized_plan,
            hecras_version=(
                getattr(ras_obj, "ras_version", None)
                or getattr(ras_obj, "ras_version_detected", None)
            ),
            map_types=normalized_maps,
            job_count=job_limit,
            terrain=terrain_estimates,
            formula_version=("native-job-private-commit-v1" if options.native_job_memory_limit_mb is not None
                             else "float32-surface-v1"),
            estimate_source=estimate_source,
            surface_multiplier=0.0 if options.native_job_memory_limit_mb is not None else 4.0,
            fixed_overhead_mb=0 if options.native_job_memory_limit_mb is not None else 512,
            estimated_gdal_cache_mb=estimated_gdal_cache_mb,
            estimated_worker_private_mb=int(estimated_worker_mb),
            total_physical_mb=memory.total_physical_mb,
            available_physical_mb=memory.available_physical_mb,
            commit_total_mb=memory.commit_total_mb,
            commit_limit_mb=memory.commit_limit_mb,
            commit_headroom_mb=memory.commit_headroom_mb,
            effective_reserve_mb=effective_reserve_mb,
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            request_limit=request_limit,
            job_limit=job_limit,
            selected_workers=selected_workers,
            parallel_eligible=parallel_eligible,
            fallback_reasons=tuple(fallback_reasons),
            warnings=tuple(warnings_list),
        )
        if options.native_job_memory_limit_mb is not None:
            estimate = replace(estimate,
                estimate_method="windows-job-private-commit-cap/1",
                native_job_memory_limit_mb=options.native_job_memory_limit_mb,
                native_job_memory_limit_bytes=options.native_job_memory_limit_mb * 1024**2,
                memory_measure="combined helper and merge-descendant private committed bytes; not RSS",
                source_scope={"plan_hdf": str(plan_hdf.resolve()),
                    "selected_terrain": cap_terrain,
                    "native_runtime": cap_runtime,
                    "geometry": "complete native model geometry; no AOI or hydraulic subsetting",
                    "raster_header_inventory": [str(item.path) for item in terrain_estimates],
                    "source_order": "original registered terrain HDF order; no planner reordering"})
        return estimate

    @staticmethod
    @log_call
    def profile_store_maps(
        plan_number: str,
        output_path: Union[str, Path],
        report_path: Optional[Union[str, Path]] = None,
        *,
        map_types: Sequence[str] = ("wse", "depth", "velocity"),
        performance: Optional[StoreMapPerformanceOptions] = None,
        profile: str = "Max",
        render_mode: Optional[str] = None,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: Optional[str] = None,
        timeout: int = 7200,
        sample_interval_seconds: float = 0.2,
        include_output_signatures: bool = True,
    ) -> StoreMapProfileResult:
        """Profile one stored-map configuration and write a JSON report.

        The process-tree sampler records CPU, physical/private memory, Windows
        commit headroom, I/O bytes and I/O operation counts by executable. The
        report also captures the pre-run resource estimate and blockwise raster
        signatures so configurations can be compared for output equivalence.
        """
        options = performance or StoreMapPerformanceOptions()
        if not isinstance(options, StoreMapPerformanceOptions):
            raise TypeError("performance must be a StoreMapPerformanceOptions")

        normalized_maps = tuple(
            dict.fromkeys(str(item).strip().casefold() for item in map_types)
        )
        supported = {"wse", "depth", "velocity"}
        unsupported = sorted(set(normalized_maps) - supported)
        if not normalized_maps or unsupported:
            detail = f": {', '.join(unsupported)}" if unsupported else ""
            raise ValueError(
                "profile_store_maps supports wse, depth, and velocity" + detail
            )

        output_directory = Path(os.path.abspath(output_path))
        output_directory.mkdir(parents=True, exist_ok=True)
        resolved_report = (
            Path(os.path.abspath(report_path))
            if report_path is not None
            else output_directory / "store_map_profile.json"
        )
        estimate = RasProcess.estimate_store_map_resources(
            plan_number,
            map_types=normalized_maps,
            performance=options,
            ras_object=ras_object,
        )
        ras_obj = ras_object or ras
        profile_settings = {
            "project_folder": str(RasUtils.safe_resolve(Path(ras_obj.project_folder))),
            "output_path": str(output_directory),
            "plan_number": RasUtils.normalize_ras_number(plan_number),
            "map_types": list(normalized_maps),
            "performance": options.to_dict(),
            "profile": profile,
            "render_mode": render_mode,
            "fix_georef": fix_georef,
            "ras_version": ras_version,
            "timeout": timeout,
            "sample_interval_seconds": sample_interval_seconds,
            "include_output_signatures": include_output_signatures,
        }

        profiler = ProcessTreeProfiler(
            sample_interval_seconds,
            watch_paths=(output_directory,),
        )
        profiler.start()
        started = time.perf_counter()
        try:
            generated = RasProcess.store_maps(
                plan_number=plan_number,
                output_path=output_directory,
                profile=profile,
                render_mode=render_mode,
                wse="wse" in normalized_maps,
                depth="depth" in normalized_maps,
                velocity="velocity" in normalized_maps,
                clear_existing=True,
                fix_georef=fix_georef,
                ras_object=ras_object,
                ras_version=ras_version,
                timeout=timeout,
                performance=options,
            )
        except Exception as exc:
            elapsed = time.perf_counter() - started
            profiler.stop()
            resolved_report.parent.mkdir(parents=True, exist_ok=True)
            failure_report = {
                "schema": "ras-commander.store-map-profile/1",
                "status": "failed",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "elapsed_seconds": elapsed,
                "resource_estimate": estimate.to_dict(),
                "settings": profile_settings,
                "samples": [sample.to_dict() for sample in profiler.samples],
                "performance_summary": profiler.performance_summary(),
                "phase_summary": profiler.phase_summary(),
            }
            resolved_report.write_text(
                json.dumps(failure_report, indent=2, default=str),
                encoding="utf-8",
            )
            raise
        elapsed = time.perf_counter() - started
        profiler.stop()

        normalized_generated = {
            key: tuple(Path(path) for path in paths) for key, paths in generated.items()
        }
        signatures: Dict[str, Dict[str, Any]] = {}
        if include_output_signatures:
            for paths in normalized_generated.values():
                for raster_path in paths:
                    if raster_path.suffix.casefold() in {".tif", ".tiff"}:
                        signatures[str(raster_path)] = (
                            RasProcess._stored_map_raster_signature(raster_path)
                        )

        counters = profiler.grouped_counters()
        result = StoreMapProfileResult(
            resource_estimate=estimate,
            settings=profile_settings,
            generated_files=normalized_generated,
            elapsed_seconds=round(elapsed, 3),
            peak_tree_rss_mb=round(profiler.peak_tree_rss_mb, 3),
            peak_tree_private_mb=(
                round(profiler.peak_tree_private_mb, 3)
                if profiler.peak_tree_private_mb is not None
                else None
            ),
            minimum_available_memory_mb=profiler.minimum_available_memory_mb,
            minimum_commit_headroom_mb=profiler.minimum_commit_headroom_mb,
            cpu_seconds_by_process={
                name: float(values["cpu_seconds"]) for name, values in counters.items()
            },
            read_bytes_by_process={
                name: int(values["read_bytes"]) for name, values in counters.items()
            },
            write_bytes_by_process={
                name: int(values["write_bytes"]) for name, values in counters.items()
            },
            read_operations_by_process={
                name: int(values["read_operations"])
                for name, values in counters.items()
            },
            write_operations_by_process={
                name: int(values["write_operations"])
                for name, values in counters.items()
            },
            maximum_simultaneous_helpers=profiler.maximum_simultaneous_helpers,
            samples=tuple(profiler.samples),
            performance_summary=profiler.performance_summary(),
            phase_summary=profiler.phase_summary(),
            output_signatures=signatures,
            report_path=resolved_report,
        )
        result.write_report()
        return result

    @staticmethod
    def _stored_map_raster_signature(
        raster_path: Union[str, Path],
    ) -> Dict[str, Any]:
        """Return a blockwise pixel digest and comparison-critical metadata."""
        if not HAS_RASTERIO:
            raise RuntimeError("rasterio is required for output signatures")
        path = Path(raster_path)
        digest = hashlib.sha256()
        with rasterio.open(_windows_extended_length_path(path)) as source:
            for band in range(1, source.count + 1):
                for row_offset in range(0, source.height, 256):
                    row_stop = min(source.height, row_offset + 256)
                    with warnings.catch_warnings():
                        warnings.filterwarnings(
                            "ignore",
                            message="Setting the shape on a NumPy array.*",
                            category=DeprecationWarning,
                        )
                        block = source.read(
                            band,
                            window=((row_offset, row_stop), (0, source.width)),
                        )
                    digest.update(memoryview(block))
            return {
                "pixel_sha256": digest.hexdigest(),
                "width": source.width,
                "height": source.height,
                "count": source.count,
                "dtypes": list(source.dtypes),
                "crs": source.crs.to_wkt() if source.crs else None,
                "transform": list(source.transform),
                "nodata": source.nodata,
                "block_shapes": [list(shape) for shape in source.block_shapes],
                "compression": (
                    source.compression.value if source.compression else None
                ),
                "overviews": source.overviews(1) if source.count else [],
                "overviews_by_band": [
                    source.overviews(band) for band in range(1, source.count + 1)
                ],
                "file_size_bytes": os.stat(_windows_extended_length_path(path)).st_size,
            }

    @staticmethod
    @log_call
    def _get_projection_info(rasmap_path: Path) -> ProjectionInfo:
        """
        Extract projection file path and terrain raster paths from .rasmap XML.

        Args:
            rasmap_path: Path to .rasmap file

        Returns:
            ProjectionInfo containing the projection path and every terrain
            raster associated with the rasmap terrain layers.
        """
        from ._land_classification_helper import resolve_rasmap_relative_path

        try:
            rasmap_path = Path(rasmap_path)
            tree = ET.parse(_windows_extended_length_path(rasmap_path))
            root = tree.getroot()

            # Get projection file
            prj_path = None
            proj_elem = root.find(".//RASProjectionFilename")
            if proj_elem is not None:
                filename = proj_elem.get("Filename")
                if filename:
                    prj_path = resolve_rasmap_relative_path(
                        rasmap_path.parent, filename
                    )
                    if prj_path is None or not os.path.exists(
                        _windows_extended_length_path(prj_path)
                    ):
                        prj_path = None

            terrain_paths: List[Path] = []
            for layer in root.findall("./Terrains/Layer"):
                if layer.get("Checked", "True").casefold() == "false":
                    continue
                filename = layer.get("Filename")
                if filename:
                    terrain_hdf = resolve_rasmap_relative_path(
                        rasmap_path.parent, filename
                    )
                    if terrain_hdf is not None and os.path.exists(
                        _windows_extended_length_path(terrain_hdf)
                    ):
                        terrain_dir = terrain_hdf.parent
                        layer_tifs = _glob_paths(
                            terrain_dir,
                            f"{terrain_hdf.stem}*.tif",
                        )
                        if not layer_tifs:
                            layer_tifs = _glob_paths(terrain_dir, "*.tif")
                        for tif_path in layer_tifs:
                            if tif_path not in terrain_paths:
                                terrain_paths.append(tif_path)

            terrain_paths_tuple = tuple(terrain_paths)
            terrain_path = terrain_paths_tuple[0] if terrain_paths_tuple else None
            return ProjectionInfo(
                prj_path=prj_path,
                terrain_path=terrain_path,
                terrain_paths=terrain_paths_tuple,
            )

        except Exception as e:
            logger.error(f"Failed to parse rasmap for projection info: {e}")
            return ProjectionInfo(prj_path=None, terrain_path=None, terrain_paths=())

    @staticmethod
    def _terrain_for_stored_map(
        tif_path: Path,
        terrain_paths: Tuple[Path, ...],
    ) -> Optional[Path]:
        """Match a stored-map terrain suffix to its source terrain raster."""
        if not terrain_paths:
            return None
        if len(terrain_paths) == 1:
            return terrain_paths[0]

        stored_map_stem = Path(tif_path).stem.casefold()
        matches = [
            terrain_path
            for terrain_path in terrain_paths
            if stored_map_stem.endswith(terrain_path.stem.casefold())
        ]
        if not matches:
            return None
        return max(matches, key=lambda path: len(path.stem))

    @staticmethod
    @log_call
    def _fix_georeferencing(
        tif_path: Path, prj_path: Optional[Path], terrain_path: Path
    ) -> bool:
        """
        Apply georeferencing to TIF from projection and terrain files.

        Args:
            tif_path: Path to TIF file to fix
            prj_path: Path to .prj file with CRS, if available
            terrain_path: Path to terrain TIF with transform

        Returns:
            True if fix was applied, False otherwise
        """
        if not HAS_RASTERIO:
            logger.warning(
                f"Skipping georef fix for {tif_path} (rasterio not installed)"
            )
            return False

        try:
            terrain_path = Path(terrain_path)
            with rasterio.open(_windows_extended_length_path(terrain_path)) as terrain:
                transform = terrain.transform
                terrain_crs = terrain.crs

            crs = None
            if prj_path is not None and os.path.exists(
                _windows_extended_length_path(prj_path)
            ):
                with open(
                    _windows_extended_length_path(prj_path),
                    "r",
                    encoding="utf-8",
                ) as f:
                    wkt = f.read()
                crs = CRS.from_wkt(wkt)
            elif terrain_crs is not None:
                crs = terrain_crs
                logger.debug(
                    "Using terrain CRS for georeferencing fix on %s because "
                    "no projection file was found.",
                    tif_path,
                )
            else:
                logger.warning(
                    "Could not determine CRS for georeferencing fix on %s "
                    "(missing projection file and terrain CRS).",
                    tif_path,
                )
                return False

            tif_path = Path(tif_path)
            tif_io_path = _windows_extended_length_path(tif_path)
            # GeoTIFF georeferencing is metadata.  Updating it in place avoids
            # materializing a multi-gigabyte Float32 raster in Python solely to
            # rewrite the same pixel blocks.
            with rasterio.open(tif_io_path, "r+") as dst:
                dst.crs = crs
                dst.transform = transform

            with rasterio.open(tif_io_path) as fixed:
                if fixed.crs != crs or fixed.transform != transform:
                    raise RuntimeError(
                        "GeoTIFF metadata did not retain the requested CRS/transform"
                    )

            logger.debug("Fixed georeferencing: %s", tif_path)
            return True

        except Exception as e:
            logger.error(f"Failed to fix georeferencing for {tif_path}: {e}")
            return False

    @staticmethod
    def _drop_unreadable_tifs(
        generated_files: Dict[str, List[Path]],
    ) -> Dict[str, List[Path]]:
        """
        Remove invalid GeoTIFFs from StoreAllMaps results.

        HEC-RAS can occasionally emit a partial or corrupt TIFF for a single
        stored-map timestep. Downstream animation code treats a missing timestep
        as dry/no-data, but it cannot recover from a path that exists and then
        fails during raster read.
        """
        if not HAS_RASTERIO:
            return generated_files

        for map_key, tif_list in list(generated_files.items()):
            readable_tifs: List[Path] = []
            for tif_path in tif_list:
                if Path(tif_path).suffix.lower() not in {".tif", ".tiff"}:
                    readable_tifs.append(tif_path)
                    continue
                try:
                    # Keep GDAL's process-global block cache bounded during
                    # validation. Its default is a percentage of system RAM,
                    # which can retain gigabytes after a watershed-scale scan.
                    with rasterio.Env(GDAL_CACHEMAX=64):
                        with rasterio.open(
                            _windows_extended_length_path(tif_path)
                        ) as src:
                            if src.count < 1 or src.width < 1 or src.height < 1:
                                raise ValueError("GeoTIFF has no readable raster band")
                            # GDAL computes checksums block by block. This validates
                            # the complete stored map without loading a watershed-
                            # scale raster into one NumPy array.
                            src.checksum(1)
                    readable_tifs.append(tif_path)
                except Exception as exc:
                    logger.warning(
                        "Dropping unreadable stored-map TIFF %s: %s",
                        tif_path,
                        exc,
                    )
                    try:
                        tif_io_path = _windows_extended_length_path(tif_path)
                        if os.path.exists(tif_io_path):
                            os.remove(tif_io_path)
                    except OSError:
                        logger.debug("Could not delete unreadable TIFF: %s", tif_path)
            generated_files[map_key] = readable_tifs

        return generated_files

    @staticmethod
    def _tif_has_data(tif_path: Union[str, Path]) -> bool:
        """Return True when a readable TIFF contains at least one valid cell."""
        if not HAS_RASTERIO:
            return True
        try:
            with rasterio.open(_windows_extended_length_path(tif_path)) as src:
                return bool(src.read(1, masked=True).count())
        except Exception:
            return False

    @staticmethod
    def _hdf_has_wet_maximum_depth(
        hdf_path: Union[str, Path],
        minimum_depth: float = 1.0e-6,
    ) -> bool:
        """Return True when plan-HDF summary results contain a wet cell.

        This distinguishes a legitimate all-dry Depth map from the HEC-RAS
        mapper failure mode that emits an all-NoData TIFF even though the plan
        HDF contains positive hydraulic depth.
        """
        try:
            import h5py

            with h5py.File(hdf_path, "r") as hdf:
                summary_root = (
                    "Results/Unsteady/Output/Output Blocks/Base Output/"
                    "Summary Output"
                )
                component_specs = (
                    (
                        "2D Flow Areas",
                        "Geometry/2D Flow Areas",
                        "Cells Minimum Elevation",
                    ),
                    (
                        "Pipe Networks",
                        "Geometry/Pipe Networks",
                        "Cells Minimum Elevations",
                    ),
                )
                for component, geometry_root, elevation_name in component_specs:
                    result_root = f"{summary_root}/{component}"
                    if result_root not in hdf or geometry_root not in hdf:
                        continue
                    for name in hdf[result_root].keys():
                        wse_path = f"{result_root}/{name}/Maximum Water Surface"
                        elevation_path = f"{geometry_root}/{name}/{elevation_name}"
                        if wse_path not in hdf or elevation_path not in hdf:
                            continue
                        wse = np.asarray(read_typed(hdf[wse_path]), dtype=np.float64)
                        elevations = np.asarray(
                            read_typed(hdf[elevation_path]), dtype=np.float64
                        ).reshape(-1)
                        if wse.ndim > 1:
                            wse = np.nanmax(wse, axis=0)
                        wse = wse.reshape(-1)
                        count = min(len(wse), len(elevations))
                        if count and np.any(
                            np.isfinite(wse[:count])
                            & np.isfinite(elevations[:count])
                            & ((wse[:count] - elevations[:count]) > minimum_depth)
                        ):
                            return True
        except Exception as exc:
            reraise_required(exc)
            logger.debug("Could not audit plan-HDF wet cells: %s", exc)
        return False

    @staticmethod
    def _normalize_mapper_geometry_timestamps(hdf_path: Union[str, Path]) -> int:
        """Normalize HEC-RAS 7.0 PM geometry timestamps in a temporary HDF.

        HEC-RAS 7.0 April 2026 can write embedded geometry timestamps with a
        24-hour value greater than 12, then fail to parse that same geometry in
        the headless StoreAllMaps path.  The native mapper reports success but
        writes an all-NoData or corrupt TIFF.  This method is intentionally
        private and is only applied to a temporary byte-for-byte plan-HDF copy.
        Hydraulic and geometry values are not changed.
        """
        import h5py

        timestamp_pattern = re.compile(
            r"(?P<prefix>\b\d{2}[A-Za-z]{3}\d{4} )(?P<hour>\d{2})(?=:)"
        )
        changed = 0
        touch_paths: List[str] = []

        with h5py.File(hdf_path, "r+") as hdf:
            geometry = hdf.get("Geometry")
            if geometry is None:
                return 0

            def normalize_attributes(_name: str, obj) -> None:
                nonlocal changed
                for attr_name, raw_value in list(obj.attrs.items()):
                    if isinstance(raw_value, str):
                        text = raw_value
                        encoded_value = False
                    elif isinstance(raw_value, (bytes, np.bytes_)):
                        text = bytes(raw_value).decode("ascii", errors="ignore")
                        encoded_value = True
                    else:
                        continue
                    match = timestamp_pattern.search(text)
                    if match is None:
                        continue
                    hour = int(match.group("hour"))
                    if hour <= 12:
                        continue
                    normalized = (
                        text[: match.start("hour")]
                        + f"{hour - 12:02d}"
                        + text[match.end("hour") :]
                    )
                    obj.attrs.modify(
                        attr_name,
                        normalized.encode("ascii") if encoded_value else normalized,
                    )
                    changed += 1

            normalize_attributes("Geometry", geometry)
            geometry.visititems(normalize_attributes)
            if not changed:
                return 0

            def collect_touch_paths(name: str, obj) -> None:
                if not isinstance(obj, h5py.Dataset) or obj.size == 0:
                    return
                full_name = f"Geometry/{name}"
                if (
                    full_name.endswith("/Cells Minimum Elevation")
                    or full_name.endswith("/Cell Property Table")
                    or full_name
                    in {
                        "Geometry/Pump Stations/Attributes",
                        "Geometry/Cross Sections/Attributes",
                        "Geometry/Storage Areas/Attributes",
                    }
                ):
                    touch_paths.append(full_name)

            geometry.visititems(collect_touch_paths)
            if not touch_paths:
                geometry.visititems(
                    lambda name, obj: (
                        touch_paths.append(f"Geometry/{name}")
                        if not touch_paths
                        and isinstance(obj, h5py.Dataset)
                        and obj.size
                        else None
                    )
                )

            # Rewriting the same values refreshes HDF object metadata consumed
            # by RasMapperLib.  This occurs only in the disposable copy.
            for dataset_path in touch_paths:
                dataset = hdf[dataset_path]
                dataset[...] = dataset[...]

        return changed

    @staticmethod
    @contextmanager
    def _mapper_compatible_result_hdf(
        hdf_path: Union[str, Path],
        ras_version: Optional[str],
    ):
        """Temporarily swap in a mapper-compatible HDF copy when required."""
        source = Path(hdf_path)
        version_label = str(ras_version or "")
        if version_label.lower().endswith(".exe"):
            version_label = PureWindowsPath(version_label).parent.name
        version_label = {"70": "7.0", "701": "7.0.1", "702": "7.0.2"}.get(
            version_label, version_label
        )
        if not version_label.startswith("7.0"):
            yield source
            return

        working_copy = source.with_name(
            f".{source.name}.{os.getpid()}.{uuid.uuid4().hex}.mapper-work"
        )
        original_backup = source.with_name(
            f".{source.name}.{os.getpid()}.{uuid.uuid4().hex}.mapper-original"
        )
        swapped = False
        try:
            shutil.copy2(
                _windows_extended_length_path(source),
                _windows_extended_length_path(working_copy),
            )
            # copy2 preserves a read-only source's permissions/attributes.
            # Only this task-owned copy is opened for mutation and cleanup;
            # the original backup retains the source's permissions unchanged.
            import stat
            working_io = _windows_extended_length_path(working_copy)
            os.chmod(working_io, os.stat(working_io).st_mode | stat.S_IWUSR)
            changed = RasProcess._normalize_mapper_geometry_timestamps(working_copy)
            if not changed:
                os.remove(_windows_extended_length_path(working_copy))
                yield source
                return

            release_native_sessions(source, original_backup, working_copy)
            os.replace(
                _windows_extended_length_path(source),
                _windows_extended_length_path(original_backup),
            )
            try:
                os.replace(
                    _windows_extended_length_path(working_copy),
                    _windows_extended_length_path(source),
                )
                swapped = True
            except Exception:
                os.replace(
                    _windows_extended_length_path(original_backup),
                    _windows_extended_length_path(source),
                )
                raise

            logger.debug(
                "Applied temporary HEC-RAS 7.0 StoreAllMaps geometry-timestamp "
                "compatibility to %s (%d attributes)",
                source.name,
                changed,
            )
            yield source
        finally:
            if swapped:
                release_native_sessions(source, original_backup)
                source_io = _windows_extended_length_path(source)
                if os.path.exists(source_io):
                    os.remove(source_io)
                os.replace(
                    _windows_extended_length_path(original_backup),
                    source_io,
                )
            # A successful restoration consumes the backup via os.replace.
            # If restoration failed, this is the only original: retain it.
            backup_io = _windows_extended_length_path(original_backup)
            if os.path.exists(backup_io):
                logger.error("Mapper HDF restoration failed; original retained at %s", original_backup)
            working_io = _windows_extended_length_path(working_copy)
            if os.path.exists(working_io):
                os.remove(working_io)

    @staticmethod
    def _get_plan_short_id(hdf_path: Path) -> Optional[str]:
        """
        Get the Plan ShortID from an HDF file.

        RasProcess.exe uses this to determine the output folder name.

        Args:
            hdf_path: Path to plan HDF file

        Returns:
            Plan ShortID string, or None if not found
        """
        try:
            import h5py

            with h5py.File(hdf_path, "r") as hdf:
                if "Plan Data" in hdf and "Plan Information" in hdf["Plan Data"]:
                    info = hdf["Plan Data"]["Plan Information"]
                    if "Plan ShortID" in info.attrs:
                        short_id = read_attr(info, "Plan ShortID")
                        if isinstance(short_id, bytes):
                            short_id = short_id.decode("utf-8")
                        return short_id.strip()
        except Exception as e:
            reraise_required(e)
            logger.debug(f"Could not read Plan ShortID from {hdf_path}: {e}")
        return None

    @staticmethod
    def _stored_map_display_name(map_type: str) -> str:
        """Return the canonical display name for one RASMapper map type."""
        for xml_name, display_name, _ in RasProcess.MAP_TYPES.values():
            if xml_name == map_type:
                return display_name
        return str(map_type).title()

    @staticmethod
    def _safe_stored_map_profile(profile_name: str) -> str:
        """Normalize a profile label exactly once for a Windows-safe filename."""
        return re.sub(r'[<>:"/\\|?*]', "_", str(profile_name)).rstrip(". ")

    @staticmethod
    def _stored_map_output_filename(
        *,
        output_folder: str,
        display_name: str,
        profile_name: str,
        output_mode: str,
    ) -> str:
        safe_profile = RasProcess._safe_stored_map_profile(profile_name)
        extension = ".shp" if "Polygon" in output_mode else ".vrt"
        return f".\\{output_folder}\\{display_name} ({safe_profile}){extension}"

    @staticmethod
    def _stored_boundary_has_features(path: Path) -> bool:
        """Check the native polygon SHP/SHX/DBF bundle without a GIS dependency.

        This checks file structure and nonempty polygon records, not polygon
        topology or hydraulic accuracy. Empty or incomplete products remain on
        disk for inspection but are not returned as generated boundaries.
        """
        try:
            shp_size = path.stat().st_size
            with path.open("rb") as stream:
                header = stream.read(100)
                if (
                    len(header) != 100
                    or struct.unpack_from(">i", header)[0] != 9994
                    or struct.unpack_from(">i", header, 24)[0] * 2 != shp_size
                    or struct.unpack_from("<ii", header, 28) not in (
                        (1000, 5), (1000, 15), (1000, 25)
                    )
                ):
                    return False
                records = 0
                polygons = 0
                while stream.tell() < shp_size:
                    record_header = stream.read(8)
                    if len(record_header) != 8:
                        return False
                    record_bytes = struct.unpack(">ii", record_header)[1] * 2
                    if record_bytes < 4 or stream.tell() + record_bytes > shp_size:
                        return False
                    data = stream.read(min(record_bytes, 44))
                    shape_type = struct.unpack_from("<i", data)[0]
                    if shape_type in (5, 15, 25):
                        if len(data) < 44:
                            return False
                        parts, points = struct.unpack_from("<ii", data, 36)
                        if parts < 1 or points < 4 or record_bytes < 44 + 4 * parts + 16 * points:
                            return False
                        polygons += 1
                    elif shape_type != 0:
                        return False
                    stream.seek(record_bytes - len(data), 1)
                    records += 1
            with path.with_suffix(".shx").open("rb") as stream:
                index = stream.read(100)
            with path.with_suffix(".dbf").open("rb") as stream:
                table = stream.read(32)
            return (
                polygons > 0
                and len(index) == 100
                and struct.unpack_from(">i", index)[0] == 9994
                and path.with_suffix(".shx").stat().st_size == 100 + 8 * records
                and struct.unpack_from(">i", index, 24)[0] * 2 == 100 + 8 * records
                and len(table) == 32
                and struct.unpack_from("<I", table, 4)[0] == records
                and path.with_suffix(".dbf").stat().st_size
                >= struct.unpack_from("<H", table, 8)[0]
                + records * struct.unpack_from("<H", table, 10)[0]
            )
        except (OSError, struct.error):
            return False

    @staticmethod
    def _add_stored_maps_to_rasmap(
        rasmap_path: Path,
        plan_hdf_filename: str,
        output_folder: str,
        map_specs: Sequence[Dict[str, Any]],
        *,
        clear_existing: bool,
    ) -> List[Dict[str, Any]]:
        """Configure a stored-map batch in one XML parse/write transaction."""
        rasmap_path = Path(rasmap_path)
        tree = ET.parse(_windows_extended_length_path(rasmap_path))
        root = tree.getroot()

        results_elem = root.find(".//Results")
        if results_elem is None:
            results_elem = ET.Element("Results")
            results_elem.set("Checked", "True")
            results_elem.set("Expanded", "True")
            geom_elem = root.find(".//Geometries")
            if geom_elem is not None and geom_elem in list(root):
                root.insert(list(root).index(geom_elem) + 1, results_elem)
            else:
                root.append(results_elem)
            logger.debug("Created Results element in rasmap")

        plan_layer = None
        plan_basename = Path(plan_hdf_filename).name.casefold()
        for layer in results_elem.findall("Layer"):
            filename = layer.get("Filename", "")
            if PureWindowsPath(filename).name.casefold() == plan_basename:
                plan_layer = layer
                break
        if plan_layer is None:
            plan_layer = ET.SubElement(results_elem, "Layer")
            plan_layer.set("Name", output_folder)
            plan_layer.set("Filename", f".\\{plan_hdf_filename}")
            logger.debug(
                "Created plan layer '%s' in rasmap for %s",
                output_folder,
                plan_hdf_filename,
            )
        plan_layer.set("Type", "RASResults")
        plan_layer.set("Checked", "True")
        plan_layer.set("Expanded", "True")

        existing_filenames = set()
        for layer in list(plan_layer.findall("Layer")):
            if layer.get("Type") != "RASResultsMap":
                continue
            parameters = layer.find("MapParameters")
            if parameters is None or "Stored" not in parameters.get(
                "OutputMode", ""
            ):
                continue
            if clear_existing:
                plan_layer.remove(layer)
            else:
                stored_filename = parameters.get("StoredFilename", "")
                if stored_filename:
                    existing_filenames.add(stored_filename.casefold())

        configured = []
        batch_filenames = set()
        for raw_spec in map_specs:
            spec = dict(raw_spec)
            map_type = str(spec["map_type"])
            profile_name = str(spec["profile_name"])
            profile_index = int(spec["profile_index"])
            output_mode = str(
                spec.get("output_mode", "Stored Current Terrain")
            )
            display_name = str(
                spec.get("display_name")
                or RasProcess._stored_map_display_name(map_type)
            )
            output_filename = RasProcess._stored_map_output_filename(
                output_folder=output_folder,
                display_name=display_name,
                profile_name=profile_name,
                output_mode=output_mode,
            )
            filename_key = output_filename.casefold()
            if filename_key in batch_filenames or filename_key in existing_filenames:
                raise ValueError(
                    "Stored-map output filename collision: " + output_filename
                )
            batch_filenames.add(filename_key)

            layer_elem = ET.SubElement(plan_layer, "Layer")
            layer_elem.set("Name", display_name)
            layer_elem.set("Type", "RASResultsMap")
            layer_elem.set("Checked", "True")
            layer_elem.set("Filename", output_filename)

            map_params = ET.SubElement(layer_elem, "MapParameters")
            map_params.set("MapType", map_type)
            map_params.set("OutputMode", output_mode)
            map_params.set("StoredFilename", output_filename)
            map_params.set("ProfileIndex", str(profile_index))
            map_params.set("ProfileName", profile_name)
            for attr_name, attr_value in spec.get("extra_attrs", {}).items():
                map_params.set(str(attr_name), str(attr_value))

            spec["display_name"] = display_name
            spec["output_filename"] = output_filename
            configured.append(spec)

        temporary_path = rasmap_path.with_name(
            f".{rasmap_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            _write_ras_xml(
                tree,
                _windows_extended_length_path(temporary_path),
                encoding="utf-8",
                xml_declaration=True,
            )
            os.replace(
                _windows_extended_length_path(temporary_path),
                _windows_extended_length_path(rasmap_path),
            )
        finally:
            temporary_io = _windows_extended_length_path(temporary_path)
            if os.path.exists(temporary_io):
                os.remove(temporary_io)

        logger.debug(
            "Configured %d stored maps in one rasmap update for %s",
            len(configured),
            plan_hdf_filename,
        )
        return configured

    @staticmethod
    @log_call
    def _add_stored_map_to_rasmap(
        rasmap_path: Path,
        plan_hdf_filename: str,
        map_type: str,
        profile_name: str,
        output_folder: str,
        profile_index: int = 2147483647,
        output_mode: str = "Stored Current Terrain",
        extra_attrs: Optional[Dict[str, str]] = None,
        display_name: Optional[str] = None,
    ) -> bool:
        """
        Add a stored map configuration to the .rasmap file.

        If the Results element or plan layer doesn't exist, they will be created.

        Args:
            rasmap_path: Path to .rasmap file
            plan_hdf_filename: HDF filename (e.g., "Project.p01.hdf")
            map_type: Map type XML name (e.g., "elevation", "depth")
            profile_name: Profile name (e.g., "Max", "10SEP2018 02:30:00")
            output_folder: Output folder name relative to project
            profile_index: Profile index (2147483647 for Max/Min)
            output_mode: OutputMode for MapParameters. Use "Stored Current Terrain"
                for raster outputs (default), or "Stored Polygon Specified Depth"
                for inundation boundary shapefile output.
            extra_attrs: Additional attributes set on the MapParameters element
                (e.g. {"ArrivalDepth": "0.1"} for arrival time / duration /
                percent-inundated maps).
            display_name: Optional native layer label and output filename base.

        Returns:
            True if successful, False otherwise
        """
        try:
            tree = ET.parse(_windows_extended_length_path(rasmap_path))
            root = tree.getroot()

            # Find or create the Results element
            results_elem = root.find(".//Results")
            if results_elem is None:
                # Create Results element - insert after Geometries if present
                results_elem = ET.Element("Results")
                results_elem.set("Checked", "True")
                results_elem.set("Expanded", "True")

                # Find insertion point (after Geometries or at end)
                geom_elem = root.find(".//Geometries")
                if geom_elem is not None:
                    # Insert after Geometries
                    parent = root
                    geom_index = list(parent).index(geom_elem)
                    parent.insert(geom_index + 1, results_elem)
                else:
                    root.append(results_elem)
                logger.debug("Created Results element in rasmap")

            # Find the specific plan layer - match by filename basename
            plan_layer = None
            plan_basename = Path(plan_hdf_filename).name.lower()
            for layer in results_elem.findall("Layer"):
                filename = layer.get("Filename", "")
                if Path(filename).name.lower() == plan_basename:
                    plan_layer = layer
                    break

            if plan_layer is None:
                # Create the plan layer - use output_folder as layer name
                plan_layer = ET.SubElement(results_elem, "Layer")
                plan_layer.set("Name", output_folder)
                plan_layer.set("Filename", f".\\{plan_hdf_filename}")
                logger.debug(
                    "Created plan layer '%s' in rasmap for %s",
                    output_folder,
                    plan_hdf_filename,
                )
            plan_layer.set("Type", "RASResults")
            plan_layer.set("Checked", "True")
            plan_layer.set("Expanded", "True")

            # Determine display name and output filename
            type_info = None
            for key, (xml_name, candidate_display_name, _) in RasProcess.MAP_TYPES.items():
                if xml_name == map_type:
                    type_info = (xml_name, candidate_display_name)
                    break

            if display_name is None:
                display_name = map_type.title() if type_info is None else type_info[1]

            # Create output filename
            # Polygon outputs use .shp; raster outputs use .vrt
            safe_profile = profile_name.replace(":", " ").replace("/", "_")
            is_polygon = "Polygon" in output_mode
            ext = ".shp" if is_polygon else ".vrt"
            output_filename = (
                f".\\{output_folder}\\{display_name} ({safe_profile}){ext}"
            )

            # Create the Layer element
            layer_elem = ET.SubElement(plan_layer, "Layer")
            layer_elem.set("Name", display_name)
            layer_elem.set("Type", "RASResultsMap")
            layer_elem.set("Checked", "True")
            layer_elem.set("Filename", output_filename)

            # Create MapParameters element
            map_params = ET.SubElement(layer_elem, "MapParameters")
            map_params.set("MapType", map_type)
            map_params.set("OutputMode", output_mode)
            map_params.set("StoredFilename", output_filename)
            map_params.set("ProfileIndex", str(profile_index))
            map_params.set("ProfileName", profile_name)
            for attr_name, attr_value in (extra_attrs or {}).items():
                map_params.set(attr_name, str(attr_value))

            # Write back
            _write_ras_xml(
                tree,
                _windows_extended_length_path(rasmap_path),
                encoding="utf-8",
                xml_declaration=True,
            )
            logger.debug(f"Added stored map: {display_name} ({profile_name})")
            return True

        except Exception as e:
            logger.error(f"Failed to add stored map to rasmap: {e}")
            return False

    @staticmethod
    @log_call
    def _remove_stored_maps_from_rasmap(
        rasmap_path: Path, plan_hdf_filename: str = None
    ) -> int:
        """
        Remove all stored map configurations from .rasmap file.

        Args:
            rasmap_path: Path to .rasmap file
            plan_hdf_filename: Optional specific plan to clear. If None, clears all.

        Returns:
            Number of stored maps removed
        """
        try:
            tree = ET.parse(_windows_extended_length_path(rasmap_path))
            root = tree.getroot()

            removed_count = 0
            results_elem = root.find(".//Results")
            if results_elem is None:
                return 0

            for plan_layer in results_elem.findall("Layer"):
                if plan_hdf_filename:
                    filename = plan_layer.get("Filename", "")
                    # Match by basename to handle relative paths like .\file.hdf
                    plan_basename = Path(plan_hdf_filename).name.lower()
                    if Path(filename).name.lower() != plan_basename:
                        continue

                # Find and remove stored map layers
                to_remove = []
                for layer in plan_layer.findall("Layer"):
                    if layer.get("Type") == "RASResultsMap":
                        map_params = layer.find("MapParameters")
                        if map_params is not None:
                            output_mode = map_params.get("OutputMode", "")
                            if "Stored" in output_mode:
                                to_remove.append(layer)

                for layer in to_remove:
                    plan_layer.remove(layer)
                    removed_count += 1

            if removed_count > 0:
                _write_ras_xml(
                    tree,
                    _windows_extended_length_path(rasmap_path),
                    encoding="utf-8",
                    xml_declaration=True,
                )
                logger.debug(f"Removed {removed_count} stored maps from rasmap")

            return removed_count

        except Exception as e:
            logger.error(f"Failed to remove stored maps from rasmap: {e}")
            return 0

    @staticmethod
    def _select_terrain_for_mapping(
        rasmap_path: Path,
        terrain_name: str,
        ras_object=None,
    ) -> None:
        """Validate and exclusively select a registered RAS Mapper terrain."""

        from .RasBenefits import RasBenefits

        layers = RasMap.list_terrain_layers(rasmap_path, ras_object=ras_object)
        matches = (
            layers[layers["name"].fillna("").str.casefold() == terrain_name.casefold()]
            if not layers.empty
            else layers
        )
        if len(matches) != 1:
            available = layers["name"].tolist() if not layers.empty else []
            raise ValueError(
                f"Registered terrain layer {terrain_name!r} was not found uniquely. "
                f"Available terrains: {available}"
            )

        layer_type = str(matches.iloc[0].get("type") or "")
        if layer_type != "TerrainLayer":
            raise ValueError(
                f"Registered terrain layer {terrain_name!r} has unsupported Type "
                f"{layer_type!r}; expected 'TerrainLayer'. "
                f"{RasBenefits.TERRAIN_REMEDIATION}"
            )

        resolved_path = matches.iloc[0].get("resolved_path")
        if not resolved_path or not Path(resolved_path).is_file():
            raise FileNotFoundError(
                f"Registered terrain HDF for {terrain_name!r} was not found: "
                f"{resolved_path}"
            )

        RasMap.set_terrain_layer_visibility(
            rasmap_path,
            terrain_name=terrain_name,
            checked=True,
            exclusive=True,
            surface_on=True,
            ras_object=ras_object,
        )
        selected_layers = RasMap.list_terrain_layers(
            rasmap_path,
            ras_object=ras_object,
        )
        selected = selected_layers[
            selected_layers["name"].fillna("").str.casefold() == terrain_name.casefold()
        ]
        other_terrains = selected_layers[
            (selected_layers["type"] == "TerrainLayer")
            & (
                selected_layers["name"].fillna("").str.casefold()
                != terrain_name.casefold()
            )
        ]
        if (
            len(selected) != 1
            or not bool(selected.iloc[0]["checked"])
            or not bool(selected.iloc[0]["surface_on"])
            or bool(other_terrains["checked"].any())
        ):
            raise RuntimeError(
                f"Failed to select registered terrain {terrain_name!r} exclusively"
            )
        logger.debug(
            "Selected terrain layer for stored-map generation: %s", terrain_name
        )

    @staticmethod
    def _resolve_benefit_terrain_name(
        ras_object,
        terrain_tif: Union[str, Path],
        terrain_name: Optional[str] = None,
    ) -> str:
        """Resolve a single registered terrain for BenefitArea mapping."""

        from .RasBenefits import RasBenefits

        terrain_path = RasBenefits.validate_terrain_tif(terrain_tif).resolve()
        rasmap_path = RasMap.get_rasmap_path(ras_object)
        if rasmap_path is None:
            raise FileNotFoundError(
                "Benefit analysis requires a project .rasmap with a registered "
                f"terrain. {RasBenefits.TERRAIN_REMEDIATION}"
            )

        layers = RasMap.list_terrain_layers(rasmap_path, ras_object=ras_object)
        if layers.empty:
            raise ValueError(
                "No terrain is registered in the project .rasmap. "
                f"{RasBenefits.TERRAIN_REMEDIATION}"
            )

        if terrain_name:
            matches = layers[
                layers["name"].fillna("").str.casefold() == terrain_name.casefold()
            ]
        else:
            matched_indexes = []
            for index, row in layers.iterrows():
                resolved = row.get("resolved_path")
                if not resolved or not Path(resolved).is_file():
                    continue
                try:
                    source_path = RasBenefits.get_registered_terrain_source(resolved)
                except (FileNotFoundError, ValueError):
                    continue
                if source_path == terrain_path:
                    matched_indexes.append(index)
            matches = layers.loc[matched_indexes]

        if len(matches) != 1:
            available = layers["name"].tolist()
            raise ValueError(
                "Benefit analysis could not match the required single GeoTIFF "
                "to exactly one registered terrain. Provide terrain_name. "
                f"Available terrains: {available}. {RasBenefits.TERRAIN_REMEDIATION}"
            )

        row = matches.iloc[0]
        selected_name = str(row["name"])
        resolved_hdf_text = row.get("resolved_path")
        if not resolved_hdf_text or not Path(resolved_hdf_text).is_file():
            raise FileNotFoundError(
                f"Registered terrain HDF for {selected_name!r} was not found: "
                f"{resolved_hdf_text}. {RasBenefits.TERRAIN_REMEDIATION}"
            )

        registered_source = RasBenefits.get_registered_terrain_source(
            Path(resolved_hdf_text)
        )
        if registered_source != terrain_path:
            raise ValueError(
                "terrain_tif must be the single GeoTIFF recorded by the registered "
                f"terrain HDF: {registered_source}. "
                f"{RasBenefits.TERRAIN_REMEDIATION}"
            )
        return selected_name

    @staticmethod
    def _require_common_benefit_terrain_association(
        ras_object,
        plan_numbers,
        terrain_name: str,
    ) -> Path:
        """Verify StoreAllMaps will use one selected terrain for both plans."""

        from .RasBenefits import RasBenefits

        rasmap_path = RasMap.get_rasmap_path(ras_object)
        if rasmap_path is None:
            raise FileNotFoundError(
                "Benefit analysis requires a project .rasmap with a registered "
                f"terrain. {RasBenefits.TERRAIN_REMEDIATION}"
            )
        layers = RasMap.list_terrain_layers(
            rasmap_path,
            ras_object=ras_object,
        )
        matches = (
            layers[layers["name"].fillna("").str.casefold() == terrain_name.casefold()]
            if not layers.empty
            else layers
        )
        if len(matches) != 1:
            raise ValueError(
                f"Registered terrain layer {terrain_name!r} was not found uniquely. "
                f"{RasBenefits.TERRAIN_REMEDIATION}"
            )
        selected_text = matches.iloc[0].get("resolved_path")
        if not selected_text or not Path(selected_text).is_file():
            raise FileNotFoundError(
                f"Registered terrain HDF for {terrain_name!r} was not found: "
                f"{selected_text}. {RasBenefits.TERRAIN_REMEDIATION}"
            )
        selected_hdf = Path(selected_text).resolve()
        selected_key = os.path.normcase(os.path.abspath(selected_hdf))

        project_folder = Path(ras_object.project_folder)
        project_name = str(ras_object.project_name)
        for plan_number in plan_numbers:
            plan_num = RasUtils.normalize_ras_number(plan_number)
            plan_hdf = project_folder / f"{project_name}.p{plan_num}.hdf"
            if not plan_hdf.is_file():
                raise FileNotFoundError(f"Plan HDF not found: {plan_hdf}")
            try:
                association = RasMap.get_hdf_geometry_association(
                    plan_hdf,
                    resolve_paths=True,
                    include_2d_area_attrs=True,
                    ras_object=ras_object,
                )
            except Exception as exc:
                raise ValueError(
                    "Benefit analysis could not verify the terrain association "
                    f"recorded by plan p{plan_num}. {RasBenefits.TERRAIN_REMEDIATION}"
                ) from exc

            geometry_terrain = association.get("terrain_hdf_path")
            if not geometry_terrain:
                raise ValueError(
                    f"Plan p{plan_num} does not record a Geometry terrain. "
                    "BenefitArea requires both plan HDFs to reference the same "
                    "registered single-TIFF terrain because RAS Mapper uses the "
                    "plan association when storing Depth maps. "
                    f"{RasBenefits.TERRAIN_REMEDIATION}"
                )

            recorded = [("Geometry", geometry_terrain)]
            recorded.extend(
                (
                    f"2D Flow Area {area.get('flow_area')!r}",
                    area.get("terrain_hdf_path"),
                )
                for area in association.get(
                    "two_d_area_terrain_associations",
                    [],
                )
                if area.get("terrain_hdf_path")
            )
            mismatches = [
                (scope, Path(path).resolve())
                for scope, path in recorded
                if os.path.normcase(os.path.abspath(Path(path).resolve()))
                != selected_key
            ]
            if mismatches:
                observed = ", ".join(f"{scope}={path}" for scope, path in mismatches)
                raise ValueError(
                    "BenefitArea requires both plan HDFs to reference the same "
                    "registered single-TIFF terrain. "
                    f"Plan p{plan_num} records {observed}, but the selected terrain "
                    f"is {selected_hdf}. RAS Mapper uses plan-HDF terrain "
                    "associations when storing Depth maps; terrain visibility alone "
                    "does not override them. "
                    f"{RasBenefits.TERRAIN_REMEDIATION}"
                )
        return selected_hdf

    @staticmethod
    @_serialize_store_maps
    @log_call
    def store_benefit_area(
        post_plan_number: str,
        config: BenefitAreaConfig,
        *,
        output_path: Union[str, Path] = None,
        profile: str = "Max",
        render_mode: str = None,
        terrain_name: Optional[str] = None,
        include_wse: Optional[bool] = None,
        post_depth: bool = True,
        post_velocity: bool = False,
        post_froude: bool = False,
        post_shear_stress: bool = False,
        post_depth_x_velocity: bool = False,
        post_depth_x_velocity_sq: bool = False,
        post_inundation_boundary: bool = False,
        post_arrival_time: bool = False,
        post_duration: bool = False,
        post_percent_inundated: bool = False,
        arrival_depth: float = 0.0,
        clear_existing: bool = True,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: str = None,
        timeout: int = 600,
        _log_summary: bool = True,
    ) -> Dict[str, List[Path]]:
        """Generate paired Depth maps and derive one BenefitArea product."""

        from .RasBenefits import RasBenefits

        if not isinstance(config, BenefitAreaConfig):
            raise TypeError("config must be a BenefitAreaConfig")
        if not post_depth:
            raise ValueError("Depth generation cannot be disabled for BenefitArea")

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        pre_plan = RasUtils.normalize_ras_number(config.pre_plan_number)
        post_plan = RasUtils.normalize_ras_number(post_plan_number)
        if pre_plan == post_plan:
            raise ValueError(
                "BenefitArea pre- and post-project plans must be different"
            )

        terrain_path = Path(config.terrain_tif)
        if (
            terrain_name
            and config.terrain_name
            and (terrain_name.casefold() != config.terrain_name.casefold())
        ):
            raise ValueError(
                "terrain_name conflicts with BenefitAreaConfig.terrain_name"
            )
        selected_terrain = RasProcess._resolve_benefit_terrain_name(
            ras_obj,
            terrain_path,
            terrain_name or config.terrain_name,
        )
        RasProcess._require_common_benefit_terrain_association(
            ras_obj,
            (pre_plan, post_plan),
            selected_terrain,
        )
        terrain_path = terrain_path.resolve()
        effective_wse = config.include_wse if include_wse is None else bool(include_wse)

        if output_path is None:
            root_output = (
                Path(ras_obj.project_folder)
                / "BenefitArea"
                / f"p{pre_plan}-to-p{post_plan}"
            )
        else:
            root_output = Path(output_path)
            if not root_output.is_absolute():
                root_output = Path(ras_obj.project_folder) / root_output
        root_output.mkdir(parents=True, exist_ok=True)
        pre_output = root_output / f"p{pre_plan}"
        post_output = root_output / f"p{post_plan}"

        def map_plan(
            plan_number: str,
            plan_output: Path,
            *,
            include_post_maps: bool,
        ) -> Dict[str, List[Path]]:
            project_name = getattr(ras_obj, "project_name", "")
            plan_hdf = (
                Path(ras_obj.project_folder) / f"{project_name}.p{plan_number}.hdf"
            )
            last_reason = "stored map was not produced"
            last_result: Dict[str, List[Path]] = {}
            for attempt in range(1, 4):
                result = RasProcess.store_maps(
                    plan_number=plan_number,
                    output_path=plan_output,
                    profile=profile,
                    render_mode=render_mode,
                    wse=effective_wse,
                    depth=True,
                    velocity=post_velocity if include_post_maps else False,
                    froude=post_froude if include_post_maps else False,
                    shear_stress=(post_shear_stress if include_post_maps else False),
                    depth_x_velocity=(
                        post_depth_x_velocity if include_post_maps else False
                    ),
                    depth_x_velocity_sq=(
                        post_depth_x_velocity_sq if include_post_maps else False
                    ),
                    inundation_boundary=(
                        post_inundation_boundary if include_post_maps else False
                    ),
                    arrival_time=(post_arrival_time if include_post_maps else False),
                    duration=post_duration if include_post_maps else False,
                    percent_inundated=(
                        post_percent_inundated if include_post_maps else False
                    ),
                    arrival_depth=arrival_depth,
                    clear_existing=clear_existing,
                    terrain_name=selected_terrain,
                    benefit_area=None,
                    fix_georef=fix_georef,
                    ras_object=ras_obj,
                    ras_version=ras_version,
                    timeout=timeout,
                    _log_summary=False,
                )
                last_result = result

                depth_paths = [Path(path) for path in result.get("depth", [])]
                wse_paths = [Path(path) for path in result.get("wse", [])]
                if len(depth_paths) != 1:
                    last_reason = f"found {len(depth_paths)} readable Depth TIFFs"
                elif effective_wse and len(wse_paths) != 1:
                    last_reason = f"found {len(wse_paths)} readable WSE TIFFs"
                elif not RasProcess._tif_has_data(
                    depth_paths[0]
                ) and RasProcess._hdf_has_wet_maximum_depth(plan_hdf):
                    last_reason = (
                        "Depth TIFF is all NoData while the plan HDF contains wet cells"
                    )
                else:
                    return result

                if attempt < 3:
                    logger.warning(
                        "Retrying BenefitArea source maps for plan p%s "
                        "(attempt %d of 3): %s",
                        plan_number,
                        attempt + 1,
                        last_reason,
                    )

            if "all NoData" in last_reason:
                raise RuntimeError(
                    f"BenefitArea source-map generation failed for plan p{plan_number} "
                    f"after 3 attempts: {last_reason}. Confirm the selected terrain "
                    "is a registered single-TIFF terrain."
                )
            # Preserve the established exact-count validation and error text
            # below after giving transient mapper failures a chance to recover.
            return last_result

        pre_results = map_plan(
            pre_plan,
            pre_output,
            include_post_maps=False,
        )
        post_results = map_plan(
            post_plan,
            post_output,
            include_post_maps=True,
        )

        def require_one(
            result: Dict[str, List[Path]],
            key: str,
            plan: str,
        ) -> Path:
            paths = [Path(item) for item in result.get(key, [])]
            if len(paths) != 1:
                raise RuntimeError(
                    f"BenefitArea requires exactly one {key.replace('_', ' ').title()} "
                    f"GeoTIFF for plan p{plan}; found {len(paths)}. Confirm the "
                    "selected terrain is a registered single-TIFF terrain."
                )
            return paths[0]

        pre_depth_path = require_one(pre_results, "depth", pre_plan)
        post_depth_path = require_one(post_results, "depth", post_plan)
        pre_wse_path: Optional[Path] = None
        post_wse_path: Optional[Path] = None
        if effective_wse:
            # Validate every requested source map before publishing the derived
            # product so a partial WSE run cannot leave a successful-looking
            # BenefitArea raster behind.
            pre_wse_path = require_one(pre_results, "wse", pre_plan)
            post_wse_path = require_one(post_results, "wse", post_plan)
        safe_profile = profile.replace(":", " ").replace("/", "_")
        benefit_path = root_output / (
            f"Benefit Area ({safe_profile}).p{pre_plan}-to-p{post_plan}.tif"
        )

        polygon_output = config.polygon_output
        if polygon_output is True:
            polygon_output = benefit_path.with_suffix(".gpkg")
        elif polygon_output:
            polygon_output = Path(polygon_output)
            if not polygon_output.is_absolute():
                polygon_output = root_output / polygon_output

        benefit_result = RasBenefits.create_benefit_area(
            pre_depth_path,
            post_depth_path,
            terrain_path,
            benefit_path,
            flood_min_depth=config.flood_min_depth,
            benefit_min_depth=config.benefit_min_depth,
            minimum_region_pixels=config.minimum_region_pixels,
            analysis_boundary=config.analysis_boundary,
            improvement_boundary=config.improvement_boundary,
            polygon_output=polygon_output,
            polygon_simplify_tolerance=config.polygon_simplify_tolerance,
        )

        generated: Dict[str, List[Path]] = {
            key: [Path(path) for path in paths] for key, paths in post_results.items()
        }
        generated["benefit_source_pre_depth"] = [pre_depth_path]
        generated["benefit_source_post_depth"] = [post_depth_path]
        if effective_wse:
            generated["benefit_source_pre_wse"] = [pre_wse_path]
            generated["benefit_source_post_wse"] = [post_wse_path]
        generated["benefit_area"] = [benefit_result.raster_path]
        if benefit_result.polygon_path is not None:
            generated["benefit_area_polygon"] = [benefit_result.polygon_path]

        if _log_summary:
            logger.info(
                "BenefitArea stored-map workflow complete: pre=p%s; post=p%s; "
                "wse=%s; filter=%s; polygon=%s",
                pre_plan,
                post_plan,
                effective_wse,
                config.minimum_region_pixels,
                benefit_result.polygon_path is not None,
            )
        return generated

    @staticmethod
    def _set_rasmap_render_mode(render_mode, ras_obj) -> None:
        """Write ``render_mode`` to the .rasmap, including any sloping flags.

        Accepts every form the StoreMap helper accepts: a mode name,
        ``"slopingPretty:<reduce_shallow>:<depth_weighted>"``, or a dict with
        ``mode`` and optional ``reduce_shallow_to_horizontal`` and
        ``use_depth_weighted_faces`` keys.
        """
        helper_mode = normalize_store_map_render_mode(render_mode)
        base = render_mode.get("mode", "horizontal") if isinstance(render_mode, dict) else render_mode
        flags = helper_mode.split(":")[1:]
        kwargs = {}
        if flags:
            kwargs = {
                "reduce_shallow_to_horizontal": flags[0] == "true",
                "use_depth_weighted_faces": flags[1] == "true",
            }
        RasMap.set_water_surface_render_mode(
            mode=str(base).strip().split(":")[0],
            ras_object=ras_obj,
            **kwargs,
        )

    @staticmethod
    @_serialize_store_maps
    @log_call
    def store_maps(
        plan_number: str,
        output_folder: str = None,
        output_path: Union[str, Path] = None,
        profile: str = "Max",
        render_mode: str = None,
        wse: Optional[bool] = None,
        depth: Optional[bool] = None,
        velocity: Optional[bool] = None,
        froude: bool = False,
        shear_stress: bool = False,
        depth_x_velocity: bool = False,
        depth_x_velocity_sq: bool = False,
        inundation_boundary: bool = False,
        arrival_time: bool = False,
        duration: bool = False,
        percent_inundated: bool = False,
        arrival_depth: float = 0.0,
        clear_existing: bool = True,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: str = None,
        timeout: int = 600,
        _log_summary: bool = True,
        terrain_name: Optional[str] = None,
        benefit_area: Optional[BenefitAreaConfig] = None,
        *,
        performance: Optional[StoreMapPerformanceOptions] = None,
        max_workers: Any = _PERFORMANCE_UNSET,
        memory_per_worker_mb: Any = _PERFORMANCE_UNSET,
        reserve_memory_mb: Any = _PERFORMANCE_UNSET,
    ) -> Dict[str, List[Path]]:
        """
        Generate stored maps for a plan using RasStoreMapHelper.exe.

        This method:
        1. Configures stored maps in the .rasmap file
        2. Runs the packaged mapper helper and HEC-RAS mapping libraries
        3. Optionally fixes georeferencing on output TIFs

        Works on both Windows (native) and Linux (via Wine, auto-detected).

        Output Path Behavior:
            The compatible single-worker path runs ``StoreAllMaps`` in
            ``<project_folder>/<Plan ShortID>/``. The parallel path uses the
            packaged helper's headless ``StoreMap`` implementation with unique
            output bases in that same folder. When ``output_path`` is supplied,
            this method moves only files created or changed by the current call
            to the requested directory. The helper initializes terrain SRS
            state explicitly, avoiding the raw RasProcess.exe ``StoreMap``
            ``SetProjectionInfo()`` failure on multi-terrain projects.

        Args:
            plan_number: Plan number (e.g., "01", "06")
            output_folder: Output folder name used in .rasmap StoredFilename
                paths (default: plan name from rasmap). This does NOT control
                where the HEC-RAS mapping command writes files — see output_path.
            output_path: Custom output directory for generated rasters (str
                or Path). If provided, ``StoreAllMaps`` runs to the default
                Plan ShortID folder, then files are moved to this directory.
                Accepts relative or absolute paths — relative paths are
                resolved against the project folder. If None (default),
                files remain in ``<project_folder>/<Plan ShortID>/``.
            profile: Profile to map - "Max", "Min", or specific timestamp string
            render_mode: Water surface rendering mode to set before generating
                maps. Options: "horizontal", "sloping", "slopingPretty".
                For slopingPretty, flags can be given as
                "slopingPretty:<reduce_shallow>:<depth_weighted>" (for example
                "slopingPretty:true:true" for depth-weighted faces) or as a dict
                with ``mode``, ``reduce_shallow_to_horizontal`` and
                ``use_depth_weighted_faces``. The flags are written to the
                .rasmap. If None (default), uses whatever mode is already in
                the .rasmap.
            wse: Generate Water Surface Elevation map. Defaults to True for
                ordinary stored-map generation and False for BenefitArea unless
                ``BenefitAreaConfig.include_wse`` is True.
            depth: Generate Depth map (default: True). BenefitArea always
                requires Depth and rejects False.
            velocity: Generate Velocity map. Defaults to True for ordinary
                stored-map generation and False for BenefitArea.
            froude: Generate Froude number map (default: False)
            shear_stress: Generate Shear Stress map (default: False)
            depth_x_velocity: Generate D*V hazard map (default: False)
            depth_x_velocity_sq: Generate D*V² impact map (default: False)
            inundation_boundary: Generate RAS Mapper's native Inundation Boundary
                stored polygon at the zero-depth contour (default: False).
                Uses MapType="depth", OutputMode="Stored Polygon Specified Depth"
                and ContourPolygonValue=0, not a raster polygonization step.
                Returned under ``inundation_boundary`` as SHP paths; companion
                SHX/DBF/PRJ files are moved with them when output_path is given.
                Missing, empty or incomplete boundaries are omitted with a warning.
                Boundary-only calls can request ``native_polygon_serial=True``
                in ``performance`` to verify the native serial polygon loop.
                This is separate from CPU affinity and does not assert parity.
            arrival_time: Generate flood Arrival Time map in hours (default: False).
                Whole-simulation product; ignores the ``profile`` argument.
            duration: Generate inundation Duration map in hours (default: False).
                Whole-simulation product; ignores the ``profile`` argument.
            percent_inundated: Generate Percent Time Inundated map (default: False).
                Whole-simulation product; ignores the ``profile`` argument.
            arrival_depth: Wet/dry depth threshold (model vertical units) for
                arrival_time / duration / percent_inundated maps (default: 0.0).
                Appears in output filenames, e.g. "Arrival Time (0.1ft hrs)".
            terrain_name: Registered RAS Mapper terrain to select exclusively
                while generating maps. BenefitArea requires this terrain to
                resolve to the single GeoTIFF in its configuration.
            benefit_area: Optional BenefitArea configuration. When provided,
                ``plan_number`` is the post-project plan and the configured
                pre-project plan is mapped separately before the categorical
                BenefitArea raster is calculated.
            clear_existing: Clear existing stored maps before adding new ones (default: True)
            fix_georef: Apply georeferencing fix to output TIFs (default: True)
            ras_object (RasPrj, optional): Optional RAS object instance
            ras_version: Optional specific HEC-RAS mapping-runtime version
            timeout: Command timeout in seconds (default: 600)
            performance: Keyword-only StoreMap execution and resource policy.
                The default preserves serial StoreAllMaps behavior. Use
                ``StoreMapPerformanceOptions(max_workers=None)`` for automatic
                memory- and CPU-bounded map-level parallelism.
                An explicit ``native_job_memory_limit_mb`` requires a serial
                boundary-only native Windows request and a verified runtime.
                It caps combined helper/merge private commit, with no unbounded retry.
            max_workers: Deprecated keyword-only worker-count migration alias.
            memory_per_worker_mb: Deprecated keyword-only per-worker memory alias.
            reserve_memory_mb: Deprecated keyword-only reserved-memory alias. Do not combine them with
                ``performance``.

        Returns:
            Dict mapping map type names to lists of generated file paths.
            Paths point to ``output_path`` if specified (files are moved
            there after generation), otherwise to the default Plan ShortID
            folder.

        Raises:
            FileNotFoundError: If the mapper helper or required files are not found
            RuntimeError: If the HEC-RAS mapping command fails

        Example:
            >>> # Default output (writes to ./PlanShortID/)
            >>> results = RasProcess.store_maps(
            ...     plan_number="01",
            ...     profile="Max",
            ...     wse=True,
            ...     depth=True
            ... )

            >>> # Custom output path
            >>> results = RasProcess.store_maps(
            ...     plan_number="01",
            ...     output_path="C:/MyProject/CustomMaps",
            ...     profile="Max",
            ...     wse=True,
            ...     depth=True,
            ...     velocity=True
            ... )
            >>> print(results['wse'])
            [Path('C:/MyProject/CustomMaps/WSE (Max).Terrain.tif')]

            >>> # Automatically use safe map-level process parallelism
            >>> results = RasProcess.store_maps(
            ...     plan_number="01",
            ...     performance=StoreMapPerformanceOptions(max_workers=None),
            ... )
        """
        # HISTORY: Prior to 2026-03-24, this used RasProcess.exe StoreAllMaps
        # which ignores RenderMode in HEC-RAS 6.x. Now uses RasStoreMapHelper.exe
        # which sets SharedData render mode via .NET reflection before executing
        # StoreAllMapsCommand, producing pixel-perfect output.

        performance_options, performance_was_explicit = (
            _coerce_store_map_performance_options(
                performance,
                max_workers=max_workers,
                memory_per_worker_mb=memory_per_worker_mb,
                reserve_memory_mb=reserve_memory_mb,
            )
        )
        max_workers = performance_options.max_workers
        memory_per_worker_mb = performance_options.minimum_worker_memory_mb
        reserve_memory_mb = performance_options.reserve_memory_mb

        if benefit_area is not None:
            if not isinstance(benefit_area, BenefitAreaConfig):
                raise TypeError("benefit_area must be a BenefitAreaConfig")
            if depth is False:
                raise ValueError("Depth generation cannot be disabled for BenefitArea")
            if output_folder is not None:
                raise ValueError(
                    "output_folder is not supported for BenefitArea because two plans "
                    "are mapped separately; use output_path for the comparison root"
                )
            if (
                performance_was_explicit
                and performance_options != StoreMapPerformanceOptions()
            ):
                raise ValueError(
                    "Non-default StoreMap performance options are not supported "
                    "for BenefitArea mapping"
                )

            effective_wse = benefit_area.include_wse if wse is None else bool(wse)
            return RasProcess.store_benefit_area(
                post_plan_number=plan_number,
                config=benefit_area,
                output_path=output_path,
                profile=profile,
                render_mode=render_mode,
                terrain_name=terrain_name,
                include_wse=effective_wse,
                post_depth=True,
                post_velocity=False if velocity is None else bool(velocity),
                post_froude=froude,
                post_shear_stress=shear_stress,
                post_depth_x_velocity=depth_x_velocity,
                post_depth_x_velocity_sq=depth_x_velocity_sq,
                post_inundation_boundary=inundation_boundary,
                post_arrival_time=arrival_time,
                post_duration=duration,
                post_percent_inundated=percent_inundated,
                arrival_depth=arrival_depth,
                clear_existing=clear_existing,
                fix_georef=fix_georef,
                ras_object=ras_object,
                ras_version=ras_version,
                timeout=timeout,
                _log_summary=_log_summary,
            )

        # RasMapperLib's stored-map commands are not reliable when multiple
        # Wine-hosted CLR helpers execute concurrently.  The helper launcher
        # also constrains each child to one CPU, which removes a second Wine
        # scheduling failure mode observed even for a single helper.  Preserve
        # process parallelism on native Windows, but make Wine explicitly and
        # predictably serial until that runtime is qualified for concurrency.
        wine_serial_runtime = _is_wine_helper_runtime()
        if wine_serial_runtime and max_workers != 1:
            warnings.warn(
                "Stored-map processing under Wine is serialized because "
                "concurrent RasMapperLib helper processes are not qualified; "
                "the requested max_workers setting has been capped at 1.",
                RuntimeWarning,
                stacklevel=2,
            )
            logger.warning(
                "Capping Wine stored-map processing from max_workers=%s to 1",
                "auto" if max_workers is None else max_workers,
            )
            performance_options = replace(performance_options, max_workers=1)
            max_workers = 1
        if wine_serial_runtime and performance_was_explicit:
            logger.info(
                "Wine aggregate StoreAllMaps does not use the independent-helper "
                "memory admission model"
            )

        # Preserve the long-standing ordinary StoreMaps defaults while allowing
        # BenefitArea to use a cheaper Depth-only default above.
        wse = True if wse is None else bool(wse)
        depth = True if depth is None else bool(depth)
        velocity = True if velocity is None else bool(velocity)

        serial_polygon = performance_options.native_polygon_serial
        if serial_polygon:
            if not inundation_boundary or any((wse, depth, velocity, froude,
                    shear_stress, depth_x_velocity, depth_x_velocity_sq,
                    arrival_time, duration, percent_inundated)):
                raise ValueError(
                    "native_polygon_serial requires an inundation-boundary-only "
                    "request; disable all raster and whole-simulation products"
                )
            if max_workers != 1:
                raise ValueError("native_polygon_serial requires max_workers=1")
            if wine_serial_runtime:
                raise ValueError("native_polygon_serial is not qualified under Wine")
        _validate_native_job_cap_route(performance_options, ("inundation_boundary",),
                                       wine_runtime=wine_serial_runtime)

        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        serial_polygon_terrain = None
        if serial_polygon:
            layers = RasMap.list_terrain_layers(ras_obj.project_folder, ras_object=ras_obj)
            selected = layers if terrain_name is None else layers.loc[layers["name"] == terrain_name]
            if len(selected) != 1:
                raise ValueError("native_polygon_serial requires exactly one selected registered terrain")
            serial_polygon_terrain = Path(selected.iloc[0]["resolved_path"]).resolve(strict=True)

        # Locate HEC-RAS directory
        hecras_dir = Path(str(ras_obj.ras_exe_path)).parent
        if not hecras_dir.exists():
            raise FileNotFoundError(f"HEC-RAS directory not found: {hecras_dir}")

        # Get paths
        plan_num = RasUtils.normalize_ras_number(plan_number)
        rasmap_path = RasMap.get_rasmap_path(ras_obj)
        if rasmap_path is None:
            raise FileNotFoundError("No .rasmap file found in project folder")

        plan_hdf = f"{ras_obj.project_name}.p{plan_num}.hdf"
        plan_hdf_path = ras_obj.project_folder / plan_hdf

        if not plan_hdf_path.exists():
            raise FileNotFoundError(f"Plan HDF not found: {plan_hdf_path}")

        serial_steady_profiles = None
        if serial_polygon:
            from .hdf.HdfResultsPlan import HdfResultsPlan
            if HdfResultsPlan.is_steady_plan(plan_hdf_path):
                serial_steady_profiles = HdfResultsPlan.get_steady_profile_names(plan_hdf_path)
                if serial_steady_profiles.count(profile) != 1:
                    raise ValueError("Serial steady boundaries require an exact, unambiguous stored profile name")

        job_cap_preflight = None
        if performance_options.native_job_memory_limit_mb is not None:
            from ._native_helper import validate_native_job_memory_runtime
            cap_runtime = validate_native_job_memory_runtime(hecras_dir)
            job_cap_preflight = _preflight_native_job_cap(performance_options.native_job_memory_limit_mb)
            job_cap_preflight = dict(job_cap_preflight, native_runtime=cap_runtime)
            logger.debug("Native boundary job-cap preflight: %s", json.dumps(job_cap_preflight))

        # RasProcess.exe uses the Plan ShortID from HDF to determine output folder name
        # This is the authoritative source - rasmap Layer Name should match but isn't used by RasProcess
        plan_short_id = RasProcess._get_plan_short_id(plan_hdf_path)

        # Get the output folder from rasmap Layer Name (should match Plan ShortID)
        tree = ET.parse(_windows_extended_length_path(rasmap_path))
        root = tree.getroot()
        output_folder_from_rasmap = None
        plan_basename = Path(plan_hdf).name.lower()
        for layer in root.findall(".//Results/Layer"):
            filename = layer.get("Filename", "")
            if Path(filename).name.lower() == plan_basename:
                output_folder_from_rasmap = layer.get("Name")
                break

        # Determine output folder - priority: Plan ShortID > rasmap Layer Name > user-provided > default
        if plan_short_id:
            actual_output_folder = plan_short_id
        elif output_folder_from_rasmap:
            actual_output_folder = output_folder_from_rasmap
        elif output_folder:
            actual_output_folder = output_folder
        else:
            actual_output_folder = f"Plan_{plan_num}"

        # Use actual output folder for the StoredFilename paths in rasmap
        if output_folder is None:
            output_folder = actual_output_folder

        output_dir = ras_obj.project_folder / actual_output_folder
        os.makedirs(_windows_extended_length_path(output_dir), exist_ok=True)

        logger.debug(f"Plan ShortID from HDF: {plan_short_id}")
        logger.debug(f"Output folder from rasmap: {output_folder_from_rasmap}")
        logger.debug(f"Actual output directory: {output_dir}")

        # Determine profile index
        if serial_steady_profiles is not None:
            profile_index = serial_steady_profiles.index(profile)
            profile_name = profile
        elif profile.upper() in ("MAX", "MIN"):
            profile_index = 2147483647 if profile.upper() == "MAX" else -2147483648
            profile_name = profile.title()  # "Max" or "Min"
        else:
            # Specific timestamp - need to find index
            timestamps = RasProcess.get_plan_timestamps(plan_num, ras_obj)
            try:
                profile_index = timestamps.index(profile)
                profile_name = profile
            except ValueError:
                if serial_polygon:
                    raise ValueError(f"Serial boundary timestamp is not a stored profile: {profile!r}") from None
                logger.warning(
                    f"Timestamp '{profile}' not found. Available: {timestamps[:5]}..."
                )
                profile_index = 2147483647
                profile_name = "Max"

        # Backup rasmap
        rasmap_backup = rasmap_path.with_name(
            f"{rasmap_path.name}.{os.getpid()}.{uuid.uuid4().hex}.bak"
        )
        shutil.copy2(
            _windows_extended_length_path(rasmap_path),
            _windows_extended_length_path(rasmap_backup),
        )

        try:
            if terrain_name is not None:
                RasProcess._select_terrain_for_mapping(
                    rasmap_path,
                    terrain_name,
                    ras_object=ras_obj,
                )

            # Set render mode if requested (before modifying stored maps)
            if render_mode is not None:
                RasProcess._set_rasmap_render_mode(render_mode, ras_obj)
                logger.debug(f"Set render mode to '{render_mode}' before StoreAllMaps")

            # Clear existing stored maps if requested
            if clear_existing:
                RasProcess._remove_stored_maps_from_rasmap(rasmap_path, plan_hdf)

            # Build list of maps to generate
            maps_to_add = []
            if wse:
                maps_to_add.append(("elevation", "wse"))
            if depth:
                maps_to_add.append(("depth", "depth"))
            if velocity:
                maps_to_add.append(("velocity", "velocity"))
            if froude:
                maps_to_add.append(("froude", "froude"))
            if shear_stress:
                maps_to_add.append(("Shear", "shear_stress"))
            if depth_x_velocity:
                maps_to_add.append(("depth and velocity", "depth_x_velocity"))
            if depth_x_velocity_sq:
                maps_to_add.append(
                    ("depth and velocity squared", "depth_x_velocity_sq")
                )

            # Whole-simulation map types: always Max profile, labeled by the
            # ArrivalDepth threshold (e.g. "Arrival Time (0.1ft hrs)") rather
            # than the profile name. XML names come from MAP_TYPES — the
            # single source of truth for RasMapperLib name strings.
            adr_flags = {
                "arrival_time": arrival_time,
                "duration": duration,
                "percent_inundated": percent_inundated,
            }
            adr_maps_to_add = [
                (RasProcess.MAP_TYPES[key][0], key)
                for key, enabled in adr_flags.items()
                if enabled
            ]

            # Add stored maps to rasmap
            for map_type, _ in maps_to_add:
                RasProcess._add_stored_map_to_rasmap(
                    rasmap_path,
                    plan_hdf,
                    map_type,
                    profile_name,
                    output_folder,
                    profile_index,
                )

            for map_type, _ in adr_maps_to_add:
                RasProcess._add_stored_map_to_rasmap(
                    rasmap_path,
                    plan_hdf,
                    map_type,
                    "Max",
                    output_folder,
                    2147483647,
                    extra_attrs={"ArrivalDepth": str(arrival_depth)},
                )

            # Add inundation boundary if requested (shapefile polygon output)
            if inundation_boundary:
                configured = RasProcess._add_stored_map_to_rasmap(
                    rasmap_path,
                    plan_hdf,
                    "depth",
                    profile_name,
                    output_folder,
                    profile_index,
                    output_mode="Stored Polygon Specified Depth",
                    extra_attrs={"ContourPolygonValue": "0"},
                    display_name="Inundation Boundary",
                )
                if not configured:
                    raise RuntimeError("Could not configure native inundation boundary")

            # Resolve output_path to absolute if provided
            resolved_output_path = None
            if output_path is not None:
                resolved_output_path = Path(output_path)
                if not resolved_output_path.is_absolute():
                    resolved_output_path = RasUtils.safe_resolve(
                        ras_obj.project_folder / resolved_output_path
                    )
                os.makedirs(
                    _windows_extended_length_path(resolved_output_path),
                    exist_ok=True,
                )

            # Snapshot pre-existing files in output_dir so we only move files
            # that were created or changed by this StoreAllMaps call when
            # output_path is specified. This preserves unrelated benchmark or
            # manually curated files while still relocating regenerated rasters
            # that overwrite the same filenames on reruns.
            pre_existing_files = {}
            if os.path.isdir(_windows_extended_length_path(output_dir)):
                for item in _iterdir_paths(output_dir):
                    try:
                        stat = os.stat(_windows_extended_length_path(item))
                    except FileNotFoundError:
                        continue
                    pre_existing_files[item.name] = (
                        stat.st_mtime_ns,
                        stat.st_size,
                    )

            # Use RasStoreMapHelper.exe instead of RasProcess.exe.
            # RasStoreMapHelper sets SharedData render mode via .NET reflection
            # before calling StoreAllMapsCommand.Execute(), fixing the 6.x bug
            # where RasProcess.exe ignores the RenderMode from the .rasmap.

            current_mode = render_mode
            if current_mode is None:
                current_mode = RasMap.get_water_surface_render_mode(
                    ras_object=ras_obj,
                )

            helper_mode = normalize_store_map_render_mode(current_mode)

            effective_ras_version = ras_version or getattr(
                ras_obj,
                "ras_version",
                None,
            )

            parallel_requested = max_workers is None or max_workers > 1
            unsupported_parallel_features = []
            if adr_maps_to_add:
                unsupported_parallel_features.append("arrival/duration products")
            if inundation_boundary:
                unsupported_parallel_features.append("inundation boundary")
            if terrain_name is not None:
                unsupported_parallel_features.append("explicit terrain selection")
            unsupported_map_types = [
                map_type
                for map_type, _ in maps_to_add
                if map_type not in _STORE_MAP_HELPER_TYPES
            ]
            if unsupported_map_types:
                unsupported_parallel_features.append(
                    "map types " + ", ".join(unsupported_map_types)
                )

            if parallel_requested and unsupported_parallel_features:
                if max_workers is None:
                    logger.info(
                        "StoreMap auto parallelism selected the ordered serial path "
                        "because this request includes: %s",
                        ", ".join(unsupported_parallel_features),
                    )
                    parallel_requested = False
                else:
                    raise ValueError(
                        "StoreMap process parallelism is unavailable for: "
                        + ", ".join(unsupported_parallel_features)
                        + ". Use max_workers=1 or remove the incompatible products."
                    )

            worker_count = 1
            resource_estimate = None
            # This terrain-sized estimate describes each independent StoreMap
            # helper.  Wine uses the aggregate StoreAllMaps command, so applying
            # that parallel-helper model to its serial path creates false
            # admission failures on otherwise qualified hosts.
            if performance_was_explicit and not wine_serial_runtime:
                resource_map_types = [map_key for _, map_key in maps_to_add]
                resource_map_types.extend(
                    map_key for _, map_key in adr_maps_to_add
                )
                if inundation_boundary:
                    resource_map_types.append("inundation_boundary")
                resource_estimate = RasProcess.estimate_store_map_resources(
                    plan_num,
                    map_types=resource_map_types,
                    terrain_name=terrain_name,
                    performance=performance_options,
                    ras_object=ras_obj,
                )
                if job_cap_preflight is not None:
                    resource_estimate = replace(resource_estimate, native_job_preflight=job_cap_preflight)
                    logger.debug("Native boundary job-cap admission plan: %s",
                                 json.dumps(resource_estimate.to_dict(), default=str))

            if parallel_requested and len(maps_to_add) > 1:
                if resource_estimate is None:
                    raise RuntimeError(
                        "StoreMap parallelism requires a resource estimate"
                    )
                worker_count = resource_estimate.selected_workers
                logger.debug(
                    "StoreMap worker selection: requested=%s; selected=%d; "
                    "jobs=%d; memory_floor_mb=%d; estimated_memory_mb=%d; "
                    "reserve_memory_mb=%d; memory_limit=%d; policy=%s",
                    "auto" if max_workers is None else max_workers,
                    worker_count,
                    len(maps_to_add),
                    memory_per_worker_mb,
                    resource_estimate.estimated_worker_private_mb,
                    resource_estimate.effective_reserve_mb,
                    resource_estimate.memory_limit,
                    performance_options.memory_policy,
                )

            with RasProcess._mapper_compatible_result_hdf(
                plan_hdf_path,
                effective_ras_version,
            ) as mapper_hdf_path:
                if worker_count > 1:
                    logger.info(
                        "Generating %d stored-map types with %d helper processes",
                        len(maps_to_add),
                        worker_count,
                    )
                    safe_profile = profile_name.replace(":", " ").replace("/", "_")
                    jobs = []
                    for map_type, map_key in maps_to_add:
                        display_name = RasProcess.MAP_TYPES[map_key][1]
                        jobs.append(
                            (
                                map_key,
                                _STORE_MAP_HELPER_TYPES[map_type],
                                output_dir / f"{display_name} ({safe_profile})",
                            )
                        )

                    def run_job(map_key, helper_map_type, output_base):
                        return run_store_map_helper(
                            hecras_dir=hecras_dir,
                            render_mode=helper_mode,
                            map_type=helper_map_type,
                            result_hdf_path=mapper_hdf_path,
                            profile_name=profile_name,
                            output_base_path=output_base,
                            timeout=timeout,
                            working_dir=ras_obj.project_folder,
                            gdal_num_threads=(
                                performance_options.gdal_num_threads_per_helper
                            ),
                            gdal_cachemax_mb=performance_options.gdal_cachemax_mb,
                            native_cpu_limit=performance_options.native_cpu_limit,
                        )

                    helper_results = _run_memory_admitted_store_map_jobs(
                        jobs=jobs,
                        worker_count=worker_count,
                        performance=performance_options,
                        estimate=resource_estimate,
                        runner=run_job,
                    )

                    failures = []
                    for map_key, result in helper_results.items():
                        logger.debug(
                            "StoreMap %s stdout: %s",
                            map_key,
                            result.stdout,
                        )
                        if result.stderr:
                            stderr_lines = result.stderr.splitlines()
                            stderr_preview = (
                                stderr_lines[0] if stderr_lines else result.stderr[:200]
                            )
                            logger.warning(
                                "StoreMap %s reported stderr: %s",
                                map_key,
                                stderr_preview,
                            )
                            logger.debug(
                                "StoreMap %s full stderr: %s",
                                map_key,
                                result.stderr,
                            )
                        if result.returncode != 0:
                            stderr_detail = next(
                                (
                                    line.strip()
                                    for line in result.stderr.splitlines()
                                    if line.strip()
                                ),
                                "",
                            )
                            failures.append(
                                (
                                    map_key,
                                    result.returncode,
                                    stderr_detail[:500],
                                )
                            )

                    if failures:
                        failure_text = "; ".join(
                            f"{map_key} exit {returncode}"
                            + (f": {detail}" if detail else "")
                            for map_key, returncode, detail in failures
                        )
                        raise RuntimeError(
                            f"Parallel StoreMap failed for plan {plan_num}: "
                            f"{failure_text}"
                        )
                else:
                    if resource_estimate is not None:
                        _wait_for_store_map_admission(
                            resource_estimate,
                            performance_options,
                        )
                    logger.debug(
                        "Running StoreAllMaps for plan %s (mode=%s)",
                        plan_num,
                        helper_mode,
                    )
                    if serial_polygon:
                        safe_profile = profile_name.replace(":", " ").replace("/", "_")
                        result = run_store_map_helper(
                            hecras_dir=hecras_dir,
                            render_mode=helper_mode,
                            map_type="ProfileMap:depth",
                            result_hdf_path=mapper_hdf_path,
                            profile_name=profile_name,
                            output_base_path=output_dir / f"Inundation Boundary ({safe_profile})",
                            terrain_hdf_path=serial_polygon_terrain,
                            native_polygon_serial=True,
                            timeout=timeout,
                            working_dir=ras_obj.project_folder,
                            gdal_num_threads=performance_options.gdal_num_threads_per_helper,
                            gdal_cachemax_mb=performance_options.gdal_cachemax_mb,
                            native_cpu_limit=performance_options.native_cpu_limit,
                            **({"native_job_memory_limit_mb": performance_options.native_job_memory_limit_mb}
                               if performance_options.native_job_memory_limit_mb is not None else {}),
                        )
                        if result.returncode == 0 and "NATIVE_POLYGON_SERIAL_EFFECTIVE=True" not in result.stdout.splitlines():
                            raise RuntimeError("Native helper did not verify serial polygon execution")
                        if (result.returncode == 0 and performance_options.native_job_memory_limit_mb is not None
                                and f"NATIVE_JOB_MEMORY_LIMIT_EFFECTIVE_MIB={performance_options.native_job_memory_limit_mb}"
                                not in result.stdout.splitlines()):
                            raise RuntimeError("Native helper did not verify the requested job memory limit")
                    else:
                        result = run_store_all_maps_helper(
                            hecras_dir=hecras_dir,
                            render_mode=helper_mode,
                            rasmap_path=rasmap_path,
                            result_hdf_path=mapper_hdf_path,
                            timeout=timeout,
                            working_dir=ras_obj.project_folder,
                            gdal_num_threads=(
                                performance_options.gdal_num_threads_per_helper
                            ),
                            gdal_cachemax_mb=performance_options.gdal_cachemax_mb,
                            native_cpu_limit=performance_options.native_cpu_limit,
                        )

                    operation = "StoreMap polygon" if serial_polygon else "StoreAllMaps"
                    logger.debug("%s stdout: %s", operation, result.stdout)
                    if result.stderr:
                        stderr_lines = result.stderr.splitlines()
                        stderr_preview = (
                            stderr_lines[0] if stderr_lines else result.stderr[:200]
                        )
                        logger.warning(
                            "%s reported stderr: %s", operation,
                            stderr_preview,
                        )
                        logger.debug("%s full stderr: %s", operation, result.stderr)
                    if result.returncode != 0:
                        stderr_detail = next(
                            (
                                line.strip()
                                for line in result.stderr.splitlines()
                                if line.strip()
                            ),
                            "",
                        )
                        detail_suffix = (
                            f": {stderr_detail[:500]}" if stderr_detail else ""
                        )
                        raise RuntimeError(
                            f"{operation} failed for plan "
                            f"{plan_num} (exit code {result.returncode})"
                            f"{detail_suffix}"
                        )

                    for line in result.stdout.splitlines():
                        if "Maps generated" in line:
                            logger.debug(line.strip())

            # Identify this invocation's outputs before looking up requested
            # map names.  Filtering every return value through this set keeps
            # an old TIFF from being reported as fresh output when the helper
            # succeeds without producing a requested map.
            fresh_source_files = []
            for item in _iterdir_paths(output_dir):
                try:
                    stat = os.stat(_windows_extended_length_path(item))
                except FileNotFoundError:
                    continue
                if not os.path.isfile(_windows_extended_length_path(item)):
                    continue
                previous_signature = pre_existing_files.get(item.name)
                current_signature = (stat.st_mtime_ns, stat.st_size)
                if previous_signature != current_signature:
                    fresh_source_files.append(item)

            search_dir = output_dir
            produced_paths = list(fresh_source_files)

            # If output_path was requested, move files from default dir to output_path
            if resolved_output_path is not None and os.path.normcase(
                os.path.abspath(resolved_output_path)
            ) != os.path.normcase(os.path.abspath(output_dir)):
                logger.debug(
                    "Moving generated files from %s to %s",
                    output_dir,
                    resolved_output_path,
                )
                moved_count = 0
                moved_paths = []
                # Move files that were created or modified by this call.
                for item in fresh_source_files:
                    # PostProcessing.hdf is RasMapperLib's derived-map cache
                    # (can exceed the plan HDF in size): leave it beside the
                    # plan so reruns reuse it instead of paying a potentially
                    # cross-volume move of a multi-GB scratch file.
                    if item.name == "PostProcessing.hdf":
                        continue
                    dest = resolved_output_path / item.name
                    dest_move_path = _windows_extended_length_path(dest)
                    if os.path.exists(dest_move_path):
                        os.remove(dest_move_path)
                    shutil.move(
                        _windows_extended_length_path(item),
                        dest_move_path,
                    )
                    moved_paths.append(dest)
                    moved_count += 1
                logger.debug(
                    "Moved %d generated file(s) to %s",
                    moved_count,
                    resolved_output_path,
                )

                search_dir = resolved_output_path
                produced_paths = moved_paths

            def fresh_glob(pattern):
                """Return matching files only when produced by this call."""
                produced_keys = {
                    os.path.normcase(os.path.abspath(path)) for path in produced_paths
                }
                return [
                    path
                    for path in _glob_paths(search_dir, pattern)
                    if os.path.normcase(os.path.abspath(path)) in produced_keys
                ]

            # Find generated files in the appropriate directory
            generated_files = {}
            for map_type, map_key in maps_to_add:
                for key, (xml_name, display_name, _) in RasProcess.MAP_TYPES.items():
                    if xml_name == map_type:
                        display_name_used = display_name
                        break
                else:
                    display_name_used = map_type.title()

                safe_profile = profile_name.replace(":", " ").replace("/", "_")
                pattern = f"{display_name_used} ({safe_profile})*.tif"
                tif_files = fresh_glob(pattern)

                if not tif_files:
                    pattern_alt = (
                        f"{display_name_used.replace(' ', '_')} ({safe_profile})*.tif"
                    )
                    tif_files = fresh_glob(pattern_alt)

                if tif_files:
                    generated_files[map_key] = tif_files
                    logger.debug("Generated %d %s TIF(s)", len(tif_files), map_key)
                else:
                    logger.debug(
                        f"No TIF files found for {map_key} with pattern: {pattern}"
                    )

            # Whole-simulation types label outputs by threshold, not profile
            # (e.g. "Arrival Time (0.1ft hrs).Terrain.tile.tif") — glob by
            # display-name prefix, restricted to files produced by this run so
            # a rerun at a different arrival_depth never collects the previous
            # threshold's rasters.
            for map_type, map_key in adr_maps_to_add:
                display_name_used = RasProcess.MAP_TYPES[map_key][1]

                pattern = f"{display_name_used} (*.tif"
                tif_files = fresh_glob(pattern)
                if tif_files:
                    generated_files[map_key] = tif_files
                    logger.info(f"Generated {len(tif_files)} {map_key} TIF(s)")
                else:
                    logger.debug(
                        f"No TIF files found for {map_key} with pattern: {pattern}"
                    )

            # Collect inundation boundary shapefile if requested
            if inundation_boundary:
                safe_profile = profile_name.replace(":", " ").replace("/", "_")
                # Native RAS Mapper inserts the contour value INSIDE the
                # parentheses: "Inundation Boundary (Max Value_0).shp".
                # Match the entire profile to avoid accepting a prefix match.
                boundary_pattern = re.compile(
                    r"Inundation[ _]Boundary \("
                    + re.escape(safe_profile)
                    + r"(?: Value_0(?:\.0+)?)?\)\.shp$",
                    re.IGNORECASE,
                )
                fresh_keys = {
                    os.path.normcase(os.path.abspath(path)) for path in produced_paths
                }
                shp_files = [
                    path for path in produced_paths
                    if boundary_pattern.fullmatch(path.name)
                    and all(
                        os.path.normcase(os.path.abspath(path.with_suffix(ext))) in fresh_keys
                        for ext in (".shp", ".shx", ".dbf")
                    )
                    and RasProcess._stored_boundary_has_features(path)
                ]
                if shp_files:
                    generated_files["inundation_boundary"] = shp_files
                    logger.debug(
                        "Generated %d inundation boundary shapefile(s)",
                        len(shp_files),
                    )
                else:
                    logger.warning(
                        "No fresh nonempty native inundation boundary SHP/SHX/DBF "
                        "product for plan %s, profile %r; inspect the mapping "
                        "output in %s",
                        plan_num, profile_name, search_dir,
                    )

            # Fix georeferencing if requested
            if fix_georef and generated_files:
                proj_info = RasProcess._get_projection_info(rasmap_path)
                terrain_paths = proj_info.terrain_paths
                if not terrain_paths and proj_info.terrain_path is not None:
                    terrain_paths = (proj_info.terrain_path,)
                if terrain_paths:
                    if proj_info.prj_path is None:
                        logger.debug(
                            "Projection file referenced by %s was not found; "
                            "using terrain CRS for georef fix instead.",
                            rasmap_path.name,
                        )
                    for tif_list in generated_files.values():
                        for tif_path in tif_list:
                            if Path(tif_path).suffix.lower() not in {".tif", ".tiff"}:
                                continue
                            terrain_path = RasProcess._terrain_for_stored_map(
                                tif_path,
                                terrain_paths,
                            )
                            if terrain_path is None:
                                logger.warning(
                                    "Could not match stored-map TIFF to one of %d "
                                    "terrain rasters; georeferencing was not changed: %s",
                                    len(terrain_paths),
                                    tif_path,
                                )
                                continue
                            RasProcess._fix_georeferencing(
                                tif_path,
                                proj_info.prj_path,
                                terrain_path,
                            )
                else:
                    logger.warning("Could not find terrain for georef fix")
                RasProcess._drop_unreadable_tifs(generated_files)

            generated_file_count = sum(len(paths) for paths in generated_files.values())
            if _log_summary:
                operation_name = (
                    "Parallel StoreMap" if worker_count > 1 else "StoreAllMaps"
                )
                logger.info(
                    "%s complete: plan=%s; mode=%s; map_types=%d; files=%d",
                    operation_name,
                    plan_num,
                    helper_mode,
                    len(generated_files),
                    generated_file_count,
                )
            return generated_files

        finally:
            # Restore rasmap backup
            rasmap_backup_path = _windows_extended_length_path(rasmap_backup)
            if os.path.exists(rasmap_backup_path):
                shutil.copy2(
                    rasmap_backup_path,
                    _windows_extended_length_path(rasmap_path),
                )
                os.remove(rasmap_backup_path)

    @staticmethod
    def _resolve_steady_profile_selectors(
        profile_names: Sequence[str],
        profiles: Optional[
            Union[str, int, Sequence[Union[str, int]]]
        ] = None,
    ) -> List[Tuple[int, str]]:
        """Resolve exact steady profile names/indexes without fallback."""
        available = [str(name) for name in profile_names]
        if not available:
            raise ValueError("Steady result HDF contains no profiles")

        if profiles is None:
            requested: List[Union[str, int]] = list(range(len(available)))
        elif isinstance(profiles, bool):
            raise ValueError("Boolean values are not valid steady profile indexes")
        elif isinstance(profiles, (str, int, np.integer)):
            requested = [profiles]
        else:
            requested = list(profiles)
        if not requested:
            raise ValueError("At least one steady profile must be selected")

        resolved: List[Tuple[int, str]] = []
        seen_indexes = set()
        for selector in requested:
            if isinstance(selector, bool):
                raise ValueError(
                    "Boolean values are not valid steady profile indexes"
                )
            if isinstance(selector, (int, np.integer)):
                selector = int(selector)
                if selector < 0 or selector >= len(available):
                    raise ValueError(
                        f"Steady profile index {selector} is out of range for "
                        f"{len(available)} profiles"
                    )
                index = selector
            elif isinstance(selector, str):
                matches = [
                    index
                    for index, name in enumerate(available)
                    if name == selector
                ]
                if not matches:
                    raise ValueError(
                        f"Steady profile {selector!r} was not found. "
                        f"Available profiles: {available}"
                    )
                if len(matches) > 1:
                    raise ValueError(
                        f"Steady profile name {selector!r} is ambiguous at "
                        f"indexes {matches}; select by zero-based index"
                    )
                index = matches[0]
            else:
                raise TypeError(
                    "Steady profile selectors must be exact names or "
                    f"zero-based integer indexes, got {type(selector).__name__}"
                )
            if index in seen_indexes:
                raise ValueError(
                    f"Steady profile {available[index]!r} (index {index}) "
                    "was selected more than once"
                )
            seen_indexes.add(index)
            resolved.append((index, available[index]))
        return resolved

    @staticmethod
    def _normalize_steady_map_types(
        map_types: Union[str, Sequence[str]],
    ) -> List[str]:
        """Normalize and validate profile-dependent stored-map products."""
        supported = {
            "wse",
            "depth",
            "velocity",
            "froude",
            "shear_stress",
            "depth_x_velocity",
            "depth_x_velocity_sq",
            "flow",
        }
        raw_values = [map_types] if isinstance(map_types, str) else list(map_types)
        normalized = [
            str(value).strip().casefold().replace(" ", "_")
            for value in raw_values
        ]
        if not normalized or any(not value for value in normalized):
            raise ValueError("At least one steady stored-map product is required")
        unknown = sorted(set(normalized) - supported)
        if unknown:
            raise ValueError(
                "Unsupported steady stored-map products: " + ", ".join(unknown)
            )
        if len(set(normalized)) != len(normalized):
            raise ValueError("Steady stored-map products contain duplicates")
        return normalized

    @staticmethod
    @_serialize_store_maps
    @log_call
    def store_maps_at_steady_profiles(
        plan_number: str,
        profiles: Optional[
            Union[str, int, Sequence[Union[str, int]]]
        ] = None,
        output_path: Union[str, Path] = None,
        map_types: Union[str, Sequence[str]] = ("depth",),
        render_mode: str = None,
        clear_existing: bool = True,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: str = None,
        timeout: int = 1800,
        *,
        terrain_name: Optional[str] = None,
        inundation_boundary: bool = True,
        raise_on_missing: bool = True,
        performance: Optional[StoreMapPerformanceOptions] = None,
    ) -> pd.DataFrame:
        """Generate all selected steady-profile maps with one helper launch.

        Profiles are resolved from the result HDF in exact HDF order. ``None``
        selects every profile; exact names and zero-based indexes may be mixed
        in a sequence. The request order is preserved and no selector falls
        back to ``Max``.

        Every profile/product layer is configured in one ``.rasmap`` XML
        transaction, then aggregate ``StoreAllMaps`` is invoked exactly once.
        By default, one inundation boundary is also generated for the final
        selected profile. This means the highest profile for ras2fim's
        ascending ladders, but no hydraulic ordering is inferred here.

        Args:
            plan_number: Steady plan number.
            profiles: ``None``, an exact profile name, zero-based index, or a
                sequence mixing names and indexes.
            output_path: Optional destination for all newly generated files.
            map_types: Profile-dependent product key(s). Defaults to Depth.
            render_mode: Optional water-surface render-mode override.
            clear_existing: Remove existing stored-map layers for this plan in
                the temporary configuration.
            fix_georef: Apply the existing terrain georeferencing repair to
                generated TIFF tiles.
            ras_object (RasPrj, optional): Optional initialized project object.
            ras_version: Optional installed HEC-RAS mapping-runtime version.
            timeout: Aggregate helper timeout in seconds.
            terrain_name: Optional registered RASMapper terrain to select.
            inundation_boundary: Generate one polygon for the final selected
                profile. Defaults to True. RASMapper names the polygon
                ``Inundation Boundary (<profile> Value_<depth>).shp`` (the
                specified depth is appended); both that and the configured
                ``Inundation Boundary (<profile>).shp`` name are recognized.
            raise_on_missing: When True (default), raise
                :class:`StoredMapProductsIncompleteError` if any requested
                product is missing after StoreAllMaps. Every product that was
                generated is moved to ``output_path`` and kept on disk first;
                the exception's ``frame`` carries the per-product status.
                When False, return the frame with ``status="missing"`` rows.
            performance: Per-helper GDAL threads, GDAL cache and native CPU
                controls. Aggregate steady export uses one helper; scheduler
                and memory-admission fields must retain their defaults and
                are not applied by this aggregate route. Wine helpers inherit
                one CPU and accept ``native_cpu_limit`` of 1 or None.

        Returns:
            DataFrame with one row per logical profile/product and stable
            columns registered as ``steady_profile_stored_maps`` in
            :mod:`ras_commander.schemas`. ``status`` is ``"generated"`` or
            ``"missing"``; ``primary_path`` is None for missing products.
            ``attrs["missing_product_count"]`` counts missing rows.

        Raises:
            FileNotFoundError: If required project, HDF, mapper, runtime, or
                terrain files are missing.
            ValueError: If the plan, selectors, products, or output filenames
                are invalid or ambiguous.
            RuntimeError: If StoreAllMaps fails.
            StoredMapProductsIncompleteError: If ``raise_on_missing`` is True
                and a requested product is missing from the fresh outputs
                (a ``RuntimeError`` subclass; generated outputs are preserved).
            subprocess.TimeoutExpired: If the aggregate StoreAllMaps helper
                exceeds ``timeout``.
        """
        from .hdf.HdfResultsPlan import HdfResultsPlan

        performance_options = (
            StoreMapPerformanceOptions() if performance is None else performance
        )
        if not isinstance(performance_options, StoreMapPerformanceOptions):
            raise TypeError("performance must be a StoreMapPerformanceOptions")
        if replace(
            performance_options,
            gdal_num_threads_per_helper=1,
            gdal_cachemax_mb=None,
            native_cpu_limit=None,
        ) != StoreMapPerformanceOptions():
            raise ValueError(
                "steady aggregate performance supports only GDAL threads/cache "
                "and native_cpu_limit; scheduler fields must retain defaults"
            )
        if (
            _is_wine_helper_runtime()
            and performance_options.native_cpu_limit is not None
            and performance_options.native_cpu_limit > 1
        ):
            raise ValueError(
                "Wine stored-map helpers inherit one CPU; "
                "native_cpu_limit must be 1 or None"
            )
        started = time.perf_counter()
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        plan_num = RasUtils.normalize_ras_number(plan_number)

        hecras_dir = Path(str(ras_obj.ras_exe_path)).parent
        if not hecras_dir.is_dir():
            raise FileNotFoundError(f"HEC-RAS directory not found: {hecras_dir}")
        rasmap_path = RasMap.get_rasmap_path(ras_obj)
        if rasmap_path is None or not Path(rasmap_path).is_file():
            raise FileNotFoundError("No .rasmap file found in project folder")
        rasmap_path = Path(rasmap_path)

        plan_hdf_name = f"{ras_obj.project_name}.p{plan_num}.hdf"
        plan_hdf_path = ras_obj.project_folder / plan_hdf_name
        if not plan_hdf_path.is_file():
            raise FileNotFoundError(f"Plan HDF not found: {plan_hdf_path}")
        if not HdfResultsPlan.is_steady_plan(plan_hdf_path):
            raise ValueError(
                f"Plan {plan_num} does not contain steady results: {plan_hdf_path}"
            )

        available_profiles = HdfResultsPlan.get_steady_profile_names(plan_hdf_path)
        selected_profiles = RasProcess._resolve_steady_profile_selectors(
            available_profiles,
            profiles,
        )
        selected_map_types = RasProcess._normalize_steady_map_types(map_types)

        plan_short_id = RasProcess._get_plan_short_id(plan_hdf_path)
        if not plan_short_id:
            plan_rows = ras_obj.plan_df[
                ras_obj.plan_df["plan_number"].astype(str).eq(plan_num)
            ]
            plan_short_id = (
                str(plan_rows.iloc[0].get("Short Identifier", "")).strip()
                if not plan_rows.empty
                else ""
            )
        output_folder = plan_short_id or f"Plan_{plan_num}"
        output_dir = ras_obj.project_folder / output_folder

        extra_attrs = {"Terrain": terrain_name} if terrain_name is not None else {}
        map_specs: List[Dict[str, Any]] = []
        for profile_index, profile_name in selected_profiles:
            for map_key in selected_map_types:
                xml_name, display_name, _ = RasProcess.MAP_TYPES[map_key]
                map_specs.append(
                    {
                        "map_key": map_key,
                        "map_type": xml_name,
                        "display_name": display_name,
                        "profile_index": profile_index,
                        "profile_name": profile_name,
                        "output_mode": "Stored Current Terrain",
                        "extra_attrs": dict(extra_attrs),
                    }
                )
        if inundation_boundary:
            boundary_index, boundary_name = selected_profiles[-1]
            boundary_attrs = {**extra_attrs, "ContourPolygonValue": "0"}
            map_specs.append(
                {
                    "map_key": "inundation_boundary",
                    "map_type": "depth",
                    "display_name": "Inundation Boundary",
                    "profile_index": boundary_index,
                    "profile_name": boundary_name,
                    "output_mode": "Stored Polygon Specified Depth",
                    "extra_attrs": boundary_attrs,
                }
            )

        # Fail before mutating the rasmap when two selected labels normalize to
        # the same StoredFilename.
        requested_filenames = []
        for spec in map_specs:
            requested_filenames.append(
                RasProcess._stored_map_output_filename(
                    output_folder=output_folder,
                    display_name=spec["display_name"],
                    profile_name=spec["profile_name"],
                    output_mode=spec["output_mode"],
                )
            )
        collision_keys = [name.casefold() for name in requested_filenames]
        if len(set(collision_keys)) != len(collision_keys):
            duplicates = sorted(
                {
                    name
                    for name in requested_filenames
                    if collision_keys.count(name.casefold()) > 1
                }
            )
            raise ValueError(
                "Steady stored-map output filename collision: "
                + ", ".join(duplicates)
            )

        resolved_output_path = None
        if output_path is not None:
            resolved_output_path = Path(output_path)
            if not resolved_output_path.is_absolute():
                resolved_output_path = RasUtils.safe_resolve(
                    ras_obj.project_folder / resolved_output_path
                )

        rasmap_backup = rasmap_path.with_name(
            f"{rasmap_path.name}.{os.getpid()}.{uuid.uuid4().hex}.bak"
        )
        shutil.copy2(
            _windows_extended_length_path(rasmap_path),
            _windows_extended_length_path(rasmap_backup),
        )

        helper_elapsed = 0.0
        configuration_elapsed = 0.0
        try:
            configuration_started = time.perf_counter()
            configured_specs = RasProcess._add_stored_maps_to_rasmap(
                rasmap_path,
                plan_hdf_name,
                output_folder,
                map_specs,
                clear_existing=clear_existing,
            )
            configuration_elapsed = time.perf_counter() - configuration_started

            if terrain_name is not None:
                RasProcess._select_terrain_for_mapping(
                    rasmap_path,
                    terrain_name,
                    ras_object=ras_obj,
                )
            if render_mode is not None:
                RasProcess._set_rasmap_render_mode(render_mode, ras_obj)

            os.makedirs(_windows_extended_length_path(output_dir), exist_ok=True)
            if resolved_output_path is not None:
                os.makedirs(
                    _windows_extended_length_path(resolved_output_path),
                    exist_ok=True,
                )

            before = {}
            for item in _iterdir_paths(output_dir):
                if not os.path.isfile(_windows_extended_length_path(item)):
                    continue
                stat = os.stat(_windows_extended_length_path(item))
                before[item.name] = (stat.st_mtime_ns, stat.st_size)

            current_mode = render_mode or RasMap.get_water_surface_render_mode(
                ras_object=ras_obj
            )
            helper_mode = normalize_store_map_render_mode(current_mode)
            effective_ras_version = ras_version or getattr(
                ras_obj,
                "ras_version",
                None,
            )
            runtime_provenance = store_maps_runtime_provenance(hecras_dir)

            with RasProcess._mapper_compatible_result_hdf(
                plan_hdf_path,
                effective_ras_version,
            ) as mapper_hdf_path:
                helper_started = time.perf_counter()
                result = run_store_all_maps_helper(
                    hecras_dir=hecras_dir,
                    render_mode=helper_mode,
                    rasmap_path=rasmap_path,
                    result_hdf_path=mapper_hdf_path,
                    timeout=timeout,
                    working_dir=ras_obj.project_folder,
                    gdal_num_threads=performance_options.gdal_num_threads_per_helper,
                    gdal_cachemax_mb=performance_options.gdal_cachemax_mb,
                    native_cpu_limit=performance_options.native_cpu_limit,
                )
                helper_elapsed = time.perf_counter() - helper_started

            logger.debug("Steady StoreAllMaps stdout: %s", result.stdout)
            if result.stderr:
                logger.debug("Steady StoreAllMaps stderr: %s", result.stderr)
            if result.returncode != 0:
                detail = next(
                    (line.strip() for line in result.stderr.splitlines() if line.strip()),
                    "",
                )
                raise RuntimeError(
                    f"StoreAllMaps failed for steady plan {plan_num} "
                    f"(exit code {result.returncode})"
                    + (f": {detail[:500]}" if detail else "")
                )

            produced_paths = []
            for item in _iterdir_paths(output_dir):
                if not os.path.isfile(_windows_extended_length_path(item)):
                    continue
                stat = os.stat(_windows_extended_length_path(item))
                signature = (stat.st_mtime_ns, stat.st_size)
                if before.get(item.name) != signature:
                    produced_paths.append(item)

            if resolved_output_path is not None and os.path.normcase(
                os.path.abspath(resolved_output_path)
            ) != os.path.normcase(os.path.abspath(output_dir)):
                moved_paths = []
                for item in produced_paths:
                    if item.name == "PostProcessing.hdf":
                        continue
                    destination = resolved_output_path / item.name
                    destination_io = _windows_extended_length_path(destination)
                    if os.path.exists(destination_io):
                        os.remove(destination_io)
                    shutil.move(
                        _windows_extended_length_path(item),
                        destination_io,
                    )
                    moved_paths.append(destination)
                produced_paths = moved_paths

            if fix_georef:
                tif_paths = [
                    path
                    for path in produced_paths
                    if path.suffix.casefold() in {".tif", ".tiff"}
                ]
                if tif_paths:
                    projection = RasProcess._get_projection_info(rasmap_path)
                    terrain_paths = projection.terrain_paths
                    if not terrain_paths and projection.terrain_path is not None:
                        terrain_paths = (projection.terrain_path,)
                    for tif_path in tif_paths:
                        terrain_path = RasProcess._terrain_for_stored_map(
                            tif_path,
                            terrain_paths,
                        )
                        if terrain_path is None:
                            logger.warning(
                                "Could not match steady stored-map TIFF to a "
                                "terrain; georeferencing was not changed: %s",
                                tif_path,
                            )
                            continue
                        RasProcess._fix_georeferencing(
                            tif_path,
                            projection.prj_path,
                            terrain_path,
                        )
                    readable = {"batch": list(tif_paths)}
                    RasProcess._drop_unreadable_tifs(readable)
                    readable_keys = {
                        os.path.normcase(os.path.abspath(path))
                        for path in readable["batch"]
                    }
                    produced_paths = [
                        path
                        for path in produced_paths
                        if path.suffix.casefold() not in {".tif", ".tiff"}
                        or os.path.normcase(os.path.abspath(path)) in readable_keys
                    ]

            produced_paths = sorted(
                produced_paths,
                key=lambda path: path.name.casefold(),
            )
            rows = []
            missing_messages: List[str] = []
            for spec in configured_specs:
                safe_profile = RasProcess._safe_stored_map_profile(
                    spec["profile_name"]
                )
                # RASMapper appends the specified depth to polygon names, e.g.
                # "Inundation Boundary (flow_075 Value_0).shp", even though
                # StoredFilename is "Inundation Boundary (flow_075).shp".
                filename_pattern = re.compile(
                    re.escape(f"{spec['display_name']} ({safe_profile}")
                    + r"(?: Value_[^)]*)?\)",
                    re.IGNORECASE,
                )
                associated = [
                    path
                    for path in produced_paths
                    if filename_pattern.match(path.name)
                ]
                is_polygon = "Polygon" in spec["output_mode"]
                primary_suffix = ".shp" if is_polygon else ".vrt"
                primary = next(
                    (
                        path
                        for path in associated
                        if path.suffix.casefold() == primary_suffix
                    ),
                    None,
                )
                raster_tiles = [
                    path
                    for path in associated
                    if path.suffix.casefold() in {".tif", ".tiff"}
                ]
                generated = primary is not None and (is_polygon or bool(raster_tiles))
                if not generated:
                    expected = "SHP" if is_polygon else "VRT and TIFF tile(s)"
                    missing_messages.append(
                        f"{expected} for {spec['map_key']} profile "
                        f"{spec['profile_name']!r}"
                    )
                rows.append(
                    {
                        "plan_number": plan_num,
                        "result_hdf_path": str(plan_hdf_path.resolve()),
                        "profile_index": int(spec["profile_index"]),
                        "profile_name": str(spec["profile_name"]),
                        "map_type": str(spec["map_key"]),
                        "output_mode": "polygon" if is_polygon else "raster",
                        "primary_path": (
                            str(primary.resolve()) if generated else None
                        ),
                        "files": [str(path.resolve()) for path in associated],
                        "file_count": len(associated),
                        "status": "generated" if generated else "missing",
                    }
                )

            frame = pd.DataFrame(
                rows,
                columns=[
                    "plan_number",
                    "result_hdf_path",
                    "profile_index",
                    "profile_name",
                    "map_type",
                    "output_mode",
                    "primary_path",
                    "files",
                    "file_count",
                    "status",
                ],
            )
            frame.attrs["schema"] = (
                "ras_commander.steady_profile_stored_maps.v2"
            )
            frame.attrs["helper_launch_count"] = 1
            frame.attrs["elapsed_seconds"] = time.perf_counter() - started
            frame.attrs["configuration_elapsed_seconds"] = configuration_elapsed
            frame.attrs["helper_elapsed_seconds"] = helper_elapsed
            frame.attrs["profile_count"] = len(selected_profiles)
            frame.attrs["configured_map_count"] = len(configured_specs)
            frame.attrs["generated_file_count"] = len(produced_paths)
            frame.attrs["runtime_provenance"] = runtime_provenance
            frame.attrs["performance_requested"] = performance_options.to_dict()
            frame.attrs["performance_effective"] = {
                "helper_count": 1,
                "gdal_num_threads_per_helper": performance_options.gdal_num_threads_per_helper,
                "gdal_cachemax_mb": performance_options.gdal_cachemax_mb,
                "native_cpu_limit": (
                    1 if _is_wine_helper_runtime()
                    else performance_options.native_cpu_limit
                ),
            }
            frame.attrs["missing_product_count"] = len(missing_messages)
            if missing_messages:
                message = (
                    f"StoreAllMaps did not produce {len(missing_messages)} of "
                    f"{len(configured_specs)} requested product(s) for steady "
                    f"plan {plan_num}: " + "; ".join(missing_messages[:10])
                    + ("; ..." if len(missing_messages) > 10 else "")
                    + f". {len(configured_specs) - len(missing_messages)} "
                    "generated product(s) were preserved"
                    + (
                        f" in {resolved_output_path}"
                        if resolved_output_path is not None
                        else f" in {output_dir}"
                    )
                )
                logger.error(message)
                if raise_on_missing:
                    raise StoredMapProductsIncompleteError(message, frame)
            logger.info(
                "Steady-profile StoreAllMaps complete: plan=%s; profiles=%d; "
                "configured_maps=%d; missing=%d; helper_launches=1; files=%d",
                plan_num,
                len(selected_profiles),
                len(configured_specs),
                len(missing_messages),
                len(produced_paths),
            )
            return frame
        finally:
            backup_io = _windows_extended_length_path(rasmap_backup)
            if os.path.exists(backup_io):
                shutil.copy2(
                    backup_io,
                    _windows_extended_length_path(rasmap_path),
                )
                os.remove(backup_io)

    @staticmethod
    @log_call
    def store_maps_at_timesteps(
        plan_number: str,
        output_path: Union[str, Path] = None,
        timesteps: Optional[
            Union[int, str, datetime, List[Union[int, str, datetime]]]
        ] = None,
        max_timesteps: Optional[int] = None,
        wse: bool = False,
        depth: bool = True,
        velocity: bool = False,
        froude: bool = False,
        shear_stress: bool = False,
        depth_x_velocity: bool = False,
        depth_x_velocity_sq: bool = False,
        render_mode: str = None,
        clear_existing: bool = True,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: str = None,
        timeout: int = 600,
        *,
        performance: Optional[StoreMapPerformanceOptions] = None,
        max_workers: Any = _PERFORMANCE_UNSET,
        memory_per_worker_mb: Any = _PERFORMANCE_UNSET,
        reserve_memory_mb: Any = _PERFORMANCE_UNSET,
    ) -> Dict[str, Dict[str, List[Path]]]:
        """
        Generate stored maps for one or more output timesteps.

        This convenience wrapper routes each selected timestep through
        ``store_maps(profile=<timestamp>)`` so callers can export a sequence of
        rasters suitable for animation.

        Args:
            plan_number: Plan number (e.g., "02").
            output_path: Optional directory for generated rasters.
            timesteps: Optional timestep selector. Items may be zero-based
                integer indices, exact RASMapper timestamp strings, or datetimes.
                If omitted, all available output timesteps are used.
            max_timesteps: Optional cap applied after timestep selection.
            wse: Generate WSE maps (default: False).
            depth: Generate Depth maps (default: True).
            velocity: Generate Velocity maps (default: False).
            froude: Generate Froude maps (default: False).
            shear_stress: Generate Shear Stress maps (default: False).
            depth_x_velocity: Generate depth-times-velocity maps (default: False).
            depth_x_velocity_sq: Generate depth-times-velocity-squared maps (default: False).
            render_mode: Rendering mode passed through to ``store_maps``.
            clear_existing: Clear existing stored maps, passed to ``store_maps``.
            fix_georef: Georeferencing fix flag passed to ``store_maps``.
            ras_object (RasPrj, optional): Project object passed to ``store_maps``.
            ras_version: Mapping-runtime version passed to ``store_maps``.
            timeout: Per-call timeout in seconds passed to ``store_maps``.
            performance: StoreMap execution and memory policy for every
                timestep.
            max_workers: Deprecated keyword-only worker-count migration alias.
            memory_per_worker_mb: Deprecated keyword-only per-worker memory alias.
            reserve_memory_mb: Deprecated keyword-only reserved-memory alias.

        Returns:
            Dict keyed by RASMapper timestamp string. Each value is the
            ``store_maps`` result for that timestep.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        available = RasProcess.get_plan_timestamps(plan_number, ras_obj)
        if not available:
            raise ValueError(f"No output timesteps found for plan {plan_number}")

        selected = RasProcess._select_store_map_timesteps(available, timesteps)
        if max_timesteps is not None:
            selected = selected[: int(max_timesteps)]
        if not selected:
            raise ValueError("No timesteps selected for stored map export")

        performance_options, performance_was_explicit = (
            _coerce_store_map_performance_options(
                performance,
                max_workers=max_workers,
                memory_per_worker_mb=memory_per_worker_mb,
                reserve_memory_mb=reserve_memory_mb,
            )
        )
        forwarded_performance = (
            performance_options if performance_was_explicit else None
        )

        results: Dict[str, Dict[str, List[Path]]] = {}
        for timestamp in selected:
            results[timestamp] = RasProcess.store_maps(
                plan_number=plan_number,
                output_path=output_path,
                profile=timestamp,
                render_mode=render_mode,
                wse=wse,
                depth=depth,
                velocity=velocity,
                froude=froude,
                shear_stress=shear_stress,
                depth_x_velocity=depth_x_velocity,
                depth_x_velocity_sq=depth_x_velocity_sq,
                clear_existing=clear_existing,
                fix_georef=fix_georef,
                ras_object=ras_obj,
                ras_version=ras_version,
                timeout=timeout,
                _log_summary=False,
                performance=forwarded_performance,
            )
            timestep_file_count = sum(
                len(paths) for paths in results[timestamp].values()
            )
            logger.debug(
                "StoreAllMaps timestep complete: plan=%s; timestep=%s; files=%d",
                plan_number,
                timestamp,
                timestep_file_count,
            )

        map_types = {
            map_type
            for timestep_results in results.values()
            for map_type, paths in timestep_results.items()
            if paths
        }
        total_files = sum(
            len(paths)
            for timestep_results in results.values()
            for paths in timestep_results.values()
        )
        logger.info(
            "StoreAllMaps timesteps complete: plan=%s; timesteps=%d; map_types=%d; files=%d",
            RasUtils.normalize_ras_number(plan_number),
            len(selected),
            len(map_types),
            total_files,
        )
        return results

    @staticmethod
    def _select_store_map_timesteps(
        available: List[str],
        timesteps: Optional[Union[int, str, datetime, List[Union[int, str, datetime]]]],
    ) -> List[str]:
        if timesteps is None:
            return list(available)
        if isinstance(timesteps, (int, str, datetime, pd.Timestamp)):
            requested = [timesteps]
        else:
            requested = list(timesteps)

        selected: List[str] = []
        for item in requested:
            if isinstance(item, int):
                try:
                    selected.append(available[item])
                except IndexError as exc:
                    raise ValueError(
                        f"Timestep index {item} out of range for {len(available)} timesteps"
                    ) from exc
                continue

            if isinstance(item, (datetime, pd.Timestamp)):
                item_text = pd.Timestamp(item).strftime("%d%b%Y %H:%M:%S").upper()
            else:
                item_text = str(item).strip()

            if item_text in available:
                selected.append(item_text)
                continue

            parsed_text = None
            try:
                parsed_text = (
                    pd.Timestamp(item_text).strftime("%d%b%Y %H:%M:%S").upper()
                )
            except Exception:
                pass
            if parsed_text in available:
                selected.append(parsed_text)
                continue

            raise ValueError(
                f"Timestep {item!r} not found. First available timesteps: {available[:5]}"
            )

        return selected

    @staticmethod
    @log_call
    def store_all_maps(
        output_folder: str = None,
        output_path: Union[str, Path] = None,
        profile: str = "Max",
        wse: bool = True,
        depth: bool = True,
        velocity: bool = True,
        froude: bool = False,
        shear_stress: bool = False,
        depth_x_velocity: bool = False,
        depth_x_velocity_sq: bool = False,
        fix_georef: bool = True,
        ras_object=None,
        ras_version: str = None,
        timeout: int = 1800,
        *,
        performance: Optional[StoreMapPerformanceOptions] = None,
        max_workers: Any = _PERFORMANCE_UNSET,
        memory_per_worker_mb: Any = _PERFORMANCE_UNSET,
        reserve_memory_mb: Any = _PERFORMANCE_UNSET,
    ) -> Dict[str, Dict[str, List[Path]]]:
        """
        Compatibility alias for ``RasMap.store_all_maps(mode="all_plans")``.

        New code should use the canonical ``RasMap.store_all_maps()`` entry
        point, which exposes native, selected-map, timestep, and all-plan
        modes. This method preserves the historical RasProcess return shape.

        Args:
            output_folder: Base output folder (plan name appended). If None, uses plan titles.
            output_path: Custom output directory. If provided, a subdirectory per plan
                is created (e.g., ``output_path/plan_01/``). See store_maps() for details.
            profile: Profile to map - "Max", "Min", or specific timestamp
            wse: Generate WSE maps (default: True)
            depth: Generate Depth maps (default: True)
            velocity: Generate Velocity maps (default: True)
            froude: Generate Froude maps (default: False)
            shear_stress: Generate Shear Stress maps (default: False)
            depth_x_velocity: Generate D*V maps (default: False)
            depth_x_velocity_sq: Generate D*V² maps (default: False)
            fix_georef: Apply georeferencing fix (default: True)
            ras_object (RasPrj, optional): Optional RAS object instance
            ras_version: Optional specific HEC-RAS version
            timeout: Timeout per plan in seconds (default: 1800)
            performance: StoreMap execution and memory policy for every plan.
            max_workers: Deprecated keyword-only worker-count migration alias.
            memory_per_worker_mb: Deprecated keyword-only per-worker memory alias.
            reserve_memory_mb: Deprecated keyword-only reserved-memory alias.

        Returns:
            Dict mapping plan numbers to their generated files dict.

        Example:
            >>> summary = RasMap.store_all_maps(mode="all_plans", profile="Max")
            >>> for plan, plan_result in summary["plans"].items():
            ...     print(plan, plan_result["success"])
        """
        performance_options, performance_was_explicit = (
            _coerce_store_map_performance_options(
                performance,
                max_workers=max_workers,
                memory_per_worker_mb=memory_per_worker_mb,
                reserve_memory_mb=reserve_memory_mb,
            )
        )
        forwarded_performance = (
            performance_options if performance_was_explicit else None
        )
        warnings.warn(
            "RasProcess.store_all_maps() is a compatibility alias; use "
            "RasMap.store_all_maps(mode='all_plans', ...) instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        from .RasMap import RasMap

        summary = RasMap.store_all_maps(
            plan_number=None,
            ras_object=ras_object,
            timeout=timeout,
            mode="all_plans",
            output_folder=output_folder,
            output_path=output_path,
            profile=profile,
            wse=wse,
            depth=depth,
            velocity=velocity,
            froude=froude,
            shear_stress=shear_stress,
            depth_x_velocity=depth_x_velocity,
            depth_x_velocity_sq=depth_x_velocity_sq,
            fix_georef=fix_georef,
            ras_version=ras_version,
            performance=forwarded_performance,
        )
        return {
            plan_num: (
                {
                    map_type: [Path(path) for path in paths]
                    for map_type, paths in plan_result.get("files_by_type", {}).items()
                }
                if plan_result.get("success")
                else {"error": plan_result.get("error", "stored map failure")}
            )
            for plan_num, plan_result in summary["plans"].items()
        }

    @staticmethod
    @log_call
    def run_command(
        command_xml: str, ras_version: str = None, timeout: int = 600
    ) -> subprocess.CompletedProcess:
        """
        Run a raw RasProcess.exe command from XML string.

        This is a low-level method for running arbitrary RasProcess commands.
        See rasmapper_docs/16_rasprocess_cli_reference.md for available commands.

        Works on both Windows (native) and Linux (via Wine).

        Warning:
            ``StoreAllMaps`` commands always write to
            ``<project>/<Plan ShortID>/`` and cannot be redirected.
            To control the output directory, use ``store_maps(output_path=...)``
            which runs ``StoreAllMaps`` then moves files to the requested path.
            Individual ``StoreMap`` commands with absolute ``OutputBaseFilename``
            crash on multi-terrain projects (NullReferenceException in
            ``SetProjectionInfo``). ``store_maps(max_workers=...)`` uses the
            packaged mapper helper's separate headless implementation, which
            initializes SRS state explicitly instead of using this raw command.

        Args:
            command_xml: XML command string
            ras_version: Optional specific HEC-RAS version
            timeout: Command timeout in seconds

        Returns:
            subprocess.CompletedProcess with stdout/stderr

        Example:
            >>> xml = '''<?xml version="1.0" encoding="utf-8"?>
            ... <Command Type="StoreMap">
            ...   <MapType>depth</MapType>
            ...   <Result>C:/project/plan.p01.hdf</Result>
            ...   <ProfileName>Max</ProfileName>
            ...   <OutputBaseFilename>C:/project/Maps/depth_max</OutputBaseFilename>
            ... </Command>'''
            >>> result = RasProcess.run_command(xml)
        """
        rasprocess = RasProcess.find_rasprocess(ras_version)
        if rasprocess is None:
            raise FileNotFoundError("RasProcess.exe not found")

        # Warn if StoreAllMaps is used — it cannot write to a custom output path
        if "StoreAllMaps" in command_xml:
            logger.warning(
                "StoreAllMaps always writes to <project>/<Plan ShortID>/. "
                "To write to a custom directory, use store_maps(output_path=...) "
                "which runs StoreAllMaps then moves files to the requested path."
            )

        # Write XML to temp file
        # On Linux, temp file must be within Wine's drive_c for accessibility
        if IS_LINUX:
            wine_config = RasProcess._get_wine_config()
            if wine_config:
                temp_dir = wine_config.wine_prefix / "drive_c" / "temp"
                temp_dir.mkdir(parents=True, exist_ok=True)
                xml_path = temp_dir / f"rasprocess_cmd_{os.getpid()}.xml"
                _write_ras_text(xml_path, command_xml, encoding="utf-8")
                xml_wine_path = RasProcess._linux_to_wine_path(xml_path)
            else:
                raise RuntimeError("Wine not configured on Linux")
        else:
            f = tempfile.NamedTemporaryFile(
                mode="w", suffix=".xml", delete=False, encoding="utf-8", newline=""
            )
            f.write(_normalize_ras_newlines(command_xml))
            f.close()
            xml_path = Path(f.name)
            xml_wine_path = str(xml_path)

        try:
            result = RasProcess._run_rasprocess(
                rasprocess,
                [f"-CommandFile={xml_wine_path}"],
                timeout=timeout,
            )

            logger.debug(f"Command output: {result.stdout}")
            if result.stderr:
                stderr_lines = result.stderr.splitlines()
                stderr_preview = (
                    stderr_lines[0] if stderr_lines else result.stderr[:200]
                )
                logger.warning("Command reported stderr: %s", stderr_preview)
                logger.debug("Command full stderr: %s", result.stderr)

            return result

        finally:
            if xml_path.exists():
                xml_path.unlink()

    @staticmethod
    @log_call
    def apply_depth_threshold(
        input_tiff: Union[str, Path],
        output_tiff: Union[str, Path],
        min_depth: float = 0.0,
        reproject_wgs84: bool = False,
        ras_object=None,
    ) -> Dict[str, Any]:
        """
        Apply depth threshold to a GeoTIFF and optionally reproject to WGS84.

        Cells with values below min_depth are set to NoData. Optionally
        reprojects the raster to EPSG:4326 (WGS84).

        Parameters
        ----------
        input_tiff : str or Path
            Path to input GeoTIFF
        output_tiff : str or Path
            Path for output GeoTIFF
        min_depth : float, default 0.0
            Minimum depth threshold. Cells below this value become NoData.
        reproject_wgs84 : bool, default False
            If True, reproject output to EPSG:4326 (WGS84)
        ras_object : optional
            Custom RAS object (unused, for API consistency)

        Returns
        -------
        dict
            Report with keys: input, output, cells_total, cells_filtered,
            cells_remaining, reprojected

        Example
        -------
        >>> result = RasProcess.apply_depth_threshold(
        ...     'depth_max.tif', 'depth_filtered.tif', min_depth=0.75
        ... )
        >>> print(f"Filtered {result['cells_filtered']} cells below 0.75 ft")
        """
        if not HAS_RASTERIO:
            raise ImportError(
                "rasterio is required for apply_depth_threshold(). "
                "Install with: pip install rasterio"
            )

        input_path = Path(input_tiff)
        output_path = Path(output_tiff)

        if not input_path.exists():
            raise FileNotFoundError(f"Input TIFF not found: {input_path}")

        output_path.parent.mkdir(parents=True, exist_ok=True)

        with rasterio.open(input_path) as src:
            data = src.read(1)
            profile = src.profile.copy()
            nodata = src.nodata if src.nodata is not None else -9999.0

            # Apply threshold
            mask = (data < min_depth) | np.isnan(data)
            if src.nodata is not None:
                mask = mask | (data == src.nodata)

            cells_total = int(data.size)
            cells_filtered = int(mask.sum())
            data[mask] = nodata

            profile.update(nodata=nodata)

            if reproject_wgs84:
                from rasterio.warp import (
                    calculate_default_transform,
                    reproject as rio_reproject,
                )
                from rasterio.crs import CRS as RioCRS

                dst_crs = RioCRS.from_epsg(4326)
                transform, width, height = calculate_default_transform(
                    src.crs, dst_crs, src.width, src.height, *src.bounds
                )
                profile.update(
                    crs=dst_crs, transform=transform, width=width, height=height
                )

                dst_data = np.full((height, width), nodata, dtype=data.dtype)
                rio_reproject(
                    source=data,
                    destination=dst_data,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=transform,
                    dst_crs=dst_crs,
                    src_nodata=nodata,
                    dst_nodata=nodata,
                )
                data = dst_data

            with rasterio.open(output_path, "w", **profile) as dst:
                dst.write(data, 1)

        logger.debug(
            f"Threshold applied: {cells_filtered}/{cells_total} cells filtered "
            f"(min_depth={min_depth}), output: {output_path.name}"
        )

        return {
            "input": str(input_path),
            "output": str(output_path),
            "cells_total": cells_total,
            "cells_filtered": cells_filtered,
            "cells_remaining": cells_total - cells_filtered,
            "reprojected": reproject_wgs84,
        }

    @staticmethod
    @log_call
    def batch_export_rasters(
        plan_numbers: List[str],
        output_dir: Union[str, Path],
        min_depth: float = 0.0,
        reproject_wgs84: bool = False,
        naming_template: str = "{plan}_{map_type}",
        profile: str = "Max",
        ras_object=None,
        ras_version: str = None,
        timeout: int = 600,
    ) -> pd.DataFrame:
        """
        Batch export depth rasters for multiple plans with post-processing.

        Wraps store_maps() for multiple plans, then applies depth threshold
        filtering and optional WGS84 reprojection.

        Parameters
        ----------
        plan_numbers : list of str
            Plan numbers to export (e.g., ['01', '02', '03'])
        output_dir : str or Path
            Directory for processed output rasters
        min_depth : float, default 0.0
            Minimum depth threshold. Cells below this become NoData.
        reproject_wgs84 : bool, default False
            If True, reproject outputs to EPSG:4326
        naming_template : str, default '{plan}_{map_type}'
            Template for output file names. Supports {plan}, {map_type}.
        profile : str, default 'Max'
            Profile to export ('Max', 'Min', or timestamp)
        ras_object : optional
            Custom RAS object to use instead of the global one
        ras_version : str, optional
            HEC-RAS version for RasProcess.exe
        timeout : int, default 600
            Timeout for each store_maps call

        Returns
        -------
        pd.DataFrame
            Report with columns: plan, map_type, source, output,
            cells_filtered, status

        Example
        -------
        >>> report = RasProcess.batch_export_rasters(
        ...     plan_numbers=['01', '02', '03'],
        ...     output_dir='./exported_rasters',
        ...     min_depth=0.75,
        ...     reproject_wgs84=True
        ... )
        >>> print(report[['plan', 'cells_filtered', 'status']])
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        report_rows = []

        for plan_num in plan_numbers:
            plan_num = RasUtils.normalize_ras_number(plan_num)

            # Generate raw TIFs via store_maps
            try:
                map_results = RasProcess.store_maps(
                    plan_number=plan_num,
                    profile=profile,
                    depth=True,
                    wse=True,
                    velocity=False,
                    ras_object=ras_obj,
                    ras_version=ras_version,
                    timeout=timeout,
                )
            except Exception as e:
                logger.error(f"store_maps failed for plan {plan_num}: {e}")
                report_rows.append(
                    {
                        "plan": plan_num,
                        "map_type": "all",
                        "source": None,
                        "output": None,
                        "cells_filtered": 0,
                        "status": f"error: {e}",
                    }
                )
                continue

            # Post-process each generated TIF
            for map_type, tif_list in map_results.items():
                for tif_path in tif_list:
                    tif_path = Path(tif_path)
                    if not tif_path.exists():
                        continue

                    out_name = (
                        naming_template.format(plan=plan_num, map_type=map_type)
                        + ".tif"
                    )
                    out_path = output_path / out_name

                    try:
                        if HAS_RASTERIO and (min_depth > 0 or reproject_wgs84):
                            result = RasProcess.apply_depth_threshold(
                                tif_path,
                                out_path,
                                min_depth=min_depth,
                                reproject_wgs84=reproject_wgs84,
                            )
                            cells_filtered = result["cells_filtered"]
                        else:
                            # Just copy the file
                            import shutil

                            shutil.copy2(tif_path, out_path)
                            cells_filtered = 0

                        report_rows.append(
                            {
                                "plan": plan_num,
                                "map_type": map_type,
                                "source": str(tif_path),
                                "output": str(out_path),
                                "cells_filtered": cells_filtered,
                                "status": "exported",
                            }
                        )
                    except Exception as e:
                        logger.error(f"Post-processing failed for {tif_path.name}: {e}")
                        report_rows.append(
                            {
                                "plan": plan_num,
                                "map_type": map_type,
                                "source": str(tif_path),
                                "output": None,
                                "cells_filtered": 0,
                                "status": f"error: {e}",
                            }
                        )

        report = pd.DataFrame(report_rows)
        n_exported = (
            len(report[report["status"] == "exported"]) if not report.empty else 0
        )
        logger.info(
            f"Batch export: {n_exported} rasters exported for {len(plan_numbers)} plans"
        )
        return report

    @staticmethod
    @log_call
    def composite_rasters(
        input_tiffs: List[Union[str, Path]],
        output_path: Union[str, Path],
        method: str = "max",
        extent_mode: str = "intersection",
        ras_object=None,
    ) -> Path:
        """
        Composite multiple rasters using max, min, or mean method.

        Parameters
        ----------
        input_tiffs : list of str or Path
            Paths to input GeoTIFF files
        output_path : str or Path
            Path for output composite raster
        method : str, default 'max'
            Compositing method: 'max', 'min', or 'mean'
        extent_mode : str, default 'intersection'
            How to handle differing extents: 'intersection' or 'union'
        ras_object : optional
            Custom RAS object (unused, for API consistency)

        Returns
        -------
        Path
            Path to the composite raster

        Example
        -------
        >>> composite = RasProcess.composite_rasters(
        ...     ['plan01_depth.tif', 'plan02_depth.tif', 'plan03_depth.tif'],
        ...     'composite_max_depth.tif',
        ...     method='max'
        ... )
        """
        if not HAS_RASTERIO:
            raise ImportError(
                "rasterio is required for composite_rasters(). "
                "Install with: pip install rasterio"
            )
        from rasterio.merge import merge

        input_paths = [Path(p) for p in input_tiffs]
        out_path = Path(output_path)

        # Validate inputs exist
        for p in input_paths:
            if not p.exists():
                raise FileNotFoundError(f"Input TIFF not found: {p}")

        if len(input_paths) < 2:
            raise ValueError("At least 2 input rasters are required for compositing")

        # Validate CRS consistency
        datasets = [rasterio.open(p) for p in input_paths]
        try:
            crs_set = {str(ds.crs) for ds in datasets if ds.crs is not None}
            if len(crs_set) > 1:
                logger.warning(
                    f"CRS mismatch across inputs: {crs_set}. "
                    f"Results may be unreliable."
                )

            # Map method name to rasterio merge method
            if method == "max":
                merge_method = "max"
            elif method == "min":
                merge_method = "min"
            elif method == "mean":
                # rasterio doesn't have built-in mean, use manual approach
                merge_method = "max"  # placeholder, we'll handle mean separately
            else:
                raise ValueError(
                    f"Unknown method '{method}'. Use 'max', 'min', or 'mean'."
                )

            if method == "mean":
                # Manual mean compositing
                # Read first raster for reference
                ref = datasets[0]
                bounds_list = [ds.bounds for ds in datasets]

                if extent_mode == "intersection":
                    from rasterio.transform import from_bounds

                    min_left = max(b.left for b in bounds_list)
                    min_bottom = max(b.bottom for b in bounds_list)
                    max_right = min(b.right for b in bounds_list)
                    max_top = min(b.top for b in bounds_list)
                else:
                    min_left = min(b.left for b in bounds_list)
                    min_bottom = min(b.bottom for b in bounds_list)
                    max_right = max(b.right for b in bounds_list)
                    max_top = max(b.top for b in bounds_list)

                # Use first dataset's resolution
                res_x = ref.res[0]
                res_y = ref.res[1]
                width = int((max_right - min_left) / res_x)
                height = int((max_top - min_bottom) / res_y)

                from rasterio.transform import from_bounds as fb

                transform = fb(min_left, min_bottom, max_right, max_top, width, height)

                sum_data = np.zeros((height, width), dtype=np.float64)
                count_data = np.zeros((height, width), dtype=np.int32)

                from rasterio.warp import reproject as rio_reproject

                for ds in datasets:
                    temp = np.full((height, width), np.nan, dtype=np.float64)
                    rio_reproject(
                        source=rasterio.band(ds, 1),
                        destination=temp,
                        dst_transform=transform,
                        dst_crs=ref.crs,
                        dst_nodata=np.nan,
                    )
                    valid = ~np.isnan(temp)
                    if ds.nodata is not None:
                        valid = valid & (temp != ds.nodata)
                    sum_data[valid] += temp[valid]
                    count_data[valid] += 1

                mean_data = np.where(
                    count_data > 0, sum_data / count_data, ref.nodata or -9999.0
                )

                profile = ref.profile.copy()
                profile.update(
                    transform=transform,
                    width=width,
                    height=height,
                    dtype="float64",
                    count=1,
                )
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with rasterio.open(out_path, "w", **profile) as dst:
                    dst.write(mean_data, 1)
            else:
                # Use rasterio merge for max/min
                bounds_mode = (
                    "intersection" if extent_mode == "intersection" else "union"
                )
                merged, transform = merge(datasets, method=merge_method, bounds=None)

                profile = datasets[0].profile.copy()
                profile.update(
                    transform=transform,
                    width=merged.shape[2],
                    height=merged.shape[1],
                    count=1,
                )
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with rasterio.open(out_path, "w", **profile) as dst:
                    dst.write(merged[0], 1)

        finally:
            for ds in datasets:
                ds.close()

        logger.info(
            f"Composite raster ({method}): {len(input_paths)} inputs → {out_path.name}"
        )
        return out_path

    @staticmethod
    @log_call
    def composite_rasters_from_plans(
        plan_numbers: List[str],
        map_type: str = "depth",
        output_path: Union[str, Path] = None,
        method: str = "max",
        ras_object=None,
    ) -> Path:
        """
        Composite stored map TIFs from multiple plans.

        Finds stored map GeoTIFFs for each plan in the project folder,
        then delegates to composite_rasters().

        Parameters
        ----------
        plan_numbers : list of str
            Plan numbers to composite (e.g., ['01', '02', '03'])
        map_type : str, default 'depth'
            Map type to composite (e.g., 'depth', 'wse', 'velocity')
        output_path : str or Path, optional
            Path for output composite. If None, auto-generated in project folder.
        method : str, default 'max'
            Compositing method: 'max', 'min', or 'mean'
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        Path
            Path to the composite raster

        Example
        -------
        >>> composite = RasProcess.composite_rasters_from_plans(
        ...     plan_numbers=['01', '02', '03'],
        ...     map_type='depth',
        ...     method='max'
        ... )
        >>> print(f"Composite saved to: {composite}")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Search for TIFs matching map_type for each plan
        input_tiffs = []
        for plan_num in plan_numbers:
            plan_num = RasUtils.normalize_ras_number(plan_num)

            # Search in project folder and subdirectories
            search_patterns = [
                f"*{map_type}*{plan_num}*.tif",
                f"*p{plan_num}*{map_type}*.tif",
                f"*{map_type.capitalize()}*Max*.tif",
            ]

            found = False
            for pattern in search_patterns:
                matches = list(ras_obj.project_folder.rglob(pattern))
                if matches:
                    # Use the most recently modified match
                    best = max(matches, key=lambda p: p.stat().st_mtime)
                    input_tiffs.append(best)
                    logger.debug(f"Plan {plan_num}: found {best.name}")
                    found = True
                    break

            if not found:
                logger.warning(f"No {map_type} TIF found for plan {plan_num}")

        if len(input_tiffs) < 2:
            raise ValueError(
                f"Need at least 2 TIFs for compositing, found {len(input_tiffs)}. "
                f"Run store_maps() for each plan first."
            )

        if output_path is None:
            output_path = ras_obj.project_folder / f"composite_{map_type}_{method}.tif"

        return RasProcess.composite_rasters(
            input_tiffs=input_tiffs, output_path=output_path, method=method
        )
