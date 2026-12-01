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


@pytest.mark.parametrize("engine", ["fast-hdf", "fast-map", "fast-dss",
                                    "fast-preprocess", "fast-unsteady"])
def test_engines_without_a_check_are_stubs(engine):
    with pytest.raises(NotImplementedError, match="no per-project equivalence check"):
        RasEngineQualification.validate(engine, ".")


def test_platform_default_and_native_resolution(muncie):
    assert RasEngineQualification.resolve_engine(muncie, "hdf")["engine"] == "fast-hdf"
    assert RasEngineQualification.resolve_engine(muncie, "dss")["engine"] == "java"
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
    user = getpass.getuser()
    if len(user) > 3:
        forbidden.append(user)
    for item in forbidden:
        assert item not in text, item
        assert item not in bundle_text, item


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
    assert _version_label(r"C:\Users\someone\HEC\HEC-RAS\7.0.1\Ras.exe") == "7.0.1"
