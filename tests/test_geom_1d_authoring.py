"""1D geometry authoring regressions: vertical faces, new ineffective records,
and reach/junction authoring.

Every case uses a real HEC-RAS example project. Unchanged geometry must survive
byte for byte (after the library's native CRLF serialization). Native HEC-RAS
7.0.2 acceptance is an opt-in integration test at the end of this module.
"""

import os
import platform
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ras_commander import RasExamples
from ras_commander.geom import GeomCrossSection, GeomNetwork, GeomParser

HECRAS_INTEGRATION_ENV = "RAS_COMMANDER_RUN_HECRAS_INTEGRATION"


def _extract(project: str, tmp_path: Path, suffix: str) -> Path:
    return Path(
        RasExamples.extract_project(
            project, output_path=tmp_path / "examples", suffix=suffix
        )
    )


def _crlf_lines(path: Path) -> list[str]:
    """Lines of a file as the library writes them (CRLF, normalized)."""
    text = path.read_bytes().decode("utf-8", errors="surrogateescape")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.split("\n")


def _write_crlf(path: Path, lines: list[str]) -> None:
    path.write_bytes("\r\n".join(lines).encode("utf-8", errors="surrogateescape"))


def _xs_span(lines: list[str], river: str, reach: str, rs: str) -> tuple[int, int]:
    """Line span of one cross section (test-side fixture slicing only)."""
    reach_line = f"River Reach={river:<16},{reach}"
    in_reach = False
    start = None
    for idx, line in enumerate(lines):
        if line.startswith("River Reach="):
            if start is not None:
                return start, idx
            in_reach = line.startswith(reach_line)
        elif line.startswith("Type RM Length L Ch R ="):
            if start is not None:
                return start, idx
            if in_reach and line.split(",")[1].strip() == rs:
                start = idx
        elif start is not None and line.startswith(("LCMann", "Chan Stop Cuts")):
            return start, idx
    raise AssertionError(f"XS {river}/{reach}/{rs} not found")


# --------------------------------------------------------------------------
# Gap 1: vertical faces in station/elevation data
# --------------------------------------------------------------------------

MUNCIE = ("White", "Muncie", "15696.24")


@pytest.fixture
def muncie_geom(tmp_path):
    project = _extract("Muncie", tmp_path, "geom_1d_authoring")
    return project / "Muncie.g01"


def _with_vertical_wall(sta_elev: pd.DataFrame, index: int, rise: float) -> pd.DataFrame:
    """Insert a wall top directly above point ``index`` at the same station."""
    top = pd.DataFrame(
        {
            "Station": [sta_elev["Station"].iloc[index]],
            "Elevation": [sta_elev["Elevation"].iloc[index] + rise],
        }
    )
    return pd.concat(
        [sta_elev.iloc[:index], top, sta_elev.iloc[index:]], ignore_index=True
    )


