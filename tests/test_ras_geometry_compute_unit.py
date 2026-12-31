"""Unit tests for RasGeometryCompute guard logic (no HEC-RAS required).

These verify the fail-closed safety behavior surfaced by the Codex review:
the overwrite/backup guard must never run a destructive compute when it cannot
confirm existing state or produce a backup, validation must fail closed, and the
Windows guard and deprecated alias must behave as documented. They monkeypatch
the platform and the pythonnet-touching internals so they run anywhere.
"""

import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

pytest.importorskip("geopandas")
pytest.importorskip("h5py")

from ras_commander import (  # noqa: E402 -- optional dependency guards above
    RasGeometryCompute,
    RasProcess,
)
from ras_commander.schemas import DATAFRAME_SCHEMAS, SCHEMA_VERSION  # noqa: E402


@pytest.fixture
def geom_file(tmp_path):
    p = tmp_path / "model.g01.hdf"
    p.write_bytes(b"\x89HDF\r\n\x1a\n")  # dummy; existence is all that's checked
    return p


@pytest.fixture
def on_windows(monkeypatch):
    """Make _require_windows pass regardless of the host OS."""
    monkeypatch.setattr("platform.system", lambda: "Windows")


def _forbid_compute(monkeypatch):
    """Make reaching the pythonnet layer a hard failure."""
    def _boom(*a, **k):
        raise AssertionError("destructive compute must not run")
    monkeypatch.setattr(RasGeometryCompute, "_ensure_clr", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_load_geometry", staticmethod(_boom))


def test_windows_guard_raises(monkeypatch, geom_file):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    with pytest.raises(RuntimeError, match="Windows"):
        RasGeometryCompute.generate_edge_lines(geom_file, overwrite=True)


def test_skip_when_present_no_compute(monkeypatch, on_windows, geom_file):
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(lambda p, g: True))
    _forbid_compute(monkeypatch)
    r = RasGeometryCompute.generate_flow_paths(geom_file)  # overwrite=False
    assert r.success and r.skipped


def test_fail_closed_on_inspect_error(monkeypatch, on_windows, geom_file):
    def _raise(p, g):
        raise OSError("HDF locked")
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(_raise))
    _forbid_compute(monkeypatch)
    r = RasGeometryCompute.generate_flow_paths(geom_file, overwrite=True)
    assert not r.success and "inspect" in (r.error or "").lower()


def test_fail_closed_backup_returns_none(monkeypatch, on_windows, geom_file):
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(lambda p, g: True))
    monkeypatch.setattr(RasGeometryCompute, "_backup_layer", staticmethod(lambda p, t, r: None))
    _forbid_compute(monkeypatch)
    r = RasGeometryCompute.generate_flow_paths(geom_file, overwrite=True, backup=True)
    assert not r.success and "backup" in (r.error or "").lower()


def test_fail_closed_backup_raises(monkeypatch, on_windows, geom_file):
    def _raise_backup(p, t, r):
        raise IOError("disk full")
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(lambda p, g: True))
    monkeypatch.setattr(RasGeometryCompute, "_backup_layer", staticmethod(_raise_backup))
    _forbid_compute(monkeypatch)
    r = RasGeometryCompute.generate_flow_paths(geom_file, overwrite=True, backup=True)
    assert not r.success and "backup failed" in (r.error or "").lower()


def test_backup_false_allows_overwrite_without_backup(monkeypatch, on_windows, geom_file):
    """With backup=False the caller has explicitly opted out; compute proceeds."""
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(lambda p, g: True))
    reached = {"compute": False}
    monkeypatch.setattr(RasGeometryCompute, "_ensure_clr", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_resolve_rasmap", staticmethod(lambda *a, **k: None))

    class _FakeGeom:
        class FlowPathLines:
            @staticmethod
            def ComputeFlowPathLines():
                reached["compute"] = True
                return True
    monkeypatch.setattr(RasGeometryCompute, "_load_geometry", staticmethod(lambda *a, **k: _FakeGeom()))
    r = RasGeometryCompute.generate_flow_paths(geom_file, overwrite=True, backup=False)
    assert reached["compute"] is True
    assert r.backup_path is None


def test_compute_geometry_no_skip_when_interp_absent(monkeypatch, on_windows, geom_file):
    """overwrite=False must still run when edge lines exist but interp surface does not."""
    state = {"computed": False}

    def fake_layer_exists(p, group):
        if "River Edge Lines" in group:
            return True
        if "Interpolation Surface" in group:
            return state["computed"]   # absent before compute, present after
        return False  # flow paths

    class _FakeGeom:
        def CompleteForComputations(self, force, prog):
            state["computed"] = True
            return True

    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(fake_layer_exists))
    monkeypatch.setattr(RasGeometryCompute, "_ensure_clr", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_resolve_rasmap", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_load_geometry", staticmethod(lambda *a, **k: _FakeGeom()))

    cr = RasGeometryCompute.compute_geometry(geom_file)  # overwrite=False
    assert state["computed"] is True, "must not skip when interpolation surface is absent"
    assert cr.success and cr.edge_lines_written and cr.interpolation_surface_written


