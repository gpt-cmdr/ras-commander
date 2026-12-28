"""
Class: HdfResultsMesh

Attribution: A substantial amount of code in this file is sourced or derived
from the https://github.com/fema-ffrd/rashdf library,
released under MIT license and Copyright (c) 2024 fema-ffrd

The file has been forked and modified for use in RAS Commander.

-----

All methods in this class are static and designed to be used without instantiation.

## xarray Return Type Conventions

This module uses xarray data structures for efficient multi-dimensional array operations.
Understanding when each return type is used:

**xr.DataArray - Single Variable**:
- Use when returning a SINGLE variable with labeled dimensions
- Example: Water surface elevation time series for one mesh
- Methods: get_mesh_timeseries(), _get_mesh_timeseries_output()
- Structure: Single variable with dimensions (time, cell_id/face_id)

**xr.Dataset - Multiple Variables (Single Mesh)**:
- Use when returning MULTIPLE variables for ONE mesh area
- Example: Face velocity + face flow for a mesh
- Methods: get_mesh_faces_timeseries(), get_boundary_conditions_timeseries()
- Structure: Multiple data variables sharing common dimensions

**Dict[str, xr.Dataset] - Multiple Mesh Areas**:
- Use when returning data for MULTIPLE mesh areas
- Example: All variables for all mesh areas in a model
- Methods: get_mesh_cells_timeseries(), _get_mesh_cells_timeseries_output()
- Structure: Dictionary with mesh names as keys, Dataset for each mesh
- Allows different meshes to have different dimensions

**pandas DataFrame/GeoDataFrame - Summary/Spatial Data**:
- Use for summary statistics (max/min) with geometry
- Methods: get_mesh_max_ws(), get_mesh_min_ws(), get_mesh_max_iter()
- Structure: Tabular data with spatial reference

## Public Functions
- get_mesh_summary(): Get summary output data for a variable → gpd.GeoDataFrame
- get_mesh_summary_values(): Get summary values without geometry → pd.DataFrame
- get_mesh_timeseries(): Get timeseries for one mesh/variable → xr.DataArray
- iter_mesh_timeseries(): Stream bounded time-major xarray batches
- inspect_mesh_series_raw(): Untyped stored identity/attrs/refusal diagnostic → dict
- get_mesh_faces_timeseries(): Get face variables for one mesh → xr.Dataset
- get_mesh_cells_timeseries(): Get cell timeseries for all meshes → Dict[str, xr.Dataset]
- get_mesh_timeseries_availability(): Report per-dataset series availability → pd.DataFrame
- get_mesh_last_iter(): Get last iteration count → pd.DataFrame
- get_mesh_max_ws(): Get maximum water surface → gpd.GeoDataFrame
- get_mesh_min_ws(): Get minimum water surface → gpd.GeoDataFrame
- get_mesh_max_face_v(): Get maximum face velocity → pd.DataFrame
- get_mesh_min_face_v(): Get minimum face velocity → pd.DataFrame
- get_mesh_max_ws_err(): Get maximum water surface error → pd.DataFrame
- get_mesh_max_iter(): Get maximum iteration count → gpd.GeoDataFrame
- get_boundary_conditions_timeseries(): Get all BC timeseries → xr.Dataset
- compare_precipitation_depths(): Compare inline rainfall with native cumulative depth → pd.DataFrame
- write_cell_subset(): Write a mapping-only child plan HDF for exact parent cells

## Private Functions
- _get_mesh_timeseries_output_path(): Get HDF path for timeseries output
- _get_mesh_cells_timeseries_output(): Internal handler for cell timeseries
- _get_mesh_timeseries_output(): Internal handler for mesh timeseries
- _get_mesh_timeseries_output_values_units(): Get values and units
- _get_available_meshes(): Get list of available meshes in HDF
- get_mesh_summary_output(): Internal handler for summary output
- get_mesh_summary_output_group(): Get HDF group for summary output

The class works with HEC-RAS version 6.0+ plan HDF files and uses HdfBase and
HdfUtils for common operations. Methods use @log_call decorator for logging and
@standardize_input decorator to handle different input types.









"""

from __future__ import annotations


import operator
import re
from pathlib import Path
from types import MappingProxyType
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    TYPE_CHECKING,
    Optional,
    Sequence,
    Tuple,
    Union,
    overload,
)

import h5py
import numpy as np
import pandas as pd

from .._optional_deps import (
    OptionalDependencyError,
    optional_module,
    require_module,
)
from .._rasmap_schema import rasmap_dataframe_is_usable
from ..Decorators import log_call, standardize_input
from ..LoggingConfig import get_logger
from .. import fast_results
from .._precip_timing import affected_version, early_rate_changes
from ..fast_hdf import (
    FastHdfError,
    mesh_series_domain,
    native_required,
    read_attr,
    read_attrs,
    read_dataset,
    read_typed,
    reraise_required,
)
from .HdfBase import HdfBase
from .HdfMesh import HdfMesh
from .HdfResultView import HdfResultView, Selection
from .HdfUtils import HdfUtils
from ._raster_interpolation import (
    _build_interpolator, _nearest_grid_indices, _write_interpolated_raster,
)

if TYPE_CHECKING:
    from ._results_subset import MeshResultsSubset

gpd = optional_module("geopandas", "Returning GeoDataFrame results from HdfResultsMesh")
xr = optional_module("xarray", "Returning xarray results from HdfResultsMesh")

logger = get_logger(__name__)

# Meshes already reported as lacking 'Cell Count' (warn once per mesh name).
_UNKNOWN_CELL_COUNT_WARNED: set = set()

HdfInput = Union[int, str, Path, h5py.File]


# Stable-core schema for Base Output/Unsteady Time Series/2D Flow Areas only.
# Observed without Location in HEC-RAS 5.0.7 (e.g. FEMA eBFE AustinOyster.p03.hdf);
# shared names remain compatible with supported 6.x/7.x output and API fixtures.
# Minimal excerpts may omit File Version. These exact rules still apply; future
# version-specific names require separate qualification, not convenience lists.
_LEGACY_MESH_SERIES_DOMAINS = MappingProxyType({
    "Depth": "cell_id",
    "Water Surface": "cell_id",
    "Face Velocity": "face_id",
    "Face Shear Stress": "face_id",
    "Face Area": "face_id",
    "Face Manning's n": "face_id",
})

_BASE_OUTPUT_TIME_PATH = (
    "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/Time"
)


class MeshSeriesAvailabilityError(ValueError):
    """A Base Output mesh series whose stored rows differ from the Time axis.

    Raised identically by eager, lazy-view and streamed mesh time-series
    reads (and by explicit-variable multi-variable reads). It subclasses
    ``ValueError`` and keeps the historical message prefix, so existing
    handlers continue to work. The dataset is never broadcast, truncated,
    padded or re-timed to fit the clock.

    Attributes:
        dataset_path: Absolute HDF path of the refused dataset.
        rows: Stored leading (time) dimension of the dataset.
        time_rows: Length of the Base Output ``Time`` axis.
        stored_bytes: Bytes of data the producer actually stored
            (``h5py`` ``get_storage_size()``).
        disposition: ``"unwritten_placeholder"`` when the producer stored no
            data at all (``stored_bytes == 0``). Its readable values are only
            the HDF5 fill value, not results, so the series is unavailable.
            HEC-RAS 6.6 and 7.0.1 leave ``Face Wind Term`` (no wind forcing)
            and 6.6 leaves ``Face Water Surface`` this way: an extendable
            one-row dataset with no stored chunks beside a longer clock.
            ``"row_count_mismatch"`` when stored data exists but its rows
            differ from the clock; the alignment is unknown.
    """

    def __init__(
        self,
        dataset_path: str,
        rows: int,
        time_rows: int,
        stored_bytes: int,
    ) -> None:
        self.dataset_path = dataset_path
        self.rows = int(rows)
        self.time_rows = int(time_rows)
        self.stored_bytes = int(stored_bytes)
        if self.stored_bytes == 0:
            self.disposition = "unwritten_placeholder"
            detail = (
                "unwritten placeholder: the producer stored no data for this "
                "dataset, so its values are HDF5 fill values, not results; "
                "the series is unavailable"
            )
        else:
            self.disposition = "row_count_mismatch"
            detail = (
                "row count mismatch: stored rows cannot be aligned with the "
                "Time axis"
            )
        super().__init__(
            f"Series rows differ from Base Output Time axis: {dataset_path} "
            f"(rows={self.rows}, Time rows={self.time_rows}, "
            f"stored bytes={self.stored_bytes}; {detail}). See "
            "HdfResultsMesh.get_mesh_timeseries_availability()."
        )

    @classmethod
    def from_dataset(
        cls, dataset: h5py.Dataset, time_rows: int
    ) -> "MeshSeriesAvailabilityError":
        """Build the error from an open dataset and the clock length."""
        return cls(
            dataset.name,
            dataset.shape[0],
            time_rows,
            dataset.id.get_storage_size(),
        )


# Legacy 2D solver convergence log: Base Output/Unsteady Time Series/2D Flow
# Areas/<mesh>/Log Hydraulics. A per-mesh table, not a cell or face series.
# Field labels are the producer's own "Column N" attributes; the accepted label
# strings are exactly those embedded in RasUnsteady.exe 6.0, 6.1, 6.2, 6.3 and
# 6.3.1 (absent from the 5.0.x and 6.4.1+ binaries). One authentic 6.3.1
# output was inspected. Columns with a single producer label have a fixed
# unit suffix regardless of Units System, so that suffix is not unit evidence.
_LOG_HYDRAULICS_NAME = "Log Hydraulics"
_LOG_HYDRAULICS_VERSION_BOUNDS = ((6, 0), (6, 4))  # inclusive lower, exclusive upper
_LOG_HYDRAULICS_COLUMNS = (
    ("total_iterations", ("Total iterations",), "count"),
    ("outer_loop_iterations", ("Outer-loop iterations",), "count"),
    ("inner_loop_iterations", ("Inner-loop iterations",), "count"),
    ("outer_loop_max_water_surface_correction", (
        "Outer-loop max water surface correction (ft)",
        "Outer-loop max water surface correction (m)",
    ), "length"),
    ("max_water_surface_correction_cell_location", (
        "Cell location of max water surface correction",
    ), "cell_location"),
    ("inner_loop_max_volume_residual_per_wet_area", (
        "Inner-loop max volume residual divided by wet area (ft)",
    ), "length"),
    ("max_volume_residual_cell_location", (
        "Cell location of max volume residual divided by wet area",
    ), "cell_location"),
    ("total_volume_balance", (
        "Total volume balance (ft^3)",
        "Total volume balance (m^3)",
    ), "volume"),
    ("max_water_surface_elevation", (
        "Max water surface elevation (ft)",
        "Max water surface elevation (m)",
    ), "length"),
    ("min_water_surface_elevation", (
        "Min water surface elevation (m)",
    ), "length"),
)
_LOG_HYDRAULICS_UNIT_FAMILIES = {
    "US Customary": {"ft", "ft^3"},
    "SI Units": {"m", "m^3"},
}


