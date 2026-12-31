"""Regression tests for the deferred Rust preprocessing items of issue #932.

1. Geometry-scoped advisory exclusion (an operating-system lock), held by the
   Rust route from its in-use check through write-back and honoured by
   ``compute_plan``, ``run_geometry_preprocessor`` and ``preprocess_plan``.
2. A run rejected by the post-run Rust check cannot satisfy a later
   ``skip_existing`` resume with ``preprocess_engine="rust"``.
3. The pre-attempt geometry backup is kept until the run proves the Rust
   tables were used, and reported otherwise.
4. The Rust write target and harness selectors come from ``geom_df``.
5. ``clear_geompre`` / ``clear_messages`` on the Rust route.
6. Equivalence harness: V-1 attribution needs both ``Values`` tables and equal
   dtypes; product ``Values`` missing from both sides are reported; HDF5
   references are compared by target and region; the exact deadline is spent.

Launchers and engines are doubles; nothing here runs HEC-RAS.
"""

# ruff: noqa: F811  (pytest fixtures imported from test_preprocess_engine_hook)
from __future__ import annotations

import contextlib
import errno
import json
import os
import runpy
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander import RasCmdr
from ras_commander import RasUtils
from ras_commander import _geometry_exclusion as ge
from ras_commander.geom import GeomPreprocessor
from ras_commander.geom import _preprocess_engine as pe
from ras_commander.geom import _rust_preprocess as rp
from ras_commander.geom._rust_preprocess import RustPreprocessError, RustPreprocessRefusedError

# Fixtures shared with the engine-hook tests (pytest collects imported fixtures).
from test_preprocess_engine_hook import (  # noqa: F401
    _geom_df,
    _rust_selection,
    _sha,
    chippewa_hdf,
    fake_engine,
    geom,
    ras_702,
    simulated_tcu,
    stub_project,
)


_POPEN = subprocess.Popen  # the launch tests replace subprocess.Popen

# Loads the lock module in a child process without the full package import.
_CHILD = """
import os, random, sys, time, types
package = types.ModuleType("ras_commander")
package.__path__ = [sys.argv[1]]
sys.modules["ras_commander"] = package
from ras_commander import _geometry_exclusion as ge
folder, name, geometry = sys.argv[2:5]
"""

_HOLDER = _CHILD + """
ge.GeometryExclusion(folder, name, geometry, owner="OtherCaller", purpose="Rust write").acquire()
print("held", os.getpid(), flush=True)
sys.stdin.readline()
os._exit(0)  # never releases: the operating system must
"""


def _start_child(code: str, *args) -> subprocess.Popen:
    return _POPEN(
        [sys.executable, "-c", code, str(Path(ge.__file__).parent), *map(str, args)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )


@contextlib.contextmanager
def _foreign_owner(folder: Path, name: str = "TestProject", geometry: str = "01"):
    """Another live process that holds the geometry; yields (lock path, process).

    ``process.owner_pid`` is the owner: a virtual environment's Windows
    ``python.exe`` runs the interpreter in a child process.
    """
    child = _start_child(_HOLDER, folder, name, geometry)
    try:
        state, pid = child.stdout.readline().split()
        assert state == "held"
        child.owner_pid = int(pid)
        yield ge.geometry_lock_path(folder, name, geometry), child
    finally:
        child.kill()
        child.communicate()


def _is_free(folder: Path, name: str = "TestProject", geometry: str = "01") -> bool:
    """Whether another owner could take the lock now (checked from another thread)."""
    outcome = []

    def attempt():
        try:
            with ge.GeometryExclusion(folder, name, geometry, owner="probe", wait=0):
                outcome.append(True)
        except ge.GeometryExclusionHeldError:
            outcome.append(False)

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join()
    return outcome[0]


# ---------------------------------------------------------------- 1. exclusion


def test_exclusion_is_exclusive_reentrant_and_released(tmp_path):
    lock = ge.geometry_lock_path(tmp_path, "P", "1")
    assert lock.name == "P.ras-commander-g01.lock"
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="outer") as outer:
        assert outer.held and not _is_free(tmp_path, "P")
        holder = json.loads(lock.read_text(encoding="utf-8"))  # readable while locked
        assert holder["pid"] == os.getpid() and holder["host"] == socket.gethostname()
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="inner"):
            ge.check_geometry_not_excluded(tmp_path, "P", "01", wait=0)  # this thread holds it
        assert not _is_free(tmp_path, "P")  # the inner release keeps the outer hold
    assert _is_free(tmp_path, "P")
    assert lock.read_bytes() == b""  # no owner name stays behind in the project


