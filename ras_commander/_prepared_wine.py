"""Standalone HEC-RAS 7.0.2 solver execution for Linux Python."""

from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path, PureWindowsPath

import h5py

from .ComputeResults import ComputeResult
from .fast_hdf import release_native_sessions
from .LoggingConfig import get_logger
from .RasApptainer import check_solver_ready
from .RasCmdr import RasCmdr
from .remote import execute_request as wine

logger = get_logger(__name__)
_RELEASE = (7, 0, 2)
_INPUT = PureWindowsPath("Z:/job/Input")
_MAX_LOG_BYTES = 50 * 1024 * 1024


def _text(value) -> str:
    return value.decode("latin-1") if isinstance(value, bytes) else str(value)


def _bundle(source: Path) -> tuple[Path, str, str, str, list[Path]]:
    if source.is_dir():
        matches = [p for p in source.iterdir() if p.name.lower().endswith(".tmp.hdf")]
        if len(matches) != 1:
            raise ValueError("Supply a directory with exactly one .tmp.hdf or select the file")
        source = matches[0]
    match = re.fullmatch(r'([^\\/:*?"<>|]+)\.p([0-9]{2})\.tmp\.hdf', source.name, re.IGNORECASE)
    if not match:
        raise ValueError("Expected a prepared plan named <project>.p##.tmp.hdf")
    name, plan = match.groups()
    if not source.is_file() or not source.stat().st_size:
        raise FileNotFoundError(f"Missing or empty prepared HDF: {source}")
    if RasCmdr._tmp_hdf_ras_release(source) != _RELEASE:
        raise ValueError(f"{source.name} must be a readable HEC-RAS 7.0.2 HDF")
    with h5py.File(source, "r", locking=False) as hdf:
        if "Results" in hdf:
            raise ValueError("Use a pre-solve HDF without Results")
        info = hdf.get("Plan Data/Plan Information")
        if (
            info is None
            or _text(info.attrs.get("Plan Filename", "")).casefold() != f"{name}.p{plan}".casefold()
        ):
            raise ValueError("Plan Filename does not match the prepared HDF")
        geom = re.fullmatch(
            re.escape(name) + r"\.g([0-9]{2})", _text(info.attrs.get("Geometry Filename", "")), re.IGNORECASE
        )
        if not geom:
            raise ValueError("Expected Geometry Filename for this project ending in .g##")
        geometry = geom[1]
        short_id = _text(info.attrs.get("Plan ShortID", "")).strip()

    files = {}
    for path in source.parent.iterdir():
        key = path.name.casefold()
        if key in files:
            raise ValueError(f"Ambiguous filenames under Wine: {path.name}")
        files[key] = path
    inputs = [source]
    for suffix in (f"b{plan}", f"x{geometry}"):
        filename = f"{name}.{suffix}"
        path = files.get(filename.casefold())
        if not path or not path.is_file() or not path.stat().st_size:
            raise FileNotFoundError(f"Missing or empty prepared input: {filename}")
        with path.open(encoding="latin-1") as stream:
            if RasCmdr._ras_release_tuple(stream.readline()) != _RELEASE:
                raise ValueError(f"{path.name} must be compiled with HEC-RAS 7.0.2")
            if suffix.startswith("x"):
                stream.readline()
                if short_id and stream.readline().strip() != short_id:
                    raise ValueError(f"{path.name} does not match the plan short identifier")
            else:
                for line in stream:
                    value = line.strip().strip('"')
                    if value.lower().endswith(".dss"):
                        target = PureWindowsPath(value)
                        if ".." in target.parts or (target.anchor and not target.is_relative_to(_INPUT)):
                            raise ValueError(f"{path.name} requires a relative or {_INPUT} DSS path")
        inputs.append(path)
    problems = check_solver_ready(source)
    if problems:
        raise ValueError("Prepared HDF is not solver-ready: " + ", ".join(problems))
    for key, path in files.items():
        if path.is_file() and (
            key.endswith((".ic", ".dss", ".rst")) or key == f"{name}.c{geometry}".casefold()
        ):
            inputs.append(path)
    return source, name, plan, geometry, inputs


def _shorten(staged: Path, boundary: Path, hours: float) -> None:
    """Keep the boundary file and fixed-width HDF time records in agreement."""
    from .hdf.HdfUtils import HdfUtils

    raw = boundary.read_bytes()
    matches = list(re.finditer(rb"(?im)^[ \t]*End Date/Time[ \t]*=[ \t]*(\d{2}[a-z]{3}\d{4} \d{4})", raw))
    if len(matches) != 1:
        raise ValueError(f"Expected one End Date/Time in {boundary.name}")
    match = matches[0]
    with h5py.File(staged, "r+") as hdf:
        attrs = hdf["Plan Data/Plan Information"].attrs
        start_text = _text(attrs["Simulation Start Time"])
        start = HdfUtils.parse_ras_datetime(start_text)
        old_end = HdfUtils.parse_ras_datetime(_text(attrs["Simulation End Time"]))
        if HdfUtils.parse_ras_window_datetime(match[1].decode()) != old_end:
            raise ValueError("Boundary and HDF simulation end times disagree")
        end = start + timedelta(minutes=round(hours * 60))
        if end > old_end or end.second:
            raise ValueError("The shortened end must be a whole minute within the prepared window")
        end_text = end.strftime("%d%b%Y %H:%M:%S")
        for key, text in (("Simulation End Time", end_text), ("Time Window", f"{start_text} to {end_text}")):
            if len(_text(attrs[key])) != len(text):
                raise ValueError(f"Unexpected width for {key}")
            attrs.modify(key, text.encode())
            if _text(attrs[key]) != text:
                raise ValueError(f"Could not update {key}")
    boundary.write_bytes(raw[: match.start(1)] + end.strftime("%d%b%Y %H%M").encode() + raw[match.end(1) :])


