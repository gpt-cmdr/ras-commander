"""Offline end-to-end checks using synthetic HDF files and a simulated Wine process."""

import json
import os
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr
from ras_commander import _prepared_wine as runner
from ras_commander.remote import execute_request as cli

SOLVER = r"C:\HEC-RAS\7.0.2\x64\RasUnsteady.exe"
VERSION = "HEC-RAS 7.0.2"
PLAN = "River Test.p04.tmp.hdf"
START = b"01Jan2020 00:00:00"
END = b"01Jan2020 04:00:00"


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    root = tmp_path / "inputs"
    root.mkdir()
    seed = tmp_path / "seed"
    exe = seed / "drive_c" / "HEC-RAS" / "7.0.2" / "x64" / "RasUnsteady.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"simulated binary")
    (seed / "dosdevices").mkdir()
    (seed / "dosdevices" / "old").write_text("original mapping")
    (root / "River Test.b04").write_bytes(
        b"HEC-RAS 7.0.2\r\n  End Date/Time = 01Jan2020 0400\r\nZ:\\job\\Input\\test.dss\r\n"
    )
    (root / "River Test.x02").write_text(VERSION + "\nArrays\nEvent A\n")
    for name in ("River Test.c02", "River Test.ic", "test.dss", "River Test.p04.hdf"):
        (root / name).write_bytes(b"original")
    with h5py.File(root / PLAN, "w") as hdf:
        hdf.attrs["File Version"] = np.bytes_(VERSION)
        info = hdf.create_group("Plan Data/Plan Information").attrs
        info["Plan Filename"] = np.bytes_("River Test.p04")
        info["Plan ShortID"] = np.bytes_("Event A")
        info["Geometry Filename"] = np.bytes_("River Test.g02")
        info["Simulation Start Time"] = np.bytes_(START)
        info["Simulation End Time"] = np.bytes_(END)
        info["Time Window"] = np.bytes_(START + b" to " + END)
        params = hdf.create_group("Plan Data/Plan Parameters").attrs
        params["1D Cores"] = np.int32(0)
        params["2D Cores (per mesh)"] = np.array([0, 0], dtype="i4")
        hdf.create_group("Event Conditions").attrs["Completed Successfully"] = np.bytes_("True")
        hdf["Geometry/GeomPreprocess/Tables"] = [1]
    monkeypatch.setenv("WINEPREFIX", str(seed))
    monkeypatch.delenv("RAS_COMMANDER_WINE_PREFIX_SEED", raising=False)
    monkeypatch.delenv("RAS_COMMANDER_WINE_CPU_SHIM", raising=False)
    monkeypatch.delenv("KMP_AFFINITY", raising=False)
    monkeypatch.setenv("RAS_COMMANDER_RAS_UNSTEADY_EXE", SOLVER)
    monkeypatch.setenv("WINE", "wine-test")
    monkeypatch.setattr(cli, "_is_linux", lambda: True)
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    monkeypatch.setattr(cli, "_free_x_display", lambda: 812)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {4, 6}, raising=False)
    return root