def test_live_foreign_owner_blocks_acquire_and_check(tmp_path):
    with _foreign_owner(tmp_path, "P") as (lock, child):
        with pytest.raises(ge.GeometryExclusionHeldError) as info:
            ge.GeometryExclusion(tmp_path, "P", "01", owner="me", wait=0).acquire()
        assert str(lock) in str(info.value) and "OtherCaller" in str(info.value)
        assert info.value.holder["pid"] == child.owner_pid
        with pytest.raises(ge.GeometryExclusionHeldError):
            ge.check_geometry_not_excluded(tmp_path, "P", "01", wait=0)


def test_owner_that_crashed_holds_nothing(tmp_path):
    """The operating system ends the ownership; nobody removes a stale file."""
    with _foreign_owner(tmp_path, "P") as (lock, child):
        child.kill()
        child.wait()
        assert "OtherCaller" in lock.read_text(encoding="utf-8")
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="me", wait=5):
            assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()


@pytest.mark.parametrize("content", [b"", b"{partial", b'{"host": "some-other-host", "pid": 1}'])
def test_lock_file_contents_never_grant_or_deny_ownership(tmp_path, content):
    ge.geometry_lock_path(tmp_path, "P", "01").write_bytes(content)
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="me", wait=0) as exclusion:
        assert exclusion.held


_CONTENDER = _CHILD + """
from pathlib import Path
ge._POLL_SECONDS = 0.001
marker, counter = Path(folder) / "inside", Path(folder) / "counter"
rounds, crash = int(sys.argv[5]), sys.argv[6] == "crash"
print("ready", flush=True)
sys.stdin.readline()
for i in range(rounds):
    exclusion = ge.GeometryExclusion(folder, name, geometry, owner="contender").acquire()
    os.close(os.open(str(marker), os.O_CREAT | os.O_EXCL))  # fails if another owner is inside
    count = int(counter.read_text())
    time.sleep(random.random() / 500)
    counter.write_text(str(count + 1))
    marker.unlink()
    if crash and i == rounds - 1:
        os._exit(0)  # exits as the owner, like a crash
    exclusion.release()
"""


def test_processes_that_contend_for_a_dead_owners_lock_never_overlap(tmp_path):
    """Review (Greptile, CodeRabbit): two callers could take over one stale lock."""
    (tmp_path / "counter").write_text("0")
    with _foreign_owner(tmp_path, "P") as (_lock, dead):
        children = [_start_child(_CONTENDER, tmp_path, "P", "01", 5 if i % 2 else 25,
                                 "crash" if i % 2 else "release") for i in range(8)]
        try:
            for child in children:
                assert child.stdout.readline().strip() == "ready"
            for child in children:
                child.stdin.write("go\n")
                child.stdin.flush()
            dead.kill()  # every contender now competes for the dead owner's lock
            assert [child.wait(120) for child in children] == [0] * len(children)
        finally:
            for child in children:
                child.kill()
                child.communicate()
    assert (tmp_path / "counter").read_text() == str(4 * 25 + 4 * 5)
    assert not (tmp_path / "inside").exists()


def test_another_thread_of_this_process_must_wait(tmp_path):
    held, done = threading.Event(), threading.Event()

    def other():
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="thread"):
            held.set()
            done.wait(5)

    t = threading.Thread(target=other)
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(ge.GeometryExclusionHeldError, match="thread"):
            ge.GeometryExclusion(tmp_path, "P", "01", owner="main", wait=0.3).acquire()
        with pytest.raises(ge.GeometryExclusionHeldError):
            ge.check_geometry_not_excluded(tmp_path, "P", "01", wait=0)
    finally:
        done.set()
        t.join(5)
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="main", wait=1):
        pass


def test_waiter_without_a_limit_acquires_once_the_owner_exits(tmp_path):
    assert ge.DEFAULT_WAIT_SECONDS is None
    with _foreign_owner(tmp_path, "P") as (_lock, child):
        timer = threading.Timer(0.4, child.kill)
        timer.start()
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="second") as second:
            assert second.held and second.waited_seconds > 0
        timer.join()


def test_file_system_without_locks(tmp_path, monkeypatch):
    """The Rust route cannot own the geometry there; native launches proceed."""
    def unsupported(fd, lock):
        raise OSError(errno.EINVAL, "no byte-range locks")

    monkeypatch.setattr(ge, "_set_os_lock", unsupported)
    with pytest.raises(ge.GeometryExclusionUnavailableError) as info:
        ge.GeometryExclusion(tmp_path, "P", "01", owner="rust").acquire()
    assert info.value.unsupported
    assert ge.acquire_launch_gate(tmp_path, "P", "01", owner="native", purpose="launch") is None
    # A lock file that cannot be opened may belong to a live owner: refuse.
    with pytest.raises(ge.GeometryExclusionUnavailableError) as info:
        ge.acquire_launch_gate(tmp_path / "missing", "P", "01", owner="native", purpose="launch")
    assert not info.value.unsupported


