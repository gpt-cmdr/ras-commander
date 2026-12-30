"""
RasUnsteady - Operations for handling unsteady flow files in HEC-RAS projects.

This module is part of the ras-commander library and uses a centralized logging configuration.

Logging Configuration:
- The logging is set up in the logging_config.py file.
- A @log_call decorator is available to automatically log function calls.
- Log levels: DEBUG, INFO, WARNING, ERROR, CRITICAL
- Logs are written to both console and a rotating file handler.
- The default log file is 'ras_commander.log' in the 'logs' directory.
- The default log level is INFO.

To use logging in this module:
1. Use the @log_call decorator for automatic function call logging.
2. For additional logging, use logger.[level]() calls (e.g., logger.info(), logger.debug()).


Example:
    @log_call
    def my_function():
        logger.debug("Additional debug information")
        # Function logic here
        
-----

All of the methods in this class are static and are designed to be used without instantiation.

List of Functions in RasUnsteady:
- update_flow_title()
- read_unsteady_description()
- update_unsteady_description()
- update_restart_settings()
- set_restart_settings()
- get_restart_settings()
- set_hydrograph_fixed_start_time()
- extract_boundary_and_tables()
- print_boundaries_and_tables()
- identify_tables()
- parse_fixed_width_table()
- extract_tables()
- write_table_to_file()
- get_met_precipitation_config()
- disable_meteorology()
- set_precipitation_hyetograph()
- set_constant_precipitation()
- set_gridded_precipitation()
- set_gridded_precipitation_geotiff()
- set_gridded_precipitation_grib()
- configure_gridded_dss_precipitation()
- set_meteorological_station()
- get_meteorological_stations()
- set_point_evapotranspiration()
- get_point_evapotranspiration()

Precipitation Functions:
- get_met_precipitation_config() - Read Meteorological Data tab precipitation settings
- disable_meteorology() - Disable all inherited meteorological forcing in text/HDF state
- set_precipitation_hyetograph() - Write hyetograph DataFrame to unsteady file
- set_gridded_precipitation() - Configure GDAL raster precipitation
- set_gridded_precipitation_geotiff() - Normalize GeoTIFF precipitation and configure it
- set_gridded_precipitation_grib() - Normalize GRIB precipitation and configure it
- configure_gridded_dss_precipitation() - Configure gridded DSS precipitation

Meteorological Point Data Functions:
- set_meteorological_station() - Create/update meteorological station metadata
- get_meteorological_stations() - Parse meteorological station metadata
- set_point_evapotranspiration() - Write point ET series from a DataFrame
- get_point_evapotranspiration() - Parse point ET series into a DataFrame

DSS Boundary Condition Functions:
- get_dss_boundaries() - Extract all DSS-linked BCs with full path info
- get_inline_hydrograph_boundaries() - Extract inline table BCs with time series data
- inspect_boundary_blocks() - Inventory exact Boundary Location blocks in an owned stage
- delete_boundary() - Preview/remove one exact block from an owned staged project
- ensure_2d_boundary_location() - Create an empty 2D boundary block after validating geometry
- replace_2d_boundary_locations() - Reset 2D boundary blocks from geometry-backed specs
- update_dss_run_identifier() - Update DSS path F-part for new scenarios
- set_boundary_dss_link() - Convert inline BC to DSS-linked (complete state transition)
- set_boundary_inline_hydrograph() - Write inline hydrograph, convert DSS to inline
- set_stage_hydrograph_initial_stage() - Set one exact 2D stage boundary's initial-stage flag
- set_flow_hydrograph_slope() - Add or update `Flow Hydrograph Slope=` (EG slope) for a Flow Hydrograph BC
- set_normal_depth_boundary() - Add or update Normal Depth (Friction Slope=) for a 1D river or 2D BC line boundary
- get_unique_dss_subbasins() - Get unique HMS subbasin names from DSS paths
- update_dss_path_by_station() - Update DSS A-part for specific river station
- update_flow_multiplier_by_station() - Update/insert QMult for specific river station
- update_boundary_dss_paths() - Batch update DSS paths and multipliers
- get_rating_curve() - Read Rating Curve (stage, discharge) pairs from a boundary
- set_rating_curve() - Write or replace Rating Curve data on a boundary

Stage/Flow Hydrograph Functions (Internal Boundary):
- get_stage_flow_hydrograph() - Read observed stage/flow pairs from an internal BC
- set_stage_flow_hydrograph() - Write observed stage/flow pairs to an internal BC

Lateral Inflow Hydrograph Functions:
- get_lateral_inflow_hydrograph() - Read lateral inflow hydrograph data from a boundary
- set_lateral_inflow_hydrograph() - Write lateral inflow hydrograph data to a boundary

Uniform Lateral Inflow Hydrograph Functions:
- get_uniform_lateral_inflow_hydrograph() - Read uniform lateral inflow data (reach-based BC)
- set_uniform_lateral_inflow_hydrograph() - Write uniform lateral inflow data (reach-based BC)

Initial Conditions Method Selection:
- get_initial_flow_method() - Determine which IC method is active (restart_file, prior_ws, initial_flow_distribution, none)
- set_initial_flow_method() - Set the IC method selection (restart_file, prior_ws, initial_flow_distribution, none)
- get_prior_ws_filename() - Read Prior WS Filename and Profile from unsteady file
- set_prior_ws_filename() - Start from an earlier result: switch, result file and profile

Initial Flow Distribution Table:
- get_initial_conditions() - Read all IC entries (flow, storage, rrr) as DataFrame
- set_initial_conditions() - Write IC entries from list of dicts or DataFrame (auto-sets IC method)
- validate_initial_flow_stations() - Check IC flow stations match geometry cross sections

Non-Newtonian Method Selection:
- get_non_newtonian_method() - Read the Non-Newtonian method integer and return name
- set_non_newtonian_method() - Set the Non-Newtonian method by integer or name

"""
import math
import numbers
import os
import tempfile
import warnings
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from ._fixed_width import _format_fixed_width_value
from .RasPrj import ras
from .LoggingConfig import get_logger
from ._precip_timing import affected_version, early_rate_changes
from .fast_hdf import release_native_sessions
from .Decorators import log_call
from .fast_hdf import read_attr, read_attrs, read_typed
import pandas as pd
import numpy as np
import re
from typing import TYPE_CHECKING, Union, Optional, Any, Tuple, Dict, List, Sequence
from ._ras_text import (
    _FLOW_DESCRIPTIONS, _mark_descriptions, _normalize_ras_newlines, _replace_ras_bytes, _split_ras_records,
    _without_descriptions, _write_ras_text,
)

if TYPE_CHECKING:
    from .ComputeResults import PrecipRasterImportResult
    from .RasBoundary import BoundaryMutationResult
    from .RasProject import StageProjectResult
    from .precip import (
        GriddedPrecipitationCapabilities,
        GriddedPrecipitationImportResult,
    )



logger = get_logger(__name__)

# Module code starts here

class RasUnsteady:
    """
    Class for all operations related to HEC-RAS unsteady flow files.
    """
    @staticmethod
    def _path_name(pathlike: Union[str, Path]) -> str:
        """Return a concise filename label for logging."""
        path_str = str(pathlike).rstrip("\\/")
        if not path_str:
            return path_str
        return path_str.replace("\\", "/").rsplit("/", 1)[-1]

    _PRECIP_VARIABLE_CANDIDATES = (
        "APCP_surface",
        "APCP",
        "precip",
        "precipitation",
        "rain",
    )
    _DSS_BOUNDARY_DEPRECATED_COLUMNS = {
        'sa_2d_name': 'area_2d',
        'bc_line': 'bc_line_name',
    }
    _BOUNDARY_TYPE_KEYWORDS: Tuple[Tuple[str, str], ...] = (
        ("Lateral Inflow Hydrograph=", "Lateral Inflow Hydrograph"),
        ("Uniform Lateral Inflow Hydrograph=", "Uniform Lateral Inflow Hydrograph"),
        ("Uniform Lateral Inflow=", "Uniform Lateral Inflow"),
        ("Observed Stage and Flow Hydrograph=", "Observed Stage and Flow"),
        ("Flow Hydrograph=", "Flow Hydrograph"),
        ("Stage Hydrograph=", "Stage Hydrograph"),
        ("Precipitation Hydrograph=", "Precipitation Hydrograph"),
        ("Rating Curve=", "Rating Curve"),
        ("Friction Slope=", "Normal Depth"),
        ("Gate Name=", "Gate Opening"),
        ("Gate Openings=", "Gate Opening"),
        ("Ground Water Interflow=", "Ground Water Interflow"),
        ("Navigation Dam=", "Navigation Dam"),
        ("Rule Operation=", "Rule Operation"),
    )
    # Boundary types that "Flow Hydrograph QMult=" scales.
    _FLOW_MULTIPLIER_TYPES = (
        "Flow Hydrograph",
        "Lateral Inflow Hydrograph",
        "Uniform Lateral Inflow Hydrograph",
        "Uniform Lateral Inflow",
    )
    _GLOBAL_TRAILER_PREFIXES = (
        "Met Station=",
        "Meteorological Station=",
        "Met Point Raster Parameters=",
        "Met Station Name=",
        "Met Station Gauge Height=",
        "Met Station LL=",
        "Met Station XY=",
        "Precipitation Mode=",
        "Wind Mode=",
        "Air Density Mode=",
        "Met BC=",
        "Non-Newtonian",
        "User Yeild=",
        "User Yield=",
        "Herschel-Bulkley",
        "Clastic",
        "Coulomb",
        "Voellmy",
        "Lava",
        "Temperature=",
        "Heat Ballance=",
        "Viscosity=",
        "Yield Strength=",
        "Consistency Factor=",
        "Profile Coefficient=",
        "Lava Param=",
    )
    _MET_PRECIP_MANAGED_PREFIXES: Tuple[str, ...] = (
        "Precipitation Mode=",
        "Met BC=Precipitation|Mode=",
        "Met BC=Precipitation|Constant Value=",
        "Met BC=Precipitation|Constant Units=",
        "Met BC=Precipitation|Point Interpolation=",
        "Met BC=Precipitation|Gridded Source=",
        "Met BC=Precipitation|Gridded Interpolation=",
        "Met BC=Precipitation|Gridded DSS Filename=",
        "Met BC=Precipitation|Gridded DSS Pathname=",
        "Met BC=Precipitation|Gridded GDAL Filename=",
        "Met BC=Precipitation|Gridded GDAL Group=",
        "Met BC=Precipitation|Gridded GDAL Datasetname=",
        "Met BC=Precipitation|Gridded GDAL Folder=",
        "Met BC=Precipitation|Gridded GDAL Filter=",
    )
    _MET_PRECIP_ANCHOR_PREFIXES: Tuple[str, ...] = (
        _MET_PRECIP_MANAGED_PREFIXES
        + ("Met BC=Precipitation|",)
    )
    _GRIDDED_REQUIRED_MET_MODES: Tuple[Tuple[str, str], ...] = (
        ("Evapotranspiration", "None"),
        ("Air Density", "Constant"),
        ("Air Pressure", "Constant"),
    )
    _MET_HEADER_PREFIXES: Tuple[str, ...] = (
        "Met Point Raster Parameters=",
        "Precipitation Mode=",
        "Wind Mode=",
        "Air Density Mode=",
        "Wave Mode=",
    )

    @staticmethod
    def _find_precipitation_variable(
        dataset: Any,
        preferred: Optional[str] = None,
    ) -> Optional[str]:
        """Return the precipitation variable name used by HEC-RAS GDAL import."""
        candidates: List[str] = []
        if preferred:
            candidates.append(str(preferred))
        candidates.extend(
            name
            for name in RasUnsteady._PRECIP_VARIABLE_CANDIDATES
            if name not in candidates
        )
        for var_name in candidates:
            if var_name in dataset.data_vars:
                return var_name
        return None

    @staticmethod
    def _open_netcdf_dataset(netcdf_path: Path, xarray_module: Any) -> Any:
        """Open a NetCDF dataset, preferring the quieter h5netcdf backend."""
        try:
            return xarray_module.open_dataset(netcdf_path, engine="h5netcdf")
        except Exception as h5netcdf_error:
            logger.debug(
                "h5netcdf could not open %s; falling back to xarray default backend: %s",
                netcdf_path,
                h5netcdf_error,
            )
            return xarray_module.open_dataset(netcdf_path)

    @staticmethod
    def _decode_netcdf_text(value: Any) -> str:
        """Decode NetCDF string-like metadata to plain text."""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore").strip()
        if isinstance(value, np.bytes_):
            return value.tobytes().decode("utf-8", errors="ignore").strip()
        if isinstance(value, np.ndarray):
            if value.shape == ():
                return RasUnsteady._decode_netcdf_text(value.item())
            if value.dtype.kind in {"S", "U"}:
                return "".join(
                    RasUnsteady._decode_netcdf_text(item)
                    for item in value.tolist()
                ).strip()
        return str(value).strip()

    @staticmethod
    def _crs_metadata_to_wkt(value: Any) -> Optional[str]:
        """Convert NetCDF CRS metadata to the WKT string written by HEC-RAS."""
        crs_text = RasUnsteady._decode_netcdf_text(value)
        if not crs_text:
            return None

        upper_text = crs_text.upper()
        if upper_text.startswith(("PROJCS[", "GEOGCS[")):
            return crs_text

        try:
            from pyproj import CRS

            return CRS.from_user_input(crs_text).to_wkt(version="WKT1_GDAL")
        except Exception as exc:
            if upper_text.startswith(("PROJCRS[", "GEOGCRS[")):
                return crs_text
            raise ValueError(
                f"Could not parse NetCDF CRS metadata as WKT/EPSG: {crs_text!r}"
            ) from exc

    @staticmethod
    def _get_netcdf_crs_wkt(dataset: Any, precip_var: str) -> str:
        """Read CRS WKT from CF/rioxarray-style NetCDF metadata."""
        data_array = dataset[precip_var]
        metadata_sources: List[Any] = []
        metadata_source_names: set[str] = set()

        grid_mapping_name = data_array.attrs.get("grid_mapping")
        if grid_mapping_name and grid_mapping_name in dataset.variables:
            metadata_sources.append(dataset[grid_mapping_name])
            metadata_source_names.add(str(grid_mapping_name))

        for var_name in ("spatial_ref", "crs"):
            if var_name in dataset.variables and var_name not in metadata_source_names:
                metadata_sources.append(dataset[var_name])
                metadata_source_names.add(var_name)

        metadata_sources.extend([data_array, dataset])

        for source in metadata_sources:
            attrs = getattr(source, "attrs", {})
            for attr_name in (
                "spatial_ref",
                "crs_wkt",
                "crs",
                "epsg_code",
                "proj4",
            ):
                if attr_name not in attrs:
                    continue
                wkt = RasUnsteady._crs_metadata_to_wkt(attrs[attr_name])
                if wkt:
                    return wkt

        raise ValueError(
            f"NetCDF precipitation variable {precip_var!r} does not define CRS "
            "metadata. Add a CF grid_mapping variable with spatial_ref/crs_wkt "
            "or a parseable CRS attribute."
        )

    @staticmethod
    def _fixed_width_data_line_count(record_count: int) -> int:
        """Return the number of 10-field fixed-width rows used by an inline table."""
        return (record_count + 9) // 10

    @staticmethod
    @log_call
    def update_flow_title(unsteady_file: str, new_title: str, ras_object: Optional[Any] = None) -> None:
        """
        Update the Flow Title in an unsteady flow file (.u*).

        The Flow Title provides a descriptive identifier for unsteady flow scenarios in HEC-RAS. 
        It appears in the HEC-RAS interface and helps differentiate between different flow files.

        Parameters:
            unsteady_file (str): Path to the unsteady flow file or unsteady flow number
            new_title (str): New flow title (max 24 characters, will be truncated if longer)
            ras_object (optional): Custom RAS object to use instead of the global one

        Returns:
            None: The function modifies the file in-place and updates the ras object's unsteady dataframe

        Example:
            # Clone an existing unsteady flow file
            new_unsteady_number = RasPlan.clone_unsteady("02")
            
            # Get path to the new unsteady flow file
            new_unsteady_file = RasPlan.get_unsteady_path(new_unsteady_number)
            
            # Update the flow title
            new_title = "Modified Flow Scenario"
            RasUnsteady.update_flow_title(new_unsteady_file, new_title)
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        
        unsteady_path = Path(unsteady_file)
        new_title = new_title[:24]  # Truncate to 24 characters if longer
        
        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()
            logger.debug(f"Successfully read unsteady flow file: {unsteady_path}")
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise PermissionError(f"Permission denied when reading unsteady flow file: {unsteady_path}")
        
        updated = False
        for i, line in enumerate(lines):
            if line.startswith("Flow Title="):
                old_title = line.strip().split('=')[1]
                lines[i] = f"Flow Title={new_title}\n"
                updated = True
                logger.debug(f"Updated Flow Title from '{old_title}' to '{new_title}'")
                break
        
        if updated:
            try:
                _write_ras_text(
                    unsteady_path, "".join(lines), encoding="utf-8", errors="replace"
                )
                logger.debug(f"Successfully wrote modifications to unsteady flow file: {unsteady_path}")
            except PermissionError:
                logger.error(f"Permission denied when writing to unsteady flow file: {unsteady_path}")
                raise PermissionError(f"Permission denied when writing to unsteady flow file: {unsteady_path}")
            except IOError as e:
                logger.error(f"Error writing to unsteady flow file: {unsteady_path}. {str(e)}")
                raise IOError(f"Error writing to unsteady flow file: {unsteady_path}. {str(e)}")
            logger.info(
                f"Applied Flow Title modification to "
                f"{RasUnsteady._path_name(unsteady_path)}"
            )
            logger.debug(f"Flow Title modification path: {unsteady_path}")
        else:
            logger.warning(f"Flow Title not found in {unsteady_file}")
    
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

    @staticmethod
    @log_call
    def read_unsteady_description(unsteady_number_or_path: Union[str, Path], ras_object: Optional[Any] = None) -> str:
        """
        Read the description from an unsteady flow file (.u##).

        Args:
            unsteady_number_or_path (Union[str, Path]): The unsteady number (e.g., '01')
                or path to the unsteady flow file.
            ras_object (optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            str: The description text, or empty string if not found.

        Raises:
            ValueError: If the unsteady flow file is not found.
        """
        from .RasUtils import RasUtils

        unsteady_file_path = Path(unsteady_number_or_path)
        if not unsteady_file_path.is_file():
            from .RasPlan import RasPlan
            unsteady_file_path = RasPlan.get_unsteady_path(unsteady_number_or_path, ras_object)
            if unsteady_file_path is None or not Path(unsteady_file_path).exists():
                raise ValueError(f"Unsteady flow file not found: {unsteady_number_or_path}")

        return RasUtils._read_description_block(unsteady_file_path)

    @staticmethod
    @log_call
    def update_unsteady_description(unsteady_number_or_path: Union[str, Path], description: str, ras_object: Optional[Any] = None) -> bool:
        """
        Update or insert the description in an unsteady flow file (.u##).

        Args:
            unsteady_number_or_path (Union[str, Path]): The unsteady number (e.g., '01')
                or path to the unsteady flow file.
            description (str): Description text to write.
            ras_object (optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            bool: True if successful, False otherwise.

        Raises:
            ValueError: If the unsteady flow file is not found.
        """
        from .RasUtils import RasUtils

        unsteady_file_path = Path(unsteady_number_or_path)
        if not unsteady_file_path.is_file():
            from .RasPlan import RasPlan
            unsteady_file_path = RasPlan.get_unsteady_path(unsteady_number_or_path, ras_object)
            if unsteady_file_path is None or not Path(unsteady_file_path).exists():
                raise ValueError(f"Unsteady flow file not found: {unsteady_number_or_path}")

        return RasUtils._write_description_block(unsteady_file_path, description, 'Flow Title')

    @staticmethod
    def _resolve_unsteady_file_path(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> Path:
        """
        Resolve an unsteady flow number or explicit path to a .u## file path.
        """
        unsteady_file_path = Path(unsteady_number_or_path)
        if unsteady_file_path.is_file():
            return unsteady_file_path

        from .RasPlan import RasPlan

        resolved_path = RasPlan.get_unsteady_path(unsteady_number_or_path, ras_object)
        if resolved_path is None or not Path(resolved_path).exists():
            raise ValueError(f"Unsteady flow file not found: {unsteady_number_or_path}")
        return Path(resolved_path)

    @staticmethod
    @log_call
    def get_initial_conditions(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Parse initial condition entries from a HEC-RAS unsteady flow file.

        Args:
            unsteady_number_or_path: Unsteady flow number or path to a .u## file.
            ras_object: Optional RAS project object. If None, uses global ``ras``.

        Returns:
            pd.DataFrame: Initial flow, storage/2D elevation, and RRR elevation
                entries from the unsteady file.
        """
        from .usgs.initial_conditions import InitialConditions

        unsteady_file_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path,
            ras_object=ras_object,
        )
        return InitialConditions.parse_initial_conditions(unsteady_file_path)

    @staticmethod
    @log_call
    def set_initial_conditions(
        unsteady_number_or_path: Union[str, Path],
        ic_entries,
        ras_object: Optional[Any] = None,
        auto_set_method: bool = True,
    ) -> None:
        """
        Write initial condition entries to a HEC-RAS unsteady flow file.

        Replaces all existing ``Initial Flow Loc=``, ``Initial Storage Elev=``,
        and ``Initial RRR Elev=`` lines with the provided entries.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"03"``) or path to a ``.u##`` file.
        ic_entries : list[dict] or pd.DataFrame
            IC entries. Each row/dict must have:

            * ``type`` — ``'flow'``, ``'storage'``, or ``'rrr'``
            * ``river``, ``reach``, ``station``, ``value`` (for flow/rrr)
            * ``area_name``, ``value`` (for storage)
        ras_object : RasPrj, optional
            RAS project object. If None, uses global ``ras``.
        auto_set_method : bool, default True
            When True and entries are non-empty, automatically sets the IC
            method to ``initial_flow_distribution`` via
            ``set_initial_flow_method()``.

        Examples
        --------
        >>> import pandas as pd
        >>> ic_df = pd.DataFrame([
        ...     {'type': 'flow', 'river': 'White', 'reach': 'Muncie',
        ...      'station': 15696.24, 'value': 1500},
        ... ])
        >>> RasUnsteady.set_initial_conditions("01", ic_df, ras_object=ras)
        """
        from .usgs.initial_conditions import InitialConditions

        if isinstance(ic_entries, pd.DataFrame):
            entries = ic_entries.to_dict('records')
        else:
            entries = list(ic_entries)

        unsteady_file_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path,
            ras_object=ras_object,
        )
        InitialConditions.write_initial_conditions(unsteady_file_path, entries)

        if auto_set_method and entries:
            RasUnsteady.set_initial_flow_method(
                unsteady_number_or_path,
                method="initial_flow_distribution",
                ras_object=ras_object,
            )

    @staticmethod
    @log_call
    def validate_initial_flow_stations(
        unsteady_number_or_path: Union[str, Path],
        geom_number_or_path: Optional[Union[str, Path]] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Validate that Initial Flow Loc stations match cross sections in geometry.

        Reads the IC table from the unsteady file and checks each ``flow`` entry
        against cross sections parsed from the geometry file. Reports matched,
        unmatched, and summary statistics.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number or path to a ``.u##`` file.
        geom_number_or_path : str or Path, optional
            Geometry file number or path. If None, resolves via the plan that
            references this unsteady file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``valid`` (bool): True if all flow stations have matching XS.
            ``matched`` (list[dict]): Entries with matching geometry XS.
            ``unmatched`` (list[dict]): Entries with no matching geometry XS.
            ``ic_count`` (int): Total flow IC entries checked.
            ``geom_xs_count`` (int): Total XS in geometry.
            ``status`` (str): passed, failed, unavailable, or not_applicable.
            ``reason`` (str): Explicit outcome reason. Present flow ICs with
            missing or unreadable geometry are unavailable and ``valid=False``.
            No flow IC entries is not_applicable and vacuously valid; this is
            not a completeness check for the boundary conditions or the plan.
        """
        from ras_commander import ras as global_ras
        _ras = ras_object if ras_object is not None else global_ras

        ic_df = RasUnsteady.get_initial_conditions(
            unsteady_number_or_path, ras_object=ras_object,
        )
        flow_ics = ic_df[ic_df['type'] == 'flow'] if len(ic_df) > 0 else ic_df

        if geom_number_or_path is None:
            geom_path = None
            if hasattr(_ras, 'plan_df') and hasattr(_ras, 'unsteady_df'):
                try:
                    unsteady_path = RasUnsteady._resolve_unsteady_file_path(
                        unsteady_number_or_path, ras_object=ras_object,
                    )
                    u_name = unsteady_path.name
                    for _, plan_row in _ras.plan_df.iterrows():
                        u_num = plan_row.get('unsteady_number')
                        if u_num is not None and f".u{str(u_num).zfill(2)}" in u_name:
                            g_num = plan_row.get('Geom File')
                            if g_num is not None:
                                g_match = _ras.geom_df[
                                    _ras.geom_df['geom_number'] == str(g_num)
                                ]
                                if len(g_match) > 0:
                                    geom_path = Path(g_match.iloc[0]['full_path'])
                                break
                except Exception:
                    pass
        else:
            geom_path = Path(geom_number_or_path)
            if not geom_path.is_file() and hasattr(_ras, 'geom_df'):
                g_match = _ras.geom_df[
                    _ras.geom_df['geom_number'] == str(geom_number_or_path)
                ]
                if len(g_match) > 0:
                    geom_path = Path(g_match.iloc[0]['full_path'])

        geom_stations = set()

        def normalize_station(value):
            # Geometry RS is a string and may carry one native interpolation
            # marker; flow ICs normally expose the numeric station already.
            if isinstance(value, str):
                value = value.strip()
                if value.endswith('*'):
                    value = value[:-1]
            station_value = float(value)
            if not math.isfinite(station_value):
                raise ValueError("Cross-section station must be finite")
            return station_value

        geometry_reason = 'geometry_not_resolved'
        if geom_path is not None:
            geometry_reason = 'geometry_file_missing'
        if geom_path is not None and geom_path.is_file():
            try:
                from ras_commander.geom import GeomCrossSection
                xs_df = GeomCrossSection.get_cross_sections(geom_path)
                geometry_reason = 'geometry_has_no_cross_sections'
                if xs_df is not None and len(xs_df) > 0:
                    for _, xs_row in xs_df.iterrows():
                        # GeomCrossSection's public schema uses River/Reach/RS.
                        river = str(xs_row['River']).strip()
                        reach = str(xs_row['Reach']).strip()
                        station = normalize_station(xs_row['RS'])
                        if not river or not reach or not math.isfinite(station):
                            raise ValueError("Invalid geometry cross-section identity")
                        geom_stations.add((river, reach, station))
                    geometry_reason = None
            except Exception as e:
                geom_stations.clear()
                geometry_reason = 'geometry_read_failed'
                logger.warning(f"Could not parse geometry for validation: {e}")

        matched = []
        unmatched = []
        for _, ic_row in flow_ics.iterrows():
            river = str(ic_row.get('river', '')).strip()
            reach = str(ic_row.get('reach', '')).strip()
            station = ic_row.get('station')
            entry = {
                'river': river, 'reach': reach,
                'station': station, 'value': ic_row.get('value'),
            }
            try:
                station_key = normalize_station(station)
                station_matches = (river, reach, station_key) in geom_stations
            except (TypeError, ValueError, OverflowError):
                station_matches = False
            if station_matches:
                matched.append(entry)
            else:
                unmatched.append(entry)

        if len(flow_ics) == 0:
            valid = True
            status, reason = 'not_applicable', 'no_initial_flow_entries'
        elif not geom_stations:
            valid = False
            status, reason = 'unavailable', geometry_reason
            logger.warning("Geometry XS unavailable; initial flow stations could not be validated")
        else:
            valid = len(unmatched) == 0
            status = 'passed' if valid else 'failed'
            reason = 'stations_match_geometry' if valid else 'unmatched_flow_stations'

        logger.info(
            f"IC validation: {len(matched)} matched, {len(unmatched)} unmatched "
            f"out of {len(flow_ics)} flow ICs ({len(geom_stations)} XS in geometry)"
        )
        return {
            'valid': valid,
            'matched': matched,
            'unmatched': unmatched,
            'ic_count': len(flow_ics),
            'geom_xs_count': len(geom_stations),
            'status': status,
            'reason': reason,
        }

    # -------------------------------------------------------------------------
    # Storage Area / 2D Flow Area Initial Elevation helpers
    # -------------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_initial_storage_elevations(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """Return only the storage/2D-area IC entries from the unsteady file.

        Convenience wrapper around ``get_initial_conditions()`` that filters
        to ``type == 'storage'`` rows.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object.

        Returns
        -------
        pd.DataFrame
            Columns: ``type``, ``area_name``, ``value``.
        """
        ic_df = RasUnsteady.get_initial_conditions(
            unsteady_number_or_path, ras_object=ras_object,
        )
        if len(ic_df) == 0:
            return ic_df
        return ic_df[ic_df['type'] == 'storage'].reset_index(drop=True)

    @staticmethod
    @log_call
    def set_initial_storage_elevation(
        unsteady_number_or_path: Union[str, Path],
        area_name: str,
        elevation: float,
        ras_object: Optional[Any] = None,
    ) -> None:
        """Add or update a single storage/2D-area initial elevation.

        Reads the current IC table, replaces the entry for *area_name* (or
        appends it if absent), and writes the table back.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number or path to a ``.u##`` file.
        area_name : str
            Storage area or 2D flow area name (as stored in the geometry).
        elevation : float
            Initial water-surface elevation for this area.
        ras_object : RasPrj, optional
            RAS project object.
        """
        ic_df = RasUnsteady.get_initial_conditions(
            unsteady_number_or_path, ras_object=ras_object,
        )
        entries = ic_df.to_dict('records') if len(ic_df) > 0 else []

        replaced = False
        for entry in entries:
            if entry.get('type') == 'storage' and str(entry.get('area_name', '')).strip() == str(area_name).strip():
                entry['value'] = elevation
                replaced = True
                break
        if not replaced:
            entries.append({
                'type': 'storage',
                'area_name': area_name,
                'value': elevation,
                'river': None,
                'reach': None,
                'station': None,
            })

        RasUnsteady.set_initial_conditions(
            unsteady_number_or_path, entries, ras_object=ras_object,
        )
        logger.info(f"Set initial elevation for '{area_name}' = {elevation}")

    @staticmethod
    @log_call
    def get_min_storage_elevations(
        geom_hdf_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, float]:
        """Read minimum elevations for all storage/2D areas from geometry HDF.

        Equivalent to the HEC-RAS GUI *Import Min SA Elevation(s)* button.
        Uses ``HdfStorageArea.get_storage_area_names()`` and
        ``HdfStorageArea.get_storage_area_properties()`` to extract the
        ``Min Elev`` attribute from the preprocessed geometry HDF.

        Parameters
        ----------
        geom_hdf_path : str or Path
            Path to a geometry HDF file (e.g. ``"model.g01.hdf"``).
        ras_object : RasPrj, optional
            RAS project object.

        Returns
        -------
        dict[str, float]
            Mapping of area name to minimum elevation.
        """
        from .hdf.HdfStorageArea import HdfStorageArea

        geom_hdf_path = Path(geom_hdf_path)
        sa_names = HdfStorageArea.get_storage_area_names(
            geom_hdf_path, ras_object=ras_object,
        )
        result: Dict[str, float] = {}
        for sa_name in sa_names:
            props = HdfStorageArea.get_storage_area_properties(
                geom_hdf_path, sa_name, ras_object=ras_object,
            )
            min_elev = props.get('min_elev') or props.get('Min Elev')
            if min_elev is not None:
                result[sa_name] = float(min_elev)
        logger.info(f"Read min elevations for {len(result)} storage areas from {geom_hdf_path.name}")
        return result

    @staticmethod
    def _read_output_profile_ic_entries(
        source_plan_hdf: Path,
        time_index: int,
        include_1d: bool,
        include_storage: bool,
    ) -> list:
        """Read the IC entries of :meth:`set_ic_from_output_profile` (read-only)."""
        import h5py

        entries: list = []
        base = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"

        with h5py.File(source_plan_hdf, "r") as hdf:
            if base not in hdf:
                raise ValueError(f"No unsteady time series results in {source_plan_hdf.name}")

            if include_1d:
                xs_path = f"{base}/Cross Sections"
                if xs_path in hdf and f"{xs_path}/Flow" in hdf:
                    attrs = read_typed(hdf[f"{xs_path}/Cross Section Attributes"], slice(None))
                    flow = read_typed(hdf[f"{xs_path}/Flow"], (time_index, slice(None)))
                    for i, attr in enumerate(attrs):
                        river = attr["River"].decode("utf-8").strip()
                        reach = attr["Reach"].decode("utf-8").strip()
                        station = attr["Station"].decode("utf-8").strip()
                        try:
                            station_val = float(station)
                        except ValueError:
                            station_val = station
                        entries.append({
                            "type": "flow",
                            "river": river,
                            "reach": reach,
                            "station": station_val,
                            "value": float(flow[i]),
                            "area_name": None,
                        })
                    logger.info(f"Read flow at {len(attrs)} cross sections from {source_plan_hdf.name}")

            if include_storage:
                sa_path = f"{base}/Storage Areas"
                geom_sa = "Geometry/Storage Areas/Attributes"
                if sa_path in hdf and f"{sa_path}/Water Surface" in hdf and geom_sa in hdf:
                    sa_attrs = read_typed(hdf[geom_sa], slice(None))
                    ws = read_typed(hdf[f"{sa_path}/Water Surface"], (time_index, slice(None)))
                    for i, sa in enumerate(sa_attrs):
                        name = sa["Name"].decode("utf-8").strip() if isinstance(sa["Name"], bytes) else str(sa["Name"]).strip()
                        if i < len(ws):
                            entries.append({
                                "type": "storage",
                                "area_name": name,
                                "value": float(ws[i]),
                                "river": None,
                                "reach": None,
                                "station": None,
                            })
                    logger.info(f"Read WSE for {len(sa_attrs)} storage areas from {source_plan_hdf.name}")
        return entries

    @staticmethod
    @log_call
    def set_ic_from_output_profile(
        unsteady_number_or_path: Union[str, Path],
        source_plan_hdf: Union[str, Path],
        time_index: int = -1,
        include_1d: bool = True,
        include_storage: bool = True,
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """Populate IC table from a completed simulation's output profile.

        Reads flow at each 1D cross section and water-surface elevation at
        each storage area from the source HDF at the given time step, then
        writes the values as initial conditions in the target unsteady file.

        This replicates the HEC-RAS GUI menu action
        *Set Initial Conditions from Output File*.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Target unsteady flow number or ``.u##`` file path.
        source_plan_hdf : str or Path
            Path to a completed plan HDF file containing results.
        time_index : int, default -1
            Time step index to extract. ``-1`` selects the last time step.
        include_1d : bool, default True
            Include 1D cross-section flow values.
        include_storage : bool, default True
            Include storage-area water-surface elevations.
        ras_object : RasPrj, optional
            RAS project object.

        Returns
        -------
        pd.DataFrame
            The IC entries that were written, with columns matching
            ``get_initial_conditions()`` output.
        """
        source_plan_hdf = Path(source_plan_hdf)
        if not source_plan_hdf.exists():
            raise FileNotFoundError(f"Source plan HDF not found: {source_plan_hdf}")

        entries = RasUnsteady._read_output_profile_ic_entries(
            source_plan_hdf, time_index, include_1d, include_storage
        )

        if not entries:
            logger.warning("No IC entries extracted from output profile")
            return pd.DataFrame(columns=["type", "river", "reach", "station", "value", "area_name"])

        ic_df = pd.DataFrame(entries)
        RasUnsteady.set_initial_conditions(
            unsteady_number_or_path, ic_df, ras_object=ras_object,
        )
        logger.info(f"Wrote {len(entries)} IC entries from output profile to unsteady file")
        return ic_df

    NON_NEWTONIAN_METHODS = {
        0: "Newtonian Assumptions",
        1: "Bingham",
        2: "O'Brien (Quadratic)",
        3: "Clastic Grain-Flow",
        4: "Generalized Herschel-Bulkley",
    }

    BULKING_METHODS = {
        0: "Do Not Bulk",
        1: "Bulk Fluid Volume",
    }

    YIELD_METHODS = {
        0: "Exponential",
        1: "User Yield",
    }

    VISCOSITY_METHODS = {
        0: "Use Coulomb",
        1: "Maron and Pierce",
        2: "User Defined Viscosity",
        3: "User Visc Ratio",
    }

    @staticmethod
    @log_call
    def get_non_newtonian_method(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read the Non-Newtonian method from an unsteady flow file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"03"``) or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``method_id`` (int): Integer method code (0-4).
            ``method_name`` (str): Human-readable method name.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if line.startswith("Non-Newtonian Method="):
                    value_str = line.split('=', 1)[1].strip().rstrip(',').strip()
                    method_id = int(value_str)
                    method_name = RasUnsteady.NON_NEWTONIAN_METHODS.get(
                        method_id, f"Unknown ({method_id})"
                    )
                    return {'method_id': method_id, 'method_name': method_name}
        return {'method_id': 0, 'method_name': 'Newtonian Assumptions'}

    @staticmethod
    @log_call
    def set_non_newtonian_method(
        unsteady_number_or_path: Union[str, Path],
        method: Union[int, str],
        ras_object: Optional[Any] = None,
        *,
        create_if_missing: bool = False,
    ) -> None:
        """
        Set the Non-Newtonian method in an unsteady flow file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"03"``) or path to a ``.u##`` file.
        method : int or str
            Method to set. Accepts integer (0-4) or name string:
            ``0``/``"Newtonian Assumptions"``, ``1``/``"Bingham"``,
            ``2``/``"O'Brien (Quadratic)"``, ``3``/``"Clastic Grain-Flow"``,
            ``4``/``"Generalized Herschel-Bulkley"``.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.
        create_if_missing : bool, optional
            Append a HEC-RAS 7.0 Non-Newtonian block with the selected method
            when the existing file has no method record. With the default
            ``False``, a missing method record logs a warning and skips the
            write. After creating a block, use the other Non-Newtonian
            setters to supply the concentration and rheology parameters for
            the selected method before computing.

        Raises
        ------
        ValueError
            If the method is not a valid integer (0-4) or recognized name.
        """
        if isinstance(method, int) and not isinstance(method, bool):
            method_id = method
        elif isinstance(method, str):
            name_to_id = {v.lower(): k for k, v in RasUnsteady.NON_NEWTONIAN_METHODS.items()}
            method_lower = method.lower().strip()
            if method_lower in name_to_id:
                method_id = name_to_id[method_lower]
            elif method.strip().isdigit():
                method_id = int(method.strip())
            else:
                raise ValueError(
                    f"Unknown Non-Newtonian method: '{method}'. "
                    f"Valid names: {list(RasUnsteady.NON_NEWTONIAN_METHODS.values())}"
                )
        else:
            raise ValueError(f"method must be int or str, got {type(method)}")

        if method_id not in RasUnsteady.NON_NEWTONIAN_METHODS:
            raise ValueError(
                f"Invalid method_id {method_id}. Must be 0-4: "
                f"{RasUnsteady.NON_NEWTONIAN_METHODS}"
            )

        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        original = unsteady_file.read_bytes()
        lines = _split_ras_records(original)
        method_key = b"Non-Newtonian Method="
        method_record = method_key + f" {method_id:d} ".encode("ascii")
        for i, line in enumerate(lines):
            if line.startswith(method_key):
                if line.rstrip().endswith(b","):
                    method_record += b","
                if line.rstrip(b"\r\n") != method_record:
                    lines[i] = method_record + b"\r\n"
                    _replace_ras_bytes(unsteady_file, _normalize_ras_newlines(b"".join(lines)))
                break
        else:
            if not create_if_missing:
                logger.warning(
                    "No 'Non-Newtonian Method=' line found in %s. "
                    "Set create_if_missing=True to initialize the block.",
                    unsteady_file.name,
                )
                return

            # Match the HEC-RAS 7.0 GUI-written Non-Newtonian block (excluding Lava records).
            block = (
                method_record + b",",
                b"Non-Newtonian Constant Vol Conc=0",
                b"Non-Newtonian Yield Method= 0 ,",
                b"Non-Newtonian Yield Coef=0, 0",
                b"User Yeild=   0",
                b"Non-Newtonian Sed Visc= 0 ,",
                b"Non-Newtonian Obrian B=0",
                b"User Viscosity=0",
                b"User Viscosity Ratio=0",
                b"Herschel-Bulkley Coef=0, 0",
                b"Clastic Method= 0 ,",
                b"Coulomb Phi=0",
                b"Voellmy X=0",
                b"Non-Newtonian Hindered FV= 0",
                b"Non-Newtonian FV K=0",
                b"Non-Newtonian ds=0",
                b"Non-Newtonian Max Cv=0",
                b"Non-Newtonian Bulking Method= 0 ,",
                b"Non-Newtonian High C Transport= 0 ,",
            )
            prefix = _normalize_ras_newlines(original)
            if prefix and not prefix.endswith(b"\r\n"):
                prefix += b"\r\n"
            _replace_ras_bytes(unsteady_file, prefix + b"\r\n".join(block) + b"\r\n")

        logger.info(
            f"Set Non-Newtonian method to {method_id} "
            f"({RasUnsteady.NON_NEWTONIAN_METHODS[method_id]}) "
            f"in {unsteady_file.name}"
        )

    @staticmethod
    def _has_non_newtonian_block(lines: List[str], unsteady_file: Path) -> bool:
        """Return whether the file has a Non-Newtonian block; log a warning if not."""
        if any(line.startswith('Non-Newtonian Method=') for line in lines):
            return True
        logger.warning(
            "No Non-Newtonian block found in %s; nothing was changed. Call "
            "set_non_newtonian_method(..., create_if_missing=True) first.",
            unsteady_file.name,
        )
        return False

    @staticmethod
    @log_call
    def get_non_newtonian_concentration(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read Non-Newtonian concentration and bulking parameters from a .u## file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``cv`` (float): Volumetric concentration in percent.
            ``bulking_method`` (int): 0=Do Not Bulk, 1=Bulk Fluid Volume.
            ``bulking_method_name`` (str): Human-readable bulking method name.
            ``max_cv`` (float): Maximum volumetric concentration in percent.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        result = {'cv': 0.0, 'bulking_method': 0, 'bulking_method_name': 'Do Not Bulk', 'max_cv': 0.0}
        key_map = {
            'Non-Newtonian Constant Vol Conc=': 'cv',
            'Non-Newtonian Max Cv=': 'max_cv',
        }
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                for key, field in key_map.items():
                    if line.startswith(key):
                        val_str = line.split('=', 1)[1].strip()
                        try:
                            result[field] = float(val_str)
                        except ValueError:
                            pass
                if line.startswith('Non-Newtonian Bulking Method='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        bm = int(val_str.rstrip(","))
                        result['bulking_method'] = bm
                        result['bulking_method_name'] = RasUnsteady.BULKING_METHODS.get(
                            bm, f"Unknown ({bm})"
                        )
                    except ValueError:
                        pass
        return result

    @staticmethod
    @log_call
    def set_non_newtonian_concentration(
        unsteady_number_or_path: Union[str, Path],
        cv: Optional[float] = None,
        bulking_method: Optional[Union[int, str]] = None,
        max_cv: Optional[float] = None,
        ras_object: Optional[Any] = None,
    ) -> None:
        """
        Set Non-Newtonian concentration and bulking parameters in a .u## file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        cv : float, optional
            Volumetric concentration in percent from 0 to 100 inclusive.
            For example, pass 70.0 for 70%.
        bulking_method : int or str, optional
            ``0``/``"Do Not Bulk"`` or ``1``/``"Bulk Fluid Volume"``.
        max_cv : float, optional
            Maximum volumetric concentration in percent from 0 to 100 inclusive.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Raises
        ------
        ValueError
            If either concentration is non-finite or outside 0 to 100, or
            the bulking method is invalid.

        Warns
        -----
        UserWarning
            If either concentration is greater than 0 and at most 1.
            The supplied value is still stored as a percent. Multiply a
            fraction by 100 to convert it to percent before calling.

        Notes
        -----
        HEC-RAS bulk calculations require a volumetric concentration below 100%.
        """
        if cv is None and bulking_method is None and max_cv is None:
            return

        concentrations = (("cv", cv), ("max_cv", max_cv))
        for name, value in concentrations:
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, numbers.Real)
                or not math.isfinite(value)
                or not 0 <= value <= 100
            ):
                raise ValueError(f"{name} must be a finite percent from 0 to 100. Got {value!r}.")

        if bulking_method is not None:
            if isinstance(bulking_method, str):
                name_to_id = {v.lower(): k for k, v in RasUnsteady.BULKING_METHODS.items()}
                bm_lower = bulking_method.lower().strip()
                if bm_lower in name_to_id:
                    bulking_method = name_to_id[bm_lower]
                elif bulking_method.strip().isdigit():
                    bulking_method = int(bulking_method.strip())
                else:
                    raise ValueError(
                        f"Unknown bulking method: '{bulking_method}'. "
                        f"Valid: {list(RasUnsteady.BULKING_METHODS.values())}"
                    )
            if bulking_method not in RasUnsteady.BULKING_METHODS:
                raise ValueError(
                    f"Invalid bulking_method {bulking_method}. Must be 0-1: "
                    f"{RasUnsteady.BULKING_METHODS}"
                )

        for name, value in concentrations:
            if value is not None and 0 < value <= 1.0:
                message = (
                    f"{name}={value} is interpreted as {value}% by HEC-RAS. "
                    "HEC-RAS expects percent (0–100). "
                    "Multiply a fraction (0–1) by 100 to convert it to percent."
                )
                logger.warning(message)
                warnings.warn(message, UserWarning, stacklevel=3)

        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        if not RasUnsteady._has_non_newtonian_block(lines, unsteady_file):
            return

        for i, line in enumerate(lines):
            if cv is not None and line.startswith('Non-Newtonian Constant Vol Conc='):
                lines[i] = f"Non-Newtonian Constant Vol Conc={cv}\n"
            elif bulking_method is not None and line.startswith('Non-Newtonian Bulking Method='):
                lines[i] = f"Non-Newtonian Bulking Method= {bulking_method} \n"
            elif max_cv is not None and line.startswith('Non-Newtonian Max Cv='):
                lines[i] = f"Non-Newtonian Max Cv={max_cv}\n"

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        changes = []
        if cv is not None:
            changes.append(f"cv={cv}%")
        if bulking_method is not None:
            changes.append(f"bulking={RasUnsteady.BULKING_METHODS[bulking_method]}")
        if max_cv is not None:
            changes.append(f"max_cv={max_cv}%")
        logger.info(f"Set NN concentration params ({', '.join(changes)}) in {unsteady_file.name}")

    @staticmethod
    @log_call
    def get_non_newtonian_shear(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read Non-Newtonian yield stress and viscosity parameters from a .u## file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``yield_method`` (int): 0=Exponential, 1=User Yield.
            ``yield_method_name`` (str): Human-readable yield method name.
            ``yield_coef`` (tuple[float, float]): Exponential yield coefficients (a, b).
            ``user_yield`` (float): User-specified yield stress in Pa.
            ``visc_method`` (int): 0=Use Coulomb, 1=Maron and Pierce, 2=User Defined Viscosity, 3=User Visc Ratio.
            ``visc_method_name`` (str): Human-readable viscosity method name.
            ``obrien_b`` (float): O'Brien exponential viscosity B coefficient.
            ``user_viscosity`` (float): User-defined dynamic viscosity in Pa·s.
            ``user_visc_ratio`` (float): Viscosity ratio multiplier.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        result = {
            'yield_method': 0, 'yield_method_name': 'Exponential',
            'yield_coef': (0.0, 0.0), 'user_yield': 0.0,
            'visc_method': 0, 'visc_method_name': 'Use Coulomb',
            'obrien_b': 0.0, 'user_viscosity': 0.0, 'user_visc_ratio': 0.0,
        }
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if line.startswith('Non-Newtonian Yield Method='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        ym = int(val_str.rstrip(","))
                        result['yield_method'] = ym
                        result['yield_method_name'] = RasUnsteady.YIELD_METHODS.get(
                            ym, f"Unknown ({ym})"
                        )
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian Yield Coef='):
                    val_str = line.split('=', 1)[1].strip()
                    parts = [p.strip() for p in val_str.split(',')]
                    try:
                        result['yield_coef'] = (float(parts[0]), float(parts[1]))
                    except (ValueError, IndexError):
                        pass
                elif line.startswith('User Yeild='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['user_yield'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian Sed Visc='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        vm = int(val_str.rstrip(","))
                        result['visc_method'] = vm
                        result['visc_method_name'] = RasUnsteady.VISCOSITY_METHODS.get(
                            vm, f"Unknown ({vm})"
                        )
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian Obrian B='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['obrien_b'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('User Viscosity Ratio='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['user_visc_ratio'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('User Viscosity='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['user_viscosity'] = float(val_str)
                    except ValueError:
                        pass
        return result

    @staticmethod
    @log_call
    def set_non_newtonian_shear(
        unsteady_number_or_path: Union[str, Path],
        yield_method: Optional[Union[int, str]] = None,
        yield_coef: Optional[tuple] = None,
        user_yield: Optional[float] = None,
        visc_method: Optional[Union[int, str]] = None,
        obrien_b: Optional[float] = None,
        user_viscosity: Optional[float] = None,
        user_visc_ratio: Optional[float] = None,
        ras_object: Optional[Any] = None,
    ) -> None:
        """
        Set Non-Newtonian yield stress and viscosity parameters in a .u## file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        yield_method : int or str, optional
            ``0``/``"Exponential"`` or ``1``/``"User Yield"``.
        yield_coef : tuple of (float, float), optional
            Exponential yield coefficients (a, b) for tau_y = a * exp(b * Cv).
        user_yield : float, optional
            User-specified constant yield stress in Pa.
        visc_method : int or str, optional
            ``0``/``"Use Coulomb"``, ``1``/``"Maron and Pierce"``,
            ``2``/``"User Defined Viscosity"``, ``3``/``"User Visc Ratio"``.
        obrien_b : float, optional
            O'Brien exponential viscosity B coefficient.
        user_viscosity : float, optional
            User-defined dynamic viscosity in Pa·s.
        user_visc_ratio : float, optional
            Viscosity ratio multiplier.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.
        """
        all_none = all(v is None for v in [
            yield_method, yield_coef, user_yield, visc_method,
            obrien_b, user_viscosity, user_visc_ratio,
        ])
        if all_none:
            return

        if yield_method is not None:
            if isinstance(yield_method, str):
                name_to_id = {v.lower(): k for k, v in RasUnsteady.YIELD_METHODS.items()}
                ym_lower = yield_method.lower().strip()
                if ym_lower in name_to_id:
                    yield_method = name_to_id[ym_lower]
                elif yield_method.strip().isdigit():
                    yield_method = int(yield_method.strip())
                else:
                    raise ValueError(
                        f"Unknown yield method: '{yield_method}'. "
                        f"Valid: {list(RasUnsteady.YIELD_METHODS.values())}"
                    )
            if yield_method not in RasUnsteady.YIELD_METHODS:
                raise ValueError(
                    f"Invalid yield_method {yield_method}. Must be 0-1: "
                    f"{RasUnsteady.YIELD_METHODS}"
                )

        if visc_method is not None:
            if isinstance(visc_method, str):
                name_to_id = {v.lower(): k for k, v in RasUnsteady.VISCOSITY_METHODS.items()}
                vm_lower = visc_method.lower().strip()
                if vm_lower in name_to_id:
                    visc_method = name_to_id[vm_lower]
                elif visc_method.strip().isdigit():
                    visc_method = int(visc_method.strip())
                else:
                    raise ValueError(
                        f"Unknown viscosity method: '{visc_method}'. "
                        f"Valid: {list(RasUnsteady.VISCOSITY_METHODS.values())}"
                    )
            if visc_method not in RasUnsteady.VISCOSITY_METHODS:
                raise ValueError(
                    f"Invalid visc_method {visc_method}. Must be 0-3: "
                    f"{RasUnsteady.VISCOSITY_METHODS}"
                )

        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        if not RasUnsteady._has_non_newtonian_block(lines, unsteady_file):
            return

        for i, line in enumerate(lines):
            if yield_method is not None and line.startswith('Non-Newtonian Yield Method='):
                lines[i] = f"Non-Newtonian Yield Method= {yield_method} \n"
            elif yield_coef is not None and line.startswith('Non-Newtonian Yield Coef='):
                lines[i] = f"Non-Newtonian Yield Coef={yield_coef[0]}, {yield_coef[1]}\n"
            elif user_yield is not None and line.startswith('User Yeild='):
                lines[i] = f"User Yeild={user_yield}\n"
            elif visc_method is not None and line.startswith('Non-Newtonian Sed Visc='):
                lines[i] = f"Non-Newtonian Sed Visc= {visc_method} \n"
            elif obrien_b is not None and line.startswith('Non-Newtonian Obrian B='):
                lines[i] = f"Non-Newtonian Obrian B={obrien_b}\n"
            elif user_visc_ratio is not None and line.startswith('User Viscosity Ratio='):
                lines[i] = f"User Viscosity Ratio={user_visc_ratio}\n"
            elif user_viscosity is not None and line.startswith('User Viscosity='):
                lines[i] = f"User Viscosity={user_viscosity}\n"

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        changes = []
        if yield_method is not None:
            changes.append(f"yield_method={RasUnsteady.YIELD_METHODS[yield_method]}")
        if yield_coef is not None:
            changes.append(f"yield_coef=({yield_coef[0]}, {yield_coef[1]})")
        if user_yield is not None:
            changes.append(f"user_yield={user_yield} Pa")
        if visc_method is not None:
            changes.append(f"visc_method={RasUnsteady.VISCOSITY_METHODS[visc_method]}")
        if obrien_b is not None:
            changes.append(f"obrien_b={obrien_b}")
        if user_viscosity is not None:
            changes.append(f"user_viscosity={user_viscosity} Pa·s")
        if user_visc_ratio is not None:
            changes.append(f"user_visc_ratio={user_visc_ratio}")
        logger.info(f"Set NN shear params ({', '.join(changes)}) in {unsteady_file.name}")

    @staticmethod
    @log_call
    def get_non_newtonian_herschel_bulkley(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read Generalized Herschel-Bulkley parameters from a .u## file.

        The HB model is: tau = tau_y + K * (du/dy)^n.
        When n=1 the model reduces to Bingham plastic.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``k`` (float): Consistency factor K.
            ``n`` (float): Power index n.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        result = {'k': 0.0, 'n': 0.0}
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if line.startswith('Herschel-Bulkley Coef='):
                    val_str = line.split('=', 1)[1].strip()
                    parts = [p.strip() for p in val_str.split(',')]
                    try:
                        result['k'] = float(parts[0])
                        result['n'] = float(parts[1])
                    except (ValueError, IndexError):
                        pass
                    break
        return result

    @staticmethod
    @log_call
    def set_non_newtonian_herschel_bulkley(
        unsteady_number_or_path: Union[str, Path],
        k: Optional[float] = None,
        n: Optional[float] = None,
        ras_object: Optional[Any] = None,
    ) -> None:
        """
        Set Generalized Herschel-Bulkley parameters in a .u## file.

        The HB model is: tau = tau_y + K * (du/dy)^n.
        When n=1 the model reduces to Bingham plastic.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        k : float, optional
            Consistency factor K.
        n : float, optional
            Power index n (n=1 is Bingham plastic).
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.
        """
        if k is None and n is None:
            return

        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        if not RasUnsteady._has_non_newtonian_block(lines, unsteady_file):
            return

        for i, line in enumerate(lines):
            if line.startswith('Herschel-Bulkley Coef='):
                current = line.split('=', 1)[1].strip()
                parts = [p.strip() for p in current.split(',')]
                try:
                    cur_k = float(parts[0])
                    cur_n = float(parts[1])
                except (ValueError, IndexError):
                    cur_k, cur_n = 0.0, 0.0
                new_k = k if k is not None else cur_k
                new_n = n if n is not None else cur_n
                lines[i] = f"Herschel-Bulkley Coef={new_k}, {new_n}\n"
                break

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        changes = []
        if k is not None:
            changes.append(f"K={k}")
        if n is not None:
            changes.append(f"n={n}")
        logger.info(f"Set HB params ({', '.join(changes)}) in {unsteady_file.name}")

    CLASTIC_METHODS = {
        0: "Coulomb",
        1: "Voellmy",
    }

    HINDERED_FV_METHODS = {
        0: "No Hindered Settling",
        1: "User Specified K",
    }

    HIGH_C_TRANSPORT_METHODS = {
        0: "Yang and Molina",
        1: "Mehta-Boldock",
        2: "Simson Only",
    }

    @staticmethod
    @log_call
    def get_non_newtonian_clastic(
        unsteady_number_or_path: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read Clastic Grain-Flow and auxiliary Non-Newtonian parameters from a .u## file.

        Covers the Clastic method selector, friction angle (Coulomb Phi / legacy
        Voellmy Phi), Voellmy Xi, hindered settling, representative grain size,
        and high-concentration transport equation.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            ``clastic_method`` (int): 0=Coulomb, 1=Voellmy.
            ``clastic_method_name`` (str): Human-readable clastic method name.
            ``coulomb_phi`` (float): Friction angle phi in degrees.
            ``voellmy_x`` (float): Voellmy turbulence parameter Xi.
            ``hindered_fv`` (int): 0=No Hindered Settling, 1=User Specified K.
            ``hindered_fv_name`` (str): Human-readable hindered settling method.
            ``fv_k`` (float): k power parameter for hindered settling.
            ``ds`` (float): Representative grain size in mm (O'Brien only).
            ``high_c_transport`` (int): High-concentration transport equation selector.
            ``high_c_transport_name`` (str): Human-readable transport equation name.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        result = {
            'clastic_method': 0, 'clastic_method_name': 'Coulomb',
            'coulomb_phi': 0.0, 'voellmy_x': 0.0,
            'hindered_fv': 0, 'hindered_fv_name': 'No Hindered Settling',
            'fv_k': 0.0, 'ds': 0.0,
            'high_c_transport': 0, 'high_c_transport_name': 'Yang and Molina',
        }
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if line.startswith('Clastic Method='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        cm = int(val_str.rstrip(","))
                        result['clastic_method'] = cm
                        result['clastic_method_name'] = RasUnsteady.CLASTIC_METHODS.get(
                            cm, f"Unknown ({cm})"
                        )
                    except ValueError:
                        pass
                elif line.startswith('Coulomb Phi=') or line.startswith('Voellmy Phi='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['coulomb_phi'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('Voellmy X='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['voellmy_x'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian Hindered FV='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        hfv = int(val_str.rstrip(","))
                        result['hindered_fv'] = hfv
                        result['hindered_fv_name'] = RasUnsteady.HINDERED_FV_METHODS.get(
                            hfv, f"Unknown ({hfv})"
                        )
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian FV K='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['fv_k'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian ds='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        result['ds'] = float(val_str)
                    except ValueError:
                        pass
                elif line.startswith('Non-Newtonian High C Transport='):
                    val_str = line.split('=', 1)[1].strip()
                    try:
                        hct = int(val_str.rstrip(","))
                        result['high_c_transport'] = hct
                        result['high_c_transport_name'] = RasUnsteady.HIGH_C_TRANSPORT_METHODS.get(
                            hct, f"Unknown ({hct})"
                        )
                    except ValueError:
                        pass
        return result

    @staticmethod
    @log_call
    def set_non_newtonian_clastic(
        unsteady_number_or_path: Union[str, Path],
        clastic_method: Optional[Union[int, str]] = None,
        coulomb_phi: Optional[float] = None,
        voellmy_x: Optional[float] = None,
        hindered_fv: Optional[Union[int, str]] = None,
        fv_k: Optional[float] = None,
        ds: Optional[float] = None,
        high_c_transport: Optional[int] = None,
        ras_object: Optional[Any] = None,
    ) -> None:
        """
        Set Clastic Grain-Flow and auxiliary Non-Newtonian parameters in a .u## file.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or path to a ``.u##`` file.
        clastic_method : int or str, optional
            ``0``/``"Coulomb"`` or ``1``/``"Voellmy"``.
        coulomb_phi : float, optional
            Friction angle phi in degrees. Written as ``Coulomb Phi=``.
        voellmy_x : float, optional
            Voellmy turbulence parameter Xi (only for Voellmy method).
        hindered_fv : int or str, optional
            ``0``/``"No Hindered Settling"`` or ``1``/``"User Specified K"``.
        fv_k : float, optional
            k power parameter for hindered settling equation.
        ds : float, optional
            Representative grain size in mm (O'Brien method).
        high_c_transport : int, optional
            High-concentration transport equation selector (0-2+).
        ras_object : RasPrj, optional
            RAS project object. If None, uses the global ``ras`` object.
        """
        all_none = all(v is None for v in [
            clastic_method, coulomb_phi, voellmy_x, hindered_fv,
            fv_k, ds, high_c_transport,
        ])
        if all_none:
            return

        if clastic_method is not None:
            if isinstance(clastic_method, str):
                name_to_id = {v.lower(): k for k, v in RasUnsteady.CLASTIC_METHODS.items()}
                cm_lower = clastic_method.lower().strip()
                if cm_lower in name_to_id:
                    clastic_method = name_to_id[cm_lower]
                elif clastic_method.strip().isdigit():
                    clastic_method = int(clastic_method.strip())
                else:
                    raise ValueError(
                        f"Unknown clastic method: '{clastic_method}'. "
                        f"Valid: {list(RasUnsteady.CLASTIC_METHODS.values())}"
                    )
            if clastic_method not in RasUnsteady.CLASTIC_METHODS:
                raise ValueError(
                    f"Invalid clastic_method {clastic_method}. Must be 0-1: "
                    f"{RasUnsteady.CLASTIC_METHODS}"
                )

        if hindered_fv is not None:
            if isinstance(hindered_fv, str):
                name_to_id = {v.lower(): k for k, v in RasUnsteady.HINDERED_FV_METHODS.items()}
                hfv_lower = hindered_fv.lower().strip()
                if hfv_lower in name_to_id:
                    hindered_fv = name_to_id[hfv_lower]
                elif hindered_fv.strip().isdigit():
                    hindered_fv = int(hindered_fv.strip())
                else:
                    raise ValueError(
                        f"Unknown hindered FV method: '{hindered_fv}'. "
                        f"Valid: {list(RasUnsteady.HINDERED_FV_METHODS.values())}"
                    )
            if hindered_fv not in RasUnsteady.HINDERED_FV_METHODS:
                raise ValueError(
                    f"Invalid hindered_fv {hindered_fv}. Must be 0-1: "
                    f"{RasUnsteady.HINDERED_FV_METHODS}"
                )

        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        if not RasUnsteady._has_non_newtonian_block(lines, unsteady_file):
            return

        for i, line in enumerate(lines):
            if clastic_method is not None and line.startswith('Clastic Method='):
                lines[i] = f"Clastic Method= {clastic_method} \n"
            elif coulomb_phi is not None and (line.startswith('Coulomb Phi=') or line.startswith('Voellmy Phi=')):
                lines[i] = f"Coulomb Phi={coulomb_phi}\n"
            elif voellmy_x is not None and line.startswith('Voellmy X='):
                lines[i] = f"Voellmy X={voellmy_x}\n"
            elif hindered_fv is not None and line.startswith('Non-Newtonian Hindered FV='):
                lines[i] = f"Non-Newtonian Hindered FV= {hindered_fv} \n"
            elif fv_k is not None and line.startswith('Non-Newtonian FV K='):
                lines[i] = f"Non-Newtonian FV K={fv_k}\n"
            elif ds is not None and line.startswith('Non-Newtonian ds='):
                lines[i] = f"Non-Newtonian ds={ds}\n"
            elif high_c_transport is not None and line.startswith('Non-Newtonian High C Transport='):
                lines[i] = f"Non-Newtonian High C Transport= {high_c_transport} \n"

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        changes = []
        if clastic_method is not None:
            changes.append(f"clastic={RasUnsteady.CLASTIC_METHODS[clastic_method]}")
        if coulomb_phi is not None:
            changes.append(f"phi={coulomb_phi}°")
        if voellmy_x is not None:
            changes.append(f"xi={voellmy_x}")
        if hindered_fv is not None:
            changes.append(f"hindered_fv={RasUnsteady.HINDERED_FV_METHODS[hindered_fv]}")
        if fv_k is not None:
            changes.append(f"fv_k={fv_k}")
        if ds is not None:
            changes.append(f"ds={ds}mm")
        if high_c_transport is not None:
            changes.append(f"high_c_transport={high_c_transport}")
        logger.info(f"Set NN clastic params ({', '.join(changes)}) in {unsteady_file.name}")

    # -------------------------------------------------------------------------
    # Gate Openings — T.S. Gate Openings & Elev Controlled Gates
    # -------------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_gate_openings(
        unsteady_number_or_path,
        boundary_index: int = 0,
        ras_object=None,
    ) -> dict:
        """Read gate opening data from a boundary location block.

        Scans the unsteady flow file for ``Boundary Location=`` blocks that
        contain a ``Gate Name=`` key, and returns gate metadata plus the time
        series opening values for the gate at *boundary_index* (0-based index
        among all gate-bearing boundaries in the file).

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or direct file path.
        boundary_index : int, optional
            0-based index of the gate boundary to read (default ``0``).
        ras_object : optional
            ``RasPrj`` instance for path resolution.

        Returns
        -------
        dict
            Keys:

            - ``gate_name`` (str): gate name from ``Gate Name=`` line
            - ``dss_path`` (str): DSS pathname (empty string if inline)
            - ``use_dss`` (bool): whether DSS link is active
            - ``interval`` (str): time interval, e.g. ``"1HOUR"``
            - ``use_fixed_start`` (bool): fixed-start-time flag
            - ``fixed_start`` (str): fixed start date/time string
            - ``count`` (int): number of opening values
            - ``values`` (list[float]): opening heights per time step
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        gate_blocks: list[dict] = []
        i = 0
        while i < len(lines):
            if lines[i].startswith('Boundary Location='):
                bl_idx = i
                i += 1
                # Look for Gate Name= within this boundary block
                while i < len(lines) and not lines[i].startswith('Boundary Location='):
                    if lines[i].startswith('Gate Name='):
                        gate = {
                            'gate_name': lines[i].split('=', 1)[1].strip(),
                            'dss_path': '',
                            'use_dss': False,
                            'interval': '1HOUR',
                            'use_fixed_start': False,
                            'fixed_start': '',
                            'count': 0,
                            'values': [],
                        }
                        i += 1
                        while i < len(lines) and not lines[i].startswith('Boundary Location='):
                            line = lines[i]
                            if line.startswith('Gate DSS Path='):
                                gate['dss_path'] = line.split('=', 1)[1].strip()
                            elif line.startswith('Gate Use DSS='):
                                gate['use_dss'] = line.split('=', 1)[1].strip().lower() == 'true'
                            elif line.startswith('Gate Time Interval='):
                                gate['interval'] = line.split('=', 1)[1].strip()
                            elif line.startswith('Gate Use Fixed Start Time='):
                                gate['use_fixed_start'] = line.split('=', 1)[1].strip().lower() == 'true'
                            elif line.startswith('Gate Fixed Start Date/Time='):
                                gate['fixed_start'] = line.split('=', 1)[1].strip()
                            elif line.startswith('Gate Openings='):
                                count = int(line.split('=', 1)[1].strip())
                                gate['count'] = count
                                data_start = i + 1
                                i = RasUnsteady._fixed_width_data_end(
                                    lines, data_start, count,
                                    stop_at_blank_line=True,
                                )
                                gate['values'] = RasUnsteady._read_fixed_width_values(
                                    lines, data_start, i, count
                                )
                                gate_blocks.append(gate)
                                break  # done with this gate's data lines
                            i += 1
                        continue  # skip the outer i += 1
                    i += 1
            else:
                i += 1

        if boundary_index >= len(gate_blocks):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(gate_blocks)} gate boundaries found in {unsteady_file.name}"
            )
        return gate_blocks[boundary_index]

    @staticmethod
    @log_call
    def set_gate_openings(
        unsteady_number_or_path,
        values: list,
        boundary_index: int = 0,
        gate_name: Optional[str] = None,
        interval: Optional[str] = None,
        ras_object=None,
    ) -> None:
        """Write gate opening time series to a boundary location block.

        Replaces the ``Gate Openings=`` count and all subsequent data lines for
        the gate at *boundary_index*.  Optionally updates gate name and time
        interval.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"02"``) or direct file path.
        values : list of float
            Opening heights per time step.
        boundary_index : int, optional
            0-based index of the gate boundary to write (default ``0``).
        gate_name : str, optional
            New gate name.  If ``None``, the existing name is kept.
        interval : str, optional
            New time interval (e.g. ``"15MIN"``).  If ``None``, kept.
        ras_object : optional
            ``RasPrj`` instance for path resolution.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Locate the Nth gate boundary's Gate Openings= line
        gate_count = 0
        target_openings_idx = None
        target_name_idx = None
        target_interval_idx = None
        i = 0
        while i < len(lines):
            if lines[i].startswith('Gate Name='):
                if gate_count == boundary_index:
                    target_name_idx = i
                    # Scan forward for metadata and openings line
                    j = i + 1
                    while j < len(lines) and not lines[j].startswith('Boundary Location='):
                        if lines[j].startswith('Gate Time Interval='):
                            target_interval_idx = j
                        elif lines[j].startswith('Gate Openings='):
                            target_openings_idx = j
                            break
                        j += 1
                    break
                gate_count += 1
            i += 1

        if target_openings_idx is None:
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{gate_count + 1} gate boundaries scanned in {unsteady_file.name}"
            )

        # Determine the range of old data lines after Gate Openings=
        old_count = int(lines[target_openings_idx].split('=', 1)[1].strip())
        data_start = target_openings_idx + 1
        data_end = RasUnsteady._fixed_width_data_end(
            lines, data_start, old_count, stop_at_blank_line=True,
        )

        # Build new data lines: 8-char fixed-width fields, 10 per line
        new_data_lines = []
        for row_start in range(0, len(values), 10):
            chunk = values[row_start:row_start + 10]
            line_str = ''.join(
                RasUnsteady._format_general_fixed_width_value(v)
                for v in chunk
            ) + '\n'
            new_data_lines.append(line_str)

        # Replace the Gate Openings= header + data lines
        lines[target_openings_idx] = f'Gate Openings= {len(values)} \n'
        lines[data_start:data_end] = new_data_lines

        # Optional: update gate name
        if gate_name is not None and target_name_idx is not None:
            lines[target_name_idx] = f'Gate Name={gate_name}\n'

        # Optional: update interval
        if interval is not None and target_interval_idx is not None:
            lines[target_interval_idx] = f'Gate Time Interval={interval}\n'

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        logger.info(
            f"Set {len(values)} gate openings (boundary_index={boundary_index}) "
            f"in {unsteady_file.name}"
        )

    @staticmethod
    @log_call
    def get_groundwater_interflow(
        unsteady_number_or_path,
        boundary_index: int = 0,
        ras_object=None,
    ) -> dict:
        """Read groundwater interflow data from a boundary location block.

        Scans the unsteady flow file for ``Boundary Location=`` blocks that
        contain a ``Ground Water Interflow=`` key, and returns the interflow
        metadata plus time-series elevation values and Darcy parameters for
        the boundary at *boundary_index*.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"01"``) or direct file path.
        boundary_index : int, optional
            0-based index of the GW interflow boundary to read (default ``0``).
        ras_object : optional
            ``RasPrj`` instance for path resolution.

        Returns
        -------
        dict
            Keys:

            - ``interval`` (str): time interval, e.g. ``"1HOUR"``
            - ``count`` (int): number of elevation values
            - ``values`` (list[float]): groundwater elevation time series
            - ``darcy_k`` (float or None): hydraulic conductivity
            - ``darcy_k_per_day`` (float or None): conductivity per day
            - ``darcy_distance`` (float or None): Darcy flow distance
            - ``dss_path`` (str): DSS pathname (empty string if inline)
            - ``use_dss`` (bool): whether DSS link is active
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        gw_blocks: list[dict] = []
        i = 0
        while i < len(lines):
            if lines[i].startswith('Boundary Location='):
                i += 1
                interval = '1HOUR'
                while i < len(lines) and not lines[i].startswith('Boundary Location='):
                    if lines[i].startswith('Interval='):
                        interval = lines[i].split('=', 1)[1].strip()
                    if lines[i].startswith('Ground Water Interflow='):
                        count = int(lines[i].split('=', 1)[1].strip())
                        gw = {
                            'interval': interval,
                            'count': count,
                            'values': [],
                            'darcy_k': None,
                            'darcy_k_per_day': None,
                            'darcy_distance': None,
                            'dss_path': '',
                            'use_dss': False,
                        }
                        data_start = i + 1
                        i = RasUnsteady._fixed_width_data_end(
                            lines, data_start, count, stop_at_blank_line=False,
                        )
                        gw['values'] = RasUnsteady._read_fixed_width_values(
                            lines, data_start, i, count
                        )
                        while i < len(lines) and not lines[i].startswith('Boundary Location='):
                            line = lines[i]
                            if line.startswith('Ground Water Darcy K='):
                                gw['darcy_k'] = float(line.split('=', 1)[1].strip())
                            elif line.startswith('Ground Water Darcy K/day='):
                                gw['darcy_k_per_day'] = float(line.split('=', 1)[1].strip())
                            elif line.startswith('Ground Water Darcy Distance='):
                                gw['darcy_distance'] = float(line.split('=', 1)[1].strip())
                            elif line.startswith('DSS Path='):
                                gw['dss_path'] = line.split('=', 1)[1].strip()
                            elif line.startswith('Use DSS='):
                                gw['use_dss'] = line.split('=', 1)[1].strip().lower() == 'true'
                            i += 1
                        gw_blocks.append(gw)
                        continue
                    i += 1
            else:
                i += 1

        if boundary_index >= len(gw_blocks):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(gw_blocks)} GW interflow boundaries found in {unsteady_file.name}"
            )
        return gw_blocks[boundary_index]

    @staticmethod
    @log_call
    def set_groundwater_interflow(
        unsteady_number_or_path,
        values: list,
        boundary_index: int = 0,
        darcy_k: Optional[float] = None,
        darcy_k_per_day: Optional[float] = None,
        darcy_distance: Optional[float] = None,
        interval: Optional[str] = None,
        ras_object=None,
    ) -> None:
        """Write groundwater interflow elevation data to a boundary block.

        Replaces the inline elevation time series and optionally updates the
        three Darcy parameters for the GW interflow boundary at
        *boundary_index*.

        Parameters
        ----------
        unsteady_number_or_path : str or Path
            Unsteady flow number (e.g. ``"01"``) or direct file path.
        values : list[float]
            Groundwater elevation time series values.
        boundary_index : int, optional
            0-based index of the GW interflow boundary to write (default ``0``).
        darcy_k : float, optional
            Hydraulic conductivity. If ``None``, existing value is preserved.
        darcy_k_per_day : float, optional
            Conductivity per day. If ``None``, existing value is preserved.
        darcy_distance : float, optional
            Darcy flow distance. If ``None``, existing value is preserved.
        interval : str, optional
            Time interval (e.g. ``"1HOUR"``). If ``None``, preserved.
        ras_object : optional
            ``RasPrj`` instance for path resolution.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object=ras_object,
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        gw_hit = 0
        target_header_idx = None
        target_data_start = None
        target_data_end = None
        target_darcy_lines: dict[str, int] = {}
        target_interval_idx = None

        i = 0
        while i < len(lines):
            if lines[i].startswith('Boundary Location='):
                i += 1
                while i < len(lines) and not lines[i].startswith('Boundary Location='):
                    if lines[i].startswith('Interval='):
                        candidate_interval_idx = i
                    if lines[i].startswith('Ground Water Interflow='):
                        if gw_hit == boundary_index:
                            target_header_idx = i
                            target_interval_idx = candidate_interval_idx
                            count = int(lines[i].split('=', 1)[1].strip())
                            target_data_start = i + 1
                            j = RasUnsteady._fixed_width_data_end(
                                lines, target_data_start, count,
                                stop_at_blank_line=False,
                            )
                            target_data_end = j
                            while j < len(lines) and not lines[j].startswith('Boundary Location='):
                                line = lines[j]
                                if line.startswith('Ground Water Darcy K='):
                                    target_darcy_lines['k'] = j
                                elif line.startswith('Ground Water Darcy K/day='):
                                    target_darcy_lines['k_day'] = j
                                elif line.startswith('Ground Water Darcy Distance='):
                                    target_darcy_lines['dist'] = j
                                j += 1
                            break
                        gw_hit += 1
                        i += 1
                        continue
                    i += 1
                if target_header_idx is not None:
                    break
            else:
                i += 1

        if target_header_idx is None:
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{gw_hit} GW interflow boundaries found in {unsteady_file.name}"
            )

        lines[target_header_idx] = f'Ground Water Interflow= {len(values)} \n'

        new_data_lines: list[str] = []
        for row_start in range(0, len(values), 10):
            row_vals = values[row_start:row_start + 10]
            row_str = ''.join(
                RasUnsteady._format_legacy_integer_or_fixed(v, 2)
                for v in row_vals
            )
            new_data_lines.append(row_str + '\n')

        lines[target_data_start:target_data_end] = new_data_lines

        offset = len(new_data_lines) - (target_data_end - target_data_start)
        adjusted = {k: v + offset for k, v in target_darcy_lines.items()}
        if target_interval_idx is not None:
            target_interval_idx_adj = target_interval_idx  # before data, no offset

        if darcy_k is not None and 'k' in adjusted:
            lines[adjusted['k']] = f'Ground Water Darcy K={darcy_k}\n'
        if darcy_k_per_day is not None and 'k_day' in adjusted:
            lines[adjusted['k_day']] = f'Ground Water Darcy K/day={darcy_k_per_day}\n'
        if darcy_distance is not None and 'dist' in adjusted:
            lines[adjusted['dist']] = f'Ground Water Darcy Distance={darcy_distance}\n'
        if interval is not None and target_interval_idx is not None:
            lines[target_interval_idx_adj] = f'Interval={interval}\n'

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        logger.info(
            f"Set {len(values)} GW interflow values (boundary_index={boundary_index}) "
            f"in {unsteady_file.name}"
        )

    # ------------------------------------------------------------------
    # Navigation Dam
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_navigation_dam(
        unsteady_number_or_path,
        boundary_index: int = 0,
        ras_object=None,
    ) -> dict:
        """Read Navigation Dam BC data from a .u## file.

        Returns a dict with keys:
            params           – raw parameter string after 'Navigation Dam='
            sft_count        – number of SFT points
            sft_flow         – list of flow values (first row)
            sft_stage_open   – list of stage values with gates open (second row)
            sft_stage_closed – list of stage values with gates closed (third row)
            flow_monitor_rrr – raw string for Flow Monitor RRR line
            hinge_point_rrr  – raw string for Hinge Point RRR line
            cp_hinge_point   – raw string for CP Hinge Point values
            cp_min_pool      – raw string for CP Min Pool values
            cp_max_pool      – raw string for CP Max Pool values
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Find all Navigation Dam boundary blocks
        nav_indices = [
            i for i, line in enumerate(lines)
            if line.startswith('Navigation Dam=')
        ]
        if boundary_index >= len(nav_indices):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(nav_indices)} Navigation Dam boundaries found"
            )
        start = nav_indices[boundary_index]

        result = {
            'params': lines[start].split('=', 1)[1].strip(),
        }

        # Parse SFT table (immediately follows Navigation Dam= line)
        sft_line = lines[start + 1]
        if not sft_line.strip().startswith('Navigation Dam SFT='):
            raise ValueError(
                f"Expected 'Navigation Dam SFT=' at line {start + 2}, "
                f"got: {sft_line.strip()[:60]}"
            )
        sft_count = int(sft_line.split('=')[1].strip())
        result['sft_count'] = sft_count

        # Read 3 rows of fixed-width data: flow, stage-open, stage-closed
        # Each row spans ceil(sft_count / 10) lines of 8-char fields
        num_data_lines = (sft_count + 9) // 10
        pos = start + 2
        rows = []
        for _ in range(3):
            vals = []
            for dl in range(num_data_lines):
                raw = lines[pos + dl]
                for j in range(0, len(raw.rstrip('\n')), 8):
                    chunk = raw[j:j+8].strip()
                    if chunk:
                        vals.append(float(chunk))
            rows.append(vals[:sft_count])
            pos += num_data_lines

        result['sft_flow'] = rows[0]
        result['sft_stage_open'] = rows[1]
        result['sft_stage_closed'] = rows[2]

        # Parse remaining Nav Dam fields until next Boundary Location or EOF
        result['flow_monitor_rrr'] = ''
        result['hinge_point_rrr'] = ''
        result['cp_hinge_point'] = ''
        result['cp_min_pool'] = ''
        result['cp_max_pool'] = ''

        for i in range(pos, min(pos + 20, len(lines))):
            line = lines[i]
            if line.startswith('Boundary Location='):
                break
            if line.startswith('Navigation Dam Flow Monitor RRR='):
                result['flow_monitor_rrr'] = line.split('=', 1)[1].strip()
            elif line.startswith('Navigation Dam Hinge Point RRR='):
                result['hinge_point_rrr'] = line.split('=', 1)[1].strip()
            elif line.startswith('Navigation Dam CP Hinge Point='):
                result['cp_hinge_point'] = line.split('=', 1)[1].strip()
            elif line.startswith('Navigation Dam CP Min Pool='):
                result['cp_min_pool'] = line.split('=', 1)[1].strip()
            elif line.startswith('Navigation Dam CP Max Pool='):
                result['cp_max_pool'] = line.split('=', 1)[1].strip()

        return result

    @staticmethod
    @log_call
    def set_navigation_dam(
        unsteady_number_or_path,
        boundary_index: int = 0,
        params: Optional[str] = None,
        sft_flow: Optional[list] = None,
        sft_stage_open: Optional[list] = None,
        sft_stage_closed: Optional[list] = None,
        flow_monitor_rrr: Optional[str] = None,
        hinge_point_rrr: Optional[str] = None,
        cp_hinge_point: Optional[str] = None,
        cp_min_pool: Optional[str] = None,
        cp_max_pool: Optional[str] = None,
        ras_object=None,
    ) -> None:
        """Write Navigation Dam BC data back to a .u## file.

        Only provided (non-None) parameters are updated; others are preserved.
        If SFT table rows are provided, all three (flow, stage_open, stage_closed)
        must be provided together with equal length.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        nav_indices = [
            i for i, line in enumerate(lines)
            if line.startswith('Navigation Dam=')
        ]
        if boundary_index >= len(nav_indices):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(nav_indices)} Navigation Dam boundaries found"
            )
        start = nav_indices[boundary_index]

        # Update params line
        if params is not None:
            lines[start] = f'Navigation Dam={params}\n'

        # Update SFT table
        if sft_flow is not None or sft_stage_open is not None or sft_stage_closed is not None:
            if not (sft_flow is not None and sft_stage_open is not None and sft_stage_closed is not None):
                raise ValueError("All three SFT rows must be provided together")
            if not (len(sft_flow) == len(sft_stage_open) == len(sft_stage_closed)):
                raise ValueError("All three SFT rows must have equal length")

            new_count = len(sft_flow)
            old_sft_line = lines[start + 1]
            old_count = int(old_sft_line.split('=')[1].strip())
            old_data_lines = (old_count + 9) // 10
            new_data_lines = (new_count + 9) // 10

            # Format data rows in 8-char fixed-width, 10 per line
            def fmt_row(vals):
                result_lines = []
                for i in range(0, len(vals), 10):
                    chunk = vals[i:i+10]
                    result_lines.append(
                        ''.join(
                            RasUnsteady._format_general_fixed_width_value(v)
                            for v in chunk
                        ) + '\n'
                    )
                return result_lines

            new_lines = [f'Navigation Dam SFT= {new_count} \n']
            new_lines.extend(fmt_row(sft_flow))
            new_lines.extend(fmt_row(sft_stage_open))
            new_lines.extend(fmt_row(sft_stage_closed))

            old_block_end = start + 1 + 1 + old_data_lines * 3  # SFT= line + 3 rows
            lines[start + 1:old_block_end] = new_lines

        # Update RRR and CP fields by scanning forward
        scan_start = start + 1
        for i in range(scan_start, min(scan_start + 40, len(lines))):
            line = lines[i]
            if line.startswith('Boundary Location=') and i > scan_start:
                break
            if flow_monitor_rrr is not None and line.startswith('Navigation Dam Flow Monitor RRR='):
                lines[i] = f'Navigation Dam Flow Monitor RRR={flow_monitor_rrr}\n'
            elif hinge_point_rrr is not None and line.startswith('Navigation Dam Hinge Point RRR='):
                lines[i] = f'Navigation Dam Hinge Point RRR={hinge_point_rrr}\n'
            elif cp_hinge_point is not None and line.startswith('Navigation Dam CP Hinge Point='):
                lines[i] = f'Navigation Dam CP Hinge Point={cp_hinge_point}\n'
            elif cp_min_pool is not None and line.startswith('Navigation Dam CP Min Pool='):
                lines[i] = f'Navigation Dam CP Min Pool={cp_min_pool}\n'
            elif cp_max_pool is not None and line.startswith('Navigation Dam CP Max Pool='):
                lines[i] = f'Navigation Dam CP Max Pool={cp_max_pool}\n'

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        logger.info(
            f"Set Navigation Dam data (boundary_index={boundary_index}) "
            f"in {unsteady_file.name}"
        )

    # ------------------------------------------------------------------
    # Rule Operations BC (raw text round-trip)
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_rules_bc(
        unsteady_number_or_path,
        boundary_index: int = 0,
        ras_object=None,
    ) -> dict:
        """Read Rule Operations BC as raw text from a .u## file.

        The Rules BC format is a complex scripting language; this method
        returns the raw lines for inspection or round-trip writing.

        Returns a dict with keys:
            rule_lines     – list of raw 'Rule Operation=...' and
                             'Rule Expression=...' lines (with newlines)
            gate_data      – list of raw 'Rule Gate Data=...' lines
            description    – text between BEGIN/END BOUNDARY DESCRIPTION if present
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Find Boundary Location blocks that contain Rule Operation lines
        # A Rules BC boundary has 'Rule Operation=' lines after the Boundary Location header
        rule_bc_starts = []
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                # Look ahead for Rule Operation= lines within this boundary block
                for j in range(i + 1, min(i + 50, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        break
                    if lines[j].startswith('Rule Operation='):
                        rule_bc_starts.append(i)
                        break

        if boundary_index >= len(rule_bc_starts):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(rule_bc_starts)} Rule Operation boundaries found"
            )
        bc_start = rule_bc_starts[boundary_index]

        # Find boundary block end
        bc_end = len(lines)
        for i in range(bc_start + 1, len(lines)):
            if lines[i].startswith('Boundary Location='):
                bc_end = i
                break

        # Extract description
        description = ''
        for i in range(bc_start, bc_end):
            if lines[i].strip() == 'BEGIN BOUNDARY DESCRIPTION:':
                desc_lines = []
                for j in range(i + 1, bc_end):
                    if lines[j].strip() == 'END BOUNDARY DESCRIPTION:':
                        break
                    desc_lines.append(lines[j].rstrip('\n'))
                description = '\n'.join(desc_lines)
                break

        # Extract Rule Operation and Rule Expression lines
        rule_lines = []
        gate_data = []
        for i in range(bc_start, bc_end):
            if lines[i].startswith('Rule Operation=') or lines[i].startswith('Rule Expression='):
                rule_lines.append(lines[i])
            elif lines[i].startswith('Rule Gate Data='):
                gate_data.append(lines[i])

        return {
            'rule_lines': rule_lines,
            'gate_data': gate_data,
            'description': description,
        }

    @staticmethod
    @log_call
    def set_rules_bc(
        unsteady_number_or_path,
        boundary_index: int = 0,
        rule_lines: Optional[list] = None,
        gate_data: Optional[list] = None,
        description: Optional[str] = None,
        ras_object=None,
    ) -> None:
        """Write Rule Operations BC data back to a .u## file.

        This replaces the Rule Operation/Expression lines and optionally
        the gate data and description within the specified boundary block.
        Only provided (non-None) parameters are updated.
        """
        unsteady_file = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path, ras_object
        )
        with open(unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Find Rules BC boundaries (same logic as get_rules_bc)
        rule_bc_starts = []
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                for j in range(i + 1, min(i + 50, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        break
                    if lines[j].startswith('Rule Operation='):
                        rule_bc_starts.append(i)
                        break

        if boundary_index >= len(rule_bc_starts):
            raise IndexError(
                f"boundary_index={boundary_index} but only "
                f"{len(rule_bc_starts)} Rule Operation boundaries found"
            )
        bc_start = rule_bc_starts[boundary_index]

        bc_end = len(lines)
        for i in range(bc_start + 1, len(lines)):
            if lines[i].startswith('Boundary Location='):
                bc_end = i
                break

        # Update description if provided
        if description is not None:
            desc_start = None
            desc_end = None
            for i in range(bc_start, bc_end):
                if lines[i].strip() == 'BEGIN BOUNDARY DESCRIPTION:':
                    desc_start = i + 1
                if lines[i].strip() == 'END BOUNDARY DESCRIPTION:':
                    desc_end = i
                    break
            if desc_start is not None and desc_end is not None:
                new_desc = [description + '\n'] if description else []
                old_len = desc_end - desc_start
                lines[desc_start:desc_end] = new_desc
                bc_end += len(new_desc) - old_len

        # Replace Rule Operation/Expression lines if provided
        if rule_lines is not None:
            # Find range of existing rule lines
            first_rule = None
            last_rule = None
            for i in range(bc_start, bc_end):
                if lines[i].startswith('Rule Operation=') or lines[i].startswith('Rule Expression='):
                    if first_rule is None:
                        first_rule = i
                    last_rule = i

            if first_rule is not None:
                # Ensure rule_lines have newlines
                new_rule_lines = [
                    l if l.endswith('\n') else l + '\n' for l in rule_lines
                ]
                old_len = last_rule - first_rule + 1
                lines[first_rule:last_rule + 1] = new_rule_lines
                bc_end += len(new_rule_lines) - old_len

        # Replace gate data if provided
        if gate_data is not None:
            # Find existing gate data lines
            gate_indices = [
                i for i in range(bc_start, bc_end)
                if lines[i].startswith('Rule Gate Data=')
            ]
            new_gate_lines = [
                l if l.endswith('\n') else l + '\n' for l in gate_data
            ]
            if gate_indices:
                first_gate = gate_indices[0]
                last_gate = gate_indices[-1]
                lines[first_gate:last_gate + 1] = new_gate_lines
            elif new_gate_lines:
                # Insert gate data before bc_end (after last rule line)
                insert_pos = bc_end
                for i in range(bc_end - 1, bc_start, -1):
                    if lines[i].startswith('Rule Operation=') or lines[i].startswith('Rule Expression='):
                        insert_pos = i + 1
                        break
                lines[insert_pos:insert_pos] = new_gate_lines

        _write_ras_text(
            unsteady_file, "".join(lines), encoding="utf-8", errors="replace"
        )

        logger.info(
            f"Set Rules BC data (boundary_index={boundary_index}) "
            f"in {unsteady_file.name}"
        )

    @staticmethod
    @log_call
    def update_restart_settings(unsteady_file: str, use_restart: bool, restart_filename: Optional[str] = None, ras_object: Optional[Any] = None) -> None:
        """
        Update the restart file settings in an unsteady flow file.

        Restart files in HEC-RAS allow simulations to continue from a previously saved state,
        which is useful for long simulations or when making downstream changes.
        This method controls restart-file usage only. To configure a plan to write restart
        files, use ``RasPlan.set_restart_output_settings()``.

        A run has one starting point: using a restart file switches ``Use Prior WS`` off.

        Parameters:
            unsteady_file (str): Path to the unsteady flow file or unsteady number
            use_restart (bool): Whether to use a restart file (True) or not (False)
            restart_filename (str, optional): Path to the restart file (.rst)
                                             Required if use_restart is True
            ras_object (optional): Custom RAS object to use instead of the global one

        Returns:
            None: The function modifies the file in-place and updates the ras object's unsteady dataframe

        Example:
            # Enable restart file for an unsteady flow
            unsteady_file = RasPlan.get_unsteady_path("03")
            RasUnsteady.update_restart_settings(
                unsteady_file, 
                use_restart=True, 
                restart_filename="model_restart.rst"
            )
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        if hasattr(ras_obj, "get_unsteady_entries"):
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            from .RasPlan import RasPlan
            resolved_path = RasPlan.get_unsteady_path(unsteady_file, ras_obj)
            if resolved_path:
                unsteady_path = Path(resolved_path)
        
        try:
            # surrogateescape gives bytes that aren't UTF-8 back unchanged.
            with open(unsteady_path, 'r', encoding='utf-8', errors='surrogateescape') as f:
                lines = f.readlines()
            logger.debug(f"Successfully read unsteady flow file: {unsteady_path}")
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise PermissionError(f"Permission denied when reading unsteady flow file: {unsteady_path}")

        if use_restart and not restart_filename:
            logger.error("Restart filename must be specified when enabling restart.")
            raise ValueError("Restart filename must be specified when enabling restart.")

        original_lines = list(lines)
        new_value = "-1" if use_restart else "0"
        use_restart_index = None
        program_version_index = None
        retained_lines = []

        for line, described in _mark_descriptions(lines, _FLOW_DESCRIPTIONS):
            if described:
                retained_lines.append(line)
                continue
            if use_restart:
                line = RasUnsteady._prior_ws_off(line)
            if line.startswith("Restart Filename="):
                continue
            if line.startswith("Program Version="):
                program_version_index = len(retained_lines)
            if line.startswith("Use Restart="):
                use_restart_index = len(retained_lines)
                old_value = line.strip().split("=", 1)[1]
                retained_lines.append(f"Use Restart={new_value}\n")
                logger.debug(f"Updated Use Restart from {old_value} to {new_value}")
            else:
                retained_lines.append(line)

        if use_restart_index is None:
            insert_index = program_version_index + 1 if program_version_index is not None else 0
            if insert_index and not retained_lines[insert_index - 1].endswith("\n"):
                retained_lines[insert_index - 1] += "\n"
            retained_lines.insert(insert_index, f"Use Restart={new_value}\n")
            use_restart_index = insert_index
            logger.debug(f"Inserted Use Restart={new_value} in {unsteady_path.name}")

        if use_restart:
            retained_lines.insert(use_restart_index + 1, f"Restart Filename={restart_filename}\n")
            logger.debug(f"Set Restart Filename: {restart_filename}")

        restart_label = restart_filename if use_restart else None

        if retained_lines != original_lines:
            try:
                _write_ras_text(
                    unsteady_path,
                    "".join(retained_lines),
                    encoding="utf-8",
                    errors="surrogateescape",
                )
                logger.debug(f"Successfully wrote modifications to unsteady flow file: {unsteady_path}")
            except PermissionError:
                logger.error(f"Permission denied when writing to unsteady flow file: {unsteady_path}")
                raise PermissionError(f"Permission denied when writing to unsteady flow file: {unsteady_path}")
            except IOError as e:
                logger.error(f"Error writing to unsteady flow file: {unsteady_path}. {str(e)}")
                raise IOError(f"Error writing to unsteady flow file: {unsteady_path}. {str(e)}")
            logger.info(
                f"Updated restart settings in {unsteady_path.name}: "
                f"use_restart={use_restart}, restart_filename={restart_label}"
            )
            logger.debug(f"Restart settings modification path: {unsteady_path}")
        else:
            logger.debug(
                f"Restart settings already current in {unsteady_path.name}: "
                f"use_restart={use_restart}, restart_filename={restart_label}"
            )
            logger.debug(f"Restart settings already current path: {unsteady_path}")

        if hasattr(ras_obj, "get_unsteady_entries"):
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

    @staticmethod
    @log_call
    def set_restart_settings(unsteady_file: str, use_restart: bool, restart_filename: Optional[str] = None, ras_object: Optional[Any] = None) -> None:
        """
        Set restart-file usage in an unsteady flow file.

        Alias for ``update_restart_settings()`` using setter-style naming. This
        method writes ``Use Restart`` and ``Restart Filename`` in the unsteady
        file. Restart output creation is configured separately on the plan file
        with ``RasPlan.set_restart_output_settings()``.
        """
        RasUnsteady.update_restart_settings(
            unsteady_file,
            use_restart=use_restart,
            restart_filename=restart_filename,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def stage_restart_file(
        unsteady_file: Union[str, Path],
        restart_file: Union[str, Path],
        ras_object: Optional[Any] = None,
    ) -> Path:
        """Copy a restart file beside an unsteady-flow file and enable its use.

        HEC-RAS reads the restart basename from the unsteady-flow file. A
        byte-identical file already in the project is reused. If a different
        file occupies that name, this method raises FileExistsError before
        changing the unsteady-flow settings.

        Args:
            unsteady_file: Unsteady-flow file path or unsteady number.
            restart_file: Path to an existing native .rst file.
            ras_object: Initialized project. Defaults to the global project.

        Returns:
            Absolute path to the project-local restart file.

        Raises:
            FileNotFoundError: The restart source is missing.
            ValueError: The flow file cannot be resolved or the restart is invalid.
            FileExistsError: A different restart file has the same project-local name.

        Plans that share the unsteady-flow file share this setting.
        """
        from shutil import copyfileobj

        from .RasUtils import RasUtils

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        flow = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_obj)

        source = Path(restart_file)
        name = source.name
        if (
            source.suffix.lower() != ".rst"
            or name != name.strip()
            or any(ord(char) < 32 for char in name)
        ):
            raise ValueError("Expected a .rst file with a valid restart filename")
        if not source.is_file():
            raise FileNotFoundError(f"Restart file not found: {source}")
        if source.stat().st_size == 0:
            raise ValueError(f"Restart file is empty: {source}")

        destination = RasUtils.safe_resolve(flow).with_name(name)
        if not destination.exists():
            temporary = None
            try:
                with source.open("rb") as incoming, tempfile.NamedTemporaryFile(
                    dir=destination.parent, delete=False
                ) as outgoing:
                    temporary = Path(outgoing.name)
                    copyfileobj(incoming, outgoing)
                try:
                    if os.name == "nt":
                        temporary.rename(destination)
                    else:
                        os.link(temporary, destination)
                except FileExistsError:
                    # A concurrent caller published this basename first.
                    pass
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

        if not source.samefile(destination):
            with source.open("rb") as incoming, destination.open("rb") as existing:
                chunks = iter(lambda: incoming.read(1024 * 1024), b"")
                if any(existing.read(len(chunk)) != chunk for chunk in chunks) or existing.read(1):
                    raise FileExistsError(f"A different restart file already exists: {destination}")

        RasUnsteady.set_restart_settings(
            flow, use_restart=True, restart_filename=destination.name, ras_object=ras_obj
        )
        return destination


    @staticmethod
    @log_call
    def get_restart_settings(unsteady_file: Union[str, Path], ras_object: Optional[Any] = None) -> Dict[str, Optional[Any]]:
        """
        Parse restart-file usage settings from an unsteady flow file.

        HEC-RAS stores restart-file usage in the unsteady-flow file using
        ``Use Restart`` and ``Restart Filename``. This is separate from plan
        restart output settings, which are stored as ``Write IC File`` keys.

        Args:
            unsteady_file: Path to an unsteady flow file or an unsteady number.
            ras_object: Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Optional[Any]]: Parsed usage settings and raw values.
        """
        ras_obj = ras_object or ras
        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            ras_obj.check_initialized()
            from .RasPlan import RasPlan
            resolved_path = RasPlan.get_unsteady_path(unsteady_file, ras_obj)
            if resolved_path:
                unsteady_path = Path(resolved_path)

        raw_values = {
            "Use Restart": None,
            "Restart Filename": None,
        }

        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as file:
                for line in _without_descriptions(file, _FLOW_DESCRIPTIONS):
                    if line.startswith("Use Restart="):
                        raw_values["Use Restart"] = line.split("=", 1)[1].strip()
                    elif line.startswith("Restart Filename=") and raw_values["Restart Filename"] is None:
                        raw_values["Restart Filename"] = line.split("=", 1)[1].strip()
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise PermissionError(f"Permission denied when reading unsteady flow file: {unsteady_path}")

        use_restart = None
        if raw_values["Use Restart"] is not None:
            use_restart = raw_values["Use Restart"].strip().lower() in {"-1", "1", "true"}

        return {
            "use_restart": use_restart,
            "restart_filename": raw_values["Restart Filename"],
            "raw": raw_values,
            "compatibility_note": (
                "HEC-RAS stores restart usage in unsteady-flow files as Use Restart "
                "and Restart Filename. Restart output/save settings are plan-file "
                "Write IC File keys in HEC-RAS 5.x through 7.0."
            ),
        }

    @staticmethod
    @log_call
    def get_initial_flow_method(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        Determine which Initial Conditions method is active in an unsteady flow file.

        HEC-RAS uses implicit state to select the IC method:
        - ``Use Restart= -1`` or ``1`` → Restart File mode, also when ``Use Prior WS`` is on
        - ``Use Prior WS=-1`` or ``1`` → Prior Water Surface mode. HEC-RAS ignores
          ``Prior WS Filename=`` without this switch, even when the file is missing.
        - neither, with ``Initial Flow Loc=`` lines → Enter Initial Flow Distribution
        - neither, without IC lines → no IC configured (HEC-RAS uses zero flow)

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number.
        ras_object : optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            Keys:
            - ``method`` (str): ``'restart_file'``, ``'prior_ws'``,
              ``'initial_flow_distribution'``, or ``'none'``
            - ``use_restart`` (bool): Parsed ``Use Restart`` flag
            - ``use_prior_ws`` (bool): Parsed ``Use Prior WS`` flag
            - ``restart_filename`` (str or None): Restart filename when method is restart_file
            - ``prior_ws_filename`` (str or None): Result file when method is prior_ws
            - ``prior_ws_profile`` (str or None): Profile name when method is prior_ws
            - ``ic_count`` (int): Number of ``Initial Flow Loc`` / ``Initial Storage Elev`` /
              ``Initial RRR Elev`` lines present
            - ``raw_use_restart`` (str or None): Raw value from file
        """
        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            ras_obj = ras_object or ras
            ras_obj.check_initialized()
            from .RasPlan import RasPlan
            resolved_path = RasPlan.get_unsteady_path(unsteady_file, ras_obj)
            if resolved_path:
                unsteady_path = Path(resolved_path)

        raw_use_restart = None
        use_prior_ws = False
        restart_filename = None
        prior_ws_filename = None
        prior_ws_profile = None
        ic_count = 0

        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as f:
                for line in _without_descriptions(f, _FLOW_DESCRIPTIONS):
                    if line.startswith("Use Restart="):
                        raw_use_restart = line.split("=", 1)[1].strip()
                    elif line.startswith("Restart Filename=") and restart_filename is None:
                        restart_filename = line.split("=", 1)[1].strip()
                    elif line.startswith("Use Prior WS="):
                        use_prior_ws = line.split("=", 1)[1].strip().lower() in {"-1", "1", "true"}
                    elif line.startswith("Prior WS Filename="):
                        prior_ws_filename = line.split("=", 1)[1].strip()
                    elif line.startswith("Prior WS Profile="):
                        prior_ws_profile = line.split("=", 1)[1].strip()
                    elif line.startswith("Initial Flow Loc="):
                        ic_count += 1
                    elif line.startswith("Initial Storage Elev="):
                        ic_count += 1
                    elif line.startswith("Initial RRR Elev="):
                        ic_count += 1
        except FileNotFoundError:
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        use_restart = False
        if raw_use_restart is not None:
            use_restart = raw_use_restart.lower() in {"-1", "1", "true"}

        if use_restart:
            method = "restart_file"
        elif use_prior_ws:
            method = "prior_ws"
        elif ic_count > 0:
            method = "initial_flow_distribution"
        else:
            method = "none"

        logger.info(
            f"IC method for {unsteady_path.name}: {method} "
            f"(Use Restart={raw_use_restart}, {ic_count} IC lines)"
        )

        return {
            "method": method,
            "use_restart": use_restart,
            "use_prior_ws": use_prior_ws,
            "restart_filename": restart_filename if use_restart else None,
            "prior_ws_filename": (prior_ws_filename or None) if method == "prior_ws" else None,
            "prior_ws_profile": (prior_ws_profile or None) if method == "prior_ws" else None,
            "ic_count": ic_count,
            "raw_use_restart": raw_use_restart,
        }

    @staticmethod
    def _prior_ws_off(line: str) -> str:
        """Return a ``Use Prior WS`` line switched off; any other line as it is."""
        key, equals, value = line.partition("=")
        if key != "Use Prior WS" or not equals or value.strip() == "0":
            return line
        return "Use Prior WS=0" + line[len(line.rstrip("\r\n")):]

    @staticmethod
    @log_call
    def set_initial_flow_method(
        unsteady_file: Union[str, Path],
        method: str,
        restart_filename: Optional[str] = None,
        prior_ws_filename: Optional[Union[str, Path]] = None,
        prior_ws_profile: Optional[str] = None,
        ras_object: Optional[Any] = None
    ) -> None:
        """
        Set the Initial Conditions method selection in an unsteady flow file.

        Configures which IC approach HEC-RAS will use by writing the appropriate
        ``Use Restart`` and ``Use Prior WS`` values and optionally adding or
        removing associated lines.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number.
        method : str
            One of:
            - ``'restart_file'`` — enable restart mode (requires *restart_filename*)
            - ``'prior_ws'`` — start from a water surface in an earlier result
              (requires *prior_ws_filename* and *prior_ws_profile*)
            - ``'initial_flow_distribution'`` — disable restart; existing IC lines are kept
            - ``'none'`` — disable restart and remove all IC lines
        restart_filename : str, optional
            Required when *method* is ``'restart_file'``.
        prior_ws_filename : str or Path, optional
            Result file, relative to the project folder (e.g.
            ``'ProjectName.p01.hdf'``). Required when *method* is ``'prior_ws'``.
            HEC-RAS cannot start from the plan file itself, so
            ``'ProjectName.p01'`` is written as ``'ProjectName.p01.hdf'``.
        prior_ws_profile : str, optional
            Name of the profile or output time in that result, such as
            ``'02JAN1900 01:00:00'``. Required when *method* is ``'prior_ws'``:
            HEC-RAS does not run without it.
        ras_object : optional
            RAS project object. If None, uses the global ``ras`` object.

        Raises
        ------
        ValueError
            If *method* is unknown or required arguments are missing.
        """
        valid_methods = {"restart_file", "prior_ws", "initial_flow_distribution", "none"}
        if method not in valid_methods:
            raise ValueError(f"method must be one of {valid_methods}, got '{method}'")

        if method == "restart_file" and not restart_filename:
            raise ValueError("restart_filename is required when method is 'restart_file'")

        if method == "prior_ws":
            prior_ws_filename = os.fspath(prior_ws_filename or "").strip().strip('"').strip()
            if not prior_ws_filename:
                raise ValueError("prior_ws_filename is required when method is 'prior_ws'")
            prior_ws_profile = (prior_ws_profile or "").strip()
            if not prior_ws_profile:
                raise ValueError(
                    "prior_ws_profile is required when method is 'prior_ws': "
                    "HEC-RAS stops with 'IC Prior WS Profile not specified.'"
                )
            if re.search(r"\.p\d{2,3}$", prior_ws_filename, re.IGNORECASE):
                prior_ws_filename += ".hdf"

        ras_obj = ras_object or ras
        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            ras_obj.check_initialized()
            from .RasPlan import RasPlan
            resolved_path = RasPlan.get_unsteady_path(unsteady_file, ras_obj)
            if resolved_path:
                unsteady_path = Path(resolved_path)

        try:
            # surrogateescape gives bytes that aren't UTF-8 back unchanged.
            with open(unsteady_path, 'r', encoding='utf-8', errors='surrogateescape') as f:
                lines = f.readlines()
        except FileNotFoundError:
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        new_value = "-1" if method == "restart_file" else "0"

        retained = []
        use_restart_idx = None
        program_version_idx = None

        for line, described in _mark_descriptions(lines, _FLOW_DESCRIPTIONS):
            if described:
                retained.append(line)
                continue
            if line.startswith("Restart Filename="):
                continue
            if line.startswith("Prior WS Filename="):
                continue
            if line.startswith("Prior WS Profile="):
                continue
            if method == "prior_ws" and line.startswith("Use Prior WS="):
                continue
            line = RasUnsteady._prior_ws_off(line)
            if method == "none" and (
                line.startswith("Initial Flow Loc=")
                or line.startswith("Initial Storage Elev=")
                or line.startswith("Initial RRR Elev=")
            ):
                continue
            if line.startswith("Program Version="):
                program_version_idx = len(retained)
            if line.startswith("Use Restart="):
                use_restart_idx = len(retained)
                # Keep the file's own text when the value already matches.
                if line.split("=", 1)[1].strip() == new_value:
                    retained.append(line)
                else:
                    retained.append(f"Use Restart={new_value}\n")
            else:
                retained.append(line)

        if use_restart_idx is None:
            insert_idx = (program_version_idx + 1) if program_version_idx is not None else 0
            if insert_idx and not retained[insert_idx - 1].endswith("\n"):
                retained[insert_idx - 1] += "\n"
            retained.insert(insert_idx, f"Use Restart={new_value}\n")
            use_restart_idx = insert_idx

        # A flag on an unterminated last line must not join the records added after it.
        if method in ("restart_file", "prior_ws") and not retained[use_restart_idx].endswith("\n"):
            retained[use_restart_idx] += "\n"

        if method == "restart_file":
            retained.insert(use_restart_idx + 1, f"Restart Filename={restart_filename}\n")
        elif method == "prior_ws":
            retained[use_restart_idx + 1:use_restart_idx + 1] = [
                "Use Prior WS=-1\n",
                f"Prior WS Filename={prior_ws_filename}\n",
                f"Prior WS Profile={prior_ws_profile}\n",
            ]

        _write_ras_text(
            unsteady_path, "".join(retained), encoding="utf-8", errors="surrogateescape"
        )

        logger.info(f"Set IC method to '{method}' in {unsteady_path.name}")

        if (
            getattr(ras_obj, "initialized", False)
            and hasattr(ras_obj, "get_unsteady_entries")
        ):
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

    @staticmethod
    @log_call
    def get_prior_ws_filename(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> Dict[str, Optional[str]]:
        """
        Read Prior WS Filename and Profile from an unsteady flow file.

        These lines can remain in the ``.u##`` file while the option is off.
        ``use_prior_ws`` tells whether HEC-RAS reads the file.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number.
        ras_object : optional
            RAS project object. If None, uses the global ``ras`` object.

        Returns
        -------
        dict
            Keys:
            - ``use_prior_ws`` (bool): Whether the option is on
            - ``prior_ws_filename`` (str or None): Result file reference
              (e.g. ``'ProjectName.p01.hdf'``)
            - ``prior_ws_profile`` (str or None): Profile name or output time in it
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            from .RasPlan import RasPlan
            resolved_path = RasPlan.get_unsteady_path(unsteady_file, ras_obj)
            if resolved_path:
                unsteady_path = Path(resolved_path)

        use_prior_ws = False
        prior_ws_filename = None
        prior_ws_profile = None

        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as f:
                for line in _without_descriptions(f, _FLOW_DESCRIPTIONS):
                    if line.startswith("Use Prior WS="):
                        use_prior_ws = line.split("=", 1)[1].strip().lower() in {"-1", "1", "true"}
                    elif line.startswith("Prior WS Filename="):
                        prior_ws_filename = line.split("=", 1)[1].strip()
                    elif line.startswith("Prior WS Profile="):
                        prior_ws_profile = line.split("=", 1)[1].strip()
        except FileNotFoundError:
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        return {
            "use_prior_ws": use_prior_ws,
            "prior_ws_filename": prior_ws_filename or None,
            "prior_ws_profile": prior_ws_profile or None,
        }

    @staticmethod
    @log_call
    def set_prior_ws_filename(
        unsteady_file: Union[str, Path],
        prior_ws_filename: Union[str, Path],
        prior_ws_profile: Optional[str] = None,
        ras_object: Optional[Any] = None
    ) -> None:
        """
        Write Prior WS Filename and Profile to an unsteady flow file.

        Convenience wrapper around ``set_initial_flow_method(method='prior_ws')``.
        Sets the IC method to prior water surface and writes the result file
        and the profile in it.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number.
        prior_ws_filename : str or Path
            Result file to start from (e.g. ``'ProjectName.p01.hdf'``).
        prior_ws_profile : str
            Profile name or output time in that result (e.g.
            ``'02JAN1900 01:00:00'``). HEC-RAS does not run without it.
        ras_object : optional
            RAS project object. If None, uses the global ``ras`` object.
        """
        RasUnsteady.set_initial_flow_method(
            unsteady_file,
            method="prior_ws",
            prior_ws_filename=prior_ws_filename,
            prior_ws_profile=prior_ws_profile,
            ras_object=ras_object,
        )

    @staticmethod
    def _empty_to_none(value: Optional[str]) -> Optional[str]:
        """Return stripped text, or None for missing/blank values."""
        if value is None:
            return None
        value = value.strip()
        return value if value else None

    @staticmethod
    def _parse_optional_float(value: Optional[str]) -> Optional[float]:
        """Parse a RAS text value as float when present."""
        value = RasUnsteady._empty_to_none(value)
        if value is None:
            return None
        try:
            return float(value)
        except ValueError:
            logger.debug("Could not parse meteorology numeric value: %s", value)
            return None

    @staticmethod
    @log_call
    def get_met_precipitation_config(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> Dict[str, Optional[Any]]:
        """
        Parse meteorologic precipitation configuration from a .u## file.

        HEC-RAS persists inactive precipitation settings in ``Met BC`` lines.
        This reader returns the active configuration implied by the top-level
        ``Precipitation Mode`` switch and ``Met BC=Precipitation|Mode`` value,
        plus the raw ``Met BC`` key-value pairs and any sidecar HDF attributes
        when ``<unsteady_file>.hdf`` exists.

        Args:
            unsteady_file: Path to a .u## file or an unsteady flow number.
            ras_object: Optional RAS project object used when resolving a flow number.

        Returns:
            Dict with normalized precipitation keys, ``raw`` dict of all
            ``Met BC=Precipitation|`` values, and ``hdf_attributes`` from the
            sidecar HDF (empty dict if no sidecar exists).
        """
        unsteady_path = Path(unsteady_file)
        if not unsteady_path.is_file():
            unsteady_path = RasUnsteady._resolve_unsteady_file_path(
                unsteady_file,
                ras_object=ras_object,
            )

        config: Dict[str, Optional[Any]] = {
            "enabled": False,
            "precipitation_mode": "",
            "mode": None,
            "source": None,
            "dss_filename": None,
            "dss_pathname": None,
            "interpolation": None,
            "constant_value": None,
            "constant_units": None,
            "gdal_filename": None,
            "gdal_group": None,
            "gdal_folder": None,
            "gdal_filter": None,
            "point_interpolation": None,
            "raw": {},
            "hdf_attributes": {},
        }

        met_values: Dict[str, str] = {}
        precipitation_mode: Optional[str] = None

        try:
            with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as file:
                for line in file:
                    stripped = line.strip()
                    met_prefix = "Met BC=Precipitation|"
                    if stripped.startswith("Precipitation Mode="):
                        precipitation_mode = stripped.split("=", 1)[1].strip()
                    elif stripped.startswith(met_prefix):
                        met_entry = stripped[len(met_prefix):]
                        if "=" not in met_entry:
                            continue
                        met_key, value = met_entry.split("=", 1)
                        met_values[met_key] = value.strip()
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise PermissionError(f"Permission denied when reading unsteady flow file: {unsteady_path}")

        config["raw"] = dict(met_values)
        config["precipitation_mode"] = precipitation_mode or ""

        enabled = (precipitation_mode or "").strip().lower() == "enable"
        config["enabled"] = enabled
        if not enabled:
            RasUnsteady._read_hdf_precip_attrs(config, unsteady_path)
            return config

        mode = RasUnsteady._empty_to_none(met_values.get("Mode"))
        if mode is not None and mode.lower() == "none":
            mode = None
        config["mode"] = mode

        if mode == "Constant":
            config["constant_value"] = RasUnsteady._parse_optional_float(
                met_values.get("Constant Value")
            )
            config["constant_units"] = RasUnsteady._empty_to_none(
                met_values.get("Constant Units")
            )
        elif mode == "Point":
            config["point_interpolation"] = RasUnsteady._empty_to_none(
                met_values.get("Point Interpolation")
            )
        elif mode == "Gridded":
            source = RasUnsteady._empty_to_none(met_values.get("Gridded Source"))
            config["source"] = source
            if "Gridded Interpolation" in met_values:
                config["interpolation"] = met_values["Gridded Interpolation"].strip()

            if source == "DSS":
                config["dss_filename"] = RasUnsteady._empty_to_none(
                    met_values.get("Gridded DSS Filename")
                )
                config["dss_pathname"] = RasUnsteady._empty_to_none(
                    met_values.get("Gridded DSS Pathname")
                )
            elif source == "GDAL Raster File(s)":
                config["gdal_filename"] = RasUnsteady._empty_to_none(
                    met_values.get("Gridded GDAL Filename")
                )
                config["gdal_group"] = (
                    RasUnsteady._empty_to_none(met_values.get("Gridded GDAL Group"))
                    or RasUnsteady._empty_to_none(met_values.get("Gridded GDAL Datasetname"))
                )
                config["gdal_folder"] = RasUnsteady._empty_to_none(
                    met_values.get("Gridded GDAL Folder")
                )
                config["gdal_filter"] = RasUnsteady._empty_to_none(
                    met_values.get("Gridded GDAL Filter")
                )

        RasUnsteady._read_hdf_precip_attrs(config, unsteady_path)
        return config

    @staticmethod
    def _read_hdf_precip_attrs(
        config: Dict[str, Any], unsteady_path: Path
    ) -> None:
        """Read precipitation attributes from the sidecar .u##.hdf into config."""
        hdf_path = Path(str(unsteady_path) + ".hdf")
        if not hdf_path.exists():
            return
        try:
            import h5py

            precip_path = "Event Conditions/Meteorology/Precipitation"
            with h5py.File(hdf_path, "r") as hdf_file:
                if precip_path in hdf_file:
                    config["hdf_attributes"] = {
                        key: RasUnsteady._decode_hdf_attr_value(value)
                        for key, value in read_attrs(hdf_file[precip_path]).items()
                    }
        except (OSError, KeyError, ValueError) as exc:
            logger.warning(
                f"Could not read precipitation attributes from {hdf_path.name}: {exc}"
            )

    @staticmethod
    def _detect_line_ending(lines: List[str]) -> str:
        """Return the consistent line ending used by a RAS text file."""
        detected_endings = set()
        for line in lines:
            if line.endswith("\r\n"):
                detected_endings.add("\r\n")
            elif line.endswith("\n"):
                detected_endings.add("\n")
            elif line.endswith("\r"):
                detected_endings.add("\r")

        if len(detected_endings) > 1:
            raise ValueError("Mixed newline conventions are not supported")
        if detected_endings:
            return detected_endings.pop()
        return "\n"

    @staticmethod
    def _atomic_write_lines(file_path: Path, lines: List[str], *, encoding: str = "utf-8") -> None:
        """
        Atomically replace a text file with the supplied lines.

        The temporary file is created in the target directory so ``os.replace``
        is an atomic same-volume replacement. Existing file permissions are
        preserved where the platform allows it.
        """
        target_path = Path(file_path)
        target_mode: Optional[int] = None
        target_visibility = 0
        try:
            target_stat = target_path.stat()
            target_mode = target_stat.st_mode & 0o777
            target_visibility = getattr(target_stat, "st_file_attributes", 0) & 0x6
        except OSError:
            target_mode = None

        temp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding=encoding,
                errors="strict",
                newline="",
                dir=target_path.parent,
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(_normalize_ras_newlines("".join(lines)))
                temp_file.flush()
                os.fsync(temp_file.fileno())

            if target_mode is not None:
                try:
                    os.chmod(temp_path, target_mode)
                except OSError:
                    logger.debug("Could not preserve mode for %s", target_path)

            if os.name == "nt":
                # SMB can mark dot-prefixed temporary files Hidden. Preserve
                # the destination's Hidden/System bits before replacement:
                # VB6 Dir() otherwise reports an existing unsteady file missing.
                import ctypes
                from ctypes import wintypes
                attributes = getattr(temp_path.stat(), "st_file_attributes", 0)
                attributes = (attributes & ~0x6) | target_visibility
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                setter = kernel32.SetFileAttributesW
                setter.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
                setter.restype = wintypes.BOOL
                if not setter(str(temp_path), attributes or 0x80):
                    raise ctypes.WinError(ctypes.get_last_error())

            os.replace(temp_path, target_path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass

    @staticmethod
    def _complete_gridded_meteorology_block(
        lines: List[str],
    ) -> Tuple[List[str], Tuple[str, ...]]:
        """Complete and order the HEC-RAS meteorology text block.

        HEC-RAS 7.0 can exit successfully after ``Error processing event
        conditions`` when gridded or constant precipitation is enabled but
        one of the baseline evapotranspiration, air-density, or air-pressure
        ``Mode`` records is absent.  RAS-authored gridded and constant files
        make those modes explicit.  Existing nonblank choices remain authoritative; only
        absent or blank records receive the RAS defaults.

        HEC-RAS also expects every ``Met BC=`` record to remain contiguous and
        to follow the top-level meteorology headers (through ``Wave Mode=``
        when present).  Preserve the relative order of all existing ``Met
        BC=`` records while restoring that block position.

        Returns
        -------
        tuple
            Updated lines and the variables whose missing/blank modes were
            completed.
        """
        newline = RasUnsteady._detect_line_ending(lines)
        had_terminal_newline = bool(
            lines and lines[-1].endswith(("\r\n", "\n", "\r"))
        )
        completed: List[str] = []

        for met_type, default_mode in RasUnsteady._GRIDDED_REQUIRED_MET_MODES:
            prefix = f"Met BC={met_type}|Mode="
            mode_index = next(
                (i for i, line in enumerate(lines) if line.startswith(prefix)),
                None,
            )
            if mode_index is not None:
                existing_mode = lines[mode_index][len(prefix):].strip()
                if existing_mode:
                    continue
                lines[mode_index] = f"{prefix}{default_mode}{newline}"
                completed.append(met_type)
                continue

            family_prefix = f"Met BC={met_type}|"
            family_index = next(
                (i for i, line in enumerate(lines) if line.startswith(family_prefix)),
                None,
            )
            if family_index is None:
                family_index = 1 + max(
                    (
                        i
                        for i, line in enumerate(lines)
                        if line.startswith("Met BC=")
                    ),
                    default=-1,
                )
            lines.insert(family_index, f"{prefix}{default_mode}{newline}")
            completed.append(met_type)

        met_bc_lines = [line for line in lines if line.startswith("Met BC=")]
        non_met_lines = [line for line in lines if not line.startswith("Met BC=")]
        header_index = max(
            (
                i
                for i, line in enumerate(non_met_lines)
                if line.startswith(RasUnsteady._MET_HEADER_PREFIXES)
            ),
            default=-1,
        )
        if header_index >= 0:
            insert_index = header_index + 1
        else:
            insert_index = RasUnsteady._get_default_met_insert_index(non_met_lines)

        ordered_lines = (
            non_met_lines[:insert_index]
            + met_bc_lines
            + non_met_lines[insert_index:]
        )

        # Moving a record that carried the terminal-newline state must not
        # transfer that state into the middle of the file. Rebuild only record
        # separators, preserving every record's content verbatim.
        records = [line.rstrip("\r\n") for line in ordered_lines]
        return (
            [
                record + newline
                if index < len(records) - 1 or had_terminal_newline
                else record
                for index, record in enumerate(records)
            ],
            tuple(completed),
        )

    @staticmethod
    def _replace_met_precipitation_keys(
        unsteady_path: Path,
        desired_entries: List[Tuple[str, str]],
    ) -> None:
        """
        Replace managed precipitation keys as a single block.

        ``Met BC=Precipitation|Expanded View`` and any future unrecognized
        precipitation keys are preserved. Known mode/source keys are removed
        before inserting the requested state so transitions cannot leave stale
        Constant, Point, DSS, GDAL Group, or legacy GDAL Datasetname values.
        """
        with open(
            unsteady_path,
            "r",
            encoding="utf-8",
            errors="replace",
            newline="",
        ) as file:
            lines = file.readlines()

        updated_lines, completed_modes = RasUnsteady._updated_met_precipitation_lines(
            lines, desired_entries
        )
        RasUnsteady._atomic_write_lines(unsteady_path, updated_lines)
        if completed_modes:
            logger.info(
                "Completed required meteorology modes in %s: %s",
                unsteady_path.name,
                ", ".join(completed_modes),
            )

    @staticmethod
    def _updated_met_precipitation_lines(
        lines: list[str],
        desired_entries: list[tuple[str, str]],
    ) -> tuple[list[str], tuple[str, ...]]:
        """Build the precipitation replacement without writing an input file."""
        newline = RasUnsteady._detect_line_ending(lines)
        had_terminal_newline = bool(lines and lines[-1].endswith(("\r\n", "\n", "\r")))
        desired_lines = [f"{key}={value}{newline}" for key, value in desired_entries]

        insert_index: Optional[int] = None
        for i, line in enumerate(lines):
            if line.startswith(RasUnsteady._MET_PRECIP_ANCHOR_PREFIXES):
                insert_index = i
                break
        if insert_index is None:
            insert_index = RasUnsteady._get_default_met_insert_index(lines)

        filtered_lines: List[str] = []
        removed_before_insert = 0
        managed_prefixes = RasUnsteady._MET_PRECIP_MANAGED_PREFIXES + tuple(
            f"{key}=" for key, _value in desired_entries
        )
        for i, line in enumerate(lines):
            if line.startswith(managed_prefixes):
                if i < insert_index:
                    removed_before_insert += 1
                continue
            filtered_lines.append(line)

        insert_index = max(0, insert_index - removed_before_insert)
        if (
            insert_index == len(filtered_lines)
            and filtered_lines
            and not filtered_lines[-1].endswith(("\n", "\r"))
        ):
            filtered_lines[-1] = f"{filtered_lines[-1]}{newline}"
        if insert_index == len(filtered_lines) and not had_terminal_newline:
            desired_lines[-1] = desired_lines[-1][: -len(newline)]

        updated_lines = (
            filtered_lines[:insert_index]
            + desired_lines
            + filtered_lines[insert_index:]
        )
        completed_modes: Tuple[str, ...] = ()
        # Constant and Gridded precipitation share the HEC-RAS 7.0 event
        # conditions requirement: without explicit evapotranspiration,
        # air-density, and air-pressure modes, the plan stops with
        # "Error processing event conditions" and writes no results.
        if any(
            key == "Met BC=Precipitation|Mode"
            and str(value).strip().casefold() in {"constant", "gridded"}
            for key, value in desired_entries
        ):
            updated_lines, completed_modes = (
                RasUnsteady._complete_gridded_meteorology_block(updated_lines)
            )
        return updated_lines, completed_modes

    @staticmethod
    def _normalize_met_precipitation_mode(mode: Optional[str]) -> str:
        """Normalize public precipitation mode values to HEC-RAS text values."""
        mode_text = "None" if mode is None else str(mode).strip()
        valid_modes = {
            "constant": "Constant",
            "gridded": "Gridded",
            "point": "Point",
            "none": "None",
        }
        normalized = valid_modes.get(mode_text.lower())
        if normalized is None:
            raise ValueError(
                "mode must be one of 'Constant', 'Gridded', 'Point', or 'None'"
            )
        return normalized

    @staticmethod
    def _normalize_met_gridded_source(source: str) -> str:
        """Normalize gridded precipitation source names to HEC-RAS text values."""
        source_text = str(source or "").strip()
        valid_sources = {
            "dss": "DSS",
            "gdal": "GDAL Raster File(s)",
            "gdal raster file(s)": "GDAL Raster File(s)",
            "gdal raster files": "GDAL Raster File(s)",
        }
        normalized = valid_sources.get(source_text.lower())
        if normalized is None:
            raise ValueError("source must be 'DSS' or 'GDAL Raster File(s)'")
        return normalized

    @staticmethod
    def _format_optional_met_filename(
        filename: Optional[Union[str, Path]],
        unsteady_path: Path,
    ) -> str:
        """Normalize optional meteorology filenames to RAS-style text values."""
        if filename is None:
            return ""

        raw_filename = str(filename).strip()
        if not raw_filename:
            return ""

        file_path = Path(raw_filename)
        if file_path.is_absolute():
            try:
                relative_path = file_path.relative_to(unsteady_path.parent)
                return f".\\{relative_path}".replace("/", "\\")
            except ValueError:
                return str(file_path)

        normalized = raw_filename.replace("/", "\\")
        if normalized.startswith((".\\", "..\\", "\\")):
            return normalized
        return f".\\{normalized}"

    @staticmethod
    @log_call
    def set_met_precipitation_mode(
        unsteady_file: Union[str, Path],
        mode: Optional[str],
        *,
        source: Optional[str] = None,
        constant_value: float = 1.0,
        constant_units: str = "in/hr",
        dss_filename: Optional[Union[str, Path]] = None,
        dss_pathname: Optional[str] = None,
        gdal_filename: Optional[Union[str, Path]] = None,
        gdal_group: Optional[str] = None,
        gdal_folder: Optional[Union[str, Path]] = None,
        gdal_filter: Optional[str] = None,
        interpolation: str = "Bilinear",
        point_interpolation: str = "Thiessen Polygon",
        ras_object: Optional[Any] = None,
    ) -> None:
        """
        Atomically configure precipitation meteorology keys in a .u## file.

        The method rewrites the managed ``Precipitation Mode`` and
        ``Met BC=Precipitation|...`` state as a single block, removing stale
        mode/source keys from prior Constant, Point, DSS, GDAL, or legacy GDAL
        Datasetname states. Unrecognized precipitation keys such as
        ``Expanded View`` are preserved. Constant and Gridded modes also
        complete the required evapotranspiration, air-density, and
        air-pressure mode records without replacing explicit nonblank
        choices.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number.
        mode : {"Constant", "Gridded", "Point", "None"}
            Precipitation mode to write. ``None`` writes HEC-RAS mode ``None``.
        source : {"DSS", "GDAL Raster File(s)"}, optional
            Required for gridded mode unless it can be inferred from supplied
            DSS or GDAL fields.
        constant_value : float, default 1.0
            Constant precipitation rate written for Constant mode.
        constant_units : {"in/hr", "mm/hr"}, default "in/hr"
            Constant precipitation units.
        dss_filename, dss_pathname : optional
            Gridded DSS source fields.
        gdal_filename, gdal_group, gdal_folder, gdal_filter : optional
            Gridded GDAL source fields. Missing values are written as blank
            HEC-RAS keys so the GDAL state is complete from scratch.
        interpolation : {"Nearest", "Bilinear"}, default "Bilinear"
            Gridded interpolation method.
        point_interpolation : str, default "Thiessen Polygon"
            Point precipitation interpolation value.
        ras_object : optional
            Custom RAS object used to resolve an unsteady number.

        Returns
        -------
        None
            Modifies the .u## file in place via atomic replacement.
        """
        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_file,
            ras_object=ras_object,
        )
        mode_value = RasUnsteady._normalize_met_precipitation_mode(mode)

        desired_entries: List[Tuple[str, str]] = [
            ("Precipitation Mode", "Enable"),
            ("Met BC=Precipitation|Mode", mode_value),
        ]

        if mode_value == "Constant":
            if isinstance(constant_value, bool) or not isinstance(
                constant_value, numbers.Real
            ):
                raise ValueError(
                    f"constant_value must be a real number, got "
                    f"{type(constant_value).__name__}"
                )
            constant_value_float = float(constant_value)
            if not np.isfinite(constant_value_float):
                raise ValueError(
                    f"constant_value must be finite, got {constant_value!r}"
                )
            if constant_value_float < 0:
                raise ValueError(
                    f"constant_value must be >= 0, got {constant_value!r}"
                )
            if constant_units not in {"in/hr", "mm/hr"}:
                raise ValueError("constant_units must be either 'in/hr' or 'mm/hr'")

            desired_entries.extend([
                ("Met BC=Precipitation|Constant Value", f"{constant_value_float:g}"),
                ("Met BC=Precipitation|Constant Units", constant_units),
            ])

        elif mode_value == "Point":
            desired_entries.append(
                (
                    "Met BC=Precipitation|Point Interpolation",
                    str(point_interpolation or "").strip(),
                )
            )

        elif mode_value == "Gridded":
            source_value = source
            if source_value is None or not str(source_value).strip():
                if dss_filename is not None or dss_pathname is not None:
                    source_value = "DSS"
                elif any(
                    value is not None
                    for value in (
                        gdal_filename,
                        gdal_group,
                        gdal_folder,
                        gdal_filter,
                    )
                ):
                    source_value = "GDAL Raster File(s)"
                else:
                    raise ValueError(
                        "source is required when mode='Gridded' and no DSS/GDAL "
                        "fields are supplied"
                    )

            source_value = RasUnsteady._normalize_met_gridded_source(source_value)
            interpolation_value = RasUnsteady._normalize_gridded_interpolation(
                interpolation
            )
            if not interpolation_value:
                raise ValueError(
                    "interpolation must be 'Nearest' or 'Bilinear' when "
                    "mode='Gridded'"
                )

            desired_entries.extend([
                ("Met BC=Precipitation|Gridded Source", source_value),
                ("Met BC=Precipitation|Gridded Interpolation", interpolation_value),
            ])

            if source_value == "DSS":
                dss_filename_str = ""
                if dss_filename is not None and str(dss_filename).strip():
                    dss_filename_str = RasUnsteady._format_met_dss_filename(
                        dss_filename,
                        unsteady_path,
                    )
                desired_entries.extend([
                    ("Met BC=Precipitation|Gridded DSS Filename", dss_filename_str),
                    (
                        "Met BC=Precipitation|Gridded DSS Pathname",
                        str(dss_pathname or "").strip(),
                    ),
                ])
            else:
                desired_entries.extend([
                    (
                        "Met BC=Precipitation|Gridded GDAL Filename",
                        RasUnsteady._format_optional_met_filename(
                            gdal_filename,
                            unsteady_path,
                        ),
                    ),
                    (
                        "Met BC=Precipitation|Gridded GDAL Group",
                        str(gdal_group or "").strip(),
                    ),
                    (
                        "Met BC=Precipitation|Gridded GDAL Folder",
                        RasUnsteady._format_optional_met_filename(
                            gdal_folder,
                            unsteady_path,
                        ),
                    ),
                    (
                        "Met BC=Precipitation|Gridded GDAL Filter",
                        str(gdal_filter or "").strip(),
                    ),
                ])

        RasUnsteady._replace_met_precipitation_keys(unsteady_path, desired_entries)

        ras_obj = ras_object or ras
        if ras_obj is not None and hasattr(ras_obj, "get_unsteady_entries"):
            try:
                ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
            except Exception as exc:
                logger.debug(f"unsteady_df refresh skipped: {exc}")

        logger.info(
            "Configured precipitation mode in %s: mode=%s",
            unsteady_path.name,
            mode_value,
        )

    @staticmethod
    @log_call
    def disable_meteorology(
        unsteady_file: Union[str, Path],
        *,
        compiled_plan_hdf: Optional[Union[str, Path]] = None,
        remove_source_references: bool = False,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Disable inherited meteorological forcing in an unsteady-flow clone.

        HEC-RAS can retain meteorology state in the ``.u##.hdf`` sidecar even
        when the corresponding ``.u##`` text contains no active precipitation,
        wind, or evapotranspiration record.  A cloned breakout plan can then
        fail in-band while reading an enabled HDF variable whose ``Values``
        dataset is absent.  This method makes the disabled state explicit in
        the text file and unsteady sidecar, retaining inactive sidecar data by
        default. With ``remove_source_references=True``, it resets the owned
        sidecar meteorology group and removes text source/station records.  For
        an owned compiled ``*.tmp.hdf``, it removes the meteorology group to
        match HEC-RAS's canonical no-meteorology execution state.

        The optional ``compiled_plan_hdf`` is limited to a results-free
        ``*.tmp.hdf`` execution artifact.  Supplying it is useful when Phase-1
        Windows/Wine preprocessing has already assembled the plan and the
        caller must align that owned task-local artifact before native Linux
        execution.  Result ``*.hdf`` files are rejected.

        Text and HDF changes are validated in sibling staging directories
        before applying any edits. Application uses the original file objects
        to retain identity, ACLs, ownership, permissions and hard links. A
        failed application restores original bytes. Use exclusive access;
        exception rollback does not provide atomicity across a process crash.
        A crash or failed restoration leaves recovery bytes in the ``original``
        file under each sibling ``.<filename>.meteorology-*`` directory.
        A valid empty unsteady sidecar is initialized with disabled groups;
        a compiled target still requires an existing Event Conditions group.

        Parameters
        ----------
        unsteady_file : str or Path
            Unsteady-flow number or owned ``.u##`` path.
        compiled_plan_hdf : str or Path, optional
            Owned ``*.tmp.hdf`` whose ``/Event Conditions/Meteorology`` groups
            should also be disabled.  The file must already exist and contain
            ``/Event Conditions``.
        remove_source_references : bool, default False
            Remove meteorological source records and station metadata from the
            owned text and reset its sidecar meteorology to disabled groups.
            Boundary hydrographs, their DSS links, and infiltration are retained.
            Text uses the existing CRLF serialization. Legacy non-UTF-8 bytes
            are preserved with a reversible UTF-8 surrogateescape policy.
            Records split only on CRLF, CR or LF; Unicode separators, form
            feeds and vertical tabs remain part of the record content.
        ras_object : optional
            Project object used to resolve an unsteady-flow number.

        Returns
        -------
        dict
            Mutation evidence including the updated text keys, sidecar groups
            whose ``Enabled`` attribute was set to zero, and any compiled-plan
            meteorology groups removed. ``boundary_conditions_unchanged``
            compares boundary bytes with only CR/LF separators normalized;
            ``boundary_conditions_byte_identical`` also compares separators.
            ``removed_source_keys`` includes managed precipitation source
            keys removed from the original text in both modes.

        Raises
        ------
        ValueError
            The text is not an unsteady-flow file, contains unexpected NUL bytes, or an
            HDF target has an invalid event or meteorology structure.
        OSError
            Reading, staging or application fails. Applied changes are restored.
        RuntimeError
            Boundary content changes, an input changes during staging, or
            restoration fails. A restoration error identifies retained backups.
        """
        import hashlib

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_file,
            ras_object=ras_object,
        )
        sidecar_hdf = Path(str(unsteady_path) + ".hdf")
        if not isinstance(remove_source_references, bool):
            raise TypeError("remove_source_references must be a bool")
        text_before = unsteady_path.read_bytes()
        # Official legacy examples pad the fourth Boundary Location field with NULs.
        invalid_nul = any(
            b"\x00" in line
            and not (
                line.startswith(b"Boundary Location=")
                and len(line.split(b",")) >= 4
                and line.split(b",")[3] == b"\x00" * 8
                and b"\x00"
                not in b",".join(line.split(b",")[:3] + line.split(b",")[4:])
            )
            for line in _split_ras_records(text_before, keepends=False)
        )
        if invalid_nul or not text_before.startswith(b"Flow Title="):
            raise ValueError(
                "Invalid unsteady-flow text: expected Flow Title and no unexpected NUL bytes"
            )
        # surrogateescape round-trips legacy filename bytes without guessing an encoding.
        lines = _split_ras_records(
            text_before.decode("utf-8", errors="surrogateescape")
        )
        boundary_blocks_before = RasUnsteady._meteorology_boundary_bytes(text_before)
        removed_source_keys = []
        for line in lines:
            if line.startswith(RasUnsteady._MET_PRECIP_MANAGED_PREFIXES):
                parts = line.rstrip("\r\n").split("=", 2)
                key = "=".join(parts[:2]) if line.startswith("Met BC=") else parts[0]
                if key not in {"Precipitation Mode", "Met BC=Precipitation|Mode"}:
                    removed_source_keys.append(key)
        compiled_path: Optional[Path] = None
        if compiled_plan_hdf is not None:
            compiled_path = Path(compiled_plan_hdf)
            if not compiled_path.name.casefold().endswith(".tmp.hdf"):
                raise ValueError(
                    "compiled_plan_hdf must be an owned results-free '*.tmp.hdf' file"
                )
            if not compiled_path.is_file():
                raise FileNotFoundError(f"Compiled plan HDF not found: {compiled_path}")

        hdf_targets = [
            path
            for path in (sidecar_hdf, compiled_path)
            if path is not None and path.exists()
        ]
        lines, _ = RasUnsteady._updated_met_precipitation_lines(
            lines,
            [
                ("Precipitation Mode", "Disable"),
                ("Met BC=Precipitation|Mode", "None"),
            ],
        )
        # Keep the existing two-pass CRLF serialization and insertion order.
        lines = _split_ras_records(_normalize_ras_newlines("".join(lines)))
        newline = RasUnsteady._detect_line_ending(lines)
        had_terminal_newline = bool(lines and lines[-1].endswith(("\r\n", "\n", "\r")))
        if remove_source_references:
            retained = []
            for line in lines:
                key = line.rstrip("\r\n").split("=", 1)[0]
                is_met_source = line.startswith(
                    (
                        "Met Station",
                        "Meteorological Station=",
                        "Met Point Raster Parameters=",
                    )
                )
                if line.startswith("Met BC="):
                    key = "=".join(line.rstrip("\r\n").split("=", 2)[:2])
                    is_met_source = not key.endswith(("|Mode", "|Expanded View"))
                if is_met_source:
                    removed_source_keys.append(key)
                else:
                    retained.append(line)
            lines = retained
        managed_prefixes = (
            "Wind Mode=",
            "Met BC=Evapotranspiration|Mode=",
        )
        insert_index = next(
            (
                index
                for index, line in enumerate(lines)
                if line.startswith(managed_prefixes)
            ),
            None,
        )
        if insert_index is None:
            precip_indexes = [
                index
                for index, line in enumerate(lines)
                if line.startswith(("Precipitation Mode=", "Met BC=Precipitation|"))
            ]
            insert_index = (
                max(precip_indexes) + 1
                if precip_indexes
                else RasUnsteady._get_default_met_insert_index(lines)
            )

        filtered_lines: List[str] = []
        removed_before_insert = 0
        for index, line in enumerate(lines):
            if line.startswith(managed_prefixes):
                if index < insert_index:
                    removed_before_insert += 1
                continue
            filtered_lines.append(line)
        insert_index = max(0, insert_index - removed_before_insert)
        desired_lines = [
            f"Wind Mode=Disable{newline}",
            f"Met BC=Evapotranspiration|Mode=None{newline}",
        ]
        if (
            insert_index == len(filtered_lines)
            and filtered_lines
            and not filtered_lines[-1].endswith(("\n", "\r"))
        ):
            filtered_lines[-1] = f"{filtered_lines[-1]}{newline}"
        if insert_index == len(filtered_lines) and not had_terminal_newline:
            desired_lines[-1] = desired_lines[-1][: -len(newline)]
        text_after = _normalize_ras_newlines(
            "".join(
                filtered_lines[:insert_index]
                + desired_lines
                + filtered_lines[insert_index:]
            )
        ).encode("utf-8", errors="surrogateescape")
        boundary_blocks_after = RasUnsteady._meteorology_boundary_bytes(text_after)
        boundary_conditions_unchanged = (
            boundary_blocks_before == boundary_blocks_after
        )
        if not boundary_conditions_unchanged:
            raise RuntimeError(
                "Disabling meteorology changed boundary condition records"
            )
        hdf_evidence = RasUnsteady._apply_disabled_meteorology(
            unsteady_path,
            text_before,
            text_after,
            hdf_targets,
            compiled_path,
            remove_source_references,
        )

        ras_obj = ras_object or ras
        if ras_obj is not None and hasattr(ras_obj, "get_unsteady_entries"):
            try:
                ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
            except Exception as exc:
                logger.debug("unsteady_df refresh skipped: %s", exc)

        logger.info(
            "Disabled meteorology in %s and %d HDF artifact(s)",
            unsteady_path.name,
            len(hdf_evidence),
        )
        return {
            "unsteady_file": str(unsteady_path),
            "unsteady_sha256_before": hashlib.sha256(text_before).hexdigest(),
            "unsteady_sha256_after": hashlib.sha256(text_after).hexdigest(),
            "boundary_conditions_unchanged": boundary_conditions_unchanged,
            "boundary_comparison": "bytes_normalized_crlf",
            "boundary_conditions_byte_identical": (
                RasUnsteady._meteorology_boundary_bytes(text_before, normalize=False)
                == RasUnsteady._meteorology_boundary_bytes(text_after, normalize=False)
            ),
            "source_references_removed": remove_source_references,
            "removed_source_keys": sorted(set(removed_source_keys)),
            "text_state": {
                "precipitation_mode": "Disable",
                "precipitation_met_mode": "None",
                "wind_mode": "Disable",
                "evapotranspiration_mode": "None",
            },
            "hdf_targets": hdf_evidence,
        }

    @staticmethod
    def _meteorology_boundary_bytes(
        raw: bytes, *, normalize: bool = True
    ) -> list[bytes]:
        """Compare boundary bytes with only CR/LF record separators normalized."""
        records = _split_ras_records(raw)
        lines = [
            record.decode("utf-8", errors="surrogateescape") for record in records
        ]
        blocks = [
            b"".join(records[b["start_idx"] : b["end_idx"]])
            for b in RasUnsteady._find_boundary_blocks(lines)
        ]
        return (
            [_normalize_ras_newlines(block) for block in blocks]
            if normalize
            else blocks
        )

    @staticmethod
    def _apply_disabled_meteorology(
        unsteady_path: Path,
        text_before: bytes,
        text_after: bytes,
        hdf_targets: list[Path],
        compiled_path: Path | None,
        remove_source_references: bool,
    ) -> list[dict[str, Any]]:
        """Stage changes, then copy into the same file objects with exception rollback."""
        import shutil
        from contextlib import ExitStack

        import h5py

        from ._geometry_association import _protect_windows_backup_acl

        with ExitStack() as stack:
            staged = {}
            backups = {}
            identities = {}
            targets = [unsteady_path] + hdf_targets
            for path in targets:
                directory = Path(
                    tempfile.mkdtemp(
                        dir=path.parent,
                        prefix=f".{path.name}.meteorology-",
                    )
                )
                stack.callback(RasUnsteady._cleanup_meteorology_staging, directory)
                identities[path] = path.stat()
                backups[path] = directory / "original"
                staged[path] = directory / path.name
                for temporary in [backups[path], staged[path]]:
                    temporary.touch(mode=0o600)
                    if os.name == "nt":
                        _protect_windows_backup_acl(path, temporary)
                    shutil.copy2(path, temporary)
                    with temporary.open("r+b") as flushed_copy:
                        os.fsync(flushed_copy.fileno())
            if backups[unsteady_path].read_bytes() != text_before:
                raise RuntimeError("Unsteady-flow text changed before staging")
            with staged[unsteady_path].open("wb") as output:
                output.write(text_after)
                output.flush()
                os.fsync(output.fileno())
            hdf_evidence = []
            for hdf_path in hdf_targets:
                staged_path = staged[hdf_path]
                with h5py.File(staged_path, "r") as hdf_file:
                    if hdf_path == compiled_path and "Results" in hdf_file:
                        raise ValueError("compiled_plan_hdf must be results-free")
                    if "Event Conditions" not in hdf_file:
                        if hdf_path == compiled_path or len(hdf_file):
                            raise ValueError(
                                f"Meteorology target lacks /Event Conditions: {hdf_path.name}"
                            )
                    else:
                        if not isinstance(
                            hdf_file.get("Event Conditions", getlink=True),
                            h5py.HardLink,
                        ):
                            raise ValueError(
                                "/Event Conditions must be owned by the HDF target"
                            )
                        event = hdf_file["Event Conditions"]
                        if not isinstance(event, h5py.Group):
                            raise ValueError("/Event Conditions must be an HDF group")
                        if "Meteorology" in event:
                            if not isinstance(
                                event.get("Meteorology", getlink=True), h5py.HardLink
                            ):
                                raise ValueError(
                                    "Meteorology must be owned by the HDF target"
                                )
                            met = event["Meteorology"]
                            if not isinstance(met, h5py.Group):
                                raise ValueError(
                                    "/Event Conditions/Meteorology must be an HDF group"
                                )
                            if any(
                                name not in {"Attributes", "Meteorology Stations"}
                                and not isinstance(item, h5py.Group)
                                for name, item in met.items()
                            ):
                                raise ValueError(
                                    "Meteorology variables must be HDF groups"
                                )
                            if any(
                                not isinstance(
                                    met.get(name, getlink=True), h5py.HardLink
                                )
                                for name in met
                            ):
                                raise ValueError(
                                    "Meteorology variables must be owned by the HDF target"
                                )
                            for item in met.values():
                                if not isinstance(item, h5py.Group):
                                    continue
                                enabled = item.attrs.get("Enabled")
                                if enabled is not None:
                                    if np.asarray(enabled).ndim != 0:
                                        raise ValueError(
                                            "Meteorology Enabled must be scalar"
                                        )
                                    int(enabled)
                if compiled_path is not None and hdf_path == compiled_path:
                    with h5py.File(staged_path, "r+") as hdf_file:
                        met_path = "Event Conditions/Meteorology"
                        removed_groups = []
                        if met_path in hdf_file:
                            removed_groups = list(hdf_file[met_path].keys())
                            del hdf_file[met_path]
                        hdf_file.flush()
                    hdf_evidence.append(
                        {
                            "path": str(hdf_path),
                            "representation": "compiled_plan",
                            "meteorology_group_removed": bool(removed_groups),
                            "removed_groups": removed_groups,
                        }
                    )
                    continue

                disabled_groups = []
                with h5py.File(staged_path, "r+") as hdf_file:
                    if (
                        remove_source_references
                        and "Event Conditions/Meteorology" in hdf_file
                    ):
                        del hdf_file["Event Conditions/Meteorology"]
                    meteorology = hdf_file.require_group("Event Conditions/Meteorology")
                    meteorology.require_group("Precipitation")
                    meteorology.require_group("Evapotranspiration")
                    if remove_source_references:
                        meteorology.require_group("Wind Speed")
                    for variable_name, item in meteorology.items():
                        if not isinstance(item, h5py.Group):
                            continue
                        prior_value = item.attrs.get("Enabled")
                        item.attrs["Enabled"] = np.uint8(0)
                        disabled_groups.append(
                            {
                                "variable": variable_name,
                                "enabled_before": (
                                    int(prior_value)
                                    if prior_value is not None
                                    else None
                                ),
                                "enabled_after": int(item.attrs["Enabled"]),
                            }
                        )
                    hdf_file.flush()
                hdf_evidence.append(
                    {
                        "path": str(hdf_path),
                        "representation": "unsteady_sidecar",
                        "disabled_groups": disabled_groups,
                    }
                )

            # Detect replacement or concurrent edits before applying any staged file.
            for path in targets:
                before, current = identities[path], path.stat()
                if (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_mode,
                ) != (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                    current.st_mode,
                ):
                    raise RuntimeError(
                        f"Meteorology target changed during staging: {path.name}"
                    )
            # Keep identity, ACLs, owner and hard links, as in PR 500's HDF rollback.
            with ExitStack() as handle_stack:
                handles = {
                    path: handle_stack.enter_context(path.open("r+b"))
                    for path in targets
                }
                for path, handle in handles.items():
                    current = os.fstat(handle.fileno())
                    before = identities[path]
                    if (current.st_dev, current.st_ino) != (
                        before.st_dev,
                        before.st_ino,
                    ):
                        raise RuntimeError(
                            f"Meteorology target identity changed: {path.name}"
                        )
                applied = []
                try:
                    for path in targets:
                        applied.append(path)
                        RasUnsteady._copy_meteorology_file(staged[path], handles[path])
                        RasUnsteady._flush_meteorology_file(
                            handles[path], identities[path]
                        )
                    for path in targets:
                        if not RasUnsteady._meteorology_file_matches(
                            staged[path], handles[path]
                        ):
                            raise RuntimeError(
                                f"Meteorology output differs from staging: {path.name}"
                            )
                except BaseException:
                    restore_errors = []
                    for path in reversed(applied):
                        try:
                            RasUnsteady._copy_meteorology_file(
                                backups[path], handles[path]
                            )
                            RasUnsteady._flush_meteorology_file(
                                handles[path], identities[path]
                            )
                            os.utime(
                                path,
                                ns=(
                                    identities[path].st_atime_ns,
                                    identities[path].st_mtime_ns,
                                ),
                            )
                        except BaseException as exc:  # noqa: BLE001 - attempt every restoration
                            restore_errors.append(exc)
                    if restore_errors:
                        # Retain every original if the filesystem also refuses recovery.
                        stack.pop_all()
                        raise RuntimeError(
                            "Meteorology byte restoration failed; recovery backups: "
                            + ", ".join(str(path) for path in backups.values())
                        ) from restore_errors[0]
                    raise
        return hdf_evidence

    @staticmethod
    def _cleanup_meteorology_staging(directory: Path) -> None:
        """Report retained staging without turning cleanup into a mutation failure."""
        import shutil

        try:
            release_native_sessions(directory)
            shutil.rmtree(directory)
        except OSError as exc:
            logger.warning("Meteorology staging retained at %s: %s", directory, exc)

    @staticmethod
    def _meteorology_file_matches(source: Path, destination: Any) -> bool:
        """Verify applied bytes before accepting the complete operation."""
        destination.seek(0)
        with source.open("rb") as input_file:
            while True:
                expected = input_file.read(1024 * 1024)
                if destination.read(len(expected) or 1) != expected:
                    return False
                if not expected:
                    return True

    @staticmethod
    def _copy_meteorology_file(source: Path, destination: Any) -> None:
        """Copy staged or recovery bytes through an already-open original handle."""
        import shutil

        destination.seek(0)
        with source.open("rb") as input_file:
            shutil.copyfileobj(input_file, destination)
        destination.truncate()

    @staticmethod
    def _flush_meteorology_file(handle: Any, original_stat: os.stat_result) -> None:
        """Flush bytes and retain POSIX set-ID permissions after an in-place write."""
        import stat

        handle.flush()
        if os.name != "nt" and stat.S_IMODE(
            os.fstat(handle.fileno()).st_mode
        ) != stat.S_IMODE(original_stat.st_mode):
            os.fchmod(handle.fileno(), stat.S_IMODE(original_stat.st_mode))
        os.fsync(handle.fileno())

    @staticmethod
    @log_call
    def set_hydrograph_fixed_start_time(
        unsteady_number_or_path: Union[str, Path],
        use_fixed_start_time: bool,
        fixed_start_datetime: Optional[Union[str, Tuple[str, str], datetime, pd.Timestamp]] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Set fixed-start timing for inline hydrograph boundary conditions.

        HEC-RAS inline Flow/Stage/Lateral hydrographs are commonly stored as
        values relative to the simulation start. For warm-start continuation
        plans that begin after the original event start, the copied unsteady
        file needs ``Use Fixed Start Time`` enabled so the same hydrograph
        values remain aligned to the source-run clock.

        Args:
            unsteady_number_or_path: Unsteady flow number or path to a .u## file.
            use_fixed_start_time: Whether to enable fixed-start hydrograph timing.
            fixed_start_datetime: Fixed hydrograph start as a datetime,
                pandas Timestamp, ``(DDMMMYYYY, hhmm)`` pair, or
                ``"DDMMMYYYY,hhmm"`` string. Required when enabling fixed-start
                timing. Ignored when disabling.
            ras_object: Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Any]: Updated file path, target settings, and line counts.

        Raises:
            ValueError: If enabling without a fixed start date/time, or if the
                unsteady file does not contain ``Use Fixed Start Time`` lines.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if use_fixed_start_time:
            if fixed_start_datetime is None:
                raise ValueError(
                    "fixed_start_datetime is required when use_fixed_start_time=True"
                )
            fixed_start_value = RasUnsteady._format_fixed_start_datetime(
                fixed_start_datetime
            )
        else:
            fixed_start_value = ","

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_number_or_path,
            ras_object=ras_obj,
        )

        with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as file:
            lines = file.readlines()

        original_lines = list(lines)
        flag_value = "True" if use_fixed_start_time else "False"
        updated_lines = []
        updated_use_lines = 0
        updated_fixed_lines = 0
        inserted_fixed_lines = 0
        index = 0

        while index < len(lines):
            line = lines[index]
            if line.startswith("Use Fixed Start Time="):
                updated_lines.append(f"Use Fixed Start Time={flag_value}\n")
                updated_use_lines += 1
                next_index = index + 1
                if (
                    next_index < len(lines)
                    and lines[next_index].startswith("Fixed Start Date/Time=")
                ):
                    updated_lines.append(
                        f"Fixed Start Date/Time={fixed_start_value}\n"
                    )
                    updated_fixed_lines += 1
                    index += 2
                else:
                    updated_lines.append(
                        f"Fixed Start Date/Time={fixed_start_value}\n"
                    )
                    inserted_fixed_lines += 1
                    index += 1
                continue

            if line.startswith("Fixed Start Date/Time="):
                updated_lines.append(f"Fixed Start Date/Time={fixed_start_value}\n")
                updated_fixed_lines += 1
            else:
                updated_lines.append(line)
            index += 1

        if updated_use_lines == 0:
            raise ValueError(
                f"No 'Use Fixed Start Time=' lines found in {unsteady_path.name}"
            )

        if updated_lines != original_lines:
            _write_ras_text(unsteady_path, "".join(updated_lines), encoding="utf-8")

            if hasattr(ras_obj, "get_boundary_conditions"):
                try:
                    ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                except Exception as exc:
                    logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set hydrograph fixed start timing in %s: use_fixed_start_time=%s, "
            "fixed_start_datetime=%s, updated_use_lines=%d, "
            "updated_fixed_lines=%d, inserted_fixed_lines=%d",
            unsteady_path.name,
            use_fixed_start_time,
            fixed_start_value,
            updated_use_lines,
            updated_fixed_lines,
            inserted_fixed_lines,
        )

        return {
            "unsteady_file": str(unsteady_path),
            "use_fixed_start_time": use_fixed_start_time,
            "fixed_start_datetime": fixed_start_value,
            "updated_use_fixed_start_time_lines": updated_use_lines,
            "updated_fixed_start_datetime_lines": updated_fixed_lines,
            "inserted_fixed_start_datetime_lines": inserted_fixed_lines,
        }

    @staticmethod
    def _format_fixed_start_datetime(
        value: Union[str, Tuple[str, str], datetime, pd.Timestamp]
    ) -> str:
        """
        Format a HEC-RAS fixed hydrograph start date/time value.
        """
        if isinstance(value, pd.Timestamp):
            value = value.to_pydatetime()

        if isinstance(value, datetime):
            return f"{value.strftime('%d%b%Y').upper()},{value.strftime('%H%M')}"

        if isinstance(value, (tuple, list)) and len(value) == 2:
            date_part, time_part = value
            return f"{str(date_part).strip().upper()},{str(time_part).strip()}"

        if isinstance(value, str):
            raw = value.strip()
            parts = [part for part in re.split(r"[,\s]+", raw) if part]
            if len(parts) == 2:
                return f"{parts[0].upper()},{parts[1]}"

        raise ValueError(
            "fixed_start_datetime must be a datetime, pandas Timestamp, "
            "a (date, time) pair, or a 'DDMMMYYYY,hhmm' string"
        )

    @staticmethod
    @log_call
    def extract_boundary_and_tables(unsteady_file: str, ras_object: Optional[Any] = None) -> pd.DataFrame:
        """
        Extract boundary conditions and their associated tables from an unsteady flow file.

        Boundary conditions in HEC-RAS define time-varying inputs like flow hydrographs,
        stage hydrographs, gate operations, and lateral inflows. This function parses these
        conditions and their data tables from the unsteady flow file.

        Parameters:
            unsteady_file (str): Path to the unsteady flow file
            ras_object (optional): Custom RAS object to use instead of the global one

        Returns:
            pd.DataFrame: DataFrame containing boundary conditions with the following columns:
                - River Name, Reach Name, River Station: Location information
                - DSS File: Associated DSS file path if any
                - Tables: Dictionary containing DataFrames of table values. A
                  Rating Curve holds stage, flow, stage, flow, ... in one column

        Example:
            # Get the path to unsteady flow file "02"
            unsteady_file = RasPlan.get_unsteady_path("02")
            
            # Extract boundary conditions and tables
            boundaries_df = RasUnsteady.extract_boundary_and_tables(unsteady_file)
            print(f"Extracted {len(boundaries_df)} boundary conditions from the file.")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        
        unsteady_path = Path(unsteady_file)
        table_types = [
            'Flow Hydrograph=',
            'Gate Openings=',
            'Stage Hydrograph=',
            'Uniform Lateral Inflow=',
            'Lateral Inflow Hydrograph=',
            'Precipitation Hydrograph=',
            'Rating Curve='
        ]
        
        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
            logger.debug(f"Successfully read unsteady flow file: {unsteady_path}")
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise
        
        # Initialize variables
        boundary_data = []
        current_boundary = None
        current_tables = {}
        current_table = None
        current_table_name = None
        table_values = []
        
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            
            # Check for Boundary Location line
            if line.startswith("Boundary Location="):
                # Save previous boundary if it exists
                if current_boundary is not None:
                    if current_table and table_values:
                        # Process any remaining table
                        try:
                            df = pd.DataFrame({'Value': table_values})
                            current_tables[current_table_name] = df
                        except Exception as e:
                            logger.warning(f"Error processing table {current_table_name}: {e}")
                    current_boundary['Tables'] = current_tables
                    boundary_data.append(current_boundary)
                
                # Start new boundary
                current_boundary = {
                    'Boundary Location': line.split('=', 1)[1].strip(),
                    'DSS File': '',
                    'Tables': {}
                }
                current_tables = {}
                current_table = None
                table_values = []
                
            # Check for DSS File line
            elif line.startswith("DSS File=") and current_boundary is not None:
                current_boundary['DSS File'] = line.split('=', 1)[1].strip()
                
            # Check for table headers
            elif any(line.startswith(t) for t in table_types) and current_boundary is not None:
                # If we were processing a table, save it
                if current_table and table_values:
                    try:
                        df = pd.DataFrame({'Value': table_values})
                        current_tables[current_table_name] = df
                    except Exception as e:
                        logger.warning(f"Error processing previous table: {e}")
                
                # Start new table
                try:
                    current_table = line.split('=')
                    current_table_name = current_table[0].strip()
                    num_values = int(current_table[1])
                    if current_table_name == 'Rating Curve':
                        num_values *= 2  # The header counts (stage, flow) pairs
                    table_values = []
                    
                    # Read the table values
                    rows_needed = RasUnsteady._fixed_width_data_line_count(num_values)
                    for _ in range(rows_needed):
                        # A count above the data must not consume the next record
                        if i + 1 >= len(lines) or '=' in lines[i + 1]:
                            break
                        i += 1
                        row = lines[i].rstrip('\r\n')
                        # Parse fixed-width values (8 characters each)
                        j = 0
                        while j < len(row):
                            value_str = row[j:j+8].strip()
                            if value_str:
                                try:
                                    value = float(value_str)
                                    table_values.append(value)
                                except ValueError:
                                    # Try splitting merged values
                                    parts = re.findall(r'-?\d+\.?\d*', value_str)
                                    table_values.extend([float(p) for p in parts])
                            j += 8
                    table_values = table_values[:num_values]
                
                except (ValueError, IndexError) as e:
                    logger.error(f"Error processing table at line {i}: {e}")
                    current_table = None
                    
            i += 1
        
        # Add the last boundary if it exists
        if current_boundary is not None:
            if current_table and table_values:
                try:
                    df = pd.DataFrame({'Value': table_values})
                    current_tables[current_table_name] = df
                except Exception as e:
                    logger.warning(f"Error processing final table: {e}")
            current_boundary['Tables'] = current_tables
            boundary_data.append(current_boundary)
        
        # Create DataFrame
        boundaries_df = pd.DataFrame(boundary_data)
        if not boundaries_df.empty:
            # Split boundary location into components
            location_columns = ['River Name', 'Reach Name', 'River Station', 
                              'Downstream River Station', 'Storage Area Connection',
                              'Storage Area Name', 'Pump Station Name', 
                              'Blank 1', 'Blank 2']
            split_locations = boundaries_df['Boundary Location'].str.split(',', expand=True)
            # Ensure we have the right number of columns
            for i, col in enumerate(location_columns):
                if i < split_locations.shape[1]:
                    boundaries_df[col] = split_locations[i].str.strip()
                else:
                    boundaries_df[col] = ''
            boundaries_df = boundaries_df.drop(columns=['Boundary Location'])
        
        logger.info(f"Successfully extracted boundaries and tables from {unsteady_path.name}")
        logger.debug(f"Unsteady file path: {unsteady_path}")
        return boundaries_df

    @staticmethod
    @log_call
    def print_boundaries_and_tables(boundaries_df: pd.DataFrame) -> None:
        """
        Print boundary conditions and their associated tables in a formatted, readable way.

        This function is useful for quickly visualizing the complex nested structure of 
        boundary conditions extracted by extract_boundary_and_tables().

        Parameters:
            boundaries_df (pd.DataFrame): DataFrame containing boundary information and 
                                         nested tables data from extract_boundary_and_tables()

        Returns:
            None: Output is printed to console

        Example:
            # Extract boundary conditions and tables
            boundaries_df = RasUnsteady.extract_boundary_and_tables(unsteady_file)
            
            # Print in a formatted way
            print("Detailed boundary conditions and tables:")
            RasUnsteady.print_boundaries_and_tables(boundaries_df)
        """
        pd.set_option('display.max_columns', None)
        pd.set_option('display.max_rows', None)
        print("\nBoundaries and Tablesin boundaries_df:")
        for idx, row in boundaries_df.iterrows():
            print(f"\nBoundary {idx+1}:")
            print(f"River Name: {row['River Name']}")
            print(f"Reach Name: {row['Reach Name']}")
            print(f"River Station: {row['River Station']}")
            print(f"DSS File: {row['DSS File']}")
            
            if row['Tables']:
                print("\nTables for this boundary:")
                for table_name, table_df in row['Tables'].items():
                    print(f"\n{table_name}:")
                    print(table_df.to_string())
            print("-" * 80)





    @staticmethod
    def _detect_boundary_type(lines: List[str], start_idx: int, end_idx: int) -> str:
        """Return the first recognized boundary condition type in a block."""
        for line in lines[start_idx + 1:end_idx]:
            stripped = line.lstrip()
            for keyword, bc_type in RasUnsteady._BOUNDARY_TYPE_KEYWORDS:
                if stripped.startswith(keyword):
                    return bc_type
        return "Unknown"

    @staticmethod
    def _find_boundary_block_end(lines: List[str], start_idx: int, next_start_idx: Optional[int]) -> int:
        """
        Find the exclusive end of a ``Boundary Location=`` block.

        HEC-RAS writes project-level meteorology and non-Newtonian settings
        after the final boundary block in many .u## files. When there is no
        next boundary header, stop before those known global trailers so a
        forced deletion of the final boundary cannot erase project-level
        settings.
        """
        if next_start_idx is not None:
            return next_start_idx

        for i in range(start_idx + 1, len(lines)):
            if lines[i].startswith(RasUnsteady._GLOBAL_TRAILER_PREFIXES):
                return i
        return len(lines)

    @staticmethod
    def _find_boundary_blocks(lines: List[str]) -> List[Dict[str, Any]]:
        """Collect Boundary Location block metadata from an unsteady file."""
        starts = [
            i for i, line in enumerate(lines)
            if line.startswith("Boundary Location=")
        ]
        blocks: List[Dict[str, Any]] = []

        for boundary_index, start_idx in enumerate(starts):
            next_start = starts[boundary_index + 1] if boundary_index + 1 < len(starts) else None
            end_idx = RasUnsteady._find_boundary_block_end(lines, start_idx, next_start)
            loc_value = lines[start_idx][len("Boundary Location="):].rstrip("\r\n")
            parts = [part.strip() for part in loc_value.split(",")]
            blocks.append({
                "boundary_index": boundary_index,
                "start_idx": start_idx,
                "end_idx": end_idx,
                "location": loc_value,
                "parts": parts,
                "bc_type": RasUnsteady._detect_boundary_type(lines, start_idx, end_idx),
            })

        return blocks

    @staticmethod
    def _clean_boundary_selector(value: Optional[Any]) -> Optional[str]:
        """Normalize an optional exact boundary selector."""
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @staticmethod
    def _boundary_block_matches(
        block: Dict[str, Any],
        river: Optional[str],
        reach: Optional[str],
        station: Optional[str],
        area_2d: Optional[str],
        bc_line_name: Optional[str],
    ) -> bool:
        """Return whether one parsed block exactly matches supplied fields."""
        parts = list(block.get("parts", ()))
        if len(parts) < 8:
            parts.extend([""] * (8 - len(parts)))

        selectors = (
            (river, parts[0]),
            (reach, parts[1]),
            (station, parts[2]),
            (area_2d, parts[5]),
            (bc_line_name, parts[7]),
        )
        return all(
            selector is None or candidate == selector
            for selector, candidate in selectors
        )

    @staticmethod
    def _boundary_block_name(block: Dict[str, Any]) -> str:
        """Return a concise semantic identity for logs and errors."""
        parts = list(block.get("parts", ()))
        if len(parts) < 8:
            parts.extend([""] * (8 - len(parts)))

        if parts[5] or parts[7]:
            identity = f"2D {parts[5]!r}/{parts[7]!r}"
        elif any(parts[:3]):
            identity = f"1D {parts[0]!r}/{parts[1]!r}/{parts[2]!r}"
        else:
            identity = repr(block.get("location", ""))
        return f"index {block.get('boundary_index', '?')} ({identity})"

    @staticmethod
    @log_call
    def inspect_boundary_blocks(
        staged_project: "StageProjectResult",
        *,
        unsteady_number: str,
    ) -> pd.DataFrame:
        """Inventory exact boundary block identities in an owned staged project.

        The returned identities bind the staged file content and physical file
        identity. They are invalid after any change to the staged population.
        """
        from .RasBoundary import inspect_boundary_blocks

        return inspect_boundary_blocks(
            staged_project,
            unsteady_number=unsteady_number,
        )

    @staticmethod
    @log_call
    def delete_boundary(
        staged_project: "StageProjectResult",
        *,
        unsteady_number: str,
        boundary_id: str,
        expected_source_sha256: str,
        expected_block_sha256: str,
        expected_bc_type: str,
        expected_location_raw: str,
        dry_run: bool = True,
    ) -> "BoundaryMutationResult":
        """Preview or remove one exact boundary block from an owned stage.

        Selection evidence comes from :meth:`inspect_boundary_blocks`. Preview
        is the default and performs no write. Apply uses a verified splice with
        CRLF serialization and atomic replacement; direct paths, partial selectors, positional
        selectors, ``force``, and global-project fallback are not accepted.
        """
        from .RasBoundary import delete_boundary

        return delete_boundary(
            staged_project,
            unsteady_number=unsteady_number,
            boundary_id=boundary_id,
            expected_source_sha256=expected_source_sha256,
            expected_block_sha256=expected_block_sha256,
            expected_bc_type=expected_bc_type,
            expected_location_raw=expected_location_raw,
            dry_run=dry_run,
        )


# Additional functions from the AWS webinar where the code was developed
# Need to add examples

    @staticmethod
    @log_call
    def identify_tables(lines: List[str]) -> List[Tuple[str, int, int]]:
        """
        Identify the start and end line numbers of tables in an unsteady flow file.

        HEC-RAS unsteady flow files contain numeric tables in a fixed-width format.
        This function locates these tables within the file and provides their positions.

        Parameters:
            lines (List[str]): List of file lines (typically from file.readlines())

        Returns:
            List[Tuple[str, int, int]]: List of tuples where each tuple contains:
                - table_name (str): The type of table (e.g., 'Flow Hydrograph=')
                - start_line (int): Line number where the table data begins
                - end_line (int): Line number where the table data ends

        Example:
            # Read the unsteady flow file
            with open(new_unsteady_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()
                
            # Identify tables in the file
            tables = RasUnsteady.identify_tables(lines)
            print(f"Identified {len(tables)} tables in the unsteady flow file.")
        """
        table_types = [
            'Flow Hydrograph=',
            'Gate Openings=',
            'Stage Hydrograph=',
            'Uniform Lateral Inflow=',
            'Lateral Inflow Hydrograph=',
            'Precipitation Hydrograph=',
            'Rating Curve='
        ]
        tables = []
        current_table = None

        def finish_table(table_info, next_header_idx=None):
            table_name, start_line, record_count = table_info
            if table_name == 'Rating Curve=':
                record_count *= 2  # The header counts (stage, flow) pairs
            expected_end = start_line + RasUnsteady._fixed_width_data_line_count(record_count)
            # A count above the data must not reach past the file or the next record
            expected_end = min(expected_end, len(lines))
            if next_header_idx is not None:
                expected_end = min(expected_end, next_header_idx)
            for idx in range(start_line, expected_end):
                if '=' in lines[idx]:
                    return (table_name, start_line, idx)
            return (table_name, start_line, expected_end)

        for i, line in enumerate(lines):
            if any(table_type in line for table_type in table_types):
                if current_table:
                    tables.append(finish_table(current_table, i))
                table_name = line.strip().split('=')[0] + '='
                try:
                    num_values = int(line.strip().split('=')[1])
                    current_table = (table_name, i+1, num_values)
                except (ValueError, IndexError) as e:
                    logger.error(f"Error parsing table header at line {i}: {e}")
                    continue
        
        if current_table:
            tables.append(finish_table(current_table))
        
        logger.debug(f"Identified {len(tables)} tables in the file")
        return tables

    @staticmethod
    @log_call
    def parse_fixed_width_table(lines: List[str], start: int, end: int) -> pd.DataFrame:
        """
        Parse a fixed-width table from an unsteady flow file into a pandas DataFrame.

        HEC-RAS uses a fixed-width format (8 characters per value) for numeric tables.
        This function converts this format into a DataFrame for easier manipulation.

        Parameters:
            lines (List[str]): List of file lines (from file.readlines())
            start (int): Starting line number for table data
            end (int): Ending line number for table data

        Returns:
            pd.DataFrame: DataFrame with a single column 'Value' containing the parsed numeric values

        Example:
            # Identify tables in the file
            tables = RasUnsteady.identify_tables(lines)
            
            # Parse a specific table (e.g., first flow hydrograph)
            table_name, start_line, end_line = tables[0]
            table_df = RasUnsteady.parse_fixed_width_table(lines, start_line, end_line)
        """
        data = []
        for line in lines[start:end]:
            # Skip empty lines or lines that don't contain numeric data
            if not line.strip() or not any(c.isdigit() for c in line):
                continue
                
            # Split the line into 8-character columns and process each value
            values = []
            for i in range(0, len(line.rstrip()), 8):
                value_str = line[i:i+8].strip()
                if value_str:  # Only process non-empty strings
                    try:
                        # Handle special cases where numbers are run together
                        if len(value_str) > 8:
                            # Use regex to find all numbers in the string
                            parts = re.findall(r'-?\d+\.?\d*', value_str)
                            values.extend([float(p) for p in parts])
                        else:
                            values.append(float(value_str))
                    except ValueError:
                        # If conversion fails, try to extract any valid numbers from the string
                        parts = re.findall(r'-?\d+\.?\d*', value_str)
                        if parts:
                            values.extend([float(p) for p in parts])
                        else:
                            logger.debug(f"Skipping non-numeric value: {value_str}")
                            continue
            
            # Only add to data if we found valid numeric values
            if values:
                data.extend(values)
        
        if not data:
            logger.warning("No numeric data found in table section")
            return pd.DataFrame(columns=['Value'])
            
        return pd.DataFrame(data, columns=['Value'])
    
    @staticmethod
    @log_call
    def extract_tables(unsteady_file: str, ras_object: Optional[Any] = None) -> Dict[str, pd.DataFrame]:
        """
        Extract all tables from an unsteady flow file and return them as DataFrames.

        This function combines identify_tables() and parse_fixed_width_table() to extract
        all tables from an unsteady flow file in a single operation.

        Parameters:
            unsteady_file (str): Path to the unsteady flow file
            ras_object (optional): Custom RAS object to use instead of the global one

        Returns:
            Dict[str, pd.DataFrame]: Dictionary where:
                - Keys are table names (e.g., 'Flow Hydrograph='). When a file has
                  several tables of one type, only the last one is returned; use
                  extract_boundary_and_tables() to read them per boundary
                - Values are DataFrames with a 'Value' column containing numeric data.
                  'Rating Curve=' holds stage, flow, stage, flow, ... in that column

        Example:
            # Extract all tables from the unsteady flow file
            all_tables = RasUnsteady.extract_tables(new_unsteady_file)
            print(f"Extracted {len(all_tables)} tables from the file.")
            
            # Access a specific table
            flow_tables = [name for name in all_tables.keys() if 'Flow Hydrograph=' in name]
            if flow_tables:
                flow_df = all_tables[flow_tables[0]]
                print(f"Flow table has {len(flow_df)} values")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        
        unsteady_path = Path(unsteady_file)
        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
            logger.debug(f"Successfully read unsteady flow file: {unsteady_path}")
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise
        
        # Fix: Use RasUnsteady.identify_tables 
        tables = RasUnsteady.identify_tables(lines)
        extracted_tables = {}
        
        for table_name, start, end in tables:
            df = RasUnsteady.parse_fixed_width_table(lines, start, end)
            # Drop fields after the declared count; these two tables count pairs
            count = int(lines[start - 1].split('=')[1])
            if table_name in ('Rating Curve=', 'Observed Stage and Flow Hydrograph='):
                count *= 2
            extracted_tables[table_name] = df = df.head(count).copy()
            logger.debug(f"Extracted table '{table_name}' with {len(df)} values")
        
        return extracted_tables

    @staticmethod
    @log_call
    def write_table_to_file(unsteady_file: str, table_name: str, df: pd.DataFrame, 
                           start_line: int, ras_object: Optional[Any] = None) -> None:
        """
        Write an updated table back to an unsteady flow file in the required fixed-width format.

        This function takes a modified DataFrame and writes it back to the unsteady flow file,
        preserving the 8-character fixed-width format that HEC-RAS requires.

        Parameters:
            unsteady_file (str): Path to the unsteady flow file
            table_name (str): Name of the table to update (e.g., 'Flow Hydrograph=')
            df (pd.DataFrame): DataFrame containing the updated values with a 'Value' column
            start_line (int): Line number where the table data begins in the file
            ras_object (optional): Custom RAS object to use instead of the global one

        Returns:
            None: The function modifies the file in-place

        Example:
            # Identify tables in the unsteady flow file
            tables = RasUnsteady.identify_tables(lines)
            table_name, start_line, end_line = tables[0]
            
            # Parse and modify the table
            table_df = RasUnsteady.parse_fixed_width_table(lines, start_line, end_line)
            table_df['Value'] = table_df['Value'] * 0.75  # Scale values to 75%
            
            # Write modified table back to the file
            RasUnsteady.write_table_to_file(new_unsteady_file, table_name, table_df, start_line)
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        
        unsteady_path = Path(unsteady_file)
        try:
            with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
            logger.debug(f"Successfully read unsteady flow file: {unsteady_path}")
        except FileNotFoundError:
            logger.error(f"Unsteady flow file not found: {unsteady_path}")
            raise
        except PermissionError:
            logger.error(f"Permission denied when reading unsteady flow file: {unsteady_path}")
            raise
        
        # Format values into fixed-width strings
        formatted_values = []
        for i in range(0, len(df), 10):
            row = df['Value'].iloc[i:i+10]
            formatted_row = ''.join(
                RasUnsteady._format_fixed_width_value(value) for value in row
            )
            formatted_values.append(formatted_row + '\n')
        
        # Replace old table with new formatted values
        lines[start_line:start_line+len(formatted_values)] = formatted_values
        
        try:
            _write_ras_text(
                unsteady_path, "".join(lines), encoding="utf-8", errors="replace"
            )
            logger.info(f"Successfully updated table '{table_name}' in {unsteady_path}")
        except PermissionError:
            logger.error(f"Permission denied when writing to unsteady flow file: {unsteady_path}")
            raise
        except IOError as e:
            logger.error(f"Error writing to unsteady flow file: {unsteady_path}. {str(e)}")
            raise

    @staticmethod
    @log_call
    def ensure_2d_precipitation_boundary(
        unsteady_file: Union[str, Path],
        geometry_file: Union[str, Path],
        *,
        area_2d: str,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Ensure an inline area-wide precipitation boundary for a real 2D area.

        Creates a zero-depth, simulation-start boundary when absent. Follow
        with :meth:`set_precipitation_hyetograph` to author interval depths.
        Existing inline precipitation is preserved byte-for-byte. Traditional
        Storage Areas, DSS precipitation and conflicting area-wide boundaries
        are refused; perimeter BC lines remain separate.

        Args:
            unsteady_file: Unsteady-flow path or project-bound number.
            geometry_file: Geometry text path containing the exact 2D area.
            area_2d: Exact 2D Flow Area name, at most 16 characters.
            ras_object: Optional project used for path resolution and refresh.

        Returns:
            dict: Resolved paths, area name, whether a block was created, and
            whether the project's boundary inventory was refreshed.

        Raises:
            FileNotFoundError: The geometry file is unavailable.
            ValueError: The area, file header, encoding, or existing boundary
                is ambiguous or unsupported, or the unsteady file is unavailable.
                Validation precedes replacement.
        """
        from .geom import GeomStorage

        if not isinstance(area_2d, str) or not area_2d.strip():
            raise ValueError("area_2d must be a non-empty 2D Flow Area name")
        area_name = area_2d.strip()
        if len(area_name) > 16 or any(character in area_name for character in ",\r\n\x00"):
            raise ValueError("area_2d must fit the 16-character native field without delimiters")
        geometry_path = Path(geometry_file)
        areas = GeomStorage.get_storage_areas(geometry_path, exclude_2d=False)
        matches = areas.loc[areas["Name"] == area_name] if "Name" in areas else areas
        if len(matches) != 1 or not bool(matches.iloc[0]["Is2D"]):
            raise ValueError(f"Geometry must contain exactly one 2D Flow Area {area_name!r}")
        unsteady_path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object=ras_object)
        original = unsteady_path.read_bytes()
        if b"\x00" in original:
            raise ValueError("NUL-containing unsteady text is unsupported")
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                text = original.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        lines = text.splitlines(keepends=True)
        newline = RasUnsteady._detect_line_ending(lines)
        titles = [index for index, line in enumerate(lines) if line.startswith("Flow Title=")]
        nonempty = [index for index, line in enumerate(lines) if line.strip()]
        if len(titles) != 1 or not nonempty or titles[0] != nonempty[0]:
            raise ValueError("Unsteady-flow header must begin with exactly one Flow Title record")
        blocks = RasUnsteady._find_boundary_blocks(lines)
        header_indexes = [index for index, line in enumerate(lines)
                          if line.startswith(("Flow Title=", "Program Version=", "Use Restart="))]
        if blocks and max(header_indexes) >= blocks[0]["start_idx"]:
            raise ValueError("Unsteady-flow header records appear inside boundary data")
        candidates = []
        for block in blocks:
            parts = list(block["parts"]) + [""] * max(0, 9 - len(block["parts"]))
            if parts[5] == area_name and not parts[7]:
                if any(parts[index] for index in range(len(parts)) if index != 5):
                    raise ValueError(f"Conflicting area-wide location fields for {area_name!r}")
                candidates.append(block)
        from .RasUtils import RasUtils
        result = {
            "unsteady_file": str(RasUtils.safe_resolve(unsteady_path)),
            "geometry_file": str(RasUtils.safe_resolve(geometry_path)),
            "area_2d": area_name, "created": False,
            "boundaries_df_refreshed": False,
        }
        if candidates:
            if len(candidates) != 1:
                raise ValueError(f"Duplicate area-wide boundaries for {area_name!r}")
            block = candidates[0]
            body = lines[block["start_idx"]:block["end_idx"]]
            headers = [kind for line in body for prefix, kind in RasUnsteady._BOUNDARY_TYPE_KEYWORDS
                       if line.startswith(prefix)]
            dss_flags = [line.partition("=")[2].strip().casefold() for line in body
                         if line.partition("=")[0].strip().casefold() == "use dss"]
            if headers != ["Precipitation Hydrograph"] or dss_flags != ["false"]:
                raise ValueError(f"Existing area-wide boundary for {area_name!r} is not supported inline precipitation")
            intervals = [line.split("=", 1)[1].strip() for line in body if line.startswith("Interval=")]
            if len(intervals) != 1 or re.fullmatch(r"[1-9]\d*(?:MIN|HOUR)", intervals[0], re.IGNORECASE) is None:
                raise ValueError(f"Existing precipitation interval for {area_name!r} is unsupported")
            table_index = next(index for index in range(block["start_idx"], block["end_idx"])
                               if lines[index].startswith("Precipitation Hydrograph="))
            try:
                if not any(line.startswith("Interval=") for line in lines[block["start_idx"]:table_index]):
                    raise ValueError("Precipitation interval must precede its table")
                count = int(lines[table_index].split("=", 1)[1].strip())
                if not 1 <= count <= 10 * (block["end_idx"] - table_index - 1):
                    raise ValueError("Invalid precipitation table count")
                # The general legacy reader rescues numeric substrings. Here
                # malformed existing state must fail before authoring proceeds.
                values = []
                for line in lines[table_index + 1:block["end_idx"]]:
                    record = line.rstrip("\r\n")
                    if "=" in record:
                        break
                    if not record.strip():
                        continue
                    if len(record) > 80 or len(record) % 8:
                        raise ValueError("Precipitation rows require up to ten 8-character fields")
                    for start in range(0, len(record), 8):
                        field = record[start:start + 8].strip()
                        if len(values) >= count:
                            if field:
                                raise ValueError("Precipitation table has extra ordinates")
                        elif not field:
                            raise ValueError("Precipitation table has a blank value slot")
                        else:
                            values.append(float(field))
                values = np.asarray(values, dtype=float)
                if len(values) != count or not np.all(np.isfinite(values)) or np.any(values < 0):
                    raise ValueError("Invalid precipitation table values")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Existing precipitation table for {area_name!r} is malformed") from exc
            return result
        insert_at = blocks[0]["start_idx"] if blocks else max(header_indexes) + 1
        fields = ["" for _ in range(9)]
        widths = [16, 16, 8, 8, 16, 16, 16, 32, 32]
        fields[5] = area_name
        location = ",".join(f"{value:<{width}}" for value, width in zip(fields, widths))
        content = [f"Boundary Location={location}", "Interval=1HOUR",
                   "Precipitation Hydrograph= 2", "    0.00    0.00",
                   "DSS Path=", "Use DSS=False", "Use Fixed Start Time=False",
                   "Fixed Start Date/Time=,", "Is Critical Boundary=False", "Critical Boundary Flow="]
        if insert_at and not lines[insert_at - 1].endswith(("\r", "\n")):
            lines[insert_at - 1] += newline
        lines[insert_at:insert_at] = [line + newline for line in content]
        RasUnsteady._atomic_write_lines(unsteady_path, lines, encoding=encoding)
        result["created"] = True
        ras_obj = ras_object or ras
        if ras_obj is not None and hasattr(ras_obj, "get_boundary_conditions"):
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                result["boundaries_df_refreshed"] = True
            except Exception as exc:
                logger.debug("Boundary inventory refresh skipped: %s", exc)
        logger.info("Created zero-depth precipitation boundary for %s in %s", area_name, unsteady_path.name)
        return result

    @staticmethod
    @log_call
    def set_precipitation_hyetograph(
        unsteady_file: Union[str, Path],
        hyetograph_df: pd.DataFrame,
        boundary_name: Optional[str] = None,
        ras_object: Optional[Any] = None
    ) -> None:
        """
        Set precipitation hyetograph in an unsteady flow file from a DataFrame.

        This method writes hyetograph data directly to the "Precipitation Hydrograph="
        section in HEC-RAS unsteady flow files (.u##). It automatically detects the
        time interval from the DataFrame and formats values in HEC-RAS fixed-width format.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g., "01")
        hyetograph_df : pd.DataFrame
            DataFrame with columns:
            - 'hour': Regular interval-end hours from the existing boundary start.
              Start at one interval, or include a zero-depth row at hour zero.
            - 'incremental_depth': Depth over the preceding interval (inches for
              a US-customary model, mm for an SI model; no unit conversion).
            - 'cumulative_depth': Cumulative sum of incremental depths in the same units.
        boundary_name : str, optional
            Exact, case-insensitive area name in Boundary Location field 5.
            Named selection is verified for 2D Flow Areas; Storage Area layouts
            require separate native verification.
            A supplied name must identify exactly one precipitation boundary.
            If None, updates the first Precipitation Hydrograph found.
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        None
            The function modifies the file in-place.

        Raises
        ------
        ValueError
            If data, timing, fixed-width range or the target inline boundary is invalid,
            or the source file mixes newline conventions
        FileNotFoundError
            If unsteady flow file not found

        Example
        -------
        >>> from ras_commander import RasUnsteady, init_ras_project
        >>> from ras_commander.precip import StormGenerator
        >>>
        >>> # Generate hyetograph
        >>> ddf = StormGenerator.download_from_coordinates(29.76, -95.37)
        >>> hyeto = StormGenerator.generate_hyetograph(
        ...     ddf_data=ddf,
        ...     total_depth_inches=17.0,
        ...     duration_hours=24,
        ...     position_percent=50
        ... )
        >>>
        >>> # Write to unsteady file
        >>> RasUnsteady.set_precipitation_hyetograph("project.u01", hyeto)

        Notes
        -----
        **DataFrame Format**:
        - All methods in ras-commander.precip return DataFrames with the required columns
        - Atlas14Storm, FrequencyStorm, ScsTypeStorm (from hms-commander) also use this format

        **Interval Detection**:
        - Interval is calculated from `hour` column spacing (e.g., 1.0 → "1HOUR", 0.5 → "30MIN")
        - The unique Interval= line inside the selected boundary block is updated

        **Fixed-Width Format**:
        - Values formatted as 8-character fixed-width fields (two decimals,
          ``ValueError`` if a value cannot fit)
        - 10 incremental-depth values per line
        - Count includes a zero-depth ordinate at the existing boundary start.
        - A value at time t is the depth over the preceding interval.
        - Existing fixed-start/simulation-start selection is preserved; cover the
          required simulation window and append explicit dry intervals as needed.

        **Depth Conservation**:
        - Cumulative depths are rounded to 0.01, then differenced for serialization.
        - Total and interval-end cumulative depths differ by at most 0.005 depth
          units (floating-point tolerance aside); individual increments can differ
          by up to 0.01. This avoids accumulated independent-rounding error.
        - Native interval timing was checked on the HEC-RAS 7.0 Davis example;
          other versions, units and boundary-start configurations need their own
          solver-level check. This method does not establish hydraulic acceptance.
        - HEC-RAS 7.0, 7.0.1 and 7.0.2 apply the next interval's rate one computation
          step early at some subhourly interval ends. A warning reports the affected
          count when ``ras_object`` uses one of these versions and the boundary starts
          with the simulation. The written depths are not changed. After the run, use
          :meth:`HdfResultsMesh.compare_precipitation_depths`.

        See Also
        --------
        StormGenerator.generate_hyetograph : Generate design storm hyetograph
        Atlas14Storm.generate_hyetograph : HMS-equivalent hyetograph (from hms-commander)
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass  # Allow standalone use without initialized project

        # Resolve unsteady file path
        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError("Cannot resolve unsteady number without an initialized ras_object")
            # It's an unsteady number, resolve to full path
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = ras_obj.project_folder / f"{ras_obj.project_name}.u{unsteady_num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        # Validate DataFrame columns
        required_columns = ['hour', 'incremental_depth', 'cumulative_depth']
        missing_columns = [col for col in required_columns if col not in hyetograph_df.columns]
        if missing_columns:
            raise ValueError(
                f"DataFrame missing required columns: {missing_columns}. "
                f"Required columns: {required_columns}"
            )

        # Native table index zero is the boundary start, not the first interval end.
        # A value at t represents depth over (t - interval, t].  See the HEC-RAS
        # User's Manual, Boundary Conditions / Precipitation, and notebook 721.
        try:
            data = hyetograph_df[required_columns].to_numpy(dtype=float)
        except (TypeError, ValueError) as exc:
            raise ValueError("Hyetograph columns must contain finite numeric values") from exc
        if len(data) < 2:
            raise ValueError("DataFrame must have at least 2 rows to determine interval")
        if not np.isfinite(data).all():
            raise ValueError("Hyetograph columns must contain finite numeric values")
        hours, depths, cumulative = data.T
        if (depths < 0).any() or (cumulative < 0).any():
            raise ValueError("Precipitation depths must be non-negative")
        interval_hours = float(hours[1] - hours[0])
        if interval_hours <= 0 or not np.allclose(
            np.diff(hours), interval_hours, rtol=0, atol=1e-9
        ):
            raise ValueError("hour must be a strictly increasing regular interval grid")
        interval_minutes = round(interval_hours * 60)
        if interval_minutes < 1 or not np.isclose(
            interval_hours * 60, interval_minutes, rtol=0, atol=1e-7
        ):
            raise ValueError("Interval must be a positive whole number of minutes")
        canonical_cumulative = np.cumsum(depths)
        if not np.allclose(cumulative, canonical_cumulative, rtol=1e-9, atol=1e-8):
            raise ValueError("cumulative_depth must equal the cumulative sum of incremental_depth")
        # Use one canonical mass curve: tolerated noise in the redundant supplied
        # cumulative column must not cross a rounding tie and create negative rain.
        cumulative = canonical_cumulative
        if np.isclose(hours[0], 0, rtol=0, atol=1e-9):
            if depths[0] != 0 or cumulative[0] != 0:
                raise ValueError("A time-zero row must have zero incremental and cumulative depth")
        elif np.isclose(hours[0], interval_hours, rtol=0, atol=1e-9):
            cumulative = np.r_[0.0, cumulative]
        else:
            raise ValueError("hour must start at zero or the first interval end; pad delayed storms with zeros")

        # Quantize the mass curve before differencing: total and every interval-end
        # cumulative depth stay within 0.005 input depth units. Independent rounding
        # of increments can accumulate an arbitrarily larger total-depth error.
        try:
            with np.errstate(over="raise", invalid="raise"):
                rounded_cumulative = np.rint(cumulative * 100.0) / 100.0
        except FloatingPointError as exc:
            raise ValueError("Precipitation depth exceeds the fixed-width numeric range") from exc
        precip_values = np.diff(rounded_cumulative, prepend=0.0)
        fields = [
            RasUnsteady._format_fixed_width_value(value, min_decimals=2)
            for value in precip_values
        ]
        interval_str = (
            f"{interval_minutes // 60}HOUR"
            if interval_minutes % 60 == 0 else f"{interval_minutes}MIN"
        )
        total_depth = float(cumulative[-1])
        num_values = len(precip_values)

        # Decode losslessly and retain the native encoding and newline convention.
        original_bytes = unsteady_path.read_bytes()
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                text = original_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        lines = text.splitlines(keepends=True)
        newline = RasUnsteady._detect_line_ending(lines)
        blocks = RasUnsteady._find_boundary_blocks(lines)
        candidates = []
        for block in blocks:
            for idx in range(block["start_idx"] + 1, block["end_idx"]):
                if lines[idx].startswith("Precipitation Hydrograph="):
                    candidates.append((block, idx))
        if not candidates:
            raise ValueError(
                f"No 'Precipitation Hydrograph=' section found in {unsteady_path}. "
                "Ensure the unsteady file has a precipitation boundary condition defined."
            )
        if boundary_name is not None:
            if not isinstance(boundary_name, str) or not boundary_name.strip():
                raise ValueError("boundary_name must be a non-empty area name")
            name = boundary_name.strip().casefold()
            candidates = [
                (block, idx) for block, idx in candidates
                if len(block["parts"]) > 5 and block["parts"][5].casefold() == name
            ]
            if len(candidates) != 1:
                raise ValueError(f"Expected exactly one precipitation boundary for area {boundary_name!r}; found {len(candidates)}")
        block, precip_line_idx = candidates[0]
        interval_indices = [
            idx for idx in range(block["start_idx"] + 1, precip_line_idx)
            if lines[idx].startswith("Interval=")
        ]
        if len(interval_indices) != 1:
            raise ValueError("Precipitation boundary must have exactly one Interval= before its table")
        # This writer targets an existing inline boundary, without changing DSS or
        # fixed-start-time selection behind the caller's back.
        if any(line.strip() == "Use DSS=True" for line in lines[block["start_idx"]:block["end_idx"]]):
            raise ValueError("Precipitation boundary uses DSS; select an inline boundary before writing")

        old_data_start = precip_line_idx + 1
        old_data_end = next(
            (idx for idx in range(old_data_start, block["end_idx"]) if "=" in lines[idx]),
            block["end_idx"],
        )
        formatted_lines = [
            "".join(fields[idx:idx + 10]) + newline
            for idx in range(0, num_values, 10)
        ]
        lines[interval_indices[0]] = f"Interval={interval_str}{newline}"
        lines[precip_line_idx] = f"Precipitation Hydrograph= {num_values} {newline}"
        new_lines = lines[:old_data_start] + formatted_lines + lines[old_data_end:]
        _write_ras_text(unsteady_path, "".join(new_lines), encoding=encoding)
        logger.info(
            f"Updated Precipitation Hydrograph in {unsteady_path.name}: "
            f"{num_values} ordinates including time-zero anchor, interval={interval_str}, "
            f"input depth={total_depth:.6f}, serialized depth={rounded_cumulative[-1]:.2f}"
        )
        if not any(
            line.strip() == "Use Fixed Start Time=True"
            for line in lines[block["start_idx"]:block["end_idx"]]
        ):
            RasUnsteady._warn_early_precipitation_rates(
                unsteady_path, precip_values, interval_minutes, ras_obj
            )

    @staticmethod
    def _warn_early_precipitation_rates(
        unsteady_path: Path, depths: np.ndarray, interval_minutes: int, ras_obj: Any
    ) -> None:
        """Warn when the project's HEC-RAS version misapplies rates in this table."""
        folder = getattr(ras_obj, "project_folder", None)
        if folder is None or Path(folder).resolve() != unsteady_path.resolve().parent:
            return  # The version belongs to another project.
        version = affected_version(getattr(ras_obj, "ras_version", None))
        if version is None:
            return
        hours = np.arange(len(depths)) * interval_minutes / 60
        changes = early_rate_changes(hours, depths)
        count = int(np.count_nonzero(changes))
        if count:
            logger.warning(
                "HEC-RAS %s applies the next interval's rainfall rate one computation "
                "step early at %d of %d interval ends in %s. With a fixed step, native "
                "total depth differs from the written total by %+.4f depth units per "
                "10 s of step. The written rainfall is correct and was not changed. "
                "After the run, check HdfResultsMesh.compare_precipitation_depths().",
                version, count, len(depths) - 1, unsteady_path.name,
                changes.sum() * 10 / 3600,
            )

    @staticmethod
    @log_call
    def set_constant_precipitation(
        unsteady_file: Union[str, Path],
        value: float = 1.0,
        units: str = "in/hr",
        ras_object: Optional[Any] = None,
        *,
        ratio: Optional[float] = None,
    ) -> None:
        """
        Configure constant (spatially and temporally uniform) precipitation.

        .. note::
            Constant precipitation is a **testing and 2D model-commissioning
            convenience**, not an engineering-deliverable forcing. Real event
            modeling uses a time-varying hyetograph
            (:meth:`set_precipitation_hyetograph`) or a gridded record
            (:meth:`set_gridded_precipitation` /
            :meth:`configure_gridded_dss_precipitation`). A uniform rate is
            useful for rain-on-grid mesh shakedown, where
            ``depth = rate * duration`` makes the 2D solver mass balance
            trivially hand-checkable, for numerical / stability sensitivity
            runs, and for cheap CI smoke-test fixtures.

        Writes the ``Precipitation Mode`` switch and the constant-mode
        ``Met BC=Precipitation|...`` keys, and updates the
        ``<unsteady_file>.hdf`` sidecar attributes when it exists.

        HEC-RAS 7.0 stops with ``Error processing event conditions`` and
        writes no results when constant precipitation is enabled without
        explicit evapotranspiration, air-density, and air-pressure modes.
        Files that never had meteorology, such as most 5.x/6.x example
        unsteady files, lack those records. The method therefore completes
        absent or blank records with the HEC-RAS defaults
        (``Met BC=Evapotranspiration|Mode=None``,
        ``Met BC=Air Density|Mode=Constant``,
        ``Met BC=Air Pressure|Mode=Constant``) and keeps the ``Met BC=``
        records contiguous after the meteorology headers. Existing nonblank
        modes are preserved.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g. "01").
        value : float, default 1.0
            Constant precipitation rate (must be finite and >= 0).
        units : {"in/hr", "mm/hr"}, default "in/hr"
            Constant precipitation rate units.
        ras_object : optional
            Custom RAS object used to resolve an unsteady number.
        ratio : float, optional
            Positive finite dimensionless multiplier written to both text and
            the existing HDF sidecar. Pass 1.0 to replace an inherited rainfall
            reduction factor and retain the supplied rate unscaled. Omission
            preserves existing ratio records for backward compatibility. Explicit
            values are rounded once to native Single precision; overflow and
            underflow to zero are rejected before either file is modified.

        Returns
        -------
        None
            Modifies the .u## file in-place and updates the .u##.hdf sidecar
            when present.

        Raises
        ------
        ValueError
            If ``value`` is not a finite, non-negative real number, or ``units``
            is not ``"in/hr"`` or ``"mm/hr"``, or an explicit ``ratio`` does
            not round to a positive finite native Single.

        Examples
        --------
        >>> # Commission a 2D rain-on-grid mesh with 1 in/hr uniform rain
        >>> RasUnsteady.set_constant_precipitation("01", value=1.0, units="in/hr")

        See Also
        --------
        set_precipitation_hyetograph : Time-varying hyetograph (real events).
        set_gridded_precipitation : Gridded NetCDF precipitation (real events).
        configure_gridded_dss_precipitation : Gridded DSS precipitation.
        """
        if isinstance(value, bool) or not isinstance(value, numbers.Real):
            raise ValueError(f"value must be a real number, got {type(value).__name__}")
        constant_value = float(value)
        if not np.isfinite(constant_value):
            raise ValueError(f"value must be finite, got {constant_value!r}")
        if constant_value < 0:
            raise ValueError(f"value must be >= 0, got {constant_value!r}")
        if units not in {"in/hr", "mm/hr"}:
            raise ValueError("units must be either 'in/hr' or 'mm/hr'")
        native_ratio = None
        if ratio is not None:
            if isinstance(ratio, bool) or not isinstance(ratio, numbers.Real):
                raise ValueError("ratio must be a positive finite real number")
            try:
                with np.errstate(over="ignore", under="ignore"):
                    native_ratio = np.float32(float(ratio))
            except (OverflowError, ValueError) as exc:
                raise ValueError("ratio must fit a positive finite native Single") from exc
            if not np.isfinite(native_ratio) or native_ratio <= 0:
                raise ValueError("ratio must fit a positive finite native Single")

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_file,
            ras_object=ras_object,
        )
        # HEC-RAS writes constant values compactly (e.g. "1", "0.25").
        formatted_value = f"{constant_value:g}"

        logger.info(
            "Configuring constant precipitation in %s: value=%s, units=%s",
            unsteady_path.name, formatted_value, units,
        )

        precipitation_keys = [
            ("Precipitation Mode", "Enable"),
            ("Met BC=Precipitation|Mode", "Constant"),
            ("Met BC=Precipitation|Constant Value", formatted_value),
            ("Met BC=Precipitation|Constant Units", units),
        ]
        if ratio is not None:
            precipitation_keys.append(
                ("Met BC=Precipitation|Ratio", format(float(native_ratio), ".9g"))
            )
        RasUnsteady._replace_met_precipitation_keys(unsteady_path, precipitation_keys)

        hdf_path = Path(str(unsteady_path) + ".hdf")
        if hdf_path.exists():
            if ratio is None:
                RasUnsteady._update_constant_precipitation_hdf(hdf_path, constant_value, units)
            else:
                RasUnsteady._update_constant_precipitation_hdf(
                    hdf_path, constant_value, units, ratio=float(native_ratio)
                )
        else:
            logger.warning(
                f"HDF file not found: {hdf_path} - constant precipitation "
                "attributes not written"
            )

        ras_obj = ras_object or ras
        if ras_obj is not None and hasattr(ras_obj, "get_unsteady_entries"):
            try:
                ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
            except Exception as exc:
                logger.debug(f"unsteady_df refresh skipped: {exc}")

    @staticmethod
    def _update_constant_precipitation_hdf(
        hdf_path: Path,
        value: float,
        units: str,
        *,
        ratio: Optional[float] = None,
    ) -> None:
        """Write constant-mode precipitation attributes to an unsteady .u##.hdf."""
        import h5py

        met_path = "Event Conditions/Meteorology"
        precip_grp_path = f"{met_path}/Precipitation"
        logger.info("Updating constant precipitation HDF attributes: %s", hdf_path.name)
        try:
            with h5py.File(hdf_path, "a") as hdf_file:
                hdf_file.require_group("Event Conditions")
                hdf_file.require_group(met_path)
                precip_grp = hdf_file.require_group(precip_grp_path)

                precip_grp.attrs["Enabled"] = np.uint8(1)
                precip_grp.attrs["Mode"] = np.bytes_("Constant")
                precip_grp.attrs["Constant Value"] = np.float64(value)
                precip_grp.attrs["Constant Units"] = np.bytes_(units)
                RasUnsteady._write_precipitation_ratio_attribute(
                    precip_grp, ratio, hdf_path, historic=False,
                )

                RasUnsteady._ensure_meteorology_attributes_dataset(hdf_file, met_path)
        except Exception as e:
            logger.error(f"Error updating constant precipitation HDF attributes: {e}")
            raise

    @staticmethod
    def _read_netcdf_precipitation(
        netcdf_path: Union[str, Path],
        dataset_name: Optional[str] = None,
        value_type: str = "rate",
        first_timestep_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Read a NetCDF precipitation field and build the HEC-RAS cumulative payload.

        Every failure raises. A model whose unsteady file points at gridded
        precipitation without a payload runs with zero rain and no error, so a
        missing file, variable, or dependency must not degrade to a warning.

        The field is reoriented north-up / west-first before flattening, because
        HEC-RAS stores row 0 at ``Raster Top``; a south-first source would otherwise
        be written mirrored.

        Parameters
        ----------
        netcdf_path : str or Path
            NetCDF file with ``time``, ``y``, ``x`` coordinates.
        dataset_name : str, optional
            Data variable to read. Must exist when given; detected when omitted.
        value_type : {"rate", "amount", "cumulative"}, default "rate"
            How to interpret the variable; see ``RasPrecipHdf.convert_to_cumulative``.
        first_timestep_hours : float, optional
            Duration of the first band's interval. When omitted the first band is
            not delivered, matching the HEC-RAS import dialog's default.

        Returns
        -------
        dict
            ``cumulative`` (n_times, rows, cols), ``times``, ``raster_left``,
            ``raster_top``, ``cell_size``, ``n_rows``, ``n_cols``, ``srs_wkt``,
            ``precip_var``, ``declared_units`` (the ``units`` attribute, or None).
        """
        from .RasPrecipHdf import RasPrecipHdf

        try:
            import xarray as xr
        except ImportError as e:
            raise ImportError(
                "xarray is required to import gridded precipitation; "
                "install with: pip install ras-commander[precip]"
            ) from e

        netcdf_path = Path(netcdf_path)
        if not netcdf_path.exists():
            raise FileNotFoundError(f"NetCDF precipitation file not found: {netcdf_path}")

        try:
            ds = RasUnsteady._open_netcdf_dataset(netcdf_path, xr)
            try:
                if dataset_name is not None and dataset_name not in ds.data_vars:
                    raise ValueError(
                        f"Variable {dataset_name!r} not found in {netcdf_path.name}; "
                        f"available: {sorted(ds.data_vars)}"
                    )
                precip_var = RasUnsteady._find_precipitation_variable(ds, dataset_name)
                if precip_var is None:
                    raise ValueError(
                        f"Could not find a precipitation variable in {netcdf_path}"
                    )
                precip_data = ds[precip_var].values
                times = ds["time"].values
                x_coords = ds["x"].values
                y_coords = ds["y"].values
                srs_wkt = RasUnsteady._get_netcdf_crs_wkt(ds, precip_var)
                variable_attrs = getattr(ds[precip_var], "attrs", None) or {}
                dataset_attrs = getattr(ds, "attrs", None) or {}
                declared_units = variable_attrs.get("units") or dataset_attrs.get("units")
            finally:
                close = getattr(ds, "close", None)
                if callable(close):
                    close()
        except Exception as e:
            logger.error(f"Error reading NetCDF precipitation file {netcdf_path}: {e}")
            raise

        if precip_data.ndim != 3:
            raise ValueError(
                f"Precipitation variable {precip_var!r} must be (time, y, x); "
                f"got shape {precip_data.shape}"
            )

        n_source_times = precip_data.shape[0]
        precip_data, x_coords, y_coords = RasPrecipHdf.orient_north_up(
            precip_data, x_coords, y_coords
        )
        raster_left, raster_top, cell_size, n_rows, n_cols = RasPrecipHdf.get_grid_from_coords(
            x_coords, y_coords, default_cell_size=2000.0
        )
        logger.debug(
            f"NetCDF precipitation grid: {n_source_times} timesteps, {n_rows}x{n_cols} grid"
        )
        cumulative, times_out = RasPrecipHdf.convert_to_cumulative(
            precip_data, times, value_type, first_timestep_hours
        )
        return {
            "cumulative": cumulative,
            "times": times_out,
            "raster_left": raster_left,
            "raster_top": raster_top,
            "cell_size": cell_size,
            "n_rows": n_rows,
            "n_cols": n_cols,
            "srs_wkt": srs_wkt,
            "precip_var": precip_var,
            "declared_units": declared_units,
        }

    @staticmethod
    def _write_precipitation_hdf(
        hdf_path: Union[str, Path],
        payload: Dict[str, Any],
        netcdf_rel_path: str,
        interpolation: str,
        units: str = "mm",
        ratio: Optional[float] = None,
        historic: bool = False,
        text_ratio_prepared: bool = False,
    ) -> "PrecipRasterImportResult":
        """
        Write a precipitation payload built by ``_read_netcdf_precipitation``.

        The ``Imported Raster Data`` payload is written first, by
        ``RasPrecipHdf.write_gridded_precip_raster``, which validates everything
        before opening the file - so an invalid payload leaves the HDF untouched.
        The ``Precipitation`` group attributes follow; they mirror the ``.u##`` text,
        which HEC-RAS regenerates them from on every save, and only keep the file
        self-consistent until then. The HDF file is created when absent - it is
        exactly what HEC-RAS copies forward on its next rebuild.
        """
        import h5py
        from .RasPrecipHdf import RasPrecipHdf

        hdf_path = Path(hdf_path)
        met_path = "Event Conditions/Meteorology"
        logger.debug(f"Updating precipitation in HDF: {hdf_path}")
        try:
            result = RasPrecipHdf.write_gridded_precip_raster(
                hdf_path,
                payload["cumulative"],
                payload["times"],
                payload["raster_left"],
                payload["raster_top"],
                payload["cell_size"],
                payload["srs_wkt"],
                units,
                nodata=-9999.0,
                require_met_bc_block=False,
                overwrite=True,
                ratio=ratio,
                historic=historic,
                # The caller has already validated and prepared the replacement
                # .u## text in memory; it is committed only after this HDF write
                # succeeds so a failed payload write cannot advertise empty rain.
                _text_ratio_prepared=text_ratio_prepared,
            )
            with h5py.File(hdf_path, "a") as f:
                precip_grp = f.require_group(f"{met_path}/Precipitation")
                precip_grp.attrs["Enabled"] = np.uint8(1)
                precip_grp.attrs["Mode"] = np.bytes_("Gridded")
                precip_grp.attrs["Source"] = np.bytes_("GDAL Raster File(s)")
                precip_grp.attrs["GDAL Filename"] = np.bytes_(netcdf_rel_path)
                precip_grp.attrs["GDAL Datasetname"] = np.bytes_(payload["precip_var"])
                precip_grp.attrs["GDAL Filter"] = np.bytes_("")
                precip_grp.attrs["GDAL Folder"] = np.bytes_("")
                precip_grp.attrs["Interpolation Method"] = np.bytes_(interpolation)
                RasUnsteady._write_precipitation_ratio_attribute(
                    precip_grp, ratio, hdf_path, historic=historic
                )
                RasUnsteady._ensure_meteorology_attributes_dataset(f, met_path)
        except Exception as e:
            logger.error(f"Error updating HDF file {hdf_path}: {e}")
            raise

        cumulative = payload["cumulative"]
        logger.info(
            f"Imported gridded precipitation into {RasUnsteady._path_name(hdf_path)}: "
            f"{cumulative.shape[0]} timesteps, {payload['n_rows'] * payload['n_cols']} cells, "
            f"range={float(np.nanmin(cumulative)):.1f}-{float(np.nanmax(cumulative)):.1f} "
            f"{result.units}"
        )
        return result

    @staticmethod
    def _check_declared_units(
        payload: Dict[str, Any], units: str, netcdf_path: Union[str, Path]
    ) -> None:
        """
        Reject a ``units`` argument that contradicts the NetCDF's own units metadata.

        HEC-RAS converts from the Units attribute to project units, so labelling
        inch data as mm (or the reverse) scales every value by 25.4 without error.
        An unrecognized or missing label is not checked.
        """
        from .RasPrecipHdf import RasPrecipHdf

        label = payload.get("declared_units")
        declared = RasPrecipHdf.infer_depth_units(label)
        if declared is None:
            if label:
                logger.debug(
                    f"Units label {label!r} in {Path(netcdf_path).name} not recognized; "
                    f"using units={units!r}"
                )
            return
        if declared != units:
            raise ValueError(
                f"{Path(netcdf_path).name} declares units {label!r} ({declared}) but "
                f"units={units!r} was requested. HEC-RAS converts from the Units "
                f"attribute to project units, so this mismatch would scale all "
                f"precipitation by 25.4. Pass units={declared!r}."
            )

    @staticmethod
    def _update_precipitation_hdf(
        hdf_path: Path,
        netcdf_path: Path,
        netcdf_rel_path: str,
        interpolation: str = "Nearest",
        dataset_name: Optional[str] = None,
        units: str = "mm",
        value_type: str = "rate",
        first_timestep_hours: Optional[float] = None,
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> None:
        """
        Import gridded precipitation from NetCDF into an unsteady flow HDF.

        Reads the NetCDF (``_read_netcdf_precipitation``) and writes the payload in
        HEC-RAS's native layout (``_write_precipitation_hdf``). Kept for callers
        that operate on an HDF directly; ``set_gridded_precipitation`` also
        configures the ``.u##`` text, which the payload needs to survive a save.

        Parameters
        ----------
        hdf_path : Path
            Unsteady flow HDF (.u##.hdf). Created if absent.
        netcdf_path : Path
            Absolute path to the NetCDF precipitation file.
        netcdf_rel_path : str
            Relative path string for HDF attributes (e.g. ".\\Precipitation\\file.nc").
        interpolation : str
            "Bilinear" or "Nearest".
        dataset_name : str, optional
            NetCDF data variable. Detected when omitted.
        units : str, default "mm"
            Units of the NetCDF values ("mm" or "in"; "kg/m^2" is written as "mm").
            HEC-RAS converts from these to the project's units.
        value_type : {"rate", "amount", "cumulative"}, default "rate"
            Interpretation of the NetCDF values.
        first_timestep_hours : float, optional
            First band interval duration; omit to match the import dialog default.
        ratio : float, optional
            Precipitation ratio attribute to write. Omit to leave it unchanged.
        historic : bool, default False
            Set true for observed or analysis precipitation. With no explicit
            ``ratio``, callers of the public setter write 1.0.
        """
        from .RasPrecipHdf import RasPrecipHdf

        units_out = RasPrecipHdf.normalize_units(units)
        payload = RasUnsteady._read_netcdf_precipitation(
            netcdf_path, dataset_name, value_type, first_timestep_hours
        )
        RasUnsteady._check_declared_units(payload, units_out, netcdf_path)
        effective_ratio = RasUnsteady._effective_precipitation_ratio(
            ratio, historic=historic
        )
        RasUnsteady._write_precipitation_hdf(
            hdf_path,
            payload,
            netcdf_rel_path,
            interpolation,
            units_out,
            effective_ratio,
            historic,
        )

    @staticmethod
    def _format_ras_dss_filename(
        dss_filename: Union[str, Path],
        ras_text_path: Path,
    ) -> str:
        """
        Normalize a DSS filename for a RAS text-file reference.

        Relative paths are written with RAS' conventional ``.\\`` prefix. Absolute
        paths under the RAS text-file folder are converted to project-relative
        paths; absolute paths elsewhere are preserved.
        """
        raw_filename = str(dss_filename).strip()
        if not raw_filename:
            raise ValueError("dss_filename must not be empty")

        dss_path = Path(raw_filename)
        if dss_path.is_absolute():
            try:
                relative_path = dss_path.relative_to(ras_text_path.parent)
                return f".\\{relative_path}".replace("/", "\\")
            except ValueError:
                return str(dss_path)

        normalized = raw_filename.replace("/", "\\")
        if normalized.startswith((".\\", "..\\", "\\")):
            return normalized
        return f".\\{normalized}"

    @staticmethod
    def _format_met_dss_filename(
        dss_filename: Union[str, Path],
        unsteady_path: Path,
    ) -> str:
        """Retain the meteorology-specific wrapper for DSS filename formatting."""
        return RasUnsteady._format_ras_dss_filename(dss_filename, unsteady_path)

    @staticmethod
    def _normalize_gridded_interpolation(interpolation: str) -> str:
        """Normalize optional gridded interpolation names used by HEC-RAS."""
        interpolation_value = str(interpolation or "").strip()
        if not interpolation_value:
            return ""

        valid_values = {
            "nearest": "Nearest",
            "bilinear": "Bilinear",
        }
        normalized = valid_values.get(interpolation_value.lower())
        if normalized is None:
            raise ValueError(
                "interpolation must be '', 'Nearest', or 'Bilinear'"
            )
        return normalized

    @staticmethod
    def _gridded_precipitation_capabilities(
        unsteady_path: Path,
        ras_object: Optional[Any] = None,
    ) -> Optional["GriddedPrecipitationCapabilities"]:
        """Resolve precipitation capabilities from the runtime or file header."""
        from .precip import PrecipCapabilities

        try:
            capabilities = PrecipCapabilities.resolve(ras_object=ras_object)
        except ValueError:
            capabilities = None
        if capabilities is None:
            with open(unsteady_path, "r", encoding="utf-8", errors="replace") as source:
                for line in source:
                    if line.startswith("Program Version="):
                        version = line.split("=", 1)[1].strip()
                        try:
                            capabilities = PrecipCapabilities.for_version(version)
                        except ValueError:
                            pass
                        break
        if capabilities is None:
            logger.warning(
                "Could not resolve HEC-RAS version for %s; gridded-precipitation "
                "version safeguards were not applied",
                unsteady_path.name,
            )
            return None
        capabilities.require_global_gridded()
        return capabilities

    @staticmethod
    def _preflight_legacy_precipitation_boundaries(unsteady_path: Path) -> None:
        """Reject conflicting legacy area rainfall before enabling global grids."""
        lines = unsteady_path.read_text(encoding="utf-8", errors="replace").splitlines(True)
        conflicts = [
            block for block in RasUnsteady._find_boundary_blocks(lines)
            if block["bc_type"] == "Precipitation Hydrograph"
        ]
        if conflicts:
            locations = "; ".join(
                f"boundary {block['boundary_index'] + 1} ({block['location'].strip()})"
                for block in conflicts
            )
            raise ValueError(
                f"Cannot enable global gridded precipitation in {unsteady_path.name}: "
                f"legacy Precipitation Hydrograph remains at {locations}. "
                "HEC-RAS 6.6 rejects these simultaneous rainfall sources before compute. "
                "Review the intended forcing, stage the project with stage_project(), "
                "then use RasUnsteady.inspect_boundary_blocks() and delete_boundary() "
                "to explicitly remove the superseded legacy boundary. No files were changed."
            )

    @staticmethod
    def _preflight_gridded_precipitation_request(
        unsteady_path: Path,
        ras_object: Optional[Any],
        *,
        ratio: Optional[float],
        value_type: str,
    ) -> Optional["GriddedPrecipitationCapabilities"]:
        """Reject unsupported version semantics before creating derived files."""
        RasUnsteady._preflight_legacy_precipitation_boundaries(unsteady_path)
        capabilities = RasUnsteady._gridded_precipitation_capabilities(
            unsteady_path, ras_object
        )
        RasUnsteady._preflight_precipitation_ratio(
            unsteady_path, capabilities, ratio
        )
        if (
            capabilities
            and capabilities.period_average_timing == "shifted"
            and value_type == "rate"
        ):
            logger.warning(
                "HEC-RAS %s has a native period-average timing defect. "
                "ras-commander is materializing cumulative precipitation for this "
                "run; retain and validate the HDF payload if the source is later "
                "re-imported through the HEC-RAS GUI.",
                capabilities.version,
            )
        return capabilities

    @staticmethod
    def _effective_precipitation_ratio(
        ratio: Optional[float], *, historic: bool
    ) -> Optional[float]:
        """Return the ratio to write, enforcing observed-rainfall provenance."""
        # Observed and analysis precipitation is already the event rainfall. A
        # cloned design-storm plan can carry an areal-reduction factor, so never
        # retain it merely because the historic caller omitted ``ratio``.
        if not historic:
            return ratio
        if ratio is not None:
            try:
                numeric_ratio = float(ratio)
            except (TypeError, ValueError):
                # Preserve the established positive/finite validation and its
                # diagnostic in the common preflight below.
                return ratio
            if not np.isclose(numeric_ratio, 1.0):
                raise ValueError(
                    "historic=True requires ratio=1.0 because observed precipitation "
                    "must not be scaled by a design-storm ARF. Pass historic=False and "
                    "ratio=<value> only for a deliberate design-storm workflow."
                )
        return 1.0

    @staticmethod
    def _write_precipitation_ratio_attribute(
        precip_grp: Any,
        ratio: Optional[float],
        hdf_path: Path,
        *,
        historic: bool,
    ) -> None:
        """Write a precipitation HDF ratio and report a historic-source reset."""
        if ratio is None:
            return
        existing = precip_grp.attrs.get("Ratio")
        if historic and existing is not None:
            try:
                existing_value = float(existing)
            except (TypeError, ValueError):
                logger.warning(
                    "%s has an unparseable precipitation HDF Ratio=%r; resetting "
                    "historic precipitation to Ratio=%s",
                    hdf_path.name,
                    existing,
                    RasUnsteady._format_met_float(float(ratio)),
                )
            else:
                if not np.isclose(existing_value, float(ratio)):
                    logger.warning(
                        "%s has precipitation HDF Ratio=%s; resetting historic "
                        "precipitation to Ratio=%s",
                        hdf_path.name,
                        RasUnsteady._format_met_float(existing_value),
                        RasUnsteady._format_met_float(float(ratio)),
                    )
        precip_grp.attrs["Ratio"] = np.float32(ratio)

    @staticmethod
    def _preflight_precipitation_ratio(
        unsteady_path: Path,
        capabilities: Optional["GriddedPrecipitationCapabilities"],
        ratio: Optional[float],
    ) -> None:
        """Validate explicit and retained ratios before mutating a model.

        An omitted ratio is safe only when both retained representations are
        unit (or absent).  HEC-RAS can rebuild one representation from the
        other, so inspect the unsteady text and its sidecar HDF rather than
        treating either as authoritative on its own.
        """
        numeric_ratio: Optional[float] = None
        if ratio is not None:
            try:
                numeric_ratio = float(ratio)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"ratio must be a positive number, got {ratio!r}"
                ) from exc
            if not np.isfinite(numeric_ratio) or numeric_ratio <= 0:
                raise ValueError(f"ratio must be a positive number, got {ratio!r}")

        if (
            capabilities
            and not capabilities.ratio_applied
            and numeric_ratio is not None
            and not np.isclose(numeric_ratio, 1.0)
        ):
            raise ValueError(
                f"HEC-RAS {capabilities.version} does not apply the optional "
                "precipitation ratio. Pre-scale the source values intentionally "
                "and pass ratio=1.0, or use HEC-RAS 6.2+."
            )

        if numeric_ratio is not None and not np.isclose(numeric_ratio, 1.0):
            logger.info(
                "%s will use explicit precipitation Ratio=%s for a deliberate "
                "design-storm workflow",
                unsteady_path.name,
                RasUnsteady._format_met_float(numeric_ratio),
            )

        if ratio is None:
            retained_ratios: List[Tuple[Path, str, float]] = []
            ratio_prefix = "Met BC=Precipitation|Ratio="
            if unsteady_path.exists():
                with open(
                    unsteady_path, "r", encoding="utf-8", errors="replace"
                ) as source:
                    existing_line = next(
                        (line for line in source if line.startswith(ratio_prefix)),
                        None,
                    )
                if existing_line is not None:
                    raw_ratio = existing_line[len(ratio_prefix):].strip()
                    try:
                        existing_ratio = float(raw_ratio) if raw_ratio else 1.0
                    except ValueError as exc:
                        raise ValueError(
                            f"Unparseable precipitation ratio {raw_ratio!r} in "
                            f"{unsteady_path.name}"
                        ) from exc
                    if not np.isclose(existing_ratio, 1.0):
                        retained_ratios.append((unsteady_path, raw_ratio, existing_ratio))

            hdf_path = Path(f"{unsteady_path}.hdf")
            if hdf_path.exists():
                import h5py

                precip_path = "Event Conditions/Meteorology/Precipitation"
                with h5py.File(hdf_path, "r") as hdf_file:
                    if precip_path in hdf_file:
                        existing = read_attr(hdf_file[precip_path], "Ratio", None)
                        if existing is not None:
                            try:
                                existing_ratio = float(existing)
                            except (TypeError, ValueError) as exc:
                                raise ValueError(
                                    "Unparseable precipitation HDF Ratio "
                                    f"{existing!r} in {hdf_path.name}"
                                ) from exc
                            if not np.isclose(existing_ratio, 1.0):
                                retained_ratios.append(
                                    (
                                        hdf_path,
                                        RasUnsteady._format_met_float(existing_ratio),
                                        existing_ratio,
                                    )
                                )

            if retained_ratios:
                source_path, raw_ratio, _ = retained_ratios[0]
                legacy_note = ""
                if capabilities and not capabilities.ratio_applied:
                    legacy_note = (
                        f" HEC-RAS {capabilities.version} does not apply that ratio."
                    )
                raise ValueError(
                    f"{source_path.name} retains precipitation Ratio={raw_ratio}.{legacy_note} "
                    "Pass historic=True (or ratio=1.0) for observed data, or "
                    f"ratio={raw_ratio} to keep the design-storm ARF deliberately."
                )

    @staticmethod
    @log_call
    def get_gridded_precipitation_capabilities(
        version: Optional[object] = None,
        ras_object: Optional[Any] = None,
    ) -> "GriddedPrecipitationCapabilities":
        """Return version-specific gridded-precipitation support and limitations."""
        from .precip import PrecipCapabilities

        ras_obj = ras_object or ras
        return PrecipCapabilities.resolve(version=version, ras_object=ras_obj)

    @staticmethod
    def _get_default_met_insert_index(lines: List[str]) -> int:
        """Choose a stable insertion point for meteorologic BC metadata."""
        for i, line in enumerate(lines):
            if line.startswith("Boundary Location="):
                return i
        for i, line in enumerate(lines):
            if line.startswith("Program Version="):
                return i + 1
        for i, line in enumerate(lines):
            if line.startswith("Flow Title="):
                return i + 1
        return len(lines)

    @staticmethod
    def _ensure_meteorology_attributes_dataset(hdf_file: Any, met_path: str) -> None:
        """Ensure HEC-RAS' Meteorology/Attributes dataset indexes precipitation."""
        attrs_path = f"{met_path}/Attributes"
        attr_dtype = np.dtype([("Variable", "S32"), ("Group", "S42")])
        precip_row = np.array(
            [(b"Precipitation", b"Event Conditions/Meteorology/Precipitation")],
            dtype=attr_dtype,
        )

        if attrs_path not in hdf_file:
            hdf_file.create_dataset(
                attrs_path,
                data=precip_row,
                chunks=(1,),
                maxshape=(None,),
                compression="gzip",
                compression_opts=1,
            )
            return

        attrs_ds = hdf_file[attrs_path]
        if attrs_ds.dtype.names is None or "Variable" not in attrs_ds.dtype.names:
            logger.debug(
                "Meteorology/Attributes dataset has unexpected dtype; "
                "leaving existing dataset unchanged"
            )
            return

        existing = attrs_ds[...]
        for row in existing:
            variable = bytes(row["Variable"]).decode("utf-8", errors="ignore").rstrip("\x00")
            if variable == "Precipitation":
                return

        new_data = np.empty(len(existing) + 1, dtype=attr_dtype)
        for i, row in enumerate(existing):
            group_value = row["Group"] if "Group" in existing.dtype.names else b""
            new_data[i] = (bytes(row["Variable"]), bytes(group_value))
        new_data[-1] = precip_row[0]

        del hdf_file[attrs_path]
        hdf_file.create_dataset(
            attrs_path,
            data=new_data,
            chunks=(len(new_data),),
            maxshape=(None,),
            compression="gzip",
            compression_opts=1,
        )

    @staticmethod
    def _update_gridded_dss_precipitation_hdf(
        unsteady_path: Path,
        dss_filename: str,
        dss_pathname: str,
        interpolation: str = "",
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> Path:
        """
        Write gridded DSS precipitation metadata to the unsteady sidecar HDF.

        This writes only configuration attributes. It does not write DSS grid
        records or import raster precipitation values.
        """
        import h5py

        hdf_path = Path(str(unsteady_path) + ".hdf")
        met_path = "Event Conditions/Meteorology"
        precip_grp_path = f"{met_path}/Precipitation"

        with h5py.File(hdf_path, "a") as hdf_file:
            if "Event Conditions" not in hdf_file:
                hdf_file.create_group("Event Conditions")
            if met_path not in hdf_file:
                hdf_file.create_group(met_path)
            if precip_grp_path not in hdf_file:
                hdf_file.create_group(precip_grp_path)

            precip_grp = hdf_file[precip_grp_path]
            precip_grp.attrs["Enabled"] = np.uint8(1)
            precip_grp.attrs["Mode"] = np.bytes_("Gridded")
            precip_grp.attrs["Source"] = np.bytes_("DSS")
            precip_grp.attrs["DSS Filename"] = np.bytes_(dss_filename)
            precip_grp.attrs["DSS Pathname"] = np.bytes_(dss_pathname)
            RasUnsteady._write_precipitation_ratio_attribute(
                precip_grp, ratio, hdf_path, historic=historic
            )
            if interpolation:
                precip_grp.attrs["Interpolation Method"] = np.bytes_(interpolation)
            elif "Interpolation Method" in precip_grp.attrs:
                del precip_grp.attrs["Interpolation Method"]

            for stale_attr in (
                "GDAL Filename",
                "GDAL Datasetname",
                "GDAL Filter",
                "GDAL Folder",
            ):
                if stale_attr in precip_grp.attrs:
                    del precip_grp.attrs[stale_attr]

            RasUnsteady._ensure_meteorology_attributes_dataset(hdf_file, met_path)

        return hdf_path

    @staticmethod
    @log_call
    def configure_gridded_dss_precipitation(
        unsteady_file: Union[str, Path],
        dss_filename: Union[str, Path],
        dss_pathname: str,
        interpolation: str = "",
        ras_object: Optional[Any] = None,
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> None:
        """
        Configure a .u## file to reference gridded DSS precipitation.

        This helper wires an existing DSS grid file into the HEC-RAS unsteady
        flow configuration. It does not write DSS data. The required
        evapotranspiration, air-density, and air-pressure mode records are
        completed without replacing explicit nonblank choices.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##).
        dss_filename : str
            DSS filename for the gridded precipitation source. Relative values
            are written using RAS-style backslashes (for example,
            ``.\\Precipitation\\precip.dss``). Absolute paths inside the
            unsteady file folder are converted to that relative form; absolute
            paths elsewhere are preserved.
        dss_pathname : str
            DSS pathname for the precipitation grid record.
        interpolation : str, optional
            Spatial interpolation method. Use ``"Nearest"`` or ``"Bilinear"``.
            The default empty string leaves the RAS default unset in the .u##.
        ras_object : optional
            Custom initialized RAS project. Required when ``unsteady_file`` is
            supplied as a two-digit unsteady-flow number.
        ratio : float, optional
            Set ``Met BC=Precipitation|Ratio``. HEC-RAS 6.0-6.1 do not apply
            this multiplier, so those releases require 1.0. When omitted, a
            retained non-unit text or HDF ratio raises rather than silently
            scaling the new source; pass 1.0 or a deliberate design value.
        historic : bool, default False
            Set true for observed or analysis precipitation. With ``ratio=None``
            the text and HDF ratios are reset to 1.0. A non-unit ``ratio`` is
            contradictory and raises.

        Returns
        -------
        None
            The .u## file and its .u##.hdf sidecar metadata are updated in place.

        Raises
        ------
        ValueError
            A legacy area ``Precipitation Hydrograph`` boundary remains. HEC-RAS
            6.6 rejected that boundary together with global gridded rainfall in
            consumer testing; the API conservatively rejects the conflict for
            all versions before modifying text or HDF. Review the intended
            forcing and explicitly remove a superseded boundary with
            ``stage_project()``, ``inspect_boundary_blocks()``, and
            ``delete_boundary()`` before retrying. No boundary is auto-deleted.
        """
        ras_obj = ras_object or ras
        is_unsteady_number = isinstance(unsteady_file, str) and len(unsteady_file) <= 2
        if is_unsteady_number:
            ras_obj.check_initialized()
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = (
                Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{unsteady_num}"
            )
        else:
            unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        # Path.resolve() can turn mapped drives into UNC paths that HEC-RAS cannot
        # read. This path also anchors the relative DSS filename written to .u##.
        from .RasUtils import RasUtils

        unsteady_path = RasUtils.safe_resolve(unsteady_path)
        RasUnsteady._preflight_legacy_precipitation_boundaries(unsteady_path)
        capabilities = RasUnsteady._gridded_precipitation_capabilities(
            unsteady_path,
            ras_obj if ras_object is not None or is_unsteady_number else None,
        )
        effective_ratio = RasUnsteady._effective_precipitation_ratio(
            ratio, historic=historic
        )
        RasUnsteady._preflight_precipitation_ratio(
            unsteady_path, capabilities, effective_ratio
        )
        if capabilities and capabilities.period_average_timing == "shifted":
            logger.warning(
                "HEC-RAS %s can shift native period-average gridded precipitation "
                "by one interval. Inspect the preprocessed temporary HDF timestamps "
                "and rainfall before compute.",
                capabilities.version,
            )

        dss_pathname = str(dss_pathname).strip()
        if not dss_pathname:
            raise ValueError("dss_pathname must not be empty")

        dss_filename_str = RasUnsteady._format_met_dss_filename(
            dss_filename,
            unsteady_path,
        )
        interpolation_value = RasUnsteady._normalize_gridded_interpolation(interpolation)

        desired_entries = [
            ("Precipitation Mode", "Enable"),
            ("Met BC=Precipitation|Mode", "Gridded"),
            ("Met BC=Precipitation|Gridded Source", "DSS"),
        ]
        if interpolation_value:
            desired_entries.append(
                (
                    "Met BC=Precipitation|Gridded Interpolation",
                    interpolation_value,
                )
            )
        desired_entries.extend([
            ("Met BC=Precipitation|Gridded DSS Filename", dss_filename_str),
            ("Met BC=Precipitation|Gridded DSS Pathname", dss_pathname),
        ])

        # Match the raster route: a locked/invalid HDF must fail before text
        # advertises a new forcing configuration.
        hdf_path = RasUnsteady._update_gridded_dss_precipitation_hdf(
            unsteady_path=unsteady_path,
            dss_filename=dss_filename_str,
            dss_pathname=dss_pathname,
            interpolation=interpolation_value,
            ratio=effective_ratio,
            historic=historic,
        )
        RasUnsteady._replace_met_precipitation_keys(
            unsteady_path,
            desired_entries,
        )
        if effective_ratio is not None:
            with open(
                unsteady_path,
                "r",
                encoding="utf-8",
                errors="replace",
                newline="",
            ) as source:
                lines = source.readlines()
            RasUnsteady._apply_precipitation_ratio_line(
                lines, effective_ratio, unsteady_path, historic=historic
            )
            RasUnsteady._atomic_write_lines(unsteady_path, lines)

        logger.info(
            f"Configured gridded DSS precipitation in {unsteady_path.name}: "
            f"{dss_filename_str}, {dss_pathname}; HDF metadata={hdf_path.name}"
        )

    @staticmethod
    def _decode_hdf_attr_value(value: Any) -> Any:
        """Decode scalar HDF attribute values to plain Python objects."""
        if isinstance(value, np.bytes_):
            return value.decode("utf-8", errors="ignore")
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore")
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, np.ndarray):
            return [RasUnsteady._decode_hdf_attr_value(item) for item in value]
        return value

    @staticmethod
    @log_call
    def import_gridded_gdal_precipitation(
        unsteady_file: Union[str, Path],
        *,
        units: str,
        data_type: str = "cumulative",
        hecras_dir: Optional[Union[str, Path]] = None,
        timeout: float = 300,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Import configured NetCDF through HEC's GDAL and accumulated HDF writer.

        Call configure_gridded_gdal_precipitation() first on a clean staged copy.
        The installed vendor reader decodes values, timestamps and CRS. Python
        validates the output and atomically replaces the sidecar after success.
        Existing imported values are rejected. Requires the .NET Framework
        compiler and installed runtime, or a configured private Wine prefix.

        Args:
            unsteady_file: Configured unsteady-flow path or project number.
            units: Explicit depth units for cumulative input or per-hour units
                for rates, as accepted by RasPrecipHdf.validate_data_type_units().
            data_type: "cumulative" or "per-avg" (alias "per-aver"). Rates are
                interval-ending hourly averages with a zero first baseline.
                Interval amounts, instantaneous rates, GRIB and a nonzero first
                rate duration are rejected. Use Python/HDF for those inputs.
            hecras_dir: Runtime directory. Defaults to the project's executable
                parent or RasProcess's configured Wine installation on Linux.
            timeout: Total compiler/import limit in seconds.
            ras_object: Optional project for number and executable resolution.

        Returns:
            Import receipt with parsed times, shape, vendor assembly identity,
            source/helper hashes and destination. This verifies import only;
            use RasPreprocess and RasCmdr to verify forcing and hydraulics.

        Raises:
            ValueError: Invalid source, metadata, semantics or existing payload.
            FileNotFoundError: Source, runtime or compiler is unavailable.
            RuntimeError: Native import or output validation fails.
            TimeoutError: The total execution deadline is exhausted.
            subprocess.TimeoutExpired: A compiler/import process exceeds its limit.

        CF time units must be seconds/minutes/hours/days since a Gregorian epoch,
        with at least two strictly increasing whole-second timestamps.
        """
        from ._native_precip import import_native_gdal
        import sys
        import platform

        path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object).absolute()
        if hecras_dir is None:
            if platform.system() == "Linux":
                facade = sys.modules.get("ras_commander.RasProcess")
                wine = facade.RasProcess._get_wine_config() if facade else None
                hecras_dir = wine.ras_install_dir if wine else None
            else:
                obj = ras_object or ras
                executable = getattr(obj, "ras_exe_path", None)
                hecras_dir = Path(executable).parent if executable else None
        if hecras_dir is None:
            raise ValueError("Supply hecras_dir or configure the native runtime")
        return import_native_gdal(path, Path(hecras_dir), units=units,
                                  data_type=data_type, timeout=timeout)

    @staticmethod
    @log_call
    def configure_gridded_gdal_precipitation(
        unsteady_file: Union[str, Path],
        raster_filename: Union[str, Path],
        dataset_name: str,
        interpolation: str = "Bilinear",
        ras_object: Optional[Any] = None,
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> None:
        """Configure vendor GDAL input without importing precipitation values.

        Writes .u## source records and matching .u##.hdf attributes. Call
        import_gridded_gdal_precipitation() next; source configuration alone
        does not materialize the imported raster payload. This method performs
        no raster decoding, unit conversion or HEC-RAS execution.

        Args:
            unsteady_file: Existing unsteady-flow path or project number.
            raster_filename: Existing NetCDF (.nc, .nc4, .netcdf) or GRIB
                (.grb, .grib, .grb2, .grib2). Relative paths use the unsteady
                folder. Stage the source there for portable Windows/Wine paths.
                Configuration accepts GRIB, but native import is NetCDF only.
            dataset_name: Explicit vendor GDAL dataset/group selector.
            interpolation: "Bilinear", "Nearest", or empty for vendor default.
            ras_object: Optional project for unsteady-flow number resolution.
            ratio: Explicit positive multiplier. Conflicting retained non-unit
                ratios are rejected.
            historic: Write ratio=1.0 for observed/analysis rainfall.

        Returns:
            None. Updates source configuration in place. Source metadata must
            supply vendor-readable units, timestamps, CRS and temporal semantics.

        Raises:
            ValueError: Unsupported suffix/release, blank selector, conflicting
                legacy rainfall or cached precipitation in the sidecar. Use a
                clean staged copy so cached values cannot mask a failed import.
            FileNotFoundError: The source raster does not exist.

        After import, preprocess a fresh stage, inspect materialized forcing and
        verify final cell rainfall and hydraulics. Do not reuse old plan outputs
        as native-ingestion evidence.
        """
        import h5py

        from .RasUtils import RasUtils

        unsteady_path = RasUtils.safe_resolve(
            RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        )
        source = Path(str(raster_filename).replace("\\", "/"))
        if source.suffix.lower() not in {
            ".nc", ".nc4", ".netcdf", ".grb", ".grib", ".grb2", ".grib2"
        }:
            raise ValueError("Vendor GDAL precipitation requires NetCDF or GRIB input")
        source_path = source if source.is_absolute() else unsteady_path.parent / source
        if not source_path.is_file():
            raise FileNotFoundError(f"Precipitation raster not found: {source_path}")
        dataset_name = str(dataset_name).strip() if dataset_name is not None else ""
        if not dataset_name:
            raise ValueError("dataset_name must be an explicit nonempty GDAL selector")
        for value in (str(raster_filename), dataset_name):
            if any(char in value for char in ("\r", "\n", "\x00")):
                raise ValueError("GDAL source fields must be single-line values")
        source_text = RasUnsteady._format_met_dss_filename(source_path, unsteady_path)
        interpolation = RasUnsteady._normalize_gridded_interpolation(interpolation)
        effective_ratio = RasUnsteady._effective_precipitation_ratio(ratio, historic=historic)
        RasUnsteady._preflight_legacy_precipitation_boundaries(unsteady_path)
        capabilities = RasUnsteady._gridded_precipitation_capabilities(
            unsteady_path, ras_object
        )
        RasUnsteady._preflight_precipitation_ratio(
            unsteady_path, capabilities, effective_ratio
        )

        entries = [
            ("Precipitation Mode", "Enable"),
            ("Met BC=Precipitation|Mode", "Gridded"),
            ("Met BC=Precipitation|Gridded Source", "GDAL Raster File(s)"),
            ("Met BC=Precipitation|Gridded GDAL Filename", source_text),
            ("Met BC=Precipitation|Gridded GDAL Group", dataset_name),
        ]
        if interpolation:
            entries.append(("Met BC=Precipitation|Gridded Interpolation", interpolation))
        with unsteady_path.open(encoding="utf-8", errors="replace", newline="") as source_file:
            lines, _ = RasUnsteady._updated_met_precipitation_lines(
                source_file.readlines(), entries
            )
        RasUnsteady._apply_precipitation_ratio_line(
            lines, effective_ratio, unsteady_path, historic=historic
        )

        hdf_path = Path(str(unsteady_path) + ".hdf")
        met_path = "Event Conditions/Meteorology"
        precip_path = f"{met_path}/Precipitation"
        # Never silently reuse or delete precipitation from an earlier import.
        # Check before any write, including metadata changes.
        if hdf_path.exists():
            with h5py.File(hdf_path, "r") as hdf:
                if precip_path in hdf and len(hdf[precip_path]):
                    raise ValueError(
                        "Existing precipitation datasets could mask native GDAL ingestion; "
                        "use a separately staged clean unsteady sidecar"
                    )
        with h5py.File(hdf_path, "a") as hdf:
            precip = hdf.require_group(precip_path)
            # Retain unrelated metadata, remove stale source selectors.
            for key in ("DSS Filename", "DSS Pathname", "GDAL Group"):
                if key in precip.attrs:
                    del precip.attrs[key]
            for key, value in {
                "Mode": "Gridded", "Source": "GDAL Raster File(s)",
                "GDAL Filename": source_text, "GDAL Datasetname": dataset_name,
                "GDAL Folder": "", "GDAL Filter": "",
            }.items():
                precip.attrs[key] = np.bytes_(value)
            precip.attrs["Enabled"] = np.uint8(1)
            if interpolation:
                precip.attrs["Interpolation Method"] = np.bytes_(interpolation)
            elif "Interpolation Method" in precip.attrs:
                del precip.attrs["Interpolation Method"]
            RasUnsteady._write_precipitation_ratio_attribute(
                precip, effective_ratio, hdf_path, historic=historic
            )
            RasUnsteady._ensure_meteorology_attributes_dataset(hdf, met_path)
        RasUnsteady._atomic_write_lines(unsteady_path, lines)
        logger.info(
            "Configured native GDAL precipitation in %s: %s, dataset=%s; "
            "no raster values imported; call import_gridded_gdal_precipitation before preprocessing",
            unsteady_path.name, source_text, dataset_name,
        )

    @staticmethod
    @log_call
    def set_gridded_precipitation(
        unsteady_file: Union[str, Path],
        netcdf_path: Union[str, Path],
        interpolation: str = "Bilinear",
        ras_object: Optional[Any] = None,
        dataset_name: Optional[str] = None,
        units: str = "mm",
        value_type: str = "rate",
        first_timestep_hours: Optional[float] = None,
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> None:
        """Configure NetCDF gridded precipitation and update its native HDF.

        The required evapotranspiration, air-density, and air-pressure mode
        records are completed without replacing explicit nonblank choices.

        Parameters
        ----------
        unsteady_file : str or Path
            Unsteady-flow number or path.
        netcdf_path : str or Path
            Project-relative or absolute precipitation NetCDF path.
        interpolation : {"Bilinear", "Nearest"}, default "Bilinear"
            Spatial interpolation used by HEC-RAS.
        ras_object : optional
            Initialized project object; defaults to the global project.
        dataset_name : str, optional
            Precipitation variable. A common name is detected when omitted.
        units : str, default "mm"
            Source depth units, normally ``"mm"`` or ``"in"``.
        value_type : {"rate", "amount", "cumulative"}, default "rate"
            Temporal meaning of the input values.
        first_timestep_hours : float, optional
            Duration represented by a nonzero first rate/amount frame.
        ratio : float, optional
            Positive HEC-RAS precipitation multiplier. Non-unit values for
            design storms are allowed only when explicit. Omitting it rejects
            a retained non-unit text or HDF value.
        historic : bool, default False
            Set true for observed or analysis precipitation (MRMS, AORC, Stage
            IV, gauge-adjusted grids, or QPF analysis). With ``ratio=None`` this
            writes 1.0 to both the unsteady file and its HDF sidecar; a non-unit
            ``ratio`` raises.

        Returns
        -------
        None
            The established API intentionally retains its historical return
            contract. Use :meth:`set_gridded_precipitation_geotiff` or
            :meth:`set_gridded_precipitation_grib` when a structured ingestion
            result is required for those source formats.

        Raises
        ------
        ValueError
            A legacy area ``Precipitation Hydrograph`` boundary remains. HEC-RAS
            6.6 rejected that boundary together with global gridded rainfall in
            consumer testing; the API conservatively rejects the conflict for
            all versions before modifying text or HDF. Review the intended
            forcing and explicitly remove a superseded boundary with
            ``stage_project()``, ``inspect_boundary_blocks()``, and
            ``delete_boundary()`` before retrying. No boundary is auto-deleted.
        """
        RasUnsteady._set_gridded_precipitation_with_result(
            unsteady_file=unsteady_file,
            netcdf_path=netcdf_path,
            interpolation=interpolation,
            ras_object=ras_object,
            dataset_name=dataset_name,
            units=units,
            value_type=value_type,
            first_timestep_hours=first_timestep_hours,
            ratio=ratio,
            historic=historic,
        )

    @staticmethod
    def _set_gridded_precipitation_with_result(
        unsteady_file: Union[str, Path],
        netcdf_path: Union[str, Path],
        interpolation: str = "Bilinear",
        ras_object: Optional[Any] = None,
        dataset_name: Optional[str] = None,
        units: str = "mm",
        value_type: str = "rate",
        first_timestep_hours: Optional[float] = None,
        ratio: Optional[float] = None,
        historic: bool = False,
    ) -> "PrecipRasterImportResult":
        """
        Configure NetCDF precipitation and return its verified HDF import result.

        Internal result-bearing core for the public source-specific wrappers.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g., "04")
        netcdf_path : str or Path
            Path to the NetCDF precipitation file. Can be absolute or relative to
            the project folder. The file should be in SHG projection (EPSG:5070)
            for proper import into HEC-RAS.
        interpolation : str, default "Bilinear"
            Spatial interpolation method. Options: "Bilinear", "Nearest"
        ras_object : optional
            Custom RAS object to use instead of the global one
        dataset_name : str, optional
            NetCDF data variable name. If omitted and the NetCDF exists, a
            common precipitation variable name is detected and written to the
            HEC-RAS ``Gridded GDAL Group`` field.
        units : str, default "mm"
            Units of the NetCDF values: ``"mm"`` or ``"in"`` (``"kg/m^2"`` is
            accepted and written as ``"mm"``). HEC-RAS converts from these units to
            the project's, so this must describe the data, not the project - a
            mislabelled source is silently scaled by 25.4.
        value_type : {"rate", "amount", "cumulative"}, default "rate"
            How the NetCDF values are expressed. ``"rate"`` (per hour) is weighted
            by each interval's duration; ``"amount"`` is a depth per interval;
            ``"cumulative"`` is already a running total. For hourly data ``"rate"``
            and ``"amount"`` agree; for any other interval they differ by the
            interval length.
        first_timestep_hours : float, optional
            Duration of the first band's interval, in hours - the import dialog's
            "First Timestep Duration". When omitted the first band is not delivered
            (the dialog default) and a warning reports any non-zero data dropped.
        ratio : float, optional
            Set ``Met BC=Precipitation|Ratio``. HEC-RAS multiplies all
            precipitation by this factor. When omitted, a retained non-unit
            value in either the text or HDF raises before mutation. Pass
            ``historic=True`` (or ``ratio=1.0``) for observed data, or an
            explicit design-storm value to retain an ARF deliberately.
        historic : bool, default False
            Set true for observed or analysis precipitation. This writes 1.0;
            a non-unit ``ratio`` is contradictory and raises.

        Returns
        -------
        PrecipRasterImportResult
            Verified HDF precipitation import details. The function also modifies
            the unsteady text and sidecar HDF in place.

        Raises
        ------
        FileNotFoundError
            The unsteady file or the NetCDF file does not exist.
        ValueError
            Invalid units, value_type, first_timestep_hours, ratio, or NetCDF grid.

        Examples
        --------
        >>> from ras_commander import RasUnsteady, init_ras_project
        >>> init_ras_project("/path/to/project", "7.0")
        >>>
        >>> # Set gridded precipitation from AORC NetCDF
        >>> RasUnsteady.set_gridded_precipitation(
        ...     unsteady_file="04",
        ...     netcdf_path="Precipitation/aorc_april2020_shg.nc",
        ...     historic=True,
        ... )

        Notes
        -----
        - The NetCDF file must be in SHG projection (EPSG:5070) for HEC-RAS import
        - Use PrecipAorc.download() with default settings to create compatible files
        - This function preserves existing DSS configuration but switches source to GDAL
        - The plan file's simulation dates should match the NetCDF time range
        - Precipitation data is automatically imported into the HDF file in the format
          HEC-RAS expects (cumulative totals, flattened grid)

        See Also
        --------
        PrecipAorc.download : Download AORC precipitation data as NetCDF
        HdfProject.get_project_bounds_latlon : Get project bounds for precipitation query
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Resolve unsteady file path
        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError("Cannot resolve unsteady number without an initialized ras_object")
            # It's an unsteady number, resolve to full path
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = ras_obj.project_folder / f"{ras_obj.project_name}.u{unsteady_num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        effective_ratio = RasUnsteady._effective_precipitation_ratio(
            ratio, historic=historic
        )
        RasUnsteady._preflight_gridded_precipitation_request(
            unsteady_path,
            ras_obj,
            ratio=effective_ratio,
            value_type=value_type,
        )

        interpolation = RasUnsteady._normalize_gridded_interpolation(interpolation)

        # Convert netcdf_path to relative path if within project folder
        netcdf_path = Path(netcdf_path)
        if netcdf_path.is_absolute():
            netcdf_full_path = netcdf_path
            try:
                netcdf_rel = netcdf_path.relative_to(ras_obj.project_folder)
                netcdf_str = f".\\{netcdf_rel}".replace("/", "\\")
            except ValueError:
                netcdf_str = str(netcdf_path)
        else:
            netcdf_full_path = ras_obj.project_folder / netcdf_path
            netcdf_str = f".\\{netcdf_path}".replace("/", "\\")

        from .RasPrecipHdf import RasPrecipHdf

        # Validate every input and build the whole payload before the .u## text is
        # touched, so a bad NetCDF cannot leave the model pointing at gridded
        # precipitation with no data behind it.
        units_out = RasPrecipHdf.normalize_units(units)
        RasPrecipHdf.validate_data_type_units("cumulative", units_out)
        if effective_ratio is not None and (
            not np.isfinite(float(effective_ratio)) or float(effective_ratio) <= 0
        ):
            raise ValueError(
                f"ratio must be a positive number, got {effective_ratio!r}"
            )

        payload = RasUnsteady._read_netcdf_precipitation(
            netcdf_full_path, dataset_name, value_type, first_timestep_hours
        )
        RasUnsteady._check_declared_units(payload, units_out, netcdf_full_path)
        if dataset_name is None:
            dataset_name = payload["precip_var"]

        logger.debug(f"Configuring gridded precipitation in {unsteady_path}")
        logger.debug(f"  NetCDF file: {netcdf_str}")
        logger.debug(f"  Interpolation: {interpolation}")
        if dataset_name:
            logger.debug(f"  Dataset: {dataset_name}")

        # Read the file
        with open(unsteady_path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Track what we need to update
        precip_mode_updated = False
        mode_updated = False
        source_updated = False
        source_line = -1
        interp_updated = False
        interp_line = -1
        gdal_filename_updated = False
        gdal_filename_line = -1
        gdal_group_updated = False
        gdal_group_insert_line = -1

        for i, line in enumerate(lines):
            # Enable top-level Meteorological Data precipitation
            if line.startswith("Precipitation Mode="):
                lines[i] = "Precipitation Mode=Enable\n"
                precip_mode_updated = True

            # Ensure the precipitation variable itself is gridded
            elif line.startswith("Met BC=Precipitation|Mode="):
                lines[i] = "Met BC=Precipitation|Mode=Gridded\n"
                mode_updated = True

            # Update Gridded Source to GDAL Raster File(s)
            elif line.startswith("Met BC=Precipitation|Gridded Source="):
                lines[i] = "Met BC=Precipitation|Gridded Source=GDAL Raster File(s)\n"
                source_updated = True
                source_line = i
                logger.debug(f"Updated Gridded Source at line {i+1}")

            # Update or add Gridded Interpolation
            elif line.startswith("Met BC=Precipitation|Gridded Interpolation="):
                lines[i] = f"Met BC=Precipitation|Gridded Interpolation={interpolation}\n"
                interp_updated = True
                interp_line = i
                logger.debug(f"Updated Gridded Interpolation at line {i+1}")

            # Update or track GDAL Filename line
            elif line.startswith("Met BC=Precipitation|Gridded GDAL Filename="):
                lines[i] = f"Met BC=Precipitation|Gridded GDAL Filename={netcdf_str}\n"
                gdal_filename_updated = True
                gdal_filename_line = i + 1
                gdal_group_insert_line = i + 1
                logger.debug(f"Updated GDAL Filename at line {i+1}")

            # Update GDAL Group/Dataset line
            elif line.startswith((
                "Met BC=Precipitation|Gridded GDAL Group=",
                "Met BC=Precipitation|Gridded GDAL Datasetname=",
            )):
                if dataset_name:
                    lines[i] = f"Met BC=Precipitation|Gridded GDAL Group={dataset_name}\n"
                gdal_group_updated = True
                logger.debug(f"Updated GDAL Group at line {i+1}")

            # Track location after DSS Pathname for inserting GDAL Filename if needed
            elif line.startswith("Met BC=Precipitation|Gridded DSS Pathname="):
                gdal_filename_line = i + 1

        # If Interpolation line didn't exist, insert it after Gridded Source
        if not interp_updated and source_line >= 0:
            lines.insert(source_line + 1, f"Met BC=Precipitation|Gridded Interpolation={interpolation}\n")
            interp_updated = True
            interp_line = source_line + 1
            # Adjust line numbers for subsequent inserts
            if gdal_filename_line > source_line:
                gdal_filename_line += 1
            logger.debug(f"Inserted Gridded Interpolation at line {source_line+2}")

        # If GDAL Filename line didn't exist, insert it after the GDAL source
        # block. Empty GUI GDAL fixtures do not have DSS pathname lines, so
        # that older insertion anchor is optional.
        if not gdal_filename_updated and gdal_filename_line > 0:
            lines.insert(gdal_filename_line, f"Met BC=Precipitation|Gridded GDAL Filename={netcdf_str}\n")
            gdal_filename_updated = True
            gdal_group_insert_line = gdal_filename_line + 1
            logger.debug(f"Inserted GDAL Filename at line {gdal_filename_line+1}")
            if interp_line >= gdal_filename_line:
                interp_line += 1
        elif not gdal_filename_updated:
            insert_after = interp_line if interp_line >= 0 else source_line
            if insert_after >= 0:
                gdal_filename_line = insert_after + 1
                lines.insert(gdal_filename_line, f"Met BC=Precipitation|Gridded GDAL Filename={netcdf_str}\n")
                gdal_filename_updated = True
                gdal_group_insert_line = gdal_filename_line + 1
                logger.debug(f"Inserted GDAL Filename at line {gdal_filename_line+1}")

        if dataset_name and not gdal_group_updated:
            insert_at = gdal_group_insert_line if gdal_filename_updated else -1
            if insert_at > 0:
                lines.insert(insert_at, f"Met BC=Precipitation|Gridded GDAL Group={dataset_name}\n")
                gdal_group_updated = True
                logger.debug(f"Inserted GDAL Group at line {insert_at+1}")

        # Some older/minimal unsteady files omit the meteorologic
        # precipitation block entirely. Create only the missing managed keys
        # instead of warning after a successful configuration request.
        if not precip_mode_updated:
            insert_at = RasUnsteady._get_default_met_insert_index(lines)
            lines.insert(insert_at, "Precipitation Mode=Enable\n")
            precip_mode_updated = True

        if not mode_updated:
            insert_at = next(
                (
                    i + 1
                    for i, line in enumerate(lines)
                    if line.startswith("Precipitation Mode=")
                ),
                RasUnsteady._get_default_met_insert_index(lines),
            )
            lines.insert(insert_at, "Met BC=Precipitation|Mode=Gridded\n")
            mode_updated = True

        if not source_updated:
            insert_at = next(
                (
                    i + 1
                    for i, line in enumerate(lines)
                    if line.startswith("Met BC=Precipitation|Mode=")
                ),
                RasUnsteady._get_default_met_insert_index(lines),
            )
            lines.insert(
                insert_at,
                "Met BC=Precipitation|Gridded Source=GDAL Raster File(s)\n",
            )
            source_updated = True

        if not interp_updated:
            insert_at = next(
                (
                    i + 1
                    for i, line in enumerate(lines)
                    if line.startswith("Met BC=Precipitation|Gridded Source=")
                ),
                RasUnsteady._get_default_met_insert_index(lines),
            )
            lines.insert(
                insert_at,
                f"Met BC=Precipitation|Gridded Interpolation={interpolation}\n",
            )
            interp_updated = True

        if not gdal_filename_updated:
            insert_at = next(
                (
                    i + 1
                    for i, line in enumerate(lines)
                    if line.startswith("Met BC=Precipitation|Gridded Interpolation=")
                ),
                next(
                    (
                        i + 1
                        for i, line in enumerate(lines)
                        if line.startswith("Met BC=Precipitation|Gridded Source=")
                    ),
                    RasUnsteady._get_default_met_insert_index(lines),
                ),
            )
            lines.insert(
                insert_at,
                f"Met BC=Precipitation|Gridded GDAL Filename={netcdf_str}\n",
            )
            gdal_filename_updated = True

        if dataset_name and not gdal_group_updated:
            insert_at = next(
                (
                    i + 1
                    for i, line in enumerate(lines)
                    if line.startswith("Met BC=Precipitation|Gridded GDAL Filename=")
                ),
                RasUnsteady._get_default_met_insert_index(lines),
            )
            lines.insert(
                insert_at,
                f"Met BC=Precipitation|Gridded GDAL Group={dataset_name}\n",
            )
            gdal_group_updated = True

        RasUnsteady._apply_precipitation_ratio_line(
            lines, effective_ratio, unsteady_path, historic=historic
        )
        lines, completed_modes = RasUnsteady._complete_gridded_meteorology_block(
            lines
        )

        # Write the payload before the text. HEC-RAS rebuilds the rest of the
        # .u##.hdf from the text on its next save and copies this payload forward,
        # so a missing file is created. If the HDF cannot be written (held open by
        # RAS Mapper, corrupt, permissions) this raises with the .u## untouched,
        # rather than leaving the model configured for gridded rain with no data.
        hdf_path = Path(str(unsteady_path) + '.hdf')
        if not hdf_path.exists():
            logger.info(f"Creating {hdf_path.name} to hold the imported precipitation payload")
        import_result = RasUnsteady._write_precipitation_hdf(
            hdf_path=hdf_path,
            payload=payload,
            netcdf_rel_path=netcdf_str,
            interpolation=interpolation,
            units=units_out,
            ratio=effective_ratio,
            historic=historic,
            text_ratio_prepared=True,
        )

        # Write the updated file
        _write_ras_text(
            unsteady_path, "".join(lines), encoding="utf-8", errors="replace"
        )

        if completed_modes:
            logger.info(
                "Completed required gridded meteorology modes in %s: %s",
                unsteady_path.name,
                ", ".join(completed_modes),
            )

        dataset_suffix = f", dataset={dataset_name}" if dataset_name else ""
        logger.info(
            f"Configured gridded precipitation in {unsteady_path.name}: "
            f"source={netcdf_str}, interpolation={interpolation}{dataset_suffix}"
        )
        logger.debug(f"Gridded precipitation configuration path: {unsteady_path}")
        return import_result

    @staticmethod
    @log_call
    def set_gridded_precipitation_geotiff(
        unsteady_file: Union[str, Path],
        geotiff_paths: Union[str, Path, Sequence[Union[str, Path]]],
        *,
        timestamps: Sequence[Any],
        units: str,
        value_type: str,
        first_timestep_hours: Optional[float] = None,
        bands: Optional[Union[Sequence[int], Sequence[Sequence[int]]]] = None,
        source_timezone: Optional[str] = None,
        model_timezone: Optional[str] = None,
        interpolation: str = "Bilinear",
        ratio: Optional[float] = None,
        historic: bool = False,
        nodata_policy: str = "error",
        cache_path: Optional[Union[str, Path]] = None,
        cache_policy: str = "reuse",
        ras_object: Optional[Any] = None,
    ) -> "GriddedPrecipitationImportResult":
        """Configure gridded precipitation directly from GeoTIFF input.

        GeoTIFF is a ras-commander ingestion format, not a native HEC-RAS
        precipitation source. The input is validated and normalized into a
        content-addressed project-local NetCDF, then that durable NetCDF and the
        equivalent native HDF payload are configured together. Later HEC-RAS
        saves and preprocessing therefore retain a vendor-supported GDAL source.
        The required evapotranspiration, air-density, and air-pressure mode
        records are completed without replacing explicit nonblank choices.

        A single GeoTIFF may contain one or more selected bands. A sequence uses
        one band per file by default; pass one common band list or one band list
        per file for multiband sequences. Timestamps and units are always
        explicit; filenames and non-standard TIFF tags are never used to guess
        time. Amount and rate timestamps are interval-ending; the selected
        first-timestep duration places the start of the first interval.

        Parameters
        ----------
        unsteady_file : str or Path
            Unsteady-flow number or path.
        geotiff_paths : path or sequence of paths
            One multiband GeoTIFF, or a sequence of single-band GeoTIFFs.
        timestamps : sequence
            One explicit timestamp per selected band, strictly increasing.
        units : str
            Source depth units, normally ``"mm"`` or ``"in"``.
        value_type : {"rate", "amount", "cumulative"}
            Temporal meaning of each input band.
        first_timestep_hours : float, optional
            Required for a nonzero first rate/amount frame so it is not dropped.
        bands : sequence of int or sequence of sequences, optional
            Selected bands applied to every file, or one selection per file.
        source_timezone, model_timezone : str, optional
            Explicit timezone localization/conversion before writing the
            timezone-naive timestamps HEC-RAS uses.
        interpolation : {"Nearest", "Bilinear"}
            HEC-RAS spatial interpolation method.
        ratio : float, optional
            HEC-RAS precipitation multiplier. Non-unit values for observed
            precipitation are rejected when ``historic=True``. Omitting this
            value rejects a retained non-unit text or HDF ratio.
        historic : bool, default False
            Reset the text and HDF ratio to 1.0 for observed or analysis
            precipitation.
        nodata_policy : {"error", "zero"}, default "error"
            Fail on NoData by default; ``"zero"`` explicitly treats it as dry.
        cache_path : str or Path, optional
            Persistent NetCDF destination. The default is a semantic-hash path
            below ``Precipitation/_ras_commander_cache`` in the project.
        cache_policy : {"reuse", "refresh", "error"}, default "reuse"
            Existing-cache behavior.
        ras_object : optional
            Custom initialized RAS project.

        Returns
        -------
        GriddedPrecipitationImportResult
            Source hashes, persistent cache identity, HDF import result, grid,
            timestamps, units, and NoData audit information.
        """
        from .precip.RasPrecipGrid import (
            GriddedPrecipitationImportResult,
            RasPrecipGrid,
        )

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = (
                Path(ras_obj.project_folder)
                / f"{ras_obj.project_name}.u{unsteady_num}"
            )
        else:
            unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        effective_ratio = RasUnsteady._effective_precipitation_ratio(
            ratio, historic=historic
        )
        capabilities = RasUnsteady._preflight_gridded_precipitation_request(
            unsteady_path,
            ras_obj,
            ratio=effective_ratio,
            value_type=value_type,
        )
        interpolation = RasUnsteady._normalize_gridded_interpolation(interpolation)
        cube = RasPrecipGrid.from_geotiff(
            geotiff_paths,
            timestamps=timestamps,
            units=units,
            value_type=value_type,
            first_timestep_hours=first_timestep_hours,
            bands=bands,
            source_timezone=source_timezone,
            model_timezone=model_timezone,
            nodata_policy=nodata_policy,
        )

        if cache_path is None:
            resolved_cache = RasPrecipGrid.default_cache_path(
                cube, Path(ras_obj.project_folder)
            )
        else:
            resolved_cache = Path(cache_path)
            if not resolved_cache.is_absolute():
                resolved_cache = Path(ras_obj.project_folder) / resolved_cache
        cache_result = RasPrecipGrid.to_ras_netcdf(
            cube,
            resolved_cache,
            cache_policy=cache_policy,
        )

        hdf_result = RasUnsteady._set_gridded_precipitation_with_result(
            unsteady_file=unsteady_file,
            netcdf_path=cache_result.path,
            interpolation=interpolation,
            ras_object=ras_obj,
            dataset_name="precipitation",
            units=cube.units,
            value_type="cumulative",
            first_timestep_hours=None,
            ratio=effective_ratio,
            historic=historic,
        )
        return GriddedPrecipitationImportResult(
            source_format="geotiff",
            source_paths=cube.source_paths,
            source_hashes=cube.source_hashes,
            selected_bands=cube.selected_bands,
            cache_path=cache_result.path,
            cache_hash=cache_result.content_hash,
            cache_reused=cache_result.reused,
            hdf_result=hdf_result,
            hec_ras_version=(capabilities.version if capabilities else None),
            selected_route="translated_netcdf_with_native_hdf",
            route_qualification=(
                capabilities.qualification_for(
                    "geotiff", route="translated_netcdf_with_native_hdf"
                )
                if capabilities
                else "inconclusive"
            ),
            shape=tuple(cube.values.shape),
            timestamps=cube.timestamps,
            crs_wkt=cube.crs_wkt,
            transform=cube.transform,
            units=cube.units,
            value_type=cube.source_value_type,
            nodata_policy=cube.nodata_policy,
            nodata_count=cube.nodata_count,
        )

    @staticmethod
    @log_call
    def set_gridded_precipitation_grib(
        unsteady_file: Union[str, Path],
        grib_paths: Union[str, Path, Sequence[Union[str, Path]]],
        *,
        timestamps: Sequence[Any],
        units: str,
        value_type: str,
        first_timestep_hours: Optional[float] = None,
        bands: Optional[Union[Sequence[int], Sequence[Sequence[int]]]] = None,
        source_timezone: Optional[str] = None,
        model_timezone: Optional[str] = None,
        interpolation: str = "Bilinear",
        ratio: Optional[float] = None,
        historic: bool = False,
        nodata_policy: str = "error",
        cache_path: Optional[Union[str, Path]] = None,
        cache_policy: str = "reuse",
        ras_object: Optional[Any] = None,
    ) -> "GriddedPrecipitationImportResult":
        """Configure projected GRIB/GRIB2 precipitation through a durable NetCDF.

        Raster bands are read through GDAL/rasterio with caller-supplied
        interval-ending timestamps (for amounts/rates), depth units, and
        temporal semantics. The normalized cumulative
        cube is cached as HEC-RAS-compatible NetCDF and materialized into the
        unsteady HDF. This is also the safe route for GRIB encodings that GDAL
        can read but HEC-RAS cannot import directly.

        WPC QPF GRIB2 remains a vendor-known special case through HEC-RAS 7.0.1.
        If the local GDAL stack cannot decode it, convert it to DSS with
        HEC-Vortex or HEC-MetVue and use
        :meth:`configure_gridded_dss_precipitation`.

        Set ``historic=True`` for observed or analysis precipitation to write a
        unit ratio. A retained non-unit text or HDF ratio requires an explicit
        design choice, and a non-unit ratio with ``historic=True`` raises.
        """
        from .precip.RasPrecipGrid import (
            GriddedPrecipitationImportResult,
            RasPrecipGrid,
        )

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = (
                Path(ras_obj.project_folder)
                / f"{ras_obj.project_name}.u{unsteady_num}"
            )
        else:
            unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")
        effective_ratio = RasUnsteady._effective_precipitation_ratio(
            ratio, historic=historic
        )
        capabilities = RasUnsteady._preflight_gridded_precipitation_request(
            unsteady_path,
            ras_obj,
            ratio=effective_ratio,
            value_type=value_type,
        )
        interpolation = RasUnsteady._normalize_gridded_interpolation(interpolation)
        cube = RasPrecipGrid.from_grib(
            grib_paths,
            timestamps=timestamps,
            units=units,
            value_type=value_type,
            first_timestep_hours=first_timestep_hours,
            bands=bands,
            source_timezone=source_timezone,
            model_timezone=model_timezone,
            nodata_policy=nodata_policy,
        )
        if cache_path is None:
            resolved_cache = RasPrecipGrid.default_cache_path(
                cube, Path(ras_obj.project_folder)
            )
        else:
            resolved_cache = Path(cache_path)
            if not resolved_cache.is_absolute():
                resolved_cache = Path(ras_obj.project_folder) / resolved_cache
        cache_result = RasPrecipGrid.to_ras_netcdf(
            cube,
            resolved_cache,
            cache_policy=cache_policy,
        )
        hdf_result = RasUnsteady._set_gridded_precipitation_with_result(
            unsteady_file=unsteady_file,
            netcdf_path=cache_result.path,
            interpolation=interpolation,
            ras_object=ras_obj,
            dataset_name="precipitation",
            units=cube.units,
            value_type="cumulative",
            ratio=effective_ratio,
            historic=historic,
        )
        return GriddedPrecipitationImportResult(
            source_format="grib",
            source_paths=cube.source_paths,
            source_hashes=cube.source_hashes,
            selected_bands=cube.selected_bands,
            cache_path=cache_result.path,
            cache_hash=cache_result.content_hash,
            cache_reused=cache_result.reused,
            hdf_result=hdf_result,
            hec_ras_version=(capabilities.version if capabilities else None),
            selected_route="translated_netcdf_with_native_hdf",
            route_qualification=(
                capabilities.qualification_for(
                    "grib", route="translated_netcdf_with_native_hdf"
                )
                if capabilities
                else "inconclusive"
            ),
            shape=tuple(cube.values.shape),
            timestamps=cube.timestamps,
            crs_wkt=cube.crs_wkt,
            transform=cube.transform,
            units=cube.units,
            value_type=cube.source_value_type,
            nodata_policy=cube.nodata_policy,
            nodata_count=cube.nodata_count,
        )

    @staticmethod
    def _apply_precipitation_ratio_line(
        lines: List[str],
        ratio: Optional[float],
        unsteady_path: Path,
        *,
        historic: bool = False,
    ) -> None:
        """
        Set, or check, ``Met BC=Precipitation|Ratio=`` in unsteady file lines.

        Supported HEC-RAS releases multiply precipitation by this ratio and
        regenerates the HDF attribute from this line on save. When ``ratio`` is
        None the line is left alone, but a value other than 1 is reported, because
        it silently scales whatever precipitation is imported. Historic callers
        pass 1.0, and a retained non-unit value is reported before replacement.
        """
        prefix = "Met BC=Precipitation|Ratio="
        ratio_idx = next(
            (i for i, line in enumerate(lines) if line.startswith(prefix)), -1
        )

        if ratio is None:
            if ratio_idx >= 0:
                raw_value = lines[ratio_idx][len(prefix):].strip()
                try:
                    existing = float(raw_value) if raw_value else 1.0
                except ValueError:
                    logger.warning(
                        f"Unparseable precipitation ratio {raw_value!r} in {unsteady_path.name}"
                    )
                    return
                if not np.isclose(existing, 1.0):
                    logger.warning(
                        f"{unsteady_path.name} has precipitation Ratio={raw_value}; HEC-RAS "
                        f"scales imported precipitation by this factor. Pass ratio=1.0 to "
                        f"deliver the data unscaled."
                    )
            return

        newline = RasUnsteady._detect_line_ending(lines)
        new_line = (
            f"{prefix}{RasUnsteady._format_met_float(float(ratio))}{newline}"
        )
        if ratio_idx >= 0:
            if historic:
                raw_value = lines[ratio_idx][len(prefix):].strip()
                try:
                    existing = float(raw_value) if raw_value else 1.0
                except ValueError:
                    logger.warning(
                        "%s has an unparseable precipitation Ratio=%r; resetting "
                        "historic precipitation to Ratio=%s",
                        unsteady_path.name,
                        raw_value,
                        RasUnsteady._format_met_float(float(ratio)),
                    )
                else:
                    if not np.isclose(existing, float(ratio)):
                        logger.warning(
                            "%s has precipitation Ratio=%s; resetting historic "
                            "precipitation to Ratio=%s",
                            unsteady_path.name,
                            raw_value,
                            RasUnsteady._format_met_float(float(ratio)),
                        )
            lines[ratio_idx] = new_line
            return
        anchor = next(
            (i for i, line in enumerate(lines)
             if line.startswith("Met BC=Precipitation|Expanded View=")),
            next(
                (i for i, line in enumerate(lines)
                 if line.startswith("Met BC=Precipitation|Mode=")),
                -1,
            ),
        )
        insert_at = anchor + 1 if anchor >= 0 else RasUnsteady._get_default_met_insert_index(lines)
        lines.insert(insert_at, new_line)

    @staticmethod
    def _format_met_float(value: Optional[float]) -> str:
        """Format optional floats for ras-commander-authored meteorological metadata."""
        if value is None:
            return ""
        if pd.isna(value):
            return ""
        formatted = f"{float(value):.8f}".rstrip("0").rstrip(".")
        return "0" if formatted in ("", "-0") else formatted

    @staticmethod
    def _parse_met_float(value: str) -> float:
        """Parse optional floats from meteorological metadata."""
        text = value.strip()
        if not text:
            return np.nan
        return float(text)

    @staticmethod
    def _validate_station_name(name: str) -> str:
        """Validate and normalize a meteorological station name."""
        station_name = str(name).strip()
        if not station_name:
            raise ValueError("Meteorological station name cannot be blank")
        if any(char in station_name for char in [",", "\r", "\n", "="]):
            raise ValueError("Meteorological station name cannot contain comma, newline, or equals characters")
        return station_name

    @staticmethod
    def _meteorological_station_lines(
        name: str,
        x: float,
        y: float,
        longitude: Optional[float] = None,
        latitude: Optional[float] = None,
        height_m: Optional[float] = None
    ) -> List[str]:
        """Build native HEC-RAS meteorological station metadata lines."""
        station_name = RasUnsteady._validate_station_name(name)
        return [
            f"Met Station Name={station_name}\n",
            f"Met Station Gauge Height={RasUnsteady._format_met_float(height_m)}\n",
            (
                "Met Station LL="
                f"{RasUnsteady._format_met_float(longitude)},{RasUnsteady._format_met_float(latitude)}\n"
            ),
            f"Met Station XY={RasUnsteady._format_met_float(x)},{RasUnsteady._format_met_float(y)}\n",
        ]

    @staticmethod
    def _parse_meteorological_station_line(line: str, line_number: int, unsteady_path: Path) -> Optional[Dict[str, Any]]:
        """Parse a legacy single-line ras-commander meteorological station line."""
        if line.startswith("Met Station="):
            raw_value = line.split("=", 1)[1].strip()
        elif line.startswith("Meteorological Station="):
            raw_value = line.split("=", 1)[1].strip()
        else:
            return None

        parts = [part.strip() for part in raw_value.split(",")]
        if len(parts) < 3:
            logger.warning(f"Skipping malformed meteorological station line {line_number}: {line.strip()}")
            return None

        while len(parts) < 6:
            parts.append("")

        return {
            "name": parts[0],
            "x": RasUnsteady._parse_met_float(parts[1]),
            "y": RasUnsteady._parse_met_float(parts[2]),
            "longitude": RasUnsteady._parse_met_float(parts[3]),
            "latitude": RasUnsteady._parse_met_float(parts[4]),
            "height_m": RasUnsteady._parse_met_float(parts[5]),
            "line_number": line_number,
            "unsteady_file": str(unsteady_path),
        }

    @staticmethod
    def _parse_native_meteorological_stations(lines: List[str], unsteady_path: Path) -> List[Dict[str, Any]]:
        """Parse native HEC-RAS meteorological station line groups."""
        records = []
        name_prefix = "Met Station Name="
        height_prefix = "Met Station Gauge Height="
        ll_prefix = "Met Station LL="
        xy_prefix = "Met Station XY="
        station_prefixes = (name_prefix, height_prefix, ll_prefix, xy_prefix)
        stop_prefixes = (
            "Met Point Raster Parameters=",
            "Precipitation Mode=",
            "Wind Mode=",
            "Air Density Mode=",
            "Wave Mode=",
            "Met BC=",
        )

        i = 0
        while i < len(lines):
            line = lines[i]
            if not line.startswith(name_prefix):
                i += 1
                continue

            station_name = line[len(name_prefix):].strip()
            record: Dict[str, Any] = {
                "name": station_name,
                "x": np.nan,
                "y": np.nan,
                "longitude": np.nan,
                "latitude": np.nan,
                "height_m": np.nan,
                "line_number": i + 1,
                "unsteady_file": str(unsteady_path),
            }

            j = i + 1
            while j < len(lines):
                current_line = lines[j]
                if current_line.startswith(name_prefix):
                    break
                if current_line.startswith(height_prefix):
                    record["height_m"] = RasUnsteady._parse_met_float(current_line[len(height_prefix):])
                elif current_line.startswith(ll_prefix):
                    parts = [part.strip() for part in current_line[len(ll_prefix):].split(",")]
                    if len(parts) >= 2:
                        record["longitude"] = RasUnsteady._parse_met_float(parts[0])
                        record["latitude"] = RasUnsteady._parse_met_float(parts[1])
                elif current_line.startswith(xy_prefix):
                    parts = [part.strip() for part in current_line[len(xy_prefix):].split(",")]
                    if len(parts) >= 2:
                        record["x"] = RasUnsteady._parse_met_float(parts[0])
                        record["y"] = RasUnsteady._parse_met_float(parts[1])
                elif current_line.startswith(stop_prefixes):
                    break
                elif current_line.startswith("Met Station") and not current_line.startswith(station_prefixes):
                    break
                j += 1

            records.append(record)
            i = j

        return records

    @staticmethod
    def _remove_meteorological_station_block(lines: List[str], station_name: str) -> List[str]:
        """Remove native or legacy station metadata for a station name."""
        name_prefix = "Met Station Name="
        native_station_prefixes = (
            "Met Station Gauge Height=",
            "Met Station LL=",
            "Met Station XY=",
        )
        normalized_name = station_name.lower()
        cleaned_lines: List[str] = []
        i = 0

        while i < len(lines):
            line = lines[i]
            if line.startswith(name_prefix) and line[len(name_prefix):].strip().lower() == normalized_name:
                i += 1
                while i < len(lines) and lines[i].startswith(native_station_prefixes):
                    i += 1
                continue

            parsed_legacy = RasUnsteady._parse_meteorological_station_line(line, i + 1, Path(""))
            if parsed_legacy is not None and parsed_legacy["name"].lower() == normalized_name:
                i += 1
                continue

            cleaned_lines.append(line)
            i += 1

        return cleaned_lines

    @staticmethod
    def _find_station_insert_index(lines: List[str]) -> int:
        """Find the native HEC-RAS insertion location for station metadata."""
        last_station_line = -1
        for i, line in enumerate(lines):
            if line.startswith((
                "Met Station Name=",
                "Met Station Gauge Height=",
                "Met Station LL=",
                "Met Station XY=",
            )):
                last_station_line = i
        if last_station_line >= 0:
            return last_station_line + 1

        for i, line in enumerate(lines):
            if line.startswith("Met Point Raster Parameters="):
                return i
        for i, line in enumerate(lines):
            if line.startswith("Precipitation Mode="):
                return i
        for i, line in enumerate(lines):
            if line.startswith("Met BC="):
                return i
        return len(lines)

    @staticmethod
    def _find_met_insert_index(lines: List[str]) -> int:
        """Find a stable insertion location for meteorological boundary metadata."""
        for i, line in enumerate(lines):
            if line.startswith("Met Point Raster Parameters="):
                return i + 1
        for i, line in enumerate(lines):
            if line.startswith("Precipitation Mode="):
                return i
        for i, line in enumerate(lines):
            if line.startswith("Met BC="):
                return i
        return len(lines)

    @staticmethod
    def _set_met_bc_line(lines: List[str], met_type: str, setting: str, value: str) -> None:
        """Update or insert a meteorological boundary condition setting."""
        prefix = f"Met BC={met_type}|{setting}="
        for i, line in enumerate(lines):
            if line.startswith(prefix):
                lines[i] = f"{prefix}{value}\n"
                return

        insert_idx = len(lines)
        for i, line in enumerate(lines):
            if line.startswith(f"Met BC={met_type}|"):
                insert_idx = i + 1
        lines.insert(insert_idx, f"{prefix}{value}\n")

    @staticmethod
    def _get_met_bc_value(lines: List[str], met_type: str, setting: str) -> Optional[str]:
        """Get a meteorological boundary condition setting value."""
        prefix = f"Met BC={met_type}|{setting}="
        for line in lines:
            if line.startswith(prefix):
                return line[len(prefix):].strip()
        return None

    @staticmethod
    def _format_interval_from_hours(interval_hours: float) -> str:
        """Convert a numeric interval in hours to a HEC-RAS interval string."""
        interval_hours = float(interval_hours)
        if interval_hours <= 0:
            raise ValueError("Time interval must be positive")

        rounded_hours = round(interval_hours)
        if interval_hours >= 1.0 and abs(interval_hours - rounded_hours) < 1e-9:
            return f"{int(rounded_hours)}HOUR"

        interval_minutes = round(interval_hours * 60.0)
        if interval_minutes <= 0:
            raise ValueError("Time interval must be at least one minute")
        if abs(interval_hours - (interval_minutes / 60.0)) > 1e-6:
            raise ValueError("Time interval must resolve to whole minutes")
        return f"{int(interval_minutes)}MIN"

    @staticmethod
    def _detect_et_value_column(et_df: pd.DataFrame, value_column: Optional[str]) -> str:
        """Detect the value column for point ET input."""
        if value_column is not None:
            if value_column not in et_df.columns:
                raise ValueError(f"ET value column not found: {value_column}")
            return value_column

        candidates = [
            "evapotranspiration",
            "potential_evapotranspiration",
            "potential_et",
            "pet",
            "et",
            "value",
        ]
        lower_to_column = {str(column).lower(): column for column in et_df.columns}
        for candidate in candidates:
            if candidate in lower_to_column:
                return lower_to_column[candidate]

        numeric_columns = [
            column for column in et_df.columns
            if pd.api.types.is_numeric_dtype(et_df[column]) and str(column).lower() != "hour"
        ]
        if len(numeric_columns) == 1:
            return numeric_columns[0]

        raise ValueError(
            "Could not detect ET value column. Pass value_column or use one of: "
            "evapotranspiration, potential_evapotranspiration, potential_et, pet, et, value"
        )

    @staticmethod
    def _detect_et_times(
        et_df: pd.DataFrame,
        time_column: Optional[str]
    ) -> Tuple[np.ndarray, str, Optional[str]]:
        """Return elapsed hours, interval string, and optional start timestamp."""
        if time_column is not None:
            if time_column == "index":
                raw_times = et_df.index
            elif time_column in et_df.columns:
                raw_times = et_df[time_column]
            else:
                raise ValueError(f"ET time column not found: {time_column}")
            timestamps = pd.to_datetime(raw_times, errors="raise")
        elif isinstance(et_df.index, pd.DatetimeIndex):
            timestamps = pd.to_datetime(et_df.index, errors="raise")
        elif "hour" in et_df.columns:
            hours = pd.to_numeric(et_df["hour"], errors="raise").to_numpy(dtype=float)
            diffs = np.diff(hours)
            if len(diffs) == 0:
                raise ValueError("ET DataFrame must have at least 2 rows to determine interval")
            if np.any(diffs <= 0):
                raise ValueError("ET hour values must be strictly increasing")
            interval_hours = float(diffs[0])
            if np.max(np.abs(diffs - interval_hours)) > 1e-9:
                raise ValueError("ET hour values must have a uniform interval")
            return hours, RasUnsteady._format_interval_from_hours(interval_hours), None
        else:
            candidate_columns = ["datetime", "date_time", "timestamp", "time", "date"]
            lower_to_column = {str(column).lower(): column for column in et_df.columns}
            timestamp_column = None
            for candidate in candidate_columns:
                if candidate in lower_to_column:
                    timestamp_column = lower_to_column[candidate]
                    break
            if timestamp_column is None:
                raise ValueError(
                    "ET DataFrame must have a DatetimeIndex, a time_column, a datetime/time column, or an hour column"
                )
            timestamps = pd.to_datetime(et_df[timestamp_column], errors="raise")

        timestamp_series = pd.Series(timestamps)
        if len(timestamp_series) < 2:
            raise ValueError("ET DataFrame must have at least 2 rows to determine interval")
        if timestamp_series.isna().any():
            raise ValueError("ET timestamps cannot contain null values")

        diffs = timestamp_series.diff().dropna().dt.total_seconds().to_numpy(dtype=float) / 3600.0
        if np.any(diffs <= 0):
            raise ValueError("ET timestamps must be strictly increasing")
        interval_hours = float(diffs[0])
        if np.max(np.abs(diffs - interval_hours)) > 1e-9:
            raise ValueError("ET timestamps must have a uniform interval")

        elapsed_hours = (
            (timestamp_series - timestamp_series.iloc[0]).dt.total_seconds().to_numpy(dtype=float) / 3600.0
        )
        start_time = timestamp_series.iloc[0].strftime("%Y-%m-%d %H:%M:%S")
        return elapsed_hours, RasUnsteady._format_interval_from_hours(interval_hours), start_time

    @staticmethod
    def _normalise_point_et_dataframe(
        et_df: pd.DataFrame,
        value_column: Optional[str],
        time_column: Optional[str]
    ) -> Tuple[np.ndarray, np.ndarray, str, Optional[str]]:
        """Validate and normalize point ET input to hours, values, interval, and start time."""
        if not isinstance(et_df, pd.DataFrame):
            raise TypeError("et_df must be a pandas DataFrame")
        if len(et_df) < 2:
            raise ValueError("ET DataFrame must have at least 2 rows")

        detected_value_column = RasUnsteady._detect_et_value_column(et_df, value_column)
        values = pd.to_numeric(et_df[detected_value_column], errors="raise").to_numpy(dtype=float)
        if np.any(pd.isna(values)):
            raise ValueError("ET values cannot contain null values")

        hours, interval_str, start_time = RasUnsteady._detect_et_times(et_df, time_column)
        if len(hours) != len(values):
            raise ValueError("ET time and value arrays must have the same length")
        return hours, values, interval_str, start_time

    @staticmethod
    def _format_point_et_values(hours: np.ndarray, values: np.ndarray) -> List[str]:
        """Format point ET elapsed-hour/value pairs as chunked metadata lines."""
        paired_values: List[float] = []
        for hour, value in zip(hours, values):
            paired_values.append(float(hour))
            paired_values.append(float(value))

        formatted_lines = []
        for i in range(0, len(paired_values), 20):
            chunk = paired_values[i:i + 20]
            chunk_text = ",".join(RasUnsteady._format_met_float(value) for value in chunk)
            formatted_lines.append(f"Met BC=Evapotranspiration|Point Time Series Values={chunk_text}\n")
        return formatted_lines

    @staticmethod
    def _remove_point_et_block(lines: List[str], station_name: str) -> List[str]:
        """Remove an existing ras-commander-authored point ET block for a station."""
        start_prefix = "Met BC=Evapotranspiration|Point Time Series="
        end_prefix = "Met BC=Evapotranspiration|Point Time Series End="
        normalized_name = station_name.lower()
        cleaned_lines: List[str] = []
        i = 0

        while i < len(lines):
            line = lines[i]
            if line.startswith(start_prefix):
                existing_name = line[len(start_prefix):].strip()
                if existing_name.lower() == normalized_name:
                    i += 1
                    while i < len(lines):
                        if lines[i].startswith(end_prefix):
                            i += 1
                            break
                        if lines[i].startswith(start_prefix):
                            break
                        i += 1
                    continue
            cleaned_lines.append(line)
            i += 1

        return cleaned_lines

    @staticmethod
    def _insert_point_et_block(lines: List[str], block_lines: List[str]) -> None:
        """Insert point ET block after the Evapotranspiration Met BC settings."""
        insert_idx = -1
        for i, line in enumerate(lines):
            if line.startswith("Met BC=Evapotranspiration|"):
                insert_idx = i + 1
        if insert_idx < 0:
            insert_idx = RasUnsteady._find_met_insert_index(lines)
        lines[insert_idx:insert_idx] = block_lines

    @staticmethod
    @log_call
    def set_meteorological_station(
        unsteady_file: Union[str, Path],
        name: str,
        x: float,
        y: float,
        longitude: Optional[float] = None,
        latitude: Optional[float] = None,
        height_m: Optional[float] = None,
        ras_object: Optional[Any] = None
    ) -> None:
        """
        Create or update a meteorological station definition in an unsteady flow file.

        This writes the native HEC-RAS station metadata lines alongside the
        meteorological block. Existing precipitation settings are not modified.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g., "01").
        name : str
            Meteorological station name.
        x, y : float
            Project coordinates for the station.
        longitude, latitude : float, optional
            Geographic coordinates for the station.
        height_m : float, optional
            Station height in meters. HEC-RAS requires this for wind, but not ET.
        ras_object : optional
            Custom RAS object to use instead of the global one.
        """
        station_name = RasUnsteady._validate_station_name(name)
        unsteady_path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        station_lines = RasUnsteady._meteorological_station_lines(
            name=station_name,
            x=x,
            y=y,
            longitude=longitude,
            latitude=latitude,
            height_m=height_m,
        )

        lines = RasUnsteady._remove_meteorological_station_block(lines, station_name)
        insert_idx = RasUnsteady._find_station_insert_index(lines)
        lines[insert_idx:insert_idx] = station_lines

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        logger.info(f"Updated meteorological station '{station_name}' in {unsteady_path.name}")
        logger.debug(f"Meteorological station update path: {unsteady_path}")

    @staticmethod
    @log_call
    def get_meteorological_stations(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Parse meteorological station definitions from an unsteady flow file.

        Returns
        -------
        pandas.DataFrame
            Columns: name, x, y, longitude, latitude, height_m, line_number,
            unsteady_file.
        """
        unsteady_path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        records = RasUnsteady._parse_native_meteorological_stations(lines, unsteady_path)
        native_names = {record["name"].lower() for record in records}
        for i, line in enumerate(lines, start=1):
            parsed = RasUnsteady._parse_meteorological_station_line(line, i, unsteady_path)
            if parsed is not None and parsed["name"].lower() not in native_names:
                records.append(parsed)

        columns = ["name", "x", "y", "longitude", "latitude", "height_m", "line_number", "unsteady_file"]
        return pd.DataFrame(records, columns=columns)

    @staticmethod
    @log_call
    def set_point_evapotranspiration(
        unsteady_file: Union[str, Path],
        station_name: str,
        et_df: pd.DataFrame,
        value_column: Optional[str] = None,
        time_column: Optional[str] = None,
        units: str = "mm/day",
        interpolation: str = "Nearest",
        x: Optional[float] = None,
        y: Optional[float] = None,
        longitude: Optional[float] = None,
        latitude: Optional[float] = None,
        height_m: Optional[float] = None,
        ras_object: Optional[Any] = None
    ) -> None:
        """
        Set point evapotranspiration mode and write station time-series data.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g., "01").
        station_name : str
            Meteorological station name used by the ET time series.
        et_df : pandas.DataFrame
            ET time series. Provide either a DatetimeIndex, a datetime/time column,
            or an ``hour`` column. Values are detected from common ET column names
            or can be specified with ``value_column``.
        value_column : str, optional
            ET value column. Defaults to common names such as ``evapotranspiration``,
            ``potential_et``, ``pet``, ``et``, or ``value``.
        time_column : str, optional
            Datetime column name. Use ``"index"`` to force the DataFrame index.
        units : str, default "mm/day"
            ET units written to the meteorological block.
        interpolation : str, default "Nearest"
            Point interpolation method for the ET meteorological boundary condition.
        x, y, longitude, latitude, height_m : float, optional
            Station metadata. If ``x`` and ``y`` are provided, the station definition
            is created or updated before the ET series is written.
        ras_object : optional
            Custom RAS object to use instead of the global one.
        """
        station_name = RasUnsteady._validate_station_name(station_name)
        if (x is None) ^ (y is None):
            raise ValueError("Both x and y are required when creating/updating a station from ET data")

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        hours, values, interval_str, start_time = RasUnsteady._normalise_point_et_dataframe(
            et_df=et_df,
            value_column=value_column,
            time_column=time_column,
        )

        with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        if x is not None and y is not None:
            station_lines = RasUnsteady._meteorological_station_lines(
                name=station_name,
                x=x,
                y=y,
                longitude=longitude,
                latitude=latitude,
                height_m=height_m,
            )
            lines = RasUnsteady._remove_meteorological_station_block(lines, station_name)
            insert_idx = RasUnsteady._find_station_insert_index(lines)
            lines[insert_idx:insert_idx] = station_lines

        RasUnsteady._set_met_bc_line(lines, "Evapotranspiration", "Mode", "Point Gage")
        RasUnsteady._set_met_bc_line(lines, "Evapotranspiration", "Constant Units", units)
        RasUnsteady._set_met_bc_line(lines, "Evapotranspiration", "Point Interpolation", interpolation)

        block_lines = [
            f"Met BC=Evapotranspiration|Point Time Series={station_name}\n",
            f"Met BC=Evapotranspiration|Point Time Series Interval={interval_str}\n",
            f"Met BC=Evapotranspiration|Point Time Series Units={units}\n",
            f"Met BC=Evapotranspiration|Point Time Series Count={len(values)}\n",
        ]
        if start_time is not None:
            block_lines.append(f"Met BC=Evapotranspiration|Point Time Series Start={start_time}\n")
        block_lines.extend(RasUnsteady._format_point_et_values(hours, values))
        block_lines.append(f"Met BC=Evapotranspiration|Point Time Series End={station_name}\n")

        lines = RasUnsteady._remove_point_et_block(lines, station_name)
        RasUnsteady._insert_point_et_block(lines, block_lines)

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        logger.info(
            f"Configured point ET for station '{station_name}' in {unsteady_path.name} "
            f"({len(values)} values, interval {interval_str}, units {units})"
        )
        logger.debug(f"Point ET update path: {unsteady_path}")

    @staticmethod
    @log_call
    def get_point_evapotranspiration(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Parse ras-commander-authored point evapotranspiration data from an unsteady file.

        Returns
        -------
        pandas.DataFrame
            Columns: station_name, hour, value, interval, units, start_time,
            datetime, mode, point_interpolation, line_number, unsteady_file.
        """
        unsteady_path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        mode = RasUnsteady._get_met_bc_value(lines, "Evapotranspiration", "Mode")
        point_interpolation = RasUnsteady._get_met_bc_value(lines, "Evapotranspiration", "Point Interpolation")

        start_prefix = "Met BC=Evapotranspiration|Point Time Series="
        interval_prefix = "Met BC=Evapotranspiration|Point Time Series Interval="
        units_prefix = "Met BC=Evapotranspiration|Point Time Series Units="
        count_prefix = "Met BC=Evapotranspiration|Point Time Series Count="
        start_time_prefix = "Met BC=Evapotranspiration|Point Time Series Start="
        values_prefix = "Met BC=Evapotranspiration|Point Time Series Values="
        end_prefix = "Met BC=Evapotranspiration|Point Time Series End="

        records = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if not line.startswith(start_prefix):
                i += 1
                continue

            station_name = line[len(start_prefix):].strip()
            line_number = i + 1
            interval = None
            units = None
            count = None
            start_time = None
            paired_values: List[float] = []
            i += 1

            while i < len(lines):
                current_line = lines[i]
                if current_line.startswith(end_prefix):
                    i += 1
                    break
                if current_line.startswith(start_prefix):
                    break
                if current_line.startswith(interval_prefix):
                    interval = current_line[len(interval_prefix):].strip()
                elif current_line.startswith(units_prefix):
                    units = current_line[len(units_prefix):].strip()
                elif current_line.startswith(count_prefix):
                    count = int(current_line[len(count_prefix):].strip())
                elif current_line.startswith(start_time_prefix):
                    start_time = current_line[len(start_time_prefix):].strip()
                elif current_line.startswith(values_prefix):
                    raw_values = current_line[len(values_prefix):].strip()
                    if raw_values:
                        paired_values.extend(float(value) for value in raw_values.split(",") if value.strip())
                i += 1

            if len(paired_values) % 2 != 0:
                raise ValueError(f"Point ET series for station '{station_name}' has an odd number of numeric values")

            value_pairs = list(zip(paired_values[0::2], paired_values[1::2]))
            if count is not None and count != len(value_pairs):
                raise ValueError(
                    f"Point ET count mismatch for station '{station_name}': expected {count}, found {len(value_pairs)}"
                )

            start_timestamp = pd.to_datetime(start_time, errors="coerce") if start_time else pd.NaT
            for hour, value in value_pairs:
                timestamp = pd.NaT
                if not pd.isna(start_timestamp):
                    timestamp = start_timestamp + pd.to_timedelta(float(hour), unit="h")
                records.append({
                    "station_name": station_name,
                    "hour": float(hour),
                    "value": float(value),
                    "interval": interval,
                    "units": units,
                    "start_time": start_time,
                    "datetime": timestamp,
                    "mode": mode,
                    "point_interpolation": point_interpolation,
                    "line_number": line_number,
                    "unsteady_file": str(unsteady_path),
                })

        columns = [
            "station_name",
            "hour",
            "value",
            "interval",
            "units",
            "start_time",
            "datetime",
            "mode",
            "point_interpolation",
            "line_number",
            "unsteady_file",
        ]
        return pd.DataFrame(records, columns=columns)

    # ==========================================================================
    # DSS Boundary Condition Functions
    # ==========================================================================

    @staticmethod
    @log_call
    def get_dss_boundaries(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Extract all DSS-linked boundary conditions from an unsteady flow file.

        This function parses .u## files and extracts boundary conditions that use
        DSS files (Use DSS=True), including the full DSS path information needed
        for updating precipitation scenarios.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            DataFrame with columns:
            - river: River name
            - reach: Reach name
            - station: River station
            - bc_type: Boundary condition type (Flow Hydrograph, Lateral Inflow, etc.)
            - interval: Time interval (e.g., 5MIN)
            - dss_file: DSS file path
            - dss_path: Full DSS path (/A/B/C/D/E/F/; A may be empty)
            - dss_part_a: DSS Part A (project)
            - dss_part_b: DSS Part B (location/subbasin)
            - dss_part_c: DSS Part C (parameter)
            - dss_part_d: DSS Part D (date)
            - dss_part_e: DSS Part E (interval)
            - dss_part_f: DSS Part F (run identifier)
            - use_dss: HEC-RAS text value, returned as ``"True"``
            - data_count: Number of inline values declared by the boundary
            - line_number: Line number of Boundary Location in file
            - downstream_station: Downstream river station (location field 3)
            - area_2d: 2D Flow Area name (location field 5)
            - bc_line_name: 2D boundary-condition line name (location field 7)
            - sa_2d_name: Deprecated compatibility alias for ``area_2d``
            - bc_line: Deprecated compatibility alias for ``bc_line_name``
            - boundary_name: Value from the block's Boundary Name record
            - boundary_index: Zero-based position among all Boundary Location
              blocks, including blocks that are not DSS-linked

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> dss_bcs = RasUnsteady.get_dss_boundaries("project.u01")
        >>> print(f"Found {len(dss_bcs)} DSS-linked boundaries")
        >>> # Get unique HMS subbasins (Part B)
        >>> subbasins = dss_bcs['dss_part_b'].unique()
        >>> print(f"Unique subbasins: {subbasins}")

        Notes
        -----
        DSS Path Format: /A/B/C/D/E/F/
        - An empty Part A with five B-F fields is represented as
          //B/C/D/E/F/. The legacy //A/B/C/D/E/F/ form remains accepted.
        - Part A: Project identifier (often empty)
        - Part B: Location/Subbasin name (key for HMS matching)
        - Part C: Parameter (FLOW, STAGE, etc.)
        - Part D: Date reference
        - Part E: Time interval (5MIN, 1HOUR, etc.)
        - Part F: Run identifier (e.g., RUN:1%_24HR)
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass  # Allow standalone use without initialized project

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        output_columns = [
            'river',
            'reach',
            'station',
            'bc_type',
            'interval',
            'dss_file',
            'dss_path',
            'dss_part_a',
            'dss_part_b',
            'dss_part_c',
            'dss_part_d',
            'dss_part_e',
            'dss_part_f',
            'use_dss',
            'data_count',
            'line_number',
            'downstream_station',
            'area_2d',
            'bc_line_name',
            'sa_2d_name',
            'bc_line',
            'boundary_name',
            'boundary_index',
        ]
        boundaries = []
        boundary_index = 0
        i = 0
        while i < len(lines):
            line = lines[i]

            if line.startswith('Boundary Location='):
                bc = RasUnsteady._parse_boundary_block_dss(lines, i)
                if bc.get('use_dss') == 'True':
                    bc['line_number'] = i + 1  # 1-indexed for user reference
                    bc['boundary_index'] = boundary_index
                    boundaries.append(bc)
                boundary_index += 1
            i += 1

        df = pd.DataFrame(boundaries, columns=output_columns)
        df.attrs['deprecated_columns'] = dict(
            RasUnsteady._DSS_BOUNDARY_DEPRECATED_COLUMNS
        )
        logger.debug(f"Found {len(df)} DSS-linked boundaries in {unsteady_path.name}")
        return df

    @staticmethod
    def _parse_boundary_block_dss(lines: List[str], start_idx: int) -> Dict:
        """Parse a boundary block and extract DSS-related fields."""
        bc = {
            'river': '',
            'reach': '',
            'station': '',
            'downstream_station': '',
            'area_2d': '',
            'bc_line_name': '',
            'sa_2d_name': '',
            'bc_line': '',
            'boundary_name': '',
            'bc_type': '',
            'interval': '',
            'dss_file': '',
            'dss_path': '',
            'dss_part_a': '',
            'dss_part_b': '',
            'dss_part_c': '',
            'dss_part_d': '',
            'dss_part_e': '',
            'dss_part_f': '',
            'use_dss': 'False',
            'data_count': 0
        }

        # Parse location line
        loc_line = lines[start_idx][len('Boundary Location='):].rstrip('\r\n')
        parts = [p.strip() for p in loc_line.split(',')]
        if len(parts) >= 1:
            bc['river'] = parts[0]
        if len(parts) >= 2:
            bc['reach'] = parts[1]
        if len(parts) >= 3:
            bc['station'] = parts[2]
        if len(parts) >= 4:
            bc['downstream_station'] = parts[3]
        if len(parts) >= 6:
            bc['area_2d'] = parts[5]
        if len(parts) >= 8:
            bc['bc_line_name'] = parts[7]

        # Compatibility aliases are derived from the canonical columns so the
        # two naming surfaces cannot diverge during the deprecation window.
        bc['sa_2d_name'] = bc['area_2d']
        bc['bc_line'] = bc['bc_line_name']

        # Scan following lines for DSS info
        i = start_idx + 1
        while i < len(lines) and i < start_idx + 50:
            line = lines[i].strip()

            if line.startswith('Boundary Location='):
                break
            elif line.startswith('Boundary Name='):
                bc['boundary_name'] = line.replace('Boundary Name=', '', 1).strip()
            elif line.startswith('Interval='):
                bc['interval'] = line.replace('Interval=', '').strip()
            elif line.startswith('Flow Hydrograph='):
                bc['bc_type'] = 'Flow Hydrograph'
                try:
                    bc['data_count'] = int(line.replace('Flow Hydrograph=', '').strip())
                except:
                    pass
            elif line.startswith('Lateral Inflow Hydrograph='):
                bc['bc_type'] = 'Lateral Inflow Hydrograph'
                try:
                    bc['data_count'] = int(line.replace('Lateral Inflow Hydrograph=', '').strip())
                except:
                    pass
            elif line.startswith('Uniform Lateral Inflow Hydrograph='):
                bc['bc_type'] = 'Uniform Lateral Inflow Hydrograph'
                try:
                    bc['data_count'] = int(
                        line.replace('Uniform Lateral Inflow Hydrograph=', '').strip()
                    )
                except:
                    pass
            elif line.startswith('Uniform Lateral Inflow='):
                bc['bc_type'] = 'Uniform Lateral Inflow'
                try:
                    bc['data_count'] = int(line.replace('Uniform Lateral Inflow=', '').strip())
                except:
                    pass
            elif line.startswith('Stage Hydrograph='):
                bc['bc_type'] = 'Stage Hydrograph'
            elif line.startswith('Friction Slope='):
                bc['bc_type'] = 'Normal Depth'
            elif line.startswith('Rating Curve='):
                bc['bc_type'] = 'Rating Curve'
            elif line.startswith('DSS File='):
                bc['dss_file'] = line.replace('DSS File=', '').strip()
            elif line.startswith('DSS Path='):
                dss_path = line.replace('DSS Path=', '').strip()
                bc['dss_path'] = dss_path
                # Parse DSS path parts
                if dss_path:
                    dss_parts = RasUnsteady._parse_dss_path(dss_path)
                    bc.update(dss_parts)
            elif line.startswith('Use DSS='):
                bc['use_dss'] = line.replace('Use DSS=', '').strip()

            i += 1

        return bc

    @staticmethod
    def _parse_dss_path(dss_path: str) -> Dict:
        """
        Parse a DSS path into its component parts.

        DSS Path Format: /A/B/C/D/E/F/
        Empty-A Example: //P100A/FLOW/31MAY2007/5MIN/RUN:1%_24HR/

        The legacy ``//A/B/C/D/E/F/`` form remains accepted as six populated
        parts. A double-leading pathname represents an empty A-part only when
        the remainder contains exactly five B-F fields. Those fields may be
        empty, such as a blank D-part.
        """
        parts = {
            'dss_part_a': '',
            'dss_part_b': '',
            'dss_part_c': '',
            'dss_part_d': '',
            'dss_part_e': '',
            'dss_part_f': ''
        }

        clean_path = dss_path.strip()
        has_double_leading_slash = clean_path.startswith('//')

        # Remove exactly one outer delimiter from each end so empty A/F parts
        # and empty internal parts remain represented in the split fields.
        if clean_path.startswith('/'):
            clean_path = clean_path[1:]
        if clean_path.endswith('/'):
            clean_path = clean_path[:-1]
        segments = clean_path.split('/') if clean_path else []

        # RAS Commander historically accepted ``//A/B/C/D/E/F/`` as six
        # populated parts. Exact delimiter handling exposes a seventh leading
        # empty field for that legacy form, so discard only that compatibility
        # sentinel. A valid empty-A path has six fields at this point.
        if (
            has_double_leading_slash
            and len(segments) == 7
            and segments[0] == ''
        ):
            segments = segments[1:]

        if len(segments) >= 1:
            parts['dss_part_a'] = segments[0]
        if len(segments) >= 2:
            parts['dss_part_b'] = segments[1]
        if len(segments) >= 3:
            parts['dss_part_c'] = segments[2]
        if len(segments) >= 4:
            parts['dss_part_d'] = segments[3]
        if len(segments) >= 5:
            parts['dss_part_e'] = segments[4]
        if len(segments) >= 6:
            parts['dss_part_f'] = segments[5]

        return parts

    @staticmethod
    @log_call
    def get_inline_hydrograph_boundaries(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Extract all inline hydrograph boundary conditions from an unsteady flow file.

        This function parses .u## files and extracts boundary conditions that have
        inline time series data (Use DSS=False with Flow Hydrograph, Lateral Inflow
        Hydrograph, or Uniform Lateral Inflow Hydrograph tables). These are the manually-entered hydrographs that need to be matched
        to HMS subbasins for DSS conversion.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            DataFrame with columns:
            - river: River name
            - reach: Reach name
            - station: River station
            - bc_type: Boundary condition type
            - interval: Time interval (e.g., 5MIN)
            - data_count: Number of data points
            - values: numpy array of hydrograph values
            - peak_value: Maximum flow value
            - peak_index: Index of peak (time step)
            - time_to_peak_hrs: Time to peak in hours
            - min_value: Minimum flow value
            - line_number: Line number of Boundary Location in file

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> inline_bcs = RasUnsteady.get_inline_hydrograph_boundaries("project.u01")
        >>> print(f"Found {len(inline_bcs)} inline hydrograph boundaries")
        >>> for idx, bc in inline_bcs.iterrows():
        ...     print(f"{bc['river']}/{bc['reach']}/{bc['station']}: "
        ...           f"Peak={bc['peak_value']:.0f} cfs @ {bc['time_to_peak_hrs']:.1f} hrs")
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass  # Allow standalone use

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        boundaries = []
        i = 0
        while i < len(lines):
            line = lines[i]

            if line.startswith('Boundary Location='):
                bc = RasUnsteady._parse_boundary_block_inline(lines, i)
                if bc.get('has_inline_table') and bc.get('use_dss') == 'False':
                    bc['line_number'] = i + 1
                    boundaries.append(bc)
            i += 1

        df = pd.DataFrame(boundaries)

        # Remove internal fields
        if 'has_inline_table' in df.columns:
            df = df.drop(columns=['has_inline_table'])

        logger.debug(f"Found {len(df)} inline hydrograph boundaries in {unsteady_path.name}")
        return df

    @staticmethod
    def _parse_boundary_block_inline(lines: List[str], start_idx: int) -> Dict:
        """Parse a boundary block and extract inline table data."""
        bc = {
            'river': '',
            'reach': '',
            'station': '',
            'bc_type': '',
            'interval': '',
            'data_count': 0,
            'values': None,
            'peak_value': None,
            'peak_index': None,
            'time_to_peak_hrs': None,
            'min_value': None,
            'use_dss': 'False',
            'has_inline_table': False
        }

        # Parse location line
        loc_line = lines[start_idx].replace('Boundary Location=', '')
        parts = [p.strip() for p in loc_line.split(',')]
        if len(parts) >= 1:
            bc['river'] = parts[0]
        if len(parts) >= 2:
            bc['reach'] = parts[1]
        if len(parts) >= 3:
            bc['station'] = parts[2]

        # Scan for boundary info and inline table
        i = start_idx + 1
        table_start = None
        expected_count = 0

        while i < len(lines) and i < start_idx + 100:
            line = lines[i].strip()

            if line.startswith('Boundary Location='):
                break
            elif line.startswith('Interval='):
                bc['interval'] = line.replace('Interval=', '').strip()
            elif line.startswith('Flow Hydrograph='):
                bc['bc_type'] = 'Flow Hydrograph'
                try:
                    expected_count = int(line.replace('Flow Hydrograph=', '').strip())
                    bc['data_count'] = expected_count
                    if expected_count > 0:
                        bc['has_inline_table'] = True
                        table_start = i + 1
                except:
                    pass
            elif line.startswith('Lateral Inflow Hydrograph='):
                bc['bc_type'] = 'Lateral Inflow Hydrograph'
                try:
                    expected_count = int(line.replace('Lateral Inflow Hydrograph=', '').strip())
                    bc['data_count'] = expected_count
                    if expected_count > 0:
                        bc['has_inline_table'] = True
                        table_start = i + 1
                except:
                    pass
            elif line.startswith('Uniform Lateral Inflow Hydrograph='):
                # The header HEC-RAS writes; 'Uniform Lateral Inflow=' below is
                # an older spelling.
                bc['bc_type'] = 'Uniform Lateral Inflow Hydrograph'
                try:
                    expected_count = int(
                        line.replace('Uniform Lateral Inflow Hydrograph=', '').strip()
                    )
                    bc['data_count'] = expected_count
                    if expected_count > 0:
                        bc['has_inline_table'] = True
                        table_start = i + 1
                except:
                    pass
            elif line.startswith('Uniform Lateral Inflow='):
                bc['bc_type'] = 'Uniform Lateral Inflow'
                try:
                    expected_count = int(line.replace('Uniform Lateral Inflow=', '').strip())
                    bc['data_count'] = expected_count
                    if expected_count > 0:
                        bc['has_inline_table'] = True
                        table_start = i + 1
                except:
                    pass
            elif line.startswith('Use DSS='):
                bc['use_dss'] = line.replace('Use DSS=', '').strip()

            i += 1

        # Parse inline table if present
        if bc['has_inline_table'] and table_start and expected_count > 0:
            values = RasUnsteady._parse_inline_values(lines, table_start, expected_count)
            if values is not None and len(values) > 0:
                bc['values'] = values
                bc['min_value'] = float(np.min(values))
                bc['peak_value'] = float(np.max(values))
                bc['peak_index'] = int(np.argmax(values))

                # Calculate time to peak
                if bc['interval']:
                    interval_mins = RasUnsteady._parse_interval_to_minutes(bc['interval'])
                    if interval_mins:
                        bc['time_to_peak_hrs'] = (bc['peak_index'] * interval_mins) / 60.0

        return bc

    @staticmethod
    def _parse_inline_values(lines: List[str], start_idx: int, expected_count: int) -> np.ndarray:
        """Parse inline table values from fixed-width format (8 chars per value)."""
        values = []
        i = start_idx

        while len(values) < expected_count and i < len(lines):
            line = lines[i]

            # A keyword or text line ends the table, even when it is indented or
            # starts with a digit. Blank lines hold no values and are skipped.
            if re.search(r'[^\d\s.+\-eE*]', line):
                break

            # Parse 8-char fixed-width format
            for j in range(0, min(len(line), 80), 8):
                chunk = line[j:j+8].strip()
                if chunk:
                    try:
                        values.append(float(chunk))
                    except ValueError:
                        # Try regex for merged numbers
                        nums = re.findall(r'-?\d+\.?\d*', chunk)
                        values.extend([float(n) for n in nums])

            i += 1

        return np.array(values[:expected_count]) if values else None

    @staticmethod
    def _parse_interval_to_minutes(interval: str) -> Optional[int]:
        """Convert interval string (e.g., '5MIN', '1HOUR') to minutes."""
        interval = interval.upper().strip()

        # Try numeric + MIN
        match = re.match(r'(\d+)\s*MIN', interval)
        if match:
            return int(match.group(1))

        # Try numeric + HOUR
        match = re.match(r'(\d+)\s*HOUR', interval)
        if match:
            return int(match.group(1)) * 60

        # Try numeric + HR
        match = re.match(r'(\d+)\s*HR', interval)
        if match:
            return int(match.group(1)) * 60

        return None

    @staticmethod
    @log_call
    def update_dss_run_identifier(
        unsteady_file: Union[str, Path],
        old_run_id: str,
        new_run_id: str,
        ras_object: Optional[Any] = None
    ) -> int:
        """
        Update the DSS path run identifier (F-part) for all matching boundaries.

        This function modifies the DSS Path values in a .u## file, changing the
        run identifier (Part F) from one value to another. This is useful when
        updating precipitation from TP40 to Atlas 14, where the run identifier
        indicates the storm scenario.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        old_run_id : str
            Current run identifier to replace (e.g., "RUN:1%_24HR")
        new_run_id : str
            New run identifier value (e.g., "RUN:1%_24HR_ATLAS14")
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        int
            Number of DSS paths updated

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> # Update run identifier from TP40 to Atlas 14
        >>> count = RasUnsteady.update_dss_run_identifier(
        ...     "project.u01",
        ...     old_run_id="RUN:1%_24HR",
        ...     new_run_id="RUN:1%_24HR_ATLAS14"
        ... )
        >>> print(f"Updated {count} DSS paths")

        Notes
        -----
        The DSS path format is: //A/B/C/D/E/F/
        This function modifies Part F (run identifier) while preserving all other parts.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        update_count = 0
        for i, line in enumerate(lines):
            if line.startswith('DSS Path='):
                dss_path = line.replace('DSS Path=', '').strip()
                if old_run_id in dss_path:
                    new_dss_path = dss_path.replace(old_run_id, new_run_id)
                    lines[i] = f'DSS Path={new_dss_path}\n'
                    update_count += 1
                    logger.debug(f"Updated DSS Path at line {i+1}: {dss_path} -> {new_dss_path}")

        if update_count > 0:
            _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")
            logger.info(f"Updated {update_count} DSS paths in {unsteady_path.name}")
        else:
            logger.warning(f"No DSS paths found with run identifier '{old_run_id}'")

        return update_count

    @staticmethod
    @log_call
    def set_boundary_dss_link(
        unsteady_file: Union[str, Path],
        river: Optional[str],
        reach: Optional[str],
        station: Optional[str],
        dss_file: str,
        dss_path: str,
        interval: str = "5MIN",
        ras_object: Optional[Any] = None,
        *,
        sa_2d_name: Optional[str] = None,
        bc_line: Optional[str] = None,
        boundary_index: Optional[int] = None,
        expected_bc_type: Optional[str] = None,
    ) -> bool:
        """
        Convert an inline hydrograph boundary to use DSS linkage.

        This function modifies a boundary condition in a .u## file to use a DSS
        file reference instead of inline table data. It performs a complete state
        transition: sets Use DSS=True, adds DSS File/Path, sets the inline table
        count to 0, and removes any inline data lines.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        river : str or None
            River name for a 1D boundary; pass ``None`` for 2D selection.
        reach : str or None
            Reach name for a 1D boundary; pass ``None`` for 2D selection.
        station : str or None
            River station for a 1D boundary; pass ``None`` for 2D selection.
        dss_file : str
            Path to the DSS file (relative to project folder)
        dss_path : str
            Full DSS path (e.g., "//SUBBASIN/FLOW/DATE/5MIN/RUN:1%_24HR/")
        interval : str, default "5MIN"
            Time interval for the boundary condition
        ras_object : optional
            Custom RAS object to use instead of the global one
        sa_2d_name, bc_line : str, optional
            Exact 2D selector fields. ``sa_2d_name`` matches field index 5 and
            ``bc_line`` matches field index 7 of ``Boundary Location=``.
            Partial selectors are allowed but must resolve to one block unless
            ``boundary_index`` disambiguates them.
        boundary_index : int, optional
            Zero-based index among ``Boundary Location=`` blocks. It may be
            used alone or as a cross-check for the semantic selectors.
        expected_bc_type : str, optional
            Require the selected block to have this boundary-condition type
            before changing the file.

        Returns
        -------
        bool
            True if boundary was successfully updated, False if not found

        Raises
        ------
        ValueError
            If selector groups are mixed or absent, a selector is ambiguous,
            ``boundary_index`` is invalid or inconsistent, the expected type
            does not match, or the input has mixed newline conventions.

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> # Link a boundary to DSS
        >>> success = RasUnsteady.set_boundary_dss_link(
        ...     "project.u01",
        ...     river="Turkey Creek",
        ...     reach="A119-00-00",
        ...     station="23601.19",
        ...     dss_file="P1000000.dss",
        ...     dss_path="//A119-01-00A/FLOW/31MAY2007/5MIN/RUN:1%_24HR/"
        ... )
        """
        river_selector = RasUnsteady._clean_boundary_selector(river)
        reach_selector = RasUnsteady._clean_boundary_selector(reach)
        station_selector = RasUnsteady._clean_boundary_selector(station)
        sa_2d_selector = RasUnsteady._clean_boundary_selector(sa_2d_name)
        bc_line_selector = RasUnsteady._clean_boundary_selector(bc_line)
        expected_type = RasUnsteady._clean_boundary_selector(expected_bc_type)

        has_1d_selector = any(
            selector is not None
            for selector in (river_selector, reach_selector, station_selector)
        )
        has_2d_selector = any(
            selector is not None
            for selector in (sa_2d_selector, bc_line_selector)
        )
        if has_1d_selector and has_2d_selector:
            raise ValueError(
                "Provide either 1D selectors (river, reach, station) or 2D "
                "selectors (sa_2d_name, bc_line), not both"
            )

        if boundary_index is not None:
            if isinstance(boundary_index, bool) or not isinstance(boundary_index, int):
                raise ValueError("boundary_index must be a zero-based integer")
            if boundary_index < 0:
                raise ValueError("boundary_index must be >= 0")

        if boundary_index is None and not (has_1d_selector or has_2d_selector):
            raise ValueError(
                "Provide 1D or 2D boundary selectors, or boundary_index"
            )

        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(
            unsteady_path,
            "r",
            encoding="utf-8",
            errors="ignore",
            newline="",
        ) as f:
            lines = f.readlines()

        newline = RasUnsteady._detect_line_ending(lines)
        had_terminal_newline = bool(
            lines and lines[-1].endswith(("\r\n", "\n", "\r"))
        )
        blocks = RasUnsteady._find_boundary_blocks(lines)

        selected_block: Optional[Dict[str, Any]] = None
        if boundary_index is not None:
            selected_block = next(
                (
                    block
                    for block in blocks
                    if block["boundary_index"] == boundary_index
                ),
                None,
            )
            if selected_block is None:
                raise ValueError(
                    f"boundary_index {boundary_index} is out of range; "
                    f"{len(blocks)} boundary blocks found"
                )

        if has_1d_selector or has_2d_selector:
            matches = [
                block
                for block in blocks
                if RasUnsteady._boundary_block_matches(
                    block,
                    river_selector,
                    reach_selector,
                    station_selector,
                    sa_2d_selector,
                    bc_line_selector,
                )
            ]
            if selected_block is not None:
                if selected_block not in matches:
                    raise ValueError(
                        f"boundary_index {boundary_index} does not match the "
                        "provided boundary selectors"
                    )
            elif not matches:
                selector = (
                    f"river={river_selector!r}, reach={reach_selector!r}, "
                    f"station={station_selector!r}"
                    if has_1d_selector
                    else f"sa_2d_name={sa_2d_selector!r}, "
                    f"bc_line={bc_line_selector!r}"
                )
                logger.warning(
                    "Boundary not found in %s for %s",
                    unsteady_path.name,
                    selector,
                )
                return False
            elif len(matches) > 1:
                choices = ", ".join(
                    f"{block['boundary_index']}:"
                    f"{RasUnsteady._boundary_block_name(block)}"
                    for block in matches
                )
                raise ValueError(
                    "Boundary selector is ambiguous. Provide boundary_index "
                    f"to disambiguate one of: {choices}"
                )
            else:
                selected_block = matches[0]

        if selected_block is None:
            raise ValueError("No boundary selected for DSS linkage")

        actual_bc_type = selected_block["bc_type"]
        if expected_type is not None and actual_bc_type != expected_type:
            raise ValueError(
                f"Selected boundary type is {actual_bc_type!r}, not the "
                f"expected {expected_type!r}"
            )

        formatted_dss_file = RasUnsteady._format_ras_dss_filename(
            dss_file,
            unsteady_path,
        )

        # Inline table type keywords that may have data to remove
        table_keywords = (
            "Flow Hydrograph=",
            "Stage Hydrograph=",
            "Lateral Inflow Hydrograph=",
            "Uniform Lateral Inflow=",
            "Precipitation Hydrograph=",
            "Uniform Lateral Inflow Hydrograph=",
        )

        start_idx = selected_block["start_idx"]
        end_idx = selected_block["end_idx"]
        block_lines = lines[start_idx:end_idx]

        table_header_idx: Optional[int] = None
        table_keyword: Optional[str] = None
        inline_data_start: Optional[int] = None
        inline_data_end: Optional[int] = None
        for i, line in enumerate(block_lines[1:], start=1):
            for keyword in table_keywords:
                if line.startswith(keyword):
                    table_header_idx = i
                    table_keyword = keyword
                    try:
                        count = int(line[len(keyword):].strip())
                    except ValueError:
                        count = 0
                    if count > 0:
                        inline_data_start = i + 1
                        inline_data_end = inline_data_start
                        for data_idx in range(inline_data_start, len(block_lines)):
                            if "=" in block_lines[data_idx]:
                                inline_data_end = data_idx
                                break
                        else:
                            inline_data_end = len(block_lines)
                    break
            if table_header_idx is not None:
                break

        lines_removed = 0
        if (
            inline_data_start is not None
            and inline_data_end is not None
            and inline_data_end > inline_data_start
        ):
            del block_lines[inline_data_start:inline_data_end]
            lines_removed = inline_data_end - inline_data_start
            logger.debug("Removed %d inline data lines", lines_removed)

        if table_header_idx is not None and table_keyword is not None:
            block_lines[table_header_idx] = f"{table_keyword} 0 {newline}"
            logger.debug("Set %s count to 0", table_keyword.strip())

        def find_line(prefix: str) -> Optional[int]:
            return next(
                (
                    i
                    for i, line in enumerate(block_lines[1:], start=1)
                    if line.startswith(prefix)
                ),
                None,
            )

        interval_idx = find_line("Interval=")
        dss_file_idx = find_line("DSS File=")
        dss_path_idx = find_line("DSS Path=")
        use_dss_idx = find_line("Use DSS=")

        if interval_idx is not None:
            block_lines[interval_idx] = f"Interval={interval}{newline}"
        if dss_file_idx is not None:
            block_lines[dss_file_idx] = (
                f"DSS File={formatted_dss_file}{newline}"
            )
        if dss_path_idx is not None:
            block_lines[dss_path_idx] = f"DSS Path={dss_path}{newline}"
        if use_dss_idx is not None:
            block_lines[use_dss_idx] = f"Use DSS=True{newline}"

        insert_after = table_header_idx if table_header_idx is not None else 0
        insert_idx = insert_after + 1
        missing_lines = []
        if interval_idx is None:
            missing_lines.append(f"Interval={interval}{newline}")
        if dss_file_idx is None:
            missing_lines.append(f"DSS File={formatted_dss_file}{newline}")
        if dss_path_idx is None:
            missing_lines.append(f"DSS Path={dss_path}{newline}")
        if use_dss_idx is None:
            missing_lines.append(f"Use DSS=True{newline}")

        if missing_lines:
            if (
                insert_idx > 0
                and not block_lines[insert_idx - 1].endswith(("\r\n", "\n", "\r"))
            ):
                block_lines[insert_idx - 1] += newline
            block_lines[insert_idx:insert_idx] = missing_lines

        updated_lines = lines[:start_idx] + block_lines + lines[end_idx:]
        if updated_lines:
            if had_terminal_newline:
                if not updated_lines[-1].endswith(("\r\n", "\n", "\r")):
                    updated_lines[-1] += newline
            elif updated_lines[-1].endswith("\r\n"):
                updated_lines[-1] = updated_lines[-1][:-2]
            elif updated_lines[-1].endswith(("\n", "\r")):
                updated_lines[-1] = updated_lines[-1][:-1]

        RasUnsteady._detect_line_ending(updated_lines)
        RasUnsteady._atomic_write_lines(unsteady_path, updated_lines)

        logger.info(
            "Updated boundary %s to use DSS link (removed %d inline data lines)",
            RasUnsteady._boundary_block_name(selected_block),
            lines_removed,
        )
        return True

    @staticmethod
    @log_call
    def ensure_2d_boundary_location(
        unsteady_file: Union[str, Path],
        geometry_file: Union[str, Path],
        *,
        area_2d: str,
        bc_line: str,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Ensure one geometry-backed 2D ``Boundary Location=`` block exists.

        This method creates only the empty location block. Follow it with a
        boundary-type writer such as :meth:`set_boundary_inline_hydrograph`
        or :meth:`set_normal_depth_boundary`. The geometry text file is
        validated first so an unsteady-flow file cannot reference a missing
        BC line or attach an existing line to the wrong 2D Flow Area.

        Parameters
        ----------
        unsteady_file : str or Path
            Unsteady-flow file path or number resolvable through
            ``ras_object``.
        geometry_file : str or Path
            Exact plain-text geometry file containing the authored BC line.
        area_2d : str
            Exact ``BC Line Storage Area=`` value.
        bc_line : str
            Exact ``BC Line Name=`` value.
        ras_object : optional
            Project object used for short-number resolution and DataFrame
            refresh.

        Returns
        -------
        dict
            Includes ``created``, the canonical location text, insertion
            index, geometry validation evidence, and before/after boundary
            counts.

        Raises
        ------
        FileNotFoundError
            If the explicit geometry file does not exist.
        ValueError
            If names are empty or exceed HEC-RAS fixed-field limits, the
            geometry does not contain exactly one matching BC line, an
            existing unsteady location conflicts, or the file header cannot
            be identified safely.

        Notes
        -----
        The emitted eight-field layout matches HEC-RAS 6.x 2D projects:
        field 5 contains the 2D Flow Area and field 7 contains the BC line.
        The operation is idempotent and uses atomic same-volume replacement.
        """
        area_name = str(area_2d).strip()
        line_name = str(bc_line).strip()
        for value, label, maximum in (
            (area_name, "area_2d", 16),
            (line_name, "bc_line", 32),
        ):
            if not value:
                raise ValueError(f"{label} must be non-empty")
            if any(character in value for character in (",", "\r", "\n")):
                raise ValueError(f"{label} cannot contain commas or newlines")
            if len(value) > maximum:
                raise ValueError(
                    f"{label} exceeds the HEC-RAS fixed-field limit of {maximum} characters"
                )

        geometry_path = Path(geometry_file)
        if not geometry_path.is_file():
            raise FileNotFoundError(f"Geometry file not found: {geometry_path}")
        with open(
            geometry_path,
            "r",
            encoding="utf-8",
            errors="ignore",
            newline="",
        ) as geometry_stream:
            geometry_lines = geometry_stream.readlines()

        geometry_records: List[Tuple[str, str]] = []
        pending_name: Optional[str] = None
        for line in geometry_lines:
            stripped = line.rstrip("\r\n")
            if stripped.startswith("BC Line Name="):
                pending_name = stripped[len("BC Line Name="):].strip()
            elif stripped.startswith("BC Line Storage Area=") and pending_name is not None:
                geometry_records.append(
                    (
                        pending_name,
                        stripped[len("BC Line Storage Area="):].strip(),
                    )
                )
                pending_name = None

        exact_geometry_records = [
            record
            for record in geometry_records
            if record == (line_name, area_name)
        ]
        same_name_records = [
            record for record in geometry_records if record[0] == line_name
        ]
        if len(exact_geometry_records) != 1:
            if same_name_records:
                attached = sorted({record[1] for record in same_name_records})
                raise ValueError(
                    f"Geometry BC line {line_name!r} is attached to {attached}, "
                    f"not exactly once to {area_name!r}"
                )
            raise ValueError(
                f"Geometry file {geometry_path.name} does not contain BC line "
                f"{line_name!r} on 2D Flow Area {area_name!r}"
            )

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_file,
            ras_object=ras_object,
        )
        with open(
            unsteady_path,
            "r",
            encoding="utf-8",
            errors="ignore",
            newline="",
        ) as unsteady_stream:
            lines = unsteady_stream.readlines()
        newline = RasUnsteady._detect_line_ending(lines)

        boundary_locations: List[Tuple[int, str, List[str]]] = []
        for index, line in enumerate(lines):
            if not line.startswith("Boundary Location="):
                continue
            location = line[len("Boundary Location="):].rstrip("\r\n")
            boundary_locations.append(
                (index, location, [part.strip() for part in location.split(",")])
            )

        same_line_locations = [
            item
            for item in boundary_locations
            if len(item[2]) >= 8 and item[2][7] == line_name
        ]
        exact_locations = [
            item
            for item in same_line_locations
            if item[2][5] == area_name
        ]
        if len(exact_locations) > 1:
            raise ValueError(
                f"Unsteady file {unsteady_path.name} contains duplicate locations "
                f"for {area_name!r}/{line_name!r}"
            )
        if same_line_locations and not exact_locations:
            attached = sorted(
                {
                    item[2][5]
                    for item in same_line_locations
                    if len(item[2]) >= 6
                }
            )
            raise ValueError(
                f"Unsteady BC line {line_name!r} is already attached to {attached}, "
                f"not {area_name!r}"
            )

        canonical_fields = (
            ("", 16),
            ("", 16),
            ("", 8),
            ("", 8),
            ("", 16),
            (area_name, 16),
            ("", 16),
            (line_name, 32),
        )
        canonical_location = ",".join(
            f"{value:<{width}}" for value, width in canonical_fields
        )
        boundary_count_before = len(boundary_locations)

        if exact_locations:
            from .RasUtils import RasUtils
            result = {
                "unsteady_file": str(RasUtils.safe_resolve(unsteady_path)),
                "geometry_file": str(RasUtils.safe_resolve(geometry_path)),
                "area_2d": area_name,
                "bc_line": line_name,
                "created": False,
                "insert_index": exact_locations[0][0],
                "location": exact_locations[0][1],
                "geometry_match_count": 1,
                "boundary_count_before": boundary_count_before,
                "boundary_count_after": boundary_count_before,
                "boundaries_df_refreshed": False,
            }
            logger.info(
                "2D boundary location already exists in %s: %s/%s",
                unsteady_path.name,
                area_name,
                line_name,
            )
            return result

        if boundary_locations:
            insert_index = boundary_locations[0][0]
        else:
            header_prefixes = ("Flow Title=", "Program Version=", "Use Restart=")
            header_indexes = [
                index
                for index, line in enumerate(lines)
                if line.startswith(header_prefixes)
            ]
            if not header_indexes:
                raise ValueError(
                    f"Could not identify a safe boundary insertion point in {unsteady_path.name}"
                )
            insert_index = max(header_indexes) + 1

        if insert_index > 0 and not lines[insert_index - 1].endswith(("\r\n", "\n", "\r")):
            lines[insert_index - 1] += newline
        location_line = f"Boundary Location={canonical_location}{newline}"
        lines.insert(insert_index, location_line)
        RasUnsteady._atomic_write_lines(unsteady_path, lines)

        boundaries_df_refreshed = False
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug("boundaries_df refresh skipped: %s", exc)

        logger.info(
            "Created 2D boundary location in %s: %s/%s",
            unsteady_path.name,
            area_name,
            line_name,
        )
        from .RasUtils import RasUtils
        return {
            "unsteady_file": str(RasUtils.safe_resolve(unsteady_path)),
            "geometry_file": str(RasUtils.safe_resolve(geometry_path)),
            "area_2d": area_name,
            "bc_line": line_name,
            "created": True,
            "insert_index": insert_index,
            "location": canonical_location,
            "geometry_match_count": 1,
            "boundary_count_before": boundary_count_before,
            "boundary_count_after": boundary_count_before + 1,
            "boundaries_df_refreshed": boundaries_df_refreshed,
        }

    @staticmethod
    @log_call
    def replace_2d_boundary_locations(
        unsteady_file: Union[str, Path],
        geometry_file: Union[str, Path],
        locations: List[Dict[str, str]],
        *,
        preserve_area_precipitation: bool = False,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Replace every 2D boundary block with validated empty locations.

        By default, existing 2D Flow Area boundary blocks—including area-wide
        blocks with no BC-line name—are removed with their complete type/data
        payloads. Opt in to ``preserve_area_precipitation`` to retain the
        existing area-wide rainfall forcing for the requested areas.
        River/reach and storage-area/structure boundary blocks are preserved.
        Every replacement must identify exactly one BC line in the supplied
        plain-text geometry. This is intentionally a reset operation: callers
        assign new Flow Hydrograph, Normal Depth, or other types afterward.

        Parameters
        ----------
        unsteady_file : str or Path
            Unsteady-flow file path or number resolvable through
            ``ras_object``.
        geometry_file : str or Path
            Exact plain-text geometry file containing all replacement lines.
        locations : list of dict
            Non-empty list with exact ``area_2d`` and ``bc_line`` strings.
            BC-line names must be unique.
        preserve_area_precipitation : bool, default False
            Preserve area-wide Precipitation Hydrograph blocks verbatim for
            areas named in ``locations``. In this opt-in mode, reject unknown
            or other area-wide boundary types and precipitation on other areas
            before writing. Perimeter boundary blocks are still replaced.
        ras_object : optional
            Project object used for short-number resolution and DataFrame
            refresh.

        Returns
        -------
        dict
            Removed 2D locations, inserted locations, preserved non-2D block
            count, preserved precipitation locations, insertion index, and
            DataFrame-refresh evidence.

        Raises
        ------
        TypeError
            If ``preserve_area_precipitation`` is not a bool.
        ValueError
            If ``locations`` is empty or malformed, a BC line is missing from
            the geometry, or, with ``preserve_area_precipitation``, an
            area-wide boundary that cannot be preserved is present.
        """
        if not isinstance(locations, list) or not locations:
            raise ValueError("locations must be a non-empty list of dicts")
        if not isinstance(preserve_area_precipitation, bool):
            raise TypeError("preserve_area_precipitation must be bool")

        desired: List[Tuple[str, str]] = []
        for index, spec in enumerate(locations):
            if not isinstance(spec, dict):
                raise ValueError(f"locations[{index}] must be a dict")
            area_name = str(spec.get("area_2d", "")).strip()
            line_name = str(spec.get("bc_line", "")).strip()
            for value, label, maximum in (
                (area_name, f"locations[{index}].area_2d", 16),
                (line_name, f"locations[{index}].bc_line", 32),
            ):
                if not value:
                    raise ValueError(f"{label} must be non-empty")
                if any(character in value for character in (",", "\r", "\n")):
                    raise ValueError(f"{label} cannot contain commas or newlines")
                if len(value) > maximum:
                    raise ValueError(
                        f"{label} exceeds the HEC-RAS fixed-field limit of "
                        f"{maximum} characters"
                    )
            desired.append((area_name, line_name))
        if len({line_name for _, line_name in desired}) != len(desired):
            raise ValueError("Replacement 2D BC-line names must be unique")

        geometry_path = Path(geometry_file)
        if not geometry_path.is_file():
            raise FileNotFoundError(f"Geometry file not found: {geometry_path}")
        with open(
            geometry_path,
            "r",
            encoding="utf-8",
            errors="ignore",
            newline="",
        ) as geometry_stream:
            geometry_lines = geometry_stream.readlines()
        geometry_records: List[Tuple[str, str]] = []
        pending_name: Optional[str] = None
        for line in geometry_lines:
            stripped = line.rstrip("\r\n")
            if stripped.startswith("BC Line Name="):
                pending_name = stripped[len("BC Line Name="):].strip()
            elif stripped.startswith("BC Line Storage Area=") and pending_name is not None:
                geometry_records.append(
                    (
                        stripped[len("BC Line Storage Area="):].strip(),
                        pending_name,
                    )
                )
                pending_name = None
        for area_name, line_name in desired:
            match_count = geometry_records.count((area_name, line_name))
            if match_count != 1:
                raise ValueError(
                    f"Geometry must contain exactly one BC line {line_name!r} "
                    f"on 2D Flow Area {area_name!r}; found {match_count}"
                )

        unsteady_path = RasUnsteady._resolve_unsteady_file_path(
            unsteady_file,
            ras_object=ras_object,
        )
        with open(
            unsteady_path,
            "r",
            encoding="utf-8",
            errors="ignore",
            newline="",
        ) as unsteady_stream:
            lines = unsteady_stream.readlines()
        newline = RasUnsteady._detect_line_ending(lines)

        starts = [
            index
            for index, line in enumerate(lines)
            if line.startswith("Boundary Location=")
        ]
        removed_locations: List[Dict[str, str]] = []
        removed_ranges: List[Tuple[int, int]] = []
        preserved_block_count = 0
        preserved_precipitation_locations = []
        for position, start in enumerate(starts):
            next_start = starts[position + 1] if position + 1 < len(starts) else None
            end = RasUnsteady._find_boundary_block_end(lines, start, next_start)
            location = lines[start][len("Boundary Location="):].rstrip("\r\n")
            fields = [part.strip() for part in location.split(",")]
            is_2d = len(fields) >= 6 and bool(fields[5])
            malformed_2d = len(fields) >= 8 and bool(fields[7]) and not is_2d
            if malformed_2d:
                raise ValueError(
                    f"Malformed 2D boundary location in {unsteady_path.name}: {location!r}"
                )
            if is_2d:
                line_name = fields[7] if len(fields) >= 8 else ""
                if preserve_area_precipitation and not line_name:
                    bc_type = RasUnsteady._detect_boundary_type(lines, start, end)
                    types = [kind for line in lines[start + 1:end]
                             for prefix, kind in RasUnsteady._BOUNDARY_TYPE_KEYWORDS
                             if line.lstrip().startswith(prefix)]
                    if (types != ["Precipitation Hydrograph"]
                            or fields[5] not in {area for area, _ in desired}
                            or any(item["area_2d"] == fields[5]
                                   for item in preserved_precipitation_locations)):
                        raise ValueError(
                            "Cannot preserve unsupported area-wide boundary: "
                            f"area={fields[5]!r}, type={bc_type!r}"
                        )
                    preserved_precipitation_locations.append({"area_2d": fields[5], "bc_line": ""})
                    continue
                removed_ranges.append((start, end))
                removed_locations.append(
                    {
                        "area_2d": fields[5],
                        "bc_line": fields[7] if len(fields) >= 8 else "",
                    }
                )
            else:
                preserved_block_count += 1

        removed_indexes = {
            index
            for start, end in removed_ranges
            for index in range(start, end)
        }
        filtered_lines = [
            line for index, line in enumerate(lines) if index not in removed_indexes
        ]

        remaining_boundary_index = next(
            (
                index
                for index, line in enumerate(filtered_lines)
                if line.startswith("Boundary Location=")
            ),
            None,
        )
        if remaining_boundary_index is not None:
            insert_index = remaining_boundary_index
        else:
            header_prefixes = ("Flow Title=", "Program Version=", "Use Restart=")
            header_indexes = [
                index
                for index, line in enumerate(filtered_lines)
                if line.startswith(header_prefixes)
            ]
            if not header_indexes:
                raise ValueError(
                    f"Could not identify a safe boundary insertion point in {unsteady_path.name}"
                )
            insert_index = max(header_indexes) + 1

        if (
            insert_index > 0
            and not filtered_lines[insert_index - 1].endswith(("\r\n", "\n", "\r"))
        ):
            filtered_lines[insert_index - 1] += newline
        replacement_lines = []
        for area_name, line_name in desired:
            fields = (
                ("", 16),
                ("", 16),
                ("", 8),
                ("", 8),
                ("", 16),
                (area_name, 16),
                ("", 16),
                (line_name, 32),
            )
            location = ",".join(f"{value:<{width}}" for value, width in fields)
            replacement_lines.append(f"Boundary Location={location}{newline}")
        updated_lines = (
            filtered_lines[:insert_index]
            + replacement_lines
            + filtered_lines[insert_index:]
        )
        RasUnsteady._atomic_write_lines(unsteady_path, updated_lines)

        boundaries_df_refreshed = False
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug("boundaries_df refresh skipped: %s", exc)

        inserted_locations = [
            {"area_2d": area_name, "bc_line": line_name}
            for area_name, line_name in desired
        ]
        logger.info(
            "Replaced %d 2D boundary block(s) with %d geometry-backed location(s) in %s",
            len(removed_locations),
            len(inserted_locations),
            unsteady_path.name,
        )
        from .RasUtils import RasUtils
        return {
            "unsteady_file": str(RasUtils.safe_resolve(unsteady_path)),
            "geometry_file": str(RasUtils.safe_resolve(geometry_path)),
            "removed_locations": removed_locations,
            "inserted_locations": inserted_locations,
            "preserved_non_2d_block_count": preserved_block_count,
            "preserved_precipitation_locations": preserved_precipitation_locations,
            "insert_index": insert_index,
            "boundaries_df_refreshed": boundaries_df_refreshed,
        }

    @staticmethod
    @log_call
    def set_boundary_inline_hydrograph(
        unsteady_file: Union[str, Path],
        hydrograph_df: pd.DataFrame,
        bc_type: str = "Flow Hydrograph",
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
        area_2d: Optional[str] = None,
        bc_line: Optional[str] = None,
        *,
        max_decimals: int = 2,
    ) -> bool:
        """
        Write an inline hydrograph table to a boundary condition, converting from DSS if needed.

        This method performs a complete DSS→inline state transition: sets Use DSS=False,
        removes DSS File/Path lines, writes inline hydrograph data in HEC-RAS fixed-width
        format, and updates the table count and Interval line.

        Like ``set_precipitation_hyetograph()``, this writes fixed-width values,
        but flow/stage ordinates and interval precipitation have different time semantics.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##) or unsteady number (e.g., "01")
        hydrograph_df : pd.DataFrame
            DataFrame with columns:

            - ``'hour'``: Time in hours from start (float)
            - ``'value'``: Hydrograph value at each time step (flow in cfs/cms or stage in ft/m)

        bc_type : str, default "Flow Hydrograph"
            Boundary condition type. Must be one of:

            - ``"Flow Hydrograph"``
            - ``"Stage Hydrograph"``
            - ``"Lateral Inflow Hydrograph"``
            - ``"Uniform Lateral Inflow"``

        river : str, optional
            River name to locate the boundary. If None, updates the first matching bc_type.
        reach : str, optional
            Reach name to locate the boundary.
        station : str, optional
            River station to locate the boundary.
        ras_object : optional
            Custom RAS object to use instead of the global one
        area_2d : str, optional
            Exact 2D Flow Area name (field 5 of ``Boundary Location=``).
            Supply together with ``bc_line`` instead of the 1D selector.
        bc_line : str, optional
            Exact 2D BC line name (field 7 of ``Boundary Location=``).
            Supply together with ``area_2d``.
        max_decimals : int, default 2
            Maximum decimal places for ordinates, from 0 through 6. The
            existing fixed-width formatter reduces precision as needed to fit
            each 8-character field; the default preserves existing output.
            Six is the most fractional places that fit with a leading zero.

        Returns
        -------
        bool
            True if boundary was successfully updated, False if not found

        Raises
        ------
        ValueError
            If DataFrame is missing required columns, bc_type is unsupported,
            or max_decimals is not an integer from 0 through 6.
        FileNotFoundError
            If unsteady flow file not found

        Example
        -------
        >>> import pandas as pd
        >>> from ras_commander import RasUnsteady
        >>> # Create a simple flow hydrograph
        >>> hours = list(range(25))
        >>> flows = [100, 150, 300, 600, 1200, 2000, 3000, 4000, 5000, 4500,
        ...          4000, 3500, 3000, 2500, 2000, 1700, 1400, 1200, 1000,
        ...          800, 600, 400, 300, 200, 100]
        >>> df = pd.DataFrame({'hour': hours, 'value': flows})
        >>> RasUnsteady.set_boundary_inline_hydrograph(
        ...     "project.u01", df, bc_type="Flow Hydrograph",
        ...     river="White", reach="Muncie", station="15696.24"
        ... )

        Notes
        -----
        **Inline Hydrograph Format** (HEC-RAS .u## files):

        Flow/Stage/Lateral hydrographs store values only (not time-value pairs).
        Each value is 8 characters wide, 10 values per line. The count on the header
        line is the number of values, and time is implied from the Interval setting.

        Precipitation also stores values only, but each depth applies to the preceding
        interval. Its dedicated writer preserves a zero-depth start ordinate; do not
        apply that interval-depth convention to flow/stage ordinates.

        **State Transition**:

        When converting from DSS mode, this method:

        1. Sets ``Use DSS=False``
        2. Removes ``DSS File=`` and ``DSS Path=`` content (sets to empty)
        3. Writes inline data after the hydrograph header line
        4. Updates the value count and Interval line

        See Also
        --------
        ensure_2d_boundary_location : Create a geometry-validated empty 2D
            boundary block before assigning its first boundary type.
        set_boundary_dss_link : Convert inline boundary to DSS mode
        set_precipitation_hyetograph : Write an incremental-depth precipitation hyetograph
        """
        SUPPORTED_TYPES = {
            "Flow Hydrograph": "Flow Hydrograph=",
            "Stage Hydrograph": "Stage Hydrograph=",
            "Lateral Inflow Hydrograph": "Lateral Inflow Hydrograph=",
            "Uniform Lateral Inflow": "Uniform Lateral Inflow=",
            "Uniform Lateral Inflow Hydrograph": "Uniform Lateral Inflow Hydrograph=",
        }

        if type(max_decimals) is not int or not 0 <= max_decimals <= 6:
            raise ValueError("max_decimals must be an integer from 0 through 6")

        if bc_type not in SUPPORTED_TYPES:
            raise ValueError(
                f"Unsupported bc_type: '{bc_type}'. "
                f"Supported types: {list(SUPPORTED_TYPES.keys())}"
            )

        table_keyword = SUPPORTED_TYPES[bc_type]

        has_1d_selector = any(value is not None for value in (river, reach, station))
        has_2d_selector = any(value is not None for value in (area_2d, bc_line))
        if has_1d_selector and has_2d_selector:
            raise ValueError(
                "Provide either (river, reach, station) or (area_2d, bc_line), not both"
            )
        if has_1d_selector and not (river and reach and station):
            raise ValueError("1D selector requires river, reach, and station")
        if has_2d_selector and not (area_2d and bc_line):
            raise ValueError("2D selector requires area_2d and bc_line")

        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        # Resolve unsteady file path
        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError("Cannot resolve unsteady number without an initialized ras_object")
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = ras_obj.project_folder / f"{ras_obj.project_name}.u{unsteady_num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        # Validate DataFrame columns
        required_columns = ['hour', 'value']
        missing_columns = [col for col in required_columns if col not in hydrograph_df.columns]
        if missing_columns:
            raise ValueError(
                f"DataFrame missing required columns: {missing_columns}. "
                f"Required columns: {required_columns}"
            )

        # Extract values
        try:
            hours = np.asarray(hydrograph_df['hour'].values, dtype=float)
            values = np.asarray(hydrograph_df['value'].values, dtype=float)
        except (TypeError, ValueError) as exc:
            raise ValueError("Hydrograph hour and value columns must be numeric") from exc
        num_values = len(values)

        if num_values < 2:
            raise ValueError("DataFrame must have at least 2 rows")
        if not np.isfinite(hours).all() or not np.isfinite(values).all():
            raise ValueError("Hydrograph hours and values must be finite")
        if not math.isclose(float(hours[0]), 0.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError("Hydrograph hours must start at zero")

        # Calculate interval from hour column
        intervals = np.diff(hours)
        interval_hours = float(intervals[0])
        if interval_hours <= 0 or not np.allclose(
            intervals,
            interval_hours,
            rtol=0.0,
            atol=1e-10,
        ):
            raise ValueError("Hydrograph hours must be strictly increasing and evenly spaced")
        interval_minutes = interval_hours * 60.0
        rounded_minutes = round(interval_minutes)
        if rounded_minutes < 1 or not math.isclose(
            interval_minutes,
            rounded_minutes,
            rel_tol=0.0,
            abs_tol=1e-8,
        ):
            raise ValueError("Hydrograph interval must be a positive whole number of minutes")
        if rounded_minutes % 60 == 0:
            interval_str = f"{rounded_minutes // 60}HOUR"
        else:
            interval_str = f"{rounded_minutes}MIN"

        # Format values as fixed-width (8 chars each, 10 values per line)
        # Flow/Stage hydrographs use values only (not time-value pairs)
        formatted_rows = []
        for i in range(0, num_values, 10):
            row_values = values[i:i+10]
            formatted_rows.append(''.join(
                RasUnsteady._format_fixed_width_value(v, max_decimals=max_decimals)
                for v in row_values
            ))

        # Read the file
        with open(
            unsteady_path,
            'r',
            encoding='utf-8',
            errors='ignore',
            newline='',
        ) as f:
            lines = f.readlines()
        newline = RasUnsteady._detect_line_ending(lines)
        formatted_lines = [row + newline for row in formatted_rows]

        # Find the target boundary
        target_boundary_idx = None
        for idx, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                if has_1d_selector or has_2d_selector:
                    loc_line = line[len('Boundary Location='):]
                    parts = [p.strip() for p in loc_line.split(',')]
                    if has_1d_selector:
                        match = (
                            len(parts) >= 3
                            and parts[0] == river
                            and parts[1] == reach
                            and parts[2] == station
                        )
                    else:
                        match = (
                            len(parts) >= 8
                            and parts[5] == area_2d
                            and parts[7] == bc_line
                        )
                    if match:
                        target_boundary_idx = idx
                        break
                else:
                    # No location filter - find first boundary with matching bc_type
                    # Scan ahead to check bc_type
                    for j in range(idx + 1, min(idx + 50, len(lines))):
                        if lines[j].startswith('Boundary Location='):
                            break
                        if lines[j].startswith(table_keyword):
                            target_boundary_idx = idx
                            break
                    if target_boundary_idx is not None:
                        break

        if target_boundary_idx is None:
            if has_1d_selector:
                loc_str = f"{river}/{reach}/{station}"
            elif has_2d_selector:
                loc_str = f"{area_2d}/{bc_line}"
            else:
                loc_str = "first matching"
            logger.warning(f"Boundary not found for {bc_type}: {loc_str}")
            return False

        # Scan the boundary block for relevant lines
        block_start = target_boundary_idx + 1
        table_header_idx = None
        interval_idx = None
        dss_file_idx = None
        dss_path_idx = None
        use_dss_idx = None
        old_data_start = None
        old_data_end = None
        block_end = next(
            block['end_idx'] for block in RasUnsteady._find_boundary_blocks(lines)
            if block['start_idx'] == target_boundary_idx
        )

        i = block_start
        while i < block_end:
            line = lines[i]

            if line.startswith('Boundary Location='):
                block_end = i
                break
            elif line.startswith('Interval='):
                interval_idx = i
            elif line.startswith(table_keyword):
                table_header_idx = i
                # Check if there are existing inline data lines
                try:
                    old_count = int(line.replace(table_keyword, '').strip())
                except ValueError:
                    old_count = 0
                if old_count > 0:
                    old_data_start = i + 1
                    # Find end of old data
                    for k in range(old_data_start, len(lines)):
                        data_line = lines[k]
                        if '=' in data_line or data_line.startswith('Boundary Location='):
                            old_data_end = k
                            break
                    else:
                        old_data_end = len(lines)
            elif line.startswith('DSS File='):
                dss_file_idx = i
            elif line.startswith('DSS Path='):
                dss_path_idx = i
            elif line.startswith('Use DSS='):
                use_dss_idx = i

            i += 1

        # Step 1: Remove old inline data (if any)
        lines_removed = 0
        if old_data_start is not None and old_data_end is not None and old_data_end > old_data_start:
            del lines[old_data_start:old_data_end]
            lines_removed = old_data_end - old_data_start
            # Adjust indices
            for attr in ['interval_idx', 'dss_file_idx', 'dss_path_idx', 'use_dss_idx']:
                val = locals().get(attr)
                if val is not None and val > old_data_start:
                    locals()[attr] = val - lines_removed
            # Re-read adjusted indices from locals
            if interval_idx is not None and interval_idx > old_data_start:
                interval_idx -= lines_removed
            if dss_file_idx is not None and dss_file_idx > old_data_start:
                dss_file_idx -= lines_removed
            if dss_path_idx is not None and dss_path_idx > old_data_start:
                dss_path_idx -= lines_removed
            if use_dss_idx is not None and use_dss_idx > old_data_start:
                use_dss_idx -= lines_removed

        # Step 2: Update table header with new count
        if table_header_idx is not None:
            lines[table_header_idx] = f'{table_keyword} {num_values} {newline}'
        else:
            # Insert table header after Interval line (or after boundary location)
            insert_pos = interval_idx + 1 if interval_idx is not None else target_boundary_idx + 1
            lines.insert(insert_pos, f'{table_keyword} {num_values} {newline}')
            table_header_idx = insert_pos
            # Adjust indices after insertion
            if interval_idx is not None and interval_idx >= insert_pos:
                interval_idx += 1
            if dss_file_idx is not None and dss_file_idx >= insert_pos:
                dss_file_idx += 1
            if dss_path_idx is not None and dss_path_idx >= insert_pos:
                dss_path_idx += 1
            if use_dss_idx is not None and use_dss_idx >= insert_pos:
                use_dss_idx += 1

        # Step 3: Insert new inline data right after table header
        insert_pos = table_header_idx + 1
        for j, data_line in enumerate(formatted_lines):
            lines.insert(insert_pos + j, data_line)
        lines_inserted = len(formatted_lines)

        # Adjust indices for inserted lines
        if interval_idx is not None and interval_idx >= insert_pos:
            interval_idx += lines_inserted
        if dss_file_idx is not None and dss_file_idx >= insert_pos:
            dss_file_idx += lines_inserted
        if dss_path_idx is not None and dss_path_idx >= insert_pos:
            dss_path_idx += lines_inserted
        if use_dss_idx is not None and use_dss_idx >= insert_pos:
            use_dss_idx += lines_inserted

        # Step 4: Update Interval line
        if interval_idx is not None:
            lines[interval_idx] = f'Interval={interval_str}{newline}'
        else:
            # Insert interval before table header
            lines.insert(table_header_idx, f'Interval={interval_str}{newline}')
            # Adjust all indices after this insertion
            if dss_file_idx is not None and dss_file_idx >= table_header_idx:
                dss_file_idx += 1
            if dss_path_idx is not None and dss_path_idx >= table_header_idx:
                dss_path_idx += 1
            if use_dss_idx is not None and use_dss_idx >= table_header_idx:
                use_dss_idx += 1

        # Step 5: Set Use DSS=False and clear DSS File/Path
        if use_dss_idx is not None:
            lines[use_dss_idx] = f'Use DSS=False{newline}'
        else:
            # Recompute after table insertion: the final boundary ends before
            # global meteorology/non-Newtonian settings, not at end of file.
            block_end = next(
                block['end_idx'] for block in RasUnsteady._find_boundary_blocks(lines)
                if block['start_idx'] == target_boundary_idx
            )
            lines.insert(block_end, f'Use DSS=False{newline}')
        if dss_file_idx is not None:
            lines[dss_file_idx] = f'DSS File={newline}'
        if dss_path_idx is not None:
            lines[dss_path_idx] = f'DSS Path={newline}'

        # Write updated content back to file
        RasUnsteady._atomic_write_lines(unsteady_path, lines)

        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
            except Exception as exc:
                logger.debug("boundaries_df refresh skipped: %s", exc)

        peak_value = float(np.max(values))
        logger.info(
            f"Updated {bc_type} inline hydrograph in {unsteady_path.name}: "
            f"{num_values} values, interval={interval_str}, "
            f"peak={peak_value:.2f}"
        )
        return True

    @staticmethod
    @log_call
    def set_flow_hydrograph_slope(
        unsteady_file: Union[str, Path],
        eg_slope: float,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        area_2d: Optional[str] = None,
        bc_line: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Add or update the energy-grade ``Flow Hydrograph Slope=`` line on a
        Flow Hydrograph boundary in a HEC-RAS unsteady flow file (.u##).

        ``Flow Hydrograph Slope=`` is the energy-grade slope HEC-RAS uses to
        distribute Flow Hydrograph inflow along a 2D Flow Area perimeter BC
        line (Tutorial 2, "Creating a Simple 2D Model"). It is a property of
        the Flow Hydrograph BC, not a generic boundary parameter; this writer
        therefore only operates on blocks that already declare a
        ``Flow Hydrograph=<count>`` keyword.

        Behavior
        --------
        - **Update path**: if a ``Flow Hydrograph Slope=`` line already exists
          inside the matched boundary block, its value is overwritten in place
          and no other line is touched.
        - **Insert path**: if no slope line exists, a new line is inserted in
          the canonical position observed in HEC-RAS-emitted output: after
          ``Flow Hydrograph QMult=`` if present, otherwise after
          ``Stage Hydrograph TW Check=`` if present, otherwise immediately
          before the first DSS metadata line (``DSS Path=``, ``DSS File=``,
          or ``Use DSS=``), otherwise just before the first ``=`` line that
          follows the inline hydrograph data.

        DSS path/file, Use DSS, Interval, ``Flow Hydrograph=`` count, and
        inline hydrograph data are never altered. The companion writers
        (``set_boundary_dss_link``, ``set_boundary_inline_hydrograph``) can
        be used freely before or after this call.

        Format conventions observed in real HEC-RAS .u## files
        ------------------------------------------------------
        HEC-RAS emits the line as ``Flow Hydrograph Slope= <value> `` — note
        the single leading space after ``=`` and the single trailing space
        before the newline, matching the surrounding ``Flow Hydrograph QMult=``
        line. This writer mirrors that spacing on both update and insert.

        Target resolution
        -----------------
        Provide *exactly one* of:

        - ``(river, reach, station)`` for a 1D river boundary.
        - ``(area_2d, bc_line)`` for a 2D BC line on a 2D Flow Area perimeter.
          ``bc_line`` is required: a Flow Hydrograph distribution slope is
          tied to a specific BC line, never area-wide.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        eg_slope : float
            Energy-grade slope (m/m or ft/ft). Must be in the inclusive range
            ``[1e-7, 1.0]`` and finite.
        river, reach, station : str, optional
            1D location selector. All three must be provided together.
        area_2d, bc_line : str, optional
            2D location selector. Both must be provided together.
        ras_object : optional
            Custom RAS object to use instead of the global one. When
            initialized for a project, ``boundaries_df`` is refreshed after
            the write.

        Returns
        -------
        Dict[str, Any]
            Reviewable before/after metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): the matched ``Boundary Location=``
              value (without the leading ``Boundary Location=``)
            - ``bc_type`` (str): always ``'Flow Hydrograph'`` on success
            - ``previous_eg_slope`` (float | None): prior slope value, or
              ``None`` if no ``Flow Hydrograph Slope=`` line existed
            - ``new_eg_slope`` (float): slope written
            - ``updated_in_place`` (bool): True when an existing slope line
              was overwritten without insertion
            - ``lines_inserted`` (int): 1 if a new line was inserted, else 0
            - ``insert_anchor`` (str | None): the keyword anchor used to
              place the new line (``'Flow Hydrograph QMult='``,
              ``'Stage Hydrograph TW Check='``, ``'DSS Path='``,
              ``'DSS File='``, ``'Use DSS='``, or ``'<inline-data-tail>'``);
              ``None`` on update path
            - ``boundaries_df_refreshed`` (bool): True when ``ras_object``
              ``boundaries_df`` was refreshed after the write
            - ``block_before`` (str): boundary block text before the edit
            - ``block_after`` (str): boundary block text after the edit

        Raises
        ------
        ValueError
            If ``eg_slope`` is non-numeric, non-finite, or outside
            ``[1e-7, 1.0]``; if the target selectors are inconsistent (both
            1D and 2D, or neither); if a 1D selector is partial; if a 2D
            selector is missing ``bc_line``; if the matched block is not a
            Flow Hydrograph (e.g., Normal Depth, Stage Hydrograph, Rating
            Curve, Gate Opening); or if no boundary in the file matches the
            selectors.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        Update an existing 2D Flow Hydrograph distribution slope:

        >>> from ras_commander import RasUnsteady
        >>> result = RasUnsteady.set_flow_hydrograph_slope(
        ...     "BaldEagleDamBrk.u02",
        ...     eg_slope=0.001,
        ...     area_2d="BaldEagleCr",
        ...     bc_line="Upstream Inflow",
        ... )
        >>> result["new_eg_slope"], result["updated_in_place"]
        (0.001, True)

        Add a slope line to a Flow Hydrograph block that has none yet:

        >>> result = RasUnsteady.set_flow_hydrograph_slope(
        ...     "project.u01",
        ...     eg_slope=0.0007,
        ...     area_2d="Upper 2D Area",
        ...     bc_line="Upstream Q",
        ... )
        >>> result["lines_inserted"], result["insert_anchor"]
        (1, 'DSS Path=')

        See Also
        --------
        set_boundary_dss_link : Convert inline BC to DSS-linked.
        set_boundary_inline_hydrograph : Write inline hydrograph table.
        """
        # 1) Validate slope. `numbers.Real` accepts Python int/float plus
        # numpy scalars (e.g. np.float64 returned from `boundaries_df`
        # columns), which `isinstance(x, (int, float))` does NOT under
        # NumPy 2.x. The bool-subclass-of-int guard fires first.
        if isinstance(eg_slope, bool) or not isinstance(eg_slope, numbers.Real):
            raise ValueError(
                f"eg_slope must be a real number, got {type(eg_slope).__name__}"
            )
        slope = float(eg_slope)
        if not np.isfinite(slope):
            raise ValueError(f"eg_slope must be finite, got {slope!r}")
        if not (1e-7 <= slope <= 1.0):
            raise ValueError(
                f"eg_slope {slope!r} is outside the supported range [1e-7, 1.0]"
            )

        # 2) Validate target selectors
        has_1d = any(x is not None for x in (river, reach, station))
        has_2d = any(x is not None for x in (area_2d, bc_line))
        if has_1d == has_2d:
            raise ValueError(
                "Provide exactly one selector group: (river, reach, station) "
                "OR (area_2d, bc_line)"
            )
        if has_1d and not (river and reach and station):
            raise ValueError(
                "1D selector requires all of river, reach, and station"
            )
        if has_2d and not (area_2d and bc_line):
            raise ValueError(
                "2D selector requires both area_2d and bc_line"
            )

        # 3) Resolve unsteady file path
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        # 4) Read file and find target Boundary Location block
        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        def _matches_location(loc_value: str) -> bool:
            parts = [p.strip() for p in loc_value.split(',')]
            if has_1d:
                return (
                    len(parts) >= 3
                    and parts[0] == river
                    and parts[1] == reach
                    and parts[2] == station
                )
            if len(parts) < 6 or parts[5] != area_2d:
                return False
            if len(parts) < 8 or parts[7] != bc_line:
                return False
            return True

        boundary_idx = None
        matched_loc = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                if _matches_location(loc_value):
                    boundary_idx = i
                    matched_loc = loc_value
                    break

        if boundary_idx is None:
            sel = (
                f"river={river!r}/reach={reach!r}/station={station!r}"
                if has_1d
                else f"area_2d={area_2d!r}/bc_line={bc_line!r}"
            )
            raise ValueError(
                f"No boundary matched in {unsteady_path.name} for {sel}. "
                f"This function only edits Flow Hydrograph boundaries that "
                f"already exist as `Boundary Location=` blocks."
            )

        # 5) Walk the block; verify it is a Flow Hydrograph; locate slope/QMult/
        #    TW-check / DSS metadata indices; and find the inline-data tail.
        FLOW_HYDROGRAPH_HEADER = 'Flow Hydrograph='
        SLOPE_KEY = 'Flow Hydrograph Slope='
        QMULT_KEY = 'Flow Hydrograph QMult='
        TW_CHECK_KEY = 'Stage Hydrograph TW Check='
        DSS_LINE_KEYS = ('DSS Path=', 'DSS File=', 'Use DSS=')

        flow_header_idx: Optional[int] = None
        slope_idx: Optional[int] = None
        qmult_idx: Optional[int] = None
        tw_check_idx: Optional[int] = None
        first_dss_idx: Optional[int] = None
        first_dss_keyword: Optional[str] = None
        # First post-data `=` line (used as last-resort insert anchor)
        first_post_data_eq_idx: Optional[int] = None
        # Clamp the per-block scan range explicitly so sub-pass 2 cannot
        # spill into the next boundary if sub-pass 1 hits the safety cap
        # before finding the next `Boundary Location=`. Real blocks never
        # exceed ~80 lines (Muncie + full Met BC trailer is ~70), but
        # a hard clamp eliminates a silent-misplacement failure mode.
        BLOCK_SCAN_CAP = 1000
        block_end = min(boundary_idx + 1 + BLOCK_SCAN_CAP, len(lines))

        # Sub-pass 1: confirm the block is a Flow Hydrograph and locate header.
        j = boundary_idx + 1
        while j < block_end:
            line = lines[j]
            if line.startswith('Boundary Location='):
                block_end = j
                break
            if line.startswith(FLOW_HYDROGRAPH_HEADER):
                flow_header_idx = j
            j += 1

        if flow_header_idx is None:
            raise ValueError(
                f"Boundary at {matched_loc.strip()!r} is not a Flow Hydrograph "
                f"(no `Flow Hydrograph=<count>` header in block); "
                f"`Flow Hydrograph Slope=` only applies to Flow Hydrograph BCs"
            )

        # Sub-pass 2: from after the inline data, find anchors.
        try:
            count = int(lines[flow_header_idx].replace(FLOW_HYDROGRAPH_HEADER, '').split(',')[0].strip())
        except (ValueError, IndexError):
            count = 0
        # Inline-data lines run from flow_header_idx + 1 until the first line
        # that contains '=' (mirrors the convention used by sibling writers).
        post_data_idx = flow_header_idx + 1
        if count > 0:
            for k in range(flow_header_idx + 1, block_end):
                if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                    post_data_idx = k
                    break
            else:
                post_data_idx = block_end

        for j in range(post_data_idx, block_end):
            line = lines[j]
            if line.startswith(SLOPE_KEY) and slope_idx is None:
                slope_idx = j
            elif line.startswith(QMULT_KEY) and qmult_idx is None:
                qmult_idx = j
            elif line.startswith(TW_CHECK_KEY) and tw_check_idx is None:
                tw_check_idx = j
            else:
                for dss_kw in DSS_LINE_KEYS:
                    if line.startswith(dss_kw) and first_dss_idx is None:
                        first_dss_idx = j
                        first_dss_keyword = dss_kw
                        break
            if first_post_data_eq_idx is None and '=' in line:
                first_post_data_eq_idx = j

        block_before = ''.join(lines[boundary_idx:block_end])

        previous_eg_slope: Optional[float] = None
        if slope_idx is not None:
            payload = lines[slope_idx].replace(SLOPE_KEY, '').strip()
            try:
                previous_eg_slope = float(payload.split(',')[0].strip())
            except (ValueError, IndexError):
                previous_eg_slope = None

        # 6) Compose new line and apply edit. HEC-RAS emits this line with a
        # leading space after `=` and a trailing space before the newline:
        #     `Flow Hydrograph Slope= 0.0005 \n`
        new_slope_line = f'Flow Hydrograph Slope= {slope} \n'

        lines_inserted = 0
        updated_in_place = False
        insert_anchor: Optional[str] = None

        if slope_idx is not None:
            lines[slope_idx] = new_slope_line
            updated_in_place = True
        else:
            if qmult_idx is not None:
                insert_pos = qmult_idx + 1
                insert_anchor = QMULT_KEY
            elif tw_check_idx is not None:
                insert_pos = tw_check_idx + 1
                insert_anchor = TW_CHECK_KEY
            elif first_dss_idx is not None:
                insert_pos = first_dss_idx
                insert_anchor = first_dss_keyword
            elif first_post_data_eq_idx is not None:
                insert_pos = first_post_data_eq_idx
                insert_anchor = '<inline-data-tail>'
            else:
                # Last resort: end of block. Should not happen for a real
                # Flow Hydrograph block but kept for robustness.
                insert_pos = block_end
                insert_anchor = '<block-end>'
            lines.insert(insert_pos, new_slope_line)
            lines_inserted = 1

        # Recompute block end for the after-snapshot
        new_block_end = boundary_idx + 1
        while (
            new_block_end < len(lines)
            and not lines[new_block_end].startswith('Boundary Location=')
        ):
            new_block_end += 1
        block_after = ''.join(lines[boundary_idx:new_block_end])

        # 7) Persist file
        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        # 8) Refresh boundaries_df where possible
        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Flow Hydrograph Slope in %s: matched=%s, slope=%s, "
            "updated_in_place=%s, anchor=%s",
            unsteady_path.name,
            matched_loc.strip(),
            slope,
            updated_in_place,
            insert_anchor,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'bc_type': 'Flow Hydrograph',
            'previous_eg_slope': previous_eg_slope,
            'new_eg_slope': slope,
            'updated_in_place': updated_in_place,
            'lines_inserted': lines_inserted,
            'insert_anchor': insert_anchor,
            'boundaries_df_refreshed': boundaries_df_refreshed,
            'block_before': block_before,
            'block_after': block_after,
        }

    @staticmethod
    @log_call
    def set_flow_hydrograph_qmin(
        unsteady_file: Union[str, Path],
        qmin: float,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        area_2d: Optional[str] = None,
        bc_line: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Add or update the ``Flow Hydrograph QMin=`` (minimum flow) line on a
        Flow Hydrograph boundary in a HEC-RAS unsteady flow file (.u##).

        The minimum flow value prevents HEC-RAS from applying flows below
        this threshold during the simulation. It is a property of the Flow
        Hydrograph BC.

        Behavior
        --------
        - **Update path**: if a ``Flow Hydrograph QMin=`` line already exists
          inside the matched boundary block, its value is overwritten in place.
        - **Insert path**: if no QMin line exists, a new line is inserted after
          ``Flow Hydrograph QMult=`` if present, otherwise after
          ``Stage Hydrograph TW Check=``, otherwise before the first DSS
          metadata line, otherwise just before the first ``=`` line that
          follows the inline hydrograph data.

        Target resolution
        -----------------
        Provide *exactly one* of:

        - ``(river, reach, station)`` for a 1D river boundary.
        - ``(area_2d, bc_line)`` for a 2D BC line on a 2D Flow Area perimeter.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        qmin : float
            Minimum flow value (cfs or cms). Must be non-negative and finite.
        river, reach, station : str, optional
            1D location selector. All three must be provided together.
        area_2d, bc_line : str, optional
            2D location selector. Both must be provided together.
        ras_object : optional
            Custom RAS object. ``boundaries_df`` is refreshed after the write.

        Returns
        -------
        Dict[str, Any]
            Reviewable before/after metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): matched ``Boundary Location=`` value
            - ``bc_type`` (str): always ``'Flow Hydrograph'``
            - ``previous_qmin`` (float | None): prior QMin value, or ``None``
            - ``new_qmin`` (float): QMin written
            - ``updated_in_place`` (bool): True when existing line overwritten
            - ``lines_inserted`` (int): 1 if new line inserted, else 0
            - ``insert_anchor`` (str | None): keyword anchor for placement
            - ``boundaries_df_refreshed`` (bool)
            - ``block_before`` (str): boundary block text before edit
            - ``block_after`` (str): boundary block text after edit

        Raises
        ------
        ValueError
            If ``qmin`` is non-numeric, non-finite, or negative; if target
            selectors are inconsistent; if matched block is not a Flow
            Hydrograph; or if no boundary matches the selectors.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        Set a minimum flow on a 1D boundary:

        >>> from ras_commander import RasUnsteady
        >>> result = RasUnsteady.set_flow_hydrograph_qmin(
        ...     "project.u01",
        ...     qmin=50.0,
        ...     river="White",
        ...     reach="Muncie",
        ...     station="15696.24",
        ... )
        >>> result["new_qmin"]
        50.0

        See Also
        --------
        set_flow_hydrograph_slope : Set energy-grade slope on Flow Hydrograph.
        update_flow_multiplier_by_station : Set QMult multiplier.
        """
        if isinstance(qmin, bool) or not isinstance(qmin, numbers.Real):
            raise ValueError(
                f"qmin must be a real number, got {type(qmin).__name__}"
            )
        qmin_val = float(qmin)
        if not np.isfinite(qmin_val):
            raise ValueError(f"qmin must be finite, got {qmin_val!r}")
        if qmin_val < 0:
            raise ValueError(f"qmin must be non-negative, got {qmin_val!r}")

        has_1d = any(x is not None for x in (river, reach, station))
        has_2d = any(x is not None for x in (area_2d, bc_line))
        if has_1d == has_2d:
            raise ValueError(
                "Provide exactly one selector group: (river, reach, station) "
                "OR (area_2d, bc_line)"
            )
        if has_1d and not (river and reach and station):
            raise ValueError(
                "1D selector requires all of river, reach, and station"
            )
        if has_2d and not (area_2d and bc_line):
            raise ValueError(
                "2D selector requires both area_2d and bc_line"
            )

        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        def _matches_location(loc_value: str) -> bool:
            parts = [p.strip() for p in loc_value.split(',')]
            if has_1d:
                return (
                    len(parts) >= 3
                    and parts[0] == river
                    and parts[1] == reach
                    and parts[2] == station
                )
            if len(parts) < 6 or parts[5] != area_2d:
                return False
            if len(parts) < 8 or parts[7] != bc_line:
                return False
            return True

        boundary_idx = None
        matched_loc = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                if _matches_location(loc_value):
                    boundary_idx = i
                    matched_loc = loc_value
                    break

        if boundary_idx is None:
            sel = (
                f"river={river!r}/reach={reach!r}/station={station!r}"
                if has_1d
                else f"area_2d={area_2d!r}/bc_line={bc_line!r}"
            )
            raise ValueError(
                f"No boundary matched in {unsteady_path.name} for {sel}. "
                f"This function only edits Flow Hydrograph boundaries that "
                f"already exist as `Boundary Location=` blocks."
            )

        FLOW_HYDROGRAPH_HEADER = 'Flow Hydrograph='
        QMIN_KEY = 'Flow Hydrograph QMin='
        QMULT_KEY = 'Flow Hydrograph QMult='
        TW_CHECK_KEY = 'Stage Hydrograph TW Check='
        DSS_LINE_KEYS = ('DSS Path=', 'DSS File=', 'Use DSS=')

        flow_header_idx: Optional[int] = None
        qmin_idx: Optional[int] = None
        qmult_idx: Optional[int] = None
        tw_check_idx: Optional[int] = None
        first_dss_idx: Optional[int] = None
        first_dss_keyword: Optional[str] = None
        first_post_data_eq_idx: Optional[int] = None
        BLOCK_SCAN_CAP = 1000
        block_end = min(boundary_idx + 1 + BLOCK_SCAN_CAP, len(lines))

        j = boundary_idx + 1
        while j < block_end:
            line = lines[j]
            if line.startswith('Boundary Location='):
                block_end = j
                break
            if line.startswith(FLOW_HYDROGRAPH_HEADER):
                flow_header_idx = j
            j += 1

        if flow_header_idx is None:
            raise ValueError(
                f"Boundary at {matched_loc.strip()!r} is not a Flow Hydrograph "
                f"(no `Flow Hydrograph=<count>` header in block); "
                f"`Flow Hydrograph QMin=` only applies to Flow Hydrograph BCs"
            )

        try:
            count = int(lines[flow_header_idx].replace(FLOW_HYDROGRAPH_HEADER, '').split(',')[0].strip())
        except (ValueError, IndexError):
            count = 0
        post_data_idx = flow_header_idx + 1
        if count > 0:
            for k in range(flow_header_idx + 1, block_end):
                if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                    post_data_idx = k
                    break
            else:
                post_data_idx = block_end

        for j in range(post_data_idx, block_end):
            line = lines[j]
            if line.startswith(QMIN_KEY) and qmin_idx is None:
                qmin_idx = j
            elif line.startswith(QMULT_KEY) and qmult_idx is None:
                qmult_idx = j
            elif line.startswith(TW_CHECK_KEY) and tw_check_idx is None:
                tw_check_idx = j
            else:
                for dss_kw in DSS_LINE_KEYS:
                    if line.startswith(dss_kw) and first_dss_idx is None:
                        first_dss_idx = j
                        first_dss_keyword = dss_kw
                        break
            if first_post_data_eq_idx is None and '=' in line:
                first_post_data_eq_idx = j

        block_before = ''.join(lines[boundary_idx:block_end])

        previous_qmin: Optional[float] = None
        if qmin_idx is not None:
            payload = lines[qmin_idx].replace(QMIN_KEY, '').strip()
            try:
                previous_qmin = float(payload.split(',')[0].strip())
            except (ValueError, IndexError):
                previous_qmin = None

        new_qmin_line = f'Flow Hydrograph QMin= {qmin_val} \n'

        lines_inserted = 0
        updated_in_place = False
        insert_anchor: Optional[str] = None

        if qmin_idx is not None:
            lines[qmin_idx] = new_qmin_line
            updated_in_place = True
        else:
            if qmult_idx is not None:
                insert_pos = qmult_idx + 1
                insert_anchor = QMULT_KEY
            elif tw_check_idx is not None:
                insert_pos = tw_check_idx + 1
                insert_anchor = TW_CHECK_KEY
            elif first_dss_idx is not None:
                insert_pos = first_dss_idx
                insert_anchor = first_dss_keyword
            elif first_post_data_eq_idx is not None:
                insert_pos = first_post_data_eq_idx
                insert_anchor = '<inline-data-tail>'
            else:
                insert_pos = block_end
                insert_anchor = '<block-end>'
            lines.insert(insert_pos, new_qmin_line)
            lines_inserted = 1

        new_block_end = boundary_idx + 1
        while (
            new_block_end < len(lines)
            and not lines[new_block_end].startswith('Boundary Location=')
        ):
            new_block_end += 1
        block_after = ''.join(lines[boundary_idx:new_block_end])

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Flow Hydrograph QMin in %s: matched=%s, qmin=%s, "
            "updated_in_place=%s, anchor=%s",
            unsteady_path.name,
            matched_loc.strip(),
            qmin_val,
            updated_in_place,
            insert_anchor,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'bc_type': 'Flow Hydrograph',
            'previous_qmin': previous_qmin,
            'new_qmin': qmin_val,
            'updated_in_place': updated_in_place,
            'lines_inserted': lines_inserted,
            'insert_anchor': insert_anchor,
            'boundaries_df_refreshed': boundaries_df_refreshed,
            'block_before': block_before,
            'block_after': block_after,
        }

    @staticmethod
    @log_call
    def set_normal_depth_boundary(
        unsteady_file: Union[str, Path],
        friction_slope: float,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        area_2d: Optional[str] = None,
        bc_line: Optional[str] = None,
        use_critical_fallback: bool = False,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Add or update a Normal Depth boundary condition for a target boundary
        in a HEC-RAS unsteady flow file (.u##).

        The method writes a ``Friction Slope=<slope>`` line (or
        ``Friction Slope=<slope>,<flag>`` when a flag is required, see below)
        into the matching boundary block. If the block already has a
        ``Friction Slope=`` line it is updated in place; otherwise the line is
        inserted immediately after the ``Boundary Location=`` line, and any
        other inline-table BC header (Flow Hydrograph, Stage Hydrograph,
        Lateral Inflow, Uniform Lateral Inflow, Precipitation Hydrograph,
        Rating Curve, Gate Name) plus its inline data and any DSS metadata
        lines (``Interval=``, ``DSS File=``, ``DSS Path=``, ``Use DSS=``) are
        stripped so the block ends up as a clean Normal Depth boundary.

        The function ONLY edits a boundary that already exists in the .u## as
        a ``Boundary Location=`` block. If the matched-by-name location is
        absent, ``ValueError`` is raised. Authoring brand-new boundary blocks
        from geometry definitions (``create-if-missing`` semantics with
        geometry-file validation) is tracked separately as a follow-up; see
        the *See Also* section.

        Format conventions observed in real HEC-RAS .u## files
        ------------------------------------------------------
        Both ``Friction Slope=<slope>`` and ``Friction Slope=<slope>,<flag>``
        forms appear in HEC-RAS-emitted files. 2D Normal Depth boundaries
        (e.g. on 2D BC lines) are typically written without the flag, while
        1D river Normal Depth boundaries usually include ``,0``. To stay
        compatible with both:

        - When **updating** an existing ``Friction Slope=`` line, the original
          flag presence is preserved unless ``use_critical_fallback=True``
          forces the flag to be present and set to ``1``.
        - When **inserting** a new line (type conversion or the block had no
          recognized type), the flag is omitted by default, and only emitted
          (as ``,1``) when ``use_critical_fallback=True``.

        Target resolution
        -----------------
        Provide *exactly one* of:

        - ``(river, reach, station)`` for a 1D river boundary, matched on the
          first three comma-separated fields of ``Boundary Location=``.
        - ``(area_2d, bc_line)`` for a 2D BC line attached to a 2D Flow Area,
          matched on the ``Boundary Location=`` 2D Flow Area name (field
          index 5) and the BC line / SA name (field index 7). For Normal
          Depth, ``bc_line`` is required: a Normal Depth boundary must attach
          to a specific 2D Flow Area perimeter BC line, never to the area as
          a whole.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        friction_slope : float
            Energy slope for the Normal Depth boundary (m/m or ft/ft). Must be
            in the inclusive range ``[1e-7, 1.0]``.
        river, reach, station : str, optional
            1D location selector. All three must be provided together and only
            when the 2D selectors are not used.
        area_2d : str, optional
            2D Flow Area name selector. Required for 2D targeting, and must be
            paired with ``bc_line``.
        bc_line : str, optional
            BC line name on the 2D Flow Area perimeter. Required for 2D
            targeting; Normal Depth never applies area-wide.
        use_critical_fallback : bool, default False
            Forces the flag to be present and set to ``1`` on the
            ``Friction Slope=`` line. When ``False`` (the default), the flag
            is omitted from newly inserted lines and preserved as-was for
            in-place updates. ``True`` writes ``Friction Slope=<slope>,1``.
        ras_object : optional
            Custom RAS object to use instead of the global one. When the object
            is initialized for a project, ``boundaries_df`` is refreshed after
            the write.

        Returns
        -------
        Dict[str, Any]
            Reviewable before/after metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): the matched ``Boundary Location=``
              line value (without the leading ``Boundary Location=``)
            - ``previous_bc_type`` (str | None): boundary type before the edit,
              or ``None`` if the block had no recognized type keyword
            - ``previous_friction_slope`` (float | None): prior slope value,
              or ``None`` if no Friction Slope line existed
            - ``new_friction_slope`` (float): slope written
            - ``flag`` (int | None): the integer flag written on the line
              (typically ``0`` or ``1``), or ``None`` when the line was
              written without a flag
            - ``lines_removed`` (int): count of old type-header / inline-data /
              DSS-metadata lines stripped during a type conversion
            - ``lines_inserted`` (int): 1 if a new ``Friction Slope=`` line was
              inserted, otherwise 0
            - ``updated_in_place`` (bool): True when an existing
              ``Friction Slope=`` line was overwritten without insertion
            - ``boundaries_df_refreshed`` (bool): True when ``ras_object``
              ``boundaries_df`` was refreshed after the write
            - ``block_before`` (str): the boundary block text before the edit
            - ``block_after`` (str): the boundary block text after the edit

        Raises
        ------
        ValueError
            If ``friction_slope`` is non-numeric, non-finite, or outside
            ``[1e-7, 1.0]``; if the target selectors are inconsistent (both
            1D and 2D selectors provided, or neither); if a 1D selector is
            partial; if a 2D selector is missing ``bc_line``; or if no
            boundary in the file matches the selectors.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        Set a Normal Depth boundary on a 2D BC line (writes
        ``Friction Slope=0.0003`` with no flag, matching the 2D format
        emitted by HEC-RAS for examples like BaldEagleCrkMulti2D):

        >>> from ras_commander import RasUnsteady
        >>> result = RasUnsteady.set_normal_depth_boundary(
        ...     "project.u01",
        ...     friction_slope=0.0003,
        ...     area_2d="BaldEagleCr",
        ...     bc_line="DSNormalDepth",
        ... )
        >>> result["new_friction_slope"], result["updated_in_place"]
        (0.0003, False)

        Update an existing Normal Depth slope on a 1D downstream boundary
        (preserves the original ``,<flag>`` form when present, e.g.
        ``Friction Slope=0.00064,0`` becomes ``Friction Slope=0.001,0``):

        >>> RasUnsteady.set_normal_depth_boundary(
        ...     "project.u01",
        ...     friction_slope=0.001,
        ...     river="White",
        ...     reach="Muncie",
        ...     station="237.6455",
        ... )

        See Also
        --------
        set_boundary_dss_link : Convert inline BC to DSS-linked.
        set_boundary_inline_hydrograph : Write inline hydrograph table.
        ras_commander.RasPrj.get_boundary_conditions : Parse boundaries to
            ``boundaries_df``.

        Notes
        -----
        **1D applicability**: Normal Depth is a downstream-only boundary
        condition for 1D reaches. HEC-RAS uses the Manning equation with
        the specified friction slope to compute the stage at the most
        downstream cross section. Do not apply this to upstream 1D
        boundaries — use Flow Hydrograph or Stage Hydrograph instead.

        **Follow-up scope (out of this function)**: validation that the
        selected boundary actually exists in the geometry file, and creating
        a brand-new ``Boundary Location=`` block when the boundary exists in
        geometry but is absent from the .u##. Tracked under a separate Linear
        ticket so the contracts for placement order, geometry discovery, and
        1D-vs-2D field padding can be designed end-to-end.
        """
        # 1) Validate slope. `numbers.Real` accepts Python int/float plus
        # numpy scalars (e.g. np.float64 returned from `boundaries_df`
        # columns), which `isinstance(x, (int, float))` does NOT under
        # NumPy 2.x. The bool-subclass-of-int guard fires first because
        # bool would otherwise pass through both checks.
        if isinstance(friction_slope, bool) or not isinstance(friction_slope, numbers.Real):
            raise ValueError(
                f"friction_slope must be a real number, got {type(friction_slope).__name__}"
            )
        fs = float(friction_slope)
        if not np.isfinite(fs):
            raise ValueError(f"friction_slope must be finite, got {fs!r}")
        if not (1e-7 <= fs <= 1.0):
            raise ValueError(
                f"friction_slope {fs!r} is outside the supported range [1e-7, 1.0]"
            )

        # 2) Validate target selectors
        has_1d = any(x is not None for x in (river, reach, station))
        has_2d = any(x is not None for x in (area_2d, bc_line))
        if has_1d == has_2d:
            raise ValueError(
                "Provide exactly one selector group: (river, reach, station) "
                "OR (area_2d, bc_line)"
            )
        if has_1d and not (river and reach and station):
            raise ValueError(
                "1D selector requires all of river, reach, and station"
            )
        if has_2d and not (area_2d and bc_line):
            # Normal Depth on a 2D Flow Area perimeter must attach to a
            # specific BC line. There is no "area-wide" Normal Depth — that
            # only makes sense for area-wide types (e.g. Precipitation
            # Hydrograph), not for Normal Depth.
            raise ValueError(
                "2D selector requires both area_2d and bc_line for Normal Depth"
            )

        # 3) Resolve unsteady file path (allow short numbers when ras is set)
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        # 4) Read file and find target Boundary Location block
        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        def _matches_location(loc_value: str) -> bool:
            parts = [p.strip() for p in loc_value.split(',')]
            if has_1d:
                return (
                    len(parts) >= 3
                    and parts[0] == river
                    and parts[1] == reach
                    and parts[2] == station
                )
            # 2D layout: field 5 = 2D Flow Area name, field 7 = BC line name.
            # HEC-RAS emits both 8-field and 9-field forms for Boundary
            # Location; matching is keyed on field index, not field count.
            if len(parts) < 6 or parts[5] != area_2d:
                return False
            if len(parts) < 8 or parts[7] != bc_line:
                return False
            return True

        boundary_idx = None
        matched_loc = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                if _matches_location(loc_value):
                    boundary_idx = i
                    matched_loc = loc_value
                    break

        if boundary_idx is None:
            sel = (
                f"river={river!r}/reach={reach!r}/station={station!r}"
                if has_1d
                else f"area_2d={area_2d!r}/bc_line={bc_line!r}"
            )
            raise ValueError(
                f"No boundary matched in {unsteady_path.name} for {sel}. "
                f"This function only edits boundaries that already exist as "
                f"`Boundary Location=` blocks; create-if-missing semantics "
                f"are tracked as a follow-up."
            )

        # 5) Walk the block to identify Friction Slope, other BC type,
        #    DSS metadata lines, and BC-type-specific extra metadata that
        #    must be stripped on type conversion to Normal Depth.
        OTHER_BC_KEYWORDS = {
            'Flow Hydrograph=': 'Flow Hydrograph',
            'Stage Hydrograph=': 'Stage Hydrograph',
            'Lateral Inflow Hydrograph=': 'Lateral Inflow Hydrograph',
            'Uniform Lateral Inflow=': 'Uniform Lateral Inflow',
            'Uniform Lateral Inflow Hydrograph=': 'Uniform Lateral Inflow Hydrograph',
            'Precipitation Hydrograph=': 'Precipitation Hydrograph',
            'Rating Curve=': 'Rating Curve',
            'Gate Name=': 'Gate Opening',
            'Observed Stage and Flow Hydrograph=': 'Observed Stage and Flow',
        }
        DSS_METADATA_KEYS = ('Interval=', 'DSS File=', 'DSS Path=', 'Use DSS=')
        # Lines that real HEC-RAS Flow Hydrograph / Stage Hydrograph /
        # Lateral Inflow blocks carry alongside their inline data and DSS
        # metadata. Observed in Muncie.u01 and BaldEagleDamBrk.u02. These
        # are meaningless on a Normal Depth boundary and must be stripped
        # during type conversion or HEC-RAS will encounter unexpected
        # keys in the converted block.
        TYPE_SPECIFIC_EXTRAS = (
            'Flow Hydrograph Slope=',
            'Flow Hydrograph QMult=',
            'Flow Hydrograph QMin=',
            'Stage Hydrograph TW Check=',
            'Use Fixed Start Time=',
            'Fixed Start Date/Time=',
            'Is Critical Boundary=',
            'Critical Boundary Flow=',
        )

        block_end = len(lines)
        friction_idx = None
        other_type_idx = None
        other_type_keyword = None
        inline_data_start = None
        inline_data_end = None
        dss_metadata_idxs: List[int] = []
        type_extra_idxs: List[int] = []

        j = boundary_idx + 1
        while j < len(lines) and j < boundary_idx + 500:
            line = lines[j]
            if line.startswith('Boundary Location='):
                block_end = j
                break

            if line.startswith('Friction Slope='):
                friction_idx = j
            else:
                matched_other = False
                for kw in OTHER_BC_KEYWORDS:
                    if line.startswith(kw):
                        if other_type_idx is None:
                            other_type_idx = j
                            other_type_keyword = kw
                            try:
                                count = int(line.replace(kw, '').split(',')[0].strip())
                            except (ValueError, IndexError):
                                count = 0
                            if count > 0:
                                inline_data_start = j + 1
                                for k in range(inline_data_start, len(lines)):
                                    data_line = lines[k]
                                    if '=' in data_line or data_line.startswith(
                                        'Boundary Location='
                                    ):
                                        inline_data_end = k
                                        break
                                else:
                                    inline_data_end = len(lines)
                        matched_other = True
                        break
                if not matched_other:
                    matched_dss = False
                    for dss_kw in DSS_METADATA_KEYS:
                        if line.startswith(dss_kw):
                            dss_metadata_idxs.append(j)
                            matched_dss = True
                            break
                    if not matched_dss:
                        for extra_kw in TYPE_SPECIFIC_EXTRAS:
                            if line.startswith(extra_kw):
                                type_extra_idxs.append(j)
                                break
            j += 1

        block_before = ''.join(lines[boundary_idx:block_end])

        previous_friction_slope: Optional[float] = None
        previous_friction_flag: Optional[int] = None
        if friction_idx is not None:
            payload = lines[friction_idx].replace('Friction Slope=', '').strip()
            tokens = [t.strip() for t in payload.split(',')]
            try:
                previous_friction_slope = float(tokens[0])
            except (ValueError, IndexError):
                previous_friction_slope = None
            if len(tokens) >= 2 and tokens[1] != '':
                try:
                    previous_friction_flag = int(tokens[1])
                except ValueError:
                    previous_friction_flag = None

        if friction_idx is not None:
            previous_bc_type = 'Normal Depth'
        elif other_type_idx is not None:
            previous_bc_type = OTHER_BC_KEYWORDS.get(other_type_keyword)
        else:
            previous_bc_type = None

        # 6) Compose new line and apply edit. HEC-RAS emits both
        # ``Friction Slope=<slope>`` (typical for 2D BC lines) and
        # ``Friction Slope=<slope>,<flag>`` (typical for 1D river NDs);
        # preserve the form AND the flag value present on update, default
        # to no-flag on insert, and force flag=1 only when
        # ``use_critical_fallback=True``.
        if use_critical_fallback:
            flag: Optional[int] = 1
        elif friction_idx is not None and previous_friction_flag is not None:
            # Preserve the existing flag value (e.g. an existing flag=1 is
            # NOT silently reset to 0 when the user calls without
            # use_critical_fallback). The user opts into changing the flag
            # via the use_critical_fallback parameter.
            flag = previous_friction_flag
        else:
            flag = None
        new_fs_line = (
            f'Friction Slope={fs},{flag}\n' if flag is not None
            else f'Friction Slope={fs}\n'
        )

        lines_removed = 0
        lines_inserted = 0
        updated_in_place = False

        if friction_idx is not None:
            # Already a Normal Depth boundary — overwrite slope/flag in place.
            lines[friction_idx] = new_fs_line
            updated_in_place = True
        else:
            # Convert from another BC type (or fill in a type-less block).
            # Strip the prior type's header + inline data + DSS metadata
            # + any BC-type-specific extras (Flow Hydrograph QMult/Slope,
            # Stage Hydrograph TW Check, Use Fixed Start Time, etc.) so
            # the resulting Normal Depth block is structurally clean.
            delete_idxs: set = set()
            if other_type_idx is not None:
                delete_idxs.add(other_type_idx)
                if inline_data_start is not None and inline_data_end is not None:
                    for k in range(inline_data_start, inline_data_end):
                        delete_idxs.add(k)
            for d in dss_metadata_idxs:
                delete_idxs.add(d)
            for d in type_extra_idxs:
                delete_idxs.add(d)
            for idx in sorted(delete_idxs, reverse=True):
                del lines[idx]
                lines_removed += 1
            lines.insert(boundary_idx + 1, new_fs_line)
            lines_inserted = 1

        # Recompute end-of-block for the after-snapshot
        new_block_end = boundary_idx + 1
        while (
            new_block_end < len(lines)
            and not lines[new_block_end].startswith('Boundary Location=')
        ):
            new_block_end += 1
        block_after = ''.join(lines[boundary_idx:new_block_end])

        # 7) Persist file
        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        # 8) Refresh boundaries_df where possible
        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Normal Depth boundary in %s: matched=%s, slope=%s, flag=%s, "
            "removed=%d, inserted=%d, updated_in_place=%s",
            unsteady_path.name,
            matched_loc.strip(),
            fs,
            flag if flag is not None else 'omitted',
            lines_removed,
            lines_inserted,
            updated_in_place,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'previous_bc_type': previous_bc_type,
            'previous_friction_slope': previous_friction_slope,
            'new_friction_slope': fs,
            'flag': flag,
            'lines_removed': lines_removed,
            'lines_inserted': lines_inserted,
            'updated_in_place': updated_in_place,
            'boundaries_df_refreshed': boundaries_df_refreshed,
            'block_before': block_before,
            'block_after': block_after,
        }

    @staticmethod
    @log_call
    def set_stage_hydrograph_initial_stage(
        unsteady_file: Union[str, Path],
        use_initial_stage: bool,
        *,
        area_2d: str,
        bc_line: str,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Set the initial-stage flag on one exact 2D stage hydrograph.

        Writes ``Stage Hydrograph Use Initial Stage=0/1`` in the selected
        unsteady file. This controls initialization from the prescribed stage;
        it does not change stage ordinates, flow forcing, geometry or units.
        Supply an owned child copy. Other boundary bytes and line endings are
        preserved. Returns the selected location and before/after flag values.
        Missing, ambiguous or non-stage boundaries raise before any write.
        ``unsteady_file`` accepts a path or a project-bound unsteady number.
        No engine is run and no hydraulic acceptance is inferred.
        """
        if not isinstance(use_initial_stage, bool):
            raise TypeError("use_initial_stage must be bool")
        if any(
            not isinstance(value, str) or not value.strip()
            or any(c in value for c in ",\r\n")
            for value in (area_2d, bc_line)
        ):
            raise ValueError("area_2d and bc_line require nonempty exact names")
        path = RasUnsteady._resolve_unsteady_file_path(unsteady_file, ras_object)
        original = path.read_bytes()
        # Latin-1 is reversible for every byte. Only the ASCII flag is edited.
        lines = original.decode("latin-1").splitlines(keepends=True)
        blocks = [
            b for b in RasUnsteady._find_boundary_blocks(lines)
            if RasUnsteady._boundary_block_matches(
                b, None, None, None, area_2d.strip(), bc_line.strip()
            )
        ]
        if len(blocks) != 1 or blocks[0]["bc_type"] != "Stage Hydrograph":
            raise ValueError("exactly one matching Stage Hydrograph boundary required")
        block = blocks[0]
        keyword = "Stage Hydrograph Use Initial Stage="
        matches = [
            i for i in range(block["start_idx"] + 1, block["end_idx"])
            if lines[i].startswith(keyword)
        ]
        if len(matches) > 1:
            raise ValueError("duplicate initial-stage flags in selected boundary")
        previous = None
        newline = RasUnsteady._detect_line_ending(lines)
        replacement = keyword + str(int(use_initial_stage)) + newline
        if matches:
            index = matches[0]
            previous = lines[index][len(keyword):].strip()
            if previous not in {"0", "1"}:
                raise ValueError("initial-stage flag must be 0 or 1")
            ending = lines[index][len(lines[index].rstrip("\r\n")):]
            lines[index] = keyword + str(int(use_initial_stage)) + ending
        else:
            index = next(
                (i for i in range(block["start_idx"] + 1, block["end_idx"])
                 if lines[i].startswith(("DSS Path=", "DSS File=", "Use DSS="))),
                block["end_idx"],
            )
            if index > 0 and not lines[index - 1].endswith(("\r", "\n")):
                raise ValueError("selected boundary lacks a terminating newline")
            lines.insert(index, replacement)
        path.write_bytes("".join(lines).encode("latin-1"))
        return {
            "unsteady_file": str(path),
            "matched_location": block["location"],
            "previous_use_initial_stage": None if previous is None else previous == "1",
            "use_initial_stage": use_initial_stage,
            "updated_in_place": bool(matches),
        }

    @staticmethod
    @log_call
    def set_stage_hydrograph_tw_check(
        unsteady_file: Union[str, Path],
        tw_check: int,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        area_2d: Optional[str] = None,
        bc_line: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Add or update a Stage Hydrograph TW Check flag on a Flow Hydrograph
        boundary in a HEC-RAS unsteady flow file (.u##).

        Despite the misleading keyword name ``Stage Hydrograph TW Check=``,
        this field appears inside **Flow Hydrograph** boundary blocks in
        HEC-RAS-emitted .u## files.  It controls whether HEC-RAS performs a
        tailwater check for the boundary (0 = disabled, 1 = enabled).

        Behavior
        --------
        - **Update path**: if a ``Stage Hydrograph TW Check=`` line already
          exists in the matched boundary block, its value is overwritten in
          place.
        - **Insert path**: if no TW Check line exists, a new line is inserted
          in the canonical position: after ``Flow Hydrograph QMult=`` if
          present, otherwise after ``Flow Hydrograph Slope=`` if present,
          otherwise immediately before the first DSS metadata line
          (``DSS Path=``, ``DSS File=``, ``Use DSS=``), otherwise just before
          the first ``=`` line after the inline hydrograph data.

        Target resolution
        -----------------
        Provide *exactly one* of:

        - ``(river, reach, station)`` for a 1D river boundary.
        - ``(area_2d, bc_line)`` for a 2D BC line on a 2D Flow Area perimeter.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        tw_check : int
            Tailwater check flag.  Must be 0 (disabled) or 1 (enabled).
        river, reach, station : str, optional
            1D location selector.  All three must be provided together.
        area_2d, bc_line : str, optional
            2D location selector.  Both must be provided together.
        ras_object : optional
            Custom RAS object.  When initialized for a project,
            ``boundaries_df`` is refreshed after the write.

        Returns
        -------
        Dict[str, Any]
            Reviewable metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): the matched ``Boundary Location=``
            - ``bc_type`` (str): always ``'Flow Hydrograph'``
            - ``previous_tw_check`` (int | None): prior value, or ``None``
            - ``new_tw_check`` (int): value written
            - ``updated_in_place`` (bool): True if existing line overwritten
            - ``lines_inserted`` (int): 1 if new line inserted, else 0
            - ``insert_anchor`` (str | None): keyword anchor used for insert
            - ``boundaries_df_refreshed`` (bool)
            - ``block_before`` (str): boundary block text before edit
            - ``block_after`` (str): boundary block text after edit

        Raises
        ------
        ValueError
            If ``tw_check`` is not 0 or 1; if selectors are invalid; if the
            matched block is not a Flow Hydrograph.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        Enable TW check on a 2D Flow Hydrograph boundary:

        >>> result = RasUnsteady.set_stage_hydrograph_tw_check(
        ...     "BaldEagleDamBrk.u02",
        ...     tw_check=1,
        ...     area_2d="BaldEagleCr",
        ...     bc_line="Upstream Inflow",
        ... )
        >>> result["new_tw_check"]
        1

        See Also
        --------
        set_flow_hydrograph_slope : Set distribution slope on Flow Hydrograph.
        """
        # 1) Validate tw_check
        if not isinstance(tw_check, int) or isinstance(tw_check, bool):
            raise ValueError(
                f"tw_check must be an integer (0 or 1), got {type(tw_check).__name__}"
            )
        if tw_check not in (0, 1):
            raise ValueError(
                f"tw_check must be 0 or 1, got {tw_check!r}"
            )

        # 2) Validate target selectors
        has_1d = any(x is not None for x in (river, reach, station))
        has_2d = any(x is not None for x in (area_2d, bc_line))
        if has_1d == has_2d:
            raise ValueError(
                "Provide exactly one selector group: (river, reach, station) "
                "OR (area_2d, bc_line)"
            )
        if has_1d and not (river and reach and station):
            raise ValueError(
                "1D selector requires all of river, reach, and station"
            )
        if has_2d and not (area_2d and bc_line):
            raise ValueError(
                "2D selector requires both area_2d and bc_line"
            )

        # 3) Resolve unsteady file path
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        # 4) Read file and find target Boundary Location block
        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        def _matches_location(loc_value: str) -> bool:
            parts = [p.strip() for p in loc_value.split(',')]
            if has_1d:
                return (
                    len(parts) >= 3
                    and parts[0] == river
                    and parts[1] == reach
                    and parts[2] == station
                )
            if len(parts) < 6 or parts[5] != area_2d:
                return False
            if len(parts) < 8 or parts[7] != bc_line:
                return False
            return True

        boundary_idx = None
        matched_loc = ''
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc = line[len('Boundary Location='):]
                if _matches_location(loc):
                    boundary_idx = i
                    matched_loc = loc
                    break

        sel = (
            f"river={river!r}, reach={reach!r}, station={station!r}"
            if has_1d
            else f"area_2d={area_2d!r}, bc_line={bc_line!r}"
        )
        if boundary_idx is None:
            raise ValueError(
                f"No boundary matched in {unsteady_path.name} for {sel}. "
                f"This function only edits Flow Hydrograph boundaries that "
                f"already exist as `Boundary Location=` blocks."
            )

        # 5) Walk the block; verify it is a Flow Hydrograph; locate anchors.
        FLOW_HYDROGRAPH_HEADER = 'Flow Hydrograph='
        TW_CHECK_KEY = 'Stage Hydrograph TW Check='
        SLOPE_KEY = 'Flow Hydrograph Slope='
        QMULT_KEY = 'Flow Hydrograph QMult='
        DSS_LINE_KEYS = ('DSS Path=', 'DSS File=', 'Use DSS=')

        flow_header_idx: Optional[int] = None
        tw_check_idx: Optional[int] = None
        slope_idx: Optional[int] = None
        qmult_idx: Optional[int] = None
        first_dss_idx: Optional[int] = None
        first_dss_keyword: Optional[str] = None
        first_post_data_eq_idx: Optional[int] = None

        BLOCK_SCAN_CAP = 1000
        block_end = min(boundary_idx + 1 + BLOCK_SCAN_CAP, len(lines))

        j = boundary_idx + 1
        while j < block_end:
            line = lines[j]
            if line.startswith('Boundary Location='):
                block_end = j
                break
            if line.startswith(FLOW_HYDROGRAPH_HEADER):
                flow_header_idx = j
            j += 1

        if flow_header_idx is None:
            raise ValueError(
                f"Boundary at {matched_loc.strip()!r} is not a Flow Hydrograph "
                f"(no `Flow Hydrograph=<count>` header in block); "
                f"`Stage Hydrograph TW Check=` only applies to Flow Hydrograph BCs"
            )

        try:
            count = int(lines[flow_header_idx].replace(FLOW_HYDROGRAPH_HEADER, '').split(',')[0].strip())
        except (ValueError, IndexError):
            count = 0
        post_data_idx = flow_header_idx + 1
        if count > 0:
            for k in range(flow_header_idx + 1, block_end):
                if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                    post_data_idx = k
                    break
            else:
                post_data_idx = block_end

        for j in range(post_data_idx, block_end):
            line = lines[j]
            if line.startswith(TW_CHECK_KEY) and tw_check_idx is None:
                tw_check_idx = j
            elif line.startswith(SLOPE_KEY) and slope_idx is None:
                slope_idx = j
            elif line.startswith(QMULT_KEY) and qmult_idx is None:
                qmult_idx = j
            else:
                for dss_kw in DSS_LINE_KEYS:
                    if line.startswith(dss_kw) and first_dss_idx is None:
                        first_dss_idx = j
                        first_dss_keyword = dss_kw
                        break
            if first_post_data_eq_idx is None and '=' in line:
                first_post_data_eq_idx = j

        block_before = ''.join(lines[boundary_idx:block_end])

        previous_tw_check: Optional[int] = None
        if tw_check_idx is not None:
            payload = lines[tw_check_idx].replace(TW_CHECK_KEY, '').strip()
            try:
                previous_tw_check = int(payload)
            except ValueError:
                previous_tw_check = None

        # 6) Compose new line and apply edit.
        new_tw_line = f'Stage Hydrograph TW Check={tw_check}\n'

        lines_inserted = 0
        updated_in_place = False
        insert_anchor: Optional[str] = None

        if tw_check_idx is not None:
            lines[tw_check_idx] = new_tw_line
            updated_in_place = True
        else:
            if qmult_idx is not None:
                insert_pos = qmult_idx + 1
                insert_anchor = QMULT_KEY
            elif slope_idx is not None:
                insert_pos = slope_idx + 1
                insert_anchor = SLOPE_KEY
            elif first_dss_idx is not None:
                insert_pos = first_dss_idx
                insert_anchor = first_dss_keyword
            elif first_post_data_eq_idx is not None:
                insert_pos = first_post_data_eq_idx
                insert_anchor = '<inline-data-tail>'
            else:
                insert_pos = block_end
                insert_anchor = '<block-end>'
            lines.insert(insert_pos, new_tw_line)
            lines_inserted = 1

        new_block_end = boundary_idx + 1
        while (
            new_block_end < len(lines)
            and not lines[new_block_end].startswith('Boundary Location=')
        ):
            new_block_end += 1
        block_after = ''.join(lines[boundary_idx:new_block_end])

        # 7) Persist file
        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        # 8) Refresh boundaries_df where possible
        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Stage Hydrograph TW Check in %s: matched=%s, tw_check=%d, "
            "updated_in_place=%s, anchor=%s",
            unsteady_path.name,
            matched_loc.strip(),
            tw_check,
            updated_in_place,
            insert_anchor,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'bc_type': 'Flow Hydrograph',
            'previous_tw_check': previous_tw_check,
            'new_tw_check': tw_check,
            'updated_in_place': updated_in_place,
            'lines_inserted': lines_inserted,
            'insert_anchor': insert_anchor,
            'boundaries_df_refreshed': boundaries_df_refreshed,
            'block_before': block_before,
            'block_after': block_after,
        }

    @staticmethod
    @log_call
    def get_unique_dss_subbasins(
        unsteady_file: Union[str, Path],
        ras_object: Optional[Any] = None
    ) -> List[str]:
        """
        Get list of unique HMS subbasin names from DSS paths in unsteady file.

        This convenience function extracts the DSS Part B (location/subbasin)
        from all DSS-linked boundaries and returns the unique values. This is
        useful for identifying which HMS subbasins are used by the RAS model.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        List[str]
            Sorted list of unique subbasin names from DSS Part B

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> subbasins = RasUnsteady.get_unique_dss_subbasins("project.u01")
        >>> print(f"Model uses {len(subbasins)} HMS subbasins:")
        >>> for sb in subbasins[:10]:
        ...     print(f"  - {sb}")
        """
        df = RasUnsteady.get_dss_boundaries(unsteady_file, ras_object)

        if df.empty:
            return []

        # Get unique Part B values (subbasin names)
        subbasins = df['dss_part_b'].dropna().unique().tolist()
        subbasins = [s for s in subbasins if s]  # Remove empty strings
        subbasins.sort()

        logger.debug(f"Found {len(subbasins)} unique HMS subbasins in DSS paths")
        return subbasins

    @staticmethod
    def _find_station_blocks(
        blocks: List[Dict[str, Any]], river_station: str
    ) -> List[Dict[str, Any]]:
        """
        Return the boundary blocks a ``river_station`` selector names.

        The full ``Boundary Location=`` value wins, then an exact station,
        connection, area, pump station or BC line name, then an equal station
        number (``.4`` is ``0.40``). When none exists, the downstream station
        of a lateral range is tried the same way, and then a text selector
        matches as a substring. Those two must match one block: more than one
        raises ``ValueError``, as does an empty selector. A number never
        matches part of a location, so ``0.4`` cannot select ``10.4``.
        """
        key = river_station.strip()
        if not key:
            raise ValueError("river_station is empty")
        number = RasUnsteady._station_number(key)
        # HEC-RAS can pad fields with NUL, and a malformed location can be short
        named = [
            (b, [part.replace("\x00", "").strip() for part in b["parts"]] + [""] * 4)
            for b in blocks
        ]

        def equal_number(field: int) -> List[Dict[str, Any]]:
            return [
                b for b, parts in named
                if number and RasUnsteady._station_number(parts[field]) == number
            ]

        exact = (
            [b for b in blocks if b["location"].strip() == key]
            or [b for b, parts in named if key in (parts[2:3] + parts[4:8])]
            or equal_number(2)
        )
        if exact:
            return exact
        matches = [b for b, parts in named if key == parts[3]] or equal_number(3)
        if not matches and not number:
            matches = [
                b for b in blocks if river_station in f"Boundary Location={b['location']}"
            ]
        if len(matches) > 1:
            RasUnsteady._raise_ambiguous_station(river_station, matches)
        return matches

    @staticmethod
    def _station_number(station: str) -> Optional[Tuple[Decimal, str]]:
        """Return a station's (number, interpolation ``*``), or None if not numeric."""
        match = re.fullmatch(r'(-?(?:\d+\.?\d*|\.\d+))(\*?)', station)
        return (Decimal(match[1]), match[2]) if match else None

    @staticmethod
    def _find_station_block(
        blocks: List[Dict[str, Any]], river_station: str, for_multiplier: bool
    ) -> Optional[Dict[str, Any]]:
        """
        Return the one boundary block named by ``river_station``, or None.

        One location can hold a gate block and a flow block. A multiplier
        applies only to the flow block, so prefer it when setting one. Blocks
        at different locations stay ambiguous, whatever their types.
        """
        matches = RasUnsteady._find_station_blocks(blocks, river_station)
        if for_multiplier and len({b["location"].strip() for b in matches}) == 1:
            matches = [
                b for b in matches if b["bc_type"] in RasUnsteady._FLOW_MULTIPLIER_TYPES
            ] or matches
        if len(matches) > 1:
            RasUnsteady._raise_ambiguous_station(river_station, matches)
        return matches[0] if matches else None

    @staticmethod
    def _raise_ambiguous_station(river_station: str, blocks: List[Dict[str, Any]]) -> None:
        """Raise ValueError listing the locations a selector matched."""
        locations = [b["location"].strip() for b in blocks]
        if len(set(locations)) == 1:
            advice = "They share one Boundary Location, so river_station cannot tell them apart."
        else:
            advice = "Pass one full Boundary Location value to select it."
        raise ValueError(
            f"river_station {river_station!r} matches {len(blocks)} boundaries: "
            f"{locations}. {advice}"
        )

    @staticmethod
    def _replace_dss_a_part(
        line: str, new_a_part: str, old_a_part: Optional[str]
    ) -> Optional[str]:
        """
        Return a ``DSS Path=`` line with the first name of its pathname replaced.

        That is the A-part, or the B-part when only A is empty: ``//B/C/D/E/F/``
        becomes ``//NEW/C/D/E/F/``. The other parts stay in position. Returns
        None if A and B are both empty, for a blank or malformed pathname, or
        for another ``old_a_part``. A blank ``old_a_part`` matches a blank A-part.
        """
        dss_path = line[len('DSS Path='):].strip()
        parts = list(RasUnsteady._parse_dss_path(dss_path).values())
        # A pathname that is not its six parts between slashes is malformed.
        lead, _, tail = dss_path.partition('/'.join(parts))
        if lead not in ('/', '//') or not (tail == '/' or (tail == '' and parts[5])):
            return None
        first = 0 if parts[0] else 1
        if not parts[first]:
            return None
        if old_a_part is not None and old_a_part not in (parts[0], parts[first]):
            return None
        parts[first] = new_a_part
        if dss_path.startswith('//'):  # empty A, or the legacy //A/B/C/D/E/F/
            return f"DSS Path=//{'/'.join(parts[first:])}/\n"
        return f"DSS Path=/{'/'.join(parts)}{tail}\n"

    @staticmethod
    def _insert_line(lines: List[str], idx: int, new_line: str) -> None:
        """Insert a line, first ending the line above if the file did not."""
        if not lines[idx - 1].endswith('\n'):
            lines[idx - 1] += '\n'
        lines.insert(idx, new_line)

    @staticmethod
    @log_call
    def update_dss_path_by_station(
        unsteady_file: Union[str, Path],
        river_station: str,
        new_a_part: str,
        old_a_part: str = None,
        ras_object: Optional[Any] = None
    ) -> int:
        """
        Update the DSS Path A-part for boundary conditions at a specific river station.

        This function modifies the DSS Path values in a .u## file, changing the
        A-part (first segment) from one value to another. Useful for mapping HMS
        subbasins to different DSS outputs.

        "A-part" here means the first name in the pathname. HEC-HMS writes
        ``//SUBBASIN/FLOW/...`` with an empty DSS A-part, so there the subbasin
        name is replaced: ``//NEW/FLOW/...``.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        river_station : str
            Full ``Boundary Location=`` value, or an exact river station,
            storage connection, area, pump station or BC line name. An equal
            station number also matches (``.4`` finds ``0.40``). If none
            exists, the downstream station of a lateral range is used, then
            part of a location's text; each must find only one boundary. A
            plain number, with or without a trailing ``*``, must be a whole
            station: ``0.4`` does not find ``10.4``.
        new_a_part : str
            New A-part value (e.g., "A120A")
        old_a_part : str, optional
            Only replace if the first name, or the official A-part, matches this
            value. The ``dss_part_a`` of ``boundaries_df`` can be passed; it is
            blank for HEC-HMS paths and then matches any path with a blank
            A-part. To check the subbasin name, pass ``dss_part_b`` for those
            paths. If None, replaces regardless of current value.
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        int
            Number of DSS paths updated. Every boundary at an exact match is
            updated, for example the same station on two rivers. A blank or
            malformed ``DSS Path=`` is left as it is and not counted.

        Raises
        ------
        ValueError
            If ``river_station`` is empty, or there is no exact match and it
            is the downstream station or part of the text of more than one
            location. The file is not changed.

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> # Update A-part for boundary at specific station
        >>> count = RasUnsteady.update_dss_path_by_station(
        ...     "project.u02",
        ...     river_station="23280.75",
        ...     old_a_part="A1200000_2347_J",
        ...     new_a_part="A120A"
        ... )
        >>> print(f"Updated {count} DSS paths")
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        update_count = 0
        blocks = RasUnsteady._find_boundary_blocks(lines)
        for block in RasUnsteady._find_station_blocks(blocks, river_station):
            for j in range(block['start_idx'] + 1, block['end_idx']):
                if lines[j].startswith('DSS Path='):
                    new_line = RasUnsteady._replace_dss_a_part(lines[j], new_a_part, old_a_part)
                    if new_line is not None:
                        logger.debug(f"Updated DSS Path at line {j+1}: A-part -> '{new_a_part}'")
                        lines[j] = new_line
                        update_count += 1
                    break

        if update_count > 0:
            _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")
            logger.info(f"Updated {update_count} DSS paths in {unsteady_path.name}")
        else:
            if old_a_part is not None:
                logger.warning(f"No DSS paths found for station '{river_station}' with A-part '{old_a_part}'")
            else:
                logger.warning(f"No DSS paths found for station '{river_station}'")

        return update_count

    @staticmethod
    @log_call
    def update_flow_multiplier_by_station(
        unsteady_file: Union[str, Path],
        river_station: str,
        new_multiplier: float,
        ras_object: Optional[Any] = None
    ) -> bool:
        """
        Update or insert Flow Hydrograph QMult for boundary at specific river station.

        If the `Flow Hydrograph QMult=` line exists, it will be updated. If it doesn't
        exist, it will be inserted after the Flow Hydrograph line.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        river_station : str
            Full ``Boundary Location=`` value, or an exact river station,
            storage connection, area, pump station or BC line name. An equal
            station number also matches (``.4`` finds ``0.40``). If none
            exists, the downstream station of a lateral range is used, then
            part of a location's text; each must find only one boundary. A
            plain number, with or without a trailing ``*``, must be a whole
            station: ``0.4`` does not find ``10.4``.
        new_multiplier : float
            New multiplier value (e.g., 0.5, 1.0)
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        bool
            True if multiplier was updated/inserted, False if boundary not found

        Raises
        ------
        ValueError
            If ``river_station`` is empty or names more than one boundary. A
            flow block is chosen over a gate or stage block only when both have
            the same full location. The file is not changed.

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> # Set flow multiplier to 0.75 for specific boundary
        >>> success = RasUnsteady.update_flow_multiplier_by_station(
        ...     "project.u02",
        ...     river_station="5714.48",
        ...     new_multiplier=0.75
        ... )
        >>> if success:
        ...     print("Multiplier updated successfully")

        Notes
        -----
        The QMult line appears in unsteady files as:
            Flow Hydrograph QMult= 0.5

        If this line doesn't exist, it will be inserted after the Flow Hydrograph line
        in the boundary block.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        updated = False
        block = RasUnsteady._find_station_block(
            RasUnsteady._find_boundary_blocks(lines), river_station, for_multiplier=True
        )
        if block is not None:
            boundary_idx = block['start_idx']
            block_end_idx = block['end_idx']
            qmult_idx = None
            flow_hydro_idx = None
            for j in range(boundary_idx + 1, block_end_idx):
                if lines[j].startswith('Flow Hydrograph QMult='):
                    qmult_idx = j
                if lines[j].startswith('Flow Hydrograph='):
                    flow_hydro_idx = j

            # Format the new QMult line
            qmult_line = f'Flow Hydrograph QMult= {new_multiplier}\n'

            if qmult_idx is not None:
                # Update existing line
                old_value = lines[qmult_idx].replace('Flow Hydrograph QMult=', '').strip()
                lines[qmult_idx] = qmult_line
                logger.debug(f"Updated QMult at line {qmult_idx+1}: {old_value} -> {new_multiplier}")
                updated = True
            elif flow_hydro_idx is not None:
                # Insert after Flow Hydrograph line (skip the data values first)
                # Find the end of hydrograph data by looking for next key=value line
                insert_idx = flow_hydro_idx + 1
                while insert_idx < block_end_idx:
                    test_line = lines[insert_idx].strip()
                    if '=' in test_line and not test_line[0].isdigit():
                        break
                    insert_idx += 1
                RasUnsteady._insert_line(lines, insert_idx, qmult_line)
                logger.debug(f"Inserted QMult at line {insert_idx+1}: {new_multiplier}")
                updated = True
            else:
                # No Flow Hydrograph found, insert after Boundary Location
                RasUnsteady._insert_line(lines, boundary_idx + 1, qmult_line)
                logger.debug(f"Inserted QMult at line {boundary_idx+2}: {new_multiplier}")
                updated = True

        if updated:
            _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")
            logger.info(f"Updated QMult to {new_multiplier} for station '{river_station}' in {unsteady_path.name}")
        else:
            logger.warning(f"Boundary not found for station '{river_station}'")

        return updated

    @staticmethod
    @log_call
    def update_boundary_dss_paths(
        unsteady_file: Union[str, Path],
        updates: List[Dict[str, Any]],
        ras_object: Optional[Any] = None
    ) -> int:
        """
        Apply multiple DSS path and multiplier updates to boundary conditions.

        This batch method processes multiple updates in a single file read/write
        cycle for efficiency. Each update can specify any combination of A-part
        change and/or multiplier change.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##)
        updates : List[Dict[str, Any]]
            List of update dictionaries. Each dict can contain:
            - river_station: str (required) - matched as in
              update_flow_multiplier_by_station(); an update without one is
              skipped with a warning
            - new_a_part: str (optional) - new DSS A-part value; replaces the
              first name, as in update_dss_path_by_station()
            - old_a_part: str (optional) - only replace if it matches, as in
              update_dss_path_by_station()
            - new_multiplier: float (optional) - new QMult value
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        int
            Total number of updates applied

        Raises
        ------
        ValueError
            If any ``river_station`` names more than one boundary. No update in
            the list is written.

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> updates = [
        ...     {'river_station': '23280.75', 'old_a_part': 'A1200000_2347_J', 'new_a_part': 'A120A'},
        ...     {'river_station': '12727.63', 'old_a_part': 'A120D1', 'new_a_part': 'A120C'},
        ...     {'river_station': '5714.48', 'new_multiplier': 0.75},
        ...     {'river_station': '29113.3', 'new_a_part': 'A120B', 'new_multiplier': 0.5},
        ... ]
        >>> count = RasUnsteady.update_boundary_dss_paths("project.u02", updates)
        >>> print(f"Applied {count} updates")

        Notes
        -----
        This method reads the file once, applies all updates in memory, and writes
        once. This is more efficient than calling individual update methods for
        each boundary, especially when updating many boundaries.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except:
                pass

        if not updates:
            logger.warning("No updates provided")
            return 0

        unsteady_path = Path(unsteady_file)
        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        total_updates = 0
        blocks = RasUnsteady._find_boundary_blocks(lines)

        for update in updates:
            river_station = update.get('river_station')
            if not river_station or not river_station.strip():
                logger.warning("Update missing 'river_station' key, skipping")
                continue

            new_a_part = update.get('new_a_part')
            old_a_part = update.get('old_a_part')
            new_multiplier = update.get('new_multiplier')

            # Find the boundary block
            block = RasUnsteady._find_station_block(
                blocks, river_station, for_multiplier=new_multiplier is not None
            )
            if block is not None:
                boundary_idx = block['start_idx']
                block_end_idx = block['end_idx']
                dss_path_idx = None
                qmult_idx = None
                flow_hydro_idx = None
                for j in range(boundary_idx + 1, block_end_idx):
                    if lines[j].startswith('DSS Path='):
                        dss_path_idx = j
                    if lines[j].startswith('Flow Hydrograph QMult='):
                        qmult_idx = j
                    if lines[j].startswith('Flow Hydrograph='):
                        flow_hydro_idx = j

                # Update DSS A-part if requested
                if new_a_part and dss_path_idx is not None:
                    new_line = RasUnsteady._replace_dss_a_part(
                        lines[dss_path_idx], new_a_part, old_a_part
                    )
                    if new_line is not None:
                        lines[dss_path_idx] = new_line
                        total_updates += 1
                        logger.debug(f"Updated A-part for station '{river_station}': -> '{new_a_part}'")

                # Update/insert QMult if requested
                if new_multiplier is not None:
                    qmult_line = f'Flow Hydrograph QMult= {new_multiplier}\n'

                    if qmult_idx is not None:
                        lines[qmult_idx] = qmult_line
                        total_updates += 1
                        logger.debug(f"Updated QMult for station '{river_station}': {new_multiplier}")
                    elif flow_hydro_idx is not None:
                        # Find insertion point after hydrograph data
                        insert_idx = flow_hydro_idx + 1
                        while insert_idx < block_end_idx:
                            test_line = lines[insert_idx].strip()
                            if '=' in test_line and not test_line[0].isdigit():
                                break
                            insert_idx += 1
                        RasUnsteady._insert_line(lines, insert_idx, qmult_line)
                        total_updates += 1
                        logger.debug(f"Inserted QMult for station '{river_station}': {new_multiplier}")
                    else:
                        RasUnsteady._insert_line(lines, boundary_idx + 1, qmult_line)
                        total_updates += 1
                        logger.debug(f"Inserted QMult for station '{river_station}': {new_multiplier}")

                    if qmult_idx is None:
                        # A line was inserted: adjust indices for later updates
                        block['end_idx'] += 1
                        for later in blocks[block['boundary_index'] + 1:]:
                            later['start_idx'] += 1
                            later['end_idx'] += 1

        if total_updates > 0:
            _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")
            logger.info(f"Applied {total_updates} updates to {unsteady_path.name}")
        else:
            logger.warning("No matching boundaries found for any updates")

        return total_updates

    @staticmethod
    @log_call
    def preview_dss_references(
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Consolidated DataFrame of all DSS paths across all unsteady files in project.

        Scans every unsteady flow file registered in ras.unsteady_df and extracts
        all DSS-linked boundary conditions into a single DataFrame.

        Parameters
        ----------
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            DataFrame with all columns from get_dss_boundaries() plus:
            - unsteady_number: The unsteady file number (e.g., '01')
            - unsteady_file: Full path to the unsteady file

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> all_dss = RasUnsteady.preview_dss_references()
        >>> print(f"Total DSS references: {len(all_dss)}")
        >>> print(all_dss[['unsteady_number', 'dss_part_b', 'dss_path']].head())
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        all_boundaries = []

        for _, row in ras_obj.unsteady_df.iterrows():
            unsteady_path = Path(row['full_path'])
            if not unsteady_path.exists():
                logger.warning(f"Unsteady file not found: {unsteady_path}")
                continue

            try:
                df = RasUnsteady.get_dss_boundaries(unsteady_path, ras_object=ras_obj)
                if not df.empty:
                    df['unsteady_number'] = row['unsteady_number']
                    df['unsteady_file'] = str(unsteady_path)
                    all_boundaries.append(df)
            except Exception as e:
                logger.warning(f"Error reading DSS boundaries from {unsteady_path.name}: {e}")

        if not all_boundaries:
            logger.info("No DSS references found across any unsteady files")
            return pd.DataFrame()

        result = pd.concat(all_boundaries, ignore_index=True)
        logger.info(f"Found {len(result)} total DSS references across {len(all_boundaries)} unsteady files")
        return result

    @staticmethod
    @log_call
    def batch_update_dss_references(
        path_mapping: Union[Dict[str, str], pd.DataFrame],
        unsteady_filter: Optional[List[str]] = None,
        dry_run: bool = True,
        ras_object: Optional[Any] = None
    ) -> pd.DataFrame:
        """
        Batch update DSS path substrings across multiple unsteady flow files.

        Extends update_boundary_dss_paths() to operate across all unsteady flow files
        in the project. Uses ras.unsteady_df for file discovery.

        Parameters
        ----------
        path_mapping : dict or pd.DataFrame
            If dict: {old_substring: new_substring} pairs for replacement.
            If DataFrame: must have columns 'old_value' and 'new_value'.
        unsteady_filter : list of str, optional
            List of unsteady numbers to process (e.g., ['01', '03']).
            If None, processes all unsteady files.
        dry_run : bool, default True
            If True, reports what would change without modifying files.
            Set to False to apply changes.
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            Report with columns:
            - unsteady_number: File number
            - unsteady_file: File path
            - river: River name
            - reach: Reach name
            - station: River station
            - dss_path_before: Original DSS path
            - dss_path_after: New DSS path (or same if no match)
            - line_number: Line number in file
            - status: 'updated', 'unchanged', or 'error'

        Example
        -------
        >>> from ras_commander import RasUnsteady
        >>> # Preview what exists
        >>> all_dss = RasUnsteady.preview_dss_references()
        >>> # Define replacements
        >>> mapping = {'RUN:1%_24HR': 'RUN:1%_48HR', 'OLD_PROJECT': 'NEW_PROJECT'}
        >>> # Dry run first
        >>> report = RasUnsteady.batch_update_dss_references(mapping, dry_run=True)
        >>> print(report[report['status'] == 'updated'])
        >>> # Apply changes
        >>> report = RasUnsteady.batch_update_dss_references(mapping, dry_run=False)

        Notes
        -----
        Always run with dry_run=True first to verify changes before applying.
        The method validates results by re-reading DSS boundaries after updates.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize path_mapping to dict
        if isinstance(path_mapping, pd.DataFrame):
            if 'old_value' not in path_mapping.columns or 'new_value' not in path_mapping.columns:
                raise ValueError("DataFrame must have 'old_value' and 'new_value' columns")
            mapping = dict(zip(path_mapping['old_value'], path_mapping['new_value']))
        else:
            mapping = dict(path_mapping)

        if not mapping:
            logger.warning("Empty path_mapping provided")
            return pd.DataFrame()

        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        report_rows = []

        for _, row in ras_obj.unsteady_df.iterrows():
            unsteady_num = row['unsteady_number']

            # Apply filter if provided
            if unsteady_filter is not None and unsteady_num not in unsteady_filter:
                continue

            unsteady_path = Path(row['full_path'])
            if not unsteady_path.exists():
                logger.warning(f"Unsteady file not found: {unsteady_path}")
                continue

            # Get current DSS boundaries
            try:
                boundaries_before = RasUnsteady.get_dss_boundaries(unsteady_path, ras_object=ras_obj)
            except Exception as e:
                logger.warning(f"Error reading {unsteady_path.name}: {e}")
                continue

            if boundaries_before.empty:
                continue

            # Check each boundary for matching substrings
            updates_for_file = []
            for _, bc in boundaries_before.iterrows():
                original_path = bc.get('dss_path', '')
                new_path = original_path

                for old_sub, new_sub in mapping.items():
                    if old_sub in new_path:
                        new_path = new_path.replace(old_sub, new_sub)

                status = 'updated' if new_path != original_path else 'unchanged'

                report_rows.append({
                    'unsteady_number': unsteady_num,
                    'unsteady_file': str(unsteady_path),
                    'river': bc.get('river', ''),
                    'reach': bc.get('reach', ''),
                    'station': bc.get('station', ''),
                    'dss_path_before': original_path,
                    'dss_path_after': new_path,
                    'line_number': bc.get('line_number', ''),
                    'status': status,
                })

                if status == 'updated':
                    updates_for_file.append({
                        'river_station': bc.get('station', ''),
                        'new_dss_path': new_path,
                    })

            # Apply changes if not dry run
            if not dry_run and updates_for_file:
                try:
                    # Read file, apply substring replacements directly
                    with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
                        content = f.read()

                    for old_sub, new_sub in mapping.items():
                        content = content.replace(old_sub, new_sub)

                    _write_ras_text(unsteady_path, content, encoding="utf-8")

                    logger.info(f"Applied {len(updates_for_file)} updates to {unsteady_path.name}")

                    # Validate by re-reading
                    boundaries_after = RasUnsteady.get_dss_boundaries(unsteady_path, ras_object=ras_obj)
                    logger.info(
                        f"Validation: {unsteady_path.name} has "
                        f"{len(boundaries_after)} DSS boundaries after update"
                    )
                except Exception as e:
                    logger.error(f"Error applying updates to {unsteady_path.name}: {e}")
                    # Mark affected rows as error
                    for row_dict in report_rows:
                        if (row_dict['unsteady_file'] == str(unsteady_path) and
                                row_dict['status'] == 'updated'):
                            row_dict['status'] = 'error'

        report = pd.DataFrame(report_rows)

        if dry_run:
            n_updates = len(report[report['status'] == 'updated']) if not report.empty else 0
            logger.info(f"Dry run: {n_updates} DSS paths would be updated across {len(report)} boundaries")
        else:
            n_updates = len(report[report['status'] == 'updated']) if not report.empty else 0
            logger.info(f"Applied: {n_updates} DSS paths updated")

        return report

    @staticmethod
    @log_call
    def get_rating_curve(
        unsteady_file: Union[str, Path],
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Optional[pd.DataFrame]:
        """
        Read a Rating Curve from a boundary condition in a HEC-RAS unsteady flow file.

        Parses the ``Rating Curve= <pair_count>`` header and the fixed-width
        (stage, discharge) pair table that follows it.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Rating Curve boundary in the file is returned.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        pd.DataFrame or None
            DataFrame with columns ``['stage', 'discharge']`` containing the
            rating curve pairs, or ``None`` if no Rating Curve boundary was
            found matching the selectors.

        Raises
        ------
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        >>> from ras_commander import RasUnsteady
        >>> rc = RasUnsteady.get_rating_curve(
        ...     "Manning'snCalibra.u01",
        ...     river="Mississippi", reach="Lower Miss.", station="846",
        ... )
        >>> rc.head()
           stage  discharge
        0  211.0        0.0
        1  225.8    80000.0
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        RATING_CURVE_HEADER = 'Rating Curve='

        target_idx = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                block_end = len(lines)
                rc_header_idx = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        block_end = j
                        break
                    if lines[j].startswith(RATING_CURVE_HEADER):
                        rc_header_idx = j
                        break

                if rc_header_idx is not None:
                    target_idx = rc_header_idx
                    break

        if target_idx is None:
            logger.debug("No Rating Curve boundary found matching selectors")
            return None

        header_line = lines[target_idx]
        try:
            pair_count = int(header_line.replace(RATING_CURVE_HEADER, '').strip())
        except ValueError:
            logger.warning(f"Could not parse pair count from: {header_line.strip()}")
            return None

        values = []
        line_idx = target_idx + 1
        while len(values) < pair_count * 2 and line_idx < len(lines):
            data_line = lines[line_idx]
            if '=' in data_line or data_line.startswith('Boundary Location='):
                break
            for k in range(0, len(data_line.rstrip('\r\n')), 8):
                field = data_line[k:k + 8].strip()
                if field:
                    try:
                        values.append(float(field))
                    except ValueError:
                        pass
            line_idx += 1

        stages = values[0::2]
        discharges = values[1::2]
        n = min(len(stages), len(discharges))

        df = pd.DataFrame({
            'stage': stages[:n],
            'discharge': discharges[:n],
        })
        logger.info(
            f"Read Rating Curve from {unsteady_path.name}: "
            f"{len(df)} pairs, stage range [{df['stage'].min():.1f}, {df['stage'].max():.1f}]"
        )
        return df

    @staticmethod
    @log_call
    def set_rating_curve(
        unsteady_file: Union[str, Path],
        rating_curve_df: pd.DataFrame,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Write or replace a Rating Curve table on a boundary condition.

        If the matched boundary already has a ``Rating Curve=`` header and
        inline data, the existing data is replaced.  If the boundary exists
        but has no rating curve data yet, a ``Rating Curve=`` header and data
        lines are inserted.

        Rating Curves are static stage-discharge relationships and have no
        ``Interval=`` line.  The data is stored as (stage, discharge) pairs in
        8-character fixed-width format, 10 values per line (5 pairs).

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character unsteady
            number (e.g. ``"01"``) when a project-bound ``ras_object`` is
            available.
        rating_curve_df : pd.DataFrame
            DataFrame with columns ``['stage', 'discharge']``.  Must have at
            least 2 rows and be sorted by ascending stage.
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Rating Curve boundary in the file is updated.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        Dict[str, Any]
            Reviewable metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): matched ``Boundary Location=`` value
            - ``pair_count`` (int): number of (stage, discharge) pairs written
            - ``stage_range`` (list): ``[min_stage, max_stage]``
            - ``discharge_range`` (list): ``[min_discharge, max_discharge]``
            - ``previous_pair_count`` (int or None): prior pair count, or
              ``None`` if no Rating Curve data existed
            - ``boundaries_df_refreshed`` (bool): True when ``ras_object``
              ``boundaries_df`` was refreshed after the write

        Raises
        ------
        ValueError
            If DataFrame is missing required columns, has fewer than 2 rows,
            or no matching boundary is found.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        >>> import pandas as pd
        >>> from ras_commander import RasUnsteady
        >>> rc = pd.DataFrame({
        ...     'stage': [210, 220, 230, 240, 250],
        ...     'discharge': [0, 50000, 200000, 500000, 1000000],
        ... })
        >>> result = RasUnsteady.set_rating_curve(
        ...     "Manning'snCalibra.u01", rc,
        ...     river="Mississippi", reach="Lower Miss.", station="846",
        ... )
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        required_columns = ['stage', 'discharge']
        missing = [c for c in required_columns if c not in rating_curve_df.columns]
        if missing:
            raise ValueError(
                f"DataFrame missing required columns: {missing}. "
                f"Required: {required_columns}"
            )
        if len(rating_curve_df) < 2:
            raise ValueError("Rating curve DataFrame must have at least 2 rows")

        stages = rating_curve_df['stage'].values
        discharges = rating_curve_df['discharge'].values
        pair_count = len(stages)

        interleaved = []
        for s, q in zip(stages, discharges):
            interleaved.append(float(s))
            interleaved.append(float(q))

        formatted_lines = []
        for k in range(0, len(interleaved), 10):
            row_vals = interleaved[k:k + 10]
            formatted_row = ''.join(
                RasUnsteady._format_legacy_integer_or_fixed(v, 1)
                for v in row_vals
            )
            formatted_lines.append(formatted_row + '\n')

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        RATING_CURVE_HEADER = 'Rating Curve='

        boundary_idx = None
        matched_loc = None
        rc_header_idx = None
        block_end = None

        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                blk_end = len(lines)
                found_rc = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        blk_end = j
                        break
                    if lines[j].startswith(RATING_CURVE_HEADER):
                        found_rc = j

                if found_rc is not None:
                    boundary_idx = i
                    matched_loc = loc_value
                    rc_header_idx = found_rc
                    block_end = blk_end
                    break

        if boundary_idx is None:
            sel = f"river={river!r}/reach={reach!r}/station={station!r}" if river else "first matching"
            raise ValueError(
                f"No Rating Curve boundary found in {unsteady_path.name} for {sel}"
            )

        previous_pair_count = None
        try:
            previous_pair_count = int(
                lines[rc_header_idx].replace(RATING_CURVE_HEADER, '').strip()
            )
        except ValueError:
            pass

        old_data_start = rc_header_idx + 1
        old_data_end = old_data_start
        for k in range(old_data_start, block_end):
            if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                old_data_end = k
                break
        else:
            old_data_end = block_end

        if old_data_end > old_data_start:
            del lines[old_data_start:old_data_end]

        lines[rc_header_idx] = f'{RATING_CURVE_HEADER} {pair_count} \n'

        insert_pos = rc_header_idx + 1
        for idx, data_line in enumerate(formatted_lines):
            lines.insert(insert_pos + idx, data_line)

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Rating Curve in %s: matched=%s, pairs=%d, "
            "stage=[%.1f, %.1f], discharge=[%.0f, %.0f]",
            unsteady_path.name,
            matched_loc.strip() if matched_loc else "?",
            pair_count,
            float(stages[0]), float(stages[-1]),
            float(discharges[0]), float(discharges[-1]),
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'pair_count': pair_count,
            'stage_range': [float(stages[0]), float(stages[-1])],
            'discharge_range': [float(discharges[0]), float(discharges[-1])],
            'previous_pair_count': previous_pair_count,
            'boundaries_df_refreshed': boundaries_df_refreshed,
        }

    @staticmethod
    @log_call
    def get_stage_flow_hydrograph(
        unsteady_file: Union[str, Path],
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Optional[pd.DataFrame]:
        """
        Read observed stage/flow pairs from an internal boundary condition.

        Parses the ``Observed Stage and Flow Hydrograph=`` block from a ``.u##``
        file.  The block stores interleaved (stage, flow) pairs in 8-character
        fixed-width fields, 10 values per line (5 pairs per line).

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number (e.g. ``"01"``).
        river : str, optional
            River name for location matching.
        reach : str, optional
            Reach name for location matching.
        station : str, optional
            River station for location matching.
        ras_object : optional
            RasPrj instance; falls back to the global ``ras`` object.

        Returns
        -------
        pd.DataFrame or None
            DataFrame with columns ``['stage', 'flow']``, one row per time
            step.  Returns ``None`` if the boundary or data block is not found.

        See Also
        --------
        set_stage_flow_hydrograph : Write stage/flow pairs back to a ``.u##`` file.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError("Cannot resolve unsteady number without an initialized ras_object")
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = ras_obj.project_folder / f"{ras_obj.project_name}.u{unsteady_num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        KEYWORD = 'Observed Stage and Flow Hydrograph='

        target_idx = None
        for idx, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                if river is not None or reach is not None or station is not None:
                    loc_line = line.replace('Boundary Location=', '')
                    parts = [p.strip() for p in loc_line.split(',')]
                    match = True
                    if river is not None and (len(parts) < 1 or parts[0] != river):
                        match = False
                    if reach is not None and (len(parts) < 2 or parts[1] != reach):
                        match = False
                    if station is not None and (len(parts) < 3 or parts[2] != station):
                        match = False
                    if match:
                        target_idx = idx
                else:
                    for j in range(idx + 1, min(idx + 50, len(lines))):
                        if lines[j].startswith('Boundary Location='):
                            break
                        if lines[j].startswith(KEYWORD):
                            target_idx = idx
                            break
                if target_idx is not None:
                    break

        if target_idx is None:
            logger.warning("No matching boundary found for Observed Stage and Flow Hydrograph")
            return None

        header_idx = None
        for j in range(target_idx + 1, min(target_idx + 50, len(lines))):
            if lines[j].startswith('Boundary Location='):
                break
            if lines[j].startswith(KEYWORD):
                header_idx = j
                break

        if header_idx is None:
            logger.warning("Observed Stage and Flow Hydrograph header not found in boundary block")
            return None

        try:
            pair_count = int(lines[header_idx].replace(KEYWORD, '').strip())
        except ValueError:
            logger.warning("Could not parse pair count from header")
            return None

        total_values = pair_count * 2
        all_values: List[float] = []
        data_idx = header_idx + 1
        while len(all_values) < total_values and data_idx < len(lines):
            data_line = lines[data_idx]
            if '=' in data_line or data_line.startswith('Boundary Location='):
                break
            for k in range(0, len(data_line.rstrip('\n')), 8):
                field = data_line[k:k+8]
                stripped = field.strip()
                if stripped:
                    try:
                        all_values.append(float(stripped))
                    except ValueError:
                        break
                else:
                    all_values.append(0.0)
            data_idx += 1

        if len(all_values) < 2:
            logger.warning(f"Insufficient data: found {len(all_values)} values, expected {total_values}")
            return None

        stages = [all_values[i] for i in range(0, len(all_values), 2)]
        flows = [all_values[i] for i in range(1, len(all_values), 2)]
        min_len = min(len(stages), len(flows))

        return pd.DataFrame({'stage': stages[:min_len], 'flow': flows[:min_len]})

    @staticmethod
    def _format_fixed_width_value(
        value: float,
        *,
        max_decimals: int = 2,
        min_decimals: int = 0,
        trim_trailing_zeros: bool = False,
        zero_as_blank: bool = False,
    ) -> str:
        """Return one HEC-RAS inline-table field without allowing overflow.

        HEC-RAS unsteady-flow tables are ten adjacent 8-character fields per
        row with no separator.  The HEC-authored example
        ``BaldEagleCrkMulti2D/BaldEagleDamBrk.u01`` shows HEC-RAS itself
        filling all eight characters with no separating space
        (``   7200070666.6669333.34   68000``), writing exact integers without
        a decimal point, and otherwise using as many decimals as fit.  No
        exponent notation appears in the tables of 124 surveyed ``.u##``
        files, so this helper emits fixed-decimal text only.  (HEC-RAS 6.6
        was also observed to *accept* scientific notation such as
        ``1.00E+08`` at preprocessing; that is tolerance, not the format
        HEC-RAS writes.)

        Retain the requested decimal precision where it fits, then reduce it
        one place at a time.  ``min_decimals`` retains a format's mandated
        precision (the precipitation writer uses exactly two).  A value that
        cannot fit is rejected rather than allowed to merge into the next
        field.  A value that rounds to zero is written as positive zero
        (never ``-0.00``).  ``zero_as_blank`` must only be used for tables
        whose reader treats a blank field as ``0.0``.
        """
        return _format_fixed_width_value(
            value,
            max_decimals=max_decimals,
            min_decimals=min_decimals,
            trim_trailing_zeros=trim_trailing_zeros,
            zero_as_blank=zero_as_blank,
        )

    @staticmethod
    def _format_legacy_integer_or_fixed(value: float, decimals: int) -> str:
        """Format like the legacy ``int if integral else %8.{decimals}f`` rule.

        The groundwater, rating-curve, and lateral-inflow writers historically
        wrote integral values up to 99,999 without a decimal point and all
        other values with ``decimals`` fixed places.  This keeps that output
        byte-identical wherever it fitted in eight characters and only drops
        decimals where the legacy expression overflowed the field.
        """
        text = RasUnsteady._format_fixed_width_value(value, max_decimals=decimals)
        numeric_value = float(value)
        if numeric_value == int(numeric_value) and abs(numeric_value) <= 99999:
            return RasUnsteady._format_fixed_width_value(numeric_value, max_decimals=0)
        return text

    @staticmethod
    def _format_general_fixed_width_value(value: float) -> str:
        """Format like the legacy ``%8g`` gate/navigation-dam rule, safely.

        Values the legacy ``f"{v:8g}"`` wrote as a plain decimal of at most
        eight characters (six significant digits) are reproduced
        byte-for-byte.  Non-zero values below ``1e-4`` keep the legacy ``%g``
        exponent form (``1e-07``) with as many significant digits as fit, so
        they are not silently written as zero; HEC-RAS 6.6 parses such fields
        although it does not write them itself.  Values that ``%8g`` would
        have written in exponent form or wider than eight characters fall
        back to the fixed-decimal rule of :meth:`_format_fixed_width_value`
        (``ValueError`` if even the integer form cannot fit).
        """
        # Validates numeric/finite input and yields positive zero for 0/-0.
        zero_text = RasUnsteady._format_fixed_width_value(value, max_decimals=0)
        numeric_value = float(value)
        if numeric_value == 0:
            return zero_text
        legacy = f"{numeric_value:g}"
        if "e" not in legacy and len(legacy) <= 8:
            return legacy.rjust(8)
        if abs(numeric_value) < 1e-4:
            for digits in range(6, 0, -1):
                compact = f"{numeric_value:.{digits}g}"
                if len(compact) <= 8:
                    return compact.rjust(8)
        return RasUnsteady._format_fixed_width_value(
            numeric_value, max_decimals=6, trim_trailing_zeros=True
        )

    @staticmethod
    def _fixed_width_data_end(
        lines: List[str],
        start: int,
        count: int,
        *,
        stop_at_blank_line: bool,
    ) -> int:
        """Return the index after the fixed-width data rows starting at ``start``.

        Rows are counted by their 8-character fields (not whitespace tokens),
        so adjacent full-width fields such as ``150000123456.7`` count as two
        values.  Scanning stops once ``count`` fields have been seen, or at the
        first keyword line (any line containing ``=``), so the following
        metadata line (for example the next ``Gate Name=``) is never consumed.
        """
        j = start
        seen = 0
        while j < len(lines) and seen < count:
            line = lines[j]
            if "=" in line:
                break
            stripped = line.rstrip("\r\n")
            if not stripped.strip():
                if stop_at_blank_line:
                    break
                j += 1
                continue
            seen += sum(
                1
                for k in range(0, len(stripped), 8)
                if stripped[k:k + 8].strip()
            )
            j += 1
        return j

    @staticmethod
    def _read_fixed_width_values(
        lines: List[str], start: int, end: int, count: int
    ) -> List[float]:
        """Parse the first ``count`` 8-character fields of ``lines[start:end]``."""
        if end <= start or count <= 0:
            return []
        table = RasUnsteady.parse_fixed_width_table(lines, start, end)
        return [float(v) for v in table["Value"].tolist()][:count]

    @staticmethod
    def _fmt8(v: float) -> str:
        """Backward-compatible 8-character formatter for stage/flow tables."""
        return RasUnsteady._format_fixed_width_value(
            v,
            max_decimals=6,
            trim_trailing_zeros=True,
            zero_as_blank=True,
        )

    @staticmethod
    @log_call
    def set_stage_flow_hydrograph(
        unsteady_file: Union[str, Path],
        stage_flow_df: pd.DataFrame,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> dict:
        """
        Write observed stage/flow pairs to an internal boundary condition.

        Creates or replaces the ``Observed Stage and Flow Hydrograph=`` block
        in a ``.u##`` file.  Data is written as interleaved (stage, flow) pairs
        in 8-character fixed-width format, 10 values per line (5 pairs per line).

        Parameters
        ----------
        unsteady_file : str or Path
            Path to unsteady flow file or unsteady number (e.g. ``"01"``).
        stage_flow_df : pd.DataFrame
            DataFrame with columns ``['stage', 'flow']``.
        river : str, optional
            River name for location matching.
        reach : str, optional
            Reach name for location matching.
        station : str, optional
            River station for location matching.
        ras_object : optional
            RasPrj instance; falls back to the global ``ras`` object.

        Returns
        -------
        dict
            - ``pair_count`` (int): Number of stage/flow pairs written.
            - ``matched_location`` (str): Raw ``Boundary Location=`` value matched.
            - ``unsteady_file`` (str): Path to the written file.
            - ``boundaries_df_refreshed`` (bool): True when ``ras_object``
              boundaries were refreshed after writing.

        Raises
        ------
        ValueError
            If DataFrame is missing required columns or is empty.
        FileNotFoundError
            If unsteady flow file not found.

        See Also
        --------
        get_stage_flow_hydrograph : Read stage/flow pairs from a ``.u##`` file.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError("Cannot resolve unsteady number without an initialized ras_object")
            unsteady_num = unsteady_file.zfill(2)
            unsteady_path = ras_obj.project_folder / f"{ras_obj.project_name}.u{unsteady_num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        for col in ('stage', 'flow'):
            if col not in stage_flow_df.columns:
                raise ValueError(f"DataFrame missing required column: '{col}'")
        if len(stage_flow_df) == 0:
            raise ValueError("DataFrame is empty")

        pair_count = len(stage_flow_df)
        stages = stage_flow_df['stage'].values
        flows = stage_flow_df['flow'].values

        interleaved: List[float] = []
        for s, q in zip(stages, flows):
            interleaved.append(float(s))
            interleaved.append(float(q))

        formatted_lines: List[str] = []
        for i in range(0, len(interleaved), 10):
            row_vals = interleaved[i:i+10]
            formatted_lines.append(''.join(RasUnsteady._fmt8(v) for v in row_vals) + '\n')

        KEYWORD = 'Observed Stage and Flow Hydrograph='

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        target_idx = None
        for idx, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                if river is not None or reach is not None or station is not None:
                    loc_line = line.replace('Boundary Location=', '')
                    parts = [p.strip() for p in loc_line.split(',')]
                    match = True
                    if river is not None and (len(parts) < 1 or parts[0] != river):
                        match = False
                    if reach is not None and (len(parts) < 2 or parts[1] != reach):
                        match = False
                    if station is not None and (len(parts) < 3 or parts[2] != station):
                        match = False
                    if match:
                        target_idx = idx
                else:
                    for j in range(idx + 1, min(idx + 50, len(lines))):
                        if lines[j].startswith('Boundary Location='):
                            break
                        if lines[j].startswith(KEYWORD):
                            target_idx = idx
                            break
                if target_idx is not None:
                    break

        if target_idx is None:
            loc_str = f"{river}/{reach}/{station}" if river else "first matching"
            raise ValueError(
                f"No boundary matched in {unsteady_path.name} for {loc_str}. "
                f"Boundary must already exist as a `Boundary Location=` block."
            )

        header_idx = None
        old_data_start = None
        old_data_end = None
        block_end = len(lines)

        for j in range(target_idx + 1, min(target_idx + 500, len(lines))):
            if lines[j].startswith('Boundary Location='):
                block_end = j
                break
            if lines[j].startswith(KEYWORD):
                header_idx = j
                try:
                    old_count = int(lines[j].replace(KEYWORD, '').strip())
                except ValueError:
                    old_count = 0
                if old_count > 0:
                    old_data_start = j + 1
                    for k in range(old_data_start, block_end):
                        if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                            old_data_end = k
                            break
                    else:
                        old_data_end = block_end
                break

        if header_idx is not None:
            lines[header_idx] = f'{KEYWORD} {pair_count} \n'
            if old_data_start is not None and old_data_end is not None:
                lines[old_data_start:old_data_end] = formatted_lines
            else:
                for i, fl in enumerate(formatted_lines):
                    lines.insert(header_idx + 1 + i, fl)
        else:
            insert_pos = block_end
            new_block = [f'{KEYWORD} {pair_count} \n'] + formatted_lines
            for i, bl in enumerate(new_block):
                lines.insert(insert_pos + i, bl)

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        matched_location = lines[target_idx].replace('Boundary Location=', '').rstrip('\r\n')

        loc_parts = []
        if river:
            loc_parts.append(river)
        if reach:
            loc_parts.append(reach)
        if station:
            loc_parts.append(station)

        logger.info(
            f"Wrote {pair_count} stage/flow pairs to "
            f"{'/'.join(loc_parts) if loc_parts else 'first matching BC'} "
            f"in {unsteady_path.name}"
        )

        return {
            'pair_count': pair_count,
            'matched_location': matched_location,
            'unsteady_file': str(unsteady_path),
            'boundaries_df_refreshed': boundaries_df_refreshed,
        }

    # ------------------------------------------------------------------
    # Lateral Inflow Hydrograph Methods
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_lateral_inflow_hydrograph(
        unsteady_file: Union[str, Path],
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Optional[pd.DataFrame]:
        """
        Read a Lateral Inflow Hydrograph from a boundary condition.

        Parses the ``Lateral Inflow Hydrograph= <count>`` header and the
        fixed-width flow values that follow it.  Also reads the optional
        ``Flow Hydrograph Slope=`` and ``Interval=`` fields from the same
        boundary block and attaches them as DataFrame ``attrs``.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character
            unsteady number (e.g. ``"01"``).
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Lateral Inflow Hydrograph boundary in the file is returned.
            For 2D/SA boundaries the river/reach/station fields are empty;
            pass ``None`` to match the first lateral inflow found.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        pd.DataFrame or None
            DataFrame with columns ``['flow']`` and integer index
            representing ordinal time steps, or ``None`` if no matching
            boundary was found.

            DataFrame ``attrs`` include:

            - ``interval`` (str): e.g. ``"1HOUR"``
            - ``slope`` (float or None): ``Flow Hydrograph Slope`` value
            - ``matched_location`` (str): raw ``Boundary Location=`` value
            - ``value_count`` (int): number of flow values

        Raises
        ------
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        >>> from ras_commander import RasUnsteady
        >>> df = RasUnsteady.get_lateral_inflow_hydrograph(
        ...     "BaldEagleDamBrk.u01",
        ... )
        >>> print(f"Values: {len(df)}, peak: {df['flow'].max():.0f}")
        Values: 141, peak: 100000
        >>> print(f"Slope: {df.attrs['slope']}")
        Slope: 0.005
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        HEADER = 'Lateral Inflow Hydrograph='
        SLOPE_KEY = 'Flow Hydrograph Slope='

        target_idx = None
        matched_loc = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                block_end = len(lines)
                lat_header_idx = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        block_end = j
                        break
                    if lines[j].startswith(HEADER):
                        lat_header_idx = j

                if lat_header_idx is not None:
                    target_idx = lat_header_idx
                    matched_loc = loc_value
                    break

        if target_idx is None:
            logger.debug("No Lateral Inflow Hydrograph boundary found matching selectors")
            return None

        try:
            value_count = int(lines[target_idx].replace(HEADER, '').strip())
        except ValueError:
            logger.warning(f"Could not parse value count from: {lines[target_idx].strip()}")
            return None

        if value_count == 0:
            logger.debug("Lateral Inflow Hydrograph has count=0 (DSS-linked, no inline data)")
            return None

        # Find block_end for this boundary
        block_end = len(lines)
        for j in range(target_idx + 1, len(lines)):
            if lines[j].startswith('Boundary Location='):
                block_end = j
                break

        values = []
        line_idx = target_idx + 1
        while len(values) < value_count and line_idx < block_end:
            data_line = lines[line_idx]
            if '=' in data_line:
                break
            for k in range(0, len(data_line.rstrip('\r\n')), 8):
                field = data_line[k:k + 8].strip()
                if field:
                    try:
                        values.append(float(field))
                    except ValueError:
                        pass
            line_idx += 1

        # Read Interval and Slope from the block
        interval = None
        slope = None
        # Search from boundary location line to block end
        bc_start = target_idx
        for j in range(target_idx - 1, -1, -1):
            if lines[j].startswith('Boundary Location='):
                bc_start = j
                break
        for j in range(bc_start, block_end):
            stripped = lines[j].strip()
            if stripped.startswith('Interval='):
                interval = stripped.replace('Interval=', '').strip()
            if stripped.startswith(SLOPE_KEY):
                try:
                    slope = float(stripped.replace(SLOPE_KEY, '').strip())
                except ValueError:
                    pass

        df = pd.DataFrame({'flow': values[:value_count]})
        df.attrs['interval'] = interval
        df.attrs['slope'] = slope
        df.attrs['matched_location'] = matched_loc.strip() if matched_loc else None
        df.attrs['value_count'] = len(df)

        logger.info(
            f"Read Lateral Inflow Hydrograph from {unsteady_path.name}: "
            f"{len(df)} values, peak={df['flow'].max():.1f}, "
            f"interval={interval}, slope={slope}"
        )
        return df

    @staticmethod
    @log_call
    def set_lateral_inflow_hydrograph(
        unsteady_file: Union[str, Path],
        hydrograph_df: pd.DataFrame,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        slope: Optional[float] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Write or replace a Lateral Inflow Hydrograph on a boundary condition.

        If the matched boundary already has a ``Lateral Inflow Hydrograph=``
        header and inline data, the existing data is replaced.  Optionally
        updates ``Flow Hydrograph Slope=`` in the same call.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character
            unsteady number (e.g. ``"01"``).
        hydrograph_df : pd.DataFrame
            DataFrame with a ``'flow'`` column containing lateral inflow
            values.  Must have at least 1 row.
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Lateral Inflow Hydrograph boundary in the file is updated.
        slope : float, optional
            If provided, sets ``Flow Hydrograph Slope=`` for this boundary.
            Existing slope is updated or a new line is inserted.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        Dict[str, Any]
            Metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): matched ``Boundary Location=`` value
            - ``value_count`` (int): number of flow values written
            - ``flow_range`` (list): ``[min_flow, max_flow]``
            - ``previous_value_count`` (int or None): prior count
            - ``slope_written`` (float or None): slope value written
            - ``boundaries_df_refreshed`` (bool): True when refreshed

        Raises
        ------
        ValueError
            If DataFrame is missing ``'flow'`` column, is empty, or no
            matching boundary is found.
        FileNotFoundError
            If the unsteady flow file does not exist.

        Examples
        --------
        >>> import pandas as pd
        >>> from ras_commander import RasUnsteady
        >>> flows = [1000 + i * 500 for i in range(25)]
        >>> df = pd.DataFrame({'flow': flows})
        >>> result = RasUnsteady.set_lateral_inflow_hydrograph(
        ...     "BaldEagleDamBrk.u01", df, slope=0.003,
        ... )
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        if 'flow' not in hydrograph_df.columns:
            raise ValueError(
                "DataFrame missing required column: 'flow'. "
                "Provide a DataFrame with a 'flow' column."
            )
        if len(hydrograph_df) == 0:
            raise ValueError("DataFrame is empty")

        flow_values = hydrograph_df['flow'].values
        value_count = len(flow_values)

        formatted_lines = []
        for k in range(0, value_count, 10):
            row_vals = flow_values[k:k + 10]
            row_str = ''.join(
                RasUnsteady._format_legacy_integer_or_fixed(v, 1)
                for v in row_vals
            )
            formatted_lines.append(row_str + '\n')

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        HEADER = 'Lateral Inflow Hydrograph='
        SLOPE_KEY = 'Flow Hydrograph Slope='

        boundary_idx = None
        matched_loc = None
        lat_header_idx = None
        block_end = None

        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                blk_end = len(lines)
                found_lat = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        blk_end = j
                        break
                    if lines[j].startswith(HEADER):
                        found_lat = j

                if found_lat is not None:
                    boundary_idx = i
                    matched_loc = loc_value
                    lat_header_idx = found_lat
                    block_end = blk_end
                    break

        if boundary_idx is None:
            sel = f"river={river!r}/reach={reach!r}/station={station!r}" if river else "first matching"
            raise ValueError(
                f"No Lateral Inflow Hydrograph boundary found in "
                f"{unsteady_path.name} for {sel}"
            )

        previous_value_count = None
        try:
            previous_value_count = int(
                lines[lat_header_idx].replace(HEADER, '').strip()
            )
        except ValueError:
            pass

        old_data_start = lat_header_idx + 1
        old_data_end = old_data_start
        for k in range(old_data_start, block_end):
            if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                old_data_end = k
                break
        else:
            old_data_end = block_end

        if old_data_end > old_data_start:
            del lines[old_data_start:old_data_end]

        lines[lat_header_idx] = f'{HEADER} {value_count} \n'

        insert_pos = lat_header_idx + 1
        for idx, data_line in enumerate(formatted_lines):
            lines.insert(insert_pos + idx, data_line)

        # Handle slope: update or insert
        slope_written = None
        if slope is not None:
            # Recalculate block_end after data insertion
            new_block_end = len(lines)
            for j in range(boundary_idx + 1, len(lines)):
                if lines[j].startswith('Boundary Location='):
                    new_block_end = j
                    break

            existing_slope_idx = None
            for j in range(boundary_idx, new_block_end):
                if lines[j].startswith(SLOPE_KEY):
                    existing_slope_idx = j
                    break

            slope_line = f'{SLOPE_KEY} {slope} \n'
            if existing_slope_idx is not None:
                lines[existing_slope_idx] = slope_line
            else:
                # Insert after the last data line
                insert_after = lat_header_idx + 1 + len(formatted_lines)
                lines.insert(insert_after, slope_line)
            slope_written = slope

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Lateral Inflow Hydrograph in %s: matched=%s, values=%d, "
            "flow=[%.1f, %.1f], slope=%s",
            unsteady_path.name,
            matched_loc.strip() if matched_loc else "?",
            value_count,
            float(flow_values.min()), float(flow_values.max()),
            slope_written,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'value_count': value_count,
            'flow_range': [float(flow_values.min()), float(flow_values.max())],
            'previous_value_count': previous_value_count,
            'slope_written': slope_written,
            'boundaries_df_refreshed': boundaries_df_refreshed,
        }

    # ------------------------------------------------------------------
    # Uniform Lateral Inflow Hydrograph Methods
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_uniform_lateral_inflow_hydrograph(
        unsteady_file: Union[str, Path],
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        ras_object: Optional[Any] = None,
    ) -> Optional[pd.DataFrame]:
        """
        Read a Uniform Lateral Inflow Hydrograph from a boundary condition.

        Parses the ``Uniform Lateral Inflow Hydrograph= <count>`` header and
        the fixed-width flow values that follow it.  Also reads the optional
        ``Flow Hydrograph Slope=`` and ``Interval=`` fields from the same
        boundary block and attaches them as DataFrame ``attrs``.

        Uniform lateral inflow is a **reach-based** BC type: the inflow is
        applied uniformly across a reach segment (between two river stations),
        unlike a point Lateral Inflow Hydrograph.

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character
            unsteady number (e.g. ``"01"``).
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Uniform Lateral Inflow Hydrograph boundary in the file is
            returned.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        pd.DataFrame or None
            DataFrame with columns ``['flow']`` and integer index
            representing ordinal time steps, or ``None`` if no matching
            boundary was found or count is 0 (DSS-linked).

            DataFrame ``attrs`` include:

            - ``interval`` (str): e.g. ``"1HOUR"``
            - ``slope`` (float or None): ``Flow Hydrograph Slope`` value
            - ``matched_location`` (str): raw ``Boundary Location=`` value
            - ``value_count`` (int): number of flow values

        Raises
        ------
        FileNotFoundError
            If the unsteady flow file does not exist.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        HEADER = 'Uniform Lateral Inflow Hydrograph='
        SLOPE_KEY = 'Flow Hydrograph Slope='

        target_idx = None
        matched_loc = None
        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                block_end = len(lines)
                uni_header_idx = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        block_end = j
                        break
                    if lines[j].startswith(HEADER):
                        uni_header_idx = j

                if uni_header_idx is not None:
                    target_idx = uni_header_idx
                    matched_loc = loc_value
                    break

        if target_idx is None:
            logger.debug("No Uniform Lateral Inflow Hydrograph boundary found matching selectors")
            return None

        try:
            value_count = int(lines[target_idx].replace(HEADER, '').strip())
        except ValueError:
            logger.warning(f"Could not parse value count from: {lines[target_idx].strip()}")
            return None

        if value_count == 0:
            logger.debug("Uniform Lateral Inflow Hydrograph has count=0 (DSS-linked, no inline data)")
            return None

        block_end = len(lines)
        for j in range(target_idx + 1, len(lines)):
            if lines[j].startswith('Boundary Location='):
                block_end = j
                break

        values = []
        line_idx = target_idx + 1
        while len(values) < value_count and line_idx < block_end:
            data_line = lines[line_idx]
            if '=' in data_line:
                break
            for k in range(0, len(data_line.rstrip('\r\n')), 8):
                field = data_line[k:k + 8].strip()
                if field:
                    try:
                        values.append(float(field))
                    except ValueError:
                        pass
            line_idx += 1

        interval = None
        slope = None
        bc_start = target_idx
        for j in range(target_idx - 1, -1, -1):
            if lines[j].startswith('Boundary Location='):
                bc_start = j
                break
        for j in range(bc_start, block_end):
            stripped = lines[j].strip()
            if stripped.startswith('Interval='):
                interval = stripped.replace('Interval=', '').strip()
            if stripped.startswith(SLOPE_KEY):
                try:
                    slope = float(stripped.replace(SLOPE_KEY, '').strip())
                except ValueError:
                    pass

        df = pd.DataFrame({'flow': values[:value_count]})
        df.attrs['interval'] = interval
        df.attrs['slope'] = slope
        df.attrs['matched_location'] = matched_loc.strip() if matched_loc else None
        df.attrs['value_count'] = len(df)

        logger.info(
            f"Read Uniform Lateral Inflow Hydrograph from {unsteady_path.name}: "
            f"{len(df)} values, peak={df['flow'].max():.1f}, "
            f"interval={interval}, slope={slope}"
        )
        return df

    @staticmethod
    @log_call
    def set_uniform_lateral_inflow_hydrograph(
        unsteady_file: Union[str, Path],
        hydrograph_df: pd.DataFrame,
        river: Optional[str] = None,
        reach: Optional[str] = None,
        station: Optional[str] = None,
        slope: Optional[float] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Write or replace a Uniform Lateral Inflow Hydrograph on a boundary.

        If the matched boundary already has a
        ``Uniform Lateral Inflow Hydrograph=`` header and inline data, the
        existing data is replaced.  Optionally updates
        ``Flow Hydrograph Slope=`` in the same call.

        Uniform lateral inflow is a **reach-based** BC type: the inflow is
        applied uniformly across a reach segment (between two river stations).

        Parameters
        ----------
        unsteady_file : str or Path
            Path to the unsteady flow file (.u##), or a 1-2 character
            unsteady number (e.g. ``"01"``).
        hydrograph_df : pd.DataFrame
            DataFrame with a ``'flow'`` column containing uniform lateral
            inflow values.  Must have at least 1 row.
        river, reach, station : str, optional
            1D location selector.  When all three are ``None`` the first
            Uniform Lateral Inflow Hydrograph boundary in the file is
            updated.
        slope : float, optional
            If provided, sets ``Flow Hydrograph Slope=`` for this boundary.
        ras_object : optional
            Custom RAS object to use instead of the global one.

        Returns
        -------
        Dict[str, Any]
            Metadata with keys:

            - ``unsteady_file`` (str): absolute path written
            - ``matched_location`` (str): matched ``Boundary Location=`` value
            - ``value_count`` (int): number of flow values written
            - ``flow_range`` (list): ``[min_flow, max_flow]``
            - ``previous_value_count`` (int or None): prior count
            - ``slope_written`` (float or None): slope value written
            - ``boundaries_df_refreshed`` (bool): True when refreshed

        Raises
        ------
        ValueError
            If DataFrame is missing ``'flow'`` column, is empty, or no
            matching boundary is found.
        FileNotFoundError
            If the unsteady flow file does not exist.
        """
        ras_obj = ras_object or ras
        if ras_obj is not None:
            try:
                ras_obj.check_initialized()
            except Exception:
                pass

        if isinstance(unsteady_file, str) and len(unsteady_file) <= 2:
            if ras_obj is None or getattr(ras_obj, 'project_folder', None) is None:
                raise ValueError(
                    "Cannot resolve unsteady number without an initialized ras_object"
                )
            num = unsteady_file.zfill(2)
            unsteady_path = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.u{num}"
        else:
            unsteady_path = Path(unsteady_file)

        if not unsteady_path.exists():
            raise FileNotFoundError(f"Unsteady flow file not found: {unsteady_path}")

        if 'flow' not in hydrograph_df.columns:
            raise ValueError(
                "DataFrame missing required column: 'flow'. "
                "Provide a DataFrame with a 'flow' column."
            )
        if len(hydrograph_df) == 0:
            raise ValueError("DataFrame is empty")

        flow_values = hydrograph_df['flow'].values
        value_count = len(flow_values)

        formatted_lines = []
        for k in range(0, value_count, 10):
            row_vals = flow_values[k:k + 10]
            row_str = ''.join(
                RasUnsteady._format_legacy_integer_or_fixed(v, 1)
                for v in row_vals
            )
            formatted_lines.append(row_str + '\n')

        with open(unsteady_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        HEADER = 'Uniform Lateral Inflow Hydrograph='
        SLOPE_KEY = 'Flow Hydrograph Slope='

        boundary_idx = None
        matched_loc = None
        uni_header_idx = None
        block_end = None

        for i, line in enumerate(lines):
            if line.startswith('Boundary Location='):
                loc_value = line[len('Boundary Location='):].rstrip('\r\n')
                parts = [p.strip() for p in loc_value.split(',')]

                if river is not None or reach is not None or station is not None:
                    if not (
                        len(parts) >= 3
                        and (river is None or parts[0] == river)
                        and (reach is None or parts[1] == reach)
                        and (station is None or parts[2] == station)
                    ):
                        continue

                blk_end = len(lines)
                found_uni = None
                for j in range(i + 1, min(i + 500, len(lines))):
                    if lines[j].startswith('Boundary Location='):
                        blk_end = j
                        break
                    if lines[j].startswith(HEADER):
                        found_uni = j

                if found_uni is not None:
                    boundary_idx = i
                    matched_loc = loc_value
                    uni_header_idx = found_uni
                    block_end = blk_end
                    break

        if boundary_idx is None:
            sel = f"river={river!r}/reach={reach!r}/station={station!r}" if river else "first matching"
            raise ValueError(
                f"No Uniform Lateral Inflow Hydrograph boundary found in "
                f"{unsteady_path.name} for {sel}"
            )

        previous_value_count = None
        try:
            previous_value_count = int(
                lines[uni_header_idx].replace(HEADER, '').strip()
            )
        except ValueError:
            pass

        old_data_start = uni_header_idx + 1
        old_data_end = old_data_start
        for k in range(old_data_start, block_end):
            if '=' in lines[k] or lines[k].startswith('Boundary Location='):
                old_data_end = k
                break
        else:
            old_data_end = block_end

        if old_data_end > old_data_start:
            del lines[old_data_start:old_data_end]

        lines[uni_header_idx] = f'{HEADER} {value_count} \n'

        insert_pos = uni_header_idx + 1
        for idx, data_line in enumerate(formatted_lines):
            lines.insert(insert_pos + idx, data_line)

        slope_written = None
        if slope is not None:
            new_block_end = len(lines)
            for j in range(boundary_idx + 1, len(lines)):
                if lines[j].startswith('Boundary Location='):
                    new_block_end = j
                    break

            existing_slope_idx = None
            for j in range(boundary_idx, new_block_end):
                if lines[j].startswith(SLOPE_KEY):
                    existing_slope_idx = j
                    break

            slope_line = f'{SLOPE_KEY} {slope} \n'
            if existing_slope_idx is not None:
                lines[existing_slope_idx] = slope_line
            else:
                insert_after = uni_header_idx + 1 + len(formatted_lines)
                lines.insert(insert_after, slope_line)
            slope_written = slope

        _write_ras_text(unsteady_path, "".join(lines), encoding="utf-8")

        boundaries_df_refreshed = False
        if ras_obj is not None:
            try:
                ras_obj.boundaries_df = ras_obj.get_boundary_conditions()
                boundaries_df_refreshed = True
            except Exception as exc:
                logger.debug(f"boundaries_df refresh skipped: {exc}")

        logger.info(
            "Set Uniform Lateral Inflow Hydrograph in %s: matched=%s, values=%d, "
            "flow=[%.1f, %.1f], slope=%s",
            unsteady_path.name,
            matched_loc.strip() if matched_loc else "?",
            value_count,
            float(flow_values.min()), float(flow_values.max()),
            slope_written,
        )

        return {
            'unsteady_file': str(unsteady_path),
            'matched_location': matched_loc,
            'value_count': value_count,
            'flow_range': [float(flow_values.min()), float(flow_values.max())],
            'previous_value_count': previous_value_count,
            'slope_written': slope_written,
            'boundaries_df_refreshed': boundaries_df_refreshed,
        }
