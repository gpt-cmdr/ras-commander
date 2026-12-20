"""Engine qualification and approval store, on real RasExamples files.

These tests do not run HEC-RAS or the fast-mesh executable. The approval store
and engine resolution are exercised through the public registry extension point:
a test engine registers the real fast-mesh fingerprint function and a version
probe whose version the test controls. Mesh comparison and gap reports run on
the real Muncie geometry HDF, and on a copy with one deliberately changed value.
"""

from __future__ import annotations

import getpass
import json
import shutil
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import (
    EngineQualificationReport,
    EngineSpec,
    GeomMeshEngine,
    RasEngineQualification,
    RasExamples,
)
from ras_commander.RasEngineQualification import MESH_TABLES, _mesh_fingerprint
from ras_commander.geom import _fast_mesh_engine
from ras_commander.geom.GeomMeshEngine import FastMeshNotFoundError

AREA = "2D Interior Area"
TEST_ENGINE = "test-mesh-engine"


@pytest.fixture(scope="module")
def muncie_source(tmp_path_factory):
    root = tmp_path_factory.mktemp("muncie_src")
    return Path(RasExamples.extract_project("Muncie", output_path=root))


@pytest.fixture
def muncie(muncie_source, tmp_path):
    """A disposable copy of Muncie per test."""
    dest = tmp_path / "Muncie"
    shutil.copytree(muncie_source, dest)
    return dest


@pytest.fixture
def test_engine():
    """Register a mesh-family engine that uses the real fingerprint function."""
    identity = {"version": "1.0.0", "git_commit": "abc123", "executable_sha256": None}
    spec = EngineSpec(
        name=TEST_ENGINE, family="mesh", status="experimental",
        description="test registration", validator=lambda project, **kw: None,
        fingerprint=_mesh_fingerprint, version_probe=lambda engine_path=None: dict(identity))
    RasEngineQualification.register_engine(spec)
    try:
        yield identity
    finally:
        RasEngineQualification.unregister_engine(TEST_ENGINE)


def _perturbed_copy(hdf: Path, dest: Path) -> Path:
    shutil.copy2(hdf, dest)
    with h5py.File(dest, "r+") as f:
        ds = f[f"Geometry/2D Flow Areas/{AREA}/Cells Center Coordinate"]
        values = ds[()]
        values[3, 0] = np.nextafter(values[3, 0], np.inf)
        ds[...] = values
    return dest


def _report(project: Path, engine: str, equivalent: bool, tables, identity) -> EngineQualificationReport:
    with h5py.File(project / "Muncie.g02.hdf", "r") as f:
        cells = int(f["Geometry/2D Flow Areas/Attributes"]["Cell Count"][0])
    return EngineQualificationReport(
        engine=engine, family="mesh", scope="g02",
        config={"profile": "hec701-exact", "repair": False, "seeds": "stored"},
        project_folder=str(project), project_file="Muncie.prj", equivalent=equivalent,
        status="equivalent" if equivalent else "not_equivalent",
        engine_identity={k: identity[k] for k in ("version", "git_commit", "executable_sha256")},
        reference={"hecras_version": "7.0.1", "method": "GeomPreprocessor.run_geometry_preprocessor",
                   "plan": "03"},
        fingerprints=_mesh_fingerprint(project / "Muncie.prj", "g02"), tables=tables,
        checks={"mesh_tables": {"passed": equivalent}}, areas=[{"name": AREA, "real_cells": cells}],
        source_unchanged=True, created_utc="2026-12-01T00:00:00+00:00", ras_commander_version="test")


# -- comparison ---------------------------------------------------------------

def test_compare_identical_geometry_hdf(muncie):
    hdf = muncie / "Muncie.g02.hdf"
    tables = RasEngineQualification.compare_mesh_tables(hdf, hdf)
    assert list(tables["table"]) == list(MESH_TABLES)
    assert (tables["status"] == "identical").all()
    assert (tables["area"] == AREA).all()


def test_compare_reports_one_changed_value(muncie, tmp_path):
    hdf = muncie / "Muncie.g02.hdf"
    candidate = _perturbed_copy(hdf, tmp_path / "candidate.hdf")
    tables = RasEngineQualification.compare_mesh_tables(hdf, candidate).set_index("table")
    row = tables.loc["Cells Center Coordinate"]
    assert row["status"] == "value_mismatch"
    assert row["differing_elements"] == 1
    assert row["differing_rows"] == 1
    assert row["first_differing_row"] == 3
    assert 0 < row["max_abs_difference"] < 1e-6
    assert (tables.drop(index="Cells Center Coordinate")["status"] == "identical").all()


# -- registry and resolution ---------------------------------------------------

