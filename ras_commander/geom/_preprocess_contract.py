"""Read-only input snapshots and native geometry-product completion checks.

Geometry text is authoritative when an incoming HDF still describes a parent.
Only native product datasets are invalidated; authored features are never restored
from a stale HDF. All HDF contexts close before native execution.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import h5py
import numpy as np

from ._breakline_controls import _protection_radius_flag
from ..fast_hdf import read_attr, read_typed

AREA = "Geometry/2D Flow Areas"
# A signed eight-digit coordinate fits six decimals in 16 columns.
# Even near zero in an SI flume, one micrometer is negligible compared with cell spacing.
_TEXT_TOLERANCE = 1e-6
CALIBRATION = "Geometry/Land Cover (Manning's n)/Calibration Table"
CELL_PRODUCTS = (
    "Cells Center Manning's n",
    "Cells Minimum Elevation",
    "Cells Surface Area",
    "Cells Volume Elevation Info",
    "Cells Volume Elevation Values",
)
FACE_PRODUCTS = (
    "Faces Area Elevation Info",
    "Faces Area Elevation Values",
    "Faces Low Elevation Centroid",
    "Faces Minimum Elevation",
)
FEATURES = {
    "Geometry/2D Flow Area Break Lines": "BreakLine Name=",
    "Geometry/Boundary Condition Lines": "BC Line Name=",
    "Geometry/Reference Lines": "Reference Line Name=",
    "Geometry/Structures": "Connection=",
}
REFINEMENT = "Geometry/2D Flow Area Refinement Regions"
ASSOCIATIONS = (
    "Terrain Filename",
    "Terrain Layername",
    "Land Cover Filename",
    "Land Cover Layername",
    "Infiltration Filename",
    "Infiltration Layername",
    "Percent Impervious Filename",
    "Percent Impervious Layername",
    "SI Units",
)


INFILTRATION_PRODUCTS = {
    "infiltration_scs": (
        "Curve Number",
        "Abstraction Ratio",
        "Minimum Infiltration Rate",
    ),
    "infiltration_deficit_constant": (
        "Maximum Deficit",
        "Initial Deficit",
        "Potential Percolation Rate",
    ),
    "infiltration_green_ampt": (
        "Wetting Front Suction",
        "Saturated Hydraulic Conductivity",
        "Initial Soil Water Content",
        "Saturated Soil Water Content",
    ),
}


def GeomParser_type_code(line: str) -> str:
    """Section type code of a ``Type RM Length L Ch R =`` header (``"1"``..``"6"``)."""
    return line.split("=", 1)[1].split(",", 1)[0].strip()


def _semantic(value):
    """Preserve values while ignoring fixed-string width and compound padding."""
    if isinstance(value, np.ndarray):
        if value.dtype.names:
            return (
                value.shape,
                tuple(value.dtype.names),
                tuple(_semantic(v) for v in value.flat),
            )
        return (value.shape, tuple(_semantic(v) for v in value.flat))
    if isinstance(value, np.void) and value.dtype.names:
        return tuple((n, _semantic(value[n])) for n in value.dtype.names)
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).rstrip(b"\x00")
    if isinstance(value, np.generic):
        return _semantic(value.item())
    if isinstance(value, float) and np.isnan(value):
        return ("nan",)
    return value


def _digest(value) -> str:
    return hashlib.sha256(repr(_semantic(value)).encode("utf-8")).hexdigest()


def _calibration_skeleton(value, *, blank_names=False) -> bool:
    """Recognize a base-only table with no numeric Manning overrides."""
    names = ("Land Cover Name", "Base Manning's n Value")
    if (
        value.ndim != 1
        or value.dtype.names != names
        or value.dtype[names[0]].kind != "S"
        or value.dtype[names[1]].kind != "f"
        or not np.isnan(value[names[1]]).all()
    ):
        return False
    classes = [bytes(name).rstrip(b"\x00") for name in value[names[0]]]
    if blank_names:
        return len(classes) <= 1 and not any(classes)
    # Duplicate class names do not establish an unambiguous native skeleton.
    return len(classes) == len(set(classes))


def _calibration_rows(value):
    """Return ``(value_fields, [(name, values), ...])`` or ``None`` for another layout.

    Field 0 names the land-cover class. Field 1 is the base override and every
    further field is one calibration region.
    """
    names = getattr(value, "dtype", np.dtype("f8")).names
    if (
        not names
        or len(names) < 2
        or value.ndim != 1
        or value.dtype[names[0]].kind != "S"
        or any(value.dtype[name].kind != "f" for name in names[1:])
    ):
        return None
    return (
        {name: value.dtype[name].str for name in names[1:]},
        [
            (
                bytes(row[names[0]]).rstrip(b"\x00").strip(),
                {name: float(row[name]) for name in names[1:]},
            )
            for row in value
        ],
    )


def _compare_calibration(before, after) -> dict:
    """Compare the override values of two calibration tables by class and column.

    HEC-RAS can rewrite this table while it preprocesses geometry. NaN means
    "no override; use the sidecar base value". Accepted rewrites keep every
    numeric base and regional override: a dropped blank-name row, reordered
    rows, ``/`` and ``\\`` sanitized to ``-`` in class names, and added all-NaN
    rows. Everything else is listed in ``issues``.
    """
    result = {
        "status": "unchanged",
        "blank_rows_dropped": 0,
        "rows_reordered": False,
        "renamed_classes": {},
        "added_empty_classes": [],
        "issues": [],
    }
    if _digest(before) == _digest(after):
        return result
    issues = result["issues"]

    def text(name):
        return name.decode("utf-8", "replace")

    def finish():
        result["status"] = "overrides_changed" if issues else "equivalent_rewrite"
        return result

    old, new = _calibration_rows(before), _calibration_rows(after)
    if old is None or new is None or old[0] != new[0]:
        issues.append("table columns changed")
        return finish()
    fields = list(old[0])

    # A blank name matches no class. NaN, or the 0 that some HEC-RAS versions
    # store there, is therefore not an override; any other value is unexplained.
    def split(rows, empty):
        named = [(name, values) for name, values in rows if name]
        blank = [values for name, values in rows if not name]
        odd = [v for v in blank if not all(np.isnan(x) or x in empty for x in v.values())]
        return named, blank, odd

    old_rows, old_blank, old_odd = split(old[1], (0.0,))
    new_rows, new_blank, new_odd = split(
        new[1], (0.0,) if any(0.0 in v.values() for v in old_blank) else ()
    )
    if old_odd or new_odd:
        issues.append("blank class name carries a numeric override")
    result["blank_rows_dropped"] = max(0, len(old_blank) - len(new_blank))

    def sanitized(name):
        return name.replace(b"/", b"-").replace(b"\\", b"-")

    def unique(rows, key):
        return len({key(name) for name, _ in rows}) == len(rows)

    # When sanitizing makes two classes identical, only exact names identify
    # them. Never merge such classes.
    key = sanitized
    if not (unique(old_rows, key) and unique(new_rows, key)):
        key = bytes
        if not (unique(old_rows, key) and unique(new_rows, key)):
            issues.append("duplicate class names")
            return finish()
        result["ambiguous_sanitized_names"] = True
    old_by, new_by = ({key(n): (n, v) for n, v in rows} for rows in (old_rows, new_rows))

    for name, (raw, values) in old_by.items():
        if name not in new_by:
            issues.append(f"class removed: {text(raw)}")
            continue
        new_raw, new_values = new_by[name]
        if new_raw != raw:
            result["renamed_classes"][text(raw)] = text(new_raw)
        for field in fields:
            a, b = values[field], new_values[field]
            if a == b or (np.isnan(a) and np.isnan(b)):
                continue
            kind = "added" if np.isnan(a) else "lost" if np.isnan(b) else "changed"
            issues.append(f"override {kind}: {text(raw)} [{field}] {a:g} -> {b:g}")
    for name, (raw, values) in new_by.items():
        if name in old_by:
            continue
        if all(np.isnan(v) for v in values.values()):
            result["added_empty_classes"].append(text(raw))
        else:
            issues.append(f"override added: {text(raw)}")
    result["rows_reordered"] = [n for n in old_by if n in new_by] != [
        n for n in new_by if n in old_by
    ]
    return finish()


def _unqualified_calibration(hdf_path: Path, before) -> dict:
    """Compare the calibration table when the rest of the contract is unqualified.

    Differences are evidence, not a failure. An absent table reports every
    named class as removed.
    """
    try:
        table = None
        if hdf_path.exists():
            with h5py.File(hdf_path, "r") as hdf:
                if isinstance(hdf.get(CALIBRATION), h5py.Dataset):
                    table = read_typed(hdf[CALIBRATION])
    except OSError as exc:
        return {"status": "not_compared", "issues": [f"geometry HDF is unreadable: {exc}"]}
    if table is not None:
        return _compare_calibration(before, table)
    result = _compare_calibration(before, before[:0])
    result.update(
        status="table_missing",
        issues=["calibration table is missing", *result["issues"]],
    )
    return result


def _projection_equal(before, after) -> bool:
    """Compare CRS definitions, including native equivalent WKT serialization."""
    from .GeomPreprocessor import GeomPreprocessor

    left = GeomPreprocessor._decode_hdf_attribute(before)
    right = GeomPreprocessor._decode_hdf_attribute(after)
    if left == right:
        return True
    try:
        from pyproj import CRS
        from pyproj.exceptions import CRSError
    except ImportError:
        return False

    try:
        return CRS.from_user_input(left).equals(
            CRS.from_user_input(right), ignore_axis_order=False
        )
    except (ValueError, TypeError, CRSError):
        return False


def _text_features(lines: list[str], prefix: str, arc: str) -> list[dict]:
    from .GeomParser import GeomParser

    features = []
    for index, line in enumerate(lines):
        if not line.startswith(prefix):
            continue
        name = line.split("=", 1)[1].strip()
        storage = ""
        controls = {}
        for end in range(index + 1, len(lines)):
            if "Storage Area=" in lines[end]:
                storage = lines[end].split("=", 1)[1].strip()
            for key, field in (
                ("BreakLine CellSize Min=", "Cell Spacing Near"),
                ("BreakLine CellSize Max=", "Cell Spacing Far"),
                ("BreakLine Near Repeats=", "Near Repeats"),
                ("BreakLine Protection Radius=", "Protection Radius"),
            ):
                if lines[end].startswith(key) and lines[end].split("=", 1)[1].strip():
                    controls[field] = float(lines[end].split("=", 1)[1])
            if lines[end].startswith(arc):
                count = int(lines[end].split("=", 1)[1].strip())
                values = []
                for raw in lines[end + 1 :]:
                    if len(values) >= count * 2:
                        break
                    values.extend(GeomParser.parse_fixed_width(raw, 16))
                if len(values) != count * 2:
                    raise ValueError(f"Malformed authored feature {name!r}")
                features.append(
                    {
                        "name": name,
                        "storage_area": storage,
                        "coordinates": np.asarray(values).reshape(count, 2),
                        "controls": controls,
                    }
                )
                break
            if lines[end].startswith(prefix):
                raise ValueError(f"Missing authored coordinates for {name!r}")
        else:
            raise ValueError(f"Missing authored coordinates for {name!r}")
    return features


def _control_matches(field: str, authored, stored, dtype) -> bool:
    """Compare representable controls without NumPy's unsafe integer casts."""
    try:
        if field == "Protection Radius":
            authored = _protection_radius_flag(authored)
        if not np.isfinite(authored):
            return False
        if dtype.kind in "iu":
            integer = int(authored)
            bounds = np.iinfo(dtype)
            if integer != authored or not bounds.min <= integer <= bounds.max:
                return False
            return int(stored) == integer
        if dtype.kind == "b" and authored not in (0, 1):
            return False
        with np.errstate(over="ignore", invalid="ignore"):
            converted = np.asarray(authored, dtype=dtype)
        return bool(np.isfinite(converted)) and float(stored) == float(converted)
    except (ValueError, TypeError, OverflowError):
        return False


