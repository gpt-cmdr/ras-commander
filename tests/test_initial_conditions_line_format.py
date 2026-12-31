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


# HEC-RAS examples whose station field is not a number: interpolated stations
# in the canal model and a blank station in the 2D-only model.
@pytest.mark.parametrize(
    "project, name, stations",
    [("Rule Operations", "Canal.u01", ["601322.*", "600877.*"]), ("Chippewa_2D", "Chippewa_2D.u04", [""])],
)
def test_text_stations_read_and_write_back_unchanged(tmp_path, project, name, stations):
    path = Path(RasExamples.extract_project(project, output_path=tmp_path)) / name
    original = path.read_bytes()
    frame = RasUnsteady.get_initial_conditions(path)
    assert [s for s in frame["station"] if isinstance(s, str)] == stations

    RasUnsteady.set_initial_conditions(path, frame, auto_set_method=False)
    assert _ic_lines(path.read_bytes()) == _ic_lines(original)


def test_written_starred_station_reads_back(examples, tmp_path):
    path = _copy(examples, "Muncie", "Muncie.u01", tmp_path)
    entry = dict(type="flow", river="White", reach="Muncie", station="1234.5*", value=10.0)
    InitialConditions.write_initial_conditions(path, [entry])
    frame = RasUnsteady.get_initial_conditions(path)
    assert (frame.loc[0, "station"], frame.loc[0, "value"]) == ("1234.5*", 10.0)


@pytest.mark.parametrize(
    "header, method, kwargs, added",
    [
        (b"Use Restart=-1", "restart_file", {"restart_filename": "x.rst"}, [b"Restart Filename=x.rst"]),
        (b"Use Restart= 0", "prior_ws", {"prior_ws_filename": "M.p01.hdf", "prior_ws_profile": "PF 1"},
         [b"Use Prior WS=-1", b"Prior WS Filename=M.p01.hdf", b"Prior WS Profile=PF 1"]),
        (b"Program Version=6.60", "initial_flow_distribution", {}, [b"Use Restart=0"]),
    ],
)
def test_records_added_after_an_unterminated_line_stay_separate(tmp_path, header, method, kwargs, added):
    path = tmp_path / "M.u01"
    path.write_bytes(b"Flow Title=t\r\n" + header)
    RasUnsteady.set_initial_flow_method(path, method, **kwargs)
    assert path.read_bytes().splitlines() == [b"Flow Title=t", header, *added]


def test_ic_lines_added_after_an_unterminated_flag_stay_separate(tmp_path):
    path = tmp_path / "M.u01"
    path.write_bytes(b"Flow Title=t\r\nUse Restart= 0")
    InitialConditions.write_initial_conditions(path, [dict(type="storage", area_name="Pool", value=5.0)])
    assert path.read_bytes().splitlines() == [
        b"Flow Title=t", b"Use Restart= 0", b"Initial Storage Elev=Pool            ,5"
    ]


# Runs of HEC-RAS 6.6 and 7.0.2 on a copy of Muncie, started through RAS Commander, showed how it
# reads these records: "Use Prior WS" alone decides (-1, 1 or True; the last one in the file, and none
# in a description), the name is that of the result file, an empty profile stops the run ("IC Prior WS
# Profile not specified."), and a restart file wins when both are on.
class _Project:
    def check_initialized(self):
        return None


def _flow(tmp_path, text):
    path = tmp_path / "M.u01"
    path.write_text("Flow Title=t\n" + text + "Boundary Location=A\n")
    return path


def test_prior_water_surface_is_switched_on_for_hec_ras(tmp_path):
    path = _flow(tmp_path, "Use Restart=-1\nRestart Filename=x.rst\n")
    RasUnsteady.set_initial_flow_method(
        path, "prior_ws", prior_ws_filename="M.p04.hdf", prior_ws_profile="02JAN1900 01:00:00"
    )
    assert path.read_text().splitlines()[:5] == [
        "Flow Title=t", "Use Restart=0", "Use Prior WS=-1",
        "Prior WS Filename=M.p04.hdf", "Prior WS Profile=02JAN1900 01:00:00",
    ]
    found = RasUnsteady.get_initial_flow_method(path)
    assert found["method"] == "prior_ws" and found["use_prior_ws"] is True
    assert (found["prior_ws_filename"], found["prior_ws_profile"]) == ("M.p04.hdf", "02JAN1900 01:00:00")


