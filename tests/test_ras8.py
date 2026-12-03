"""Tests for the experimental Ras8 layer.

No public Ras8 example project is retained in the repository, so the
project tests build the folder layout and ``.ras`` XML read from the
0.1.0.2089 Alpha ``Ras.Layers.Project`` writer. CLI tests check argument
construction. Live tests run only when a Ras8 install is discoverable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ras_commander.ras8 import (
    Ras8Cli,
    Ras8CliError,
    Ras8Install,
    Ras8NotFoundError,
    Ras8Prj,
    init_ras8_project,
)
from ras_commander.schemas import DATAFRAME_SCHEMAS

PROJECT_XML = """<Project>
  <Projection Type="WKT">PROJCS["Test"]</Projection>
  <Description>Two plans</Description>
  <DefaultTerrain>Base Terrain</DefaultTerrain>
  <PlanAssociations>
    <PlanAssociation Plan="Plan A" Geometry="Geom 1" BoundaryCondition="BC 1" />
  </PlanAssociations>
  <GeometryAssociations>
    <GeometryAssociation Geometry="Geom 2" Terrain="Alt Terrain" N_Values="Land Cover" />
  </GeometryAssociations>
</Project>
"""


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def project_folder(tmp_path: Path) -> Path:
    root = tmp_path / "Demo"
    _touch(root / "Demo.ras", PROJECT_XML.encode())
    _touch(root / "Geometries" / "Geom 1.h5")
    _touch(root / "Geometries" / "Geom 2.h5")
    _touch(root / "Plans" / "Plan A.h5")
    _touch(root / "Plans" / "Plan B.h5")
    _touch(root / "Plans" / "Plan A" / "Plan A.r2r.h5")
    _touch(root / "Boundary Conditions" / "BC 1.h5")
    _touch(root / "Results" / "Plan A.h5")
    _touch(root / "Results" / "Plan A (1).h5")
    _touch(root / "Terrains" / "Base Terrain.h5")
    return root


def test_project_xml_and_inventory(project_folder: Path):
    prj = init_ras8_project(project_folder, ras8_exe=None)
    assert prj.initialized
    assert prj.project_name == "Demo"
    assert prj.prj_file == project_folder / "Demo.ras"
    assert prj.projection_type == "WKT"
    assert prj.projection == 'PROJCS["Test"]'
    assert prj.description == "Two plans"
    assert prj.default_terrain == "Base Terrain"

    plans = prj.plan_df.set_index("plan_name")
    assert list(plans.index) == ["Plan A", "Plan B"]
    assert plans.loc["Plan A", "geometry_name"] == "Geom 1"
    assert plans.loc["Plan A", "geometry_file"] == project_folder / "Geometries" / "Geom 1.h5"
    assert plans.loc["Plan A", "boundary_condition_file"] == project_folder / "Boundary Conditions" / "BC 1.h5"
    assert bool(plans.loc["Plan A", "ready_to_run_exists"]) is True
    assert sorted(p.name for p in plans.loc["Plan A", "result_files"]) == ["Plan A (1).h5", "Plan A.h5"]
    # Plan B has the default (empty) association and no run artifacts.
    assert plans.loc["Plan B", "geometry_name"] is None
    assert bool(plans.loc["Plan B", "ready_to_run_exists"]) is False
    assert plans.loc["Plan B", "result_files"] == []

    geoms = prj.geom_df.set_index("geometry_name")
    assert geoms.loc["Geom 1", "terrain_name"] == "Base Terrain"
    assert geoms.loc["Geom 2", "terrain_name"] == "Alt Terrain"
    assert geoms.loc["Geom 2", "n_value_layer_name"] == "Land Cover"

    # Ready-to-run files are reported per plan, not as plan files.
    assert "Plan A.r2r" not in set(prj.files_df["name"])


@pytest.mark.parametrize(
    ("schema", "attr"),
    [("ras8_files", "files_df"), ("ras8_plan_df", "plan_df"), ("ras8_geom_df", "geom_df")],
)
def test_frames_match_schemas(project_folder: Path, schema: str, attr: str):
    frame = getattr(init_ras8_project(project_folder), attr)
    columns = DATAFRAME_SCHEMAS[schema]["columns"]
    assert list(frame.columns) == [c["name"] for c in columns]
    assert [str(d) for d in frame.dtypes] == [c["dtype"] for c in columns]


def test_find_ras8_prj_rules(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        Ras8Prj.find_ras8_prj(tmp_path)
    _touch(tmp_path / "a.ras", b"<Project />")
    assert Ras8Prj.find_ras8_prj(tmp_path).name == "a.ras"
    _touch(tmp_path / "b.ras", b"<Project />")
    with pytest.raises(ValueError):
        Ras8Prj.find_ras8_prj(tmp_path)


def _fake_install(folder: Path) -> Path:
    for name in ("ras.exe", "ras.dll", "migrate.exe"):
        _touch(folder / name)
    return folder


def test_install_discovery_orders_builds_and_rejects_legacy(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("RAS_COMMANDER_RAS8_EXE", raising=False)
    root = tmp_path / "hec-ras-8"
    _fake_install(root / "0.1.0.2889")
    _fake_install(root / "0.1.0.5048")
    _touch(root / "6.6" / "Ras.exe")  # HEC-RAS 6.x layout: no ras.dll / migrate.exe
    installs = Ras8Install.find_installations([root])
    assert list(installs["build"]) == ["0.1.0.5048", "0.1.0.2889"]
    with pytest.raises(Ras8NotFoundError):
        Ras8Install.resolve(root / "6.6" / "Ras.exe")


def test_cli_builds_argument_lists(tmp_path: Path, monkeypatch):
    install = _fake_install(tmp_path / "0.1.0.5048")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    exe = install / "ras.exe"

    Ras8Cli.solve("p.ras", out="out", force=True, core_count=-1, solver="gpu", ras_exe=exe)
    assert calls[-1][1:] == ["solve", "-s", "p.ras", "-o", "out", "-f", "--core-count", "-1", "--solver", "GPU"]

    Ras8Cli.map("r.h5", "depth", "t.h5", 2.0, "d.tif", profile="Max", ras_exe=exe)
    assert calls[-1][1:] == ["map", "-r", "r.h5", "-m", "depth", "-t", "t.h5", "-c", "2.0", "-o", "d.tif", "-p", "Max"]

    Ras8Cli.export_mesh_v6("g.h5", "g.hdf", "2D Area 1", force=True, use_exact=True, ras_exe=exe)
    assert Path(calls[-1][0]).name == "migrate.exe"
    assert calls[-1][1:] == ["exportmesh", "-s", "g.h5", "-d", "g.hdf", "-n", "2D Area 1", "-f", "--use-exact"]

    Ras8Cli.generate_mesh("g.h5", ras_exe=exe)
    assert calls[-1][1:] == ["geometry", "generate-mesh", "g.h5"]

    with pytest.raises(ValueError):
        Ras8Cli.map("r.h5", "depth", "t.h5", 2.0, "d.tif", ras_exe=exe)


def test_cli_raises_on_failure(tmp_path: Path, monkeypatch):
    install = _fake_install(tmp_path / "0.1.0.5048")
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 3, stdout="", stderr="bad source"),
    )
    with pytest.raises(Ras8CliError, match="bad source"):
        Ras8Cli.info("missing.h5", ras_exe=install / "ras.exe")


def _live_install():
    try:
        return Ras8Install.resolve()
    except Ras8NotFoundError:
        return None


@pytest.mark.skipif(_live_install() is None, reason="No Ras8 install found")
def test_live_version_and_help():
    version = Ras8Install.get_version()
    assert version.startswith("0.")
    assert "solve" in Ras8Cli.help()


def test_uninitialized_project_and_ras_object_exe(project_folder: Path, tmp_path: Path, monkeypatch):
    with pytest.raises(RuntimeError):
        Ras8Prj().check_initialized()

    install = _fake_install(tmp_path / "0.1.0.5048")
    ras8 = init_ras8_project(project_folder, ras8_exe=install / "ras.exe")
    assert ras8.ras8_exe_path == install / "ras.exe"

    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kw: calls.append(command) or subprocess.CompletedProcess(command, 0, "", ""),
    )
    Ras8Cli.prepare(ras8.prj_file, ras_object=ras8)
    assert calls[-1] == [str(install / "ras.exe"), "prepare", "-s", str(ras8.prj_file)]
