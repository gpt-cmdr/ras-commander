"""Advisory, crash-safe exclusion for one HEC-RAS geometry.

The experimental Rust geometry-preprocessing route writes tables into a
geometry HDF that every plan referencing that geometry reads. Before writing,
it proves with the exact-plan process inventory that no such plan is running.
An inventory is a snapshot, so a native launch that starts after it could
still read a half-written geometry HDF. This module closes that window with an
operating-system lock on a file beside the geometry text::

    <project folder>/<project name>.ras-commander-g##.lock

- The Rust route holds the exclusion from its inventory check through its
  write-back (``RasCmdr.compute_plan`` holds it until its own launch).
- ``RasCmdr.compute_plan``, ``GeomPreprocessor.run_geometry_preprocessor`` and
  ``RasPreprocess.preprocess_plan`` hold it until the HEC-RAS process they
  launch is visible to that inventory, so a launch either happens before the
  Rust inventory (which then sees it) or waits for the write to finish. Remote
  executors check it before staging.

The exclusion is advisory: programs other than RAS Commander (the HEC-RAS
GUI, for example) do not consult it. It is reentrant within one process and
thread, so a caller that already holds it can launch. The process inventory
covers this host only: the lock orders launches from several hosts on a shared
folder, but a HEC-RAS run that another host has already started is not seen.

Ownership is the operating-system lock, never the existence or the contents of
the file:

- The lock is an exclusive byte-range lock (``LockFile`` on Windows, ``fcntl``
  elsewhere) held by an open handle. The operating system, or the file server
  for a project on a network share, grants it to one owner and drops it when
  the owner's handle closes, also when the owner crashes. There is no stale
  lock to take over, so no caller can remove or steal a live one.
- The file is never deleted. Deleting it would let a waiter lock the removed
  file while another caller locks its replacement. An empty file is left
  behind, and a copied file carries no lock.
- The locked byte lies far past the end of the file, so other programs can
  read and copy the file while it is locked.
- The JSON record in the file only names the owner in messages.

Some file systems do not support byte-range locks. The Rust route then refuses
to write, so a native launch on that file system has nothing to wait for and
proceeds with a warning.
"""

from __future__ import annotations

import errno
import json
import os
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .LoggingConfig import get_logger

logger = get_logger(__name__)

__all__ = [
    "GeometryExclusion",
    "GeometryExclusionHeldError",
    "GeometryExclusionUnavailableError",
    "acquire_launch_gate",
    "check_geometry_not_excluded",
    "geometry_lock_path",
    "is_geometry_lock_file",
]

#: Wait used when a caller passes ``wait=None``. ``None`` sets no time limit:
#: a Rust write can legitimately take long on a large geometry, and the
#: operating system releases the lock of an owner that crashes.
DEFAULT_WAIT_SECONDS: Optional[float] = None
_POLL_SECONDS = 0.2
_WAIT_LOG_SECONDS = 60.0
_LOCK_OFFSET = 1 << 30  # far past the record; msvcrt takes 32-bit offsets
_LOCK_NAME = re.compile(r"\.ras-commander-g\d+\.lock\Z", re.IGNORECASE)
_BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)}
_UNSUPPORTED_ERRNOS = {
    errno.EINVAL, errno.ENOLCK, errno.ENOSYS,
    getattr(errno, "ENOTSUP", errno.ENOSYS), getattr(errno, "EOPNOTSUPP", errno.ENOSYS),
}


class _Hold:
    """This process's claim on one lock path. ``fd`` is ``None`` while the
    claim is being acquired or released."""

    __slots__ = ("thread", "depth", "token", "fd", "record")

    def __init__(self, thread: int, token: str):
        self.thread, self.depth, self.token = thread, 1, token
        self.fd: Optional[int] = None
        self.record: Optional[Dict[str, Any]] = None


# One claim per lock path. A thread opens the file only while it owns the
# claim: POSIX drops every fcntl lock a process has on a file when any of its
# descriptors for that file closes.
_HELD: Dict[str, _Hold] = {}
_HELD_GUARD = threading.Lock()


def _reset_after_fork() -> None:
    global _HELD_GUARD
    _HELD_GUARD = threading.Lock()
    _HELD.clear()  # fcntl locks belong to the parent process


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


