"""Terrain modifications staged for ``rasmapper-effective-terrain/2``.

Reads every layer under ``/Modifications`` of a RAS Mapper terrain HDF and
converts it to the engine's ``modification_layers`` request field. The reader
returns what RAS Mapper applies, not what the file happens to contain: it
follows RasMapperLib's own load rules (HEC-RAS 6.6, 7.0 and 7.0.1 load
modifications identically). The engine (ras-commander-fast-map) is the source
of truth for which forms it reproduces; it refuses the rest, and so does this
reader where the refusal is cheap to decide here. A refusal raises
:class:`FimUnsupportedError` with the reason, so the caller falls back to the
RAS Mapper export instead of an approximation.

Load rules followed (RasMapperLib 6.6, 6.7 Beta 4/5, 7.0, 7.0.1 and 7.0.2):

* The layer class comes only from the group attribute ``Type``. ``Levee``
  (ground line), ``Polygon`` and ``Circle`` (ellipse) are staged for every
  ``/2`` engine. ``Rectangle``, ``Triangle``, ``Pier`` (with or without
  noses), ``Tree`` and an ``Encroachment Polygon`` with a cached TIN are staged
  only when the engine advertises the form and the request is in its scope.
  ``Levee1``, and an ``Encroachment Polygon`` whose results files are both
  available, need a TIN prepared by an installed, version-matched HEC-RAS
  before the engine runs; they are staged as a layer without features, and
  must be the terrain's only layer. Callers refuse ``Levee1`` and encroachment
  unless the user accepts unproven forms
  (``_effective_terrain.check_unproven_modifications``). Any other
  ``Type`` is skipped by RAS Mapper and deleted on its next save, so it is
  skipped here too, with a warning. This covers ground lines written as
  ``Type=Channel`` by ras-commander before the #790 writer fix: RAS Mapper's
  export leaves the terrain unchanged for them. A layer without an
  ``Attributes`` table loads empty in RAS Mapper and is skipped.
* Ground-line profiles come from ``Profile Info`` + ``Profile Values``
  (float32). A dataset named ``Profile`` is never read by RAS Mapper. Without
  control points, a feature needs a stored profile of two or more stations:
  RAS Mapper samples the terrain at the line ends otherwise. Such short
  profiles are staged only for one terrain source and an engine that
  advertises them.
* Ground-line features carry ``System Name`` (named features take RAS
  Mapper's system path, which the engine reproduces), ``Transition Percent``
  and ``Elev Pt Tolerance``. Template values (``Top Width``, slopes, ``Max
  Reach``) are passed as stored; NaN becomes ``null`` and the engine applies
  RAS Mapper's rules (a NaN slope reads as 3, a NaN Max Reach draws nothing).
* A layer's ``Control Points`` (``Points`` X, Y and ``Attributes``
  ``Elevation``; NaN becomes ``null``) are passed for ground lines and
  polygons.
* Polygons carry ``Generate Boundary Elevations``, ``Use ShapeFile Z
  Elevations``, ``Elev Pt Tolerance`` and the stored perimeter profile
  (``Profile Info`` + ``Profile Values``, HEC-RAS 6.7 and 7.x). Vertex Z is passed
  when ``Polygon Points`` names a ``Z`` column.
* Features whose ``Elevation Value`` is NaN are skipped by RAS Mapper
  (polygons and shapes); they are dropped here.
* ``Priority``: lower wins (RAS Mapper applies layers in reverse priority
  order). A missing or shared priority leaves the order to HDF enumeration
  order, which is not qualified: refused.
* The ``.rasmap`` ``Checked`` state and per-layer entries are not consulted
  by the export, so the rasmap is not read here. The export does need the
  terrain layer's ``ElevationModificationGroup`` element named exactly
  ``Modifications`` (any content): without it, or with the group under
  another name, HEC-RAS 6.6 and 7.0.1 apply none of the HDF modifications.
  That gate is checked by ``_terrain_scope`` when a rasmap is given, which
  reports a misnamed group in ``rasmap_warnings``.

Refused here, before the engine runs:

* Polygon features with more than one ring (reason code ``multi_ring_polygon``
  on the error's ``reason``), because RAS Mapper joins and triangulates such
  rings in a way that cannot be reproduced as a general rule. Exceptions, each
  within its measured scope: one strictly contained ring in a constant
  ``SetValue`` polygon, two disjoint constant rectangles, and a constant
  rectangle followed by a disjoint oblique parallelogram.
* Shape-Z polygons, unless the engine advertises the single-ring form.
* Boundary elevations sampled from the terrain (a polygon with boundary
  elevations, no control point outside its ring within Elev Pt Tolerance and no
  stored profile; for the ``"6.6"`` rule also with a stored profile), unless
  the caller opts in to terrain-sampled boundaries.
* Named ground lines with a NaN template; with control points, unless the
  engine advertises joined-centerline controls (``"7.0.1"`` rule); and under
  the ``"6.6"`` and ``"6.7"`` rules, unless the engine advertises the measured
  legacy transition for that exact release.
* A NaN Top Width with a finite Max Reach.

``hecras_version`` is the engine rule that reproduces a HEC-RAS release's
export: ``"7.0.1"`` (HEC-RAS 7.0, 7.0.1 and 7.0.2), ``"6.6"`` (6.6; the engine
skips ground lines whose Max Reach is not wider than one cell) or ``"6.7"``
(6.7 betas, engines that advertise it: the 6.6 rule with stored-profile
boundary elevations as 7.0.1). :func:`hecras_version_for` maps a release to its
rule, from the engine's advertised ``hecras_versions`` table when there is one,
else from :data:`HECRAS_RELEASE_RULES`. Any other release (before 6.6, after
7.0.2) is refused with reason :data:`UNQUALIFIED_HECRAS_VERSION`.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

import numpy as np

from .errors import FimUnsupportedError

logger = logging.getLogger(__name__)

GROUND_LINE_TYPES = ("SetValue", "SetIfHigher", "SetIfLower", "Add")
AREA_TYPES = ("SetValue", "SetIfHigher", "SetIfLower", "Add")
ELLIPSE_TYPES = ("SetValue", "SetIfHigher", "SetIfLower")
AFFINE_SHAPE_DATASETS = {
    "Rectangle": ("Rectangles", 5), "Triangle": ("Triangles", 9), "Pier": ("Piers", 15),
    "Tree": ("Trees", 8),
}
LENGTH_UNITS = ("feet", "meters")
#: Refusal reason code for a polygon feature with more than one ring.
MULTI_RING_POLYGON = "multi_ring_polygon"
#: Engine rules (request ``hecras_version`` values) the reader stages for.
HECRAS_VERSIONS = ("7.0.1", "6.6", "6.7")
#: HEC-RAS releases qualified for the native route, and the engine rule each
#: takes with an engine that advertises no ``hecras_versions`` table
#: (Fast-Map 0.18.0, which has the 7.0.1 and 6.6 rules only). Measured in the
#: per-release qualification of 2026-11-12: 7.0 and 7.0.2 render every form
#: exactly as 7.0.1; the 6.7 betas exactly as 6.6 on every form the 6.6 rule
#: accepts; 6.5 and earlier match neither rule.
HECRAS_RELEASE_RULES = {
    "6.6": "6.6", "6.7": "6.6", "7.0": "7.0.1", "7.0.1": "7.0.1", "7.0.2": "7.0.1",
}
#: Refusal reason code for a HEC-RAS release without a qualified engine rule.
UNQUALIFIED_HECRAS_VERSION = "unqualified_hecras_version"


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).decode("utf-8", "replace").rstrip("\x00")
    if isinstance(value, np.ndarray) and value.shape == ():
        return _text(value[()])
    return str(value)


def _field(row, name):
    names = row.dtype.names or ()
    if name not in names:
        return None
    return row[name]


def _float(row, name) -> float:
    value = _field(row, name)
    if value is None:
        return float("nan")
    return float(value)


def _nullable(value, what: str) -> Optional[float]:
    """A stored float as JSON: NaN becomes ``None``; infinities are refused."""
    value = float(value)
    if np.isnan(value):
        return None
    if not np.isfinite(value):
        raise FimUnsupportedError(f"{what} is {value!r}")
    return value


def _flag(row, name) -> bool:
    value = _field(row, name)
    return bool(int(value)) if value is not None else False


def _control_points(group, name) -> list:
    """The layer's ``Control Points`` as ``{x, y, elevation}`` (NaN = ``None``)."""
    import h5py

    cp = group.get("Control Points")
    if not isinstance(cp, h5py.Group):
        return []
    points = cp.get("Points")
    if not isinstance(points, h5py.Dataset) or points.shape[0] == 0:
        return []
    xy = np.asarray(points[()], dtype=float)
    if xy.ndim != 2 or xy.shape[1] < 2:
        raise FimUnsupportedError(f"modification {name!r}: unexpected Control Points layout {xy.shape}")
    attrs = cp.get("Attributes")
    if not isinstance(attrs, h5py.Dataset) or "Elevation" not in (attrs.dtype.names or ()):
        raise FimUnsupportedError(f"modification {name!r}: control points without an Elevation attribute")
    elevations = np.asarray(attrs["Elevation"], dtype=np.float32)
    if len(elevations) != len(xy):
        raise FimUnsupportedError(
            f"modification {name!r}: {len(xy)} control points but {len(elevations)} elevations"
        )
    if not np.isfinite(xy[:, :2]).all() or np.isinf(elevations).any():
        raise FimUnsupportedError(f"modification {name!r}: non-finite control point")
    return [
        {"x": float(x), "y": float(y), "elevation": None if np.isnan(e) else float(e)}
        for (x, y), e in zip(xy[:, :2], elevations)
    ]


def _parts(info, parts, i, what):
    start, _count, part_start, part_count = (int(v) for v in info[i])
    if part_count != 1:
        raise FimUnsupportedError(f"{what}: {part_count} parts (only single-part features are qualified)")
    offset, n = (int(v) for v in parts[part_start])
    return start + offset, n


def _profiles(group, count, name) -> list:
    """Per-feature ``[station, elevation]`` lists from ``Profile Info/Values``.

    RAS Mapper needs both datasets; without either every profile is empty.
    """
    if "Profile Info" not in group or "Profile Values" not in group:
        return [[] for _ in range(count)]
    pinfo = np.asarray(group["Profile Info"][()])
    pvalues = np.asarray(group["Profile Values"][()], dtype=np.float32)
    if pinfo.ndim != 2 or pinfo.shape[1] < 2 or len(pinfo) != count:
        raise FimUnsupportedError(
            f"modification {name!r}: Profile Info has {len(pinfo)} rows for {count} features"
        )
    profiles = []
    for row in pinfo:
        p0, pn = int(row[0]), int(row[1])
        values = np.asarray(pvalues[p0:p0 + pn, :2], dtype=float)
        if len(values) != pn or not np.isfinite(values).all():
            raise FimUnsupportedError(f"modification {name!r}: invalid or non-finite stored profile")
        profiles.append(values.tolist())
    return profiles


def _chunked_foot_channel(group, source_path):
    import rasterio
    from rasterio.crs import CRS
    from rasterio.errors import CRSError

    # A contiguous replacement point table made the native loader ignore the
    # channel. Only admit the dataset layout of the positive native controls.
    tables = ("Attributes", "Polyline Info", "Polyline Parts", "Polyline Points",
              "Profile Info", "Profile Values")
    if any(name not in group or group[name].compression != "gzip" for name in tables):
        return False
    wkt = _text(group.file.attrs.get("Projection"))
    if not wkt:
        return False
    try:
        crs = CRS.from_wkt(wkt)
        if not crs.is_projected or abs(crs.linear_units_factor[1] - 1200 / 3937) >= 1e-12:
            return False
        if source_path is not None:
            with rasterio.open(source_path) as source:
                return source.crs is None or source.crs == crs
        return True
    except CRSError:
        return False


def _four_foot_epsg2275_source(source_path):
    import rasterio

    if source_path is None:
        return False
    with rasterio.open(source_path) as source:
        return source.crs is not None and source.crs.to_epsg() == 2275 and source.res == (4., 4.)


def _validate_legacy_named_levee(layer, source_path):
    message = (f"modification {layer['name']!r}: legacy named systems require two joined "
               "two-vertex SetIfHigher levees in a full 4-ft EPSG:2275 export")
    features = layer["features"]
    controls = layer.get("control_points", [])
    if (source_path is None or layer["length_units"] != "feet" or layer["subtype"] != "levee"
            or len(features) != 2 or len(controls) > 1):
        raise FimUnsupportedError(message)
    if not _four_foot_epsg2275_source(source_path):
        raise FimUnsupportedError(message)
    for f in features:
        if (len(f["points"]) != 2 or len(f["profile"]) < 2 or f["elevation_type"] != "SetIfHigher"
                or f["profile"][0][0] != 0 or any(a[0] >= b[0] for a, b in zip(f["profile"], f["profile"][1:]))
                or not f["system_name"] or f["transition_percent"] is None or f["elev_pt_tolerance"] is None
                or not 0 <= f["transition_percent"] <= 1 or f["elev_pt_tolerance"] < 0
                or not 0 < f["top_width"] < f["max_reach"] or not 0 < f["left_slope"] == f["right_slope"]):
            raise FimUnsupportedError(message)
    a, b = features
    if (len(a["profile"]) > 3 or len(b["profile"]) != 2 or (controls and len(a["profile"]) != 2)
            or any(a[key] != b[key] for key in ("system_name", "max_reach", "left_slope", "elev_pt_tolerance"))
            or a["top_width"] == b["top_width"]):
        raise FimUnsupportedError(message)
    start, junction = np.asarray(a["points"])
    following, end = np.asarray(b["points"])
    if np.linalg.norm(junction - following) >= 60 or np.linalg.norm(start - end) < 60:
        raise FimUnsupportedError(message)
    if controls:
        point = controls[0]
        segment = junction - start
        delta = np.asarray([point["x"], point["y"]]) - start
        fraction = np.dot(delta, segment) / np.dot(segment, segment)
        if (point["elevation"] is None or not 0 < fraction < 1
                or np.linalg.norm(delta - fraction * segment) > a["elev_pt_tolerance"]):
            raise FimUnsupportedError(message)


def _ground_line_layer(
    name, group, priority, length_units, hecras_version, *, can_use_short_ground_profiles=False,
    can_sample_ground_line_ends=False, can_use_named_ground_controls=False, can_normalize_ground_vertices=False,
    ground_vertex_source=None, can_use_legacy_named_ground=False,
) -> dict:
    subtype = _text(group.attrs.get("Subtype", b"")).strip()
    if subtype not in ("Levee", "Channel"):
        raise FimUnsupportedError(
            f"modification {name!r}: ground-line subtype {subtype!r} (RAS Mapper reclassifies "
            "unknown subtypes from slope signs; not qualified)"
        )
    control_points = _control_points(group, name)
    attrs = group["Attributes"][()]
    info = group["Polyline Info"][()]
    parts = group["Polyline Parts"][()]
    points = group["Polyline Points"][()]
    profiles = _profiles(group, len(attrs), name)
    normalize_channels = (
        can_normalize_ground_vertices and subtype == "Channel" and not control_points
        and length_units == "feet" and hecras_version in ("6.6", "7.0.1")
    )
    vertex_layout_ok = None
    features = []
    for i, row in enumerate(attrs):
        what = f"modification {name!r} feature {i}"
        system_name = _text(_field(row, "System Name")).strip()
        et = _text(_field(row, "Elevation Type"))
        if et not in GROUND_LINE_TYPES:
            raise FimUnsupportedError(f"{what}: ground-line elevation type {et!r} is not qualified")
        start, n = _parts(info, parts, i, what)
        xy = np.asarray(points[start:start + n, :2], dtype=float)
        profile = profiles[i]
        if not np.isfinite(xy).all() or len(xy) != n:
            raise FimUnsupportedError(f"{what}: invalid or non-finite geometry")
        repeated = np.flatnonzero(np.all(np.diff(xy, axis=0) == 0, axis=1))
        normalize = False
        if (n == 1 or len(repeated)) and normalize_channels and not system_name and et in ("SetIfLower", "SetValue"):
            if vertex_layout_ok is None:
                vertex_layout_ok = _chunked_foot_channel(group, ground_vertex_source)
            normalize = vertex_layout_ok and all(
                np.isfinite(_float(row, col)) for col in ("Top Width", "Left Slope", "Right Slope", "Max Reach")
            )
        if n < 2:
            if n == 1 and normalize and len(profile) in (0, 2):
                # A genuine one-point feature contributes no ribbon, even with
                # a saved profile. Other features in its layer still render.
                continue
            raise FimUnsupportedError(f"{what}: needs >= 2 vertices")
        if system_name and len(profile) < 2:
            raise FimUnsupportedError(f"{what}: named ground line needs at least two stored profile stations")
        if not control_points and len(profile) < 2:
            short_profile = (
                can_use_short_ground_profiles
                and length_units == "feet"
                and hecras_version in ("6.6", "7.0.1")
            )
            if profile and not short_profile:
                raise FimUnsupportedError(f"{what}: one stored profile station is not qualified")
            if not profile and not (short_profile and can_sample_ground_line_ends):
                raise FimUnsupportedError(
                    f"{what}: no stored profile and no control points (RAS Mapper samples the "
                    "terrain at the line ends; not qualified)"
                )
        if len(repeated):
            if not (normalize and n > 2 and len(profile) == 2 and len(repeated) == 1):
                raise FimUnsupportedError(f"{what}: repeated vertex")
            # A zero-length segment adds no station distance. Preserve the
            # saved Float32 stations, including any difference from XY length.
            xy = np.delete(xy, repeated[0] + 1, axis=0)
        template = {
            key: _nullable(_float(row, column), f"{what}: {column}")
            for key, column in (("top_width", "Top Width"), ("left_slope", "Left Slope"),
                                ("right_slope", "Right Slope"), ("max_reach", "Max Reach"))
        }
        if template["top_width"] is None and template["max_reach"] is not None:
            raise FimUnsupportedError(
                f"{what}: a NaN Top Width with a finite Max Reach makes the RAS Mapper export fail"
            )
        tolerance = _nullable(_float(row, "Elev Pt Tolerance"), f"{what}: Elev Pt Tolerance")
        if system_name:
            reason = None
            if control_points and not (can_use_named_ground_controls or can_use_legacy_named_ground):
                reason = "in a layer with control points"
            elif control_points and (tolerance is None or tolerance < 0):
                reason = "with an invalid control-point distance tolerance"
            elif any(value is None for value in template.values()):
                reason = "with a NaN template value"
            elif hecras_version in ("6.6", "6.7") and not can_use_legacy_named_ground:
                reason = f"under HEC-RAS {hecras_version} (its system path differs)"
            if reason:
                raise FimUnsupportedError(
                    f"{what}: named ground line (System Name {system_name!r}) {reason} is not qualified"
                )
        transition = _field(row, "Transition Percent")
        features.append({
            "elevation_type": et,
            **template,
            "points": xy.tolist(),
            "profile": profile,
            "system_name": system_name,
            "transition_percent": 0.0 if transition is None
            else _nullable(transition, f"{what}: Transition Percent"),
            "elev_pt_tolerance": tolerance,
        })
    layer = {"kind": "ground_line", "name": name, "priority": priority,
             "subtype": subtype.lower(), "length_units": length_units, "features": features}
    if control_points:
        layer["control_points"] = control_points
    if hecras_version in ("6.6", "6.7") and any(f["system_name"] for f in features):
        _validate_legacy_named_levee(layer, ground_vertex_source)
    return layer


def _z_column(dataset) -> Optional[int]:
    """Index of the ``Z`` column of a feature points dataset, if any."""
    width = dataset.shape[1] if dataset.ndim == 2 else 0
    if width == 4:
        return 2  # X, Y, Z, M
    if width == 3:
        names = [_text(c).strip().upper() for c in np.atleast_1d(dataset.attrs.get("Column", []))]
        if len(names) == 3 and names[2] == "Z":
            return 2
    return None


def _inside_ring(ring, x, y) -> bool:
    """Even-odd point-in-ring test, as the engine's ``point_in_rings``."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _ring_distance(ring, x, y) -> float:
    """Shortest distance from ``(x, y)`` to the closed ring's segments."""
    pts = np.asarray(ring, dtype=float)
    if not np.array_equal(pts[0], pts[-1]):
        pts = np.vstack([pts, pts[:1]])
    a, b = pts[:-1], pts[1:]
    d = b - a
    q = np.array([x, y], dtype=float)
    length2 = (d * d).sum(axis=1)
    safe = np.where(length2 > 0, length2, 1.0)
    t = np.where(length2 > 0, ((q - a) * d).sum(axis=1) / safe, 0.0)
    t = np.clip(t, 0.0, 1.0)
    nearest = a + d * t[:, None]
    return float(np.sqrt(((nearest - q) ** 2).sum(axis=1)).min())


def _perimeter_control_points(ring, control_points, shape_z, tolerance) -> int:
    """Control points that set a polygon's boundary elevations in the engine.

    A point with an elevation, outside the ring (inside points are mass
    points) and within the feature's Elev Pt Tolerance (binary32) of the
    perimeter; none when the polygon uses shapefile Z.
    """
    if shape_z or not control_points:
        return 0
    tol = float(np.float32(tolerance))
    if np.isnan(tol):
        return 0
    count = 0
    for c in control_points:
        if c["elevation"] is None or _inside_ring(ring, c["x"], c["y"]):
            continue
        if _ring_distance(ring, c["x"], c["y"]) <= tol:
            count += 1
    return count


