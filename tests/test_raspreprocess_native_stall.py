"""A live but idle native launch ends ``preprocess_plan`` (#995).

HEC-RAS is not run. Real child processes stand in for it: a renamed Python
interpreter runs a short script that idles, computes, writes or shows a window.
"""

import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from ras_commander import RasPreprocess, _native_stall
from ras_commander._native_stall import _Activity, _SignalUnavailable, _StallCheck
from test_702_plan_selection import (  # noqa: F401  (autouse TCU fixture)
    _PreprocessRas,
    _write_project,
    simulated_engine_tcu,
)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="reads Windows signals")
ENGINE = "RasStallStub.exe"


# --- Decision rule, with a simulated clock and simulated signals -------------


class _Launch:
    """Signals of one simulated launch, sampled every 60 s for a 1800 s window."""

    def __init__(self):
        self.now = 0.0
        self.processes = {(10, 1.0): _Activity("Ras.exe", 0.6, 500)}
        self.windows = 0
        self.files = {"Demo.g03.hdf": (100, 1_700_000_000_000_000_000)}
        self.file_scans = 0
        self.check = _StallCheck(
            1800, lambda: dict(self.processes), lambda _pids: self.windows,
            self._scan, clock=lambda: self.now,
        ).check

    def _scan(self):
        self.file_scans += 1
        return dict(self.files)

    def work(self, cpu=0.0, io=0):
        key, item = next(iter(self.processes.items()))
        self.processes[key] = _Activity(item.name, item.cpu_seconds + cpu, item.io_bytes + io)

    def run(self, seconds, each_minute=lambda: None):
        """Advance the clock, polling twice per second as BcoMonitor does."""
        for step in range(1, int(seconds * 2) + 1):
            self.now += 0.5
            if step % 120 == 0:
                each_minute()
            reason = self.check()
            if reason:
                return reason
        return None


def test_idle_launch_is_reported_after_one_whole_window():
    launch = _Launch()
    assert launch.run(1800) is None
    reason = launch.run(300)
    assert reason.startswith("NATIVE_PROCESS_STALLED")
    assert launch.now < 2000
    # 60-second samples, not one per 0.5-second poll.
    assert launch.file_scans <= 32


def test_timer_wakeups_of_the_reported_stall_still_count_as_idle():
    launch = _Launch()
    # 0.61 + 1.8 CPU-seconds in 62 minutes, spread evenly.
    assert launch.run(3000, lambda: launch.work(cpu=2.41 / 62))


@pytest.mark.parametrize("work", [
    lambda launch: launch.work(cpu=0.2),
    lambda launch: launch.work(io=100_000),
    lambda launch: launch.files.update({"Demo.g03.hdf": (100, launch.now)}),
    lambda launch: launch.files.update({f"new{launch.now}": (0, 0)}),
], ids=["slow-compute", "slow-read", "rewritten-file", "new-files"])
def test_slow_progress_is_never_a_stall(work):
    launch = _Launch()
    assert launch.run(4 * 3600, lambda: work(launch)) is None


def test_file_listing_is_skipped_while_the_launch_computes():
    launch = _Launch()
    launch.run(3600, lambda: launch.work(cpu=30))
    assert launch.file_scans == 0


def test_shown_window_keeps_waiting():
    launch = _Launch()
    launch.windows = 1
    assert launch.run(4 * 3600) is None


@pytest.mark.parametrize("change", [
    lambda launch: launch.work(cpu=30),
    lambda launch: launch.files.update({"Demo.b03": (1, 1)}),
    lambda launch: launch.processes.update({(11, 2.0): _Activity("RasProcess.exe", 0, 0)}),
    lambda launch: setattr(launch, "now", launch.now + 3600),
], ids=["cpu", "file", "new-process", "suspended-computer"])
def test_activity_or_unobserved_time_restarts_the_window(change):
    launch = _Launch()
    assert launch.run(1700) is None
    change(launch)
    assert launch.run(1700) is None
    assert launch.run(400) is not None


@pytest.mark.parametrize("signal", ["_read_processes", "_read_windows", "_read_files"])
@pytest.mark.parametrize("error", [
    _SignalUnavailable("x"), PermissionError("x"), psutil.AccessDenied(1),
], ids=["unavailable", "os-error", "access-denied"])
def test_unreadable_signal_keeps_waiting(signal, error):
    launch = _Launch()

    def fail(*_args):
        raise error

    setattr(launch.check.__self__, signal, fail)
    assert launch.run(4 * 3600) is None


@pytest.mark.parametrize("value", [0, -1, True, "60", float("nan")])
def test_stall_window_must_be_positive(value):
    with pytest.raises(ValueError, match="stall_window"):
        RasPreprocess.preprocess_plan("03", stall_window=value)