def test_project_copy_does_not_inherit_a_live_lock(tmp_path):
    """Review (CodeRabbit): a copy made while the source is locked can launch."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "P.g01").write_text("Geom Title=G", encoding="utf-8")
    with _foreign_owner(source, "P") as (lock, _child):
        staged = tmp_path / "staged"
        shutil.copytree(source, staged, ignore=RasUtils.ignore_windows_reserved)
        assert {p.name for p in staged.iterdir()} == {"P.g01"}
        # A copy made by other means succeeds too and carries no lock.
        plain = tmp_path / "plain"
        shutil.copytree(source, plain)
        assert (plain / lock.name).is_file()
        for copy in (staged, plain):
            with ge.GeometryExclusion(copy, "P", "01", owner="me", wait=0) as exclusion:
                assert exclusion.held
        assert not _is_free(source, "P")


def test_compute_plan_native_launch_honours_a_held_exclusion(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    with _foreign_owner(tmp_path) as (lock, _child):
        result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                      max_runtime=0.2)  # also bounds the wait
        assert not _is_free(tmp_path)
    details = result.execution_details
    assert not result.success and not calls["ran"]
    assert details["failure_stage"] == "geometry_exclusion"
    assert str(lock) in details["failure_detail"]


def test_compute_plan_native_launch_releases_the_exclusion(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False)
    assert result.success and calls["ran"]
    assert _is_free(tmp_path)


def test_compute_plan_releases_the_exclusion_when_the_launch_fails(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    held = []

    def fail(*args, **kwargs):
        held.append(not _is_free(tmp_path))
        raise OSError("cannot start")

    monkeypatch.setattr(subprocess, "Popen", fail)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False)
    assert not result.success and held == [True] and _is_free(tmp_path)


def test_compute_plan_rust_holds_the_exclusion_from_check_through_write(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: seen.append(("inventory", not _is_free(tmp_path)))
        or SimpleNamespace(complete=True, matched=[])))
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")

    def fake_select(*args, **kwargs):
        seen.append(("write", not _is_free(tmp_path)))
        assert kwargs["keep_backup"] is True
        return sel

    monkeypatch.setattr(pe, "select_and_run_rust", fake_select)
    RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                         preprocess_engine="rust")
    assert ("inventory", True) in seen and ("write", True) in seen
    assert calls["ran"] and _is_free(tmp_path)


def test_compute_plan_rust_refuses_while_another_owner_holds_the_geometry(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust wrote a held geometry"))
    with _foreign_owner(tmp_path):
        result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                      preprocess_engine="rust", max_runtime=0.2)
    details = result.execution_details
    assert not result.success and not calls["ran"]
    assert details["failure_stage"] == "rust_preprocess"
    assert details["failure_type"] == "GeometryExclusionHeldError"


@pytest.mark.parametrize("engine, runs", [("rust", False), ("auto", True)])
def test_compute_plan_engine_choice_without_lock_support(monkeypatch, tmp_path, simulated_tcu, engine, runs):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    def unsupported(fd, lock):
        raise OSError(errno.ENOLCK, "no locks")

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(ge, "_set_os_lock", unsupported)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust wrote without a lock"))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine=engine)
    assert bool(result.success) is calls["ran"] is runs
    if runs:
        selection = result.execution_details["preprocess_engine"]
        assert selection["engine_used"] == "native" and "cannot be locked" in selection["fallback_reason"]


def test_run_geometry_preprocessor_rust_holds_the_exclusion(stub_project, geom, fake_engine, monkeypatch):
    ras_obj, _native = stub_project
    real = pe.select_and_run_rust
    held = []

    def spy(*args, **kwargs):
        held.append(not _is_free(geom.parent, "Hook"))
        return real(*args, **kwargs)

    monkeypatch.setattr(pe, "select_and_run_rust", spy)
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine)
    assert result.success and held == [True] and _is_free(geom.parent, "Hook")


def test_run_geometry_preprocessor_rust_fails_on_a_held_geometry(stub_project, geom, fake_engine, monkeypatch):
    ras_obj, native = stub_project
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust wrote a held geometry"))
    before = _sha(geom)
    with _foreign_owner(geom.parent, "Hook"):
        result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                            rust_engine_path=fake_engine, max_wait=0.3)
    assert not result.success and "OtherCaller" in result.error and not native
    assert result.timed_out
    assert _sha(geom) == before


def test_auto_fallback_does_not_hold_the_exclusion_through_the_native_run(stub_project, geom, fake_engine,
                                                                         monkeypatch):
    ras_obj, _native = stub_project
    free = []
    real = GeomPreprocessor._run_native_geometry_preprocessor

    def spy(*args, **kwargs):
        free.append(_is_free(geom.parent, "Hook"))
        return real(*args, **kwargs)

    monkeypatch.setattr(GeomPreprocessor, "_run_native_geometry_preprocessor", staticmethod(spy))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pe.PreprocessEngineSelection(
        requested="auto", engine_used="native", fallback_reason="refused"))
    GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto",
                                               rust_engine_path=fake_engine)
    assert free == [True]


def test_native_geometry_launch_waits_only_within_max_wait(monkeypatch, tmp_path):
    """Review (Greptile): the gate waited 30 s whatever ``max_wait`` was."""
    lifecycle = runpy.run_path(str(Path(__file__).with_name("test_geom_preprocessor_persistence.py")))
    with _foreign_owner(tmp_path, "Synthetic"):
        started = time.monotonic()
        result, launched = lifecycle["project_run"](tmp_path, monkeypatch, max_wait=0.5)
        assert time.monotonic() - started < 20
    assert not result.success and result.timed_out and not launched
    assert "OtherCaller" in result.error
    assert not list(tmp_path.glob("*.preprocess-*.bak"))  # nothing was touched


def test_native_geometry_launch_does_not_start_after_max_wait(monkeypatch, tmp_path):
    """Review (Greptile): the geometry can come free after the budget is spent."""
    module = sys.modules["ras_commander.geom.GeomPreprocessor"]
    real = module.acquire_launch_gate

    def late(*args, **kwargs):
        gate = real(*args, **kwargs)
        time.sleep(0.6)
        return gate

    monkeypatch.setattr(module, "acquire_launch_gate", late)
    lifecycle = runpy.run_path(str(Path(__file__).with_name("test_geom_preprocessor_persistence.py")))
    result, launched = lifecycle["project_run"](tmp_path, monkeypatch, max_wait=0.5)
    assert not result.success and result.timed_out and not launched
    assert _is_free(tmp_path, "Synthetic")


def _preprocess_route(monkeypatch, tmp_path, **options):
    import test_702_plan_selection as route

    prj = route._write_project(tmp_path)
    ras_obj = route._PreprocessRas(tmp_path, route._make_executable(tmp_path, route.RELEASE_702), "7.0.2")
    process, launches, _terminated = route._patch_preprocess_route(monkeypatch, tmp_path, **options)
    return route, prj, ras_obj, process, launches


def test_preprocess_plan_holds_the_gate_until_hec_ras_is_visible(monkeypatch, tmp_path):
    """Review (Greptile, CodeRabbit): Popen returns the Python launcher, which the
    Rust route's process inventory does not list."""
    import psutil

    from ras_commander import RasPreprocess

    route, _prj, ras_obj, process, launches = _preprocess_route(monkeypatch, tmp_path)
    base = route.raspreprocess_module.BcoMonitor
    children, free = [], []
    real_process = psutil.Process

    def fake_process(pid=None):
        if pid != process.pid:
            return real_process(pid)
        return SimpleNamespace(children=lambda recursive: children, create_time=lambda: 1.0)

    class Monitor(base):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.blocking_condition = kwargs["blocking_condition"]

        def monitor_until_signal(self, launched):
            for name in (None, "conhost.exe", "Ras.exe"):
                children[:] = [SimpleNamespace(name=lambda name=name: name)] if name else []
                self.blocking_condition()
                free.append(_is_free(tmp_path, "Demo", "03"))
            return super().monitor_until_signal(launched)

    monkeypatch.setattr(psutil, "Process", fake_process)
    monkeypatch.setattr(route.raspreprocess_module, "BcoMonitor", Monitor)
    result = RasPreprocess.preprocess_plan("03", ras_object=ras_obj, clear_existing=False,
                                           fix_line_endings=False, require_linux_solver_ready=False,
                                           dialog_watchdog=False)
    assert result.success, result.error
    assert len(launches) == 1 and free == [False, False, True]