def test_registry_lists_builtin_engines_and_keeps_defaults():
    engines = RasEngineQualification.registered_engines().set_index("engine")
    assert {"fast-mesh", "fast-hdf", "fast-map", "fast-dss",
            "fast-preprocess", "fast-unsteady"} <= set(engines.index)
    assert engines.loc["fast-mesh", "has_equivalence_check"]
    assert not engines.loc["fast-mesh", "platform_default"]
    assert engines.loc["fast-hdf", "platform_default"]
    assert engines.loc["fast-mesh", "status"] == "optional"
    assert engines.loc["fast-preprocess", "status"] == "optional"
    assert engines.loc["fast-unsteady", "status"] == "experimental"
    assert not engines.loc[["fast-preprocess", "fast-unsteady"], "platform_default"].any()
    assert not engines.loc[["fast-preprocess", "fast-unsteady"], "has_equivalence_check"].any()


@pytest.mark.parametrize("engine", ["fast-hdf", "fast-map", "fast-dss",
                                    "fast-preprocess", "fast-unsteady"])
def test_engines_without_a_check_are_stubs(engine):
    with pytest.raises(NotImplementedError, match="no per-project equivalence check"):
        RasEngineQualification.validate(engine, ".")


def test_platform_default_and_native_resolution(muncie, monkeypatch):
    from ras_commander.dss import _backend

    assert RasEngineQualification.resolve_engine(muncie, "hdf")["engine"] == "fast-hdf"
    for ready, engine in ((True, "fast-dss"), (False, "java")):
        monkeypatch.setattr(_backend, "native_default_ready", lambda ready=ready: (ready, "why"))
        assert RasEngineQualification.resolve_engine(muncie, "dss") == {
            "engine": engine, "reason": "RasDss automatic default: why"}
    mesh = RasEngineQualification.resolve_engine(
        muncie, "mesh", scope="02", config={"profile": "hec701-exact", "repair": False, "seeds": "stored"})
    assert mesh == {"engine": "native", "reason": "no fast-mesh approval"}
    with pytest.raises(ValueError):
        RasEngineQualification.register_engine(EngineSpec(name="x", family="nope"))


def test_auto_without_approval_resolves_native(muncie):
    assert GeomMeshEngine.resolve_mesh_engine("02", project=muncie)["engine"] == "native"
    assert GeomMeshEngine.resolve_mesh_engine("02", engine="native", project=muncie)["engine"] == "native"
    ras2025 = GeomMeshEngine.resolve_mesh_engine("02", profile="ras2025-exact", project=muncie)
    assert ras2025["engine"] == "native"


# -- approvals -----------------------------------------------------------------

def test_approval_round_trip_and_fingerprint_invalidation(muncie, test_engine):
    hdf = muncie / "Muncie.g02.hdf"
    report = _report(muncie, TEST_ENGINE, True,
                     RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine)
    saved = report.approve(user="qualifier", note="round trip")
    assert saved.valid and saved.record["approved_by"] == "qualifier"
    store = json.loads((muncie / ".ras-commander" / "engine_approvals.json").read_text())
    assert store["schema"] == "ras-commander-engine-approvals/v1"
    record = store["approvals"][0]
    assert record["fingerprints"]["geometry_text"]["path"] == "Muncie.g02"
    assert record["reference"]["hecras_version"] == "7.0.1"
    assert record["report_summary"]["tables_identical"] == 15

    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}
    resolved = RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=config)
    assert resolved["engine"] == TEST_ENGINE
    # A different configuration has no approval.
    other = dict(config, repair=True)
    assert RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=other)["engine"] == "native"

    geometry = muncie / "Muncie.g02"
    original = geometry.read_bytes()
    geometry.write_bytes(original + b"\r\n")
    status = RasEngineQualification.status(muncie, engine=TEST_ENGINE, scope="02")[0]
    assert not status.valid and "geometry_text changed" in status.reasons
    assert RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=config)["engine"] == "native"
    geometry.write_bytes(original)
    assert RasEngineQualification.status(muncie, engine=TEST_ENGINE, scope="02")[0].valid

    with h5py.File(hdf, "r+") as f:
        f.attrs["ras-commander-test"] = 1
    assert "geometry_hdf changed" in RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].reasons

    test_engine["version"] = "1.0.1"
    reasons = RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].reasons
    assert "engine version changed (1.0.0 -> 1.0.1)" in reasons

    listing = RasEngineQualification.list_approvals(muncie)
    assert list(listing["engine"]) == [TEST_ENGINE] and not listing["valid"].iloc[0]

    assert RasEngineQualification.revoke(muncie, engine=TEST_ENGINE, scope="g02") == 1
    assert RasEngineQualification.status(muncie, engine=TEST_ENGINE) == []
    assert RasEngineQualification.list_approvals(muncie).empty


def test_project_file_change_invalidates(muncie, test_engine):
    hdf = muncie / "Muncie.g02.hdf"
    _report(muncie, TEST_ENGINE, True,
            RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
    prj = muncie / "Muncie.prj"
    prj.write_bytes(prj.read_bytes() + b"\r\n")
    assert "project_file changed" in RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].reasons


