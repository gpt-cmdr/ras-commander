"""Recognize explicit failures in native RAS Mapper command output."""

import re


_FAILURE_LINE = re.compile(
    r"^(?:(?:fatal )?error(?:\s*:|$)|"
    r"error\(s\) found\b|layer\s*=\s*error\s*$|"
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


def native_failure_message(stdout: str, stderr: str) -> str | None:
    """Return the first explicit failure line, preserving the native message."""
    for output in (stderr, stdout):
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if line.casefold() != "error: (none)" and _FAILURE_LINE.match(line):
                return line
    return None
