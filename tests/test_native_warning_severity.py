"""HEC-RAS warning records must not be classified as failures.

HEC-RAS 7.0.2 labels a pipe-node validation warning ``WARNING:`` and indents its
details. One detail says a Culvert Opening "cannot have a base area", which a
keyword search reads as an error. These tests pin the severity HEC-RAS writes,
and pin that explicit failures keep failing.
"""

import pytest

from ras_commander._rasprocess_messages import (
    iter_native_lines,
    native_failure_message,
    native_warning_messages,
)
from ras_commander.geom.GeomPreprocessor import GeomPreprocessor
from ras_commander.results.ResultsParser import ResultsParser


# Compute messages HEC-RAS 7.0.2 wrote to the plan HDF while its geometry writer
# converted a pipe-network project with a Culvert Opening node (BeaverLake).
CULVERT_OPENING_WARNING_MESSAGES = (
    "Plan: '25YR_2D_WithDrainage' (BeaverLakeSWMMImpor.p01)\r\n"
    "Simulation started at: 30Nov2026 07:58:02 AM\r\n"
    "\r\n"
    "Writing Plan GIS Data...\r\n"
    "Completed Writing Plan GIS Data\r\n"
    "Writing Geometry...\r\n"
    "  Terrain: USGS 1m Clipped\r\n"
    "  Land Cover: LAND_CLASSIFY\r\n"
    "WARNING:   Warnings(s) found with Node : CulvertIN-10 (FID:7)\r\n"
    "   Node Type: Has a base area > 0, but Culvert Opening cannot have a base "
    "area of > 0.  Ignoring base area\r\n"
    "\r\n"
    "  Computing 2D Flow Area 'US Beaver' tables: Property tables do not exist.\r\n"
    "  2D Flow Area 'US Beaver' tables complete 0.61 sec\r\n"
    "Computing Pipe Network 'Base' tables: Property tables do not exist.\r\n"
    "Pipe Network 'Base' tables complete 0.09 sec\r\n"
    "Completed Writing Geometry\r\n"
    "Finished Processing Geometry\r\n"
    "\r\n"
    "Computation Task\tTime(hh:mm:ss)\r\n"
    "Completing Geometry, Flow and Plan\t       2\r\n"
    "Preprocessing Geometry\t<1\r\n"
    "Complete Process\t       2\r\n"
)
WARNING_HEADER = "WARNING:   Warnings(s) found with Node : CulvertIN-10 (FID:7)"
WARNING_DETAIL = (
    "Node Type: Has a base area > 0, but Culvert Opening cannot have a base "
    "area of > 0.  Ignoring base area"
)


def test_labeled_warning_with_error_keyword_is_a_warning():
    parsed = ResultsParser.parse_compute_messages(CULVERT_OPENING_WARNING_MESSAGES)

    assert parsed["completed"] is True
    assert parsed["has_errors"] is False
    assert parsed["error_count"] == 0
    assert parsed["first_error_line"] is None
    assert parsed["has_warnings"] is True
    assert parsed["warning_count"] == 1
    assert parsed["diagnostics"] == [{
        "reason_code": "hec_ras_labeled_warning",
        "severity": "warning",
        "message": WARNING_HEADER,
        "details": [WARNING_DETAIL],
    }]
    assert ResultsParser.is_successful_completion(CULVERT_OPENING_WARNING_MESSAGES)


def test_unlabeled_error_keyword_line_is_still_an_error():
    """Only the HEC-RAS label changes severity; the keyword rules are unchanged."""
    parsed = ResultsParser.parse_compute_messages(
        f"Writing Geometry...\n   {WARNING_DETAIL}\nComplete Process\t2\n"
    )

    assert parsed["has_errors"] is True
    assert parsed["first_error_line"] == WARNING_DETAIL


