"""River-station selection and block bounds of the DSS-path and QMult editors.

``update_dss_path_by_station``, ``update_flow_multiplier_by_station`` and
``update_boundary_dss_paths`` must edit the boundary that was asked for, at any
inline-table length, and leave every other line of the file alone.
"""

from pathlib import Path

import pytest

from ras_commander import RasMonteCarlo, RasPrj, RasUnsteady

HEADER = "Flow Title=Station matching\r\nProgram Version=6.60\r\n"
TRAILER = "Met Point Raster Parameters=,,,,\r\nPrecipitation Mode=Disable\r\n"
# HEC-HMS writes an empty A-part and the subbasin name as the B-part.
PATH_1D = "//SUB_1/FLOW/01JAN2024/15MIN/RUN:R1/"


def location_1d(station, river="Creek", reach="Main"):
    """Boundary Location value with the field widths HEC-RAS writes."""
    return f"{river:<16},{reach:<16},{station:<8}," + " " * 8 + ("," + " " * 16) * 3 + ("," + " " * 32) * 2


def location_2d(area, bc_line):
    return (
        f"{'':16},{'':16},{'':8},{'':8},{'':16},{area:<16},{'':16},{bc_line:<32},{'':32}"
    )


def flow_block(location, rows=1, qmult="1.5", dss_path=PATH_1D):
    """Flow Hydrograph block with ``rows`` full table lines."""
    lines = [
        f"Boundary Location={location}",
        "Interval=15MIN",
        f"Flow Hydrograph= {10 * rows} ",
        *["     100" * 10] * rows,
        "Stage Hydrograph TW Check=0",
    ]
    if qmult is not None:
        lines.append(f"Flow Hydrograph QMult= {qmult} ")
    lines += [f"DSS Path={dss_path}", "Use DSS=True"]
    return "".join(line + "\r\n" for line in lines)


def write(tmp_path, *blocks, newline="\r\n"):
    path = tmp_path / "project.u01"
    text = HEADER + "".join(blocks) + TRAILER
    path.write_bytes(text.replace("\r\n", newline).encode("utf-8"))
    return path


def changed_lines(before: bytes, after: bytes):
    """(line number, old, new) for a same-length edit."""
    old, new = before.split(b"\r\n"), after.split(b"\r\n")
    assert len(old) == len(new)
    return [(n, a.decode(), b.decode()) for n, (a, b) in enumerate(zip(old, new), 1) if a != b]


def set_qmult(path, station, value):
    return RasUnsteady.update_flow_multiplier_by_station(path, station, value)


def batch_qmult(path, station, value):
    return RasUnsteady.update_boundary_dss_paths(
        path, [{"river_station": station, "new_multiplier": value}]
    )


def set_a_part(path, station, value):
    return RasUnsteady.update_dss_path_by_station(path, station, value)


def batch_a_part(path, station, value):
    return RasUnsteady.update_boundary_dss_paths(
        path, [{"river_station": station, "new_a_part": value}]
    )


QMULT_EDITORS = [set_qmult, batch_qmult]
A_PART_EDITORS = [set_a_part, batch_a_part]


# --- which boundary is edited ----------------------------------------------


# Each 1D block is 8 lines after the 2-line header: Boundary Location, Interval,
# Flow Hydrograph, 1 data row, TW Check, QMult, DSS Path, Use DSS. QMult is
# therefore on line 8 (first block) or 16 (second); DSS Path on 9 or 17.
@pytest.mark.parametrize("stations, qmult_line", [(("10.4", "0.4"), 16), (("0.4", "10.4"), 8)])
@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_exact_station_wins_for_multiplier(tmp_path, edit, stations, qmult_line):
    path = write(tmp_path, *(flow_block(location_1d(s)) for s in stations))
    before = path.read_bytes()

    assert edit(path, "0.4", 0.75) == 1
    assert changed_lines(before, path.read_bytes()) == [
        (qmult_line, "Flow Hydrograph QMult= 1.5 ", "Flow Hydrograph QMult= 0.75")
    ]


@pytest.mark.parametrize("stations, path_line", [(("10.4", "0.4"), 17), (("0.4", "10.4"), 9)])
@pytest.mark.parametrize("edit", A_PART_EDITORS)
def test_exact_station_wins_for_dss_path(tmp_path, edit, stations, path_line):
    path = write(tmp_path, *(flow_block(location_1d(s)) for s in stations))
    before = path.read_bytes()

    assert edit(path, "0.4", "NEW") == 1
    assert changed_lines(before, path.read_bytes()) == [
        (path_line, f"DSS Path={PATH_1D}", "DSS Path=//NEW/FLOW/01JAN2024/15MIN/RUN:R1/")
    ]


