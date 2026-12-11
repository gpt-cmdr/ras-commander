"""Regression coverage for deleting bridges, inline structures and 2D flow areas.

Every test edits copies of the HEC-RAS BaldEagleCrkMulti2D example text files
(geometry g06 and g10 with their plans and unsteady flow files). Removed blocks
are located by an independent header rule, and every other byte must survive.
"""

import shutil
from pathlib import Path

import pandas as pd
import pytest
from shapely.geometry import LineString, Point

from ras_commander import GeomBridge, GeomCrossSection, GeomInlineWeir, GeomLateral, GeomStorage
from ras_commander.RasExamples import RasExamples
from ras_commander.RasUnsteady import RasUnsteady

RIVER, REACH = "Bald Eagle Cr.", "Lock Haven"
NODE_PREFIX = b"Type RM Length L Ch R = "
AREA_END = (b"Storage Area=", b"Connection=", b"BC Line Name=", b"BreakLine Name=",
            b"LCMann Time=", b"Chan Stop Cuts=")


@pytest.fixture(scope="module")
def bald_eagle_project(tmp_path_factory):
    return Path(RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path_factory.mktemp("ras_examples")
    ))


def _copy(project: Path, dest: Path, names) -> dict:
    copies = {}
    for name in names:
        target = dest / f"BaldEagleDamBrk.{name}"
        shutil.copy2(project / target.name, target)
        copies[name] = target
    return copies


def _without(data: bytes, starts, stop) -> bytes:
    """Remove each block from a header line to the line before ``stop(line)``."""
    lines = data.splitlines(keepends=True)
    drop = set()
    for start in starts:
        matches = [i for i, line in enumerate(lines) if line.startswith(start)]
        assert len(matches) == 1, start
        end = matches[0] + 1
        while end < len(lines) and not stop(lines[end]):
            end += 1
        drop.update(range(matches[0], end))
    return b"".join(line for i, line in enumerate(lines) if i not in drop)


def _node_header(type_code: str, station: str) -> bytes:
    return NODE_PREFIX + f"{type_code} ,{station:<8},".encode()


def _without_nodes(data: bytes, type_code: str, stations) -> bytes:
    return _without(data, [_node_header(type_code, s) for s in stations],
                    lambda line: line.startswith(NODE_PREFIX))


def _without_areas(data: bytes, names) -> bytes:
    return _without(data, [f"Storage Area={n:<16},".encode() for n in names],
                    lambda line: line.startswith(AREA_END))


def _connections(geom_file: Path) -> pd.DataFrame:
    """Connection inventory without its file line positions."""
    return GeomLateral.get_connections(geom_file).drop(
        columns=["StartLine", "EndLine"], errors="ignore"
    )


