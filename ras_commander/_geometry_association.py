"""Shared helpers for HEC-RAS geometry HDF layer associations.

HEC-RAS stores terrain, land-cover, infiltration, percent-impervious and
sediment bed-material links as attributes on the ``/Geometry`` group. This
module keeps attribute names, RasProcess arguments and comparison logic together
so the Python-native RasMap workflow and the RasProcess reference validator do
not drift apart.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, Mapping, Optional, Union

import numpy as np

from .RasUtils import RasUtils


PathLike = Union[str, Path]

GEOMETRY_ASSOCIATION_FIELDS: Dict[str, Dict[str, Any]] = {
    "terrain_hdf_path": {
        "cli_arg": "TerrainFilename",
        "command_property": "TerrainFilename",
        "filename_attr": "Terrain Filename",
        "layer_attr": "Terrain Layername",
        "date_attr": "Terrain File Date",
        "date_key": "terrain_file_date",
        "layer_kind": "terrain",
    },
    "landcover_hdf_path": {
        "cli_arg": "NValueFilename",
        "command_property": "NValueFilename",
        "filename_attr": "Land Cover Filename",
        "layer_attr": "Land Cover Layername",
        "date_attr": "Land Cover File Date",
        "date_key": "landcover_file_date",
        "extra_date_attrs": ("Land Cover Date Last Modified",),
        "extra_date_keys": ("landcover_date_last_modified",),
        "layer_kind": "landcover",
    },
    "infiltration_hdf_path": {
        "cli_arg": "InfiltrationFilename",
        "command_property": "InfiltrationFilename",
        "filename_attr": "Infiltration Filename",
        "layer_attr": "Infiltration Layername",
        "date_attr": "Infiltration File Date",
        "date_key": "infiltration_file_date",
        "layer_kind": "infiltration",
    },
    "sediment_soils_hdf_path": {
        "cli_arg": "SedimentSoilsFilename",
        "command_property": "SedimentSoilsFilename",
        "filename_attr": "Sediment Bed Material Filename",
        "layer_attr": "Sediment Bed Material Layername",
        "date_attr": "Sediment Bed Material File Date",
        "date_key": "sediment_soils_file_date",
        "layer_kind": "sediment_soils",
    },
    # RasMapperLib's SetGeometryAssociationCommand (HEC-RAS 6.6 through 7.0.2)
    # has no % Impervious slot, and RasProcess.exe accepts no argument for it.
    # The native setter is RASGeometry.PercentImperviousLayer, which writes
    # every /Geometry association through RASGeometry.WriteParameters().
    "percent_impervious_hdf_path": {
        "cli_arg": None,
        "command_property": None,
        "geometry_property": "PercentImperviousLayer",
        "filename_attr": "Percent Impervious Filename",
        "layer_attr": "Percent Impervious Layername",
        "date_attr": "Percent Impervious File Date",
        "date_key": "percent_impervious_file_date",
        "extra_date_attrs": ("Percent Impervious Date Last Modified",),
        "extra_date_keys": ("percent_impervious_date_last_modified",),
        "layer_kind": "landcover",
    },
}

FIELD_ORDER = tuple(GEOMETRY_ASSOCIATION_FIELDS)
_WINDOWS_ENV_VAR_PATTERN = re.compile(r"%([^%]+)%")
_PLAN_OR_RESULT_HDF_PATTERN = re.compile(r"\.[pou]\d{2}\.hdf$", re.IGNORECASE)
_MAX_GLOBAL_TO_2D_EXTENT_SPAN_RATIO = 1000.0


def safe_resolve_path(path: PathLike) -> Path:
    """Resolve a path without requiring it to exist."""
    return RasUtils.safe_resolve(Path(path))


def _strip_extended_prefix(text: str) -> str:
    """Drop a Windows extended-length prefix (\\\\?\\ or \\\\?\\UNC\\)."""
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def _unredirected_path(path: PathLike) -> Path:
    """Return the supplied file's resolved path, refusing any redirection.

    The fully resolved path must equal the absolute path as supplied (after
    removing extended-length prefixes and normalizing case). Any redirection,
    whether a symbolic link, a junction at any depth, a SUBST drive or another
    mapped alias, changes the resolved path and raises ValueError before any
    write. The file must exist. Nothing is written.
    """
    supplied = _strip_extended_prefix(os.path.abspath(os.fspath(path)))
    resolved = _strip_extended_prefix(str(Path(os.fspath(path)).resolve(strict=True)))
    if os.path.normcase(resolved) != os.path.normcase(supplied):
        raise ValueError(
            "geometry association clearing refuses a redirected path "
            f"(supplied {supplied}, resolves to {resolved})"
        )
    return Path(resolved)

def decode_hdf_attr(value: Any) -> Optional[str]:
    """Decode an HDF attribute value to a clean string."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    if hasattr(value, "item") and not isinstance(value, (str, bytes, bytearray)):
        try:
            value = value.item()
        except (AttributeError, ValueError, TypeError):
            pass
    if isinstance(value, bytearray):
        value = bytes(value)
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = text.strip("\x00").strip()
    return text if text else None


