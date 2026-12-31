"""Deterministic safety tests for the standalone RasControl watchdog worker."""

from __future__ import annotations

import importlib
import json
import os
import sys

import pytest


watchdog = importlib.import_module("ras_commander._orphan_watchdog")


def test_identity_handshake_records_actual_interpreter_and_does_not_replace(tmp_path):
    path = tmp_path / "worker-identity.json"
    token = "a" * 32
    payload = watchdog._publish_worker_identity(path, token)
    observed = watchdog.psutil.Process(os.getpid())
    assert json.loads(path.read_text(encoding="utf-8")) == payload
    assert payload == {
        "schema": "ras-commander-orphan-watchdog/v1",
        "token": token,
        "pid": os.getpid(),
        "create_time": observed.create_time(),
        "name": observed.name(),
        "exe": observed.exe(),
        "parent_pid": os.getppid(),
        "argv": sys.argv,
    }
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        watchdog._publish_worker_identity(path, "b" * 32)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("token", ["", "a" * 31, "a" * 65, "A" * 32, "../identity"])
def test_identity_handshake_rejects_malformed_nonce_before_writing(tmp_path, token):
    with pytest.raises(ValueError, match="token"):
        watchdog._publish_worker_identity(tmp_path / "identity.json", token)
    assert list(tmp_path.iterdir()) == []


def _worker_args(tmp_path):
    return [
        "--parent-pid", "1", "--parent-create-time", "1", "--parent-name", "python",
        "--ras-pid", "2", "--ras-create-time", "2", "--ras-name", "Ras.exe",
        "--max-runtime", "60", "--lock-file", str(tmp_path / "session.lock"),
    ]


@pytest.mark.parametrize("option,value", [("--identity-file", "identity.json"),
                                          ("--identity-token", "a" * 32)])
def test_identity_arguments_are_an_indivisible_pair(tmp_path, option, value):
    with pytest.raises(SystemExit):
        watchdog._parse_args([*_worker_args(tmp_path), option, value])


@pytest.mark.parametrize("runtime", ["nan", "inf", "-1", "0"])
def test_watchdog_rejects_unbounded_or_invalid_runtime(tmp_path, runtime):
    args = _worker_args(tmp_path)
    args[args.index("--max-runtime") + 1] = runtime
    with pytest.raises(SystemExit):
        watchdog._parse_args(args)


def test_watchdog_never_arms_if_identity_publication_fails(monkeypatch, tmp_path):
    path = tmp_path / "identity.json"
    path.write_text("retained evidence", encoding="utf-8")
    monkeypatch.setattr(watchdog, "_run_watchdog", lambda **_kw: pytest.fail("must not arm"))
    assert watchdog.main([
        *_worker_args(tmp_path), "--identity-file", str(path), "--identity-token", "a" * 32,
    ]) == 2
    assert path.read_text(encoding="utf-8") == "retained evidence"


def test_watchdog_publishes_identity_before_monitoring(monkeypatch, tmp_path):
    path = tmp_path / "identity.json"
    def monitor(**_kwargs):
        assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
        return 0
    monkeypatch.setattr(watchdog, "_run_watchdog", monitor)
    assert watchdog.main([
        *_worker_args(tmp_path), "--identity-file", str(path), "--identity-token", "a" * 32,
    ]) == 0


def test_watchdog_timeout_uses_monotonic_clock_despite_wall_clock_jumps(
    monkeypatch, tmp_path
):
    lock_file = tmp_path / "session.lock"
    lock_file.write_text("evidence", encoding="utf-8")
    class Clock:
        monotonic_values = iter((10.0, 11.0, 13.1))
        @classmethod
        def monotonic(cls): return next(cls.monotonic_values)
        @staticmethod
        def time(): raise AssertionError("watchdog timeout must not use wall clock")
        @staticmethod
        def sleep(_seconds): return None
    exact = watchdog._IdentityInspection(state="exact")
    monkeypatch.setattr(watchdog, "_inspect_process_identity", lambda **_kwargs: exact)
    monkeypatch.setattr(
        watchdog, "_cleanup_after_trigger",
        lambda **_kwargs: (0, watchdog._OwnedProcessCleanupResult(state="absent")),
    )
    assert watchdog._run_watchdog(
        parent_pid=1, parent_create_time=1.0, parent_name="python.exe",
        ras_pid=2, ras_create_time=2.0, ras_name="Ras.exe",
        max_runtime=2.0, lock_file=lock_file, check_interval=0.1,
        time_module=Clock,
    ) == 0


def _run_trigger(tmp_path, process_factory):
    lock_file = tmp_path / "session.lock"
    lock_file.write_text("owned session evidence", encoding="utf-8")
    original_process = watchdog.psutil.Process
    watchdog.psutil.Process = process_factory
    try:
        exit_code, result = watchdog._cleanup_after_trigger(
            lock_file=lock_file,
            ras_pid=42,
            ras_create_time=123.5,
            ras_name="Ras.exe",
            wait_timeout=0.01,
        )
    finally:
        watchdog.psutil.Process = original_process
    return exit_code, result, lock_file


