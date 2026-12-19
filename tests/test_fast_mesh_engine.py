"""fast-mesh engine runs and HEC-RAS 7.0.1 qualification on real RasExamples projects.

Skips cleanly unless the ``ras-commander-fast-mesh`` executable
resolves (installed wheel, ``RAS_COMMANDER_FAST_MESH_EXE`` or ``PATH``). The
qualification tests also need HEC-RAS 7.0.1, which runs only through
ras-commander (``GeomPreprocessor``) on staged copies.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ras_commander import (
    ExperimentalEngineWarning,
    GeomMeshEngine,
    RasEngineQualification,
    RasExamples,
    RasQualification,
    get_ras_exe,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GeomMeshEngine.is_fast_mesh_available(),
                       reason="fast-mesh executable not installed"),
]


def _hecras_701_available() -> bool:
    exe = get_ras_exe("7.0.1")
    return exe != "Ras.exe" and Path(str(exe)).is_file()


requires_hecras_701 = pytest.mark.skipif(not _hecras_701_available(),
                                         reason="HEC-RAS 7.0.1 not installed")


def _modify_executable(path: Path) -> None:
    """Change an engine executable's bytes, as an install update would.

    Windows can hold a just-executed .exe open for a moment, so retry briefly.
    """
    import time

    for attempt in range(50):
        try:
            with path.open("ab") as stream:
                stream.write(b"\0")
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.2)


@pytest.fixture(scope="module")
def examples(tmp_path_factory):
    root = tmp_path_factory.mktemp("fast_mesh_src")
    return {name: Path(RasExamples.extract_project(name, output_path=root))
            for name in ("Muncie", "BaldEagleCrkMulti2D")}


@pytest.fixture
def workspace():
    # HEC-RAS needs short paths; pytest's tmp_path can be long on Windows.
    import tempfile
    path = Path(tempfile.mkdtemp(prefix="rcfm-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_engine_info_contract():
    info = GeomMeshEngine.get_engine_info()
    assert info["engine"] == "fast-mesh" and info["version"]
    assert info["hdf5_feature"] is True
    profiles = {p["name"]: p for p in info["capabilities"]["commands"]["mesh"]["profiles"]}
    assert profiles["hec701-exact"]["available"] and profiles["hec701-exact"]["official_equivalent"]


def test_explicit_fast_mesh_build_warns_and_keeps_source(examples, workspace):
    source = examples["Muncie"]
    before = RasQualification.project_tree_fingerprint(source)
    with pytest.warns(ExperimentalEngineWarning, match="OPT-IN") as record:
        result = GeomMeshEngine.build_mesh("02", workspace / "Muncie", engine="fast-mesh",
                                           project=source)
    assert not any("EXPERIMENTAL" in str(w.message) for w in record)
    assert result.engine == "fast-mesh" and result.requested_engine == "fast-mesh"
    assert result.manifest["profile"] == "hec701-exact"
    assert result.manifest["official_equivalent"] is True
    assert result.geometry_hdf.is_file() and result.geometry_file.is_file()
    assert "executable" not in result.engine_details
    assert RasQualification.project_tree_fingerprint(source) == before


def test_explicit_fast_mesh_build_with_threads_does_not_leak_env(examples, workspace, monkeypatch):
    import os

    source = examples["Muncie"]
    before = RasQualification.project_tree_fingerprint(source)
    monkeypatch.delenv("FAST_MESH_THREADS", raising=False)
    with pytest.warns(ExperimentalEngineWarning, match="OPT-IN"):
        result = GeomMeshEngine.build_mesh("02", workspace / "Muncie_t2", engine="fast-mesh",
                                           project=source, threads=2)
    assert "FAST_MESH_THREADS" not in os.environ
    assert result.engine == "fast-mesh"
    assert result.manifest["official_equivalent"] is True
    assert result.geometry_hdf.is_file() and result.geometry_file.is_file()
    assert RasQualification.project_tree_fingerprint(source) == before


@pytest.mark.real_ras
@pytest.mark.destructive_copy
@requires_hecras_701
@pytest.mark.parametrize("project_name, geometry", [("Muncie", "02"), ("BaldEagleCrkMulti2D", "10")])
def test_validate_approve_and_auto(examples, workspace, project_name, geometry):
    project = workspace / project_name
    shutil.copytree(examples[project_name], project)

    report = RasEngineQualification.validate_mesh(project, geometry, workspace=workspace / "ws")
    assert report.status == "equivalent", report.to_dict()
    assert report.summary()["tables_identical"] == report.summary()["tables_compared"] >= 15
    assert report.source_unchanged is True
    assert report.gap_report is None
    assert Path(report.report_path).is_file()

    assert GeomMeshEngine.resolve_mesh_engine(geometry, project=project)["engine"] == "native"
    report.approve(note="test")
    assert GeomMeshEngine.resolve_mesh_engine(geometry, project=project)["engine"] == "fast-mesh"

    with pytest.warns(ExperimentalEngineWarning):
        auto = GeomMeshEngine.build_mesh(geometry, workspace / "auto" / project_name,
                                         engine="auto", project=project)
    assert auto.engine == "fast-mesh" and auto.requested_engine == "auto"

    geometry_file = next(project.glob(f"*.g{int(geometry):02d}"))
    geometry_file.write_bytes(geometry_file.read_bytes() + b"\r\n")
    assert GeomMeshEngine.resolve_mesh_engine(geometry, project=project)["engine"] == "native"


@pytest.mark.real_ras
@pytest.mark.destructive_copy
@requires_hecras_701
def test_non_701_reference_cannot_qualify_hec701_exact(examples, workspace):
    if get_ras_exe("6.6") == "Ras.exe":
        pytest.skip("HEC-RAS 6.6 not installed")
    project = workspace / "Muncie"
    shutil.copytree(examples["Muncie"], project)
    report = RasEngineQualification.validate_mesh(project, "02", hecras_version="6.6",
                                                  workspace=workspace / "ws")
    assert report.status == "reference_not_qualifying" and not report.equivalent
    assert report.checks["reference_version"] == {"passed": False, "required": "7.0.1", "value": "6.6"}
    assert report.gap_report is None  # not an engine gap
    with pytest.raises(ValueError, match="not equivalent"):
        report.approve()


@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.failure_injection
@requires_hecras_701
def test_comparison_failure_still_checks_source_cleans_up_and_reports(examples, workspace, monkeypatch):
    project = workspace / "Muncie"
    shutil.copytree(examples["Muncie"], project)

    def unreadable(reference_hdf, candidate_hdf):
        raise OSError("unable to open file (file signature not found)")

    # Injected failure: the candidate geometry HDF cannot be read.
    monkeypatch.setattr(RasEngineQualification, "compare_mesh_tables", staticmethod(unreadable))
    report = RasEngineQualification.validate_mesh(project, "02", workspace=workspace / "ws")
    assert report.status == "comparison_failed" and not report.equivalent
    assert report.checks["mesh_comparison"]["passed"] is False
    assert report.source_unchanged is True
    work = Path(report.workspace)
    assert not (work / "native").exists() and not (work / "fast-mesh").exists()
    assert Path(report.report_path).is_file() and report.gap_report is not None


@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.failure_injection
@requires_hecras_701
def test_engine_swapped_during_validation_is_not_credited(examples, workspace, monkeypatch):
    import sys

    info = GeomMeshEngine.get_engine_info()
    engine_dir = workspace / "engine"
    engine_dir.mkdir()
    for path in Path(info["executable"]).parent.glob("*"):
        if path.is_file() and path.suffix.lower() in (".exe", ".sha256"):
            shutil.copy2(path, engine_dir / path.name)
    pinned = engine_dir / Path(info["executable"]).name
    project = workspace / "Muncie"
    shutil.copytree(examples["Muncie"], project)

    module = sys.modules["ras_commander.geom.GeomMeshEngine"]
    original = module._build_native

    def native_then_swap(*args, **kwargs):
        result = original(*args, **kwargs)
        # Injected change: another build replaces the pinned executable mid-validation.
        _modify_executable(pinned)
        return result

    monkeypatch.setattr(module, "_build_native", native_then_swap)
    report = RasEngineQualification.validate_mesh(project, "02", engine_path=pinned,
                                                  workspace=workspace / "ws")
    assert report.status == "engine_changed" and not report.equivalent
    assert report.checks["engine_identity"] == {"passed": False, "changed": ["executable_sha256"]}
    assert report.gap_report is None
    with pytest.raises(ValueError, match="not equivalent"):
        report.approve(engine_path=pinned)


@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.failure_injection
@requires_hecras_701
@pytest.mark.parametrize("change", ["modified", "unreadable"])
def test_auto_runs_only_the_approved_build(examples, workspace, monkeypatch, change):
    """An install update, or an unreadable executable, between the approval check and
    launch falls back to native."""
    import sys
    from ras_commander import EngineQualificationReport
    from ras_commander.RasEngineQualification import _mesh_fingerprint

    info = GeomMeshEngine.get_engine_info()
    engine_dir = workspace / "engine"
    engine_dir.mkdir()
    for path in Path(info["executable"]).parent.glob("*.exe"):
        shutil.copy2(path, engine_dir / path.name)
    pinned = engine_dir / Path(info["executable"]).name
    identity = GeomMeshEngine.get_engine_info(pinned)
    project = workspace / "Muncie"
    shutil.copytree(examples["Muncie"], project)
    # An approval for exactly this build (the qualification itself is covered above).
    EngineQualificationReport(
        engine="fast-mesh", family="mesh", scope="g02",
        config={"profile": "hec701-exact", "repair": False, "seeds": "stored"},
        project_folder=str(project.resolve()), project_file="Muncie.prj",
        equivalent=True, status="equivalent",
        engine_identity={k: identity[k] for k in ("version", "git_commit", "executable_sha256")},
        reference={"hecras_version": "7.0.1"},
        fingerprints=_mesh_fingerprint(project / "Muncie.prj", "g02"),
    ).approve(engine_path=pinned)
    assert GeomMeshEngine.resolve_mesh_engine("02", project=project,
                                              engine_path=pinned)["engine"] == "fast-mesh"

    module = sys.modules["ras_commander.geom.GeomMeshEngine"]
    engine_module = sys.modules["ras_commander.geom._fast_mesh_engine"]
    original = module.GeomMeshEngine.resolve_mesh_engine

    def resolve_then_update(*args, **kwargs):
        decision = original(*args, **kwargs)
        if change == "modified":
            # Injected install update right after the approval check.
            _modify_executable(pinned)
        else:
            # Injected unreadable executable (removed, locked or permission-denied).
            def unreadable(path):
                raise PermissionError(13, "Permission denied", str(path))

            monkeypatch.setattr(engine_module, "sha256_file", unreadable)
        return decision

    monkeypatch.setattr(module.GeomMeshEngine, "resolve_mesh_engine", staticmethod(resolve_then_update))
    result = GeomMeshEngine.build_mesh("02", workspace / "out", engine="auto", project=project,
                                       engine_path=pinned, hecras_version="7.0.1")
    assert result.engine == "native"
    expected = "executable_sha256" if change == "modified" else "engine unavailable (io)"
    assert f"approved fast-mesh build changed before launch: {expected}" in result.resolution_reason


def test_unreadable_executable_is_a_typed_engine_error(monkeypatch):
    import sys

    engine_module = sys.modules["ras_commander.geom._fast_mesh_engine"]

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(engine_module, "sha256_file", unreadable)
    with pytest.raises(engine_module.FastMeshEngineError) as raised:
        GeomMeshEngine.get_engine_info()
    assert raised.value.code == "io"