"""Unit tests of the subdomain breakout helpers that need no HEC-RAS runtime."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pandas as pd
import pytest

pytest.importorskip("shapely")
from shapely.geometry import LineString, Polygon, box  # noqa: E402

from ras_commander.subdomain import _breakouts as bo  # noqa: E402


def test_perimeter_stretch_follows_shared_parent_edges():
    parent = box(0, 0, 100, 100)
    # Child in the parent's lower-left corner: its west and south sides lie on the parent perimeter.
    child = Polygon([(0, 0), (40, 0), (40, 30), (0, 30)])
    pieces = bo._perimeter_stretches(child, parent)
    assert len(pieces) == 1  # one contiguous stretch around the corner
    assert pieces[0].length == pytest.approx(70.0)


def test_perimeter_stretches_split_where_the_child_leaves_the_edge():
    parent = box(0, 0, 100, 100)
    # A U-shaped child along the south edge, notched up into the interior in the middle.
    child = Polygon([(10, 0), (30, 0), (30, 20), (60, 20), (60, 0), (90, 0), (90, 40), (10, 40)])
    pieces = sorted(bo._perimeter_stretches(child, parent), key=lambda g: g.length)
    assert [round(g.length, 6) for g in pieces] == [20.0, 30.0]


def test_interior_child_has_no_perimeter_stretch():
    assert bo._perimeter_stretches(box(20, 20, 40, 40), box(0, 0, 100, 100)) == []


def test_whole_parent_is_one_closed_stretch():
    parent = box(0, 0, 100, 100)
    pieces = bo._perimeter_stretches(parent, parent)
    assert len(pieces) == 1 and pieces[0].length == pytest.approx(400.0)


def test_result_hdf_pattern():
    assert bo._RESULT_HDF.search("Model.p01.hdf")
    assert bo._RESULT_HDF.search("Model.p12.tmp.hdf")
    assert not bo._RESULT_HDF.search("Model.g01.hdf")
    assert not bo._RESULT_HDF.search("Model.u01.hdf")
    assert not bo._RESULT_HDF.search("Model.p01")


def _fake_project(root: Path) -> SimpleNamespace:
    (root / "Input").mkdir(parents=True)
    (root / "Terrain").mkdir()
    (root / "Input" / "M.prj").write_text("Proj Title=M\n")
    (root / "Input" / "M.g01").write_text("Geom Title=g\n")
    (root / "Input" / "M.g01.hdf").write_bytes(b"geometry")
    (root / "Input" / "M.p01").write_text("Plan Title=p\n")
    (root / "Input" / "M.p01.hdf").write_bytes(b"results")
    (root / "Terrain" / "Terrain.hdf").write_bytes(b"terrain")
    rasmap_df = pd.DataFrame({"terrain_hdf_path": [[str(root / "Terrain" / "Terrain.hdf")]],
                              "projection_path": [None]})
    return SimpleNamespace(prj_file=str(root / "Input" / "M.prj"), rasmap_df=rasmap_df)


def test_working_copy_keeps_sibling_assets_and_skips_results(tmp_path):
    ras = _fake_project(tmp_path / "parent")
    prj, record = bo._stage_working_copy(ras, tmp_path / "work")
    assert prj == tmp_path / "work" / "Input" / "M.prj"
    assert (tmp_path / "work" / "Terrain" / "Terrain.hdf").read_bytes() == b"terrain"
    assert (tmp_path / "work" / "Input" / "M.g01.hdf").is_file()
    assert not (tmp_path / "work" / "Input" / "M.p01.hdf").exists()
    assert record["skipped_result_hdfs"] == [str(tmp_path / "parent" / "Input" / "M.p01.hdf")]
    assert (tmp_path / "parent" / "Input" / "M.p01.hdf").is_file()  # parent untouched


def test_working_copy_refuses_destination_inside_parent(tmp_path):
    ras = _fake_project(tmp_path / "parent")
    with pytest.raises(ValueError, match="outside the parent"):
        bo._stage_working_copy(ras, tmp_path / "parent" / "Input" / "work")


def test_blocking_labels_cover_uncuttable_shapes():
    assert set(bo.BLOCKING_LABELS) == {"HOLES", "MULTIPART", "STRUCTURE_ON_SPLIT_LINE"}
    assert "INTERIOR_SUBDOMAIN" not in bo.BLOCKING_LABELS  # a band between split lines can be cut


@pytest.mark.parametrize("text, expected", [
    ("Computation Interval=30SEC\nComputation Time Step Use Courant=        -1\n"
     "Computation Time Step Max Halving=1\n", "15SEC"),
    ("Computation Interval=1MIN\nComputation Time Step Use Courant=-1\n"
     "Computation Time Step Max Halving=2\n", "15SEC"),
    ("Computation Interval=2MIN\nComputation Time Step Use Courant= 0\n", "2MIN"),
    ("Computation Interval=10SEC\n", "10SEC"),
])
def test_parent_minimum_interval(tmp_path, text, expected):
    plan = tmp_path / "M.p01"
    plan.write_text("Plan Title=p\n" + text)
    assert bo.parent_minimum_interval(plan) == expected


def test_parent_minimum_interval_requires_an_interval(tmp_path):
    plan = tmp_path / "M.p01"
    plan.write_text("Plan Title=p\n")
    with pytest.raises(ValueError, match="Computation Interval"):
        bo.parent_minimum_interval(plan)


_GEOM = (
    "Geom Title=Test geom\n"
    "Program Version=6.60\n"
    "Storage Area=Perimeter 1     ,,\n"
    "Storage Area Surface Line= 4 \n"
    "        0       0       1000    0       1000    1000    0       1000\n"
    "Storage Area 2D Points= 4 \n"
    "        0       0       1000    0       1000    1000    0       1000\n"
    "Storage Area=Other Area      ,,\n"
    "Storage Area Surface Line= 4 \n"
    "        2000    0       3000    0       3000    1000    2000    1000\n"
    "Storage Area 2D Points= 4 \n"
    "        2000    0       3000    0       3000    1000    2000    1000\n"
    "LCMann Time=Dec/30/1899 00:00:00\n"
)


def test_remove_area_bc_lines_in_one_write(tmp_path):
    from ras_commander import GeomBcLines

    geom = tmp_path / "project.g01"
    geom.write_text(_GEOM, encoding="utf-8")
    lines = [{"name": f"BC_{i}", "storage_area": "Perimeter 1", "coordinates": [(0, i), (0, i + 10)]}
             for i in range(5)]
    lines.append({"name": "Keep", "storage_area": "Other Area", "coordinates": [(3000, 0), (3000, 10)]})
    GeomBcLines.add_bc_lines(geom, lines=lines)
    before = {p.name for p in tmp_path.iterdir()}
    removed = bo._remove_area_bc_lines(geom, "Perimeter 1")
    assert removed == [f"BC_{i}" for i in range(5)]
    remaining = GeomBcLines.get_bc_lines(geom)
    assert list(remaining["name"]) == ["Keep"]
    new_files = {p.name for p in tmp_path.iterdir()} - before
    assert len(new_files) <= 1  # one backup, not one per line
    assert bo._remove_area_bc_lines(geom, "Perimeter 1") == []


def _grid_child():
    """A 10x10 child of 100 ft cells in the parent's south-west corner (parent 0..5000)."""
    xs = [(x * 100.0, 0.0) for x in range(0, 11)]
    east = [(1000.0, y * 100.0) for y in range(1, 11)]
    north = [(x * 100.0, 1000.0) for x in range(9, -1, -1)]
    west = [(0.0, y * 100.0) for y in range(9, 0, -1)]
    return Polygon(xs + east + north + west)