@pytest.mark.parametrize("selector", ["Inflow", "Perimeter 1"])
def test_exact_bc_line_or_area_name_wins(tmp_path, selector):
    path = write(
        tmp_path,
        flow_block(location_2d("Perimeter 10", "Upstream Inflow")),
        flow_block(location_2d("Perimeter 1", "Inflow")),
    )
    before = path.read_bytes()

    assert set_qmult(path, selector, 2.0) is True
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [16]


def test_exact_storage_connection_name_wins(tmp_path):
    connection = f"{'':16},{'':16},{'':8},{'':8},{{:<16}},{'':16},{'':16},{'':32},{'':32}"
    path = write(
        tmp_path,
        flow_block(connection.format("Dam 10")),
        flow_block(connection.format("Dam 1")),
    )
    before = path.read_bytes()

    assert set_qmult(path, "Dam 1", 2.0) is True
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [16]


@pytest.mark.parametrize("padded", [True, False])
def test_full_location_value_selects_one_of_two_equal_stations(tmp_path, padded):
    second = location_1d("5000", river="Napoleon")
    path = write(tmp_path, flow_block(location_1d("5000", river="Audubon")), flow_block(second))
    before = path.read_bytes()

    assert set_qmult(path, second if padded else second.strip(), 2.0) is True
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [16]


@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_unique_partial_match_still_works(tmp_path, edit):
    path = write(
        tmp_path,
        flow_block(location_1d("100", river="Butte Cr.")),
        flow_block(location_1d("200", river="Fall River")),
    )
    before = path.read_bytes()

    assert edit(path, "Fall", "3") == 1
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == (
        [16] if edit in QMULT_EDITORS else [17]
    )


@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_ambiguous_partial_match_raises_and_leaves_the_file_alone(tmp_path, edit):
    path = write(tmp_path, flow_block(location_1d("15000")), flow_block(location_1d("25000")))
    before = path.read_bytes()

    with pytest.raises(ValueError, match="15000.*25000"):
        edit(path, "Creek", "2")
    assert path.read_bytes() == before


@pytest.mark.parametrize("edit", QMULT_EDITORS + [batch_a_part])
def test_station_on_two_rivers_raises_for_single_boundary_editors(tmp_path, edit):
    """HEC's OrleansEx.u02 has station 5000 on two rivers."""
    path = write(
        tmp_path,
        flow_block(location_1d("5000", river="Audubon")),
        flow_block(location_1d("5000", river="Wash-Orleans")),
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="Audubon.*Wash-Orleans"):
        edit(path, "5000", "2")
    assert path.read_bytes() == before


def test_dss_path_update_still_counts_every_boundary_at_the_exact_station(tmp_path):
    path = write(
        tmp_path,
        flow_block(location_1d("15000")),
        flow_block(location_1d("5000", river="Audubon")),
        flow_block(location_1d("5000", river="Wash-Orleans")),
    )
    before = path.read_bytes()

    assert set_a_part(path, "5000", "NEW") == 2
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [17, 25]


@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_multiplier_skips_the_gate_block_of_the_same_station(tmp_path, edit):
    """HEC's InlineStructureE.u01 lists a gate block, then a flow block, at 5.26."""
    gate = (
        f"Boundary Location={location_1d('5.26')}\r\n"
        "Gate Name=Gate #1     \r\nGate DSS Path=\r\nGate Use DSS=False\r\n"
        "Gate Time Interval=1HOUR\r\nGate Openings= 2 \r\n       5       5\r\n"
    )
    path = write(tmp_path, gate, flow_block(location_1d("5.26")))
    before = path.read_bytes()

    assert edit(path, "5.26", 2.0) == 1
    # 2 header lines + 7 gate lines + 6th line of the flow block.
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [15]


def batch_both(path, station, value):
    return RasUnsteady.update_boundary_dss_paths(
        path, [{"river_station": station, "new_multiplier": value, "new_a_part": "NEW"}]
    )


@pytest.mark.parametrize("other", ["Gate Openings", "Stage Hydrograph", "Precipitation Hydrograph"])
@pytest.mark.parametrize("edit", QMULT_EDITORS + [batch_both])
def test_flow_block_is_not_preferred_across_two_rivers(tmp_path, edit, other):
    """Only one river has a flow boundary, but the station still names two."""
    not_flow = flow_block(location_1d("5000", river="Wash"), qmult=None).replace(
        "Flow Hydrograph=", f"{other}="
    )
    path = write(tmp_path, not_flow, flow_block(location_1d("5000", river="Audubon")))
    before = path.read_bytes()

    with pytest.raises(ValueError, match="Wash.*Audubon"):
        edit(path, "5000", 2.0)
    assert path.read_bytes() == before


