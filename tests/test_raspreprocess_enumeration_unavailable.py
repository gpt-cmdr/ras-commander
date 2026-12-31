"""Persistent process-list failures end preprocessing promptly and fail closed (#923)."""

from types import SimpleNamespace

import psutil
import pytest

import test_raspreprocess_gridded_precipitation as gridded
from ras_commander import RasPreprocess

LIMIT = RasPreprocess._HANDOFF_INSPECTION_FAILURE_LIMIT
CODE = "PROCESS_ENUMERATION_UNAVAILABLE"
WINERROR_6 = OSError(6, "Invalid handle: '(originated from NtQuerySystemInformation)'")


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(RasPreprocess, "_CLEANUP_INVENTORY_RETRY_SECONDS", 0)


class ProcessTable:
    """``psutil.process_iter`` double that fails on chosen scans.

    ``gone_after`` empties the process list after that many scans.
    """

    def __init__(self, fails, processes=(), gone_after=None):
        self.fails, self.processes = fails, processes
        self.gone_after, self.scans = gone_after, 0

    def __call__(self, _attributes=None):
        self.scans += 1
        if self.fails(self.scans):
            raise WINERROR_6
        if self.gone_after is not None and self.scans > self.gone_after:
            return iter(())
        return iter(self.processes)


class OwnedProcess:
    def __init__(self, pid, arguments, created, children_error=None):
        self.pid, self.arguments, self.created = pid, arguments, created
        self.children_error, self.running = children_error, True
        self.info = {"pid": pid, "name": arguments[0]}

    def cmdline(self):
        return self.arguments

    def create_time(self):
        return self.created

    def children(self, recursive=True):
        if self.children_error:
            raise self.children_error
        return []

    def terminate(self):
        self.running = False

    def is_running(self):
        return self.running


def _wait_procs(processes, timeout=None):
    return (
        [item for item in processes if not item.running],
        [item for item in processes if item.running],
    )


def _handoff(tmp_path, state):
    return RasPreprocess._completepreprocess_handoff_ready(
        tmp_path / "fixture.p01.tmp.hdf", tmp_path / "fixture.b01",
        tmp_path / "fixture.x03", state, started_at=1000.0,
    )


def test_limit_counts_consecutive_failures_only(tmp_path, monkeypatch):
    # LIMIT - 1 failures, one success, then LIMIT failures.
    table = ProcessTable(lambda scan: scan != LIMIT)
    monkeypatch.setattr(psutil, "process_iter", table)
    state = {}
    for _ in range(2 * LIMIT):
        assert RasPreprocess._enumeration_failure_reason(state) is None
        assert _handoff(tmp_path, state) is False
    reason = RasPreprocess._enumeration_failure_reason(state)
    assert reason.startswith(CODE)
    assert f"{LIMIT} consecutive attempts" in reason
    assert "-1" not in reason


def test_bco_wait_is_bounded_while_the_launcher_still_runs(tmp_path, monkeypatch):
    table = ProcessTable(lambda _scan: True)
    monkeypatch.setattr(psutil, "process_iter", table)
    state = {}
    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        SimpleNamespace(poll=lambda: None), float("inf"),
        lambda _exited: _handoff(tmp_path, state),
        lambda: pytest.fail("a running launcher is alive"),
        poll_interval=0,
        inspection_failure=lambda: RasPreprocess._enumeration_failure_reason(state),
    )
    assert ready is False
    assert reason.startswith(CODE)
    assert table.scans == LIMIT


def _preprocess(tmp_path, monkeypatch, table, *, signal="alternate"):
    """Run ``preprocess_plan`` against mocked psutil, polling as BcoMonitor does."""
    ras = gridded._seed_project(tmp_path, gridded=True)
    process = gridded._RunningProcess()
    terminated = []

    class Monitor:
        enable_detailed_logging = staticmethod(lambda _plan: True)

        def __init__(self, **kwargs):
            self.blocking = kwargs["blocking_condition"]
            self.alternate = kwargs["alternate_signal_condition"]
            self.blocked_reason = None
            self.signal_source = None

        def monitor_until_signal(self, _process):
            gridded._write_artifacts(tmp_path, materialized=True)
            if signal == "bco":
                self.signal_source = "bco"
                return True
            for _ in range(5 * LIMIT):
                self.blocked_reason = self.blocking()
                if self.blocked_reason:
                    return False
                if self.alternate():
                    self.signal_source = "alternate"
                    return True
            pytest.fail("polling was not bounded")

    gridded._patch_launch(monkeypatch, Monitor, process, terminated)
    monkeypatch.setattr(
        RasPreprocess, "_preprocessing_tcu_probe", staticmethod(lambda *_a, **_k: None)
    )
    monkeypatch.setattr(
        RasPreprocess, "_unsteady_compute_started", staticmethod(lambda *_a, **_k: False)
    )
    monkeypatch.setattr(RasPreprocess, "_GRIDDED_PRECIPITATION_STABLE_SECONDS", 0)
    monkeypatch.setattr(psutil, "process_iter", table)
    monkeypatch.setattr(psutil, "wait_procs", _wait_procs)
    result = RasPreprocess.preprocess_plan(
        "01", ras_object=ras, clear_existing=False, fix_line_endings=False,
        dialog_watchdog=False, require_linux_solver_ready=False,
    )
    return result, terminated, process


