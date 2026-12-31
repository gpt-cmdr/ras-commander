"""Focused control-flow regression tests for ``RasCmdr.compute_plan()``."""

import importlib
import hashlib
import inspect
import logging
import math
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import h5py
import pandas as pd
import pytest

from _plan_hdf_doubles import write_minimal_plan_hdf
from _process_doubles import install_processes

from ras_commander.ComputeResults import ComputeResult
from ras_commander.ExecutionArtifacts import (
    PlanExecutionCleanup,
    get_plan_result_artifact_paths,
)
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasTcu import RasTcu, TcuStatus


rascmdr_module = importlib.import_module("ras_commander.RasCmdr")


class _AnyMonotonic:
    """Equals any float: monotonic clock stamps differ on every run."""

    def __eq__(self, other):
        return isinstance(other, float)

    def __repr__(self):
        return "<any monotonic float>"


_ANY_MONOTONIC = _AnyMonotonic()


@pytest.fixture(autouse=True)
def simulated_engine_tcu(monkeypatch):
    # These launchers are test doubles, not installed engines. Dedicated TCU
    # tests below override this status explicitly; never read or change HKCU.
    monkeypatch.setattr(RasTcu, "status", staticmethod(
        lambda **kwargs: TcuStatus(True, "test", None, None, "simulated-accepted")))


def _missing_cleanup_record(
    plan_number,
    *,
    output_format,
    ras_object,
    include_message_sidecars,
    project_folder=None,
    project_name=None,
):
    """Return the exact no-files-present cleanup result for a test project."""
    paths = get_plan_result_artifact_paths(
        plan_number,
        ras_object=ras_object,
        project_folder=project_folder,
        project_name=project_name,
    )
    result_format = "legacy" if output_format == "hdf" else "hdf"
    targets = [
        paths.legacy_output if result_format == "legacy" else paths.hdf
    ]
    if include_message_sidecars:
        targets.extend(paths.message_sidecars)
    return PlanExecutionCleanup(
        plan_number=paths.plan_number,
        result_format=result_format,
        include_message_sidecars=include_message_sidecars,
        removed_paths=(),
        missing_paths=tuple(targets),
    )


def _write_wsl_identity(
    project_dir: Path,
    *,
    pid: int = 101,
    start: int = 12345,
    pgid: int = 101,
) -> Path:
    state_path = (
        project_dir / ".Demo.p01.ras-commander-wsl.identity"
    )
    lease_path = Path(f"{state_path}.lease")
    owner_token = next(
        line.removeprefix("token=")
        for line in lease_path.read_text(encoding="ascii").splitlines()
        if line.startswith("token=")
    )
    state_path.write_text(
        "ras_commander_wsl_identity_v2 "
        f"token={owner_token} pid={pid} start={start} pgid={pgid}\n",
        encoding="ascii",
    )
    return state_path


class _DummyRas:
    """Minimal ras-like object for compute_plan control-flow tests."""

    def __init__(self, init_exception=None):
        self.project_folder = r"C:\fake_project"
        self.prj_file = r"C:\fake_project\test.prj"
        self.ras_exe_path = r"C:\Program Files\HEC-RAS\Ras.exe"
        self.ras_version = "6.6"
        self.init_exception = init_exception
        self.refresh_calls = []
        self.plan_df = None
        self.geom_df = None
        self.flow_df = None
        self.unsteady_df = None
        self.results_df = None

    def check_initialized(self):
        if self.init_exception is not None:
            raise self.init_exception

    def get_plan_entries(self):
        self.refresh_calls.append("plan")
        return "plan_df"

    def get_geom_entries(self):
        self.refresh_calls.append("geom")
        return "geom_df"

    def get_flow_entries(self):
        self.refresh_calls.append("flow")
        return "flow_df"

    def get_unsteady_entries(self):
        self.refresh_calls.append("unsteady")
        return "unsteady_df"

    def update_results_df(self, plan_numbers=None):
        self.refresh_calls.append(("results", plan_numbers))


def _cancellation_outcome(quiescence_confirmed=True):
    payload = {
        "plan_number": "01",
        "cancellation_attempted": True,
        "quiescence_confirmed": quiescence_confirmed,
    }
    return SimpleNamespace(
        quiescence_confirmed=quiescence_confirmed,
        to_dict=lambda: dict(payload),
    )


def _write_synthetic_plan_result(ras_obj, plan_number):
    """Write a stand-in result where the selected engine writes its result.

    ``compute_plan()`` rejects a zero-exit run that leaves no result file, so
    launcher doubles that model a successful run must leave one behind. A plan
    HDF must also pass the completion check, so it is a minimal finished HDF.
    """
    from ras_commander.ExecutionArtifacts import (
        get_plan_result_artifact_paths,
        infer_execution_result_format,
    )

    paths = get_plan_result_artifact_paths(plan_number, ras_object=ras_obj)
    target = (
        paths.hdf
        if infer_execution_result_format(ras_obj) == "hdf"
        else paths.legacy_output
    )
    if target == paths.hdf:
        return write_minimal_plan_hdf(target)
    target.write_bytes(b"synthetic plan result")
    return target


def _patch_compute_launcher(
    monkeypatch,
    tmp_path,
    ras_obj,
    *,
    returncode=0,
    on_wait=None,
    result_plan=None,
):
    """Install an exact-path, immediate fake for compute_plan launch tests.

    With ``result_plan``, a zero-exit wait writes that plan's result file.
    """
    executable = tmp_path / "Ras.exe"
    executable.write_bytes(b"synthetic ras executable")
    ras_obj.ras_exe_path = executable
    ras_obj.process_inspection_calls = []

    class FakePopen:
        pid = 2468

        def __init__(self, argv, **kwargs):
            self.argv = argv
            self.kwargs = kwargs
            self.returncode = returncode

        def wait(self, timeout=None):
            del timeout
            if on_wait is not None:
                on_wait()
            if result_plan is not None and self.returncode == 0:
                _write_synthetic_plan_result(ras_obj, result_plan)
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        RasCmdr,
        "_launcher_create_time",
        staticmethod(lambda pid: 123.5),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_confirm_plan_solver_quiescence",
        staticmethod(lambda plan_number, ras_object: True),
    )
    monkeypatch.setattr(
        RasCmdr,
        "inspect_plan_processes",
        staticmethod(
            lambda plan_number, *, ras_object: (
                ras_obj.process_inspection_calls.append(
                    (plan_number, ras_object)
                )
                or SimpleNamespace(complete=True, matched=[])
            )
        ),
    )
    return executable


def test_compute_plan_returns_failed_result_for_regular_exception():
    """Regular Exception paths should stay bool-compatible and non-raising."""
    ras_obj = _DummyRas(init_exception=RuntimeError("boom"))

    result = RasCmdr.compute_plan("01", ras_object=ras_obj)

    assert isinstance(result, ComputeResult)
    assert result.success is False
    assert result.results_df_row is None
    assert ras_obj.refresh_calls == ["plan", "geom", "flow", "unsteady"]


def test_compute_plan_keeps_domain_artifact_contracts_out_of_execution_api():
    """Plan execution must not expose caller-specific raw HDF requirements."""
    parameters = inspect.signature(RasCmdr.compute_plan).parameters

    assert "required_hdf_datasets" not in parameters
    result = ComputeResult(True, None, None)
    assert bool(result) is True
    assert result.execution_details == {}
    assert repr(result) == (
        "ComputeResult(SUCCESS, unverified, results_df_row=None)"
    )
    assert not hasattr(result, "artifact_verification_passed")
    assert not hasattr(result, "verification_failures")


def test_compute_plan_does_not_swallow_keyboard_interrupt():
    """
    Non-Exception exits must propagate after cleanup.

    This guards against returning from a finally block, which would suppress
    ``KeyboardInterrupt`` and similar BaseException subclasses.
    """
    ras_obj = _DummyRas(init_exception=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        RasCmdr.compute_plan("01", ras_object=ras_obj)

    assert ras_obj.refresh_calls == ["plan", "geom", "flow", "unsteady"]


@pytest.mark.parametrize("version", ["5.0", "5.0.1", "5.0.7"])
def test_build_compute_command_uses_project_first_legacy_layout(version, tmp_path):
    ras_exe = Path(rf"C:\Program Files (x86)\HEC\HEC-RAS\{version}\Ras.exe")
    ras_obj = SimpleNamespace(ras_exe_path=ras_exe, ras_version=version)
    project_path = tmp_path / "Test Project.prj"
    plan_path = tmp_path / "Test Project.p03"

    command = RasCmdr._build_compute_command(ras_obj, project_path, plan_path)

    assert command == f'"{ras_exe}" "{project_path}" -c'
    assert str(plan_path) not in command


@pytest.mark.parametrize("version", ["6.0", "6.1", "6.6", "7.0.1"])
def test_build_compute_command_preserves_modern_layout(version, tmp_path):
    ras_exe = Path(rf"C:\Program Files (x86)\HEC\HEC-RAS\{version}\Ras.exe")
    ras_obj = SimpleNamespace(ras_exe_path=ras_exe, ras_version=version)
    project_path = tmp_path / "Test Project.prj"
    plan_path = tmp_path / "Test Project.p03"

    command = RasCmdr._build_compute_command(ras_obj, project_path, plan_path)

    assert command == f'"{ras_exe}" -c "{project_path}" "{plan_path}"'


@pytest.mark.parametrize("version", ["6.0", "6.1", "6.2", "6.3", "6.3.1"])
def test_legacy_wmic_subprocess_env_is_scoped_to_evidence_backed_versions(
    monkeypatch,
    version,
):
    ras_obj = SimpleNamespace(
        ras_exe_path=Path(rf"C:\Program Files (x86)\HEC\HEC-RAS\{version}\Ras.exe"),
        ras_version=version,
    )
    monkeypatch.setattr(RasCmdr, "_is_windows", staticmethod(lambda: True))
    monkeypatch.setattr(rascmdr_module.shutil, "which", lambda _name: None)

    env, owner = RasCmdr._legacy_wmic_subprocess_env(ras_obj)

    assert env is not None
    assert owner is not None
    shim_dir = Path(owner.name)
    assert env["PATH"].split(os.pathsep)[0] == str(shim_dir)
    assert (shim_dir / "wmic.cmd").is_file()
    script = (shim_dir / "wmic.ps1").read_text(encoding="ascii")
    assert "Get-CimInstance -ClassName Win32_Processor" in script
    assert "NumberOfLogicalProcessors" in script
    owner.cleanup()


@pytest.mark.parametrize(
    "version", ["5.0.7", "6.3.2", "6.4", "7.0"]
)
def test_legacy_wmic_subprocess_env_does_not_change_other_versions(
    monkeypatch,
    version,
):
    ras_obj = SimpleNamespace(
        ras_exe_path=Path(rf"C:\HEC-RAS\{version}\Ras.exe"),
        ras_version=version,
    )
    monkeypatch.setattr(RasCmdr, "_is_windows", staticmethod(lambda: True))
    monkeypatch.setattr(rascmdr_module.shutil, "which", lambda _name: None)

    assert RasCmdr._legacy_wmic_subprocess_env(ras_obj) == (None, None)


@pytest.mark.skipif(os.name != "nt", reason="Windows CIM compatibility shim")
def test_legacy_wmic_subprocess_env_answers_solver_cpu_queries(monkeypatch):
    ras_obj = SimpleNamespace(
        ras_exe_path=Path(r"C:\Program Files (x86)\HEC\HEC-RAS\6.3\Ras.exe"),
        ras_version="6.3",
    )
    monkeypatch.setattr(rascmdr_module.shutil, "which", lambda _name: None)
    env, owner = RasCmdr._legacy_wmic_subprocess_env(ras_obj)
    assert env is not None
    assert owner is not None

    try:
        for field in (
            "NumberOfCores",
            "NumberOfLogicalProcessors",
            "SocketDesignation",
            "DeviceID",
            "Name",
        ):
            result = subprocess.run(
                ["cmd", "/d", "/c", "wmic", "CPU", "get", field],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            assert lines[0].lower() == field.lower()
            assert len(lines) >= 2
    finally:
        owner.cleanup()


def test_compute_plan_sets_current_plan_for_legacy_project_only_launch(
    monkeypatch,
    tmp_path,
):
    project_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p03"
    project_path.write_text(
        "Proj Title=TestProject\nCurrent Plan=p01\nPlan File=p03\n",
        encoding="ascii",
    )
    plan_path.write_text("Plan Title=Plan 03\n", encoding="ascii")

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = project_path
    ras_obj.ras_exe_path = Path(r"C:\HEC-RAS\5.0\Ras.exe")
    ras_obj.ras_version = "5.0"
    selected_plans = []
    ras_obj.set_current_plan = selected_plans.append
    commands = []
    _patch_compute_launcher(monkeypatch, tmp_path, ras_obj, result_plan="03")
    launcher = rascmdr_module.subprocess.Popen

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda _plan_path: None),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "Popen",
        lambda command, **kwargs: (commands.append(command) or launcher(command, **kwargs)),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *args, **kwargs: None),
    )

    result = RasCmdr.compute_plan(
        "03",
        ras_object=ras_obj,
        force_rerun=True,
        dialog_watchdog=False,
    )

    assert result.success is True
    assert selected_plans == ["03"]
    assert commands == [f'"{ras_obj.ras_exe_path}" "{project_path}" -c']


def test_compute_plan_fails_before_launch_when_installed_tcu_is_unaccepted(
    monkeypatch,
    tmp_path,
    caplog,
):
    ras_exe = tmp_path / "6.0" / "Ras.exe"
    ras_exe.parent.mkdir()
    ras_exe.write_bytes(b"")
    ras_obj = _DummyRas()
    ras_obj.ras_exe_path = ras_exe
    ras_obj.ras_version = "6.0"

    monkeypatch.setattr(
        rascmdr_module.RasTcu,
        "status",
        staticmethod(
            lambda ras_object=None: TcuStatus(
                False,
                "6.0",
                str(ras_exe.parent),
                "registry-key",
                "unaccepted-vb6-subtree",
            )
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("Ras.exe must not launch"),
    )

    with caplog.at_level(logging.ERROR, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan("01", ras_object=ras_obj)

    assert result.success is False
    assert result.execution_details["failure_stage"] == "tcu_preflight"
    assert result.execution_details["failure_type"] == (
        "TcuAcceptanceRequired"
    )
    assert result.execution_details["calculation_attempted"] is False
    assert "Terms & Conditions for Use have not been accepted" in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="Windows HEC-RAS process matching")
def test_cancel_plan_terminates_only_exact_project_process_tree(
    monkeypatch,
    tmp_path,
):
    """Cancellation must not target another Ras.exe session by name alone."""
    import psutil

    project_path = tmp_path / "Fox.prj"
    plan_path = tmp_path / "Fox.p01"
    tmp_hdf_path = tmp_path / "Fox.p01.tmp.hdf"
    project_path.write_text("Proj Title=Fox\n", encoding="ascii")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="ascii")

    class FakeRas:
        project_folder = tmp_path
        project_name = "Fox"
        prj_file = project_path

        @staticmethod
        def check_initialized():
            return None

        @staticmethod
        def get_plan_entries():
            return pd.DataFrame(
                [{"plan_number": "01", "full_path": str(plan_path)}]
            )

    class FakeProcess:
        def __init__(self, pid, name, command_line):
            self.pid = pid
            self.running = True
            self.info = {
                "pid": pid,
                "name": name,
                "cmdline": command_line,
                "create_time": float(pid),
                "cwd": str(tmp_path),
                "exe": str(tmp_path / name),
            }
            self._children = []
            self.terminated = False
            self.killed = False

        def as_dict(self, attrs):
            return dict(self.info)

        def name(self):
            return self.info["name"]

        def children(self, recursive=False):
            return list(self._children)

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.running = False

        def create_time(self):
            if not self.running:
                raise psutil.NoSuchProcess(self.pid)
            return self.info["create_time"]

        def is_running(self):
            return self.running

    launcher = FakeProcess(
        100,
        "Ras.exe",
        ["Ras.exe", "-c", str(project_path), str(plan_path)],
    )
    solver = FakeProcess(
        101,
        "RasUnsteady.exe",
        ["RasUnsteady.exe", str(tmp_hdf_path), "x01"],
    )
    plotter = FakeProcess(102, "RasPlotDriver.exe", ["RasPlotDriver.exe"])
    launcher._children = [solver, plotter]
    unrelated = FakeProcess(
        200,
        "Ras.exe",
        ["Ras.exe", "-c", r"C:\Other\Other.prj", r"C:\Other\Other.p01"],
    )

    install_processes(
        monkeypatch,
        psutil,
        lambda: [
            process
            for process in (launcher, solver, plotter, unrelated)
            if process.running
        ],
    )
    def wait_procs(processes, timeout):
        del timeout
        processes = list(processes)
        for process in processes:
            process.running = False
        return processes, []

    monkeypatch.setattr(psutil, "wait_procs", wait_procs)

    assert RasCmdr.cancel_plan("01", ras_object=FakeRas()) is True
    assert launcher.terminated is True
    assert solver.terminated is True
    assert plotter.terminated is True
    assert unrelated.terminated is False
    assert unrelated.killed is False


