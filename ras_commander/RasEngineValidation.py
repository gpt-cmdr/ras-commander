"""Validate individual Rust engine stages against a native HEC-RAS reference."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from tempfile import gettempdir, mkdtemp
from typing import Literal

import h5py
import numpy as np

from . import __version__
from ._engine_validation_compare import Difference, NativeIncomplete, compare_artifacts
from ._preprocess_validation import _event_condition_errors
from .Decorators import log_call
from .ExecutionArtifacts import get_plan_result_artifact_paths, remove_plan_execution_artifacts
from .LoggingConfig import get_logger
from .RasCmdr import RasCmdr
from .RasFastUnsteady import _contains, _copy_project, _resolve_cli, _source_input_paths, _source_plan
from .RasPlan import RasPlan
from .RasPreprocess import RasPreprocess
from .RasPrj import RasPrj, get_ras_exe, ras, read_file_with_fallback_encoding
from .RasUtils import RasUtils

logger = get_logger(__name__)

Stage = Literal["geometry", "precompute", "unsteady"]
Status = Literal["bitwise", "L1", "L2", "partial", "refused", "mismatch", "native_incomplete", "not_run"]
Tolerances = Mapping[str, Mapping[str, float]]

_ENGINE = {
    "geometry": "ras-commander-fast-preprocess",
    "precompute": "ras-commander-fast-precompute",
    "unsteady": "ras-commander-fast-unsteady",
}
_ARTIFACTS = {
    "geometry": {"geometry_hdf": "/"},
    "precompute": {"plan_hdf": "/", "boundary_sidecar": None, "execution_sidecar": None},
    "unsteady": {"results_hdf": "/Results/Unsteady"},
}
_VERSION = re.compile(r"\b\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?\b")
_NATIVE_NAMES = {"ras.exe", "rasprocess.exe", "rasunsteady.exe", "rasgeompreprocess.exe"}
_REFUSAL_KEY = re.compile(r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*")


@dataclass
class EngineValidationResult:
    """Local stage result and the path to its shareable-format JSON receipt.

    Local differences include logical HDF paths. The receipt hashes those
    paths, including user-defined area and reach names, and stores no values
    from model tables or attributes.
    """

    stage: Stage
    status: Status
    receipt_path: Path
    differences: list[Difference] = field(default_factory=list)
    refusal_keys: list[str] = field(default_factory=list)
    native_issue: str | None = None


def _hash(path):
    return RasCmdr._artifact_sha256(Path(path))


def _version(text):
    match = _VERSION.search(str(text))
    if match is None:
        raise ValueError("Executable did not provide a recognized version")
    return match.group()


def _project_identity(source, number, flow_prefix):
    # Include the standard plan inputs using the same file resolution as the
    # fast-unsteady adapter. Optional companions are identified by role.
    inputs = _source_input_paths(source, number)
    roles = ("project", "plan", "geometry_text", "geometry_hdf", "flow")
    companions = (("rasmap", Path(source.prj_file).with_suffix(".rasmap")),
                  ("flow_hdf", Path(str(inputs[-1]) + ".hdf")))
    hashes = {}
    for role, path in (*zip(roles, inputs), *companions):
        if path.is_file():
            if not _contains(Path(source.project_folder), path.resolve()):
                raise ValueError(f"The selected {role} input must be inside the project folder")
            hashes[role] = _hash(path)
    if not {"project", "plan", "geometry_text", "flow"} <= hashes.keys():
        raise ValueError("The selected plan is missing required project, geometry or flow files")
    return {
        "sha256": sha256(json.dumps(hashes, sort_keys=True).encode("utf-8")).hexdigest(),
        "input_sha256": hashes,
        "features": {"flow": {"u": "unsteady", "f": "steady"}.get(flow_prefix, "other"),
                     "geometry_type": _geometry_type(source, number)},
    }


def _geometry_type(source, number):
    rows = source.plan_df.loc[source.plan_df["plan_number"] == number]
    value = str(rows.iloc[0].get("geometry_type", "")).lower() if len(rows) == 1 else ""
    return {"1d": "1d", "2d": "2d", "1d/2d": "mixed"}.get(value, "unknown")


def _require_local_output(flow_path):
    """Guard the DSS output path before executing a copied flow file."""
    text, _ = read_file_with_fallback_encoding(flow_path)
    if text is None:
        raise ValueError("Could not inspect the selected flow file for DSS output")
    records = iter(line.strip() for line in text.splitlines() if line.strip())
    for record in records:
        key, _, value = record.partition("=")
        if key.rstrip().casefold() != "write dss file" or value.strip().upper() != "T":
            continue
        path = PureWindowsPath(next(records, "").strip('"'))
        if path.anchor or ".." in path.parts:
            raise ValueError("Set the flow file's DSS output to a path inside the model folder")


def _runtime(source, stage):
    executable = Path(source.ras_exe_path)
    if not executable.is_file():
        raise FileNotFoundError("Initialize the project with an installed HEC-RAS executable")
    selected = RasCmdr._ras_version_tuple(source)
    if selected is None:
        raise ValueError("Could not identify the selected HEC-RAS version")
    version = ".".join(map(str, selected))
    identity = {"version": version, "ras_sha256": _hash(executable)}
    # Record the common native stage binaries when the installation exposes them.
    for role, name in (
        ("process_sha256", "RasProcess.exe"),
        ("geometry_sha256", "RasGeomPreprocess.exe"),
        ("solver_sha256", "RasUnsteady.exe"),
        ("mapper_sha256", "RasMapper.exe"),
        ("mapper_library_sha256", "RasMapperLib.dll"),
    ):
        for folder in (executable.parent / "x64", executable.parent):
            path = folder / name
            if path.is_file():
                identity[role] = _hash(path)
                break
    if stage == "geometry":
        # The existing geometry qualification resolves RAS Mapper by version.
        selected_by_version = Path(get_ras_exe(version if selected[2] else version.rsplit(".", 1)[0]))
        if not selected_by_version.is_file() or not selected_by_version.samefile(executable):
            raise ValueError("Geometry validation requires the version-resolved HEC-RAS installation")
    return identity


def _engine_command(executable, args, timeout):
    env = os.environ.copy()
    env["RAYON_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    return subprocess.run(
        [str(executable), *map(str, args)],
        capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env, check=False,
    )


def _refusal_keys(*entries):
    keys = set()
    for records in entries:
        if isinstance(records, dict):
            records = [records]
        for record in records or ():
            if isinstance(record, dict):
                if record.get("support") == "supported":
                    continue
                value = (record.get("key") or record.get("component")
                         or record.get("id") or record.get("reason"))
            else:
                value = record
            if isinstance(value, str) and len(value) <= 80 and _REFUSAL_KEY.fullmatch(value):
                keys.add(value)
    if not keys:
        raise RuntimeError("The engine refused the input without a structured refusal key")
    return sorted(keys)


def _precompute_report(cli, command, plan, timeout, *args):
    run = _engine_command(cli, (command, plan, *args), timeout)
    try:
        payload = json.loads(run.stdout)
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get("schema") != f"fast-precompute-{command}/v1":
        raise RuntimeError(f"Unexpected fast-precompute {command} response (exit {run.returncode})")
    if run.returncode == 3 and payload.get("verdict") == "refused":
        return _refusal_keys(payload.get("features"))
    if run.returncode:
        raise RuntimeError(f"fast-precompute {command} failed (exit {run.returncode})")
    expected = "supported" if command == "capabilities" else "written"
    if payload.get("verdict") != expected or payload.get("output_written") is not (command == "build"):
        raise RuntimeError(f"Unexpected fast-precompute {command} verdict")
    return []


def _pre_solve_hdf(path):
    with h5py.File(path, "r") as hdf:
        return "Results" not in hdf and not _event_condition_errors(hdf)


def _precompute(source, number, output, cli, timeout):
    candidate_inputs = _copy_project(source, output / "engine_input")
    RasPlan.set_num_cores(number, 1, ras_object=candidate_inputs, refresh_dataframes=False)
    entries = candidate_inputs.get_plan_entries()
    plan = Path(entries.loc[entries["plan_number"] == number, "full_path"].iloc[0])
    refusals = _precompute_report(cli, "capabilities", plan, timeout)
    if refusals:
        return {}, {}, refusals, False

    native = _copy_project(source, output / "native")
    RasPlan.set_num_cores(number, 1, ras_object=native, refresh_dataframes=False)
    remove_plan_execution_artifacts(
        number, result_format="both", include_message_sidecars=True, ras_object=native,
    )
    try:
        result = RasPreprocess.preprocess_plan(
            number, ras_object=native, max_wait=math.ceil(timeout), fix_line_endings=False,
            require_linux_solver_ready=False,
        )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        raise NativeIncomplete("timeout", "Native plan pre-compute timed out") from exc
    if not result or result.full_result_copied:
        raise NativeIncomplete(
            "precompute_unverified", "Native plan pre-compute did not retain a verified pre-solve bundle",
        )
    native_files = {
        "plan_hdf": result.tmp_hdf_path,
        "boundary_sidecar": result.b_file_path,
        "execution_sidecar": result.x_file_path,
    }
    if any(path is None or not _contains(output / "native", Path(path)) for path in native_files.values()):
        raise NativeIncomplete(
            "artifact_unusable", "Native plan pre-compute returned an incomplete or misplaced bundle",
        )
    reference = {role: Path(path) for role, path in native_files.items()}
    try:
        handoff_ready = _pre_solve_hdf(reference["plan_hdf"])
    except OSError as exc:
        raise NativeIncomplete("artifact_unusable", "Native pre-solve HDF is unreadable") from exc
    if not handoff_ready:
        raise NativeIncomplete("precompute_unverified", "Native HDF is not a completed pre-solve handoff")
    candidate = output / "engine"
    refusals = _precompute_report(cli, "build", plan, timeout, "--out", candidate)
    if refusals:
        return {}, {}, refusals, False
    # Native .xGG is keyed by geometry, whereas .bNN and the HDF use the plan.
    built = {role: candidate / path.name for role, path in reference.items()}
    actual = {p.name for p in candidate.iterdir()
              if re.search(r"\.(?:p\d\d\.tmp\.hdf|[bx]\d\d)$", p.name, re.IGNORECASE)}
    if actual != {p.name for p in built.values()}:
        raise ValueError("The fast-precompute output inventory does not match the three required artifacts")
    if not _pre_solve_hdf(built["plan_hdf"]):
        raise ValueError("Rust HDF is not a completed pre-solve handoff")
    return reference, built, [], False


def _unsteady(source, number, output, cli, timeout):
    native_folder, rust_folder = output / "native", output / "engine"
    candidate = RasCmdr.compute_plan(
        number, ras_object=source, dest_folder=rust_folder, num_cores=1,
        force_rerun=True, verify=True, engine="rust", rust_executable=cli, max_runtime=timeout,
    )
    if not candidate or not candidate.completion_verified:
        details = candidate.execution_details or {}
        if details.get("status") == "refused":
            report = details.get("cli_diagnostic") or details.get("capabilities") or {}
            return {}, {}, _refusal_keys(report.get("refusals"), report.get("features")), False
        if details.get("failure_stage") == "preprocessing":
            raise NativeIncomplete(
                "precompute_unverified", "Native preparation of the fast-unsteady bundle did not complete",
            )
        raise RuntimeError("Fast-unsteady did not produce verified results")
    try:
        native = RasCmdr.compute_plan(
            number, ras_object=source, dest_folder=native_folder, num_cores=1,
            force_rerun=True, verify=True, engine="native", max_runtime=timeout,
        )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        raise NativeIncomplete("timeout", "Native unsteady computation timed out") from exc
    if (native.execution_details or {}).get("runtime_timed_out") is True:
        raise NativeIncomplete("timeout", "Native unsteady computation timed out")
    if not native or native.completion_verified is not True:
        raise NativeIncomplete(
            "execution_unverified", "Native unsteady computation did not verify completion",
        )
    return (
        {"results_hdf": get_plan_result_artifact_paths(
            number, project_folder=native_folder, project_name=source.project_name,
        ).hdf},
        {"results_hdf": get_plan_result_artifact_paths(
            number, project_folder=rust_folder, project_name=source.project_name,
        ).hdf},
        [], False,
    )


def _geometry(source, number, output, cli, timeout, version):
    from .geom.GeomPreprocessor import GeomPreprocessor

    paths = _source_input_paths(source, number)
    report = GeomPreprocessor.validate_rust_equivalence(
        Path(source.prj_file), paths[2],
        plan_number=number, hecras_version=version.removesuffix(".0"),
        work_dir=output / "geometry", engine_exe=cli,
        threads=1, hecras_workers=1, timeout=timeout, engine_compare=False,
    )
    if report.verdict == "refused":
        return {}, {}, _refusal_keys(report.refused_components, report.refused), False
    if len(report.native_geometry_hdfs) != 1:
        raise NativeIncomplete("artifact_unusable", "Native geometry did not retain one reference HDF")
    if report.rust_geometry_hdf is None:
        raise ValueError("The geometry preprocessor did not retain the Rust geometry artifact")
    if not any(row.category == "product" and row.status != "not_compared"
               for row in report.comparisons):
        raise ValueError("The geometry engine did not compare any regenerated products")
    partial = any(row.status == "not_compared" for row in report.comparisons)
    return (
        {"geometry_hdf": report.native_geometry_hdfs[0]},
        {"geometry_hdf": report.rust_geometry_hdf},
        [], partial,
    )


def _resolve_engine(stage, executable, timeout):
    if executable is not None and Path(executable).resolve().name.lower() in _NATIVE_NAMES:
        raise ValueError("executable must identify the Rust engine CLI")
    if stage == "geometry":
        from .geom._rust_preprocess import ENGINE_ENV_VAR, LEGACY_ENGINE_ENV_VAR, resolve_engine

        for variable in (ENGINE_ENV_VAR, LEGACY_ENGINE_ENV_VAR):
            if os.environ.get(variable) and Path(os.environ[variable]).name.lower() in _NATIVE_NAMES:
                raise ValueError("The geometry engine environment variable must identify the Rust CLI")
        engine = resolve_engine(executable, timeout=timeout)
        return engine.path, _version(engine.version), engine.sha256
    if stage == "unsteady":
        cli = _resolve_cli(executable)
    else:
        found = shutil.which(str(executable)) if executable else (
            shutil.which("fast-precompute") or shutil.which(_ENGINE[stage])
        )
        if not found:
            raise FileNotFoundError("fast-precompute executable is unavailable")
        cli = Path(found).resolve()
    if cli.name.lower() in _NATIVE_NAMES:
        raise ValueError("executable must identify the Rust engine CLI")
    run = _engine_command(cli, ("--version",), timeout)
    if run.returncode:
        if stage != "unsteady":
            raise RuntimeError(f"{_ENGINE[stage]} --version failed")
        help_run = _engine_command(cli, ("--help",), timeout)
        if help_run.returncode or "fast-unsteady solve" not in help_run.stdout:
            raise RuntimeError("The executable does not identify the fast-unsteady CLI")
        return cli, "unreported", _hash(cli)
    return cli, _version(run.stdout or run.stderr), _hash(cli)


def _run(stage, plan_number, output_folder, ras_object, executable, tolerances, timeout):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    if tolerances and any(
        isinstance(value, bool) or not math.isfinite(value) or value <= 0
        for datasets in tolerances.values() for value in datasets.values()
    ):
        raise ValueError("Absolute tolerances must be finite and positive")
    source = ras_object if ras_object is not None else ras
    source.check_initialized()
    number, flow_prefix = _source_plan(plan_number, source)
    if stage != "geometry" and flow_prefix != "u":
        raise ValueError("Plan pre-compute and unsteady solve require an unsteady plan")
    model = _project_identity(source, number, flow_prefix)
    if output_folder is None:
        if _contains(Path(source.project_folder), Path(gettempdir())):
            raise ValueError("Set output_folder outside the source project")
        output = Path(mkdtemp(prefix="ras-verify-"))
    else:
        output = RasUtils.safe_resolve(Path(output_folder))
        if _contains(Path(source.project_folder), output):
            raise ValueError("output_folder must be outside the source project")
        output.mkdir(parents=True)
    result = EngineValidationResult(stage, "not_run", output / "receipt.json")
    engine = {"name": _ENGINE[stage], "version": None, "sha256": None}

    try:
        cli, engine["version"], engine["sha256"] = _resolve_engine(stage, executable, timeout)
    except FileNotFoundError:
        if executable is not None:
            raise
        logger.info("%s is unavailable. No HEC-RAS stage was run.", _ENGINE[stage])
        try:
            runtime = _runtime(source, stage)
        except FileNotFoundError:
            runtime = {"version": None, "ras_sha256": None}
    else:
        runtime = _runtime(source, stage)
        _require_local_output(_source_input_paths(source, number)[-1])
        try:
            if stage == "geometry":
                reference, candidate, keys, partial = _geometry(
                    source, number, output, cli, timeout, runtime["version"],
                )
            else:
                run = _precompute if stage == "precompute" else _unsteady
                reference, candidate, keys, partial = run(source, number, output, cli, timeout)
            if keys:
                result.status, result.refusal_keys = "refused", keys
            else:
                result.status, result.differences = compare_artifacts(
                    reference, candidate, _ARTIFACTS[stage], tolerances=tolerances,
                )
                if partial:
                    result.differences[0].issues.append("coverage")
                    if result.status != "mismatch":
                        result.status = "partial"
        except NativeIncomplete as exc:
            result.status, result.native_issue = "native_incomplete", exc.issue
            logger.warning("%s", exc)
        if _hash(cli) != engine["sha256"] or _runtime(source, stage) != runtime:
            raise RuntimeError("An engine binary changed during validation")
    if _project_identity(source, number, flow_prefix) != model:
        raise RuntimeError("Project inputs changed during validation")
    machine = platform.machine().lower()
    system = platform.system()
    release = re.match(r"[0-9]+(?:\.[0-9]+){0,3}", platform.release())
    data = {
        "schema": "ras-engine-validation/v1",
        "stage": stage,
        "status": result.status,
        "engine": engine,
        "hecras": runtime,
        "tools": {
            "ras_commander": _version(__version__),
            "python": platform.python_version(),
            "h5py": _version(h5py.__version__),
            "numpy": _version(np.__version__),
        },
        "os": {
            "system": system if system in {"Windows", "Linux", "Darwin"} else "other",
            "release": release.group() if release else "unknown",
            "machine": machine if machine in {"amd64", "x86_64", "arm64", "aarch64", "x86"} else "other",
        },
        "cores": 1,
        "model": model,
        "files_compared": len({row.artifact for row in result.differences}),
        "differences": [
            {"artifact": row.artifact, "path_sha256": row.path_sha256,
             "object_kind": row.object_kind,
             "issues": row.issues, "max_abs_diff": row.max_abs_diff,
             "abs_tolerance": row.abs_tolerance,
             **({"dataset_name": row.dataset_name} if row.dataset_name is not None else {})}
            for row in result.differences
        ],
        "refusal_keys": result.refusal_keys,
    }
    if result.native_issue is not None:
        data["native_issue"] = result.native_issue
    with result.receipt_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
    logger.info("Engine validation for %s returned %s.", stage, result.status)
    return result


class RasEngineValidation:
    """Write a comparison receipt for one stage of one HEC-RAS plan."""

    @staticmethod
    @log_call
    def validate_geometry(
        plan_number: str | int | Path, *, ras_object: RasPrj | None = None,
        output_folder: str | Path | None = None, executable: str | Path | None = None,
        tolerances: Tolerances | None = None, timeout: float = 1800,
    ) -> EngineValidationResult:
        """Rebuild and compare the selected plan's geometry HDF on isolated copies.

        Args:
            plan_number: Plan number or path identifying the geometry to rebuild.
            ras_object: Initialized project. Defaults to the active project.
            output_folder: New directory outside the source project.
            executable: Explicit ras-preprocess CLI path. Defaults to discovery.
            tolerances: Per-artifact, per-dataset absolute float tolerances.
            timeout: Maximum seconds per operation.

        Returns:
            Stage verdict, local comparison rows, and JSON receipt path.

        Raises:
            ValueError: Comparison inputs or artifacts are incomplete or invalid.
            RuntimeError: A stage execution or evidence check failed.
        """
        return _run("geometry", plan_number, output_folder, ras_object, executable, tolerances, timeout)

    @staticmethod
    @log_call
    def validate_precompute(
        plan_number: str | int | Path, *, ras_object: RasPrj | None = None,
        output_folder: str | Path | None = None, executable: str | Path | None = None,
        tolerances: Tolerances | None = None, timeout: float = 1800,
    ) -> EngineValidationResult:
        """Compare the temporary plan HDF and both native pre-solve sidecars.

        The arguments and errors follow validate_geometry. Set executable to
        the fast-precompute CLI, which must provide capabilities and build.
        Automatic discovery returns the not_run receipt when the CLI is absent.
        """
        return _run("precompute", plan_number, output_folder, ras_object, executable, tolerances, timeout)

    @staticmethod
    @log_call
    def validate_unsteady(
        plan_number: str | int | Path, *, ras_object: RasPrj | None = None,
        output_folder: str | Path | None = None, executable: str | Path | None = None,
        tolerances: Tolerances | None = None, timeout: float = 1800,
    ) -> EngineValidationResult:
        """Compare the complete Results/Unsteady tree from verified solver runs.

        Both solvers use the native plan preprocessor. A failed or timed-out
        native run returns a native_incomplete receipt with no comparisons.
        The arguments follow validate_geometry. Set executable to the
        fast-unsteady CLI to override discovery.
        """
        return _run("unsteady", plan_number, output_folder, ras_object, executable, tolerances, timeout)
