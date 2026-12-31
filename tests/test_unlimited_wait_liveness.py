"""Liveness and failure detection for native waits that have no time limit.

Native preprocessing and solver waits have no default wall-clock limit
(example models run for hours). Each wait must still end when the work it
waits on can no longer finish: a dead launch, repeated inspection failure,
a failed child, or a modal dialog nobody can answer. These tests drive each
terminal path with mocks; no HEC-RAS executable is launched.
"""

import importlib
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from ras_commander import _legacy_bridge_preflight as bridge
from ras_commander.RasBco import BcoMonitor
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPreprocess import RasPreprocess
from ras_commander.geom.GeomPreprocessor import GeomPreprocessor as GP

raspreprocess_module = importlib.import_module("ras_commander.RasPreprocess")
watchdog_module = importlib.import_module("ras_commander.RasDialogWatchdog")
rust_module = importlib.import_module("ras_commander.geom._rust_preprocess")
worker_module = importlib.import_module("ras_commander._property_tables_worker")


class _ExitedLauncher:
    def poll(self):
        return 0


class _RunningLauncher:
    def poll(self):
        return None


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(raspreprocess_module.time, "sleep", lambda _s: None)


# --- RasPreprocess BCO writer handoff -------------------------------------


def test_handoff_ready_returns_immediately(no_sleep):
    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        _ExitedLauncher(), float("inf"), lambda exited: True, lambda: False,
    )
    assert (ready, reason) == (True, None)


def test_handoff_keeps_waiting_while_launch_processes_are_alive(monkeypatch, no_sleep):
    polls = {"n": 0}

    def ready(_exited):
        polls["n"] += 1
        return polls["n"] > 20

    ready_flag, reason = RasPreprocess._wait_for_bco_writer_handoff(
        _ExitedLauncher(), float("inf"), ready, lambda: True,
    )
    assert (ready_flag, reason) == (True, None)
    assert polls["n"] == 21


def test_handoff_fails_when_launch_exited_and_nothing_remains(monkeypatch, no_sleep):
    monkeypatch.setattr(RasPreprocess, "_GRIDDED_PRECIPITATION_STABLE_SECONDS", 0.0)
    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        _ExitedLauncher(), float("inf"), lambda exited: False, lambda: False,
    )
    assert ready is False
    assert "no launch-owned Ras.exe, CompletePreProcess writer or solver remains" in reason


def test_handoff_does_not_consult_liveness_while_launcher_runs(monkeypatch, no_sleep):
    # A running launcher is alive evidence on its own; only an explicit
    # deadline ends this wait.
    def never(_):
        raise AssertionError("liveness must not be probed while the launcher runs")

    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        _RunningLauncher(), time.time() + 0.05, lambda exited: False, never,
    )
    assert (ready, reason) == (False, None)


def test_handoff_fails_after_repeated_inventory_failures(monkeypatch, no_sleep):
    probes = {"n": 0}

    def unknown():
        probes["n"] += 1
        return None

    ready, reason = RasPreprocess._wait_for_bco_writer_handoff(
        _ExitedLauncher(), float("inf"), lambda exited: False, unknown,
    )
    assert ready is False
    assert "could not be inspected" in reason
    assert probes["n"] == RasPreprocess._HANDOFF_INSPECTION_FAILURE_LIMIT


def test_handoff_inventory_failure_count_resets_on_success(monkeypatch, no_sleep):
    limit = RasPreprocess._HANDOFF_INSPECTION_FAILURE_LIMIT
    answers = iter([None] * (limit - 1) + [True] + [None] * (limit - 1))
    probes = {"n": 0}

    def liveness():
        probes["n"] += 1
        return next(answers, "done")

    def ready(_exited):
        return probes["n"] >= 2 * limit - 1

    result = RasPreprocess._wait_for_bco_writer_handoff(
        _ExitedLauncher(), float("inf"), ready, liveness,
    )
    assert result == (True, None)


