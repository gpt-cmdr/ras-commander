"""Blocking HEC-RAS VB6 error forms: classification, watchdog capture, fail-fast wait.

HEC-RAS 6.x reports fatal unsteady-flow input errors (for example a missing DSS
file) in a VB6 form of class ``ThunderRT6FormDC``. Closing it does not let the
run continue, so before this fix ``compute_plan`` waited until ``max_runtime``.
"""

import ctypes
import importlib
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import ras_commander.RasDialogWatchdog as watchdog_module
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasDialogWatchdog import (
    DialogWatchdog,
    DismissedDialog,
    RasBlockingDialogError,
    classify_ras_dialog,
)

UNSTEADY_PREP_TITLE = (
    "The following errors were found preparing unsteady flow data for simulation:"
)
FORM_BUTTONS = ["File ...", "Print ...", "Clipboard", "Close"]


# -- classification ---------------------------------------------------------


def test_unsteady_flow_preparation_form_is_classified():
    assert (
        classify_ras_dialog("ThunderRT6FormDC", UNSTEADY_PREP_TITLE, "", FORM_BUTTONS)
        == "unsteady_flow_preparation_error"
    )


def test_unsteady_flow_preparation_phrase_in_body_is_classified():
    assert (
        classify_ras_dialog(
            "ThunderRT6FormDC",
            "HEC-RAS",
            "The following errors were found preparing unsteady flow data",
            ["Close"],
        )
        == "unsteady_flow_preparation_error"
    )


def test_generic_vb6_error_form_with_close_is_blocking():
    assert (
        classify_ras_dialog("ThunderRT6FormDC", "Geometry Errors", "", ["&Close"])
        == "blocking_error"
    )


def test_generic_error_form_may_offer_report_buttons():
    assert (
        classify_ras_dialog("ThunderRT6FormDC", "Geometry Errors", "", FORM_BUTTONS)
        == "blocking_error"
    )


@pytest.mark.parametrize(
    "window_class, title, buttons",
    [
        # Win32 message boxes keep the existing click-to-continue behavior.
        ("#32770", UNSTEADY_PREP_TITLE, ["OK"]),
        # Progress form: never classified, even when its text mentions errors
        # or its Pause button is gone.
        ("ThunderRT6FormDC", "HEC-RAS Computations", ["Close"]),
        ("ThunderRT6FormDC", "HEC-RAS Computations", ["Pause", "Close"]),
        ("ThunderRT6FormDC", "Errors during computation", ["Pause", "Close"]),
        ("ThunderRT6FormDC", "Loading File", []),
        # No dismissal button: not an error report.
        ("ThunderRT6FormDC", "Error summary", ["Print ..."]),
        # Another action is offered: the form may be asking a question.
        ("ThunderRT6FormDC", "Geometry Errors", ["Close", "Continue"]),
        ("ThunderRT6FormDC", "Geometry Errors", ["OK", "Retry"]),
        # Non-error title.
        ("ThunderRT6FormDC", "Unsteady Flow Analysis", ["Close"]),
        ("ThunderRT6Main", "RAS", []),
    ],
)
def test_non_blocking_windows_are_not_classified(window_class, title, buttons):
    assert classify_ras_dialog(window_class, title, "", buttons) is None


def test_progress_form_text_is_not_evidence_of_an_error_form():
    assert (
        classify_ras_dialog(
            "ThunderRT6FormDC", "HEC-RAS Computations", UNSTEADY_PREP_TITLE, ["Close"]
        )
        is None
    )


# -- watchdog capture ---------------------------------------------------------


TRACKED_PID = 4100
OTHER_RUN_PID = 4200
BODY = (
    "Boundary Condition for River: Example  Reach: Upper at RS: 100 | "
    "DSS File: 'project\\100.dss' not found."
)


