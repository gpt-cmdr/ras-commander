"""Advisory, crash-safe exclusion for one HEC-RAS geometry.

The experimental Rust geometry-preprocessing route writes tables into a
geometry HDF that every plan referencing that geometry reads. Before writing,
it proves with the exact-plan process inventory that no such plan is running.
An inventory is a snapshot, so a native launch that starts after it could
still read a half-written geometry HDF. This module closes that window with a
lock file beside the geometry text::

    <project folder>/<project name>.g##.ras-commander-lock

- The Rust route holds the exclusion from its inventory check through its
  write-back (``RasCmdr.compute_plan`` holds it until its own launch).
- Every RAS Commander route that launches HEC-RAS on the geometry
  (``RasCmdr.compute_plan``, ``GeomPreprocessor.run_geometry_preprocessor``,
  ``RasPreprocess.preprocess_plan``) holds it briefly around the launch, so a
  launch either happens before the Rust inventory (which then sees it) or
  waits for the write to finish. Remote executors check it before staging.

The exclusion is advisory: programs other than RAS Commander (the HEC-RAS
GUI, for example) do not consult it. It is reentrant within one process and
thread, so a caller that already holds it can launch.

Crash safety: the lock file records the owner's host, PID and process creation
time. A lock whose owner process on this host has exited (or whose PID now
names another process) is stale and is taken over. A lock written on another
host cannot be checked and is honoured; the error names the file to remove
once that owner is known to have stopped. A lock file that cannot be parsed
(an owner that crashed while writing it) is stale after
:data:`UNREADABLE_LOCK_GRACE_SECONDS`.
"""

from __future__ import annotations

import json
import os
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
    "LAUNCH_GATE_WAIT_SECONDS",
    "LOCK_SUFFIX",
    "check_geometry_not_excluded",
    "geometry_lock_path",
]

LOCK_SUFFIX = ".ras-commander-lock"
UNREADABLE_LOCK_GRACE_SECONDS = 10.0
#: How long a native launch waits for another owner (e.g. a Rust write) to
#: release the geometry before it refuses.
LAUNCH_GATE_WAIT_SECONDS = 30.0
_POLL_SECONDS = 0.2

# This process's identity, read once (and again after a fork), so lock
# records never depend on process inspection at acquisition time.
_SELF_IDENTITY: Optional[Tuple[int, float]] = None


def _self_identity() -> Tuple[int, float]:
    global _SELF_IDENTITY
    pid = os.getpid()
    if _SELF_IDENTITY is None or _SELF_IDENTITY[0] != pid:
        import psutil

        _SELF_IDENTITY = (pid, float(psutil.Process(pid).create_time()))
    return _SELF_IDENTITY


# Reentrancy: lock path -> [thread ident, depth, token].
_HELD: Dict[str, list] = {}
_HELD_GUARD = threading.Lock()


class GeometryExclusionHeldError(RuntimeError):
    """Another live owner holds the exclusion of the geometry."""

    def __init__(self, message: str, lock_path: Path, holder: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.lock_path = Path(lock_path)
        self.holder = dict(holder or {})


def geometry_lock_path(project_folder, project_name: str, geometry_number: str) -> Path:
    """Path of the exclusion lock of geometry ``g##`` in a project folder."""
    from .RasUtils import RasUtils

    number = RasUtils.normalize_ras_number(str(geometry_number).lower().removeprefix("g"))
    return Path(project_folder) / f"{project_name}.g{number}{LOCK_SUFFIX}"


def _key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path.absolute()))


def _process_identity(pid: int) -> Optional[float]:
    """Creation time of ``pid``; ``None`` when it does not exist."""
    import psutil

    try:
        return float(psutil.Process(pid).create_time())
    except psutil.NoSuchProcess:
        return None


