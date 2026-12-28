"""Detect a native HEC-RAS launch that is alive but has stopped working.

Waits on native HEC-RAS have no default time limit because valid runs take
hours. This check is not a time limit. It reports a stall only when, for one
unbroken observation window, all of the following hold:

* the same launch-owned processes, at least one HEC-RAS engine among them,
  are alive;
* together they use almost no CPU time and transfer almost no data;
* no file below the project folder is created, changed or removed;
* none of them shows a window.

Any contrary evidence restarts the window. So does any signal that cannot be
read, and any pause in the observation itself, such as a suspended computer.
Wine does not report CPU time and I/O of other processes reliably, so the
check is inactive there.
"""

from __future__ import annotations

import ctypes
import os
import struct
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from ._process_inspection import _RAS_PROCESS_NAMES
from .LoggingConfig import get_logger

logger = get_logger(__name__)

STALL_ERROR = "NATIVE_PROCESS_STALLED"
STALL_SIGNAL = "native_process_stalled"

# Network timeouts and reconnects last seconds to minutes, and an engine that
# computes or reads slowly still shows CPU time or I/O. Thirty minutes without
# either leaves a wide margin, and is half the 60 minutes of the reported stall.
DEFAULT_STALL_WINDOW = 1800.0

# Idle GUI processes still wake for timers. The reported stall used about 2.4
# CPU-seconds in 62 minutes, start-up included: 0.07% of one core.
_IDLE_CPU_FRACTION = 0.001
_IDLE_CPU_FLOOR_SECONDS = 0.05
_IDLE_IO_BYTES = 1024 * 1024
_MAX_SAMPLE_INTERVAL = 60.0

_ProcessKey = Tuple[int, float]


class _SignalUnavailable(Exception):
    """A signal could not be read, so it is evidence of nothing."""


@dataclass(frozen=True)
class _Activity:
    name: str
    cpu_seconds: float
    io_bytes: int


_Processes = Dict[_ProcessKey, _Activity]
_Files = Dict[str, Tuple[int, int]]


def blocked_signal_source(reason: str) -> str:
    """Return the result ``signal_source`` for a blocking-condition reason."""
    return STALL_SIGNAL if reason.startswith(STALL_ERROR) else "blocked_legal_dialog"


def start_stall_check(
    window: Optional[float],
    *,
    root_pid: int,
    started_at: float,
    project_folder: Path,
    executable: Path,
    exact_roots: Callable[[], Optional[Iterable[object]]],
) -> Callable[[], Optional[str]]:
    """Return a cheap probe that reports a stall of one launch, or ``None``.

    Args:
        window: Seconds without activity that count as a stall. ``None``
            disables the check.
        root_pid: Process started by the caller; its descendants are owned.
        started_at: ``time.time()`` just before the launch.
        project_folder: Folder whose files show progress.
        executable: Launched HEC-RAS program.
        exact_roots: Returns detached processes proven to belong to the launch,
            or ``None`` when the process list could not be read.
    """
    if window is None or os.name != "nt" or _running_under_wine():
        return lambda: None
    engines = _RAS_PROCESS_NAMES | {Path(executable).name.casefold()}
    return _StallCheck(
        window,
        lambda: _read_owned_processes(root_pid, started_at, engines, exact_roots),
        _windows_shown_by,
        lambda: _read_files(Path(project_folder)),
    ).check


