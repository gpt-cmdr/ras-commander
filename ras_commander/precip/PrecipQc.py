"""
PrecipQc - non-destructive quality control for gridded radar rainfall.

``PrecipQc`` scans a precipitation depth cube (``time, y, x`` or ``time, cell``)
and reports what a person should look at before the cube becomes HEC-RAS
forcing. It **flags and never alters data**: inputs are read, not modified, and
nothing is masked, filled or clipped.

Checks
------
* per-frame missing (NaN / infinite), negative and sentinel-valued cells, valid
  coverage fraction, and entirely missing frames
* temporal regularity: duplicate or out-of-order stamps, missing frames (gaps),
  and spacing that is not a whole number of intervals
* per-frame maximum intensity against a caller-supplied threshold (no physical
  limit is hard-coded)
* cumulative monotonicity (a negative increment makes a cumulative series fall)
* end-of-period (``PER-CUM`` / interval-ending) alignment against a simulation
  start (:meth:`PrecipQc.check_accumulation_alignment`)
* optional radar-versus-gauge bias (:meth:`PrecipQc.gauge_bias`)

Only ``numpy`` and ``pandas`` are required. An ``xarray.DataArray`` is accepted
by duck typing; no ``xarray``, ``geopandas`` or ``cfgrib`` import happens here.

Example
-------
>>> from ras_commander.precip import PrecipMrms, PrecipQc
>>> stack = PrecipMrms.load_grib2_stack(files)            # doctest: +SKIP
>>> report = PrecipQc.scan(
...     stack, interval="1h", max_rate_per_hour=200.0,
...     sentinel_values=PrecipQc.MRMS_SENTINELS,
... )                                                      # doctest: +SKIP
>>> print(report.summary())                                # doctest: +SKIP
"""

from __future__ import annotations

import hashlib
import warnings
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from ..LoggingConfig import get_logger, log_call

logger = get_logger(__name__)

_CONVENTIONS = ("interval-ending", "interval-beginning")
_NEGATIVE_POLICIES = ("flag", "raise")
_GAP_TOLERANCE = pd.Timedelta(seconds=1)