def encode_hdf_attr(value: str) -> np.bytes_:
    """Encode an HDF string attribute in the byte-string style HEC-RAS uses."""
    return np.bytes_(str(value).encode("utf-8"))


def resolve_association_attr_path(hdf_path: PathLike, attr_value: str) -> Path:
    """Resolve a filename attribute relative to the HDF folder."""
    hdf_path = Path(hdf_path)
    attr_text = str(attr_value).strip()
    attr_text = _WINDOWS_ENV_VAR_PATTERN.sub(
        lambda match: os.environ.get(match.group(1), match.group(0)),
        attr_text,
    )

    posix_path = Path(attr_text)
    windows_path = PureWindowsPath(attr_text.replace("/", "\\"))

    if posix_path.is_absolute():
        return safe_resolve_path(posix_path)
    if windows_path.is_absolute():
        return safe_resolve_path(Path(str(windows_path)))

    relative_text = attr_text.replace("/", "\\")
    if relative_text.startswith(".\\") or relative_text.startswith("./"):
        relative_text = relative_text[2:]
    relative_path = Path(*PureWindowsPath(relative_text).parts)
    return safe_resolve_path(hdf_path.parent / relative_path)


def format_hec_relative_path(target_path: PathLike, base_folder: PathLike) -> str:
    """Format a target as a RAS-style Windows path, relative when possible."""
    target = safe_resolve_path(target_path)
    base = safe_resolve_path(base_folder)
    try:
        relative = os.path.relpath(target, base)
    except ValueError:
        return str(target).replace("/", "\\")

    relative = relative.replace("/", "\\")
    if relative == ".":
        return "."
    if relative.startswith("..\\") or relative == "..":
        return relative
    return ".\\" + relative


def format_hec_file_date(path: PathLike) -> str:
    """Format file mtime the way HEC-RAS stores association dates."""
    timestamp = Path(path).stat().st_mtime
    return datetime.fromtimestamp(timestamp).strftime("%d%b%Y %H:%M:%S").upper()


def is_plan_or_result_hdf(path: PathLike) -> bool:
    """Return True for plan/result HDF names such as ``.p01.hdf``."""
    return bool(_PLAN_OR_RESULT_HDF_PATTERN.search(Path(path).name))


def ensure_geometry_group(hdf_path: PathLike) -> None:
    """Validate that an HDF file contains the required ``/Geometry`` group."""
    import h5py

    hdf_path = Path(hdf_path)
    with h5py.File(str(hdf_path), "r") as hdf_file:
        if "Geometry" not in hdf_file:
            raise RuntimeError(f"HDF is missing the /Geometry group: {hdf_path}")


def validate_geometry_extents_for_2d_classification(hdf_path: PathLike) -> None:
    """Reject pathological global extents before spatial classification.

    HEC-RAS uses the top-level ``/Geometry`` extents while preparing spatial
    land-cover and infiltration values. An absurd but technically containing
    viewing rectangle can leave a run partial and its placeholder class arrays
    indistinguishable from real output. Compare the global span with the union
    of authoritative per-2D-area extents and fail with a repair path.
    """
    import h5py

    from .fast_hdf import read_attr

    hdf_path = safe_resolve_path(hdf_path)
    with h5py.File(str(hdf_path), "r") as hdf_file:
        geometry = hdf_file.get("Geometry")
        flow_areas = hdf_file.get("Geometry/2D Flow Areas")
        if geometry is None or flow_areas is None:
            return

        area_extents: list[np.ndarray] = []
        for area in flow_areas.values():
            values = np.asarray(read_attr(area, "Extents", []), dtype=float)
            if (
                values.shape == (4,)
                and np.isfinite(values).all()
                and values[1] > values[0]
                and values[3] > values[2]
            ):
                area_extents.append(values)
        if not area_extents:
            return

        two_d_union = np.asarray(
            [
                min(values[0] for values in area_extents),
                max(values[1] for values in area_extents),
                min(values[2] for values in area_extents),
                max(values[3] for values in area_extents),
            ],
            dtype=float,
        )
        global_extents = np.asarray(read_attr(geometry, "Extents", []), dtype=float)

    invalid = (
        global_extents.shape != (4,)
        or not np.isfinite(global_extents).all()
        or global_extents[1] <= global_extents[0]
        or global_extents[3] <= global_extents[2]
    )
    if not invalid:
        global_span = np.asarray(
            [
                global_extents[1] - global_extents[0],
                global_extents[3] - global_extents[2],
            ]
        )
        two_d_span = np.asarray(
            [two_d_union[1] - two_d_union[0], two_d_union[3] - two_d_union[2]]
        )
        span_ratio = global_span / two_d_span
        invalid = bool(
            (span_ratio > _MAX_GLOBAL_TO_2D_EXTENT_SPAN_RATIO).any()
            or global_extents[0] > two_d_union[0]
            or global_extents[1] < two_d_union[1]
            or global_extents[2] > two_d_union[2]
            or global_extents[3] < two_d_union[3]
        )

    if invalid:
        geom_text = Path(str(hdf_path)[:-4])
        raise RuntimeError(
            "Geometry global extents are invalid or pathological relative to "
            f"the 2D flow areas in {hdf_path.name}. Global="
            f"{global_extents.tolist()}, 2D union={two_d_union.tolist()}. "
            "Repair the full mixed-geometry bounds, or for a confirmed 2D-only "
            "project explicitly call "
            "GeomStorage.repair_viewing_rectangle_from_2d_areas("
            f"{str(geom_text)!r}) before associating classification layers."
        )


