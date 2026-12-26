"""RAS Mapper's effective terrain without HEC-RAS (``rasmapper-effective-terrain/1`` and ``/2``).

The fast-map engine rebuilds the float32 grid that
``RasTerrain.export_rasmapper_terrain(downsample_factor=1,
rasterize_modifications=False)`` obtains from RasMapperLib for an
**unmodified** registered terrain, from the terrain's own source TIFFs, the
level-0 tile ``Mask`` of every source and the terrain's stitch TIN.

Qualified by the engine against native HEC-RAS 7.0.1 exports: Bald Eagle
Terrain50 (two sources, 197,179,058 valid pixels) has an identical valid mask
and 8 differing values, all in stitch-TIN corners where RAS Mapper's own
exports are not stable; four of five synthetic one-to-three-source terrains are
bit-identical and the fifth differs on 5 stitch-TIN corner pixels.

Terrain modifications (``rasmapper-effective-terrain/2``): every layer under
``/Modifications`` is staged by :mod:`._terrain_mods`, which raises
:class:`FimUnsupportedError` for any form not qualified against HEC-RAS 7.0.1
``rasterize_modifications=True`` exports, so such terrains still go to the RAS
Mapper export. ``Levee1`` and encroachment layers have no confirming export and
need ``allow_unproven_modifications=True``; ``Levee1`` and result-backed
encroachment also need a TIN that an installed HEC-RAS prepares first from
scratch copies (:func:`native_preparation`). An engine that advertises only ``/1`` still refuses every
modified terrain. Source priority is the one proven by
:func:`._terrain_scope.top_priority_source` (``Priority`` attributes or the
terrain VRT order), never inferred.

Stored-map basis (``basis="stored_map"``, engines whose record lists it in
``bases``): RAS Mapper's export and its stored maps read different terrains.
The export never answers a source's last cell row and column (render blocks lie
between cell centres) and rounds to 1/32; stored maps are written per source on
the source's own grid from its own cells, with the modifications unrounded. The
engine's stored-map basis writes that terrain (rule
``rasmapper-stored-map-terrain/1``) for single-source terrains, and for
several sources on one lattice on engines that advertise
``stored_map.multi_source`` (``rasmapper-stored-map-composition/1``, or ``/2``
from Fast-Map 0.23.0, which clamps the neighbourhood at the outer lattice
bounds for the 7.0.1 rule family); mapping
on it matches RAS Mapper's stored maps where mapping on the export does not.
The default stays the export.
"""

from __future__ import annotations

import json
import logging
from math import isclose, isfinite, ulp
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree as ET

import numpy as np

from . import _engine, _terrain_mods, _terrain_scope
from .errors import FimEngineError, FimUnsupportedError

logger = logging.getLogger(__name__)

METHOD_ID = "rasmapper-effective-terrain/1"
METHOD_ID_V2 = "rasmapper-effective-terrain/2"
SCHEMA = "ras-commander-effective-terrain-request/1"
SCHEMA_V2 = "ras-commander-effective-terrain-request/2"
RECEIPT_SCHEMA = "ras-commander-effective-terrain/1"
NODATA = -9999.0
_TILE_PIXELS = 256 * 256
#: ``basis`` values: RAS Mapper's terrain export (default) or the terrain of
#: RAS Mapper's stored maps.
BASIS_EXPORT = "export"
BASIS_STORED_MAP = "stored_map"
BASES = (BASIS_EXPORT, BASIS_STORED_MAP)
STORED_MAP_RULE_ID = "rasmapper-stored-map-terrain/1"
_EXPORT_BASE_OVERVIEW = {"field": "base_overview", "scope": "single-source"}
_EXPORT_TIN_REGISTERED_OVERVIEW_ORDER = {
    "rule_id": "rasmapper-registered-overview-segment-order/1",
    "request_field": "hecras_version",
    "releases": ["6.6", "7.0.1"],
}
_EXPORT_TIN_LEGACY_EDGES = {
    "rule_id": "rasmapper-export-tin-legacy-edge/1",
    "request_field": "hecras_version",
    "release": "6.6",
    "basis": BASIS_EXPORT,
    "scope": "single-source-level-zero",
}
#: ``reason`` of a form refused without ``allow_unproven_modifications=True``.
UNPROVEN_MODIFICATION = "unproven_modification"
#: Forms the engine advertises that no RAS Mapper export has confirmed through this library.
UNPROVEN_FORMS = {
    "levee1": "a Levee1 layer",
    "cached_encroachment": "an encroachment layer with a cached TIN",
    "result_backed_encroachment": "an encroachment layer built from two results files",
}
#: ``reason`` of a refused downsampled export of several sources.
MULTI_SOURCE_DOWNSAMPLING = "multi_source_downsampling"
_EXPORT_DOWNSAMPLING = {"request_field": "downsample_factor", "factors": [2, 4, 8]}
_OVERVIEW_CELL_TOLERANCE_FT = 1e-5


def _record(engine: Path):
    try:
        method = _engine.engine_method(engine)
    except FileNotFoundError:
        return None
    record = method.get("effective_terrain")
    return record if isinstance(record, dict) else None


def engine_supports(engine: Path, modifications: bool = False) -> bool:
    """Whether ``engine`` builds the effective terrain.

    ``modifications=True`` asks for ``rasmapper-effective-terrain/2`` (terrain
    modifications, request schema 2); otherwise an engine advertising ``/1``
    or ``/2`` (as its method ID or a compatible ID) will do. When the record
    lists ``request_schemas``, schema 2 must be among them.
    """
    record = _record(engine)
    if record is None:
        return False
    ids = {record.get("method_id"), *(record.get("compatible_method_ids") or [])}
    if modifications:
        schemas = record.get("request_schemas")
        return (METHOD_ID_V2 in ids and isinstance(record.get("modifications"), dict)
                and (schemas is None or SCHEMA_V2 in schemas))
    return bool(ids & {METHOD_ID, METHOD_ID_V2})


def can_stage_shape_z(record: dict) -> bool:
    """Whether the engine record advertises the single-ring XYZ polygon form."""
    return bool(record.get("modifications", {}).get("supported", {}).get("polygon", {}).get("shape_z"))


def _can_stage_disjoint_polygon(record: dict, release: str, form: str) -> bool:
    polygon = record.get("modifications", {}).get("supported", {}).get("polygon")
    rule = polygon.get(form) if isinstance(polygon, dict) else None
    return release in ("6.6", "7.0.1") and isinstance(rule, dict) and release in (rule.get("releases") or ())


def can_stage_disjoint_rectangles(record: dict, release: str) -> bool:
    """Whether the engine advertises the two-rectangle polygon form."""
    return _can_stage_disjoint_polygon(record, release, "disjoint_rectangles")


def can_stage_disjoint_rectangle_parallelogram(record: dict, release: str) -> bool:
    """Whether the engine advertises the rectangle and oblique parallelogram form."""
    return _can_stage_disjoint_polygon(record, release, "disjoint_rectangle_parallelogram")


def can_stage_short_ground_profiles(record: dict, version: str) -> bool:
    """Whether the engine admits short profiles on this ground-line rule."""
    supported = record.get("modifications", {}).get("supported", {})
    ground_line = supported.get("ground_line")
    capability = ground_line.get("short_profiles") if isinstance(ground_line, dict) else None
    return isinstance(capability, dict) and version in capability.get("rules", ())


def can_stage_named_ground_controls(record: dict, version: str) -> bool:
    """Whether the engine uses joined-centerline stations for named controls."""
    supported = record.get("modifications", {}).get("supported", {})
    ground_line = supported.get("ground_line")
    controls = ground_line.get("named_controls") if isinstance(ground_line, dict) else None
    return isinstance(controls, dict) and controls.get("rule") == version


def can_stage_legacy_named_ground(record: dict, release: str) -> bool:
    """Whether the engine advertises the measured release's named levee transition."""
    ground = record.get("modifications", {}).get("supported", {}).get("ground_line")
    rule = ground.get("named_system_6_6") if isinstance(ground, dict) else None
    if not isinstance(rule, dict):
        return False
    if release == "6.6":
        return rule.get("release") == release
    return release in ("6.7 Beta 4", "6.7 Beta 5") and release in (rule.get("measured_beta_releases") or ())


def can_stage_pier_noses(record: dict, release: str) -> bool:
    """Whether the engine advertises the x86 native pier nose forms."""
    supported = record.get("modifications", {}).get("supported", {})
    pier = supported.get("pier")
    noses = pier.get("noses") if isinstance(pier, dict) else None
    return isinstance(noses, dict) and release in (noses.get("releases") or ())


