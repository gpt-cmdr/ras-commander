"""Date-range checks in RasDss.check_data_availability and check_pathname."""

from datetime import datetime

import pandas as pd
import pytest

from ras_commander import RasDss
from ras_commander.RasValidation import ValidationSeverity

PATHNAME = "/BASIN/SUBBASIN-1/FLOW/01JAN2020/1HOUR/RUN 1/"
BEFORE, INSIDE, AFTER = datetime(2019, 12, 31), datetime(2020, 1, 1, 12), datetime(2020, 1, 3)


@pytest.fixture
def dss_file(tmp_path):
    """Hourly record from 01JAN2020 0000 to 02JAN2020 0000."""
    pytest.importorskip("ras_commander_fast_dss")
    path = tmp_path / "flow.dss"
    index = pd.date_range("2020-01-01", "2020-01-02", freq="h")
    RasDss.write_timeseries(path, PATHNAME, index, list(range(len(index))), units="CFS")
    return path


@pytest.mark.parametrize(
    "start, end, expected_text",
    [
        (None, AFTER, ["ends earlier"]),
        (BEFORE, None, ["starts later"]),
        (INSIDE, AFTER, ["ends earlier"]),
        (BEFORE, INSIDE, ["starts later"]),
        (BEFORE, AFTER, ["starts later", "ends earlier"]),
    ],
)
def test_missing_coverage_is_a_warning(dss_file, start, end, expected_text):
    result = RasDss.check_data_availability(dss_file, PATHNAME, start, end)

    assert result.check_name == "date_coverage"
    assert result.severity is ValidationSeverity.WARNING
    assert result.passed is True
    assert [text for text in ("starts later", "ends earlier") if text in result.message] == expected_text
    assert ("expected_start" in result.details) is ("starts later" in expected_text)
    assert ("expected_end" in result.details) is ("ends earlier" in expected_text)


@pytest.mark.parametrize("start, end", [(None, None), (INSIDE, None), (None, INSIDE), (INSIDE, INSIDE)])
def test_covered_dates_are_not_a_warning(dss_file, start, end):
    result = RasDss.check_data_availability(dss_file, PATHNAME, start, end)

    assert result.severity is ValidationSeverity.INFO
    assert result.passed is True


@pytest.mark.parametrize("end, warns", [("01JAN2020 2400", False), ("02JAN2020 2400", True)])
def test_check_pathname_accepts_hec_end_of_day(dss_file, end, warns):
    report = RasDss.check_pathname(dss_file, PATHNAME, end_date=end)

    assert report.is_valid is True
    assert ("date_coverage" in [r.check_name for r in report.results]) is warns


def test_invalid_date_text_is_rejected(dss_file):
    with pytest.raises(ValueError):
        RasDss.check_data_availability(dss_file, PATHNAME, expected_end="01JAN2020 2430")