def test_approve_refuses_non_equivalent_and_changed_inputs(muncie, test_engine, tmp_path):
    hdf = muncie / "Muncie.g02.hdf"
    bad = RasEngineQualification.compare_mesh_tables(hdf, _perturbed_copy(hdf, tmp_path / "c.hdf"))
    with pytest.raises(ValueError, match="not equivalent"):
        _report(muncie, TEST_ENGINE, False, bad, test_engine).approve()

    good = _report(muncie, TEST_ENGINE, True,
                   RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine)
    (muncie / "Muncie.g02").write_bytes((muncie / "Muncie.g02").read_bytes() + b"\r\n")
    with pytest.raises(ValueError, match="inputs changed"):
        good.approve()
    assert not (muncie / ".ras-commander" / "engine_approvals.json").exists()


# -- gap report ----------------------------------------------------------------

def test_gap_report_has_no_project_data_by_default(muncie, test_engine, tmp_path):
    hdf = muncie / "Muncie.g02.hdf"
    tables = RasEngineQualification.compare_mesh_tables(hdf, _perturbed_copy(hdf, tmp_path / "c.hdf"))
    report = _report(muncie, TEST_ENGINE, False, tables, test_engine)
    paths = RasEngineQualification.write_gap_report(report, tmp_path / "gap")
    text = Path(paths["markdown"]).read_text(encoding="utf-8")
    bundle_text = Path(paths["json"]).read_text(encoding="utf-8")
    bundle = json.loads(bundle_text)

    assert bundle["posted"] is False and bundle["contains_project_data"] is False
    assert bundle["mismatching_tables"] == [{
        "area": "area-1", "table": "Cells Center Coordinate", "status": "value_mismatch",
        "reference_shape": tables.loc[0, "reference_shape"],
        "candidate_shape": tables.loc[0, "candidate_shape"],
        "differing_elements": 1, "differing_rows": 1, "first_differing_row": 3}]
    assert bundle["issue"]["new_issue_url"] == "https://github.com/gpt-cmdr/ras-commander-fast-mesh/issues/new"
    assert "Prepare a pull request" in text and "Nothing has been posted" in text

    with h5py.File(hdf, "r") as f:
        xy = f[f"Geometry/2D Flow Areas/{AREA}/Cells Center Coordinate"][:10]
    forbidden = [AREA, "Muncie", str(muncie), str(tmp_path), muncie.name + ".g02"]
    forbidden += [f"{int(v)}" for v in xy.ravel() if abs(v) >= 1000]
    for item in forbidden:
        assert item not in text, item
        assert item not in bundle_text, item
    # The user name may coincide with a fixed product identifier: the CLB Slurm
    # login is "ras-commander", which also appears in the report's repository
    # links and schema IDs. Check it as a standalone token outside the links.
    import re

    user = getpass.getuser()
    if len(user) > 3:
        token = re.compile(rf"(?<![\w-]){re.escape(user)}(?![\w-])")
        for content in (text, bundle_text):
            for link in ("https://github.com/gpt-cmdr/ras-commander-fast-mesh",
                         "https://github.com/gpt-cmdr/ras-commander"):
                content = content.replace(link, "")
            assert not token.search(content), user


def test_gap_report_project_data_is_opt_in(muncie, test_engine, tmp_path):
    hdf = muncie / "Muncie.g02.hdf"
    tables = RasEngineQualification.compare_mesh_tables(hdf, _perturbed_copy(hdf, tmp_path / "c.hdf"))
    report = _report(muncie, TEST_ENGINE, False, tables, test_engine)
    paths = RasEngineQualification.write_gap_report(report, tmp_path / "gap", include_project_data=True)
    bundle = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert bundle["contains_project_data"] is True
    assert bundle["mismatching_tables"][0]["area"] == AREA


# -- engine adapter and build_mesh argument checks -----------------------------

def test_missing_executable_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setenv(_fast_mesh_engine.ENV_VAR, str(tmp_path / "missing.exe"))
    with pytest.raises(FastMeshNotFoundError, match="not found"):
        _fast_mesh_engine.find_executable()
    assert not GeomMeshEngine.is_fast_mesh_available()


def test_mesh_command_contract(tmp_path):
    args = _fast_mesh_engine.mesh_command(tmp_path / "m.g02", tmp_path / "out", profile="hec701-exact",
                                          seeds="generated", repair=True, source_hdf=tmp_path / "m.g02.hdf")
    assert args[:4] == ["mesh", str(tmp_path / "m.g02"), "--profile", "hec701-exact"]
    assert args[args.index("--seeds") + 1] == "generated" and "--repair" in args
    assert args[-2:] == ["--out-dir", str(tmp_path / "out")]
    with pytest.raises(ValueError):
        _fast_mesh_engine.mesh_command(tmp_path / "m.g02", tmp_path / "o", profile="ras2025-exact",
                                       seeds="stored", repair=True, source_hdf=None)
    with pytest.raises(ValueError):
        _fast_mesh_engine.mesh_command(tmp_path / "m.g02", tmp_path / "o", profile="hec701-fast",
                                       seeds="stored", repair=False, source_hdf=None)


