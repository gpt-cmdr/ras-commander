"""HEC-RAS 7.0.x reference-line face connectivity: detection and relaunch gate.

A HEC-RAS 7.0.1 or 7.0.2 plan computation that imports new or changed 2D
reference lines writes ``Geometry/Reference Lines/Internal Cells`` but not
``Internal Faces``. The solver then stops in ``READ_UN_HDF_REF_PROF2``.
``RasCmdr.compute_plan`` asks HEC-RAS (RasProcess CompleteGeometry) to complete
the geometry and relaunches once. These offline tests reproduce the observed
HDF layouts and pin the gate. ``test_reference_line_connectivity_real.py``
runs the full path in HEC-RAS 7.0.2.
"""

from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import ComputeResult, GeomReferenceFeatures, RasCmdr
from ras_commander.geom import _reference_line_connectivity as rlc

pytestmark = pytest.mark.offline_evidence

STEM = "Model"


def _write_geometry_hdf(
    path: Path,
    version: str = "HEC-RAS 7.0.2 October 2026",
    faces: bool = False,
    id_field: str = "Reference Line ID",
    areas=("Area1",),
):
    attrs_dtype = np.dtype([("Name", "S32"), ("SA-2D", "S16")])
    cells_dtype = np.dtype([(id_field, "<i4"), ("Cell Index", "<i4")])
    faces_dtype = np.dtype([(id_field, "<i4"), ("Face Index", "<i4")])
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(version)
        group = hdf.create_group(rlc.REFERENCE_LINES_GROUP)
        group["Attributes"] = np.array(
            [(f"RL_{i}".encode(), area.encode()) for i, area in enumerate(areas)],
            dtype=attrs_dtype,
        )
        group["Internal Cells"] = np.array(
            [(i, 10 + i) for i in range(len(areas))], dtype=cells_dtype
        )
        if faces:
            group["Internal Faces"] = np.array(
                [(i, 20 + i) for i in range(len(areas))], dtype=faces_dtype
            )
    return path


def _write_plan_hdf(path: Path, message: str):
    with h5py.File(path, "w") as hdf:
        hdf["Results/Summary/Compute Messages (text)"] = np.bytes_(message)
    return path


SOLVER_FAILURE = (
    "HDF_ERROR trying to use HDF output file\n"
    "Subroutine READ_UN_HDF_REF_PROF2\n"
    "Error starting unsteady simulation - Stopping compute process\n"
)


def test_702_layout_without_internal_faces_needs_native_completion(tmp_path):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf")
    status = GeomReferenceFeatures.get_reference_line_connectivity(geom)
    assert status["two_d_line_names"] == ["RL_0"]
    assert status["has_internal_cells"] is True
    assert status["has_internal_faces"] is False
    assert status["needs_native_completion"] is True
    assert rlc.is_hec_ras_7_file(status)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"faces": True},  # 7.x after native completion
        {"faces": True, "id_field": "BC Line ID", "version": "HEC-RAS 6.3 August 2022"},
        {"areas": ("",)},  # 1D reference line: no 2D face table expected
    ],
)
def test_complete_or_non_2d_layouts_need_nothing(tmp_path, kwargs):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf", **kwargs)
    status = GeomReferenceFeatures.get_reference_line_connectivity(geom)
    assert status["needs_native_completion"] is False


def test_6x_face_table_reports_lines_by_bc_line_id(tmp_path):
    geom = _write_geometry_hdf(
        tmp_path / f"{STEM}.g01.hdf",
        version="HEC-RAS 6.3 August 2022",
        faces=True,
        id_field="BC Line ID",
        areas=("Area1", "Area1"),
    )
    status = rlc.reference_line_connectivity(geom)
    assert status["lines_with_faces"] == ["RL_0", "RL_1"]
    assert not rlc.is_hec_ras_7_file(status)


def test_completion_is_not_requested_for_complete_geometry(tmp_path, monkeypatch):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf", faces=True)
    from ras_commander import RasProcess

    def fail(*args, **kwargs):
        raise AssertionError("native completion must not run")

    monkeypatch.setattr(RasProcess, "compute_geometry", fail)
    report = GeomReferenceFeatures.complete_reference_line_connectivity(geom)
    assert report["attempted"] is False and report["success"] is True


def test_completion_success_requires_internal_faces_afterwards(tmp_path, monkeypatch):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf")
    from ras_commander import RasProcess

    monkeypatch.setattr(
        RasProcess, "compute_geometry", lambda *a, **k: {"success": True, "error": None}
    )
    report = GeomReferenceFeatures.complete_reference_line_connectivity(geom)
    assert report["attempted"] is True
    assert report["native_success"] is True
    # HEC-RAS reported success but the dataset is still absent.
    assert report["success"] is False