@pytest.fixture
def process(bundle, monkeypatch):
    state = SimpleNamespace(calls=[], shutdown=[], links={}, code=0, outcome="ok")

    # Windows does not permit a colon in a drive-link filename.
    def link(path, target, **kwargs):
        state.links[path] = target

    if os.name == "nt":
        monkeypatch.setattr(Path, "symlink_to", link)

    def launch(command, *, cwd, env, stdout, stderr, stdin, start_new_session):
        prefix = Path(env["WINEPREFIX"])
        assert prefix.is_dir() and not (prefix / "dosdevices" / "old").exists()
        for letter, target in (("z:", cwd.parent.parent), ("c:", prefix / "drive_c")):
            drive = prefix / f"dosdevices/{letter}"
            assert (state.links[drive] if os.name == "nt" else drive.resolve()) == target
        assert cwd.parts[-2:] == ("job", "Input")
        assert not (cwd / "River Test.p04.hdf").exists()
        assert (cwd / "River Test.ic").is_file() and (cwd / "River Test.c02").is_file()
        assert (cwd / "test.dss").read_bytes() == b"original"
        (cwd / "test.dss").write_text(str(cwd))
        assert start_new_session and stderr == subprocess.STDOUT and stdin == subprocess.DEVNULL
        state.calls.append((command, cwd, env))
        version = b"7.0.1" if state.outcome == "version" else b"7.0.2"
        stdout.write(b"Performing Unsteady Flow Simulation  \x1b[32mHEC-RAS " + version + b"\r\n")
        stdout.write(b"Finished Unsteady Flow Simulation\r\n")
        if state.outcome == "error":
            stdout.write(b"fatal error\n")
        if state.outcome == "missing":
            (cwd / PLAN).unlink()
        elif state.outcome != "empty":
            with h5py.File(cwd / PLAN, "r+") as hdf:
                info = hdf["Plan Data/Plan Information"].attrs
                end = info["Simulation End Time"]
                summary = hdf.create_group("Results/Unsteady/Summary")
                summary.attrs["Solution"] = np.bytes_(
                    "Failed" if state.outcome == "failed" else "Unsteady Finished Successfully"
                )
                group = hdf.create_group(
                    "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
                )
                if state.outcome == "short":
                    end = b"01Jan2020 01:00:00"
                group["Time Date Stamp"] = [START, end]
                group["Time"] = [0.0, 1.0 / 24]
        return SimpleNamespace(returncode=state.code, poll=lambda: state.code)

    def shutdown(command, *, env, **kwargs):
        state.shutdown.append((command, env["WINEPREFIX"]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subprocess, "run", shutdown)
    return state


def test_full_trial(bundle, tmp_path, process, monkeypatch):
    monkeypatch.setenv("OMP_NUM_THREADS", "99")
    result = RasCmdr.compute_plan_prepared_wine(
        str(bundle / PLAN),
        tmp_path / "trial",
        num_cores=2,
        cpu_ids=[4, 6],
        simulation_hours=1.5,
        max_runtime=60,
    )
    details = result.execution_details
    assert result.success, details
    assert result.completion_verified is None
    command, work, env = process.calls[0]
    assert command[:5] == ["taskset", "-c", "4,6", "script", "-qefc"]
    assert shlex.split(command[5]) == [
        "xvfb-run",
        "-n",
        "812",
        "wine-test",
        SOLVER,
        rf"Z:\job\Input\{PLAN}",
        "x02",
    ]
    assert env["OMP_NUM_THREADS"] == env["MKL_NUM_THREADS"] == "2"
    assert env["KMP_AFFINITY"] == "disabled" and env["WINEARCH"] == "win64"
    assert "winedbg.exe=d" in env["WINEDLLOVERRIDES"]
    assert os.environ["OMP_NUM_THREADS"] == "99"
    assert not Path(env["WINEPREFIX"]).exists()
    assert process.shutdown == [(["wineserver", flag], env["WINEPREFIX"]) for flag in ("-k", "-w")]
    assert details["returncode"] == 0 and details["wall_seconds"] >= 0
    assert Path(details["log_path"]).is_file()
    assert Path(details["result_hdf"]) == work / "River Test.p04.hdf"
    with h5py.File(details["result_hdf"]) as hdf:
        params = hdf["Plan Data/Plan Parameters"].attrs
        assert params["1D Cores"] == 2
        assert params["2D Cores (per mesh)"].tolist() == [2, 2]
        assert hdf["Plan Data/Plan Information"].attrs["Time Window"].endswith(b"01:30:00")
    assert b"0130\r\n" in (work / "River Test.b04").read_bytes()
    assert b"0400\r\n" in (bundle / "River Test.b04").read_bytes()
    with h5py.File(bundle / PLAN) as hdf:
        assert hdf["Plan Data/Plan Parameters"].attrs["1D Cores"] == 0
        assert "Results" not in hdf


def test_parallel_dss_and_prefix_isolation(bundle, tmp_path, process):
    def run(index):
        return RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / str(index), num_cores=8)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, range(8)))
    assert all(results), [r.execution_details for r in results]
    assert len({env["WINEPREFIX"] for _, _, env in process.calls}) == 8
    for _, work, env in process.calls:
        assert (work / "test.dss").read_text() == str(work)
        assert env["OMP_NUM_THREADS"] == "2"
    assert (bundle / "test.dss").read_bytes() == b"original"
    assert (tmp_path / "seed/dosdevices/old").is_file()


