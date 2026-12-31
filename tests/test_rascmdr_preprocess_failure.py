"""A run that HEC-RAS stops while preparing the plan must report why.

HEC-RAS 6.4.1 runs RasProcess (``CompletePreProcess``) to write the geometry
and event conditions before the simulation. When that step fails, Ras.exe
leaves a partial plan HDF that holds only ``Results/Summary`` (no ``Plan
Data``) and whose compute messages still end with a ``Complete Process``
footer. Its console output, the ``.bco`` file and the ``.tmp.hdf`` do not
contain the cause; only those messages do. ``compute_plan`` used to report
just the partial HDF. The messages below are verbatim from two such runs
(names replaced): a 2D rain-on-grid plan with gridded DSS precipitation and
no project projection, and a plan whose terrain was missing.
"""

from __future__ import annotations

import re
from pathlib import Path

import h5py
import numpy as np
import pytest

import test_702_plan_selection as harness
from ras_commander.RasCmdr import RasCmdr
from ras_commander.results.ResultsParser import ResultsParser

NO_PROJECTION_MESSAGES = (
    "Plan: 'Design Storm' (Demo.p03)\r\n"
    "Simulation started at: 16Dec2026 02:44:30 PM\r\n"
    "\r\n"
    "Writing Plan GIS Data...\r\n"
    "Completed Writing Plan GIS Data\r\n"
    "Writing Geometry...\r\n"
    "\r\n"
    "Computing 2D Flow Area 'Area1' tables: Associated Manning's n layer layer "
    "has been updated (19SEP2023 10:11:36 -> 10NOV2026 11:56:47)\r\n"
    "2D Flow Area 'Area1' tables complete 1990.79 sec\r\n"
    "\r\n"
    "Completed Writing Geometry\r\n"
    "Writing Event Conditions ...\r\n"
    " \r\n"
    "Processing Precipitation data...\r\n"
    "   (assumes geometry data is geo-referenced)\r\n"
    "Error: No projection set, so HEC-RAS cannot reproject these DSS rasters. "
    'Under RAS Mapper, go to "Tools"->"Set Projection for Project"\r\n'
    "Error processing Precipitation data, exiting...\r\n"
    "Error processing event conditions\r\n"
    "\r\n"
    "Computations Summary\r\n"
    "\r\n"
    "Computation Task\tTime(hh:mm:ss)\r\n"
    "Completing Geometry, Flow and Plan\t   33:27\r\n"
    "Complete Process\t   33:27\r\n"
)
NO_TERRAIN_MESSAGES = (
    "Plan: 'Design Storm' (Demo.p03)\r\n"
    "Simulation started at: 16Dec2026 02:13:43 PM\r\n"
    "\r\n"
    "Writing Plan GIS Data...\r\n"
    "Completed Writing Plan GIS Data\r\n"
    "Writing Geometry...\r\n"
    "\r\n"
    "Area1: Cannot recompute 2D property tables because: Terrain file(s) are missing.\r\n"
    "\r\n"
    "Existing tables DO NOT match this geometry because: Associated Manning's n "
    "layer layer has been updated (19SEP2023 10:11:36 -> 10NOV2026 11:56:47)\r\n"
    "Geometry Writer Failed\r\n"
    "Error Processing Geometry\r\n"
    "\r\n"
    "Computations Summary\r\n"
    "\r\n"
    "Computation Task\tTime(hh:mm:ss)\r\n"
    "Completing Geometry, Flow and Plan\t       4\r\n"
    "Complete Process\t       4\r\n"
)
NO_PROJECTION_CAUSE = (
    "Error: No projection set, so HEC-RAS cannot reproject these DSS rasters. "
    'Under RAS Mapper, go to "Tools"->"Set Projection for Project"'
)