@pytest.mark.skipif(os.name != "nt", reason="uses a Windows console program as the stand-in")
def test_gate_release_follows_the_real_process_tree(monkeypatch, tmp_path):
    from ras_commander import RasPreprocess, _process_inspection

    monkeypatch.setattr(_process_inspection, "_RAS_PROCESS_NAMES", frozenset({"ping.exe"}))
    gate = ge.GeometryExclusion(tmp_path, "P", "01", owner="launch").acquire()
    launcher = _POPEN([sys.executable, "-c",
                       "import subprocess, sys; sys.stdin.readline(); "
                       "subprocess.call(['ping', '-n', '60', '127.0.0.1'], stdout=subprocess.DEVNULL)"],
                      stdin=subprocess.PIPE, text=True)
    try:
        assert not RasPreprocess._release_gate_when_visible(gate, launcher.pid) and gate.held
        launcher.stdin.write("go\n")
        launcher.stdin.flush()
        deadline = time.monotonic() + 60
        while not RasPreprocess._release_gate_when_visible(gate, launcher.pid):
            assert launcher.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        assert not gate.held and _is_free(tmp_path, "P")
    finally:
        RasPreprocess._terminate_process_tree(launcher)
        launcher.communicate()
        gate.release()


@pytest.mark.parametrize("options", [{"signal": False}, {"raise_error": RuntimeError("monitor exploded")}])
def test_preprocess_plan_releases_the_gate_on_every_exit(monkeypatch, tmp_path, options):
    from ras_commander import RasPreprocess

    route, prj, ras_obj, _process, launches = _preprocess_route(monkeypatch, tmp_path, **options)
    raises = pytest.raises(RuntimeError, match="exploded") if "raise_error" in options else contextlib.nullcontext()
    with raises:
        result = RasPreprocess.preprocess_plan("03", ras_object=ras_obj, max_wait=2, clear_existing=False,
                                               dialog_watchdog=False)
        assert not result.success
    assert len(launches) == 1 and _is_free(tmp_path, "Demo", "03")
    route._assert_pristine(prj)