def test_closed_edge_stretches_keep_two_cells_from_other_lines():
    from shapely.geometry import LineString

    parent = box(0, 0, 5000, 5000)
    child = _grid_child()  # south and west edges lie on the parent perimeter
    outlet = LineString([(1000, 400), (1000, 600)])  # two faces on the east (closed) edge
    pieces = bo._closed_edge_stretches(child, parent, [outlet], gap_cells=2)
    # East edge (10 faces) minus the 2-face outlet leaves runs of 4 (south) and 4 (north of outlet)
    # joined to the 10-face north edge: 4 + 10 = 14. Each run loses 2 faces at each end.
    lengths = sorted(round(g.length) for g in pieces)
    assert lengths == [1000]  # the south run of 4 keeps nothing; the north run of 14 keeps 10
    for g in pieces:
        assert g.distance(outlet) >= 200 - 1e-6
        assert g.distance(parent.exterior) >= 200 - 1e-6


def test_closed_edge_stretches_gap_is_configurable():
    from shapely.geometry import LineString

    parent = box(0, 0, 5000, 5000)
    child = _grid_child()
    outlet = LineString([(1000, 400), (1000, 600)])
    one = bo._closed_edge_stretches(child, parent, [outlet], gap_cells=1)
    assert sorted(round(g.length) for g in one) == [200, 1200]
    assert all(g.distance(outlet) >= 100 - 1e-6 for g in one)