def test_set_station_elevation_writes_vertical_face_and_reads_it_back(muncie_geom):
    river, reach, rs = MUNCIE
    original = _crlf_lines(muncie_geom)
    sta_elev = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    banks = GeomCrossSection.get_bank_stations(muncie_geom, river, reach, rs)
    wall_index = 3
    edited = _with_vertical_wall(sta_elev[["Station", "Elevation"]], wall_index, 6.5)

    GeomCrossSection.set_station_elevation(muncie_geom, river, reach, rs, edited)

    readback = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    pd.testing.assert_frame_equal(
        readback[["Station", "Elevation"]].reset_index(drop=True),
        edited.reset_index(drop=True),
        check_dtype=False,
    )
    wall = readback.iloc[wall_index : wall_index + 2]
    assert wall["Station"].nunique() == 1
    assert wall["Elevation"].tolist() == [
        sta_elev["Elevation"].iloc[wall_index] + 6.5,
        sta_elev["Elevation"].iloc[wall_index],
    ]
    assert GeomCrossSection.get_bank_stations(muncie_geom, river, reach, rs) == banks

    # Only the #Sta/Elev count and data lines change.
    updated = _crlf_lines(muncie_geom)
    header = next(i for i, line in enumerate(original) if line.startswith("#Sta/Elev=")
                  and i > _xs_span(original, river, reach, rs)[0])
    old_end = header + 1 + -(-len(sta_elev) * 2 // 10)
    new_end = header + 1 + -(-len(edited) * 2 // 10)
    assert updated[:header] == original[:header]
    assert updated[header] == f"#Sta/Elev= {len(edited)}"
    assert updated[new_end:] == original[old_end:]


def test_set_station_elevation_snaps_both_points_of_a_vertical_face_to_a_bank(muncie_geom):
    river, reach, rs = MUNCIE
    sta_elev = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    left_bank, right_bank = GeomCrossSection.get_bank_stations(muncie_geom, river, reach, rs)
    bank_index = sta_elev.index[sta_elev["Station"] == left_bank][0]
    edited = _with_vertical_wall(sta_elev[["Station", "Elevation"]], bank_index, 4.0)
    edited.loc[[bank_index, bank_index + 1], "Station"] = left_bank + 0.004

    GeomCrossSection.set_station_elevation(muncie_geom, river, reach, rs, edited)

    readback = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    assert readback["Station"].iloc[bank_index : bank_index + 2].tolist() == [
        left_bank,
        left_bank,
    ]
    assert len(readback) == len(edited)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda df: df.iloc[[0, 2, 1] + list(range(3, len(df)))], "ascending order"),
        (
            lambda df: _with_vertical_wall(_with_vertical_wall(df, 3, 2.0), 3, 2.0),
            "More than two consecutive points",
        ),
    ],
    ids=["decreasing", "three_at_one_station"],
)
def test_set_station_elevation_rejects_invalid_station_order(muncie_geom, mutate, message):
    river, reach, rs = MUNCIE
    before = muncie_geom.read_bytes()
    sta_elev = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    bad = mutate(sta_elev[["Station", "Elevation"]].reset_index(drop=True))
    with pytest.raises(ValueError, match=message):
        GeomCrossSection.set_station_elevation(muncie_geom, river, reach, rs, bad)
    assert muncie_geom.read_bytes() == before


# --------------------------------------------------------------------------
# Gap 2: creating ineffective flow records
# --------------------------------------------------------------------------

JUNCTION_PROJECT = "JunctionHydraulics"
JUNCTION_GEOM = "JunctionHydraulics.g02"


@pytest.fixture
def junction_geom(tmp_path):
    return _extract(JUNCTION_PROJECT, tmp_path, "geom_1d_authoring") / JUNCTION_GEOM


def _ineff_span(lines: list[str], xs_start: int, xs_end: int) -> tuple[int, int]:
    header = next(
        i for i in range(xs_start, xs_end) if lines[i].startswith("#XS Ineff=")
    )
    end = next(
        i for i in range(header, xs_end) if lines[i].startswith("Permanent Ineff=")
    ) + 2
    return header, end


@pytest.mark.parametrize(
    ("river", "reach", "rs", "fmt_flag"),
    [
        ("Butte Cr.", "Butte Cr.", "0.24", -1),
        ("Fall River", "Upper Reach", "10.11", -1),
    ],
)
def test_recreating_a_removed_native_ineffective_record_is_byte_exact(
    junction_geom, river, reach, rs, fmt_flag
):
    """Remove a native #XS Ineff block, recreate it via the API, compare bytes."""
    native = _crlf_lines(junction_geom)
    frame, flag, permanent = GeomCrossSection.get_ineffective_flow(
        junction_geom, river, reach, rs
    )
    assert flag == fmt_flag
    xs_start, xs_end = _xs_span(native, river, reach, rs)
    start, end = _ineff_span(native, xs_start, xs_end)
    _write_crlf(junction_geom, native[:start] + native[end:])
    assert GeomCrossSection.get_ineffective_flow(junction_geom, river, reach, rs) == (
        None,
        None,
        None,
    )

    GeomCrossSection.set_ineffective_flow(
        junction_geom, river, reach, rs, frame, flag, permanent
    )

    assert _crlf_lines(junction_geom) == native


def test_recreating_a_native_normal_mode_record_is_byte_exact(junction_geom):
    native = _crlf_lines(junction_geom)
    target = None
    for _, row in GeomCrossSection.get_cross_sections(junction_geom).iterrows():
        frame, flag, permanent = GeomCrossSection.get_ineffective_flow(
            junction_geom, row["River"], row["Reach"], str(row["RS"])
        )
        if flag == 0:
            target = (row["River"], row["Reach"], str(row["RS"]), frame, flag, permanent)
            break
    assert target is not None, "expected a native normal-mode record"
    river, reach, rs, frame, flag, permanent = target
    xs_start, xs_end = _xs_span(native, river, reach, rs)
    start, end = _ineff_span(native, xs_start, xs_end)
    assert native[start] == "#XS Ineff= 2 , 0 "
    _write_crlf(junction_geom, native[:start] + native[end:])

    GeomCrossSection.set_ineffective_flow(
        junction_geom, river, reach, rs, frame, flag, permanent
    )

    assert _crlf_lines(junction_geom) == native


