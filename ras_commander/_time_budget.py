"""Optional wall-clock limits for waits on native HEC-RAS processes.

Native geometry preprocessing, plan preprocessing and plan computation can
legitimately run for hours on large models. Their public time limits therefore
default to ``None``: wait until the native process exits or reports an explicit
error. A caller-supplied positive number keeps its exact previous meaning.

A ``None`` limit is represented internally by an infinite deadline so existing
``now >= deadline`` comparisons need no special case; :func:`wait_timeout`
converts such a deadline back to ``None`` before it reaches ``Popen.wait``,
``psutil.Process.wait`` or ``communicate``, which do not accept infinity.
"""

from __future__ import annotations

import math
from typing import Optional

NO_TIME_LIMIT = None


def validate_time_limit(value, name: str) -> Optional[float]:
    """Return ``None`` (no limit) or a positive finite number of seconds.

    Raises:
        ValueError: ``value`` is a bool, not a number, not finite, or <= 0.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number of seconds or None (no time limit)")
    if not math.isfinite(float(value)) or value <= 0:
        raise ValueError(f"{name} must be a positive number of seconds or None (no time limit)")
    return float(value)


def deadline_after(start: float, limit: Optional[float]) -> float:
    """Deadline ``start + limit``, or ``math.inf`` when ``limit`` is ``None``."""
    return math.inf if limit is None else float(start) + float(limit)


def remaining_budget(limit: Optional[float], elapsed: float) -> float:
    """Seconds left of ``limit`` after ``elapsed``; ``math.inf`` for no limit."""
    return math.inf if limit is None else max(0.0, float(limit) - float(elapsed))


def wait_timeout(deadline: float, now: float) -> Optional[float]:
    """Timeout argument for a blocking wait: ``None`` for an infinite deadline."""
    if math.isinf(deadline):
        return None
    return max(0.0, float(deadline) - float(now))


def as_limit(seconds: float) -> Optional[float]:
    """Convert an internal remaining budget back to a public limit value."""
    return None if math.isinf(seconds) else float(seconds)


def describe_limit(limit: Optional[float]) -> str:
    """Human-readable limit for log and error messages."""
    return "no time limit" if limit is None else f"{float(limit):g} seconds"