def test_exact_launch_liveness_reports_unknown_inventory(monkeypatch, tmp_path):
    monkeypatch.setattr(RasPreprocess, "_preprocess_process_inventory", staticmethod(lambda: None))
    assert RasPreprocess._exact_launch_processes_alive(
        tmp_path / "a.prj", tmp_path / "a.p01", tmp_path / "a.p01.tmp.hdf", 0.0,
    ) is None


def test_exact_launch_liveness_matches_root(monkeypatch, tmp_path):
    monkeypatch.setattr(
        RasPreprocess, "_preprocess_process_inventory",
        staticmethod(lambda: [(object(), {"name": "Ras.exe"})]),
    )
    monkeypatch.setattr(RasPreprocess, "_is_exact_preprocess_root", staticmethod(lambda *a: True))
    monkeypatch.setattr(
        RasCmdr, "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda p: pytest.fail("solver probe not needed")),
    )
    assert RasPreprocess._exact_launch_processes_alive(
        tmp_path / "a.prj", tmp_path / "a.p01", tmp_path / "a.p01.tmp.hdf", 0.0,
    ) is True


@pytest.mark.parametrize("solver", [True, False, None])
def test_exact_launch_liveness_defers_to_solver_probe(monkeypatch, tmp_path, solver):
    monkeypatch.setattr(
        RasPreprocess, "_preprocess_process_inventory",
        staticmethod(lambda: [(object(), {"name": "other.exe"})]),
    )
    monkeypatch.setattr(RasPreprocess, "_is_exact_preprocess_root", staticmethod(lambda *a: False))
    monkeypatch.setattr(
        RasCmdr, "_rasunsteady_process_running_for_tmp_hdf", staticmethod(lambda p: solver),
    )
    assert RasPreprocess._exact_launch_processes_alive(
        tmp_path / "a.prj", tmp_path / "a.p01", tmp_path / "a.p01.tmp.hdf", 0.0,
    ) is solver


# --- RasCmdr async solver wait ----------------------------------------------


def test_async_wait_fails_closed_after_repeated_inspection_failures(monkeypatch, tmp_path):
    rascmdr_module = importlib.import_module("ras_commander.RasCmdr")
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="Proj")
    (tmp_path / "Proj.p01.tmp.hdf").write_bytes(b"partial")
    probes = {"n": 0}

    def unknown(_path):
        probes["n"] += 1
        return None

    monkeypatch.setattr(RasCmdr, "_get_hdf_path", staticmethod(lambda p, r: tmp_path / "Proj.p01.hdf"))
    monkeypatch.setattr(RasCmdr, "_verify_completion", staticmethod(lambda *a, **k: False))
    monkeypatch.setattr(RasCmdr, "_rasunsteady_process_running_for_tmp_hdf", staticmethod(unknown))
    monkeypatch.setattr(rascmdr_module.time, "sleep", lambda _s: None)

    with pytest.raises(RuntimeError, match="ASYNC_SOLVER_SUPERVISION_FAILED"):
        RasCmdr._wait_for_async_plan_completion("01", ras_obj, poll_interval=0.0)
    # One probe before the loop, then the bounded retry count.
    assert probes["n"] == 1 + RasCmdr._ASYNC_SOLVER_INSPECTION_FAILURE_LIMIT


# --- GeomPreprocessor child wait -------------------------------------------


def _child(pid, *, finished, exit_code):
    calls = []
    process = SimpleNamespace(
        pid=pid,
        create_time=lambda: 1.0,
        is_running=lambda: not finished,
        name=lambda: "RasProcess.exe",
        cmdline=lambda: ["RasProcess.exe", "CompletePreProcess", "Synthetic.p01.tmp.hdf"],
        kill=lambda: calls.append("kill"),
        wait=lambda **kwargs: calls.append("reap"),
    )
    record = {
        "identity": (pid, 1.0), "process": process, "finished": finished,
        "exit_code": exit_code, "error": None,
    }
    return record, calls


