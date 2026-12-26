"""Windows process-creation supervision for one owned preprocessing launch."""

import ctypes
import ntpath
import subprocess
import threading
import time
from concurrent.futures import Future
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone

from ._native_stall import blocked_signal_source


_DEBUG_PROCESS = 0x00000001
_EXCEPTION_DEBUG_EVENT = 1
_CREATE_PROCESS_DEBUG_EVENT = 3
_EXIT_PROCESS_DEBUG_EVENT = 5
_LOAD_DLL_DEBUG_EVENT = 6
_DBG_CONTINUE = 0x00010002
_DBG_EXCEPTION_NOT_HANDLED = 0x80010001
_STARTUP_BREAKPOINT_CODES = {0x80000003, 0x4000001F}  # Native and WOW64
_ERROR_SEM_TIMEOUT = 121
_PROCESS_SET_QUOTA_AND_TERMINATE = 0x0101
_JOB_BASIC_ACCOUNTING_INFORMATION = 1


class _ExceptionRecord(ctypes.Structure):
    _fields_ = [
        ("code", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("next_record", ctypes.c_void_p),
        ("address", ctypes.c_void_p),
        ("parameter_count", wintypes.DWORD),
        ("parameters", ctypes.c_size_t * 15),
    ]


class _ExceptionInfo(ctypes.Structure):
    _fields_ = [("record", _ExceptionRecord), ("first_chance", wintypes.DWORD)]


class _CreateProcessInfo(ctypes.Structure):
    # Only the first two fields are used. The exception member sets the union size.
    _fields_ = [("image_file", wintypes.HANDLE), ("process", wintypes.HANDLE)]


class _DebugInfo(ctypes.Union):
    _fields_ = [
        ("exception", _ExceptionInfo),
        ("create_process", _CreateProcessInfo),
        ("dll_file", wintypes.HANDLE),  # LOAD_DLL_DEBUG_INFO.hFile
        ("exit_code", wintypes.DWORD),  # EXIT_PROCESS_DEBUG_INFO.dwExitCode
    ]


class _DebugEvent(ctypes.Structure):
    _fields_ = [
        ("code", wintypes.DWORD),
        ("pid", wintypes.DWORD),
        ("tid", wintypes.DWORD),
        ("info", _DebugInfo),
    ]


class _JobAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", ctypes.c_int64),
        ("total_kernel_time", ctypes.c_int64),
        ("period_user_time", ctypes.c_int64),
        ("period_kernel_time", ctypes.c_int64),
        ("page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


class _WindowsDebug:
    def __init__(self):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        dword, handle, bool_ = wintypes.DWORD, wintypes.HANDLE, wintypes.BOOL

        def bind(name, result, *args):
            function = getattr(kernel32, name)
            function.restype = result
            function.argtypes = args
            return function

        self.wait = bind("WaitForDebugEvent", bool_, ctypes.POINTER(_DebugEvent), dword)
        self.continue_event = bind("ContinueDebugEvent", bool_, dword, dword, dword)
        self.get_image = bind(
            "QueryFullProcessImageNameW", bool_, handle, dword, wintypes.LPWSTR,
            ctypes.POINTER(dword),
        )
        self.close = bind("CloseHandle", bool_, handle)
        self.create_job = bind("CreateJobObjectW", handle, ctypes.c_void_p, wintypes.LPCWSTR)
        self.open_process = bind("OpenProcess", handle, dword, bool_, dword)
        self.assign_job = bind("AssignProcessToJobObject", bool_, handle, handle)
        self.terminate_job = bind("TerminateJobObject", bool_, handle, wintypes.UINT)
        self.query_job = bind(
            "QueryInformationJobObject", bool_, handle, ctypes.c_int, ctypes.c_void_p,
            dword, ctypes.POINTER(dword),
        )

    def image_name(self, process):
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if not self.get_image(process, 0, path, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ntpath.basename(path.value).casefold()

    def active_processes(self, job):
        accounting = _JobAccounting()
        if not self.query_job(
            job, _JOB_BASIC_ACCOUNTING_INFORMATION, ctypes.byref(accounting),
            ctypes.sizeof(accounting), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return accounting.active_processes

    def wait_job_empty(self, job):
        deadline = time.monotonic() + 5.0
        while self.active_processes(job):
            if time.monotonic() >= deadline:
                raise OSError("The owned Windows preprocessing job did not exit")
            time.sleep(0.05)


@dataclass
class _SolverCreationOutcome:
    signal_source: str
    error: str = ""
    solver_pid: int | None = None
    solver_created_at: str | None = None
    artifact_sha256: dict[str, str] | None = None
    timed_out: bool = False


class _SolverCreationRun:
    def __init__(self):
        self.shutdown_confirmed = True

    def run(self, command, executable, cwd, deadline, on_launch, capture):
        """Run the debug pump and supervise dialogs on separate threads."""
        api = _WindowsDebug()
        job = api.create_job(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        launch = Future()
        outcome = Future()
        ready = threading.Event()
        cancel = threading.Event()
        finished = threading.Event()
        probe_lock = threading.Lock()
        process = None

        def debug_worker():
            nonlocal process
            assigned = False

            def prepare():
                nonlocal assigned
                # The initial creation event still holds the root before it
                # can spawn any children. Its new job allows no breakaway.
                handle = api.open_process(_PROCESS_SET_QUOTA_AND_TERMINATE, False, process.pid)
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if not api.assign_job(job, handle):
                        raise ctypes.WinError(ctypes.get_last_error())
                    assigned = True
                finally:
                    api.close(handle)
                launch.set_result(process)
                ready.wait()

            try:
                try:
                    process = subprocess.Popen(
                        command, executable=executable, cwd=cwd, shell=False,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=_DEBUG_PROCESS,
                    )
                    self.shutdown_confirmed = False
                    result = self._pump(api, job, process, deadline, prepare, capture, cancel)
                finally:
                    # At the solver event the loop returns without continuing
                    # it. Terminate the job before the debugger thread exits.
                    # Windows also kills attached processes on debugger-thread exit.
                    # Let an in-progress owned TCU action finish its receipt.
                    with probe_lock:
                        if assigned and not api.terminate_job(job, 1):
                            raise ctypes.WinError(ctypes.get_last_error())
                if not launch.done():
                    launch.set_result(None)
                outcome.set_result(result)
            except BaseException as exc:
                if not launch.done():
                    launch.set_exception(exc)
                outcome.set_exception(exc)
            finally:
                finished.set()

        worker = threading.Thread(target=debug_worker, name="ras-solver-creation")
        try:
            worker.start()
            launched_process = launch.result()
            if launched_process is not None:
                probe = on_launch(launched_process)
                ready.set()
                while not finished.is_set():
                    with probe_lock:
                        reason = probe()
                    if reason:
                        return _SolverCreationOutcome(blocked_signal_source(reason), reason)
                    finished.wait(0.5)
            return outcome.result()
        finally:
            cancel.set()
            ready.set()
            try:
                if worker.ident is not None:
                    worker.join()
                api.wait_job_empty(job)
                if process is not None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise OSError("The owned Windows preprocessing launcher did not exit") from exc
                self.shutdown_confirmed = True
            finally:
                api.close(job)

    @staticmethod
    def _pump(api, job, process, deadline, prepare, capture, cancel):
        initial_threads = {}
        startup_breakpoints = {}
        root_exit_code = None
        event = _DebugEvent()
        while not cancel.is_set() and time.monotonic() < deadline:
            # A descendant may still be starting after the root exits.
            if root_exit_code is not None and not initial_threads and not api.active_processes(job):
                return _SolverCreationOutcome(
                    "no_solver_child",
                    f"HEC-RAS exited (code {root_exit_code}) without creating RasUnsteady.exe",
                )
            if not api.wait(ctypes.byref(event), 100):
                error = ctypes.get_last_error()
                if error == _ERROR_SEM_TIMEOUT:
                    continue
                raise ctypes.WinError(error)
            status = _DBG_CONTINUE
            if event.code == _CREATE_PROCESS_DEBUG_EVENT:
                created_at = datetime.now(timezone.utc).isoformat()
                info = event.info.create_process
                try:
                    if event.pid == process.pid:
                        prepare()
                    elif api.image_name(info.process) == "rasunsteady.exe":
                        if cancel.is_set():
                            break
                        try:
                            hashes = capture(deadline, cancel.is_set)
                        except (OSError, ValueError) as exc:
                            return _SolverCreationOutcome(
                                "solver_create_debug_event", str(exc), event.pid, created_at,
                                timed_out=isinstance(exc, TimeoutError),
                            )
                        return _SolverCreationOutcome(
                            "solver_create_debug_event", solver_pid=event.pid,
                            solver_created_at=created_at, artifact_sha256=hashes,
                        )
                finally:
                    if info.image_file:
                        api.close(info.image_file)
                initial_threads[event.pid] = event.tid
                startup_breakpoints[event.pid] = {}
            elif event.code == _LOAD_DLL_DEBUG_EVENT and event.info.dll_file:
                api.close(event.info.dll_file)
            elif event.code == _EXCEPTION_DEBUG_EVENT:
                status = _DBG_EXCEPTION_NOT_HANDLED
                info = event.info.exception
                code = info.record.code
                if event.tid == initial_threads.get(event.pid) and code in _STARTUP_BREAKPOINT_CODES:
                    seen = startup_breakpoints[event.pid]
                    if info.first_chance and code not in seen:
                        seen[code] = info.record.address
                    elif (
                        not info.first_chance and seen.get(code) is not None
                        and seen[code] == info.record.address
                    ):
                        # Windows generates a loader breakpoint before the
                        # application starts. Pass first chance through and
                        # acknowledge only that startup notification if it
                        # comes back on second chance.
                        status = _DBG_CONTINUE
                        seen[code] = None
            if not api.continue_event(event.pid, event.tid, status):
                raise ctypes.WinError(ctypes.get_last_error())
            if event.code == _EXIT_PROCESS_DEBUG_EVENT:
                initial_threads.pop(event.pid, None)
                startup_breakpoints.pop(event.pid, None)
                if event.pid == process.pid:
                    root_exit_code = event.info.exit_code
        return _SolverCreationOutcome(
            "timeout", "Preprocessing stopped before a RasUnsteady.exe creation event",
            timed_out=True,
        )