def _freeze(value: Any) -> Any:
    """Recursively replace dicts/lists with read-only mappings/tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


@dataclass(frozen=True)
class PrecipQcFlag:
    """One finding. ``severity`` is ``"error"`` for conditions that make the cube
    unfit as forcing as it stands and ``"warning"`` for conditions to review."""

    code: str
    severity: str
    message: str
    frames: Tuple[pd.Timestamp, ...] = ()


@dataclass(frozen=True, eq=False)
class PrecipQcReport:
    """Immutable result of :meth:`PrecipQc.scan`. Reading it never changes data.

    Attributes
    ----------
    n_frames, n_cells : int
        Time steps and cells per frame.
    depth_units, interval : str
        The caller's labels, echoed. ``interval`` is the expected spacing.
    frame_table : pandas.DataFrame
        A copy on every access (mutating it cannot change the report). One row per
        input frame (input order). Columns: ``time``, ``n_cells``,
        ``n_valid``, ``n_nan``, ``n_inf``, ``n_negative`` (negative, non-sentinel),
        ``n_sentinel``, ``coverage_fraction`` (valid / cells), ``mean_depth`` and
        ``max_depth`` over valid cells, ``max_rate_per_hour`` (``max_depth`` divided
        by the interval), ``all_missing``.
    time_issues : read-only mapping
        ``duplicates`` (tuple of stamps), ``non_monotonic`` (bool), ``gaps`` (tuple of
        read-only mappings with ``after``, ``before``, ``missing_frames``),
        ``irregular`` (tuple of mappings with ``after``, ``before``, ``step``),
        ``n_missing_frames`` and ``expected_interval``.
    missing_frame_fraction : float
        Share of frames with no valid cell.
    spike_frames : tuple of Timestamp
        Frames whose maximum rate exceeds ``max_rate_per_hour`` (empty when the
        caller supplied no threshold).
    cumulative_monotone : bool
        ``False`` when any negative or sentinel increment would make a cumulative
        series decrease.
    flags : tuple of PrecipQcFlag
    input_sha256 : str
        SHA-256 over the scanned values (as given) and time stamps.
    """

    n_frames: int
    n_cells: int
    depth_units: str
    interval: str
    _frame_table: pd.DataFrame = field(repr=False)
    time_issues: Mapping[str, Any]
    missing_frame_fraction: float
    spike_frames: Tuple[pd.Timestamp, ...]
    cumulative_monotone: bool
    flags: Tuple[PrecipQcFlag, ...]
    input_sha256: str

    def __post_init__(self) -> None:
        # frozen=True only blocks attribute reassignment; also detach and freeze the
        # containers so the details cannot drift from the flags / hash.
        object.__setattr__(self, "_frame_table", self._frame_table.copy())
        object.__setattr__(self, "time_issues", _freeze(self.time_issues))

    @property
    def frame_table(self) -> pd.DataFrame:
        """Per-frame statistics (a copy)."""
        return self._frame_table.copy()

    @property
    def passed(self) -> bool:
        """``True`` when nothing was flagged."""
        return not self.flags

    @property
    def errors(self) -> Tuple[PrecipQcFlag, ...]:
        return tuple(f for f in self.flags if f.severity == "error")

    def summary(self) -> str:
        """Short human-readable digest."""
        head = (
            f"PrecipQc: {self.n_frames} frames x {self.n_cells} cells "
            f"({self.depth_units}, interval {self.interval}); "
            f"{len(self.flags)} flag(s); input sha256 {self.input_sha256[:12]}"
        )
        if not self.flags:
            return head + "; no issues flagged"
        lines = [head]
        for flag in self.flags:
            lines.append(f"  [{flag.severity}] {flag.code}: {flag.message}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        """JSON-friendly dictionary (timestamps as ISO strings)."""
        def _iso(value: Any) -> Any:
            if isinstance(value, pd.Timestamp):
                return value.isoformat()
            if isinstance(value, pd.Timedelta):
                return str(value)
            if isinstance(value, Mapping):
                return {k: _iso(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [_iso(v) for v in value]
            if isinstance(value, (np.integer,)):
                return int(value)
            if isinstance(value, (np.floating,)):
                return float(value)
            if isinstance(value, np.bool_):
                return bool(value)
            return value

        table = self.frame_table.copy()
        table["time"] = table["time"].map(lambda t: t.isoformat())
        return {
            "n_frames": self.n_frames,
            "n_cells": self.n_cells,
            "depth_units": self.depth_units,
            "interval": self.interval,
            "passed": self.passed,
            "missing_frame_fraction": float(self.missing_frame_fraction),
            "cumulative_monotone": bool(self.cumulative_monotone),
            "spike_frames": _iso(self.spike_frames),
            "time_issues": _iso(self.time_issues),
            "flags": [
                {"code": f.code, "severity": f.severity, "message": f.message,
                 "frames": _iso(f.frames)}
                for f in self.flags
            ],
            "input_sha256": self.input_sha256,
            "frame_table": _iso(table.to_dict("records")),
        }


class PrecipQc:
    """Non-destructive QC helpers for radar / gridded rainfall. Static methods only."""

    #: MRMS GRIB2 products use -3 for "no coverage" and -9999 for "missing".
    #: Pass as ``sentinel_values`` to count them separately from other negatives.
    MRMS_SENTINELS: Tuple[float, ...] = (-3.0, -9999.0)

    # ------------------------------------------------------------------ scan

    @staticmethod
    @log_call
    def scan(
        grid: Any,
        *,
        times: Optional[Sequence[Any]] = None,
        depth_units: str = "mm",
        interval: Union[str, pd.Timedelta] = "1h",
        max_rate_per_hour: Optional[float] = None,
        negative_policy: str = "flag",
        sentinel_values: Optional[Sequence[float]] = None,
        min_coverage_fraction: Optional[float] = None,
    ) -> PrecipQcReport:
        """
        Scan a per-interval precipitation depth cube and report issues.

        Parameters
        ----------
        grid : array-like or xarray.DataArray
            Per-interval depths with time on axis 0 and at least one spatial axis,
            e.g. ``(time, y, x)`` or ``(time, cell)``. A DataArray supplies its own
            ``time`` coordinate.
        times : sequence, optional
            One interval-ending timestamp per frame. Required unless ``grid`` is a
            DataArray with a ``time`` coordinate; overrides it when both are given.
        depth_units : str
            Label echoed into the report. ``max_rate_per_hour`` is in these units per
            hour; no unit conversion is done.
        interval : str or Timedelta
            Expected frame spacing and the accumulation period of each depth.
        max_rate_per_hour : float, optional
            Frames whose maximum cell depth divided by ``interval`` exceeds this are
            flagged. No default: choose a limit appropriate to the region and product.
        negative_policy : {"flag", "raise"}
            ``"flag"`` records negative values; ``"raise"`` raises ``ValueError``.
        sentinel_values : sequence of float, optional
            Values that mean "missing / no coverage" (see :attr:`MRMS_SENTINELS`).
            They are counted separately from other negative values. Default: none.
        min_coverage_fraction : float, optional
            Flag frames whose valid fraction (finite, non-negative, non-sentinel
            cells) is below this value, in ``[0, 1]``.

        Returns
        -------
        PrecipQcReport
            Frozen report. The input is never modified.

        Raises
        ------
        ValueError
            Unusable shape, ``times`` or ``interval`` (or a negative value when
            ``negative_policy="raise"``). Problems *in the data* are flagged, not raised.
        """
        if negative_policy not in _NEGATIVE_POLICIES:
            raise ValueError(
                f"negative_policy must be one of {_NEGATIVE_POLICIES}, got {negative_policy!r}"
            )
        interval_delta = PrecipQc._parse_interval(interval)
        interval_hours = interval_delta / pd.Timedelta(hours=1)
        if max_rate_per_hour is not None and not (
            np.isfinite(max_rate_per_hour) and max_rate_per_hour > 0
        ):
            raise ValueError("max_rate_per_hour must be a positive finite number or None")
        if min_coverage_fraction is not None and not 0.0 <= min_coverage_fraction <= 1.0:
            raise ValueError("min_coverage_fraction must be in [0, 1] or None")

        raw, stamps = PrecipQc._unpack_grid(grid, times)
        n_frames = raw.shape[0]
        data = raw.reshape(n_frames, -1)
        n_cells = data.shape[1]
        values = data if data.dtype == np.float64 else data.astype(np.float64)

        sentinels = np.asarray(
            list(() if sentinel_values is None else sentinel_values), dtype=np.float64
        )
        is_nan = np.isnan(values)
        is_inf = np.isinf(values)
        is_sentinel = np.isin(values, sentinels) if sentinels.size else np.zeros_like(is_nan)
        is_negative = (values < 0) & ~is_sentinel & ~is_inf
        valid = ~(is_nan | is_inf | is_sentinel | is_negative)

        n_nan = is_nan.sum(axis=1)
        n_inf = is_inf.sum(axis=1)
        n_sentinel = is_sentinel.sum(axis=1)
        n_negative = is_negative.sum(axis=1)
        n_valid = valid.sum(axis=1)
        coverage = n_valid / n_cells
        all_missing = n_valid == 0

        if negative_policy == "raise" and (n_negative.sum() + n_sentinel.sum()) > 0:
            raise ValueError(
                f"{int(n_negative.sum() + n_sentinel.sum())} negative or sentinel value(s) "
                "found and negative_policy='raise'"
            )

        masked = np.where(valid, values, np.nan)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN frames -> NaN
            mean_depth = np.nanmean(masked, axis=1)
            max_depth = np.nanmax(masked, axis=1)
        max_rate = max_depth / interval_hours

        table = pd.DataFrame({
            "time": stamps,
            "n_cells": n_cells,
            "n_valid": n_valid.astype(int),
            "n_nan": n_nan.astype(int),
            "n_inf": n_inf.astype(int),
            "n_negative": n_negative.astype(int),
            "n_sentinel": n_sentinel.astype(int),
            "coverage_fraction": coverage,
            "mean_depth": mean_depth,
            "max_depth": max_depth,
            "max_rate_per_hour": max_rate,
            "all_missing": all_missing,
        })

        time_issues = PrecipQc._time_issues(stamps, interval_delta)
        cumulative_monotone = int(n_negative.sum() + n_sentinel.sum()) == 0
        spike_frames: Tuple[pd.Timestamp, ...] = ()
        if max_rate_per_hour is not None:
            over = np.nan_to_num(max_rate, nan=-np.inf) > max_rate_per_hour
            spike_frames = tuple(stamps[i] for i in np.flatnonzero(over))

        flags: List[PrecipQcFlag] = []

        def frames_where(mask: Any) -> Tuple[pd.Timestamp, ...]:
            return tuple(stamps[i] for i in np.flatnonzero(mask))

        if all_missing.any():
            flags.append(PrecipQcFlag(
                "all_missing_frame", "error",
                f"{int(all_missing.sum())} of {n_frames} frame(s) have no valid cell; "
                "converting them silently would create dry intervals.",
                frames_where(all_missing)))
        partial = ((n_nan + n_inf) > 0) & ~all_missing
        if partial.any():
            flags.append(PrecipQcFlag(
                "missing_cells", "warning",
                f"{int(partial.sum())} frame(s) have NaN/infinite cells "
                f"({int((n_nan + n_inf)[partial].sum())} cells in total).",
                frames_where(partial)))
        if n_sentinel.sum() > 0:
            flags.append(PrecipQcFlag(
                "sentinel_values", "error",
                f"{int(n_sentinel.sum())} cell(s) hold sentinel value(s) "
                f"{sentinels.tolist()} that must be masked before use.",
                frames_where(n_sentinel > 0)))
        if n_negative.sum() > 0:
            flags.append(PrecipQcFlag(
                "negative_values", "error",
                f"{int(n_negative.sum())} negative non-sentinel cell(s) "
                f"(minimum {float(np.min(values[is_negative])):.6g}); "
                "a cumulative series built from them would decrease.",
                frames_where(n_negative > 0)))
        if min_coverage_fraction is not None:
            low = (coverage < min_coverage_fraction) & ~all_missing
            if low.any():
                flags.append(PrecipQcFlag(
                    "low_coverage", "warning",
                    f"{int(low.sum())} frame(s) have valid coverage below "
                    f"{min_coverage_fraction:.3g} (lowest {float(coverage[~all_missing].min()):.3g}).",
                    frames_where(low)))
        if spike_frames:
            flags.append(PrecipQcFlag(
                "rate_spike", "warning",
                f"{len(spike_frames)} frame(s) exceed {max_rate_per_hour:g} "
                f"{depth_units}/hr (highest {float(np.nanmax(max_rate)):.6g}).",
                spike_frames))
        if time_issues["duplicates"]:
            flags.append(PrecipQcFlag(
                "duplicate_timestamps", "error",
                f"{len(time_issues['duplicates'])} duplicated timestamp(s).",
                tuple(time_issues["duplicates"])))
        if time_issues["non_monotonic"]:
            flags.append(PrecipQcFlag(
                "non_monotonic_timestamps", "error",
                "timestamps are not in increasing order."))
        if time_issues["gaps"]:
            flags.append(PrecipQcFlag(
                "temporal_gap", "error",
                f"{time_issues['n_missing_frames']} expected frame(s) missing across "
                f"{len(time_issues['gaps'])} gap(s) (expected spacing {interval_delta}).",
                tuple(g["after"] for g in time_issues["gaps"])))
        if time_issues["irregular"]:
            flags.append(PrecipQcFlag(
                "irregular_interval", "error",
                f"{len(time_issues['irregular'])} step(s) are not a whole number of "
                f"{interval_delta} intervals.",
                tuple(g["after"] for g in time_issues["irregular"])))

        report = PrecipQcReport(
            n_frames=n_frames,
            n_cells=n_cells,
            depth_units=depth_units,
            interval=str(interval_delta),
            _frame_table=table,
            time_issues=time_issues,
            missing_frame_fraction=float(all_missing.mean()),
            spike_frames=spike_frames,
            cumulative_monotone=cumulative_monotone,
            flags=tuple(flags),
            input_sha256=PrecipQc._digest(raw, stamps),
        )
        if report.flags:
            logger.warning("%s", report.summary())
        else:
            logger.info("%s", report.summary())
        return report

    # --------------------------------------------------- accumulation stamping

    @staticmethod
    @log_call
    def check_accumulation_alignment(
        times: Sequence[Any],
        *,
        simulation_start: Any,
        interval: Union[str, pd.Timedelta],
        convention: str = "interval-ending",
    ) -> Dict[str, Any]:
        """
        Check accumulation-period stamping against a simulation start.

        A ``PER-CUM`` / interval-ending stamp ``t`` labels the depth accumulated over
        ``(t - interval, t]``. A frame stamped at or before the simulation start
        therefore describes rain that fell *before* the run and must not be applied to
        the first simulated interval. ``"interval-beginning"`` stamps label
        ``[t, t + interval)``.

        Returns
        -------
        dict
            ``aligned`` (no block ends at or before the start, none straddles it, and
            block edges sit on the start's interval grid), ``issues`` (messages),
            ``frames_ending_at_or_before_start``, ``first_block_start``,
            ``first_block_end``, ``first_block_straddles_start``, ``phase_offset`` (first
            block), ``off_grid_frames`` (every frame whose block edges are off the start's
            interval grid),
            ``offset_intervals`` (first block end minus start, in intervals), plus
            ``convention``, ``interval`` and ``simulation_start``.
        """
        if convention not in _CONVENTIONS:
            raise ValueError(f"convention must be one of {_CONVENTIONS}, got {convention!r}")
        dt = PrecipQc._parse_interval(interval)
        stamps = pd.DatetimeIndex(pd.to_datetime(list(times)))
        if len(stamps) == 0:
            raise ValueError("times must contain at least one timestamp")
        if stamps.isna().any():
            raise ValueError("times must not contain missing (NaT) timestamps")
        stamps = stamps.sort_values()
        start = pd.Timestamp(simulation_start)

        block_end = stamps if convention == "interval-ending" else stamps + dt
        block_start = block_end - dt
        before = [pd.Timestamp(t) for t in stamps[np.asarray(block_end <= start)]]
        straddle_mask = np.asarray((block_start < start) & (block_end > start))
        straddles = bool(straddle_mask.any())
        first_end = pd.Timestamp(block_end[0])
        first_start = pd.Timestamp(block_start[0])
        phase = (first_start - start) % dt
        block_phase = (block_start - start) % dt
        off_grid = np.asarray(block_phase != pd.Timedelta(0))
        off_grid_stamps = [pd.Timestamp(t) for t in stamps[off_grid]]

        issues: List[str] = []
        if before:
            issues.append(
                f"{len(before)} frame(s) end at or before the simulation start "
                f"({start}) under the {convention} convention (first: {before[0]}); their "
                "accumulation belongs to the preceding period and must not be applied to "
                "the first simulated interval."
            )
        if straddles:
            issues.append(
                f"{int(straddle_mask.sum())} accumulation block(s) straddle the simulation "
                f"start ({start}); part of their depth fell before the run."
            )
        if off_grid.any():
            issues.append(
                f"{int(off_grid.sum())} accumulation block(s) have edges that do not fall on "
                f"the simulation clock (interval {dt} from {start}); first at {off_grid_stamps[0]}, "
                f"phase {block_phase[np.flatnonzero(off_grid)[0]]}. A shifted or irregularly "
                "stamped series is applied at the wrong time."
            )
        if first_start > start:
            issues.append(
                f"forcing coverage begins {first_start - start} after the simulation start; "
                "the lead-in has no accumulation record."
            )

        aligned = not before and not straddles and not off_grid.any()
        return {
            "convention": convention,
            "interval": dt,
            "simulation_start": start,
            "first_time": pd.Timestamp(stamps[0]),
            "first_block_start": first_start,
            "first_block_end": first_end,
            "frames_ending_at_or_before_start": before,
            "first_block_straddles_start": straddles,
            "phase_offset": phase,
            "off_grid_frames": off_grid_stamps,
            "offset_intervals": float((first_end - start) / dt),
            "aligned": aligned,
            "issues": issues,
        }

    # ------------------------------------------------------------- gauge bias

    @staticmethod
    @log_call
    def gauge_bias(
        grid: Any,
        gauges: Any,
        gauge_series: Mapping[Any, pd.Series],
        *,
        aggregate: str = "event",
    ) -> pd.DataFrame:
        """
        Summarize radar-versus-gauge bias at gauge locations.

        The radar value at each gauge is the nearest grid cell. ``grid`` and ``gauges``
        must share a coordinate system (no reprojection is done) and ``grid`` must be
        an ``xarray.DataArray`` with ``time`` and 1-D ``x``/``y`` (or ``lon``/``lat``)
        coordinates. Gauge and radar depths must be in the same units and share the
        accumulation interval and stamp convention. Only timestamps at which both are
        finite and non-negative are paired.

        Parameters
        ----------
        gauges : GeoDataFrame or DataFrame
            Point geometry (``.geometry.x`` / ``.geometry.y``) or ``x`` and ``y`` (or
            ``lon`` and ``lat``) columns. The index identifies each gauge.
        gauge_series : mapping
            Gauge identifier -> time-indexed depth Series.
        aggregate : {"event", "pairs"}
            ``"event"`` returns one row per gauge indexed by gauge: ``radar_total``,
            ``gauge_total``, ``n_pairs``, ``bias_ratio`` (radar / gauge),
            ``abs_error`` (|radar - gauge|), ``rel_error`` ((radar - gauge) / gauge),
            ``cell_x``, ``cell_y`` and ``status`` (``ok``, ``no_gauge_series``,
            ``outside_grid``, ``no_valid_pairs``, ``zero_gauge_total``). ``"pairs"``
            returns one row per paired timestamp: ``gauge``, ``time``, ``radar``,
            ``gauge_value``, ``difference`` (radar - gauge).

        Notes
        -----
        A gauge-corrected product such as MRMS ``GaugeCorr_QPE`` already assimilates many
        gauges, so a low bias there is not independent evidence. Use gauges the product
        did not ingest where possible.
        """
        if aggregate not in ("event", "pairs"):
            raise ValueError(f"aggregate must be 'event' or 'pairs', got {aggregate!r}")
        if not (hasattr(grid, "coords") and hasattr(grid, "isel") and hasattr(grid, "dims")):
            raise ValueError("grid must be an xarray.DataArray with time/x/y coordinates")
        if "time" not in grid.coords:
            raise ValueError("grid must have a 'time' coordinate")
        x_name = PrecipQc._first_present(grid.coords, ("x", "lon", "longitude"))
        y_name = PrecipQc._first_present(grid.coords, ("y", "lat", "latitude"))
        if x_name is None or y_name is None:
            raise ValueError("grid needs 1-D x/y (or lon/lat) coordinates")
        gx_all, gy_all = PrecipQc._gauge_xy(gauges)

        xs = np.asarray(grid.coords[x_name].values, dtype=float)
        ys = np.asarray(grid.coords[y_name].values, dtype=float)
        x_dim = grid.coords[x_name].dims[0]
        y_dim = grid.coords[y_name].dims[0]
        half_x = PrecipQc._half_spacing(xs)
        half_y = PrecipQc._half_spacing(ys)
        radar_times = pd.DatetimeIndex(pd.to_datetime(grid.coords["time"].values))

        rows: List[Dict[str, Any]] = []
        pair_rows: List[Dict[str, Any]] = []
        for gid, gx, gy in zip(list(gauges.index), gx_all, gy_all):
            row: Dict[str, Any] = {
                "gauge": gid, "radar_total": np.nan, "gauge_total": np.nan, "n_pairs": 0,
                "bias_ratio": np.nan, "abs_error": np.nan, "rel_error": np.nan,
                "cell_x": np.nan, "cell_y": np.nan, "status": "ok",
            }
            series = gauge_series.get(gid)
            ix = int(np.argmin(np.abs(xs - gx)))
            iy = int(np.argmin(np.abs(ys - gy)))
            inside = (
                xs.min() - half_x <= gx <= xs.max() + half_x
                and ys.min() - half_y <= gy <= ys.max() + half_y
            )
            if series is None:
                row["status"] = "no_gauge_series"
            elif not inside:
                row["status"] = "outside_grid"
            else:
                row["cell_x"], row["cell_y"] = float(xs[ix]), float(ys[iy])
                radar = pd.Series(
                    np.asarray(grid.isel({x_dim: ix, y_dim: iy}).values, dtype=float),
                    index=radar_times,
                )
                radar = radar[~radar.index.duplicated(keep="first")]
                gauge_values = pd.Series(
                    np.asarray(series.values, dtype=float),
                    index=pd.DatetimeIndex(pd.to_datetime(series.index)),
                )
                gauge_values = gauge_values[~gauge_values.index.duplicated(keep="first")]
                common = radar.index.intersection(gauge_values.index)
                r, g = radar.loc[common], gauge_values.loc[common]
                ok = np.isfinite(r) & np.isfinite(g) & (r >= 0) & (g >= 0)
                r, g = r[ok], g[ok]
                row["n_pairs"] = int(len(r))
                if len(r) == 0:
                    row["status"] = "no_valid_pairs"
                else:
                    radar_total, gauge_total = float(r.sum()), float(g.sum())
                    row["radar_total"], row["gauge_total"] = radar_total, gauge_total
                    row["abs_error"] = abs(radar_total - gauge_total)
                    if gauge_total == 0.0:
                        row["status"] = "zero_gauge_total"
                    else:
                        row["bias_ratio"] = radar_total / gauge_total
                        row["rel_error"] = (radar_total - gauge_total) / gauge_total
                    for t, rv, gv in zip(r.index, r.values, g.values):
                        pair_rows.append({
                            "gauge": gid, "time": t, "radar": float(rv),
                            "gauge_value": float(gv), "difference": float(rv - gv),
                        })
            rows.append(row)

        if aggregate == "pairs":
            return pd.DataFrame(
                pair_rows, columns=["gauge", "time", "radar", "gauge_value", "difference"])
        return pd.DataFrame(
            rows,
            columns=["gauge", "radar_total", "gauge_total", "n_pairs", "bias_ratio",
                     "abs_error", "rel_error", "cell_x", "cell_y", "status"],
        ).set_index("gauge")

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _parse_interval(interval: Union[str, pd.Timedelta]) -> pd.Timedelta:
        try:
            delta = pd.Timedelta(interval)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"interval {interval!r} is not a valid duration") from exc
        if pd.isna(delta) or delta <= pd.Timedelta(0):
            raise ValueError(f"interval must be positive, got {interval!r}")
        return delta

    @staticmethod
    def _unpack_grid(grid: Any, times: Optional[Sequence[Any]]) -> Tuple[np.ndarray, pd.DatetimeIndex]:
        if times is None and hasattr(grid, "coords") and "time" in grid.coords:
            times = grid.coords["time"].values
        if times is None:
            raise ValueError("times is required unless grid is a DataArray with a time coordinate")
        raw = np.asarray(getattr(grid, "values", grid))
        if raw.ndim < 2:
            raise ValueError(
                f"grid must have a time axis plus at least one spatial axis, got shape {raw.shape}"
            )
        stamps = pd.DatetimeIndex(pd.to_datetime(list(times)))
        if stamps.isna().any():
            raise ValueError("times must not contain missing (NaT) timestamps")
        if len(stamps) != raw.shape[0]:
            raise ValueError(
                f"times has {len(stamps)} entries but grid has {raw.shape[0]} frames"
            )
        if raw.shape[0] == 0:
            raise ValueError("grid must contain at least one frame")
        if raw.dtype.kind not in "fiu":
            raise ValueError(f"grid must be numeric, got dtype {raw.dtype}")
        return raw, stamps

    @staticmethod
    def _time_issues(stamps: pd.DatetimeIndex, interval: pd.Timedelta) -> Dict[str, Any]:
        duplicates = [pd.Timestamp(t) for t in stamps[stamps.duplicated()].unique()]
        non_monotonic = bool(len(stamps) > 1 and (stamps[1:] < stamps[:-1]).any())
        ordered = stamps.drop_duplicates().sort_values()
        gaps: List[Dict[str, Any]] = []
        irregular: List[Dict[str, Any]] = []
        n_missing = 0
        for earlier, later in zip(ordered[:-1], ordered[1:]):
            step = later - earlier
            if abs(step - interval) <= _GAP_TOLERANCE:
                continue
            ratio = step / interval
            nearest = round(ratio)
            if nearest >= 2 and abs(step - nearest * interval) <= _GAP_TOLERANCE:
                gaps.append({
                    "after": pd.Timestamp(earlier), "before": pd.Timestamp(later),
                    "missing_frames": int(nearest - 1),
                })
                n_missing += int(nearest - 1)
            else:
                irregular.append({
                    "after": pd.Timestamp(earlier), "before": pd.Timestamp(later),
                    "step": step,
                })
        return {
            "duplicates": duplicates,
            "non_monotonic": non_monotonic,
            "gaps": gaps,
            "irregular": irregular,
            "n_missing_frames": n_missing,
            "expected_interval": interval,
        }

    @staticmethod
    def _digest(raw: np.ndarray, stamps: pd.DatetimeIndex) -> str:
        h = hashlib.sha256()
        h.update(f"{raw.dtype.str}|{raw.shape}".encode("ascii"))
        h.update(np.ascontiguousarray(raw).tobytes())
        h.update(np.asarray(stamps.asi8, dtype="<i8").tobytes())
        return h.hexdigest()

    @staticmethod
    def _first_present(coords: Any, names: Sequence[str]) -> Optional[str]:
        for name in names:
            if name in coords:
                return name
        return None

    @staticmethod
    def _half_spacing(axis: np.ndarray) -> float:
        if axis.size < 2:
            return 0.0
        return float(np.median(np.abs(np.diff(axis)))) / 2.0

    @staticmethod
    def _gauge_xy(gauges: Any) -> Tuple[np.ndarray, np.ndarray]:
        geometry = getattr(gauges, "geometry", None)
        if geometry is not None:
            try:
                return (np.asarray(geometry.x, dtype=float), np.asarray(geometry.y, dtype=float))
            except AttributeError:
                pass
        columns = getattr(gauges, "columns", [])
        for xn, yn in (("x", "y"), ("lon", "lat"), ("longitude", "latitude")):
            if xn in columns and yn in columns:
                return (np.asarray(gauges[xn], dtype=float), np.asarray(gauges[yn], dtype=float))
        raise ValueError("gauges needs point geometry or x and y (or lon and lat) columns")
