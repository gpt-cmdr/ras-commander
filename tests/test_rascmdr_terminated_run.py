"""An unsteady run HEC-RAS terminates early must not report success.

HEC-RAS 7.0.2 stops an unsteady run when a pipe network goes unstable. It
still writes a plan HDF whose compute messages end with the usual timing
footer (including a ``Complete Process`` record), and Ras.exe exits 0, so
``compute_plan`` with the default ``verify=False`` used to return
``SUCCESS (unverified)``. The messages below are verbatim from such a run
(DavisStormSystem p02, offset-crossing pipe fixture, unstable at node
N12-DMH010).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import h5py
import numpy as np
import pytest

import test_702_plan_selection as harness
from ras_commander.RasCmdr import RasCmdr

TERMINATED_MESSAGES = (
    "Plan: 'Full System ROM with Pump' (DavisStormSystem.p02)\r\n"
    "Simulation started at: 01Dec2026 06:05:32 PM\r\n"
    "\r\n"
    "10JAN2000 13:09:24 Davis\tNode\t      1903\t   0.029\tN12-DMH010\r\n"
    "10JAN2000 13:09:36 Davis\tNode\t      1903\t   0.027\tN12-DMH010\r\n"
    " \r\n"
    " Pipe Flow Solution went unstable in system: Davis\r\n"
    "\r\n"
    "Overall Volume Accounting Error in Acre Feet:           0.05949\r\n"
    "Overall Volume Accounting Error as percentage:            0.4311\r\n"
    'Please review "Computational Log File" output for volume accounting details\r\n'
    "\r\n"
    "Writing Results to DSS\r\n"
    "Unsteady Flow Simulation Terminated\r\n"
    "\r\n"
    "Computations Summary\r\n"
    "\r\n"
    "Computation Task\tTime(hh:mm:ss)\r\n"
    "Completing Geometry, Flow and Plan\t       9\r\n"
    "Preprocessing Geometry\t<1\r\n"
    "Unsteady Flow Computations\t       3\r\n"
    "Complete Process\t      13\r\n"
)
COMPLETED_MESSAGES = (
    "Plan: 'Demo' (Demo.p03)\r\n"
    "Overall Volume Accounting Error as percentage:            0.0100\r\n"
    "\r\n"
    "Computations Summary\r\n"
    "Complete Process\t      13\r\n"
)


def _write_plan_hdf(path: Path, messages: str) -> None:
    text = messages.encode("utf-8")
    with h5py.File(path, "w") as hdf:
        hdf.create_dataset(
            "Results/Summary/Compute Messages (text)",
            data=np.array([text], dtype=f"S{len(text)}"),
        )
        hdf.create_group("Plan Data/Plan Information")


def _compute(tmp_path, monkeypatch, *, run_messages=None, stale_messages=None, launch_hook=None):
    monkeypatch.setattr(
        harness.RasTcu,
        "status",
        staticmethod(lambda **kwargs: harness.TcuStatus(True, "test", None, None, "simulated-accepted")),
    )
    source = tmp_path / "source"
    harness._write_project(source)
    if stale_messages is not None:
        stale = source / "Demo.p03.hdf"
        _write_plan_hdf(stale, stale_messages)
        old = time.time() - 3600
        os.utime(stale, (old, old))
    executable = harness._make_executable(tmp_path, harness.RELEASE_702)
    ras_obj = harness._ComputeRas(source, executable, "7.0.2")
    harness._patch_compute_route(monkeypatch)
    if run_messages is not None:
        def launch_hook(cwd: Path) -> None:
            _write_plan_hdf(cwd / "Demo.p03.hdf", run_messages)

    if launch_hook is not None:
        module = harness.rascmdr_module
        launch = module.subprocess.Popen

        def writing_launch(argv, **kwargs):
            launch_hook(Path(kwargs["cwd"]))
            return launch(argv, **kwargs)

        monkeypatch.setattr(module.subprocess, "Popen", writing_launch)
    return RasCmdr.compute_plan("03", ras_object=ras_obj, force_rerun=True)


def test_terminated_unstable_run_is_not_success(tmp_path, monkeypatch):
    result = _compute(tmp_path, monkeypatch, run_messages=TERMINATED_MESSAGES)

    assert not result.success
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_simulation_terminated"
    assert details["failure_type"] == "HecRasSimulationTerminated"
    assert details["terminal_messages"] == [
        "Pipe Flow Solution went unstable in system: Davis",
        "Unsteady Flow Simulation Terminated",
    ]
    assert "Pipe Flow Solution went unstable" in details["failure_detail"]


def test_completed_run_is_not_flagged(tmp_path, monkeypatch):
    result = _compute(tmp_path, monkeypatch, run_messages=COMPLETED_MESSAGES)

    details = result.execution_details
    assert "terminal_messages" not in details
    assert details["failure_stage"] != "hec_ras_simulation_terminated"


def test_stale_terminated_messages_do_not_fail_a_new_run(tmp_path, monkeypatch):
    # The HDF left by an earlier terminated run is not rewritten by this one.
    result = _compute(tmp_path, monkeypatch, stale_messages=TERMINATED_MESSAGES)

    details = result.execution_details
    assert "terminal_messages" not in details
    assert details["failure_stage"] != "hec_ras_simulation_terminated"


@pytest.mark.parametrize("messages", [TERMINATED_MESSAGES])
def test_parser_classifies_the_native_termination_records(messages):
    from ras_commander.results.ResultsParser import ResultsParser

    parsed = ResultsParser.parse_compute_messages(messages)
    # The footer still holds a Complete Process record, which is why a
    # completion check alone accepted this run.
    assert parsed["completed"] is True
    assert [d["reason_code"] for d in parsed["diagnostics"] if d["severity"] == "error"] == [
        "hec_ras_pipe_solution_unstable",
        "hec_ras_unsteady_simulation_terminated",
    ]



def test_terminated_run_with_unreadable_hdf_falls_back_to_text_messages(tmp_path, monkeypatch):
    # CodeRabbit #924: an HDF read failure ended the reader before the
    # compute-message text files were checked, so a terminated run whose
    # fresh HDF could not be read returned success.
    def unreadable_hdf_and_text_report(cwd: Path) -> None:
        (cwd / "Demo.p03.hdf").write_bytes(b"not an HDF5 file")
        (cwd / "Demo.p03.computeMsgs.txt").write_text(TERMINATED_MESSAGES, encoding="utf-8")

    result = _compute(tmp_path, monkeypatch, launch_hook=unreadable_hdf_and_text_report)

    assert not result.success
    details = result.execution_details
    # The incomplete-HDF check (#903) also fails this run; HEC-RAS's own
    # termination record is the more specific diagnosis and becomes the stage.
    assert details["failure_stage"] == "hec_ras_simulation_terminated"
    assert details["superseded_failure_stage"] == "result_completion"
    assert details["terminal_messages"] == [
        "Pipe Flow Solution went unstable in system: Davis",
        "Unsteady Flow Simulation Terminated",
    ]