def _fake_form_desktop(owner_pid):
    """One visible VB6 unsteady-prep error form owned by ``owner_pid``.

    ``windows`` can be changed between scans; a removed window is gone.
    """
    windows = {
        10: ("ThunderRT6FormDC", UNSTEADY_PREP_TITLE),
        20: ("ThunderRT6CommandButton", "Clipboard"),
        21: ("ThunderRT6CommandButton", "Close"),
        30: ("ThunderRT6ListBox", ""),
    }
    clicked = []

    def enum_windows(callback, data):
        if 10 in windows:
            callback(10, data)

    def enum_child_windows(_hwnd, callback, data):
        for child in sorted(set(windows) - {10}):
            callback(child, data)

    fake_win32gui = SimpleNamespace(
        IsWindowVisible=lambda hwnd: True,
        GetClassName=lambda hwnd: windows[hwnd][0],
        GetWindowText=lambda hwnd: windows[hwnd][1],
        EnumWindows=enum_windows,
        EnumChildWindows=enum_child_windows,
    )
    fake_win32process = SimpleNamespace(
        GetWindowThreadProcessId=lambda hwnd: (1, owner_pid)
    )
    return fake_win32gui, fake_win32process, clicked, windows


class _FakeProcesses:
    """psutil stand-in: pid -> (create time, name, child PIDs)."""

    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    def __init__(self, table):
        self.table = table

    def Process(self, pid):
        if pid not in self.table:
            raise self.NoSuchProcess(pid)
        return SimpleNamespace(
            pid=pid,
            create_time=lambda: self.table[pid][0],
            name=lambda: self.table[pid][1],
            children=lambda: [
                self.Process(child)
                for child in self.table[pid][2]
                if child in self.table
            ],
        )


def _install(monkeypatch, owner_pid, discovered_pids, table=None, **options):
    fake_win32gui, fake_win32process, clicked, windows = _fake_form_desktop(owner_pid)
    table = table or {
        TRACKED_PID: (1000.0, "Ras.exe", []),
        OTHER_RUN_PID: (1000.0, "Ras.exe", []),
    }
    monkeypatch.setattr(watchdog_module, "psutil", _FakeProcesses(table))
    monkeypatch.setattr(watchdog_module, "_PSUTIL", True)
    monkeypatch.setattr(watchdog_module, "win32gui", fake_win32gui)
    monkeypatch.setattr(watchdog_module, "win32process", fake_win32process)
    watchdog = DialogWatchdog(**options)
    if not watchdog.owned_only:  # replace only host-wide discovery
        monkeypatch.setattr(watchdog, "_collect_ras_pids", lambda: set(discovered_pids))
    monkeypatch.setattr(watchdog, "_process_name", lambda _pid: "Ras.exe")

    def control_text(hwnd, control_class):
        assert control_class == "ThunderRT6ListBox"
        return BODY.split(" | ")

    def send(hwnd, message, wparam, lparam, timeout_ms=1000):
        clicked.append((hwnd, message))
        return 1

    monkeypatch.setattr(watchdog, "_control_text", control_text)
    monkeypatch.setattr(watchdog, "_send_message_timeout", send)
    watchdog.add_pid(TRACKED_PID)
    return watchdog, clicked, windows


def test_watchdog_records_and_closes_form_for_tracked_run(monkeypatch):
    watchdog, clicked, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})

    watchdog._scan_and_dismiss()
    watchdog._scan_and_dismiss()  # the same form is recorded once

    blocking = watchdog.get_blocking_errors()
    assert len(blocking) == 1
    record = blocking[0]
    assert record.classification == "unsteady_flow_preparation_error"
    assert record.window_class == "ThunderRT6FormDC"
    assert record.title == UNSTEADY_PREP_TITLE
    assert record.body == BODY
    assert record.button == "Close"
    assert clicked == [(21, 0x00F5)]
    assert record.to_dict()["classification"] == "unsteady_flow_preparation_error"


def test_watchdog_ignores_forms_of_other_runs(monkeypatch):
    # Another session's Ras.exe is auto-discovered, but VB6 forms are only
    # inspected for this run's registered process tree.
    watchdog, clicked, _ = _install(
        monkeypatch, OTHER_RUN_PID, {TRACKED_PID, OTHER_RUN_PID}
    )

    watchdog._scan_and_dismiss()

    assert watchdog.get_blocking_errors() == []
    assert clicked == []


def test_dismissed_dialog_defaults_are_backward_compatible():
    record = DismissedDialog(1, "Ras.exe", "RAS", "body", "OK")
    assert record.window_class == "#32770"
    assert record.classification is None
    assert record.is_blocking_error is False
    assert record.acknowledged is False


def test_form_seen_before_its_controls_exist_is_retried(monkeypatch):
    watchdog, clicked, windows = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    controls = {hwnd: windows.pop(hwnd) for hwnd in (20, 21, 30)}

    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []

    windows.update(controls)
    watchdog._scan_and_dismiss()
    (record,) = watchdog.get_blocking_errors()
    assert (record.body, record.button) == (BODY, "Close")
    assert clicked == [(21, 0x00F5)]


