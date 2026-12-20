"""Read Ras8 result files without HEC software.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta (see
``Ras8Install.SUPPORTED_BUILD``). Older builds are not supported.

A Ras8 result ``.h5`` is self-contained: it carries a copy of the plan
(``Plan Data``), geometry (``Geometry``), and boundary conditions beside
``Results``. HEC does not document this layout; these readers follow what
the supported build writes and raise :class:`Ras8ResultLayoutError` on
anything else. The layout read on 0.1.0.5048:

- ``Results/Compute Summary`` attributes: success, durations, compute log.
- ``Results/Output Blocks/<block>/Time``: days from the plan's
  ``Compute Start Time`` (.NET ticks in ``Plan Data``).
- ``Results/Output Blocks/<block>/2D Flow Areas/<area>/Cell Depth`` and
  ``Face Velocity``: (time, cell) and (time, face) arrays.
- ``Results/Output Blocks/<block>/Summary/Cell Statistics``: per-cell
  statistics named by its ``Row Value`` attribute (``Cell Max Depth``).
- ``Results/Output Blocks/<block>/Culverts/Face Flow`` and ``Face Velocity``:
  one column per row of ``Geometry/Culverts/Barrels/Attributes``.
- ``Geometry/2D Flow Areas/<area>``: ``Cell Coordinates``, ``Face Data``
  ``[CellA, CellB, FpA, FpB]`` (``CellB = -1`` outside the perimeter),
  ``Node Coordinates`` (facepoints), ``Face Internal Points`` (endpoints
  excluded), and ``Property Tables/Cell|Face Minimum Elevation``.

Water surface is not stored; :meth:`Ras8Results.get_mesh_timeseries`
derives it as cell depth plus cell minimum elevation, so a dry cell reports
its minimum elevation.

Geometry columns need the optional ``geopandas`` and ``shapely`` packages;
pass ``include_geometry=False`` to get plain DataFrames.

Reads go through ras-commander's native HDF engine (``ras_commander.fast_hdf``)
with h5py as the reference, the same policy as the ``Hdf*`` classes:
``RAS_COMMANDER_FAST_HDF`` selects ``auto`` (native, falling back to h5py on any
refusal), ``h5py``, or ``native`` (refusals raise ``FastHdfError``). Maxima use
the shared bounded reduction (``ras_commander.fast_results``): values reduce
as ``float32``, NaN and infinity are missing samples (maximum NaN, time NaT),
and ties keep the first output time. Engine 0.5.2 and later read everything natively,
including the culvert barrel table, face lines and velocity-magnitude maxima;
with an older engine those fall back to h5py and Python (``auto``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

import h5py
import numpy as np
import pandas as pd

from .. import fast_hdf, fast_results
from ..Decorators import log_call
from ..LoggingConfig import get_logger

logger = get_logger(__name__)

ResultInput = Union[str, Path, object]

BASE_BLOCK = "Base Output"
# .NET ticks (100 ns since 0001-01-01) at the Unix epoch. Converting relative to
# 1970 keeps the arithmetic inside pandas 2 nanosecond Timestamps.
_UNIX_EPOCH_TICKS = 621355968000000000

#: Public variable name -> (stored dataset, element kind). ``water_surface`` is derived.
MESH_VARIABLES = {
    "depth": ("Cell Depth", "cell"),
    "water_surface": ("Cell Depth", "cell"),
    "velocity": ("Face Velocity", "face"),
}
CULVERT_VARIABLES = {"flow": "Face Flow", "velocity": "Face Velocity"}

CELL_COLUMNS = ["flow_area", "cell_id", "x", "y", "min_elevation"]
FACE_COLUMNS = ["flow_area", "face_id", "cell_a", "cell_b", "min_elevation"]
MAX_COLUMNS = ["flow_area", "element_id", "max_value", "max_time"]


class Ras8ResultLayoutError(ValueError):
    """The result file does not have the layout the supported build writes."""


def _text(value) -> str:
    if isinstance(value, (bytes, np.bytes_)):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def _read(dataset: h5py.Dataset, selection=None) -> np.ndarray:
    """Read a numeric dataset exactly as h5py would, through the native engine."""
    return fast_hdf.read_dataset(dataset, selection)


def _table(dataset: h5py.Dataset) -> np.ndarray:
    """Read a compound table exactly as h5py would, through the typed engine route."""
    return fast_hdf.read_typed(dataset)


def _attrs(obj) -> dict:
    return fast_hdf.read_attrs(obj)


def _ticks(value) -> pd.Timestamp:
    """Convert .NET ticks (100 ns since 0001-01-01) to a nanosecond Timestamp."""
    return pd.Timestamp((int(value) - _UNIX_EPOCH_TICKS) * 100, unit="ns")


class Ras8Results:
    """Static readers for Ras8 result ``.h5`` files.

    Every method takes ``result``: a result file path or a
    ``Ras8ComputeResult`` (its ``result_file`` is used).

    Example:
        >>> run = Ras8Cmdr.compute_plan("Pl1", dest_folder="run", ras_object=ras8)
        >>> Ras8Results.get_mesh_max(run, "depth").nlargest(5, "max_value")
    """

    # ----------------------------------------------------------- helpers

    @staticmethod
    def _path(result: ResultInput) -> Path:
        path = getattr(result, "result_file", result)
        if path is None:
            raise FileNotFoundError("The compute result has no result file.")
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"Ras8 result file not found: {path}")
        return path

    @staticmethod
    def _require(handle: Union[h5py.File, h5py.Group], name: str):
        if name not in handle:
            root = handle.file
            version = _text(root["Plan Data"].attrs.get("Software Version", "unknown")) if "Plan Data" in root else "unknown"
            where = f"{handle.name.rstrip('/')}/{name}".lstrip("/")
            raise Ras8ResultLayoutError(
                f"{Path(root.filename).name} has no '{where}' (written by Ras8 {version}). "
                "Only results from the supported build are readable; recompute with Ras8Cmdr."
            )
        return handle[name]

    @staticmethod
    def _area(handle: h5py.File, flow_area: Optional[str]) -> str:
        areas = Ras8Results._area_names(handle)
        if flow_area is None:
            if len(areas) != 1:
                raise ValueError(f"Specify flow_area; the result has {areas}.")
            return areas[0]
        for area in areas:
            if area.lower() == flow_area.lower():
                return area
        raise ValueError(f"Flow area {flow_area!r} not found. Available: {areas}")

    @staticmethod
    def _area_names(handle: h5py.File) -> List[str]:
        table = _table(Ras8Results._require(handle, "Geometry/2D Flow Areas/Attributes"))
        return [_text(name) for name in table["Name"]]

    @staticmethod
    def _block(handle: h5py.File, block: str) -> h5py.Group:
        return Ras8Results._require(handle, f"Results/Output Blocks/{block}")

    @staticmethod
    def _times(handle: h5py.File, block: str) -> pd.DatetimeIndex:
        days = _read(Ras8Results._require(Ras8Results._block(handle, block), "Time"))
        start = _attrs(Ras8Results._require(handle, "Plan Data")).get("Compute Start Time")
        if start is None:
            raise Ras8ResultLayoutError("Plan Data has no 'Compute Start Time'.")
        index = _ticks(start) + pd.to_timedelta(np.round(days * 86400.0, 3), unit="s")
        return pd.DatetimeIndex(index, name="time").astype("datetime64[ns]")

    @staticmethod
    def _crs(handle: h5py.File):
        wkt = _text(_attrs(handle).get("Project Projection", ""))
        return wkt or None

    @staticmethod
    def _geo(frame: pd.DataFrame, geometry, crs) -> pd.DataFrame:
        import geopandas as gpd

        return gpd.GeoDataFrame(frame, geometry=geometry, crs=crs)

    # ----------------------------------------------------------- metadata

    @staticmethod
    @log_call
    def get_result_summary(result: ResultInput) -> Dict[str, object]:
        """Return run metadata: plan, software, success, timing, compute log, and layout.

        Keys: ``plan_name``, ``short_id``, ``software_version``, ``solver``,
        ``success``, ``start_time``, ``end_time`` (last ``Base Output`` time),
        ``compute_start`` (wall clock),
        ``total_duration``, ``solve_retry_count``, ``units``, ``compute_log``,
        ``output_blocks`` (name -> profile count), ``flow_areas``.
        """
        with h5py.File(Ras8Results._path(result), "r") as handle:
            plan = _attrs(Ras8Results._require(handle, "Plan Data"))
            summary = _attrs(Ras8Results._require(handle, "Results/Compute Summary"))
            blocks = {name: int(group["Time"].shape[0]) for name, group in handle["Results/Output Blocks"].items()}
            start = _ticks(plan["Compute Start Time"])
            # Plans may take their window from the boundary conditions, so the
            # last output time, not Plan Data "Compute Duration", ends the run.
            end = Ras8Results._times(handle, BASE_BLOCK)[-1] if BASE_BLOCK in blocks else None
            return {
                "plan_name": _text(plan.get("Name", "")),
                "short_id": _text(plan.get("ShortID", "")),
                "software_version": _text(summary.get("Software Version", "")),
                "solver": _text(summary.get("Solver", "")),
                "success": bool(summary.get("Success", 0)),
                "start_time": start,
                "end_time": end,
                "compute_start": _ticks(summary["Start Time"]) if "Start Time" in summary else None,
                "total_duration": pd.Timedelta(microseconds=int(summary.get("Total Duration", 0)) // 10),
                "solve_retry_count": int(summary.get("Global SolveStep Retry Count", 0)),
                "units": _text(_attrs(handle["Results"]).get("Units", "")),
                "compute_log": _text(summary.get("Compute Log", "")).replace("\r\n", "\n"),
                "output_blocks": blocks,
                "flow_areas": Ras8Results._area_names(handle),
            }

    @staticmethod
    @log_call
    def get_flow_areas(result: ResultInput) -> List[str]:
        """Return the 2D flow area names."""
        with h5py.File(Ras8Results._path(result), "r") as handle:
            return Ras8Results._area_names(handle)

    @staticmethod
    @log_call
    def get_output_times(result: ResultInput, block: str = BASE_BLOCK) -> pd.DatetimeIndex:
        """Return the output times of an output block (default ``Base Output``)."""
        with h5py.File(Ras8Results._path(result), "r") as handle:
            return Ras8Results._times(handle, block)

    # ----------------------------------------------------------- geometry

    @staticmethod
    @log_call
    def get_mesh_cells(result: ResultInput, flow_area: Optional[str] = None, include_geometry: bool = True) -> pd.DataFrame:
        """Return one row per mesh cell: ``flow_area``, ``cell_id``, ``x``, ``y``,
        ``min_elevation``, plus point ``geometry`` when ``include_geometry``."""
        with h5py.File(Ras8Results._path(result), "r") as handle:
            area = Ras8Results._area(handle, flow_area)
            mesh = handle[f"Geometry/2D Flow Areas/{area}"]
            xy = _read(Ras8Results._require(mesh, "Cell Coordinates"))
            elevation = _read(Ras8Results._require(mesh, "Property Tables/Cell Minimum Elevation"))
            crs = Ras8Results._crs(handle)
        frame = pd.DataFrame({
            "flow_area": pd.Series([area] * len(xy), dtype=object),
            "cell_id": np.arange(len(xy), dtype="int64"),
            "x": xy[:, 0],
            "y": xy[:, 1],
            "min_elevation": elevation.astype("float64"),
        })
        if not include_geometry:
            return frame
        import geopandas as gpd

        return Ras8Results._geo(frame, gpd.points_from_xy(frame["x"], frame["y"]), crs)

    @staticmethod
    @log_call
    def get_mesh_faces(result: ResultInput, flow_area: Optional[str] = None, include_geometry: bool = True) -> pd.DataFrame:
        """Return one row per mesh face: ``flow_area``, ``face_id``, ``cell_a``,
        ``cell_b`` (-1 outside the perimeter), ``min_elevation``, plus line
        ``geometry`` when ``include_geometry``. Positive face velocity flows
        from ``cell_a`` to ``cell_b``."""
        with h5py.File(Ras8Results._path(result), "r") as handle:
            area = Ras8Results._area(handle, flow_area)
            mesh = handle[f"Geometry/2D Flow Areas/{area}"]
            faces = _read(Ras8Results._require(mesh, "Face Data"))
            elevation = _read(Ras8Results._require(mesh, "Property Tables/Face Minimum Elevation"))
            packed = None
            if include_geometry:
                nodes = Ras8Results._require(mesh, "Node Coordinates")
                internal = Ras8Results._require(mesh, "Face Internal Points")
                packed = fast_hdf.ras8_face_lines(handle.filename, area)
                if packed is None:
                    nodes, points = _read(nodes), _read(internal)
                    spans = _attrs(internal)
                    starts, counts = spans["Start"], spans["Count"]
            crs = Ras8Results._crs(handle)
        frame = pd.DataFrame({
            "flow_area": pd.Series([area] * len(faces), dtype=object),
            "face_id": np.arange(len(faces), dtype="int64"),
            "cell_a": faces[:, 0].astype("int64"),
            "cell_b": faces[:, 1].astype("int64"),
            "min_elevation": elevation.astype("float64"),
        })
        if not include_geometry:
            return frame
        import shapely

        if packed is not None:
            coordinates, offsets = packed
            if len(offsets) != len(faces) + 1:
                raise Ras8ResultLayoutError("Face lines do not match the Face Data rows.")
        else:
            parts = [np.vstack([nodes[a], points[s:s + c], nodes[b]])
                     for a, b, s, c in zip(faces[:, 2], faces[:, 3], starts, counts)]
            sizes = np.array([len(part) for part in parts], dtype=np.int64)
            offsets = np.concatenate([[0], np.cumsum(sizes)]).astype(np.int64)
            coordinates = np.vstack(parts) if parts else np.empty((0, 2))
        line_index = np.repeat(np.arange(len(faces)), np.diff(offsets))
        lines = shapely.linestrings(coordinates, indices=line_index) if len(faces) else []
        return Ras8Results._geo(frame, lines, crs)

    # ----------------------------------------------------------- results

    @staticmethod
    def _variable(variable: str):
        key = variable.lower().replace(" ", "_")
        if key not in MESH_VARIABLES:
            raise ValueError(f"variable must be one of {list(MESH_VARIABLES)}, got {variable!r}")
        return key, *MESH_VARIABLES[key]

    @staticmethod
    def _read_mesh(handle, area, block, key, dataset, element_ids):
        group = Ras8Results._require(Ras8Results._block(handle, block), f"2D Flow Areas/{area}")
        stored = Ras8Results._require(group, dataset)
        if element_ids is None:
            values = _read(stored)
            ids = np.arange(stored.shape[1])
        else:
            ids = np.asarray(element_ids, dtype="int64").ravel()
            if ids.size and (ids.min() < 0 or ids.max() >= stored.shape[1]):
                raise IndexError(f"element_ids must be in 0..{stored.shape[1] - 1}")
            if ids.size:
                # One contiguous column range keeps the read native; then pick columns.
                low, high = int(ids.min()), int(ids.max()) + 1
                values = _read(stored, np.s_[:, low:high])[:, ids - low]
            else:
                values = np.empty((stored.shape[0], 0), dtype=stored.dtype)
        values = values.astype("float64")
        if key == "water_surface":
            values = values + Ras8Results._cell_minimum(handle, area)[ids]
        return values, ids

    @staticmethod
    def _cell_minimum(handle, area) -> np.ndarray:
        name = f"Geometry/2D Flow Areas/{area}/Property Tables/Cell Minimum Elevation"
        return _read(Ras8Results._require(handle, name)).astype("float64")

    @staticmethod
    @log_call
    def get_mesh_timeseries(
        result: ResultInput,
        variable: str,
        flow_area: Optional[str] = None,
        element_ids: Optional[Sequence[int]] = None,
        block: str = BASE_BLOCK,
    ) -> pd.DataFrame:
        """Return a time series frame: index ``time``, one column per cell or face id.

        Args:
            variable: ``depth`` or ``water_surface`` (cells), ``velocity`` (faces;
                positive from ``cell_a`` to ``cell_b``).
            flow_area: 2D flow area; optional when the result has one.
            element_ids: Cell or face ids to read; None reads all.
            block: Output block (default ``Base Output``).
        """
        key, dataset, kind = Ras8Results._variable(variable)
        with h5py.File(Ras8Results._path(result), "r") as handle:
            area = Ras8Results._area(handle, flow_area)
            values, ids = Ras8Results._read_mesh(handle, area, block, key, dataset, element_ids)
            times = Ras8Results._times(handle, block)
        frame = pd.DataFrame(values, index=times, columns=pd.Index(ids, name=f"{kind}_id"))
        frame.attrs.update({"variable": key, "flow_area": area, "block": block})
        return frame

    @staticmethod
    @log_call
    def get_mesh_max(
        result: ResultInput,
        variable: str = "depth",
        flow_area: Optional[str] = None,
        block: str = BASE_BLOCK,
        include_geometry: bool = True,
    ) -> pd.DataFrame:
        """Return the maximum over output times for every cell or face.

        Columns: ``flow_area``, ``element_id``, ``max_value``, ``max_time``,
        plus ``geometry`` when ``include_geometry``. For ``velocity`` the
        maximum is of the magnitude (absolute value). Values reduce as
        ``float32`` in bounded blocks; an element with no finite sample has
        ``max_value`` NaN and ``max_time`` NaT, and ties keep the first time.
        """
        key, dataset, kind = Ras8Results._variable(variable)
        with h5py.File(Ras8Results._path(result), "r") as handle:
            area = Ras8Results._area(handle, flow_area)
            group = Ras8Results._require(Ras8Results._block(handle, block), f"2D Flow Areas/{area}")
            stored = Ras8Results._require(group, dataset)
            # Face velocity is signed; its maximum is of the magnitude.
            reduced = fast_results.temporal_reduce(stored, magnitude=kind == "face")
            maximum = reduced.maximum.astype("float64")
            if key == "water_surface":
                # The bottom elevation is constant per cell, so the peak row is
                # the depth peak and the maximum shifts by that elevation.
                maximum = maximum + Ras8Results._cell_minimum(handle, area)
            times = Ras8Results._times(handle, block)
        peak = reduced.peak_index
        max_time = np.full(len(peak), np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
        max_time[peak >= 0] = times.values[peak[peak >= 0]]
        frame = pd.DataFrame({
            "flow_area": pd.Series([area] * len(peak), dtype=object),
            "element_id": np.arange(len(peak), dtype="int64"),
            "max_value": maximum,
            "max_time": max_time,
        })
        frame.attrs.update({"variable": key, "element": kind, "flow_area": area, "block": block})
        if not include_geometry:
            return frame
        source = Ras8Results.get_mesh_cells if kind == "cell" else Ras8Results.get_mesh_faces
        shapes = source(result, area, include_geometry=True)
        return Ras8Results._geo(frame, shapes.geometry.values, shapes.crs)

    @staticmethod
    @log_call
    def get_cell_statistics(result: ResultInput, flow_area: Optional[str] = None, block: str = BASE_BLOCK) -> pd.DataFrame:
        """Return Ras8's own per-cell summary table, one column per statistic
        (``Cell Max Depth`` on the supported build), indexed by ``cell_id``.

        Ras8 stores one table per output block and does not record which
        columns belong to which flow area, so this reads results with one 2D
        flow area only.

        Args:
            flow_area: Name of the flow area; optional, and checked when given.
            block: Output block (default ``Base Output``).

        Raises:
            ValueError: ``flow_area`` is not in the result.
            Ras8ResultLayoutError: The result has several flow areas, or the
                table does not have one column per cell. Use
                :meth:`get_mesh_max` per flow area instead.
        """
        with h5py.File(Ras8Results._path(result), "r") as handle:
            areas = Ras8Results._area_names(handle)
            if flow_area is not None:
                Ras8Results._area(handle, flow_area)
            if len(areas) != 1:
                raise Ras8ResultLayoutError(
                    f"Cell Statistics does not say which cells belong to which of the flow areas {areas}. "
                    "Use get_mesh_max(result, 'depth', flow_area) for one area."
                )
            cells = len(Ras8Results._cell_minimum(handle, areas[0]))
            stats = Ras8Results._require(Ras8Results._block(handle, block), "Summary/Cell Statistics")
            names = [_text(name) for name in _attrs(stats).get("Row Value", [])]
            values = _read(stats)
        if len(names) != values.shape[0]:
            raise Ras8ResultLayoutError("Cell Statistics 'Row Value' does not match its rows.")
        if values.shape[1] != cells:
            raise Ras8ResultLayoutError(
                f"Cell Statistics has {values.shape[1]} columns for the {cells} cells of {areas[0]!r}."
            )
        return pd.DataFrame(values.T, columns=names, index=pd.Index(np.arange(values.shape[1]), name="cell_id"))

    @staticmethod
    @log_call
    def get_culvert_barrels(result: ResultInput) -> pd.DataFrame:
        """Return one row per culvert barrel: ``barrel_id``, ``name``,
        ``barrel_properties``, ``upstream_invert``, ``upstream_opening``,
        ``downstream_invert``, ``downstream_opening``. Empty when the
        geometry has no culverts."""
        columns = ["barrel_id", "name", "barrel_properties", "upstream_invert", "upstream_opening",
                   "downstream_invert", "downstream_opening"]
        with h5py.File(Ras8Results._path(result), "r") as handle:
            if "Geometry/Culverts/Barrels/Attributes" not in handle:
                dtypes = {"barrel_id": "int64", "upstream_invert": "float64", "downstream_invert": "float64"}
                return pd.DataFrame({name: pd.Series(dtype=dtypes.get(name, object)) for name in columns})
            table = _table(handle["Geometry/Culverts/Barrels/Attributes"])
        return pd.DataFrame({
            "barrel_id": np.arange(len(table), dtype="int64"),
            "name": pd.Series([_text(v) for v in table["Name"]], dtype=object),
            "barrel_properties": pd.Series([_text(v) for v in table["Barrel Properties"]], dtype=object),
            "upstream_invert": table["Upstream Invert"].astype("float64"),
            "upstream_opening": pd.Series([_text(v) for v in table["Upstream Opening"]], dtype=object),
            "downstream_invert": table["Downstream Invert"].astype("float64"),
            "downstream_opening": pd.Series([_text(v) for v in table["Downstream Opening"]], dtype=object),
        })[columns]

    @staticmethod
    @log_call
    def get_culvert_timeseries(result: ResultInput, variable: str = "flow", block: str = BASE_BLOCK) -> pd.DataFrame:
        """Return culvert barrel ``flow`` or ``velocity``: index ``time``, one
        column per barrel name (row order of :meth:`get_culvert_barrels`)."""
        key = variable.lower()
        if key not in CULVERT_VARIABLES:
            raise ValueError(f"variable must be one of {list(CULVERT_VARIABLES)}, got {variable!r}")
        barrels = Ras8Results.get_culvert_barrels(result)
        with h5py.File(Ras8Results._path(result), "r") as handle:
            if barrels.empty:
                raise ValueError(f"{Path(handle.filename).name} has no culverts.")
            values = _read(Ras8Results._require(Ras8Results._block(handle, block), f"Culverts/{CULVERT_VARIABLES[key]}"))
            times = Ras8Results._times(handle, block)
        if values.shape[1] != len(barrels):
            raise Ras8ResultLayoutError(f"Culvert {key} has {values.shape[1]} columns for {len(barrels)} barrels.")
        names = list(barrels["name"])
        if len(set(names)) != len(names):
            names = [f"{i}: {name}" for i, name in enumerate(names)]
        frame = pd.DataFrame(values.astype("float64"), index=times, columns=pd.Index(names, name="barrel"))
        frame.attrs.update({"variable": key, "block": block})
        return frame
