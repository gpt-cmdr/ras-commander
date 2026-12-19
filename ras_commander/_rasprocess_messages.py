"""Recognize explicit failures and labeled warnings in native HEC-RAS output."""

import re
from typing import Iterator, List, Optional, Tuple


_FAILURE_LINE = re.compile(
    r"^(?:(?:fatal )?error(?:\s*:|$)|"
    r"error\(s\) found\b|layer\s*=\s*error\s*$|"
    # RasProcess reports an aborted operation as progress -100, for example
    # after ``LAYER=Error``, even when the process exit code is zero.
    r"progress\s*=\s*-100(?:\.0*)?\s*$|"
    r"error (?:processing geometry|completing geometry|writing geometry|"
    r"while writing file|cutting from terrain)\b|"
    r"(?:geometry|plan GIS data) writer failed\b|"
    r"geometry has (?:fatal )?errors\b|there are pipe network errors\b|"
    r"failed(?:\s*:|$| (?:edgeline generation|to (?:complete|write) geometry)\b)|"
    r"argument validation failed\b|"
    r"property tables error\s*:|"
    r"(?:cannot recompute (?:2D|pipe network)|can't compute) property tables\b|"
    r"(?:unhandled |fatal )?exception\s*:|"
    r"(?:unhandled |fatal )exception\b|"
    r"(?:[\w]+\.)*[\w]*Exception\s*:)",
    re.IGNORECASE,
)

# HEC-RAS labels a validation warning with a ``WARNING:`` prefix, for example
# ``WARNING:   Warnings(s) found with Node : CulvertIN-10 (FID:7)``. The more
# deeply indented lines that follow, up to a blank or less indented line, are
# the details of that warning.
_WARNING_LABEL = re.compile(r"^warning\s*:", re.IGNORECASE)


# Host-runtime notices that are not HEC-RAS output. Under Wine on Linux, an
# ``error: XDG_RUNTIME_DIR is invalid or not set`` line can come before the
# real HEC-RAS failure; it must not be reported as that failure.
_HOST_RUNTIME_NOTICE = re.compile(r"^error\s*:\s*XDG_RUNTIME_DIR\b", re.IGNORECASE)


def is_native_failure_line(line: str) -> bool:
    """Return whether one stripped line is an explicit native failure."""
    return (
        line.casefold() != "error: (none)"
        and _HOST_RUNTIME_NOTICE.match(line) is None
        and _FAILURE_LINE.match(line) is not None
    )


def iter_native_lines(text: str) -> Iterator[Tuple[str, Optional[int]]]:
    """Yield each stripped line with the index of its labeled warning block.

    The index is ``None`` for a line outside a HEC-RAS ``WARNING:`` block. A
    header line and its indented detail lines share one index. A blank line, a
    line indented no deeper than the header, or an explicit native failure ends
    the block; the failure and anything after it keep their own severity.
    """
    block = -1
    block_indent: Optional[int] = None
    for raw_line in (text or "").splitlines():
        expanded = raw_line.expandtabs()
        line = expanded.strip()
        if not line:
            block_indent = None
            yield line, None
            continue
        indent = len(expanded) - len(expanded.lstrip())
        if (
            block_indent is not None
            and indent > block_indent
            and not is_native_failure_line(line)
        ):
            yield line, block
            continue
        block_indent = None
        if _WARNING_LABEL.match(line):
            block += 1
            block_indent = indent
            yield line, block
            continue
        yield line, None


def native_warning_messages(*outputs: str) -> List[str]:
    """Return each labeled native warning with its detail lines joined by ``|``.

    An explicit failure line ends the warning; ``native_failure_message``
    reports it.
    """
    warnings: List[str] = []
    for output in outputs:
        blocks: dict = {}
        for line, block in iter_native_lines(output):
            if block is None:
                continue
            blocks.setdefault(block, []).append(line)
        warnings.extend(
            lines[0] if len(lines) == 1 else f"{lines[0]} | " + " | ".join(lines[1:])
            for lines in blocks.values()
        )
    return warnings


def native_failure_message(stdout: str, stderr: str) -> Optional[str]:
    """Return the first explicit failure line, preserving the native message."""
    for output in (stderr, stdout):
        for raw_line in (output or "").splitlines():
            line = raw_line.strip()
            if is_native_failure_line(line):
                return line
    return None
