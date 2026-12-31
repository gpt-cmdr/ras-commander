"""Cross-section HTAB authoring writes the record HEC-RAS reads.

HEC-RAS stores a cross section's hydraulic-table start elevation, increment
and point count in one record, ``XS HTab Starting El and Incr=S,I, N``, placed
after ``XS Rating Curve=``. Earlier releases inserted separate
``HTAB Starting El and Incr=`` and ``HTAB Number of Points=`` records after the
section header when a section had no native record; HEC-RAS 7.0.2 ignores
those, so the requested table was silently replaced by the native default.

JunctionHydraulics g03 is a real HEC-RAS example whose sections carry no
native HTAB record, which exercises the insertion path. g01 carries native
records on every section.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.geom.GeomCrossSection import GeomCrossSection

RECORD = "XS HTab Starting El and Incr="
LEGACY = ("HTAB Starting El and Incr=", "HTAB Number of Points=")


@pytest.fixture(scope="module")
def junction_project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("junction_htab")
    return Path(RasExamples.extract_project("JunctionHydraulics", output_path=root))


def _geometry(project: Path, number: str, tmp_path: Path) -> Path:
    target = tmp_path / f"JunctionHydraulics.g{number}"
    shutil.copy2(project / f"JunctionHydraulics.g{number}", target)
    return target


def _section_block(geom_file: Path, river: str, reach: str, rs: str) -> list[str]:
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    start = GeomCrossSection._find_cross_section(lines, river, reach, rs)
    assert start is not None
    end = GeomCrossSection._find_xs_section_end(lines, start)
    return lines[start:end]


def _first_section(geom_file: Path) -> tuple[str, str, str]:
    xs = GeomCrossSection.get_cross_sections(geom_file)
    xs = xs[xs["Type"] == 1] if "Type" in xs.columns else xs
    row = xs.iloc[0]
    return row["River"], row["Reach"], str(row["RS"])


def test_inserts_native_record_where_hec_ras_writes_it(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "03", tmp_path)
    river, reach, rs = _first_section(geom_file)
    before = _section_block(geom_file, river, reach, rs)
    assert not any(line.startswith(RECORD) for line in before)

    start = math.ceil(GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["invert"]) + 0.25
    GeomCrossSection.set_xs_htab_params(
        geom_file, river, reach, rs, starting_el=start, increment=0.5, num_points=40
    )

    block = _section_block(geom_file, river, reach, rs)
    assert not any(line.startswith(LEGACY) for line in block)
    records = [line for line in block if line.startswith(RECORD)]
    assert records == [f"XS HTab Starting El and Incr={start:g},0.5, 40 \n"]
    rating = next(i for i, line in enumerate(block) if line.startswith("XS Rating Curve="))
    assert block[rating + 1] == records[0]
    # Only the record was added; nothing else in the section changed.
    assert [line for line in block if line != records[0]] == before

    params = GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)
    assert params["record_format"] == "native"
    assert (params["starting_el"], params["increment"], params["num_points"]) == (start, 0.5, 40)


def test_migrates_legacy_records_to_native_record(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "03", tmp_path)
    river, reach, rs = _first_section(geom_file)
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    start_el = math.ceil(GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["invert"]) + 0.2
    start = GeomCrossSection._find_cross_section(lines, river, reach, rs)
    # The records an earlier release inserted after the section header.
    lines[start + 1:start + 1] = [
        f"HTAB Starting El and Incr={start_el:10.1f},{1.0:10.4f}\n",
        "HTAB Number of Points= 30\n",
    ]
    geom_file.write_text("".join(lines), encoding="utf-8")
    assert GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["record_format"] == "legacy"

    GeomCrossSection.set_xs_htab_params(geom_file, river, reach, rs, increment=0.25)

    block = _section_block(geom_file, river, reach, rs)
    assert not any(line.startswith(LEGACY) for line in block)
    assert [line for line in block if line.startswith(RECORD)] == [
        f"XS HTab Starting El and Incr={start_el:g},0.25, 30 \n"
    ]


def test_new_record_requires_all_three_values(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "03", tmp_path)
    river, reach, rs = _first_section(geom_file)
    original = geom_file.read_bytes()

    with pytest.raises(ValueError, match="supply all three"):
        GeomCrossSection.set_xs_htab_params(geom_file, river, reach, rs, num_points=40)
    assert geom_file.read_bytes() == original


def test_updates_existing_native_record_in_place(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "01", tmp_path)
    river, reach, rs = _first_section(geom_file)
    before = _section_block(geom_file, river, reach, rs)
    old = next(line for line in before if line.startswith(RECORD))

    GeomCrossSection.set_xs_htab_params(geom_file, river, reach, rs, num_points=60)

    block = _section_block(geom_file, river, reach, rs)
    new = next(line for line in block if line.startswith(RECORD))
    assert block.index(new) == before.index(old)
    assert new.endswith(", 60 \n")
    assert len(block) == len(before)


def test_batch_writer_inserts_native_records(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "03", tmp_path)

    result = GeomCrossSection.set_all_xs_htab_params(
        geom_file, starting_el="invert", increment=0.5, num_points=50, create_backup=False
    )

    text = geom_file.read_text(encoding="utf-8")
    assert result["modified"] > 0
    assert text.count(RECORD) == result["modified"]
    assert not any(line.startswith(LEGACY) for line in text.splitlines())
    # CodeRabbit #924: each modified section holds exactly one record with its
    # own values, not just the right total across the file.
    assert len(result["xs_details"]) == result["modified"]
    for detail in result["xs_details"]:
        block = _section_block(geom_file, detail["river"], detail["reach"], detail["rs"])
        records = [line for line in block if line.startswith(RECORD)]
        assert records == [
            GeomCrossSection._format_xs_htab_record(
                detail["starting_el"], detail["increment"], detail["num_points"]
            )
        ], (detail, records)


def _replace_in_section(geom_file: Path, river, reach, rs, old_prefix: str, new_lines: list[str]):
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    start = GeomCrossSection._find_cross_section(lines, river, reach, rs)
    end = GeomCrossSection._find_xs_section_end(lines, start)
    idx = next(i for i in range(start, end) if lines[i].startswith(old_prefix))
    lines[idx:idx + 1] = new_lines
    geom_file.write_text("".join(lines), encoding="utf-8")


def test_inserts_after_the_data_rows_of_a_nonzero_rating_curve(junction_project, tmp_path):
    # CodeRabbit #922: the record was inserted right after the header,
    # splitting a rating curve block that declares data pairs.
    geom_file = _geometry(junction_project, "03", tmp_path)
    river, reach, rs = _first_section(geom_file)
    rating = [
        "XS Rating Curve= 6 ,0\n",
        "     100      10     200      11     300      12     400      13     500      14\n",
        "     600      15\n",
    ]
    _replace_in_section(geom_file, river, reach, rs, "XS Rating Curve=", rating)
    start = math.ceil(GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["invert"]) + 0.25

    GeomCrossSection.set_xs_htab_params(
        geom_file, river, reach, rs, starting_el=start, increment=0.5, num_points=40
    )

    block = _section_block(geom_file, river, reach, rs)
    header = block.index(rating[0])
    assert block[header:header + 4] == rating + [f"{RECORD}{start:g},0.5, 40 \n"]


def test_small_positive_increment_is_never_written_as_zero():
    # CodeRabbit #922: six fixed decimals wrote 4e-7 as "0".
    record = GeomCrossSection._format_xs_htab_record(100.0, 4e-7, 20)
    assert record == f"{RECORD}100,0.0000004, 20 \n"
    assert GeomCrossSection._format_xs_htab_record(70.75, 0.5, 20) == f"{RECORD}70.75,0.5, 20 \n"
    with pytest.raises(ValueError, match="without becoming 0"):
        GeomCrossSection._format_xs_htab_record(100.0, 1e-12, 20)


def test_batch_writer_rejects_an_unrepresentable_increment(junction_project, tmp_path):
    geom_file = _geometry(junction_project, "03", tmp_path)
    original = geom_file.read_bytes()
    with pytest.raises(ValueError):
        GeomCrossSection.set_all_xs_htab_params(
            geom_file, starting_el="invert", increment=1e-12, num_points=50, create_backup=False
        )
    assert geom_file.read_bytes() == original


def test_description_text_is_not_read_or_removed_as_legacy_records(junction_project, tmp_path):
    # CodeRabbit #922: legacy-record collection also matched description text.
    geom_file = _geometry(junction_project, "03", tmp_path)
    river, reach, rs = _first_section(geom_file)
    description = [
        "BEGIN DESCRIPTION:\n",
        "HTAB Starting El and Incr= is the key an old release wrote\n",
        "HTAB Number of Points= 30\n",
        "END DESCRIPTION:\n",
    ]
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    start = GeomCrossSection._find_cross_section(lines, river, reach, rs)
    lines[start + 1:start + 1] = description
    geom_file.write_text("".join(lines), encoding="utf-8")

    params = GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)
    assert params["record_format"] is None and params["num_points"] is None

    start_el = math.ceil(params["invert"]) + 0.25
    GeomCrossSection.set_xs_htab_params(
        geom_file, river, reach, rs, starting_el=start_el, increment=0.5, num_points=40
    )
    block = _section_block(geom_file, river, reach, rs)
    assert block[1:5] == description
    assert [line for line in block if line.startswith(RECORD)] == [f"{RECORD}{start_el:g},0.5, 40 \n"]


@pytest.mark.parametrize(
    "value",
    [0.9234564, 0.10000004, 702.3000000000001, 1.23456789012e-05, -3.0000007],
)
def test_htab_numbers_are_written_exactly(value):
    # CodeRabbit #924: a six-decimal text within rel_tol=1e-6 was accepted,
    # so 0.9234564 was written as 0.923456 after validation saw 0.9234564.
    text = GeomCrossSection._format_htab_number(value)
    assert float(text) == value
    assert "e" not in text.lower()


def test_htab_record_keeps_the_validated_values():
    assert (
        GeomCrossSection._format_xs_htab_record(0.9234564, 0.10000004, 20)
        == f"{RECORD}0.9234564,0.10000004, 20 \n"
    )
    # Usual values are still written the way HEC-RAS writes them.
    assert GeomCrossSection._format_htab_number(70.75) == "70.75"
    assert GeomCrossSection._format_htab_number(0.5) == "0.5"
    assert GeomCrossSection._format_htab_number(100.0) == "100"


def test_record_inserted_after_an_unterminated_last_line_is_its_own_line(
    junction_project, tmp_path
):
    # CodeRabbit #924: with "XS Rating Curve= 0 ,0" as the file's last line and
    # no newline, the record was appended to that line and could not be read.
    geom_file = _geometry(junction_project, "03", tmp_path)
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    last_rating = max(i for i, line in enumerate(lines) if line.startswith("XS Rating Curve="))
    geom_file.write_text(
        "".join(lines[:last_rating]) + lines[last_rating].rstrip("\r\n"), encoding="utf-8"
    )
    xs = GeomCrossSection.get_cross_sections(geom_file)
    row = xs.iloc[-1]
    river, reach, rs = row["River"], row["Reach"], str(row["RS"])
    start_el = math.ceil(GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["invert"] * 4) / 4

    GeomCrossSection.set_xs_htab_params(
        geom_file, river, reach, rs, starting_el=start_el, increment=0.5, num_points=40
    )

    text = geom_file.read_text(encoding="utf-8")
    assert text.endswith(f"XS Rating Curve= 0 ,0\n{RECORD}{start_el:g},0.5, 40 \n")
    params = GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)
    assert params["num_points"] == 40


def test_description_lines_that_look_like_headers_do_not_end_a_section(
    junction_project, tmp_path
):
    # CodeRabbit #924 (outside diff): the section scan stopped at a
    # "River Reach=" line inside a description, so the reader missed the
    # native record and the writer inserted a second one into the text.
    geom_file = _geometry(junction_project, "01", tmp_path)
    river, reach, rs = _first_section(geom_file)
    description = [
        "BEGIN DESCRIPTION:\n",
        "River Reach=copied from the survey notes\n",
        "Type RM Length L Ch R = also quoted here\n",
        "END DESCRIPTION:\n",
    ]
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    start = GeomCrossSection._find_cross_section(lines, river, reach, rs)
    native_end = GeomCrossSection._find_xs_section_end(lines, start)
    lines[start + 1:start + 1] = description
    geom_file.write_text("".join(lines), encoding="utf-8")

    block = _section_block(geom_file, river, reach, rs)
    assert len(block) == native_end - start + len(description)
    assert GeomCrossSection.get_xs_htab_params(geom_file, river, reach, rs)["record_format"] is not None

    GeomCrossSection.set_xs_htab_params(geom_file, river, reach, rs, num_points=60)

    block = _section_block(geom_file, river, reach, rs)
    assert block[1:5] == description
    records = [line for line in block if line.startswith(RECORD)]
    assert len(records) == 1 and records[0].endswith(", 60 \n")


def test_an_unterminated_description_keeps_the_old_section_boundary():
    lines = [
        "Type RM Length L Ch R = 1 ,8       ,500,500,500\n",
        "BEGIN DESCRIPTION:\n",
        "no end marker follows\n",
        "Type RM Length L Ch R = 1 ,7       ,500,500,500\n",
        "BEGIN DESCRIPTION:\n",
        "END DESCRIPTION:\n",
    ]
    assert GeomCrossSection._find_xs_section_end(lines, 0) == 3
