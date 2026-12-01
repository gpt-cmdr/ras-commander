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
