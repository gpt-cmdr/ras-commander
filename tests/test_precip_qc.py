"""Offline tests for radar-rainfall QC (``PrecipQc``) and the NaN / timestamp
hardening of ``PrecipMrms.to_hyetograph`` and ``RasPrecipHdf.convert_to_cumulative``.

All fixtures are small synthetic cubes. They test arithmetic and flagging
contracts, not MRMS product behaviour or hydraulic validity.
"""

from __future__ import annotations

import dataclasses
import logging

import numpy as np
import pandas as pd
import pytest

xr = pytest.importorskip("xarray")

from ras_commander import RasPrecipHdf
from ras_commander.precip import PrecipMrms, PrecipQc, PrecipQcReport

HDF_LOGGER = "ras_commander.RasPrecipHdf"
MRMS_LOGGER = "ras_commander.precip.PrecipMrms"


def _cube(values, start="2024-04-10 01:00", freq="h", units="mm"):
    arr = np.asarray(values, dtype=float)
    times = pd.date_range(start, periods=arr.shape[0], freq=freq)
    return xr.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={"time": times, "y": np.arange(arr.shape[1]), "x": np.arange(arr.shape[2])},
        attrs={"units": units},
    )


def _uniform(depths, shape=(2, 2), **kw):
    return _cube([np.full(shape, d, dtype=float) for d in depths], **kw)


# ---------------------------------------------------------------------------
# Silent-bug reproductions (these fail on the pre-fix code)
# ---------------------------------------------------------------------------

