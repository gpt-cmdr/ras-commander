"""Exclusive lease on a compute destination folder.

A run that is given a destination may clear it, copies a project into it, and
publishes results there. Two runs that share the folder must not overlap,
whatever their project names are. Each holds this lease from before the clear
until its results are published::

    with DestinationLease("RasCmdr.compute_plan") as lease:
        lease.acquire(dest_folder, clearing=overwrite_dest)
        ...  # clear, copy, run, publish

A conflict raises :class:`DestinationInUseError` before anything is deleted.
The lease never waits for the other run, so a nested call that asks for a
folder its caller already holds fails instead of deadlocking.

- The lease is an operating-system lock, as in ``_geometry_exclusion``, on
  ``<parent>/.<folder name>.ras-commander-dest.lock``. The system, or the file
  server of a network share, drops it when the owner exits or crashes, so a
  file left behind by a crash does not block later runs.
- The lock file is beside the destination, so clearing does not delete it.
- The path is resolved first. A mapped drive, a junction, a relative path and
  another letter case lead to the same lock file. Mounts that give a folder two
  different parents (a bind mount, a second share) do not.
- Clearing a folder also deletes the folders in it. A clearing run therefore
  conflicts with a lease on any folder inside or above its destination. Other
  folders are independent.
- The lease covers RAS Commander runs that are given a destination, and the
  folder that ``compute_parallel`` names its worker folders after. A plan that
  runs in place in an existing project folder holds no lease.

On a file system without byte-range locks a warning is logged and the run
continues without a lease.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from ._geometry_exclusion import (
    _BUSY_ERRNOS,
    _UNSUPPORTED_ERRNOS,
    _describe,
    _read_holder,
    _set_os_lock,
    _write_record,
)
from .LoggingConfig import get_logger

logger = get_logger(__name__)

__all__ = [
    "DESTINATION_LEASE_SUFFIX",
    "PROMOTION_LOCK_SUFFIX",
    "DestinationInUseError",
    "DestinationLease",
    "DestinationLeaseUnavailableError",
    "destination_lease_path",
]

DESTINATION_LEASE_SUFFIX = ".ras-commander-dest.lock"
#: Suffix of the per-project lock taken while results are published.
PROMOTION_LOCK_SUFFIX = ".ras-commander-promotion.lock"

# Another run's check holds a lock for an instant, and Windows can briefly
# refuse to open a lock file that is being deleted. Neither is a conflict.
_GRACE_SECONDS = 1.0
_POLL_SECONDS = 0.05


class DestinationInUseError(RuntimeError):
    """Another run uses the destination folder; nothing was deleted."""


class DestinationLeaseUnavailableError(RuntimeError):
    """The lease file cannot be opened, so the folder may be in use unseen."""


class _LocksUnsupported(Exception):
    """The file system has no byte-range locks."""


class _Held:
    __slots__ = ("path", "fd", "stat", "record")

    def __init__(self, path: Path, fd: int, record: Dict[str, Any]):
        self.path, self.fd, self.record = path, fd, record
        self.stat = os.fstat(fd)


# Leases of this process. POSIX drops every lock a process has on a file when
# any of its descriptors for that file closes, so a held file is never opened
# again. The guard covers each single attempt and each release.
_HELD: List[_Held] = []
_GUARD = threading.Lock()


def _reset_after_fork() -> None:
    global _GUARD
    _GUARD = threading.Lock()
    _HELD.clear()  # the locks belong to the parent process


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _io_path(path: Path) -> Path:
    from .RasProject import _io_path as extended

    return extended(path)


def _real_path(folder: Union[str, Path]) -> Path:
    try:
        return Path(folder).resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(folder))


def destination_lease_path(folder: Union[str, Path]) -> Path:
    """Path of the lease file of ``folder``."""
    real = _real_path(folder)
    if not real.name:
        raise ValueError(f"A compute destination cannot be a drive or share root: {folder}")
    return real.parent / f".{real.name}{DESTINATION_LEASE_SUFFIX}"


def _held_here(path: Path) -> Optional[_Held]:
    key = os.path.normcase(str(path))
    try:
        current = os.stat(path)
    except OSError:
        current = None
    for held in _HELD:
        if os.path.normcase(str(held.path)) == key or (
            current is not None and current.st_ino and os.path.samestat(held.stat, current)
        ):
            return held
    return None


def _try_lock(path: Path, create: bool) -> Optional[int]:
    """One attempt to open and lock ``path``; ``None`` when it is not free."""
    if _held_here(path) is not None:
        return None
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | (os.O_CREAT if create else 0)
    fd = os.open(str(path), flags, 0o666)  # not inheritable: no child keeps the lock
    try:
        try:
            _set_os_lock(fd, True)
        except OSError as exc:
            if exc.errno in _BUSY_ERRNOS:
                os.close(fd)
                return None
            if exc.errno in _UNSUPPORTED_ERRNOS:
                raise _LocksUnsupported(str(exc)) from exc
            raise
        # A releasing owner deletes the file. A lock on a deleted file
        # protects nothing, so the attempt counts only on the current file.
        try:
            current = os.path.samestat(os.fstat(fd), os.stat(path))
        except OSError:
            current = False
        if not current:
            os.close(fd)
            return None
        return fd
    except BaseException:
        os.close(fd)
        raise


def _attempts():
    deadline = time.monotonic() + _GRACE_SECONDS
    while True:
        last = time.monotonic() >= deadline
        yield last
        if last:
            return
        time.sleep(_POLL_SECONDS)


def _close(fd: int) -> None:
    if os.name == "nt":
        # Windows frees a lock some time after the handle closes; free it now.
        try:
            _set_os_lock(fd, False)
        except OSError:
            pass
    os.close(fd)


def _record_of(path: Path) -> Optional[Dict[str, Any]]:
    with _GUARD:
        held = _held_here(path)
    return held.record if held is not None else _read_holder(path)


def _holder_of(path: Path) -> Optional[Dict[str, Any]]:
    """Record of the run that holds ``path`` (may be empty); ``None`` if free."""
    for last in _attempts():
        with _GUARD:
            held = _held_here(path)
            if held is not None:
                return held.record
            try:
                fd = _try_lock(path, create=False)
            except PermissionError:
                fd = None
            except (OSError, _LocksUnsupported):
                return None
            if fd is not None:
                _close(fd)
                return None
        if last:
            break
    return _record_of(path) or {}


class DestinationLease:
    """Leases of one run. Use as a context manager; exit releases them all."""

    def __init__(self, owner: str) -> None:
        self.owner = owner
        self._held: List[_Held] = []

    def acquire(
        self,
        folder: Union[str, Path],
        *,
        clearing: bool,
        check_promotion_locks: bool = True,
    ) -> None:
        """Lease ``folder``, which need not exist yet.

        Args:
            folder: Destination folder.
            clearing: Whether this run may delete the folder's contents.
            check_promotion_locks: With ``clearing``, also refuse a folder in
                which any run is publishing results.

        Raises:
            DestinationInUseError: Another run uses the folder.
            DestinationLeaseUnavailableError: The lease file cannot be opened.
        """
        real = _real_path(folder)
        lock = destination_lease_path(folder)
        path = _io_path(lock)
        record = {
            "schema": 1,
            "owner": self.owner,
            "purpose": f"destination {real.name}",
            "clearing": bool(clearing),
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "acquired_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            acquired = self._lock(path, record)
        except _LocksUnsupported as exc:
            logger.warning(
                "%s continues without a destination lease: %s cannot be locked (%s)",
                self.owner, lock, exc,
            )
        except OSError as exc:
            if clearing or os.path.lexists(path):
                raise DestinationLeaseUnavailableError(
                    f"The lease file of destination folder {folder} cannot be opened, so "
                    f"another run could be using the folder. {self.owner} did not start and "
                    f"nothing was deleted. Lease file: {lock} ({exc})"
                ) from exc
            # Nobody can lease this folder to clear it, and this run deletes nothing.
            logger.warning("%s continues without a destination lease: %s", self.owner, exc)
        else:
            if not acquired:
                self._refuse(folder, _record_of(path), lock)

        # Each run takes its own lease before it looks at the others, so of
        # two racing runs on nested folders at least one sees the other.
        for parent in real.parents:
            if not parent.name:
                continue
            other = destination_lease_path(parent)
            holder = _holder_of(_io_path(other))
            if holder is not None and (clearing or holder.get("clearing", True)):
                self._refuse(folder, holder, other)
        if not clearing:
            return
        root = _io_path(real)
        for parent, _, names in os.walk(root):
            for name in names:
                if name.endswith(DESTINATION_LEASE_SUFFIX):
                    other = Path(parent) / name
                    holder = _holder_of(other)
                    if holder is not None:
                        self._refuse(folder, holder, other)
        if check_promotion_locks and root.is_dir():
            publishing = sorted(
                name for name in os.listdir(root) if name.endswith(PROMOTION_LOCK_SUFFIX)
            )
            if publishing:
                raise DestinationInUseError(
                    f"Destination folder {folder} is in use by another run that is publishing "
                    f"results: {', '.join(publishing)}. {self.owner} did not start and nothing "
                    "was deleted. If no run is active, a crashed run left the file; delete it "
                    "and run again"
                )

    def _lock(self, path: Path, record: Dict[str, Any]) -> bool:
        for last in _attempts():
            with _GUARD:
                try:
                    fd = _try_lock(path, create=True)
                except PermissionError:
                    if last:
                        raise
                    fd = None
                if fd is not None:
                    held = _Held(path, fd, record)
                    _HELD.append(held)
                    self._held.append(held)
                    _write_record(fd, record)
                    return True
        return False

    def _refuse(self, folder, holder: Optional[Dict[str, Any]], lock: Path) -> None:
        raise DestinationInUseError(
            f"Destination folder {folder} is in use by {_describe(holder)}. {self.owner} did "
            "not start and nothing was deleted. Wait for that run to finish or choose another "
            f"destination. Its lease ({lock}) ends when its process exits"
        )

    def release(self) -> None:
        """Release every lease and delete its file. Never raises ``OSError``."""
        while self._held:
            held = self._held[-1]
            with _GUARD:
                try:
                    self._unlock(held)
                finally:
                    self._held.pop()
                    if held in _HELD:
                        _HELD.remove(held)

    @staticmethod
    def _unlock(held: _Held) -> None:
        """Delete the lease file without letting two runs lease the folder.

        POSIX deletes it while the lock is held; a run that already opened it
        then sees that the file is gone (``_try_lock``). Windows refuses to
        delete a file that any process has open, so it is closed first.
        """
        _write_record(held.fd, None)
        try:
            if os.name != "nt" and os.path.samestat(held.stat, os.stat(held.path)):
                os.unlink(held.path)
        except OSError as exc:
            logger.debug("Left the destination lease file %s: %s", held.path, exc)
        finally:
            try:
                _close(held.fd)
            except OSError as exc:
                logger.warning("Could not close the destination lease %s: %s", held.path, exc)
        if os.name == "nt":
            try:
                os.unlink(held.path)
            except OSError as exc:
                logger.debug("Left the destination lease file %s: %s", held.path, exc)

    def __enter__(self) -> "DestinationLease":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()