def test_preprocess_plan_refuses_a_held_geometry_before_changing_the_project(monkeypatch, tmp_path):
    from ras_commander import RasPreprocess

    route, prj, ras_obj, _process, launches = _preprocess_route(monkeypatch, tmp_path)
    with _foreign_owner(tmp_path, "Demo", "03"):
        result = RasPreprocess.preprocess_plan("03", ras_object=ras_obj, max_wait=0.3, dialog_watchdog=False)
    assert not result.success and result.timed_out and "OtherCaller" in result.error
    assert not launches
    route._assert_pristine(prj)


def test_remote_dispatch_refuses_a_held_geometry(monkeypatch, tmp_path):
    from ras_commander.remote import Execution

    monkeypatch.setattr(ge, "DEFAULT_WAIT_SECONDS", 0.0)
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="TestProject")
    monkeypatch.setattr(GeomPreprocessor, "_resolve_plan_path", staticmethod(lambda p, r: tmp_path / "TestProject.p01"))
    monkeypatch.setattr(GeomPreprocessor, "_resolve_geometry_number", staticmethod(lambda path, p, r: "01"))
    worker = SimpleNamespace(worker_id="w", worker_type="psexec")
    import importlib

    psexec = importlib.import_module("ras_commander.remote.PsexecWorker")
    monkeypatch.setattr(psexec, "execute_psexec_plan", lambda **k: pytest.fail("staged a held geometry"))
    with _foreign_owner(tmp_path):
        with pytest.raises(ge.GeometryExclusionHeldError, match="remote execution of plan 01"):
            Execution._check_source_geometry_exclusion("01", ras_obj)
        result = Execution._execute_single_plan(worker, "01", ras_obj, 1, False, False, False, 1)
    assert not result.success and "OtherCaller" in result.error_message


# ------------------------------------------- 2 + 3. resume record and backup


def _write_result(tmp_path: Path, payload: bytes = b"complete plan hdf") -> Path:
    result = tmp_path / "TestProject.p01.hdf"
    result.write_bytes(payload)
    return result


def test_rust_resume_rejects_only_a_bound_failed_check(tmp_path, monkeypatch):
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="TestProject")
    result = _write_result(tmp_path)
    monkeypatch.setattr(RasCmdr, "_plan_result_path", staticmethod(lambda p, r, fmt: result))
    record = tmp_path / ("TestProject.p01.hdf" + RasCmdr.RUST_CHECK_SUFFIX)

    # No record: eligible (results from before the record existed, native runs).
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    assert RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=False) == record
    stored = json.loads(record.read_text(encoding="utf-8"))
    assert stored["rust_tables_used"] is False and stored["size"] == result.stat().st_size
    assert not RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")
    # Only a "rust" resume is restricted.
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "native", "hdf")
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "auto", "hdf")

    # A result rewritten after the record no longer matches it: eligible.
    _write_result(tmp_path, b"a later native run")
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    # A passing record keeps the result eligible.
    RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=True)
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    # An unreadable record never lets a resume skip.
    record.write_text("{broken", encoding="utf-8")
    assert not RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")


