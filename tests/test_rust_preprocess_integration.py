"""Integration tests for the experimental Rust preprocessor and its equivalence harness.

They run the real ``ras-preprocess`` engine and native HEC-RAS 7.0.1 (through
RAS Commander only) on ``RasExamples`` projects, and skip cleanly when either
is absent. The engine is not distributed with RAS Commander: point
``RAS_COMMANDER_PREPROCESS_ENGINE`` (or the legacy ``RAS_COMMANDER_PREPROCESS_EXE``)
at a build of it.

Cases:
- Bald Eagle g09 (19,597 cells, SCS infiltration and impervious): equivalent.
- Muncie g02 with a SetValue polygon modification crossing 195 faces: equivalent.
- Muncie g02 with a rotated ellipse modification: equivalent (W-1 copied); the
  opt-in correction is reported separately.
  Muncie g02 is a mixed 1D/2D model (a 1D reach with lateral structures to the
  2D area), which the engine's geometry scope check refuses; these cases compare
  the 2D tables only and pass ``allow_unqualified_components=MUNCIE_1D``.
- Bald Eagle g09 with Composite LC on: equivalent (D-4 copied, with its notice);
  the D-4 and D-5 corrections are reported separately, with ``areas``.
- compute_rust_experimental() into a copy equals native bitwise, source untouched,
  with Property Tables Last Computed restamped and the LC hash kept.
- Muncie g02, mixed 1D/2D: compute_rust_experimental() and the harness refuse it
  with its components, nothing is written, and native preprocessing (the
  fallback the caller runs) succeeds.
- Bald Eagle g09: a RasCmdr plan compute on the Rust tables reports them current
  and does not recompute the geometry.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import warnings
from pathlib import Path

import pytest

from ras_commander import ExperimentalWarning, GeomPreprocessor
from ras_commander.RasExamples import RasExamples
from ras_commander.geom import _rust_preprocess as rp

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_ras,
    pytest.mark.destructive_copy,
    pytest.mark.slow,
    pytest.mark.filterwarnings("ignore::ras_commander.geom._rust_preprocess.ExperimentalWarning"),
]


@pytest.fixture(scope="module")
def engine() -> Path:
    exe = os.environ.get(rp.ENGINE_ENV_VAR) or os.environ.get(rp.LEGACY_ENGINE_ENV_VAR)
    if not exe or not Path(exe).is_file():
        pytest.skip(f"{rp.ENGINE_ENV_VAR} does not point at a ras-preprocess executable")
    return Path(exe)


@pytest.fixture(scope="module")
def hecras_701():
    if sys.platform != "win32":
        pytest.skip("native HEC-RAS 7.0.1 preprocessing requires Windows")
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        install = find_hecras_install("7.0.1")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.1 is not installed")
    if not (install / "Ras.exe").exists():
        pytest.skip("HEC-RAS 7.0.1 Ras.exe is not installed")
    return install


# The components of Muncie g02 the engine refuses (engine geometry scope check).
MUNCIE_1D = ("river-reaches", "cross-sections", "lateral-structures")


def _tree_sha(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.fixture(scope="module")
def be09_report(engine, hecras_701, tmp_path_factory):
    root = tmp_path_factory.mktemp("rust_be09")
    src = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=root / "src")
    before = _tree_sha(src)
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "09", work_dir=root / "work", engine_exe=engine, native_repeats=2, hecras_version="7.0.1")
    return src, before, report


def test_bald_eagle_g09_equivalent(be09_report):
    src, before, report = be09_report
    assert report.verdict == "equivalent", report.to_markdown()
    df = report.to_dataframe()
    products = df[df.category == "product"]
    assert len(products) >= 12
    assert set(products.status) == {"bitwise"}
    assert {"Faces Profile Values", "Cells Volume Elevation Values", "Infiltration/Curve Number"} <= set(products.dataset)
    assert (df[df.category == "input"].status == "bitwise").all()
    assert report.native_runs == 2 and report.native_nondeterminism == []
    assert report.engine.sha256 and report.engine.version.startswith("ras-preprocess")
    # Stage 2 coverage is stated: --compare does not cover these arrays yet.
    cov = report.stage2_coverage["BaldEagleCr"]
    assert "Infiltration/Curve Number" in cov["compared"]
    assert "Percent Impervious/Percent Impervious" in cov["compared"]
    assert set(cov["present"]) == set(cov["compared"]) | set(cov["not_compared"])
    md = report.report_markdown.read_text(encoding="utf-8")
    assert "Stage 2 infiltration and impervious coverage" in md and "workstream P" in md
    assert report.options["restamp_currency"] is True
    assert report.report_json.is_file() and report.report_markdown.is_file()
    # The source project is never written.
    assert _tree_sha(src) == before


def test_compute_rust_experimental_matches_native(be09_report, engine, tmp_path):
    _, _, report = be09_report
    native_live = report.work_dir / "native" / report.geometry  # inside a project copy: layers resolve
    source_sha = hashlib.sha256(native_live.read_bytes()).hexdigest()
    out = tmp_path / "rust" / report.geometry
    with pytest.warns(ExperimentalWarning):
        result = GeomPreprocessor.compute_rust_experimental(native_live, out_path=out, engine_exe=engine)
    assert result.geometry_hdf == out and not result.in_place
    assert result.source_sha256 == source_sha == hashlib.sha256(native_live.read_bytes()).hexdigest()
    assert result.options["corrections"] == [] and "--mode" not in result.command
    assert result.engine_report.get("mode") == "native"
    assert result.engine.sha256 == report.engine.sha256
    assert result.writeback["datasets_written"] >= 12
    # Currency: Last Computed restamped in native's format; the LC hash kept and reported.
    assert result.options["restamp_currency"] is True
    cur = result.currency
    assert cur["areas"]["BaldEagleCr"][rp.LAST_COMPUTED_ATTR]["status"] == "restamped"
    assert cur["attributes_changed"] == [f"{rp.AREAS}/BaldEagleCr@{rp.LAST_COMPUTED_ATTR}"]
    assert rp.LC_HASH_ATTR in cur["not_restamped"]["BaldEagleCr"]
    assert len(cur["stamp"]) == 18 and cur["stamp"][2:5].isupper()
    comparisons, _ = rp.compare_geometry_hdfs(report.native_geometry_hdfs[0], out)
    assert all(c.bitwise for c in comparisons)


@pytest.fixture(scope="module")
def muncie_factory(engine, hecras_701, tmp_path_factory):
    from ras_commander.terrain.RasTerrainModWriter import RasTerrainModWriter

    def make(tag: str, add, **kw):
        root = tmp_path_factory.mktemp(f"rust_{tag}")
        src = RasExamples.extract_project("Muncie", output_path=root / "src")
        add(RasTerrainModWriter, src / "Terrain" / "Terrain.hdf", src / "Muncie.rasmap")
        return GeomPreprocessor.validate_rust_equivalence(src, "02", work_dir=root / "work", engine_exe=engine,
                                                          hecras_version="7.0.1",
                                                          allow_unqualified_components=MUNCIE_1D, **kw)

    return make


def test_muncie_polygon_modification_crossing_faces_equivalent(muncie_factory):
    square = [[407800.0, 1802800.0], [408300.0, 1802800.0], [408300.0, 1803300.0], [407800.0, 1803300.0]]
    report = muncie_factory("muncie_pad", lambda W, terrain, rasmap: W.add_modification_polygon(
        terrain, rasmap_path=rasmap, name="PadSet", elevation=945.37, mode="set_value", polygon_coords=square))
    assert report.verdict == "equivalent", report.to_markdown()
    assert all(c.bitwise for c in report.comparisons)


def test_muncie_rotated_ellipse_native_and_corrected(muncie_factory):
    """Engine 45a5804+: the uncorrected output reproduces native defect W-1; the opt-in
    correction is run separately and only reported."""
    report = muncie_factory("muncie_ellipse", lambda W, terrain, rasmap: W.add_ellipse_modification(
        terrain, rasmap, name="Basin", mode="set_value",
        ellipses=[{"center": (408050.0, 1803000.0), "radius_x": 200.0, "radius_y": 80.0,
                   "rotation": 30.0, "elevation": 930.0}]), correct_rotated_ellipse_crossings=True)
    assert report.verdict == "equivalent", report.to_markdown()
    assert all(c.bitwise for c in report.comparisons)
    assert [c["id"] for c in report.corrections] == [rp.W1_CORRECTION_ID]
    assert report.corrections[0]["layers"] == ["Basin"]
    changed = {c.dataset: c for c in report.correction_effect if not c.bitwise}
    assert "Faces Profile Values" in changed and changed["Faces Profile Values"].n_ids_different > 0
    assert "Opt-in correction effect" in report.report_markdown.read_text(encoding="utf-8")


def test_bald_eagle_composite_lc_copies_d4_and_reports_correction(engine, hecras_701, tmp_path_factory):
    """Engine 511fcb9+: with Composite LC on, the uncorrected output copies native defect
    D-4 (1 RAS Mapper worker) with a notice naming the area; the requested D-4 and D-5
    corrections are run separately and recorded with ``areas``."""
    from ras_commander.geom import GeomStorage

    root = tmp_path_factory.mktemp("rust_be09_clc")
    src = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=root / "src")
    GeomStorage.set_2d_flow_area_settings(src / "BaldEagleDamBrk.g09", "BaldEagleCr",
                                          composite_classification=True, create_backup=False)
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "09", work_dir=root / "work", engine_exe=engine, hecras_version="7.0.1", engine_compare=False,
        correct_composite_mask=True, correct_face_mann_overrides=True)
    d4 = [n for n in report.notices if n["id"] == rp.D4_NOTICE_ID]
    assert len(d4) == 1 and d4[0]["areas"] == ["BaldEagleCr"] and d4[0]["hecras_workers"] == 1
    assert report.verdict == "equivalent", report.to_markdown()
    assert "--mode" not in report.options["command"]
    # Multiple Face Mann n is off, so D-5 cannot act and is not recorded.
    assert [c["id"] for c in report.corrections] == [rp.D4_CORRECTION_ID]
    assert report.corrections[0]["areas"] == ["BaldEagleCr"] and "layers" not in report.corrections[0]
    assert report.corrections_requested == [rp.D4_CORRECTION, rp.D5_CORRECTION]
    changed = {c.dataset: c for c in report.correction_effect if not c.bitwise}
    assert changed["Cells Center Manning's n"].n_ids_different > 0
    assert {"D-4", "D-5"} <= set(report.labels)
    md = report.report_markdown.read_text(encoding="utf-8")
    assert "Opt-in correction effect" in md and "2D areas `BaldEagleCr`" in md


def _v1_levee_layer(crest: float) -> dict:
    """A levee layer whose third feature follows a two-member System Name system.

    HEC-RAS 7.0.1 leaves that feature out of the face profiles (defect V-1);
    HEC-RAS 7.0.2 and the engine apply it.
    """
    def feat(pts, system):
        length = sum(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(pts, pts[1:]))
        return {"elevation_type": "SetIfHigher", "top_width": 10.0, "left_slope": 3.0, "right_slope": 3.0,
                "max_reach": 60.0, "points": pts, "profile": [[0.0, crest], [length, crest]],
                "system_name": system, "transition_percent": None, "elev_pt_tolerance": 50.0}

    y1, y2 = 1802420.0, 1803620.0
    return {"kind": "ground_line", "name": "V1Levees", "subtype": "levee", "features": [
        feat([[405706.0, y1], [408608.0, y1]], "SysA"),
        feat([[408613.0, y1], [411511.0, y1]], "SysA"),
        feat([[405706.0, y2], [411511.0, y2]], ""),
    ]}


@pytest.fixture(scope="module")
def muncie_v1_701(engine, hecras_701, tmp_path_factory):
    from ras_commander.terrain.RasTerrainModWriter import RasTerrainModWriter

    root = tmp_path_factory.mktemp("rust_muncie_v1")
    src = RasExamples.extract_project("Muncie", output_path=root / "src")
    RasTerrainModWriter.add_modification_layer(
        src / "Terrain" / "Terrain.hdf", src / "Muncie.rasmap", _v1_levee_layer(946.34))
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "02", work_dir=root / "w701", engine_exe=engine, hecras_version="7.0.1", engine_compare=False,
        allow_unqualified_components=MUNCIE_1D)
    return root, report


def test_muncie_groundline_system_v1_is_expected_against_701(muncie_v1_701):
    _, report = muncie_v1_701
    assert [n["id"] for n in report.notices] == [rp.V1_NOTICE_ID]
    assert report.notices[0]["layers"] == ["V1Levees"]
    assert report.verdict == "equivalent", report.to_markdown()
    statuses = {c.dataset: c.status for c in report.comparisons}
    assert statuses["Faces Profile Values"] == "expected_difference"
    assert statuses["Cells Center Manning's n"] == "bitwise"  # V-1 never touches Manning's n
    assert report.expected_differences and all(e["all_explained"] for e in report.expected_differences)
    assert all(e["url"] == rp.V1_URL and e["reason"] == rp.V1_REASON for e in report.expected_differences)
    md = report.report_markdown.read_text(encoding="utf-8")
    assert "Expected differences" in md and rp.V1_URL in md


def test_muncie_groundline_system_v1_is_bitwise_against_702(muncie_v1_701, engine):
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        find_hecras_install("7.0.2")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.2 is not installed")
    root, first = muncie_v1_701
    # The 7.0.1-converted staged copy needs no plan conversion, so this run does
    # not depend on the HEC-RAS 7.0.2 single-plan guard of run_geometry_preprocessor.
    report = GeomPreprocessor.validate_rust_equivalence(
        first.work_dir / "staged", "02", work_dir=root / "w702", engine_exe=engine,
        hecras_version="7.0.2", engine_compare=False, allow_unqualified_components=MUNCIE_1D)
    assert [n["id"] for n in report.notices] == [rp.V1_NOTICE_ID]
    assert report.verdict == "equivalent", report.to_markdown()
    assert all(c.bitwise for c in report.comparisons)
    assert report.expected_differences == []


def test_muncie_mixed_1d_2d_is_refused_and_native_preprocesses_it(engine, hecras_701, tmp_path):
    """Muncie g02 (1D reach, 61 cross sections, 2 lateral structures to a 2D area) is
    refused by the engine's geometry scope check before anything is written; the caller
    then preprocesses it natively, through RAS Commander."""
    from ras_commander import init_ras_project
    from ras_commander.RasPrj import RasPrj

    src = RasExamples.extract_project("Muncie", output_path=tmp_path / "src")
    before = _tree_sha(src)
    # The harness stages and converts its own copy, then refuses before any comparison.
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "02", work_dir=tmp_path / "work", engine_exe=engine, hecras_version="7.0.1")
    assert report.verdict == "refused" and report.comparisons == []
    assert [c["id"] for c in report.refused_components] == list(MUNCIE_1D)
    assert "`cross-sections`" in report.report_markdown.read_text(encoding="utf-8")
    assert _tree_sha(src) == before

    # The shipped geometry HDF is not complete: convert it natively (7.0.1) first, as
    # compute_rust_experimental() requires a complete geometry.
    ras = init_ras_project(src, "7.0.1", ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    assert GeomPreprocessor.run_geometry_preprocessor("03", ras_object=ras).success
    ghdf = src / "Muncie.g02.hdf"
    converted = hashlib.sha256(ghdf.read_bytes()).hexdigest()
    out = tmp_path / "rust" / "Muncie.g02.hdf"
    with pytest.warns(ExperimentalWarning):
        with pytest.raises(rp.RustPreprocessRefusedError) as exc:
            GeomPreprocessor.compute_rust_experimental(ghdf, out_path=out, engine_exe=engine)
    err = exc.value
    assert err.reason == "unqualified-geometry-components"
    assert {c["id"]: c["count"] for c in err.components} == {
        "river-reaches": 1, "cross-sections": 61, "lateral-structures": 2}
    assert all(c["source"] == "hdf" for c in err.components)
    assert "native HEC-RAS" in err.refusal and "nothing was written" in err.refusal
    assert not out.exists() and not list(out.parent.glob("*"))
    assert hashlib.sha256(ghdf.read_bytes()).hexdigest() == converted

    # The fallback after the refusal: native preprocessing, through RAS Commander.
    assert GeomPreprocessor.run_geometry_preprocessor("03", ras_object=ras).success


def test_bald_eagle_plan_compute_accepts_rust_tables(engine, hecras_701, tmp_path):
    """A ras-commander plan compute treats the Rust tables as current and completes.

    Bald Eagle g09 (one 2D area with an internal 2D/2D dam connection, the qualified
    component) through plan p03, shortened to one hour with a one-hour 2D warm-up.
    """
    from datetime import datetime, timedelta

    import h5py

    from ras_commander import RasCmdr, RasPlan, init_ras_project
    from ras_commander.RasCurrency import RasCurrency
    from ras_commander.RasPrj import RasPrj
    from ras_commander.hdf import HdfResultsPlan

    src = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=tmp_path / "src")
    ras = init_ras_project(src, "7.0.1", ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    plan = "03"
    start = datetime(1999, 1, 1, 12, 0)
    RasPlan.update_simulation_date(plan, start, start + timedelta(hours=1), ras_object=ras)
    # p03 ramps its 2D initial conditions up over 20 hours; one hour keeps each run short.
    assert RasPlan.set_2d_flow_options(plan, mesh_name="BaldEagleCr", initial_conditions_time_hours=1.0,
                                       ras_object=ras)
    phdf = src / "BaldEagleDamBrk.p03.hdf"
    # Native first, as the harness stages a model: convert the geometry to 7.0.1, then
    # plan-compute twice. The first plan compute rebuilds the tables whatever they hold;
    # the second is the control, native accepting its own state.
    assert GeomPreprocessor.run_geometry_preprocessor(plan, ras_object=ras).success
    for _ in range(2):
        assert RasCmdr.compute_plan(plan, ras_object=ras, force_rerun=True)
    native_msgs = HdfResultsPlan.get_compute_messages(phdf)
    assert "Mesh property tables are current" in native_msgs, native_msgs
    ghdf = src / "BaldEagleDamBrk.g09.hdf"
    result = GeomPreprocessor.compute_rust_experimental(ghdf, in_place=True, engine_exe=engine)
    Path(result.writeback["backup"]).unlink(missing_ok=True)
    assert [c["id"] for c in result.engine_report["components"]] == ["2d-connections"]
    assert result.engine_report["refused"] is None
    assert result.currency["areas"]["BaldEagleCr"][rp.LAST_COMPUTED_ATTR]["status"] == "restamped"
    assert RasCurrency.is_geom_preprocessing_current(plan, ras)[0]
    datasets, attrs = rp._dataset_hashes(ghdf), rp._attribute_snapshot(ghdf)

    assert RasCmdr.compute_plan(plan, ras_object=ras, force_rerun=True)
    msgs = HdfResultsPlan.get_compute_messages(phdf)
    assert "Mesh property tables are current" in msgs, msgs
    assert "Property tables do not exist" not in msgs and "Finished Unsteady Flow Simulation" in msgs
    # The geometry's tables and attributes (the restamp included) are what the Rust write left.
    assert rp._dataset_hashes(ghdf) == datasets
    assert rp._attribute_snapshot(ghdf) == attrs
    with h5py.File(ghdf, "r") as fg, h5py.File(phdf, "r") as fp:
        k = f"{rp.AREAS}/BaldEagleCr/Cells Volume Elevation Values"
        assert fp[k][()].tobytes() == fg[k][()].tobytes()

@pytest.fixture(scope="module")
def hecras_702():
    if sys.platform != "win32":
        pytest.skip("native HEC-RAS 7.0.2 preprocessing requires Windows")
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        install = find_hecras_install("7.0.2")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.2 is not installed")
    if not (install / "Ras.exe").is_file():
        pytest.skip("HEC-RAS 7.0.2 Ras.exe is not installed")
    return install


def test_junction_hydraulics_1d_tables_match_native_702(engine, hecras_702, tmp_path):
    # Geometry 03 is the shipped structure-free alternative with a junction.
    src = RasExamples.extract_project("JunctionHydraulics", output_path=tmp_path / "src")
    work = tmp_path / "work"
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "03", work_dir=work, engine_exe=engine, hecras_version="7.0.2", plan_number="04")
    assert report.equivalent, report.to_markdown()
    assert {"river-reaches", "cross-sections", "junctions"} <= {c["id"] for c in report.components}
    assert report.refused is None
    xs = [c for c in report.comparisons if c.area == "1d"]
    assert len(xs) == 27 and all(c.bitwise for c in xs)
    assert any(c.dataset.endswith("/Junction Cell Value") for c in xs)
    assert any(c.dataset.endswith("/Cell Value") for c in xs)

    original = work / "staged" / report.geometry
    original_digest = hashlib.sha256(original.read_bytes()).hexdigest()
    result = GeomPreprocessor.compute_rust_experimental(
        original, out_path=tmp_path / report.geometry, engine_exe=engine)
    assert result.components == report.components and result.refused is None
    assert set(result.writeback["component_datasets"]["1d"]) == {c.dataset for c in xs}
    assert hashlib.sha256(original.read_bytes()).hexdigest() == original_digest


def _prune_to_plan(project: Path, plan: str) -> Path:
    """Keep only ``plan`` in a project copy (HEC-RAS 7.0.2 computes every plan of a
    multi-plan project in one geometry-only launch), through RAS Commander only."""
    from ras_commander import RasPlan, RasPrj, init_ras_project

    prj = RasPrj()
    init_ras_project(project, "7.0.2", ras_object=prj, hide_intro=True, load_results_summary=False)
    others = [p for p in prj.plan_df["plan_number"].tolist() if str(p) != plan]
    for other in others:
        RasPlan.delete_plan(other, permanent_delete=True, ras_object=prj)
    if others:
        prj = RasPrj()
        init_ras_project(project, "7.0.2", ras_object=prj, hide_intro=True, load_results_summary=False)
    assert prj.plan_df["plan_number"].tolist() == [plan]
    # Deleting the current plan removes the Current Plan line; Ras.exe then waits on a dialog.
    prj.set_current_plan(plan)
    return project


def test_storage_area_and_lateral_weir_match_native_702(engine, hecras_702, tmp_path):
    """Lateral Structure Overflow Weir (LatMultXS g01): a storage area joined by a lateral weir.

    Storage areas and lateral structures are qualified in 1D-only 7.0.2 geometry (engine
    workstream S2): the 1D tables, the compiled solver connectivity and ``Polygon Area``
    are written through the engine's 1D writer and compared with native, with the stored
    connectivity removed on both sides first.
    """
    src = RasExamples.extract_project("Lateral Structure Overflow Weir", output_path=tmp_path / "src")
    _prune_to_plan(src, "01")
    work = tmp_path / "work"
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "01", work_dir=work, engine_exe=engine, hecras_version="7.0.2", plan_number="01")
    assert report.equivalent, report.to_markdown()
    assert report.refused is None
    ids = {c["id"] for c in report.components}
    assert {"storage-areas", "lateral-structures", "cross-sections"} <= ids
    by_area = {}
    for c in report.comparisons:
        by_area.setdefault(c.area, []).append(c)
    assert by_area["1d"] and all(c.bitwise for c in by_area["1d"])
    connectivity = {c.dataset for c in by_area["connectivity"]}
    assert rp.POLYGON_AREA in connectivity
    assert any(d.startswith("Geometry/GeomPreprocess/IBC_CON/") for d in connectivity)
    assert any(d.endswith("(attributes)") for d in connectivity)
    assert all(c.bitwise for c in by_area["connectivity"])
    assert report.options["hecras_processors"] == rp.default_hecras_processors()

    original = work / "staged" / report.geometry
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    result = GeomPreprocessor.compute_rust_experimental(
        original, out_path=tmp_path / report.geometry, engine_exe=engine)
    assert result.refused is None and "storage-areas" in result.qualified_components
    assert rp.POLYGON_AREA in result.writeback["component_datasets"]["connectivity"]
    assert "IBC_CON" in result.writeback["connectivity_groups"]
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest


def test_davis_pump_station_matches_native_702(engine, hecras_702, tmp_path):
    """Davis g02 (one pump station in a pipe network) converted to 7.0.2: pumps are qualified."""
    from ras_commander import RasPrj, init_ras_project

    src = RasExamples.extract_project("Davis", output_path=tmp_path / "src")
    prj = init_ras_project(src, "7.0.2", ras_object=RasPrj(), hide_intro=True, load_results_summary=False)
    df = prj.plan_df
    plan = str(df[df["geometry_number"].astype(str).str.zfill(2) == "02"].iloc[0]["plan_number"])
    _prune_to_plan(src, plan)
    work = tmp_path / "work"
    report = GeomPreprocessor.validate_rust_equivalence(
        src, "02", work_dir=work, engine_exe=engine, hecras_version="7.0.2", plan_number=plan)
    assert report.file_version == "HEC-RAS 7.0.2 October 2026"
    assert report.equivalent, report.to_markdown()
    assert report.refused is None
    assert {"pipe-networks", "pipe-conduits", "pipe-nodes", "pump-stations"} <= {
        c["id"] for c in report.components}
    pipes = [c for c in report.comparisons if c.area == "pipes"]
    assert len(pipes) == 31 and all(c.bitwise for c in pipes), report.to_markdown()
    pumps = [c for c in report.comparisons if c.area == "pumps"]
    assert pumps and all(c.bitwise for c in pumps)
    assert {c.dataset.rsplit("/", 1)[-1] for c in pumps} <= set(rp.PUMP_CELL_SIDES)

    out = tmp_path / report.geometry
    result = GeomPreprocessor.compute_rust_experimental(
        work / "staged" / report.geometry, out_path=out, engine_exe=engine)
    assert result.refused is None and "pump-stations" in result.qualified_components
    assert result.writeback["component_datasets"]["pumps"]


XS_FIXTURES = Path(os.environ.get("RAS_PREPROCESS_XS_FIXTURES", r"H:\Testing\fast-preprocess\fixtures-1d"))


def test_1d_fixture_write_back_equals_native_tables(engine, tmp_path):
    """Engine only, no HEC-RAS: the D1 Bald Eagle fixture (1D-only, 7.0.2, native tables stored).

    compute_rust_experimental() writes the engine's 1D tables into a copy through the
    engine's own 1D writer; every written dataset equals the native one in the source.
    The fixture is read-only: it is copied to a local folder first.
    """
    import h5py

    fixture = XS_FIXTURES / "eagle" / "BaldEagle.g01.hdf"
    if not fixture.is_file():
        pytest.skip(f"D1 fixture not found: {fixture}")
    src = tmp_path / "src" / fixture.name
    src.parent.mkdir()
    shutil.copy2(fixture, src)
    if fixture.with_suffix("").is_file():  # plain-text geometry (junction endpoint order)
        shutil.copy2(fixture.with_suffix(""), src.with_suffix(""))
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    out = tmp_path / "rust" / fixture.name
    result = GeomPreprocessor.compute_rust_experimental(src, out_path=out, engine_exe=engine)
    assert result.refused is None
    assert {c["id"] for c in result.components} >= {"river-reaches", "cross-sections"}
    written = result.writeback["component_datasets"]["1d"]
    assert len(written) == 25
    with h5py.File(src, "r") as fs, h5py.File(out, "r") as fo:
        for path in written:
            assert fo[path].dtype == fs[path].dtype and fo[path].shape == fs[path].shape, path
            assert fo[path][()].tobytes() == fs[path][()].tobytes(), path
    assert hashlib.sha256(src.read_bytes()).hexdigest() == digest
    assert result.writeback["backup"] is None


# A local, runnable copy of the engine's retained structure-free West Fork variant
# (H:\Testing\fast-preprocess\evidence\scope-1d\runs\WF_xs_702_a). Its boundary DSS file is
# not retained, and HEC-RAS stops even a geometry-only compute on the unsteady-data
# errors, so make the copy runnable first with the engine's
# scripts/xs_tables/runnable_copy.py (inline hydrographs, one-day window, through RAS
# Commander) for plans 01 and 02 (HEC-RAS checks both flow files), and point
# RAS_COMMANDER_RUST_WF_PROJECT at it.
WF_PROJECT = os.environ.get("RAS_COMMANDER_RUST_WF_PROJECT")


def test_west_fork_structure_free_1d_matches_native_702(engine, hecras_702, tmp_path):
    """West Fork Calcasieu, structure-free 7.0.2 variant (1,808 sections, 24 reaches, 10 junctions).

    The harness copies the project into ``work_dir``; the source is not modified.
    """
    if not WF_PROJECT or not (Path(WF_PROJECT) / "WF_WestForkCalcasieu.prj").is_file():
        pytest.skip("RAS_COMMANDER_RUST_WF_PROJECT does not point at a runnable West Fork copy")
    report = GeomPreprocessor.validate_rust_equivalence(
        Path(WF_PROJECT), "01", work_dir=tmp_path / "work", engine_exe=engine, hecras_version="7.0.2",
        plan_number="01")
    assert report.equivalent, report.to_markdown()
    assert report.refused is None
    ids = {c["id"] for c in report.components}
    assert {"river-reaches", "cross-sections", "junctions"} <= ids
    assert not ids & {"bridges", "culverts", "inline-structures", "lateral-structures"}
    xs = [c for c in report.comparisons if c.area == "1d"]
    assert len(xs) == 27 and all(c.bitwise for c in xs)
