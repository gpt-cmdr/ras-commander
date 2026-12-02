"""Regression tests: ``RasPreprocess.preprocess_plan`` runs a dialog watchdog.

HEC-RAS 7.0.2 raises a modal ``#32770`` notice ("The option to convert energy
method bridges to cross sections with lids at runtime has been
discontinued...") that blocked ``preprocess_plan`` until ``max_wait`` expired.
``RasCmdr.compute_plan`` already dismisses it through ``DialogWatchdog``.
These tests pin the same lifecycle in ``preprocess_plan``: the watchdog
starts before the launch, watches the launched process, and stops on every
exit path. They reuse the exact-path fake launch route from
``test_702_plan_selection`` and do not execute HEC-RAS.
"""

import inspect
import subprocess

import pytest

import ras_commander.RasDialogWatchdog as watchdog_module
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPreprocess import RasPreprocess

from test_702_plan_selection import (  # noqa: F401  (autouse TCU fixture)
    RELEASE_701,
    RELEASE_702,
    _assert_pristine,
    _make_executable,
    _patch_preprocess_route,
    _PreprocessRas,
    _write_project,
    simulated_engine_tcu,
)


class _RecordingWatchdog:
    """Stands in for DialogWatchdog and records lifecycle calls in order."""

    instances = []

    def __init__(self, events, **kwargs):
        self.events = events
        self.kwargs = kwargs
        self.pids = set()
        _RecordingWatchdog.instances.append(self)

    def start(self):
        self.events.append("watchdog.start")

    def add_pid(self, pid):
        self.pids.add(pid)
        self.events.append(("watchdog.add_pid", pid))

    def stop(self):
        self.events.append("watchdog.stop")


@pytest.fixture
def watchdog_events(monkeypatch):
    events = []
    _RecordingWatchdog.instances = []
    monkeypatch.setattr(
        watchdog_module,
        "DialogWatchdog",
        lambda *args, **kwargs: _RecordingWatchdog(events, **kwargs),
    )
    return events


def _record_launches(monkeypatch, events):
    """Wrap the patched Popen so the launch is ordered against the watchdog."""
    patched_popen = subprocess.Popen

    def popen(command, **kwargs):
        events.append("popen")
        return patched_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)


def test_dialog_watchdog_option_matches_compute_plan():
    preprocess = inspect.signature(RasPreprocess.preprocess_plan).parameters
    compute = inspect.signature(RasCmdr.compute_plan).parameters

    assert preprocess["dialog_watchdog"].default is True
    assert preprocess["dialog_watchdog"].default == compute["dialog_watchdog"].default
    assert preprocess["dialog_watchdog"].kind is inspect.Parameter.KEYWORD_ONLY
    # Existing positional parameters are unchanged.
    assert list(preprocess)[:6] == [
        "plan_number",
        "ras_object",
        "max_wait",
        "clear_existing",
        "fix_line_endings",
        "require_linux_solver_ready",
    ]


@pytest.mark.synthetic_hdf_layout
def test_watchdog_starts_before_launch_watches_process_and_stops(
    tmp_path, monkeypatch, watchdog_events
):
    prj = _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_702)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.2")
    process, launches, _terminated = _patch_preprocess_route(monkeypatch, tmp_path)
    _record_launches(monkeypatch, watchdog_events)

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=ras_obj, clear_existing=False, fix_line_endings=False,
        require_linux_solver_ready=False,
    )

    assert result.success is True, result.error
    assert len(launches) == 1
    assert len(_RecordingWatchdog.instances) == 1
    # Never answer dialogs of other HEC-RAS sessions on the host.
    assert _RecordingWatchdog.instances[0].kwargs == {"owned_only": True}
    assert watchdog_events == [
        "watchdog.start",
        "popen",
        ("watchdog.add_pid", process.pid),
        "watchdog.stop",
    ]
    # Stopped only after the 7.0.2 single-plan declaration was restored.
    _assert_pristine(prj)


def test_watchdog_disabled_is_never_created(tmp_path, monkeypatch, watchdog_events):
    _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_701)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.1")
    _patch_preprocess_route(monkeypatch, tmp_path)
    _record_launches(monkeypatch, watchdog_events)

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=ras_obj, clear_existing=False, fix_line_endings=False,
        require_linux_solver_ready=False, dialog_watchdog=False,
    )

    assert result.success is True, result.error
    assert _RecordingWatchdog.instances == []
    assert watchdog_events == ["popen"]


def test_watchdog_stops_when_preprocessing_times_out(tmp_path, monkeypatch, watchdog_events):
    prj = _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_702)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.2")
    process, _launches, terminated = _patch_preprocess_route(
        monkeypatch, tmp_path, signal=False,
    )

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=ras_obj, max_wait=2, clear_existing=False,
    )

    assert result.timed_out is True
    assert terminated == [process]
    assert watchdog_events[0] == "watchdog.start"
    assert watchdog_events[-1] == "watchdog.stop"
    assert watchdog_events.count("watchdog.stop") == 1
    _assert_pristine(prj)


def test_watchdog_stops_when_monitor_raises(tmp_path, monkeypatch, watchdog_events):
    prj = _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_702)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.2")
    _patch_preprocess_route(
        monkeypatch, tmp_path, raise_error=RuntimeError("monitor exploded"),
    )

    with pytest.raises(RuntimeError, match="monitor exploded"):
        RasPreprocess.preprocess_plan("03", ras_object=ras_obj, clear_existing=False)

    assert watchdog_events[0] == "watchdog.start"
    assert watchdog_events[-1] == "watchdog.stop"
    _assert_pristine(prj)


def test_watchdog_stops_when_launch_fails(tmp_path, monkeypatch, watchdog_events):
    _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_701)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.1")
    _patch_preprocess_route(monkeypatch, tmp_path)

    def failing_popen(command, **kwargs):
        raise OSError("launch refused")

    monkeypatch.setattr(subprocess, "Popen", failing_popen)

    result = RasPreprocess.preprocess_plan("03", ras_object=ras_obj, clear_existing=False)

    assert result.success is False
    assert "launch refused" in result.error
    assert watchdog_events == ["watchdog.start", "watchdog.stop"]


def test_watchdog_not_started_when_preflight_fails(tmp_path, watchdog_events):
    # A missing executable fails before launch; nothing is watched.
    _write_project(tmp_path)
    ras_obj = _PreprocessRas(tmp_path, tmp_path / "missing" / "Ras.exe", "7.0.1")

    result = RasPreprocess.preprocess_plan("03", ras_object=ras_obj, clear_existing=False)

    assert result.success is False
    assert "executable not found" in result.error
    assert "watchdog.start" not in watchdog_events


def test_dialog_watchdog_rejects_non_bool():
    with pytest.raises(ValueError, match="dialog_watchdog must be a bool"):
        RasPreprocess.preprocess_plan("03", dialog_watchdog="yes")


def test_completepreprocess_repair_registers_its_process(tmp_path, monkeypatch):
    """A repair RasProcess.exe is not a Ras.exe descendant; register it."""
    events = []
    watchdog = _RecordingWatchdog(events)

    class _Finished:
        pid = 4321
        returncode = 0

        def __init__(self, *args, **kwargs):
            events.append("popen")

        def poll(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", _Finished)
    run = RasPreprocess._run_completepreprocess(
        tmp_path / "RasProcess.exe",
        tmp_path / "Project.rasmap",
        tmp_path / "Project.p01.tmp.hdf",
        working_dir=tmp_path,
        timeout_seconds=5,
        watchdog=watchdog,
    )

    assert run["error"] is None
    assert events == ["popen", ("watchdog.add_pid", 4321)]