def _feature_issues(
    hdf, path: str, features: list[dict], family="Polyline"
) -> list[str]:
    """Compare each serialized feature's identity and coordinates, in FID order."""
    issues = []
    if not features:
        if path in hdf and "Attributes" in hdf[path] and len(hdf[path]["Attributes"]):
            return [f"{path}: obsolete features remain"]
        return issues
    if path not in hdf:
        return [path]
    group = hdf[path]
    if any(
        name not in group
        for name in ("Attributes", f"{family} Info", f"{family} Points")
    ):
        return [f"{path}: missing authored feature geometry"]
    attrs, info, points = (
        group["Attributes"],
        group[f"{family} Info"],
        group[f"{family} Points"],
    )
    if (
        len(attrs) != len(features)
        or len(info) != len(features)
        or "Name" not in (attrs.dtype.names or ())
    ):
        return [f"{path}: authored feature identities differ"]
    if family == "Polygon" and (
        len(info.shape) != 2 or info.shape[1] != 4 or "Polygon Parts" not in group
    ):
        return [f"{path}: unsupported polygon part schema"]
    rows = read_typed(attrs)
    for index, feature in enumerate(features):
        # Native string fields are fixed width; names longer than the field are
        # not accepted as preserved identities by this contract.
        name = bytes(rows["Name"][index]).rstrip(b"\x00").decode("utf-8").rstrip()
        start, count = (int(v) for v in read_typed(info, (index, slice(None, 2))))
        if family == "Polygon":
            part_start, part_count = (int(v) for v in read_typed(info, (index, slice(2, 4))))
            parts = group["Polygon Parts"]
            if (
                part_count != 1
                or part_start < 0
                or part_start >= len(parts)
                or parts.shape[1:] != (2,)
                or not np.array_equal(read_typed(parts, part_start), [0, count])
            ):
                issues.append(f"{path}/{index}: unsupported polygon part ranges")
        coords = read_typed(points, slice(start, start + count))
        # HEC-RAS 7.0.1 stores an authored 1-point breakline verbatim (one
        # point, same coordinates); BLE San Gabriel areas carry 4-13 of them.
        # Accept a single point only for breaklines, and only when the text
        # also authors exactly one point; the coordinate check still applies.
        minimum = (
            1
            if path == "Geometry/2D Flow Area Break Lines"
            and feature["coordinates"].shape[0] == 1
            else 2
        )
        if (
            name != feature["name"]
            or start < 0
            or count < minimum
            or coords.shape != feature["coordinates"].shape
            or not np.allclose(coords, feature["coordinates"], rtol=0, atol=1e-6)
        ):
            issues.append(f"{path}/{index}: authored identity or coordinates changed")
        if feature["storage_area"]:
            area_field = next(
                (key for key in ("SA-2D", "2D Area Name") if key in attrs.dtype.names),
                None,
            )
            if (
                area_field is None
                or bytes(rows[area_field][index]).rstrip(b"\x00").decode().strip()
                != feature["storage_area"]
            ):
                issues.append(f"{path}/{index}: authored area association changed")
        if "bc_type" in feature and (
            "Type" not in (attrs.dtype.names or ())
            or _semantic(rows["Type"][index]) != feature["bc_type"]
        ):
            issues.append(f"{path}/{index}: authored BC Type changed")
        for field, value in feature.get("controls", {}).items():
            if field not in attrs.dtype.names or not _control_matches(
                field, value, rows[field][index], attrs.dtype[field]
            ):
                issues.append(f"{path}/{index}: authored {field} changed")
    return issues


