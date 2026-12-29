"""
A static class for handling mesh-related operations on HEC-RAS HDF files.

This class provides static methods to extract and analyze mesh data from HEC-RAS HDF files,
including mesh area names, mesh areas, cell polygons, cell points, cell faces, and
2D flow area attributes. No instantiation is required to use these methods.

All methods are designed to work with the mesh geometry data stored in
HEC-RAS HDF files, providing functionality to retrieve and process various aspects
of the 2D flow areas and their associated mesh structures.


List of Functions:
-----------------
get_mesh_area_names()
    Returns list of 2D mesh area names
get_mesh_areas()
    Returns 2D flow area perimeter polygons
get_mesh_cell_polygons()
    Returns 2D flow mesh cell polygons
diagnose_mesh_cell_polygons()
    Reports omitted, ambiguous, and boundary-only native cell IDs
get_mesh_cell_points()
    Returns 2D flow mesh cell center points
get_mesh_cell_areas()
    Returns stored 2D flow mesh cell surface areas
get_mesh_cell_faces()
    Returns 2D flow mesh cell faces
get_mesh_perimeter_faces()
    Returns complete native perimeter topology and BC ownership for one mesh
get_mesh_area_attributes()
    Returns geometry 2D flow area attributes
get_mesh_corner_elevations()
    Returns stored corner (face-point) ground elevations with provenance
get_mesh_face_property_tables()
    Returns Face Property Tables for each Face in all 2D Flow Areas
get_mesh_face_hydraulic_properties_at_stage()
    Interpolates 2D face area, wetted perimeter, Manning's n, radius, and conveyance
get_reference_line_internal_faces()
    Returns native reference-line internal face connectivity
get_mesh_cell_property_tables()
    Returns Cell Property Tables for each Cell in all 2D Flow Areas

Write API (Face Property Tables) — EXPERIMENTAL / NOT RECOMMENDED:
------------------------------------------------------------------
These methods are not recommended for production or any other
non-experimental use. They have been tested with HEC-RAS 7.0 April 2026
``*.p##.tmp.hdf`` artifacts in one Windows-preprocess/Linux-solve workflow.
HEC-RAS 7.0.1 June 2026 and 7.0.2 October 2026 are qualified for temporary-HDF
schema and write/readback only; their Linux solves after mutation are untested.
All other versions and workflows are untested. They require explicit
acknowledgement, create a full-file backup, validate the HDF role and schema,
and verify the write by reopening the file. Windows preprocessing overwrites
these edits.

write_linux_tmp_face_property_tables()
    Write complete face property tables to a guarded Linux ``.tmp.hdf``
extend_linux_tmp_face_property_tables()
    Extend guarded face tables to higher elevations
transform_linux_tmp_face_mannings_n()
    Transform the Manning's n column through a user function
sample_linux_tmp_face_mannings_n_from_landcover_curves()
    Apply an equal-class power mean from sampled land-cover curve classes
set_mesh_pinned_attribute()
    Set or clear the informational mesh ``Pinned`` attribute

The historical method names remain deprecated compatibility wrappers.

Spatial Filtering (Polygon Mask):
---------------------------------
get_face_ids_in_polygon()
    Filter mesh faces by polygon boundary (midpoint or any-vertex method)
get_face_ids_in_calibration_region()
    Filter mesh faces by named Manning's n calibration region from geometry HDF

Spatial Query Utilities:
-----------------------
find_nearest_face()
    Find the nearest mesh cell face to a given point
find_nearest_cell()
    Find the nearest mesh cell center to a given point
get_faces_along_profile_line()
    Get mesh cell faces that align with a profile line (for cross-sectional analysis)
combine_faces_to_linestring()
    Combine ordered faces into a single LineString

Each function is decorated with @standardize_input and @log_call for consistent
input handling and logging functionality.
"""
import re
import shutil
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from uuid import uuid4

import h5py
import numpy as np
import pandas as pd

from ..Decorators import log_call, standardize_input
from ..fast_hdf import backend_scope, read_attr, read_typed, reraise_required
from ..LoggingConfig import get_logger
from .HdfBase import HdfBase
from .HdfUtils import HdfUtils

# Type hints only - not imported at runtime
if TYPE_CHECKING:
    from geopandas import GeoDataFrame

logger = get_logger(__name__)


class _MeshLayoutError(ValueError):
    """Raised when a recognized mesh layout is structurally malformed."""


class MeshCellPolygonError(ValueError):
    """Raised when native mesh cells cannot be reconstructed unambiguously."""


def _decode_hdf_scalar(value: Any) -> Any:
    """Return a JSON/dataframe-friendly value from an HDF attribute scalar."""
    if isinstance(value, np.ndarray) and value.size == 1:
        value = value.reshape(-1)[0]
    if isinstance(value, (bytes, np.bytes_)):
        return value.decode("utf-8", errors="replace").rstrip("\x00")
    if isinstance(value, np.generic):
        return value.item()
    return value


def _integral_rows(values: np.ndarray, columns: int, label: str) -> np.ndarray:
    """Validate and normalize a numeric offset/count table."""
    array = np.asarray(values)
    if array.ndim != 2 or array.shape[1] < columns:
        raise _MeshLayoutError(f"{label} must be an Nx{columns} table")
    numeric = np.asarray(array[:, :columns], dtype=float)
    if not np.isfinite(numeric).all():
        raise _MeshLayoutError(f"{label} contains non-finite offsets or counts")
    if not np.equal(numeric, np.floor(numeric)).all():
        raise _MeshLayoutError(f"{label} offsets and counts must be integral")
    result = numeric.astype(np.int64)
    if (result < 0).any():
        raise _MeshLayoutError(f"{label} offsets and counts must be nonnegative")
    return result


def _packed_face_lines(endpoints, points, perimeter_info, perimeter_values):
    """Face polylines as packed buffers, exactly as the per-face loop builds them.

    Returns ``(coordinates, offsets)``: float64 ``(N, 2)`` coordinates and
    int64 offsets (one more than the face count), so face ``i`` is
    ``coordinates[offsets[i]:offsets[i + 1]]``: its start point, its
    ``Faces Perimeter Values`` rows when the count is positive, then its end
    point. Returns ``None`` for any layout where that is not provably what
    ``LineString`` per face gives (other column counts, unequal face tables,
    negative or out-of-range indices or spans, non-integer connectivity,
    nonfinite coordinates); the caller then runs the per-face loop, which
    keeps its own result or error for those layouts.
    """
    endpoints = np.asarray(endpoints)
    points = np.asarray(points)
    perimeter_info = np.asarray(perimeter_info)
    perimeter_values = np.asarray(perimeter_values)
    for table in (endpoints, perimeter_info):
        if table.ndim != 2 or table.shape[1] != 2 or table.dtype.kind not in "iu":
            return None
        if table.dtype.kind == "u" and table.size and table.max() > np.iinfo(np.int64).max:
            return None
    if len(endpoints) != len(perimeter_info):
        return None
    if points.ndim != 2 or points.shape[1] != 2 or points.dtype.kind != "f":
        return None
    endpoints = endpoints.astype(np.int64, copy=False)
    perimeter_info = perimeter_info.astype(np.int64, copy=False)
    if endpoints.size and (endpoints.min() < 0 or endpoints.max() >= len(points)):
        return None
    starts, counts = perimeter_info[:, 0], perimeter_info[:, 1]
    inner = np.where(counts > 0, counts, 0)
    curved = inner > 0
    if curved.any():
        if (perimeter_values.ndim != 2 or perimeter_values.shape[1] != 2
                or perimeter_values.dtype.kind != "f"):
            return None
        if (starts[curved] < 0).any() or (
                starts[curved] > len(perimeter_values) - inner[curved]).any():
            return None
    offsets = np.zeros(len(endpoints) + 1, dtype=np.int64)
    np.cumsum(inner + 2, out=offsets[1:])
    coordinates = np.empty((int(offsets[-1]), 2), dtype=np.float64)
    coordinates[offsets[:-1]] = points[endpoints[:, 0]]
    coordinates[offsets[1:] - 1] = points[endpoints[:, 1]]
    if curved.any():
        face = np.repeat(np.arange(len(endpoints)), inner)
        within = np.arange(len(face)) - np.repeat(np.cumsum(inner) - inner, inner)
        coordinates[offsets[face] + 1 + within] = perimeter_values[starts[face] + within]
    if not np.isfinite(coordinates).all():
        return None
    return coordinates, offsets


def _validate_nonoverlapping_ranges(
    ranges: List[Tuple[int, int]], total: int, label: str
) -> None:
    """Validate bounded, monotonic, non-overlapping half-open ranges."""
    previous_end = 0
    for index, (start, count) in enumerate(ranges):
        end = start + count
        if end > total:
            raise _MeshLayoutError(
                f"{label} row {index} range [{start}, {end}) exceeds {total}"
            )
        if index and start < previous_end:
            raise _MeshLayoutError(f"{label} ranges overlap or are not monotonic")
        previous_end = end


def _strict_collection_perimeters(group, mesh_area_names: List[str]):
    """Reconstruct validated collection-level 2D flow-area perimeters."""
    from shapely.geometry import MultiPolygon, Polygon

    required = ("Polygon Info", "Polygon Points")
    missing = [name for name in required if name not in group]
    if missing:
        raise KeyError(
            "collection-level perimeter datasets are missing: " + ", ".join(missing)
        )

    info = _integral_rows(read_typed(group["Polygon Info"]), 4, "Polygon Info")
    if len(info) != len(mesh_area_names):
        raise _MeshLayoutError(
            "Attributes and Polygon Info row counts differ "
            f"({len(mesh_area_names)} != {len(info)})"
        )

    points = np.asarray(read_typed(group["Polygon Points"]), dtype=float)
    if points.ndim != 2 or points.shape[1] < 2:
        raise _MeshLayoutError("Polygon Points must be an Nx2 coordinate table")
    points = points[:, :2]
    if not np.isfinite(points).all():
        raise _MeshLayoutError("Polygon Points contains non-finite coordinates")

    point_ranges = [(int(row[0]), int(row[1])) for row in info]
    _validate_nonoverlapping_ranges(point_ranges, len(points), "Polygon Info point")

    parts = None
    if "Polygon Parts" in group:
        parts = _integral_rows(read_typed(group["Polygon Parts"]), 2, "Polygon Parts")
    part_ranges = [(int(row[2]), int(row[3])) for row in info]
    if any(count for _, count in part_ranges):
        if parts is None:
            raise _MeshLayoutError("Polygon Info references missing Polygon Parts")
        _validate_nonoverlapping_ranges(part_ranges, len(parts), "Polygon Info part")

    geometries = []
    for mesh_index, mesh_name in enumerate(mesh_area_names):
        point_start, point_count, part_start, part_count = (
            int(value) for value in info[mesh_index]
        )
        if point_count < 4:
            raise _MeshLayoutError(
                f"2D flow area {mesh_name!r} has fewer than four perimeter points"
            )

        if part_count:
            raw_ranges = parts[part_start : part_start + part_count]
        else:
            raw_ranges = [(0, point_count)]
        try:
            local_ranges = HdfBase._feature_part_ranges(
                raw_ranges, point_start, point_count
            )
        except ValueError as exc:
            raise _MeshLayoutError(
                f"2D flow area {mesh_name!r} has invalid polygon parts: {exc}"
            ) from exc
        absolute_ranges = [
            (point_start + start, count) for start, count in local_ranges
        ]

        rings = []
        ring_polygons = []
        for start, count in absolute_ranges:
            ring = points[start : start + count]
            if count < 4 or len(np.unique(ring, axis=0)) < 3:
                raise _MeshLayoutError(
                    f"2D flow area {mesh_name!r} contains a degenerate polygon ring"
                )
            if not np.array_equal(ring[0], ring[-1]):
                raise _MeshLayoutError(
                    f"2D flow area {mesh_name!r} contains an unclosed polygon ring"
                )
            polygon = Polygon(ring)
            if polygon.is_empty or not polygon.is_valid or polygon.area <= 0:
                raise _MeshLayoutError(
                    f"2D flow area {mesh_name!r} contains an invalid polygon ring"
                )
            rings.append(ring)
            ring_polygons.append(polygon)

        parents: List[Optional[int]] = []
        for index, polygon in enumerate(ring_polygons):
            containers = [
                other
                for other, candidate in enumerate(ring_polygons)
                if other != index
                and candidate.area > polygon.area
                and candidate.contains(polygon.representative_point())
            ]
            parents.append(
                min(containers, key=lambda candidate: ring_polygons[candidate].area)
                if containers
                else None
            )

        depths = []
        for index in range(len(rings)):
            depth = 0
            parent = parents[index]
            seen = {index}
            while parent is not None:
                if parent in seen:
                    raise _MeshLayoutError(
                        f"2D flow area {mesh_name!r} has cyclic ring containment"
                    )
                seen.add(parent)
                depth += 1
                parent = parents[parent]
            depths.append(depth)

        polygons = []
        for index, ring in enumerate(rings):
            if depths[index] % 2:
                continue
            holes = [
                rings[child]
                for child, parent in enumerate(parents)
                if parent == index and depths[child] % 2
            ]
            polygon = Polygon(ring, holes)
            if polygon.is_empty or not polygon.is_valid or polygon.area <= 0:
                raise _MeshLayoutError(
                    f"2D flow area {mesh_name!r} has invalid multipart topology"
                )
            polygons.append(polygon)

        geometry = polygons[0] if len(polygons) == 1 else MultiPolygon(polygons)
        if geometry.is_empty or not geometry.is_valid:
            raise _MeshLayoutError(
                f"2D flow area {mesh_name!r} has invalid assembled perimeter topology"
            )
        geometries.append(geometry)

    return geometries