def test_build_mesh_rejects_unsafe_destinations(muncie, tmp_path):
    with pytest.raises(ValueError, match="engine must be"):
        GeomMeshEngine.build_mesh("02", tmp_path / "x", engine="rust", project=muncie)
    with pytest.raises(ValueError, match="inside the source"):
        GeomMeshEngine.build_mesh("02", muncie / "nested", project=muncie)
    (tmp_path / "exists").mkdir()
    with pytest.raises(FileExistsError):
        GeomMeshEngine.build_mesh("02", tmp_path / "exists", project=muncie)


def test_validate_mesh_refuses_unqualifiable_profile(muncie):
    with pytest.raises(NotImplementedError, match="no native reference"):
        RasEngineQualification.validate_mesh(muncie, "02", profile="ras2025-exact")


def test_schema_declarations_match_live_frames(muncie):
    from ras_commander.schemas import DATAFRAME_SCHEMAS

    def declared(name):
        return [c["name"] for c in DATAFRAME_SCHEMAS[name]["columns"]]

    hdf = muncie / "Muncie.g02.hdf"
    assert declared("engine_mesh_qualification") == list(
        RasEngineQualification.compare_mesh_tables(hdf, hdf).columns)
    assert declared("engine_registry") == list(RasEngineQualification.registered_engines().columns)
    assert declared("engine_approvals") == list(RasEngineQualification.list_approvals(muncie).columns)


# -- regressions from review ---------------------------------------------------

def test_engine_executable_change_invalidates(muncie, test_engine):
    hdf = muncie / "Muncie.g02.hdf"
    _report(muncie, TEST_ENGINE, True,
            RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
    test_engine["executable_sha256"] = "0" * 64
    assert "engine executable changed" in RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].reasons


def test_record_without_fingerprints_is_invalid(muncie, test_engine):
    hdf = muncie / "Muncie.g02.hdf"
    _report(muncie, TEST_ENGINE, True,
            RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
    store = muncie / ".ras-commander" / "engine_approvals.json"
    data = json.loads(store.read_text())
    data["approvals"][0]["fingerprints"] = {}
    store.write_text(json.dumps(data))
    reasons = RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].reasons
    assert "no input fingerprints recorded" in reasons
    assert "geometry_text not fingerprinted in the approval" in reasons


def test_folder_with_two_projects_uses_the_recorded_prj(muncie, test_engine):
    shutil.copy2(muncie / "Muncie.prj", muncie / "Other.prj")
    shutil.copy2(muncie / "Muncie.g02", muncie / "Other.g02")
    with pytest.raises(ValueError, match="cannot pick one project file"):
        _mesh_fingerprint(muncie, "g02")
    hdf = muncie / "Muncie.g02.hdf"
    report = _report(muncie, TEST_ENGINE, True,
                     RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine)
    assert report.approve().valid
    assert RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].valid


def test_validate_mesh_refuses_workspace_inside_source(muncie):
    with pytest.raises(ValueError, match="outside the source"):
        RasEngineQualification.validate_mesh(muncie, "02", workspace=muncie / "ws")
    assert not (muncie / "ws").exists()


def test_missing_manifest_output_fails_verification(tmp_path):
    manifest = {"outputs": {"geometry_text": {"path": "m.g02", "sha256": "x"}}}
    assert _fast_mesh_engine.verify_outputs(manifest, tmp_path)["geometry_hdf"] is False


def test_reference_version_label_drops_paths():
    from ras_commander.RasEngineQualification import _version_label

    assert _version_label("7.0.1") == "7.0.1"
    # Windows and POSIX path syntax give the same label on any host OS.
    assert _version_label(r"C:\Users\someone\HEC\HEC-RAS\7.0.1\Ras.exe") == "7.0.1"
    assert _version_label("C:/Program Files (x86)/HEC/HEC-RAS/6.6/Ras.exe") == "6.6"
    assert _version_label("/opt/hec/hec-ras/7.0.1/Ras.exe") == "7.0.1"


# -- regressions from PR #919 review (Greptile and CodeRabbit) ----------------

def _add_second_project(muncie: Path, stem: str = "Other") -> Path:
    """Give the Muncie folder a second project whose g02 is a byte copy of Muncie's."""
    for name in ("Muncie.prj", "Muncie.g02", "Muncie.g02.hdf", "Muncie.p03"):
        shutil.copy2(muncie / name, muncie / name.replace("Muncie", stem))
    return muncie / f"{stem}.prj"


def test_approval_applies_only_to_its_own_prj(muncie, test_engine):
    other = _add_second_project(muncie)
    hdf = muncie / "Muncie.g02.hdf"
    _report(muncie, TEST_ENGINE, True,
            RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}

    assert RasEngineQualification.status(muncie / "Muncie.prj", engine=TEST_ENGINE)[0].valid
    # Other.g02 is identical to Muncie.g02, but the approval was made for Muncie.prj.
    assert RasEngineQualification.status(other, engine=TEST_ENGINE) == []
    assert RasEngineQualification.resolve_engine(
        other, "mesh", scope="g02", config=config)["engine"] == "native"
    # A folder with two projects names no single project, so auto cannot use an approval.
    folder = RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=config)
    assert folder["engine"] == "native" and "no single project" in folder["reason"]
    assert RasEngineQualification.resolve_engine(
        muncie / "Muncie.prj", "mesh", scope="g02", config=config)["engine"] == TEST_ENGINE
    # Revoking for Other.prj leaves Muncie's approval in place.
    assert RasEngineQualification.revoke(other, engine=TEST_ENGINE) == 0
    assert RasEngineQualification.status(muncie / "Muncie.prj", engine=TEST_ENGINE)[0].valid
    record = RasEngineQualification.status(muncie / "Muncie.prj", engine=TEST_ENGINE)[0].record
    assert "|Muncie.prj|" in record["id"]  # exact case: see the case-sensitivity tests


