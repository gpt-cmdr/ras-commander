"""HEC-RAS 7.0.x reference-line face connectivity: detection and relaunch gate.

A HEC-RAS 7.0.1 or 7.0.2 plan computation that imports new or changed 2D
reference lines writes ``Geometry/Reference Lines/Internal Cells`` but not
``Internal Faces``. The solver then stops in ``READ_UN_HDF_REF_PROF2``.
``RasCmdr.compute_plan`` asks HEC-RAS (RasProcess CompleteGeometry) to complete
the geometry and relaunches once. These offline tests reproduce the observed
HDF layouts and pin the gate. ``test_reference_line_connectivity_real.py``
runs the full path in HEC-RAS 7.0.2.
"""

import sys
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


@pytest.fixture(autouse=True)
def _no_active_sibling_plans(monkeypatch):
    """The stub project has no process inventory; treat the geometry as idle."""
    from ras_commander.geom import _preprocess_engine

    calls = []
    monkeypatch.setattr(
        _preprocess_engine,
        "ensure_geometry_not_in_use",
        lambda ras_obj, geometry_number, plan_number: calls.append(
            (geometry_number, plan_number)
        )
        or [plan_number],
    )
    return calls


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


# --- Optional dependency missing for native completion ---------------------------


def test_completion_reports_missing_optional_dependency(tmp_path, monkeypatch):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf")
    # A None entry makes ``from ..RasProcess import RasProcess`` raise ImportError,
    # as a missing rasterio/scipy does under the [compute] extra.
    monkeypatch.setitem(sys.modules, "ras_commander.RasProcess", None)
    report = rlc.complete_reference_line_connectivity(geom)
    assert report["attempted"] is True
    assert report["success"] is False and report["native_success"] is False
    assert "ras-commander[full]" in report["native_error"]


def test_compute_plan_returns_failure_when_completion_cannot_import(
    failed_project, monkeypatch
):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return _failed_attempt(failed_project)

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setitem(sys.modules, "ras_commander.RasProcess", None)

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is False
    assert attempts == ["01"]
    record = result.execution_details["reference_line_connectivity"]
    assert record["failure_form"] == "internal_faces_missing"
    assert "ras-commander[full]" in record["native_completion"]["native_error"]
    assert "local NTFS" in result.execution_details["failure_detail"]


# --- Geometry HDF not created (mapped network drive) -----------------------------

GEOM_TEXT_WITH_REFLINE = (
    "Geom Title=x\n"
    "Reference Line Name=RL_0\n"
    "Reference Line Storage Area=Area1\n"
    "Reference Line Start Position= 0 , 0\n"
    "Reference Line End Position= 10 , 0\n"
)


def _create_failure_log(geom_name: str) -> str:
    # Shape of HEC-RAS 7.0.2 console output captured in _compute_p##.log.
    return (
        "HDF5-DIAG: Error detected in HDF5 (1.10.6) thread 1:\n"
        "  #000: H5F.c line 444 in H5Fcreate(): unable to create file\n"
        "  #001: H5Fint.c line 1509 in H5F_open(): unable to open file: time = x\n"
        f", name = 'H:\\Testing\\run\\{geom_name}', tent_flags = 13\n"
        "  #003: H5FDsec2.c line 346 in H5FD_sec2_open(): unable to open file: "
        f"name = 'H:\\Testing\\run\\{geom_name}', errno = 13, "
        "error message = 'Permission denied', flags = 13, o_flags = 302\n"
    )


def _write_versioned_plan_hdf(path: Path, message: str, version: str):
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(version)
        hdf["Results/Summary/Compute Messages (text)"] = np.bytes_(message)
    return path


@pytest.fixture
def uncreated_project(tmp_path):
    (tmp_path / f"{STEM}.p01").write_text("Plan Title=x\nGeom File=g01\nFlow File=u01\n")
    (tmp_path / f"{STEM}.g01").write_text(GEOM_TEXT_WITH_REFLINE)
    _write_versioned_plan_hdf(
        tmp_path / f"{STEM}.p01.hdf", SOLVER_FAILURE, "HEC-RAS 7.0.2 October 2026"
    )
    (tmp_path / "_compute_p01.log").write_text(_create_failure_log(f"{STEM}.g01.hdf"))
    return tmp_path


