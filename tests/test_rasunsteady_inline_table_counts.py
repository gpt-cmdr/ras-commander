"""Inline-table readers of RasUnsteady return every value the header declares."""

from pathlib import Path

import pytest

from ras_commander import RasUnsteady


class _InitializedRas:
    def check_initialized(self):
        return None


RAS = _InitializedRas()
LOCATION = "Boundary Location=Creek           ,Main            ,{:<8},        ,                ,                ,                ,"
TAIL = ["DSS Path=", "Use DSS=False"]

# HEC's ContExp.u02: seven (stage, flow) pairs.
HEC_CURVE_ROWS = [
    "   529.2       0     535    1000     540    3000   557.3   16500   562.1   27000",
    "   564.1   32500   568.6   47000",
]
HEC_CURVE = [
    529.2, 0, 535, 1000, 540, 3000, 557.3, 16500, 562.1, 27000, 564.1, 32500, 568.6, 47000,
]


def rows_of(values):
    """Ten right-aligned 8-character fields per line."""
    return ["".join(f"{v:>8}" for v in values[i:i + 10]) for i in range(0, len(values), 10)]


def hydrograph(station, values, count=None):
    return [
        LOCATION.format(station), "Interval=15MIN",
        f"Flow Hydrograph= {len(values) if count is None else count} ", *rows_of(values), *TAIL,
    ]


def rating_curve(station, rows, count):
    return [LOCATION.format(station), f"Rating Curve= {count} ", *rows, *TAIL]


def write(tmp_path, *blocks, newline="\r\n"):
    path = tmp_path / "project.u01"
    lines = ["Flow Title=Counts", *(line for block in blocks for line in block)]
    path.write_bytes("".join(line + newline for line in lines).encode())
    return path


def read_lines(path):
    with open(path, encoding="utf-8") as stream:
        return stream.readlines()


# --- get_inline_hydrograph_boundaries -------------------------------------------


@pytest.mark.parametrize("newline", ["\r\n", "\n"], ids=["crlf", "lf"])
# 490/510/1010 values are 49/51/101 rows; 5010 values (501 rows) was the old limit.
@pytest.mark.parametrize("count", [1, 490, 510, 1010, 5009, 5010, 5011, 5020, 12001])
def test_every_declared_hydrograph_value_is_returned(tmp_path, count, newline):
    path = write(tmp_path, hydrograph(100, range(count)), hydrograph(200, [7, 8]), newline=newline)

    table = RasUnsteady.get_inline_hydrograph_boundaries(path)

    assert list(table["data_count"]) == [count, 2]
    assert list(table.iloc[0]["values"]) == list(range(count))
    assert list(table.iloc[1]["values"]) == [7, 8]
    # Values rise by one per 15 minutes, so the last one is the peak.
    assert table.iloc[0]["peak_value"] == count - 1
    assert table.iloc[0]["time_to_peak_hrs"] == (count - 1) / 4


@pytest.mark.parametrize("present", [15, 5200])
def test_header_count_above_the_data_stops_at_the_next_keyword(tmp_path, present):
    path = write(
        tmp_path, hydrograph(100, range(present), count=9999), hydrograph(200, [7, 8])
    )

    table = RasUnsteady.get_inline_hydrograph_boundaries(path)

    assert list(table["data_count"]) == [9999, 2]
    assert list(table.iloc[0]["values"]) == list(range(present))
    assert list(table.iloc[1]["values"]) == [7, 8]


@pytest.mark.parametrize(
    "keyword",
    [
        "Flow Hydrograph QMult= 9",
        "  Flow Hydrograph QMult= 9",
        "\tFlow Hydrograph QMult= 9",
        "2D Flow Area=Area3",
        "-9 Marker= 9",
    ],
)
@pytest.mark.parametrize("rows", [1, 501])
def test_keyword_line_never_becomes_a_value(tmp_path, keyword, rows):
    """A count above the data runs into the next line, whatever it starts with."""
    path = write(
        tmp_path,
        [LOCATION.format(1), "Interval=15MIN", "Flow Hydrograph= 99999",
         *rows_of([1, 2] * 5 * rows), keyword, *TAIL],
    )

    row = RasUnsteady.get_inline_hydrograph_boundaries(path).iloc[0]

    assert list(row["values"]) == [1, 2] * 5 * rows
    assert row["peak_value"] == 2


@pytest.mark.parametrize(
    "first, value", [(".1234567", 0.1234567), ("+1234567", 1234567), ("-.123456", -0.123456)]
)
def test_full_width_first_field_is_data(tmp_path, first, value):
    """An 8-character first field leaves no leading space on its line."""
    data = [f"{first}       2       3", " " * 72 + f"{9:>8}"]
    data[0] += " " * (80 - len(data[0]))
    path = write(
        tmp_path,
        [LOCATION.format(1), "Interval=15MIN", "Flow Hydrograph= 4", *data, *TAIL],
    )

    row = RasUnsteady.get_inline_hydrograph_boundaries(path).iloc[0]

    assert list(row["values"]) == [value, 2, 3, 9]


