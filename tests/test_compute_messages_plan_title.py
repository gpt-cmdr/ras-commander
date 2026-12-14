"""The echoed plan title must not be scanned as a compute-message error.

HEC-RAS opens a plan's compute messages with ``Plan: '<title>' (<plan file>)``.
The HEC-RAS 7.0 example "Example 24 - Mannings-n-Calibration" titles plan p03
"Automatic Calibration - Squared Error". A valid native run of that plan echoed

    Plan: 'Automatic Calibration - Squared Error' (Manning'snCalibra.p03)

and the generic ``\\berror\\b`` rule reported it as an error, so
``RasCmdr._verify_completion`` failed a valid result. The fixtures below copy
that header and other records from the same native run.
"""

from __future__ import annotations

from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr, RasExamples, RasPlan, RasPrj, init_ras_project
from ras_commander.results.ResultsParser import ResultsParser

try:
    import requests
except ImportError:  # downloads need the optional 'requests' package
    ARCHIVE_UNAVAILABLE: tuple = (ImportError,)
else:
    # Only a missing download dependency or a failed download means the
    # example archive is unavailable; any other error must fail the test.
    ARCHIVE_UNAVAILABLE = (ImportError, requests.exceptions.RequestException)

PROJECT = "Example 24 - Mannings-n-Calibration"
PLAN_FILE = "Manning'snCalibra.p03"
PLAN_TITLE = "Automatic Calibration - Squared Error"


def _messages(header: str, *, extra: str = "") -> str:
    """Return compute messages in the structure of the p03 native run."""
    return (
        f"{header}\r\n"
        "Simulation started at: 09Dec2026 10:15:02 AM\r\n"
        "\r\n"
        "The generated edge lines have self intersections, the interpolation "
        "surface may not generate correctly because of this.  "
        "See the points in the error layer.\r\n"
        "Maximum iteration location                              "
        "RS       WSEL   ERROR   ITERATIONS\r\n"
        f"{extra}"
        "Overall Volume Accounting Error in Acre Feet:            1.234\r\n"
        "Overall Volume Accounting Error as percentage:          0.0123\r\n"
        "\r\n"
        "Computations Summary\r\n"
        "\r\n"
        "Computation Task\tTime(hh:mm:ss)\r\n"
        "Completing Geometry, Flow and Plan\t       2\r\n"
        "Unsteady Flow Computations\t      41\r\n"
        "Complete Process\t      43\r\n"
    )


def _header(title: str, plan_file: str = PLAN_FILE) -> str:
    return f"Plan: '{title}' ({plan_file})"


@pytest.fixture(scope="module")
def example_plan_title(tmp_path_factory) -> str:
    """Read p03's title from the real HEC-RAS example project."""
    root = tmp_path_factory.mktemp("mnc")
    try:
        folder = RasExamples.extract_project(PROJECT, output_path=root)
    except ARCHIVE_UNAVAILABLE as exc:  # example archive unavailable offline
        pytest.skip(f"{PROJECT} could not be extracted: {exc}")
    if isinstance(folder, list):
        folder = folder[0]
    project = RasPrj()
    init_ras_project(Path(folder), ras_object=project, hide_intro=True)
    return RasPlan.get_plan_title("03", ras_object=project)


def test_example_plan_title_contains_error(example_plan_title):
    assert example_plan_title == PLAN_TITLE


def test_plan_title_with_error_is_not_an_error(example_plan_title):
    parsed = ResultsParser.parse_compute_messages(
        _messages(_header(example_plan_title))
    )

    assert parsed["completed"] is True
    assert parsed["has_errors"] is False
    assert parsed["error_count"] == 0
    assert parsed["first_error_line"] is None
    assert ResultsParser.is_successful_completion(
        _messages(_header(example_plan_title))
    )


@pytest.mark.parametrize(
    "title",
    [
        "Error",
        "ERROR: not a diagnostic",
        "Run failed - Fatal Error (rerun)",
        "Manning's n - Squared Error",
        "Cannot fail, aborted Exception: none",
    ],
)
def test_any_user_title_is_excluded_from_the_scan(title):
    for header in (_header(title), _header(title, "My Project.p12")):
        parsed = ResultsParser.parse_compute_messages(_messages(header))
        assert parsed["has_errors"] is False, header
        assert parsed["warning_count"] == 1, header


@pytest.mark.parametrize(
    "error_line",
    [
        "ERROR: Geometry has errors",
        "Error generating Mesh",
        "Unsteady Flow Simulation Terminated",
        "Geometry Writer Failed",
        # Plan-shaped records that are not the echoed header stay scanned.
        "Plan: Error reading plan file",
        "Plan: 'Base' (Base.p01) Error: plan could not be opened",
    ],
)
def test_real_errors_are_still_flagged(example_plan_title, error_line):
    parsed = ResultsParser.parse_compute_messages(
        _messages(_header(example_plan_title), extra=f"{error_line}\r\n")
    )

    assert parsed["has_errors"] is True
    assert parsed["error_count"] == 1
    assert parsed["first_error_line"] == error_line


def test_verify_completion_accepts_valid_result_titled_error(
    tmp_path, example_plan_title
):
    hdf_path = tmp_path / f"{PLAN_FILE}.hdf"
    text = _messages(_header(example_plan_title)).encode("utf-8")
    with h5py.File(hdf_path, "w") as hdf:
        hdf.create_dataset(
            "Results/Summary/Compute Messages (text)",
            data=np.array([text], dtype=f"S{len(text)}"),
        )
        hdf.create_group("Plan Data/Plan Information")

    assert RasCmdr._verify_completion(hdf_path) is True