def snapshot(
    geometry_path: Path, hdf_path: Path, *, require_complete_products: bool = True
) -> dict:
    """Bind authored text, HDF-only associations, calibration and current inputs."""
    from .GeomMesh import _mesh_hdf_consistency_issues, _read_mesh_metadata_from_text

    text = geometry_path.read_bytes()
    lines = text.decode("utf-8", errors="replace").splitlines()
    result = {
        "text_sha256": hashlib.sha256(text).hexdigest(),
        "areas": _read_mesh_metadata_from_text(geometry_path),
        "features": {
            path: sum(line.startswith(key) for line in lines)
            for path, key in FEATURES.items()
        },
        "inputs": {},
        "attributes": {},
        "feature_geometry": {
            "Geometry/2D Flow Area Break Lines": _text_features(
                lines, "BreakLine Name=", "BreakLine Polyline="
            ),
            "Geometry/Boundary Condition Lines": _text_features(
                lines, "BC Line Name=", "BC Line Arc="
            ),
            "Geometry/Reference Lines": _text_features(
                lines, "Reference Line Name=", "Reference Line Arc="
            ),
        },
        "manning_regions": [],
        "infiltration_methods": {},
        "projections": {},
        "native_perimeters": {},
        "contract_qualified": True,
    }
    # HEC-RAS writes one Geometry/Structures/Attributes row per structure:
    # bridges and culverts (``Bridge Culvert-``, section types 2-4), inline
    # structures (``IW Pilot Flow=``, type 5), lateral structures (type 6
    # sections, which carry no other marker line) and connections.
    lateral_structures = sum(
        line.startswith("Type RM Length L Ch R =")
        and GeomParser_type_code(line) == "6"
        for line in lines
    )
    bridge_culverts = sum(line.startswith("Bridge Culvert-") for line in lines)
    result["features"]["Geometry/Structures"] += (
        bridge_culverts
        + lateral_structures
        # ``SA/2D Area Conn=`` and ``Lat Struct=`` do not occur in native
        # geometries; they stay recognized so such text is never under-counted.
        + sum(
            line.startswith(("SA/2D Area Conn=", "IW Pilot Flow=", "Lat Struct="))
            for line in lines
        )
    )
    # Native 7.0.2 builds Structures/Property Tables for bridges and culverts
    # only; inline, lateral and connection structures have none.
    result["bridge_culverts"] = bridge_culverts
    # A malformed structure block can lack its normal feature marker. Only
    # ordinary cross-section type 1 is understood in the structure-free scope.
    from .GeomParser import GeomParser

    section_types = {
        GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
        .split(",", 1)[0]
        .strip()
        for line in lines
        if line.startswith("Type RM Length L Ch R =")
    }
    unsupported_sections = bool(section_types - {"1"})
    # Only 1D culverts, bridges and multiple openings have family curves here.
    result["requires_1d_structure_curves"] = bool(section_types & {"2", "3", "4"})
    # Metadata helper includes storage areas; only authored Is2D=-1 blocks belong
    # in the required mesh contract, including an invalid empty seed block.
    from .GeomStorage import GeomStorage

    blocks = list(GeomStorage._iter_storage_area_blocks(lines))
    two_d = {
        GeomStorage._extract_storage_area_name(block[2][0])
        for block in blocks
        if GeomStorage._inspect_storage_area_block(block[2])["is_2d"]
    }
    result["areas"] = {
        name: value for name, value in result["areas"].items() if name in two_d
    }
    if result["areas"] and (
        result["features"]["Geometry/Structures"] or unsupported_sections
    ):
        if require_complete_products:
            raise NotImplementedError(
                "GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED: authored 2D structures require a qualified native structure-product contract"
            )
        result["contract_qualified"] = False
        # HEC-RAS rewrites the calibration table with or without structures, so
        # this one comparison still applies. A blank skeleton has no override.
        if hdf_path.exists():
            with h5py.File(hdf_path, "r") as hdf:
                if isinstance(hdf.get(CALIBRATION), h5py.Dataset):
                    value = read_typed(hdf[CALIBRATION])
                    if _calibration_rows(value) is not None and not _calibration_skeleton(
                        value, blank_names=True
                    ):
                        result["calibration_table"] = value
        return result
    from .GeomParser import GeomParser

    result["seed_points"] = {}
    from .GeomMesh import _text_flow_area_perimeter

    result["perimeters"] = {
        name: _text_flow_area_perimeter(geometry_path, name) for name in two_d
    }
    for _, _, block in blocks:
        name = GeomStorage._extract_storage_area_name(block[0])
        if name not in two_d:
            continue
        info = GeomStorage._inspect_storage_area_block(block)
        result["areas"][name]["locked"] = info["settings"]["locked"]
        count = result["areas"][name]["seed_count"]
        if info["points_idx"] is None or count is None:
            raise ValueError(
                f"GEOMETRY_INPUT_INVALID: no computation points for {name}"
            )
        values = []
        for raw in block[info["points_idx"] + 1 : info["points_end"]]:
            values.extend(GeomParser.parse_fixed_width(raw, 16))
        if len(values) != int(count) * 2:
            raise ValueError(
                f"GEOMETRY_INPUT_INVALID: malformed computation points for {name}"
            )
        result["seed_points"][name] = np.asarray(values).reshape(int(count), 2)
    from .GeomLandCover import GeomLandCover

    for block in GeomLandCover._find_region_blocks(lines):
        if block["polygon_idx"] is None:
            continue  # A calibration table name alone is not a polygon override.
        features = _text_features(
            lines[block["start_idx"] : block["end_idx"]],
            "LCMann Region Name=",
            "LCMann Region Polygon=",
        )
        result["manning_regions"].extend(features)
    result["manning_region_interactions"] = []
    if result["manning_regions"]:
        from shapely.geometry import Polygon

        areas = GeomStorage.get_storage_area_polygons(geometry_path, exclude_2d=False)
        if any(list(areas["Name"]).count(name) != 1 for name in result["areas"]):
            raise ValueError(
                "GEOMETRY_INPUT_INVALID: incomplete current 2D perimeter inventory"
            )
        for feature in result["manning_regions"]:
            polygon = Polygon(feature["coordinates"])
            if not polygon.is_valid or polygon.is_empty:
                raise NotImplementedError(
                    "GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED: invalid or multipart Manning region requires a qualified interaction contract"
                )
            intersected = []
            for _, area in areas.iterrows():
                if area["Name"] not in result["areas"]:
                    continue
                if not area.geometry.is_valid or area.geometry.is_empty:
                    raise ValueError("GEOMETRY_INPUT_INVALID: invalid 2D perimeter")
                if not polygon.disjoint(area.geometry):
                    intersected.append(area["Name"])
            if len(intersected) > 1:
                raise NotImplementedError(
                    "GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED: multi-area Manning region requires a qualified interaction contract"
                )
            result["manning_region_interactions"].append(
                {
                    "name": feature["name"],
                    "areas": intersected,
                    "reason": "intersects_current_mesh"
                    if intersected
                    else "outside_current_mesh",
                }
            )
    if not hdf_path.exists():
        return result
    current = not _mesh_hdf_consistency_issues(geometry_path, hdf_path)
    with h5py.File(hdf_path, "r") as hdf:
        # An exact-topology mesh can retain more coordinate digits than a
        # 16-character text field. Bind that native ring only when its canonical
        # fixed-width serialization is exactly the current authored polygon.
        # A subsequent rewrite must still serialize to that same polygon.
        for name, ring in result["perimeters"].items():
            area = hdf.get(f"{AREA}/{name}")
            if area is not None and "Perimeter" in area:
                native = read_typed(area["Perimeter"])
                if _perimeter_serialization_matches(native, ring):
                    result["native_perimeters"][name] = native
        bc_path = "Geometry/Boundary Condition Lines"
        bc_features = result["feature_geometry"][bc_path]
        # A current feature mirror can contain explicitly authored native types.
        # Do not bind unrelated parent BC attributes to newly authored child lines.
        if bc_features and not _feature_issues(hdf, bc_path, bc_features):
            attrs = hdf[bc_path]["Attributes"]
            if "Type" in (attrs.dtype.names or ()):
                rows = read_typed(attrs)
                for index, feature in enumerate(bc_features):
                    value = _semantic(rows["Type"][index])
                    if value in (b"Internal", b"External", "Internal", "External"):
                        feature["bc_type"] = value
        for path in ("/", "Geometry", *(f"{AREA}/{name}" for name in result["areas"])):
            if path not in hdf:
                continue
            for name in (*ASSOCIATIONS, "Projection", "Units System"):
                if name in hdf[path].attrs:
                    if name == "Projection":
                        result["projections"][f"{path}@{name}"] = read_attr(hdf[path], name)
                    result["attributes"][f"{path}@{name}"] = _digest(
                        read_attr(hdf[path], name)
                    )
        for path in ("Projection", CALIBRATION):
            if path in hdf:
                value = read_typed(hdf[path])
                if path == CALIBRATION and _calibration_skeleton(value, blank_names=True):
                    # Native preprocessing can populate class names in an empty
                    # base-only skeleton. Keep authored/region tables exact.
                    result["calibration_skeleton_dtype"] = value.dtype
                else:
                    result["inputs"][path] = _digest(value)
                    if path == CALIBRATION and _calibration_rows(value) is not None:
                        # Native preprocessing can rewrite this table without
                        # changing an override; validate() compares values.
                        result["calibration_table"] = value
                if path == "Projection":
                    result["projections"][path] = read_typed(hdf[path])
        # Refinement regions are HDF-only authored input, including when the
        # cached parent topology has not yet been refreshed from child text.
        if REFINEMENT in hdf:
            result["features"][REFINEMENT] = len(hdf[REFINEMENT].get("Attributes", []))
            for name, obj in hdf[REFINEMENT].items():
                if isinstance(obj, h5py.Dataset):
                    result["inputs"][f"{REFINEMENT}/{name}"] = _digest(read_typed(obj))
        if "Geometry/Infiltration" in hdf:

            def capture_infiltration(name, obj):
                if isinstance(obj, h5py.Dataset) and name.split("/", 1)[0] not in (
                    "External Faces",
                    "Internal Faces",
                    "Internal Cells",
                ):
                    result["inputs"][f"Geometry/Infiltration/{name}"] = _digest(read_typed(obj))

            hdf["Geometry/Infiltration"].visititems(capture_infiltration)
        # Text-backed inputs are compared with their selected text, never with
        # an incoming mirror. Even a same-count HDF can contain unrounded seed
        # coordinates or outdated breakline controls. Native import canonicalizes
        # that mirror; the complete authored text must remain byte-identical.
        result["incoming_mesh_current"] = current
        from ..hdf.HdfInfiltration import HdfInfiltration
        from .GeomMesh import _decode_hdf_text

        for name in result["areas"]:
            area = hdf.get(f"{AREA}/{name}")
            raw = read_attr(area, "Infiltration Filename", None) if area is not None else None
            if raw is None and "Geometry" in hdf:
                raw = read_attr(hdf["Geometry"], "Infiltration Filename", None)
            filename = _decode_hdf_text(raw) if raw is not None else ""
            if filename:
                asset = Path(filename.replace("\\", "/"))
                if not asset.is_absolute():
                    asset = hdf_path.parent / asset
                result["infiltration_methods"][name] = (
                    HdfInfiltration._native_infiltration_layer_type(asset)
                )
    return result


