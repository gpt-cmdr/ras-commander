"""Offline contracts for USGS vertical-datum capture and the fail-closed datum helper."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ras_commander.usgs import UsgsVerticalDatum, VerticalDatumError
from ras_commander.usgs import _waterdata_adapter as adapter
from ras_commander.usgs.core import RasUsgsCore

FT_TO_M = 0.3048


# ------------------------------------------------------------ normalization
@pytest.mark.parametrize("raw,expected", [
    ("NAVD88", "NAVD88"), ("navd 88", "NAVD88"), ("NAVD-88", "NAVD88"),
    ("North American Vertical Datum of 1988", "NAVD88"),
    ("NGVD29", "NGVD29"), ("NGVD 29", "NGVD29"), ("ngvd-29", "NGVD29"),
    ("National Geodetic Vertical Datum of 1929", "NGVD29"),
    (" NAVD88 ", "NAVD88"),
])
def test_normalize_known_codes(raw, expected):
    assert UsgsVerticalDatum.normalize_code(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "  ", float("nan"), pd.NA])
def test_normalize_missing_is_none(raw):
    assert UsgsVerticalDatum.normalize_code(raw) is None


def test_normalize_unrecognised_code_is_kept_distinct_not_guessed():
    assert UsgsVerticalDatum.normalize_code("Local Gage Datum") == "LOCAL GAGE DATUM"
    assert UsgsVerticalDatum.normalize_code("local gage datum") == "LOCAL GAGE DATUM"


# ------------------------------------------------------------ fail-closed checks
def test_matching_datums_need_no_offset_and_convert_identity():
    out = UsgsVerticalDatum.convert_elevation(
        [100.0, 101.5], from_datum="NAVD88", to_datum="navd 88")
    np.testing.assert_allclose(out, [100.0, 101.5])


def test_mismatch_without_offset_is_rejected():
    with pytest.raises(VerticalDatumError, match="NGVD29.*NAVD88|NAVD88.*NGVD29"):
        UsgsVerticalDatum.convert_elevation(10.0, from_datum="NGVD29", to_datum="NAVD88")


def test_mismatch_never_silently_zero_offset():
    with pytest.raises(VerticalDatumError):
        UsgsVerticalDatum.resolve_offset("NGVD29", "NAVD88")


@pytest.mark.parametrize("gauge,model", [(None, "NAVD88"), ("NAVD88", None), (None, None), ("", "NAVD88")])
def test_unknown_datum_without_offset_is_rejected(gauge, model):
    with pytest.raises(VerticalDatumError, match="unknown|missing|not recorded"):
        UsgsVerticalDatum.convert_elevation(10.0, from_datum=gauge, to_datum=model)


def test_unknown_datum_requires_explicit_acknowledgement_to_pass():
    out = UsgsVerticalDatum.convert_elevation(
        10.0, from_datum=None, to_datum="NAVD88", assume_same_datum=True)
    assert out == 10.0


def test_assume_same_datum_does_not_override_known_mismatch():
    with pytest.raises(VerticalDatumError):
        UsgsVerticalDatum.convert_elevation(
            10.0, from_datum="NGVD29", to_datum="NAVD88", assume_same_datum=True)


def test_explicit_offset_converts_between_different_datums():
    out = UsgsVerticalDatum.convert_elevation(
        [100.0, 105.0], from_datum="NGVD29", to_datum="NAVD88", datum_offset=0.35)
    np.testing.assert_allclose(out, [100.35, 105.35])


def test_explicit_offset_allows_unknown_gauge_datum():
    out = UsgsVerticalDatum.convert_elevation(
        100.0, from_datum=None, to_datum="NAVD88", datum_offset=-0.5)
    assert out == pytest.approx(99.5)


def test_offset_with_identical_datums_is_ambiguous_and_rejected():
    with pytest.raises(VerticalDatumError, match="identical|same"):
        UsgsVerticalDatum.convert_elevation(
            100.0, from_datum="NAVD88", to_datum="NAVD88", datum_offset=0.35)


def test_zero_offset_with_identical_datums_is_fine():
    assert UsgsVerticalDatum.convert_elevation(
        100.0, from_datum="NAVD88", to_datum="NAVD88", datum_offset=0.0) == 100.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "0.3", True])
def test_invalid_offset_rejected(bad):
    with pytest.raises(VerticalDatumError, match="datum_offset"):
        UsgsVerticalDatum.convert_elevation(
            1.0, from_datum="NGVD29", to_datum="NAVD88", datum_offset=bad)


# ------------------------------------------------------------ units
def test_offset_units_are_converted_into_output_units():
    # 0.1 m offset on feet elevations -> 0.328084 ft
    out = UsgsVerticalDatum.convert_elevation(
        100.0, from_datum="NGVD29", to_datum="NAVD88",
        datum_offset=0.1, datum_offset_units="m", from_units="ft", to_units="ft")
    assert out == pytest.approx(100.0 + 0.1 / FT_TO_M)


def test_elevation_unit_conversion_with_offset():
    # 100 ft NGVD29 + 0.35 ft offset -> metres
    out = UsgsVerticalDatum.convert_elevation(
        100.0, from_datum="NGVD29", to_datum="NAVD88", datum_offset=0.35,
        datum_offset_units="ft", from_units="ft", to_units="m")
    assert out == pytest.approx((100.0 + 0.35) * FT_TO_M)


def test_unit_conversion_alone_needs_matching_datum():
    out = UsgsVerticalDatum.convert_elevation(
        328.084, from_datum="NAVD88", to_datum="NAVD88", from_units="ft", to_units="m")
    assert out == pytest.approx(100.0, abs=1e-3)
    with pytest.raises(VerticalDatumError):
        UsgsVerticalDatum.convert_elevation(
            328.084, from_datum="NGVD29", to_datum="NAVD88", from_units="ft", to_units="m")


@pytest.mark.parametrize("units", ["yards", "", None])
def test_unknown_units_rejected(units):
    with pytest.raises(ValueError, match="units"):
        UsgsVerticalDatum.convert_elevation(
            1.0, from_datum="NAVD88", to_datum="NAVD88", from_units=units)


# ------------------------------------------------------------ containers
def test_series_index_and_name_preserved():
    s = pd.Series([1.0, 2.0], index=pd.date_range("2024-01-01", periods=2, freq="h"), name="stage")
    out = UsgsVerticalDatum.convert_elevation(
        s, from_datum="NGVD29", to_datum="NAVD88", datum_offset=1.0)
    assert isinstance(out, pd.Series) and out.name == "stage"
    assert out.index.equals(s.index)
    assert out.tolist() == [2.0, 3.0]
    assert s.tolist() == [1.0, 2.0]  # input untouched


def test_ndarray_and_nan_passthrough():
    out = UsgsVerticalDatum.convert_elevation(
        np.array([1.0, np.nan]), from_datum="NGVD29", to_datum="NAVD88", datum_offset=1.0)
    assert out[0] == 2.0 and np.isnan(out[1])


# ------------------------------------------------------------ check helper
def test_check_reports_status_without_raising():
    assert UsgsVerticalDatum.check("NAVD88", "NAVD 88")["status"] == "match"
    mismatch = UsgsVerticalDatum.check("NGVD29", "NAVD88")
    assert mismatch["status"] == "mismatch" and mismatch["requires_offset"] is True
    unknown = UsgsVerticalDatum.check(None, "NAVD88")
    assert unknown["status"] == "unknown" and unknown["requires_offset"] is True


# ------------------------------------------------------------ metadata capture
@pytest.fixture
def metadata_service(monkeypatch):
    api = SimpleNamespace(
        get_monitoring_locations=lambda **kw: (pd.DataFrame(), {}),
        get_time_series_metadata=lambda **kw: (pd.DataFrame({"parameter_code": ["00065"]}), {}))
    monkeypatch.setattr(adapter, "_backend", lambda: api)
    monkeypatch.setattr(adapter, "_wait", lambda: None)
    monkeypatch.setattr(RasUsgsCore, "_ensure_dataretrieval", staticmethod(lambda: adapter._WaterDataAdapter))
    return api


def _location(**extra):
    row = dict(monitoring_location_id="USGS-01646500", monitoring_location_name="Public Gauge",
               geometry=[-77.0, 39.0], drainage_area=100.0, altitude=20.0, state_code="24",
               county_name="Example", hydrologic_unit_code="02070008", site_type_code="ST")
    row.update(extra)
    return pd.DataFrame([row])


def test_metadata_records_datum_code_next_to_elevation(metadata_service):
    metadata_service.get_monitoring_locations = lambda **kw: (_location(vertical_datum="NAVD88"), {})
    result = RasUsgsCore.get_gauge_metadata("01646500")
    assert result["gage_datum_ft"] == 20.0
    assert result["gage_datum_code"] == "NAVD88"


@pytest.mark.parametrize("extra", [{}, {"vertical_datum": None}, {"vertical_datum": float("nan")}, {"vertical_datum": ""}])
def test_metadata_datum_code_is_none_when_service_gives_none(metadata_service, extra):
    metadata_service.get_monitoring_locations = lambda **kw: (_location(**extra), {})
    result = RasUsgsCore.get_gauge_metadata("01646500")
    assert result["gage_datum_ft"] == 20.0
    assert result["gage_datum_code"] is None