def _field_attr_names() -> tuple[str, ...]:
    attrs = ["SI Units"]
    for field in GEOMETRY_ASSOCIATION_FIELDS.values():
        attrs.extend([field["filename_attr"], field["layer_attr"]])
        if field.get("date_attr"):
            attrs.append(field["date_attr"])
        attrs.extend(field.get("extra_date_attrs", ()))
    return tuple(dict.fromkeys(attrs))


def read_geometry_association(
    hdf_path: PathLike,
    *,
    resolve_paths: bool = True,
    include_2d_area_attrs: bool = False,
) -> dict[str, Any]:
    """Read ``/Geometry`` association attributes from a geometry or result HDF."""
    import h5py

    hdf_path = safe_resolve_path(hdf_path)
    ensure_geometry_group(hdf_path)

    from .fast_hdf import read_attr

    association: dict[str, Any] = {}
    with h5py.File(str(hdf_path), "r") as hdf_file:
        geometry = hdf_file["Geometry"]
        raw_attrs = {}
        for attr_name in _field_attr_names():
            attr_value = decode_hdf_attr(read_attr(geometry, attr_name, None))
            if attr_value is not None:
                raw_attrs[attr_name] = attr_value

        for key, field in GEOMETRY_ASSOCIATION_FIELDS.items():
            raw_filename = raw_attrs.get(field["filename_attr"])
            raw_key = key.replace("_hdf_path", "_raw_filename")
            layer_key = key.replace("_hdf_path", "_layer_name")

            association[raw_key] = raw_filename
            if raw_filename:
                association[key] = (
                    str(resolve_association_attr_path(hdf_path, raw_filename))
                    if resolve_paths
                    else raw_filename
                )
            else:
                association[key] = None

            association[layer_key] = raw_attrs.get(field["layer_attr"])
            if field.get("date_attr"):
                association[field["date_key"]] = raw_attrs.get(field["date_attr"])
            for attr_name, attr_key in zip(
                field.get("extra_date_attrs", ()),
                field.get("extra_date_keys", ()),
            ):
                association[attr_key] = raw_attrs.get(attr_name)

        association["si_units"] = raw_attrs.get("SI Units")
        association["hdf_attrs"] = raw_attrs

        if include_2d_area_attrs:
            association["two_d_area_terrain_associations"] = (
                _read_two_d_area_terrain_associations(hdf_file, hdf_path, resolve_paths)
            )

    return association


def _read_two_d_area_terrain_associations(hdf_file, hdf_path: Path, resolve_paths: bool):
    import h5py

    from .fast_hdf import read_attr

    area_records = []
    flow_areas = hdf_file.get("Geometry/2D Flow Areas")
    if flow_areas is None:
        return area_records

    for area_name, area_group in flow_areas.items():
        # HEC-RAS stores collection-level tables (Attributes, Cell Info,
        # Polygon Points, and related arrays) beside the named flow-area
        # groups.  Only groups represent individual 2D flow areas.  Filtering
        # by HDF object type also retains legitimate areas whose optional
        # terrain-association attributes have not yet been populated.
        if not isinstance(area_group, h5py.Group):
            continue
        raw_filename = decode_hdf_attr(read_attr(area_group, "Terrain Filename", None))
        record = {
            "flow_area": area_name,
            "terrain_raw_filename": raw_filename,
            "terrain_layer_name": decode_hdf_attr(
                read_attr(area_group, "Terrain Layername", None)
            ),
            "terrain_file_date": decode_hdf_attr(
                read_attr(area_group, "Terrain File Date", None)
            ),
        }
        if raw_filename:
            record["terrain_hdf_path"] = (
                str(resolve_association_attr_path(hdf_path, raw_filename))
                if resolve_paths
                else raw_filename
            )
        else:
            record["terrain_hdf_path"] = None
        area_records.append(record)
    return area_records


