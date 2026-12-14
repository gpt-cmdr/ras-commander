"""
ras-commander precipitation subpackage: Gridded precipitation data access.

This subpackage provides tools to download and prepare gridded precipitation data
from various sources for use in HEC-RAS rain-on-grid 2D models:

- AORC (Analysis of Record for Calibration) - Historical reanalysis 1979-present
- Atlas 14 (NOAA) - Design storm generation with HMS-equivalent temporal distributions
- Atlas14Grid - Spatially distributed PFE grids with remote access (HTTP range requests)
- Atlas14Variance - Spatial variance analysis for uniform vs. distributed rainfall decisions
- AbmHyetographGrid - Per-pixel Alternating Block Method hyetograph grids (NetCDF for HEC-RAS rain-on-grid)
- Atlas14HyetographGrid - One duration-total depth raster scaled by a shared NOAA temporal curve
- FrequencyStormDdf - Balanced depth-duration storms with optional bounded TP-40 reduction
- Tp40Reduction - Explicit duration-dependent point-to-area factors
- VortexCli - HEC-Vortex CLI wrapper for converting GRIB2/NetCDF to HEC-DSS
- PrecipMrms - MRMS QPE catalog, download, DSS conversion (HEC-Vortex, or the optional native importer), direct hyetograph/NetCDF, and MP4 animation helpers
- PrecipQc - Non-destructive radar-rainfall QC report (missing/negative/sentinel cells, gaps, spikes, PER-CUM alignment, gauge bias)
- RasPrecipGrid - Explicit GeoTIFF/GRIB normalization to durable HEC-RAS NetCDF
- QPF (Quantitative Precipitation Forecast) - NWS forecasts (future)

The primary workflow is:
1. Extract project extent from HEC-RAS HDF file using HdfProject
2. Download precipitation data for the extent and time period
3. Export as HEC-DSS through HEC-Vortex or NetCDF/direct hyetograph inputs for HEC-RAS

Design Storm Generation:
Design-storm methods have different temporal patterns and qualification scopes:

1. **StormGenerator** (Alternating Block Method):
   - Flexible peak positioning (0-100%)
   - Works with any DDF data source
   - Does NOT match HEC-HMS temporal patterns

2. **Atlas14Storm** (Official NOAA Atlas 14 Temporal Distributions):
   - Matches HEC-HMS "Specified Pattern" exactly (10^-6 precision)
   - Uses official NOAA Atlas 14 temporal distribution curves
   - Supports all 5 quartiles (First, Second, Third, Fourth, All Cases)
   - Supports multiple durations (6h, 12h, 24h, 96h)
   - Guaranteed exact depth conservation

3. **FrequencyStorm** (TP-40 Temporal Pattern):
   - Matches HEC-HMS "User Specified Pattern" exactly (10^-6 precision)
   - TP-40 pattern compatible (Houston area)
   - Supports variable durations (6hr to 48hr validated)
   - Guaranteed exact depth conservation

4. **ScsTypeStorm** (SCS Type I/IA/II/III Distributions):
   - Matches HEC-HMS SCS distributions exactly (10^-6 precision)
   - Extracted from HEC-HMS 4.13 source code
   - All 4 SCS types (I, IA, II, III)
   - Duration: 24-hour only (HMS constraint)
   - Guaranteed exact depth conservation

5. **FrequencyStormDdf** (Balanced Depth-Duration Storm):
   - Eight or ten cumulative depth-duration knots
   - 24-hour storms, five-minute intervals, 50% or 67% placement
   - Optional bounded TP-40 reduction preserves the reduced total
   - Bounded record comparisons; not universal HMS equivalence

Choose StormGenerator for flexible peak positioning or non-HMS workflows.
Choose Atlas14Storm for HMS-equivalent workflows with official Atlas 14 patterns (supports 6h, 12h, 24h, 96h).
Choose FrequencyStorm for the fixed TP-40 temporal pattern or when 48-hour duration is needed.
Choose ScsTypeStorm for SCS Type I/IA/II/III distributions (24-hour only).
Choose FrequencyStormDdf for the duration-dependent Hydro-35 configuration
with eight/ten knots, 24h/5min, 50%/67% placement and optional bounded TP-40 reduction.
FrequencyStorm's fixed pattern is not a general DDF frequency-storm solver.

Spatial Variance Analysis:
Atlas14Grid and Atlas14Variance provide tools to assess whether uniform rainfall
assumptions are valid for a HEC-RAS model domain:

3. **Atlas14Grid** (Gridded PFE Access):
   - Remote access to NOAA CONUS NetCDF via HTTP range requests
   - Downloads only data within project extent (99.9% data reduction)
   - Integrates with HEC-RAS 2D flow areas for automatic extent detection

4. **Atlas14Variance** (Variance Analysis):
   - Calculate min/max/mean/range statistics within model domain
   - Assess whether uniform rainfall is appropriate
   - Generate reports and visualizations

Example (Atlas14Storm - HMS Equivalent, Atlas 14):
    >>> from ras_commander.precip import Atlas14Storm, ATLAS14_AVAILABLE
    >>>
    >>> if ATLAS14_AVAILABLE:
    >>>     # Generate 100-year, 24-hour storm for Houston, TX
    >>>     hyeto = Atlas14Storm.generate_hyetograph(
    ...         total_depth_inches=17.9,
    ...         state="tx",
    ...         region=3,
    ...         aep_percent=1.0
    ...     )
    >>>     print(f"Total depth: {hyeto.sum():.6f} inches")  # Exact: 17.900000

Example (FrequencyStorm - HMS Equivalent, TP-40):
    >>> from ras_commander.precip import FrequencyStorm, FREQUENCY_STORM_AVAILABLE
    >>>
    >>> if FREQUENCY_STORM_AVAILABLE:
    >>>     # Generate TP-40 storm (24hr, 5-min, 67% peak - Houston defaults)
    >>>     hyeto = FrequencyStorm.generate_hyetograph(total_depth=13.20)
    >>>     print(f"Generated {len(hyeto)} intervals")  # 289 intervals

Example (ScsTypeStorm - HMS Equivalent, SCS Type II):
    >>> from ras_commander.precip import ScsTypeStorm, SCS_TYPE_AVAILABLE
    >>>
    >>> if SCS_TYPE_AVAILABLE:
    >>>     # Generate SCS Type II storm (most common)
    >>>     hyeto = ScsTypeStorm.generate_hyetograph(
    ...         total_depth_inches=10.0,
    ...         scs_type='II',
    ...         time_interval_min=60
    ...     )
    >>>     print(f"Total depth: {hyeto.sum():.6f} inches")  # Exact: 10.000000

Example (StormGenerator - Alternating Block):
    >>> from ras_commander.precip import StormGenerator
    >>>
    >>> # Download DDF data (returns DataFrame)
    >>> ddf = StormGenerator.download_from_coordinates(38.9, -77.0)
    >>> # Generate hyetograph using static method
    >>> hyeto = StormGenerator.generate_hyetograph(ddf, total_depth_inches=10.0, duration_hours=24, position_percent=50)

Example (AbmHyetographGrid - Per-Pixel ABM Hyetograph Grid):
    >>> from ras_commander.precip import AbmHyetographGrid
    >>>
    >>> # Generate gridded ABM hyetograph from NOAA Atlas 14 (auto-download)
    >>> nc_path = AbmHyetographGrid.generate(
    ...     bounds=(-95.5, 29.5, -95.0, 30.0),  # (west, south, east, north)
    ...     ari_years=100,
    ...     storm_duration_hours=24.0,
    ...     timestep_minutes=15,
    ...     peak_position_percent=50.0,
    ...     output_netcdf="abm_100yr_24hr.nc"
    ... )
    >>>
    >>> # Or use pre-downloaded NOAA Atlas 14 .asc files
    >>> asc_files = {1.0: Path("pfds_1hr.asc"), 24.0: Path("pfds_24hr.asc")}
    >>> nc_path = AbmHyetographGrid.generate_from_asc_files(
    ...     asc_files=asc_files,
    ...     ari_years=100,
    ...     storm_duration_hours=24.0,
    ... )

Example (Atlas14Grid - Spatial PFE):
    >>> from ras_commander.precip import Atlas14Grid
    >>>
    >>> # Get precipitation frequency for HEC-RAS project extent
    >>> pfe = Atlas14Grid.get_pfe_from_project(
    ...     geom_hdf="MyProject.g01.hdf",
    ...     extent_source="2d_flow_area",
    ...     durations=[6, 12, 24],
    ...     return_periods=[10, 50, 100]
    ... )

Example (Atlas14Variance - Assess Uniformity):
    >>> from ras_commander.precip import Atlas14Variance
    >>>
    >>> # Check if uniform rainfall is appropriate (using 2D flow area)
    >>> results = Atlas14Variance.analyze("MyProject.g01.hdf")
    >>> ok, msg = Atlas14Variance.is_uniform_rainfall_appropriate(results)
    >>> print(msg)
    >>>
    >>> # Or analyze using HUC12 watershed boundary
    >>> results = Atlas14Variance.analyze(
    ...     "MyProject.g01.hdf",
    ...     use_huc12_boundary=True
    ... )

Example (AORC - Historical Data):
    >>> from ras_commander import HdfProject
    >>> from ras_commander.precip import PrecipAorc
    >>>
    >>> # Get project bounds in lat/lon
    >>> west, south, east, north = HdfProject.get_project_bounds_latlon(
    ...     "project.g01.hdf",
    ...     buffer_percent=50.0
    ... )
    >>>
    >>> # Download AORC precipitation
    >>> output_path = PrecipAorc.download(
    ...     bounds=(west, south, east, north),
    ...     start_time="2018-09-01",
    ...     end_time="2018-09-03",
    ...     output_path="Precipitation/aorc_precip.nc"
    ... )

Example (MRMS - Historical QPE):
    >>> from ras_commander.precip import PrecipMrms
    >>>
    >>> files = PrecipMrms.download(
    ...     bounds=(-121.79, 38.52, -121.71, 38.59),
    ...     start_time="2022-12-31 00:00",
    ...     end_time="2023-01-01 12:00",
    ...     output_dir="Precipitation/mrms",
    ... )
    >>> mrms_dss = PrecipMrms.to_dss(
    ...     files,
    ...     "Precipitation/mrms_qpe.dss",
    ...     clip_shp="Precipitation/study_area.shp",
    ... )
    >>> hyetograph = PrecipMrms.to_hyetograph(files, bounds=(-121.79, 38.52, -121.71, 38.59))
    >>> PrecipMrms.to_ras_netcdf(files, "Precipitation/mrms_qpe.nc")

Dependencies:
    Install with: pip install ras-commander[precip]

    Required packages:
    - xarray>=2023.0.0
    - zarr>=2.14.0
    - s3fs>=2023.0.0
    - netCDF4>=1.6.0
    - fsspec>=2023.0.0 (for Atlas14Grid remote access)
    - h5py>=3.0.0 (for Atlas14Grid)
    - geopandas>=0.12.0 (for Atlas14Variance)
    - pygeohydro (optional, for HUC12 watershed boundaries in Atlas14Variance)
"""