# --- equal station numbers written differently -------------------------------------


@pytest.mark.parametrize(
    "selector, stations, second_line",
    [
        ("0.4", ("10.4", ".4"), True),
        ("0.4", ("10.4", "0.40"), True),
        ("0.40", ("10.40", "0.4"), True),
        (".4", ("10.4", "0.4"), True),
        (" 0.4 ", ("10.4", ".4"), True),
        ("5000.", ("15000", "5000"), True),
        ("0.40*", ("10.40*", ".4*"), True),
        # Exact text is still preferred to an equal number.
        ("0.4", ("0.40", "0.4"), True),
        ("0.40", ("0.40", "0.4"), False),
    ],
)
@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_equal_station_number_wins_over_partial_text(
    tmp_path, edit, selector, stations, second_line
):
    path = write(tmp_path, *(flow_block(location_1d(s)) for s in stations))
    before = path.read_bytes()

    assert edit(path, selector, "3") == 1
    first = 8 if edit in QMULT_EDITORS else 9
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [
        first + 8 * second_line
    ]


@pytest.mark.parametrize(
    "selector, locations",
    [
        ("0.4", [location_1d("10.4")]),
        ("5000", [location_1d("15000")]),
        ("5000", [location_1d("15000"), location_1d("25000")]),
        ("12727", [location_1d("12727.63")]),
        # "*" marks an interpolated section, which is a different station.
        ("10.4", [location_1d("10.4*")]),
        ("10.4*", [location_1d("10.4")]),
        ("10.4*", [location_1d("110.4*")]),
        # Numbers inside names.
        ("1", [location_2d("Perimeter 1", "Inflow 12")]),
        ("17", [location_1d("200", river="17th Street")]),
    ],
)
@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_number_does_not_match_part_of_a_location(tmp_path, edit, selector, locations):
    path = write(tmp_path, *(flow_block(location) for location in locations))
    before = path.read_bytes()

    # The result of a station that is not in the file.
    assert edit(path, selector, "3") == edit(path, "no such name", "3") == 0
    assert path.read_bytes() == before


def lateral_range(upstream, downstream):
    return location_1d(upstream).replace("," + " " * 8, f",{downstream:<8}", 1)


@pytest.mark.parametrize("selector", ["82303", "82303.0"])
@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_lateral_range_is_found_by_its_downstream_station(tmp_path, edit, selector):
    path = write(
        tmp_path, flow_block(location_1d("182303")), flow_block(lateral_range("136948", "82303"))
    )
    before = path.read_bytes()

    assert edit(path, selector, "3") == 1
    line = 16 if edit in QMULT_EDITORS else 17
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [line]


@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_station_wins_over_the_downstream_end_of_a_range(tmp_path, edit):
    path = write(
        tmp_path, flow_block(lateral_range("136948", "82303")), flow_block(location_1d("82303"))
    )
    before = path.read_bytes()

    assert edit(path, "82303", "3") == 1
    line = 16 if edit in QMULT_EDITORS else 17
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [line]


@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_downstream_station_of_two_ranges_raises(tmp_path, edit):
    path = write(
        tmp_path, *(flow_block(lateral_range(station, "100")) for station in ("300", "200"))
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="matches 2 boundaries"):
        edit(path, "100", "3")
    assert path.read_bytes() == before


@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_nul_padding_and_a_short_location_do_not_affect_matching(tmp_path, edit):
    path = write(
        tmp_path,
        flow_block("2D"),
        flow_block(location_1d("42\x00")),
        flow_block(location_1d("42.0")),
    )
    before = path.read_bytes()

    assert edit(path, "42", "3") == 1
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [16]
    assert edit(path, "0.4", "3") == 0


def test_error_does_not_suggest_a_location_that_two_boundaries_share(tmp_path):
    path = write(
        tmp_path, *(flow_block(location_1d(s, river=r)) for s, r in (("5.26", "A"), ("5.26", "A"), ("7", "B")))
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="cannot tell them apart"):
        batch_a_part(path, "5.26", "NEW")
    with pytest.raises(ValueError, match="Pass one full Boundary Location"):
        batch_a_part(path, "Main", "NEW")
    assert path.read_bytes() == before