@pytest.mark.skipif(os.name != "nt", reason="Windows HEC-RAS process matching")
def test_cancel_plan_matches_mapped_drive_command_paths(monkeypatch, tmp_path):
    """Mapped-drive launch paths must not be converted to unmatched UNC paths."""
    import psutil

    project_path = tmp_path / "Fox.prj"
    plan_path = tmp_path / "Fox.p01"
    project_path.write_text("Proj Title=Fox\n", encoding="ascii")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="ascii")
    mapped_root = Path("H:/Runs/Fox")

    class FakeRas:
        project_folder = tmp_path
        project_name = "Fox"
        prj_file = project_path

        @staticmethod
        def check_initialized():
            return None

        @staticmethod
        def get_plan_entries():
            return pd.DataFrame(
                [{"plan_number": "01", "full_path": str(plan_path)}]
            )

    class FakeProcess:
        pid = 400
        info = {
            "pid": 400,
            "name": "Ras.exe",
            "create_time": 400.0,
            "cwd": str(mapped_root),
            "exe": str(mapped_root / "Ras.exe"),
            "cmdline": [
                "Ras.exe",
                "-c",
                str(mapped_root / "Fox.prj"),
                str(mapped_root / "Fox.p01"),
            ],
        }
        terminated = False
        killed = False
        running = True

        def as_dict(self, attrs):
            return dict(self.info)

        def name(self):
            return self.info["name"]

        def create_time(self):
            if not self.running:
                raise psutil.NoSuchProcess(self.pid)
            return self.info["create_time"]

        def is_running(self):
            return self.running

        @staticmethod
        def children(recursive=False):
            return []

        def terminate(self):
            self.terminated = True
            self.running = False

        def kill(self):
            self.killed = True
            self.running = False

    process = FakeProcess()

    def alias_identity(path):
        value = str(path).replace("/", "\\").casefold()
        mapped = str(mapped_root).replace("/", "\\").casefold()
        actual = str(tmp_path).replace("/", "\\").casefold()
        return actual + value[len(mapped):] if value.startswith(mapped + "\\") else value

    monkeypatch.setattr(
        os.path, "samefile",
        lambda left, right: alias_identity(left) == alias_identity(right),
    )
    install_processes(monkeypatch, psutil, lambda: [process] if process.running else [])
    monkeypatch.setattr(
        psutil,
        "wait_procs",
        lambda processes, timeout: (list(processes), []),
    )

    assert RasCmdr.cancel_plan("01", ras_object=FakeRas()) is True
    assert process.terminated is True
    assert process.killed is False


@pytest.mark.skipif(os.name != "nt", reason="Windows HEC-RAS process matching")
def test_cancel_plan_matches_project_only_current_plan_launcher(
    monkeypatch,
    tmp_path,
):
    """Legacy project-only ``-c`` launches remain safely cancellable."""
    import psutil

    project_path = tmp_path / "Fox.prj"
    plan_path = tmp_path / "Fox.p01"
    project_path.write_text(
        "Proj Title=Fox\nCurrent Plan=p01\nPlan File=p01\n",
        encoding="ascii",
    )
    plan_path.write_text("Plan Title=Plan 01\n", encoding="ascii")

    class FakeRas:
        project_folder = tmp_path
        project_name = "Fox"
        prj_file = project_path

        @staticmethod
        def check_initialized():
            return None

        @staticmethod
        def get_plan_entries():
            return pd.DataFrame(
                [{"plan_number": "01", "full_path": str(plan_path)}]
            )

    class FakeProcess:
        def __init__(self, pid, command_line):
            self.pid = pid
            self.running = True
            self.info = {
                "pid": pid,
                "name": "Ras.exe",
                "cmdline": command_line,
                "create_time": float(pid),
                "cwd": str(tmp_path),
                "exe": str(tmp_path / "Ras.exe"),
            }
            self.terminated = False
            self.killed = False

        def as_dict(self, attrs):
            return dict(self.info)

        def name(self):
            return self.info["name"]

        def create_time(self):
            if not self.running:
                raise psutil.NoSuchProcess(self.pid)
            return self.info["create_time"]

        def is_running(self):
            return self.running

        @staticmethod
        def children(recursive=False):
            return []

        def terminate(self):
            self.terminated = True
            self.running = False

        def kill(self):
            self.killed = True
            self.running = False

    project_only = FakeProcess(
        300,
        ["Ras.exe", str(project_path), "-c"],
    )
    wrong_flag = FakeProcess(
        301,
        ["Ras.exe", str(project_path), "-a"],
    )

    install_processes(
        monkeypatch,
        psutil,
        lambda: [process for process in (project_only, wrong_flag) if process.running],
    )
    monkeypatch.setattr(
        psutil,
        "wait_procs",
        lambda processes, timeout: (list(processes), []),
    )

    assert RasCmdr.cancel_plan("01", ras_object=FakeRas()) is True
    assert project_only.terminated is True
    assert wrong_flag.terminated is False
    assert wrong_flag.killed is False


def test_compute_plan_uses_cached_plan_entries_when_prj_refresh_fails(
    monkeypatch, tmp_path
):
    """A deleted worker .prj should not prevent result-row recovery."""
    plan_path = tmp_path / "TestProject.p01"
    hdf_path = tmp_path / "TestProject.p01.hdf"
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")

    class MissingPrjAfterRunRas:
        def __init__(self):
            self.project_folder = tmp_path
            self.project_name = "TestProject"
            self.prj_file = tmp_path / "TestProject.prj"
            self.ras_exe_path = "Ras.exe"
            self.ras_version = "6.6"
            self.plan_df = pd.DataFrame(
                {
                    "plan_number": ["01"],
                    "full_path": [str(plan_path)],
                    "HDF_Results_Path": [None],
                }
            )
            self.results_df = pd.DataFrame()

        def check_initialized(self):
            return None

        def get_plan_entries(self):
            raise FileNotFoundError(self.prj_file)

        def get_geom_entries(self):
            return pd.DataFrame()

        def get_flow_entries(self):
            return pd.DataFrame()

        def get_unsteady_entries(self):
            return pd.DataFrame()

        def update_results_df(self, plan_numbers=None):
            self.results_df = pd.DataFrame(
                {
                    "plan_number": list(plan_numbers),
                    "HDF_Results_Path": [str(hdf_path)],
                    "hdf_path": [str(hdf_path)],
                }
            )
            return self.results_df

    def complete_run():
        write_minimal_plan_hdf(hdf_path)

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )
    # This unit test supplies a fully synthetic subprocess result. Keep its
    # outcome independent of unrelated RasUnsteady.exe processes on the host.
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda tmp_hdf_path: False),
    )
    ras_obj = MissingPrjAfterRunRas()
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=complete_run,
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is True
    assert result.results_df_row["plan_number"] == "01"
    assert result.results_df_row["hdf_path"] == str(hdf_path)


def test_compute_plan_same_dest_folder_does_not_remove_active_project(
    monkeypatch, tmp_path
):
    """Passing the active project folder as dest_folder should run in place."""
    from ras_commander.RasCurrency import RasCurrency

    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.prj_file = prj_path
    ras_obj.ras_exe_path = "Ras.exe"

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (True, "already current")
        ),
    )

    result = RasCmdr.compute_plan(
        "01",
        dest_folder=tmp_path,
        overwrite_dest=True,
        ras_object=ras_obj,
    )

    assert result.success is True
    assert prj_path.exists()
    assert plan_path.exists()


def _make_skip_scenario(
    monkeypatch, tmp_path, rebuild_error=None, rebuild_result=None
):
    """Build a project whose results are current, so the smart skip would fire.

    Returns (ras_obj, calls) where calls records whether HEC-RAS was launched, whether
    the geometry preprocessor caches were cleared, and whether the RasProcess.exe
    rebuild was invoked. Pass rebuild_error to simulate RasProcess.exe being absent.
    """
    from ras_commander.RasCurrency import RasCurrency
    from ras_commander.RasProcess import RasProcess
    from ras_commander.geom import GeomPreprocessor

    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    geom_hdf_path = tmp_path / "TestProject.g01.hdf"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_bytes(
        b"Plan Title=Plan 01\r\nGeom File=g01\r\nRun HTab=0\r\n"
        b"UNET Use Existing IB Tables=-1\r\n"
    )
    geom_hdf_path.write_bytes(b"fake hdf")

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = prj_path
    ras_obj.ras_exe_path = "Ras.exe"

    calls = {
        "ran": False,
        "cleared_geompre": False,
        "rebuilt": False,
    }

    def complete_run():
        calls["ran"] = True
        calls["plan_at_launch"] = plan_path.read_bytes()

    def fake_rebuild(geom_hdf, **kwargs):
        calls["rebuilt"] = True
        calls["rebuilt_path"] = geom_hdf
        if rebuild_error is not None:
            raise rebuild_error
        if rebuild_result is not None:
            return rebuild_result
        return {"success": True, "error": None}

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    # Results are current: without an override, compute_plan must skip.
    monkeypatch.setattr(
        RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (True, "already current")
        ),
    )
    def fake_clear_geompre_files(plan_files=None, ras_object=None):
        calls["cleared_geompre"] = True

    monkeypatch.setattr(
        GeomPreprocessor,
        "clear_geompre_files",
        staticmethod(fake_clear_geompre_files),
    )
    monkeypatch.setattr(
        RasProcess, "compute_geometry", staticmethod(fake_rebuild)
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )
    # The fake launcher below cannot own a real solver process. Isolate these
    # control-flow tests from any unrelated RasUnsteady.exe on the test host.
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda tmp_hdf_path: False),
    )
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=complete_run,
        result_plan="01",
    )

    return ras_obj, calls