def test_check_is_off_without_a_window_and_under_wine(monkeypatch, tmp_path):
    options = dict(root_pid=os.getpid(), started_at=0.0, project_folder=tmp_path,
                   executable=Path(ENGINE), exact_roots=lambda: pytest.fail("sampled"))
    monkeypatch.setattr(_native_stall, "_StallCheck",
                        lambda *_args: pytest.fail("check was started"))
    assert _native_stall.start_stall_check(None, **options)() is None
    monkeypatch.setattr(_native_stall, "_running_under_wine", lambda: True)
    assert _native_stall.start_stall_check(1800, **options)() is None


# --- Real Windows signals ----------------------------------------------------


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A real child program under its own image name, not ``Ras.exe``."""
    base_python = Path(sys._base_executable).resolve()
    folder = tmp_path / "engine"
    folder.mkdir()
    program = folder / ENGINE
    shutil.copy2(base_python, program)
    monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    monkeypatch.setenv("PATH", str(base_python.parent) + os.pathsep + os.environ["PATH"])
    return program


@pytest.fixture
def start(engine, tmp_path):
    """Start the stand-in engine with a script and wait until it is ready."""
    children = []

    def launch(script):
        ready = engine.parent / f"ready{len(children)}"
        code = f"{textwrap.dedent(script)}\nopen({str(ready)!r}, 'w').close()\nLOOP()"
        child = subprocess.Popen([str(engine), "-S", "-c", code], cwd=tmp_path)
        children.append(child)
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        return child

    yield launch
    for child in children:
        child.kill()
        child.wait(10)


IDLE = "import time\ndef LOOP(): time.sleep(120)"
BUSY = "def LOOP():\n    while True: pass"
WRITING = """
import time
def LOOP():
    with open('project/out.hdf', 'wb', buffering=0) as output:
        while True:
            output.write(b'x')
            time.sleep(0.05)
"""
WINDOW = """
import ctypes, time
from ctypes import wintypes
class WindowClass(ctypes.Structure):
    _fields_ = [('style', wintypes.UINT), ('proc', ctypes.c_void_p),
                ('extra', ctypes.c_int * 2), ('handles', ctypes.c_void_p * 4),
                ('menu', wintypes.LPCWSTR), ('name', wintypes.LPCWSTR)]
user32 = ctypes.windll.user32
proc = ctypes.cast(user32.DefWindowProcW, ctypes.c_void_p)
assert user32.RegisterClassW(ctypes.byref(WindowClass(proc=proc, name='CLASS')))
# WS_OVERLAPPEDWINDOW | WS_VISIBLE; no title, off screen.
user32.CreateWindowExW.restype = ctypes.c_void_p
assert user32.CreateWindowExW(
    0, 'CLASS', None, 0x10CF0000, -3000, -3000, 50, 50, None, None, None, None)
