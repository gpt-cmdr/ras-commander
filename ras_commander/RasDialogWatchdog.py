"""
Auto-dismiss HEC-RAS GUI dialogs during headless execution.

Background thread detects Windows dialog boxes (#32770) spawned by Ras.exe,
PipeServer.exe, RasProcess.exe, and RasPlotDriver.exe. Logs the dialog
title and body text at INFO level, then clicks OK/Yes/Close to unblock
the process.

Usage as context manager:
    with DialogWatchdog() as wd:
        process = subprocess.Popen(cmd)
        wd.add_pid(process.pid)
        process.wait()
    print(f"Dismissed {len(wd.dismissed)} dialogs")

Usage standalone:
    wd = DialogWatchdog()
    wd.start()
    ...
    wd.stop()
"""

import hashlib
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .Decorators import log_call
from .LoggingConfig import get_logger

try:
    import win32gui
    import win32con
    import win32process
    _WIN32 = True
except (ImportError, OSError):
    win32gui = win32con = win32process = None
    _WIN32 = False

try:
    import psutil
    _PSUTIL = True
except ImportError:
    psutil = None
    _PSUTIL = False

logger = get_logger(__name__)

_DIALOG_CLASS = "#32770"

_RAS_PROCESS_NAMES = frozenset({
    "ras.exe",
    "pipeserver.exe",
    "rasprocess.exe",
    "rasplotdriver.exe",
})

_DISMISS_LABELS = ["OK", "&OK", "Yes", "&Yes", "Close", "&Close"]
_DECLINE_LABELS = ["No", "&No", "Cancel", "&Cancel", "Close", "&Close"]
_OPTIONAL_INSTALL_PATTERNS = ("install the example projects",)
_WIN32_UNAVAILABLE_WARNED = False

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_STRICT_EXAMPLE_INSTALL_PROMPTS = frozenset(
    {
        "do you want to install the example projects for hec-ras?",
    }
)
_STRICT_DECLINE_BUTTONS = ("no", "cancel")
_STRICT_ACTION_TIMEOUT_MS = 500
_STRICT_STOP_TIMEOUT_SECONDS = 5.0
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002

# HEC-RAS 6.x Ras.exe is a Visual Basic 6 program. Its own error reports are
# VB6 forms (``ThunderRT6FormDC``), not Win32 ``#32770`` message boxes, and
# their controls use ``ThunderRT6*`` classes. Dismissing one with Close does not
# let the run continue: Ras.exe stays alive until it is stopped.
_VB6_FORM_CLASS_PREFIXES = ("thunderrt6form", "thunderform")
_VB6_BUTTON_CLASSES = frozenset({"thunderrt6commandbutton", "thundercommandbutton"})
_TEXT_CONTROL_CLASSES = frozenset(
    {
        "static",
        "edit",
        "listbox",
        "thunderrt6textbox",
        "thundertextbox",
        "thunderrt6listbox",
        "thunderlistbox",
    }
)
_LISTBOX_CLASSES = frozenset({"listbox", "thunderrt6listbox", "thunderlistbox"})
_VB6_DISMISS_LABELS = ("close", "ok")
# Buttons that only save or copy the report text. HEC-RAS error forms show them
# beside Close; they offer no choice about the run.
_VB6_REPORT_BUTTONS = frozenset({"file", "print", "clipboard"})
# Scans allowed for a recognized form to finish drawing its text and Close
# button before it is recorded as it stands.
_VB6_FORM_READY_SCANS = 3
# Buttons that identify a progress or interactive form rather than an error
# report. A form exposing any of these is never treated as a blocking error.
_VB6_NON_ERROR_BUTTONS = frozenset({"pause", "stop", "cancel", "compute", "abort"})
# Progress forms. They show compute messages, so their text is never evidence of
# a blocking error form.
_VB6_PROGRESS_TITLES = frozenset({"hec-ras computations", "loading file"})
# RAS-named helpers that do not compute; a run can still be blocked beside them.
_NON_ENGINE_PROCESS_NAMES = frozenset({"ras.exe", "rasplotdriver.exe"})
# Reviewed HEC-RAS blocking error forms: (classification, title/body phrase).
_KNOWN_BLOCKING_ERROR_PHRASES = (
    (
        "unsteady_flow_preparation_error",
        "errors were found preparing unsteady flow data",
    ),
)
_GENERIC_ERROR_PATTERN = re.compile(r"\berrors?\b")
_MAX_DIALOG_TEXT_ITEMS = 100
_MAX_DIALOG_TEXT_CHARS = 4000
_LB_GETCOUNT = 0x018B
_LB_GETTEXT = 0x0189
_LB_GETTEXTLEN = 0x018A
_WM_GETTEXT = 0x000D
_BM_CLICK = 0x00F5
_GWL_STYLE = -16
_WS_VISIBLE = 0x10000000


class RasBlockingDialogError(RuntimeError):
    """A HEC-RAS process showed an error dialog that blocks the run."""


def _is_vb6_form_class(window_class: str) -> bool:
    return str(window_class or "").casefold().startswith(_VB6_FORM_CLASS_PREFIXES)


def _form_is_shown(hwnd) -> bool:
    """Return True when a top-level form is shown, also without a display.

    ``IsWindowVisible`` needs the window and every ancestor to be visible. On
    the non-interactive window station of a service or SSH session the desktop
    window itself is not visible, so it returns False for every window there.
    Only in that case, use the form's own ``WS_VISIBLE`` style: HEC-RAS sets it
    on the forms it shows and not on the ones it creates hidden. On an
    interactive desktop the ``IsWindowVisible`` answer is final.
    """
    if win32gui.IsWindowVisible(hwnd):
        return True
    if win32gui.IsWindowVisible(win32gui.GetDesktopWindow()):
        return False
    return bool(win32gui.GetWindowLong(hwnd, _GWL_STYLE) & _WS_VISIBLE)


def _blocking_form_reason(watchdog) -> Optional[str]:
    """Describe the first blocking error form a watchdog recorded, if any."""
    read_records = getattr(watchdog, "_blocking_error_records", None)
    records = read_records() if read_records is not None else []
    if not records:
        return None
    detail = records[0].body or "(no dialog text was readable)"
    return (
        "HEC_RAS_BLOCKING_ERROR_DIALOG: HEC-RAS showed an error dialog that "
        f"stops this run: {records[0].title!r}: {detail}"
    )


def _normalized_button_label(label) -> str:
    return str(label or "").replace("&", "").strip(" .\u2026").casefold()


@log_call
def classify_ras_dialog(
    window_class: str,
    title: str,
    body: str = "",
    button_labels=(),
) -> Optional[str]:
    """Classify a top-level HEC-RAS window as a blocking error dialog.

    Args:
        window_class: Win32 class name of the top-level window.
        title: Window caption.
        body: Text read from the window's static, text, and list controls.
        button_labels: Captions of the window's buttons.

    Returns:
        ``"unsteady_flow_preparation_error"`` or another reviewed phrase
        classification for known HEC-RAS error forms, ``"blocking_error"`` for
        other VB6 error forms whose only buttons are Close/OK and, optionally,
        File, Print, or Clipboard, or ``None`` when the window is not a
        blocking error form. Win32
        ``#32770`` message boxes return ``None``; :class:`DialogWatchdog`
        keeps dismissing those so the run can continue.
    """
    return _classify_ras_dialog(window_class, title, body, button_labels)