def test_create_failure_diagnostic_must_name_the_geometry_hdf(tmp_path):
    log = tmp_path / "_compute_p01.log"
    log.write_text(_create_failure_log(f"{STEM}.g01.hdf"))
    found = rlc.geometry_hdf_create_failure(log, tmp_path / f"{STEM}.g01.hdf")
    assert found is not None and f"{STEM}.g01.hdf" in found
    assert rlc.geometry_hdf_create_failure(log, tmp_path / f"{STEM}.g02.hdf") is None
    assert rlc.geometry_hdf_create_failure(tmp_path / "absent.log", tmp_path / "x.hdf") is None


def test_geometry_text_reference_line_detection(tmp_path):
    with_line = tmp_path / "a.g01"
    with_line.write_text(GEOM_TEXT_WITH_REFLINE)
    without = tmp_path / "b.g01"
    without.write_text("Geom Title=x\nReference Line Storage Area=\n")
    assert rlc.geometry_text_has_2d_reference_lines(with_line)
    assert not rlc.geometry_text_has_2d_reference_lines(without)


def test_uncreated_geometry_hdf_relaunches_once_without_native_completion(
    uncreated_project, monkeypatch
):
    attempts = []
    geom_hdf = uncreated_project / f"{STEM}.g01.hdf"

    def attempt(plan_number, **kwargs):
        attempts.append((plan_number, kwargs))
        if len(attempts) == 1:
            return _failed_attempt(uncreated_project)
        _write_geometry_hdf(geom_hdf, faces=True)  # HEC-RAS creates it on relaunch
        return ComputeResult(success=True, completion_verified=True, execution_details={})

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, geom_hdf)

    result = RasCmdr.compute_plan("01", ras_object=_Project(), clear_geompre=True)

    assert result.success is True
    assert len(attempts) == 2 and calls == []
    assert attempts[1][1]["clear_geompre"] is False
    record = result.execution_details["reference_line_connectivity"]
    assert record["failure_form"] == "geometry_hdf_not_created"
    assert "Permission denied" in record["geometry_hdf_create_failure"]
    assert record["native_completion"]["attempted"] is False
    assert record["relaunched"] is True and record["geometry_verified"] is True


@pytest.mark.parametrize("outcome", ["relaunch_fails", "file_still_missing"])
def test_uncreated_geometry_hdf_failed_recovery_points_to_local_ntfs(
    uncreated_project, monkeypatch, outcome
):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        if len(attempts) == 1 or outcome == "relaunch_fails":
            return _failed_attempt(uncreated_project)
        return ComputeResult(success=True, completion_verified=True, execution_details={})

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is False
    assert attempts == ["01", "01"]  # exactly one relaunch
    record = result.execution_details["reference_line_connectivity"]
    assert record["geometry_verified"] is False
    assert record["guidance"] == rlc.LOCAL_NTFS_GUIDANCE
    assert "local NTFS" in result.execution_details["failure_detail"]


@pytest.mark.parametrize(
    "scenario",
    [
        "no_create_diagnostic",
        "diagnostic_for_other_file",
        "no_console_log",
        "no_reference_lines_in_text",
        "hec_ras_6_plan_hdf",
        "other_solver_message",
    ],
)
def test_uncreated_geometry_hdf_gate_ignores_unrelated_failures(
    uncreated_project, monkeypatch, scenario
):
    log = uncreated_project / "_compute_p01.log"
    if scenario == "no_create_diagnostic":
        log.write_text("Error: unrelated failure\n")
    elif scenario == "diagnostic_for_other_file":
        log.write_text(_create_failure_log(f"{STEM}.p01.tmp.hdf"))
    elif scenario == "no_console_log":
        log.unlink()
    elif scenario == "no_reference_lines_in_text":
        (uncreated_project / f"{STEM}.g01").write_text("Geom Title=x\n")
    elif scenario == "hec_ras_6_plan_hdf":
        _write_versioned_plan_hdf(
            uncreated_project / f"{STEM}.p01.hdf", SOLVER_FAILURE, "HEC-RAS 6.6 September 2024"
        )
    else:
        _write_versioned_plan_hdf(
            uncreated_project / f"{STEM}.p01.hdf", "Error: other", "HEC-RAS 7.0.2 October 2026"
        )
    first = _failed_attempt(uncreated_project)
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return first

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result is first
    assert attempts == ["01"]


