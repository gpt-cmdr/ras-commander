"""Offline tests for RasCmdr.compute_plan_precompiled with a simulated solver.

They check input validation, the solver command line, staging failures and
publication. HEC-RAS never runs; native parity is covered by the opt-in
``test_compute_plan_precompiled.py``.
"""

import importlib
import os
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


def _age(path, seconds):
    """Shift a file's modification time by ``seconds``."""
    stamp = path.stat().st_mtime + seconds
    os.utime(path, (stamp, stamp))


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
    (root / "Demo.g02").write_text("Geom Title=Demo\n")
    (root / "Demo.u01").write_text("Flow Title=Demo\n")
    for name in ("Demo.p04", "Demo.g02", "Demo.u01"):
        _age(root / name, -60)
    (root / "Demo.b04").write_text("HEC-RAS 7.0.2 June 2026\nboundary\n")
    (root / "Demo.x02").write_text("HEC-RAS 7.0.2 June 2026\nSection - Arrays Sizes\nDemo ID   \n")
    with h5py.File(root / "Demo.p04.tmp.hdf", "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(b"HEC-RAS 7.0.2 June 2026")
        info = hdf.create_group("Plan Data/Plan Information")
        info.attrs["Plan Filename"] = np.bytes_(b"Demo.p04")
        info.attrs["Geometry Filename"] = np.bytes_(b"Demo.g02")
        info.attrs["Flow Filename"] = np.bytes_(b"Demo.u01")
        info.attrs["Plan ShortID"] = np.bytes_(b"Demo ID")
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
    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", staticmethod(lambda project: False))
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
    assert result.completion_verified is None
    assert result.execution_details["result_scope"] == "unsteady_solver"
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


@pytest.mark.parametrize("error", [KeyError, TypeError, AttributeError])
def test_unreadable_solver_output_returns_a_failed_result(project, solver, tmp_path, monkeypatch, error):
    def fail(hdf):
        raise error("Time Date Stamp")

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


@pytest.mark.parametrize("edited", ["Demo.p04", "Demo.g02", "Demo.u01"])
def test_text_edited_after_preprocessing_is_rejected(project, solver, tmp_path, edited):
    _age(project.project_folder / edited, 120)
    with pytest.raises(ValueError, match=f"{edited} is newer than"):
        _run(project, tmp_path)
    assert not solver
    assert _retained(tmp_path) == []


def test_one_outdated_bundle_file_is_rejected(project, solver, tmp_path):
    _age(project.project_folder / "Demo.b04", -120)
    with pytest.raises(ValueError, match="newer than Demo.b04"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []


def test_bundle_for_another_flow_file_is_rejected(project, solver, tmp_path):
    with h5py.File(project.project_folder / "Demo.p04.tmp.hdf", "r+") as hdf:
        hdf["Plan Data/Plan Information"].attrs["Flow Filename"] = np.bytes_(b"Demo.u02")
    with pytest.raises(ValueError, match="selected flow file"):
        _run(project, tmp_path)


def test_geometry_input_written_by_another_plan_is_rejected(project, solver, tmp_path):
    """Plans that share a geometry overwrite the same .x## file."""
    path = project.project_folder / "Demo.x02"
    path.write_text(path.read_text().replace("Demo ID", "Other ID"))
    with pytest.raises(ValueError, match="compiled for another plan"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []


def test_another_plan_with_the_same_label_and_geometry_is_rejected(project, solver, tmp_path):
    """The .x## label cannot tell two plans with the same short identifier apart."""
    import pandas as pd

    entries = pd.DataFrame({
        "plan_number": ["04", "05", "06"], "Geom File": ["02", "Demo.g02", "03"],
        "Short Identifier": ["Demo ID", "Demo ID", "Demo ID"],
    })
    # The cached table is stale; the check reads the plan entries again.
    project.plan_df = entries.assign(**{"Short Identifier": ["Demo ID", "Other", "Other"]})
    project.get_plan_entries = lambda: entries
    with pytest.raises(ValueError, match="Plans 04, 05 share geometry 02"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []
    entries.loc[1, "Short Identifier"] = "Other ID"
    assert _run(project, tmp_path).success


def test_unaccepted_terms_stop_before_any_check_or_copy(project, solver, tmp_path, monkeypatch):
    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", staticmethod(lambda project: True))
    (project.project_folder / "Demo.p04.tmp.hdf").unlink()
    result = _run(project, tmp_path)
    assert not result.success
    assert result.execution_details["failure_stage"] == "tcu_preflight"
    assert _retained(tmp_path) == [] and not solver


def test_large_integer_core_count_is_capped():
    assert RasCmdr._effective_linux_core_count(10**400) >= 1


@pytest.mark.parametrize("cores", [float("inf"), float("nan")])
def test_non_finite_core_count_is_rejected(project, solver, tmp_path, cores):
    with pytest.raises(ValueError, match="positive integer"):
        _run(project, tmp_path, num_cores=cores)


@pytest.mark.parametrize("name", ["Demo.b04", "Demo.x02"])
def test_bundle_text_from_another_release_is_rejected(project, solver, tmp_path, name):
    path = project.project_folder / name
    path.write_text(path.read_text().replace("7.0.2", "7.0.1"))
    with pytest.raises(ValueError, match=f"{name} must be compiled using HEC-RAS 7.0.2"):
        _run(project, tmp_path)


@pytest.mark.parametrize("suffix", [".single-plan.claim", ".single-plan.orig"])
def test_source_held_by_a_single_plan_launch_is_rejected(project, solver, tmp_path, suffix):
    """During a 7.0.2 launch the project file lists only one plan."""
    (project.project_folder / f"Demo.prj{suffix}").write_text("claim\n")
    with pytest.raises(ValueError, match="active or unrecovered HEC-RAS launch"):
        _run(project, tmp_path)
    assert _retained(tmp_path) == []


def test_bundle_rewritten_during_the_copy_fails_staging(project, solver, tmp_path, monkeypatch):
    original = shutil.copytree

    def copy(source, *args, **kwargs):
        (Path(source) / "Demo.b04").write_text("HEC-RAS 7.0.2 June 2026\nanother boundary\n")
        return original(source, *args, **kwargs)

    monkeypatch.setattr(rascmdr.shutil, "copytree", copy)
    result = _run(project, tmp_path)
    assert not result.success
    assert result.execution_details["failure_stage"] == "project_staging"
    assert "Demo.b04 changed" in result.execution_details["failure_detail"]
    assert not solver


@pytest.mark.parametrize("change", ["claim", "project", "plan"])
def test_launch_or_edit_during_the_copy_fails_staging(project, solver, tmp_path, monkeypatch, change):
    original = shutil.copytree
    root = project.project_folder

    def copy(source, *args, **kwargs):
        if change == "claim":
            (root / "Demo.prj.single-plan.claim").write_text("claim\n")
        else:
            path = root / ("Demo.prj" if change == "project" else "Demo.p04")
            path.write_text(path.read_text() + "edited\n")
        return original(source, *args, **kwargs)

    monkeypatch.setattr(rascmdr.shutil, "copytree", copy)
    result = _run(project, tmp_path)
    assert not result.success
    assert result.execution_details["failure_stage"] == "project_staging"
    assert "while the project was being copied" in result.execution_details["failure_detail"]
    assert not solver
    assert not (tmp_path / "out" / "replay").exists()


def test_earlier_run_products_do_not_reach_the_solver_only_result(project, solver, tmp_path):
    root = project.project_folder
    stale = [
        "Demo.p04.hdf", "Demo.O04", "Demo.r04", "Demo.bco04", "Demo.p04.computeMsgs.txt",
        "Demo.p04.comp_msgs.txt", "Demo.p04.data_errors.txt", "Demo.p04.data_warnings.txt",
        "_compute_p04.log",
    ]
    for name in stale:
        (root / name).write_text("Complete Process  00:01:00\n")
    (root / "Demo.O01").write_text("another plan\n")
    result = _run(project, tmp_path)
    assert result.success, result.execution_details
    destination = tmp_path / "out" / "replay"
    assert not [name for name in stale[1:] if (destination / name).exists()]
    assert (destination / "Demo.O01").exists()
    assert all((root / name).exists() for name in stale)

    from ras_commander.RasCurrency import RasCurrency

    reason = RasCurrency._get_plan_hdf_incomplete_reason(destination / "Demo.p04.hdf")
    assert reason == "compute messages unavailable"


def test_publication_failure_keeps_the_verified_result(project, solver, tmp_path, monkeypatch):
    original = Path.rename

    def fail(self, target):
        if self.name.startswith(".ras-pre-"):
            raise PermissionError("folder in use")
        return original(self, target)

    monkeypatch.setattr(Path, "rename", fail)
    result = _run(project, tmp_path)
    assert not result.success
    details = result.execution_details
    assert details["failure_stage"] == "result_publication"
    assert "result_hdf" not in details
    assert (Path(details["work_dir"]) / "Demo.p04.hdf").is_file()
    assert not (tmp_path / "out" / "replay").exists()


@pytest.fixture
def replay(project, tmp_path):
    """A published replay folder, a captured run file and the launcher path."""
    executable = Path(project.ras_exe_path)
    (executable.parent / "x64" / "RasSteady.exe").write_bytes(b"steady")
    (executable.parent / "RasProcess.exe").write_bytes(b"process")
    folder = tmp_path / "replay"
    folder.mkdir()
    with h5py.File(folder / "Demo.p04.hdf", "w") as hdf:
        hdf.attrs["Units System"] = np.bytes_(b"US Customary")
        hdf["Results/Unsteady/Output"] = np.arange(3.0)
    run_file = tmp_path / "captured.r04"
    run_file.write_bytes(b"HEC-RAS 7.0.2 June 2026\r\nSection - Flow Data\r\n")
    return SimpleNamespace(folder=folder, run_file=run_file, executable=executable)


def _postprocess(replay, tmp_path, **kwargs):
    return RasCmdr._postprocess_precompiled(
        replay.folder, replay.run_file, tmp_path / "post", "04", replay.executable, **kwargs
    )


@pytest.mark.parametrize("generate", [True, False])
def test_postprocess_replay_follows_the_launcher_order(replay, tmp_path, monkeypatch, generate):
    calls = []

    def run(command, *, cwd, **kwargs):
        calls.append([Path(command[0]).name, *command[1:]])
        if command[0].endswith("RasSteady.exe"):
            with h5py.File(Path(cwd) / "Demo.p04.hdf", "r+") as hdf:
                hdf["Results/Post Process/Steady/Output/Flow"] = np.arange(2.0)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(rascmdr.subprocess, "run", run)
    outcome = _postprocess(replay, tmp_path, generate_post_process=generate)
    post = tmp_path / "post"
    expected = [["RasSteady.exe", str(post / "Demo.r04")]]
    if generate:
        expected.append(
            ["RasProcess.exe", "GeneratePostProcess", str(post / "Demo.p04.hdf"), "Units=US Customary"]
        )
    assert calls == expected
    assert Path(outcome["result_hdf"]) == post / "Demo.p04.hdf"
    with h5py.File(replay.folder / "Demo.p04.hdf", "r") as hdf:
        assert "Post Process" not in hdf["Results"]
    assert sorted(path.name for path in replay.folder.iterdir()) == ["Demo.p04.hdf"]


def test_postprocess_replay_rejects_a_silent_steady_failure(replay, tmp_path, monkeypatch):
    monkeypatch.setattr(
        rascmdr.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    with pytest.raises(RuntimeError, match="no post-processed profiles"):
        _postprocess(replay, tmp_path)


def test_postprocess_replay_rejects_existing_profiles(replay, tmp_path, monkeypatch):
    """RasSteady.exe can exit 0 without writing; old profiles must not pass."""
    with h5py.File(replay.folder / "Demo.p04.hdf", "r+") as hdf:
        hdf["Results/Post Process/Steady/Output/Flow"] = np.arange(2.0)
    monkeypatch.setattr(
        rascmdr.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    with pytest.raises(ValueError, match="already holds post-processed profiles"):
        _postprocess(replay, tmp_path)
    assert not (tmp_path / "post").exists()


@pytest.mark.parametrize("content, message", [
    (b"HEC-RAS 7.0.1 March 2026\r\n", "written by HEC-RAS 7.0.2"),
    (b"HEC-RAS 7.0.2 June 2026\r\nC:\\models\\Demo.p04.tmp.hdf\r\n", "absolute path"),
    (b"HEC-RAS 7.0.2 June 2026\r\n\\\\server\\share\\Demo.p04\r\n", "absolute path"),
])
def test_postprocess_replay_rejects_an_unusable_run_file(replay, tmp_path, content, message):
    replay.run_file.write_bytes(content)
    with pytest.raises(ValueError, match=message):
        _postprocess(replay, tmp_path)
    assert not (tmp_path / "post").exists()