def _has_cell_center_on_edge(source_path, rings) -> bool:
    """Whether a cell center of the north-up source lies on an edge of ``rings``."""
    import rasterio

    with rasterio.open(source_path) as source:
        to_cell = ~source.transform
    for ring in rings:
        # Cell coordinates with centers on whole numbers.
        cells = [tuple(v - 0.5 for v in to_cell * tuple(point)) for point in ring]
        for (x0, y0), (x1, y1) in zip(cells, cells[1:]):
            if abs(y1 - y0) < abs(x1 - x0):
                x0, y0, x1, y1 = y0, x0, y1, x1
            if y0 == y1:
                continue
            low, high = sorted((y0, y1))
            rows = np.arange(np.ceil(low - 1e-6), np.floor(high + 1e-6) + 1)
            columns = x0 + (rows - y0) * (x1 - x0) / (y1 - y0)
            if np.any(np.abs(columns - np.round(columns)) < 1e-6):
                return True
    return False


def _multi_ring_refusal(what: str, count: int) -> FimUnsupportedError:
    return FimUnsupportedError(
        f"{what}: multi-ring polygon ({count} rings: a hole or separate/overlapping "
        f"parts) is not qualified [reason: {MULTI_RING_POLYGON}]; use the RAS Mapper export",
        reason=MULTI_RING_POLYGON,
    )


def _is_oblique_parallelogram(ring) -> bool:
    """Check the four ordered vertices of a closed quadrilateral exactly."""
    (x0, y0), (x1, y1), (x2, y2), (x3, y3), _ = ring
    ux, uy = x1 - x0, y1 - y0
    vx, vy = x2 - x1, y2 - y1
    return (
        (ux, uy) == (x2 - x3, y2 - y3)
        and (vx, vy) == (x3 - x0, y3 - y0)
        and ux * vy != uy * vx
        and ux * vx != -uy * vy
    )


def _matches_constant_rectangle_profile(ring, profile, elevation) -> bool:
    """Check the saved inactive profile at every vertex of an axis-aligned ring."""
    if len(profile) != len(ring):
        return False
    stations, elevations = np.asarray(profile).T
    edge_lengths = np.abs(np.diff(ring, axis=0)).sum(axis=1)
    perimeter_stations = np.r_[0., np.cumsum(edge_lengths, dtype=np.float32)]
    return np.all(elevations == elevation) and np.array_equal(stations, perimeter_stations)


def _polygon_layer(name, group, priority, length_units, hecras_version, *,
                   should_sample_terrain_boundaries=False, can_use_shape_z=False,
                   can_use_nested_polygon_holes=False, can_use_disjoint_rectangles=False,
                   can_use_disjoint_rectangle_parallelogram=False,
                   source_path=None) -> dict:
    control_points = _control_points(group, name)
    attrs = group["Attributes"][()]
    info = group["Polygon Info"][()]
    parts = group["Polygon Parts"][()]
    points_ds = group["Polygon Points"]
    points = points_ds[()]
    z_column = _z_column(points_ds)
    profiles = _profiles(group, len(attrs), name)
    features = []
    for i, row in enumerate(attrs):
        what = f"modification {name!r} feature {i}"
        et = _text(_field(row, "Elevation Type"))
        if et not in AREA_TYPES:
            raise FimUnsupportedError(f"{what}: polygon elevation type {et!r} is not qualified")
        elevation = _float(row, "Elevation Value")
        if np.isnan(elevation):
            logger.warning("%s: Elevation Value is NaN; RAS Mapper skips the feature", what)
            continue
        if not np.isfinite(elevation):
            raise FimUnsupportedError(f"{what}: non-finite elevation")
        generate = _flag(row, "Generate Boundary Elevations")
        shape_z = _flag(row, "Use ShapeFile Z Elevations")
        if shape_z and not generate and (
            not can_use_shape_z or points_ds.ndim != 2 or points_ds.shape[1] != 3 or z_column != 2
        ):
            raise FimUnsupportedError(f"{what}: polygons with shapefile Z elevations are not qualified")
        start, _count, part_start, part_count = (int(v) for v in info[i])
        # Native constant polygons can retain an inactive perimeter profile.
        constant_pair = part_count == 2 and et == "SetValue" and not generate and not shape_z and not control_points
        nested = constant_pair and can_use_nested_polygon_holes
        profile = profiles[i]
        rectangle_pair = can_use_disjoint_rectangles and not profile
        parallelogram_pair = can_use_disjoint_rectangle_parallelogram and z_column is None
        disjoint = (
            constant_pair and (rectangle_pair or parallelogram_pair)
            and length_units == "feet" and hecras_version in ("6.6", "7.0.1")
        )
        if part_count > 1 and not (nested or disjoint):
            raise _multi_ring_refusal(what, part_count)
        rings, vertex_z = [], []
        for j in range(part_count):
            offset, n = (int(v) for v in parts[part_start + j])
            block = np.asarray(points[start + offset:start + offset + n], dtype=float)
            ring = block[:, :2]
            if n < 3 or len(ring) != n or not np.isfinite(ring).all():
                raise FimUnsupportedError(f"{what}: invalid ring")
            rings.append(ring.tolist())
            if z_column is not None:
                vertex_z.extend(block[:, z_column].tolist())
        second_footprint = None
        if nested or disjoint:
            from shapely.geometry import Polygon

            first, second = map(Polygon, rings)
            if not first.is_valid or not second.is_valid:
                raise _multi_ring_refusal(what, part_count)
            if nested and first.contains_properly(second):
                rings.pop()
            elif (disjoint and first.disjoint(second)
                  and all(len(ring) == 5 and ring[0] == ring[-1] for ring in rings)
                  and first.equals(first.envelope)
                  and ((rectangle_pair and second.equals(second.envelope))
                       or (parallelogram_pair and _is_oblique_parallelogram(rings[1])
                           and (not profile or _matches_constant_rectangle_profile(rings[0], profile, elevation))))
                  and all(group[name].compression == "gzip"
                          for name in ("Attributes", "Polygon Points", "Polygon Parts", "Polygon Info"))
                  and _four_foot_epsg2275_source(source_path)):
                # RAS Mapper keeps the first ring and replaces the second
                # ring's first edge by a path through the first ring's start.
                # The resulting ring can cross itself; its edges are inclusive.
                second = rings.pop()
                second_footprint = [rings[0][0], *second[1:], rings[0][0]]
                # Whether RAS Mapper includes a center on such an edge follows
                # no rule found so far: measured differences reach 6 ft.
                if _has_cell_center_on_edge(source_path, [rings[0], second_footprint]):
                    raise _multi_ring_refusal(what, part_count)
            else:
                raise _multi_ring_refusal(what, part_count)
        if generate and not should_sample_terrain_boundaries and part_count == 1 and not _perimeter_control_points(
                rings[0], control_points, shape_z, _float(row, "Elev Pt Tolerance")):
            # As the engine decides: only a control point outside the ring and
            # within Elev Pt Tolerance sets a boundary elevation; one inside the
            # ring is a mass point.
            if hecras_version == "6.6":
                raise FimUnsupportedError(
                    f"{what}: HEC-RAS 6.6 samples boundary elevations from the terrain when no "
                    "control point lies outside the ring within Elev Pt Tolerance (not qualified)"
                )
            if not profile:
                raise FimUnsupportedError(
                    f"{what}: boundary elevations sampled from the terrain (no stored profile, "
                    "no control point outside the ring within Elev Pt Tolerance) are not qualified"
                )
        feature = {
            "elevation_type": et,
            "elevation": elevation,
            "rings": rings,
            "generate_boundary": generate,
            "use_shape_z": shape_z,
            "profile": [] if second_footprint is not None else profile,
            "elev_pt_tolerance": _nullable(_float(row, "Elev Pt Tolerance"), f"{what}: Elev Pt Tolerance"),
        }
        if shape_z:
            # RAS Mapper ignores vertex Z with boundary elevations on, but the
            # engine expects one value per vertex of a shape-Z ring.
            if part_count != 1 or len(vertex_z) != len(rings[0]) or not np.isfinite(vertex_z).all():
                raise FimUnsupportedError(f"{what}: shapefile Z flag without one finite Z per vertex")
            feature["vertex_z"] = vertex_z
        features.append(feature)
        if second_footprint is not None:
            features.append({**feature, "rings": [second_footprint]})
    layer = {"kind": "polygon", "name": name, "priority": priority,
             "length_units": length_units, "features": features}
    if control_points:
        layer["control_points"] = control_points
    return layer