class GeometryExclusionHeldError(RuntimeError):
    """Another live owner holds the exclusion of the geometry."""

    def __init__(self, message: str, lock_path: Path, holder: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.lock_path = Path(lock_path)
        self.holder = dict(holder or {})


class GeometryExclusionUnavailableError(RuntimeError):
    """The lock file cannot be opened or locked.

    ``unsupported`` is true when the file system has no byte-range locks.
    """

    def __init__(self, message: str, lock_path: Path, *, unsupported: bool = False):
        super().__init__(message)
        self.lock_path = Path(lock_path)
        self.unsupported = unsupported


def geometry_lock_path(project_folder, project_name: str, geometry_number: str) -> Path:
    """Path of the exclusion lock of geometry ``g##`` in a project folder."""
    from .RasUtils import RasUtils

    number = RasUtils.normalize_ras_number(str(geometry_number).lower().removeprefix("g"))
    return Path(project_folder) / f"{project_name}.ras-commander-g{number}.lock"


def is_geometry_lock_file(name: str) -> bool:
    """Whether ``name`` is a geometry exclusion lock file."""
    return _LOCK_NAME.search(str(name)) is not None


def _key(path: Path) -> str:
    try:
        path = path.parent.resolve() / path.name
    except OSError:
        path = path.absolute()
    return os.path.normcase(str(path))


def _read_holder(path: Path) -> Optional[Dict[str, Any]]:
    """The owner record, or ``None`` when it cannot be read."""
    try:
        holder = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return holder if isinstance(holder, dict) else None


def _describe(holder: Optional[Dict[str, Any]]) -> str:
    if not holder:
        return "an unknown owner"
    return (f"{holder.get('owner') or 'unknown'} ({holder.get('purpose') or 'no purpose given'}; "
            f"PID {holder.get('pid')} on {holder.get('host')}, since {holder.get('acquired_utc')})")


def _set_os_lock(fd: int, lock: bool) -> None:
    """Lock (without waiting) or unlock the exclusion byte of ``fd``."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        operation = fcntl.LOCK_EX | fcntl.LOCK_NB if lock else fcntl.LOCK_UN
        fcntl.lockf(fd, operation, 1, _LOCK_OFFSET, os.SEEK_SET)


def _lock_file(path: Path) -> Optional[int]:
    """Open and lock ``path``; ``None`` when another owner has the lock."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags, 0o666)  # not inheritable: no child keeps the lock
    except OSError as exc:
        raise GeometryExclusionUnavailableError(
            f"the geometry lock file {path} cannot be opened ({exc})", path) from exc
    try:
        _set_os_lock(fd, True)
    except OSError as exc:
        os.close(fd)
        if exc.errno in _BUSY_ERRNOS:
            return None
        raise GeometryExclusionUnavailableError(
            f"the geometry lock file {path} cannot be locked ({exc})", path,
            unsupported=exc.errno in _UNSUPPORTED_ERRNOS) from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_record(fd: int, record: Optional[Dict[str, Any]]) -> None:
    """Replace the owner record; it is informational, so failures are ignored."""
    try:
        os.ftruncate(fd, 0)
        if record is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(record, indent=2).encode("utf-8"))
    except OSError as exc:
        logger.debug("Could not update the geometry lock record: %s", exc)


