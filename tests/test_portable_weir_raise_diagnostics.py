"""Weirs that HEC-RAS raised by itself are reported in portable diagnostics."""

from ras_commander.remote import PortableExecution
from ras_commander.results.ResultsParser import ResultsParser

MESSAGES = """The SA 2D Connection at  CrossingA  Area
The weir elevation will be raised to the minimum cell elevation.
  The weir was raised a maximum of:    12.5 at station:   100.0
The SA 2D Connection at  CrossingB  Area
  The weir was raised a maximum of:     0.25 at station:   75.0
Warning: High velocity
Complete Process
"""


def _diagnose(messages):
    parsed = ResultsParser.parse_compute_messages(messages)
    return parsed, PortableExecution._native_geometry_adjustment_diagnostics(messages, parsed)


def test_raises_are_warnings_and_do_not_change_completion():
    parsed, result = _diagnose(MESSAGES)
    first, second = result["native_geometry_adjustments"]
    assert (first["maximum_raise_model_units"], first["station_model_units"]) == (12.5, 100.0)
    assert first["connection_context"] == "CrossingA  Area"
    assert second["connection_context"] == "CrossingB  Area"
    assert result["engineering_review_required"] and result["has_warnings"]
    assert result["warning_count"] == parsed["warning_count"] + 2 == 3
    assert result["completed"] and not result["has_errors"]
    assert "native_geometry_adjustments" not in parsed


def test_raise_inside_a_labeled_warning_is_counted_once():
    parsed, result = _diagnose(
        "WARNING: Connection checks\n"
        "    The weir was raised a maximum of: 0.5 at station: 10.0\nComplete Process\n"
    )
    assert parsed["warning_count"] == 1
    assert len(result["native_geometry_adjustments"]) == 1 and result["warning_count"] == 1


def test_messages_without_a_raise_are_unchanged():
    parsed, result = _diagnose("Complete Process\n")
    assert result == parsed
