"""Exit status of short-lived HEC-RAS preprocessing helpers.

``psutil.Process.wait()`` opens a Windows handle by PID only when it runs and
returns ``None`` once the process has exited with no handle left open. HEC-RAS
starts short-lived helpers (``PipeServer.exe``, ``conhost.exe``,
``RasPlotDriver.exe``) during preprocessing. When one exited before the waiter
thread ran, the completion check reported ``exit status None`` and FAILED a
successful run. The Windows tests use real processes whose parent has exited,
so no handle other than RAS Commander's keeps their exit code. Each child stays
alive until the test creates its release file, so no test depends on timing.

The fake-handle tests cover the watcher's control flow on every platform.
"""

import math
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest

from ras_commander.geom.GeomPreprocessor import GeomPreprocessor as GP
from ras_commander.geom.GeomPreprocessor import _NativeExitHandle

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows process handles")


def _orphan(exit_code: int, release) -> psutil.Process:
    """Start a process whose launcher exits at once, leaving no other handle.

    The process runs until ``release`` exists, then exits with ``exit_code``.
    A 120 s fallback (exit code 99) keeps a failed test from leaking it.
    """
    child_code = (
        "import os, sys, time\n"
        "stop = time.monotonic() + 120\n"
        f"while not os.path.exists({str(release)!r}):\n"
        "    if time.monotonic() > stop:\n"
        "        sys.exit(99)\n"
        "    time.sleep(0.01)\n"
        f"sys.exit({exit_code})\n"
    )
    python = getattr(sys, "_base_executable", sys.executable)
    launcher = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([{python!r}, '-c', {child_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
    )
    out = subprocess.run(
        [python, "-c", launcher], capture_output=True, text=True, check=True
    )
    return psutil.Process(int(out.stdout.strip()))


def _finish(record, timeout=60.0):
    stop = time.monotonic() + timeout
    while not record["finished"]:
        assert time.monotonic() < stop, "waiter did not finish"
        time.sleep(0.02)
    return record


@pytest.fixture
def release(tmp_path):
    path = tmp_path / "release"
    yield path
    path.touch()  # never leave a child waiting


class _ReleaseThenStart(threading.Thread):
    """Start the waiter only after the watched child has exited.

    By then RAS Commander's handle is the only one keeping the exit code.
    """

    release = None
    child = None

    def start(self):
        type(self).release.touch()
        stop = time.monotonic() + 60
        # Poll for the exit without keeping a handle of our own open.
        while _alive(type(self).child):
            assert time.monotonic() < stop, "child did not exit after release"
            time.sleep(0.02)
        super().start()


def _alive(child) -> bool:
    try:
        child.wait(timeout=0)
    except psutil.TimeoutExpired:
        return True
    return False


@windows_only
@pytest.mark.parametrize("code", [0, 7])
def test_exit_code_survives_a_late_waiter_thread(monkeypatch, release, code):
    child = _orphan(code, release)
    _ReleaseThenStart.release = release
    _ReleaseThenStart.child = child
    monkeypatch.setattr(threading, "Thread", _ReleaseThenStart)
    record = _finish(GP._watch_preprocess_child(child, time.monotonic() + 60))
    assert record["error"] is None
    assert record["exit_code"] == code


@windows_only
def test_infinite_deadline_waits_for_the_exit(release):
    # max_wait=None (the default) yields deadline=math.inf.
    child = _orphan(5, release)
    record = GP._watch_preprocess_child(child, math.inf)
    assert not record["finished"]
    release.touch()
    record = _finish(record)
    assert record["error"] is None
    assert record["exit_code"] == 5


@windows_only
def test_nonzero_exit_still_fails_the_completion_wait(monkeypatch, release):
    child = _orphan(3, release)
    record = GP._watch_preprocess_child(child, time.monotonic() + 60)
    release.touch()
    _finish(record)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child("x.tmp.hdf", time.time(), 60, (record,))
    assert any("exit status 3" in error for error in result["errors"])


@windows_only
def test_exited_child_held_by_another_handle_reports_its_exit_code(release):
    """An exited process stays openable while any process holds a handle to it."""
    child = _orphan(7, release)
    other = _NativeExitHandle.open(child.pid, child.create_time())
    try:
        release.touch()
        assert other.wait(60) == (7, False)
        # Windows can list the PID for a moment after the exit is signalled.
        stop = time.monotonic() + 60
        while psutil.pid_exists(child.pid):
            assert time.monotonic() < stop, "exited child is still listed"
            time.sleep(0.02)
        record = _finish(GP._watch_preprocess_child(child, time.monotonic() + 60))
    finally:
        other.close()
    assert record["error"] is None
    assert record["exit_code"] == 7


@windows_only
def test_child_gone_before_its_handle_opens_is_unverified_not_success(monkeypatch):
    # A PID that was never assigned takes the same OpenProcess failure as a
    # child whose process object is gone. A real exited child is not reliable
    # here: ``psutil.pid_exists`` turns False at exit, but OpenProcess still
    # succeeds while another process (antivirus, for example) holds a handle.
    child = _FakeChild()
    child.pid = 2147483644
    assert not psutil.pid_exists(child.pid)
    record = GP._watch_preprocess_child(child, time.monotonic() + 60)
    assert record["finished"] and record["exit_code"] is None
    assert "exit status unobservable" in record["error"]
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child("x.tmp.hdf", time.time(), 60, (record,))
    assert result["errors"]


@windows_only
def test_reused_pid_is_not_accepted_as_the_child(release):
    child = _orphan(0, release)
    with pytest.raises(psutil.NoSuchProcess, match="different process"):
        _NativeExitHandle.open(child.pid, child.create_time() + 100.0)
    # The real identity is accepted at the precision psutil reports.
    _NativeExitHandle.open(child.pid, child.create_time()).close()


@windows_only
def test_psutil_reports_sub_second_creation_times():
    # The 0.01 s identity tolerance needs psutil >= 5.7.0 (1 us precision);
    # older releases truncated Windows creation times to whole seconds.
    major, minor = (int(part) for part in psutil.__version__.split(".")[:2])
    assert (major, minor) >= (5, 7)


@windows_only
def test_wait_timeout_is_reported(release):
    child = _orphan(0, release)
    record = _finish(GP._watch_preprocess_child(child, time.monotonic() + 0.3))
    assert record["timed_out"] is True
    assert "timed out" in record["error"]


# ---------------------------------------------------------------- all platforms


class _FakeChild:
    pid = 4242

    def create_time(self):
        return 1700000000.25

    def is_running(self):
        return False


class _FakeHandle:
    def __init__(self, result=(0, False), exc=None):
        self.result, self.exc = result, exc
        self.timeouts, self.closed = [], False

    def wait(self, timeout):
        self.timeouts.append(timeout)
        if self.exc is not None:
            raise self.exc
        return self.result

    def close(self):
        self.closed = True


def _native(monkeypatch, handle):
    monkeypatch.setattr(GP, "_NATIVE_EXIT_HANDLES", True)
    monkeypatch.setattr(_NativeExitHandle, "open", classmethod(lambda cls, pid, ct: handle))


def test_infinite_deadline_reaches_the_native_wait_as_no_limit(monkeypatch):
    handle = _FakeHandle(result=(0, False))
    _native(monkeypatch, handle)
    record = _finish(GP._watch_preprocess_child(_FakeChild(), math.inf))
    assert handle.timeouts == [None]
    assert record["error"] is None and record["exit_code"] == 0
    assert handle.closed


@pytest.mark.parametrize("exc", [OverflowError("int too large"), RuntimeError("boom")])
def test_unexpected_wait_exception_is_recorded_not_a_silent_none(monkeypatch, exc):
    handle = _FakeHandle(exc=exc)
    _native(monkeypatch, handle)
    record = _finish(GP._watch_preprocess_child(_FakeChild(), time.monotonic() + 60))
    assert record["exit_code"] is None
    assert record["error"] == (
        f"preprocessing child wait failed: {type(exc).__name__}: {exc}"
    )
    assert handle.closed
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child("x.tmp.hdf", time.time(), 60, (record,))
    assert result["errors"]


def test_failed_thread_start_closes_the_handle(monkeypatch):
    handle = _FakeHandle()
    _native(monkeypatch, handle)

    class NoThreads(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading, "Thread", NoThreads)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        GP._watch_preprocess_child(_FakeChild(), time.monotonic() + 60)
    assert handle.closed


class _FakeFunction:
    """Stands in for a ctypes foreign function (accepts argtypes/restype)."""

    def __init__(self, body):
        self.body = body

    def __call__(self, *args):
        return self.body(*args)


class _FakeKernel32:
    """Records WaitForSingleObject's millisecond argument."""

    def __init__(self):
        self.milliseconds = []

        def wait(handle, milliseconds):
            self.milliseconds.append(milliseconds)
            return 0  # WAIT_OBJECT_0

        def exit_code(handle, code_ref):
            code_ref._obj.value = 0
            return 1

        self.WaitForSingleObject = _FakeFunction(wait)
        self.GetExitCodeProcess = _FakeFunction(exit_code)


@pytest.mark.parametrize(
    "timeout, expected",
    [
        (None, 0xFFFFFFFF),
        (math.inf, 0xFFFFFFFF),
        (1.5, 1500),
        (-2.0, 0),
        (1e12, 0xFFFFFFFE),
    ],
)
def test_native_wait_maps_no_limit_to_infinite(timeout, expected):
    try:
        from ctypes import wintypes  # noqa: F401
    except (ImportError, ValueError):  # pragma: no cover - platform specific
        pytest.skip("ctypes.wintypes unavailable")
    kernel32 = _FakeKernel32()
    assert _NativeExitHandle(kernel32, 1).wait(timeout) == (0, False)
    assert kernel32.milliseconds == [expected]
