"""HEC-RAS data-errors reports reach the caller.

When HEC-RAS rejects model data it writes ``<project>.p##.data_errors.txt``
and nothing else explains the failure: the compute messages are silent and
ras-commander used to report only "products incomplete" or a verification
failure. A bridge with ``BC Use User HTab Curves= -1`` and no user curve (the
block earlier ``GeomBridge.set_htab`` releases wrote by default) triggers
this on HEC-RAS 7.0.2 with the Bridge Hydraulics example.

The native tests need Windows, HEC-RAS 7.0.2 and
``RAS_COMMANDER_RUN_HECRAS_INTEGRATION=1``.
"""

from __future__ import annotations

import os
import platform
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ras_commander._data_errors import parse_data_errors, read_data_errors
from ras_commander.RasCmdr import RasCmdr

HECRAS_INTEGRATION_ENV = "RAS_COMMANDER_RUN_HECRAS_INTEGRATION"
HECRAS_702 = Path(r"C:\Program Files (x86)\HEC\HEC-RAS\7.0.2\Ras.exe")

# Verbatim report written by HEC-RAS 7.0.2 (beaver.p03.data_errors.txt).
NATIVE_REPORT = (
    'River: "Beaver Creek"   Reach: "Kentwood"   RS: 5.4      BR                 \r\n'
    " - user defined internal boundary curves are selected but there are less "
    "than 2 points in the freeflow curve.\r\n"
)
NATIVE_MESSAGE = (
    "user defined internal boundary curves are selected but there are less "
    "than 2 points in the freeflow curve"
)


def test_parse_groups_each_message_with_its_location():
    assert parse_data_errors(NATIVE_REPORT) == [
        'River: "Beaver Creek" Reach: "Kentwood" RS: 5.4 BR: ' + NATIVE_MESSAGE + "."
    ]


def test_parse_reads_an_undashed_message_indented_under_its_location():
    # HEC-RAS 7.0.2 report for a finite-volume plan whose upstream flow
    # hydrograph has no energy slope (JunctionHydraulics plan 04).
    text = (
        "Boundary at River: Split  Reach: Upper  RS: 101\n"
        "      Upstream flow hydrographs require an energy slope when "
        "computing with the finite volume methodology.\n"
    )
    assert parse_data_errors(text) == [
        "Boundary at River: Split Reach: Upper RS: 101: Upstream flow "
        "hydrographs require an energy slope when computing with the finite "
        "volume methodology."
    ]


def test_parse_keeps_several_messages_and_wrapped_lines():
    text = (
        "River: A Reach: B RS: 1 Culvert\n"
        " - Maximum Headwater is not set.\n"
        " - second problem that wraps\n"
        "   onto a second line.\n"
        "Storage Area: Pond\n"
        " - third.\n"
    )
    assert parse_data_errors(text) == [
        "River: A Reach: B RS: 1 Culvert: Maximum Headwater is not set.",
        "River: A Reach: B RS: 1 Culvert: second problem that wraps onto a second line.",
        "Storage Area: Pond: third.",
    ]


def test_stale_or_empty_report_is_ignored(tmp_path):
    report = tmp_path / "proj.p01.data_errors.txt"
    report.write_text(NATIVE_REPORT, encoding="utf-8")
    old = time.time() - 3600
    os.utime(report, (old, old))
    assert read_data_errors(tmp_path, "proj", "01", modified_after=time.time()) == (None, [])
    report.write_text("", encoding="utf-8")
    assert read_data_errors(tmp_path, "proj", "01") == (None, [])


def test_compute_plan_failure_records_data_errors(tmp_path, caplog):
    (tmp_path / "proj.p01.data_errors.txt").write_text(NATIVE_REPORT, encoding="utf-8")
    details = {"failure_detail": "Plan result verification failed"}
    compute_ras = SimpleNamespace(project_folder=tmp_path, project_name="proj")

    with caplog.at_level("ERROR"):
        messages = RasCmdr._record_data_errors(compute_ras, "1", time.time() - 5, details)

    assert messages and NATIVE_MESSAGE in messages[0]
    assert details["data_errors"] == messages
    assert details["failure_detail"].startswith("Plan result verification failed; HEC-RAS data errors: ")
    assert NATIVE_MESSAGE in details["failure_detail"]
    assert any(NATIVE_MESSAGE in record.getMessage() for record in caplog.records)


native = pytest.mark.skipif(
    platform.system() != "Windows"
    or os.environ.get(HECRAS_INTEGRATION_ENV) != "1"
    or not HECRAS_702.exists(),
    reason="Requires Windows, HEC-RAS 7.0.2, and explicit opt-in integration execution",
)


