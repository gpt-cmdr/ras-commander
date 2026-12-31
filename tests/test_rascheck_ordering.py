"""RasCheck must compare neighbouring sections and correctly ordered profiles."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ras_commander.check import RasCheck, _utils
from ras_commander.check.check_floodways import CheckFloodways
from ras_commander.check.check_profiles import CheckProfiles
from ras_commander.hdf.HdfResultsPlan import HdfResultsPlan


def results(flows, wse=None):
    """Two-section steady results; flows maps profile name to discharge."""
    wse = wse or {name: 100 + flow / 1000 for name, flow in flows.items()}
    return pd.DataFrame([
        dict(river="R", reach="A", node_id=station, profile=name, flow=flow,
             wsel=wse[name], top_width=100 + flow / 100, velocity=2 + flow / 1000,
             energy=wse[name] + 0.1)
        for name, flow in flows.items() for station in ("138154.4", "99452.75")
    ])


@pytest.fixture
def steady(monkeypatch):
    def use(frame):
        monkeypatch.setattr(HdfResultsPlan, "get_steady_results",
                            staticmethod(lambda *a, **k: frame))
        monkeypatch.setattr(_utils, "detect_flow_type",
                            lambda *a: _utils.FlowType.STEADY)
    return use


@pytest.mark.parametrize("station, expected", [
    ("138154.4", 138154.4), ("5.29*", 5.29), (" 99 ", 99.0), (b"12.5*", 12.5), (7, 7.0),
])
def test_station_number(station, expected):
    assert _utils.station_number(station) == expected


def test_station_number_without_digits_is_nan():
    assert np.isnan(_utils.station_number("upstream"))


def test_sort_by_station_is_numeric():
    stations = ["99452.75", "138154.4", "5.29*", "bad", "1000", "5.3"]
    frame = pd.DataFrame({"RS": stations})
    downstream = _utils.sort_by_station(frame, "RS")["RS"].tolist()
    assert downstream == ["138154.4", "99452.75", "1000", "5.3", "5.29*", "bad"]
    # Text sorting, the previous behaviour, gives a different order
    assert downstream != sorted(stations, reverse=True)
    assert _utils.sort_by_station(frame, "RS", ascending=True)["RS"].iloc[0] == "5.29*"


@pytest.mark.parametrize("names, expected", [
    (["10yr", "100yr", "50 year"], ["100yr", "50 year", "10yr"]),
    ([".5 year", "2 year", "1 year"], ["2 year", "1 year", ".5 year"]),
    (["10%", "0.2pct", "1% AEP"], ["0.2pct", "1% AEP", "10%"]),
])
def test_order_uses_names(names, expected):
    assert _utils.order_profiles_by_severity(names) == expected


def test_order_uses_discharge_when_names_say_nothing():
    frame = results({"PF 1": 500, "PF 2": 2000, "PF 3": 900})
    assert _utils.order_profiles_by_severity(["PF 1", "PF 2", "PF 3"], frame) == ["PF 2", "PF 3", "PF 1"]


@pytest.mark.parametrize("order", [["10yr", "50yr", "100yr"], ["100yr", "50yr", "10yr"]])
def test_consistent_profiles_raise_no_messages_in_either_order(steady, order):
    steady(results({"10yr": 1000, "50yr": 2000, "100yr": 3000}))
    assert CheckProfiles.check_profiles("unused.hdf", order).messages == []


@pytest.mark.parametrize("order", [["10yr", "100yr"], ["100yr", "10yr"]])
def test_real_inconsistencies_are_still_reported(steady, order):
    steady(results({"10yr": 3000, "100yr": 1000}))
    ids = {m.message_id for m in CheckProfiles.check_profiles("unused.hdf", order).messages}
    assert {"MP_WS_01", "MP_Q_01"} <= ids


def test_floodway_base_matches_floodway_discharge():
    frame = results({"10yr": 1000, "100yr": 3000, "500yr": 5000, "Floodway": 3000})
    profiles = ["10yr", "100yr", "500yr", "Floodway"]
    assert _utils.select_floodway_base_profile(profiles, "Floodway", frame) == "100yr"
    assert _utils.select_floodway_base_profile(["Floodway"], "Floodway", frame) is None


def test_floodway_base_is_matched_section_by_section():
    # Every median is 300, but only 100yr has the floodway discharge at each section
    flows = {"10yr": [100, 300, 300], "100yr": [200, 300, 400], "Floodway": [200, 300, 400]}
    frame = pd.DataFrame([
        dict(river="R", reach="A", node_id=str(i), profile=name, flow=flow)
        for name, values in flows.items() for i, flow in enumerate(values)
    ])
    assert _utils.select_floodway_base_profile(list(flows), "Floodway", frame) == "100yr"


def test_run_all_passes_the_matching_base_profile(steady, monkeypatch, tmp_path):
    import ras_commander.check.check_nt as nt
    import ras_commander.check.check_structures as structures
    import ras_commander.check.check_xs as xs

    steady(results({"10yr": 1000, "100yr": 3000, "Floodway": 3000}))
    empty = SimpleNamespace(messages=[], nt_summary=None, xs_summary=None,
                            struct_summary=None, floodway_summary=None)
    monkeypatch.setattr(_utils, "get_available_profiles", lambda *a: [])
    monkeypatch.setattr(nt.CheckNt, "check_nt", staticmethod(lambda *a: empty))
    monkeypatch.setattr(xs.CheckXs, "check_xs", staticmethod(lambda *a: empty))
    monkeypatch.setattr(structures.CheckStructures, "check_structures", staticmethod(lambda *a: empty))
    seen = []
    monkeypatch.setattr(CheckFloodways, "check_floodways",
                        staticmethod(lambda p, g, base, *a: seen.append(base) or empty))
    RasCheck._run_steady_checks(
        tmp_path / "m.p01.hdf", tmp_path / "m.g01.hdf",
        ["10yr", "100yr", "Floodway"], "Floodway", 1.0, None, _utils.CheckResults())
    assert seen == ["100yr"]
