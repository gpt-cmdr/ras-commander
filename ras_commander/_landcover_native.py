"""Version-aware native RASMapper land-cover authoring.

HEC-RAS owns both the classification raster layout and the companion HDF
schema.  This module deliberately delegates those artifacts to
``LandCoverComputable`` instead of attempting to reproduce them with rasterio
and h5py.
"""

from __future__ import annotations

import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional, Union
from uuid import uuid4

import h5py
import numpy as np
import pandas as pd

from .dotnet.clr_bootstrap import find_hecras_install, load_clr
from .LoggingConfig import get_logger
from .RasUtils import RasUtils
from .fast_hdf import read_attr, read_typed
from ._rasprocess_messages import native_failure_message
from ._spatial_extent import _normalize_extent_bounds

logger = get_logger(__name__)

_RAS5_SCRIPT = Path(__file__).resolve().parent / "native" / "InvokeRas5LandCover.ps1"
_RAS5_GEOMETRY_SCRIPT = (
    Path(__file__).resolve().parent / "native" / "InvokeRas5GeometryLandCover.ps1"
)
_NODATA_NAME = "NoData"
_NODATA_ID = 0
_NODATA_MANNINGS = float(np.finfo(np.float32).max)
_SIDECAR_EDIT_LOCK = threading.RLock()


@dataclass(frozen=True)
class LandCoverSanitizationResult:
    """Verified outcome of the qualified native land-cover label repair."""

    landcover_hdf_path: Path
    companion_tiff_paths: tuple[Path, ...]
    backup_path: Path
    hecras_version: str
    schema_version_before: str
    schema_version_after: str
    class_ids: tuple[int, ...]
    classes_before: dict[int, dict[str, Any]]
    classes_after: dict[int, dict[str, Any]]
    renames: tuple[dict[str, Any], ...]
    tiff_sha256_before: tuple[str, ...]
    tiff_sha256_after: tuple[str, ...]
    rollback_performed: bool = False


