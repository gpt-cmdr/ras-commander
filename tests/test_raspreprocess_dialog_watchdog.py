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

import importlib
import inspect
import subprocess
import types

import pytest

import ras_commander.RasDialogWatchdog as watchdog_module
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPreprocess import RasPreprocess

preprocess_module = importlib.import_module("ras_commander.RasPreprocess")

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

    def _is_running(self):
        return True

    def add_pid(self, pid):
        self.pids.add(pid)
        self.events.append(("watchdog.add_pid", pid))

    def stop(self):
        self.events.append("watchdog.stop")


@pytest.fixture
def watchdog_events(monkeypatch):
    events = []
    _RecordingWatchdog.instances = []
    monkeypatch.setattr(watchdog_module, "_WIN32", True)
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


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("acknowledge", [False, True])
def test_one_watchdog_in_both_acknowledgement_modes(
    tmp_path, monkeypatch, watchdog_events, acknowledge
):
    """``acknowledge_bridge_reprocess`` reuses the launch watchdog; never a second one."""
    _write_project(tmp_path)
    executable = _make_executable(tmp_path, RELEASE_702)
    ras_obj = _PreprocessRas(tmp_path, executable, "7.0.2")
    process, _launches, _terminated = _patch_preprocess_route(monkeypatch, tmp_path)
    _record_launches(monkeypatch, watchdog_events)

    result = RasPreprocess.preprocess_plan(
        "03", ras_object=ras_obj, clear_existing=False, fix_line_endings=False,
        require_linux_solver_ready=False, acknowledge_bridge_reprocess=acknowledge,
    )

    assert result.success is True, result.error
    assert len(_RecordingWatchdog.instances) == 1
    kwargs = _RecordingWatchdog.instances[0].kwargs
    if acknowledge:
        assert kwargs == {
            "owned_only": True,
            "allowed_dialog": preprocess_module._BRIDGE_REPROCESS_DIALOG,
            "dismiss_others": True,
        }
    else:
        assert kwargs == {"owned_only": True}
    assert watchdog_events == [
        "watchdog.start",
        "popen",
        ("watchdog.add_pid", process.pid),
        "watchdog.stop",
    ]


def test_acknowledgement_requires_the_dialog_watchdog(watchdog_events):
    with pytest.raises(ValueError, match="requires dialog_watchdog=True"):
        RasPreprocess.preprocess_plan(
            "03", dialog_watchdog=False, acknowledge_bridge_reprocess=True
        )
    assert _RecordingWatchdog.instances == []


def test_acknowledge_bridge_reprocess_rejects_non_bool():
    with pytest.raises(ValueError, match="acknowledge_bridge_reprocess must be a bool"):
        RasPreprocess.preprocess_plan("03", acknowledge_bridge_reprocess=1)


def _show_dialog(monkeypatch, watchdog, title, body, button="OK"):
    """Present one owned dialog to ``watchdog._dismiss`` without a desktop."""
    clicks = []
    monkeypatch.setattr(
        watchdog_module,
        "win32gui",
        types.SimpleNamespace(
            GetWindowText=lambda _hwnd: title,
            SendMessage=lambda hwnd, *_a: clicks.append(hwnd),
        ),
        raising=False,
    )
    monkeypatch.setattr(watchdog, "_read_body", lambda _hwnd: body)
    monkeypatch.setattr(watchdog, "_find_button", lambda _hwnd, **_k: (202, button))
    watchdog._dismiss(101, 4321)
    return clicks


@pytest.mark.parametrize("acknowledge", [False, True])
def test_bridge_notice_is_acknowledged_only_in_acknowledge_mode(monkeypatch, acknowledge):
    title, body = preprocess_module._BRIDGE_REPROCESS_DIALOG
    if acknowledge:
        watchdog = watchdog_module.DialogWatchdog(
            owned_only=True,
            allowed_dialog=preprocess_module._BRIDGE_REPROCESS_DIALOG,
            dismiss_others=True,
        )
    else:
        watchdog = watchdog_module.DialogWatchdog(owned_only=True)

    clicks = _show_dialog(monkeypatch, watchdog, title, body)

    # #916's default still dismisses the notice so preprocessing is not
    # blocked; only acknowledge mode answers it as an explicit acknowledgement.
    assert clicks == [202]
    [record] = watchdog.dismissed
    assert record.button == "OK"
    assert record.acknowledged is acknowledge


def test_acknowledge_mode_still_dismisses_other_owned_dialogs(monkeypatch):
    watchdog = watchdog_module.DialogWatchdog(
        owned_only=True,
        allowed_dialog=preprocess_module._BRIDGE_REPROCESS_DIALOG,
        dismiss_others=True,
    )

    clicks = _show_dialog(monkeypatch, watchdog, "RAS", "Some other notice")

    assert clicks == [202]
    [record] = watchdog.dismissed
    assert record.acknowledged is False


def test_bridge_notice_without_ok_is_not_acknowledged(monkeypatch):
    title, body = preprocess_module._BRIDGE_REPROCESS_DIALOG
    watchdog = watchdog_module.DialogWatchdog(
        owned_only=True,
        allowed_dialog=preprocess_module._BRIDGE_REPROCESS_DIALOG,
        dismiss_others=True,
    )

    _show_dialog(monkeypatch, watchdog, title, body, button="Cancel")

    [record] = watchdog.dismissed
    assert record.acknowledged is False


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


def _offer_buttons(monkeypatch, watchdog, title, body, *, still_open=False):
    """An OK/Cancel dialog whose generic policy would pick Cancel."""
    clicks = []
    monkeypatch.setattr(
        watchdog_module,
        "win32gui",
        types.SimpleNamespace(
            GetWindowText=lambda _hwnd: title,
            SendMessage=lambda hwnd, *_a: clicks.append(hwnd),
            IsWindow=lambda _hwnd: still_open,
            IsWindowVisible=lambda _hwnd: still_open,
        ),
        raising=False,
    )
    monkeypatch.setattr(watchdog, "_read_body", lambda _hwnd: body)

    def find_button(_hwnd, preferred_labels=None):
        if preferred_labels == ("OK",):
            return 301, "OK"
        return 302, "Cancel"

    monkeypatch.setattr(watchdog, "_find_button", find_button)
    monkeypatch.setattr(
        watchdog_module.DialogWatchdog,
        "_dialog_closed",
        staticmethod(lambda _hwnd: not still_open),
    )
    watchdog._seen_hwnds.add(101)
    watchdog._dismiss(101, 4321)
    return clicks


@pytest.mark.parametrize("dismiss_others", [False, True])
def test_exact_dialog_is_answered_with_ok_before_generic_policy(
    monkeypatch, dismiss_others
):
    title, body = preprocess_module._BRIDGE_REPROCESS_DIALOG
    watchdog = watchdog_module.DialogWatchdog(
        owned_only=True,
        allowed_dialog=(title, body),
        dismiss_others=dismiss_others,
    )

    clicks = _offer_buttons(monkeypatch, watchdog, title, body)

    assert clicks == [301]
    [record] = watchdog.dismissed
    assert record.button == "OK"
    assert record.acknowledged is True


def test_acknowledgement_is_recorded_only_after_the_dialog_closes(monkeypatch):
    title, body = preprocess_module._BRIDGE_REPROCESS_DIALOG
    watchdog = watchdog_module.DialogWatchdog(
        owned_only=True,
        allowed_dialog=(title, body),
        dismiss_others=True,
    )

    clicks = _offer_buttons(monkeypatch, watchdog, title, body, still_open=True)

    assert clicks == [301]
    assert watchdog.dismissed == []
    # Left eligible: a later scan clicks it again.
    assert 101 not in watchdog._seen_hwnds