@pytest.mark.parametrize("engine, reruns", [("rust", True), ("native", False)])
def test_skip_existing_rust_resume_reruns_a_rejected_result(monkeypatch, tmp_path, simulated_tcu,
                                                            engine, reruns):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    result_path = _write_result(tmp_path)
    monkeypatch.setattr(RasCmdr, "_plan_result_path", staticmethod(lambda p, r, fmt: result_path))
    monkeypatch.setattr(RasCmdr, "_verify_result", staticmethod(lambda *a, **k: True))
    RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=False)
    monkeypatch.setattr(pe, "select_and_run_rust",
                        lambda *a, **k: _rust_selection(tmp_path / "TestProject.g01.hdf"))
    RasCmdr.compute_plan("01", ras_object=ras_obj, skip_existing=True, dialog_watchdog=False,
                         preprocess_engine=engine)
    assert calls["ran"] is reruns


def test_rejected_run_keeps_the_backup_and_records_the_check(monkeypatch, tmp_path, simulated_tcu):
    from ras_commander.hdf import HdfResultsPlan
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    backup = tmp_path / "TestProject.g01.hdf.abc123.pre-rust.bak"
    backup.write_bytes(b"pre-attempt geometry")
    sel.geometry_backup = str(backup)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    monkeypatch.setattr(RasCmdr, "_fresh_compute_messages", staticmethod(
        lambda *a, **k: "Geometric Preprocessor\nFinished Processing Geometry"))
    monkeypatch.setattr(HdfResultsPlan, "get_compute_messages", staticmethod(lambda *a, **k: ""))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert calls["ran"] and not result.success
    assert details["failure_stage"] == "rust_preprocess_tables_recomputed"
    assert backup.is_file() and str(backup) in details["failure_detail"]
    assert details["preprocess_engine"]["geometry_backup"] == str(backup)
    records = list(tmp_path.glob("*" + RasCmdr.RUST_CHECK_SUFFIX))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["rust_tables_used"] is False


def test_verified_run_discards_the_backup(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    backup = tmp_path / "TestProject.g01.hdf.abc123.pre-rust.bak"
    backup.write_bytes(b"pre-attempt geometry")
    sel.geometry_backup = str(backup)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    assert result.success, result.execution_details
    assert not backup.exists()
    assert result.execution_details["preprocess_engine"]["geometry_backup"] is None
    records = list(tmp_path.glob("*" + RasCmdr.RUST_CHECK_SUFFIX))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["rust_tables_used"] is True


def test_backup_that_cannot_be_deleted_does_not_skip_the_project_restore(monkeypatch, tmp_path, simulated_tcu):
    """Review (Greptile, CodeRabbit): a Windows file lock on the backup skipped it."""
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    module = sys.modules["ras_commander.RasCmdr"]
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    backup = tmp_path / "TestProject.g01.hdf.abc123.pre-rust.bak"
    backup.write_bytes(b"pre-attempt geometry")
    sel.geometry_backup = str(backup)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    real_unlink = Path.unlink

    def locked_unlink(self, *args, **kwargs):
        if self.name == backup.name:
            raise PermissionError(13, "in use by another process")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_unlink)
    restored = []

    class Guard:
        applied = False

        def __init__(self, *args, **kwargs):
            pass

        def apply(self):
            self.applied = True

        def restore(self, *, owned_quiescent):
            restored.append(owned_quiescent)
            return SimpleNamespace(ok=True, detail="")

        def to_dict(self):
            return {}

    monkeypatch.setattr(module, "single_plan_project_required", lambda **k: True)
    monkeypatch.setattr(module, "SinglePlanProjectTransaction", Guard)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert calls["ran"] and restored == [True]
    assert result.success, details
    assert backup.is_file() and details["preprocess_engine"]["geometry_backup"] == str(backup)
    assert details["geometry_backup_cleanup_error"]["error_type"] == "PermissionError"


def test_selector_keeps_the_backup_only_when_asked(geom, ras_702, fake_engine):
    before = geom.read_bytes()
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                                 keep_backup=True)
    backup = Path(sel.geometry_backup)
    assert backup.is_file() and backup.read_bytes() == before
    assert sel.to_dict()["geometry_backup"] == str(backup)
    pe.discard_geometry_backup(sel)
    assert not backup.exists() and sel.geometry_backup is None
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert sel.geometry_backup is None and not list(geom.parent.glob("*.pre-rust.bak"))


# ------------------------------------------------------ 4. geometry metadata