def test_warning_block_ends_at_blank_or_less_indented_line():
    parsed = ResultsParser.parse_compute_messages(
        "WARNING: optional layer missing\n"
        "   detail cannot be read\n"
        "Unable to open terrain file\n"
        "WARNING: second warning\n"
        "\n"
        "   Error - not part of the warning\n"
    )

    assert parsed["warning_count"] == 2
    assert parsed["error_count"] == 2
    assert parsed["first_error_line"] == "Unable to open terrain file"


@pytest.mark.parametrize(
    "failure",
    [
        "  Error(s) found with Conduit : 134 (FID:0)",
        "   Geometry Writer Failed",
        "   Error completing geometry for computations:",
        "   Unhandled Exception: System.ArgumentException: Invalid input",
    ],
)
def test_explicit_failure_inside_warning_block_still_fails(failure):
    messages = (
        f"{WARNING_HEADER}\n   {WARNING_DETAIL}\n{failure}\n"
        "   Shape: This field only allows the following values: Circular\n"
        "\nGeometry Writer Failed\n"
    )

    parsed = ResultsParser.parse_compute_messages(messages)
    assert parsed["has_errors"] is True
    assert parsed["first_error_line"] == failure.strip()
    assert parsed["warning_count"] == 1
    assert native_failure_message(messages, "") == failure.strip()
    assert native_warning_messages(messages) == [f"{WARNING_HEADER} | {WARNING_DETAIL}"]


def test_unsteady_termination_is_not_hidden_by_a_warning_label():
    parsed = ResultsParser.parse_compute_messages(
        "WARNING: time step reduced\n"
        "   Unsteady Flow Simulation Terminated\n"
        "Complete Process\t2\n"
    )

    assert parsed["has_errors"] is True
    assert parsed["first_error_line"] == "Unsteady Flow Simulation Terminated"


def test_iter_native_lines_groups_header_and_details():
    lines = list(iter_native_lines(CULVERT_OPENING_WARNING_MESSAGES))
    labeled = [line for line, block in lines if block is not None]

    assert labeled == [WARNING_HEADER, WARNING_DETAIL]
    assert native_warning_messages("", CULVERT_OPENING_WARNING_MESSAGES) == [
        f"{WARNING_HEADER} | {WARNING_DETAIL}"
    ]
    assert native_failure_message(CULVERT_OPENING_WARNING_MESSAGES, "") is None


def test_geometry_preprocessor_blocking_lines_respect_warning_label():
    messages = (
        "WARNING:   Warnings(s) found with Node : N1 (FID:1)\n"
        "   Terrain: cannot open optional override\n"
        "\n"
        "Cannot open DSS file\n"
    )

    assert GeomPreprocessor._find_blocking_message_lines(messages) == [
        "Cannot open DSS file"
    ]
    assert GeomPreprocessor._find_blocking_message_lines(
        CULVERT_OPENING_WARNING_MESSAGES
    ) == []


def test_read_compute_messages_keeps_sources_separate(tmp_path):
    """A warning ending one source must not absorb the next source's first line.

    The next file starts with a line indented deeper than the warning header.
    Joined with a single newline, it read as a warning detail and the
    blocking ``Cannot open`` line was hidden.
    """
    first = tmp_path / "Model.p01.computeMsgs.txt"
    second = tmp_path / "Model.p01.comp_msgs.txt"
    # A message file need not end with a newline.
    first.write_text("WARNING:   Warnings(s) found with Node : N1 (FID:1)")
    second.write_text("    Cannot open DSS file\n")

    paths, messages = GeomPreprocessor._read_compute_messages([first, second])

    assert paths == [first, second]
    assert GeomPreprocessor._find_blocking_message_lines(messages) == [
        "Cannot open DSS file"
    ]


def test_join_message_sources_keeps_stdout_separate():
    """Plan messages and native stdout are independent message sources."""
    messages = "WARNING:   Warnings(s) found with Node : N1 (FID:1)"
    stdout = "    Cannot open DSS file"

    joined = GeomPreprocessor._join_message_sources(messages, stdout)

    assert GeomPreprocessor._find_blocking_message_lines(joined) == [
        "Cannot open DSS file"
    ]
    assert GeomPreprocessor._join_message_sources("", stdout) == stdout