def test_geometry_path_and_owner_resolve_together(muncie):
    from ras_commander.geom.GeomMeshEngine import resolve_project_files

    other = _add_second_project(muncie)
    files = resolve_project_files(muncie, muncie / "Other.g02")
    assert files["project_file"].name == "Other.prj" and files["geometry_file"].name == "Other.g02"
    with pytest.raises(ValueError, match="belongs to Other.prj"):
        resolve_project_files(muncie / "Muncie.prj", muncie / "Other.g02")
    with pytest.raises(ValueError, match="cannot pick one project file"):
        resolve_project_files(muncie, "02")
    assert resolve_project_files(other, "02")["geometry_file"].name == "Other.g02"


def test_concurrent_approve_and_revoke_keep_every_change(muncie, test_engine):
    import threading

    hdf = muncie / "Muncie.g02.hdf"
    tables = RasEngineQualification.compare_mesh_tables(hdf, hdf)
    keep = []
    for i in range(6):
        report = _report(muncie, TEST_ENGINE, True, tables, test_engine)
        report.config = dict(report.config, run=i)
        keep.append(report)
    doomed = _report(muncie, TEST_ENGINE, True, tables, test_engine)
    doomed.config = dict(doomed.config, run="doomed")
    doomed.approve()

    errors = []
    barrier = threading.Barrier(len(keep) + 1)

    def approve(report):
        try:
            barrier.wait()
            report.approve()
        except Exception as exc:  # surfaced below
            errors.append(exc)

    def revoke():
        try:
            barrier.wait()
            RasEngineQualification.revoke(muncie / "Muncie.prj", engine=TEST_ENGINE,
                                          scope="g02", config=doomed.config)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=approve, args=(r,)) for r in keep] + [threading.Thread(target=revoke)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    runs = sorted(str(s.config.get("run")) for s in RasEngineQualification.status(muncie, engine=TEST_ENGINE))
    assert runs == sorted(str(i) for i in range(6))


def test_corrupt_store_falls_back_to_native_and_is_not_overwritten(muncie, test_engine):
    store = muncie / ".ras-commander" / "engine_approvals.json"
    store.parent.mkdir()
    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}
    for content in ('{"schema": "ras-commander-engine-approvals/v1", "approv', "[]"):
        store.write_text(content)
        decision = RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=config)
        assert decision["engine"] == "native" and "approval store unusable" in decision["reason"]
        assert GeomMeshEngine.resolve_mesh_engine("02", project=muncie)["engine"] == "native"
        with pytest.raises(ValueError):
            RasEngineQualification.status(muncie, engine=TEST_ENGINE)
        hdf = muncie / "Muncie.g02.hdf"
        with pytest.raises(ValueError):
            _report(muncie, TEST_ENGINE, True,
                    RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
        assert store.read_text() == content


def test_manifest_booleans_must_be_json_booleans(tmp_path):
    from ras_commander.geom._fast_mesh_engine import FastMeshEngineError, read_manifest

    base = {"schema": _fast_mesh_engine.MANIFEST_SCHEMA, "official_equivalent": True}
    for value in ("false", "true", 1):
        (tmp_path / "m.g02.fast-mesh.json").write_text(json.dumps(dict(base, validation_passed=value)))
        with pytest.raises(FastMeshEngineError, match="JSON boolean"):
            read_manifest(tmp_path, "m.g02")
    (tmp_path / "m.g02.fast-mesh.json").write_text(json.dumps(dict(base, validation_passed=False)))
    assert read_manifest(tmp_path, "m.g02")["validation_passed"] is False


def test_verify_outputs_requires_the_returned_file_names(muncie):
    from ras_commander.geom._fast_mesh_engine import sha256_file

    manifest = {"outputs": {
        "geometry_hdf": {"path": r"out\Muncie.g02.hdf", "sha256": sha256_file(muncie / "Muncie.g02.hdf")},
        "geometry_text": {"path": "out/Muncie.g02", "sha256": sha256_file(muncie / "Muncie.g02")}}}
    expected = {"geometry_hdf": "Muncie.g02.hdf", "geometry_text": "Muncie.g02"}
    assert _fast_mesh_engine.verify_outputs(manifest, muncie, expected=expected) == {
        "geometry_hdf": True, "geometry_text": True}
    other = {"geometry_hdf": "Other.g02.hdf", "geometry_text": "Other.g02"}
    assert _fast_mesh_engine.verify_outputs(manifest, muncie, expected=other) == {
        "geometry_hdf": False, "geometry_text": False}


def test_areas_only_with_explicit_fast_mesh(muncie, tmp_path):
    for engine in ("auto", "native"):
        with pytest.raises(ValueError, match="areas is supported only"):
            GeomMeshEngine.build_mesh("02", tmp_path / engine, engine=engine, areas=[AREA],
                                      project=muncie)


def test_native_default_inherits_the_initialized_executable(muncie, monkeypatch):
    from ras_commander import RasPrj, init_ras_project
    from ras_commander.RasPrj import get_ras_exe
    import sys
    from ras_commander.geom.GeomMeshEngine import _inherited_ras_exe

    rasprj_module = sys.modules["ras_commander.RasPrj"]

    exe = get_ras_exe("6.6")
    if exe == "Ras.exe" or not Path(str(exe)).is_file():
        pytest.skip("HEC-RAS 6.6 not installed")
    project = RasPrj()
    init_ras_project(muncie / "Muncie.prj", "6.6", ras_object=project, hide_intro=True)
    assert _inherited_ras_exe(None, project) == str(project.ras_exe_path)
    assert _inherited_ras_exe(project, None) == str(project.ras_exe_path)
    assert _inherited_ras_exe(muncie, None) is None  # a path names no executable
    # No project and no ras_object: the global ras that resolved the files supplies it.
    monkeypatch.setattr(rasprj_module, "ras", project)
    assert _inherited_ras_exe(None, None) == str(project.ras_exe_path)


def test_hec701_profile_requires_a_701_reference():
    from ras_commander.RasEngineQualification import REFERENCE_VERSIONS

    assert REFERENCE_VERSIONS == {"hec701-exact": "7.0.1"}


def test_project_copy_is_writable_and_the_source_stays_read_only(muncie, tmp_path):
    import os
    import stat
    from ras_commander import RasQualification
    from ras_commander.geom.GeomMeshEngine import _copy_project

    targets = [muncie / "Muncie.g02.hdf", muncie / "Muncie.g02", muncie / "Muncie.prj"]
    for path in targets:
        path.chmod(stat.S_IREAD)
    before = RasQualification.project_tree_fingerprint(muncie)
    try:
        _copy_project(muncie, tmp_path / "copy")
        for path in targets:
            assert os.access(tmp_path / "copy" / path.name, os.W_OK), path.name
            assert not os.access(path, os.W_OK), f"source {path.name} was made writable"
        assert RasQualification.project_tree_fingerprint(muncie) == before
    finally:
        for path in targets:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)