def test_write_target_comes_from_geom_df(ras_702, geom):
    assert pe.rust_geometry_hdf(ras_702, "1") == geom
    pe._check_geometry_metadata(ras_702, "01", geom)


@pytest.mark.parametrize("case", ["unlisted", "duplicated", "hdf-path", "text-name", "target", "no-geom-df"])
def test_geometry_metadata_mismatch_is_refused(ras_702, geom, fake_engine, case):
    df = _geom_df(geom.parent, "Hook")
    target = geom
    if case == "unlisted":
        df = _geom_df(geom.parent, "Hook", ("02",))
    elif case == "duplicated":
        df = pd.concat([df, df])
    elif case == "hdf-path":
        df.loc[0, "hdf_path"] = str(geom.parent / "Other.g01.hdf")
    elif case == "text-name":
        df.loc[0, "full_path"] = str(geom.parent / "Hook.g02")
    elif case == "target":
        target = geom.parent / "Copy.g01.hdf"
        target.write_bytes(geom.read_bytes())
    ras_702.geom_df = None if case == "no-geom-df" else df
    before = _sha(target)
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", target, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-metadata-mismatch"
    sel = pe.select_and_run_rust("01", "01", target, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and "geometry-metadata-mismatch" in sel.fallback_reason
    assert _sha(target) == before


def test_harness_geometry_selector_uses_geom_df(tmp_path):
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="Proj",
                              geom_df=_geom_df(tmp_path, "Proj", ("01", "03")))
    assert rp._resolve_geom(ras_obj, 3) == ("03", tmp_path / "Proj.g03")
    assert rp._resolve_geom(ras_obj, "g01") == ("01", tmp_path / "Proj.g01")
    assert rp._resolve_geom(ras_obj, tmp_path / "Proj.g03.hdf") == ("03", tmp_path / "Proj.g03")
    with pytest.raises(ValueError, match="does not list g02"):
        rp._resolve_geom(ras_obj, "02")
    with pytest.raises(ValueError, match="does not match"):
        rp._resolve_geom(ras_obj, "Other.g01")


@pytest.mark.parametrize("selector", [1, "Proj.g01"])
def test_harness_geometry_selector_refuses_another_recorded_hdf(tmp_path, selector):
    """Review (CodeRabbit): the Rust route refuses this metadata, so the harness must."""
    df = _geom_df(tmp_path, "Proj")
    df.loc[0, "hdf_path"] = str(tmp_path / "Other.g01.hdf")
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="Proj", geom_df=df)
    with pytest.raises(ValueError, match="Other.g01.hdf"):
        rp._resolve_geom(ras_obj, selector)


# ------------------------------------------------------- 5. cleanup options


def test_clear_geompre_is_a_native_request(stub_project, fake_engine, monkeypatch):
    ras_obj, native = stub_project
    with pytest.raises(ValueError, match="clear_geompre"):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                   rust_engine_path=fake_engine, clear_geompre=True)
    assert not native
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran"))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto",
                                                        rust_engine_path=fake_engine, clear_geompre=True)
    assert result.success and native == ["01"]
    assert "clear_geompre" in result.preprocess_engine["fallback_reason"]
    assert ras_obj.native_kwargs["clear_geompre"] is True


@pytest.mark.parametrize("clear_messages", [True, False])
def test_rust_route_honours_clear_messages(stub_project, fake_engine, monkeypatch, clear_messages):
    ras_obj, _native = stub_project
    cleared = []
    monkeypatch.setattr(GeomPreprocessor, "_wait_for_previous_native_exit", staticmethod(
        lambda prj, plan, tmp, *, paths_to_clear, timeout_seconds: cleared.extend(paths_to_clear)))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine,
                                                        clear_messages=clear_messages)
    assert result.success
    names = {Path(p).name for p in cleared}
    if clear_messages:
        assert {"Hook.p01.computeMsgs.txt", "Hook.bco01", "Hook.p01.data_errors.txt"} <= names
    else:
        assert not names


# ------------------------------------------------- 6. harness and selector


def _packed(counts):
    counts = np.asarray(counts, np.int32)
    starts = np.concatenate([[0], np.cumsum(counts)[:-1]]).astype(np.int32)
    return np.stack([starts, counts], axis=1)


def test_info_change_needs_both_values_tables():
    native = {"Faces Profile Info": _packed([2, 2])}
    rust = {"Faces Profile Info": _packed([2, 3])}
    assert rp._differing_owners("Faces Profile Info", native, rust) is None
    native["Faces Profile Values"] = np.zeros((4, 2), np.float32)
    rust["Faces Profile Values"] = np.zeros((5, 2), np.float32)
    assert rp._differing_owners("Faces Profile Info", native, rust).tolist() == [False, True]