@pytest.mark.parametrize("given, written", [
    ("M.p04", "M.p04.hdf"), (r".\Old\M.P04", r".\Old\M.P04.hdf"), ("M.p04.hdf", "M.p04.hdf"),
    ("other.hdf", "other.hdf"), (Path("M.p04"), "M.p04.hdf"), (" M.p04 ", "M.p04.hdf"), ('"M.p04"', "M.p04.hdf"),
])
def test_a_plan_name_becomes_the_name_of_its_results(tmp_path, given, written):
    path = _flow(tmp_path, "Use Restart= 0 \n")
    RasUnsteady.set_initial_flow_method(path, "prior_ws", prior_ws_filename=given, prior_ws_profile="PF 1")
    assert f"Prior WS Filename={written}\n" in path.read_text()


def test_spaces_around_a_profile_are_not_written(tmp_path):
    path = _flow(tmp_path, "Use Restart= 0 \n")
    RasUnsteady.set_initial_flow_method(path, "prior_ws", prior_ws_filename="M.p04", prior_ws_profile="  PF 1  ")
    assert "Prior WS Profile=PF 1\n" in path.read_text()


@pytest.mark.parametrize("profile", [None, "", "  "])
def test_prior_water_surface_needs_a_profile(tmp_path, profile):
    path = _flow(tmp_path, "Use Restart= 0 \n")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="prior_ws_profile is required"):
        RasUnsteady.set_initial_flow_method(
            path, "prior_ws", prior_ws_filename="M.p04.hdf", prior_ws_profile=profile
        )
    assert path.read_bytes() == before


@pytest.mark.parametrize("switch, method", [
    ("", "none"), ("Use Prior WS= 0 \n", "none"), ("Use Prior WS=-1\n", "prior_ws"), ("Use Prior WS=1\n", "prior_ws"),
    ("Use Prior WS=True\n", "prior_ws"), ("Use Prior WS=-1\nUse Prior WS=0\n", "none"),
    ("Use Prior WS=0\nUse Prior WS=-1\n", "prior_ws"),
])
def test_the_switch_alone_decides_about_the_prior_water_surface(tmp_path, switch, method):
    path = _flow(tmp_path, "Use Restart= 0 \n" + switch + "Prior WS Filename=M.p04.hdf\nPrior WS Profile=PF 1\n")
    found = RasUnsteady.get_initial_flow_method(path)
    assert found["method"] == method
    assert found["prior_ws_filename"] == ("M.p04.hdf" if method == "prior_ws" else None)
    assert RasUnsteady.get_prior_ws_filename(path, ras_object=_Project()) == {
        "use_prior_ws": method == "prior_ws", "prior_ws_filename": "M.p04.hdf", "prior_ws_profile": "PF 1",
    }


def test_settings_count_wherever_they_stand_in_the_file(tmp_path):
    """HEC-RAS 6.6 and 7.0.2 read the switches after a boundary too."""
    path = _flow(tmp_path, "Use Restart= 0 \n")
    with path.open("a") as file:
        file.write("Use Prior WS=-1\nPrior WS Filename=M.p04.hdf\nPrior WS Profile=PF 1\nInitial Flow Loc=A\n")
    expected = {"use_prior_ws": True, "prior_ws_filename": "M.p04.hdf", "prior_ws_profile": "PF 1"}
    assert RasUnsteady.get_prior_ws_filename(path, ras_object=_Project()) == expected
    found = RasUnsteady.get_initial_flow_method(path)
    assert found["method"] == "prior_ws" and found["ic_count"] == 1
    assert {key: found[key] for key in expected} == expected
    # What the setter writes, the reader finds, also after a second switch behind the boundary.
    with path.open("a") as file:
        file.write("Use Restart= 0 \n")
    RasUnsteady.set_prior_ws_filename(path, "N.p05.hdf", "PF 2", ras_object=_Project())
    assert RasUnsteady.get_initial_flow_method(path)["prior_ws_filename"] == "N.p05.hdf"


