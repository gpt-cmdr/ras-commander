"""Initial-condition lines keep HEC-RAS field widths and every decimal.

Real data: BaldEagleCrkMulti2D u07 (flow, storage and RRR lines) and Muncie
u01 (station 15696.24, with its IC line after Restart Filename=).
"""

import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.RasUnsteady import RasUnsteady
from ras_commander.usgs.initial_conditions import InitialConditions

PREFIXES = (b"Initial Flow Loc=", b"Initial Storage Elev=", b"Initial RRR Elev=")


@pytest.fixture(scope="module")
def examples(tmp_path_factory):
    root = tmp_path_factory.mktemp("ras_examples")
    return {
        name: Path(RasExamples.extract_project(name, output_path=root))
        for name in ("BaldEagleCrkMulti2D", "Muncie")
    }


def _copy(examples, project: str, name: str, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / name
    shutil.copy2(examples[project] / name, target)
    return target


def _ic_lines(data: bytes):
    return [line for line in data.splitlines() if line.startswith(PREFIXES)]


CASES = [
    pytest.param(
        "BaldEagleCrkMulti2D", "BaldEagleDamBrk.u07",
        [
            b"Initial Flow Loc=Bald Eagle Cr.  ,Lock Haven      ,137520  ,730",
            b"Initial Storage Elev=193             ,559.7",
        ],
        id="BaldEagle-u07",
    ),
    pytest.param(
        "Muncie", "Muncie.u01",
        [b"Initial Flow Loc=White           ,Muncie          ,15696.24,1000"],
        id="Muncie-u01",
    ),
]


@pytest.mark.parametrize("project, name, expected", CASES)
def test_get_then_set_gives_back_the_same_bytes(examples, tmp_path, project, name, expected):
    path = _copy(examples, project, name, tmp_path)
    original = path.read_bytes()
    assert all(line in _ic_lines(original) for line in expected)

    frame = RasUnsteady.get_initial_conditions(path)
    assert len(frame) == len(_ic_lines(original))
    RasUnsteady.set_initial_conditions(path, frame, auto_set_method=False)
    assert path.read_bytes() == original

    InitialConditions.write_initial_conditions(path, frame.to_dict("records"))
    assert path.read_bytes() == original

    # The default also sets the IC method to initial flow distribution. That keeps
    # "Use Restart= 0" as written and drops only the inert Restart Filename= line.
    RasUnsteady.set_initial_conditions(path, frame)
    assert path.read_bytes() == b"".join(
        line for line in original.splitlines(keepends=True)
        if not line.startswith(b"Restart Filename=")
    )


def test_reader_keeps_station_decimals_and_whole_values(examples, tmp_path):
    path = _copy(examples, "Muncie", "Muncie.u01", tmp_path)
    frame = RasUnsteady.get_initial_conditions(path)
    row = frame[frame["station"] == 15696.24].iloc[0]
    assert (row["river"], row["reach"], row["value"]) == ("White", "Muncie", 1000.0)
    line = InitialConditions.create_ic_line(
        "flow", river=row["river"], reach=row["reach"], station=row["station"], value=row["value"]
    )
    assert line == "Initial Flow Loc=White           ,Muncie          ,15696.24,1000"


def test_u07_rrr_lines_are_written_back_unchanged(examples, tmp_path):
    path = _copy(examples, "BaldEagleCrkMulti2D", "BaldEagleDamBrk.u07", tmp_path)
    rrr_lines = [line for line in _ic_lines(path.read_bytes()) if line.startswith(b"Initial RRR Elev=")]
    assert rrr_lines

    frame = RasUnsteady.get_initial_conditions(path)
    assert set(frame["type"]) == {"flow", "storage", "rrr"}
    written = [
        InitialConditions.create_ic_line(
            "rrr", river=row.river, reach=row.reach, station=row.station, value=row.value
        ).encode()
        for row in frame[frame["type"] == "rrr"].itertuples()
    ]
    assert written == rrr_lines


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        (dict(ic_type="flow", river="Bald Eagle Cr.", reach="Lock Haven", station=137520, value=730),
         "Initial Flow Loc=Bald Eagle Cr.  ,Lock Haven      ,137520  ,730"),
        (dict(ic_type="flow", river="White", reach="Muncie", station=15696.24, value=1000.0),
         "Initial Flow Loc=White           ,Muncie          ,15696.24,1000"),
        (dict(ic_type="storage", area_name="193", value=559.7),
         "Initial Storage Elev=193             ,559.7"),
        (dict(ic_type="rrr", river="Bald Eagle Cr.", reach="Lock Haven", station=81914.0, value=630.0),
         "Initial RRR Elev=Bald Eagle Cr.  ,Lock Haven      ,81914   ,630"),
        # A string station is written as given, so interpolated or dotted text survives.
        (dict(ic_type="flow", river="Baxter River", reach="Upper Reach", station="84816.", value=2000),
         "Initial Flow Loc=Baxter River    ,Upper Reach     ,84816.  ,2000"),
    ],
)
def test_create_ic_line_uses_hec_ras_widths(kwargs, expected):
    assert InitialConditions.create_ic_line(**kwargs) == expected


def test_station_that_does_not_fit_is_refused():
    with pytest.raises(ValueError, match="needs 9 characters; the initial condition station field is 8"):
        InitialConditions.create_ic_line("flow", river="R", reach="R", station=123456.78, value=1)