@pytest.mark.parametrize("blank", ["", "   ", " " * 80])
def test_blank_line_does_not_hide_a_later_peak(tmp_path, blank):
    path = write(
        tmp_path,
        [LOCATION.format(1), "Interval=15MIN", "Flow Hydrograph= 30",
         *rows_of([1, 2]), blank, "     500", *TAIL],
    )

    row = RasUnsteady.get_inline_hydrograph_boundaries(path).iloc[0]

    assert list(row["values"]) == [1, 2, 500]


@pytest.mark.parametrize("stop", ["  Reach 7 notes", "2D area 7"])
def test_text_line_ends_the_table(tmp_path, stop):
    path = write(
        tmp_path,
        [LOCATION.format(1), "Interval=15MIN", "Flow Hydrograph= 30",
         *rows_of([1, 2]), stop, "     500", *TAIL],
    )

    row = RasUnsteady.get_inline_hydrograph_boundaries(path).iloc[0]

    assert list(row["values"]) == [1, 2]


# --- rating curves: the header counts pairs -------------------------------------


@pytest.mark.parametrize("newline", ["\r\n", "\n"], ids=["crlf", "lf"])
def test_rating_curve_returns_both_values_of_every_pair(tmp_path, newline):
    path = write(
        tmp_path, rating_curve(1, HEC_CURVE_ROWS, 7), hydrograph(2, [10, 20, 30]), newline=newline
    )

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)
    tables = RasUnsteady.extract_tables(path, ras_object=RAS)

    assert frame.iloc[0]["Tables"]["Rating Curve"]["Value"].tolist() == HEC_CURVE
    assert frame.iloc[1]["Tables"]["Flow Hydrograph"]["Value"].tolist() == [10, 20, 30]
    assert tables["Rating Curve="]["Value"].tolist() == HEC_CURVE
    assert tables["Flow Hydrograph="]["Value"].tolist() == [10, 20, 30]
    assert set(tables) == {"Rating Curve=", "Flow Hydrograph="}


# Five pairs fill one line: 5 -> 1 row, 6 -> 2 rows, 255 -> 51 rows, 2505 -> 501 rows.
@pytest.mark.parametrize("pairs, rows", [(1, 1), (5, 1), (6, 2), (245, 49), (255, 51), (2505, 501)])
def test_rating_curve_row_span(tmp_path, pairs, rows):
    values = list(range(2 * pairs))
    path = write(tmp_path, rating_curve(1, rows_of(values), pairs), hydrograph(2, [1]))

    # Flow Title, Boundary Location and the header precede data line index 3.
    assert RasUnsteady.identify_tables(read_lines(path))[0] == ("Rating Curve=", 3, 3 + rows)
    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)
    assert frame.iloc[0]["Tables"]["Rating Curve"]["Value"].tolist() == values
    assert len(frame) == 2


@pytest.mark.parametrize("tail", [TAIL, []], ids=["dss-path-follows", "boundary-follows"])
def test_rating_curve_count_above_the_data_keeps_the_next_boundary(tmp_path, tail):
    """A count written as values (10) for five pairs must not read past the data."""
    curve = [LOCATION.format(1), "Rating Curve= 10 ", HEC_CURVE_ROWS[0], *tail]
    path = write(tmp_path, curve, hydrograph(20, [1, 2, 3]))

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)
    tables = RasUnsteady.extract_tables(path, ras_object=RAS)

    assert frame["River Station"].tolist() == ["1", "20"]
    assert frame.iloc[0]["Tables"]["Rating Curve"]["Value"].tolist() == HEC_CURVE[:10]
    assert frame.iloc[1]["Tables"]["Flow Hydrograph"]["Value"].tolist() == [1, 2, 3]
    assert tables["Rating Curve="]["Value"].tolist() == HEC_CURVE[:10]
    assert RasUnsteady.identify_tables(read_lines(path))[0] == ("Rating Curve=", 3, 4)


def test_hydrograph_count_above_the_data_keeps_the_next_boundary(tmp_path):
    path = write(tmp_path, hydrograph(1, [4, 5, 6], count=60), hydrograph(20, [1, 2, 3]))

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)

    assert frame["River Station"].tolist() == ["1", "20"]
    assert frame.iloc[0]["Tables"]["Flow Hydrograph"]["Value"].tolist() == [4, 5, 6]
    assert frame.iloc[1]["Tables"]["Flow Hydrograph"]["Value"].tolist() == [1, 2, 3]