def _solver(seed: Path, setting: str | Path | None) -> tuple[PureWindowsPath, str]:
    if not setting:
        raise ValueError("Set ras_unsteady_exe or RAS_COMMANDER_RAS_UNSTEADY_EXE")
    drive = seed / "drive_c"
    if drive.is_symlink() or not drive.is_dir():
        raise ValueError("Wine prefix must contain a private drive_c directory")
    windows = PureWindowsPath(setting)
    path = Path(setting)
    if windows.drive.lower() == "c:" and windows.is_absolute():
        path = drive.joinpath(*windows.parts[1:])
    path = path.resolve()
    if not path.is_relative_to(drive) or path.name.lower() != "rasunsteady.exe":
        raise ValueError("Select the 7.0.2 RasUnsteady.exe inside the Wine seed drive_c")
    if not path.is_file() or not path.stat().st_size:
        raise FileNotFoundError(f"Missing or empty RasUnsteady.exe: {path}")
    version = RasCmdr._ras_release_tuple(path.parent.parent.name)
    if version and version != _RELEASE:
        raise ValueError("Expected a HEC-RAS 7.0.2 installation")
    _, digest = RasCmdr._resolve_executable_provenance(path)
    return PureWindowsPath("C:/", *path.relative_to(drive).parts), digest


def _copy_prefix(seed: Path, prefix: Path, trial: Path) -> None:
    """Rebuild drive links so even an absolute DSS output stays private."""
    shutil.copytree(
        seed,
        prefix,
        symlinks=True,
        ignore=lambda folder, names: ["dosdevices"] if Path(folder) == seed else [],
    )
    (prefix / "dosdevices").mkdir()
    (prefix / "dosdevices/c:").symlink_to(prefix / "drive_c", target_is_directory=True)
    (prefix / "dosdevices/z:").symlink_to(trial, target_is_directory=True)


