"""Exercise the Windows creation stop without a HEC-RAS installation."""

import hashlib
import importlib
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import h5py
import pytest

from ras_commander import RasPreprocess
from test_702_plan_selection import (
    RELEASE_702,
    _PreprocessRas,
    _assert_pristine,
    _make_executable,
    _patch_preprocess_route,
    _write_project,
    simulated_engine_tcu,  # noqa: F401 (autouse fixture)
)


# A stand-in for the orchestration process. It closes all files before
# launching the solver, which would create a marker at its first Python line.
_PARENT = """\
from pathlib import Path
import shutil
import subprocess
import sys

child, mode = sys.argv[1:]
suffix = ".p03.hdf" if mode == "no-child" else ".p03.tmp.hdf"
shutil.copyfile("event-conditions.hdf", "Demo" + suffix)
Path("Demo.b03").write_bytes(b"boundary")
if mode != "incomplete":
    Path("Demo.x03").write_bytes(b"geometry\\r\\n")
if mode != "no-child":
    subprocess.run([child, "-S", "solver.py"], check=True)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows process creation events")
@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("mode", ["complete", "incomplete", "no-child"])
def test_solver_creation_pauses_before_child_can_write(tmp_path, monkeypatch, mode):
    project_file = _write_project(tmp_path)
    plan_file = tmp_path / "Demo.p03"
    plan_before = plan_file.read_bytes() + b"Write Detailed= 0\r\n"
    plan_file.write_bytes(plan_before)
    base_python = Path(sys._base_executable).resolve()
    solver = tmp_path / "RasUnsteady.exe"
    shutil.copy2(base_python, solver)
    monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    monkeypatch.setenv("PATH", str(base_python.parent) + os.pathsep + os.environ["PATH"])
    (tmp_path / "parent.py").write_text(_PARENT, encoding="utf-8")
    (tmp_path / "solver.py").write_text(
        'with open("solver-ran", "wb") as marker:\n    marker.write(b"started")\n',
        encoding="utf-8",
    )
    marker = tmp_path / "solver-ran"
    if mode != "no-child":
        # Establish that the renamed interpreter can really run this script.
        subprocess.run([str(solver), "-S", "solver.py"], cwd=tmp_path, check=True, timeout=10)
        assert marker.read_bytes() == b"started"
        marker.unlink()
    with h5py.File(tmp_path / "event-conditions.hdf", "w") as hdf:
        hdf.create_group("Event Conditions").attrs["Completed Successfully"] = True
    project = _PreprocessRas(tmp_path, base_python, "7.0.2")
    monkeypatch.setattr(
        RasPreprocess,
        "_ras_compute_command_line",
        lambda ras_exe, *_: subprocess.list2cmdline(
            [str(ras_exe), "-S", "parent.py", str(solver), mode]
        ),
    )

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=project, pre_solve_stop="solver_create", max_wait=30,
    )

    assert result.shutdown_confirmed is True, result.error
    assert not marker.exists()
    assert not result.full_result_copied
    assert plan_file.read_bytes() == plan_before.replace(b"Write Detailed= 0", b"Write Detailed= 1")
    _assert_pristine(project_file)
    if mode == "no-child":
        assert not result.success
        assert result.signal_source == "no_solver_child"
        assert result.solver_pid is None
        assert (tmp_path / "Demo.p03.hdf").is_file()
        assert not (tmp_path / "Demo.p03.tmp.hdf").exists()
        return
    assert result.signal_source == "solver_create_debug_event", result.error
    assert result.solver_pid > 0
    assert datetime.fromisoformat(result.solver_created_at).tzinfo == timezone.utc
    if mode == "incomplete":
        assert not result.success
        assert "fresh preprocessing artifacts" in result.error
        assert result.artifact_sha256 == {}
        return
    assert result.success, result.error
    assert result.artifact_sha256 == {
        "Demo.p03.tmp.hdf": hashlib.sha256((tmp_path / "event-conditions.hdf").read_bytes()).hexdigest(),
        "Demo.b03": hashlib.sha256(b"boundary").hexdigest(),
        "Demo.x03": hashlib.sha256(b"geometry\r\n").hexdigest(),
    }
    assert result.x_file_path.read_bytes() == b"geometry\n"


def test_solver_creation_is_refused_before_preprocessing_on_non_windows(monkeypatch):
    module = importlib.import_module("ras_commander.RasPreprocess")
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    with pytest.raises(ValueError, match="Windows only"):
        RasPreprocess.preprocess_plan("03", pre_solve_stop="solver_create")


def test_stop_modes_launch_with_identical_plan_bytes(tmp_path, monkeypatch):
    from ras_commander._solver_creation_debug import _SolverCreationRun

    module = importlib.import_module("ras_commander.RasPreprocess")
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    monkeypatch.setattr(RasPreprocess, "_tcu_supervision_availability_error", lambda: None)
    project_file = _write_project(tmp_path)
    project = _PreprocessRas(tmp_path, _make_executable(tmp_path, RELEASE_702), "7.0.2")
    plan_file = tmp_path / "Demo.p03"
    stock_plan = plan_file.read_bytes() + b"Write Detailed= 0\r\n"
    launch_inputs = {}

    def record_launch(mode):
        launch_inputs[mode] = plan_file.read_bytes()
        raise OSError("Fixture intercepted native launch")

    monkeypatch.setattr(module.subprocess, "Popen", lambda *_a, **_k: record_launch("poll"))
    monkeypatch.setattr(_SolverCreationRun, "run", lambda *_a: record_launch("solver_create"))

    for mode in ("poll", "solver_create"):
        plan_file.write_bytes(stock_plan)
        result = RasPreprocess.preprocess_plan(
            "03", ras_object=project, pre_solve_stop=mode, dialog_watchdog=False,
        )
        assert not result.success
        assert "Fixture intercepted native launch" in result.error
        _assert_pristine(project_file)

    assert launch_inputs["poll"] == launch_inputs["solver_create"]
    assert launch_inputs["poll"] == stock_plan.replace(b"Write Detailed= 0", b"Write Detailed= 1")


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("options", [{}, {"pre_solve_stop": "poll"}], ids=["default", "explicit"])
def test_poll_keeps_existing_readiness_monitor(tmp_path, monkeypatch, options):
    project_file = _write_project(tmp_path)
    project = _PreprocessRas(tmp_path, _make_executable(tmp_path, RELEASE_702), "7.0.2")
    process, launches, terminated = _patch_preprocess_route(monkeypatch, tmp_path)

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=project, require_pre_solve=True, dialog_watchdog=False,
        **options,
    )

    assert result.success, result.error
    assert result.signal_source == "owned_process_artifacts"
    assert result.solver_pid is None
    assert result.artifact_sha256 == {}
    assert len(launches) == 1
    assert terminated == [process]
    _assert_pristine(project_file)