@pytest.mark.parametrize("names", ["", "Prior WS Filename=\nPrior WS Profile= \n"])
def test_blank_names_are_none(tmp_path, names):
    path = _flow(tmp_path, "Use Prior WS=-1\n" + names)
    for found in (RasUnsteady.get_initial_flow_method(path), RasUnsteady.get_prior_ws_filename(path, _Project())):
        assert (found["use_prior_ws"], found["prior_ws_filename"], found["prior_ws_profile"]) == (True, None, None)


@pytest.mark.parametrize("method, kwargs", [
    ("restart_file", {"restart_filename": "x.rst"}), ("initial_flow_distribution", {}), ("none", {}),
])
def test_another_method_switches_the_prior_water_surface_off(tmp_path, method, kwargs):
    path = _flow(tmp_path, "Use Restart= 0 \nUse Prior WS=-1\nPrior WS Filename=M.p04.hdf\nPrior WS Profile=PF 1\n")
    RasUnsteady.set_initial_flow_method(path, method, **kwargs)
    text = path.read_text()
    assert "Use Prior WS=0\n" in text and "Prior WS Filename" not in text
    assert RasUnsteady.get_initial_flow_method(path)["method"] in (method, "none")


@pytest.mark.parametrize("name", [None, "", "  ", '""'])
def test_prior_water_surface_needs_a_file(tmp_path, name):
    path = _flow(tmp_path, "Use Restart= 0 \n")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="prior_ws_filename is required"):
        RasUnsteady.set_initial_flow_method(path, "prior_ws", prior_ws_filename=name, prior_ws_profile="PF 1")
    assert path.read_bytes() == before


def test_set_prior_ws_filename_replaces_what_was_there(tmp_path):
    path = _flow(
        tmp_path,
        "Use Restart= 0 \nUse Prior WS= 0 \nUse Prior WS=0\nPrior WS Filename=old.p01.hdf\nPrior WS Profile=old\n",
    )
    RasUnsteady.set_prior_ws_filename(path, "M.p04", "PF 1", ras_object=_Project())
    assert path.read_text().splitlines() == [
        "Flow Title=t", "Use Restart= 0 ", "Use Prior WS=-1", "Prior WS Filename=M.p04.hdf", "Prior WS Profile=PF 1",
        "Boundary Location=A",
    ]
    assert RasUnsteady.get_prior_ws_filename(path, ras_object=_Project()) == {
        "use_prior_ws": True, "prior_ws_filename": "M.p04.hdf", "prior_ws_profile": "PF 1",
    }


def test_a_switch_that_is_off_already_keeps_its_text(tmp_path):
    path = _flow(tmp_path, "Use Restart= 0 \nUse Prior WS= 0 \n")
    RasUnsteady.set_initial_flow_method(path, "none")
    assert path.read_text().splitlines()[1:3] == ["Use Restart= 0 ", "Use Prior WS= 0 "]


def test_an_unterminated_switch_gets_no_new_line(tmp_path):
    path = tmp_path / "M.u01"
    path.write_bytes(b"Flow Title=t\r\nUse Restart= 0 \r\nUse Prior WS=-1")
    RasUnsteady.set_initial_flow_method(path, "none")
    assert path.read_bytes() == b"Flow Title=t\r\nUse Restart= 0 \r\nUse Prior WS=0"


def test_a_restart_switch_does_not_join_an_unterminated_line(tmp_path):
    path = tmp_path / "M.u01"
    path.write_bytes(b"Flow Title=t\r\nProgram Version=6.60")
    RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project())
    assert path.read_bytes() == b"Flow Title=t\r\nProgram Version=6.60\r\nUse Restart=-1\r\nRestart Filename=x.rst\r\n"


def test_a_restart_file_switches_the_prior_water_surface_off(tmp_path):
    path = _flow(tmp_path, "Use Restart= 0 \nUse Prior WS=-1\nPrior WS Filename=M.p04.hdf\nPrior WS Profile=PF 1\n")
    RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project())
    assert path.read_text().splitlines()[1:4] == ["Use Restart=-1", "Restart Filename=x.rst", "Use Prior WS=0"]
    # Without the restart the run starts from the flows in the file, not from a forgotten result.
    RasUnsteady.set_restart_settings(path, False, ras_object=_Project())
    assert RasUnsteady.get_initial_flow_method(path)["method"] == "none"