def test_compute_plan_smart_skip_fires_when_results_are_current(monkeypatch, tmp_path):
    """Baseline: current results skip execution when no override is requested."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)

    result = RasCmdr.compute_plan("01", ras_object=ras_obj, dialog_watchdog=False)

    assert result.success is True
    assert calls["ran"] is False
    assert result.execution_details == {
        "execution_api": "ras_cmdr",
        "engine_kind": "executable",
        "selected_result_format": "hdf",
        "calculation_attempted": False,
        "solver_quiescence_confirmed": None,
        "result_artifacts_finalized": False,
        "actual_engine_provenance_confirmed": False,
        "selected_executable_path": None,
        "selected_executable_sha256": None,
        "launcher_pid": None,
        "launcher_create_time": None,
        "launcher_returncode": None,
        "max_runtime_seconds": None,
        "execution_started_monotonic": None,
        "execution_ended_monotonic": None,
        "launch_details": None,
        "dialog_watchdog": None,
        "runtime_timed_out": False,
        "failure_stage": None,
        "failure_type": None,
        "failure_detail": None,
        "cancellation_details": None,
        "artifact_finalization_failure": None,
        "artifact_preparation_cleanup": None,
        "artifact_finalization_cleanup": None,
        "completion_evidence": None,
    }


@pytest.mark.parametrize("with_callback", [False, True])
def test_compute_plan_uses_one_exact_popen_path_and_reports_provenance(
    monkeypatch,
    tmp_path,
    with_callback,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    launches = []
    monitor_calls = []
    wait_timeouts = []

    class CapturingPopen:
        pid = 7654

        def __init__(self, argv, **kwargs):
            launches.append((argv, kwargs))
            self.returncode = 0

        def wait(self, timeout=None):
            wait_timeouts.append(timeout)
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", CapturingPopen)
    monkeypatch.setattr(
        RasCmdr,
        "_launcher_create_time",
        staticmethod(lambda pid: 456.75),
    )

    callback = None
    if with_callback:
        class FakeMonitor:
            @staticmethod
            def enable_detailed_logging(*_args, **_kwargs):
                return None

            def __init__(self, **_kwargs):
                pass

            def monitor_until_signal(self, process):
                monitor_calls.append(process.pid)

        monkeypatch.setattr(rascmdr_module, "BcoMonitor", FakeMonitor)
        callback = object()

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=callback,
    )

    executable = Path(ras_obj.ras_exe_path).resolve(strict=True)
    project_path = Path(ras_obj.prj_file).resolve()
    plan_path = (Path(ras_obj.project_folder) / "TestProject.p01").resolve()
    expected_command = (
        f'"{executable}" -c "{project_path}" "{plan_path}"'
    )
    assert len(launches) == 1
    assert launches[0][0] == expected_command
    assert launches[0][1]["executable"] == str(executable)
    assert launches[0][1]["shell"] is False
    assert launches[0][1]["cwd"] == str(ras_obj.project_folder)
    assert wait_timeouts == [None]
    assert monitor_calls == ([7654] if with_callback else [])
    assert ras_obj.process_inspection_calls == [("01", ras_obj)]
    assert result.success is True
    hdf_size_bytes = (tmp_path / "TestProject.p01.hdf").stat().st_size
    assert result.execution_details == {
        "execution_api": "ras_cmdr",
        "engine_kind": "executable",
        "selected_result_format": "hdf",
        "calculation_attempted": True,
        "solver_quiescence_confirmed": True,
        "result_artifacts_finalized": True,
        "actual_engine_provenance_confirmed": True,
        "selected_executable_path": str(executable),
        "selected_executable_sha256": hashlib.sha256(
            executable.read_bytes()
        ).hexdigest(),
        "launcher_pid": 7654,
        "launcher_create_time": 456.75,
        "launcher_returncode": 0,
        "max_runtime_seconds": None,
        "execution_started_monotonic": _ANY_MONOTONIC,
        "execution_ended_monotonic": _ANY_MONOTONIC,
        "launch_details": {
            "plan_number": "01",
            "command": expected_command,
            "executable_path": str(executable),
            "executable_sha256": hashlib.sha256(
                executable.read_bytes()
            ).hexdigest(),
            "project_path": str(project_path),
            "plan_path": str(plan_path),
            "working_directory": str(ras_obj.project_folder),
            "launcher_pid": 7654,
            "launcher_create_time": 456.75,
            "max_runtime_seconds": None,
        },
        "dialog_watchdog": {
            "requested": False,
            "active": False,
            "reason": "dialog_watchdog=False was passed",
        },
        "runtime_timed_out": False,
        "failure_stage": None,
        "failure_type": None,
        "failure_detail": None,
        "cancellation_details": None,
        "artifact_finalization_failure": None,
        "artifact_preparation_cleanup": _missing_cleanup_record(
            "01",
            output_format="hdf",
            ras_object=ras_obj,
            include_message_sidecars=True,
        ).to_dict(),
        "artifact_finalization_cleanup": _missing_cleanup_record(
            "01",
            output_format="hdf",
            ras_object=ras_obj,
            include_message_sidecars=False,
        ).to_dict(),
        # The launcher double writes a minimal finished plan HDF, so the
        # completion check passes; it has no output clock to judge.
        "completion_evidence": {
            "result_hdf": "TestProject.p01.hdf",
            "hdf_exists": True,
            "hdf_size_bytes": hdf_size_bytes,
            "hdf_readable": True,
            "hdf_open_error": None,
            "plan_information_present": True,
            "compute_messages_present": True,
            "compute_messages_error": None,
            "complete_process_record": True,
            "simulation_window": {
                "status": "unsupported",
                "reason": "unknown_result_layout",
                "declared_end": None,
                "observed_end": None,
                "row_count": 0,
                "output_interval_seconds": None,
                "output_interval_source": None,
                "shortfall_seconds": None,
                "window_complete": None,
                "detail": "output clock not judged (unknown_result_layout)",
            },
            "complete": True,
            "failure_reason": None,
            "failure_detail": None,
            "note": None,
            "hdf_updated_by_run": True,
        },
    }


def test_execution_end_stamp_precedes_terminal_checks_and_cleanup(
    monkeypatch,
    tmp_path,
):
    """The max_runtime window closes at solver quiescence, before terminal work.

    A reference-line relaunch charges only this window against the caller's
    budget, so data-error checks, verification and artifact finalization must
    fall after ``execution_ended_monotonic``.
    """
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)

    class QuickPopen:
        pid = 7654

        def __init__(self, argv, **kwargs):
            self.returncode = 0

        def wait(self, timeout=None):
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", QuickPopen)
    monkeypatch.setattr(
        RasCmdr, "_launcher_create_time", staticmethod(lambda pid: 456.75)
    )
    terminal_starts = {}
    real_data_errors = RasCmdr._raise_for_new_data_errors
    real_finalize = rascmdr_module.finalize_plan_execution_artifacts

    def slow_data_errors(*args, **kwargs):
        terminal_starts.setdefault("data_errors", time.monotonic())
        time.sleep(0.2)
        return real_data_errors(*args, **kwargs)

    def slow_finalize(*args, **kwargs):
        terminal_starts.setdefault("finalize", time.monotonic())
        time.sleep(0.2)
        return real_finalize(*args, **kwargs)

    monkeypatch.setattr(
        RasCmdr, "_raise_for_new_data_errors", staticmethod(slow_data_errors)
    )
    monkeypatch.setattr(
        rascmdr_module, "finalize_plan_execution_artifacts", slow_finalize
    )

    result = RasCmdr.compute_plan(
        "01", force_rerun=True, ras_object=ras_obj, dialog_watchdog=False
    )

    assert result.success is True
    details = result.execution_details
    started = details["execution_started_monotonic"]
    ended = details["execution_ended_monotonic"]
    assert started <= ended
    assert set(terminal_starts) == {"data_errors", "finalize"}
    assert ended <= terminal_starts["data_errors"]
    assert ended <= terminal_starts["finalize"]


def test_compute_plan_reports_land_cover_association_lost_by_the_run(
    monkeypatch, tmp_path, caplog
):
    """A run that rebuilds the geometry HDF without its land-cover link warns.

    HEC-RAS can compile a geometry whose HDF was deleted into a new file with
    no ``Land Cover Filename``; Manning's n then falls back to defaults.
    """
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    geom_hdf = tmp_path / "TestProject.g01.hdf"
    geom_hdf.unlink()
    with h5py.File(geom_hdf, "w") as handle:
        geometry = handle.create_group("Geometry")
        geometry.attrs["Land Cover Filename"] = rb".\Land Classification\LandCover.hdf"
        geometry.attrs["Land Cover Layername"] = b"LandCover"

    class RebuildingPopen:
        pid = 7655

        def __init__(self, argv, **kwargs):
            self.returncode = 0

        def wait(self, timeout=None):
            geom_hdf.unlink()
            with h5py.File(geom_hdf, "w") as handle:
                handle.create_group("Geometry")
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", RebuildingPopen)

    with caplog.at_level(logging.WARNING):
        result = RasCmdr.compute_plan(
            "01", force_rerun=True, ras_object=ras_obj, dialog_watchdog=False
        )

    assert result.success is True
    record = result.execution_details["landcover_association"]
    assert record["retained"] is False
    assert record["geometry_hdf"] == "TestProject.g01.hdf"
    assert record["landcover_layer"] == "LandCover"
    assert "Land-cover association lost" in caplog.text


def test_compute_plan_launch_uses_drive_preserving_resolved_paths(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    launches = []
    local_project = Path(ras_obj.prj_file)
    local_plan = Path(ras_obj.project_folder) / "TestProject.p01"
    mapped_project = Path(r"H:\Models\TestProject.prj")
    mapped_plan = Path(r"H:\Models\TestProject.p01")
    original_safe_resolve = rascmdr_module.RasUtils.safe_resolve

    def drive_preserving_resolve(path):
        candidate = Path(path)
        if candidate == local_project:
            return mapped_project
        if candidate == local_plan:
            return mapped_plan
        return original_safe_resolve(candidate)

    class CapturingPopen:
        pid = 7654

        def __init__(self, argv, **kwargs):
            launches.append((argv, kwargs))
            self.returncode = 0

        def wait(self, timeout=None):
            del timeout
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(
        rascmdr_module.RasUtils,
        "safe_resolve",
        staticmethod(drive_preserving_resolve),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", CapturingPopen)
    monkeypatch.setattr(
        RasCmdr,
        "_launcher_create_time",
        staticmethod(lambda pid: 456.75),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    executable = Path(ras_obj.ras_exe_path).resolve(strict=True)
    expected_command = (
        f'"{executable}" -c "{mapped_project}" "{mapped_plan}"'
    )
    assert result.success is True
    assert len(launches) == 1
    assert launches[0][0] == expected_command
    assert launches[0][1]["shell"] is False
    assert result.execution_details["launch_details"]["project_path"] == str(
        mapped_project
    )
    assert result.execution_details["launch_details"]["plan_path"] == str(
        mapped_plan
    )


@pytest.mark.parametrize(
    "invalid",
    [
        True,
        False,
        "10",
        0,
        -1,
        1e308,
        pytest.param(10**10_000, id="overflowing-int"),
        float("nan"),
        float("inf"),
        -float("inf"),
    ],
)
def test_compute_plan_rejects_invalid_max_runtime_before_project_access(invalid):
    ras_obj = _DummyRas(init_exception=AssertionError("project must not be read"))

    with pytest.raises(ValueError, match="max_runtime must be a positive finite"):
        RasCmdr.compute_plan("01", ras_object=ras_obj, max_runtime=invalid)

    assert ras_obj.refresh_calls == []


def test_compute_plan_accepts_exact_windows_wait_limit_before_project_access():
    ras_obj = _DummyRas(init_exception=RuntimeError("normal project failure"))

    result = RasCmdr.compute_plan(
        "01",
        ras_object=ras_obj,
        max_runtime=rascmdr_module._MAX_SUBPROCESS_WAIT_SECONDS,
    )

    assert result.success is False
    assert result.execution_details["max_runtime_seconds"] == pytest.approx(
        rascmdr_module._MAX_SUBPROCESS_WAIT_SECONDS
    )


def test_compute_plan_rejects_next_float_above_windows_wait_limit():
    ras_obj = _DummyRas(init_exception=AssertionError("project must not be read"))
    above_limit = math.nextafter(
        rascmdr_module._MAX_SUBPROCESS_WAIT_SECONDS,
        math.inf,
    )

    with pytest.raises(ValueError, match="max_runtime must be a positive finite"):
        RasCmdr.compute_plan("01", ras_object=ras_obj, max_runtime=above_limit)

    assert ras_obj.refresh_calls == []


def test_direct_windows_compute_command_quotes_every_filesystem_argument():
    command = RasCmdr._direct_windows_compute_command(
        r"C:\HEC\Ras.exe",
        r"C:\models\A&B\Demo.prj",
        r"C:\models\A&B\Demo.p01",
    )

    assert command == (
        '"C:\\HEC\\Ras.exe" -c '
        '"C:\\models\\A&B\\Demo.prj" '
        '"C:\\models\\A&B\\Demo.p01"'
    )


def test_direct_windows_compute_command_rejects_ambiguous_quote():
    with pytest.raises(ValueError, match="cannot contain a double quote"):
        RasCmdr._direct_windows_compute_command(
            r"C:\HEC\Ras.exe",
            'C:\\models\\bad"name\\Demo.prj',
            r"C:\models\Demo.p01",
        )


def test_executable_provenance_rejects_identity_change_while_hashing(
    monkeypatch,
    tmp_path,
):
    executable = tmp_path / "Ras.exe"
    executable.write_bytes(b"synthetic executable")
    identities = iter(
        ((1, 2, 3, 4, 5), (1, 2, 3, 4, 5), (1, 2, 4, 4, 5))
    )
    monkeypatch.setattr(
        RasCmdr,
        "_file_identity",
        staticmethod(lambda _stat: next(identities)),
    )

    with pytest.raises(RuntimeError, match="changed while hashing"):
        RasCmdr._resolve_executable_provenance(executable)


def test_compute_plan_emits_detached_post_launch_identity_payload(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    events = []
    observed = {}

    class FakeMonitor:
        max_wait_seconds = 300.0

        @staticmethod
        def enable_detailed_logging(*_args, **_kwargs):
            return None

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, process):
            events.append(("monitor", process.pid))

    class FakeProcess:
        pid = 8642
        returncode = 0

        def __init__(self, command, **kwargs):
            events.append(("popen", command, kwargs))

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    class Callback:
        def on_exec_start(self, plan_number, command):
            events.append(("start", plan_number, command))

        def on_exec_launched(self, plan_number, launch_details):
            events.append(("launched", plan_number))
            observed.update(launch_details)
            launch_details["launcher_pid"] = -1

    monkeypatch.setattr(rascmdr_module, "BcoMonitor", FakeMonitor)
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(
        RasCmdr,
        "_launcher_create_time",
        staticmethod(lambda _pid: 789.25),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=Callback(),
        max_runtime=30,
    )

    assert result.success is True
    assert [event[0] for event in events] == [
        "start",
        "popen",
        "launched",
        "monitor",
        "wait",
    ]
    command = events[0][2]
    popen_kwargs = events[1][2]
    assert events[1][1] == command
    assert popen_kwargs["executable"] == observed["executable_path"]
    assert popen_kwargs["shell"] is False
    assert popen_kwargs["cwd"] == observed["working_directory"]
    assert observed == {
        "plan_number": "01",
        "command": command,
        "executable_path": str(Path(ras_obj.ras_exe_path).resolve()),
        "executable_sha256": hashlib.sha256(
            Path(ras_obj.ras_exe_path).read_bytes()
        ).hexdigest(),
        "project_path": str(Path(ras_obj.prj_file).resolve()),
        "plan_path": str(
            (Path(ras_obj.project_folder) / "TestProject.p01").resolve()
        ),
        "working_directory": str(ras_obj.project_folder),
        "launcher_pid": 8642,
        "launcher_create_time": 789.25,
        "max_runtime_seconds": 30.0,
    }
    assert result.execution_details["launch_details"] == observed
    assert result.execution_details["launch_details"]["launcher_pid"] == 8642
    assert result.execution_details["max_runtime_seconds"] == 30.0


def test_compute_plan_uses_one_deadline_across_monitor_and_launcher_wait(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    clock = {"now": 100.0}
    waits = []

    class FakeMonitor:
        max_wait_seconds = 300.0

        @staticmethod
        def enable_detailed_logging(*_args, **_kwargs):
            return None

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            assert self.max_wait_seconds == pytest.approx(10.0)
            clock["now"] += 3.0

    class FakeProcess:
        pid = 9753
        returncode = 0

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            waits.append(timeout)
            clock["now"] += 2.0
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(rascmdr_module, "BcoMonitor", FakeMonitor)
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(rascmdr_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        RasCmdr,
        "_launcher_create_time",
        staticmethod(lambda _pid: 456.5),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=object(),
        max_runtime=10,
    )

    assert result.success is True
    assert waits == [pytest.approx(7.0)]
    assert result.execution_details["runtime_timed_out"] is False


def test_compute_plan_starts_runtime_deadline_after_prelaunch_preparation(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    clock = {"now": 100.0}
    launches = []
    waits = []

    class FakeProcess:
        pid = 9755
        returncode = 0

        def __init__(self, *_args, **_kwargs):
            launches.append(clock["now"])

        def wait(self, timeout=None):
            waits.append(timeout)
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    def prepare(plan_number, **kwargs):
        clock["now"] += 1_000.0
        return _missing_cleanup_record(
            plan_number,
            include_message_sidecars=True,
            **kwargs,
        )

    monkeypatch.setattr(rascmdr_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        rascmdr_module,
        "prepare_plan_execution_artifacts",
        prepare,
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        max_runtime=10,
    )

    assert result.success is True
    assert launches == [1_100.0]
    assert waits == [pytest.approx(10.0)]


def test_compute_plan_records_launcher_start_failure_without_cancellation(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)

    def fail_popen(*_args, **_kwargs):
        raise OSError("launcher could not start")

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", fail_popen)
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(
            lambda *_args, **_kwargs: pytest.fail(
                "no exact process exists when Popen never returned"
            )
        ),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        max_runtime=10,
    )

    assert result.success is False
    assert result.completion_verified is False
    details = result.execution_details
    assert details["calculation_attempted"] is True
    assert details["failure_stage"] == "launcher_start"
    assert details["failure_type"] == "OSError"
    assert details["failure_detail"] == "launcher could not start"
    assert details["runtime_timed_out"] is False
    assert details["cancellation_details"] is None
    assert details["launch_details"] is None


def test_compute_plan_timeout_uses_only_exact_cancellation_and_records_evidence(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    cancellation_calls = []
    finalization_calls = []

    class HangingProcess:
        pid = 1357
        returncode = None

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            raise rascmdr_module.subprocess.TimeoutExpired("Ras.exe", timeout)

        def poll(self):
            return None

    def cancel(plan_number, *, ras_object, timeout_seconds=10.0):
        cancellation_calls.append((plan_number, ras_object, timeout_seconds))
        return _cancellation_outcome(True)

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", HangingProcess)
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(cancel),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_terminate_launched_process_tree",
        staticmethod(
            lambda _process: (_ for _ in ()).throw(
                AssertionError("raw process-tree termination is forbidden")
            )
        ),
    )
    def finalize(plan_number, **kwargs):
        finalization_calls.append(((plan_number,), kwargs))
        return _missing_cleanup_record(
            plan_number,
            include_message_sidecars=False,
            **kwargs,
        )

    monkeypatch.setattr(
        rascmdr_module,
        "finalize_plan_execution_artifacts",
        finalize,
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        max_runtime=0.25,
    )

    assert result.success is False
    assert cancellation_calls == [("01", ras_obj, 10.0)]
    assert len(finalization_calls) == 1
    details = result.execution_details
    assert details["runtime_timed_out"] is True
    assert details["failure_stage"] == "launcher_wait"
    assert details["failure_type"] == "TimeoutError"
    assert "exceeded max_runtime=0.25" in details["failure_detail"]
    assert details["cancellation_details"] == {
        "plan_number": "01",
        "cancellation_attempted": True,
        "quiescence_confirmed": True,
    }
    assert details["solver_quiescence_confirmed"] is True
    assert details["result_artifacts_finalized"] is True


def test_timeout_primary_evidence_survives_finalization_failure(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)

    class HangingProcess:
        pid = 1358
        returncode = None

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            raise rascmdr_module.subprocess.TimeoutExpired("Ras.exe", timeout)

        def poll(self):
            return None

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", HangingProcess)
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )
    monkeypatch.setattr(
        rascmdr_module,
        "finalize_plan_execution_artifacts",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("post-timeout cleanup failed")
        ),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        max_runtime=0.25,
    )

    assert result.success is False
    details = result.execution_details
    assert details["runtime_timed_out"] is True
    assert details["failure_stage"] == "launcher_wait"
    assert details["failure_type"] == "TimeoutError"
    assert details["result_artifacts_finalized"] is False
    assert details["artifact_finalization_failure"] == {
        "failure_stage": "result_artifact_finalization",
        "failure_type": "OSError",
        "failure_detail": "post-timeout cleanup failed",
    }


def test_callback_monitoring_is_bounded_by_the_same_runtime_deadline(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    clock = {"now": 50.0}
    cancellations = []

    class DeadlineMonitor:
        max_wait_seconds = 300.0

        @staticmethod
        def enable_detailed_logging(*_args, **_kwargs):
            return None

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            assert self.max_wait_seconds == pytest.approx(1.0)
            clock["now"] += 1.0

    class FakeProcess:
        pid = 9754
        returncode = None

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            raise AssertionError("launcher wait must not begin after deadline")

        def poll(self):
            return None

    def cancel(*_args, **_kwargs):
        cancellations.append(True)
        return _cancellation_outcome(True)

    monkeypatch.setattr(rascmdr_module, "BcoMonitor", DeadlineMonitor)
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(rascmdr_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(RasCmdr, "cancel_plan_exact", staticmethod(cancel))

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=object(),
        max_runtime=1,
    )

    assert result.success is False
    assert cancellations == [True]
    assert result.execution_details["runtime_timed_out"] is True
    assert result.execution_details["failure_stage"] == "callback_monitoring"


def test_post_launch_callback_failure_preserves_evidence_and_fails_closed(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    callback_payloads = []
    waits = []
    finalization_calls = []

    class FakeProcess:
        pid = 2469
        returncode = None

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            waits.append(timeout)
            return 0

        def poll(self):
            return None

    class Callback:
        def on_exec_launched(self, _plan_number, details):
            callback_payloads.append(details)
            raise RuntimeError("launch observer failed")

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(None)),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_terminate_launched_process_tree",
        staticmethod(
            lambda _process: (_ for _ in ()).throw(
                AssertionError("raw process-tree termination is forbidden")
            )
        ),
    )
    monkeypatch.setattr(
        rascmdr_module,
        "finalize_plan_execution_artifacts",
        lambda *args, **kwargs: finalization_calls.append((args, kwargs)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=Callback(),
        max_runtime=30,
    )

    assert result.success is False
    assert waits == []
    assert len(callback_payloads) == 1
    details = result.execution_details
    assert details["launch_details"] == callback_payloads[0]
    assert details["failure_stage"] == "on_exec_launched_callback"
    assert details["failure_type"] == "RuntimeError"
    assert details["runtime_timed_out"] is False
    assert details["cancellation_details"]["quiescence_confirmed"] is None
    assert details["solver_quiescence_confirmed"] is False
    assert details["result_artifacts_finalized"] is False
    assert finalization_calls == []
    assert ras_obj.refresh_calls == []


def test_callback_timeout_error_is_not_mislabeled_as_runtime_deadline(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)

    class Callback:
        def on_exec_launched(self, _plan_number, _details):
            raise TimeoutError("observer timed out independently")

    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=Callback(),
        max_runtime=30,
    )

    assert result.success is False
    details = result.execution_details
    assert details["runtime_timed_out"] is False
    assert details["failure_stage"] == "on_exec_launched_callback"
    assert details["failure_type"] == "TimeoutError"
    assert details["solver_quiescence_confirmed"] is True


def test_post_launch_baseexception_is_cancelled_then_propagated(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    cancellations = []

    class FakeProcess:
        pid = 2470
        returncode = None

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, timeout=None):
            raise AssertionError("wait must not follow the failing launch hook")

        def poll(self):
            return None

    class Callback:
        def on_exec_launched(self, _plan_number, _details):
            raise KeyboardInterrupt()

    def cancel(*_args, **_kwargs):
        cancellations.append(True)
        return _cancellation_outcome(True)

    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(RasCmdr, "cancel_plan_exact", staticmethod(cancel))
    monkeypatch.setattr(
        rascmdr_module,
        "finalize_plan_execution_artifacts",
        lambda *_args, **_kwargs: None,
    )

    with pytest.raises(KeyboardInterrupt):
        RasCmdr.compute_plan(
            "01",
            force_rerun=True,
            ras_object=ras_obj,
            dialog_watchdog=False,
            stream_callback=Callback(),
            max_runtime=30,
        )

    assert cancellations == [True]


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("pid", True),
        ("pid", 0),
        ("pid", -1),
        ("create_time", True),
        ("create_time", 0.0),
        ("create_time", -1.0),
        ("create_time", float("nan")),
        ("create_time", float("inf")),
    ],
)
def test_compute_plan_rejects_invalid_launcher_identity_before_provenance(
    monkeypatch,
    tmp_path,
    field,
    invalid,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    cancellations = []
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(
            lambda *_args, **_kwargs: (
                cancellations.append(True) or _cancellation_outcome(True)
            )
        ),
    )
    if field == "pid":
        monkeypatch.setattr(rascmdr_module.subprocess.Popen, "pid", invalid)
    else:
        monkeypatch.setattr(
            RasCmdr,
            "_launcher_create_time",
            staticmethod(lambda _pid: invalid),
        )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert result.execution_details["actual_engine_provenance_confirmed"] is False
    assert result.execution_details["launcher_pid"] is None
    assert result.execution_details["launcher_create_time"] is None
    assert cancellations == [True]


@pytest.mark.parametrize(
    ("failed_gate", "expected_quiescence", "expected_finalized"),
    [
        ("provenance", True, True),
        ("quiescence", False, False),
        ("finalization", True, False),
    ],
)
def test_compute_plan_never_reports_success_with_an_unproven_terminal_gate(
    monkeypatch,
    tmp_path,
    failed_gate,
    expected_quiescence,
    expected_finalized,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    cancellations = []
    if failed_gate in {"provenance", "quiescence", "finalization"}:
        monkeypatch.setattr(
            RasCmdr,
            "cancel_plan_exact",
            staticmethod(
                lambda *_args, **_kwargs: (
                    cancellations.append(True)
                    or _cancellation_outcome(
                        failed_gate in {"provenance", "finalization"}
                    )
                )
            ),
        )
    if failed_gate == "provenance":
        monkeypatch.setattr(
            RasCmdr,
            "_launcher_create_time",
            staticmethod(
                lambda _pid: (_ for _ in ()).throw(
                    OSError("process identity unavailable")
                )
            ),
        )
    elif failed_gate == "quiescence":
        monkeypatch.setattr(
            RasCmdr,
            "_confirm_plan_solver_quiescence",
            staticmethod(lambda *_args, **_kwargs: False),
        )
    else:
        monkeypatch.setattr(
            rascmdr_module,
            "finalize_plan_execution_artifacts",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("finalization failed")
            ),
        )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    details = result.execution_details
    assert result.success is False
    assert details["calculation_attempted"] is True
    assert details["solver_quiescence_confirmed"] is expected_quiescence
    assert details["result_artifacts_finalized"] is expected_finalized
    assert details["actual_engine_provenance_confirmed"] is (
        failed_gate != "provenance"
    )
    assert cancellations == [True]
    assert details["cancellation_details"] is not None


def test_verified_completion_survives_artifact_finalization_failure(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    monkeypatch.setattr(
        rascmdr_module,
        "finalize_plan_execution_artifacts",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("finalization failed after verified HDF")
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert result.completion_verified is True
    details = result.execution_details
    assert details["result_artifacts_finalized"] is False
    assert details["artifact_finalization_failure"] == {
        "failure_stage": "result_artifact_finalization",
        "failure_type": "OSError",
        "failure_detail": "finalization failed after verified HDF",
    }


def test_result_verification_exception_records_its_own_failure_stage(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *_args, **_kwargs: None),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_verify_result",
        staticmethod(
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("verification reader failed")
            )
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert result.completion_verified is False
    assert result.execution_details["failure_stage"] == "result_verification"
    assert result.execution_details["failure_type"] == "OSError"


def test_async_hdf_reader_exception_records_result_verification_stage(
    monkeypatch,
    tmp_path,
):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(
        RasCmdr,
        "_verify_completion",
        staticmethod(
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("async HDF reader failed")
            )
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert result.completion_verified is False
    assert result.execution_details["failure_stage"] == "result_verification"
    assert result.execution_details["failure_type"] == "OSError"


def test_compute_plan_force_geompre_bypasses_smart_skip(monkeypatch, tmp_path):
    """force_geompre must execute even when results look current.

    are_plan_results_current() only compares .p##/.g##/.u## mtimes against the results
    HDF, so it cannot see a sidecar-only change. If the skip wins, the native
    reprocessing request is dropped silently and compute_plan still reports
    success -- the caller has no signal that reprocessing never happened.
    """
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)

    result = RasCmdr.compute_plan(
        "01",
        force_geompre=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is True
    assert calls["ran"] is True, "force_geompre was skipped: HEC-RAS never launched"
    assert calls["cleared_geompre"] is True, ".c## preprocessor files were not cleared"


def test_compute_plan_clear_geompre_is_skipped_when_results_are_current(
    monkeypatch, tmp_path
):
    """Documents a sharp edge: clear_geompre does NOT override the smart skip.

    The skip is evaluated before the clearing branch, so when results look current
    nothing is cleared and HEC-RAS never runs. That matters for land cover sweeps: a
    perturbed sidecar leaves the .g## mtime untouched, so the results still look
    current and the perturbation silently never reaches the solver. Use force_geompre
    (or force_rerun) for those ensembles.
    """
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)

    result = RasCmdr.compute_plan(
        "01",
        clear_geompre=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is True
    assert calls["ran"] is False
    assert calls["cleared_geompre"] is False, (
        "clear_geompre ran despite the skip -- if this now bypasses the skip, update "
        "the land cover rule and this test's premise together"
    )


def test_compute_plan_force_geompre_preserves_hdf_then_requests_native_rebuild(
    monkeypatch, tmp_path
):
    """force_geompre clears .c## files and requests native geometry processing.

    It must not delete or selectively mutate the .g##.hdf: those actions can
    destroy solver-owned data or the land-cover / terrain association.
    """
    from ras_commander.RasCurrency import RasCurrency

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    plan = tmp_path / "TestProject.p01"
    geometry = tmp_path / "TestProject.g02.hdf"
    geometry.write_bytes(b"authored associations and existing curves")
    original = plan.read_bytes().replace(b"Geom File=g01", b"Geom File=g02")
    plan.write_bytes(original)
    original_mtime = plan.stat().st_mtime_ns

    deleted_whole_hdf = {"called": False}
    monkeypatch.setattr(
        RasCurrency,
        "clear_geom_hdf",
        staticmethod(
            lambda plan_number, ras_object: deleted_whole_hdf.__setitem__("called", True)
        ),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_geompre=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is True
    assert calls["cleared_geompre"] is True
    assert calls["rebuilt_path"] == geometry
    assert b"UNET Use Existing IB Tables= 0 " in calls["plan_at_launch"]
    assert b"Run HTab= -1 " in calls["plan_at_launch"]
    assert plan.read_bytes() == original
    assert plan.stat().st_mtime_ns == original_mtime
    assert geometry.read_bytes() == b"authored associations and existing curves"
    assert deleted_whole_hdf["called"] is False, (
        "force_geompre deleted the whole geometry HDF, destroying the land cover association"
    )


def test_compute_plan_force_geompre_keeps_flags_when_launch_not_quiesced(
    monkeypatch, tmp_path
):
    """Forced flags stay in place while owned execution may still be active.

    A surviving launcher could otherwise read restored reuse-enabled flags
    before the forced run ends. The original plan bytes go to a recovery
    file whose path is reported.
    """
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    plan = tmp_path / "TestProject.p01"
    original = plan.read_bytes()
    monkeypatch.setattr(
        RasCmdr,
        "_confirm_plan_solver_quiescence",
        staticmethod(lambda plan_number, ras_object: False),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(
            lambda plan_number, ras_object: _cancellation_outcome(
                quiescence_confirmed=False
            )
        ),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_geompre=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert calls["ran"] is True
    assert b"UNET Use Existing IB Tables= 0 " in plan.read_bytes()
    recovery = Path(result.execution_details["force_geometry_plan_recovery_path"])
    assert recovery.read_bytes() == original


def test_compute_plan_force_geompre_survives_missing_rasprocess(monkeypatch, tmp_path):
    """The RasProcess.exe rebuild is best effort and must not fail the compute.

    This keeps force_geompre usable on HEC-RAS versions where the
    CompleteGeometry verb is unavailable while still forcing the plan run.
    """
    ras_obj, calls = _make_skip_scenario(
        monkeypatch,
        tmp_path,
        rebuild_error=FileNotFoundError("RasProcess.exe not found"),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_geompre=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is True, "a missing RasProcess.exe must not fail the compute"
    assert calls["rebuilt"] is True
    assert calls["cleared_geompre"] is True
    assert calls["ran"] is True, "HEC-RAS must still run after native preprocessing fails"


@pytest.mark.parametrize("verify", [False, True])
def test_compute_plan_force_geompre_rebuild_failure_warning_matches_verify(
    monkeypatch, tmp_path, caplog, verify
):
    """A failed rebuild warning promises compute-message checks only with verify.

    With verify=False the plan run does not check compute messages, so the
    warning must not say that verification decides the run.
    """
    ras_obj, calls = _make_skip_scenario(
        monkeypatch,
        tmp_path,
        rebuild_result={"success": False, "error": "Geometry Writer Failed"},
    )

    with caplog.at_level(logging.WARNING, logger="ras_commander.RasCmdr"):
        RasCmdr.compute_plan(
            "01",
            force_geompre=True,
            verify=verify,
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    assert calls["rebuilt"] is True
    rebuild_warnings = [
        record.getMessage()
        for record in caplog.records
        if "geometry rebuild failed" in record.getMessage()
    ]
    assert len(rebuild_warnings) == 1
    assert "Geometry Writer Failed" in rebuild_warnings[0]
    assert ("compute-message verification decide" in rebuild_warnings[0]) is verify


def test_compute_plan_force_geompre_successful_rebuild_is_quiet(
    monkeypatch, tmp_path, caplog
):
    """The default fake rebuild is a success result, not an unavailable rebuild."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)

    with caplog.at_level(logging.DEBUG, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            force_geompre=True,
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    assert result.success is True
    assert calls["rebuilt"] is True
    messages = [record.getMessage() for record in caplog.records]
    assert not any("geometry rebuild failed" in message for message in messages)
    assert not any("geometry rebuild unavailable" in message for message in messages)


def test_windows_path_to_wsl_decodes_utf8(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="/mnt/c/model-\xe9\n", stderr="")

    monkeypatch.setattr(rascmdr_module.subprocess, "run", fake_run)

    assert RasCmdr._windows_path_to_wsl("C:/model-\xe9") == "/mnt/c/model-\xe9"
    assert calls[0][0] == ["wsl", "wslpath", "-a", "C:/model-\xe9"]
    assert calls[0][1]["text"] is True
    assert calls[0][1]["encoding"] == "utf-8"


def test_log_execution_results_uses_concise_info(caplog):
    with caplog.at_level(logging.DEBUG, logger="ras_commander.RasCmdr"):
        RasCmdr._log_execution_results({"01": True, "02": False})

    info_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and record.name == "ras_commander.RasCmdr"
    ]
    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name == "ras_commander.RasCmdr"
    ]
    debug_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
        and record.name == "ras_commander.RasCmdr"
    ]

    assert info_messages == ["Execution results: 1/2 plan(s) successful"]
    assert warning_messages == ["Failed plan(s): 02"]
    assert "Plan 01: Successful" in debug_messages
    assert "Plan 02: Failed" in debug_messages


