"""Read the data-errors report HEC-RAS writes when it rejects model input.

When HEC-RAS refuses geometry or plan data before computing, it writes
``<project>.p<plan>.data_errors.txt`` in the project folder. Each entry is a
location header followed by one or more ``- message`` lines, for example::

    River: "Beaver Creek"   Reach: "Kentwood"   RS: 5.4      BR
     - user defined internal boundary curves are selected but there are less
       than 2 points in the freeflow curve.

Verified on HEC-RAS 7.0.2 with the Bridge Hydraulics example. The file is
the only place this reason is recorded; compute messages report nothing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from .LoggingConfig import get_logger

logger = get_logger(__name__)

DATA_ERRORS_SUFFIX = ".data_errors.txt"
_MAX_SUMMARY_MESSAGES = 5


def data_errors_path(project_folder: Path, project_name: str, plan_number: str) -> Path:
    """Return the data-errors report path for one plan."""
    return Path(project_folder) / f"{project_name}.p{plan_number}{DATA_ERRORS_SUFFIX}"


def parse_data_errors(text: str) -> list[str]:
    """Return one message per entry, prefixed with its location header."""
    messages: list[str] = []
    header: Optional[str] = None
    current: Optional[list[str]] = None

    def flush() -> None:
        if current:
            body = " ".join(current)
            messages.append(f"{header}: {body}" if header else body)

    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        if line.startswith("-"):
            flush()
            current = [line.lstrip("- ").strip()]
        elif current is not None and raw[:1].isspace():
            # Continuation of a wrapped message.
            current.append(line)
        else:
            flush()
            current = None
            header = line
    flush()
    if not messages and header:
        messages.append(header)
    return messages


def read_data_errors(
    project_folder: Path,
    project_name: str,
    plan_number: str,
    modified_after: Optional[float] = None,
) -> tuple[Optional[Path], list[str]]:
    """Read a fresh, non-empty data-errors report.

    Args:
        project_folder: Folder HEC-RAS ran in.
        project_name: Project base name.
        plan_number: Two-digit plan number.
        modified_after: Ignore a report older than this epoch time (with one
            second of tolerance), so a stale report never explains a new run.

    Returns:
        The report path (or None when absent, stale or empty) and its messages.
    """
    path = data_errors_path(project_folder, project_name, plan_number)
    try:
        stat = path.stat()
    except OSError:
        return None, []
    if stat.st_size == 0:
        return None, []
    if modified_after is not None and stat.st_mtime < modified_after - 1:
        return None, []
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError as exc:
        logger.warning("Could not read HEC-RAS data errors from %s: %s", path.name, exc)
        return None, []
    messages = parse_data_errors(text)
    return (path, messages) if messages else (None, [])


def summarize_data_errors(messages: list[str]) -> str:
    """Return a one-line summary for an exception or error string."""
    shown = messages[:_MAX_SUMMARY_MESSAGES]
    summary = "; ".join(shown)
    if len(messages) > len(shown):
        summary += f"; ... {len(messages) - len(shown)} more"
    return summary


def log_data_errors(path: Path, messages: list[str]) -> None:
    """Log the report concisely at ERROR."""
    logger.error(
        "HEC-RAS rejected the model data (%s): %s",
        path.name,
        summarize_data_errors(messages),
    )
