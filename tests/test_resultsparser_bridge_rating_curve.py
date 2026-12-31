"""HEC-RAS 6.4.1 prints an '*****  Error!  Extrapolated above/beyond 2D Bridge Rating Curve*****' banner (then the
bridge names) after a run that completes (observed in a 2D rain-on-grid model).  It is a warning, not a failure."""
from ras_commander.results.ResultsParser import ResultsParser

TAIL = ("\r\n\r\n                Area1_0053BRI\r\n                Area1_0056BRI\r\n\r\n"
        "Overall Volume Accounting Error in Acre Feet:         -5.024216\r\n"
        "Overall Volume Accounting Error as percentage:          0.000140\r\n"
        "Finished Unsteady Flow Simulation\r\n\r\nComplete Process\t12:26:16\r\n")


def test_bridge_rating_curve_extrapolation_banner_is_a_warning():
    msg = "*****  Error!  Extrapolated above/beyond 2D Bridge Rating Curve*****" + TAIL
    parsed = ResultsParser.parse_compute_messages(msg)
    assert parsed["completed"] and not parsed["has_errors"]
    assert [d["reason_code"] for d in parsed["diagnostics"]] == ["hec_ras_2d_bridge_rating_curve_extrapolated"]


def test_other_error_banners_still_fail():
    msg = "*****  Error!  Could not open bridge table*****" + TAIL
    assert ResultsParser.parse_compute_messages(msg)["has_errors"]


def test_terminated_run_with_banner_still_fails():
    msg = ("*****  Error!  Extrapolated above/beyond 2D Bridge Rating Curve*****\r\n"
           "Unsteady Flow Simulation Terminated\r\n" + TAIL)
    assert ResultsParser.parse_compute_messages(msg)["has_errors"]