from ..LoggingConfig import setup_logging as _setup_logging
from .PrecipAorc import PrecipAorc
from .PrecipHrrr import PrecipHrrr
from .PrecipMrms import PrecipMrms
from .PrecipQc import PrecipQc, PrecipQcFlag, PrecipQcReport
from .StormGenerator import StormGenerator
from .FrequencyStormDdf import FrequencyStormDdf
from .Tp40Reduction import Tp40Reduction
from .Atlas14Grid import Atlas14Grid
from .Atlas14HyetographGrid import Atlas14HyetographGrid
from .Atlas14Variance import Atlas14Variance
from .AbmHyetographGrid import AbmHyetographGrid
from .VortexCli import VortexCli
from .PrecipCapabilities import (
    GriddedPrecipitationCapabilities,
    PrecipCapabilities,
    PrecipitationSource,
    QualificationRoute,
    QualificationStatus,
    TimingStatus,
)
from .RasPrecipGrid import (
    GriddedPrecipitationImportResult,
    PrecipitationCube,
    PrecipitationNetcdfResult,
    RasPrecipGrid,
)

# Import from hms-commander (HMS-equivalent hyetograph generation)
try:
    from hms_commander import Atlas14Storm, Atlas14Config, FrequencyStorm, ScsTypeStorm
    ATLAS14_AVAILABLE = True
    FREQUENCY_STORM_AVAILABLE = True
    SCS_TYPE_AVAILABLE = True
except ImportError:
    # hms-commander not installed - HMS-equivalent features not available
    ATLAS14_AVAILABLE = False
    FREQUENCY_STORM_AVAILABLE = False
    SCS_TYPE_AVAILABLE = False
    Atlas14Storm = None
    Atlas14Config = None
    FrequencyStorm = None
    ScsTypeStorm = None

# hms-commander has its own logging bootstrap. Re-run ras-commander setup so
# notebook imports do not retain duplicate root stream handlers.
_setup_logging()

__all__ = [
    'PrecipAorc',
    'PrecipHrrr',                  # HRRR real-time forecast download
    'PrecipMrms',                  # MRMS QPE catalog, download, DSS/direct processing, and animation
    'PrecipQc',                    # Non-destructive radar-rainfall QC (flags, never alters data)
    'PrecipQcFlag',
    'PrecipQcReport',
    'StormGenerator',
    'FrequencyStormDdf',
    'Tp40Reduction',
    'VortexCli',                   # HEC-Vortex CLI wrapper for GRIB2/NetCDF → DSS conversion
    'GriddedPrecipitationCapabilities',
    'PrecipCapabilities',
    'PrecipitationSource',
    'QualificationRoute',
    'QualificationStatus',
    'TimingStatus',
    'GriddedPrecipitationImportResult',
    'PrecipitationCube',
    'PrecipitationNetcdfResult',
    'RasPrecipGrid',
    'Atlas14Grid',                 # Remote access to NOAA Atlas 14 CONUS grids
    'Atlas14HyetographGrid',       # Single-duration depths times an explicitly selected shared NOAA curve
    'Atlas14Variance',             # Spatial variance analysis for precipitation
    'AbmHyetographGrid',           # Per-pixel ABM hyetograph grid generation (NetCDF for HEC-RAS rain-on-grid)
    'Atlas14Storm',                # HMS-equivalent Atlas 14 hyetograph generation
    'Atlas14Config',               # Configuration dataclass for Atlas14Storm
    'FrequencyStorm',              # HMS-equivalent TP-40 hyetograph generation
    'ScsTypeStorm',                # HMS-equivalent SCS Type I/IA/II/III hyetograph generation
    'ATLAS14_AVAILABLE',           # Boolean flag indicating if Atlas14Storm is available
    'FREQUENCY_STORM_AVAILABLE',   # Boolean flag indicating if FrequencyStorm is available
    'SCS_TYPE_AVAILABLE',          # Boolean flag indicating if ScsTypeStorm is available
]