class HdfResultsMesh:
    """
    Handles mesh-related results from HEC-RAS HDF files.

    Provides methods to extract and analyze:
    - Mesh summary outputs
    - Timeseries data
    - Water surface elevations
    - Velocities
    - Error metrics

    Works with HEC-RAS 6.0+ plan HDF files.
    """
    MESH_CELL_TIME_SERIES_OUTPUT_VARS = [
        "Water Surface", "Depth", "Velocity", "Velocity X", "Velocity Y",
        "Froude Number", "Courant Number", "Shear Stress", "Bed Elevation",
        "Precipitation Rate", "Infiltration Rate", "Evaporation Rate",
        "Percolation Rate", "Groundwater Elevation", "Groundwater Depth",
        "Groundwater Flow", "Groundwater Velocity", "Groundwater Velocity X",
        "Groundwater Velocity Y", "Cell Courant",
        "Cell Divergence Term", "Cell Storage Term", "Cell Water Source Term",
        "Cell Eddy Viscosity - Eddy Viscosity X",
        "Cell Eddy Viscosity - Eddy Viscosity Y",
        "Cell Velocity - Velocity X", "Cell Velocity - Velocity Y",
        "Cell Volume", "Cell Volume Error", "Cell Water Surface Error",
        "Cell Flow Balance", "Cell Invert Depth", "Cell Hydraulic Depth",
    ]

    MESH_FACE_TIME_SERIES_OUTPUT_VARS = [
        "Face Flow", "Face Velocity", "Face Water Surface", "Face Area",
        "Face Manning's n", "Face Courant", "Face Cumulative Volume",
        "Face Eddy Viscosity", "Face Flow Period Average",
        "Face Friction Term", "Face Pressure Gradient Term",
        "Face Shear Stress", "Face Tangential Velocity", "Face Wind Term",
    ]

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_summary_values(
        hdf_path: HdfInput,
        var: str,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
    ) -> pd.DataFrame:
        """Return mesh summary values without constructing geometry.

        Args:
            hdf_path: Path to the plan result HDF.
            var: HEC-RAS summary-output variable name.
            round_to: Time rounding specification for paired time rows.
            include_ghost_cells: Keep rows for the ghost cells HEC-RAS writes
                outside the mesh perimeter (default False). Ghost values are
                placeholders, not solution results. Cell results always carry
                an ``is_ghost_cell`` column.

        Returns:
            DataFrame with mesh name, cell or face identifier, value, and an
            optional time column. Cell results add ``is_ghost_cell``. HDF
            dataset attributes are retained in ``DataFrame.attrs``. No
            Shapely geometry is constructed.

        Raises:
            ValueError: If the summary data cannot be read or has an unexpected
                shape.
        """
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                return HdfResultsMesh._get_mesh_summary_values_output(
                    hdf_file,
                    var,
                    round_to,
                    include_ghost_cells,
                )
        except Exception as exc:
            reraise_required(exc)
            logger.error("Error reading geometry-free mesh summary: %s", exc)
            raise ValueError(f"Failed to get mesh summary values: {exc}") from exc

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_summary(
        hdf_path: HdfInput,
        var: str,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """Get spatial summary output for a mesh variable.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            var: HEC-RAS summary-output variable name, such as
                ``"Maximum Water Surface"``.
            round_to: Time rounding specification for paired time rows.
            include_ghost_cells: Keep rows for the ghost cells HEC-RAS writes
                outside the mesh perimeter (default False). Ghost values are
                placeholders, not solution results. Cell results always carry
                an ``is_ghost_cell`` column.
            include_geometry: Keyword-only. Default True is the convenient
                output: a GeoDataFrame with cell/face geometry. False is the
                fast output: the typed table of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id``/``face_id``.

        Returns:
            GeoDataFrame with mesh name, cell or face identifier, summary
            values, optional summary times, and cell/face geometry; or the
            typed DataFrame when ``include_geometry=False``.

        Raises:
            ValueError: If the summary or geometry cannot be read.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, var, round_to, include_ghost_cells,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_summary: {str(e)}")
            logger.error(f"Variable: {var}")
            raise ValueError(f"Failed to get summary output: {str(e)}")

    @staticmethod
    @overload
    def get_mesh_timeseries(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        truncate: bool = True,
        *,
        time_selection: Selection = None,
        spatial_selection: Selection = None,
        return_type: Literal["xarray"] = "xarray",
        include_ghost_cells: bool = False,
    ) -> xr.DataArray: ...

    @staticmethod
    @overload
    def get_mesh_timeseries(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        truncate: bool = True,
        *,
        time_selection: Selection = None,
        spatial_selection: Selection = None,
        return_type: Literal["view"],
        include_ghost_cells: bool = False,
    ) -> HdfResultView: ...

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_timeseries(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        truncate: bool = True,
        *,
        time_selection: Selection = None,
        spatial_selection: Selection = None,
        return_type: Literal["xarray", "view"] = "xarray",
        include_ghost_cells: bool = False,
    ) -> Union[xr.DataArray, HdfResultView]:
        """
        Get timeseries output for a specific mesh and variable.

        Numeric series must match canonical Base Output Time rows. Rank-one
        time-only series return ``(time,)`` without ghost or spatial coordinates.
        Rank-two series use authoritative scalar ``Location`` (``Cells``,
        ``Cell`` or ``Faces``). Only absent Location permits the immutable
        exact-name legacy schema: Depth/Water Surface are cells; Face Velocity,
        Face Shear Stress, Face Area and Face Manning's n are faces. These
        canonical stable-core names support observed 5.0.7 and compatible
        6.x/7.x output, including excerpts without File Version. Both paths
        require matching stored geometry counts. Invalid present Location,
        unknown legacy names and contradictory axes raise ValueError; shape
        and name substrings never select a domain. ``Cell Hydraulic Depth`` is
        a literal variable distinct from ``Depth``; no alias is applied.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            mesh_name: Name of the 2D flow area.
            var: HEC-RAS time-series variable to retrieve.
            truncate: Whether to truncate leading/trailing zero-only
                rows (default True). An all-zero selection retains its full
                time extent. Eager materialization reads once and trims in
                memory; lazy views defer the bounded scan until needed.
            time_selection: Source-coordinate integer or forward slice applied
                before materialization.
            spatial_selection: Source-coordinate integer or forward slice of
                cells/faces applied before materialization. Truncation is
                evaluated over this selected spatial subset.
            return_type: ``"xarray"`` (default) or opt-in ``"view"``.
            include_ghost_cells: Keep the ghost-cell columns HEC-RAS writes
                after the physical cells of a cell variable (default False).
                Ghost values are placeholders, not solution results. When
                False, ``spatial_selection`` is clipped to the physical cells,
                negative positions count back from the last physical cell, and
                selecting a single ghost cell raises ``ValueError``. Face
                variables are unaffected.

        Returns:
            xr.DataArray or HdfResultView: **Single variable** time series data.
                Use DataArray when extracting ONE variable for ONE mesh.
                ``return_type="view"`` returns a lazy source-backed view.

                Dimensions:
                    - time: Timestamps
                    - face_id/cell_id: IDs for faces/cells

                Coordinates (cell variables, xarray only):
                    - is_ghost_cell: True for ghost cells outside the mesh
                      perimeter (cell IDs at or above the area's
                      ``Cell Count``)

                Attributes:
                    - units: Variable units
                    - mesh_name: Name of mesh
                    - variable: Variable name

                When to use: Single variable extraction for focused analysis.
                For multiple variables, use ``get_mesh_cells_timeseries()``
                which returns ``Dict[str, Dataset]``.

        Raises:
            MeshSeriesAvailabilityError: If the stored rows differ from the
                Base Output Time axis (a ``ValueError`` subclass naming the
                dataset, its row count, the clock length and whether it is an
                unwritten producer placeholder). Raised when the view is
                created, so eager, view and streamed reads fail identically.
            ValueError: If the variable or return type is invalid.
            TypeError: If a selection is not integer-like or a slice.
            IndexError: If an integer selection is outside the source extent.
            FileNotFoundError: If a lazy view's source is moved before use.
            RuntimeError: If a lazy view's source changes after creation.

        Valid variables include:
            "Water Surface", "Face Velocity", "Cell Velocity - Velocity X"...
        """
        if return_type not in ("xarray", "view"):
            raise ValueError("return_type must be 'xarray' or 'view'")
        view, cell_count = HdfResultsMesh._get_mesh_result_view(
            hdf_path,
            mesh_name,
            var,
            truncate=truncate,
            time_selection=time_selection,
            spatial_selection=spatial_selection,
            include_ghost_cells=include_ghost_cells,
        )
        if return_type == "view":
            return view
        return HdfResultsMesh._flag_ghost_cell_coord(view.to_xarray(), cell_count)

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def iter_mesh_timeseries(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        *,
        time_selection: Selection = None,
        spatial_selection: Selection = None,
        batch_size: Optional[int] = None,
        max_chunk_bytes: int = 16 * 1024 * 1024,
        include_ghost_cells: bool = False,
    ) -> Iterator[xr.DataArray]:
        """Yield untruncated, bounded time-major batches for one mesh variable.

        The returned iterator owns one read-only HDF handle for the duration of
        iteration. Each batch uses the established xarray DataArray schema.
        Geometry is not constructed. The iterator deliberately does not trim
        leading or trailing zero-only rows so every selected source timestep is
        emitted exactly once.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            mesh_name: Name of the 2D flow area.
            var: HEC-RAS time-series variable name.
            time_selection: Source-coordinate integer or forward slice.
            spatial_selection: Source-coordinate integer or forward slice of
                cells or faces.
            batch_size: Optional explicit number of timesteps per batch.
            max_chunk_bytes: Byte target used when ``batch_size`` is omitted.
            include_ghost_cells: Keep the ghost-cell columns of a cell
                variable (default False). When False, ``spatial_selection`` is
                clipped to the physical cells.

        Returns:
            Iterator of labeled xarray DataArray batches.

        Raises:
            MeshSeriesAvailabilityError: If the stored rows differ from the
                Base Output Time axis; raised before any batch is produced.
            ValueError: If the variable, selection, or batch sizing is invalid.
            TypeError: If a selection is not integer-like or a slice.
            IndexError: If an integer selection is outside the source extent.
            FileNotFoundError: If the source is moved before iteration.
            RuntimeError: If the source changes after iterator creation.
        """
        view, _cell_count = HdfResultsMesh._get_mesh_result_view(
            hdf_path,
            mesh_name,
            var,
            truncate=False,
            time_selection=time_selection,
            spatial_selection=spatial_selection,
            include_ghost_cells=include_ghost_cells,
        )
        return view.iter_batches(
            batch_size=batch_size,
            max_chunk_bytes=max_chunk_bytes,
        )

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def inspect_mesh_series_raw(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        *,
        include_values: bool = False,
    ) -> Dict[str, Any]:
        """Describe one Base Output mesh series exactly as stored, without typing it.

        This is a diagnostic accessor for series that the typed readers refuse,
        such as a dataset whose stored ``Location`` contradicts its width. It
        reports the stored identity, shape, dtype and attributes, the canonical
        Time row count, the stored geometry counts, and the typed-reader outcome
        with its refusal reason. It never assigns a physical domain or a unit
        interpretation: ``physical_domain`` and ``units_interpretation`` are
        always ``"unqualified"``, and a rank-two dataset's axes are
        ``("raw_row", "raw_column")``. ``time_axis["matches_rows"]`` reports
        whether the row count equals the canonical Base Output Time axis; no
        timestamps are attached. Column positions are not cell or face
        identifiers. No values are
        converted, relabelled, filtered, broadcast or reconstructed. Use
        ``get_mesh_timeseries()`` or ``iter_mesh_timeseries()`` for qualified
        spatial series.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            mesh_name: Name of the 2D flow area.
            var: Exact dataset name under the mesh's Base Output Unsteady Time
                Series group.
            include_values: Return a copy of the stored array under ``values``
                (default False). Values keep the stored dtype and are not
                interpreted.

        Returns:
            dict with keys ``dataset_path``, ``mesh_name``, ``variable``,
            ``file_version`` (stored text or None), ``shape``, ``dtype``,
            ``attrs`` (stored attributes; bytes decoded as UTF-8 when possible),
            ``stored_location``, ``stored_units``, ``axes``, ``time_axis``
            (``path``, ``rows``, ``matches_rows``), ``geometry_counts``
            (``stored_cells``, ``physical_cells``, ``faces``; None when absent),
            ``typed_status`` (``"qualified"`` or ``"refused"``), ``typed_domain``
            (the typed readers' ``"cell_id"``, ``"face_id"`` or ``"time"``, or
            None when refused), ``refusal_reason``, ``physical_domain``,
            ``units_interpretation`` and ``values`` (None unless requested).

        Raises:
            ValueError: If the dataset is absent or is not an HDF dataset.
        """
        def raw(value: Any) -> Any:
            if isinstance(value, (bytes, np.bytes_)):
                try:
                    return bytes(value).decode("utf-8")
                except UnicodeDecodeError:
                    return bytes(value)
            if isinstance(value, np.ndarray):
                return [raw(item) for item in value.tolist()] if value.ndim else raw(value.item())
            if isinstance(value, np.generic):
                return value.item()
            return value

        def stored_text(attrs: Dict[str, Any], key: str) -> Optional[str]:
            value = attrs.get(key)
            if isinstance(value, list) and len(value) == 1:
                value = value[0]
            return value if isinstance(value, str) else None

        dataset_path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, var)
        time_path = (
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series/Time"
        )
        source_path = Path(hdf_path)
        stat_before = source_path.stat()
        with h5py.File(source_path, "r") as hdf_file:
            dataset = hdf_file.get(dataset_path)
            if not isinstance(dataset, h5py.Dataset):
                raise ValueError(f"Mesh series dataset not found: /{dataset_path}")
            attrs = {key: raw(value) for key, value in dataset.attrs.items()}
            version = hdf_file.attrs.get("File Version")
            time = hdf_file.get(time_path)
            time_rows = (
                int(time.shape[0])
                if isinstance(time, h5py.Dataset) and time.ndim == 1
                else None
            )
            geometry = f"Geometry/2D Flow Areas/{mesh_name}"
            counts = {}
            for key, name in (("stored_cells", "Cells Center Coordinate"),
                              ("faces", "Faces FacePoint Indexes")):
                item = hdf_file.get(f"{geometry}/{name}")
                counts[key] = (
                    int(item.shape[0])
                    if isinstance(item, h5py.Dataset) and item.ndim >= 1
                    else None
                )
            try:
                counts["physical_cells"] = HdfResultsMesh._physical_cell_counts(
                    hdf_file
                ).get(mesh_name)
            except (KeyError, ValueError, TypeError):
                counts["physical_cells"] = None
            try:
                typed_domain = HdfResultsMesh._mesh_series_id_dim(
                    hdf_file, mesh_name, dataset
                )
                typed_status, refusal_reason = "qualified", None
            except ValueError as exc:
                typed_domain, typed_status, refusal_reason = None, "refused", str(exc)
            except FastHdfError as exc:
                # Native mode: report the engine's refusal; a diagnostic never raises it.
                typed_domain, typed_status, refusal_reason = None, "refused", f"native: {exc}"
            values = dataset[()].copy() if include_values else None
            shape = tuple(int(value) for value in dataset.shape)
            result = {
                "dataset_path": dataset.name,
                "mesh_name": mesh_name,
                "variable": var,
                "file_version": raw(version) if version is not None else None,
                "shape": shape,
                "dtype": str(dataset.dtype),
                "attrs": attrs,
                "stored_location": stored_text(attrs, "Location"),
                "stored_units": stored_text(attrs, "Units"),
                "axes": tuple(
                    ("raw_row", "raw_column")[axis] if axis < 2 else f"raw_axis_{axis}"
                    for axis in range(len(shape))
                ),
                "time_axis": {
                    "path": "/" + time_path,
                    "rows": time_rows,
                    "matches_rows": bool(
                        time_rows is not None and len(shape) >= 1
                        and shape[0] == time_rows
                    ),
                },
                "geometry_counts": counts,
                "typed_status": typed_status,
                "typed_domain": typed_domain,
                "refusal_reason": refusal_reason,
                "physical_domain": "unqualified",
                "units_interpretation": "unqualified",
                "values": values,
            }
        stat_after = source_path.stat()
        if (stat_after.st_size, stat_after.st_mtime_ns) != (
            stat_before.st_size, stat_before.st_mtime_ns
        ):
            raise RuntimeError("HDF result source changed while it was being inspected")
        return result

    @staticmethod
    def _get_mesh_result_view(
        hdf_path: HdfInput,
        mesh_name: str,
        var: str,
        *,
        truncate: bool,
        time_selection: Selection,
        spatial_selection: Selection,
        include_ghost_cells: bool = False,
    ) -> Tuple[HdfResultView, Optional[int]]:
        """Create a fingerprinted lazy view without reading result values.

        Returns the view and the mesh's physical cell count (``None`` for
        face variables or when the HDF does not record ``Cell Count``).
        """
        source_path = Path(hdf_path).resolve()
        stat_before = source_path.stat()
        dataset_path = HdfResultsMesh._get_mesh_timeseries_output_path(
            mesh_name,
            var,
        )
        time_path = (
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series/Time"
        )
        with h5py.File(source_path, "r") as hdf_file:
            if dataset_path not in hdf_file:
                raise ValueError(f"Path {dataset_path} not found in HDF file")
            if time_path not in hdf_file:
                raise ValueError(f"Path {time_path} not found in HDF file")
            dataset = hdf_file[dataset_path]
            id_dim = HdfResultsMesh._mesh_series_id_dim(hdf_file, mesh_name, dataset)
            units = HdfResultsMesh._decode_hdf_attr(
                read_attr(dataset, "Units", "")
            )
            shape = tuple(int(value) for value in dataset.shape)
            dtype = dataset.dtype.str
            cell_count = None
            if id_dim == "cell_id" and len(shape) == 2:
                cell_count = HdfResultsMesh._physical_cell_count(
                    HdfResultsMesh._physical_cell_counts(hdf_file),
                    mesh_name,
                    include_ghost_cells,
                )
                if not include_ghost_cells and cell_count is not None:
                    spatial_selection = HdfResultsMesh._physical_spatial_selection(
                        spatial_selection, cell_count
                    )

        stat = source_path.stat()
        if (
            stat.st_size != stat_before.st_size
            or stat.st_mtime_ns != stat_before.st_mtime_ns
        ):
            raise RuntimeError(
                "HDF result source changed while the lazy view was being created"
            )
        view = HdfResultView(
            source_path=source_path,
            dataset_path=dataset_path,
            time_path=time_path,
            mesh_name=mesh_name,
            variable=var,
            units=units,
            id_dim=id_dim,
            source_shape=shape,
            source_dtype=dtype,
            source_size=stat.st_size,
            source_mtime_ns=stat.st_mtime_ns,
            truncate=truncate,
        )
        return view.select(
            time=time_selection,
            spatial=spatial_selection,
        ), cell_count

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_timeseries_availability(
        hdf_path: HdfInput,
        mesh_name: Optional[str] = None,
    ) -> pd.DataFrame:
        """Report whether each Base Output mesh dataset is readable as a series.

        Reads metadata only (no result values). Each dataset directly under
        ``Base Output/Unsteady Time Series/2D Flow Areas/<mesh>`` is qualified
        by the same rule as :meth:`get_mesh_timeseries`, so ``status`` predicts
        whether an eager, view or streamed read of that variable succeeds.
        Subgroups (for example ``Boundary Conditions``) are not series and are
        omitted.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            mesh_name: Optional 2D flow area name; all meshes when omitted.

        Returns:
            pd.DataFrame: One row per dataset with columns ``mesh_name``,
            ``variable``, ``dataset_path``, ``shape``, ``rows``, ``time_rows``
            (None when the Time axis is missing or malformed),
            ``stored_bytes``, ``id_dim`` (``cell_id``, ``face_id``, ``time``
            or None), ``status`` and ``reason``. ``status`` is:

            - ``"available"``: readable; ``id_dim`` gives the domain.
            - ``"unwritten_placeholder"``: rows differ from the clock and the
                producer stored no data (``stored_bytes == 0``). The values are
                only HDF5 fill values, so the series is unavailable. It is not
                a constant field and is never broadcast over the clock.
            - ``"row_count_mismatch"``: stored data whose rows differ from
                the clock.
            - ``"unqualified"``: any other refusal (invalid Location, unknown
                legacy name, non-numeric data, malformed Time or geometry);
                ``reason`` holds the reader's message.
            - ``"native_refused"``: only with ``RAS_COMMANDER_FAST_HDF=native``;
                the native engine refused the series, so a native read raises
                :class:`~ras_commander.fast_hdf.FastHdfError` (reported here,
                never raised).

            ``stored_bytes`` is reported for every dataset. A dataset whose
            rows match the clock but that stores no data still reads as fill
            values; check ``stored_bytes`` when that distinction matters.

        Raises:
            ValueError: If ``mesh_name`` has no Base Output time-series group.
        """
        columns = [
            "mesh_name", "variable", "dataset_path", "shape", "rows",
            "time_rows", "stored_bytes", "id_dim", "status", "reason",
        ]
        group_root = HdfResultsMesh._get_mesh_timeseries_output_path("", "").rstrip("/")
        records = []
        with h5py.File(Path(hdf_path), "r") as hdf_file:
            root = hdf_file.get(group_root)
            meshes = [
                name for name, item in (root.items() if isinstance(root, h5py.Group) else [])
                if isinstance(item, h5py.Group)
            ]
            if mesh_name is not None:
                if mesh_name not in meshes:
                    raise ValueError(
                        f"Mesh '{mesh_name}' has no Base Output time-series group in HDF file"
                    )
                meshes = [mesh_name]
            time = hdf_file.get(_BASE_OUTPUT_TIME_PATH)
            time_rows = (
                len(time)
                if isinstance(time, h5py.Dataset) and time.ndim == 1
                and time.dtype.kind in "iuf"
                else None
            )
            for mesh in meshes:
                for variable, dataset in root[mesh].items():
                    if not isinstance(dataset, h5py.Dataset):
                        continue
                    record = {
                        "mesh_name": mesh,
                        "variable": variable,
                        "dataset_path": dataset.name,
                        "shape": tuple(int(n) for n in dataset.shape),
                        "rows": int(dataset.shape[0]) if dataset.ndim else None,
                        "time_rows": time_rows,
                        "stored_bytes": int(dataset.id.get_storage_size()),
                        "id_dim": None,
                        "status": "available",
                        "reason": None,
                    }
                    try:
                        record["id_dim"] = HdfResultsMesh._mesh_series_id_dim(
                            hdf_file, mesh, dataset
                        )
                    except MeshSeriesAvailabilityError as exc:
                        record["status"] = exc.disposition
                        record["reason"] = str(exc)
                    except ValueError as exc:
                        record["status"] = "unqualified"
                        record["reason"] = str(exc)
                    except FastHdfError as exc:
                        # Native mode: the engine refused this series, so a native read
                        # raises; reported, never raised, by this metadata report.
                        record["status"] = "native_refused"
                        record["reason"] = str(exc)
                    records.append(record)
        report = pd.DataFrame.from_records(records, columns=columns)
        # pandas 3 infers a str dtype for these text columns and turns None into
        # NaN; keep object dtype with None, as pandas 2 returns.
        for column in ("id_dim", "reason"):
            report[column] = pd.Series(
                [record[column] for record in records], index=report.index, dtype=object
            )
        return report

    @staticmethod
    def _truncate_profile_line_flow_dataframe(
        flow_df: pd.DataFrame,
        truncate: bool,
    ) -> pd.DataFrame:
        """Trim leading/trailing zero or NaN flow rows while preserving attrs."""
        if not truncate or flow_df.empty or "flow" not in flow_df.columns:
            return flow_df

        flow = pd.to_numeric(flow_df["flow"], errors="coerce").to_numpy(dtype=float)
        nonzero = np.flatnonzero(np.isfinite(flow) & (flow != 0.0))
        if len(nonzero) == 0:
            trimmed = flow_df.iloc[:0].copy()
        else:
            start, end = int(nonzero[0]), int(nonzero[-1]) + 1
            trimmed = flow_df.iloc[start:end].reset_index(drop=True)
        trimmed.attrs.update(flow_df.attrs)
        return trimmed

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_profile_line_flow_timeseries(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str] = None,
        profile_lines_path: Optional[Union[str, Path]] = None,
        direction: str = "absolute",
        truncate: bool = False,
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """
        Return a flow time series across a RAS Mapper profile/reference line.

        Recorded computed reference-line Flow is read first through
        ``HdfResultsXsec.get_ref_lines_timeseries()``, without pythonnet or
        face-output requirements. Observed Event Conditions data is not used.
        Otherwise native reference-line faces and ad-hoc profile lines are read through
        ``RASResults.ReadUnsteadyTimeSeries()`` after selecting ad-hoc faces
        with ``MeshFV2D.PerimeterFacesAlongPolyline()``.

        Args:
            hdf_path: Completed plan HDF, with the matching geometry available.
            line_name: Exact reference-line or profile-layer feature name.
            mesh_name: Optional 2D flow area selector.
            profile_lines_path: Optional external profile-line layer. Coordinates
                must match the model CRS; project metadata can resolve this path.
            direction: ``"absolute"`` takes the absolute value of a recorded
                reference hydrograph, but sums absolute face flows in a fallback
                branch. ``"signed"`` preserves the recorded hydrograph sign,
                or sums native face-normal signs without line-orientation
                correction in a fallback. These are not interchangeable fluxes.
            truncate: Trim leading and trailing zero-flow samples when true.
            ras_object (RasPrj, optional): Optional initialized project context.

        Returns:
            DataFrame with ``time``, ``flow``, ``line_name``, ``mesh_name``,
            ``direction``, ``face_count`` and ``selection_source``. Attributes
            include units, variable and face IDs. Preserve this provenance:
            ``reference_line_recorded_flow`` identifies the computed HDF
            reference matrix, with its dataset path and reference ID in attrs;
            face-selection routes identify
            aggregation of stored face output, not a new solver calculation.
            Missing units are not inferred.

        Notes:
            Face fallbacks require pythonnet and compatible RasMapperLib. For an
            offline approximation use ``get_profile_line_flow_timeseries_legacy``.
            To read recorded reference matrices directly without native mapping,
            use ``HdfResultsXsec.get_ref_lines_timeseries``. Reading an HDF cannot
            create reference output that was not recorded by the model run.
        """
        direction = HdfResultsMesh._normalize_profile_line_direction(direction)
        refline_flow = HdfResultsMesh._try_read_ref_line_flow_rasmapper(
            hdf_path=hdf_path,
            line_name=line_name,
            mesh_name=mesh_name,
            direction=direction,
        )
        if refline_flow is not None:
            return HdfResultsMesh._truncate_profile_line_flow_dataframe(
                refline_flow,
                truncate,
            )

        native_faces = HdfResultsMesh._get_native_profile_line_faces(
            hdf_path=hdf_path,
            line_name=line_name,
            mesh_name=mesh_name,
            ras_object=ras_object,
        )
        if not native_faces.empty:
            resolved_mesh_name = HdfResultsMesh._resolve_single_mesh_name(
                native_faces,
                mesh_name,
                line_name,
            )
            selected_faces = native_faces[native_faces["mesh_name"] == resolved_mesh_name]
            flow_df = HdfResultsMesh._read_rasmapper_face_flow_timeseries(
                hdf_path=hdf_path,
                line_name=line_name,
                mesh_name=resolved_mesh_name,
                face_ids=HdfResultsMesh._unique_int_values(selected_faces["face_id"]),
                direction=direction,
                selection_source="reference_line_internal_faces",
            )
            return HdfResultsMesh._truncate_profile_line_flow_dataframe(
                flow_df,
                truncate,
            )

        resolved_profile_lines_path = HdfResultsMesh._resolve_profile_lines_path(
            profile_lines_path=profile_lines_path,
            ras_object=ras_object,
        )
        if resolved_profile_lines_path is None:
            raise ValueError(
                f"Profile/reference line '{line_name}' was not found in native HDF "
                "reference lines, and no RAS Mapper profile-lines feature path could "
                "be resolved. Pass profile_lines_path or initialize a ras_object with "
                "rasmap_df."
            )

        reference_hdf_path = HdfResultsMesh._resolve_reference_line_hdf_path(
            hdf_path,
            ras_object=ras_object,
        )
        profile_line = HdfResultsMesh._read_profile_line_geometry(
            profile_lines_path=resolved_profile_lines_path,
            line_name=line_name,
        )
        selected_faces = HdfResultsMesh._get_rasmapper_perimeter_faces(
            geometry_hdf_path=reference_hdf_path,
            profile_line=profile_line,
            mesh_name=mesh_name,
            line_name=line_name,
        )
        resolved_mesh_name = HdfResultsMesh._resolve_single_mesh_name(
            selected_faces,
            mesh_name,
            line_name,
        )
        selected_faces = selected_faces[selected_faces["mesh_name"] == resolved_mesh_name]
        flow_df = HdfResultsMesh._read_rasmapper_face_flow_timeseries(
            hdf_path=hdf_path,
            line_name=line_name,
            mesh_name=resolved_mesh_name,
            face_ids=HdfResultsMesh._unique_int_values(selected_faces["face_id"]),
            direction=direction,
            selection_source="rasmapper_perimeter_faces",
        )
        return HdfResultsMesh._truncate_profile_line_flow_dataframe(
            flow_df,
            truncate,
        )

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_profile_line_flow_timeseries_legacy(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str] = None,
        profile_lines_path: Optional[Union[str, Path]] = None,
        direction: str = "absolute",
        truncate: bool = False,
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """
        Return a legacy pure-Python profile/reference-line flow time series.

        This method predates the pythonnet/RasMapperLib profile API. It selects
        native reference-line internal faces when available, otherwise reads a
        RAS Mapper Profile Lines feature file and uses
        ``HdfMesh.get_faces_along_profile_line()`` plus direct HDF ``Face Flow``
        time series. Keep using it for offline analysis without a HEC-RAS
        install or to reproduce pre-CLB-852 results; it is retained for
        backward compatibility.

        Parameters
        ----------
        hdf_path : Path
            Plan HDF path, plan number, or other input accepted by
            ``@standardize_input(file_type='plan_hdf')``.
        line_name : str
            Profile/reference line name to extract.
        mesh_name : Optional[str], optional
            2D flow area name. Required when the line resolves to more than one
            mesh area.
        profile_lines_path : Optional[Union[str, Path]], optional
            Explicit RAS Mapper Profile Lines feature path. If omitted, the
            method attempts to use ``ras_object.rasmap_df.profile_lines_path``.
        direction : str, default "absolute"
            ``"absolute"`` sums absolute face flows to avoid face-normal sign
            cancellation. ``"signed"`` preserves native HEC-RAS face-flow signs;
            orientation is controlled by the underlying face normals.
        truncate : bool, default False
            Passed to ``get_mesh_timeseries()``.
        ras_object : Optional[Any], optional
            RAS project object used for plan-number and rasmap path resolution.

        Returns
        -------
        pd.DataFrame
            Columns: ``time``, ``flow``, ``line_name``, ``mesh_name``,
            ``direction``, ``face_count``, and ``selection_source``.
        """
        direction = HdfResultsMesh._normalize_profile_line_direction(direction)
        selected_faces, resolved_mesh_name, selection_source = (
            HdfResultsMesh._resolve_profile_line_faces(
                hdf_path=hdf_path,
                line_name=line_name,
                mesh_name=mesh_name,
                profile_lines_path=profile_lines_path,
                ras_object=ras_object,
            )
        )

        face_ids = HdfResultsMesh._unique_int_values(selected_faces['face_id'])
        if not face_ids:
            raise ValueError(f"No valid face IDs resolved for profile line '{line_name}'.")

        face_flow = HdfResultsMesh.get_mesh_timeseries(
            hdf_path,
            resolved_mesh_name,
            "Face Flow",
            truncate=truncate,
        )
        if "face_id" not in face_flow.coords:
            raise ValueError(
                f"Face Flow output for mesh '{resolved_mesh_name}' does not include face_id coordinates."
            )

        available_face_ids = {
            int(face_id) for face_id in face_flow.coords["face_id"].values.tolist()
        }
        missing_face_ids = [
            face_id for face_id in face_ids if face_id not in available_face_ids
        ]
        if missing_face_ids:
            preview = missing_face_ids[:10]
            more = "" if len(missing_face_ids) <= len(preview) else (
                f" and {len(missing_face_ids) - len(preview)} more"
            )
            raise ValueError(
                f"Face Flow output for mesh '{resolved_mesh_name}' is missing selected "
                f"face IDs: {preview}{more}"
            )

        selected_flow = face_flow.sel(face_id=face_ids)
        values = np.asarray(selected_flow.values, dtype=float)
        if values.ndim == 1:
            values = values.reshape((-1, 1))

        if direction == "absolute":
            flow = np.abs(values).sum(axis=1)
        else:
            flow = values.sum(axis=1)

        result = pd.DataFrame({
            "time": pd.to_datetime(face_flow.coords["time"].values),
            "flow": flow,
            "line_name": str(line_name),
            "mesh_name": resolved_mesh_name,
            "direction": direction,
            "face_count": len(face_ids),
            "selection_source": selection_source,
        })
        result.attrs["face_ids"] = face_ids
        result.attrs["units"] = face_flow.attrs.get("units", "")
        result.attrs["variable"] = "Face Flow"
        return result

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_profile_line_peak_flow(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str] = None,
        profile_lines_path: Optional[Union[str, Path]] = None,
        direction: str = "absolute",
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """
        Return peak flow across a RAS Mapper profile/reference line.

        For ``direction="absolute"``, the peak is the maximum of the selected
        extraction route's absolute-flow series: absolute recorded reference
        hydrograph flow or a sum of absolute face flows. Preserve ``selection_source`` to
        distinguish these quantities. For ``direction="signed"``, the peak timestep is selected by
        maximum signed-flow magnitude and the returned ``peak_flow`` preserves
        the native sign at that timestep. A peak from saved output times need
        not equal a peak over every computational timestep.
        """
        flow_df = HdfResultsMesh.get_profile_line_flow_timeseries(
            hdf_path=hdf_path,
            line_name=line_name,
            mesh_name=mesh_name,
            profile_lines_path=profile_lines_path,
            direction=direction,
            truncate=False,
            ras_object=ras_object,
        )
        if flow_df.empty:
            return pd.DataFrame(
                columns=[
                    "line_name",
                    "mesh_name",
                    "peak_time",
                    "peak_flow",
                    "direction",
                    "face_count",
                    "selection_source",
                ]
            )

        peak_index = flow_df["flow"].abs().idxmax()
        peak_row = flow_df.loc[peak_index]
        return pd.DataFrame([{
            "line_name": peak_row["line_name"],
            "mesh_name": peak_row["mesh_name"],
            "peak_time": peak_row["time"],
            "peak_flow": peak_row["flow"],
            "direction": peak_row["direction"],
            "face_count": peak_row["face_count"],
            "selection_source": peak_row["selection_source"],
        }])

    @staticmethod
    def _normalize_profile_line_direction(direction: str) -> str:
        normalized = str(direction).strip().lower()
        if normalized not in {"absolute", "signed"}:
            raise ValueError("direction must be either 'absolute' or 'signed'")
        return normalized

    @staticmethod
    def _resolve_profile_line_faces(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str],
        profile_lines_path: Optional[Union[str, Path]],
        ras_object: Optional[Any],
    ) -> Tuple[pd.DataFrame, str, str]:
        native_faces = HdfResultsMesh._get_native_profile_line_faces(
            hdf_path=hdf_path,
            line_name=line_name,
            mesh_name=mesh_name,
            ras_object=ras_object,
        )
        if not native_faces.empty:
            resolved_mesh_name = HdfResultsMesh._resolve_single_mesh_name(
                native_faces,
                mesh_name,
                line_name,
            )
            return native_faces, resolved_mesh_name, "reference_line_internal_faces"

        resolved_profile_lines_path = HdfResultsMesh._resolve_profile_lines_path(
            profile_lines_path=profile_lines_path,
            ras_object=ras_object,
        )
        if resolved_profile_lines_path is None:
            raise ValueError(
                f"Profile/reference line '{line_name}' was not found in native HDF "
                "reference-line internal faces, and no RAS Mapper profile-lines "
                "feature path could be resolved. Pass profile_lines_path or initialize "
                "a ras_object with rasmap_df."
            )

        cell_faces = HdfMesh.get_mesh_cell_faces(hdf_path)
        if cell_faces is None or cell_faces.empty:
            raise ValueError(f"No mesh cell faces found in HDF file: {hdf_path}")

        profile_line = HdfResultsMesh._read_profile_line_geometry(
            profile_lines_path=resolved_profile_lines_path,
            line_name=line_name,
            target_crs=getattr(cell_faces, "crs", None),
        )
        selected_faces = HdfMesh.get_faces_along_profile_line(
            profile_line=profile_line,
            cell_faces_gdf=cell_faces,
            mesh_name=mesh_name,
        )
        if selected_faces is None or selected_faces.empty:
            raise ValueError(
                f"No mesh faces found along profile line '{line_name}'. "
                "Check that the line crosses the target mesh and that the HDF "
                "and feature file use compatible coordinates."
            )

        resolved_mesh_name = HdfResultsMesh._resolve_single_mesh_name(
            selected_faces,
            mesh_name,
            line_name,
        )
        selected_faces = selected_faces[selected_faces["mesh_name"] == resolved_mesh_name]
        return selected_faces, resolved_mesh_name, "profile_lines_geometry"

    @staticmethod
    def _try_read_ref_line_flow_rasmapper(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str],
        direction: str,
    ) -> Optional[pd.DataFrame]:
        """Read recorded computed Flow; the historical private name is retained.

        ObservedDataLayer.TryReadRefLineFlow reads observed Event Conditions,
        so it must never supply the computed-flow API. Missing computed output
        permits a face fallback; malformed output for the selected recorded
        identity does not. Unrelated recorded output does not select a route.
        """
        from .HdfResultsXsec import HdfResultsXsec

        group_path = (
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series/Reference Lines"
        )
        flow_path = f"{group_path}/Flow"
        with h5py.File(hdf_path, "r") as hdf_file:
            if group_path not in hdf_file:
                return None
            group = hdf_file[group_path]
            if not isinstance(group, h5py.Group):
                raise ValueError(f"Malformed reference-line group: {group_path}")
            if "Flow" not in group:
                return None
            names = group.get("Name")
            if (
                not isinstance(names, h5py.Dataset)
                or names.ndim != 1
                or h5py.check_string_dtype(names.dtype) is None
            ):
                raise ValueError(f"Malformed reference-line Name dataset: {group_path}/Name")
            identities = [HdfResultsXsec._decode_reference_name_mesh(value) for value in read_typed(names, slice(None))]
            positions = [
                index for index, (name, mesh) in enumerate(identities)
                if name == str(line_name) and (mesh_name is None or mesh == str(mesh_name))
            ]
            if not positions:
                return None
            if len(positions) != 1:
                raise ValueError(
                    f"Ambiguous recorded reference-line Flow for '{line_name}' "
                    f"(mesh_name={mesh_name!r}); select a unique name and mesh."
                )
            position = positions[0]
            flow_dataset = group["Flow"]
            if (
                not isinstance(flow_dataset, h5py.Dataset)
                or flow_dataset.ndim != 2
                or flow_dataset.dtype.kind not in "iuf"
                or flow_dataset.shape[1] != len(names)
            ):
                raise ValueError(f"Malformed recorded reference-line Flow matrix: {flow_path}")
            # The general reference reader skips incompatible matrices. Here a
            # present Flow must fail explicitly rather than change the product.
            times = pd.DatetimeIndex(HdfBase.get_unsteady_timestamps(hdf_file))
            if (
                flow_dataset.shape[0] != len(times)
                or times.hasnans
                or not times.is_monotonic_increasing
            ):
                raise ValueError(f"Recorded reference-line Flow timestamps do not match: {flow_path}")
            units_attr = read_attr(flow_dataset, "Units", "")
            units_array = np.asarray(units_attr)
            if units_array.size != 1 or not isinstance(
                units_array.reshape(-1)[0], (str, bytes, np.str_, np.bytes_)
            ):
                raise ValueError(f"Malformed recorded reference-line Flow Units: {flow_path}")

        reference_ds = HdfResultsXsec.get_ref_lines_timeseries(hdf_path, variables="Flow")
        if "Flow" not in reference_ds:
            raise ValueError(f"Recorded reference-line Flow could not be read: {flow_path}")
        hydrograph = reference_ds["Flow"].isel(refln_id=position)
        values = hydrograph.values.copy()
        if direction == "absolute":
            values = np.abs(values)

        result = pd.DataFrame({
            "time": pd.to_datetime(hydrograph["time"].values),
            "flow": values,
            "line_name": str(reference_ds["refln_name"].values[position]),
            "mesh_name": str(reference_ds["mesh_name"].values[position]),
            "direction": direction,
            "face_count": 0,
            "selection_source": "reference_line_recorded_flow",
        })
        result.attrs["face_ids"] = []
        result.attrs["units"] = hydrograph.attrs.get("units", "")
        result.attrs["variable"] = "Reference Line Flow"
        result.attrs["hdf_path"] = flow_path
        result.attrs["refln_id"] = int(reference_ds["refln_id"].values[position])
        return result

    @staticmethod
    def _get_rasmapper_perimeter_faces(
        geometry_hdf_path: Path,
        profile_line: Any,
        mesh_name: Optional[str],
        line_name: str,
    ) -> pd.DataFrame:
        """Select profile-line faces with MeshFV2D.PerimeterFacesAlongPolyline."""
        try:
            from ..dotnet.clr_bootstrap import load_clr

            load_clr()
            from RasMapperLib import MeshFV2D, PointMs, Polyline  # type: ignore
        except Exception as exc:
            raise RuntimeError(
                "pythonnet/RasMapperLib is required for canonical profile-line "
                "flow time-series extraction. Use "
                "get_profile_line_flow_timeseries_legacy() for offline analysis."
            ) from exc

        geometry_hdf_path = Path(geometry_hdf_path)
        mesh_names = [str(mesh_name)] if mesh_name is not None else (
            HdfMesh.get_mesh_area_names(geometry_hdf_path) or []
        )
        if not mesh_names:
            raise ValueError(
                f"No 2D flow-area meshes were found in {geometry_hdf_path}"
            )

        coords = list(profile_line.coords)
        points = PointMs(len(coords))
        for coord in coords:
            points.Add(float(coord[0]), float(coord[1]))
        polyline = Polyline(points)

        rows: List[Dict[str, Any]] = []
        for candidate_mesh in mesh_names:
            try:
                mesh = MeshFV2D(str(geometry_hdf_path), candidate_mesh, None)
                computed = mesh.PerimeterFacesAlongPolyline(polyline, None)
            except Exception as exc:
                logger.debug(
                    "RasMapperLib perimeter-face selection failed for mesh %s: %s",
                    candidate_mesh,
                    exc,
                )
                continue

            face_ranges = computed[0] if isinstance(computed, tuple) else computed
            for face_range in face_ranges:
                rows.append({
                    "mesh_name": str(candidate_mesh),
                    "face_id": int(face_range.Face),
                    "fp_start_idx": int(face_range.FPStartIdx),
                    "fp_end_idx": int(face_range.FPEndIdx),
                    "station_start": float(face_range.StationStart),
                    "station_end": float(face_range.StationEnd),
                })

        if not rows:
            raise ValueError(
                f"No RAS Mapper perimeter faces found along profile line '{line_name}'. "
                "Check that the line crosses the target mesh and that the HDF and "
                "feature file use compatible coordinates."
            )

        selected = pd.DataFrame(rows)
        selected = selected.drop_duplicates(["mesh_name", "face_id"], keep="first")
        return selected.sort_values(
            ["mesh_name", "station_start", "station_end", "face_id"],
            na_position="last",
        ).reset_index(drop=True)

    @staticmethod
    def _read_rasmapper_face_flow_timeseries(
        hdf_path: Path,
        line_name: str,
        mesh_name: str,
        face_ids: List[int],
        direction: str,
        selection_source: str,
    ) -> pd.DataFrame:
        """Read selected Face Flow columns through RasMapperLib's HDF reader."""
        if not face_ids:
            raise ValueError(f"No valid face IDs resolved for profile line '{line_name}'.")

        try:
            from ..dotnet.clr_bootstrap import load_clr

            load_clr()
            from RasMapperLib import RASResults  # type: ignore
            from System import Int32  # type: ignore
            from System.Collections.Generic import List as DotNetList  # type: ignore
        except Exception as exc:
            raise RuntimeError(
                "pythonnet/RasMapperLib is required for canonical profile-line "
                "flow time-series extraction. Use "
                "get_profile_line_flow_timeseries_legacy() for offline analysis."
            ) from exc

        dataset_path = HdfResultsMesh._get_mesh_timeseries_output_path(
            mesh_name,
            "Face Flow",
        )
        results = RASResults(str(Path(hdf_path)))
        if not bool(results.LoadedSuccessfully):
            raise RuntimeError(f"RASResults could not load {hdf_path}")
        if not bool(results.CheckDatasetExists(dataset_path)):
            raise ValueError(f"Dataset not found in plan HDF: {dataset_path}")

        columns = DotNetList[Int32]()
        for face_id in face_ids:
            columns.Add(int(face_id))
        raw_values = results.ReadUnsteadyTimeSeries(dataset_path, columns, None)
        n_times = int(raw_values.GetLength(0))
        n_faces = int(raw_values.GetLength(1))
        values = np.empty((n_times, n_faces), dtype=float)
        for time_idx in range(n_times):
            for face_pos in range(n_faces):
                values[time_idx, face_pos] = float(raw_values[time_idx, face_pos])

        if direction == "absolute":
            flow = np.abs(values).sum(axis=1)
        else:
            flow = values.sum(axis=1)

        times = HdfResultsMesh._profile_times_from_hdf(hdf_path, results)[:n_times]
        units = ""
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                if dataset_path in hdf_file:
                    units = HdfResultsMesh._decode_hdf_attr(
                        read_attr(hdf_file[dataset_path], "Units", "")
                    )
        except Exception as exc:
            reraise_required(exc)
            units = ""

        result = pd.DataFrame({
            "time": pd.to_datetime(times),
            "flow": flow,
            "line_name": str(line_name),
            "mesh_name": str(mesh_name),
            "direction": direction,
            "face_count": len(face_ids),
            "selection_source": selection_source,
        })
        result.attrs["face_ids"] = face_ids
        result.attrs["units"] = units
        result.attrs["variable"] = "Face Flow"
        return result

    @staticmethod
    def _profile_times_from_hdf(hdf_path: Path, results: Optional[Any] = None) -> List[pd.Timestamp]:
        """Return unsteady profile timestamps using ras-commander's HDF time helpers."""
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                start_time = HdfBase.get_simulation_start_time(hdf_file)
                time_path = (
                    "Results/Unsteady/Output/Output Blocks/Base Output/"
                    "Unsteady Time Series/Time"
                )
                if time_path in hdf_file:
                    return list(pd.to_datetime(
                        HdfUtils.convert_timesteps_to_datetimes(
                            np.asarray(read_typed(hdf_file[time_path], slice(None))),
                            start_time,
                        )
                    ))
        except Exception as exc:
            reraise_required(exc)

        if results is not None:
            try:
                return [pd.Timestamp(str(value)) for value in results.ProfileDateTimes]
            except Exception:
                pass
            try:
                return [
                    pd.Timestamp(str(results.ProfileName(idx)))
                    for idx in range(int(results.ProfileCount))
                ]
            except Exception:
                pass
        return []

    @staticmethod
    def _get_native_profile_line_faces(
        hdf_path: Path,
        line_name: str,
        mesh_name: Optional[str],
        ras_object: Optional[Any],
    ) -> pd.DataFrame:
        reference_hdf_path = HdfResultsMesh._resolve_reference_line_hdf_path(
            hdf_path,
            ras_object=ras_object,
        )
        reference_faces = HdfMesh.get_reference_line_internal_faces(
            reference_hdf_path,
            mesh_name=mesh_name,
        )
        if reference_faces.empty or "profile_name" not in reference_faces.columns:
            return reference_faces.iloc[0:0].copy()

        target_name = str(line_name).strip()
        profile_names = reference_faces["profile_name"].fillna("").astype(str).str.strip()
        selected = reference_faces.loc[profile_names == target_name].copy()
        if selected.empty:
            selected = reference_faces.loc[
                profile_names.str.lower() == target_name.lower()
            ].copy()

        if selected.empty:
            return selected

        selected["face_id"] = pd.to_numeric(selected["face_id"], errors="coerce")
        selected = selected.dropna(subset=["face_id"]).copy()
        selected["face_id"] = selected["face_id"].astype(int)
        if "station_start" in selected.columns:
            selected = selected.sort_values(
                ["mesh_name", "station_start", "station_end", "face_id"],
                na_position="last",
            )
        return selected.reset_index(drop=True)

    @staticmethod
    def _resolve_reference_line_hdf_path(
        hdf_path: Path,
        ras_object: Optional[Any],
    ) -> Path:
        hdf_path = Path(hdf_path)
        reference_faces_path = "Geometry/Reference Lines/Internal Faces"
        if HdfResultsMesh._hdf_contains_path(hdf_path, reference_faces_path):
            return hdf_path

        geom_hdf_path = (
            HdfResultsMesh._geometry_hdf_from_ras_object(hdf_path, ras_object)
            or HdfResultsMesh._geometry_hdf_from_plan_hdf_path(hdf_path)
        )
        if geom_hdf_path is not None and geom_hdf_path.exists():
            return geom_hdf_path
        return hdf_path

    @staticmethod
    def _hdf_contains_path(hdf_path: Path, hdf_internal_path: str) -> bool:
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                return hdf_internal_path in hdf_file
        except Exception:
            return False

    @staticmethod
    def _geometry_hdf_from_ras_object(
        hdf_path: Path,
        ras_object: Optional[Any],
    ) -> Optional[Path]:
        if ras_object is None:
            return None

        plan_df = getattr(ras_object, "plan_df", None)
        if plan_df is None or plan_df.empty:
            return None

        target = HdfResultsMesh._normalized_path_string(hdf_path)
        for _, row in plan_df.iterrows():
            result_paths = []
            for column in ("HDF_Results_Path", "hdf_path", "results_path"):
                if column in row and pd.notna(row[column]):
                    result_paths.append(row[column])

            if not any(
                HdfResultsMesh._normalized_path_string(path_value) == target
                for path_value in result_paths
            ):
                continue

            plan_number = row.get("plan_number")
            if pd.notna(plan_number) and hasattr(ras_object, "get_hdf_paths"):
                try:
                    paths = ras_object.get_hdf_paths(str(plan_number))
                    geom_hdf_path = paths.get("geometry")
                    if geom_hdf_path is not None and Path(geom_hdf_path).exists():
                        return Path(geom_hdf_path)
                except Exception:
                    pass

            geom_path = row.get("Geom Path")
            if pd.notna(geom_path):
                geom_hdf_path = Path(str(geom_path) + ".hdf")
                if geom_hdf_path.exists():
                    return geom_hdf_path

        return None

    @staticmethod
    def _geometry_hdf_from_plan_hdf_path(hdf_path: Path) -> Optional[Path]:
        if hdf_path.suffix.lower() != ".hdf":
            return None

        plan_path = Path(str(hdf_path)[:-4])
        if not plan_path.exists():
            return None

        geom_file = None
        try:
            with open(plan_path, "r", encoding="utf-8", errors="ignore") as plan_file:
                for line in plan_file:
                    if line.startswith("Geom File="):
                        geom_file = line.split("=", 1)[1].strip()
                        break
        except Exception:
            return None

        if not geom_file:
            return None

        plan_name = plan_path.name
        if "." not in plan_name:
            return None
        project_name = plan_name.rsplit(".", 1)[0]
        geom_hdf_path = hdf_path.parent / f"{project_name}.{geom_file}.hdf"
        return geom_hdf_path if geom_hdf_path.exists() else None

    @staticmethod
    def _normalized_path_string(path_value) -> str:
        try:
            return str(Path(str(path_value)).resolve()).lower()
        except Exception:
            return str(path_value).lower()

    @staticmethod
    def _resolve_single_mesh_name(
        selected_faces: pd.DataFrame,
        mesh_name: Optional[str],
        line_name: str,
    ) -> str:
        if mesh_name is not None:
            return str(mesh_name)

        mesh_names = [
            str(value)
            for value in selected_faces.get("mesh_name", pd.Series(dtype=object)).dropna().unique()
        ]
        if len(mesh_names) == 1:
            return mesh_names[0]
        if not mesh_names:
            raise ValueError(
                f"Profile line '{line_name}' did not resolve a mesh name. "
                "Specify mesh_name explicitly."
            )
        raise ValueError(
            f"Profile line '{line_name}' intersects multiple mesh areas: {mesh_names}. "
            "Specify mesh_name explicitly."
        )

    @staticmethod
    def _resolve_profile_lines_path(
        profile_lines_path: Optional[Union[str, Path]],
        ras_object: Optional[Any],
    ) -> Optional[Path]:
        candidate_paths = []
        ras_obj = ras_object
        if profile_lines_path is not None:
            candidate_paths.append(profile_lines_path)
        else:
            if ras_obj is None:
                try:
                    from ..RasPrj import ras as ras_obj
                except Exception:
                    ras_obj = None

            rasmap_df = getattr(ras_obj, "rasmap_df", None)
            if rasmap_dataframe_is_usable(rasmap_df) and "profile_lines_path" in rasmap_df.columns:
                for value in rasmap_df["profile_lines_path"].tolist():
                    if isinstance(value, (list, tuple, set)):
                        candidate_paths.extend(value)
                    elif pd.notna(value):
                        candidate_paths.append(value)

        project_folder = getattr(ras_obj, "project_folder", None)
        for candidate in candidate_paths:
            if candidate is None or (not isinstance(candidate, (list, tuple, set)) and pd.isna(candidate)):
                continue
            path = Path(candidate)
            if not path.is_absolute() and project_folder is not None:
                path = Path(project_folder) / path

            resolved = HdfResultsMesh._resolve_profile_lines_file(path)
            if resolved is not None:
                return resolved
        return None

    @staticmethod
    def _resolve_profile_lines_file(path: Path) -> Optional[Path]:
        if path.is_file():
            return path
        if path.is_dir():
            for pattern in ("*.shp", "*.geojson", "*.json", "*.gpkg"):
                matches = sorted(path.glob(pattern))
                if matches:
                    return matches[0]
        return None

    @staticmethod
    def _read_profile_line_geometry(
        profile_lines_path: Path,
        line_name: str,
        target_crs: Optional[Any] = None,
    ):
        from shapely.geometry import LineString
        from shapely.ops import linemerge, unary_union

        profile_lines_gdf = gpd.read_file(profile_lines_path)
        if profile_lines_gdf.empty:
            raise ValueError(f"No profile-line features found in {profile_lines_path}")

        name_column = HdfResultsMesh._profile_line_name_column(profile_lines_gdf)
        target_name = str(line_name).strip()
        names = profile_lines_gdf[name_column].fillna("").astype(str).str.strip()
        selected = profile_lines_gdf.loc[names == target_name].copy()
        if selected.empty:
            selected = profile_lines_gdf.loc[names.str.lower() == target_name.lower()].copy()

        if selected.empty:
            available_names = sorted(names[names != ""].unique().tolist())
            raise ValueError(
                f"Profile line '{line_name}' not found in {profile_lines_path}. "
                f"Available profile lines: {available_names}"
            )

        if (
            target_crs is not None
            and selected.crs is not None
            and selected.crs != target_crs
        ):
            selected = selected.to_crs(target_crs)

        geometries = [geom for geom in selected.geometry if geom is not None and not geom.is_empty]
        if not geometries:
            raise ValueError(f"Profile line '{line_name}' has no valid geometry.")

        if len(geometries) == 1:
            profile_line = geometries[0]
        else:
            merged_geometry = unary_union(geometries)
            if merged_geometry.geom_type in {"LineString", "LinearRing"}:
                profile_line = merged_geometry
            else:
                profile_line = linemerge(merged_geometry)
        if profile_line.geom_type == "MultiLineString":
            profile_line = max(profile_line.geoms, key=lambda geom: geom.length)

        if profile_line.geom_type == "LinearRing":
            profile_line = LineString(profile_line)
        if profile_line.geom_type != "LineString":
            raise ValueError(
                f"Profile line '{line_name}' geometry must be a LineString; "
                f"got {profile_line.geom_type}."
            )
        return profile_line

    @staticmethod
    def _profile_line_name_column(profile_lines_gdf: gpd.GeoDataFrame) -> str:
        for candidate in (
            "Name",
            "name",
            "Profile",
            "ProfileName",
            "profile_name",
            "LineName",
            "line_name",
        ):
            if candidate in profile_lines_gdf.columns:
                return candidate

        non_geometry_columns = [
            column
            for column in profile_lines_gdf.columns
            if column != profile_lines_gdf.geometry.name
        ]
        if len(non_geometry_columns) == 1:
            return non_geometry_columns[0]
        raise ValueError(
            "Could not identify a profile-line name column. Expected one of "
            "Name, name, Profile, ProfileName, profile_name, LineName, or line_name."
        )

    @staticmethod
    def _unique_int_values(values) -> List[int]:
        result = []
        seen = set()
        for value in pd.to_numeric(pd.Series(values), errors="coerce").dropna():
            int_value = int(value)
            if int_value not in seen:
                seen.add(int_value)
                result.append(int_value)
        return result

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_faces_timeseries(
        hdf_path: Path,
        mesh_name: str,
        truncate: bool = True
    ) -> xr.Dataset:
        """
        Get timeseries output for all face-based variables of a specific mesh.

        Discover numeric datasets qualified by authoritative ``Location=Faces``
        or the exact-name legacy face schema when Location is absent, with
        validated time/face counts. Unqualified entries are skipped with diagnostics;
        one-row datasets are never broadcast onto the full Time axis.

        Args:
            hdf_path (Path): Path to the HDF file.
            mesh_name (str): Name of the mesh.
            truncate (bool): Whether to truncate leading/trailing zero-only
                timesteps for each variable. Defaults to True for backward
                compatibility with the previous behavior.

        Returns:
            xr.Dataset: **Multiple variables for ONE mesh**.
                Use Dataset when extracting MULTIPLE variables for a SINGLE mesh area.

                Data variables:
                    Any qualified face-based HDF time-series outputs, normalized to lowercase
                    names such as face_velocity, face_flow,
                    face_water_surface, face_area, and face_mannings_n.
                    Each variable shares common dimensions.

                Dimensions:
                    - time: Timestamps
                    - face_id: Face IDs

                When to use: Combined face analysis for single mesh.
                For single variable, use get_mesh_timeseries() → DataArray.
                For multiple meshes, use get_mesh_cells_timeseries() → Dict[str, Dataset].
        """
        datasets = []

        with h5py.File(hdf_path, 'r') as hdf_file:
            for var, id_dim in HdfResultsMesh._discover_mesh_series(hdf_file, mesh_name).items():
                if id_dim != "face_id":
                    continue
                path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, var)
                if path not in hdf_file:
                    logger.debug(f"Variable '{var}' not found for mesh '{mesh_name}'. Skipping.")
                    continue

                try:
                    da = HdfResultsMesh._get_mesh_timeseries_output(
                        hdf_file,
                        mesh_name,
                        var,
                        truncate=truncate,
                    )
                    # Assign the variable name as the DataArray name
                    da.name = HdfResultsMesh._mesh_data_var_name(var)
                    datasets.append(da)
                except OptionalDependencyError:
                    raise
                except Exception as e:
                    reraise_required(e)
                    logger.warning(f"Failed to process {var} for mesh {mesh_name}: {str(e)}")
        
        if not datasets:
            logger.error(f"No valid data found for mesh {mesh_name}")
            return xr.Dataset()
        
        try:
            return xr.merge(datasets, join="outer")
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Failed to merge datasets: {str(e)}")
            return xr.Dataset()

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_cells_timeseries(
        hdf_path: Path,
        mesh_names: Optional[Union[str, List[str]]] = None,
        var: Optional[str] = None,
        truncate: bool = False,
        ras_object: Optional[Any] = None,
        include_ghost_cells: bool = False,
    ) -> Dict[str, xr.Dataset]:
        """
        Get mesh cells timeseries output.

        With ``var=None``, discover actual numeric cell and face datasets using
        authoritative stored ``Location`` (``Cells``/``Cell``/``Faces``) or the
        exact-name stable-core legacy schema when Location is absent (see
        ``get_mesh_timeseries``), matching geometry counts and Base Output Time.
        Time-only diagnostics are available by explicit selection. This can return more variables
        and use more memory than a fixed convenience list; select ``var`` for
        focused reads. Unqualified datasets are skipped with diagnostics.
        An explicitly selected malformed dataset raises ValueError. No times
        are invented for one-row outputs. Hydraulic depth remains distinct
        from ``Depth``. Ghost-cell defaults and flags apply after validation.

        Args:
            hdf_path (Path): Path to HDF file
            mesh_names (str|List[str], optional): Mesh name(s). If None, processes all meshes
            var (str, optional): Variable name. If None, retrieves all variables
            truncate (bool): Remove trailing zeros if True
            ras_object (Any, optional): RAS object if available
            include_ghost_cells (bool): Keep the ghost-cell columns HEC-RAS
                writes after the physical cells (default False). Cell
                variables always carry an ``is_ghost_cell`` coordinate along
                ``cell_id``; face variables are unaffected.

        Returns:
            Dict[str, xr.Dataset]: **Multiple mesh areas with multiple variables**.
                Use Dict[str, Dataset] when extracting data for MULTIPLE mesh areas.

                Structure:
                    {
                        'Mesh1': Dataset(vars=['Water Surface', 'Velocity', ...]),
                        'Mesh2': Dataset(vars=['Water Surface', 'Velocity', ...]),
                        ...
                    }

                Each Dataset contains:
                    Data variables: All cell/face variables for that mesh
                    Dimensions: time, cell_id/face_id (specific to each mesh)
                    Attributes: mesh_name, start_time

                When to use: Model-wide analysis across multiple mesh areas.
                For single mesh, use get_mesh_faces_timeseries() → Dataset.
                For single variable, use get_mesh_timeseries() → DataArray.

                Why dictionary: Different meshes may have different:
                    - Number of cells/faces
                    - Available variables
                    - Time series lengths
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_path:
                return HdfResultsMesh._get_mesh_cells_timeseries_output(
                    hdf_path, mesh_names, var, truncate, include_ghost_cells
                )
        except (OptionalDependencyError, MeshSeriesAvailabilityError):
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_cells_timeseries: {str(e)}")
            raise ValueError(f"Error processing timeseries output data: {e}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def compare_precipitation_depths(
        hdf_path: Path,
        mesh_name: Optional[str] = None,
        *,
        tolerance: float = 0.001,
        ras_object: Optional[Any] = None,
    ) -> pd.DataFrame:
        """Compare inline precipitation with the cumulative depth HEC-RAS applied.

        Reads the interval depths stored in the plan HDF and
        ``Cell Cumulative Precipitation Depth`` for every physical cell at every
        output time. Nothing is modified. The check covers rainfall input, not
        hydraulic results, and is valid only when the inline 2D-area hyetograph is
        the only precipitation source.

        Args:
            hdf_path: Plan number, plan HDF path or open HDF accepted by
                ``standardize_input``.
            mesh_name: Exact 2D flow area name. Default: every area with an inline
                precipitation hydrograph.
            tolerance: Largest accepted absolute difference, in the native depth
                units. A numerical screen, not an engineering criterion.
            ras_object: Project used to resolve a plan number.

        Returns:
            pd.DataFrame: One row per area with ``mesh_name``, ``hecras_version``,
            ``units``, ``last_output_hours``, ``authored_depth``, ``native_depth``
            (cell with the largest final error), ``depth_difference`` (native minus
            authored), ``max_abs_difference`` over all cells and times,
            ``max_abs_difference_hours``, ``known_timing_difference`` and
            ``within_tolerance``. Depths are at the last output time, so compare
            ``last_output_hours`` with the plan window to find an incomplete run.

            ``known_timing_difference`` is the final difference expected from the
            HEC-RAS 7.0, 7.0.1 and 7.0.2 subhourly timing defect if every step
            equals the base computation interval. It is NaN for other versions.

        Raises:
            ValueError: No inline 2D precipitation hydrograph, no matching area, an
                unsupported table, or no cumulative precipitation output.
        """
        if not np.isfinite(tolerance) or tolerance < 0:
            raise ValueError("tolerance must be a finite, nonnegative depth")
        tables_path = "Event Conditions/Unsteady/Boundary Conditions/Precipitation Hydrographs"
        base = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
        decode = HdfResultsMesh._decode_hdf_attr
        rows = []
        with h5py.File(hdf_path, "r") as hdf:
            tables = {
                decode(item.attrs["2D Flow Area"]).strip(): item
                for item in hdf.get(tables_path, {}).values()
                if "2D Flow Area" in item.attrs
            }
            if mesh_name is not None:
                tables = {name: item for name, item in tables.items() if name == mesh_name}
            if not tables:
                wanted = "" if mesh_name is None else f" for 2D flow area {mesh_name!r}"
                raise ValueError(f"No inline precipitation hydrograph{wanted} in {hdf_path}")
            version_text = decode(hdf.attrs.get("File Version", "")).strip()
            counts = HdfResultsMesh._physical_cell_counts(hdf)
            for name, table in tables.items():
                kind = decode(table.attrs.get("Data Type", "")).strip()
                interval = decode(table.attrs.get("Interval", "")).strip()
                if kind != "PER-CUM" or interval != "Days" or len(table) < 2:
                    raise ValueError(
                        f"Unsupported precipitation table for {name!r}: "
                        f"data type {kind!r}, interval {interval!r}, {len(table)} rows"
                    )
                depth_path = f"{base}/2D Flow Areas/{name}/Cell Cumulative Precipitation Depth"
                if depth_path not in hdf or f"{base}/Time" not in hdf:
                    raise ValueError(
                        f"{hdf_path} has no 'Cell Cumulative Precipitation Depth' output for {name!r}"
                    )
                dataset = hdf[depth_path]
                stored = table[:]
                # Interval ends are whole seconds; float32 days are not exact.
                seconds = np.rint(stored[:, 0].astype(np.float64) * 86400)
                depths = stored[:, 1].astype(np.float64)
                times = hdf[f"{base}/Time"][:].astype(np.float64) * 86400
                # The zero-time ordinate carries no depth interval.
                curve = np.cumsum(np.r_[0.0, depths[1:]])
                authored = np.interp(times, seconds, curve)
                cells = HdfResultsMesh._physical_cell_count(counts, name, False)
                largest, largest_index = -1.0, 0
                step = max(1, dataset.chunks[0] if dataset.chunks else 256)
                for start in range(0, len(times), step):
                    block = dataset[start:start + step, :cells].astype(np.float64)
                    # NaN must fail the check, so compare with a NaN-propagating maximum.
                    errors = np.abs(block - authored[start:start + step, None]).max(axis=1)
                    index = int(np.argmax(errors))
                    if not errors[index] <= largest:
                        largest, largest_index = float(errors[index]), start + index
                    if np.isnan(largest):
                        break
                final = dataset[len(times) - 1, :cells].astype(np.float64)
                native = float(final[np.argmax(np.abs(final - authored[-1]))])
                version = affected_version(version_text)
                known = np.nan
                step_text = decode(
                    hdf["Plan Data/Plan Information"].attrs.get("Computation Time Step Base", "")
                    if "Plan Data/Plan Information" in hdf else ""
                ).strip().upper()
                from ..RasPlan import RasPlan

                if version and step_text in RasPlan.VALID_PLAN_INTERVALS:
                    changes = early_rate_changes(seconds / 3600, depths, stored[:, 0])
                    reached = seconds <= times[-1] + 0.5
                    known = float(
                        changes[reached].sum() * RasPlan.interval_to_seconds(step_text) / 3600
                    )
                rows.append({
                    "mesh_name": name,
                    "hecras_version": version_text.removeprefix("HEC-RAS "),
                    "units": decode(dataset.attrs.get("Units", "")).strip(),
                    "last_output_hours": float(times[-1] / 3600),
                    "authored_depth": float(authored[-1]),
                    "native_depth": native,
                    "depth_difference": native - float(authored[-1]),
                    "max_abs_difference": largest,
                    "max_abs_difference_hours": float(times[largest_index] / 3600),
                    "known_timing_difference": known,
                    "within_tolerance": bool(largest <= tolerance),
                })
        return pd.DataFrame(rows)

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_last_iter(
        hdf_file: Path,
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get last iteration count for each mesh cell.

        Args:
            hdf_file (Path): Path to the HDF file.
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False). Rows always
                carry an ``is_ghost_cell`` column.
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with cell-center points.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            pd.DataFrame: DataFrame containing last iteration counts.
        """
        return HdfResultsMesh.get_mesh_summary_output(
            hdf_file, "Cell Last Iteration", include_ghost_cells=include_ghost_cells,
            include_geometry=include_geometry,
        )


    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_max_ws(
        hdf_path: Path,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get maximum water surface elevation for each mesh cell.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False). Rows always
                carry an ``is_ghost_cell`` column.
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with cell-center points.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            gpd.GeoDataFrame: GeoDataFrame containing maximum water surface elevations with geometry.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Maximum Water Surface", round_to, include_ghost_cells,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_max_ws: {str(e)}")
            raise ValueError(f"Failed to get maximum water surface: {str(e)}")
        




    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_min_ws(
        hdf_path: Path,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get minimum water surface elevation for each mesh cell.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False). Rows always
                carry an ``is_ghost_cell`` column.
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with cell-center points.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            gpd.GeoDataFrame: GeoDataFrame containing minimum water surface elevations with geometry.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Minimum Water Surface", round_to, include_ghost_cells,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_min_ws: {str(e)}")
            raise ValueError(f"Failed to get minimum water surface: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_max_face_v(
        hdf_path: Path,
        round_to: str = "100ms",
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get maximum face velocity for each mesh face.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with face lines.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``face_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            pd.DataFrame: DataFrame containing maximum face velocities.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Maximum Face Velocity", round_to,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_max_face_v: {str(e)}")
            raise ValueError(f"Failed to get maximum face velocity: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_min_face_v(
        hdf_path: Path,
        round_to: str = "100ms",
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get minimum face velocity for each mesh cell.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with face lines.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``face_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            pd.DataFrame: DataFrame containing minimum face velocities.

        Raises:
            ValueError: If there's an error processing the minimum face velocity data.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Minimum Face Velocity", round_to,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_min_face_v: {str(e)}")
            raise ValueError(f"Failed to get minimum face velocity: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_max_ws_err(
        hdf_path: Path,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get maximum water surface error for each mesh cell.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False). Rows always
                carry an ``is_ghost_cell`` column.
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with cell-center points.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            pd.DataFrame: DataFrame containing maximum water surface errors.

        Raises:
            ValueError: If there's an error processing the maximum water surface error data.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Cell Maximum Water Surface Error", round_to, include_ghost_cells,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_max_ws_err: {str(e)}")
            raise ValueError(f"Failed to get maximum water surface error: {str(e)}")


    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_max_iter(
        hdf_path: Path,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get maximum iteration count for each mesh cell.

        Args:
            hdf_path (Path): Path to the HDF file.
            round_to (str): Time rounding specification (default "100ms").
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False). Rows always
                carry an ``is_ghost_cell`` column.
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: a GeoDataFrame with cell-center points.
                False is the fast output: the typed DataFrame of
                :meth:`get_mesh_summary_output` (no geometry, ``str``/``string``
                mesh_name, ``int64`` IDs, stored value dtype), keyed by
                ``mesh_name`` and ``cell_id`` for a join to geometry read once
                per model (see :meth:`get_mesh_summary_output`).

        Returns:
            gpd.GeoDataFrame: GeoDataFrame containing maximum iteration counts with geometry.
                Includes columns:
                - mesh_name: Name of the mesh
                - cell_id: ID of the cell
                - cell_last_iteration: Maximum number of iterations
                - cell_last_iteration_time: Time when max iterations occurred
                - geometry: Point geometry representing cell center
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return HdfResultsMesh.get_mesh_summary_output(
                    hdf_file, "Cell Last Iteration", round_to, include_ghost_cells,
                    include_geometry=include_geometry,
                )
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_max_iter: {str(e)}")
            raise ValueError(f"Failed to get maximum iteration count: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_log_hydraulics(hdf_path: Path, mesh_name: str) -> pd.DataFrame:
        """
        Read the legacy per-mesh 2D solver log table ``Log Hydraulics``.

        HEC-RAS 6.0 through 6.3.x can write ``Results/Unsteady/Output/Output
        Blocks/Base Output/Unsteady Time Series/2D Flow Areas/<mesh>/Log
        Hydraulics``: one row per Base Output time and one column per solver
        diagnostic, labelled by ``Column 0`` ... ``Column N`` attributes. It has
        no ``Location``; its columns are fields, never cells or faces, so
        ``get_mesh_timeseries()`` keeps refusing it. This is a diagnostic
        reader only. It does not establish hydraulic convergence or result
        quality.

        Accepted schema (all checked; any deviation raises ``ValueError``):

        - root ``File Version`` is HEC-RAS 6.0 through 6.3.x. These bounds
          come from producer strings in the HEC-RAS 6.0-6.3.1 solver binaries
          (absent from 5.0.x and 6.4.1+) and one authentic 6.3.1 result.
        - a rank-2 numeric dataset at the canonical path with no ``Location``.
        - exactly one ``Column i`` label per stored column, each one of the
          producer label strings for that position (10 columns).
        - rows equal the length of the canonical Base Output ``Time`` and its
          ``Time Date Stamp (ms)`` (or ``Time Date Stamp``) datasets. The table
          is never aligned to any other clock or resampled.

        Units are taken only from a label suffix that the producer varies by
        unit system and that agrees with the root ``Units System``. Fixed-suffix
        labels (``Inner-loop max volume residual divided by wet area (ft)``,
        ``Min water surface elevation (m)``) and conflicting suffixes get
        ``units=None``; values are never converted. Cell-location columns are
        stored float values of a solver cell location whose index base is
        unqualified; they are not joined to mesh geometry.

        Row semantics within each output interval (instantaneous step at the
        output time versus an interval aggregate) are not established. In the
        inspected 6.3.1 output the first row (simulation start) is all zero, and
        the max/min water surface columns repeat the Water Surface dataset's
        stored ``Maximum/Minimum Value of Data Set`` attributes rather than the
        per-row extrema of the stored Water Surface rows.

        Args:
            hdf_path: Plan number, plan-result HDF path, or open HDF handle.
            mesh_name: Name of the 2D flow area.

        Returns:
            pd.DataFrame: One row per Base Output time with columns
            ``time_index``, ``time`` (stored Base Output ``Time`` values),
            ``timestamp`` and the ten field columns, ``total_iterations``,
            ``outer_loop_iterations``, ``inner_loop_iterations``,
            ``outer_loop_max_water_surface_correction``,
            ``max_water_surface_correction_cell_location``,
            ``inner_loop_max_volume_residual_per_wet_area``,
            ``max_volume_residual_cell_location``, ``total_volume_balance``,
            ``max_water_surface_elevation`` and
            ``min_water_surface_elevation``. Field values keep the stored
            dtype. ``DataFrame.attrs`` carries ``diagnostic`` (True),
            ``dataset_path``, ``mesh_name``, ``file_version``,
            ``units_system``, ``clock`` (``"Base Output"``), ``time_source``,
            ``timestamp_source``, ``time_units``, ``version_bounds``,
            ``units`` (field -> unit or None) and ``columns`` (per-field
            ``column_index``, verbatim ``label``, ``label_unit``, ``units``
            and ``units_status``).

        Raises:
            KeyError: If the mesh has no ``Log Hydraulics`` dataset.
            ValueError: If the file version, labels, shape, Location or clock
                fall outside the accepted schema.
        """
        if isinstance(hdf_path, h5py.File):
            return HdfResultsMesh._read_mesh_log_hydraulics(hdf_path, mesh_name)
        with h5py.File(hdf_path, "r") as hdf_file:
            return HdfResultsMesh._read_mesh_log_hydraulics(hdf_file, mesh_name)

    @staticmethod
    def _read_mesh_log_hydraulics(hdf_file: h5py.File, mesh_name: str) -> pd.DataFrame:
        """Validate and read one ``Log Hydraulics`` table (see public method)."""
        decode = HdfResultsMesh._decode_hdf_attr
        path = "/" + HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, _LOG_HYDRAULICS_NAME)
        dataset = hdf_file.get(path)
        if dataset is None:
            raise KeyError(f"No {_LOG_HYDRAULICS_NAME} dataset for mesh '{mesh_name}': {path}")
        if not isinstance(dataset, h5py.Dataset) or dataset.ndim != 2 or dataset.dtype.kind not in "iuf":
            raise ValueError(f"Unsupported {_LOG_HYDRAULICS_NAME} schema (rank-2 numeric required): {path}")

        file_version = decode(hdf_file.attrs.get("File Version")).strip()
        match = re.match(r"HEC-RAS (\d+)\.(\d+)(?!\d)", file_version)
        low, high = _LOG_HYDRAULICS_VERSION_BOUNDS
        if match is None or not low <= (int(match.group(1)), int(match.group(2))) < high:
            raise ValueError(
                f"{_LOG_HYDRAULICS_NAME} is qualified only for HEC-RAS 6.0-6.3.x; "
                f"File Version is {file_version or 'absent'!r}: {path}"
            )
        if "Location" in dataset.attrs:
            raise ValueError(f"{_LOG_HYDRAULICS_NAME} with a stored Location is not the qualified schema: {path}")

        column_attrs = sorted(name for name in dataset.attrs if re.fullmatch(r"Column \d+", name))
        n_columns = dataset.shape[1]
        if n_columns != len(_LOG_HYDRAULICS_COLUMNS) or set(column_attrs) != {
            f"Column {i}" for i in range(n_columns)
        }:
            raise ValueError(
                f"{_LOG_HYDRAULICS_NAME} requires {len(_LOG_HYDRAULICS_COLUMNS)} columns labelled "
                f"Column 0..{len(_LOG_HYDRAULICS_COLUMNS) - 1}; found shape {dataset.shape} "
                f"and labels {column_attrs}: {path}"
            )

        units_system = decode(hdf_file.attrs.get("Units System")).strip()
        family = _LOG_HYDRAULICS_UNIT_FAMILIES.get(units_system)
        columns = []
        for index, (field, labels, kind) in enumerate(_LOG_HYDRAULICS_COLUMNS):
            raw = dataset.attrs[f"Column {index}"]
            if np.asarray(raw).size != 1:
                raise ValueError(f"Column {index} requires one stored label: {path}")
            try:
                label = decode(raw)
            except UnicodeDecodeError as exc:
                raise ValueError(f"Invalid Column {index} label text: {path}") from exc
            if label not in labels:
                raise ValueError(
                    f"Unqualified {_LOG_HYDRAULICS_NAME} Column {index} label {label!r}; "
                    f"expected one of {list(labels)}: {path}"
                )
            suffix = re.search(r"\(([^()]+)\)$", label)
            label_unit = suffix.group(1) if suffix else None
            if kind == "count":
                units, status = "count", "dimensionless_count"
            elif kind == "cell_location":
                units, status = None, "cell_location_index_base_unqualified"
            elif len(labels) == 1:
                units, status = None, "fixed_producer_label_not_unit_evidence"
            elif family is None:
                units, status = None, "units_system_unavailable"
            elif label_unit in family:
                units, status = label_unit, "label_matches_units_system"
            else:
                units, status = None, "label_conflicts_units_system"
            columns.append({
                "field": field, "column_index": index, "label": label,
                "label_unit": label_unit, "units": units, "units_status": status,
            })

        base = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
        rows = dataset.shape[0]
        time = hdf_file.get(f"{base}/Time")
        if (not isinstance(time, h5py.Dataset) or time.ndim != 1
                or time.dtype.kind not in "iuf" or len(time) != rows):
            raise ValueError(f"{_LOG_HYDRAULICS_NAME} rows differ from Base Output Time axis: {path}")
        timestamp_source = None
        for name, parse in (
            ("Time Date Stamp (ms)", HdfUtils.parse_ras_datetime_ms),
            ("Time Date Stamp", HdfUtils.parse_ras_datetime),
        ):
            stamps = hdf_file.get(f"{base}/{name}")
            if stamps is None:
                continue
            if not isinstance(stamps, h5py.Dataset) or stamps.ndim != 1 or len(stamps) != rows:
                raise ValueError(f"{_LOG_HYDRAULICS_NAME} rows differ from Base Output {name}: {path}")
            timestamps = [parse(decode(value)) for value in stamps[()]]
            timestamp_source = stamps.name
            break
        if timestamp_source is None:
            raise ValueError(f"No Base Output Time Date Stamp for {_LOG_HYDRAULICS_NAME}: {path}")

        values = dataset[()]
        frame = pd.DataFrame({
            "time_index": np.arange(rows, dtype=np.int64),
            "time": time[()],
            "timestamp": pd.to_datetime(timestamps),
        })
        for column in columns:
            frame[column["field"]] = values[:, column["column_index"]]
        time_units = decode(time.attrs.get("Time")).strip() or None
        frame.attrs.update({
            "diagnostic": True,
            "dataset_path": dataset.name,
            "mesh_name": mesh_name,
            "file_version": file_version,
            "units_system": units_system or None,
            "clock": "Base Output",
            "time_source": time.name,
            "timestamp_source": timestamp_source,
            "time_units": time_units,
            "version_bounds": "HEC-RAS >=6.0,<6.4",
            "units": {column["field"]: column["units"] for column in columns},
            "columns": columns,
        })
        return frame

    @staticmethod
    def _get_mesh_temporal_maximum(
        result_ds,
        minimum_elevation: Optional[np.ndarray] = None,
        max_chunk_bytes: int = 16 * 1024 * 1024,
        max_chunk_rows: int = 32,
    ) -> np.ndarray:
        """Reduce a ``(time, cell)`` HDF dataset without materializing it.

        Uses the optional native reduction (``fast_results``) when policy and
        the dataset allow it; the loop below is the Python reference route.
        """
        native = fast_results.native_temporal_reduce(
            result_ds, minimum_elevation, max_block_bytes=max_chunk_bytes
        )
        if native is not None:
            return native.maximum
        time_count, cell_count = result_ds.shape
        maximum = np.full(cell_count, np.nan, dtype=np.float32)
        if time_count == 0 or cell_count == 0:
            return maximum

        row_bytes = cell_count * np.dtype(np.float32).itemsize
        rows_by_bytes = max(1, max_chunk_bytes // row_bytes)
        chunk_rows = max(1, min(max_chunk_rows, rows_by_bytes))

        if minimum_elevation is not None:
            minimum_elevation = np.asarray(
                minimum_elevation,
                dtype=np.float32,
            )

        for start in range(0, time_count, chunk_rows):
            stop = min(start + chunk_rows, time_count)
            block = (slice(start, stop), slice(None))
            values = np.array(
                read_dataset(result_ds, block)
                if isinstance(result_ds, h5py.Dataset) else result_ds[block],
                dtype=np.float32,
                copy=True,
            )

            if minimum_elevation is not None:
                np.subtract(
                    values,
                    minimum_elevation[np.newaxis, :],
                    out=values,
                )

            finite_values = np.isfinite(values)
            if minimum_elevation is not None:
                np.maximum(
                    values,
                    0.0,
                    out=values,
                    where=finite_values,
                )
            values[~finite_values] = np.nan

            chunk_maximum = np.fmax.reduce(values, axis=0)
            np.fmax(maximum, chunk_maximum, out=maximum)

        return maximum

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_max_depth(
        hdf_path: Path,
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get the maximum depth for each 2D mesh cell.

        The preferred source is the stored ``Depth`` time series. HEC-RAS can
        omit that optional output while retaining ``Water Surface`` and
        ``Cells Minimum Elevation``. In that case, depth is derived at every
        timestep as water surface minus minimum cell elevation, clipped at
        zero, and then reduced to the temporal maximum.

        Non-finite samples are ignored when a cell has at least one finite
        sample. A cell with no finite samples is returned with a NaN maximum.
        Both stored and derived time series are reduced in bounded time
        chunks rather than materialized as a complete ``(time, cell)`` array;
        HDF5 still decompresses each whole storage chunk that a read touches.

        One INFO message per mesh identifies provenance. If the HDF contains
        ``Depth``, that stored HEC-RAS dataset is read only. Otherwise, depth
        is derived in memory from ``Water Surface`` minus ``Cells Minimum
        Elevation``; the method does not create or write a ``Depth`` dataset.

        Attribution: Implementation pattern derived from ras-agent
        (https://github.com/gheistand/ras-agent) by Glenn Heistand / CHAMP —
        Illinois State Water Survey. See results.py:extract_max_depth().

        Args:
            hdf_path (Path): Path to the HDF file.
            include_ghost_cells (bool): Keep rows for the ghost cells HEC-RAS
                writes outside the mesh perimeter (default False).
            include_geometry (bool): Keyword-only. Default True is the
                convenient output: the GeoDataFrame below. False is the fast
                output: a DataFrame with the same
                rows, order and values but no ``geometry`` column, without
                reading cell-center coordinates or building Shapely points:
                ``mesh_name`` (pandas ``str``/``string``), ``cell_id`` (``int64``),
                ``maximum_depth`` (``float32``), ``is_ghost_cell`` (``bool``).

        Returns:
            gpd.GeoDataFrame: GeoDataFrame with columns:
                - mesh_name (str): Name of the 2D flow area
                - cell_id (int): Cell index
                - maximum_depth (float): Maximum depth at that cell
                - is_ghost_cell (bool): True for ghost cells outside the
                  perimeter (cell IDs at or above the area's ``Cell Count``)
                - geometry (Point): Cell center point geometry

        Raises:
            ValueError: If the HDF file cannot be read, a declared mesh is
                missing required geometry or result datasets, or their
                dimensions and cell counts are inconsistent.
        """
        if include_geometry:
            GeoDataFrame = gpd.GeoDataFrame  # Fail fast with the install command.
            points = require_module(
                "shapely", "Returning GeoDataFrame results from HdfResultsMesh"
            ).points

        try:
            source_name = Path(hdf_path).name

            def empty_result(crs=None) -> gpd.GeoDataFrame:
                if not include_geometry:
                    return pd.DataFrame({
                        "mesh_name": pd.Series(dtype=HdfUtils._TEXT_DTYPE),
                        "cell_id": pd.Series(dtype="int64"),
                        "maximum_depth": pd.Series(dtype="float32"),
                        "is_ghost_cell": pd.Series(dtype="bool"),
                    })
                return GeoDataFrame(
                    {
                        "mesh_name": pd.Series(dtype="object"),
                        "cell_id": pd.Series(dtype="int64"),
                        "maximum_depth": pd.Series(dtype="float32"),
                        "is_ghost_cell": pd.Series(dtype="bool"),
                        "geometry": gpd.GeoSeries([], crs=crs),
                    },
                    geometry="geometry",
                    crs=crs,
                )

            dfs = []
            with h5py.File(hdf_path, 'r') as hdf_file:
                crs = HdfBase.get_projection(hdf_file) if include_geometry else None
                mesh_names = HdfMesh._mesh_area_names(hdf_file)
                if not mesh_names:
                    logger.debug("No 2D Flow Areas found in HDF file")
                    return empty_result(crs)
                cell_counts = HdfResultsMesh._physical_cell_counts(hdf_file)

                for mesh_name in mesh_names:

                    # Read cell centers
                    cc_path = f"Geometry/2D Flow Areas/{mesh_name}/Cells Center Coordinate"
                    cc_ds = hdf_file.get(cc_path)
                    if cc_ds is None:
                        raise ValueError(
                            f"Cell centers are missing for mesh '{mesh_name}'"
                        )
                    # The table needs only the cell count, so it validates the
                    # stored shape without reading the coordinates.
                    xy = (
                        np.asarray(read_typed(cc_ds), dtype=np.float64)
                        if include_geometry else None
                    )
                    xy_shape = xy.shape if include_geometry else tuple(cc_ds.shape)
                    if len(xy_shape) != 2 or xy_shape[1] != 2:
                        raise ValueError(
                            f"Cell-center shape {xy_shape} is not an (N, 2) "
                            f"coordinate array for mesh '{mesh_name}'"
                        )
                    cell_center_count = xy_shape[0]

                    # Read depth time series
                    depth_path = (
                        f"Results/Unsteady/Output/Output Blocks/Base Output/"
                        f"Unsteady Time Series/2D Flow Areas/{mesh_name}/Depth"
                    )
                    depth_ds = hdf_file.get(depth_path)
                    if depth_ds is not None:
                        if depth_ds.ndim != 2 or depth_ds.shape[1] != cell_center_count:
                            raise ValueError(
                                f"Depth shape {depth_ds.shape} does not align "
                                f"with cell-center count {cell_center_count} for mesh "
                                f"'{mesh_name}'"
                            )
                        max_depth = HdfResultsMesh._get_mesh_temporal_maximum(
                            depth_ds
                        )
                        logger.info(
                            "Maximum-depth source for mesh '%s' in '%s': "
                            "stored HEC-RAS HDF 'Depth' time series (read only).",
                            mesh_name,
                            source_name,
                        )
                    else:
                        wse_path = (
                            f"Results/Unsteady/Output/Output Blocks/Base Output/"
                            f"Unsteady Time Series/2D Flow Areas/{mesh_name}/"
                            "Water Surface"
                        )
                        minimum_elevation_path = (
                            f"Geometry/2D Flow Areas/{mesh_name}/"
                            "Cells Minimum Elevation"
                        )
                        wse_ds = hdf_file.get(wse_path)
                        minimum_elevation_ds = hdf_file.get(
                            minimum_elevation_path
                        )
                        if wse_ds is None or minimum_elevation_ds is None:
                            raise ValueError(
                                f"Depth is absent for mesh '{mesh_name}' and "
                                "Water Surface plus Cells Minimum Elevation "
                                "are not both available"
                            )

                        minimum_elevation = np.asarray(
                            read_typed(minimum_elevation_ds),
                            dtype=np.float32,
                        )
                        if minimum_elevation.ndim != 1:
                            raise ValueError(
                                "Cells Minimum Elevation shape "
                                f"{minimum_elevation.shape} is not one-dimensional "
                                f"for mesh '{mesh_name}'"
                            )

                        if (
                            wse_ds.ndim != 2
                            or wse_ds.shape[1] != minimum_elevation.shape[0]
                        ):
                            raise ValueError(
                                f"Water Surface shape {wse_ds.shape} does not "
                                "align with Cells Minimum Elevation count "
                                f"{minimum_elevation.shape[0]} for mesh "
                                f"'{mesh_name}'"
                            )
                        if wse_ds.shape[1] != cell_center_count:
                            raise ValueError(
                                f"Depth shape {wse_ds.shape} does not align "
                                f"with cell-center count {cell_center_count} for mesh "
                                f"'{mesh_name}'"
                            )

                        max_depth = HdfResultsMesh._get_mesh_temporal_maximum(
                            wse_ds,
                            minimum_elevation=minimum_elevation,
                        )
                        logger.info(
                            "Maximum-depth source for mesh '%s' in '%s': "
                            "derived in memory by ras-commander from HEC-RAS "
                            "HDF 'Water Surface' minus 'Cells Minimum "
                            "Elevation'; no 'Depth' dataset was created or "
                            "written.",
                            mesh_name,
                            source_name,
                        )

                    if len(max_depth) == 0:
                        continue

                    columns = {
                        "mesh_name": [mesh_name] * len(max_depth),
                        "cell_id": range(len(max_depth)),
                        "maximum_depth": max_depth,
                    }
                    if include_geometry:
                        # One vectorized call; Point(x, y) per row builds the same points.
                        geom = points(xy)
                        df = GeoDataFrame(columns, geometry=geom)
                    else:
                        df = pd.DataFrame(columns)
                    df = HdfResultsMesh._flag_ghost_cell_rows(
                        df, mesh_name, cell_counts, include_ghost_cells
                    )
                    dfs.append(df)

            if not dfs:
                return empty_result(crs)

            if not include_geometry:
                result = pd.concat(dfs, ignore_index=True)
                result["mesh_name"] = result["mesh_name"].astype(HdfUtils._TEXT_DTYPE)
                logger.debug(f"Extracted max depth for {len(result)} cells")
                return result

            result = GeoDataFrame(
                pd.concat(dfs, ignore_index=True),
                geometry="geometry",
                crs=crs,
            )

            logger.debug(f"Extracted max depth for {len(result)} cells")
            return result

        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_max_depth: {str(e)}")
            raise ValueError(f"Failed to get maximum depth: {str(e)}") from e

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def export_max_depth_raster(
        hdf_path: Path,
        output_path: Union[str, Path] = None,
        resolution_m: float = 3.0,
        crs=None,
        method: str = "linear",
        nodata: float = -9999.0,
    ) -> Path:
        """
        Export maximum depth as a Cloud-Optimized GeoTIFF raster.

        Attribution: Implementation pattern derived from ras-agent
        (https://github.com/gheistand/ras-agent) by Glenn Heistand / CHAMP —
        Illinois State Water Survey. See results.py:cells_to_raster().

        Reads cell centers and max depth from the HDF file, interpolates onto
        a regular grid using a SciPy interpolator evaluated in bounded blocks,
        and writes a COG in windows with LZW compression and overviews. Output
        values and interpolation queries are bounded by the window size; the
        input mesh and GDAL write buffers still consume memory.

        Args:
            hdf_path (Path): Path to the HDF file.
            output_path (Union[str, Path], optional): Output GeoTIFF path.
                If None, writes to a temporary file.
            resolution_m (float): Grid cell size in CRS units (default 3.0).
            crs (pyproj.CRS or str, optional): Output CRS. If None, uses the CRS from the HDF file.
            method (str): Interpolation method for griddata (default "linear").
            nodata (float): Nodata value for the raster (default -9999.0).

        Returns:
            Path: Path to the written GeoTIFF file.

        Raises:
            ValueError: If no depth rows exist or no rows have both a finite
                maximum depth and finite point coordinates.
        """
        import rasterio
        from rasterio.transform import from_bounds

        gdf = HdfResultsMesh.get_mesh_max_depth(hdf_path)
        if gdf.empty:
            raise ValueError("No depth data found in HDF file")

        xy = np.column_stack([gdf.geometry.x, gdf.geometry.y])
        values = gdf["maximum_depth"].values
        usable = np.isfinite(values) & np.all(np.isfinite(xy), axis=1)
        if not np.any(usable):
            raise ValueError("No usable finite depth points found in HDF file")
        if not np.all(usable):
            logger.debug(
                "Excluded %s of %s maximum-depth rows with non-finite values "
                "or coordinates before raster interpolation",
                int(np.count_nonzero(~usable)),
                len(usable),
            )
            xy = xy[usable]
            values = values[usable]

        owns_temporary_output = output_path is None
        if output_path is not None:
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)

        if crs is None:
            crs = gdf.crs

        x, y = xy[:, 0], xy[:, 1]
        x_min, x_max = x.min(), x.max()
        y_min, y_max = y.min(), y.max()

        cols = max(2, int(np.ceil((x_max - x_min) / resolution_m)) + 1)
        rows = max(2, int(np.ceil((y_max - y_min) / resolution_m)) + 1)
        grid_x = np.linspace(x_min, x_max, cols)
        grid_y = np.linspace(y_max, y_min, rows)
        interpolator = _build_interpolator(
            xy, values.astype(np.float64), method, nodata,
        )
        transform = from_bounds(x_min, y_min, x_max, y_max, cols, rows)

        if owns_temporary_output:
            import tempfile
            tmp = tempfile.NamedTemporaryFile(suffix=".tif", delete=False)
            output_path = Path(tmp.name)
            tmp.close()

        try:
            with rasterio.open(
                str(output_path), "w",
                driver="GTiff", height=rows, width=cols, count=1,
                dtype=np.float32, crs=crs, transform=transform, nodata=nodata,
                compress="lzw", tiled=True, blockxsize=256, blockysize=256,
                BIGTIFF="IF_SAFER",
            ) as dst:
                _write_interpolated_raster(dst, grid_x, grid_y, interpolator, nodata)
                dst.build_overviews([2, 4, 8, 16], rasterio.enums.Resampling.average)
                dst.update_tags(ns="rio_overview", resampling="average")
        except Exception:
            if owns_temporary_output:
                output_path.unlink(missing_ok=True)
            raise

        logger.info("Wrote max depth raster (%sx%s px, %sm): %s", rows, cols, resolution_m, output_path.name)
        logger.debug("Max depth raster path: %s", output_path)
        return output_path

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def export_depth_rasters_at_times(
        hdf_path: Path,
        timestamps: Union[str, pd.Timestamp, List[Union[str, pd.Timestamp]]],
        output_dir: Union[str, Path],
        mesh_name: Optional[str] = None,
        geom_hdf_path: Optional[Union[str, Path]] = None,
        resolution: Optional[float] = None,
        max_dimension: int = 600,
        method: str = "nearest",
        nodata: float = -9999.0,
    ) -> Dict[str, Path]:
        """
        Export per-timestep 2D depth rasters from a computed plan HDF.

        The method reads cell-centered HEC-RAS results through the plan HDF.
        If the Depth dataset is not present, it computes depth as Water
        Surface minus Cells Minimum Elevation and clips negative values to
        zero. This is useful when RAS Mapper stored-map export cannot create
        GeoTIFFs for every requested timestep but the plan HDF contains the
        needed hydraulic results.

        Args:
            hdf_path: Plan HDF path.
            timestamps: One or more simulation timestamps. Strings may use
                RAS format such as ``10Apr2024 12:00:00``.
            output_dir: Folder where GeoTIFFs will be written.
            mesh_name: 2D flow area name. Required when the plan has multiple
                2D flow areas.
            geom_hdf_path: Optional geometry HDF path. Defaults to ``hdf_path``
                because plan HDFs normally contain embedded geometry.
            resolution: Optional output cell size in the model CRS units. If
                omitted, a resolution is chosen so the longest raster dimension
                is approximately ``max_dimension`` pixels.
            max_dimension: Target maximum raster width/height when
                ``resolution`` is omitted.
            method: Rasterization method. ``nearest`` uses a precomputed cell
                center nearest-neighbor lookup. ``linear`` and ``cubic`` use
                SciPy interpolation evaluated and written in bounded windows.
                The mesh mask and nearest-cell indices remain in memory. Linear
                and cubic batches reuse one triangulation within this call;
                each timestamp retains its own values and cubic gradients.
            nodata: GeoTIFF nodata value.

        Returns:
            Dict[str, Path]: Mapping from the original timestamp label to the
            exported GeoTIFF path.
        """
        from datetime import datetime

        import rasterio
        from rasterio.features import geometry_mask
        from rasterio.transform import from_bounds

        if isinstance(timestamps, (str, pd.Timestamp, datetime)):
            timestamp_values = [timestamps]
        else:
            timestamp_values = list(timestamps)
        if not timestamp_values:
            raise ValueError("timestamps must contain at least one value")

        method = method.lower()
        if method not in {"nearest", "linear", "cubic"}:
            raise ValueError("method must be one of: nearest, linear, cubic")

        if max_dimension <= 1:
            raise ValueError("max_dimension must be greater than 1")

        hdf_path = Path(hdf_path)
        geom_source = Path(geom_hdf_path) if geom_hdf_path is not None else hdf_path
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        def _parse_timestamp(value: Union[str, pd.Timestamp, datetime]) -> pd.Timestamp:
            if isinstance(value, pd.Timestamp):
                return value.round("s")
            if isinstance(value, datetime):
                return pd.Timestamp(value).round("s")

            text = str(value).strip()
            formats = [
                "%d%b%Y %H:%M:%S",
                "%d%b%Y %H:%M:%S:%f",
                "%d%b%Y %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S",
            ]
            for fmt in formats:
                try:
                    return pd.Timestamp(datetime.strptime(text.upper(), fmt)).round("s")
                except ValueError:
                    continue
            return pd.Timestamp(text).round("s")

        def _safe_timestamp_label(value: object, parsed: pd.Timestamp) -> str:
            if isinstance(value, str):
                label = value
            else:
                label = parsed.strftime("%d%b%Y %H:%M:%S")
            return (
                label.replace(":", " ")
                .replace("/", "_")
                .replace("\\", "_")
                .replace(".", "_")
            )

        mesh_names = HdfMesh.get_mesh_area_names(geom_source)
        if mesh_name is None:
            if len(mesh_names) != 1:
                raise ValueError(
                    "mesh_name is required when the HDF contains "
                    f"{len(mesh_names)} 2D flow areas: {mesh_names}"
                )
            mesh_name = mesh_names[0]
        elif mesh_name not in mesh_names:
            raise ValueError(f"Mesh '{mesh_name}' not found. Available meshes: {mesh_names}")

        all_points = HdfMesh.get_mesh_cell_points(geom_source)
        if all_points.empty:
            raise ValueError(f"No 2D mesh cell centers found in {geom_source}")
        all_points = all_points[all_points["mesh_name"] == mesh_name]
        if all_points.empty:
            raise ValueError(f"No 2D mesh cell centers found for mesh '{mesh_name}'")
        # The grid extent spans every center, including the ghost centers on
        # the perimeter. Values come from physical cells only: ghost cells have
        # no minimum elevation and their depth is not a solution value.
        physical_counts = HdfResultsMesh._physical_cell_counts_from_path(geom_source)
        cell_points = all_points.sort_values("cell_id")
        if mesh_name in physical_counts:
            cell_points = cell_points[cell_points["cell_id"] < physical_counts[mesh_name]]
        cell_points = cell_points.copy()

        x = cell_points.geometry.x.to_numpy(dtype=float)
        y = cell_points.geometry.y.to_numpy(dtype=float)
        x_min, y_min, x_max, y_max = all_points.total_bounds
        if resolution is None:
            longest_side = max(float(x_max - x_min), float(y_max - y_min))
            resolution = longest_side / float(max_dimension)
        if resolution <= 0:
            raise ValueError("resolution must be positive")

        cols = max(2, int(np.ceil((x_max - x_min) / resolution)))
        rows = max(2, int(np.ceil((y_max - y_min) / resolution)))
        transform = from_bounds(x_min, y_min, x_max, y_max, cols, rows)

        x_res = (x_max - x_min) / cols
        y_res = (y_max - y_min) / rows
        grid_x = np.linspace(x_min + x_res / 2.0, x_max - x_res / 2.0, cols)
        grid_y = np.linspace(y_max - y_res / 2.0, y_min + y_res / 2.0, rows)
        points = np.column_stack([x, y])
        nearest_indices = (
            _nearest_grid_indices(points, grid_x, grid_y)
            if method == "nearest" else None
        )

        mesh_areas = HdfMesh.get_mesh_areas(geom_source)
        mesh_areas = mesh_areas[mesh_areas["mesh_name"] == mesh_name] if not mesh_areas.empty else mesh_areas
        if mesh_areas.empty:
            mesh_mask = np.ones((rows, cols), dtype=bool)
        else:
            mesh_mask = geometry_mask(
                list(mesh_areas.geometry),
                out_shape=(rows, cols),
                transform=transform,
                invert=True,
            )

        target_times = [_parse_timestamp(value) for value in timestamp_values]
        output_paths: Dict[str, Path] = {}

        time_stamp_path = (
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series/Time Date Stamp (ms)"
        )
        time_path = (
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series/Time"
        )
        depth_path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, "Depth")
        wse_path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, "Water Surface")
        min_elev_path = f"Geometry/2D Flow Areas/{mesh_name}/Cells Minimum Elevation"

        with h5py.File(hdf_path, "r") as result_hdf, h5py.File(geom_source, "r") as geom_hdf:
            if time_stamp_path in result_hdf:
                raw_times = read_typed(result_hdf[time_stamp_path])
                parsed_times = [
                    _parse_timestamp(value.decode("utf-8")) for value in raw_times
                ]
                if parsed_times:
                    # Preserve irregular source stamps; only out-of-range dates
                    # require a wider-range, microsecond time axis.
                    hdf_times = HdfUtils._datetime_index(parsed_times, round_to="s")
                else:
                    hdf_times = pd.DatetimeIndex([])
            elif time_path in result_hdf:
                start_time = HdfBase.get_simulation_start_time(result_hdf)
                hdf_times = HdfUtils.convert_timesteps_to_datetimes(
                    np.asarray(read_typed(result_hdf[time_path])),
                    start_time,
                    round_to="s",
                )
            else:
                raise ValueError(f"No unsteady timestep dataset found in {hdf_path}")

            if depth_path not in result_hdf and wse_path not in result_hdf:
                raise ValueError(
                    f"Neither Depth nor Water Surface time series exists for mesh '{mesh_name}'"
                )
            if depth_path not in result_hdf and min_elev_path not in geom_hdf:
                raise ValueError(
                    f"Depth is absent and Cells Minimum Elevation is missing from {geom_source}"
                )

            min_elev = (
                np.asarray(read_typed(geom_hdf[min_elev_path]), dtype=np.float32)
                if depth_path not in result_hdf
                else None
            )

            triangulation = None
            for original_value, target_time in zip(timestamp_values, target_times):
                exact_matches = np.flatnonzero(hdf_times == target_time)
                if len(exact_matches):
                    time_index = int(exact_matches[0])
                else:
                    deltas = np.abs(hdf_times - target_time)
                    nearest_position = int(np.argmin(deltas))
                    if deltas[nearest_position] > pd.Timedelta(seconds=30):
                        raise ValueError(
                            f"Timestamp {target_time} not found in {hdf_path}; "
                            f"nearest is {hdf_times[nearest_position]}"
                        )
                    time_index = nearest_position

                if depth_path in result_hdf:
                    values = np.asarray(read_typed(result_hdf[depth_path], time_index), dtype=np.float32)
                else:
                    wse = np.asarray(read_typed(result_hdf[wse_path], time_index), dtype=np.float32)
                    values = np.maximum(wse - min_elev, 0.0).astype(np.float32)
                # Physical cells precede ghost cells in result arrays.
                values = values[: len(cell_points)]
                values = np.where(np.isfinite(values), values, 0.0).astype(np.float32)

                if len(values) != len(cell_points):
                    raise ValueError(
                        f"Depth value count ({len(values)}) does not match cell count "
                        f"({len(cell_points)}) for mesh '{mesh_name}'"
                    )

                interpolator = None
                if method != "nearest":
                    if len(timestamp_values) > 1 and triangulation is None:
                        from scipy.spatial import Delaunay

                        triangulation = Delaunay(points)
                    interpolator = _build_interpolator(
                        points, values.astype(np.float64), method, nodata,
                        triangulation=triangulation,
                    )

                safe_label = _safe_timestamp_label(original_value, target_time)
                raster_path = output_dir / f"Depth ({safe_label}).hdf.tif"

                with rasterio.open(
                    raster_path,
                    "w",
                    driver="GTiff",
                    height=rows,
                    width=cols,
                    count=1,
                    dtype=np.float32,
                    crs=cell_points.crs,
                    transform=transform,
                    nodata=nodata,
                    compress="lzw",
                    BIGTIFF="IF_SAFER",
                ) as dst:
                    _write_interpolated_raster(
                        dst, grid_x, grid_y, interpolator, nodata,
                        mesh_mask=mesh_mask,
                        nearest_values=values if method == "nearest" else None,
                        nearest_indices=nearest_indices,
                    )
                    dst.update_tags(
                        mesh_name=mesh_name,
                        timestamp=target_time.strftime("%d%b%Y %H:%M:%S"),
                        source="HEC-RAS plan HDF",
                        units="ft",
                    )

                output_paths[str(original_value)] = raster_path

        logger.info("Wrote %s depth raster(s) for mesh '%s'", len(output_paths), mesh_name)
        logger.debug("Depth raster output directory: %s", output_dir)
        return output_paths

    @staticmethod
    @log_call
    def get_flood_extent_polygon(
        plan_number: str,
        profile: str = "Max",
        ras_object=None,
        ras_version: str = None,
        timeout: int = 600,
    ) -> gpd.GeoDataFrame:
        """
        Generate the canonical RASMapper inundation boundary polygon via
        RasProcess.exe StoreAllMaps.

        This uses the same algorithm RASMapper uses in the GUI to produce
        inundation boundary shapefiles — the authoritative HEC-RAS flood
        extent. Requires an initialized ras-commander project and HEC-RAS
        installed.

        Args:
            plan_number (str): Plan number (e.g., "01").
            profile (str): Profile to map — "Max", "Min", or timestamp string.
            ras_object (RasPrj, optional): Optional RAS project object.
            ras_version (str): Optional HEC-RAS version for RasProcess.exe.
            timeout (int): RasProcess.exe timeout in seconds (default 600).

        Returns:
            gpd.GeoDataFrame: Inundation boundary polygon(s) read from the
                shapefile generated by RASMapper. Returns empty GeoDataFrame
                if generation fails or no flood extent is produced.

        Raises:
            FileNotFoundError: If RasProcess.exe or plan HDF not found.
            RuntimeError: If RasProcess.exe command fails.

        Example:
            >>> from ras_commander import init_ras_project
            >>> from ras_commander.hdf import HdfResultsMesh
            >>> init_ras_project("/path/to/project", "7.0")
            >>> flood_gdf = HdfResultsMesh.get_flood_extent_polygon("01")
        """
        from ..RasProcess import RasProcess

        results = RasProcess.store_maps(
            plan_number=plan_number,
            profile=profile,
            wse=False,
            depth=False,
            velocity=False,
            inundation_boundary=True,
            fix_georef=False,
            ras_object=ras_object,
            ras_version=ras_version,
            timeout=timeout,
        )

        shp_files = results.get('inundation_boundary', [])
        if not shp_files:
            logger.warning("RasProcess did not produce an inundation boundary shapefile")
            return gpd.GeoDataFrame()

        # Read the first shapefile
        shp_path = shp_files[0]
        gdf = gpd.read_file(shp_path)
        logger.info(
            f"Read inundation boundary from {shp_path.name}: "
            f"{len(gdf)} feature(s), "
            f"{gdf.geometry.area.sum() / 1e6:.3f} km² total area"
        )
        return gdf

    @staticmethod
    def _get_mesh_timeseries_output_path(mesh_name: str, var_name: str) -> str:
        """
        Get the HDF path for mesh timeseries output.

        Args:
            mesh_name (str): Name of the mesh.
            var_name (str): Name of the variable.

        Returns:
            str: The HDF path for the specified mesh and variable.
        """
        return f"Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/2D Flow Areas/{mesh_name}/{var_name}"

    @staticmethod
    def _mesh_series_id_dim(hdf_file: h5py.File, mesh_name: str, dataset: h5py.Dataset) -> str:
        """Qualify time-only data or a Location/exact legacy schema domain.

        Present Location is authoritative and cannot fall back to a name rule.
        Missing Location uses only the immutable stable-core table in the
        canonical namespace. Geometry counts include ghosts; physical-cell
        filtering occurs after qualification. Cell centers are numeric coordinate
        pairs; face-point indexes are integer pairs. Time-only series have no domain.

        The stored ``Location`` rule below (main's rule, read through
        ``fast_hdf.read_attr``) decides the domain in every mode, so an invalid
        or contradictory ``Location`` is refused with the same ``ValueError``
        whether or not the native engine is installed. With the native engine,
        the engine's typed domain of a canonical Base Output series
        (``fast_hdf.mesh_series_domain``) is a cross-check only: when it
        qualifies a cell/face domain that differs from the rule's, auto mode keeps
        the rule's answer and required mode raises ``FastHdfError``. Geometry
        checks always run.
        """
        if not isinstance(dataset, h5py.Dataset) or dataset.ndim not in (1, 2) or dataset.dtype.kind not in "iuf":
            raise ValueError(f"Unsupported numeric time/element schema: {dataset.name}")
        time = hdf_file.get(
            "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/Time"
        )
        if (not isinstance(time, h5py.Dataset) or time.ndim != 1
                or time.dtype.kind not in "iuf"):
            raise ValueError(f"Series rows differ from Base Output Time axis: {dataset.name}")
        if dataset.shape[0] != len(time):
            raise MeshSeriesAvailabilityError.from_dataset(dataset, len(time))
        native = HdfResultsMesh._native_series_domain(dataset)
        if "Location" in dataset.attrs:
            location = np.asarray(read_attr(dataset, "Location"))
            if location.shape not in ((), (1,)):
                raise ValueError(f"Location requires one stored text value: {dataset.name}")
            location = location.reshape(-1)[0]
            if isinstance(location, bytes):
                try:
                    location = location.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"Invalid stored Location text: {dataset.name}") from exc
            if not isinstance(location, str) or location not in {"Cells", "Cell", "Faces"}:
                raise ValueError(f"Invalid or unqualified stored Location: {dataset.name}")
            if dataset.ndim != 2:
                raise ValueError(f"Stored Location contradicts time-only schema: {dataset.name}")
            id_dim = "cell_id" if location in {"Cells", "Cell"} else "face_id"
        elif dataset.ndim == 1:
            return "time"
        else:
            name = dataset.name.rsplit("/", 1)[-1]
            canonical_path = "/" + HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, name)
            id_dim = _LEGACY_MESH_SERIES_DOMAINS.get(name)
            if dataset.name != canonical_path or id_dim is None:
                raise ValueError(f"Missing Location and no qualified legacy schema: {dataset.name}")
            logger.debug(
                "Legacy stable-core mesh series schema supplies %s for exact name '%s' at '%s'",
                id_dim, name, dataset.name,
            )
        if (native is not None and native.get("id_dim") in {"cell_id", "face_id"}
                and native["id_dim"] != id_dim):
            message = (f"Engine series domain {native['id_dim']!r} contradicts the stored "
                       f"Location/legacy rule {id_dim!r}: {dataset.name}")
            if native_required():
                raise FastHdfError(message)
            logger.debug("%s; using the stored rule", message)
        is_cell = id_dim == "cell_id"
        geometry_name = "Cells Center Coordinate" if is_cell else "Faces FacePoint Indexes"
        geometry = hdf_file.get(f"Geometry/2D Flow Areas/{mesh_name}/{geometry_name}")
        if geometry is None or not isinstance(geometry, h5py.Dataset) or geometry.ndim < 1:
            raise ValueError(f"Geometry count for qualified series domain absent: {dataset.name}")
        if dataset.shape[1] != len(geometry):
            raise ValueError(f"Qualified series domain contradicts geometry count: {dataset.name}")
        if (geometry.ndim != 2 or geometry.shape[1] != 2
                or geometry.dtype.kind not in ("iuf" if is_cell else "iu")):
            raise ValueError(
                f"Unqualified geometry schema for series domain: {geometry.name} "
                f"(shape={geometry.shape}, dtype={geometry.dtype})"
            )
        if is_cell:
            physical_count = HdfResultsMesh._physical_cell_counts(hdf_file).get(mesh_name)
            if physical_count is not None and not 0 <= physical_count <= len(geometry):
                raise ValueError(f"Physical Cell Count contradicts stored geometry: {dataset.name}")
        return "cell_id" if is_cell else "face_id"

    @staticmethod
    def _native_series_domain(dataset: h5py.Dataset) -> Optional[Dict[str, Any]]:
        """Engine domain of a canonical Base Output mesh series, or None.

        None in python mode, for non-canonical paths, and (auto mode) when the
        engine cannot describe the series; required mode raises FastHdfError.
        """
        try:
            return mesh_series_domain(dataset)
        except ValueError:
            # Not a canonical Base Output 2D mesh series path.
            return None

    @staticmethod
    def _discover_mesh_series(hdf_file: h5py.File, mesh_name: str) -> Dict[str, str]:
        """Enumerate actual numeric datasets and report per-entry refusals."""
        group_path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, "")
        group = hdf_file.get(group_path)
        if group is None:
            return {}
        variables = {}
        for name, dataset in group.items():
            if not isinstance(dataset, h5py.Dataset) or dataset.dtype.kind not in "iuf":
                continue
            try:
                id_dim = HdfResultsMesh._mesh_series_id_dim(hdf_file, mesh_name, dataset)
                if id_dim != "time":
                    variables[name] = id_dim
            except ValueError as exc:
                logger.warning("Skipping unqualified mesh series '%s': %s", dataset.name, exc)
        return variables


    @staticmethod
    def _get_mesh_cells_timeseries_output(hdf_path: h5py.File,
                                         mesh_names: Optional[Union[str, List[str]]] = None,
                                         var: Optional[str] = None,
                                         truncate: bool = False,
                                         include_ghost_cells: bool = False) -> Dict[str, xr.Dataset]:
        """
        Get mesh cells timeseries output for specified meshes and variables.

        Args:
            hdf_path (h5py.File): Open HDF file object.
            mesh_names (Optional[Union[str, List[str]]]): Name(s) of the mesh(es). If None, processes all available meshes.
            var (Optional[str]): Name of the variable to retrieve. If None, retrieves all variables.
            truncate (bool): If True, truncates the output to remove trailing zeros.
            include_ghost_cells (bool): If False, drops ghost-cell columns from
                cell variables.

        Returns:
            Dict[str, xr.Dataset]: **Dictionary of Datasets for multiple meshes**.
                Internal implementation of get_mesh_cells_timeseries().

                Why Dict[str, Dataset]:
                    - Each mesh area has independent dimensions (cell count, time steps)
                    - Cannot combine into single Dataset due to incompatible dimensions
                    - Dictionary allows accessing each mesh independently

                Each value (Dataset) contains:
                    - Multiple data variables (Water Surface, Velocity, etc.)
                    - Common dimensions for that mesh (time, cell_id/face_id)
                    - Mesh-specific attributes

        Raises:
            ValueError: If there's an error processing the timeseries output data.
        """
        try:
            start_time = HdfBase.get_simulation_start_time(hdf_path)
            time_stamps = HdfUtils._datetime_index(
                HdfBase.get_unsteady_timestamps(hdf_path)
            ).to_numpy()
            cell_counts = HdfResultsMesh._physical_cell_counts(hdf_path)

            if mesh_names is None:
                mesh_names = HdfResultsMesh._get_available_meshes(hdf_path)
            elif isinstance(mesh_names, str):
                mesh_names = [mesh_names]

            explicit_var = var is not None
            if explicit_var:
                variables = [var]

            datasets = {}
            for mesh_name in mesh_names:
                if not explicit_var:
                    variables = list(HdfResultsMesh._discover_mesh_series(hdf_path, mesh_name))
                cell_count = cell_counts.get(mesh_name)
                data_vars = {}
                missing_optional_variables = []
                for variable in variables:
                    try:
                        path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, variable)
                        if path not in hdf_path:
                            if explicit_var:
                                logger.error(
                                    "Requested mesh time-series variable '%s' was not found for mesh '%s' at HDF path '%s'",
                                    variable,
                                    mesh_name,
                                    path,
                                )
                            else:
                                missing_optional_variables.append(variable)
                            continue

                        dataset = hdf_path[path]
                        id_dim = HdfResultsMesh._mesh_series_id_dim(hdf_path, mesh_name, dataset)
                        if id_dim == "cell_id" and dataset.ndim == 2:
                            physical_count = HdfResultsMesh._physical_cell_count(
                                cell_counts, mesh_name, include_ghost_cells
                            )
                        else:
                            physical_count = None
                        if not include_ghost_cells and physical_count is not None:
                            values = read_dataset(dataset, (slice(None), slice(None, physical_count)))
                        else:
                            values = read_dataset(dataset)
                        units = HdfResultsMesh._decode_hdf_attr(
                            read_attr(dataset, "Units", "")
                        )

                        if truncate:
                            if values.ndim == 2:
                                non_zero_time = np.where(np.any(values != 0, axis=1))[0]
                            else:
                                non_zero_time = np.nonzero(values)[0]

                            if len(non_zero_time) > 0:
                                start, end = non_zero_time[0], non_zero_time[-1] + 1
                                values = values[start:end]
                                truncated_time_stamps = time_stamps[start:end]
                            else:
                                values = values[:0]
                                truncated_time_stamps = time_stamps[:0]
                        else:
                            truncated_time_stamps = time_stamps

                        if values.shape[0] != len(truncated_time_stamps):
                            logger.warning(f"Mismatch between time steps ({len(truncated_time_stamps)}) and data shape ({values.shape}) for variable {variable}")
                            continue

                        data_array = xr.DataArray(
                            data=values,
                            dims=['time', id_dim] if values.ndim == 2 else ['time'],
                            coords=({'time': truncated_time_stamps, id_dim: np.arange(values.shape[1])}
                                    if values.ndim == 2 else {'time': truncated_time_stamps}),
                            attrs={'units': units}
                        )
                        data_vars[variable] = HdfResultsMesh._flag_ghost_cell_coord(
                            data_array, cell_count
                        )
                    except KeyError:
                        if explicit_var:
                            logger.error(
                                "Requested mesh time-series variable '%s' was not found for mesh '%s'",
                                variable,
                                mesh_name,
                            )
                        else:
                            missing_optional_variables.append(variable)
                    except OptionalDependencyError:
                        raise
                    except Exception as e:
                        reraise_required(e)
                        if explicit_var:
                            raise
                        logger.error(f"Error processing variable '{variable}' for mesh '{mesh_name}': {str(e)}")

                logger.debug(
                    "Mesh '%s' time-series probe found %s variable(s) and skipped %s unavailable variable(s). "
                    "Available: %s. Missing: %s",
                    mesh_name,
                    len(data_vars),
                    len(missing_optional_variables),
                    ", ".join(data_vars.keys()) if data_vars else "none",
                    ", ".join(missing_optional_variables),
                )

                if data_vars:
                    datasets[mesh_name] = xr.Dataset(
                        data_vars=data_vars,
                        attrs={'mesh_name': mesh_name, 'start_time': start_time}
                    )
                else:
                    if explicit_var:
                        logger.error(
                            "No valid data variables found for mesh '%s' for requested variable '%s'",
                            mesh_name,
                            var,
                        )
                    else:
                        logger.warning(f"No valid data variables found for mesh '{mesh_name}'")

            return datasets
        except (OptionalDependencyError, MeshSeriesAvailabilityError):
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in _mesh_cells_timeseries_output: {str(e)}")
            raise ValueError(f"Error processing timeseries output data: {e}")



    @staticmethod
    def _get_mesh_timeseries_output(hdf_path: h5py.File, mesh_name: str, var: str, truncate: bool = True) -> xr.DataArray:
        """
        Get timeseries output for a specific mesh and variable.

        Args:
            hdf_path (h5py.File): Open HDF file object.
            mesh_name (str): Name of the mesh.
            var (str): Variable name to retrieve.
            truncate (bool): Whether to truncate the output to remove trailing zeros (default True).

        Returns:
            xr.DataArray: **Single variable time series**.
                Internal implementation of get_mesh_timeseries().

                Returns DataArray (not Dataset) because:
                    - Only ONE variable being extracted
                    - No need for Dataset overhead
                    - Direct array access for plotting/analysis

                Structure:
                    - Data: 2D array (time × cell/face)
                    - Dimensions: time, cell_id/face_id
                    - Attributes: units, mesh_name, variable

        Raises:
            ValueError: If the specified path is not found in the HDF file or if there's an error processing the data.
        """
        try:
            path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, var)
            
            if path not in hdf_path:
                raise ValueError(f"Path {path} not found in HDF file")

            dataset = hdf_path[path]
            id_dim = HdfResultsMesh._mesh_series_id_dim(hdf_path, mesh_name, dataset)
            values = read_dataset(dataset)
            units = HdfResultsMesh._decode_hdf_attr(
                read_attr(dataset, "Units", "")
            )
            
            # Get start time and timesteps
            start_time = HdfBase.get_simulation_start_time(hdf_path)
            # Updated to use the new function name from HdfUtils
            timesteps = HdfUtils.convert_timesteps_to_datetimes(
                np.array(read_typed(hdf_path["Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/Time"], slice(None))),
                start_time
            )

            if truncate:
                non_zero = np.nonzero(values)[0]
                if len(non_zero) > 0:
                    start, end = non_zero[0], non_zero[-1] + 1
                    values = values[start:end]
                    timesteps = timesteps[start:end]

            dims = ["time", id_dim] if values.ndim == 2 else ["time"]
            coords = {"time": timesteps}
            if values.ndim == 2:
                coords[id_dim] = np.arange(values.shape[1])

            return xr.DataArray(
                values,
                coords=coords,
                dims=dims,
                attrs={"units": units, "mesh_name": mesh_name, "variable": var},
            )
        except (OptionalDependencyError, MeshSeriesAvailabilityError):
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_mesh_timeseries_output: {str(e)}")
            raise ValueError(f"Failed to get timeseries output: {str(e)}")


    @staticmethod
    def _get_mesh_timeseries_output_values_units(hdf_path: h5py.File, mesh_name: str, var: str) -> Tuple[np.ndarray, str]:
        """
        Get the mesh timeseries output values and units for a specific variable from the HDF file.

        Args:
            hdf_path (h5py.File): Open HDF file object.
            mesh_name (str): Name of the mesh.
            var (str): Variable name to retrieve.

        Returns:
            Tuple[np.ndarray, str]: A tuple containing the output values and units.
        """
        path = HdfResultsMesh._get_mesh_timeseries_output_path(mesh_name, var)
        group = hdf_path[path]
        values = read_dataset(group)
        units = HdfResultsMesh._decode_hdf_attr(read_attr(group, "Units", None))
        return values, units

    @staticmethod
    def _decode_hdf_attr(value: object) -> str:
        """Decode optional HDF string attributes to plain strings."""
        if value is None:
            return ""
        if isinstance(value, (bytes, np.bytes_)):
            return value.decode("utf-8")
        if isinstance(value, np.ndarray):
            if value.size == 0:
                return ""
            return HdfResultsMesh._decode_hdf_attr(value.flat[0])
        return str(value)

    @staticmethod
    def _mesh_data_var_name(variable: str) -> str:
        """Normalize HDF output variable names for xarray Dataset keys."""
        return (
            variable.lower()
            .replace("'", "")
            .replace("/", "_")
            .replace("-", "_")
            .replace(" ", "_")
        )


    @staticmethod
    def _physical_cell_counts(hdf_file: h5py.File) -> Dict[str, int]:
        """Return each 2D flow area's physical (non-ghost) cell count by name.

        HEC-RAS cell result arrays have one column per entry in ``Cells Center
        Coordinate``: the physical cells, followed by ghost cells outside the
        perimeter. ``Geometry/2D Flow Areas/Attributes`` ``Cell Count`` is the
        physical count, so cell IDs at or above it are ghost cells.
        """
        return HdfMesh._physical_cell_counts(hdf_file)

    @staticmethod
    def _physical_cell_counts_from_path(hdf_path: Union[str, Path]) -> Dict[str, int]:
        """Read physical cell counts from an HDF path."""
        with h5py.File(hdf_path, "r") as hdf_file:
            return HdfMesh._physical_cell_counts(hdf_file)

    @staticmethod
    def _physical_cell_count(
        counts: Dict[str, int],
        mesh_name: str,
        include_ghost_cells: bool,
    ) -> Optional[int]:
        """Return a mesh's physical cell count, or None when it is not recorded.

        Without ``Cell Count`` ghost cells cannot be identified, so every cell is
        kept. A ghost-free request logs that once per mesh.
        """
        cell_count = counts.get(mesh_name)
        if cell_count is None and not include_ghost_cells:
            if mesh_name not in _UNKNOWN_CELL_COUNT_WARNED:
                _UNKNOWN_CELL_COUNT_WARNED.add(mesh_name)
                logger.warning(
                    "Mesh '%s' has no 'Cell Count' in Geometry/2D Flow Areas/"
                    "Attributes, so ghost cells cannot be identified; all "
                    "cells are returned.",
                    mesh_name,
                )
        return cell_count

    @staticmethod
    def _flag_ghost_cell_rows(
        frame: pd.DataFrame,
        mesh_name: str,
        counts: Dict[str, int],
        include_ghost_cells: bool,
    ) -> pd.DataFrame:
        """Add ``is_ghost_cell`` to one mesh's cell rows and optionally drop ghosts."""
        cell_count = HdfResultsMesh._physical_cell_count(
            counts, mesh_name, include_ghost_cells
        )
        if cell_count is None:
            frame["is_ghost_cell"] = False
        else:
            frame["is_ghost_cell"] = frame["cell_id"].to_numpy() >= cell_count
        if "geometry" in frame.columns:
            # Keep geometry as the last column, as in the other mesh results.
            frame = frame[[c for c in frame.columns if c != "geometry"] + ["geometry"]]
        if not include_ghost_cells and cell_count is not None:
            frame = frame.loc[~frame["is_ghost_cell"]].reset_index(drop=True)
        return frame

    @staticmethod
    def _flag_ghost_cell_coord(
        data: Union[xr.DataArray, xr.Dataset],
        cell_count: Optional[int],
    ) -> Union[xr.DataArray, xr.Dataset]:
        """Attach an ``is_ghost_cell`` coordinate along ``cell_id`` when known."""
        if cell_count is None or "cell_id" not in data.dims:
            return data
        return data.assign_coords(
            is_ghost_cell=("cell_id", data["cell_id"].values >= cell_count)
        )

    @staticmethod
    def _physical_spatial_selection(
        spatial_selection: Selection,
        cell_count: int,
    ) -> Selection:
        """Restrict a cell selection to physical cells.

        Non-negative positions are source ``cell_id`` values, which coincide
        for physical cells. Negative positions count back from the last
        physical cell.
        """
        if spatial_selection is None:
            return slice(0, cell_count)
        if isinstance(spatial_selection, slice):
            if spatial_selection.step is not None and spatial_selection.step <= 0:
                return spatial_selection  # HdfResultView reports the error
            start, stop, step = spatial_selection.indices(cell_count)
            return slice(start, stop, step)
        index = operator.index(spatial_selection)
        if index < 0:
            index += cell_count
            if index < 0:
                raise IndexError(
                    f"Cell selection {spatial_selection} is outside the "
                    f"{cell_count} physical cells"
                )
            return index
        if index >= cell_count:
            raise ValueError(
                f"Cell {index} is a ghost cell (physical cells are 0-"
                f"{cell_count - 1}); pass include_ghost_cells=True to read it"
            )
        return index

    @staticmethod
    def _get_available_meshes(hdf_path: h5py.File) -> List[str]:
        """
        Get the names of all available meshes in the HDF file.

        Args:
            hdf_path (h5py.File): Open HDF file object.

        Returns:
            List[str]: A list of mesh names.
        """
        return HdfMesh.get_mesh_area_names(hdf_path)

    @staticmethod
    def _get_mesh_summary_values_output(
        hdf_file: h5py.File,
        var: str,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        typed: bool = False,
    ) -> pd.DataFrame:
        """Read summary values from an open HDF without building geometry.

        Cell rows carry ``is_ghost_cell``; ``include_ghost_cells=False`` drops
        the ghost rows. Face rows are unaffected. ``typed=True`` returns the
        typed table layout: ``mesh_name`` as pandas ``str``/``string`` (no object
        columns); identifiers are ``int64`` and values keep the stored dtype
        in both layouts.
        """
        start_time = HdfBase.get_simulation_start_time(hdf_file)
        mesh_names = HdfMesh._mesh_area_names(hdf_file)
        if not mesh_names:
            logger.debug("No 2D Flow Areas found in HDF file")
            return pd.DataFrame()
        cell_counts = HdfResultsMesh._physical_cell_counts(hdf_file)

        frames = []
        combined_attrs = {}
        for mesh_name in mesh_names:
            try:
                group = HdfResultsMesh.get_mesh_summary_output_group(
                    hdf_file,
                    mesh_name,
                    var,
                )
            except ValueError:
                logger.debug(
                    "Variable %r not present for mesh %r; skipping",
                    var,
                    mesh_name,
                )
                continue

            data = read_dataset(group)
            id_column = "face_id" if "Face" in var else "cell_id"
            value_column = var.lower().replace(" ", "_")
            if data.ndim == 2 and data.shape[0] == 2:
                frame = pd.DataFrame({
                    "mesh_name": HdfUtils._repeat_text(mesh_name, data.shape[1]),
                    id_column: range(data.shape[1]),
                    value_column: data[0, :],
                    f"{value_column}_time": (
                        HdfUtils.convert_timesteps_to_datetimes(
                            data[1, :],
                            start_time,
                            time_unit="days",
                            round_to=round_to,
                        )
                    ),
                })
            elif data.ndim == 1:
                frame = pd.DataFrame({
                    "mesh_name": HdfUtils._repeat_text(mesh_name, len(data)),
                    id_column: range(len(data)),
                    value_column: data,
                })
            else:
                raise ValueError(
                    f"Unexpected data shape for {var} in {mesh_name}: {data.shape}"
                )
            if id_column == "cell_id":
                frame = HdfResultsMesh._flag_ghost_cell_rows(
                    frame, mesh_name, cell_counts, include_ghost_cells
                )

            frame.attrs["mesh_name"] = mesh_name
            for attr_name, attr_value in read_attrs(group).items():
                if isinstance(attr_value, bytes):
                    decoded_value = attr_value.decode("utf-8")
                elif isinstance(attr_value, np.ndarray):
                    if attr_value.dtype.kind in {"S", "a"}:
                        decoded_value = [
                            value.decode("utf-8")
                            if isinstance(value, bytes)
                            else value
                            for value in attr_value
                        ]
                    else:
                        decoded_value = attr_value.tolist()
                else:
                    decoded_value = attr_value
                frame.attrs[attr_name] = decoded_value

            for key, value in frame.attrs.items():
                if key not in combined_attrs:
                    combined_attrs[key] = value
                elif combined_attrs[key] != value:
                    combined_attrs[key] = (
                        f"Multiple values: {combined_attrs[key]}, {value}"
                    )
            frames.append(frame)

        if not frames:
            return pd.DataFrame()
        result = pd.concat(frames, ignore_index=True)
        if typed:
            result["mesh_name"] = result["mesh_name"].astype(HdfUtils._TEXT_DTYPE)
        result.attrs.update(combined_attrs)
        return result

    
    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_mesh_summary_output(
        hdf_file: h5py.File,
        var: str,
        round_to: str = "100ms",
        include_ghost_cells: bool = False,
        *,
        include_geometry: bool = True,
    ) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
        """
        Get the summary output data for a given variable from the HDF file.

        Parameters
        ----------
        hdf_path : h5py.File
            Open HDF file object.
        var : str
            The summary output variable to retrieve.
        round_to : str, optional
            The time unit to round the datetimes to. Default is "100ms".
        include_ghost_cells : bool, optional
            Cell results include an ``is_ghost_cell`` column. HEC-RAS writes
            values for ghost cells outside the mesh perimeter after the
            physical cells. Default False drops those rows; pass True to
            keep them.
        include_geometry : bool, optional, keyword-only
            Default True is the **convenient** output: a GeoDataFrame with a
            cell-center point (cell variables) or face line (face variables)
            on every row. The geometry is built from packed coordinate
            buffers in one vectorized Shapely call (natively, where the
            engine proves the layout), but it is still most of the call.
            False is the **fast** output: the typed table described in
            Returns, read straight from the stored arrays without building
            geometry (no GeoPandas/Shapely). Use it when you only need the
            values, or when you read several results of one model: read the
            geometry once with :meth:`HdfMesh.get_mesh_cell_faces` or
            :meth:`HdfMesh.get_mesh_cell_points` and join each table to it on
            ``["mesh_name", "face_id"]`` or ``["mesh_name", "cell_id"]``.

        Returns
        -------
        gpd.GeoDataFrame or pd.DataFrame
            A GeoDataFrame containing the summary output data with decoded attributes as metadata.
            Returns empty GeoDataFrame if variable is not found.

            With ``include_geometry=False``: a DataFrame with the same rows,
            order, columns (except ``geometry``), values and ``attrs``.
            ``mesh_name`` is pandas ``str``/``string``; ``cell_id``/``face_id`` are
            ``int64`` keys; the value column keeps the stored dtype; the
            ``*_time`` column is ``datetime64``; ``is_ghost_cell`` is
            ``bool``. Join geometry on ``(mesh_name, face_id)`` from
            :meth:`HdfMesh.get_mesh_cell_faces`, or on ``(mesh_name, cell_id)``
            from :meth:`HdfMesh.get_mesh_cell_points` (``x``/``y`` columns with
            ``include_geometry=False``). Returns an empty DataFrame if the
            variable is not found.

        Examples
        --------
        Read the face lines once, then join any number of face results:

        >>> faces = HdfMesh.get_mesh_cell_faces(plan_hdf)
        >>> vmax = HdfResultsMesh.get_mesh_max_face_v(plan_hdf, include_geometry=False)
        >>> located = faces.merge(vmax, on=["mesh_name", "face_id"])  # GeoDataFrame
        """
        if not include_geometry:
            try:
                return HdfResultsMesh._get_mesh_summary_values_output(
                    hdf_file, var, round_to, include_ghost_cells, typed=True
                )
            except Exception as e:
                reraise_required(e)
                logger.error(f"Error processing summary output data: {e}")
                raise ValueError(f"Error processing summary output data: {e}")
        GeoDataFrame = gpd.GeoDataFrame  # Fail fast with the install command.
        try:
            values = HdfResultsMesh._get_mesh_summary_values_output(
                hdf_file,
                var,
                round_to,
                include_ghost_cells,
            )
            if values.empty:
                return GeoDataFrame()

            attrs = dict(values.attrs)
            if "Face" in var:
                geometry = HdfMesh.get_mesh_cell_faces(hdf_file)
                id_column = "face_id"
            else:
                geometry = HdfMesh.get_mesh_cell_points(hdf_file)
                id_column = "cell_id"
            if not geometry.empty:
                rows = HdfResultsMesh._geometry_rows(values, geometry, id_column)
                if rows is not None:
                    # Same rows, values and geometry as the left merge below,
                    # without hashing the keys.
                    values = values.reset_index(drop=True)
                    values["geometry"] = geometry["geometry"].array.take(rows)
                else:
                    values = values.merge(
                        geometry[["mesh_name", id_column, "geometry"]],
                        on=["mesh_name", id_column],
                        how="left",
                    )
            else:
                values["geometry"] = None

            result = GeoDataFrame(values, geometry="geometry")
            crs = HdfBase.get_projection(hdf_file)
            if crs:
                result.set_crs(HdfUtils._to_crs(crs), inplace=True)
            result.attrs.update(attrs)
            logger.debug("Processed %s rows of summary output data", len(result))
            return result
        
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error processing summary output data: {e}")
            raise ValueError(f"Error processing summary output data: {e}")

    @staticmethod
    def _geometry_rows(values: pd.DataFrame, geometry, id_column: str) -> Optional[np.ndarray]:
        """Geometry row of every value row, or None to use the key merge.

        A left merge on ``(mesh_name, id)`` keeps the value rows in order and
        takes the single geometry row with the same key. When the geometry
        frame is, per mesh, one contiguous block with IDs ``0..n-1`` (as the
        mesh geometry readers build it), that row is the block start plus the
        ID. Every value key must be found; anything else returns None.
        """
        right_names = geometry["mesh_name"].to_numpy()
        right_ids = geometry[id_column].to_numpy()
        left_names = values["mesh_name"].to_numpy()
        left_ids = values[id_column].to_numpy()
        if (right_ids.dtype.kind not in "iu" or left_ids.dtype.kind not in "iu"
                or right_names.dtype != object or left_names.dtype != object
                or not len(right_names) or not len(left_names)):
            return None
        starts = np.flatnonzero(np.r_[True, right_names[1:] != right_names[:-1]])
        block_names = right_names[starts]
        if not all(type(name) is str for name in block_names) or len(set(block_names)) != len(block_names):
            return None
        sizes = np.diff(np.r_[starts, len(right_names)])
        expected = np.arange(len(right_ids)) - np.repeat(starts, sizes)
        if not np.array_equal(right_ids, expected):
            return None
        block = {name: index for index, name in enumerate(block_names)}
        left_starts = np.flatnonzero(np.r_[True, left_names[1:] != left_names[:-1]])
        left_sizes = np.diff(np.r_[left_starts, len(left_names)])
        indices = []
        for name in left_names[left_starts]:
            if type(name) is not str or name not in block:
                return None
            indices.append(block[name])
        indices = np.repeat(np.asarray(indices, dtype=np.int64), left_sizes)
        ids = left_ids.astype(np.int64, copy=False)
        if (ids < 0).any() or (ids >= sizes[indices]).any():
            return None
        return starts[indices] + ids

    @staticmethod
    def get_mesh_summary_output_group(hdf_file: h5py.File, mesh_name: str, var: str) -> Union[h5py.Group, h5py.Dataset]:
        """
        Return the HDF group for a given mesh and summary output variable.

        Args:
            hdf_file (h5py.File): Open HDF file object.
            mesh_name (str): Name of the mesh.
            var (str): Name of the summary output variable.

        Returns:
            Union[h5py.Group, h5py.Dataset]: The HDF group or dataset for the specified mesh and variable.

        Raises:
            ValueError: If the specified group or dataset is not found in the HDF file.
        """
        output_path = f"Results/Unsteady/Output/Output Blocks/Base Output/Summary Output/2D Flow Areas/{mesh_name}/{var}"
        output_item = hdf_file.get(output_path)
        if output_item is None:
            raise ValueError(f"Dataset not found at path '{output_path}'")
        return output_item

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_boundary_conditions_timeseries(hdf_path: Path) -> xr.Dataset:
        """
        Get timeseries output for all boundary conditions as a single combined xarray Dataset.

        Args:
            hdf_path (Path): Path to the HDF file.

        Returns:
            xr.Dataset: **Multiple variables with shared structure**.
                Use Dataset when returning MULTIPLE variables that share common dimensions.

                Data variables:
                    - stage: Water surface elevation at each BC
                    - flow: Flow at each BC
                    - flow_per_face: Flow distribution across faces (3D)
                    - stage_per_face: Stage distribution across faces (3D)

                Dimensions:
                    - time: Timestamps
                    - bc_name: Boundary condition names
                    - face_id: Face IDs (for per-face variables)

                Coordinates:
                    Metadata from HDF attributes (BC types, locations, etc.).
                    Ordinary metadata retains its legacy lowercase spelling,
                    including spaces. HEC-RAS ``Flow`` and ``Stage`` attributes
                    are exposed as ``flow_units`` and ``stage_units`` so they
                    cannot replace the same-named hydrograph variables. ``2D
                    Area`` remains available as legacy ``2d area`` and also as
                    the additive ``area_2d`` alias. Canonical names are assigned
                    before ordinary metadata, independent of HDF attribute
                    order. A metadata name that conflicts with a data variable,
                    structural coordinate, or canonical alias receives a
                    deterministic ``bc_`` prefix.

                When to use: Boundary condition analysis across model.
                All BCs combined in single Dataset for easy comparison.

        Example:
            >>> bc_data = HdfResultsMesh.get_boundary_conditions_timeseries(hdf_path)
            >>> print(bc_data)
            >>> # Plot flow for all boundary conditions
            >>> bc_data.flow.plot(x='time', hue='bc_name')
            >>> # Extract data for a specific boundary condition
            >>> upstream_data = bc_data.sel(bc_name='Upstream Inflow')
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Get the base path and check if boundary conditions exist
                base_path = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
                bc_base_path = f"{base_path}/Boundary Conditions"
                
                if bc_base_path not in hdf_file:
                    logger.warning("No boundary conditions found in HDF file")
                    return xr.Dataset()
                
                # Get timestamps
                start_time = HdfBase.get_simulation_start_time(hdf_file)
                time_data = read_typed(hdf_file[f"{base_path}/Time"], slice(None))
                timestamps = HdfUtils.convert_timesteps_to_datetimes(time_data, start_time)
                
                # Get all boundary condition names (excluding those with " - Flow per Face" or " - Stage per Face" suffix)
                bc_names = [name for name in hdf_file[bc_base_path].keys() 
                        if " - Flow per Face" not in name and " - Stage per Face" not in name]
                
                if not bc_names:
                    logger.warning("No boundary conditions found in HDF file")
                    return xr.Dataset()
                
                # Initialize arrays for main stage and flow data
                num_timesteps = len(timestamps)
                num_bcs = len(bc_names)
                
                stage_data = np.full((num_timesteps, num_bcs), np.nan)
                flow_data = np.full((num_timesteps, num_bcs), np.nan)
                
                # Dictionary to store face-specific data
                face_data = {
                    'flow_per_face': {},
                    'stage_per_face': {}
                }
                
                # Extract metadata from all boundary conditions
                bc_metadata = {}
                
                # Process each boundary condition
                for bc_idx, bc_name in enumerate(bc_names):
                    bc_path = f"{bc_base_path}/{bc_name}"
                    
                    try:
                        # Extract main boundary data
                        bc_data = read_typed(hdf_file[bc_path], slice(None))
                        bc_attrs = read_attrs(hdf_file[bc_path])
                        
                        # Store metadata
                        bc_metadata[bc_name] = {
                            k: v.decode('utf-8') if isinstance(v, bytes) else v 
                            for k, v in bc_attrs.items()
                        }
                        
                        # Get column indices for Stage and Flow
                        if 'Columns' in bc_attrs:
                            columns = [col.decode('utf-8') if isinstance(col, bytes) else col 
                                    for col in bc_attrs['Columns']]
                            
                            stage_idx = columns.index('Stage') if 'Stage' in columns else None
                            flow_idx = columns.index('Flow') if 'Flow' in columns else None
                            
                            if stage_idx is not None:
                                stage_data[:, bc_idx] = bc_data[:, stage_idx]
                            if flow_idx is not None:
                                flow_data[:, bc_idx] = bc_data[:, flow_idx]
                        
                        # Extract Flow per Face data
                        flow_face_path = f"{bc_path} - Flow per Face"
                        if flow_face_path in hdf_file:
                            flow_face_data = read_typed(hdf_file[flow_face_path], slice(None))
                            flow_face_attrs = read_attrs(hdf_file[flow_face_path])
                            
                            # Get face IDs
                            face_ids = flow_face_attrs.get('Faces', [])
                            if isinstance(face_ids, np.ndarray):
                                face_ids = face_ids.tolist()
                            else:
                                face_ids = list(range(flow_face_data.shape[1]))
                            
                            face_data['flow_per_face'][bc_name] = {
                                'data': flow_face_data,
                                'faces': face_ids,
                                'attrs': {
                                    k: v.decode('utf-8') if isinstance(v, bytes) else v 
                                    for k, v in flow_face_attrs.items()
                                }
                            }
                        
                        # Extract Stage per Face data
                        stage_face_path = f"{bc_path} - Stage per Face"
                        if stage_face_path in hdf_file:
                            stage_face_data = read_typed(hdf_file[stage_face_path], slice(None))
                            stage_face_attrs = read_attrs(hdf_file[stage_face_path])
                            
                            # Get face IDs
                            face_ids = stage_face_attrs.get('Faces', [])
                            if isinstance(face_ids, np.ndarray):
                                face_ids = face_ids.tolist()
                            else:
                                face_ids = list(range(stage_face_data.shape[1]))
                            
                            face_data['stage_per_face'][bc_name] = {
                                'data': stage_face_data,
                                'faces': face_ids,
                                'attrs': {
                                    k: v.decode('utf-8') if isinstance(v, bytes) else v 
                                    for k, v in stage_face_attrs.items()
                                }
                            }
                    
                    except OptionalDependencyError:
                        raise
                    except Exception as e:
                        reraise_required(e)
                        logger.warning(f"Error processing boundary condition '{bc_name}': {str(e)}")
                        continue
                
                # Create base dataset with stage and flow data
                ds = xr.Dataset(
                    data_vars={
                        'stage': xr.DataArray(
                            stage_data,
                            dims=['time', 'bc_name'],
                            coords={
                                'time': timestamps,
                                'bc_name': bc_names
                            },
                            attrs={'description': 'Water surface elevation at boundary condition'}
                        ),
                        'flow': xr.DataArray(
                            flow_data,
                            dims=['time', 'bc_name'],
                            coords={
                                'time': timestamps,
                                'bc_name': bc_names
                            },
                            attrs={'description': 'Flow at boundary condition'}
                        )
                    },
                    attrs={
                        'source': 'HEC-RAS HDF Boundary Conditions',
                        'start_time': start_time
                    }
                )
                
                # Give canonical HEC-RAS metadata fixed ownership before
                # allocating ordinary attributes. This makes the result
                # independent of the HDF attribute iteration order.
                canonical_names = {
                    "Stage": "stage_units",
                    "Flow": "flow_units",
                    "2D Area": "area_2d",
                }
                reserved_names = {
                    "stage",
                    "flow",
                    "flow_per_face",
                    "stage_per_face",
                    "time",
                    "bc_name",
                    "face_id",
                    "stage_units",
                    "flow_units",
                    "area_2d",
                }

                metadata_keys = [
                    key
                    for key in bc_metadata[bc_names[0]]
                    if key != "Columns"
                ]

                for key, coordinate_name in canonical_names.items():
                    if key not in metadata_keys:
                        continue
                    try:
                        values = [
                            bc_metadata[bc].get(key, "") for bc in bc_names
                        ]
                        ds = ds.assign_coords(
                            {coordinate_name: ("bc_name", values)}
                        )
                        if key == "2D Area":
                            ds = ds.assign_coords(
                                {"2d area": ("bc_name", values)}
                            )
                    except OptionalDependencyError:
                        raise
                    except Exception as e:
                        reraise_required(e)
                        logger.debug(
                            "Could not add canonical metadata coordinate "
                            f"'{key}': {str(e)}"
                        )

                ordinary_keys = [
                    key for key in metadata_keys if key not in canonical_names
                ]
                ordinary_keys.sort(
                    key=lambda key: (
                        str(key).lower() not in reserved_names,
                        str(key).lower(),
                        str(key),
                    )
                )
                for key in ordinary_keys:
                    try:
                        values = [
                            bc_metadata[bc].get(key, "") for bc in bc_names
                        ]
                        coordinate_name = str(key).lower()
                        while (
                            coordinate_name in reserved_names
                            or coordinate_name in ds.variables
                        ):
                            coordinate_name = f"bc_{coordinate_name}"
                        ds = ds.assign_coords(
                            {coordinate_name: ("bc_name", values)}
                        )
                    except OptionalDependencyError:
                        raise
                    except Exception as e:
                        reraise_required(e)
                        logger.debug(
                            f"Could not add metadata coordinate '{key}': "
                            f"{str(e)}"
                        )
                
                # Add face-specific data variables if available
                if face_data['flow_per_face']:
                    # First determine the maximum number of faces across all BCs
                    all_flow_faces = set()
                    for bc_name in face_data['flow_per_face']:
                        all_flow_faces.update(face_data['flow_per_face'][bc_name]['faces'])
                    
                    # Create a merged array with NaN values for missing faces
                    all_flow_faces = sorted(list(all_flow_faces))
                    flow_face_data = np.full((num_timesteps, num_bcs, len(all_flow_faces)), np.nan)
                    
                    # Fill in the data where available
                    for bc_idx, bc_name in enumerate(bc_names):
                        if bc_name in face_data['flow_per_face']:
                            bc_faces = face_data['flow_per_face'][bc_name]['faces']
                            bc_data = face_data['flow_per_face'][bc_name]['data']
                            
                            for face_idx, face_id in enumerate(bc_faces):
                                if face_id in all_flow_faces:
                                    target_idx = all_flow_faces.index(face_id)
                                    flow_face_data[:, bc_idx, target_idx] = bc_data[:, face_idx]
                    
                    # Add to the dataset
                    ds['flow_per_face'] = xr.DataArray(
                        flow_face_data,
                        dims=['time', 'bc_name', 'face_id'],
                        coords={
                            'time': timestamps,
                            'bc_name': bc_names,
                            'face_id': all_flow_faces
                        },
                        attrs={'description': 'Flow per face at boundary condition'}
                    )
                
                # Similar approach for stage per face
                if face_data['stage_per_face']:
                    all_stage_faces = set()
                    for bc_name in face_data['stage_per_face']:
                        all_stage_faces.update(face_data['stage_per_face'][bc_name]['faces'])
                    
                    all_stage_faces = sorted(list(all_stage_faces))
                    stage_face_data = np.full((num_timesteps, num_bcs, len(all_stage_faces)), np.nan)
                    
                    for bc_idx, bc_name in enumerate(bc_names):
                        if bc_name in face_data['stage_per_face']:
                            bc_faces = face_data['stage_per_face'][bc_name]['faces']
                            bc_data = face_data['stage_per_face'][bc_name]['data']
                            
                            for face_idx, face_id in enumerate(bc_faces):
                                if face_id in all_stage_faces:
                                    target_idx = all_stage_faces.index(face_id)
                                    stage_face_data[:, bc_idx, target_idx] = bc_data[:, face_idx]
                    
                    ds['stage_per_face'] = xr.DataArray(
                        stage_face_data,
                        dims=['time', 'bc_name', 'face_id'],
                        coords={
                            'time': timestamps,
                            'bc_name': bc_names,
                            'face_id': all_stage_faces
                        },
                        attrs={'description': 'Water surface elevation per face at boundary condition'}
                    )
                
                return ds
                
        except OptionalDependencyError:
            raise
        except Exception as e:
            reraise_required(e)
            logger.error(f"Error getting all boundary conditions timeseries: {str(e)}")
            return xr.Dataset()

    @staticmethod
    @log_call
    def write_cell_subset(
        parent_plan_hdf: Union[str, Path, int],
        child_plan_hdf: Union[str, Path],
        parent_cell_ids: Union[Sequence[int], np.ndarray],
        mesh_name: str,
        *,
        output_rows: Optional[Union[Sequence[int], np.ndarray]] = None,
        overwrite: bool = False,
        ras_object=None,
    ) -> "MeshResultsSubset":
        """Write a mapping-only child plan HDF that keeps exact parent cells.

        The child holds one 2D area made of the selected physical parent cells
        with their faces and facepoints unchanged, and one ghost cell per new
        perimeter face. Topology comes from the builder used by
        ``GeomMesh.apply_cell_subset``, so child cell and face IDs match an
        exact-subset child geometry built from the same parent cell IDs.

        Results are optional. When the parent has them, 2D time series are
        copied for ``output_rows`` and summary maxima/minima are copied whole.
        Ghost cells take the value of the dropped parent neighbour across the
        cut. Face results measured along the face normal are negated on faces
        whose orientation was reversed; unclassified face datasets are left
        out when any face is reversed. Meteorology, boundary condition lines,
        1D, storage area and structure elements, other 2D areas,
        infiltration/land cover tables and solver diagnostics are left out and
        listed in ``dropped``. Event Conditions other than Meteorology are
        copied unchanged.

        The child is for stored-map generation and review only; it is not a
        simulation input and establishes no hydraulic validity. Qualified for
        HEC-RAS 6.6 plan HDFs.

        Args:
            parent_plan_hdf: Read-only HEC-RAS 6.6 plan HDF (``.p##.hdf``),
                or a plan number (``2``, ``"02"`` or ``"p02"``) resolved through
                ``ras_object.plan_df``.
            child_plan_hdf: New child plan HDF path; its folder must exist.
            parent_cell_ids: Explicit zero-based physical parent cell IDs. The
                selection must form one region without holes or pinch points;
                it is never expanded or repaired.
            mesh_name: Exact parent 2D area name.
            output_rows: Zero-based rows of the parent ``Unsteady Time Series``
                to keep, in the given order. ``None`` keeps every row.
            overwrite: Replace an existing child file.
            ras_object: Project used to resolve a plan number. Defaults to the
                global ``ras``. Not used when a path is given.

        Returns:
            MeshResultsSubset with parent and child hashes, counts, the
            child-to-parent cell/face index arrays, reversed faces, the CCW
            perimeter ring and the dropped HDF paths. ``to_dict()`` gives a
            ``ras-mesh-results-subset/v1`` record without the index arrays.

        Raises:
            ValueError: Unsupported parent file, version, area, selection or rows.
            FileExistsError: The child exists and ``overwrite`` is False.
            RuntimeError: Readback fails or the parent changes while writing.

        Example:
            >>> sub = HdfResultsMesh.write_cell_subset(
            ...     "parent/Model.p02.hdf", "child/Model.p02.hdf",
            ...     parent_cell_ids=ids, mesh_name="Area", output_rows=[198, 201])
            >>> sub.to_dict()["physical_cell_count"]
        """
        from ._results_subset import _write_cell_subset_results

        if isinstance(parent_plan_hdf, (int, np.integer)) or (
            isinstance(parent_plan_hdf, str)
            and re.fullmatch(r"p?\d{1,2}", parent_plan_hdf.strip(), re.IGNORECASE)
        ):
            parent_plan_hdf = HdfResultsMesh._resolve_plan_number_hdf(
                parent_plan_hdf, ras_object
            )

        return _write_cell_subset_results(
            parent_plan_hdf,
            child_plan_hdf,
            parent_cell_ids,
            mesh_name,
            output_rows,
            overwrite,
        )

    @staticmethod
    def _resolve_plan_number_hdf(plan_number, ras_object=None) -> Path:
        """Resolve a plan number to its results HDF through ``plan_df``."""
        from ..RasPrj import ras as global_ras

        ras_obj = ras_object or global_ras
        ras_obj.check_initialized()
        number = int(str(plan_number).strip().lower().lstrip("p"))
        plan_df = ras_obj.plan_df
        rows = plan_df[plan_df["plan_number"].astype(str).str.lstrip("0") == str(number)]
        if rows.empty:
            raise ValueError(f"Plan {plan_number!r} not found in plan_df")
        hdf_path = rows.iloc[0].get("HDF_Results_Path")
        if hdf_path is None or pd.isna(hdf_path):
            raise FileNotFoundError(f"Plan {plan_number!r} has no results HDF")
        return Path(str(hdf_path))