# -- regressions from PR #926 CodeRabbit review -------------------------------

def test_non_object_manifest_is_a_typed_error(tmp_path):
    from ras_commander.geom._fast_mesh_engine import FastMeshEngineError, read_manifest

    schema = _fast_mesh_engine.MANIFEST_SCHEMA
    for payload in ([], "text", {"schema": schema, "outputs": []},
                    {"schema": schema, "areas": {}}, {"schema": schema, "areas": [[]]}):
        (tmp_path / "m.g02.fast-mesh.json").write_text(json.dumps(payload))
        with pytest.raises(FastMeshEngineError) as raised:
            read_manifest(tmp_path, "m.g02")
        assert raised.value.code == "incompatible"
    assert _fast_mesh_engine.verify_outputs({"outputs": []}, tmp_path) == {
        "geometry_hdf": False, "geometry_text": False}
    assert _fast_mesh_engine.verify_outputs([], tmp_path) == {
        "geometry_hdf": False, "geometry_text": False}


def test_project_file_case_variants_match_only_the_same_file(tmp_path):
    from ras_commander.RasEngineQualification import _same_project_file

    (tmp_path / "Model.prj").write_text("Proj Title=Model\n")
    assert _same_project_file(tmp_path, "Model.prj", "Model.prj")
    assert not _same_project_file(tmp_path, "Model.prj", "Other.prj")
    assert not _same_project_file(tmp_path, "Model.prj", None)
    if (tmp_path / "model.prj").exists():  # case-insensitive volume: one file
        assert _same_project_file(tmp_path, "Model.prj", "model.prj")
    else:  # case-sensitive volume: model.prj is a different (here absent) project
        assert not _same_project_file(tmp_path, "Model.prj", "model.prj")


def test_case_distinct_projects_stay_separate_on_case_sensitive_filesystems(tmp_path):
    from ras_commander.RasEngineQualification import _record_id, _same_project_file

    (tmp_path / "Model.prj").write_text("Proj Title=A\n")
    (tmp_path / "model.prj").write_text("Proj Title=B\n")
    if (tmp_path / "Model.prj").read_text() == (tmp_path / "model.prj").read_text():
        pytest.skip("case-insensitive filesystem: Model.prj and model.prj are one file")
    assert not _same_project_file(tmp_path, "Model.prj", "model.prj")
    assert _record_id("fast-mesh", "g02", {}, "Model.prj") != _record_id("fast-mesh", "g02", {}, "model.prj")