@pytest.mark.parametrize("file", [PLAN, "River Test.b04", "River Test.x02"])
@pytest.mark.parametrize("empty", [False, True])
def test_required_files(bundle, tmp_path, file, empty):
    if empty:
        (bundle / file).write_bytes(b"")
    else:
        (bundle / file).unlink()
    with pytest.raises(FileNotFoundError):
        RasCmdr.compute_plan_prepared_wine(bundle / PLAN, tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


def test_bad_suffix_and_ambiguous_discovery(bundle, tmp_path):
    extra = bundle / "River Test.p4.tmp.hdf"
    extra.touch()
    with pytest.raises(ValueError, match="exactly one"):
        RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial")
    with pytest.raises(ValueError, match="p##"):
        RasCmdr.compute_plan_prepared_wine(extra, tmp_path / "trial")


@pytest.mark.parametrize("value", [r"Z:\shared\file.dss", r"..\output.dss", r"\\files\out.dss"])
def test_reject_external_dss(bundle, tmp_path, value):
    (bundle / "River Test.b04").write_text(f"{VERSION}\n{value}\n")
    with pytest.raises(ValueError, match="DSS"):
        RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial")


@pytest.mark.parametrize(
    "options",
    [
        {"num_cores": 0},
        {"cpu_ids": [3]},
        {"cpu_ids": [4, 4]},
        {"max_runtime": -1},
        {"simulation_hours": 0},
        {"simulation_hours": 0.001},
        {"wine_prefix": "missing"},
        {"ras_unsteady_exe": "missing.exe"},
    ],
)
def test_invalid_options(bundle, tmp_path, options):
    with pytest.raises(ValueError):
        RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial", **options)
    assert not (tmp_path / "trial").exists()


@pytest.mark.parametrize(
    "outcome,code,stage",
    [
        ("version", 0, "result_verification"),
        ("ok", 8, "unsteady_solver"),
        ("error", 0, "result_verification"),
        ("empty", 0, "result_verification"),
        ("missing", 0, "result_verification"),
        ("failed", 0, "result_verification"),
        ("short", 0, "result_verification"),
    ],
)
def test_failed_trial(bundle, tmp_path, process, outcome, code, stage):
    process.outcome, process.code = outcome, code
    result = RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial")
    assert not result and result.failure_reason
    assert result.execution_details["failure_stage"] == stage
    assert result.execution_details["returncode"] == code
    assert "result_hdf" not in result.execution_details
    assert Path(result.execution_details["log_path"]).exists()


def test_timeout_kills_group_and_private_server(bundle, tmp_path, process, monkeypatch):
    killed = []
    child = SimpleNamespace(pid=45, poll=lambda: None, wait=lambda: None, returncode=-9)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kw: child)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append(pid), raising=False)
    monkeypatch.setattr(runner.signal, "SIGKILL", 9, raising=False)
    result = RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial", max_runtime=0.001)
    assert not result and "timed out" in result.failure_reason
    assert killed == [45] and process.shutdown[0][0] == ["wineserver", "-k"]