def test_compute_plan_success_logging_is_concise(monkeypatch, tmp_path, caplog):
    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = tmp_path / "TestProject.prj"
    ras_obj.ras_exe_path = "Ras.exe"
    plan_path = tmp_path / "TestProject.p01"
    ras_obj.prj_file.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")
    rascurrency_module = importlib.import_module("ras_commander.RasCurrency")

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascurrency_module.RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (False, "stale results")
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )
    _patch_compute_launcher(monkeypatch, tmp_path, ras_obj, result_plan="01")
    # This is a logging test around a synthetic launcher, so process discovery
    # must not depend on another user's live RasUnsteady.exe session.
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda tmp_hdf_path: False),
    )
    with caplog.at_level(logging.DEBUG, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    info_text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and record.name == "ras_commander.RasCmdr"
    )
    debug_text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
        and record.name == "ras_commander.RasCmdr"
    )

    assert result.success is True
    assert "HEC-RAS execution completed for plan 01 in" in debug_text
    assert "seconds" in debug_text
    assert "Total run time for plan 01" not in info_text
    assert str(plan_path) not in info_text
    assert "Running command:" in debug_text
    assert str(plan_path) in debug_text


def test_compute_plan_treats_verified_hdf_after_launcher_error_as_success(
    monkeypatch, tmp_path, caplog
):
    """A nonzero Ras.exe launcher return can still yield a valid final HDF."""
    callback_events = []
    rascurrency_module = importlib.import_module("ras_commander.RasCurrency")
    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    hdf_path = tmp_path / "TestProject.p01.hdf"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")
    write_minimal_plan_hdf(hdf_path)

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = prj_path
    ras_obj.ras_exe_path = "Ras.exe"

    def fake_update_results_df(plan_numbers=None):
        ras_obj.results_df = pd.DataFrame(
            {
                "plan_number": list(plan_numbers),
                "hdf_path": [str(hdf_path)],
            }
        )
        return ras_obj.results_df

    ras_obj.update_results_df = fake_update_results_df

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascurrency_module.RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (False, "stale results")
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )

    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        returncode=1,
    )
    async_wait_calls = []

    def fake_async_wait(*args, **kwargs):
        async_wait_calls.append((args, kwargs))
        # The delegated solver rewrites the plan HDF before it verifies.
        write_minimal_plan_hdf(hdf_path, marker="this run")
        return True

    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(fake_async_wait),
    )

    class FakeMonitor:
        max_wait_seconds = 300.0

        @staticmethod
        def enable_detailed_logging(*_args, **_kwargs):
            return None

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            return None

    class Callback:
        def on_exec_complete(self, plan_number, succeeded, runtime):
            callback_events.append(
                ("exec", plan_number, succeeded, isinstance(runtime, float))
            )

        def on_verify_result(self, plan_number, verified):
            callback_events.append(("verify", plan_number, verified))

    monkeypatch.setattr(rascmdr_module, "BcoMonitor", FakeMonitor)

    with caplog.at_level(logging.DEBUG, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            ras_object=ras_obj,
            dialog_watchdog=False,
            verify=True,
            stream_callback=Callback(),
        )

    error_text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and record.name == "ras_commander.RasCmdr"
    )
    info_text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and record.name == "ras_commander.RasCmdr"
    )

    assert result.success is True
    assert result.completion_verified is True
    assert callback_events == [
        ("exec", "01", False, True),
        ("verify", "01", True),
    ]
    assert result.results_df_row["plan_number"] == "01"
    assert len(async_wait_calls) == 1
    # No time limit when max_runtime is omitted.
    assert async_wait_calls[0][1]["timeout_seconds"] is None
    assert async_wait_calls[0][1]["deadline_monotonic"] is None
    assert async_wait_calls[0][1]["max_runtime_seconds"] is None
    assert result.execution_details["launcher_returncode"] == 1
    assert result.execution_details["failure_stage"] is None
    assert result.execution_details["failure_type"] is None
    assert result.execution_details["failure_detail"] is None
    assert "Error running plan" not in error_text
    assert "final HDF verified after solver completion" in info_text


