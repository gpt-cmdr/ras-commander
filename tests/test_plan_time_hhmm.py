"""Plan ``Simulation Date=`` times written as HH:MM (e.g. ``01JAN2000,00:00,15JAN2000,24:00``).

Some HEC-RAS versions write plan times as ``HH:MM`` instead of ``HHMM``.
Readers must accept both forms and give the same datetimes.
"""

from datetime import datetime

import pytest

from ras_commander.hdf.HdfUtils import HdfUtils
from ras_commander.RasFlowOptimization import RasFlowOptimization
from ras_commander.RasProject import _plan_window


@pytest.mark.parametrize("text,expected", [
    ("01JAN2000 0000", datetime(2000, 1, 1, 0, 0)),
    ("01JAN2000 00:00", datetime(2000, 1, 1, 0, 0)),
    ("01JAN2000 13:30", datetime(2000, 1, 1, 13, 30)),
    ("15JAN2000 2400", datetime(2000, 1, 16, 0, 0)),
    ("15JAN2000 24:00", datetime(2000, 1, 16, 0, 0)),
])
def test_parse_ras_window_datetime_accepts_hhmm_and_colon(text, expected):
    assert HdfUtils.parse_ras_window_datetime(text) == expected


def test_parse_ras_window_datetime_still_rejects_garbage():
    with pytest.raises(ValueError):
        HdfUtils.parse_ras_window_datetime("01JAN2000 noon")


@pytest.mark.parametrize("line", [
    "Simulation Date=01JAN2000,0000,15JAN2000,2400",
    "Simulation Date=01JAN2000,00:00,15JAN2000,24:00",
])
def test_project_plan_window_reads_both_time_forms(tmp_path, line):
    plan = tmp_path / "x.p01"
    plan.write_text(f"Plan Title=t\n{line}\n")
    start, end = _plan_window(plan)
    assert (start.replace(tzinfo=None), end.replace(tzinfo=None)) == (datetime(2000, 1, 1), datetime(2000, 1, 16))


@pytest.mark.parametrize("time_text", ["1230", "12:30"])
def test_flow_optimization_start_datetime_with_colon(time_text):
    lines = [f"Simulation Date=05FEB2019,{time_text},06FEB2019,0000\n"]
    assert RasFlowOptimization._simulation_start_datetime(lines) == "05Feb2019 12:30:00"