@pytest.mark.parametrize("signal", ["alternate", "bco"])
def test_persistent_failure_reports_reason_code_and_stops_launcher(
    tmp_path, monkeypatch, signal,
):
    table = ProcessTable(lambda _scan: True)
    result, terminated, process = _preprocess(tmp_path, monkeypatch, table, signal=signal)

    assert result.success is False
    assert result.signal_source == "process_enumeration_unavailable"
    assert result.error.startswith(CODE)
    assert result.timed_out is False
    assert terminated == [process]
    # An unreadable process list never proves that HEC-RAS stopped.
    assert result.shutdown_confirmed is False
    assert "PREPROCESS_SHUTDOWN_UNCONFIRMED" in result.error
    assert "-1" not in result.error
    assert table.scans == LIMIT + RasPreprocess._CLEANUP_INVENTORY_ATTEMPTS


def _writer(tmp_path, **kwargs):
    return OwnedProcess(
        4242,
        ["RasProcess.exe", "CompletePreProcess", str(tmp_path / "fixture.p01.tmp.hdf")],
        4.0e9, **kwargs,
    )


def test_persistent_failure_still_stops_a_previously_seen_writer(tmp_path, monkeypatch):
    writer = _writer(tmp_path, children_error=WINERROR_6)
    table = ProcessTable(lambda scan: scan > 1, [writer])
    result, _terminated, _process = _preprocess(tmp_path, monkeypatch, table)

    assert result.signal_source == "process_enumeration_unavailable"
    assert writer.running is False
    assert result.shutdown_confirmed is False


def test_process_list_recovery_during_cleanup_confirms_shutdown(tmp_path, monkeypatch):
    writer = _writer(tmp_path)
    table = ProcessTable(lambda scan: scan <= LIMIT + 1, [writer])
    result, _terminated, _process = _preprocess(tmp_path, monkeypatch, table)

    assert result.error.startswith(CODE)
    assert writer.running is False
    assert result.shutdown_confirmed is True


@pytest.mark.synthetic_hdf_layout
def test_intermittent_failures_do_not_fail_preprocessing(tmp_path, monkeypatch):
    # Two of every three scans fail, including during cleanup.
    table = ProcessTable(
        lambda scan: scan % 3 != 0, [_writer(tmp_path)], gone_after=3 * LIMIT,
    )
    result, _terminated, _process = _preprocess(tmp_path, monkeypatch, table)

    assert result.success is True, result.error
    assert result.signal_source == "completepreprocess_writer_quiescent"


def test_failure_during_cleanup_names_enumeration_not_a_pid(tmp_path, monkeypatch):
    # The handoff succeeds on scan 2; every cleanup scan then fails (#923).
    table = ProcessTable(lambda scan: scan > 2, [_writer(tmp_path)], gone_after=1)
    result, _terminated, _process = _preprocess(tmp_path, monkeypatch, table)

    assert result.success is False
    assert result.signal_source == "process_enumeration_unavailable"
    assert result.error.startswith(CODE)
    assert "-1" not in result.error
    assert "remained active" not in result.error
    assert result.shutdown_confirmed is False


@pytest.mark.parametrize("failure", [WINERROR_6, psutil.AccessDenied(4242)])
def test_process_that_refuses_termination_is_a_survivor(tmp_path, monkeypatch, failure):
    writer = _writer(tmp_path)

    def refuse():
        raise failure

    writer.terminate = refuse
    monkeypatch.setattr(psutil, "process_iter", ProcessTable(lambda _scan: False, [writer]))
    monkeypatch.setattr(psutil, "wait_procs", _wait_procs)
    arguments = (
        tmp_path / "fixture.prj", tmp_path / "fixture.p01",
        tmp_path / "fixture.p01.tmp.hdf", 1000.0,
    )
    assert RasPreprocess._terminate_exact_preprocess_residue(*arguments) == ((), (4242,))
    writer.running = False
    assert RasPreprocess._terminate_exact_preprocess_residue(*arguments) == ((4242,), ())


def test_unreadable_list_is_never_reported_as_no_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(psutil, "process_iter", ProcessTable(lambda _scan: True))
    assert RasPreprocess._terminate_exact_preprocess_residue(
        tmp_path / "fixture.prj", tmp_path / "fixture.p01",
        tmp_path / "fixture.p01.tmp.hdf", 1000.0,
    ) == ((), (-1,))


def test_tree_termination_retries_a_transient_child_listing_failure(monkeypatch):
    killed, calls = [], []
    child = SimpleNamespace(kill=lambda: killed.append("child"), pid=2)

    class Parent:
        pid = 1

        def children(self, recursive):
            calls.append(recursive)
            if len(calls) == 1:
                raise WINERROR_6
            return [child]

        def kill(self):
            killed.append("parent")

    monkeypatch.setattr(psutil, "Process", lambda _pid: Parent())
    monkeypatch.setattr(psutil, "wait_procs", lambda items, timeout: (items, []))
    RasPreprocess._terminate_process_tree(
        SimpleNamespace(pid=1, wait=lambda timeout: 0, kill=lambda: killed.append("fallback"))
    )
    assert killed == ["child", "parent"]