def test_compute_plan_treats_verified_hdf_after_normal_return_as_success(
    monkeypatch, tmp_path
):
    """Async HDF verification after a zero launcher return should set success."""
    rascurrency_module = importlib.import_module("ras_commander.RasCurrency")
    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    hdf_path = tmp_path / "TestProject.p01.hdf"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")
    write_minimal_plan_hdf(hdf_path)

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = prj_path
    ras_obj.ras_exe_path = "Ras.exe"

    def fake_update_results_df(plan_numbers=None):
        ras_obj.results_df = pd.DataFrame(
            {
                "plan_number": list(plan_numbers),
                "hdf_path": [str(hdf_path)],
            }
        )
        return ras_obj.results_df

    ras_obj.update_results_df = fake_update_results_df

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascurrency_module.RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (False, "stale results")
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )
    _patch_compute_launcher(monkeypatch, tmp_path, ras_obj)

    def fake_async_wait(*args, **kwargs):
        # The delegated solver rewrites the plan HDF before it verifies.
        write_minimal_plan_hdf(hdf_path, marker="this run")
        return True

    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(fake_async_wait),
    )

    result = RasCmdr.compute_plan(
        "01",
        ras_object=ras_obj,
        dialog_watchdog=False,
        verify=True,
    )

    assert result.success is True
    assert result.results_df_row["plan_number"] == "01"


def test_verify_completion_rejects_hdf_older_than_execution(tmp_path):
    hdf_path = tmp_path / "old.p01.hdf"
    hdf_path.write_bytes(b"old successful result")
    old_time = time.time() - 3600
    os.utime(hdf_path, (old_time, old_time))

    assert RasCmdr._verify_completion(
        hdf_path,
        modified_after=time.time(),
    ) is False


def test_verify_completion_rejects_unchanged_pre_run_hdf_within_tolerance(
    tmp_path,
):
    hdf_path = tmp_path / "stale.p01.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        hdf.create_group("Plan Data/Plan Information")
        hdf.create_dataset(
            "Results/Summary/Compute Messages (text)",
            data=b"Steady Flow Simulation HEC-RAS 6.6\r\n"
            b"Complete Process\t1\r\n",
        )
    execution_start = time.time()
    stale_time = execution_start - 1.0
    os.utime(hdf_path, (stale_time, stale_time))
    prior_snapshot = RasCmdr._snapshot_result_artifact(hdf_path)
    fresh_time = execution_start + 1.0
    os.utime(hdf_path, (fresh_time, fresh_time))

    assert RasCmdr._verify_completion(
        hdf_path,
        modified_after=execution_start,
        prior_artifact_snapshot=prior_snapshot,
        require_artifact_change=True,
    ) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows mapped-drive path semantics")
def test_plan_process_paths_preserve_mapped_drive_when_resolve_returns_unc(
    monkeypatch,
):
    plan_path = Path(r"H:\Models\Fox.p01")
    ras_obj = SimpleNamespace(
        prj_file=Path(r"H:\Models\Fox.prj"),
        project_folder=Path(r"H:\Models"),
        project_name="Fox",
    )
    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda *_args, **_kwargs: plan_path),
    )
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: Path(
            r"\\server\share" + str(self)[2:]
        ),
    )

    _, project, plan, tmp_hdf = RasCmdr._resolve_plan_process_paths(
        "01",
        ras_obj,
    )

    assert str(project).startswith("H:")
    assert str(plan).startswith("H:")
    assert str(tmp_hdf).startswith("H:")


def test_async_wait_does_not_finalize_while_completed_hdf_has_active_solver(
    monkeypatch,
    tmp_path,
):
    tmp_hdf = tmp_path / "TestProject.p01.tmp.hdf"
    tmp_hdf.write_bytes(b"active partial")
    ras_obj = SimpleNamespace(
        project_folder=tmp_path,
        project_name="TestProject",
    )
    active_checks = []

    def solver_active(_path):
        active_checks.append(True)
        if len(active_checks) == 1:
            return True
        tmp_hdf.unlink()
        return False

    monkeypatch.setattr(
        RasCmdr,
        "_get_hdf_path",
        staticmethod(lambda *_args, **_kwargs: tmp_path / "TestProject.p01.hdf"),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_verify_completion",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(solver_active),
    )
    monkeypatch.setattr(rascmdr_module.time, "sleep", lambda *_args: None)

    assert RasCmdr._wait_for_async_plan_completion(
        "01",
        ras_obj,
        poll_interval=0,
        timeout_seconds=1,
    ) is True
    assert len(active_checks) == 2


def test_async_wait_uses_callers_existing_monotonic_deadline(
    monkeypatch,
    tmp_path,
):
    tmp_hdf = tmp_path / "TestProject.p01.tmp.hdf"
    tmp_hdf.write_bytes(b"active partial")
    ras_obj = SimpleNamespace(
        project_folder=tmp_path,
        project_name="TestProject",
    )
    clock = {"now": 10.0}

    monkeypatch.setattr(
        RasCmdr,
        "_get_hdf_path",
        staticmethod(lambda *_args, **_kwargs: tmp_path / "TestProject.p01.hdf"),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_verify_completion",
        staticmethod(lambda *_args, **_kwargs: False),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda _path: True),
    )
    monkeypatch.setattr(rascmdr_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        rascmdr_module.time,
        "sleep",
        lambda duration: clock.__setitem__("now", clock["now"] + duration),
    )

    with pytest.raises(
        TimeoutError,
        match="exceeded max_runtime=2.0 seconds.*asynchronous solver",
    ):
        RasCmdr._wait_for_async_plan_completion(
            "01",
            ras_obj,
            poll_interval=0.75,
            timeout_seconds=999,
            deadline_monotonic=12.0,
            max_runtime_seconds=2.0,
        )

    assert clock["now"] == pytest.approx(12.0)


def test_process_query_failure_returns_unknown(monkeypatch, tmp_path):
    import psutil

    monkeypatch.setattr(rascmdr_module, "os", SimpleNamespace(name="nt"))

    def fail_process_query(*_args, **_kwargs):
        raise psutil.AccessDenied(pid=1234)

    monkeypatch.setattr(
        psutil,
        "pids",
        fail_process_query,
    )

    assert RasCmdr._rasunsteady_process_running_for_tmp_hdf(
        tmp_path / "TestProject.p01.tmp.hdf"
    ) is None


@pytest.mark.parametrize(
    ("complete", "matched", "tmp_exists", "expected"),
    [
        (False, (), False, False),
        (
            True,
            (SimpleNamespace(pid=10, name="Ras.exe"),),
            False,
            False,
        ),
        (
            True,
            (SimpleNamespace(pid=11, name="RasUnsteady.exe"),),
            False,
            False,
        ),
        (True, (), True, False),
        (True, (), False, True),
    ],
)
def test_confirm_plan_solver_quiescence_requires_complete_empty_inventory(
    monkeypatch,
    tmp_path,
    complete,
    matched,
    tmp_exists,
    expected,
):
    ras_obj = SimpleNamespace(
        project_folder=tmp_path,
        project_name="TestProject",
    )
    if tmp_exists:
        (tmp_path / "TestProject.p01.tmp.hdf").write_bytes(b"partial")
    monkeypatch.setattr(
        RasCmdr,
        "inspect_plan_processes",
        staticmethod(
            lambda *_args, **_kwargs: SimpleNamespace(
                complete=complete,
                matched=matched,
            )
        ),
    )

    assert RasCmdr._confirm_plan_solver_quiescence("01", ras_obj) is expected


def test_solver_process_match_is_literal_and_resolves_relative_path(tmp_path):
    target_folder = tmp_path / "model [literal]"
    target_folder.mkdir()
    target = target_folder / "TestProject.p01.tmp.hdf"
    target.write_bytes(b"active")
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": [
                "RasUnsteady.exe",
                '"TestProject.p01.tmp.hdf"',
                "x01",
            ],
            "cwd": str(target_folder),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is True


def test_solver_process_match_infers_executable_from_cmdline_when_name_unavailable(
    tmp_path,
):
    target = tmp_path / "TestProject.p01.tmp.hdf"
    target.write_bytes(b"active")
    process = SimpleNamespace(
        info={
            "name": None,
            "cmdline": [
                r"C:\Program Files (x86)\HEC\HEC-RAS\7.0\x64\RasUnsteady.exe",
                str(target),
                "x01",
            ],
            "cwd": str(tmp_path),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is True


def test_solver_process_match_supports_native_cwd_batch_signature(tmp_path):
    target = tmp_path / "TestProject.p08.tmp.hdf"
    exact = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": [
                "RasUnsteady.exe",
                str(tmp_path / "TestProject.c01"),
                "b08",
            ],
            "cwd": str(tmp_path),
        }
    )
    wrong_plan = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": [
                "RasUnsteady.exe",
                str(tmp_path / "TestProject.c01"),
                "b09",
            ],
            "cwd": str(tmp_path),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [exact],
    ) is True
    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [wrong_plan],
    ) is False


def test_solver_process_match_treats_missing_process_identity_as_unknown(tmp_path):
    target = tmp_path / "TestProject.p01.tmp.hdf"
    target.write_bytes(b"active")
    process = SimpleNamespace(
        info={
            "name": None,
            "cmdline": None,
            "cwd": None,
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is None


@pytest.mark.parametrize(
    "alias",
    [
        r"Z:\Models\TestProject.p01.tmp.hdf",
        r"\\server\share\Models\TestProject.p01.tmp.hdf",
        r"C:\MODELS~1\TestProject.p01.tmp.hdf",
        r"C:\links\TestProject.p01.tmp.hdf",
    ],
    ids=["mapped-drive", "unc", "short-path", "symlink"],
)
@pytest.mark.skipif(os.name != "nt", reason="Windows path aliases")
def test_solver_process_match_uses_file_identity_for_path_aliases(
    monkeypatch,
    tmp_path,
    alias,
):
    target = tmp_path / "TestProject.p01.tmp.hdf"
    target.write_bytes(b"active")
    comparisons = []

    def samefile(candidate, expected):
        comparisons.append((str(candidate), str(expected)))
        return str(candidate) == alias and Path(expected) == target

    monkeypatch.setattr(rascmdr_module.os.path, "samefile", samefile)
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", alias, "x01"],
            "cwd": None,
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is True
    assert comparisons == [(alias, str(target))]


def test_solver_process_match_uses_actual_file_identity(tmp_path):
    target = tmp_path / "TestProject.p01.tmp.hdf"
    alias = tmp_path / "TestProject-alias.p01.tmp.hdf"
    target.write_bytes(b"active")
    os.link(target, alias)
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(alias), "x01"],
            "cwd": str(tmp_path),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is True


def test_solver_process_match_treats_identity_failure_as_unknown(
    monkeypatch,
    tmp_path,
):
    target = tmp_path / "target" / "TestProject.p01.tmp.hdf"
    alias = tmp_path / "unavailable" / "TestProject.p01.tmp.hdf"
    target.parent.mkdir()
    target.write_bytes(b"active")
    monkeypatch.setattr(
        rascmdr_module.os.path,
        "samefile",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            PermissionError("identity unavailable")
        ),
    )
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(alias), "x01"],
            "cwd": None,
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is None


@pytest.mark.parametrize(
    "process_info",
    [
        {"name": "RasUnsteady.exe", "cmdline": None, "cwd": None},
        {
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", "unrecognized-input"],
            "cwd": None,
        },
        {
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", "TestProject.p01.tmp.hdf"],
            "cwd": None,
        },
    ],
    ids=["unreadable-command-line", "unparsed-command-line", "relative-without-cwd"],
)
def test_solver_process_match_treats_parsing_uncertainty_as_unknown(
    tmp_path,
    process_info,
):
    target = tmp_path / "TestProject.p01.tmp.hdf"
    target.write_bytes(b"active")

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [SimpleNamespace(info=process_info)],
    ) is None


def test_solver_process_match_distinguishes_confirmed_unrelated_solver(tmp_path):
    target = tmp_path / "target" / "TestProject.p01.tmp.hdf"
    unrelated = tmp_path / "other" / "TestProject.p01.tmp.hdf"
    target.parent.mkdir()
    unrelated.parent.mkdir()
    target.write_bytes(b"target")
    unrelated.write_bytes(b"other")
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(unrelated), "x01"],
            "cwd": str(unrelated.parent),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        target,
        [process],
    ) is False