def supported_affine_shapes(record: dict) -> tuple[str, ...]:
    """Native shape tables accepted by the selected engine."""
    supported = record.get("modifications", {}).get("supported", {})
    return tuple(kind for kind in _terrain_mods.AFFINE_SHAPE_DATASETS if supported.get(kind.lower()))


def can_stage_cached_encroachment(record: dict, version: str) -> bool:
    """Whether the engine admits the cached, result-free encroachment form."""
    supported = record.get("modifications", {}).get("supported", {})
    return version in ("6.6", "7.0.1") and bool(supported.get("encroachment_polygon"))


def resolve_release(
    record: dict, terrain_hdf, *, hecras_version=None, rasmap_path=None, ras_object=None,
) -> tuple:
    """``(rule, basis, release, named 6.7 beta)`` for a terrain's modifications.

    The release maps to a rule through the engine's advertised table, else the
    Fast-Map 0.18.0 mapping. A release without a rule raises
    :class:`FimUnsupportedError` (reason ``unqualified_hecras_version``).
    """
    rules = record.get("hecras_versions")
    if hecras_version is not None:
        return (_terrain_mods.hecras_version_for(hecras_version, rules), "argument",
                _terrain_mods.hecras_release(hecras_version),
                _terrain_mods.named_ground_release(hecras_version))
    version, basis, release = _terrain_mods.project_hecras_version_context(
        terrain_hdf, rasmap_path, ras_object, rules)
    return version, basis, release, _terrain_mods.project_named_ground_release(ras_object, release)


def modification_options(
    record: dict, info: Optional[dict], *, version: str, release: Optional[str],
    named_beta_release: Optional[str] = None, rasmap_path=None,
    basis: str = BASIS_EXPORT, extent=None, downsample_factor: int = 1,
) -> dict:
    """The forms :func:`._terrain_mods.read_layers` may stage for one request.

    Shared by :func:`build` and ``RasFim.read_terrain_modifications``, so both
    admit the same layers. ``info`` is the proven source registration
    (:func:`._terrain_scope.top_priority_source`); ``None`` when it could not
    be proven, which admits no form that needs a single source.
    """
    is_factor_one = basis == BASIS_EXPORT and downsample_factor == 1
    is_single_source = is_factor_one and info is not None and len(info["sources"]) == 1
    is_full_single_source = is_single_source and extent is None
    is_exact_release = release == version
    can_prepare_native_tin = (
        is_single_source and is_exact_release and rasmap_path is not None
        and release in ("6.6", "7.0.1")
    )
    prepared_levee = record.get("modifications", {}).get("supported", {}).get("prepared_levee")
    can_use_disjoint_polygon = is_full_single_source and is_exact_release
    return {
        "can_use_shape_z": can_stage_shape_z(record),
        "can_use_short_ground_profiles": (
            is_single_source and can_stage_short_ground_profiles(record, version)),
        "ground_vertex_source": info["tif"] if info is not None else None,
        "named_beta_release": named_beta_release,
        "can_use_legacy_named_ground": (
            is_full_single_source and is_exact_release
            and can_stage_legacy_named_ground(record, named_beta_release or release)),
        "can_normalize_ground_vertices": (
            is_factor_one and is_exact_release and release in ("6.6", "7.0.1")),
        "can_use_named_ground_controls": (
            basis == BASIS_EXPORT and can_stage_named_ground_controls(record, version)),
        "supported_affine_shapes": supported_affine_shapes(record),
        "can_use_cached_encroachment": (
            is_single_source and can_stage_cached_encroachment(record, version)),
        "can_use_nested_polygon_holes": is_factor_one and version in ("6.6", "7.0.1"),
        "can_use_disjoint_rectangles": (
            can_use_disjoint_polygon and can_stage_disjoint_rectangles(record, release)),
        "can_use_disjoint_rectangle_parallelogram": (
            can_use_disjoint_polygon and can_stage_disjoint_rectangle_parallelogram(record, release)),
        "can_prepare_levee": (
            can_prepare_native_tin and isinstance(prepared_levee, dict)
            and release in (prepared_levee.get("releases") or ())),
        "can_prepare_encroachment": can_prepare_native_tin,
        "can_use_pier_noses": (
            is_full_single_source and is_exact_release and can_stage_pier_noses(record, release)),
    }


def unproven_modifications(layers: list) -> list[dict]:
    """The staged layers in forms never compared with a RAS Mapper export here.

    Each entry is ``{"layer", "form", "priority"}``; ``form`` is a key of
    :data:`UNPROVEN_FORMS`.
    """
    found = []
    for layer in layers:
        if layer["kind"] == "prepared_levee":
            form = "levee1"
        elif layer["kind"] == "encroachment_polygon":
            form = "result_backed_encroachment" if "native_results" in layer else "cached_encroachment"
        else:
            continue
        found.append({"layer": layer["name"], "form": form, "priority": layer["priority"]})
    return found


def check_unproven_modifications(unproven: list[dict], allowed: bool) -> None:
    """Refuse the layers :func:`unproven_modifications` found unless ``allowed``."""
    if unproven and not allowed:
        first = unproven[0]
        raise FimUnsupportedError(
            f"modification {first['layer']!r}: {UNPROVEN_FORMS[first['form']]} has not been compared with a "
            f"RAS Mapper export [reason: {UNPROVEN_MODIFICATION}]; use the RAS Mapper export, or pass "
            "allow_unproven_modifications=True to build it anyway",
            reason=UNPROVEN_MODIFICATION,
        )


def native_preparation(layers: list) -> Optional[dict]:
    """The TIN an installed HEC-RAS must prepare before the engine runs, or None."""
    for layer in layers:
        is_levee = layer["kind"] == "prepared_levee"
        if is_levee or "native_results" in layer:
            return {"layer": layer["name"],
                    "operation": "prepare_levee" if is_levee else "prepare_encroachment",
                    "results": [str(path) for path in layer.get("native_results", ())]}
    return None


def check_layer_grid(layers: list, source_tif) -> None:
    """Refuse a source grid outside the scope of noses or native TIN preparation."""
    has_noses = any(layer["kind"] == "pier" and any(
        feature.get("top") or feature.get("bottom") for feature in layer["features"]
    ) for layer in layers)
    needs_native_tin = native_preparation(layers) is not None
    if not has_noses and not needs_native_tin:
        return
    import rasterio

    try:
        with rasterio.open(source_tif) as src:
            crs, cell = src.crs, src.res
    except rasterio.errors.RasterioIOError as exc:
        raise FimUnsupportedError(f"terrain source {Path(source_tif).name} cannot be read") from exc
    is_survey_feet = bool(crs) and crs.is_projected and isclose(
        crs.linear_units_factor[1], 1200.0 / 3937.0, rel_tol=1e-12)
    if has_noses and (cell[0] not in (2.0, 4.0, 8.0) or cell[1] != cell[0] or not is_survey_feet):
        raise FimUnsupportedError(
            "Pier noses require 2-, 4-, or 8-ft square cells in projected US survey feet"
        )
    if needs_native_tin and not is_survey_feet:
        raise FimUnsupportedError("Native TIN preparation requires projected US survey feet")


def engine_supports_basis(engine: Path, basis: str) -> bool:
    """Whether ``engine`` builds the effective terrain on ``basis``.

    ``"export"`` needs only the method; ``"stored_map"`` needs it listed in the
    record's ``bases`` with a ``stored_map`` record naming
    ``rasmapper-stored-map-terrain/1``.
    """
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}, not {basis!r}")
    record = _record(engine)
    if record is None or not engine_supports(engine):
        return False
    if basis == BASIS_EXPORT:
        return True
    stored = record.get("stored_map")
    return (BASIS_STORED_MAP in (record.get("bases") or ())
            and isinstance(stored, dict) and stored.get("rule_id") == STORED_MAP_RULE_ID)


