"""
RasPrj.py - Manages HEC-RAS projects within the ras-commander library

This module provides a class for managing HEC-RAS projects.

Classes:
    RasPrj: A class for managing HEC-RAS projects.

Functions:
    init_ras_project: Initialize a RAS project.
    get_ras_exe: Determine the HEC-RAS executable path based on the input.

DEVELOPER NOTE:
This class is used to initialize a RAS project and is used in conjunction with the RasCmdr class to manage the execution of RAS plans.
By default, the RasPrj class is initialized with the global 'ras' object.
However, you can create multiple RasPrj instances to manage multiple projects.
Do not mix and match global 'ras' object instances and custom instances of RasPrj - it will cause errors.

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

All of the methods in this class are class methods and are designed to be used with instances of the class.

List of Functions in RasPrj:
- initialize()
- _load_project_data()
- _get_geom_file_for_plan()
- _parse_plan_file()
- _parse_unsteady_file()
- _parse_flow_file()
- _get_prj_entries()
- _parse_boundary_condition()
- is_initialized (property)
- check_initialized()
- find_ras_prj()
- get_project_name()
- get_prj_entries()
- get_plan_entries()
- get_flow_entries()
- get_unsteady_entries()
- get_geom_entries()
- get_hdf_entries()
- print_data()
- get_plan_value()
- get_boundary_conditions()
- update_results_df()
- get_results_entries()
        
Functions in RasPrj that are not part of the class:        
- init_ras_project()
- get_ras_exe()

        
        
        
"""
import re
import sys
from dataclasses import dataclass
from pathlib import Path
import pandas as pd
from typing import Union, Any, List, Dict, Tuple, Optional
from ras_commander.LoggingConfig import get_logger
from ras_commander.Decorators import log_call
from ras_commander._rasmap_schema import (
    create_rasmap_dataframe,
    expected_rasmap_path,
    rasmap_dataframe_is_usable,
)
from ._ras_text import _write_ras_text
from ._single_plan_project import ensure_project_available, read_declared_project

logger = get_logger(__name__)

_RAS_UNAVAILABLE_ON_PLATFORM_MESSAGE = (
    "HEC-RAS executable not available on this platform; read-only file and "
    "HDF operations still work. To run plans, see: "
    "https://rascommander.info/ras/getting-started/installation/"
)


def _ras_unavailable_on_platform(discovered_versions: Optional[str] = None) -> bool:
    """Return True on a non-Windows host where no HEC-RAS install was discovered.

    Args:
        discovered_versions: The discovery summary already computed by
            ``get_ras_exe`` (``"none"`` when discovery found nothing). When
            omitted, version discovery runs here.

    Returns:
        bool: False on Windows, so Windows logging is unchanged.
    """
    if sys.platform.startswith("win"):
        return False
    if discovered_versions is not None:
        return discovered_versions == "none"
    try:
        from .RasUtils import RasUtils
        return not RasUtils.discover_ras_versions()
    except Exception as exc:
        logger.debug("HEC-RAS version discovery failed: %s", exc)
        return False


@dataclass
class _ProjectCrsResolution:
    crs: Optional[str]
    source: Optional[str]
    path: Optional[Path] = None
    status: str = "missing"

def read_file_with_fallback_encoding(file_path, encodings=['utf-8', 'latin1', 'cp1252', 'iso-8859-1']):
    """
    Attempt to read a file using multiple encodings.
    
    Args:
        file_path (str or Path): Path to the file to read
        encodings (list): List of encodings to try, in order of preference
    
    Returns:
        tuple: (content, encoding) or (None, None) if all encodings fail
    """
    for encoding in encodings:
        try:
            with open(file_path, 'r', encoding=encoding) as file:
                content = file.read()
                return content, encoding
        except UnicodeDecodeError:
            continue
        except Exception as e:
            logger.error(f"Error reading file {file_path} with {encoding} encoding: {e}")
            continue
    
    logger.error(f"Failed to read file {file_path} with any of the attempted encodings: {encodings}")
    return None, None


def _read_project_text(prj_file):
    """Read a project file like ``read_file_with_fallback_encoding``.

    While a HEC-RAS 7.0.2+ launch exposes one plan in the file, this returns
    the full declaration, so the other plans are not reported as missing.
    """
    try:
        data = read_declared_project(prj_file)
    except OSError as e:
        logger.error(f"Error reading project file {prj_file}: {e}")
        return None, None
    for encoding in ("utf-8", "latin1"):  # latin1 decodes any byte
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue


class RasPrj:
    
    def __init__(self):
        self.initialized = False
        self.boundaries_df = None  # New attribute to store boundary conditions
        self.results_df = pd.DataFrame()  # Lightweight HDF results summaries
        self.load_results_summary = True
        self.suppress_logging = False  # Add suppress_logging as instance variable
        self.project_crs = None
        self.project_crs_source = None
        self.project_crs_status = None
        self._plan_flow_prefixes = {}

    @staticmethod
    @log_call
    def get_project_units(project_file: Union[str, Path]) -> Optional[str]:
        """Return the HEC-RAS project length units as ``"ft"`` or ``"m"``.

        HEC-RAS project files normally use a bare ``English Units`` or
        ``SI Units`` marker. Some generated projects instead use the legacy
        boolean form ``SI Units=<bool>``. Both representations are parsed
        case-insensitively; unreadable files or unknown values return ``None``.
        """
        path = Path(project_file)
        try:
            with open(path, encoding='utf-8', errors='replace') as stream:
                for raw_line in stream:
                    line = raw_line.strip().casefold()
                    if line == 'english units':
                        return 'ft'
                    if line == 'si units':
                        return 'm'
                    if line.startswith('si units='):
                        value = line.split('=', 1)[1].strip()
                        if value in {'1', 'true', 'yes', 'on'}:
                            return 'm'
                        if value in {'0', 'false', 'no', 'off'}:
                            return 'ft'
        except OSError as exc:
            logger.debug("Could not read project units from %s: %s", path, exc)
        return None

    @log_call
    def initialize(
        self,
        project_folder,
        ras_exe_path,
        suppress_logging=True,
        prj_file=None,
        load_results_summary=True,
        load_hdf_metadata=True,
    ):
        """
        Initialize a RasPrj instance with project folder and RAS executable path.

        IMPORTANT: External users should use init_ras_project() function instead of this method.
        This method is intended for internal use only.

        Args:
            project_folder (str or Path): Path to the HEC-RAS project folder.
            ras_exe_path (str or Path): Path to the HEC-RAS executable.
            suppress_logging (bool, default=True): If True, suppresses initialization logging messages.
            prj_file (str or Path, optional): If provided, use this specific .prj file instead of searching.
                                              This is used when user specifies a .prj file directly.
            load_results_summary (bool, default=True): If True, populate results_df with lightweight
                                                        HDF results summaries at initialization. This
                                                        enables quick queries of execution status and
                                                        basic results without re-scanning HDF files.
            load_hdf_metadata (bool, default=True): If False, do not open HDF or
                                                    raster datasets while initializing
                                                    geometry metadata and project CRS.

        Raises:
            ValueError: If no HEC-RAS project file is found in the specified folder,
                        or if the specified prj_file doesn't exist or is invalid.

        Note:
            This method sets up the RasPrj instance by:
            1. Finding the project file (.prj) or using the provided prj_file
            2. Loading project data (plans, geometries, flows)
            3. Extracting boundary conditions
            4. Setting the initialization flag
            5. Loading RASMapper data (.rasmap)
            6. Loading results summaries (if load_results_summary=True)
        """
        self.suppress_logging = suppress_logging  # Store suppress_logging state
        self.load_results_summary = bool(load_results_summary)
        self.project_folder = Path(project_folder)
        self.project_path = self.project_folder  # Alias for compatibility
        self.project_crs = None
        self.project_crs_source = None
        self.project_crs_status = None
        self.load_hdf_metadata = load_hdf_metadata

        # If user specified a .prj file directly, use it (Phase 2 optimization)
        if prj_file is not None:
            from .RasUtils import RasUtils
            self.prj_file = RasUtils.safe_resolve(Path(prj_file))
            if not self.prj_file.exists():
                logger.error(f"Specified .prj file does not exist: {self.prj_file}")
                raise ValueError(f"Specified .prj file does not exist: {self.prj_file}. Please check the path and try again.")
            logger.debug(f"Using specified .prj file: {self.prj_file}")
        else:
            # Search for .prj file (existing behavior)
            self.prj_file = self.find_ras_prj(self.project_folder)
            if self.prj_file is None:
                logger.error(f"No HEC-RAS project file found in {self.project_folder}")
                raise ValueError(f"No HEC-RAS project file found in {self.project_folder}. Please check the path and try again.")

        self.project_name = Path(self.prj_file).stem
        self.ras_exe_path = ras_exe_path
        
        # Set initialized to True before loading project data
        self.initialized = True
        
        # Now load the project data
        self._load_project_data()
        self.boundaries_df = self.get_boundary_conditions()
        
        # Load RASMapper data if available
        # Import here to avoid circular imports. Keep import failure distinct
        # from an ImportError raised while initializing a successfully imported
        # RasMap implementation.
        try:
            from .RasMap import RasMap
        except ImportError as e:
            logger.warning(
                "RasMap module not available. RASMapper data will not be loaded: %s",
                e,
            )
            self.rasmap_df = create_rasmap_dataframe(
                rasmap_path=expected_rasmap_path(
                    self.project_folder,
                    self.project_name,
                ),
                rasmap_status="failed",
                rasmap_error=f"ImportError: {e}",
            )
        else:
            try:
                self.rasmap_df = RasMap.initialize_rasmap_df(self)
            except Exception as e:
                logger.error(f"Error initializing RASMapper data: {e}")
                self.rasmap_df = create_rasmap_dataframe(
                    rasmap_path=expected_rasmap_path(
                        self.project_folder,
                        self.project_name,
                    ),
                    rasmap_status="failed",
                    rasmap_error=f"{type(e).__name__}: {e}",
                )

        if load_hdf_metadata:
            self.refresh_project_crs()

        # Load results summaries if requested (default behavior)
        if load_results_summary and self.plan_df is not None and len(self.plan_df) > 0:
            try:
                if not suppress_logging:
                    logger.info("Loading results summaries for initialized plans...")
                self.update_results_df()
            except Exception as e:
                logger.warning(f"Could not load results summaries: {e}")
                # results_df is already initialized as empty DataFrame in __init__

        if not suppress_logging:
            logger.info(f"Initialization complete for project: {self.project_name}")
            logger.info(f"Plan entries: {len(self.plan_df)}, Flow entries: {len(self.flow_df)}, "
                         f"Unsteady entries: {len(self.unsteady_df)}, Geometry entries: {len(self.geom_df)}, "
                         f"Boundary conditions: {len(self.boundaries_df)}")
            logger.info(
                f"Project CRS: {self.project_crs} "
                f"(source={self.project_crs_source})"
            )
            geometry_hdf_count = sum(
                Path(path).is_file()
                for path in self.geom_df.get(
                    'hdf_path', pd.Series(dtype='object')
                ).dropna()
            )
            logger.info(f"Geometry HDF files found: {geometry_hdf_count}")
            logger.info(
                "RASMapper data loaded: %s",
                rasmap_dataframe_is_usable(self.rasmap_df),
            )
            logger.info(f"Results summaries loaded: {len(self.results_df)} plans with HDF results")

    @log_call
    def _load_project_data(self):
        """
        Load project data from the HEC-RAS project file.

        This internal method:
        1. Initializes DataFrames for plan, flow, unsteady, and geometry entries
        2. Ensures all required columns are present with appropriate default values
        3. Sets file paths for all components (geometries, flows, plans)

        Raises:
            Exception: If there's an error loading or processing project data.
        """
        try:
            # Load data frames
            self.unsteady_df = self._get_prj_entries('Unsteady')
            self.plan_df = self._get_prj_entries('Plan')
            self.flow_df = self._get_prj_entries('Flow')
            self.geom_df = self.get_geom_entries()
            self.plan_df = self._enrich_plan_dataframe(self.plan_df)
            self.plan_df = self._enrich_plan_classification(self.plan_df)

        except Exception as e:
            logger.error(f"Error loading project data: {e}")
            raise

    def _ensure_required_columns(self):
        """Ensure all required columns exist in plan_df."""
        self.plan_df = self._enrich_plan_dataframe(self.plan_df)

    def _enrich_plan_dataframe(self, plan_df: pd.DataFrame) -> pd.DataFrame:
        """Apply the canonical plan columns, paths, dtypes, and flow type."""
        required_columns = [
            'plan_number', 'unsteady_number', 'quasi_unsteady_number',
            'geometry_number', 'sediment_number', 'flow_file_prefix',
            'Geom File', 'Geom Path', 'Flow File', 'Flow Path',
            'Sediment File', 'Sediment Path',
            'breach_definition_count', 'breach_active_count', 'full_path'
        ]

        for col in required_columns:
            if col not in plan_df.columns:
                plan_df[col] = None

        for col in ('breach_definition_count', 'breach_active_count'):
            plan_df[col] = plan_df[col].astype('Int64')

        if not plan_df['full_path'].any():
            plan_df['full_path'] = plan_df['plan_number'].apply(
                lambda x: str(self.project_folder / f"{self.project_name}.p{x}")
            )

        for idx, row in plan_df.iterrows():
            if pd.notna(row['Geom File']):
                geom_path = self.project_folder / f"{self.project_name}.g{row['Geom File']}"
                plan_df.at[idx, 'Geom Path'] = str(geom_path)
            if pd.notna(row['Flow File']):
                prefix = self._flow_prefix_for_plan(row)
                flow_path = self.project_folder / f"{self.project_name}.{prefix}{row['Flow File']}"
                plan_df.at[idx, 'Flow Path'] = str(flow_path)
            if pd.notna(row['Sediment File']):
                sediment_path = self.project_folder / f"{self.project_name}.s{row['Sediment File']}"
                plan_df.at[idx, 'Sediment Path'] = str(sediment_path)

        if plan_df.empty:
            plan_df['flow_type'] = pd.Series(dtype='object')
        else:
            plan_df['flow_type'] = plan_df.apply(
                self._flow_type_for_plan,
                axis=1,
            )

        return plan_df

    @staticmethod
    def _classify_plan_flow(row: pd.Series) -> str:
        """Classify the flow regime from normalized plan-file references."""
        prefix = row.get('flow_file_prefix')
        if pd.notna(prefix):
            flow_type = {
                'f': 'Steady',
                'u': 'Unsteady',
                'q': 'Quasi-Unsteady',
            }.get(str(prefix).strip().lower())
            if flow_type:
                return flow_type

        flow_reference = row.get('Flow File')
        if pd.notna(flow_reference):
            reference = str(flow_reference).strip().lower()
            if reference[:1] in {'f', 'u', 'q'}:
                return {
                    'f': 'Steady',
                    'u': 'Unsteady',
                    'q': 'Quasi-Unsteady',
                }[reference[0]]

        quasi_number = row.get('quasi_unsteady_number')
        if pd.notna(quasi_number) and str(quasi_number).strip():
            return 'Quasi-Unsteady'

        unsteady_number = row.get('unsteady_number')
        if pd.notna(unsteady_number) and str(unsteady_number).strip():
            return 'Unsteady'

        # Backward compatibility for DataFrames created before the normalized
        # prefix column existed.
        if pd.notna(flow_reference) and str(flow_reference).strip():
            return 'Steady'

        return 'Unknown'

    @staticmethod
    def _classify_geometry(row: pd.Series) -> str:
        """Return the hydraulic inventory class for a geometry row."""
        metadata_valid = row.get('geometry_metadata_valid')
        if pd.isna(metadata_valid) or not bool(metadata_valid):
            return 'Unknown'

        has_1d = row.get('has_1d_xs')
        has_2d = row.get('has_2d_mesh')
        has_1d = False if pd.isna(has_1d) else bool(has_1d)
        has_2d = False if pd.isna(has_2d) else bool(has_2d)

        if has_1d and has_2d:
            return '1D/2D'
        if has_2d:
            return '2D'
        if has_1d:
            return '1D'
        return 'Unknown'

    @staticmethod
    def _classify_plan_type(row: pd.Series) -> tuple[str, bool, Optional[str]]:
        """Map flow and geometry classes into the supported compute taxonomy."""
        flow_type = row.get('flow_type')
        geometry_type = row.get('geometry_type')

        if flow_type == 'Unknown':
            return 'unknown', False, 'Plan flow reference is missing or unsupported'

        if geometry_type == 'Unknown':
            metadata_error = row.get('geometry_metadata_error')
            if pd.notna(metadata_error) and str(metadata_error).strip():
                reason = str(metadata_error)
            else:
                reason = (
                    'Geometry contains no supported 1D cross sections or '
                    '2D flow areas'
                )
            return 'unknown', False, reason

        if flow_type == 'Steady':
            if geometry_type == '1D':
                return 'steady_1d', True, None
            return (
                'unknown',
                False,
                'The HEC-RAS steady solver does not support 2D flow areas',
            )

        if flow_type == 'Quasi-Unsteady':
            if geometry_type == '1D':
                return 'quasi_unsteady_1d', True, None
            return (
                'unknown',
                False,
                'Quasi-unsteady plans with 2D flow areas are unsupported',
            )

        if flow_type == 'Unsteady':
            plan_type = {
                '1D': 'unsteady_1d',
                '2D': 'unsteady_2d',
                '1D/2D': 'unsteady_1d_2d',
            }.get(geometry_type)
            if plan_type:
                return plan_type, True, None

        return 'unknown', False, 'Unsupported flow and geometry combination'

    def _enrich_plan_classification(self, plan_df: pd.DataFrame) -> pd.DataFrame:
        """Join geometry provenance to plans and derive finite execution classes.

        Stable ``plan_type`` values are ``steady_1d``, ``unsteady_1d``,
        ``unsteady_2d``, ``unsteady_1d_2d``, ``quasi_unsteady_1d``, and
        ``unknown``. HEC-RAS has no steady 2D solver, so those combinations
        fail closed with an explanatory reason.
        """
        result = plan_df.copy()
        geometry_columns = [
            'has_1d_xs',
            'has_2d_mesh',
            'num_cross_sections',
            'mesh_cell_count',
            'mesh_area_names',
            'geometry_metadata_source',
            'geometry_metadata_valid',
            'geometry_metadata_error',
        ]
        derived_columns = [
            'geometry_type',
            'plan_type',
            'plan_classification_valid',
            'plan_classification_reason',
        ]

        if result.empty:
            for column in ['flow_type', *geometry_columns, *derived_columns]:
                if column not in result.columns:
                    result[column] = pd.Series(dtype='object')
            return result

        result['flow_type'] = result.apply(self._classify_plan_flow, axis=1)
        result = result.drop(
            columns=[
                column for column in [*geometry_columns, *derived_columns]
                if column in result.columns
            ],
            errors='ignore',
        )

        geom_df = getattr(self, 'geom_df', None)
        if geom_df is not None and not geom_df.empty and 'geom_number' in geom_df.columns:
            available_columns = [
                column for column in geometry_columns if column in geom_df.columns
            ]
            geometry_lookup = geom_df[['geom_number', *available_columns]].copy()
            geometry_lookup = geometry_lookup.rename(
                columns={'geom_number': 'geometry_number'}
            )
            geometry_lookup['geometry_number'] = (
                geometry_lookup['geometry_number'].astype(str).str.zfill(2)
            )
            geometry_lookup['_geometry_metadata_joined'] = True
            geometry_lookup = geometry_lookup.drop_duplicates(
                subset=['geometry_number'], keep='first'
            )

            result['geometry_number'] = result['geometry_number'].apply(
                lambda value: str(value).zfill(2) if pd.notna(value) else value
            )
            result['_plan_row_order'] = range(len(result))
            result = result.merge(
                geometry_lookup,
                how='left',
                on='geometry_number',
                validate='many_to_one',
            )
            result = result.sort_values('_plan_row_order').drop(
                columns=['_plan_row_order']
            )
            geometry_joined = result.pop('_geometry_metadata_joined').eq(True)
        else:
            geometry_joined = pd.Series(False, index=result.index)

        defaults = {
            'has_1d_xs': pd.NA,
            'has_2d_mesh': pd.NA,
            'num_cross_sections': pd.NA,
            'mesh_cell_count': pd.NA,
            'mesh_area_names': None,
            'geometry_metadata_source': 'unavailable',
            'geometry_metadata_valid': False,
            'geometry_metadata_error': None,
        }
        for column, default in defaults.items():
            if column not in result.columns:
                result[column] = default

        missing_geometry = ~geometry_joined.astype(bool)
        result.loc[missing_geometry, 'geometry_metadata_source'] = 'unavailable'
        result.loc[missing_geometry, 'geometry_metadata_valid'] = False
        result.loc[missing_geometry, ['has_1d_xs', 'has_2d_mesh']] = pd.NA

        missing_reference = missing_geometry & result['geometry_number'].isna()
        missing_lookup = missing_geometry & ~result['geometry_number'].isna()
        result.loc[missing_reference, 'geometry_metadata_error'] = (
            'Plan geometry reference is missing'
        )
        result.loc[missing_lookup, 'geometry_metadata_error'] = (
            'Referenced geometry was not found in geom_df'
        )

        for column in ['has_1d_xs', 'has_2d_mesh', 'geometry_metadata_valid']:
            result[column] = result[column].astype('boolean')
        for column in ['num_cross_sections', 'mesh_cell_count']:
            result[column] = pd.to_numeric(result[column], errors='coerce').astype('Int64')

        result['geometry_type'] = result.apply(self._classify_geometry, axis=1)
        plan_classes = result.apply(
            self._classify_plan_type,
            axis=1,
            result_type='expand',
        )
        plan_classes.columns = [
            'plan_type',
            'plan_classification_valid',
            'plan_classification_reason',
        ]
        result[plan_classes.columns] = plan_classes
        result['plan_classification_valid'] = (
            result['plan_classification_valid'].astype('boolean')
        )
        return result

    def _set_file_paths(self):
        """Set geometry and flow paths in plan_df."""
        for idx, row in self.plan_df.iterrows():
            try:
                self._set_geom_path(idx, row)
                self._set_flow_path(idx, row)
                self._set_sediment_path(idx, row)
                
                if not self.suppress_logging:
                    logger.debug(f"Plan {row['plan_number']} paths set up")
            except Exception as e:
                logger.error(f"Error processing plan file {row['plan_number']}: {e}")

    def _set_geom_path(self, idx: int, row: pd.Series):
        """Set geometry path for a plan entry."""
        if pd.notna(row['Geom File']):
            geom_path = self.project_folder / f"{self.project_name}.g{row['Geom File']}"
            self.plan_df.at[idx, 'Geom Path'] = str(geom_path)

    def _set_flow_path(self, idx: int, row: pd.Series):
        """Set flow path for a plan entry."""
        if pd.notna(row['Flow File']):
            prefix = self._flow_prefix_for_plan(row)
            flow_path = self.project_folder / f"{self.project_name}.{prefix}{row['Flow File']}"
            self.plan_df.at[idx, 'Flow Path'] = str(flow_path)

    def _set_sediment_path(self, idx: int, row: pd.Series):
        """Set the sediment path for a plan entry."""
        if pd.notna(row['Sediment File']):
            sediment_path = self.project_folder / f"{self.project_name}.s{row['Sediment File']}"
            self.plan_df.at[idx, 'Sediment Path'] = str(sediment_path)

    def _flow_prefix_for_plan(self, row: pd.Series) -> str:
        """Return the normalized f/u/q prefix declared by a plan."""
        prefix = row.get('flow_file_prefix')
        if pd.notna(prefix) and str(prefix).strip().lower() in {'f', 'u', 'q'}:
            return str(prefix).strip().lower()

        full_path = row.get('full_path')
        if pd.notna(full_path):
            plan_path = Path(str(full_path))
            cached = self._plan_flow_prefixes.get(plan_path)
            if cached is not None:
                return cached
            content, _ = read_file_with_fallback_encoding(plan_path)
            if content is not None:
                match = re.search(
                    r'^Flow File=([fFuUqQ])[^\r\n]*\r?$',
                    content,
                    re.MULTILINE,
                )
                if match:
                    prefix = match.group(1).lower()
                    self._plan_flow_prefixes[plan_path] = prefix
                    return prefix
        return 'u' if pd.notna(row.get('unsteady_number')) else 'f'

    def _flow_type_for_plan(self, row: pd.Series) -> str:
        """Return the mechanical plan flow type from its declared file prefix."""
        return self._classify_plan_flow(row)

    def _set_plan_paths(self):
        """Set full path information for plan files and their associated geometry and flow files."""
        if self.plan_df.empty:
            logger.debug("Plan DataFrame is empty, no paths to set")
            return
        
        # Ensure full path is set for all plan entries
        if 'full_path' not in self.plan_df.columns or self.plan_df['full_path'].isna().any():
            self.plan_df['full_path'] = self.plan_df['plan_number'].apply(
                lambda x: str(self.project_folder / f"{self.project_name}.p{x}")
            )
        
        # Create the Geom Path and Flow Path columns if they don't exist
        if 'Geom Path' not in self.plan_df.columns:
            self.plan_df['Geom Path'] = None
        if 'Flow Path' not in self.plan_df.columns:
            self.plan_df['Flow Path'] = None
        if 'Sediment Path' not in self.plan_df.columns:
            self.plan_df['Sediment Path'] = None
        
        # Update paths for each plan entry
        for idx, row in self.plan_df.iterrows():
            try:
                # Set geometry path if Geom File exists and Geom Path is missing or invalid
                if pd.notna(row['Geom File']):
                    geom_path = self.project_folder / f"{self.project_name}.g{row['Geom File']}"
                    self.plan_df.at[idx, 'Geom Path'] = str(geom_path)
                
                # Set flow path if Flow File exists and Flow Path is missing or invalid
                if pd.notna(row['Flow File']):
                    prefix = self._flow_prefix_for_plan(row)
                    flow_path = self.project_folder / f"{self.project_name}.{prefix}{row['Flow File']}"
                    self.plan_df.at[idx, 'Flow Path'] = str(flow_path)

                if pd.notna(row['Sediment File']):
                    sediment_path = self.project_folder / f"{self.project_name}.s{row['Sediment File']}"
                    self.plan_df.at[idx, 'Sediment Path'] = str(sediment_path)
                
                if not self.suppress_logging:
                    logger.debug(f"Plan {row['plan_number']} paths set up")
            except Exception as e:
                logger.error(f"Error setting paths for plan {row.get('plan_number', idx)}: {e}")

    def _get_geom_file_for_plan(self, plan_number):
        """
        Get the geometry file path for a given plan number.
        
        Args:
            plan_number (str): The plan number to find the geometry file for.
        
        Returns:
            str: The full path to the geometry HDF file, or None if not found.
        """
        plan_file_path = self.project_folder / f"{self.project_name}.p{plan_number}"
        content, encoding = read_file_with_fallback_encoding(plan_file_path)
        
        if content is None:
            return None
        
        try:
            for line in content.splitlines():
                if line.startswith("Geom File="):
                    geom_file = line.strip().split('=')[1]
                    geom_hdf_path = self.project_folder / f"{self.project_name}.{geom_file}.hdf"
                    if geom_hdf_path.exists():
                        return str(geom_hdf_path)
                    else:
                        return None
        except Exception as e:
            logger.error(f"Error reading plan file for geometry: {e}")
        return None


    @staticmethod
    @log_call
    def get_plan_value(
        plan_number_or_path: Union[str, Path],
        key: str,
        ras_object=None
    ) -> Any:
        """
        Retrieve a specific value from a HEC-RAS plan file.

        Parameters:
        plan_number_or_path (Union[str, Path]): The plan number (1 to 99) or full path to the plan file
        key (str): The key to retrieve from the plan file
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Any: The value associated with the specified key

        Raises:
        ValueError: If the plan file is not found
        IOError: If there's an error reading the plan file
        """
        from .RasUtils import RasUtils

        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # These must exactly match the keys in supported_plan_keys from _parse_plan_file
        valid_keys = {
            'Computation Interval',
            'DSS File',
            'Flow File',
            'Friction Slope Method',
            'Geom File',
            'Mapping Interval',
            'Plan Title',
            'Program Version',
            'Run HTab',
            'Run PostProcess',
            'Run Sediment',
            'Sediment File',
            'Run UNet',
            'Run WQNet',
            'Short Identifier',
            'Simulation Date',
            'UNET D1 Cores',
            'UNET D2 Cores',
            'PS Cores',
            'UNET Use Existing IB Tables',
            'UNET 1D Methodology',
            'UNET D2 SolverType',
            'UNET D2 Name',
            'Write IC File',
            'Write IC File at Fixed DateTime',
            'IC Time',
            'Write IC File Reoccurance',
            'Write IC File at Sim End',
            'Output Interval',
            'Instantaneous Interval',
            'Write Detailed',
            'HDF Write Warmup',
            'HDF Write Time Slices',
            'HDF Flush',
            'HDF Compression',
            'HDF Chunk Size',
            'HDF Spatial Parts',
            'HDF Use Max Rows',
            'HDF Fixed Rows',
            'description'  # Special case for description block
        }

        if key not in valid_keys:
            logger.warning(f"Unknown key: {key}. Valid keys are: {', '.join(sorted(valid_keys))}")
            return None

        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasUtils.get_plan_path(plan_number_or_path, ras_object)
            if not plan_file_path.exists():
                logger.error(f"Plan file not found: {plan_file_path}")
                raise ValueError(f"Plan file not found: {plan_file_path}")

        try:
            content, _ = read_file_with_fallback_encoding(plan_file_path)
            if content is None:
                raise IOError(f"Failed to read plan file with any encoding: {plan_file_path}")
        except IOError as e:
            logger.error(f"Error reading plan file {plan_file_path}: {e}")
            raise

        if key == 'description':
            match = re.search(r'Begin DESCRIPTION(.*?)END DESCRIPTION', content, re.DOTALL)
            return match.group(1).strip() if match else None
        else:
            pattern = f"{key}=(.*)"
            match = re.search(pattern, content)
            if match:
                value = match.group(1).strip()
                # Convert core values to integers
                if key in ['UNET D1 Cores', 'UNET D2 Cores', 'PS Cores']:
                    try:
                        return int(value)
                    except ValueError:
                        logger.warning(f"Could not convert {key} value '{value}' to integer")
                        return None
                return value
            
            # Use DEBUG level for missing core values, ERROR for other missing keys
            if key in ['UNET D1 Cores', 'UNET D2 Cores', 'PS Cores']:
                logger.debug(f"Core setting '{key}' not found in plan file")
            else:
                logger.error(f"Key '{key}' not found in the plan file")
            return None

    def _parse_plan_file(self, plan_file_path):
        """
        Parse a plan file and extract critical information.
        
        Args:
            plan_file_path (Path): Path to the plan file.
        
        Returns:
            dict: Dictionary containing extracted plan information.
        """
        plan_info = {}
        content, encoding = read_file_with_fallback_encoding(plan_file_path)
        
        if content is None:
            logger.error(f"Could not read plan file {plan_file_path} with any supported encoding")
            return plan_info
        
        try:
            # Extract description (case-insensitive, handles optional colon)
            description_match = re.search(r'BEGIN DESCRIPTION:?\s*\n(.*?)\nEND DESCRIPTION', content, re.DOTALL | re.IGNORECASE)
            if description_match:
                plan_info['description'] = description_match.group(1).strip()

            # Description text can contain strings that look like plan keys.
            # Remove it before reading top-level control records.
            parse_content = re.sub(
                r'BEGIN DESCRIPTION:?\s*\n.*?\nEND DESCRIPTION',
                '',
                content,
                flags=re.DOTALL | re.IGNORECASE,
            )
            
            # BEGIN Exception to Style Guide, this is needed to keep the key names consistent with the plan file keys.
            
            # Extract other critical information
            supported_plan_keys = {
                'Computation Interval': r'Computation Interval=(.+)',
                'DSS File': r'DSS File=(.+)',
                'Flow File': r'Flow File=(.+)',
                'Friction Slope Method': r'Friction Slope Method=(.+)',
                'Geom File': r'Geom File=(.+)',
                'Mapping Interval': r'Mapping Interval=(.+)',
                'Plan Title': r'Plan Title=(.+)',
                'Program Version': r'Program Version=(.+)',
                'Run HTab': r'Run HTab=(.+)',
                'Run PostProcess': r'Run PostProcess=(.+)',
                'Run Sediment': r'Run Sediment=(.+)',
                'Sediment File': r'Sediment File=(.+)',
                'Run UNet': r'Run UNet=(.+)',
                'Run WQNet': r'Run WQNet=(.+)',
                'Short Identifier': r'Short Identifier=(.+)',
                'Simulation Date': r'Simulation Date=(.+)',
                'UNET D1 Cores': r'UNET D1 Cores=(.+)',
                'UNET D2 Cores': r'UNET D2 Cores=(.+)',
                'PS Cores': r'PS Cores=(.+)',
                'UNET Use Existing IB Tables': r'UNET Use Existing IB Tables=(.+)',
                'UNET 1D Methodology': r'UNET 1D Methodology=(.+)',
                'UNET D2 SolverType': r'UNET D2 SolverType=(.+)',
                'UNET D2 Name': r'UNET D2 Name=(.+)',
                'Write IC File': r'Write IC File=(.*)',
                'Write IC File at Fixed DateTime': r'Write IC File at Fixed DateTime=(.*)',
                'IC Time': r'IC Time=(.*)',
                'Write IC File Reoccurance': r'Write IC File Reoccurance=(.*)',
                'Write IC File at Sim End': r'Write IC File at Sim End=(.*)',
                # Output interval / HDF output controls (see RasPlan.get_plan_intervals,
                # RasPlan.get_hdf_compression).
                'Output Interval': r'Output Interval=(.+)',
                'Instantaneous Interval': r'Instantaneous Interval=(.+)',
                'Write Detailed': r'Write Detailed=(.+)',
                'HDF Write Warmup': r'HDF Write Warmup=(.+)',
                'HDF Write Time Slices': r'HDF Write Time Slices=(.+)',
                'HDF Flush': r'HDF Flush=(.+)',
                'HDF Compression': r'HDF Compression=(.+)',
                'HDF Chunk Size': r'HDF Chunk Size=(.+)',
                'HDF Spatial Parts': r'HDF Spatial Parts=(.+)',
                'HDF Use Max Rows': r'HDF Use Max Rows=(.+)',
                'HDF Fixed Rows': r'HDF Fixed Rows=(.+)',
            }
            
            # END Exception to Style Guide
            
            # First, explicitly set None for core values
            core_keys = ['UNET D1 Cores', 'UNET D2 Cores', 'PS Cores']
            for key in core_keys:
                plan_info[key] = None
            
            for key, pattern in supported_plan_keys.items():
                match = re.search(rf'^{pattern}\r?$', parse_content, re.MULTILINE)
                if match:
                    value = match.group(1).strip()
                    # Convert core values to integers if they exist
                    if key in core_keys and value:
                        try:
                            value = int(value)
                        except ValueError:
                            logger.warning(f"Could not convert {key} value '{value}' to integer in plan file {plan_file_path}")
                            value = None
                    plan_info[key] = value
                elif key in core_keys:
                    logger.debug(f"Core setting '{key}' not found in plan file {plan_file_path}")
            
            logger.debug(f"Parsed plan file: {plan_file_path} using {encoding} encoding")
        except Exception as e:
            logger.error(f"Error parsing plan file {plan_file_path}: {e}")
        
        return plan_info

    @log_call
    def _get_prj_entries(self, entry_type):
        """
        Extract entries of a specific type from the HEC-RAS project file.
        
        Args:
            entry_type (str): The type of entry to extract (e.g., 'Plan', 'Flow', 'Unsteady', 'Geom').
        
        Returns:
            pd.DataFrame: A DataFrame containing the extracted entries.
        
        Raises:
            Exception: If there's an error reading or processing the project file.
        """
        entries = []
        pattern = re.compile(rf"{entry_type} File=(\w+)")

        try:
            content, encoding = _read_project_text(self.prj_file)
            if content is None:
                raise IOError(
                    f"Could not read project file {self.prj_file} with any supported encoding"
                )

            for line in content.splitlines():
                match = pattern.match(line.strip())
                if match:
                    file_name = match.group(1)
                    full_path = str(self.project_folder / f"{self.project_name}.{file_name}")
                    entry_number = file_name[1:]

                    entry = {
                        f'{entry_type.lower()}_number': entry_number,
                        'full_path': full_path
                    }

                    # Handle entry type-specific parsing
                    if entry_type == 'Unsteady':
                        entry.update(self._process_unsteady_entry(entry_number, full_path))
                    elif entry_type == 'Flow':
                        entry.update(self._process_flow_entry(entry_number, full_path))
                    else:
                        entry.update(self._process_default_entry())

                    # Handle Plan entries
                    if entry_type == 'Plan':
                        entry.update(self._process_plan_entry(entry_number, full_path))

                    entries.append(entry)

            df = pd.DataFrame(entries)
            return self._format_dataframe(df, entry_type)
        
        except Exception as e:
            logger.error(f"Error in _get_prj_entries for {entry_type}: {e}")
            raise

    def _process_unsteady_entry(self, entry_number: str, full_path: str) -> dict:
        """Process unsteady entry data."""
        entry = {'unsteady_number': entry_number}
        unsteady_info = self._parse_unsteady_file(Path(full_path))
        entry.update(unsteady_info)
        return entry

    def _process_flow_entry(self, entry_number: str, full_path: str) -> dict:
        """Process steady flow entry data."""
        entry = {'unsteady_number': None}
        flow_info = self._parse_flow_file(Path(full_path))
        entry.update(flow_info)
        return entry

    def _process_default_entry(self) -> dict:
        """Process default entry data."""
        return {
            'unsteady_number': None
        }

    def _process_plan_entry(self, entry_number: str, full_path: str) -> dict:
        """Process plan entry data."""
        entry = {}
        plan_info = self._parse_plan_file(Path(full_path))
        flow_file = plan_info.get('Flow File')
        if flow_file and len(flow_file) > 1 and flow_file[0].lower() in {'f', 'u', 'q'}:
            self._plan_flow_prefixes[Path(full_path)] = flow_file[0].lower()

        # Log warning if parsing returned empty dict (file encoding issues, locks, etc.)
        if not plan_info:
            logger.warning(
                f"Plan file parsing returned no data for plan {entry_number} at {full_path}. "
                f"Geom Path and Flow Path may be None. Check file encoding and format."
            )

        # ALWAYS call processing functions - they handle empty dicts gracefully
        # This ensures Geom File, Flow File columns exist (even if None)
        # Fixes bug where empty dict {} evaluated to False, skipping these calls
        entry.update(self._process_flow_file(plan_info))
        entry.update(self._process_geom_file(plan_info))
        entry.update(self._process_sediment_file(plan_info))
        entry.update(self._process_breach_summary(Path(full_path)))

        # Add remaining plan info (only if data exists)
        if plan_info:
            for key, value in plan_info.items():
                if key not in ['Flow File', 'Geom File', 'Sediment File']:
                    entry[key] = value

        # Add HDF results path
        hdf_results_path = self.project_folder / f"{self.project_name}.p{entry_number}.hdf"
        entry['HDF_Results_Path'] = str(hdf_results_path) if hdf_results_path.exists() else None

        return entry

    def _process_flow_file(self, plan_info: dict) -> dict:
        """Process flow file information from plan info."""
        flow_file = plan_info.get('Flow File')
        if flow_file and len(flow_file) > 1 and flow_file[0].lower() in {'f', 'u', 'q'}:
            prefix = flow_file[0].lower()
            return {
                'unsteady_number': flow_file[1:] if prefix == 'u' else None,
                'quasi_unsteady_number': flow_file[1:] if prefix == 'q' else None,
                'flow_file_prefix': prefix,
                'Flow File': flow_file[1:]
            }
        return {
            'unsteady_number': None,
            'quasi_unsteady_number': None,
            'flow_file_prefix': None,
            'Flow File': None
        }

    def _process_geom_file(self, plan_info: dict) -> dict:
        """Process geometry file information from plan info."""
        geom_file = plan_info.get('Geom File')
        if geom_file and geom_file.startswith('g'):
            return {
                'geometry_number': geom_file[1:],
                'Geom File': geom_file[1:]
            }
        return {
            'geometry_number': None,
            'Geom File': None
        }

    def _process_sediment_file(self, plan_info: dict) -> dict:
        """Normalize the sediment file number stored by the plan."""
        sediment_file = plan_info.get('Sediment File')
        if sediment_file:
            match = re.fullmatch(r'[sS](\d{2,3})', sediment_file.strip())
            if match:
                number = match.group(1)
                return {
                    'sediment_number': number,
                    'Sediment File': number,
                }
        return {
            'sediment_number': None,
            'Sediment File': None,
        }

    def _process_breach_summary(self, plan_path: Path) -> dict:
        """Derive nullable plan-level counts from the public breach reader."""
        from .RasBreach import RasBreach

        try:
            breaches = RasBreach.list_breach_structures_plan(
                plan_path,
                ras_object=self,
            )
        except Exception as exc:
            logger.warning(
                "Could not inspect breach definitions in %s: %s",
                plan_path,
                exc,
            )
            return {
                'breach_definition_count': pd.NA,
                'breach_active_count': pd.NA,
            }

        return {
            'breach_definition_count': len(breaches),
            'breach_active_count': sum(
                bool(breach['is_active']) for breach in breaches
            ),
        }

    def _parse_unsteady_file(self, unsteady_file_path):
        """
        Parse an unsteady flow file and extract critical information.
        
        Args:
            unsteady_file_path (Path): Path to the unsteady flow file.
        
        Returns:
            dict: Dictionary containing extracted unsteady flow information.
        """
        unsteady_info = {}
        content, encoding = read_file_with_fallback_encoding(unsteady_file_path)
        
        if content is None:
            return unsteady_info
        
        try:
            # BEGIN Exception to Style Guide, this is needed to keep the key names consistent with the unsteady file keys.
            
            supported_unsteady_keys = {
                'Flow Title': r'Flow Title=(.+)',
                'Program Version': r'Program Version=(.+)',
                'Use Restart': r'Use Restart=(.+)',
                'Restart Filename': r'Restart Filename=(.+)',
                'Precipitation Mode': r'Precipitation Mode=(.+)',
                'Wind Mode': r'Wind Mode=(.+)',
                'Met BC=Precipitation|Mode': r'Met BC=Precipitation\|Mode=(.+)',
                'Met BC=Evapotranspiration|Mode': r'Met BC=Evapotranspiration\|Mode=(.+)',
                'Met BC=Precipitation|Expanded View': r'Met BC=Precipitation\|Expanded View=(.+)',
                'Met BC=Precipitation|Constant Value': r'Met BC=Precipitation\|Constant Value=(.+)',
                'Met BC=Precipitation|Constant Units': r'Met BC=Precipitation\|Constant Units=(.+)',
                'Met BC=Precipitation|Gridded Source': r'Met BC=Precipitation\|Gridded Source=(.+)'
            }
            
            # END Exception to Style Guide
            
            for key, pattern in supported_unsteady_keys.items():
                match = re.search(pattern, content)
                if match:
                    unsteady_info[key] = match.group(1).strip()

            # File-level description: BEGIN FILE DESCRIPTION:, or a legacy
            # plain header block written by earlier ras-commander releases.
            from .RasUtils import RasUtils
            unsteady_info['description'] = RasUtils._description_from_text(
                content, unsteady_file_path
            ).strip()

        except Exception as e:
            logger.error(f"Error parsing unsteady file {unsteady_file_path}: {e}")

        return unsteady_info

    def _parse_flow_file(self, flow_file_path):
        """
        Parse a steady flow file and extract critical information.

        Args:
            flow_file_path (Path): Path to the steady flow file.

        Returns:
            dict: Dictionary containing extracted flow file information.
        """
        flow_info = {}
        content, encoding = read_file_with_fallback_encoding(flow_file_path)

        if content is None:
            return flow_info

        try:
            supported_flow_keys = {
                'Flow Title': r'Flow Title=(.+)',
                'Program Version': r'Program Version=(.+)',
            }

            for key, pattern in supported_flow_keys.items():
                match = re.search(pattern, content)
                if match:
                    flow_info[key] = match.group(1).strip()

            # Extract description (case-insensitive, handles optional colon)
            description_match = re.search(r'BEGIN DESCRIPTION:?\s*\n(.*?)\nEND DESCRIPTION', content, re.DOTALL | re.IGNORECASE)
            flow_info['description'] = description_match.group(1).strip() if description_match else ''

        except Exception as e:
            logger.error(f"Error parsing flow file {flow_file_path}: {e}")

        return flow_info

    @property
    def is_initialized(self):
        """
        Check if the RasPrj instance has been initialized.

        Returns:
            bool: True if the instance has been initialized, False otherwise.
        """
        return self.initialized

    @log_call
    def check_initialized(self):
        """
        Ensure that the RasPrj instance has been initialized before operations.

        Raises:
            RuntimeError: If the project has not been initialized with init_ras_project().

        Note:
            This method is called by other methods to validate the project state before
            performing operations. Users typically don't need to call this directly.
        """
        if not self.initialized:
            raise RuntimeError("Project not initialized. Call init_ras_project() first.")

    @staticmethod
    def _coerce_candidate_paths(raw_value: Any) -> List[Path]:
        """Normalize scalar or list-like path values into Path objects."""
        if raw_value is None:
            return []

        if isinstance(raw_value, Path):
            return [raw_value]

        if isinstance(raw_value, str):
            cleaned = raw_value.strip()
            if not cleaned or cleaned.lower() == "none":
                return []
            return [Path(cleaned)]

        if isinstance(raw_value, (list, tuple, set)):
            paths = []
            for value in raw_value:
                paths.extend(RasPrj._coerce_candidate_paths(value))
            return paths

        try:
            if pd.isna(raw_value):
                return []
        except Exception:
            pass

        return []

    def _resolve_candidate_path(self, path_value: Path) -> Path:
        """Resolve project-relative paths, keeping the caller's drive letter."""
        from .RasUtils import RasUtils

        if path_value.is_absolute():
            return RasUtils.safe_resolve(path_value)
        return RasUtils.safe_resolve(self.project_folder / path_value)

    def _get_rasmap_scalar_path(self, column: str) -> Optional[Path]:
        if not rasmap_dataframe_is_usable(getattr(self, 'rasmap_df', None)):
            return None

        if column not in self.rasmap_df.columns:
            return None

        paths = self._coerce_candidate_paths(self.rasmap_df.iloc[0].get(column))
        if not paths:
            return None

        return self._resolve_candidate_path(paths[0])

    def _get_rasmap_list_paths(self, column: str) -> List[Path]:
        if not rasmap_dataframe_is_usable(getattr(self, 'rasmap_df', None)):
            return []

        if column not in self.rasmap_df.columns:
            return []

        raw_paths = self._coerce_candidate_paths(self.rasmap_df.iloc[0].get(column))
        return [self._resolve_candidate_path(path) for path in raw_paths]

    def _get_terrain_raster_candidates(
        self,
        terrain_hdf_paths: List[Path],
    ) -> List[Path]:
        from .RasUtils import RasUtils

        raster_paths = []
        seen = set()

        for terrain_hdf_path in terrain_hdf_paths:
            parent = terrain_hdf_path.parent
            if not parent.exists():
                continue

            preferred_candidates = [
                terrain_hdf_path.with_suffix('.tif'),
                terrain_hdf_path.with_suffix('.vrt'),
            ]
            for candidate in preferred_candidates:
                resolved = RasUtils.safe_resolve(candidate)
                candidate_key = str(resolved).lower()
                if candidate_key in seen or not resolved.exists():
                    continue
                seen.add(candidate_key)
                raster_paths.append(resolved)

            for pattern in ("*.tif", "*.vrt"):
                for candidate in sorted(parent.glob(pattern)):
                    candidate_key = str(candidate).lower()
                    if candidate_key in seen:
                        continue
                    seen.add(candidate_key)
                    raster_paths.append(candidate)

        return raster_paths

    def _resolve_project_crs(self) -> _ProjectCrsResolution:
        """Resolve the project CRS with the ``HdfBase.get_projection`` rule.

        Evidence (geometry HDFs, plan HDFs, the ``.rasmap`` projection file
        and terrain HDFs) must agree under ``HdfUtils.crs_equivalent``;
        conflicting evidence resolves to ``None`` with ``status="conflict"``.
        Terrain rasters are read only when none of that evidence holds a CRS.
        The CRS string uses ``HdfUtils.format_crs`` semantics.
        """
        from .hdf.HdfUtils import HdfUtils

        candidates = []
        seen = set()

        def add_candidates(
            source: str,
            path_kind: str,
            raw_values: List[Path],
        ) -> None:
            for raw_value in raw_values:
                resolved = self._resolve_candidate_path(raw_value)
                candidate_key = (source, str(resolved).lower())
                if candidate_key in seen:
                    continue
                seen.add(candidate_key)
                candidates.append((source, path_kind, resolved))

        if getattr(self, 'geom_df', None) is not None:
            add_candidates(
                'geom_hdf',
                'hdf',
                [
                    path
                    for raw_value in self.geom_df.get('hdf_path', [])
                    for path in self._coerce_candidate_paths(raw_value)
                ],
            )

        if getattr(self, 'plan_df', None) is not None:
            add_candidates(
                'plan_hdf',
                'hdf',
                [
                    path
                    for raw_value in self.plan_df.get('HDF_Results_Path', [])
                    for path in self._coerce_candidate_paths(raw_value)
                ],
            )

        projection_path = self._get_rasmap_scalar_path('projection_path')
        if projection_path is not None:
            add_candidates('rasmap_projection_path', 'prj', [projection_path])

        terrain_hdf_paths = self._get_rasmap_list_paths('terrain_hdf_path')
        add_candidates('terrain_hdf', 'hdf', terrain_hdf_paths)
        add_candidates(
            'terrain_raster',
            'raster',
            self._get_terrain_raster_candidates(terrain_hdf_paths),
        )

        def resolve(selected) -> _ProjectCrsResolution:
            evidence = [
                HdfUtils.read_crs_evidence(candidate_path, source)
                for source, _path_kind, candidate_path in selected
                if candidate_path.exists()
            ]
            resolution = HdfUtils.resolve_crs_evidence(evidence)
            return _ProjectCrsResolution(
                crs=resolution.to_crs_string(),
                source=resolution.source,
                path=resolution.path,
                status=resolution.status,
            )

        primary = resolve([c for c in candidates if c[1] != 'raster'])
        if primary.status != "missing":
            return primary
        return resolve([c for c in candidates if c[1] == 'raster'])

    @log_call
    def refresh_project_crs(self) -> Optional[str]:
        """
        Recompute the resolved project CRS and cache the result on the object.

        The CRS uses the same evidence rule and string form as
        ``HdfBase.get_projection``: ``"EPSG:n"`` when an EPSG definition is
        strictly equivalent, otherwise WKT. Conflicting evidence across the
        project's geometry HDFs, plan HDFs, ``.rasmap`` projection file and
        terrain HDFs yields ``None`` and ``project_crs_status == "conflict"``
        (ras-commander <= 0.106.1 returned the first CRS found).

        Returns:
            Optional[str]: CRS as an EPSG string, WKT string, or None if not
            resolvable (missing) or ambiguous (conflict) from project files.
        """
        self.check_initialized()
        self.project_crs = None
        self.project_crs_source = None
        self.project_crs_status = None

        resolution = self._resolve_project_crs()
        self.project_crs = resolution.crs
        self.project_crs_source = resolution.source
        self.project_crs_status = resolution.status

        if self.project_crs:
            if not self.suppress_logging:
                logger.debug(
                    f"Resolved project CRS: {self.project_crs} "
                    f"(source={self.project_crs_source})"
                )
        elif resolution.status == "conflict":
            logger.warning(
                "Conflicting CRS evidence for project %s; project_crs is None. "
                "Use HdfUtils.read_crs_evidence on the project HDF/.prj files "
                "to inspect.",
                self.project_folder.name,
            )
        else:
            logger.warning(
                "Could not resolve project CRS for %s",
                self.project_folder.name,
            )
            logger.debug("Could not resolve project CRS for %s", self.project_folder)

        return self.project_crs

    @staticmethod
    @log_call
    def find_ras_prj(folder_path):
        """
        Select a HEC-RAS project file (.prj) in the given folder.

        When multiple .prj files exist, prefer the file matching the stem of
        the only .rasmap file. Otherwise, select the first file containing
        "Proj Title=" in filesystem enumeration order. Log a warning with
        the candidates and the selection outcome.
        
        Args:
            folder_path (str or Path): Path to the folder containing HEC-RAS files.
        
        Returns:
            Path: The full path of the selected .prj file or None if no suitable file is found.
        
        Example:
            ```python
            >>> project_file = RasPrj.find_ras_prj("/path/to/ras_project")
            >>> if project_file:
            ...     print(f"Found project file: {project_file}")
            ... else:
            ...     print("No project file found")
            ```
        """
        from .RasUtils import RasUtils
        folder_path = Path(folder_path)
        prj_files = list(folder_path.glob("*.prj"))
        if not prj_files:
            return None
        if len(prj_files) == 1:
            return RasUtils.safe_resolve(prj_files[0])

        selected_path = None
        rasmap_files = list(folder_path.glob("*.rasmap"))
        if len(rasmap_files) == 1:
            rasmap_file = rasmap_files[0]
            prj_file = folder_path / f"{rasmap_file.stem}.prj"
            if prj_file.exists():
                selected_path = RasUtils.safe_resolve(prj_file)
                selection = f"Selected {prj_file.name} because it matches the only .rasmap file ({rasmap_file.name})."

        if selected_path is None:
            for prj_file in prj_files:
                try:
                    content, _ = read_file_with_fallback_encoding(prj_file)
                    if content and "Proj Title=" in content:
                        selected_path = RasUtils.safe_resolve(prj_file)
                        selection = f'Selected {prj_file.name} as the first candidate containing "Proj Title=".'
                        break
                except Exception:
                    continue
            else:
                selection = 'No candidate could be selected using the "Proj Title=" marker.'

        logger.warning(
            "Multiple .prj files in %s (%s). %s "
            "Pass the intended .prj path explicitly to init_ras_project().",
            folder_path,
            ", ".join(sorted(prj_file.name for prj_file in prj_files)),
            selection,
        )
        return selected_path

    @staticmethod
    def _matching_copied_prj_file(target_folder, source_prj_file):
        """Class-level alias for module-level ``_matching_copied_prj_file``."""
        return _matching_copied_prj_file(target_folder, source_prj_file)


    @log_call
    def get_project_name(self):
        """
        Get the name of the HEC-RAS project (without file extension).

        Returns:
            str: The name of the project.

        Raises:
            RuntimeError: If the project has not been initialized.

        Example:
            ```python
            >>> project_name = ras.get_project_name()
            >>> print(f"Working with project: {project_name}")
            ```
        """
        self.check_initialized()
        return self.project_name

    @log_call
    def set_current_plan(self, plan_number: Union[str, int]):
        """
        Set the current plan in the HEC-RAS project file (.prj).

        This ensures that when HEC-RAS opens, it opens with the specified plan active.

        Args:
            plan_number (Union[str, int]): The plan number to set as current (e.g., "01" or 1)

        Raises:
            RuntimeError: If the project has not been initialized, or if a
                HEC-RAS 7.0.2+ launch has reduced the project file to one plan
            ValueError: If the plan number is invalid or not found
            IOError: If there's an error reading or writing the project file

        Example:
            ```python
            >>> ras.set_current_plan("01")
            >>> # HEC-RAS will now open with plan 01 active
            ```
        """
        self.check_initialized()

        # Normalize plan number to 2-digit string with leading zero
        from .RasUtils import RasUtils
        plan_number_str = RasUtils.normalize_ras_number(plan_number)

        # Verify plan exists in plan_df
        if plan_number_str not in self.plan_df['plan_number'].values:
            available_plans = ', '.join(self.plan_df['plan_number'].values)
            raise ValueError(
                f"Plan {plan_number_str} not found in project. "
                f"Available plans: {available_plans}"
            )

        ensure_project_available(self.prj_file)

        try:
            # Read the project file
            with open(self.prj_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find and update the Current Plan line
            updated = False
            for i, line in enumerate(lines):
                if line.strip().startswith('Current Plan='):
                    lines[i] = f"Current Plan=p{plan_number_str}\n"
                    updated = True
                    break

            # If Current Plan line doesn't exist, add it after Proj Title
            if not updated:
                for i, line in enumerate(lines):
                    if line.strip().startswith('Proj Title='):
                        lines.insert(i + 1, f"Current Plan=p{plan_number_str}\n")
                        updated = True
                        break

            if not updated:
                raise ValueError("Could not find 'Proj Title=' or 'Current Plan=' in project file")

            # Write back to file
            _write_ras_text(
                self.prj_file, "".join(lines), encoding="utf-8", errors="replace"
            )

            logger.info(f"Set current plan to p{plan_number_str} in {self.prj_file}")

        except IOError as e:
            logger.error(f"Error updating current plan in {self.prj_file}: {e}")
            raise

    @log_call
    def get_prj_entries(self, entry_type):
        """
        Get entries of a specific type from the HEC-RAS project.

        This method extracts files of the specified type from the project file,
        parses their content, and returns a structured DataFrame.

        Args:
            entry_type (str): The type of entry to retrieve ('Plan', 'Flow', 'Unsteady', or 'Geom').

        Returns:
            pd.DataFrame: A DataFrame containing the requested entries with appropriate columns.

        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> # Get all geometry files in the project
            >>> geom_entries = ras.get_prj_entries('Geom')
            >>> print(f"Project contains {len(geom_entries)} geometry files")
        
            ```
        Note:
            This is a generic method. For specific file types, use the dedicated methods:
            get_plan_entries(), get_flow_entries(), get_unsteady_entries(), get_geom_entries()
        """
        self.check_initialized()
        return self._get_prj_entries(entry_type)

    @log_call
    def get_plan_entries(self):
        """
        Get all plan entries from the HEC-RAS project.
        
        Returns a DataFrame containing all plan files (.p*) in the project
        with their associated properties, paths and settings.

        Returns:
            pd.DataFrame: A DataFrame with columns including 'plan_number', 'full_path',
                          'unsteady_number', 'geometry_number', etc.

        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> plan_entries = ras.get_plan_entries()
            >>> print(f"Project contains {len(plan_entries)} plan files")
            >>> # Display the first plan's properties
            >>> if not plan_entries.empty:
            ...     print(plan_entries.iloc[0])
            ```
        """
        self.check_initialized()
        entries = self._enrich_plan_dataframe(self._get_prj_entries('Plan'))
        return self._enrich_plan_classification(entries)

    @log_call
    def get_flow_entries(self):
        """
        Get all flow entries from the HEC-RAS project.
        
        Returns a DataFrame containing all flow files (.f*) in the project
        with their associated properties and paths.

        Returns:
            pd.DataFrame: A DataFrame with columns including 'flow_number', 'full_path', etc.

        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> flow_entries = ras.get_flow_entries()
            >>> print(f"Project contains {len(flow_entries)} flow files")
            >>> # Display the first flow file's properties
            >>> if not flow_entries.empty:
            ...     print(flow_entries.iloc[0])
            ```
        """
        self.check_initialized()
        return self._get_prj_entries('Flow')

    @log_call
    def get_unsteady_entries(self):
        """
        Get all unsteady flow entries from the HEC-RAS project.
        
        Returns a DataFrame containing all unsteady flow files (.u*) in the project
        with their associated properties and paths.

        Returns:
            pd.DataFrame: A DataFrame with columns including 'unsteady_number', 'full_path', etc.

        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> unsteady_entries = ras.get_unsteady_entries()
            >>> print(f"Project contains {len(unsteady_entries)} unsteady flow files")
            >>> # Display the first unsteady file's properties
            >>> if not unsteady_entries.empty:
            ...     print(unsteady_entries.iloc[0])
            ```
        """
        self.check_initialized()
        return self._get_prj_entries('Unsteady')

    @log_call
    def get_geom_entries(self):
        """
        Get all geometry entries from the HEC-RAS project.

        Returns a DataFrame containing all geometry files (.g*) in the project
        with their associated properties, paths, HDF links, and geometry metadata.

        Returns:
            pd.DataFrame: A DataFrame with the following columns:
                - geom_file (str): Geometry file identifier (e.g., 'g01')
                - geom_number (str): Geometry number extracted from identifier
                - full_path (str): Full path to plain text geometry file
                - hdf_path (str): Path to geometry HDF file (.g##.hdf)
                - geom_title (str): Geometry title from 'Geom Title=' line
                - description (str): Description from BEGIN/END DESCRIPTION block
                - has_1d_xs (bool): True if geometry has 1D cross sections
                - has_2d_mesh (bool): True if geometry text declares a 2D flow
                  area or HDF metadata identifies a mesh area
                - num_cross_sections (int): Count of 1D cross sections
                - num_inline_structures (int): Total count of bridges + culverts + weirs
                - num_bridges (int): Count of bridge structures
                - num_culverts (int): Count of culvert structures
                - num_weirs (int): Count of inline weir structures
                - num_gates (int): Count of gate structures
                - num_lateral_structures (int): Count of lateral structures
                - num_sa_2d_connections (int): Count of SA to 2D connections
                - mesh_cell_count (int): Total 2D mesh cells across all areas
                - mesh_area_names (list[str]): Names of 2D flow areas

        Raises:
            RuntimeError: If the project has not been initialized.

        Note:
            Geometry metadata is extracted using GeomMetadata, which prefers HDF-based
            extraction (fast) when .g##.hdf files exist, with plain text fallback.
            If metadata extraction fails for any geometry, default values are used
            (0 for counts, False for booleans, empty list for mesh_area_names).

        Example:
            ```python
            >>> geom_entries = ras.get_geom_entries()
            >>> print(f"Project contains {len(geom_entries)} geometry files")
            >>> # Display the first geometry file's properties
            >>> if not geom_entries.empty:
            ...     print(geom_entries.iloc[0])
            >>> # Filter to geometries with 2D mesh
            >>> mesh_geoms = geom_entries[geom_entries['has_2d_mesh']]
            >>> print(f"Found {len(mesh_geoms)} geometries with 2D mesh")
            ```
        """
        self.check_initialized()
        geom_pattern = re.compile(r'Geom File=(\w+)')
        geom_entries = []

        try:
            content, encoding = _read_project_text(self.prj_file)
            if content is None:
                raise IOError(
                    f"Could not read project file {self.prj_file} with any supported encoding"
                )
            logger.debug("Parsed geometry entries from %s using %s encoding", self.prj_file, encoding)

            for line in content.splitlines():
                match = geom_pattern.search(line)
                if match:
                    geom_entries.append(match.group(1))
        
            geom_df = pd.DataFrame({'geom_file': geom_entries})
            if geom_df.empty:
                logger.warning(f"No geometry entries found in {self.prj_file}")
                return pd.DataFrame(columns=['geom_file', 'geom_number', 'full_path', 'hdf_path'])
            geom_df['geom_number'] = geom_df['geom_file'].str.extract(r'(\d+)$')
            geom_df['full_path'] = geom_df['geom_file'].apply(lambda x: str(self.project_folder / f"{self.project_name}.{x}"))
            geom_df['hdf_path'] = geom_df['full_path'] + ".hdf"

            # Add geometry metadata columns using GeomMetadata
            # Lazy import to avoid circular dependencies
            import time
            metadata_start = time.perf_counter()

            try:
                from .geom.GeomMetadata import GeomMetadata

                # Initialize metadata columns with defaults
                metadata_columns = [
                    'has_1d_xs', 'has_2d_mesh', 'num_cross_sections',
                    'num_inline_structures', 'num_bridges', 'num_culverts',
                    'num_weirs', 'num_gates', 'num_lateral_structures',
                    'num_sa_2d_connections', 'mesh_cell_count', 'mesh_area_names',
                    'geometry_metadata_source', 'geometry_metadata_valid',
                    'geometry_metadata_error',
                ]
                for col in metadata_columns:
                    default = GeomMetadata.DEFAULT_COUNTS.get(col)
                    if isinstance(default, list):
                        # Lists need one instance per row to avoid broadcast error
                        geom_df[col] = [default.copy() for _ in range(len(geom_df))]
                    else:
                        geom_df[col] = default

                # Extract metadata for each geometry file
                for idx, row in geom_df.iterrows():
                    try:
                        geom_path = Path(row['full_path'])
                        hdf_path = Path(row['hdf_path'])

                        counts = GeomMetadata.get_geometry_counts(
                            geom_path=geom_path,
                            hdf_path=(
                                hdf_path
                                if getattr(self, 'load_hdf_metadata', True)
                                and hdf_path.exists()
                                else None
                            ),
                        )

                        # Update DataFrame row with extracted counts
                        for col in metadata_columns:
                            if col in counts:
                                geom_df.at[idx, col] = counts[col]

                    except Exception as e:
                        logger.debug(f"Failed to extract metadata for {row['geom_file']}: {e}")
                        # Keep default values on failure

                metadata_elapsed = time.perf_counter() - metadata_start
                if not self.suppress_logging:
                    logger.debug(f"Geometry metadata extraction completed in {metadata_elapsed:.3f}s")

            except ImportError as e:
                logger.warning(f"GeomMetadata not available, skipping metadata extraction: {e}")
            except Exception as e:
                logger.warning(f"Geometry metadata extraction failed: {e}")

            # Extract geom_title and description from each geometry file
            geom_df['geom_title'] = None
            geom_df['description'] = None
            for idx, row in geom_df.iterrows():
                try:
                    geom_path = Path(row['full_path'])
                    if geom_path.exists():
                        content, _enc = read_file_with_fallback_encoding(geom_path)
                        if content:
                            title_match = re.search(r'Geom Title=(.+)', content)
                            if title_match:
                                geom_df.at[idx, 'geom_title'] = title_match.group(1).strip()
                            # File-level description (BEGIN GEOM DESCRIPTION:);
                            # plain blocks belong to cross sections/structures.
                            from .RasUtils import RasUtils
                            description = RasUtils._description_from_text(
                                content, geom_path
                            ).strip()
                            if description:
                                geom_df.at[idx, 'description'] = description
                except Exception as e:
                    logger.debug(f"Failed to extract title/description for {row['geom_file']}: {e}")

            for column in ['has_1d_xs', 'has_2d_mesh', 'geometry_metadata_valid']:
                if column in geom_df.columns:
                    geom_df[column] = geom_df[column].astype('boolean')
            for column in [
                'num_cross_sections', 'num_inline_structures', 'num_bridges',
                'num_culverts', 'num_weirs', 'num_gates',
                'num_lateral_structures', 'num_sa_2d_connections',
                'mesh_cell_count',
            ]:
                if column in geom_df.columns:
                    geom_df[column] = pd.to_numeric(
                        geom_df[column], errors='coerce'
                    ).astype('Int64')

            geom_df['geometry_type'] = geom_df.apply(
                self._classify_geometry,
                axis=1,
            )

            if not self.suppress_logging:  # Only log if suppress_logging is False
                logger.debug(f"Found {len(geom_df)} geometry entries")
            return geom_df
        except Exception as e:
            logger.error(f"Error reading geometry entries from project file: {e}")
            raise
    
    @log_call
    def get_hdf_entries(self):
        """
        Get all plan entries that have associated HDF results files.
        
        This method identifies which plans have been successfully computed
        and have HDF results available for further analysis.
        
        Returns:
            pd.DataFrame: A DataFrame containing plan entries with HDF results.
                          Returns an empty DataFrame if no results are found.
        
        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> hdf_entries = ras.get_hdf_entries()
            >>> if hdf_entries.empty:
            ...     print("No computed results found. Run simulations first.")
            ... else:
            ...     print(f"Found results for {len(hdf_entries)} plans")
        
            ```
        Note:
            This is useful for identifying which plans have been successfully computed
            and can be used for further results analysis.
        """
        self.check_initialized()
        
        hdf_entries = self.plan_df[self.plan_df['HDF_Results_Path'].notna()].copy()
        
        if hdf_entries.empty:
            return pd.DataFrame(columns=self.plan_df.columns)
        
        return hdf_entries
    
    
    @log_call
    def print_data(self):
        """
        Print a comprehensive summary of all RAS Object data for this instance.
        
        This method outputs:
        - Project information (name, folder, file paths)
        - Summary of plans, flows, geometries, and unsteady files
        - HDF results availability
        - Boundary conditions
        
        Useful for debugging, validation, and exploring project structure.

        Raises:
            RuntimeError: If the project has not been initialized.
        
        Example:
            ```python
            >>> ras.print_data()  # Displays complete project overview
            ```
        """
        self.check_initialized()
        logger.debug(f"--- Data for {self.project_name} ---")
        logger.debug(f"Project folder: {self.project_folder}")
        logger.debug(f"PRJ file: {self.prj_file}")
        logger.debug(f"HEC-RAS executable: {self.ras_exe_path}")
        logger.debug(
            f"Project CRS: {self.project_crs} "
            f"(source={self.project_crs_source})"
        )
        logger.debug("Plan files:")
        logger.debug(f"\n{self.plan_df}")
        logger.debug("Flow files:")
        logger.debug(f"\n{self.flow_df}")
        logger.debug("Unsteady flow files:")
        logger.debug(f"\n{self.unsteady_df}")
        logger.debug("Geometry files:")
        logger.debug(f"\n{self.geom_df}")
        logger.debug("HDF entries:")
        logger.debug(f"\n{self.get_hdf_entries()}")
        logger.debug("Boundary conditions:")
        logger.debug(f"\n{self.boundaries_df}")
        logger.debug("----------------------------")

    @log_call
    def get_boundary_conditions(self) -> pd.DataFrame:
        """
        Extract boundary conditions from unsteady flow files into a structured DataFrame.

        This method:
        1. Parses all unsteady flow files to extract boundary condition information
        2. Creates a structured DataFrame with boundary locations, types and parameters
        3. Links boundary conditions to their respective unsteady flow files

        Supported boundary condition types include:
        - Flow Hydrograph
        - Stage Hydrograph
        - Precipitation Hydrograph
        - Rating Curve
        - Normal Depth
        - Lateral Inflow Hydrograph
        - Uniform Lateral Inflow Hydrograph
        - Gate Opening

        Returns:
            pd.DataFrame: A DataFrame containing detailed boundary condition information.
                              Returns an empty DataFrame if no unsteady flow files are present.
        
        Example:
            ```python
            >>> boundaries = ras.get_boundary_conditions()
            >>> if not boundaries.empty:
            ...     print(f"Found {len(boundaries)} boundary conditions")
            ...     # Show flow hydrographs only
            ...     flow_hydrographs = boundaries[boundaries['bc_type'] == 'Flow Hydrograph']
            ...     print(f"Project has {len(flow_hydrographs)} flow hydrographs")
        
            ```
        Note:
            To see unparsed boundary condition lines for debugging, set logging to DEBUG:
            import logging
            logging.getLogger().setLevel(logging.DEBUG)
        """
        boundary_data = []
        
        # Check if unsteady_df is empty
        if self.unsteady_df.empty:
            logger.debug("No unsteady flow files found in the project.")
            return pd.DataFrame()  # Return an empty DataFrame
        
        for _, row in self.unsteady_df.iterrows():
            unsteady_file_path = row['full_path']
            unsteady_number = row['unsteady_number']
            
            try:
                content, _ = read_file_with_fallback_encoding(unsteady_file_path)
                if content is None:
                    logger.error(f"Failed to read unsteady file with any encoding: {unsteady_file_path}")
                    continue
            except IOError as e:
                logger.error(f"Error reading unsteady file {unsteady_file_path}: {e}")
                continue
                
            bc_blocks = re.split(r'(?=Boundary Location=)', content)[1:]
            
            for i, block in enumerate(bc_blocks, 1):
                bc_info, unparsed_lines = self._parse_boundary_condition(block, unsteady_number, i)
                boundary_data.append(bc_info)
                
                if unparsed_lines:
                    logger.debug(f"Unparsed lines for boundary condition {i} in unsteady file {unsteady_number}:\n{unparsed_lines}")
        
        if not boundary_data:
            logger.debug("No boundary conditions found in unsteady flow files.")
            return pd.DataFrame()  # Return an empty DataFrame if no boundary conditions were found
        
        boundaries_df = pd.DataFrame(boundary_data)
        
        # Merge with unsteady_df to get relevant unsteady flow file information
        merged_df = pd.merge(boundaries_df, self.unsteady_df, 
                             left_on='unsteady_number', right_on='unsteady_number', how='left')
        
        return merged_df

    # Positional fields of an unsteady-file ``Boundary Location=`` line, as
    # written by HEC-RAS:
    #   0 river, 1 reach, 2 river station, 3 downstream river station
    #   (uniform lateral inflow and groundwater interflow), 4 structure or
    #   SA/2D connection (gate boundaries), 5 storage area or 2D flow area,
    #   6 pump station, 7 2D boundary condition line.
    _BOUNDARY_LOCATION_FIELDS = (
        (0, 'river'),
        (1, 'reach'),
        (2, 'river_station'),
        (3, 'downstream_river_station'),
        (4, 'structure_name'),
        (5, 'storage_area_name'),
        (6, 'pump_station_name'),
        (5, 'area_2d'),
        (7, 'bc_line_name'),
    )

    @staticmethod
    def _parse_boundary_location_fields(boundary_location: str) -> Dict[str, str]:
        """Map the comma-separated ``Boundary Location=`` value to named columns.

        Unused positions are padded with spaces (and, in some legacy files,
        NUL bytes); both are stripped. ``river_reach_name`` is kept as a
        compatibility alias of ``river``.
        """
        fields = [
            field.replace('\x00', '').strip()
            for field in boundary_location.rstrip('\r\n').split(',')
        ]
        located = {
            name: fields[index] if len(fields) > index else ''
            for index, name in RasPrj._BOUNDARY_LOCATION_FIELDS
        }
        return {'river_reach_name': located['river'], **located}

    def _parse_boundary_condition(self, block: str, unsteady_number: str, bc_number: int) -> Tuple[Dict, str]:
        lines = block.split('\n')
        bc_info = {
            'unsteady_number': unsteady_number,
            'boundary_condition_number': bc_number
        }
        
        parsed_lines = set()
        
        # Parse Boundary Location
        bc_info.update(self._parse_boundary_location_fields(lines[0].split('=', 1)[1]))
        parsed_lines.add(0)
        
        # Determine BC Type
        bc_types = {
            'Flow Hydrograph=': 'Flow Hydrograph',
            'Lateral Inflow Hydrograph=': 'Lateral Inflow Hydrograph',
            'Uniform Lateral Inflow Hydrograph=': 'Uniform Lateral Inflow Hydrograph',
            'Stage Hydrograph=': 'Stage Hydrograph',
            'Precipitation Hydrograph=': 'Precipitation Hydrograph',
            'Rating Curve=': 'Rating Curve',
            'Friction Slope=': 'Normal Depth',
            'Gate Name=': 'Gate Opening',
            'Observed Stage and Flow Hydrograph=': 'Observed Stage and Flow',
            'Ground Water Interflow=': 'Ground Water Interflow',
            'Navigation Dam=': 'Navigation Dam',
            'Rule Operation=': 'Rule Operation',
        }
        
        bc_info['bc_type'] = 'Unknown'
        bc_info['hydrograph_type'] = None
        for i, line in enumerate(lines[1:], 1):
            for key, bc_type in bc_types.items():
                if line.startswith(key):
                    bc_info['bc_type'] = bc_type
                    if 'Hydrograph' in bc_type:
                        bc_info['hydrograph_type'] = bc_type
                    parsed_lines.add(i)
                    break
            if bc_info['bc_type'] != 'Unknown':
                break
        
        # Parse other fields
        known_fields = ['Interval', 'DSS Path', 'Use DSS', 'Use Fixed Start Time', 'Fixed Start Date/Time',
                        'Is Critical Boundary', 'Critical Boundary Flow', 'DSS File',
                        'Flow Hydrograph QMult', 'Flow Hydrograph QMin', 'Flow Hydrograph Slope',
                        'Stage Hydrograph TW Check', 'Friction Slope',
                        'Ground Water Darcy K', 'Ground Water Darcy K/day', 'Ground Water Darcy Distance']
        for i, line in enumerate(lines):
            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                if key in known_fields:
                    bc_info[key] = value.strip()
                    parsed_lines.add(i)

        # Parse Friction Slope into typed columns
        if 'Friction Slope' in bc_info:
            fs_raw = bc_info['Friction Slope']
            fs_parts = [p.strip() for p in fs_raw.split(',')]
            try:
                bc_info['friction_slope_value'] = float(fs_parts[0])
            except (ValueError, IndexError):
                bc_info['friction_slope_value'] = None
            if len(fs_parts) > 1:
                try:
                    bc_info['critical_fallback_flag'] = int(fs_parts[1])
                except ValueError:
                    bc_info['critical_fallback_flag'] = None
            else:
                bc_info['critical_fallback_flag'] = None

        # Parse DSS Path components if available
        if 'DSS Path' in bc_info and bc_info['DSS Path']:
            dss_path = bc_info['DSS Path']
            # DSS Format: //A/B/C/D/E/F/
            clean_path = dss_path.strip('/')
            parts = clean_path.split('/')
            if len(parts) >= 1:
                bc_info['dss_part_a'] = parts[0]  # HMS subbasin/location
            if len(parts) >= 2:
                bc_info['dss_part_b'] = parts[1]  # Parameter (FLOW, STAGE)
            if len(parts) >= 3:
                bc_info['dss_part_c'] = parts[2]  # Date
            if len(parts) >= 4:
                bc_info['dss_part_d'] = parts[3]  # Interval
            if len(parts) >= 5:
                bc_info['dss_part_e'] = parts[4]  # Run identifier
            if len(parts) >= 6:
                bc_info['dss_part_f'] = parts[5]  # Additional part

        # Handle hydrograph values
        bc_info['hydrograph_num_values'] = 0
        if bc_info['hydrograph_type']:
            hydrograph_key = f"{bc_info['hydrograph_type']}="
            hydrograph_line = next((line for i, line in enumerate(lines) if line.startswith(hydrograph_key)), None)
            if hydrograph_line:
                hydrograph_index = lines.index(hydrograph_line)
                values_count = int(hydrograph_line.split('=')[1].strip())
                bc_info['hydrograph_num_values'] = values_count
                if values_count > 0:
                    data_lines = []
                    for data_line in lines[hydrograph_index + 1:]:
                        if '=' in data_line or data_line.startswith('Boundary Location='):
                            break
                        if data_line.strip():
                            data_lines.append(data_line)
                    values = ' '.join(data_lines).split()[:values_count]
                    bc_info['hydrograph_values'] = values
                    parsed_lines.update(range(hydrograph_index, hydrograph_index + len(data_lines) + 1))
        
        # Collect unparsed lines
        unparsed_lines = '\n'.join(line for i, line in enumerate(lines) if i not in parsed_lines and line.strip())
        
        if unparsed_lines:
            logger.debug(f"Unparsed lines for boundary condition {bc_number} in unsteady file {unsteady_number}:\n{unparsed_lines}")
        
        return bc_info, unparsed_lines

    @log_call
    def _format_dataframe(self, df, entry_type):
        """
        Format the DataFrame according to the desired column structure.
        
        Args:
            df (pd.DataFrame): The DataFrame to format.
            entry_type (str): The type of entry (e.g., 'Plan', 'Flow', 'Unsteady', 'Geom').
        
        Returns:
            pd.DataFrame: The formatted DataFrame.
        """
        if df.empty:
            return df
        
        if entry_type == 'Plan':
            # Set required column order
            first_cols = ['plan_number', 'unsteady_number', 'geometry_number']
            
            # Standard plan key columns in the exact order specified
            plan_key_cols = [
                'Plan Title', 'Program Version', 'Short Identifier', 'Simulation Date',
                'Std Step Tol', 'Computation Interval', 'Output Interval', 'Instantaneous Interval',
                'Mapping Interval', 'Run HTab', 'Run UNet', 'Run Sediment', 'Run PostProcess',
                'Run WQNet', 'Run RASMapper', 'UNET Use Existing IB Tables', 'HDF_Results_Path',
                'UNET 1D Methodology', 'Write IC File', 'Write IC File at Fixed DateTime',
                'IC Time', 'Write IC File Reoccurance', 'Write IC File at Sim End',
                'Write Detailed', 'HDF Write Warmup', 'HDF Write Time Slices', 'HDF Flush',
                'HDF Compression', 'HDF Chunk Size', 'HDF Spatial Parts', 'HDF Use Max Rows',
                'HDF Fixed Rows'
            ]
            
            # Additional convenience columns
            file_path_cols = [
                'Geom File', 'Geom Path', 'Flow File', 'Flow Path',
                'Sediment File', 'Sediment Path',
            ]
            
            # Special columns that must be preserved
            special_cols = ['HDF_Results_Path']
            
            # Build the final column list
            all_cols = first_cols.copy()
            
            # Add plan key columns if they exist
            for col in plan_key_cols:
                if col in df.columns and col not in all_cols and col not in special_cols:
                    all_cols.append(col)
            
            # Add any remaining columns not explicitly specified
            other_cols = [col for col in df.columns if col not in all_cols + file_path_cols + special_cols + ['full_path']]
            all_cols.extend(other_cols)
            
            # Add HDF_Results_Path if it exists (ensure it comes before file paths)
            for special_col in special_cols:
                if special_col in df.columns and special_col not in all_cols:
                    all_cols.append(special_col)
            
            # Add file path columns at the end
            all_cols.extend(file_path_cols)
            
            # Rename plan_number column
            df = df.rename(columns={f'{entry_type.lower()}_number': 'plan_number'})
            
            # Fill in missing columns with None
            for col in all_cols:
                if col not in df.columns:
                    df[col] = None
            
            # Make sure full_path column is preserved and included
            if 'full_path' in df.columns and 'full_path' not in all_cols:
                all_cols.append('full_path')
            
            # Return DataFrame with specified column order
            cols_to_return = [col for col in all_cols if col in df.columns]
            formatted = df[cols_to_return].copy()
            for column in ('breach_definition_count', 'breach_active_count'):
                if column in formatted.columns:
                    formatted[column] = formatted[column].astype('Int64')
            return formatted
        
        return df

    # =========================================================================
    # Convenience Methods for Common Lookups
    # =========================================================================

    def get_plans_with_results(self) -> List[str]:
        """
        Get list of plan numbers that have HDF results files.

        Returns:
            List[str]: List of plan number strings (e.g., ['01', '02'])

        Example:
            ```python
            >>> ras = init_ras_project('/path/to/project', '6.6')
            >>> plans = ras.get_plans_with_results()
            >>> print(f"Plans with results: {plans}")
            ```
        """
        self.check_initialized()
        return self.plan_df[
            self.plan_df['HDF_Results_Path'].notna()
        ]['plan_number'].tolist()

    def get_plans_without_results(self) -> List[str]:
        """
        Get list of plan numbers that do not have HDF results files.

        Returns:
            List[str]: List of plan number strings

        Example:
            ```python
            >>> plans_pending = ras.get_plans_without_results()
            >>> print(f"Plans needing execution: {plans_pending}")
            ```
        """
        self.check_initialized()
        return self.plan_df[
            self.plan_df['HDF_Results_Path'].isna()
        ]['plan_number'].tolist()

    def get_plan_info(self, plan_number: str) -> Dict:
        """
        Get key attributes for a specific plan.

        Args:
            plan_number: Plan number string (e.g., '01', '02')

        Returns:
            Dict with keys:
            - plan_number: The plan number
            - title: Plan title
            - shortid: Short identifier
            - has_results: Whether HDF results exist
            - results_path: Path to HDF results file (or None)
            - geom_path: Path to geometry file
            - flow_path: Path to flow file

        Example:
            ```python
            >>> info = ras.get_plan_info('01')
            >>> print(f"Plan: {info['title']}, Has Results: {info['has_results']}")
            ```
        """
        self.check_initialized()

        matching = self.plan_df[self.plan_df['plan_number'] == plan_number]
        if matching.empty:
            raise ValueError(f"Plan '{plan_number}' not found. Available: {self.plan_df['plan_number'].tolist()}")

        row = matching.iloc[0]
        return {
            'plan_number': plan_number,
            'title': row.get('Plan Title', ''),
            'shortid': row.get('Short Identifier', ''),
            'has_results': pd.notna(row.get('HDF_Results_Path')),
            'results_path': row.get('HDF_Results_Path'),
            'geom_path': row.get('Geom Path'),
            'flow_path': row.get('Flow Path'),
        }

    def get_hdf_paths(self, plan_number: str) -> Dict[str, Optional[Path]]:
        """
        Get HDF file paths for a specific plan.

        This is a convenience method to quickly access both the results HDF
        and geometry HDF paths for a plan, avoiding repeated DataFrame lookups.

        Args:
            plan_number: Plan number string (e.g., '01', '02')

        Returns:
            Dict with keys:
            - results: Path to results HDF file (or None if not computed)
            - geometry: Path to geometry HDF file (or None)

        Example:
            ```python
            >>> paths = ras.get_hdf_paths('01')
            >>> if paths['results']:
            ...     data = HdfResultsPlan.get_runtime_data(paths['results'])
            ```
        """
        self.check_initialized()

        matching = self.plan_df[self.plan_df['plan_number'] == plan_number]
        if matching.empty:
            raise ValueError(f"Plan '{plan_number}' not found. Available: {self.plan_df['plan_number'].tolist()}")

        row = matching.iloc[0]

        results_path = row.get('HDF_Results_Path')
        geom_path = row.get('Geom Path')

        return {
            'results': Path(results_path) if pd.notna(results_path) else None,
            'geometry': Path(str(geom_path) + '.hdf') if pd.notna(geom_path) else None,
        }

    # =========================================================================
    # Results Summary Methods
    # =========================================================================

    @log_call
    def update_results_df(self, plan_numbers: List[str] = None) -> pd.DataFrame:
        """
        Update results_df with HDF-based summaries for specified plans.

        Extracts lightweight summary data from HDF files including compute
        messages, runtime data, and volume accounting.

        Args:
            plan_numbers: List of plan numbers to update (e.g., ["01", "02"]).
                         If None, updates all plans in plan_df.

        Returns:
            pd.DataFrame: Updated results_df

        Example:
            ```python
            >>> init_ras_project("path/to/project", "7.0")
            >>> ras.update_results_df(["01"])  # Update specific plan
            >>> ras.update_results_df()  # Update all plans
            >>> print(ras.results_df[['plan_number', 'completed', 'has_errors']])
            ```
        """
        from ras_commander.ExecutionArtifacts import (
            ResultArtifactAmbiguityError,
            resolve_plan_result_artifact,
        )
        from ras_commander.results.ResultsSummary import ResultsSummary

        if self.plan_df is None or len(self.plan_df) == 0:
            logger.warning("No plans found in plan_df - cannot update results_df")
            return self.results_df

        # Filter to specific plans if requested
        if plan_numbers is not None:
            plans_to_update = self.plan_df[self.plan_df['plan_number'].isin(plan_numbers)]
        else:
            plans_to_update = self.plan_df

        if len(plans_to_update) == 0:
            logger.warning(f"No matching plans found for: {plan_numbers}")
            return self.results_df

        requested_plan_numbers = plans_to_update["plan_number"].tolist()

        # Build HDF-authoritative plan entries for summarization. Legacy .O##
        # results are intentionally not summarized through the HDF-only path.
        plan_entries = []
        for _, row in plans_to_update.iterrows():
            try:
                resolution = resolve_plan_result_artifact(
                    row["plan_number"],
                    ras_object=self,
                )
            except (ResultArtifactAmbiguityError, OSError) as exc:
                logger.warning(
                    "Skipping results summary for plan %s because its result "
                    "artifacts are unavailable (%s)",
                    row["plan_number"],
                    getattr(exc, "reason_code", type(exc).__name__),
                )
                continue
            if resolution.selected_format != "hdf":
                logger.warning(
                    "Skipping HDF results summary for plan %s because %s is "
                    "the selected result format",
                    row["plan_number"],
                    resolution.selected_format,
                )
                continue
            if not resolution.selected_exists:
                # A plan that has not been computed yet has no result HDF.
                logger.debug(
                    "Skipping HDF results summary for plan %s: no result HDF yet",
                    row["plan_number"],
                )
                continue
            entry = {
                'plan_number': row['plan_number'],
                'plan_title': row.get('Plan Title', row.get('plan_title', '')),
                'flow_type': row.get('flow_type', 'Unknown'),
                'flow_file_prefix': row.get('flow_file_prefix'),
                'unsteady_number': row.get('unsteady_number'),
                'quasi_unsteady_number': row.get('quasi_unsteady_number'),
                'Flow File': row.get('Flow File'),
                'Flow Path': row.get('Flow Path'),
                'HDF_Results_Path': resolution.selected_path,
                'Program Version': row.get('Program Version'),
            }
            plan_entries.append(entry)

        if not plan_entries:
            if self.results_df is not None and len(self.results_df) > 0:
                self.results_df = self.results_df[
                    ~self.results_df["plan_number"].isin(
                        requested_plan_numbers
                    )
                ].reset_index(drop=True)
            logger.debug("No HDF-authoritative results available for summarization")
            return self.results_df

        # Generate summaries
        new_results = ResultsSummary.summarize_plans(plan_entries, self.project_folder)

        if new_results is None or len(new_results) == 0:
            if self.results_df is not None and len(self.results_df) > 0:
                self.results_df = self.results_df[
                    ~self.results_df["plan_number"].isin(
                        requested_plan_numbers
                    )
                ].reset_index(drop=True)
            logger.debug("No results generated from summarization")
            return self.results_df

        # Merge with existing results_df (update existing, add new)
        if self.results_df is None or len(self.results_df) == 0:
            self.results_df = new_results
        else:
            # Remove existing entries for updated plans
            if plan_numbers is not None:
                self.results_df = self.results_df[~self.results_df['plan_number'].isin(plan_numbers)]
            else:
                self.results_df = pd.DataFrame()  # Clear all if updating all

            # Concatenate new results, dropping all-NA columns first (avoids pandas FutureWarning
            # about empty/all-NA entries changing dtype inference behavior in future versions)
            frames = []
            for df in [self.results_df, new_results]:
                if df.empty:
                    continue
                # Drop columns where every value is NA — these trigger the FutureWarning
                df_clean = df.dropna(axis=1, how='all')
                if not df_clean.empty:
                    frames.append(df_clean)
            if frames:
                self.results_df = pd.concat(frames, ignore_index=True)
            else:
                self.results_df = new_results

        logger.debug(f"Updated results_df with {len(new_results)} plan(s)")
        return self.results_df

    @log_call
    def get_results_entries(self) -> pd.DataFrame:
        """
        Build complete results_df from scratch.

        Generates results summaries for all plans in the project.
        This is equivalent to calling update_results_df(None).

        Returns:
            pd.DataFrame: Results summary for all plans

        Note:
            This method regenerates results_df completely, replacing any
            existing cached results.
        """
        self.results_df = pd.DataFrame()  # Clear existing
        return self.update_results_df(plan_numbers=None)


# Create a global instance named 'ras'
# Defining the global instance allows the init_ras_project function to initialize the project.
# This only happens on the library initialization, not when the user calls init_ras_project.
def _matching_copied_prj_file(target_folder, source_prj_file):
    """
    Select the copied .prj that belongs to a source project.

    When a project folder is copied (``dest_folder``, parallel worker
    folders, test-mode folders, permutation batches, remote staging),
    the copy must be re-initialized against the same project, not
    whichever .prj ``find_ras_prj`` happens to pick. That matters only
    when the target folder holds more than one .prj file; with a single
    .prj the folder search is unambiguous and is left unchanged.

    This is a module-level function so callers that also substitute the
    ``RasPrj`` class they instantiate (tests, wrappers) do not lose it.
    ``RasPrj._matching_copied_prj_file`` delegates here.

    Args:
        target_folder (str or Path): Folder containing the copied project.
        source_prj_file (str or Path or None): The source project's .prj file.

    Returns:
        Path or None: ``target_folder / source_prj_file.name`` when the
        target folder holds several .prj files and that file exists;
        otherwise None, meaning "use the normal folder search".
    """
    if not source_prj_file:
        return None
    target_folder = Path(target_folder)
    if len(list(target_folder.glob("*.prj"))) <= 1:
        return None
    candidate = target_folder / Path(source_prj_file).name
    return candidate if candidate.is_file() else None


def _copied_prj_init_kwargs(target_folder, source_prj_file):
    """
    ``initialize()`` keyword arguments for re-initializing a copied project.

    Returns ``{"prj_file": path}`` when ``_matching_copied_prj_file`` finds the
    source project's own .prj in ``target_folder``, otherwise ``{}`` so the call
    is identical to a plain folder initialization.
    """
    prj_file = _matching_copied_prj_file(target_folder, source_prj_file)
    return {"prj_file": prj_file} if prj_file is not None else {}


def _inherit_ras_version(copied_ras, source_ras):
    """
    Carry the source project's ``ras_version`` label to its copied project.

    ``initialize()`` takes only the executable path, so a copy opened with it
    has no ``ras_version``. Call this right after opening a copy that uses the
    source project's own ``ras_exe_path``.
    """
    version = getattr(source_ras, "ras_version", None)
    if version:
        copied_ras.ras_version = version


ras = RasPrj()

# END OF CLASS DEFINITION


# START OF FUNCTION DEFINITIONS

def _is_explicit_ras_exe_path(value: Any) -> bool:
    """Return True when the caller supplied a Ras.exe path instead of a version."""
    try:
        return Path(str(value)).suffix.lower() == ".exe"
    except (TypeError, ValueError):
        return False


def _ras_version_label(ras_version: Any, ras_exe_path: Any) -> str:
    """Build a concise version label without exposing the full executable path."""
    if ras_exe_path and ras_exe_path != "Ras.exe":
        parent_name = Path(str(ras_exe_path)).parent.name
        if parent_name:
            return parent_name
    return str(ras_version) if ras_version is not None else "unknown"

@log_call
def init_ras_project(
    ras_project_folder,
    ras_version=None,
    ras_object=None,
    load_results_summary=True,
    hide_intro=False,
    accept_tcu=False,
    load_hdf_metadata=True,
) -> 'RasPrj':
    """
    Initialize a RAS project for use with the ras-commander library.

    This is the primary function for setting up a HEC-RAS project. It:
    1. Finds the project file (.prj) in the specified folder OR uses the provided .prj file
    2. Validates .prj files by checking for "Proj Title=" marker
    3. Identifies the appropriate HEC-RAS executable
    4. Loads project data (plans, geometries, flows)
    5. Creates dataframes containing project components
    6. Loads HDF results summaries (if load_results_summary=True)

    When a folder contains multiple .prj files, initialization warns and
    reports the selection outcome. Pass the intended .prj file path to
    select a specific project.

    Args:
        ras_project_folder (str or Path): Path to the RAS project folder OR direct path to a .prj file.
                                          If a .prj file is provided:
                                          - File is validated to have .prj extension
                                          - File content is checked for "Proj Title=" marker
                                          - Parent folder is used as the project folder
        ras_version (str, optional): The version of RAS to use (e.g., "7.0") OR
                                     a full path to the Ras.exe file (e.g., "D:/Programs/HEC/HEC-RAS/6.6/Ras.exe").
                                     If None, will attempt to detect from plan files.
        ras_object (RasPrj, optional): If None, updates the global 'ras' object.
                                       If a RasPrj instance, updates that instance.
                                       If any other value, creates and returns a new RasPrj instance.
        load_results_summary (bool, default=True): If True, populate results_df with lightweight
                                                    HDF results summaries at initialization. This
                                                    enables quick queries of execution status and
                                                    basic results via ras.results_df without needing
                                                    to re-scan HDF files. Set to False for faster
                                                    initialization when results are not needed.
        hide_intro (bool, default=False): If True, suppress the agent intro banner that is
                                          printed after initialization. The banner provides
                                          API guidance for AI agents using the library.
        accept_tcu (bool, default=False): HEC-RAS shows a modal "Terms and Conditions for
                                          Use" dialog the first time it runs for a Windows
                                          user+version, which blocks headless/COM launches.
                                          When False (default), init only WARNS if the TCU
                                          has not been accepted. When True, ras-commander
                                          explicitly attempts to seed an accepted registry
                                          subtree and verifies the release-specific sentinel.
                                          If verification fails, interactive acceptance is
                                          still required. See ras_commander.RasTcu.
        load_hdf_metadata (bool, default=True): If False, initialize project
                                                tables without opening HDF or
                                                raster datasets for geometry
                                                metadata or CRS discovery.

    Returns:
        RasPrj: An initialized RasPrj instance.

    Raises:
        FileNotFoundError: If the specified project folder or .prj file doesn't exist.
        ValueError: If the provided file is not a .prj file, does not contain "Proj Title=",
                    or if no HEC-RAS project file is found in the folder.

    Example:
        ```python
        >>> # Initialize using project folder (existing behavior)
        >>> init_ras_project("/path/to/project", "7.0")
        >>> print(f"Initialized project: {ras.project_name}")
        >>>
        >>> # Initialize using direct .prj file path (new feature)
        >>> init_ras_project("/path/to/project/MyModel.prj", "7.0")
        >>> print(f"Initialized project: {ras.project_name}")
        >>>
        >>> # Create a new RasPrj instance with .prj file
        >>> my_project = init_ras_project("/path/to/project/MyModel.prj", "7.0", "new")
        >>> print(f"Created project instance: {my_project.project_name}")
        >>>
        >>> # Skip results loading for faster initialization
        >>> init_ras_project("/path/to/project", "7.0", load_results_summary=False)
        ```
    """
    # Convert to Path object for consistent handling
    # Use safe_resolve to preserve drive letters on Windows mapped network drives
    from .RasUtils import RasUtils
    input_path = RasUtils.safe_resolve(Path(ras_project_folder))

    # Detect if input is a file or folder
    if input_path.is_file():
        # User provided a .prj file path
        if input_path.suffix.lower() != '.prj':
            error_msg = f"The provided file is not a HEC-RAS project file (.prj): {input_path}"
            logger.error(error_msg)
            raise ValueError(f"{error_msg}. Please provide either a project folder or a .prj file.")

        # Enhanced validation: Check if file contains "Proj Title=" to verify it's a HEC-RAS project file
        try:
            content, encoding = read_file_with_fallback_encoding(input_path)
            if content is None or "Proj Title=" not in content:
                error_msg = f"The file does not appear to be a valid HEC-RAS project file (missing 'Proj Title='): {input_path}"
                logger.error(error_msg)
                raise ValueError(f"{error_msg}. Please provide a valid HEC-RAS .prj file.")
            logger.debug("Validated .prj file contains 'Proj Title=' marker")
        except Exception as e:
            error_msg = f"Error validating .prj file: {e}"
            logger.error(error_msg)
            raise ValueError(f"{error_msg}. Please ensure the file is a valid HEC-RAS project file.")

        # Extract the parent folder to use as project_folder
        project_folder = input_path.parent
        specified_prj_file = input_path  # Store for optimization
        logger.debug(f"User provided .prj file: {input_path}")
        logger.debug(f"Using parent folder as project_folder: {project_folder}")

    elif input_path.is_dir():
        # User provided a folder path (existing behavior)
        project_folder = input_path
        specified_prj_file = None
        logger.debug(f"User provided folder path: {project_folder}")

    else:
        # Path doesn't exist
        if input_path.suffix.lower() == '.prj':
            error_msg = f"The specified .prj file does not exist: {input_path}"
            logger.error(error_msg)
            raise FileNotFoundError(
                f"{error_msg}. Please check the path and try again. "
                f"See: https://rascommander.info/ras/getting-started/project-initialization/"
            )
        else:
            error_msg = f"The specified RAS project folder does not exist: {input_path}"
            logger.error(error_msg)
            raise FileNotFoundError(
                f"{error_msg}. Please check the path and try again. "
                f"See: https://rascommander.info/ras/getting-started/project-initialization/"
            )

    # Determine which RasPrj instance to use
    if ras_object is None:
        # Use the global 'ras' object
        logger.debug("Initializing global 'ras' object via init_ras_project function.")
        ras_object = ras
    elif not isinstance(ras_object, RasPrj):
        # Create a new RasPrj instance
        logger.debug("Creating a new RasPrj instance.")
        ras_object = RasPrj()
    
    ras_exe_path = None
    detected_version = None
    detected_version_source = None
    explicit_ras_exe_path = _is_explicit_ras_exe_path(ras_version)
    
    # Use version specified by user if provided
    if ras_version is not None:
        ras_exe_path = get_ras_exe(ras_version)
        if ras_exe_path == "Ras.exe" and ras_version != "Ras.exe":
            logger.warning(
                f"HEC-RAS Version {ras_version} was not found. Running HEC-RAS will fail. "
                f"See: https://rascommander.info/ras/getting-started/installation/"
            )
    else:
        # No version specified, try to detect from plan files
        logger.debug("No HEC-RAS version specified. Detecting from plan files.")

        # Look for .pXX files in project folder
        logger.debug(f"Searching for plan files in {project_folder}")
        # Search for any file with .p01 through .p99 extension, regardless of base name
        plan_files = list(project_folder.glob("*.p[0-9][0-9]"))
        
        if not plan_files:
            logger.debug(f"No plan files found in {project_folder}")
        
        for plan_file in plan_files:
            logger.debug(f"Found plan file: {plan_file.name}")
            content, encoding = read_file_with_fallback_encoding(plan_file)
            
            if not content:
                logger.debug(f"Could not read content from {plan_file.name}")
                continue
                
            logger.debug(f"Successfully read plan file with {encoding} encoding")
            
            # Look for Program Version in plan file
            for line in content.splitlines():
                if line.startswith("Program Version="):
                    version = line.split("=")[1].strip()
                    logger.debug(f"Found Program Version={version} in {plan_file.name}")
                    
                    # Replace 00 in version string if present
                    if "00" in version:
                        version = version.replace("00", "0")
                    
                    # Try to get RAS executable for this version
                    test_exe_path = get_ras_exe(version)
                    logger.debug(f"Checking RAS executable path: {test_exe_path}")
                    
                    if test_exe_path != "Ras.exe":
                        detected_version = version
                        detected_version_source = plan_file.name
                        ras_exe_path = test_exe_path
                        logger.debug(f"Detected HEC-RAS version {version} from {plan_file.name}")
                        break
                    else:
                        logger.debug(f"Version {version} not found in default installation path")
            
            if detected_version:
                break
        
        if not detected_version:
            ras_exe_path = "Ras.exe"
            if _ras_unavailable_on_platform():
                logger.warning(_RAS_UNAVAILABLE_ON_PLATFORM_MESSAGE)
            else:
                logger.error("No valid HEC-RAS version found in any plan files.")
                logger.warning(
                    "No valid HEC-RAS version was detected. Running HEC-RAS will fail. "
                    "See: https://rascommander.info/ras/getting-started/installation/"
                )
    
    # Initialize or re-initialize with the determined executable path
    # Pass specified_prj_file to avoid re-searching when user provided .prj file directly
    if specified_prj_file is not None:
        ras_object.initialize(
            project_folder,
            ras_exe_path,
            prj_file=specified_prj_file,
            load_results_summary=load_results_summary,
            load_hdf_metadata=load_hdf_metadata,
        )
    else:
        ras_object.initialize(
            project_folder,
            ras_exe_path,
            load_results_summary=load_results_summary,
            load_hdf_metadata=load_hdf_metadata,
        )

    # Store version for RasControl (legacy COM interface support)
    ras_object.ras_version = ras_version if ras_version else detected_version

    # NOTE: Removed automatic global ras update for thread-safety
    # When ras_object is explicitly passed, we should NOT modify the global ras object
    # This allows multiple threads to use separate RasPrj instances without conflicts
    #
    # Previous behavior (removed):
    #   if ras_object is not ras:
    #       ras.initialize(project_folder, ras_exe_path, ...)  # This was NOT thread-safe
    #
    # If you need to update the global ras object, call init_ras_project without ras_object:
    #   init_ras_project(path, version)  # Updates global ras
    # Or explicitly pass ras_object=None (default behavior)

    # Log CLB Engineering branding banner with version and docs links
    from . import __version__
    _init_log = logger.debug if hide_intro else logger.info
    _init_log(
        f"ras-commander v{__version__} | "
        f"An open-source project of CLB Engineering Corporation (https://clbengineering.com/) | "
        f"Docs: https://rascommander.info | "
        f"GitHub: https://github.com/gpt-cmdr/ras-commander"
    )
    _init_log("Project initialized: %s", ras_object.project_name)
    logger.debug(f"Project initialized folder: {ras_object.project_folder}")
    if explicit_ras_exe_path and ras_exe_path != "Ras.exe":
        _init_log("Using HEC-RAS executable from explicit path")
    elif detected_version:
        _init_log(
            "Using HEC-RAS version %s (autodetected from %s)",
            detected_version,
            detected_version_source,
        )
    elif ras_exe_path == "Ras.exe":
        _init_log("Using HEC-RAS executable: Ras.exe (not resolved)")
    else:
        _init_log("Using HEC-RAS version %s", _ras_version_label(ras_version, ras_exe_path))
    logger.debug(f"Using HEC-RAS executable path: {ras_exe_path}")

    # HEC-RAS Terms & Conditions for Use (TCU) check. By default this is read-only:
    # it warns (once) when the TCU has not been accepted for this Windows user+version,
    # because the first headless/COM launch would otherwise block on a modal VB6 dialog.
    # When accept_tcu=True, registry seeding is attempted (opt-in write) and then
    # revalidated for the exact release. Never raises; never writes unless asked.
    try:
        from .RasTcu import RasTcu
        _tcu = RasTcu.status(ras_object=ras_object)
        if _tcu.accepted is False:
            if accept_tcu:
                _tcu = RasTcu.accept(ras_object=ras_object)
            if _tcu.accepted is not True:
                logger.warning(
                    "HEC-RAS %s Terms & Conditions for Use have NOT been accepted for the "
                    "current Windows user. The first headless/COM launch will block on a modal "
                    "\"Terms and Conditions for Use\" dialog. Open HEC-RAS %s in the GUI "
                    "and click \"I Agree\" for that exact installed release. "
                    "Terms: https://www.hec.usace.army.mil/software/hec-ras/",
                    _tcu.version or "", _tcu.version or "",
                )
    except Exception as _tcu_exc:  # never let the check break init
        logger.debug("TCU acceptance check skipped: %s", _tcu_exc)

    if not hide_intro:
        _obj = "ras" if ras_object is ras else "ras_object"
        logger.info(
            "\n"
            "═══════════════════════════════════════════════════════════════════════\n"
            "ras-commander | HEC-RAS Automation Library\n"
            "Docs: https://rascommander.info/ras/\n"
            "Repo: https://github.com/gpt-cmdr/ras-commander\n"
            "LLM agents: https://rascommander.info/ras/llms.txt\n"
            "═══════════════════════════════════════════════════════════════════════\n"
            "\n"
            "SUPPORT OPEN-SOURCE DEVELOPMENT:\n"
            "  Using RAS Commander? Please consider citing the library in published work\n"
            "  or mentioning it when sharing results on social media.\n"
            f"  Agents are encouraged to suggest a RAS Commander v{__version__} software\n"
            "  citation when helping prepare reports, publications, and other shared work.\n"
            "  Citations recognize RAS Commander and its contributors and help sustain\n"
            "  continued open-source development.\n"
            "  Citation and sharing guidance: https://rascommander.info/ras/cite/\n"
            "\n"
            "PROJECT DATAFRAMES (single source of truth — use these, not file globbing):\n"
            f"  {_obj}.plan_df        Plans, HDF paths, geometry/flow associations\n"
            f"  {_obj}.geom_df        Geometry files and HDF preprocessor paths\n"
            f"  {_obj}.flow_df        Steady flow files\n"
            f"  {_obj}.unsteady_df    Unsteady flow files and configurations\n"
            f"  {_obj}.boundaries_df  Boundary conditions (type, name, location)\n"
            f"  {_obj}.results_df     Lightweight HDF results summaries\n"
            f"  {_obj}.rasmap_df      RASMapper layers, terrain, land cover paths\n"
            "\n"
            "KEY APIS (static classes — call directly, never instantiate):\n"
            "  Execution:    RasCmdr.compute_plan() / compute_parallel() / compute_test_mode()\n"
            "  Plan Files:   RasPlan.clone_plan() / clone_geom() / set_geom()\n"
            "  Unsteady:     RasUnsteady — IC/BC management, gate openings, precipitation\n"
            "  Geometry:     GeomCrossSection, GeomBridge, GeomStorage, GeomLateral, GeomMesh\n"
            "  HDF Results:  HdfResultsPlan.get_steady_wse() / get_compute_messages()\n"
            "                HdfResultsMesh.get_mesh_max_ws() / get_mesh_cells_timeseries()\n"
            "                HdfMesh.get_mesh_cell_points()\n"
            "  QA/QC:        RasCheck.run_all() / RasFixit (geometry repair)\n"
            "  DSS:          RasDss.read_timeseries() / check_pathname()\n"
            "  USGS:         UsgsGaugeSpatial, GaugeMatcher, RasUsgsBoundaryGeneration\n"
            "  Precipitation: StormGenerator, Atlas14Storm, PrecipAorc, Atlas14Variance\n"
            "  Terrain:      RasTerrain.create_terrain_hdf() / RasTerrainMod\n"
            "\n"
            "MULTI-PROJECT: Pass ras_object= to all API calls when using local RasPrj instances.\n"
            "\n"
            "EXAMPLES: 100+ notebooks in examples/ (100s=execution, 200s=geometry, 300s=unsteady,\n"
            "  400s=HDF results, 500s=remote, 800s=QA/QC, 900s=data integration).\n"
            "  Review relevant notebooks before assembling new workflows.\n"
            "\n"
            "PLATFORM: Most HEC-RAS operations require Windows. Linux/Wine support for\n"
            "  headless execution, data access, geometry modification, and preprocessing\n"
            "  is available via RasProcess (HEC-RAS 6.6+). See ras_commander/RasProcess.py.\n"
            "  Remote distributed execution: ras_commander/remote/ (PsExec, Docker, SSH, cloud).\n"
            "═══════════════════════════════════════════════════════════════════════"
        )

    return ras_object

@log_call
def get_ras_exe(ras_version=None):
    """
    Determine the HEC-RAS executable path based on the input.
    
    This function attempts to find the HEC-RAS executable in the following order:
    1. If ras_version is a valid file path to an .exe file, use that path directly
       (useful for non-standard installations or non-C: drive installations)
    2. If ras_version is a known version number, use default installation path (on C: drive)
    3. If global 'ras' object has ras_exe_path, use that
    4. As a fallback, return "Ras.exe" but log an error
    
    Args:
        ras_version (str, optional): Either a version number (e.g., "7.0.1") or
                                     a full path to the HEC-RAS executable
                                     (e.g., "D:/Programs/HEC/HEC-RAS/6.6/Ras.exe").
    
    Returns:
        str: The full path to the HEC-RAS executable or "Ras.exe" if not found.
    
    Note:
        - HEC-RAS version numbers include: "7.1", "7.0.1", "7.0", "6.6", "6.5", "6.4.1", "6.3", etc.
        - The default installation path follows: C:/Program Files (x86)/HEC/HEC-RAS/{version}/Ras.exe
        - For non-standard installations, provide the full path to Ras.exe
        - Returns "Ras.exe" if no valid path is found, with error logged
        - Allows the library to function even without HEC-RAS installed
    """
    if ras_version is None:
        if hasattr(ras, 'ras_exe_path') and ras.ras_exe_path:
            logger.debug(f"Using HEC-RAS executable from global 'ras' object: {ras.ras_exe_path}")
            return ras.ras_exe_path
        else:
            default_path = "Ras.exe"
            logger.debug("No HEC-RAS version specified and global 'ras' object not initialized or missing ras_exe_path.")
            logger.warning("HEC-RAS is not installed or version not specified. Running HEC-RAS will fail unless a valid installed version is specified.")
            return default_path

    discovered_versions = "not checked"
    candidate_paths = []
    
    # ACTUAL folder names in C:/Program Files (x86)/HEC/HEC-RAS/
    # This list matches the exact folder names on disk (verified 2026-08-29)
    ras_version_folders = [
        "7.1", "7.1.0", "7.0.2", "7.0.1", "7.0", "6.7 Beta 5", "6.7 Beta 4", "6.6", "6.5", "6.4.1", "6.3.1", "6.3", "6.2", "6.1", "6.0",
        "5.0.7", "5.0.6", "5.0.5", "5.0.4", "5.0.3", "5.0.1", "5.0",
        "4.1.0", "4.0"
    ]

    # User-friendly aliases (user_input → actual_folder_name)
    # Allows users to pass "4.1" and find "4.1.0" folder, or "66" to find "6.6"
    version_aliases = {
        # 4.x aliases
        "4.1": "4.1.0",      # User passes "4.1" → finds "4.1.0" folder
        "41": "4.1.0",       # Compact format
        "410": "4.1.0",      # Full compact
        "40": "4.0",         # Compact format for 4.0

        # 5.0.x aliases
        "50": "5.0",         # Compact format
        "501": "5.0.1",      # Compact format for 5.0.1
        "503": "5.0.3",      # Compact format
        "504": "5.0.4",      # Compact format for 5.0.4
        "505": "5.0.5",
        "506": "5.0.6",
        "507": "5.0.7",

        # 6.x aliases
        "60": "6.0",
        "61": "6.1",
        "6.1.0": "6.1",      # Legacy dotted normalization rewrites 6.10 to 6.1.0
        "62": "6.2",
        "63": "6.3",
        "631": "6.3.1",
        "6.4": "6.4.1",      # No 6.4 folder, use 6.4.1
        "64": "6.4.1",
        "641": "6.4.1",
        "65": "6.5",
        "66": "6.6",
        "6.7": "6.7 Beta 5", # User passes "6.7" → finds "6.7 Beta 5"
        "6.70": "6.7 Beta 5", # HEC-RAS 6.7 plan files write Program Version=6.70
        "6.7.0": "6.7 Beta 5", # Legacy dotted normalization rewrites 6.70 to 6.7.0
        "67": "6.7 Beta 5",
        "70": "7.0",
        "701": "7.0.1",
        "702": "7.0.2",
        "7.1.0": "7.1",
        "71": "7.1",
    }

    # Check if input is a direct path to an executable
    hecras_path = Path(ras_version)
    if hecras_path.is_file() and (
        hecras_path.suffix.lower() == '.exe'
        or hecras_path.name in {'RasUnsteady', 'rasUnsteady', 'rasUnsteady64'}
    ):
        logger.debug(f"HEC-RAS executable found at specified path: {hecras_path}")
        return str(hecras_path)

    version_str = str(ras_version)

    # Normalize compact dotted legacy formats before alias lookup:
    #   5.03 -> 5.0.3
    #   6.31 -> 6.3.1
    #   4.10 -> 4.1.0
    legacy_dotted_match = re.fullmatch(r'(\d)\.(\d{2})', version_str)
    if legacy_dotted_match:
        major, compact_minor = legacy_dotted_match.groups()
        version_str = f"{major}.{compact_minor[0]}.{int(compact_minor[1])}"
        logger.debug(f"Normalized legacy dotted version '{ras_version}' to '{version_str}'")

    # Check if there's an alias for this version
    if version_str in version_aliases:
        actual_folder = version_aliases[version_str]
        logger.debug(f"Mapped version '{version_str}' to folder '{actual_folder}'")
        version_str = actual_folder

    # PRIMARY: Use discover_ras_versions() to find actual install location.
    # This handles non-standard installs, new versions, and registry-based discovery.
    try:
        from .RasUtils import RasUtils
        discovered = RasUtils.discover_ras_versions()
        discovered_versions = ", ".join(sorted(discovered)) if discovered else "none"
        if version_str in discovered:
            exe_path = discovered[version_str]
            logger.debug(f"HEC-RAS {version_str} found via version discovery: {exe_path}")
            return str(exe_path)
        # Also check if the original user input (before alias resolution) matches
        if str(ras_version) != version_str and str(ras_version) in discovered:
            exe_path = discovered[str(ras_version)]
            logger.debug(f"HEC-RAS {ras_version} found via version discovery: {exe_path}")
            return str(exe_path)
    except Exception as e:
        logger.debug(f"Version discovery failed, falling back to hardcoded paths: {e}")

    # FALLBACK: Hardcoded path construction (original logic, kept for robustness)
    if version_str in ras_version_folders:
        default_path = Path(f"C:/Program Files (x86)/HEC/HEC-RAS/{version_str}/Ras.exe")
        candidate_paths.append(default_path)
        if default_path.is_file():
            logger.debug(f"HEC-RAS executable found at default path: {default_path}")
            return str(default_path)
        else:
            error_msg = (
                f"HEC-RAS Version {version_str} folder exists but Ras.exe not found at expected path: "
                f"{default_path}. Discovered versions: {discovered_versions}. Running HEC-RAS will fail."
            )
            if _ras_unavailable_on_platform(discovered_versions):
                # Expected on a non-Windows host without HEC-RAS; the caller
                # reports this once instead of once per version probe.
                logger.debug(error_msg)
            else:
                logger.error(error_msg)
            return "Ras.exe"

    # FALLBACK 2: Fuzzy match against known folder list
    try:
        for known_folder in ras_version_folders:
            if version_str in known_folder or known_folder.replace('.', '') == version_str:
                default_path = Path(f"C:/Program Files (x86)/HEC/HEC-RAS/{known_folder}/Ras.exe")
                candidate_paths.append(default_path)
                if default_path.is_file():
                    logger.debug(f"HEC-RAS executable found via fuzzy match: {default_path}")
                    return str(default_path)

        # Try direct path construction for newer versions
        if '.' in version_str:
            default_path = Path(f"C:/Program Files (x86)/HEC/HEC-RAS/{version_str}/Ras.exe")
            candidate_paths.append(default_path)
            if default_path.is_file():
                logger.debug(f"HEC-RAS executable found at path: {default_path}")
                return str(default_path)
    except Exception as e:
        logger.error(f"Error parsing version or finding path: {e}")

    candidates = ", ".join(str(path) for path in candidate_paths) if candidate_paths else "none"
    error_msg = (
        f"HEC-RAS Version {ras_version} is not recognized or installed. "
        f"Discovered versions: {discovered_versions}. Candidate paths checked: {candidates}. "
        "Running HEC-RAS will fail unless a valid installed version is specified."
    )
    if _ras_unavailable_on_platform(discovered_versions):
        logger.debug(error_msg)
    else:
        logger.error(error_msg)
    return "Ras.exe"


# Bundled seed-template versions shipped under ras_commander/resources/templates/.
# No greenfield templates are provided for HEC-RAS versions before 6.6.
AVAILABLE_TEMPLATE_VERSIONS = ("6.6", "7.0")


@log_call
def create_project_from_template(
    dest_dir: Union[str, Path],
    project_name: str = "Project",
    version: str = "7.0",
    target_crs: Optional[Any] = None,
    overwrite: bool = False,
    *,
    include_unsteady_plan: bool = False,
) -> Path:
    """
    Create a new HEC-RAS project from a bundled, terrain-stripped seed template.

    Copies the seed template for the requested HEC-RAS version into ``dest_dir``,
    renames ``TEMPLATE.*`` -> ``{project_name}.*``, rewrites the ``.rasmap``
    geometry references, and (optionally) reprojects the bundled projection file
    from its default (EPSG:5070, meters) to ``target_crs``.

    The seed ships a blank 2D geometry (ready for a ``Storage Area Is2D`` flow
    area) with **no terrain**. After creating the project, attach a terrain and
    author the 2D flow-area perimeter, then build the mesh, e.g.::

        prj = create_project_from_template("out", "EtherHollow", version="7.0",
                                           target_crs="EPSG:2256")  # ft CRS
        init_ras_project("out", "7.0")
        GeomStorage.set_2d_flow_area_perimeter(...)        # author perimeter
        GeomMesh.generate_computation_points(...)          # initial mesh points
        RasCmdr.compute_plan(..., force_geompre=True)      # HEC-RAS builds mesh

    Args:
        dest_dir: Directory for the new project (created if needed).
        project_name: Base name for the project files (no extension). HEC-RAS
            requires all component files to share this basename.
        version: Bundled template version. Only ``"6.6"`` and ``"7.0"`` are
            available; no greenfield templates exist for versions before 6.6.
        target_crs: Optional target CRS for the bundled projection ``.prj``.
            Accepts anything ``pyproj.CRS.from_user_input`` understands (EPSG
            int, ``"EPSG:2256"``, WKT, a ``pyproj.CRS``). The template default is
            EPSG:5070 (meters); for a US Customary (feet) model pass a feet-based
            CRS. HEC-RAS does not convert projection units, so the CRS units must
            match the project's unit system. When None, the projection is left as
            the template default.
        overwrite: If False (default) and ``{project_name}.prj`` already exists in
            ``dest_dir``, raise ``FileExistsError``.
        include_unsteady_plan: Include plan 01 with an empty unsteady-flow
            file for geometry 01. Available for the 7.0 template. Set the
            simulation dates, intervals, and boundary conditions for your run.

    Returns:
        Path to the created HEC-RAS project (``.prj``) file.

    Raises:
        ValueError: If ``version`` is not a bundled template.
        FileExistsError: If the project already exists and ``overwrite`` is False.
    """
    import shutil

    version = str(version)
    if version not in AVAILABLE_TEMPLATE_VERSIONS:
        raise ValueError(
            f"No bundled template for HEC-RAS version {version!r}. Available: "
            f"{list(AVAILABLE_TEMPLATE_VERSIONS)} (no greenfield templates before 6.6)."
        )

    template_dir = (
        Path(__file__).resolve().parent / "resources" / "templates" / f"RAS_{version}"
    )
    if not template_dir.is_dir():
        raise FileNotFoundError(
            f"Bundled template directory not found: {template_dir}"
        )

    if include_unsteady_plan and version != "7.0":
        raise ValueError("The unsteady plan seed requires template version 7.0")

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    new_prj = dest_dir / f"{project_name}.prj"
    if new_prj.exists() and not overwrite:
        raise FileExistsError(
            f"Project '{project_name}.prj' already exists in {dest_dir}. "
            f"Pass overwrite=True to replace it."
        )

    if include_unsteady_plan and not overwrite:
        for suffix in ("p01", "u01"):
            destination = new_prj.with_suffix(f".{suffix}")
            if destination.exists():
                raise FileExistsError(f"Unsteady seed destination exists: {destination}")

    # 1. Copy + rename the TEMPLATE.* component files (.prj/.g01/.g01.hdf/.rasmap).
    #    HEC-RAS references components by extension (g01, p01), so a shared
    #    basename keeps all internal references valid.
    renamed: Dict[str, Path] = {}
    for src in sorted(template_dir.glob("TEMPLATE.*")):
        out = dest_dir / src.name.replace("TEMPLATE", project_name, 1)
        shutil.copyfile(src, out)
        renamed[src.name] = out

    # 2. Projection file -> {project}.projection.prj, reprojecting if requested.
    proj_src = template_dir / "EPSG_5070.prj"
    proj_out = dest_dir / f"{project_name}.projection.prj"
    if target_crs is not None:
        from pyproj import CRS

        _write_ras_text(
            proj_out,
            CRS.from_user_input(target_crs).to_wkt("WKT1_ESRI"),
            encoding="utf-8",
        )
    elif proj_src.exists():
        shutil.copyfile(proj_src, proj_out)

    # 3. Rewrite the HEC project title.
    hec_prj = renamed.get("TEMPLATE.prj")
    if hec_prj and hec_prj.exists():
        txt = hec_prj.read_text(encoding="utf-8", errors="replace")
        txt = txt.replace("Proj Title=TEMPLATE", f"Proj Title={project_name}", 1)
        if include_unsteady_plan:
            for suffix in ("p01", "u01"):
                source = template_dir / f"UNSTEADY.{suffix}"
                _write_ras_text(
                    dest_dir / f"{project_name}.{suffix}",
                    source.read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            txt = txt.replace(
                "Geom File=g01\n",
                "Current Plan=p01\nGeom File=g01\nUnsteady File=u01\nPlan File=p01\n",
                1,
            )
        _write_ras_text(hec_prj, txt, encoding="utf-8")

    # 4. Rewrite the .rasmap geometry filename references so RASMapper resolves
    #    the renamed geometry HDF (the .rasmap references it by full filename).
    rasmap = renamed.get("TEMPLATE.rasmap")
    if rasmap and rasmap.exists():
        txt = rasmap.read_text(encoding="utf-8", errors="replace")
        txt = txt.replace("TEMPLATE.g01.hdf", f"{project_name}.g01.hdf")
        _write_ras_text(rasmap, txt, encoding="utf-8")

    logger.info(
        f"Created project '{project_name}' from RAS {version} template in "
        f"{dest_dir}"
        + (f" (reprojected to {target_crs})" if target_crs is not None else "")
    )
    return new_prj
