"""Typed native dataset and attribute routing for public HDF readers (bridge API 11 or 12).

``read(dataset, selection)`` returns exactly what ``dataset[selection]`` returns
with h5py: same dtype (compounds included), shape, values and bits. When the
dataset belongs to a family that the pinned engine reads *typed* (Wave 8 mesh
geometry and 2D line families, Wave 2 1D geometry/results/summary/structures),
the values come from that typed engine reader instead of h5py. Wave 3 stored
families (pipes, reference lines/points, breach, plan metadata tables, land
cover/infiltration sidecars, terrain, sediment, encroachments, Event
Conditions, steady output, non-Base output blocks) are found through the
engine's ``stored_family_index``: supported numeric, compound and byte-bitfield
datasets are read with ``read_family_dataset``/``read_output_block``. Datasets
the engine lists but does not qualify (for example pipe summaries without a
stored ``Location``) keep their exact literal values through the generic reader.

Backend policy follows :mod:`ras_commander.fast_hdf`:

- ``python`` (``RAS_COMMANDER_FAST_HDF=0``): h5py only.
- ``auto``: typed engine read; any engine refusal or failure falls back to the
  h5py read, so public results and exceptions stay exactly the h5py ones.
- ``rust`` (``required``): typed routes must succeed or raise ``FastHdfError``.

Datasets outside every typed family use the generic native reader
(``fast_hdf.read_dataset``); in auto mode any native failure there (including
Corrupt/checksum refusals) also falls back to h5py. Fixed-length text datasets
are served by the engine's ``raw_fixed_strings`` with h5py's NULLPAD byte rule
(:func:`_fixed_strings`). Variable-length text and text-only compound identity
tables stay on h5py in every mode (recorded as ``h5py-metadata``): this is the
documented required-mode metadata exception. A
compound with any numeric member and no typed route is value data: auto reads it
with h5py (``h5py-fallback``/``untyped-compound``) and required mode refuses.
When the engine failed a whole read family (``stored_family_index`` failures),
that failure is reported in the required-mode refusal and in the trace
(``diagnostic`` entries) instead of being dropped.

Attributes (:func:`read_attrs`, :func:`read_attr`) come from the engine's typed
group and dataset attributes in every mode, including datasets outside every
read family; NULL dataspaces become ``h5py.Empty`` and bitfields the matching
unsigned integers, exactly as h5py. Values the engine cannot reproduce fall back
to h5py in auto mode and are refused in required mode.

Selections are validated with h5py's own selector before any native read, so an
invalid selection raises h5py's exact exception in every mode. Basic selections
and single increasing integer vectors are served natively; field names, boolean
masks, non-integer vectors (an empty list included) and scalar-dataspace
indexing are left to h5py (refused in required mode).

``trace_reads()`` records the backend that served each read made *through these
wrappers*. It is not a complete I/O audit: reads a caller makes directly with
h5py are invisible to it (the route-1 gate intercepts h5py separately).
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
from threading import RLock

import h5py
import numpy as np

from ._native_scope import one_read as _one_read
from .LoggingConfig import get_logger

logger = get_logger(__name__)

_DEFAULT_MAX_BYTES = 67108864
_TRACE: ContextVar = ContextVar("ras_commander_typed_trace", default=None)

UNSTEADY_BASE = "Results/Unsteady/Output/Output Blocks/Base Output"
STEADY_BASE = "Results/Steady/Output/Output Blocks/Base Output"
XS_RESULT_GROUPS = {
    f"{STEADY_BASE}/Steady Profiles/Cross Sections": "steady",
    f"{UNSTEADY_BASE}/Unsteady Time Series/Cross Sections": "unsteady",
}
SUMMARY_GROUP = f"{UNSTEADY_BASE}/Summary Output"
STRUCTURE_GROUPS = {
    f"{UNSTEADY_BASE}/Unsteady Time Series/Inline Structures": ("inline_structure", "unsteady"),
    f"{UNSTEADY_BASE}/Unsteady Time Series/Bridges": ("bridge", "unsteady"),
    f"{UNSTEADY_BASE}/Unsteady Time Series/Culverts": ("culvert", "unsteady"),
    f"{UNSTEADY_BASE}/Unsteady Time Series/Pumping Stations": ("pump_station", "unsteady"),
    f"{STEADY_BASE}/Steady Profiles/Lateral Structures": ("lateral_structure", "steady"),
    f"{STEADY_BASE}/Steady Profiles/Storage Areas": ("storage_area", "steady"),
}
# Unsteady storage areas are not a one_d structure family in the engine; their
# identity-checked reader is structure_inventory / read_structure_series.
UNSTEADY_STRUCTURE_GROUPS = {
    f"{UNSTEADY_BASE}/Unsteady Time Series/Storage Areas": "storage_area",
}
LINE_GROUPS = {
    "Geometry/Cross Sections": ("cross_section_cut_lines", "Polyline"),
    "Geometry/River Centerlines": ("river_centerlines", "Polyline"),
    "Geometry/River Bank Lines": ("river_bank_lines", "Polyline"),
    "Geometry/River Edge Lines": ("river_edge_lines", "Polyline"),
    "Geometry/River Flow Paths": ("river_flow_paths", "Flow Path Lines"),
}
LINE_FAMILY_IN_GROUPS = {
    "Geometry/Structures": ("structure_centerlines", "Centerline"),
    "Geometry/Storage Areas": ("storage_area_polygons", "Polygon"),
}
GEOMETRY_GROUPS = {
    "Geometry/Structures": "structures",
    "Geometry/Pump Stations": "pump_stations",
    "Geometry/Storage Areas": "storage_areas",
}
FAMILIES_2D = {
    "Geometry/Boundary Condition Lines": ("boundary_conditions", "Polyline"),
    "Geometry/2D Flow Area Break Lines": ("breaklines", "Polyline"),
    "Geometry/2D Flow Area Refinement Regions": ("refinement_regions", "Polygon"),
    "Geometry/Reference Lines": ("reference_lines", "Polyline"),
    "Geometry/Land Cover (Manning's n)": ("calibration_regions", "Polygon"),
}
XS_FIELDS = {
    "Station Elevation Info": ("station_elevation", "info"),
    "Station Elevation Values": ("station_elevation", "values"),
    "Manning's n Info": ("mannings_n", "info"),
    "Manning's n Values": ("mannings_n", "values"),
    "Obstruction Info": ("blocked_obstructions", "info"),
    "Obstruction Blocks": ("blocked_obstructions", "values"),
    "Ineffective Info": ("ineffective_areas", "info"),
    "Ineffective Blocks": ("ineffective_areas", "values"),
    "Deck High Info": ("deck_high", "info"),
    "Deck High Values": ("deck_high", "values"),
    "Deck Low Info": ("deck_low", "info"),
    "Deck Low Values": ("deck_low", "values"),
    "Property Tables/XSEC Info": ("property_table", "info"),
    "Property Tables/XSEC Value": ("property_table", "values"),
    "Property Tables/Cell Info": ("property_cells", "info"),
    "Property Tables/Cell Value": ("property_cells", "values"),
}
MESH_FIELDS = {
    "Faces Minimum Elevation": "face_minimum_elevation",
    "Cells Center Manning's n": "cell_mannings_n",
    "FacePoints Is Perimeter": "face_point_is_perimeter",
    "Cells Center Coordinate": "cell_centers",
    "Cells Minimum Elevation": "cell_minimum_elevation",
    "FacePoints Coordinate": "face_points",
    "Faces FacePoint Indexes": "face_point_indexes",
    "Faces Cell Indexes": "face_cell_indexes",
    "Faces NormalUnitVector and Length": "face_normals_and_length",
    "Faces Perimeter Info": "face_perimeter_info",
    "Faces Perimeter Values": "face_perimeter_values",
    "Cells Face and Orientation Info": "cell_face_info",
    "Cells Face and Orientation Values": "cell_face_values",
    "Cells FacePoint Indexes": "cell_face_point_indexes",
    "Perimeter": "perimeter",
    "Faces Area Elevation Info": "face_area_elevation_info",
    "Faces Area Elevation Values": "face_area_elevation_values",
    "Cells Volume Elevation Info": "cell_volume_elevation_info",
    "Cells Volume Elevation Values": "cell_volume_elevation_values",
}


class TypedRouteError(RuntimeError):
    """A typed engine result does not reproduce the stored dataset."""


# --------------------------------------------------------------------------- trace
@contextmanager
def trace_reads():
    """Record ``{"path", "backend", "route"}`` (plus ``detail`` when set) for every read served here.

    ``backend == "diagnostic"`` entries carry no read: they report engine family
    failures that explain how a dataset was served (``detail``)."""
    records = []
    token = _TRACE.set(records)
    try:
        yield records
    finally:
        _TRACE.reset(token)


def _record(path, backend, route=None, detail=None):
    records = _TRACE.get()
    if records is not None:
        record = {"path": path, "backend": backend, "route": route}
        if detail is not None:
            record["detail"] = detail
        records.append(record)


# --------------------------------------------------------------------------- cache
_cache = OrderedDict()
_cache_lock = RLock()
_CACHE_LIMIT = 16


def clear_cache(path=None):
    from .fast_hdf import _comparable

    resolved = None if path is None else _comparable(Path(path).resolve())
    with _cache_lock:
        for key in list(_cache):
            if resolved is None or _comparable(key[0]) == resolved:
                del _cache[key]


def clear_cache_under(root):
    """Drop the cached results of every file inside the directory ``root``."""
    from .fast_hdf import _comparable

    prefix = _comparable(Path(root).resolve()).rstrip("\\/") + os.sep
    with _cache_lock:
        for key in list(_cache):
            if _comparable(key[0]).startswith(prefix):
                del _cache[key]


def _engine(module, file_path, name, *args, **kwargs):
    """Call the path-based engine entry point ``name`` for ``file_path``.

    Inside a public call it reads through the call's cached native session when
    the extension supports session sources (``fast_hdf._typed_source``).
    """
    from . import fast_hdf

    return fast_hdf.typed_call(module, file_path, name, *args, **kwargs)


def _cached(file_path, call_key, loader):
    from . import fast_hdf

    enabled = os.environ.get("RAS_COMMANDER_HDF_SESSION_CACHE", "1").strip().lower() not in {
        "0", "false", "off"}
    if not enabled:
        return loader()
    resolved = Path(fast_hdf._resolved(file_path))
    stat = fast_hdf._stat(resolved)
    key = (str(resolved), stat.st_size, stat.st_mtime_ns, call_key)
    with _cache_lock:
        for old in list(_cache):
            if old[0] == key[0] and old[1:3] != key[1:3]:
                del _cache[old]
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    value = loader()
    with _cache_lock:
        _cache[key] = value
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)
    return value


# --------------------------------------------------------------------------- routes
def route_for(name):
    """Return the typed route for an HDF dataset path, or None."""
    path = name.strip("/")
    parent, _, leaf = path.rpartition("/")
    for group, (kind, mode) in STRUCTURE_GROUPS.items():
        if path.startswith(group + "/"):
            rest = path[len(group) + 1:]
            structure, _, relative = rest.partition("/")
            if relative:
                return ("structure_series", kind, mode, structure, relative)
            return ("structure_family", kind, mode, None, structure)
    for group, family in UNSTEADY_STRUCTURE_GROUPS.items():
        if path.startswith(group + "/"):
            structure, _, relative = path[len(group) + 1:].partition("/")
            if relative:
                return ("unsteady_structure_series", family, structure, relative)
            return ("unsteady_structure_series", family, None, structure)
    for group, mode in XS_RESULT_GROUPS.items():
        if path.startswith(group + "/"):
            return ("xs_result", mode, path[len(group) + 1:])
    if path.startswith(SUMMARY_GROUP + "/"):
        family, _, rest = path[len(SUMMARY_GROUP) + 1:].partition("/")
        if family != "2D Flow Areas" and rest:
            return ("one_d_summary", family, rest)
        return None
    if path.startswith("Geometry/Cross Sections/"):
        rel = path[len("Geometry/Cross Sections/"):]
        if rel in XS_FIELDS:
            return ("xs_geometry",) + XS_FIELDS[rel]
    if parent in LINE_FAMILY_IN_GROUPS:
        family, prefix = LINE_FAMILY_IN_GROUPS[parent]
        if leaf in {f"{prefix} {s}" for s in ("Info", "Parts", "Points")}:
            # Packed geometry is served by the validated line family, not the raw group dump.
            return ("line_family", family, leaf)
    for group, family in GEOMETRY_GROUPS.items():
        if path.startswith(group + "/"):
            return ("geometry_group", family, path[len(group) + 1:])
    if parent in LINE_GROUPS:
        family, prefix = LINE_GROUPS[parent]
        if leaf == "Attributes" or leaf in {f"{prefix} {s}" for s in ("Info", "Parts", "Points")}:
            return ("line_family", family, leaf)
    if parent in FAMILIES_2D:
        family, prefix = FAMILIES_2D[parent]
        return ("geometry_family", family, leaf)
    if parent == "Geometry/Junctions" and leaf in {"Attributes", "Points"}:
        return ("junctions", leaf)
    if parent == "Geometry/IC Points" and leaf in {"Attributes", "Points"}:
        return ("initial_condition_point_geometry", leaf)
    if parent == "Geometry/Reference Points" and leaf in {"Attributes", "Points"}:
        return ("reference_point_geometry", leaf)
    if parent == "Geometry/Cross Section Interpolation Surfaces":
        return ("interpolation_surfaces", leaf)
    if path in {"Geometry/2D Flow Areas/Attributes", "Geometry/2D Flow Areas/Cell Info"}:
        return ("mesh_tables", leaf)
    if path.startswith("Geometry/2D Flow Areas/"):
        rest = path[len("Geometry/2D Flow Areas/"):]
        area, _, dataset = rest.partition("/")
        if dataset in MESH_FIELDS:
            return ("mesh_geometry", area, MESH_FIELDS[dataset])
    return None


def _compound(table, dataset):
    """Rebuild the h5py structured array from the engine's exact stored bytes."""
    dtype = dataset.dtype
    if dtype.names is None:
        raise TypedRouteError(f"{dataset.name}: engine returned a compound for a non-compound dataset")
    raw = table["raw_bytes"]
    shape = tuple(int(n) for n in table["shape"])
    if shape != dataset.shape:
        raise TypedRouteError(f"{dataset.name}: compound shape {shape} versus {dataset.shape}")
    if len(raw) != int(np.prod(shape, dtype=np.int64)) * dtype.itemsize:
        raise TypedRouteError(f"{dataset.name}: compound byte length differs from h5py itemsize")
    columns = [(c["name"], int(c["byte_offset"])) for c in table["columns"]]
    expected = [(n, int(dtype.fields[n][1])) for n in dtype.names]
    if columns != expected:
        raise TypedRouteError(f"{dataset.name}: compound member layout differs from h5py")
    values = np.frombuffer(bytes(raw), dtype=dtype).reshape(shape).copy()
    for column in table["columns"]:
        _h5py_fixed_text(values, column, dataset)
    return values