def _read_holder(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    """Lock contents (``None`` if unparsable) and raw bytes (``None`` if gone)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, b""
    try:
        holder = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, raw
    return (holder if isinstance(holder, dict) else None), raw


def _stale_reason(path: Path, holder: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why the lock is stale, or ``None`` when its owner may be alive."""
    if holder is None:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return "lock file vanished"
        if age >= UNREADABLE_LOCK_GRACE_SECONDS:
            return f"unreadable lock file {age:.0f} s old"
        return None
    if holder.get("host") != socket.gethostname():
        return None  # cannot be checked from here: honour it
    try:
        pid = int(holder.get("pid"))
        created = float(holder.get("create_time"))
    except (TypeError, ValueError):
        return "lock file without an owner identity"
    try:
        actual = _process_identity(pid)
    except Exception:  # psutil.AccessDenied and the like: assume alive
        return None
    if actual is None:
        return f"owner PID {pid} has exited"
    if abs(actual - created) > 1e-3:
        return f"PID {pid} now names another process"
    return None


def _describe(holder: Optional[Dict[str, Any]]) -> str:
    if not holder:
        return "an unknown owner (unreadable lock file)"
    return (f"{holder.get('owner') or 'unknown'} ({holder.get('purpose') or 'no purpose given'}; "
            f"PID {holder.get('pid')} on {holder.get('host')}, since {holder.get('acquired_utc')})")


class GeometryExclusion:
    """Hold the advisory exclusion of one geometry.

    Use as a context manager or call :meth:`acquire` and :meth:`release`.
    ``wait`` is how long :meth:`acquire` waits for a live owner before raising
    :class:`GeometryExclusionHeldError`.
    """

    def __init__(
        self,
        project_folder,
        project_name: str,
        geometry_number: str,
        *,
        owner: str,
        purpose: str = "",
        wait: float = 0.0,
    ) -> None:
        self.path = geometry_lock_path(project_folder, project_name, geometry_number)
        self.geometry_number = str(geometry_number)
        self.owner = owner
        self.purpose = purpose
        self.wait = max(0.0, float(wait))
        self.token: Optional[str] = None
        self.reclaimed: list = []

    @property
    def held(self) -> bool:
        return self.token is not None

    def acquire(self) -> "GeometryExclusion":
        if self.held:
            return self
        key = _key(self.path)
        me = threading.get_ident()
        with _HELD_GUARD:
            entry = _HELD.get(key)
            if entry is not None and entry[0] == me:
                entry[1] += 1
                self.token = entry[2]
                return self
        deadline = time.monotonic() + self.wait
        token = uuid.uuid4().hex
        while True:
            if self._try_create(token):
                with _HELD_GUARD:
                    _HELD[key] = [me, 1, token]
                self.token = token
                logger.debug("Acquired the exclusion of g%s (%s)", self.geometry_number, self.path)
                return self
            holder, raw = _read_holder(self.path)
            if raw is None:
                continue  # released between our attempt and the read
            with _HELD_GUARD:
                entry = _HELD.get(key)
            if holder and entry is not None and holder.get("token") == entry[2]:
                # Held by another thread of this process: wait like any owner.
                reason = None
            else:
                reason = _stale_reason(self.path, holder)
            if reason is not None and self._reclaim(raw, reason, holder):
                continue
            if time.monotonic() >= deadline:
                raise GeometryExclusionHeldError(
                    f"geometry g{self.geometry_number} is held by {_describe(holder)}; "
                    f"{self.owner} did not start. Wait for that owner to finish, or, once it is "
                    f"known to have stopped, remove {self.path}",
                    self.path, holder,
                )
            time.sleep(min(_POLL_SECONDS, max(0.0, deadline - time.monotonic())) or _POLL_SECONDS / 4)

    def _try_create(self, token: str) -> bool:
        pid, created = _self_identity()
        record = {
            "schema": 1,
            "token": token,
            "owner": self.owner,
            "purpose": self.purpose,
            "geometry": f"g{self.geometry_number}",
            "host": socket.gethostname(),
            "pid": pid,
            "create_time": created,
            "acquired_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        try:
            os.write(fd, json.dumps(record, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        return True

    def _reclaim(self, raw: bytes, reason: str, holder: Optional[Dict[str, Any]]) -> bool:
        """Remove a stale lock if it still holds exactly ``raw``."""
        _, current = _read_holder(self.path)
        if current is None:
            return True
        if current != raw:
            return False  # replaced meanwhile: judge the new owner afresh
        aside = self.path.with_name(f"{self.path.name}.stale-{uuid.uuid4().hex[:8]}")
        try:
            os.replace(self.path, aside)
            aside.unlink(missing_ok=True)
        except OSError:
            return False
        self.reclaimed.append({"reason": reason, "holder": holder})
        logger.warning("Took over the stale exclusion of g%s (%s): %s",
                       self.geometry_number, _describe(holder), reason)
        return True

    def release(self) -> None:
        if not self.held:
            return
        key = _key(self.path)
        token, self.token = self.token, None
        with _HELD_GUARD:
            entry = _HELD.get(key)
            if entry is None or entry[2] != token:
                return
            entry[1] -= 1
            if entry[1] > 0:
                return
            del _HELD[key]
        holder, _raw = _read_holder(self.path)
        if holder is not None and holder.get("token") == token:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:  # the next owner reclaims it once this process exits
                logger.warning("Could not remove the exclusion lock %s: %s", self.path, exc)

    def __enter__(self) -> "GeometryExclusion":
        return self.acquire()

    def __exit__(self, *exc_info) -> None:
        self.release()

    def to_dict(self) -> Dict[str, Any]:
        return {"lock_path": str(self.path), "owner": self.owner, "purpose": self.purpose,
                "held": self.held, "reclaimed": list(self.reclaimed)}


def check_geometry_not_excluded(project_folder, project_name: str, geometry_number: str,
                                *, caller: str = "this launch") -> None:
    """Raise :class:`GeometryExclusionHeldError` if a live owner other than
    this thread holds the exclusion. Stale locks are ignored (not removed)."""
    path = geometry_lock_path(project_folder, project_name, geometry_number)
    holder, raw = _read_holder(path)
    if raw is None:
        return
    with _HELD_GUARD:
        entry = _HELD.get(_key(path))
    if entry is not None and entry[0] == threading.get_ident() and holder and holder.get("token") == entry[2]:
        return
    if _stale_reason(path, holder) is not None:
        return
    raise GeometryExclusionHeldError(
        f"geometry g{geometry_number} is held by {_describe(holder)}; {caller} did not start. "
        f"Wait for that owner to finish, or, once it is known to have stopped, remove {path}",
        path, holder,
    )


try:  # read at import, before any caller replaces process inspection
    _self_identity()
except Exception:  # pragma: no cover - psutil unavailable; read lazily instead
    _SELF_IDENTITY = None
