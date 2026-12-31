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

        def _is_running(self):
            return True

        def stop(self):
            pass

        def add_pid(self, pid):
            self.pids.add(pid)

    monkeypatch.setattr("ras_commander.RasDialogWatchdog._WIN32", True)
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

        def _is_running(self):
            return True

        def stop(self):
            pass

        def add_pid(self, pid):
            pass

    def intercept(command, **kwargs):
        seen["declared"] = _declared_plans(prj)
        seen["command"] = command
        raise _LaunchIntercepted("launch intercepted by test")

    monkeypatch.setattr("ras_commander.RasDialogWatchdog._WIN32", True)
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


class _FakeProcessTable:
    """A process table in which a test can make Windows reuse a PID."""

    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    def __init__(self):
        # pid -> (create_time, name, children pids)
        self.processes = {}

    def Process(self, pid):
        if pid not in self.processes:
            raise self.NoSuchProcess(pid)
        table = self

        class _Proc:
            def __init__(self, pid):
                self.pid = pid

            def create_time(self):
                return table.processes[self.pid][0]

            def name(self):
                return table.processes[self.pid][1]

            def children(self, recursive=False):
                return [_Proc(child) for child in table.processes[self.pid][2]]

        return _Proc(pid)


@pytest.fixture
def fake_processes(monkeypatch):
    from ras_commander import RasDialogWatchdog as module

    table = _FakeProcessTable()
    monkeypatch.setattr(module, "psutil", table)
    monkeypatch.setattr(module, "_PSUTIL", True)
    return table


def test_owned_only_drops_a_descendant_whose_pid_was_reused(fake_processes):
    # Greptile/CodeRabbit #922: descendant PIDs were kept forever, so a PID
    # Windows reused for another session's Ras.exe passed the ownership check.
    fake_processes.processes = {100: (1000.0, "ras.exe", [200]), 200: (1001.0, "ras.exe", [])}
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    assert watchdog._collect_ras_pids() == {100, 200}

    # The child exits; while its identity is unknown it is no longer watched.
    fake_processes.processes = {100: (1000.0, "ras.exe", [])}
    assert watchdog._collect_ras_pids() == {100}

    # Windows hands PID 200 to an unrelated Ras.exe started later.
    fake_processes.processes[200] = (5000.0, "ras.exe", [])
    assert watchdog._collect_ras_pids() == {100}


def test_owned_only_keeps_a_live_descendant_after_its_parent_exits(fake_processes):
    fake_processes.processes = {100: (1000.0, "ras.exe", [200]), 200: (1001.0, "ras.exe", [])}
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    watchdog._collect_ras_pids()
    del fake_processes.processes[100]
    assert watchdog._collect_ras_pids() == {200}


def test_owned_only_ignores_a_reused_root_pid(fake_processes):
    fake_processes.processes = {100: (1000.0, "ras.exe", [])}
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    fake_processes.processes = {100: (7000.0, "ras.exe", [])}
    assert watchdog._collect_ras_pids() == set()


def test_owned_only_revalidates_identity_before_dismissing(fake_processes, monkeypatch):
    from types import SimpleNamespace

    from ras_commander import RasDialogWatchdog as module

    fake_processes.processes = {100: (1000.0, "ras.exe", [200]), 200: (1001.0, "ras.exe", [])}
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    collect = watchdog._collect_ras_pids

    def collect_then_reuse():
        pids = collect()
        # PID 200 exits and is reused between discovery and dismissal.
        fake_processes.processes[200] = (9000.0, "ras.exe", [])
        return pids

    monkeypatch.setattr(watchdog, "_collect_ras_pids", collect_then_reuse)
    monkeypatch.setattr(
        module,
        "win32gui",
        SimpleNamespace(
            EnumWindows=lambda callback, extra: callback(4242, extra),
            IsWindowVisible=lambda hwnd: True,
            GetClassName=lambda hwnd: module._DIALOG_CLASS,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "win32process",
        SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 200)),
        raising=False,
    )
    dismissed = []
    monkeypatch.setattr(watchdog, "_dismiss", lambda hwnd, pid: dismissed.append(pid))
    watchdog._scan_and_dismiss()
    assert dismissed == []

    # The genuine owned child is still dismissed.
    fake_processes.processes[200] = (1001.0, "ras.exe", [])
    monkeypatch.setattr(watchdog, "_collect_ras_pids", collect)
    watchdog._scan_and_dismiss()
    assert dismissed == [200]


