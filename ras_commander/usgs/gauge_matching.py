"""
Gauge-to-model location matching for HEC-RAS models.

This module provides functions to match USGS gauge locations (in WGS84 lat/lon)
to model elements (cross sections, 2D flow areas) by transforming coordinates
and finding nearest neighbors.

Functions:
- transform_gauge_coords() - Convert WGS84 to project CRS
- match_gauge_to_cross_section() - Find nearest cross section to gauge
- match_gauge_to_2d_area() - Find 2D flow area containing gauge
- match_gauge_to_2d_cell() - Nearest 2D cell center (CRS-validated, max distance)
- match_gauge_to_2d_face() - Nearest 2D cell face (CRS-validated, max distance)
- match_gauge_to_2d_elements() - Nearest cell and face straight from a geometry HDF
- auto_match_gauges() - Match multiple gauges to model locations
"""

import math
from pathlib import Path
from typing import Union, Dict, Optional, Any, TYPE_CHECKING
import numpy as np
import pandas as pd

from ..LoggingConfig import get_logger
from ..Decorators import log_call
from ..hdf import HdfXsec, HdfMesh, HdfBase, HdfUtils

if TYPE_CHECKING:
    from geopandas import GeoDataFrame

logger = get_logger(__name__)


class GaugeMatchingError(Exception):
    """Exception raised for errors in gauge matching operations."""
    pass


