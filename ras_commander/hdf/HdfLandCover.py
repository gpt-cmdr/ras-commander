"""
HdfLandCover - Final Manning's N Computation from Land Cover and Calibration Regions

This module computes the resolved per-pixel or per-cell Manning's n values
accounting for all override layers:
1. Base land cover table (from land cover .hdf file)
2. Calibration region overrides (from geometry HDF)
3. Preprocessed per-cell values (from geometry HDF after preprocessing)

Two approaches are provided:
- Cell-based: Read preprocessed per-cell values from geometry HDF (fast, authoritative)
- Raster-based: Compute from source layers with full rasterization (exportable, no preprocessing needed)

All methods are static. Do not instantiate.

Platform:
    Cross-platform for HDF reading; raster export requires rasterio.

Example:
    from ras_commander.hdf import HdfLandCover

    # Read preprocessed per-cell Manning's n (what HEC-RAS uses)
    df = HdfLandCover.get_preprocessed_mannings_n("project.g01.hdf")

    # Read the calibration table (base + all region overrides)
    cal = HdfLandCover.get_mannings_calibration_table("project.g01.hdf")
"""

import os
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Union

import h5py
import numpy as np
import pandas as pd

if TYPE_CHECKING:
    import geopandas as gpd

    from .._landcover_native import LandCoverSanitizationResult

from ..Decorators import log_call, standardize_input
from ..LoggingConfig import get_logger
from .HdfBase import HdfBase
from .HdfUtils import HdfUtils
from ..fast_hdf import read_attr, read_typed, reraise_required

logger = get_logger(__name__)


def _path_name(path: Union[str, Path]) -> str:
    """Return a concise path label for default log messages."""
    path = Path(path)
    return path.name or str(path)


def _materially_distinct(values: np.ndarray, tolerance: float) -> np.ndarray:
    """Collapse floating-point noise while preserving hydraulic differences."""
    finite = np.asarray(values, dtype=np.float64).reshape(-1)
    finite = finite[np.isfinite(finite)]
    if finite.size == 0:
        return np.array([], dtype=np.float64)
    ordered = np.sort(finite)
    distinct = [float(ordered[0])]
    for value in ordered[1:]:
        if abs(float(value) - distinct[-1]) > tolerance:
            distinct.append(float(value))
    return np.asarray(distinct, dtype=np.float64)