def test_geometry_hdf_state_and_release_wait(tmp_path):
    geom = tmp_path / f"{STEM}.g01.hdf"
    assert rlc.geometry_hdf_state(geom) == "absent"
    geom.write_bytes(b"not an hdf file")  # listed but cannot be opened
    assert rlc.geometry_hdf_state(geom) == "unreadable"
    assert rlc.wait_for_geometry_hdf_release(geom, timeout=0.2, interval=0.05) == "unreadable"
    _write_geometry_hdf(geom, faces=True)
    assert rlc.geometry_hdf_state(geom) == "present"


def test_delete_pending_geometry_hdf_is_treated_as_not_created(
    uncreated_project, monkeypatch
):
    # On a mapped drive the geometry HDF HEC-RAS failed to recreate can stay
    # listed for seconds while it cannot be opened (errno 13).
    geom_hdf = uncreated_project / f"{STEM}.g01.hdf"
    geom_hdf.write_bytes(b"delete pending")
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        if len(attempts) == 1:
            return _failed_attempt(uncreated_project)
        _write_geometry_hdf(geom_hdf, faces=True)
        return ComputeResult(success=True, completion_verified=True, execution_details={})

    def released(path, **kwargs):
        Path(path).unlink()
        return "absent"

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setattr(rlc, "wait_for_geometry_hdf_release", released)
    calls = _patch_completion(monkeypatch, geom_hdf)

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is True
    assert attempts == ["01", "01"] and calls == []
    record = result.execution_details["reference_line_connectivity"]
    assert record["failure_form"] == "geometry_hdf_not_created"
    assert record["geometry_hdf_state_before_relaunch"] == "absent"
    assert record["geometry_verified"] is True


# --- Review follow-ups -------------------------------------------------------------


def test_completion_readback_error_is_a_failed_report(tmp_path, monkeypatch):
    geom = _write_geometry_hdf(tmp_path / f"{STEM}.g01.hdf")
    from ras_commander import RasProcess

    def corrupting_completion(geom_hdf, **kwargs):
        Path(geom_hdf).write_bytes(b"left unreadable")
        return {"success": False, "error": "CompleteGeometry failed"}

    monkeypatch.setattr(RasProcess, "compute_geometry", corrupting_completion)
    report = rlc.complete_reference_line_connectivity(geom)
    assert report["success"] is False
    assert report["native_success"] is False
    assert report["native_error"] == "CompleteGeometry failed"
    assert report["after"] is None and report["readback_error"]


def test_compute_plan_returns_failure_when_completion_leaves_unreadable_hdf(
    failed_project, monkeypatch
):
    from ras_commander import RasProcess

    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return _failed_attempt(failed_project)

    def corrupting_completion(geom_hdf, **kwargs):
        Path(geom_hdf).write_bytes(b"left unreadable")
        return {"success": False, "error": "CompleteGeometry failed"}

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setattr(RasProcess, "compute_geometry", corrupting_completion)

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is False
    assert attempts == ["01"]
    completion = result.execution_details["reference_line_connectivity"]["native_completion"]
    assert completion["readback_error"]


def test_completion_is_skipped_while_a_sibling_plan_uses_the_geometry(
    failed_project, monkeypatch
):
    from ras_commander.geom import _preprocess_engine

    def in_use(ras_obj, geometry_number, plan_number):
        raise _preprocess_engine.GeometryInUseError("plan 02 is running on g01")

    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return _failed_attempt(failed_project)

    monkeypatch.setattr(_preprocess_engine, "ensure_geometry_not_in_use", in_use)
    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert result.success is False
    assert attempts == ["01"] and calls == []
    record = result.execution_details["reference_line_connectivity"]
    assert "plan 02 is running" in record["geometry_in_use"]
    assert record["relaunched"] is False
    assert result.execution_details["failure_stage"] == "result_verification"


