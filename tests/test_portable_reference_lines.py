"""2D reference lines through the portable executor entry point.

Offline: a scripted engine writes the HDF layouts that HEC-RAS 7.0.2 leaves
under Wine, and a scripted RAS Mapper worker writes the repair. Everything
between them (request, runtime copy, recovery gate, relaunch, receipt) is the
real code. No test runs HEC-RAS or Wine.
"""

import json
import os
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander import (
    ComputeResult,
    RasCmdr,
    RasProcess,
    _landcover_native,
    _native_helper,
)
from ras_commander.geom import _preprocess_engine
from ras_commander.geom import _reference_line_connectivity as rlc
from ras_commander.remote import PortableExecution, RasExecutionRequest, execute_request

pytestmark = pytest.mark.offline_evidence

EXE = r"C:\Program Files (x86)\HEC\HEC-RAS\{}\Ras.exe"
SOLVER_FAILURE = "HDF_ERROR trying to use HDF output file\nSubroutine READ_UN_HDF_REF_PROF2\n"
GEOMETRY_TEXT = (
    "Geom Title=sample\n"
    "Reference Line Name=Transect\n"
    "Reference Line Storage Area=Area1\n"
    "Reference Line Start Position= 1 , 2 \n"
    "Reference Line Middle Position= 2 , 3 \n"
    "Reference Line End Position= 3 , 4 \n"
    "Reference Line Arc= 2 \n"
    "               1               2               3               4\n"
    "Reference Line Text Position= 1.79769313486232E+308 , 1.79769313486232E+308 \n"
)


def _geometry_hdf(path: Path, faces: bool) -> None:
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_("HEC-RAS 7.0.2 October 2026")
        group = hdf.create_group(rlc.REFERENCE_LINES_GROUP)
        group["Attributes"] = np.array(
            [(b"Transect", b"Area1")], dtype=[("Name", "S32"), ("SA-2D", "S16")]
        )
        group["Polyline Info"] = [[0, 2, 0, 1]]
        group["Polyline Points"] = [[1.0, 2.0], [3.0, 4.0]]
        if faces:
            _add_faces(group)


def _add_faces(group) -> None:
    group["Internal Faces"] = np.array(
        [(0, 20)], dtype=[("Reference Line ID", "<i4"), ("Face Index", "<i4")]
    )


def _bundle(tmp_path: Path, version: str = "7.0.2", geometry: str = GEOMETRY_TEXT) -> Path:
    bundle = tmp_path / "bundle"
    source = bundle / "input"
    source.mkdir(parents=True)
    (source / "sample.prj").write_text("Proj Title=sample\nCurrent Plan=p01\nPlan File=p01\n")
    (source / "sample.p01").write_text("Plan Title=x\nGeom File=g01\nFlow File=u01\n")
    (source / "sample.u01").write_text("Flow Title=x\n")
    (source / "sample.g01").write_text(geometry)
    # The trigger: a geometry text edited after its geometry HDF was written.
    _geometry_hdf(source / "sample.g01.hdf", faces=False)
    os.utime(source / "sample.g01.hdf", (1_700_000_000, 1_700_000_000))
    os.utime(source / "sample.g01", (1_700_000_100, 1_700_000_100))
    request = RasExecutionRequest.create(
        execution_id="sample-001",
        request_directory=bundle,
        source_project_path="input/sample.prj",
        plan_number="01",
        output_directory="output/sample-001",
        ras_executable=EXE.format(version),
        container_identity="example.org/ras@sha256:" + "a" * 64,
        preprocess_policy="rebuild",
        timeout_seconds=60,
    )
    return request.write(bundle / "request.json")


@pytest.fixture
def engine(monkeypatch):
    """Script the engine and the RAS Mapper worker; record what each one saw."""
    state = {"attempts": [], "worker": 0, "worker_repairs": True}

    def initialize(self, project_folder, ras_exe_path, **kwargs):
        self.project_folder = Path(project_folder)
        self.project_name = "sample"
        self.prj_file = self.project_folder / "sample.prj"
        self.ras_exe_path = ras_exe_path
        self.initialized = True
        self.plan_df = pd.DataFrame(
            [{"plan_number": "01", "Flow Path": self.project_folder / "sample.u01"}]
        )

    def attempt(plan_number, **kwargs):
        project = kwargs["ras_object"].project_folder
        geometry, hdf = project / "sample.g01", project / "sample.g01.hdf"
        text_newer = geometry.stat().st_mtime_ns > hdf.stat().st_mtime_ns
        state["attempts"].append({"text_newer": text_newer, **kwargs})
        if text_newer:
            _geometry_hdf(hdf, faces=False)  # HEC-RAS rewrites it, without faces
        with h5py.File(hdf, "r") as handle:
            complete = "Internal Faces" in handle[rlc.REFERENCE_LINES_GROUP]
        with h5py.File(project / "sample.p01.hdf", "w") as handle:
            handle["Results/Summary/Compute Messages (text)"] = np.bytes_(
                "Complete Process" if complete else SOLVER_FAILURE
            )
        if complete:
            return ComputeResult(success=True, completion_verified=True)
        return ComputeResult(
            success=False,
            completion_verified=False,
            execution_details={
                "calculation_attempted": True,
                "solver_quiescence_confirmed": True,
                "failure_detail": "Plan result verification failed",
                "launch_details": {
                    "plan_number": plan_number,
                    "project_path": str(project / "sample.prj"),
                    "plan_path": str(project / "sample.p01"),
                },
            },
        )

    def worker(install, operation, arguments, **kwargs):
        assert operation == "complete_reference_lines"
        state["worker"] += 1
        if state["worker_repairs"]:
            with h5py.File(arguments["geometry_hdf_path"], "r+") as handle:
                _add_faces(handle[rlc.REFERENCE_LINES_GROUP])
        return {"completed": True}

    def no_native_geometry(*args, **kwargs):
        raise AssertionError("the test must not start an installed HEC-RAS")

    monkeypatch.setattr(RasProcess, "compute_geometry", no_native_geometry)
    monkeypatch.setattr(PortableExecution.RasPrj, "initialize", initialize)
    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setattr(_landcover_native, "run_rasmapper_request", worker)
    monkeypatch.setattr(
        _preprocess_engine, "ensure_geometry_not_in_use", lambda *a, **k: ["01"]
    )
    monkeypatch.setattr(
        rlc, "uses_guarded_wine_completion", lambda exe: Path(exe).parent.name == "7.0.2"
    )
    monkeypatch.setattr(
        PortableExecution,
        "validate_unsteady_results",
        lambda *a, **k: {"passed": True, "reason_codes": []},
    )
    # The executor's Windows Python is already inside Wine: run in process.
    monkeypatch.setattr(execute_request, "_is_linux", lambda: False)
    return state