class _StallCheck:
    """Compare samples of one launch until a whole window shows no activity."""

    def __init__(
        self,
        window: float,
        read_processes: Callable[[], _Processes],
        read_windows: Callable[[Iterable[int]], int],
        read_files: Callable[[], _Files],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._window = float(window)
        self._read_processes = read_processes
        self._read_windows = read_windows
        self._read_files = read_files
        self._clock = clock
        self._interval = min(_MAX_SAMPLE_INTERVAL, self._window / 10)
        # A longer pause means that this process was not observing either.
        self._longest_gap = max(5 * self._interval, 10.0)
        self._idle_cpu = max(_IDLE_CPU_FLOOR_SECONDS, _IDLE_CPU_FRACTION * self._window)
        self._previous: Optional[_Processes] = None
        self._baseline: Optional[Tuple[float, _Processes, _Files]] = None
        self._sampled_at = clock()

    def check(self) -> Optional[str]:
        """Sample when due; return a diagnostic once the launch has stalled."""
        import psutil

        now = self._clock()
        elapsed = now - self._sampled_at
        if elapsed < self._interval:
            return None
        if elapsed > self._longest_gap:
            self._previous = self._baseline = None
        try:
            return self._sample(now)
        except (_SignalUnavailable, psutil.Error, OSError) as exc:
            logger.debug("Stall check restarted; a signal could not be read: %s", exc)
            self._previous = self._baseline = None
            return None
        finally:
            self._sampled_at = self._clock()

    def _sample(self, now: float) -> Optional[str]:
        processes = self._read_processes()
        previous, self._previous = self._previous, processes
        # A working launch stops here, before the project files are listed.
        if (
            previous is None
            or not self._idle_between(previous, processes)
            or self._read_windows([pid for pid, _created in processes])
        ):
            self._baseline = None
            return None
        files = self._read_files()
        read_at = self._clock()
        if read_at - now > self._longest_gap:
            raise _SignalUnavailable("one sample took too long")
        if self._baseline is not None:
            since, first_processes, first_files = self._baseline
            if files == first_files and self._idle_between(first_processes, processes):
                if now - since < self._window:
                    return None
                return _describe_stall(now - since, first_processes, processes, files)
        self._baseline = (read_at, processes, files)
        return None

    def _idle_between(self, before: _Processes, after: _Processes) -> bool:
        if before.keys() != after.keys():
            return False
        cpu = sum(after[key].cpu_seconds - before[key].cpu_seconds for key in after)
        transferred = sum(after[key].io_bytes - before[key].io_bytes for key in after)
        return cpu <= self._idle_cpu and transferred <= _IDLE_IO_BYTES


def _read_owned_processes(
    root_pid: int,
    started_at: float,
    engines: Iterable[str],
    exact_roots: Callable[[], Optional[Iterable[object]]],
) -> _Processes:
    """Read the activity of every process that belongs to one launch."""
    import psutil

    detached = exact_roots()
    if detached is None:
        raise _SignalUnavailable("the process list could not be read")
    roots = list(detached)
    try:
        roots.append(psutil.Process(root_pid))
    except psutil.NoSuchProcess:
        pass  # Detached HEC-RAS processes can outlive the launcher.

    owned = {}
    for root in roots:
        for process in (root, *root.children(recursive=True)):
            owned[(int(process.pid), float(process.create_time()))] = process

    activity: _Processes = {}
    for key, process in owned.items():
        if process.status() == psutil.STATUS_STOPPED:
            raise _SignalUnavailable(f"PID {key[0]} is suspended")
        times, counters = process.cpu_times(), process.io_counters()
        activity[key] = _Activity(
            process.name(),
            float(times.user + times.system),
            int(counters.read_bytes + counters.write_bytes),
        )
    if not any(item.name.casefold() in engines for item in activity.values()):
        raise _SignalUnavailable("no launch-owned HEC-RAS engine is running")
    _refuse_unattributed_engine({pid for pid, _created in activity}, started_at)
    return activity


def _refuse_unattributed_engine(owned: Iterable[int], started_at: float) -> None:
    """Raise when an orphaned engine might be the working part of this launch.

    HEC-RAS can detach an engine that then loses its parent. If its command
    does not name this plan, its owner is unknown, and so is its activity.
    """
    import psutil

    names = {
        item.info["pid"]: item.info["name"] or ""
        for item in psutil.process_iter(["pid", "name"])
    }
    for pid, name in names.items():
        if pid in owned or name.casefold() not in _RAS_PROCESS_NAMES:
            continue
        try:
            process = psutil.Process(pid)
            if process.create_time() >= started_at - 2.0 and process.parent() is None:
                raise _SignalUnavailable(f"{name} (PID {pid}) has no known owner")
        except psutil.NoSuchProcess:
            continue


def _read_files(folder: Path) -> _Files:
    """Return size and modification time of every file below ``folder``.

    Each file is queried by path. Windows folder listings can show old values
    for a file while another process still has it open for writing.
    """
    files: _Files = {}
    pending = [str(folder)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                    continue
                state = os.stat(entry.path)
                files[os.path.relpath(entry.path, folder)] = (
                    state.st_size, state.st_mtime_ns,
                )
    return files


def _running_under_wine() -> bool:
    return hasattr(ctypes.WinDLL("ntdll"), "wine_get_version")


def _windows_shown_by(pids: Iterable[int]) -> int:
    """Count top-level windows shown by ``pids``, titled or not.

    In a non-interactive session the desktop window is itself invisible, so
    ``IsWindowVisible`` is False for every window. There, a window's own
    ``WS_VISIBLE`` style decides, as in the dialog watchdog. Windows without
    an area, such as the hidden owner of a VB6 application, do not count. Nor
    do consoles: Windows gives the launcher one when Python itself has none.
    """
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.GetDesktopWindow.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
    ]
    owned = {int(pid) for pid in pids}
    desktop_visible = bool(user32.IsWindowVisible(user32.GetDesktopWindow()))
    shown = 0

    @callback_type
    def visit(hwnd, _lparam):
        nonlocal shown
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in owned:
            return True
        class_name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, class_name, 64)
        if class_name.value in ("ConsoleWindowClass", "PseudoConsoleWindow"):
            return True
        style_visible = user32.GetWindowLongW(hwnd, -16) & 0x10000000
        if user32.IsWindowVisible(hwnd) or (style_visible and not desktop_visible):
            rect = wintypes.RECT()
            has_rect = user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if not has_rect or (rect.right > rect.left and rect.bottom > rect.top):
                shown += 1
        return True

    ctypes.set_last_error(0)
    if not user32.EnumWindows(visit, 0) and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return shown