def test_cli(bundle, tmp_path, process, capsys):
    args = ["execute-prepared-wine", str(bundle), str(tmp_path / "trial"), "--num-cores", "2"]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["success"]
    assert cli.main(args) == 2
    assert "new destination" in capsys.readouterr().err
    process.code = 1
    args[2] = str(tmp_path / "second")
    assert cli.main(args) == 1


@pytest.mark.parametrize(
    "problem", ["version", "plan", "geometry", "results", "event", "boundary", "identifier"]
)
def test_reject_unrelated_or_incomplete_inputs(bundle, tmp_path, problem):
    with h5py.File(bundle / PLAN, "r+") as hdf:
        info = hdf["Plan Data/Plan Information"].attrs
        if problem == "version":
            hdf.attrs["File Version"] = np.bytes_("HEC-RAS 7.0.1")
        elif problem == "plan":
            info["Plan Filename"] = np.bytes_("River Test.p09")
        elif problem == "geometry":
            info["Geometry Filename"] = np.bytes_("Other.g02")
        elif problem == "results":
            hdf.create_group("Results")
        elif problem == "event":
            del hdf["Event Conditions"]
        elif problem == "boundary":
            (bundle / "River Test.b04").write_text("HEC-RAS 6.6\n")
        elif problem == "identifier":
            info["Plan ShortID"] = np.bytes_("Event B")
    with pytest.raises(ValueError):
        RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


def test_runtime_configuration(bundle, tmp_path, process, monkeypatch):
    seed = Path(os.environ["WINEPREFIX"])
    monkeypatch.delenv("WINEPREFIX")
    monkeypatch.delenv("RAS_COMMANDER_RAS_UNSTEADY_EXE")
    destination = tmp_path / "trial"
    with pytest.raises(ValueError, match="WINEPREFIX"):
        RasCmdr.compute_plan_prepared_wine(bundle, destination)
    monkeypatch.setenv("RAS_COMMANDER_WINE_PREFIX_SEED", str(seed))
    with pytest.raises(ValueError, match="ras_unsteady_exe"):
        RasCmdr.compute_plan_prepared_wine(bundle, destination)
    exe = seed / "drive_c/HEC-RAS/7.0.2/x64/RasUnsteady.exe"
    result = RasCmdr.compute_plan_prepared_wine(
        bundle, destination, ras_unsteady_exe=exe, wine_binary="wine64"
    )
    assert result and "wine64" in shlex.split(process.calls[0][0][2])


def test_missing_wine_binary(bundle, tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: None if name == "missing-wine" else name)
    with pytest.raises(RuntimeError, match="missing-wine"):
        RasCmdr.compute_plan_prepared_wine(
            bundle,
            tmp_path / "trial",
            wine_binary="missing-wine",
            ras_unsteady_exe=SOLVER,
            wine_prefix=tmp_path / "seed",
        )


def test_bad_time_window_stops_before_launch(bundle, tmp_path, process):
    result = RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial", simulation_hours=5)
    assert not result and result.execution_details["failure_stage"] == "project_staging"
    assert not process.calls


def test_console_limit(bundle, tmp_path, process, monkeypatch):
    monkeypatch.setattr(runner, "_MAX_LOG_BYTES", 10)
    result = RasCmdr.compute_plan_prepared_wine(bundle, tmp_path / "trial")
    assert not result and "console output" in result.failure_reason
    assert len(process.shutdown) == 2


def test_real_subprocess_capture(tmp_path):
    """Exercise the command supervisor with a local child and no Wine installation."""
    details = {}
    log = tmp_path / "command.log"
    child = "import os, sys; print(os.environ['TRIAL']); print('diagnostic', file=sys.stderr)"
    runner._run_command(
        [sys.executable, "-c", child],
        tmp_path,
        {**os.environ, "TRIAL": "stdout"},
        log,
        30,
        details,
    )
    assert details["returncode"] == 0 and details["wall_seconds"] > 0
    assert set(log.read_text().splitlines()) == {"stdout", "diagnostic"}