def test_child_entirely_on_parent_perimeter_has_no_closed_edges():
    parent = box(0, 0, 1000, 1000)
    assert bo._closed_edge_stretches(_grid_child(), parent, [], gap_cells=2) == []


def test_closed_edge_default_slope():
    assert bo.CLOSED_EDGE_FRICTION_SLOPE == 0.00033


def _plan_hdf(path: Path, flow_file: str) -> Path:
    import h5py

    with h5py.File(path, "w") as f:
        f.create_group("Plan Data/Plan Information").attrs["Flow Filename"] = flow_file.encode()
    return path.resolve()


def _search(paths):
    return SimpleNamespace(events=("1pct", "0_2pct"), plan_hdf_paths=tuple(paths))


def test_plan_event_matches_the_plans_unsteady_file(tmp_path):
    pytest.importorskip("h5py")
    paths = [_plan_hdf(tmp_path / "a.hdf", "SLDR_004.u01"), _plan_hdf(tmp_path / "b.hdf", "SLDR_004.u02")]
    search = _search(paths)
    row = pd.Series({"HDF_Results_Path": float("nan"), "unsteady_number": "02"})
    assert bo._plan_event(search, row, "SLDR_004") == "0_2pct"
    row = pd.Series({"HDF_Results_Path": float("nan"), "unsteady_number": "01"})
    assert bo._plan_event(search, row, "SLDR_004") == "1pct"


def test_plan_event_prefers_the_plans_own_results(tmp_path):
    pytest.importorskip("h5py")
    paths = [_plan_hdf(tmp_path / "a.hdf", "SLDR_004.u01"), _plan_hdf(tmp_path / "b.hdf", "SLDR_004.u01")]
    row = pd.Series({"HDF_Results_Path": str(paths[1]), "unsteady_number": "01"})
    assert bo._plan_event(_search(paths), row, "SLDR_004") == "0_2pct"


def test_plan_event_is_none_without_a_unique_match(tmp_path):
    pytest.importorskip("h5py")
    paths = [_plan_hdf(tmp_path / "a.hdf", "SLDR_004.u01"), _plan_hdf(tmp_path / "b.hdf", "SLDR_004.u01")]
    row = pd.Series({"HDF_Results_Path": float("nan"), "unsteady_number": "01"})
    assert bo._plan_event(_search(paths), row, "SLDR_004") is None
    row = pd.Series({"HDF_Results_Path": float("nan"), "unsteady_number": "03"})
    assert bo._plan_event(_search(paths), row, "SLDR_004") is None


# --- outlet and inflow lines must get exactly the faces of their split line ---------------