def test_completion_holds_the_geometry_exclusion_until_the_relaunch(failed_project, monkeypatch):
    from ras_commander import _geometry_exclusion as ge

    held = []

    def is_held():
        return ge._key(ge.geometry_lock_path(failed_project, STEM, "01")) in ge._HELD

    def attempt(plan_number, **kwargs):
        held.append(("attempt", is_held()))
        return _failed_attempt(failed_project)

    def complete(geom_hdf, ras_object=None, **kwargs):
        held.append(("completion", is_held()))
        raise RuntimeError("stop here")

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setattr(rlc, "complete_reference_line_connectivity", complete)
    with pytest.raises(RuntimeError, match="stop here"):
        RasCmdr.compute_plan("01", ras_object=_Project())
    assert held == [("attempt", False), ("completion", True)]
    assert not is_held()


def test_relaunch_gets_only_the_remaining_runtime_budget(failed_project, monkeypatch):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            # The first execution used 50 of the caller's 60 seconds.
            return _failed_attempt(
                failed_project,
                execution_started_monotonic=100.0,
                execution_ended_monotonic=150.0,
            )
        return ComputeResult(success=True, completion_verified=True, execution_details={})

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project(), max_runtime=60)

    assert result.success is True and len(calls) == 1
    assert attempts[0]["max_runtime"] == 60
    assert 0 < attempts[1]["max_runtime"] <= 10
    record = result.execution_details["reference_line_connectivity"]
    assert record["relaunch_max_runtime_seconds"] == attempts[1]["max_runtime"]


def test_exhausted_runtime_budget_does_not_relaunch(failed_project, monkeypatch):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        return _failed_attempt(
            failed_project,
            execution_started_monotonic=100.0,
            execution_ended_monotonic=170.0,
        )

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project(), max_runtime=60)

    assert result.success is False
    assert attempts == ["01"] and calls == []
    record = result.execution_details["reference_line_connectivity"]
    assert record["runtime_budget_exhausted"] is True
    assert record["relaunched"] is False


def test_post_relaunch_readback_error_keeps_the_relaunch_outcome(
    uncreated_project, monkeypatch
):
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(plan_number)
        if len(attempts) == 1:
            return _failed_attempt(uncreated_project)
        return ComputeResult(
            success=True,
            completion_verified=True,
            execution_details={"solver_quiescence_confirmed": True, "launch": 2},
        )

    def unreadable(path):
        raise OSError("errno 13 while reading the geometry HDF")

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    monkeypatch.setattr(rlc, "wait_for_geometry_hdf_release", lambda path, **k: "absent")

    def state_after_relaunch(path):
        # Absent at the gate; listed but unreadable after the relaunch.
        return "present" if len(attempts) == 2 else "absent"

    monkeypatch.setattr(rlc, "geometry_hdf_state", state_after_relaunch)
    monkeypatch.setattr(rlc, "reference_line_connectivity", unreadable)

    result = RasCmdr.compute_plan("01", ras_object=_Project())

    assert attempts == ["01", "01"]
    assert result.success is False  # geometry could not be verified
    details = result.execution_details
    assert details["launch"] == 2 and details["solver_quiescence_confirmed"] is True
    record = details["reference_line_connectivity"]
    assert "errno 13" in record["geometry_readback_error"]
    assert record["relaunch_success"] is True and record["geometry_verified"] is False


class _FakeClock:
    """Stands in for RasCmdr's ``time`` module with a controllable monotonic clock."""

    def __init__(self, start=1000.0):
        import time as _time

        self._time = _time
        self.now = start

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(self._time, name)


def test_recovery_inspection_time_counts_against_the_budget(failed_project, monkeypatch):
    import importlib

    rascmdr_module = importlib.import_module("ras_commander.RasCmdr")
    clock = _FakeClock()
    monkeypatch.setattr(rascmdr_module, "time", clock)
    real_check = rlc.compute_messages_report_failure

    def slow_check(*args, **kwargs):
        clock.now += 15.0  # 15 s of compute-message and HDF inspection
        return real_check(*args, **kwargs)

    monkeypatch.setattr(rlc, "compute_messages_report_failure", slow_check)
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(kwargs)
        # 50 s of the 60 s budget used by the first execution.
        return _failed_attempt(
            failed_project,
            execution_started_monotonic=100.0,
            execution_ended_monotonic=150.0,
        )

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    calls = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project(), max_runtime=60)

    # 50 s execution + 15 s inspection > 60 s: no completion, no relaunch.
    assert result.success is False
    assert len(attempts) == 1 and calls == []
    record = result.execution_details["reference_line_connectivity"]
    assert record["runtime_budget_exhausted"] is True and record["relaunched"] is False