def test_access_denied_retains_lock_and_never_signals(tmp_path):
    signals = []
    constructions = 0

    class InaccessibleProcess:
        def __init__(self, pid):
            nonlocal constructions
            self.pid = pid
            self.generation = constructions
            constructions += 1

        def create_time(self):
            if self.generation:
                raise watchdog.psutil.AccessDenied(self.pid)
            return 123.5

        @staticmethod
        def name():
            return "Ras.exe"

        @staticmethod
        def is_running():
            return True

        def terminate(self):
            signals.append("terminate")

    exit_code, result, lock_file = _run_trigger(tmp_path, InaccessibleProcess)

    assert exit_code != 0
    assert result.state == "access_denied"
    assert "AccessDenied" in result.error
    assert constructions == 2
    assert signals == []
    assert lock_file.read_text(encoding="utf-8") == "owned session evidence"


def test_query_uncertainty_retains_lock_and_never_signals(tmp_path):
    class UnqueryableProcess:
        def __init__(self, _pid):
            raise OSError("query failed")

    exit_code, result, lock_file = _run_trigger(tmp_path, UnqueryableProcess)

    assert exit_code != 0
    assert result.state == "query_failed"
    assert "query failed" in result.error
    assert lock_file.is_file()


def test_pid_reuse_removes_lock_without_signalling_replacement(tmp_path):
    signals = []
    constructions = 0

    class ReusedProcess:
        def __init__(self, pid):
            nonlocal constructions
            self.pid = pid
            self.generation = constructions
            constructions += 1

        def create_time(self):
            return 123.5 if self.generation == 0 else 999.0

        @staticmethod
        def name():
            return "Ras.exe"

        @staticmethod
        def is_running():
            return True

        def terminate(self):
            signals.append("terminate")

        def kill(self):
            signals.append("kill")

    exit_code, result, lock_file = _run_trigger(tmp_path, ReusedProcess)

    assert exit_code == 0
    assert result.state == "pid_reused"
    assert constructions == 2
    assert signals == []
    assert not lock_file.exists()


def test_terminate_failure_retains_lock_and_reports_failure(tmp_path):
    signals = []

    class TerminateFailure:
        def __init__(self, pid):
            self.pid = pid

        @staticmethod
        def create_time():
            return 123.5

        @staticmethod
        def name():
            return "ras.exe"

        @staticmethod
        def is_running():
            return True

        def terminate(self):
            signals.append("terminate")
            raise OSError("terminate failed")

    exit_code, result, lock_file = _run_trigger(tmp_path, TerminateFailure)

    assert exit_code != 0
    assert result.state == "terminate_failed"
    assert "terminate failed" in result.error
    assert signals == ["terminate"]
    assert lock_file.is_file()


def test_wait_timeout_and_survivor_retains_lock(tmp_path):
    events = []

    class Survivor:
        def __init__(self, pid):
            self.pid = pid

        @staticmethod
        def create_time():
            return 123.5

        @staticmethod
        def name():
            return "ras.exe"

        @staticmethod
        def is_running():
            return True

        def terminate(self):
            events.append("terminate")

        def kill(self):
            events.append("kill")

        def wait(self, timeout):
            events.append(("wait", timeout))
            raise watchdog.psutil.TimeoutExpired(timeout)

    exit_code, result, lock_file = _run_trigger(tmp_path, Survivor)

    assert exit_code != 0
    assert result.state == "survivor"
    assert result.terminated is True
    assert result.killed is True
    assert events == ["terminate", ("wait", 0.01), "kill", ("wait", 0.01)]
    assert lock_file.is_file()


def test_confirmed_absence_removes_lock_without_signal(tmp_path):
    def absent(pid):
        raise watchdog.psutil.NoSuchProcess(pid)

    exit_code, result, lock_file = _run_trigger(tmp_path, absent)

    assert exit_code == 0
    assert result.state == "absent"
    assert not lock_file.exists()


def test_confirmed_stop_removes_lock(tmp_path):
    events = []

    class StoppedAfterWait:
        running = True

        def __init__(self, pid):
            self.pid = pid

        @staticmethod
        def create_time():
            return 123.5

        @staticmethod
        def name():
            return "ras.exe"

        def is_running(self):
            return self.running

        def terminate(self):
            events.append("terminate")

        def wait(self, timeout):
            events.append(("wait", timeout))
            self.running = False

    process = StoppedAfterWait(42)

    exit_code, result, lock_file = _run_trigger(
        tmp_path,
        lambda _pid: process,
    )

    assert exit_code == 0
    assert result.state == "terminated"
    assert result.terminated is True
    assert events == ["terminate", ("wait", 0.01)]
    assert not lock_file.exists()