@pytest.mark.parametrize("record_patch", [
    {"fingerprints": ["geometry_text"]},
    {"fingerprints": {"geometry_text": "abc"}},
    {"fingerprints": {"geometry_text": {"sha256": 1}}},
    {"config": []},
    {"scope": 2},
    {"project_file": ["Muncie.prj"]},
])
def test_malformed_record_means_native_and_is_never_rewritten(muncie, test_engine, record_patch):
    hdf = muncie / "Muncie.g02.hdf"
    tables = RasEngineQualification.compare_mesh_tables(hdf, hdf)
    _report(muncie, TEST_ENGINE, True, tables, test_engine).approve()
    store = muncie / ".ras-commander" / "engine_approvals.json"
    data = json.loads(store.read_text())
    data["approvals"][0].update(record_patch)
    store.write_text(json.dumps(data))
    content = store.read_text()

    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}
    decision = RasEngineQualification.resolve_engine(muncie, "mesh", scope="g02", config=config)
    assert decision["engine"] == "native" and "approval store unusable" in decision["reason"]
    with pytest.raises(ValueError, match="not ras-commander-engine-approvals/v1"):
        RasEngineQualification.status(muncie, engine=TEST_ENGINE)
    with pytest.raises(ValueError):
        _report(muncie, TEST_ENGINE, True, tables, test_engine).approve()
    with pytest.raises(ValueError):
        RasEngineQualification.revoke(muncie, engine=TEST_ENGINE)
    assert store.read_text() == content


def test_approval_needs_a_registered_identity_check(muncie, test_engine):
    hdf = muncie / "Muncie.g02.hdf"
    _report(muncie, TEST_ENGINE, True,
            RasEngineQualification.compare_mesh_tables(hdf, hdf), test_engine).approve()
    assert RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0].valid
    # Re-register the same engine with the same fingerprint function but no version probe.
    RasEngineQualification.register_engine(EngineSpec(
        name=TEST_ENGINE, family="mesh", validator=lambda project, **kw: None,
        fingerprint=_mesh_fingerprint, version_probe=None), replace=True)
    status = RasEngineQualification.status(muncie, engine=TEST_ENGINE)[0]
    assert not status.valid
    assert any("cannot check engine identity" in reason for reason in status.reasons)
    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}
    assert RasEngineQualification.resolve_engine(
        muncie, "mesh", scope="g02", config=config)["engine"] == "native"


def _case_sensitive(folder: Path) -> bool:
    probe = folder / "CaseProbe.tmp"
    probe.write_text("x")
    try:
        return not (folder / "caseprobe.tmp").exists()
    finally:
        probe.unlink()


def test_case_distinct_projects_keep_separate_approvals_end_to_end(tmp_path, test_engine):
    """Model.prj and model.prj in one folder: an approval for one never applies to the other."""
    if not _case_sensitive(tmp_path):
        pytest.skip("case-insensitive filesystem: Model.prj and model.prj are one file")
    for stem, title in (("Model", "upper"), ("model", "lower")):
        (tmp_path / f"{stem}.prj").write_text(f"Proj Title={title}\nGeom File=g02\n")
        (tmp_path / f"{stem}.g02").write_text(f"Geom Title={title}\n")
    upper, lower = tmp_path / "Model.prj", tmp_path / "model.prj"
    config = {"profile": "hec701-exact", "repair": False, "seeds": "stored"}
    EngineQualificationReport(
        engine=TEST_ENGINE, family="mesh", scope="g02", config=config,
        project_folder=str(tmp_path), project_file="Model.prj", equivalent=True,
        status="equivalent",
        engine_identity={k: test_engine[k] for k in ("version", "git_commit", "executable_sha256")},
        reference={"hecras_version": "7.0.1"},
        fingerprints=_mesh_fingerprint(upper, "g02"),
    ).approve(user="qualifier")

    # The approved project resolves to the approved engine (positive control).
    assert RasEngineQualification.status(upper, engine=TEST_ENGINE)[0].valid
    assert RasEngineQualification.resolve_engine(
        upper, "mesh", scope="g02", config=config)["engine"] == TEST_ENGINE
    # The case-distinct project has no approval, so status is empty and auto resolution is native.
    assert RasEngineQualification.status(lower, engine=TEST_ENGINE) == []
    decision = RasEngineQualification.resolve_engine(lower, "mesh", scope="g02", config=config)
    assert decision["engine"] == "native" and f"no {TEST_ENGINE} approval" in decision["reason"]
    # Revoking for model.prj removes nothing and leaves Model.prj's approval valid.
    assert RasEngineQualification.revoke(lower, engine=TEST_ENGINE) == 0
    remaining = RasEngineQualification.status(upper, engine=TEST_ENGINE)
    assert len(remaining) == 1 and remaining[0].valid
    assert remaining[0].record["project_file"] == "Model.prj"
    # A folder holding both projects names no single project, so auto stays native.
    assert RasEngineQualification.resolve_engine(
        tmp_path, "mesh", scope="g02", config=config)["engine"] == "native"


