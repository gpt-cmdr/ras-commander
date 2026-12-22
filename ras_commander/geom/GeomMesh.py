"""
GeomMesh - Headless 2D mesh generation, repair, and BC conflict resolution.

Provides headless (no-GUI) mesh generation via RasMapperLib.dll + pythonnet.
Replaces the need for RAS Mapper or RasProcess.exe for mesh operations.

Architecture: Text-First, Existing-HDF Workspace
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
The .g## plain text file is the sole persistent output and source of truth.
HEC-RAS preprocessing reads "Storage Area 2D Points= N" plus the XY seed
coordinates from text and regenerates the mesh — overriding any HDF content.

The HDF (.g##.hdf) is used only as a *temporary workspace*:
  - .NET RASGeometry loads geometry from HDF (perimeter, breaklines)
  - geom.Save() writes cell centers to HDF so we can bulk-read via h5py;
    _save_mesh() suppresses feature-table reloads around it, as RASMapper does
  - ras-commander does not generate .g##.hdf from .g## text; that remains
    a full HEC-RAS/Ras.exe responsibility

Production Workflow (generate)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
1. **Breakline spacing** — Read per-breakline CellSize Min/Max from .g01 text.
   Only overwrite if the caller explicitly passes bl_spacing_near/bl_spacing_far.
2. **Existing HDF validation** — Require a current .g##.hdf compiled by
   HEC-RAS/Ras.exe before any mesh-generation work begins.
3. **Containment gate** — Erode the exact compiled 2D perimeter inward by one
   base-cell spacing. Require every associated breakline and structure to be
   wholly covered by that admissible polygon. Valid refinement regions can
   touch or extend beyond the perimeter; the generator filters their points.
   The old region margin gate is available explicitly. Boundary
   condition lines are checked separately because they belong on the perimeter.
4. **Text → HDF sync** — Sync per-breakline spacing from text into the HDF so
   RegenerateMeshPoints (which reads HDF, not text) uses correct values.
5. **Load .NET geometry** — RASGeometry(hdf_path) → D2FlowArea → perimeter,
   breaklines and structures via _build_breaklines. Region edges are included
   only in the explicit RAS Mapper compatibility mode.
6. **Generate seeds** — Primary: RegenerateMeshPoints (private .NET method via
   reflection) produces breakline- and refinement-region-aware seeds.
   Fallback: PointGenerator.GeneratePoints(perim, cell_size) for base-grid seeds.
7. **Fix loop** (matches TryAutoFix tier ordering):
   - Tier 0: Diagnose short perimeter segments while preserving the exact
     authored perimeter
   - Tier 1: DuplicatePoints → remove duplicate seed points
   - Tier 2 first: MaxFacesPerCellExceeded → add midpoint seeds
   - Tier 3: FacePerimeterConnectionError → remove bad perimeter vertices
   - Tier 4: Ratio escalation [0.05 → 0.10 → 0.15 → 0.25]
   - Tier 5: Douglas-Peucker perimeter simplification (last resort)
8. **Extract cell centers** — geom.Save() + h5py read (fast), or .NET Cell(i)
   iteration (slow fallback).
9. **Write .g01 text** — _patch_text_seeds() writes cell centers as the sole
   persistent output. _set_point_generation_data() updates the seed count header.

Requires:
    - Windows (HEC-RAS / RasMapperLib is Windows-only)
    - pythonnet >= 3.0.5: pip install pythonnet
    - HEC-RAS 6.0 through 7.0.1 installed (provides RasMapperLib.dll + GDAL).
      Before 6.6 there is no minimum face-length ratio escalation. See
      docs/api/geometry.md, "HEC-RAS Version Support for Headless Mesh Generation".
    - HEC-RAS GDAL runtime, configured automatically before RasMapperLib loads

All methods are static — no instantiation needed.

Ported from G:\\GH\\RASDecomp\\headless_mesh\\mesh_fix.py and mesh_bc_fix.py.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import shutil
import sys
from numbers import Number
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple, TYPE_CHECKING, Union
from uuid import uuid4

from .._ras_text import _split_ras_records, _write_ras_text
from ..Decorators import log_call
from ..fast_hdf import release_native_sessions
from .._time_budget import validate_time_limit
from .._gdal_runtime import (
    configure_hecras_gdal_runtime,
    configure_rasmapper_gdal_bridge,
    preserved_gdal_process_environment,
)
from .._geometry_association import (
    GEOMETRY_ASSOCIATION_FIELDS,
    compare_geometry_association_paths,
    decode_hdf_attr as _shared_decode_hdf_attr,
    ensure_geometry_group,
    landcover_association_diagnostic,
    read_geometry_association,
    resolve_association_attr_path as _shared_resolve_association_attr_path,
    validate_geometry_extents_for_2d_classification,
)
from ..LoggingConfig import get_logger
from ._breakline_controls import _protection_radius_flag
from ..fast_hdf import read_attr, read_typed, reraise_required
from ._seed_repair import ComputationPointRepairPlan
from .GeomMeshDataclasses import (
    BCConflict,
    BCFixResult,
    DomainContainmentResult,
    DomainContainmentViolation,
    GridAnchor,
    MeshResult,
    MeshCellSubsetPlan,
    MeshSeedRepairResult,
)

if TYPE_CHECKING:
    import numpy
    import pandas
    from RasMapperLib import PointMs
    from ..RasPrj import RasPrj

logger = get_logger(__name__)


class _MeshRegenerationError(RuntimeError):
    """Native regeneration returned no target points after clearing stale seeds."""


# ── Constants ─────────────────────────────────────────────────────────────────

_HECRAS_SEARCH_PATHS = [
    Path(r"C:\Program Files (x86)\HEC\HEC-RAS\7.0.1"),
    Path(r"C:\Program Files\HEC\HEC-RAS\7.0.1"),
    Path(r"C:\Program Files (x86)\HEC\HEC-RAS\7.0"),
    Path(r"C:\Program Files\HEC\HEC-RAS\7.0"),
    Path(r"C:\Program Files (x86)\HEC\HEC-RAS\6.6"),
    Path(r"C:\Program Files (x86)\HEC\HEC-RAS\6.7 Beta 5"),
    Path(r"C:\Program Files\HEC\HEC-RAS\6.6"),
    # Older releases are used only when nothing newer is installed.
    *(
        Path(root) / version
        for version in ("6.5", "6.4.1", "6.3.1", "6.3", "6.2", "6.1", "6.0")
        for root in (r"C:\Program Files (x86)\HEC\HEC-RAS", r"C:\Program Files\HEC\HEC-RAS")
    ),
]

_DEPS = ["Utility.Core", "Geospatial.Core", "H5Assist", "RasMapperLib"]

MAX_FACES_PER_CELL = 8
PERIMETER_NEAR_DUPLICATE_TOL = 1e-6
# HEC-RAS geometry preprocessing rejects a seed lying on the 2D perimeter
# ("point(s) detected outside the perimeter"), although RasMapperLib meshes it.
# MaxFaces midpoints of perimeter faces are moved inward by this fraction of
# the face length (unit-agnostic: 2 ft for a 200 ft face, 0.6 m for 60 m).
PERIMETER_MIDPOINT_INSET_RATIO = 0.01
_RATIO_LADDER = [0.05, 0.10, 0.15, 0.25]
_GEOMETRY_ASSOCIATION_FIELDS = GEOMETRY_ASSOCIATION_FIELDS

# ── Module-level state ────────────────────────────────────────────────────────

_dlls_loaded = False


# ── Internal helpers ──────────────────────────────────────────────────────────


def _find_hecras_dir() -> Path:
    for p in _HECRAS_SEARCH_PATHS:
        if (p / "RasMapperLib.dll").exists():
            return p
    raise FileNotFoundError(
        "No HEC-RAS 6.x or 7.x installation with RasMapperLib.dll found; pass "
        "hecras_dir. Searched: "
        + ", ".join(str(p) for p in _HECRAS_SEARCH_PATHS)
    )


def _load_dlls(hecras_dir: Optional[str | Path] = None) -> None:
    global _dlls_loaded
    if _dlls_loaded:
        return
    if platform.system() != "Windows":
        raise RuntimeError("GeomMesh requires Windows (RasMapperLib is Windows-only)")

    try:
        import clr  # noqa: F401
    except ImportError:
        raise ImportError(
            "pythonnet is required for mesh operations: pip install pythonnet"
        )

    if hecras_dir is None:
        hecras_dir = _find_hecras_dir()
    hecras_dir = str(hecras_dir)

    # HEC-RAS GDAL environment is needed only while the assemblies load;
    # restore it so later GDAL/PROJ bindings keep their own PROJ data.
    with preserved_gdal_process_environment():
        if not GeomMesh.setup_gdal_bridge(hecras_dir=hecras_dir, create_junction=True):
            raise RuntimeError(
                "Cannot load RasMapperLib.dll because the HEC-RAS GDAL bridge "
                "could not be initialized."
            )

        if hecras_dir not in sys.path:
            sys.path.insert(0, hecras_dir)

        for dep in _DEPS:
            dll = os.path.join(hecras_dir, f"{dep}.dll")
            try:
                clr.AddReference(dll)
            except Exception as exc:
                if dep == "RasMapperLib":
                    raise RuntimeError(f"Cannot load RasMapperLib.dll: {exc}") from exc
                logger.warning(f"Could not load {dep}.dll: {exc}")

    _dlls_loaded = True
    logger.debug("RasMapperLib DLLs loaded")


def _run_geometry_association_command(
    hdf_path: Path,
    command_paths: dict[str, Path],
    hecras_dir: str | Path | None = None,
) -> None:
    """Run ``SetGeometryAssociationCommand`` in the isolated RASMapper worker.

    ``command_paths`` maps command property names, such as
    ``TerrainFilename``, to existing artifact paths. The worker process loads
    HEC-RAS's own HDF5 runtime, not the HDF5 build bundled with h5py.
    """
    if platform.system() != "Windows":
        raise RuntimeError("GeomMesh requires Windows (RasMapperLib is Windows-only)")
    from .._landcover_native import run_rasmapper_request

    install = Path(hecras_dir) if hecras_dir is not None else _find_hecras_dir()
    hdf_path = Path(hdf_path).absolute()
    run_rasmapper_request(
        install,
        "set_geometry_association",
        {
            "geometry_hdf_path": str(hdf_path),
            "properties": {
                name: str(Path(path).absolute())
                for name, path in command_paths.items()
            },
        },
        cwd=hdf_path.parent,
    )


def _imports():
    """Return namespace dict with .NET types (deferred until DLLs loaded)."""
    from RasMapperLib import (  # type: ignore
        RASGeometry,
        MeshFV2D,
        PolylineFeatureLayer,
        Polyline,
        Polygon,
        Point2D,
        PointM,
        PointMs,
    )
    from RasMapperLib.Mesh import MeshStatus  # type: ignore
    from RasMapperLib.EditLayers import PointGenerator  # type: ignore
    from System.Collections.Generic import List  # type: ignore
    import System  # type: ignore

    return dict(
        RASGeometry=RASGeometry,
        MeshFV2D=MeshFV2D,
        PolylineFeatureLayer=PolylineFeatureLayer,
        Polyline=Polyline,
        Polygon=Polygon,
        Point2D=Point2D,
        PointM=PointM,
        PointMs=PointMs,
        MeshStatus=MeshStatus,
        PointGenerator=PointGenerator,
        List=List,
        System=System,
    )


def _polygon_centroid(perim) -> Tuple[float, float]:
    """Compute centroid of a .NET Polygon (mean of all vertices)."""
    n = perim.Count
    sx, sy = 0.0, 0.0
    for i in range(n):
        sx += float(perim.PointM(i).X)
        sy += float(perim.PointM(i).Y)
    return (sx / n, sy / n) if n > 0 else (0.0, 0.0)


def _shift_polygon(perim, dx: float, dy: float, ns: dict):
    """Create a new .NET Polygon shifted by (dx, dy)."""
    from RasMapperLib import PointMs as _PointMs, Polygon as _Polygon  # type: ignore
    from RasMapperLib import PointM as _PointM  # type: ignore
    n = perim.Count
    pt_list = _PointMs()
    for i in range(n):
        pt_list.Add(_PointM(float(perim.PointM(i).X) + dx, float(perim.PointM(i).Y) + dy))
    return _Polygon(pt_list)


def _shift_seeds(seeds_pm, dx: float, dy: float, ns: dict):
    """Create new PointMs collection shifted by (dx, dy)."""
    from RasMapperLib import PointMs as _PointMs  # type: ignore
    from RasMapperLib import PointM as _PointM  # type: ignore
    out = _PointMs()
    for i in range(seeds_pm.Count):
        p = seeds_pm[i]
        out.Add(_PointM(float(p.X) + dx, float(p.Y) + dy))
    return out


def _generate_seeds_safe(perim, cell_size: float, ns: dict):
    """PointGenerator.GeneratePoints with float32-safe coordinate shifting.

    RasMapperLib uses System.Single internally; large projected coordinates
    (EPSG:5070 x~500K, y~1.8M) overflow. Shift to local origin, generate,
    shift back.
    """
    PointGenerator = ns["PointGenerator"]
    cx, cy = _polygon_centroid(perim)
    if abs(cx) > 50000 or abs(cy) > 50000:
        local_perim = _shift_polygon(perim, -cx, -cy, ns)
        local_seeds = PointGenerator.GeneratePoints(local_perim, float(cell_size))
        return _shift_seeds(local_seeds, cx, cy, ns)
    return PointGenerator.GeneratePoints(perim, float(cell_size))


def _grid_anchor_from_hdf(
    hdf_path: Union[str, Path],
    mesh_name: Optional[str] = None,
    mesh_index: int = 0,
) -> GridAnchor:
    """Return the first regular-grid point RAS Mapper uses for a 2D area.

    RAS Mapper's ``PointGenerator`` seeds the base lattice at the area
    bounding box's ``(min x + dx/2, max y - dy/2)``. The bounding box is that
    of the stored perimeter (all parts), and ``Spacing dy`` falls back to
    ``Spacing dx`` when it is not positive, as in RAS Mapper.
    """
    import h5py
    import numpy as np

    path = Path(hdf_path)
    with h5py.File(path, "r") as hdf:
        group = hdf["Geometry/2D Flow Areas"]
        attrs = read_typed(group["Attributes"])
        names = [_decode_hdf_text(value).strip() for value in attrs["Name"]]
        if mesh_name is not None:
            if mesh_name not in names:
                raise ValueError(
                    f"2D flow area {mesh_name!r} not found in {path.name}; "
                    f"available={names}"
                )
            index = names.index(mesh_name)
        else:
            if not 0 <= mesh_index < len(names):
                raise ValueError(f"mesh_index {mesh_index} out of range for {path.name}")
            index = mesh_index
        info = read_typed(group["Polygon Info"])
        points = read_typed(group["Polygon Points"])
        start, count = int(info[index][0]), int(info[index][1])
        ring = np.asarray(points[start : start + count], dtype=float)
        dx = float(attrs["Spacing dx"][index])
        dy = float(attrs["Spacing dy"][index]) if "Spacing dy" in attrs.dtype.names else dx
    if not math.isfinite(dx) or dx <= 0:
        raise ValueError(f"{names[index]}: Spacing dx is not positive in {path.name}")
    if not math.isfinite(dy) or dy <= 0:
        dy = dx
    if len(ring) < 3:
        raise ValueError(f"{names[index]}: perimeter has fewer than three points")
    return GridAnchor(
        x=float(ring[:, 0].min()) + 0.5 * dx,
        y=float(ring[:, 1].max()) - 0.5 * dy,
        spacing_dx=dx,
        spacing_dy=dy,
        source=f"{path.name}:{names[index]}",
    )


def _coerce_grid_anchor(value: Any, cell_size: float) -> GridAnchor:
    """Normalize ``grid_anchor`` input to a GridAnchor with the mesh spacing."""
    if isinstance(value, GridAnchor):
        anchor = value
    elif (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and all(isinstance(v, Number) and not isinstance(v, bool) for v in value)
    ):
        anchor = GridAnchor(float(value[0]), float(value[1]), cell_size, cell_size)
    else:
        raise TypeError("grid_anchor must be a GridAnchor or an (x, y) pair")
    tolerance = 1e-6 * max(1.0, abs(cell_size))
    if (
        abs(anchor.spacing_dx - cell_size) > tolerance
        or abs(anchor.spacing_dy - cell_size) > tolerance
    ):
        raise ValueError(
            f"grid_anchor spacing ({anchor.spacing_dx:g}, {anchor.spacing_dy:g}) "
            f"differs from the mesh cell size {cell_size:g}; a lattice anchor "
            "only applies to grids of the same spacing"
        )
    return anchor


def _anchored_lattice_points(geom, fid: int, anchor: GridAnchor, ns: dict):
    """Regular lattice through ``anchor``, filtered exactly as RAS Mapper does.

    Mirrors ``PointGenerator.GeneratePointsInternal`` for a 2D perimeter:
    a point is kept when the perimeter's development TIN contains it and it
    is not within ``GetCellSizeDistanceBuffer(dx, dy)`` of the perimeter.
    Only the lattice origin differs: the anchor's phase instead of the
    perimeter's bounding box. Rows run top to bottom, columns left to right.
    """
    perimeters = geom.MeshPerimeters
    polygon = perimeters.Polygon(fid)
    tin = perimeters.GetDevelopmentTin(fid)
    segments = perimeters.GetSegmentSpatialIndex(fid)
    if polygon is None or tin is None or segments is None:
        raise RuntimeError(f"2D perimeter {fid} is not a valid polygon for point generation")
    size = perimeters.GetCellSize2D(fid)
    dx = float(size.X)
    dy = float(size.Y)
    if not math.isfinite(dy) or dy <= 0:
        dy = dx
    tolerance = 1e-6 * max(1.0, dx, dy)
    if abs(anchor.spacing_dx - dx) > tolerance or abs(anchor.spacing_dy - dy) > tolerance:
        raise ValueError(
            f"grid_anchor spacing ({anchor.spacing_dx:g}, {anchor.spacing_dy:g}) "
            f"differs from the 2D area spacing ({dx:g}, {dy:g})"
        )
    buffer = float(ns["PointGenerator"].GetCellSizeDistanceBuffer(dx, dy))
    extent = polygon.ComputeExtent()
    left, top = float(extent.Left), float(extent.Top)
    right, bottom = left + float(extent.Width), top - float(extent.Height)
    k0 = math.ceil((left - anchor.x) / dx)
    k1 = math.floor((right - anchor.x) / dx)
    m0 = math.ceil((anchor.y - top) / dy)
    m1 = math.floor((anchor.y - bottom) / dy)
    PointM = ns["PointM"]
    lattice = ns["PointMs"]()
    for m in range(m0, m1 + 1):
        y = anchor.y - dy * m
        for k in range(k0, k1 + 1):
            point = PointM(anchor.x + dx * k, y)
            if tin.ContainsPoint(point) and not polygon.PointCloseToPerimeter(
                point, buffer, segments
            ):
                lattice.Add(point)
    return lattice


def _replace_area_points(geom, fid: int, lattice, ns: dict) -> int:
    """Replace one area's computation points with ``lattice`` in memory.

    RAS Mapper's ``RegenerateMeshPoints`` works on a single multipoint
    feature; a geometry HDF loads one per 2D area. Points outside the target
    perimeter are kept, so other areas are unchanged. Returns the number of
    points removed from the target area. The HDF is not written.
    """
    from RasMapperLib import MultiPoint  # type: ignore

    layer = geom.MeshPoints
    tin = geom.MeshPerimeters.GetDevelopmentTin(fid)
    merged = ns["PointMs"]()
    removed = 0
    for feature in range(layer.FeatureCount()):
        points = layer[feature]
        for i in range(points.PointMCount()):
            point = points.PointM(i)
            if tin.ContainsPoint(point):
                removed += 1
            else:
                merged.Add(point)
    for i in range(lattice.Count):
        merged.Add(lattice[i])
    layer.DeleteAllFeatures()
    layer.AddFeature(MultiPoint(merged))
    return removed


def _features_reach_area(geom, fid: int, tin) -> bool:
    """Whether any breakline, SA/2D structure line or region reaches area ``fid``."""
    perimeter = geom.MeshPerimeters.Polygon(fid)
    lines = geom.BreakLines
    for i in range(lines.FeatureCount()):
        line = lines.Polyline(i)
        if line is None:
            continue
        if any(tin.ContainsPoint(line.PointM(j)) for j in range(line.Count)):
            return True
        if perimeter.Intersects(line):
            return True
    regions = geom.MeshRegions
    for i in range(regions.FeatureCount()):
        region = regions.Polygon(i)
        if region is not None and perimeter.AreaIntersects(region):
            return True
    return False


def _generate_seeds_via_net(
    geom_hdf_path: str,
    ns: dict,
    fid: int = 0,
    grid_anchor: Optional[GridAnchor] = None,
    evidence: Optional[dict] = None,
) -> "PointMs":
    """Generate breakline- and refinement-region-aware seeds via RAS Mapper.

    Calls the private RegenerateMeshPoints instance method via reflection,
    which internally runs the full EnforceBreaklines 5-step pipeline.

    Normal regeneration merges the in-memory editing points and clears the
    target area before invoking Mapper. Only that area is regenerated; points
    belonging to other areas are preserved and excluded from the return value.
    No points in this private geometry instance are saved to the HDF.

    Replicates the GUI's SA2DLinesAsBreakLines behavior: SA2D structures
    (internal dams, weirs) are temporarily added as breaklines with their
    spacing parameters (Near Repeats, Protection Radius) so that
    EnforceBreaklines generates the correct corridor seeds.

    With ``grid_anchor``, the area's regular grid is laid on the anchor's
    lattice instead of the area's bounding box: the anchored lattice
    replaces the area's points in memory, and RegenerateMeshPoints runs
    with the area active but not regenerated (the call RAS Mapper's own
    breakline and refinement-region editors make). RAS Mapper then adds the
    refinement-region points and enforces the breaklines on that lattice.

    Args:
        geom_hdf_path: Path to compiled .g##.hdf file.
        ns: .NET type namespace from _imports().
        fid: 0-based flow area feature index for perimeter selection.
        grid_anchor: Optional lattice point to anchor the regular grid on.
        evidence: Optional dict updated with anchored-generation counts.

    Returns PointMs collection of seed points.
    """
    from System.Reflection import BindingFlags  # type: ignore
    from System.Collections.Generic import List as NetList  # type: ignore
    import System  # type: ignore

    geom = ns["RASGeometry"](str(geom_hdf_path))
    d2fa = geom.D2FlowArea
    bl = geom.BreakLines

    # --- Replicate SA2DLinesAsBreakLines ---
    # The GUI temporarily adds SA2D structures as breaklines and copies
    # their spacing parameters (Near Repeats, Protection Radius).
    # The try/finally wraps both insertion AND usage so temp breaklines
    # are always cleaned up, even if spacing column copy fails.
    sa2d = geom.SA2DStructures
    struct_bl_fids: list[int] = []
    sa2d_count = sa2d.FeatureCount() if sa2d else 0

    try:
        if sa2d_count > 0:
            spacing_cols = [
                "Near Spacing", "Far Spacing",
                "Near Repeats", "Enforce 1 Cell Protection Radius",
            ]
            for sa2d_fid in sa2d.FilteredFIDS():
                sa2d_fid = int(sa2d_fid)
                bl.AddFeature(sa2d.Feature(sa2d_fid))
                new_fid = bl.FeatureCount() - 1
                struct_bl_fids.append(new_fid)
                sa2d_row = sa2d.FeatureRow(sa2d_fid)
                bl_row = bl.FeatureRow(new_fid)
                for col in spacing_cols:
                    bl_row[col] = sa2d_row[col]
            logger.debug(
                f"Added {len(struct_bl_fids)} SA2D structure(s) as temp breaklines"
            )

        bl_count = bl.FeatureCount()
        perim_count = d2fa.FeatureCount()
        if not 0 <= fid < perim_count:
            raise ValueError(f"2D flow area index {fid} out of range ({perim_count} areas)")

        bl_idx = NetList[System.Int32]()
        for i in range(bl_count):
            bl_idx.Add(i)
        perim_idx = NetList[System.Int32]()
        for i in range(perim_count):
            perim_idx.Add(i)
        region_idx = NetList[System.Int32]()
        region_count = geom.MeshRegions.FeatureCount()
        for i in range(region_count):
            region_idx.Add(i)

        regenerate_idx = perim_idx
        lattice = None
        if grid_anchor is not None:
            # Lay the area's regular grid on the anchor's lattice ourselves and
            # let RAS Mapper regenerate only the other areas' grids.
            regenerate_idx = NetList[System.Int32]()
            for i in range(perim_count):
                if i != fid:
                    regenerate_idx.Add(i)
            lattice = _anchored_lattice_points(geom, fid, grid_anchor, ns)
            replaced = _replace_area_points(geom, fid, lattice, ns)
        else:
            # HDF loading creates one multipoint feature per area. Mapper's
            # regeneration expects one editing multipoint and otherwise catches
            # its own "multiple multipoints" exception, leaving stale seeds.
            # Merge in memory and clear only the target, so a swallowed failure
            # cannot be mistaken for a successful deterministic regeneration.
            target_tin = geom.MeshPerimeters.GetDevelopmentTin(fid)
            if target_tin is None:
                raise _MeshRegenerationError(
                    f"2D flow area {fid} has no development TIN for regeneration"
                )
            _replace_area_points(geom, fid, ns["PointMs"](), ns)
            perim_idx = NetList[System.Int32]()
            perim_idx.Add(int(fid))
            regenerate_idx = perim_idx

        pg = ns["PointGenerator"](geom)
        pg_type = pg.GetType()
        method = pg_type.GetMethod(
            "RegenerateMeshPoints",
            BindingFlags.Instance | BindingFlags.NonPublic,
        )
        if method is None:
            raise RuntimeError(
                "Cannot find private RegenerateMeshPoints on PointGenerator"
            )

        # The parameter list grew across releases: 4 in 6.0-6.2, 6 in
        # 6.3-6.3.1 (progress reporters), 7 from 6.4.1 (treatInactiveAsNotPresent).
        args = [bl_idx, region_idx, perim_idx, regenerate_idx, None, None, False]
        method.Invoke(
            pg,
            System.Array[System.Object](args[: len(method.GetParameters())]),
        )

        seeds_pm = ns["PointMs"]()
        # Both paths now use one merged editing feature. Its feature index no
        # longer corresponds to the original flow-area FID (notably fid > 0).
        mp = d2fa.Geometry.MeshPoints.GetMeshEditingPoints()
        if mp is None and lattice is None:
            raise _MeshRegenerationError(
                f"RAS Mapper regeneration returned no editing points for 2D flow area {fid}"
            )
        for i in range(mp.PointMCount()):
            point = mp.PointM(i)
            if lattice is not None or target_tin.ContainsPoint(point):
                seeds_pm.Add(point)

        if lattice is None and seeds_pm.Count == 0:
            raise _MeshRegenerationError(
                f"RAS Mapper regeneration produced no computation points for "
                f"2D flow area {fid}; stale target points were cleared before "
                "the native call"
            )

        if lattice is not None:
            # RegenerateMeshPoints swallows its own exceptions. With features
            # in this area to enforce, an unchanged lattice means it silently
            # did nothing.
            tin = geom.MeshPerimeters.GetDevelopmentTin(fid)
            area_count = sum(
                1 for i in range(seeds_pm.Count) if tin.ContainsPoint(seeds_pm[i])
            )
            if area_count == lattice.Count and _features_reach_area(geom, fid, tin):
                raise RuntimeError(
                    "RegenerateMeshPoints returned the anchored lattice unchanged; "
                    "RAS Mapper did not enforce breaklines or refinement regions"
                )
            if evidence is not None:
                evidence.update(
                    {
                        "anchor": grid_anchor.to_dict(),
                        "lattice_points": int(lattice.Count),
                        "replaced_points": int(replaced),
                        "area_points_after_enforcement": int(area_count),
                        "breaklines": int(bl_count),
                        "refinement_regions": int(region_count),
                    }
                )

        logger.debug(
            f"Seeds via .NET RegenerateMeshPoints: {seeds_pm.Count} "
            f"({bl_count} breaklines incl {len(struct_bl_fids)} struct, "
            f"{region_count} refinement regions, {perim_count} perimeters)"
        )
        return seeds_pm
    finally:
        for rm_fid in sorted(struct_bl_fids, reverse=True):
            try:
                bl.DeleteFeature(rm_fid)
            except Exception:
                logger.warning(f"Failed to remove temp breakline FID {rm_fid}")


def _line_parts_inside_perimeter(line, perimeter):
    """Return line parts clipped to a perimeter, omitting outside portions."""
    from shapely.geometry import LineString, MultiLineString, GeometryCollection

    clipped = line.intersection(perimeter)
    if clipped.is_empty:
        return []
    if isinstance(clipped, LineString):
        parts = [clipped]
    elif isinstance(clipped, (MultiLineString, GeometryCollection)):
        parts = [part for part in clipped.geoms if isinstance(part, LineString)]
    else:
        parts = []
    return [list(part.coords) for part in parts if len(part.coords) >= 2 and part.length > 0]


def _build_breaklines(d2fa, ns: dict, refinement_region_constraints: bool = False,
                      *, strict: bool = False, perimeter=None):
    """Collect saved-point compile constraints, or the RAS Mapper constraint set.

    When a perimeter is provided, line constraints are intersected with it
    before they reach the cell generator. This clips only the temporary mesh
    constraint; the authored breakline and structure geometry is unchanged.

    Region boundaries influence RegenerateMeshPoints in either mode. The
    saved-point text compiler does not receive the HDF region polygons.
    RAS Mapper also constrains their edges when constructing its mesh.
    """
    Polyline = ns["Polyline"]
    PolylineFeatureLayer = ns["PolylineFeatureLayer"]
    if perimeter is not None:
        perimeter = (
            perimeter
            if hasattr(perimeter, "geom_type")
            else _perimeter_shapely_polygon(perimeter)
        )
        if (
            perimeter is None
            or perimeter.is_empty
            or not perimeter.is_valid
            or perimeter.area <= 0
        ):
            raise ValueError("Cannot clip mesh line constraints to an invalid perimeter")

    combined = PolylineFeatureLayer("bl")
    n = 0
    layers = [("BreakLines", "Polylines")]
    if refinement_region_constraints:
        layers.append(("MeshRegions", "Polygons"))
    layers.append(("Structures", "Polylines"))
    for layer_name, accessor in layers:
        try:
            layer = getattr(d2fa.Geometry, layer_name)
            for feature in getattr(layer, accessor)():
                if not Polyline.IsValidPolyline(feature):
                    if strict:
                        raise ValueError(f"Invalid {layer_name} constraint")
                    continue
                if perimeter is None or layer_name == "MeshRegions":
                    combined.AddFeature(feature)
                    n += 1
                    continue
                from shapely.geometry import LineString

                line = LineString([
                    (float(feature.PointM(i).X), float(feature.PointM(i).Y))
                    for i in range(feature.Count)
                ])
                for coords in _line_parts_inside_perimeter(line, perimeter):
                    points = ns["PointMs"]()
                    for x, y in coords:
                        points.Add(float(x), float(y))
                    combined.AddFeature(Polyline(points))
                    n += 1
        except Exception:
            if strict:
                raise
    return combined.CopyToMultiPartPolyline() if n else None


def _screen_mesh_robustness(perim, seeds, d2fa, ratio, requested_ratio, ns,
                            max_iterations, region_constraints, inset, report):
    """Screen native mesh variants; serialize only the constrained production mesh."""
    from time import monotonic
    from shapely.geometry import Point

    if not _meshfv2d_takes_min_face_ratio(ns):
        raise ValueError("Robustness screening requires the HEC-RAS 6.6+ mesh constructor")
    if d2fa.FeatureCount() != 1:
        raise ValueError("Robustness screening currently supports one 2D flow area")
    constraints = {
        "saved_points": _build_breaklines(d2fa, ns, False, strict=True, perimeter=perim),
        "mapper_regions": _build_breaklines(d2fa, ns, True, strict=True, perimeter=perim),
        "unconstrained_stress": None,
    }
    ratios = list(dict.fromkeys([requested_ratio, ratio, 0.05, 0.1]))
    points = [(float(seeds[i].X), float(seeds[i].Y)) for i in range(seeds.Count)]
    initial_count = len(points)
    interior = _perimeter_shapely_polygon(perim).buffer(-inset)
    production_mode = "mapper_regions" if region_constraints else "saved_points"
    start = monotonic()
    report.update(initial_seed_count=initial_count, rounds=[], converged=False)
    try:
        for iteration in range(max_iterations + 1):
            existing = {tuple(round(v, 6) for v in p) for p in points}
            additions = {}
            checks = []
            report["rounds"].append(dict(round=iteration, seeds=len(points), checks=checks))
            production_mesh = None
            for mode, lines in constraints.items():
                for test_ratio in ratios:
                    candidate = ns["PointMs"]()
                    for x, y in points:
                        candidate.Add(ns["PointM"](x, y))
                    mesh = _compute_mesh(perim, candidate, lines, test_ratio, ns)
                    state = str(mesh.MeshCompletionState)
                    count = _safe_non_virtual_cell_count(mesh)
                    if state not in ("Complete", "MaxFacesPerCellExceeded") or count != len(points):
                        raise RuntimeError(f"Robustness screening: {mode}/{test_ratio}: "
                                           f"unexpected state/count {state}/{count}")
                    faces = [int(mesh.CellFacesCount(i)) for i in range(count)]
                    bad = sum(n > MAX_FACES_PER_CELL for n in faces)
                    checks.append(dict(mode=mode, ratio=test_ratio, state=state,
                                       cells=count, max_faces=max(faces, default=0), bad_cells=bad))
                    if mode == production_mode and test_ratio == ratio:
                        production_mesh = mesh
                    if bad:
                        _, _, mids = _autofix_max_faces(
                            mesh, [candidate[i] for i in range(candidate.Count)], ns, perimeter=perim)
                        for point in mids:
                            xy = (float(point.X), float(point.Y))
                            key = tuple(round(v, 6) for v in xy)
                            if key not in existing and interior.contains(Point(*xy)):
                                additions[key] = xy
            report["rounds"][-1]["proposed_additions"] = len(additions)
            if all(c["state"] == "Complete" and not c["bad_cells"] for c in checks):
                report.update(converged=True, final_seed_count=len(points))
                return production_mesh
            if iteration == max_iterations:
                raise RuntimeError("Robustness screening exhausted its repair budget")
            if not additions:
                raise RuntimeError("Robustness screening found no safe new midpoint")
            if len(points) + len(additions) > 1.5 * initial_count:
                raise RuntimeError("Robustness screening exceeded 50% seed growth")
            points.extend(additions.values())
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        report["elapsed_seconds"] = monotonic() - start


def _screening_inset(hdf_path):
    """Return a half-foot inset expressed in geometry length units."""
    import h5py
    with h5py.File(hdf_path, "r") as hf:
        units = read_attr(hf, "Units System", "")
    if isinstance(units, bytes):
        units = units.decode("utf-8")
    if str(units) == "US Customary":
        return 0.5
    if str(units) in ("SI", "Metric"):
        return 0.1524
    raise ValueError(f"Robustness screening requires known geometry units: {units!r}")


def _meshfv2d_takes_min_face_ratio(ns: dict) -> bool:
    """Return whether this RasMapperLib's MeshFV2D constructor takes minFaceLengthRatio.

    HEC-RAS 6.6 added the parameter; 6.0-6.5 build the mesh from
    (perimeter, points, breaklines, progress) only. Assumes the 6.6 form when
    the constructor cannot be inspected.
    """
    cached = ns.get("_meshfv2d_takes_ratio")
    if cached is None:
        try:
            import clr  # type: ignore

            ctors = clr.GetClrType(ns["MeshFV2D"]).GetConstructors()
            cached = any(
                len(c.GetParameters()) == 5
                and c.GetParameters()[4].ParameterType.Name == "Double"
                for c in ctors
            )
        except Exception as exc:
            logger.debug("Could not inspect MeshFV2D constructors: %s", exc)
            cached = True
        ns["_meshfv2d_takes_ratio"] = cached
    return cached


def _compute_mesh(perim, seeds, breaklines, ratio: float, ns: dict):
    """Create and return a MeshFV2D."""
    if _meshfv2d_takes_min_face_ratio(ns):
        return ns["MeshFV2D"](perim, seeds, breaklines, None, float(ratio))
    return ns["MeshFV2D"](perim, seeds, breaklines, None)


def _safe_non_virtual_cell_count(mesh) -> Optional[int]:
    """Return NonVirtualCellCount when RasMapper has a valid cell collection."""
    try:
        return int(mesh.NonVirtualCellCount)
    except Exception as exc:
        logger.debug("Could not read NonVirtualCellCount: %s", exc)
        return None


def _safe_face_count(mesh) -> Optional[int]:
    """Return FaceCount when RasMapper has a valid face collection."""
    try:
        return int(mesh.FaceCount)
    except Exception as exc:
        logger.debug("Could not read FaceCount: %s", exc)
        return None


def _dedupe_seed_points(seeds_pm, ns: dict, tolerance: float = 1e-6):
    """Remove duplicate seed points while preserving the original order."""
    out = ns["PointMs"]()
    seen: set[tuple[int, int]] = set()
    removed = 0
    tolerance = max(float(tolerance), 1e-12)

    for i in range(seeds_pm.Count):
        point = seeds_pm[i]
        key = (
            round(float(point.X) / tolerance),
            round(float(point.Y) / tolerance),
        )
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        out.Add(point)

    return out, removed


def _bad_seed_indexes(mesh, seed_count: int, *, strict: bool = False) -> set[int]:
    """Return RasMapper BadIndexes that refer to generated seed points.

    By default an unreadable list, an unreadable entry or an index outside
    ``0 <= index < seed_count`` is skipped. With ``strict=True`` each of
    those, and a boolean or non-integral entry, raises ``ValueError``
    instead. The opt-in native seed repair in ``GeomMesh.generate`` needs the
    strict form: it must prove that the planner removed the *entire* native
    candidate set, and the lenient form would silently shrink that set to the
    entries it can read, so a partial removal could pass verification.
    """
    try:
        bad = mesh.BadIndexes
        count = bad.Count if hasattr(bad, "Count") else len(bad)
    except Exception as exc:
        if strict:
            raise ValueError(f"native BadIndexes are unreadable: {exc}") from exc
        logger.debug("Could not read mesh BadIndexes: %s", exc)
        return set()

    indexes: set[int] = set()
    for i in range(count):
        try:
            value = bad[i]
            idx = int(value)
        except Exception:
            if strict:
                raise ValueError("invalid native seed index") from None
            continue
        if strict and (
            isinstance(value, bool) or idx != value or not 0 <= idx < seed_count
        ):
            raise ValueError("invalid native seed index")
        if 0 <= idx < seed_count:
            indexes.add(idx)
    return indexes


def _remove_seed_indexes(seeds_pm, indexes: set[int], ns: dict):
    """Remove seed points by zero-based index while preserving original order."""
    out = ns["PointMs"]()
    removed = 0
    for i in range(seeds_pm.Count):
        if i in indexes:
            removed += 1
            continue
        out.Add(seeds_pm[i])
    return out, removed





def _seed_indexes_outside_perimeter(
    seeds_pm, perimeter, strictly_inside: bool = False
) -> set[int]:
    """Return seed indexes outside an exact .NET perimeter polygon."""
    from shapely.geometry import Point

    polygon = _perimeter_shapely_polygon(perimeter)
    if polygon is None:
        return set()
    contains = polygon.contains if strictly_inside else polygon.covers
    return {
        index
        for index in range(seeds_pm.Count)
        if not contains(
            Point(float(seeds_pm[index].X), float(seeds_pm[index].Y))
        )
    }


def _perimeter_shapely_polygon(perimeter):
    """Counter-clockwise shapely Polygon of a .NET perimeter, or None if unusable."""
    from shapely.geometry import Polygon
    from shapely.geometry.polygon import orient

    try:
        coords = [
            (float(perimeter.PointM(index).X), float(perimeter.PointM(index).Y))
            for index in range(perimeter.Count)
        ]
        polygon = Polygon(coords)
    except Exception:
        return None
    if polygon.is_empty or not polygon.is_valid:
        return None
    return orient(polygon, sign=1.0)


def _inset_perimeter_midpoint(mid, face_length: float, polygon, ns: dict):
    """Return ``mid`` moved strictly inside ``polygon`` when it lies on or outside it.

    A midpoint closer to the perimeter than ``PERIMETER_MIDPOINT_INSET_RATIO``
    times the face length (or outside it) is moved to that distance from the
    nearest perimeter segment along the segment's inward normal. When the face
    length is unknown (zero), the nearest perimeter segment's length is used.
    Other points, and points that cannot be moved inside (logged), are
    returned unchanged.

    Returns (point, moved).
    """
    from shapely.geometry import LineString, Point

    if polygon is None:
        return mid, False
    point = Point(float(mid.X), float(mid.Y))
    ring = polygon.exterior
    coords = list(ring.coords)
    segments = [LineString(coords[i : i + 2]) for i in range(len(coords) - 1)]
    nearest = min(segments, key=lambda segment: segment.distance(point))
    length = float(nearest.length)
    reference = float(face_length) if face_length and face_length > 0 else length
    inset = PERIMETER_MIDPOINT_INSET_RATIO * reference
    if polygon.contains(point) and ring.distance(point) >= inset:
        return mid, False
    if length == 0 or not inset > 0:
        logger.debug(
            f"MaxFaces midpoint ({point.x:.3f}, {point.y:.3f}) is on the perimeter "
            "but its nearest perimeter segment has zero length; left in place"
        )
        return mid, False
    (ax, ay), (bx, by) = nearest.coords
    foot = nearest.interpolate(nearest.project(point))
    # Left normal of a counter-clockwise ring points into the polygon.
    x = foot.x - (by - ay) / length * inset
    y = foot.y + (bx - ax) / length * inset
    if not polygon.contains(Point(x, y)):
        logger.debug(
            f"MaxFaces midpoint ({point.x:.3f}, {point.y:.3f}) is on the perimeter "
            f"but moving it {inset:.3f} inward leaves the perimeter; left in place"
        )
        return mid, False
    return ns["PointM"](x, y), True


def _autofix_max_faces(
    mesh, seeds_as_list: list, ns: dict, perimeter=None, stats: Optional[dict] = None,
    midpoint_round_decimals: int | None = None,
) -> Tuple[list, int, list]:
    """Add midpoints of longest 2 faces (with no internal points) per cell exceeding MAX_FACES.

    Matches C# TryAutoFix (ilspy_meshfv2d.txt:4803-4804): filters by
    InternalPoints.IsNullOrEmpty() only and does NOT exclude perimeter faces.
    One deviation, when ``perimeter`` (the .NET perimeter Polygon being meshed)
    is given: a midpoint on or outside the perimeter is moved inward by
    ``PERIMETER_MIDPOINT_INSET_RATIO`` of its face length. RasMapperLib accepts
    a seed on the perimeter, but HEC-RAS geometry preprocessing rejects the
    mesh ("1 point(s) detected outside the perimeter of the 2D-area").
    Midpoints that remain on or outside a valid perimeter are discarded.
    If ``stats`` is a dict, ``stats["inset"]`` receives the number moved and
    ``stats["discarded"]`` records rejected midpoints when nonzero.

    Returns (combined_seeds, n_added, new_midpoints_only).
    """
    polygon = _perimeter_shapely_polygon(perimeter) if perimeter is not None else None
    n_inset = 0
    n_discarded = 0
    new_pts = list(seeds_as_list)
    midpoints_only = []
    seen = set()
    n_added = 0

    for cidx in range(mesh.NonVirtualCellCount):
        if mesh.CellFacesCount(cidx) <= MAX_FACES_PER_CELL:
            continue

        faces = list(mesh.CellFaces(cidx))

        def face_key(fidx):
            try:
                return mesh.FaceSimpleLength(fidx)
            except Exception:
                return 0.0

        def has_no_internal_pts(fidx):
            try:
                return mesh.PointsOnFace(fidx).Count <= 2
            except Exception:
                return True

        eligible = [f for f in faces if has_no_internal_pts(f)]
        eligible.sort(key=face_key, reverse=True)

        added_this_cell = 0
        for fidx in eligible:
            if added_this_cell >= 2:
                break
            if fidx in seen:
                continue
            try:
                seg = mesh.FaceSegment(fidx)
                mid = seg.MidPoint()
                if midpoint_round_decimals is not None:
                    mid = ns["PointM"](
                        round(float(mid.X), midpoint_round_decimals),
                        round(float(mid.Y), midpoint_round_decimals),
                    )
                if polygon is not None:
                    mid, moved = _inset_perimeter_midpoint(
                        mid, face_key(fidx), polygon, ns
                    )
                    from shapely.geometry import Point

                    if not polygon.contains(Point(float(mid.X), float(mid.Y))):
                        n_discarded += 1
                        seen.add(fidx)
                        continue
                    n_inset += int(moved)
                new_pts.append(mid)
                midpoints_only.append(mid)
                seen.add(fidx)
                n_added += 1
                added_this_cell += 1
            except Exception:
                pass

    if n_inset:
        logger.debug(
            f"MaxFaces midpoints moved inside the perimeter: {n_inset} of {n_added}"
        )
    if n_discarded:
        logger.debug(f"MaxFaces midpoints discarded outside the perimeter: {n_discarded}")
    if stats is not None:
        stats["inset"] = n_inset
        if n_discarded:
            stats["discarded"] = n_discarded
    return new_pts, n_added, midpoints_only


def _autofix_perimeter(perim, ns: dict) -> list:
    """Tier 3: find consecutive near-duplicate perimeter point indices."""
    try:
        return list(perim.ConsecutiveNearbyPointsIndices(PERIMETER_NEAR_DUPLICATE_TOL))
    except Exception:
        return []


def _remove_perimeter_points(perim, bad_indices: list, ns: dict):
    """Remove specified point indices from Polygon, return new Polygon."""
    if not bad_indices:
        return perim
    bad_set = set(bad_indices)
    try:
        n = perim.Count
        good_indices = [i for i in range(n) if i not in bad_set]
        if len(good_indices) < 3:
            return perim
        from RasMapperLib import PointMs as _PointMs, Polygon as _Polygon  # type: ignore
        pt_list = _PointMs()
        for i in good_indices:
            pt_list.Add(perim.PointM(i))
        return _Polygon(pt_list)
    except Exception as exc:
        logger.warning(f"_remove_perimeter_points failed: {exc}")
        return perim


def _remove_short_perimeter_segments(perim, min_length: float, ns: dict):
    """Tier 0: greedy forward pass removing vertices closer than min_length.

    Keeps a vertex only if it is at least min_length from the last kept vertex.
    Runs multiple passes until stable (handles cascading short segments).
    """
    try:
        n = perim.Count
        if n < 4 or min_length <= 0:
            return perim

        coords = [(float(perim.PointM(i).X), float(perim.PointM(i).Y))
                  for i in range(n)]

        min_sq = min_length * min_length

        def _one_pass(pts):
            kept = [pts[0]]
            for pt in pts[1:]:
                dx = pt[0] - kept[-1][0]
                dy = pt[1] - kept[-1][1]
                if dx * dx + dy * dy >= min_sq:
                    kept.append(pt)
            if len(kept) > 1:
                dx = kept[0][0] - kept[-1][0]
                dy = kept[0][1] - kept[-1][1]
                if dx * dx + dy * dy < min_sq:
                    kept.pop()
            return kept

        new_coords = coords
        for _ in range(20):
            filtered = _one_pass(new_coords)
            if len(filtered) == len(new_coords):
                break
            if len(filtered) < 3:
                return perim
            new_coords = filtered

        if len(new_coords) == n:
            return perim

        from RasMapperLib import PointMs as _PointMs, Polygon as _Polygon  # type: ignore
        from RasMapperLib import PointM as _PointM  # type: ignore
        pt_list = _PointMs()
        for x, y in new_coords:
            pt_list.Add(_PointM(float(x), float(y)))
        return _Polygon(pt_list)
    except Exception as exc:
        logger.warning(f"_remove_short_perimeter_segments failed: {exc}")
        return perim


def _seeds_from_pointms_list(pts_list: list, ns: dict):
    """Convert Python list of PointM objects into PointMs collection."""
    pm = ns["PointMs"]()
    for p in pts_list:
        pm.Add(p)
    return pm


def _save_mesh(geom, d2fa, fid: int, mesh, ns: dict) -> None:
    """Persist MeshFV2D to geometry HDF.

    RASGeometry.Save() writes the 2D Attributes table before it checks each
    area's "Mesh Recomputed" flag. Without reload suppression those checks can
    reload the old mesh from disk and skip SaveMesh, leaving the HDF unchanged
    without an error (#361).
    """
    from ..dotnet.geometry_save import suppress_feature_table_reloads

    with suppress_feature_table_reloads(geom):
        d2fa.SetMeshHasBeenRecomputed(fid, True)
        d2fa.SetFeature(fid, mesh)
        d2fa.SetMeshUpToDate(fid, True)
        geom.Save()


def _douglas_peucker_polygon(perim, tolerance: float, ns: dict):
    """Tier 4: apply Douglas-Peucker simplification to perimeter."""
    try:
        from shapely.geometry import Polygon as ShapelyPolygon

        n = perim.Count
        coords = [(float(perim.PointM(i).X), float(perim.PointM(i).Y))
                  for i in range(n)]
        if not coords or coords[0] != coords[-1]:
            coords.append(coords[0])

        sp = ShapelyPolygon(coords)
        simplified = sp.simplify(tolerance, preserve_topology=True)
        new_coords = list(simplified.exterior.coords)

        from RasMapperLib import PointMs as _PointMs, Polygon as _Polygon  # type: ignore
        from RasMapperLib import PointM as _PointM  # type: ignore

        pt_list = _PointMs()
        for x, y in new_coords:
            pt_list.Add(_PointM(float(x), float(y)))
        return _Polygon(pt_list)
    except Exception as exc:
        logger.warning(f"Douglas-Peucker simplification failed: {exc}")
        return perim


def _find_error_locations(mesh, cell_size: float, min_ratio: float) -> list:
    """Return (x, y) locations of FacePerimeterConnectionError problem zones.

    Primary: mesh.BadIndexes cell centers.
    Fallback: midpoints of shortest perimeter faces (bottom 5%).
    """
    pts: list = []

    try:
        bad = mesh.BadIndexes
        n_bad = bad.Count if hasattr(bad, 'Count') else len(bad)
        for i in range(n_bad):
            idx = int(bad[i])
            if idx < 0:
                continue
            cell = mesh.Cell(idx)
            pts.append((float(cell.Point.X), float(cell.Point.Y)))
    except Exception:
        pass

    if pts:
        return pts

    try:
        threshold = cell_size * min_ratio
        perim_faces = []
        for f in range(int(mesh.FaceCount)):
            if mesh.FaceIsPerimeter(f):
                length = float(mesh.FaceSegment(f).Length)
                perim_faces.append((length, f))
        if not perim_faces:
            return []
        short_faces = [(ln, f) for ln, f in perim_faces if ln < threshold]
        if not short_faces:
            sorted_faces = sorted(perim_faces)
            n_fallback = max(1, len(sorted_faces) // 20)
            short_faces = sorted_faces[:n_fallback]
        for _length, f in short_faces:
            mp = mesh.FaceSegment(f).MidPoint()
            pts.append((float(mp.X), float(mp.Y)))
    except Exception:
        pass

    return pts


def _iter_bc_flow_area_groups(hf):
    """Yield 2D flow-area groups with per-area ``BC Lines`` groups.

    Used only by :meth:`GeomMesh.fix_bc_conflicts`. HEC-RAS does not write
    per-area ``BC Lines`` groups (it keeps 2D BC lines in
    ``Geometry/Boundary Condition Lines``, read by
    :meth:`GeomMesh.detect_bc_conflicts`); ``fix_bc_conflicts`` rejects files
    whose global table holds BC lines before calling this helper.
    """
    root_key = "Geometry/2D Flow Areas"
    if root_key not in hf:
        return

    required = {
        "BC Lines",
        "FacePoints Coordinate",
        "Faces FacePoint Indexes",
        "Faces Perimeter Info",
    }
    for key in hf[root_key].keys():
        candidate = hf[f"{root_key}/{key}"]
        if not hasattr(candidate, "keys"):
            continue
        if required.issubset(set(candidate.keys())):
            yield candidate


def _read_bc_features(area_group, shapely_line_cls) -> list[dict]:
    """Read BC geometries for one 2D flow area."""
    bcs = []
    for bc_name in area_group["BC Lines"].keys():
        bc_feature = area_group["BC Lines"][bc_name]
        if not hasattr(bc_feature, "keys") or "Coordinates" not in bc_feature:
            continue
        coords = read_typed(bc_feature["Coordinates"], slice(None))
        bc_type_raw = read_attr(bc_feature, "Type", "")
        if hasattr(bc_type_raw, "decode"):
            bc_type = bc_type_raw.decode("utf-8", errors="replace").strip("\x00").strip()
        else:
            bc_type = str(bc_type_raw)
        geom = shapely_line_cls(coords[:, :2]) if len(coords) >= 2 else None
        bcs.append(
            {
                "name": bc_name,
                "type": bc_type,
                "geom": geom,
            }
        )
    return bcs


def _read_bc_face_segments(area_group, shapely_line_cls) -> List[tuple]:
    """Read perimeter faces for one 2D flow area."""
    face_segments: List[tuple] = []
    fp_coords = read_typed(area_group["FacePoints Coordinate"], slice(None))
    face_fp_idx = read_typed(area_group["Faces FacePoint Indexes"], slice(None))
    perim_info = read_typed(area_group["Faces Perimeter Info"], slice(None))

    for fid in range(len(face_fp_idx)):
        row = perim_info[fid]
        if hasattr(row, "__len__"):
            if int(row[0]) == 0 and int(row[1]) == 0:
                continue
        elif not row:
            continue
        fp_a, fp_b = int(face_fp_idx[fid][0]), int(face_fp_idx[fid][1])
        a = fp_coords[fp_a]
        b = fp_coords[fp_b]
        face_segments.append((fid, shapely_line_cls([a, b])))

    return face_segments


_BC_LINES_GROUP = "Geometry/Boundary Condition Lines"
_BC_EVENT_GROUP = "Event Conditions/Unsteady/Boundary Conditions"


def _read_bc_lines_by_area(hf) -> dict[str, list]:
    """Read ``Geometry/Boundary Condition Lines`` grouped by their ``SA-2D`` area.

    Each BC line is one row of ``Attributes`` (``Name``, ``SA-2D``, ``Type``)
    with its polyline in ``Polyline Info``/``Parts``/``Points``. ``Type`` is
    the geometry's line kind as stored (``External`` or ``Internal``).
    """
    by_area: dict[str, list] = {}
    for feature in _hdf_polyline_features(hf, _BC_LINES_GROUP):
        associations = feature["associations"]
        area_name = associations[0] if associations else ""
        by_area.setdefault(area_name, []).append(
            {
                "name": feature["name"],
                "type": feature["structure_type"],
                "geom": feature["geometry"],
            }
        )
    return by_area


def _global_bc_line_count(hf) -> int:
    """Number of BC lines in ``Geometry/Boundary Condition Lines`` (0 if absent)."""
    if _BC_LINES_GROUP not in hf:
        return 0
    group = hf[_BC_LINES_GROUP]
    if "Attributes" not in group:
        return 0
    shape = group["Attributes"].shape
    return int(shape[0]) if shape else 0


def _read_normal_depth_bc_lines(hf) -> set:
    """``(2D area, BC line)`` pairs a plan HDF assigns a Normal Depth boundary.

    The hydraulic boundary type is not part of the geometry; a plan HDF records
    it under ``Event Conditions/Unsteady/Boundary Conditions/Normal Depths``,
    one entry per line with ``2D Flow Area`` and ``BC Line`` attributes.
    Geometry-only HDFs have no such group and give an empty set.
    """
    group_path = f"{_BC_EVENT_GROUP}/Normal Depths"
    if group_path not in hf:
        return set()
    pairs = set()
    group = hf[group_path]
    for key in group.keys():
        entry = group[key]
        area = read_attr(entry, "2D Flow Area", None)
        line = read_attr(entry, "BC Line", None)
        if area is None or line is None:
            continue
        pairs.add((_decode_hdf_text(area), _decode_hdf_text(line)))
    return pairs


def _iter_perimeter_face_areas(hf):
    """Yield ``(area_name, area_group, physical_cell_count)`` for 2D areas.

    Perimeter faces are identified from ``Faces Cell Indexes``: HEC-RAS
    numbers a 2D area's physical cells first and the ghost cells outside its
    perimeter after them (``Attributes`` ``Cell Count`` is the physical
    count), so a face is on the perimeter exactly when one of its cells is a
    ghost cell. Areas without ``Cell Count`` or face tables are skipped.
    """
    attributes_path = "Geometry/2D Flow Areas/Attributes"
    if attributes_path not in hf:
        return
    attributes = read_typed(hf[attributes_path])
    fields = attributes.dtype.names or ()
    if "Name" not in fields or "Cell Count" not in fields:
        return
    required = (
        "Faces Cell Indexes",
        "Faces FacePoint Indexes",
        "FacePoints Coordinate",
    )
    for row in attributes:
        area_name = _decode_hdf_text(row["Name"])
        area_path = f"Geometry/2D Flow Areas/{area_name}"
        if area_path not in hf:
            continue
        area_group = hf[area_path]
        if not all(name in area_group for name in required):
            continue
        yield area_name, area_group, int(row["Cell Count"])


def _read_perimeter_face_lines(area_group, cell_count, shapely_line_cls) -> List[tuple]:
    """Read ``(face_id, LineString)`` for every perimeter face of one 2D area.

    A face's line is its start face point, its ``Faces Perimeter Values``
    rows when ``Faces Perimeter Info`` gives a positive count, then its end
    face point, as :meth:`HdfMesh.get_mesh_cell_faces` builds it.
    """
    import numpy as np

    face_cells = np.asarray(read_typed(area_group["Faces Cell Indexes"]))
    perimeter_ids = np.flatnonzero((face_cells >= cell_count).any(axis=1))
    if not len(perimeter_ids):
        return []
    face_points = np.asarray(read_typed(area_group["Faces FacePoint Indexes"]))
    fp_coords = np.asarray(read_typed(area_group["FacePoints Coordinate"]))
    has_info = "Faces Perimeter Info" in area_group
    perimeter_info = (
        np.asarray(read_typed(area_group["Faces Perimeter Info"])) if has_info else None
    )
    perimeter_values = (
        np.asarray(read_typed(area_group["Faces Perimeter Values"]))
        if has_info and "Faces Perimeter Values" in area_group
        else None
    )
    face_lines: List[tuple] = []
    for face_id in perimeter_ids:
        fp_a, fp_b = int(face_points[face_id][0]), int(face_points[face_id][1])
        coords = [fp_coords[fp_a][:2]]
        if perimeter_info is not None:
            start, count = int(perimeter_info[face_id][0]), int(perimeter_info[face_id][1])
            if count > 0:
                if perimeter_values is None or start < 0 or start + count > len(perimeter_values):
                    raise RuntimeError(
                        f"{area_group.name}/Faces Perimeter Info row {face_id} "
                        "points outside Faces Perimeter Values"
                    )
                coords.extend(perimeter_values[start:start + count][:, :2])
        coords.append(fp_coords[fp_b][:2])
        face_lines.append((int(face_id), shapely_line_cls(coords)))
    return face_lines


def _localized_douglas_peucker(perim, error_midpoints, cell_size, tol, ns, buf_multiplier=3.0):
    """Tier 4: simplify perimeter only within buffer zones around error locations.

    Vertices outside error zones are preserved exactly. Contiguous in-zone
    runs are simplified via LineString.simplify() with the flanking
    out-of-zone vertices as anchors so endpoints stay pinned.
    """
    try:
        from shapely.geometry import LineString

        from RasMapperLib import PointM as _PointM    # type: ignore
        from RasMapperLib import PointMs as _PointMs   # type: ignore
        from RasMapperLib import Polygon as _Polygon   # type: ignore

        buf_sq = (cell_size * buf_multiplier) ** 2

        n = perim.Count
        coords = [(float(perim.PointM(i).X), float(perim.PointM(i).Y))
                  for i in range(n)]
        if len(coords) > 1 and coords[0] == coords[-1]:
            coords = coords[:-1]
        n = len(coords)

        if n < 3:
            return perim

        in_zone = [False] * n
        for i, (vx, vy) in enumerate(coords):
            for (ex, ey) in error_midpoints:
                dx = vx - ex
                dy = vy - ey
                if dx * dx + dy * dy <= buf_sq:
                    in_zone[i] = True
                    break

        if not any(in_zone):
            return perim

        if all(in_zone):
            return _douglas_peucker_polygon(perim, tol, ns)

        start = next(i for i in range(n) if not in_zone[i])
        coords = coords[start:] + coords[:start]
        in_zone = in_zone[start:] + in_zone[:start]

        result_coords: list = []
        i = 0
        while i < n:
            if not in_zone[i]:
                result_coords.append(coords[i])
                i += 1
            else:
                run_start = i
                while i < n and in_zone[i]:
                    i += 1
                run_end = i

                anchor_before = coords[run_start - 1]
                anchor_after = coords[run_end % n]

                run_pts = [anchor_before] + coords[run_start:run_end] + [anchor_after]

                if len(run_pts) > 3:
                    simplified_pts = list(
                        LineString(run_pts).simplify(tol, preserve_topology=False).coords
                    )
                    inner = simplified_pts[1:-1]
                else:
                    inner = coords[run_start:run_end]

                result_coords.extend(inner)

        if len(result_coords) < 3:
            return perim

        result_coords.append(result_coords[0])

        pt_list = _PointMs()
        for x, y in result_coords:
            pt_list.Add(_PointM(float(x), float(y)))

        return _Polygon(pt_list)

    except ImportError:
        logger.warning("Shapely not available for localized Douglas-Peucker")
        return perim
    except Exception as exc:
        logger.warning(f"Localized Douglas-Peucker failed: {exc}")
        return perim


def _normalize_positive_value(
    value: Optional[float],
    field_name: str,
    *,
    allow_none: bool = False,
) -> Optional[float]:
    """Normalize numeric inputs that must be strictly positive."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{field_name} must be provided")

    normalized = float(value)
    if normalized <= 0.0:
        raise ValueError(f"{field_name} must be greater than 0.0")
    return normalized