def test_compute_plan_does_not_credit_stale_hdf_after_failed_rerun(
    monkeypatch,
    tmp_path,
):
    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    hdf_path = tmp_path / "TestProject.p01.hdf"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")
    hdf_path.write_text("old complete result\n", encoding="utf-8")

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = prj_path
    _patch_compute_launcher(monkeypatch, tmp_path, ras_obj)

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda _plan_path: None),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_get_hdf_path",
        staticmethod(lambda *_args, **_kwargs: hdf_path),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_rasunsteady_process_running_for_tmp_hdf",
        staticmethod(lambda *_args, **_kwargs: False),
    )
    result = RasCmdr.compute_plan(
        "01",
        ras_object=ras_obj,
        force_rerun=True,
        verify=True,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert hdf_path.read_text(encoding="utf-8") == "old complete result\n"


def test_compute_plan_keeps_launcher_error_when_final_hdf_not_verified(
    monkeypatch, tmp_path, caplog
):
    """Real launcher failures should still be reported as failed plans."""
    cancellations = []
    rascurrency_module = importlib.import_module("ras_commander.RasCurrency")
    prj_path = tmp_path / "TestProject.prj"
    plan_path = tmp_path / "TestProject.p01"
    prj_path.write_text("Proj Title=TestProject\n", encoding="utf-8")
    plan_path.write_text("Plan Title=Plan 01\n", encoding="utf-8")

    ras_obj = _DummyRas()
    ras_obj.project_folder = tmp_path
    ras_obj.project_name = "TestProject"
    ras_obj.prj_file = prj_path
    ras_obj.ras_exe_path = "Ras.exe"

    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascurrency_module.RasCurrency,
        "_are_plan_results_current_for_execution",
        staticmethod(
            lambda plan_number, ras_object, **kwargs: (False, "stale results")
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.BcoMonitor,
        "enable_detailed_logging",
        staticmethod(lambda plan_path: None),
    )

    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        returncode=1,
    )
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *args, **kwargs: False),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(
            lambda *_args, **_kwargs: (
                cancellations.append(True) or _cancellation_outcome(True)
            )
        ),
    )

    with caplog.at_level(logging.DEBUG, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    error_text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and record.name == "ras_commander.RasCmdr"
    )

    assert result.success is False
    assert cancellations == [True]
    assert result.execution_details["cancellation_details"] == {
        "plan_number": "01",
        "cancellation_attempted": True,
        "quiescence_confirmed": True,
    }
    assert "Error running plan: 01 (exit code 1)" in error_text


def test_wsl_linux_missing_exit_proof_preserves_artifacts_and_io_links(
    monkeypatch,
    tmp_path,
):
    popen_calls = []
    run_calls = []

    class FakePopen:
        returncode = 1

        def __init__(self, args, **kwargs):
            popen_calls.append((args, kwargs))

        def communicate(self, timeout=None):
            return "", "ras failed"

        def kill(self):
            pass

    def fake_run(args, **kwargs):
        run_calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(rascmdr_module.subprocess, "run", fake_run)

    io_tmp_hdf = tmp_path / "io.tmp.hdf"
    io_tmp_hdf.write_bytes(b"stale")
    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preserve on uncertain WSL exit")

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=30,
        dos2unix=False,
        retry=False,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is False
    assert not io_tmp_hdf.exists()
    assert legacy.read_bytes() == b"preserve on uncertain WSL exit"

    script = popen_calls[0][0][3]
    assert '[ -d "\\$d" ] && ld_path=' not in script
    assert 'if [ -d "$d" ]; then' in script
    assert popen_calls[0][1]["text"] is True
    assert popen_calls[0][1]["encoding"] == "utf-8"
    assert "setsid --wait bash -c" in script
    assert 'exec env "${command_args[@]}"' in script
    assert "kill -0 -- \"-$solver_pgid\"" in script
    assert "__RAS_COMMANDER_WSL_EXIT_PROOF__" in script
    assert len(run_calls) == 1
    assert "setsid --help" in run_calls[0][0][3]
    assert result.execution_details["solver_quiescence_confirmed"] is None
    assert result.execution_details["result_artifacts_finalized"] is False
    assert result.execution_details["failure_stage"] == "solver_quiescence"
    assert Path(
        result.execution_details["wsl_supervision_lease"]["lease_path"]
    ).is_file()


def test_wsl_linux_retry_finalizes_only_after_positive_exit_proof(
    monkeypatch,
    tmp_path,
):
    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preexisting legacy result")
    launches = []

    class FakePopen:
        returncode = 1

        def __init__(self, _args, **_kwargs):
            launches.append(legacy.exists())

        def communicate(self, timeout=None):
            legacy.write_bytes(b"recreated by failed modern attempt")
            _write_wsl_identity(tmp_path)
            return (
                "__RAS_COMMANDER_WSL_EXIT_PROOF__ "
                "pid=101 start=12345 pgid=101 rc=1 quiescent=1\n",
                "ras failed",
            )

        def kill(self):
            pass

    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        ),
    )

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=30,
        dos2unix=False,
        retry=True,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is False
    assert launches == [True, False]
    assert not legacy.exists()
    assert result.execution_details["solver_quiescence_confirmed"] is True
    assert result.execution_details["result_artifacts_finalized"] is True


def test_compute_plan_linux_wsl_uses_canonical_layout_without_c_file(
    monkeypatch,
    tmp_path,
):
    """The /mnt WSL branch must reach its adapter without an unbound layout."""
    project_name = "Demo"
    plan_path = tmp_path / f"{project_name}.p01"
    plan_path.write_text("Geom File=g01\n", encoding="utf-8")
    (tmp_path / f"{project_name}.p01.tmp.hdf").write_bytes(b"tmp")
    (tmp_path / f"{project_name}.b01").write_bytes(b"boundary")
    (tmp_path / f"{project_name}.x01").write_bytes(b"geometry")

    ras_obj = SimpleNamespace(
        project_folder=tmp_path,
        project_name=project_name,
        check_initialized=lambda: None,
    )
    captured = {}

    def fake_wsl_compute(**kwargs):
        captured.update(kwargs)
        return ComputeResult(success=True)

    monkeypatch.setattr(rascmdr_module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_compute_plan_linux_via_wsl",
        staticmethod(fake_wsl_compute),
    )

    result = RasCmdr.compute_plan_linux(
        "01",
        ras_exe_dir="/mnt/c/HEC-RAS/7.0.1/Linux/Linux",
        ras_object=ras_obj,
        retry=False,
    )

    assert result.success is True
    assert captured["geom_num"] == "01"
    assert captured["tmp_hdf"] == tmp_path / f"{project_name}.p01.tmp.hdf"
    assert not (tmp_path / f"{project_name}.c01").exists()


def test_compute_plan_linux_wsl_preflight_failure_preserves_legacy_result(
    monkeypatch,
    tmp_path,
):
    project_name = "Demo"
    plan_path = tmp_path / f"{project_name}.p01"
    plan_path.write_text("Geom File=g01\n", encoding="utf-8")
    (tmp_path / f"{project_name}.p01.tmp.hdf").write_bytes(b"tmp")
    (tmp_path / f"{project_name}.b01").write_bytes(b"boundary")
    (tmp_path / f"{project_name}.x01").write_bytes(b"geometry")
    legacy = tmp_path / f"{project_name}.O01"
    legacy.write_bytes(b"existing legacy result")
    ras_obj = SimpleNamespace(
        project_folder=tmp_path,
        project_name=project_name,
        check_initialized=lambda: None,
    )

    monkeypatch.setattr(rascmdr_module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        rascmdr_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda plan_number, ras_object: plan_path),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_compute_plan_linux_via_wsl",
        staticmethod(
            lambda **_kwargs: (_ for _ in ()).throw(
                RuntimeError("WSL path conversion failed")
            )
        ),
    )

    with pytest.raises(RuntimeError, match="WSL path conversion failed"):
        RasCmdr.compute_plan_linux(
            "01",
            ras_exe_dir="/mnt/c/HEC-RAS/7.0.1/Linux/Linux",
            ras_object=ras_obj,
            retry=False,
        )

    assert legacy.read_bytes() == b"existing legacy result"


def test_wsl_linux_exit_zero_does_not_promote_incomplete_hdf(
    monkeypatch,
    tmp_path,
):
    """Exit code zero is insufficient when the temporary HDF lacks results."""

    class FakePopen:
        returncode = 0

        def __init__(self, args, **kwargs):
            pass

        def communicate(self, timeout=None):
            _write_wsl_identity(tmp_path)
            return (
                "__RAS_COMMANDER_WSL_EXIT_PROOF__ "
                "pid=101 start=12345 pgid=101 rc=0 quiescent=1\n",
                "",
            )

        def kill(self):
            pass

    tmp_hdf = tmp_path / "Demo.p01.tmp.hdf"
    with h5py.File(tmp_hdf, "w") as hdf_file:
        hdf_file.create_group("Geometry")
    (tmp_path / "compute_linux_01.log").write_text(
        "Finished Unsteady Flow Simulation\n",
        encoding="utf-8",
    )
    plan_hdf = tmp_path / "Demo.p01.hdf"

    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_get_hdf_path",
        staticmethod(
            lambda *args, **kwargs: pytest.fail(
                "Incomplete WSL result must not be promoted"
            )
        ),
    )

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_hdf,
        timeout_sec=30,
        dos2unix=False,
        retry=False,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is False
    assert tmp_hdf.exists()
    assert not plan_hdf.exists()
    assert result.execution_details["solver_quiescence_confirmed"] is True
    # Positive process-group quiescence authorizes opposing-artifact
    # finalization even though the newly produced HDF then fails validation.
    assert result.execution_details["result_artifacts_finalized"] is True


def test_wsl_linux_positive_process_group_proof_allows_finalize_and_promotion(
    monkeypatch,
    tmp_path,
):
    class FakePopen:
        returncode = 0
        pid = 500

        def __init__(self, args, **kwargs):
            del args, kwargs

        def communicate(self, timeout=None):
            del timeout
            _write_wsl_identity(tmp_path)
            return (
                "__RAS_COMMANDER_WSL_EXIT_PROOF__ "
                "pid=101 start=12345 pgid=101 rc=0 quiescent=1\n",
                "",
            )

        def kill(self):
            pytest.fail("A proved, completed WSL launcher must not be killed")

    tmp_hdf = tmp_path / "Demo.p01.tmp.hdf"
    with h5py.File(tmp_hdf, "w") as hdf_file:
        hdf_file.create_dataset("Results/Unsteady/Water Surface", data=[1.0])
    (tmp_path / "compute_linux_01.log").write_text(
        "Finished Unsteady Flow Simulation\n",
        encoding="utf-8",
    )
    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"stale legacy result")
    plan_hdf = tmp_path / "Demo.p01.hdf"

    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        ),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_get_hdf_path",
        staticmethod(lambda *_args, **_kwargs: plan_hdf),
    )

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_hdf,
        timeout_sec=30,
        dos2unix=False,
        retry=False,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is True
    assert not legacy.exists()
    assert not tmp_hdf.exists()
    assert plan_hdf.is_file()
    assert result.execution_details["calculation_attempted"] is True
    assert result.execution_details["solver_quiescence_confirmed"] is True
    assert result.execution_details["result_artifacts_finalized"] is True
    assert result.execution_details["selected_executable_path"] == (
        "/mnt/c/HEC-RAS/RasUnsteady"
    )
    assert result.execution_details["wsl_launcher_pid"] == 500
    assert result.execution_details["linux_solver_pid"] == 101
    assert result.execution_details[
        "linux_solver_start_time_ticks"
    ] == 12345
    assert result.execution_details["linux_process_group_id"] == 101
    assert result.execution_details["linux_reported_returncode"] == 0
    assert result.execution_details[
        "wsl_supervision_lease_released"
    ] is True


def test_wsl_supervision_preflight_failure_does_not_launch_solver(
    monkeypatch,
    tmp_path,
):
    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preserved")
    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(
            lambda _path: pytest.fail(
                "Path translation must follow supervision preflight"
            )
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail(
            "Solver launcher must not run without supervision capabilities"
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="setsid --wait unavailable",
        ),
    )

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=30,
        dos2unix=False,
        retry=False,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is False
    assert result.execution_details["calculation_attempted"] is False
    assert result.execution_details["failure_stage"] == (
        "wsl_supervision_preflight"
    )
    assert legacy.read_bytes() == b"preserved"
    assert not Path(
        result.execution_details["wsl_supervision_lease"]["lease_path"]
    ).exists()


def test_wsl_plan_lease_atomically_blocks_duplicate_launch(
    monkeypatch,
    tmp_path,
):
    state_path = tmp_path / ".Demo.p01.ras-commander-wsl.identity"
    existing_lease, _ = RasCmdr._acquire_wsl_plan_lease(state_path)
    assert existing_lease is not None
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail(
            "Duplicate refusal must precede WSL preflight"
        ),
    )
    monkeypatch.setattr(
        rascmdr_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail(
            "Duplicate refusal must precede solver launch"
        ),
    )

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=30,
        dos2unix=False,
        retry=False,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    assert result.success is False
    assert result.execution_details["calculation_attempted"] is False
    assert result.execution_details["failure_stage"] == (
        "wsl_supervision_lease"
    )
    assert result.execution_details["duplicate_execution_blocked"] is True
    assert RasCmdr._release_destination_promotion_lock(existing_lease) is True


@pytest.mark.parametrize(
    ("recovery_stdout", "expected_status", "expected_quiescence", "retained"),
    [
        (
            "__RAS_COMMANDER_WSL_RECOVERY__ status=quiescent term=1 "
            "kill=0 pid=101 start=12345 pgid=101\n",
            "quiescent",
            True,
            False,
        ),
        (
            "__RAS_COMMANDER_WSL_RECOVERY__ status=identity_mismatch "
            "term=0 kill=0 pid=101 start=12345 pgid=101\n",
            "identity_mismatch",
            None,
            True,
        ),
        (
            "malformed recovery output\n",
            "uncertain",
            None,
            True,
        ),
    ],
    ids=["exact_recovery", "identity_mismatch_no_signal", "uncertain"],
)
def test_wsl_timeout_recovery_is_exact_and_fail_closed(
    monkeypatch,
    tmp_path,
    recovery_stdout,
    expected_status,
    expected_quiescence,
    retained,
):
    run_calls = []

    class FakePopen:
        returncode = None
        pid = 500

        def __init__(self, _args, **_kwargs):
            self.killed = False

        def communicate(self, timeout=None):
            _write_wsl_identity(tmp_path)
            raise rascmdr_module.subprocess.TimeoutExpired(
                cmd="wsl",
                timeout=timeout,
            )

        def kill(self):
            self.killed = True

    def fake_run(args, **kwargs):
        run_calls.append((args, kwargs))
        if len(run_calls) == 1:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout=recovery_stdout,
            stderr="",
        )

    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preserved during timeout recovery")
    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(rascmdr_module.subprocess, "run", fake_run)

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=1,
        dos2unix=False,
        retry=True,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    recovery = result.execution_details["wsl_supervision_recovery"]
    state_path = Path(result.execution_details["wsl_supervision_state_path"])
    lease_path = Path(
        result.execution_details["wsl_supervision_lease"]["lease_path"]
    )
    assert result.success is False
    assert result.execution_details["failure_stage"] == "solver_timeout"
    assert result.execution_details[
        "solver_quiescence_confirmed"
    ] is expected_quiescence
    assert recovery["status"] == expected_status
    assert recovery["term_sent"] is (expected_status == "quiescent")
    assert recovery["kill_sent"] is False
    assert len(run_calls) == 2
    assert "expected_pid=101" in run_calls[1][0][3]
    assert "expected_start=12345" in run_calls[1][0][3]
    assert "expected_pgid=101" in run_calls[1][0][3]
    assert state_path.exists() is retained
    assert lease_path.exists() is retained
    assert legacy.read_bytes() == b"preserved during timeout recovery"