def LOOP(): time.sleep(120)
"""


def _probe(child, project, exact_roots=lambda: [], window=2.0):
    return _native_stall.start_stall_check(
        window, root_pid=child.pid, started_at=time.time() - 60,
        project_folder=project, executable=Path(ENGINE), exact_roots=exact_roots,
    )


def _watch(probe, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        reason = probe()
        if reason:
            return reason
        time.sleep(0.05)
    return None


@windows_only
def test_only_the_idle_real_process_is_reported(start, tmp_path):
    project = tmp_path / "project"
    (project / "Terrain").mkdir(parents=True)
    (project / "Terrain" / "Demo.p03").write_text("plan")
    idle = start(IDLE)

    reason = _watch(_probe(idle, project), 20)

    assert reason.startswith("NATIVE_PROCESS_STALLED")
    assert f"{ENGINE} PID {idle.pid} (session " in reason
    assert "session unknown" not in reason
    assert "CPU +0.0" in reason
    assert "Wait:" in reason
    assert "last write 20" in reason and "Demo.p03" in reason
    assert idle.poll() is None  # The check itself never stops a process.


@windows_only
@pytest.mark.parametrize("script", [
    BUSY, WRITING, WINDOW.replace("CLASS", "ThunderRT6FormDC"),
], ids=["busy", "writing", "window"])
def test_real_process_with_activity_is_left_waiting(start, tmp_path, script):
    project = tmp_path / "project"
    project.mkdir()
    assert _watch(_probe(start(script), project), 6) is None


@windows_only
def test_console_window_does_not_hide_a_stall(start, tmp_path):
    # Python without a console, as in a service, gives its launcher a new one.
    child = start(WINDOW.replace("CLASS", "ConsoleWindowClass"))
    assert _watch(_probe(child, tmp_path), 20) is not None


@windows_only
def test_suspended_or_unlisted_process_is_unknown(start, tmp_path):
    child = start(IDLE)
    unreadable = _probe(child, tmp_path, exact_roots=lambda: None)
    assert _watch(unreadable, 4) is None
    psutil.Process(child.pid).suspend()
    try:
        assert _watch(_probe(child, tmp_path), 4) is None
    finally:
        psutil.Process(child.pid).resume()


@windows_only
def test_detached_process_is_watched_after_the_launcher_exits(start, tmp_path):
    launcher, detached = start("def LOOP(): pass"), start(IDLE)
    launcher.wait(10)
    probe = _probe(launcher, tmp_path, lambda: [psutil.Process(detached.pid)])
    assert f"PID {detached.pid} " in _watch(probe, 20)


@windows_only
def test_orphaned_engine_with_unknown_owner_is_unknown(start, monkeypatch):
    orphan = start(IDLE)
    monkeypatch.setattr(_native_stall, "_RAS_PROCESS_NAMES", {ENGINE.casefold()})
    _native_stall._refuse_unattributed_engine(set(), time.time() - 60)  # Has a parent.
    real_parent = psutil.Process.parent
    monkeypatch.setattr(psutil.Process, "parent", lambda process: (
        None if process.pid == orphan.pid else real_parent(process)))
    _native_stall._refuse_unattributed_engine({orphan.pid}, time.time() - 60)
    _native_stall._refuse_unattributed_engine(set(), time.time() + 60)  # Older launch.
    with pytest.raises(_SignalUnavailable, match=str(orphan.pid)):
        _native_stall._refuse_unattributed_engine(set(), time.time() - 60)


# --- preprocess_plan and its repair step -------------------------------------


@windows_only
@pytest.mark.parametrize("mode", ["poll", "solver_create"])
def test_preprocess_plan_fails_closed_and_stops_only_its_own_processes(
    engine, start, tmp_path, monkeypatch, mode
):
    project = tmp_path / "project"
    prj = _write_project(project)
    before = prj.read_bytes()
    foreign = start(IDLE)
    script = engine.parent / "engine.py"
    script.write_text("import os, time\nopen(os.environ['STUB_PID'], 'w').write(str(os.getpid()))\n"
                      "time.sleep(120)\n")
    pid_file = engine.parent / "pid"
    monkeypatch.setenv("STUB_PID", str(pid_file))
    monkeypatch.setattr(RasPreprocess, "_ras_compute_command_line", staticmethod(
        lambda exe, prj_file, plan: f'"{exe}" -S "{script}" "{prj_file}" "{plan}"'))
    ras = _PreprocessRas(project, engine, "7.0.2")

    # max_wait only keeps a regression from hanging the test.
    result = RasPreprocess.preprocess_plan(
        "03", ras_object=ras, max_wait=30, stall_window=2, pre_solve_stop=mode,
    )

    assert result.success is False
    assert result.signal_source == "native_process_stalled", result.error
    assert result.timed_out is False
    assert result.shutdown_confirmed is True
    assert result.error.startswith("NATIVE_PROCESS_STALLED")
    stub_pid = int(pid_file.read_text())
    assert f"{ENGINE} PID {stub_pid} " in result.error
    assert not psutil.pid_exists(stub_pid)
    assert foreign.poll() is None
    assert prj.read_bytes() == before


@windows_only
def test_stalled_precipitation_repair_is_stopped(engine, tmp_path, monkeypatch):
    # RasProcess.exe is launched as "<program> CompletePreProcess <rasmap> <hdf>";
    # Python runs the file named by its first argument.
    (tmp_path / "CompletePreProcess").write_text("import time\ntime.sleep(120)\n")
    monkeypatch.setattr(RasPreprocess, "_detect_first_run_tcu_dialog",
                        staticmethod(lambda _pid: None))
    pids = []

    def stall_check(process, _executable):
        pids.append(process.pid)
        return _probe(process, tmp_path)

    run = RasPreprocess._run_completepreprocess(
        engine, tmp_path / "Demo.rasmap", tmp_path / "Demo.p03.tmp.hdf",
        working_dir=tmp_path, timeout_seconds=30, stall_check=stall_check,
    )

    assert run["error"].startswith("NATIVE_PROCESS_STALLED")
    assert run["timed_out"] is False
    assert not psutil.pid_exists(pids[0])


def test_writer_handoff_wait_reports_a_stall():
    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        SimpleNamespace(poll=lambda: None), float("inf"), lambda _exited: False,
        lambda: True, poll_interval=0, inspection_failure=lambda: "NATIVE_PROCESS_STALLED: x",
    )
    assert (ready, reason) == (False, "NATIVE_PROCESS_STALLED: x")