def test_create_blocked_ineffective_record_on_cross_section_without_one(muncie_geom):
    river, reach, rs = MUNCIE
    assert GeomCrossSection.get_ineffective_flow(muncie_geom, river, reach, rs)[0] is None
    original = _crlf_lines(muncie_geom)
    blocks = pd.DataFrame(
        {
            "left_station": [0.0, 1190.25],
            "right_station": [412.5, 1700.0],
            "elevation": [952.5518, 951.0],
        }
    )

    GeomCrossSection.set_ineffective_flow(
        muncie_geom, river, reach, rs, blocks, fmt_flag=-1, permanent_flags=[False, True]
    )

    frame, flag, permanent = GeomCrossSection.get_ineffective_flow(
        muncie_geom, river, reach, rs
    )
    np.testing.assert_array_equal(frame.to_numpy(), blocks.to_numpy())
    assert flag == -1
    assert permanent == [False, True]

    updated = _crlf_lines(muncie_geom)
    xs_start, xs_end = _xs_span(updated, river, reach, rs)
    start, end = _ineff_span(updated, xs_start, xs_end)
    assert updated[start:end] == [
        "#XS Ineff= 2 ,-1 ",
        "       0   412.5952.5518 1190.25    1700     951",
        "Permanent Ineff=",
        "       F       T",
    ]
    # Native placement: directly after the #Mann data, before Bank Sta=.
    assert updated[start - 2].startswith("#Mann=")
    assert updated[end].startswith("Bank Sta=")
    assert updated[:start] + updated[end:] == original


def test_create_normal_ineffective_record_with_one_side(muncie_geom):
    river, reach, rs = MUNCIE
    original = _crlf_lines(muncie_geom)
    left_only = pd.DataFrame(
        {
            "left_station": [np.nan, np.nan],
            "right_station": [420.0, np.nan],
            "elevation": [955.25, np.nan],
        }
    )

    GeomCrossSection.set_ineffective_flow(muncie_geom, river, reach, rs, left_only)

    frame, flag, permanent = GeomCrossSection.get_ineffective_flow(
        muncie_geom, river, reach, rs
    )
    np.testing.assert_array_equal(frame.to_numpy(), left_only.to_numpy())
    assert (flag, permanent) == (0, [False, False])
    updated = _crlf_lines(muncie_geom)
    xs_start, xs_end = _xs_span(updated, river, reach, rs)
    start, end = _ineff_span(updated, xs_start, xs_end)
    assert updated[start:end] == [
        "#XS Ineff= 2 , 0 ",
        "             420  955.25                        ",
        "Permanent Ineff=",
        "       F       F",
    ]
    assert updated[:start] + updated[end:] == original


@pytest.mark.parametrize(
    ("frame", "fmt_flag", "message"),
    [
        ([[np.nan, 10.0, 900.0]], 0, "exactly two rows|two normal L/R rows"),
        ([[0.0, 10.0, 900.0], [5.0, 20.0, 900.0]], -1, "non-overlapping"),
        ([[10.0, 10.0, 900.0]], -1, "left_station < right_station"),
        ([[0.0, np.nan, 900.0]], -1, "finite values|Blank ineffective flow slots"),
        ([[np.nan, np.nan, np.nan], [np.nan, np.nan, np.nan]], 0, "at least one side"),
    ],
    ids=["normal_one_row", "blocked_overlap", "blocked_zero_width", "blocked_blank", "normal_empty"],
)
def test_create_ineffective_record_validates_before_writing(muncie_geom, frame, fmt_flag, message):
    river, reach, rs = MUNCIE
    before = muncie_geom.read_bytes()
    df = pd.DataFrame(frame, columns=["left_station", "right_station", "elevation"])
    with pytest.raises(ValueError, match=message):
        GeomCrossSection.set_ineffective_flow(muncie_geom, river, reach, rs, df, fmt_flag)
    assert muncie_geom.read_bytes() == before
    assert not list(muncie_geom.parent.glob("Muncie.g01.bak*"))


def test_create_ineffective_record_with_empty_frame_is_a_no_op(muncie_geom):
    river, reach, rs = MUNCIE
    before = muncie_geom.read_bytes()
    empty = pd.DataFrame(columns=["left_station", "right_station", "elevation"])
    GeomCrossSection.set_ineffective_flow(muncie_geom, river, reach, rs, empty, -1)
    assert muncie_geom.read_bytes() == before