def _ellipse_layer(name, group, priority) -> dict:
    attrs = group["Attributes"][()]
    circles = np.asarray(group["Circles"][()], dtype=float)
    if circles.ndim != 2 or circles.shape[1] != 5 or len(circles) != len(attrs):
        raise FimUnsupportedError(f"modification {name!r}: unexpected Circles layout {circles.shape}")
    features = []
    for i, (row, (cx, cy, rx, ry, rot)) in enumerate(zip(attrs, circles)):
        what = f"modification {name!r} feature {i}"
        et = _text(_field(row, "Elevation Type"))
        if et not in ELLIPSE_TYPES:
            raise FimUnsupportedError(f"{what}: ellipse elevation type {et!r} is not qualified")
        elevation = _float(row, "Elevation Value")
        if np.isnan(elevation):
            logger.warning("%s: Elevation Value is NaN; RAS Mapper skips the feature", what)
            continue
        if not (np.isfinite([cx, cy, rx, ry, rot, elevation]).all() and rx > 0 and ry > 0):
            raise FimUnsupportedError(f"{what}: invalid ellipse")
        features.append({"elevation_type": et, "elevation": elevation,
                         "center": [cx, cy], "radius_x": rx, "radius_y": ry,
                         "rotation": rot})
    return {"kind": "ellipse", "name": name, "priority": priority, "features": features}


def _affine_shape_layer(name, group, priority, kind, can_use_pier_noses=False) -> dict:
    """Stage a native affine shape table and its elevation modes."""
    import h5py

    dataset_name, width = AFFINE_SHAPE_DATASETS[kind]
    geometry = group.get(dataset_name)
    attrs = group["Attributes"]
    fields = attrs.dtype.fields or {}
    if ("Elevation Type" not in fields or "Elevation Value" not in fields
            or fields["Elevation Type"][0].kind != "S"
            or fields["Elevation Type"][0].itemsize != 11
            or fields["Elevation Value"][0].kind != "f"
            or fields["Elevation Value"][0].itemsize != 4):
        raise FimUnsupportedError(f"modification {name!r}: unexpected {kind} Attributes layout")
    if (not isinstance(geometry, h5py.Dataset)
            or geometry.shape != (len(attrs), width)
            or geometry.dtype.kind != "f" or geometry.dtype.itemsize != 8):
        raise FimUnsupportedError(f"modification {name!r}: unexpected {dataset_name} layout")
    features = []
    elevation_fields = attrs.fields(("Elevation Type", "Elevation Value"))
    for i, shape in enumerate(geometry):
        what = f"modification {name!r} feature {i}"
        row = elevation_fields[i]
        elevation = _float(row, "Elevation Value")
        if np.isnan(elevation):
            logger.warning("%s: Elevation Value is NaN; RAS Mapper skips the feature", what)
            continue
        et = _text(_field(row, "Elevation Type"))
        if et not in ELLIPSE_TYPES:
            raise FimUnsupportedError(f"{what}: {kind} elevation type {et!r} is not qualified")
        if not np.isfinite(elevation) or not np.isfinite(shape).all():
            raise FimUnsupportedError(f"{what}: non-finite {kind} geometry or elevation")
        if not -360.0 <= shape[-1] <= 360.0:
            raise FimUnsupportedError(f"{what}: rotation must be within -360 to 360 degrees")
        feature = {"elevation_type": et, "elevation": elevation,
                   "center": shape[:2].tolist(), "rotation": float(shape[-1])}
        if kind == "Tree":
            if shape[4] != 0:
                raise FimUnsupportedError(f"{what}: Tree requires a rectangular trunk")
            if np.any(shape[[2, 3, 5, 6]] <= 0):
                raise FimUnsupportedError(f"{what}: invalid Tree dimensions")
            feature.update(diameter=float(shape[2]), length=float(shape[3]),
                           root_length=float(shape[5]), root_width=float(shape[6]))
        elif kind != "Triangle":
            if kind == "Pier" and np.any(shape[4:14] != 0):
                if not can_use_pier_noses:
                    raise FimUnsupportedError(f"{what}: Pier with a nose is not qualified")
                for end, index in (("top", 7), ("bottom", 12)):
                    length, nose_type = shape[index:index + 2]
                    if length < 0 or (length > 0 and nose_type not in (0, 1)):
                        raise FimUnsupportedError(f"{what}: invalid Pier {end} nose")
                    if length > 0:
                        feature[end] = {"kind": "ellipse" if nose_type == 0 else "triangle",
                                        "length": float(length)}
            if np.any(shape[2:4] <= 0):
                raise FimUnsupportedError(f"{what}: invalid {kind} dimensions")
            feature.update(width=float(shape[2]), height=float(shape[3]))
        else:
            # Native writers include the separate rotation pivot even though
            # the Triangles column description lists only vertices and angle.
            vertices = shape[2:8].reshape(3, 2)
            a, b = vertices[1:] - vertices[0]
            area_twice = float(a[0]) * float(b[1]) - float(a[1]) * float(b[0])
            if not np.isfinite(area_twice) or area_twice == 0:
                raise FimUnsupportedError(f"{what}: degenerate Triangle")
            feature["vertices"] = vertices.tolist()
        features.append(feature)
    return {"kind": kind.lower(), "name": name, "priority": priority, "features": features}


def _encroachment_results(name, group) -> list:
    """The two results files an encroachment layer references, resolved."""
    results = []
    for field in ("BaseResultsSourceFilename", "ResultsSourceFilename"):
        reference = _text(group.attrs.get(field, b""))
        if not reference:
            raise FimUnsupportedError(f"modification {name!r}: missing {field} for cached encroachment")
        path = Path(group.file.filename).parent / reference.replace("\\", "/")
        results.append(path.resolve())
    return results


def encroachment_results(terrain_hdf, layer_name: str) -> list:
    """The results files referenced by encroachment layer ``layer_name``."""
    import h5py

    with h5py.File(Path(terrain_hdf), "r") as hdf:
        return _encroachment_results(layer_name, hdf["Modifications"][layer_name])