def _h5py_fixed_text(values, column, dataset):
    """Apply HDF5's fixed-string conversion that h5py's NULLPAD memory type triggers.

    h5py reads fixed strings as NumPy ``S`` (HDF5 NULLPAD). A stored NULLPAD member is
    copied unchanged. A NULLTERM member is cut at its first NUL and a SPACEPAD member
    loses its trailing spaces; the rest of the field is zero-filled, exactly as
    HDF5's string conversion does. The engine returns the stored bytes, so the same
    rule is applied here from the engine's member padding evidence.
    """
    kind = column.get("attribute_type") or {}
    if kind.get("kind") != "fixed_string":
        return
    name = column["name"]
    field = values.dtype.fields[name][0]
    if field.kind != "S" or field.itemsize != int(kind["width"]):
        raise TypedRouteError(f"{dataset.name}: member {name} is not a fixed string of the stored width")
    padding = kind.get("padding")
    if padding == "null_pad":
        return
    if padding not in {"null_terminate", "space_pad"}:
        raise TypedRouteError(f"{dataset.name}: member {name} has unproven string padding {padding}")
    raw = np.frombuffer(values[name].tobytes(), dtype=np.uint8).reshape(-1, field.itemsize).copy()
    _apply_h5py_padding(raw, padding)
    values[name] = raw.view(field).reshape(values[name].shape)