def _execute(request: Path) -> tuple[int, dict]:
    code = execute_request.main(["execute-request", str(request)])
    receipt = request.parent / "output" / "sample-001" / "execution_receipt.json"
    return code, json.loads(receipt.read_text(encoding="utf-8"))


def test_executor_repairs_a_geometry_hdf_rewritten_during_the_run(tmp_path, engine):
    code, receipt = _execute(_bundle(tmp_path))

    assert code == 0 and receipt["success"] is True, receipt["error"]
    # The runtime copy keeps the newer text; after the repair the HDF is newer,
    # so the relaunch does not rewrite it again.
    assert [item["text_newer"] for item in engine["attempts"]] == [True, False]
    assert engine["worker"] == 1


def test_receipt_records_the_repair(tmp_path, engine):
    _, receipt = _execute(_bundle(tmp_path))

    evidence = receipt["compute_diagnostics"]["reference_lines"]
    assert evidence["two_d_lines_present"] is True
    assert evidence["recovery"]["relaunch_success"] is True
    assert evidence["recovery"]["geometry_verified"] is True


def test_receipt_keeps_the_reason_when_the_repair_fails(tmp_path, engine):
    engine["worker_repairs"] = False

    code, receipt = _execute(_bundle(tmp_path))

    assert code == 1 and receipt["success"] is False
    assert len(engine["attempts"]) == 1
    assert "Plan result verification failed" in receipt["error"]
    assert rlc.WINE_GUIDANCE in receipt["error"]
    recovery = receipt["compute_diagnostics"]["reference_lines"]["recovery"]
    assert recovery["relaunched"] is False


def test_preflight_warning_is_recorded_and_does_not_stop_the_run(
    tmp_path, engine, monkeypatch
):
    monkeypatch.setattr(rlc, "reference_line_runtime_warning", lambda exe: f"warn {exe}")

    code, receipt = _execute(_bundle(tmp_path))

    assert code == 0
    warning = receipt["compute_diagnostics"]["reference_lines"]["warning"]
    assert warning == "warn " + EXE.format("7.0.2")


def test_no_preflight_warning_without_2d_reference_lines(tmp_path, engine, monkeypatch):
    monkeypatch.setattr(rlc, "reference_line_runtime_warning", lambda exe: "warn")

    _, receipt = _execute(_bundle(tmp_path, geometry="Geom Title=sample\n"))

    evidence = receipt["compute_diagnostics"]["reference_lines"]
    assert evidence["two_d_lines_present"] is False and evidence["warning"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows Python runs the Wine executor")
@pytest.mark.parametrize(
    ("version", "wine", "clr", "gdal", "expected"),
    [
        ("7.0.2", True, True, True, None),
        ("7.0.2", True, False, True, "lacks Python.NET."),
        ("7.0.2", True, True, False, "lacks the RasMapper GDAL bridge."),
        ("7.0.1", True, True, True, "7.0.2 only, not 7.0.1"),
        ("6.6", True, False, False, None),
        ("7.0.1", False, False, False, None),
    ],
)
def test_runtime_warning_names_what_the_wine_runtime_lacks(
    monkeypatch, version, wine, clr, gdal, expected
):
    import importlib.util
    import sys

    monkeypatch.setattr(_native_helper, "_is_wine_helper_runtime", lambda: wine)
    monkeypatch.setattr(
        "ras_commander._gdal_runtime.python_gdal_bridge_is_usable", lambda: gdal
    )
    monkeypatch.delitem(sys.modules, "clr", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if clr else None)

    warning = rlc.reference_line_runtime_warning(EXE.format(version))

    assert warning is None if expected is None else expected in warning