class GeometryExclusion:
    """Hold the advisory exclusion of one geometry.

    Use as a context manager or call :meth:`acquire` and :meth:`release`.
    ``wait`` is how many seconds :meth:`acquire` waits for a live owner before
    raising :class:`GeometryExclusionHeldError`; ``None`` waits until the
    owner releases it. ``waited_seconds`` is the time spent waiting (0 when
    the first attempt succeeded).
    """

    def __init__(
        self,
        project_folder,
        project_name: str,
        geometry_number: str,
        *,
        owner: str,
        purpose: str = "",
        wait: Optional[float] = None,
    ) -> None:
        self.path = geometry_lock_path(project_folder, project_name, geometry_number)
        self.geometry_number = str(geometry_number).lower().removeprefix("g")
        self.owner = owner
        self.purpose = purpose
        self.wait = DEFAULT_WAIT_SECONDS if wait is None else max(0.0, float(wait))
        self.waited_seconds = 0.0
        self.token: Optional[str] = None
        self._held_key = ""

    @property
    def held(self) -> bool:
        return self.token is not None

    def acquire(self) -> "GeometryExclusion":
        if self.held:
            return self
        key = _key(self.path)
        started = time.monotonic()
        deadline = None if self.wait is None else started + self.wait
        next_log = started
        while True:
            acquired, holder = self._try_acquire(key)
            if acquired:
                logger.debug("Acquired the exclusion of g%s (%s)", self.geometry_number, self.path)
                return self
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise GeometryExclusionHeldError(
                    f"geometry g{self.geometry_number} is held by {_describe(holder)}; "
                    f"{self.owner} did not start. Wait for that owner to finish. The lock "
                    f"({self.path}) is released when its process exits",
                    self.path, holder,
                )
            if now >= next_log:
                logger.warning("%s waits for geometry g%s, held by %s",
                               self.owner, self.geometry_number, _describe(holder))
                next_log = now + _WAIT_LOG_SECONDS
            time.sleep(_POLL_SECONDS if deadline is None else min(_POLL_SECONDS, deadline - now))
            self.waited_seconds = time.monotonic() - started

    def _try_acquire(self, key: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """One attempt: (acquired, record of the owner that has it)."""
        me = threading.get_ident()
        with _HELD_GUARD:
            hold = _HELD.get(key)
            if hold is not None:
                if hold.thread == me and hold.fd is not None:
                    hold.depth += 1
                    self.token, self._held_key = hold.token, key
                    return True, None
                return False, hold.record  # another thread of this process
            hold = _HELD[key] = _Hold(me, uuid.uuid4().hex)
        fd = None
        try:
            fd = _lock_file(self.path)
            if fd is None:
                return False, _read_holder(self.path)
            hold.record = {
                "schema": 1,
                "owner": self.owner,
                "purpose": self.purpose,
                "geometry": f"g{self.geometry_number}",
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "acquired_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _write_record(fd, hold.record)
            hold.fd = fd
            self.token, self._held_key = hold.token, key
            return True, None
        finally:
            if hold.fd is None:
                if fd is not None:
                    os.close(fd)
                with _HELD_GUARD:
                    _HELD.pop(key, None)

    def release(self) -> None:
        if not self.held:
            return
        token, self.token = self.token, None
        with _HELD_GUARD:
            hold = _HELD.get(self._held_key)
            if hold is None or hold.token != token:
                return
            hold.depth -= 1
            if hold.depth > 0:
                return
            fd, hold.fd = hold.fd, None
        try:
            _write_record(fd, None)
            try:
                _set_os_lock(fd, False)
            except OSError as exc:  # closing the handle releases it as well
                logger.debug("Could not unlock %s explicitly: %s", self.path, exc)
        finally:
            try:
                os.close(fd)
            except OSError as exc:
                logger.warning("Could not close the geometry lock %s: %s", self.path, exc)
            finally:
                with _HELD_GUARD:
                    _HELD.pop(self._held_key, None)

    def __enter__(self) -> "GeometryExclusion":
        return self.acquire()

    def __exit__(self, *exc_info) -> None:
        self.release()


def acquire_launch_gate(project_folder, project_name: str, geometry_number: str, *,
                        owner: str, purpose: str,
                        wait: Optional[float] = None) -> Optional[GeometryExclusion]:
    """Hold the exclusion for a native launch.

    Returns ``None``, with a warning, on a file system without byte-range
    locks: the Rust route refuses to write there. Raises
    :class:`GeometryExclusionHeldError` when ``wait`` expires and
    :class:`GeometryExclusionUnavailableError` when the lock file cannot be
    opened, because another owner could then hold it unseen.
    """
    try:
        return GeometryExclusion(project_folder, project_name, geometry_number,
                                 owner=owner, purpose=purpose, wait=wait).acquire()
    except GeometryExclusionUnavailableError as exc:
        if not exc.unsupported:
            raise
        logger.warning("%s launches without the geometry lock: %s", owner, exc)
        return None


def check_geometry_not_excluded(project_folder, project_name: str, geometry_number: str,
                                *, caller: str = "this launch",
                                wait: Optional[float] = None) -> None:
    """Return once no other owner holds the exclusion.

    Acquires and releases it, because only the lock itself proves that it is
    free. Raises like :func:`acquire_launch_gate`.
    """
    gate = acquire_launch_gate(project_folder, project_name, geometry_number,
                               owner=caller, purpose="check before staging", wait=wait)
    if gate is not None:
        gate.release()