def _apply_h5py_padding(rows, padding):
    """Zero, in place, the bytes HDF5's conversion to NULLPAD drops from ``(n, width)`` uint8 rows.

    SPACEPAD loses its trailing spaces (``data.rstrip(b" ")``) and NULLTERM
    everything from its first NUL (``data[:data.find(b"\0")]``); NULLPAD rows are
    unchanged. This is the per-row byte rule in vectorized form: it zeroes
    exactly the same bytes, without a Python loop over the rows.
    """
    if padding == "space_pad":
        drop = np.logical_and.accumulate(rows[:, ::-1] == 0x20, axis=1)[:, ::-1]
    elif padding == "null_terminate":
        drop = np.logical_or.accumulate(rows == 0, axis=1)
    else:
        return
    rows[drop] = 0


def _fixed_text(dataset):
    """Whether ``dataset`` is a plain fixed-length string dataset (no compound, no vlen)."""
    dtype = dataset.dtype
    return (dtype.names is None and dtype.kind == "S" and dtype.itemsize > 0
            and h5py.check_vlen_dtype(dtype) is None)


def _fixed_strings(module, file_path, dataset):
    """Full stored fixed-string array, exactly as h5py reads it, from ``raw_fixed_strings``.

    The engine returns the stored bytes with their declared padding. h5py reads
    fixed strings through HDF5's conversion into a NULLPAD memory type, so the
    same byte rule as :func:`_h5py_fixed_text` applies: NULLPAD is copied
    unchanged, NULLTERM is cut at its first NUL and SPACEPAD loses its trailing
    spaces, the rest of each element being zero-filled. The array is built with
    the dataset's own dtype (h5py string metadata included).
    """
    reported = _engine(module, file_path, "raw_fixed_strings", dataset.name.strip("/"), _budget(dataset))
    value = reported.get("value")
    if value is None:
        raise TypedRouteError(f"{dataset.name}: raw fixed strings {reported.get('capability')}")
    dtype = dataset.dtype
    width = int(value["width"])
    shape = tuple(int(n) for n in value["shape"])
    if width != dtype.itemsize:
        raise TypedRouteError(f"{dataset.name}: string width {width} versus h5py {dtype}")
    if shape != dataset.shape or value["dataspace"] != ("scalar" if shape == () else "simple"):
        raise TypedRouteError(f"{dataset.name}: {value['dataspace']} shape {shape} versus {dataset.shape}")
    padding = value["padding"]
    if padding not in {"null_pad", "null_terminate", "space_pad"}:
        raise TypedRouteError(f"{dataset.name}: unproven string padding {padding}")
    raw = bytes(value["raw_bytes"])
    count = int(np.prod(shape, dtype=np.int64)) if shape else 1
    if len(raw) != count * width:
        raise TypedRouteError(f"{dataset.name}: {len(raw)} string bytes for {count} x {width}")
    rows = np.frombuffer(raw, dtype=np.uint8).reshape(count, width).copy()
    _apply_h5py_padding(rows, padding)
    return rows.view(dtype).reshape(shape)


def _numeric(values, dataset):
    values = np.asarray(values)
    dtype = dataset.dtype
    if dtype.names is not None or dtype.kind not in "iuf":
        raise TypedRouteError(f"{dataset.name}: numeric engine value for non-numeric dataset")
    if values.dtype.kind != dtype.kind or values.dtype.itemsize != dtype.itemsize:
        raise TypedRouteError(f"{dataset.name}: dtype {values.dtype} versus {dtype}")
    if values.shape != dataset.shape:
        raise TypedRouteError(f"{dataset.name}: shape {values.shape} versus {dataset.shape}")
    return values.astype(dtype, copy=False)


def _budget(dataset):
    return max(_DEFAULT_MAX_BYTES, 4 * int(dataset.size) * dataset.dtype.itemsize + 4096)


def _packed_is_stored(info, rows):
    """Records 0..n-1 packed in order equal the stored Values only when contiguous."""
    info = np.asarray(info)
    if info.ndim != 2 or info.shape[1] < 2:
        return False
    starts = info[:, 0].astype(np.int64)
    counts = info[:, 1].astype(np.int64)
    expected = np.concatenate(([0], np.cumsum(counts)[:-1])) if len(counts) else counts
    return bool(np.array_equal(starts, expected)) and int(counts.sum()) == rows


def _cut_lines_absent(reported, family):
    """Whether the cross-section line family is unavailable only because no cut lines are stored.

    Several HEC-RAS 6.x plan HDFs keep ``Geometry/Cross Sections/Attributes``
    (the steady identity table Python falls back to) without the packed
    ``Polyline Info/Parts/Points``. The engine reports that family as
    unavailable with this exact reason; any other refusal stays a refusal.
    """
    capability = reported.get("capability") or {}
    return (family == "cross_section_cut_lines" and reported.get("value") is None
            and capability.get("status") == "unavailable"
            and capability.get("reason") == "packed line datasets absent")


def _xs_attributes_without_cut_lines(module, file_path, dataset, budget):
    """``Geometry/Cross Sections/Attributes`` from the engine's XS geometry inventory.

    The inventory returns the same exact stored compound (the engine's
    ``exact_compound`` of this table) as the line family, after validating the
    River/Reach/RS identity and the cross-section layout guard; it needs no cut lines.
    """
    data = _cached(file_path, ("xsinv", budget),
                   lambda: _engine(module, file_path, "xs_geometry_inventory", max_bytes=budget))
    attributes = data.get("attributes")
    if attributes is None:
        raise TypedRouteError(f"{dataset.name}: XS geometry inventory has no Attributes")
    _record(dataset.name, "diagnostic", "line_family",
            "packed line datasets absent; Attributes from xs_geometry_inventory")
    return _compound(attributes, dataset)