def test_batch_skips_a_number_that_is_not_a_station(tmp_path):
    path = write(tmp_path, flow_block(location_1d("10.4")), flow_block(location_1d("200")))
    before = path.read_bytes()

    count = RasUnsteady.update_boundary_dss_paths(
        path,
        [
            {"river_station": "0.4", "new_multiplier": 9.0, "new_a_part": "BAD"},
            {"river_station": "200", "new_multiplier": 2.0},
        ],
    )

    assert count == 1
    assert changed_lines(before, path.read_bytes()) == [
        (16, "Flow Hydrograph QMult= 1.5 ", "Flow Hydrograph QMult= 2.0")
    ]


def test_equal_station_number_on_two_rivers_raises(tmp_path):
    path = write(
        tmp_path,
        flow_block(location_1d("0.40", river="Audubon")),
        flow_block(location_1d(".4", river="Wash")),
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="Audubon.*Wash"):
        set_qmult(path, "0.4", 2.0)
    assert path.read_bytes() == before


@pytest.mark.parametrize("selector", ["", " "])
@pytest.mark.parametrize("edit", [set_qmult, set_a_part])
def test_empty_selector_is_rejected(tmp_path, edit, selector):
    path = write(tmp_path, flow_block(location_1d("100")))
    before = path.read_bytes()

    with pytest.raises(ValueError, match="empty"):
        edit(path, selector, "2")
    assert path.read_bytes() == before


@pytest.mark.parametrize("selector", [None, "", " "])
def test_batch_skips_an_empty_selector(tmp_path, selector):
    path = write(tmp_path, flow_block(location_1d("100")))

    count = RasUnsteady.update_boundary_dss_paths(
        path,
        [
            {"river_station": selector, "new_multiplier": 9.0, "new_a_part": "BAD"},
            {"river_station": "100", "new_multiplier": 2.0},
        ],
    )

    assert count == 1
    assert "QMult= 2.0" in path.read_text()
    assert "BAD" not in path.read_text()


@pytest.mark.parametrize("edit", QMULT_EDITORS + A_PART_EDITORS)
def test_no_match_reports_nothing_updated(tmp_path, edit):
    path = write(tmp_path, flow_block(location_1d("100")))
    before = path.read_bytes()

    assert edit(path, "999", "2") == 0
    assert path.read_bytes() == before


def test_batch_is_all_or_nothing_when_one_selector_is_ambiguous(tmp_path):
    path = write(
        tmp_path,
        flow_block(location_1d("100")),
        flow_block(location_1d("15000")),
        flow_block(location_1d("25000")),
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="Creek"):
        RasUnsteady.update_boundary_dss_paths(
            path,
            [
                {"river_station": "100", "new_multiplier": 2.0},
                {"river_station": "Creek", "new_multiplier": 2.0},
            ],
        )
    assert path.read_bytes() == before


def test_batch_edits_later_blocks_correctly_after_inserting_a_line(tmp_path):
    path = write(
        tmp_path,
        flow_block(location_1d("100"), rows=60, qmult=None),
        flow_block(location_1d("200"), rows=60),
    )

    count = RasUnsteady.update_boundary_dss_paths(
        path,
        [
            {"river_station": "100", "new_multiplier": 0.5, "new_a_part": "A"},
            {"river_station": "200", "new_multiplier": 0.6, "new_a_part": "B"},
        ],
    )

    assert count == 4
    keys = [
        line for line in path.read_text().splitlines()
        if line.startswith(("Flow Hydrograph QMult=", "DSS Path="))
    ]
    assert keys == [
        "Flow Hydrograph QMult= 0.5",
        "DSS Path=//A/FLOW/01JAN2024/15MIN/RUN:R1/",
        "Flow Hydrograph QMult= 0.6",
        "DSS Path=//B/FLOW/01JAN2024/15MIN/RUN:R1/",
    ]


def test_batch_edits_later_blocks_after_inserting_into_a_lateral_inflow(tmp_path):
    lateral = flow_block(location_1d("100"), qmult=None).replace(
        "Flow Hydrograph=", "Lateral Inflow Hydrograph="
    )
    path = write(tmp_path, lateral, flow_block(location_1d("200")), flow_block(location_1d("300")))

    count = RasUnsteady.update_boundary_dss_paths(
        path,
        [
            {"river_station": "100", "new_multiplier": 0.5},
            {"river_station": "200", "new_a_part": "B"},
            {"river_station": "300", "new_multiplier": 0.6},
        ],
    )

    assert count == 3
    lines = path.read_text().splitlines()
    # The inserted line follows Boundary Location= (line 3), so the 8-line
    # blocks for 200 and 300 start on lines 11 and 19.
    assert lines[3] == "Flow Hydrograph QMult= 0.5"
    assert lines[16] == "DSS Path=//B/FLOW/01JAN2024/15MIN/RUN:R1/"
    assert lines[23] == "Flow Hydrograph QMult= 0.6"
    assert len(lines) == 2 + 7 + 1 + 8 + 8 + 2


