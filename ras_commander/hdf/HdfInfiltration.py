"""
Class: HdfInfiltration

A comprehensive class for handling infiltration-related operations in HEC-RAS HDF geometry files.
This class provides methods for managing infiltration parameters, soil statistics, and raster data processing.

Key Features:
- Infiltration parameter management (scaling, setting, retrieving)
- Soil statistics calculation and analysis
- Raster data processing and mapping
- Weighted parameter calculations
- Data export and file management

Methods:
1. Geometry File Override Management:
   - create_infiltration_override_regions(): Native RASMapper region creation
   - get/set/scale_infiltration_region_overrides(): One native region table
   - set/scale_infiltration_base_overrides(): Geometry-wide fallback editing
   - get_infiltration_baseoverrides(): Read-only geometry-wide extraction

2. Raster and Mapping Operations (uses rasmap_df HDF files):
   - get_infiltration_map(): Reads infiltration raster map from rasmap_df HDF file
   - calculate_soil_statistics(): Processes zonal statistics for soil analysis

3. Soil Analysis (uses rasmap_df HDF files):
   - get_significant_mukeys(): Identifies mukeys above percentage threshold
   - calculate_total_significant_percentage(): Computes total coverage of significant mukeys
   - get_infiltration_parameters(): Retrieves parameters for specific mukey
   - calculate_weighted_parameters(): Computes weighted average parameters

4. Data Management (uses rasmap_df HDF files):
   - save_statistics(): Exports soil statistics to CSV

Constants:
- SQM_TO_ACRE: Conversion factor from square meters to acres (0.000247105)
- SQM_TO_SQMILE: Conversion factor from square meters to square miles (3.861e-7)

Dependencies:
- pathlib: Path handling
- pandas: Data manipulation
- geopandas: Geospatial data processing
- h5py: HDF file operations
- rasterstats: Zonal statistics calculation (optional)

Note:
- Geometry override writers delegate HDF schema authoring to RasMapperLib
- Methods in sections 2-4 work with HDF files from rasmap_df by default
- Public methods are static and use centralized call logging
- The class is designed to work with both HEC-RAS geometry files and rasmap_df HDF files
"""
from pathlib import Path
import h5py
import numpy as np
import pandas as pd
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
import warnings
from .HdfBase import HdfBase
from .HdfUtils import HdfUtils
from ._model_scale import model_metres_per_unit
from .._areal_scale import extent_points
from ..Decorators import standardize_input, log_call
from ..LoggingConfig import get_logger
from ..fast_hdf import read_typed, reraise_required
from .._rasmap_schema import rasmap_dataframe_is_usable

if TYPE_CHECKING:
    import geopandas as gpd

logger = get_logger(__name__)

