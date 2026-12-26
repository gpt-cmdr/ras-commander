"""Known HEC-RAS 7.0.x timing defect for inline subhourly precipitation.

The plan HDF stores each precipitation interval end as float32 days. In native
Davis runs on HEC-RAS 7.0, 7.0.1 and 7.0.2, a computation step ending at an
interval end used the *next* interval's rate exactly when converting the stored
value back to float32 hours gives less than the nominal float32 hour. That rule
is inferred from results, not from solver source. It reproduced every observed
interval end in ``tests/data/precip_subhourly_timing.json``, including runs made
after the rule was chosen. See issue #398.
"""
import re
from pathlib import Path
from typing import Any, Optional

import numpy as np

AFFECTED_VERSIONS = ("7.0", "7.0.1", "7.0.2")


def affected_version(label: Any) -> Optional[str]:
    """Return the demonstrated version named by a label, Ras.exe path or HDF text."""
    if label is None:
        return None
    text = str(label).strip()
    if text.lower().endswith(".exe"):
        text = Path(text.replace("\\", "/")).parent.name
    # "HEC-RAS 7.0.2 October 2026" in result files; betas do not match.
    match = re.fullmatch(r"(?:HEC-RAS )?(\d+(?:\.\d+)+)(?: [A-Z][a-z]+ \d{4})?", text)
    version = match.group(1) if match else None
    return version if version in AFFECTED_VERSIONS else None


def early_interval_ends(hours: np.ndarray, stored_days: Optional[np.ndarray] = None) -> np.ndarray:
    """Flag interval ends (hours from simulation start) where the next rate is used early."""
    nominal = np.asarray(hours, dtype=np.float64).astype(np.float32)
    days = nominal / np.float32(24) if stored_days is None else np.asarray(stored_days, dtype=np.float32)
    return days * np.float32(24) < nominal


def early_rate_changes(
    hours: np.ndarray, depths: np.ndarray, stored_days: Optional[np.ndarray] = None
) -> np.ndarray:
    """Return the rate change (depth/hour) applied one step early at each table row.

    ``hours`` and ``depths`` are the native table including its zero-time row.
    Rows that are not affected, and the last row, are zero. The cumulative depth
    changes by this value times the length of the step ending at that row.
    """
    hours = np.asarray(hours, dtype=np.float64)
    rates = np.r_[0.0, np.asarray(depths, dtype=np.float64)[1:] / np.diff(hours)]
    changes = np.r_[np.diff(rates), 0.0]
    changes[0] = 0.0
    changes[np.isclose(changes, 0.0, rtol=0, atol=1e-6)] = 0.0
    return np.where(early_interval_ends(hours, stored_days), changes, 0.0)