def list_registered_rasmap_layers(
    project_folder: PathLike,
    rasmap_path: Optional[PathLike] = None,
) -> list[dict[str, Any]]:
    """List terrain and land-classification layer names registered in .rasmap."""
    from . import _rasmap_layer_helper as _mlh

    project_folder = safe_resolve_path(project_folder)
    rasmap_path = Path(rasmap_path) if rasmap_path is not None else None
    if rasmap_path is None:
        candidates = sorted(project_folder.glob("*.rasmap"))
        rasmap_path = candidates[0] if candidates else None
    if rasmap_path is None or not Path(rasmap_path).exists():
        return []

    root = ET.parse(rasmap_path).getroot()
    records: list[dict[str, Any]] = []

    for layer in root.findall(".//Terrains/Layer"):
        filename = layer.attrib.get("Filename")
        resolved_path = _resolve_rasmap_filename(project_folder, filename)
        records.append(
            {
                "name": layer.attrib.get("Name", ""),
                "type": layer.attrib.get("Type", ""),
                "filename": filename,
                "resolved_path": str(resolved_path) if resolved_path else None,
                "layer_kind": "terrain",
            }
        )

    for layer in _mlh.top_level_map_layers(root):
        if layer.attrib.get("Type") not in _mlh.LAND_CLASSIFICATION_LAYER_TYPES:
            continue
        filename = layer.attrib.get("Filename")
        resolved_path = _resolve_rasmap_filename(project_folder, filename)
        records.append(
            {
                "name": layer.attrib.get("Name", ""),
                "type": layer.attrib.get("Type", ""),
                "filename": filename,
                "resolved_path": str(resolved_path) if resolved_path else None,
                "layer_kind": _infer_land_classification_kind(
                    filename,
                    _get_selected_parameter(layer),
                ),
            }
        )

    return records


def resolve_registered_layer_name(
    target_path: PathLike,
    layer_kind: str,
    *,
    project_folder: Optional[PathLike] = None,
    rasmap_path: Optional[PathLike] = None,
) -> str:
    """Resolve a RASMapper display name for discovery and UI reporting.

    Geometry-association attributes do not use this display label. Native
    HEC-RAS derives those layer names from the associated HDF filename stem.
    """
    target = safe_resolve_path(target_path)
    if project_folder is not None or rasmap_path is not None:
        project = safe_resolve_path(project_folder or Path(rasmap_path).parent)
        for record in list_registered_rasmap_layers(project, rasmap_path):
            resolved = record.get("resolved_path")
            if not resolved:
                continue
            if not _paths_equivalent(resolved, target):
                continue
            if record.get("layer_kind") == layer_kind:
                return record.get("name") or target.stem

        for record in list_registered_rasmap_layers(project, rasmap_path):
            resolved = record.get("resolved_path")
            if resolved and _paths_equivalent(resolved, target):
                return record.get("name") or target.stem
    return target.stem


