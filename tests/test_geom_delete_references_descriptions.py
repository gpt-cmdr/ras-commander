"""Reference checks and description handling for lateral, storage area and connection deletes.

Inputs are copies of the HEC-RAS BaldEagleCrkMulti2D example text files. The
description cases insert free text that looks like geometry records; each
expected result is the same delete applied to an unmodified copy, with the
inserted text where it was.
"""

import shutil
from pathlib import Path

import pytest

from ras_commander import GeomLateral, GeomStorage
from ras_commander.RasExamples import RasExamples
from ras_commander.RasUnsteady import RasUnsteady

RIVER, REACH = "Bald Eagle Cr.", "Lock Haven"
NODE_PREFIX = b"Type RM Length L Ch R = "
G06_LATERALS = ["104700", "102900", "80300", "74000", "35300", "5999", "2700"]


@pytest.fixture(scope="module")
def bald_eagle_project(tmp_path_factory):
    return Path(RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path_factory.mktemp("ras_examples")
    ))


def _copy(project: Path, dest: Path, names) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    copies = {}
    for name in names:
        target = dest / f"BaldEagleDamBrk.{name}"
        shutil.copy2(project / target.name, target)
        copies[name] = target
    return copies


def _description(*text: bytes) -> list:
    return [b"BEGIN DESCRIPTION:\r\n", *(t + b"\r\n" for t in text), b"END DESCRIPTION:\r\n"]


def _insert(data: bytes, index: int, new_lines: list) -> bytes:
    lines = data.splitlines(keepends=True)
    lines[index:index] = new_lines
    return b"".join(lines)


def _index(data: bytes, prefix: bytes) -> int:
    (index,) = [i for i, line in enumerate(data.splitlines(keepends=True)) if line.startswith(prefix)]
    return index


def _backups(folder: Path) -> set:
    return set(folder.glob("*.bak*"))


# --- Lateral structures ------------------------------------------------------

def test_delete_lateral_structures_ignores_record_text_in_descriptions(bald_eagle_project, tmp_path):
    stock = _copy(bald_eagle_project, tmp_path / "stock", ("g06",))["g06"]
    original = stock.read_bytes()
    # A description before the laterals names another reach, and one inside the
    # 35300 block holds a reach header that would otherwise end the block early.
    before_at = _index(original, b"BEGIN DESCRIPTION")
    inside_at = _index(original, NODE_PREFIX + b"6 ,35300   ,") + 1
    other_reach = f"River Reach={RIVER:<16},{'Other Reach':<16}".encode()
    own_reach = f"River Reach={RIVER:<16},{REACH:<16}".encode()
    constructed = _insert(original, inside_at, _description(own_reach))
    constructed = _insert(constructed, before_at + 1, [other_reach + b"\r\n"])

    edited = _copy(bald_eagle_project, tmp_path / "edited", ("g06",))["g06"]
    edited.write_bytes(constructed)
    GeomLateral.delete_lateral_structures(stock, RIVER, REACH, ["74000", "35300"])
    GeomLateral.delete_lateral_structures(edited, RIVER, REACH, ["74000", "35300"])

    assert edited.read_bytes() == _insert(stock.read_bytes(), before_at + 1, [other_reach + b"\r\n"])

    # Without its END DESCRIPTION the text has no known extent: refuse before writing.
    lines = constructed.splitlines(keepends=True)
    unterminated = b"".join(lines[:before_at + 3] + lines[before_at + 4:])
    assert lines[before_at + 3].startswith(b"END DESCRIPTION")
    target = _copy(bald_eagle_project, tmp_path / "unterminated", ("g06",))["g06"]
    target.write_bytes(unterminated)
    with pytest.raises(ValueError, match=rf"line {before_at + 1}: BEGIN DESCRIPTION has no END"):
        GeomLateral.delete_lateral_structures(target, RIVER, REACH, ["74000"])
    assert target.read_bytes() == unterminated
    assert not _backups(target.parent)


# --- Storage areas -----------------------------------------------------------

def _ready_for_storage_delete(files: dict) -> None:
    """Fixture F order: laterals and the SA/2D connection go before the storage areas."""
    GeomLateral.delete_lateral_structures(files["g06"], RIVER, REACH, G06_LATERALS)
    GeomLateral.delete_connection(files["g06"], "LockhavenTo190")