# --------------------------------------------------------------------------
# Gap 3: reaches and junctions
# --------------------------------------------------------------------------


def _remove_reach_and_junction(geom_file: Path, river: str, reach: str):
    """Strip the (last) reach block and the only junction; return the pieces."""
    native = _crlf_lines(geom_file)
    j0 = next(i for i, line in enumerate(native) if line.startswith("Junct Name="))
    j1 = next(i for i in range(j0, len(native)) if not native[i].strip())
    r0 = next(
        i for i, line in enumerate(native) if line.startswith(f"River Reach={river:<16},{reach}")
    )
    r1 = next(
        i for i in range(r0 + 1, len(native))
        if native[i].startswith(("River Reach=", "LCMann", "Chan Stop Cuts", "Storage Area="))
    )
    reach_block = native[r0:r1]
    cross_sections = []
    for line in reach_block:
        if line.startswith("Type RM Length L Ch R ="):
            cross_sections.append([line])
        elif cross_sections:
            cross_sections[-1].append(line)
    text_xy = next(
        line for line in reach_block if line.startswith("Rch Text X Y=")
    ).split("=", 1)[1].split(",")
    _write_crlf(geom_file, native[:j0] + native[j1 + 1 : r0] + native[r1:])
    return native, cross_sections, (float(text_xy[0]), float(text_xy[1]))


@pytest.mark.parametrize(
    ("project", "geom_name", "river", "reach"),
    [
        (JUNCTION_PROJECT, JUNCTION_GEOM, "Fall River", "Lower Reach"),
        ("Example 24 - Mannings-n-Calibration", "Manning'snCalibra.g01", "Mississippi", "Lower Miss."),
    ],
    ids=["JunctionHydraulics_6.30", "Example24_6.50"],
)
def test_add_reach_and_junction_round_trip_native_geometry_byte_for_byte(
    tmp_path, project, geom_name, river, reach
):
    geom_file = _extract(project, tmp_path, "geom_network") / geom_name
    source_copy = tmp_path / "source.g01"
    source_copy.write_bytes(geom_file.read_bytes())
    centerlines = GeomParser.get_river_centerlines(source_copy)
    centerline = centerlines[
        (centerlines["river"] == river) & (centerlines["reach"] == reach)
    ].geometry.iloc[0]
    junction = GeomNetwork.get_junctions(source_copy).iloc[0]
    native, cross_sections, text_xy = _remove_reach_and_junction(geom_file, river, reach)
    assert GeomNetwork.get_junctions(geom_file).empty

    GeomNetwork.add_reach(
        geom_file, river, reach, centerline, cross_sections=cross_sections, text_xy=text_xy
    )
    GeomNetwork.add_junction(
        geom_file,
        junction["name"],
        upstream=junction["upstream"],
        downstream=junction["downstream"],
        lengths=junction["lengths"],
        angles=junction["angles"],
        location=(junction["x"], junction["y"]),
        text_location=(junction["text_x"], junction["text_y"]),
        description=junction["description"],
        junction_flags=junction["junction_flags"],
    )

    assert _crlf_lines(geom_file) == native
    assert len(list(geom_file.parent.glob(f"{geom_name}.bak*"))) >= 1


def test_get_junctions_reads_native_junction(junction_geom):
    junctions = GeomNetwork.get_junctions(junction_geom)
    assert len(junctions) == 1
    row = junctions.iloc[0]
    assert row["name"] == "Sutter"
    assert row["description"] == "FLow confluence of Yolo and Butte Creek"
    assert row["junction_flags"] == [0, 0, 0, -1]
    assert (row["x"], row["y"]) == (0.4030612, 0.472973)
    assert row["upstream"] == [("Fall River", "Upper Reach"), ("Butte Cr.", "Butte Cr.")]
    assert row["downstream"] == [("Fall River", "Lower Reach")]
    assert row["lengths"] == [100.0, 120.0]
    assert row["angles"] == [None, None]


def _channel_xs(river: str, reach: str, rs: str, invert: float):
    profile = pd.DataFrame(
        {
            "Station": [0.0, 40.0, 50.0, 60.0, 100.0],
            "Elevation": [invert + 12, invert + 4, invert, invert + 4, invert + 12],
        }
    )
    return GeomCrossSection.build_cross_section(
        river=river,
        reach=reach,
        rs=rs,
        station_elevation=profile,
        bank_left=40.0,
        bank_right=60.0,
        n_lob=0.06,
        n_channel=0.035,
        n_rob=0.06,
        length_left=200.0,
        length_channel=200.0,
        length_right=200.0,
    )