class HdfInfiltration:
        
    """
    A class for handling infiltration-related operations on HEC-RAS HDF geometry files.

    This class provides methods to extract and modify infiltration data from HEC-RAS HDF geometry files,
    including base overrides of infiltration parameters.
    """

    # Constants for unit conversion
    SQM_TO_ACRE = 0.000247105
    SQM_TO_SQMILE = 3.861e-7

    @staticmethod
    def _format_log_samples(items: List[str], max_items: int = 5) -> str:
        """Return a compact sample list for aggregate log messages."""
        sample = ", ".join(str(item) for item in items[:max_items])
        if len(items) > max_items:
            sample = f"{sample}, ... plus {len(items) - max_items} more"
        return sample

    @staticmethod
    def _log_raster_mesh_diagnostics(
        raster_label: str,
        total_meshes: int,
        no_stats_meshes: List[str],
        nodata_only_meshes: List[str],
        mesh_errors: List[str],
    ) -> None:
        """Emit concise raster-stat diagnostic summaries after mesh loops."""
        if no_stats_meshes:
            logger.warning(
                f"No {raster_label} raster stats for {len(no_stats_meshes)}/{total_meshes} "
                f"2D flow area(s); first: {HdfInfiltration._format_log_samples(no_stats_meshes)}"
            )
        if nodata_only_meshes:
            logger.warning(
                f"Only NoData {raster_label} pixels for {len(nodata_only_meshes)}/{total_meshes} "
                f"2D flow area(s); first: {HdfInfiltration._format_log_samples(nodata_only_meshes)}"
            )
        if mesh_errors:
            logger.warning(
                f"Failed {raster_label} raster statistics for {len(mesh_errors)}/{total_meshes} "
                f"2D flow area(s); first: {HdfInfiltration._format_log_samples(mesh_errors)}"
            )

    # Valid infiltration variables for preprocessed cell-level data
    INFILTRATION_VARIABLES = [
        'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate',
        'Maximum Deficit', 'Initial Deficit', 'Potential Percolation Rate',
        'Wetting Front Suction', 'Saturated Hydraulic Conductivity',
        'Initial Soil Water Content', 'Saturated Soil Water Content',
    ]

    @staticmethod
    def _resolve_rasmap_hdf_path(
        explicit_path: Optional[Union[str, Path]],
        column: str,
        ras_object: Any = None,
    ) -> Path:
        """Resolve an explicit path or the first usable ``rasmap_df`` value."""
        layer_label = {
            "infiltration_hdf_path": "infiltration",
            "soil_layer_path": "soil",
            "landcover_hdf_path": "land cover",
        }.get(column, column)
        if explicit_path is not None:
            return Path(explicit_path)

        if ras_object is None:
            from ..RasPrj import ras

            ras_object = ras

        rasmap_df = getattr(ras_object, "rasmap_df", None)
        if rasmap_df is None or rasmap_df.empty:
            raise ValueError(
                f"No {column} was provided and rasmap_df has no summary row. "
                "Pass the HDF path explicitly or initialize a project with a "
                "usable RASMapper layer."
            )

        summary = rasmap_df.iloc[0]
        status = summary.get("rasmap_status")
        rasmap_path = summary.get("rasmap_path")
        context = f"rasmap_status={status!r}"
        if rasmap_path:
            context += f", rasmap_path={rasmap_path!r}"

        if not rasmap_dataframe_is_usable(rasmap_df):
            detail = summary.get("rasmap_error")
            if detail:
                context += f", rasmap_error={detail!r}"
            raise ValueError(
                f"Cannot resolve {column} from rasmap_df ({context}). Pass "
                "the HDF path explicitly or correct the RASMapper configuration."
            )

        candidates = summary.get(column)
        if isinstance(candidates, (list, tuple, np.ndarray)) and len(candidates):
            candidate = candidates[0]
            if candidate not in (None, ""):
                return Path(candidate)
        elif isinstance(candidates, (str, Path)) and str(candidates):
            return Path(candidates)

        field_errors = summary.get("rasmap_field_errors", {})
        if isinstance(field_errors, dict) and column in field_errors:
            raise ValueError(
                f"Cannot resolve {column} because that RASMapper field failed "
                f"to parse ({context}): {field_errors[column]}"
            )

        raise ValueError(
            f"No {layer_label} layer is configured in rasmap_df ({context}). Pass "
            "the HDF path explicitly or add the corresponding layer in RASMapper."
        )

    @staticmethod
    def _is_nodata_value(value: Any, no_data: Any) -> bool:
        """Return True when a categorical raster value should be ignored."""
        if value is None:
            return True
        if no_data is None:
            return False
        try:
            if pd.isna(no_data) and pd.isna(value):
                return True
        except TypeError:
            pass
        return value == no_data

    @staticmethod
    def _get_linear_unit_to_meter(crs: Any) -> float:
        """Return the linear-unit conversion factor from CRS units to meters."""
        if crs is None:
            raise ValueError(
                "Raster CRS is missing. Cannot compute area_sqm, area_acres, "
                "or area_sqmiles without a projected CRS."
            )

        if getattr(crs, 'is_geographic', False):
            raise ValueError(
                "Raster CRS is geographic. Cannot compute area_sqm, "
                "area_acres, or area_sqmiles from angular units."
            )

        linear_units_factor = getattr(crs, 'linear_units_factor', None)
        if linear_units_factor is None:
            raise ValueError(
                "Raster CRS does not report a linear unit factor. Cannot "
                "compute area_sqm, area_acres, or area_sqmiles."
            )

        if isinstance(linear_units_factor, tuple):
            linear_units_factor = linear_units_factor[1]

        return float(linear_units_factor)

    @staticmethod
    def _get_raster_cell_area_sqm(raster_src: Any) -> float:
        """Return raster cell area in square meters."""
        transform = raster_src.transform
        cell_area_native = abs(
            (transform.a * transform.e) - (transform.b * transform.d)
        )
        if cell_area_native <= 0:
            raise ValueError(
                "Raster transform does not define a positive cell area."
            )
        linear_unit_to_meter = HdfInfiltration._get_linear_unit_to_meter(
            getattr(raster_src, 'crs', None)
        )
        return cell_area_native * (linear_unit_to_meter ** 2)

    @staticmethod
    def _categorical_counts_to_area_sqm(
        stats: Dict[Any, Any],
        no_data: Any,
        cell_area_sqm: float,
    ) -> Tuple[Dict[Any, float], float]:
        """Convert categorical pixel counts into square-meter areas."""
        area_by_value = {}
        total_area_sqm = 0.0

        for raster_val, pixel_count in stats.items():
            if HdfInfiltration._is_nodata_value(raster_val, no_data):
                continue

            area_sqm = float(pixel_count) * cell_area_sqm
            area_by_value[raster_val] = area_sqm
            total_area_sqm += area_sqm

        return area_by_value, total_area_sqm

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_preprocessed_infiltration(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        variable: str = 'Curve Number',
        ras_object=None
    ) -> pd.DataFrame:
        """
        Read preprocessed per-cell infiltration values from geometry HDF.

        Returns the exact per-cell infiltration parameter values that HEC-RAS
        uses in computation, from
        ``/Geometry/2D Flow Areas/{mesh}/Infiltration/{variable}``.
        These reflect all overrides (base + calibration regions) as resolved
        during geometry preprocessing.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            mesh_name: Specific 2D flow area. If None, reads all.
            variable: Infiltration variable name. Common values:
                'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'
            ras_object (RasPrj, optional): Optional RasPrj object for path resolution.

        Returns:
            DataFrame with columns: mesh_name, cell_id, value

        Example:
            >>> cn = HdfInfiltration.get_preprocessed_infiltration("01", variable='Curve Number')
        """
        results = []

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                areas_path = "Geometry/2D Flow Areas"
                if areas_path not in hdf_file:
                    logger.warning(f"No 2D Flow Areas found in {hdf_path}")
                    return pd.DataFrame(columns=['mesh_name', 'cell_id', 'value'])

                areas_group = hdf_file[areas_path]

                for area_name in areas_group:
                    # Skip datasets - only process groups (mesh perimeters)
                    if not isinstance(areas_group[area_name], h5py.Group):
                        continue
                    if mesh_name is not None and area_name != mesh_name:
                        continue

                    area = areas_group[area_name]
                    var_path = f"Infiltration/{variable}"

                    if var_path not in area:
                        logger.debug(f"No '{variable}' data for mesh '{area_name}'")
                        continue

                    values = read_typed(area[var_path])
                    n_cells = len(values)

                    area_df = pd.DataFrame({
                        'mesh_name': [area_name] * n_cells,
                        'cell_id': range(n_cells),
                        'value': values.astype(float),
                    })
                    results.append(area_df)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading preprocessed infiltration from {hdf_path}: {e}")
            return pd.DataFrame(columns=['mesh_name', 'cell_id', 'value'])

        if not results:
            return pd.DataFrame(columns=['mesh_name', 'cell_id', 'value'])

        return pd.concat(results, ignore_index=True)

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_preprocessed_infiltration_stats(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        variable: str = 'Curve Number',
        ras_object=None
    ) -> pd.DataFrame:
        """
        Compute statistics on preprocessed per-cell infiltration values.

        Args:
            hdf_path: Geometry HDF path, plan number ("01"), or geometry number ("g01").
            mesh_name: Specific 2D flow area. If None, computes for all.
            variable: Infiltration variable name.
            ras_object (RasPrj, optional): Optional RasPrj object.

        Returns:
            DataFrame with columns: mesh_name, variable, n_cells,
            min_val, max_val, mean_val, median_val, std_val
        """
        df = HdfInfiltration.get_preprocessed_infiltration(
            hdf_path, mesh_name, variable, ras_object
        )

        if len(df) == 0:
            return pd.DataFrame(columns=[
                'mesh_name', 'variable', 'n_cells',
                'min_val', 'max_val', 'mean_val', 'median_val', 'std_val'
            ])

        stats = df.groupby('mesh_name').agg(
            n_cells=('value', 'count'),
            min_val=('value', 'min'),
            max_val=('value', 'max'),
            mean_val=('value', 'mean'),
            median_val=('value', 'median'),
            std_val=('value', 'std'),
        ).reset_index()
        stats['variable'] = variable

        return stats

    @staticmethod
    @log_call
    def get_infiltration_baseoverrides(hdf_path: Path) -> Optional[pd.DataFrame]:
        """
        Retrieve current infiltration parameters from a HEC-RAS geometry HDF file.
        Dynamically reads whatever columns are present in the table.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS geometry HDF file

        Returns
        -------
        Optional[pd.DataFrame]
            DataFrame containing infiltration parameters if successful, None if operation fails
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                table_path = '/Geometry/Infiltration/Base Overrides'
                if table_path not in hdf_file:
                    logger.debug(f"No infiltration data found in {hdf_path}")
                    return None

                # Get column info
                col_names, _, _ = HdfInfiltration._get_table_info(hdf_file, table_path)
                if not col_names:
                    logger.error("No columns found in infiltration table")
                    return None
                    
                # Read data
                data = read_typed(hdf_file[table_path])
                
                # Convert to DataFrame
                df_dict = {}
                for col in col_names:
                    values = data[col]
                    # Convert byte strings to regular strings if needed
                    if values.dtype.kind == 'S':
                        values = [v.decode('utf-8').strip() for v in values]
                    df_dict[col] = values
                
                return pd.DataFrame(df_dict)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading infiltration data from {hdf_path}: {str(e)}")
            return None
        


    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_region_names(hdf_path: Path) -> Optional[List[str]]:
        """Retrieve infiltration region names from a HEC-RAS geometry HDF file.

        Reads the ``Name`` field from the structured array at
        ``Geometry/Infiltration/Attributes``.

        Args:
            hdf_path: Path to the HEC-RAS geometry HDF file.

        Returns:
            A list of infiltration region name strings, or ``None`` if the
            dataset does not exist.

        Example
        -------
        >>> names = HdfInfiltration.get_infiltration_region_names("model.g01.hdf")
        >>> print(names)
        ['Grass', 'Paving - Concrete', 'Detention Pond']
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                attrs_path = "Geometry/Infiltration/Attributes"
                if attrs_path not in hdf_file:
                    logger.debug(f"No infiltration attributes found in {hdf_path}")
                    return None

                data = read_typed(hdf_file[attrs_path])
                names = list(np.vectorize(HdfUtils.convert_ras_string)(data['Name']))
                return names

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading infiltration region names from {hdf_path}: {str(e)}")
            return None

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_calibration_regions(hdf_path: Path) -> Optional[Dict[str, pd.DataFrame]]:
        """Retrieve infiltration calibration region data from a HEC-RAS geometry HDF file.

        Reads compound datasets from ``Geometry/Infiltration/Variables`` (e.g.
        Curve Number, Abstraction Ratio, Minimum Infiltration Rate) and builds
        a DataFrame for each, indexed by the infiltration region names from
        ``Geometry/Infiltration/Attributes``.

        Args:
            hdf_path: Path to the HEC-RAS geometry HDF file.

        Returns:
            A dictionary mapping variable names (e.g. ``"Curve Number"``) to
            DataFrames where rows are regions and columns are land cover / soil
            combinations, or ``None`` if the required paths do not exist.

        Example
        -------
        >>> regions = HdfInfiltration.get_infiltration_calibration_regions("model.g01.hdf")
        >>> print(regions.keys())
        dict_keys(['Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'])
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                variables_path = "Geometry/Infiltration/Variables"
                attrs_path = "Geometry/Infiltration/Attributes"

                if variables_path not in hdf_file or attrs_path not in hdf_file:
                    logger.debug(f"No infiltration variables or attributes found in {hdf_path}")
                    return None

                # Read region names
                attrs_data = read_typed(hdf_file[attrs_path])
                region_names = list(np.vectorize(HdfUtils.convert_ras_string)(attrs_data['Name']))

                result = {}
                variables_group = hdf_file[variables_path]

                for ds_name in variables_group:
                    data = read_typed(variables_group[ds_name])
                    df_dict = {}
                    for field_name in data.dtype.names:
                        values = data[field_name]
                        if values.dtype.kind == 'S':
                            values = [v.decode('utf-8').strip() for v in values]
                        df_dict[field_name] = values

                    df = pd.DataFrame(df_dict)
                    if len(df) == len(region_names):
                        df.index = region_names
                    result[ds_name] = df

                return result

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading infiltration calibration regions from {hdf_path}: {str(e)}")
            return None

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_region_polygons(hdf_path: Path) -> 'gpd.GeoDataFrame':
        """Retrieve infiltration region polygons from a HEC-RAS geometry HDF file.

        Reads polygon geometry from ``Geometry/Infiltration/Polygon Info``,
        ``Polygon Parts``, ``Polygon Points``, and region names from
        ``Geometry/Infiltration/Attributes``.

        Args:
            hdf_path: Path to the HEC-RAS geometry HDF file.

        Returns:
            A GeoDataFrame with columns ``region_id``, ``Name``, and
            ``geometry``. Returns an empty GeoDataFrame when the polygon
            layer is absent; missing siblings in a present layer raise.

        Read errors and malformed present polygon layers are logged and raised.

        Example
        -------
        >>> gdf = HdfInfiltration.get_infiltration_region_polygons("model.g01.hdf")
        >>> print(gdf[['Name', 'geometry']].head())
        """
        import geopandas as gpd
        from shapely.geometry import Polygon

        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                infiltration_path = "Geometry/Infiltration"
                if infiltration_path not in hdf_file:
                    return gpd.GeoDataFrame()

                infil_data = hdf_file[infiltration_path]

                polygon_datasets = ("Polygon Info", "Attributes", "Polygon Points")
                if "Polygon Info" not in infil_data and "Polygon Points" not in infil_data:
                    return gpd.GeoDataFrame()
                missing = [name for name in polygon_datasets if name not in infil_data]
                if missing:
                    raise ValueError(f"Missing polygon datasets: {missing}")

                region_ids = range(read_typed(infil_data["Attributes"]).shape[0])
                names = [HdfUtils.convert_ras_string(name) for name in read_typed(infil_data["Attributes"])["Name"]]

                geoms = []
                for pnt_start, pnt_cnt, part_start, part_cnt in read_typed(infil_data["Polygon Info"]):
                    points = HdfBase.plan_vertex_ordinates(
                        read_typed(infil_data["Polygon Points"])[
                            pnt_start : pnt_start + pnt_cnt
                        ]
                    )

                    if pnt_start < 0 or pnt_cnt < 3 or len(points) != pnt_cnt:
                        raise ValueError("Invalid region polygon point range")
                    if part_cnt <= 1:
                        geoms.append(Polygon(points))
                        continue

                    if "Polygon Parts" not in infil_data:
                        raise ValueError("Multipart infiltration region is missing Polygon Parts")

                    parts = read_typed(infil_data["Polygon Parts"])[
                        part_start : part_start + part_cnt
                    ]
                    rings = [
                        points[part_pnt_start : part_pnt_start + part_pnt_cnt]
                        for part_pnt_start, part_pnt_cnt in parts
                    ]

                    if len(rings) == 1:
                        geoms.append(Polygon(rings[0]))
                    else:
                        # HEC-RAS stores polygon parts as rings:
                        # first ring exterior, remaining rings interiors.
                        geoms.append(Polygon(rings[0], rings[1:]))

                return gpd.GeoDataFrame(
                    {"region_id": region_ids, "Name": names, "geometry": geoms},
                    geometry="geometry",
                    crs=HdfBase.get_projection(hdf_file),
                )

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading infiltration region polygons from {hdf_path} (Geometry/Infiltration): {str(e)}")
            raise

    SOIL_GROUPS = ['NoData', 'D', 'C', 'B', 'A']

    @staticmethod
    @log_call
    def create_infiltration_override_regions(
        geometry_hdf_path: Union[str, Path],
        region_names: Optional[Sequence[str]] = None,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Create geometry infiltration regions through native RasMapperLib.

        The polygons are copied from the geometry's native Land Cover
        (Manning's n) regions. HEC-RAS authors the complete geometry
        infiltration HDF schema, including the geometry-wide Base Overrides
        fallback and separate per-region parameter tables. The result is
        reloaded and validated.
        Qualified runtimes are HEC-RAS 6.x and 7.0.x. The returned DataFrame
        exposes ``geometry_hdf_path``, ``backup_path``, and
        ``recompute_required`` in ``.attrs``.
        """
        from .._infiltration_override_native import (
            create_infiltration_override_regions_native,
            resolve_hecras_version,
        )

        version = resolve_hecras_version(hecras_version, ras_object)
        return create_infiltration_override_regions_native(
            geometry_hdf_path,
            region_names,
            hecras_version=version,
        )

    @staticmethod
    @log_call
    def create_infiltration_group(
        hdf_path: Union[str, Path],
        region_names: Optional[Sequence[str]] = None,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Deprecated wrapper for native infiltration-region creation."""
        warnings.warn(
            "create_infiltration_group() is deprecated; use "
            "create_infiltration_override_regions(). The compatibility "
            "wrapper delegates exclusively to native RasMapperLib through "
            "v1.1.x and will not be removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfInfiltration.create_infiltration_override_regions(
            hdf_path,
            region_names,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def set_infiltration_base_overrides(
        geometry_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Set geometry-wide Base Overrides through native RasMapperLib.

        HEC's internal base ParameterSet is guarded by an exact ABI
        fingerprint, serialized with InterpretationOverrideLayer.Save(), and
        validated through a fresh native geometry reload. Qualified runtimes
        are HEC-RAS 6.x and 7.0.x. The returned DataFrame exposes
        ``geometry_hdf_path``, ``backup_path``, and ``recompute_required`` in
        ``.attrs``. Named region polygons do not constrain this table; use
        :meth:`set_infiltration_region_overrides` for spatially bounded values.
        """
        from .._infiltration_override_native import (
            resolve_hecras_version,
            set_infiltration_base_overrides_native,
        )

        version = resolve_hecras_version(hecras_version, ras_object)
        return set_infiltration_base_overrides_native(
            geometry_hdf_path,
            infiltration_df,
            hecras_version=version,
        )

    @staticmethod
    @log_call
    def get_infiltration_region_overrides(
        geometry_hdf_path: Union[str, Path],
        *,
        region_name: Optional[str] = None,
        region_id: Optional[int] = None,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Read one native infiltration-region parameter table.

        Exactly one selector is required. ``region_id`` is zero-based.
        Returned rows follow the associated native classification order.
        """
        from .._infiltration_override_native import (
            get_infiltration_region_overrides_native,
            resolve_hecras_version,
        )

        version = resolve_hecras_version(hecras_version, ras_object)
        return get_infiltration_region_overrides_native(
            geometry_hdf_path,
            region_name=region_name,
            region_id=region_id,
            hecras_version=version,
        )

    @staticmethod
    @log_call
    def set_infiltration_region_overrides(
        geometry_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        *,
        region_name: Optional[str] = None,
        region_id: Optional[int] = None,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Set one native infiltration-region parameter table.

        Exactly one selector is required. ``region_id`` is zero-based.
        HEC-RAS serializes the selected public ``ParameterSet``; fresh native
        reload validation proves that global Base Overrides, region geometry,
        names, and unrelated region tables were not changed.
        """
        from .._infiltration_override_native import (
            resolve_hecras_version,
            set_infiltration_region_overrides_native,
        )

        version = resolve_hecras_version(hecras_version, ras_object)
        return set_infiltration_region_overrides_native(
            geometry_hdf_path,
            infiltration_df,
            region_name=region_name,
            region_id=region_id,
            hecras_version=version,
        )

    @staticmethod
    @log_call
    def set_infiltration_baseoverrides(
        hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        hecras_version: Optional[str] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """Deprecated spelling wrapper for the native Base Overrides setter."""
        warnings.warn(
            "set_infiltration_baseoverrides() is deprecated; use "
            "set_infiltration_base_overrides(). The compatibility wrapper "
            "delegates exclusively to native RasMapperLib through v1.1.x and "
            "will not be removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfInfiltration.set_infiltration_base_overrides(
            hdf_path,
            infiltration_df,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )
    # Since the infiltration base overrides are in the geometry file, the above functions work on the geometry files
    # The below functions work on the infiltration layer HDF files.  Changes only take effect if no base overrides are present. 
           
    @staticmethod
    @log_call 
    def get_infiltration_layer_data(hdf_path: Path) -> Optional[pd.DataFrame]:
        """
        Retrieve current infiltration parameters from a HEC-RAS infiltration layer HDF file.
        Extracts the Variables dataset which contains the layer data.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS infiltration layer HDF file

        Returns
        -------
        Optional[pd.DataFrame]
            DataFrame containing infiltration parameters if successful, None if operation fails
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                variables_path = '//Variables'
                if variables_path not in hdf_file:
                    logger.warning(f"No Variables dataset found in {hdf_path}")
                    return None
                
                # Read data from Variables dataset
                data = read_typed(hdf_file[variables_path])
                
                # Convert to DataFrame
                df_dict = {}
                for field_name in data.dtype.names:
                    values = data[field_name]
                    # Convert byte strings to regular strings if needed
                    if values.dtype.kind == 'S':
                        values = [v.decode('utf-8').strip() for v in values]
                    df_dict[field_name] = values
                
                return pd.DataFrame(df_dict)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading infiltration layer data from {hdf_path}: {str(e)}")
            return None

    @staticmethod
    @log_call
    def get_classification_polygons(
        hdf_path: Path,
        ras_object: Any = None,
    ) -> 'gpd.GeoDataFrame':
        """
        Read classification polygon overrides from an infiltration sidecar HDF.

        Args:
            hdf_path: Path to an infiltration HDF file.
            ras_object (RasPrj, optional): Optional RasPrj object for API consistency.

        Returns:
            GeoDataFrame with ``polygon_index``, ``class_name``, and geometry.
        """
        from .. import _land_classification_helper as _lch

        return _lch.list_land_classification_polygons(hdf_path)

    @staticmethod
    def _native_infiltration_layer_type(hdf_path: Union[str, Path]) -> str:
        """Return the ras-commander native layer-type token for a sidecar."""
        hdf_path = Path(hdf_path)
        with h5py.File(hdf_path, "r") as hdf_file:
            raw_value = hdf_file.attrs.get("LC Type")
        if isinstance(raw_value, (bytes, np.bytes_)):
            value = raw_value.decode("utf-8", errors="replace")
        else:
            value = str(raw_value or "")
        lookup = {
            "InfiltrationSCSCurveNumber": "infiltration_scs",
            "InfiltrationDeficitConstantLoss": "infiltration_deficit_constant",
            "InfiltrationGreenAmpt": "infiltration_green_ampt",
        }
        if value not in lookup:
            raise ValueError(
                f"{hdf_path} is not a recognized HEC-RAS infiltration sidecar "
                f"(LC Type={value!r})."
            )
        return lookup[value]

    @staticmethod
    @log_call
    def set_infiltration_sidecar_parameters(
        infiltration_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        geometry_hdf_path: Union[str, Path, None] = None,
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Set infiltration sidecar parameters through native RasMapperLib.

        This method preserves the native ``Variables`` schema, unknown
        metadata, classification IDs, and RASMapper save semantics. The
        returned DataFrame exposes ``classification_hdf_path``,
        ``backup_path``, and ``recompute_required`` in ``.attrs``.

        The edit runs in a separate Python process that loads the HEC-RAS
        ``bin64`` HDF5 runtime, so an HDF5 library already loaded by h5py
        does not affect it. A failed edit restores the original sidecar
        before the error propagates. Native failures raise ``RuntimeError``
        with the failing call and the end of the worker's stderr.
        """
        if ras_object is None:
            from ..RasPrj import ras as ras_object
        version = hecras_version or getattr(ras_object, "ras_version", None)
        if not version:
            raise ValueError(
                "hecras_version is required for native infiltration sidecar "
                "editing."
            )
        infiltration_hdf_path = Path(infiltration_hdf_path)
        if geometry_hdf_path is not None:
            geometry_hdf_path = Path(geometry_hdf_path)
            if geometry_hdf_path.exists():
                try:
                    with h5py.File(str(geometry_hdf_path), "r") as geom_hdf:
                        if "Geometry/Infiltration/Base Overrides" in geom_hdf:
                            logger.warning(
                                "Base Overrides exist in %s and take precedence "
                                "over sidecar values.",
                                geometry_hdf_path.name,
                            )
                except OSError:
                    logger.warning(
                        "Could not inspect geometry HDF for infiltration Base "
                        "Overrides: %s",
                        geometry_hdf_path,
                    )

        from .._landcover_native import set_classification_parameters

        return set_classification_parameters(
            layer_hdf_path=infiltration_hdf_path,
            parameter_table=infiltration_df,
            layer_type=HdfInfiltration._native_infiltration_layer_type(
                infiltration_hdf_path
            ),
            hecras_version=str(version),
        )

    @staticmethod
    @log_call
    def set_infiltration_layer_data(
        hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        geom_hdf_path: Union[str, Path, None] = None,
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """
        Compatibility alias for :meth:`set_infiltration_sidecar_parameters`.

        .. warning::

            If the associated geometry HDF contains a
            ``/Geometry/Infiltration/Base Overrides`` dataset, values written
            here are **ignored** by HEC-RAS during preprocessing.  Use
            ``HdfInfiltration.set_infiltration_base_overrides()`` instead when
            Base Overrides are present.

        Parameters
        ----------
        hdf_path : Path
            Path to the HEC-RAS infiltration layer HDF file (sidecar).
        infiltration_df : pd.DataFrame
            DataFrame containing infiltration parameters with columns:
            - Name (string)
            - Curve Number (float)
            - Abstraction Ratio (float)
            - Minimum Infiltration Rate (float)
        geom_hdf_path : str, Path, or None
            Optional path to the geometry HDF (.g##.hdf).  When provided, the
            function checks for Base Overrides and emits a warning if they
            exist.

        Returns
        -------
        pd.DataFrame
            The native table reloaded after RASMapper saves it.
        """
        warnings.warn(
            "set_infiltration_layer_data() is retained for compatibility; use "
            "set_infiltration_sidecar_parameters() for explicit native "
            "RasMapper editing. The alias remains available through v1.1.x "
            "and will not be removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfInfiltration.set_infiltration_sidecar_parameters(
            infiltration_hdf_path=hdf_path,
            infiltration_df=infiltration_df,
            geometry_hdf_path=geom_hdf_path,
            ras_object=ras_object,
            hecras_version=hecras_version,
        )

    @staticmethod
    @log_call
    def scale_infiltration_sidecar_parameters(
        infiltration_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        scale_factors: Mapping[str, float],
        geometry_hdf_path: Union[str, Path, None] = None,
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Scale sidecar parameters and save through native RasMapperLib."""
        scaled = infiltration_df.copy()
        for column, factor in scale_factors.items():
            if column not in scaled.columns:
                raise ValueError(f"Column {column!r} is not present.")
            if not pd.api.types.is_numeric_dtype(scaled[column]):
                raise ValueError(f"Column {column!r} is not numeric.")
            factor = float(factor)
            if not np.isfinite(factor):
                raise ValueError(f"Scale factor for {column!r} must be finite.")
            scaled[column] = scaled[column].astype(float) * factor
        return HdfInfiltration.set_infiltration_sidecar_parameters(
            infiltration_hdf_path=infiltration_hdf_path,
            infiltration_df=scaled,
            geometry_hdf_path=geometry_hdf_path,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def scale_infiltration_base_overrides(
        geometry_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        scale_factors: Mapping[str, float],
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Scale geometry-wide Base Overrides through native RasMapperLib."""
        scaled = infiltration_df.copy()
        for column, factor in scale_factors.items():
            if column not in scaled.columns:
                raise ValueError(f"Column {column!r} is not present.")
            if not pd.api.types.is_numeric_dtype(scaled[column]):
                raise ValueError(f"Column {column!r} is not numeric.")
            factor = float(factor)
            if not np.isfinite(factor):
                raise ValueError(f"Scale factor for {column!r} must be finite.")
            mask = scaled[column].astype(float) != -9999.0
            scaled.loc[mask, column] = (
                scaled.loc[mask, column].astype(float) * factor
            )
        return HdfInfiltration.set_infiltration_base_overrides(
            geometry_hdf_path=geometry_hdf_path,
            infiltration_df=scaled,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def scale_infiltration_region_overrides(
        geometry_hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        scale_factors: Mapping[str, float],
        *,
        region_name: Optional[str] = None,
        region_id: Optional[int] = None,
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Scale one region table and delegate exclusively to its setter.

        ``region_id`` is zero-based. Sentinel values of ``-9999`` remain
        unchanged so that HEC-RAS continues to fall back to Base Overrides.
        """
        scaled = infiltration_df.copy()
        for column, factor in scale_factors.items():
            if column not in scaled.columns:
                raise ValueError(f"Column {column!r} is not present.")
            if not pd.api.types.is_numeric_dtype(scaled[column]):
                raise ValueError(f"Column {column!r} is not numeric.")
            factor = float(factor)
            if not np.isfinite(factor):
                raise ValueError(f"Scale factor for {column!r} must be finite.")
            mask = scaled[column].astype(float) != -9999.0
            scaled.loc[mask, column] = (
                scaled.loc[mask, column].astype(float) * factor
            )
        return HdfInfiltration.set_infiltration_region_overrides(
            geometry_hdf_path,
            scaled,
            region_name=region_name,
            region_id=region_id,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def scale_infiltration_baseoverrides(
        hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        scale_factors: Dict[str, float],
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Deprecated spelling alias for ``scale_infiltration_base_overrides``."""
        warnings.warn(
            "Use scale_infiltration_base_overrides(); this spelling alias is "
            "retained through v1.1.x and will not be removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return HdfInfiltration.scale_infiltration_base_overrides(
            hdf_path,
            infiltration_df,
            scale_factors,
            hecras_version=hecras_version,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def scale_infiltration_data(
        hdf_path: Union[str, Path],
        infiltration_df: pd.DataFrame,
        scale_factors: Dict[str, float],
        hecras_version: Optional[str] = None,
        ras_object: Any = None,
    ) -> pd.DataFrame:
        """Fail closed because the historical path type was ambiguous."""
        del (
            hdf_path,
            infiltration_df,
            scale_factors,
            hecras_version,
            ras_object,
        )
        warnings.warn(
            "scale_infiltration_data() is ambiguous and no longer writes. Use "
            "scale_infiltration_sidecar_parameters() or "
            "scale_infiltration_base_overrides() for geometry-wide values, or "
            "scale_infiltration_region_overrides() for one calibration "
            "region. The fail-closed "
            "compatibility name remains through v1.1.x and will not be "
            "removed before v1.2.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        raise RuntimeError(
            "scale_infiltration_data() no longer guesses whether an HDF is a "
            "sidecar or geometry artifact. Choose the explicit replacement."
        )



    # Need to reorganize these soil staatistics functions so they are more straightforward.  


    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_soils_raster_stats(
        geom_hdf_path: Path,
        soil_hdf_path: Path = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Calculate soil group statistics for each 2D flow area using the area's perimeter.
        
        Parameters
        ----------
        geom_hdf_path : Path
            Path to the HEC-RAS geometry HDF file containing the 2D flow areas
        soil_hdf_path : Path, optional
            Path to the soil HDF file. If None, uses soil_layer_path from rasmap_df
        ras_object : Any, optional
            Optional RAS object. If not provided, uses global ras instance
            
        Returns
        -------
        pd.DataFrame
            DataFrame with soil statistics for each 2D flow area, including:
            - mesh_name: Name of the 2D flow area
            - mukey: Soil mukey identifier
            - percentage: Percentage of 2D flow area covered by this soil type
            - area_sqm: Area in square meters
            - area_acres: Area in acres
            - area_sqmiles: Area in square miles
        
        Notes
        -----
        Requires the rasterstats package to be installed. Area outputs are
        derived from categorical pixel counts scaled by raster cell area.
        """
        try:
            from rasterstats import zonal_stats
            import shapely  # noqa: F401
            import geopandas as gpd  # noqa: F401
            import numpy as np  # noqa: F401
            import tempfile  # noqa: F401
            import os  # noqa: F401
        except ImportError as e:
            logger.error(f"Failed to import required package: {e}. Please run 'pip install rasterstats shapely geopandas'")
            raise e
        
        # Import here to avoid circular imports
        from .HdfMesh import HdfMesh
        
        try:
            soil_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                soil_hdf_path,
                "soil_layer_path",
                ras_object,
            )
            if not soil_hdf_path.exists():
                logger.warning(
                    "Soil HDF path does not exist: %s",
                    soil_hdf_path,
                )
                return pd.DataFrame()
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as e:
            logger.error("Error resolving soil_layer_path: %s", e)
            return pd.DataFrame()
        
        # Get infiltration map - pass as hdf_path to ensure standardize_input works correctly
        try:
            raster_map = HdfInfiltration.get_infiltration_map(hdf_path=soil_hdf_path, ras_object=ras_object)
            if not raster_map:
                logger.error(f"No infiltration map found in {soil_hdf_path}")
                return pd.DataFrame()
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting infiltration map: {str(e)}")
            return pd.DataFrame()
        
        # Get 2D flow areas
        mesh_areas = HdfMesh.get_mesh_areas(geom_hdf_path)
        if mesh_areas.empty:
            logger.warning(f"No 2D flow areas found in {geom_hdf_path}")
            return pd.DataFrame()
        
        # Extract the raster data for analysis
        tif_path = soil_hdf_path.with_suffix('.tif')
        if not tif_path.exists():
            logger.error(f"No raster file found at {tif_path}")
            return pd.DataFrame()
            
        # Read the raster data and info
        import rasterio
        with rasterio.open(tif_path) as src:
            grid_data = src.read(1)
            transform = src.transform
            no_data = src.nodata if src.nodata is not None else -9999
            cell_area_sqm = HdfInfiltration._get_raster_cell_area_sqm(src)
            
            # List to store all results
            all_results = []
            total_meshes = len(mesh_areas)
            no_stats_meshes = []
            nodata_only_meshes = []
            mesh_errors = []
            
            # Calculate zonal statistics for each 2D flow area
            for _, mesh_row in mesh_areas.iterrows():
                mesh_name = mesh_row['mesh_name']
                mesh_geom = mesh_row['geometry']
                
                # Get zonal statistics directly using numpy array
                try:
                    stats = zonal_stats(
                        mesh_geom,
                        grid_data,
                        affine=transform,
                        categorical=True,
                        nodata=no_data
                    )[0]
                    
                    # Skip if no stats
                    if not stats:
                        no_stats_meshes.append(mesh_name)
                        logger.debug(f"No soil data found for 2D flow area: {mesh_name}")
                        continue

                    area_by_value, total_area_sqm = (
                        HdfInfiltration._categorical_counts_to_area_sqm(
                            stats,
                            no_data=no_data,
                            cell_area_sqm=cell_area_sqm,
                        )
                    )
                    if not area_by_value:
                        nodata_only_meshes.append(mesh_name)
                        logger.debug(
                            f"No non-NoData soil pixels found for 2D flow area: "
                            f"{mesh_name}"
                        )
                        continue

                    # Process each mukey
                    for raster_val, area_sqm in area_by_value.items():
                             
                        try:
                            mukey = raster_map.get(int(raster_val), f"Unknown-{raster_val}")
                        except (ValueError, TypeError):
                            mukey = f"Unknown-{raster_val}"
                            
                        percentage = (area_sqm / total_area_sqm) * 100 if total_area_sqm > 0 else 0
                        
                        all_results.append({
                            'mesh_name': mesh_name,
                            'mukey': mukey,
                            'percentage': percentage,
                            'area_sqm': area_sqm,
                            'area_acres': area_sqm * HdfInfiltration.SQM_TO_ACRE,
                            'area_sqmiles': area_sqm * HdfInfiltration.SQM_TO_SQMILE
                        })
                except Exception as e:
                    reraise_required(e)
                    mesh_errors.append(mesh_name)
                    logger.debug(
                        f"Error calculating soil statistics for mesh {mesh_name}: {str(e)}",
                        exc_info=True,
                    )
                    continue

            HdfInfiltration._log_raster_mesh_diagnostics(
                "soil",
                total_meshes,
                no_stats_meshes,
                nodata_only_meshes,
                mesh_errors,
            )
        
        # Create DataFrame with results
        results_df = pd.DataFrame(all_results)
        
        # Sort by mesh_name and percentage (descending)
        if not results_df.empty:
            results_df = results_df.sort_values(['mesh_name', 'percentage'], ascending=[True, False])
        
        return results_df






    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_soil_raster_stats(
        geom_hdf_path: Path,
        landcover_hdf_path: Path = None,
        soil_hdf_path: Path = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Calculate combined land cover and soil infiltration statistics for each 2D flow area.
        
        This function processes both land cover and soil data to calculate statistics
        for each combination (Land Cover : Soil Type) within each 2D flow area.
        
        Parameters
        ----------
        geom_hdf_path : Path
            Path to the HEC-RAS geometry HDF file containing the 2D flow areas
        landcover_hdf_path : Path, optional
            Path to the land cover HDF file. If None, uses landcover_hdf_path from rasmap_df
        soil_hdf_path : Path, optional
            Path to the soil HDF file. If None, uses soil_layer_path from rasmap_df
        ras_object : Any, optional
            Optional RAS object. If not provided, uses global ras instance
            
        Returns
        -------
        pd.DataFrame
            DataFrame with combined statistics for each 2D flow area, including:
            - mesh_name: Name of the 2D flow area
            - combined_type: Combined land cover and soil type (e.g. "Mixed Forest : B")
            - percentage: Estimated percentage of 2D flow area covered by this combination
            - area_sqm: Area in square meters
            - area_acres: Area in acres
            - area_sqmiles: Area in square miles
            - curve_number: Curve number for this combination
            - abstraction_ratio: Abstraction ratio for this combination
            - min_infiltration_rate: Minimum infiltration rate for this combination
        
        Raises
        ------
        ValueError
            The model's files do not establish its length unit, or its projection
            distorts area by more than 2% (as Web Mercator does in the US)

        Notes
        -----
        Requires the rasterstats package to be installed. The rasters must be in the
        projection of the geometry. This is not checked.
        """
        try:
            from rasterstats import zonal_stats
            import shapely  # noqa: F401
            import geopandas as gpd  # noqa: F401
            import numpy as np  # noqa: F401
            import tempfile  # noqa: F401
            import os  # noqa: F401
            import rasterio
            from rasterio.merge import merge  # noqa: F401
        except ImportError as e:
            logger.error(f"Failed to import required package: {e}. Please run 'pip install rasterstats shapely geopandas rasterio'")
            raise e
        
        # Import here to avoid circular imports
        from .HdfMesh import HdfMesh
        
        # Get RAS object
        if ras_object is None:
            from ..RasPrj import ras
            ras_object = ras
        
        try:
            landcover_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                landcover_hdf_path,
                "landcover_hdf_path",
                ras_object,
            )
            soil_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                soil_hdf_path,
                "soil_layer_path",
                ras_object,
            )
            for label, path in (
                ("Land cover", landcover_hdf_path),
                ("Soil", soil_hdf_path),
            ):
                if not path.exists():
                    logger.warning("%s HDF path does not exist: %s", label, path)
                    return pd.DataFrame()
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as e:
            logger.error("Error resolving RASMapper classification HDF paths: %s", e)
            return pd.DataFrame()
        
        # Get land cover map (raster to ID mapping)
        try:
            with h5py.File(landcover_hdf_path, 'r') as hdf:
                if '//Raster Map' not in hdf:
                    logger.error(f"No Raster Map found in {landcover_hdf_path}")
                    return pd.DataFrame()
                
                landcover_map_data = read_typed(hdf['//Raster Map'])
                landcover_map = {int(item[0]): item[1].decode('utf-8').strip() for item in landcover_map_data}
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading land cover data from HDF: {str(e)}")
            return pd.DataFrame()
        
        # Get soil map (raster to ID mapping)
        try:
            soil_map = HdfInfiltration.get_infiltration_map(hdf_path=soil_hdf_path, ras_object=ras_object)
            if not soil_map:
                logger.error(f"No soil map found in {soil_hdf_path}")
                return pd.DataFrame()
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting soil map: {str(e)}")
            return pd.DataFrame()
        
        # Get infiltration parameters
        try:
            infiltration_params = HdfInfiltration.get_infiltration_layer_data(soil_hdf_path)
            if infiltration_params is None or infiltration_params.empty:
                logger.warning(f"No infiltration parameters found in {soil_hdf_path}")
                infiltration_params = pd.DataFrame(columns=['Name', 'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'])
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting infiltration parameters: {str(e)}")
            infiltration_params = pd.DataFrame(columns=['Name', 'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'])
        
        # Get 2D flow areas
        mesh_areas = HdfMesh.get_mesh_areas(geom_hdf_path)
        if mesh_areas.empty:
            logger.warning(f"No 2D flow areas found in {geom_hdf_path}")
            return pd.DataFrame()
        
        # Check for the TIF files with same name as HDF
        landcover_tif_path = landcover_hdf_path.with_suffix('.tif')
        soil_tif_path = soil_hdf_path.with_suffix('.tif')
        
        if not landcover_tif_path.exists():
            logger.error(f"No land cover raster file found at {landcover_tif_path}")
            return pd.DataFrame()
        
        if not soil_tif_path.exists():
            logger.error(f"No soil raster file found at {soil_tif_path}")
            return pd.DataFrame()
        
        metres = model_metres_per_unit(geom_hdf_path, extent_points(mesh_areas.total_bounds))

        # List to store all results
        all_results = []
        total_meshes = len(mesh_areas)
        no_stats_meshes = []
        mesh_errors = []
        
        # Read the raster data
        try:
            with rasterio.open(landcover_tif_path) as landcover_src, rasterio.open(soil_tif_path) as soil_src:
                landcover_nodata = landcover_src.nodata if landcover_src.nodata is not None else -9999
                soil_nodata = soil_src.nodata if soil_src.nodata is not None else -9999
                
                # Calculate zonal statistics for each 2D flow area
                for _, mesh_row in mesh_areas.iterrows():
                    mesh_name = mesh_row['mesh_name']
                    mesh_geom = mesh_row['geometry']
                    
                    # Get zonal statistics for land cover
                    try:
                        landcover_stats = zonal_stats(
                            mesh_geom,
                            landcover_tif_path,
                            categorical=True,
                            nodata=landcover_nodata
                        )[0]
                        
                        # Get zonal statistics for soil
                        soil_stats = zonal_stats(
                            mesh_geom,
                            soil_tif_path,
                            categorical=True,
                            nodata=soil_nodata
                        )[0]
                        
                        # Skip if no stats
                        if not landcover_stats or not soil_stats:
                            no_stats_meshes.append(mesh_name)
                            logger.debug(f"No land cover or soil data found for 2D flow area: {mesh_name}")
                            continue
                        
                        # Calculate total area
                        landcover_total = sum(landcover_stats.values())
                        soil_total = sum(soil_stats.values())
                        
                        # Create a cross-tabulation of land cover and soil types
                        # This is an approximation since we don't have the exact pixel-by-pixel overlap
                        mesh_area_sqm = mesh_row['geometry'].area * metres ** 2
                        
                        # Calculate percentage of each land cover type
                        landcover_pct = {k: v/landcover_total for k, v in landcover_stats.items() if k is not None and k != landcover_nodata}
                        
                        # Calculate percentage of each soil type
                        soil_pct = {k: v/soil_total for k, v in soil_stats.items() if k is not None and k != soil_nodata}
                        
                        # Generate combinations
                        for lc_id, lc_pct in landcover_pct.items():
                            lc_name = landcover_map.get(int(lc_id), f"Unknown-{lc_id}")
                            
                            for soil_id, soil_fraction in soil_pct.items():
                                try:
                                    soil_name = soil_map.get(int(soil_id), f"Unknown-{soil_id}")
                                except (ValueError, TypeError):
                                    soil_name = f"Unknown-{soil_id}"
                                
                                # Calculate combined percentage (approximate)
                                # This is a simplification; actual overlap would require pixel-by-pixel analysis
                                combined_pct = lc_pct * soil_fraction * 100
                                combined_area_sqm = mesh_area_sqm * (combined_pct / 100)
                                
                                # Create combined name
                                combined_name = f"{lc_name} : {soil_name}"
                                
                                # Look up infiltration parameters
                                param_row = infiltration_params[infiltration_params['Name'] == combined_name]
                                if param_row.empty:
                                    # Try with NoData for soil type
                                    param_row = infiltration_params[infiltration_params['Name'] == f"{lc_name} : NoData"]
                                
                                if not param_row.empty:
                                    curve_number = param_row.iloc[0]['Curve Number']
                                    abstraction_ratio = param_row.iloc[0]['Abstraction Ratio']
                                    min_infiltration_rate = param_row.iloc[0]['Minimum Infiltration Rate']
                                else:
                                    curve_number = None
                                    abstraction_ratio = None
                                    min_infiltration_rate = None
                                
                                all_results.append({
                                    'mesh_name': mesh_name,
                                    'combined_type': combined_name,
                                    'percentage': combined_pct,
                                    'area_sqm': combined_area_sqm,
                                    'area_acres': combined_area_sqm * HdfInfiltration.SQM_TO_ACRE,
                                    'area_sqmiles': combined_area_sqm * HdfInfiltration.SQM_TO_SQMILE,
                                    'curve_number': curve_number,
                                    'abstraction_ratio': abstraction_ratio,
                                    'min_infiltration_rate': min_infiltration_rate
                                })
                    except Exception as e:
                        reraise_required(e)
                        mesh_errors.append(mesh_name)
                        logger.debug(
                            f"Error calculating land cover/soil statistics for mesh {mesh_name}: {str(e)}",
                            exc_info=True,
                        )
                        continue
                HdfInfiltration._log_raster_mesh_diagnostics(
                    "land cover/soil",
                    total_meshes,
                    no_stats_meshes,
                    [],
                    mesh_errors,
                )
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error opening raster files: {str(e)}")
            return pd.DataFrame()
        
        # Create DataFrame with results
        results_df = pd.DataFrame(all_results)
        
        # Sort by mesh_name, percentage (descending)
        if not results_df.empty:
            results_df = results_df.sort_values(['mesh_name', 'percentage'], ascending=[True, False])
        
        return results_df






    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_stats(
        geom_hdf_path: Path,
        landcover_hdf_path: Path = None,
        soil_hdf_path: Path = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Calculate combined land cover and soil infiltration statistics for each 2D flow area.
        
        This function processes both land cover and soil data to calculate statistics
        for each combination (Land Cover : Soil Type) within each 2D flow area.
        
        Parameters
        ----------
        geom_hdf_path : Path
            Path to the HEC-RAS geometry HDF file containing the 2D flow areas
        landcover_hdf_path : Path, optional
            Path to the land cover HDF file. If None, uses landcover_hdf_path from rasmap_df
        soil_hdf_path : Path, optional
            Path to the soil HDF file. If None, uses soil_layer_path from rasmap_df
        ras_object : Any, optional
            Optional RAS object. If not provided, uses global ras instance
            
        Returns
        -------
        pd.DataFrame
            DataFrame with combined statistics for each 2D flow area, including:
            - mesh_name: Name of the 2D flow area
            - combined_type: Combined land cover and soil type (e.g. "Mixed Forest : B")
            - percentage: Estimated percentage of 2D flow area covered by this combination
            - area_sqm: Area in square meters
            - area_acres: Area in acres
            - area_sqmiles: Area in square miles
            - curve_number: Curve number for this combination
            - abstraction_ratio: Abstraction ratio for this combination
            - min_infiltration_rate: Minimum infiltration rate for this combination
        
        Raises
        ------
        ValueError
            The model's files do not establish its length unit, or its projection
            distorts area by more than 2% (as Web Mercator does in the US)

        Notes
        -----
        Requires the rasterstats package to be installed. The rasters must be in the
        projection of the geometry. This is not checked.
        """
        try:
            from rasterstats import zonal_stats
            import shapely  # noqa: F401
            import geopandas as gpd  # noqa: F401
            import numpy as np  # noqa: F401
            import tempfile  # noqa: F401
            import os  # noqa: F401
            import rasterio
            from rasterio.merge import merge  # noqa: F401
        except ImportError as e:
            logger.error(f"Failed to import required package: {e}. Please run 'pip install rasterstats shapely geopandas rasterio'")
            raise e
        
        # Import here to avoid circular imports
        from .HdfMesh import HdfMesh
        
        # Get RAS object
        if ras_object is None:
            from ..RasPrj import ras
            ras_object = ras
        
        try:
            landcover_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                landcover_hdf_path,
                "landcover_hdf_path",
                ras_object,
            )
            soil_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                soil_hdf_path,
                "soil_layer_path",
                ras_object,
            )
            for label, path in (
                ("Land cover", landcover_hdf_path),
                ("Soil", soil_hdf_path),
            ):
                if not path.exists():
                    logger.warning("%s HDF path does not exist: %s", label, path)
                    return pd.DataFrame()
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as e:
            logger.error("Error resolving RASMapper classification HDF paths: %s", e)
            return pd.DataFrame()
        
        # Get land cover map (raster to ID mapping)
        try:
            with h5py.File(landcover_hdf_path, 'r') as hdf:
                if '//Raster Map' not in hdf:
                    logger.error(f"No Raster Map found in {landcover_hdf_path}")
                    return pd.DataFrame()
                
                landcover_map_data = read_typed(hdf['//Raster Map'])
                landcover_map = {int(item[0]): item[1].decode('utf-8').strip() for item in landcover_map_data}
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading land cover data from HDF: {str(e)}")
            return pd.DataFrame()
        
        # Get soil map (raster to ID mapping)
        try:
            soil_map = HdfInfiltration.get_infiltration_map(hdf_path=soil_hdf_path, ras_object=ras_object)
            if not soil_map:
                logger.error(f"No soil map found in {soil_hdf_path}")
                return pd.DataFrame()
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting soil map: {str(e)}")
            return pd.DataFrame()
        
        # Get infiltration parameters
        try:
            infiltration_params = HdfInfiltration.get_infiltration_layer_data(soil_hdf_path)
            if infiltration_params is None or infiltration_params.empty:
                logger.warning(f"No infiltration parameters found in {soil_hdf_path}")
                infiltration_params = pd.DataFrame(columns=['Name', 'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'])
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting infiltration parameters: {str(e)}")
            infiltration_params = pd.DataFrame(columns=['Name', 'Curve Number', 'Abstraction Ratio', 'Minimum Infiltration Rate'])
        
        # Get 2D flow areas
        mesh_areas = HdfMesh.get_mesh_areas(geom_hdf_path)
        if mesh_areas.empty:
            logger.warning(f"No 2D flow areas found in {geom_hdf_path}")
            return pd.DataFrame()
        
        # Check for the TIF files with same name as HDF
        landcover_tif_path = landcover_hdf_path.with_suffix('.tif')
        soil_tif_path = soil_hdf_path.with_suffix('.tif')
        
        if not landcover_tif_path.exists():
            logger.error(f"No land cover raster file found at {landcover_tif_path}")
            return pd.DataFrame()
        
        if not soil_tif_path.exists():
            logger.error(f"No soil raster file found at {soil_tif_path}")
            return pd.DataFrame()
        
        metres = model_metres_per_unit(geom_hdf_path, extent_points(mesh_areas.total_bounds))

        # List to store all results
        all_results = []
        total_meshes = len(mesh_areas)
        no_stats_meshes = []
        mesh_errors = []
        
        # Read the raster data
        try:
            with rasterio.open(landcover_tif_path) as landcover_src, rasterio.open(soil_tif_path) as soil_src:
                landcover_nodata = landcover_src.nodata if landcover_src.nodata is not None else -9999
                soil_nodata = soil_src.nodata if soil_src.nodata is not None else -9999
                
                # Calculate zonal statistics for each 2D flow area
                for _, mesh_row in mesh_areas.iterrows():
                    mesh_name = mesh_row['mesh_name']
                    mesh_geom = mesh_row['geometry']
                    
                    # Get zonal statistics for land cover
                    try:
                        landcover_stats = zonal_stats(
                            mesh_geom,
                            landcover_tif_path,
                            categorical=True,
                            nodata=landcover_nodata
                        )[0]
                        
                        # Get zonal statistics for soil
                        soil_stats = zonal_stats(
                            mesh_geom,
                            soil_tif_path,
                            categorical=True,
                            nodata=soil_nodata
                        )[0]
                        
                        # Skip if no stats
                        if not landcover_stats or not soil_stats:
                            no_stats_meshes.append(mesh_name)
                            logger.debug(f"No land cover or soil data found for 2D flow area: {mesh_name}")
                            continue
                        
                        # Calculate total area
                        landcover_total = sum(landcover_stats.values())
                        soil_total = sum(soil_stats.values())
                        
                        # Create a cross-tabulation of land cover and soil types
                        # This is an approximation since we don't have the exact pixel-by-pixel overlap
                        mesh_area_sqm = mesh_row['geometry'].area * metres ** 2
                        
                        # Calculate percentage of each land cover type
                        landcover_pct = {k: v/landcover_total for k, v in landcover_stats.items() if k is not None and k != landcover_nodata}
                        
                        # Calculate percentage of each soil type
                        soil_pct = {k: v/soil_total for k, v in soil_stats.items() if k is not None and k != soil_nodata}
                        
                        # Generate combinations
                        for lc_id, lc_pct in landcover_pct.items():
                            lc_name = landcover_map.get(int(lc_id), f"Unknown-{lc_id}")
                            
                            for soil_id, soil_fraction in soil_pct.items():
                                try:
                                    soil_name = soil_map.get(int(soil_id), f"Unknown-{soil_id}")
                                except (ValueError, TypeError):
                                    soil_name = f"Unknown-{soil_id}"
                                
                                # Calculate combined percentage (approximate)
                                # This is a simplification; actual overlap would require pixel-by-pixel analysis
                                combined_pct = lc_pct * soil_fraction * 100
                                combined_area_sqm = mesh_area_sqm * (combined_pct / 100)
                                
                                # Create combined name
                                combined_name = f"{lc_name} : {soil_name}"
                                
                                # Look up infiltration parameters
                                param_row = infiltration_params[infiltration_params['Name'] == combined_name]
                                if param_row.empty:
                                    # Try with NoData for soil type
                                    param_row = infiltration_params[infiltration_params['Name'] == f"{lc_name} : NoData"]
                                
                                if not param_row.empty:
                                    curve_number = param_row.iloc[0]['Curve Number']
                                    abstraction_ratio = param_row.iloc[0]['Abstraction Ratio']
                                    min_infiltration_rate = param_row.iloc[0]['Minimum Infiltration Rate']
                                else:
                                    curve_number = None
                                    abstraction_ratio = None
                                    min_infiltration_rate = None
                                
                                all_results.append({
                                    'mesh_name': mesh_name,
                                    'combined_type': combined_name,
                                    'percentage': combined_pct,
                                    'area_sqm': combined_area_sqm,
                                    'area_acres': combined_area_sqm * HdfInfiltration.SQM_TO_ACRE,
                                    'area_sqmiles': combined_area_sqm * HdfInfiltration.SQM_TO_SQMILE,
                                    'curve_number': curve_number,
                                    'abstraction_ratio': abstraction_ratio,
                                    'min_infiltration_rate': min_infiltration_rate
                                })
                    except Exception as e:
                        reraise_required(e)
                        mesh_errors.append(mesh_name)
                        logger.debug(
                            f"Error calculating land cover/soil statistics for mesh {mesh_name}: {str(e)}",
                            exc_info=True,
                        )
                        continue
                HdfInfiltration._log_raster_mesh_diagnostics(
                    "land cover/soil",
                    total_meshes,
                    no_stats_meshes,
                    [],
                    mesh_errors,
                )
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error opening raster files: {str(e)}")
            return pd.DataFrame()
        
        # Create DataFrame with results
        results_df = pd.DataFrame(all_results)
        
        # Sort by mesh_name, percentage (descending)
        if not results_df.empty:
            results_df = results_df.sort_values(['mesh_name', 'percentage'], ascending=[True, False])
        
        return results_df



















    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_map(hdf_path: Path = None, ras_object: Any = None) -> dict:
        """Read the infiltration raster map from HDF file
        
        Args:
            hdf_path: Optional path to the HDF file. If not provided, uses first infiltration_hdf_path from rasmap_df
            ras_object (RasPrj, optional): Optional RAS object. If not provided, uses global ras instance
            
        Returns:
            Dictionary mapping raster values to mukeys

        Raises:
            ValueError: If ``hdf_path`` is omitted and no usable infiltration
                layer can be resolved from ``rasmap_df``.
        """
        hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
            hdf_path,
            "infiltration_hdf_path",
            ras_object,
        )
            
        with h5py.File(hdf_path, 'r') as hdf:
            raster_map_data = read_typed(hdf['Raster Map'], slice(None))
            return {int(item[0]): item[1].decode('utf-8') for item in raster_map_data}

    @staticmethod
    @log_call
    def calculate_soil_statistics(
        zonal_stats: list,
        raster_map: dict,
        cell_area_sqm: Optional[float] = None,
        no_data: Any = None,
    ) -> pd.DataFrame:
        """Calculate soil statistics from zonal statistics
        
        Args:
            zonal_stats: List of zonal statistics
            raster_map: Dictionary mapping raster values to mukeys
            cell_area_sqm: Area represented by one raster cell in square
                meters. Must be provided by the caller.
            no_data: Optional NoData raster value to exclude.
             
        Returns:
            DataFrame with soil statistics including percentages and areas
        """
        if cell_area_sqm is None or cell_area_sqm <= 0:
            raise ValueError(
                "cell_area_sqm must be provided as a positive square-meter "
                "area per raster cell."
            )

        # Initialize areas dictionary
        mukey_areas = {mukey: 0.0 for mukey in raster_map.values()}
        
        # Calculate total area and mukey areas
        total_area_sqm = 0.0
        for stat in zonal_stats:
            area_by_value, stat_total_area_sqm = (
                HdfInfiltration._categorical_counts_to_area_sqm(
                    stat,
                    no_data=no_data,
                    cell_area_sqm=cell_area_sqm,
                )
            )
            total_area_sqm += stat_total_area_sqm

            for raster_val, area_sqm in area_by_value.items():
                mukey = raster_map.get(raster_val)
                if mukey:
                    mukey_areas[mukey] += area_sqm

        # Create DataFrame rows
        rows = []
        for mukey, area_sqm in mukey_areas.items():
            if area_sqm > 0:
                rows.append({
                    'mukey': mukey,
                    'Percentage': (area_sqm / total_area_sqm) * 100,
                    'Area in Acres': area_sqm * HdfInfiltration.SQM_TO_ACRE,
                    'Area in Square Miles': area_sqm * HdfInfiltration.SQM_TO_SQMILE
                })
        
        return pd.DataFrame(rows)

    @staticmethod
    @log_call
    def get_significant_mukeys(soil_stats: pd.DataFrame, 
                             threshold: float = 1.0) -> pd.DataFrame:
        """Get mukeys with percentage greater than threshold
        
        Args:
            soil_stats: DataFrame with soil statistics
            threshold: Minimum percentage threshold (default 1.0)
            
        Returns:
            DataFrame with significant mukeys and their statistics
        """
        significant = soil_stats[soil_stats['Percentage'] > threshold].copy()
        significant.sort_values('Percentage', ascending=False, inplace=True)
        return significant

    @staticmethod
    @log_call
    def calculate_total_significant_percentage(significant_mukeys: pd.DataFrame) -> float:
        """Calculate total percentage covered by significant mukeys
        
        Args:
            significant_mukeys: DataFrame of significant mukeys
            
        Returns:
            Total percentage covered by significant mukeys
        """
        return significant_mukeys['Percentage'].sum()

    @staticmethod
    @log_call
    def save_statistics(soil_stats: pd.DataFrame, output_path: Path, 
                       include_timestamp: bool = True):
        """Save soil statistics to CSV
        
        Args:
            soil_stats: DataFrame with soil statistics
            output_path: Path to save CSV file
            include_timestamp: Whether to include timestamp in filename
        """
        if include_timestamp:
            timestamp = pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')
            output_path = output_path.with_name(
                f"{output_path.stem}_{timestamp}{output_path.suffix}")
        
        soil_stats.to_csv(output_path, index=False)

    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_infiltration_parameters(hdf_path: Path = None, mukey: str = None, ras_object: Any = None) -> Optional[Dict[str, float]]:
        """Get the infiltration parameters stored for one class of an infiltration layer.

        Reads the ``Variables`` table of a RASMapper infiltration layer HDF
        (the file referenced by the project's ``.rasmap``; for example
        ``Soils Data/Infiltration.hdf``). HEC-RAS keys that table by the class
        ``Name`` column: one row per class with one float column per parameter.
        The row whose ``Name`` equals ``mukey`` exactly is returned.

        What ``mukey`` must be depends on how the layer was built:

        * Layers that depend on a soils layer only (one column in
          ``Dependency Classifications``) and legacy layers that carry their
          own ``Raster Map`` key rows by the soil class name, e.g. ``"167"`` or
          ``"329910_Docena"`` (the ``Name`` of the soils/infiltration
          ``Raster Map``).
        * Layers that depend on a land cover *and* a soils layer key rows by
          the combined class, e.g. ``"Mixed Forest : B"``. Parameters then vary
          by land cover, so a bare soil (or land cover) class does not identify
          one row and a ``ValueError`` is raised; pass the combined name (the
          ``Name`` values are listed by :meth:`get_infiltration_layer_data`).

        The returned keys depend on the infiltration method (``LC Type`` of
        the layer):

        * Deficit and Constant: ``Maximum Deficit``, ``Initial Deficit``,
          ``Potential Percolation Rate``.
        * Green-Ampt: ``Wetting Front Suction``,
          ``Saturated Hydraulic Conductivity``, ``Initial Soil Water Content``,
          ``Saturated Soil Water Content``, ``Residual Soil Water Content``,
          ``Pore Size Distribution Index`` (column order as stored).
        * SCS Curve Number: ``Curve Number``, ``Abstraction Ratio``,
          ``Minimum Infiltration Rate``.

        Values are returned exactly as stored, in the project's unit system
        (the layer does not record units), including the ``-9999.0`` that
        HEC-RAS 7.0.1 Green-Ampt layers store in ``Residual Soil Water
        Content`` and ``Pore Size Distribution Index``. Layer-wide
        ``Properties`` (e.g. ``SCS Initial Loss Reset Time``) are not per-class
        parameters and are not included.

        The keys returned by earlier versions (``Initial Loss (in)``,
        ``Constant Loss Rate (in/hr)``, ``Impervious Area (%)``) cannot be
        filled: HEC-RAS infiltration layers do not store them (impervious
        percentage belongs to the land cover layer's ``Percent Impervious``),
        so they are not returned.

        Args:
            hdf_path: Optional path to the infiltration layer HDF. If not
                provided, uses the first ``infiltration_hdf_path`` from
                ``rasmap_df``.
            mukey: Class name to look up (``Variables`` ``Name`` value).
            ras_object (RasPrj, optional): Optional RAS object. If not provided,
                uses global ras instance.

        Returns:
            Optional[Dict[str, float]]: The parameter columns of the matching
            ``Variables`` row keyed by their HEC-RAS names (see above), or
            ``None`` if no row has that name.

        Raises:
            KeyError: If the HDF has no ``Variables`` table.
            ValueError: If ``hdf_path`` is omitted and no usable infiltration
                layer can be resolved from ``rasmap_df``; if ``mukey`` matches
                more than one row; or if ``mukey`` is a single dependency class
                of a combined (land cover and soils) layer.
        """
        hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
            hdf_path,
            "infiltration_hdf_path",
            ras_object,
        )

        with h5py.File(hdf_path, 'r') as hdf:
            if 'Variables' not in hdf:
                raise KeyError(
                    f"No Variables table found in infiltration layer {hdf_path}"
                )
            variables = read_typed(hdf['Variables'], slice(None))
            dependency_classes = (
                read_typed(hdf['Dependency Classifications'], slice(None))
                if 'Dependency Classifications' in hdf
                else None
            )

        fields = variables.dtype.names or ()
        if 'Name' not in fields:
            raise KeyError(
                f"Variables table in {hdf_path} has no Name column"
            )
        names = [HdfInfiltration._decode_class_name(v) for v in variables['Name']]
        matches = [i for i, name in enumerate(names) if name == mukey]
        if len(matches) > 1:
            raise ValueError(
                f"Class {mukey!r} occurs {len(matches)} times in the Variables "
                f"table of {hdf_path}; the parameters are ambiguous."
            )
        if matches:
            row = variables[matches[0]]
            return {
                field: float(row[field])
                for field in fields
                if field != 'Name' and variables.dtype[field].kind in 'fiu'
            }

        dependency_columns = (
            dependency_classes.dtype.names
            if dependency_classes is not None and dependency_classes.dtype.names
            else ()
        )
        if len(dependency_columns) > 1:
            for column in dependency_columns:
                classes = {
                    HdfInfiltration._decode_class_name(v)
                    for v in dependency_classes[column]
                }
                if mukey in classes:
                    raise ValueError(
                        f"{mukey!r} is a {column!r} class, but {hdf_path} keys "
                        f"its parameters by the combined classes of "
                        f"{', '.join(repr(c) for c in dependency_columns)} "
                        "(e.g. 'Land Cover : Soil'). Pass a Variables Name; "
                        "get_infiltration_layer_data() lists them."
                    )
        return None

    @staticmethod
    def _decode_class_name(value: Any) -> str:
        """Decode one fixed-length class-name cell exactly as stored."""
        if isinstance(value, (bytes, np.bytes_)):
            return value.decode('utf-8')
        return str(value)

    @staticmethod
    @log_call
    def calculate_weighted_parameters(soil_stats: pd.DataFrame, 
                                   infiltration_params: dict) -> dict:
        """Calculate weighted infiltration parameters based on soil statistics

        Args:
            soil_stats: DataFrame with soil statistics
            infiltration_params: Dictionary of infiltration parameters by mukey,
                e.g. ``{mukey: get_infiltration_parameters(path, mukey)}``.

        Returns:
            Dictionary of weighted average infiltration parameters, keyed like
            the first entry of ``infiltration_params``. A contributing class is
            a ``soil_stats`` mukey present in ``infiltration_params``; weights
            are its ``Percentage`` over the total ``Percentage``. A parameter
            is left out of the result (and a warning names it) when any
            contributing class does not have it: the key is missing, the value
            is NaN, or it is ``-9999.0``. HEC-RAS layers mark unset parameters
            with ``-9999.0`` (for example ``Residual Soil Water Content`` and
            ``Pore Size Distribution Index`` in 7.0.1 Green-Ampt layers); no
            attribute declares it, and it is the only negative value they
            store. When no class contributes (``infiltration_params`` is
            empty, no mukey matches, or the total ``Percentage`` is not
            positive) the result is an empty dict and a warning is logged:
            no value is supplied that the layer does not hold.
        """
        total_weight = float(soil_stats['Percentage'].sum()) if len(soil_stats) else 0.0
        contributing = [
            (row['mukey'], row['Percentage'])
            for _, row in soil_stats.iterrows()
            if row['mukey'] in infiltration_params
        ]
        if not infiltration_params or not contributing or not (
            np.isfinite(total_weight) and total_weight > 0
        ):
            logger.warning(
                "Weighted infiltration parameters are empty: no contributing class "
                "(%d parameter set(s), %d soil row(s) matched, total Percentage %s)",
                len(infiltration_params or {}), len(contributing), total_weight,
            )
            return {}

        first = next(iter(infiltration_params.values()))
        weighted_params = {param: 0.0 for param in first}
        unavailable = set()
        for mukey, percentage in contributing:
            weight = percentage / total_weight
            class_params = infiltration_params[mukey]
            for param in weighted_params:
                if param in unavailable:
                    continue
                value = class_params.get(param)
                if not HdfInfiltration._is_available_parameter(value):
                    unavailable.add(param)
                    continue
                weighted_params[param] += float(value) * weight

        if unavailable:
            logger.warning(
                "Weighted infiltration parameters omit %s: not available "
                "(missing, NaN or -9999) for at least one contributing class",
                ", ".join(sorted(unavailable)),
            )
        return {k: v for k, v in weighted_params.items() if k not in unavailable}

    # HEC-RAS layer tables store -9999.0 for a parameter that is not set.
    _UNSET_PARAMETER_VALUE = -9999.0

    @staticmethod
    def _is_available_parameter(value: Any) -> bool:
        """True for a finite value other than the HEC-RAS unset marker."""
        if value is None:
            return False
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        return bool(np.isfinite(number)) and number != HdfInfiltration._UNSET_PARAMETER_VALUE


    @staticmethod
    def _get_table_info(hdf_file: h5py.File, table_path: str) -> Tuple[List[str], List[str], List[str]]:
        """Get column names and types from HDF table
        
        Args:
            hdf_file: Open HDF file object
            table_path: Path to table in HDF file
            
        Returns:
            Tuple of (column names, numpy dtypes, column descriptions)
        """
        if table_path not in hdf_file:
            return [], [], []
            
        dataset = hdf_file[table_path]
        dtype = dataset.dtype
        
        # Extract column names and types
        col_names = []
        col_types = []
        col_descs = []
        
        for name in dtype.names:
            col_names.append(name)
            col_types.append(dtype[name].str)
            col_descs.append(name)  # Could be enhanced to get actual descriptions
            
        return col_names, col_types, col_descs


    @staticmethod
    @log_call
    @standardize_input(file_type='geom_hdf')
    def get_landcover_raster_stats(
        geom_hdf_path: Path,
        landcover_hdf_path: Path = None,
        ras_object: Any = None
    ) -> pd.DataFrame:
        """
        Calculate land cover statistics for each 2D flow area using the area's perimeter.
        
        Parameters
        ----------
        geom_hdf_path : Path
            Path to the HEC-RAS geometry HDF file containing the 2D flow areas
        landcover_hdf_path : Path, optional
            Path to the land cover HDF file. If None, uses landcover_hdf_path from rasmap_df
        ras_object : Any, optional
            Optional RAS object. If not provided, uses global ras instance
            
        Returns
        -------
        pd.DataFrame
            DataFrame with land cover statistics for each 2D flow area, including:
            - mesh_name: Name of the 2D flow area
            - land_cover: Land cover classification name
            - percentage: Percentage of 2D flow area covered by this land cover type
            - area_sqm: Area in square meters
            - area_acres: Area in acres
            - area_sqmiles: Area in square miles
            - mannings_n: Manning's n value for this land cover type
            - percent_impervious: Percent impervious for this land cover type
        
        Notes
        -----
        Requires the rasterstats package to be installed. Area outputs are
        derived from categorical pixel counts scaled by raster cell area.
        """
        try:
            from rasterstats import zonal_stats
            import shapely  # noqa: F401
            import geopandas as gpd  # noqa: F401
            import numpy as np  # noqa: F401
            import tempfile  # noqa: F401
            import os  # noqa: F401
            import rasterio
        except ImportError as e:
            logger.error(f"Failed to import required package: {e}. Please run 'pip install rasterstats shapely geopandas rasterio'")
            raise e
        
        # Import here to avoid circular imports
        from .HdfMesh import HdfMesh
        
        try:
            landcover_hdf_path = HdfInfiltration._resolve_rasmap_hdf_path(
                landcover_hdf_path,
                "landcover_hdf_path",
                ras_object,
            )
            if not landcover_hdf_path.exists():
                logger.warning(
                    "Land cover HDF path does not exist: %s",
                    landcover_hdf_path,
                )
                return pd.DataFrame()
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as e:
            logger.error("Error resolving landcover_hdf_path: %s", e)
            return pd.DataFrame()
        
        # Get land cover map (raster to ID mapping)
        try:
            with h5py.File(landcover_hdf_path, 'r') as hdf:
                if '//Raster Map' not in hdf:
                    logger.error(f"No Raster Map found in {landcover_hdf_path}")
                    return pd.DataFrame()
                
                raster_map_data = read_typed(hdf['//Raster Map'])
                raster_map = {int(item[0]): item[1].decode('utf-8').strip() for item in raster_map_data}
                
                # Get land cover variables (mannings_n and percent_impervious)
                variables = {}
                if '//Variables' in hdf:
                    var_data = read_typed(hdf['//Variables'])
                    for row in var_data:
                        name = row[0].decode('utf-8').strip()
                        mannings_n = float(row[1])
                        percent_impervious = float(row[2])
                        variables[name] = {
                            'mannings_n': mannings_n,
                            'percent_impervious': percent_impervious
                        }
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading land cover data from HDF: {str(e)}")
            return pd.DataFrame()
        
        # Get 2D flow areas
        mesh_areas = HdfMesh.get_mesh_areas(geom_hdf_path)
        if mesh_areas.empty:
            logger.warning(f"No 2D flow areas found in {geom_hdf_path}")
            return pd.DataFrame()
        
        # Check for the TIF file with same name as HDF
        tif_path = landcover_hdf_path.with_suffix('.tif')
        if not tif_path.exists():
            logger.error(f"No raster file found at {tif_path}")
            return pd.DataFrame()
        
        # List to store all results
        all_results = []
        total_meshes = len(mesh_areas)
        no_stats_meshes = []
        nodata_only_meshes = []
        mesh_errors = []
        value_errors = []
        
        # Read the raster data and info
        try:
            with rasterio.open(tif_path) as src:
                no_data = src.nodata if src.nodata is not None else -9999
                cell_area_sqm = HdfInfiltration._get_raster_cell_area_sqm(src)
                
                # Calculate zonal statistics for each 2D flow area
                for _, mesh_row in mesh_areas.iterrows():
                    mesh_name = mesh_row['mesh_name']
                    mesh_geom = mesh_row['geometry']
                    
                    # Get zonal statistics directly using rasterio grid
                    try:
                        stats = zonal_stats(
                            mesh_geom,
                            tif_path,
                            categorical=True,
                            nodata=no_data
                        )[0]
                        
                        # Skip if no stats
                        if not stats:
                            no_stats_meshes.append(mesh_name)
                            logger.debug(f"No land cover data found for 2D flow area: {mesh_name}")
                            continue

                        area_by_value, total_area_sqm = (
                            HdfInfiltration._categorical_counts_to_area_sqm(
                                stats,
                                no_data=no_data,
                                cell_area_sqm=cell_area_sqm,
                            )
                        )
                        if not area_by_value:
                            nodata_only_meshes.append(mesh_name)
                            logger.debug(
                                f"No non-NoData land cover pixels found for 2D "
                                f"flow area: {mesh_name}"
                            )
                            continue

                        # Process each land cover type
                        for raster_val, area_sqm in area_by_value.items():
                                
                            try:
                                # Get land cover name from raster map
                                land_cover = raster_map.get(int(raster_val), f"Unknown-{raster_val}")
                                
                                # Get Manning's n and percent impervious
                                mannings_n = variables.get(land_cover, {}).get('mannings_n', None)
                                percent_impervious = variables.get(land_cover, {}).get('percent_impervious', None)
                                
                                percentage = (area_sqm / total_area_sqm) * 100 if total_area_sqm > 0 else 0
                                
                                all_results.append({
                                    'mesh_name': mesh_name,
                                    'land_cover': land_cover,
                                    'percentage': percentage,
                                    'area_sqm': area_sqm,
                                    'area_acres': area_sqm * HdfInfiltration.SQM_TO_ACRE,
                                    'area_sqmiles': area_sqm * HdfInfiltration.SQM_TO_SQMILE,
                                    'mannings_n': mannings_n,
                                    'percent_impervious': percent_impervious
                                })
                            except Exception as e:
                                reraise_required(e)
                                value_errors.append(f"{mesh_name}/{raster_val}")
                                logger.debug(
                                    f"Error processing land cover raster value {raster_val} "
                                    f"for mesh {mesh_name}: {e}",
                                    exc_info=True,
                                )
                                continue
                    except Exception as e:
                        reraise_required(e)
                        mesh_errors.append(mesh_name)
                        logger.debug(
                            f"Error calculating land cover statistics for mesh {mesh_name}: {str(e)}",
                            exc_info=True,
                        )
                        continue
                HdfInfiltration._log_raster_mesh_diagnostics(
                    "land cover",
                    total_meshes,
                    no_stats_meshes,
                    nodata_only_meshes,
                    mesh_errors,
                )
                if value_errors:
                    logger.warning(
                        f"Skipped {len(value_errors)} land cover raster value(s) during "
                        f"stats processing; first: {HdfInfiltration._format_log_samples(value_errors)}"
                    )
        except ValueError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error opening raster file {tif_path}: {str(e)}")
            return pd.DataFrame()
        
        # Create DataFrame with results
        results_df = pd.DataFrame(all_results)
        
        # Sort by mesh_name, percentage (descending)
        if not results_df.empty:
            results_df = results_df.sort_values(['mesh_name', 'percentage'], ascending=[True, False])
        
        return results_df