def _write_partial_plan_hdf(path: Path, messages: str) -> None:
    """Write the plan HDF Ras.exe leaves after a preprocessing failure."""
    text = messages.encode("utf-8")
    with h5py.File(path, "w") as hdf:
        hdf.create_dataset(
            "Results/Summary/Compute Messages (text)",
            data=np.array([text], dtype=f"S{len(text)}"),
        )


def _compute(tmp_path, monkeypatch, launch_hook, *, verify):
    monkeypatch.setattr(
        harness.RasTcu,
        "status",
        staticmethod(lambda **kwargs: harness.TcuStatus(True, "test", None, None, "simulated-accepted")),
    )
    source = tmp_path / "source"
    harness._write_project(source)
    executable = harness._make_executable(tmp_path, harness.RELEASE_702)
    ras_obj = harness._ComputeRas(source, executable, "7.0.2")
    harness._patch_compute_route(monkeypatch)
    module = harness.rascmdr_module
    launch = module.subprocess.Popen

    def writing_launch(argv, **kwargs):
        launch_hook(Path(kwargs["cwd"]))
        return launch(argv, **kwargs)

    monkeypatch.setattr(module.subprocess, "Popen", writing_launch)
    return RasCmdr.compute_plan("03", ras_object=ras_obj, force_rerun=True, verify=verify)


@pytest.mark.parametrize("verify", [False, True])
def test_preprocessing_failure_reports_hec_ras_cause(tmp_path, monkeypatch, verify):
    def partial_hdf(cwd: Path) -> None:
        _write_partial_plan_hdf(cwd / "Demo.p03.hdf", NO_PROJECTION_MESSAGES)

    result = _compute(tmp_path, monkeypatch, partial_hdf, verify=verify)

    assert not result.success
    if verify:
        assert result.completion_verified is False
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_preprocessing_failed"
    assert details["failure_type"] == "HecRasPreprocessingError"
    assert details["superseded_failure_stage"] == "result_completion"
    assert details["preprocess_errors"] == [
        NO_PROJECTION_CAUSE,
        "Error processing Precipitation data, exiting...",
        "Error processing event conditions",
    ]
    assert NO_PROJECTION_CAUSE in result.failure_reason
    assert "terminal_messages" not in details


def test_preprocessing_failure_found_in_text_report(tmp_path, monkeypatch):
    def unreadable_hdf_and_text_report(cwd: Path) -> None:
        (cwd / "Demo.p03.hdf").write_bytes(b"not an HDF5 file")
        (cwd / "Demo.p03.computeMsgs.txt").write_text(NO_TERRAIN_MESSAGES, encoding="utf-8")

    result = _compute(tmp_path, monkeypatch, unreadable_hdf_and_text_report, verify=True)

    assert not result.success
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_preprocessing_failed"
    assert details["preprocess_errors"][0].startswith("Area1: Cannot recompute 2D property tables")
    assert "Terrain file(s) are missing" in result.failure_reason


def test_record_preprocess_failure_keeps_an_earlier_detail(tmp_path, monkeypatch):
    # A failure stage set earlier (for example unconfirmed solver quiescence)
    # keeps its detail; the HEC-RAS cause is appended to it.
    folder = tmp_path / "project"
    folder.mkdir()
    _write_partial_plan_hdf(folder / "Demo.p03.hdf", NO_PROJECTION_MESSAGES)

    class _Project:
        project_folder = folder
        project_name = "Demo"

    details = {"failure_detail": "Could not confirm exact-plan solver quiescence"}
    lines = RasCmdr._record_preprocess_failure(_Project(), "03", 0.0, details)

    assert lines[0] == NO_PROJECTION_CAUSE
    assert details["failure_detail"].startswith("Could not confirm exact-plan solver quiescence; ")
    assert NO_PROJECTION_CAUSE in details["failure_detail"]