def test_add_reach_with_built_cross_sections_reads_back(junction_geom):
    xs_up = _channel_xs("Side Channel", "Spill", "0.5", 80.0)
    xs_dn = _channel_xs("Side Channel", "Spill", "0.3", 79.0)
    centerline = [(0.45, 0.50), (0.50, 0.45), (0.55, 0.40)]
    before = GeomCrossSection.get_cross_sections(junction_geom)

    GeomNetwork.add_reach(
        junction_geom, "Side Channel", "Spill", centerline, cross_sections=[xs_up, xs_dn]
    )

    lines = _crlf_lines(junction_geom)
    header = lines.index("River Reach=Side Channel    ,Spill           ")
    assert lines[header + 1 : header + 7] == [
        "Reach XY= 3 ",
        "            0.45             0.5             0.5            0.45",
        "            0.55             0.4",
        "Rch Text X Y=0.5,0.45",
        "Reverse River Text= 0 ",
        "",
    ]
    assert lines[header - 1] == ""
    assert lines[header + 7].startswith("Type RM Length L Ch R = 1 ,0.5,")
    after_reach = next(i for i in range(header, len(lines)) if lines[i].startswith("LCMann Time="))
    assert lines[after_reach - 1] == ""
    xs = GeomCrossSection.get_cross_sections(junction_geom)
    added = xs[(xs["River"] == "Side Channel") & (xs["Reach"] == "Spill")]
    assert added["RS"].astype(str).tolist() == ["0.5", "0.3"]
    assert len(xs) == len(before) + 2
    centerlines = GeomParser.get_river_centerlines(junction_geom)
    added_line = centerlines[centerlines["reach"] == "Spill"].geometry.iloc[0]
    assert list(added_line.coords) == centerline
    sta_elev = GeomCrossSection.get_station_elevation(junction_geom, "Side Channel", "Spill", "0.3")
    assert sta_elev["Elevation"].min() == 79.0


def test_add_reach_appends_user_specified_reach_order(tmp_path):
    geom_file = _extract("Example 10 - Stream Junction", tmp_path, "geom_network") / "JUNCTION.g01"
    GeomNetwork.add_reach(
        geom_file,
        "Spring Creek",
        "Tail Reach",
        [(0.42, 0.22), (0.40, 0.10)],
        cross_sections=[_channel_xs("Spring Creek", "Tail Reach", "9.9", 50.0)],
    )
    lines = _crlf_lines(geom_file)
    order = [line for line in lines if line.startswith("User Specified Reach Order=")]
    assert order[-1] == "User Specified Reach Order=Spring Creek    ,Tail Reach      "
    assert lines.index(order[-1]) == lines.index(order[-2]) + 1
    tail = lines.index("River Reach=Spring Creek    ,Tail Reach      ")
    assert tail < lines.index("Chan Stop Cuts=-1 ")


def test_add_reach_validates_before_writing(junction_geom):
    before = junction_geom.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        GeomNetwork.add_reach(junction_geom, "Fall River", "Lower Reach", [(0, 0), (1, 1)])
    with pytest.raises(ValueError, match="descending"):
        GeomNetwork.add_reach(
            junction_geom, "New", "Reach", [(0, 0), (1, 1)],
            cross_sections=[_channel_xs("New", "Reach", "1", 0.0), _channel_xs("New", "Reach", "2", 0.0)],
        )
    with pytest.raises(ValueError, match="does not belong"):
        GeomNetwork.add_reach(
            junction_geom, "New", "Reach", [(0, 0), (1, 1)],
            cross_sections=[_channel_xs("Other", "Reach", "1", 0.0)],
        )
    with pytest.raises(ValueError, match="commas"):
        GeomNetwork.add_reach(junction_geom, "New,River", "Reach", [(0, 0), (1, 1)])
    with pytest.raises(ValueError, match="two points"):
        GeomNetwork.add_reach(junction_geom, "New", "Reach", [(0, 0)])
    assert junction_geom.read_bytes() == before