def _set_breakline_spacing_impl(
    geom_text_path: Path,
    near: Optional[float],
    far: Optional[float],
    near_repeats: Optional[int] = None,
    protection_radius: Optional[int] = None,
    breakline_name: Optional[str] = None,
    breakline_fid: Optional[int] = None,
    all_breaklines: bool = False,
    _log_summary: bool = True,
) -> Path:
    """Edit BreakLine spacing properties in .g## text file.

    Target selection (exactly one):
    - *breakline_name*: match by name
    - *breakline_fid*: match by 0-based index in file order
    - *all_breaklines*: every breakline
    """
    near = _normalize_positive_value(near, "near", allow_none=True)
    far = _normalize_positive_value(far, "far", allow_none=True)
    lines = geom_text_path.read_text(encoding="utf-8", errors="replace").splitlines(
        keepends=True
    )

    if breakline_name is not None:
        matches = [
            i for i, line in enumerate(lines)
            if line.startswith("BreakLine Name=")
            and line.split("=", 1)[1].strip() == breakline_name
        ]
        if len(matches) > 1:
            raise ValueError(
                f"Multiple breaklines named '{breakline_name}' "
                f"(count={len(matches)}). Use breakline_fid for "
                f"disambiguation — call get_breakline_names() to "
                f"inspect FID-to-name mapping."
            )

    in_target_block = all_breaklines
    found_target = False
    bl_index = -1
    modified = []
    for line in lines:
        if line.startswith("BreakLine Name="):
            bl_index += 1
            name = line.split("=", 1)[1].strip()
            if all_breaklines:
                in_target_block = True
            elif breakline_fid is not None:
                in_target_block = bl_index == breakline_fid
                if in_target_block:
                    found_target = True
            elif breakline_name is not None:
                in_target_block = name == breakline_name
                if in_target_block:
                    found_target = True
            else:
                in_target_block = False

        if in_target_block:
            if near is not None and line.startswith("BreakLine CellSize Min="):
                line = f"BreakLine CellSize Min={near:.6f}\n"
            elif far is not None and line.startswith("BreakLine CellSize Max="):
                line = f"BreakLine CellSize Max={far:.6f}\n"
            elif near_repeats is not None and line.startswith("BreakLine Near Repeats="):
                line = f"BreakLine Near Repeats={int(near_repeats)}\n"
            elif protection_radius is not None and line.startswith("BreakLine Protection Radius="):
                line = f"BreakLine Protection Radius={int(protection_radius)}\n"
        modified.append(line)

    if not all_breaklines and not found_target:
        target_desc = (
            f"FID {breakline_fid}" if breakline_fid is not None
            else f"'{breakline_name}'"
        )
        raise ValueError(
            f"Breakline {target_desc} not found in {geom_text_path.name}"
        )

    backup = geom_text_path.with_suffix(geom_text_path.suffix + ".bak")
    shutil.copy2(geom_text_path, backup)
    tmp = geom_text_path.with_suffix(geom_text_path.suffix + ".tmp")
    _write_ras_text(tmp, "".join(modified), encoding="utf-8")
    tmp.replace(geom_text_path)
    target = (
        f"FID {breakline_fid}" if breakline_fid is not None
        else breakline_name or "ALL"
    )
    log_fn = logger.info if _log_summary else logger.debug
    log_fn(
        f"Breakline spacing [{target}]: near={near}, far={far} "
        f"→ {geom_text_path.name}"
    )
    return backup


def _read_breakline_names_from_text(
    geom_text_path: Path,
) -> list[tuple[int, str]]:
    """Return (fid, name) for every breakline in .g## text, in file order."""
    text = geom_text_path.read_text(encoding="utf-8", errors="replace")
    result = []
    bl_index = -1
    for line in text.splitlines():
        if line.startswith("BreakLine Name="):
            bl_index += 1
            name = line.split("=", 1)[1].strip()
            result.append((bl_index, name))
    return result


def _set_breakline_name_impl(
    geom_text_path: Path,
    new_name: str,
    breakline_fid: Optional[int] = None,
    old_name: Optional[str] = None,
) -> Path:
    """Rename a breakline in .g## text by FID or current name."""
    lines = geom_text_path.read_text(encoding="utf-8", errors="replace").splitlines(
        keepends=True
    )
    bl_index = -1
    found = False
    modified = []
    for line in lines:
        if line.startswith("BreakLine Name="):
            bl_index += 1
            name = line.split("=", 1)[1].strip()
            match = False
            if breakline_fid is not None:
                match = bl_index == breakline_fid
            elif old_name is not None:
                match = name == old_name
            if match:
                if found:
                    raise ValueError(
                        f"Multiple breaklines match {repr(old_name)}; "
                        f"use breakline_fid for disambiguation."
                    )
                found = True
                line = f"BreakLine Name={new_name}\n"
        modified.append(line)

    if not found:
        target = (
            f"FID {breakline_fid}" if breakline_fid is not None
            else repr(old_name)
        )
        raise ValueError(
            f"Breakline {target} not found in {geom_text_path.name}"
        )

    backup = geom_text_path.with_suffix(geom_text_path.suffix + ".bak")
    shutil.copy2(geom_text_path, backup)
    tmp = geom_text_path.with_suffix(geom_text_path.suffix + ".tmp")
    _write_ras_text(tmp, "".join(modified), encoding="utf-8")
    tmp.replace(geom_text_path)
    logger.info(f"Renamed breakline → '{new_name}' in {geom_text_path.name}")
    return backup