@contextmanager
def _sidecar_transaction(sidecar_hdf_path: Path):
    """Back up and restore one RAS-owned sidecar around a native edit."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    unique_suffix = uuid4().hex[:8]
    durable_backup_path = sidecar_hdf_path.with_name(
        f"{sidecar_hdf_path.stem}.native_parameters."
        f"{timestamp}_{unique_suffix}.backup{sidecar_hdf_path.suffix}"
    )
    native_backup_path = sidecar_hdf_path.with_name(
        f"{sidecar_hdf_path.stem}.backup.hdf"
    )

    with _SIDECAR_EDIT_LOCK:
        shutil.copy2(sidecar_hdf_path, durable_backup_path)
        with tempfile.NamedTemporaryFile(
            prefix=f".{sidecar_hdf_path.stem}.native_parameters.",
            suffix=sidecar_hdf_path.suffix,
            dir=sidecar_hdf_path.parent,
            delete=False,
        ) as snapshot_file:
            snapshot_path = Path(snapshot_file.name)
        shutil.copy2(sidecar_hdf_path, snapshot_path)

        native_backup_snapshot: Optional[Path] = None
        if native_backup_path.exists():
            with tempfile.NamedTemporaryFile(
                prefix=f".{sidecar_hdf_path.stem}.native_backup.",
                suffix=sidecar_hdf_path.suffix,
                dir=sidecar_hdf_path.parent,
                delete=False,
            ) as native_snapshot_file:
                native_backup_snapshot = Path(native_snapshot_file.name)
            shutil.copy2(native_backup_path, native_backup_snapshot)

        try:
            yield durable_backup_path
        except BaseException:
            try:
                shutil.copy2(snapshot_path, sidecar_hdf_path)
                if native_backup_snapshot is not None:
                    shutil.copy2(native_backup_snapshot, native_backup_path)
                elif native_backup_path.exists():
                    native_backup_path.unlink()
            except Exception as restore_error:
                raise RuntimeError(
                    "Native sidecar edit failed and automatic rollback also "
                    f"failed. Restore {sidecar_hdf_path} from "
                    f"{durable_backup_path}: {restore_error}"
                ) from restore_error
            raise
        finally:
            snapshot_path.unlink(missing_ok=True)
            if native_backup_snapshot is not None:
                native_backup_snapshot.unlink(missing_ok=True)


@contextmanager
def _companion_tiff_transaction(tiff_path: Path):
    """Restore one exact companion TIFF if a sidecar edit postcondition fails."""
    with tempfile.NamedTemporaryFile(
        prefix=f".{tiff_path.stem}.native_sanitize.",
        suffix=tiff_path.suffix,
        dir=tiff_path.parent,
        delete=False,
    ) as snapshot_file:
        snapshot_path = Path(snapshot_file.name)
    shutil.copy2(tiff_path, snapshot_path)
    try:
        yield
    except BaseException:
        shutil.copy2(snapshot_path, tiff_path)
        raise
    finally:
        snapshot_path.unlink(missing_ok=True)


def _major_version(version: str) -> int:
    try:
        return int(str(version).strip().split(".", 1)[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid HEC-RAS version: {version!r}") from exc


def _decode_hdf_attribute(value: Any) -> str:
    """Return a normalized text representation of an HDF attribute."""
    if value is None:
        return ""
    if isinstance(value, (bytes, np.bytes_)):
        return value.decode("utf-8", errors="replace").strip("\x00").strip()
    return str(value).strip("\x00").strip()


def _attribute_is_true(value: Any) -> bool:
    """Interpret the scalar encodings HEC-RAS uses for boolean attributes."""
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    return _decode_hdf_attribute(value).lower() in {"1", "true", "yes"}


def _validate_property_tables_postcondition(
    geometry_hdf_path: Union[str, Path],
) -> None:
    """Require complete, structurally paired native property-table outputs."""
    geometry_hdf_path = RasUtils.safe_resolve(Path(geometry_hdf_path))
    with h5py.File(geometry_hdf_path, "r") as hdf:
        geometry = hdf.get("Geometry")
        if not isinstance(geometry, h5py.Group):
            raise RuntimeError(
                "Native property-table computation did not leave a /Geometry group."
            )
        if not _attribute_is_true(read_attr(geometry, "Complete Geometry", None)):
            raise RuntimeError(
                "Native property-table computation did not mark geometry complete."
            )

        flow_areas = geometry.get("2D Flow Areas")
        if flow_areas is None:
            return
        if not isinstance(flow_areas, h5py.Group):
            raise RuntimeError(
                "Native property-table computation left /Geometry/2D Flow Areas "
                "as a non-group object."
            )

        incomplete: list[str] = []
        checked_areas = 0
        required_pairs = (
            ("Cells Volume Elevation Info", "Cells Volume Elevation Values"),
            ("Faces Area Elevation Info", "Faces Area Elevation Values"),
        )
        for area_name, area in flow_areas.items():
            if not isinstance(area, h5py.Group):
                continue
            checked_areas += 1
            for info_name, values_name in required_pairs:
                info = area.get(info_name)
                values = area.get(values_name)
                base = f"Geometry/2D Flow Areas/{area_name}"
                if not isinstance(info, h5py.Dataset):
                    incomplete.append(f"{base}/{info_name}")
                if not isinstance(values, h5py.Dataset):
                    incomplete.append(f"{base}/{values_name}")
                if (
                    isinstance(info, h5py.Dataset)
                    and isinstance(values, h5py.Dataset)
                    and (info.size == 0 or values.size == 0)
                ):
                    incomplete.append(f"{base}/{info_name}|{values_name} (empty)")

        if checked_areas and incomplete:
            raise RuntimeError(
                "Native property-table computation returned without required "
                "2D hydraulic arrays: "
                + ", ".join(incomplete)
            )


def _native_extent(
    restrict_to_extent: Any,
    *,
    buffer_distance: float,
    extent_cls: Any,
) -> Any:
    if restrict_to_extent is None:
        if float(buffer_distance) != 0.0:
            raise ValueError(
                "buffer_distance requires restrict_to_extent; there is no "
                "authoritative polygon to buffer."
            )
        return None

    left, bottom, right, top = _normalize_extent_bounds(
        restrict_to_extent,
        buffer_distance=buffer_distance,
        parameter_name="restrict_to_extent",
    )
    # RasMapperLib.Extent uses the non-GIS constructor order
    # (maxX, minX, maxY, minY).
    return extent_cls(right, left, top, bottom)


def _native_rows(classification_df: pd.DataFrame) -> list[dict[str, Any]]:
    rows = [
        {
            "source_value": 0,
            "class_id": _NODATA_ID,
            "class_name": _NODATA_NAME,
            "mannings_n": _NODATA_MANNINGS,
            "percent_impervious": 0.0,
        }
    ]
    for row in classification_df.itertuples(index=False):
        source_value = row.source_value
        if isinstance(source_value, np.generic):
            source_value = source_value.item()
        rows.append(
            {
                "source_value": source_value,
                "class_id": int(row.class_id),
                "class_name": str(row.class_name),
                "mannings_n": float(row.mannings_n),
                "percent_impervious": float(row.percent_impervious),
            }
        )
    return rows


def _initialize_shared_projection(rasmap_path: Path) -> None:
    from RasMapperLib import RASMapperCom, SharedData  # type: ignore
    from System.Xml import XmlDocument  # type: ignore

    document = XmlDocument()
    document.Load(str(rasmap_path))
    srs_filename = RASMapperCom.GetSRSFromRasmapDoc(document, str(rasmap_path))
    if not srs_filename or not Path(str(srs_filename)).exists():
        raise RuntimeError(
            f"RASMapper could not resolve the project projection from {rasmap_path}"
        )
    SharedData.SRSFilename = str(srs_filename)
    if SharedData.SRSProjection is None:
        raise RuntimeError(f"RASMapper could not load project projection {srs_filename}")


def _populate_modern_input_mapping(
    landcover_file: Any,
    rows: list[dict[str, Any]],
    *,
    source_field: Optional[str],
) -> tuple[Any, Any]:
    from System import Array, Int32, String  # type: ignore

    if source_field:
        landcover_file.SelectedIdentifierColumn = str(source_field)

    landcover_file.ValueToOutput.Rows.Clear()
    mapped_source_values = {
        str(row["source_value"]) for row in rows if row["class_id"] != _NODATA_ID
    }

    # RASMapper treats zero (or the reported raster NoData value) as its
    # explicit NoData classification even when the source TIFF has no GDAL
    # NoData metadata.
    if bool(landcover_file.IsRaster):
        nodata_source = str(int(landcover_file.NoDataValue))
        if nodata_source not in mapped_source_values:
            data_row = landcover_file.ValueToOutput.NewRow()
            data_row["Name Field"] = nodata_source
            data_row["Classification"] = _NODATA_NAME
            landcover_file.ValueToOutput.Rows.Add(data_row)

    for row in rows:
        if row["class_id"] == _NODATA_ID:
            continue
        data_row = landcover_file.ValueToOutput.NewRow()
        data_row["Name Field"] = str(row["source_value"])
        data_row["Classification"] = row["class_name"]
        landcover_file.ValueToOutput.Rows.Add(data_row)

    names = Array[String]([row["class_name"] for row in rows])
    ids = Array[Int32]([row["class_id"] for row in rows])
    landcover_file.SetNameIDMap(names, ids)
    return names, ids


def _create_modern_landcover(
    *,
    rasmap_path: Path,
    source_path: Path,
    classification_df: pd.DataFrame,
    cell_size: float,
    source_field: Optional[str],
    output_hdf_path: Path,
    restrict_to_extent: Any,
    buffer_distance: float,
    hecras_version: str,
) -> Path:
    install = find_hecras_install(hecras_version)
    load_clr(install)

    from RasMapperLib import (  # type: ignore
        Extent,
        LandCoverComputable,
        LandCoverFile,
        LandCoverLayer,
        LandCoverLayerHelper,
        SharedData,
    )
    from RasMapperLib.Progress import ConsoleDisplayProgress  # type: ignore
    from System import Array, Int32, Single  # type: ignore
    from System.Collections.Generic import List  # type: ignore
    from Utility.Progress import ProgressReporter  # type: ignore

    _initialize_shared_projection(rasmap_path)
    extent = _native_extent(
        restrict_to_extent,
        buffer_distance=buffer_distance,
        extent_cls=Extent,
    )
    rows = _native_rows(classification_df)

    source = LandCoverFile(str(source_path), extent, SharedData.SRSProjection)
    names, ids = _populate_modern_input_mapping(
        source,
        rows,
        source_field=source_field,
    )

    inputs = List[LandCoverFile]()
    inputs.Add(source)
    extras = List[Array[Single]]()
    extras.Add(Array[Single]([row["mannings_n"] for row in rows]))
    extras.Add(Array[Single]([row["percent_impervious"] for row in rows]))
    payload_columns = List[Int32]()
    payload_columns.Add(0)
    payload_columns.Add(1)

    computable = LandCoverComputable(
        str(output_hdf_path),
        float(cell_size),
        extent,
        inputs,
        names,
        ids,
        LandCoverLayerHelper.ManningsN(),
        extras,
        payload_columns,
    )

    # ConsoleDisplayProgress.Run is a stub in HEC-RAS 6.6/7.0.  Its display
    # methods are implemented, so drive the computable synchronously using the
    # same Initialize -> Run -> Complete lifecycle as ComputeWindow.
    display = ConsoleDisplayProgress()
    computable.Initialize(display)
    computable.Run(getattr(ProgressReporter, "None")())
    computable.Complete()
    if not bool(computable.Success()):
        raise RuntimeError("RASMapper LandCoverComputable reported failure.")

    loaded, layer, error = LandCoverLayer.TryLoadLayer(
        str(output_hdf_path),
        None,
        "",
        LandCoverLayer.LandCoverType.LandCover,
    )
    if not loaded or layer is None:
        raise RuntimeError(
            "RASMapper could not load its generated land-cover layer: "
            f"{error or '<no diagnostic>'}"
        )
    if (
        layer.Classification is None
        or layer.Parameters is None
        or layer.Resampler is None
    ):
        raise RuntimeError(
            "RASMapper generated an incomplete land-cover layer "
            "(classification, parameters, or resampler is missing)."
        )

    # Native UI code performs this save after LandCoverComputable. It converts
    # the V1 interchange arrays into the V2 compound Raster Map/Variables
    # layout and writes the attributes RASMapper later consumes.
    layer.Save()
    return RasUtils.safe_resolve(output_hdf_path)


def create_soils(
    *,
    rasmap_path: Union[str, Path],
    source_raster_path: Union[str, Path, list[Union[str, Path]]],
    raster_map_rows: list[tuple[int, str]],
    cell_size: float,
    output_hdf_path: Union[str, Path],
    hecras_version: str,
) -> Path:
    """Author a hydrologic-soils sidecar through the target RasMapperLib.

    Accept one source raster or a list of aligned tiles sharing the same class
    mapping. HEC-RAS creates and serializes one output TIFF/HDF pair.
    Individual sources above 100 million pixels raise before native loading
    to avoid an unattended modal prompt; tile or crop those sources first.
    """
    if _major_version(hecras_version) <= 5:
        raise NotImplementedError(
            "HEC-RAS 5.x has no hydrologic soils sidecar system. "
            "Use HEC-RAS 6.0 or newer for soils/infiltration authoring."
        )

    rasmap_path = RasUtils.safe_resolve(Path(rasmap_path))
    source_paths = (
        [source_raster_path] if isinstance(source_raster_path, (str, Path))
        else list(source_raster_path)
    )
    if not source_paths:
        raise ValueError("At least one soils source raster is required.")
    source_paths = [RasUtils.safe_resolve(Path(path)) for path in source_paths]
    output_hdf_path = RasUtils.safe_resolve(Path(output_hdf_path))
    if not rasmap_path.exists():
        raise FileNotFoundError(rasmap_path)
    for source_path in source_paths:
        if not source_path.exists():
            raise FileNotFoundError(source_path)
    if not math.isfinite(float(cell_size)) or float(cell_size) <= 0:
        raise ValueError("cell_size must be positive and finite.")

    normalized_rows: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    for class_id, class_name in raster_map_rows:
        class_id = int(class_id)
        class_name = str(class_name).strip()
        if class_id < 0:
            raise ValueError("Soils class IDs cannot be negative.")
        if not class_name:
            raise ValueError("Soils class names cannot be empty.")
        if class_id in seen_ids:
            raise ValueError(f"Duplicate soils class ID: {class_id}")
        if class_name in seen_names:
            raise ValueError(f"Duplicate soils class name: {class_name!r}")
        seen_ids.add(class_id)
        seen_names.add(class_name)
        normalized_rows.append(
            {
                "source_value": class_id,
                "class_id": class_id,
                "class_name": class_name,
            }
        )
    if not normalized_rows or 0 not in seen_ids:
        raise ValueError("Soils classes must include ID 0 for NoData.")

    # Native initialization shows a modal Continue prompt for an oversized
    # individual raster, which cannot be answered in a headless call.
    import rasterio
    for source_path in source_paths:
        with rasterio.open(source_path) as raster:
            if raster.width * raster.height > 100_000_000:
                raise ValueError(
                    "A soils source raster exceeds 100,000,000 pixels; tile or crop "
                    "each source below this limit and pass the aligned tiles as a list. "
                    "RasMap.add_soils_layer handles extent filtering and tiling for gSSURGO inputs."
                )

    install = find_hecras_install(hecras_version)
    load_clr(install)
    from RasMapperLib import (  # type: ignore
        LandCoverComputable,
        LandCoverFile,
        LandCoverLayer,
        LandCoverLayerHelper,
        SharedData,
    )
    from RasMapperLib.Progress import ConsoleDisplayProgress  # type: ignore
    from System import Array, Int32, Single  # type: ignore
    from System.Collections.Generic import List  # type: ignore
    from Utility.Progress import ProgressReporter  # type: ignore

    _initialize_shared_projection(rasmap_path)
    inputs = List[LandCoverFile]()
    for source_path in source_paths:
        source = LandCoverFile(str(source_path), None, SharedData.SRSProjection)
        names, ids = _populate_modern_input_mapping(
            source, normalized_rows, source_field=None,
        )
        inputs.Add(source)
    extras = List[Array[Single]]()
    payload_columns = List[Int32]()
    computable = LandCoverComputable(
        str(output_hdf_path),
        float(cell_size),
        None,
        inputs,
        names,
        ids,
        LandCoverLayerHelper.DefaultSoils(),
        extras,
        payload_columns,
    )
    display = ConsoleDisplayProgress()
    computable.Initialize(display)
    computable.Run(getattr(ProgressReporter, "None")())
    computable.Complete()
    if not bool(computable.Success()):
        raise RuntimeError("RASMapper soils LandCoverComputable reported failure.")

    loaded, layer, error = LandCoverLayer.TryLoadLayer(
        str(output_hdf_path),
        None,
        "",
        LandCoverLayer.LandCoverType.Soils,
    )
    if not loaded or layer is None:
        raise RuntimeError(
            "RASMapper could not load its generated soils layer: "
            f"{error or '<no diagnostic>'}"
        )
    if layer.Classification is None or layer.Resampler is None:
        raise RuntimeError(
            "RASMapper generated an incomplete soils layer "
            "(classification or resampler is missing)."
        )
    layer.Save()

    loaded, saved_layer, error = LandCoverLayer.TryLoadLayer(
        str(output_hdf_path),
        None,
        "",
        LandCoverLayer.LandCoverType.Soils,
    )
    if not loaded or saved_layer is None:
        raise RuntimeError(
            "RASMapper could not reload its saved soils layer: "
            f"{error or '<no diagnostic>'}"
        )
    saved = {
        int(class_id): str(class_name)
        for class_id, class_name in zip(
            saved_layer.GetIDs(),
            saved_layer.GetNames(),
            strict=False,
        )
    }
    expected = {
        int(row["class_id"]): str(row["class_name"])
        for row in normalized_rows
    }
    if saved != expected:
        raise RuntimeError(
            "RASMapper soils classification did not round-trip exactly: "
            f"expected {expected!r}, got {saved!r}"
        )
    return output_hdf_path


def _create_junction(junction: Path, target: Path) -> None:
    escaped_junction = str(junction).replace("'", "''")
    escaped_target = str(target).replace("'", "''")
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "New-Item -ItemType Junction "
                f"-Path '{escaped_junction}' "
                f"-Target '{escaped_target}' -Force | Out-Null"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not create the HEC-RAS 5.x GDAL junction: {result.stderr.strip()}"
        )


@contextmanager
def _ras5_host(install: Path):
    system_root = Path(os.environ.get("WINDIR", r"C:\Windows"))
    powershell_source = (
        system_root / "SysWOW64" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    if not powershell_source.exists():
        raise FileNotFoundError(
            "32-bit Windows PowerShell is required for HEC-RAS 5.x RasMapperLib."
        )

    with tempfile.TemporaryDirectory(prefix="ras_commander_ras5_") as temp_dir:
        temp_path = Path(temp_dir)
        host_dir = temp_path / "host"
        host_dir.mkdir()
        powershell_host = host_dir / "powershell.exe"
        shutil.copy2(powershell_source, powershell_host)
        config_source = powershell_source.with_suffix(".exe.config")
        if config_source.exists():
            shutil.copy2(config_source, host_dir / config_source.name)
        _create_junction(host_dir / "GDAL", install / "GDAL")
        yield temp_path, powershell_host


def _run_ras5_helper(
    *,
    install: Path,
    script_path: Path,
    config: dict[str, Any],
) -> subprocess.CompletedProcess[str]:
    if not script_path.exists():
        raise FileNotFoundError(f"Missing packaged RAS 5.x helper: {script_path}")
    with _ras5_host(install) as (temp_path, powershell_host):
        config_path = temp_path / "config.json"
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        return subprocess.run(
            [
                str(powershell_host),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                "-ConfigPath",
                str(config_path),
            ],
            cwd=install,
            capture_output=True,
            text=True,
            timeout=1800,
        )


def _create_legacy_landcover(
    *,
    rasmap_path: Path,
    source_path: Path,
    classification_df: pd.DataFrame,
    cell_size: float,
    source_field: Optional[str],
    output_hdf_path: Path,
    restrict_to_extent: Any,
    buffer_distance: float,
    hecras_version: str,
) -> Path:
    if platform.system() != "Windows":
        raise RuntimeError("HEC-RAS 5.x native land-cover authoring is Windows-only.")
    if int(classification_df["class_id"].max()) > 255:
        raise ValueError("HEC-RAS 5.x land-cover class IDs must fit in one byte.")

    install = find_hecras_install(hecras_version)
    rows = _native_rows(classification_df)
    bounds = (
        _normalize_extent_bounds(
            restrict_to_extent,
            buffer_distance=buffer_distance,
            parameter_name="restrict_to_extent",
        )
        if restrict_to_extent is not None
        else None
    )
    if bounds is None:
        try:
            import rasterio
            from rasterio.errors import RasterioIOError
        except ImportError as exc:
            raise ImportError(
                "rasterio is required to derive the source extent for HEC-RAS 5.x."
            ) from exc
        try:
            with rasterio.open(source_path) as source:
                bounds = tuple(float(value) for value in source.bounds)
        except RasterioIOError:
            try:
                import geopandas as gpd
            except ImportError as exc:
                raise ImportError(
                    "geopandas is required to derive a vector source extent "
                    "for HEC-RAS 5.x."
                ) from exc
            source_frame = gpd.read_file(source_path)
            bounds = tuple(float(value) for value in source_frame.total_bounds)

    left, bottom, right, top = bounds
    config = {
        "install": str(install),
        "rasmap": str(rasmap_path),
        "source": str(source_path),
        "source_field": str(source_field or ""),
        "output_hdf": str(output_hdf_path),
        "cell_size": float(cell_size),
        "extent": {
            "min_x": left,
            "min_y": bottom,
            "max_x": right,
            "max_y": top,
        },
        "classes": rows,
    }

    result = _run_ras5_helper(
        install=install,
        script_path=_RAS5_SCRIPT,
        config=config,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "HEC-RAS 5.x native land-cover authoring failed: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return RasUtils.safe_resolve(output_hdf_path)


def validate_native_landcover(
    output_hdf_path: Union[str, Path],
    *,
    expected_class_ids: set[int],
    legacy: bool,
) -> dict[str, Any]:
    """Validate that RASMapper authored a usable, spatially classified layer."""
    output_hdf_path = RasUtils.safe_resolve(Path(output_hdf_path))
    output_tif_path = output_hdf_path.with_suffix(".tif")
    if not output_hdf_path.exists() or not output_tif_path.exists():
        raise RuntimeError("RASMapper did not create both land-cover HDF and TIFF files.")

    with h5py.File(output_hdf_path, "r") as hdf:
        if legacy:
            required = {"IDs", "Names", "ManningsN"}
            actual_ids = {int(value) for value in read_typed(hdf["IDs"])} if "IDs" in hdf else set()
        else:
            required = {"Raster Map", "Variables"}
            actual_ids = (
                {int(row["ID"]) for row in read_typed(hdf["Raster Map"])}
                if "Raster Map" in hdf
                else set()
            )
        missing = sorted(required.difference(hdf.keys()))
        if missing:
            raise RuntimeError(
                "RASMapper land-cover HDF is incomplete; missing: "
                + ", ".join(missing)
            )

    if not expected_class_ids.issubset(actual_ids):
        raise RuntimeError(
            "RASMapper land-cover HDF is missing requested class IDs: "
            + ", ".join(str(value) for value in sorted(expected_class_ids - actual_ids))
        )

    try:
        import rasterio
    except ImportError as exc:
        raise ImportError("rasterio is required to validate native land cover.") from exc

    with rasterio.open(output_tif_path) as raster:
        raster_ids = {int(value) for value in np.unique(raster.read(1))}
        if raster.nodata is not None:
            raise RuntimeError(
                "Native HEC land-cover TIFF unexpectedly declares GDAL NoData; "
                "RASMapper expects class 0 without NoData metadata."
            )
        if not bool(raster.profile.get("tiled")):
            raise RuntimeError("Native HEC land-cover TIFF is not tiled.")
        compression = str(raster.profile.get("compress", "")).lower()
        if compression != "deflate":
            raise RuntimeError(
                f"Native HEC land-cover TIFF compression is {compression!r}, not DEFLATE."
            )

    positive_ids = raster_ids.intersection(expected_class_ids)
    if not positive_ids:
        raise RuntimeError(
            "RASMapper land-cover TIFF collapsed to class 0; none of the "
            "requested classifications are present."
        )
    unexpected_ids = raster_ids.difference(expected_class_ids).difference({_NODATA_ID})
    if unexpected_ids:
        raise RuntimeError(
            "RASMapper land-cover TIFF contains unexpected class IDs: "
            + ", ".join(str(value) for value in sorted(unexpected_ids))
        )

    return {
        "hdf_path": output_hdf_path,
        "tif_path": output_tif_path,
        "hdf_class_ids": sorted(actual_ids),
        "raster_class_ids": sorted(raster_ids),
        "legacy_schema": legacy,
    }


def _set_landcover_parameters_native(
    landcover_hdf_path: Union[str, Path],
    class_mapping: Mapping[str, float],
    *,
    hecras_version: str,
) -> dict[str, Any]:
    """Update a modern sidecar through RASMapper's native table editor API.

    HEC-RAS 5.x exposes no supported equivalent.  Callers targeting 5.x must
    put geometry-specific Manning overrides in the text geometry calibration
    table instead of editing solver-owned HDF datasets.
    """
    landcover_hdf_path = RasUtils.safe_resolve(Path(landcover_hdf_path))
    if not landcover_hdf_path.exists():
        raise FileNotFoundError(landcover_hdf_path)
    if _major_version(hecras_version) <= 5:
        raise NotImplementedError(
            "HEC-RAS 5.x has no native land-cover parameter-table writer. "
            "Use GeomLandCover.set_base_mannings_n() for geometry-specific "
            "Manning overrides, or rebuild the layer with "
            "RasMap.add_landcover_layer()."
        )

    normalized_mapping = {
        str(class_name).strip(): float(mannings_n)
        for class_name, mannings_n in class_mapping.items()
    }
    for class_name, mannings_n in normalized_mapping.items():
        if not class_name:
            raise ValueError("Land-cover class names cannot be empty.")
        if not math.isfinite(mannings_n) or mannings_n <= 0:
            raise ValueError(
                f"Manning's n for {class_name!r} must be positive and finite."
            )

    install = find_hecras_install(hecras_version)
    response = run_rasmapper_request(
        install,
        "edit_classification_table",
        {
            "layer_hdf_path": str(landcover_hdf_path),
            "layer_type": "LandCover",
            "label": "land-cover",
            "reject_duplicate_names": True,
            "updates": [
                {"Name": name, "ManningsN": value}
                for name, value in normalized_mapping.items()
            ],
            "properties": {},
        },
        cwd=landcover_hdf_path.parent,
    )

    def _mannings_value(row: Mapping[str, Any]) -> float:
        value = row.get("ManningsN")
        if value is None or not str(value).strip():
            return float("nan")
        return float(value)

    details = []
    for row in response["before"]:
        name = str(row["Name"]).strip()
        old_value = _mannings_value(row)
        new_value = normalized_mapping.get(name, old_value)
        changed = name in normalized_mapping and not np.isclose(
            old_value,
            new_value,
        )
        details.append(
            {
                "class_name": name,
                "old_mannings_n": old_value,
                "new_mannings_n": new_value,
                "requested": name in normalized_mapping,
                "value_changed": bool(changed),
            }
        )

    saved_values = {
        str(row["Name"]).strip(): _mannings_value(row)
        for row in response["after"]
        if not math.isnan(_mannings_value(row))
    }
    mismatches = [
        name
        for name, expected in normalized_mapping.items()
        if name not in saved_values
        or not np.isclose(saved_values[name], expected, rtol=1.0e-6, atol=1.0e-7)
    ]
    if mismatches:
        raise RuntimeError(
            "RASMapper did not persist Manning values for: "
            + ", ".join(sorted(mismatches))
        )

    changed_count = sum(detail["value_changed"] for detail in details)
    requested_unchanged_count = sum(
        detail["requested"] and not detail["value_changed"]
        for detail in details
    )
    not_requested_count = sum(
        not detail["requested"]
        for detail in details
    )
    return {
        "changed": changed_count,
        "requested_unchanged": requested_unchanged_count,
        "not_requested": not_requested_count,
        "unchanged": len(details) - changed_count,
        "format": "native-v6+",
        "class_details": details,
    }


def set_landcover_parameters(
    landcover_hdf_path: Union[str, Path],
    class_mapping: Mapping[str, float],
    *,
    hecras_version: str,
) -> dict[str, Any]:
    """Transactionally update a native land-cover parameter table."""
    path = RasUtils.safe_resolve(Path(landcover_hdf_path))
    if not path.exists():
        raise FileNotFoundError(path)
    if _major_version(hecras_version) <= 5:
        raise NotImplementedError(
            "HEC-RAS 5.x has no native land-cover parameter-table writer. "
            "Use GeomLandCover.set_base_mannings_n() for geometry-specific "
            "Manning overrides, or rebuild the layer with "
            "RasMap.add_landcover_layer()."
        )

    with _sidecar_transaction(path) as backup_path:
        report = _set_landcover_parameters_native(
            path,
            class_mapping,
            hecras_version=hecras_version,
        )
    report.update(
        {
            "landcover_hdf_path": path,
            "backup_path": backup_path,
            "recompute_required": True,
        }
    )
    return report


def _qualified_sanitize_version(hecras_version: str) -> str:
    """Return the explicitly qualified native land-cover sanitize version.

    The ``LandCoverLayer.SanitizeClassificationNames`` implementation is a
    non-public RASMapper method.  It has been qualified here only against the
    HEC-RAS 6.6 implementation, including its legacy V1-to-V2 save path.
    """
    normalized = str(hecras_version).strip()
    if normalized not in {"6.6", "6.6.0"}:
        raise NotImplementedError(
            "Native land-cover classification-name sanitization is qualified "
            "only for HEC-RAS 6.6 or 6.6.0; received "
            f"{hecras_version!r}."
        )
    return "6.6"


def _native_classification_table_snapshot(layer: Any, landcover_layer: Any) -> dict[int, dict[str, Any]]:
    """Capture native class IDs, labels, and all numeric parameter values."""
    table = landcover_layer.GetClassificationVariablesAsDataTable(
        layer.Classification,
        layer.Parameters,
    )
    columns = [
        str(table.Columns[index].ColumnName)
        for index in range(table.Columns.Count)
    ]
    if "ID" not in columns or "Name" not in columns:
        raise RuntimeError(
            "RASMapper did not expose ID and Name columns for the land-cover table."
        )
    parameter_columns = [
        column for column in columns if column not in {"ID", "Name"}
    ]
    rows: dict[int, dict[str, Any]] = {}
    for row in table.Rows:
        class_id = int(row["ID"])
        if class_id in rows:
            raise RuntimeError(
                f"RASMapper returned duplicate land-cover class ID {class_id}."
            )
        values: dict[str, Optional[float]] = {}
        for column in parameter_columns:
            if bool(row.IsNull(column)):
                values[column] = None
                continue
            try:
                values[column] = float(row[column])
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "RASMapper returned a non-numeric land-cover parameter "
                    f"{column!r} for class ID {class_id}."
                ) from exc
        rows[class_id] = {
            "name": str(row["Name"]).strip(),
            "parameters": values,
        }
    if not rows:
        raise RuntimeError(
            "RASMapper returned an empty land-cover classification table."
        )
    return rows


def _same_native_parameter_value(
    before: Optional[float],
    after: Optional[float],
) -> bool:
    """Compare native numeric parameters exactly, including empty cells."""
    if before is None or after is None:
        return before is None and after is None
    return bool(before == after or (math.isnan(before) and math.isnan(after)))


def _validate_sanitized_classifications(
    before: Mapping[int, Mapping[str, Any]],
    after: Mapping[int, Mapping[str, Any]],
    landcover_layer: Any,
) -> list[dict[str, Any]]:
    """Require a labels-only change by stable native class ID."""
    before_ids = set(before)
    after_ids = set(after)
    if before_ids != after_ids:
        raise RuntimeError(
            "Native classification-name sanitization changed class IDs: "
            f"before={sorted(before_ids)}, after={sorted(after_ids)}."
        )

    after_names = [str(after[class_id]["name"]) for class_id in sorted(after)]
    if len(after_names) != len(set(after_names)):
        raise RuntimeError("Native classification-name sanitization left duplicate names.")

    renames: list[dict[str, Any]] = []
    for class_id in sorted(before):
        before_row = before[class_id]
        after_row = after[class_id]
        before_parameters = dict(before_row["parameters"])
        after_parameters = dict(after_row["parameters"])
        if set(before_parameters) != set(after_parameters):
            raise RuntimeError(
                "Native classification-name sanitization changed parameter "
                f"columns for class ID {class_id}."
            )
        changed_parameters = [
            column
            for column, value in before_parameters.items()
            if not _same_native_parameter_value(value, after_parameters[column])
        ]
        if changed_parameters:
            raise RuntimeError(
                "Native classification-name sanitization changed parameter "
                f"values for class ID {class_id}: {', '.join(changed_parameters)}."
            )

        old_name = str(before_row["name"])
        new_name = str(after_row["name"])
        if class_id == _NODATA_ID:
            if new_name != _NODATA_NAME:
                raise RuntimeError(
                    "Native classification-name sanitization changed the "
                    f"reserved ID 0 label from {_NODATA_NAME!r} to {new_name!r}."
                )
        elif not bool(landcover_layer.IsValidClassificationName(new_name)):
            raise RuntimeError(
                "Native classification-name sanitization left an invalid "
                f"nonzero class ID {class_id}: {new_name!r}."
            )
        if old_name != new_name:
            renames.append(
                {
                    "class_id": class_id,
                    "old_name": old_name,
                    "new_name": new_name,
                }
            )
    return renames


def _tiff_sha256(tiff_path: Path) -> str:
    """Hash one companion TIFF as a focused labels-only edit check."""
    import hashlib

    digest = hashlib.sha256()
    with tiff_path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sanitize_landcover_classification_names(
    landcover_hdf_path: Union[str, Path],
    raster_path: Optional[Union[str, Path]] = None,
    *,
    hecras_version: str,
) -> LandCoverSanitizationResult:
    """Use HEC-RAS 6.6's native labels-only land-cover sanitizer.

    The native operation is intentionally used instead of reconstructing a
    layer from its TIFF.  It preserves class IDs and numeric parameters, then
    saves the sidecar through RASMapper.  A legacy V1 sidecar is consequently
    migrated to RASMapper's V2 ``Raster Map``/``Variables`` layout.  The
    companion TIFF must remain byte-identical.
    """
    version = _qualified_sanitize_version(hecras_version)
    landcover_hdf_path = RasUtils.safe_resolve(Path(landcover_hdf_path))
    if not landcover_hdf_path.exists():
        raise FileNotFoundError(landcover_hdf_path)
    install = find_hecras_install(version)
    load_clr(install)
    import clr  # type: ignore
    from RasMapperLib import LandCoverLayer  # type: ignore
    from System import Array, Object  # type: ignore
    from System.Reflection import BindingFlags  # type: ignore

    loaded, layer, error = LandCoverLayer.TryLoadLayer(
        str(landcover_hdf_path),
        None,
        "",
        LandCoverLayer.LandCoverType.LandCover,
    )
    if not loaded or layer is None:
        raise RuntimeError(
            "RASMapper could not load the land-cover layer for name "
            f"sanitization: {error or '<no diagnostic>'}"
        )

    # Use the exact TIFF path RASMapper associated with this sidecar.  Do not
    # infer raster assets from a directory listing or reconstruct one from the
    # HDF filename.
    raw_tiff_path = str(layer.TiffFilename).strip()
    if not raw_tiff_path:
        raise RuntimeError(
            "RASMapper did not expose a companion TIFF for the land-cover sidecar."
        )
    native_tiff_path = Path(raw_tiff_path)
    if not native_tiff_path.is_absolute():
        native_tiff_path = landcover_hdf_path.parent / native_tiff_path
    native_tiff_path = RasUtils.safe_resolve(native_tiff_path)
    if raster_path is None:
        tiff_path = native_tiff_path
    else:
        tiff_path = RasUtils.safe_resolve(Path(raster_path))
        if tiff_path != native_tiff_path:
            raise ValueError(
                "raster_path does not match the TIFF path registered in the "
                f"native land-cover sidecar: {tiff_path} != {native_tiff_path}."
            )
    if not tiff_path.exists():
        raise FileNotFoundError(
            "Native land-cover classification-name sanitization requires the "
            f"RASMapper-associated TIFF: {tiff_path}"
        )

    method = clr.GetClrType(LandCoverLayer).GetMethod(
        "SanitizeClassificationNames",
        BindingFlags.Instance | BindingFlags.NonPublic,
    )
    if method is None:
        raise NotImplementedError(
            "The installed HEC-RAS 6.6 RasMapperLib does not expose the native "
            "classification-name sanitizer."
        )

    before_version = str(LandCoverLayer.GetVersion(str(landcover_hdf_path)))
    before = _native_classification_table_snapshot(layer, LandCoverLayer)
    tiff_sha256_before = _tiff_sha256(tiff_path)
    with _sidecar_transaction(landcover_hdf_path) as backup_path:
        with _companion_tiff_transaction(tiff_path):
            # ``False`` suppresses the native summary message box.  The native
            # method itself saves and reloads the layer.
            method.Invoke(layer, Array[Object]([False]))
            loaded, saved_layer, error = LandCoverLayer.TryLoadLayer(
                str(landcover_hdf_path),
                None,
                "",
                LandCoverLayer.LandCoverType.LandCover,
            )
            if not loaded or saved_layer is None:
                raise RuntimeError(
                    "RASMapper could not reload the sanitized land-cover "
                    f"layer: {error or '<no diagnostic>'}"
                )
            after = _native_classification_table_snapshot(
                saved_layer,
                LandCoverLayer,
            )
            renames = _validate_sanitized_classifications(
                before,
                after,
                LandCoverLayer,
            )
            tiff_sha256_after = _tiff_sha256(tiff_path)
            if tiff_sha256_after != tiff_sha256_before:
                raise RuntimeError(
                    "Native classification-name sanitization changed the "
                    "companion TIFF; the labels-only edit was rolled back."
                )
            after_version = str(
                LandCoverLayer.GetVersion(str(landcover_hdf_path))
            )

    return LandCoverSanitizationResult(
        landcover_hdf_path=landcover_hdf_path,
        companion_tiff_paths=(tiff_path,),
        backup_path=backup_path,
        hecras_version=version,
        schema_version_before=before_version,
        schema_version_after=after_version,
        class_ids=tuple(sorted(before)),
        classes_before=before,
        classes_after=after,
        renames=tuple(renames),
        tiff_sha256_before=(tiff_sha256_before,),
        tiff_sha256_after=(tiff_sha256_after,),
    )


def _set_classification_parameters_native(
    layer_hdf_path: Union[str, Path],
    parameter_table: pd.DataFrame,
    *,
    layer_type: str,
    hecras_version: str,
    properties: Optional[Mapping[str, float]] = None,
) -> pd.DataFrame:
    """Update a modern classification sidecar through RASMapper's table API.

    ``layer_type`` identifies the native layer schema and must be one of
    ``soils``, ``infiltration_scs``, ``infiltration_deficit_constant``, or
    ``infiltration_green_ampt``. The supplied rows update existing native
    classes by ``Name``; classification IDs and row membership are preserved.
    """
    if _major_version(hecras_version) <= 5:
        raise NotImplementedError(
            "HEC-RAS 5.x has no native soils/infiltration sidecar editor."
        )
    if not isinstance(parameter_table, pd.DataFrame):
        raise TypeError("parameter_table must be a pandas DataFrame.")
    if "Name" not in parameter_table.columns:
        raise ValueError("parameter_table must contain a Name column.")

    layer_hdf_path = RasUtils.safe_resolve(Path(layer_hdf_path))
    if not layer_hdf_path.exists():
        raise FileNotFoundError(layer_hdf_path)

    normalized_type = str(layer_type).strip().lower()
    type_names = {
        "soils": "Soils",
        "infiltration_scs": "InfiltrationSCSCurveNumber",
        "infiltration_scs_curve_number": "InfiltrationSCSCurveNumber",
        "scs_curve_number": "InfiltrationSCSCurveNumber",
        "infiltration_deficit_constant": "InfiltrationDeficitConstantLoss",
        "deficit_constant": "InfiltrationDeficitConstantLoss",
        "infiltration_green_ampt": "InfiltrationGreenAmpt",
        "green_ampt": "InfiltrationGreenAmpt",
    }
    if normalized_type not in type_names:
        raise ValueError(
            "layer_type must be soils, infiltration_scs, "
            "infiltration_deficit_constant, or infiltration_green_ampt."
        )

    updates = parameter_table.copy()
    updates["Name"] = updates["Name"].astype(str).str.strip()
    if (updates["Name"] == "").any():
        raise ValueError("Classification names cannot be empty.")
    if updates["Name"].duplicated().any():
        duplicates = sorted(
            updates.loc[updates["Name"].duplicated(keep=False), "Name"].unique()
        )
        raise ValueError(
            "parameter_table contains duplicate class names: "
            + ", ".join(duplicates)
        )
    parameter_columns = [
        str(column)
        for column in updates.columns
        if str(column) not in {"Name", "ID"}
    ]
    if not parameter_columns and not properties:
        raise ValueError("No classification parameters or properties were supplied.")
    for column in parameter_columns:
        numeric = pd.to_numeric(updates[column], errors="raise").astype(float)
        if not np.isfinite(numeric.to_numpy()).all():
            raise ValueError(f"{column} values must be finite.")
        updates[column] = numeric
    normalized_properties = {
        str(name).strip(): float(value)
        for name, value in (properties or {}).items()
    }
    for name, value in normalized_properties.items():
        if not name:
            raise ValueError("Property names cannot be empty.")
        if not math.isfinite(value):
            raise ValueError(f"Property {name!r} must be finite.")

    install = find_hecras_install(hecras_version)
    response = run_rasmapper_request(
        install,
        "edit_classification_table",
        {
            "layer_hdf_path": str(layer_hdf_path),
            "layer_type": type_names[normalized_type],
            "label": "classification",
            "updates": updates[["Name", *parameter_columns]].to_dict(orient="records"),
            "properties": normalized_properties,
        },
        cwd=layer_hdf_path.parent,
    )
    saved_rows = {
        str(row["Name"]).strip(): row
        for row in response["after"]
    }
    mismatches: list[str] = []
    for update in updates.to_dict(orient="records"):
        saved_row = saved_rows.get(update["Name"])
        if saved_row is None:
            mismatches.append(update["Name"])
            continue
        for column in parameter_columns:
            saved = saved_row[column]
            expected = float(update[column])
            # RASMapper reloads the unset sentinel as DBNull. The isolated
            # worker serializes that value as JSON null.
            if saved is None:
                matches = expected == -9999.0
            else:
                matches = np.isclose(float(saved), expected, rtol=1.0e-6, atol=1.0e-7)
            if not matches:
                mismatches.append(f"{update['Name']}:{column}")
    if mismatches:
        raise RuntimeError(
            "RASMapper did not persist classification parameters for: "
            + ", ".join(mismatches)
        )
    property_mismatches: list[str] = []
    for name, expected in normalized_properties.items():
        observed = response["properties"][name]
        if not observed["loaded"] or not np.isclose(
            float(observed["value"]),
            expected,
            rtol=1.0e-6,
            atol=1.0e-7,
        ):
            property_mismatches.append(name)
    if property_mismatches:
        raise RuntimeError(
            "RASMapper did not persist classification properties for: "
            + ", ".join(property_mismatches)
        )

    records = response["after"]
    for row in records:
        for column in parameter_columns:
            if row.get(column) is None:
                row[column] = -9999.0
    return pd.DataFrame.from_records(records, columns=response["columns"])


def set_classification_parameters(
    layer_hdf_path: Union[str, Path],
    parameter_table: pd.DataFrame,
    *,
    layer_type: str,
    hecras_version: str,
    properties: Optional[Mapping[str, float]] = None,
) -> pd.DataFrame:
    """Transactionally update a native soils or infiltration sidecar."""
    path = RasUtils.safe_resolve(Path(layer_hdf_path))
    if not path.exists():
        raise FileNotFoundError(path)
    if _major_version(hecras_version) <= 5:
        raise NotImplementedError(
            "HEC-RAS 5.x has no native soils/infiltration sidecar editor."
        )

    with _sidecar_transaction(path) as backup_path:
        result = _set_classification_parameters_native(
            path,
            parameter_table,
            layer_type=layer_type,
            hecras_version=hecras_version,
            properties=properties,
        )
    result.attrs.update(
        {
            "classification_hdf_path": str(path),
            "backup_path": str(backup_path),
            "recompute_required": True,
        }
    )
    return result


def recompute_property_tables(
    *,
    rasmap_path: Union[str, Path],
    geometry_hdf_path: Union[str, Path],
    hecras_version: str,
) -> Path:
    """Run the selected HEC-RAS generation's native property-table command."""
    rasmap_path = RasUtils.safe_resolve(Path(rasmap_path))
    geometry_hdf_path = RasUtils.safe_resolve(Path(geometry_hdf_path))
    if not rasmap_path.exists():
        raise FileNotFoundError(rasmap_path)
    if not geometry_hdf_path.exists():
        raise FileNotFoundError(geometry_hdf_path)

    install = find_hecras_install(hecras_version)
    if _major_version(hecras_version) <= 5:
        result = _run_ras5_helper(
            install=install,
            script_path=_RAS5_GEOMETRY_SCRIPT,
            config={
                "install": str(install),
                "rasmap": str(rasmap_path),
                "geometry_hdf": str(geometry_hdf_path),
                "landcover_tif": "",
                "layer_name": "",
                "terrain_hdf": "",
                "compute_property_tables": True,
            },
        )
        # The helper exits 0 unless PowerShell throws, so a native failure
        # reported only in its output must also reject the run; otherwise
        # existing tables would pass the postcondition below.
        failure = native_failure_message(result.stdout or "", result.stderr or "")
        if result.returncode != 0 or failure:
            detail = (
                failure or (result.stderr or result.stdout or "").strip()
                or f"exit {result.returncode}"
            )
            raise RuntimeError(
                f"HEC-RAS 5.x native property-table computation failed: {detail}"
            )
    else:
        _run_property_tables_worker(install, geometry_hdf_path)
    _validate_property_tables_postcondition(geometry_hdf_path)
    return geometry_hdf_path