def test_failed_child_stops_wait_and_kills_remaining_children(tmp_path, monkeypatch):
    failed, failed_calls = _child(54321, finished=True, exit_code=1)
    running, running_calls = _child(54322, finished=False, exit_code=None)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    monkeypatch.setattr(
        time, "sleep", lambda _s: pytest.fail("the wait must not continue after a failure"),
    )

    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), None, (failed, running),
    )

    assert not result["timed_out"]
    assert any("exit status 1" in error for error in result["errors"])
    assert running_calls == ["kill", "reap"]
    assert failed_calls == []


# --- Rust preprocess timeout plumbing --------------------------------------


@pytest.mark.parametrize("bad", [0, -1, "soon", float("nan")])
def test_validate_rust_equivalence_rejects_invalid_timeout_before_staging(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(
        rust_module, "_warn_experimental",
        lambda *a, **k: pytest.fail("validation must precede any work"),
    )
    with pytest.raises(ValueError):
        rust_module.validate_rust_equivalence(
            tmp_path / "missing.prj", "01", work_dir=tmp_path / "work", timeout=bad,
        )
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("timeout", [None, 7200.0])
def test_native_pipe_rebuild_passes_timeout_to_compute_geometry(tmp_path, monkeypatch, timeout):
    import h5py

    from ras_commander.RasProcess import RasProcess

    hdf = tmp_path / "native.g01.hdf"
    with h5py.File(hdf, "w") as f:
        f.create_group("Geometry/Pipe Networks/Net")
    seen = {}

    def compute_geometry(path, **kwargs):
        seen.update(kwargs)
        with h5py.File(path, "r+") as f:
            f["Geometry/Pipe Networks/Net"].attrs["Version"] = b"1.0.19"
        return {"success": True}

    monkeypatch.setattr(RasProcess, "compute_geometry", staticmethod(compute_geometry))
    rust_module._native_pipe_rebuild(hdf, ["Net"], 1, object(), "7.0", timeout=timeout)
    assert "timeout" in seen and seen["timeout"] == timeout


# --- Validated explicit limits ---------------------------------------------


@pytest.mark.parametrize("bad", [0, -5, "x", True])
def test_bco_monitor_rejects_invalid_limit(tmp_path, bad):
    with pytest.raises(ValueError):
        BcoMonitor(tmp_path, "01", "Proj", max_wait_seconds=bad)


def test_bco_monitor_allows_no_limit(tmp_path):
    assert BcoMonitor(tmp_path, "01", "Proj").max_wait_seconds is None


@pytest.mark.parametrize("method", ["compute_plan_linux", "preprocess_geometry_linux"])
@pytest.mark.parametrize("bad", [0, -1])
def test_linux_entry_points_reject_invalid_limit(tmp_path, method, bad):
    with pytest.raises(ValueError):
        getattr(RasCmdr, method)("01", tmp_path, ras_object=object(), timeout_sec=bad)


# --- Worker crash dialogs --------------------------------------------------


def test_worker_suppresses_crash_dialogs(monkeypatch):
    calls = []
    kernel = SimpleNamespace(SetErrorMode=lambda mode: calls.append(mode))
    monkeypatch.setattr(worker_module.os, "name", "nt")
    monkeypatch.setattr(worker_module.ctypes, "WinDLL", lambda *a, **k: kernel, raising=False)
    worker_module._suppress_crash_dialogs()
    assert calls == [0x8003]


def test_worker_crash_dialog_suppression_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(worker_module.os, "name", "posix")
    monkeypatch.setattr(
        worker_module.ctypes, "WinDLL", lambda *a, **k: pytest.fail("not on Windows"),
        raising=False,
    )
    worker_module._suppress_crash_dialogs()


# --- Legacy bridge-conversion preflight ------------------------------------

_SESSION0 = "the process runs in Windows session 0 (a service, SSH, or scheduled task)"


def _plan(tmp_path, flag_line):
    plan = tmp_path / "Proj.p01"
    plan.write_text(f"Plan Title=x\r\nGeom File=g01\r\n{flag_line}", encoding="utf-8")
    return plan


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("UNET Convert EG Bridges= 1\r\n", True),
        ("UNET Convert EG Bridges=-1\r\n", True),
        ("UNET Convert EG Bridges= 0\r\n", False),
        ("UNET Convert EG Bridges=\r\n", False),
        ("UNET Convert EG Bridges= yes\r\n", True),
        ("", False),
    ],
)
def test_bridge_flag_parsing(tmp_path, line, expected):
    assert bridge.plan_requests_legacy_bridge_conversion(_plan(tmp_path, line)) is expected


