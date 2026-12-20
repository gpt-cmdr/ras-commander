"""Supervised out-of-process native RAS Mapper terrain export."""

from __future__ import annotations

import contextlib
import ctypes
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import asdict
from importlib import resources
from pathlib import Path, PureWindowsPath
from typing import Any, Optional, Sequence, Union

import pandas as pd

from ..ComputeResults import TerrainExportResult
from ..LoggingConfig import get_logger
from ..fast_hdf import release_native_sessions

logger = get_logger(__name__)

SCHEMA_VERSION = 1
ALLOWED_DOWNSAMPLE_FACTORS = frozenset({1, 2, 4, 8})
SUPPORTED_TERRAIN_EXPORT_VERSIONS = {
    (6, 4, 1): "6.4.1",
    (6, 5, 0): "6.5",
    (6, 6, 0): "6.6",
    (7, 0, 1): "7.0.1",
    (7, 0, 2): "7.0.2",
    (7, 1, 0): "7.1",
}
_HELPER_NAME = "RasMapperTerrainExportHelper.exe"
_NATIVE_HDF_LIBRARIES = ("hdf5.dll", "hdf5_hl.dll", "szip.dll", "zlib.dll")
_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_BETA_LABEL_TOKEN = re.compile(r"(?<![A-Za-z0-9])beta(?![A-Za-z0-9])", re.IGNORECASE)

# Failure classes reported in ``TerrainExportResult.failure_kind``.
FAILURE_NATIVE_ERROR = "native_error"
FAILURE_OUT_OF_MEMORY = "out_of_memory"
FAILURE_EMPTY_EXTENT = "empty_extent"
FAILURE_EMPTY_EXTENT_UNCONFIRMED = "empty_extent_unconfirmed"
FAILURE_NO_RESPONSE = "no_response"
FAILURE_INVALID_RESPONSE = "invalid_response"
FAILURE_TIMEOUT = "timeout"
FAILURE_ERROR = "error"
EMPTY_EXTENT_OPTIONS = ("fail", "nodata")
EMPTY_EXTENT_NODATA_VALUE = -9999.0

# RAS Mapper's terrain writer raises this when the export window holds no
# valid cell: TiffAssist.FloatTiffWriter.ComputeSetHistogram, called from
# TerrainLayer.GenerateNewRasTerrain.
_EMPTY_WINDOW_MARKER = "does not have embedded statistics"
#: The .NET exception name as a token, not part of a path or identifier.
_OUT_OF_MEMORY_PATTERN = re.compile(r"(?<![\w.])System\.OutOfMemoryException(?!\w)")
# Wine prints these in successful and failed runs alike. They are kept in the
# retained stderr but never used as the summary of a helper failure.
_BENIGN_STDERR_PATTERNS = (
    re.compile(r"XDG_RUNTIME_DIR is invalid or not set"),
    re.compile(r"^(?:[0-9A-Fa-f]+:)?fixme:"),
)
_STDERR_RETAINED_CHARS = 20000
_COVERAGE_SCAN_CELLS_PER_READ = 16 * 1024 * 1024