def _encroachment_layer(name, group, priority, can_prepare: bool) -> dict:
    """Stage a cached TIN or a request to prepare it from native results."""
    import h5py

    results = _encroachment_results(name, group)
    attrs = group["Attributes"]
    if not isinstance(attrs, h5py.Dataset) or attrs.shape != (1,) or (
        _text(_field(attrs[0], "Elevation Type")) != "SetIfHigher"
    ):
        raise FimUnsupportedError(f"modification {name!r}: encroachment needs one SetIfHigher feature")
    staged = {"kind": "encroachment_polygon", "name": name, "priority": priority, "features": []}
    if any(path.exists() for path in results):
        if not can_prepare:
            raise FimUnsupportedError(
                f"modification {name!r}: result-backed encroachment requires native TIN generation"
            )
        if not all(path.is_file() for path in results):
            raise FimUnsupportedError(
                f"modification {name!r}: result-backed encroachment requires both results files"
            )
        return {**staged, "native_results": list(dict.fromkeys(results))}

    info, points, triangles = (group.get(key) for key in ("TIN Info", "TIN Points", "TIN Triangles"))
    if any(not isinstance(dataset, h5py.Dataset) or dataset.ndim != 2
           for dataset in (info, points, triangles)):
        raise FimUnsupportedError(f"modification {name!r}: missing cached encroachment TIN")
    if (info.shape != (1, 4) or info.dtype.kind != "i" or info.dtype.itemsize != 4
            or points.shape[1] != 3 or points.shape[0] < 3
            or points.dtype.kind != "f" or points.dtype.itemsize != 8
            or triangles.shape[1] != 3 or triangles.shape[0] == 0
            or triangles.dtype.kind != "i" or triangles.dtype.itemsize != 4
            or info[0].tolist() != [0, points.shape[0], 0, triangles.shape[0]]):
        raise FimUnsupportedError(f"modification {name!r}: unexpected or empty cached encroachment TIN")
    # RAS Mapper loads features from the polygon tables; without them it ignores
    # the TIN and exports the unmodified terrain.
    polygons = [group.get(key) for key in ("Polygon Info", "Polygon Parts", "Polygon Points")]
    if any(not isinstance(dataset, h5py.Dataset) or dataset.ndim == 0 or len(dataset) == 0
           for dataset in polygons):
        raise FimUnsupportedError(
            f"modification {name!r}: the encroachment has no stored polygon, so RAS Mapper "
            "does not apply its cached TIN")
    xyz, indices = points[()], triangles[()]
    if not np.isfinite(xyz).all() or np.any(indices < 0) or np.any(indices >= len(xyz)):
        raise FimUnsupportedError(f"modification {name!r}: invalid cached encroachment TIN")
    staged["features"].append({"points": xyz.tolist(), "triangles": indices.tolist()})
    return staged


def project_length_units(terrain_hdf, rasmap_path=None, ras_object=None) -> str:
    """RAS Mapper's unit system for a terrain: ``"feet"`` or ``"meters"``.

    The units of :func:`resolve_length_units`, without their basis.
    """
    return resolve_length_units(terrain_hdf, rasmap_path, ras_object)[0]


def resolve_length_units(terrain_hdf, rasmap_path=None, ras_object=None) -> tuple:
    """RAS Mapper's unit system for a terrain, with the basis it came from.

    RAS Mapper densifies ground-line profiles every 100 ft, or 100/3.281 m in
    SI projects, by the project unit system (not by the terrain CRS). The
    project is ``ras_object``'s project file, else the ``.prj`` named like
    ``rasmap_path``, else the RAS project files beside the rasmap (or in the
    terrain's parent project folder). Units come from
    :meth:`RasPrj.get_project_units` (``SI Units``, ``English Units`` or
    ``SI Units=<bool>``). Defaults to feet when no project states its units.

    Returns:
        tuple: ``(units, basis)``: ``units`` is ``"feet"`` or ``"meters"``;
        ``basis`` is ``"project"`` when a project file states the units and
        ``"default"`` when none does and feet is assumed.

    Raises:
        FimUnsupportedError: Several candidate project files state different
            units and none is selected by ``ras_object`` or the rasmap name.
    """
    from ..RasPrj import RasPrj

    def units_of(prj) -> Optional[str]:
        prj = Path(prj)
        try:
            with prj.open("r", encoding="utf-8", errors="replace") as handle:
                if not handle.readline().startswith("Proj Title="):
                    return None  # ESRI projection files share the .prj suffix
        except OSError:
            return None
        units = RasPrj.get_project_units(prj)
        return None if units is None else ("meters" if units == "m" else "feet")

    selected = []
    prj_file = getattr(ras_object, "prj_file", None) if ras_object is not None else None
    if prj_file:
        selected.append(Path(prj_file))
    if rasmap_path is not None:
        selected.append(Path(rasmap_path).with_suffix(".prj"))
    for prj in selected:
        units = units_of(prj)
        if units is not None:
            return units, "project"
    folder = Path(rasmap_path).parent if rasmap_path is not None else Path(terrain_hdf).parent.parent
    found = {}
    for prj in sorted(folder.glob("*.prj")):
        units = units_of(prj)
        if units is not None:
            found[prj.name] = units
    if len(set(found.values())) > 1:
        raise FimUnsupportedError(
            f"project files in {folder.name} state different units {found}; pass ras_object "
            "or a rasmap named like its project"
        )
    if found:
        return next(iter(found.values())), "project"
    return "feet", "default"


def named_ground_release(version) -> Optional[str]:
    """Preserve a measured 6.7 beta label when the caller identifies its build."""
    if version is None:
        return None
    text = str(version).strip()
    if text.lower().endswith(".exe"):
        components = re.split(r"[\\/]", text)
        text = components[-2] if len(components) >= 2 else ""
    match = re.fullmatch(r"6\.7\s+Beta\s+([45])", text, flags=re.IGNORECASE)
    return f"6.7 Beta {match[1]}" if match else None


def project_named_ground_release(ras_object, release) -> Optional[str]:
    """The measured 6.7 beta build that ``ras_object`` identifies.

    The engine rule (``release``) drops the build label. It is read back from
    the project's version or its ``Ras.exe`` folder; a bare ``"6.7"`` names no
    measured build.
    """
    if ras_object is None or release != "6.7":
        return None
    for attr in ("ras_version", "ras_exe_path"):
        label = named_ground_release(getattr(ras_object, attr, None) or None)
        if label is not None:
            return label
    return None


def hecras_release(version) -> Optional[str]:
    """A HEC-RAS release label as ``"major.minor[.patch]"``, or ``None``.

    Reads release labels (``"6.6"``, ``"7.0.1"``), plan-file ``Program
    Version`` values (``"6.60"``, ``"7.00"``, ``"7.02"``), the dotted
    product form (``"7.00.0002"``), install folder names (``"6.7 Beta 5"``,
    a ``Ras.exe`` path) and tuples (``(6, 6, 0)``). A zero patch is dropped:
    ``"7.0.0"`` reads as ``"7.0"``.
    """
    if version is None:
        return None
    if isinstance(version, (tuple, list)):
        values = [int(v) for v in version]
        if len(values) < 2:
            return None
        major, minor, patch = values[0], values[1], values[2] if len(values) > 2 else 0
    else:
        text = str(version).strip()
        if text.lower().endswith(".exe"):
            text = re.split(r"[\\/]", text)[-2] if re.search(r"[\\/]", text) else ""
        match = re.search(r"(?<![\d.])(\d+)\.(\d+)(?:\.(\d+))?(?![\d.])", text)
        if match is None:
            return None
        major, minor_text, patch_text = int(match.group(1)), match.group(2), match.group(3)
        if patch_text is None and len(minor_text) == 2:
            # Plan files: 6.60 = 6.6, 7.02 = 7.0.2.
            minor, patch = int(minor_text[0]), int(minor_text[1])
        elif patch_text is None and len(minor_text) > 2:
            return None
        else:
            minor, patch = int(minor_text), int(patch_text or 0)
    return f"{major}.{minor}" if patch == 0 else f"{major}.{minor}.{patch}"