def _classify_ras_dialog(window_class, title, body="", button_labels=()):
    """Classify without call logging, for the watchdog's polling thread."""
    if not _is_vb6_form_class(window_class):
        return None
    normalized_title = " ".join(str(title or "").split()).casefold()
    normalized_body = " ".join(str(body or "").split()).casefold()
    labels = {_normalized_button_label(label) for label in button_labels}
    if labels & _VB6_NON_ERROR_BUTTONS or normalized_title in _VB6_PROGRESS_TITLES:
        return None
    for classification, phrase in _KNOWN_BLOCKING_ERROR_PHRASES:
        if phrase in normalized_title or phrase in normalized_body:
            return classification
    if not labels.intersection(_VB6_DISMISS_LABELS):
        return None
    if labels - set(_VB6_DISMISS_LABELS) - _VB6_REPORT_BUTTONS:
        # Another action is offered, so the form may be asking a question.
        return None
    if _GENERIC_ERROR_PATTERN.search(normalized_title):
        return "blocking_error"
    return None


def _same_process_start(observed: Optional[float], expected: Optional[float]) -> bool:
    """Return True when two creation times identify the same process start.

    A PID alone is not an identity: Windows reuses the PID of an exited
    process, so a PID is only trusted together with its creation time.
    """
    if observed is None or expected is None:
        return False
    try:
        observed = float(observed)
        expected = float(expected)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(observed) and math.isfinite(expected)):
        return False
    return math.isclose(observed, expected, rel_tol=0.0, abs_tol=1e-6)


def _process_create_time(pid: int) -> Optional[float]:
    """Return a live process's creation time, or None when unavailable."""
    if not _PSUTIL:
        return None
    try:
        create_time = float(psutil.Process(pid).create_time())
    except Exception:
        return None
    return create_time if math.isfinite(create_time) and create_time > 0 else None