def build_expected_geometry_association_attrs(
    hdf_path: PathLike,
    supplied_paths: Mapping[str, Optional[PathLike]],
    *,
    project_folder: Optional[PathLike] = None,
    rasmap_path: Optional[PathLike] = None,
    layer_names: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Build the expected ``/Geometry`` attrs for supplied association paths."""
    hdf_path = safe_resolve_path(hdf_path)
    base_folder = safe_resolve_path(project_folder or hdf_path.parent)
    layer_names = layer_names or {}
    expected: dict[str, str] = {}

    for key in FIELD_ORDER:
        path_value = supplied_paths.get(key)
        if path_value is None:
            continue
        field = GEOMETRY_ASSOCIATION_FIELDS[key]
        resolved_path = safe_resolve_path(path_value)
        # RasMapper's SetGeometryAssociation command constructs each associated
        # layer from the HDF filename. Its /Geometry "... Layername" attributes
        # therefore use Path.stem, not the independently configurable display
        # label in the project .rasmap. This is consistent in HEC-RAS 6.6 and
        # 7.0. Retain an explicit layer_names override for compatibility, but
        # make the default authoring path native-equivalent.
        layer_name = layer_names.get(key) or resolved_path.stem
        file_date = format_hec_file_date(resolved_path)

        expected[field["filename_attr"]] = format_hec_relative_path(
            resolved_path,
            base_folder,
        )
        expected[field["layer_attr"]] = layer_name
        if field.get("date_attr"):
            expected[field["date_attr"]] = file_date
        for attr_name in field.get("extra_date_attrs", ()):
            expected[attr_name] = file_date

    return expected


def write_geometry_association(
    hdf_path: PathLike,
    *,
    terrain_hdf_path: Optional[PathLike] = None,
    landcover_hdf_path: Optional[PathLike] = None,
    infiltration_hdf_path: Optional[PathLike] = None,
    sediment_soils_hdf_path: Optional[PathLike] = None,
    project_folder: Optional[PathLike] = None,
    rasmap_path: Optional[PathLike] = None,
    layer_names: Optional[Mapping[str, str]] = None,
    validate: bool = True,
    allow_plan_result_hdf: bool = False,
) -> Path:
    """Write HEC-RAS geometry association attrs with h5py."""
    import h5py

    hdf_path = safe_resolve_path(hdf_path)
    if not hdf_path.exists():
        raise FileNotFoundError(f"Geometry HDF not found: {hdf_path}")
    if is_plan_or_result_hdf(hdf_path) and not allow_plan_result_hdf:
        raise RuntimeError(
            "Refusing to mutate a plan/result HDF. Geometry association writes "
            f"are only supported for geometry HDFs: {hdf_path}"
        )

    supplied = {
        "terrain_hdf_path": terrain_hdf_path,
        "landcover_hdf_path": landcover_hdf_path,
        "infiltration_hdf_path": infiltration_hdf_path,
        "sediment_soils_hdf_path": sediment_soils_hdf_path,
    }
    if all(path is None for path in supplied.values()):
        raise ValueError("Provide at least one geometry association path.")

    resolved_paths: dict[str, Path] = {}
    for key, path_value in supplied.items():
        if path_value is None:
            continue
        resolved_path = safe_resolve_path(path_value)
        if not resolved_path.exists():
            raise FileNotFoundError(
                f"Association artifact not found for {key}: {resolved_path}"
            )
        resolved_paths[key] = resolved_path

    ensure_geometry_group(hdf_path)
    if {
        "landcover_hdf_path",
        "infiltration_hdf_path",
    }.intersection(resolved_paths):
        validate_geometry_extents_for_2d_classification(hdf_path)
    expected_attrs = build_expected_geometry_association_attrs(
        hdf_path,
        resolved_paths,
        project_folder=project_folder,
        rasmap_path=rasmap_path,
        layer_names=layer_names,
    )

    with h5py.File(str(hdf_path), "a") as hdf_file:
        geometry_attrs = hdf_file["Geometry"].attrs
        for attr_name, attr_value in expected_attrs.items():
            geometry_attrs[attr_name] = encode_hdf_attr(attr_value)

    if validate:
        observed = read_geometry_association(hdf_path, resolve_paths=True)
        mismatches = compare_expected_geometry_association_attrs(
            hdf_path,
            observed,
            expected_attrs,
        )
        if mismatches:
            raise RuntimeError(
                "Geometry association attributes did not persist: "
                + "; ".join(
                    f"{item['attribute']} expected {item['expected']!r}, "
                    f"observed {item['observed']!r}"
                    for item in mismatches
                )
            )

    return hdf_path


def build_set_geometry_association_args(
    hdf_path: PathLike,
    supplied_paths: Mapping[str, Optional[PathLike]],
    *,
    path_formatter: Optional[Callable[[Path], str]] = None,
) -> list[str]:
    """Build RasProcess.exe ``SetGeometryAssociation`` command arguments."""
    formatter = path_formatter or (lambda value: str(value))
    hdf_path = safe_resolve_path(hdf_path)
    args = [
        "SetGeometryAssociation",
        f"GeometryFilename={formatter(hdf_path)}",
    ]
    for key in FIELD_ORDER:
        path_value = supplied_paths.get(key)
        if path_value is None:
            continue
        field = GEOMETRY_ASSOCIATION_FIELDS[key]
        if not field.get("cli_arg"):
            raise ValueError(
                f"RasProcess.exe SetGeometryAssociation has no argument for {key}. "
                "Use RasMap.set_geometry_association(), which calls the native "
                "RasMapperLib setter."
            )
        args.append(f"{field['cli_arg']}={formatter(safe_resolve_path(path_value))}")
    return args


def compare_expected_geometry_association_attrs(
    hdf_path: PathLike,
    observed_association: Mapping[str, Any],
    expected_attrs: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Compare observed association attrs to expected HEC-RAS attrs."""
    hdf_path = safe_resolve_path(hdf_path)
    observed_attrs = observed_association.get("hdf_attrs", {})
    mismatches: list[dict[str, Any]] = []
    filename_attrs = {
        field["filename_attr"] for field in GEOMETRY_ASSOCIATION_FIELDS.values()
    }

    for attr_name, expected in expected_attrs.items():
        observed = observed_attrs.get(attr_name)
        if attr_name in filename_attrs:
            if not observed or not _paths_equivalent(
                resolve_association_attr_path(hdf_path, observed),
                resolve_association_attr_path(hdf_path, expected),
            ):
                mismatches.append(
                    {
                        "attribute": attr_name,
                        "expected": expected,
                        "observed": observed,
                    }
                )
            continue

        if observed != expected:
            mismatches.append(
                {
                    "attribute": attr_name,
                    "expected": expected,
                    "observed": observed,
                }
            )

    return mismatches


def compare_geometry_association_paths(
    observed_association: Mapping[str, Any],
    expected_paths: Mapping[str, PathLike],
) -> list[dict[str, Any]]:
    """Compare normalized association path keys in a read-association dict."""
    mismatches: list[dict[str, Any]] = []
    for key, expected_path in expected_paths.items():
        observed_path = observed_association.get(key)
        if not observed_path or not _paths_equivalent(observed_path, expected_path):
            mismatches.append(
                {
                    "key": key,
                    "expected": str(safe_resolve_path(expected_path)),
                    "observed": observed_path,
                }
            )
    return mismatches


def landcover_association_diagnostic(hdf_path: PathLike) -> Optional[str]:
    """Return a non-fatal diagnostic for a missing or broken land-cover link.

    HEC-RAS can successfully complete property-table generation while falling
    back to the 2D flow area's scalar Manning value.  A registered layer in
    ``.rasmap`` is not sufficient: the compiled geometry HDF must contain a
    valid ``Land Cover Filename`` association.
    """
    hdf_path = safe_resolve_path(hdf_path)
    try:
        association = read_geometry_association(hdf_path, resolve_paths=True)
    except Exception as exc:
        from .fast_hdf import reraise_required

        reraise_required(exc)
        return (
            f"Could not inspect the land-cover association on {hdf_path.name}: "
            f"{exc}. Property-table completion alone does not prove that "
            "spatial Manning values reached 'Cells Center Manning's n'."
        )

    raw_filename = association.get("landcover_raw_filename")
    resolved_path = association.get("landcover_hdf_path")
    if not raw_filename or not resolved_path:
        return (
            f"No land-cover association is stored on {hdf_path.name}. HEC-RAS "
            "may still report property-table success while using the 2D flow "
            "area's default Manning value for every cell. Associate the exact "
            "land-cover HDF before recomputing and manually review the final "
            "plan HDF 'Cells Center Manning's n' values."
        )

    if not Path(resolved_path).exists():
        return (
            f"The land-cover association on {hdf_path.name} resolves to a "
            f"missing file: {resolved_path}. HEC-RAS may fall back to the 2D "
            "flow area's default Manning value. Repair the association and "
            "manually review the final plan HDF 'Cells Center Manning's n' "
            "values."
        )
    return None


def _resolve_rasmap_filename(
    project_folder: Path,
    filename: Optional[Union[str, Path]],
) -> Optional[Path]:
    if filename in (None, ""):
        return None
    filename_text = _WINDOWS_ENV_VAR_PATTERN.sub(
        lambda match: os.environ.get(match.group(1), match.group(0)),
        str(filename).strip(),
    )
    posix_path = Path(filename_text)
    windows_path = PureWindowsPath(filename_text.replace("/", "\\"))
    if posix_path.is_absolute():
        return safe_resolve_path(posix_path)
    if windows_path.is_absolute():
        return safe_resolve_path(Path(str(windows_path)))
    relative_text = filename_text.replace("/", "\\")
    if relative_text.startswith(".\\") or relative_text.startswith("./"):
        relative_text = relative_text[2:]
    return safe_resolve_path(project_folder / Path(*PureWindowsPath(relative_text).parts))


def _get_selected_parameter(layer_elem: ET.Element) -> Optional[str]:
    # RASMapper stores the surface-fill parameter as an attribute or a child
    # element named ``SelectedParameterForSurfaceFillLabel``; this matches
    # ``_land_classification_helper.get_selected_parameter``.
    parameter = layer_elem.attrib.get("SelectedParameterForSurfaceFillLabel")
    if parameter and parameter.strip():
        return parameter.strip()
    parameter_elem = layer_elem.find("SelectedParameterForSurfaceFillLabel")
    if parameter_elem is not None and (parameter_elem.text or "").strip():
        return parameter_elem.text.strip()
    for child in layer_elem.iter():
        if child.tag == "Selected Parameter":
            text = (child.text or "").strip()
            return text or child.attrib.get("Name")
    return None


def _infer_land_classification_kind(
    filename: Optional[Union[str, Path]],
    selected_parameter: Optional[str],
) -> str:
    filename_str = str(filename or "").replace("\\", "/").lower()
    parameter = str(selected_parameter or "").strip().lower()
    if "infiltration" in filename_str:
        return "infiltration"
    if any(token in filename_str for token in ("soil", "ssurgo", "gssurgo")):
        return "soils"
    if parameter in {"manningsn", "percent impervious"}:
        return "landcover"
    if any(token in filename_str for token in ("landcover", "land classification")):
        return "landcover"
    if parameter == "id":
        return "landcover"
    return "unknown"


def _paths_equivalent(first: PathLike, second: PathLike) -> bool:
    try:
        return safe_resolve_path(first) == safe_resolve_path(second)
    except (OSError, RuntimeError, TypeError, ValueError):
        return os.path.normcase(str(first)) == os.path.normcase(str(second))


def _protect_windows_backup_acl(source: Path, backup: Path) -> None:
    """Apply the source DACL before writing backup contents on Windows."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.GetFileSecurityW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    api.GetFileSecurityW.restype = wintypes.BOOL
    api.SetFileSecurityW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
    )
    api.SetFileSecurityW.restype = wintypes.BOOL
    needed = wintypes.DWORD()
    api.GetFileSecurityW(str(source), 4, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(needed.value)
    if not api.GetFileSecurityW(
        str(source), 4, descriptor, len(descriptor), ctypes.byref(needed)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION:
    # keep the source entries without adding the sibling directory's grants.
    if not api.SetFileSecurityW(str(backup), 0x80000004, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def clear_geometry_infiltration(hdf_path: PathLike) -> Path:
    """Remove infiltration association metadata from a cloned geometry HDF."""
    record = _clear_geometry_layer_association(hdf_path, "infiltration_hdf_path")
    return record["geometry_hdf"]


def clear_geometry_percent_impervious(hdf_path: PathLike) -> dict:
    """Remove percent-impervious association metadata from a cloned geometry HDF."""
    return _clear_geometry_layer_association(hdf_path, "percent_impervious_hdf_path")


def _clear_association_attr_names(association_key: str) -> tuple[str, str]:
    """Return the HDF attribute family and names cleared for one association.

    The names come from ``GEOMETRY_ASSOCIATION_FIELDS``, the same table the
    setters and readers use, plus the ``<family> Date Last Modified`` copy
    that RAS Mapper writes on compiled 2D-area groups for every family.
    """
    field = GEOMETRY_ASSOCIATION_FIELDS[association_key]
    family = field["filename_attr"].removesuffix(" Filename")
    names = [field["filename_attr"], field["layer_attr"], field["date_attr"]]
    names.extend(field.get("extra_date_attrs", ()))
    names.append(f"{family} Date Last Modified")
    return family, tuple(dict.fromkeys(names))


def _clear_geometry_layer_association(hdf_path: PathLike, association_key: str) -> dict:
    """Clear one association's attributes with an in-place backup and byte rollback."""
    import h5py

    family, attr_names = _clear_association_attr_names(association_key)
    label = family.lower()
    backup_label = label.replace(" ", "-")
    if not re.search(r"\.g\d{2}\.hdf$", Path(hdf_path).name, re.IGNORECASE):
        raise ValueError(f"{label} clearing requires a .gNN.hdf geometry")
    path = _unredirected_path(hdf_path)

    def owned_geometry(handle):
        # Inspect the link before dereferencing an external writable target.
        link = handle.get("Geometry", getlink=True)
        if link is None:
            raise KeyError("Geometry")
        if (
            not isinstance(link, h5py.HardLink)
            or handle.get("Geometry", getclass=True) is not h5py.Group
        ):
            raise ValueError("/Geometry must be a directly linked, file-owned HDF group")
        geometry = handle["Geometry"]
        if geometry.file.id != handle.id:
            raise ValueError("/Geometry must be a directly linked, file-owned HDF group")
        return geometry

    def owned_member(group, name):
        # Inspect each link before dereferencing it: a soft or external link
        # could point into another file, which must never be read for editing.
        link = group.get(name, getlink=True)
        if not isinstance(link, h5py.HardLink):
            # Documented API contract: layout problems raise ValueError.
            raise ValueError(  # noqa: TRY004
                f"{group.name}/{name} must be a directly linked, file-owned HDF object"
            )
        member = group[name]
        if member.file.id != group.file.id:
            raise ValueError(
                f"{group.name}/{name} must be a directly linked, file-owned HDF object"
            )
        return member

    def association_groups(handle):
        geometry = owned_geometry(handle)
        yield geometry
        if geometry.get("2D Flow Areas", getlink=True) is None:
            return
        areas = owned_member(geometry, "2D Flow Areas")
        if not isinstance(areas, h5py.Group):
            return
        for name in areas:
            area = owned_member(areas, name)
            if not isinstance(area, h5py.Group):
                continue
            yield area
            if area.get(family, getlink=True) is not None:
                layer = owned_member(area, family)
                if isinstance(layer, h5py.Group):
                    yield layer

    def snapshot(handle):
        records = {}
        for group in association_groups(handle):
            attrs = {
                name: decode_hdf_attr(group.attrs[name])
                for name in attr_names
                if name in group.attrs
            }
            if attrs:
                records[group.name] = attrs
        return records

    with h5py.File(path, "r") as handle:
        before = snapshot(handle)
    record = {"geometry_hdf": path, "before": before, "after": {}}
    if not before:
        return record

    # Retain a handle to the original object for byte restoration; neither
    # success nor rollback renames, replaces, or changes its security metadata.
    with path.open("r+b") as original:
        original_stat = os.fstat(original.fileno())
        original_mode = stat.S_IMODE(original_stat.st_mode)
        # A filesystem hard link shares bytes with another name (for example a
        # delivered source geometry); editing it would edit that file too.
        if original_stat.st_nlink > 1:
            raise ValueError(
                f"{label} clearing refuses a geometry with other hard links; "
                "clear an independent copy"
            )
        # POSIX writes can clear set-ID bits. Refuse before writing if this
        # user cannot reapply those bits to the existing file object.
        if (
            os.name != "nt"
            and os.geteuid() != 0
            and original_mode & (stat.S_ISUID | stat.S_ISGID)
            and (
                original_stat.st_uid != os.geteuid()
                or (
                    original_mode & stat.S_ISGID
                    and original_stat.st_gid not in {*os.getgroups(), os.getegid()}
                )
            )
        ):
            raise PermissionError(
                "geometry set-ID mode cannot be preserved by this user"
            )

        def flush_original():
            original.flush()
            if (
                os.name != "nt"
                and stat.S_IMODE(os.fstat(original.fileno()).st_mode) != original_mode
            ):
                os.fchmod(original.fileno(), original_mode)
                if stat.S_IMODE(os.fstat(original.fileno()).st_mode) != original_mode:
                    raise PermissionError("geometry mode could not be restored")
            os.fsync(original.fileno())

        descriptor, backup_name = tempfile.mkstemp(
            prefix=f".{path.stem}-{backup_label}-backup-",
            suffix=".hdf.bak",
            dir=path.parent,
        )
        backup_path = Path(backup_name)
        mutated = False
        retain_backup = False
        try:
            with os.fdopen(descriptor, "w+b") as backup:
                if os.name == "nt":
                    _protect_windows_backup_acl(path, backup_path)
                # mkstemp restricts POSIX backups to the current user. Do not
                # copy mode/read-only flags onto the owned temporary sibling.
                shutil.copyfileobj(original, backup)
                backup.flush()
                os.fsync(backup.fileno())
                mutated = True  # Opening r+ can itself change HDF bytes.
                with h5py.File(path, "r+") as handle:
                    for group in association_groups(handle):
                        for name in attr_names:
                            if name in group.attrs:
                                del group.attrs[name]
                with h5py.File(path, "r") as handle:
                    record["after"] = snapshot(handle)
                if record["after"] or read_geometry_association(path).get(association_key):
                    raise RuntimeError(f"{label} association remained after clearing")
                flush_original()
            backup_path.unlink()
        except BaseException:
            if mutated:
                try:
                    with backup_path.open("rb") as backup:
                        original.seek(0)
                        original.truncate(0)
                        shutil.copyfileobj(backup, original)
                        flush_original()
                except BaseException as restore_error:
                    retain_backup = True
                    raise RuntimeError(
                        f"geometry byte restoration failed; recovery backup: {backup_path}"
                    ) from restore_error
            raise
        finally:
            if not retain_backup:
                backup_path.unlink(missing_ok=True)
    return record