def test_recovery_inspection_time_reduces_the_relaunch_budget(failed_project, monkeypatch):
    import importlib

    rascmdr_module = importlib.import_module("ras_commander.RasCmdr")
    clock = _FakeClock()
    monkeypatch.setattr(rascmdr_module, "time", clock)
    real_check = rlc.compute_messages_report_failure

    def slow_check(*args, **kwargs):
        clock.now += 4.0
        return real_check(*args, **kwargs)

    monkeypatch.setattr(rlc, "compute_messages_report_failure", slow_check)
    attempts = []

    def attempt(plan_number, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            return _failed_attempt(
                failed_project,
                execution_started_monotonic=100.0,
                execution_ended_monotonic=150.0,
            )
        return ComputeResult(success=True, completion_verified=True, execution_details={})

    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", staticmethod(attempt))
    _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project(), max_runtime=60)

    assert result.success is True
    assert attempts[1]["max_runtime"] == pytest.approx(6.0)  # 60 - 50 - 4


def _partial_wine_geometry(path):
    _write_geometry_hdf(path, faces=True, areas=("Area1", "Area1", ""))
    with h5py.File(path, "r+") as hdf:
        group = hdf[rlc.REFERENCE_LINES_GROUP]
        # One good 2D line, one truncated 2D line, and a 1D line.
        group["Polyline Info"] = [[0, 2, 0, 1], [2, 0, 1, 1], [2, 0, 2, 1]]
        group["Polyline Points"] = [[1., 2.], [3., 4.]]
        faces = group["Internal Faces"][:1]
        del group["Internal Faces"]
        group["Internal Faces"] = faces
    return path


@pytest.mark.parametrize("worker_repairs", [True, False])
def test_guarded_completion_checks_each_line_before_replacing_hdf(
    tmp_path, monkeypatch, worker_repairs
):
    from ras_commander import _landcover_native

    path = _partial_wine_geometry(tmp_path / "Model.p01.tmp.hdf")
    source_bytes = path.read_bytes()
    geom = tmp_path / "Model.g01"
    executable = tmp_path / "7.0.2" / "Ras.exe"

    def worker(install, operation, arguments, **kwargs):
        assert install == executable.parent
        assert operation == "complete_reference_lines"
        assert 0 < kwargs["timeout"] <= 10
        candidate = Path(arguments["geometry_hdf_path"])
        assert candidate != path and candidate.parent == path.parent
        assert path.read_bytes() == source_bytes
        if worker_repairs:
            with h5py.File(candidate, "r+") as hdf:
                group = hdf[rlc.REFERENCE_LINES_GROUP]
                group["Polyline Info"][1] = [0, 2, 1, 1]
                dtype = group["Internal Faces"].dtype
                del group["Internal Faces"]
                group["Internal Faces"] = np.array([(0, 20), (1, 21)], dtype=dtype)
        return {"completed": True}

    monkeypatch.setattr(_landcover_native, "run_rasmapper_request", worker)
    report = rlc.complete_wine_reference_lines(path, geom, executable, timeout=10)
    assert report["attempted"]
    assert len(report["before_errors"]) == 2
    assert all("RL_1" in error for error in report["before_errors"])
    assert (report["after_errors"] == []) is worker_repairs
    assert (path.read_bytes() != source_bytes) is worker_repairs
    assert list(tmp_path.iterdir()) == [path]


def test_wine_validation_detects_reference_line_missing_entirely(tmp_path):
    hdf_path = tmp_path / "Model.p01.tmp.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        hdf["Geometry/2D Flow Areas/Attributes"] = np.array(
            [(b"Area1",)], dtype=[("Name", "S16")],
        )
    assert rlc._reference_line_errors(
        hdf_path, [{"name": "Transect", "storage_area": "Area1"}]
    ) == ["'Transect': reference line missing"]