def test_generic_error_form_without_controls_is_retried(monkeypatch):
    # Nothing but its title and Close button identify this form, so the first
    # scan cannot classify it at all.
    watchdog, _, windows = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    windows[10] = ("ThunderRT6FormDC", "Geometry Errors")
    close = windows.pop(21)
    for _ in range(5):
        watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []

    windows[21] = close
    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors()[0].classification == "blocking_error"


def test_failed_inspection_is_retried(monkeypatch):
    watchdog, _, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    read_form = watchdog._read_form

    def fail(_hwnd):
        raise OSError("transient")

    monkeypatch.setattr(watchdog, "_read_form", fail)
    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []
    monkeypatch.setattr(watchdog, "_read_form", read_form)
    watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == 1


def test_known_form_that_never_finishes_drawing_is_still_recorded(monkeypatch):
    watchdog, clicked, windows = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    for hwnd in (20, 21, 30):
        del windows[hwnd]
    for _ in range(watchdog_module._VB6_FORM_READY_SCANS):
        assert watchdog.get_blocking_errors() == []
        watchdog._scan_and_dismiss()
    (record,) = watchdog.get_blocking_errors()
    assert (record.body, record.button) == ("", "none")
    assert clicked == []


def test_reused_window_handle_is_inspected_after_the_form_closes(monkeypatch):
    watchdog, _, windows = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    form = windows[10]
    watchdog._scan_and_dismiss()
    del windows[10]
    watchdog._scan_and_dismiss()
    windows[10] = form
    watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == 2


def test_form_is_recorded_before_close_is_clicked(monkeypatch):
    # Ras.exe can exit on the click, and the launcher wait then reads records.
    watchdog, _, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    at_click = []

    def send(*_args, **_kwargs):
        at_click.append(len(watchdog.dismissed))
        raise TimeoutError("hung window")

    monkeypatch.setattr(watchdog, "_send_message_timeout", send)
    watchdog._scan_and_dismiss()
    assert at_click == [1]
    assert watchdog.get_blocking_errors()[0].button == "Close (click failed)"


CHILD_PID = 4101
WS_VISIBLE = 0x10000000


def _set_visibility(monkeypatch, *, desktop, form_style):
    """Win32 visibility as measured: False for all without a visible desktop."""
    fake = watchdog_module.win32gui
    monkeypatch.setattr(fake, "GetDesktopWindow", lambda: 1, raising=False)
    monkeypatch.setattr(
        fake, "IsWindowVisible",
        lambda hwnd: desktop and (hwnd == 1 or bool(form_style & WS_VISIBLE)),
    )
    monkeypatch.setattr(fake, "GetWindowLong", lambda hwnd, _index: form_style, raising=False)


@pytest.mark.parametrize("desktop", [True, False])
@pytest.mark.parametrize(
    "form_style, shown",
    # Styles read from HEC-RAS 6.3: the error form, and a form it keeps hidden.
    [(0x16CD0000, True), (0x06C80000, False)],
)
def test_form_is_recognized_only_when_hec_ras_shows_it(
    monkeypatch, desktop, form_style, shown
):
    watchdog, clicked, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    _set_visibility(monkeypatch, desktop=desktop, form_style=form_style)
    watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == int(shown)
    assert bool(clicked) is shown


def test_visible_desktop_never_falls_back_to_the_style(monkeypatch):
    watchdog, clicked, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    _set_visibility(monkeypatch, desktop=True, form_style=0x16CD0000)
    monkeypatch.setattr(watchdog_module.win32gui, "IsWindowVisible", lambda hwnd: hwnd == 1)
    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []
    assert clicked == []


def test_message_boxes_are_not_dismissed_without_a_visible_desktop(monkeypatch):
    watchdog, _, windows = _install(monkeypatch, TRACKED_PID, {TRACKED_PID})
    windows[10] = ("#32770", "RAS")
    _set_visibility(monkeypatch, desktop=False, form_style=0x16CD0000)
    dismissed = []
    monkeypatch.setattr(watchdog, "_dismiss", lambda *args: dismissed.append(args))
    watchdog._scan_and_dismiss()
    assert dismissed == []
    _set_visibility(monkeypatch, desktop=True, form_style=0x16CD0000)
    watchdog._scan_and_dismiss()
    assert dismissed == [(10, TRACKED_PID)]


@pytest.mark.parametrize(
    "child, recorded",
    [("RasUnsteady.exe", 0), ("RasGeomPreprocess.exe", 0), ("RasPlotDriver.exe", 1)],
)
def test_generic_error_form_never_stops_a_computing_run(monkeypatch, child, recorded):
    table = {
        TRACKED_PID: (1000.0, "Ras.exe", [CHILD_PID]),
        CHILD_PID: (1001.0, child, []),
    }
    watchdog, clicked, windows = _install(
        monkeypatch, TRACKED_PID, {TRACKED_PID}, table=table
    )
    windows[10] = ("ThunderRT6FormDC", "Geometry Errors")
    for _ in range(5):
        watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == recorded
    assert len(clicked) == recorded

    # Once the engine has ended, the form does block the run.
    del table[CHILD_PID]
    watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == 1


def test_known_error_form_is_recorded_beside_an_engine(monkeypatch):
    table = {
        TRACKED_PID: (1000.0, "Ras.exe", [CHILD_PID]),
        CHILD_PID: (1001.0, "RasProcess.exe", []),
    }
    watchdog, _, _ = _install(monkeypatch, TRACKED_PID, {TRACKED_PID}, table=table)
    watchdog._scan_and_dismiss()
    assert len(watchdog.get_blocking_errors()) == 1


def test_forms_are_read_while_the_bridge_notice_is_acknowledged(monkeypatch):
    watchdog, _, _ = _install(
        monkeypatch, TRACKED_PID, set(), owned_only=True,
        allowed_dialog=("Title", "Body"), dismiss_others=True,
    )
    watchdog._scan_and_dismiss()
    (record,) = watchdog.get_blocking_errors()
    assert record.acknowledged is False


def test_list_box_error_result_reads_as_no_text(monkeypatch):
    watchdog = DialogWatchdog()
    sent = []
    monkeypatch.setattr(
        watchdog, "_send_message_timeout",
        lambda *args, **_kwargs: sent.append(args) or 2**64 - 1,  # LB_ERR
    )
    assert watchdog._control_text(1, "ThunderRT6ListBox") == []
    assert len(sent) == 1


@pytest.mark.parametrize("owned_only", [True, False])
def test_child_form_is_read_after_the_launcher_exits(monkeypatch, owned_only):
    table = {
        TRACKED_PID: (1000.0, "Ras.exe", [CHILD_PID]),
        CHILD_PID: (1001.0, "Helper.exe", []),
    }
    watchdog, clicked, windows = _install(
        monkeypatch, CHILD_PID, set(), table=table, owned_only=owned_only
    )
    form = windows.pop(10)
    watchdog._scan_and_dismiss()  # the child is observed under its launcher
    del table[TRACKED_PID]
    windows[10] = form
    watchdog._scan_and_dismiss()
    assert [record.pid for record in watchdog.get_blocking_errors()] == [CHILD_PID]
    assert clicked == [(21, 0x00F5)]


@pytest.mark.parametrize("reused_pid", [TRACKED_PID, CHILD_PID])
def test_reused_pid_never_authorizes_dismissal(monkeypatch, reused_pid):
    table = {
        TRACKED_PID: (1000.0, "Ras.exe", [CHILD_PID]),
        CHILD_PID: (1001.0, "Ras.exe", []),
    }
    watchdog, clicked, windows = _install(
        monkeypatch, reused_pid, set(), table=table
    )
    form = windows.pop(10)
    watchdog._scan_and_dismiss()
    table.clear()
    table[reused_pid] = (9000.0, "Ras.exe", [])  # another session's Ras.exe
    windows[10] = form
    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []
    assert clicked == []


def test_exact_dialog_watchdog_leaves_forms_untouched(monkeypatch):
    watchdog, clicked, _ = _install(
        monkeypatch, TRACKED_PID, set(), allowed_dialog=("Title", "Body")
    )
    watchdog._scan_and_dismiss()
    assert watchdog.get_blocking_errors() == []
    assert clicked == []


@pytest.mark.skipif(os.name != "nt", reason="ctypes Win32 prototypes")
def test_send_message_timeout_declares_pointer_sized_arguments(monkeypatch):
    calls = []

    def send(*args):
        calls.append(args)
        return 1

    user32 = SimpleNamespace(SendMessageTimeoutW=send)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_kwargs: user32)
    buffer = ctypes.create_unicode_buffer(8)
    DialogWatchdog._send_message_timeout(1, 0x000D, 8, buffer)

    assert len(send.argtypes) == 7
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    for index in (0, 2, 3):  # HWND, WPARAM, LPARAM
        assert ctypes.sizeof(send.argtypes[index]) == pointer_size
    assert ctypes.sizeof(send.restype) == pointer_size
    assert calls[0][3] == ctypes.addressof(buffer)


# -- compute_plan launcher wait ----------------------------------------------


class _HungProcess:
    def __init__(self):
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        time.sleep(timeout)
        raise subprocess.TimeoutExpired("Ras.exe", timeout)


class _FakeWatchdog:
    def __init__(self, after_waits, process):
        self._after = after_waits
        self._process = process

    def _blocking_error_records(self):
        if self._process.waits < self._after:
            return []
        return [
            DismissedDialog(
                TRACKED_PID,
                "Ras.exe",
                UNSTEADY_PREP_TITLE,
                BODY,
                "Close",
                window_class="ThunderRT6FormDC",
                classification="unsteady_flow_preparation_error",
            )
        ]


def test_launcher_wait_fails_fast_on_blocking_dialog():
    process = _HungProcess()
    details = {}
    started = time.monotonic()
    with pytest.raises(RasBlockingDialogError) as excinfo:
        RasCmdr._wait_for_launcher(
            process,
            _FakeWatchdog(2, process),
            time.monotonic() + 600,
            plan_number="01",
            max_runtime_seconds=600,
            execution_details=details,
            poll_seconds=0.01,
        )
    assert time.monotonic() - started < 5
    assert "DSS File" in str(excinfo.value)
    assert UNSTEADY_PREP_TITLE in str(excinfo.value)
    assert details["blocking_dialogs"][0]["body"] == BODY


def test_launcher_wait_still_honors_deadline_without_dialogs():
    process = _HungProcess()
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="exceeded max_runtime"):
        RasCmdr._wait_for_launcher(
            process,
            _FakeWatchdog(10**9, process),
            started + 0.2,
            plan_number="01",
            max_runtime_seconds=0.2,
            poll_seconds=0.02,
        )
    assert time.monotonic() - started >= 0.2
    assert process.waits > 1


def test_form_recorded_during_the_last_poll_is_not_reported_as_a_timeout():
    process = _HungProcess()
    with pytest.raises(RasBlockingDialogError):
        RasCmdr._wait_for_launcher(
            process,
            _FakeWatchdog(1, process),
            time.monotonic() + 0.05,
            plan_number="01",
            max_runtime_seconds=0.05,
            poll_seconds=1.0,
        )


@pytest.mark.parametrize("after_waits", [0, 1])
def test_launcher_exit_does_not_drop_a_recorded_form(after_waits):
    process = SimpleNamespace(waits=0)

    def wait(timeout=None):
        process.waits += 1
        return 0

    process.wait = wait
    details = {}
    with pytest.raises(RasBlockingDialogError):
        RasCmdr._wait_for_launcher(
            process,
            _FakeWatchdog(after_waits, process),
            None,
            plan_number="01",
            max_runtime_seconds=None,
            execution_details=details,
        )
    assert len(details["blocking_dialogs"]) == 1


def test_launcher_wait_has_no_default_time_limit():
    timeouts = []
    process = SimpleNamespace(wait=lambda timeout: timeouts.append(timeout) or 0)
    RasCmdr._wait_for_launcher(
        process, None, None, plan_number="01", max_runtime_seconds=None
    )
    assert timeouts == [None]


def test_launcher_wait_returns_exit_code():
    process = SimpleNamespace(wait=lambda timeout=None: 0)
    assert (
        RasCmdr._wait_for_launcher(
            process,
            DialogWatchdog(),
            None,
            plan_number="01",
            max_runtime_seconds=None,
        )
        == 0
    )


def test_async_wait_stops_when_a_child_shows_a_form(monkeypatch, tmp_path):
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="Proj")
    (tmp_path / "Proj.p01.tmp.hdf").write_bytes(b"partial")
    for name, value in {
        "_get_hdf_path": lambda p, r: tmp_path / "Proj.p01.hdf",
        "_verify_completion": lambda *a, **k: False,
        "_rasunsteady_process_running_for_tmp_hdf": lambda _path: True,
    }.items():
        monkeypatch.setattr(RasCmdr, name, staticmethod(value))
    polls = []

    def check():
        polls.append(1)
        if len(polls) == 3:
            raise RasBlockingDialogError("form")

    with pytest.raises(RasBlockingDialogError):
        RasCmdr._wait_for_async_plan_completion(
            "01", ras_obj, poll_interval=0.0, blocking_check=check
        )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("returncode", [0, 3])
@pytest.mark.parametrize("shown_at", ["launcher", "async", "quiescence"])
def test_compute_plan_returns_the_form_as_the_failure(
    monkeypatch, tmp_path, returncode, shown_at
):
    from test_rascmdr_compute_plan_control_flow import (
        _cancellation_outcome,
        _make_skip_scenario,
        _patch_compute_launcher,
    )

    ras_obj, _ = _make_skip_scenario(monkeypatch, tmp_path)
    watchdog = DialogWatchdog()
    cancelled = []

    def show(stage):
        if stage == shown_at:
            watchdog._dismissed.append(_FakeWatchdog(0, SimpleNamespace(waits=0))
                                       ._blocking_error_records()[0])

    _patch_compute_launcher(
        monkeypatch, tmp_path, ras_obj, returncode=returncode,
        on_wait=lambda: show("launcher"),
    )

    def wait_async(*_args, blocking_check, **_kwargs):
        show("async")
        blocking_check()

    def quiesced(*_args, **_kwargs):
        show("quiescence")
        return False

    module = importlib.import_module("ras_commander.RasCmdr")
    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", lambda ras: False)
    monkeypatch.setattr(module, "_start_launch_dialog_watchdog", lambda **_k: watchdog)
    monkeypatch.setattr(RasCmdr, "_wait_for_async_plan_completion", staticmethod(wait_async))
    monkeypatch.setattr(RasCmdr, "_confirm_plan_solver_quiescence", staticmethod(quiesced))
    monkeypatch.setattr(
        RasCmdr, "cancel_plan_exact",
        staticmethod(lambda *a, **k: cancelled.append(1) or _cancellation_outcome()),
    )

    result = RasCmdr.compute_plan("01", force_rerun=True, ras_object=ras_obj)

    assert not result.success
    details = result.execution_details
    assert details["failure_type"] == "RasBlockingDialogError"
    assert details["runtime_timed_out"] is False
    assert details["blocking_dialogs"][0]["body"] == BODY
    assert cancelled == [1]


# -- other HEC-RAS launches ----------------------------------------------------


def _recorded_watchdog():
    return _FakeWatchdog(0, SimpleNamespace(waits=0))


def test_geometry_preprocessor_wait_stops_on_a_blocking_form():
    from ras_commander.geom.GeomPreprocessor import GeomPreprocessor

    process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    with pytest.raises(RasBlockingDialogError, match="not found"):
        GeomPreprocessor._monitor_compute_messages(
            process, [], time.time(), 60, [], watchdog=_recorded_watchdog()
        )


def test_blocking_form_reason_names_the_form():
    reason = watchdog_module._blocking_form_reason(_recorded_watchdog())
    assert reason.startswith("HEC_RAS_BLOCKING_ERROR_DIALOG")
    assert UNSTEADY_PREP_TITLE in reason and BODY in reason
    for watchdog in (None, object(), DialogWatchdog()):
        assert watchdog_module._blocking_form_reason(watchdog) is None


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("exits", [False, True])
def test_preprocess_plan_reports_a_blocking_form(monkeypatch, tmp_path, exits):
    preprocess_module = importlib.import_module("ras_commander.RasPreprocess")
    from test_702_plan_selection import (
        RELEASE_702,
        _make_executable,
        _patch_preprocess_route,
        _PreprocessRas,
        _write_project,
    )

    _write_project(tmp_path)
    ras_obj = _PreprocessRas(tmp_path, _make_executable(tmp_path, RELEASE_702), "7.0.2")
    _patch_preprocess_route(monkeypatch, tmp_path)
    watchdog = _recorded_watchdog()
    watchdog.add_pid = lambda pid: None
    watchdog.stop = lambda: None
    monkeypatch.setattr(
        preprocess_module, "_start_launch_dialog_watchdog", lambda **_kwargs: watchdog
    )

    class Monitor:
        enable_detailed_logging = staticmethod(lambda *_args: None)

        def __init__(self, **options):
            self.probe = options["blocking_condition"]
            self.blocked_reason = None

        def monitor_until_signal(self, _process):
            if not exits:
                self.blocked_reason = self.probe()
            return False

    monkeypatch.setattr(preprocess_module, "BcoMonitor", Monitor)
    # The fake launch has no process tree for the Terms and Conditions probe.
    monkeypatch.setattr(
        preprocess_module.RasPreprocess, "_preprocessing_tcu_probe",
        staticmethod(lambda *_args, **_kwargs: None),
    )
    result = preprocess_module.RasPreprocess.preprocess_plan(
        "03", ras_object=ras_obj, clear_existing=False, fix_line_endings=False,
        require_linux_solver_ready=False,
    )
    assert not result.success
    assert "HEC_RAS_BLOCKING_ERROR_DIALOG" in result.error
    assert BODY in result.error


# -- watchdog availability in the result ---------------------------------------


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "enabled, pywin32, reason",
    [
        (True, True, None),
        (True, False, "pywin32 (win32gui) could not be imported"),
        (False, True, "dialog_watchdog=False was passed"),
    ],
)
def test_result_records_whether_the_watchdog_ran(
    monkeypatch, tmp_path, caplog, enabled, pywin32, reason
):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", lambda ras: False)
    monkeypatch.setattr(RasCmdr, "_current_windows_session_id", lambda: 1)
    monkeypatch.setattr(watchdog_module, "_WIN32", pywin32)
    monkeypatch.setattr(DialogWatchdog, "_poll_loop", lambda self: self._stop.wait())

    # Two launches: a missing watchdog is reported for each one.
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        ras_obj, _ = _make_skip_scenario(monkeypatch, tmp_path / name)
        result = RasCmdr.compute_plan(
            "01", force_rerun=True, ras_object=ras_obj, dialog_watchdog=enabled
        )
        assert result.success  # launched in every case
        assert result.execution_details["dialog_watchdog"] == {
            "requested": enabled, "active": enabled and pywin32, "reason": reason,
        }
    warnings = [
        record.getMessage() for record in caplog.records
        if "no active dialog watchdog" in record.getMessage()
    ]
    assert len(warnings) == (2 if enabled and not pywin32 else 0)
    for message in warnings:
        assert "Install pywin32" in message
        assert "indefinitely without one" in message


# -- real HEC-RAS -------------------------------------------------------------


def _ras_exe(version):
    return Path(r"C:\Program Files (x86)\HEC\HEC-RAS") / version / "Ras.exe"


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_REAL_RAS") != "1"
    or not _ras_exe(os.environ.get("RAS_COMMANDER_DIALOG_RAS_VERSION", "6.3")).exists(),
    reason="Set RAS_COMMANDER_RUN_REAL_RAS=1 with HEC-RAS installed "
    "(RAS_COMMANDER_DIALOG_RAS_VERSION, default 6.3)",
)
def test_missing_dss_unsteady_prep_dialog_fails_fast(tmp_path):
    from ras_commander import RasExamples, init_ras_project

    version = os.environ.get("RAS_COMMANDER_DIALOG_RAS_VERSION", "6.3")
    project = RasExamples.extract_project("Balde Eagle Creek", output_path=tmp_path)
    unsteady = Path(project) / "BaldEagle.u02"
    text = unsteady.read_text()
    # Point the first (upstream flow hydrograph) boundary at a missing DSS file.
    old = "DSS Path=\nUse DSS=False\n"
    assert old in text
    text = text.replace(
        old,
        "DSS File=HMS DSS\\100.dss\n"
        "DSS Path=//BASIN/UPSTREAM/FLOW/01JAN1999/1HOUR/RUN:100/\n"
        "Use DSS=True\n",
        1,
    )
    unsteady.write_text(text)

    ras = init_ras_project(project, version)
    started = time.monotonic()
    result = RasCmdr.compute_plan("01", ras_object=ras, max_runtime=300, num_cores=2)
    elapsed = time.monotonic() - started

    details = result.execution_details
    assert not result.success
    assert elapsed < 120
    assert details["failure_type"] == "RasBlockingDialogError"
    assert details["runtime_timed_out"] is False
    dialog = details["blocking_dialogs"][0]
    assert dialog["classification"] == "unsteady_flow_preparation_error"
    assert "not found" in dialog["body"]