def test_no_restart_file_leaves_the_prior_water_surface_on(tmp_path):
    path = _flow(tmp_path, "Use Restart= 0 \nUse Prior WS=-1\nPrior WS Filename=M.p04.hdf\nPrior WS Profile=PF 1\n")
    RasUnsteady.set_restart_settings(path, False, ras_object=_Project())
    assert RasUnsteady.get_initial_flow_method(path)["prior_ws_filename"] == "M.p04.hdf"


DESCRIPTION = (
    "BEGIN FILE DESCRIPTION:\nProgram Version=5.00\nUse Restart=0\nUse Prior WS=-1\nPrior WS Filename=doc.p01.hdf\n"
    "Prior WS Profile=doc\nRestart Filename=doc.rst\nInitial Flow Loc=doc\nEND FILE DESCRIPTION:\n"
)


@pytest.mark.parametrize("change", [
    lambda path: RasUnsteady.set_initial_flow_method(path, "none"),
    lambda path: RasUnsteady.set_initial_flow_method(path, "restart_file", restart_filename="x.rst"),
    lambda path: RasUnsteady.set_prior_ws_filename(path, "M.p04.hdf", "PF 1", ras_object=_Project()),
    lambda path: RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project()),
    lambda path: RasUnsteady.set_restart_settings(path, False, ras_object=_Project()),
])
@pytest.mark.parametrize("header", [
    DESCRIPTION, "Use Restart= 0 \n" + DESCRIPTION, DESCRIPTION + "Use Restart= 0 \n",
], ids=["no switch", "switch before", "switch after"])
def test_text_in_a_description_is_no_setting(tmp_path, change, header):
    path = _flow(tmp_path, "Program Version=6.60\n" + header)
    assert RasUnsteady.get_initial_flow_method(path)["method"] == "none"
    assert RasUnsteady.get_restart_settings(path)["restart_filename"] is None
    assert RasUnsteady.get_prior_ws_filename(path, ras_object=_Project())["prior_ws_filename"] is None
    change(path)
    text = path.read_text()
    assert DESCRIPTION in text
    found = text.replace(DESCRIPTION, "")
    assert found.count("Use Restart=") == 1 and found.startswith("Flow Title=t\nProgram Version=6.60\nUse Restart=")


PRIOR = "Use Prior WS=-1\nPrior WS Filename=doc.p01.hdf\nPrior WS Profile=doc\n"


@pytest.mark.parametrize("text", [
    "BEGIN FILE DESCRIPTION:\nEND DESCRIPTION:\n" + PRIOR + "END FILE DESCRIPTION:\n",
    "BEGIN FILE DESCRIPTION:\nBEGIN DESCRIPTION:\nEND DESCRIPTION:\n" + PRIOR + "END FILE DESCRIPTION:\n",
    "BEGIN FILE DESCRIPTION:\nBEGIN BOUNDARY DESCRIPTION:\n" + PRIOR + "END FILE DESCRIPTION:\n",
    "BEGIN FILE DESCRIPTION:\n" + PRIOR,
], ids=["another end", "another block", "a boundary's block", "no end"])
def test_a_description_ends_only_at_its_own_marker(tmp_path, text):
    """As HEC-RAS 6.6 and 7.0.2 read it."""
    path = _flow(tmp_path, "Use Restart= 0 \n" + text)
    assert RasUnsteady.get_initial_flow_method(path)["method"] == "none"
    RasUnsteady.set_initial_flow_method(path, "none")
    assert text in path.read_text()


def _boundary_description(text):
    return "BEGIN BOUNDARY DESCRIPTION:\n" + text + "END BOUNDARY DESCRIPTION:\n"


@pytest.mark.parametrize("change", [
    lambda path: RasUnsteady.set_initial_flow_method(path, "none"),
    lambda path: RasUnsteady.set_prior_ws_filename(path, "M.p04.hdf", "PF 1", ras_object=_Project()),
    lambda path: RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project()),
])
@pytest.mark.parametrize("before", ["", "END DESCRIPTION:\nEND FILE DESCRIPTION:\n"], ids=["", "other ends"])
def test_text_in_the_description_of_a_boundary_is_no_setting(tmp_path, change, before):
    """HEC-RAS 6.6 and 7.0.2 ignore the prior water surface here, and end the text at its own marker."""
    path = _flow(tmp_path, "Use Restart= 0 \n")
    text = _boundary_description(before + PRIOR + "Restart Filename=doc.rst\nInitial Flow Loc=doc\n")
    with path.open("a") as file:
        file.write(text)
    found = RasUnsteady.get_initial_flow_method(path)
    assert (found["method"], found["ic_count"]) == ("none", 0)
    assert RasUnsteady.get_restart_settings(path)["restart_filename"] is None
    assert RasUnsteady.get_prior_ws_filename(path, ras_object=_Project())["prior_ws_filename"] is None
    change(path)
    assert path.read_text().endswith(text)