def _single_removed_run(before: bytes, after: bytes) -> bytes:
    """Return the one contiguous line run that ``after`` lacks."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    head = 0
    while head < len(new) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < len(new) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    assert head + tail == len(new)
    return b"".join(old[head:len(old) - tail])


@pytest.mark.parametrize("geom, plans", [("g10", ("p17", "u09")), ("g06", ("p13", "u07"))])
def test_delete_all_bridges(bald_eagle_project, tmp_path, geom, plans):
    files = _copy(bald_eagle_project, tmp_path, (geom, *plans))
    geom_file = files[geom]
    original = geom_file.read_bytes()
    model_bytes = {name: files[name].read_bytes() for name in plans}
    before = GeomCrossSection.get_cross_sections(geom_file)
    bridges = [str(rs) for rs in GeomBridge.get_bridges(geom_file)["RS"]]
    assert bridges == before.loc[before.Type == 3, "RS"].tolist()
    assert len(bridges) == (6 if geom == "g10" else 8)

    backup = GeomBridge.delete_bridges(geom_file, RIVER, REACH, bridges)

    assert backup.read_bytes() == original
    assert geom_file.read_bytes() == _without_nodes(original, "3", bridges)
    assert GeomBridge.get_bridges(geom_file).empty
    pd.testing.assert_frame_equal(
        GeomCrossSection.get_cross_sections(geom_file),
        before.loc[before.Type != 3].reset_index(drop=True),
    )
    pd.testing.assert_frame_equal(
        GeomStorage.get_storage_areas(geom_file, exclude_2d=False),
        GeomStorage.get_storage_areas(backup, exclude_2d=False),
    )
    pd.testing.assert_frame_equal(_connections(geom_file),
                                  _connections(backup))
    for name in plans:
        assert files[name].read_bytes() == model_bytes[name]

    # Repeating the call deletes nothing and says why.
    deleted = geom_file.read_bytes()
    with pytest.raises(ValueError, match="absent"):
        GeomBridge.delete_bridges(geom_file, RIVER, REACH, bridges[:1])
    assert geom_file.read_bytes() == deleted

    # Two partial calls give the same bytes as one call.
    stepwise = tmp_path / "step" / geom_file.name
    stepwise.parent.mkdir()
    stepwise.write_bytes(original)
    GeomBridge.delete_bridges(stepwise, RIVER, REACH, bridges[::2])
    GeomBridge.delete_bridges(stepwise, RIVER, REACH, bridges[1::2])
    assert stepwise.read_bytes() == deleted


def test_delete_bridges_refusals(bald_eagle_project, tmp_path):
    geom_file = _copy(bald_eagle_project, tmp_path, ("g10", "p17", "u09"))["g10"]
    original = geom_file.read_bytes()
    sections = GeomCrossSection.get_cross_sections(geom_file)
    xs = str(sections.loc[sections.Type == 1, "RS"].iloc[0])
    for stations, message in (
        (["36737", "99999"], "absent"),
        ([xs], "Expected one Type 3"),
        (["35300"], "Expected one Type 3"),
        (["36737", "36737"], "unique"),
        ("36737", "sequence"),
        ([], "sequence"),
    ):
        with pytest.raises(ValueError, match=message):
            GeomBridge.delete_bridges(geom_file, RIVER, REACH, stations)
    with pytest.raises(ValueError, match="absent"):
        GeomBridge.delete_bridges(geom_file, RIVER, "Other Reach", ["36737"])
    assert geom_file.read_bytes() == original
    assert not list(tmp_path.glob("*.bak*"))


def test_delete_inline_structure(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    geom_file, plan, flow = files["g06"], files["p13"], files["u07"]
    original, plan_bytes = geom_file.read_bytes(), plan.read_bytes()
    before = GeomCrossSection.get_cross_sections(geom_file)
    assert GeomInlineWeir.get_weirs(geom_file)["RS"].astype(str).tolist() == ["81454"]

    # The gate-opening boundary condition in u07 still names the dam.
    with pytest.raises(ValueError, match=r"BaldEagleDamBrk\.u07 line \d+: Boundary Location"):
        GeomInlineWeir.delete_inline_structures(geom_file, RIVER, REACH, ["81454"])
    with pytest.raises(ValueError, match="Expected one Type 5"):
        GeomInlineWeir.delete_inline_structures(geom_file, RIVER, REACH, ["58673"])
    assert geom_file.read_bytes() == original and plan.read_bytes() == plan_bytes

    # Without that flow file, p13 is the only reference: its breach block goes.
    flow.unlink()
    backup = GeomInlineWeir.delete_inline_structures(geom_file, RIVER, REACH, ["81454"])

    assert backup.read_bytes() == original
    assert geom_file.read_bytes() == _without_nodes(original, "5", ["81454"])
    assert GeomInlineWeir.get_weirs(geom_file).empty
    pd.testing.assert_frame_equal(
        GeomCrossSection.get_cross_sections(geom_file),
        before.loc[before.Type != 5].reset_index(drop=True),
    )
    pd.testing.assert_frame_equal(GeomBridge.get_bridges(geom_file), GeomBridge.get_bridges(backup))
    removed = _single_removed_run(plan_bytes, plan.read_bytes())
    assert removed.startswith(b"Breach Loc=Bald Eagle Cr.  ,Lock Haven      ,81454   ,")
    breaches = [line for line in plan.read_bytes().splitlines() if line.startswith(b"Breach Loc=")]
    assert breaches == [b"Breach Loc=Bald Eagle Cr.  ,Lock Haven      ,21200   ,True,                "]
    assert Path(f"{plan}.bak").read_bytes() == plan_bytes

    deleted = geom_file.read_bytes()
    with pytest.raises(ValueError, match="absent"):
        GeomInlineWeir.delete_inline_structures(geom_file, RIVER, REACH, ["81454"])
    assert geom_file.read_bytes() == deleted


def test_delete_2d_flow_areas_with_plan_sections(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    geom_file, plan, flow = files["g06"], files["p13"], files["u07"]

    for names, message in (
        (["190"], "not a 2D flow area"),
        (["LockHaven"], "Lateral Weir End"),
        (["193", "194"], "Lateral Weir End"),
        (["193", "absent"], "absent"),
        (["193", "193"], "unique"),
    ):
        with pytest.raises(ValueError, match=message):
            GeomStorage.delete_2d_flow_areas(geom_file, names)
    assert not list(tmp_path.glob("*.bak*"))

    GeomLateral.delete_lateral_structures(geom_file, RIVER, REACH, ["35300", "74000"])
    with pytest.raises(ValueError, match=r"u07 line \d+: Initial Storage Elev"):
        GeomStorage.delete_2d_flow_areas(geom_file, ["193", "194"])

    initial = RasUnsteady.get_initial_conditions(flow)
    keep = initial[~((initial["type"] == "storage") & (initial["area_name"] == "193"))]
    RasUnsteady.set_initial_conditions(flow, keep, auto_set_method=False)

    original, plan_bytes = geom_file.read_bytes(), plan.read_bytes()
    points = GeomStorage.get_2d_computation_points(geom_file, "LockHaven")
    connections = _connections(geom_file)

    backup = GeomStorage.delete_2d_flow_areas(geom_file, ["193", "194"])

    assert backup.read_bytes() == original
    assert geom_file.read_bytes() == _without_areas(original, ["193", "194"])
    areas = GeomStorage.get_storage_areas(geom_file, exclude_2d=False)
    assert sorted(areas["Name"]) == ["190", "195", "255", "LockHaven"]
    assert areas.loc[areas["Is2D"], "Name"].tolist() == ["LockHaven"]
    pd.testing.assert_frame_equal(GeomStorage.get_2d_computation_points(geom_file, "LockHaven"), points)
    pd.testing.assert_frame_equal(_connections(geom_file), connections)
    pd.testing.assert_frame_equal(GeomBridge.get_bridges(geom_file), GeomBridge.get_bridges(backup))

    removed = _single_removed_run(plan_bytes, plan.read_bytes())
    assert removed.startswith(b"UNET D2 Name=193\r\n")
    assert b"UNET D2 Name=194\r\n" in removed and b"LockHaven" not in removed
    assert removed.count(b"\r\n") == 2 * 17
    assert plan.read_bytes().count(b"UNET D2 Name=") == 1

    deleted = geom_file.read_bytes()
    with pytest.raises(ValueError, match="absent"):
        GeomStorage.delete_2d_flow_areas(geom_file, ["193"])
    assert geom_file.read_bytes() == deleted


def test_delete_2d_flow_area_breaklines(bald_eagle_project, tmp_path):
    geom_file = _copy(bald_eagle_project, tmp_path, ("g06",))["g06"]
    GeomLateral.delete_lateral_structures(geom_file, RIVER, REACH, ["35300"])
    polygons = GeomStorage.get_storage_area_polygons(geom_file, exclude_2d=False).set_index("Name")
    area_193 = polygons.loc["193", "geometry"]
    x, y = area_193.representative_point().coords[0]
    inside = [(x, y), (x + 20.0, y)]
    assert all(area_193.contains(Point(p)) for p in inside)
    assert not any(polygons.loc[name, "geometry"].intersects(LineString(inside))
                   for name in ("194", "LockHaven"))
    GeomStorage.set_breaklines(geom_file, "193", [
        {"name": "Inside193", "coords": inside, "cell_size_near": None, "cell_size_far": None},
    ])
    with_breakline = geom_file.read_bytes()

    with pytest.raises(ValueError, match="Inside193.*delete_breaklines=True"):
        GeomStorage.delete_2d_flow_areas(geom_file, ["193"])
    assert geom_file.read_bytes() == with_breakline

    shared = tmp_path / "shared" / geom_file.name
    shared.parent.mkdir()
    shared.write_bytes(with_breakline)
    across = [polygons.loc[name, "geometry"].representative_point().coords[0]
              for name in ("193", "LockHaven")]
    GeomStorage.set_breaklines(shared, "193", [
        {"name": "Across", "coords": across, "cell_size_near": None, "cell_size_far": None},
    ])
    shared_bytes = shared.read_bytes()
    with pytest.raises(ValueError, match="Across.*remaining 2D flow area"):
        GeomStorage.delete_2d_flow_areas(shared, ["193"], delete_breaklines=True)
    assert shared.read_bytes() == shared_bytes

    GeomStorage.delete_2d_flow_areas(geom_file, ["193"], delete_breaklines=True)
    expected = _without(
        _without_areas(with_breakline, ["193"]),
        [b"BreakLine Name=Inside193"],
        lambda line: not line.startswith(b"BreakLine ") and not line[:1] in b" -.0123456789",
    )
    assert geom_file.read_bytes() == expected
    assert GeomStorage.get_breaklines(geom_file).empty
    assert "193" not in set(GeomStorage.get_storage_areas(geom_file, exclude_2d=False)["Name"])


def test_single_reach_lateral_2d_shape_from_g06(bald_eagle_project, tmp_path):
    """Derive one reach, eight bridges and one laterally coupled 2D area from g06.

    Every edit is a public API call on a staged copy, in the order the
    references require: boundary condition and initial conditions first, then
    laterals and the connection, then the areas and the dam.
    """
    pytest.importorskip("pyarrow", reason="stage_project inventories need pyarrow")
    from ras_commander import stage_project

    stage =stage_project(bald_eagle_project, tmp_path / "derived")
    root = Path(stage.destination_root)
    geom_file, plan, flow = (root / f"BaldEagleDamBrk.{ext}" for ext in ("g06", "p13", "u07"))
    original = geom_file.read_bytes()

    inventory = RasUnsteady.inspect_boundary_blocks(stage, unsteady_number="07")
    dam = inventory[(inventory["river_station"].astype(str).str.strip() == "81454")]
    assert len(dam) == 1
    row = dam.iloc[0]
    RasUnsteady.delete_boundary(
        stage, unsteady_number="07", boundary_id=str(row["boundary_id"]),
        expected_source_sha256=str(row["owner_sha256"]),
        expected_block_sha256=str(row["block_sha256"]),
        expected_bc_type=str(row["bc_type"]),
        expected_location_raw=str(row["boundary_location_raw"]),
        dry_run=False,
    )
    initial = RasUnsteady.get_initial_conditions(flow)
    keep = initial[(initial["type"] == "flow")]
    RasUnsteady.set_initial_conditions(flow, keep, auto_set_method=False)

    GeomLateral.delete_lateral_structures(
        geom_file, RIVER, REACH, ["104700", "102900", "80300", "74000", "35300", "5999", "2700"]
    )
    GeomLateral.delete_connection(geom_file, "LockhavenTo190")
    GeomStorage.delete_storage_areas(geom_file, ["190", "195", "255"])
    GeomStorage.delete_2d_flow_areas(geom_file, ["193", "194"])
    GeomInlineWeir.delete_inline_structures(geom_file, RIVER, REACH, ["81454"])

    sections = GeomCrossSection.get_cross_sections(geom_file)
    assert sections["Type"].value_counts().to_dict() == {1: 192, 3: 8, 6: 4}
    assert set(sections.loc[sections.Type == 6, "RS"]) == {"23100", "21200", "14800", "11950"}
    assert len(GeomBridge.get_bridges(geom_file)) == 8
    assert GeomInlineWeir.get_weirs(geom_file).empty
    assert GeomLateral.get_connections(geom_file).empty
    areas = GeomStorage.get_storage_areas(geom_file, exclude_2d=False)
    assert areas["Name"].tolist() == ["LockHaven"] and areas["Is2D"].tolist() == [True]
    pd.testing.assert_frame_equal(
        GeomStorage.get_2d_computation_points(geom_file, "LockHaven"),
        GeomStorage.get_2d_computation_points(bald_eagle_project / "BaldEagleDamBrk.g06", "LockHaven"),
    )
    # The levee breach on the kept lateral RS 21200 stays; the dam breach is gone.
    assert [line for line in plan.read_bytes().splitlines() if line.startswith(b"Breach Loc=")] == [
        b"Breach Loc=Bald Eagle Cr.  ,Lock Haven      ,21200   ,True,                "
    ]
    assert plan.read_bytes().count(b"UNET D2 Name=") == 1
    flow_text = flow.read_bytes()
    assert b"81454" not in flow_text and b"Initial Storage Elev=" not in flow_text
    # Every surviving geometry line is an original line, in the original order.
    kept = iter(original.splitlines(keepends=True))
    assert all(line in kept for line in geom_file.read_bytes().splitlines(keepends=True))


def test_delete_2d_flow_area_refuses_g10_references(bald_eagle_project, tmp_path):
    geom_file = _copy(bald_eagle_project, tmp_path, ("g10", "p17", "u09"))["g10"]
    original = geom_file.read_bytes()
    for names, message in (
        (["Upstream2D"], "Reach Upstream Storage Area"),
        (["LockHaven"], "not a 2D flow area"),
        (["193"], "not a 2D flow area"),
    ):
        with pytest.raises(ValueError, match=message):
            GeomStorage.delete_2d_flow_areas(geom_file, names)
    assert geom_file.read_bytes() == original


# --- Plan option sections, failed plan writes, descriptions, exact geometry writes ---

PLAN_FIXTURE = Path(__file__).parent / "fixtures" / "plan_output_intervals" / "UPGU1.p01"


def _ready_to_delete_193_194(files: dict) -> None:
    """Remove the g06 laterals and u07 initial storage records that name 193 and 194."""
    GeomLateral.delete_lateral_structures(files["g06"], RIVER, REACH, ["35300", "74000"])
    initial = RasUnsteady.get_initial_conditions(files["u07"])
    keep = initial[~((initial["type"] == "storage") & initial["area_name"].isin(["193", "194"]))]
    RasUnsteady.set_initial_conditions(files["u07"], keep, auto_set_method=False)


def _d2_sections(data: bytes):
    """Split plan bytes into (head, {area: section lines}, tail) at the UNET D2 Name sections."""
    lines = data.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith(b"UNET D2 Name=")]
    end = starts[-1] + 1
    while end < len(lines) and lines[end].startswith(b"UNET D2 "):
        end += 1
    bounds = starts + [end]
    sections = {
        lines[a].split(b"=", 1)[1].strip().decode(): lines[a:b] for a, b in zip(bounds, bounds[1:])
    }
    return lines[:starts[0]], sections, lines[end:]


def _new_backups(folder: Path, existing: set) -> dict:
    """Map each source file name to its backup created since ``existing`` was taken."""
    created = set(folder.glob("*.bak*")) - existing
    return {path.name.split(".bak")[0]: path for path in created}


def _fail_plan_writes(monkeypatch, module, failing_name: str, calls: list) -> None:
    real = module._replace_ras_bytes

    def replace(path, data):
        calls.append(Path(path).name)
        if Path(path).name == failing_name:
            raise OSError(f"simulated write failure on {failing_name}")
        real(path, data)

    monkeypatch.setattr(module, "_replace_ras_bytes", replace)


def test_plan_2d_section_spans_every_unet_d2_record():
    # The fixture's section mixes table keys with records the option table does
    # not model (turbulence, iterative solver) and ends at UNET D1D2 MaxIter.
    _, texts = GeomLateral._read_model_lines(PLAN_FIXTURE)
    (start,) = [i for i, text in enumerate(texts) if text.startswith("UNET D2 Name=")]
    name = texts[start].split("=", 1)[1]
    spans = GeomStorage._plan_2d_area_spans(texts, {name}, PLAN_FIXTURE)
    assert spans == [(start, start + 26, name)]
    section = texts[start:start + 26]
    assert "UNET D2 Turbulence Formulation=None" in section
    assert section[-1].startswith("UNET D2 Convergence Tolerance=")
    assert texts[start + 26].startswith("UNET D1D2 MaxIter=")


@pytest.mark.parametrize(
    "order", [("193", "LockHaven", "194"), ("LockHaven", "193", "194")],
    ids=["before_kept_area_and_last", "last_two"],
)
def test_delete_2d_flow_areas_removes_whole_plan_sections(bald_eagle_project, tmp_path, order):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_to_delete_193_194(files)
    head, sections, tail = _d2_sections(files["p13"].read_bytes())
    (fixture_section,) = _d2_sections(PLAN_FIXTURE.read_bytes())[1].values()
    body = [line.rstrip(b"\r\n") + b"\r\n" for line in fixture_section[1:]]
    assert any(line.startswith(b"UNET D2 Turbulence Formulation=") for line in body)
    assert any(line.startswith(b"UNET D2 ILUT Tolerance=") for line in body)
    for name in ("193", "194"):
        sections[name] = sections[name][:1] + body
    plan_bytes = b"".join(head + [line for name in order for line in sections[name]] + tail)
    files["p13"].write_bytes(plan_bytes)
    existing = set(tmp_path.glob("*.bak*"))

    GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])

    assert files["p13"].read_bytes() == b"".join(head + sections["LockHaven"] + tail)
    assert _new_backups(tmp_path, existing)[files["p13"].name].read_bytes() == plan_bytes


@pytest.mark.parametrize("extra, offset", [
    (b"UNET D2 Future Option=1\r\n", 5),  # unknown per-area key inside the section
    (b"Plan Note=1\r\n", 17),             # foreign record before the section ends
])
def test_delete_2d_flow_areas_refuses_unknown_plan_section_record(
    bald_eagle_project, tmp_path, extra, offset
):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_to_delete_193_194(files)
    lines = files["p13"].read_bytes().splitlines(keepends=True)
    index = lines.index(b"UNET D2 Name=194\r\n") + offset
    lines.insert(index, extra)
    files["p13"].write_bytes(b"".join(lines))
    before = {path: path.read_bytes() for path in files.values()}
    existing = set(tmp_path.glob("*.bak*"))

    with pytest.raises(ValueError, match=rf"BaldEagleDamBrk\.p13 line {index + 1}: unrecognized record"):
        GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])
    assert {path: path.read_bytes() for path in files.values()} == before
    assert not _new_backups(tmp_path, existing)


def test_delete_inline_structure_restores_files_when_second_plan_write_fails(
    bald_eagle_project, tmp_path, monkeypatch
):
    import ras_commander.geom._node_delete as node_delete

    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    files["u07"].unlink()
    second = tmp_path / "BaldEagleDamBrk.p14"
    shutil.copy2(files["p13"], second)
    model = [files["g06"], files["p13"], second]
    before = {path.name: path.read_bytes() for path in model}
    existing = set(tmp_path.glob("*.bak*"))
    calls = []
    _fail_plan_writes(monkeypatch, node_delete, second.name, calls)

    with pytest.raises(OSError, match="simulated write failure"):
        GeomInlineWeir.delete_inline_structures(files["g06"], RIVER, REACH, ["81454"])

    assert calls == [files["p13"].name, second.name, files["p13"].name]
    assert {path.name: path.read_bytes() for path in model} == before
    backups = _new_backups(tmp_path, existing)
    assert sorted(backups) == sorted(before)
    assert {name: path.read_bytes() for name, path in backups.items()} == before


def test_delete_2d_flow_areas_restores_files_when_second_plan_write_fails(
    bald_eagle_project, tmp_path, monkeypatch
):
    import ras_commander._ras_text as ras_text

    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_to_delete_193_194(files)
    second = tmp_path / "BaldEagleDamBrk.p14"
    shutil.copy2(files["p13"], second)
    model = [files["g06"], files["p13"], second, files["u07"]]
    before = {path.name: path.read_bytes() for path in model}
    existing = set(tmp_path.glob("*.bak*"))
    calls = []
    _fail_plan_writes(monkeypatch, ras_text, second.name, calls)

    with pytest.raises(OSError, match="simulated write failure"):
        GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])

    assert calls == [files["p13"].name, second.name, files["p13"].name]
    assert {path.name: path.read_bytes() for path in model} == before
    backups = _new_backups(tmp_path, existing)
    assert sorted(backups) == sorted([files["g06"].name, files["p13"].name, second.name])
    assert all(path.read_bytes() == before[name] for name, path in backups.items())


def _two_reach_geometry(g10: bytes, station: str):
    """Copy the g10 reach as a second reach and put a record-like description in one bridge.

    Returns the lines and the ``[start, end)`` ranges of the bridge block at
    ``station`` in each reach. The Lock Haven bridge gets a description whose
    text is a ``River Reach=`` record naming the copied reach.
    """
    terminators = tuple(t.encode() for t in GeomLateral.LATERAL_BLOCK_TERMINATORS)
    lines = g10.splitlines(keepends=True)
    (reach,) = [i for i, line in enumerate(lines) if line.startswith(b"River Reach=")]
    end = next(i for i in range(reach + 1, len(lines)) if lines[i].startswith(terminators))
    other = f"River Reach={RIVER:<16},{'Other Reach':<16}\r\n".encode()
    lines[end:end] = [other] + lines[reach + 1:end]

    def block(first: int):
        header = _node_header("3", station)
        start = next(i for i in range(first, len(lines)) if lines[i].startswith(header))
        stop = next(i for i in range(start + 1, len(lines))
                    if lines[i].startswith((NODE_PREFIX, *terminators)))
        return start, stop

    start, stop = block(reach)
    lines[start + 1:start + 1] = [b"BEGIN DESCRIPTION:\r\n", other, b"END DESCRIPTION:\r\n"]
    return lines, (start, stop + 3), block(end + 3)


def test_delete_bridges_ignores_record_text_in_descriptions(bald_eagle_project, tmp_path):
    g10 = _copy(bald_eagle_project, tmp_path, ("g10",))["g10"].read_bytes()
    lines, lock_haven, other = _two_reach_geometry(g10, "36737")
    constructed = b"".join(lines)
    assert lines[lock_haven[0] + 2].startswith(b"River Reach=")
    assert other[0] > lock_haven[1]

    for reach, (start, end) in ((REACH, lock_haven), ("Other Reach", other)):
        geom_file = tmp_path / reach.replace(" ", "_") / "BaldEagleDamBrk.g10"
        geom_file.parent.mkdir()
        geom_file.write_bytes(constructed)
        GeomBridge.delete_bridges(geom_file, RIVER, reach, ["36737"])
        assert geom_file.read_bytes() == b"".join(lines[:start] + lines[end:])

    # An unterminated description has no known extent: refuse before writing.
    unterminated = tmp_path / "unterminated" / "BaldEagleDamBrk.g10"
    unterminated.parent.mkdir()
    unterminated.write_bytes(b"".join(lines[:lock_haven[0] + 3] + lines[lock_haven[0] + 4:]))
    before = unterminated.read_bytes()
    with pytest.raises(ValueError, match=rf"line {lock_haven[0] + 2}: BEGIN DESCRIPTION has no END"):
        GeomBridge.delete_bridges(unterminated, RIVER, REACH, ["36737"])
    assert unterminated.read_bytes() == before
    assert not list(unterminated.parent.glob("*.bak*"))


def test_delete_2d_flow_areas_ignores_record_text_in_descriptions(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_to_delete_193_194(files)
    lines = files["g06"].read_bytes().splitlines(keepends=True)
    (begin,) = [i for i, line in enumerate(lines) if line.startswith(b"BEGIN DESCRIPTION")]
    record_text = b"Storage Area=193,0,0\r\n"
    lines.insert(begin + 1, record_text)
    with_description = b"".join(lines)
    files["g06"].write_bytes(with_description)

    GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])

    assert files["g06"].read_bytes() == _without_areas(with_description, ["193", "194"])
    assert record_text in files["g06"].read_bytes()


def test_delete_2d_flow_areas_ignores_record_text_in_file_description(bald_eagle_project, tmp_path):
    files = _copy(bald_eagle_project, tmp_path, ("g06", "p13", "u07"))
    _ready_to_delete_193_194(files)
    original = files["g06"].read_bytes()
    description = [b"BEGIN GEOM DESCRIPTION:\r\n", b"Storage Area=193,0,0\r\n", b"END GEOM DESCRIPTION:\r\n"]

    def with_description(data: bytes, block) -> bytes:
        lines = data.splitlines(keepends=True)
        assert lines[0].startswith(b"Geom Title=")
        return b"".join(lines[:1] + block + lines[1:])

    # Without its end marker the description has no known extent: refuse before writing.
    unterminated = with_description(original, description[:2])
    files["g06"].write_bytes(unterminated)
    with pytest.raises(ValueError, match="line 2: BEGIN GEOM DESCRIPTION has no END GEOM DESCRIPTION"):
        GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])
    assert files["g06"].read_bytes() == unterminated

    files["g06"].write_bytes(with_description(original, description))
    GeomStorage.delete_2d_flow_areas(files["g06"], ["193", "194"])
    expected = with_description(_without_areas(original, ["193", "194"]), description)
    assert files["g06"].read_bytes() == expected


def test_delete_rejects_a_geometry_write_that_differs(bald_eagle_project, tmp_path, monkeypatch):
    from ras_commander.geom.GeomParser import GeomParser

    geom_file = _copy(bald_eagle_project, tmp_path, ("g10",))["g10"]
    original = geom_file.read_bytes()
    real = GeomParser.safe_write_geometry

    def write_then_corrupt(path, lines, *args, **kwargs):
        backup = real(path, lines, *args, **kwargs)
        data = Path(path).read_bytes()
        Path(path).write_bytes(data.replace(b"Bridge Culvert-", b"Bridge Culvert+", 1))
        return backup

    monkeypatch.setattr(GeomParser, "safe_write_geometry", staticmethod(write_then_corrupt))
    with pytest.raises(IOError, match="differs from the expected content"):
        GeomBridge.delete_bridges(geom_file, RIVER, REACH, ["36737"])
    assert geom_file.read_bytes() == original