def test_delete_storage_areas_refuses_unsteady_references(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_for_storage_delete(files)
    names = ["190", "195", "255"]
    before = {path: path.read_bytes() for path in files.values()}
    existing = _backups(tmp_path)

    # Real u07 records: the initial storage elevations of the three areas.
    with pytest.raises(ValueError, match=r"BaldEagleDamBrk\.u07 line \d+: Initial Storage Elev"):
        GeomStorage.delete_storage_areas(files["g06"], names)
    assert {path: path.read_bytes() for path in files.values()} == before
    assert _backups(tmp_path) == existing

    initial = RasUnsteady.get_initial_conditions(files["u07"])
    keep = initial[~((initial["type"] == "storage") & initial["area_name"].isin(names))]
    RasUnsteady.set_initial_conditions(files["u07"], keep, auto_set_method=False)
    cleared = files["u07"].read_bytes()

    # Constructed records in the field positions the HEC-RAS examples use.
    blank = " " * 16
    for record, key in (
        (f"Boundary Location={blank},{blank},{' ' * 8},{' ' * 8},{blank},195             ",
         "Boundary Location"),
        (f"Elev Controlled Gate Stage Diff=2,0,{blank},{blank},{' ' * 8},{blank},"
         f"{blank},{blank},{' ' * 8},255             ", "Elev Controlled Gate Stage Diff"),
    ):
        files["u07"].write_bytes(cleared + record.encode() + b"\r\n")
        geometry = files["g06"].read_bytes()
        with pytest.raises(ValueError, match=rf"u07 line \d+: {key}"):
            GeomStorage.delete_storage_areas(files["g06"], names)
        assert files["g06"].read_bytes() == geometry
    files["u07"].write_bytes(cleared)

    geometry = files["g06"].read_bytes()
    backup = GeomStorage.delete_storage_areas(files["g06"], names)
    assert backup.read_bytes() == geometry
    areas = GeomStorage.get_storage_areas(files["g06"], exclude_2d=False)
    assert sorted(areas["Name"]) == ["193", "194", "LockHaven"]
    kept = iter(geometry.splitlines(keepends=True))
    assert all(line in kept for line in files["g06"].read_bytes().splitlines(keepends=True))


def test_delete_storage_areas_ignores_record_text_in_descriptions(bald_eagle_project, tmp_path):
    results = {}
    for label in ("stock", "edited"):
        files = _copy(bald_eagle_project, tmp_path / label, ("g06",))
        _ready_for_storage_delete(files)
        if label == "edited":
            data = files["g06"].read_bytes()
            at = _index(data, b"BEGIN DESCRIPTION") + 1
            # A second "190" header and a connection endpoint, as free text.
            files["g06"].write_bytes(_insert(
                data, at, [b"Storage Area=190,0,0\r\n", b"Connection Up SA=255\r\n"]
            ))
        GeomStorage.delete_storage_areas(files["g06"], ["190", "195", "255"])
        results[label] = files["g06"].read_bytes()
    at = _index(results["stock"], b"BEGIN DESCRIPTION") + 1
    assert results["edited"] == _insert(
        results["stock"], at, [b"Storage Area=190,0,0\r\n", b"Connection Up SA=255\r\n"]
    )


# --- Connections -------------------------------------------------------------

def test_delete_connection_refuses_plan_and_unsteady_references(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g01", "p01", "p02", "u01"))
    before = {path: path.read_bytes() for path in files.values()}

    with pytest.raises(ValueError, match=r"connection 'Dam'.*p01 line \d+: Breach Loc.*u01 line \d+: Boundary Location"):
        GeomLateral.delete_connection(files["g01"], "Dam")
    with pytest.raises(ValueError, match=r"connection 'Upper Levee'.*p01 line \d+: Breach Loc"):
        GeomLateral.delete_connection(files["g01"], "Upper Levee")
    with pytest.raises(ValueError, match="Connection not found"):
        GeomLateral.delete_connection(files["g01"], "Absent")
    assert {path: path.read_bytes() for path in files.values()} == before
    assert not _backups(tmp_path)


def test_delete_connection_ignores_record_text_in_descriptions(bald_eagle_project, tmp_path):
    stock = _copy(bald_eagle_project, tmp_path / "stock", ("g01",))["g01"]
    original = stock.read_bytes()
    header_at = _index(original, b"Connection=Dam ")
    header = original.splitlines()[header_at]
    # g01 has no 1D nodes; put the surviving description after the title.
    title_at = _index(original, b"Geom Title=")
    # Inside the Dam block: a record that would otherwise end the block early.
    inside = _description(b"Storage Area=Pool,0,0")
    # Before the block: a copy of the Dam header as free text, and a byte
    # that is not UTF-8, which must survive the rewrite.
    earlier = _description(header, b"caf\xe9")
    constructed = _insert(original, header_at + 1, inside)
    constructed = _insert(constructed, title_at + 1, earlier)
    edited = _copy(bald_eagle_project, tmp_path / "edited", ("g01",))["g01"]
    edited.write_bytes(constructed)

    GeomLateral.delete_connection(stock, "Dam")
    GeomLateral.delete_connection(edited, "Dam")

    assert edited.read_bytes() == _insert(stock.read_bytes(), title_at + 1, earlier)

    lines = constructed.splitlines(keepends=True)
    assert lines[title_at + 4].startswith(b"END DESCRIPTION")
    unterminated = b"".join(lines[:title_at + 4] + lines[title_at + 5:])
    target = _copy(bald_eagle_project, tmp_path / "unterminated", ("g01",))["g01"]
    target.write_bytes(unterminated)
    with pytest.raises(ValueError, match=rf"line {title_at + 2}: BEGIN DESCRIPTION has no END"):
        GeomLateral.delete_connection(target, "Dam")
    assert target.read_bytes() == unterminated
    assert not _backups(target.parent)


# --- Plan and unsteady flow descriptions -------------------------------------

AREA_REFERENCE = b"Initial Storage Elev=190             ,10"
AREA_BOUNDARY = (b"Boundary Location=" + b",".join([b" " * 16, b" " * 16, b" " * 8, b" " * 8, b" " * 16])
                 + b",195             ")


@pytest.mark.parametrize("marker", [b"DESCRIPTION", b"FILE DESCRIPTION", b"BOUNDARY DESCRIPTION"])
def test_delete_storage_areas_ignores_unsteady_description_text(bald_eagle_project, tmp_path, marker):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_for_storage_delete(files)
    names = ["190", "195", "255"]
    initial = RasUnsteady.get_initial_conditions(files["u07"])
    keep = initial[~((initial["type"] == "storage") & initial["area_name"].isin(names))]
    RasUnsteady.set_initial_conditions(files["u07"], keep, auto_set_method=False)
    notes = [b"BEGIN " + marker + b":", AREA_REFERENCE, AREA_BOUNDARY, b"END " + marker + b":"]
    cleared = files["u07"].read_bytes()
    geometry = files["g06"].read_bytes()

    # Without its end marker the description has no known extent.
    unterminated = _insert(cleared, 2, [line + b"\r\n" for line in notes[:-1]])
    files["u07"].write_bytes(unterminated)
    with pytest.raises(ValueError, match=rf"u07 line 3: BEGIN {marker.decode()} has no END"):
        GeomStorage.delete_storage_areas(files["g06"], names)
    assert files["g06"].read_bytes() == geometry

    # A real record after the description is still a reference.
    described = _insert(cleared, 2, [line + b"\r\n" for line in notes])
    files["u07"].write_bytes(described + AREA_REFERENCE + b"\r\n")
    with pytest.raises(ValueError, match="Initial Storage Elev") as caught:
        GeomStorage.delete_storage_areas(files["g06"], names)
    assert "Boundary Location" not in str(caught.value)

    files["u07"].write_bytes(described)
    GeomStorage.delete_storage_areas(files["g06"], names)
    assert files["u07"].read_bytes() == described


def test_plan_description_text_is_neither_a_reference_nor_removed(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13"))
    plan = files["p13"].read_bytes()
    breach = f"Breach Loc={RIVER:<16},{REACH:<16},{'35300':<8},True,{'':<16}".encode()
    dam = b"Breach Loc=" + b",".join([b" " * 16, b" " * 16, b" " * 8, b"True", b"LockhavenTo190  "])
    described = _insert(plan, 1, _description(b"Geom File=g99", breach, dam))
    files["p13"].write_bytes(described)

    # The note's Geom File= does not unbind the plan, and its breach text stays.
    assert GeomLateral._plans_for_geometry(files["g06"])[0][0] == files["p13"]
    GeomLateral.delete_lateral_structures(files["g06"], RIVER, REACH, ["35300"])
    GeomLateral.delete_connection(files["g06"], "LockhavenTo190")
    assert files["p13"].read_bytes().startswith(
        b"".join(described.splitlines(keepends=True)[:6])
    )