def _input_identity(path: Path) -> dict:
    """``{"path", "size", "mtime_ns"}`` of a build input."""
    stat = Path(path).stat()
    return {"path": str(Path(path).resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _build_inputs(info: dict) -> dict:
    """Identities of the terrain HDF and each source named in ``info``."""
    terrain_hdf = Path(info["terrain_hdf"])
    return {"terrain_hdf": _input_identity(terrain_hdf),
            "sources": [_input_identity(terrain_hdf.parent / name) for name in info["sources"]]}


#: Multi-source composition on the stored-map basis (Fast-Map 0.21.0+).
STORED_MAP_COMPOSITION_ID = "rasmapper-stored-map-composition/1"
#: Fast-Map 0.23.0+: the 7.0.1 rule family clamps the 8-connected neighbourhood
#: at the outer lattice bounds; it advertises ``/1`` as ``legacy_composition_rule_id``.
STORED_MAP_COMPOSITION_ID_V2 = "rasmapper-stored-map-composition/2"
STORED_MAP_COMPOSITION_IDS = (STORED_MAP_COMPOSITION_ID, STORED_MAP_COMPOSITION_ID_V2)


def engine_stored_map_composition(engine: Path) -> str | None:
    """The composition rule ``engine`` applies to several stored-map sources
    on one lattice (``stored_map.multi_source.composition_rule_id``), or None
    when it does not compose them or names an unknown rule."""
    if not engine_supports_basis(engine, BASIS_STORED_MAP):
        return None
    multi = (_record(engine) or {}).get("stored_map", {}).get("multi_source")
    rule = multi.get("composition_rule_id") if isinstance(multi, dict) else None
    return rule if rule in STORED_MAP_COMPOSITION_IDS else None


def engine_composes_stored_map_sources(engine: Path) -> bool:
    """Whether ``engine`` builds the stored-map basis for several sources
    on one lattice (its ``stored_map.multi_source`` record names
    ``rasmapper-stored-map-composition/1`` or ``/2``). The engine still refuses
    sources whose cell size or origin is off the lattice."""
    return engine_stored_map_composition(engine) is not None


def _receipt_method(report: dict, schema: str) -> str:
    """The method the engine reports, checked against the request schema.

    Schema 2 requests must report ``/2``. Schema 1 requests report ``/1``
    from older engines and ``/2`` from engines that run the ``/2`` rule for
    both schemas. A report without ``method_id`` (older engines) is read as
    the method the schema implies.
    """
    expected = METHOD_ID_V2 if schema == SCHEMA_V2 else METHOD_ID
    reported = report.get("method_id", expected)
    allowed = {METHOD_ID_V2} if schema == SCHEMA_V2 else {METHOD_ID, METHOD_ID_V2}
    if reported not in allowed:
        raise FimEngineError(
            f"effective-terrain reported method {reported!r} for a {schema} request "
            f"(expected one of {sorted(allowed)})"
        )
    return reported


def _write_mask(dataset, path: Path) -> list:
    """Copy a ``[tiles, 65536]`` uint8 level-0 mask as raw bytes, in slabs."""
    shape = [int(v) for v in dataset.shape]
    if dataset.ndim != 2 or shape[0] == 0 or shape[1] != _TILE_PIXELS or dataset.dtype.itemsize != 1:
        raise FimUnsupportedError(f"terrain mask {dataset.name} is not a [tiles, 65536] byte array")
    with path.open("wb") as out:
        for start in range(0, shape[0], 256):
            block = dataset[start:start + 256]
            out.write(np.ascontiguousarray(block).view(np.uint8).tobytes())
    return shape


def _source_identities(engine: Path, sources: list, crs, identity: dict, timeout=None) -> None:
    """Pin each lower-priority source's own WKT hash when its CRS equals the first's.

    RAS terrain sources often store the same CRS with different WKT text; the
    engine compares WKT hashes, so each source carries its caller-verified hash.
    Sources whose CRS differs (by rasterio/PROJ equality) are refused.

    With ``crs_geokeys`` (a CRS without an EPSG code): when the first source
    carries no CRS (``untagged``), every source must carry none; otherwise a
    source whose GeoKey tags differ from the first's but whose CRS is equal
    is pinned by its own WKT hash.
    """
    import rasterio
    from pyproj import CRS

    kind = identity["crs_identity"].get("kind")
    first = CRS.from_user_input(crs)
    for source in sources[1:]:
        path = Path(source["path"])
        with rasterio.open(path) as src:
            other = CRS.from_user_input(src.crs) if src.crs else None
        if kind == "untagged":
            if other is not None:
                raise FimUnsupportedError(
                    f"terrain source {path.name} carries a CRS but the first source carries none")
            source["crs_identity"] = {"kind": "untagged"}
            continue
        if other is None or other != first:
            raise FimUnsupportedError(f"terrain source {path.name} is not in the first source's CRS")
        command = [str(engine), "terrain-info", str(path)]
        probe = (_engine.run_engine(command, "terrain-info") if timeout is None else
                 _engine.run_engine(command, "terrain-info", timeout))
        info = _engine._json_stdout(probe, "ras2fim-batch terrain-info")
        fnv = info.get("crs_wkt_fnv1a64")
        if kind == "geokeys":
            if info.get("geokeys") != identity["crs_geokeys"]:
                if not fnv:
                    raise FimUnsupportedError(f"the engine reads no CRS from terrain source {path.name}")
                source["crs_identity"] = {"kind": "caller_verified_wkt", "fnv1a64": fnv}
            continue
        if kind == "caller_verified_wkt" and fnv:
            source["crs_identity"] = {"kind": "caller_verified_wkt", "fnv1a64": fnv}


def _registers(hdf, tif) -> bool:
    """True when ``hdf`` is a HEC terrain HDF with a ``Terrain/<source>`` whose
    ``File`` (relative to the HDF) is ``tif``."""
    import h5py

    try:
        with h5py.File(hdf, "r") as handle:
            kind = handle.attrs.get("File Type")
            kind = kind.decode("utf-8", "replace") if isinstance(kind, bytes) else kind
            terrain = handle.get("Terrain")
            if kind != "HEC Terrain" or not isinstance(terrain, h5py.Group):
                return False
            names = []
            for group in terrain.values():
                value = getattr(group, "attrs", {}).get("File")
                if value is not None:
                    names.append(value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value))
    except OSError:
        return False
    target = Path(tif).resolve()
    return any((Path(hdf).parent / name.replace("\\", "/")).resolve() == target for name in names)


def registered_source_hdf(tif, terrain_hdf=None):
    """The HEC terrain HDF that registers terrain source ``tif``, or None.

    With ``terrain_hdf`` (the caller's selection) only that HDF is checked.
    Without it, exactly one sibling ``*.hdf`` must register ``tif``; none or
    several leave it unresolved. Evidence, never inference.
    """
    tif = Path(tif)
    candidates = [Path(terrain_hdf)] if terrain_hdf is not None else sorted(tif.parent.glob("*.hdf"))
    found = [hdf for hdf in candidates if _registers(hdf, tif)]
    return found[0].resolve() if len(found) == 1 else None


def registered_source_crs(tif, terrain_hdf=None):
    """The CRS of a RAS Mapper terrain source TIFF that carries none, or None:
    the root ``Projection`` of :func:`registered_source_hdf`."""
    hdf = registered_source_hdf(tif, terrain_hdf)
    return _terrain_hdf_crs(hdf) if hdf is not None else None


def _terrain_hdf_crs(terrain_hdf):
    """The terrain CRS stored in the terrain HDF's root ``Projection`` attribute, or None."""
    import h5py
    from pyproj import CRS

    import numpy as np

    with h5py.File(terrain_hdf, "r") as hdf:
        value = hdf.attrs.get("Projection")
    if isinstance(value, np.ndarray):
        # A one-element string array is the same definition (the HDF CRS
        # reader accepts it); several definitions are ambiguous.
        if value.size != 1:
            return None
        value = value.reshape(-1)[0]
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return CRS.from_wkt(value.strip())
    except Exception:
        return None


def _require_epsg(crs, tif: Path, terrain_crs_fnv1a64: Optional[str], crs_any: bool = False) -> None:
    """Refuse a terrain CRS with no EPSG code before any staging, unless the
    engine advertises ``crs_any``.

    Engines without ``crs_any`` (Fast-Map 0.18 and older) carry the CRS as an
    integer ``epsg`` and write the output GeoTIFF's CRS from that code alone.
    ``crs_identity`` (including a ``caller_verified_wkt`` pin from
    ``terrain_crs_fnv1a64``) only proves that the engine reads each source in
    that CRS; it cannot label the output. A CRS that PROJ identifies only by
    another authority, such as ``ESRI:102630`` (NAD83 / Alabama West, US
    feet), therefore has no valid request for them. Engines with ``crs_any``
    take its GeoKey tags (``crs_geokeys``) and write them verbatim.
    """
    from pyproj import CRS

    parsed = CRS.from_user_input(crs) if crs else None
    if crs_any or parsed is None or parsed.to_epsg() is not None:
        return  # no CRS at all is refused by the engine identity check
    pinned = (
        f" terrain_crs_fnv1a64={terrain_crs_fnv1a64!r} does not replace it: the hash only pins "
        "the engine's WKT reading of the sources."
        if terrain_crs_fnv1a64 else ""
    )
    raise FimUnsupportedError(
        f"terrain source {Path(tif).name} has CRS {parsed.to_string()} ({parsed.name}), which "
        "has no EPSG code. The native effective terrain needs one: the engine request carries "
        "the CRS as an EPSG code and the engine writes the output GeoTIFF's CRS from it."
        f"{pinned} Use ras-commander-fast-map 0.20+ (crs_any), the RAS Mapper export "
        "(RasTerrain.export_rasmapper_terrain) for this terrain, or rebuild the terrain from "
        "sources in a CRS with an EPSG code."
    )


def stage(info: dict, root: Path) -> dict:
    """Write every source mask and the stitch TIN beside the request.

    Returns the request's ``sources`` and ``stitch_tin`` fields.
    """
    import h5py

    root = Path(root)
    sources = []
    stitch_tin = None
    with h5py.File(info["terrain_hdf"], "r") as hdf:
        for index, (group, file_name) in enumerate(zip(info["source_groups"], info["sources"])):
            mask = hdf.get(f"Terrain/{group}/0/Mask")
            if not isinstance(mask, h5py.Dataset):
                raise FimUnsupportedError(f"terrain source {group!r} has no level-0 Mask")
            name = f"mask{index}.u1"
            shape = _write_mask(mask, root / name)
            tif = (Path(info["terrain_hdf"]).parent / file_name).resolve()
            if not tif.is_file():
                raise FimUnsupportedError(f"terrain source {tif.name} is missing")
            sources.append({"path": str(tif), "mask": {"path": name, "dtype": "|u1", "shape": shape}})
        points = hdf.get("Terrain/Stitch TIN Points")
        triangles = hdf.get("Terrain/Stitch TIN Triangles")
        if isinstance(points, h5py.Dataset) and isinstance(triangles, h5py.Dataset):
            p = np.ascontiguousarray(points[()], dtype="<f8")
            t = np.ascontiguousarray(triangles[()], dtype="<i4")
            if p.size and t.size:
                if p.ndim != 2 or p.shape[1] != 4 or t.ndim != 2 or t.shape[1] != 3:
                    raise FimUnsupportedError("terrain stitch TIN arrays have unexpected shapes")
                (root / "tin_points.f8").write_bytes(p.tobytes())
                (root / "tin_triangles.i4").write_bytes(t.tobytes())
                stitch_tin = {
                    "points": {"path": "tin_points.f8", "dtype": "<f8", "shape": list(p.shape)},
                    "triangles": {"path": "tin_triangles.i4", "dtype": "<i4", "shape": list(t.shape)},
                }
    return {"sources": sources, "stitch_tin": stitch_tin}


def _verify_crop(path: Path, extent: list[float]) -> tuple[float, float, float, float]:
    """Require the written TIFF to cover the requested bounds within one cell."""
    import rasterio

    with rasterio.open(path) as raster:
        transform = raster.transform
        cell = transform.a
        if not isfinite(cell) or cell <= 0 or (transform.b, transform.d, transform.e) != (0, 0, -cell):
            raise FimEngineError("effective-terrain returned an invalid crop grid")
        bounds = raster.bounds
    for i, (requested, actual) in enumerate(zip(extent, bounds)):
        slack = max(8 * ulp(requested), 8 * ulp(actual), cell * 1e-8)
        expansion = requested - actual if i < 2 else actual - requested
        if not isfinite(actual) or not -slack <= expansion < cell:
            raise FimEngineError("effective-terrain output does not match the requested extent")
    return tuple(bounds)


def _verify_grid(path: Path, grid: dict) -> None:
    """Require the written TIFF itself, not only the report, to have ``grid``."""
    import rasterio

    with rasterio.open(path) as raster:
        transform, width, height = raster.transform, raster.width, raster.height
    cell = grid["cell_size"]
    expected = (cell, 0.0, grid["origin_x"], 0.0, -cell, grid["origin_y"])
    if (width, height) != (grid["width"], grid["height"]) or any(
        not isfinite(actual) or abs(actual - value) > max(8 * ulp(value), cell * 1e-9)
        for actual, value in zip(tuple(transform)[:6], expected)
    ):
        raise FimEngineError("effective-terrain wrote a GeoTIFF that is not on the requested grid")


def _check_empty_export(sources: list, bounds: tuple, extent, policy: str, timeout) -> dict:
    """Apply the native export's confirmed empty-window policy."""
    import rasterio

    from ..native.terrain_export_host import check_extent_source_coverage

    registrations = []
    for index, source in enumerate(sources):
        with rasterio.open(source["path"]) as dataset:
            left, bottom, right, top = dataset.bounds
        registrations.append({
            "index": index, "filename": source["path"],
            "extent": {"min_x": left, "min_y": bottom, "max_x": right, "max_y": top},
        })
    if extent is not None:
        boxes = [source["extent"] for source in registrations]
        if (extent[2] <= min(box["min_x"] for box in boxes)
                or extent[3] <= min(box["min_y"] for box in boxes)
                or extent[0] >= max(box["max_x"] for box in boxes)
                or extent[1] >= max(box["max_y"] for box in boxes)):
            raise FimEngineError("requested extent does not intersect the registered terrain")
    deadline = None if timeout is None else time.monotonic() + timeout
    coverage = check_extent_source_coverage(registrations, bounds, deadline=deadline)
    if coverage["status"] != "empty":
        raise FimEngineError(
            "effective-terrain rendered no valid cells, but the source coverage scan "
            f"could not confirm an empty extent ({coverage['status']})"
        )
    if policy == "fail":
        raise FimEngineError(
            "No terrain data in the requested extent. Pass empty_extent='nodata' "
            "to write an all-nodata GeoTIFF."
        )
    return coverage


def _publish(produced: Path, output: Path, receipt: dict, work: Path) -> None:
    """Serialize publication and retire the old receipt before changing the raster."""
    sidecar = output.with_suffix(output.suffix + ".json")
    staged = work / "receipt.json"
    staged.write_text(json.dumps(receipt, indent=2, default=str), encoding="utf-8")
    old_tif, old_receipt = work / "previous.tif", work / "previous.json"
    # Keep the lock inode. Removing it would allow two processes to lock
    # different files after one had opened the original inode.
    with output.with_name(f".{output.name}.lock").open("a+b") as lock:
        try:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise FimEngineError(f"effective-terrain output is locked: {output}") from exc
        had_receipt = sidecar.exists()
        if had_receipt:
            os.replace(sidecar, old_receipt)
        published = False
        try:
            if output.exists():
                os.replace(output, old_tif)
            os.replace(produced, output)
            published = True
            os.replace(staged, sidecar)
        except OSError:
            try:
                if old_tif.exists():
                    os.replace(old_tif, output)
                elif published:
                    output.unlink()
                if had_receipt:
                    os.replace(old_receipt, sidecar)
            except OSError as exc:
                raise FimEngineError(f"effective-terrain publication needs recovery in {work}") from exc
            raise


def _overview_layout(path: str) -> dict:
    """Read the original registration used by RAS Mapper to size the output."""
    import rasterio

    with rasterio.open(path) as original:
        transform = original.transform
        width, height = original.width, original.height
        bounds = original.bounds
        cell = transform.a
        if (original.driver != "GTiff" or original.dtypes != ("float32",)
                or original.nodata != NODATA or not original.crs or not original.crs.is_projected
                or abs(original.crs.linear_units_factor[1] - 1200 / 3937) > 1e-12
                or not all(map(isfinite, transform)) or not isfinite(cell) or cell <= 0
                or transform.b != 0 or transform.d != 0
                or transform.e != -cell or len(original.files) != 1):
            raise FimUnsupportedError(
                "downsample_factor requires a self-contained north-up square Float32 terrain in US survey feet"
            )
        registered_cell = max((bounds.right - bounds.left) / width, (bounds.top - bounds.bottom) / height)
        if not isfinite(registered_cell) or registered_cell <= 0:
            raise FimUnsupportedError(
                "experimental downsampling requires a finite, positive extent-derived cell size"
            )
        return {"transform": transform, "width": width, "height": height,
                "bounds": bounds, "cell": registered_cell, "crs": original.crs,
                "overviews": original.overviews(1)}


def _stage_source_overview(
    info: dict, source: dict, index: int, layout: dict, work: Path, output_cell: float,
    *, use_tile_perimeter: bool = False,
) -> int:
    """Select and stage this source's native level and matching HDF render mask."""
    import h5py
    import rasterio

    reported_overviews = layout["overviews"]
    overviews = [2**i for i in range(1, len(reported_overviews) + 1)]
    width, height = layout["width"], layout["height"]
    perimeter_input = None
    with h5py.File(info["terrain_hdf"], "r") as hdf:
        registered = hdf[f"Terrain/{info['source_groups'][index]}"]
        levels = {key for key in registered if key.isdecimal()}
        if levels != {str(i) for i in range(len(overviews) + 1)}:
            raise FimUnsupportedError("terrain has no matching registered internal power-of-two overviews")
        # GDAL reports a rounded width ratio. Partial edge cells can make
        # that ratio differ from the level's nominal power of two.
        for i, (reported, scale) in enumerate(zip(reported_overviews, overviews)):
            if reported == scale:
                continue
            expected_shape = ((height + scale - 1) // scale, (width + scale - 1) // scale)
            with rasterio.open(source["path"], overview_level=i) as overview:
                if overview.shape != expected_shape or len(overview.files) != 1:
                    raise FimUnsupportedError(
                        "terrain has no matching registered internal power-of-two overviews"
                    )
        # Mapper takes the first registered level at or above the output
        # cell size, with a 0.00001-ft tolerance at a level boundary.
        level = next((i for i, scale in enumerate([1, *overviews])
                      if output_cell - layout["cell"] * scale <= _OVERVIEW_CELL_TOLERANCE_FT),
                     len(overviews))
        if level == 0:
            return 0
        mask = registered.get(f"{level}/Mask")
        scale = overviews[level - 1]
        transform = layout["transform"]
        expected_width = (width + scale - 1) // scale
        expected_height = (height + scale - 1) // scale
        tiles = ((expected_width + 255) // 256) * ((expected_height + 255) // 256)
        if not isinstance(mask, h5py.Dataset) or mask.shape != (tiles, _TILE_PIXELS):
            raise FimUnsupportedError(f"terrain has no matching level-{level} render mask")
        mask_name = f"base-overview-{index}.u1"
        mask_shape = _write_mask(mask, work / mask_name)
        if use_tile_perimeter:
            perimeter = registered.get(f"{level}/Perimeter")
            perimeter_columns = 2 * 256 + 1
            if (not isinstance(perimeter, h5py.Dataset) or perimeter.shape != (tiles, perimeter_columns)
                    or perimeter.dtype.kind != "f" or perimeter.dtype.itemsize != 4):
                raise FimUnsupportedError(f"terrain has no matching level-{level} tile perimeter")
            perimeter_name = f"base-overview-perimeter-{index}.f4"
            with (work / perimeter_name).open("wb") as output:
                for start in range(0, tiles, 256):
                    output.write(np.ascontiguousarray(perimeter[start:start + 256], dtype="<f4").tobytes())
            perimeter_input = {"path": perimeter_name, "dtype": "<f4", "shape": [tiles, perimeter_columns]}

    crs = layout["crs"]
    cell = transform.a
    tif = work / f"base-overview-{index}.tif"
    expected_transform = rasterio.Affine(
        cell * (width / expected_width), 0, transform.c,
        0, -cell * (height / expected_height), transform.f,
    )
    # GDAL preserves the level-zero extent for a partial final overview cell.
    # Mapper keeps the native power-of-two spacing and the HDF mask covers
    # the padded edge. Reframe the stored pixels without resampling them.
    native_transform = rasterio.Affine(cell * scale, 0, transform.c, 0, -cell * scale, transform.f)
    with rasterio.open(source["path"], overview_level=level - 1) as overview:
        if ((overview.width, overview.height) != (expected_width, expected_height)
                or overview.transform != expected_transform
                or overview.dtypes != ("float32",) or overview.crs != crs
                or overview.nodata != NODATA or len(overview.files) != 1):
            raise FimUnsupportedError(f"registered level-{level} overview does not preserve the source grid")
        with rasterio.open(
            tif, "w", driver="GTiff", width=expected_width, height=expected_height,
            count=1, dtype="float32", crs=crs, transform=native_transform, nodata=NODATA,
            tiled=True, blockxsize=256, blockysize=256, compress="deflate", BIGTIFF="IF_SAFER",
        ) as dst:
            for _, window in dst.block_windows(1):
                dst.write(overview.read(1, window=window), 1, window=window)
    source["base_overview"] = {
        "path": str(tif), "mask": {"path": mask_name, "dtype": "|u1", "shape": mask_shape},
    }
    if perimeter_input is not None:
        source["base_overview"]["perimeter"] = perimeter_input
    return level


def _stage_base_overview(info: dict, source: dict, work: Path, factor: int) -> tuple[dict, int]:
    """Stage the full aligned single-source request used by older engines."""
    layout = _overview_layout(source["path"])
    width, height, transform = layout["width"], layout["height"], layout["transform"]
    cell = layout["cell"] * factor
    if not isfinite(cell) or width % factor or height % factor or width // factor < 2 or height // factor < 2:
        raise FimUnsupportedError("terrain dimensions must be divisible by the requested factor")
    level = _stage_source_overview(info, source, 0, layout, work, cell)
    if level == 0:
        raise FimUnsupportedError("terrain has no matching registered internal power-of-two overviews")
    return {
        "origin_x": transform.c, "origin_y": transform.f, "cell_size": cell,
        "width": width // factor, "height": height // factor,
    }, level


def _stage_export_downsampling(
    info: dict, sources: list, work: Path, factor: int, extent, *, use_tile_perimeter: bool,
) -> tuple[dict, list]:
    """Stage per-source overviews and derive the native grid for verification."""
    from ..native.terrain_export_host import select_authoritative_source, snap_extent_to_grid

    layouts = [_overview_layout(source["path"]) for source in sources]
    registrations = [
        {"index": index, "priority": index, "cell_sizes": [layout["cell"]]}
        for index, layout in enumerate(layouts)
    ]
    authoritative, cell = select_authoritative_source(registrations)
    origin = layouts[authoritative["index"]]["transform"]
    full_bounds = (
        min(layout["bounds"].left for layout in layouts),
        min(layout["bounds"].bottom for layout in layouts),
        max(layout["bounds"].right for layout in layouts),
        max(layout["bounds"].top for layout in layouts),
    )
    if extent is not None and (extent[2] <= full_bounds[0] or extent[3] <= full_bounds[1]
                               or extent[0] >= full_bounds[2] or extent[1] >= full_bounds[3]):
        raise ValueError("requested extent does not intersect the registered terrain")
    cell *= factor
    snapped, width, height = snap_extent_to_grid(extent or full_bounds, origin.c, origin.f, cell)
    levels = [
        _stage_source_overview(info, source, index, layout, work, cell, use_tile_perimeter=use_tile_perimeter)
        for index, (source, layout) in enumerate(zip(sources, layouts))
    ]
    return {"origin_x": snapped[0], "origin_y": snapped[3], "cell_size": cell,
            "width": width, "height": height}, levels


def _copy_writable(source: Path, destination: Path) -> None:
    """Copy with times, but without a read-only flag: the copy is edited."""
    shutil.copy2(source, destination)
    destination.chmod(destination.stat().st_mode | 0o200)


def _stage_native_inputs(
    rasmap: Path, terrain_hdf: Path, source_tif: Path, layer_name: str,
    result_paths: list[Path], work: Path,
) -> tuple[Path, Path, list[dict]]:
    """Copy what the native loader opens into ``work``; return the copies.

    The loader can write to its terrain, rasmap and results, so it is only
    given copies. The staged rasmap names no file outside ``work``.
    ``result_paths`` is empty for a layer without results files.
    """
    import h5py

    root = ET.parse(rasmap)
    terrains = root.find("Terrains")
    if terrains is None:
        raise FimUnsupportedError("Native TIN preparation requires a registered terrain")
    for element in list(root.getroot()):
        if element.tag not in ("Terrains", "RASProjectionFilename") and any(
                name.lower() == "filename" for item in element.iter() for name in item.attrib):
            root.getroot().remove(element)  # geometry, results and map layers
    staged_terrain = work / "Terrain" / terrain_hdf.name
    registered = []
    for layer in terrains.findall("Layer"):
        filename = layer.get("Filename")
        if filename and (rasmap.parent / filename.replace("\\", "/")).resolve() == terrain_hdf:
            registered.append(layer)
        else:
            terrains.remove(layer)
    if len(registered) != 1:
        raise FimUnsupportedError("Native TIN preparation requires one matching terrain registration")
    terrain_name = os.path.join(".", os.path.relpath(staged_terrain, work))
    registered[0].set("Filename", terrain_name)
    for layer in registered[0].iterfind(".//Layer"):
        filename = layer.get("Filename")
        if filename and (rasmap.parent / filename.replace("\\", "/")).resolve() == terrain_hdf:
            layer.set("Filename", terrain_name)
        elif filename:
            raise FimUnsupportedError(
                f"Native TIN preparation: the registered terrain's layer {layer.get('Name')!r} names another file")
    projection = root.find("RASProjectionFilename")
    projection_path = None
    if projection is not None and projection.get("Filename"):
        projection_path = (rasmap.parent / projection.get("Filename").replace("\\", "/")).resolve()

    vrt = terrain_hdf.with_suffix(".vrt")
    ancillary = [_input_identity(path) for path in (vrt if vrt.is_file() else None, projection_path)
                 if path is not None]
    # These files must be copied because the native loader can write to them.
    # A result used for both inputs is copied once.
    required = (terrain_hdf.stat().st_size + source_tif.stat().st_size
                + sum(path.stat().st_size for path in dict.fromkeys(result_paths))
                + sum(entry["size"] for entry in ancillary))
    available = shutil.disk_usage(work.parent).free
    if required > available:
        raise FimEngineError(
            f"native TIN preparation: input copies need {required} free bytes on {work.parent} with "
            f"{available} bytes available"
        )

    staged_terrain.parent.mkdir(parents=True)
    _copy_writable(terrain_hdf, staged_terrain)
    _copy_writable(source_tif, staged_terrain.parent / source_tif.name)
    if vrt.is_file():
        staged_vrt = ET.parse(vrt)
        for dataset in staged_vrt.iter("SourceFilename"):
            dataset.text = source_tif.name
            dataset.set("relativeToVRT", "1")
        staged_vrt.write(staged_terrain.with_suffix(".vrt"), encoding="utf-8", xml_declaration=True)
    if projection_path is not None:
        staged_projection = work / "Projection.prj"
        _copy_writable(projection_path, staged_projection)
        projection.set("Filename", os.path.join(".", staged_projection.name))
    staged_rasmap = work / rasmap.name
    root.write(staged_rasmap, encoding="utf-8", xml_declaration=True)
    if not result_paths:
        return staged_rasmap, staged_terrain, ancillary

    with h5py.File(staged_terrain, "r+") as hdf:
        layer = hdf["Modifications"][layer_name]
        copied = {}
        for key in ("BaseResultsSourceFilename", "ResultsSourceFilename"):
            source = (terrain_hdf.parent / _terrain_mods._text(layer.attrs[key]).replace("\\", "/")).resolve()
            if source not in result_paths:
                raise FimEngineError("encroachment results reference changed during staging")
            if source not in copied:
                destination = work / "Results" / str(len(copied)) / source.name
                destination.parent.mkdir(parents=True)
                _copy_writable(source, destination)
                copied[source] = destination
            layer.attrs[key] = np.bytes_(os.path.relpath(copied[source], staged_terrain.parent))
    return staged_rasmap, staged_terrain, ancillary


def _prepare_native_layer(
    layer: dict, operation: str, info: dict, rasmap: Path, work: Path, *,
    version: str, ras_object, timeout: Optional[float], started: float,
) -> dict:
    """Fill ``layer`` with the TIN HEC-RAS prepares; return the input identities."""
    from ..native.terrain_export_host import prepare_modification_tin

    inputs = {"rasmap": _input_identity(rasmap)}
    result_paths = layer.pop("native_results", [])
    if result_paths:
        inputs["results"] = [_input_identity(path) for path in result_paths]
    # HEC-RAS never opens the user's own files.
    rasmap, terrain, inputs["ancillary"] = _stage_native_inputs(
        rasmap, Path(info["terrain_hdf"]).resolve(), Path(info["tif"]), layer["name"], result_paths,
        work / "native-project",
    )
    remaining = None
    if timeout is not None:
        remaining = float(timeout) - (time.perf_counter() - started)
        # An invalid caller timeout is reported by the host; a valid one that
        # staging used up is a timeout, not a bad argument.
        if float(timeout) > 0 and remaining <= 0:
            raise FimEngineError(
                f"native TIN preparation: staging used the whole {timeout} s timeout")
    try:
        tin = prepare_modification_tin(
            rasmap, terrain, layer["name"], version, operation, work / "native-tin", remaining,
            ras_object=ras_object,
        )
    except subprocess.TimeoutExpired as exc:
        raise FimEngineError(f"native TIN preparation did not finish within {timeout} s") from exc
    layer["features"] = [tin]
    return inputs


def build(
    terrain_hdf,
    output_path,
    *,
    rasmap_path=None,
    engine_path=None,
    threads: int = 1,
    max_working_mib: int = 4096,
    timeout: Optional[float] = None,
    terrain_crs_fnv1a64: Optional[str] = None,
    hecras_version: Optional[str] = None,
    ras_object=None,
    basis: str = BASIS_EXPORT,
    should_sample_terrain_boundaries: bool = False,
    extent=None,
    downsample_factor: int = 1,
    empty_extent: str = "fail",
    allow_multi_source_downsampling: bool = False,
    allow_unproven_modifications: bool = False,
) -> dict:
    """Write the effective terrain GeoTIFF; return the receipt (also written as JSON)."""
    import rasterio

    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}, not {basis!r}")
    if type(downsample_factor) is not int or downsample_factor not in (1, 2, 4, 8):
        raise ValueError("downsample_factor must be one of 1, 2, 4, or 8")
    if downsample_factor != 1 and basis != BASIS_EXPORT:
        raise ValueError("downsample_factor requires the export basis")
    if not isinstance(allow_multi_source_downsampling, bool):
        raise ValueError("allow_multi_source_downsampling must be a Boolean")
    if not isinstance(allow_unproven_modifications, bool):
        raise ValueError("allow_unproven_modifications must be a Boolean")
    if empty_extent not in ("fail", "nodata"):
        raise ValueError("empty_extent must be 'fail' or 'nodata'")
    if empty_extent == "nodata" and basis != BASIS_EXPORT:
        raise ValueError("empty_extent='nodata' requires the export basis")
    if not isinstance(should_sample_terrain_boundaries, bool):
        raise ValueError("sample_terrain_boundaries must be a Boolean")
    if should_sample_terrain_boundaries and basis != BASIS_EXPORT:
        raise ValueError("sample_terrain_boundaries requires basis='export'")
    if extent is not None:
        if basis != BASIS_EXPORT:
            raise ValueError("extent requires basis='export'")
        if isinstance(extent, (str, bytes)):
            raise ValueError("extent must contain xmin, ymin, xmax, ymax")
        try:
            coordinates = tuple(extent)
            if any(isinstance(value, (str, bytes, bool)) for value in coordinates):
                raise ValueError("extent coordinates must be numeric")
            xmin, ymin, xmax, ymax = map(float, coordinates)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("extent must contain xmin, ymin, xmax, ymax") from exc
        extent = [xmin, ymin, xmax, ymax]
        if not all(map(isfinite, extent)) or xmin >= xmax or ymin >= ymax:
            raise ValueError("extent must be finite and nonempty")

    output_path = Path(output_path)
    if output_path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("output_path must be a .tif")
    if not 1 <= int(threads) <= 64:
        raise ValueError("threads must be 1..64")
    if int(max_working_mib) < 1:
        raise ValueError("max_working_mib must be positive")
    engine = _engine.find_engine(engine_path)
    if not engine_supports(engine):
        raise FimUnsupportedError(
            f"engine lacks {METHOD_ID}; install ras-commander-fast-map with effective-terrain support "
            "or export the terrain through RAS Mapper"
        )
    if should_sample_terrain_boundaries:
        capability = (_record(engine) or {}).get("terrain_sampled_boundaries")
        if (not isinstance(capability, dict)
                or capability.get("request_field") != "sample_terrain_boundaries"
                or capability.get("schema") != SCHEMA_V2
                or capability.get("basis") != BASIS_EXPORT
                or not engine_supports(engine, modifications=True)):
            raise FimUnsupportedError(
                "the engine does not advertise terrain-sampled polygon boundaries for export"
            )
    if basis == BASIS_STORED_MAP and not engine_supports_basis(engine, basis):
        raise FimUnsupportedError(
            f"engine does not advertise the effective-terrain basis {basis!r} "
            f"({STORED_MAP_RULE_ID}); install a newer ras-commander-fast-map or use basis='export'"
        )
    v2 = engine_supports(engine, modifications=True)
    record = _record(engine) or {}
    named_beta_release = None
    can_downsample_multiple_sources = False
    use_tile_perimeter = False
    if downsample_factor != 1:
        capability = record.get("export_downsampling")
        can_downsample_multiple_sources = isinstance(capability, dict) and all(
            capability.get(key) == value for key, value in _EXPORT_DOWNSAMPLING.items()
        )
        use_tile_perimeter = can_downsample_multiple_sources and capability.get("perimeter_field") == "perimeter"
        legacy = record.get("export_base_overview")
        if not v2 or (not can_downsample_multiple_sources and (
            not isinstance(legacy, dict)
            or any(legacy.get(key) != value for key, value in _EXPORT_BASE_OVERVIEW.items())
        )):
            raise FimUnsupportedError("the engine does not advertise single-source export overviews or export_downsampling")
        if extent is not None and not can_downsample_multiple_sources:
            raise FimUnsupportedError("cropped downsampling requires an engine with export_downsampling")
    info = _terrain_scope.top_priority_source(terrain_hdf, rasmap_path)
    if downsample_factor != 1 and not can_downsample_multiple_sources and len(info["sources"]) != 1:
        raise FimUnsupportedError("downsample_factor requires exactly one registered terrain source")
    if downsample_factor != 1 and len(info["sources"]) != 1 and not allow_multi_source_downsampling:
        # Measured on a public two-source terrain: up to 64.75 ft at the seam,
        # with a valid-data mask identical to RAS Mapper's.
        raise FimUnsupportedError(
            f"{info['terrain_hdf'].name} has {len(info['sources'])} sources; a downsampled export of several "
            "sources can differ from RAS Mapper by tens of feet in cells on a source seam "
            f"[reason: {MULTI_SOURCE_DOWNSAMPLING}]; use the RAS Mapper export, downsample_factor=1, or "
            "allow_multi_source_downsampling=True to accept those cells",
            reason=MULTI_SOURCE_DOWNSAMPLING,
        )
    composition_rule = (engine_stored_map_composition(engine)
                        if basis == BASIS_STORED_MAP and len(info["sources"]) != 1 else None)
    if basis == BASIS_STORED_MAP and len(info["sources"]) != 1 and composition_rule is None:
        raise FimUnsupportedError(
            f"basis {basis!r} needs an engine that composes several sources "
            f"({' or '.join(STORED_MAP_COMPOSITION_IDS)}, ras-commander-fast-map 0.21.0+); "
            f"{info['terrain_hdf'].name} has {len(info['sources'])} sources (use basis='export')"
        )
    layers = []
    version, version_basis, release = None, None, None
    edge_capability = record.get("export_tin_legacy_edges")
    legacy_edge_export = (
        v2 and basis == BASIS_EXPORT and downsample_factor == 1 and len(info["sources"]) == 1
        and isinstance(edge_capability, dict)
        and all(edge_capability.get(key) == value for key, value in _EXPORT_TIN_LEGACY_EDGES.items())
    )
    overview_capability = record.get("export_tin_registered_overview_order")
    overview_order_export = (
        v2 and basis == BASIS_EXPORT and downsample_factor != 1
        and isinstance(overview_capability, dict)
        and all(overview_capability.get(key) == value
                for key, value in _EXPORT_TIN_REGISTERED_OVERVIEW_ORDER.items())
    )
    unqualified_release = None
    versioned_stored_composition = (
        v2 and basis == BASIS_STORED_MAP and len(info["sources"]) > 1
        and composition_rule == STORED_MAP_COMPOSITION_ID_V2
    )
    if info["modified"]:
        hdf_names = {name[4:] for name in info["modifications"] if name.startswith("hdf:")}
        rasmap_only = sorted(
            name[7:] for name in info["modifications"]
            if name.startswith("rasmap:") and name[7:] not in hdf_names
        )
        if rasmap_only:
            raise FimUnsupportedError(
                f"rasmap modification layers {rasmap_only} are not stored in {info['terrain_hdf'].name}"
            )
        if not engine_supports(engine, modifications=True):
            raise FimUnsupportedError(
                f"terrain {info['terrain_hdf'].name} has modifications {info['modifications']}; "
                f"the engine lacks {METHOD_ID_V2} (use the RAS Mapper export)"
            )
        # The engine's advertised release table, else the Fast-Map 0.18.0
        # mapping; a release without a rule is refused (RAS Mapper export).
        version, version_basis, release, named_beta_release = resolve_release(
            record, info["terrain_hdf"], hecras_version=hecras_version,
            rasmap_path=rasmap_path, ras_object=ras_object)
        if version != "7.0.1" and "hecras_version" not in record.get("modifications", {}):
            raise FimUnsupportedError(
                f"the engine does not advertise hecras_version; HEC-RAS {version} modification rules "
                "need a newer ras-commander-fast-map (use the RAS Mapper export)"
            )
        # Raises FimUnsupportedError for any modification form not qualified.
        layers = _terrain_mods.read_layers(
            info["terrain_hdf"],
            length_units=_terrain_mods.project_length_units(
                info["terrain_hdf"], rasmap_path, ras_object),
            hecras_version=version,
            should_sample_terrain_boundaries=should_sample_terrain_boundaries,
            **modification_options(
                record, info, version=version, release=release,
                named_beta_release=named_beta_release, rasmap_path=rasmap_path,
                basis=basis, extent=extent, downsample_factor=downsample_factor,
            ),
        )
        check_layer_grid(layers, info["tif"])
        # Before any copy, HEC-RAS run or engine build.
        check_unproven_modifications(unproven_modifications(layers), allow_unproven_modifications)
    elif legacy_edge_export or overview_order_export or versioned_stored_composition:
        try:
            rule, origin, candidate, _ = resolve_release(
                record, info["terrain_hdf"], hecras_version=hecras_version,
                rasmap_path=rasmap_path, ras_object=ras_object)
        except FimUnsupportedError as exc:
            if exc.reason != _terrain_mods.UNQUALIFIED_HECRAS_VERSION:
                raise
            if overview_order_export:
                # Refused below if a registered overview is staged.
                unqualified_release = exc
            else:
                logger.warning("%s; the unmodified terrain uses the engine's default rule", exc)
        else:
            if overview_order_export or versioned_stored_composition or rule == candidate == "6.6":
                version, version_basis, release = rule, origin, candidate
    expect_legacy_edges = legacy_edge_export and version == release == "6.6"
    with rasterio.open(info["tif"]) as src:
        crs = src.crs
    # Asked of the engine only for a CRS that has no EPSG code (or no CRS at all).
    any_crs = (not crs or crs.to_epsg() is None) and _engine.crs_any(record)
    declared = None
    if not crs and any_crs:
        # RAS Mapper writes terrain sources whose CRS has no EPSG code without
        # any CRS tags; the terrain HDF's Projection is the terrain's CRS.
        declared = _terrain_hdf_crs(info["terrain_hdf"])
        if declared is None:
            raise FimUnsupportedError(
                f"terrain source {Path(info['tif']).name} has no CRS and "
                f"{Path(info['terrain_hdf']).name} has no readable Projection")
    _require_epsg(crs or declared, info["tif"], terrain_crs_fnv1a64, any_crs)
    started = time.perf_counter()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Absolute: the native helper runs in, and is given paths under, this folder.
    work = Path(tempfile.mkdtemp(prefix=".effective-terrain-", dir=output_path.parent)).absolute()
    is_published = False
    try:
        # Identities taken before staging, so an input edited during the build
        # is caught below and never recorded in its new state.
        inputs = _build_inputs(info)
        native_inputs = {}
        # A cached encroachment TIN is used only while its results are absent.
        absent_results = [
            path for layer in layers
            if layer["kind"] == "encroachment_polygon" and "native_results" not in layer
            for path in _terrain_mods.encroachment_results(info["terrain_hdf"], layer["name"])
        ]
        unproven = unproven_modifications(layers)
        preparation = native_preparation(layers)
        if preparation is not None:
            native_inputs = _prepare_native_layer(
                layers[0], preparation["operation"], info, Path(rasmap_path).resolve(), work,
                version=version, ras_object=ras_object, timeout=timeout, started=started,
            )
        staged = stage(info, work)
        if declared is not None:
            # GDAL's GeoKeys for the declared CRS, verified by a GDAL round trip;
            # the engine checks that the sources carry no CRS of their own.
            keys = _engine.geokeys_for_crs(engine, declared, work / "crs", timeout=timeout)
            identity = {"path": str(info["tif"]), "epsg": None, "crs_identity": {"kind": "untagged"},
                        "crs_geokeys": keys}
            crs_record = {"kind": "geokeys", "basis": "terrain_hdf_projection",
                          "source_identity": "untagged", "crs": declared.to_wkt()}
        else:
            identity = _engine.terrain_identity(engine, Path(info["tif"]), crs, terrain_crs_fnv1a64,
                                                timeout=timeout,
                                                **({"crs_any": True} if any_crs else {}))
            crs_record = ({"kind": "epsg", "code": int(identity["epsg"])} if identity["epsg"] is not None
                          else {"kind": "geokeys", "basis": "source_tiff_geokeys",
                                "source_identity": "geokeys"})
        if v2 or declared is not None:
            _source_identities(engine, staged["sources"], crs or declared, identity, timeout)
        request = {
            "schema": SCHEMA_V2 if v2 else SCHEMA,
            "sources": staged["sources"],
            "stitch_tin": staged["stitch_tin"],
            **_engine.request_crs(identity),
            "crs_identity": identity["crs_identity"],
            "modifications": len(layers),
            "threads": int(threads),
            "max_working_bytes": int(max_working_mib) << 20,
        }
        if v2:
            request["modification_layers"] = layers
            if should_sample_terrain_boundaries:
                request["sample_terrain_boundaries"] = True
            if version is not None and version != "7.0.1" and (
                layers or expect_legacy_edges or versioned_stored_composition
            ):
                named_layer = any(
                    layer["kind"] == "ground_line" and any(f["system_name"] for f in layer["features"])
                    for layer in layers
                )
                request["hecras_version"] = named_beta_release if named_beta_release and named_layer else version
        if basis != BASIS_EXPORT:
            # Only sent when asked for, so export requests stay as before.
            request["basis"] = basis
        if extent is not None:
            request["extent"] = extent
        expected_overview_hash = None
        if downsample_factor != 1:
            if can_downsample_multiple_sources:
                request["downsample_factor"] = downsample_factor
                expected_grid, base_levels = _stage_export_downsampling(
                    info, staged["sources"], work, downsample_factor, extent,
                    use_tile_perimeter=use_tile_perimeter,
                )
            else:
                expected_grid, base_level = _stage_base_overview(info, staged["sources"][0], work, downsample_factor)
                request["grid"] = expected_grid
                base_levels = [base_level]
            overviews = [source["base_overview"] for source in staged["sources"] if "base_overview" in source]
            _source_identities(engine, [staged["sources"][0], *overviews], crs, identity, timeout)
            if overview_order_export and overviews:
                if unqualified_release is not None:
                    # The order depends on the release; do not assume 7.0.1's.
                    raise unqualified_release
                if release is not None:
                    if release not in _EXPORT_TIN_REGISTERED_OVERVIEW_ORDER["releases"]:
                        # The engine accepts other labels but then keeps its
                        # unmeasured level-zero order and reports no rule.
                        raise FimUnsupportedError(
                            f"registered overview ordering is measured for HEC-RAS "
                            f"{' and '.join(_EXPORT_TIN_REGISTERED_OVERVIEW_ORDER['releases'])}, not "
                            f"{release}; use the RAS Mapper export, or pass one of those releases as "
                            "hecras_version to reproduce its export"
                        )
                    request["hecras_version"] = release
                expected_overview_hash = {"6.6": "AXYZM", "7.0.1": "AX"}[release or "7.0.1"]
        request_path = work / "request.json"
        request_path.write_text(json.dumps(request, indent=1), encoding="utf-8")
        out_dir = work / "out"
        proc = _engine.run_engine(
            [str(engine), "effective-terrain", str(request_path), str(out_dir)],
            "effective-terrain", timeout,
        )
        if proc.returncode != 0:
            refusal = _engine.read_refusal(out_dir, proc.stderr)
            if refusal is not None:
                raise refusal
            raise FimEngineError(
                f"effective-terrain failed with exit {proc.returncode}: {proc.stderr.strip()[-2000:]}"
            )
        try:
            report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FimEngineError(f"effective-terrain wrote no readable report: {exc}") from exc
        produced = out_dir / "effective_terrain.tif"
        if report.get("status") != "complete" or not produced.is_file():
            raise FimEngineError(f"effective-terrain did not complete: {report.get('status')!r}")
        method_id = _receipt_method(report, request["schema"])
        reported_basis = report.get("basis", BASIS_EXPORT)
        if reported_basis != basis:
            raise FimEngineError(
                f"effective-terrain reported basis {reported_basis!r} for a {basis!r} request"
            )
        if expect_legacy_edges:
            tin_report = report.get("export_tin")
            if (not isinstance(tin_report, dict)
                    or tin_report.get("legacy_edge_rule") != _EXPORT_TIN_LEGACY_EDGES["rule_id"]):
                raise FimEngineError("effective-terrain did not report the requested HEC-RAS 6.6 edge rule")
        if expected_overview_hash is not None:
            tin_report = report.get("export_tin")
            if (not isinstance(tin_report, dict)
                    or tin_report.get("registered_overview_order_rule")
                    != _EXPORT_TIN_REGISTERED_OVERVIEW_ORDER["rule_id"]
                    or tin_report.get("hash_type_id") != 65
                    or tin_report.get("segment_hash_coordinates") != expected_overview_hash):
                raise FimEngineError("effective-terrain did not report the selected registered overview order")
        if downsample_factor != 1 and report.get("grid") != expected_grid:
            raise FimEngineError("effective-terrain reported an unexpected downsampled grid")
        if downsample_factor != 1:
            _verify_grid(produced, expected_grid)
        empty_coverage = None
        bounds = _verify_crop(produced, extent) if extent is not None else None
        if basis == BASIS_EXPORT and report.get("valid_pixels") == 0:
            if bounds is None:
                with rasterio.open(produced) as raster:
                    bounds = tuple(raster.bounds)
            empty_coverage = _check_empty_export(staged["sources"], bounds, extent, empty_extent, timeout)
        if (_build_inputs(info) != inputs or native_inputs and any(
            _input_identity(Path(identity["path"])) != identity
            for identity in [
                native_inputs["rasmap"], *native_inputs.get("results", []),
                *native_inputs.get("ancillary", []),
            ]
        )):
            raise FimEngineError("effective-terrain input changed during the build; nothing was published")
        if any(path.exists() for path in absent_results):
            raise FimEngineError(
                "encroachment results appeared during the build, so the cached TIN no longer "
                "applies; nothing was published"
            )
        inputs.update(native_inputs)
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "method_id": method_id,
            "basis": basis,
            "basis_rule_id": STORED_MAP_RULE_ID if basis == BASIS_STORED_MAP else None,
            "composition_rule_id": composition_rule,
            "modification_layers": [
                {"name": layer["name"], "kind": layer["kind"], "priority": layer["priority"],
                 "features": len(layer["features"])}
                for layer in layers
            ],
            "hecras_version": version,
            "hecras_version_basis": version_basis,
            "terrain_hdf": str(info["terrain_hdf"]),
            "sources_in_priority_order": info["sources"],
            "priority_basis": info["priority_basis"],
            "stitch_tin": staged["stitch_tin"] is not None,
            "rasmap_checked": info["rasmap_checked"],
            "rasmap_warnings": info["rasmap_warnings"],
            "output": str(output_path),
            "crs": crs_record,
            "nodata": NODATA,
            "seconds": time.perf_counter() - started,
            # Size and mtime of the terrain HDF and each source as built, so a
            # consumer of this receipt can tell a stale effective terrain.
            "inputs": inputs,
            "engine_report": report,
        }
        # Request options the engine's own record marks as not qualified, then
        # the unproven modification forms the caller accepted.
        unqualified = [
            option for option, capability, used in (
                ("downsample_factor",
                 "export_downsampling" if can_downsample_multiple_sources else "export_base_overview",
                 downsample_factor != 1),
                ("sample_terrain_boundaries", "terrain_sampled_boundaries", should_sample_terrain_boundaries),
            ) if used and (record.get(capability) or {}).get("qualified") is not True
        ]
        unqualified += [f"allow_unproven_modifications:{item['form']}" for item in unproven]
        if unqualified:
            receipt["unqualified_options"] = unqualified
        if downsample_factor != 1:
            receipt.update(downsample_factor=downsample_factor, base_overview_levels=base_levels)
            if len(base_levels) == 1:
                receipt["base_overview_level"] = base_levels[0]
        if extent is not None:
            receipt["extent"] = extent
        if empty_coverage is not None:
            receipt.update(empty_extent=True, empty_extent_check=empty_coverage)
        receipt["engine_report"]["output"] = str(output_path)
        _publish(produced, output_path, receipt, work)
        is_published = True
        return receipt
    finally:
        if is_published or not any((work / name).exists() for name in ("previous.tif", "previous.json")):
            shutil.rmtree(work, ignore_errors=True)
