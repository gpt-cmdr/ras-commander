"""A failed USGS request must not look like a gauge without data."""

import json

import pandas as pd
import pytest

from ras_commander.usgs import catalog as catalog_module
from ras_commander.usgs.core import RasUsgsCore
from test_usgs_catalog_logging import (
    _FakeRasProject,
    _fake_gauges,
    _fake_metadata,
    _install_fake_dataretrieval,
)


class _Reader:
    """Answers get_iv() with data only on the given days, or raises."""

    def __init__(self, days=(), error=None):
        self.days, self.error, self.asked = set(days), error, []

    def get_iv(self, sites, parameterCd, start, end):
        self.asked.append((start, end))
        if self.error:
            raise self.error
        return (pd.DataFrame({"v": [1.0]}) if start in self.days else pd.DataFrame()), None


def _check(monkeypatch, reader):
    monkeypatch.setattr(RasUsgsCore, "_ensure_dataretrieval", staticmethod(lambda: reader))
    return RasUsgsCore.check_data_availability("01547200", "2016-01-01", "2025-12-31", "flow")


def test_gauge_that_started_later_is_available(monkeypatch):
    result = _check(monkeypatch, _Reader(days=["2025-12-31"]))
    assert result["available"] and result["error"] is None


def test_second_request_only_when_the_first_day_is_empty(monkeypatch):
    reader = _Reader(days=["2016-01-01"])
    assert _check(monkeypatch, reader)["available"]
    assert reader.asked == [("2016-01-01", "2016-01-01")]


def test_no_data_is_not_an_error(monkeypatch):
    result = _check(monkeypatch, _Reader())
    assert not result["available"] and result["error"] is None


def test_failed_request_returns_the_error(monkeypatch):
    result = _check(monkeypatch, _Reader(error=TimeoutError("read timed out")))
    assert not result["available"] and "read timed out" in result["error"]


@pytest.mark.parametrize("error, failed", [("read timed out", 2), (None, 0)])
def test_catalog_summary_lists_failed_downloads(monkeypatch, tmp_path, error, failed):
    _install_fake_dataretrieval(monkeypatch)
    monkeypatch.setattr(
        catalog_module.UsgsGaugeSpatial, "find_gauges_in_project", lambda **kwargs: _fake_gauges())
    monkeypatch.setattr(catalog_module.RasUsgsCore, "get_gauge_metadata", _fake_metadata)
    monkeypatch.setattr(
        catalog_module.RasUsgsCore, "check_data_availability",
        lambda *args, **kwargs: {"available": False, "error": error})
    folder = tmp_path / "USGS Gauge Data"

    summary = catalog_module.UsgsGaugeCatalog.generate_gauge_catalog(
        ras_object=_FakeRasProject(tmp_path), historical_years=1, output_folder=folder,
        parameters=["flow"], rate_limit_rps=0)

    assert len(summary["failed_downloads"]) == failed
    saved = [json.loads(p.read_text()) for p in folder.glob("USGS-*/data_availability.json")]
    assert [entry["flow"].get("error") for entry in saved] == [error, error]