@pytest.fixture
def rejected_bridge_project(tmp_path):
    from ras_commander import RasExamples, init_ras_project

    project = Path(RasExamples.extract_project("Bridge Hydraulics", output_path=tmp_path))
    geometry = project / "beaver.g01"
    text = geometry.read_text(encoding="utf-8")
    assert text.count("BC Use User HTab Curves=0") == 1
    # The record earlier GeomBridge.set_htab releases wrote by default.
    geometry.write_text(
        text.replace("BC Use User HTab Curves=0", "BC Use User HTab Curves= -1"),
        encoding="utf-8",
    )
    ras = init_ras_project(project, "7.0.2")
    return ras, ras.plan_df["plan_number"].iloc[0]


@pytest.mark.integration
@pytest.mark.destructive_copy
@native
def test_geometry_preprocessor_reports_native_data_errors(rejected_bridge_project):
    from ras_commander.geom import GeomPreprocessor

    ras, plan = rejected_bridge_project
    result = GeomPreprocessor.run_geometry_preprocessor(plan, ras_object=ras, max_wait=300)

    assert not result.success
    assert result.data_errors_path is not None
    assert result.data_errors_path.name == f"beaver.p{plan}.data_errors.txt"
    assert any(NATIVE_MESSAGE in message for message in result.data_errors)
    assert result.error.startswith("HEC_RAS_DATA_ERRORS: ")
    assert NATIVE_MESSAGE in result.error
    assert NATIVE_MESSAGE in result.first_error_line


@pytest.mark.integration
@pytest.mark.destructive_copy
@native
def test_compute_plan_reports_native_data_errors(rejected_bridge_project):
    ras, plan = rejected_bridge_project
    result = RasCmdr.compute_plan(plan, ras_object=ras, max_runtime=600)

    # Default verify=False used to report this rejected run as a success.
    assert not result.success
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert any(NATIVE_MESSAGE in message for message in details["data_errors"])
    assert NATIVE_MESSAGE in details["failure_detail"]


def test_report_identity_from_before_launch_is_ignored(tmp_path):
    # Greptile #922: a report seconds old passed the modified_after check, so
    # a quick retry inherited the previous run's failure.
    from ras_commander._data_errors import data_errors_identity

    report = tmp_path / "proj.p01.data_errors.txt"
    report.write_text(NATIVE_REPORT, encoding="utf-8")
    prior = data_errors_identity(tmp_path, "proj", "01")
    start = time.time()
    assert prior is not None
    assert read_data_errors(
        tmp_path, "proj", "01", modified_after=start, prior_identity=prior
    ) == (None, [])

    # The run rewrites the report: it now explains this run.
    time.sleep(0.02)
    report.write_text(NATIVE_REPORT, encoding="utf-8")
    path, messages = read_data_errors(
        tmp_path, "proj", "01", modified_after=start, prior_identity=prior
    )
    assert path == report and NATIVE_MESSAGE in messages[0]
    assert data_errors_identity(tmp_path, "proj", "02") is None


def _compute_route(tmp_path, monkeypatch, *, run_writes_report):
    import test_702_plan_selection as harness

    monkeypatch.setattr(
        harness.RasTcu,
        "status",
        staticmethod(lambda **kwargs: harness.TcuStatus(True, "test", None, None, "simulated-accepted")),
    )
    source = tmp_path / "source"
    harness._write_project(source)
    # The previous attempt's report, written moments ago.
    (source / "Demo.p03.data_errors.txt").write_text(NATIVE_REPORT, encoding="utf-8")
    executable = harness._make_executable(tmp_path, harness.RELEASE_702)
    ras_obj = harness._ComputeRas(source, executable, "7.0.2")
    harness._patch_compute_route(monkeypatch)
    if run_writes_report:
        rascmdr_module = harness.rascmdr_module
        launch = rascmdr_module.subprocess.Popen

        def rewriting_launch(argv, **kwargs):
            time.sleep(0.02)
            (Path(kwargs["cwd"]) / "Demo.p03.data_errors.txt").write_text(
                NATIVE_REPORT, encoding="utf-8"
            )
            return launch(argv, **kwargs)

        monkeypatch.setattr(rascmdr_module.subprocess, "Popen", rewriting_launch)
    return RasCmdr.compute_plan("03", ras_object=ras_obj, force_rerun=True)


def test_compute_plan_retry_does_not_inherit_previous_data_errors(tmp_path, monkeypatch):
    result = _compute_route(tmp_path, monkeypatch, run_writes_report=False)
    details = result.execution_details
    assert "data_errors" not in details
    assert details["failure_stage"] != "hec_ras_data_errors"


def test_compute_plan_reports_data_errors_this_run_wrote(tmp_path, monkeypatch):
    result = _compute_route(tmp_path, monkeypatch, run_writes_report=True)
    details = result.execution_details
    assert not result.success
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert any(NATIVE_MESSAGE in message for message in details["data_errors"])
