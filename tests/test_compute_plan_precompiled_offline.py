"""Offline tests for RasCmdr.compute_plan_precompiled with a simulated solver.

They check input validation, the solver command line, staging failures and
publication. HEC-RAS never runs; native parity is covered by the opt-in
``test_compute_plan_precompiled.py``.
"""

import importlib
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander.RasCmdr import RasCmdr

rascmdr = importlib.import_module("ras_commander.RasCmdr")
apptainer = importlib.import_module("ras_commander.RasApptainer")

BANNER = b"Finished Unsteady Flow Simulation\n"


@pytest.fixture
def project(tmp_path, monkeypatch):
    install = tmp_path / "HEC-RAS" / "7.0.2"
    (install / "x64").mkdir(parents=True)
    (install / "Ras.exe").write_bytes(b"launcher")
    (install / "x64" / "RasUnsteady.exe").write_bytes(b"solver")
    root = tmp_path / "source"
    root.mkdir()
    (root / "Demo.prj").write_text("Proj Title=Demo\n")
    (root / "Demo.p04").write_text("Plan Title=Demo\nGeom File=g02\nFlow File=u01\n")
    (root / "Demo.b04").write_text("boundary\n")
    (root / "Demo.x02").write_text("geometry\n")
    with h5py.File(root / "Demo.p04.tmp.hdf", "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(b"HEC-RAS 7.0.2 June 2026")
        info = hdf.create_group("Plan Data/Plan Information")
        info.attrs["Plan Filename"] = np.bytes_(b"Demo.p04")
        info.attrs["Geometry Filename"] = np.bytes_(b"Demo.g02")
        parameters = hdf.create_group("Plan Data/Plan Parameters")
        parameters.attrs["1D Cores"] = np.int32(0)
    monkeypatch.setattr(RasCmdr, "_is_windows", staticmethod(lambda: True))
    monkeypatch.setattr(
        rascmdr.RasPlan, "get_plan_path", staticmethod(lambda *a, **k: root / "Demo.p04")
    )
    monkeypatch.setattr(
        rascmdr.RasPlan, "get_plan_flow_type", staticmethod(lambda *a, **k: "Unsteady")
    )
    monkeypatch.setattr(
        importlib.import_module("ras_commander.geom").GeomPreprocessor,
        "_resolve_geometry_number", staticmethod(lambda *a, **k: "02"),
    )
    monkeypatch.setattr(apptainer, "check_solver_ready", lambda path: [])
    monkeypatch.setattr(
        RasCmdr, "_inspect_simulation_window",
        staticmethod(lambda hdf: {"window_complete": True, "detail": None}),
    )
    return SimpleNamespace(
        project_folder=root, project_name="Demo", ras_version="7.0.2",
        ras_exe_path=str(install / "Ras.exe"), check_initialized=lambda: None,
    )


@pytest.fixture
def solver(monkeypatch):
    calls = []

    def run(command, *, cwd, stdout, timeout, **kwargs):
        calls.append(SimpleNamespace(command=command, cwd=Path(cwd), timeout=timeout))
        with h5py.File(command[1], "r+") as hdf:
            hdf["Results/Unsteady/Output"] = np.arange(3.0)
            summary = hdf.create_group("Results/Unsteady/Summary")
            summary.attrs["Solution"] = np.bytes_(b"Unsteady Finished Successfully")
        stdout.write(BANNER)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(rascmdr.subprocess, "run", run)
    return calls


def _run(project, tmp_path, **kwargs):
    return RasCmdr.compute_plan_precompiled(
        "04", tmp_path / "out" / "replay", ras_object=project, **kwargs
    )


def _retained(tmp_path):
    out = tmp_path / "out"
    return sorted(path.name for path in out.iterdir()) if out.exists() else []


def test_solver_arguments_follow_the_shared_release_convention(project, solver, tmp_path, monkeypatch):
    seen = []
    original = RasCmdr._linux_solver_arguments_for_release
    monkeypatch.setattr(
        RasCmdr, "_linux_solver_arguments_for_release",
        staticmethod(lambda release: seen.append(release) or original(release)),
    )
    result = _run(project, tmp_path, num_cores=1)
    assert result.success, result.execution_details
    assert (7, 0, 2) in seen
    call, = solver
    assert Path(call.command[0]).name == "RasUnsteady.exe"
    assert call.command[1:] == [str(call.cwd / "Demo.p04.tmp.hdf"), "x02"]
    assert call.timeout is None
    destination = tmp_path / "out" / "replay"
    details = result.execution_details
    assert Path(details["result_hdf"]) == destination / "Demo.p04.hdf"
    assert Path(details["log_path"]).is_file()
    assert details["compiled_cores"]["path"] == details["result_hdf"]
    with h5py.File(details["result_hdf"], "r") as hdf:
        assert hdf["Plan Data/Plan Parameters"].attrs["1D Cores"] == 1
    with h5py.File(project.project_folder / "Demo.p04.tmp.hdf", "r") as hdf:
        assert "Results" not in hdf
        assert hdf["Plan Data/Plan Parameters"].attrs["1D Cores"] == 0
    assert _retained(tmp_path) == ["replay"]


@pytest.mark.parametrize("convention, expected", [
    ("tmphdf", ["run/Demo.p04.tmp.hdf", "x02"]),
    ("cfile", ["Demo.c02", "b04"]),
])
def test_native_solver_arguments(convention, expected):
    assert RasCmdr._native_solver_arguments(
        convention, tmp_hdf="run/Demo.p04.tmp.hdf", project_name="Demo",
        plan_number="04", geom_number="02",
    ) == expected


def test_native_solver_arguments_reject_an_unknown_convention():
    with pytest.raises(ValueError, match="argument convention"):
        RasCmdr._native_solver_arguments(
            None, tmp_hdf="a", project_name="Demo", plan_number="04", geom_number="02"
        )


@pytest.mark.parametrize("error", [
    KeyError("1D Cores"), ValueError("bad core type"), OSError("disk full"),
])
def test_staging_failure_returns_a_failed_result(project, solver, tmp_path, monkeypatch, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(RasCmdr, "_set_linux_hdf_num_cores", staticmethod(fail))
    result = _run(project, tmp_path, num_cores=1)
    assert not result.success
    details = result.execution_details
    assert details["failure_stage"] == "project_staging"
    assert error.args[0] in details["failure_detail"]
    assert Path(details["work_dir"]).is_dir()
    assert not solver
    assert not (tmp_path / "out" / "replay").exists()


def test_project_copy_failure_returns_a_failed_result(project, solver, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise shutil.Error([("a", "b", "denied")])

    monkeypatch.setattr(rascmdr.shutil, "copytree", fail)
    result = _run(project, tmp_path)
    assert not result.success
    assert result.execution_details["failure_stage"] == "project_staging"


def test_unreadable_solver_output_returns_a_failed_result(project, solver, tmp_path, monkeypatch):
    def fail(hdf):
        raise KeyError("Time Date Stamp")

    monkeypatch.setattr(RasCmdr, "_inspect_simulation_window", staticmethod(fail))
    result = _run(project, tmp_path)
    assert not result.success
    assert result.execution_details["failure_stage"] == "unsteady_solver"
    assert "Time Date Stamp" in result.execution_details["failure_detail"]


def test_solver_timeout_returns_a_failed_result(project, tmp_path, monkeypatch):
    def run(command, *, timeout, **kwargs):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(rascmdr.subprocess, "run", run)
    result = _run(project, tmp_path, max_runtime=5)
    assert not result.success
    assert result.execution_details["failure_stage"] == "unsteady_solver"


@pytest.mark.parametrize("cores", [0, -1, 1.5, True])
def test_invalid_core_count_is_rejected_before_staging(project, solver, tmp_path, cores):
    with pytest.raises(ValueError, match="num_cores"):
        _run(project, tmp_path, num_cores=cores)
    assert _retained(tmp_path) == []


def test_bundle_without_core_settings_is_rejected_before_staging(project, solver, tmp_path):
    with h5py.File(project.project_folder / "Demo.p04.tmp.hdf", "r+") as hdf:
        del hdf["Plan Data/Plan Parameters"].attrs["1D Cores"]
    with pytest.raises(ValueError, match="core settings"):
        _run(project, tmp_path, num_cores=1)
    assert _retained(tmp_path) == []


def test_malformed_bundle_is_reported_as_a_value_error(project, solver, tmp_path, monkeypatch):
    def fail(path):
        raise KeyError("Attributes")

    monkeypatch.setattr(apptainer, "check_solver_ready", fail)
    with pytest.raises(ValueError, match="not a readable compiled plan"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []


def test_missing_input_is_an_os_error(project, solver, tmp_path):
    (project.project_folder / "Demo.x02").unlink()
    with pytest.raises(OSError, match="Demo.x02"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []
