"""
ras_commander.usgs - USGS Gauge Data Integration for HEC-RAS

This subpackage provides tools for integrating USGS gauge data with HEC-RAS models,
including data retrieval, boundary condition generation, initial condition setting,
model validation, and performance metrics.

API Key (Optional but Recommended):
    Get a free USGS API key to increase rate limits from 5 to 10 requests/sec:

    Sign up: https://api.waterdata.usgs.gov/signup/ (instant approval)

    Usage:
        >>> from ras_commander.usgs import test_api_key, generate_gauge_catalog
        >>> if test_api_key("your_key_here"):
        ...     generate_gauge_catalog(api_key="your_key_here", rate_limit_rps=10.0)

Modules:
    core: USGS data retrieval from NWIS (flow, stage, metadata)
    spatial: Spatial queries for USGS gauge discovery
    file_io: File management and caching for gauge data
    visualization: Comparison plots for model validation
    metrics: Statistical metrics for model validation (NSE, KGE, RMSE, etc.)
    real_time: Real-time monitoring and operational forecasting
    catalog: Gauge catalog generation and management
    rate_limiter: API rate limiting and key validation

Public API:
    From core:
        - retrieve_flow_data: Retrieve flow time series from USGS
        - retrieve_stage_data: Retrieve stage time series from USGS
        - get_gauge_metadata: Get gauge metadata (location, drainage area)
        - check_data_availability: Check if data exists for period

    From spatial:
        - find_gauges_in_project: Query USGS gauges within project bounds
        - get_project_gauges_with_data: Find gauges with data for period

    From file_io:
        - get_gauge_data_dir: Get/create gauge_data directory structure
        - cache_gauge_data: Save USGS data to cache
        - load_cached_gauge_data: Load cached USGS data
        - get_cache_filename: Generate standardized filename
        - save_validation_results: Save validation metrics

    From visualization:
        - plot_timeseries_comparison: Main comparison plot (observed vs modeled)
        - plot_scatter_comparison: Scatter plot with 1:1 line
        - plot_residuals: 4-panel residual diagnostics
        - plot_hydrograph: Simple single time series plot

    From metrics:
        - nash_sutcliffe_efficiency: Calculate NSE metric
        - kling_gupta_efficiency: Calculate KGE metric and components
        - calculate_peak_error: Peak value and timing comparison
        - calculate_volume_error: Total volume comparison
        - classify_performance: Classify model performance rating
        - calculate_all_metrics: Comprehensive metric calculation
        - modified_kling_gupta_efficiency: Modified KGE (Kling 2012, CV ratio)
        - rmse_stdev_ratio: RSR (RMSE/StdDev ratio)
        - r_squared: Coefficient of determination (R²)
        - log_nash_sutcliffe_efficiency: Log-transformed NSE
        - normalized_nash_sutcliffe: Normalized NSE mapped to (0, 1]
        - peak_weighted_rmse: Peak-Weighted RMSE
        - index_of_agreement: Willmott Index of Agreement
        - stage_to_depth: Convert stage elevations to depth above datum
        - calculate_stage_metrics: Compute depth-based RMSE, PBIAS, and NRMSE
        - normalized_rmse: Normalize RMSE by peak, mean, or range
        - nrmse_depth_normalized: Depth-normalized RMSE for stage series
        - flow_weighted_rmse: High-flow-emphasis RMSE in flow units
        - fdc_high_flow_bias: FDC high-segment volume bias (FHV-style)
        - baseflow_nse: NSE on baseflow-separated discharge using an explicit
          Lyne-Hollick separation configuration
        - rising_limb_timing_error: Mean threshold-crossing timing error
        - recession_bias: Bias on the observed recession limb only
        - classify_performance_full: Full Moriasi NSE+RSR+PBIAS classification

    From real_time:
        - get_latest_value: Get most recent gauge reading
        - get_recent_data: Get last N hours of data
        - refresh_data: Incrementally update cached data
        - monitor_gauge: Continuous monitoring with callbacks
        - detect_threshold_crossing: Detect threshold exceedance
        - detect_rapid_change: Detect rapid rises/recessions

    From catalog:
        - UsgsGaugeCatalog: Static class for gauge catalog operations
            - generate_gauge_catalog: Create standardized gauge data catalog
            - load_gauge_catalog: Load gauge catalog from standard location
            - load_gauge_data: Load historical data for specific gauge
            - get_gauge_folder: Get path to gauge folder
            - update_gauge_catalog: Refresh existing catalog with new data

    From study:
        - UsgsObservations: Primitive-first gauge data helpers
            - get_gauge_metadata: Retrieve one gauge's metadata
            - get_dataset: Retrieve one normalized dataset by dataset id
            - get_peak_flow_data: Retrieve peak-flow observations
            - summarize_dataset: Build dataset summary metadata
            - analyze_gaps: Build dataset gap analysis
        - UsgsDrainageAreaComparison: Drainage-area comparison helper
            - compare_areas: Compare gauge/basin/TauDEM/model areas

    Workflow note:
        Gauge-study packaging and model-prep readiness/report assembly are kept
        in example notebooks rather than the main public package surface so the
        library stays focused on composable primitives.

    From initial_conditions:
        - InitialConditions: Static class for IC management
            - parse_initial_conditions: Read IC entries from unsteady file
            - create_ic_line: Format IC line for file writing
            - write_initial_conditions: Write IC entries to unsteady file
            - get_ic_value_from_usgs: Retrieve IC value from single USGS gauge
            - generate_ic_from_usgs: Auto-discover gauges, match to XS, generate IC table

    From rate_limiter:
        - test_api_key: Validate USGS API key functionality
        - UsgsRateLimiter: Token bucket rate limiter for API requests
        - retry_with_backoff: Decorator for exponential backoff on API errors
        - get_rate_limit_info: Get current rate limit configuration

Example:
    >>> from ras_commander.usgs import retrieve_flow_data, get_gauge_metadata
    >>>
    >>> # Get gauge information
    >>> metadata = get_gauge_metadata("08074500")
    >>> print(f"Station: {metadata['station_name']}")
    >>>
    >>> # Retrieve flow data for Hurricane Harvey
    >>> flow_df = retrieve_flow_data(
    ...     site_id="08074500",
    ...     start_datetime="2017-08-25",
    ...     end_datetime="2017-09-02",
    ...     data_type='iv'
    ... )
    >>> print(f"Peak flow: {flow_df['value'].max():.0f} cfs")
    >>>
    >>> # Real-time monitoring
    >>> from ras_commander.usgs import get_latest_value
    >>> latest = get_latest_value("08074500", parameter='flow')
    >>> print(f"Current flow: {latest['value']:.0f} cfs ({latest['age_minutes']:.1f} min old)")
"""

# Import and expose public API from core module
from .core import (
    RasUsgsCore,
    configure_rate_limit,
)

# Import and expose public API from spatial module
from .spatial import (
    UsgsGaugeSpatial,
    find_gauges_in_project,
    get_project_gauges_with_data
)

# Import and expose public API from file_io module
from .file_io import (
    RasUsgsFileIo,
)

# Import visualization class and backward-compatible function aliases
from .visualization import (
    RasUsgsVisualization,
    plot_timeseries_comparison,
    plot_scatter_comparison,
    plot_residuals,
    plot_hydrograph,
    # Phase 5: New visualization plots
    plot_flow_duration_curve,
    plot_cumulative_comparison,
)

# Import initial conditions management
from .initial_conditions import (
    InitialConditions,
)

# Import gauge matching functions
from .gauge_matching import (
    GaugeMatcher,
    transform_gauge_coords,
    match_gauge_to_cross_section,
    match_gauge_to_2d_area,
    match_gauge_to_2d_cell,
    match_gauge_to_2d_face,
    match_gauge_to_2d_elements,
    auto_match_gauges
)

# Vertical-datum guard for gauge elevations
from .datum import (
    UsgsVerticalDatum,
    VerticalDatumError,
)

# Import boundary generation functions
from .boundary_generation import (
    BoundaryGenerator,
)

# Import time series processing functions
from .time_series import (
    TimeSeriesProcessor,
)

# Import metrics class and backward-compatible function aliases
from .metrics import (
    RasUsgsMetrics,
    nash_sutcliffe_efficiency,
    kling_gupta_efficiency,
    calculate_peak_error,
    calculate_volume_error,
    classify_performance,
    calculate_all_metrics,
    # Phase 3: HMS-parity metrics
    modified_kling_gupta_efficiency,
    rmse_stdev_ratio,
    r_squared,
    log_nash_sutcliffe_efficiency,
    normalized_nash_sutcliffe,
    peak_weighted_rmse,
    index_of_agreement,
    # Phase 4: CLB Innovation metrics
    stage_to_depth,
    calculate_stage_metrics,
    normalized_rmse,
    nrmse_depth_normalized,
    flow_weighted_rmse,
    fdc_high_flow_bias,
    baseflow_nse,
    rising_limb_timing_error,
    recession_bias,
    classify_performance_full,
)

# Import real-time monitoring functions
from .real_time import (
    RasUsgsRealTime,
)

# Import catalog class
from .catalog import (
    UsgsGaugeCatalog,
)

# Import basin-first study utilities
from .study import (
    UsgsObservations,
    UsgsDrainageAreaComparison,
)

# Import rate limiting utilities
from .rate_limiter import (
    UsgsRateLimiter,
    retry_with_backoff,
    test_api_key,
    configure_api_key,  # DEPRECATED
    check_api_key,
    get_rate_limit_info
)

# Expose static methods directly at package level for convenience
# From core module
retrieve_flow_data = RasUsgsCore.retrieve_flow_data
retrieve_stage_data = RasUsgsCore.retrieve_stage_data
get_gauge_metadata = RasUsgsCore.get_gauge_metadata
check_data_availability = RasUsgsCore.check_data_availability

# From file_io module
get_gauge_data_dir = RasUsgsFileIo.get_gauge_data_dir
cache_gauge_data = RasUsgsFileIo.cache_gauge_data
load_cached_gauge_data = RasUsgsFileIo.load_cached_gauge_data
get_cache_filename = RasUsgsFileIo.get_cache_filename
save_validation_results = RasUsgsFileIo.save_validation_results

# From real_time module
get_latest_value = RasUsgsRealTime.get_latest_value
get_recent_data = RasUsgsRealTime.get_recent_data
refresh_data = RasUsgsRealTime.refresh_data
monitor_gauge = RasUsgsRealTime.monitor_gauge
detect_threshold_crossing = RasUsgsRealTime.detect_threshold_crossing
detect_rapid_change = RasUsgsRealTime.detect_rapid_change

# From boundary_generation module
generate_flow_hydrograph_table = BoundaryGenerator.generate_flow_hydrograph_table
generate_stage_hydrograph_table = BoundaryGenerator.generate_stage_hydrograph_table
update_boundary_hydrograph = BoundaryGenerator.update_boundary_hydrograph

# From time_series module
align_timeseries = TimeSeriesProcessor.align_timeseries
resample_to_hecras_interval = TimeSeriesProcessor.resample_to_hecras_interval
check_data_gaps = TimeSeriesProcessor.check_data_gaps

# From initial_conditions module
generate_ic_from_usgs = InitialConditions.generate_ic_from_usgs

# From catalog module
generate_gauge_catalog = UsgsGaugeCatalog.generate_gauge_catalog
load_gauge_catalog = UsgsGaugeCatalog.load_gauge_catalog
load_gauge_data = UsgsGaugeCatalog.load_gauge_data
get_gauge_folder = UsgsGaugeCatalog.get_gauge_folder
update_gauge_catalog = UsgsGaugeCatalog.update_gauge_catalog

# From study module
retrieve_peak_flow_data = UsgsObservations.get_peak_flow_data
retrieve_observed_dataset = UsgsObservations.get_dataset
summarize_observed_dataset = UsgsObservations.summarize_dataset
analyze_observation_gaps = UsgsObservations.analyze_gaps
compare_drainage_areas = UsgsDrainageAreaComparison.compare_areas