def _install_one_dialog(monkeypatch, watchdog, pid):
    """Show one dialog owned by ``pid``; return the list of dismissed PIDs."""
    from types import SimpleNamespace

    from ras_commander import RasDialogWatchdog as module

    monkeypatch.setattr(
        module,
        "win32gui",
        SimpleNamespace(
            EnumWindows=lambda callback, extra: callback(4343, extra),
            IsWindowVisible=lambda hwnd: True,
            GetClassName=lambda hwnd: module._DIALOG_CLASS,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "win32process",
        SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, pid)),
        raising=False,
    )
    dismissed = []
    monkeypatch.setattr(watchdog, "_dismiss", lambda hwnd, owner: dismissed.append(owner))
    return dismissed


@pytest.mark.parametrize("register", ["constructor", "add_pid"])
def test_owned_only_never_trusts_a_root_whose_identity_was_not_captured(
    fake_processes, monkeypatch, register
):
    # Greptile #924: a root registered after it exited was stored with no
    # creation time and then trusted forever, so whatever process Windows
    # gave its PID next had its dialogs dismissed.
    fake_processes.processes = {}
    if register == "constructor":
        watchdog = DialogWatchdog(pids={100}, owned_only=True, process_names={"ras.exe"})
    else:
        watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
        watchdog.add_pid(100)

    # PID 100 now names another session's Ras.exe.
    fake_processes.processes = {100: (5000.0, "ras.exe", [])}
    assert watchdog._collect_ras_pids() == set()
    assert watchdog._owned_identity_current(100) is False

    dismissed = _install_one_dialog(monkeypatch, watchdog, 100)
    monkeypatch.setattr(watchdog, "_collect_ras_pids", lambda: {100})
    watchdog._scan_and_dismiss()
    assert dismissed == []


def test_owned_only_root_still_running_at_registration_is_trusted(fake_processes, monkeypatch):
    fake_processes.processes = {100: (1000.0, "ras.exe", [])}
    watchdog = DialogWatchdog(pids={100}, owned_only=True, process_names={"ras.exe"})
    assert watchdog._collect_ras_pids() == {100}
    dismissed = _install_one_dialog(monkeypatch, watchdog, 100)
    watchdog._scan_and_dismiss()
    assert dismissed == [100]


def test_owned_only_finds_children_started_after_their_launcher_exits(
    fake_processes, monkeypatch
):
    # Greptile #924: descendants were discovered only through live roots, so
    # a solver started after its launcher exited was never watched and its
    # dialog could hang HEC-RAS.
    fake_processes.processes = {
        100: (1000.0, "python.exe", [200]),
        200: (1001.0, "cmd.exe", []),  # not RAS-named, but owned
    }
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    assert watchdog._collect_ras_pids() == {100}

    # The root exits between scans; its owned shim then starts Ras.exe.
    fake_processes.processes = {
        200: (1001.0, "cmd.exe", [300]),
        300: (1002.0, "ras.exe", []),
    }
    assert watchdog._collect_ras_pids() == {300}

    # Ras.exe starts a solver after the shim exits too.
    fake_processes.processes = {
        300: (1002.0, "ras.exe", [400]),
        400: (1003.0, "ras.exe", []),
    }
    assert watchdog._collect_ras_pids() == {300, 400}

    dismissed = _install_one_dialog(monkeypatch, watchdog, 400)
    watchdog._scan_and_dismiss()
    assert dismissed == [400]


def test_owned_only_does_not_adopt_processes_outside_the_observed_parent_chain(
    fake_processes,
):
    fake_processes.processes = {
        100: (1000.0, "python.exe", [200]),
        200: (1001.0, "ras.exe", []),
        900: (1500.0, "ras.exe", []),  # another session's run
    }
    watchdog = DialogWatchdog(owned_only=True, process_names={"ras.exe"})
    watchdog.add_pid(100)
    assert watchdog._collect_ras_pids() == {100, 200}

    # A process created before the owned process that reports it as a parent
    # is not its child: it reports a parent PID that was reused.
    fake_processes.processes[200] = (1001.0, "ras.exe", [800])
    fake_processes.processes[800] = (999.0, "ras.exe", [])
    assert watchdog._collect_ras_pids() == {100, 200}

    # Once an owned descendant exits and its PID is reused, nothing it
    # appears to parent is adopted either.
    fake_processes.processes = {
        100: (1000.0, "python.exe", []),
        200: (8000.0, "ras.exe", [801]),
        801: (8001.0, "ras.exe", []),
    }
    assert watchdog._collect_ras_pids() == {100}