def test_validate_fail_closed(monkeypatch, on_windows, geom_file):
    monkeypatch.setattr(RasGeometryCompute, "_ensure_clr", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_resolve_rasmap", staticmethod(lambda *a, **k: None))

    class _FakeGeom:
        def ValidateGeometry(self, flag):
            raise RuntimeError("validator crashed")
    monkeypatch.setattr(RasGeometryCompute, "_load_geometry", staticmethod(lambda *a, **k: _FakeGeom()))

    report = RasGeometryCompute.validate_geometry(geom_file)
    assert not report.empty
    assert (report["severity"] == "ERROR").any()
    assert RasGeometryCompute.is_valid_geometry(geom_file) is False


def test_parse_feature_name():
    assert RasGeometryCompute._parse_feature_name("White, Muncie (1980.776)") == \
        ("White", "Muncie", "1980.776")
    assert RasGeometryCompute._parse_feature_name("0, 0") == (None, None, None)
    assert RasGeometryCompute._parse_feature_name("") == (None, None, None)


def test_complete_geometry_alias_signature_preserved():
    assert (inspect.signature(RasProcess.complete_geometry)
            == inspect.signature(RasProcess.compute_geometry))


def test_rasprocess_compute_geometry_prefers_project_executable(monkeypatch, tmp_path):
    geom = tmp_path / "model.g01.hdf"
    geom.write_bytes(b"not a real hdf")
    ras_dir = tmp_path / "HEC-RAS"
    ras_dir.mkdir()
    ras_exe = ras_dir / "Ras.exe"
    rasprocess_exe = ras_dir / "RasProcess.exe"
    ras_exe.touch()
    rasprocess_exe.touch()
    project = SimpleNamespace(
        ras_exe_path=ras_exe, initialized=False, project_folder=None
    )
    captured = {}

    def fake_run(executable, args, **kwargs):
        captured["executable"] = Path(executable)
        captured["args"] = args
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        RasProcess,
        "find_rasprocess",
        staticmethod(lambda version=None: (_ for _ in ()).throw(
            AssertionError("version discovery should not run")
        )),
    )
    monkeypatch.setattr(RasProcess, "_run_rasprocess", staticmethod(fake_run))

    result = RasProcess.compute_geometry(geom, ras_object=project)

    assert captured["executable"] == rasprocess_exe
    assert captured["args"][0] == "CompleteGeometry"
    assert result["return_code"] == 0


def test_rasprocess_compute_geometry_rejects_stderr_error(monkeypatch, tmp_path):
    import h5py

    geom = tmp_path / "model.g01.hdf"
    with h5py.File(geom, "w") as hdf:
        hdf.create_group("Geometry/River Edge Lines")
    rasprocess_exe = tmp_path / "RasProcess.exe"
    rasprocess_exe.touch()

    monkeypatch.setattr(
        RasProcess, "find_rasprocess", staticmethod(lambda version=None: rasprocess_exe)
    )
    monkeypatch.setattr(
        RasProcess,
        "_run_rasprocess",
        staticmethod(lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="", stderr="Error: invalid argument"
        )),
    )

    result = RasProcess.compute_geometry(geom, ras_version="7.0")

    assert result["edge_lines_written"] is True
    assert result["return_code"] == 0
    assert result["success"] is False