class GaugeMatcher:
    """
    Static class for matching USGS gauge locations to HEC-RAS model elements.

    All methods are static and designed to be used without instantiation.
    Handles coordinate transformations and spatial queries to find nearest
    model elements (cross sections, 2D areas) to gauge locations.
    """

    @staticmethod
    def _meters_per_crs_unit(crs: str) -> float:
        """Return the length in meters of one horizontal unit of a projected CRS."""
        from pyproj import CRS

        parsed = CRS.from_user_input(crs)
        if not parsed.is_projected:
            raise GaugeMatchingError(
                f"Gauge distances need a projected coordinate system, got: {parsed.name}"
            )
        return float(parsed.axis_info[0].unit_conversion_factor)

    @staticmethod
    @log_call
    def transform_gauge_coords(
        lon: float,
        lat: float,
        target_crs: str
    ) -> tuple[float, float]:
        """
        Transform gauge coordinates from WGS84 to project coordinate system.

        USGS gauge locations are provided in WGS84 (EPSG:4326) latitude/longitude.
        This function transforms them to the model's projected coordinate system
        (typically State Plane or UTM).

        Parameters
        ----------
        lon : float
            Longitude in WGS84 (decimal degrees, negative for western hemisphere)
        lat : float
            Latitude in WGS84 (decimal degrees)
        target_crs : str
            Target coordinate reference system (e.g., 'EPSG:6556', 'EPSG:32617')

        Returns
        -------
        tuple[float, float]
            Transformed coordinates (x, y) in target CRS units (typically meters or feet)

        Raises
        ------
        GaugeMatchingError
            If coordinate transformation fails

        Examples
        --------
        >>> # Transform gauge location to Texas State Plane South Central (feet)
        >>> x, y = GaugeMatcher.transform_gauge_coords(
        ...     lon=-98.5, lat=29.5, target_crs='EPSG:6556'
        ... )
        >>> print(f"X: {x:.2f}, Y: {y:.2f}")
        X: 3043123.45, Y: 13685432.10

        >>> # Transform to UTM Zone 17N (meters)
        >>> x, y = GaugeMatcher.transform_gauge_coords(
        ...     lon=-81.0, lat=35.5, target_crs='EPSG:32617'
        ... )
        """
        try:
            from pyproj import Transformer

            # Create transformer from WGS84 to target CRS
            transformer = Transformer.from_crs(
                "EPSG:4326",  # WGS84
                target_crs,
                always_xy=True  # Use (lon, lat) order instead of (lat, lon)
            )

            # USGS services can return coordinates as text
            lon, lat = float(lon), float(lat)

            # Transform coordinates
            x, y = transformer.transform(lon, lat)

            logger.debug(f"Transformed ({lon:.6f}, {lat:.6f}) WGS84 -> "
                        f"({x:.2f}, {y:.2f}) {target_crs}")

            return x, y

        except Exception as e:
            error_msg = f"Failed to transform coordinates from WGS84 to {target_crs}: {e}"
            logger.error(error_msg)
            raise GaugeMatchingError(error_msg) from e

    @staticmethod
    @log_call
    def match_gauge_to_cross_section(
        gauge_lon: float,
        gauge_lat: float,
        hdf_path: Union[str, Path],
        max_distance_m: float = 1000.0
    ) -> Optional[Dict[str, Any]]:
        """
        Find nearest cross section to gauge location.

        Transforms gauge coordinates to project CRS, extracts all cross sections
        from HDF geometry file, and finds the nearest one using spatial indexing.

        Parameters
        ----------
        gauge_lon : float
            Gauge longitude in WGS84 (decimal degrees)
        gauge_lat : float
            Gauge latitude in WGS84 (decimal degrees)
        hdf_path : str or Path
            Path to HEC-RAS geometry HDF file (.g##.hdf)
        max_distance_m : float, default 1000.0
            Maximum search distance in meters, whatever the project units.
            Matches beyond this distance are rejected.

        Returns
        -------
        dict or None
            Match information if successful, None if no match found within max_distance:
            - 'river' (str): River name
            - 'reach' (str): Reach name
            - 'station' (str): River station
            - 'distance_m' (float): Distance in meters from gauge to the
                                     cross section cut line centroid
            - 'match_quality' (str): 'excellent' (<100m), 'good' (<500m),
                                     'fair' (<1000m), 'poor' (>1000m)
            - 'gauge_lon' (float): Original gauge longitude
            - 'gauge_lat' (float): Original gauge latitude
            - 'xs_x' (float): Cross section X coordinate in project CRS
            - 'xs_y' (float): Cross section Y coordinate in project CRS

        Raises
        ------
        GaugeMatchingError
            If HDF file cannot be read or CRS transformation fails

        Examples
        --------
        >>> match = GaugeMatcher.match_gauge_to_cross_section(
        ...     gauge_lon=-98.5,
        ...     gauge_lat=29.5,
        ...     hdf_path='model.g01.hdf',
        ...     max_distance_m=500.0
        ... )
        >>> if match:
        ...     print(f"Matched to {match['river']}, {match['reach']}, "
        ...           f"RS {match['station']} ({match['match_quality']})")
        Matched to Colorado River, Reach 1, RS 12345.67 (good)
        """
        try:
            hdf_path = Path(hdf_path)
            # USGS services can return coordinates as text
            gauge_lon, gauge_lat = float(gauge_lon), float(gauge_lat)

            # Get project CRS from HDF file
            crs = HdfBase.get_projection(hdf_path)
            if crs is None:
                raise GaugeMatchingError(f"Could not determine CRS from {hdf_path}")

            logger.info(f"Using project CRS: {crs}")

            # Transform gauge coordinates to project CRS
            gauge_x, gauge_y = GaugeMatcher.transform_gauge_coords(
                gauge_lon, gauge_lat, crs
            )

            # Extract cross sections from HDF
            xs_gdf = HdfXsec.get_cross_sections(hdf_path)
            if xs_gdf.empty:
                logger.warning(f"No cross sections found in {hdf_path}")
                return None

            logger.info(f"Found {len(xs_gdf)} cross sections in model")

            # Calculate centroid of each cross section for distance calculation
            from shapely.geometry import Point
            xs_gdf['centroid'] = xs_gdf.geometry.centroid
            xs_gdf['centroid_x'] = xs_gdf.centroid.x
            xs_gdf['centroid_y'] = xs_gdf.centroid.y

            # Calculate distance from gauge to each cross section centroid
            # and convert from project units (often US survey feet) to meters
            xs_gdf['distance'] = np.sqrt(
                (xs_gdf['centroid_x'] - gauge_x)**2 +
                (xs_gdf['centroid_y'] - gauge_y)**2
            ) * GaugeMatcher._meters_per_crs_unit(crs)

            # Find nearest cross section
            nearest_idx = xs_gdf['distance'].idxmin()
            nearest_xs = xs_gdf.loc[nearest_idx]
            distance = nearest_xs['distance']

            # Check if within max distance
            if distance > max_distance_m:
                logger.warning(
                    f"Nearest cross section is {distance:.1f}m away, "
                    f"exceeds max_distance_m={max_distance_m}"
                )
                return None

            # Classify match quality
            if distance < 100:
                quality = 'excellent'
            elif distance < 500:
                quality = 'good'
            elif distance < 1000:
                quality = 'fair'
            else:
                quality = 'poor'

            # Build match result
            match_info = {
                'river': str(nearest_xs['River']),
                'reach': str(nearest_xs['Reach']),
                'station': str(nearest_xs['RS']),
                'distance_m': float(distance),
                'match_quality': quality,
                'gauge_lon': float(gauge_lon),
                'gauge_lat': float(gauge_lat),
                'xs_x': float(nearest_xs['centroid_x']),
                'xs_y': float(nearest_xs['centroid_y'])
            }

            logger.info(
                f"Matched gauge ({gauge_lon:.6f}, {gauge_lat:.6f}) to XS "
                f"{match_info['river']}, {match_info['reach']}, RS {match_info['station']} "
                f"at {distance:.1f}m ({quality})"
            )

            return match_info

        except Exception as e:
            error_msg = f"Failed to match gauge to cross section: {e}"
            logger.error(error_msg)
            raise GaugeMatchingError(error_msg) from e

    @staticmethod
    @log_call
    def match_gauge_to_2d_area(
        gauge_lon: float,
        gauge_lat: float,
        hdf_path: Union[str, Path]
    ) -> Optional[Dict[str, Any]]:
        """
        Find 2D flow area containing gauge location.

        Transforms gauge coordinates to project CRS and checks if the point
        falls within any 2D flow area perimeter polygon.

        Parameters
        ----------
        gauge_lon : float
            Gauge longitude in WGS84 (decimal degrees)
        gauge_lat : float
            Gauge latitude in WGS84 (decimal degrees)
        hdf_path : str or Path
            Path to HEC-RAS geometry HDF file (.g##.hdf)

        Returns
        -------
        dict or None
            Match information if gauge is within a 2D area, None otherwise:
            - 'area_name' (str): 2D flow area name
            - 'area_type' (str): 'mesh' (currently only mesh areas supported)
            - 'contains_gauge' (bool): True if gauge is within area
            - 'gauge_lon' (float): Original gauge longitude
            - 'gauge_lat' (float): Original gauge latitude
            - 'gauge_x' (float): Gauge X coordinate in project CRS
            - 'gauge_y' (float): Gauge Y coordinate in project CRS

        Raises
        ------
        GaugeMatchingError
            If HDF file cannot be read or CRS transformation fails

        Examples
        --------
        >>> match = GaugeMatcher.match_gauge_to_2d_area(
        ...     gauge_lon=-98.5,
        ...     gauge_lat=29.5,
        ...     hdf_path='model.g01.hdf'
        ... )
        >>> if match:
        ...     print(f"Gauge is within 2D area: {match['area_name']}")
        Gauge is within 2D area: Detention Basin
        """
        try:
            hdf_path = Path(hdf_path)
            # USGS services can return coordinates as text
            gauge_lon, gauge_lat = float(gauge_lon), float(gauge_lat)

            # Get project CRS from HDF file
            crs = HdfBase.get_projection(hdf_path)
            if crs is None:
                raise GaugeMatchingError(f"Could not determine CRS from {hdf_path}")

            # Transform gauge coordinates to project CRS
            gauge_x, gauge_y = GaugeMatcher.transform_gauge_coords(
                gauge_lon, gauge_lat, crs
            )

            # Create gauge point
            from shapely.geometry import Point
            gauge_point = Point(gauge_x, gauge_y)

            # Extract 2D flow areas from HDF
            mesh_gdf = HdfMesh.get_mesh_areas(hdf_path)
            if mesh_gdf.empty:
                logger.info(f"No 2D flow areas found in {hdf_path}")
                return None

            logger.info(f"Found {len(mesh_gdf)} 2D flow areas in model")

            # Check which area contains the gauge point
            for idx, row in mesh_gdf.iterrows():
                if row.geometry.contains(gauge_point):
                    match_info = {
                        'area_name': str(row['mesh_name']),
                        'area_type': 'mesh',
                        'contains_gauge': True,
                        'gauge_lon': float(gauge_lon),
                        'gauge_lat': float(gauge_lat),
                        'gauge_x': float(gauge_x),
                        'gauge_y': float(gauge_y)
                    }

                    logger.info(
                        f"Gauge ({gauge_lon:.6f}, {gauge_lat:.6f}) is within "
                        f"2D area '{match_info['area_name']}'"
                    )

                    return match_info

            # No containing area found
            logger.info(
                f"Gauge ({gauge_lon:.6f}, {gauge_lat:.6f}) is not within "
                f"any 2D flow area"
            )
            return None

        except Exception as e:
            error_msg = f"Failed to match gauge to 2D area: {e}"
            logger.error(error_msg)
            raise GaugeMatchingError(error_msg) from e

    # ------------------------------------------------------------------
    # 2D cell / face matching
    # ------------------------------------------------------------------

    @staticmethod
    def _validated_max_distance_m(max_distance_m: Any) -> float:
        if (
            isinstance(max_distance_m, bool)
            or not isinstance(max_distance_m, (int, float, np.integer, np.floating))
            or not math.isfinite(float(max_distance_m))
            or float(max_distance_m) <= 0
        ):
            raise ValueError(
                f"max_distance_m must be a positive, finite number of metres, "
                f"got {max_distance_m!r}"
            )
        return float(max_distance_m)

    @staticmethod
    def _mesh_crs_context(gdf: 'GeoDataFrame', label: str):
        """Return ``(crs, unit_name, metres_per_unit)`` or refuse the geometry."""
        crs = getattr(gdf, "crs", None)
        if crs is None:
            raise GaugeMatchingError(
                f"{label} has no CRS; refusing to compare gauge coordinates "
                "against unreferenced geometry. Set the model CRS first."
            )
        if crs.is_geographic:
            raise GaugeMatchingError(
                f"{label} is in a geographic CRS ({crs.name}); distances would be "
                "in degrees. Reproject the geometry to the model's projected CRS."
            )
        try:
            axis = crs.axis_info[0]
            factor = float(axis.unit_conversion_factor)
            unit_name = str(axis.unit_name)
        except (IndexError, TypeError, ValueError, AttributeError) as exc:
            raise GaugeMatchingError(
                f"{label} CRS ({crs.name}) has no usable linear unit"
            ) from exc
        if not math.isfinite(factor) or factor <= 0:
            raise GaugeMatchingError(
                f"{label} CRS ({crs.name}) has an invalid linear unit factor {factor!r}"
            )
        return crs, unit_name, factor

    @staticmethod
    def _gauge_xy_in_crs(gauge_lon: float, gauge_lat: float, gauge_crs: Any, target_crs) -> tuple:
        """Validate the gauge coordinates and reproject them into ``target_crs``."""
        from pyproj import CRS, Transformer

        try:
            lon, lat = float(gauge_lon), float(gauge_lat)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid gauge coordinates ({gauge_lon!r}, {gauge_lat!r})") from exc
        if not (math.isfinite(lon) and math.isfinite(lat)):
            raise ValueError(f"Invalid gauge coordinates ({gauge_lon!r}, {gauge_lat!r}): must be finite")
        try:
            source = CRS.from_user_input(gauge_crs)
        except Exception as exc:
            raise GaugeMatchingError(f"Unrecognised gauge_crs {gauge_crs!r}: {exc}") from exc
        if source.is_geographic and not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError(
                f"Invalid gauge coordinates (longitude {lon}, latitude {lat}) for {source.name}"
            )
        if source == target_crs:
            return lon, lat
        try:
            x, y = Transformer.from_crs(source, target_crs, always_xy=True).transform(lon, lat)
        except Exception as exc:
            raise GaugeMatchingError(
                f"Failed to transform gauge coordinates from {source.name} to {target_crs.name}: {exc}"
            ) from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise GaugeMatchingError(
                f"Gauge ({lon}, {lat}) cannot be represented in {target_crs.name}"
            )
        return float(x), float(y)

    @staticmethod
    def _match_2d_element(
        kind: str,
        gauge_lon: float,
        gauge_lat: float,
        gdf: 'GeoDataFrame',
        *,
        id_column: str,
        mesh_name: Optional[str],
        max_distance_m: float,
        gauge_crs: Any,
        exclude_ghost_cells: bool,
        assume_physical_cells: bool = False,
    ) -> Optional[Dict[str, Any]]:
        from shapely.geometry import Point

        max_distance_m = GaugeMatcher._validated_max_distance_m(max_distance_m)
        missing = [c for c in ("mesh_name", id_column, "geometry") if c not in gdf.columns]
        if missing and not gdf.empty:
            raise GaugeMatchingError(f"2D {kind} table is missing columns: {missing}")
        crs, unit_name, factor = GaugeMatcher._mesh_crs_context(gdf, f"2D {kind} geometry")
        gauge_x, gauge_y = GaugeMatcher._gauge_xy_in_crs(gauge_lon, gauge_lat, gauge_crs, crs)

        if gdf.empty:
            logger.info(f"No 2D {kind} geometry to search")
            return None
        if exclude_ghost_cells and kind == "cell":
            if "is_ghost_cell" in gdf.columns:
                gdf = gdf[~gdf["is_ghost_cell"].fillna(False).astype(bool)]
                if gdf.empty:
                    return None
            elif not assume_physical_cells:
                # HdfMesh.get_mesh_cell_points() returns ghost centers by default and
                # carries no ghost flag, so ghost status cannot be checked here.
                raise GaugeMatchingError(
                    "Cannot exclude ghost cells: the cell table has no 'is_ghost_cell' "
                    "column. Read it with HdfMesh.get_mesh_cell_points(..., "
                    "include_ghost_cells=False) and pass assume_physical_cells=True, "
                    "or pass exclude_ghost_cells=False to search every center."
                )
        gdf = gdf.reset_index(drop=True)

        available = list(dict.fromkeys(gdf["mesh_name"].astype(str)))
        if mesh_name is not None and str(mesh_name) not in available:
            raise GaugeMatchingError(
                f"Mesh {mesh_name!r} not found; available 2D flow areas: {available}"
            )
        candidates = [str(mesh_name)] if mesh_name is not None else available
        gdf = gdf.assign(mesh_name=gdf["mesh_name"].astype(str))

        finder = HdfMesh.find_nearest_cell if kind == "cell" else HdfMesh.find_nearest_face
        point = Point(gauge_x, gauge_y)
        best = None  # (distance, mesh, element_id)
        for name in candidates:
            element_id, distance = finder(point, gdf, mesh_name=name)
            if element_id is None or distance is None:
                continue
            if best is None or distance < best[0]:
                best = (float(distance), name, int(element_id))
        if best is None:
            return None

        distance, best_mesh, element_id = best
        distance_m = distance * factor
        if distance_m > max_distance_m:
            logger.warning(
                f"Nearest 2D {kind} is {distance_m:.2f} m from gauge "
                f"({gauge_lon}, {gauge_lat}); exceeds max_distance_m={max_distance_m}"
            )
            return None

        result = {
            "mesh_name": best_mesh,
            id_column: element_id,
            "distance": distance,
            "distance_m": distance_m,
            "crs": HdfUtils.format_crs(crs),
            "crs_unit": unit_name,
            "max_distance_m": max_distance_m,
            "gauge_lon": gauge_lon,
            "gauge_lat": gauge_lat,
            "gauge_x": gauge_x,
            "gauge_y": gauge_y,
        }
        logger.info(
            f"Matched gauge ({gauge_lon}, {gauge_lat}) to 2D {kind} {element_id} "
            f"in '{best_mesh}' at {distance_m:.2f} m"
        )
        return result

    @staticmethod
    @log_call
    def match_gauge_to_2d_cell(
        gauge_lon: float,
        gauge_lat: float,
        cell_points_gdf: 'GeoDataFrame',
        *,
        max_distance_m: float,
        mesh_name: Optional[str] = None,
        gauge_crs: Any = "EPSG:4326",
        exclude_ghost_cells: bool = True,
        assume_physical_cells: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Find the 2D cell whose center is nearest to a gauge.

        Wraps :meth:`HdfMesh.find_nearest_cell` with explicit CRS handling: the
        cell table must carry a projected CRS (a missing or geographic CRS is
        refused, so degrees are never compared with feet), and the gauge is
        reprojected into it. ``max_distance_m`` is always metres, converted from
        the CRS's own linear unit.

        Parameters
        ----------
        gauge_lon, gauge_lat : float
            Gauge coordinates in ``gauge_crs`` (WGS84 lon/lat by default).
        cell_points_gdf : GeoDataFrame
            Cell centers with ``mesh_name``, ``cell_id`` and a CRS, e.g.
            ``HdfMesh.get_mesh_cell_points(geom_hdf, include_ghost_cells=False)``.
            ``get_mesh_cell_points`` returns ghost centers by default and does not
            flag them, so ghost exclusion needs either an ``is_ghost_cell`` column
            or ``assume_physical_cells=True`` (see below).
        max_distance_m : float
            Required cutoff in metres; farther matches return None.
        mesh_name : str, optional
            Restrict the search to one 2D flow area. Without it every area is
            searched and the nearest cell wins (``cell_id`` repeats between
            areas, so ``mesh_name`` is part of the result key).
        gauge_crs : CRS-like, default "EPSG:4326"
            CRS of ``gauge_lon``/``gauge_lat``.
        exclude_ghost_cells : bool, default True
            Skip ghost cells (they carry placeholder results). Rows flagged in an
            ``is_ghost_cell`` column are dropped. Without that column the table's
            ghost status cannot be checked, so the call fails closed with
            ``GaugeMatchingError`` unless ``assume_physical_cells=True``; pass
            ``exclude_ghost_cells=False`` to search every center instead.
        assume_physical_cells : bool, default False
            Caller's assertion that the table holds physical cells only (read with
            ``include_ghost_cells=False``). Only consulted when ghosts are to be
            excluded and no ``is_ghost_cell`` column exists.

        Returns
        -------
        dict or None
            ``mesh_name``, ``cell_id``, ``distance`` (CRS units), ``distance_m``,
            ``crs``, ``crs_unit``, ``max_distance_m``, ``gauge_lon``, ``gauge_lat``,
            ``gauge_x``, ``gauge_y`` (mesh CRS); None when no cell is within
            ``max_distance_m``.

        Raises
        ------
        ValueError
            For a non-positive/non-finite ``max_distance_m`` or invalid coordinates.
        GaugeMatchingError
            For a missing/geographic CRS, an unknown ``mesh_name`` or a failed
            reprojection.
        """
        return GaugeMatcher._match_2d_element(
            "cell", gauge_lon, gauge_lat, cell_points_gdf, id_column="cell_id",
            mesh_name=mesh_name, max_distance_m=max_distance_m,
            gauge_crs=gauge_crs, exclude_ghost_cells=exclude_ghost_cells,
            assume_physical_cells=assume_physical_cells,
        )

    @staticmethod
    @log_call
    def match_gauge_to_2d_face(
        gauge_lon: float,
        gauge_lat: float,
        cell_faces_gdf: 'GeoDataFrame',
        *,
        max_distance_m: float,
        mesh_name: Optional[str] = None,
        gauge_crs: Any = "EPSG:4326",
    ) -> Optional[Dict[str, Any]]:
        """
        Find the 2D cell face nearest to a gauge.

        Same CRS and distance rules as :meth:`match_gauge_to_2d_cell`, using
        :meth:`HdfMesh.find_nearest_face` on the face lines from
        ``HdfMesh.get_mesh_cell_faces``. Returns ``face_id`` instead of
        ``cell_id``; ``distance`` is to the face line, not its midpoint.
        """
        return GaugeMatcher._match_2d_element(
            "face", gauge_lon, gauge_lat, cell_faces_gdf, id_column="face_id",
            mesh_name=mesh_name, max_distance_m=max_distance_m,
            gauge_crs=gauge_crs, exclude_ghost_cells=False,
        )

    @staticmethod
    def _with_project_crs(gdf: 'GeoDataFrame', project_crs: Optional[str], label: str):
        """Fill a missing CRS from the HDF projection; refuse a conflicting one."""
        if gdf is None or gdf.empty:
            return gdf
        if gdf.crs is None:
            if project_crs is None:
                raise GaugeMatchingError(
                    f"{label} has no CRS and the geometry HDF has no resolvable "
                    "projection; cannot place the gauge on the mesh."
                )
            return gdf.set_crs(project_crs)
        if project_crs is not None and not HdfUtils.crs_equivalent(gdf.crs, project_crs):
            raise GaugeMatchingError(
                f"{label} CRS ({gdf.crs.name}) conflicts with the geometry HDF "
                f"projection ({project_crs}); refusing to guess."
            )
        return gdf

    @staticmethod
    @log_call
    def match_gauge_to_2d_elements(
        gauge_lon: float,
        gauge_lat: float,
        geom_hdf: Union[str, Path],
        *,
        max_distance_m: float,
        mesh_name: Optional[str] = None,
        gauge_crs: Any = "EPSG:4326",
        exclude_ghost_cells: bool = True,
        include_faces: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Match a gauge to the nearest 2D cell and face of a geometry HDF.

        Reads cell centers (ghost cells excluded by default) and faces with
        ``HdfMesh``, takes the project CRS from ``HdfBase.get_projection``,
        and applies :meth:`match_gauge_to_2d_cell` / :meth:`match_gauge_to_2d_face`.
        Geometry without a CRS receives the HDF projection; geometry whose CRS
        conflicts with it is refused. The face is searched in the matched cell's
        mesh so ``mesh_name``, ``cell_id`` and ``face_id`` refer to one area.

        Returns
        -------
        dict or None
            ``mesh_name``, ``cell_id``, ``cell_distance``, ``cell_distance_m``,
            ``face_id``, ``face_distance``, ``face_distance_m``, ``crs``,
            ``crs_unit``, ``max_distance_m``, ``gauge_lon``, ``gauge_lat``,
            ``gauge_x``, ``gauge_y``. Cell or face fields are None when that
            element is beyond ``max_distance_m`` (or ``include_faces=False``);
            None overall when neither is within range.
        """
        geom_hdf = Path(geom_hdf)
        max_distance_m = GaugeMatcher._validated_max_distance_m(max_distance_m)
        project_crs = HdfBase.get_projection(geom_hdf)

        cells = HdfMesh.get_mesh_cell_points(
            geom_hdf, include_ghost_cells=not exclude_ghost_cells
        )
        cells = GaugeMatcher._with_project_crs(cells, project_crs, "2D cell geometry")
        cell = None
        if cells is not None and not cells.empty:
            cell = GaugeMatcher.match_gauge_to_2d_cell(
                gauge_lon, gauge_lat, cells, max_distance_m=max_distance_m,
                mesh_name=mesh_name, gauge_crs=gauge_crs,
                exclude_ghost_cells=exclude_ghost_cells,
                assume_physical_cells=True,  # read with include_ghost_cells=False above
            )

        face = None
        if include_faces:
            faces = HdfMesh.get_mesh_cell_faces(geom_hdf)
            faces = GaugeMatcher._with_project_crs(faces, project_crs, "2D face geometry")
            if faces is not None and not faces.empty:
                target_mesh = cell["mesh_name"] if cell else mesh_name
                # get_mesh_cell_faces() skips meshes without face topology, so the
                # table can be non-empty yet lack the matched mesh; keep the cell.
                if target_mesh is not None and str(target_mesh) not in set(
                    faces["mesh_name"].astype(str)
                ):
                    logger.warning(
                        f"No face geometry for mesh '{target_mesh}' in {geom_hdf.name}; "
                        "returning the cell match without a face"
                    )
                else:
                    face = GaugeMatcher.match_gauge_to_2d_face(
                        gauge_lon, gauge_lat, faces, max_distance_m=max_distance_m,
                        mesh_name=target_mesh, gauge_crs=gauge_crs,
                    )

        if cell is None and face is None:
            return None
        base = cell or face
        return {
            "mesh_name": base["mesh_name"],
            "cell_id": cell["cell_id"] if cell else None,
            "cell_distance": cell["distance"] if cell else None,
            "cell_distance_m": cell["distance_m"] if cell else None,
            "face_id": face["face_id"] if face else None,
            "face_distance": face["distance"] if face else None,
            "face_distance_m": face["distance_m"] if face else None,
            "crs": base["crs"],
            "crs_unit": base["crs_unit"],
            "max_distance_m": max_distance_m,
            "gauge_lon": gauge_lon,
            "gauge_lat": gauge_lat,
            "gauge_x": base["gauge_x"],
            "gauge_y": base["gauge_y"],
        }

    @staticmethod
    @log_call
    def auto_match_gauges(
        gauges_gdf: 'GeoDataFrame',
        hdf_path: Union[str, Path],
        max_distance_m: float = 1000.0
    ) -> pd.DataFrame:
        """
        Automatically match multiple gauges to model locations.

        Takes a GeoDataFrame of gauges (typically from find_gauges_in_project())
        and attempts to match each to the nearest cross section. Also checks
        if gauges are within 2D flow areas.

        Parameters
        ----------
        gauges_gdf : GeoDataFrame
            GeoDataFrame with gauge information. Must contain 'dec_long_va' and
            'dec_lat_va' columns (standard USGS field names).
        hdf_path : str or Path
            Path to HEC-RAS geometry HDF file (.g##.hdf)
        max_distance_m : float, default 1000.0
            Maximum search distance for cross section matching, in meters

        Returns
        -------
        pd.DataFrame
            DataFrame with original gauge info plus matched model locations:
            - All original columns from gauges_gdf
            - 'matched_river' (str): River name (if matched to XS)
            - 'matched_reach' (str): Reach name (if matched to XS)
            - 'matched_station' (str): River station (if matched to XS)
            - 'match_distance_m' (float): Distance to nearest XS in meters
            - 'match_quality' (str): Match quality classification
            - 'in_2d_area' (bool): True if within a 2D flow area
            - '2d_area_name' (str): 2D area name (if applicable)

        Raises
        ------
        GaugeMatchingError
            If gauges_gdf is invalid or required columns are missing

        Examples
        --------
        >>> from ras_commander.usgs.spatial import find_gauges_in_project
        >>>
        >>> # Find gauges in project area
        >>> gauges_gdf = find_gauges_in_project('model.g01.hdf')
        >>>
        >>> # Match all gauges to model locations
        >>> matches_df = GaugeMatcher.auto_match_gauges(
        ...     gauges_gdf, 'model.g01.hdf', max_distance_m=500
        ... )
        >>>
        >>> # Display matched gauges
        >>> print(matches_df[['station_nm', 'matched_river', 'matched_station',
        ...                    'match_quality']])
        """
        try:
            # Validate input
            if gauges_gdf.empty:
                logger.warning("Empty GeoDataFrame provided, returning empty results")
                return pd.DataFrame()

            required_cols = ['dec_long_va', 'dec_lat_va']
            missing_cols = [col for col in required_cols if col not in gauges_gdf.columns]
            if missing_cols:
                raise GaugeMatchingError(
                    f"Missing required columns in gauges_gdf: {missing_cols}"
                )

            logger.info(f"Matching {len(gauges_gdf)} gauges to model locations")

            # Initialize result columns
            results = []

            # Match each gauge
            for idx, gauge in gauges_gdf.iterrows():
                gauge_dict = gauge.to_dict()

                lon = gauge['dec_long_va']
                lat = gauge['dec_lat_va']

                # Try cross section matching
                xs_match = GaugeMatcher.match_gauge_to_cross_section(
                    lon, lat, hdf_path, max_distance_m
                )

                if xs_match:
                    gauge_dict['matched_river'] = xs_match['river']
                    gauge_dict['matched_reach'] = xs_match['reach']
                    gauge_dict['matched_station'] = xs_match['station']
                    gauge_dict['match_distance_m'] = xs_match['distance_m']
                    gauge_dict['match_quality'] = xs_match['match_quality']
                else:
                    gauge_dict['matched_river'] = None
                    gauge_dict['matched_reach'] = None
                    gauge_dict['matched_station'] = None
                    gauge_dict['match_distance_m'] = None
                    gauge_dict['match_quality'] = 'no_match'

                # Try 2D area matching
                area_match = GaugeMatcher.match_gauge_to_2d_area(lon, lat, hdf_path)

                if area_match:
                    gauge_dict['in_2d_area'] = True
                    gauge_dict['2d_area_name'] = area_match['area_name']
                else:
                    gauge_dict['in_2d_area'] = False
                    gauge_dict['2d_area_name'] = None

                results.append(gauge_dict)

            # Create results DataFrame
            results_df = pd.DataFrame(results)

            # Summary statistics
            n_matched = (results_df['match_quality'] != 'no_match').sum()
            n_in_2d = results_df['in_2d_area'].sum()

            logger.info(
                f"Matching complete: {n_matched}/{len(results_df)} gauges matched to XS, "
                f"{n_in_2d} within 2D areas"
            )

            # Quality breakdown
            if n_matched > 0:
                quality_counts = results_df[
                    results_df['match_quality'] != 'no_match'
                ]['match_quality'].value_counts()
                logger.info(f"Match quality distribution: {quality_counts.to_dict()}")

            return results_df

        except Exception as e:
            error_msg = f"Failed to auto-match gauges: {e}"
            logger.error(error_msg)
            raise GaugeMatchingError(error_msg) from e


