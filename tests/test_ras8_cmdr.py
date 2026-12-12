"""Tests for Ras8Cmdr.

Offline tests replace the Ras8Cli compute methods with fakes that write the
files Ras8 0.1.0.5048 writes. Live tests run HEC samples and need
``RAS_COMMANDER_RUN_RAS8_LIVE=1`` with a Ras8 install.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ras_commander.ras8 import (
    Ras8Cli,
    Ras8CliResult,
    Ras8Cmdr,
    Ras8Examples,
    Ras8Install,
    Ras8NotFoundError,
    SUPPORTED_BUILD,
    init_ras8_project,
)

from test_ras8 import project_folder  # noqa: F401  (fixture)


@pytest.fixture
def ras8(project_folder: Path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("RAS_COMMANDER_RAS8_ROOT", str(project_folder / "no-install"))
    monkeypatch.setenv("LOCALAPPDATA", str(project_folder / "no-appdata"))
    return init_ras8_project(project_folder)


def _result(args, returncode=0, stdout=""):
    return Ras8CliResult(args=["ras.exe", *map(str, args)], returncode=returncode, stdout=stdout, stderr="", elapsed_seconds=0.0)


@pytest.fixture
def fake_cli(monkeypatch):
    """Fake prepare/solve/info. ``state`` controls failures and records calls."""
    state = {"calls": [], "fail": None, "computed": True}

    def plan_prepare(plan, output=None, **kwargs):
        state["calls"].append(("prepare", Path(plan), kwargs))
        if state["fail"] == "prepare":
            return _check(_result(["plan", "prepare"], -1, "FAIL: Prepare Geometry\n"))
        r2r = Path(plan).parent / Path(plan).stem / f"{Path(plan).stem}.r2r.h5"
        r2r.parent.mkdir(parents=True, exist_ok=True)
        r2r.write_bytes(b"r2r")
        return _result(["plan", "prepare"])

    def plan_solve(plan, output=None, **kwargs):
        state["calls"].append(("solve", Path(plan), Path(output), kwargs))
        if state["fail"] == "solve":
            return _check(_result(["plan", "solve"], -1, "Model Unstable\nFAIL: Solve\n"))
        Path(output).write_bytes(b"result")
        return _result(["plan", "solve"])

    def project_solve(project, output=None, **kwargs):
        state["calls"].append(("project", Path(project), kwargs))
        results = Path(project).parent / "Results"
        (results / "Plan B.h5").write_bytes(b"result")
        if state["fail"] == "project":
            return _check(_result(["project", "solve"], -1, "FAIL: Plan A\n"))
        (results / "Plan A (2).h5").write_bytes(b"result")
        return _result(["project", "solve"])

    def result_info(result, **kwargs):
        return {"ComputedSuccessfully": state["computed"], "SoftwareVersion": SUPPORTED_BUILD}

    def _check(result):
        from ras_commander.ras8 import Ras8CliError
        raise Ras8CliError(result)

    monkeypatch.setattr(Ras8Cli, "plan_prepare", staticmethod(plan_prepare))
    monkeypatch.setattr(Ras8Cli, "plan_solve", staticmethod(plan_solve))
    monkeypatch.setattr(Ras8Cli, "project_solve", staticmethod(project_solve))
    monkeypatch.setattr(Ras8Cli, "result_info", staticmethod(result_info))
    return state


def test_compute_plan_in_copy_leaves_source_untouched(ras8, fake_cli):
    source_before = sorted(p.relative_to(ras8.project_folder) for p in ras8.project_folder.rglob("*"))
    run = Ras8Cmdr.compute_plan("plan b", dest_folder="Demo run", ras_object=ras8, num_cores=2)

    dest = ras8.project_folder.parent / "Demo run"
    assert run.success and bool(run)
    assert run.plan_name == "Plan B"
    assert run.project_folder == dest
    assert run.result_file == dest / "Results" / "Plan B.h5"
    assert run.result_info["ComputedSuccessfully"] is True
    assert [c[0] for c in fake_cli["calls"]] == ["prepare", "solve"]
    assert fake_cli["calls"][0][1] == dest / "Plans" / "Plan B.h5"
    assert fake_cli["calls"][1][3]["if_exists"] == "force"
    assert fake_cli["calls"][1][3]["core_count"] == 2
    assert run.ras_object.plan_df.set_index("plan_name").loc["Plan B", "ready_to_run_exists"]
    assert sorted(p.relative_to(ras8.project_folder) for p in ras8.project_folder.rglob("*")) == source_before

    with pytest.raises(FileExistsError):
        Ras8Cmdr.compute_plan("Plan B", dest_folder="Demo run", ras_object=ras8)
    again = Ras8Cmdr.compute_plan("Plan B", dest_folder="Demo run", ras_object=ras8, overwrite_dest=True,
                                  result_name="second", prepare=False)
    assert again.result_file == dest / "Results" / "second.h5"
    assert [c[0] for c in fake_cli["calls"]][-1] == "solve"


def test_compute_plan_reports_prepare_failure(ras8, fake_cli):
    fake_cli["fail"] = "prepare"
    run = Ras8Cmdr.compute_plan(ras8.project_folder / "Plans" / "Plan A.h5", ras_object=ras8)
    assert not run.success
    assert run.failed_steps == ["Prepare Geometry"]
    assert run.error == "Prepare Geometry"
    assert [c[0] for c in fake_cli["calls"]] == ["prepare"]


def test_compute_plan_reports_solve_and_result_failures(ras8, fake_cli):
    fake_cli["fail"] = "solve"
    run = Ras8Cmdr.compute_plan("Plan B", ras_object=ras8)
    assert not run.success and run.failed_steps == ["Solve"]
    assert run.result_file is None

    fake_cli["fail"] = None
    fake_cli["computed"] = False
    run = Ras8Cmdr.compute_plan("Plan B", ras_object=ras8)
    assert not run.success
    assert "ComputedSuccessfully" in run.error


def test_compute_plan_argument_errors(ras8, fake_cli):
    with pytest.raises(ValueError, match="ras_object is required"):
        Ras8Cmdr.compute_plan("Plan A")
    with pytest.raises(ValueError, match="Available: Plan A, Plan B"):
        Ras8Cmdr.compute_plan("Nope", ras_object=ras8)
    with pytest.raises(ValueError, match="inside the source project"):
        Ras8Cmdr.compute_plan("Plan A", dest_folder=ras8.project_folder / "sub", ras_object=ras8)
    # A destination that contains the project would be deleted, source included, by overwrite_dest.
    with pytest.raises(ValueError, match="contain the source project"):
        Ras8Cmdr.compute_plan("Plan A", dest_folder=ras8.project_folder.parent, ras_object=ras8, overwrite_dest=True)
    assert (ras8.project_folder / "Plans" / "Plan A.h5").is_file()


def test_timeout_reaches_result_info(ras8, fake_cli, monkeypatch):
    seen = []

    def result_info(result, **kwargs):
        seen.append(kwargs.get("timeout"))
        return {"ComputedSuccessfully": True}

    monkeypatch.setattr(Ras8Cli, "result_info", staticmethod(result_info))
    assert Ras8Cmdr.compute_plan("Plan B", ras_object=ras8, timeout=7).success
    Ras8Cmdr.compute_project(ras_object=ras8, timeout=9)
    assert seen[0] == 7 and set(seen[1:]) == {9}


def test_compute_project_collects_new_results(ras8, fake_cli):
    run = Ras8Cmdr.compute_project(dest_folder="Demo all", ras_object=ras8, max_cores=4)
    assert run.success and run.failed_plans == []
    by_plan = {plan.plan_name: plan for plan in run.plans}
    assert by_plan["Plan A"].result_file.name == "Plan A (2).h5"
    assert by_plan["Plan B"].result_file.name == "Plan B.h5"
    assert fake_cli["calls"][0][2]["max_cores"] == 4

    fake_cli["fail"] = "project"
    run = Ras8Cmdr.compute_project(dest_folder="Demo fail", ras_object=ras8)
    assert not run.success
    assert run.failed_plans == ["Plan A"]
    assert run.command.failed_steps == ["Plan A"]


def _live_install():
    try:
        return Ras8Install.resolve()
    except Ras8NotFoundError:
        return None


live = pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_RAS8_LIVE") != "1" or _live_install() is None,
    reason="Set RAS_COMMANDER_RUN_RAS8_LIVE=1 with a Ras8 install to run",
)


@pytest.mark.integration
@live
def test_live_compute_plan_tulsa(tmp_path: Path):
    source = Ras8Examples.extract_project("Culverts Example - Tulsa", output_path=tmp_path)
    ras8 = init_ras8_project(source)
    geometry = ras8.plan_df.loc[0, "geometry_file"]
    before = geometry.stat().st_mtime_ns

    run = Ras8Cmdr.compute_plan(ras8.plan_df.loc[0, "plan_name"], dest_folder=tmp_path / "run", ras_object=ras8)
    assert run.success, run.error
    assert run.result_info["SoftwareVersion"].startswith(SUPPORTED_BUILD)
    assert run.result_file.parent == tmp_path / "run" / "Results"
    assert geometry.stat().st_mtime_ns == before  # source project untouched


@pytest.mark.integration
@live
def test_live_compute_plan_reports_tabletop_failure(tmp_path: Path):
    source = Ras8Examples.extract_project("Tabletop", output_path=tmp_path)
    run = Ras8Cmdr.compute_plan("Pl1", dest_folder=tmp_path / "run", ras_object=init_ras8_project(source))
    assert not run.success
    assert run.result_file is None
    assert "time-window" in run.error  # Ras8 prints the cause; no FAIL: step for one plan