def test_dtype_change_is_never_attributed_to_an_owner():
    native = {"Faces Minimum Elevation": np.array([1.0, 2.0], np.float32)}
    rust = {"Faces Minimum Elevation": np.array([1.0, 2.0], np.float64)}
    assert rp._differing_owners("Faces Minimum Elevation", native, rust) is None
    info = _packed([2, 2])
    native = {"Faces Profile Info": info, "Faces Profile Values": np.zeros((4, 2), np.float32)}
    rust = {"Faces Profile Info": info, "Faces Profile Values": np.zeros((4, 2), np.float64)}
    assert rp._differing_owners("Faces Profile Values", native, rust) is None
    assert rp._differing_owners("Faces Profile Info", native, rust) is None


def test_v1_classification_keeps_a_dtype_change_a_mismatch():
    faces = np.array([[0, 1], [1, 2]], np.int32)
    native = {"Faces FacePoint Indexes": faces,
              "Faces Profile Info": _packed([2, 2]), "Faces Profile Values": np.zeros((4, 2), np.float32),
              "Faces Minimum Elevation": np.array([1.0, 2.0], np.float32)}
    rust = dict(native, **{"Faces Profile Values": np.ones((4, 2), np.float32),
                           "Faces Minimum Elevation": np.array([1.0, 2.0], np.float64)})
    comparison = rp.RustDatasetComparison(area="A", dataset="Faces Minimum Elevation", category="product",
                                          status="different", passed=False)
    entries = rp.classify_v1_differences("A", native, rust, [comparison], lambda ids: np.ones(len(ids), bool),
                                         {"id": rp.V1_NOTICE_ID})
    assert not entries and comparison.passed is False and comparison.status == "different"
    assert any("not classifiable" in label for label in comparison.labels)


def test_product_values_missing_from_both_sides_is_reported():
    info = _packed([1, 1])
    comparisons = rp.compare_area_arrays("A", {"Faces Profile Info": info}, {"Faces Profile Info": info})
    by_name = {c.dataset: c for c in comparisons}
    assert by_name["Faces Profile Values"].status == "missing_both"
    assert by_name["Faces Profile Values"].passed is False
    explicit = rp.compare_area_arrays("A", {}, {}, datasets=["Cells Minimum Elevation"])
    assert explicit[0].status == "missing_both" and not explicit[0].passed


def test_references_are_compared_by_target_and_region(tmp_path):
    path = tmp_path / "refs.h5"
    with h5py.File(path, "w") as f:
        x, y = f.create_dataset("x", data=np.arange(10)), f.create_dataset("y", data=np.arange(10))
        refs = f.create_dataset("refs", (2,), dtype=h5py.ref_dtype)
        refs[0], refs[1] = x.ref, x.ref
        other = f.create_dataset("other", (2,), dtype=h5py.ref_dtype)
        other[0], other[1] = x.ref, y.ref
        regions = f.create_dataset("regions", (2,), dtype=h5py.regionref_dtype)
        regions[0], regions[1] = x.regionref[1:3], x.regionref[2:4]
        f.attrs["target"] = y.ref
    with h5py.File(path, "r") as f:
        same = rp._value_bytes(f["refs"][()], f)
        assert same != rp._value_bytes(f["other"][()], f)
        assert b"/x" in same and b"/y" in rp._value_bytes(f["other"][()], f)
        first, second = (rp._value_bytes(r, f) for r in f["regions"][()])
        assert first != second and b"hyperslabs" in first
        assert b"/y" in rp._value_bytes(f.attrs["target"], f)
        with pytest.raises(TypeError, match="without the file"):
            rp._value_bytes(f["refs"][()])
    before = pe._hash_datasets(path, ["refs"])
    with h5py.File(path, "r+") as f:
        f["refs"][1] = f["y"].ref  # same repr() family, different target
    assert pe._hash_datasets(path, ["refs"]) != before


def test_exact_deadline_is_spent(geom, ras_702, fake_engine, monkeypatch):
    """Review (CodeRabbit): elapsed == timeout counts as expired, as remaining() does."""
    import time as _time

    class Clock:
        now = 0.0

        def perf_counter(self):
            return self.now

        def __getattr__(self, name):
            return getattr(_time, name)

    clock = Clock()
    monkeypatch.setattr(pe, "time", clock)
    real = pe._hash_group_attributes

    def exactly_at_deadline(path, names):
        clock.now = 60.0
        return real(path, names)

    monkeypatch.setattr(pe, "_hash_group_attributes", exactly_at_deadline)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="ran out while verifying"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                               timeout=60.0)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))