@pytest.mark.parametrize(
    "messages, code, first",
    [
        (NO_PROJECTION_MESSAGES, "hec_ras_event_conditions_failed", NO_PROJECTION_CAUSE),
        (
            NO_TERRAIN_MESSAGES,
            "hec_ras_geometry_processing_failed",
            "Area1: Cannot recompute 2D property tables because: Terrain file(s) are missing.",
        ),
    ],
    ids=["no_projection", "no_terrain"],
)
def test_parser_extracts_preprocessing_cause(messages, code, first):
    # The footer still holds a Complete Process record.
    assert ResultsParser.parse_compute_messages(messages)["completed"] is True
    failure = ResultsParser.preprocessing_failure(messages)
    assert failure["reason_code"] == code
    assert failure["messages"][0] == first


EDGE_LINE_WARNING = (
    "The generated edge lines have self intersections, the interpolation surface may "
    "not generate correctly because of this. See the points in the error layer."
)
WRITE_ATTRIBUTE_WARNING = (
    "WRITE ATTR ERROR: ERROR: Geometry/Pipe Networks not found in WriteAttributePreCheck"
)
BRIDGE_CURVE_WARNING = "*****  Error!  Extrapolated above/beyond 2D Bridge Rating Curve*****"
COUPLING_WARNING = "16DEC2026 02:44:30 1D/2D Flow error 0.25 River Reach 1234.5"
KNOWN_WARNINGS = {
    "edge_line": EDGE_LINE_WARNING,
    "write_attribute": WRITE_ATTRIBUTE_WARNING,
    "bridge_curve": BRIDGE_CURVE_WARNING,
    "coupling_residual": COUPLING_WARNING,
}


@pytest.mark.parametrize("warning", KNOWN_WARNINGS.values(), ids=KNOWN_WARNINGS.keys())
def test_known_warning_is_not_reported_as_a_preprocessing_cause(warning):
    # Same lines as without the warning: the real cause on the other lines is kept.
    expected = ResultsParser.preprocessing_failure(NO_PROJECTION_MESSAGES)
    cause = NO_PROJECTION_CAUSE + "\r\n"
    for mixed in (
        NO_PROJECTION_MESSAGES.replace(cause, f"{warning}\r\n{cause}"),
        NO_PROJECTION_MESSAGES.replace(cause, f"{cause}{warning}\r\n"),
    ):
        assert warning in mixed
        assert ResultsParser.preprocessing_failure(mixed) == expected
    # A known warning alone is not a preprocessing failure.
    assert ResultsParser.preprocessing_failure(f"{warning}\r\nComplete Process\t 13\r\n") is None


def test_every_classified_warning_has_a_preprocessing_sample():
    for pattern in ResultsParser.CLASSIFIED_WARNING_PATTERNS.values():
        assert any(re.fullmatch(pattern, w, re.IGNORECASE) for w in KNOWN_WARNINGS.values())


@pytest.mark.parametrize(
    "line",
    [
        "*****  Error!  Could not open bridge table*****",
        WRITE_ATTRIBUTE_WARNING + "; Geometry Writer Failed",
    ],
    ids=["other_banner", "failure_on_the_same_line"],
)
def test_line_that_only_resembles_a_known_warning_is_reported(line):
    messages = f"{line}\r\nError Processing Geometry\r\n"
    failure = ResultsParser.preprocessing_failure(messages)
    assert failure["messages"] == [line, "Error Processing Geometry"]


def test_parser_ignores_completed_and_terminated_runs():
    completed = (
        "Plan: 'Error Study' (Demo.p03)\r\n"
        "Writing Event Conditions ...\r\n"
        "Completed Writing Event Conditions\r\n"
        "Overall Volume Accounting Error as percentage:            0.0100\r\n"
        "Complete Process\t      13\r\n"
    )
    assert ResultsParser.preprocessing_failure(completed) is None
    assert ResultsParser.preprocessing_failure("") is None
    assert ResultsParser.preprocessing_failure(
        "Unsteady Flow Simulation Terminated\r\nComplete Process\t 13\r\n"
    ) is None