def _full(module, file_path, route, dataset):
    """Full stored array for one dataset from its typed engine family."""
    kind = route[0]
    budget = _budget(dataset)
    if kind == "line_family":
        _, family, leaf = route
        data = _cached(file_path, ("line", family), lambda: _engine(module, file_path, "one_d_line_family", family))
        if leaf == "Attributes" and _cut_lines_absent(data, family):
            return _xs_attributes_without_cut_lines(module, file_path, dataset, budget)
        value = _value(data, dataset)
        if leaf == "Attributes":
            if value["attributes"] is None:
                raise TypedRouteError(f"{dataset.name}: engine family has no Attributes")
            return _compound(value["attributes"], dataset)
        return _numeric(value[leaf.rsplit(" ", 1)[1].lower()], dataset)
    if kind == "geometry_family":
        _, family, leaf = route
        data = _cached(file_path, ("family2d", family), lambda: _engine(module, file_path, "geometry_family", family))
        value = _value(data, dataset)
        prefix = FAMILIES_2D[dataset.parent.name.strip("/")][1]
        if leaf == "Attributes":
            return _compound(value["attributes"], dataset)
        for suffix in ("Info", "Parts", "Points"):
            if leaf == f"{prefix} {suffix}":
                return _numeric(value[suffix.lower()], dataset)
        tables = dict(value["tables"])
        if leaf in tables:
            return _compound(tables[leaf], dataset)
        profiles = dict(value["terrain_profiles"])
        if leaf in profiles:
            return _numeric(profiles[leaf], dataset)
        raise TypedRouteError(f"{dataset.name}: not part of the typed {family} family")
    if kind == "xs_geometry":
        _, field, part = route
        data = _cached(file_path, ("xsgeom", field), lambda: _engine(module, file_path, "read_xs_geometry",
             field, max_bytes=max(budget, _DEFAULT_MAX_BYTES * 4)))
        if part == "info":
            return _numeric(data["info"], dataset)
        stored_rows = int(dataset.shape[0]) if dataset.shape else 0
        if not _packed_is_stored(data["info"], stored_rows):
            raise TypedRouteError(f"{dataset.name}: Info ranges are not contiguous; packed values differ from storage")
        if data["values_kind"] == "compound":
            return _compound(data["values"], dataset)
        return _numeric(data["values"], dataset)
    if kind == "geometry_group":
        _, group, relative = route
        data = _cached(file_path, ("group", group), lambda: _engine(module, file_path, "one_d_geometry_group", group))
        value = _value(data, dataset)
        tables = dict(value["tables"])
        arrays = dict(value["arrays"])
        if relative in tables:
            return _compound(tables[relative], dataset)
        if relative in arrays:
            return _numeric(arrays[relative], dataset)
        refused = dict(value["unsupported"])
        reason = refused.get(relative)
        raise TypedRouteError(f"{dataset.name}: not returned by the typed group reader ({reason})")
    if kind == "junctions":
        data = _cached(file_path, ("junctions",), lambda: _engine(module, file_path, "river_junctions"))
        value = _value(data, dataset)
        return _compound(value["attributes"], dataset) if route[1] == "Attributes" else _numeric(value["points"], dataset)
    if kind == "initial_condition_point_geometry":
        if not hasattr(module, kind):
            raise TypedRouteError(f"{dataset.name}: extension lacks {kind}")
        data = _cached(file_path, ("icpoints",), lambda: _engine(module, file_path, kind))
        value = _value(data, dataset)
        return _compound(value["attributes"], dataset) if route[1] == "Attributes" else _numeric(value["points"], dataset)
    if kind == "reference_point_geometry":
        if not hasattr(module, "reference_point_geometry"):
            raise TypedRouteError(f"{dataset.name}: extension lacks reference_point_geometry")
        data = _cached(file_path, ("refpoints",), lambda: _engine(module, file_path, "reference_point_geometry"))
        value = _value(data, dataset)
        return _compound(value["attributes"], dataset) if route[1] == "Attributes" else _numeric(value["points"], dataset)
    if kind == "interpolation_surfaces":
        data = _cached(file_path, ("tin",), lambda: _engine(module, file_path, "xs_interpolation_surfaces"))
        value = _value(data, dataset)
        leaf = route[1]
        named = {"TIN Info": value["info"], "TIN Points": value["points"], "TIN Triangles": value["triangles"],
                 **dict(value["per_surface"])}
        if leaf not in named:
            raise TypedRouteError(f"{dataset.name}: not part of the typed interpolation surfaces")
        return _numeric(named[leaf], dataset)
    if kind == "xs_result":
        _, mode, variable = route
        rows = int(dataset.shape[0])
        out = _engine(module, file_path, "read_xs_result", mode, variable, (0, rows, 1), max_bytes=budget)
        return _numeric(out["values"], dataset)
    if kind == "one_d_summary":
        _, family, name = route
        out = _engine(module, file_path, "read_one_d_summary", family, name, max_bytes=budget)
        return _numeric(out["values"], dataset)
    if kind in {"structure_series", "structure_family"}:
        _, skind, mode, structure, relative = route
        if len(dataset.shape) != 2:
            raise TypedRouteError(f"{dataset.name}: typed structure series are rank two")
        values = _engine(module, file_path, "read_one_d_structure_series",
            skind, mode, structure, relative, (0, int(dataset.shape[0]), 1), max_bytes=budget)
        return _numeric(values, dataset)
    if kind == "unsteady_structure_series":
        _, family, structure, relative = route
        if len(dataset.shape) != 2:
            raise TypedRouteError(f"{dataset.name}: typed structure series are rank two")
        values = _engine(module, file_path, "read_structure_series", family, structure, relative,
                         (0, int(dataset.shape[0]), 1), (0, int(dataset.shape[1]), 1), max_bytes=budget)
        return _numeric(values, dataset)
    if kind == "mesh_tables":
        data = _cached(file_path, ("meshtables",), lambda: _engine(module, file_path, "mesh_geometry_tables"))
        if route[1] == "Attributes":
            return _compound(data["attributes"], dataset)
        cell = data["cell_info"]
        if cell["value"] is None:
            raise TypedRouteError(f"{dataset.name}: {cell['capability']}")
        return _numeric(cell["value"], dataset)
    if kind == "mesh_geometry":
        _, area, field = route
        # Cached so element-wise public readers index one native array.
        values = _cached(file_path, ("meshgeom", area, field),
                         lambda: _engine(module, file_path, "read_mesh_geometry", area, field, max_bytes=budget))
        return _numeric(values, dataset)
    raise TypedRouteError(f"unknown typed route {kind}")


def _member(module, file_path, route):
    """Whether the typed family inventory declares this dataset (identity tables excluded)."""
    kind = route[0]
    if kind == "xs_result":
        _, mode, variable = route
        inv = _cached(file_path, ("xsinv", mode), lambda: _engine(module, file_path, "xs_result_inventory", mode))
        return any(v["name"] == variable for v in inv["variables"])
    if kind == "one_d_summary":
        _, family, name = route
        inv = _cached(file_path, ("suminv",), lambda: _engine(module, file_path, "one_d_summary_inventory"))
        # Listed but unqualified (e.g. Pipe Networks summaries) is not membership:
        # the literal values then come from the generic reader.
        return any(v["family"] == family and v["name"] == name
                   and v["capability"]["status"] == "supported" for v in inv["variables"])
    if kind in {"structure_series", "structure_family"}:
        _, skind, mode, structure, relative = route
        inv = _cached(file_path, ("structinv", skind, mode),
                      lambda: _engine(module, file_path, "one_d_structure_inventory", skind, mode))
        if structure is None:
            return any(s["relative"] == relative for s in inv["family_series"])
        for s in inv["structures"]:
            if s["name"] == structure:
                return any(x["relative"] == relative for x in s["series"])
        return False
    if kind == "unsteady_structure_series":
        _, family, structure, relative = route
        inv = _cached(file_path, ("ustructinv", family),
                      lambda: _engine(module, file_path, "structure_inventory", family))
        if structure is None:
            series = inv["family_series"]
        else:
            series = next((s["series"] for s in inv["structures"] if s["name"] == structure), [])
        return any(s["relative"] == relative and s["capability"]["status"] == "supported" for s in series)
    if kind == "geometry_family":
        family = route[1]
        data = _cached(file_path, ("family2d", family), lambda: _engine(module, file_path, "geometry_family", family))
        # A canonically absent family (e.g. land-cover tables without calibration
        # polygons) has no typed reader; its tables stay h5py metadata.
        return data["capability"]["status"] != "unavailable"
    return True