# None: no time limit. Native property-table and land-cover work on large
# models can legitimately run for hours; the worker ends on exit or error.
_RASMAPPER_WORKER_TIMEOUT_SECONDS = None
# Validation errors raised in the worker keep their type in the caller.
_WORKER_PASSTHROUGH_ERRORS = {
    "ValueError": ValueError,
    "FileNotFoundError": FileNotFoundError,
    "TypeError": TypeError,
    "ImportError": ImportError,
    "ModuleNotFoundError": ImportError,
}


def _worker_import_error(stderr: str) -> str | None:
    """Return the message of a final ImportError line in worker stderr."""
    for line in reversed((stderr or "").strip().splitlines()):
        for prefix in ("ImportError: ", "ModuleNotFoundError: "):
            if line.startswith(prefix):
                return line[len(prefix):].strip()
        if line.strip():
            return None
    return None


def _launch_rasmapper_worker(
    install: Path, arguments: list[str], *, cwd: Path, description: str,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Run ``_property_tables_worker.py`` in a separate ``python -I`` process.

    The worker never imports h5py. It loads the HEC-RAS ``bin64`` HDF5 DLLs
    before RASMapperLib, so HDF.PInvoke cannot bind h5py's HDF5 build.
    """
    from ._gdal_runtime import (
        configure_rasmapper_gdal_bridge,
        preserved_gdal_process_environment,
    )
    from ._native_worker_environment import rasmapper_host_environment

    install = Path(install).absolute()
    # The worker inherits the HEC-RAS GDAL environment; this process keeps its
    # own, so GDAL/PROJ bindings imported here later still find their data.
    # sys.path is captured and restored under the same lock, so a concurrent
    # load_clr() keeps the HEC-RAS entry pythonnet needs.
    with preserved_gdal_process_environment():
        original_sys_path = list(sys.path)
        try:
            configure_rasmapper_gdal_bridge(install)
            # Match HEC-RAS's own .NET 4.5+ sort semantics (see helper).
            worker_env = rasmapper_host_environment(1)
        finally:
            sys.path[:] = original_sys_path
    worker = Path(__file__).absolute().with_name("_property_tables_worker.py")
    command = [sys.executable, "-I", str(worker), str(install), *arguments]
    # Output goes to files, not pipes: a pipe read waits for
    # every inherited handle to close, so a native descendant of a crashed
    # worker could otherwise keep the call blocked after the worker died.
    # The worker also disables Windows crash dialogs, so a native crash ends
    # the process (nonzero exit) instead of parking it on a modal.
    io_dir = Path(tempfile.mkdtemp(prefix="ras-commander-worker-io-"))
    stdout_path = io_dir / "stdout.txt"
    stderr_path = io_dir / "stderr.txt"
    try:
        with open(stdout_path, "wb") as stdout_file, open(stderr_path, "wb") as stderr_file:
            try:
                completed = subprocess.run(
                    command,
                    cwd=str(Path(cwd).absolute()),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    timeout=_RASMAPPER_WORKER_TIMEOUT_SECONDS if timeout is None else timeout,
                    check=False,
                    env=worker_env,
                )
            except subprocess.TimeoutExpired as exc:
                message = f"{description} exceeded {exc.timeout} seconds."
                if timeout is not None:
                    raise TimeoutError(message) from exc
                raise RuntimeError(message) from exc
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
    finally:
        # A surviving descendant may still hold the files open on Windows.
        shutil.rmtree(io_dir, ignore_errors=True)
    return subprocess.CompletedProcess(command, completed.returncode, stdout, stderr)


def _output_tail(text: str, max_lines: int = 40, max_chars: int = 4000) -> str:
    tail = "\n".join((text or "").strip().splitlines()[-max_lines:])
    return tail[-max_chars:] if tail else "<no output>"


def run_rasmapper_request(
    install: str | Path,
    operation: str,
    arguments: Mapping[str, Any],
    *,
    cwd: str | Path,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run one RASMapperLib operation in the isolated native worker.

    ``operation`` names an entry in the worker's ``_REQUEST_OPERATIONS``.
    Paths in ``arguments`` must already be absolute. A ``ValueError``,
    ``FileNotFoundError``, ``TypeError`` or ``ImportError`` (for example,
    pythonnet missing in the worker) is raised again with the same message.
    Any other failure, including a .NET exception or an unreadable response,
    raises ``RuntimeError`` naming the operation, the worker's error and the
    end of its stderr. A response that reports success is returned even when
    the worker then exits with a nonzero code; a warning records that code.
    """
    with tempfile.TemporaryDirectory(prefix="ras-commander-rasmapper-") as temp:
        request_path = Path(temp) / "request.json"
        response_path = Path(temp) / "response.json"
        request_path.write_text(
            json.dumps(
                {
                    "operation": operation,
                    "arguments": dict(arguments),
                    "response_path": str(response_path),
                }
            ),
            encoding="utf-8",
        )
        description = f"Isolated RASMapper call {operation!r}"
        result = _launch_rasmapper_worker(
            install, ["--request", str(request_path)], cwd=Path(cwd),
            description=description,
            **({"timeout": timeout} if timeout is not None else {}),
        )
        response = None
        response_error = None
        if response_path.exists():
            try:
                response = json.loads(response_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:  # JSONDecodeError is a ValueError
                response_error = exc
            if response is not None and not isinstance(response, dict):
                response = None
                response_error = TypeError("response is not a JSON object")
    stdout, stderr = result.stdout or "", result.stderr or ""
    if response and response.get("status") == "ok":
        if result.returncode != 0:
            # The operation finished and reported success; a later failure,
            # e.g. during .NET runtime shutdown, does not undo its file writes.
            logger.warning(
                "%s reported success but the worker exited with code %s.",
                description,
                result.returncode,
            )
        if stdout.strip():
            logger.debug("%s", stdout.strip())
        return response["result"]
    if response and response.get("status") == "error":
        passthrough = _WORKER_PASSTHROUGH_ERRORS.get(response.get("error_type"))
        if passthrough is not None:
            raise passthrough(response.get("message", ""))
        message = f"{response.get('error_type')}: {response.get('message')}"
    elif response_error is not None:
        message = (
            f"unreadable worker response ({type(response_error).__name__}: "
            f"{response_error}), exit code {result.returncode}"
        )
    else:
        import_error = _worker_import_error(stderr)
        if import_error is not None:
            raise ImportError(import_error)
        message = native_failure_message(stdout, stderr) or (
            f"exit code {result.returncode} without a worker response"
        )
    raise RuntimeError(
        f"{description} failed in the HEC-RAS runtime at {Path(install)}: "
        f"{message}\nWorker stderr (last lines):\n{_output_tail(stderr or stdout)}"
    )


def _run_property_tables_worker(
    install: Path, geometry_hdf_path: Path, *, calibration_source: Path | None = None,
    bc_types_receipt: Path | None = None,
) -> None:
    """Keep HEC-RAS's native HDF5 runtime separate from h5py's loaded DLLs."""
    # Normalize in the caller's cwd before the subprocess changes directory.
    # absolute() preserves mapped drives, unlike resolve() on Windows.
    geometry_hdf_path = Path(geometry_hdf_path).absolute()
    arguments = [str(geometry_hdf_path)]
    if calibration_source is not None:
        if bc_types_receipt is not None:
            raise ValueError("Native calibration and BC classification are separate operations.")
        arguments.append(str(Path(calibration_source).absolute()))
    if bc_types_receipt is not None:
        arguments.extend(("--bc-types", str(Path(bc_types_receipt).absolute())))
    result = _launch_rasmapper_worker(
        install,
        arguments,
        cwd=geometry_hdf_path.parent,
        description="Native property-table computation",
    )
    failure = native_failure_message(result.stdout or "", result.stderr or "")
    if result.returncode != 0 or failure:
        detail = (
            failure or (result.stderr or result.stdout or "").strip()
            or f"exit {result.returncode}"
        )
        raise RuntimeError(
            "Native property-table computation failed in the isolated HEC-RAS runtime. "
            + detail
        )
    if result.stdout:
        logger.info("%s", result.stdout.strip())


def associate_landcover_to_geometry(
    *,
    rasmap_path: Union[str, Path],
    geometry_hdf_path: Union[str, Path],
    landcover_hdf_path: Union[str, Path],
    terrain_hdf_path: Optional[Union[str, Path]] = None,
    hecras_version: str,
    compute_property_tables: bool = False,
) -> Path:
    """Associate native land cover using the selected RASMapper generation."""
    rasmap_path = RasUtils.safe_resolve(Path(rasmap_path))
    geometry_hdf_path = RasUtils.safe_resolve(Path(geometry_hdf_path))
    landcover_hdf_path = RasUtils.safe_resolve(Path(landcover_hdf_path))
    terrain_hdf_path = (
        RasUtils.safe_resolve(Path(terrain_hdf_path))
        if terrain_hdf_path is not None
        else None
    )
    for path in (
        rasmap_path,
        geometry_hdf_path,
        landcover_hdf_path,
        terrain_hdf_path,
    ):
        if path is None:
            continue
        if not path.exists():
            raise FileNotFoundError(path)

    major = _major_version(hecras_version)
    install = find_hecras_install(hecras_version)
    if major <= 5:
        landcover_tif = landcover_hdf_path.with_suffix(".tif")
        if not landcover_tif.exists():
            raise FileNotFoundError(landcover_tif)
        result = _run_ras5_helper(
            install=install,
            script_path=_RAS5_GEOMETRY_SCRIPT,
            config={
                "install": str(install),
                "rasmap": str(rasmap_path),
                "geometry_hdf": str(geometry_hdf_path),
                "landcover_tif": str(landcover_tif),
                "layer_name": landcover_tif.stem,
                "terrain_hdf": str(terrain_hdf_path or ""),
                "compute_property_tables": bool(compute_property_tables),
            },
        )
        if result.returncode != 0:
            raise RuntimeError(
                "HEC-RAS 5.x native land-cover association failed: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        expected_path = landcover_tif
    else:
        from .geom.GeomMesh import GeomMesh

        GeomMesh.set_geometry_association(
            geometry_hdf_path,
            terrain_hdf_path=terrain_hdf_path,
            landcover_hdf_path=landcover_hdf_path,
            hecras_dir=install,
            validate=True,
        )
        if compute_property_tables:
            _run_property_tables_worker(install, geometry_hdf_path)
        expected_path = landcover_hdf_path

    if compute_property_tables:
        _validate_property_tables_postcondition(geometry_hdf_path)

    with h5py.File(geometry_hdf_path, "r") as hdf:
        if "Geometry" not in hdf:
            raise RuntimeError("Geometry HDF has no /Geometry group after association.")
        geometry = hdf["Geometry"]
        raw_filename = read_attr(geometry, "Land Cover Filename", None)
        raw_layer = read_attr(geometry, "Land Cover Layername", None)
        filename = (
            raw_filename.decode("utf-8", errors="replace")
            if isinstance(raw_filename, (bytes, np.bytes_))
            else str(raw_filename or "")
        )
        layer_name = (
            raw_layer.decode("utf-8", errors="replace")
            if isinstance(raw_layer, (bytes, np.bytes_))
            else str(raw_layer or "")
        )
    if not filename:
        raise RuntimeError("HEC-RAS did not persist Land Cover Filename.")
    if Path(filename.replace("\\", os.sep)).name.lower() != expected_path.name.lower():
        raise RuntimeError(
            "HEC-RAS persisted the wrong land-cover association: "
            f"{filename!r}, expected {expected_path.name!r}."
        )
    if layer_name.lower() != expected_path.stem.lower():
        raise RuntimeError(
            "HEC-RAS persisted the wrong land-cover layer name: "
            f"{layer_name!r}, expected {expected_path.stem!r}."
        )
    return geometry_hdf_path


def create_landcover(
    *,
    rasmap_path: Union[str, Path],
    source_path: Union[str, Path],
    classification_df: pd.DataFrame,
    cell_size: float,
    source_field: Optional[str],
    output_hdf_path: Union[str, Path],
    restrict_to_extent: Any,
    buffer_distance: float,
    hecras_version: str,
) -> dict[str, Any]:
    """Author and validate a land-cover layer using the selected HEC-RAS."""
    if not math.isfinite(float(cell_size)) or float(cell_size) <= 0:
        raise ValueError("cell_size must be a positive finite number.")

    rasmap_path = RasUtils.safe_resolve(Path(rasmap_path))
    source_path = RasUtils.safe_resolve(Path(source_path))
    output_hdf_path = RasUtils.safe_resolve(Path(output_hdf_path))
    output_hdf_path.parent.mkdir(parents=True, exist_ok=True)
    output_hdf_path.unlink(missing_ok=True)
    output_hdf_path.with_suffix(".tif").unlink(missing_ok=True)

    major = _major_version(hecras_version)
    kwargs = {
        "rasmap_path": rasmap_path,
        "source_path": source_path,
        "classification_df": classification_df,
        "cell_size": float(cell_size),
        "source_field": source_field,
        "output_hdf_path": output_hdf_path,
        "restrict_to_extent": restrict_to_extent,
        "buffer_distance": float(buffer_distance),
        "hecras_version": str(hecras_version),
    }
    if major <= 5:
        _create_legacy_landcover(**kwargs)
    else:
        _create_modern_landcover(**kwargs)

    validation = validate_native_landcover(
        output_hdf_path,
        expected_class_ids={
            int(value) for value in classification_df["class_id"].tolist()
        },
        legacy=major <= 5,
    )
    logger.info(
        "RASMapper %s authored land cover with raster classes %s",
        hecras_version,
        validation["raster_class_ids"],
    )
    return validation
