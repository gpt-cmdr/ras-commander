"""HEC-RAS 7.0.x subhourly inline precipitation timing (issue #398).

``data/precip_subhourly_timing.json`` holds results of native Davis runs.
These tests never launch HEC-RAS.
"""
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

h5py = pytest.importorskip("h5py")

from ras_commander import HdfResultsMesh, RasUnsteady
from ras_commander._precip_timing import affected_version, early_rate_changes
from ras_commander.schemas import DATAFRAME_SCHEMAS

EVIDENCE = json.loads((Path(__file__).parent / "data/precip_subhourly_timing.json").read_text(encoding="utf-8"))
RUNS = EVIDENCE["runs"]
CURVE = EVIDENCE["curve"]
ISSUE_RUN = next(r for r in RUNS if r["run"] == "iss5" and r["version"] == "7.0.2" and r["step_seconds"] == 10)
BASE = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"


def _table(run):
    depths = np.r_[0.0, run["depths_in"]]
    return np.arange(len(depths)) * run["interval_minutes"] / 60, depths


@pytest.mark.parametrize("run", RUNS, ids=lambda r: f"{r['version']}-{r['run']}-{r['step_seconds']}s")
def test_rule_reproduces_native_interval_ends_and_totals(run):
    hours, depths = _table(run)
    changes = early_rate_changes(hours, depths)
    assert np.rint(hours[changes != 0] * 60).astype(int).tolist() == run["early_minutes"]
    predicted = depths.sum() + changes.sum() * run["step_seconds"] / 3600
    assert predicted == pytest.approx(run["native_total_in"], abs=2e-6)


@pytest.mark.parametrize("label, expected", [
    ("7.0", "7.0"), ("7.0.1", "7.0.1"), ("HEC-RAS 7.0.2 October 2026", "7.0.2"),
    (r"C:\Program Files (x86)\HEC\HEC-RAS\7.0\Ras.exe", "7.0"),
    ("6.6", None), ("7.0.3", None), ("7.1", None), ("6.7 Beta 5", None), ("7.0 Beta", None), (None, None),
])
def test_only_demonstrated_versions_match(label, expected):
    assert affected_version(label) == expected


def _write(tmp_path, *, version="7.0.2", step=5, depths=ISSUE_RUN["depths_in"], fixed="False", folder=None):
    path = tmp_path / "Davis.u01"
    path.write_text(
        "Flow Title=Davis format\nBoundary Location=,,,,,area2,,,\nInterval=1HOUR\n"
        "Precipitation Hydrograph= 2\n    0.00    0.25\nDSS Path=\nUse DSS=False\n"
        f"Use Fixed Start Time={fixed}\nFixed Start Date/Time=,\n"
    )
    project = SimpleNamespace(
        check_initialized=lambda: None, project_folder=folder or tmp_path, ras_version=version)
    depths = np.asarray(depths, dtype=float)
    frame = pd.DataFrame(dict(
        hour=np.arange(1, len(depths) + 1) * step / 60,
        incremental_depth=depths, cumulative_depth=depths.cumsum()))
    RasUnsteady.set_precipitation_hyetograph(path, frame, boundary_name="area2", ras_object=project)
    return path.read_bytes()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "computation step early" in r.getMessage()]


@pytest.fixture(autouse=True)
def _capture(caplog, monkeypatch):
    for name in ("ras_commander", "ras_commander.RasUnsteady"):
        monkeypatch.setattr(logging.getLogger(name), "propagate", True)
    caplog.set_level(logging.WARNING)


def test_writer_warns_without_changing_rainfall(tmp_path, caplog):
    affected = _write(tmp_path)
    messages = _warnings(caplog)
    assert len(messages) == 1
    assert "HEC-RAS 7.0.2" in messages[0] and "1 of 12 interval ends" in messages[0]
    assert "+0.0067 depth units per 10 s" in messages[0]
    caplog.clear()
    assert _write(tmp_path, version="6.6") == affected
    assert not _warnings(caplog)


@pytest.mark.parametrize("change", [
    dict(step=15), dict(step=30), dict(step=60),   # intervals that matched in every native run
    dict(depths=[0.1] * 12),                       # no rate change
    dict(fixed="True"),                            # table is clipped to the simulation start
    dict(version="7.0.3"), dict(version=None),
    dict(folder=Path("another-project")),
])
def test_writer_is_quiet_outside_demonstrated_conditions(tmp_path, caplog, change):
    _write(tmp_path, **change)
    assert not _warnings(caplog)