def _write_complete_2d_geometry(path, include_face_values=True):
    import h5py

    with h5py.File(path, "w") as hdf:
        collection = hdf.create_group("Geometry/2D Flow Areas")
        collection.create_dataset("Attributes", data=[1])
        area = collection.create_group("Area")
        area.create_dataset(
            "Cells Center Coordinate",
            data=[[0.0, 0.0], [1.0, 1.0]],
        )
        area.create_dataset("Faces FacePoint Indexes", data=[[0, 1]])
        area.create_dataset("Cells Volume Elevation Info", data=[[0, 1], [1, 1]])
        area.create_dataset(
            "Cells Volume Elevation Values",
            data=[[0.0, 0.0], [1.0, 1.0]],
        )
        area.create_dataset("Faces Area Elevation Info", data=[[0, 1]])
        if include_face_values:
            area.create_dataset(
                "Faces Area Elevation Values",
                data=[[0.0, 1.0, 1.0, 0.04]],
            )
    return path


def test_geometry_completion_semantics_accepts_complete_2d_tables(tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")

    evidence = RasProcess._geometry_completion_semantics(geom)

    assert evidence["success"] is True
    assert evidence["has_2d_geometry"] is True
    assert evidence["has_1d_geometry"] is False
    assert evidence["two_d_flow_areas"]["Area"]["ready"] is True


def test_geometry_completion_semantics_rejects_incomplete_2d_tables(tmp_path):
    geom = _write_complete_2d_geometry(
        tmp_path / "model.g01.hdf",
        include_face_values=False,
    )

    evidence = RasProcess._geometry_completion_semantics(geom)

    assert evidence["success"] is False
    assert evidence["two_d_flow_areas"]["Area"]["ready"] is False


def test_compute_geometry_accepts_supervised_wine_semantic_completion(
    monkeypatch,
    tmp_path,
):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    rasprocess_exe = tmp_path / "RasProcess.exe"
    rasprocess_exe.touch()
    cleanup = {
        "root_pid": 42,
        "observed_pids": [42],
        "terminated_pids": [42],
        "killed_pids": [],
        "survivor_pids": [],
    }

    monkeypatch.setattr(
        RasProcess,
        "find_rasprocess",
        staticmethod(lambda version=None: rasprocess_exe),
    )
    rasprocess_module = __import__(
        "ras_commander.RasProcess",
        fromlist=["_is_wine_helper_runtime"],
    )
    monkeypatch.setattr(
        rasprocess_module,
        "_is_wine_helper_runtime",
        lambda: True,
    )
    monkeypatch.setattr(
        RasProcess,
        "_run_complete_geometry_supervised",
        staticmethod(
            lambda *args, **kwargs: (
                SimpleNamespace(returncode=15, stdout="", stderr=""),
                "semantic_hdf_stable",
                cleanup,
            )
        ),
    )

    result = RasProcess.compute_geometry(geom, ras_version="6.6")

    assert result["success"] is True
    assert result["completion_mode"] == "semantic_hdf_stable"
    assert result["semantic_validation"]["success"] is True
    assert result["owned_process_cleanup"] == cleanup


def _diff_frames(left, channel, right):
    import geopandas as gpd
    from shapely.geometry import LineString
    line = LineString([(0, 0), (1, 0)])
    stored = gpd.GeoDataFrame({
        "River": ["R", "R", "R", "R"], "Reach": ["A", "A", "A", "A"],
        "RS": ["4", "3", "2", "1"],
        "Len Left": [100.0, 200.0, 300.0, 400.0],
        "Len Channel": [100.0, 200.0, 300.0, 400.0],
        "Len Right": [100.0, 200.0, 300.0, 400.0],
        "geometry": [line] * 4,
    })
    recomputed = gpd.GeoDataFrame({
        "River": ["R", "R", "R", "R"], "Reach": ["A", "A", "A", "A"],
        "RS": ["4", "3", "2", "1"],
        "Len Left": left, "Len Channel": channel, "Len Right": right,
        "geometry": [line] * 4,
    })
    return stored, recomputed


def test_reach_length_diff():
    nan = float("nan")
    # RS4: <tol; RS3: +10; RS2: partial NaN (invalid); RS1: all-NaN reach end
    stored, recomputed = _diff_frames(
        left=[100.2, 210.0, nan, nan],
        channel=[100.0, 200.0, 300.0, nan],
        right=[100.0, 200.0, 300.0, nan],
    )
    d = RasGeometryCompute._reach_length_diff(stored, recomputed, tolerance=0.5).set_index("RS")
    assert bool(d.loc["4", "changed"]) is False            # 0.2 < 0.5 tolerance
    assert bool(d.loc["3", "changed"]) is True and abs(d.loc["3", "delta_left"] - 10.0) < 1e-6
    assert bool(d.loc["2", "invalid_recompute"]) is True   # only left NaN -> anomaly
    assert bool(d.loc["2", "changed"]) is True             # invalid recompute is flagged
    assert bool(d.loc["2", "reach_end"]) is False
    assert bool(d.loc["1", "reach_end"]) is True           # all recomputed NaN
    assert bool(d.loc["1", "invalid_recompute"]) is False
    assert bool(d.loc["1", "changed"]) is False


def test_reach_length_diff_row_count_mismatch_raises():
    stored, recomputed = _diff_frames([1, 2, 3, 4], [1, 2, 3, 4], [1, 2, 3, 4])
    with pytest.raises(ValueError, match="counts differ"):
        RasGeometryCompute._reach_length_diff(stored, recomputed.iloc[:3], tolerance=0.5)


def test_reach_length_diff_identity_mismatch_raises():
    stored, recomputed = _diff_frames([1, 2, 3, 4], [1, 2, 3, 4], [1, 2, 3, 4])
    recomputed = recomputed.copy()
    recomputed.loc[0, "RS"] = "99"  # reorder/relabel -> identity mismatch
    with pytest.raises(ValueError, match="identity/order"):
        RasGeometryCompute._reach_length_diff(stored, recomputed, tolerance=0.5)


def test_audit_reach_lengths_rejects_bad_flow_paths_mode(geom_file):
    with pytest.raises(ValueError, match="flow_paths"):
        RasGeometryCompute.audit_reach_lengths(geom_file, flow_paths="bogus")


def test_audit_reach_lengths_rejects_negative_tolerance(geom_file):
    with pytest.raises(ValueError, match="tolerance"):
        RasGeometryCompute.audit_reach_lengths(geom_file, tolerance=-1.0)


def test_audit_reach_lengths_computes_and_saves_inside_reload_suppressor(
    monkeypatch, on_windows, tmp_path
):
    """The recompute and Save() must hold RASMapper's reload suppressor (#361)."""
    import types
    from contextlib import contextmanager

    import pandas as pd

    from ras_commander.hdf.HdfXsec import HdfXsec

    project = tmp_path / "proj"
    project.mkdir()
    (project / "model.prj").write_text("Proj Title=model\n")
    geom_hdf = project / "model.g01.hdf"
    geom_hdf.write_bytes(b"\x89HDF\r\n\x1a\n")

    events = []

    @contextmanager
    def fake_suppress(geom):
        events.append("suppress")
        yield
        events.append("release")

    class _NetList(list):
        def __class_getitem__(cls, item):
            return cls

        def Add(self, value):
            self.append(value)

    fake_system = types.ModuleType("System")
    fake_system.Int32 = int
    fake_generic = types.ModuleType("System.Collections.Generic")
    fake_generic.List = _NetList
    monkeypatch.setitem(sys.modules, "System", fake_system)
    monkeypatch.setitem(sys.modules, "System.Collections.Generic", fake_generic)

    class _FakeGeom:
        class FlowPathLines:
            @staticmethod
            def ComputeFlowPathLines():
                events.append("flow_paths")

        class XS:
            @staticmethod
            def FeatureCount():
                return 2

        def ComputeReachLengthsForXSs(self, xsids, river_map):
            events.append("reach_lengths")

        def Save(self):
            events.append("save")

    xs = pd.DataFrame(
        {"Len Left": [100.0, float("nan")], "Len Channel": [90.0, float("nan")],
         "Len Right": [80.0, float("nan")]}
    )
    monkeypatch.setattr(
        "ras_commander.dotnet.geometry_save.suppress_feature_table_reloads", fake_suppress
    )
    monkeypatch.setattr(HdfXsec, "get_cross_sections", staticmethod(lambda *a, **k: xs.copy()))
    monkeypatch.setattr(RasGeometryCompute, "_ensure_clr", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_resolve_rasmap", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(RasGeometryCompute, "_layer_exists", staticmethod(lambda *a, **k: False))
    monkeypatch.setattr(RasGeometryCompute, "_load_geometry", staticmethod(lambda *a, **k: _FakeGeom()))
    monkeypatch.setattr(
        RasGeometryCompute,
        "_reach_length_diff",
        staticmethod(lambda s, r, t: pd.DataFrame({"changed": [False], "invalid_recompute": [False]})),
    )

    RasGeometryCompute.audit_reach_lengths(geom_hdf)

    assert events == ["suppress", "flow_paths", "reach_lengths", "save", "release"]


def test_flow_path_policy_regenerate_when_overbanks_match():
    nan = float("nan")
    stored, recomputed = _diff_frames(
        left=[100.5, 199.0, 301.5, nan],
        channel=[100.0, 200.0, 300.0, nan],
        right=[99.5, 201.0, 298.5, nan],
    )
    audit = RasGeometryCompute._reach_length_diff(
        stored, recomputed, tolerance=0.0
    )
    metrics = RasGeometryCompute._augment_reach_length_metrics(audit, 0.01)
    summary = RasGeometryCompute._summarize_flow_path_policy(
        metrics,
        tolerance_fraction=0.01,
        source_flow_path_counts={("R", "A"): 0},
    )

    assert summary.iloc[0]["recommended_policy"] == "regenerate_and_recompute"
    assert summary.iloc[0]["overbank_match_fraction"] == 1.0
    assert summary.iloc[0]["reason_codes"] == ()
    assert list(metrics.columns) == [
        item["name"] for item in DATAFRAME_SCHEMAS["flow_path_policy_xs_metrics"]["columns"]
    ]
    assert list(summary.columns) == [
        item["name"]
        for item in DATAFRAME_SCHEMAS["flow_path_policy_reach_metrics"]["columns"]
    ]


def test_flow_path_policy_preserves_when_regeneration_does_not_match():
    nan = float("nan")
    stored, recomputed = _diff_frames(
        left=[102.0, 200.0, 300.0, nan],
        channel=[100.0, 200.0, 300.0, nan],
        right=[100.0, 200.0, 300.0, nan],
    )
    audit = RasGeometryCompute._reach_length_diff(
        stored, recomputed, tolerance=0.0
    )
    metrics = RasGeometryCompute._augment_reach_length_metrics(audit, 0.01)
    summary = RasGeometryCompute._summarize_flow_path_policy(
        metrics,
        tolerance_fraction=0.01,
        source_flow_path_counts={("R", "A"): 2},
    )

    assert (
        summary.iloc[0]["recommended_policy"]
        == "preserve_and_recompute_only_at_join_boundary"
    )
    assert "REGENERATED_OVERBANK_LENGTH_MISMATCH" in summary.iloc[0][
        "reason_codes"
    ]


def test_flow_path_policy_preserves_distinct_overbanks_without_source_paths():
    nan = float("nan")
    stored, recomputed = _diff_frames(
        left=[100.0, 200.0, 300.0, nan],
        channel=[100.0, 200.0, 300.0, nan],
        right=[100.0, 200.0, 300.0, nan],
    )
    stored.loc[0, "Len Left"] = 110.0
    recomputed.loc[0, "Len Left"] = 110.0
    audit = RasGeometryCompute._reach_length_diff(
        stored, recomputed, tolerance=0.0
    )
    metrics = RasGeometryCompute._augment_reach_length_metrics(audit, 0.01)
    summary = RasGeometryCompute._summarize_flow_path_policy(
        metrics,
        tolerance_fraction=0.01,
        source_flow_path_counts={("R", "A"): 0},
    )

    assert (
        summary.iloc[0]["recommended_policy"]
        == "preserve_and_recompute_only_at_join_boundary"
    )
    assert (
        "MISSING_SOURCE_FLOW_PATHS_WITH_DISTINCT_OVERBANK_LENGTHS"
        in summary.iloc[0]["reason_codes"]
    )


def test_main_channel_relative_error_is_informative():
    nan = float("nan")
    stored, recomputed = _diff_frames(
        left=[100.0, 200.0, 300.0, nan],
        channel=[102.0, 200.0, 300.0, nan],
        right=[100.0, 200.0, 300.0, nan],
    )
    audit = RasGeometryCompute._reach_length_diff(
        stored, recomputed, tolerance=0.0
    )
    metrics = RasGeometryCompute._augment_reach_length_metrics(audit, 0.01)

    first = metrics.set_index("RS").loc["4"]
    assert first["relative_error_channel"] == pytest.approx(0.02)
    assert bool(first["main_channel_flagged"])
    assert bool(first["overbank_lengths_within_tolerance"])


def test_measure_main_channel_lengths_uses_river_polyline_distance():
    import geopandas as gpd
    from shapely.geometry import LineString

    xs = gpd.GeoDataFrame(
        {
            "River": ["R", "R", "R"],
            "Reach": ["A", "A", "A"],
            "RS": ["30", "20", "10"],
            "Length_Channel": [2.0, 2.2, 0.0],
            "geometry": [
                LineString([(0, 4), (10, 4)]),
                LineString([(0, 2), (10, 2)]),
                LineString([(0, 0), (10, 0)]),
            ],
        },
        geometry="geometry",
        crs="EPSG:2277",
    )
    centerlines = gpd.GeoDataFrame(
        {
            "River": ["R"],
            "Reach": ["A"],
            "geometry": [LineString([(5, 5), (5, -1)])],
        },
        geometry="geometry",
        crs=xs.crs,
    )

    result = RasGeometryCompute._measure_main_channel_lengths(
        xs, centerlines, tolerance_fraction=0.01
    )
    indexed = result.set_index("RS")

    assert indexed.loc["30", "len_channel_recomputed"] == pytest.approx(2.0)
    assert bool(indexed.loc["30", "main_channel_flagged"]) is False
    assert indexed.loc["20", "relative_error_channel"] == pytest.approx(0.2 / 2.2)
    assert bool(indexed.loc["20", "main_channel_flagged"]) is True
    assert bool(indexed.loc["10", "reach_end"]) is True
    assert bool(indexed.loc["10", "main_channel_flagged"]) is False
    assert list(result.columns) == [
        item["name"]
        for item in DATAFRAME_SCHEMAS["main_channel_length_audit"]["columns"]
    ]


def test_clip_join_flow_path_segments_returns_review_geometry():
    import geopandas as gpd
    from shapely.geometry import LineString

    cross_sections = gpd.GeoDataFrame(
        {
            "River": ["River", "River"],
            "Reach": ["Main", "Main"],
            "RS": ["100", "90"],
            "geometry": [
                LineString([(0, 8), (10, 8)]),
                LineString([(0, 6), (10, 6)]),
            ],
        },
        geometry="geometry",
        crs="EPSG:2277",
    )
    centerlines = gpd.GeoDataFrame(
        {
            "River Name": ["River"],
            "Reach Name": ["Main"],
            "geometry": [LineString([(5, 10), (5, 0)])],
        },
        geometry="geometry",
        crs=cross_sections.crs,
    )
    flow_paths = gpd.GeoDataFrame(
        {
            "flow_path_id": [0, 1],
            "geometry": [
                LineString([(2, 10), (2, 0)]),
                LineString([(8, 10), (8, 0)]),
            ],
        },
        geometry="geometry",
        crs=cross_sections.crs,
    )

    segments = RasGeometryCompute._clip_join_flow_path_segments(
        flow_paths,
        cross_sections,
        centerlines,
        ("River", "Main", "100"),
        ("River", "Main", "90"),
    )

    assert list(segments["side"]) == ["left", "right"]
    assert list(segments["length"]) == pytest.approx([2.0, 2.0])
    assert bool(segments.geometry.is_valid.all())
    assert list(segments.columns) == [
        item["name"] for item in DATAFRAME_SCHEMAS["flow_path_join_segments"]["columns"]
    ]


def test_select_xs_by_key_accepts_unique_hdf_station_truncation():
    import pandas as pd

    cross_sections = pd.DataFrame(
        {
            "River": ["NWM 5790954", "NWM 5790954"],
            "Reach": ["Main", "Main"],
            "RS": ["36579.17", "36038.50"],
        }
    )

    selected = RasGeometryCompute._select_xs_by_key(
        cross_sections,
        ("NWM 5790954", "Main", "36579.172"),
        "join_upstream_xs",
    )

    assert selected["RS"] == "36579.17"


def test_select_xs_by_key_rejects_ambiguous_hdf_station_truncation():
    import pandas as pd

    cross_sections = pd.DataFrame(
        {
            "River": ["R", "R"],
            "Reach": ["Main", "Main"],
            "RS": ["100.00", "100.01"],
        }
    )

    with pytest.raises(ValueError, match="resolved 2 times"):
        RasGeometryCompute._select_xs_by_key(
            cross_sections,
            ("R", "Main", "100.009"),
            "join_upstream_xs",
        )


def test_count_flow_paths_by_reach_requires_two_xs_intersections():
    import geopandas as gpd
    from shapely.geometry import LineString

    metrics = gpd.GeoDataFrame(
        {
            "River": ["R", "R", "R"],
            "Reach": ["A", "A", "A"],
            "geometry": [
                LineString([(0, 3), (10, 3)]),
                LineString([(0, 2), (10, 2)]),
                LineString([(0, 1), (10, 1)]),
            ],
        },
        geometry="geometry",
    )
    flow_paths = gpd.GeoDataFrame(
        {
            "geometry": [
                LineString([(2, 4), (2, 0)]),
                LineString([(8, 4), (8, 2.5)]),
            ]
        },
        geometry="geometry",
    )

    counts = RasGeometryCompute._count_flow_paths_by_reach(flow_paths, metrics)

    assert counts == {("R", "A"): 1}


@pytest.mark.parametrize("value", [-0.01, 1.01, float("inf")])
def test_flow_path_policy_rejects_invalid_fraction(value):
    with pytest.raises(ValueError, match="tolerance_fraction"):
        RasGeometryCompute._validate_tolerance_fraction(value)


def test_reach_length_policy_schema_version():
    assert SCHEMA_VERSION == "1.47"


def _use_native_windows_route(monkeypatch):
    """Route compute_geometry through the patched _run_rasprocess on any host."""
    rasprocess_module = __import__(
        "ras_commander.RasProcess", fromlist=["_is_wine_helper_runtime"]
    )
    monkeypatch.setattr(rasprocess_module, "_is_wine_helper_runtime", lambda: False)


# RasProcess.exe CompleteGeometry output from HEC-RAS 7.0.2 on the public Davis
# example after pipe node 4 became a Culvert Opening that keeps its base area.
CULVERT_OPENING_WARNING_LOG = (
    "Writing Geometry...\r\n"
    "  Terrain: Terrain (1)\r\n"
    "WARNING:   Warnings(s) found with Node : O15-DMH016 (FID:4)\r\n"
    "   Node Type: Has a base area > 0, but Culvert Opening cannot have a base "
    "area of > 0.  Ignoring base area\r\n"
    "   Top Inlet Type: Top Inlets are incompatible with Node Type: Culvert "
    "Opening - Ignoring Top Inlet.\r\n"
    "\r\n"
    "\r\n"
    "  area2: Mesh property tables are current.\r\n"
    "Computing Pipe Network 'Davis' tables: Property tables do not exist.\r\n"
    "LAYER=Processing Face Tables (1/3) (Davis)\r\n"
    "PROGRESS=0\r\n"
    "Completed Writing Geometry\r\n"
)

@pytest.mark.parametrize(
    "returncode,stdout,stderr,updated,expected_error",
    [
        (0, "Geometry Writer Failed\n", "", True, "Geometry Writer Failed"),
        (
            0, "Writing Geometry...\n  LAYER=Error\nPROGRESS=0\nPROGRESS=-100\n",
            "  Error(s) found with Conduit : 134 (FID:0)\n\nGeometry Writer Failed\n",
            True, "Error(s) found with Conduit : 134 (FID:0)",
        ),
        (0, "LAYER=Error\n", "", True, "LAYER=Error"),
        (0, "", "Progress\n  Error: invalid argument\n", True, "Error: invalid argument"),
        (0, "Error Processing Geometry\n", "", True, "Error Processing Geometry"),
        (
            0, "Error completing geometry for computations:\n", "", True,
            "Error completing geometry for computations:",
        ),
        (
            0, "", "Unhandled Exception: System.ArgumentException: Invalid input\n",
            True, "Unhandled Exception: System.ArgumentException: Invalid input",
        ),
        (1, "", "", True, "RasProcess exited with code 1"),
        (0, "", "", False, "Geometry HDF was not updated"),
        (
            0, "Warning: Optional layer failed to load\nCompleted Writing Geometry\n",
            "Warning: previously reported Error: ignored\n", True, None,
        ),
        (0, CULVERT_OPENING_WARNING_LOG, "", True, None),
        (
            0,
            "WARNING:   Warnings(s) found with Node : O15-DMH016 (FID:4)\n"
            "   Node Type: Culvert Opening cannot have a base area of > 0.\n"
            "  Error(s) found with Conduit : 134 (FID:0)\n"
            "   Shape: This field only allows the following values: Circular\n"
            "\nGeometry Writer Failed\n",
            "", True, "Error(s) found with Conduit : 134 (FID:0)",
        ),
    ],
)
def test_rasprocess_compute_geometry_checks_native_result(
    monkeypatch, tmp_path, returncode, stdout, stderr, updated, expected_error,
):
    import os

    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    executable = tmp_path / "RasProcess.exe"
    monkeypatch.setattr(RasProcess, "find_rasprocess", lambda _: executable)
    _use_native_windows_route(monkeypatch)

    def run(*args, **kwargs):
        if updated:
            stat = geom.stat()
            os.utime(geom, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(RasProcess, "_run_rasprocess", run)
    result = RasProcess.compute_geometry(geom, ras_version="7.0.2")

    assert result["semantic_validation"]["success"] is True
    assert result["success"] is (expected_error is None)
    assert result["error"] == expected_error
    assert result["stdout"] == stdout
    assert result["stderr"] == stderr


def test_rasprocess_compute_geometry_surfaces_native_warning(monkeypatch, tmp_path, caplog):
    """A record HEC-RAS labels WARNING is reported without failing the call."""
    import logging
    import os

    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    monkeypatch.setattr(RasProcess, "find_rasprocess", lambda _: tmp_path / "RasProcess.exe")
    _use_native_windows_route(monkeypatch)

    def run(*args, **kwargs):
        stat = geom.stat()
        os.utime(geom, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        return SimpleNamespace(returncode=0, stdout=CULVERT_OPENING_WARNING_LOG, stderr="")

    monkeypatch.setattr(RasProcess, "_run_rasprocess", run)
    with caplog.at_level(logging.WARNING, logger="ras_commander.RasProcess"):
        result = RasProcess.compute_geometry(geom, ras_version="7.0.2")

    assert result["success"] is True
    assert result["error"] is None
    assert result["warnings"] == [
        "WARNING:   Warnings(s) found with Node : O15-DMH016 (FID:4) | "
        "Node Type: Has a base area > 0, but Culvert Opening cannot have a base "
        "area of > 0.  Ignoring base area | "
        "Top Inlet Type: Top Inlets are incompatible with Node Type: Culvert "
        "Opening - Ignoring Top Inlet."
    ]
    assert "1 HEC-RAS warning(s)" in caplog.text


def test_rasprocess_compute_geometry_requires_known_baseline(monkeypatch, tmp_path):
    """An unreadable starting HDF state is not evidence of an update."""
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    monkeypatch.setattr(RasProcess, "find_rasprocess", lambda _: tmp_path / "RasProcess.exe")
    _use_native_windows_route(monkeypatch)
    states = iter([None, (1, 2)])
    monkeypatch.setattr(RasProcess, "_geometry_hdf_state", lambda _path: next(states))
    monkeypatch.setattr(
        RasProcess,
        "_run_rasprocess",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = RasProcess.compute_geometry(geom, ras_version="7.0.2")

    assert result["success"] is False
    assert result["error"] == "Geometry HDF was not updated"


def test_supervised_geometry_fallback_requires_known_baseline(monkeypatch, tmp_path):
    """An unreadable starting HDF state must not enable the stable fallback.

    Without a known starting signature, any later signature looked "fresh",
    so a complete but unchanged HDF ended the run as ``semantic_hdf_stable``.
    The call must instead wait for the process to exit.
    """
    rasprocess_module = __import__("ras_commander.RasProcess", fromlist=["time"])
    # Exercise the supervisor loop with the patched Popen on any host; the
    # Linux branch would otherwise require a configured Wine prefix first.
    monkeypatch.setattr(rasprocess_module, "IS_LINUX", False)
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    states = iter([None])
    monkeypatch.setattr(
        RasProcess,
        "_geometry_hdf_state",
        staticmethod(lambda _path: next(states, (1, 2))),
    )
    terminated = []
    monkeypatch.setattr(
        RasProcess,
        "_terminate_owned_process_tree",
        staticmethod(lambda process: terminated.append(process.pid) or {}),
    )
    monkeypatch.setattr(rasprocess_module.time, "sleep", lambda _seconds: None)

    class _Process:
        pid = 4242
        returncode = None

        def __init__(self, stdout):
            stdout.write("Completed Writing Geometry\n")
            stdout.flush()
            self._polls = 0

        def poll(self):
            self._polls += 1
            if self._polls > 3:
                self.returncode = 0
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(
        rasprocess_module.subprocess,
        "Popen",
        lambda command, **kwargs: _Process(kwargs["stdout"]),
    )

    completed, mode, _cleanup = RasProcess._run_complete_geometry_supervised(
        tmp_path / "RasProcess.exe",
        ["CompleteGeometry"],
        geom,
        timeout=60,
        working_dir=tmp_path,
        semantic_stable_seconds=0,
    )

    assert mode == "process_exit"
    assert terminated == []
    assert completed.returncode == 0