# Convenience functions for backward compatibility
def transform_gauge_coords(lon: float, lat: float, target_crs: str) -> tuple[float, float]:
    """Convenience wrapper for GaugeMatcher.transform_gauge_coords()."""
    return GaugeMatcher.transform_gauge_coords(lon, lat, target_crs)


def match_gauge_to_cross_section(
    gauge_lon: float,
    gauge_lat: float,
    hdf_path: Union[str, Path],
    max_distance_m: float = 1000.0
) -> Optional[Dict[str, Any]]:
    """Convenience wrapper for GaugeMatcher.match_gauge_to_cross_section()."""
    return GaugeMatcher.match_gauge_to_cross_section(
        gauge_lon, gauge_lat, hdf_path, max_distance_m
    )


def match_gauge_to_2d_area(
    gauge_lon: float,
    gauge_lat: float,
    hdf_path: Union[str, Path]
) -> Optional[Dict[str, Any]]:
    """Convenience wrapper for GaugeMatcher.match_gauge_to_2d_area()."""
    return GaugeMatcher.match_gauge_to_2d_area(gauge_lon, gauge_lat, hdf_path)


def match_gauge_to_2d_cell(*args, **kwargs) -> Optional[Dict[str, Any]]:
    """Convenience wrapper for GaugeMatcher.match_gauge_to_2d_cell()."""
    return GaugeMatcher.match_gauge_to_2d_cell(*args, **kwargs)


def match_gauge_to_2d_face(*args, **kwargs) -> Optional[Dict[str, Any]]:
    """Convenience wrapper for GaugeMatcher.match_gauge_to_2d_face()."""
    return GaugeMatcher.match_gauge_to_2d_face(*args, **kwargs)


def match_gauge_to_2d_elements(*args, **kwargs) -> Optional[Dict[str, Any]]:
    """Convenience wrapper for GaugeMatcher.match_gauge_to_2d_elements()."""
    return GaugeMatcher.match_gauge_to_2d_elements(*args, **kwargs)


def auto_match_gauges(
    gauges_gdf: 'GeoDataFrame',
    hdf_path: Union[str, Path],
    max_distance_m: float = 1000.0
) -> pd.DataFrame:
    """Convenience wrapper for GaugeMatcher.auto_match_gauges()."""
    return GaugeMatcher.auto_match_gauges(gauges_gdf, hdf_path, max_distance_m)