def test_wsl_timeout_owner_token_mismatch_never_invokes_signal_recovery(
    monkeypatch,
    tmp_path,
):
    run_calls = []

    class FakePopen:
        returncode = None
        pid = 500

        def __init__(self, _args, **_kwargs):
            return None

        def communicate(self, timeout=None):
            state_path = (
                tmp_path / ".Demo.p01.ras-commander-wsl.identity"
            )
            state_path.write_text(
                "ras_commander_wsl_identity_v2 "
                f"token={'f' * 32} pid=101 start=12345 pgid=101\n",
                encoding="ascii",
            )
            raise rascmdr_module.subprocess.TimeoutExpired(
                cmd="wsl",
                timeout=timeout,
            )

        def kill(self):
            return None

    def fake_run(args, **kwargs):
        run_calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preserved for mismatched state owner")
    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(rascmdr_module.subprocess, "run", fake_run)

    result = RasCmdr._compute_plan_linux_via_wsl(
        ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
        ras_exe_dir="/mnt/c/HEC-RAS",
        plan_number="01",
        geom_num="01",
        project_dir=tmp_path,
        project_name="Demo",
        tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
        timeout_sec=1,
        dos2unix=False,
        retry=True,
        retry_delay_sec=0,
        ras_obj=SimpleNamespace(
            project_folder=tmp_path,
            project_name="Demo",
        ),
    )

    details = result.execution_details
    recovery = details["wsl_supervision_recovery"]
    assert result.success is False
    assert details["solver_quiescence_confirmed"] is None
    assert recovery["status"] == "identity_unavailable"
    assert "owner token mismatch" in recovery["detail"]
    assert len(run_calls) == 1
    assert Path(details["wsl_supervision_state_path"]).exists()
    assert Path(details["wsl_supervision_lease"]["lease_path"]).exists()
    assert legacy.read_bytes() == b"preserved for mismatched state owner"


def test_wsl_python_interruption_recovers_exact_identity_before_reraise(
    monkeypatch,
    tmp_path,
):
    run_calls = []

    class FakePopen:
        returncode = None
        pid = 500

        def __init__(self, _args, **_kwargs):
            self.communicate_count = 0

        def communicate(self, timeout=None):
            del timeout
            self.communicate_count += 1
            if self.communicate_count == 1:
                _write_wsl_identity(tmp_path)
                raise KeyboardInterrupt("injected interruption")
            return "", ""

        def kill(self):
            return None

    def fake_run(args, **kwargs):
        run_calls.append((args, kwargs))
        if len(run_calls) == 1:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "__RAS_COMMANDER_WSL_RECOVERY__ status=quiescent term=1 "
                "kill=0 pid=101 start=12345 pgid=101\n"
            ),
            stderr="",
        )

    legacy = tmp_path / "Demo.O01"
    legacy.write_bytes(b"preserved during Python interruption")
    monkeypatch.setattr(
        RasCmdr,
        "_windows_path_to_wsl",
        staticmethod(lambda path: f"/mnt/test/{Path(path).name}"),
    )
    monkeypatch.setattr(rascmdr_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(rascmdr_module.subprocess, "run", fake_run)

    with pytest.raises(KeyboardInterrupt) as raised:
        RasCmdr._compute_plan_linux_via_wsl(
            ras_exe="/mnt/c/HEC-RAS/RasUnsteady",
            ras_exe_dir="/mnt/c/HEC-RAS",
            plan_number="01",
            geom_num="01",
            project_dir=tmp_path,
            project_name="Demo",
            tmp_hdf=tmp_path / "Demo.p01.tmp.hdf",
            timeout_sec=30,
            dos2unix=False,
            retry=True,
            retry_delay_sec=0,
            ras_obj=SimpleNamespace(
                project_folder=tmp_path,
                project_name="Demo",
            ),
        )

    details = raised.value.execution_details
    recovery = details["wsl_supervision_recovery"]
    assert details["failure_stage"] == "solver_interrupted"
    assert details["solver_quiescence_confirmed"] is True
    assert details["wsl_supervision_state_cleared"] is True
    assert details["wsl_supervision_lease_released"] is True
    assert recovery["status"] == "quiescent"
    assert recovery["term_sent"] is True
    assert len(run_calls) == 2
    assert "expected_pid=101" in run_calls[1][0][3]
    assert "expected_start=12345" in run_calls[1][0][3]
    assert "expected_pgid=101" in run_calls[1][0][3]
    assert not Path(details["wsl_supervision_state_path"]).exists()
    assert not Path(
        details["wsl_supervision_lease"]["lease_path"]
    ).exists()
    assert legacy.read_bytes() == b"preserved during Python interruption"


def test_solver_process_match_ignores_parallel_worker_after_own_solve_finished(tmp_path):
    # compute_parallel: our worker's solve finished (tmp HDF renamed away),
    # another worker's RasUnsteady still holds its own existing tmp HDF.
    ours = tmp_path / "results [Worker 1]" / "TestProject.p01.tmp.hdf"
    theirs = tmp_path / "results [Worker 2]" / "TestProject.p03.tmp.hdf"
    ours.parent.mkdir()
    theirs.parent.mkdir()
    theirs.write_bytes(b"active")
    other_worker = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(theirs), "x01"],
            "cwd": str(theirs.parent),
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        ours,
        [other_worker],
    ) is False


def test_solver_process_match_stays_unknown_when_both_tmp_files_are_missing(tmp_path):
    ours = tmp_path / "a" / "TestProject.p01.tmp.hdf"
    theirs = tmp_path / "b" / "TestProject.p03.tmp.hdf"
    ours.parent.mkdir()
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(theirs), "x01"],
            "cwd": None,
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        ours,
        [process],
    ) is None


def test_solver_process_match_stays_unknown_for_same_slot_seen_missing(
    monkeypatch,
    tmp_path,
):
    # Same folder and file name reached through another spelling (e.g. a
    # second share name), while a cached lookup reports our tmp HDF missing:
    # never a proven non-match.
    folder = tmp_path / "results [Worker 1]"
    folder.mkdir()
    ours = folder / "TestProject.p01.tmp.hdf"
    theirs = tmp_path / "alias-share" / "TestProject.p01.tmp.hdf"
    real_exists = Path.exists

    def cached_exists(self, *args, **kwargs):
        if str(self) == str(ours):
            return False
        if str(self) == str(theirs):
            return True
        return real_exists(self, *args, **kwargs)

    def samefile(a, b):
        if Path(a).name.endswith(".tmp.hdf"):
            raise FileNotFoundError(str(b))
        return True  # the two folders are one folder

    monkeypatch.setattr(rascmdr_module.Path, "exists", cached_exists)
    monkeypatch.setattr(rascmdr_module.os.path, "samefile", samefile)
    process = SimpleNamespace(
        info={
            "name": "RasUnsteady.exe",
            "cmdline": ["RasUnsteady.exe", str(theirs), "x01"],
            "cwd": None,
        }
    )

    assert RasCmdr._rasunsteady_processes_reference_tmp_hdf(
        ours,
        [process],
    ) is None


def test_compute_plan_openmp_override_reaches_only_engine_environment(monkeypatch, tmp_path):
    ras_obj, _ = _make_skip_scenario(monkeypatch, tmp_path)
    launches = []
    shim_environment = {'PATH': 'private-wmic-path', 'KMP_AFFINITY': 'compact'}
    monkeypatch.setenv('KMP_AFFINITY', 'scatter')
    monkeypatch.setattr(RasCmdr, '_legacy_wmic_subprocess_env', staticmethod(lambda obj: (shim_environment, None)))

    class CapturingPopen:
        pid = 7654
        returncode = 0

        def __init__(self, argv, **kwargs):
            launches.append(kwargs)

        def wait(self, timeout=None):
            _write_synthetic_plan_result(ras_obj, "01")
            return self.returncode

        def poll(self):
            return self.returncode

    monkeypatch.setattr(rascmdr_module.subprocess, 'Popen', CapturingPopen)
    monkeypatch.setattr(RasCmdr, '_launcher_create_time', staticmethod(lambda pid: 456.75))
    result = RasCmdr.compute_plan('01', force_rerun=True, ras_object=ras_obj,
                                 dialog_watchdog=False, disable_omp_affinity=True)
    assert result.success
    assert len(launches) == 1
    assert launches[0]['env'] == {'PATH': 'private-wmic-path', 'KMP_AFFINITY': 'disabled'}
    assert shim_environment['KMP_AFFINITY'] == 'compact'
    assert rascmdr_module.os.environ['KMP_AFFINITY'] == 'scatter'
    assert result.execution_details['openmp_environment_overrides'] == {'KMP_AFFINITY': 'disabled'}


# --- Incomplete-run detection after a zero launcher exit -------------------
#
# A HEC-RAS 7.0.1 run once exited 0 after its solver stopped 2.4 h into a
# 48 h window, leaving a truncated plan HDF, and compute_plan reported
# success. These offline tests pin the wiring; the real-HEC-RAS regressions
# live in tests/test_compute_plan_incomplete_result.py.

_RUN_START = pd.Timestamp("2000-01-01 00:00:00").to_pydatetime()


def _write_plan_hdf_with_clock(
    path,
    *,
    declared_hours=48.0,
    output_hours=48.0,
    output_minutes=60,
    complete_process=True,
    base_output_interval=None,
    output_offsets_minutes=None,
):
    """Write a plan HDF whose output clock covers ``output_hours``.

    ``output_offsets_minutes`` replaces the regular clock with explicit
    output times, in minutes after the simulation start; repeated values
    model a seconds-only clock that repeats a timestamp.
    """
    from datetime import timedelta

    import numpy as np

    end = _RUN_START + timedelta(hours=declared_hours)
    if output_offsets_minutes is None:
        steps = int(round(output_hours * 60 / output_minutes))
        output_offsets_minutes = [
            output_minutes * index for index in range(steps + 1)
        ]
    stamps = [
        _RUN_START + timedelta(minutes=offset)
        for offset in output_offsets_minutes
    ]
    with h5py.File(path, "w") as hdf:
        info = hdf.create_group("Plan Data/Plan Information")
        info.attrs["Simulation Start Time"] = _RUN_START.strftime(
            "%d%b%Y %H:%M:%S"
        )
        info.attrs["Simulation End Time"] = end.strftime("%d%b%Y %H:%M:%S")
        if base_output_interval is not None:
            info.attrs["Base Output Interval"] = base_output_interval
        clock = hdf.create_group(
            "Results/Unsteady/Output/Output Blocks/Base Output/"
            "Unsteady Time Series"
        )
        # Strictly increasing numeric time, even where the seconds-only
        # stamps repeat.
        clock["Time"] = np.asarray(
            [
                (stamp - _RUN_START).total_seconds() / 86400.0
                + index * 1e-9
                for index, stamp in enumerate(stamps)
            ]
        )
        clock["Time Date Stamp"] = np.asarray(
            [stamp.strftime("%d%b%Y %H:%M:%S") for stamp in stamps],
            dtype="S19",
        )
        messages = b"Starting Unsteady Flow Computations\r\n"
        if complete_process:
            messages += (
                b"Finished Unsteady Flow Simulation\r\nComplete Process\t1\r\n"
            )
        hdf.require_group("Results/Summary").create_dataset(
            "Compute Messages (text)", data=np.array([messages])
        )
    return path


def _truncate(path, fraction=0.5):
    size = path.stat().st_size
    with open(path, "r+b") as stream:
        stream.truncate(int(size * fraction))
    return path


def _run_scenario(monkeypatch, tmp_path, write_result, *, verify=False):
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    hdf_path = tmp_path / "TestProject.p01.hdf"
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=lambda: write_result(hdf_path),
    )
    cancellations = []
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(
            lambda *args, **kwargs: cancellations.append(args)
            or _cancellation_outcome()
        ),
    )
    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=verify,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )
    return result, cancellations


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("verify", [False, True])
def test_compute_plan_fails_zero_exit_with_truncated_plan_hdf(
    monkeypatch, tmp_path, verify
):
    """Before the fix, verify=False returned success for this run."""
    result, _ = _run_scenario(
        monkeypatch,
        tmp_path,
        lambda path: _truncate(_write_plan_hdf_with_clock(path)),
        verify=verify,
    )

    assert result.success is False
    details = result.execution_details
    assert details["launcher_returncode"] == 0
    assert details["failure_stage"] == "result_completion"
    assert details["failure_type"] == "IncompletePlanResultError"
    evidence = details["completion_evidence"]
    assert evidence["complete"] is False
    assert evidence["failure_reason"] == "result_hdf_unreadable"
    assert evidence["hdf_readable"] is False
    assert "truncated" in evidence["hdf_open_error"]
    assert "result_hdf_unreadable" in result.failure_reason
    assert result.completion_verified is (False if verify else None)


@pytest.mark.synthetic_hdf_layout
def test_compute_plan_fails_zero_exit_with_short_simulation_window(
    monkeypatch, tmp_path
):
    """A readable HDF that stops 2.4 h into a 48 h window is not a success."""
    result, _ = _run_scenario(
        monkeypatch,
        tmp_path,
        lambda path: _write_plan_hdf_with_clock(
            path, output_hours=2.4, output_minutes=12
        ),
    )

    assert result.success is False
    evidence = result.execution_details["completion_evidence"]
    assert evidence["failure_reason"] == "simulation_window_incomplete"
    window = evidence["simulation_window"]
    assert window["window_complete"] is False
    assert window["observed_end"] == "2000-01-01T02:24:00"
    assert window["declared_end"] == "2000-01-03T00:00:00"
    assert "2.40 h of the 48.00 h" in result.failure_reason


@pytest.mark.synthetic_hdf_layout
def test_compute_plan_fails_zero_exit_without_complete_process(
    monkeypatch, tmp_path
):
    result, _ = _run_scenario(
        monkeypatch,
        tmp_path,
        lambda path: _write_plan_hdf_with_clock(path, complete_process=False),
    )

    assert result.success is False
    evidence = result.execution_details["completion_evidence"]
    assert evidence["failure_reason"] == "complete_process_missing"
    assert "Starting Unsteady Flow Computations" in evidence["failure_detail"]


@pytest.mark.synthetic_hdf_layout
def test_compute_plan_accepts_complete_plan_hdf_after_zero_exit(
    monkeypatch, tmp_path
):
    result, cancellations = _run_scenario(
        monkeypatch, tmp_path, _write_plan_hdf_with_clock
    )

    assert result.success is True
    assert result.failure_reason is None
    assert cancellations == []
    evidence = result.execution_details["completion_evidence"]
    assert evidence["complete"] is True
    assert evidence["complete_process_record"] is True
    assert evidence["simulation_window"]["window_complete"] is True


@pytest.mark.synthetic_hdf_layout
def test_simulation_window_allows_an_end_between_output_times(tmp_path):
    """HEC-RAS completes a 17-minute run whose 5-minute output stops at 15."""
    path = _write_plan_hdf_with_clock(
        tmp_path / "offcadence.p01.hdf",
        declared_hours=17 / 60,
        output_hours=15 / 60,
        output_minutes=5,
    )

    window = RasCmdr._inspect_simulation_window(path)

    assert window["status"] == "not_covered"
    assert window["window_complete"] is True
    assert window["shortfall_seconds"] == 120.0
    assert window["output_interval_seconds"] == 300.0
    assert RasCmdr._inspect_hdf_completion_evidence(path)["complete"] is True


@pytest.mark.synthetic_hdf_layout
def test_verify_completion_rejects_short_simulation_window(tmp_path):
    """skip_existing and verify=True must not credit a run that stopped early."""
    path = _write_plan_hdf_with_clock(
        tmp_path / "short.p01.hdf", output_hours=2.4, output_minutes=12
    )

    assert RasCmdr._verify_completion(path) is False
    assert RasCmdr._verify_completion(
        _write_plan_hdf_with_clock(tmp_path / "full.p01.hdf")
    ) is True


