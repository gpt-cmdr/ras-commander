"""Preflight for the HEC-RAS 7 legacy bridge-conversion modal.

A plan containing ``UNET Convert EG Bridges= 1`` asks HEC-RAS to convert
energy-method bridges to lidded cross sections at runtime. HEC-RAS 7.x
discontinued that option and shows a modal notice before it reruns the
geometry preprocessor. In a non-interactive Windows session (session 0, as
used by services, OpenSSH and scheduled tasks without a logon, or any process
whose window station is not visible) nobody can answer the modal, so Ras.exe
waits on it indefinitely. Native waits have no default time limit, so the
launch must be refused before Ras.exe starts.

The plan flag is never edited here: clearing it changes the model
configuration, which is the modeler's decision.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional, Tuple, Union

from .LoggingConfig import get_logger

logger = get_logger(__name__)

LEGACY_BRIDGE_CONVERSION_KEY = "UNET Convert EG Bridges"
LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE = "LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE"

_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)")


def plan_requests_legacy_bridge_conversion(plan_file: Union[str, Path]) -> bool:
    """Return whether the plan sets ``UNET Convert EG Bridges`` to a nonzero value."""
    try:
        text = Path(plan_file).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.debug("Could not read plan %s for bridge preflight: %s", plan_file, exc)
        return False
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key.strip() != LEGACY_BRIDGE_CONVERSION_KEY:
            continue
        try:
            return int(value.strip() or "0") != 0
        except ValueError:
            # An unparseable value cannot be proved off; treat it as set.
            return bool(value.strip())
    return False


def _ras_major_version(
    ras_exe: Optional[Union[str, Path]], ras_version: Optional[str]
) -> Optional[int]:
    for candidate in (
        Path(str(ras_exe)).parent.name if ras_exe else None,
        str(ras_version) if ras_version else None,
    ):
        if candidate:
            match = _VERSION_PATTERN.search(candidate)
            if match:
                return int(match.group(1))
    return None


def _current_session_id() -> Optional[int]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    session_id = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(
        kernel32.GetCurrentProcessId(), ctypes.byref(session_id)
    ):
        return None
    return int(session_id.value)


def _window_station_visible() -> Optional[bool]:
    """Whether this process's window station is interactive (``WSF_VISIBLE``)."""
    import ctypes
    from ctypes import wintypes

    class _UserObjectFlags(ctypes.Structure):
        _fields_ = [
            ("fInherit", wintypes.BOOL),
            ("fReserved", wintypes.BOOL),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetProcessWindowStation.restype = wintypes.HANDLE
    station = user32.GetProcessWindowStation()
    if not station:
        return None
    flags = _UserObjectFlags()
    needed = wintypes.DWORD()
    uoi_flags = 1
    if not user32.GetUserObjectInformationW(
        station, uoi_flags, ctypes.byref(flags), ctypes.sizeof(flags), ctypes.byref(needed)
    ):
        return None
    wsf_visible = 0x0001
    return bool(flags.dwFlags & wsf_visible)


def noninteractive_session_reason() -> Optional[str]:
    """Describe why this Windows process cannot answer a modal, or ``None``.

    ``None`` is returned when the session is interactive, when the host is not
    Windows, or when the session cannot be determined (no evidence to refuse).
    """
    if os.name != "nt":
        return None
    try:
        session_id = _current_session_id()
    except Exception as exc:  # pragma: no cover - platform-specific
        logger.debug("Could not read the Windows session ID: %s", exc)
        session_id = None
    if session_id == 0:
        return "the process runs in Windows session 0 (a service, SSH, or scheduled task)"
    try:
        visible = _window_station_visible()
    except Exception as exc:  # pragma: no cover - platform-specific
        logger.debug("Could not read the window-station flags: %s", exc)
        visible = None
    if visible is False:
        return "the process's window station has no interactive desktop"
    return None


def legacy_bridge_conversion_blocker(
    plan_file: Union[str, Path],
    *,
    ras_exe: Optional[Union[str, Path]] = None,
    ras_version: Optional[str] = None,
    acknowledge_bridge_reprocess: bool = False,
) -> Optional[str]:
    """Return an error when the launch would block on the bridge-conversion modal.

    Applies to HEC-RAS 7 and later, and to an unresolved version. Returns
    ``None`` when the launch may proceed. ``acknowledge_bridge_reprocess`` never
    lifts the refusal, because a watchdog has not been shown to answer the modal
    in a non-interactive session; the error then says so.
    """
    major = _ras_major_version(ras_exe, ras_version)
    if major is not None and major < 7:
        return None
    if not plan_requests_legacy_bridge_conversion(plan_file):
        return None
    reason = noninteractive_session_reason()
    if reason is None:
        return None
    return (
        f"{LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE}: plan {Path(plan_file).name} sets "
        f"'{LEGACY_BRIDGE_CONVERSION_KEY}= 1'. HEC-RAS 7 discontinued runtime "
        "conversion of energy-method bridges to lidded cross sections and shows a "
        "modal notice before rerunning the geometry preprocessor. That notice cannot "
        f"be answered here because {reason}, so Ras.exe would wait on it "
        "indefinitely. Run from an interactive desktop session, or deliberately "
        f"set '{LEGACY_BRIDGE_CONVERSION_KEY}= 0' in a copy of the plan after "
        "reviewing the bridge modeling (this changes the model configuration). "
        "The plan was not modified."
        + (
            " acknowledge_bridge_reprocess=True does not override this refusal."
            if acknowledge_bridge_reprocess else ""
        )
    )


def blocking_dialog_message(dialogs: Tuple[Tuple[int, str, str], ...]) -> str:
    """Format owned modal dialogs that could not be dismissed."""
    details = "; ".join(
        f"PID {pid} title={title!r} body={body!r}" for pid, title, body in dialogs
    )
    return (
        "OWNED_MODAL_DIALOG_BLOCKING: a HEC-RAS dialog from this launch stayed "
        f"open after repeated dismissal attempts: {details}"
    )