@pytest.mark.parametrize("bad_threads", [0, -1, -8, True, False, 1.5, "4"])
def test_build_mesh_rejects_invalid_threads(muncie, tmp_path, bad_threads):
    with pytest.raises(ValueError, match="threads must be a positive integer"):
        GeomMeshEngine.build_mesh("02", tmp_path / "bad", engine="fast-mesh",
                                  project=muncie, threads=bad_threads)


def test_build_mesh_rejects_threads_with_native_engine(muncie, tmp_path):
    with pytest.raises(ValueError, match="threads is supported only with the fast-mesh engine"):
        GeomMeshEngine.build_mesh("02", tmp_path / "native", engine="native",
                                  project=muncie, threads=4)


def test_fast_mesh_run_env_overrides_isolated_to_subprocess(tmp_path, monkeypatch):
    import os
    import subprocess

    fake_exe = tmp_path / "ras-commander-fast-mesh.exe"
    fake_exe.write_bytes(b"fake")
    captured = []

    def fake_run(command, **kwargs):
        captured.append(kwargs.get("env"))
        return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(_fast_mesh_engine.subprocess, "run", fake_run)

    # Case 1: unset in parent env -> set in subprocess only, parent untouched.
    monkeypatch.delenv("FAST_MESH_THREADS", raising=False)
    _fast_mesh_engine.run(["--version"], engine_path=fake_exe,
                          env_overrides={"FAST_MESH_THREADS": "2"})
    assert captured[-1] is not None
    assert captured[-1]["FAST_MESH_THREADS"] == "2"
    assert "FAST_MESH_THREADS" not in os.environ

    # Case 2: already set in parent env -> overridden in subprocess only, parent restored/untouched.
    monkeypatch.setenv("FAST_MESH_THREADS", "8")
    _fast_mesh_engine.run(["--version"], engine_path=fake_exe,
                          env_overrides={"FAST_MESH_THREADS": "2"})
    assert captured[-1] is not None
    assert captured[-1]["FAST_MESH_THREADS"] == "2"
    assert os.environ["FAST_MESH_THREADS"] == "8"

    # Case 3: env_overrides=None -> passes env=None (inherits parent environment as-is).
    _fast_mesh_engine.run(["--version"], engine_path=fake_exe, env_overrides=None)
    assert captured[-1] is None


def test_build_mesh_threads_passed_only_to_fast_mesh_subprocess(muncie, tmp_path, monkeypatch):
    import os
    import sys

    geom_module = sys.modules["ras_commander.geom.GeomMeshEngine"]
    fake_exe = tmp_path / "ras-commander-fast-mesh.exe"
    fake_exe.write_bytes(b"fake")
    fake_info = {
        "engine": "fast-mesh",
        "version": "0.1.1",
        "git_commit": "abcdef0",
        "hdf5_feature": True,
        "executable": str(fake_exe),
        "executable_sha256": "0" * 64,
        "capabilities": {},
    }
    recorded_env_overrides = []

    def fake_run(args, *, engine_path=None, timeout=None, what="fast-mesh", env_overrides=None):
        recorded_env_overrides.append(env_overrides)
        return None

    monkeypatch.delenv("FAST_MESH_THREADS", raising=False)
    monkeypatch.setattr(_fast_mesh_engine, "engine_info", lambda _p=None: dict(fake_info))
    monkeypatch.setattr(_fast_mesh_engine, "executable_digest", lambda _p: fake_info["executable_sha256"])
    monkeypatch.setattr(_fast_mesh_engine, "run", fake_run)
    monkeypatch.setattr(
        _fast_mesh_engine,
        "read_manifest",
        lambda _d, _g: {"schema": _fast_mesh_engine.MANIFEST_SCHEMA, "validation_passed": True, "label": "ok"},
    )
    monkeypatch.setattr(
        _fast_mesh_engine,
        "verify_outputs",
        lambda _m, _d, expected=None: {"geometry_hdf": True, "geometry_text": True},
    )

    with pytest.warns(geom_module.ExperimentalEngineWarning):
        GeomMeshEngine.build_mesh("02", tmp_path / "out_t2", engine="fast-mesh",
                                  project=muncie, engine_path=fake_exe, threads=2)
    assert recorded_env_overrides[-1] == {"FAST_MESH_THREADS": "2"}
    assert "FAST_MESH_THREADS" not in os.environ

    with pytest.warns(geom_module.ExperimentalEngineWarning):
        GeomMeshEngine.build_mesh("02", tmp_path / "out_default", engine="fast-mesh",
                                  project=muncie, engine_path=fake_exe)
    assert recorded_env_overrides[-1] is None

    # engine="auto" falling back to native ignores threads without raising.
    native_called = []
    monkeypatch.setattr(
        geom_module,
        "_build_native",
        lambda files, dest, **kw: native_called.append(dest) or "native-sentinel",
    )
    res = GeomMeshEngine.build_mesh("02", tmp_path / "out_auto_native", engine="auto",
                                    project=muncie, threads=2)
    assert res == "native-sentinel" and native_called == [tmp_path / "out_auto_native"]