class _FileFacts:
    """``dataset.file`` facts computed at most once per read.

    Building ``dataset.file`` creates a new h5py ``File`` object and
    :func:`fast_hdf._safe_file` stats the file; one read used to do each several
    times. A failure is not remembered, so it is raised again where it was before.
    """

    __slots__ = ("dataset", "_file", "_path", "_safe")

    def __init__(self, dataset):
        self.dataset = dataset
        self._file = self._path = self._safe = None

    @property
    def file(self):
        if self._file is None:
            self._file = self.dataset.file
        return self._file

    @property
    def path(self):
        if self._path is None:
            self._path = os.fsdecode(self.file.filename)
        return self._path

    def safe(self):
        if self._safe is None:
            from . import fast_hdf
            self._safe = fast_hdf._safe_file(self.dataset, self.file)
        return self._safe


# ------------------------------------------------------------------ Wave 3 stored families
STORED_STORAGE = {"numeric", "compound", "bitfield_bytes"}
OUTPUT_BLOCKS = "Results/Unsteady/Output/Output Blocks/"


def _stored_index(module, file_path):
    """Per-file map ``path -> row`` over every Wave 3 read family and non-Base output block.

    The engine inventories decide membership and qualification; rows carry storage,
    shape, dtype and capability. Read families take precedence over output blocks.
    Family-level failures are kept separately (:func:`_stored_failures`).
    """
    return _stored_family_index(module, file_path)["rows"]


def _stored_failures(module, file_path):
    """Engine ``stored_family_index`` failures: whole families the engine could not inventory.

    One damaged member (for example a virtual ``Variables`` dataset in a sidecar)
    makes the engine fail its entire family, which then lists no datasets. The
    router reports these failures in required-mode refusals and in the trace
    (``detail``) instead of dropping them (review P3-B).
    """
    return _stored_family_index(module, file_path)["failures"]


def _stored_family_index(module, file_path):
    def load():
        index = _engine(module, file_path, "stored_family_index")
        rows = {}
        for row in index["datasets"]:
            current = rows.get(row["path"])
            if current is None or (current["owner"].startswith("output_block:")
                                   and not row["owner"].startswith("output_block:")):
                rows[row["path"]] = row
        return {"rows": rows, "failures": list(index.get("failures", []))}
    return _cached(file_path, ("stored_family_index",), load)


def _failure_text(failures, limit=3):
    """One-line summary of engine family failures for messages and the trace."""
    if not failures:
        return None
    parts = [f"{f['owner']}: {f['kind']}"
             + (f"/{f['code']}" if f.get("code") else "") + f" ({f['message']})"
             for f in failures[:limit]]
    more = len(failures) - limit
    return "engine stored_family_index failures: " + "; ".join(parts) + (
        f"; and {more} more" if more > 0 else "")


def _stored_route(module, dataset, facts=None):
    """``("stored_family", owner, path, storage)`` for a supported Wave 3 stored dataset.

    Datasets the engine lists but refuses to qualify (for example pipe summaries
    without a stored ``Location`` attribute) return ``None``: their literal values
    are then served by the generic native reader. Strings are never routed here
    (decoded engine text cannot prove h5py's exact fixed-length bytes).
    """
    facts = _FileFacts(dataset) if facts is None else facts
    if not facts.safe():
        return None
    path = dataset.name.strip("/")
    row = _stored_index(module, facts.path).get(path)
    if row is None or row["status"] != "supported" or row["storage"] not in STORED_STORAGE:
        return None
    return ("stored_family", row["owner"], path, row["storage"])


def _stored_read(module, file_path, route, dataset, key):
    """Exact ``dataset[key]`` from the engine's stored family/output-block reader."""
    from . import fast_hdf

    _, owner, path, storage = route
    budget = _budget(dataset)
    slices = squeeze = None
    if storage == "numeric":
        try:
            empty = isinstance(key, tuple) and len(key) == 0
            slices, squeeze = fast_hdf._selection(dataset.shape, None if empty else key)
        except (NotImplementedError, IndexError, ValueError):
            slices = None
    native_slices = None if slices is None else [tuple(int(v) for v in s) for s in slices]
    if owner.startswith("output_block:"):
        block = owner.split(":", 1)[1]
        prefix = f"{OUTPUT_BLOCKS}{block}/"
        if not path.startswith(prefix):
            raise TypedRouteError(f"{dataset.name}: outside output block {block}")
        out = _engine(module, file_path, "read_output_block", block, path[len(prefix):], native_slices,
                                       max_bytes=budget)
    else:
        out = _engine(module, file_path, "read_family_dataset", owner, path, native_slices,
                                         metadata_max_bytes=budget, max_bytes=budget)
    if out["storage"] != storage:
        raise TypedRouteError(f"{dataset.name}: engine storage {out['storage']} versus index {storage}")
    if storage == "compound":
        return _compound(out["values"], dataset)[key].copy()
    if storage == "bitfield_bytes":
        dtype = dataset.dtype
        if dtype.names is not None or dtype.kind != "u" or dtype.itemsize != 1:
            raise TypedRouteError(f"{dataset.name}: bitfield bytes for h5py dtype {dtype}")
        shape = tuple(int(n) for n in out["shape"])
        if shape != dataset.shape or len(out["raw_bytes"]) != int(np.prod(shape, dtype=np.int64)):
            raise TypedRouteError(f"{dataset.name}: bitfield shape {shape} versus {dataset.shape}")
        return np.frombuffer(bytes(out["raw_bytes"]), dtype=dtype).reshape(shape)[key].copy()
    values = np.asarray(out["values"])
    if slices is None:
        return _numeric(values, dataset)[key].copy()
    dtype = dataset.dtype
    if values.dtype.kind != dtype.kind or values.dtype.itemsize != dtype.itemsize:
        raise TypedRouteError(f"{dataset.name}: dtype {values.dtype} versus {dtype}")
    expected = tuple(len(range(*s)) for s in slices)
    if values.shape != expected:
        raise TypedRouteError(f"{dataset.name}: shape {values.shape} versus {expected}")
    values = values.astype(dtype, copy=False)
    if squeeze:
        values = np.squeeze(values, axis=squeeze)
    return values[()] if values.ndim == 0 else values


# ------------------------------------------------------------------ attributes
def _typed_attributes(module, obj, file=None):
    """Engine typed attributes of a group or dataset, keyed by attribute name.

    Groups use ``typed_group_attributes``. Every dataset, inside or outside the
    engine read families, uses ``typed_dataset_attributes`` (engine API 9): the
    same encoding proof as the family descriptors, with the exact stored bytes.
    """
    file_path = os.fsdecode((obj.file if file is None else file).filename)
    name = obj.name
    if isinstance(obj, h5py.Group):
        return _cached(file_path, ("group_attrs", name),
                       lambda: {a["name"]: a for a in _engine(module, file_path, "typed_group_attributes", name)})

    def load():
        reported = _engine(module, file_path, "typed_dataset_attributes", name.strip("/"), _DEFAULT_MAX_BYTES)
        if reported["value"] is None:
            raise TypedRouteError(f"{name}: typed dataset attributes {reported['capability']}")
        return {a["name"]: a for a in reported["value"]}
    return _cached(file_path, ("dataset_attrs", name), load)