def _safe_wall_time() -> float:
    """Return a finite timestamp suitable for strict JSON serialization."""
    try:
        value = float(time.time())
    except (OverflowError, TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _normalized_windows_path(path: Path | str) -> str:
    """Normalize a Windows executable path without requiring it to exist."""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _file_identity(stat_result: os.stat_result) -> tuple[int, ...]:
    """Return the strongest stable file fields exposed by Python on Windows."""
    return (
        int(stat_result.st_dev),
        int(stat_result.st_ino),
        int(stat_result.st_size),
        int(stat_result.st_mtime_ns),
        int(stat_result.st_ctime_ns),
    )


def _stable_file_sha256(path: Path) -> str:
    """Hash bytes from one stable handle still bound to the requested path."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        path_before = _file_identity(path.stat())
        handle_before = _file_identity(os.fstat(stream.fileno()))
        if path_before[:4] != handle_before[:4]:
            raise OSError("executable path changed before hashing")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        handle_after = _file_identity(os.fstat(stream.fileno()))
        path_after = _file_identity(path.stat())
    if handle_before != handle_after:
        raise OSError("opened executable changed while hashing")
    # Windows can expose a slightly different ctime through a path lookup and
    # an open handle. Device, file ID/inode, size, and mtime must still bind the
    # post-hash path to the exact handle whose bytes were read.
    if handle_after[:4] != path_after[:4]:
        raise OSError("executable path was replaced while hashing")
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class _ExactRasProcessIdentity:
    """Private, immutable identity for one exact ``Ras.exe`` process."""

    pid: int
    create_time: float
    process_name: str
    executable_path: Path
    executable_sha256: str

    def __post_init__(self) -> None:
        if isinstance(self.pid, bool) or not isinstance(self.pid, int) or self.pid <= 0:
            raise ValueError("pid must be a positive integer")
        try:
            create_time = float(self.create_time)
        except (TypeError, ValueError) as exc:
            raise ValueError("create_time must be a positive finite number") from exc
        if not math.isfinite(create_time) or create_time <= 0:
            raise ValueError("create_time must be a positive finite number")
        if (
            not isinstance(self.process_name, str)
            or self.process_name.casefold() != "ras.exe"
        ):
            raise ValueError("process_name must identify Ras.exe exactly")
        executable_path = Path(self.executable_path)
        if executable_path.name.casefold() != "ras.exe":
            raise ValueError("executable_path must name Ras.exe exactly")
        if not executable_path.is_absolute():
            raise ValueError("executable_path must be absolute")
        if not isinstance(self.executable_sha256, str) or not _SHA256_PATTERN.fullmatch(
            self.executable_sha256
        ):
            raise ValueError("executable_sha256 must be a lowercase SHA-256 digest")
        object.__setattr__(self, "create_time", create_time)
        object.__setattr__(self, "executable_path", executable_path)

    def _as_evidence(self) -> dict:
        return {
            "pid": self.pid,
            "create_time": self.create_time,
            "process_name": self.process_name,
            "executable_path": str(self.executable_path),
            "executable_sha256": self.executable_sha256,
        }


@dataclass(frozen=True, slots=True)
class _StrictDialogActionRule:
    """Reviewed private allowlist rule for a single safe dialog action."""

    rule_id: str
    exact_bodies: frozenset[str]
    decline_buttons: tuple[str, ...]


_STRICT_DIALOG_ACTION_RULES = (
    _StrictDialogActionRule(
        rule_id="decline_optional_example_install",
        exact_bodies=_STRICT_EXAMPLE_INSTALL_PROMPTS,
        decline_buttons=_STRICT_DECLINE_BUTTONS,
    ),
)


class _ExactDialogObserver:
    """Observe dialogs for one exact process and preserve unknown dialogs.

    This private observer is used by the opt-in
    ``RasControl.run_plan(observe_dialogs=True)`` path. Unlike
    :class:`DialogWatchdog`, it never discovers processes, never clicks a generic
    first button, and never sends ``WM_CLOSE``. The sole reviewed action is to
    decline the exact optional example-install prompt.
    """

    def __init__(
        self,
        identity: _ExactRasProcessIdentity,
        poll_interval: float = 1.5,
    ) -> None:
        try:
            interval = float(poll_interval)
        except (TypeError, ValueError) as exc:
            raise ValueError("poll_interval must be a positive finite number") from exc
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("poll_interval must be a positive finite number")
        self._identity = identity
        self._poll_interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._observations: list[dict] = []
        self._identity_checks: list[dict] = []
        self._seen_hwnds: set[int] = set()
        self._lock = threading.Lock()
        self._action_gate = threading.Lock()
        self._available = bool(_WIN32 and _PSUTIL)
        self._start_attempted = False
        self._started = False
        self._start_status = "not_attempted"
        self._stop_requested = False
        self._stop_confirmed = False
        self._stop_timeout_seconds = _STRICT_STOP_TIMEOUT_SECONDS
        self._stop_status = "not_requested"
        self._stop_elapsed_seconds = 0.0
        self._identity_check_count = 0
        self._last_identity_check_timestamp: float | None = None
        self._lifecycle = "created"
        self._lifecycle_transitions = [
            {
                "sequence": 1,
                "state": "created",
                "reason": "observer_created",
                "timestamp": _safe_wall_time(),
            }
        ]

    def _transition_lifecycle(self, state: str, reason: str) -> None:
        with self._lock:
            self._lifecycle = state
            self._lifecycle_transitions.append(
                {
                    "sequence": len(self._lifecycle_transitions) + 1,
                    "state": state,
                    "reason": reason,
                    "timestamp": _safe_wall_time(),
                }
            )

    def _start(self) -> bool:
        self._start_attempted = True
        if self._thread and self._thread.is_alive():
            self._start_status = "restart_refused_thread_alive"
            self._transition_lifecycle(
                self._lifecycle,
                "restart_refused_thread_alive",
            )
            return False
        self._started = False
        self._available = bool(_WIN32 and _PSUTIL)
        if not self._available:
            self._record_identity_check("identity_unverified")
            self._start_status = "dependency_unavailable"
            self._transition_lifecycle("unavailable", "dependency_unavailable")
            return False
        self._stop.clear()
        self._stop_requested = False
        self._stop_confirmed = False
        self._stop_status = "not_requested"
        self._stop_elapsed_seconds = 0.0
        self._thread = threading.Thread(
            target=self._poll_loop,
            daemon=True,
            name="ExactRasDialogObserver",
        )
        try:
            self._thread.start()
        except Exception as exc:
            self._start_status = "thread_start_failed"
            self._transition_lifecycle(
                "start_failed",
                f"thread_start_failed:{type(exc).__name__}",
            )
            raise
        self._started = True
        self._start_status = "started"
        self._transition_lifecycle("running", "thread_started")
        return True

    def _stop_observing(self) -> None:
        started = time.monotonic()
        deadline = started + self._stop_timeout_seconds
        self._stop_requested = True
        self._stop_confirmed = False
        self._stop.set()
        # If a bounded action already began, wait for its outcome. If a scan is
        # blocked before the action gate, it will observe the stop event inside
        # this gate and cannot click after this method returns.
        remaining = max(0.0, deadline - time.monotonic())
        acquired = self._action_gate.acquire(timeout=remaining)
        if not acquired:
            self._stop_status = "action_gate_timeout"
            self._stop_elapsed_seconds = max(0.0, time.monotonic() - started)
            self._transition_lifecycle("stop_timeout", "action_gate_timeout")
            return
        self._action_gate.release()

        if self._thread and self._thread.is_alive():
            remaining = max(0.0, deadline - time.monotonic())
            self._thread.join(timeout=remaining)
        self._stop_elapsed_seconds = max(0.0, time.monotonic() - started)
        if self._thread and self._thread.is_alive():
            self._stop_status = "thread_timeout"
            self._transition_lifecycle("stop_timeout", "thread_timeout")
        elif not self._started:
            self._stop_confirmed = True
            self._stop_status = "stopped_before_start"
            self._transition_lifecycle("stopped", "stopped_before_start")
        else:
            self._stop_confirmed = True
            self._stop_status = "completed"
            self._transition_lifecycle("stopped", "stop_confirmed")

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception as exc:
                logger.debug("Exact dialog observer scan error: %s", exc)
            self._stop.wait(self._poll_interval)

    def _record_identity_check(self, state: str) -> None:
        timestamp = _safe_wall_time()
        with self._lock:
            self._identity_check_count += 1
            self._last_identity_check_timestamp = timestamp
            if self._identity_checks and self._identity_checks[-1]["state"] == state:
                return
            self._identity_checks.append(
                {
                    "state": state,
                    "first_check_count": self._identity_check_count,
                    "timestamp": timestamp,
                }
            )

    def _inspect_process_metadata(self, process) -> tuple[str, Path | None]:
        if int(getattr(process, "pid", -1)) != self._identity.pid:
            return "pid_reused", None
        try:
            observed_create_time = float(process.create_time())
        except Exception as exc:
            no_such_process = getattr(psutil, "NoSuchProcess", ())
            if no_such_process and isinstance(exc, no_such_process):
                return "absent", None
            return "identity_unverified", None
        if not math.isfinite(observed_create_time):
            return "identity_unverified", None
        if not _same_process_start(observed_create_time, self._identity.create_time):
            return "pid_reused", None

        try:
            observed_name = process.name()
        except Exception:
            return "identity_unverified", None
        if not isinstance(observed_name, str):
            return "identity_unverified", None
        if observed_name.casefold() != self._identity.process_name.casefold():
            return "name_mismatch", None

        try:
            observed_path = Path(process.exe())
        except Exception:
            return "identity_unverified", None
        if _normalized_windows_path(observed_path) != _normalized_windows_path(
            self._identity.executable_path
        ):
            return "path_mismatch", None
        return "exact", observed_path

    def _verify_identity(self) -> str:
        if not _PSUTIL:
            return "identity_unverified"
        try:
            process = psutil.Process(self._identity.pid)
        except Exception as exc:
            no_such_process = getattr(psutil, "NoSuchProcess", ())
            if no_such_process and isinstance(exc, no_such_process):
                return "absent"
            return "identity_unverified"

        state, observed_path = self._inspect_process_metadata(process)
        if state != "exact" or observed_path is None:
            return state

        try:
            observed_sha256 = _stable_file_sha256(observed_path)
        except (OSError, PermissionError, ValueError):
            return "identity_unverified"

        final_state, final_path = self._inspect_process_metadata(process)
        if final_state != "exact" or final_path is None:
            return final_state
        if _normalized_windows_path(final_path) != _normalized_windows_path(observed_path):
            return "path_mismatch"
        if observed_sha256 != self._identity.executable_sha256:
            return "hash_mismatch"
        return "exact"

    def _scan_once(self) -> None:
        identity_state = self._verify_identity()
        self._record_identity_check(identity_state)
        if identity_state != "exact":
            return

        dialogs: list[tuple[int, int]] = []

        def _enum_cb(hwnd, _) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                if win32gui.GetClassName(hwnd) != _DIALOG_CLASS:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid == self._identity.pid:
                    dialogs.append((hwnd, pid))
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_enum_cb, None)
        for hwnd, pid in dialogs:
            with self._lock:
                if hwnd in self._seen_hwnds:
                    continue
                self._seen_hwnds.add(hwnd)
            self._observe(hwnd, pid)

    @staticmethod
    def _normalize_dialog_text(value: str) -> str:
        return " ".join(value.split()).casefold()

    @staticmethod
    def _normalize_button_label(value: str) -> str:
        return value.replace("&", "").strip().casefold()

    def _read_dialog(self, hwnd: int) -> tuple[str, str, list[tuple[int, str]]]:
        title = win32gui.GetWindowText(hwnd)
        body_parts: list[str] = []
        buttons: list[tuple[int, str]] = []

        def _child_cb(child, _) -> bool:
            try:
                child_class = win32gui.GetClassName(child)
                text = win32gui.GetWindowText(child)
                if child_class == "Static" and text and text.strip():
                    body_parts.append(text.strip())
                elif child_class == "Button" and text:
                    buttons.append((child, text))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
        except Exception:
            pass
        return title, " | ".join(body_parts), buttons

    def _match_allowlisted_action(
        self,
        body: str,
        buttons: list[tuple[int, str]],
    ) -> tuple[_StrictDialogActionRule, int, str] | None:
        normalized_body = self._normalize_dialog_text(body)
        for rule in _STRICT_DIALOG_ACTION_RULES:
            if normalized_body not in rule.exact_bodies:
                continue
            for requested_label in rule.decline_buttons:
                for button_hwnd, button_label in buttons:
                    if self._normalize_button_label(button_label) == requested_label:
                        return rule, button_hwnd, button_label
        return None

    def _dialog_window_is_exact(self, hwnd: int) -> bool:
        try:
            if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return False
            if win32gui.GetClassName(hwnd) != _DIALOG_CLASS:
                return False
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            return int(pid) == self._identity.pid
        except Exception:
            return False

    def _button_is_exact(
        self,
        dialog_hwnd: int,
        button_hwnd: int,
        expected_label: str,
    ) -> bool:
        try:
            if not win32gui.IsWindow(button_hwnd):
                return False
            if win32gui.GetClassName(button_hwnd) != "Button":
                return False
            if not win32gui.IsChild(dialog_hwnd, button_hwnd):
                return False
            _, pid = win32process.GetWindowThreadProcessId(button_hwnd)
            if int(pid) != self._identity.pid:
                return False
            observed_label = win32gui.GetWindowText(button_hwnd)
            return self._normalize_button_label(observed_label) == (
                self._normalize_button_label(expected_label)
            )
        except Exception:
            return False

    def _revalidate_allowlisted_action(
        self,
        hwnd: int,
    ) -> tuple[
        str,
        str | None,
        str | None,
        list[tuple[int, str]],
        tuple[_StrictDialogActionRule, int, str] | None,
        str,
    ]:
        identity_state = self._verify_identity()
        self._record_identity_check(identity_state)
        if identity_state != "exact":
            return (
                "identity_changed",
                None,
                None,
                [],
                None,
                identity_state,
            )
        if not self._dialog_window_is_exact(hwnd):
            return "dialog_window_changed", None, None, [], None, identity_state

        title, body, buttons = self._read_dialog(hwnd)
        matched = self._match_allowlisted_action(body, buttons)
        if matched is None:
            return "dialog_content_changed", title, body, buttons, None, identity_state
        _, button_hwnd, button_label = matched
        if not self._button_is_exact(hwnd, button_hwnd, button_label):
            return "button_window_changed", title, body, buttons, None, identity_state
        return "exact", title, body, buttons, matched, identity_state

    @staticmethod
    def _is_message_timeout(exc: Exception) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        if getattr(exc, "winerror", None) == 1460:
            return True
        return bool(exc.args and exc.args[0] == 1460)

    def _bounded_click(self, button_hwnd: int) -> tuple[str, str | None]:
        if self._stop.is_set():
            return "stop_requested", None
        sender = getattr(win32gui, "SendMessageTimeout", None)
        if not callable(sender):
            return "unavailable", "SendMessageTimeoutUnavailable"
        try:
            sender(
                button_hwnd,
                0x00F5,
                0,
                0,
                _SMTO_BLOCK | _SMTO_ABORTIFHUNG,
                _STRICT_ACTION_TIMEOUT_MS,
            )
        except Exception as exc:
            if self._is_message_timeout(exc):
                return "timed_out", type(exc).__name__
            return "failed", type(exc).__name__
        return "completed", None

    def _observe(self, hwnd: int, pid: int) -> None:
        identity_state = self._verify_identity()
        self._record_identity_check(identity_state)
        if identity_state != "exact":
            with self._lock:
                self._seen_hwnds.discard(hwnd)
            return

        try:
            title, body, buttons = self._read_dialog(hwnd)
            matched = self._match_allowlisted_action(body, buttons)
            classification = "unknown_preserved"
            action = "none"
            button = None
            rule_id = None
            identity_state = "exact"
            action_status = "not_requested"
            action_error_type = None
            action_timeout_ms = None
            proof_state = "not_applicable"
            revalidated_title = None
            revalidated_body = None
            revalidated_buttons: list[tuple[int, str]] = []

            if matched is not None:
                action_timeout_ms = _STRICT_ACTION_TIMEOUT_MS
                with self._action_gate:
                    if self._stop.is_set():
                        proof_state = "stop_requested"
                        action_status = "stop_requested"
                        classification = "stop_requested_preserved"
                    else:
                        (
                            proof_state,
                            revalidated_title,
                            revalidated_body,
                            revalidated_buttons,
                            revalidated_match,
                            identity_state,
                        ) = self._revalidate_allowlisted_action(hwnd)
                        if self._stop.is_set():
                            proof_state = "stop_requested"
                            action_status = "stop_requested"
                            classification = "stop_requested_preserved"
                        elif proof_state == "exact" and revalidated_match is not None:
                            rule, button_hwnd, button_label = revalidated_match
                            action = "BM_CLICK"
                            button = button_label
                            rule_id = rule.rule_id
                            action_status, action_error_type = self._bounded_click(
                                button_hwnd
                            )
                            if action_status == "completed":
                                classification = "allowlisted_dialog_declined"
                            elif action_status == "stop_requested":
                                action = "none"
                                proof_state = "stop_requested"
                                classification = "stop_requested_preserved"
                            elif action_status == "timed_out":
                                classification = "action_timeout_outcome_unknown"
                            elif action_status == "unavailable":
                                action = "none"
                                classification = "bounded_action_unavailable_preserved"
                            else:
                                classification = "action_failed_outcome_unknown"
                        elif proof_state == "identity_changed":
                            classification = "identity_changed_preserved"
                        elif proof_state == "dialog_window_changed":
                            classification = "dialog_window_changed_preserved"
                        elif proof_state == "button_window_changed":
                            classification = "button_window_changed_preserved"
                        else:
                            classification = "dialog_content_changed_preserved"

            observation = {
                "hwnd": int(hwnd),
                "pid": int(pid),
                "title": str(title),
                "body": str(body),
                "button_labels": [str(label) for _, label in buttons],
                "classification": classification,
                "action": action,
                "button": button,
                "rule_id": rule_id,
                "identity_state": identity_state,
                "proof_state": proof_state,
                "action_status": action_status,
                "action_timeout_ms": action_timeout_ms,
                "action_error_type": action_error_type,
                "revalidated_title": revalidated_title,
                "revalidated_body": revalidated_body,
                "revalidated_button_labels": [
                    str(label) for _, label in revalidated_buttons
                ],
                "timestamp": _safe_wall_time(),
            }
            with self._lock:
                self._observations.append(observation)
        except Exception as exc:
            logger.debug("Exact dialog observer failed for hwnd %s: %s", hwnd, exc)
            with self._lock:
                self._seen_hwnds.discard(hwnd)

    def _evidence(self) -> dict:
        with self._lock:
            observations = [dict(item) for item in self._observations]
            identity_checks = [dict(item) for item in self._identity_checks]
            lifecycle_transitions = [
                dict(item) for item in self._lifecycle_transitions
            ]
            lifecycle = self._lifecycle
            identity_check_count = self._identity_check_count
            last_identity_check_timestamp = self._last_identity_check_timestamp
        thread_alive = bool(self._thread and self._thread.is_alive())
        return {
            "scope": "exact_controller_identity",
            "process_discovery": False,
            "lifecycle": lifecycle,
            "lifecycle_transitions": lifecycle_transitions,
            "available": self._available,
            "start_attempted": self._start_attempted,
            "started": self._started,
            "start_status": self._start_status,
            "stop_requested": self._stop_requested,
            "stop_confirmed": self._stop_confirmed,
            "thread_alive": thread_alive,
            "stop_status": self._stop_status,
            "stop_timeout_seconds": self._stop_timeout_seconds,
            "stop_elapsed_seconds": self._stop_elapsed_seconds,
            "target": self._identity._as_evidence(),
            "observed_count": len(observations),
            "action_count": sum(
                item["action_status"] == "completed" for item in observations
            ),
            "action_attempt_count": sum(
                item["action_status"] in {"completed", "timed_out", "failed"}
                for item in observations
            ),
            "stop_prevented_action_count": sum(
                item["action_status"] == "stop_requested" for item in observations
            ),
            "observations": observations,
            "identity_checks": identity_checks,
            "identity_check_count": identity_check_count,
            "last_identity_check_timestamp": last_identity_check_timestamp,
        }


def _is_ok_label(text: Optional[str]) -> bool:
    return bool(text) and text.replace("&", "").strip().casefold() == "ok"


class DismissedDialog:
    """Record of a single dismissed dialog."""

    __slots__ = (
        "pid",
        "process_name",
        "title",
        "body",
        "button",
        "timestamp",
        "acknowledged",
        "window_class",
        "classification",
    )

    def __init__(
        self,
        pid: int,
        process_name: str,
        title: str,
        body: str,
        button: str,
        acknowledged: bool = False,
        window_class: str = _DIALOG_CLASS,
        classification: Optional[str] = None,
    ):
        self.pid = pid
        self.process_name = process_name
        self.title = title
        self.body = body
        self.button = button
        self.timestamp = time.time()
        # True when the dialog matched ``allowed_dialog`` exactly and was
        # answered with its OK button.
        self.acknowledged = acknowledged
        self.window_class = window_class
        self.classification = classification

    @property
    def is_blocking_error(self) -> bool:
        """True when dismissing this dialog does not let the run continue."""
        return self.classification is not None

    @log_call
    def to_dict(self) -> dict:
        """Return a JSON-safe record for execution diagnostics."""
        return {
            "pid": int(self.pid),
            "process_name": str(self.process_name),
            "window_class": str(self.window_class),
            "classification": self.classification,
            "title": str(self.title),
            "body": str(self.body),
            "button": str(self.button),
            "acknowledged": bool(self.acknowledged),
            "timestamp": float(self.timestamp),
        }

    def __repr__(self) -> str:
        return (
            f"DismissedDialog(pid={self.pid}, process={self.process_name!r}, "
            f"title={self.title!r}, button={self.button!r}, "
            f"classification={self.classification!r})"
        )


class DialogWatchdog:
    """Auto-dismiss HEC-RAS dialog windows during headless execution.

    Parameters
    ----------
    pids : set[int], optional
        Explicit PIDs to monitor. Unless ``owned_only`` is set, every running
        RAS-related process found via psutil is monitored as well.
    poll_interval : float
        Seconds between window scans (default 1.5).
    process_names : set[str], optional
        Lowercase executable names to treat as RAS processes.
    owned_only : bool
        Monitor only the registered PIDs and their RAS-related descendants,
        never other RAS processes on the host (for example runs started by
        another session or agent). Each owned PID is stored with its process
        creation time; a registered PID whose creation time cannot be read
        (because it has already exited, for example) is never trusted.
        Ownership extends only to processes observed as children of an owned
        process while that process was alive. Each descendant is kept with
        its own creation time and its children are discovered from it even
        after its parent exits, so a launcher that exits between scans does
        not hide the dialogs of the solver it started. A PID Windows reuses
        for another process is never treated as owned. Default ``False``
        (host-wide discovery).
    allowed_dialog : tuple[str, str], optional
        Acknowledge only a dialog whose (title, body) matches exactly and that
        has an OK button, and record it with ``acknowledged=True``. Unless
        ``dismiss_others`` is set, every other dialog is left untouched.
        Default ``None`` (dismiss any dialog of a watched process).
    dismiss_others : bool
        With ``allowed_dialog``, keep dismissing every other dialog of a
        watched process as usual, so one watchdog both acknowledges the
        exact dialog and dismisses the rest. Default ``False``.

    Notes
    -----
    VB6 error forms are inspected only for registered PIDs and their
    descendants, in every mode, and never when ``allowed_dialog`` restricts
    the watchdog to one exact dialog. They need psutil, which verifies each
    process identity. They are also recognized in a non-interactive session
    (a service or SSH session), where Windows reports no window as visible.
    Win32 message boxes are not: there they are still skipped.
    """

    def __init__(
        self,
        pids: Optional[Set[int]] = None,
        poll_interval: float = 1.5,
        process_names: Optional[Set[str]] = None,
        owned_only: bool = False,
        *,
        allowed_dialog: Optional[Tuple[str, str]] = None,
        dismiss_others: bool = False,
    ):
        self._owned_only = bool(owned_only)
        self._allowed_dialog = allowed_dialog
        self._dismiss_others = bool(dismiss_others)
        self._pids: Set[int] = set(pids) if pids else set()
        # Owned-only identities. Roots: PID -> creation time read when the
        # PID was registered; a PID whose creation time could not be read is
        # not recorded, because nothing proves which process it named.
        # Descendants: PID -> (creation time, is a RAS-named process), for
        # every process observed as a child of a live owned process.
        self._root_identities: Dict[int, float] = {}
        self._descendants: Dict[int, tuple] = {}
        for pid in self._pids:
            self._register_owned_root(pid, _process_create_time(pid))
        self._poll_interval = poll_interval
        self._process_names = process_names or _RAS_PROCESS_NAMES
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self._dismissed: List[DismissedDialog] = []
        self._lock = threading.Lock()
        self._seen_hwnds: Set[int] = set()
        # VB6 forms already recorded, and scans spent waiting for a recognized
        # form to finish drawing. Keys are (hwnd, pid, title).
        self._seen_forms: Set[tuple] = set()
        self._pending_forms: Dict[tuple, int] = {}
        # Owned dialogs seen in consecutive scans: hwnd -> (scan count, pid,
        # title, body). Counted per scan, never timed, so a dialog that keeps
        # surviving dismissal is reported without a wall-clock limit.
        self._persistent_dialogs: Dict[int, tuple] = {}
        self._psutil_unavailable_logged = False
        self._psutil_failure_logged = False

    # -- context manager ---------------------------------------------------

    def __enter__(self) -> "DialogWatchdog":
        self.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.stop()
        return False

    # -- public API --------------------------------------------------------

    def start(self) -> None:
        if not _WIN32:
            _warn_win32_unavailable()
            return

        if self._is_running():
            logger.debug("DialogWatchdog start requested while already running")
            return

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="DialogWatchdog"
        )
        self._thread.start()
        self._started = True
        logger.debug(
            "DialogWatchdog started — polling every %.1fs for RAS dialog windows",
            self._poll_interval,
        )

    def stop(self) -> None:
        if not self._started:
            logger.debug("DialogWatchdog stop requested while watchdog is not running")
            return

        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self._started = False
        n = len(self._dismissed)
        if n:
            logger.info("DialogWatchdog stopped — dismissed %d dialog(s)", n)
        else:
            logger.debug("DialogWatchdog stopped — no dialogs encountered")

    def add_pid(self, pid: int) -> None:
        create_time = _process_create_time(pid)
        with self._lock:
            self._pids.add(pid)
            self._register_owned_root(pid, create_time)

    def remove_pid(self, pid: int) -> None:
        with self._lock:
            self._pids.discard(pid)
            self._root_identities.pop(pid, None)

    @property
    def owned_only(self) -> bool:
        """True when only registered processes and their descendants are watched."""
        return self._owned_only

    @property
    def dismissed(self) -> List[DismissedDialog]:
        with self._lock:
            return list(self._dismissed)

    @log_call
    def get_blocking_errors(
        self, pids: Optional[Set[int]] = None
    ) -> List[DismissedDialog]:
        """Return blocking error dialogs seen so far, optionally for given PIDs.

        A blocking error dialog is a HEC-RAS error form (for example the
        HEC-RAS 6.x "errors were found preparing unsteady flow data" form)
        after which Ras.exe does not continue, even once the form is closed.
        Only processes registered with :meth:`add_pid`, and their child
        processes, are inspected for these forms.
        """
        records = self._blocking_error_records()
        if pids is None:
            return records
        wanted = {int(pid) for pid in pids}
        return [record for record in records if int(record.pid) in wanted]

    def _blocking_error_records(self) -> List[DismissedDialog]:
        """Blocking records without call logging, for polling loops."""
        return [record for record in self.dismissed if record.is_blocking_error]

    def summary(self) -> str:
        records = self.dismissed
        if not records:
            return "DialogWatchdog: no dialogs dismissed"
        lines = [f"DialogWatchdog: {len(records)} dialog(s) dismissed"]
        for i, d in enumerate(records, 1):
            lines.append(
                f"  {i}. [{d.process_name} PID {d.pid}] "
                f"title={d.title!r} button={d.button!r} body={d.body!r}"
            )
        return "\n".join(lines)

    # -- internals ---------------------------------------------------------

    def _is_running(self) -> bool:
        return self._started and self._thread is not None and self._thread.is_alive()

    def _collect_ras_pids(self) -> Set[int]:
        if self._owned_only:
            return self._collect_owned_pids()

        pids: Set[int] = set()
        with self._lock:
            pids.update(self._pids)
        if not _PSUTIL:
            if not self._psutil_unavailable_logged:
                logger.debug(
                    "DialogWatchdog process discovery is limited because psutil "
                    "is not installed"
                )
                self._psutil_unavailable_logged = True
            return pids

        try:
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    name = proc.info["name"]
                    if name and name.lower() in self._process_names:
                        pids.add(proc.info["pid"])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception as exc:
            if not self._psutil_failure_logged:
                logger.debug("DialogWatchdog process discovery failed: %s", exc)
                self._psutil_failure_logged = True
        return pids

    def _register_owned_root(self, pid: int, create_time: Optional[float]) -> None:
        """Record an owned root, failing closed when its identity is unknown.

        Callers hold ``self._lock`` or run before the watchdog starts.
        """
        if create_time is None:
            # The process has exited, or its creation time is unreadable.
            # Re-reading later could capture a different process that
            # received the reused PID, so the PID never authorises dismissal.
            self._root_identities.pop(pid, None)
            logger.debug(
                "DialogWatchdog: creation time of PID %d is unavailable; it "
                "will not be treated as owned",
                pid,
            )
            return
        self._root_identities[pid] = create_time

    def _collect_owned_pids(self) -> Set[int]:
        """Return the registered processes and their RAS descendants.

        Ownership is proved through the parent chain: a process is owned only
        if it was observed as a child of an owned process while that parent
        was alive, and it was not created before that parent. Every owned
        process is stored with its creation time and revalidated at each
        scan; the walk continues from every live owned process, so children
        are found even after their parent or the root has exited. Entries
        whose process has exited or whose PID now names another process are
        dropped.
        """
        with self._lock:
            roots = dict(self._root_identities)
            known = dict(self._descendants)
        if not _PSUTIL:
            if not self._psutil_unavailable_logged:
                logger.warning(
                    "DialogWatchdog(owned_only=True) needs psutil to verify "
                    "process identities; no dialogs will be dismissed"
                )
                self._psutil_unavailable_logged = True
            return set()

        live_roots: Set[int] = set()
        descendants: Dict[int, tuple] = {}
        # (process, its creation time) for every live, verified owned process.
        frontier: List[tuple] = []

        def _note_failure(exc: Exception) -> None:
            if not self._psutil_failure_logged:
                logger.debug("DialogWatchdog descendant discovery failed: %s", exc)
                self._psutil_failure_logged = True

        def _verified(pid: int, expected: float):
            try:
                process = psutil.Process(pid)
                if _same_process_start(process.create_time(), expected):
                    return process
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            except Exception as exc:
                _note_failure(exc)
            return None

        for root, expected in roots.items():
            process = _verified(root, expected)
            if process is not None:
                live_roots.add(root)
                frontier.append((process, expected))
        for pid, (expected, is_ras) in known.items():
            if pid in roots:
                continue
            process = _verified(pid, expected)
            if process is not None:
                descendants[pid] = (expected, is_ras)
                frontier.append((process, expected))

        visited: Set[int] = set(live_roots) | set(descendants)
        while frontier:
            parent, parent_created = frontier.pop()
            try:
                children = list(parent.children())
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception as exc:
                _note_failure(exc)
                continue
            for child in children:
                try:
                    if child.pid in visited:
                        continue
                    create_time = float(child.create_time())
                    # A process created before its reported parent is not its
                    # child: the parent PID it reports was reused.
                    if not (
                        math.isfinite(create_time)
                        and create_time > 0
                        and create_time >= parent_created
                    ):
                        continue
                    is_ras = child.name().lower() in self._process_names
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                except Exception as exc:
                    _note_failure(exc)
                    continue
                visited.add(child.pid)
                descendants[child.pid] = (create_time, is_ras)
                frontier.append((child, create_time))

        with self._lock:
            self._descendants = descendants
        return live_roots | {pid for pid, (_, is_ras) in descendants.items() if is_ras}

    def _owned_identity_current(self, pid: int) -> bool:
        """Revalidate an owned PID immediately before acting on its window."""
        if not _PSUTIL:
            return False
        with self._lock:
            if pid in self._root_identities:
                expected = self._root_identities[pid]
            elif pid in self._descendants:
                expected = self._descendants[pid][0]
            else:
                return False
        return _same_process_start(_process_create_time(pid), expected)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan_and_dismiss()
            except Exception as exc:
                logger.debug("DialogWatchdog scan error: %s", exc)
            self._stop.wait(self._poll_interval)

    def _collect_tracked_pids(self, ras_pids: Set[int]) -> Set[int]:
        """Return the registered processes and all of their live descendants.

        VB6 error forms are inspected only for these processes, never for
        auto-discovered Ras.exe instances belonging to other runs. Identities
        are verified as for ``owned_only``, so a descendant stays tracked
        after its launcher exits and a reused PID is never trusted.
        """
        if not _PSUTIL:
            return set()
        # ``owned_only`` already walked the tree for ``ras_pids``. Walking it
        # again would replace the identities those PIDs were verified against.
        tracked = ras_pids if self._owned_only else self._collect_owned_pids()
        with self._lock:
            return tracked | set(self._descendants)

    def _scan_and_dismiss(self) -> None:
        ras_pids = self._collect_ras_pids()
        tracked_pids: Set[int] = set()
        if self._allowed_dialog is None or self._dismiss_others:
            tracked_pids = self._collect_tracked_pids(ras_pids)
        if not ras_pids and not tracked_pids:
            return

        dialogs: List[tuple] = []
        forms: List[tuple] = []

        def _enum_cb(hwnd, _):
            try:
                window_class = win32gui.GetClassName(hwnd)
                is_form = _is_vb6_form_class(window_class)
                if window_class != _DIALOG_CLASS and not is_form:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if is_form:
                    if pid in tracked_pids and _form_is_shown(hwnd):
                        forms.append((hwnd, pid, window_class))
                elif pid in ras_pids and win32gui.IsWindowVisible(hwnd):
                    dialogs.append((hwnd, pid))
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_enum_cb, None)

        present: Set[int] = set()
        for hwnd, pid in dialogs:
            if hwnd in self._seen_hwnds:
                continue
            if self._owned_only and not self._owned_identity_current(pid):
                logger.debug(
                    "DialogWatchdog: PID %d no longer identifies an owned "
                    "process; leaving its dialog alone",
                    pid,
                )
                continue
            present.add(hwnd)
            self._note_dialog_present(hwnd, pid)
            self._seen_hwnds.add(hwnd)
            self._dismiss(hwnd, pid)
        self._forget_closed_dialogs(present)

        open_forms: Set[tuple] = set()
        for hwnd, pid, window_class in forms:
            if self._owned_identity_current(pid):
                open_forms.add(self._inspect_vb6_form(hwnd, pid, window_class))
        # A closed form is forgotten, so a later form that reuses its window
        # handle is inspected.
        self._seen_forms &= open_forms
        for key in set(self._pending_forms) - open_forms:
            del self._pending_forms[key]

    def _note_dialog_present(self, hwnd: int, pid: int) -> None:
        previous = self._persistent_dialogs.get(hwnd)
        if previous is not None and previous[1] == pid:
            count, _, title, body = previous
        else:
            count = 0
            try:
                title = win32gui.GetWindowText(hwnd)
                body = self._read_body(hwnd)
            except Exception:
                title, body = "", ""
        with self._lock:
            self._persistent_dialogs[hwnd] = (count + 1, pid, title, body)

    def _forget_closed_dialogs(self, present: Set[int]) -> None:
        with self._lock:
            for hwnd in list(self._persistent_dialogs):
                if hwnd not in present:
                    del self._persistent_dialogs[hwnd]

    def blocking_dialogs(self, min_scans: int = 3) -> Tuple[Tuple[int, str, str], ...]:
        """Owned dialogs still open after ``min_scans`` consecutive scans.

        Each scan tries to dismiss every owned dialog, so a dialog that is
        still present after several scans is blocking the owned process.
        Returns ``(pid, title, body)`` tuples; empty when none persist.
        The count is per scan and never uses a wall clock.
        """
        if isinstance(min_scans, bool) or not isinstance(min_scans, int) or min_scans < 1:
            raise ValueError("min_scans must be a positive integer")
        with self._lock:
            return tuple(
                (pid, title, body)
                for count, pid, title, body in self._persistent_dialogs.values()
                if count >= min_scans
            )

    @staticmethod
    def _send_message_timeout(hwnd, message, wparam, lparam, timeout_ms=1000):
        """Send a message without hanging on an unresponsive window."""
        import ctypes
        from ctypes import wintypes

        # A private WinDLL instance keeps these prototypes out of the shared
        # ``ctypes.windll.user32``. Without them ctypes passes handles and
        # LPARAM values as 32-bit integers.
        send = ctypes.WinDLL("user32", use_last_error=True).SendMessageTimeoutW
        send.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        )
        send.restype = wintypes.LPARAM  # LRESULT
        if isinstance(lparam, ctypes.Array):
            lparam = ctypes.addressof(lparam)
        result = ctypes.c_size_t()
        ok = send(
            hwnd,
            message,
            wparam,
            lparam,
            _SMTO_ABORTIFHUNG,
            timeout_ms,
            ctypes.byref(result),
        )
        if not ok:
            raise TimeoutError(f"SendMessageTimeout failed for hwnd {hwnd}")
        return result.value

    def _control_text(self, hwnd, control_class: str) -> List[str]:
        """Read text from a static, edit, or list control in another process."""
        import ctypes

        texts: List[str] = []
        if control_class.casefold() in _LISTBOX_CLASSES:
            count = int(self._send_message_timeout(hwnd, _LB_GETCOUNT, 0, 0))
            if count > 0x7FFFFFFF:  # LB_ERR, read as an unsigned result
                return texts
            for index in range(min(count, _MAX_DIALOG_TEXT_ITEMS)):
                length = self._send_message_timeout(hwnd, _LB_GETTEXTLEN, index, 0)
                if length <= 0 or length > _MAX_DIALOG_TEXT_CHARS:
                    continue
                buffer = ctypes.create_unicode_buffer(int(length) + 1)
                self._send_message_timeout(hwnd, _LB_GETTEXT, index, buffer)
                if buffer.value.strip():
                    texts.append(buffer.value.strip())
            return texts
        buffer = ctypes.create_unicode_buffer(_MAX_DIALOG_TEXT_CHARS)
        self._send_message_timeout(hwnd, _WM_GETTEXT, _MAX_DIALOG_TEXT_CHARS, buffer)
        if buffer.value.strip():
            texts.append(buffer.value.strip())
        return texts

    def _read_form(self, hwnd) -> tuple:
        """Return ``(body, buttons)`` for a VB6 form."""
        body_parts: List[str] = []
        buttons: List[tuple] = []
        children: List[tuple] = []

        def _child_cb(child, _):
            try:
                children.append((child, win32gui.GetClassName(child)))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
        except Exception:
            pass
        for child, child_class in children:
            normalized_class = child_class.casefold()
            try:
                if normalized_class in _VB6_BUTTON_CLASSES or normalized_class == "button":
                    text = win32gui.GetWindowText(child)
                    if text:
                        buttons.append((child, text))
                elif normalized_class in _TEXT_CONTROL_CLASSES:
                    body_parts.extend(self._control_text(child, child_class))
            except Exception:
                continue
        return " | ".join(body_parts)[:_MAX_DIALOG_TEXT_CHARS], buttons

    def _engine_child_running(self, form_pid: int) -> bool:
        """True while the run has a live HEC-RAS engine besides the form's owner."""
        with self._lock:
            known = dict(self._descendants)
        for pid, (created, _) in known.items():
            if pid == form_pid:
                continue
            try:
                process = psutil.Process(pid)
                name = process.name().casefold()
                if (
                    name.startswith("ras")
                    and name not in _NON_ENGINE_PROCESS_NAMES
                    and _same_process_start(process.create_time(), created)
                ):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def _inspect_vb6_form(self, hwnd: int, pid: int, window_class: str) -> tuple:
        """Record and dismiss a blocking HEC-RAS VB6 error form.

        Returns the form's ``(hwnd, pid, title)`` key. Only a recorded form is
        marked as seen. Any other form is read again at the next scan, because
        a form can be visible before its controls and text exist.
        """
        key = (hwnd, pid, "")
        try:
            title = win32gui.GetWindowText(hwnd)
            key = (hwnd, pid, title)
            if key in self._seen_forms:
                return key
            # Check buttons first so progress and interactive forms (Pause,
            # Cancel, ...) are never read in depth or clicked.
            labels = {
                _normalized_button_label(label)
                for _, label in self._read_form_buttons(hwnd)
            }
            if labels & _VB6_NON_ERROR_BUTTONS:
                return key
            if (
                not labels.intersection(_VB6_DISMISS_LABELS)
                and _classify_ras_dialog(window_class, title, "", labels) is None
            ):
                return key
            body, buttons = self._read_form(hwnd)
            classification = _classify_ras_dialog(
                window_class, title, body, [label for _, label in buttons]
            )
            if classification is None:
                return key
            if classification == "blocking_error" and self._engine_child_running(pid):
                # Only its title identifies this form. While a HEC-RAS engine
                # still computes, the run is not blocked: look again later.
                return key
            button_hwnd = None
            button_text = "none"
            for wanted in _VB6_DISMISS_LABELS:
                for candidate_hwnd, candidate_text in buttons:
                    if _normalized_button_label(candidate_text) == wanted:
                        button_hwnd, button_text = candidate_hwnd, candidate_text
                        break
                if button_hwnd:
                    break
            if not body or not button_hwnd:
                # Still drawing: give the text and Close button a few scans,
                # then record what is there so the run still fails.
                scans = self._pending_forms.get(key, 0) + 1
                self._pending_forms[key] = scans
                if scans < _VB6_FORM_READY_SCANS:
                    return key
            pname = self._process_name(pid)
            logger.error(
                "DialogWatchdog: HEC-RAS blocking error dialog — process=%s "
                "PID=%d title=%r body=%r",
                pname, pid, title, body,
            )
            record = DismissedDialog(
                pid,
                pname,
                title,
                body,
                button_text,
                window_class=window_class,
                classification=classification,
            )
            # Record before clicking: Ras.exe can exit as soon as the form
            # closes, and the launcher wait then looks for this record.
            with self._lock:
                self._dismissed.append(record)
            self._seen_forms.add(key)
            if button_hwnd and self._owned_identity_current(pid):
                try:
                    self._send_message_timeout(button_hwnd, _BM_CLICK, 0, 0)
                except Exception as exc:
                    logger.debug("DialogWatchdog: could not click %r: %s", button_text, exc)
                    record.button = f"{button_text} (click failed)"
        except Exception as exc:
            logger.debug("DialogWatchdog: failed to inspect form hwnd %s: %s", hwnd, exc)
        return key

    def _read_form_buttons(self, hwnd) -> List[tuple]:
        buttons: List[tuple] = []

        def _child_cb(child, _):
            try:
                child_class = win32gui.GetClassName(child).casefold()
                if child_class in _VB6_BUTTON_CLASSES or child_class == "button":
                    text = win32gui.GetWindowText(child)
                    if text:
                        buttons.append((child, text))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
        except Exception:
            pass
        return buttons

    def _read_body(self, hwnd) -> str:
        texts: List[str] = []

        def _child_cb(child, _):
            try:
                if win32gui.GetClassName(child) == "Static":
                    t = win32gui.GetWindowText(child)
                    if t and t.strip():
                        texts.append(t.strip())
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
        except Exception:
            pass
        return " | ".join(texts) if texts else ""

    def _find_button(self, hwnd, preferred_labels=None):
        buttons: List[tuple] = []

        def _child_cb(child, _):
            try:
                if win32gui.GetClassName(child) == "Button":
                    text = win32gui.GetWindowText(child)
                    if text:
                        buttons.append((child, text))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
        except Exception:
            pass

        labels = preferred_labels or _DISMISS_LABELS
        for target in labels:
            normalized = target.replace("&", "").strip().lower()
            for btn_hwnd, btn_text in buttons:
                if btn_text.replace("&", "").strip().lower() == normalized:
                    return btn_hwnd, btn_text

        if buttons:
            return buttons[0]
        return None, None

    def _process_name(self, pid: int) -> str:
        if _PSUTIL:
            try:
                return psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return f"PID:{pid}"

    @staticmethod
    def _dialog_closed(hwnd: int, timeout: float = 2.0) -> bool:
        """Whether the dialog window is gone or hidden within ``timeout``."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                    return True
            except Exception:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _dismiss(self, hwnd: int, pid: int) -> None:
        try:
            title = win32gui.GetWindowText(hwnd)
            body = self._read_body(hwnd)
            matched = (
                self._allowed_dialog is not None
                and (title, body) == self._allowed_dialog
            )
            if (
                self._allowed_dialog is not None
                and not matched
                and not self._dismiss_others
            ):
                # Leave it untouched, but let later scans inspect this handle
                # again: Windows can reuse it for the expected dialog.
                self._seen_hwnds.discard(hwnd)
                return
            pname = self._process_name(pid)
            btn_hwnd = btn_text = None
            acknowledged = False
            if matched:
                # The exact dialog is answered only with OK, before any
                # generic policy can choose another of its buttons.
                ok_hwnd, ok_text = self._find_button(hwnd, preferred_labels=("OK",))
                if ok_hwnd and _is_ok_label(ok_text):
                    btn_hwnd, btn_text, acknowledged = ok_hwnd, ok_text, True
            if not acknowledged:
                if self._allowed_dialog is not None and not self._dismiss_others:
                    self._seen_hwnds.discard(hwnd)
                    return
                dialog_text = f"{title}\n{body}".casefold()
                preferred_labels = (
                    _DECLINE_LABELS
                    if any(
                        pattern in dialog_text
                        for pattern in _OPTIONAL_INSTALL_PATTERNS
                    )
                    else None
                )
                btn_hwnd, btn_text = self._find_button(
                    hwnd,
                    preferred_labels=preferred_labels,
                )

            if btn_hwnd:
                logger.info(
                    "DialogWatchdog: auto-dismissing dialog — "
                    "process=%s PID=%d title=%r body=%r → clicking [%s]",
                    pname, pid, title, body, btn_text,
                )
                # BM_CLICK = 0x00F5
                win32gui.SendMessage(btn_hwnd, 0x00F5, 0, 0)
                if acknowledged and not self._dialog_closed(hwnd):
                    # BM_CLICK reports no result: record the acknowledgement
                    # only once the dialog is gone, and retry it otherwise.
                    logger.warning(
                        "DialogWatchdog: acknowledged dialog is still open; "
                        "retrying - PID=%d title=%r",
                        pid, title,
                    )
                    self._seen_hwnds.discard(hwnd)
                    return
                record = DismissedDialog(
                    pid, pname, title, body, btn_text, acknowledged=acknowledged
                )
            else:
                logger.warning(
                    "DialogWatchdog: closing dialog (no button found) — "
                    "process=%s PID=%d title=%r body=%r → sending WM_CLOSE",
                    pname, pid, title, body,
                )
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                record = DismissedDialog(pid, pname, title, body, "WM_CLOSE")

            with self._lock:
                self._dismissed.append(record)
            self._seen_hwnds.discard(hwnd)

        except Exception as exc:
            logger.debug("DialogWatchdog: failed to dismiss hwnd %s: %s", hwnd, exc)
            self._seen_hwnds.discard(hwnd)


def _warn_win32_unavailable() -> None:
    global _WIN32_UNAVAILABLE_WARNED

    if not _WIN32_UNAVAILABLE_WARNED:
        logger.warning(
            "DialogWatchdog requires pywin32 (win32gui); dialogs will NOT "
            "be auto-dismissed. Install pywin32 on Windows "
            '(pip install "ras-commander[compute]") or pass '
            "dialog_watchdog=False to disable this watchdog."
        )
        _WIN32_UNAVAILABLE_WARNED = True
    else:
        logger.debug("DialogWatchdog unavailable because pywin32 is not installed")


class _DialogWatchdogRequiredError(RuntimeError):
    """An opted-in launch requires a running dialog watchdog."""


def _start_launch_dialog_watchdog(
    *,
    enabled: bool,
    required: bool,
    operation: str,
    plan_number: str,
    status: Optional[dict] = None,
    **options,
) -> Optional[DialogWatchdog]:
    """Start an owned watchdog and apply the policy before launching HEC-RAS.

    ``status``, when given, receives ``requested``, ``active`` and ``reason``
    (why no watchdog runs) for the caller's result.
    """
    from .RasCmdr import RasCmdr

    if status is None:
        status = {}
    status.update(requested=bool(enabled), active=False, reason=None)

    session_zero = RasCmdr._current_windows_session_id() == 0
    startup_error = None
    if not enabled:
        reason = "dialog_watchdog=False was passed"
    elif not _WIN32:
        reason = "pywin32 (win32gui) could not be imported"
    else:
        watchdog = None
        try:
            watchdog = DialogWatchdog(owned_only=True, **options)
            watchdog.start()
            if watchdog._is_running():
                status["active"] = True
                return watchdog
        except Exception as exc:
            startup_error = exc
        if watchdog is not None:
            watchdog.stop()
        reason = "the dialog watchdog failed to start"
        if startup_error is not None:
            reason += f" ({startup_error})"
    status["reason"] = reason

    session = " in Windows session 0" if session_zero else ""
    issue = (
        f"HEC-RAS {operation} for plan {plan_number}{session} has no active dialog watchdog "
        f"because {reason}."
    )
    fix = (
        "Install pywin32 in this Python environment, upgrade ras-commander, "
        "and keep dialog_watchdog=True."
    )
    if required:
        raise _DialogWatchdogRequiredError(
            f"{issue} Launch refused because require_dialog_watchdog=True. {fix}"
        ) from startup_error
    if session_zero:
        logger.warning(
            "%s A hidden modal dialog can block the run, with no way to dismiss it "
            "from an interactive desktop. %s Or run in an interactive Windows session.",
            issue, fix,
        )
    elif enabled:
        # Warn for every launch: each one can hang on its own.
        logger.warning(
            "%s HEC-RAS error dialogs cannot be detected, so a blocked run waits "
            "until its time limit, or indefinitely without one. %s",
            issue, fix,
        )
    return None