def release_rules(advertised=None) -> dict:
    """``{release: engine rule}`` for every HEC-RAS release with a native rule.

    ``advertised`` is the engine's ``effective_terrain.hecras_versions``
    record (``{label: rule}``). When it maps any release to a rule this
    reader stages, it replaces :data:`HECRAS_RELEASE_RULES`, so a newer
    engine's rules (for example ``"6.7"``) are used and an engine without the
    table keeps the Fast-Map 0.18.0 mapping.
    """
    table = {}
    if isinstance(advertised, dict):
        for label, rule in advertised.items():
            release = hecras_release(label)
            if release is not None and rule in HECRAS_VERSIONS:
                table[release] = rule
    return table or dict(HECRAS_RELEASE_RULES)


def _release_key(release: str) -> tuple:
    return tuple(int(v) for v in release.split("."))


def hecras_version_for(version, rules=None) -> str:
    """The engine ``hecras_version`` rule that reproduces a HEC-RAS release's export.

    HEC-RAS 7.0, 7.0.1 and 7.0.2 map to ``"7.0.1"``; 6.6 to ``"6.6"``; the
    6.7 betas to ``"6.7"`` when the engine advertises that rule, else
    ``"6.6"`` (see :func:`release_rules`). ``None`` gives ``"7.0.1"``.

    Args:
        version: A release label such as ``"6.6"``, ``"6.60"``, ``"6.7 Beta
            5"``, ``"7.0.1"``, ``"7.00"`` or a tuple ``(6, 6, 0)``.
        rules: Optional engine ``effective_terrain.hecras_versions`` record.

    Raises:
        FimUnsupportedError: Any other release (before 6.6, after 7.0.2, or
            unreadable), with ``reason`` :data:`UNQUALIFIED_HECRAS_VERSION`;
            such terrains take the RAS Mapper export.
    """
    if version is None:
        return "7.0.1"
    table = release_rules(rules)
    release = hecras_release(version)
    if release in table:
        return table[release]
    raise FimUnsupportedError(
        f"HEC-RAS {version!r} has no qualified native effective-terrain rule "
        f"(qualified releases: {', '.join(sorted(table, key=_release_key))}) "
        f"[reason: {UNQUALIFIED_HECRAS_VERSION}]; use the RAS Mapper export",
        reason=UNQUALIFIED_HECRAS_VERSION,
    )


def _program_versions(folder: Path) -> list:
    """``Program Version=`` values of the RAS plan and geometry files in ``folder``."""
    found = []
    for path in sorted(folder.glob("*.[pg][0-9][0-9]")):
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(400), handle):
                    if line.startswith("Program Version="):
                        found.append(line.split("=", 1)[1].strip())
                        break
        except OSError:
            continue
    return found


def project_hecras_version(terrain_hdf, rasmap_path=None, ras_object=None, rules=None) -> tuple:
    """Return the engine rule and how the project's release was resolved."""
    rule, basis, _ = project_hecras_version_context(terrain_hdf, rasmap_path, ras_object, rules)
    return rule, basis


def project_hecras_version_context(terrain_hdf, rasmap_path=None, ras_object=None,
                                   rules=None) -> tuple:
    """The engine rule and exact project release a terrain's modifications follow.

    Resolution: the initialized ``ras_object``'s HEC-RAS version (or its
    ``Ras.exe`` folder), else the newest ``Program Version`` of the plan and
    geometry files beside ``rasmap_path`` (or in the terrain's parent project
    folder), else 7.0.1 (basis ``"default"``, only when no version is found).
    A resolved release is mapped by :func:`hecras_version_for` with ``rules``.

    Returns:
        The engine rule, its basis, and the canonical HEC-RAS release label.

    Raises:
        FimUnsupportedError: The resolved release has no qualified rule
            (``reason`` :data:`UNQUALIFIED_HECRAS_VERSION`); the message
            names the basis.
    """
    def mapped(label, basis):
        try:
            return hecras_version_for(label, rules), basis, hecras_release(label)
        except FimUnsupportedError as exc:
            raise FimUnsupportedError(f"{exc} (from {basis})", reason=exc.reason) from exc

    if ras_object is not None:
        for attr in ("ras_version", "ras_exe_path"):
            value = getattr(ras_object, attr, None)
            if value:
                label = Path(str(value)).parent.name if attr == "ras_exe_path" else str(value)
                if re.search(r"\d+\.\d", label):
                    return mapped(label, f"ras_object.{attr} {label}")
    folders = []
    if rasmap_path is not None:
        folders.append(Path(rasmap_path).parent)
    folders.append(Path(terrain_hdf).parent.parent)
    for folder in folders:
        versions = _program_versions(folder)
        parsed = []
        for label in versions:
            match = re.search(r"(\d+)\.(\d)", label)
            if match:
                parsed.append(((int(match.group(1)), int(match.group(2))), label))
        if parsed:
            label = max(parsed)[1]
            return mapped(label, f"Program Version {label} in {folder.name}")
    return "7.0.1", "default", "7.0.1"


def has_layers(terrain_hdf) -> bool:
    """Whether ``terrain_hdf`` stores any layer the reader would stage or refuse.

    ``False`` only when :func:`read_layers` stages nothing (no
    ``/Modifications`` group, or only layers and features RAS Mapper skips);
    a refused layer counts as a layer.
    """
    try:
        return bool(read_layers(terrain_hdf, length_units="feet", hecras_version="7.0.1"))
    except FimUnsupportedError:
        return True