def _outlet(xs=(5.0, 15.0, 25.0)):
    return {"name": "Out_ND_1", "role": bo.OUTLET, "bc_type": "Normal Depth", "friction_slope": 0.001,
            "coordinates": np.array([[0.0, 0.0], [30.0, 0.0]]),
            "face_midpoints": np.array([[x, 0.0] for x in xs])}


def _edge():
    return {"name": "Edge_ND_1", "role": bo.PERIMETER, "bc_type": "Normal Depth", "friction_slope": 0.01,
            "coordinates": np.array([[0.0, 50.0], [30.0, 50.0]])}


def _faces(*xs, y=0.0):
    return np.array([[float(x), y] for x in xs])


def test_split_line_pieces_carry_their_parent_faces():
    # Faces 0 and 1 are contiguous; face 2 stands apart and becomes its own piece.
    mesh = SimpleNamespace(points=np.array([[0, 1], [1, 2], [3, 4]]),
                           point_xy=np.array([[0, 0], [10, 0], [20, 5], [50, 0], [60, 0]], float))
    pieces = bo._split_line_pieces(mesh, [0, 1, 2])
    assert sorted(info["parent_face_ids"] for _, info in pieces) == [(0, 1), (2,)]
    for _, info in pieces:
        assert len(info["face_midpoints"]) == len(info["parent_face_ids"])


@pytest.mark.parametrize("got, expected", [
    (_faces(5, 15, 25), ""),
    (_faces(25, 5, 15.01), ""),  # order and round-off do not matter
    (_faces(5, 15, 25, 35, 45), "0 missing, 2 extra"),
    (_faces(5, 15), "1 missing, 0 extra"),
    (_faces(15, 25, 35), "1 missing, 1 extra"),  # right count, wrong faces
])
def test_outlet_needs_exactly_its_split_line_faces(got, expected):
    compiled = {"Out_ND_1": got, "Edge_ND_1": _faces(5, 15, y=50.0)}
    problem = bo._line_problem(_outlet(), compiled, set(), 2)
    assert problem.endswith(expected) and bool(problem) == bool(expected)


def test_other_lines_keep_the_at_least_one_not_all_rule():
    outlet, edge = _faces(5, 15, 25), _faces(5, y=50.0)
    assert bo._line_problem(_edge(), {"Out_ND_1": outlet, "Edge_ND_1": edge}, set(), 2) == ""
    assert bo._line_problem(_edge(), {"Out_ND_1": outlet}, set(), 2) == "no external faces"
    assert "every external face" in bo._line_problem(_edge(), {"Edge_ND_1": _faces(5, 15, y=50.0)}, set(), 2)
    assert "shares faces" in bo._line_problem(_edge(), {"Out_ND_1": outlet, "Edge_ND_1": edge}, {"Edge_ND_1"}, 2)


def _compiled_hdf(path: Path, lines) -> Path:
    """A plan HDF holding only what HEC-RAS records about BC lines and their external faces."""
    points, rows = [], []
    for line_id, (_, faces) in enumerate(lines):
        for x, y in faces:
            points += [(x - 5.0, y), (x + 5.0, y)]
            rows.append((line_id, len(rows), len(points) - 2, len(points) - 1, 0.0, 10.0))
    with h5py.File(path, "w") as f:
        g = f.create_group("Geometry/Boundary Condition Lines")
        g["Attributes"] = np.array([(n.encode(), b"Area", b"External") for n, _ in lines],
                                   dtype=[("Name", "S32"), ("SA-2D", "S16"), ("Type", "S16")])
        g["External Faces"] = np.array(rows, dtype=[
            ("BC Line ID", "<i4"), ("Face Index", "<i4"), ("FP Start Index", "<i4"),
            ("FP End Index", "<i4"), ("Station Start", "<f4"), ("Station End", "<f4")])
        f["Geometry/2D Flow Areas/Area/FacePoints Coordinate"] = np.array(points, float)
    return path