def test_linux_staging_reports_missing_faces_before_submission(tmp_path):
    from ras_commander.RasApptainer import check_solver_ready

    path = _partial_wine_geometry(tmp_path / "Model.p01.tmp.hdf")
    assert "'RL_1': missing Internal Faces records" in check_solver_ready(path)


def test_plan_hdf_with_missing_faces_is_incomplete_even_without_compute_messages(tmp_path):
    path = _partial_wine_geometry(tmp_path / "Model.p01.hdf")
    with h5py.File(path, "r+") as hdf:
        hdf.create_group("Plan Data/Plan Information")
    evidence = RasCmdr._inspect_hdf_completion_evidence(path)
    assert evidence["complete"] is False
    assert evidence["failure_reason"] == "reference_line_connectivity_incomplete"
    assert "'RL_1': missing Internal Faces records" in evidence["failure_detail"]


def test_ras_cmdr_recovers_incomplete_faces_without_solver_signature(failed_project, monkeypatch):
    plan_hdf = _partial_wine_geometry(failed_project / f"{STEM}.p01.hdf")
    with h5py.File(plan_hdf, "r+") as hdf:
        hdf.create_group("Plan Data/Plan Information")
    attempts = iter((
        _failed_attempt(failed_project,
                        completion_evidence=RasCmdr._inspect_hdf_completion_evidence(plan_hdf)),
        ComputeResult(success=True, completion_verified=True, execution_details={}),
    ))
    monkeypatch.setattr(RasCmdr, "_compute_plan_attempt", lambda *a, **k: next(attempts))
    completed = _patch_completion(monkeypatch, failed_project / f"{STEM}.g01.hdf")

    result = RasCmdr.compute_plan("01", ras_object=_Project())
    assert result.success
    assert len(completed) == 1
    assert result.execution_details["reference_line_connectivity"]["completion_evidence_triggered"]


@pytest.mark.parametrize("selection", ["global", "version", "install"])
def test_direct_completion_selects_guarded_wine_runtime(tmp_path, monkeypatch, selection):
    import importlib
    from types import SimpleNamespace

    project_module = importlib.import_module("ras_commander.RasPrj")
    geometry = _partial_wine_geometry(tmp_path / "Model.g01.hdf")
    install = tmp_path / "7.0.2"
    install.mkdir()
    executable = install / "Ras.exe"
    monkeypatch.setattr(
        rlc, "uses_guarded_wine_completion",
        lambda path: path is not None and Path(path) == executable,
    )
    monkeypatch.setattr(
        project_module, "get_ras_exe",
        lambda version: str(executable) if version == "7.0.2" else None,
    )
    monkeypatch.setattr(
        project_module, "ras",
        SimpleNamespace(ras_exe_path=str(executable) if selection == "global" else None),
    )
    calls = []

    def complete(hdf, geom, selected, *, timeout):
        calls.append(selected)
        return {"attempted": True, "after_errors": ["sentinel for guarded path"]}

    monkeypatch.setattr(rlc, "complete_wine_reference_lines", complete)
    kwargs = {}
    if selection != "global":
        kwargs["ras_object"] = SimpleNamespace(ras_exe_path="other/Ras.exe")
        kwargs["ras_version"] = "7.0.2" if selection == "version" else str(install)
    result = GeomReferenceFeatures.complete_reference_line_connectivity(geometry, **kwargs)
    assert calls == [executable]
    assert result["native_error"] == "sentinel for guarded path"


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_read_reference_lines_in_supported_geometry_encodings(tmp_path, encoding):
    from ras_commander.geom.GeomReferenceFeatures import _build_reference_line_block

    path = tmp_path / "Model.g01"
    coordinates = [(100., 200.), (300., 400.)]
    block = _build_reference_line_block("Transect", "Area1", coordinates)
    text = "\r\n".join(["Geom Title=Caf\u00e9", *block, ""])
    path.write_bytes(text.encode(encoding))
    assert GeomReferenceFeatures.get_reference_lines(path) == [
        {"name": "Transect", "storage_area": "Area1", "coordinates": coordinates}
    ]