@pytest.mark.parametrize("kind", ["DESCRIPTION", "GEOM DESCRIPTION"])
def test_no_other_block_hides_settings_in_a_flow_file(tmp_path, kind):
    """HEC-RAS 6.6 and 7.0.2 start from the prior water surface here."""
    path = _flow(tmp_path, f"Use Restart= 0 \nBEGIN {kind}:\n{PRIOR}END {kind}:\n")
    assert RasUnsteady.get_initial_flow_method(path)["prior_ws_filename"] == "doc.p01.hdf"
    RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project())
    assert "Use Prior WS=0\n" in path.read_text()


@pytest.mark.parametrize("begin, end", [
    ("BEGIN FILE DESCRIPTION: ", "END FILE DESCRIPTION:"),
    (" BEGIN FILE DESCRIPTION:", "END FILE DESCRIPTION:"),
    ("begin file description:", "end file description:"),
    ("BEGIN FILE DESCRIPTION: note", "END FILE DESCRIPTION:"),
    ("BEGIN BOUNDARY DESCRIPTION: ", "END BOUNDARY DESCRIPTION:"),
])
def test_a_marker_with_anything_else_on_its_line_begins_nothing(tmp_path, begin, end):
    """HEC-RAS 6.6 and 7.0.2 start from the prior water surface here."""
    path = _flow(tmp_path, f"Use Restart= 0 \n{begin}\n{PRIOR}{end}\n")
    assert RasUnsteady.get_initial_flow_method(path)["prior_ws_filename"] == "doc.p01.hdf"
    RasUnsteady.set_initial_flow_method(path, "none")
    text = path.read_text()
    assert "Use Prior WS=0\n" in text and "Prior WS Filename=" not in text


@pytest.mark.parametrize("kind", ["FILE", "BOUNDARY"])
@pytest.mark.parametrize("end", ["END {} DESCRIPTION: ", " END {} DESCRIPTION:", "end {} description:"])
def test_a_marker_with_anything_else_on_its_line_ends_nothing(tmp_path, kind, end):
    """HEC-RAS 6.6 and 7.0.2 take the settings for text here."""
    text = f"BEGIN {kind} DESCRIPTION:\n{end.format(kind)}\n{PRIOR}END {kind} DESCRIPTION:\n"
    path = _flow(tmp_path, "Use Restart= 0 \n" + text)
    assert RasUnsteady.get_initial_flow_method(path)["method"] == "none"
    RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project())
    assert text in path.read_text()


def test_the_markers_belong_to_the_description():
    from ras_commander._ras_text import _without_descriptions

    lines = ["BEGIN DESCRIPTION:", "BEGIN GEOM DESCRIPTION:", "END GEOM DESCRIPTION:", "A=1", "END DESCRIPTION:", "B=2"]
    assert list(_without_descriptions(lines)) == ["B=2"]


@pytest.mark.parametrize("change", [
    lambda path: RasUnsteady.set_prior_ws_filename(path, "M.p04.hdf", "PF 1", ras_object=_Project()),
    lambda path: RasUnsteady.set_restart_settings(path, True, "x.rst", ras_object=_Project()),
])
def test_names_in_the_windows_code_page_keep_their_bytes(tmp_path, change):
    path = tmp_path / "M.u01"
    title, boundary = b"Flow Title=R\xedo Grande caf\xe9", b"Boundary Location=R\xedo,Reach,100"
    path.write_bytes(b"\r\n".join([title, b"Use Restart= 0 ", "Note=caf\u00e9".encode("utf-8"), boundary, b""]))
    change(path)
    lines = path.read_bytes().split(b"\r\n")
    assert (lines[0], lines[-3], lines[-2]) == (title, "Note=caf\u00e9".encode("utf-8"), boundary)