def invalidate_products(hdf_path: Path) -> list[str]:
    """Remove recognized derived tables so file freshness cannot hide old products.

    The file keeps its modification time. HEC-RAS 6.6 discards the stored 2D
    mesh and builds a new one when the geometry HDF is newer than its text
    file, so this edit must not change which of the two is newer.
    """
    removed = []
    if not hdf_path.exists():
        return removed
    before = hdf_path.stat()
    with h5py.File(hdf_path, "r+") as hdf:
        from .GeomPreprocessor import GeomPreprocessor

        file_type = GeomPreprocessor._decode_hdf_attribute(hdf.attrs.get("File Type"))
        version = GeomPreprocessor._decode_hdf_attribute(hdf.attrs.get("File Version"))
        geometry_only_copy = file_type == "HEC-RAS Results" and not any(
            key in hdf for key in ("Results", "Event Conditions", "Plan Data")
        )
        if (
            (file_type != "HEC-RAS Geometry" and not geometry_only_copy)
            or not re.search(r"\.g\d{1,2}\.hdf$", hdf_path.name, re.IGNORECASE)
            or re.match(r"^HEC-RAS [567]\.\d+(?:\.\d+)?\b", version) is None
        ):
            raise ValueError(
                "GEOMETRY_CACHE_SCHEMA_UNSUPPORTED: product invalidation requires a HEC-RAS 5/6/7 geometry HDF or geometry-only results copy"
            )
        paths = [
            "Geometry/GeomPreprocess",
            "Geometry/Cross Sections/Property Tables",
            "Geometry/Cross Sections/Flow Distribution",
        ]
        for path in ("Geometry/Boundary Condition Lines", "Geometry/Reference Lines"):
            paths.extend(
                f"{path}/{name}"
                for name in (
                    "External Faces",
                    "Internal Cells",
                    "Internal Faces",
                    "Terrain Profiles Info",
                    "Terrain Profiles Values",
                )
            )
        paths.extend(
            f"Geometry/Land Cover (Manning's n)/{name}"
            for name in ("External Faces", "Internal Cells", "Internal Faces")
        )
        if AREA in hdf:
            for name, area in hdf[AREA].items():
                if not isinstance(area, h5py.Group):
                    continue
                paths.extend(
                    f"{AREA}/{name}/{product}"
                    for product in (
                        *CELL_PRODUCTS,
                        *FACE_PRODUCTS,
                        "Infiltration",
                        "Percent Impervious",
                    )
                )
                if "Property Tables Last Computed" in area.attrs:
                    del area.attrs["Property Tables Last Computed"]
        for path in paths:
            if path in hdf:
                del hdf[path]
                removed.append(path)
    os.utime(hdf_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    return removed


def _empty_face_perimeter(area: h5py.Group) -> bool:
    """Return whether native output stores no face intermediate points.

    HEC-RAS 7.0.1 writes ``Faces Perimeter Values`` as an empty ``(0, 0)``
    dataset when no face has intermediate points, for example a rectangular
    perimeter whose corners all become facepoints. Accept that empty layout,
    or ``(0, 2)``, only when every packed ``Faces Perimeter Info`` count is zero.
    """
    values = area.get("Faces Perimeter Values")
    info = area.get("Faces Perimeter Info")
    if not isinstance(values, h5py.Dataset) or not isinstance(info, h5py.Dataset):
        return False
    if values.shape not in ((0, 0), (0, 2)) or info.ndim != 2 or info.shape[1] != 2:
        return False
    return info.dtype.kind in "iu" and not np.any(read_typed(info)[:, 1])


def _topology_issues(area: h5py.Group) -> list[str]:
    """Check HEC-RAS 5/6 packed incidence, padding and reciprocal connectivity.

    Coordinates use the geometry CRS/units. Float32 native normals and lengths
    are compared at their storage precision; index/incidence checks are exact.
    This reads regenerated topology, never restores or binds stale parent arrays.
    """
    issues = []

    def read(name, rows=None, columns=None, integer=False):
        obj = area.get(name)
        if not isinstance(obj, h5py.Dataset):
            issues.append(f"{name}: missing topology")
            return None
        data = read_typed(obj)
        if (
            (columns is None and data.ndim != 1)
            or (columns is not None and (data.ndim != 2 or data.shape[1] != columns))
            or (rows is not None and len(data) != rows)
            or (integer and data.dtype.kind not in "iu")
        ):
            issues.append(f"{name}: invalid topology schema")
            return None
        return data.astype(np.int64) if integer else data

    centers = read("Cells Center Coordinate", columns=2)
    points = read("FacePoints Coordinate", columns=2)
    faces = read("Faces FacePoint Indexes", columns=2, integer=True)
    if any(value is None for value in (centers, points, faces)):
        return issues
    nc, npnt, nf = len(centers), len(points), len(faces)
    if not nc or not npnt or not nf:
        return ["empty topology"]
    for name, data in (
        ("Cells Center Coordinate", centers),
        ("FacePoints Coordinate", points),
    ):
        if not np.all(np.isfinite(data)):
            issues.append(f"{name}: nonfinite coordinates")
    adjacency = read("Faces Cell Indexes", nf, 2, integer=True)
    if np.any(faces < 0) or np.any(faces >= npnt) or np.any(faces[:, 0] == faces[:, 1]):
        issues.append("Faces FacePoint Indexes: invalid endpoint indexes")
    if adjacency is not None and (
        np.any(adjacency < 0)
        or np.any(adjacency >= nc)
        or np.any(adjacency[:, 0] == adjacency[:, 1])
    ):
        issues.append("Faces Cell Indexes: invalid adjacency")
    if issues:
        return issues  # Do not dereference malformed indexes.

    def packed(prefix, rows, value_name, columns=None):
        info = read(prefix + " Info", rows, 2, integer=True)
        values = read(value_name, columns=columns, integer=True)
        if info is None or values is None:
            return None, None
        # The packed native table is a partition, including zero-length rows.
        counts = info[:, 1]
        if np.any(info < 0) or np.any(counts > len(values)):
            issues.append(f"{prefix}: invalid packed ranges")
            return None, None
        ends = np.cumsum(counts)
        if ends[-1] != len(values) or not np.array_equal(info[:, 0], ends - counts):
            issues.append(f"{prefix}: invalid packed ranges")
            return None, None
        return np.repeat(np.arange(rows), counts), values

    cell_owner, cell_faces = packed(
        "Cells Face and Orientation", nc, "Cells Face and Orientation Values", 2
    )
    point_owner, point_faces = packed(
        "FacePoints Face and Orientation",
        npnt,
        "FacePoints Face and Orientation Values",
        2,
    )
    pc_owner, point_cells = packed(
        "FacePoints Cell", npnt, "FacePoints Cell Index Values"
    )

    def oriented(owner, values, targets, positive_column, name):
        if owner is None:
            return
        if (
            np.any(values[:, 0] < 0)
            or np.any(values[:, 0] >= nf)
            or not np.all(np.isin(values[:, 1], [-1, 1]))
        ):
            issues.append(f"{name}: invalid face indexes or orientations")
            return
        column = np.where(values[:, 1] == 1, positive_column, 1 - positive_column)
        ids = values[:, 0]
        if not np.array_equal(targets[ids, column], owner):
            issues.append(f"{name}: adjacency/orientation mismatch")
        # Each face has exactly one incidence on each side/endpoint.
        if not np.array_equal(np.sort(ids * 2 + column), np.arange(nf * 2)):
            issues.append(f"{name}: missing or duplicate face incidences")

    if adjacency is not None:
        oriented(cell_owner, cell_faces, adjacency, 0, "Cells Face and Orientation")
    oriented(point_owner, point_faces, faces, 1, "FacePoints Face and Orientation")

    obj = area.get("Cells FacePoint Indexes")
    cell_points = read_typed(obj) if isinstance(obj, h5py.Dataset) else None
    if (
        cell_points is None
        or cell_points.ndim != 2
        or len(cell_points) != nc
        or cell_points.dtype.kind not in "iu"
        or cell_points.shape[1] == 0
    ):
        issues.append("Cells FacePoint Indexes: invalid topology schema")
    elif np.any(cell_points < -1) or np.any(cell_points >= npnt):
        issues.append("Cells FacePoint Indexes: invalid point indexes")
    else:
        cell_points = cell_points.astype(np.int64)
        valid = cell_points >= 0
        if np.any(np.diff(valid.astype(int), axis=1) > 0) or np.any(
            valid.sum(axis=1) < 2
        ):
            issues.append(
                "Cells FacePoint Indexes: invalid trailing padding or empty cell"
            )
        cids, slots = np.nonzero(valid)
        cp = cids * npnt + cell_points[cids, slots]
        if len(np.unique(cp)) != len(cp):
            issues.append("Cells FacePoint Indexes: duplicate cell points")
        if pc_owner is not None:
            if np.any(point_cells < 0) or np.any(point_cells >= nc):
                issues.append("FacePoints Cell: invalid cell indexes")
            elif not np.array_equal(
                np.sort(cp), np.sort(point_cells * npnt + pc_owner)
            ):
                issues.append("FacePoints Cell: reciprocal cell/point mismatch")
        if cell_owner is not None and cell_faces is not None and not issues:
            endpoints = faces[cell_faces[:, 0]]
            referenced = (cell_owner[:, None] * npnt + endpoints).ravel()
            if not np.all(np.isin(referenced, cp)):
                issues.append(
                    "Cells FacePoint Indexes: cell faces reference other points"
                )

    normals = read("Faces NormalUnitVector and Length", nf, 3)
    delta = points[faces[:, 1]] - points[faces[:, 0]]
    lengths = np.linalg.norm(delta, axis=1)
    if np.any(lengths <= 0) or not np.all(np.isfinite(lengths)):
        issues.append("FacePoints Coordinate: degenerate face coordinates")
    elif normals is not None:
        expected_normals = np.column_stack(
            (delta[:, 1] / lengths, -delta[:, 0] / lengths, lengths)
        )
        if not np.all(np.isfinite(normals)) or not np.allclose(
            normals, expected_normals, rtol=2e-6, atol=2e-6
        ):
            issues.append("Faces NormalUnitVector and Length: face-coordinate mismatch")

    info = read("Faces Perimeter Info", nf, 2, integer=True)
    values = (
        np.empty((0, 2))
        if _empty_face_perimeter(area)
        else read("Faces Perimeter Values", columns=2)
    )
    if info is not None and values is not None:
        counts = info[:, 1]
        if (
            np.any(info < 0)
            or np.any(counts > len(values))
            or np.sum(counts) != len(values)
            or not np.array_equal(info[:, 0], np.cumsum(counts) - counts)
        ):
            issues.append("Faces Perimeter: invalid packed ranges")
        if not np.all(np.isfinite(values)):
            issues.append("Faces Perimeter Values: nonfinite coordinates")
    flags = read("FacePoints Is Perimeter", npnt, integer=True)
    if flags is not None and not np.all(np.isin(flags, [-1, 0])):
        issues.append("FacePoints Is Perimeter: invalid flags")
    return issues


def _points_match(native: np.ndarray, text: np.ndarray) -> bool:
    return bool(
        native.shape == text.shape and np.isfinite(native).all()
        and np.all(np.abs(native - text) <= _TEXT_TOLERANCE)
    )


def _perimeter_serialization_matches(
    native: np.ndarray, authored: np.ndarray, *, max_rounding: float | None = None
) -> bool:
    """Prove polygon identity after the existing fixed-width perimeter writer."""
    import shapely

    from .GeomParser import GeomParser
    from .GeomStorage import GeomStorage

    for ring in (native, authored):
        if (
            ring is None
            or ring.ndim != 2
            or ring.shape[1] != 2
            or len(ring) < 3
            or not np.all(np.isfinite(ring))
        ):
            return False
    lines = GeomStorage._format_surface_line_lines(native.tolist())
    serialized = np.asarray(
        [value for line in lines for value in GeomParser.parse_fixed_width(line, 16)]
    ).reshape(-1, 2)
    if max_rounding is not None and np.any(np.abs(serialized - native) > max_rounding):
        return False
    origin = authored[0]
    left, right = (
        shapely.Polygon(serialized - origin),
        shapely.Polygon(authored - origin),
    )
    return bool(
        left.is_valid and right.is_valid and not left.is_empty and left.equals(right)
    )


# HEC-RAS-written interior cell centers can differ from the native
# ``Cell Points`` they were generated from by one float64 ULP at the area's
# coordinate magnitude. Observed in the public Weise_2D example (SI flume,
# coordinates 0-16.45 m): 1,977 of 2,702 centers in the HEC-RAS 6.6 file and
# 1,963 in a HEC-RAS 7.0.1 regeneration, max |difference| 3.55e-15 m.
_CENTER_BINDING_ULPS = 2


def _centers_bind_seeds(centers: np.ndarray, seeds: np.ndarray, *, locked: bool = False) -> bool:
    """Compare centers with native seeds, allowing text rounding for locked meshes.

    The allowance is absolute, measured at the largest coordinate magnitude of
    the seeds (at least 1.0 CRS unit), not per element: a 1-ULP rounding of a
    16 m coordinate is many ULPs of a 0.025 m one.
    """
    if centers.shape != seeds.shape:
        return False
    if np.array_equal(centers, seeds):
        return True
    if not (np.all(np.isfinite(centers)) and np.all(np.isfinite(seeds))):
        return False
    magnitude = max(1.0, float(np.max(np.abs(seeds))) if seeds.size else 1.0)
    tolerance = _CENTER_BINDING_ULPS * np.spacing(magnitude)
    if locked:
        # HEC-RAS can rewrite Cell Points from text while retaining the stored centers.
        tolerance = max(tolerance, _TEXT_TOLERANCE)
    return bool(np.max(np.abs(centers - seeds)) <= tolerance)


def _mesh_binding_issues(
    area: h5py.Group, seeds: np.ndarray, ring: np.ndarray, *, locked: bool = False
) -> list[str]:
    """Bind native float64 coordinates to current text in its CRS and units.

    Interior rows match current native computation points within the
    allowance for regenerated or locked centers (see ``_centers_bind_seeds``). The caller
    validates that regenerated seed mirror against current text at one float64
    ULP for native decimal parsing; no incoming parent mirror is used.
    Remaining rows are native
    two-vertex ghost cells; their centers are not authored seeds. All native
    face polylines, including ghost-adjacent faces and packed intermediate
    vertices, must be covered by the current perimeter. Boundary arithmetic
    allows eight float64 ULPs at the original perimeter magnitude in source
    CRS units. Spatial predicates use a uniformly translated local frame to
    avoid cancellation in tiny buffers at large projected offsets; authored
    and native arrays remain unchanged. Spatial imports are local
    so nonspatial preprocessing does not require Shapely.
    """
    issues = []
    centers = read_typed(area["Cells Center Coordinate"])
    points = read_typed(area["FacePoints Coordinate"])
    if any(v.dtype.kind != "f" or v.dtype.itemsize != 8 for v in (centers, points)):
        return ["mesh coordinates: unsupported native coordinate precision"]
    if not _centers_bind_seeds(centers[: len(seeds)], seeds, locked=locked):
        issues.append(
            "Cells Center Coordinate: interior centers differ from authored computation points"
        )
    cell_points = area.get("Cells FacePoint Indexes")
    if (
        cell_points is not None
        and cell_points.ndim == 2
        and len(cell_points) == len(centers)
        and np.any((read_typed(cell_points, slice(len(seeds), None)) >= 0).sum(axis=1) != 2)
    ):
        issues.append("Cells FacePoint Indexes: ghost cells must have two vertices")
    if (
        ring is None
        or ring.ndim != 2
        or ring.shape[1] != 2
        or len(ring) < 3
        or not np.all(np.isfinite(ring))
    ):
        return issues + ["FacePoints Coordinate: invalid authored perimeter"]
    tolerance = 8 * np.spacing(max(1.0, float(np.max(np.abs(ring)))))
    if locked:
        tolerance = max(tolerance, _TEXT_TOLERANCE)
    origin = ring[0].copy()
    ring = ring - origin
    points = points - origin
    import shapely

    # Native rings can encode holes with doubled connecting edges. Noding and
    # build_area recover polygonal interiors without admitting those connector
    # lines as domain. This also honors reversed rings and nested holes.
    domain = shapely.build_area(
        shapely.node(shapely.LineString(np.vstack([ring, ring[0]])))
    )
    if domain.is_empty or not domain.is_valid:
        return issues + ["FacePoints Coordinate: invalid authored perimeter"]
    domain = domain.buffer(tolerance)
    shapely.prepare(domain)
    if not np.all(shapely.covers(domain, shapely.points(points))):
        issues.append("FacePoints Coordinate: points outside authored perimeter")
    faces = read_typed(area["Faces FacePoint Indexes"])
    info = read_typed(area["Faces Perimeter Info"])
    values = read_typed(area["Faces Perimeter Values"])
    if values.dtype.kind != "f" or values.dtype.itemsize != 8:
        return issues + [
            "Faces Perimeter Values: unsupported native coordinate precision"
        ]
    if _empty_face_perimeter(area):
        values = values.reshape(0, 2)
    values = values - origin
    if not np.all(shapely.covers(domain, shapely.points(values))):
        issues.append("Faces Perimeter Values: points outside authored perimeter")
    # Topology/ranges were checked before this function. Resolve the same
    # endpoint + indexed intermediates + endpoint sequence as HdfMesh. Never
    # use an endpoint chord for a bent boundary face. Batches bound GEOS memory;
    # prepared, vectorized coverage checks every interior/boundary segment.
    for first in range(0, len(faces), 32768):
        last = min(first + 32768, len(faces))
        packed = info[first:last].astype(np.int64)
        counts = packed[:, 1] + 2
        starts = np.cumsum(counts) - counts
        coordinates = np.empty((int(counts.sum()), 2), dtype=np.float64)
        coordinates[starts] = points[faces[first:last, 0]]
        coordinates[starts + counts - 1] = points[faces[first:last, 1]]
        owners = np.repeat(np.arange(last - first), packed[:, 1])
        offset = int(packed[0, 0])
        stop = int(packed[-1, 0] + packed[-1, 1])
        slots = np.arange(offset, stop) - packed[owners, 0] + 1
        coordinates[starts[owners] + slots] = values[offset:stop]
        lines = shapely.linestrings(
            coordinates, indices=np.repeat(np.arange(last - first), counts)
        )
        if not np.all(shapely.covers(domain, lines)):
            issues.append("Faces Perimeter: face segments outside authored perimeter")
            break
    return issues


def validate(
    geometry_path: Path, hdf_path: Path, expected: dict, started: float
) -> tuple[list[str], list[str], dict]:
    """Verify unchanged authored inputs and complete products for the current mesh."""
    from .GeomMesh import _mesh_hdf_consistency_issues

    changed = []
    missing = []
    evidence = {
        "schema": "ras-geometry-completion/v1",
        "areas": {},
        "text_sha256": expected["text_sha256"],
    }
    if (
        hashlib.sha256(geometry_path.read_bytes()).hexdigest()
        != expected["text_sha256"]
    ):
        changed.append("geometry text")
    if not expected.get("contract_qualified", True):
        evidence.update(
            status="not_qualified_for_structures",
            reason_code="GEOMETRY_COMPLETION_NOT_QUALIFIED_FOR_STRUCTURES",
            message="completion contract not qualified for structures",
            inputs_preserved=None,
            products_complete=False,
        )
        if "calibration_table" in expected:
            evidence["calibration_table"] = _unqualified_calibration(
                hdf_path, expected["calibration_table"]
            )
        return changed, [], evidence
    if not hdf_path.exists():
        return changed, ["geometry HDF"], evidence
    if hdf_path.stat().st_mtime < started - 2:
        missing.append("geometry HDF not freshly written")
    projection_cleared: list[str] = []
    with h5py.File(hdf_path, "r") as hdf:
        if (
            "calibration_skeleton_dtype" in expected
            or CALIBRATION in expected["inputs"]
        ) and not isinstance(hdf.get(CALIBRATION), h5py.Dataset):
            # A table that existed before must survive: its loss is both a lost
            # input and an incomplete product.
            missing.append(CALIBRATION)
        if "calibration_skeleton_dtype" in expected:
            if (
                CALIBRATION not in hdf
                or not isinstance(hdf[CALIBRATION], h5py.Dataset)
                or not _calibration_skeleton(read_typed(hdf[CALIBRATION]))
                # Native preprocessing can expand name storage without changing values.
                or hdf[CALIBRATION].dtype["Base Manning's n Value"]
                != expected["calibration_skeleton_dtype"]["Base Manning's n Value"]
            ):
                changed.append(CALIBRATION)
        for path, digest in expected["inputs"].items():
            if (
                path == CALIBRATION
                and "calibration_table" in expected
                and isinstance(hdf.get(path), h5py.Dataset)
            ):
                comparison = _compare_calibration(
                    expected["calibration_table"], read_typed(hdf[path])
                )
                evidence["calibration_table"] = comparison
                if comparison["issues"]:
                    changed.append(path)
                continue
            same = path in hdf and (
                _projection_equal(expected["projections"][path], read_typed(hdf[path]))
                if path in expected.get("projections", {})
                else _digest(read_typed(hdf[path])) == digest
            )
            if not same:
                changed.append(path)
        for key, digest in expected["attributes"].items():
            path, name = key.rsplit("@", 1)
            if name == "Projection" and (
                path not in hdf or name not in hdf[path].attrs
            ):
                # HEC-RAS derives Projection attributes from the project's
                # projection when it preprocesses. HEC-RAS 7.0.1 removes the
                # attribute when that projection is unavailable, for example
                # when the .rasmap names a missing .prj. A removed attribute is
                # HEC-owned output, not an authored input change. A remaining
                # attribute must still describe the same CRS (checked below).
                projection_cleared.append(key)
                continue
            if (
                path not in hdf
                or name not in hdf[path].attrs
                or not (
                    _projection_equal(
                        expected["projections"][key], read_attr(hdf[path], name)
                    )
                    if key in expected.get("projections", {})
                    else _digest(read_attr(hdf[path], name)) == digest
                )
            ):
                changed.append(key)
        for path, features in expected["feature_geometry"].items():
            changed.extend(_feature_issues(hdf, path, features))
        if "Geometry/GeomPreprocess" not in hdf or not len(
            hdf["Geometry/GeomPreprocess"]
        ):
            missing.append("Geometry/GeomPreprocess")

        def require(path, rows=None, columns=None):
            if path not in hdf or not isinstance(hdf[path], h5py.Dataset):
                missing.append(path)
                return None
            obj = hdf[path]
            if (rows is not None and (not obj.shape or obj.shape[0] != rows)) or (
                columns is not None and (len(obj.shape) != 2 or obj.shape[1] != columns)
            ):
                missing.append(f"{path}: invalid shape {obj.shape}")
                return None
            return obj

        def pair(path, family, rows, columns, active_rows=None):
            info = require(f"{path}/{family} Info", rows, 2)
            values = require(f"{path}/{family} Values", columns=columns)
            if info is None or values is None:
                return
            spans = read_typed(info)
            active = spans if active_rows is None else spans[:active_rows]
            if (
                np.any(spans < 0)
                or np.any(spans[:, 0] + spans[:, 1] > len(values))
                or np.any(active[:, 1] == 0)
            ):
                missing.append(f"{path}/{family}: invalid packed ranges")

        def attachments(
            path,
            table,
            count,
            identity,
            index_field,
            required_ids=None,
            allowed_areas=None,
        ):
            required_ids = (
                set(range(count)) if required_ids is None else set(required_ids)
            )
            if not required_ids and f"{path}/{table}" not in hdf:
                return
            obj = require(f"{path}/{table}")
            if obj is None:
                return
            fields = obj.dtype.names or ()
            if identity not in fields or index_field not in fields:
                missing.append(f"{path}/{table}: invalid attachment schema")
                return
            data = read_typed(obj)
            identifiers = data[identity]
            if (
                np.any(identifiers < 0)
                or np.any(identifiers >= count)
                or not required_ids.issubset(set(identifiers))
            ):
                missing.append(
                    f"{path}/{table}: invalid or missing feature attachments"
                )
            attrs = hdf.get(f"{path}/Attributes")
            area_field = next(
                (
                    field
                    for field in ("SA-2D", "2D Area Name")
                    if attrs is not None and field in (attrs.dtype.names or ())
                ),
                None,
            )
            if area_field is None:
                missing.append(f"{path}/{table}: missing area associations")
                return
            for fid in {int(v) for v in identifiers if 0 <= v < count}:
                area_name = (
                    bytes(read_typed(attrs)[area_field][fid]).rstrip(b"\x00").decode().strip()
                )
                if allowed_areas is not None and area_name not in allowed_areas[fid]:
                    missing.append(
                        f"{path}/{table}: attachment outside authored region interaction"
                    )
                area = evidence["areas"].get(area_name)
                limit = (
                    None
                    if area is None
                    else area[
                        "faces" if index_field == "Face Index" else "interior_cells"
                    ]
                )
                indices = data[index_field][identifiers == fid]
                if limit is None or np.any(indices < 0) or np.any(indices >= limit):
                    missing.append(f"{path}/{table}: indexes outside current mesh")

        for name, source in expected["areas"].items():
            if not source.get("seed_count"):
                missing.append(
                    f"{AREA}/{name}: authored 2D area has no computation points"
                )
                continue
            path = f"{AREA}/{name}"
            current_seeds = expected["seed_points"][name]
            collection = hdf.get(AREA)
            if collection is None or any(
                key not in collection
                for key in ("Attributes", "Cell Info", "Cell Points")
            ):
                changed.append(f"{AREA}: missing authored computation points")
            else:
                attrs = collection["Attributes"]
                names = [
                    bytes(value).rstrip(b"\x00").decode().strip()
                    for value in read_typed(attrs)["Name"]
                ]
                if names.count(name) != 1:
                    changed.append(f"{path}: authored area identity changed")
                else:
                    index = names.index(name)
                    start, count = (
                        int(v) for v in read_typed(collection["Cell Info"], (index, slice(None, 2)))
                    )
                    actual = read_typed(collection["Cell Points"], slice(start, start + count))
                    authored = expected["seed_points"][name]
                    # Native decimal parsing can differ from Python by one ULP.
                    # Bind only the regenerated mirror proven to represent the
                    # current text; never retain an incoming parent seed array.
                    if (
                        actual.shape != authored.shape
                        or actual.dtype.kind != "f"
                        or actual.dtype.itemsize != 8
                        or not np.all(np.isfinite(actual))
                        or not np.all(np.isfinite(authored))
                        or not np.all(
                            np.abs(actual - authored) <= np.abs(np.spacing(authored))
                        )
                    ):
                        changed.append(f"{path}: authored computation points changed")
                    else:
                        current_seeds = actual
            centers = require(f"{path}/Cells Center Coordinate", columns=2)
            faces = require(f"{path}/Faces FacePoint Indexes", columns=2)
            points = require(f"{path}/FacePoints Coordinate", columns=2)
            if centers is None or faces is None or points is None:
                continue
            cells, face_count = len(centers), len(faces)
            if cells < int(source["seed_count"]):
                missing.append(
                    f"{path}: fewer total cells than authored interior cells"
                )
            if cells == 0 or face_count == 0:
                missing.append(f"{path}: empty topology")
                continue
            if np.any(read_typed(faces) < 0) or np.any(read_typed(faces) >= len(points)):
                missing.append(f"{path}: invalid face point indexes")
            cell_indexes = require(f"{path}/Faces Cell Indexes", face_count, 2)
            if cell_indexes is not None and (
                np.any(read_typed(cell_indexes) < 0) or np.any(read_typed(cell_indexes) >= cells)
            ):
                missing.append(f"{path}: invalid face cell indexes")
            for product in CELL_PRODUCTS[:3]:
                # Complete topology is required even when all hydraulic property
                # arrays happen to be present and correctly sized.
                require(f"{path}/{product}", cells)
            for topology, rows, columns in (
                ("Cells Face and Orientation Info", cells, 2),
                ("Cells Face and Orientation Values", None, 2),
                ("Cells FacePoint Indexes", cells, None),
                ("Faces NormalUnitVector and Length", face_count, 3),
                ("Faces Perimeter Info", face_count, 2),
                ("Faces Perimeter Values", None, 2),
                ("FacePoints Cell Info", len(points), 2),
                ("FacePoints Cell Index Values", None, None),
                ("FacePoints Face and Orientation Info", len(points), 2),
                ("FacePoints Face and Orientation Values", None, 2),
                ("FacePoints Is Perimeter", len(points), None),
            ):
                if topology == "Faces Perimeter Values" and _empty_face_perimeter(
                    hdf[path]
                ):
                    continue
                require(f"{path}/{topology}", rows, columns)
            topology_issues = _topology_issues(hdf[path])
            missing.extend(f"{path}/{issue}" for issue in topology_issues)
            if not topology_issues:
                ring = expected["perimeters"][name]
                if name in expected.get("native_perimeters", {}):
                    native_ring = expected["native_perimeters"][name]
                    perimeter = hdf[path].get("Perimeter")
                    current = read_typed(perimeter) if perimeter is not None else None
                    if np.array_equal(current, native_ring):
                        ring = native_ring
                    elif (
                        current is not None
                        and (_points_match(current, native_ring) or _points_match(current[::-1], native_ring))
                        and _perimeter_serialization_matches(current, ring, max_rounding=_TEXT_TOLERANCE)
                    ):
                        ring = current
                    else:
                        changed.append(
                            f"{path}/Perimeter: bound native perimeter changed"
                        )
                missing.extend(
                    f"{path}/{issue}"
                    for issue in _mesh_binding_issues(
                        hdf[path],
                        current_seeds,
                        ring,
                        locked=source.get("locked", False),
                    )
                )
            for product in FACE_PRODUCTS[2:]:
                require(f"{path}/{product}", face_count)
            pair(path, "Cells Volume Elevation", cells, 2, int(source["seed_count"]))
            pair(path, "Faces Area Elevation", face_count, 4)
            area = hdf[path]
            # Infiltration has one value per interior cell, excluding ghost cells.
            interior = int(source["seed_count"])
            for family, association in (
                ("Infiltration", "Infiltration Filename"),
                ("Percent Impervious", "Percent Impervious Filename"),
            ):
                associated = bool(
                    _semantic(
                        read_attr(
                            area, association, read_attr(hdf["Geometry"], association, b"")
                        )
                    )
                )
                if not associated:
                    continue
                group = area.get(family)
                if group is None or not len(group):
                    missing.append(f"{path}/{family}")
                    continue
                require(f"{path}/{family}/Cell Center Classifications", interior)
                require(f"{path}/{family}/Face Center Classifications", face_count)
                if family == "Infiltration":
                    require(f"{path}/{family}/Properties")
                    method = expected["infiltration_methods"].get(name)
                    if method not in INFILTRATION_PRODUCTS:
                        missing.append(f"{path}/{family}: unverified associated method")
                    else:
                        for product in INFILTRATION_PRODUCTS[method]:
                            require(f"{path}/{family}/{product}", interior)
                else:
                    require(f"{path}/{family}/Percent Impervious", interior)
                for product, obj in group.items():
                    if isinstance(obj, h5py.Dataset) and product not in (
                        "Properties",
                        "Face Center Classifications",
                    ):
                        require(f"{path}/{family}/{product}", interior)
            evidence["areas"][name] = {
                "interior_cells": interior,
                "total_cells": cells,
                "faces": face_count,
            }
            if name in expected.get("native_perimeters", {}):
                evidence["areas"][name]["perimeter_binding"] = (
                    "exact_fixed_width_serialization"
                )

        for path, count in expected["features"].items():
            if not count:
                continue
            require(f"{path}/Attributes", count)
            if path.endswith("Boundary Condition Lines"):
                # Types choose the required family; an empty external table is not completion.
                attrs = hdf.get(f"{path}/Attributes")
                if attrs is not None and "Type" in (attrs.dtype.names or ()):
                    types = [bytes(v).rstrip(b"\x00").decode() for v in read_typed(attrs)["Type"]]
                    for kind, table in (
                        ("External", "External Faces"),
                        ("Internal", "Internal Cells"),
                        ("Internal", "Internal Faces"),
                    ):
                        ids = [i for i, value in enumerate(types) if value == kind]
                        if ids:
                            obj = require(f"{path}/{table}")
                            if obj is not None and (
                                "BC Line ID" not in (obj.dtype.names or ())
                                or not set(ids).issubset(set(read_typed(obj)["BC Line ID"]))
                            ):
                                missing.append(
                                    f"{path}/{table}: missing line attachments"
                                )
                            if obj is not None:
                                # Only the corresponding type must have rows;
                                # other IDs remain valid and bounded by mesh.
                                all_ids = (
                                    {int(v) for v in read_typed(obj)["BC Line ID"]}
                                    if "BC Line ID" in (obj.dtype.names or ())
                                    else set()
                                )
                                if not all_ids.issubset(set(range(count))):
                                    missing.append(
                                        f"{path}/{table}: invalid line indexes"
                                    )
                                field = (
                                    "Face Index" if "Faces" in table else "Cell Index"
                                )
                                if field not in (obj.dtype.names or ()):
                                    missing.append(f"{path}/{table}: missing {field}")
                                else:
                                    for fid in all_ids & set(range(count)):
                                        area_name = (
                                            bytes(read_typed(attrs)["SA-2D"][fid])
                                            .rstrip(b"\x00")
                                            .decode()
                                            .strip()
                                        )
                                        area = evidence["areas"].get(area_name)
                                        limit = (
                                            None
                                            if area is None
                                            else area[
                                                "faces"
                                                if field == "Face Index"
                                                else "interior_cells"
                                            ]
                                        )
                                        data = read_typed(obj)
                                        indices = data[field][data["BC Line ID"] == fid]
                                        if (
                                            limit is None
                                            or np.any(indices < 0)
                                            or np.any(indices >= limit)
                                        ):
                                            missing.append(
                                                f"{path}/{table}: indexes outside current mesh"
                                            )
                    if any(t not in ("Internal", "External") for t in types):
                        missing.append(f"{path}/Attributes: invalid BC Type")
                else:
                    missing.append(f"{path}/Attributes: missing BC Type")
            elif path.endswith("Reference Lines"):
                attachments(
                    path, "Internal Cells", count, "Reference Line ID", "Cell Index"
                )
                attachments(
                    path, "Internal Faces", count, "Reference Line ID", "Face Index"
                )
                pair(path, "Terrain Profiles", count, 2)
            elif path.endswith("Structures"):
                # Only bridges and culverts get native property tables.
                if expected.get("bridge_culverts", count) and (
                    f"{path}/Property Tables" not in hdf
                    or not len(hdf[f"{path}/Property Tables"])
                ):
                    missing.append(f"{path}/Property Tables")
        if expected["manning_regions"]:
            path = "Geometry/Land Cover (Manning's n)"
            changed.extend(
                _feature_issues(hdf, path, expected["manning_regions"], "Polygon")
            )
            count = len(expected["manning_regions"])
            require(f"{path}/Attributes", count)
            interactions = expected["manning_region_interactions"]
            evidence["manning_region_interactions"] = interactions
            active = [i for i, region in enumerate(interactions) if region["areas"]]
            for table, field in (
                ("External Faces", "Face Index"),
                ("Internal Faces", "Face Index"),
                ("Internal Cells", "Cell Index"),
            ):
                attachments(
                    path,
                    table,
                    count,
                    "Region ID",
                    field,
                    active,
                    {i: region["areas"] for i, region in enumerate(interactions)},
                )
        # A culvert, bridge or multiple-opening section (types 2-4) needs
        # family curves even when its ``Bridge Culvert-`` marker is absent.
        if expected.get("requires_1d_structure_curves"):
            path = "Geometry/Structures/Property Tables"
            if path not in hdf or not isinstance(hdf[path], h5py.Group) or not len(hdf[path]):
                missing.append(path)
    if expected["areas"]:
        # Cell centers are regenerated products. _mesh_binding_issues already
        # binds them to the authored computation points and reports a mismatch
        # as an incomplete product, not as a changed input.
        changed.extend(
            _mesh_hdf_consistency_issues(
                geometry_path, hdf_path, compare_seed_coordinates=False
            )
        )
    evidence.update(
        inputs_preserved=not changed,
        products_complete=not missing,
        projection_attributes_cleared=sorted(projection_cleared),
    )
    return sorted(set(changed)), sorted(set(missing)), evidence