def test_batch_finds_the_inserted_line_when_a_boundary_is_named_twice(tmp_path):
    path = write(
        tmp_path,
        flow_block(location_1d("100"), qmult=None),
        flow_block(location_1d("200"), qmult=None),
    )

    count = RasUnsteady.update_boundary_dss_paths(
        path,
        [
            {"river_station": "200", "new_multiplier": 0.5},
            {"river_station": "100", "new_multiplier": 0.6},
            {"river_station": "200", "new_multiplier": 0.7, "new_a_part": "B"},
        ],
    )

    assert count == 4
    lines = path.read_text().splitlines()
    assert [(n, x) for n, x in enumerate(lines, 1) if x.startswith(("Flow Hydrograph QMult=", "DSS"))] == [
        (7, "Flow Hydrograph QMult= 0.6"),
        (9, f"DSS Path={PATH_1D}"),
        (15, "Flow Hydrograph QMult= 0.7"),
        (17, "DSS Path=//B/FLOW/01JAN2024/15MIN/RUN:R1/"),
    ]


# --- block length ------------------------------------------------------------


# QMult= is (rows + 4) lines and DSS Path= (rows + 5) lines below Boundary
# Location=, so these counts put them on both sides of 50, 100 and 500 lines.
ROWS = [1, 44, 45, 46, 49, 51, 101, 501]


@pytest.mark.parametrize("newline", ["\r\n", "\n"], ids=["crlf", "lf"])
@pytest.mark.parametrize("rows", ROWS)
@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_existing_multiplier_is_replaced_at_any_table_length(tmp_path, edit, rows, newline):
    path = write(tmp_path, flow_block(location_1d("5000"), rows), newline=newline)
    # The editors write CRLF; an LF input differs only by that conversion.
    before = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

    assert edit(path, "5000", 2.0) == 1
    assert changed_lines(before, path.read_bytes()) == [
        (3 + rows + 4, "Flow Hydrograph QMult= 1.5 ", "Flow Hydrograph QMult= 2.0")
    ]


@pytest.mark.parametrize("rows", ROWS)
@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_missing_multiplier_is_inserted_once_after_the_table(tmp_path, edit, rows):
    path = write(
        tmp_path,
        flow_block(location_1d("5000"), rows, qmult=None),
        flow_block(location_1d("6000"), qmult="1.5"),
    )
    expected = path.read_bytes().split(b"\r\n")
    # 2 header lines, 3 block lines and the table precede the new line.
    expected.insert(5 + rows, b"Flow Hydrograph QMult= 2.0")

    assert edit(path, "5000", 2.0) == 1
    assert path.read_bytes().split(b"\r\n") == expected


@pytest.mark.parametrize(
    "rest_of_block",
    ["", "\r\nInterval=15MIN\r\nFlow Hydrograph= 3 \r\n     100     200     300"],
    ids=["location-is-last", "table-is-last"],
)
@pytest.mark.parametrize("edit", QMULT_EDITORS)
def test_multiplier_after_an_unterminated_last_line(tmp_path, edit, rest_of_block):
    text = f"{HEADER}Boundary Location={location_1d('5000')}{rest_of_block}"
    path = tmp_path / "project.u01"
    path.write_bytes(text.encode())

    assert edit(path, "5000", 2.0) == 1
    assert path.read_bytes() == (text + "\r\nFlow Hydrograph QMult= 2.0\r\n").encode()


@pytest.mark.parametrize("newline", ["\r\n", "\n"], ids=["crlf", "lf"])
@pytest.mark.parametrize("rows", ROWS)
@pytest.mark.parametrize("edit", A_PART_EDITORS)
def test_dss_path_is_found_at_any_table_length(tmp_path, edit, rows, newline):
    path = write(tmp_path, flow_block(location_1d("5000"), rows), newline=newline)
    before = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

    assert edit(path, "5000", "NEW") == 1
    assert changed_lines(before, path.read_bytes()) == [
        (3 + rows + 5, f"DSS Path={PATH_1D}", "DSS Path=//NEW/FLOW/01JAN2024/15MIN/RUN:R1/")
    ]