def _describe_stall(
    seconds: float, before: _Processes, after: _Processes, files: _Files
) -> str:
    """Name the evidence for a stall, for an operator who was not watching."""
    try:
        states = _thread_states()
    except Exception as exc:  # Extra detail must never hide the stall itself.
        logger.debug("Could not read thread states: %s", exc)
        states = {}
    processes: List[str] = []
    for (pid, created), activity in sorted(after.items()):
        growth = activity.cpu_seconds - before[(pid, created)].cpu_seconds
        threads = ", ".join(
            f"{count} {state}" for state, count in states.get(pid, Counter()).most_common()
        )
        processes.append(
            f"{activity.name} PID {pid} (session {_session_of(pid)}, "
            f"CPU +{growth:.2f} s of {activity.cpu_seconds:.2f} s total, "
            f"threads: {threads or 'not available'})"
        )
    if files:
        name, (_size, modified) = max(files.items(), key=lambda item: item[1][1])
        when = datetime.fromtimestamp(modified / 1e9).isoformat(sep=" ", timespec="seconds")
        last_write = f"last write {when} to {name}"
    else:
        last_write = "the project folder has no files"
    return (
        f"{STALL_ERROR}: HEC-RAS is running but did no work for {seconds:.0f} seconds. "
        f"Processes started by this call: {'; '.join(processes)}. "
        f"No project file changed ({last_write}), and none of these processes "
        "showed a window. The cause is not known. ras-commander stops only these "
        "processes. To look for a prompt, run the plan from an interactive Windows "
        "session. Set stall_window to wait longer, or to None to turn this check off"
    )


def _session_of(pid: int) -> str:
    from ctypes import wintypes

    session = wintypes.DWORD()
    query = ctypes.WinDLL("kernel32").ProcessIdToSessionId
    query.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    return str(session.value) if query(pid, ctypes.byref(session)) else "unknown"


_THREAD_STATES = (
    "Initialized", "Ready", "Running", "Standby", "Terminated", "Wait", "Transition",
)
# KWAIT_REASON, named as in .NET's ThreadWaitReason; the second block of seven
# repeats the first for waits made by other callers.
_WAIT_REASONS = (
    "Executive", "FreePage", "PageIn", "SystemAllocation", "ExecutionDelay",
    "Suspended", "UserRequest",
) * 2 + (
    "EventPairHigh", "EventPairLow", "LpcReceive", "LpcReply", "VirtualMemory", "PageOut",
)


def _thread_states() -> Dict[int, Counter]:
    """Count thread states, with wait reasons, for each PID."""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return {}
    return dict(_parse_thread_states(_system_process_information()))


def _system_process_information() -> bytes:
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [
        ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
    ]
    query.restype = ctypes.c_ulong
    size = ctypes.c_ulong(1024 * 1024)
    for _attempt in range(8):
        buffer = ctypes.create_string_buffer(size.value)
        status = query(5, buffer, size.value, ctypes.byref(size))
        if status == 0:
            return buffer.raw
        if status != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
            break
        size.value += 256 * 1024
    raise OSError(f"NtQuerySystemInformation failed with status {status:#x}")


def _parse_thread_states(data: bytes) -> Iterator[Tuple[int, Counter]]:
    """Read the 64-bit SYSTEM_PROCESS_INFORMATION records in ``data``."""
    offset = 0
    while True:
        step, thread_count = struct.unpack_from("<II", data, offset)
        pid, = struct.unpack_from("<Q", data, offset + 0x50)
        states: Counter = Counter()
        for index in range(thread_count):
            state, reason = struct.unpack_from(
                "<II", data, offset + 0x100 + index * 0x50 + 0x44
            )
            label = _THREAD_STATES[state] if state < len(_THREAD_STATES) else str(state)
            if label == "Wait":
                known = reason < len(_WAIT_REASONS)
                label += ":" + (_WAIT_REASONS[reason] if known else str(reason))
            states[label] += 1
        yield pid, states
        if not step:
            return
        offset += step