class TerrainHelperError(RuntimeError):
    """A classified native terrain helper failure.

    ``failure_kind`` is one of the ``FAILURE_*`` constants in this module.
    ``invocation`` is the helper call record (request, exit code, response,
    retained stderr, and status) that produced the failure.
    """

    def __init__(
        self,
        message: str,
        failure_kind: str,
        invocation: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.failure_kind = failure_kind
        self.invocation = invocation or {}


def _executable_runtime_label(executable: Any) -> str:
    """Return an executable's parent folder using its own path dialect."""
    text = str(executable).strip()
    if _WINDOWS_PATH.match(text):
        return PureWindowsPath(text).parent.name
    return Path(text).parent.name


def _hecras_version_key(
    value: Any, *, allow_install_aliases: bool = True
) -> tuple[int, ...]:
    """Parse an exact HEC-RAS release key used by the mapper contract."""
    _reject_prerelease_hecras_version(value)
    text = str(value).strip()
    if text.lower().endswith(".exe"):
        parts = [part for part in re.split(r"[\\/]", text) if part]
        if len(parts) >= 2:
            text = parts[-2]
        # Folder names identify installed releases, so do not apply the public
        # ``6.4`` -> ``6.4.1`` convenience alias to an actual 6.4 folder.
        allow_install_aliases = False

    compact_aliases = {
        "63": (6, 3, 0),
        "631": (6, 3, 1),
        "64": (6, 4, 1),
        "641": (6, 4, 1),
        "65": (6, 5, 0),
        "66": (6, 6, 0),
        "67": (6, 7, 0),
        "70": (7, 0, 0),
        "701": (7, 0, 1),
        "702": (7, 0, 2),
        "71": (7, 1, 0),
    }
    if text in compact_aliases:
        return compact_aliases[text]

    legacy = re.fullmatch(r"(\d)\.(\d{2})", text)
    if legacy:
        return (
            int(legacy.group(1)),
            int(legacy.group(2)[0]),
            int(legacy.group(2)[1]),
        )

    if allow_install_aliases and text == "6.4":
        # Match get_ras_exe(), where the public 6.4 term resolves to the fixed
        # 6.4.1 installation because the 6.4 release is not registered.
        return (6, 4, 1)

    beta = re.fullmatch(r"(\d+)\.(\d+)\s+Beta(?:\s+\w+)?", text, re.IGNORECASE)
    if beta:
        return int(beta.group(1)), int(beta.group(2)), 0

    if re.fullmatch(r"\d+(?:\.\d+)+", text) is None:
        raise ValueError(f"Could not determine a HEC-RAS version from {value!r}")
    parts = tuple(int(part) for part in text.split("."))
    return parts if len(parts) >= 3 else (*parts, 0)


def _version_release_label(version: Any) -> str:
    """Return only the explicit term or executable's release-folder label."""
    return (
        _executable_runtime_label(version)
        if str(version).strip().lower().endswith(".exe")
        else str(version).strip()
    )


def _is_prerelease_version_label(version: Any) -> bool:
    """Match beta only as a start/end or non-alphanumeric-delimited label token."""
    return _BETA_LABEL_TOKEN.search(_version_release_label(version)) is not None


def _reject_prerelease_hecras_version(version: Any) -> None:
    """Fail before any beta label can be parsed or reuse a stable release key."""
    if not _is_prerelease_version_label(version):
        return
    label = _version_release_label(version)
    release = re.match(r"(\d+)\.(\d+)", label)
    if release and (int(release.group(1)), int(release.group(2))) == (6, 7):
        reason = (
            " HEC-RAS 6.7 was released only as beta builds. The locally installed "
            "Beta 4-labeled and Beta 5 runtimes passed bounded compatibility "
            "probes, but prerelease builds are not accepted by this production API."
        )
    else:
        reason = (
            " Prerelease HEC-RAS builds are not accepted by this production API; "
            "use a qualified official release instead."
        )
    raise ValueError(
        f"HEC-RAS {version!r} is unsupported by "
        "RasTerrain.export_rasmapper_terrain(). Supported versions are exactly "
        f"6.4.1, 6.5, 6.6, 7.0.1, 7.0.2, and 7.1.{reason}"
    )


def _require_supported_hecras_version(
    version: Any, key: tuple[int, ...]
) -> str:
    """Raise with actionable, version-specific compatibility guidance."""
    _reject_prerelease_hecras_version(version)
    if key in SUPPORTED_TERRAIN_EXPORT_VERSIONS:
        return SUPPORTED_TERRAIN_EXPORT_VERSIONS[key]

    reason = ""
    if key[:2] == (6, 3):
        reason = (
            " HEC-RAS 6.3 lacks the bounded TerrainLayer.GenerateNewRasTerrain"
            " (..., resampleVecMods, ...) contract required to bake terrain "
            "modifications into this derivative."
        )
    elif key == (6, 4, 0):
        reason = (
            " HEC-RAS 6.4 is not qualified, and its official resolved-issues "
            "record says creating a new RAS Terrain could add 1.0 to elevations; "
            "use the fixed HEC-RAS 6.4.1 release."
        )
    elif key[:2] == (6, 7):
        reason = (
            " HEC-RAS 6.7 was released only as beta builds. The locally installed "
            "Beta 4-labeled and Beta 5 runtimes passed bounded compatibility "
            "probes, but prerelease builds are not accepted by this production API."
        )
    elif key == (7, 0, 0):
        reason = (
            " HEC-RAS 7.0.0 has an official known Terrain Modifications - Export "
            "defect that can omit the minimum-Y portion of a modification."
        )
    raise ValueError(
        f"HEC-RAS {version!r} is unsupported by "
        "RasTerrain.export_rasmapper_terrain(). Supported versions are exactly "
        f"6.4.1, 6.5, 6.6, 7.0.1, 7.0.2, and 7.1.{reason}"
    )


def _rasprj_runtime_key(project: Any) -> tuple[int, ...]:
    """Resolve a RasPrj's exact runtime, preferring its executable folder."""
    project_version = getattr(project, "ras_version", None)
    _reject_prerelease_hecras_version(project_version)
    project_key = _hecras_version_key(project_version)
    executable = getattr(project, "ras_exe_path", None)
    if not executable or str(executable).strip().lower() == "ras.exe":
        return project_key

    _reject_prerelease_hecras_version(executable)
    try:
        executable_key = _hecras_version_key(
            executable, allow_install_aliases=False
        )
    except ValueError:
        # Non-standard installation folders still retain the initialized
        # RasPrj's explicit version term as the best available identity.
        return project_key

    if executable_key != project_key:
        raise ValueError(
            f"ras_object.ras_version {project_version!r} conflicts with "
            f"ras_object.ras_exe_path runtime {_executable_runtime_label(executable)!r}; "
            "native terrain export requires one exact HEC-RAS release"
        )
    return executable_key


def resolve_supported_hecras_version(
    hecras_version: Optional[str], ras_object: Any
) -> str:
    """Resolve and fail closed on unsupported or conflicting project runtimes.

    An explicitly supplied ``ras_object`` is authoritative project context. Its
    ``ras_version`` must therefore be present and supported even when the caller
    also supplies ``hecras_version``.
    """
    from ..RasPrj import RasPrj, ras

    project = ras_object if ras_object is not None else ras
    project_version = getattr(project, "ras_version", None)
    if ras_object is not None and not isinstance(ras_object, RasPrj):
        raise TypeError("ras_object must be an initialized RasPrj instance")
    if ras_object is not None and (
        not getattr(ras_object, "initialized", False) or not project_version
    ):
        raise ValueError(
            "ras_object must be an initialized RasPrj with a ras_version for "
            "native RAS Mapper terrain export"
        )

    if ras_object is not None:
        project_key = _rasprj_runtime_key(project)
        canonical_version = _require_supported_hecras_version(
            project_version, project_key
        )
        if hecras_version is not None:
            _reject_prerelease_hecras_version(hecras_version)
            explicit_key = _hecras_version_key(hecras_version)
            _require_supported_hecras_version(hecras_version, explicit_key)
            if explicit_key != project_key:
                raise ValueError(
                    f"hecras_version {hecras_version!r} conflicts with "
                    f"ras_object.ras_version {project_version!r}; native terrain "
                    "export requires one exact HEC-RAS release"
                )
        return canonical_version

    version = hecras_version or project_version
    if not version:
        raise ValueError(
            "hecras_version is required when no initialized ras_object provides ras_version"
        )
    key = _hecras_version_key(version)
    return _require_supported_hecras_version(version, key)


def select_terrain_row(layers: pd.DataFrame, terrain_name: Optional[str]) -> pd.Series:
    """Select one exact registered terrain without arbitrary first-row behavior."""
    if layers.empty:
        raise ValueError("The project has no registered terrain layers")
    if "name" not in layers.columns:
        raise ValueError("Terrain inventory is missing its 'name' column")

    if terrain_name is None:
        if len(layers.index) != 1:
            names = ", ".join(repr(str(value)) for value in layers["name"].tolist())
            raise ValueError(
                "terrain_name is required when a project has multiple registered "
                f"terrains: {names}"
            )
        return layers.iloc[0]

    selected = layers.loc[layers["name"].map(str) == str(terrain_name)]
    if selected.empty:
        raise ValueError(f"Registered terrain not found: {terrain_name!r}")
    if len(selected.index) != 1:
        raise ValueError(
            f"Registered terrain name is not unique: {terrain_name!r}"
        )
    return selected.iloc[0]


def validate_downsample_factor(value: int) -> int:
    """Return an allowed exact source-derived factor."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("downsample_factor must be one of 1, 2, 4, or 8")
    if value not in ALLOWED_DOWNSAMPLE_FACTORS:
        raise ValueError("downsample_factor must be one of 1, 2, 4, or 8")
    return value


def normalize_extent(
    extent: Optional[Sequence[float]],
) -> Optional[tuple[float, float, float, float]]:
    """Validate public `(xmin, ymin, xmax, ymax)` bounds."""
    if extent is None:
        return None
    if isinstance(extent, (str, bytes)) or len(extent) != 4:
        raise ValueError("extent must be (xmin, ymin, xmax, ymax)")
    bounds = tuple(float(value) for value in extent)
    if not all(math.isfinite(value) for value in bounds):
        raise ValueError("extent values must be finite")
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise ValueError("extent must have positive width and height")
    return bounds


def _source_cell(source: dict[str, Any]) -> float:
    values = source.get("cell_sizes")
    if not isinstance(values, list) or not values:
        raise ValueError("A registered terrain source has no level-zero cell size")
    cell = float(values[0])
    if not math.isfinite(cell) or cell <= 0:
        raise ValueError("Registered terrain source cell sizes must be finite and positive")
    return cell


def select_authoritative_source(
    sources: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], float]:
    """Choose the finest valid source, then native priority and registered order.

    Source rasters in a registered RAS Mapper terrain need not have commensurate
    level-zero cell sizes.  ``GenerateNewRasTerrain`` receives the explicit
    output cell size and, with ``resampleTo1RFI=True``, owns reconciliation of
    every XML-loaded source, stitch, mask, and modification onto that grid.
    """
    if not sources:
        raise ValueError("The registered terrain contains no raster sources")

    source_cells = [(source, _source_cell(source)) for source in sources]
    native_cell = min(cell for _, cell in source_cells)
    tolerance = max(abs(native_cell) * 1e-9, 1e-12)
    finest = [
        source for source, cell in source_cells
        if math.isclose(cell, native_cell, rel_tol=1e-9, abs_tol=tolerance)
    ]

    def priority(source: dict[str, Any]) -> tuple[int, int, int]:
        raw = int(source.get("priority", -1))
        return (0 if raw >= 0 else 1, raw if raw >= 0 else 0, int(source["index"]))

    authoritative = min(finest, key=priority)
    return authoritative, native_cell


def _near_integer(value: float) -> float:
    rounded = round(value)
    if math.isclose(value, rounded, rel_tol=1e-12, abs_tol=1e-10):
        return float(rounded)
    return value


def snap_extent_to_grid(
    extent: Sequence[float],
    origin_x: float,
    origin_y: float,
    cell_size: float,
) -> tuple[tuple[float, float, float, float], int, int]:
    """Snap bounds outward, including negative coordinates, to a source grid."""
    bounds = normalize_extent(extent)
    assert bounds is not None
    if not math.isfinite(cell_size) or cell_size <= 0:
        raise ValueError("cell_size must be finite and positive")

    left = math.floor(_near_integer((bounds[0] - origin_x) / cell_size))
    right = math.ceil(_near_integer((bounds[2] - origin_x) / cell_size))
    top = math.floor(_near_integer((origin_y - bounds[3]) / cell_size))
    bottom = math.ceil(_near_integer((origin_y - bounds[1]) / cell_size))
    columns = right - left
    rows = bottom - top
    if columns <= 0 or rows <= 0:
        raise ValueError("Snapped extent has no raster cells")

    snapped = (
        origin_x + left * cell_size,
        origin_y - bottom * cell_size,
        origin_x + right * cell_size,
        origin_y - top * cell_size,
    )
    return snapped, columns, rows


def vendor_invocation_extent(
    snapped_extent: Sequence[float], cell_size: float
) -> tuple[float, float, float, float]:
    """Avoid the vendor floating-point `Ceiling` extra-row/column failure."""
    bounds = normalize_extent(snapped_extent)
    assert bounds is not None
    epsilon = max(abs(cell_size) * 1e-9, math.ulp(max(map(abs, bounds))))
    if bounds[2] - epsilon <= bounds[0] or bounds[1] + epsilon >= bounds[3]:
        raise ValueError("Grid is too small for a stable native invocation extent")
    return bounds[0], bounds[1] + epsilon, bounds[2] - epsilon, bounds[3]


def validate_helper_request(request: dict[str, Any]) -> None:
    """Validate the versioned JSON request before crossing the process boundary."""
    required = {"schema_version", "operation", "rasmap_path", "terrain_name"}
    missing = sorted(required.difference(request))
    if missing:
        raise ValueError(f"Helper request is missing fields: {', '.join(missing)}")
    if request["schema_version"] != SCHEMA_VERSION:
        raise ValueError("Unsupported terrain helper request schema")
    if request["operation"] not in {"inspect", "export", "prepare_levee", "prepare_encroachment"}:
        raise ValueError("Unknown terrain helper operation")
    if request["operation"] in {"prepare_levee", "prepare_encroachment"}:
        for field in ("terrain_hdf_path", "layer_name"):
            if not isinstance(request.get(field), str) or not request[field]:
                raise ValueError(f"Prepare TIN request requires {field}")
    if request["operation"] == "export":
        export_required = {
            "output_path",
            "invocation_extent",
            "cell_size",
            "rasterize_modifications",
        }
        missing = sorted(export_required.difference(request))
        if missing:
            raise ValueError(f"Export request is missing fields: {', '.join(missing)}")
        normalize_extent(request["invocation_extent"])
        cell_size = float(request["cell_size"])
        if not math.isfinite(cell_size) or cell_size <= 0:
            raise ValueError("Export request cell_size must be finite and positive")
        if not isinstance(request["rasterize_modifications"], bool):
            raise ValueError("rasterize_modifications must be boolean")


def _split_stderr(stderr: Optional[str]) -> tuple[str, str]:
    """Split helper stderr into diagnostic lines and known-benign Wine lines."""
    diagnostic: list[str] = []
    benign: list[str] = []
    for line in (stderr or "").splitlines():
        if not line.strip():
            continue
        if any(pattern.search(line) for pattern in _BENIGN_STDERR_PATTERNS):
            benign.append(line)
        else:
            diagnostic.append(line)
    return "\n".join(diagnostic), "\n".join(benign)


def _retained_stderr(stderr: Optional[str]) -> str:
    """Keep the end of stderr, where .NET writes the final exception."""
    text = (stderr or "").strip()
    if len(text) <= _STDERR_RETAINED_CHARS:
        return text
    return "[truncated]\n" + text[-_STDERR_RETAINED_CHARS:]


def classify_helper_failure(response: dict[str, Any], stderr: str = "") -> str:
    """Classify a helper failure from its response fields and stderr.

    Returns ``out_of_memory`` when any field names a .NET
    ``OutOfMemoryException`` (also when it is wrapped, for example in a
    ``TypeInitializationException``), ``empty_extent_unconfirmed`` for RAS
    Mapper's empty-window statistics error, and ``native_error`` otherwise.
    """
    text = "\n".join(
        [str(response.get(key) or "") for key in ("error_type", "error", "details")]
        + [stderr or ""]
    )
    if _OUT_OF_MEMORY_PATTERN.search(text):
        return FAILURE_OUT_OF_MEMORY
    if _EMPTY_WINDOW_MARKER in text:
        return FAILURE_EMPTY_EXTENT_UNCONFIRMED
    return FAILURE_NATIVE_ERROR


def _helper_failure_detail(
    response: dict[str, Any],
    stderr: str = "",
    exit_code: Optional[int] = None,
) -> str:
    """Retain the native exception details when temporary receipts are removed.

    Known-benign Wine stderr lines are never used as the summary. When the
    response has no error text, the summary states the exit code instead.
    """
    diagnostic, benign = _split_stderr(stderr)
    summary = str(response.get("error") or diagnostic.strip() or "")
    if not summary:
        if exit_code is not None:
            summary = f"helper exited with code {exit_code} without reporting an error"
        else:
            summary = "unknown native error"
        if benign:
            summary += (
                " (stderr held only Wine runtime warnings, which are not the cause)"
            )
    parts = [summary]
    if exit_code is not None and "exited with code" not in summary:
        parts.append(f"Helper exit code: {exit_code}")
    error_type = response.get("error_type")
    if error_type and str(error_type) not in summary:
        parts.append(f"Native exception type: {error_type}")
    details = response.get("details")
    if details and str(details).strip() != summary:
        parts.append(f"Native details:\n{details}")
    if stderr.strip() and stderr.strip() not in "\n".join(parts):
        parts.append(f"Native stderr:\n{stderr.strip()}")
    return "\n".join(parts)


def validate_helper_response(
    response: dict[str, Any], operation: str, require_success: bool = True
) -> None:
    """Validate helper identity, schema, operation, and required payload."""
    if not isinstance(response, dict):
        raise RuntimeError("Terrain helper response is not a JSON object")
    if response.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError("Terrain helper response schema is incompatible")
    if response.get("helper") != "RasMapperTerrainExportHelper":
        raise RuntimeError("Terrain helper response identity is invalid")
    if not isinstance(response.get("success"), bool):
        raise RuntimeError("Terrain helper response success field is invalid")
    if not response["success"]:
        if require_success:
            raise RuntimeError(_helper_failure_detail(response))
        return
    if response.get("operation") != operation:
        raise RuntimeError("Terrain helper response operation does not match its request")
    if not isinstance(response.get("sources"), list) or not response["sources"]:
        raise RuntimeError("Terrain helper returned no registered source inventory")
    _validate_source_inventory(response["sources"])
    if operation == "inspect":
        _validate_response_extent(response.get("terrain_extent"), "terrain_extent")
    if operation in {"prepare_levee", "prepare_encroachment"}:
        tin = response.get("prepared_tin")
        if (not isinstance(tin, dict) or not isinstance(tin.get("points"), list)
                or not isinstance(tin.get("triangles"), list)):
            raise RuntimeError("Native terrain helper returned no prepared TIN")
    if operation == "export":
        if response.get("resample_method") != "near":
            raise RuntimeError("Native terrain helper did not use nearest-neighbor")
        if response.get("resample_to_one_rfi") is not True:
            raise RuntimeError("Native terrain helper did not consolidate to one raster")
        if response.get("generate_method_is_public") is not False:
            raise RuntimeError("Native terrain helper resolved an unexpected API surface")
        if len(response.get("new_rfis", [])) != 1:
            raise RuntimeError("Native terrain helper did not report exactly one output TIFF")


def _response_number(value: Any, field: str) -> float:
    """Return one finite JSON number with an actionable response-schema error."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"Terrain helper response {field} must be a finite number")
    converted = float(value)
    if not math.isfinite(converted):
        raise RuntimeError(f"Terrain helper response {field} must be a finite number")
    return converted


def _validate_response_extent(value: Any, field: str) -> None:
    """Deep-check one helper extent before downstream code dereferences it."""
    if not isinstance(value, dict):
        raise RuntimeError(f"Terrain helper response {field} must be an object")
    keys = ("min_x", "min_y", "max_x", "max_y")
    missing = [key for key in keys if key not in value]
    if missing:
        raise RuntimeError(
            f"Terrain helper response {field} is missing fields: {', '.join(missing)}"
        )
    bounds = [_response_number(value[key], f"{field}.{key}") for key in keys]
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise RuntimeError(
            f"Terrain helper response {field} must have positive width and height"
        )


def _validate_source_inventory(sources: list[Any]) -> None:
    """Validate registered source records before grid selection or intersection use."""
    required = {
        "index",
        "filename",
        "priority",
        "columns",
        "rows",
        "extent",
        "cell_sizes",
        "levels",
    }
    indexes: set[int] = set()
    for position, source in enumerate(sources):
        prefix = f"sources[{position}]"
        if not isinstance(source, dict):
            raise RuntimeError(f"Terrain helper response {prefix} must be an object")
        missing = sorted(required.difference(source))
        if missing:
            raise RuntimeError(
                f"Terrain helper response {prefix} is missing fields: {', '.join(missing)}"
            )
        for field in ("index", "priority", "columns", "rows", "levels"):
            value = source[field]
            if isinstance(value, bool) or not isinstance(value, int):
                raise RuntimeError(
                    f"Terrain helper response {prefix}.{field} must be an integer"
                )
        if source["index"] < 0 or source["index"] in indexes:
            raise RuntimeError(
                f"Terrain helper response {prefix}.index must be unique and non-negative"
            )
        indexes.add(source["index"])
        if source["columns"] <= 0 or source["rows"] <= 0 or source["levels"] <= 0:
            raise RuntimeError(
                f"Terrain helper response {prefix} dimensions and levels must be positive"
            )
        if not isinstance(source["filename"], str) or not source["filename"].strip():
            raise RuntimeError(
                f"Terrain helper response {prefix}.filename must be a non-empty string"
            )
        _validate_response_extent(source["extent"], f"{prefix}.extent")
        cell_sizes = source["cell_sizes"]
        if not isinstance(cell_sizes, list) or not cell_sizes:
            raise RuntimeError(
                f"Terrain helper response {prefix}.cell_sizes must be a non-empty array"
            )
        for index, value in enumerate(cell_sizes):
            cell = _response_number(value, f"{prefix}.cell_sizes[{index}]")
            if cell <= 0:
                raise RuntimeError(
                    f"Terrain helper response {prefix}.cell_sizes[{index}] must be positive"
                )


def _normalize_host_path(
    value: Union[str, os.PathLike[str]], timeout: Optional[float] = None
) -> Path:
    """Convert Windows/Wine-visible input to this host's filesystem path.

    ``timeout`` bounds the ``winepath`` conversion on Linux
    (``subprocess.TimeoutExpired`` when it runs out).
    """
    text = os.fspath(value)
    if platform.system() == "Linux" and _WINDOWS_PATH.match(text):
        from ..RasProcess import RasProcess

        config = RasProcess._get_wine_config()
        if config is None:
            raise RuntimeError("Wine is not configured for Windows path conversion")
        winepath = RasProcess._resolve_wine_tool_executable("winepath", config)
        result = subprocess.run(
            [winepath, "-u", text],
            capture_output=True,
            text=True,
            check=False,
            env=RasProcess._build_wine_env(config),
            timeout=timeout,
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise ValueError(f"Wine could not resolve path: {text!r}")
        return Path(result.stdout.strip())
    return Path(text).expanduser()


def _helper_path(path: Path) -> str:
    if platform.system() != "Linux":
        return str(path)
    from ..RasProcess import RasProcess

    return RasProcess._resolve_path_for_rasprocess(path)


def _resolve_hecras_source(
    hecras_version: Optional[str], ras_object: Any
) -> tuple[str, Path, Any]:
    """Resolve an explicit generation and installation without arbitrary fallback."""
    from ..RasPrj import get_ras_exe, ras

    project = ras_object if ras_object is not None else ras
    version_text = resolve_supported_hecras_version(hecras_version, ras_object)
    version = hecras_version or getattr(project, "ras_version", None)

    if platform.system() == "Linux":
        from ..RasProcess import RasProcess

        config = RasProcess._get_wine_config()
        if config is None:
            raise RuntimeError(
                "Wine is not configured. Call RasProcess.configure_wine() first."
            )
        if config.ras_install_dir is not None:
            directory = Path(config.ras_install_dir)
        else:
            rasprocess = RasProcess.find_rasprocess(version_text)
            if rasprocess is None:
                raise FileNotFoundError(f"HEC-RAS {version_text} was not found under Wine")
            directory = rasprocess.parent
        wine_config = config
    else:
        explicit_exe = getattr(project, "ras_exe_path", None)
        if (
            ras_object is not None
            and explicit_exe
            and Path(str(explicit_exe)).is_file()
        ):
            ras_exe = str(explicit_exe)
        else:
            ras_exe = get_ras_exe(version)
        if ras_exe == "Ras.exe" or not Path(ras_exe).is_file():
            raise FileNotFoundError(f"HEC-RAS {version_text} installation was not found")
        directory = Path(ras_exe).parent
        wine_config = None

    expected_key = _hecras_version_key(version_text)
    _reject_prerelease_hecras_version(directory / "Ras.exe")
    try:
        installed_key = _hecras_version_key(
            directory / "Ras.exe", allow_install_aliases=False
        )
    except ValueError:
        installed_key = None
    if installed_key is not None and installed_key != expected_key:
        raise ValueError(
            f"Resolved HEC-RAS installation {directory.name!r} conflicts with "
            f"the qualified runtime {version_text!r}"
        )

    version_label = version_text
    if not (directory / "RasMapperLib.dll").is_file():
        raise FileNotFoundError(f"RasMapperLib.dll not found in {directory}")
    return version_label, directory, wine_config


def _clone_wine_prefix(
    source: Path, destination: Path, timeout: Optional[float]
) -> None:
    """Create isolated copy-on-write Wine state; never share a writable prefix."""
    if not (source / "drive_c").is_dir():
        raise FileNotFoundError(f"Configured Wine prefix is incomplete: {source}")
    destination.mkdir(parents=True, exist_ok=False)
    result = subprocess.run(
        ["cp", "--archive", "--reflink=auto", str(source) + "/.", str(destination)],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Could not create task-local Wine prefix: " + result.stderr.strip()
        )


def _stage_runtime(
    stage: Path, hecras_source: Path, wine_config: Any, timeout: Optional[float]
) -> tuple[Path, Path, Any]:
    """Stage the packaged helper, GDAL view, native HDF libraries, and Wine state."""
    if timeout is not None and timeout <= 0:
        raise subprocess.TimeoutExpired(["terrain-runtime-stage"], timeout)
    hecras_dir = hecras_source
    run_config = wine_config
    if wine_config is not None:
        from ..RasProcess import WineConfig

        source_prefix = Path(wine_config.wine_prefix)
        prefix_is_task_local = (
            os.environ.get("RAS_COMMANDER_TERRAIN_WINE_PREFIX_IS_TASK_LOCAL") == "1"
        )
        if not prefix_is_task_local:
            local_prefix = stage / "wineprefix"
            _clone_wine_prefix(source_prefix, local_prefix, timeout)
            try:
                relative_ras = hecras_source.resolve().relative_to(
                    source_prefix.resolve()
                )
            except ValueError as exc:
                raise RuntimeError(
                    "Wine HEC-RAS installation must be inside the configured Wine prefix"
                ) from exc
            hecras_dir = local_prefix / relative_ras
            run_config = WineConfig(
                wine_prefix=local_prefix,
                wine_executable=wine_config.wine_executable,
                ras_install_dir=hecras_dir,
            )
        else:
            logger.info(
                "Using explicitly declared task-local Wine prefix for terrain export: %s",
                source_prefix,
            )

    helper_resource = resources.files("ras_commander.native").joinpath(_HELPER_NAME)
    with resources.as_file(helper_resource) as packaged_helper:
        helper = stage / _HELPER_NAME
        shutil.copy2(packaged_helper, helper)

    gdal_source = hecras_dir / "GDAL"
    if not gdal_source.is_dir():
        raise FileNotFoundError(f"HEC-RAS GDAL runtime not found: {gdal_source}")
    gdal_view = stage / "GDAL"
    if platform.system() == "Windows":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(gdal_view), str(gdal_source)],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise RuntimeError("Could not stage task-local GDAL junction: " + result.stderr)
    else:
        gdal_view.symlink_to(gdal_source, target_is_directory=True)

    native_dir = hecras_dir / "bin32"
    for filename in _NATIVE_HDF_LIBRARIES:
        source = native_dir / filename
        if not source.is_file():
            raise FileNotFoundError(f"Required 32-bit HEC-RAS native library missing: {source}")
        destination = stage / filename
        try:
            os.link(source, destination)
        except OSError:
            shutil.copy2(source, destination)
    return helper, hecras_dir, run_config


def _runtime_env(hecras_dir: Path, wine_config: Any) -> dict[str, str]:
    env = dict(os.environ)
    gdal = hecras_dir / "GDAL"
    prefixes = [hecras_dir / "bin32", gdal / "bin32", hecras_dir]
    env["PATH"] = os.pathsep.join([str(path) for path in prefixes] + [env.get("PATH", "")])
    env["GDAL_DATA"] = str(gdal / "common" / "data")
    env["PROJ_LIB"] = env["GDAL_DATA"]
    env["PROJ_DATA"] = env["GDAL_DATA"]
    env["GDAL_NUM_THREADS"] = "1"
    if wine_config is not None:
        env["WINEPREFIX"] = str(wine_config.wine_prefix)
        env["DISPLAY"] = ""
        env["WINEDEBUG"] = "-all"
    return env


class _WindowsJob:
    """Kill-on-close Job Object for one owned native helper tree."""

    def __init__(self, process: subprocess.Popen[str]):
        from ctypes import wintypes

        class BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimit),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x00002000
        if not kernel32.SetInformationJobObject(
            handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel32.AssignProcessToJobObject(handle, int(process._handle)):
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(ctypes.get_last_error())
        self._kernel32 = kernel32
        self._handle = handle

    def close(self) -> None:
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


def run_owned_process(
    command: Sequence[str],
    timeout: Optional[float],
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run a process with bounded ownership and terminate only its descendants."""
    if timeout is not None and timeout <= 0:
        raise subprocess.TimeoutExpired(command, timeout)
    is_windows = platform.system() == "Windows"
    creationflags = 0
    if is_windows:
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    process = subprocess.Popen(
        list(command),
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        creationflags=creationflags,
        start_new_session=not is_windows,
    )
    job = None
    if is_windows:
        try:
            job = _WindowsJob(process)
        except OSError:
            logger.warning(
                "Could not assign terrain helper to a Windows Job Object; "
                "timeout cleanup will target its owned PID tree."
            )
            logger.debug("Windows Job Object assignment failed", exc_info=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except BaseException:
        # Also on Ctrl+C: the helper must not outlive its scratch folder.
        if job is not None:
            job.close()
            job = None
        elif is_windows:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            process.communicate(timeout=10)
        raise
    finally:
        if job is not None:
            job.close()


def _run_helper(
    helper: Path,
    hecras_dir: Path,
    wine_config: Any,
    request: dict[str, Any],
    stage: Path,
    timeout: Optional[float],
    invocations: Optional[list[dict[str, Any]]] = None,
    expected_output: Optional[Path] = None,
) -> dict[str, Any]:
    """Run one helper call and return its validated response.

    Each call appends a record to ``invocations`` (request, exit code,
    response, retained stderr, status) before raising, so the evidence
    survives removal of the task-local stage. A response that reports
    success and passes validation is accepted even when the process exits
    non-zero (for example a crash during Wine/.NET shutdown after the TIFF
    was written); the record status is then ``success_nonzero_exit``. For an
    export, ``expected_output`` must then exist and be non-empty, and the
    caller still validates it semantically.

    Raises:
        TerrainHelperError: Classified helper failure.
        subprocess.TimeoutExpired: The bounded runtime expired.
    """
    validate_helper_request(request)
    record: dict[str, Any] = {
        "operation": request["operation"],
        "request": dict(request),
        "exit_code": None,
        "response": None,
        "stderr": "",
        "status": "started",
    }
    if invocations is not None:
        invocations.append(record)
    request_path = stage / ("request-" + uuid.uuid4().hex + ".json")
    response_path = stage / ("response-" + uuid.uuid4().hex + ".json")
    wire_request = request
    if request["operation"] == "export":
        # JavaScriptSerializer can deserialize JSON fractions as Decimal.
        # Convert.ToDouble(Decimal) can shift a grid coordinate by one ULP
        # and change source block ownership at a cell-center tie. The helper
        # accepts strings and parses them directly as invariant doubles.
        wire_request = {
            **request,
            "invocation_extent": [
                format(float(value), ".17g") for value in request["invocation_extent"]
            ],
            "cell_size": format(float(request["cell_size"]), ".17g"),
        }
    request_path.write_text(json.dumps(wire_request, allow_nan=False), encoding="utf-8")

    if wine_config is None:
        command = [str(helper), str(hecras_dir), str(request_path), str(response_path)]
    else:
        command = [
            str(wine_config.wine_executable),
            str(helper),
            _helper_path(hecras_dir),
            _helper_path(request_path),
            _helper_path(response_path),
        ]
    try:
        completed = run_owned_process(
            command,
            timeout=timeout,
            cwd=stage,
            env=_runtime_env(hecras_dir, wine_config),
        )
    except subprocess.TimeoutExpired as exc:
        record["status"] = FAILURE_TIMEOUT
        # Keep whatever the helper left before it hung: partial stderr and a
        # response written before a stalled shutdown.
        partial = exc.stderr
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        if partial:
            record["stderr"] = _retained_stderr(partial)
        if response_path.is_file():
            try:
                record["response"] = json.loads(response_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        raise
    exit_code = completed.returncode
    stderr = completed.stderr or ""
    record["exit_code"] = exit_code
    record["stderr"] = _retained_stderr(stderr)

    def fail(message: str, kind: str, cause: Optional[BaseException] = None):
        record["status"] = kind
        error = TerrainHelperError(message, kind, record)
        if cause is not None:
            raise error from cause
        raise error

    if not response_path.is_file():
        diagnostic, benign = _split_stderr(stderr)
        if _OUT_OF_MEMORY_PATTERN.search(stderr):
            fail(
                "Native terrain helper ran out of memory (.NET "
                "System.OutOfMemoryException) and wrote no response "
                f"(exit={exit_code}). Retry with more memory available to the "
                f"helper process.\nNative stderr:\n{diagnostic}",
                FAILURE_OUT_OF_MEMORY,
            )
        if diagnostic:
            detail = f"Native stderr:\n{diagnostic}"
        elif benign:
            detail = "stderr held only Wine runtime warnings, which are not the cause"
        else:
            detail = "stderr was empty"
        fail(
            f"Terrain helper returned no response (exit={exit_code}); {detail}",
            FAILURE_NO_RESPONSE,
        )
    try:
        response = json.loads(response_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(
            f"Terrain helper returned invalid JSON (exit={exit_code})",
            FAILURE_INVALID_RESPONSE,
            exc,
        )
    record["response"] = response
    try:
        validate_helper_response(response, request["operation"], require_success=False)
    except RuntimeError as exc:
        fail(str(exc), FAILURE_INVALID_RESPONSE, exc)
    if not response["success"]:
        kind = classify_helper_failure(response, stderr)
        detail = _helper_failure_detail(response, stderr, exit_code)
        if kind == FAILURE_OUT_OF_MEMORY:
            fail(
                "Native terrain helper ran out of memory (.NET "
                "System.OutOfMemoryException). Retry with more memory available "
                f"to the helper process.\n{detail}",
                kind,
            )
        fail(f"Native terrain helper failed: {detail}", kind)
    try:
        validate_helper_response(response, request["operation"])
    except RuntimeError as exc:
        fail(str(exc), FAILURE_INVALID_RESPONSE, exc)
    if exit_code != 0:
        if expected_output is not None and (
            not expected_output.is_file() or expected_output.stat().st_size <= 0
        ):
            fail(
                "Native terrain helper reported success but exited with code "
                f"{exit_code}, and its output TIFF is missing or empty.\n"
                + _helper_failure_detail(response, stderr, exit_code),
                FAILURE_NATIVE_ERROR,
            )
        logger.warning(
            "Terrain helper %s reported success but exited with code %s; "
            "keeping its output for validation.",
            request["operation"],
            exit_code,
        )
        record["status"] = "success_nonzero_exit"
    else:
        record["status"] = "success"
    return response


def _run_gdalinfo(
    tif_path: Path,
    hecras_dir: Path,
    wine_config: Any,
    stage: Path,
    timeout: float,
) -> dict[str, Any]:
    gdalinfo = hecras_dir / "GDAL" / "bin32" / "gdalinfo.exe"
    if not gdalinfo.is_file():
        raise FileNotFoundError(f"HEC-RAS gdalinfo not found: {gdalinfo}")
    if wine_config is None:
        command = [str(gdalinfo), "-json", "-mm", "-checksum", str(tif_path)]
    else:
        command = [
            str(wine_config.wine_executable),
            str(gdalinfo),
            "-json",
            "-mm",
            "-checksum",
            _helper_path(tif_path),
        ]
    completed = run_owned_process(
        command,
        timeout=timeout,
        cwd=stage,
        env=_runtime_env(hecras_dir, wine_config),
    )
    if completed.returncode != 0:
        raise RuntimeError("gdalinfo rejected native output: " + completed.stderr.strip())
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("gdalinfo returned invalid semantic metadata") from exc


def validate_output_semantics(
    info: dict[str, Any],
    tif_path: Path,
    snapped_extent: Sequence[float],
    cell_size: float,
    columns: int,
    rows: int,
) -> dict[str, Any]:
    """Fail closed on grid, type, CRS, nodata, and valid-value semantics."""
    failures: list[str] = []
    if info.get("driverShortName") != "GTiff":
        failures.append("driver is not GTiff")
    if info.get("size") != [columns, rows]:
        failures.append(f"size is {info.get('size')!r}, expected {[columns, rows]!r}")
    transform = info.get("geoTransform")
    expected = [snapped_extent[0], cell_size, 0.0, snapped_extent[3], 0.0, -cell_size]
    tolerance = max(abs(cell_size) * 1e-8, 1e-9)
    if not isinstance(transform, list) or len(transform) != 6 or any(
        not math.isclose(float(actual), target, rel_tol=1e-9, abs_tol=tolerance)
        for actual, target in zip(transform or [], expected)
    ):
        failures.append(f"geotransform is {transform!r}, expected {expected!r}")
    coordinate_system = info.get("coordinateSystem") or {}
    if not str(coordinate_system.get("wkt") or "").strip():
        failures.append("coordinate reference system is missing")
    bands = info.get("bands")
    if not isinstance(bands, list) or len(bands) != 1:
        failures.append("output must contain exactly one band")
        band = {}
    else:
        band = bands[0]
    if band.get("type") != "Float32":
        failures.append(f"band type is {band.get('type')!r}, expected 'Float32'")
    nodata = band.get("noDataValue")
    if nodata is None or not math.isfinite(float(nodata)):
        failures.append("finite nodata metadata is missing")
    minimum = band.get("computedMin")
    maximum = band.get("computedMax")
    if minimum is None or maximum is None:
        failures.append("output contains no computable valid-value range")
    elif not math.isfinite(float(minimum)) or not math.isfinite(float(maximum)):
        failures.append("valid-value range is not finite")
    if not tif_path.is_file() or tif_path.stat().st_size <= 0:
        failures.append("output TIFF is missing or empty")

    sidecars = _terrain_sidecar_paths(tif_path)
    unexpected = [str(path) for path in sidecars if path.exists()]
    if unexpected:
        failures.append("native export created unexpected sidecars: " + ", ".join(unexpected))
    if failures:
        raise RuntimeError("Semantic GeoTIFF validation failed: " + "; ".join(failures))

    actual_extent = (
        float(transform[0]),
        float(transform[3]) + rows * float(transform[5]),
        float(transform[0]) + columns * float(transform[1]),
        float(transform[3]),
    )
    return {
        "driver": "GTiff",
        "columns": columns,
        "rows": rows,
        "band_count": 1,
        "data_type": "Float32",
        "nodata": float(nodata),
        "computed_min": float(minimum),
        "computed_max": float(maximum),
        "checksum": band.get("checksum"),
        "geotransform": [float(value) for value in transform],
        "actual_extent": list(actual_extent),
        "crs_present": True,
        "sidecars": [],
    }


def _extents_intersect(bounds: dict[str, Any], extent: Sequence[float]) -> bool:
    return not (
        float(bounds["max_x"]) <= extent[0]
        or float(bounds["min_x"]) >= extent[2]
        or float(bounds["max_y"]) <= extent[1]
        or float(bounds["min_y"]) >= extent[3]
    )


def _check_deadline(deadline: Optional[float], step: str) -> None:
    """Raise ``TimeoutExpired`` once the export's monotonic ``deadline`` passes."""
    if deadline is not None and time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired([step], 0)


def _count_valid_cells(
    path: Path, extent: Sequence[float], deadline: Optional[float] = None
) -> int:
    """Count valid full-resolution cells of one raster inside ``extent``."""
    import numpy as np
    import rasterio
    from rasterio.windows import Window

    with rasterio.open(path) as dataset:
        transform = dataset.transform
        if transform.b != 0 or transform.d != 0:
            raise ValueError("rotated source rasters are not scanned")
        inverse = ~transform
        col_a, row_a = inverse @ (extent[0], extent[3])
        col_b, row_b = inverse @ (extent[2], extent[1])
        col0 = max(0, int(math.floor(min(col_a, col_b))))
        col1 = min(dataset.width, int(math.ceil(max(col_a, col_b))))
        row0 = max(0, int(math.floor(min(row_a, row_b))))
        row1 = min(dataset.height, int(math.ceil(max(row_a, row_b))))
        if col1 <= col0 or row1 <= row0:
            return 0
        width = col1 - col0
        rows_per_read = max(1, _COVERAGE_SCAN_CELLS_PER_READ // width)
        for start in range(row0, row1, rows_per_read):
            _check_deadline(deadline, "terrain-coverage-scan")
            height = min(rows_per_read, row1 - start)
            block = dataset.read(
                1, window=Window(col0, start, width, height), masked=True
            )
            valid = ~np.ma.getmaskarray(block)
            data = np.ma.getdata(block)
            if np.issubdtype(data.dtype, np.floating):
                # Integer rasters have no non-finite values (and cannot hold NaN).
                valid &= np.isfinite(data)
            count = int(valid.sum())
            if count:
                # One valid cell is enough to refute an empty window.
                return count
    return 0


def check_extent_source_coverage(
    sources: Sequence[dict[str, Any]],
    extent: Sequence[float],
    *,
    deadline: Optional[float] = None,
) -> dict[str, Any]:
    """Scan registered terrain sources for valid cells inside ``extent``.

    Every source whose extent intersects the window is read at full
    resolution until a valid (unmasked, finite) cell is found. With a
    ``deadline`` (``time.monotonic()`` value), the scan raises
    ``subprocess.TimeoutExpired`` once it passes.

    Returns:
        dict: ``status`` is ``"empty"`` (every intersecting source was read
        and holds no valid cell, or no source intersects), ``"has_data"``,
        or ``"unconfirmed"`` (rasterio is unavailable or a source could not
        be read). ``sources`` lists the per-source outcome.
    """
    report: dict[str, Any] = {
        "extent": [float(value) for value in extent],
        "status": "unconfirmed",
        "sources": [],
    }
    import importlib.util

    if importlib.util.find_spec("rasterio") is None:
        report["reason"] = "rasterio is not installed"
        return report
    unreadable = False
    found = False
    for source in sources:
        entry: dict[str, Any] = {
            "index": source.get("index"),
            "filename": source.get("filename"),
            "intersects": _extents_intersect(source.get("extent") or {}, extent),
        }
        if entry["intersects"]:
            try:
                _check_deadline(deadline, "terrain-coverage-scan")
                path = _normalize_host_path(
                    str(source["filename"]),
                    None if deadline is None else max(0.001, deadline - time.monotonic()),
                )
                entry["valid_cells"] = _count_valid_cells(path, extent, deadline)
                found = found or entry["valid_cells"] > 0
            except subprocess.TimeoutExpired:
                raise
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                unreadable = True
        report["sources"].append(entry)
        if found:
            break
    if found:
        report["status"] = "has_data"
    elif unreadable:
        report["status"] = "unconfirmed"
        report["reason"] = "one or more intersecting sources could not be read"
    else:
        report["status"] = "empty"
    return report


def _rasmap_projection_wkt(rasmap_path: Path) -> str:
    """Return the CRS RAS Mapper exports with: the .rasmap projection file."""
    from ..hdf.HdfUtils import CRS_EVIDENCE_FOUND, HdfUtils

    for item in HdfUtils.collect_rasmap_crs_evidence(rasmap_path):
        if item.source == "rasmap_projection":
            if item.status == CRS_EVIDENCE_FOUND and item.wkt:
                return item.wkt
            raise RuntimeError(
                "Cannot write an all-nodata terrain: the .rasmap projection "
                f"file gives no CRS ({item.status}: {item.detail or item.path})"
            )
    raise RuntimeError(
        "Cannot write an all-nodata terrain: the .rasmap names no projection file"
    )


def write_nodata_geotiff(
    path: Union[str, Path],
    snapped_extent: Sequence[float],
    cell_size: float,
    columns: int,
    rows: int,
    crs_wkt: str,
    nodata: float = EMPTY_EXTENT_NODATA_VALUE,
    *,
    deadline: Optional[float] = None,
) -> dict[str, Any]:
    """Write and verify an all-nodata Float32 GeoTIFF on the export grid.

    With a ``deadline`` (``time.monotonic()`` value), the write raises
    ``subprocess.TimeoutExpired`` once it passes.
    """
    path = Path(path)
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    transform = from_origin(snapped_extent[0], snapped_extent[3], cell_size, cell_size)
    profile = {
        "driver": "GTiff",
        "width": columns,
        "height": rows,
        "count": 1,
        "dtype": "float32",
        "crs": crs_wkt,
        "transform": transform,
        "nodata": nodata,
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
        "compress": "deflate",
        "BIGTIFF": "IF_SAFER",
    }
    rows_per_write = max(1, _COVERAGE_SCAN_CELLS_PER_READ // columns)
    with rasterio.Env(GDAL_PAM_ENABLED="NO"):
        with rasterio.open(path, "w", **profile) as dataset:
            for start in range(0, rows, rows_per_write):
                _check_deadline(deadline, "terrain-nodata-write")
                height = min(rows_per_write, rows - start)
                dataset.write(
                    np.full((height, columns), nodata, dtype="float32"),
                    1,
                    window=Window(0, start, columns, height),
                )
        with rasterio.open(path) as dataset:
            failures = []
            if (dataset.width, dataset.height) != (columns, rows):
                failures.append("size does not match the export grid")
            if dataset.crs is None:
                failures.append("coordinate reference system is missing")
            if dataset.dtypes[0] != "float32" or dataset.nodata != nodata:
                failures.append("band type or nodata does not match")
            if not dataset.transform.almost_equals(transform):
                failures.append("geotransform does not match the export grid")
    unexpected = [str(item) for item in _terrain_sidecar_paths(path) if item.exists()]
    if unexpected:
        failures.append("unexpected sidecars: " + ", ".join(unexpected))
    if failures:
        raise RuntimeError("All-nodata GeoTIFF validation failed: " + "; ".join(failures))
    return {
        "driver": "GTiff",
        "columns": columns,
        "rows": rows,
        "band_count": 1,
        "data_type": "Float32",
        "nodata": float(nodata),
        "computed_min": None,
        "computed_max": None,
        "checksum": None,
        "geotransform": list(transform.to_gdal()),
        "actual_extent": [float(value) for value in snapped_extent],
        "crs_present": True,
        "sidecars": [],
        "empty_extent": True,
        "valid_cell_count": 0,
        "writer": "ras-commander all-nodata output replacing the failed RAS Mapper export",
    }


def _resolve_empty_window(
    error: TerrainHelperError, check: dict[str, Any], empty_extent: str
) -> None:
    """Re-raise RAS Mapper's statistics error with a confirmed classification.

    Returns only when the window is confirmed empty and the caller asked for
    an all-nodata output.
    """
    native = str(error)
    if check["status"] == "has_data":
        raise TerrainHelperError(
            f"{native}\nThe source coverage scan found valid terrain cells in "
            "the export window, so this is not an empty-window failure.",
            FAILURE_NATIVE_ERROR,
            error.invocation,
        ) from error
    if check["status"] != "empty":
        raise TerrainHelperError(
            "RAS Mapper could not compute statistics for the export window, which "
            "usually means the window holds no terrain data, but source coverage "
            f"could not be confirmed ({check.get('reason', 'unknown reason')}).\n"
            f"{native}",
            FAILURE_EMPTY_EXTENT_UNCONFIRMED,
            error.invocation,
        ) from error
    if empty_extent != "nodata":
        raise TerrainHelperError(
            "No terrain data in the requested extent: no registered terrain "
            f"source has a valid cell inside {check['extent']}. Pass "
            "empty_extent='nodata' to write an all-nodata GeoTIFF instead.\n"
            f"RAS Mapper reported: {native}",
            FAILURE_EMPTY_EXTENT,
            error.invocation,
        ) from error


def _terrain_sidecar_paths(tif_path: Path) -> list[Path]:
    """Return every owned sidecar spelling rejected by semantic validation."""
    candidates = [
        Path(str(tif_path) + suffix)
        for suffix in (".aux.xml", ".ovr", ".tfw", ".prj")
    ]
    candidates.extend(
        tif_path.with_suffix(suffix)
        for suffix in (".aux.xml", ".ovr", ".tfw", ".prj")
    )
    return list(dict.fromkeys(candidates))


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, pd.DataFrame):
        return value.to_dict(orient="records")
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _receipt_payload(
    result: TerrainExportResult,
    project_path: Path,
    rasmap_path: Path,
    hecras_version: str,
    helper_response: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    fields = asdict(result)
    fields.pop("source_inventory", None)
    return {
        "schema_version": SCHEMA_VERSION,
        "operation": "rasmapper_terrain_export",
        "status": "success" if result.success else "failed",
        "project_path": str(project_path),
        "rasmap_path": str(rasmap_path),
        "hecras_version": hecras_version,
        "result": _json_safe(fields),
        "sources": _json_safe(result.source_inventory),
        "native_helper": _json_safe(helper_response or {}),
    }


def _write_receipt_atomic(path: Path, payload: dict[str, Any]) -> Path:
    partial = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".partial")
    try:
        partial.write_text(
            json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        os.replace(partial, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()
    return path


def _cleanup_stage(stage: Path) -> None:
    """Remove only the uniquely named task-local stage owned by this call."""
    if not stage.name.startswith(".ras-terrain-export-"):
        raise RuntimeError(f"Refusing to clean unexpected terrain stage: {stage}")
    gdal_view = stage / "GDAL"
    if gdal_view.is_symlink():
        gdal_view.unlink()
    elif platform.system() == "Windows" and gdal_view.exists():
        os.rmdir(gdal_view)
    release_native_sessions(stage)
    shutil.rmtree(stage, ignore_errors=False)


def _remaining_timeout(timeout: Optional[float], started: float) -> Optional[float]:
    if timeout is None:
        return None
    return timeout - (time.monotonic() - started)


def _matching_project(ras_object: Any, release: str) -> Any:
    """``ras_object`` when its runtime is ``release``, else ``None``."""
    from ..RasPrj import RasPrj

    if not isinstance(ras_object, RasPrj) or not getattr(ras_object, "initialized", False):
        return None
    try:
        matches = _rasprj_runtime_key(ras_object) == _hecras_version_key(release)
    except ValueError:
        return None
    return ras_object if matches else None


def prepare_modification_tin(
    rasmap_path: Path,
    terrain_hdf: Path,
    layer_name: str,
    release: str,
    operation: str,
    stage: Path,
    timeout: Optional[float] = None,
    ras_object: Any = None,
) -> dict[str, Any]:
    """Build the release-specific development TIN for a qualified modification layer.

    ``ras_object``'s ``Ras.exe`` is used when that project runs ``release``.
    For any other release the installed HEC-RAS is located by version, because
    the caller may reproduce a release other than the project's own.

    Raises:
        subprocess.TimeoutExpired: ``timeout`` ran out while staging or running.
    """
    if timeout is not None:
        if isinstance(timeout, bool):
            raise ValueError("timeout must be finite and positive")
        timeout = float(timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
    started = time.monotonic()
    from ..RasMap import RasMap

    # Links and relative paths are resolved, as the registered path is below.
    rasmap_path = Path(rasmap_path).absolute()
    terrain_hdf = Path(terrain_hdf).absolute()
    stage = Path(stage).absolute()
    _, hecras_source, wine_config = _resolve_hecras_source(
        release, _matching_project(ras_object, release)
    )
    terrains = RasMap.list_terrain_layers(rasmap_path)
    selected = [
        row for _, row in terrains.iterrows()
        if row.get("resolved_path")
        and Path(row["resolved_path"]).resolve() == terrain_hdf.resolve()
    ]
    if len(selected) != 1:
        raise ValueError("Preparing a terrain modification requires one matching registered terrain")
    stage.mkdir()
    helper, hecras_dir, run_config = _stage_runtime(
        stage, hecras_source, wine_config, _remaining_timeout(timeout, started)
    )
    response = _run_helper(
        helper, hecras_dir, run_config,
        {"schema_version": SCHEMA_VERSION, "operation": operation,
         "rasmap_path": _helper_path(rasmap_path), "terrain_hdf_path": _helper_path(terrain_hdf),
         "terrain_name": str(selected[0]["name"]), "layer_name": layer_name},
        stage, _remaining_timeout(timeout, started),
    )
    return response["prepared_tin"]


def export_rasmapper_terrain(
    ras_project_path: Union[str, Path],
    output_tif: Union[str, Path],
    terrain_name: Optional[str] = None,
    extent: Optional[Sequence[float]] = None,
    downsample_factor: int = 1,
    rasterize_modifications: bool = True,
    overwrite: bool = False,
    timeout_seconds: float = 1800.0,
    hecras_version: Optional[str] = None,
    ras_object: Any = None,
    receipt_path: Optional[Union[str, Path]] = None,
    empty_extent: str = "fail",
) -> TerrainExportResult:
    """Implement the public supervised export contract used by ``RasTerrain``."""
    started = time.monotonic()
    factor = validate_downsample_factor(downsample_factor)
    requested_extent = normalize_extent(extent)
    if not isinstance(rasterize_modifications, bool):
        raise ValueError("rasterize_modifications must be boolean")
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be boolean")
    if empty_extent not in EMPTY_EXTENT_OPTIONS:
        raise ValueError(
            f"empty_extent must be one of {EMPTY_EXTENT_OPTIONS}, got {empty_extent!r}"
        )
    if empty_extent == "nodata":
        from .._optional_deps import require_module

        require_module("rasterio", "writing an all-nodata terrain export")
    timeout = float(timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_seconds must be finite and positive")

    # Reject unsupported RasPrj/runtime context before creating output folders,
    # enumerating terrain data, or starting a native helper.
    resolve_supported_hecras_version(hecras_version, ras_object)

    project_input = _normalize_host_path(ras_project_path)
    output = _normalize_host_path(output_tif).absolute()
    if output.suffix.lower() not in {".tif", ".tiff"}:
        raise ValueError("output_tif must have a .tif or .tiff extension")
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt = (
        _normalize_host_path(receipt_path).absolute()
        if receipt_path is not None
        else Path(str(output) + ".receipt.json")
    )
    if output == receipt:
        raise ValueError("receipt_path must differ from output_tif")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    for protected in (output, receipt):
        if protected.exists() and not overwrite:
            raise FileExistsError(f"Refusing to overwrite existing file: {protected}")

    from .. import _land_classification_helper as _lch
    from ..RasMap import RasMap

    project_paths = _lch.resolve_project_paths(project_input)
    rasmap_path = Path(project_paths.rasmap_path).absolute()
    if not rasmap_path.is_file():
        raise FileNotFoundError(f"RAS Mapper file not found: {rasmap_path}")
    layers = RasMap.list_terrain_layers(project_input, ras_object=ras_object)
    terrain_row = select_terrain_row(layers, terrain_name)
    selected_name = str(terrain_row["name"])
    terrain_hdf = (
        Path(str(terrain_row["resolved_path"]))
        if terrain_row.get("resolved_path")
        else None
    )
    version, hecras_source, wine_config = _resolve_hecras_source(
        hecras_version, ras_object
    )

    stage = output.parent / (".ras-terrain-export-" + uuid.uuid4().hex)
    stage.mkdir(parents=False, exist_ok=False)
    partial_tif = output.with_name(
        "." + output.stem + "." + uuid.uuid4().hex + ".partial" + output.suffix
    )
    result = TerrainExportResult(
        success=False,
        output_path=output,
        receipt_path=receipt,
        terrain_name=selected_name,
        terrain_hdf_path=terrain_hdf,
        requested_extent=requested_extent,
        downsample_factor=factor,
        rasterize_modifications=rasterize_modifications,
    )
    invocations = result.helper_invocations
    helper_response: Optional[dict[str, Any]] = None
    promoted = False
    receipt_promoted = False
    commit_finalized = False
    success_receipt_partial: Optional[Path] = None
    output_existed_before = output.exists()
    receipt_existed_before = receipt.exists()
    output_backup = stage / ("previous" + output.suffix)
    receipt_backup = receipt.with_name(
        "." + receipt.name + "." + uuid.uuid4().hex + ".backup"
    )

    try:
        remaining = timeout - (time.monotonic() - started)
        helper, hecras_dir, run_config = _stage_runtime(
            stage, hecras_source, wine_config, remaining
        )
        inspect_request = {
            "schema_version": SCHEMA_VERSION,
            "operation": "inspect",
            "rasmap_path": _helper_path(rasmap_path),
            "terrain_name": selected_name,
        }
        remaining = timeout - (time.monotonic() - started)
        inspection = _run_helper(
            helper,
            hecras_dir,
            run_config,
            inspect_request,
            stage,
            remaining,
            invocations=invocations,
        )
        sources = inspection["sources"]
        authoritative, native_cell = select_authoritative_source(sources)
        source_extent = authoritative.get("extent") or {}
        origin_x = float(source_extent["min_x"])
        origin_y = float(source_extent["max_y"])
        terrain_extent_data = inspection.get("terrain_extent") or {}
        terrain_extent = (
            float(terrain_extent_data["min_x"]),
            float(terrain_extent_data["min_y"]),
            float(terrain_extent_data["max_x"]),
            float(terrain_extent_data["max_y"]),
        )
        export_extent = requested_extent or terrain_extent
        if (
            export_extent[2] <= terrain_extent[0]
            or export_extent[0] >= terrain_extent[2]
            or export_extent[3] <= terrain_extent[1]
            or export_extent[1] >= terrain_extent[3]
        ):
            raise ValueError("Requested extent does not intersect the registered terrain")
        output_cell = native_cell * factor
        snapped, columns, rows = snap_extent_to_grid(
            export_extent, origin_x, origin_y, output_cell
        )
        invocation = vendor_invocation_extent(snapped, output_cell)

        source_records = []
        for source in sources:
            record = dict(source)
            bounds = record.get("extent") or {}
            record["intersects_output"] = not (
                float(bounds["max_x"]) <= snapped[0]
                or float(bounds["min_x"]) >= snapped[2]
                or float(bounds["max_y"]) <= snapped[1]
                or float(bounds["min_y"]) >= snapped[3]
            )
            record["authoritative_grid"] = (
                int(record["index"]) == int(authoritative["index"])
            )
            source_records.append(record)
        result.source_inventory = pd.DataFrame(source_records)
        result.native_cell_size = native_cell
        result.output_cell_size = output_cell
        result.snapped_extent = snapped

        export_request = {
            "schema_version": SCHEMA_VERSION,
            "operation": "export",
            "rasmap_path": _helper_path(rasmap_path),
            "terrain_name": selected_name,
            "output_path": _helper_path(partial_tif),
            "invocation_extent": list(invocation),
            "cell_size": output_cell,
            "rasterize_modifications": rasterize_modifications,
        }
        remaining = timeout - (time.monotonic() - started)
        try:
            helper_response = _run_helper(
                helper,
                hecras_dir,
                run_config,
                export_request,
                stage,
                remaining,
                invocations=invocations,
                expected_output=partial_tif,
            )
        except TerrainHelperError as exc:
            if exc.failure_kind != FAILURE_EMPTY_EXTENT_UNCONFIRMED:
                raise
            helper_response = exc.invocation.get("response")
            result.empty_extent_check = check_extent_source_coverage(
                source_records, snapped, deadline=started + timeout
            )
            _resolve_empty_window(exc, result.empty_extent_check, empty_extent)
            # Confirmed empty and the caller opted in: replace RAS Mapper's
            # failed partial with an all-nodata GeoTIFF on the export grid.
            for owned in [partial_tif, *_terrain_sidecar_paths(partial_tif)]:
                with contextlib.suppress(FileNotFoundError):
                    owned.unlink()
            result.validation = write_nodata_geotiff(
                partial_tif,
                snapped,
                output_cell,
                columns,
                rows,
                _rasmap_projection_wkt(rasmap_path),
                deadline=started + timeout,
            )
            result.empty_extent = True
            result.messages.append(
                "No terrain data in the export window (source coverage scan "
                "confirmed 0 valid cells); wrote an all-nodata GeoTIFF as "
                "requested by empty_extent='nodata'."
            )
            logger.warning(
                "Terrain export window has no terrain data; wrote all-nodata output"
            )
        else:
            result.messages = [
                f"{item.get('type', 'Message')}: {item.get('message', '')}"
                for item in helper_response.get("messages", [])
            ]
            remaining = timeout - (time.monotonic() - started)
            info = _run_gdalinfo(
                partial_tif, hecras_dir, run_config, stage, remaining
            )
            result.validation = validate_output_semantics(
                info, partial_tif, snapped, output_cell, columns, rows
            )
        for item in invocations:
            if item.get("status") == "success_nonzero_exit":
                result.messages.append(
                    f"Terrain helper {item['operation']} reported success but "
                    f"exited with code {item['exit_code']}; its output passed "
                    "validation and was kept."
                )
        # Nothing is committed after the deadline (the empty-window path does
        # its own scan and write after the helper returns).
        _check_deadline(started + timeout, "terrain-export-commit")
        result.success = True
        result.elapsed_seconds = time.monotonic() - started
        payload = _receipt_payload(
            result, project_input.absolute(), rasmap_path, version, helper_response
        )
        success_receipt_partial = receipt.with_name(
            "." + receipt.name + "." + uuid.uuid4().hex + ".partial"
        )
        success_receipt_partial.write_text(
            json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        if not overwrite:
            for protected in (output, receipt):
                if protected.exists():
                    raise FileExistsError(
                        f"A protected output appeared during export: {protected}"
                    )
        if overwrite and output_existed_before:
            os.replace(output, output_backup)
        if overwrite and receipt_existed_before:
            os.replace(receipt, receipt_backup)
        os.replace(partial_tif, output)
        promoted = True
        os.replace(success_receipt_partial, receipt)
        success_receipt_partial = None
        receipt_promoted = True
        commit_finalized = True
        for label, backup in (
            ("TIFF", output_backup),
            ("receipt", receipt_backup),
        ):
            try:
                backup.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                message = (
                    f"Terrain export committed, but the stale {label} backup "
                    f"could not be removed: {backup} ({exc})"
                )
                result.messages.append(message)
                logger.warning(message)
        return result
    except subprocess.TimeoutExpired as exc:
        result.success = False
        result.timed_out = True
        result.error = f"Native terrain export timed out after {timeout:.1f} seconds"
        result.failure_kind = FAILURE_TIMEOUT
        result.messages.append(str(exc))
    except TerrainHelperError as exc:
        result.success = False
        result.error = str(exc)
        result.failure_kind = exc.failure_kind
        logger.error(
            "Native RAS Mapper terrain export failed (%s): %s", exc.failure_kind, exc
        )
        logger.debug("Native terrain export failure", exc_info=True)
    except Exception as exc:
        result.success = False
        result.error = str(exc)
        result.failure_kind = FAILURE_ERROR
        logger.error("Native RAS Mapper terrain export failed: %s", exc)
        logger.debug("Native terrain export failure", exc_info=True)
    finally:
        result.elapsed_seconds = time.monotonic() - started
        with contextlib.suppress(FileNotFoundError):
            partial_tif.unlink()
        for sidecar in _terrain_sidecar_paths(partial_tif):
            with contextlib.suppress(FileNotFoundError):
                sidecar.unlink()
        if success_receipt_partial is not None:
            with contextlib.suppress(FileNotFoundError):
                success_receipt_partial.unlink()
        if not commit_finalized:
            if promoted:
                with contextlib.suppress(OSError):
                    output.unlink()
            if output_backup.exists():
                os.replace(output_backup, output)
            if receipt_backup.exists():
                with contextlib.suppress(OSError):
                    receipt.unlink()
                os.replace(receipt_backup, receipt)
            if promoted and not receipt_promoted:
                result.success = False
                result.error = (
                    "Output promotion was rolled back because receipt promotion failed"
                )
        if not result.success:
            try:
                failure_receipt = receipt
                if receipt_existed_before or receipt.exists():
                    failure_receipt = receipt.with_name(
                        receipt.name + ".failed." + uuid.uuid4().hex + ".json"
                    )
                    result.receipt_path = failure_receipt
                payload = _receipt_payload(
                    result, project_input.absolute(), rasmap_path, version, helper_response
                )
                _write_receipt_atomic(failure_receipt, payload)
            except Exception as receipt_error:
                result.messages.append(f"Could not write failure receipt: {receipt_error}")
        if stage.exists():
            try:
                _cleanup_stage(stage)
            except Exception:
                logger.warning("Could not completely remove terrain export stage %s", stage)
                logger.debug("Terrain stage cleanup failed", exc_info=True)
    return result


__all__ = [
    "ALLOWED_DOWNSAMPLE_FACTORS",
    "EMPTY_EXTENT_OPTIONS",
    "TerrainHelperError",
    "check_extent_source_coverage",
    "classify_helper_failure",
    "export_rasmapper_terrain",
    "normalize_extent",
    "run_owned_process",
    "select_authoritative_source",
    "select_terrain_row",
    "snap_extent_to_grid",
    "validate_downsample_factor",
    "validate_helper_request",
    "validate_helper_response",
    "validate_output_semantics",
    "vendor_invocation_extent",
    "write_nodata_geotiff",
]