def _plan_hdf(path, *, cumulative=None, version="HEC-RAS 7.0.2 October 2026", kind="PER-CUM"):
    """Store the retained native curve in the plan HDF layout, plus one ghost cell."""
    hours, depths = _table(ISSUE_RUN)
    cumulative = np.asarray(CURVE["cumulative_in"] if cumulative is None else cumulative, dtype="f4")
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(version)
        hdf.create_group("Plan Data/Plan Information").attrs["Computation Time Step Base"] = np.bytes_("10SEC")
        hdf["Geometry/2D Flow Areas/Attributes"] = np.array(
            [(b"area2", 2)], dtype=[("Name", "S16"), ("Cell Count", "i4")])
        table = hdf.create_dataset(
            "Event Conditions/Unsteady/Boundary Conditions/Precipitation Hydrographs/2D: area2",
            data=np.column_stack([hours.astype("f4") / np.float32(24), depths]).astype("f4"))
        table.attrs.update({"2D Flow Area": np.bytes_("area2"), "Data Type": np.bytes_(kind),
                            "Interval": np.bytes_("Days")})
        hdf[f"{BASE}/Time"] = np.asarray(CURVE["seconds"]) / 86400
        if cumulative.size:
            data = hdf.create_dataset(
                f"{BASE}/2D Flow Areas/area2/Cell Cumulative Precipitation Depth",
                data=np.column_stack([cumulative, cumulative, np.zeros_like(cumulative)]), chunks=(7, 3))
            data.attrs["Units"] = np.bytes_("in")
    return path


def test_comparison_reports_native_error_and_known_part(tmp_path):
    path = _plan_hdf(tmp_path / "Davis.p02.hdf")
    before = path.read_bytes()
    result = HdfResultsMesh.compare_precipitation_depths(path)
    assert path.read_bytes() == before
    assert list(result.columns) == [
        c["name"] for c in DATAFRAME_SCHEMAS["precipitation_depth_comparison"]["columns"]]
    row = result.iloc[0]
    assert (row.mesh_name, row.hecras_version, row.units) == ("area2", "7.0.2 October 2026", "in")
    assert row.last_output_hours == pytest.approx(1)
    assert row.authored_depth == pytest.approx(0.5, abs=1e-6)
    assert row.depth_difference == pytest.approx(1 / 150, abs=1e-6)
    assert row.known_timing_difference == pytest.approx(row.depth_difference, abs=1e-6)
    assert row.max_abs_difference_hours >= 25 / 60 - 1e-9
    assert not row.within_tolerance


def test_comparison_passes_matching_rain_and_fails_nan(tmp_path):
    hours, depths = _table(ISSUE_RUN)
    exact = np.interp(np.asarray(CURVE["seconds"]) / 3600, hours, np.cumsum(depths))
    row = HdfResultsMesh.compare_precipitation_depths(
        _plan_hdf(tmp_path / "ok.p01.hdf", cumulative=exact, version="HEC-RAS 6.6 September 2024")).iloc[0]
    assert row.within_tolerance and np.isnan(row.known_timing_difference)
    exact[20] = np.nan
    row = HdfResultsMesh.compare_precipitation_depths(
        _plan_hdf(tmp_path / "nan.p01.hdf", cumulative=exact)).iloc[0]
    assert np.isnan(row.max_abs_difference) and not row.within_tolerance


def test_comparison_refuses_missing_or_unsupported_data(tmp_path):
    path = _plan_hdf(tmp_path / "a.p01.hdf")
    with pytest.raises(ValueError, match="'other'"):
        HdfResultsMesh.compare_precipitation_depths(path, "other")
    with pytest.raises(ValueError, match="tolerance"):
        HdfResultsMesh.compare_precipitation_depths(path, tolerance=-1)
    with pytest.raises(ValueError, match="no 'Cell Cumulative"):
        HdfResultsMesh.compare_precipitation_depths(_plan_hdf(tmp_path / "b.p01.hdf", cumulative=[]))
    with pytest.raises(ValueError, match="INST-VAL"):
        HdfResultsMesh.compare_precipitation_depths(_plan_hdf(tmp_path / "c.p01.hdf", kind="INST-VAL"))