# --- Review follow-ups (PR #903) -------------------------------------------


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    ("base_output_interval", "expected"),
    [(None, None), ("5MIN", True), ("1MIN", False)],
)
def test_single_row_clock_uses_configured_interval_or_is_not_judged(
    tmp_path, base_output_interval, expected
):
    """A 2-minute run with 5-minute output stores only its first row."""
    path = _write_plan_hdf_with_clock(
        tmp_path / "short_run.p01.hdf",
        declared_hours=2 / 60,
        output_offsets_minutes=[0],
        base_output_interval=base_output_interval,
    )

    window = RasCmdr._inspect_simulation_window(path)

    assert window["row_count"] == 1
    assert window["shortfall_seconds"] == 120.0
    assert window["window_complete"] is expected
    evidence = RasCmdr._inspect_hdf_completion_evidence(path)
    assert evidence["complete"] is (expected is not False)
    if base_output_interval is None:
        assert window["output_interval_seconds"] is None
        assert "interval is unknown" in window["detail"]
    else:
        assert window["output_interval_source"] == "Base Output Interval"


@pytest.mark.synthetic_hdf_layout
def test_repeated_seconds_only_stamps_do_not_shrink_the_interval(tmp_path):
    """Distinct output times, not rows, set the inferred cadence."""
    path = _write_plan_hdf_with_clock(
        tmp_path / "repeats.p01.hdf",
        declared_hours=19 / 60,
        output_offsets_minutes=[0, 0, 0, 0, 5, 10, 15],
    )

    window = RasCmdr._inspect_simulation_window(path)

    # Seven rows would give 150 s; four distinct times give 300 s.
    assert window["output_interval_seconds"] == 300.0
    assert window["output_interval_source"] == "stored output times"
    assert window["shortfall_seconds"] == 240.0
    assert window["window_complete"] is True


@pytest.mark.synthetic_hdf_layout
def test_late_starting_clock_is_still_checked_for_an_early_end(tmp_path):
    late_short = _write_plan_hdf_with_clock(
        tmp_path / "late_short.p01.hdf",
        output_offsets_minutes=[60, 120],
        base_output_interval="1HOUR",
    )
    late_full = _write_plan_hdf_with_clock(
        tmp_path / "late_full.p01.hdf",
        output_offsets_minutes=[60, 48 * 60],
        base_output_interval="1HOUR",
    )

    short = RasCmdr._inspect_simulation_window(late_short)
    full = RasCmdr._inspect_simulation_window(late_full)

    assert short["reason"] == "start_not_observed"
    assert short["window_complete"] is False
    assert short["shortfall_seconds"] == 46 * 3600.0
    evidence = RasCmdr._inspect_hdf_completion_evidence(late_short)
    assert evidence["failure_reason"] == "simulation_window_incomplete"
    assert full["reason"] == "start_not_observed"
    assert full["window_complete"] is None
    assert RasCmdr._inspect_hdf_completion_evidence(late_full)["complete"] is True


@pytest.mark.synthetic_hdf_layout
def test_plan_information_must_be_a_group(tmp_path):
    path = tmp_path / "malformed.p01.hdf"
    with h5py.File(path, "w") as hdf:
        hdf.create_group("Plan Data").create_dataset(
            "Plan Information", data=[1]
        )
        hdf.require_group("Results/Summary").create_dataset(
            "Compute Messages (text)",
            data=[b"Complete Process\t1\r\n"],
        )

    evidence = RasCmdr._inspect_hdf_completion_evidence(path)

    assert evidence["plan_information_present"] is False
    assert evidence["complete"] is False
    assert evidence["failure_reason"] == "plan_information_missing"


@pytest.mark.synthetic_hdf_layout
def test_unreadable_hdf_evidence_keeps_only_the_file_name(tmp_path):
    folder = tmp_path / "private project folder"
    folder.mkdir()
    path = _truncate(_write_plan_hdf_with_clock(folder / "Model.p01.hdf"))

    evidence = RasCmdr._inspect_hdf_completion_evidence(path)

    assert evidence["failure_reason"] == "result_hdf_unreadable"
    assert "truncated" in evidence["hdf_open_error"]
    assert "Model.p01.hdf" in evidence["failure_detail"]
    for text in (evidence["hdf_open_error"], evidence["failure_detail"]):
        assert "private project folder" not in text
        assert str(tmp_path) not in text
    # Some h5py builds embed the file name in the open error.
    for message in (
        f"Unable to open file (name = '{path}', errno = 2)",
        f"cannot open {path} or {path.as_posix()} in {folder}",
    ):
        redacted = RasCmdr._redact_result_path(message, path)
        assert "Model.p01.hdf" in redacted
        assert "private project folder" not in redacted


@pytest.mark.synthetic_hdf_layout
def test_compute_message_read_errors(monkeypatch, tmp_path):
    """Expected read errors are recorded; unexpected ones propagate."""
    path = _write_plan_hdf_with_clock(tmp_path / "messages.p01.hdf")
    hdf_results_plan = importlib.import_module(
        "ras_commander.hdf.HdfResultsPlan"
    ).HdfResultsPlan

    def raise_os_error(_path):
        raise OSError(f"cannot read {path}")

    monkeypatch.setattr(
        hdf_results_plan,
        "get_compute_messages_hdf_only",
        staticmethod(raise_os_error),
    )
    evidence = RasCmdr._inspect_hdf_completion_evidence(path)
    assert evidence["compute_messages_present"] is False
    assert evidence["compute_messages_error"].startswith("OSError")
    assert str(tmp_path) not in evidence["compute_messages_error"]

    def raise_unexpected(_path):
        raise RuntimeError("unexpected reader failure")

    monkeypatch.setattr(
        hdf_results_plan,
        "get_compute_messages_hdf_only",
        staticmethod(raise_unexpected),
    )
    with pytest.raises(RuntimeError, match="unexpected reader failure"):
        RasCmdr._inspect_hdf_completion_evidence(path)


@pytest.mark.synthetic_hdf_layout
def test_compute_plan_fails_zero_exit_that_leaves_prior_hdf_unchanged(
    monkeypatch, tmp_path
):
    """A complete HDF from an earlier run cannot pass for this run."""
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    hdf_path = _write_plan_hdf_with_clock(tmp_path / "TestProject.p01.hdf")
    _patch_compute_launcher(monkeypatch, tmp_path, ras_obj)
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *args, **kwargs: _cancellation_outcome()),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert hdf_path.is_file()
    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "result_completion"
    evidence = details["completion_evidence"]
    assert evidence["hdf_updated_by_run"] is False
    assert evidence["failure_reason"] == "result_hdf_not_updated"
    assert "result_hdf_not_updated" in result.failure_reason


@pytest.mark.synthetic_hdf_layout
def test_compute_plan_reports_incomplete_hdf_after_nonzero_exit(
    monkeypatch, tmp_path
):
    """The incomplete HDF, not only the launcher code, is the failure."""
    ras_obj, _calls = _make_skip_scenario(monkeypatch, tmp_path)
    hdf_path = tmp_path / "TestProject.p01.hdf"
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        returncode=1,
        on_wait=lambda: _truncate(_write_plan_hdf_with_clock(hdf_path)),
    )
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *args, **kwargs: _cancellation_outcome()),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    details = result.execution_details
    assert details["launcher_returncode"] == 1
    assert details["failure_stage"] == "result_completion"
    assert details["failure_type"] == "IncompletePlanResultError"
    evidence = details["completion_evidence"]
    assert evidence["failure_reason"] == "result_hdf_unreadable"
    assert "result_hdf_unreadable" in result.failure_reason


# HEC-RAS 7.0.2 text for a finite-volume plan whose upstream flow hydrograph
# has no energy slope (JunctionHydraulics example, plan 04).
_FV_DATA_ERRORS_TEXT = (
    "Boundary at River: Split  Reach: Upper  RS: 101\n"
    "      Upstream flow hydrographs require an energy slope when computing "
    "with the finite volume methodology. This slope can be set on the flow "
    "hydrograph boundary editor.\n"
)


def _data_errors_scenario(monkeypatch, tmp_path, *, returncode=0, write_result=False):
    """Launch plan 01 with a launcher that writes data errors and exits."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    data_errors = tmp_path / "TestProject.p01.data_errors.txt"

    def write_data_errors():
        calls["ran"] = True
        data_errors.write_text(_FV_DATA_ERRORS_TEXT, encoding="utf-8")

    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        returncode=returncode,
        on_wait=write_data_errors,
        result_plan="01" if write_result else None,
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )
    return ras_obj, calls


@pytest.mark.parametrize("verify", [False, True])
def test_compute_plan_fails_when_hec_ras_writes_data_errors(
    monkeypatch,
    tmp_path,
    caplog,
    verify,
):
    """A zero exit with a new data-errors file and no HDF is a failed run."""
    ras_obj, calls = _data_errors_scenario(monkeypatch, tmp_path)

    with caplog.at_level(logging.ERROR, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            force_rerun=True,
            verify=verify,
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    assert calls["ran"] is True
    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert details["failure_type"] == "HecRasDataError"
    assert "Boundary at River: Split" in details["failure_detail"]
    assert details["data_errors"] == [
        "Boundary at River: Split Reach: Upper RS: 101: Upstream flow "
        "hydrographs require an energy slope when computing with the finite "
        "volume methodology. This slope can be set on the flow hydrograph "
        "boundary editor."
    ]
    assert "require an energy slope" in caplog.text


def test_compute_plan_ignores_unchanged_data_errors_from_an_earlier_run(
    monkeypatch,
    tmp_path,
):
    """A data-errors file left by an earlier run does not fail a good run."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    stale = tmp_path / "TestProject.p01.data_errors.txt"
    stale.write_text(_FV_DATA_ERRORS_TEXT, encoding="utf-8")

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert calls["ran"] is True
    assert result.success is True
    assert "data_errors" not in result.execution_details
    assert result.execution_details["failure_stage"] is None


def test_compute_plan_fails_when_run_rewrites_identical_data_errors(
    monkeypatch,
    tmp_path,
):
    """A rerun that rewrites the same error text fails despite an older HDF."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    _write_synthetic_plan_result(ras_obj, "01")
    data_errors = tmp_path / "TestProject.p01.data_errors.txt"
    data_errors.write_text(_FV_DATA_ERRORS_TEXT, encoding="utf-8")
    prior = data_errors.stat()

    def rewrite_identical_errors():
        calls["ran"] = True
        data_errors.write_text(_FV_DATA_ERRORS_TEXT, encoding="utf-8")
        bumped = prior.st_mtime_ns + 2_000_000_000
        os.utime(data_errors, ns=(bumped, bumped))

    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=rewrite_identical_errors,
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=False,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert calls["ran"] is True
    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert details["failure_type"] == "HecRasDataError"
    assert "require an energy slope" in details["data_errors"][0]


def test_compute_plan_fails_when_zero_exit_writes_no_result(
    monkeypatch,
    tmp_path,
):
    """Without verify, a zero exit that writes no plan HDF is not success."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=lambda: calls.__setitem__("ran", True),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert calls["ran"] is True
    assert result.success is False
    assert result.execution_details["failure_stage"] == "result_missing"
    assert result.execution_details["failure_type"] == "PlanResultMissingError"
    assert "TestProject.p01.hdf was not written" in (
        result.execution_details["failure_detail"]
    )
    # The completion check ran first and recorded the missing HDF without
    # failing; the missing-result check is the one failure reported.
    evidence = result.execution_details["completion_evidence"]
    assert evidence["hdf_exists"] is False
    assert evidence["complete"] is None
    assert evidence["failure_reason"] is None


@pytest.mark.parametrize("verify", [False, True])
def test_compute_plan_reports_data_errors_not_a_stale_plan_hdf(
    monkeypatch,
    tmp_path,
    verify,
):
    """Data errors are the one failure when a prior plan HDF is left unchanged.

    HEC-RAS does not touch the plan HDF of a rejected run. The completion
    check alone would call that HDF ``result_hdf_not_updated``; the data-errors
    check runs first and names the real cause.
    """
    write_minimal_plan_hdf(tmp_path / "TestProject.p01.hdf", marker="earlier")
    ras_obj, calls = _data_errors_scenario(monkeypatch, tmp_path)

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=verify,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert calls["ran"] is True
    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert details["failure_type"] == "HecRasDataError"
    assert "require an energy slope" in details["data_errors"][0]
    assert details["completion_evidence"] is None
    assert "Boundary at River: Split" in result.failure_reason


def test_compute_plan_records_data_errors_on_nonzero_launcher_exit(
    monkeypatch,
    tmp_path,
):
    """A nonzero exit still fails, and the data errors are recorded."""
    ras_obj, _calls = _data_errors_scenario(monkeypatch, tmp_path, returncode=1)
    monkeypatch.setattr(
        RasCmdr,
        "_wait_for_async_plan_completion",
        staticmethod(lambda *_args, **_kwargs: None),
    )

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "launcher_exit"
    assert "require an energy slope" in details["data_errors"][0]


class _RecordingCallback:
    """Record terminal callbacks in call order."""

    def __init__(self):
        self.events = []

    def on_exec_complete(self, plan_number, success, duration):
        self.events.append(("on_exec_complete", plan_number, success))

    def on_verify_result(self, plan_number, verified):
        self.events.append(("on_verify_result", plan_number, verified))


@pytest.mark.parametrize("verify", [False, True])
def test_compute_plan_data_errors_deliver_failed_terminal_callbacks(
    monkeypatch,
    tmp_path,
    verify,
):
    """A zero exit rejected for data errors reports failure to callbacks once."""
    ras_obj, calls = _data_errors_scenario(monkeypatch, tmp_path)
    callback = _RecordingCallback()

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        verify=verify,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=callback,
    )

    assert calls["ran"] is True
    assert result.success is False
    assert result.execution_details["failure_stage"] == "hec_ras_data_errors"
    expected = [("on_exec_complete", "01", False)]
    if verify:
        expected.append(("on_verify_result", "01", False))
    assert callback.events == expected


def test_compute_plan_missing_result_delivers_failed_exec_complete(
    monkeypatch,
    tmp_path,
):
    """A zero exit that writes no result reports failure to on_exec_complete."""
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    _patch_compute_launcher(
        monkeypatch,
        tmp_path,
        ras_obj,
        on_wait=lambda: calls.__setitem__("ran", True),
    )
    monkeypatch.setattr(
        RasCmdr,
        "cancel_plan_exact",
        staticmethod(lambda *_args, **_kwargs: _cancellation_outcome(True)),
    )
    callback = _RecordingCallback()

    result = RasCmdr.compute_plan(
        "01",
        force_rerun=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
        stream_callback=callback,
    )

    assert calls["ran"] is True
    assert result.success is False
    assert result.execution_details["failure_stage"] == "result_missing"
    assert callback.events == [("on_exec_complete", "01", False)]


def test_compute_plan_refuses_legacy_bridge_conversion_in_noninteractive_session(
    monkeypatch, tmp_path, caplog
):
    """Ras.exe would wait forever on the HEC-RAS 7 bridge-conversion modal."""
    from ras_commander import _legacy_bridge_preflight as bridge

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    plan_path = tmp_path / "TestProject.p01"
    plan_path.write_bytes(plan_path.read_bytes() + b"UNET Convert EG Bridges= 1" + bytes((13, 10)))
    before = plan_path.read_bytes()
    monkeypatch.setattr(
        bridge,
        "noninteractive_session_reason",
        lambda: "the process runs in Windows session 0",
    )

    with caplog.at_level(logging.DEBUG):
        result = RasCmdr.compute_plan(
            "01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False
        )

    assert result.success is False
    assert calls["ran"] is False
    assert plan_path.read_bytes() == before
    assert bridge.LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE in caplog.text


def test_compute_plan_runs_bridge_conversion_plan_in_interactive_session(
    monkeypatch, tmp_path
):
    from ras_commander import _legacy_bridge_preflight as bridge

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    plan_path = tmp_path / "TestProject.p01"
    plan_path.write_bytes(plan_path.read_bytes() + b"UNET Convert EG Bridges= 1" + bytes((13, 10)))
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: None)

    result = RasCmdr.compute_plan(
        "01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False
    )

    assert result.success is True
    assert calls["ran"] is True