def read_layers(terrain_hdf, length_units: Optional[str] = "feet",
                hecras_version: str = "7.0.1", *,
                should_sample_terrain_boundaries: bool = False,
                can_use_shape_z: bool = False,
                can_use_short_ground_profiles: bool = False,
                can_use_named_ground_controls: bool = False,
                can_normalize_ground_vertices: bool = False,
                ground_vertex_source=None,
                can_use_legacy_named_ground: bool = False,
                named_beta_release: Optional[str] = None,
                supported_affine_shapes: tuple[str, ...] = (),
                can_use_cached_encroachment: bool = False,
                can_use_nested_polygon_holes: bool = False,
                can_use_disjoint_rectangles: bool = False,
                can_use_disjoint_rectangle_parallelogram: bool = False,
                can_prepare_levee: bool = False,
                can_prepare_encroachment: bool = False,
                can_use_pier_noses: bool = False) -> list:
    """Every modification layer of ``terrain_hdf`` as engine request layers.

    Args:
        terrain_hdf: RAS Mapper terrain HDF.
        length_units: RAS Mapper project unit system, ``"feet"`` or
            ``"meters"`` (see :func:`project_length_units`); set on every
            ground-line and polygon layer.
        hecras_version: An engine rule from :data:`HECRAS_VERSIONS` (see
            :func:`hecras_version_for`); forms the engine refuses under that
            rule are refused here.
        should_sample_terrain_boundaries: Stage polygons that require experimental
            terrain sampling when the calling engine advertises support.
        can_use_shape_z: Stage a single ring from the writer's explicit XYZ
            layout when the calling engine advertises that form.
        can_use_short_ground_profiles: Stage an unnamed single-part ground
            line with one stored station on the 6.6 or 7.0.1 rules. Staging an
            empty profile also requires one level-zero terrain source.
        can_normalize_ground_vertices: Normalize one duplicate or omit a one-point channel
            in a qualified factor-1 export. Stored profile stations are preserved.
        ground_vertex_source: Registered source TIFF for checking release-specific grid and CRS requirements.
        can_use_legacy_named_ground: Stage the measured legacy named levee form on its full factor-1 export.
        named_beta_release: Exact measured 6.7 beta build supplied by the caller.
        can_use_named_ground_controls: Stage named system controls for an
            engine that uses the 7.0.1 joined-centerline rule.
        supported_affine_shapes: Native HDF shape types the selected engine
            advertises, such as ``"Rectangle"`` or ``"Triangle"``.
        can_use_cached_encroachment: Stage one stored native surface without
            result files available to regenerate it.
        can_use_disjoint_rectangles: Stage two disjoint constant rectangle rings for a measured full export.
        can_use_disjoint_rectangle_parallelogram: Stage a constant axis-aligned rectangle
            followed by a disjoint oblique parallelogram for a measured full export.
        can_use_nested_polygon_holes: Normalize one strictly contained ring
            in a constant SetValue polygon to the native export footprint.
        can_prepare_levee: Return a request layer awaiting a version-matched
            native development TIN for a single supported cross-section system.
        can_prepare_encroachment: Return a request layer awaiting a native TIN
            from both referenced results files, when both are available.
        can_use_pier_noses: Stage the positive-length elliptic and triangular
            nose forms on a qualified full factor-1 export.

    Raises:
        FimUnsupportedError: a layer or feature is not a qualified form.
    """
    import h5py

    if length_units not in LENGTH_UNITS:
        raise ValueError(f"length_units must be one of {LENGTH_UNITS}")
    if hecras_version not in HECRAS_VERSIONS:
        raise ValueError(f"hecras_version must be one of {HECRAS_VERSIONS}")
    layers = []
    with h5py.File(Path(terrain_hdf), "r") as hdf:
        group = hdf.get("Modifications")
        if not isinstance(group, h5py.Group):
            return []
        can_sample_ground_line_ends = False
        if can_use_short_ground_profiles:
            sources = hdf.get("Terrain")
            can_sample_ground_line_ends = isinstance(sources, h5py.Group) and sum(
                isinstance(source, h5py.Group) and isinstance(source.get("0/Mask"), h5py.Dataset)
                for source in sources.values()
            ) == 1
        for name, layer in group.items():
            if not isinstance(layer, h5py.Group):
                raise FimUnsupportedError(f"modification {name!r} is not a group")
            kind = _text(layer.attrs.get("Type", b""))
            if kind == "Levee1" and not can_prepare_levee:
                raise FimUnsupportedError(f"modification {name!r}: type Levee1 is not qualified for this request")
            if (kind not in ("Levee", "Levee1", "Polygon", "Circle", "Encroachment Polygon")
                    and kind not in AFFINE_SHAPE_DATASETS):
                logger.warning(
                    "modification %r: Type %r is ignored by RAS Mapper (skipped)%s", name, kind,
                    "; ground lines must be Type=Levee with Subtype Channel" if kind == "Channel" else "",
                )
                continue
            if kind in AFFINE_SHAPE_DATASETS and kind not in supported_affine_shapes:
                raise FimUnsupportedError(f"modification {name!r}: engine does not advertise {kind} support")
            if kind == "Encroachment Polygon" and not can_use_cached_encroachment:
                raise FimUnsupportedError(f"modification {name!r}: cached encroachment is not qualified for this export")
            attrs = layer.get("Attributes")
            if attrs is not None and (not isinstance(attrs, h5py.Dataset) or attrs.ndim != 1):
                raise FimUnsupportedError(f"modification {name!r}: unexpected {kind} Attributes layout")
            if attrs is None or len(attrs) == 0:
                # RAS Mapper loads a layer without Attributes as empty.
                logger.warning(
                    "modification %r: %s; RAS Mapper loads it as an empty layer (skipped)", name,
                    "no Attributes table" if attrs is None else "empty Attributes table",
                )
                continue
            priority = layer.attrs.get("Priority")
            if priority is None:
                raise FimUnsupportedError(f"modification {name!r} has no Priority")
            priority = int(np.asarray(priority))
            if kind == "Levee":
                staged = _ground_line_layer(
                    name, layer, priority, length_units, hecras_version,
                    can_use_short_ground_profiles=can_use_short_ground_profiles,
                    can_sample_ground_line_ends=can_sample_ground_line_ends,
                    can_use_named_ground_controls=can_use_named_ground_controls,
                    can_normalize_ground_vertices=can_normalize_ground_vertices,
                    ground_vertex_source=ground_vertex_source,
                    can_use_legacy_named_ground=(
                        can_use_legacy_named_ground and (hecras_version == "6.6" or
                        (hecras_version == "6.7" and named_ground_release(named_beta_release) is not None))
                    ),
                )
            elif kind == "Levee1":
                xs = layer.get("Control Cross Sections/Attributes")
                if (length_units != "feet" or _text(layer.attrs.get("Subtype", b"")) != "Levee"
                        or not isinstance(attrs, h5py.Dataset) or attrs.shape != (1,)
                        or _text(_field(attrs[0], "Elevation Type")) != "SetIfHigher"
                        or not isinstance(xs, h5py.Dataset) or xs.ndim != 1
                        or not 2 <= len(xs) <= 256
                        or not {"Mod FID", "Cross Section Type"}.issubset(xs.dtype.names or ())
                        or any(row["Mod FID"] != 0 or _text(row["Cross Section Type"]) != "Trapezoidal"
                               for row in xs)):
                    raise FimUnsupportedError(
                        f"modification {name!r}: only one US customary SetIfHigher Levee1 "
                        "system with saved trapezoidal sections can be prepared"
                    )
                staged = {"kind": "prepared_levee", "name": name, "priority": priority,
                          "release": hecras_version, "features": []}
            elif kind == "Polygon":
                staged = _polygon_layer(
                    name, layer, priority, length_units, hecras_version,
                    should_sample_terrain_boundaries=should_sample_terrain_boundaries,
                    can_use_shape_z=can_use_shape_z,
                    can_use_nested_polygon_holes=can_use_nested_polygon_holes,
                    can_use_disjoint_rectangles=can_use_disjoint_rectangles,
                    can_use_disjoint_rectangle_parallelogram=can_use_disjoint_rectangle_parallelogram,
                    source_path=ground_vertex_source,
                )
            elif kind == "Circle":
                staged = _ellipse_layer(name, layer, priority)
            elif kind == "Encroachment Polygon":
                staged = _encroachment_layer(name, layer, priority, can_prepare_encroachment)
            else:
                staged = _affine_shape_layer(name, layer, priority, kind, can_use_pier_noses)
            if staged["features"] or kind == "Levee1" or "native_results" in staged:
                layers.append(staged)
    if len(layers) > 1 and any(
        layer["kind"] in ("prepared_levee", "encroachment_polygon") for layer in layers
    ):
        raise FimUnsupportedError("Levee1 and encroachment require one modification layer")
    priorities = [layer["priority"] for layer in layers]
    if len(set(priorities)) != len(priorities):
        raise FimUnsupportedError("modification layers share a Priority; application order is unproven")
    return layers