def _attr_source(obj, module, mode, fast_hdf):
    """Engine typed attributes for ``obj``, or ``None`` when auto must use h5py.

    A virtual, external or SWMR dataset (or an unsafe file) is not read by the
    engine: required mode refuses it (review P3-A) and auto uses h5py.
    """
    file = obj.file
    if not fast_hdf._safe_file(obj, file):
        if mode == "rust":
            raise fast_hdf.FastHdfError(
                f"{obj.name}: attributes of a virtual/external/SWMR dataset or unsafe file "
                "are not read by the engine")
        return None
    try:
        return _typed_attributes(module, obj, file)
    except Exception as exc:
        if mode == "rust":
            raise fast_hdf.FastHdfError(f"Typed attributes failed for {obj.name}: {exc}") from exc
        logger.debug("h5py fallback for attributes of %s: %s", obj.name, exc)
        return None


@_one_read
def read_attrs(obj, *, backend="auto"):
    """``{name: obj.attrs[name]}`` in h5py's key order, values from the engine.

    Attribute names and their order come from h5py (a key walk, no value read);
    each value is rebuilt from the engine's typed attribute by
    :func:`attribute_value`. Groups use ``typed_group_attributes`` and datasets
    ``typed_dataset_attributes``. For a value the engine cannot reproduce exactly
    (variable-length text, compound, enum, opaque, references, unproven layouts),
    auto reads that attribute with h5py and required mode raises ``FastHdfError``
    for the whole object; use :func:`read_attr` to read one attribute. Attributes of
    virtual, external or SWMR datasets are refused in required mode and read with
    h5py in auto mode.
    """
    from . import fast_hdf

    if not isinstance(obj, (h5py.Group, h5py.Dataset)):
        raise TypeError("obj must be an open h5py.Group or h5py.Dataset")
    mode = fast_hdf._mode(backend)
    module = fast_hdf._native(mode)
    names = list(obj.attrs)
    if module is None:
        _record(obj.name, "h5py", "attrs")
        return {k: obj.attrs[k] for k in names}
    typed = _attr_source(obj, module, mode, fast_hdf)
    if typed is None:
        _record(obj.name, "h5py-fallback", "attrs")
        return {k: obj.attrs[k] for k in names}
    out = {}
    fallback = False
    for key in names:
        try:
            if key not in typed:
                raise TypedRouteError(f"attribute {key!r} missing from the engine reader")
            out[key] = attribute_value(typed[key])
        except Exception as exc:
            # Auto reads this attribute with h5py after *any* engine descriptor problem.
            if mode == "rust":
                raise fast_hdf.FastHdfError(f"{obj.name}: {exc}") from exc
            out[key] = obj.attrs[key]
            fallback = True
    _record(obj.name, "h5py-fallback" if fallback else "native-typed", "attrs")
    return out


_MISSING = object()


@_one_read
def read_attr(obj, name, default=_MISSING, *, backend="auto"):
    """Exactly ``obj.attrs[name]`` (or ``obj.attrs.get(name, default)``), value from the engine.

    Only the requested attribute is rebuilt, so an unreproducible sibling (for
    example a variable-length string) does not refuse it. Presence is a key check
    (no value read): an absent name returns ``default`` when given, else raises
    h5py's ``KeyError``. Backend policy as :func:`read_attrs`.
    """
    from . import fast_hdf

    if not isinstance(obj, (h5py.Group, h5py.Dataset)):
        raise TypeError("obj must be an open h5py.Group or h5py.Dataset")
    if name not in obj.attrs:
        if default is _MISSING:
            return obj.attrs[name]  # h5py's own KeyError (type and message); no value is read
        return default
    mode = fast_hdf._mode(backend)
    module = fast_hdf._native(mode)
    if module is None:
        _record(obj.name, "h5py", f"attr:{name}")
        return obj.attrs[name]
    typed = _attr_source(obj, module, mode, fast_hdf)
    try:
        if typed is None:
            raise TypedRouteError(f"{obj.name}: attributes left to h5py")
        if name not in typed:
            raise TypedRouteError(f"attribute {name!r} missing from the engine reader")
        value = attribute_value(typed[name])
    except Exception as exc:
        if mode == "rust":
            raise fast_hdf.FastHdfError(f"{obj.name}: {exc}") from exc
        _record(obj.name, "h5py-fallback", f"attr:{name}")
        return obj.attrs[name]
    _record(obj.name, "native-typed", f"attr:{name}")
    return value


def _attribute_dtype(typed):
    """NumPy dtype h5py uses for one engine attribute type, or ``None``."""
    kind = typed["attribute_type"]
    if kind["kind"] in {"integer", "float", "bitfield"}:
        order = {"little": "<", "big": ">"}.get(kind.get("byte_order"))
        if order is None:
            raise TypedRouteError(f"attribute {typed['name']!r}: byte order {kind.get('byte_order')}")
        size = int(kind["bytes"])
        if kind["kind"] == "bitfield":
            # h5py maps an HDF5 bitfield to the unsigned integer of the same size and order.
            if size not in {1, 2, 4, 8}:
                raise TypedRouteError(f"attribute {typed['name']!r}: bitfield of {size} bytes")
            return np.dtype(f"{order}u{size}")
        code = "f" if kind["kind"] == "float" else ("i" if kind["signed"] else "u")
        return np.dtype(f"{order}{code}{size}")
    if kind["kind"] == "fixed_string":
        return np.dtype(f"S{max(int(kind['width']), 1)}")
    return None


def attribute_value(typed):
    """Exact ``obj.attrs[name]`` value from one engine typed attribute.

    Reproduces h5py 3 semantics from the stored bytes, declared type and
    dataspace class:

    - an H5S_NULL dataspace (engine ``dataspace == "null"``) is ``h5py.Empty(dtype)``,
      never confused with a zero-length simple array (``array([], dtype)``);
    - numeric attributes become a NumPy scalar (scalar dataspace) or array in the
      stored dtype and byte order;
    - bitfields become the unsigned integer of the same size and byte order, as
      h5py reads them;
    - fixed-length strings become ``numpy.bytes_`` (or an ``S{width}`` array)
      after HDF5's conversion into h5py's NULLPAD memory type (NULLTERM: cut at
      the first NUL; SPACEPAD: trailing spaces removed; NULLPAD: unchanged), with
      NumPy's trailing-NUL stripping.

    Any other class (variable-length, compound, enum, references), an unknown
    dataspace class or an unsupported/corrupt value raises :class:`TypedRouteError`,
    so the caller falls back or refuses.
    """
    if (typed.get("capability") or {}).get("status") != "supported":
        raise TypedRouteError(f"attribute {typed.get('name')!r}: {typed.get('capability')}")
    kind = typed["attribute_type"]
    dtype = _attribute_dtype(typed)
    if dtype is None:
        raise TypedRouteError(f"attribute {typed['name']!r}: {kind['kind']} attributes are not reproduced")
    space = typed.get("dataspace")
    raw = bytes(typed["raw_bytes"])
    if space == "null":
        if raw:
            raise TypedRouteError(f"attribute {typed['name']!r}: NULL dataspace with {len(raw)} bytes")
        return h5py.Empty(dtype)
    if space not in {"scalar", "simple"}:
        raise TypedRouteError(f"attribute {typed['name']!r}: dataspace class {space!r}")
    shape = tuple(int(n) for n in typed["shape"])
    if (space == "scalar") != (shape == ()):
        raise TypedRouteError(f"attribute {typed['name']!r}: {space} dataspace with shape {shape}")
    count = int(np.prod(shape, dtype=np.int64)) if shape else 1
    if kind["kind"] == "fixed_string":
        width = int(kind["width"])
        padding = kind.get("padding")
        if padding not in {"null_terminate", "null_pad", "space_pad"} or len(raw) != count * width:
            raise TypedRouteError(f"attribute {typed['name']!r}: unproven fixed string layout")
        items = []
        for i in range(count):
            data = raw[i * width:(i + 1) * width]
            if padding == "space_pad":
                data = data.rstrip(b" ")
            elif padding == "null_terminate":
                cut = data.find(bytes(1))
                data = data if cut < 0 else data[:cut]
            items.append(data)
        values = np.array(items, dtype=dtype)
        # h5py returns arr[()] of an S{width} array: same scalar construction.
        return values.reshape(())[()] if not shape else values.reshape(shape)
    if len(raw) != count * dtype.itemsize:
        raise TypedRouteError(f"attribute {typed['name']!r}: {len(raw)} bytes for {count} x {dtype}")
    values = np.frombuffer(raw, dtype=dtype).copy()
    return values[0] if not shape else values.reshape(shape)


