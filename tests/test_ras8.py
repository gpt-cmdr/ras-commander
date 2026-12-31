"""Tests for the experimental Ras8 layer.

Offline tests build a project folder shaped like HEC's Ras8 samples (layout
and ``.ras`` XML confirmed on "Culverts Example - Tulsa" and "Tabletop" with
build 0.1.0.5048) and check CLI argument construction. ``test_live_version``
runs when a Ras8 install is discoverable. The end-to-end test extracts a HEC
sample through ``Ras8Examples``, solves it, and maps it; it runs only with
``RAS_COMMANDER_RUN_RAS8_LIVE=1``.
"""

from __future__ import annotations

import inspect
import logging
import os
import subprocess
from pathlib import Path

import pytest

from ras_commander.ras8 import (
    SUPPORTED_BUILD,
    Ras8Cli,
    Ras8CliError,
    Ras8Cmdr,
    Ras8Examples,
    Ras8Install,
    Ras8NotFoundError,
    Ras8Prj,
    init_ras8_project,
)
from ras_commander.schemas import DATAFRAME_SCHEMAS

PROJECT_XML = """<?xml version="1.0" encoding="utf-8"?>
<Project>
  <Projection Type="Local">USC</Projection>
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
    _touch(root / "Demo.vis")
    _touch(root / "Geometries" / "Geom 1.h5")
    _touch(root / "Geometries" / "Geom 2.h5")
    _touch(root / "Plans" / "Plan A.h5")
    _touch(root / "Plans" / "Plan B.h5")
    _touch(root / "Plans" / "Plan A" / "Plan A.r2r.h5")
    _touch(root / "Boundary Conditions" / "BC 1.h5")
    _touch(root / "Results" / "Plan A.h5")
    _touch(root / "Results" / "Plan A (Result).h5")
    _touch(root / "Results" / "Plan A (1).h5")
    _touch(root / "Terrains" / "Base Terrain.h5")
    _touch(root / "Terrains" / "Merged (2).tif")  # terrain input, not a layer
    _touch(root / "Surface Layers" / "Land Cover.h5")
    return root


def _fake_install(folder: Path) -> Path:
    for name in ("ras.exe", "ras.dll", "migrate.exe"):
        _touch(folder / name)
    return folder


# --------------------------------------------------------------- Ras8Prj


def test_project_xml_and_inventory(project_folder: Path, monkeypatch):
    monkeypatch.setenv("RAS_COMMANDER_RAS8_ROOT", str(project_folder / "no-install"))
    monkeypatch.setenv("LOCALAPPDATA", str(project_folder / "no-appdata"))
    ras8 = init_ras8_project(project_folder)
    assert ras8.initialized
    assert ras8.project_name == "Demo"
    assert ras8.prj_file == project_folder / "Demo.ras"
    assert ras8.ras8_exe_path is None
    assert (ras8.projection_type, ras8.projection) == ("Local", "USC")
    assert ras8.description == "Two plans"
    assert ras8.default_terrain == "Base Terrain"

    plans = ras8.plan_df.set_index("plan_name")
    assert list(plans.index) == ["Plan A", "Plan B"]
    assert plans.loc["Plan A", "geometry_name"] == "Geom 1"
    assert plans.loc["Plan A", "geometry_file"] == project_folder / "Geometries" / "Geom 1.h5"
    assert plans.loc["Plan A", "boundary_condition_file"] == project_folder / "Boundary Conditions" / "BC 1.h5"
    assert bool(plans.loc["Plan A", "ready_to_run_exists"]) is True
    assert sorted(p.name for p in plans.loc["Plan A", "result_files"]) == [
        "Plan A (1).h5", "Plan A (Result).h5", "Plan A.h5",
    ]
    assert plans.loc["Plan B", "geometry_name"] is None
    assert bool(plans.loc["Plan B", "ready_to_run_exists"]) is False
    assert plans.loc["Plan B", "result_files"] == []

    geoms = ras8.geom_df.set_index("geometry_name")
    assert geoms.loc["Geom 1", "terrain_name"] == "Base Terrain"
    assert geoms.loc["Geom 2", "terrain_name"] == "Alt Terrain"
    assert geoms.loc["Geom 2", "n_value_layer_name"] == "Land Cover"

    files = ras8.files_df
    assert "Merged (2)" not in set(files["name"])
    assert "Plan A.r2r" not in set(files["name"])
    assert set(files.loc[files["kind"] == "surface_layer", "name"]) == {"Land Cover"}


def test_reused_project_object_keeps_nothing_from_the_previous_project(project_folder: Path, tmp_path: Path):
    ras8 = init_ras8_project(project_folder)
    assert ras8.description and ras8.projection and ras8.default_terrain  # something to leak
    bare = tmp_path / "Bare"
    _touch(bare / "Bare.ras", b"<Project />")
    _touch(bare / "Geometries" / "G.h5")

    reused = init_ras8_project(bare, ras_object=ras8)
    fresh = init_ras8_project(bare)
    assert reused is ras8
    assert set(vars(reused)) == set(vars(fresh))
    for name, expected in vars(fresh).items():  # every attribute, so a new one is covered
        actual = getattr(reused, name)
        if name.endswith("_df"):
            assert actual.equals(expected), name
        else:
            assert actual == expected, name
    assert reused.description is None and reused.projection_type is None and reused.projection is None
    assert reused.default_terrain is None
    assert reused.geom_df.loc[0, "terrain_name"] is None  # the old default terrain is not applied


def test_refresh_drops_elements_removed_from_the_project_file(project_folder: Path):
    ras8 = init_ras8_project(project_folder)
    ras8.prj_file.write_text("<Project />", encoding="utf-8")
    ras8.refresh()
    assert (ras8.description, ras8.projection_type, ras8.projection, ras8.default_terrain) == (None,) * 4
    assert ras8.plan_associations == {} and ras8.geometry_associations == {}

    ras8.prj_file.write_text("not xml", encoding="utf-8")
    with pytest.raises(Exception, match="syntax error"):
        init_ras8_project(project_folder, ras_object=ras8)
    with pytest.raises(RuntimeError, match="not initialized"):
        ras8.check_initialized()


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
    with pytest.raises(RuntimeError):
        Ras8Prj().check_initialized()


# ----------------------------------------------------------- Ras8Install


def test_install_discovery_prefers_newest_and_rejects_legacy(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.delenv("RAS_COMMANDER_RAS8_EXE", raising=False)
    root = tmp_path / "hec-ras-8"
    _fake_install(root / "0.1.0.2889")
    _fake_install(root / SUPPORTED_BUILD)
    _touch(root / "6.6" / "Ras.exe")  # HEC-RAS 6.x layout: no ras.dll / migrate.exe
    installs = Ras8Install.find_installations([root])
    assert list(installs["build"]) == [SUPPORTED_BUILD, "0.1.0.2889"]
    with pytest.raises(Ras8NotFoundError):
        Ras8Install.resolve(root / "6.6" / "Ras.exe")
    with caplog.at_level(logging.WARNING):
        Ras8Install.resolve(root / "0.1.0.2889")
    assert "not the supported build" in caplog.text


def test_get_version_runs_through_ras8cli(tmp_path: Path, monkeypatch):
    exe = _fake_install(tmp_path / SUPPORTED_BUILD) / "ras.exe"
    calls = []

    def run(args, **kwargs):
        calls.append((list(args), kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=f"ras {SUPPORTED_BUILD}-dev\n", stderr="")

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("get_version bypassed Ras8Cli"))
    monkeypatch.setattr(Ras8Cli, "run", staticmethod(run))
    assert Ras8Install.get_version(exe, timeout=5) == f"{SUPPORTED_BUILD}-dev"
    assert calls == [(["--version"], {"ras_exe": exe, "timeout": 5, "check": False})]


def test_only_the_version_probe_has_a_default_time_limit():
    limited = {}
    for cls in (Ras8Cli, Ras8Cmdr, Ras8Examples, Ras8Install):
        for name, member in inspect.getmembers(cls, inspect.isfunction):
            parameter = inspect.signature(member).parameters.get("timeout")
            if parameter is not None and parameter.default not in (None, inspect.Parameter.empty):
                limited[f"{cls.__name__}.{name}"] = parameter.default
    assert limited == {"Ras8Install.get_version": 60.0}


# --------------------------------------------------------------- Ras8Cli


@pytest.fixture
def fake_run(tmp_path: Path, monkeypatch):
    install = _fake_install(tmp_path / SUPPORTED_BUILD)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return install / "ras.exe", calls


def test_cli_compute_and_map_arguments(fake_run):
    exe, calls = fake_run
    Ras8Cli.plan_solve("p.h5", "out.h5", if_exists="FORCE", core_count=-1, processor="gpu", ras_exe=exe)
    assert calls[-1][1:] == [
        "plan", "solve", "p.h5", "out.h5", "--if-exists", "force", "--core-count", "-1", "--processor", "GPU",
    ]
    Ras8Cli.plan_prepare("p.h5", equation="dwe", time_stepping="implicit", ras_exe=exe)
    assert calls[-1][1:] == ["plan", "prepare", "p.h5", "--equation", "DWE", "--time-stepping", "Implicit"]
    Ras8Cli.project_solve("prj", max_cores=8, gpu_slots=2, ras_exe=exe)
    assert calls[-1][1:] == ["project", "solve", "prj", "--max-cores", "8", "--gpu-slots", "2"]
    Ras8Cli.result_map("r.h5", "depth", "d.tif", profile="max", force=True, ras_exe=exe)
    assert calls[-1][1:] == ["result", "map", "r.h5", "d.tif", "--type", "depth", "-p", "max", "-f"]
    Ras8Cli.result_map("r.h5", "depth", calculation="duration-over", context=0.5, ras_exe=exe)
    assert calls[-1][1:] == ["result", "map", "r.h5", "--type", "depth", "--calculation", "duration-over", "--context", "0.5"]
    with pytest.raises(ValueError):
        Ras8Cli.result_map("r.h5", "depth", profile="max", calculation="max", ras_exe=exe)
    with pytest.raises(ValueError):
        Ras8Cli.plan_solve("p.h5", processor="TPU", ras_exe=exe)


def test_cli_info_authoring_and_migration_arguments(fake_run):
    exe, calls = fake_run
    assert Ras8Cli.project_info("prj", ras_exe=exe) == {"ok": True}
    assert calls[-1][1:] == ["project", "info", "-p", "prj", "--format", "Json"]
    Ras8Cli.list_plans("prj", ras_exe=exe)
    assert calls[-1][1:] == ["project", "list-plan", "prj", "--detailed", "--format", "Json"]
    Ras8Cli.project_create("new/New.ras", "EPSG:2278", ras_exe=exe)
    assert calls[-1][1:] == ["project", "create", "--output", "new/New.ras", "--projection", "EPSG:2278"]
    with pytest.raises(ValueError):
        Ras8Cli.project_add_new("prj", "result", "R", ras_exe=exe)
    Ras8Cli.project_add_new("prj", "BC", "Inflow", ras_exe=exe)
    assert calls[-1][1:] == ["project", "add-new", "-p", "prj", "-t", "boundarycondition", "-n", "Inflow"]
    Ras8Cli.generate_mesh("g.h5", ras_exe=exe)
    assert calls[-1][1:] == ["geometry", "generate-mesh", "g.h5"]
    Ras8Cli.export_mesh_v6("g.h5", "g.hdf", "2D Area 1", force=True, use_exact=True, ras_exe=exe)
    assert Path(calls[-1][0]).name == "migrate.exe"
    assert calls[-1][1:] == ["exportmesh", "-s", "g.h5", "-d", "g.hdf", "-n", "2D Area 1", "-f", "--use-exact"]
    Ras8Cli.migrate_project("m.prj", "out", classic=True, ras_exe=exe)
    assert calls[-1][1:] == ["project", "-s", "m.prj", "-d", "out", "--classic"]
    with pytest.raises(ValueError, match="source"):
        Ras8Cli.migrate_project("m.prj", "out", generate_1d_lines="yes", ras_exe=exe)
    Ras8Cli.migrate_geometry("g.hdf", "g.h5", generate_1d_lines="if-needed", allow_source_modification=True, ras_exe=exe)
    assert calls[-1][1:] == ["geometry", "-s", "g.hdf", "-d", "g.h5", "--generate-1d-lines", "if-needed"]


def test_cli_ras_object_and_failure_reporting(project_folder: Path, tmp_path: Path, monkeypatch):
    install = _fake_install(tmp_path / SUPPORTED_BUILD)
    ras8 = init_ras8_project(project_folder, ras8_exe=install / "ras.exe")
    output = "Opening Project...\n            Progress: 5%\nFAIL: Prepare Boundary Conditions \"BC1\" (0.1s)\n"
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 4294967295, stdout=output, stderr=""),
    )
    with pytest.raises(Ras8CliError, match='Prepare Boundary Conditions "BC1"') as excinfo:
        Ras8Cli.plan_prepare(ras8.plan_df.loc[0, "plan_file"], ras_object=ras8)
    result = excinfo.value.result
    assert result.args[0] == str(install / "ras.exe")
    assert "Progress" not in result.output


# ------------------------------------------------------------------ live


def _live_install():
    try:
        return Ras8Install.resolve()
    except Ras8NotFoundError:
        return None


@pytest.mark.real_ras
@pytest.mark.skipif(_live_install() is None, reason="No Ras8 install found")
def test_live_version_and_help():
    assert Ras8Install.get_version().startswith(SUPPORTED_BUILD)
    text = Ras8Cli.help("plan", "solve")
    assert "--if-exists" in text and "--processor" in text


@pytest.mark.integration
@pytest.mark.network
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_RAS8_LIVE") != "1" or _live_install() is None,
    reason="Set RAS_COMMANDER_RUN_RAS8_LIVE=1 with a Ras8 install to run",
)
def test_live_sample_solve_and_map(tmp_path: Path):
    project = Ras8Examples.extract_project("Culverts Example - Tulsa", output_path=tmp_path)
    ras8 = init_ras8_project(project)

    # Offline reader agrees with Ras8's own view of the project.
    listed = Ras8Cli.list_plans(project, ras_object=ras8)
    assert [p["Name"] for p in listed] == list(ras8.plan_df["plan_name"])
    row = ras8.plan_df.iloc[0]
    assert listed[0]["GeometryName"] == row["geometry_name"]
    assert listed[0]["BoundaryConditionName"] == row["boundary_condition_name"]

    Ras8Cli.plan_prepare(row["plan_file"], if_exists="force", ras_object=ras8)
    ras8.refresh()
    assert bool(ras8.plan_df.iloc[0]["ready_to_run_exists"])

    result_file = project / "Results" / "ras-commander test.h5"
    Ras8Cli.plan_solve(row["plan_file"], result_file, if_exists="force", ras_object=ras8)
    info = Ras8Cli.result_info(result_file, ras_object=ras8)
    assert info["ComputedSuccessfully"] is True
    assert info["SoftwareVersion"].startswith(SUPPORTED_BUILD)

    depth = tmp_path / "depth_max.tif"
    Ras8Cli.result_map(result_file, "depth", depth, profile="max", ras_object=ras8)
    assert depth.stat().st_size > 0