def _place(tmp_path, monkeypatch, outcomes):
    """Run the placement loop against prepared HEC-RAS outcomes, one per preprocess.

    An outcome is the outlet's face midpoints, or the message HEC-RAS stops with.
    """
    from ras_commander.RasPreprocess import RasPreprocess
    from ras_commander.geom.GeomBcLines import GeomBcLines
    from ras_commander.geom.GeomStorage import GeomStorage

    child = box(0.0, 0.0, 30.0, 50.0)
    monkeypatch.setattr(GeomStorage, "get_storage_area_polygons",
                        lambda *a, **k: pd.DataFrame({"Name": ["Area"], "geometry": [child]}))
    monkeypatch.setattr(GeomBcLines, "replace_bc_lines", lambda *a, **k: {})
    queue = list(outcomes)

    def preprocess(*args, **kwargs):
        outlet = queue.pop(0) if len(queue) > 1 else queue[0]
        messages = tmp_path / "Model.p02.hdf"
        messages.unlink(missing_ok=True)
        if isinstance(outlet, str):  # HEC-RAS leaves the earlier pass's faces in place
            with h5py.File(messages, "w") as f:
                f["Results/Summary/Compute Messages (text)"] = np.array([outlet.encode()])
            return SimpleNamespace(success=False, error="incomplete")
        _compiled_hdf(tmp_path / "Model.p02.tmp.hdf",
                      [("Out_ND_1", outlet), ("Edge_ND_1", _faces(5, 15, y=50.0))])
        return SimpleNamespace(success=True, error=None)

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", preprocess)
    clone = SimpleNamespace(plan_path=tmp_path / "Model.p02", plan_number="02",
                            geometry_path=tmp_path / "Model.g02", unsteady_path=tmp_path / "Model.u02")
    breakout = SimpleNamespace(bc_lines=(_outlet(), _edge()))
    return bo._place_bc_lines(breakout, clone, "Area", None, max_wait=1)


def test_outlet_with_extra_faces_moves_to_its_next_placement(tmp_path, monkeypatch):
    # Salt Draw 3081: five faces for a three-face split line, then exactly three.
    result = _place(tmp_path, monkeypatch, [_faces(5, 15, 25, 35, 45), _faces(5, 15, 25)])
    assert result["passed"]
    first, second = result["attempts"]
    assert first["failing"] == ["Out_ND_1"]
    assert first["external_faces"] == {"Out_ND_1": 5, "Edge_ND_1": 2}
    assert "2 extra" in first["problems"]["Out_ND_1"]
    assert second["placements"] == {"Out_ND_1": "offset 1 ft, ends trimmed 10 ft", "Edge_ND_1": "on perimeter"}


def test_placement_fails_when_no_variant_gives_the_split_line_faces(tmp_path, monkeypatch):
    result = _place(tmp_path, monkeypatch, [_faces(5, 15, 25, 35)])
    assert not result["passed"]
    assert len(result["attempts"]) == len(bo._PLACEMENTS)


def test_only_the_line_hecras_names_moves_and_old_faces_are_not_read(tmp_path, monkeypatch):
    stopped = ("BC Line 'Edge_ND_1' intersects the perimeter of 2D Flow Area 'Area'. "
               "Geometry Writer Failed\r\nError Processing Geometry")
    # The file already holds faces of an earlier pass that would satisfy both lines.
    _compiled_hdf(tmp_path / "Model.p02.tmp.hdf",
                  [("Out_ND_1", _faces(5, 15, 25)), ("Edge_ND_1", _faces(5, 15, y=50.0))])
    result = _place(tmp_path, monkeypatch, [stopped, _faces(5, 15, 25)])
    assert result["passed"]
    first, second = result["attempts"]
    assert first["external_faces"] == {} and first["failing"] == ["Edge_ND_1"]
    assert second["placements"] == {"Out_ND_1": "on perimeter",
                                    "Edge_ND_1": "offset 1 ft, ends trimmed 10 ft"}