def test_add_junction_validates_before_writing(junction_geom):
    before = junction_geom.read_bytes()
    upstream = [("Fall River", "Upper Reach"), ("Butte Cr.", "Butte Cr.")]
    downstream = [("Fall River", "Lower Reach")]
    with pytest.raises(ValueError, match="already joins junction Sutter"):
        GeomNetwork.add_junction(junction_geom, "Second", upstream, downstream, [1, 2])
    with pytest.raises(ValueError, match="not found"):
        GeomNetwork.add_junction(
            junction_geom, "Second", [("No", "Reach"), ("Butte Cr.", "Butte Cr.")],
            downstream, [1, 2],
        )
    with pytest.raises(ValueError, match="already exists"):
        GeomNetwork.add_junction(junction_geom, "Sutter", upstream, downstream, [1, 2])
    with pytest.raises(ValueError, match="Expected 2 junction lengths"):
        GeomNetwork.add_junction(junction_geom, "Second", upstream, downstream, [1])
    with pytest.raises(ValueError, match="confluence"):
        GeomNetwork.add_junction(
            junction_geom, "Second", upstream, downstream + [("Butte Cr.", "Butte Cr.")], [1, 2, 3]
        )
    with pytest.raises(ValueError, match="junction_flags"):
        GeomNetwork.add_junction(
            junction_geom, "Second", upstream, downstream, [1, 2],
            junction_flags=(0, 0, 0),
        )
    assert junction_geom.read_bytes() == before


# --------------------------------------------------------------------------
# Native HEC-RAS 7.0.2 acceptance (opt-in)
# --------------------------------------------------------------------------