def test_bridge_flag_missing_plan_is_not_set(tmp_path):
    assert bridge.plan_requests_legacy_bridge_conversion(tmp_path / "missing.p01") is False


@pytest.mark.parametrize(
    ("exe", "version", "blocked"),
    [
        ("C:/HEC/HEC-RAS/7.0.2/Ras.exe", None, True),
        ("C:/HEC/HEC-RAS/6.6/Ras.exe", None, False),
        (None, "6.4.1", False),
        (None, "7.0", True),
        ("Ras.exe", None, True),  # unknown version: refuse rather than hang
    ],
)
def test_bridge_blocker_version_gate(tmp_path, monkeypatch, exe, version, blocked):
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: _SESSION0)
    plan = _plan(tmp_path, "UNET Convert EG Bridges= 1\r\n")
    message = bridge.legacy_bridge_conversion_blocker(plan, ras_exe=exe, ras_version=version)
    assert (message is not None) is blocked
    if blocked:
        assert message.startswith(bridge.LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE)
        assert "The plan was not modified." in message
        assert "session 0" in message


def test_bridge_blocker_allows_interactive_session(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: None)
    plan = _plan(tmp_path, "UNET Convert EG Bridges= 1\r\n")
    assert bridge.legacy_bridge_conversion_blocker(plan, ras_version="7.0") is None


def test_bridge_blocker_ignores_plans_without_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: _SESSION0)
    plan = _plan(tmp_path, "UNET Convert EG Bridges= 0\r\n")
    assert bridge.legacy_bridge_conversion_blocker(plan, ras_version="7.0") is None


def test_session_reason_session_zero(monkeypatch):
    monkeypatch.setattr(bridge.os, "name", "nt")
    monkeypatch.setattr(bridge, "_current_session_id", lambda: 0)
    monkeypatch.setattr(bridge, "_window_station_visible", lambda: True)
    assert "session 0" in bridge.noninteractive_session_reason()


def test_session_reason_invisible_window_station(monkeypatch):
    monkeypatch.setattr(bridge.os, "name", "nt")
    monkeypatch.setattr(bridge, "_current_session_id", lambda: 2)
    monkeypatch.setattr(bridge, "_window_station_visible", lambda: False)
    assert "interactive desktop" in bridge.noninteractive_session_reason()


@pytest.mark.parametrize("visible", [True, None])
def test_session_reason_interactive_or_unknown(monkeypatch, visible):
    monkeypatch.setattr(bridge.os, "name", "nt")
    monkeypatch.setattr(bridge, "_current_session_id", lambda: 2)
    monkeypatch.setattr(bridge, "_window_station_visible", lambda: visible)
    assert bridge.noninteractive_session_reason() is None


def test_session_reason_non_windows(monkeypatch):
    monkeypatch.setattr(bridge.os, "name", "posix")
    monkeypatch.setattr(
        bridge, "_current_session_id", lambda: pytest.fail("Windows-only probe"),
    )
    assert bridge.noninteractive_session_reason() is None


@pytest.mark.skipif(os.name != "nt", reason="Windows session probes")
def test_session_probes_run_on_this_host():
    session = bridge._current_session_id()
    assert session is None or session >= 0
    assert bridge._window_station_visible() in (True, False, None)