# ------------------------------------------------------------------ mesh series domains
MESH_SERIES_PREFIX = ["Results", "Unsteady", "Output", "Output Blocks", "Base Output",
                      "Unsteady Time Series", "2D Flow Areas"]
_ELEMENT_ID_DIMS = {"cell": "cell_id", "face": "face_id"}


@_one_read
def mesh_series_domain(dataset, *, backend="auto"):
    """Engine-typed element domain of one Base Output 2D mesh time series.

    Returns ``{"id_dim", "domain", "domain_rule", "capability"}`` from the
    engine's ``mesh_series_inventory`` (engine API 9):

    - ``domain``: ``cell``, ``face`` or ``other`` (time-only diagnostics such as
      ``Time Step``);
    - ``domain_rule``: ``stored_location`` (stored scalar ``Location``),
      ``legacy_exact_name`` (``Location`` absent; one of the six stable-core names
      ``Depth``/``Water Surface`` -> cells, ``Face Velocity``/``Face Shear Stress``/
      ``Face Area``/``Face Manning's n`` -> faces, with matching geometry counts and
      physical Cell Count bound), or ``unqualified``;
    - ``id_dim``: ``cell_id``/``face_id`` when the engine qualifies the domain
      (``capability.status == "supported"``), else ``None``.

    This is the native counterpart of the h5py domain rule of ras-commander PR #565
    (``HdfResultsMesh._mesh_series_id_dim``), so both pathways can be reconciled
    (roadmap R2.4). ``python`` mode returns ``None`` (no engine); auto returns
    ``None`` on an engine failure; required mode raises :class:`FastHdfError`.
    """
    from . import fast_hdf

    if not isinstance(dataset, h5py.Dataset):
        raise TypeError("dataset must be an open h5py.Dataset")
    parts = dataset.name.strip("/").split("/")
    if parts[:7] != MESH_SERIES_PREFIX or len(parts) != 9:
        raise ValueError(f"{dataset.name} is not a Base Output 2D mesh time series")
    area, name = parts[7], parts[8]
    mode = fast_hdf._mode(backend)
    module = fast_hdf._native(mode)
    if module is None:
        _record(dataset.name, "h5py", "mesh_series_domain")
        return None
    try:
        if not fast_hdf._safe_file(dataset):
            raise TypedRouteError(f"{dataset.name}: file cannot be reopened safely by the engine")
        file_path = os.fsdecode(dataset.file.filename)
        inventory = _cached(file_path, ("mesh_series_inventory", area),
                            lambda: _engine(module, file_path, "mesh_series_inventory", area))
        rows = [v for v in inventory["variables"] if v["name"] == name]
        if len(rows) != 1:
            raise TypedRouteError(f"{dataset.name}: {len(rows)} engine series descriptors")
        row = rows[0]
    except Exception as exc:
        if mode == "rust":
            raise fast_hdf.FastHdfError(f"Mesh series domain failed for {dataset.name}: {exc}") from exc
        logger.debug("no engine mesh series domain for %s: %s", dataset.name, exc)
        _record(dataset.name, "h5py-fallback", "mesh_series_domain")
        return None
    supported = row["capability"]["status"] == "supported"
    out = {
        "id_dim": _ELEMENT_ID_DIMS.get(row["domain"]) if supported else None,
        "domain": row["domain"],
        "domain_rule": row.get("domain_rule"),
        "capability": row["capability"],
    }
    _record(dataset.name, "native-typed", "mesh_series_domain", out["domain_rule"])
    return out


def _has_numeric_field(dtype):
    """Whether a compound dtype has any member that is not fixed or vlen text."""
    for name in dtype.names:
        field = dtype.fields[name][0]
        if field.names is not None:
            if _has_numeric_field(field):
                return True
        elif field.subdtype is not None:
            base = field.subdtype[0]
            if base.kind not in "SU" and h5py.check_string_dtype(base) is None:
                return True
        elif field.kind not in "SU" and h5py.check_string_dtype(field) is None:
            return True
    return False


def _value(reported, dataset):
    if reported.get("value") is None:
        raise TypedRouteError(f"{dataset.name}: typed family {reported.get('capability')}")
    return reported["value"]


def _selection_shape(dataset, key):
    """Validate ``key`` with h5py's own selector (no value I/O); return its shape.

    Invalid selections raise h5py's exact exception (type and message) in every
    backend mode, e.g. ``ValueError: Step must be >= 1`` for a negative step.
    Valid basic selections and single increasing integer vectors are served by
    NumPy indexing of the full stored array and return the h5py result shape.
    ``None`` marks selections left to h5py (field names, boolean masks,
    non-integer vectors such as an empty list, indexing a scalar dataspace): a refusal in required
    mode and an h5py read in auto mode.
    """
    args = key if isinstance(key, tuple) else (key,)
    if dataset.shape is None or any(isinstance(a, (str, bytes)) for a in args):
        return None
    if dataset.shape == () and not (args == () or (len(args) == 1 and args[0] is Ellipsis)):
        return None
    for arg in args:
        if isinstance(arg, (list, np.ndarray)) and np.asarray(arg).dtype.kind not in "iu":
            return None
    return h5py_selection_shape(dataset, args)


def h5py_selection_shape(dataset, args):
    """Result shape of ``dataset[args]`` per h5py's own selector, without I/O.

    The single place that touches private h5py API: ``h5py._hl.selections.select
    (shape, args, dataset).array_shape``, verified on h5py 3.14 (the version this
    branch is qualified with; the module has had this form throughout h5py 3.x).
    Invalid selections raise h5py's own exception. If a future h5py moves or
    changes it, this returns ``None``: the selection is then left to h5py (an h5py
    read in auto mode, a refusal in required mode), never guessed natively.
    """
    try:
        from h5py._hl import selections
        select = selections.select
    except (ImportError, AttributeError):  # pragma: no cover - h5py layout change
        logger.debug("h5py selection helper unavailable; selection left to h5py")
        return None
    selection = select(dataset.shape, args, dataset)
    shape = getattr(selection, "array_shape", None)
    return None if shape is None else tuple(shape)


def _fancy(key):
    args = key if isinstance(key, tuple) else (key,)
    return any(isinstance(a, (list, np.ndarray)) for a in args)


def _generic(dataset, selection, key, shape, backend, mode):
    """Numeric dataset outside every typed family: generic native reader."""
    from . import fast_hdf

    try:
        if shape is not None and _fancy(key):
            # h5py point selections (validated increasing vectors) equal NumPy
            # indexing of the full stored array.
            values = np.asarray(fast_hdf.read_dataset(dataset, None, backend=backend))[key]
            return values.copy()
        # read_dataset records the backend that served it (typed mesh results,
        # generic native, or its own h5py fallback for unsupported layouts).
        return fast_hdf.read_dataset(dataset, selection, backend=backend)
    except fast_hdf.FastHdfError as exc:
        if mode == "rust":
            raise
        # Auto keeps the h5py public outcome for every native failure, including
        # Corrupt/checksum refusals, exactly like the typed routes.
        logger.debug("h5py fallback for generic %s: %s", dataset.name, exc)
        _record(dataset.name, "h5py-fallback", "generic")
        return dataset[key]