def test_compute_messages_signature_in_plan_hdf(tmp_path):
    _write_plan_hdf(tmp_path / f"{STEM}.p01.hdf", SOLVER_FAILURE)
    assert rlc.compute_messages_report_failure(tmp_path, STEM, "01")
    _write_plan_hdf(tmp_path / f"{STEM}.p02.hdf", "Finished Unsteady Flow Simulation")
    assert not rlc.compute_messages_report_failure(tmp_path, STEM, "02")


# --- RasCmdr gate ---------------------------------------------------------------


def _failed_attempt(tmp_path, **overrides):
    details = {
        "calculation_attempted": True,
        "solver_quiescence_confirmed": True,
        "failure_stage": "result_verification",
        "failure_type": "RuntimeError",
        "failure_detail": "Plan result verification failed",
        "launch_details": {
            "plan_number": "01",
            "project_path": str(tmp_path / f"{STEM}.prj"),
            "plan_path": str(tmp_path / f"{STEM}.p01"),
        },
    }
    details.update(overrides)
    return ComputeResult(success=False, completion_verified=False, execution_details=details)


@pytest.fixture
def failed_project(tmp_path):
    (tmp_path / f"{STEM}.p01").write_text("Plan Title=x\nGeom File=g01\nFlow File=u01\n")
    _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf")
    _write_plan_hdf(tmp_path / f"{STEM}.p01.hdf", SOLVER_FAILURE)
    return tmp_path


class _Project:
    ras_exe_path = "Ras.exe"
    prj_file = "Model.prj"


def _patch_completion(monkeypatch, geom_path, write_faces=True):
    calls = []

    def complete(geom_hdf, ras_object=None, **kwargs):
        calls.append(Path(geom_hdf))
        if write_faces:
            _write_geometry_hdf(Path(geom_hdf), faces=True)
        after = rlc.reference_line_connectivity(geom_hdf)
        return {
            "attempted": True,
            "success": not after["needs_native_completion"],
            "native_success": write_faces,
            "after": after,
        }

    monkeypatch.setattr(rlc, "complete_reference_line_connectivity", complete)
    return calls


def test_compute_plan_completes_natively_and_relaunches_once(failed_project, monkeypatch):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append((plan_number, kwargs))
        if len(attempts) == 1:
            return _failed_attempt(failed_project)
        return ComputeResult(
            success=True, completion_verified=True, execution_details={"launch": 2}
        )

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project(), verify=True, clear_geompre=True)

    assert result.success is True
    assert len(attempts) == 2 and len(calls) == 1
    relaunch = attempts[1][1]
    assert relaunch["dest_folder"] is None
    assert relaunch["clear_geompre"] is False and relaunch["force_geompre"] is False
    assert relaunch["force_rerun"] is True and relaunch["verify"] is True
    record = result.execution_details["reference_line_connectivity"]
    assert record["relaunched"] is True and record["relaunch_success"] is True
    assert record["first_attempt"]["failure_stage"] == "result_verification"
    assert record["geometry_after_relaunch"]["has_internal_faces"] is True


@pytest.mark.parametrize(
    "scenario",
    ["other_failure_message", "unconfirmed_quiescence", "faces_present", "hec_ras_6"],
)
def test_compute_plan_leaves_other_failures_unchanged(failed_project, monkeypatch, scenario):
    overrides = {}
    if scenario == "other_failure_message":
        _write_plan_hdf(failed_project / f"{STEM}.p01.hdf", "Error: other")
    elif scenario == "unconfirmed_quiescence":
        overrides["solver_quiescence_confirmed"] = False
    elif scenario == "faces_present":
        _write_geometry_hdf(failed_project / f"{STEM}.g01.hdf", faces=True)
    else:
        _write_geometry_hdf(
            failed_project / f"{STEM}.g01.hdf", version="HEC-RAS 6.6 September 2024"
        )
    first = _failed_attempt(failed_project, **overrides)
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return first

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result is first
    assert attempts == ["01"] and calls == []


def test_failed_native_completion_does_not_relaunch(failed_project, monkeypatch):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return _failed_attempt(failed_project)

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf", write_faces=False)

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is False
    assert attempts == ["01"]
    record = result.execution_details["reference_line_connectivity"]
    assert record["relaunched"] is False
    assert record["native_completion"]["success"] is False
    assert result.execution_details["failure_stage"] == "result_verification"


def test_rust_engine_failures_are_not_retried(monkeypatch):
    first = ComputeResult(success=False)
    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(lambda *a, **k: first))

    def fail(*args, **kwargs):
        raise AssertionError("no reference-line check for the Rust engine")

    monkeypatch.setattr(RasCmdr, "_retry_after_reference_line_completion", staticmethod(fail))
    assert RasCmdr.compute_plan("01", engine="rust") is first
    assert RasCmdr.compute_plan("01", preprocess_engine="rust") is first