class HdfMesh:
    """
    A class for handling mesh-related operations on HEC-RAS HDF files.

    This class provides methods to extract and analyze mesh data from HEC-RAS HDF files,
    including mesh area names, mesh areas, cell polygons, cell points, cell faces, and
    2D flow area attributes.

    Methods in this class are designed to work with the mesh geometry data stored in
    HEC-RAS HDF files, providing functionality to retrieve and process various aspects
    of the 2D flow areas and their associated mesh structures.

    Note: This class relies on HdfBase and HdfUtils for some underlying operations.
    """

    @staticmethod
    @log_call
    @standardize_input(file_type="geom_hdf")
    def get_mesh_geometry_inventory(
        hdf_path: Union[str, Path],
        *,
        dataset_paths: Optional[Sequence[str]] = None,
        max_chunk_bytes: int = 8 * 1024 * 1024,
        ras_object=None,
    ) -> pd.DataFrame:
        """Inventory exact native 2D dataset identities without changing the HDF.

        Args:
            hdf_path: Geometry or child-result HDF path, or geometry number
                resolved by the input decorator with the explicit ras_object.
            dataset_paths: Exact previously inventoried paths to read. By default,
                inventory every dataset below ``Geometry/2D Flow Areas``. Supply
                the reference inventory's paths when results add property tables.
                Paths must be unique and remain below that native group.
            max_chunk_bytes: Maximum uncompressed bytes in a read slab; positive
                integer, default 8 MiB. An indivisible row exceeding it is rejected.
            ras_object: Explicit project context for geometry-number resolution.

        Returns:
            DataFrame with dataset_path, dtype, shape, bytes and sha256, ordered
            by dataset path. Dtype includes native descriptors and metadata;
            shape is a tuple. The digest covers fixed-width array bytes in C order,
            independent of HDF compression or storage chunk layout. Coordinates,
            units and CRS are not transformed. No file or artifact is written.

        Raises:
            ValueError: Empty/missing inventory, unsafe or linked paths, unsupported
                variable-width dtype, or invalid read budget.
            OSError: The HDF or a dataset cannot be read.

        Notes:
            Matching complete reference rows proves only those dataset identities.
            It does not compare HDF attributes, projections, boundary associations,
            additional result datasets, whole-file bytes or hydraulic acceptance.
            Callers must bind both HDF digests to fresh native execution receipts
            and validate the surrounding geometry, CRS and attachment contracts.
        """
        import hashlib
        import json

        if isinstance(max_chunk_bytes, bool) or not isinstance(max_chunk_bytes, int):
            raise ValueError("max_chunk_bytes must be a positive integer")
        if max_chunk_bytes <= 0:
            raise ValueError("max_chunk_bytes must be a positive integer")
        base = "Geometry/2D Flow Areas"
        rows = []
        with h5py.File(hdf_path, "r") as hdf:
            mesh_group = hdf
            for part in base.split("/"):
                if part not in mesh_group:
                    raise ValueError("native Geometry/2D Flow Areas group is absent")
                if not isinstance(mesh_group.get(part, getlink=True), h5py.HardLink):
                    raise ValueError("native mesh inventory contains a nonlocal group link")
                mesh_group = mesh_group[part]
                if not isinstance(mesh_group, h5py.Group):
                    raise ValueError("native Geometry/2D Flow Areas group is absent")
            paths = []

            def inspect_links(group, prefix, ancestors):
                address = h5py.h5o.get_info(group.id).addr
                if address in ancestors:
                    raise ValueError("native mesh inventory contains a cyclic group link")
                for name in sorted(group):
                    path = prefix + "/" + name
                    if not isinstance(group.get(name, getlink=True), h5py.HardLink):
                        raise ValueError("native mesh inventory contains a nonlocal link: " + path)
                    item = group[name]
                    if isinstance(item, h5py.Dataset):
                        paths.append(path)
                    elif isinstance(item, h5py.Group):
                        inspect_links(item, path, ancestors | {address})
                    else:
                        raise ValueError("unsupported native mesh object: " + path)

            inspect_links(mesh_group, base, set())
            if dataset_paths is not None:
                if isinstance(dataset_paths, (str, bytes)):
                    raise ValueError("dataset_paths must be a sequence of unique native paths")
                selected = list(dataset_paths)
                if any(not isinstance(p, str) for p in selected):
                    raise ValueError("dataset_paths must contain strings")
                if len(set(selected)) != len(selected):
                    raise ValueError("dataset_paths must contain unique native paths")
                if any(p not in paths for p in selected):
                    raise ValueError("requested native mesh dataset is missing or outside the group")
                paths = sorted(selected)
            if not paths:
                raise ValueError("native mesh dataset inventory is empty")
            for path in paths:
                dataset = hdf[path]
                if dataset.shape is None or dataset.dtype.hasobject:
                    raise ValueError("fixed-width native mesh dataset required: " + path)
                try:
                    dtype = json.dumps(
                        {"descr": dataset.dtype.descr, "metadata": dict(dataset.dtype.metadata or {})},
                        sort_keys=True, separators=(",", ":"),
                    )
                except (TypeError, ValueError) as error:
                    raise ValueError("unsupported native mesh dtype metadata: " + path) from error
                digest = hashlib.sha256()
                if dataset.ndim == 0:
                    if dataset.dtype.itemsize > max_chunk_bytes:
                        raise ValueError("native dataset scalar exceeds max_chunk_bytes: " + path)
                    digest.update(np.asarray(dataset[()], dtype=dataset.dtype).tobytes(order="C"))
                elif dataset.size:
                    row_bytes = dataset.dtype.itemsize * int(np.prod(dataset.shape[1:], dtype=object))
                    if row_bytes > max_chunk_bytes:
                        raise ValueError("native dataset row exceeds max_chunk_bytes: " + path)
                    slab_rows = max(1, max_chunk_bytes // max(1, row_bytes))
                    for start in range(0, dataset.shape[0], slab_rows):
                        digest.update(dataset[start:start + slab_rows].tobytes(order="C"))
                rows.append({
                    "dataset_path": path, "dtype": dtype, "shape": tuple(dataset.shape),
                    "bytes": int(dataset.size) * dataset.dtype.itemsize,
                    "sha256": digest.hexdigest(),
                })
        return pd.DataFrame(rows, columns=["dataset_path", "dtype", "shape", "bytes", "sha256"])

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_area_names(hdf_path: Path) -> List[str]:
        """
        Return a list of the 2D mesh area names from the RAS geometry.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        List[str]
            A list of the 2D mesh area names within the RAS geometry.
            Returns an empty list if no 2D areas exist or if there's an error.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Geometry/2D Flow Areas" not in hdf_file:
                    return list()
                return HdfMesh._mesh_area_names(hdf_file)
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading mesh area names from {hdf_path}: {str(e)}")
            return list()

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mesh_cell_areas(
        hdf_path: Path,
        include_ghost_cells: bool = False,
    ) -> pd.DataFrame:
        """
        Return the stored surface area of every 2D mesh cell.

        Reads ``Geometry/2D Flow Areas/<mesh>/Cells Surface Area`` in the same
        row order as :meth:`get_mesh_cell_points` and the ghost-free
        ``HdfResultsMesh`` cell results, so the rows align with result columns
        by ``(mesh_name, cell_id)``. Areas are in squared model length units.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry (or plan) HDF file.
        include_ghost_cells : bool, optional
            Keep the ghost cells HEC-RAS stores after the physical cells
            (default False).

        Returns
        -------
        pd.DataFrame
            Columns ``mesh_name`` (str), ``cell_id`` (int64), ``cell_area``
            (float64). Empty when the file has no 2D flow areas.

        Raises
        ------
        ValueError
            If a mesh has no ``Cells Surface Area`` dataset or fewer stored
            areas than physical cells.
        """
        columns = ["mesh_name", "cell_id", "cell_area"]
        names = HdfMesh.get_mesh_area_names(hdf_path)
        if not names:
            return pd.DataFrame({
                "mesh_name": pd.Series(dtype=str),
                "cell_id": pd.Series(dtype=np.int64),
                "cell_area": pd.Series(dtype=np.float64),
            })[columns]
        frames = []
        with h5py.File(hdf_path, 'r') as hdf_file:
            physical_counts = (
                {} if include_ghost_cells else HdfMesh._physical_cell_counts(hdf_file)
            )
            for mesh_name in names:
                path = f"Geometry/2D Flow Areas/{mesh_name}/Cells Surface Area"
                if path not in hdf_file:
                    raise ValueError(f"Cells Surface Area not found at {path} in {hdf_path}")
                areas = np.asarray(read_typed(hdf_file[path]), dtype=np.float64).reshape(-1)
                if mesh_name in physical_counts:
                    count = physical_counts[mesh_name]
                    if areas.shape[0] < count:
                        raise ValueError(
                            f"Mesh '{mesh_name}' stores {areas.shape[0]} cell areas "
                            f"but {count} physical cells"
                        )
                    areas = areas[:count]
                frames.append(pd.DataFrame({
                    "mesh_name": [str(mesh_name)] * areas.shape[0],
                    "cell_id": np.arange(areas.shape[0], dtype=np.int64),
                    "cell_area": areas,
                }))
        return pd.concat(frames, ignore_index=True)[columns]

    @staticmethod
    def _mesh_area_names(hdf_file: h5py.File) -> List[str]:
        """Read stored inventory order; a present Attributes table takes precedence."""
        group = hdf_file.get("Geometry/2D Flow Areas")
        if group is None:
            return []
        if "Attributes" in group:
            values = read_typed(group["Attributes"])
            if values.ndim != 1 or "Name" not in (values.dtype.names or ()):
                raise _MeshLayoutError("2D Flow Areas/Attributes has no rank-one Name field")
            values = values["Name"]
        else:
            if "Names" not in group:
                raise _MeshLayoutError("2D Flow Areas inventory is missing")
            values = read_typed(group["Names"])
            if values.ndim != 1 or values.dtype.kind not in ("S", "U", "O"):
                raise _MeshLayoutError("2D Flow Areas/Names must be rank-one strings")
            # RAS 5.0.x blank-pads these values, including NULLPAD datasets.
            values = [_decode_hdf_scalar(n).rstrip(" ") for n in values]
        names = [_decode_hdf_scalar(n) for n in values]
        if any(not isinstance(n, str) or not n or "/" in n or "\\" in n for n in names):
            raise _MeshLayoutError("Invalid 2D flow area name")
        if len(set(names)) != len(names):
            raise _MeshLayoutError("2D flow area inventory has duplicate names")
        return names

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def diagnose_mesh_layout(
        hdf_path: Path,
        program_version: Optional[str] = None,
    ) -> pd.DataFrame:
        """Inspect mesh-layout capabilities without modifying the HDF.

        Parameters
        ----------
        hdf_path : Path
            Geometry or plan HDF containing the ``Geometry/2D Flow Areas`` group.
        program_version : str, optional
            Program version read from the companion plan or geometry text file.
            For example, HEC-RAS 6.2 commonly stores ``"6.20"``.

        Returns
        -------
        pandas.DataFrame
            One row per 2D flow area. Capability status columns use
            ``standard``, ``collection_fallback``, ``not_present``,
            ``malformed``, or ``read_error``. Dataset-path columns identify the
            evidence used for each decision.

        Notes
        -----
        Collection-level ``Cell Info`` and ``Cell Points`` are reported as
        evidence only. They are never promoted to face connectivity or cell
        polygon topology.
        """
        base = "Geometry/2D Flow Areas"
        records: List[Dict[str, Any]] = []
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                geometry_group = hdf_file.get("Geometry")
                hdf_file_version = _decode_hdf_scalar(
                    read_attr(hdf_file, "File Version", None)
                )
                geometry_version = _decode_hdf_scalar(
                    read_attr(geometry_group, "Geometry Version", None)
                    if geometry_group is not None
                    else None
                )
                complete_geometry = _decode_hdf_scalar(
                    read_attr(geometry_group, "Complete Geometry", None)
                    if geometry_group is not None
                    else None
                )
                common = {
                    "hdf_file_version": hdf_file_version,
                    "geometry_version": geometry_version,
                    "complete_geometry": complete_geometry,
                    "program_version": program_version,
                }

                if base not in hdf_file:
                    return pd.DataFrame(
                        [{
                            **common,
                            "mesh_name": None,
                            "layout": "not_present",
                            "area_names_status": "not_present",
                            "area_names_paths": f"{base}/Attributes",
                            "perimeter_status": "not_present",
                            "perimeter_paths": "",
                            "cell_centers_status": "not_present",
                            "cell_centers_paths": "",
                            "face_topology_status": "not_present",
                            "face_topology_paths": "",
                            "cell_polygons_status": "not_present",
                            "cell_polygons_paths": "",
                            "reason_codes": "no_2d_flow_areas_group",
                            "compatibility_warning": None,
                        }]
                    )

                group = hdf_file[base]
                attributes_path = f"{base}/" + ("Attributes" if "Attributes" in group else "Names")
                mesh_names = HdfMesh._mesh_area_names(hdf_file)

                collection_paths = [
                    f"{base}/Polygon Info",
                    f"{base}/Polygon Parts",
                    f"{base}/Polygon Points",
                ]
                collection_status = "not_present"
                collection_reason = None
                if "Polygon Info" in group or "Polygon Points" in group:
                    try:
                        _strict_collection_perimeters(group, mesh_names)
                        collection_status = "collection_fallback"
                    except (KeyError, _MeshLayoutError) as exc:
                        collection_status = "malformed"
                        collection_reason = str(exc)

                version_text = " ".join(
                    str(value or "")
                    for value in (program_version, hdf_file_version, geometry_version)
                ).lower()
                legacy_signature = (
                    str(program_version or "").strip() == "6.20"
                    or "hec-ras 6.3 august 2022" in version_text
                    or str(geometry_version or "").strip() == "1.0.18"
                )

                for mesh_name in mesh_names:
                    mesh_base = f"{base}/{mesh_name}"
                    reasons = []
                    perimeter_path = f"{mesh_base}/Perimeter"
                    if perimeter_path in hdf_file:
                        perimeter_status = "standard"
                        perimeter_paths = perimeter_path
                    else:
                        perimeter_status = collection_status
                        perimeter_paths = ";".join(collection_paths)
                        if collection_reason:
                            reasons.append(f"collection_perimeter:{collection_reason}")

                    center_path = f"{mesh_base}/Cells Center Coordinate"
                    if center_path in hdf_file:
                        center_status = "standard"
                        center_paths = center_path
                    else:
                        center_status = "not_present"
                        evidence = [
                            f"{base}/Cell Info",
                            f"{base}/Cell Points",
                        ]
                        center_paths = ";".join(
                            path for path in evidence if path in hdf_file
                        )
                        reasons.append("named_cell_centers_not_present")

                    face_names = (
                        "Faces FacePoint Indexes",
                        "FacePoints Coordinate",
                        "Faces Perimeter Info",
                        "Faces Perimeter Values",
                    )
                    face_paths = [f"{mesh_base}/{name}" for name in face_names]
                    face_present = [path in hdf_file for path in face_paths]
                    if all(face_present):
                        face_status = "standard"
                    elif any(face_present):
                        face_status = "malformed"
                        reasons.append("partial_face_topology")
                    else:
                        face_status = "not_present"
                        reasons.append("face_topology_not_present")

                    cell_names = (
                        "Cells Face and Orientation Info",
                        "Cells Face and Orientation Values",
                    )
                    cell_paths = [f"{mesh_base}/{name}" for name in cell_names]
                    cell_present = [path in hdf_file for path in cell_paths]
                    if face_status == "standard" and all(cell_present):
                        cell_polygon_status = "standard"
                    elif any(cell_present) or face_status == "malformed":
                        cell_polygon_status = "malformed"
                        reasons.append("partial_cell_polygon_topology")
                    else:
                        cell_polygon_status = "not_present"
                        reasons.append("cell_polygon_topology_not_present")

                    statuses = (
                        perimeter_status,
                        center_status,
                        face_status,
                        cell_polygon_status,
                    )
                    if "malformed" in statuses:
                        layout = "malformed"
                    elif perimeter_status == "collection_fallback":
                        layout = "collection_fallback"
                    elif perimeter_status == "standard":
                        layout = "standard"
                    else:
                        layout = "not_present"

                    compatibility_warning = None
                    if legacy_signature and face_status != "standard":
                        compatibility_warning = (
                            "This HEC-RAS 6.2/6.3-era geometry reports 2D data "
                            "but omits named-area face topology. The perimeter "
                            "may be recoverable; faces and cell polygons are not."
                        )
                        logger.warning("%s Mesh: %s", compatibility_warning, mesh_name)

                    records.append({
                        **common,
                        "mesh_name": mesh_name,
                        "layout": layout,
                        "area_names_status": "standard",
                        "area_names_paths": attributes_path,
                        "perimeter_status": perimeter_status,
                        "perimeter_paths": perimeter_paths,
                        "cell_centers_status": center_status,
                        "cell_centers_paths": center_paths,
                        "face_topology_status": face_status,
                        "face_topology_paths": ";".join(face_paths),
                        "cell_polygons_status": cell_polygon_status,
                        "cell_polygons_paths": ";".join(cell_paths),
                        "reason_codes": ";".join(dict.fromkeys(reasons)),
                        "compatibility_warning": compatibility_warning,
                    })
        except Exception as exc:
            reraise_required(exc)
            logger.error("Error diagnosing mesh layout from %s: %s", hdf_path, exc)
            return pd.DataFrame([{
                "hdf_file_version": None,
                "geometry_version": None,
                "complete_geometry": None,
                "program_version": program_version,
                "mesh_name": None,
                "layout": "read_error",
                "area_names_status": "read_error",
                "area_names_paths": f"{base}/Attributes",
                "perimeter_status": "read_error",
                "perimeter_paths": "",
                "cell_centers_status": "read_error",
                "cell_centers_paths": "",
                "face_topology_status": "read_error",
                "face_topology_paths": "",
                "cell_polygons_status": "read_error",
                "cell_polygons_paths": "",
                "reason_codes": str(exc),
                "compatibility_warning": None,
            }])
        return pd.DataFrame(records)

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_areas(hdf_path: Path) -> 'GeoDataFrame':
        """
        Return 2D flow area perimeter polygons.

        Collection-level Parts offsets are feature-local and valid when every
        part lies within the feature's point count. Legacy global offsets are
        accepted only when all parts together cover the feature point range
        exactly; any other layout fails closed.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        GeoDataFrame
            A GeoDataFrame containing the 2D flow area perimeter polygons if 2D areas exist.
        """
        # Lazy imports for heavy dependencies
        from geopandas import GeoDataFrame
        from shapely.geometry import Polygon

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    return GeoDataFrame()
                group = hdf_file["Geometry/2D Flow Areas"]
                mesh_area_polygons = []
                fallback_polygons = None
                for index, name in enumerate(mesh_area_names):
                    perimeter_path = f"{name}/Perimeter"
                    if perimeter_path in group:
                        mesh_area_polygons.append(Polygon(read_typed(group[perimeter_path])))
                        continue
                    if fallback_polygons is None:
                        fallback_polygons = _strict_collection_perimeters(
                            group, mesh_area_names
                        )
                        logger.warning(
                            "Using validated collection-level 2D perimeter "
                            "fallback for %s; named-area face topology may still "
                            "be unavailable",
                            hdf_path.name,
                        )
                    mesh_area_polygons.append(fallback_polygons[index])
                return GeoDataFrame(
                    {"mesh_name": mesh_area_names, "geometry": mesh_area_polygons},
                    geometry="geometry",
                    crs=HdfBase.get_projection(hdf_file),
                )
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading mesh areas from {hdf_path}: {str(e)}")
            return GeoDataFrame()

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mesh_cell_polygons(
        hdf_path: Path,
        *,
        strict: bool = False,
        engine: str = "auto",
        threads: Optional[int] = None,
        diagnostics: bool = False,
    ) -> 'GeoDataFrame':
        """
        Return 2D flow mesh cell polygons.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.
        strict : bool, default False
            Raise :class:`MeshCellPolygonError` when a native cell produces no
            polygon or more than one polygon. The default preserves the legacy
            return behavior and emits a warning for omitted cells.
        engine : str, default "auto"
            ``"auto"``: native first, with the Python reference polygonizer on
            any native refusal or failure, so results and exceptions are the
            reference ones. ``"h5py"``: the reference polygonizer only.
            ``"native"``: native execution or
            :class:`~ras_commander.fast_hdf.FastHdfError`.
        threads : int, optional
            Maximum threads for native extraction and polygon construction.
        diagnostics : bool, default False
            Attach anomaly rows to ``result.attrs["cell_polygon_diagnostics"]``
            as an equality-safe tuple of record dictionaries. Off by default
            (behaviour change from ras-commander 0.106.1, which always attached
            them); :meth:`diagnose_mesh_cell_polygons` returns them as a
            DataFrame.
            Native and Python diagnostics: with ``engine="auto"`` the records
            are always the Python reference's (native results are used only
            when every record is proven equal, else the Python polygonizer
            runs). With ``engine="native"`` (or
            ``RAS_COMMANDER_FAST_HDF=native``) the native records are returned
            as produced and can differ: the engine labels a cell it did not
            assemble ``omitted``/``no_polygon`` only when it detected an invalid
            ring, otherwise ``boundary_only``/``insufficient_faces`` even if the
            cell has three or more faces; it never reports ``ambiguous``/
            ``multiple_polygons``, ``invalid_face_span`` or
            ``missing_face_reference`` (the reference polygonizes the faces
            and can). The polygons themselves are unaffected.

        Returns
        -------
        GeoDataFrame
            A GeoDataFrame containing the 2D flow mesh cell polygons with columns:
            - mesh_name: str - Name of the 2D flow area
            - cell_id: int - Unique cell identifier (0-indexed)
            - geometry: Polygon - Cell polygon geometry constructed from face edges
            Returns an empty GeoDataFrame if no 2D areas exist or if there's an error.

        Notes
        -----
        Cell IDs are native, zero-based IDs within each mesh. The returned row
        index must not be treated as a complete or positional cell identifier.
        Use :meth:`diagnose_mesh_cell_polygons` or ``strict=True`` whenever an
        exhaustive physical-cell mask is required.
        """
        from ..fast_hdf import _normalize_backend, _try_mesh_polygons
        backend = _normalize_backend(engine)
        result = _try_mesh_polygons(hdf_path, backend=backend, threads=threads, strict=strict)
        if result is None:
            with backend_scope(backend):
                result = HdfMesh._reference_mesh_cell_polygons(
                    hdf_path, strict=strict, backend=backend)
        if not diagnostics:
            result.attrs.pop("cell_polygon_diagnostics", None)
        return result

    @staticmethod
    def _reference_mesh_cell_polygons(hdf_path: Path, *, strict: bool, backend: str) -> 'GeoDataFrame':
        """Reference polygonizer behind :meth:`get_mesh_cell_polygons`.

        Called inside ``fast_hdf.backend_scope(backend)`` so an explicit backend
        governs every nested read, not only the choice of polygonizer: with
        ``backend="python"`` a required-native environment cannot turn a nested
        refusal into an empty result.
        """
        # Lazy imports for heavy dependencies
        from geopandas import GeoDataFrame
        from shapely.geometry import Polygon
        from shapely.ops import polygonize

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    return GeoDataFrame()

                # Get face geometries once
                face_gdf = HdfMesh.get_mesh_cell_faces(hdf_path)

                # Pre-allocate lists for better memory efficiency
                all_mesh_names = []
                all_cell_ids = []
                all_geometries = []
                diagnostics = []

                for mesh_name in mesh_area_names:
                    cell_info_path = (
                        f"Geometry/2D Flow Areas/{mesh_name}/"
                        "Cells Face and Orientation Info"
                    )
                    cell_values_path = (
                        f"Geometry/2D Flow Areas/{mesh_name}/"
                        "Cells Face and Orientation Values"
                    )
                    present = [
                        cell_info_path in hdf_file,
                        cell_values_path in hdf_file,
                    ]
                    if not any(present):
                        logger.warning(
                            "Cell-polygon topology is not present for mesh %r in %s; "
                            "cell centers and collection-level Cell Info/Cell Points "
                            "will not be promoted to polygon topology",
                            mesh_name,
                            hdf_path.name,
                        )
                        diagnostics.append({
                            "mesh_name": mesh_name,
                            "cell_id": None,
                            "face_count": None,
                            "polygon_count": None,
                            "status": "not_present",
                            "reason_code": "cell_topology_not_present",
                            "face_ids": (),
                            "missing_face_ids": (),
                        })
                        continue
                    if not all(present):
                        raise _MeshLayoutError(
                            f"Cell-polygon topology is partial for mesh {mesh_name!r}"
                        )
                    # Get cell face info in one read
                    cell_face_info = read_typed(hdf_file[cell_info_path])
                    cell_face_values = read_typed(hdf_file[cell_values_path])[:, 0]

                    # Create face lookup dictionary for this mesh
                    mesh_faces_dict = dict(face_gdf[face_gdf.mesh_name == mesh_name][["face_id", "geometry"]].values)

                    # Process each cell
                    for cell_id, (start, length) in enumerate(cell_face_info[:, :2]):
                        start = int(start)
                        length = int(length)
                        if (
                            start < 0
                            or length < 0
                            or start > len(cell_face_values)
                            or start + length > len(cell_face_values)
                        ):
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": length,
                                "polygon_count": 0,
                                "status": "omitted",
                                "reason_code": "invalid_face_span",
                                "face_ids": (),
                                "missing_face_ids": (),
                            })
                            continue
                        face_ids = cell_face_values[start:start + length]
                        missing_face_ids = [
                            int(face_id)
                            for face_id in face_ids
                            if face_id not in mesh_faces_dict
                        ]
                        if missing_face_ids:
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": int(length),
                                "polygon_count": 0,
                                "status": "omitted",
                                "reason_code": "missing_face_reference",
                                "face_ids": tuple(int(value) for value in face_ids),
                                "missing_face_ids": tuple(missing_face_ids),
                            })
                            continue
                        if length == 0:
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": 0,
                                "polygon_count": 0,
                                "status": "omitted",
                                "reason_code": "zero_faces",
                                "face_ids": (),
                                "missing_face_ids": (),
                            })
                            continue
                        face_geoms = [mesh_faces_dict[face_id] for face_id in face_ids]
                        polygons = list(polygonize(face_geoms)) if length > 1 else []
                        # One face is a ghost cell. Two faces are a physical cell when
                        # a bent perimeter face closes on the interior face.
                        if length < 3 and not polygons:
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": int(length),
                                "polygon_count": 0,
                                "status": "boundary_only",
                                "reason_code": "insufficient_faces",
                                "face_ids": tuple(int(value) for value in face_ids),
                                "missing_face_ids": (),
                            })
                            continue
                        if not polygons:
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": int(length),
                                "polygon_count": 0,
                                "status": "omitted",
                                "reason_code": "no_polygon",
                                "face_ids": tuple(int(value) for value in face_ids),
                                "missing_face_ids": (),
                            })
                            continue
                        if len(polygons) > 1:
                            diagnostics.append({
                                "mesh_name": mesh_name,
                                "cell_id": cell_id,
                                "face_count": int(length),
                                "polygon_count": len(polygons),
                                "status": "ambiguous",
                                "reason_code": "multiple_polygons",
                                "face_ids": tuple(int(value) for value in face_ids),
                                "missing_face_ids": (),
                            })
                        all_mesh_names.append(mesh_name)
                        all_cell_ids.append(cell_id)
                        all_geometries.append(Polygon(polygons[0]))

                diagnostics_df = pd.DataFrame(
                    diagnostics,
                    columns=[
                        "mesh_name",
                        "cell_id",
                        "face_count",
                        "polygon_count",
                        "status",
                        "reason_code",
                        "face_ids",
                        "missing_face_ids",
                    ],
                )
                problematic = diagnostics_df[
                    diagnostics_df["status"].isin(
                        ("omitted", "ambiguous", "not_present", "read_error")
                    )
                ]
                if not problematic.empty:
                    summary = ", ".join(
                        f"{mesh!r}: {count}"
                        for mesh, count in problematic.groupby("mesh_name").size().items()
                    )
                    message = (
                        "Mesh cell polygon reconstruction was incomplete or ambiguous "
                        f"({summary}). Inspect diagnose_mesh_cell_polygons(); native "
                        "cell IDs remain authoritative."
                    )
                    if strict:
                        raise MeshCellPolygonError(message)
                    logger.warning(message)

                # Create GeoDataFrame in one go
                result = GeoDataFrame(
                    {
                        "mesh_name": all_mesh_names,
                        "cell_id": all_cell_ids,
                        "geometry": all_geometries
                    },
                    geometry="geometry",
                    crs=HdfBase.get_projection(hdf_file)
                )
                # DataFrames in ``attrs`` make ordinary operations such as
                # ``pd.concat([cells_a, cells_b])`` fail while pandas compares
                # metadata.  Store equality-safe records and keep the public
                # diagnostic method as the DataFrame-returning API.
                result.attrs["cell_polygon_diagnostics"] = tuple(
                    diagnostics_df.to_dict(orient="records")
                )
                return result

        except Exception as e:
            reraise_required(e, backend)
            if strict:
                if isinstance(e, MeshCellPolygonError):
                    raise
                raise MeshCellPolygonError(
                    f"Could not reconstruct mesh cell polygons from {hdf_path}: {e}"
                ) from e
            logger.error(f"Error reading mesh cell polygons from {hdf_path}: {str(e)}")
            result = GeoDataFrame()
            result.attrs["cell_polygon_diagnostics"] = ({
                "mesh_name": None,
                "cell_id": None,
                "face_count": None,
                "polygon_count": None,
                "status": "read_error",
                "reason_code": type(e).__name__,
                "face_ids": (),
                "missing_face_ids": (),
            },)
            return result

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def diagnose_mesh_cell_polygons(hdf_path: Path, *, engine: str = "auto") -> pd.DataFrame:
        """Return cells not reconstructed as exactly one polygon.

        The result contains the native ``mesh_name`` and zero-based ``cell_id``,
        face and polygon counts, a status and reason code, and the referenced
        face IDs. ``boundary_only`` rows identify validated native one- or
        two-face records and do not make strict reconstruction fail. ``omitted``
        and ``ambiguous`` rows identify physical-cell problems;
        ``not_present`` and ``read_error`` distinguish unavailable or malformed
        topology from a clean reconstruction. An empty result means every
        named mesh supplied topology and every processed physical cell produced
        exactly one polygon.

        ``engine`` is as in :meth:`get_mesh_cell_polygons`. ``engine="auto"``
        falls back to the reference polygonizer on any native failure, and
        whenever the native records cannot be proven equal to the reference's,
        so its rows, statuses, reason codes and warnings are the reference
        ones. ``engine="native"`` (or ``RAS_COMMANDER_FAST_HDF=native``) never
        falls back; there the native records can differ from the reference's
        as described under ``diagnostics`` in :meth:`get_mesh_cell_polygons`.
        """
        polygons = HdfMesh.get_mesh_cell_polygons(
            hdf_path, strict=False, engine=engine, diagnostics=True)
        diagnostic_records = polygons.attrs.get("cell_polygon_diagnostics")
        columns = [
            "mesh_name",
            "cell_id",
            "face_count",
            "polygon_count",
            "status",
            "reason_code",
            "face_ids",
            "missing_face_ids",
        ]
        result = pd.DataFrame.from_records(
            () if diagnostic_records is None else diagnostic_records, columns=columns
        )
        return result
        
    @staticmethod
    def _physical_cell_counts(hdf_file: h5py.File) -> Dict[str, int]:
        """Return each 2D flow area's physical (non-ghost) cell count by name.

        HEC-RAS lists a 2D area's physical cells first in ``Cells Center
        Coordinate`` and in cell result arrays, followed by ghost cells outside
        the perimeter. ``Geometry/2D Flow Areas/Attributes`` ``Cell Count`` is
        the physical count. With legacy ``Names`` metadata, qualify the count
        from contiguous cell-face ranges: polygon cells followed by one-face
        boundary ghosts. Ambiguous topology raises; stale maximum-index
        attributes and result widths are never used to infer this boundary.
        """
        attributes = hdf_file.get("Geometry/2D Flow Areas/Attributes")
        if attributes is None and "Geometry/2D Flow Areas/Names" in hdf_file:
            return {name: HdfMesh._legacy_physical_cell_count(hdf_file, name)
                    for name in HdfMesh._mesh_area_names(hdf_file)}
        if attributes is None or "Cell Count" not in (attributes.dtype.names or ()):
            return {}
        counts = {}
        for row in read_typed(attributes):
            count = row["Cell Count"]
            if np.isfinite(count) and count > 0:
                counts[str(HdfUtils.convert_ras_string(row["Name"]))] = int(count)
        return counts

    @staticmethod
    def _legacy_physical_cell_count(hdf_file: h5py.File, name: str) -> int:
        from .. import fast_hdf

        if (fast_hdf.native_required()
                and fast_hdf._native("rust").API_VERSION == 11):
            raise fast_hdf.FastHdfError(
                "Native legacy Names physical-cell qualification requires API 12"
            )
        group = hdf_file[f"Geometry/2D Flow Areas/{name}"]
        centers = group["Cells Center Coordinate"]
        faces = group["Cells Face and Orientation Values"]
        info = read_typed(group["Cells Face and Orientation Info"])
        if (len(centers.shape) != 2 or centers.shape[1] != 2
                or info.shape != centers.shape or info.dtype.kind not in "iu"
                or len(faces.shape) != 2 or faces.shape[1] != 2):
            raise _MeshLayoutError("Legacy cell-face tables must align with N by 2 centers")
        end, physical, ghosts = 0, 0, False
        for start, count in info:
            start, count = int(start), int(count)
            if start != end or count < 1 or start + count > faces.shape[0]:
                raise _MeshLayoutError("Invalid legacy cell-face range")
            if count == 1:
                ghosts = True
            elif count < 3 or ghosts:
                raise _MeshLayoutError("Legacy physical/ghost cell boundary is unqualified")
            else:
                physical += 1
            end = start + count
        if end != faces.shape[0] or physical == 0:
            raise _MeshLayoutError("Legacy cell-face ranges do not cover stored values")
        return physical

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_cell_points(
        hdf_path: Path,
        include_ghost_cells: bool = True,
        *,
        include_geometry: bool = True,
    ) -> Union['GeoDataFrame', pd.DataFrame]:
        """
        Return 2D flow mesh cell center points.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.
        include_ghost_cells : bool, optional
            ``Cells Center Coordinate`` lists the physical cells followed by
            ghost cells outside the perimeter (IDs at or above the area's
            ``Attributes`` ``Cell Count``). Default True returns every entry.
            Pass False to return physical cells only, matching mesh polygons
            and the default ghost-free ``HdfResultsMesh`` cell results. A mesh
            whose ``Cell Count`` is not recorded keeps every entry.
        include_geometry : bool, optional, keyword-only
            Default True returns the GeoDataFrame below. False returns a
            DataFrame with the same rows and order and the stored coordinates
            as two columns instead of Shapely points (no GeoPandas/Shapely,
            no CRS lookup): ``mesh_name`` (pandas ``str``/``string``), ``cell_id``
            (``int64``), ``x`` and ``y`` (the stored coordinate dtype,
            ``float64`` in HEC-RAS files).

        Returns
        -------
        GeoDataFrame
            A GeoDataFrame containing the 2D flow mesh cell center points with columns:
            - mesh_name: str - Name of the 2D flow area
            - cell_id: int - Unique cell identifier (0-indexed)
            - geometry: Point - Cell center point geometry

        Notes
        -----
        This is the cell-center geometry to read once per model and join to
        the fast ``include_geometry=False`` cell results of
        :class:`HdfResultsMesh` on ``["mesh_name", "cell_id"]``. Pass
        ``include_ghost_cells=False`` to match their default ghost-free rows.
        """
        if not include_geometry:
            return HdfMesh._get_mesh_cell_points_table(hdf_path, include_ghost_cells)

        # Lazy imports for heavy dependencies
        from geopandas import GeoDataFrame
        from shapely import points

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    return GeoDataFrame()

                # Pre-allocate lists
                all_mesh_names = []
                all_cell_ids = []
                all_points = []
                physical_counts = (
                    {} if include_ghost_cells else HdfMesh._physical_cell_counts(hdf_file)
                )

                for mesh_name in mesh_area_names:
                    # Get all cell centers in one read
                    cell_centers = read_typed(hdf_file[f"Geometry/2D Flow Areas/{mesh_name}/Cells Center Coordinate"])
                    if mesh_name in physical_counts:
                        cell_centers = cell_centers[:physical_counts[mesh_name]]
                    cell_count = len(cell_centers)

                    all_mesh_names.append(HdfUtils._repeat_text(mesh_name, cell_count))
                    all_cell_ids.append(np.arange(cell_count, dtype=np.int64))
                    centers = points(cell_centers)
                    if not (isinstance(centers, np.ndarray) and centers.ndim == 1):
                        raise ValueError(f"Cells Center Coordinate of {mesh_name!r} is not an Nx2 table")
                    all_points.append(centers)

                # Create GeoDataFrame in one go
                return GeoDataFrame(
                    {
                        "mesh_name": HdfMesh._join_chunks(all_mesh_names),
                        "cell_id": HdfMesh._join_chunks(all_cell_ids),
                        "geometry": HdfMesh._join_chunks(all_points),
                    },
                    geometry="geometry",
                    crs=HdfMesh._frame_crs(HdfBase.get_projection(hdf_file))
                )

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading mesh cell points from {hdf_path}: {str(e)}")
            return GeoDataFrame()

    @staticmethod
    def _join_chunks(chunks: List[np.ndarray]):
        """Concatenate per-mesh column chunks; an empty list when there are none.

        The empty list keeps the column dtypes of a frame with no rows exactly
        as the list-building readers always produced them.
        """
        if not sum(len(chunk) for chunk in chunks):
            return []
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)

    @staticmethod
    def _frame_crs(projection: Optional[str]):
        """The CRS object for ``projection`` (parsed once per process), or it unchanged."""
        return HdfUtils._to_crs(projection) if isinstance(projection, str) and projection else projection

    @staticmethod
    def _get_mesh_cell_points_table(hdf_path: Path, include_ghost_cells: bool) -> pd.DataFrame:
        """Typed cell-center table for ``get_mesh_cell_points(include_geometry=False)``.

        Same meshes, rows, order and failure policy as the GeoDataFrame path;
        the stored ``Cells Center Coordinate`` columns become ``x``/``y``.
        """
        def table(names, ids, x, y) -> pd.DataFrame:
            return pd.DataFrame({
                "mesh_name": HdfUtils._text_array(names),
                "cell_id": ids,
                "x": x,
                "y": y,
            })

        empty = lambda: table([], np.empty(0, np.int64), np.empty(0), np.empty(0))  # noqa: E731
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    return empty()
                physical_counts = (
                    {} if include_ghost_cells else HdfMesh._physical_cell_counts(hdf_file)
                )
                names, ids, centers = [], [], []
                for mesh_name in mesh_area_names:
                    cell_centers = read_typed(hdf_file[f"Geometry/2D Flow Areas/{mesh_name}/Cells Center Coordinate"])
                    if mesh_name in physical_counts:
                        cell_centers = cell_centers[:physical_counts[mesh_name]]
                    names.append(HdfUtils._repeat_text(mesh_name, len(cell_centers)))
                    ids.append(np.arange(len(cell_centers), dtype=np.int64))
                    centers.append(cell_centers)
                xy = np.concatenate(centers) if centers else np.empty((0, 2))
                return table(np.concatenate(names), np.concatenate(ids), xy[:, 0], xy[:, 1])
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading mesh cell points from {hdf_path}: {str(e)}")
            return empty()

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mesh_cell_faces(hdf_path: Path) -> 'GeoDataFrame':
        """
        Return 2D flow mesh cell faces.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        GeoDataFrame
            A GeoDataFrame containing the 2D flow mesh cell faces with columns:
            - mesh_name: str - Name of the 2D flow area
            - face_id: int - Unique face identifier (0-indexed)
            - geometry: LineString - Face edge geometry (may include intermediate perimeter points)

        Notes
        -----
        Each face is its start point, its ``Faces Perimeter Values`` rows (the
        intermediate points of a curved or perimeter face) and its end point,
        in stored order. All lines of a mesh are built in one vectorized
        Shapely call from packed coordinate buffers: the native engine builds
        the buffers where it proves the layout (``auto`` and ``native``
        modes), NumPy builds them otherwise, and a per-face loop handles any
        layout neither accepts. The geometry is identical (WKB) in every case.

        This is the face geometry to read once per model and join to the fast
        ``include_geometry=False`` face results of :class:`HdfResultsMesh`
        on ``["mesh_name", "face_id"]``:

        >>> faces = HdfMesh.get_mesh_cell_faces(plan_hdf)
        >>> vmax = HdfResultsMesh.get_mesh_max_face_v(plan_hdf, include_geometry=False)
        >>> located = faces.merge(vmax, on=["mesh_name", "face_id"])
        """
        # Lazy imports for heavy dependencies
        from geopandas import GeoDataFrame
        import shapely
        from shapely.geometry import LineString

        from ..fast_hdf import mesh_face_lines

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    return GeoDataFrame()

                # Pre-allocate lists
                all_mesh_names = []
                all_face_ids = []
                all_geometries = []

                for mesh_name in mesh_area_names:
                    mesh_base = f"Geometry/2D Flow Areas/{mesh_name}"
                    dataset_names = (
                        "Faces FacePoint Indexes",
                        "FacePoints Coordinate",
                        "Faces Perimeter Info",
                        "Faces Perimeter Values",
                    )
                    dataset_paths = [
                        f"{mesh_base}/{name}" for name in dataset_names
                    ]
                    present = [path in hdf_file for path in dataset_paths]
                    if not any(present):
                        logger.warning(
                            "Face topology is not present for mesh %r in %s; "
                            "cell centers and collection-level Cell Info/Cell Points "
                            "will not be promoted to faces",
                            mesh_name,
                            hdf_path.name,
                        )
                        continue
                    if not all(present):
                        raise _MeshLayoutError(
                            f"Face topology is partial for mesh {mesh_name!r}"
                        )
                    # Packed buffers, built natively or by NumPy, become every
                    # line in one Shapely call; the per-face loop below is the
                    # reference for layouts neither builder accepts.
                    packed = mesh_face_lines(hdf_path, mesh_name)
                    if packed is None:
                        facepoints_index = read_typed(hdf_file[dataset_paths[0]])
                        facepoints_coords = read_typed(hdf_file[dataset_paths[1]])
                        faces_perim_info = read_typed(hdf_file[dataset_paths[2]])
                        faces_perim_values = read_typed(hdf_file[dataset_paths[3]])
                        packed = _packed_face_lines(
                            facepoints_index, facepoints_coords,
                            faces_perim_info, faces_perim_values,
                        )
                    if packed is not None:
                        coordinates, offsets = packed
                        count = len(offsets) - 1
                        all_mesh_names.append(HdfUtils._repeat_text(mesh_name, count))
                        all_face_ids.append(np.arange(count, dtype=np.int64))
                        all_geometries.append(shapely.from_ragged_array(
                            shapely.GeometryType.LINESTRING, coordinates, (offsets,)
                        ))
                        continue

                    # Process each face
                    mesh_lines = []
                    for face_id, ((pnt_a_idx, pnt_b_idx), (start_row, count)) in enumerate(zip(facepoints_index, faces_perim_info)):
                        coords = [facepoints_coords[pnt_a_idx]]

                        if count > 0:
                            coords.extend(faces_perim_values[start_row:start_row + count])

                        coords.append(facepoints_coords[pnt_b_idx])

                        mesh_lines.append(LineString(coords))
                    lines = np.empty(len(mesh_lines), dtype=object)
                    lines[:] = mesh_lines
                    all_mesh_names.append(HdfUtils._repeat_text(mesh_name, len(lines)))
                    all_face_ids.append(np.arange(len(lines), dtype=np.int64))
                    all_geometries.append(lines)

                # Create GeoDataFrame in one go. With no face rows the columns
                # stay empty lists, as they always were.
                return GeoDataFrame(
                    {
                        "mesh_name": HdfMesh._join_chunks(all_mesh_names),
                        "face_id": HdfMesh._join_chunks(all_face_ids),
                        "geometry": HdfMesh._join_chunks(all_geometries),
                    },
                    geometry="geometry",
                    crs=HdfMesh._frame_crs(HdfBase.get_projection(hdf_file))
                )

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading mesh cell faces from {hdf_path}: {str(e)}")
            return GeoDataFrame()

    @staticmethod
    @log_call
    @standardize_input(file_type="geom_hdf")
    def get_mesh_perimeter_faces(
        hdf_path: str | Path,
        mesh_name: str,
        *,
        ras_object=None,
        on_duplicate_ownership: Literal["raise", "report"] = "raise",
    ) -> "GeoDataFrame":
        """Read every perimeter face of a named 2D area, including unassigned faces.

        ``hdf_path`` accepts geometry/plan HDF paths, open HDF handles, or
        project numbers resolved by the standard HDF decorator. ``ras_object``
        selects the project used for number resolution. No files are modified.

        Returns a GeoDataFrame with ``mesh_name``, ``face_id``, ``cell0``,
        ``cell1``, ``interior_cell_id``, ``exterior_cell_id``,
        ``fp_start_index``, ``fp_end_index``, ``face_length``, ``bc_line_id``,
        ``bc_line_name``, ``bc_line_type``, and ``geometry``. IDs retain their
        native zero-based numbering. Exterior cells retain ghost IDs (or -1).
        Length is the native ``Faces NormalUnitVector and Length`` value in
        model units, falling back to complete face geometry length if absent.
        BC columns are nullable for confirmed unassigned faces.
        ``on_duplicate_ownership="report"`` keeps one row per face and adds
        ``duplicate_ownership`` (bool), ``owning_bc_line_ids`` and
        ``owning_bc_line_names`` (parallel lists in native encounter order).
        Duplicate-owned faces have null scalar BC ID, name and type; unassigned
        faces have empty owner lists. Repeated native associations are also
        marked, even for the same owner. Default ``"raise"`` retains strict
        validation and the original columns. Other validations remain active.
        ``attrs['duplicate_ownership']`` lists duplicate faces and owners for
        the requested mesh, with duplicate face and association-row counts.

        Physical cells are identified by collection ``Attributes/Cell Count``;
        higher cell IDs identify native ghost cells. Surface area and the
        sometimes stale ``Cell Maximum Index`` attribute are not used.
        Faces with one physical cell and one exterior cell form the inventory,
        including any mesh interior-hole boundary faces. It does not classify
        perimeter rings or infer associations from geometric proximity.

        Raises KeyError for an unknown mesh or missing required native tables.
        Raises ValueError for malformed topology, duplicate BC ownership,
        stale BC face/endpoints, or missing native association evidence when
        the selected area has boundary lines. Missing preprocessing is never
        reported as confirmed unassigned ownership. Association availability
        is also retained in ``attrs['association_status']``.
        """
        from geopandas import GeoDataFrame
        from shapely.geometry import LineString

        from .HdfBndry import HdfBndry

        if on_duplicate_ownership not in ("raise", "report"):
            raise ValueError("on_duplicate_ownership must be 'raise' or 'report'")
        with h5py.File(hdf_path, "r") as hdf:
            base = "Geometry/2D Flow Areas"
            attributes = read_typed(hdf[f"{base}/Attributes"])
            names = [_decode_hdf_scalar(value).rstrip() for value in attributes["Name"]]
            if mesh_name not in names:
                raise KeyError(f"Unknown 2D flow area {mesh_name!r} in {hdf_path}")
            if names.count(mesh_name) != 1:
                raise ValueError(f"Duplicate mesh name {mesh_name!r} in {hdf_path}")
            if "Cell Count" not in attributes.dtype.names:
                raise KeyError(f"Missing native Cell Count for {mesh_name!r} in {hdf_path}")
            count_value = attributes["Cell Count"][names.index(mesh_name)]
            if (
                not np.isfinite(count_value)
                or count_value != int(count_value)
                or count_value <= 0
            ):
                raise ValueError(
                    f"Invalid native Cell Count for {mesh_name!r}: {count_value}"
                )
            cell_count = int(count_value)
            mesh = hdf[f"{base}/{mesh_name}"]
            adjacency_raw = np.asarray(read_typed(mesh["Faces Cell Indexes"]))
            if adjacency_raw.ndim != 2 or adjacency_raw.shape[1] != 2:
                raise ValueError(f"Faces Cell Indexes must be Nx2 for {mesh_name!r}")
            if (
                not np.isfinite(adjacency_raw).all()
                or not np.equal(adjacency_raw, np.floor(adjacency_raw)).all()
            ):
                raise ValueError(f"Nonintegral face adjacency for {mesh_name!r}")
            adjacency = adjacency_raw.astype(np.int64)
            if (adjacency < -1).any():
                raise ValueError(f"Invalid negative cell ID for {mesh_name!r}")
            centers = mesh["Cells Center Coordinate"]
            if cell_count > len(centers) or (adjacency >= len(centers)).any():
                raise ValueError(
                    f"Cell adjacency exceeds native cell table for {mesh_name!r}"
                )
            if "Cells Face and Orientation Info" in mesh:
                cell_info = _integral_rows(
                    read_typed(mesh["Cells Face and Orientation Info"]),
                    2,
                    "Cells Face and Orientation Info",
                )
                if len(cell_info) != len(centers) or (cell_info[cell_count:, 1] != 1).any():
                    raise ValueError(
                        f"Native Cell Count disagrees with ghost-cell topology for {mesh_name!r}"
                    )
            physical = (adjacency >= 0) & (adjacency < cell_count)
            if (~physical.any(axis=1)).any() or (adjacency[:, 0] == adjacency[:, 1]).any():
                raise ValueError(
                    f"Face without distinct physical-cell adjacency for {mesh_name!r}"
                )
            face_ids = np.flatnonzero(physical.sum(axis=1) == 1)
            endpoints_table = mesh["Faces FacePoint Indexes"]
            if endpoints_table.shape != adjacency.shape:
                raise ValueError(
                    f"Face endpoint and adjacency counts differ for {mesh_name!r}"
                )
            endpoints = _integral_rows(
                read_typed(endpoints_table, face_ids), 2, "Faces FacePoint Indexes"
            )
            coordinates = mesh["FacePoints Coordinate"]
            if (endpoints >= len(coordinates)).any():
                raise ValueError(
                    f"Face endpoint exceeds FacePoints Coordinate for {mesh_name!r}"
                )
            has_info = "Faces Perimeter Info" in mesh
            if has_info != ("Faces Perimeter Values" in mesh):
                raise ValueError(f"Partial face perimeter tables for {mesh_name!r}")
            if has_info and len(mesh["Faces Perimeter Info"]) != len(adjacency):
                raise ValueError(
                    f"Face perimeter and adjacency counts differ for {mesh_name!r}"
                )
            perimeter = (
                _integral_rows(
                    read_typed(mesh["Faces Perimeter Info"], face_ids), 2, "Faces Perimeter Info"
                )
                if has_info
                else np.zeros((len(face_ids), 2), dtype=np.int64)
            )
            geometries = []
            for (start_point, end_point), (start, size) in zip(endpoints, perimeter):
                if has_info and start + size > len(mesh["Faces Perimeter Values"]):
                    raise ValueError(
                        f"Face perimeter range exceeds values for {mesh_name!r}"
                    )
                vertices = [read_typed(coordinates, (start_point, slice(None, 2)))]
                if size:
                    vertices.extend(
                        read_typed(mesh["Faces Perimeter Values"], (slice(start, start + size), slice(None, 2)))
                    )
                vertices.append(read_typed(coordinates, (end_point, slice(None, 2))))
                if not np.isfinite(vertices).all():
                    raise ValueError(f"Nonfinite perimeter coordinates for {mesh_name!r}")
                line = LineString(vertices)
                if line.length <= 0:
                    raise ValueError(f"Degenerate perimeter face for {mesh_name!r}")
                geometries.append(line)
            if "Faces NormalUnitVector and Length" in mesh:
                lengths_table = mesh["Faces NormalUnitVector and Length"]
                if (
                    lengths_table.ndim != 2
                    or lengths_table.shape[1] < 3
                    or len(lengths_table) != len(adjacency)
                ):
                    raise ValueError(f"Malformed native face lengths for {mesh_name!r}")
                lengths = np.asarray(read_typed(lengths_table, (face_ids, 2)), dtype=np.float64)
                length_source = "native"
            else:
                lengths = np.asarray([line.length for line in geometries])
                length_source = "geometry"
            if not np.isfinite(lengths).all() or (lengths <= 0).any():
                raise ValueError(f"Invalid perimeter face lengths for {mesh_name!r}")
            selected = adjacency[face_ids]
            interior_side = np.argmax(physical[face_ids], axis=1)
            result = GeoDataFrame(
                {
                    "mesh_name": pd.Series([mesh_name] * len(face_ids), dtype="string"),
                    "face_id": face_ids,
                    "cell0": selected[:, 0],
                    "cell1": selected[:, 1],
                    "interior_cell_id": selected[np.arange(len(face_ids)), interior_side],
                    "exterior_cell_id": selected[
                        np.arange(len(face_ids)), 1 - interior_side
                    ],
                    "fp_start_index": endpoints[:, 0],
                    "fp_end_index": endpoints[:, 1],
                    "face_length": lengths,
                    "geometry": geometries,
                },
                geometry="geometry",
                crs=HdfBase.get_projection(hdf),
            )
            association = HdfBndry.get_bc_external_faces(
                hdf_path, on_duplicate_ownership=on_duplicate_ownership
            )
            if len(association) and association["mesh_name"].isna().any():
                raise ValueError(f"Native BC ownership lacks mesh metadata in {hdf_path}")
            if association.attrs["association_status"] == "absent":
                bc_path = "Geometry/Boundary Condition Lines/Attributes"
                if "Geometry/Boundary Condition Lines" in hdf and bc_path not in hdf:
                    raise ValueError(
                        f"BC lines lack Attributes needed to establish ownership in {hdf_path}"
                    )
                if bc_path in hdf:
                    bc_attrs = read_typed(hdf[bc_path])
                    mesh_field = HdfBndry._find_structured_field(
                        bc_attrs.dtype.names or (), "SA-2D", "Mesh Name"
                    )
                    if len(bc_attrs) and (
                        mesh_field is None
                        or any(
                            HdfBndry._decode_bc_text(value) == mesh_name
                            for value in bc_attrs[mesh_field]
                        )
                    ):
                        raise ValueError(
                            f"Native BC external faces absent for {mesh_name!r}; preprocess geometry first"
                        )
            owners = association.loc[association["mesh_name"] == mesh_name].copy()
            if not owners["face_id"].isin(face_ids).all():
                raise ValueError(
                    f"BC ownership references non-perimeter faces for {mesh_name!r}"
                )
            indexed = result.set_index("face_id")
            for row in owners.itertuples():
                if pd.isna(row.bc_line_id) or pd.isna(row.bc_line_name):
                    raise ValueError(f"Incomplete native BC ownership for {mesh_name!r}")
                expected = indexed.loc[
                    row.face_id, ["fp_start_index", "fp_end_index"]
                ].tolist()
                if (
                    not pd.isna(row.fp_start_index)
                    and not pd.isna(row.fp_end_index)
                    and sorted(expected) != sorted([row.fp_start_index, row.fp_end_index])
                ):
                    raise ValueError(
                        f"Stale native BC face/endpoints for {mesh_name!r}, face {row.face_id}"
                    )
            owner_columns = ["face_id", "bc_line_id", "bc_line_name", "bc_line_type"]
            if on_duplicate_ownership == "report":
                owner_columns += [
                    "duplicate_ownership",
                    "owning_bc_line_ids",
                    "owning_bc_line_names",
                ]
                # Every native row was validated above. Collapse only the
                # perimeter join; the association reader remains lossless.
                duplicate_rows = owners["duplicate_ownership"]
                owners.loc[
                    duplicate_rows, ["bc_line_id", "bc_line_name", "bc_line_type"]
                ] = pd.NA
                owners = owners.drop_duplicates("face_id")
            result = result.merge(
                owners[owner_columns],
                on="face_id",
                how="left",
                validate="one_to_one",
            )
            columns = [
                "mesh_name",
                "face_id",
                "cell0",
                "cell1",
                "interior_cell_id",
                "exterior_cell_id",
                "fp_start_index",
                "fp_end_index",
                "face_length",
                "bc_line_id",
                "bc_line_name",
                "bc_line_type",
                "geometry",
            ]
            if on_duplicate_ownership == "report":
                result["duplicate_ownership"] = result["duplicate_ownership"].eq(True)
                for column in ("owning_bc_line_ids", "owning_bc_line_names"):
                    result[column] = result[column].map(
                        lambda value: value if isinstance(value, list) else []
                    )
                columns += [
                    "duplicate_ownership",
                    "owning_bc_line_ids",
                    "owning_bc_line_names",
                ]
            result = result[columns]
            summary = [
                record
                for record in association.attrs.get("duplicate_ownership", [])
                if record["mesh_name"] == mesh_name
            ]
            if on_duplicate_ownership == "report":
                native_duplicates = association.loc[
                    (association["mesh_name"] == mesh_name)
                    & association["duplicate_ownership"]
                ]
                result.attrs.update(
                    duplicate_ownership=summary,
                    duplicate_face_count=len(summary),
                    duplicate_face_row_count=len(native_duplicates),
                )
            result.attrs.update(
                association_status=association.attrs["association_status"],
                face_ownership_unique=not summary,
                length_source=length_source,
                physical_cell_count=cell_count,
            )
            return result

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mesh_corner_elevations(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        *,
        postprocessing_hdf: Optional[Union[str, Path]] = None,
        source: str = "auto",
        engine: str = "auto",
        ras_object=None,
    ):
        """
        Return stored 2D mesh corner ground elevations with their provenance.

        RASMapper's depth-weighted sloping interpolation uses one static terrain
        elevation per mesh corner (face point). They are not corner water
        surfaces, face water surfaces or node velocities, and enabling more
        hydraulic output variables does not produce them. HEC-RAS stores them in
        two places:

        - ``"geometry"``: ``Geometry/2D Flow Areas/<mesh>/FacePoints Elevation``
          in the geometry or plan HDF, written by 2D hydraulic-table
          preprocessing (HEC-RAS 7.0 and later; absent from 6.x files).
        - ``"mapping_cache"``: ``Results/Unsteady/Output/Output Blocks/Base Output/
          Summary Output/2D Flow Areas/<mesh>/Processed Data/Profile (Horizontal)/
          FacePoint Elevation`` in the result's ``PostProcessing.hdf`` (note the
          singular ``FacePoint``), written by RASMapper when it renders
          depth-weighted maps. It is usually in the plan's output folder,
          ``<project folder>/<plan Short ID>/PostProcessing.hdf``; pass it
          explicitly.

        This method only reads. Values are float32 in ``FacePoints Coordinate``
        row order, bit for bit as stored (NaN payloads and sentinels such as
        -9999 included). It never interpolates, reorders or fills values, and it
        never generates missing elevations from terrain.

        Parameters
        ----------
        hdf_path : Path
            Geometry or plan HDF. It names the meshes and gives each mesh's
            corner count (``FacePoints Coordinate`` rows) and terrain metadata.
        mesh_name : str, optional
            One mesh. When omitted, every 2D flow area is returned.
        postprocessing_hdf : str or Path, optional
            The result's ``PostProcessing.hdf`` mapping cache to consult.
        source : {"auto", "geometry", "mapping_cache"}, default "auto"
            ``"geometry"`` reads only ``hdf_path`` (``postprocessing_hdf`` must be
            omitted). ``"mapping_cache"`` reads only the cache (required); the
            geometry layout is not consulted. ``"auto"`` reads the geometry layout
            and, when given, the cache:

            1. Any candidate that is present but not one float32 value per
               corner makes the result ``"invalid"``.
            2. Both present: they must be bit-identical (result ``"ok"``, values
               from the geometry), otherwise ``"conflict"`` with no values.
            3. Only the geometry: ``"ok"``.
            4. Only the cache: ``"ok"`` unless a staleness check failed
               (``"stale"``, no values).
            5. Neither: ``"missing"``.

            With ``"mapping_cache"`` a cache that fails a staleness check is
            ``"stale"`` with no values.
        engine : {"auto", "h5py", "native"}, default "auto"
            Read backend, as for the other ``HdfMesh`` readers and
            ``RAS_COMMANDER_FAST_HDF``. ``"auto"`` uses the native engine and
            falls back to h5py on any native refusal or failure; ``"h5py"`` uses
            only h5py; ``"native"`` raises
            :class:`~ras_commander.fast_hdf.FastHdfError` instead of falling
            back. Both backends return identical results.
        ras_object : RasPrj, optional
            Project used to resolve a plan number to its HDF.

        Returns
        -------
        MeshCornerElevations or dict[str, MeshCornerElevations]
            One result for ``mesh_name``, else ``{mesh_name: result}`` in mesh
            order. Each result has ``status`` (``"ok"``, ``"missing"``,
            ``"invalid"``, ``"conflict"`` or ``"stale"``), ``values`` (read-only
            float32 array, ``None`` unless ``"ok"``), ``corner_count``,
            ``source`` (the candidate the values come from), ``candidates``
            (every source consulted, each with ``file``, ``dataset``,
            ``status``, ``detail``, dataset ``attributes``, ``terrain``
            metadata and the ``sha256`` of its float32 bytes), ``checks`` and
            ``reason``. ``result.require()`` returns the values or raises
            :class:`CornerElevationError`; ``result.as_dict()`` gives plain data.

        Raises
        ------
        ValueError
            Invalid ``source``/``engine``/argument combination, an unknown
            mesh, or a mesh without ``FacePoints Coordinate``.
        FastHdfError
            Only with ``engine="native"`` (or ``RAS_COMMANDER_FAST_HDF=native``)
            when the native engine is unavailable or refuses the data.

        Notes
        -----
        Staleness: a cache dataset existing does not show it matches the mesh
        and terrain. Each cache that reads successfully gets these ``checks``
        (``passed``, ``failed`` or ``not_checked`` when the evidence is not
        stored):

        - ``corner_count``: one value per corner of ``hdf_path``'s mesh (a
          mismatch makes the cache ``"invalid"``);
        - ``terrain_file``: the cache's ``Terrain Filename`` (relative to the
          cache folder) is the mesh's terrain (relative to ``hdf_path``);
        - ``terrain_date``: the cache's ``Terrain File Date`` equals the date the
          mesh was preprocessed against (mesh ``Terrain File Date``);
        - ``terrain_current``: the terrain file's modification time still equals
          the cache's ``Terrain File Date``;
        - ``cache_after_hdf``: the cache was written after ``hdf_path`` was last
          modified;
        - ``agreement`` (``"auto"`` with both present): bit-identical values.

        Copying a project can change file times and fail the date checks; the
        result then reports a stale cache rather than trusting it.

        Examples
        --------
        >>> result = HdfMesh.get_mesh_corner_elevations("model.p01.hdf", "Perimeter 1")
        >>> elevations = result.require()  # float32, FacePoints Coordinate order
        >>> result.source.file, result.source.dataset, result.source.terrain
        """
        from ._corner_elevations import get_mesh_corner_elevations
        return get_mesh_corner_elevations(
            hdf_path, mesh_name, postprocessing_hdf=postprocessing_hdf,
            source=source, engine=engine)

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_area_attributes(hdf_path: Path) -> pd.DataFrame:
        """
        Return geometry 2D flow area attributes from a HEC-RAS HDF file.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        pd.DataFrame
            A DataFrame containing the 2D flow area attributes with:
            - Index: str - Attribute names (e.g., 'Name', 'Cell Count', 'Face Count')
            - Value: varies - Attribute values (decoded from HDF bytes)
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                d2_flow_area = hdf_file.get("Geometry/2D Flow Areas/Attributes")
                if d2_flow_area is not None and isinstance(d2_flow_area, h5py.Dataset):
                    result = {}
                    # Read the table once, not once per column. If that read fails,
                    # each column below repeats it and fails exactly as before.
                    try:
                        table = read_typed(d2_flow_area)
                    except Exception:
                        table = None
                    for name in d2_flow_area.dtype.names:
                        try:
                            value = (read_typed(d2_flow_area) if table is None else table)[name][()]
                            if isinstance(value, bytes):
                                value = value.decode('utf-8')  # Decode as UTF-8
                            result[name] = value if not isinstance(value, bytes) else value.decode('utf-8')
                        except Exception as e:
                            reraise_required(e)
                            logger.warning(f"Error converting attribute '{name}': {str(e)}")
                    return pd.DataFrame.from_dict(result, orient='index', columns=['Value'])
                else:
                    logger.debug("No 2D Flow Area attributes found or invalid dataset.")
                    return pd.DataFrame()  # Return an empty DataFrame
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading 2D flow area attributes from {hdf_path}: {str(e)}")
            return pd.DataFrame()  # Return an empty DataFrame

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_face_property_tables(hdf_path: Path) -> Dict[str, pd.DataFrame]:
        """
        Extract Face Property Tables for each Face in all 2D Flow Areas.

        Returns elevation-area-wetted perimeter relationships for each face,
        which define the hydraulic properties at different water surface elevations.
        This data is used internally by HEC-RAS for 2D hydraulic computations.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        Dict[str, pd.DataFrame]
            A dictionary where:
            - keys: mesh area names (str)
            - values: DataFrames with columns:
                - Face ID: unique identifier for each face (int)
                - Elevation: water surface elevation (float)
                - Area: face area at that elevation (float)
                - Wetted Perimeter: wetted perimeter length at that elevation (float)
                - Manning's n: Manning's roughness coefficient (float)
            Returns an empty dictionary if no 2D areas exist or if there's an error.
            Returns an empty DataFrame with correct columns for meshes where
            property tables don't exist.

        Notes
        -----
        The HDF path for this data is 'Geometry/2D Flow Areas/{mesh_name}/Faces Area Elevation Info'
        and 'Geometry/2D Flow Areas/{mesh_name}/Faces Area Elevation Values'.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    logger.error(
                        f"No 2D mesh areas found in {hdf_path}; this API "
                        "requires a geometry HDF with 2D Flow Areas."
                    )
                    return {}

                result = {}
                for mesh_name in mesh_area_names:
                    base_path = f"Geometry/2D Flow Areas/{mesh_name}"
                    info_path = f"{base_path}/Faces Area Elevation Info"
                    values_path = f"{base_path}/Faces Area Elevation Values"

                    if info_path not in hdf_file or values_path not in hdf_file:
                        logger.error(
                            f"Face property tables not found for mesh '{mesh_name}'; "
                            "run the geometry preprocessor to create "
                            "'Faces Area Elevation Info' and "
                            "'Faces Area Elevation Values' before using this API."
                        )
                        result[mesh_name] = pd.DataFrame(columns=['Face ID', 'Elevation', 'Area', 'Wetted Perimeter', "Manning's n"])
                        continue

                    area_elevation_info = read_typed(hdf_file[info_path])
                    area_elevation_values = read_typed(hdf_file[values_path])

                    face_data = []
                    for face_id, (start_index, count) in enumerate(area_elevation_info):
                        face_values = area_elevation_values[start_index:start_index+count]
                        for elevation, area, wetted_perimeter, mannings_n in face_values:
                            face_data.append({
                                'Face ID': face_id,
                                'Elevation': float(elevation),
                                'Area': float(area),
                                'Wetted Perimeter': float(wetted_perimeter),
                                "Manning's n": float(mannings_n)
                            })

                    result[mesh_name] = pd.DataFrame(face_data)

                return result

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error extracting face property tables from {hdf_path}: {str(e)}")
            return {}

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mesh_face_hydraulic_properties_at_stage(
        hdf_path: Path,
        mesh_name: str,
        face_ids,
        water_surface,
        unit_system: str = 'us',
    ):
        """
        Interpolate 2D face hydraulic properties at supplied water-surface stages.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.
        mesh_name : str
            2D flow area name.
        face_ids : scalar or array-like
            Face IDs to evaluate.
        water_surface : scalar, 1D array, or 2D array
            Water-surface elevation(s). Scalars are broadcast to every face.
            1D arrays must contain one value per face. 2D arrays are interpreted
            as time-by-face.
        unit_system : str, default 'us'
            ``'us'``/``'customary'`` uses 1.486 in Manning's conveyance;
            ``'metric'``/``'si'`` uses 1.0.

        Returns
        -------
        xarray.Dataset
            Dataset with dimensions ``time`` and ``face_id`` containing:
            ``area``, ``wetted_perimeter``, ``mannings_n``,
            ``hydraulic_radius``, and ``conveyance``.

        Notes
        -----
        This helper is sourced from the geometry preprocessor face property
        tables stored in the geometry HDF. It is therefore a
        geometry-derived/interpolated view of face hydraulic properties, not
        the canonical native unsteady-results calculation path.

        When native face results such as ``Face Area`` or ``Face Manning's n``
        are available in the plan/results HDF, prefer
        ``HdfResultsMesh.get_mesh_faces_timeseries()`` for QAQC and direct
        comparison to native HEC-RAS output. Those values reflect the solver's
        canonical results path, including aggregation from computational time
        steps to output time steps.

        Conveyance is derived from face property tables using:
        ``K = C * A * (A / P) ** (2 / 3) / n``.

        Stages below the lowest tabulated elevation are treated as dry faces
        with zero area, wetted perimeter, hydraulic radius, and conveyance.
        """
        import xarray as xr

        try:
            coefficient = HdfMesh._manning_conveyance_coefficient(unit_system)
            face_id_array = HdfMesh._normalize_face_ids(face_ids)
            water_surface_array = HdfMesh._normalize_face_water_surface(
                water_surface, len(face_id_array)
            )

            face_property_tables = HdfMesh.get_mesh_face_property_tables(hdf_path)
            if mesh_name not in face_property_tables:
                raise ValueError(
                    f"Mesh '{mesh_name}' not found in face property tables. "
                    f"Available meshes: {list(face_property_tables.keys())}"
                )

            face_lookup = HdfMesh._build_face_property_lookup(
                face_property_tables[mesh_name]
            )

            shape = water_surface_array.shape
            area = np.full(shape, np.nan, dtype=float)
            wetted_perimeter = np.full(shape, np.nan, dtype=float)
            mannings_n = np.full(shape, np.nan, dtype=float)
            above_table_stage_count = 0
            above_table_face_ids = set()
            above_table_max_excess = 0.0

            for col_idx, face_id in enumerate(face_id_array):
                face_table = face_lookup.get(int(face_id))
                if face_table is None or face_table.empty:
                    logger.warning(
                        f"No face property table rows found for face {face_id} "
                        f"in mesh '{mesh_name}'"
                    )
                    continue

                max_table_elevation = float(face_table['Elevation'].max())
                face_water_surface = water_surface_array[:, col_idx]
                above_table_mask = (
                    np.isfinite(face_water_surface)
                    & np.isfinite(max_table_elevation)
                    & (face_water_surface > max_table_elevation)
                )
                if above_table_mask.any():
                    above_count = int(above_table_mask.sum())
                    above_table_stage_count += above_count
                    above_table_face_ids.add(int(face_id))
                    max_excess = float(
                        np.max(face_water_surface[above_table_mask] - max_table_elevation)
                    )
                    above_table_max_excess = max(above_table_max_excess, max_excess)

                interpolated = HdfMesh._interpolate_face_property_table(
                    face_table, water_surface_array[:, col_idx]
                )
                area[:, col_idx] = interpolated['area']
                wetted_perimeter[:, col_idx] = interpolated['wetted_perimeter']
                mannings_n[:, col_idx] = interpolated['mannings_n']

            above_table_face_count = len(above_table_face_ids)
            if above_table_stage_count:
                face_preview = sorted(above_table_face_ids)[:10]
                more_faces = ''
                if above_table_face_count > len(face_preview):
                    more_faces = f" and {above_table_face_count - len(face_preview)} more"
                logger.warning(
                    "Water-surface stages exceed the highest face property table "
                    f"elevation for {above_table_stage_count} stage/face value(s) "
                    f"across {above_table_face_count} face(s) in mesh '{mesh_name}'. "
                    "Values above the table are clipped to the highest tabulated "
                    f"face properties; max exceedance is {above_table_max_excess:.3f}. "
                    f"Face IDs: {face_preview}{more_faces}"
                )

            wet_mask = (area > 0) & (wetted_perimeter > 0)
            hydraulic_radius = np.divide(
                area,
                wetted_perimeter,
                out=np.zeros_like(area, dtype=float),
                where=wet_mask,
            )
            hydraulic_radius[~wet_mask & (np.isnan(area) | np.isnan(wetted_perimeter))] = np.nan

            valid_n = np.isfinite(mannings_n) & (mannings_n > 0)
            conveyance = np.divide(
                coefficient * area * np.power(hydraulic_radius, 2.0 / 3.0),
                mannings_n,
                out=np.zeros_like(area, dtype=float),
                where=wet_mask & valid_n,
            )
            conveyance[wet_mask & ~valid_n] = np.nan
            conveyance[np.isnan(area) | np.isnan(wetted_perimeter)] = np.nan

            return xr.Dataset(
                data_vars={
                    'area': (('time', 'face_id'), area),
                    'wetted_perimeter': (('time', 'face_id'), wetted_perimeter),
                    'mannings_n': (('time', 'face_id'), mannings_n),
                    'hydraulic_radius': (('time', 'face_id'), hydraulic_radius),
                    'conveyance': (('time', 'face_id'), conveyance),
                },
                coords={
                    'time': np.arange(water_surface_array.shape[0], dtype=int),
                    'face_id': face_id_array,
                },
                attrs={
                    'mesh_name': mesh_name,
                    'unit_system': unit_system,
                    'manning_conveyance_coefficient': coefficient,
                    'formula': 'K = C * A * (A / P) ** (2 / 3) / n',
                    'source': 'Geometry/2D Flow Areas/<mesh>/Faces Area Elevation',
                    'source_scope': 'geometry_preprocessor',
                    'above_table_stage_count': above_table_stage_count,
                    'above_table_face_count': above_table_face_count,
                    'above_table_max_excess': above_table_max_excess,
                    'above_table_handling': (
                        'Stages above the last tabulated elevation are clipped '
                        'to the highest tabulated face properties and logged as '
                        'a warning.'
                    ),
                    'preferred_native_alternative': (
                        'Use HdfResultsMesh.get_mesh_faces_timeseries() when '
                        "native Face Area or Face Manning's n outputs are "
                        'available in the plan/results HDF.'
                    ),
                    'dry_face_handling': (
                        'Stages below the first tabulated elevation use zero '
                        'area, wetted perimeter, hydraulic radius, and conveyance.'
                    ),
                },
            )

        except Exception as e:
            logger.error(
                f"Error computing face hydraulic properties from {hdf_path}: {str(e)}"
            )
            raise

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_reference_line_internal_faces(
        hdf_path: Path,
        mesh_name: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Return internal mesh faces associated with native HEC-RAS reference lines.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.
        mesh_name : Optional[str], optional
            If provided, return only reference-line faces for this 2D flow area.

        Returns
        -------
        pd.DataFrame
            Rows keyed by reference line and face with columns such as
            ``reference_line_id``, ``profile_name``, ``mesh_name``, ``face_id``,
            ``fp_start_index``, ``fp_end_index``, ``station_start``,
            ``station_end``, ``station_length``, ``face_length``, and
            ``station_fraction`` where source fields are available. Returns an
            empty DataFrame when reference lines or internal faces are absent.
            ``station_fraction`` is the raw HDF-derived fraction and may be
            outside [0, 1] for unusual station data; consumers should validate
            or clip it before using it as a multiplier.
        """
        columns = [
            'reference_line_id',
            'profile_name',
            'mesh_name',
            'face_id',
            'fp_start_index',
            'fp_end_index',
            'station_start',
            'station_end',
            'station_length',
            'face_length',
            'station_fraction',
        ]

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                ref_path = "Geometry/Reference Lines"
                attrs_path = f"{ref_path}/Attributes"
                internal_faces_path = f"{ref_path}/Internal Faces"

                if attrs_path not in hdf_file or internal_faces_path not in hdf_file:
                    return pd.DataFrame(columns=columns)

                attributes = read_typed(hdf_file[attrs_path])
                internal_faces = read_typed(hdf_file[internal_faces_path])
                if len(attributes) == 0 or len(internal_faces) == 0:
                    return pd.DataFrame(columns=columns)

                attr_lookup = HdfMesh._reference_line_attribute_lookup(attributes)
                rows = []
                for face_row in internal_faces:
                    reference_line_id = HdfMesh._get_hdf_row_value(
                        face_row, 'Reference Line ID', default=np.nan
                    )
                    if pd.isna(reference_line_id):
                        continue

                    reference_line_id = int(reference_line_id)
                    attr = attr_lookup.get(reference_line_id, {})
                    row_mesh_name = attr.get('mesh_name') or mesh_name
                    if mesh_name is not None and row_mesh_name != mesh_name:
                        continue

                    station_start = HdfMesh._get_hdf_row_value(
                        face_row, 'Station Start', default=np.nan
                    )
                    station_end = HdfMesh._get_hdf_row_value(
                        face_row, 'Station End', default=np.nan
                    )
                    face_id = HdfMesh._get_hdf_row_value(
                        face_row, 'Face Index', default=np.nan
                    )
                    face_length = HdfMesh._get_face_length(
                        hdf_file, row_mesh_name, face_id
                    )

                    station_length = np.nan
                    if np.isfinite(station_start) and np.isfinite(station_end):
                        station_length = float(station_end) - float(station_start)

                    station_fraction = np.nan
                    if np.isfinite(station_length) and np.isfinite(face_length) and face_length > 0:
                        station_fraction = station_length / face_length

                    rows.append({
                        'reference_line_id': reference_line_id,
                        'profile_name': attr.get('profile_name'),
                        'mesh_name': row_mesh_name,
                        'face_id': HdfMesh._safe_int(face_id),
                        'fp_start_index': HdfMesh._safe_int(HdfMesh._get_hdf_row_value(
                            face_row, 'FP Start Index', default=np.nan
                        )),
                        'fp_end_index': HdfMesh._safe_int(HdfMesh._get_hdf_row_value(
                            face_row, 'FP End Index', default=np.nan
                        )),
                        'station_start': float(station_start) if np.isfinite(station_start) else np.nan,
                        'station_end': float(station_end) if np.isfinite(station_end) else np.nan,
                        'station_length': station_length,
                        'face_length': face_length,
                        'station_fraction': station_fraction,
                    })

                return pd.DataFrame(rows, columns=columns)

        except Exception as e:
            reraise_required(e)
            logger.error(
                f"Error reading reference line internal faces from {hdf_path}: {str(e)}"
            )
            return pd.DataFrame(columns=columns)

    @staticmethod
    def _manning_conveyance_coefficient(unit_system: str) -> float:
        """Return Manning's conveyance coefficient for a supported unit system."""
        normalized = str(unit_system).strip().lower()
        if normalized in {
            'us',
            'u.s.',
            'us customary',
            'u.s. customary',
            'english',
            'customary',
            'imperial',
        }:
            return 1.486
        if normalized in {'metric', 'si'}:
            return 1.0
        raise ValueError(
            "unit_system must be one of 'us', 'customary', 'english', "
            "'metric', or 'si'"
        )

    @staticmethod
    def _normalize_face_ids(face_ids) -> np.ndarray:
        """Normalize scalar or array-like face IDs to a 1D integer array."""
        face_id_array = np.atleast_1d(np.asarray(face_ids))
        if face_id_array.ndim != 1:
            raise ValueError("face_ids must be a scalar or 1D array-like")
        if face_id_array.size == 0:
            raise ValueError("face_ids must contain at least one face ID")
        return face_id_array.astype(int)

    @staticmethod
    def _normalize_face_water_surface(water_surface, face_count: int) -> np.ndarray:
        """Normalize scalar, per-face, or time-by-face stages to a 2D array."""
        water_surface_array = np.asarray(water_surface, dtype=float)
        if water_surface_array.ndim == 0:
            return np.full((1, face_count), float(water_surface_array), dtype=float)
        if water_surface_array.ndim == 1:
            if water_surface_array.size != face_count:
                raise ValueError(
                    "1D water_surface inputs must have one value per face ID "
                    f"({face_count}); got {water_surface_array.size}"
                )
            return water_surface_array.reshape(1, face_count)
        if water_surface_array.ndim == 2:
            if water_surface_array.shape[1] != face_count:
                raise ValueError(
                    "2D water_surface inputs must have shape time-by-face "
                    f"with {face_count} columns; got {water_surface_array.shape}"
                )
            return water_surface_array
        raise ValueError("water_surface must be scalar, 1D per-face, or 2D time-by-face")

    @staticmethod
    def _build_face_property_lookup(face_property_table: pd.DataFrame) -> Dict[int, pd.DataFrame]:
        """Build a per-face lookup with sorted, de-duplicated elevations."""
        if face_property_table.empty:
            return {}

        lookup = {}
        required = ['Face ID', 'Elevation', 'Area', 'Wetted Perimeter', "Manning's n"]
        missing = [col for col in required if col not in face_property_table.columns]
        if missing:
            raise ValueError(f"Face property table is missing columns: {missing}")

        clean_table = face_property_table.dropna(subset=['Face ID', 'Elevation']).copy()
        for face_id, face_df in clean_table.groupby('Face ID'):
            face_df = (
                face_df
                .sort_values('Elevation')
                .groupby('Elevation', as_index=False)
                .last()
                .reset_index(drop=True)
            )
            lookup[int(face_id)] = face_df
        return lookup

    @staticmethod
    def _interpolate_face_property_table(
        face_table: pd.DataFrame,
        water_surface_values: np.ndarray
    ) -> Dict[str, np.ndarray]:
        """Interpolate face area, wetted perimeter, and Manning's n values."""
        elevations = face_table['Elevation'].to_numpy(dtype=float)
        if elevations.size == 0:
            nan_values = np.full_like(water_surface_values, np.nan, dtype=float)
            return {
                'area': nan_values.copy(),
                'wetted_perimeter': nan_values.copy(),
                'mannings_n': nan_values.copy(),
            }

        area_values = face_table['Area'].to_numpy(dtype=float)
        wetted_perimeter_values = face_table['Wetted Perimeter'].to_numpy(dtype=float)
        mannings_n_values = face_table["Manning's n"].to_numpy(dtype=float)

        area = np.interp(
            water_surface_values,
            elevations,
            area_values,
            left=0.0,
            right=area_values[-1],
        )
        wetted_perimeter = np.interp(
            water_surface_values,
            elevations,
            wetted_perimeter_values,
            left=0.0,
            right=wetted_perimeter_values[-1],
        )
        mannings_n = np.interp(
            water_surface_values,
            elevations,
            mannings_n_values,
            left=mannings_n_values[0],
            right=mannings_n_values[-1],
        )

        dry_mask = water_surface_values < elevations[0]
        area[dry_mask] = 0.0
        wetted_perimeter[dry_mask] = 0.0

        return {
            'area': area,
            'wetted_perimeter': wetted_perimeter,
            'mannings_n': mannings_n,
        }

    @staticmethod
    def _reference_line_attribute_lookup(attributes) -> Dict[int, Dict[str, Any]]:
        """Return reference-line names and mesh names keyed by reference-line ID."""
        lookup = {}
        for idx, attr in enumerate(attributes):
            profile_name = HdfMesh._decode_hdf_value(
                HdfMesh._get_hdf_row_value(attr, 'Name', default='')
            )
            mesh_value = HdfMesh._get_first_hdf_row_value(
                attr, ['SA-2D', 'SA/2D', 'mesh_name', 'Mesh Name'], default=None
            )
            lookup[idx] = {
                'profile_name': profile_name,
                'mesh_name': HdfMesh._decode_hdf_value(mesh_value) if mesh_value is not None else None,
            }
        return lookup

    @staticmethod
    def _get_face_length(hdf_file, mesh_name, face_id) -> float:
        """Read a face length from Faces NormalUnitVector and Length when available."""
        if mesh_name is None or not np.isfinite(face_id):
            return np.nan

        normals_path = f"Geometry/2D Flow Areas/{mesh_name}/Faces NormalUnitVector and Length"
        if normals_path not in hdf_file:
            return np.nan

        normals = hdf_file[normals_path]
        face_index = int(face_id)
        if face_index < 0 or face_index >= normals.shape[0] or normals.shape[1] < 3:
            return np.nan
        return float(read_typed(normals, (face_index, 2)))

    @staticmethod
    def _get_first_hdf_row_value(row, names: List[str], default=None):
        """Return the first available named field value from a structured HDF row."""
        for name in names:
            value = HdfMesh._get_hdf_row_value(row, name, default=None)
            if value is not None:
                return value
        return default

    @staticmethod
    def _get_hdf_row_value(row, name: str, default=None):
        """Return a named field from a structured HDF row, or default."""
        dtype_names = getattr(getattr(row, 'dtype', None), 'names', None)
        if dtype_names and name in dtype_names:
            return row[name]
        return default

    @staticmethod
    def _decode_hdf_value(value) -> str:
        """Decode HDF byte/string values with RAS whitespace cleanup."""
        if value is None:
            return None
        try:
            converted = HdfUtils.convert_ras_string(value)
            return converted.strip() if isinstance(converted, str) else converted
        except Exception:
            if isinstance(value, bytes):
                return value.decode('utf-8', errors='ignore').strip()
            return str(value).strip()

    @staticmethod
    def _safe_int(value):
        """Return an int for finite values, otherwise pandas NA."""
        try:
            if pd.isna(value):
                return pd.NA
            return int(value)
        except Exception:
            return pd.NA

    @staticmethod
    @standardize_input(file_type='geom_hdf')
    def get_mesh_cell_property_tables(hdf_path: Path) -> Dict[str, pd.DataFrame]:
        """
        Extract Cell Property Tables for each Cell in all 2D Flow Areas.

        Returns elevation-volume relationships for each cell, which define how
        cell volume changes with water surface elevation. This data is used
        internally by HEC-RAS for 2D hydraulic computations.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file.

        Returns
        -------
        Dict[str, pd.DataFrame]
            A dictionary where:
            - keys: mesh area names (str)
            - values: DataFrames with columns:
                - Cell ID: unique identifier for each cell
                - Elevation: water surface elevation (float)
                - Volume: cell volume at that elevation (float)
            Returns an empty dictionary if no 2D areas exist or if there's an error.

        Notes
        -----
        The HDF path for this data is 'Geometry/2D Flow Areas/{mesh_name}/Cells Volume Elevation Info'
        and 'Geometry/2D Flow Areas/{mesh_name}/Cells Volume Elevation Values'.

        Cell surface area is stored separately in 'Cells Surface Area' dataset (one value per cell),
        not in the elevation-volume table.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    logger.error(
                        f"No 2D mesh areas found in {hdf_path}; this API "
                        "requires a geometry HDF with 2D Flow Areas."
                    )
                    return {}

                result = {}
                for mesh_name in mesh_area_names:
                    base_path = f"Geometry/2D Flow Areas/{mesh_name}"
                    info_path = f"{base_path}/Cells Volume Elevation Info"
                    values_path = f"{base_path}/Cells Volume Elevation Values"

                    if info_path not in hdf_file or values_path not in hdf_file:
                        logger.error(
                            f"Cell volume/elevation tables not found for mesh "
                            f"'{mesh_name}'; run the geometry preprocessor to "
                            "create 'Cells Volume Elevation Info' and "
                            "'Cells Volume Elevation Values' before using this API."
                        )
                        result[mesh_name] = pd.DataFrame(columns=['Cell ID', 'Elevation', 'Volume'])
                        continue

                    cell_elevation_info = read_typed(hdf_file[info_path])
                    cell_elevation_values = read_typed(hdf_file[values_path])

                    cell_data = []
                    for cell_id, (start_index, count) in enumerate(cell_elevation_info):
                        cell_values = cell_elevation_values[start_index:start_index+count]
                        for elevation, volume in cell_values:
                            cell_data.append({
                                'Cell ID': cell_id,
                                'Elevation': float(elevation),
                                'Volume': float(volume),
                            })

                    result[mesh_name] = pd.DataFrame(cell_data)

                return result

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error extracting cell property tables from {hdf_path}: {str(e)}")
            return {}

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def iter_mesh_cell_property_tables(
        hdf_path: Union[Path, str],
        mesh_name: Optional[str] = None,
        *,
        batch_cells: int = 65536,
    ) -> Iterator[Tuple[str, pd.DataFrame]]:
        """Read stored cell elevation-volume rows in bounded cell batches.

        Args:
            hdf_path: Geometry or plan HDF containing the stored geometry.
                Accepts a path string or ``Path``; the file is read only.
            mesh_name: Exact mesh name to read, or ``None`` for all meshes in
                stored inventory order. An absent name yields no batches.
            batch_cells: Positive number of source cells per batch (default
                65536). A single cell's table is indivisible and may contain
                many rows.

        Returns:
            Iterator yielding ``(mesh_name, DataFrame)`` pairs in original cell
            and point order. Nonempty frames have the legacy getter's columns
            and dtypes: ``Cell ID`` (zero-based int64), ``Elevation`` and
            ``Volume`` (float64). Values retain source length/volume units and
            vertical datum; no transformation occurs. Missing datasets yield
            the legacy empty three-column frame; present tables with no rows
            yield its empty frame without columns. Empty cell batches within
            a nonempty mesh are omitted. No HDF or native session remains open
            between yields. Inputs must remain unchanged during iteration.

        Raises:
            ValueError: ``batch_cells`` is not a positive integer, or table
                datasets have an incompatible shape.
            OSError: A source read fails. Other read/backend errors propagate
                rather than returning a silently truncated iterator; required
                native mode preserves ``FastHdfError``.

        Notes:
            Each batch reads only referenced Info/Values ranges through the
            existing backend adapter. Memory scales with its cell tables and
            one indivisible cell, rather than all model rows. The existing
            full-table getter and its return/failure policy are unchanged.
        """
        if (
            isinstance(batch_cells, bool)
            or not isinstance(batch_cells, (int, np.integer))
            or batch_cells < 1
        ):
            raise ValueError("batch_cells must be a positive integer")
        from ._cell_property_batches import _source_file, iter_cell_property_batches

        # The legacy inventory getter deliberately logs ordinary read failures
        # and returns []; a streaming iterator must not disguise them as EOF.
        with _source_file(Path(hdf_path)) as source:
            names = HdfMesh._mesh_area_names(source)
        if mesh_name is not None:
            names = [mesh_name] if mesh_name in names else []
        return iter_cell_property_batches(Path(hdf_path), names, int(batch_cells))

    # =========================================================================
    # Spatial Query Utilities
    # =========================================================================

    @staticmethod
    def find_nearest_face(
        point,
        cell_faces_gdf: 'GeoDataFrame',
        mesh_name: str = None
    ) -> Optional[Tuple[int, float]]:
        """
        Find the nearest mesh cell face to a given point.

        This is useful for locating face elements near a point of interest,
        such as when extracting timeseries data at a specific location.

        Parameters
        ----------
        point : shapely.geometry.Point or tuple
            The query point. Can be a shapely Point or (x, y) tuple.
        cell_faces_gdf : GeoDataFrame
            GeoDataFrame containing cell face geometries, typically from
            get_mesh_cell_faces().
        mesh_name : str, optional
            If provided, filter to only faces in this mesh area.

        Returns
        -------
        Optional[Tuple[int, float]]
            A tuple containing:
            - face_id (int): The ID of the nearest cell face
            - distance (float): The distance to the nearest cell face
            Returns (None, None) if no faces found to search.

        Example
        -------
        >>> cell_faces = HdfMesh.get_mesh_cell_faces(hdf_path)
        >>> face_id, dist = HdfMesh.find_nearest_face((500000, 4000000), cell_faces)
        >>> if face_id is not None:
        ...     print(f"Nearest face: {face_id}, Distance: {dist:.2f}")
        """
        from shapely.geometry import Point

        # Convert tuple to Point if needed
        if isinstance(point, tuple):
            point = Point(point)

        # Filter by mesh_name if provided
        faces = cell_faces_gdf
        if mesh_name is not None:
            faces = faces[faces['mesh_name'] == mesh_name]

        if faces.empty:
            logger.warning("No faces found to search")
            return None, None

        # Calculate distances from point to all faces
        distances = faces.geometry.distance(point)

        # Find the index of minimum distance
        min_idx = distances.idxmin()

        return int(faces.loc[min_idx, 'face_id']), float(distances[min_idx])

    @staticmethod
    def find_nearest_cell(
        point,
        cell_points_gdf: 'GeoDataFrame',
        mesh_name: str = None
    ) -> Optional[Tuple[int, float]]:
        """
        Find the nearest mesh cell center to a given point.

        This is useful for locating cell elements near a point of interest,
        such as when extracting water surface elevations at a specific location.

        Parameters
        ----------
        point : shapely.geometry.Point or tuple
            The query point. Can be a shapely Point or (x, y) tuple.
        cell_points_gdf : GeoDataFrame
            GeoDataFrame containing cell center points, typically from
            get_mesh_cell_points().
        mesh_name : str, optional
            If provided, filter to only cells in this mesh area.

        Returns
        -------
        Optional[Tuple[int, float]]
            A tuple containing:
            - cell_id (int): The ID of the nearest cell
            - distance (float): The distance to the nearest cell center
            Returns (None, None) if no cells found to search.

        Example
        -------
        >>> cell_points = HdfMesh.get_mesh_cell_points(hdf_path)
        >>> cell_id, dist = HdfMesh.find_nearest_cell((500000, 4000000), cell_points)
        >>> if cell_id is not None:
        ...     print(f"Nearest cell: {cell_id}, Distance: {dist:.2f}")
        """
        from shapely.geometry import Point

        # Convert tuple to Point if needed
        if isinstance(point, tuple):
            point = Point(point)

        # Filter by mesh_name if provided
        cells = cell_points_gdf
        if mesh_name is not None:
            cells = cells[cells['mesh_name'] == mesh_name]

        if cells.empty:
            logger.warning("No cells found to search")
            return None, None

        # Calculate distances from point to all cell centers
        distances = cells.geometry.distance(point)

        # Find the index of minimum distance
        min_idx = distances.idxmin()

        return int(cells.loc[min_idx, 'cell_id']), float(distances[min_idx])

    @staticmethod
    def _calculate_line_angle(line) -> float:
        """
        Calculate the bearing angle of a line segment in degrees.

        Parameters
        ----------
        line : shapely.geometry.LineString
            The line geometry to calculate angle for.

        Returns
        -------
        float
            Angle in degrees (0-360).
        """
        from shapely.geometry import LineString

        if isinstance(line, LineString):
            x_diff = line.xy[0][-1] - line.xy[0][0]
            y_diff = line.xy[1][-1] - line.xy[1][0]
        else:
            # Assume it's a tuple of coordinates
            x_diff = line[1][0] - line[0][0]
            y_diff = line[1][1] - line[0][1]

        angle = np.degrees(np.arctan2(y_diff, x_diff))
        return angle % 360 if angle >= 0 else (angle + 360) % 360

    @staticmethod
    def _angle_difference(angle1: float, angle2: float) -> float:
        """
        Calculate minimum angle difference accounting for 180 degree equivalence.

        For face selection, we consider faces perpendicular to the profile line,
        so a face at 0 degrees is equivalent to one at 180 degrees.

        Parameters
        ----------
        angle1 : float
            First angle in degrees.
        angle2 : float
            Second angle in degrees.

        Returns
        -------
        float
            Minimum angle difference in degrees (0-90).
        """
        diff = abs(angle1 - angle2) % 180
        return min(diff, 180 - diff)

    @staticmethod
    def _break_line_into_segments(
        line,
        segment_length: float
    ) -> Tuple[List, List[float]]:
        """
        Break a line into segments of specified length and calculate angles.

        Parameters
        ----------
        line : shapely.geometry.LineString
            The line to break into segments.
        segment_length : float
            Target length for each segment.

        Returns
        -------
        Tuple[List, List[float]]
            A tuple containing:
            - List of segment geometries
            - List of angles for each segment
        """
        from shapely.geometry import LineString

        segments = []
        segment_angles = []

        total_length = line.length
        num_segments = max(1, int(total_length / segment_length))

        for i in range(num_segments):
            start_dist = i * segment_length
            end_dist = min((i + 1) * segment_length, total_length)

            start_point = line.interpolate(start_dist)
            end_point = line.interpolate(end_dist)

            segment = LineString([start_point, end_point])
            segments.append(segment)
            segment_angles.append(HdfMesh._calculate_line_angle(segment))

        return segments, segment_angles

    @staticmethod
    def get_faces_along_profile_line(
        profile_line,
        cell_faces_gdf: 'GeoDataFrame',
        distance_threshold: float = 10.0,
        angle_threshold: float = 60.0,
        mesh_name: str = None,
        order_by_distance: bool = True
    ) -> 'GeoDataFrame':
        """
        Get mesh cell faces that align with a profile line.

        This function finds faces that are:
        1. Within a distance threshold of the profile line
        2. Oriented perpendicular to the profile line (within angle threshold)

        This is useful for extracting cross-sectional flow data along a
        transect or profile line.

        Parameters
        ----------
        profile_line : shapely.geometry.LineString
            The profile line to find faces along.
        cell_faces_gdf : GeoDataFrame
            GeoDataFrame containing cell face geometries, typically from
            get_mesh_cell_faces().
        distance_threshold : float, default 10.0
            Maximum distance from profile line to include a face.
        angle_threshold : float, default 60.0
            Maximum angle deviation from perpendicular (degrees).
            A value of 90 would include faces parallel to the profile.
        mesh_name : str, optional
            If provided, filter to only faces in this mesh area.
        order_by_distance : bool, default True
            If True, order faces by distance along the profile line.

        Returns
        -------
        GeoDataFrame
            A GeoDataFrame containing selected faces with additional columns:
            - distance_along_profile: Distance from profile start
            - angle_to_profile: Angle deviation from perpendicular

        Example
        -------
        >>> from shapely.geometry import LineString
        >>> profile = LineString([(500000, 4000000), (501000, 4000000)])
        >>> cell_faces = HdfMesh.get_mesh_cell_faces(hdf_path)
        >>> profile_faces = HdfMesh.get_faces_along_profile_line(
        ...     profile, cell_faces, distance_threshold=15, angle_threshold=45
        ... )
        >>> print(f"Found {len(profile_faces)} faces along profile")
        """
        # Filter by mesh_name if provided
        faces = cell_faces_gdf.copy()
        if mesh_name is not None:
            faces = faces[faces['mesh_name'] == mesh_name]

        if faces.empty:
            logger.warning("No faces found to search")
            return faces

        # Break profile line into segments for angle comparison
        segments, segment_angles = HdfMesh._break_line_into_segments(
            profile_line, distance_threshold
        )

        # Find faces that match criteria
        selected_indices = set()
        face_angles = {}

        for face_idx, face_row in faces.iterrows():
            face_geom = face_row.geometry
            face_angle = HdfMesh._calculate_line_angle(face_geom)

            # Check each profile segment
            for segment, segment_angle in zip(segments, segment_angles):
                # Check distance
                if face_geom.distance(segment) <= distance_threshold:
                    # Check angle (perpendicular = 90 degree difference)
                    # We want faces perpendicular to profile, so target is segment_angle + 90
                    perpendicular_angle = (segment_angle + 90) % 360
                    angle_diff = HdfMesh._angle_difference(face_angle, perpendicular_angle)

                    if angle_diff <= angle_threshold:
                        selected_indices.add(face_idx)
                        face_angles[face_idx] = angle_diff
                        break

        # Create result GeoDataFrame
        if not selected_indices:
            logger.debug("No faces found along profile line with given thresholds")
            result = faces.iloc[0:0].copy()  # Empty GeoDataFrame with same structure
            result['distance_along_profile'] = []
            result['angle_to_profile'] = []
            return result

        result = faces.loc[list(selected_indices)].copy()

        # Calculate distance along profile for each face
        result['distance_along_profile'] = result.geometry.apply(
            lambda g: profile_line.project(g.centroid)
        )
        result['angle_to_profile'] = result.index.map(face_angles)

        # Order by distance along profile if requested
        if order_by_distance:
            result = result.sort_values('distance_along_profile').reset_index(drop=True)

        logger.debug(f"Found {len(result)} faces along profile line")
        return result

    @staticmethod
    def combine_faces_to_linestring(
        faces_gdf: 'GeoDataFrame',
        order_column: str = 'distance_along_profile'
    ) -> Optional[Any]:
        """
        Combine ordered faces into a single LineString.

        This is useful for creating a continuous line from selected profile faces.

        Parameters
        ----------
        faces_gdf : GeoDataFrame
            GeoDataFrame of faces to combine, should be ordered.
        order_column : str, default 'distance_along_profile'
            Column to use for ordering faces.

        Returns
        -------
        Optional[shapely.geometry.LineString]
            A LineString combining all face geometries, or None if faces_gdf is empty
            or fewer than 2 coordinates found.
        """
        from shapely.geometry import LineString

        if faces_gdf.empty:
            return None

        # Ensure ordered
        if order_column in faces_gdf.columns:
            faces_gdf = faces_gdf.sort_values(order_column)

        coords = []
        for _, face in faces_gdf.iterrows():
            face_coords = list(face.geometry.coords)
            if not coords:
                # First face - add all coordinates
                coords.extend(face_coords)
            else:
                # Subsequent faces - add only if not duplicate
                for coord in face_coords:
                    if coord != coords[-1]:
                        coords.append(coord)

        if len(coords) < 2:
            return None

        return LineString(coords)

    # =========================================================================
    # Sloped Interpolation Topology
    # =========================================================================

    @staticmethod
    @standardize_input(file_type='plan_hdf')
    def get_mesh_sloped_topology(
        hdf_path: Path,
        mesh_name: str = None
    ) -> Dict[str, Any]:
        """
        Extract all mesh topology needed for sloped water surface interpolation.

        This function performs a single HDF read to extract all geometric and
        topological data required for RASMapper's "Sloped (Cell Corners)"
        water surface rasterization algorithm.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS plan HDF file.
        mesh_name : str, optional
            Name of the specific mesh area to extract. If None, uses the first
            mesh area found.

        Returns
        -------
        Dict[str, Any]
            Dictionary containing all topology data:

            - 'mesh_name': str - Name of the mesh area
            - 'n_cells': int - Number of cells
            - 'n_faces': int - Number of faces
            - 'n_facepoints': int - Number of facepoints (vertices)

            Coordinates:
            - 'cell_centers': ndarray (n_cells, 2) float64 - Cell center X, Y
            - 'facepoint_coords': ndarray (n_facepoints, 2) float64 - Vertex X, Y

            Minimum elevations:
            - 'cell_min_elev': ndarray (n_cells,) float32 - Min terrain per cell
            - 'face_min_elev': ndarray (n_faces,) float32 - Min terrain per face

            Face connectivity:
            - 'face_cells': ndarray (n_faces, 2) int32 - [cell_a, cell_b] per face
              (-1 indicates perimeter/boundary)
            - 'face_facepoints': ndarray (n_faces, 2) int32 - [fp_a, fp_b] per face

            Facepoint-to-face connectivity (CSR-like):
            - 'facepoint_face_info': ndarray (n_facepoints, 2) int32 - [start, count]
            - 'facepoint_face_values': ndarray (n_connections, 2) int32 - [face_idx, orientation]

            Cell-to-face connectivity (CSR-like):
            - 'cell_face_info': ndarray (n_cells, 2) int32 - [start, count]
            - 'cell_face_values': ndarray (n_connections, 2) int32 - [face_idx, orientation]

        Notes
        -----
        The CSR-like format for variable-length connectivity uses:
        - info array: [start_index, count] per element
        - values array: actual connections, accessed as values[start:start+count]

        The orientation value indicates which side of the face the element is on:
        - 0: "a" side (first cell in face_cells)
        - 1: "b" side (second cell in face_cells)

        Example
        -------
        ```python
        >>> topology = HdfMesh.get_mesh_sloped_topology(plan_hdf_path)
        >>> print(f"Mesh: {topology['mesh_name']}")
        >>> print(f"Cells: {topology['n_cells']}, Faces: {topology['n_faces']}")
        >>>
        >>> # Access faces connected to facepoint 0
        >>> start, count = topology['facepoint_face_info'][0]
        >>> connected_faces = topology['facepoint_face_values'][start:start+count, 0]
        ```
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Get mesh area names
                mesh_area_names = HdfMesh.get_mesh_area_names(hdf_path)
                if not mesh_area_names:
                    logger.error(
                        f"No 2D mesh areas found in {hdf_path}; this API "
                        "requires a geometry HDF with 2D Flow Areas."
                    )
                    return {}

                # Select mesh
                if mesh_name is None:
                    mesh_name = mesh_area_names[0]
                    if len(mesh_area_names) > 1:
                        logger.info(f"Multiple meshes found, using first: {mesh_name}")
                elif mesh_name not in mesh_area_names:
                    logger.error(f"Mesh '{mesh_name}' not found. Available: {mesh_area_names}")
                    return {}

                base_path = f"Geometry/2D Flow Areas/{mesh_name}"

                # Read all datasets in single file context
                cell_centers = read_typed(hdf_file[f"{base_path}/Cells Center Coordinate"])
                cell_min_elev = read_typed(hdf_file[f"{base_path}/Cells Minimum Elevation"])
                cell_face_info = read_typed(hdf_file[f"{base_path}/Cells Face and Orientation Info"])
                cell_face_values = read_typed(hdf_file[f"{base_path}/Cells Face and Orientation Values"])

                face_min_elev = read_typed(hdf_file[f"{base_path}/Faces Minimum Elevation"])
                face_cells = read_typed(hdf_file[f"{base_path}/Faces Cell Indexes"])
                face_facepoints = read_typed(hdf_file[f"{base_path}/Faces FacePoint Indexes"])

                facepoint_coords = read_typed(hdf_file[f"{base_path}/FacePoints Coordinate"])
                facepoint_face_info = read_typed(hdf_file[f"{base_path}/FacePoints Face and Orientation Info"])
                facepoint_face_values = read_typed(hdf_file[f"{base_path}/FacePoints Face and Orientation Values"])

                # Build result dictionary
                return {
                    # Metadata
                    'mesh_name': mesh_name,
                    'n_cells': len(cell_centers),
                    'n_faces': len(face_cells),
                    'n_facepoints': len(facepoint_coords),

                    # Coordinates
                    'cell_centers': cell_centers,
                    'facepoint_coords': facepoint_coords,

                    # Minimum elevations
                    'cell_min_elev': cell_min_elev,
                    'face_min_elev': face_min_elev,

                    # Face connectivity
                    'face_cells': face_cells,
                    'face_facepoints': face_facepoints,

                    # Facepoint-to-face connectivity (CSR-like)
                    'facepoint_face_info': facepoint_face_info,
                    'facepoint_face_values': facepoint_face_values,

                    # Cell-to-face connectivity (CSR-like)
                    'cell_face_info': cell_face_info,
                    'cell_face_values': cell_face_values,
                }

        except KeyError as e:
            logger.error(f"Missing required dataset in {hdf_path}: {e}")
            return {}
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading sloped topology from {hdf_path}: {e}")
            return {}

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mannings_calibration_table(hdf_path: Path) -> Optional[pd.DataFrame]:
        """Retrieve the Manning's n calibration table from a HEC-RAS geometry HDF file.

        Reads the compound dataset at
        ``Geometry/Land Cover (Manning's n)/Calibration Table`` which contains
        land cover names, base Manning's n values, and per-region calibration
        factors.

        Args:
            hdf_path: Path to the HEC-RAS geometry HDF file.

        Returns:
            A DataFrame with columns for each field in the calibration table
            (land cover name, base Manning's n, and one column per calibration
            region), or ``None`` if the dataset does not exist.

        Example
        -------
        >>> df = HdfMesh.get_mannings_calibration_table("model.g01.hdf")
        >>> print(df.columns.tolist()[:3])
        ['Land Cover Name', "Base Manning's n Value", ...]
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                table_path = "Geometry/Land Cover (Manning's n)/Calibration Table"
                if table_path not in hdf_file:
                    logger.error(
                        f"No Manning's n calibration table found in {hdf_path}; "
                        "create Manning's n calibration regions before using "
                        "this API."
                    )
                    return None

                data = read_typed(hdf_file[table_path])

                df_dict = {}
                for field_name in data.dtype.names:
                    values = data[field_name]
                    if values.dtype.kind == 'S':
                        values = [v.decode('utf-8').strip() for v in values]
                    df_dict[field_name] = values

                return pd.DataFrame(df_dict)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading Manning's n calibration table from {hdf_path}: {str(e)}")
            return None

    # -------------------------------------------------------------------------
    # Write API: Face Property Tables (Manning's n vs Elevation)
    # -------------------------------------------------------------------------

    _LINUX_TMP_HDF_PATTERN = re.compile(
        r"\.p\d+\.tmp\.hdf$",
        re.IGNORECASE,
    )
    _LINUX_TMP_HDF_FILE_TYPE = "HEC-RAS Results"
    _LINUX_TMP_HDF_FILE_VERSIONS = frozenset({
        "HEC-RAS 7.0 April 2026", "HEC-RAS 7.0.1 June 2026",
        "HEC-RAS 7.0.2 October 2026",
    })
    _LINUX_TMP_EXPERIMENTAL_NOTICE = (
        "EXPERIMENTAL / NOT RECOMMENDED FOR PRODUCTION OR OTHER "
        "NON-EXPERIMENTAL USE. HEC-RAS 7.0 April 2026 is qualified for "
        "the Windows-preprocess/Linux-solve workflow. HEC-RAS 7.0.1 June "
        "2026 and 7.0.2 October 2026 are qualified for temporary-HDF schema "
        "and write/readback only; their Linux solves after mutation are untested; "
        "all other versions and workflows are untested."
    )
    _FACE_PROPERTY_COLUMNS = (
        "Elevation",
        "Area",
        "Wetted Perimeter",
        "Manning's n",
    )

    @staticmethod
    def _decode_hdf_attr(value: Any) -> str:
        """Decode a scalar HDF attribute used by write-role guards."""
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").strip("\x00")
        if hasattr(value, "decode"):
            return value.decode("utf-8", errors="replace").strip("\x00")
        return str(value).strip("\x00")

    @staticmethod
    def _require_linux_tmp_write_acknowledgement(
        acknowledge_unsupported: bool,
    ) -> None:
        """Require an explicit acknowledgement before direct HDF mutation."""
        if not acknowledge_unsupported:
            raise RuntimeError(
                f"{HdfMesh._LINUX_TMP_EXPERIMENTAL_NOTICE} Direct "
                "face-property HDF writes require "
                "acknowledge_unsupported=True."
            )
        logger.warning(HdfMesh._LINUX_TMP_EXPERIMENTAL_NOTICE)

    @staticmethod
    def _validate_linux_tmp_face_table_schema(
        hdf_file: h5py.File,
        hdf_path: Path,
        mesh_name: str,
    ) -> Tuple[str, str, np.ndarray, np.ndarray]:
        """Validate exact qualified versions and the temporary-result schema."""
        if not HdfMesh._LINUX_TMP_HDF_PATTERN.search(hdf_path.name):
            raise ValueError(
                "Direct face-property writes accept only filenames matching "
                "'*.p##.tmp.hdf'."
            )

        file_type = HdfMesh._decode_hdf_attr(hdf_file.attrs.get("File Type"))
        file_version = HdfMesh._decode_hdf_attr(
            hdf_file.attrs.get("File Version")
        )
        if file_type != HdfMesh._LINUX_TMP_HDF_FILE_TYPE:
            raise ValueError(
                "Linux temporary-HDF role guard requires root "
                f"File Type={HdfMesh._LINUX_TMP_HDF_FILE_TYPE!r}; "
                f"observed {file_type!r}."
            )
        if file_version not in HdfMesh._LINUX_TMP_HDF_FILE_VERSIONS:
            raise ValueError(
                "Linux temporary-HDF version guard requires root "
                f"File Version in {sorted(HdfMesh._LINUX_TMP_HDF_FILE_VERSIONS)!r}; "
                f"observed {file_version!r}."
            )
        if "Geometry" not in hdf_file:
            raise ValueError("Temporary result HDF is missing /Geometry.")
        complete = HdfMesh._decode_hdf_attr(
            hdf_file["Geometry"].attrs.get("Complete Geometry")
        )
        if complete.lower() != "true":
            raise ValueError(
                "Temporary result HDF must have Complete Geometry=True before "
                "face-property writes."
            )

        base_path = f"Geometry/2D Flow Areas/{mesh_name}"
        info_path = f"{base_path}/Faces Area Elevation Info"
        values_path = f"{base_path}/Faces Area Elevation Values"
        facepoints_path = f"{base_path}/Faces FacePoint Indexes"
        for dataset_path in (info_path, values_path, facepoints_path):
            if dataset_path not in hdf_file:
                raise KeyError(
                    f"Required face-table dataset is missing: "
                    f"{dataset_path}"
                )
            if not isinstance(hdf_file[dataset_path], h5py.Dataset):
                raise ValueError(
                    f"Expected an HDF dataset at {dataset_path!r}."
                )

        old_info = hdf_file[info_path][()]
        old_values = hdf_file[values_path][()]
        facepoints = hdf_file[facepoints_path]
        if (
            old_info.ndim != 2
            or old_info.shape[1] != 2
            or old_info.shape[0] == 0
            or old_info.dtype.kind not in "iu"
        ):
            raise ValueError(
                f"{info_path} must be a nonempty integer (N, 2) dataset."
            )
        if (
            old_values.ndim != 2
            or old_values.shape[1] != 4
            or old_values.shape[0] == 0
            or old_values.dtype.kind not in "f"
        ):
            raise ValueError(
                f"{values_path} must be a nonempty floating-point (M, 4) "
                "dataset."
            )
        if (
            facepoints.ndim != 2
            or facepoints.shape[0] != old_info.shape[0]
            or facepoints.shape[1] < 2
            or facepoints.dtype.kind not in "iu"
        ):
            raise ValueError(
                f"{facepoints_path} must be an integer dataset with one row "
                "per face."
            )

        starts = old_info[:, 0].astype(np.int64, copy=False)
        counts = old_info[:, 1].astype(np.int64, copy=False)
        if np.any(starts < 0) or np.any(counts <= 0):
            raise ValueError(
                "Face property-table starts must be nonnegative and counts "
                "must be positive."
            )
        expected_starts = np.concatenate(
            ([0], np.cumsum(counts[:-1], dtype=np.int64))
        )
        if not np.array_equal(starts, expected_starts):
            raise ValueError(
                "Faces Area Elevation Info is not contiguous from row zero."
            )
        if int(starts[-1] + counts[-1]) != old_values.shape[0]:
            raise ValueError(
                "Face property-table Info rows do not cover the Values "
                "dataset exactly."
            )
        HdfMesh._validate_face_property_values(
            old_values,
            context="existing face property tables",
            info=old_info,
        )
        return info_path, values_path, old_info, old_values

    @staticmethod
    def _validate_face_property_values(
        values: np.ndarray,
        *,
        context: str,
        info: Optional[np.ndarray] = None,
    ) -> None:
        """Require finite hydraulic values and nonnegative physical columns."""
        values = np.asarray(values)
        if values.ndim != 2 or values.shape[1] != 4 or values.shape[0] == 0:
            raise ValueError(f"{context} must be a nonempty (N, 4) array.")
        if not np.isfinite(values).all():
            raise ValueError(f"{context} contains NaN or infinite values.")
        if np.any(values[:, 1:] < 0):
            raise ValueError(
                f"{context} contains negative Area, Wetted Perimeter, or "
                "Manning's n values."
            )
        if info is None:
            if values.shape[0] > 1 and not np.all(np.diff(values[:, 0]) > 0):
                raise ValueError(
                    f"{context} elevations must be strictly increasing."
                )
            return
        for face_id, (start, count) in enumerate(info):
            elevations = values[int(start): int(start + count), 0]
            if elevations.size > 1 and not np.all(np.diff(elevations) > 0):
                raise ValueError(
                    f"{context} face {face_id} elevations must be strictly "
                    "increasing."
                )

    @staticmethod
    def _normalize_linux_tmp_face_ids(
        face_ids: Optional[List[int]],
        num_faces: int,
    ) -> Optional[List[int]]:
        """Normalize face IDs and fail closed on duplicates or bounds errors."""
        if face_ids is None:
            return None
        normalized: List[int] = []
        seen = set()
        for value in face_ids:
            if isinstance(value, (bool, np.bool_)):
                raise ValueError(f"Face ID must be an integer, got {value!r}.")
            try:
                face_id = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Face ID must be an integer, got {value!r}."
                ) from exc
            if isinstance(value, (float, np.floating)) and not float(
                value
            ).is_integer():
                raise ValueError(f"Face ID must be an integer, got {value!r}.")
            if face_id < 0 or face_id >= num_faces:
                raise ValueError(
                    f"Face ID {face_id} out of range; expected 0-"
                    f"{num_faces - 1}."
                )
            if face_id in seen:
                raise ValueError(f"Duplicate face ID: {face_id}.")
            seen.add(face_id)
            normalized.append(face_id)
        return normalized

    @staticmethod
    def _create_linux_tmp_hdf_backup(hdf_path: Path) -> Path:
        """Create a unique full-file backup immediately before a direct write."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        unique_suffix = uuid4().hex[:8]
        backup_path = hdf_path.with_name(
            f"{hdf_path.stem}.pre-write.{timestamp}_{unique_suffix}.bak.hdf"
        )
        shutil.copy2(hdf_path, backup_path)
        logger.debug(
            "Backed up guarded Linux temporary HDF: %s",
            backup_path,
        )
        return backup_path

    @staticmethod
    @log_call
    def write_linux_tmp_face_property_tables(
        hdf_path: Union[str, Path],
        mesh_name: str,
        face_tables: Mapping[int, pd.DataFrame],
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Path:
        """Write face tables to a guarded HEC-RAS Linux ``.tmp.hdf``.

        Warning:
            EXPERIMENTAL. Not recommended for production or any other
            non-experimental use. HEC-RAS 7.0 April 2026 is qualified for the
            Windows-preprocess/Linux-solve workflow. HEC-RAS 7.0.1 June 2026
            and 7.0.2 October 2026 are qualified for temporary-HDF schema and
            write/readback only; their Linux solves after mutation are untested.
            All other versions and workflows are untested.

        This API is limited to the proven two-phase workflow: preprocess a plan
        into ``*.p##.tmp.hdf``, modify that temporary result, then pass it to
        ``RasCmdr.compute_plan_linux()``. The exact root file role/version,
        mesh schema, face IDs, and hydraulic values are checked before a unique
        full-file backup is created. The file is reopened after writing for
        exact Info/Values readback verification.

        ``pin_tables=True`` only sets the mesh ``Pinned`` metadata attribute.
        It does not protect edits from Windows HEC-RAS preprocessing.

        Args:
            hdf_path: Qualified HEC-RAS ``*.p##.tmp.hdf`` path.
            mesh_name: Exact 2D flow-area name.
            face_tables: Face ID to DataFrame mapping. Required columns are
                ``Elevation``, ``Area``, ``Wetted Perimeter``, and
                ``Manning's n``.
            pin_tables: Set the informational ``Pinned`` attribute after the
                table write.
            acknowledge_unsupported: Must be explicitly ``True``.

        Returns:
            Path to the full-file pre-write backup.
        """
        HdfMesh._require_linux_tmp_write_acknowledgement(
            acknowledge_unsupported
        )
        hdf_path = Path(hdf_path)
        if not hdf_path.exists():
            raise FileNotFoundError(hdf_path)
        if not isinstance(face_tables, Mapping) or not face_tables:
            raise ValueError("face_tables must be a nonempty mapping.")

        base_path = f"Geometry/2D Flow Areas/{mesh_name}"
        with h5py.File(hdf_path, "r") as hdf_file:
            (
                info_path,
                values_path,
                old_info,
                old_values,
            ) = HdfMesh._validate_linux_tmp_face_table_schema(
                hdf_file,
                hdf_path,
                mesh_name,
            )
            old_info_ds = hdf_file[info_path]
            old_values_ds = hdf_file[values_path]
            num_faces = old_info.shape[0]
            info_attrs = dict(old_info_ds.attrs)
            values_attrs = dict(old_values_ds.attrs)

        normalized_ids = HdfMesh._normalize_linux_tmp_face_ids(
            list(face_tables),
            num_faces,
        )
        normalized_tables: Dict[int, np.ndarray] = {}
        for original_id, face_id in zip(face_tables, normalized_ids or []):
            table = face_tables[original_id]
            if not isinstance(table, pd.DataFrame):
                raise TypeError(
                    f"Face {face_id} table must be a pandas DataFrame."
                )
            missing = [
                column
                for column in HdfMesh._FACE_PROPERTY_COLUMNS
                if column not in table.columns
            ]
            if missing:
                raise ValueError(
                    f"Face {face_id} table missing columns: {missing}"
                )
            try:
                rows = table.loc[
                    :,
                    list(HdfMesh._FACE_PROPERTY_COLUMNS),
                ].to_numpy(dtype=float)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Face {face_id} table contains nonnumeric values."
                ) from exc
            HdfMesh._validate_face_property_values(
                rows,
                context=f"face {face_id} replacement table",
            )
            normalized_tables[face_id] = rows.astype(
                old_values.dtype,
                copy=False,
            )

        new_face_slices = []
        for face_id in range(num_faces):
            if face_id in normalized_tables:
                new_face_slices.append(normalized_tables[face_id])
            else:
                start, count = old_info[face_id]
                new_face_slices.append(
                    old_values[int(start): int(start + count)]
                )

        new_values = np.vstack(new_face_slices).astype(
            old_values.dtype,
            copy=False,
        )
        new_info = np.zeros((num_faces, 2), dtype=old_info.dtype)
        offset = 0
        for face_id, face_slice in enumerate(new_face_slices):
            new_info[face_id, 0] = offset
            new_info[face_id, 1] = len(face_slice)
            offset += len(face_slice)
        HdfMesh._validate_face_property_values(
            new_values,
            context="rewritten face property tables",
            info=new_info,
        )

        # Creation kwargs depend on the final shapes, so reopen read-only after
        # constructing the replacement arrays.
        with h5py.File(hdf_path, "r") as hdf_file:
            info_create_kwargs = HdfMesh._dataset_create_kwargs(
                hdf_file[info_path],
                new_shape=new_info.shape,
            )
            values_create_kwargs = HdfMesh._dataset_create_kwargs(
                hdf_file[values_path],
                new_shape=new_values.shape,
            )

        backup_path = HdfMesh._create_linux_tmp_hdf_backup(hdf_path)
        try:
            with h5py.File(hdf_path, "r+") as hdf_file:
                del hdf_file[info_path]
                del hdf_file[values_path]

                ds_info = hdf_file.create_dataset(
                    info_path,
                    data=new_info,
                    **info_create_kwargs,
                )
                for key, value in info_attrs.items():
                    ds_info.attrs[key] = value

                ds_values = hdf_file.create_dataset(
                    values_path,
                    data=new_values,
                    **values_create_kwargs,
                )
                for key, value in values_attrs.items():
                    ds_values.attrs[key] = value

                if pin_tables:
                    hdf_file[base_path].attrs["Pinned"] = np.bool_(True)

            with h5py.File(hdf_path, "r") as hdf_file:
                (
                    _,
                    _,
                    observed_info,
                    observed_values,
                ) = HdfMesh._validate_linux_tmp_face_table_schema(
                    hdf_file,
                    hdf_path,
                    mesh_name,
                )
                if not np.array_equal(observed_info, new_info):
                    raise RuntimeError(
                        "Faces Area Elevation Info failed exact readback."
                    )
                if not np.array_equal(observed_values, new_values):
                    raise RuntimeError(
                        "Faces Area Elevation Values failed exact readback."
                    )
                if pin_tables and not bool(
                    hdf_file[base_path].attrs.get("Pinned", False)
                ):
                    raise RuntimeError(
                        "Mesh Pinned attribute failed readback."
                    )
        except Exception as exc:
            raise RuntimeError(
                "Guarded face-property write failed. Restore the full-file "
                f"backup at {backup_path}: {exc}"
            ) from exc

        logger.info(
            "Wrote guarded face property tables for %d faces in mesh %r "
            "(%d total rows); backup=%s",
            len(normalized_tables),
            mesh_name,
            new_values.shape[0],
            backup_path,
        )
        return backup_path

    @staticmethod
    @log_call
    def set_mesh_face_property_tables(
        hdf_path: Union[str, Path],
        mesh_name: str,
        face_tables: Dict[int, pd.DataFrame],
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> None:
        """Deprecated wrapper for :meth:`write_linux_tmp_face_property_tables`."""
        warnings.warn(
            "HdfMesh.set_mesh_face_property_tables() is deprecated; use "
            "write_linux_tmp_face_property_tables(). The compatibility name "
            "is retained through v1.1.x and will be removed no earlier than "
            "v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        HdfMesh.write_linux_tmp_face_property_tables(
            hdf_path,
            mesh_name,
            face_tables,
            pin_tables=pin_tables,
            acknowledge_unsupported=acknowledge_unsupported,
        )

    @staticmethod
    def _dataset_create_kwargs(
        dataset: h5py.Dataset,
        new_shape: Optional[Tuple[int, ...]] = None,
    ) -> Dict[str, Any]:
        """
        Return creation keyword arguments needed to recreate an HDF dataset.

        HEC-RAS geometry and preprocessed plan HDF datasets can use chunking,
        compression, filters, fill values, and unlimited dimensions. Preserve
        those properties when rewriting face property tables so solver-facing
        files keep their original HDF layout.
        """
        kwargs: Dict[str, Any] = {}

        if dataset.chunks is not None:
            chunks = dataset.chunks
            if new_shape is not None:
                chunks = tuple(
                    min(chunk_dim, shape_dim)
                    for chunk_dim, shape_dim in zip(chunks, new_shape)
                )
            kwargs["chunks"] = chunks
        if dataset.maxshape is not None:
            maxshape = dataset.maxshape
            if new_shape is not None:
                maxshape = tuple(
                    None if max_dim is None else max(max_dim, shape_dim)
                    for max_dim, shape_dim in zip(maxshape, new_shape)
                )
            kwargs["maxshape"] = maxshape
        if dataset.compression is not None:
            kwargs["compression"] = dataset.compression
        if dataset.compression_opts is not None:
            kwargs["compression_opts"] = dataset.compression_opts
        if dataset.shuffle:
            kwargs["shuffle"] = True
        if dataset.fletcher32:
            kwargs["fletcher32"] = True
        if dataset.scaleoffset is not None:
            kwargs["scaleoffset"] = dataset.scaleoffset
        if dataset.fillvalue is not None:
            kwargs["fillvalue"] = dataset.fillvalue

        return kwargs

    @staticmethod
    @log_call
    def extend_linux_tmp_face_property_tables(
        hdf_path: Union[str, Path],
        mesh_name: str,
        extension_elevation: float,
        mannings_n_func: Callable[[float, float], float],
        elevation_step: float = 0.5,
        face_ids: Optional[List[int]] = None,
        polygon=None,
        region_name: Optional[str] = None,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Dict[str, Any]:
        """
        Extend guarded Linux temporary face tables to higher elevations.

        For each target face, appends rows from the current table maximum up
        to ``extension_elevation``. Area is extrapolated above the terrain
        maximum using the native face length when available, falling back to
        the last Wetted Perimeter value. Wetted Perimeter is held at the last
        tabulated value. Manning's n at each new elevation is computed via
        ``mannings_n_func``.

        .. warning::
            EXPERIMENTAL. Not recommended for production or any other
            non-experimental use. Tested only with HEC-RAS 7.0 April 2026 in
            the workflow below; all other versions and workflows are untested.
            Edits are overwritten by the Windows HEC-RAS geometry preprocessor
            on the next plan execution. The tested Linux two-phase workflow is:
            (1) preprocess on Windows via
            ``RasPreprocess.preprocess_plan()`` to generate the ``.tmp.hdf``,
            (2) apply edits to the ``.tmp.hdf``, (3) execute with
            ``RasCmdr.compute_plan_linux()``. This is an undocumented and
            unsupported method of injecting modified HDF inputs into the
            solver and may produce erroneous results.

        Parameters
        ----------
        hdf_path : Union[str, Path]
            Guarded HEC-RAS 7.0 ``*.p##.tmp.hdf`` result artifact.
        mesh_name : str
            Name of the 2D flow area.
        extension_elevation : float
            Target maximum elevation for the extended tables.
        mannings_n_func : Callable[[float, float], float]
            Function ``(depth, base_n) -> n`` where *depth* is the water
            depth above the face's minimum elevation and *base_n* is the
            Manning's n from the last existing table row.
        elevation_step : float, default 0.5
            Elevation increment between new rows.
        face_ids : Optional[List[int]]
            List of face IDs to extend. ``None`` extends all faces whose
            current maximum is below ``extension_elevation``.
        polygon : shapely Polygon/MultiPolygon or GeoDataFrame, optional
            If provided and ``face_ids`` is None, only extend faces whose
            midpoint falls within this polygon.
        region_name : str, optional
            If provided and ``face_ids`` is None, only extend faces within
            the named Manning's n calibration region from the geometry HDF.
            Precedence: ``face_ids`` > ``region_name`` > ``polygon``.
        pin_tables : bool, default True
            Pin tables after modification.

        Returns
        -------
        Dict[str, Any]
            Structured mutation report with ``rows_added``,
            ``faces_modified``, ``total_rows_added``, and ``backup_path``.
        """
        HdfMesh._require_linux_tmp_write_acknowledgement(
            acknowledge_unsupported
        )
        hdf_path = Path(hdf_path)
        base_path = f"Geometry/2D Flow Areas/{mesh_name}"
        info_path = f"{base_path}/Faces Area Elevation Info"
        values_path = f"{base_path}/Faces Area Elevation Values"

        if not np.isfinite(extension_elevation):
            raise ValueError("extension_elevation must be finite")
        if not np.isfinite(elevation_step) or elevation_step <= 0:
            raise ValueError("elevation_step must be finite and positive")

        with h5py.File(hdf_path, "r") as hdf_file:
            (
                _,
                _,
                old_info,
                _,
            ) = HdfMesh._validate_linux_tmp_face_table_schema(
                hdf_file,
                hdf_path,
                mesh_name,
            )
        num_faces = old_info.shape[0]
        explicit_face_ids = HdfMesh._normalize_linux_tmp_face_ids(
            face_ids,
            num_faces,
        )

        resolved = HdfMesh._resolve_face_ids(
            hdf_path,
            mesh_name,
            explicit_face_ids,
            polygon,
            region_name,
        )

        with h5py.File(str(hdf_path), 'r') as hdf_file:
            old_info = hdf_file[info_path][()]
            old_values = hdf_file[values_path][()]
            normals_path = f"{base_path}/Faces NormalUnitVector and Length"
            face_lengths = (
                hdf_file[normals_path][:, 2]
                if normals_path in hdf_file and hdf_file[normals_path].shape[1] >= 3
                else None
            )

        if resolved is None:
            face_ids_to_extend = list(range(num_faces))
        else:
            face_ids_to_extend = HdfMesh._normalize_linux_tmp_face_ids(
                list(resolved),
                num_faces,
            ) or []

        modified_tables: Dict[int, pd.DataFrame] = {}
        rows_added: Dict[int, int] = {}

        for fid in face_ids_to_extend:
            start, count = old_info[fid]
            face_vals = old_values[start:start + count]

            max_elev = face_vals[-1, 0]
            if max_elev >= extension_elevation:
                continue

            min_elev = face_vals[0, 0]
            last_area = face_vals[-1, 1]
            last_wp = face_vals[-1, 2]
            base_n = face_vals[-1, 3]
            top_width = last_wp
            if face_lengths is not None and fid < len(face_lengths):
                face_length = float(face_lengths[fid])
                if np.isfinite(face_length) and face_length > 0:
                    top_width = face_length

            new_rows = []

            def _build_extended_row(elev):
                depth_above_max = elev - max_elev
                new_area = last_area + top_width * depth_above_max
                new_wp = last_wp
                total_depth = elev - min_elev
                new_n = mannings_n_func(total_depth, base_n)
                return [elev, new_area, new_wp, new_n]

            elev = max_elev + elevation_step
            while elev <= extension_elevation + 1e-6:
                new_rows.append(_build_extended_row(elev))
                elev += elevation_step

            if not new_rows or new_rows[-1][0] < extension_elevation - 1e-6:
                new_rows.append(_build_extended_row(extension_elevation))

            if not new_rows:
                continue

            combined = np.vstack([face_vals, np.array(new_rows, dtype=np.float32)])
            df = pd.DataFrame(combined, columns=['Elevation', 'Area', 'Wetted Perimeter', "Manning's n"])
            modified_tables[fid] = df
            rows_added[fid] = len(new_rows)

        backup_path = None
        if modified_tables:
            backup_path = HdfMesh.write_linux_tmp_face_property_tables(
                hdf_path,
                mesh_name,
                modified_tables,
                pin_tables=pin_tables,
                acknowledge_unsupported=True,
            )

        logger.info(
            f"Extended {len(rows_added)} face tables in mesh '{mesh_name}', "
            f"total rows added: {sum(rows_added.values())}"
        )
        return {
            "rows_added": rows_added,
            "faces_modified": len(rows_added),
            "total_rows_added": sum(rows_added.values()),
            "backup_path": backup_path,
        }

    @staticmethod
    @log_call
    def extend_face_property_tables(
        hdf_path: Union[str, Path],
        mesh_name: str,
        extension_elevation: float,
        mannings_n_func: Callable[[float, float], float],
        elevation_step: float = 0.5,
        face_ids: Optional[List[int]] = None,
        polygon=None,
        region_name: Optional[str] = None,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Dict[int, int]:
        """Deprecated wrapper for guarded Linux temporary-table extension."""
        warnings.warn(
            "HdfMesh.extend_face_property_tables() is deprecated; use "
            "extend_linux_tmp_face_property_tables(). The compatibility name "
            "is retained through v1.1.x and will be removed no earlier than "
            "v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        report = HdfMesh.extend_linux_tmp_face_property_tables(
            hdf_path,
            mesh_name,
            extension_elevation,
            mannings_n_func,
            elevation_step=elevation_step,
            face_ids=face_ids,
            polygon=polygon,
            region_name=region_name,
            pin_tables=pin_tables,
            acknowledge_unsupported=acknowledge_unsupported,
        )
        return report["rows_added"]

    @staticmethod
    @log_call
    def transform_linux_tmp_face_mannings_n(
        hdf_path: Union[str, Path],
        mesh_name: str,
        mannings_n_func: Callable[[float, float, float], float],
        face_ids: Optional[List[int]] = None,
        polygon=None,
        region_name: Optional[str] = None,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Dict[str, Any]:
        """Transform Manning's n in guarded Linux temporary face tables.

        Preserves Elevation, Area, and Wetted Perimeter columns. Only the
        Manning's n column is recomputed.

        .. warning::
            EXPERIMENTAL. Not recommended for production or any other
            non-experimental use. Tested only with HEC-RAS 7.0 April 2026 in
            the workflow below; all other versions and workflows are untested.
            Edits are overwritten by the Windows HEC-RAS geometry preprocessor
            on the next plan execution. The tested Linux two-phase workflow is:
            (1) preprocess on Windows via
            ``RasPreprocess.preprocess_plan()`` to generate the ``.tmp.hdf``,
            (2) apply edits to the ``.tmp.hdf``, (3) execute with
            ``RasCmdr.compute_plan_linux()``. This is an undocumented and
            unsupported method of injecting modified HDF inputs into the
            solver and may produce erroneous results.

        Parameters
        ----------
        hdf_path : Union[str, Path]
            Guarded HEC-RAS 7.0 ``*.p##.tmp.hdf`` result artifact.
        mesh_name : str
            Name of the 2D flow area.
        mannings_n_func : Callable[[float, float, float], float]
            Function ``(elevation, depth, current_n) -> new_n`` where
            *elevation* is the row elevation, *depth* is elevation minus
            the face minimum elevation, and *current_n* is the existing
            Manning's n value.
        face_ids : Optional[List[int]]
            Faces to modify. ``None`` modifies all faces.
        polygon : shapely Polygon/MultiPolygon or GeoDataFrame, optional
            If provided and ``face_ids`` is None, only modify faces whose
            midpoint falls within this polygon.
        region_name : str, optional
            If provided and ``face_ids`` is None, only modify faces within
            the named Manning's n calibration region from the geometry HDF.
            Precedence: ``face_ids`` > ``region_name`` > ``polygon``.
        pin_tables : bool, default True
            Pin tables after modification.

        Returns
        -------
        Dict[str, Any]
            Structured mutation report with ``faces_modified`` and the
            full-file ``backup_path``.
        """
        HdfMesh._require_linux_tmp_write_acknowledgement(
            acknowledge_unsupported
        )
        hdf_path = Path(hdf_path)

        with h5py.File(hdf_path, "r") as hdf_file:
            (
                _,
                _,
                old_info,
                old_values,
            ) = HdfMesh._validate_linux_tmp_face_table_schema(
                hdf_file,
                hdf_path,
                mesh_name,
            )
        num_faces = old_info.shape[0]
        explicit_face_ids = HdfMesh._normalize_linux_tmp_face_ids(
            face_ids,
            num_faces,
        )
        resolved = HdfMesh._resolve_face_ids(
            hdf_path,
            mesh_name,
            explicit_face_ids,
            polygon,
            region_name,
        )

        if resolved is None:
            target_ids = list(range(num_faces))
        else:
            target_ids = HdfMesh._normalize_linux_tmp_face_ids(
                list(resolved),
                num_faces,
            ) or []

        modified_tables: Dict[int, pd.DataFrame] = {}

        for fid in target_ids:
            start, count = old_info[fid]
            face_vals = old_values[start:start + count].copy()

            min_elev = face_vals[0, 0]
            for i in range(count):
                elev = float(face_vals[i, 0])
                depth = elev - float(min_elev)
                current_n = float(face_vals[i, 3])
                face_vals[i, 3] = mannings_n_func(elev, depth, current_n)

            df = pd.DataFrame(
                face_vals,
                columns=HdfMesh._FACE_PROPERTY_COLUMNS,
            )
            modified_tables[fid] = df

        backup_path = None
        if modified_tables:
            backup_path = HdfMesh.write_linux_tmp_face_property_tables(
                hdf_path,
                mesh_name,
                modified_tables,
                pin_tables=pin_tables,
                acknowledge_unsupported=True,
            )

        logger.info(f"Modified Manning's n for {len(modified_tables)} faces in mesh '{mesh_name}'")
        return {
            "faces_modified": len(modified_tables),
            "backup_path": backup_path,
        }

    @staticmethod
    @log_call
    def set_face_mannings_n_values(
        hdf_path: Union[str, Path],
        mesh_name: str,
        mannings_n_func: Callable[[float, float, float], float],
        face_ids: Optional[List[int]] = None,
        polygon=None,
        region_name: Optional[str] = None,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> int:
        """Deprecated wrapper for guarded Linux temporary Manning transforms."""
        warnings.warn(
            "HdfMesh.set_face_mannings_n_values() is deprecated; use "
            "transform_linux_tmp_face_mannings_n(). The compatibility name "
            "is retained through v1.1.x and will be removed no earlier than "
            "v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        report = HdfMesh.transform_linux_tmp_face_mannings_n(
            hdf_path,
            mesh_name,
            mannings_n_func,
            face_ids=face_ids,
            polygon=polygon,
            region_name=region_name,
            pin_tables=pin_tables,
            acknowledge_unsupported=acknowledge_unsupported,
        )
        return report["faces_modified"]

    @staticmethod
    @log_call
    def sample_linux_tmp_face_mannings_n_from_landcover_curves(
        hdf_path: Union[str, Path],
        mesh_name: str,
        curves: pd.DataFrame,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        face_ids: Optional[List[int]] = None,
        sample_spacing: float = 10.0,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Dict[str, Any]:
        """Sample land-cover curves into guarded Linux temporary face tables.

        The land-cover raster is sampled along each target face. For each face
        table elevation, class-specific roughness values are interpolated by
        depth and combined with an equal-class power mean (exponent 1.5).
        Repeated samples do not add weight: this is a class-presence heuristic,
        not fraction-, length-, area-, or conveyance-weighted roughness.
        Faces outside the raster or containing only nodata retain their original
        values.

        .. warning::
            EXPERIMENTAL. Not recommended for production or any other
            non-experimental use. Tested only with HEC-RAS 7.0 April 2026 in
            the workflow below; all other versions and workflows are untested.
            Edits are overwritten by the Windows HEC-RAS geometry preprocessor
            on the next plan execution. The tested Linux two-phase workflow is:
            (1) preprocess on Windows via
            ``RasPreprocess.preprocess_plan()`` to generate the ``.tmp.hdf``,
            (2) apply edits to the ``.tmp.hdf``, (3) execute with
            ``RasCmdr.compute_plan_linux()``. This is an undocumented and
            unsupported method of injecting modified HDF inputs into the
            solver and may produce erroneous results.

        Parameters
        ----------
        hdf_path : Union[str, Path]
            Guarded HEC-RAS 7.0 ``*.p##.tmp.hdf`` result artifact.
        mesh_name : str
            Name of the 2D flow area.
        curves : pd.DataFrame
            Depth-varying roughness curves with ``pixel_value``, ``depth``, and
            ``mannings_n`` columns.
        landcover_hdf_path : Optional[Union[str, Path]]
            Land-cover HDF path. The sidecar ``.tif`` raster is sampled.
        face_ids : Optional[List[int]]
            Faces to recompute. ``None`` recomputes all faces with sampled
            land-cover classes.
        sample_spacing : float, default 10.0
            Maximum spacing for additional samples along each face.
        pin_tables : bool, default True
            Pin tables after modification.

        Returns
        -------
        Dict[str, Any]
            Structured mutation report with ``faces_modified`` and the
            full-file ``backup_path``.
        """
        HdfMesh._require_linux_tmp_write_acknowledgement(
            acknowledge_unsupported
        )
        if landcover_hdf_path is None:
            raise ValueError("landcover_hdf_path is required")
        if not np.isfinite(sample_spacing) or sample_spacing <= 0:
            raise ValueError("sample_spacing must be finite and positive")

        import rasterio

        hdf_path = Path(hdf_path)
        with h5py.File(hdf_path, "r") as hdf_file:
            (
                _,
                _,
                old_info,
                _,
            ) = HdfMesh._validate_linux_tmp_face_table_schema(
                hdf_file,
                hdf_path,
                mesh_name,
            )
            hdf_projection = HdfMesh._decode_hdf_attr(
                hdf_file.attrs.get("Projection")
            )
        num_faces = old_info.shape[0]
        explicit_face_ids = HdfMesh._normalize_linux_tmp_face_ids(
            face_ids,
            num_faces,
        )

        landcover_hdf_path = Path(landcover_hdf_path)
        landcover_tif_path = landcover_hdf_path.with_suffix(".tif")
        if not landcover_tif_path.exists():
            candidates = sorted(
                landcover_hdf_path.parent.glob(f"{landcover_hdf_path.stem}*.tif")
            )
            if not candidates:
                raise FileNotFoundError(
                    f"Land cover TIF not found for {landcover_hdf_path}"
                )
            landcover_tif_path = candidates[0]

        required = {"pixel_value", "depth", "mannings_n"}
        missing = required - set(curves.columns)
        if missing:
            raise ValueError(f"curves missing columns: {sorted(missing)}")
        try:
            curve_values = curves.loc[
                :,
                ["pixel_value", "depth", "mannings_n"],
            ].to_numpy(dtype=float)
        except (TypeError, ValueError) as exc:
            raise ValueError("curves columns must be numeric.") from exc
        if curve_values.size == 0:
            raise ValueError("curves must contain at least one row.")
        if not np.isfinite(curve_values).all():
            raise ValueError("curves contains NaN or infinite values.")
        if np.any(curve_values[:, 0] < 0):
            raise ValueError("curves pixel_value values must be nonnegative.")
        if not np.all(curve_values[:, 0] == np.floor(curve_values[:, 0])):
            raise ValueError("curves pixel_value values must be integers.")
        if np.any(curve_values[:, 1:] < 0):
            raise ValueError(
                "curves depth and mannings_n values must be nonnegative."
            )

        curve_lookup = {}
        for pixel_value, group in curves.groupby("pixel_value"):
            group = group.sort_values("depth")
            depths = group["depth"].to_numpy(dtype=float)
            mannings_values = group["mannings_n"].to_numpy(dtype=float)
            if depths.size > 1 and not np.all(np.diff(depths) > 0):
                raise ValueError(
                    f"curves depths for pixel_value {pixel_value!r} must be "
                    "strictly increasing."
                )
            curve_lookup[int(pixel_value)] = (depths, mannings_values)

        face_tables_by_mesh = HdfMesh.get_mesh_face_property_tables(hdf_path)
        if mesh_name not in face_tables_by_mesh:
            raise KeyError(f"Face property tables not found for mesh '{mesh_name}'")
        face_tables = face_tables_by_mesh[mesh_name]

        faces_gdf = HdfMesh.get_mesh_cell_faces(hdf_path)
        if faces_gdf.empty:
            return {
                "faces_modified": 0,
                "backup_path": None,
            }
        faces_gdf = faces_gdf[faces_gdf["mesh_name"] == mesh_name]

        if explicit_face_ids is None:
            target_ids = sorted(face_tables["Face ID"].astype(int).unique())
        else:
            target_ids = explicit_face_ids

        def _line_sample_points(line):
            points = list(line.coords)
            if line.length > sample_spacing:
                distance = sample_spacing
                while distance < line.length:
                    points.append(line.interpolate(distance).coords[0])
                    distance += sample_spacing
            return points

        modified_tables: Dict[int, pd.DataFrame] = {}
        with rasterio.open(landcover_tif_path) as src:
            if src.crs is None:
                raise ValueError("Land-cover raster has no CRS.")
            if not hdf_projection:
                raise ValueError(
                    "Temporary result HDF has no root Projection attribute."
                )
            try:
                hdf_crs = rasterio.crs.CRS.from_wkt(hdf_projection)
            except Exception as exc:
                raise ValueError(
                    "Temporary result HDF Projection is not valid WKT."
                ) from exc
            if hdf_crs != src.crs:
                raise ValueError(
                    "Land-cover raster CRS does not match the temporary "
                    "result HDF Projection."
                )
            nodata = src.nodata
            for fid in target_ids:
                face_rows = faces_gdf[faces_gdf["face_id"].astype(int) == fid]
                if face_rows.empty:
                    continue

                sample_points = _line_sample_points(face_rows.iloc[0].geometry)
                sampled_classes = set()
                for sample in src.sample(sample_points):
                    if len(sample) == 0:
                        continue
                    value = sample[0]
                    if nodata is not None and value == nodata:
                        continue
                    pixel_value = int(value)
                    if pixel_value in curve_lookup:
                        sampled_classes.add(pixel_value)

                if not sampled_classes:
                    continue

                face_table = face_tables[
                    face_tables["Face ID"].astype(int) == fid
                ].copy()
                if face_table.empty:
                    continue

                min_elev = float(face_table["Elevation"].min())
                updated = face_table[
                    ['Elevation', 'Area', 'Wetted Perimeter', "Manning's n"]
                ].copy()
                for idx, row in updated.iterrows():
                    depth = float(row["Elevation"]) - min_elev
                    n_values = []
                    for pixel_value in sorted(sampled_classes):
                        depths, mannings_values = curve_lookup[pixel_value]
                        n_values.append(
                            float(np.interp(depth, depths, mannings_values))
                        )
                    updated.at[idx, "Manning's n"] = float(
                        np.mean(np.power(n_values, 1.5)) ** (1.0 / 1.5)
                    )

                modified_tables[fid] = updated

        backup_path = None
        if modified_tables:
            backup_path = HdfMesh.write_linux_tmp_face_property_tables(
                hdf_path,
                mesh_name,
                modified_tables,
                pin_tables=pin_tables,
                acknowledge_unsupported=True,
            )

        logger.info(
            f"Recomputed face Manning's n for {len(modified_tables)} faces "
            f"in mesh '{mesh_name}'"
        )
        return {
            "faces_modified": len(modified_tables),
            "backup_path": backup_path,
        }

    @staticmethod
    @log_call
    def recompute_face_mannings_n_from_landcover_curves(
        hdf_path: Union[str, Path],
        mesh_name: str,
        curves: pd.DataFrame,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        face_ids: Optional[List[int]] = None,
        sample_spacing: float = 10.0,
        pin_tables: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> int:
        """Deprecated wrapper for the equal-class Linux temporary-table API."""
        warnings.warn(
            "HdfMesh.recompute_face_mannings_n_from_landcover_curves() is "
            "deprecated; use "
            "sample_linux_tmp_face_mannings_n_from_landcover_curves(). This "
            "method is not conveyance-weighted. The compatibility name is "
            "retained through v1.1.x and will be removed no earlier than "
            "v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        report = HdfMesh.sample_linux_tmp_face_mannings_n_from_landcover_curves(
            hdf_path,
            mesh_name,
            curves,
            landcover_hdf_path=landcover_hdf_path,
            face_ids=face_ids,
            sample_spacing=sample_spacing,
            pin_tables=pin_tables,
            acknowledge_unsupported=acknowledge_unsupported,
        )
        return report["faces_modified"]

    @staticmethod
    @log_call
    def set_mesh_pinned_attribute(
        hdf_path: Union[str, Path],
        mesh_name: str,
        pinned: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> Path:
        """Set or clear guarded Linux temporary-HDF ``Pinned`` metadata.

        Warning:
            EXPERIMENTAL. Not recommended for production or any other
            non-experimental use. HEC-RAS 7.0 April 2026 is qualified for the
            Windows-preprocess/Linux-solve workflow. HEC-RAS 7.0.1 June 2026
            and 7.0.2 October 2026 are qualified for temporary-HDF schema and
            write/readback only; their Linux solves after mutation are untested.
            All other versions and workflows are untested.

        ``Pinned`` is informational metadata that may be recognized by
        RASMapper. It is ignored by Windows HEC-RAS preprocessing and does not
        protect modified face tables. This method therefore accepts only the
        guarded 7.0 Linux two-phase ``*.p##.tmp.hdf`` role, requires explicit
        acknowledgement, creates a full-file backup, and verifies readback.

        Returns:
            Path to the full-file pre-write backup.
        """
        HdfMesh._require_linux_tmp_write_acknowledgement(
            acknowledge_unsupported
        )
        hdf_path = Path(hdf_path)
        if not hdf_path.exists():
            raise FileNotFoundError(hdf_path)
        group_path = f"Geometry/2D Flow Areas/{mesh_name}"

        with h5py.File(hdf_path, "r") as hdf_file:
            HdfMesh._validate_linux_tmp_face_table_schema(
                hdf_file,
                hdf_path,
                mesh_name,
            )

        backup_path = HdfMesh._create_linux_tmp_hdf_backup(hdf_path)
        try:
            with h5py.File(hdf_path, "r+") as hdf_file:
                group = hdf_file[group_path]
                if pinned:
                    group.attrs["Pinned"] = np.bool_(True)
                elif "Pinned" in group.attrs:
                    del group.attrs["Pinned"]

            with h5py.File(hdf_path, "r") as hdf_file:
                HdfMesh._validate_linux_tmp_face_table_schema(
                    hdf_file,
                    hdf_path,
                    mesh_name,
                )
                group = hdf_file[group_path]
                if pinned and not bool(group.attrs.get("Pinned", False)):
                    raise RuntimeError("Mesh Pinned attribute failed readback.")
                if not pinned and "Pinned" in group.attrs:
                    raise RuntimeError(
                        "Mesh Pinned attribute was not removed on readback."
                    )
        except Exception as exc:
            raise RuntimeError(
                "Guarded Pinned-attribute write failed. Restore the full-file "
                f"backup at {backup_path}: {exc}"
            ) from exc

        action = "Pinned" if pinned else "Unpinned"
        logger.info(
            "%s informational metadata for mesh %r; backup=%s",
            action,
            mesh_name,
            backup_path,
        )
        return backup_path

    @staticmethod
    @log_call
    def pin_property_tables(
        hdf_path: Union[str, Path],
        mesh_name: str,
        pinned: bool = True,
        *,
        acknowledge_unsupported: bool = False,
    ) -> None:
        """Deprecated wrapper for :meth:`set_mesh_pinned_attribute`."""
        warnings.warn(
            "HdfMesh.pin_property_tables() is deprecated; use "
            "set_mesh_pinned_attribute(). The Pinned attribute is "
            "informational and does not protect tables from Windows "
            "preprocessing. The compatibility name is retained through "
            "v1.1.x and will be removed no earlier than v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        HdfMesh.set_mesh_pinned_attribute(
            hdf_path,
            mesh_name,
            pinned=pinned,
            acknowledge_unsupported=acknowledge_unsupported,
        )

    # -------------------------------------------------------------------------
    # Spatial Filtering: Polygon Mask for Selective Face Application
    # -------------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_face_ids_in_polygon(
        hdf_path: Union[str, Path],
        mesh_name: str,
        polygon,
        method: str = 'midpoint',
    ) -> List[int]:
        """
        Return face IDs whose geometry falls within a polygon boundary.

        Parameters
        ----------
        hdf_path : Union[str, Path]
            Path to the HEC-RAS geometry HDF file (.g##.hdf).
        mesh_name : str
            Name of the 2D flow area / mesh.
        polygon : shapely.geometry.Polygon, shapely.geometry.MultiPolygon, or GeoDataFrame
            The masking polygon. If a GeoDataFrame is provided, all
            geometries are unioned into a single polygon.
        method : str, default 'midpoint'
            How to test each face against the polygon:
            - ``'midpoint'``: face midpoint must be within the polygon
            - ``'any_vertex'``: at least one face vertex must be within

        Returns
        -------
        List[int]
            Sorted list of face IDs (0-indexed) that satisfy the spatial filter.
        """
        from geopandas import GeoDataFrame
        from shapely import prepare
        from shapely.geometry import MultiPolygon, Point
        from shapely.ops import unary_union

        if isinstance(polygon, GeoDataFrame):
            polygon = unary_union(polygon.geometry)
        if isinstance(polygon, MultiPolygon):
            pass
        prepare(polygon)

        faces_gdf = HdfMesh.get_mesh_cell_faces(hdf_path)
        if faces_gdf.empty:
            return []

        faces_gdf = faces_gdf[faces_gdf['mesh_name'] == mesh_name]
        if faces_gdf.empty:
            return []

        matching_ids = []

        if method == 'midpoint':
            for _, row in faces_gdf.iterrows():
                mid = row.geometry.interpolate(0.5, normalized=True)
                if polygon.contains(mid):
                    matching_ids.append(int(row['face_id']))
        elif method == 'any_vertex':
            for _, row in faces_gdf.iterrows():
                coords = list(row.geometry.coords)
                if any(polygon.contains(Point(c)) for c in coords):
                    matching_ids.append(int(row['face_id']))
        else:
            raise ValueError(f"method must be 'midpoint' or 'any_vertex', got '{method}'")

        logger.debug(
            f"Found {len(matching_ids)} faces in polygon "
            f"(mesh '{mesh_name}', method='{method}')"
        )
        return sorted(matching_ids)

    @staticmethod
    @log_call
    def get_face_ids_in_calibration_region(
        hdf_path: Union[str, Path],
        mesh_name: str,
        region_name: str,
        method: str = 'midpoint',
    ) -> List[int]:
        """
        Return face IDs within a named Manning's n calibration region.

        Reads the calibration region polygon from the geometry HDF via
        ``HdfLandCover.get_mannings_region_polygons()`` and delegates
        to ``get_face_ids_in_polygon()``.

        Parameters
        ----------
        hdf_path : Union[str, Path]
            Path to the HEC-RAS geometry HDF file (.g##.hdf).
        mesh_name : str
            Name of the 2D flow area / mesh.
        region_name : str
            Name of the calibration region as defined in RASMapper GUI.
        method : str, default 'midpoint'
            Spatial test method (see ``get_face_ids_in_polygon``).

        Returns
        -------
        List[int]
            Sorted list of face IDs within the named calibration region.

        Raises
        ------
        ValueError
            If the named region is not found in the geometry HDF.
        """
        from .HdfLandCover import HdfLandCover

        regions_gdf = HdfLandCover.get_mannings_region_polygons(hdf_path)
        if regions_gdf.empty:
            raise ValueError(
                f"No Manning's n calibration regions found in '{hdf_path}'"
            )

        match = regions_gdf[regions_gdf['Name'] == region_name]
        if match.empty:
            available = regions_gdf['Name'].tolist()
            raise ValueError(
                f"Calibration region '{region_name}' not found. "
                f"Available regions: {available}"
            )

        region_polygon = match.geometry.iloc[0]

        return HdfMesh.get_face_ids_in_polygon(
            hdf_path, mesh_name, region_polygon, method=method
        )

    @staticmethod
    def _resolve_face_ids(
        hdf_path: Union[str, Path],
        mesh_name: str,
        face_ids: Optional[List[int]],
        polygon=None,
        region_name: Optional[str] = None,
        method: str = 'midpoint',
    ) -> Optional[List[int]]:
        """
        Resolve face_ids from explicit list, region_name, or polygon.

        Precedence: face_ids > region_name > polygon > None (all faces).
        """
        if face_ids is not None:
            return face_ids
        if region_name is not None:
            return HdfMesh.get_face_ids_in_calibration_region(
                hdf_path, mesh_name, region_name, method=method
            )
        if polygon is not None:
            return HdfMesh.get_face_ids_in_polygon(
                hdf_path, mesh_name, polygon, method=method
            )
        return None