class HdfLandCover:
    """
    Final Manning's n computation from land cover, base values, and calibration regions.

    Provides two access patterns:
    - **Preprocessed cell values**: Read the exact per-cell n-values that HEC-RAS
      computed during geometry preprocessing (fast, authoritative).
    - **Raster composition**: Combine base land cover raster + calibration table +
      region polygons to produce the full-resolution Final Manning's N raster
      (exportable, enables before/after comparison).

    All methods are static - call directly without instantiation:
        HdfLandCover.get_preprocessed_mannings_n("project.g01.hdf")
    """

    # ---- Phase 1: Cell-Level Readers (preprocessed values) ----

    @staticmethod
    @log_call
    def audit_final_mannings_n(
        hdf_path: Union[str, Path],
        mesh_name: Optional[str] = None,
        tolerance: float = 1.0e-4,
        minimum_distinct_values: int = 2,
        expected_values: Optional[List[float]] = None,
        require_complete_geometry: bool = True,
        raise_on_failure: bool = True,
        ras_object: Any = None,
        minimum_cell_distinct_values: Optional[int] = None,
        expected_cell_values: Optional[List[float]] = None,
        minimum_face_distinct_values: Optional[int] = None,
        expected_face_values: Optional[List[float]] = None,
    ) -> pd.DataFrame:
        """Audit the final Manning values embedded by HEC-RAS.

        This reads the solver-owned geometry copied into either a geometry HDF
        or a plan-result HDF. HEC-RAS 5.x is validated from column four of
        ``Faces Area Elevation Values``; 6.x and newer are also validated from
        ``Cells Center Manning's n``. Values closer than ``tolerance`` are
        treated as the same class, preventing floating-point noise around one
        default value from masquerading as spatial diversity.

        Args:
            hdf_path: Explicit ``.g##.hdf`` or ``.p##.hdf`` path.
            mesh_name: Optional 2D flow-area name.
            tolerance: Minimum difference between materially distinct values.
            minimum_distinct_values: Backward-compatible required number of
                face Manning values.
            expected_values: Backward-compatible values that must appear in
                the face array within tolerance.
            require_complete_geometry: Require HEC-RAS's ``Complete Geometry``
                attribute to be true. Disable only for an explicit intermediate
                geometry-HDF diagnostic.
            raise_on_failure: Raise ``RuntimeError`` if any selected area fails.
            ras_object: Reserved for API consistency.
            minimum_cell_distinct_values: Optional required number of cell-
                center Manning values. Use this to validate the solver's
                ``Cells Center Manning's n`` input directly.
            expected_cell_values: Optional values that must appear in the
                cell-center array within tolerance.
            minimum_face_distinct_values: Explicit face-array requirement;
                overrides ``minimum_distinct_values`` when provided.
            expected_face_values: Explicit face-array values; overrides
                ``expected_values`` when provided.

        Returns:
            One-row-per-area DataFrame with associations, cell and face value
            summaries, and a strict ``passed`` gate.
        """
        del ras_object
        hdf_path = Path(hdf_path)
        if not hdf_path.exists():
            raise FileNotFoundError(hdf_path)
        if tolerance <= 0 or not np.isfinite(tolerance):
            raise ValueError("tolerance must be a positive finite number.")
        if minimum_distinct_values < 1:
            raise ValueError("minimum_distinct_values must be at least 1.")

        face_minimum = (
            minimum_distinct_values
            if minimum_face_distinct_values is None
            else minimum_face_distinct_values
        )
        if face_minimum < 1:
            raise ValueError("minimum_face_distinct_values must be at least 1.")
        if (
            minimum_cell_distinct_values is not None
            and minimum_cell_distinct_values < 1
        ):
            raise ValueError("minimum_cell_distinct_values must be at least 1.")

        expected_face = [
            float(value)
            for value in (
                expected_values
                if expected_face_values is None
                else expected_face_values
            )
            or []
        ]
        expected_cell = [float(value) for value in (expected_cell_values or [])]
        records = []
        with h5py.File(hdf_path, "r") as hdf:
            areas_path = "Geometry/2D Flow Areas"
            if areas_path not in hdf:
                raise RuntimeError(f"No 2D flow areas in {hdf_path.name}.")
            geometry = hdf.get("Geometry")
            def decode_attribute(name: str) -> Optional[str]:
                value = read_attr(geometry, name, None) if geometry is not None else None
                if value is None:
                    return None
                if isinstance(value, (bytes, np.bytes_)):
                    return value.decode("utf-8", errors="replace").strip("\x00")
                return str(value)

            complete_geometry = (
                str(decode_attribute("Complete Geometry") or "").lower() == "true"
            )
            for area_name, area in hdf[areas_path].items():
                if not isinstance(area, h5py.Group):
                    continue
                if mesh_name is not None and area_name != mesh_name:
                    continue
                face_dataset = area.get("Faces Area Elevation Values")
                if (
                    face_dataset is None
                    or face_dataset.ndim != 2
                    or face_dataset.shape[1] < 4
                ):
                    face_values = np.array([], dtype=np.float64)
                else:
                    face_values = np.asarray(read_typed(face_dataset, (slice(None), 3)), dtype=np.float64)
                face_distinct = _materially_distinct(face_values, tolerance)

                cell_dataset = area.get("Cells Center Manning's n")
                cell_values = (
                    np.asarray(read_typed(cell_dataset), dtype=np.float64)
                    if cell_dataset is not None
                    else np.array([], dtype=np.float64)
                )
                cell_distinct = _materially_distinct(cell_values, tolerance)

                missing_expected_face = [
                    value
                    for value in expected_face
                    if not np.any(np.abs(face_distinct - value) <= tolerance)
                ]
                missing_expected_cell = [
                    value
                    for value in expected_cell
                    if not np.any(np.abs(cell_distinct - value) <= tolerance)
                ]
                failures = []
                if face_distinct.size < face_minimum:
                    failures.append(
                        "face Manning values are not materially diverse "
                        f"({face_distinct.size} distinct)"
                    )
                if missing_expected_face:
                    failures.append(
                        "missing expected face values "
                        + ", ".join(
                            f"{value:g}" for value in missing_expected_face
                        )
                    )
                if (
                    minimum_cell_distinct_values is not None
                    and cell_distinct.size < minimum_cell_distinct_values
                ):
                    failures.append(
                        "cell-center Manning values are not materially diverse "
                        f"({cell_distinct.size} distinct)"
                    )
                if missing_expected_cell:
                    failures.append(
                        "missing expected cell-center values "
                        + ", ".join(
                            f"{value:g}" for value in missing_expected_cell
                        )
                    )
                if require_complete_geometry and not complete_geometry:
                    failures.append("HEC-RAS does not mark geometry complete")
                if not decode_attribute("Land Cover Filename"):
                    failures.append("land-cover association is missing")

                records.append(
                    {
                        "hdf_path": str(hdf_path),
                        "mesh_name": area_name,
                        "complete_geometry": complete_geometry,
                        "landcover_filename": decode_attribute(
                            "Land Cover Filename"
                        ),
                        "landcover_layer_name": decode_attribute(
                            "Land Cover Layername"
                        ),
                        "cell_value_count": int(cell_values.size),
                        "cell_distinct_count": int(cell_distinct.size),
                        "cell_distinct_values": tuple(
                            float(value) for value in cell_distinct
                        ),
                        "face_value_count": int(face_values.size),
                        "face_distinct_count": int(face_distinct.size),
                        "face_distinct_values": tuple(
                            float(value) for value in face_distinct
                        ),
                        "missing_expected_values": tuple(missing_expected_face),
                        "missing_expected_face_values": tuple(
                            missing_expected_face
                        ),
                        "missing_expected_cell_values": tuple(
                            missing_expected_cell
                        ),
                        "passed": not failures,
                        "failure_reason": "; ".join(failures),
                    }
                )

        if mesh_name is not None and not records:
            raise ValueError(f"2D flow area {mesh_name!r} was not found.")
        report = pd.DataFrame(records)
        if raise_on_failure and (
            report.empty or not bool(report["passed"].all())
        ):
            details = (
                "; ".join(
                    f"{row.mesh_name}: {row.failure_reason}"
                    for row in report.itertuples()
                    if not row.passed
                )
                if not report.empty
                else "no 2D flow-area groups were found"
            )
            raise RuntimeError(
                f"Final Manning audit failed for {hdf_path.name}: {details}"
            )
        return report

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_preprocessed_mannings_n(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Read preprocessed per-cell Manning's n from geometry HDF.

        Returns the exact per-cell n-values that HEC-RAS uses in computation,
        from ``/Geometry/2D Flow Areas/{mesh}/Cells Center Manning's n``.
        These values reflect the full override chain (base + calibration regions)
        as resolved during geometry preprocessing.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
                Resolved via @standardize_input to the geometry HDF file.
            mesh_name: Specific 2D flow area name. If None, reads all areas.
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: mesh_name, cell_id, mannings_n

        Example:
            >>> df = HdfLandCover.get_preprocessed_mannings_n("01")  # by plan number
            >>> df = HdfLandCover.get_preprocessed_mannings_n("project.g01.hdf")  # by path
        """
        results = []

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                areas_path = "Geometry/2D Flow Areas"
                if areas_path not in hdf_file:
                    logger.debug(f"No 2D Flow Areas found in {hdf_path}")
                    return pd.DataFrame(columns=['mesh_name', 'cell_id', 'mannings_n'])

                areas_group = hdf_file[areas_path]

                for area_name in areas_group:
                    # Skip datasets (Attributes, Cell Info, etc.) - only process groups (mesh perimeters)
                    if not isinstance(areas_group[area_name], h5py.Group):
                        continue
                    if mesh_name is not None and area_name != mesh_name:
                        continue

                    area = areas_group[area_name]
                    mann_path = "Cells Center Manning's n"

                    if mann_path not in area:
                        logger.debug(f"No Manning's n data for mesh '{area_name}'")
                        continue

                    n_values = read_typed(area[mann_path])
                    n_cells = len(n_values)

                    area_df = pd.DataFrame({
                        'mesh_name': [area_name] * n_cells,
                        'cell_id': range(n_cells),
                        'mannings_n': n_values.astype(float),
                    })
                    results.append(area_df)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading preprocessed Manning's n from {hdf_path}: {e}")
            return pd.DataFrame(columns=['mesh_name', 'cell_id', 'mannings_n'])

        if not results:
            return pd.DataFrame(columns=['mesh_name', 'cell_id', 'mannings_n'])

        return pd.concat(results, ignore_index=True)

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mannings_calibration_table(
        hdf_path: Path,
        ras_object: Any = None
    ) -> Optional[pd.DataFrame]:
        """
        Read the Manning's n calibration table from geometry HDF.

        Returns the full calibration table showing base n-values and per-region
        overrides. Each row is a land cover class, each column after the first
        two is a calibration region. Values > 0 indicate an override; 0 means
        use the base value.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: Land Cover Name, Base Manning's n Value,
            plus one column per calibration region. None if not found.

        Example:
            >>> cal = HdfLandCover.get_mannings_calibration_table("01")
        """

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                table_path = "Geometry/Land Cover (Manning's n)/Calibration Table"
                if table_path not in hdf_file:
                    logger.debug(f"No Manning's n calibration table in {hdf_path}")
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
            logger.error(f"Error reading calibration table from {hdf_path}: {e}")
            return None

    @staticmethod
    @log_call
    def build_landcover_depth_roughness_curves(
        landcover_hdf_path: Union[str, Path],
        depths: List[float],
        mannings_n_func: Callable[[float, float, str], float],
    ) -> pd.DataFrame:
        """
        Build depth-varying Manning's n curves from a land-cover sidecar HDF.

        Parameters
        ----------
        landcover_hdf_path : Union[str, Path]
            Path to the land-cover HDF containing ``IDs``, ``Names``, and
            ``ManningsN`` datasets.
        depths : List[float]
            Depth values used to evaluate ``mannings_n_func``.
        mannings_n_func : Callable
            Function ``(depth, base_n, class_name) -> n``.

        Returns
        -------
        pd.DataFrame
            Columns: ``pixel_value``, ``class_name``, ``depth``,
            ``base_mannings_n``, and ``mannings_n``.
        """
        landcover_hdf_path = Path(landcover_hdf_path)
        rows = []
        nodata_threshold = np.finfo(np.float32).max * 0.5

        with h5py.File(landcover_hdf_path, "r") as hdf_file:
            ids = read_typed(hdf_file["IDs"])
            names = read_typed(hdf_file["Names"])
            mannings_n = read_typed(hdf_file["ManningsN"])

        for pixel_value, raw_name, base_n in zip(ids, names, mannings_n):
            class_name = str(HdfUtils.convert_ras_hdf_value(raw_name)).strip()
            base_n = float(base_n)
            if not np.isfinite(base_n) or base_n >= nodata_threshold:
                continue
            if class_name.lower() == "nodata":
                continue

            for depth in depths:
                depth = float(depth)
                rows.append(
                    {
                        "pixel_value": int(pixel_value),
                        "class_name": class_name,
                        "depth": depth,
                        "base_mannings_n": base_n,
                        "mannings_n": float(
                            mannings_n_func(depth, base_n, class_name)
                        ),
                    }
                )

        return pd.DataFrame(rows)

    # ---- Phase 2: Component Readers ----

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mannings_region_polygons(
        hdf_path: Path,
        ras_object: Any = None
    ) -> 'gpd.GeoDataFrame':
        """
        Read Manning's n calibration region polygons from geometry HDF.

        Returns the polygon geometries used for spatial override of Manning's n
        values. Each polygon defines a calibration region that can override
        base n-values for specific land cover classes.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            GeoDataFrame with columns: region_id, Name, 2D_Area_Name, geometry

        Read errors and malformed present polygon layers are logged and raised.

        Example:
            >>> regions = HdfLandCover.get_mannings_region_polygons("01")
        """
        import geopandas as gpd
        from shapely.geometry import Polygon

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                lc_path = "Geometry/Land Cover (Manning's n)"
                if lc_path not in hdf_file:
                    logger.debug(f"No Land Cover (Manning's n) group in {hdf_path}")
                    return gpd.GeoDataFrame()

                lc_group = hdf_file[lc_path]

                polygon_datasets = ("Polygon Info", "Attributes", "Polygon Points")
                if "Polygon Info" not in lc_group and "Polygon Points" not in lc_group:
                    return gpd.GeoDataFrame()
                missing = [name for name in polygon_datasets if name not in lc_group]
                if missing:
                    raise ValueError(f"Missing polygon datasets: {missing}")

                attrs = read_typed(lc_group["Attributes"])
                names = [HdfUtils.convert_ras_string(name) for name in attrs["Name"]]

                area_names = None
                if "2D Area Name" in attrs.dtype.names:
                    area_names = [HdfUtils.convert_ras_string(name) for name in attrs["2D Area Name"]]

                geoms = []
                for pnt_start, pnt_cnt, part_start, part_cnt in read_typed(lc_group["Polygon Info"]):
                    points = HdfBase.plan_vertex_ordinates(
                        read_typed(lc_group["Polygon Points"])[pnt_start:pnt_start + pnt_cnt]
                    )
                    if pnt_start < 0 or pnt_cnt < 3 or len(points) != pnt_cnt:
                        raise ValueError("Invalid region polygon point range")
                    if part_cnt == 1:
                        geoms.append(Polygon(points))
                    elif "Polygon Parts" not in lc_group:
                        raise ValueError("Multipart Manning's region is missing Polygon Parts")
                    else:
                        parts = read_typed(lc_group["Polygon Parts"])[part_start:part_start + part_cnt]
                        rings = [points[ps:ps + pc] for ps, pc in parts]
                        if len(rings) == 1:
                            geoms.append(Polygon(rings[0]))
                        else:
                            # First ring is exterior, rest are holes
                            geoms.append(Polygon(rings[0], rings[1:]))

                data = {
                    "region_id": range(len(names)),
                    "Name": names,
                    "geometry": geoms,
                }
                if area_names is not None:
                    data["2D_Area_Name"] = area_names

                return gpd.GeoDataFrame(
                    data,
                    geometry="geometry",
                    crs=HdfBase.get_projection(hdf_file),
                )

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading Manning's region polygons from {hdf_path} (Geometry/Land Cover (Manning's n)): {e}")
            raise

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_mannings_region_cell_mapping(
        hdf_path: Path,
        ras_object: Any = None
    ) -> Optional[pd.DataFrame]:
        """
        Read the cell-to-region mapping for Manning's n calibration regions.

        Returns which cells fall within which calibration regions, from the
        preprocessed datasets in the geometry HDF.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: region_id, cell_index.
            None if datasets not found.
        """

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                cells_path = "Geometry/Land Cover (Manning's n)/Internal Cells"
                if cells_path not in hdf_file:
                    return None

                data = read_typed(hdf_file[cells_path])
                return pd.DataFrame({
                    'region_id': data['Region ID'],
                    'cell_index': data['Cell Index'],
                })

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading region cell mapping from {hdf_path}: {e}")
            return None

    @staticmethod
    @log_call
    def get_landcover_raster_map(
        landcover_hdf_path: Union[str, Path],
        ras_object: Any = None
    ) -> Optional[pd.DataFrame]:
        """
        Read the raster classification map from a land cover .hdf file.

        Returns the mapping of integer pixel values to land cover class names
        and their associated Manning's n values.

        Reads ``//Raster Map`` and ``//Variables`` from the land cover HDF.
        Legacy RAS Mapper layers (still shipped in the HEC-RAS 7.0 example
        projects, e.g. Muncie and Weise_2D) have no ``Raster Map``; they store
        the classes as parallel ``IDs``, ``Names`` and ``ManningsN`` arrays,
        where the stored ID is the class's pixel value. Those are read as
        stored (Manning's n unconverted, including no-data values); arrays of
        different lengths are refused (None).

        Args:
            landcover_hdf_path: Path to land cover HDF file
                (from rasmap_df['landcover_hdf_path'])
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: pixel_value, class_name, mannings_n.
            None if file cannot be read.

        Example:
            >>> rmap = HdfLandCover.get_landcover_raster_map("LandCover.hdf")
            >>> print(rmap[['class_name', 'mannings_n']].head())
        """
        landcover_hdf_path = Path(landcover_hdf_path)

        try:
            with h5py.File(landcover_hdf_path, 'r') as hdf_file:
                # Read raster map: pixel_value -> class_name
                # HDF path may be "Raster Map" or "//Raster Map" depending on version
                rmap_path = None
                for candidate in ["Raster Map", "//Raster Map"]:
                    if candidate in hdf_file:
                        rmap_path = candidate
                        break
                if rmap_path is None:
                    if all(name in hdf_file for name in ("IDs", "Names", "ManningsN")):
                        return HdfLandCover._legacy_raster_map(hdf_file, landcover_hdf_path)
                    logger.warning(
                        "No Raster Map dataset found in land cover sidecar "
                        f"{_path_name(landcover_hdf_path)}"
                    )
                    logger.debug(f"Land cover sidecar missing Raster Map: {landcover_hdf_path}")
                    return None

                rmap_data = read_typed(hdf_file[rmap_path])
                class_names = [HdfUtils.convert_ras_string(n) for n in rmap_data['Name']]
                pixel_ids = rmap_data['ID'].tolist()

                # Read variables: class_name -> ManningsN
                vars_path = None
                for candidate in ["Variables", "//Variables"]:
                    if candidate in hdf_file:
                        vars_path = candidate
                        break
                if vars_path is None:
                    logger.warning(
                        "No Variables dataset found in land cover sidecar "
                        f"{_path_name(landcover_hdf_path)}"
                    )
                    logger.debug(f"Land cover sidecar missing Variables: {landcover_hdf_path}")
                    return None

                vars_data = read_typed(hdf_file[vars_path])
                var_names = [HdfUtils.convert_ras_string(n) for n in vars_data['Name']]

                mannings_n = {}
                if 'ManningsN' in vars_data.dtype.names:
                    for i, name in enumerate(var_names):
                        mannings_n[name] = float(vars_data['ManningsN'][i])

                # Build mapping
                rows = []
                for pid, cname in zip(pixel_ids, class_names):
                    rows.append({
                        'pixel_value': int(pid),
                        'class_name': cname,
                        'mannings_n': mannings_n.get(cname, np.nan),
                    })

                return pd.DataFrame(rows)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading land cover raster map from {landcover_hdf_path}: {e}")
            return None

    # Stored Manning's n values that mean "no roughness": legacy layers write
    # float32 max (e.g. the NoData class, and every class of a combined layer);
    # current layers write -9999.
    _NO_DATA_N_MIN = float(np.finfo(np.float32).max) * 0.5
    _NO_DATA_N_MAX = -9999.0

    @staticmethod
    def _base_n_or_no_data(value) -> float:
        """A class's stored Manning's n, or 0.0 (no data) for NaN and the stored no-data values."""
        value = float(value)
        if (not np.isfinite(value) or value >= HdfLandCover._NO_DATA_N_MIN
                or value <= HdfLandCover._NO_DATA_N_MAX):
            return 0.0
        return value

    @staticmethod
    def _legacy_raster_map(hdf_file, landcover_hdf_path) -> Optional[pd.DataFrame]:
        """pixel_value/class_name/mannings_n from legacy parallel IDs/Names/ManningsN arrays."""
        ids = read_typed(hdf_file["IDs"])
        names = read_typed(hdf_file["Names"])
        mannings_n = read_typed(hdf_file["ManningsN"])
        if not (np.ndim(ids) == np.ndim(names) == np.ndim(mannings_n) == 1
                and len(ids) == len(names) == len(mannings_n)):
            logger.warning(
                "Legacy land cover arrays IDs/Names/ManningsN differ in shape in "
                f"{_path_name(landcover_hdf_path)}; raster map not read"
            )
            return None
        return pd.DataFrame({
            'pixel_value': [int(v) for v in ids],
            'class_name': [str(HdfUtils.convert_ras_hdf_value(n)).strip() for n in names],
            'mannings_n': np.asarray(mannings_n, dtype=np.float64),
        })

    @staticmethod
    @log_call
    def get_classification_polygons(
        landcover_hdf_path: Union[str, Path],
        ras_object: Any = None,
    ) -> 'gpd.GeoDataFrame':
        """
        Read classification polygon overrides from a land-cover sidecar HDF.

        Args:
            landcover_hdf_path: Path to a land-cover HDF file.
            ras_object: Optional RasPrj object for API consistency.

        Returns:
            GeoDataFrame with ``polygon_index``, ``class_name``, and geometry.
        """
        from .. import _land_classification_helper as _lch

        return _lch.list_land_classification_polygons(landcover_hdf_path)

    @staticmethod
    @log_call
    def set_landcover_mannings_n(
        landcover_hdf_path: Union[str, Path],
        class_mapping: Mapping[str, float],
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> dict:
        """Update Manning values through RASMapper's native table editor.

        Direct h5py edits of ``Variables``/``ManningsN`` are intentionally not
        supported: HEC-RAS owns the sidecar schema and may maintain additional
        state when the classification table is saved. The edit runs in a
        separate Python process that loads the HEC-RAS ``bin64`` HDF5 runtime,
        so an HDF5 library already loaded by h5py does not affect it.

        HEC-RAS 5.x does not expose a native sidecar table writer.  For 5.x,
        use :meth:`GeomLandCover.set_base_mannings_n` or rebuild the native
        layer with :meth:`RasMap.add_landcover_layer`.

        Args:
            landcover_hdf_path: Native RASMapper land-cover sidecar.
            class_mapping: Class-name to Manning-value mapping.
            hecras_version: Explicit HEC-RAS version. Required when
                ``ras_object`` does not provide ``ras_version``.
            ras_object: Initialized project object used to infer ``ras_version``.
        """
        version = hecras_version
        if version is None and ras_object is not None:
            version = getattr(ras_object, "ras_version", None)
        if not version:
            raise ValueError(
                "hecras_version is required for native land-cover table edits."
            )
        from .._landcover_native import set_landcover_parameters

        result = set_landcover_parameters(
            landcover_hdf_path,
            class_mapping,
            hecras_version=str(version),
        )
        logger.info(
            "Updated land cover sidecar %s through RASMapper %s: "
            "changed=%d, unchanged=%d",
            Path(landcover_hdf_path).name,
            version,
            result["changed"],
            result["unchanged"],
        )
        return result

    @staticmethod
    @log_call
    def set_landcover_raster_map(
        hdf_path: Union[str, Path],
        class_mapping: Dict[str, float],
        ras_object: Any = None,
        *,
        hecras_version: Optional[str] = None,
    ) -> dict:
        """Deprecated compatibility alias for ``set_landcover_mannings_n``."""
        warnings.warn(
            "set_landcover_raster_map() edits Manning parameters, not a raster "
            "map. Use set_landcover_mannings_n(); the alias is retained through "
            "the v1.1.x compatibility window and will be removed no earlier "
            "than v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfLandCover.set_landcover_mannings_n(
            hdf_path,
            class_mapping,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def sanitize_classification_names(
        landcover_hdf_path: Union[str, Path],
        raster_path: Optional[Union[str, Path]] = None,
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> "LandCoverSanitizationResult":
        """Sanitize land-cover labels through the native HEC-RAS 6.6 editor.

        This labels-only operation preserves classification IDs, all numeric
        class parameters, and the companion TIFF.  It is qualified only for
        HEC-RAS 6.6/6.6.0 because it calls RASMapper's native sanitizer and writes
        a legacy V1 sidecar back in the current V2 schema.  It does not
        recreate or resample the raster.

        Args:
            landcover_hdf_path: Native RASMapper land-cover sidecar.
            raster_path: Exact companion TIFF path. When omitted, the wrapper
                resolves the path registered by RASMapper and records it in the
                result; supplied paths must match that native association.
            hecras_version: Explicit HEC-RAS 6.6 or 6.6.0 version. Required when
                ``ras_object`` does not provide ``ras_version``.
            ras_object: Initialized project object used to infer ``ras_version``.

        Returns:
            A ``LandCoverSanitizationResult`` containing native rename records,
            complete before/after class-parameter snapshots, sidecar schema
            versions, a durable backup path, and matching companion-TIFF
            SHA-256 values.
        """
        version = hecras_version
        if version is None and ras_object is not None:
            version = getattr(ras_object, "ras_version", None)
        if not version:
            raise ValueError(
                "hecras_version is required for native land-cover "
                "classification-name sanitization."
            )
        from .._landcover_native import sanitize_landcover_classification_names

        result = sanitize_landcover_classification_names(
            landcover_hdf_path,
            raster_path=raster_path,
            hecras_version=str(version),
        )
        logger.info(
            "Sanitized land-cover labels through RASMapper %s: %d rename(s), "
            "TIFF unchanged=%s",
            version,
            len(result.renames),
            result.tiff_sha256_before == result.tiff_sha256_after,
        )
        return result


    # ---- Phase 3: Comparison and Statistics ----

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def compare_base_vs_calibrated(
        hdf_path: Path,
        ras_object: Any = None
    ) -> Optional[pd.DataFrame]:
        """
        Compare base Manning's n vs calibrated values per land cover class per region.

        Shows the effect of calibration: which regions override which classes,
        and by how much. Only includes entries where the region has a non-zero
        override (actual calibration changes).

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            ras_object: Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: land_cover_class, base_n, region_name,
            calibrated_n, delta_n, pct_change.
            None if calibration table not found.

        Example:
            >>> comp = HdfLandCover.compare_base_vs_calibrated("project.g01.hdf")
            >>> biggest = comp.nlargest(5, 'pct_change')
            >>> print(biggest[['land_cover_class', 'region_name', 'base_n', 'calibrated_n', 'pct_change']])
        """
        cal_table = HdfLandCover.get_mannings_calibration_table(hdf_path)
        if cal_table is None or len(cal_table) == 0:
            return None

        lc_col = "Land Cover Name"
        base_col = "Base Manning's n Value"

        if lc_col not in cal_table.columns or base_col not in cal_table.columns:
            logger.warning("Calibration table missing expected columns")
            return None

        region_cols = [c for c in cal_table.columns if c not in (lc_col, base_col)]

        rows = []
        for _, row in cal_table.iterrows():
            class_name = row[lc_col]
            base_n = float(row[base_col])

            for region_name in region_cols:
                cal_n = float(row[region_name])
                if cal_n > 0 and cal_n != base_n:
                    delta = cal_n - base_n
                    pct = (delta / base_n * 100) if base_n > 0 else float('inf')
                    rows.append({
                        'land_cover_class': class_name,
                        'base_n': base_n,
                        'region_name': region_name,
                        'calibrated_n': cal_n,
                        'delta_n': delta,
                        'pct_change': pct,
                    })

        if not rows:
            logger.debug("No calibration overrides found (all regions use base values)")
            return pd.DataFrame(columns=[
                'land_cover_class', 'base_n', 'region_name',
                'calibrated_n', 'delta_n', 'pct_change'
            ])

        return pd.DataFrame(rows)

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_preprocessed_mannings_stats(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Compute statistics on preprocessed per-cell Manning's n values.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            mesh_name: Specific 2D flow area. If None, computes for all.
            ras_object: Optional RasPrj object.

        Returns:
            DataFrame with columns: mesh_name, n_cells, min_n, max_n,
            mean_n, median_n, std_n

        Example:
            >>> stats = HdfLandCover.get_preprocessed_mannings_stats("project.g01.hdf")
            >>> print(stats)
        """
        df = HdfLandCover.get_preprocessed_mannings_n(hdf_path, mesh_name, ras_object)

        if len(df) == 0:
            return pd.DataFrame(columns=[
                'mesh_name', 'n_cells', 'min_n', 'max_n', 'mean_n', 'median_n', 'std_n'
            ])

        stats = df.groupby('mesh_name').agg(
            n_cells=('mannings_n', 'count'),
            min_n=('mannings_n', 'min'),
            max_n=('mannings_n', 'max'),
            mean_n=('mannings_n', 'mean'),
            median_n=('mannings_n', 'median'),
            std_n=('mannings_n', 'std'),
        ).reset_index()

        return stats

    # ---- Phase 3: Raster Composition ----

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_landcover_association(
        hdf_path: Path,
        ras_object: Any = None
    ) -> Optional[Path]:
        """
        Get the land cover HDF path associated with a geometry.

        Reads the ``Land Cover Filename`` attribute from the geometry HDF
        and resolves it to an absolute path. This is set via RASMapper's
        "Manage Associations" menu.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            ras_object: Optional RasPrj object.

        Returns:
            Absolute path to the land cover HDF file, or None if not found.
        """

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                geom_group = hdf_file.get('Geometry')
                if geom_group is None:
                    return None

                lc_attr = read_attr(geom_group, 'Land Cover Filename', None)
                if lc_attr is None:
                    return None

                if isinstance(lc_attr, bytes):
                    lc_attr = lc_attr.decode('utf-8')

                lc_path = Path(lc_attr)
                if not lc_path.is_absolute():
                    lc_path = (hdf_path.parent / lc_path).resolve()

                if lc_path.exists():
                    return lc_path
                else:
                    logger.warning(
                        "Land cover sidecar "
                        f"{_path_name(lc_path)} referenced by "
                        f"{_path_name(hdf_path)} was not found"
                    )
                    logger.debug(f"Resolved land cover sidecar path does not exist: {lc_path}")
                    return None

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading land cover association from {hdf_path}: {e}")
            return None

    @staticmethod
    @log_call
    def capture_landcover_association(
        hdf_path: Union[str, Path],
        rasmap_path: Optional[Union[str, Path]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Record the land-cover association a geometry HDF rebuild should keep.

        Call this before an operation that can build ``<project>.g##.hdf``,
        then pass the result to :meth:`check_landcover_association_retained`.
        ``RasCmdr.compute_plan``, ``RasPreprocess.preprocess_plan`` and native
        ``GeomPreprocessor.run_geometry_preprocessor`` already do this.

        Args:
            hdf_path: Geometry HDF path. The file may be missing.
            rasmap_path: Project ``.rasmap``, read only when the geometry HDF
                is missing. Defaults to ``<project>.rasmap`` beside
                ``hdf_path`` (the name with only its ``.g##.hdf`` suffix
                removed). No other ``.rasmap`` is used; when that file is
                absent the result is None.

        Returns:
            None when there is nothing to keep: the geometry HDF exists without
            ``Land Cover Filename``, or it is missing and the ``.rasmap``
            registers no land-cover layer. Otherwise a JSON-safe dictionary
            with ``geometry_hdf``, ``geometry_hdf_existed``, ``source``
            (``"geometry_hdf"`` or ``"rasmap"``), ``landcover_filename`` and
            ``landcover_layer``.
        """
        from .._landcover_association_guard import capture_landcover_association

        return capture_landcover_association(hdf_path, rasmap_path)

    @staticmethod
    @log_call
    def check_landcover_association_retained(
        before: Optional[Dict[str, Any]],
        hdf_path: Union[str, Path],
    ) -> Optional[Dict[str, Any]]:
        """
        Report whether a rebuilt geometry HDF kept its land-cover association.

        When a geometry is compiled headlessly after its geometry HDF was
        deleted, HEC-RAS can write a new file without ``Land Cover Filename``
        and ``Land Cover Layername``. Preprocessing still succeeds, and the 2D
        cells use the flow area's default Manning's n. This method logs a
        warning in that case; it does not raise. It checks only that
        ``Land Cover Filename`` is nonempty; it does not compare the filename or
        layer name with the captured association.

        Args:
            before: Result of :meth:`capture_landcover_association`.
            hdf_path: Geometry HDF path after the operation.

        Returns:
            None when ``before`` is None or the geometry HDF is missing or
            unreadable. Otherwise ``before`` with ``retained``,
            ``observed_landcover_filename`` and ``observed_landcover_layer``;
            ``warning`` is added when the association was lost.
        """
        from .._landcover_association_guard import check_landcover_association

        return check_landcover_association(before, hdf_path)

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def compute_final_mannings_raster(
        hdf_path: Path,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        output_tif_path: Optional[Union[str, Path]] = None,
        ras_object: Any = None
    ) -> Optional[np.ndarray]:
        """Deprecated alias for the non-authoritative raster estimate."""
        warnings.warn(
            "compute_final_mannings_raster() is a Python estimate, not the "
            "HEC-RAS Final Manning's N layer. Use "
            "estimate_final_mannings_raster() for visualization or "
            "audit_final_mannings_n() for solver-authoritative validation. "
            "The alias remains available through v1.1.x and will not be "
            "removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfLandCover.estimate_final_mannings_raster(
            hdf_path,
            landcover_hdf_path=landcover_hdf_path,
            output_tif_path=output_tif_path,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def estimate_final_mannings_raster(
        hdf_path: Path,
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        output_tif_path: Optional[Union[str, Path]] = None,
        ras_object: Any = None
    ) -> Optional[np.ndarray]:
        """
        Estimate Manning's n raster from base + calibration overrides.

        Combines the base land cover raster with the calibration table and
        region polygons to produce a full-resolution visualization estimate.
        This is not the authoritative RASMapper ``FinalNValueLayer`` and must
        not be used as proof of solver input. Use ``audit_final_mannings_n`` on
        a completed geometry or plan HDF for that gate.

        The land cover HDF is auto-resolved from the geometry's ``Land Cover Filename``
        attribute (set via RASMapper's Manage Associations menu), or can be overridden.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            landcover_hdf_path: Path to land cover HDF file. If None (default),
                auto-resolves from the geometry HDF's association attribute.
            ras_object: Optional RasPrj object for path resolution.
            output_tif_path: If provided, writes result to GeoTIFF.

        Returns:
            2D numpy array of final Manning's n values (same shape as land cover raster).
            0.0 marks no data: pixels whose class is not in the raster map, and
            classes whose stored Manning's n is a no-data value (NaN, -9999 in
            current layers, float32 max in legacy layers such as the NoData
            class or every class of a legacy combined layer). The written
            GeoTIFF stores those pixels as its nodata value, -9999.
            None if inputs cannot be resolved.

        Example:
            >>> arr = HdfLandCover.estimate_final_mannings_raster("01")
            >>> arr = HdfLandCover.estimate_final_mannings_raster(
            ...     "project.g01.hdf",
            ...     landcover_hdf_path="custom_landcover.hdf",  # override
            ...     output_tif_path="final_mannings_n.tif"
            ... )
        """
        import rasterio
        from rasterio.features import rasterize as rio_rasterize

        # Resolve land cover HDF path from geometry association if not provided
        if landcover_hdf_path is None:
            landcover_hdf_path = HdfLandCover.get_landcover_association(hdf_path)
            if landcover_hdf_path is None:
                logger.error(
                    "No land cover sidecar association found in "
                    f"{_path_name(hdf_path)}; assign one in RASMapper Manage "
                    "Associations before computing final Manning's n raster"
                )
                return None
        landcover_hdf_path = Path(landcover_hdf_path)

        # Find sidecar TIF
        lc_tif_path = landcover_hdf_path.with_suffix('.tif')
        if not lc_tif_path.exists():
            # Try matching the naming pattern: base.classname.tif
            candidates = list(landcover_hdf_path.parent.glob(
                f"{landcover_hdf_path.stem}*.tif"
            ))
            if candidates:
                lc_tif_path = candidates[0]
            else:
                logger.error(
                    "Land cover TIF not found for sidecar "
                    f"{_path_name(landcover_hdf_path)}"
                )
                logger.debug(f"Expected land cover TIF next to: {landcover_hdf_path}")
                return None

        logger.debug(
            f"Reading land cover TIF: {lc_tif_path.name} "
            f"({lc_tif_path.stat().st_size / 1024 / 1024:.0f} MB)"
        )

        # Step 1: Read the raster map (pixel_id → class_name → base_n)
        raster_map = HdfLandCover.get_landcover_raster_map(landcover_hdf_path)
        if raster_map is None or len(raster_map) == 0:
            logger.error("Cannot read land cover raster map")
            return None

        # Build pixel_value → base_n lookup
        pixel_to_base_n = {}
        pixel_to_class_name = {}
        for _, row in raster_map.iterrows():
            pv = int(row['pixel_value'])
            pixel_to_base_n[pv] = HdfLandCover._base_n_or_no_data(row['mannings_n'])
            pixel_to_class_name[pv] = row['class_name']

        # Step 2: Read calibration table
        cal_table = HdfLandCover.get_mannings_calibration_table(hdf_path)
        has_calibration = cal_table is not None and len(cal_table) > 0

        # Build (class_name, region_name) → override_n lookup
        cal_lookup = {}
        region_names_ordered = []
        if has_calibration:
            lc_col = "Land Cover Name"
            base_col = "Base Manning's n Value"
            region_names_ordered = [c for c in cal_table.columns if c not in (lc_col, base_col)]

            for _, row in cal_table.iterrows():
                class_name = row[lc_col]
                for i, region_name in enumerate(region_names_ordered):
                    val = float(row[region_name])
                    if val > 0:
                        cal_lookup[(class_name, i)] = val

        # Step 3: Read region polygons and prepare for rasterization
        region_shapes = []
        if has_calibration and len(region_names_ordered) > 0:
            regions_gdf = HdfLandCover.get_mannings_region_polygons(hdf_path)
            if len(regions_gdf) > 0:
                for _, rgn in regions_gdf.iterrows():
                    region_name = rgn['Name']
                    if region_name in region_names_ordered:
                        region_idx = region_names_ordered.index(region_name)
                        region_shapes.append((rgn['geometry'], region_idx + 1))  # 1-indexed

        # Step 4: Determine clip extent from 2D flow area perimeter (tight bounds)
        # The full geometry extent can be much larger than the 2D flow area
        clip_bounds = None
        try:
            with h5py.File(hdf_path, 'r') as hf:
                # Try 2D flow area perimeter first (tightest bounds)
                perim_pts_path = "Geometry/2D Flow Areas/Polygon Points"
                if perim_pts_path in hf:
                    pts = read_typed(hf[perim_pts_path])
                    buffer = 500.0  # 500 ft buffer around perimeter
                    clip_bounds = (
                        float(pts[:, 0].min()) - buffer,
                        float(pts[:, 1].min()) - buffer,
                        float(pts[:, 0].max()) + buffer,
                        float(pts[:, 1].max()) + buffer,
                    )
                    logger.debug(f"Clipping to 2D flow area perimeter (+ {buffer:.0f} ft buffer)")
                else:
                    # Fall back to full geometry extents
                    extents = read_attr(hf['Geometry'], 'Extents', None)
                    if extents is not None:
                        clip_bounds = (
                            float(extents[0]), float(extents[2]),
                            float(extents[1]), float(extents[3]),
                        )
                        logger.debug("Clipping to geometry extent (no 2D perimeter found)")
        except Exception as e:
            reraise_required(e)
            logger.debug(f"Could not read clip bounds from geometry HDF: {e}")

        # Step 5: Read land cover TIF (clipped to geometry extent) and compute
        from rasterio.windows import from_bounds

        with rasterio.open(lc_tif_path) as src:
            if clip_bounds is not None:
                # Compute the window that covers the geometry extent
                try:
                    window = from_bounds(*clip_bounds, transform=src.transform)
                    # Round to integer pixel boundaries
                    window = window.round_offsets().round_lengths()
                    lc_raster = src.read(1, window=window)
                    transform = src.window_transform(window)
                    # Build a profile for the clipped extent
                    profile = src.profile.copy()
                    profile.update(
                        width=lc_raster.shape[1],
                        height=lc_raster.shape[0],
                        transform=transform,
                    )
                except Exception as e:
                    logger.warning(f"Window clipping failed ({e}), reading full raster")
                    lc_raster = src.read(1)
                    profile = src.profile.copy()
                    transform = src.transform
            else:
                lc_raster = src.read(1)
                profile = src.profile.copy()
                transform = src.transform

            logger.debug(f"Land cover raster: {lc_raster.shape} ({lc_raster.nbytes / 1024 / 1024:.0f} MB)")

            if lc_raster.size == 0:
                logger.error("Land cover raster is empty after clipping — check clip bounds vs raster extent")
                return None

            # Rasterize calibration regions onto same grid
            if region_shapes:
                logger.debug(f"Rasterizing {len(region_shapes)} calibration regions")
                region_raster = rio_rasterize(
                    region_shapes,
                    out_shape=lc_raster.shape,
                    transform=transform,
                    fill=0,
                    dtype=np.int32
                )
            else:
                region_raster = np.zeros(lc_raster.shape, dtype=np.int32)

            # Step 6: Vectorized lookup
            max_pixel_val = max(int(lc_raster.max()) + 1, max(pixel_to_base_n.keys(), default=0) + 1)
            base_n_lut = np.zeros(max_pixel_val, dtype=np.float32)
            for pv, n in pixel_to_base_n.items():
                if 0 <= pv < max_pixel_val:
                    base_n_lut[pv] = n

            # Apply base lookup
            final_raster = base_n_lut[np.clip(lc_raster, 0, max_pixel_val - 1)]

            # Apply calibration overrides where regions exist
            if cal_lookup and region_shapes:
                for (class_name, region_idx), override_n in cal_lookup.items():
                    for pv, cn in pixel_to_class_name.items():
                        if cn == class_name and 0 <= pv < max_pixel_val:
                            mask = (lc_raster == pv) & (region_raster == (region_idx + 1))
                            if mask.any():
                                final_raster[mask] = override_n

            valid = final_raster[final_raster > 0]
            if len(valid) > 0:
                logger.info(
                    f"Final Manning's n: shape={final_raster.shape}, "
                    f"range={valid.min():.4f}-{valid.max():.4f}, mean={valid.mean():.4f}"
                )
            else:
                logger.warning("No valid Manning's n values in output")

            # Step 7: Optionally write to GeoTIFF
            if output_tif_path is not None:
                output_tif_path = Path(output_tif_path)
                output_profile = profile.copy()
                output_profile.update(
                    dtype='float32',
                    count=1,
                    nodata=-9999.0,
                    compress='deflate'
                )
                with rasterio.open(output_tif_path, 'w', **output_profile) as dst:
                    out = final_raster.copy()
                    out[out == 0] = -9999.0
                    dst.write(out, 1)
                logger.info(f"Wrote final Manning's n raster: {output_tif_path.name}")
                logger.debug(f"Wrote final Manning's n raster to {output_tif_path}")

        return final_raster

    # ---- RAS Mapper "Final n Values" raster (native engine) ----

    @staticmethod
    def rasmapper_final_mannings_available() -> bool:
        """Whether :meth:`export_final_mannings_raster` can run.

        It needs a compatible ``ras-commander-fast-hdf`` extension that provides
        ``FinalManningsModel`` (fast-hdf with the land-cover engine). HEC-RAS is
        not needed.
        """
        from .. import fast_hdf

        module, _failure, _exc = fast_hdf._load_native()
        return module is not None and hasattr(module, "FinalManningsModel")

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def export_final_mannings_raster(
        hdf_path: Path,
        output_tif_path: Union[str, Path],
        landcover_hdf_path: Optional[Union[str, Path]] = None,
        ras_object: Any = None,
        *,
        rasmapper_tile_corner: bool = True,
        compress: str = "DEFLATE",
        writer: str = "auto",
    ) -> Path:
        """Write RAS Mapper's "Final n Values" raster without HEC-RAS.

        Reproduces RAS Mapper 7.0.1's *Export Raster* of the geometry's
        "Final n Values" layer with its default options (original extent = the
        geometry extent, cell size = the land-cover TIFF cell size): 2D flow
        area default n, then the land-cover class n (calibration-table base
        values replace the land-cover values when valid), then calibration
        region overrides, with RAS Mapper's nearest-pixel class sampling and
        polygon rules. Pixel-identical to RAS Mapper 7.0.1 on the qualified
        models; see the fast-hdf documentation for the evidence.

        Pure 2D geometries only: geometries with cross sections, river
        centerlines or pipe networks, virtual (merged) land-cover layers and
        multi-part polygons raise ``UnsupportedError`` (from the engine) rather
        than produce a different raster. ``estimate_final_mannings_raster``
        remains available as the older estimate.

        Args:
            hdf_path: Geometry HDF path, plan number or geometry number.
            output_tif_path: GeoTIFF to write (float32, nodata -9999, 256 x 256
                tiles, the land-cover TIFF's CRS).
            landcover_hdf_path: Land-cover HDF; default: the geometry's
                ``Land Cover Filename`` association.
            ras_object: Optional RasPrj object for path resolution.
            rasmapper_tile_corner: ``True`` (default) reproduces RAS Mapper,
                which leaves the last pixel of every 256 x 256 export tile at
                its 2D-area default (or no data). ``False`` evaluates it too.
            compress: GeoTIFF compression (``DEFLATE``, ``LZW``, ``NONE``).
            writer: ``"auto"`` (terrio when installed, else rasterio),
                ``"terrio"`` or ``"rasterio"``. Both write the same pixels.

        Returns:
            The output path.
        """
        if not HdfLandCover.rasmapper_final_mannings_available():
            raise RuntimeError(
                "export_final_mannings_raster needs ras-commander-fast-hdf with "
                "FinalManningsModel"
            )
        import ras_commander_fast_hdf as fh

        model = fh.FinalManningsModel(
            str(hdf_path),
            None if landcover_hdf_path is None else str(landcover_hdf_path),
        )
        tif = Path(model.land_cover_tif)
        if not tif.exists():
            raise FileNotFoundError(f"Land cover TIFF not found: {tif.name}")
        if writer not in ("auto", "terrio", "rasterio"):
            raise ValueError("writer must be 'auto', 'terrio' or 'rasterio'")
        use_terrio = writer == "terrio"
        if writer == "auto":
            try:
                import terrio  # noqa: F401
                use_terrio = hasattr(terrio, "GeoTiffWriter")
            except ImportError:
                use_terrio = False

        output_tif_path = Path(output_tif_path)
        output_tif_path.parent.mkdir(parents=True, exist_ok=True)
        # A failed export must not leave a partial raster or destroy a previous good one.
        partial = output_tif_path.with_name(f".{output_tif_path.name}.{os.getpid()}.partial.tif")
        if use_terrio:
            import terrio

            src = terrio.open_raster(str(tif), lazy=True)
            gt = src.transform
            if gt[2] != 0.0 or gt[4] != 0.0 or gt[5] >= 0:
                raise ValueError("land cover TIFF must be north-up")
            source = (gt[0], gt[3], min(abs(gt[1]), abs(gt[5])), src.height, src.width)
            crs = src.crs_wkt

            def read_window(r0, c0, h, w):
                return np.asarray(src.read(1, window=(c0, r0, w, h)), dtype=np.int32)
        else:
            import rasterio
            from rasterio.windows import Window

            src = rasterio.open(tif)
            t = src.transform
            if t.b != 0.0 or t.d != 0.0 or t.e >= 0:
                raise ValueError("land cover TIFF must be north-up")
            source = (t.c, t.f, min(abs(t.a), abs(t.e)), src.height, src.width)
            crs = src.crs

            def read_window(r0, c0, h, w):
                return src.read(1, window=Window(c0, r0, w, h)).astype(np.int32, copy=False)

        try:
            grid = model.export_grid(source[2])
            min_x, max_y, cell, rows, cols = grid
            transform = (min_x, cell, 0.0, max_y, 0.0, -cell)

            def tiles():
                for tile_row in range(fh.FinalManningsModel.tile_rows(grid)):
                    window = fh.FinalManningsModel.class_window(grid, tile_row, source)
                    if window is None:
                        yield model.render_tile_row(
                            grid, tile_row, rasmapper_tile_corner=rasmapper_tile_corner
                        )
                        continue
                    r0, c0, h, w = window
                    yield model.render_tile_row(
                        grid, tile_row, read_window(r0, c0, h, w), r0, c0, source,
                        rasmapper_tile_corner=rasmapper_tile_corner,
                    )

            if use_terrio:
                out = terrio.GeoTiffWriter(
                    str(partial), cols, rows, 1, "float32", transform,
                    crs=crs, nodata=-9999.0, compress=compress.upper(), tile_size=256,
                )
                try:
                    for block in tiles():
                        out.write(block)
                finally:
                    out.close()
            else:
                import rasterio
                from rasterio.transform import Affine
                from rasterio.windows import Window

                profile = dict(
                    driver="GTiff", width=cols, height=rows, count=1,
                    dtype="float32", nodata=-9999.0, crs=crs,
                    transform=Affine(cell, 0.0, min_x, 0.0, -cell, max_y),
                    tiled=True, blockxsize=256, blockysize=256,
                    compress=compress.lower(),
                )
                with rasterio.open(partial, "w", **profile) as dst:
                    for tile_row, block in enumerate(tiles()):
                        dst.write(block, 1, window=Window(0, tile_row * 256, cols, block.shape[0]))
            os.replace(partial, output_tif_path)
        finally:
            if not use_terrio:
                src.close()
            partial.unlink(missing_ok=True)
        logger.info(
            f"Wrote RAS Mapper Final n Values raster: {output_tif_path.name} "
            f"({cols} x {rows})"
        )
        return output_tif_path