def check_dependencies():
    """
    Check if optional dependencies for USGS module are installed.

    Returns:
        dict: Dictionary with dependency names as keys and availability as boolean values.

    Example:
        >>> from ras_commander.usgs import check_dependencies
        >>> deps = check_dependencies()
        >>> if deps['dataretrieval']:
        ...     print("Ready to retrieve USGS data")
    """
    deps = {}

    # Check dataretrieval (required for USGS NWIS data)
    try:
        import dataretrieval
        deps['dataretrieval'] = True
    except ImportError:
        deps['dataretrieval'] = False

    # Check geopandas (required for spatial queries)
    try:
        import geopandas
        deps['geopandas'] = True
    except ImportError:
        deps['geopandas'] = False

    # Check pyproj (required for coordinate transforms)
    try:
        import pyproj
        deps['pyproj'] = True
    except ImportError:
        deps['pyproj'] = False

    # Check matplotlib (required for visualization)
    try:
        import matplotlib
        deps['matplotlib'] = True
    except ImportError:
        deps['matplotlib'] = False

    return deps


# Define what gets imported with "from ras_commander.usgs import *"
__all__ = [
    # Classes
    'RasUsgsCore',
    'UsgsGaugeSpatial',
    'RasUsgsFileIo',
    'InitialConditions',
    'GaugeMatcher',
    'UsgsVerticalDatum',
    'VerticalDatumError',
    'RasUsgsRealTime',
    'UsgsGaugeCatalog',
    'UsgsObservations',
    'UsgsDrainageAreaComparison',
    # Core data retrieval functions
    'retrieve_flow_data',
    'retrieve_stage_data',
    'get_gauge_metadata',
    'check_data_availability',
    # Spatial query functions
    'find_gauges_in_project',
    'get_project_gauges_with_data',
    # File I/O functions
    'get_gauge_data_dir',
    'cache_gauge_data',
    'load_cached_gauge_data',
    'get_cache_filename',
    'save_validation_results',
    # Gauge matching functions
    'transform_gauge_coords',
    'match_gauge_to_cross_section',
    'match_gauge_to_2d_area',
    'match_gauge_to_2d_cell',
    'match_gauge_to_2d_face',
    'match_gauge_to_2d_elements',
    'auto_match_gauges',
    # IC generation functions
    'generate_ic_from_usgs',
    # Visualization class and functions
    'RasUsgsVisualization',
    'plot_timeseries_comparison',
    'plot_scatter_comparison',
    'plot_residuals',
    'plot_hydrograph',
    # Phase 5: New visualization plots
    'plot_flow_duration_curve',
    'plot_cumulative_comparison',
    # Metrics class and functions
    'RasUsgsMetrics',
    'nash_sutcliffe_efficiency',
    'kling_gupta_efficiency',
    'calculate_peak_error',
    'calculate_volume_error',
    'classify_performance',
    'calculate_all_metrics',
    'modified_kling_gupta_efficiency',
    'rmse_stdev_ratio',
    'r_squared',
    'log_nash_sutcliffe_efficiency',
    'normalized_nash_sutcliffe',
    'peak_weighted_rmse',
    'index_of_agreement',
    # Phase 4: CLB Innovation metrics
    'stage_to_depth',
    'calculate_stage_metrics',
    'normalized_rmse',
    'nrmse_depth_normalized',
    'flow_weighted_rmse',
    'fdc_high_flow_bias',
    'baseflow_nse',
    'rising_limb_timing_error',
    'recession_bias',
    'classify_performance_full',
    # Real-time monitoring functions
    'get_latest_value',
    'get_recent_data',
    'refresh_data',
    'monitor_gauge',
    'detect_threshold_crossing',
    'detect_rapid_change',
    # Boundary generation functions
    'BoundaryGenerator',
    'generate_flow_hydrograph_table',
    'generate_stage_hydrograph_table',
    'update_boundary_hydrograph',
    # Time series processing functions
    'TimeSeriesProcessor',
    'align_timeseries',
    'resample_to_hecras_interval',
    'check_data_gaps',
    # Catalog functions
    'generate_gauge_catalog',
    'load_gauge_catalog',
    'load_gauge_data',
    'get_gauge_folder',
    'update_gauge_catalog',
    # Basin-first study functions
    'retrieve_peak_flow_data',
    'retrieve_observed_dataset',
    'summarize_observed_dataset',
    'analyze_observation_gaps',
    'compare_drainage_areas',
    # Rate limiting utilities
    'UsgsRateLimiter',
    'retry_with_backoff',
    'test_api_key',
    'configure_api_key',  # DEPRECATED
    'check_api_key',
    'get_rate_limit_info',
    'configure_rate_limit',
    # Utility functions
    'check_dependencies',
]
