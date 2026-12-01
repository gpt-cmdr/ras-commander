"""fast-mesh engine runs and HEC-RAS 7.0.1 qualification on real RasExamples projects.

Skips cleanly unless the experimental ``ras-commander-fast-mesh`` executable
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
                       reason="experimental fast-mesh executable not installed"),
]


def _hecras_701_available() -> bool:
    exe = get_ras_exe("7.0.1")
    return exe != "Ras.exe" and Path(str(exe)).is_file()


requires_hecras_701 = pytest.mark.skipif(not _hecras_701_available(),
                                         reason="HEC-RAS 7.0.1 not installed")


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
    with pytest.warns(ExperimentalEngineWarning, match="EXPERIMENTAL"):
        result = GeomMeshEngine.build_mesh("02", workspace / "Muncie", engine="fast-mesh",
                                           project=source)
    assert result.engine == "fast-mesh" and result.requested_engine == "fast-mesh"
    assert result.manifest["profile"] == "hec701-exact"
    assert result.manifest["official_equivalent"] is True
    assert result.geometry_hdf.is_file() and result.geometry_file.is_file()
    assert "executable" not in result.engine_details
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