def _read_breakline_spacing_from_text(
    geom_text_path: Path,
) -> list[tuple[int, str, float, float, int, int]]:
    """Read per-breakline spacing properties from .g## text file.

    Returns list of (fid, name, near, far, near_repeats, protection_radius)
    tuples in file order.  *fid* is the 0-based index.
    """
    text = geom_text_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    result = []
    in_block = False
    current_name = ""
    near_val = 0.0
    far_val = 0.0
    nr_val = 0
    pr_val = 0
    bl_index = -1
    for line in lines:
        if line.startswith("BreakLine Name="):
            if in_block:
                result.append((bl_index, current_name, near_val, far_val, nr_val, pr_val))
            bl_index += 1
            in_block = True
            current_name = line.split("=", 1)[1].strip()
            near_val = 0.0
            far_val = 0.0
            nr_val = 0
            pr_val = 0
        elif line.startswith("BreakLine CellSize Min="):
            try:
                near_val = float(line.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
        elif line.startswith("BreakLine CellSize Max="):
            try:
                far_val = float(line.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
        elif line.startswith("BreakLine Near Repeats="):
            try:
                nr_val = int(line.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
        elif line.startswith("BreakLine Protection Radius="):
            try:
                pr_val = int(line.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
    if in_block:
        result.append((bl_index, current_name, near_val, far_val, nr_val, pr_val))
    return result


def _sync_breakline_spacing_text_to_hdf(
    text_path: Path, hdf_path: Path
) -> None:
    """Sync breakline spacing from .g01 text (source of truth) into HDF.

    RegenerateMeshPoints reads spacing from the HDF, not from text.
    The existing HDF workspace may not yet reflect current run parameters.
    """
    try:
        import h5py
        bl_spacings = _read_breakline_spacing_from_text(text_path)
        if not bl_spacings:
            return
        bl_key = "Geometry/2D Flow Area Break Lines/Attributes"
        with h5py.File(str(hdf_path), "r+") as hf:
            if bl_key not in hf:
                return
            data = hf[bl_key][:]
            if "Cell Spacing Near" not in data.dtype.names:
                return
            changed = False
            has_nr = "Near Repeats" in data.dtype.names
            has_pr = "Protection Radius" in data.dtype.names
            for fid, _name, t_near, t_far, t_nr, t_pr in bl_spacings:
                if fid >= len(data):
                    break
                # 0.0 means "not set in text" for spacing; skip to preserve HDF value
                if t_near > 0 and abs(float(data["Cell Spacing Near"][fid]) - t_near) > 0.001:
                    data["Cell Spacing Near"][fid] = t_near
                    changed = True
                if t_far > 0 and abs(float(data["Cell Spacing Far"][fid]) - t_far) > 0.001:
                    data["Cell Spacing Far"][fid] = t_far
                    changed = True
                # Negative Near Repeats retains its existing unspecified behavior.
                # Protection Radius instead uses native Boolean text -1/0/1.
                if has_nr and t_nr >= 0 and int(data["Near Repeats"][fid]) != t_nr:
                    data["Near Repeats"][fid] = t_nr
                    changed = True
                if has_pr:
                    protection_flag = _protection_radius_flag(t_pr)
                    if int(data["Protection Radius"][fid]) != protection_flag:
                        data["Protection Radius"][fid] = protection_flag
                        changed = True
            if changed:
                _write_compound_fields(
                    hf[bl_key],
                    data,
                    (
                        "Cell Spacing Near",
                        "Cell Spacing Far",
                        *(("Near Repeats",) if has_nr else ()),
                        *(("Protection Radius",) if has_pr else ()),
                    ),
                )
                logger.debug(
                    f"Synced {len(bl_spacings)} breakline spacings "
                    f"from text → HDF"
                )
    except Exception as exc:
        logger.warning(
            f"Could not sync breakline spacing to HDF: {exc}"
        )


def _parse_optional_float(value: str | None) -> float | None:
    """Parse a geometry numeric field, returning None for blanks."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return float(stripped)
    except ValueError:
        return None


def _decode_hdf_text(value: Any) -> str:
    """Decode an HDF scalar/string value to text."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    if hasattr(value, "decode"):
        try:
            return value.decode("utf-8", errors="replace").strip()
        except Exception:
            pass
    return str(value).strip()


def _read_mesh_metadata_from_text(
    geom_text_path: Path,
) -> dict[str, dict[str, float | int | None]]:
    """Read per-2D-area mesh seed count and spacing from geometry text.

    Only 2D flow areas are returned. A 1D storage area (``Storage Area
    Is2D=0``) can keep point-generation data and computation points from an
    earlier 2D definition; HEC-RAS never compiles it into
    ``Geometry/2D Flow Areas``, so it is excluded. Blocks without an ``Is2D``
    record keep the previous behavior.
    """
    text = geom_text_path.read_text(encoding="utf-8", errors="replace")
    metadata: dict[str, dict[str, float | int | None]] = {}
    current_area: str | None = None
    not_2d: set[str] = set()

    for line in text.splitlines():
        if line.startswith("Storage Area="):
            current_area = line.split("=", 1)[1].split(",", 1)[0].strip()
            metadata.setdefault(
                current_area,
                {
                    "seed_count": None,
                    "spacing_dx": None,
                    "spacing_dy": None,
                },
            )
            continue

        if current_area is None:
            continue

        if line.startswith("Storage Area Is2D="):
            try:
                is_2d = int(line.split("=", 1)[1].strip()) == -1
            except ValueError:
                is_2d = False
            if is_2d:
                not_2d.discard(current_area)
            else:
                not_2d.add(current_area)
            continue

        if line.startswith("Storage Area Point Generation Data="):
            parts = line.split("=", 1)[1].split(",")
            spacing_dx = _parse_optional_float(parts[2] if len(parts) > 2 else None)
            spacing_dy = _parse_optional_float(parts[3] if len(parts) > 3 else None)
            metadata[current_area]["spacing_dx"] = spacing_dx
            metadata[current_area]["spacing_dy"] = spacing_dy
            continue

        if line.startswith("Storage Area 2D Points="):
            try:
                metadata[current_area]["seed_count"] = int(
                    line.split("=", 1)[1].strip()
                )
            except (IndexError, ValueError):
                metadata[current_area]["seed_count"] = None

    return {name: area for name, area in metadata.items() if name not in not_2d}


def _read_mesh_metadata_from_hdf(
    hdf_path: Path,
) -> dict[str, dict[str, float | int | str | None]]:
    """Read per-2D-area mesh cell count and spacing from compiled geometry HDF."""
    import h5py

    metadata: dict[str, dict[str, float | int | str | None]] = {}
    attrs_key = "Geometry/2D Flow Areas/Attributes"
    flow_areas_key = "Geometry/2D Flow Areas"

    with h5py.File(str(hdf_path), "r") as hf:
        if attrs_key in hf:
            data = read_typed(hf[attrs_key], slice(None))
            dtype_names = data.dtype.names or ()
            for i in range(len(data)):
                if "Name" in dtype_names:
                    area_name = _decode_hdf_text(data["Name"][i])
                else:
                    area_name = f"<index {i}>"
                if not area_name:
                    continue

                row = metadata.setdefault(
                    area_name,
                    {
                        "cell_count": None,
                        "cell_count_source": None,
                        "spacing_dx": None,
                        "spacing_dy": None,
                    },
                )
                if "Cell Count" in dtype_names:
                    try:
                        row["cell_count"] = int(data["Cell Count"][i])
                        row["cell_count_source"] = "Attributes/Cell Count"
                    except (TypeError, ValueError):
                        pass
                if "Spacing dx" in dtype_names:
                    try:
                        row["spacing_dx"] = float(data["Spacing dx"][i])
                    except (TypeError, ValueError):
                        pass
                if "Spacing dy" in dtype_names:
                    try:
                        row["spacing_dy"] = float(data["Spacing dy"][i])
                    except (TypeError, ValueError):
                        pass

        if flow_areas_key in hf:
            for area_name in hf[flow_areas_key].keys():
                if area_name == "Attributes":
                    continue
                row = metadata.setdefault(
                    area_name,
                    {
                        "cell_count": None,
                        "cell_count_source": None,
                        "spacing_dx": None,
                        "spacing_dy": None,
                    },
                )
                if row.get("cell_count") is None:
                    cells_key = f"{flow_areas_key}/{area_name}/Cells Center Coordinate"
                    if cells_key in hf:
                        row["cell_count"] = int(hf[cells_key].shape[0])
                        row["cell_count_source"] = "Cells Center Coordinate"

    return metadata


def _read_cell_size_from_text(
    geom_text_path: Path,
    mesh_name: str | None = None,
    mesh_index: int = 0,
) -> float | None:
    """Read base mesh cell size from geometry text point-generation data."""
    metadata = _read_mesh_metadata_from_text(geom_text_path)
    if mesh_name is not None:
        area = metadata.get(mesh_name)
        if area is None:
            return None
        dx = area.get("spacing_dx")
        return float(dx) if isinstance(dx, (int, float)) and dx > 0 else None

    areas = list(metadata.values())
    if 0 <= mesh_index < len(areas):
        dx = areas[mesh_index].get("spacing_dx")
        if isinstance(dx, (int, float)) and dx > 0:
            return float(dx)

    for area in areas:
        dx = area.get("spacing_dx")
        if isinstance(dx, (int, float)) and dx > 0:
            return float(dx)
    return None


def _read_cell_size_from_hdf(
    hdf_path: Path, mesh_name: str | None = None
) -> float:
    """Read cell size from HDF Attributes ``Spacing dx``.

    Returns the stored spacing for the matching mesh, or 100.0 if the
    attribute is missing, zero, or unreadable.
    """
    fallback = 100.0
    try:
        import h5py
        attrs_key = "Geometry/2D Flow Areas/Attributes"
        with h5py.File(str(hdf_path), "r") as hf:
            if attrs_key not in hf:
                return fallback
            data = read_typed(hf[attrs_key], slice(None))
            if "Spacing dx" not in data.dtype.names:
                return fallback
            for i in range(len(data)):
                if mesh_name is not None and "Name" in data.dtype.names:
                    row_name = data["Name"][i].decode().strip()
                    if row_name != mesh_name:
                        continue
                dx = float(data["Spacing dx"][i])
                if dx > 0:
                    return dx
    except Exception as exc:
        reraise_required(exc)
    return fallback


def _write_compound_fields(dataset, data, fields) -> None:
    """Write selected members of a compound HDF table, leaving the others as stored.

    Assigning a whole compound array back through h5py re-encodes every
    member. A native fixed-width ``Name`` written by RASGeometry.Save() can be
    exactly as long as its NULLTERM field, and that rewrite drops its last
    character (for example ``Perimeter 1`` becomes ``Perimeter``). A later
    RasMapperLib load then sees a different 2D area name. Writing only the
    changed numeric members through a subset memory type avoids touching the
    string members.
    """
    import h5py
    import numpy as np

    subset = np.dtype([(name, data.dtype[name]) for name in fields])
    values = np.empty(data.shape, dtype=subset)
    for name in fields:
        values[name] = data[name]
    dataset.id.write(
        h5py.h5s.ALL, h5py.h5s.ALL, values, mtype=h5py.h5t.py_create(subset)
    )


def _sync_cell_size_to_hdf(
    hdf_path: Path, cell_size: float, mesh_name: str | None = None
) -> None:
    """Sync cell size into HDF Attributes so RegenerateMeshPoints uses it.

    When mesh_name is given, only the matching row is updated (multi-area safe).
    """
    try:
        import h5py
        attrs_key = "Geometry/2D Flow Areas/Attributes"
        with h5py.File(str(hdf_path), "r+") as hf:
            if attrs_key not in hf:
                return
            data = hf[attrs_key][:]
            if "Spacing dx" not in data.dtype.names:
                return
            changed = False
            for i in range(len(data)):
                if mesh_name is not None and "Name" in data.dtype.names:
                    row_name = data["Name"][i].decode().strip()
                    if row_name != mesh_name:
                        continue
                if abs(float(data["Spacing dx"][i]) - cell_size) > 0.001:
                    data["Spacing dx"][i] = cell_size
                    changed = True
                if abs(float(data["Spacing dy"][i]) - cell_size) > 0.001:
                    data["Spacing dy"][i] = cell_size
                    changed = True
            if changed:
                _write_compound_fields(
                    hf[attrs_key], data, ("Spacing dx", "Spacing dy")
                )
                logger.debug(f"Synced cell size {cell_size} → HDF Spacing dx/dy")
    except Exception as exc:
        logger.warning(f"Could not sync cell size to HDF: {exc}")


def _patch_text_perimeter(
    geom_text_path: Path, perim_polygon, mesh_name: str | None = None
) -> None:
    """Write a .NET Polygon's vertices to the Storage Area Surface Line block.

    When mesh_name is given, only the block under the matching ``Storage Area=``
    header is replaced (multi-area safe).
    """
    n = perim_polygon.Count
    if n < 3:
        raise ValueError(f"Polygon must have >= 3 vertices, got {n}")

    def _fmt(v: float) -> str:
        int_digits = max(1, len(str(int(abs(v)))))
        n_dec = max(0, 16 - int_digits - 1)
        s = f"{v:.{n_dec}f}"
        if len(s) > 16 and n_dec > 0:
            s = f"{v:.{n_dec - 1}f}"
        return s[:16].ljust(16)

    coord_lines: list[str] = []
    for i in range(n):
        pt = perim_polygon.PointM(i)
        coord_lines.append(_fmt(float(pt.X)) + _fmt(float(pt.Y)) + "\n")

    lines = geom_text_path.read_text(encoding="utf-8", errors="replace").splitlines(
        keepends=True
    )
    modified: list[str] = []
    current_area: str | None = None
    idx = 0
    replaced = False
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("Storage Area="):
            current_area = line.split("=", 1)[1].split(",")[0].strip()
            modified.append(line)
            idx += 1
            continue
        if line.startswith("Storage Area Surface Line="):
            target = mesh_name is None or current_area == mesh_name
            if target:
                modified.append(f"Storage Area Surface Line= {n} \n")
                replaced = True
            else:
                modified.append(line)
            old_count = None
            try:
                old_count = int(line.split("=", 1)[1].strip())
            except (IndexError, ValueError):
                pass
            idx += 1
            if old_count is not None:
                skip = old_count
                while skip > 0 and idx < len(lines):
                    idx += 1
                    skip -= 1
            if target:
                modified.extend(coord_lines)
        else:
            modified.append(line)
            idx += 1

    if not replaced:
        logger.warning(f"Storage Area Surface Line block not found in {geom_text_path.name}")
        return

    _write_ras_text(geom_text_path, "".join(modified), encoding="utf-8")
    logger.debug(f"Patched perimeter → {n} vertices in {geom_text_path.name}")


def _reseed_after_perimeter_fix(
    text_path: Path,
    hdf_path: Path,
    current_perim,
    cell_size: float,
    mesh_name: str,
    hecras_dir=None,
    *,
    ras_object=None,
    require_complete_products: bool = False,
    preprocess_timeout: Optional[float] = None,
) -> dict[str, Any]:
    """Persist a repaired perimeter and refresh its compiled HDF via Ras.exe.

    Hashes cover the ordered closed XY ring serialized as compact JSON floats.
    Displacement is the maximum of vertex-to-opposite-boundary distances in
    both directions, in project length units. Area change is repaired minus
    original polygon area, in squared project units. Metrics use the actual
    written ring, including fixed-width writer rounding.
    """
    from shapely.geometry import Point, Polygon

    from .GeomStorage import GeomStorage

    # Resolve the execution context before any destructive geometry write.
    _find_plan_for_geometry(text_path, ras_object=ras_object)
    original = _text_flow_area_perimeter(text_path, mesh_name)
    if original is None:
        raise ValueError(f"No authored perimeter for 2D flow area '{mesh_name}'")
    coordinates = [
        (float(current_perim.PointM(i).X), float(current_perim.PointM(i).Y))
        for i in range(current_perim.Count)
    ]
    candidate = Polygon(coordinates)
    if candidate.is_empty or not candidate.is_valid or candidate.area <= 0:
        raise ValueError("Perimeter repair produced an invalid or empty polygon")
    backup = GeomStorage.set_2d_flow_area_perimeter(
        text_path,
        flow_area_name=mesh_name,
        geometry=candidate,
        point_generation_data=(None, None, cell_size, cell_size),
        create_backup=True,
    )
    repaired = _text_flow_area_perimeter(text_path, mesh_name)
    if repaired is None:
        raise RuntimeError("Written repaired perimeter could not be read back")
    original_polygon = Polygon(original)
    repaired_polygon = Polygon(repaired)

    def ring_hash(polygon):
        ring = [[float(x), float(y)] for x, y in polygon.exterior.coords]
        return hashlib.sha256(
            json.dumps(ring, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()

    evidence = {
        "original_perimeter_hash": ring_hash(original_polygon),
        "repaired_perimeter_hash": ring_hash(repaired_polygon),
        "max_vertex_displacement": max(
            max(Point(xy).distance(repaired_polygon.boundary) for xy in original),
            max(Point(xy).distance(original_polygon.boundary) for xy in repaired),
        ),
        "area_change": repaired_polygon.area - original_polygon.area,
        "backup_path": str(backup),
    }
    # Log evidence before execution so a failed handoff remains traceable.
    logger.info("[%s] Persisted perimeter repair: %s", mesh_name, evidence)
    seeds = GeomMesh.generate_computation_points(
        text_path,
        mesh_name=mesh_name,
        cell_size=cell_size,
        hecras_dir=hecras_dir,
        ras_object=ras_object,
    )
    if not seeds.ok or seeds.cell_count <= 0:
        raise RuntimeError(
            f"Repaired perimeter seed generation failed: {seeds.error_message}"
        )
    _recompile_geometry_hdf_via_rasexe(
        text_path, hdf_path, ras_object=ras_object,
        require_complete_products=require_complete_products,
        preprocess_timeout=preprocess_timeout,
    )
    _ensure_hdf(text_path, require_current=True, mesh_name=mesh_name, require_complete_products=require_complete_products)
    return evidence


def _set_point_generation_data(
    geom_text_path: Path, cell_size: float, mesh_name: str | None = None
) -> None:
    """Update Storage Area Point Generation Data in .g## text file.

    When mesh_name is given, only the block under the matching ``Storage Area=``
    header is modified (multi-area safe).
    """
    text = geom_text_path.read_text(encoding="utf-8", errors="replace")
    prefix = "Storage Area Point Generation Data="
    new_line = f"{prefix},,{cell_size:.6f},{cell_size:.6f}\n"
    lines = text.splitlines(keepends=True)
    modified = []
    current_area: str | None = None
    for line in lines:
        if line.startswith("Storage Area="):
            current_area = line.split("=", 1)[1].split(",")[0].strip()
        if line.startswith(prefix):
            if mesh_name is None or current_area == mesh_name:
                modified.append(new_line)
            else:
                modified.append(line)
        else:
            modified.append(line)
    _write_ras_text(geom_text_path, "".join(modified), encoding="utf-8")


def _looks_like_storage_area_seed_line(line: str) -> bool:
    """Return True when a line matches the packed seed-coordinate layout."""
    stripped = line.strip()
    if not stripped:
        return False

    parts = stripped.split()
    if len(parts) not in {2, 4}:
        return False

    try:
        for part in parts:
            float(part)
    except ValueError:
        return False

    return True


def _format_seed_coordinate(value: float, *, strict: bool = False) -> str:
    """Native 16-character seed field; explicit writers reject field overflow."""
    int_digits = max(1, len(str(int(abs(value)))))
    n_dec = max(0, 16 - int_digits - 1)
    text = f"{value:.{n_dec}f}"
    if len(text) > 16 and n_dec > 0:
        text = f"{value:.{n_dec - 1}f}"
    if strict and len(text) > 16:
        raise ValueError("computation point coordinate exceeds a native 16-character field")
    return text[:16].ljust(16)


def _replace_hdf_area_seeds(hdf_path: Path, mesh_name: str, cell_centers) -> int:
    """Make the geometry HDF seed tables hold exactly one area's new seeds.

    ``Geometry/2D Flow Areas/Cell Info`` packs one ``[start, count]`` row per
    area into the collection-level ``Cell Points`` table. RASGeometry.Save()
    rewrites the area mesh but can leave these seed rows unchanged, so a
    regenerated mesh with a different seed count kept the previous seeds (and
    any rows beyond the new count) in the HDF. This replaces the selected
    area's block with the coordinates written to the geometry text, repacks
    the other areas' blocks unchanged, and writes both datasets at their new
    exact size.

    Returns:
        int: Number of seed rows written for ``mesh_name``.

    Raises:
        ValueError: If the HDF does not identify ``mesh_name`` exactly once or
            its seed tables are malformed or incomplete (only one of
            ``Cell Info`` and ``Cell Points`` exists).
    """
    import h5py
    import numpy as np

    # Store the values the 16-character text fields represent, so the HDF
    # mirror and the authored text describe the same seeds.
    seeds = np.asarray(
        [
            [float(_format_seed_coordinate(float(x))), float(_format_seed_coordinate(float(y)))]
            for x, y in np.asarray(cell_centers, dtype=np.float64).reshape(-1, 2)
        ],
        dtype=np.float64,
    ).reshape(-1, 2)
    base = "Geometry/2D Flow Areas"
    with h5py.File(str(hdf_path), "r+") as hdf:
        group = hdf[base]
        attrs = group["Attributes"][()]
        names = [_decode_hdf_text(value) for value in attrs["Name"]]
        if names.count(mesh_name) != 1:
            raise ValueError(
                f"Geometry HDF does not identify 2D flow area {mesh_name!r} exactly once"
            )
        index = names.index(mesh_name)
        has_info, has_points = "Cell Info" in group, "Cell Points" in group
        if has_info != has_points:
            # Rebuilding from one table would treat every other area's seeds
            # as empty and zero them in the rewritten pair.
            present = "Cell Info" if has_info else "Cell Points"
            absent = "Cell Points" if has_info else "Cell Info"
            raise ValueError(
                f"Geometry HDF seed tables are incomplete: {present!r} exists "
                f"without {absent!r}"
            )
        if has_info:
            info = np.asarray(group["Cell Info"][()], dtype=np.int64)
            points = np.asarray(group["Cell Points"][()], dtype=np.float64)
            if (
                info.ndim != 2
                or info.shape[0] != len(names)
                or info.shape[1] < 2
                or points.ndim != 2
                or (len(points) and points.shape[1] != 2)
            ):
                raise ValueError("Geometry HDF seed tables are malformed")
            blocks = []
            for start, count in info[:, :2]:
                if start < 0 or count < 0 or start + count > len(points):
                    raise ValueError("Geometry HDF Cell Info is outside Cell Points")
                blocks.append(points[start:start + count].reshape(-1, 2))
            info_dtype = group["Cell Info"].dtype
            points_dtype = group["Cell Points"].dtype
        else:
            blocks = [np.empty((0, 2), dtype=np.float64) for _ in names]
            info_dtype, points_dtype = np.dtype(np.int32), np.dtype(np.float64)
        blocks[index] = seeds
        counts = np.array([len(block) for block in blocks], dtype=np.int64)
        starts = np.concatenate(([0], np.cumsum(counts)[:-1]))
        new_info = np.column_stack((starts, counts)).astype(info_dtype)
        new_points = (
            np.concatenate(blocks) if blocks else np.empty((0, 2))
        ).astype(points_dtype)
        # Stage both tables under temporary names first. A failure while
        # writing them (for example, a full disk) then leaves the original
        # pair intact; only the final metadata-only swap replaces them.
        staged: list[tuple[str, str]] = []
        try:
            for name, values in (("Cell Info", new_info), ("Cell Points", new_points)):
                temp = f"{name} (seed replacement)"
                if temp in group:
                    del group[temp]
                dataset = group.create_dataset(
                    temp,
                    data=values,
                    maxshape=(None, values.shape[1]),
                    chunks=True if len(values) else None,
                )
                staged.append((name, temp))
                if name in group:
                    for key, value in group[name].attrs.items():
                        dataset.attrs[key] = value
        except BaseException:
            for _, temp in staged:
                if temp in group:
                    del group[temp]
            raise
        # Swap with rollback: move each original aside, move the staged table
        # into place, and delete the originals only after every move succeeds.
        # Any failure restores the original pair under its normal names.
        aside: list[tuple[str, str]] = []
        placed: list[str] = []
        try:
            for name, temp in staged:
                if name in group:
                    original = f"{name} (seed replacement original)"
                    if original in group:
                        del group[original]
                    group.move(name, original)
                    aside.append((name, original))
                group.move(temp, name)
                placed.append(name)
        except BaseException:
            for name in placed:
                if name in group:
                    del group[name]
            for name, original in aside:
                if original in group and name not in group:
                    group.move(original, name)
            for _, temp in staged:
                if temp in group:
                    del group[temp]
            raise
        for _, original in aside:
            if original in group:
                del group[original]
    # Attributes is left as RASGeometry.Save() wrote it. Rewriting a compound
    # row through h5py re-encodes the native fixed-width Name field and can
    # drop its last character.
    return len(seeds)


def _patch_text_seeds(
    geom_text_path: Path, cell_centers, mesh_name: str | None = None
) -> None:
    """Replace 'Storage Area 2D Points= N' block with generated cell centers.

    When mesh_name is given, only the block under the matching ``Storage Area=``
    header is replaced (multi-area safe).
    """
    lines = _split_ras_records(geom_text_path.read_bytes().decode("utf-8"))
    n = len(cell_centers)

    def _fmt(v: float) -> str:
        return _format_seed_coordinate(v)

    coord_lines: list[str] = []
    for i in range(0, n, 2):
        if i + 1 < n:
            coord_lines.append(
                _fmt(cell_centers[i, 0]) + _fmt(cell_centers[i, 1])
                + _fmt(cell_centers[i + 1, 0]) + _fmt(cell_centers[i + 1, 1]) + "\n"
            )
        else:
            coord_lines.append(_fmt(cell_centers[i, 0]) + _fmt(cell_centers[i, 1]) + "\n")

    modified: list[str] = []
    found_block = False
    current_area: str | None = None
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("Storage Area="):
            current_area = line.split("=", 1)[1].split(",")[0].strip()
            modified.append(line)
            idx += 1
            continue
        if line.startswith("Storage Area 2D Points="):
            target = mesh_name is None or current_area == mesh_name
            if target:
                found_block = True
                modified.append(f"Storage Area 2D Points= {n} \n")
            else:
                modified.append(line)
            old_point_count = None
            try:
                old_point_count = int(line.split("=", 1)[1].strip())
            except (IndexError, ValueError):
                old_point_count = None
            idx += 1

            lines_to_skip = (
                (old_point_count + 1) // 2
                if old_point_count is not None and old_point_count >= 0
                else None
            )
            skipped = 0
            while idx < len(lines):
                if lines_to_skip is not None:
                    if skipped >= lines_to_skip:
                        break
                    idx += 1
                    if not target:
                        modified.append(lines[idx - 1])
                    skipped += 1
                    continue
                if _looks_like_storage_area_seed_line(lines[idx]):
                    idx += 1
                    if not target:
                        modified.append(lines[idx - 1])
                    skipped += 1
                    continue
                break
            if target:
                modified.extend(coord_lines)
        else:
            modified.append(line)
            idx += 1

    if not found_block:
        raise ValueError(
            f"Storage Area 2D Points block not found in geometry text: {geom_text_path}"
        )

    _write_ras_text(geom_text_path, "".join(modified), encoding="utf-8")
    _refresh_points_perimeter_time(geom_text_path, mesh_name)
    logger.debug(f"Text seeds patched → {n} points in {geom_text_path.name}")


def _refresh_points_perimeter_time(geom_text_path: Path, mesh_name: str | None) -> None:
    """Invalidate the native mesh cache after writing computation points."""
    from datetime import datetime, timedelta

    from .GeomStorage import GeomStorage

    lines = _split_ras_records(geom_text_path.read_bytes().decode("utf-8"))
    areas_with_time = set()
    area = None
    for line in lines:
        if line.startswith("Storage Area="):
            area = line.split("=", 1)[1].split(",", 1)[0].strip()
        elif line.startswith("Storage Area 2D PointsPerimeterTime="):
            areas_with_time.add(area)
    current_area = None
    found_time = False
    stamp = GeomStorage._current_timestamp()
    modified = []
    for line in lines:
        if line.startswith("Storage Area="):
            current_area = line.split("=", 1)[1].split(",", 1)[0].strip()
            found_time = False
        target = mesh_name is None or current_area == mesh_name
        if target and line.startswith("Storage Area 2D PointsPerimeterTime="):
            old_stamp = line.split("=", 1)[1].strip()
            if stamp == old_stamp:
                stamp = (datetime.strptime(stamp, "%d%b%Y %H:%M:%S") + timedelta(seconds=1)).strftime(
                    "%d%b%Y %H:%M:%S"
                )
            line = f"Storage Area 2D PointsPerimeterTime={stamp}\n"
            found_time = True
        elif (
            target and not found_time and current_area not in areas_with_time
            and line.startswith("Storage Area 2D Points=")
        ):
            modified.append(f"Storage Area 2D PointsPerimeterTime={stamp}\n")
            found_time = True
        modified.append(line)
    _write_ras_text(geom_text_path, "".join(modified), encoding="utf-8")


# ── Public API ────────────────────────────────────────────────────────────────


def _resolve_geom_text_path(
    geom_number: Union[str, Number, Path],
    ras_object=None,
) -> Path:
    """Resolve a geometry number or path to a .g## text file Path."""
    if isinstance(geom_number, Path):
        candidate = geom_number
    elif isinstance(geom_number, str):
        candidate = Path(geom_number)
    else:
        candidate = None

    if candidate is not None and candidate.is_file():
        return candidate

    try:
        from ..RasPlan import RasPlan
        resolved = RasPlan.get_geom_path(geom_number, ras_object)
        if resolved is not None and Path(resolved).is_file():
            return Path(resolved)
    except Exception as exc:
        logger.debug(f"Could not resolve geom_number via RasPlan: {exc}")

    raise FileNotFoundError(
        f"Geometry file not found for: {geom_number}"
    )


def _geometry_hdf_unavailable_message(
    geom_text_path: Path,
    hdf_path: Path,
    reason: str,
) -> str:
    return (
        f"Compiled geometry HDF is {reason}: {hdf_path}. "
        "ras-commander cannot generate .g##.hdf from .g## text with "
        "RasMapperLib; CompleteGeometryCommand completes existing HDF files "
        "and is not a text-geometry compiler. Refresh the geometry through "
        "full HEC-RAS/Ras.exe behavior, then retry."
    )


def _normalize_component_number(value: Any) -> str | None:
    """Normalize a RAS component number, accepting values like g09 or 9.0."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in {"nan", "none"}:
        return None
    if raw[0].lower() in {"g", "p", "f", "u", "c"}:
        raw = raw[1:]
    try:
        from ..RasUtils import RasUtils
        return RasUtils.normalize_ras_number(raw)
    except Exception:
        digits = raw.split(".", 1)[0]
        return digits.zfill(2) if digits.isdigit() else None


def _geometry_number_from_path(
    geom_text_path: Path,
    ras_object=None,
) -> str | None:
    """Resolve a geometry number from a geometry text path and project metadata."""
    suffix = geom_text_path.suffix
    if len(suffix) > 2 and suffix[1].lower() == "g":
        normalized = _normalize_component_number(suffix[2:])
        if normalized is not None:
            return normalized

    ras_obj = ras_object
    if ras_obj is not None and getattr(ras_obj, "geom_df", None) is not None:
        try:
            for _, row in ras_obj.geom_df.iterrows():
                row_path = row.get("full_path")
                if row_path is not None and _paths_equivalent(row_path, geom_text_path):
                    return _normalize_component_number(row.get("geom_number"))
        except Exception:
            pass
    return None


def _find_plan_for_geometry(
    geom_text_path: Path,
    ras_object=None,
) -> str:
    """Find a plan number that references a geometry text file."""
    if ras_object is None:
        from ..RasPrj import ras as ras_object

    try:
        ras_object.check_initialized()
    except Exception as exc:
        raise RuntimeError(
            "recompile_via_rasexe=True requires an initialized RasPrj object "
            "so ras-commander can find a plan that references the geometry."
        ) from exc

    geom_number = _geometry_number_from_path(geom_text_path, ras_object=ras_object)
    try:
        plan_df = ras_object.get_plan_entries()
    except Exception as exc:
        raise RuntimeError(
            "Could not read plan entries needed for geometry HDF recompilation."
        ) from exc

    for _, row in plan_df.iterrows():
        plan_number = _normalize_component_number(row.get("plan_number"))
        if plan_number is None:
            continue

        geom_path = row.get("Geom Path")
        if geom_path is not None and _paths_equivalent(geom_path, geom_text_path):
            return plan_number

        for column_name in ("geometry_number", "geom_number", "Geom File"):
            if column_name not in row:
                continue
            row_geom_number = _normalize_component_number(row.get(column_name))
            if (
                geom_number is not None
                and row_geom_number is not None
                and row_geom_number == geom_number
            ):
                return plan_number

    raise RuntimeError(
        "recompile_via_rasexe=True could not find a plan referencing "
        f"{geom_text_path.name}. Clone or assign a plan to this geometry before "
        "requesting Ras.exe recompilation."
    )


def _recompile_geometry_hdf_via_rasexe(
    geom_text_path: Path,
    hdf_path: Path,
    *,
    ras_object=None,
    require_complete_products: bool = False,
    preprocess_timeout: Optional[float] = None,
) -> Path:
    """Refresh a compiled geometry HDF from text through HEC-RAS/Ras.exe."""
    plan_number = _find_plan_for_geometry(geom_text_path, ras_object=ras_object)
    from .GeomPreprocessor import GeomPreprocessor

    allocation = os.environ.get("SLURM_CPUS_PER_TASK", "")
    workers = (
        int(allocation)
        if allocation.isascii() and allocation.isdigit() and int(allocation) > 0
        else 1
    )

    logger.info(
        f"Refreshing compiled geometry HDF for {geom_text_path.name} "
        f"through Ras.exe using plan p{plan_number}"
    )
    preprocess_result = GeomPreprocessor.run_geometry_preprocessor(
        plan_number,
        max_wait=preprocess_timeout,
        ras_object=ras_object,
        clear_geompre=True,
        force=True,
        geometry_only=True,
        require_complete_products=require_complete_products,
        native_worker_threads=workers,
    )
    if not preprocess_result.success:
        raise RuntimeError(
            "Ras.exe geometry preprocessing failed while refreshing "
            f"{hdf_path.name}: {preprocess_result.error or preprocess_result.first_error_line}"
        )
    if not hdf_path.exists():
        raise RuntimeError(
            "Ras.exe geometry preprocessing completed but did not create "
            f"{hdf_path}"
        )
    return hdf_path


def _mesh_metadata_is_meaningful(
    area: dict[str, float | int | None],
) -> bool:
    seed_count = area.get("seed_count")
    spacing_dx = area.get("spacing_dx")
    spacing_dy = area.get("spacing_dy")
    return (
        (isinstance(seed_count, int) and seed_count > 0)
        or (isinstance(spacing_dx, (int, float)) and spacing_dx > 0)
        or (isinstance(spacing_dy, (int, float)) and spacing_dy > 0)
    )


def _text_flow_area_perimeter(
    geom_text_path: Path,
    mesh_name: str,
) -> Optional["numpy.ndarray"]:
    """Read one exact 2D-area perimeter without requiring GeoPandas."""
    import numpy as np
    from .GeomStorage import GeomStorage

    lines = geom_text_path.read_text(encoding="utf-8", errors="replace").splitlines(
        keepends=True
    )
    block = GeomStorage._find_storage_area_block(lines, mesh_name)
    if block is None:
        return None
    _start, _end, block_lines = block
    info = GeomStorage._inspect_storage_area_block(block_lines)
    if not info["is_2d"] or info["surface_line_idx"] is None:
        return None
    return np.asarray(
        GeomStorage._parse_surface_line_coords(block_lines, info),
        dtype=float,
    )


def _hdf_flow_area_perimeter(
    hdf_path: Path,
    mesh_name: str,
) -> "numpy.ndarray":
    """Read one collection-level HDF perimeter before or after meshing."""
    import h5py
    import numpy as np

    with h5py.File(str(hdf_path), "r") as hdf:
        group = hdf["Geometry/2D Flow Areas"]
        attributes = read_typed(group["Attributes"])
        names = []
        for value in attributes["Name"]:
            if isinstance(value, (bytes, np.bytes_)):
                names.append(
                    bytes(value).decode("utf-8", errors="replace").rstrip("\x00").strip()
                )
            else:
                names.append(str(value).rstrip("\x00").strip())
        matches = [index for index, name in enumerate(names) if name == mesh_name]
        if len(matches) != 1:
            raise ValueError(
                f"2D flow area {mesh_name!r} resolved to {len(matches)} HDF rows"
            )
        point_start, point_count = (
            int(value) for value in read_typed(group["Polygon Info"], (matches[0], slice(None, 2)))
        )
        return np.asarray(
            read_typed(group["Polygon Points"], slice(point_start, point_start + point_count)),
            dtype=float,
        )


def _decode_hdf_text(value: Any) -> str:
    """Decode one HDF compound-field value without guessing an encoding."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace").rstrip("\x00").strip()
    try:
        import numpy as np

        if isinstance(value, np.bytes_):
            return bytes(value).decode("utf-8", errors="replace").rstrip("\x00").strip()
    except ImportError:  # pragma: no cover - NumPy is a required dependency
        pass
    return str(value).rstrip("\x00").strip()


def _hdf_attribute_text(
    attributes: Any,
    index: int,
    candidates: Sequence[str],
) -> str:
    """Read the first available text field from one compound HDF row."""
    fields = attributes.dtype.names or ()
    for candidate in candidates:
        if candidate in fields:
            return _decode_hdf_text(attributes[candidate][index])
    return ""


def _hdf_polyline_features(
    hdf: Any,
    group_path: str,
    *,
    info_name: str = "Polyline Info",
    parts_name: str = "Polyline Parts",
    points_name: str = "Polyline Points",
) -> list[dict[str, Any]]:
    """Read native polylines, resolving Parts offsets for the complete feature.

    Local offsets are valid when every part lies within the feature's point
    count and take precedence; a legacy global layout must cover the whole
    feature exactly. Malformed spans raise instead of truncating individual
    parts.
    """
    import numpy as np
    from shapely.geometry import LineString, MultiLineString

    from ..hdf.HdfBase import HdfBase

    if group_path not in hdf:
        return []
    group = hdf[group_path]
    required = ("Attributes", info_name, points_name)
    if not any(name in group for name in required):
        if group_path == "Geometry/Structures":
            count_attributes = (
                "Bridge/Culvert Count",
                "Connection Count",
                "Inline Structure Count",
                "Lateral Structure Count",
            )
            observed_counts = [
                int(read_attr(group, name))
                for name in count_attributes
                if name in group.attrs
            ]
            if observed_counts and all(count == 0 for count in observed_counts):
                return []
    missing = [name for name in required if name not in group]
    if missing:
        raise RuntimeError(
            f"{group_path} is missing required dataset(s): {', '.join(missing)}"
        )
    attributes = read_typed(group["Attributes"])
    info = read_typed(group[info_name])
    points = read_typed(group[points_name])
    if len(attributes) != len(info):
        raise RuntimeError(
            f"{group_path} Attributes rows ({len(attributes)}) do not match "
            f"{info_name} rows ({len(info)})"
        )
    parts = read_typed(group[parts_name]) if parts_name in group else None
    features: list[dict[str, Any]] = []
    for index, row in enumerate(info):
        if len(row) < 2 or any(
            not np.isfinite(value) or int(value) != value for value in row
        ):
            raise RuntimeError(f"{group_path}/{info_name} row {index} is malformed")
        point_start, point_count = int(row[0]), int(row[1])
        part_start = int(row[2]) if len(row) > 2 else 0
        part_count = int(row[3]) if len(row) > 3 else 1
        if min(point_start, point_count, part_start, part_count) < 0 or (
            point_start + point_count > len(points)
        ):
            raise RuntimeError(f"{group_path}/{info_name} row {index} has an invalid range")
        feature_points = points[point_start : point_start + point_count]
        geometry = None
        parse_error = ""
        if point_count >= 2 and part_count > 1 and parts is None:
            raise RuntimeError(
                f"{group_path}/{parts_name} is required for multipart feature {index}"
            )
        if point_count >= 2 and parts is not None and part_count > 0:
            if part_start + part_count > len(parts):
                raise RuntimeError(f"{group_path}/{parts_name} is truncated at feature {index}")
            try:
                local_ranges = HdfBase._feature_part_ranges(
                    parts[part_start : part_start + part_count], point_start, point_count
                )
            except ValueError as exc:
                raise RuntimeError(f"{group_path}/{parts_name} feature {index}: {exc}") from exc
        else:
            local_ranges = [(0, point_count)]
        if len(feature_points) < 2:
            parse_error = "fewer_than_two_points"
        elif any(count < 2 for _, count in local_ranges):
            parse_error = "multipart_feature_has_degenerate_part"
        else:
            line_parts = [
                LineString(feature_points[offset : offset + count])
                for offset, count in local_ranges
            ]
            geometry = line_parts[0] if len(line_parts) == 1 else MultiLineString(line_parts)

        features.append(
            {
                "index": index,
                "name": _hdf_attribute_text(
                    attributes,
                    index,
                    ("Name", "Structure Name", "Connection Name"),
                ),
                "structure_type": _hdf_attribute_text(
                    attributes,
                    index,
                    ("Type", "Structure Type", "Connection Type"),
                ),
                "associations": [
                    _hdf_attribute_text(attributes, index, (field,))
                    for field in ("SA-2D", "US SA/2D", "DS SA/2D", "2D Area Name")
                    if field in (attributes.dtype.names or ())
                ],
                "geometry": geometry,
                "parse_error": parse_error,
                "stub_xy": (
                    (float(feature_points[0, 0]), float(feature_points[0, 1]))
                    if point_count == 1
                    else None
                ),
            }
        )
    return features


def _breakline_touches_area(feature: dict[str, Any], perimeter) -> bool:
    """Keep intersecting lines, nearby one-point stubs and ambiguous rows."""
    from shapely.geometry import Point

    geometry = feature["geometry"]
    if (
        geometry is not None
        and not feature["parse_error"]
        and not geometry.is_empty
        and geometry.is_valid
    ):
        return bool(geometry.intersects(perimeter))
    stub_xy = feature["stub_xy"]
    if (
        feature["parse_error"] == "fewer_than_two_points"
        and stub_xy is not None
        and all(map(math.isfinite, stub_xy))
    ):
        return bool(perimeter.covers(Point(stub_xy)))
    # A malformed multi-point row can cross the area between its vertices.
    return True


def _hdf_polygon_features(
    hdf: Any,
    group_path: str,
) -> list[dict[str, Any]]:
    """Read packed polygons with feature-local ring offsets and preserved holes.

    Negative, truncated or out-of-feature spans raise; invalid ring geometry
    remains available to the containment audit as a geometry violation.
    """
    import numpy as np
    from shapely.geometry import Polygon
    from ..hdf.HdfBndry import _assemble_polygon_rings

    if group_path not in hdf:
        return []
    group = hdf[group_path]
    required = ("Attributes", "Polygon Info", "Polygon Points")
    missing = [name for name in required if name not in group]
    if missing:
        raise RuntimeError(
            f"{group_path} is missing required dataset(s): {', '.join(missing)}"
        )
    attributes = read_typed(group["Attributes"])
    info = read_typed(group["Polygon Info"])
    points = read_typed(group["Polygon Points"])
    if len(attributes) != len(info):
        raise RuntimeError(
            f"{group_path} Attributes rows ({len(attributes)}) do not match "
            f"Polygon Info rows ({len(info)})"
        )
    if points.ndim != 2 or points.shape[1] < 2:
        raise RuntimeError(f"{group_path}/Polygon Points must contain XY coordinates")
    parts = read_typed(group["Polygon Parts"]) if "Polygon Parts" in group else None
    features: list[dict[str, Any]] = []
    for index, row in enumerate(info):
        if len(row) < 2 or any(
            not np.isfinite(value) or int(value) != value for value in row
        ):
            raise RuntimeError(f"{group_path}/Polygon Info row {index} is malformed")
        point_start, point_count = int(row[0]), int(row[1])
        part_start = int(row[2]) if len(row) > 2 else 0
        part_count = int(row[3]) if len(row) > 3 else 1
        if min(point_start, point_count, part_start, part_count) < 0 or (
            point_start + point_count > len(points)
        ):
            raise RuntimeError(f"{group_path}/Polygon Info row {index} has an invalid range")
        feature_points = points[point_start : point_start + point_count, :2]
        geometry = None
        parse_error = ""
        if parts is None or part_count == 0:
            if part_count > 1:
                raise RuntimeError(
                    f"{group_path}/Polygon Parts is required for multipart feature {index}"
                )
            ring_ranges = [(0, point_count)]
        else:
            if part_start + part_count > len(parts):
                raise RuntimeError(f"{group_path}/Polygon Parts is truncated at feature {index}")
            ring_ranges = parts[part_start : part_start + part_count]
        polygons = []
        expected_offset = 0
        for part_row in ring_ranges:
            if len(part_row) != 2 or any(
                not np.isfinite(value) or int(value) != value for value in part_row
            ):
                raise RuntimeError(f"{group_path}/Polygon Parts is malformed at feature {index}")
            offset, count = map(int, part_row)
            if offset != expected_offset or count < 0 or offset + count > point_count:
                raise RuntimeError(f"{group_path}/Polygon Parts has an invalid local span at feature {index}")
            ring = feature_points[offset : offset + count]
            expected_offset += count
            if len(ring) < 4:
                parse_error = "fewer_than_four_polygon_points"
            elif not np.isfinite(ring).all():
                parse_error = "non_finite_polygon_points"
            else:
                polygons.append(Polygon(ring))
        if expected_offset != point_count:
            raise RuntimeError(f"{group_path}/Polygon Parts does not cover feature {index}")
        if not parse_error and polygons:
            geometry = _assemble_polygon_rings(polygons)

        features.append(
            {
                "index": index,
                "name": _hdf_attribute_text(attributes, index, ("Name",)),
                "structure_type": "",
                "associations": [],
                "geometry": geometry,
                "parse_error": parse_error,
            }
        )
    return features


def _audit_domain_containment_hdf(
    hdf_path: Path,
    mesh_name: str,
    base_cell_spacing: float,
    strict_refinement_containment: bool = False,
    allow_boundary_connections: bool = False,
    clip_breaklines: bool = False,
) -> DomainContainmentResult:
    """Audit mesh-owned features against a one-cell inward domain buffer."""
    import h5py
    from shapely.geometry import Polygon

    spacing = float(base_cell_spacing)
    if not spacing > 0:
        raise ValueError("base_cell_spacing must be positive")
    perimeter = Polygon(_hdf_flow_area_perimeter(hdf_path, mesh_name))
    if perimeter.is_empty or not perimeter.is_valid or perimeter.area <= 0:
        raise RuntimeError(f"2D flow area {mesh_name!r} has an invalid HDF perimeter")
    admissible = perimeter.buffer(-spacing)
    boundary_band = perimeter.buffer(spacing)
    if admissible.is_empty or not admissible.is_valid or admissible.area <= 0:
        raise RuntimeError(
            f"Inward buffer of {spacing:g} project units empties or invalidates "
            f"2D flow area {mesh_name!r}"
        )

    collections: list[tuple[str, list[dict[str, Any]]]] = []
    with h5py.File(str(hdf_path), "r") as hdf:
        # Breaklines form one geometry-wide collection with no area column.
        # A breakline disjoint from this perimeter belongs to another 2D area
        # and is not a feature of this mesh. Skip a one-point stub outside
        # the area when its location is known. Other malformed rows fail closed.
        breaklines = [
            feature
            for feature in _hdf_polyline_features(hdf, "Geometry/2D Flow Area Break Lines")
            if _breakline_touches_area(feature, perimeter)
        ]
        collections.append(("breakline", breaklines))
        collections.append(
            (
                "refinement_region",
                _hdf_polygon_features(
                    hdf,
                    "Geometry/2D Flow Area Refinement Regions",
                ),
            )
        )
        structures = _hdf_polyline_features(
            hdf,
            "Geometry/Structures",
            info_name="Centerline Info",
            parts_name="Centerline Parts",
            points_name="Centerline Points",
        )
        relevant_structures = []
        for feature in structures:
            associations = [value for value in feature["associations"] if value]
            if associations and mesh_name not in associations:
                continue
            relevant_structures.append(feature)
        collections.append(("structure", relevant_structures))

    checked_counts: dict[str, int] = {}
    violations: list[DomainContainmentViolation] = []
    for feature_type, features in collections:
        checked_counts[feature_type] = len(features)
        for feature in features:
            geometry = feature["geometry"]
            reason = feature["parse_error"]
            if geometry is not None and not reason:
                if geometry.is_empty or not geometry.is_valid:
                    reason = "invalid_or_empty_geometry"
                elif feature_type == "breakline" and clip_breaklines:
                    # Mesh generation clips the constraint to the selected
                    # perimeter before constructing cells; the authored
                    # geometry remains unchanged.
                    pass
                elif (
                    allow_boundary_connections
                    and feature_type == "structure"
                    and "connection" in str(feature["structure_type"]).lower()
                ):
                    # SA/2D connections are authored on the perimeter. When
                    # allowed, they need only lie within one cell of the area.
                    if not boundary_band.covers(geometry):
                        reason = "outside_one_cell_boundary_band"
                elif (
                    (feature_type != "refinement_region" or strict_refinement_containment)
                    and not admissible.covers(geometry)
                ):
                    reason = "outside_one_cell_inward_buffer"
            if not reason:
                continue
            outside_length = 0.0
            outside_area = 0.0
            geometry_type = ""
            if geometry is not None:
                geometry_type = geometry.geom_type
                if reason == "outside_one_cell_inward_buffer":
                    outside = geometry.difference(admissible)
                    outside_length = float(outside.length)
                    outside_area = float(outside.area)
            violations.append(
                DomainContainmentViolation(
                    feature_type=feature_type,
                    feature_name=feature["name"],
                    feature_index=int(feature["index"]),
                    geometry_type=geometry_type,
                    reason=reason,
                    outside_length=outside_length,
                    outside_area=outside_area,
                    structure_type=feature["structure_type"],
                )
            )

    return DomainContainmentResult(
        mesh_name=mesh_name,
        geom_hdf_path=str(hdf_path),
        base_cell_spacing=spacing,
        inward_buffer_distance=spacing,
        admissible_geometry_type=admissible.geom_type,
        checked_counts=checked_counts,
        violations=violations,
    )


def _closed_rings_match(left, right) -> bool:
    """Compare closed XY rings independent of start vertex and orientation."""
    import numpy as np

    left = np.asarray(left, dtype=float)
    right = np.asarray(right, dtype=float)
    if len(left) > 1 and np.allclose(left[0], left[-1], rtol=0.0, atol=1e-9):
        left = left[:-1]
    if len(right) > 1 and np.allclose(right[0], right[-1], rtol=0.0, atol=1e-9):
        right = right[:-1]
    if left.shape != right.shape or left.ndim != 2 or left.shape[1] != 2:
        return False
    if len(left) == 0:
        return False

    scale = max(float(np.ptp(left[:, 0])), float(np.ptp(left[:, 1])), 1.0)
    tolerance = max(1e-6, scale * 1e-9)
    first = left[0]
    candidates = np.flatnonzero(
        np.max(np.abs(right - first), axis=1) <= tolerance
    )
    for index in candidates:
        forward = np.roll(right, -int(index), axis=0)
        if np.allclose(left, forward, rtol=0.0, atol=tolerance):
            return True
        reverse = np.roll(right[::-1], int(index) + 1, axis=0)
        if np.allclose(left, reverse, rtol=0.0, atol=tolerance):
            return True
    return False


def _mesh_hdf_consistency_issues(
    geom_text_path: Path,
    hdf_path: Path,
    *,
    mesh_name: str | None = None,
    ignore_seed_count: bool = False,
    compare_seed_coordinates: bool = True,
) -> list[str]:
    """Return content mismatches between geometry text seeds and HDF metadata.

    ``ignore_seed_count`` skips both seed checks, for callers that replace the
    computation points. ``compare_seed_coordinates=False`` keeps the count check.
    """
    text_metadata = _read_mesh_metadata_from_text(geom_text_path)
    if mesh_name is not None:
        text_metadata = {
            name: area
            for name, area in text_metadata.items()
            if name == mesh_name
        }
    if not text_metadata:
        return []

    hdf_metadata = _read_mesh_metadata_from_hdf(hdf_path)
    issues: list[str] = []

    for area_name, text_area in text_metadata.items():
        if not _mesh_metadata_is_meaningful(text_area):
            continue

        hdf_area = hdf_metadata.get(area_name)
        if hdf_area is None:
            issues.append(f"{area_name}: missing from compiled HDF")
            continue

        text_seed_count = text_area.get("seed_count")
        hdf_cell_count = hdf_area.get("cell_count")
        hdf_count_source = hdf_area.get("cell_count_source")
        if (
            not ignore_seed_count
            and isinstance(text_seed_count, int)
            and isinstance(hdf_cell_count, int)
            and hdf_count_source == "Attributes/Cell Count"
            and text_seed_count != hdf_cell_count
        ):
            issues.append(
                f"{area_name}: text Storage Area 2D Points={text_seed_count} "
                f"but HDF Cell Count={hdf_cell_count}"
            )

        for axis in ("dx", "dy"):
            text_spacing = text_area.get(f"spacing_{axis}")
            hdf_spacing = hdf_area.get(f"spacing_{axis}")
            if not isinstance(text_spacing, (int, float)) or text_spacing <= 0:
                continue
            if not isinstance(hdf_spacing, (int, float)) or hdf_spacing <= 0:
                issues.append(
                    f"{area_name}: text Spacing {axis}={text_spacing:g} "
                    "but HDF spacing is missing"
                )
                continue
            if abs(float(text_spacing) - float(hdf_spacing)) > 0.001:
                issues.append(
                    f"{area_name}: text Spacing {axis}={text_spacing:g} "
                    f"but HDF Spacing {axis}={float(hdf_spacing):g}"
                )

        if (
            compare_seed_coordinates
            and not ignore_seed_count
            and isinstance(text_seed_count, int)
            and text_seed_count > 0
        ):
            import h5py
            import numpy as np
            from .GeomParser import GeomParser
            from .GeomStorage import GeomStorage

            try:
                lines = geom_text_path.read_text(encoding="utf-8", errors="replace").splitlines(True)
                block = GeomStorage._find_storage_area_block(lines, area_name)[2]
                info = GeomStorage._inspect_storage_area_block(block)
                start = info["points_idx"] + 1
                values = []
                rows = block[start:start + (text_seed_count + 1) // 2]
                if len(rows) != (text_seed_count + 1) // 2:
                    raise ValueError("Incomplete computation point rows")
                for index, line in enumerate(rows):
                    row = line.rstrip("\r\n")
                    field_count = min(4, 2 * text_seed_count - 4 * index)
                    if ("=" in row or len(row) < field_count * 16
                            or row[field_count * 16:].strip()):
                        raise ValueError("Incomplete or invalid computation point row")
                    # Validate whole fields before the shared parser can apply
                    # its permissive numeric fallback to a following record.
                    for offset in range(0, field_count * 16, 16):
                        float(row[offset:offset + 16])
                    values.extend(GeomParser.parse_fixed_width(line, 16))
                points = np.asarray(values, dtype=float).reshape((-1, 2))
                with h5py.File(hdf_path, "r") as hdf:
                    centers = read_typed(hdf[
                        f"Geometry/2D Flow Areas/{area_name}/Cells Center Coordinate"
                    ])
                # Cell Count excludes ghost cells; trailing ghosts may also have
                # been removed by the compiled-mesh staging path.
                if hdf_count_source == "Attributes/Cell Count":
                    centers = centers[:hdf_cell_count]
                if (len(points) != text_seed_count or points.shape != centers.shape
                        or not np.isfinite(points).all()
                        or not np.isfinite(centers).all()
                        or not np.allclose(points, centers, rtol=0.0, atol=1e-6)):
                    issues.append(f"{area_name}: text computation points do not match HDF cell centers")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                issues.append(f"{area_name}: computation point comparison failed; {exc}")

        try:
            text_perimeter = _text_flow_area_perimeter(geom_text_path, area_name)
            if text_perimeter is not None:
                hdf_perimeter = _hdf_flow_area_perimeter(hdf_path, area_name)
                if not _closed_rings_match(text_perimeter, hdf_perimeter):
                    issues.append(
                        f"{area_name}: text perimeter ({len(text_perimeter)} points) "
                        f"does not match HDF perimeter ({len(hdf_perimeter)} points)"
                    )
        except (OSError, KeyError, TypeError, ValueError) as exc:
            issues.append(f"{area_name}: perimeter comparison failed; {exc}")

    # Breakline geometry. HEC-RAS stores breaklines as a flat, global list (not
    # per-area) in both the .g01 text and the compiled HDF. GeomMesh.generate's .NET
    # RegenerateMeshPoints seeds the refined corridor from the *HDF* breaklines, so a
    # text/HDF breakline mismatch -- e.g. set_breaklines just wrote breaklines to the
    # text but the HDF still holds the pre-breakline mesh -- MUST mark the HDF stale.
    # Otherwise the seeder sees zero breaklines and silently drops near_repeats
    # refinement (only Ras.exe enforcement adds a thin 1-row band). The count is global,
    # so this is reported once rather than per area.
    text_breaklines = _count_breaklines_in_text(geom_text_path)
    hdf_breaklines = _count_breaklines_in_hdf(hdf_path)
    if text_breaklines != hdf_breaklines:
        issues.append(
            f"text defines {text_breaklines} breakline(s) "
            f"but compiled HDF has {hdf_breaklines}"
        )

    return issues


def _count_breaklines_in_text(geom_text_path: Path) -> int:
    """Count 2D-area breaklines defined in geometry text.

    HEC-RAS stores breaklines as a flat list of ``BreakLine Name=`` blocks (not nested
    under a specific 2D area), so this is a global count.
    """
    try:
        text = Path(geom_text_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if line.startswith("BreakLine Name="))


def _count_breaklines_in_hdf(hdf_path: Path) -> int:
    """Count breaklines compiled into the geometry HDF (0 if none).

    Reads ``Geometry/2D Flow Area Break Lines`` (a global group); returns 0 when the
    group is absent (an uncompiled-breakline / pre-breakline mesh).
    """
    import h5py

    try:
        with h5py.File(str(hdf_path), "r") as hf:
            group = hf.get("Geometry/2D Flow Area Break Lines")
            if group is None:
                return 0
            attrs = group.get("Attributes")
            if attrs is not None:
                return int(attrs.shape[0])
            info = group.get("Polyline Info")
            return int(info.shape[0]) if info is not None else 0
    except (OSError, KeyError, ValueError):
        return 0


def _bootstrap_empty_mesh_for_refresh(
    text_path: Path, *, mesh_name=None, mesh_index=0, cell_size=None,
    hecras_dir=None, ras_object=None,
) -> bool:
    """Seed an empty authored area before requiring a complete native rebuild."""
    metadata = _read_mesh_metadata_from_text(text_path)
    names = [name for name, area in metadata.items() if area["seed_count"] is not None]
    if mesh_name is None:
        if not 0 <= mesh_index < len(names):
            return False
        mesh_name = names[mesh_index]
    if metadata.get(mesh_name, {}).get("seed_count") != 0:
        return False

    # Resolve the native refresh route before changing authored computation points.
    _find_plan_for_geometry(text_path, ras_object=ras_object)
    from .GeomParser import GeomParser

    GeomParser.create_backup(text_path)
    seeds = GeomMesh.generate_computation_points(
        text_path, mesh_name=mesh_name, cell_size=cell_size,
        hecras_dir=hecras_dir, ras_object=ras_object,
        repair_generated_points=True,
    )
    if not seeds.ok or seeds.cell_count <= 0:
        raise RuntimeError(
            f"Empty-area computation point bootstrap failed: {seeds.error_message}"
        )
    return True


def _ensure_hdf(
    geom_text_path: Path,
    hecras_dir=None,
    *,
    require_current: bool = True,
    ras_object=None,
    mesh_name: str | None = None,
    recompile_via_rasexe: bool = False,
    ignore_seed_count: bool = False,
    require_complete_products: bool = False,
    preprocess_timeout: Optional[float] = None,
) -> Path:
    """Return an existing compiled HDF for *geom_text_path*.

    This helper intentionally does not call ``compile_geometry()``. True
    .g## text -> .g##.hdf generation is unavailable here unless HEC-RAS/Ras.exe
    drives it.
    """
    hdf_path = geom_text_path.with_suffix(geom_text_path.suffix + ".hdf")
    if not hdf_path.exists():
        if recompile_via_rasexe:
            _recompile_geometry_hdf_via_rasexe(
                geom_text_path,
                hdf_path,
                ras_object=ras_object,
                require_complete_products=require_complete_products,
                preprocess_timeout=preprocess_timeout,
            )
            if hdf_path.exists():
                return hdf_path
        raise RuntimeError(
            _geometry_hdf_unavailable_message(geom_text_path, hdf_path, "missing")
        )

    try:
        consistency_issues = _mesh_hdf_consistency_issues(
            geom_text_path,
            hdf_path,
            mesh_name=mesh_name,
            ignore_seed_count=ignore_seed_count,
        )
    except Exception as exc:
        consistency_issues = [f"unreadable; {exc}"]

    if consistency_issues:
        reason = "stale; " + "; ".join(consistency_issues)
        if recompile_via_rasexe:
            _recompile_geometry_hdf_via_rasexe(
                geom_text_path,
                hdf_path,
                ras_object=ras_object,
                require_complete_products=require_complete_products,
                preprocess_timeout=preprocess_timeout,
            )
            consistency_issues = _mesh_hdf_consistency_issues(
                geom_text_path,
                hdf_path,
                mesh_name=mesh_name,
                ignore_seed_count=ignore_seed_count,
            )
            if not consistency_issues:
                return hdf_path
            reason = "stale after Ras.exe refresh; " + "; ".join(consistency_issues)

        message = _geometry_hdf_unavailable_message(
            geom_text_path,
            hdf_path,
            reason,
        )
        if require_current:
            raise RuntimeError(message)
        logger.warning(message)
    return hdf_path


def _safe_resolve_path(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path.absolute()


def _paths_equivalent(left: Union[str, Path], right: Union[str, Path]) -> bool:
    left_norm = os.path.normcase(os.path.normpath(str(left)))
    right_norm = os.path.normcase(os.path.normpath(str(right)))
    return left_norm == right_norm


def _resolve_geom_hdf_path(
    geom_number: Union[str, Number, Path],
    hecras_dir=None,
    ras_object=None,
    *,
    require_current: bool = True,
) -> Path:
    """Resolve a geometry number, .g## text path, or .g##.hdf path to HDF."""
    candidate = None
    if isinstance(geom_number, Path):
        candidate = geom_number
    elif isinstance(geom_number, str):
        candidate = Path(geom_number)

    if candidate is not None and candidate.suffix.lower() in {".hdf", ".h5"}:
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"Geometry HDF not found: {candidate}")

    geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
    return _ensure_hdf(
        geom_text_path,
        hecras_dir=hecras_dir,
        require_current=require_current,
        ras_object=ras_object,
    )


def _decode_hdf_attr(value) -> Optional[str]:
    return _shared_decode_hdf_attr(value)


def _resolve_association_attr_path(geom_hdf_path: Path, attr_value: str) -> Path:
    return _shared_resolve_association_attr_path(geom_hdf_path, attr_value)


def _validate_geometry_hdf_path(hdf_path: Path) -> None:
    ensure_geometry_group(hdf_path)


def _read_geometry_association(
    hdf_path: Path,
    *,
    resolve_paths: bool = True,
) -> dict:
    return read_geometry_association(hdf_path, resolve_paths=resolve_paths)


def _validate_geometry_association(
    hdf_path: Path,
    expected_paths: dict[str, Path],
) -> None:
    observed = _read_geometry_association(hdf_path, resolve_paths=True)
    mismatches = compare_geometry_association_paths(observed, expected_paths)
    if mismatches:
        mismatch = mismatches[0]
        field = _GEOMETRY_ASSOCIATION_FIELDS[mismatch["key"]]["filename_attr"]
        raise RuntimeError(
            f"SetGeometryAssociationCommand did not persist {field} on "
            f"{hdf_path}. Expected {mismatch['expected']}, "
            f"observed {mismatch['observed']!r}."
        )


def _validate_omitted_geometry_associations(
    hdf_path: Path,
    before: Mapping[str, Any],
    supplied_keys: set[str],
) -> None:
    """Ensure a partial association update preserved every omitted layer."""
    after = _read_geometry_association(hdf_path, resolve_paths=False)
    for key, field in _GEOMETRY_ASSOCIATION_FIELDS.items():
        if key in supplied_keys:
            continue
        raw_key = key.replace("_hdf_path", "_raw_filename")
        layer_key = key.replace("_hdf_path", "_layer_name")
        before_pair = (before.get(raw_key), before.get(layer_key))
        after_pair = (after.get(raw_key), after.get(layer_key))
        if before_pair != after_pair:
            raise RuntimeError(
                "SetGeometryAssociationCommand changed an omitted association "
                f"on {hdf_path}: {field['filename_attr']} was {before_pair!r} "
                f"and became {after_pair!r}."
            )


def _set_rasgeometry_associations(
    hdf_path: Path,
    resolved_paths: Mapping[str, Path],
    hecras_dir: str | Path | None = None,
) -> None:
    """Set associations that only RasMapperLib's ``RASGeometry`` exposes.

    Runs in the isolated RASMapper worker, like
    ``_run_geometry_association_command``: the worker opens ``RASGeometry``
    on the geometry HDF and assigns a ``LandCoverLayer`` built from each
    path. The setter's ``WriteParameters()`` reports write errors only to the
    RAS Mapper status bar, so the caller must read the attributes back.
    """
    if platform.system() != "Windows":
        raise RuntimeError("GeomMesh requires Windows (RasMapperLib is Windows-only)")
    from .._landcover_native import run_rasmapper_request

    install = Path(hecras_dir) if hecras_dir is not None else _find_hecras_dir()
    hdf_path = Path(hdf_path).absolute()
    run_rasmapper_request(
        install,
        "set_geometry_layers",
        {
            "geometry_hdf_path": str(hdf_path),
            "layers": {
                _GEOMETRY_ASSOCIATION_FIELDS[key]["geometry_property"]: str(
                    Path(path).absolute()
                )
                for key, path in resolved_paths.items()
            },
        },
        cwd=hdf_path.parent,
    )


def _normalise_polygon_coords(polygon) -> "numpy.ndarray":
    """Convert a polygon argument to an (N, 2) float64 NumPy array.

    Accepts: list/tuple of (x, y), NumPy (N, 2) array, or Shapely Polygon.
    """
    import numpy as np

    if hasattr(polygon, "exterior"):
        coords = np.array(polygon.exterior.coords, dtype=np.float64)
    else:
        coords = np.asarray(polygon, dtype=np.float64)

    if coords.ndim != 2 or coords.shape[1] != 2:
        raise ValueError(
            f"Polygon must be (N, 2) coordinates, got shape {coords.shape}."
        )
    return coords


_BUFFER_CAP_STYLES = {"round": 1, "flat": 2, "square": 3}
_BUFFER_JOIN_STYLES = {"round": 1, "mitre": 2, "miter": 2, "bevel": 3}


def _buffer_style_value(value: Union[str, int], mapping: dict[str, int], label: str) -> int:
    if isinstance(value, str):
        key = value.strip().lower()
        if key not in mapping:
            options = ", ".join(sorted(mapping))
            raise ValueError(f"{label} must be one of: {options}.")
        return mapping[key]
    return int(value)


def _spatial_input_crs(value) -> Optional[object]:
    if value is None:
        return None
    try:
        import geopandas as gpd
    except Exception:
        gpd = None

    if gpd is not None and isinstance(value, (gpd.GeoDataFrame, gpd.GeoSeries)):
        return value.crs
    return getattr(value, "crs", None)


def _coerce_geospatial_records(
    value,
    *,
    target_crs: Optional[object] = None,
) -> list[dict]:
    """Return records with index, properties, and a shapely geometry."""
    if value is None:
        return []

    try:
        import geopandas as gpd
    except Exception:
        gpd = None

    if gpd is not None and isinstance(value, gpd.GeoDataFrame):
        gdf = value.copy()
        if target_crs is not None and gdf.crs is not None:
            gdf = gdf.to_crs(target_crs)
        geom_col = gdf.geometry.name
        records = []
        for idx, row in gdf.iterrows():
            records.append({
                "index": idx,
                "properties": {
                    col: row[col] for col in gdf.columns if col != geom_col
                },
                "geometry": row.geometry,
            })
        return records

    if gpd is not None and isinstance(value, gpd.GeoSeries):
        series = value.copy()
        if target_crs is not None and series.crs is not None:
            series = series.to_crs(target_crs)
        return [
            {"index": idx, "properties": {}, "geometry": geom}
            for idx, geom in series.items()
        ]

    if hasattr(value, "geom_type"):
        return [{"index": 0, "properties": {}, "geometry": value}]

    records = []
    try:
        iterator = list(value)
    except TypeError as exc:
        raise TypeError(
            "Expected a GeoDataFrame, GeoSeries, shapely geometry, or iterable "
            "of shapely geometries."
        ) from exc

    for idx, item in enumerate(iterator):
        if isinstance(item, dict) and "geometry" in item:
            records.append({
                "index": item.get("index", idx),
                "properties": {
                    key: val for key, val in item.items()
                    if key not in {"geometry", "index"}
                },
                "geometry": item["geometry"],
            })
        elif hasattr(item, "geometry") and hasattr(item.geometry, "geom_type"):
            records.append({
                "index": getattr(item, "name", idx),
                "properties": {},
                "geometry": item.geometry,
            })
        else:
            records.append({"index": idx, "properties": {}, "geometry": item})
    return records


def _collect_line_parts(geometry) -> list:
    from shapely.geometry import LineString

    if geometry is None or getattr(geometry, "is_empty", False):
        return []

    geom_type = getattr(geometry, "geom_type", None)
    if geom_type == "LineString":
        return [geometry]
    if geom_type == "LinearRing":
        return [LineString(geometry)]
    if geom_type == "MultiLineString":
        return list(geometry.geoms)
    if geom_type == "GeometryCollection":
        parts = []
        for sub_geom in geometry.geoms:
            parts.extend(_collect_line_parts(sub_geom))
        return parts
    return []


def _ensure_line_geometry(geometry, source_index):
    from shapely.geometry import MultiLineString

    parts = _collect_line_parts(geometry)
    if not parts:
        geom_type = getattr(geometry, "geom_type", type(geometry).__name__)
        raise ValueError(
            f"Flowline {source_index!r} must be a LineString or MultiLineString; "
            f"got {geom_type}."
        )
    if len(parts) == 1:
        return parts[0]
    return MultiLineString(parts)


def _hole_free_refinement_parts(parts):
    """Partition valid polygon holes without adding or removing positive area."""
    from shapely.ops import triangulate, unary_union

    output = []
    for part in parts:
        if not part.interiors:
            output.append(part)
            continue
        pieces = [
            p for triangle in triangulate(part)
            for p in _iter_polygon_geometries(triangle.intersection(part))
            if p.area > 0
        ]
        if any(p.interiors for p in pieces) or not unary_union(pieces).equals(part):
            raise ValueError("Refinement hole partition did not preserve its exact footprint")
        output.extend(pieces)
    return output


def _repair_refinement_polygon(region):
    """Return GEOS-valid polygon coverage and explicit source-condition evidence."""
    import hashlib
    from shapely import make_valid
    from shapely.geometry import GeometryCollection
    from shapely.ops import unary_union
    from shapely.validation import explain_validity

    valid = make_valid(region) if not region.is_valid else region
    parts = list(_iter_polygon_geometries(valid))
    coverage = unary_union(parts) if parts else GeometryCollection()
    hole_free = _hole_free_refinement_parts(parts)
    result = unary_union(hole_free) if hole_free else GeometryCollection()
    if not result.equals(coverage):
        raise ValueError("Refinement repair changed GEOS-valid polygon coverage")
    return result, {
        "method": "geos_make_valid_polygon_coverage",
        "source_validity": explain_validity(region),
        "source_wkb_sha256": hashlib.sha256(region.wkb).hexdigest(),
        "repaired_wkb_sha256": hashlib.sha256(result.wkb).hexdigest(),
        "source_area": float(region.area),
        "repaired_area": float(result.area),
        "nonpolygon_remnants": valid.difference(coverage).wkt,
        "positive_area_preserved": True,
    }


def _iter_polygon_geometries(geometry):
    if geometry is None or getattr(geometry, "is_empty", False):
        return

    if not getattr(geometry, "is_valid", True):
        geometry = geometry.buffer(0)
        if geometry.is_empty:
            return

    geom_type = getattr(geometry, "geom_type", None)
    if geom_type == "Polygon":
        if geometry.area > 0:
            yield geometry
        return
    if geom_type == "MultiPolygon":
        for polygon in geometry.geoms:
            yield from _iter_polygon_geometries(polygon)
        return
    if geom_type == "GeometryCollection":
        for sub_geom in geometry.geoms:
            yield from _iter_polygon_geometries(sub_geom)


def _prepare_trim_union(
    trim_geometries,
    *,
    target_crs: Optional[object] = None,
    trim_distance: float = 0.0,
):
    if trim_geometries is None:
        return None
    if trim_distance < 0:
        raise ValueError("trim_distance must be non-negative.")

    from shapely.ops import unary_union

    geoms = []
    for record in _coerce_geospatial_records(trim_geometries, target_crs=target_crs):
        geom = record["geometry"]
        if geom is None or getattr(geom, "is_empty", False):
            continue
        if trim_distance > 0:
            geom = geom.buffer(trim_distance)
        if not geom.is_empty:
            geoms.append(geom)

    return unary_union(geoms) if geoms else None


def _truncate_ras_name(name: str, max_bytes: int = 32) -> str:
    encoded = str(name).encode("utf-8")[:max_bytes]
    return encoded.decode("utf-8", errors="ignore")


def _create_hdf_dataset(hf, key: str, data: "numpy.ndarray") -> None:
    """Create an HDF5 dataset matching HEC-RAS conventions.

    Uses gzip compression and sets chunk shape equal to the data shape
    (single-chunk layout), consistent with HEC-RAS compiled geometry.
    """
    hf.create_dataset(
        key,
        data=data,
        compression="gzip",
        compression_opts=1,
        chunks=data.shape,
    )


def _refinement_region_attribute_dtype():
    """Return the complete Attributes record understood by RAS Mapper.

    The earlier three-field writer (Name and X/Y spacing only) was readable by
    h5py and ras-commander's own readers, but RAS Mapper silently ignored it.
    This nine-field record is stable in native geometry HDFs from HEC-RAS
    5.0.7 through 7.0.
    """
    import numpy as np

    return np.dtype(
        [
            ("Name", "S32"),
            ("Spacing dx", "<f4"),
            ("Spacing dy", "<f4"),
            ("Shift dx", "<f4"),
            ("Shift dy", "<f4"),
            ("Perimeter Spacing", "<f4"),
            ("Near Spacing Repeats", "<i4"),
            ("Far Spacing", "<f4"),
            ("Protection Radius", "u1"),
        ]
    )


def _refinement_region_attribute_rows(regions: Sequence[Mapping[str, Any]]):
    """Build complete native Attributes rows for normalized regions."""
    import numpy as np

    dtype = _refinement_region_attribute_dtype()
    return np.asarray(
        [
            (
                str(region["name"]).encode("utf-8"),
                np.float32(region["spacing_dx"]),
                np.float32(region["spacing_dy"]),
                np.float32(region.get("shift_dx", np.nan)),
                np.float32(region.get("shift_dy", np.nan)),
                np.float32(region.get("perimeter_spacing", np.nan)),
                np.int32(region.get("near_repeats", 0)),
                np.float32(region.get("far_spacing", np.nan)),
                np.uint8(region.get("protection_radius", 0)),
            )
            for region in regions
        ],
        dtype=dtype,
    )


def _coerce_refinement_region_attributes(attributes):
    """Promote legacy/minimal rows without dropping native properties."""
    import numpy as np

    dtype = _refinement_region_attribute_dtype()
    if attributes.dtype == dtype:
        return attributes
    promoted = np.zeros(len(attributes), dtype=dtype)
    for field in ("Shift dx", "Shift dy", "Perimeter Spacing", "Far Spacing"):
        promoted[field] = np.nan
    for field in dtype.names:
        if field in (attributes.dtype.names or ()):
            promoted[field] = attributes[field]
    return promoted


def _set_refinement_region_dataset_metadata(hf, group_key: str) -> None:
    """Write the semantic HDF metadata required by MeshRegionLayer."""
    import numpy as np

    info = hf[f"{group_key}/Polygon Info"]
    parts = hf[f"{group_key}/Polygon Parts"]
    points = hf[f"{group_key}/Polygon Points"]
    info.attrs["Column"] = np.asarray(
        [
            b"Point Starting Index",
            b"Point Count",
            b"Part Starting Index",
            b"Part Count",
        ],
        dtype="S20",
    )
    info.attrs["Feature Type"] = np.bytes_(b"Polygon")
    info.attrs["Row"] = np.bytes_(b"Feature")
    parts.attrs["Column"] = np.asarray(
        [b"Point Starting Index", b"Point Count"], dtype="S20"
    )
    parts.attrs["Row"] = np.bytes_(b"Part")
    points.attrs["Column"] = np.asarray([b"X", b"Y"], dtype="S1")
    points.attrs["Row"] = np.bytes_(b"Points")


def _mapper_refinement_regions(
    hdf_path: Path,
    hecras_dir: Optional[Union[str, Path]] = None,
) -> list[dict[str, Any]]:
    """Read refinement regions through the installed RAS Mapper product API."""
    _load_dlls(hecras_dir)
    ns = _imports()
    geometry = ns["RASGeometry"](str(hdf_path))
    regions = geometry.MeshRegions
    records: list[dict[str, Any]] = []
    for fid in range(int(regions.FeatureCount())):
        row = regions.FeatureRow(fid)
        polygon = regions.Polygon(fid)
        records.append(
            {
                "fid": fid,
                "name": str(regions.GetFeatureName(fid)),
                "spacing_dx": float(row["Cell Size X"]),
                "spacing_dy": float(row["Cell Size Y"]),
                "point_count": int(polygon.Count) if polygon is not None else 0,
            }
        )
    return records


def _add_refinement_region_via_mapper(
    hdf_path: Path,
    coords,
    spacing_dx: float,
    spacing_dy: float,
    name: str,
    hecras_dir: Optional[Union[str, Path]] = None,
) -> int:
    """Create, save, and product-reload one native refinement region."""
    import h5py

    from ..dotnet.geometry_save import suppress_feature_table_reloads

    _load_dlls(hecras_dir)
    ns = _imports()
    geometry = ns["RASGeometry"](str(hdf_path))
    regions = geometry.MeshRegions
    before_count = int(regions.FeatureCount())
    attributes_key = "Geometry/2D Flow Area Refinement Regions/Attributes"
    with h5py.File(str(hdf_path), "r") as hf:
        hdf_count = len(hf[attributes_key]) if attributes_key in hf else 0
    if hdf_count != before_count:
        raise RuntimeError(
            "RAS Mapper and the geometry HDF disagree on the number of "
            f"refinement regions ({before_count} vs {hdf_count}); refusing "
            "to overwrite product-unreadable records."
        )

    backup = hdf_path.with_name(
        f".{hdf_path.name}.rascommander-refinement-{uuid4().hex}.bak"
    )
    shutil.copy2(hdf_path, backup)
    try:
        with suppress_feature_table_reloads(geometry):
            points = ns["PointMs"]()
            for x, y in coords:
                points.Add(ns["PointM"](float(x), float(y)))
            row = regions.AddFeature(ns["Polygon"](points))
            if row is None:
                raise RuntimeError("RAS Mapper MeshRegions.AddFeature returned no row")
            fid = int(row["FID"])
            if fid != before_count:
                raise RuntimeError(
                    f"RAS Mapper added refinement FID {fid}; expected {before_count}."
                )
            row["Cell Size X"] = float(spacing_dx)
            row["Cell Size Y"] = float(spacing_dy)
            row["Near Repeats"] = 0
            row["Enforce 1 Cell Protection Radius"] = False
            regions.SetFeatureName(fid, str(name))
            if regions.Save() is False:
                raise RuntimeError("RAS Mapper failed to save the refinement-region layer")

        persisted = _mapper_refinement_regions(hdf_path, hecras_dir)
        with h5py.File(str(hdf_path), "r") as hf:
            persisted_hdf_count = (
                len(hf[attributes_key]) if attributes_key in hf else 0
            )
        if len(persisted) != before_count + 1 or persisted_hdf_count != len(persisted):
            raise RuntimeError(
                "RAS Mapper did not persist and reload the added refinement region "
                f"(product={len(persisted)}, HDF={persisted_hdf_count})."
            )
        observed = persisted[fid]
        if (
            observed["name"] != str(name)
            or not math.isclose(observed["spacing_dx"], spacing_dx, abs_tol=1e-5)
            or not math.isclose(observed["spacing_dy"], spacing_dy, abs_tol=1e-5)
            or observed["point_count"] < 4
        ):
            raise RuntimeError(
                "RAS Mapper reloaded different refinement-region content: "
                f"{observed!r}"
            )
        return fid
    except Exception:
        shutil.copy2(backup, hdf_path)
        raise
    finally:
        backup.unlink(missing_ok=True)


def _validated_computation_points(computation_points, perimeter):
    """Validate a supplied point set before any owned geometry is changed."""
    import numpy as np
    from shapely import contains_xy

    points = np.asarray(computation_points, dtype=float)
    if points.ndim != 2 or points.shape[1] != 2 or not len(points):
        raise ValueError("computation_points must be a non-empty N-by-2 XY array")
    if not np.isfinite(points).all():
        raise ValueError("computation_points must contain only finite coordinates")
    if len(np.unique(points, axis=0)) != len(points):
        raise ValueError("computation_points contains duplicate coordinates")
    native = np.array([
        [float(_format_seed_coordinate(float(value), strict=True)) for value in row]
        for row in points
    ])
    if perimeter is None or perimeter.geom_type != "Polygon" or not perimeter.is_valid:
        raise ValueError("2D flow area must have one valid perimeter polygon")
    if not contains_xy(perimeter, points[:, 0], points[:, 1]).all():
        raise ValueError("every computation point must be strictly inside the perimeter")
    if len(np.unique(native, axis=0)) != len(native):
        raise ValueError("native text serialization makes computation points duplicate")
    if not contains_xy(perimeter, native[:, 0], native[:, 1]).all():
        raise ValueError("native text serialization moves a point onto or outside the perimeter")
    return points


_PREMESH_POLICIES = ("strict", "warn")


def _check_premesh_policy(premesh_policy: str) -> str:
    """Validate a pre-mesh containment policy name."""
    if premesh_policy not in _PREMESH_POLICIES:
        raise ValueError(
            f"premesh_policy must be one of {_PREMESH_POLICIES}, got {premesh_policy!r}"
        )
    return premesh_policy


def _apply_premesh_policy(containment, premesh_policy: str, result, stage: str) -> bool:
    """Return True when meshing may continue after a containment audit.

    ``"strict"`` continues only on a passing audit. ``"warn"`` logs each
    violation as a warning, records it on ``result.premesh_warnings`` and
    continues; HEC-RAS preprocessing remains the authority on the mesh.
    """
    if containment:
        return True
    if premesh_policy != "warn":
        return False
    logger.warning(
        "[%s] premesh_policy='warn': continuing past %d pre-mesh containment "
        "violation(s) at %s",
        containment.mesh_name, len(containment.violations), stage,
    )
    for violation in containment.violations:
        record = dict(violation.to_dict(), stage=stage)
        result.premesh_warnings.append(record)
        logger.warning(
            "[%s] pre-mesh %s %s (index %s): %s",
            containment.mesh_name, violation.feature_type,
            violation.feature_name or "<unnamed>", violation.feature_index,
            violation.reason,
        )
    return True


class GeomMesh:
    """
    Headless 2D mesh generation, repair, and BC conflict resolution.

    Uses RasMapperLib.dll via pythonnet to generate finite volume meshes
    without the RAS Mapper GUI. Includes a 5-tier auto-fix pipeline that
    mirrors TryAutoFix behavior from the GUI.

    All methods are static — no instantiation needed.

    Example:
        >>> from ras_commander.geom import GeomMesh
        >>> GeomMesh.setup_gdal_bridge()  # optional explicit preflight
        >>> result = GeomMesh.generate("01")  # by geometry number
        >>> result = GeomMesh.generate("project.g01")  # or by file path
        >>> if result:
        ...     print(f"Mesh: {result.cell_count} cells")
    """

    @staticmethod
    @log_call
    def setup_gdal_bridge(
        hecras_dir: Optional[Union[str, Path]] = None,
        python_dir: Optional[Union[str, Path]] = None,
        create_junction: bool = True,
    ) -> bool:
        """
        Configure HEC-RAS GDAL runtime for RasMapperLib.

        The default path points GDAL environment variables and DLL search paths
        at the GDAL runtime bundled with HEC-RAS, then verifies the legacy
        ``python.exe`` sibling GDAL bridge before RasMapperLib is loaded.

        Returns True if the process runtime was configured successfully.
        """
        if platform.system() != "Windows":
            logger.warning("setup_gdal_bridge() is Windows-only")
            return False

        if hecras_dir is None:
            hecras_dir = _find_hecras_dir()

        try:
            configure_hecras_gdal_runtime(hecras_dir)
        except FileNotFoundError as exc:
            logger.error(str(exc))
            return False

        if create_junction:
            try:
                configure_rasmapper_gdal_bridge(hecras_dir, python_dir)
            except (FileNotFoundError, RuntimeError) as exc:
                logger.error(str(exc))
                return False

        return True

    @staticmethod
    @log_call
    def audit_domain_containment(
        geom_number: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        cell_size: Optional[float] = None,
        ras_object=None,
        recompile_via_rasexe: bool = False,
        strict_refinement_containment: bool = False,
        require_complete_products: bool = False,
        allow_boundary_connections: bool = False,
    ) -> DomainContainmentResult:
        """Audit mesh features before point generation.

        Packed refinement regions retain interior rings, disjoint shells and
        islands using feature-local Parts offsets. Malformed ranges raise.

        The admissible geometry is the exact compiled 2D perimeter buffered
        *inward* by one base mesh-cell spacing. Every breakline and
        structure associated with the selected 2D area must be
        wholly covered by that eroded polygon. Boundary-condition lines are
        intentionally excluded because external BC lines are authored at the
        perimeter and require a separate association audit.

        Valid refinement regions may touch or extend beyond the perimeter;
        ``generate()`` removes native points outside the 2D area. Set
        ``strict_refinement_containment=True`` to apply the earlier one-cell
        inward margin to regions as well.

        Breaklines are a geometry-wide collection; only those that intersect
        the selected perimeter are audited, so another 2D area's breaklines do
        not fail this area. ``allow_boundary_connections=True`` admits SA/2D
        connection centerlines authored on the perimeter: they must then lie
        within one base cell of the 2D area instead of one cell inside it.

        This read-only check is cross-platform and does not load RasMapperLib.
        A missing, stale, malformed, or ambiguous geometry HDF fails closed.
        ``require_complete_products`` defaults to False and is forwarded to
        native preprocessing when ``recompile_via_rasexe=True`` permits mutation.

        Packed polyline Parts offsets resolve for each complete feature. Native
        local offsets, valid when every part lies within the feature's point
        count, take precedence over legacy whole-feature global offsets.
        """
        geom_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_path,
            require_current=True,
            ras_object=ras_object,
            mesh_name=mesh_name,
            recompile_via_rasexe=recompile_via_rasexe,
            ignore_seed_count=True,
            require_complete_products=require_complete_products,
        )
        hdf_metadata = _read_mesh_metadata_from_hdf(hdf_path)
        area_names = list(hdf_metadata)
        if mesh_name is None:
            if not isinstance(mesh_index, int) or isinstance(mesh_index, bool):
                raise TypeError("mesh_index must be an integer")
            if mesh_index < 0 or mesh_index >= len(area_names):
                raise IndexError(
                    f"mesh_index {mesh_index} is outside the {len(area_names)} "
                    "compiled 2D flow area(s)"
                )
            mesh_name = area_names[mesh_index]
        elif mesh_name not in hdf_metadata:
            raise ValueError(
                f"2D flow area {mesh_name!r} is not present exactly once in "
                f"{hdf_path.name}"
            )

        if cell_size is None:
            cell_size = _read_cell_size_from_text(
                geom_path,
                mesh_name=mesh_name,
                mesh_index=mesh_index,
            )
            if cell_size is None:
                hdf_spacing = hdf_metadata[mesh_name].get("spacing_dx")
                if isinstance(hdf_spacing, (int, float)) and hdf_spacing > 0:
                    cell_size = float(hdf_spacing)
        if cell_size is None:
            raise ValueError(
                f"Base mesh spacing is unavailable for 2D flow area {mesh_name!r}"
            )
        cell_size = _normalize_positive_value(cell_size, "cell_size")
        return _audit_domain_containment_hdf(
            hdf_path,
            mesh_name,
            cell_size,
            strict_refinement_containment=strict_refinement_containment,
            allow_boundary_connections=allow_boundary_connections,
        )

    @staticmethod
    @log_call
    def set_breakline_spacing(
        geom_number: Union[str, Number, Path],
        near: Optional[float] = None,
        far: Optional[float] = None,
        near_repeats: Optional[int] = None,
        protection_radius: Optional[int] = None,
        breakline_name: Optional[str] = None,
        breakline_fid: Optional[int] = None,
        all_breaklines: bool = False,
        ras_object=None,
    ) -> Path:
        """
        Edit BreakLine spacing properties in a .g## text file.

        Target a single breakline by *breakline_name* or *breakline_fid*
        (0-based index in file order).  Set ``all_breaklines=True`` for
        bulk changes (model building, sensitivity analysis).

        HEC-RAS allows duplicate breakline names (including empty names).
        When duplicates exist, *breakline_name* matches the **first**
        occurrence.  Use *breakline_fid* for reliable targeting — call
        ``get_breakline_names()`` to inspect the FID-to-name mapping and
        check for duplicates before editing by name.

        Args:
            geom_number: Geometry number ("01", 1) or path to .g## text file.
            near: BreakLine near-spacing in project units. None keeps existing.
            far: BreakLine far-spacing in project units. None keeps existing.
            near_repeats: Number of offset seed rows on each side of breaklines.
                None keeps existing value.
            protection_radius: Enable 1-cell protection radius (0 or 1).
                None keeps existing value.
            breakline_name: Name of the breakline to modify.
            breakline_fid: 0-based index of the breakline in file order.
                Most reliable selector — breaklines can be unnamed or
                have duplicate names.
            all_breaklines: If True, apply spacing to every breakline.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.

        Returns:
            Path to .bak backup file created before writing.

        Raises:
            ValueError: If no target is specified, or if the target is
                not found in the file.
        """
        if not all_breaklines and breakline_name is None and breakline_fid is None:
            raise ValueError(
                "Provide breakline_name or breakline_fid for single-breakline "
                "edits, or set all_breaklines=True for bulk changes."
            )
        if all_breaklines and (breakline_name is not None or breakline_fid is not None):
            raise ValueError(
                "all_breaklines=True cannot be combined with "
                "breakline_name or breakline_fid."
            )
        if breakline_name is not None and breakline_fid is not None:
            raise ValueError(
                "Provide breakline_name or breakline_fid, not both."
            )
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        return _set_breakline_spacing_impl(
            geom_text_path, near, far,
            near_repeats=near_repeats,
            protection_radius=protection_radius,
            breakline_name=breakline_name,
            breakline_fid=breakline_fid,
            all_breaklines=all_breaklines,
        )

    @staticmethod
    @log_call
    def set_breakline_parts(
        geom_number: Union[str, Number, Path],
        breakline_name: str,
        parts,
        *,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Store one breakline as a multi-part polyline in the compiled HDF.

        RAS Mapper keeps a breakline as one feature that can hold several
        parts, for example a line drawn in pieces that share one name and one
        set of spacing values. The ``.g##`` text has no field for parts: each
        ``BreakLine Polyline=`` block holds one point list. Parts therefore
        exist only in the compiled geometry HDF
        (``Geometry/2D Flow Area Break Lines``).

        This method replaces the named breakline's points in that HDF with
        ``parts``, keeps its attributes (name and spacing), and leaves every
        other breakline unchanged. RAS Mapper's seed generation and mesh
        construction read the HDF, so ``GeomMesh.generate`` then regenerates
        seeds and builds the mesh with the multi-part line. The ``.g##`` text
        is not changed, and a later compile from text writes the text's
        single-part line to the HDF again.

        Args:
            geom_number: Geometry number or path to the ``.g##`` text file.
            breakline_name: Name of the breakline to replace. It must match
                exactly one breakline in the HDF.
            parts (Sequence[Sequence[tuple[float, float]]] | MultiLineString):
                The parts in order, each with at least two finite (x, y)
                points and a positive length, in project units. A Shapely
                ``MultiLineString`` or ``LineString`` is also accepted.
            hecras_dir: Optional HEC-RAS installation for HDF validation.
            ras_object (RasPrj, optional): Optional RasPrj instance.
            create_backup: Back up the HDF before replacing it (default True).

        Returns:
            Backup path, or None when ``create_backup`` is False.

        Raises:
            ValueError: Invalid parts, or no unique breakline of that name.
                No file is changed.
        """
        import h5py
        import numpy as np

        from .GeomParser import GeomParser
        from ..hdf.HdfBase import HdfBase

        if hasattr(parts, "geoms"):
            raw_parts = [list(g.coords) for g in parts.geoms]
        elif hasattr(parts, "coords"):
            raw_parts = [list(parts.coords)]
        else:
            raw_parts = [list(part) for part in parts]
        if not raw_parts:
            raise ValueError("parts must contain at least one part")
        part_coords = []
        for index, part in enumerate(raw_parts):
            coords = np.asarray(part, dtype=np.float64)
            if coords.ndim != 2 or coords.shape[1] != 2 or len(coords) < 2:
                raise ValueError(f"parts[{index}] must hold at least two (x, y) points")
            if not np.isfinite(coords).all():
                raise ValueError(f"parts[{index}] has non-finite coordinates")
            if not np.hypot(*np.diff(coords, axis=0).T).sum() > 0:
                raise ValueError(f"parts[{index}] must have a positive length")
            part_coords.append(coords)

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
            ignore_seed_count=True,
        )
        group = "Geometry/2D Flow Area Break Lines"
        keys = {name: f"{group}/{name}" for name in (
            "Attributes", "Polyline Info", "Polyline Parts", "Polyline Points")}
        with h5py.File(str(hdf_path), "r") as hf:
            if any(key not in hf for key in keys.values()):
                raise ValueError(f"{hdf_path.name} has no complete breakline group")
            names = [
                value.decode("utf-8", errors="replace").strip()
                for value in hf[keys["Attributes"]]["Name"]
            ]
            info = hf[keys["Polyline Info"]][()]
            old_parts = hf[keys["Polyline Parts"]][()]
            old_points = hf[keys["Polyline Points"]][()]
            attrs = {key: dict(hf[path].attrs) for key, path in keys.items()}
        if len(info) != len(names):
            raise ValueError(
                f"Breakline Attributes ({len(names)}) and Polyline Info ({len(info)}) row counts differ"
            )
        matches = [fid for fid, name in enumerate(names) if name == breakline_name]
        if len(matches) != 1:
            raise ValueError(
                f"Expected one breakline named {breakline_name!r}, found {len(matches)}"
            )
        target = matches[0]

        info_rows, part_rows, point_arrays = [], [], []
        point_offset = 0
        for fid, row in enumerate(info):
            if len(row) != 4 or any(not np.isfinite(v) or int(v) != v for v in row):
                raise ValueError(f"Breakline {fid} Polyline Info row must contain finite integers")
            p0, pn, q0, qn = (int(v) for v in row)
            if fid == target:
                feature_parts = part_coords
            else:
                if p0 < 0 or pn < 0 or p0 + pn > len(old_points):
                    raise ValueError(f"Breakline {fid} has out-of-bounds point slice ({p0}, {pn})")
                if q0 < 0 or qn < 0 or q0 + qn > len(old_parts):
                    raise ValueError(f"Breakline {fid} has out-of-bounds part slice ({q0}, {qn})")
                points = old_points[p0 : p0 + pn]
                if qn:
                    local_ranges = HdfBase._feature_part_ranges(old_parts[q0 : q0 + qn], p0, pn)
                    feature_parts = [points[start : start + count] for start, count in local_ranges]
                else:
                    feature_parts = [points]
            counts = [len(c) for c in feature_parts]
            info_rows.append([point_offset, sum(counts), len(part_rows), len(counts)])
            start = 0
            for count in counts:
                part_rows.append([start, count])
                start += count
            point_arrays.extend(feature_parts)
            point_offset += sum(counts)
        new = {
            "Polyline Info": np.asarray(info_rows, dtype=info.dtype).reshape((-1, 4)),
            "Polyline Parts": np.asarray(part_rows, dtype=old_parts.dtype).reshape((-1, 2)),
            "Polyline Points": np.vstack(point_arrays).astype(old_points.dtype),
        }

        temp_path = hdf_path.with_name(f".{hdf_path.name}.{uuid4().hex}.tmp")
        backup_path = None
        try:
            shutil.copy2(hdf_path, temp_path)
            with h5py.File(str(temp_path), "r+") as hf:
                for name, data in new.items():
                    del hf[keys[name]]
                    _create_hdf_dataset(hf, keys[name], data)
                    for key, value in attrs[name].items():
                        hf[keys[name]].attrs[key] = value
            with h5py.File(str(temp_path), "r") as hf:
                stored = hf[keys["Polyline Info"]][()][target]
                if int(stored[3]) != len(part_coords) or not np.array_equal(
                    hf[keys["Polyline Points"]][int(stored[0]) : int(stored[0] + stored[1])],
                    np.vstack(part_coords),
                ):
                    raise RuntimeError("Breakline part validation failed")
                if len(hf[keys["Polyline Info"]]) != len(names):
                    raise RuntimeError("Breakline count validation failed")
            if create_backup:
                backup_path = GeomParser.create_backup(hdf_path)
            release_native_sessions(temp_path, hdf_path)
            os.replace(temp_path, hdf_path)
        finally:
            if temp_path.exists():
                temp_path.unlink()

        logger.info(
            "Stored breakline %r as %d parts in %s",
            breakline_name,
            len(part_coords),
            hdf_path.name,
        )
        return backup_path

    @staticmethod
    @log_call
    def get_breakline_names(
        geom_number: Union[str, Number, Path],
        ras_object=None,
    ) -> list[tuple[int, str]]:
        """
        Read breakline names from a .g## text file.

        HEC-RAS allows duplicate and empty breakline names.  Use this
        method to inspect the FID-to-name mapping before calling
        ``set_breakline_spacing()`` or ``set_breakline_name()`` by name.
        When duplicates exist, targeting by *breakline_fid* is the most
        reliable approach.

        Returns:
            List of (fid, name) tuples in file order.  *fid* is the
            0-based index.  Unnamed breaklines have ``name=""``.
        """
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        return _read_breakline_names_from_text(geom_text_path)

    @staticmethod
    @log_call
    def set_breakline_name(
        geom_number: Union[str, Number, Path],
        new_name: str,
        breakline_fid: Optional[int] = None,
        old_name: Optional[str] = None,
        ras_object=None,
    ) -> Path:
        """
        Rename a breakline in a .g## text file.

        HEC-RAS allows duplicate and empty breakline names.
        *breakline_fid* (0-based index in file order) is the most
        reliable selector.  When using *old_name*, this method raises
        ``ValueError`` if multiple breaklines share that name — use
        ``get_breakline_names()`` to inspect duplicates first, then
        target by FID or assign unique descriptive names.

        Args:
            geom_number: Geometry number or path to .g## text file.
            new_name: New name to assign.
            breakline_fid: 0-based index of the breakline in file order.
                Most reliable selector — breaklines can be unnamed or
                have duplicate names.
            old_name: Current name of the breakline.  Raises if
                multiple breaklines share this name.
            ras_object (RasPrj, optional): Optional RasPrj instance.

        Returns:
            Path to .bak backup file created before writing.

        Raises:
            ValueError: If neither selector is given, both are given,
                the target is not found, or *old_name* matches multiple
                breaklines.
        """
        if breakline_fid is None and old_name is None:
            raise ValueError("Provide breakline_fid or old_name.")
        if breakline_fid is not None and old_name is not None:
            raise ValueError("Provide breakline_fid or old_name, not both.")
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        return _set_breakline_name_impl(
            geom_text_path, new_name,
            breakline_fid=breakline_fid,
            old_name=old_name,
        )

    @staticmethod
    @log_call
    def get_breakline_spacing(
        geom_number: Union[str, Number, Path],
        ras_object=None,
    ) -> list[tuple[int, str, float, float, int, int]]:
        """
        Read per-breakline spacing from a .g## text file.

        HEC-RAS allows duplicate and empty breakline names.  The *fid*
        in each tuple is the most reliable identifier — use it with
        ``set_breakline_spacing(breakline_fid=...)`` when names are
        ambiguous.

        Returns:
            List of (fid, name, near, far, near_repeats, protection_radius)
            tuples in file order.  *fid* is the 0-based index.
        """
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        return _read_breakline_spacing_from_text(geom_text_path)

    @staticmethod
    @log_call
    def get_refinement_region_names(
        geom_number: Union[str, Number, Path],
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> list[tuple[int, str]]:
        """
        Read refinement region names from the compiled HDF.

        HEC-RAS allows duplicate and empty refinement region names.
        Use this method to inspect the FID-to-name mapping before
        calling ``set_refinement_region_spacing()`` or
        ``set_refinement_region_name()`` by name.  When duplicates
        exist, targeting by *region_fid* is the most reliable approach.

        Refinement regions are stored in HDF, not .g## text.  The compiled
        HDF must already exist.

        Returns:
            List of (fid, name) tuples in HDF order.  *fid* is the
            0-based index.
        """
        import h5py

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        rr_key = "Geometry/2D Flow Area Refinement Regions/Attributes"
        result = []
        with h5py.File(str(hdf_path), "r") as hf:
            if rr_key not in hf:
                return result
            data = read_typed(hf[rr_key], slice(None))
            for i, row in enumerate(data):
                name = row["Name"].decode("utf-8", errors="replace").strip()
                result.append((i, name))
        return result

    @staticmethod
    @log_call
    def set_refinement_region_name(
        geom_number: Union[str, Number, Path],
        new_name: str,
        region_fid: Optional[int] = None,
        old_name: Optional[str] = None,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> None:
        """
        Rename a refinement region in the compiled HDF.

        HEC-RAS allows duplicate and empty refinement region names.
        *region_fid* (0-based index in HDF order) is the most reliable
        selector.  When using *old_name*, this method raises
        ``ValueError`` if multiple regions share that name — use
        ``get_refinement_region_names()`` to inspect duplicates first,
        then target by FID or assign unique descriptive names.

        Args:
            geom_number: Geometry number or path to .g## text file.
            new_name: New name to assign.
            region_fid: 0-based index of the region in HDF order.
                Most reliable selector — regions can be unnamed or
                have duplicate names.
            old_name: Current name of the region.  Raises if multiple
                regions share this name.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance.

        Raises:
            ValueError: If neither selector is given, both are given,
                the target is not found, or *old_name* matches multiple
                regions.
        """
        import h5py

        if region_fid is None and old_name is None:
            raise ValueError("Provide region_fid or old_name.")
        if region_fid is not None and old_name is not None:
            raise ValueError("Provide region_fid or old_name, not both.")

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        rr_key = "Geometry/2D Flow Area Refinement Regions/Attributes"
        with h5py.File(str(hdf_path), "r+") as hf:
            if rr_key not in hf:
                raise ValueError("No refinement regions in geometry HDF.")
            data = hf[rr_key][:]

            found_idx = None
            for i in range(len(data)):
                name = data["Name"][i].decode("utf-8", errors="replace").strip()
                match = False
                if region_fid is not None:
                    match = i == region_fid
                elif old_name is not None:
                    match = name == old_name
                if match:
                    if found_idx is not None:
                        raise ValueError(
                            f"Multiple refinement regions match {repr(old_name)}; "
                            f"use region_fid for disambiguation."
                        )
                    found_idx = i

            if found_idx is None:
                target = (
                    f"FID {region_fid}" if region_fid is not None
                    else repr(old_name)
                )
                raise ValueError(
                    f"Refinement region {target} not found in HDF."
                )

            name_len = data.dtype["Name"].itemsize
            encoded = new_name.encode("utf-8")
            if len(encoded) > name_len:
                encoded = new_name.encode("utf-8")[:name_len]
                encoded = encoded.decode("utf-8", errors="ignore").encode("utf-8")
            data["Name"][found_idx] = encoded
            hf[rr_key][:] = data

        logger.info(
            f"Renamed refinement region FID {found_idx} → '{new_name}' "
            f"in {hdf_path.name}"
        )

    @staticmethod
    @log_call
    def get_refinement_regions(
        geom_number: Union[str, Number, Path],
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> list[dict]:
        """
        Read refinement region names and spacing from the compiled HDF.

        HEC-RAS allows duplicate and empty refinement region names.
        The *fid* in each dict is the most reliable identifier — use it
        with ``set_refinement_region_spacing(region_fid=...)`` or
        ``set_refinement_region_name(region_fid=...)`` when names are
        ambiguous.

        Refinement regions are stored in HDF, not .g## text.  The compiled
        HDF must already exist.

        Returns:
            List of dicts with keys: fid, name, spacing_dx, spacing_dy.
            Empty list if no refinement regions exist.
        """
        import h5py

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        rr_key = "Geometry/2D Flow Area Refinement Regions/Attributes"
        result = []
        with h5py.File(str(hdf_path), "r") as hf:
            if rr_key not in hf:
                return result
            data = read_typed(hf[rr_key], slice(None))
            has_dx = "Spacing dx" in data.dtype.names
            has_dy = "Spacing dy" in data.dtype.names
            for i, row in enumerate(data):
                name = row["Name"].decode("utf-8", errors="replace").strip()
                dx = float(row["Spacing dx"]) if has_dx else 0.0
                dy = float(row["Spacing dy"]) if has_dy else 0.0
                result.append({
                    "fid": i, "name": name,
                    "spacing_dx": dx, "spacing_dy": dy,
                })
        return result

    @staticmethod
    @log_call
    def set_refinement_region_spacing(
        geom_number: Union[str, Number, Path],
        spacing_dx: Optional[float] = None,
        spacing_dy: Optional[float] = None,
        region_name: Optional[str] = None,
        region_fid: Optional[int] = None,
        all_regions: bool = False,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> None:
        """
        Set refinement region cell spacing in the compiled HDF.

        Refinement regions override the base cell size within their
        polygon boundaries.  Target a single region by *region_name*
        or *region_fid* (0-based index in HDF order).  Set
        ``all_regions=True`` for bulk changes.

        HEC-RAS allows duplicate and empty refinement region names.
        When duplicates exist, *region_name* matches the **first**
        occurrence.  Use *region_fid* for reliable targeting — call
        ``get_refinement_region_names()`` to inspect the FID-to-name
        mapping and check for duplicates before editing by name.

        Args:
            geom_number: Geometry number or path to .g## text file.
            spacing_dx: Cell spacing in the X direction (project units).
                None keeps existing value.
            spacing_dy: Cell spacing in the Y direction (project units).
                None keeps existing value.  Defaults to spacing_dx if
                spacing_dx is provided and spacing_dy is None.
            region_name: Name of the refinement region to modify.
            region_fid: 0-based index of the region in HDF order.
                Most reliable selector — regions can be unnamed or
                have duplicate names.
            all_regions: If True, apply spacing to every region.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance.

        Raises:
            ValueError: If no target is specified, or if the target is
                not found.
        """
        import h5py

        if not all_regions and region_name is None and region_fid is None:
            raise ValueError(
                "Provide region_name or region_fid for single-region edits, "
                "or set all_regions=True for bulk changes."
            )
        if all_regions and (region_name is not None or region_fid is not None):
            raise ValueError(
                "all_regions=True cannot be combined with "
                "region_name or region_fid."
            )
        if region_name is not None and region_fid is not None:
            raise ValueError(
                "Provide region_name or region_fid, not both."
            )
        if spacing_dx is not None and spacing_dy is None:
            spacing_dy = spacing_dx

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        rr_key = "Geometry/2D Flow Area Refinement Regions/Attributes"
        with h5py.File(str(hdf_path), "r+") as hf:
            if rr_key not in hf:
                raise ValueError("No refinement regions in geometry HDF.")
            data = hf[rr_key][:]
            has_dx = "Spacing dx" in data.dtype.names
            has_dy = "Spacing dy" in data.dtype.names
            if not has_dx or not has_dy:
                raise ValueError(
                    "HDF refinement regions missing Spacing columns."
                )

            if region_name is not None:
                has_name_col = "Name" in data.dtype.names
                if not has_name_col:
                    raise ValueError(
                        "HDF refinement regions missing Name column — "
                        "use region_fid instead."
                    )
                matches = [
                    i for i in range(len(data))
                    if data["Name"][i].decode("utf-8", errors="replace").strip()
                    == region_name
                ]
                if len(matches) > 1:
                    raise ValueError(
                        f"Multiple refinement regions named '{region_name}' "
                        f"(count={len(matches)}). Use region_fid for "
                        f"disambiguation — call get_refinement_region_names() "
                        f"to inspect FID-to-name mapping."
                    )

            found = False
            for i in range(len(data)):
                if all_regions:
                    target_match = True
                elif region_fid is not None:
                    target_match = i == region_fid
                else:
                    name = data["Name"][i].decode("utf-8", errors="replace").strip()
                    target_match = name == region_name
                if not target_match:
                    continue
                found = True
                if spacing_dx is not None:
                    data["Spacing dx"][i] = spacing_dx
                if spacing_dy is not None:
                    data["Spacing dy"][i] = spacing_dy

            if not all_regions and not found:
                target_desc = (
                    f"FID {region_fid}" if region_fid is not None
                    else f"'{region_name}'"
                )
                raise ValueError(
                    f"Refinement region {target_desc} not found in HDF."
                )
            _write_compound_fields(hf[rr_key], data, ("Spacing dx", "Spacing dy"))

        target = (
            f"FID {region_fid}" if region_fid is not None
            else region_name or "ALL"
        )
        logger.info(
            f"Refinement region [{target}]: dx={spacing_dx}, dy={spacing_dy} "
            f"→ {hdf_path.name}"
        )

    @staticmethod
    @log_call
    def clip_refinement_regions(
        geom_number: str | Number | Path,
        perimeter,
        *,
        min_area: float = 0.0,
        invalid_regions: str = "raise",
        hecras_dir: str | Path | None = None,
        ras_object=None,
    ) -> tuple[list[dict[str, Any]], pandas.DataFrame]:
        """Prepare delivered refinement regions for a smaller 2D perimeter.

        Read the source HDF without modifying it. Intersect each region with
        *perimeter*, retain its native spacing properties, and return mappings
        for ``replace_refinement_regions()`` plus a per-source-region DataFrame.
        Disconnected intersections become separate output regions in source
        order, with the same name and properties. Duplicate names are permitted.

        Args:
            geom_number: Source geometry number or .g## text path.
            perimeter (shapely.geometry.Polygon | MultiPolygon | Sequence[Sequence[float]]):
                Clipping mask or (N, 2) XY coordinates in the
                source geometry's CRS and project length units. Holes are not
                supported by the replacement writer. A disconnected inward
                buffer may be a MultiPolygon; every positive-area intersection
                fragment is retained by default. This mask does not author the
                computational-domain perimeter.
            min_area: Optional fragment area cutoff in squared project units.
                Default zero retains every positive-area fragment, including
                regions smaller than one spacing_dx * spacing_dy cell. Such
                regions do not necessarily produce an interior grid point.
            invalid_regions: "raise" (default) rejects invalid polygons or
                unsupported holes; "drop" records them as dropped and continues.
                "repair" uses GEOS make_valid and partitions holes without
                filling them. Zero-area remnants are recorded. Repair hashes
                and areas are returned in report.attrs["repairs"].
            hecras_dir: Optional HEC-RAS installation for source HDF validation.
            ras_object (RasPrj | None): Optional source RasPrj context.

        Returns:
            (regions, report). Regions preserve X/Y spacing, shifts, perimeter
            spacing, near repeats, far spacing and protection radius. Report
            columns are source_fid, name, status (kept/clipped/dropped), reason,
            source_area, retained_area, output_fids, touches_perimeter and
            below_one_cell_area. Areas use squared project units.

        Raises:
            ValueError: Invalid perimeter, area cutoff, source polygon or
                unsupported interior rings. No files are written.

        Notes:
            Clipping changes the region extent used as the grid origin and
            creates new perimeter transitions. Retaining spacing and shifts
            does not reproduce the full region's original points or transitions.
        """
        import h5py
        import numpy as np
        import pandas as pd
        from shapely.geometry import MultiPolygon, Polygon

        from ..hdf.HdfBndry import HdfBndry

        child = perimeter if isinstance(perimeter, (Polygon, MultiPolygon)) else Polygon(
            _normalise_polygon_coords(perimeter)
        )
        parts = list(_iter_polygon_geometries(child))
        if child.is_empty or not child.is_valid or child.area <= 0 or not parts or any(p.interiors for p in parts):
            raise ValueError("perimeter must be a valid positive-area Polygon or MultiPolygon without holes")
        min_area = float(min_area)
        if not math.isfinite(min_area) or min_area < 0:
            raise ValueError("min_area must be finite and non-negative")
        if invalid_regions not in ("raise", "drop", "repair"):
            raise ValueError("invalid_regions must be 'raise', 'drop' or 'repair'")
        source_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            source_path, hecras_dir=hecras_dir, ras_object=ras_object,
            ignore_seed_count=True,
        )
        source = HdfBndry.get_refinement_regions(hdf_path)
        properties = {
            "Spacing dx": "spacing_dx", "Spacing dy": "spacing_dy",
            "Shift dx": "shift_dx", "Shift dy": "shift_dy",
            "Perimeter Spacing": "perimeter_spacing",
            "Near Spacing Repeats": "near_repeats", "Far Spacing": "far_spacing",
            "Protection Radius": "protection_radius",
        }
        with h5py.File(hdf_path, "r") as hdf:
            key = "Geometry/2D Flow Area Refinement Regions/Attributes"
            attributes = _coerce_refinement_region_attributes(read_typed(hdf[key])) if key in hdf else []
        output: list[dict[str, Any]] = []
        rows = []
        repairs = []
        for fid, row in source.iterrows():
            region = row.geometry
            parts = list(_iter_polygon_geometries(region))
            repaired = False
            if invalid_regions == "repair" and (
                region.is_empty or not region.is_valid or not parts or any(p.interiors for p in parts)
            ):
                region, evidence = _repair_refinement_polygon(region)
                repairs.append({"source_fid": int(fid), "name": row["Name"], **evidence})
                parts = list(_iter_polygon_geometries(region))
                repaired = True
                if not parts:
                    rows.append({
                        "source_fid": int(fid), "name": row["Name"], "status": "dropped",
                        "reason": "degenerate_source_no_positive_area", "source_area": float(row.geometry.area),
                        "retained_area": 0.0, "output_fids": [], "touches_perimeter": False,
                        "below_one_cell_area": False,
                    })
                    continue
            if region.is_empty or not region.is_valid or not parts or (
                invalid_regions != "repair" and any(p.interiors for p in parts)
            ):
                if invalid_regions == "raise":
                    raise ValueError(f"Source region FID {fid} is invalid or has unsupported interior rings")
                reason = "unsupported_interior_rings" if any(p.interiors for p in parts) else "invalid_source_geometry"
                rows.append({
                    "source_fid": int(fid), "name": row["Name"], "status": "dropped",
                    "reason": reason, "source_area": float(region.area),
                    "retained_area": 0.0, "output_fids": [], "touches_perimeter": False,
                    "below_one_cell_area": False,
                })
                continue
            native = {target: attributes[fid][field].item() for field, target in properties.items()}
            dx, dy = float(native["spacing_dx"]), float(native["spacing_dy"])
            if not np.isfinite([dx, dy]).all() or min(dx, dy) <= 0:
                raise ValueError(f"Source region FID {fid} has invalid X/Y spacing")
            intersection = region.intersection(child)
            fragments = [p for p in _iter_polygon_geometries(intersection) if p.area > 0]
            kept = [p for p in fragments if p.area >= min_area]
            if any(p.interiors for p in kept):
                if invalid_regions != "repair":
                    raise ValueError(f"Clipped region FID {fid} has unsupported interior rings")
                kept = _hole_free_refinement_parts(kept)
            output_fids = []
            for part in kept:
                output_fids.append(len(output))
                output.append({"name": row["Name"], "polygon": part, **native})
            retained = sum(p.area for p in kept)
            if not fragments:
                status, reason = "dropped", "no_polygon_overlap"
            elif not kept:
                status, reason = "dropped", "below_min_area"
            elif region.equals(intersection) and len(kept) == len(fragments):
                status, reason = "kept", "inside_child_perimeter"
            else:
                status, reason = "clipped", "child_perimeter_intersection"
                if len(kept) != len(fragments):
                    reason = "intersection_fragments_below_min_area"
            rows.append({
                "source_fid": int(fid), "name": row["Name"], "status": status,
                "reason": ("repaired_source_geometry:" + reason) if repaired else reason, "source_area": float(region.area),
                "retained_area": float(retained), "output_fids": output_fids,
                "touches_perimeter": any(p.intersects(child.boundary) for p in kept),
                "below_one_cell_area": any(p.area < dx * dy for p in kept),
            })
        columns = ["source_fid", "name", "status", "reason", "source_area",
                   "retained_area", "output_fids", "touches_perimeter", "below_one_cell_area"]
        report = pd.DataFrame(rows, columns=columns).astype({
            "source_fid": "int64", "source_area": "float64",
            "retained_area": "float64", "touches_perimeter": "bool",
            "below_one_cell_area": "bool",
        })
        report.attrs["repairs"] = repairs
        return output, report

    @staticmethod
    @log_call
    def replace_refinement_regions(
        geom_number: Union[str, Number, Path],
        regions: Sequence[Mapping[str, Any]],
        *,
        expected_existing_names: Optional[Sequence[str]] = None,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Atomically replace the complete HDF refinement-region collection.

        Each region mapping requires ``polygon`` (or ``geometry``) and
        ``spacing_dx``; ``spacing_dy`` defaults to ``spacing_dx`` and ``name``
        defaults to an empty string. The replacement is built and validated in
        a same-directory temporary HDF before it is promoted over the original.

        A Shapely ``MultiPolygon`` (or any object with ``geoms``) becomes one
        multi-part region: one HDF feature whose parts are its polygons, in
        order, each stored as a closed ring. This is how RAS Mapper stores a
        region drawn with several parts; all parts share the region's spacing
        and properties.

        Optional native properties are ``shift_dx``, ``shift_dy``,
        ``perimeter_spacing``, ``near_repeats``, ``far_spacing`` and
        ``protection_radius``. Missing floating properties default to NaN;
        missing repeats and protection radius default to zero. Polygon holes
        are rejected rather than silently filled. Use ``clip_refinement_regions``
        to prepare a delivered collection for a child perimeter.

        ``expected_existing_names`` is an optimistic-concurrency guard. Names
        are compared in HDF/FID order and may contain duplicates or empty
        strings because HEC-RAS permits both. Passing an empty ``regions``
        sequence removes the refinement-region group.
        """
        import h5py
        import numpy as np

        from .GeomParser import GeomParser

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
            # Refinement-region replacement does not consume computation
            # cells. A freshly imported, intentionally unmeshed HDF is valid
            # as long as perimeter and breakline identity are current.
            ignore_seed_count=True,
        )
        rr_group_key = "Geometry/2D Flow Area Refinement Regions"
        attr_key = f"{rr_group_key}/Attributes"
        info_key = f"{rr_group_key}/Polygon Info"
        parts_key = f"{rr_group_key}/Polygon Parts"
        points_key = f"{rr_group_key}/Polygon Points"

        with h5py.File(str(hdf_path), "r") as hf:
            if attr_key in hf:
                existing_names = [
                    row.decode("utf-8", errors="replace").strip()
                    for row in hf[attr_key]["Name"]
                ]
            else:
                existing_names = []
        if expected_existing_names is not None:
            expected_existing = [str(name) for name in expected_existing_names]
            if existing_names != expected_existing:
                raise ValueError(
                    "Existing refinement-region collection changed before replacement: "
                    f"expected {expected_existing!r}, found {existing_names!r}"
                )

        normalized: List[dict] = []
        for index, raw in enumerate(regions):
            if not isinstance(raw, Mapping):
                raise TypeError(f"regions[{index}] must be a mapping")
            polygon = raw.get("polygon", raw.get("geometry"))
            if polygon is None:
                raise ValueError(f"regions[{index}] is missing polygon or geometry")
            part_polygons = list(polygon.geoms) if hasattr(polygon, "geoms") else [polygon]
            if not part_polygons:
                raise ValueError(f"regions[{index}] polygon has no parts")
            part_coords = []
            for part in part_polygons:
                if hasattr(part, "interiors") and part.interiors:
                    raise ValueError(f"regions[{index}] polygon has unsupported interior rings")
                coords = _normalise_polygon_coords(part)
                if len(coords) < 3:
                    raise ValueError(
                        f"regions[{index}] polygon must have at least 3 vertices"
                    )
                if not np.isfinite(coords).all():
                    raise ValueError(f"regions[{index}] polygon has non-finite coordinates")
                if not np.array_equal(coords[0], coords[-1]):
                    coords = np.vstack([coords, coords[:1]])
                if len(coords) < 4:
                    raise ValueError(
                        f"regions[{index}] polygon must have at least 3 distinct ring vertices"
                    )
                part_coords.append(coords)
            coords = np.vstack(part_coords)

            spacing_dx = float(raw.get("spacing_dx"))
            spacing_dy = float(raw.get("spacing_dy", spacing_dx))
            if (
                not np.isfinite(spacing_dx)
                or not np.isfinite(spacing_dy)
                or spacing_dx <= 0
                or spacing_dy <= 0
            ):
                raise ValueError(
                    f"regions[{index}] spacing must be finite and positive"
                )
            normalized.append(
                {
                    "name": _truncate_ras_name(str(raw.get("name", ""))),
                    "coords": np.asarray(coords, dtype=np.float64),
                    "part_counts": [len(c) for c in part_coords],
                    "spacing_dx": spacing_dx,
                    "spacing_dy": spacing_dy,
                }
            )
            native = normalized[-1]
            for key in ("shift_dx", "shift_dy", "perimeter_spacing", "far_spacing"):
                value = float(raw.get(key, np.nan))
                if not np.isnan(value) and (
                    not np.isfinite(value) or abs(value) > np.finfo(np.float32).max
                    or (key in ("perimeter_spacing", "far_spacing") and value <= 0)
                ):
                    raise ValueError(f"regions[{index}] {key} must be valid native spacing/shift or NaN")
                native[key] = value
            for key, upper in (("near_repeats", np.iinfo(np.int32).max), ("protection_radius", 1)):
                value = raw.get(key, 0)
                if not isinstance(value, (int, np.integer)) or not 0 <= value <= upper:
                    raise ValueError(f"regions[{index}] {key} must be an integer in [0, {upper}]")
                native[key] = int(value)

        attributes = _refinement_region_attribute_rows(normalized)
        info_rows = []
        part_rows = []
        point_arrays = []
        point_offset = 0
        for region in normalized:
            coords = region["coords"]
            # Info: first point, point count, first part, part count. Parts:
            # each part's first point within the feature, and its count.
            info_rows.append(
                [point_offset, len(coords), len(part_rows), len(region["part_counts"])]
            )
            part_start = 0
            for count in region["part_counts"]:
                part_rows.append([part_start, count])
                part_start += count
            point_arrays.append(coords)
            point_offset += len(coords)
        polygon_info = np.asarray(info_rows, dtype=np.int32).reshape((-1, 4))
        polygon_parts = np.asarray(part_rows, dtype=np.int32).reshape((-1, 2))
        polygon_points = (
            np.vstack(point_arrays)
            if point_arrays
            else np.empty((0, 2), dtype=np.float64)
        )

        temp_path = hdf_path.with_name(f".{hdf_path.name}.{uuid4().hex}.tmp")
        backup_path = None
        try:
            shutil.copy2(hdf_path, temp_path)
            with h5py.File(str(temp_path), "r+") as hf:
                if rr_group_key in hf:
                    del hf[rr_group_key]
                if normalized:
                    hf.require_group(rr_group_key)
                    _create_hdf_dataset(hf, attr_key, attributes)
                    _create_hdf_dataset(hf, info_key, polygon_info)
                    _create_hdf_dataset(hf, parts_key, polygon_parts)
                    _create_hdf_dataset(hf, points_key, polygon_points)
                    _set_refinement_region_dataset_metadata(hf, rr_group_key)

            with h5py.File(str(temp_path), "r") as hf:
                if normalized:
                    stored_names = [
                        value.decode("utf-8", errors="replace").strip()
                        for value in hf[attr_key]["Name"]
                    ]
                    expected_names = [region["name"] for region in normalized]
                    if stored_names != expected_names:
                        raise RuntimeError(
                            "Refinement-region name validation failed: "
                            f"{stored_names!r}"
                        )
                    if len(hf[info_key]) != len(normalized):
                        raise RuntimeError("Refinement-region count validation failed")
                    if len(hf[parts_key]) != len(polygon_parts):
                        raise RuntimeError("Refinement-region part validation failed")
                    if len(hf[points_key]) != len(polygon_points):
                        raise RuntimeError("Refinement-region point validation failed")
                elif rr_group_key in hf:
                    raise RuntimeError("Empty replacement left a refinement-region group")

            if create_backup:
                backup_path = GeomParser.create_backup(hdf_path)
            release_native_sessions(temp_path, hdf_path)
            os.replace(temp_path, hdf_path)
        finally:
            if temp_path.exists():
                temp_path.unlink()

        logger.info(
            "Replaced %d refinement regions with %d in %s",
            len(existing_names),
            len(normalized),
            hdf_path.name,
        )
        return backup_path

    @staticmethod
    @log_call
    def add_refinement_region(
        geom_number: Union[str, Number, Path],
        polygon,
        spacing_dx: float,
        spacing_dy: Optional[float] = None,
        name: str = "",
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        use_rasmapper: Optional[bool] = None,
    ) -> int:
        """
        Create a new refinement region in the compiled geometry HDF.

        Refinement regions override the base cell size within their
        polygon boundaries during mesh generation.  They are stored
        exclusively in HDF — there is no .g## text representation.

        On Windows/Wine, real product geometry is authored through RAS
        Mapper's ``MeshRegions`` feature layer and verified with a fresh
        product reload. Synthetic or cross-platform fixtures use the complete
        nine-field native HDF schema and polygon-table metadata.

        Args:
            geom_number: Geometry number or path to .g## text file.
            polygon (list[tuple[float, float]] | Polygon): Region boundary as a list of (x, y) tuples,
                a Shapely Polygon, or any object whose
                ``exterior.coords`` yields (x, y) pairs.
                The ring is closed automatically if needed.
            spacing_dx: Cell spacing in the X direction (project
                units, e.g. feet or metres).
            spacing_dy: Stored Y-direction spacing. Defaults to *spacing_dx*
                when ``None``. HEC-RAS 6.x stores this value, but its Mapper
                manual says independent Y spacing is not implemented; use
                equal X/Y spacing unless qualifying a newer product behavior.
            name: Region name stored in the HDF ``Name`` field
                (max 32 bytes UTF-8).  Empty string is valid.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance.
            use_rasmapper: Force product-backed authoring (True) or the
                low-level native-schema writer (False). ``None`` selects the
                product path for real geometry on Windows/Wine and retains the
                low-level path for synthetic fixtures and non-Windows hosts.

        Returns:
            The 0-based FID of the newly created region.

        Raises:
            ValueError: If *polygon* has fewer than 3 vertices or
                *spacing_dx* is not positive.
        """
        import h5py
        import numpy as np

        if spacing_dy is None:
            spacing_dy = spacing_dx
        if spacing_dx <= 0 or spacing_dy <= 0:
            raise ValueError(
                f"Spacing must be positive (got dx={spacing_dx}, dy={spacing_dy})."
            )

        # ── Normalise polygon to (N, 2) float64 array ──────────────
        coords = _normalise_polygon_coords(polygon)
        if len(coords) < 3:
            raise ValueError(
                f"Polygon must have at least 3 vertices (got {len(coords)})."
            )
        # Close the ring if caller didn't
        if not np.allclose(coords[0], coords[-1]):
            coords = np.vstack([coords, coords[:1]])

        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        if use_rasmapper is None:
            with h5py.File(str(hdf_path), "r") as hf:
                has_product_polygon_table = (
                    "Geometry/2D Flow Areas/Polygon Points" in hf
                )
            use_rasmapper = platform.system() == "Windows" and (
                hecras_dir is not None or has_product_polygon_table
            )
        if use_rasmapper:
            new_fid = _add_refinement_region_via_mapper(
                hdf_path,
                coords,
                float(spacing_dx),
                float(spacing_dy),
                str(name),
                hecras_dir,
            )
            logger.info(
                f"Added RAS Mapper refinement region FID {new_fid} "
                f"(name='{name}', dx={spacing_dx}, dy={spacing_dy}, "
                f"vertices={len(coords)}) → {hdf_path.name}"
            )
            return new_fid

        rr_group_key = "Geometry/2D Flow Area Refinement Regions"
        attr_key = f"{rr_group_key}/Attributes"
        info_key = f"{rr_group_key}/Polygon Info"
        parts_key = f"{rr_group_key}/Polygon Parts"
        points_key = f"{rr_group_key}/Polygon Points"

        # ── Encode name ─────────────────────────────────────────────
        name_bytes = name.encode("utf-8")[:32]
        # Ensure valid UTF-8 after byte truncation
        name_bytes = name_bytes.decode("utf-8", errors="ignore").encode("utf-8")

        attr_dtype = _refinement_region_attribute_dtype()

        n_pts = len(coords)
        new_attr_row = _refinement_region_attribute_rows(
            [
                {
                    "name": name_bytes.decode("utf-8"),
                    "spacing_dx": spacing_dx,
                    "spacing_dy": spacing_dy,
                }
            ]
        )
        coords_xy = np.asarray(coords[:, :2], dtype=np.float64)

        with h5py.File(str(hdf_path), "a") as hf:
            # ── Read existing data (if any) ─────────────────────────
            if attr_key in hf:
                old_attrs = hf[attr_key][:]
                old_info = hf[info_key][:]
                old_parts = hf[parts_key][:] if parts_key in hf else np.empty((0, 2), dtype=np.int32)
                old_points = hf[points_key][:]

                old_attrs = _coerce_refinement_region_attributes(old_attrs)

                if old_points.ndim != 2 or old_points.shape[1] not in (2, 3):
                    raise ValueError(
                        "Refinement-region Polygon Points must have two or "
                        f"three columns, got shape {old_points.shape}."
                    )
                if old_points.shape[1] == 3:
                    old_points = old_points[:, :2]

                existing_n = len(old_attrs)
                total_old_pts = len(old_points)
                total_old_parts = len(old_parts)
            else:
                old_attrs = np.empty(0, dtype=attr_dtype)
                old_info = np.empty((0, 4), dtype=np.int32)
                old_parts = np.empty((0, 2), dtype=np.int32)
                old_points = np.empty((0, 2), dtype=np.float64)
                existing_n = 0
                total_old_pts = 0
                total_old_parts = 0

            new_fid = existing_n

            # ── Build expanded arrays ───────────────────────────────
            merged_attrs = np.concatenate([old_attrs, new_attr_row])

            new_info_row = np.array(
                [[total_old_pts, n_pts, total_old_parts, 1]],
                dtype=np.int32,
            )
            merged_info = np.vstack([old_info, new_info_row]) if existing_n > 0 else new_info_row

            new_parts_row = np.array([[0, n_pts]], dtype=np.int32)
            merged_parts = np.vstack([old_parts, new_parts_row]) if total_old_parts > 0 else new_parts_row

            merged_points = (
                np.vstack([old_points, coords_xy])
                if total_old_pts > 0
                else coords_xy
            )

            # ── Delete-and-recreate (matches RASDecomp pattern) ─────
            for key in (attr_key, info_key, parts_key, points_key):
                if key in hf:
                    del hf[key]

            _create_hdf_dataset(hf, attr_key, merged_attrs)
            _create_hdf_dataset(hf, info_key, merged_info)
            _create_hdf_dataset(hf, parts_key, merged_parts)
            _create_hdf_dataset(hf, points_key, merged_points)
            _set_refinement_region_dataset_metadata(hf, rr_group_key)

        logger.info(
            f"Added refinement region FID {new_fid} "
            f"(name='{name}', dx={spacing_dx}, dy={spacing_dy}, "
            f"vertices={n_pts}) → {hdf_path.name}"
        )
        return new_fid

    @staticmethod
    @log_call
    def add_flowline_refinement_regions(
        geom_number: Union[str, Number, Path],
        flowlines,
        buffer_width: float,
        spacing_dx: Optional[float] = None,
        spacing_dy: Optional[float] = None,
        name_prefix: str = "FlowlineRR",
        name_column: Optional[str] = None,
        simplify_tolerance: Optional[float] = None,
        preserve_topology: bool = True,
        trim_geometries=None,
        trim_distance: float = 0.0,
        trim_hook: Optional[Callable] = None,
        trim_overlaps: bool = False,
        cap_style: Union[str, int] = "flat",
        join_style: Union[str, int] = "round",
        mitre_limit: float = 5.0,
        min_area: float = 0.0,
        project_crs: Optional[object] = None,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> list[dict]:
        """
        Buffer channel flowlines into HEC-RAS refinement regions.

        This is the high-level API equivalent of the HEC-RAS Mapper workflow
        that filters flowlines, buffers them to refinement-region polygons,
        and sets the region X/Y cell spacing to the selected buffer width.
        The final write still goes through ``add_refinement_region()`` so the
        generated HDF datasets use the same schema as the lower-level helper.

        Args:
            geom_number: Geometry number, .g## text path, or resolvable geometry
                selector.  A current compiled .g##.hdf workspace must exist.
            flowlines (GeoDataFrame | GeoSeries | LineString | MultiLineString | Iterable): GeoDataFrame, GeoSeries, LineString, MultiLineString,
                or iterable of shapely line geometries. GeoDataFrame inputs are
                reprojected to the project CRS when both CRS values are known;
                inputs without a CRS are assumed to already be in project CRS.
            buffer_width: Distance used to buffer each flowline, in project
                units. Defaults ``spacing_dx`` and ``spacing_dy`` to this value.
            spacing_dx: Refinement-region X spacing. Defaults to
                ``buffer_width``.
            spacing_dy: Refinement-region Y spacing. Defaults to
                ``spacing_dx``.
            name_prefix: Prefix used when ``name_column`` is not supplied.
            name_column: Optional GeoDataFrame column for region names.
            simplify_tolerance: Optional line simplification tolerance applied
                before buffering.
            preserve_topology: Passed to shapely ``simplify()``.
            trim_geometries (GeoDataFrame | BaseGeometry | Iterable, optional): Optional GeoDataFrame, geometry, or iterable of
                geometries to subtract from generated buffers. Use this for
                bridge, confluence, levee, or other overlap avoidance zones.
            trim_distance: Optional buffer distance applied to
                ``trim_geometries`` before subtraction.
            trim_hook: Optional callable ``f(polygon, line, source)`` that can
                return a custom trimmed polygon, MultiPolygon, or ``None`` to
                skip a flowline. ``source`` contains ``index`` and
                ``properties`` from the input record.
            trim_overlaps: If True, subtract previously-created flowline
                regions from later regions. This is order-dependent but useful
                for quickly removing confluence overlaps.
            cap_style: Shapely buffer cap style: ``"round"``, ``"flat"``, or
                ``"square"``; integer shapely style values are also accepted.
            join_style: Shapely buffer join style: ``"round"``, ``"mitre"`` /
                ``"miter"``, or ``"bevel"``.
            mitre_limit: Shapely buffer mitre limit.
            min_area: Skip trimmed polygon parts smaller than this area.
            project_crs: Optional CRS override for GeoDataFrame reprojection.
                If omitted, the method attempts to read the project CRS from
                the compiled geometry HDF/RASMapper files when needed.
            hecras_dir: Override HEC-RAS installation directory for HDF
                resolution consistency with other ``GeomMesh`` methods.
            ras_object (RasPrj, optional): Optional RasPrj instance.

        Returns:
            List of dictionaries mapping each written region to its HDF FID,
            stored name, source feature index, spacing, buffer width, and area.

        Raises:
            ValueError: If spacing/buffer inputs are non-positive, if
                ``flowlines`` contains non-line geometries, or if
                ``name_column`` is requested but absent.
        """
        if buffer_width <= 0:
            raise ValueError(f"buffer_width must be positive (got {buffer_width}).")
        if spacing_dx is None:
            spacing_dx = buffer_width
        if spacing_dy is None:
            spacing_dy = spacing_dx
        if spacing_dx <= 0 or spacing_dy <= 0:
            raise ValueError(
                f"Spacing must be positive (got dx={spacing_dx}, dy={spacing_dy})."
            )
        if simplify_tolerance is not None and simplify_tolerance < 0:
            raise ValueError("simplify_tolerance must be non-negative.")
        if min_area < 0:
            raise ValueError("min_area must be non-negative.")

        target_crs = project_crs
        if target_crs is None and (
            _spatial_input_crs(flowlines) is not None
            or _spatial_input_crs(trim_geometries) is not None
        ):
            try:
                hdf_path = _resolve_geom_hdf_path(
                    geom_number,
                    hecras_dir=hecras_dir,
                    ras_object=ras_object,
                )
                from ..hdf.HdfBase import HdfBase

                target_crs = HdfBase.get_projection(hdf_path)
            except Exception as exc:
                reraise_required(exc)
                logger.debug(f"Could not read project CRS for flowline regions: {exc}")
            if target_crs is None:
                logger.warning(
                    "Flowline or trim geometries have a CRS, but the project CRS "
                    "could not be determined. Coordinates will be used as-is."
                )

        records = _coerce_geospatial_records(flowlines, target_crs=target_crs)
        if not records:
            raise ValueError("flowlines is empty.")

        cap_value = _buffer_style_value(cap_style, _BUFFER_CAP_STYLES, "cap_style")
        join_value = _buffer_style_value(join_style, _BUFFER_JOIN_STYLES, "join_style")
        trim_union = _prepare_trim_union(
            trim_geometries,
            target_crs=target_crs,
            trim_distance=trim_distance,
        )

        if trim_overlaps:
            from shapely.ops import unary_union
        else:
            unary_union = None

        created_polygons = []
        mappings: list[dict] = []
        source_ordinal = 0

        for record in records:
            source_index = record["index"]
            properties = record["properties"]
            line = _ensure_line_geometry(record["geometry"], source_index)
            if line.is_empty:
                continue

            source_ordinal += 1
            if simplify_tolerance is not None and simplify_tolerance > 0:
                line = line.simplify(
                    simplify_tolerance,
                    preserve_topology=preserve_topology,
                )
                if line.is_empty:
                    continue

            region_geom = line.buffer(
                buffer_width,
                cap_style=cap_value,
                join_style=join_value,
                mitre_limit=mitre_limit,
            )
            if trim_union is not None and not region_geom.is_empty:
                region_geom = region_geom.difference(trim_union)

            if trim_hook is not None and not region_geom.is_empty:
                source = {"index": source_index, "properties": properties}
                region_geom = trim_hook(region_geom, line, source)
                if region_geom is None:
                    continue

            if trim_overlaps and created_polygons and not region_geom.is_empty:
                region_geom = region_geom.difference(unary_union(created_polygons))

            polygons = [
                polygon for polygon in _iter_polygon_geometries(region_geom)
                if polygon.area >= min_area
            ]
            if not polygons:
                continue

            if name_column is not None:
                if name_column not in properties:
                    raise ValueError(f"name_column {name_column!r} not found.")
                raw_name = properties.get(name_column)
                base_name = str(raw_name).strip() if raw_name is not None else ""
                if not base_name:
                    base_name = f"{name_prefix}_{source_ordinal:03d}"
            else:
                base_name = f"{name_prefix}_{source_ordinal:03d}"

            part_count = len(polygons)
            for part_index, polygon in enumerate(polygons):
                if getattr(polygon, "interiors", None) and len(polygon.interiors):
                    logger.warning(
                        "Flowline refinement region trim produced an interior "
                        "hole for source %r; add_refinement_region() writes the "
                        "exterior ring only. Use a trim_hook that returns split "
                        "hole-free polygons if the hole must be preserved.",
                        source_index,
                    )
                region_name = (
                    base_name
                    if part_count == 1
                    else f"{base_name}_{part_index + 1}"
                )
                fid = GeomMesh.add_refinement_region(
                    geom_number,
                    polygon,
                    spacing_dx=spacing_dx,
                    spacing_dy=spacing_dy,
                    name=region_name,
                    hecras_dir=hecras_dir,
                    ras_object=ras_object,
                )
                created_polygons.append(polygon)
                mappings.append({
                    "fid": fid,
                    "name": _truncate_ras_name(region_name),
                    "source_index": source_index,
                    "part_index": part_index,
                    "spacing_dx": float(spacing_dx),
                    "spacing_dy": float(spacing_dy),
                    "buffer_width": float(buffer_width),
                    "area": float(polygon.area),
                })

        logger.info("Added %s flowline refinement regions", len(mappings))
        return mappings

    @staticmethod
    @log_call
    def compile_geometry(
        geom_number: Union[str, Number, Path],
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> Path:
        """
        Disabled compatibility shim for .g## text -> .g##.hdf generation.

        ras-commander cannot compile a plain-text geometry file into its
        compiled HDF representation without full HEC-RAS/Ras.exe behavior.
        RasMapperLib's CompleteGeometryCommand only completes existing HDF
        files; it is not a text geometry compiler.

        Args:
            geom_number: Geometry number ("01", 1) or path to .g## text file.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.

        Returns:
            Never returns successfully.

        Raises:
            FileNotFoundError: If geometry file cannot be resolved.
            RuntimeError: Always, because this path is unavailable.
        """
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)
        hdf_path = geom_text_path.with_suffix(geom_text_path.suffix + ".hdf")
        raise RuntimeError(
            _geometry_hdf_unavailable_message(
                geom_text_path,
                hdf_path,
                "not generated by ras-commander",
            )
        )

    @staticmethod
    @log_call
    def get_geometry_association(
        geom_number: Union[str, Number, Path],
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        resolve_paths: bool = True,
    ) -> dict:
        """
        Read terrain and classification associations from a geometry HDF.

        Args:
            geom_number: Geometry number, .g## text path, or .g##.hdf path.
                Text inputs require an existing current .g##.hdf.
            hecras_dir: Kept for API symmetry; no DLLs are loaded here.
            ras_object (RasPrj, optional): Optional RasPrj instance for geometry-number lookup.
            resolve_paths: If True, return absolute paths resolved relative to
                the geometry HDF. If False, return the raw HDF attribute text.

        Returns:
            Dict with keys ``terrain_hdf_path``, ``landcover_hdf_path``,
            ``infiltration_hdf_path``, ``sediment_soils_hdf_path``,
            ``percent_impervious_hdf_path``, matching ``*_layer_name`` keys,
            and ``si_units``.
        """
        hdf_path = _resolve_geom_hdf_path(
            geom_number,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )
        hdf_path = _safe_resolve_path(hdf_path)
        return _read_geometry_association(hdf_path, resolve_paths=resolve_paths)

    @staticmethod
    @log_call
    def set_geometry_association(
        geom_number: Union[str, Number, Path],
        terrain_hdf_path: Optional[Union[str, Path]] = None,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        infiltration_hdf_path: Optional[Union[str, Path]] = None,
        sediment_soils_hdf_path: Optional[Union[str, Path]] = None,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        validate: bool = True,
        percent_impervious_hdf_path: Optional[Union[str, Path]] = None,
    ) -> Path:
        """
        Associate terrain / classification layers to an existing geometry HDF.

        This wraps RasMapperLib's ``SetGeometryAssociationCommand`` and writes
        attributes under ``/Geometry`` in the compiled ``.g##.hdf``. It does
        not create or refresh a missing geometry HDF. The command runs in a
        separate Python process that loads the HDF5 runtime from the HEC-RAS
        ``bin64`` folder, so an HDF5 library already loaded by h5py in the
        calling process does not affect it.

        ``SetGeometryAssociationCommand`` has no % Impervious slot, so
        ``percent_impervious_hdf_path`` is set through RasMapperLib's
        ``RASGeometry.PercentImperviousLayer``, the property that holds RAS
        Mapper's % Impervious association. Its setter saves every
        ``/Geometry`` association; with ``validate=True`` the read-back
        confirms the supplied path and that omitted associations are
        unchanged.

        Args:
            geom_number: Geometry number, .g## text path, or .g##.hdf path.
                Text inputs require an existing current .g##.hdf.
            terrain_hdf_path: Terrain HDF to associate.
            landcover_hdf_path: Land-cover / Manning's n HDF.
            infiltration_hdf_path: Infiltration HDF.
            sediment_soils_hdf_path: Sediment bed-material soils HDF. This is
                the HEC-RAS ``SedimentSoilsFilename`` slot, not the hydrologic
                soils layer used to build infiltration data.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance for geometry-number lookup.
            validate: Re-read ``/Geometry`` attributes after execution and
                verify supplied paths were persisted.
            percent_impervious_hdf_path: Land-cover HDF whose
                ``Percent Impervious`` variable supplies per-cell impervious
                percentages. It may be the same file as
                ``landcover_hdf_path``. HEC-RAS writes the per-cell values to
                ``/Geometry/2D Flow Areas/<area>/Percent Impervious`` when
                property tables are next recomputed, for example with
                ``RasMap.recompute_property_tables()``.

        Returns:
            Path to the existing geometry HDF that was updated.

        Raises:
            ValueError: If no association paths are supplied.
            FileNotFoundError: If any supplied artifact is missing.
            RuntimeError: If the HDF is missing /Geometry, execution fails, or
                validation does not find the expected attributes.
        """
        supplied = {
            "terrain_hdf_path": terrain_hdf_path,
            "landcover_hdf_path": landcover_hdf_path,
            "infiltration_hdf_path": infiltration_hdf_path,
            "sediment_soils_hdf_path": sediment_soils_hdf_path,
            "percent_impervious_hdf_path": percent_impervious_hdf_path,
        }
        if all(path is None for path in supplied.values()):
            raise ValueError("Provide at least one geometry association path.")

        hdf_path = _resolve_geom_hdf_path(
            geom_number,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )
        hdf_path = _safe_resolve_path(hdf_path)
        _validate_geometry_hdf_path(hdf_path)

        resolved_paths = {}
        for key, path_value in supplied.items():
            if path_value is None:
                continue
            resolved_path = _safe_resolve_path(Path(path_value))
            if not resolved_path.exists():
                raise FileNotFoundError(
                    f"Association artifact not found for {key}: {resolved_path}"
                )
            resolved_paths[key] = resolved_path

        prior_association = _read_geometry_association(
            hdf_path,
            resolve_paths=False,
        )

        command_paths = {
            key: path
            for key, path in resolved_paths.items()
            if _GEOMETRY_ASSOCIATION_FIELDS[key]["command_property"]
        }
        geometry_paths = {
            key: path
            for key, path in resolved_paths.items()
            if key not in command_paths
        }
        if geometry_paths:
            # HEC-RAS prepares per-cell impervious values from the global
            # /Geometry extents. Check them before anything is written, so a
            # rejected request leaves every association unchanged.
            validate_geometry_extents_for_2d_classification(hdf_path)

        if command_paths:
            _run_geometry_association_command(
                hdf_path,
                {
                    _GEOMETRY_ASSOCIATION_FIELDS[key]["command_property"]: path
                    for key, path in command_paths.items()
                },
                hecras_dir,
            )
        if geometry_paths:
            _set_rasgeometry_associations(hdf_path, geometry_paths, hecras_dir)

        if validate:
            _validate_geometry_association(hdf_path, resolved_paths)
            _validate_omitted_geometry_associations(
                hdf_path,
                prior_association,
                set(resolved_paths),
            )

        logger.info(
            "Updated geometry associations on %s: %s",
            hdf_path.name,
            ", ".join(sorted(resolved_paths)),
        )
        return hdf_path

    @staticmethod
    @log_call
    def compute_property_tables(
        geom_number: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        force: bool = True,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> bool:
        """
        Compute 2D hydraulic property tables for a geometry.

        Triggers RAS Mapper's property table computation: face profiles,
        Manning's n assignment, face hydraulic tables, and cell properties.
        Requires a terrain layer associated with the geometry.

        Args:
            geom_number: Geometry number ("01", 1) or path to .g## text file.
            mesh_name: 2D flow area name. Auto-detected if only one exists.
            mesh_index: Index of the 2D flow area (default 0).
            force: Force recomputation even if tables are up-to-date.
            hecras_dir: Override HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.

        Returns:
            True if property tables were computed successfully.

        Raises:
            FileNotFoundError: If geometry file cannot be resolved.
            RuntimeError: If terrain is missing or computation fails.
        """
        geom_text_path = _resolve_geom_text_path(geom_number, ras_object)

        _load_dlls(hecras_dir)

        hdf_path = _ensure_hdf(
            geom_text_path,
            hecras_dir=hecras_dir,
            ras_object=ras_object,
        )

        association_diagnostic = landcover_association_diagnostic(hdf_path)
        if association_diagnostic:
            logger.warning(association_diagnostic)

        ns = _imports()
        geom = ns["RASGeometry"](str(hdf_path))
        d2fa = geom.D2FlowArea

        if d2fa.FeatureCount() == 0:
            raise RuntimeError(f"No 2D flow areas in {geom_text_path.name}")

        if mesh_name is not None:
            fid = d2fa.GetFeatureByName(mesh_name)
            if fid == -1:
                raise RuntimeError(
                    f"2D flow area '{mesh_name}' not found in "
                    f"{geom_text_path.name}"
                )
        else:
            fid = mesh_index
            mesh_name = d2fa.GetFeatureName(fid)

        terrain = geom.Terrain
        if terrain is None:
            raise RuntimeError(
                f"No terrain associated with {geom_text_path.name}. "
                f"Associate a terrain in RAS Mapper before computing "
                f"property tables."
            )

        if force:
            try:
                result = d2fa.CreatePropertyTables(fid, None, False, None)
            except TypeError:
                # HEC-RAS 6.0-6.2: no perTaskReporters parameter.
                result = d2fa.CreatePropertyTables(fid, None, False)
        else:
            result = d2fa.EnsurePropertyTables(False, True, False, None)

        if result:
            logger.info(
                f"Property tables computed for '{mesh_name}' "
                f"in {geom_text_path.name}"
            )
        else:
            logger.warning(
                f"Property table computation returned False for "
                f"'{mesh_name}' in {geom_text_path.name}"
            )

        return bool(result)

    @staticmethod
    @log_call
    def get_grid_anchor(
        geometry: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        ras_object: Optional[RasPrj] = None,
    ) -> GridAnchor:
        """Return the regular-grid lattice point of a compiled 2D flow area.

        RAS Mapper starts a 2D area's regular computation-point grid half a
        cell inside the area's bounding box: at ``(min x + dx/2, max y - dy/2)``
        of the stored perimeter, then one point every ``Spacing dx`` /
        ``Spacing dy``. This reads that point and the spacing from the
        compiled geometry HDF. Pass the result to
        ``GeomMesh.generate(grid_anchor=...)`` so a child or ensemble member
        cut from this area re-meshes on the same lattice.

        Read-only; nothing is loaded through .NET, so it runs on any
        platform with h5py.

        Args:
            geometry: Compiled geometry HDF path (``.g##.hdf``), geometry
                text path (``.hdf`` is appended), or geometry number.
            mesh_name: 2D flow area name (None = use ``mesh_index``).
            mesh_index: 0-based 2D-area index when ``mesh_name`` is None.
            ras_object (RasPrj, optional): RasPrj instance for
                geometry-number lookup; None uses the global project.

        Returns:
            GridAnchor in the geometry's CRS and horizontal units, with
            ``source`` naming the HDF file and area.

        Raises:
            FileNotFoundError: The geometry or its compiled HDF is missing.
            ValueError: The area is missing or has no positive spacing.
        """
        path = Path(geometry) if isinstance(geometry, (str, Path)) else None
        if path is None or path.suffix.lower() != ".hdf":
            path = Path(str(_resolve_geom_text_path(geometry, ras_object)) + ".hdf")
        if not path.is_file():
            raise FileNotFoundError(f"Compiled geometry HDF not found: {path}")
        return _grid_anchor_from_hdf(path, mesh_name=mesh_name, mesh_index=mesh_index)

    @staticmethod
    @log_call
    def write_computation_points(
        geom_number: Union[str, Number, Path],
        computation_points: Any,
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        ras_object=None,
    ) -> "MeshResult":
        """Write an explicit computation-point set into an owned geometry text.

        Points are an N-by-2 array of finite XY coordinates in the geometry's
        horizontal CRS and units. No coordinate transformation, interpolation,
        reseeding, snapping, deduplication or perimeter repair is performed.
        Coordinates use the existing native 16-character text serialization.
        Every point must be unique and strictly inside the selected 2D-area
        perimeter. UTF-8 and legacy CP1252 text retain their original encoding;
        undecodable text is refused before mutation. Unrelated record contents
        are preserved; line endings follow the repository's CRLF write policy.
        Validation completes before the text is changed.

        This supports cookie-cut children retaining a parent's physical cell
        centres. It mutates only the supplied geometry text, leaves its HDF
        untouched and requires no native DLL. The caller must subsequently
        compile and verify the mesh; writing points does not establish cell or
        face identity, property-table equality or hydraulic acceptance.

        Args:
            geom_number: Geometry number or path to the owned .g## text.
            computation_points: N-by-2 XY array, in geometry coordinates.
            mesh_name: Exact 2D flow-area name, or use mesh_index.
            mesh_index: Zero-based area index when mesh_name is omitted.
            ras_object: Optional isolated RasPrj for numeric geometry lookup.

        Returns:
            MeshResult with operation="computation_points", status="complete"
            and cell_count equal to the supplied point count on success. Invalid
            inputs return status="error" without changing text. No model files
            other than the explicit geometry text and a preserved numbered
            .bak backup are produced. Geometry replacement is atomic.
        """
        from .GeomStorage import GeomStorage
        from .GeomParser import GeomParser
        import tempfile

        geom_path = _resolve_geom_text_path(geom_number, ras_object)
        result = MeshResult(
            mesh_name=mesh_name or f"<index {mesh_index}>", status="error",
            geom_text_path=str(geom_path), operation="computation_points",
        )
        try:
            original = geom_path.read_bytes()
            try:
                text = original.decode("utf-8")
                encoding = "utf-8"
            except UnicodeDecodeError:
                # Strict decoding prevents replacement characters in active text.
                text = original.decode("cp1252")
                encoding = "cp1252"
            with tempfile.TemporaryDirectory(prefix=".ras-points-", dir=geom_path.parent) as scratch:
                staged = Path(scratch) / geom_path.name
                staged.write_bytes(text.encode("utf-8"))
                # Parse the reversible UTF-8 copy to retain legacy area names.
                areas = GeomStorage.get_storage_area_polygons(staged, exclude_2d=False)
                areas = areas[areas["is_2d"]] if "is_2d" in areas else areas
                if mesh_name is not None:
                    areas = areas[areas["Name"].eq(mesh_name)]
                elif mesh_index >= 0:
                    areas = areas.iloc[mesh_index:mesh_index + 1]
                else:
                    raise ValueError("mesh_index must be nonnegative")
                if len(areas) != 1:
                    raise ValueError("exactly one matching 2D flow area is required")
                area = areas.iloc[0]
                points = _validated_computation_points(computation_points, area.geometry)
                _patch_text_seeds(staged, points, mesh_name=str(area["Name"]))
                staged.write_bytes(staged.read_bytes().decode("utf-8").encode(encoding))
                GeomParser.create_backup(geom_path)
                staged.replace(geom_path)
            result.mesh_name = str(area["Name"])
            result.cell_count = len(points)
            result.status = "complete"
            return result
        except (ValueError, TypeError, KeyError, OSError) as exc:
            result.error_message = f"{type(exc).__name__}: {exc}"
            logger.error("[%s] write_computation_points failed: %s", result.mesh_name, exc)
            return result

    @staticmethod
    @log_call
    def plan_computation_point_repair(
        geom_number: str | Number | Path,
        computation_points: Any,
        mesh_name: str | None = None,
        mesh_index: int = 0,
        hecras_dir: str | Path | None = None,
        ras_object=None,
        *,
        max_parent_seed_loss_fraction: float = 0.001,
        max_area_loss_fraction: float = 0.001,
        allow_extended_connection_support: bool = False,
        seed_only: bool = False,
    ) -> ComputationPointRepairPlan:
        """Preview bounded native repair of supplied seeds without changing text.

        Coordinates retain the geometry's horizontal CRS/units. This ports the
        Salt Draw cookie authoring recipe: up to seven MaxFaces repairs at ratios
        0.0025/0.05/0.1, adding longest-face midpoint seeds rounded to three
        decimal places before moving them inside, with exact-equality
        deduplication afterwards. Six perimeter-connection repairs are allowed;
        MaxFaces is rechecked after each, sharing the seven-repair budget.
        Seeds excluded by the repaired perimeter are recorded and removed.
        Final previews must complete at all three ratios, including after native
        text serialization. No regular-grid generation or HDF mutation occurs.

        Args:
            geom_number: Owned geometry text path or project geometry number.
            computation_points: Nonempty N-by-2 finite, unique interior XY seeds.
            mesh_name: Exact 2D-area name, otherwise use mesh_index.
            mesh_index: Zero-based area index when mesh_name is omitted.
            hecras_dir: Native installation; must match the selected project.
            ras_object: Explicit isolated project. None requires geometry text
                and hecras_dir paths; the global project is never selected.
            max_parent_seed_loss_fraction: Maximum excluded supplied seed share,
                between zero and one; default 0.001 (0.1 percent).
            max_area_loss_fraction: Maximum original perimeter area excluded by
                repair, between zero and one; default 0.001 (0.1 percent).
            allow_extended_connection_support: Audit verified extended connection
                footprints as supported by GeomLateral.classify_connections.
            seed_only: Edit seeds only and validate at the area's own face-length
                ratio. The perimeter is never changed. MaxFaces repairs add midpoint
                seeds as in the default mode. A FacePerimeterConnectionError removes
                the supplied seeds that native ``BadIndexes`` names, within
                ``max_parent_seed_loss_fraction``. The repair fails when native
                reports none. The ratio is the area's ``2D Face Min Length Ratio``,
                or 0.05, the HEC-RAS default, when the text sets none.
                ``evidence["ratio_source"]`` records the source. Default False: the
                three-ratio ladder and perimeter repairs are unchanged.

        Returns:
            Identity-bound plan with original/final seeds, removed vertices,
            round diagnostics and native previews for review. The caller then
            applies it and separately compiles Geometry/Event Conditions.

        Raises:
            ValueError: Invalid points, area, spacing, or conflicting runtime.
            FileNotFoundError: Missing geometry or selected native runtime.
            RuntimeError: Native repair fails, exhausts its budget or input changes.
                Loss-limit errors also expose a repair_evidence dictionary with
                dropped seeds, area lost in squared model units and both limits.
        """
        from ._seed_repair import _plan

        return _plan(
            geom_number, computation_points, mesh_name, mesh_index, hecras_dir, ras_object,
            max_parent_seed_loss_fraction, max_area_loss_fraction, allow_extended_connection_support,
            seed_only=seed_only,
        )

    @staticmethod
    @log_call
    def apply_computation_point_repair(plan: ComputationPointRepairPlan) -> MeshSeedRepairResult:
        """Apply a reviewed supplied-seed plan to its owned text atomically.

        Args:
            plan: Unchanged plan from plan_computation_point_repair.

        Returns:
            Computation-point MeshResult containing repair/readback evidence.
            Only geometry text and a numbered backup are written. HDF files
            remain unchanged. Native compilation and hydraulic review follow.

        Raises:
            TypeError: The argument is not a repair plan.
            RuntimeError: Geometry changed since planning or readback differs.
            OSError: Backup or atomic replacement fails.
        """
        from ._seed_repair import _apply

        return _apply(plan)

    @staticmethod
    @log_call
    def validate_computation_point_repair(plan: ComputationPointRepairPlan) -> dict[str, Any]:
        """Read back applied text against the plan; no model mutation.

        Args:
            plan: Applied supplied-seed plan in the geometry's CRS/units.

        Returns:
            Text identity and seed count on success. This is not a compiled
            mesh or hydraulic-equivalence validation.

        Raises:
            TypeError: The argument is not a repair plan.
            RuntimeError: Current text differs from the reviewed replacement.
            OSError: The geometry cannot be read.
        """
        from ._seed_repair import _validate

        return _validate(plan)

    @staticmethod
    @log_call
    def generate_computation_points(
        geom_number: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        cell_size: Optional[float] = None,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object=None,
        repair_generated_points: bool = False,
        min_face_length_ratio: float = 0.05,
        evidence_callback: Optional[Callable[[str, Any], None]] = None,
    ) -> "MeshResult":
        """
        Generate initial 2D computation points for a 2D flow area directly from
        the authored .g## perimeter text — **no pre-existing compiled .g##.hdf
        required**.

        This is the greenfield bootstrap for a brand-new 2D flow area. It builds
        a RasMapperLib perimeter ``Polygon`` from the ``Storage Area Surface
        Line=`` block and runs ``PointGenerator.GeneratePoints`` (RASMapper's
        "Generate Computation Points on Regular Interval"), then writes the
        resulting cell centers into the ``Storage Area 2D Points=`` block of the
        .g## text. HEC-RAS builds the full Voronoi mesh from those points during
        geometry preprocessing (e.g. ``RasCmdr.compute_plan(force_geompre=True)``).

        Unlike :meth:`generate`, this does NOT load a compiled HDF and is
        therefore the path to use *before* any mesh exists. It is
        breakline-unaware (regular-interval grid clipped to the perimeter); use
        :meth:`generate` for breakline-aware regeneration once a compiled HDF
        exists.

        Args:
            geom_number: Geometry number ("01", 1) or path to .g## text file.
            mesh_name: Name of the 2D flow area (None -> use mesh_index).
            mesh_index: 0-based 2D-area index when mesh_name is None.
            cell_size: Regular-interval spacing in project units. When None, it
                is read from ``Storage Area Point Generation Data`` in the text.
            hecras_dir: Override HEC-RAS installation directory (for RasMapperLib).
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.
            repair_generated_points: Inspect native bootstrap topology and remove
                only recorded, index-matched seeds implicated by perimeter or
                fewer-than-three-face errors, with at most five repairs. The
                authored perimeter is never changed. Default preserves legacy
                point generation. Final Ras.exe compile and QA remain required.
            min_face_length_ratio: Dimensionless native preview setting; supply
                the persisted geometry setting when enabling repairs.
            evidence_callback: Observer receiving each bootstrap_seed_repair
                plan before any text mutation. Observer errors abort generation
                and are reported in the returned MeshResult error message.

        Returns:
            MeshResult with status, mesh_name, cell_count (= number of generated
            computation points), and geom_text_path. Points are written to the
            .g## text; the full mesh is produced by the subsequent HEC-RAS
            geometry preprocess. Successful bootstrap returns status="complete"
            and operation="computation_points" and is truthy. This means points
            were generated, not that a compiled mesh or hydraulically accepted
            model exists.
        """
        import numpy as np
        from .GeomStorage import GeomStorage

        _load_dlls(hecras_dir)
        ns = _imports()
        geom_path = _resolve_geom_text_path(geom_number, ras_object)

        result = MeshResult(
            mesh_name=mesh_name or f"<index {mesh_index}>",
            status="error",
            geom_text_path=str(geom_path),
            operation="computation_points",
        )

        try:
            # ── Read the 2D-area perimeter ring from the .g## text ──────────
            gdf = GeomStorage.get_storage_area_polygons(geom_path, exclude_2d=False)
            twod = gdf[gdf["is_2d"]] if "is_2d" in gdf.columns else gdf
            if mesh_name is not None:
                twod = twod[twod["Name"] == mesh_name]
            elif 0 <= mesh_index < len(twod):
                twod = twod.iloc[mesh_index:mesh_index + 1]
            if len(twod) == 0:
                result.error_message = (
                    f"No matching 2D flow area in {geom_path.name} "
                    f"(mesh_name={mesh_name!r}, mesh_index={mesh_index})"
                )
                return result
            row = twod.iloc[0]
            area = mesh_name or str(row["Name"])
            result.mesh_name = area
            poly = row.geometry
            if poly is None or not hasattr(poly, "exterior"):
                result.error_message = f"2D area '{area}' has no perimeter polygon"
                return result
            coords = list(poly.exterior.coords)

            # ── Resolve cell size (arg > text point-generation data) ───────
            if cell_size is None:
                cell_size = _read_cell_size_from_text(geom_path, mesh_name=area)
            if cell_size is None or float(cell_size) <= 0:
                result.error_message = (
                    "cell_size not provided and not found in 'Storage Area "
                    "Point Generation Data' of the geometry text"
                )
                return result
            cell_size = float(cell_size)

            # ── Build a RasMapperLib perimeter Polygon from the coords ─────
            from RasMapperLib import PointMs as _PointMs, Polygon as _Polygon  # type: ignore
            from RasMapperLib import PointM as _PointM  # type: ignore
            pts = _PointMs()
            for x, y in coords:
                pts.Add(_PointM(float(x), float(y)))
            perim = _Polygon(pts)

            # ── Generate computation points (float32-safe GeneratePoints) ──
            seeds = _generate_seeds_safe(perim, cell_size, ns)
            if repair_generated_points:
                from .GeomMeshRepair import GeomMeshRepair
                for repair_attempt in range(5):
                    preview = _compute_mesh(perim, seeds, None, min_face_length_ratio, ns)
                    repair = GeomMeshRepair.plan_native_seed_removal(preview, seeds)
                    indexes = {p["generated_point_index"] for p in repair["removed_points"]}
                    if not indexes:
                        break
                    repair["attempt"] = repair_attempt
                    if evidence_callback is not None:
                        evidence_callback("bootstrap_seed_repair", repair)
                    seeds, removed = _remove_seed_indexes(seeds, indexes, ns)
                    result.fixes_applied.append(f"Bootstrap:native-generated-seed-removal(-{removed}pts)")
            n_pts = int(seeds.Count)
            if n_pts <= 0:
                result.status = "exception"
                result.error_message = "PointGenerator returned no computation points"
                return result
            centers = np.empty((n_pts, 2), dtype=float)
            for i in range(n_pts):
                p = seeds.PointM(i)
                centers[i, 0] = float(p.X)
                centers[i, 1] = float(p.Y)

            # ── Write points into the .g## text (sole persistent output) ───
            _patch_text_seeds(geom_path, centers, mesh_name=area)

            result.status = "complete"
            result.cell_count = n_pts
            logger.info(
                f"Generated {n_pts} computation points for 2D area '{area}' "
                f"(cell_size={cell_size:g}) in {geom_path.name}; run HEC-RAS "
                f"geometry preprocessing to build the mesh."
            )
            return result
        except Exception as exc:  # noqa: BLE001
            result.status = "exception"
            result.error_message = f"{type(exc).__name__}: {exc}"
            logger.error(
                f"[{result.mesh_name}] generate_computation_points failed: {exc}"
            )
            return result

    @staticmethod
    @log_call
    def generate(
        geom_number: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        mesh_index: int = 0,
        cell_size: Optional[float] = None,
        bl_spacing: Optional[float] = None,
        near_repeats: Optional[int] = None,
        protection_radius: Optional[int] = None,
        min_face_length_ratio: float = 0.05,
        max_iterations: int = 8,
        hecras_dir: Optional[Union[str, Path]] = None,
        bl_spacing_near: Optional[float] = None,
        bl_spacing_far: Optional[float] = None,
        ras_object=None,
        recompile_via_rasexe: bool = False,
        _require_current_hdf: bool = True,
        refinement_region_constraints: bool = False,
        strict_refinement_containment: bool = False,
        robustness_screening: bool = False,
        require_complete_products: bool = False,
        grid_anchor: Optional[Union[GridAnchor, Tuple[float, float]]] = None,
        allow_boundary_connections: bool = False,
        max_midpoint_attempts: int = 5,
        premesh_policy: str = "strict",
        preprocess_timeout: Optional[float] = None,
        native_seed_removal_budget: int = 0,
    ) -> MeshResult:
        """
        Generate or regenerate a 2D mesh headlessly via text-first workflow.

        The .g01 text file is the sole persistent output. The HDF is used only
        as an existing temporary workspace for .NET geometry loading and cell
        center extraction. ras-commander does not generate .g##.hdf from text.

        Workflow:
            1. Validate an existing content-current compiled .g##.hdf
               workspace, optionally refreshing it through HEC-RAS/Ras.exe.
               If the selected area has no computation points and refresh is
               enabled, bootstrap regular-interval points from the authored
               perimeter first. Native recompilation still checks full products.
            2. Read per-breakline spacing from .g01 text (preserve existing)
            3. Sync text spacing -> HDF (RegenerateMeshPoints reads HDF)
            4. Load .NET geometry -> perimeter, breaklines
            5. Generate seeds: RegenerateMeshPoints (primary) or GeneratePoints
            6. Fix loop (matches TryAutoFix tier ordering):
               - Tier 0: Diagnose short perimeter segments while preserving
                 the exact authored perimeter
               - Tier 1: DuplicatePoints -> remove duplicate seed points
               - Tier 2: MaxFaces -> add midpoint seeds (before ratio escalation)
               - Tier 3: Perimeter errors -> remove bad vertices
               - Tier 4: Escalate MinFaceLengthRatio [0.05 -> 0.25]
               - Tier 5: Douglas-Peucker perimeter simplification (last resort)
            7. Extract cell centers via geom.Save() + h5py read
            8. Write cell centers to .g01 text - sole persistent output

        Args:
            geom_number: Geometry number ("01", 1) or path to .g## text file.
            mesh_name: Name of 2D flow area (None = use mesh_index).
            mesh_index: 0-based index if mesh_name not provided.
            cell_size: Base grid spacing in project units.  When ``None``
                (default), the value is read from geometry text
                ``Storage Area Point Generation Data`` first, then from the
                compiled HDF (``Spacing dx``) only as a fallback.  This avoids
                trusting byte-copied stale HDF metadata after geometry clones.
            bl_spacing: Legacy alias that applies the same positive value to both
                near and far breakline spacing when explicit values are omitted.
            near_repeats: Number of offset seed rows on each side of breaklines.
                None preserves existing values from the .g01 text.
            protection_radius: Enable 1-cell protection radius (0 or 1).
                None preserves existing values from the .g01 text.
            min_face_length_ratio: Positive, finite initial face-length ratio.
                The first attempt uses this value exactly; ratio escalation uses
                larger values from 0.05, 0.10, 0.15 and 0.25. Before HEC-RAS
                6.6, the mesh constructor does not accept a ratio. On success the used
                ratio is written to geometry text and the Mapper workspace.
                Native geometry preprocessing remains the validation step.
            max_iterations: Maximum fix-and-retry attempts.
            max_midpoint_attempts: Nonnegative integer limit on successful
                midpoint insertion rounds across the repair loop (default 5).
                Zero skips midpoint repair. No-point rounds can escalate the
                ratio immediately. The overall max_iterations limit still applies.
            preprocess_timeout: Optional time limit in seconds for each native
                geometry preprocessing invocation, including the initial
                refresh and each perimeter-repair refresh. ``None`` (default)
                sets no time limit: preprocessing waits until HEC-RAS exits or
                reports an error, because valid preprocessing of large meshes
                can take hours. A positive number is passed to
                ``GeomPreprocessor.run_geometry_preprocessor`` as ``max_wait``.
                It is not an overall mesh-generation deadline and does not
                limit in-process mesh construction.
            hecras_dir: HEC-RAS installation whose RasMapperLib to load
                (6.0 or later). Defaults to the newest installed release
                found, regardless of the project's version.
            bl_spacing_near: Optional override for near spacing in project units.
                If omitted, existing per-breakline values in the .g01 text
                are preserved (read from geometry, not defaulted).
            bl_spacing_far: Optional override for far spacing in project units.
                If omitted, existing per-breakline values are preserved.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.
            recompile_via_rasexe: If True, refresh a missing or content-stale
                compiled geometry HDF through ``GeomPreprocessor``/Ras.exe.
                The geometry must be referenced by a plan in *ras_object*.
                An empty selected area is backed up and given initial regular
                computation points before native compilation and regeneration.
            require_complete_products: Forward strict completion to native
                recompilation and perimeter-repair preprocessing. Defaults False.
            refinement_region_constraints: If False (default), evaluate and
                repair the saved-point mesh with breakline/structure constraints.
                Regions still shape point generation. True retains the earlier
                RAS Mapper mesh with region-edge constraints. A cached Mapper
                mesh may differ from a fresh text-point compile.
            strict_refinement_containment: If True, retain the earlier one-cell
                inward margin for regions. False permits valid region extents
                across or outside the perimeter, as RAS Mapper does.
            allow_boundary_connections: If True, SA/2D connection centerlines
                authored on the perimeter pass the containment gate when they
                lie within one base cell of the 2D area (default False keeps
                the one-cell inward margin).
            premesh_policy: What to do with features that fail the pre-mesh
                containment gate after ``allow_boundary_connections`` is
                applied. ``"strict"`` (default) refuses the area. ``"warn"``
                logs every violation as a warning, records it in
                ``MeshResult.premesh_warnings`` and continues, leaving HEC-RAS
                to accept or reject the mesh during preprocessing. Use it for
                geometries HEC-RAS accepts with breaklines or structures near
                the perimeter, or with 1-point breaklines.
            robustness_screening: Opt-in ras-commander optimization (default False).
                Screen requested/accepted ratios, 0.05 and 0.1 with saved-point,
                region-edge and unconstrained variants. Retain region seeds and
                structure constraints in production. Requires one 2D area and a
                ratio-aware native constructor (HEC-RAS 6.6+). Adds up to
                max_iterations repair rounds and 50% more seeds; failure prevents
                saving the screened mesh. Native preprocessing is still required.
                Diagnostics are returned in MeshResult.robustness_screening.
            grid_anchor: Optional lattice point for the regular (base) grid,
                as a :class:`GridAnchor` or an ``(x, y)`` pair in the
                geometry's CRS and units. RAS Mapper otherwise starts the grid
                half a cell inside the area's own bounding box, so a child cut
                from a parent gets an offset grid. With an anchor, the grid
                passes through the anchor's lattice (use
                :meth:`get_grid_anchor` on the parent geometry), and RAS
                Mapper still generates the refinement-region and breakline
                points on it. The anchor spacing must equal ``cell_size``.
                Requires RegenerateMeshPoints; there is no unanchored
                fallback. Evidence is returned in ``MeshResult.grid_anchor``.

            native_seed_removal_budget: Opt-in total seed-removal limit per area,
                from 0 (disabled) to 8192; booleans are rejected. For native
                FacePerimeterConnectionError or CellMinFaceError, remove only
                identity-verified generated seeds and retry without changing the
                perimeter, constraints or spacing. Stop on unverified candidates,
                exhausted budget or no remaining retry; do not fall back to
                perimeter repair for these errors. Individual cells can enlarge.
                Evidence is returned in MeshResult.native_seed_repairs; indexes
                refer to the input seed order of each recorded iteration.

        Returns:
            MeshResult with status, cell_count, face_count, fixes_applied, and
            the compiled geometry HDF path on success. ``perimeter_repairs``
            records each persisted automatic repair's reason, ordered-ring
            SHA-256 hashes, maximum vertex-to-opposite-boundary displacement
            (both directions, project length units), signed area change
            (squared project units), and backup path. Coordinates retain the
            project's CRS. A successful repair updates the text and HDF
            and retains a text backup. Supply an initialized project with
            a referencing plan.

        Raises:
            ValueError: The face-length ratio is not positive and finite,
                max_midpoint_attempts is negative, ``premesh_policy`` is not
                ``"strict"`` or ``"warn"``, ``preprocess_timeout`` is not
                ``None`` or a positive finite number of seconds (booleans
                excluded), or native_seed_removal_budget is not an integer
                from 0 to 8192. The timeout is checked before geometry changes
                or native loading.
            TypeError: max_midpoint_attempts is not an integer (booleans excluded),
                or ``grid_anchor`` is not a GridAnchor or ``(x, y)`` pair.
                (A grid anchor whose spacing differs from the cell size
                returns ``status="exception"`` with the reason.)
            RuntimeError: A perimeter repair handoff or subsequent mesh retry
                fails, chained to the original mesh repair reason. The
                geometry text and HDF are restored to their state before
                the first perimeter repair. If a file cannot be restored,
                the error identifies the retained backup. Retries share
                the ``max_iterations`` bound.
        """
        preprocess_timeout = validate_time_limit(preprocess_timeout, "preprocess_timeout")
        _check_premesh_policy(premesh_policy)
        if isinstance(max_midpoint_attempts, bool) or not isinstance(max_midpoint_attempts, int):
            raise TypeError("max_midpoint_attempts must be a nonnegative integer")
        if max_midpoint_attempts < 0:
            raise ValueError("max_midpoint_attempts must be nonnegative")
        if (
            isinstance(native_seed_removal_budget, bool)
            or not isinstance(native_seed_removal_budget, int)
            or not 0 <= native_seed_removal_budget <= 8192
        ):
            raise ValueError("native_seed_removal_budget must be an integer from 0 to 8192")

        geom_path = _resolve_geom_text_path(geom_number, ras_object)

        result = MeshResult(
            mesh_name=mesh_name or f"<index {mesh_index}>",
            status="error",
            geom_text_path=str(geom_path),
            max_midpoint_attempts=max_midpoint_attempts,
            premesh_policy=premesh_policy,
        )

        min_face_length_ratio = _normalize_positive_value(
            min_face_length_ratio, "min_face_length_ratio"
        )
        if not math.isfinite(min_face_length_ratio):
            raise ValueError("min_face_length_ratio must be finite")
        cell_size_provided = cell_size is not None
        if cell_size_provided:
            cell_size = _normalize_positive_value(cell_size, "cell_size")
        legacy_bl_spacing = _normalize_positive_value(
            bl_spacing, "bl_spacing", allow_none=True
        )
        bl_spacing_near = _normalize_positive_value(
            bl_spacing_near, "bl_spacing_near", allow_none=True
        )
        bl_spacing_far = _normalize_positive_value(
            bl_spacing_far, "bl_spacing_far", allow_none=True
        )


        if legacy_bl_spacing is not None:
            if bl_spacing_near is None:
                bl_spacing_near = legacy_bl_spacing
            if bl_spacing_far is None:
                bl_spacing_far = legacy_bl_spacing
        if grid_anchor is not None and not isinstance(grid_anchor, GridAnchor):
            # Type check now; spacing is checked once the cell size is known.
            _coerce_grid_anchor(grid_anchor, 1.0)

        repair_reason = None
        repair_backups: dict[Path, Path] = {}
        repair_started = False
        try:
            text_path = geom_path
            if recompile_via_rasexe and _bootstrap_empty_mesh_for_refresh(
                text_path, mesh_name=mesh_name, mesh_index=mesh_index,
                cell_size=cell_size, hecras_dir=hecras_dir, ras_object=ras_object,
            ):
                result.fixes_applied.append("Bootstrap:empty-area-computation-points")
                # Seed-count checks are normally relaxed during regeneration.
                # An empty-area bootstrap must still compile its new points.
                _recompile_geometry_hdf_via_rasexe(
                    text_path, text_path.with_suffix(text_path.suffix + ".hdf"),
                    ras_object=ras_object,
                    require_complete_products=require_complete_products,
                    preprocess_timeout=preprocess_timeout,
                )

            # ── Step 1: Validate existing compiled HDF workspace ─────
            # True .g## text -> .g##.hdf generation is a full HEC-RAS/Ras.exe
            # responsibility. This method only works against an existing
            # compiled geometry HDF.
            hdf_path = _ensure_hdf(
                text_path,
                hecras_dir=hecras_dir,
                require_current=_require_current_hdf,
                ras_object=ras_object,
                mesh_name=mesh_name,
                recompile_via_rasexe=recompile_via_rasexe,
                # Seed-count mismatch is expected here: this method replaces
                # computation points. Perimeter and breakline identity remain
                # mandatory content-current gates.
                ignore_seed_count=True,
                require_complete_products=require_complete_products,
                preprocess_timeout=preprocess_timeout,
            )

            # ── Step 1a: Auto-detect cell size from text if not provided ──
            if not cell_size_provided:
                cell_size = _read_cell_size_from_text(
                    text_path,
                    mesh_name=mesh_name,
                    mesh_index=mesh_index,
                )
                if cell_size is not None:
                    logger.debug(
                        f"Auto-detected cell size {cell_size} from geometry text"
                    )
                else:
                    cell_size = _read_cell_size_from_hdf(hdf_path, mesh_name)
                    logger.debug(
                        f"Auto-detected cell size {cell_size} from HDF Spacing dx"
                    )
            anchor = (
                _coerce_grid_anchor(grid_anchor, float(cell_size))
                if grid_anchor is not None
                else None
            )

            # ── Step 1b: Fail-closed mesh-feature containment gate ───
            # Breaklines and SA/2D structures retain the one-cell margin.
            # Refinement regions use native extent handling by default.
            # External boundary-condition lines are audited separately.
            domain_containment = _audit_domain_containment_hdf(
                hdf_path,
                mesh_name
                or list(_read_mesh_metadata_from_hdf(hdf_path))[mesh_index],
                float(cell_size),
                strict_refinement_containment=strict_refinement_containment,
                allow_boundary_connections=allow_boundary_connections,
                clip_breaklines=True,
            )
            result.domain_containment = domain_containment
            result.mesh_name = domain_containment.mesh_name
            mesh_name = domain_containment.mesh_name
            result.geom_hdf_path = str(hdf_path)
            if not _apply_premesh_policy(
                domain_containment, premesh_policy, result, "initial"
            ):
                preview = ", ".join(
                    f"{item.feature_type}:{item.feature_name or item.feature_index}"
                    for item in domain_containment.violations[:5]
                )
                suffix = "..." if len(domain_containment.violations) > 5 else ""
                result.error_message = (
                    f"Pre-mesh domain containment failed for "
                    f"{len(domain_containment.violations)} feature(s): "
                    f"{preview}{suffix}"
                )
                return result

            # Native dependencies are loaded only after the read-only spatial
            # gate succeeds, so an invalid breakout cannot start meshing.
            _load_dlls(hecras_dir)
            ns = _imports()

            # Only modify .g01 text breakline properties if explicitly provided.
            # Otherwise the geometry's existing per-breakline values are
            # the source of truth — don't overwrite them with defaults.
            has_spacing = bl_spacing_near is not None or bl_spacing_far is not None
            has_bl_params = has_spacing or near_repeats is not None or protection_radius is not None
            if has_bl_params:
                _set_breakline_spacing_impl(
                    text_path,
                    bl_spacing_near if bl_spacing_near is not None else (cell_size if has_spacing else None),
                    bl_spacing_far if bl_spacing_far is not None else (cell_size if has_spacing else None),
                    near_repeats=near_repeats,
                    protection_radius=protection_radius,
                    all_breaklines=True,
                    _log_summary=False,
                )

            # ── Step 1c: Sync text → HDF ────────────────────────────────
            # RegenerateMeshPoints reads spacing from the HDF, not from
            # .g01 text. Sync current cell size and per-breakline values from
            # text into the existing HDF workspace.
            _sync_cell_size_to_hdf(hdf_path, cell_size, mesh_name=mesh_name)
            _sync_breakline_spacing_text_to_hdf(text_path, hdf_path)

            # ── Step 2: Load geometry from .NET (same as RASDecomp) ──────
            geom = ns["RASGeometry"](str(hdf_path))
            d2fa = geom.D2FlowArea

            # Resolve mesh name / index
            fid = mesh_index
            if mesh_name is not None:
                resolved_fid = d2fa.GetFeatureByName(mesh_name)
                if resolved_fid >= 0:
                    fid = resolved_fid
                else:
                    logger.debug(
                        f"GetFeatureByName('{mesh_name}') returned -1; "
                        f"using index={mesh_index}"
                    )
            else:
                try:
                    mesh_name = d2fa.GetFeatureName(fid)
                except Exception:
                    mesh_name = f"<index {fid}>"
            result.mesh_name = mesh_name

            # ── Step 3: Perimeter and breaklines from .NET ───────────────
            perim = d2fa.Geometry.MeshPerimeters.Polygon(fid)
            if perim is None or perim.Count == 0:
                result.error_message = "MeshPerimeters.Polygon returned None/empty"
                return result
            logger.debug(
                f"[{mesh_name}] {perim.Count}-point perimeter from .NET"
            )

            breaklines = _build_breaklines(
                d2fa, ns, refinement_region_constraints=refinement_region_constraints,
                perimeter=perim,
            )

            # ── Step 4: Generate seeds via .NET ──────────────────────────
            # Always try RegenerateMeshPoints first — it uses the correct
            # grid origin from the HDF regardless of whether breaklines exist.
            net_seeds_ok = False
            anchor_evidence: dict = {}
            # Pass anchor keywords only when anchoring, so callers that wrap
            # the seed generator with the original signature keep working.
            seed_kwargs = (
                {"grid_anchor": anchor, "evidence": anchor_evidence}
                if anchor is not None
                else {}
            )
            try:
                seeds_pm = _generate_seeds_via_net(
                    str(hdf_path), ns, fid=fid, **seed_kwargs
                )
                net_seeds_ok = True
                logger.debug(
                    f"[{mesh_name}] {seeds_pm.Count} seeds via "
                    f".NET RegenerateMeshPoints"
                )
            except _MeshRegenerationError as exc:
                # A known silent native failure must not become an unconstrained
                # lattice fallback that loses breakline/refinement enforcement.
                raise _MeshRegenerationError(
                    f"[{mesh_name}] Native point regeneration failed: {exc}"
                ) from exc
            except Exception as exc:
                if anchor is not None:
                    raise RuntimeError(
                        f"Anchored point generation failed: {exc}"
                    ) from exc
                logger.warning(
                    f"[{mesh_name}] RegenerateMeshPoints failed: {exc}"
                )
            if anchor is not None:
                result.grid_anchor = {**anchor_evidence, "repairs": []}
                result.fixes_applied.append("grid_anchor:lattice_phase_locked")

            if not net_seeds_ok:
                if robustness_screening:
                    raise RuntimeError(
                        "Robustness screening requires RegenerateMeshPoints; "
                        "fallback points do not preserve refinement-region generation"
                    )
                seeds_pm = _generate_seeds_safe(perim, cell_size, ns)
                logger.debug(
                    f"[{mesh_name}] {seeds_pm.Count} seeds via "
                    f"PointGenerator.GeneratePoints"
                )

            if net_seeds_ok:
                # Native region generation can retain points beyond a smaller
                # area when the source region extends far outside it. Such
                # points cannot be serialized for a valid text-point compile.
                outside = _seed_indexes_outside_perimeter(
                    seeds_pm, perim, strictly_inside=True
                )
                if outside:
                    seeds_pm, removed = _remove_seed_indexes(seeds_pm, outside, ns)
                    result.fixes_applied.append(f"removed_{removed}_outside_or_boundary_seeds")
                if seeds_pm.Count == 0:
                    result.error_message = "Point generation produced no points inside the 2D perimeter"
                    return result

            # ── Fix loop setup (same tier structure as RASDecomp) ────────
            ratios = [min_face_length_ratio] + [
                r for r in _RATIO_LADDER if r > min_face_length_ratio
            ]
            if not _meshfv2d_takes_min_face_ratio(ns):
                # Before HEC-RAS 6.6 MeshFV2D has no minFaceLengthRatio, so
                # ratio escalation cannot change the mesh.
                ratios = ratios[:1]

            current_perim = perim
            current_seeds_pm = seeds_pm

            def apply_perimeter_repair(candidate, reason):
                nonlocal geom, d2fa, fid, breaklines, current_perim, current_seeds_pm
                nonlocal repair_reason, repair_started
                if repair_reason is None:
                    repair_reason = RuntimeError(reason)
                # The loop counts mesh attempts, including the post-repair retry.
                if result.iterations >= max_iterations:
                    raise RuntimeError(
                        f"Max iterations ({max_iterations}) reached before repair retry"
                    )
                if not repair_started:
                    # Keep the first pair across all repair attempts. The
                    # handoff can fail before it returns its own backup path.
                    token = uuid4().hex
                    for path in (text_path, hdf_path):
                        backup = path.with_name(f".{path.name}.perimeter-{token}.bak")
                        repair_backups[path] = backup
                        shutil.copy2(path, backup)
                    repair_started = True
                evidence = _reseed_after_perimeter_fix(
                    text_path,
                    hdf_path,
                    candidate,
                    cell_size,
                    mesh_name,
                    hecras_dir,
                    ras_object=ras_object,
                    require_complete_products=require_complete_products,
                    preprocess_timeout=preprocess_timeout,
                )
                evidence["reason"] = reason
                result.perimeter_repairs.append(evidence)
                containment = _audit_domain_containment_hdf(
                    hdf_path, mesh_name, float(cell_size),
                    strict_refinement_containment=strict_refinement_containment,
                    allow_boundary_connections=allow_boundary_connections,
                    clip_breaklines=True,
                )
                result.domain_containment = containment
                if not _apply_premesh_policy(
                    containment, premesh_policy, result, "after_perimeter_repair"
                ):
                    raise RuntimeError("Repaired perimeter failed mesh-feature containment")
                # Every object loaded from the old HDF must be replaced before
                # computing or saving another mesh; candidate-only retries are stale.
                geom = ns["RASGeometry"](str(hdf_path))
                d2fa = geom.D2FlowArea
                fid = d2fa.GetFeatureByName(mesh_name)
                if fid < 0:
                    raise RuntimeError(f"Recompiled HDF is missing 2D flow area '{mesh_name}'")
                current_perim = d2fa.Geometry.MeshPerimeters.Polygon(fid)
                if current_perim is None or current_perim.Count < 3:
                    raise RuntimeError("Recompiled HDF has an empty repaired perimeter")
                breaklines = _build_breaklines(
                    d2fa, ns, refinement_region_constraints=refinement_region_constraints,
                    perimeter=current_perim,
                )
                repair_evidence: dict = {}
                current_seeds_pm = _generate_seeds_via_net(
                    str(hdf_path), ns, fid=fid,
                    **(
                        {"grid_anchor": anchor, "evidence": repair_evidence}
                        if anchor is not None
                        else {}
                    ),
                )
                if anchor is not None:
                    result.grid_anchor["repairs"].append(repair_evidence)
                outside = _seed_indexes_outside_perimeter(
                    current_seeds_pm, current_perim, strictly_inside=True
                )
                if outside:
                    current_seeds_pm, removed = _remove_seed_indexes(
                        current_seeds_pm, outside, ns
                    )
                    result.fixes_applied.append(f"removed_{removed}_outside_or_boundary_seeds")
                if current_seeds_pm.Count == 0:
                    raise RuntimeError("Repaired area has no computation points inside its perimeter")

            # Tier 0: Pre-simplify short perimeter segments
            pre_n = current_perim.Count
            repaired_perim = _remove_short_perimeter_segments(
                current_perim, cell_size * min_face_length_ratio, ns
            )
            post_n = repaired_perim.Count
            if post_n < pre_n:
                # A repaired in-memory perimeter would diverge from both the
                # authored text and the HDF collection. Try the exact authored
                # perimeter first; if HEC-RAS rejects it, report the need for a
                # separately compiled geometry edit instead of silently
                # changing the domain boundary.
                logger.warning(
                    f"[{mesh_name}] Exact perimeter contains {pre_n - post_n} "
                    "short segment(s); preserving the authored perimeter"
                )

            ratio_idx = 0
            tier4_count = 0
            midpoint_attempts = 0
            duplicate_tolerances = [
                max(cell_size * 1e-8, 1e-6),
                max(cell_size * 1e-6, 1e-4),
                max(cell_size * 1e-5, 1e-3),
                max(cell_size * 1e-4, 1e-2),
            ]
            duplicate_tolerance_idx = 0
            MeshStatus = ns["MeshStatus"]
            complete_val = int(MeshStatus.Complete)
            max_faces_val = int(MeshStatus.MaxFacesPerCellExceeded)
            face_perim_val = int(MeshStatus.FacePerimeterConnectionError)
            perim_poly_val = int(MeshStatus.PerimeterPolygonError)
            try:
                duplicate_points_val = int(MeshStatus.DuplicatePoints)
            except AttributeError:
                duplicate_points_val = None
            try:
                points_outside_val = int(MeshStatus.PointsOutsidePerimeter)
            except AttributeError:
                points_outside_val = None

            native_seed_removals = 0
            for iteration in range(max_iterations):
                ratio = ratios[min(ratio_idx, len(ratios) - 1)]
                logger.debug(
                    f"[{mesh_name}] Iteration {iteration + 1}: "
                    f"{current_seeds_pm.Count} seeds, ratio={ratio:g}"
                )

                mesh = _compute_mesh(
                    current_perim, current_seeds_pm, breaklines, ratio, ns
                )
                state_val = int(mesh.MeshCompletionState)
                state_name = str(mesh.MeshCompletionState)
                result.iterations = iteration + 1

                logger.debug(
                    f"[{mesh_name}] Iteration {iteration + 1} result: "
                    f"{state_name} "
                    f"({_safe_non_virtual_cell_count(mesh) or 'unknown'} cells)"
                )

                if state_val == complete_val:
                    if robustness_screening:
                        mesh = _screen_mesh_robustness(
                            current_perim, current_seeds_pm, d2fa, ratio,
                            min_face_length_ratio, ns, max_iterations,
                            refinement_region_constraints, _screening_inset(hdf_path),
                            result.robustness_screening,
                        )
                    # ── Success: extract cell centers → patch .g01 text ──
                    # The .g01 text is the sole deliverable. HEC-RAS
                    # preprocessing reads "Storage Area 2D Points= N"
                    # and regenerates the mesh from those XY seeds,
                    # overriding any HDF content.
                    #
                    # geom.Save() is used only to bulk-write cell centers
                    # to HDF so we can read them back via h5py (fast).
                    # The HDF is a temporary workspace created by
                    # HEC-RAS/Ras.exe, not a deliverable generated here.

                    import numpy as _np
                    _nv = _safe_non_virtual_cell_count(mesh)
                    if _nv is None:
                        result.status = "error"
                        result.mesh_state = state_name
                        result.error_message = (
                            "Mesh reported Complete but RasMapper did not expose "
                            "NonVirtualCellCount."
                        )
                        if repair_reason is not None:
                            raise RuntimeError(result.error_message)
                        return result

                    # Fast path: geom.Save() → h5py bulk read
                    # Use the same face-collapse tolerance in the saved geometry
                    # as in the mesh that the repair loop just evaluated.
                    from .GeomStorage import GeomStorage

                    settings = GeomStorage.get_2d_flow_area_settings(text_path)
                    selected = settings.loc[settings["name"] == mesh_name, "min_face_length_ratio"]
                    text_ratio = selected.iloc[0] if len(selected) else None
                    if text_ratio is None or not math.isfinite(float(text_ratio)):
                        text_ratio = 0.05
                    if not math.isclose(float(text_ratio), ratio, rel_tol=0, abs_tol=1e-8):
                        GeomStorage.set_2d_flow_area_settings(
                            text_path, mesh_name, min_face_length_ratio=ratio
                        )
                    if hasattr(d2fa, "SetMinFaceLengthRatio"):
                        d2fa.SetMinFaceLengthRatio(fid, float(ratio))
                    _new_seeds = None
                    _hdf_saved = False
                    try:
                        _save_mesh(geom, d2fa, fid, mesh, ns)
                        _hdf_saved = True
                        import h5py as _h5
                        with _h5.File(str(hdf_path), "r") as _hf:
                            _cc_path = (
                                f"Geometry/2D Flow Areas/{mesh_name}/"
                                f"Cells Center Coordinate"
                            )
                            _new_seeds = _hf[_cc_path][:_nv].astype(
                                _np.float64
                            )
                        logger.debug(
                            f"[{mesh_name}] Read {_nv} cell centers from HDF"
                        )
                    except Exception as _se:
                        logger.warning(
                            f"[{mesh_name}] geom.Save/h5py read failed: "
                            f"{_se}; falling back to .NET cell iteration"
                        )

                    # Slow path: iterate .NET mesh cells directly
                    if _new_seeds is None:
                        _new_seeds = _np.empty((_nv, 2), dtype=_np.float64)
                        for ci in range(_nv):
                            cell = mesh.Cell(ci)
                            _new_seeds[ci, 0] = float(cell.Point.X)
                            _new_seeds[ci, 1] = float(cell.Point.Y)
                        logger.debug(
                            f"[{mesh_name}] Extracted {_nv} cell centers "
                            f"via .NET iteration"
                        )

                    # Write to .g01 text — the only persistent output
                    _set_point_generation_data(text_path, float(cell_size), mesh_name=mesh_name)
                    _patch_text_seeds(text_path, _new_seeds, mesh_name=mesh_name)
                    if _hdf_saved:
                        # Keep the HDF seed mirror exactly equal to the new
                        # text seeds; Save() can leave the previous rows.
                        _replace_hdf_area_seeds(hdf_path, mesh_name, _new_seeds)

                    result.status = "complete"
                    result.mesh_state = state_name
                    result.cell_count = _nv
                    result.face_count = _safe_face_count(mesh) or 0
                    result.geom_hdf_path = str(hdf_path)
                    fixes_str = (
                        f", fixes: {result.fixes_applied}"
                        if result.fixes_applied else ""
                    )
                    logger.info(
                        f"[{mesh_name}] Mesh complete: "
                        f"{_nv} cells, {result.face_count} faces "
                        f"in {iteration + 1} iteration(s){fixes_str}"
                    )
                    return result

                # ── Try specific error fixes FIRST (matches TryAutoFix) ──

                # DuplicatePoints → remove duplicate seed coordinates at current ratio.
                if duplicate_points_val is not None and state_val == duplicate_points_val:
                    bad_indexes = _bad_seed_indexes(mesh, current_seeds_pm.Count)
                    if bad_indexes:
                        current_seeds_pm, n_removed = _remove_seed_indexes(
                            current_seeds_pm,
                            bad_indexes,
                            ns,
                        )
                        if n_removed > 0:
                            fix_msg = (
                                "DuplicatePoints:bad-index-removal"
                                f"(-{n_removed}pts)"
                            )
                            result.fixes_applied.append(fix_msg)
                            logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                            continue

                    n_removed = 0
                    while duplicate_tolerance_idx < len(duplicate_tolerances):
                        tolerance = duplicate_tolerances[duplicate_tolerance_idx]
                        duplicate_tolerance_idx += 1
                        current_seeds_pm, n_removed = _dedupe_seed_points(
                            current_seeds_pm,
                            ns,
                            tolerance=tolerance,
                        )
                        if n_removed > 0:
                            fix_msg = (
                                "DuplicatePoints:dedupe"
                                f"(-{n_removed}pts,tol={tolerance:g})"
                            )
                            result.fixes_applied.append(fix_msg)
                            logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                            break
                    if n_removed > 0:
                        continue
                    result.error_message = (
                        "Mesh reported DuplicatePoints, but no duplicate seed "
                        "coordinates were found within the configured tolerances."
                    )
                    break

                if native_seed_removal_budget and state_name in (
                    "FacePerimeterConnectionError", "CellMinFaceError"
                ):
                    from .GeomMeshRepair import GeomMeshRepair

                    def _refuse_seed_repair(message):
                        # Same contract as the other stop paths: after a
                        # persisted perimeter repair, a failed retry raises.
                        result.error_message = message
                        result.mesh_state = state_name
                        if repair_reason is not None:
                            raise RuntimeError(message)
                        return result

                    # Keep the failed mesh and its exact input seed order paired.
                    remaining = native_seed_removal_budget - native_seed_removals
                    reason = None
                    if result.iterations >= max_iterations:
                        reason = "no iteration remains to verify repaired seeds"
                    elif remaining <= 0:
                        reason = "cumulative seed-removal budget exhausted"
                    if reason is not None:
                        return _refuse_seed_repair(f"{state_name}: {reason}")
                    try:
                        repair = GeomMeshRepair.plan_native_seed_removal(
                            mesh, current_seeds_pm, max_removals=remaining
                        )
                    except Exception as exc:
                        return _refuse_seed_repair(f"{state_name}: seed-removal planning failed: {exc}")
                    indexes = {p["generated_point_index"] for p in repair["removed_points"]}
                    # The planner can omit an unverified candidate. This opt-in
                    # route requires the entire native candidate set to match.
                    try:
                        if state_name == "FacePerimeterConnectionError":
                            # Strict: an unreadable or out-of-range native
                            # index must fail verification, not be skipped.
                            expected = _bad_seed_indexes(
                                mesh, int(current_seeds_pm.Count), strict=True
                            )
                        else:
                            expected = {
                                i for i in range(int(mesh.NonVirtualCellCount))
                                if mesh.CellFacesCount(i) < 3
                            }
                        if indexes != expected:
                            raise ValueError("native candidates do not all match indexed seeds")
                    except Exception as exc:
                        return _refuse_seed_repair(f"{state_name}: unverified seed candidates: {exc}")
                    if not indexes:
                        return _refuse_seed_repair(f"{state_name}: no identity-verified seeds to remove")
                    before = int(current_seeds_pm.Count)
                    current_seeds_pm, removed = _remove_seed_indexes(
                        current_seeds_pm, indexes, ns
                    )
                    native_seed_removals += removed
                    repair.update({
                        "iteration": result.iterations,
                        "index_basis": "input_seed_order_for_iteration",
                        "seed_count_before": before,
                        "seed_count_after": int(current_seeds_pm.Count),
                        "cumulative_removed": native_seed_removals,
                        "remaining_budget": native_seed_removal_budget - native_seed_removals,
                    })
                    result.native_seed_repairs.append(repair)
                    fix_msg = f"{state_name}:native-seed-removal(-{removed}pts)"
                    result.fixes_applied.append(fix_msg)
                    logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                    continue

                # Remove only generated seed points that HEC-RAS identifies as
                # outside. Never respond by mutating the authored perimeter.
                if points_outside_val is not None and state_val == points_outside_val:
                    bad_indexes = _bad_seed_indexes(mesh, current_seeds_pm.Count)
                    if not bad_indexes:
                        bad_indexes = _seed_indexes_outside_perimeter(
                            current_seeds_pm,
                            current_perim,
                        )
                    if bad_indexes:
                        current_seeds_pm, n_removed = _remove_seed_indexes(
                            current_seeds_pm,
                            bad_indexes,
                            ns,
                        )
                        if n_removed > 0:
                            fix_msg = (
                                "PointsOutsidePerimeter:seed-removal"
                                f"(-{n_removed}pts)"
                            )
                            result.fixes_applied.append(fix_msg)
                            logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                            continue
                    result.error_message = (
                        "Mesh reported PointsOutsidePerimeter, but no outside "
                        "generated seed points could be identified."
                    )
                    break

                # MaxFaces → add midpoint seeds at current ratio
                if (
                    state_val == max_faces_val
                    and midpoint_attempts < max_midpoint_attempts
                ):
                    seeds_list = [
                        current_seeds_pm[i]
                        for i in range(current_seeds_pm.Count)
                    ]
                    midpoint_stats: dict = {}
                    new_list, n_added, _ = _autofix_max_faces(
                        mesh, seeds_list, ns, perimeter=current_perim,
                        stats=midpoint_stats,
                    )
                    if n_added > 0:
                        current_seeds_pm = _seeds_from_pointms_list(
                            new_list, ns
                        )
                        midpoint_attempts += 1
                        fix_msg = f"MaxFaces:midpoints(+{n_added}pts)"
                        result.fixes_applied.append(fix_msg)
                        logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                        if midpoint_stats.get("inset"):
                            # Departure from RASMapper's placement, kept visible.
                            inset_msg = (
                                f"MaxFaces:perimeter-inset({midpoint_stats['inset']})"
                            )
                            result.fixes_applied.append(inset_msg)
                            logger.debug(f"[{mesh_name}] Fix applied: {inset_msg}")
                        continue

                # Perimeter errors → remove bad vertices
                if state_val in (face_perim_val, perim_poly_val):
                    bad_indices = _autofix_perimeter(current_perim, ns)
                    if bad_indices:
                        if repair_reason is None:
                            repair_reason = RuntimeError(f"{state_name}: Perim:remove")
                        candidate = _remove_perimeter_points(
                            current_perim, bad_indices, ns
                        )
                        fix_msg = f"Perim:remove(-{len(bad_indices)}pts)"
                        result.fixes_applied.append(fix_msg)
                        logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                        apply_perimeter_repair(candidate, f"{state_name}: {fix_msg}")
                        continue

                # ── Ratio escalation (when specific fix didn't apply) ────
                if ratio_idx < len(ratios) - 1:
                    old_r = ratios[ratio_idx]
                    ratio_idx += 1
                    fix_msg = f"Ratio:{old_r:g}->{ratios[ratio_idx]:g}"
                    result.fixes_applied.append(fix_msg)
                    logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                    continue

                # ── Douglas-Peucker (last resort) ────────────────────────
                cs = cell_size or 200.0
                tol = cs * min(0.10 * (tier4_count + 1), 0.50)
                buf_mult = 3.0 + float(tier4_count)
                tier4_count += 1
                if repair_reason is None:
                    repair_reason = RuntimeError(f"{state_name}: DP(tol={tol:.1f})")
                error_pts = _find_error_locations(mesh, cs, ratio)
                if error_pts:
                    candidate = _localized_douglas_peucker(
                        current_perim, error_pts, cs, tol, ns, buf_mult
                    )
                    fix_msg = f"DP:local({len(error_pts)}zones)"
                    result.fixes_applied.append(fix_msg)
                    logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                else:
                    candidate = _douglas_peucker_polygon(
                        current_perim, tol, ns
                    )
                    fix_msg = f"DP:global(tol={tol:.1f})"
                    result.fixes_applied.append(fix_msg)
                    logger.debug(f"[{mesh_name}] Fix applied: {fix_msg}")
                # No-op simplifications still consume the existing bound,
                # but do not invoke Ras.exe or overwrite the perimeter.
                candidate_coords = [
                    (float(candidate.PointM(i).X), float(candidate.PointM(i).Y))
                    for i in range(candidate.Count)
                ]
                current_coords = [
                    (float(current_perim.PointM(i).X), float(current_perim.PointM(i).Y))
                    for i in range(current_perim.Count)
                ]
                if candidate_coords != current_coords:
                    apply_perimeter_repair(candidate, f"{state_name}: {fix_msg}")
            else:
                result.error_message = (
                    f"Max iterations ({max_iterations}) reached"
                )

            result.status = "error"
            result.mesh_state = state_name
            if repair_reason is not None:
                raise RuntimeError(
                    result.error_message or f"Mesh retry failed: {state_name}"
                )
            return result

        except Exception as exc:
            if repair_reason is not None:
                message = f"Mesh repair/retry failed after {repair_reason}: {exc}"
                if repair_started:
                    restore_errors = []
                    for path, backup in repair_backups.items():
                        try:
                            if path == hdf_path:
                                release_native_sessions(path)
                            os.replace(backup, path)
                        except Exception as restore_error:
                            restore_errors.append(
                                f"Could not restore {path} from {backup}: {restore_error}"
                            )
                    if restore_errors:
                        message = ". ".join([message, *restore_errors])
                raise RuntimeError(message) from repair_reason
            result.status = "exception"
            result.error_message = str(exc)
            logger.error(f"[{result.mesh_name}] Exception: {exc}")
            return result
        finally:
            if not repair_started or result.ok:
                for backup in repair_backups.values():
                    try:
                        backup.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        logger.warning("Could not remove %s: %s", backup, cleanup_error)

    @staticmethod
    @log_call
    def generate_all(
        geom_number: Union[str, Number, Path],
        cell_size: Optional[float] = None,
        bl_spacing: Optional[float] = None,
        bl_spacing_near: Optional[float] = None,
        bl_spacing_far: Optional[float] = None,
        near_repeats: Optional[int] = None,
        protection_radius: Optional[int] = None,
        min_face_length_ratio: float = 0.05,
        max_iterations: int = 8,
        hecras_dir: Optional[Union[str, Path]] = None,
        ras_object: Optional['RasPrj'] = None,
        recompile_via_rasexe: bool = False,
        refinement_region_constraints: bool = False,
        strict_refinement_containment: bool = False,
        robustness_screening: bool = False,
        require_complete_products: bool = False,
        allow_boundary_connections: bool = False,
        max_midpoint_attempts: int = 5,
        premesh_policy: str = "strict",
        preprocess_timeout: Optional[float] = None,
        native_seed_removal_budget: int = 0,
    ) -> List[MeshResult]:
        """Generate/repair all 2D mesh areas in a geometry file.

        Discovers every 2D flow area in the geometry and calls
        ``generate()`` for each one.

        Args:
            geom_number: Geometry number (e.g. ``"01"`` or ``1``),
                or a direct path to a ``.g##`` text file.
            cell_size: Default mesh cell size.  When ``None`` (default),
                each mesh area reads its spacing from geometry text first,
                then from the compiled HDF as a fallback.
            bl_spacing: Shorthand — sets both near and far breakline spacing.
            bl_spacing_near: Breakline near-spacing override.
            bl_spacing_far: Breakline far-spacing override.
            near_repeats: Number of offset seed rows along breaklines.
            protection_radius: Enable 1-cell protection radius (0 or 1).
            min_face_length_ratio: Minimum face-length ratio for mesh quality.
            native_seed_removal_budget: Opt-in total seed-removal limit per area,
                from 0 (disabled) to 8192; booleans are rejected. For native
                FacePerimeterConnectionError or CellMinFaceError, remove only
                identity-verified generated seeds and retry without changing the
                perimeter, constraints or spacing. Stop on unverified candidates,
                exhausted budget or no remaining retry; do not fall back to
                perimeter repair for these errors. Individual cells can enlarge.
                Evidence is returned in MeshResult.native_seed_repairs; indexes
                refer to the input seed order of each recorded iteration.
            max_iterations: Maximum fix-loop iterations per mesh area.
            preprocess_timeout: Optional time limit in seconds for each native
                preprocessing invocation, including the initial refresh and
                each area's repair refresh. ``None`` (default) sets no time
                limit. Not an overall deadline or a limit on in-process mesh
                construction.
            hecras_dir: Override path to the HEC-RAS installation directory.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project support.
            recompile_via_rasexe: If True, refresh a missing or content-stale
                compiled geometry HDF through ``GeomPreprocessor``/Ras.exe.
            require_complete_products: Forward strict completion to all native
                recompilation and mesh-repair calls. Defaults False.
            refinement_region_constraints: Include region edges in mesh
                constraints (RAS Mapper compatibility); defaults to False.
            strict_refinement_containment: Apply the old inward region margin;
                defaults to False.
            allow_boundary_connections: Forward the boundary-connection
                allowance described by generate(); defaults to False.
            premesh_policy: Forward the pre-mesh containment policy described
                by generate(): ``"strict"`` (default) or ``"warn"``.
            robustness_screening: Forward the opt-in screening described by
                generate(). Currently requires a single 2D flow area.
            max_midpoint_attempts: Forward the midpoint repair budget
                described by generate() to every 2D flow area (default 5).

        Returns:
            List of MeshResult, one per 2D flow area.

        Raises:
            ValueError: ``premesh_policy`` is not ``"strict"`` or ``"warn"``,
                ``preprocess_timeout`` is not ``None`` or a positive finite
                number of seconds (booleans excluded), or
                native_seed_removal_budget is not an integer from 0 to 8192
                (booleans excluded). Checked before native libraries load or
                the compiled geometry HDF is refreshed, and even when the
                geometry has no 2D flow areas.
        """
        preprocess_timeout = validate_time_limit(preprocess_timeout, "preprocess_timeout")
        _check_premesh_policy(premesh_policy)
        if (
            isinstance(native_seed_removal_budget, bool)
            or not isinstance(native_seed_removal_budget, int)
            or not 0 <= native_seed_removal_budget <= 8192
        ):
            raise ValueError("native_seed_removal_budget must be an integer from 0 to 8192")
        text_path = _resolve_geom_text_path(geom_number, ras_object=ras_object)
        _load_dlls(hecras_dir)
        ns = _imports()
        hdf_path = _ensure_hdf(
            text_path,
            hecras_dir=hecras_dir,
            require_current=True,
            ras_object=ras_object,
            recompile_via_rasexe=recompile_via_rasexe,
            # generate() replaces every area's computation points, so changed
            # seeds are expected here, as in generate().
            ignore_seed_count=True,
            require_complete_products=require_complete_products,
            preprocess_timeout=preprocess_timeout,
        )
        geom = ns["RASGeometry"](str(hdf_path))
        d2fa = geom.D2FlowArea
        count = d2fa.FeatureCount()
        results = []
        for i in range(count):
            name = d2fa.GetFeatureName(i)
            r = GeomMesh.generate(
                geom_number=text_path,
                mesh_name=name,
                cell_size=cell_size,
                bl_spacing=bl_spacing,
                bl_spacing_near=bl_spacing_near,
                bl_spacing_far=bl_spacing_far,
                near_repeats=near_repeats,
                protection_radius=protection_radius,
                min_face_length_ratio=min_face_length_ratio,
                max_iterations=max_iterations,
                native_seed_removal_budget=native_seed_removal_budget,
                hecras_dir=hecras_dir,
                ras_object=ras_object,
                recompile_via_rasexe=recompile_via_rasexe,
                refinement_region_constraints=refinement_region_constraints,
                strict_refinement_containment=strict_refinement_containment,
                allow_boundary_connections=allow_boundary_connections,
                max_midpoint_attempts=max_midpoint_attempts,
                premesh_policy=premesh_policy,
                robustness_screening=robustness_screening,
                _require_current_hdf=False,
                require_complete_products=require_complete_products,
                preprocess_timeout=preprocess_timeout,
            )
            results.append(r)
        return results

    @staticmethod
    @log_call
    def detect_bc_conflicts(
        geom_hdf_path: Union[str, Path],
        cell_size: float,
    ) -> List[BCConflict]:
        """
        Detect perimeter faces covered by 2+ BC lines.

        Reads the boundary condition lines HEC-RAS stores in
        ``Geometry/Boundary Condition Lines`` (``Attributes`` ``Name``,
        ``SA-2D`` and ``Type`` with ``Polyline Info``/``Parts``/``Points``)
        and, for each 2D flow area named in ``SA-2D``, its perimeter faces:
        faces whose ``Faces Cell Indexes`` include a ghost cell (an index at or
        above the area's ``Attributes`` ``Cell Count``), drawn from
        ``Faces FacePoint Indexes``, ``FacePoints Coordinate`` and
        ``Faces Perimeter Info``/``Values``. A face is reported when two or
        more of the area's BC lines lie within ``0.01 * cell_size`` of it.

        Args:
            geom_hdf_path: Path to a compiled .g##.hdf file (a plan HDF, which
                carries the same geometry, also works).
            cell_size: Mesh cell size for intersection buffer scaling.

        Returns:
            List of BCConflict (one per conflicting face), in 2D-area and face
            order. ``bc_names`` lists the BC lines in ``Attributes`` order.
            ``bc_types`` holds each line's geometry ``Type`` as stored
            (``External`` or ``Internal``): the geometry HDF does not record
            the hydraulic boundary type (Normal Depth, Flow Hydrograph, ...),
            which belongs to the unsteady flow file. ``normal_depth_bc`` is
            therefore filled only from a plan HDF, whose
            ``Event Conditions/Unsteady/Boundary Conditions/Normal Depths``
            entries name the 2D area and BC line; it is ``None`` for a
            geometry HDF. Areas without ``Cell Count`` or face tables (for
            example an uncompiled geometry) yield no conflicts.
        """
        import h5py
        from shapely.geometry import LineString as ShapelyLine

        conflicts = []
        buf = 0.01 * cell_size

        with h5py.File(str(geom_hdf_path), "r") as hf:
            if _BC_LINES_GROUP not in hf:
                return conflicts
            bcs_by_area = _read_bc_lines_by_area(hf)
            if not bcs_by_area:
                return conflicts
            normal_depth = _read_normal_depth_bc_lines(hf)
            for flow_area_name, area_group, cell_count in _iter_perimeter_face_areas(hf):
                bcs = [
                    bc for bc in bcs_by_area.get(flow_area_name, [])
                    if bc["geom"] is not None
                ]
                if len(bcs) < 2:
                    continue

                for face_id, face_line in _read_perimeter_face_lines(
                    area_group, cell_count, ShapelyLine
                ):
                    hitting = [bc for bc in bcs if face_line.distance(bc["geom"]) < buf]
                    if len(hitting) >= 2:
                        nd_bc = next(
                            (bc["name"] for bc in hitting
                             if (flow_area_name, bc["name"]) in normal_depth),
                            None,
                        )
                        conflicts.append(BCConflict(
                            face_id=face_id,
                            flow_area_name=flow_area_name,
                            bc_names=[bc["name"] for bc in hitting],
                            bc_types=[bc["type"] for bc in hitting],
                            normal_depth_bc=nd_bc,
                        ))

        return conflicts

    @staticmethod
    @log_call
    def fix_bc_conflicts(
        geom_hdf_path: Union[str, Path],
        cell_size: float,
        dry_run: bool = False,
    ) -> BCFixResult:
        """
        Detect and fix BC conflicts by trimming overlapping BC endpoints.

        .. warning::
            This method reads and writes only the old per-area
            ``Geometry/2D Flow Areas/<area>/BC Lines`` layout. HEC-RAS 6.x and
            7.x geometry HDFs store 2D boundary condition lines in
            ``Geometry/Boundary Condition Lines`` instead. When that table
            holds any BC line, this method raises ``NotImplementedError``
            before reading or writing anything, in dry-run mode too, rather
            than return a misleading empty ``BCFixResult``. Use
            :meth:`detect_bc_conflicts` to detect conflicts in HEC-RAS
            6.x/7.x geometry.

        Prefers trimming Normal Depth BCs (least sensitive to endpoint placement).
        Falls back to trimming the longer BC when no Normal Depth BC is involved.

        Trim is vertex-by-vertex from the endpoint nearest the conflicting face,
        stopping once the BC no longer intersects that face. If vertex-walking
        exhausts all vertices, interpolates a new endpoint.

        Args:
            geom_hdf_path: Path to compiled .g##.hdf file.
            cell_size: Mesh cell size for buffer scaling.
            dry_run: If True, detect only — do not modify HDF.

        Returns:
            BCFixResult with conflicts_found, conflicts_fixed, unresolvable.

        Raises:
            NotImplementedError: ``Geometry/Boundary Condition Lines`` holds
                one or more BC lines (the layout HEC-RAS writes). The file is
                left unchanged; use :meth:`detect_bc_conflicts` for detection.
        """
        import h5py
        from math import hypot
        from shapely.geometry import LineString as ShapelyLine, Point as ShapelyPoint

        import numpy as np

        cell_size = _normalize_positive_value(cell_size, "cell_size")
        geom_hdf_path = str(geom_hdf_path)
        area_results = []
        with h5py.File(geom_hdf_path, "r") as hf:
            global_count = _global_bc_line_count(hf)
            if global_count:
                raise NotImplementedError(
                    f"fix_bc_conflicts cannot repair {geom_hdf_path}: its "
                    f"{global_count} BC line(s) are stored in "
                    f"'{_BC_LINES_GROUP}', the layout HEC-RAS writes, and this "
                    "method only reads and writes per-area "
                    "'Geometry/2D Flow Areas/<area>/BC Lines' groups. No "
                    "conflict assessment or repair was performed and the file "
                    "is unchanged. Use GeomMesh.detect_bc_conflicts() to "
                    "detect conflicts in this layout."
                )
            for area_group in _iter_bc_flow_area_groups(hf):
                bcs = _read_bc_features(area_group, ShapelyLine)
                if not bcs:
                    continue
                face_segments = _read_bc_face_segments(area_group, ShapelyLine)
                if not face_segments:
                    continue
                area_results.append(
                    {
                        "flow_area_name": area_group.name.rsplit("/", 1)[-1],
                        "area_group_path": area_group.name,
                        "bcs": bcs,
                        "face_segments": face_segments,
                    }
                )

        if not area_results:
            return BCFixResult()

        buf = max(0.1, cell_size * 0.01)
        result = BCFixResult()
        for area_result in area_results:
            conflicts = []
            for fid, face_geom in area_result["face_segments"]:
                face_buf = face_geom.buffer(buf)
                hitting = [
                    (b["name"], b["type"])
                    for b in area_result["bcs"]
                    if b["geom"] is not None and face_buf.intersects(b["geom"])
                ]
                if len(hitting) >= 2:
                    nd_bc = next((n for n, t in hitting if "normal" in t.lower()), None)
                    conflicts.append(BCConflict(
                        face_id=fid,
                        flow_area_name=area_result["flow_area_name"],
                        bc_names=[n for n, _ in hitting],
                        bc_types=[t for _, t in hitting],
                        normal_depth_bc=nd_bc,
                    ))
            area_result["conflicts"] = conflicts
            result.conflicts_found += len(conflicts)

        if result.conflicts_found == 0 or dry_run:
            if dry_run:
                for area_result in area_results:
                    result.unresolvable.extend(area_result["conflicts"])
            return result

        for area_result in area_results:
            conflicts = area_result["conflicts"]
            if not conflicts:
                continue

            bc_coords = {
                b["name"]: list(b["geom"].coords) if b["geom"] else []
                for b in area_result["bcs"]
            }
            face_mids = {
                fid: ((g.coords[0][0] + g.coords[1][0]) / 2,
                      (g.coords[0][1] + g.coords[1][1]) / 2)
                for fid, g in area_result["face_segments"]
            }
            face_geoms = {fid: g for fid, g in area_result["face_segments"]}

            for conflict in conflicts:
                if conflict.normal_depth_bc is not None:
                    trim_name = conflict.normal_depth_bc
                else:
                    lengths = {}
                    for name in conflict.bc_names:
                        c = bc_coords.get(name, [])
                        if len(c) >= 2:
                            lengths[name] = ShapelyLine(c).length
                    if not lengths:
                        result.unresolvable.append(conflict)
                        continue
                    trim_name = max(lengths, key=lengths.get)

                coords = bc_coords.get(trim_name, [])
                if len(coords) < 2:
                    result.unresolvable.append(conflict)
                    continue

                face_geom = face_geoms[conflict.face_id]
                face_mid = face_mids[conflict.face_id]

                start_dist = hypot(coords[0][0] - face_mid[0], coords[0][1] - face_mid[1])
                end_dist = hypot(coords[-1][0] - face_mid[0], coords[-1][1] - face_mid[1])
                trim_from_start = start_dist <= end_dist

                trimmed = list(coords)
                trimmed_count = 0
                while len(trimmed) >= 2:
                    if face_geom.buffer(buf).intersects(ShapelyLine(trimmed)):
                        trimmed = trimmed[1:] if trim_from_start else trimmed[:-1]
                        trimmed_count += 1
                        continue
                    ep = trimmed[0] if trim_from_start else trimmed[-1]
                    ep_to_conflict = hypot(ep[0] - face_mid[0], ep[1] - face_mid[1])
                    nearest_other = min(
                        (hypot(ep[0] - mid[0], ep[1] - mid[1])
                         for fid, mid in face_mids.items() if fid != conflict.face_id),
                        default=float("inf"),
                    )
                    if ep_to_conflict <= nearest_other:
                        trimmed = trimmed[1:] if trim_from_start else trimmed[:-1]
                        trimmed_count += 1
                        continue
                    break

                if len(trimmed) < 2:
                    line_geom = ShapelyLine(coords)
                    face_mid_pt = ShapelyPoint(*face_mid)
                    proj = line_geom.project(face_mid_pt)
                    pullback = face_geom.length + buf * 2
                    if trim_from_start:
                        new_dist = proj + pullback
                        if new_dist >= line_geom.length:
                            result.unresolvable.append(conflict)
                            continue
                        new_pt = line_geom.interpolate(new_dist)
                        remaining = [c for c in coords
                                     if line_geom.project(ShapelyPoint(*c)) >= new_dist]
                        trimmed = [(new_pt.x, new_pt.y)] + remaining
                    else:
                        new_dist = proj - pullback
                        if new_dist <= 0:
                            result.unresolvable.append(conflict)
                            continue
                        new_pt = line_geom.interpolate(new_dist)
                        remaining = [c for c in coords
                                     if line_geom.project(ShapelyPoint(*c)) <= new_dist]
                        trimmed = remaining + [(new_pt.x, new_pt.y)]
                    if len(trimmed) < 2 or face_geom.buffer(buf).intersects(ShapelyLine(trimmed)):
                        result.unresolvable.append(conflict)
                        continue

                trimmed_line = ShapelyLine(trimmed)
                covers_other = any(
                    fid != conflict.face_id and g.buffer(buf).intersects(trimmed_line)
                    for fid, g in face_geoms.items()
                )
                if not covers_other:
                    result.unresolvable.append(conflict)
                    continue

                bc_coords[trim_name] = trimmed
                direction = "start" if trim_from_start else "end"
                result.trims.append(
                    (
                        f"{area_result['flow_area_name']}/{trim_name}",
                        f"trimmed {trimmed_count} pts from {direction}",
                    )
                )
                result.conflicts_fixed += 1

            area_result["bc_coords"] = bc_coords

        if result.conflicts_fixed == 0:
            return result

        with h5py.File(geom_hdf_path, "r+") as hf:
            for area_result in area_results:
                if "bc_coords" not in area_result:
                    continue
                for b in area_result["bcs"]:
                    bc_feature_path = f"{area_result['area_group_path']}/BC Lines/{b['name']}"
                    if bc_feature_path not in hf:
                        continue
                    bc_feature = hf[bc_feature_path]
                    if "Coordinates" in bc_feature:
                        del bc_feature["Coordinates"]
                    bc_feature.create_dataset(
                        "Coordinates",
                        data=np.array(area_result["bc_coords"].get(b["name"], []), dtype=np.float64),
                    )

        result.modified_hdf = True
        logger.info(
            f"BC conflicts fixed: {result.conflicts_fixed}/{result.conflicts_found} "
            f"(trims: {result.trims})"
        )
        return result

    @staticmethod
    @log_call
    def plan_cell_subset(
        source_geometry_hdf: Union[str, Path],
        geom_file: Union[str, Path],
        parent_cell_ids: Sequence[int],
        mesh_name: str,
        *,
        boundary_tolerance: float = 1e-6,
        ras_object=None,
    ) -> MeshCellSubsetPlan:
        """Plan an exact physical-cell subset without modifying either input.

        The source must be a fully processed geometry-only HDF. The target is
        an owned .g## text/HDF pair containing one named 2D area whose perimeter
        agrees with the selected cell union within boundary_tolerance, measured
        in source horizontal units. CRS definitions must agree. Holes, disjoint
        components, boundary pinch points, duplicate IDs and ghost IDs block;
        the selection is never repaired or expanded. No result HDF is read.
        An owned target stamped "HEC-RAS Results" by native completion is
        accepted only when its sole root group is Geometry. The source follows
        the same rule, so a parent compiled by Ras.exe can be cut; plan HDFs
        and files holding results are rejected.

        Args:
            source_geometry_hdf: Read-only parent geometry HDF, with native mesh tables.
            geom_file: Owned child geometry text path; its .hdf must already exist.
            parent_cell_ids: Explicit zero-based physical parent cell IDs.
            mesh_name: Exact source and child 2D area name.
            boundary_tolerance: Maximum perimeter distance in source horizontal units.
            ras_object: Optional isolated project; path inputs require no global project.

        Returns:
            Hash-bound plan with selected IDs and topology counts. This performs
            no native computation and produces no files or hydraulic acceptance.

        Raises:
            ValueError: The explicit selection, CRS or child perimeter is unsupported.
            RuntimeError: An input changes during planning.
        """
        from ._cell_subset import _plan_cell_subset

        return _plan_cell_subset(
            source_geometry_hdf,
            geom_file,
            parent_cell_ids,
            mesh_name,
            boundary_tolerance,
        )

    @staticmethod
    @log_call
    def apply_cell_subset(
        plan: MeshCellSubsetPlan,
        *,
        hecras_version: str = "6.6",
        hecras_dir: Optional[Union[str, Path]] = None,
        timeout: int = 1800,
        ras_object=None,
    ) -> MeshResult:
        """Write a planned topology into an owned child text/HDF pair.

        Retains physical parent centres, cell polygons and face coordinates in
        their original horizontal CRS and units. Reindexes faces and facepoints,
        creates one ghost per new boundary face, and checks reciprocal incidence
        after isolated native serialization. No parent results are copied and
        inherited hydraulic property tables are invalidated. Source bytes are
        never modified. Text points use the existing native fixed-width writer;
        its mesh timestamp is bound to the native serialized Data Date.

        Only HEC-RAS 6.4.1 and 6.6 are qualified; the native worker checks the
        selected Ras.exe file version. The native worker has a caller-selected timeout.
        Uses sibling staging, preserves two uniquely named .bak files and restores
        original bytes if either replacement fails. Requires exclusive access;
        exception rollback is not crash-atomic across the pair. A crash between
        replacements requires restoring both returned backups before retrying.

        Args:
            plan: Unchanged plan returned by plan_cell_subset.
            hecras_version: Installed engine version used for native serialization.
            hecras_dir: Explicit installed runtime folder. With ras_object, it
                must match the project's selected Ras.exe installation. Native
                file metadata must identify HEC-RAS 6.4.1 or 6.6; hashes are returned.
            timeout: Positive native serialization timeout in seconds, default 1800.
            ras_object: Optional isolated project forwarded to text point writing.

        Returns:
            MeshResult with operation="cell_subset". Its complete status means
            topology writing only. cell_subset records the plan, native counts,
            timestamp, invalidations and backup paths. Native geometry/property
            preprocessing, Event Conditions completion, final readback, review
            and hydraulic acceptance remain separate required caller phases.

        Raises:
            RuntimeError: Inputs change, native serialization fails, or incidence changes.
            ValueError: The runtime or planned geometry is unsupported.
        """
        if hecras_version not in ("6.6", "6.4.1"):
            raise ValueError(
                "Exact cell subset serialization is qualified only for HEC-RAS 6.4.1 and 6.6"
            )
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ValueError("timeout must be a positive integer number of seconds")
        from ._cell_subset import _apply_cell_subset

        return _apply_cell_subset(plan, hecras_version, hecras_dir, ras_object, timeout)

    @staticmethod
    @log_call
    def validate_cell_subset(
        plan: MeshCellSubsetPlan, *, ras_object=None
    ) -> dict[str, Any]:
        """Verify retained exact topology against a hash-bound geometry-only source.

        Args:
            plan: Original subset plan. The source bytes and physical IDs remain
                authoritative after native preprocessing changes the child HDF.
            ras_object: Optional project context; paths are bound by the plan.

        Returns:
            Read-only ras-mesh-cell-subset-validation/v1 evidence with source and
            child hashes, physical/ghost/face/vertex counts and topology_exact.
            Coordinates retain their source CRS/units. No files are written,
            native execution is launched, or hydraulic acceptance established.

        Raises:
            RuntimeError: Source identity, exact arrays, counts or reciprocity fail.
        """
        from ._cell_subset import _validate_cell_subset

        return _validate_cell_subset(plan)
