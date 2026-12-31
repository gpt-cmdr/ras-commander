"""A host-runtime notice must not be reported as the HEC-RAS failure."""

from ras_commander._rasprocess_messages import (
    is_native_failure_line,
    native_failure_message,
)

XDG = "error: XDG_RUNTIME_DIR is invalid or not set in the environment."
FACE = (
    "ERROR: Unable to compute face tables. The terrain associated with this "
    "geometry does not completely cover the 2D Flow Area '<area>'."
)


def test_xdg_notice_is_not_a_failure_line():
    assert not is_native_failure_line(XDG)


def test_real_failure_after_xdg_notice_is_reported():
    stderr = "\n".join([XDG, FACE, "Geometry Writer Failed"])
    assert native_failure_message("", stderr) == FACE


def test_xdg_notice_alone_reports_no_failure():
    assert native_failure_message("", XDG) is None


def test_ordinary_error_line_is_still_a_failure():
    assert native_failure_message("", "Error: geometry file not found") == "Error: geometry file not found"