def _rebuild_reach_nodes(geom: Path, river: str, reach: str) -> list:
    """Rebuild a reach's type-1 sections with build_cross_section().

    Structure nodes (bridges, culverts) are passed through as native text.
    """
    xs_df = GeomCrossSection.get_cross_sections(geom)
    xs_df = xs_df[(xs_df["River"] == river) & (xs_df["Reach"] == reach)]
    built = {}
    for _, row in xs_df[xs_df["Type"].astype(int) == 1].iterrows():
        rs = str(row["RS"])
        n_values = GeomCrossSection.get_mannings_n(geom, river, reach, rs)["n_value"].tolist()
        left, right = GeomCrossSection.get_bank_stations(geom, river, reach, rs)
        built[rs] = GeomCrossSection.build_cross_section(
            river=river,
            reach=reach,
            rs=rs,
            station_elevation=GeomCrossSection.get_station_elevation(geom, river, reach, rs)[
                ["Station", "Elevation"]
            ],
            bank_left=left,
            bank_right=right,
            n_lob=n_values[0],
            n_channel=n_values[1],
            n_rob=n_values[-1],
            length_left=row["Length_Left"],
            length_channel=row["Length_Channel"],
            length_right=row["Length_Right"],
        )
    lines = _crlf_lines(geom)
    start = lines.index(next(l for l in lines if l.startswith(f"River Reach={river:<16},{reach}")))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith(("River Reach=", "LCMann")))
    nodes = []
    for line in lines[start:end]:
        if line.startswith("Type RM Length L Ch R ="):
            nodes.append([line])
        elif nodes:
            nodes[-1].append(line)
    return [
        built.get(node[0].split(",")[1].strip(), node)
        if node[0].startswith("Type RM Length L Ch R = 1 ")
        else node
        for node in nodes
    ]


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.slow
@pytest.mark.skipif(
    platform.system() != "Windows" or os.environ.get(HECRAS_INTEGRATION_ENV) != "1",
    reason="Requires Windows, HEC-RAS 7.0.2, and explicit integration opt-in",
)
def test_hecras_702_accepts_authored_1d_geometry(tmp_path):
    """Author all three gaps into one geometry; HEC-RAS preprocesses and runs it."""
    from ras_commander import RasCmdr, RasPrj, init_ras_project
    from ras_commander.geom import GeomPreprocessor
    from ras_commander.hdf import HdfResultsPlan

    project = _extract(JUNCTION_PROJECT, tmp_path, "native_1d_authoring")
    geom = project / JUNCTION_GEOM

    # Gap 1: vertical faces at both banks of a Fall River section.
    river, reach, rs = "Fall River", "Upper Reach", "10.11"
    sta_elev = GeomCrossSection.get_station_elevation(geom, river, reach, rs)[["Station", "Elevation"]]
    left_bank, right_bank = GeomCrossSection.get_bank_stations(geom, river, reach, rs)
    walled = _with_vertical_wall(sta_elev, int(sta_elev.index[sta_elev["Station"] == left_bank][0]), 3.0)
    right_index = int(walled.index[walled["Station"] == right_bank][0])
    rise = pd.DataFrame({"Station": [right_bank], "Elevation": [walled["Elevation"].iloc[right_index] + 2.0]})
    walled = pd.concat([walled.iloc[: right_index + 1], rise, walled.iloc[right_index + 1 :]], ignore_index=True)
    GeomCrossSection.set_station_elevation(geom, river, reach, rs, walled)
    assert GeomCrossSection.get_station_elevation(geom, river, reach, rs)["Station"].duplicated().sum() == 2

    # Gap 2: new blocked and normal records on sections that had none.
    for target in (("Butte Cr.", "Butte Cr.", "0.4"), ("Fall River", "Lower Reach", "9.79")):
        assert GeomCrossSection.get_ineffective_flow(geom, *target)[0] is None
    GeomCrossSection.set_ineffective_flow(
        geom, "Butte Cr.", "Butte Cr.", "0.4",
        pd.DataFrame({"left_station": [110.0], "right_station": [160.0], "elevation": [82.0]}),
        -1, [False],
    )
    lower_left, lower_right = GeomCrossSection.get_bank_stations(geom, "Fall River", "Lower Reach", "9.79")
    GeomCrossSection.set_ineffective_flow(
        geom, "Fall River", "Lower Reach", "9.79",
        pd.DataFrame({
            "left_station": [np.nan, lower_right],
            "right_station": [lower_left, np.nan],
            "elevation": [77.0, 77.0],
        }),
        0,
    )

    # Gap 3: remove Butte Cr. and the junction, then re-author both with
    # sections rebuilt by build_cross_section() and the native bridge block.
    nodes = _rebuild_reach_nodes(geom, "Butte Cr.", "Butte Cr.")
    centerlines = GeomParser.get_river_centerlines(geom)
    centerline = centerlines[centerlines["reach"] == "Butte Cr."].geometry.iloc[0]
    lines = _crlf_lines(geom)
    j0 = next(i for i, l in enumerate(lines) if l.startswith("Junct Name="))
    j1 = next(i for i in range(j0, len(lines)) if not lines[i].strip())
    r0 = next(i for i, l in enumerate(lines) if l.startswith("River Reach=Butte Cr."))
    r1 = next(i for i in range(r0 + 1, len(lines)) if lines[i].startswith("River Reach="))
    _write_crlf(geom, lines[:j0] + lines[j1 + 1 : r0] + lines[r1:])
    GeomNetwork.add_reach(geom, "Butte Cr.", "Butte Cr.", centerline, cross_sections=nodes)
    GeomNetwork.add_junction(
        geom, "Sutter",
        upstream=[("Fall River", "Upper Reach"), ("Butte Cr.", "Butte Cr.")],
        downstream=[("Fall River", "Lower Reach")],
        lengths=[100, 120],
        junction_flags=(0, 0, 0, -1),
    )

    ras = RasPrj()
    init_ras_project(project, "7.0.2", ras_object=ras, hide_intro=True)
    for stale in project.glob("JunctionHydraulics.c02"):
        stale.unlink()
    result = GeomPreprocessor.run_geometry_preprocessor("02", ras_object=ras, max_wait=900)
    assert result, result.error
    assert result.error_count == 0

    assert RasCmdr.compute_plan("02", ras_object=ras, force_rerun=True)
    messages = HdfResultsPlan.get_compute_messages("02", ras_object=ras) or ""
    errors = [
        line for line in messages.splitlines()
        if "error" in line.lower() and "volume accounting" not in line.lower()
    ]
    assert not errors, errors
    assert "Complete Process" in messages


def test_get_junctions_columns_match_schema(junction_geom):
    from ras_commander.schemas import DATAFRAME_SCHEMAS

    expected = [c["name"] for c in DATAFRAME_SCHEMAS["geometry_junctions"]["columns"]]
    assert list(GeomNetwork.get_junctions(junction_geom).columns) == expected
    empty = GeomNetwork.get_junctions(_crlf_write_without_junctions(junction_geom))
    assert empty.empty and list(empty.columns) == expected


def _crlf_write_without_junctions(geom_file: Path) -> Path:
    lines = _crlf_lines(geom_file)
    j0 = next(i for i, line in enumerate(lines) if line.startswith("Junct Name="))
    j1 = next(i for i in range(j0, len(lines)) if not lines[i].strip())
    target = geom_file.with_name("no_junction.g09")
    _write_crlf(target, lines[:j0] + lines[j1 + 1 :])
    return target


# --------------------------------------------------------------------------
# Review regressions
# --------------------------------------------------------------------------