# --- DSS pathname parts --------------------------------------------------------


@pytest.mark.parametrize(
    "old, new",
    [
        # Six populated parts: only A changes, B-F stay in their positions.
        ("/BASIN/OUT/FLOW/01JAN2024/15MIN/RUN:R1/", "/NEW/OUT/FLOW/01JAN2024/15MIN/RUN:R1/"),
        # HEC's Manning'snCalibra.u01: blank D, E and F parts are kept.
        ("/BASIN/CRTM7/FLOW-ELEV////", "/NEW/CRTM7/FLOW-ELEV////"),
        ("/BASIN/OUT/FLOW/01JAN2024/15MIN/RUN:R1", "/NEW/OUT/FLOW/01JAN2024/15MIN/RUN:R1"),
        # HEC-HMS form with an empty A-part: the first name (subbasin) is replaced.
        ("//SUB_1/FLOW/01JAN2024/15MIN/RUN:R1/", "//NEW/FLOW/01JAN2024/15MIN/RUN:R1/"),
        ("//SUB_1/FLOW//15MIN/RUN:R1/", "//NEW/FLOW//15MIN/RUN:R1/"),
        ("//SUB_1/FLOW/01JAN2024/15MIN/RUN:R1", "//NEW/FLOW/01JAN2024/15MIN/RUN:R1/"),
        ("///SUB_1/FLOW/01JAN2024/15MIN/RUN:R1/", "//NEW/FLOW/01JAN2024/15MIN/RUN:R1/"),
        # A blank F-part is kept, so the pathname still has six parts.
        ("//SUB_1/FLOW/01JAN2024/15MIN//", "//NEW/FLOW/01JAN2024/15MIN//"),
        # The legacy double-leading form with all six parts keeps its shape.
        ("//BASIN/OUT/FLOW/01JAN2024/15MIN/R1/", "//NEW/OUT/FLOW/01JAN2024/15MIN/R1/"),
        ("//BASIN/OUT/FLOW/01JAN2024/15MIN/R1", "//NEW/OUT/FLOW/01JAN2024/15MIN/R1/"),
    ],
)
@pytest.mark.parametrize("edit", A_PART_EDITORS)
def test_other_pathname_parts_do_not_shift(tmp_path, edit, old, new):
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path=old))
    before = path.read_bytes()

    assert edit(path, "5000", "NEW") == 1
    assert changed_lines(before, path.read_bytes()) == [(9, f"DSS Path={old}", f"DSS Path={new}")]


@pytest.mark.parametrize(
    "dss_path",
    [
        "", "///////", "BAD", "A/B", "/A/B/C/", "/A/B/C/D/E/", "//B/C/D/E/", "A/B/C/D/E/F/",
        "/A/B/C/D/E/F/G/",
        # A and B both empty: no name to replace without dropping a part.
        "///FLOW/01JAN2024/15MIN/RUN:R1/",
    ],
)
@pytest.mark.parametrize("edit", A_PART_EDITORS)
def test_blank_or_malformed_dss_path_is_left_alone(tmp_path, edit, dss_path):
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path=dss_path))
    before = path.read_bytes()

    assert edit(path, "5000", "NEW") == 0
    assert path.read_bytes() == before


def test_blank_old_a_part_does_not_match_a_filled_a_part(tmp_path):
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path="/BASIN/B/C/D/E/F/"))
    before = path.read_bytes()

    assert RasUnsteady.update_dss_path_by_station(path, "5000", "NEW", old_a_part="") == 0
    assert path.read_bytes() == before


def test_old_a_part_filter_is_kept(tmp_path):
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path="/BASIN/B/C/D/E/F/"))
    before = path.read_bytes()

    assert RasUnsteady.update_dss_path_by_station(path, "5000", "NEW", old_a_part="OTHER") == 0
    assert path.read_bytes() == before
    assert RasUnsteady.update_dss_path_by_station(path, "5000", "NEW", old_a_part="BASIN") == 1
    assert changed_lines(before, path.read_bytes()) == [
        (9, "DSS Path=/BASIN/B/C/D/E/F/", "DSS Path=/NEW/B/C/D/E/F/")
    ]