def test_to_hyetograph_all_missing_frame_is_not_silently_zero():
    """Bug 1: an all-NaN MRMS frame used to collapse to 0.0 depth."""
    cube = _uniform([2.0, 3.0, 4.0])
    cube.values[1] = np.nan
    with pytest.raises(ValueError, match="entirely missing"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm")


def test_to_hyetograph_preserve_keeps_nan_and_propagates_to_cumulative():
    cube = _uniform([2.0, 3.0, 4.0])
    cube.values[1] = np.nan
    frame = PrecipMrms.to_hyetograph(cube, depth_units="mm", nan_policy="propagate")
    assert frame["incremental_depth"].iloc[0] == 2.0
    assert np.isnan(frame["incremental_depth"].iloc[1])
    assert frame["incremental_depth"].iloc[2] == 4.0
    # Cumulative is unknown after the gap rather than a quiet under-count.
    assert frame["cumulative_depth"].iloc[0] == 2.0
    assert np.isnan(frame["cumulative_depth"].iloc[1])
    assert np.isnan(frame["cumulative_depth"].iloc[2])


def test_to_hyetograph_zero_policy_is_explicit_and_warns(caplog):
    cube = _uniform([2.0, 3.0, 4.0])
    cube.values[1] = np.nan
    with caplog.at_level(logging.WARNING):
        frame = PrecipMrms.to_hyetograph(cube, depth_units="mm", nan_policy="zero")
    assert frame["incremental_depth"].tolist() == [2.0, 0.0, 4.0]
    assert any("entirely missing" in r.getMessage() for r in caplog.records)


def test_to_hyetograph_raise_policy_rejects_any_nan():
    cube = _uniform([2.0, 3.0])
    cube.values[0, 0, 0] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm", nan_policy="raise")


def test_to_hyetograph_partial_holes_average_valid_pixels_and_log(caplog):
    cube = _cube([[[1.0, np.nan], [3.0, 5.0]], [[2.0, 2.0], [2.0, 2.0]]])
    with caplog.at_level(logging.INFO, logger=MRMS_LOGGER):
        frame = PrecipMrms.to_hyetograph(cube, depth_units="mm")
    assert frame["incremental_depth"].iloc[0] == pytest.approx(3.0)
    assert frame["incremental_depth"].iloc[1] == pytest.approx(2.0)
    assert any("partially missing" in r.getMessage() for r in caplog.records)


def test_to_hyetograph_masks_negative_and_sentinel_values():
    """Negative values and MRMS sentinels (-3 no coverage, -9999 missing) are masked."""
    cube = _cube([[[4.0, -3.0], [4.0, -9999.0]], [[2.0, -0.5], [2.0, 2.0]]])
    frame = PrecipMrms.to_hyetograph(cube, depth_units="mm")
    assert frame["incremental_depth"].iloc[0] == pytest.approx(4.0)
    assert frame["incremental_depth"].iloc[1] == pytest.approx(2.0)
    assert (frame["cumulative_depth"].diff().dropna() >= 0).all()


def test_to_hyetograph_all_sentinel_frame_is_treated_as_missing():
    cube = _uniform([2.0, -9999.0, 4.0])
    with pytest.raises(ValueError, match="entirely missing"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm")


def test_to_hyetograph_rejects_duplicate_timestamps():
    cube = _uniform([1.0, 2.0, 3.0])
    cube = cube.assign_coords(time=pd.to_datetime(
        ["2024-04-10 01:00", "2024-04-10 02:00", "2024-04-10 02:00"]))
    with pytest.raises(ValueError, match="unique"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm")


def test_to_hyetograph_rejects_non_monotonic_timestamps():
    cube = _uniform([1.0, 2.0, 3.0])
    cube = cube.assign_coords(time=pd.to_datetime(
        ["2024-04-10 01:00", "2024-04-10 03:00", "2024-04-10 02:00"]))
    with pytest.raises(ValueError, match="increasing"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm")


def test_to_hyetograph_rejects_irregular_intervals():
    cube = _uniform([1.0, 2.0, 3.0])
    cube = cube.assign_coords(time=pd.to_datetime(
        ["2024-04-10 01:00", "2024-04-10 02:00", "2024-04-10 05:00"]))
    with pytest.raises(ValueError, match="regular"):
        PrecipMrms.to_hyetograph(cube, depth_units="mm")


def test_to_hyetograph_rejects_unknown_nan_policy():
    with pytest.raises(ValueError, match="nan_policy"):
        PrecipMrms.to_hyetograph(_uniform([1.0]), nan_policy="fill")


def test_to_hyetograph_clean_input_unchanged():
    frame = PrecipMrms.to_hyetograph(_uniform([1.0, 2.0, 3.0]), depth_units="mm")
    assert frame["incremental_depth"].tolist() == [1.0, 2.0, 3.0]
    assert frame["cumulative_depth"].tolist() == [1.0, 3.0, 6.0]
    assert frame["hour"].tolist() == [1.0, 2.0, 3.0]


HOURLY = pd.date_range("2020-01-01 01:00", periods=3, freq="h")


def _two_by_two(depths):
    return np.array([np.full((2, 2), d, dtype=np.float32) for d in depths])


def test_convert_to_cumulative_all_missing_frame_is_not_silently_zero():
    """Bug 2: an all-NaN time step used to be zero-filled without a word."""
    values = _two_by_two([1.0, np.nan, 3.0])
    with pytest.raises(ValueError, match="entirely missing"):
        RasPrecipHdf.convert_to_cumulative(values, HOURLY, "amount", first_timestep_hours=1.0)


def test_convert_to_cumulative_zero_policy_matches_legacy_and_warns(caplog):
    values = _two_by_two([1.0, np.nan, 3.0])
    with caplog.at_level(logging.WARNING, logger=HDF_LOGGER):
        cumulative, _ = RasPrecipHdf.convert_to_cumulative(
            values, HOURLY, "amount", first_timestep_hours=1.0, nan_policy="zero")
    np.testing.assert_array_equal(cumulative[:, 0, 0], [0, 1, 1, 4])
    assert any("treated as zero" in r.getMessage() for r in caplog.records)


def test_convert_to_cumulative_partial_nan_is_zero_filled_with_counted_warning(caplog):
    values = _two_by_two([1.0, 2.0, 3.0])
    values[1, 0, 0] = np.nan
    with caplog.at_level(logging.WARNING, logger=HDF_LOGGER):
        cumulative, _ = RasPrecipHdf.convert_to_cumulative(
            values, HOURLY, "amount", first_timestep_hours=1.0)
    np.testing.assert_array_equal(cumulative[:, 0, 0], [0, 1, 1, 4])
    np.testing.assert_array_equal(cumulative[:, 1, 1], [0, 1, 3, 6])
    msgs = [r.getMessage() for r in caplog.records]
    assert any("1 non-finite" in m for m in msgs)


def test_convert_to_cumulative_propagate_keeps_nan():
    values = _two_by_two([1.0, 2.0, 3.0])
    values[1, 0, 0] = np.nan
    cumulative, _ = RasPrecipHdf.convert_to_cumulative(
        values, HOURLY, "amount", first_timestep_hours=1.0, nan_policy="propagate")
    assert cumulative[0, 0, 0] == 0 and cumulative[1, 0, 0] == 1
    assert np.isnan(cumulative[2, 0, 0]) and np.isnan(cumulative[3, 0, 0])
    np.testing.assert_array_equal(cumulative[:, 1, 1], [0, 1, 3, 6])


def test_convert_to_cumulative_raise_policy():
    values = _two_by_two([1.0, 2.0, 3.0])
    values[2, 1, 1] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        RasPrecipHdf.convert_to_cumulative(
            values, HOURLY, "amount", first_timestep_hours=1.0, nan_policy="raise")


def test_convert_to_cumulative_negative_values_are_masked_not_subtracted(caplog):
    """A negative depth/sentinel used to make the cumulative series non-monotone."""
    values = _two_by_two([1.0, 2.0, 3.0])
    values[1, 0, 0] = -9999.0
    values[2, 0, 1] = -0.4
    with caplog.at_level(logging.WARNING, logger=HDF_LOGGER):
        cumulative, _ = RasPrecipHdf.convert_to_cumulative(
            values, HOURLY, "amount", first_timestep_hours=1.0)
    assert np.all(np.diff(cumulative, axis=0) >= 0)
    assert any("negative" in r.getMessage() for r in caplog.records)


def test_convert_to_cumulative_rejects_unknown_nan_policy():
    with pytest.raises(ValueError, match="nan_policy"):
        RasPrecipHdf.convert_to_cumulative(
            _two_by_two([1.0, 2.0, 3.0]), HOURLY, "amount", nan_policy="fill")


def test_convert_to_cumulative_rejects_duplicate_timestamps():
    times = pd.to_datetime(["2020-01-01 01:00", "2020-01-01 02:00", "2020-01-01 02:00"])
    with pytest.raises(ValueError, match="strictly increasing"):
        RasPrecipHdf.convert_to_cumulative(_two_by_two([1.0, 2.0, 3.0]), times, "amount")


def test_convert_to_cumulative_rejects_non_monotonic_timestamps():
    times = pd.to_datetime(["2020-01-01 01:00", "2020-01-01 03:00", "2020-01-01 02:00"])
    with pytest.raises(ValueError, match="strictly increasing"):
        RasPrecipHdf.convert_to_cumulative(_two_by_two([1.0, 2.0, 3.0]), times, "amount")


def test_convert_to_cumulative_does_not_modify_caller_array():
    values = _two_by_two([1.0, 2.0, 3.0])
    values[1, 0, 0] = np.nan
    before = values.copy()
    RasPrecipHdf.convert_to_cumulative(values, HOURLY, "amount", first_timestep_hours=1.0)
    np.testing.assert_array_equal(values, before)


# ---------------------------------------------------------------------------
# PrecipQc.scan
# ---------------------------------------------------------------------------

def test_scan_clean_cube_has_no_flags():
    report = PrecipQc.scan(_uniform([1.0, 2.0, 0.0, 3.0]), depth_units="mm", interval="1h")
    assert isinstance(report, PrecipQcReport)
    assert report.passed
    assert report.flags == ()
    assert report.n_frames == 4
    assert report.cumulative_monotone
    assert report.time_issues["gaps"] == ()
    assert set(report.frame_table.columns) >= {
        "time", "n_cells", "n_nan", "n_negative", "n_sentinel", "n_valid",
        "coverage_fraction", "max_depth", "all_missing"}
    assert report.frame_table["coverage_fraction"].tolist() == [1.0] * 4


def test_scan_flags_all_missing_frame_and_partial_holes():
    cube = _cube([
        [[1.0, 1.0], [1.0, 1.0]],
        [[np.nan, np.nan], [np.nan, np.nan]],
        [[1.0, np.nan], [1.0, 1.0]],
    ])
    report = PrecipQc.scan(cube)
    codes = {f.code for f in report.flags}
    assert {"all_missing_frame", "missing_cells"} <= codes
    table = report.frame_table
    assert table["all_missing"].tolist() == [False, True, False]
    assert table["n_nan"].tolist() == [0, 4, 1]
    assert table["coverage_fraction"].tolist() == [1.0, 0.0, 0.75]
    assert report.missing_frame_fraction == pytest.approx(1 / 3)
    assert not report.passed


def test_scan_counts_negative_and_sentinel_separately():
    cube = _cube([[[1.0, -3.0], [-9999.0, -0.5]], [[1.0, 1.0], [1.0, 1.0]]])
    report = PrecipQc.scan(cube, sentinel_values=PrecipQc.MRMS_SENTINELS)
    row = report.frame_table.iloc[0]
    assert (row.n_sentinel, row.n_negative, row.n_valid) == (2, 1, 1)
    assert not report.cumulative_monotone
    codes = {f.code for f in report.flags}
    assert {"sentinel_values", "negative_values"} <= codes


def test_scan_default_has_no_sentinels_so_minus_three_is_just_negative():
    cube = _cube([[[1.0, -3.0]], [[1.0, 1.0]]])
    report = PrecipQc.scan(cube)
    row = report.frame_table.iloc[0]
    assert (row.n_sentinel, row.n_negative) == (0, 1)


def test_scan_negative_policy_raise():
    cube = _cube([[[1.0, -1.0]]])
    with pytest.raises(ValueError, match="negative"):
        PrecipQc.scan(cube, negative_policy="raise")
    with pytest.raises(ValueError, match="negative_policy"):
        PrecipQc.scan(cube, negative_policy="drop")


def test_scan_detects_missing_hour_gap():
    cube = _uniform([1.0, 1.0, 1.0, 1.0])
    cube = cube.assign_coords(time=pd.to_datetime([
        "2024-04-10 01:00", "2024-04-10 02:00", "2024-04-10 05:00", "2024-04-10 06:00"]))
    report = PrecipQc.scan(cube, interval="1h")
    gaps = report.time_issues["gaps"]
    assert len(gaps) == 1
    assert gaps[0]["missing_frames"] == 2
    assert gaps[0]["after"] == pd.Timestamp("2024-04-10 02:00")
    assert "temporal_gap" in {f.code for f in report.flags}


def test_scan_flags_duplicate_and_non_monotonic_times():
    cube = _uniform([1.0, 1.0, 1.0, 1.0])
    cube = cube.assign_coords(time=pd.to_datetime([
        "2024-04-10 01:00", "2024-04-10 02:00", "2024-04-10 02:00", "2024-04-10 01:30"]))
    report = PrecipQc.scan(cube, interval="1h")
    assert report.time_issues["duplicates"] == (pd.Timestamp("2024-04-10 02:00"),)
    assert report.time_issues["non_monotonic"] is True
    codes = {f.code for f in report.flags}
    assert {"duplicate_timestamps", "non_monotonic_timestamps"} <= codes


def test_scan_flags_irregular_spacing_that_is_not_a_whole_number_of_intervals():
    cube = _uniform([1.0, 1.0, 1.0])
    cube = cube.assign_coords(time=pd.to_datetime([
        "2024-04-10 01:00", "2024-04-10 02:00", "2024-04-10 02:20"]))
    report = PrecipQc.scan(cube, interval="1h")
    assert "irregular_interval" in {f.code for f in report.flags}


def test_scan_spike_threshold_is_caller_supplied():
    cube = _cube([[[5.0, 5.0]], [[400.0, 5.0]], [[5.0, 5.0]]])
    unflagged = PrecipQc.scan(cube, max_rate_per_hour=None)
    assert "rate_spike" not in {f.code for f in unflagged.flags}
    flagged = PrecipQc.scan(cube, max_rate_per_hour=300.0)
    assert [t for t in flagged.spike_frames] == [pd.Timestamp("2024-04-10 02:00")]
    assert "rate_spike" in {f.code for f in flagged.flags}
    assert flagged.frame_table["max_rate_per_hour"].tolist() == [5.0, 400.0, 5.0]


def test_scan_rate_scales_with_interval():
    cube = _cube([[[10.0]], [[10.0]]], freq="30min")
    report = PrecipQc.scan(cube, interval="30min", max_rate_per_hour=15.0)
    assert report.frame_table["max_rate_per_hour"].tolist() == [20.0, 20.0]
    assert len(report.spike_frames) == 2


def test_scan_min_coverage_fraction():
    cube = _cube([[[1.0, np.nan], [np.nan, np.nan]], [[1.0, 1.0], [1.0, np.nan]]])
    report = PrecipQc.scan(cube, min_coverage_fraction=0.5)
    low = [f for f in report.flags if f.code == "low_coverage"]
    assert len(low) == 1
    assert low[0].frames == (pd.Timestamp("2024-04-10 01:00"),)


def test_scan_never_modifies_input():
    cube = _cube([[[1.0, np.nan], [-3.0, 5.0]], [[1.0, 1.0], [1.0, 1.0]]])
    before = cube.values.copy()
    PrecipQc.scan(cube, sentinel_values=PrecipQc.MRMS_SENTINELS, max_rate_per_hour=2.0)
    np.testing.assert_array_equal(cube.values, before)


def test_scan_accepts_numpy_with_times_and_requires_times():
    arr = np.ones((3, 2, 2))
    times = pd.date_range("2024-04-10 01:00", periods=3, freq="h")
    report = PrecipQc.scan(arr, times=times)
    assert report.n_frames == 3
    with pytest.raises(ValueError, match="times"):
        PrecipQc.scan(arr)
    with pytest.raises(ValueError, match="times has"):
        PrecipQc.scan(arr, times=times[:2])


def test_scan_accepts_flattened_spatial_axis():
    report = PrecipQc.scan(np.ones((3, 5)), times=pd.date_range("2024-01-01", periods=3, freq="h"))
    assert report.n_cells == 5


def test_scan_rejects_bad_shapes_and_intervals():
    times = pd.date_range("2024-01-01", periods=3, freq="h")
    with pytest.raises(ValueError, match="time"):
        PrecipQc.scan(np.ones(3), times=times)
    with pytest.raises(ValueError, match="interval"):
        PrecipQc.scan(np.ones((3, 2)), times=times, interval="0h")


def test_scan_hash_is_deterministic_and_sensitive_to_data_and_times():
    cube = _uniform([1.0, 2.0, 3.0])
    a = PrecipQc.scan(cube)
    b = PrecipQc.scan(cube.copy(deep=True))
    assert a.input_sha256 == b.input_sha256 and len(a.input_sha256) == 64
    changed = cube.copy(deep=True)
    changed.values[0, 0, 0] += 1e-6
    assert PrecipQc.scan(changed).input_sha256 != a.input_sha256
    shifted = cube.assign_coords(time=cube.time + pd.Timedelta(hours=1))
    assert PrecipQc.scan(shifted).input_sha256 != a.input_sha256


def test_scan_report_is_frozen_and_serializable():
    report = PrecipQc.scan(_uniform([1.0, 2.0]))
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.n_frames = 99
    payload = report.to_dict()
    assert payload["n_frames"] == 2 and payload["passed"] is True
    assert isinstance(report.summary(), str) and "frames" in report.summary()


def test_scan_single_frame_and_empty_inputs():
    one = PrecipQc.scan(_uniform([1.0]))
    assert one.passed and one.time_issues["gaps"] == ()
    with pytest.raises(ValueError, match="at least one"):
        PrecipQc.scan(np.ones((0, 2, 2)), times=[])


# ---------------------------------------------------------------------------
# PrecipQc.check_accumulation_alignment (D-02, PER-CUM / interval-ending stamping)
# ---------------------------------------------------------------------------

def test_alignment_flags_first_block_stamped_at_simulation_start():
    times = pd.date_range("2024-04-10 00:00", periods=4, freq="h")
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 00:00", interval="1h")
    assert result["aligned"] is False
    assert result["frames_ending_at_or_before_start"] == [pd.Timestamp("2024-04-10 00:00")]
    assert any("at or before" in issue for issue in result["issues"])
    assert result["first_block_start"] == pd.Timestamp("2024-04-09 23:00")


def test_alignment_accepts_first_block_ending_one_interval_after_start():
    times = pd.date_range("2024-04-10 01:00", periods=4, freq="h")
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 00:00", interval="1h")
    assert result["aligned"] is True
    assert result["issues"] == []
    assert result["first_block_start"] == pd.Timestamp("2024-04-10 00:00")
    assert result["offset_intervals"] == pytest.approx(1.0)


def test_alignment_flags_phase_offset_and_straddling_block():
    times = pd.date_range("2024-04-10 00:30", periods=3, freq="h")
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 00:00", interval="1h")
    assert result["aligned"] is False  # the first block straddles the start
    assert result["first_block_straddles_start"] is True
    assert result["phase_offset"] == pd.Timedelta(minutes=30)
    assert any("phase" in issue for issue in result["issues"])


def test_alignment_flags_block_straddling_start():
    times = pd.date_range("2024-04-10 00:00", periods=3, freq="h") + pd.Timedelta(minutes=30)
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 01:00", interval="1h")
    assert result["first_block_straddles_start"] is True
    assert result["frames_ending_at_or_before_start"] == [pd.Timestamp("2024-04-10 00:30")]


def test_alignment_interval_beginning_convention():
    times = pd.date_range("2024-04-10 00:00", periods=3, freq="h")
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 00:00", interval="1h", convention="interval-beginning")
    assert result["aligned"] is True
    early = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 01:00", interval="1h", convention="interval-beginning")
    assert early["frames_ending_at_or_before_start"] == [pd.Timestamp("2024-04-10 00:00")]


def test_alignment_validates_arguments():
    times = pd.date_range("2024-04-10 01:00", periods=2, freq="h")
    with pytest.raises(ValueError, match="convention"):
        PrecipQc.check_accumulation_alignment(
            times, simulation_start="2024-04-10", interval="1h", convention="midpoint")
    with pytest.raises(ValueError, match="at least one"):
        PrecipQc.check_accumulation_alignment([], simulation_start="2024-04-10", interval="1h")
    with pytest.raises(ValueError, match="interval"):
        PrecipQc.check_accumulation_alignment(times, simulation_start="2024-04-10", interval="-1h")


# ---------------------------------------------------------------------------
# PrecipQc.gauge_bias
# ---------------------------------------------------------------------------

class _Gauges:
    """Minimal stand-in exposing x/y columns (no geopandas required)."""

    @staticmethod
    def frame():
        return pd.DataFrame({"x": [0.0, 1.0, 50.0], "y": [0.0, 1.0, 50.0]},
                            index=["G1", "G2", "OUT"])


def _gauge_series(times, values):
    return pd.Series(values, index=times)


def test_gauge_bias_event_totals_and_ratio():
    cube = _cube([[[1.0, 0.0], [0.0, 2.0]], [[3.0, 0.0], [0.0, 2.0]]])
    times = cube.time.to_index()
    series = {"G1": _gauge_series(times, [2.0, 2.0]), "G2": _gauge_series(times, [1.0, 1.0])}
    out = PrecipQc.gauge_bias(cube, _Gauges.frame().loc[["G1", "G2"]], series)
    g1 = out.loc["G1"]
    assert g1["radar_total"] == pytest.approx(4.0)
    assert g1["gauge_total"] == pytest.approx(4.0)
    assert g1["bias_ratio"] == pytest.approx(1.0)
    g2 = out.loc["G2"]
    assert g2["radar_total"] == pytest.approx(4.0) and g2["gauge_total"] == pytest.approx(2.0)
    assert g2["bias_ratio"] == pytest.approx(2.0)
    assert g2["abs_error"] == pytest.approx(2.0) and g2["rel_error"] == pytest.approx(1.0)
    assert (out["status"] == "ok").all()


def test_gauge_bias_reports_outside_grid_missing_series_and_zero_gauge():
    cube = _uniform([1.0, 1.0])
    times = cube.time.to_index()
    gauges = _Gauges.frame()
    gauges.loc["ZERO"] = [0.0, 1.0]
    series = {"G1": _gauge_series(times, [1.0, 1.0]),
              "OUT": _gauge_series(times, [1.0, 1.0]),
              "ZERO": _gauge_series(times, [0.0, 0.0])}
    out = PrecipQc.gauge_bias(cube, gauges, series)
    assert out.loc["OUT", "status"] == "outside_grid"
    assert out.loc["G2", "status"] == "no_gauge_series"
    assert out.loc["ZERO", "status"] == "zero_gauge_total"
    assert np.isnan(out.loc["ZERO", "bias_ratio"])
    assert out.loc["G1", "status"] == "ok"


def test_gauge_bias_pairs_only_timestamps_where_both_are_finite():
    cube = _uniform([1.0, 1.0, 1.0])
    cube.values[1] = np.nan
    times = cube.time.to_index()
    series = {"G1": _gauge_series(times, [2.0, 2.0, np.nan])}
    out = PrecipQc.gauge_bias(cube, _Gauges.frame().loc[["G1"]], series)
    assert out.loc["G1", "n_pairs"] == 1
    assert out.loc["G1", "radar_total"] == pytest.approx(1.0)
    assert out.loc["G1", "gauge_total"] == pytest.approx(2.0)


def test_gauge_bias_pairwise_aggregate_returns_one_row_per_pair():
    cube = _uniform([1.0, 3.0])
    times = cube.time.to_index()
    out = PrecipQc.gauge_bias(cube, _Gauges.frame().loc[["G1"]],
                              {"G1": _gauge_series(times, [2.0, 2.0])}, aggregate="pairs")
    assert set(out.columns) == {"gauge", "time", "radar", "gauge_value", "difference"}
    assert out["difference"].tolist() == [-1.0, 1.0]


def test_gauge_bias_validates_inputs():
    cube = _uniform([1.0, 1.0])
    with pytest.raises(ValueError, match="aggregate"):
        PrecipQc.gauge_bias(cube, _Gauges.frame(), {}, aggregate="daily")
    with pytest.raises(ValueError, match="DataArray"):
        PrecipQc.gauge_bias(np.ones((2, 2, 2)), _Gauges.frame(), {})
    with pytest.raises(ValueError, match="x.*y|geometry"):
        PrecipQc.gauge_bias(cube, pd.DataFrame({"a": [1]}), {})


# ---------------------------------------------------------------------------
# Review-driven regressions
# ---------------------------------------------------------------------------

def test_convert_to_cumulative_rate_propagate_ignores_missing_in_discarded_first_frame():
    """A NaN in the undelivered datum frame must not wipe out later rainfall."""
    rates = np.array([[[np.nan]], [[4.0]], [[2.0]]], dtype=np.float32)
    times = pd.to_datetime(["2020-01-01 00:00", "2020-01-01 00:15", "2020-01-01 00:45"])
    cumulative, _ = RasPrecipHdf.convert_to_cumulative(rates, times, "rate", nan_policy="propagate")
    np.testing.assert_allclose(cumulative[:, 0, 0], [0.0, 1.0, 2.0])


def test_convert_to_cumulative_discarded_first_frame_does_not_trigger_missing_frame_error():
    values = _two_by_two([np.nan, 2.0, 3.0])
    cumulative, _ = RasPrecipHdf.convert_to_cumulative(values, HOURLY, "amount")
    np.testing.assert_array_equal(cumulative[:, 0, 0], [0, 2, 5])
    # ...but a missing frame that IS delivered still raises.
    with pytest.raises(ValueError, match="entirely missing"):
        RasPrecipHdf.convert_to_cumulative(_two_by_two([1.0, np.nan, 3.0]), HOURLY, "amount")


def test_alignment_flags_every_block_not_just_the_first():
    times = pd.to_datetime(["2024-04-10 01:00", "2024-04-10 02:30"])
    result = PrecipQc.check_accumulation_alignment(
        times, simulation_start="2024-04-10 00:00", interval="1h")
    assert result["aligned"] is False
    assert result["off_grid_frames"] == [pd.Timestamp("2024-04-10 02:30")]
    assert any("simulation clock" in issue for issue in result["issues"])


def test_scan_and_alignment_reject_missing_timestamps():
    with pytest.raises(ValueError, match="NaT"):
        PrecipQc.scan(np.ones((1, 2, 2)), times=[pd.NaT])
    with pytest.raises(ValueError, match="NaT"):
        PrecipQc.check_accumulation_alignment(
            [pd.NaT], simulation_start="2024-04-10", interval="1h")


@pytest.mark.parametrize("make", [np.array, pd.Series, tuple])
def test_scan_accepts_array_like_sentinels(make):
    cube = _cube([[[1.0, -3.0]], [[1.0, 1.0]]])
    report = PrecipQc.scan(cube, sentinel_values=make([-3.0, -9999.0]))
    assert report.frame_table.iloc[0]["n_sentinel"] == 1


def test_gauge_bias_empty_gauge_table_returns_documented_columns():
    cube = _uniform([1.0, 1.0])
    empty = pd.DataFrame({"x": [], "y": []})
    out = PrecipQc.gauge_bias(cube, empty, {})
    assert out.empty and out.index.name == "gauge"
    assert {"radar_total", "gauge_total", "n_pairs", "bias_ratio", "status"} <= set(out.columns)
    pairs = PrecipQc.gauge_bias(cube, empty, {}, aggregate="pairs")
    assert pairs.empty


def test_report_details_cannot_be_mutated_in_place():
    report = PrecipQc.scan(_uniform([1.0, 2.0]))
    table = report.frame_table
    table.loc[0, "n_valid"] = -1
    assert report.frame_table.loc[0, "n_valid"] == 4
    with pytest.raises(TypeError):
        report.time_issues["gaps"] = ()
    assert isinstance(report.time_issues["gaps"], tuple)