def _absent_parts_refusal(exc, dataset, route):
    """Whether a packed line/polygon family was refused only for its absent ``Parts`` dataset.

    Only structure centerlines have a legal legacy layout without ``Centerline
    Parts`` (single-part records) that the h5py reader supports; the engine family
    requires ``Parts`` and raises its ``not_found`` error. The numeric Info/Points
    values are then still the exact stored arrays, so the literal generic native
    reader serves them. For every other family (river centerlines, breaklines,
    refinement regions...) a missing ``Parts`` is damage and stays a refusal.
    """
    if route is None or route[0] != "line_family" or route[1] != "structure_centerlines":
        return False
    if getattr(exc, "engine_kind", None) != "not_found" or not _fast_numeric(dataset):
        return False
    parent = dataset.parent.name.strip("/")
    prefix = {**LINE_GROUPS, **LINE_FAMILY_IN_GROUPS, **FAMILIES_2D}.get(parent, (None, None))[1]
    if prefix is None:
        return False
    parts = f"{parent}/{prefix} Parts"
    return parts in str(exc) and parts not in dataset.file


def _fast_numeric(dataset):
    from . import fast_hdf
    return fast_hdf._numeric(dataset) and dataset.shape is not None


def _read_fixed_text(module, dataset, key, shape, mode, facts=None):
    """Fixed-length text dataset served by the engine's ``raw_fixed_strings`` (engine API 9)."""
    from . import fast_hdf

    facts = _FileFacts(dataset) if facts is None else facts
    try:
        if not facts.safe():
            raise TypedRouteError(f"{dataset.name}: file cannot be reopened safely by the engine")
        if shape is None:
            raise TypedRouteError(f"{dataset.name}: selection {key!r} is left to h5py")
        values = _fixed_strings(module, facts.path, dataset)[key]
        if np.shape(values) != shape:
            raise TypedRouteError(f"{dataset.name}: selection shape {np.shape(values)} versus h5py {shape}")
        values = values.copy() if isinstance(values, np.ndarray) else values
    except Exception as exc:
        if mode == "rust":
            if isinstance(exc, fast_hdf.FastHdfError):
                raise
            raise fast_hdf.FastHdfError(f"Fixed-string native read failed for {dataset.name}: {exc}") from exc
        logger.debug("h5py fallback for fixed strings %s: %s", dataset.name, exc)
        _record(dataset.name, "h5py-fallback", "fixed_strings")
        return dataset[key]
    _record(dataset.name, "native-typed", "fixed_strings")
    return values


@_one_read
def read(dataset, selection=None, *, backend="auto"):
    """Read like ``dataset[selection]``; typed engine families serve the values."""
    from . import fast_hdf

    if not isinstance(dataset, h5py.Dataset):
        raise TypeError("dataset must be an open h5py.Dataset")
    key = () if selection is None else selection
    mode = fast_hdf._mode(backend)
    module = fast_hdf._native(mode)
    if module is None:
        _record(dataset.name, "h5py")
        return dataset[key]
    shape = _selection_shape(dataset, key)
    dtype = dataset.dtype
    facts = _FileFacts(dataset)
    if _fixed_text(dataset) and hasattr(module, "raw_fixed_strings"):
        return _read_fixed_text(module, dataset, key, shape, mode, facts)
    metadata = dtype.names is None and (dtype.kind not in "iuf" or h5py.check_vlen_dtype(dtype) is not None)
    route = None if metadata or not hasattr(module, "read_xs_geometry") else route_for(dataset.name)
    if (route is not None and route[0] in {"xs_result", "one_d_summary", "structure_series",
                                          "structure_family", "unsteady_structure_series",
                                          "geometry_family"}
            # An unsafe file (e.g. a writable handle) is never opened by the engine:
            # the route is kept so the read below refuses it with the clear
            # ``file cannot be reopened safely`` error (auto falls back to h5py).
            and facts.safe()):
        try:
            if not _member(module, facts.path, route):
                route = None
        except Exception as exc:
            if _absent_parts_refusal(exc, dataset, route):
                _record(dataset.name, "diagnostic", route[0], f"absent Parts: {exc}")
                return _generic(dataset, selection, key, shape, backend, mode)
            if mode == "rust":
                raise fast_hdf.FastHdfError(f"Typed inventory failed for {dataset.name}: {exc}") from exc
            logger.debug("h5py fallback for typed inventory %s: %s", dataset.name, exc)
            _record(dataset.name, "h5py-fallback", route[0])
            return dataset[key]
    stored_detail = None
    if route is None and not metadata and hasattr(module, "stored_family_index"):
        try:
            route = _stored_route(module, dataset, facts)
            if route is None and facts.safe():
                # A failed family lists no datasets; say so instead of a bare "no route".
                stored_detail = _failure_text(_stored_failures(module, facts.path))
        except Exception as exc:
            if mode == "rust":
                raise fast_hdf.FastHdfError(f"Stored family index failed for {dataset.name}: {exc}") from exc
            logger.debug("h5py fallback for stored family index %s: %s", dataset.name, exc)
            _record(dataset.name, "h5py-fallback", "stored_family")
            return dataset[key]
    if (route is not None and route[0] == "stored_family" and route[3] == "numeric"
            and fast_hdf._over_budget(dataset.shape, dtype)):
        # The stored family reader returns one engine allocation; above the
        # per-call budget the literal generic reader serves the same values as
        # bounded chunked reads (fast_hdf._read_chunked).
        _record(dataset.name, "diagnostic", "stored_family", "above the per-call budget")
        return _generic(dataset, selection, key, shape, backend, mode)
    if route is None:
        if stored_detail:
            _record(dataset.name, "diagnostic", "stored_family_index", stored_detail)
        if fast_hdf._numeric(dataset) and dataset.shape is not None:
            return _generic(dataset, selection, key, shape, backend, mode)
        if dtype.names is not None and _has_numeric_field(dtype):
            # A compound with numeric members is value data, not metadata: without
            # a typed engine route required mode refuses instead of reading h5py.
            if mode == "rust":
                raise fast_hdf.FastHdfError(
                    f"{dataset.name}: numeric compound has no typed engine route"
                    + (f"; {stored_detail}" if stored_detail else ""))
            _record(dataset.name, "h5py-fallback", "untyped-compound", stored_detail)
            return dataset[key]
        _record(dataset.name, "h5py-metadata")
        return dataset[key]
    try:
        if not facts.safe():
            raise TypedRouteError(f"{dataset.name}: file cannot be reopened safely by the engine")
        if shape is None:
            raise TypedRouteError(f"{dataset.name}: selection {key!r} is left to h5py")
        file_path = facts.path
        if route[0] == "stored_family":
            values = _stored_read(module, file_path, route, dataset, key)
        else:
            values = _full(module, file_path, route, dataset)[key]
        if np.shape(values) != shape:
            raise TypedRouteError(f"{dataset.name}: selection shape {np.shape(values)} versus h5py {shape}")
        values = values.copy() if hasattr(values, "copy") else values
    except Exception as exc:
        if _absent_parts_refusal(exc, dataset, route):
            # Legacy single-part layout: the stored Info/Points are read literally.
            _record(dataset.name, "diagnostic", route[0], f"absent Parts: {exc}")
            return _generic(dataset, selection, key, shape, backend, mode)
        if mode == "rust":
            if isinstance(exc, fast_hdf.FastHdfError):
                raise
            raise fast_hdf.FastHdfError(f"Typed native read failed for {dataset.name}: {exc}") from exc
        logger.debug("h5py fallback for typed %s: %s", dataset.name, exc)
        _record(dataset.name, "h5py-fallback", route[0])
        return dataset[key]
    _record(dataset.name, "native-typed", route[0])
    return values
