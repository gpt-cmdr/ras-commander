"""HEC-RAS launches act only on the processes and plan they own.

* ``DialogWatchdog(owned_only=True)`` watches the registered processes and
  their RAS-named descendants, never other RAS processes on the host. The
  default host-wide discovery is unchanged for other callers.
* ``RasCmdr.compute_plan`` uses the owned-only watchdog, so it cannot dismiss
  dialogs of HEC-RAS runs other sessions started.
* ``GeomPreprocessor.run_geometry_preprocessor`` on HEC-RAS 7.0.2 exposes only
  the requested plan to the launch. The 7.0.2 command line computes every plan
  listed in the project, so a geometry-only request for plan 04 used to
  preprocess and run the project's other plans too.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

psutil = pytest.importorskip("psutil")

from ras_commander import RasExamples, RasPrj  # noqa: E402
from ras_commander.RasCmdr import RasCmdr  # noqa: E402
from ras_commander.RasDialogWatchdog import DialogWatchdog  # noqa: E402
from ras_commander.geom.GeomPreprocessor import GeomPreprocessor  # noqa: E402

import test_702_plan_selection as harness  # noqa: E402

PYTHON_NAME = Path(sys.executable).name.lower()

# Parent sleeps after starting a grandchild that also sleeps.
_TREE = (
    "import subprocess, sys, time; "
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
    "time.sleep(60)"
)


def _wait_for_children(pid: int, count: int, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        children = psutil.Process(pid).children(recursive=True)
        if len(children) >= count:
            return children
        time.sleep(0.1)
    raise AssertionError(f"process {pid} did not start {count} child process(es)")


@pytest.fixture
def process_trees():
    started = []

    def start(code):
        process = subprocess.Popen([sys.executable, "-c", code])
        started.append(process)
        return process

    yield start
    for process in started:
        try:
            for child in psutil.Process(process.pid).children(recursive=True):
                child.kill()
        except psutil.NoSuchProcess:
            pass
        process.kill()
        process.wait(timeout=10)


def test_owned_only_watches_registered_tree_and_nothing_else(process_trees):
    owned = process_trees(_TREE)
    foreign = process_trees("import time; time.sleep(60)")
    grandchild = _wait_for_children(owned.pid, 1)[0]

    watchdog = DialogWatchdog(owned_only=True, process_names={PYTHON_NAME})
    watchdog.add_pid(owned.pid)
    watched = watchdog._collect_ras_pids()

    assert watchdog.owned_only is True
    assert {owned.pid, grandchild.pid} <= watched
    assert foreign.pid not in watched
    assert os.getpid() not in watched

    # A descendant stays watched after its parent exits.
    owned.kill()
    owned.wait(timeout=10)
    assert grandchild.pid in watchdog._collect_ras_pids()


def test_default_discovery_is_still_host_wide(process_trees):
    foreign = process_trees("import time; time.sleep(60)")
    _ = psutil.Process(foreign.pid).name()

    watchdog = DialogWatchdog(process_names={PYTHON_NAME})

    assert watchdog.owned_only is False
    assert foreign.pid in watchdog._collect_ras_pids()


def test_owned_only_without_registered_processes_watches_nothing(process_trees):
    process_trees("import time; time.sleep(60)")
    watchdog = DialogWatchdog(owned_only=True, process_names={PYTHON_NAME})
    assert watchdog._collect_ras_pids() == set()


def test_compute_plan_uses_an_owned_only_watchdog(tmp_path, monkeypatch):
    monkeypatch.setattr(
        harness.RasTcu, "status",
        staticmethod(lambda **kwargs: harness.TcuStatus(True, "test", None, None, "simulated-accepted")),
    )
    created = []

    class RecordingWatchdog:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs
            self.pids = set()
            created.append(self)

        def start(self):
            pass

        def stop(self):
            pass

        def add_pid(self, pid):
            self.pids.add(pid)

    monkeypatch.setattr("ras_commander.RasDialogWatchdog.DialogWatchdog", RecordingWatchdog)
    source = tmp_path / "source"
    harness._write_project(source)
    executable = harness._make_executable(tmp_path, harness.RELEASE_702)
    ras_obj = harness._ComputeRas(source, executable, "7.0.2")
    launches = harness._patch_compute_route(monkeypatch)

    RasCmdr.compute_plan("03", ras_object=ras_obj, force_rerun=True, dialog_watchdog=True)

    assert len(launches) == 1
    assert len(created) == 1
    assert created[0].kwargs.get("owned_only") is True
    assert created[0].pids == {2468}  # the harness launcher's pid


class _LaunchIntercepted(RuntimeError):
    pass


def _declared_plans(project: Path) -> list[str]:
    return [
        line.strip() for line in project.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.startswith(("Plan File=", "Current Plan="))
    ]


def test_geometry_only_launch_exposes_only_the_requested_plan_on_702(tmp_path, monkeypatch):
    project = Path(RasExamples.extract_project("JunctionHydraulics", output_path=tmp_path / "ex"))
    ras_obj = RasPrj()
    ras_obj.initialize(project, ras_exe_path=str(harness._make_executable(tmp_path, harness.RELEASE_702)))
    prj = Path(ras_obj.prj_file)
    original = prj.read_bytes()
    assert len([p for p in _declared_plans(prj) if p.startswith("Plan File=")]) > 1

    seen = {}
    watchdogs = []

    class RecordingWatchdog:
        def __init__(self, *args, **kwargs):
            watchdogs.append(kwargs)

        def start(self):
            pass

        def stop(self):
            pass

        def add_pid(self, pid):
            pass

    def intercept(command, **kwargs):
        seen["declared"] = _declared_plans(prj)
        seen["command"] = command
        raise _LaunchIntercepted("launch intercepted by test")

    monkeypatch.setattr("ras_commander.RasDialogWatchdog.DialogWatchdog", RecordingWatchdog)
    geompre_module = sys.modules[GeomPreprocessor.__module__]
    monkeypatch.setattr(geompre_module.subprocess, "Popen", intercept)

    result = GeomPreprocessor.run_geometry_preprocessor(
        "04", ras_object=ras_obj, geometry_only=True, max_wait=60
    )

    assert result.success is False
    assert "launch intercepted by test" in (result.error or "")
    assert seen["declared"] == ["Current Plan=p04", "Plan File=p04"]
    assert watchdogs == [{"owned_only": True}]
    # The full declaration is back, with no guard residue.
    assert prj.read_bytes() == original
    assert sorted(p.name for p in project.iterdir() if ".single-plan." in p.name) == []
    guard = result.completion_contract["single_plan_project"]
    assert guard["launch_owner"] == "GeomPreprocessor.run_geometry_preprocessor"
    assert guard["restore"]["restored"] is True and guard["restore"]["proved"] is True
