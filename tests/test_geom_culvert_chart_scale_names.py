"""Culvert record fields 7 and 8 are HEC-RAS "Chart #" and "Scale#".

``GeomCulvert`` used to report them as ``InletType`` and ``OutletType``. They
are the FHWA inlet-control chart and the inlet configuration (scale) on that
chart, so the canonical names are now ``ChartID`` and ``ScaleID`` (RASMapper's
names). ``InletType``/``OutletType`` remain as deprecated duplicate columns and
deprecated authoring aliases.

Uses the real Culvert Hydraulics example, whose record is
``Multiple Barrel Culv=2,6,20,40,0.013,0.4,1,8,1,...``: a box culvert on
Chart # 8 (flared wingwalls) with Scale# 1.
"""

from __future__ import annotations

import shutil
import warnings
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.geom import GeomCulvert


@pytest.fixture(scope="module")
def culvert_project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("culvert_chart_scale")
    return Path(RasExamples.extract_project("Culvert Hydraulics", output_path=root))


@pytest.fixture
def geom_file(culvert_project, tmp_path) -> Path:
    target = tmp_path / "Beav_Culvert.g01"
    shutil.copy2(culvert_project / "Beav_Culvert.g01", target)
    return target


def _raw_fields(geom_file: Path) -> list[str]:
    line = next(
        line for line in geom_file.read_text(encoding="utf-8").splitlines()
        if line.startswith("Multiple Barrel Culv=")
    )
    return line.split("=", 1)[1].split(",")


def test_chart_and_scale_are_reported_by_hec_ras_name(geom_file):
    fields = _raw_fields(geom_file)
    culverts = GeomCulvert.get_all(geom_file)
    row = culverts.iloc[0]

    assert (row["ChartID"], row["ScaleID"]) == (int(fields[7]), int(fields[8])) == (8, 1)
    chart = GeomCulvert._allowed_charts(int(row["Shape"]))[row["ChartID"]]
    assert row["ScaleID"] in GeomCulvert._allowed_scales(chart)
    # Deprecated duplicates still carry the same values for existing callers.
    assert (row["InletType"], row["OutletType"]) == (8, 1)
    columns = list(culverts.columns)
    assert columns.index("ScaleID") == columns.index("ChartID") + 1
    assert GeomCulvert.FIELD_GUI_LABELS["ChartID"] == "Chart #"
    assert GeomCulvert.FIELD_GUI_LABELS["ScaleID"] == "Scale#"


def _location(geom_file: Path) -> tuple[str, str, str]:
    row = GeomCulvert.get_all(geom_file).iloc[0]
    return row["River"], row["Reach"], str(row["RS"])


def test_round_trip_of_read_records_is_silent(geom_file):
    original = [field.strip() for field in _raw_fields(geom_file)]
    location = _location(geom_file)
    culverts = GeomCulvert.get_culverts(geom_file, *location)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        GeomCulvert.set_culverts(geom_file, *location, culverts)

    assert [field.strip() for field in _raw_fields(geom_file)] == original


def test_authoring_with_chart_and_scale_ids(geom_file):
    location = _location(geom_file)
    record = GeomCulvert.get_culverts(geom_file, *location).iloc[0].to_dict()
    for name in ("InletType", "OutletType"):
        record.pop(name)
    record.update({"ChartID": 9, "ScaleID": 2})

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        GeomCulvert.set_culverts(geom_file, *location, [record])

    assert _raw_fields(geom_file)[7:9] == ["9", "2"]


def test_deprecated_names_still_author_with_a_warning(geom_file):
    location = _location(geom_file)
    record = GeomCulvert.get_culverts(geom_file, *location).iloc[0].to_dict()
    for name in ("ChartID", "ScaleID"):
        record.pop(name)
    record.update({"InletType": 9, "OutletType": 2})

    with pytest.warns(DeprecationWarning, match="Use 'ChartID'"):
        GeomCulvert.set_culverts(geom_file, *location, [record])

    assert _raw_fields(geom_file)[7:9] == ["9", "2"]


def test_conflicting_new_and_deprecated_values_are_refused(geom_file):
    location = _location(geom_file)
    original = geom_file.read_bytes()
    record = GeomCulvert.get_culverts(geom_file, *location).iloc[0].to_dict()
    record["InletType"] = 9  # edited the deprecated column only

    with pytest.raises(ValueError, match="Set only ChartID"):
        GeomCulvert.set_culverts(geom_file, *location, [record])

    assert geom_file.read_bytes() == original