# Every distinct "DSS Path=" of the HEC example projects. The first group (38
# lines in the .u## files) expects the output of the previous release.
HEC_EMPTY_A_PATHS = [
    (
        "//BALD EAGLE 40/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//BALD EAGLE 40/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//BALD EAGLE LOCAL/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//BALD EAGLE LOCAL/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//BEECH CREEK FLOW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//BEECH CREEK FLOW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//FISHING CREEK/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//FISHING CREEK/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//LOCAL DOWNSTREAM OF DAM/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//LOCAL DOWNSTREAM OF DAM/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//MARSH CREEK/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//MARSH CREEK/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
    (
        "//POOL HW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//RESERVOIR LOCAL/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
        "//NEW/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/",
    ),
    (
        "//RESERVOIR LOCAL/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
        "//NEW/FLOW/01JUN1972/15MIN/RUN:1972 CALIBRATION EVENT/",
    ),
]
# The second group (21 lines) used to gain a slash that moved every part.
HEC_SIX_PART_PATHS = [
    (
        "/BEAVER CREEK KENTWOOD/5.99/FLOW/01FEB1999/1HOUR/10 YEAR EVNT/",
        "/NEW/5.99/FLOW/01FEB1999/1HOUR/10 YEAR EVNT/",
    ),
    ("/CHESTER/CHSI2/FLOW/01SEP2004/1HOUR/OBS/", "/NEW/CHSI2/FLOW/01SEP2004/1HOUR/OBS/"),
    ("/CIRI2/CIRI2/FLOW/01SEP2004/6HOUR/SQIN/", "/NEW/CIRI2/FLOW/01SEP2004/6HOUR/SQIN/"),
    ("/CPGM7/CPGM7/FLOW/01SEP2004/6HOUR/SQIN/", "/NEW/CPGM7/FLOW/01SEP2004/6HOUR/SQIN/"),
    (
        "/HR/601300_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
        "/NEW/601300_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
    ),
    (
        "/HR/602400_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
        "/NEW/602400_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
    ),
    (
        "/HR/602447_CYPRESS/FLOW/01JAN1988/1DAY/FORECAST/",
        "/NEW/602447_CYPRESS/FLOW/01JAN1988/1DAY/FORECAST/",
    ),
    (
        "/HR/605100_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
        "/NEW/605100_RUNOFF/RUNOFF/01JAN1988/1DAY/FORECAST/",
    ),
    (
        "/HR/605101_TROUT/FLOW/01JAN1988/1DAY/FORECAST/",
        "/NEW/605101_TROUT/FLOW/01JAN1988/1DAY/FORECAST/",
    ),
    (
        "/HR/605400_MORRIS/FLOW/01JAN1988/1DAY/FORECAST/",
        "/NEW/605400_MORRIS/FLOW/01JAN1988/1DAY/FORECAST/",
    ),
    ("/LMISS_EDIT/CRTM7/FLOW-ELEV////", "/NEW/CRTM7/FLOW-ELEV////"),
    (
        "/MISSISSIPPI R LAKE PEPIN/765.51/FLOW/01JAN1974/1DAY/1974-1979/",
        "/NEW/765.51/FLOW/01JAN1974/1DAY/1974-1979/",
    ),
    (
        "/MISSISSIPPI R LOWER POOL 4/754.00/STAGE/01JAN1974/1DAY/1974-1979/",
        "/NEW/754.00/STAGE/01JAN1974/1DAY/1974-1979/",
    ),
    (
        "/MISSISSIPPI/DAM5A/FLOW/01JAN1998/6HOUR/COMPUTED MVP-WC/",
        "/NEW/DAM5A/FLOW/01JAN1998/6HOUR/COMPUTED MVP-WC/",
    ),
    (
        "/MISSISSIPPI/L&D 21 TAIL/FLOW/01JAN1998/6HOUR/OBS/",
        "/NEW/L&D 21 TAIL/FLOW/01JAN1998/6HOUR/OBS/",
    ),
    ("/MURI2/MURI2/FLOW/01SEP2004/6HOUR/SQIN/", "/NEW/MURI2/FLOW/01SEP2004/6HOUR/SQIN/"),
    ("/NMDM7/NMDM7/FLOW/01SEP2004/6HOUR/SQIN/", "/NEW/NMDM7/FLOW/01SEP2004/6HOUR/SQIN/"),
    (
        "/REDFOX UPPER/20/STAGE/01JAN2000/30MIN/OBS STAGE/",
        "/NEW/20/STAGE/01JAN2000/30MIN/OBS STAGE/",
    ),
    (
        "/REDFOX UPPER/60/STAGE/01JAN2000/30MIN/Obs Stage/",
        "/NEW/60/STAGE/01JAN2000/30MIN/Obs Stage/",
    ),
    ("/WKLK2/WKLK2/FLOW/01SEP2004/6HOUR/SQIN/", "/NEW/WKLK2/FLOW/01SEP2004/6HOUR/SQIN/"),
]


@pytest.mark.parametrize("edit", A_PART_EDITORS)
@pytest.mark.parametrize("old, new", HEC_EMPTY_A_PATHS + HEC_SIX_PART_PATHS)
def test_hec_example_paths(tmp_path, edit, old, new):
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path=old))
    before = path.read_bytes()

    assert edit(path, "5000", "NEW") == 1
    assert changed_lines(before, path.read_bytes()) == [(9, f"DSS Path={old}", f"DSS Path={new}")]


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "old, new, official_parts, first_name",
    [
        (PATH_1D, "//NEW/FLOW/01JAN2024/15MIN/RUN:R1/",
         ["", "SUB_1", "FLOW", "01JAN2024", "15MIN", "RUN:R1"], "SUB_1"),
        ("/HR/605101_TROUT/FLOW/01JAN1988/1DAY/FORECAST/",
         "/NEW/605101_TROUT/FLOW/01JAN1988/1DAY/FORECAST/",
         ["HR", "605101_TROUT", "FLOW", "01JAN1988", "1DAY", "FORECAST"], "HR"),
    ],
)
@pytest.mark.parametrize("old_from", ["dss_part_a", "first_name"])
def test_old_a_part_from_boundaries_df_matches(
    tmp_path, batch, old, new, official_parts, first_name, old_from
):
    """boundaries_df holds the official parts; its A-part or the first name is accepted."""
    path = write(tmp_path, flow_block(location_1d("5000"), dss_path=old))
    before = path.read_bytes()
    block = path.read_text().split("Boundary Location=", 1)[1]
    row, _ = RasPrj()._parse_boundary_condition("Boundary Location=" + block, "01", 1)

    def edit(old_a_part):
        if batch:
            return RasUnsteady.update_boundary_dss_paths(
                path, [{"river_station": "5000", "new_a_part": "NEW", "old_a_part": old_a_part}]
            )
        return RasUnsteady.update_dss_path_by_station(path, "5000", "NEW", old_a_part)

    assert [row[f"dss_part_{part}"] for part in "abcdef"] == official_parts
    assert edit("OTHER") == 0
    assert edit("FLOW") == 0
    assert path.read_bytes() == before
    assert edit(row["dss_part_a"] if old_from == "dss_part_a" else first_name) == 1
    assert changed_lines(before, path.read_bytes()) == [(9, f"DSS Path={old}", f"DSS Path={new}")]