def test_set_station_elevation_rejects_rounding_into_three_points(muncie_geom):
    """Stations are checked as written: 10, 10, 10.004 becomes three 10.00s."""
    river, reach, rs = MUNCIE
    before = muncie_geom.read_bytes()
    sta_elev = GeomCrossSection.get_station_elevation(muncie_geom, river, reach, rs)
    base = _with_vertical_wall(sta_elev[["Station", "Elevation"]].reset_index(drop=True), 3, 2.0)
    near = pd.DataFrame(
        {"Station": [base["Station"].iloc[4] + 0.004], "Elevation": [base["Elevation"].iloc[4]]}
    )
    bad = pd.concat([base.iloc[:5], near, base.iloc[5:]], ignore_index=True)

    with pytest.raises(ValueError, match="More than two consecutive points.*after rounding"):
        GeomCrossSection.set_station_elevation(muncie_geom, river, reach, rs, bad)
    assert muncie_geom.read_bytes() == before


def test_create_blocked_ineffective_rejects_interval_collapsed_by_field_width(muncie_geom):
    """1048576.125 and 1048576.25 both fit an 8-character field only as 1048576."""
    river, reach, rs = MUNCIE
    before = muncie_geom.read_bytes()
    df = pd.DataFrame(
        [[1048576.125, 1048576.25, 900.0]],
        columns=["left_station", "right_station", "elevation"],
    )
    with pytest.raises(ValueError, match="left_station < right_station"):
        GeomCrossSection.set_ineffective_flow(muncie_geom, river, reach, rs, df, -1)
    assert muncie_geom.read_bytes() == before


def test_add_reach_skips_description_text_when_placing_the_reach(junction_geom):
    """'GIS ...' inside a description is text, not the start of a post-reach record."""
    lines = _crlf_lines(junction_geom)
    last_header = max(i for i, line in enumerate(lines) if line.startswith("River Reach="))
    node = next(
        i for i in range(last_header, len(lines))
        if lines[i].startswith("Type RM Length L Ch R =")
    )
    description = ["BEGIN DESCRIPTION:", "GIS survey notes for this node", "END DESCRIPTION:"]
    _write_crlf(junction_geom, lines[: node + 1] + description + lines[node + 1 :])

    GeomNetwork.add_reach(
        junction_geom, "Side Channel", "Spill", [(0.45, 0.50), (0.55, 0.40)],
        cross_sections=[_channel_xs("Side Channel", "Spill", "0.5", 80.0)],
    )

    lines = _crlf_lines(junction_geom)
    begin = lines.index(description[1]) - 1
    assert lines[begin : begin + 3] == description
    assert lines.index("River Reach=Side Channel    ,Spill           ") > begin + 2


def test_add_reach_rejects_non_finite_river_station(junction_geom):
    before = junction_geom.read_bytes()
    nodes = [list(_channel_xs("New", "Reach", rs, 0.0).lines) for rs in ("110", "105", "100")]
    nodes[1][0] = nodes[1][0].replace(",105,", ",nan,", 1)
    assert ",nan," in nodes[1][0]

    with pytest.raises(ValueError, match="finite river station"):
        GeomNetwork.add_reach(
            junction_geom, "New", "Reach", [(0, 0), (1, 1)], cross_sections=nodes
        )
    assert junction_geom.read_bytes() == before


def test_add_junction_rejects_one_reach_on_each_side(junction_geom):
    before = junction_geom.read_bytes()
    with pytest.raises(ValueError, match="confluence"):
        GeomNetwork.add_junction(
            junction_geom, "Second", [("Butte Cr.", "Butte Cr.")],
            [("Fall River", "Lower Reach")], [1],
        )
    assert junction_geom.read_bytes() == before


def test_network_write_failure_leaves_geometry_intact(junction_geom, monkeypatch):
    """A failed write must not leave a truncated geometry or a temporary file."""
    import importlib

    module = importlib.import_module("ras_commander.geom.GeomNetwork")
    before = junction_geom.read_bytes()

    def failing_write(path, text, **kwargs):
        Path(path).write_text(text[:100], encoding="utf-8")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(module, "_write_ras_text", failing_write)
    with pytest.raises(OSError):
        GeomNetwork.add_reach(
            junction_geom, "Side Channel", "Spill", [(0.45, 0.50), (0.55, 0.40)],
            create_backup=False,
        )
    assert junction_geom.read_bytes() == before
    assert not list(junction_geom.parent.glob(f".{junction_geom.name}.*.tmp"))