@pytest.mark.parametrize("name", ["Flow Hydrograph", "Rating Curve"])
def test_span_stops_at_the_end_of_the_file(tmp_path, name):
    path = write(tmp_path, [LOCATION.format(1), f"{name}= 30 ", *HEC_CURVE_ROWS])

    # Flow Title, Boundary Location and the header, then two data lines: five in all.
    assert RasUnsteady.identify_tables(read_lines(path)) == [(f"{name}=", 3, 5)]


@pytest.mark.parametrize(
    "name, count, expected",
    [
        ("Flow Hydrograph", 2, 2),
        ("Flow Hydrograph", 11, 11),
        ("Stage Hydrograph", 7, 7),
        ("Lateral Inflow Hydrograph", 3, 3),
        ("Rating Curve", 2, 4),
        ("Rating Curve", 6, 12),
    ],
)
def test_readers_agree_when_the_count_is_below_the_data(tmp_path, name, count, expected):
    path = write(tmp_path, [LOCATION.format(1), f"{name}= {count} ", *HEC_CURVE_ROWS, *TAIL])

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)
    tables = RasUnsteady.extract_tables(path, ras_object=RAS)

    assert frame.iloc[0]["Tables"][name]["Value"].tolist() == HEC_CURVE[:expected]
    assert tables[f"{name}="]["Value"].tolist() == HEC_CURVE[:expected]


def test_observed_stage_and_flow_count_is_pairs_too(tmp_path):
    """HEC's Ungaged_area.u03 declares 97 pairs; trimming must not drop any it reads."""
    name = "Observed Stage and Flow Hydrograph"
    path = write(tmp_path, [LOCATION.format(1), f"{name}= 7 ", *HEC_CURVE_ROWS, *TAIL])

    table = RasUnsteady.extract_tables(path, ras_object=RAS)[f"{name}="]

    # Only the first line is read (a known limit), and all of it is kept.
    assert table["Value"].tolist() == HEC_CURVE[:10]


def test_table_at_end_of_file_with_a_high_count(tmp_path):
    path = write(tmp_path, [LOCATION.format(1), "Rating Curve= 10 ", HEC_CURVE_ROWS[0]])

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)

    assert frame.iloc[0]["Tables"]["Rating Curve"]["Value"].tolist() == HEC_CURVE[:10]
    table = RasUnsteady.extract_tables(path, ras_object=RAS)["Rating Curve="]
    assert table["Value"].tolist() == HEC_CURVE[:10]


# --- read, change, write back ------------------------------------------------------


def _scale_first_table(path, factor):
    name, start, end = RasUnsteady.identify_tables(read_lines(path))[0]
    table = RasUnsteady.parse_fixed_width_table(read_lines(path), start, end)
    table["Value"] *= factor
    RasUnsteady.write_table_to_file(path, name, table, start, ras_object=RAS)


def test_scaling_a_rating_curve_writes_every_pair(tmp_path):
    path = write(tmp_path, rating_curve(1, HEC_CURVE_ROWS, 7), hydrograph(2, [10, 20]))
    before = path.read_bytes().split(b"\r\n")

    _scale_first_table(path, 2)

    after = path.read_bytes().split(b"\r\n")
    assert after[:3] + after[5:] == before[:3] + before[5:]
    curve = RasUnsteady.get_rating_curve(path, ras_object=RAS)
    assert curve["stage"].tolist() == [1058.4, 1070, 1080, 1114.6, 1124.2, 1128.2, 1137.2]
    assert curve["discharge"].tolist() == [0, 2000, 6000, 33000, 54000, 65000, 94000]


def test_scaling_a_long_hydrograph_writes_every_value(tmp_path):
    path = write(tmp_path, hydrograph(1, range(5023)), rating_curve(2, HEC_CURVE_ROWS, 7))
    before = path.read_bytes().split(b"\r\n")

    _scale_first_table(path, 3)

    after = path.read_bytes().split(b"\r\n")
    # Title, location, interval and header, then 503 data rows.
    assert after[:4] + after[507:] == before[:4] + before[507:]
    values = RasUnsteady.get_inline_hydrograph_boundaries(path).iloc[0]["values"]
    assert list(values) == list(range(0, 3 * 5023, 3))


def test_real_hec_rating_curve(tmp_path):
    try:
        from ras_commander import RasExamples

        project = RasExamples.extract_project(
            "ContractionExpansionMinorLosses", output_path=tmp_path, suffix="_rating"
        )
    except Exception:
        pytest.skip("ContractionExpansionMinorLosses example not available")
    path = Path(project) / "ContExp.u02"

    frame = RasUnsteady.extract_boundary_and_tables(path, ras_object=RAS)
    curves = [t["Rating Curve"]["Value"].tolist() for t in frame["Tables"] if "Rating Curve" in t]

    assert curves == [HEC_CURVE]
    table = RasUnsteady.extract_tables(path, ras_object=RAS)["Rating Curve="]
    assert table["Value"].tolist() == HEC_CURVE