def test_every_line_moves_when_hecras_names_none(tmp_path, monkeypatch):
    result = _place(tmp_path, monkeypatch, ["Error Processing Geometry", _faces(5, 15, 25)])
    assert result["attempts"][0]["failing"] == ["Out_ND_1", "Edge_ND_1"]


def test_trimmed_perimeter_placement_follows_a_bend_inside_a_face():
    # The bottom edge bows outward to (50, -8) between the face ends (0, 0) and (100, 0).
    child = Polygon([(0, 0), (50, -8), (100, 0), (100, 100), (0, 100)])
    variants = dict(bo._placement_variants([(0, 0), (100, 0)], child, child.exterior))
    assert list(variants) == list(bo._PLACEMENTS)
    straight = LineString(variants["offset 1 ft, ends trimmed 10 ft"])
    bent = LineString(variants["along perimeter, ends trimmed 10 ft"])
    assert straight.intersects(child)
    assert not bent.intersects(child)
    assert 75 < bent.length < 85  # stays inside the end faces


def test_perimeter_placement_keeps_the_long_way_round():
    # A line along three sides of a square covers more than half of the ring.
    child = box(0.0, 0.0, 100.0, 100.0)
    line = [(0, 0), (100, 0), (100, 100), (0, 100)]
    placed = LineString(dict(bo._placement_variants(line, child, child.exterior))[
        "along perimeter, ends trimmed 10 ft"])
    assert placed.length == pytest.approx(280, abs=10)


def test_each_compiled_face_matches_only_one_split_face():
    outlet = {**_outlet(), "face_midpoints": np.array([[0.0, 0.0]])}
    close_pair = {"Out_ND_1": np.array([[0.0, 0.0], [0.4, 0.0]])}
    assert bo._line_problem(outlet, close_pair, set(), 2) == "split line has 1 faces: 0 missing, 1 extra"
    outlet["face_midpoints"] = np.array([[0.0, 0.0], [0.4, 0.0]])
    assert bo._line_problem(outlet, {"Out_ND_1": np.array([[0.0, 0.0]])}, set(), 2) \
        == "split line has 2 faces: 1 missing, 0 extra"
    # 0.4 is nearest to both 0.0 and 0.8, but a full pairing exists.
    outlet["face_midpoints"] = np.array([[0.4, 0.0], [0.0, 0.0]])
    assert bo._line_problem(outlet, {"Out_ND_1": np.array([[0.4, 0.0], [0.8, 0.0]])}, set(), 2) == ""


@pytest.mark.parametrize("max_workers, expected", [(1, ["plan 08", "plan 09"]), (2, ["parallel 08 09"])])
def test_compute_subdomains_uses_worker_folders_only_for_parallel_runs(monkeypatch, max_workers, expected):
    from ras_commander.RasCmdr import RasCmdr
    from ras_commander.subdomain._breakouts import compute_subdomains

    calls = []
    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(
        lambda plan, **kwargs: calls.append(f"plan {plan}") or plan == "08"))
    monkeypatch.setattr(RasCmdr, "compute_parallel", staticmethod(
        lambda plan_number, **kwargs: calls.append("parallel " + " ".join(plan_number))
        or SimpleNamespace(execution_results={"08": True, "09": False})))
    plans = pd.DataFrame({"plan_number": ["08", "09"], "HDF_Results_Path": ["a.hdf", None]})
    breakout_set = SimpleNamespace(
        ras_object=SimpleNamespace(plan_df=plans, get_plan_entries=lambda: plans),
        children=pd.DataFrame({"subdomain_id": ["1", "2"], "plan_number": ["08", "09"], "tier": [1, 1]}),
        plan=SimpleNamespace(mesh_name="area", breakouts=[
            SimpleNamespace(subdomain_id=s, bc_lines=()) for s in ("1", "2")]),
    )

    runs = compute_subdomains(breakout_set, max_workers=max_workers)

    assert calls == expected
    assert runs["success"].tolist() == [True, False]