def _run_command(
    command: list[str], work: Path, env: dict, log: Path, timeout: float | None, details: dict
) -> None:
    """Bound both runtime and PTY output, including a hung console writer."""
    start = time.monotonic()
    with log.open("wb") as output:
        proc = subprocess.Popen(
            command,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            while proc.poll() is None:
                if log.stat().st_size > _MAX_LOG_BYTES:
                    raise RuntimeError("Wine console output exceeded 50 MiB")
                if timeout is not None and time.monotonic() - start >= timeout:
                    raise subprocess.TimeoutExpired(command, timeout)
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            details.update(returncode=proc.returncode, wall_seconds=time.monotonic() - start)
    if proc.returncode:
        raise RuntimeError(f"Wine solver command exited with code {proc.returncode}")
    if log.stat().st_size > _MAX_LOG_BYTES:
        raise RuntimeError("Wine console output exceeded 50 MiB")


def run_prepared(
    tmp_hdf: str | Path,
    dest_folder: str | Path,
    *,
    ras_unsteady_exe: str | Path | None,
    wine_prefix: str | Path | None,
    wine_binary: str | Path | None,
    num_cores: int,
    cpu_ids: Iterable[int] | None,
    max_runtime: float | None,
    simulation_hours: float | None,
) -> ComputeResult:
    """Stage and run one solver-only trial for RasCmdr.compute_plan_prepared_wine."""
    if not wine._is_linux():
        raise OSError("Prepared Wine execution requires Linux Python")
    source, name, plan, geometry, inputs = _bundle(Path(tmp_hdf).resolve())
    timeout = RasCmdr._normalize_max_runtime(max_runtime)
    if simulation_hours is not None and (
        isinstance(simulation_hours, bool)
        or not isinstance(simulation_hours, (int, float))
        or not math.isfinite(simulation_hours)
        or simulation_hours <= 0
        or not float(simulation_hours * 60).is_integer()
    ):
        raise ValueError("simulation_hours must be a positive duration in whole minutes")
    cores = RasCmdr._effective_linux_core_count(num_cores)
    bind = []
    if cpu_ids is not None:
        ids = list(cpu_ids)
        if (
            not ids
            or any(type(n) is not int or n < 0 for n in ids)
            or len(set(ids)) != len(ids)
            or len(ids) < cores
        ):
            raise ValueError("Provide distinct nonnegative cpu_ids for at least num_cores CPUs")
        if hasattr(os, "sched_getaffinity") and not set(ids) <= os.sched_getaffinity(0):
            raise ValueError("cpu_ids must be inside the process affinity mask")
        bind = [wine._required_tool("taskset"), "-c", ",".join(map(str, ids))]

    seed_value = wine_prefix or os.getenv("RAS_COMMANDER_WINE_PREFIX_SEED") or os.getenv("WINEPREFIX")
    if not seed_value or not Path(seed_value).is_dir():
        raise ValueError("Set wine_prefix, RAS_COMMANDER_WINE_PREFIX_SEED or WINEPREFIX to a seed directory")
    seed = Path(seed_value).resolve()
    solver, digest = _solver(seed, ras_unsteady_exe or os.getenv("RAS_COMMANDER_RAS_UNSTEADY_EXE"))
    tools = {key: wine._required_tool(key) for key in ("script", "xvfb-run", "wineserver")}
    binary = wine._required_tool(str(wine_binary or os.getenv("WINE") or "wine"))
    if os.path.dirname(binary):
        binary = str(Path(binary).absolute())
    shim = wine._wine_cpu_shim()
    destination = Path(dest_folder)
    trial = destination.resolve()
    if (
        trial.exists()
        or destination.is_symlink()
        or trial.is_relative_to(source.parent)
        or trial.is_relative_to(seed)
    ):
        raise ValueError("Use a new destination outside the source bundle and Wine prefix")
    trial.mkdir(mode=0o700, parents=True)
    work = trial.joinpath(*_INPUT.parts[1:])
    staged = work / source.name
    log = trial / "solver.log"
    details = {
        "engine": "precompiled_wine",
        "result_scope": "unsteady_solver",
        "selected_executable_path": str(solver),
        "selected_executable_sha256": digest,
        "work_dir": str(work),
        "log_path": str(log),
        "requested_cores": int(num_cores),
    }
    stage = "project_staging"
    try:
        work.mkdir(parents=True)
        for path in inputs:
            shutil.copyfile(path, work / path.name)
        details["compiled_cores"] = RasCmdr._set_linux_hdf_num_cores(staged, cores)
        if simulation_hours is not None:
            _shorten(staged, work / inputs[1].name, simulation_hours)
            details["simulation_hours"] = simulation_hours
        with tempfile.TemporaryDirectory(prefix=".ras-wine-", dir=trial.parent) as runtime:
            prefix = Path(runtime) / "prefix"
            _copy_prefix(seed, prefix, trial)
            env = dict(
                os.environ,
                WINEPREFIX=str(prefix),
                WINEARCH="win64",
                WINEDEBUG="-all",
                OMP_NUM_THREADS=str(cores),
                MKL_NUM_THREADS=str(cores),
            )
            env.setdefault("TERM", "dumb")
            env["WINEDLLOVERRIDES"] = wine._disable_wine_debugger(env.get("WINEDLLOVERRIDES", ""))
            wine._disable_openmp_affinity(env)
            if shim is not None:
                env["LD_PRELOAD"] = f"{shim} {env.get('LD_PRELOAD', '')}".strip()
            args = RasCmdr._native_solver_arguments(
                "tmphdf",
                tmp_hdf=str(_INPUT / staged.name),
                project_name=name,
                plan_number=plan,
                geom_number=geometry,
            )
            # The Fortran console writer needs a PTY. script -e propagates the exit code.
            inner = [*wine._xvfb_command(tools["xvfb-run"]), binary, str(solver), *args]
            command = [*bind, tools["script"], "-qefc", shlex.join(inner), os.devnull]
            details["command"] = command
            stage = "unsteady_solver"
            try:
                _run_command(command, work, env, log, timeout, details)
            finally:
                # script can create a new session. Stop only this prefix's server
                # before removing it, including after timeout or a console flood.
                subprocess.run(
                    [tools["wineserver"], "-k"],
                    env=env,
                    timeout=10,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                wine._shutdown_wineserver(tools["wineserver"], env)
        stage = "result_verification"
        # Wine decorates a PTY with cursor and title sequences. Strip them so
        # they cannot mask an error marker or break the version banner.
        console = re.sub(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07)", b"", log.read_bytes())
        log.write_bytes(console)
        banner = re.search(
            rb"Performing Unsteady Flow Simulation[ \t]+HEC-RAS[^\r\n]*", console, re.IGNORECASE
        )
        if not banner or RasCmdr._ras_release_tuple(banner[0]) != _RELEASE:
            raise RuntimeError("Solver log does not identify HEC-RAS 7.0.2")
        RasCmdr._verify_precompiled_result(log, staged, plan)
        stage = "result_publication"
        release_native_sessions(work)
        result = work / f"{name}.p{plan}.hdf"
        staged.replace(result)
        details["compiled_cores"]["path"] = details["result_hdf"] = str(result)
    except (
        AttributeError,
        KeyError,
        OSError,
        OverflowError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        logger.error("Prepared Wine plan %s failed at %s. %s", plan, stage, exc)
        details.update(failure_stage=stage, failure_detail=str(exc))
        return ComputeResult(False, completion_verified=False, execution_details=details)
    return ComputeResult(True, execution_details=details)