# --- callers and real projects ---------------------------------------------------


def test_monte_carlo_scales_the_named_2d_bc_line(tmp_path, monkeypatch):
    """RasMonteCarlo passes the whole stripped location; its station field is blank."""
    path = write(
        tmp_path,
        flow_block(location_2d("BaldEagleCr", "Inflow 10"), rows=60),
        flow_block(location_2d("BaldEagleCr", "Inflow 1"), rows=60),
    )
    before = path.read_bytes()
    monkeypatch.setattr(
        RasMonteCarlo,
        "_resolve_plan_dependencies",
        staticmethod(lambda *args, **kwargs: {"unsteady_path": path}),
    )
    import pandas as pd

    RasMonteCarlo.make_flow_multiplier_apply_fn("Inflow 1")(
        tmp_path / "project.p01", pd.Series({"flow_multiplier": 0.8})
    )

    # 2 header lines, a 67-line block, then QMult on the 65th line of the second.
    assert [n for n, *_ in changed_lines(before, path.read_bytes())] == [2 + 67 + 65]


def test_real_junction_project_edits_butte_creek_not_fall_river(tmp_path):
    """HEC's JunctionHydraulics has stations 10.4 (Fall River) and 0.4 (Butte Cr.)."""
    try:
        from ras_commander import RasExamples

        project = RasExamples.extract_project(
            "JunctionHydraulics", output_path=tmp_path, suffix="_station"
        )
    except Exception:
        pytest.skip("JunctionHydraulics example not available")
    path = Path(project) / "JunctionHydraulics.u01"

    assert set_qmult(path, "0.4", 2.0) is True

    location = None
    scaled = []
    for line in path.read_text().splitlines():
        if line.startswith("Boundary Location="):
            location = [part.strip() for part in line.split("=", 1)[1].split(",")][:3]
        elif line.startswith("Flow Hydrograph QMult="):
            scaled.append((location, line))
    assert scaled == [(["Butte Cr.", "Butte Cr.", "0.4"], "Flow Hydrograph QMult= 2.0")]