class _FakeRas:
    def __init__(self, project_folder: Path, ras_exe_path: Path):
        self.project_folder = project_folder
        self.project_name = "fixture"
        self.ras_exe_path = ras_exe_path
        self.plan_df = pd.DataFrame([{"plan_number": "01", "Geom File": "g01"}])

    def check_initialized(self):
        return None


def test_preprocess_plan_refuses_bridge_conversion_without_launch(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    exe = tmp_path / "HEC-RAS" / "7.0.2" / "Ras.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fixture executable")
    (project / "fixture.prj").write_text("Proj Title=fixture\n", encoding="utf-8")
    (project / "fixture.g01").write_text("Geom Title=fixture\n", encoding="utf-8")
    plan = project / "fixture.p01"
    plan.write_bytes(b"Plan Title=fixture\r\nGeom File=g01\r\nUNET Convert EG Bridges= 1\r\n")
    before = plan.read_bytes()

    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: _SESSION0)

    def popen(*args, **kwargs):
        raise AssertionError("HEC-RAS must not be launched")

    monkeypatch.setattr(raspreprocess_module.subprocess, "Popen", popen)

    result = RasPreprocess.preprocess_plan("01", ras_object=_FakeRas(project, exe))

    assert not result.success
    assert result.error.startswith(bridge.LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE)
    assert plan.read_bytes() == before


# --- Owned modal dialog detection ------------------------------------------


def _watchdog(monkeypatch):
    monkeypatch.setattr(
        watchdog_module, "win32gui",
        SimpleNamespace(GetWindowText=lambda hwnd: f"title-{hwnd}"), raising=False,
    )
    watchdog = watchdog_module.DialogWatchdog(owned_only=True)
    monkeypatch.setattr(watchdog, "_read_body", lambda hwnd: "body")
    return watchdog


def test_dialog_reported_only_after_consecutive_scans(monkeypatch):
    watchdog = _watchdog(monkeypatch)
    for scan in range(3):
        assert watchdog.blocking_dialogs() == ()
        watchdog._note_dialog_present(101, 7)
        watchdog._forget_closed_dialogs({101})
    assert watchdog.blocking_dialogs() == ((7, "title-101", "body"),)
    assert watchdog.blocking_dialogs(min_scans=4) == ()


def test_dismissed_dialog_resets_count(monkeypatch):
    watchdog = _watchdog(monkeypatch)
    watchdog._note_dialog_present(101, 7)
    watchdog._note_dialog_present(101, 7)
    watchdog._forget_closed_dialogs(set())  # dialog closed between scans
    watchdog._note_dialog_present(101, 7)
    assert watchdog.blocking_dialogs() == ()


def test_reused_hwnd_for_other_process_restarts_count(monkeypatch):
    watchdog = _watchdog(monkeypatch)
    watchdog._note_dialog_present(101, 7)
    watchdog._note_dialog_present(101, 7)
    watchdog._note_dialog_present(101, 8)
    assert watchdog.blocking_dialogs(min_scans=2) == ()


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "3"])
def test_blocking_dialogs_rejects_invalid_scan_count(monkeypatch, bad):
    with pytest.raises(ValueError):
        _watchdog(monkeypatch).blocking_dialogs(min_scans=bad)


def test_owned_dialog_blocking_reason():
    assert RasPreprocess._owned_dialog_blocking_reason(None) is None
    assert RasPreprocess._owned_dialog_blocking_reason(object()) is None
    assert RasPreprocess._owned_dialog_blocking_reason(
        SimpleNamespace(blocking_dialogs=lambda: ())
    ) is None

    def broken():
        raise OSError("enumeration failed")

    assert RasPreprocess._owned_dialog_blocking_reason(
        SimpleNamespace(blocking_dialogs=broken)
    ) is None
    message = RasPreprocess._owned_dialog_blocking_reason(
        SimpleNamespace(blocking_dialogs=lambda: ((7, "HEC-RAS", "Bridges converted"),))
    )
    assert message.startswith("OWNED_MODAL_DIALOG_BLOCKING")
    assert "PID 7" in message and "Bridges converted" in message
