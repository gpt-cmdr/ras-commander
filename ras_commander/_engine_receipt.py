"""Shareable receipts for RasValidate.compare_engines.

A receipt records one engine stage on one plan as hashes, versions and a typed
comparison against native HEC-RAS. It holds no paths, names or model values.
"""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from typing import Literal

import h5py
import numpy as np

from . import __version__
from ._engine_receipt_compare import NativeIncomplete, compare_artifacts
from ._preprocess_validation import _event_condition_errors
from .ExecutionArtifacts import remove_plan_execution_artifacts
from .LoggingConfig import get_logger
from .RasCmdr import RasCmdr
from .RasFastUnsteady import _contains, _copy_project, _resolve_cli, _source_input_paths
from .RasPlan import RasPlan
from .RasPreprocess import RasPreprocess
from .RasPrj import get_ras_exe, read_file_with_fallback_encoding

logger = get_logger(__name__)

Stage = Literal["geometry", "precompute", "unsteady"]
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
# Reject fragments of longer dotted numbers, such as an address in a CLI message.
_VERSION = re.compile(r"(?<![\w.])\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]*[a-zA-Z0-9])?(?!\.?\w)")
_NATIVE_NAMES = {"ras.exe", "rasprocess.exe", "rasunsteady.exe", "rasgeompreprocess.exe"}
_PROBE_SECONDS = 60  # --version and --help only
_REFUSAL_KEY = re.compile(r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*")


def _hash(path):
    return RasCmdr._artifact_sha256(Path(path))


def _version(text):
    match = _VERSION.search(str(text))
    if match is None:
        raise ValueError("Executable did not provide a recognized version")
    return match.group()


def _release(text):
    """Return the x.y.z release of a Python package, without any rc or dev suffix."""
    return re.match(r"\d+\.\d+\.\d+", text).group()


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
    """Collect engine-defined refusal identifiers.

    Per-feature reasons are prose that can quote model names, so only the
    reason code of a top-level refusal record is read.
    """
    keys = set()
    for records in entries:
        if isinstance(records, dict):
            records = [{"key": records.get("key") or records.get("reason")}]
        for record in records or ():
            if not isinstance(record, dict) or record.get("support") == "supported":
                continue
            value = record.get("key") or record.get("component") or record.get("id")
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
            number, ras_object=native, max_wait=None if timeout is None else math.ceil(timeout), fix_line_endings=False,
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


def _unsteady_artifacts(runs):
    """Return the artifacts that compare_engines already computed for both solvers."""
    rust, native = runs.get("Rust") or {}, runs.get("Native")
    if rust.get("status") == "refused":
        report = rust.get("cli_diagnostic") or rust.get("capabilities") or {}
        return {}, {}, _refusal_keys(report.get("refusals"), report.get("features")), False
    if rust.get("failure_stage") == "preprocessing":
        raise NativeIncomplete(
            "precompute_unverified", "Native preparation of the fast-unsteady bundle did not complete",
        )
    if native is None:
        raise RuntimeError("Fast-unsteady did not produce verified results")
    if "result_hdf" not in native:
        if native.get("runtime_timed_out") is True:
            raise NativeIncomplete("timeout", "Native unsteady computation timed out")
        raise NativeIncomplete(
            "execution_unverified", "Native unsteady computation did not verify completion",
        )
    return (
        {"results_hdf": Path(native["result_hdf"])},
        {"results_hdf": Path(rust["result_hdf"])},
        [], bool(_omitted_families(rust)),
    )


def _omitted_families(rust):
    """Name the output families the solver did not write or could not check."""
    record = rust.get("omitted_outputs") or {}
    return sorted({item["family"] for key in ("entries", "unchecked") for item in record.get(key) or ()})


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
    partial = any(row.status == "not_compared" for row in report.comparisons) or (
        # The harness also fails products the engine left as it found them.
        report.verdict != "equivalent" and all(row.passed for row in report.comparisons)
    )
    return (
        {"geometry_hdf": report.native_geometry_hdfs[0]},
        {"geometry_hdf": report.rust_geometry_hdf},
        [], partial,
    )


def _resolve_engine(stage, executable):
    if executable is not None and Path(executable).resolve().name.lower() in _NATIVE_NAMES:
        raise ValueError("executable must identify the Rust engine CLI")
    if stage == "geometry":
        from .geom._rust_preprocess import ENGINE_ENV_VAR, LEGACY_ENGINE_ENV_VAR, resolve_engine

        for variable in (ENGINE_ENV_VAR, LEGACY_ENGINE_ENV_VAR):
            if os.environ.get(variable) and Path(os.environ[variable]).name.lower() in _NATIVE_NAMES:
                raise ValueError("The geometry engine environment variable must identify the Rust CLI")
        engine = resolve_engine(executable, timeout=_PROBE_SECONDS)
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
    run = _engine_command(cli, ("--version",), _PROBE_SECONDS)
    if run.returncode:
        if stage != "unsteady":
            raise RuntimeError(f"{_ENGINE[stage]} --version failed")
        help_run = _engine_command(cli, ("--help",), _PROBE_SECONDS)
        if help_run.returncode or "fast-unsteady solve" not in help_run.stdout:
            raise RuntimeError("The executable does not identify the fast-unsteady CLI")
        return cli, "unreported", _hash(cli)
    return cli, _version(run.stdout or run.stderr), _hash(cli)


class ReceiptSession:
    """Identify one comparison before it runs and write its receipt afterwards.

    ``cli`` is None when engine discovery found no executable. The stage then
    must not run, and the receipt records ``not_run``.
    """

    def __init__(self, stage: Stage, source, number, flow_prefix, *, executable=None,
                 tolerances: Tolerances | None = None):
        if stage != "geometry" and flow_prefix != "u":
            raise ValueError("Plan pre-compute and unsteady solve require an unsteady plan")
        if tolerances and any(
            isinstance(value, bool) or not math.isfinite(value) or value <= 0
            for datasets in tolerances.values() for value in datasets.values()
        ):
            raise ValueError("Absolute tolerances must be finite and positive")
        self.stage, self.source, self.number = stage, source, number
        self.flow_prefix, self.tolerances = flow_prefix, tolerances
        self.model = _project_identity(source, number, flow_prefix)
        self.engine = {"name": _ENGINE[stage], "version": None, "sha256": None}
        self.cli = None
        try:
            self.cli, self.engine["version"], self.engine["sha256"] = _resolve_engine(stage, executable)
        except FileNotFoundError:
            if executable is not None:
                raise
            logger.info("%s is unavailable. No HEC-RAS stage was run.", _ENGINE[stage])
            try:
                self.runtime = _runtime(source, stage)
            except FileNotFoundError:
                self.runtime = {"version": None, "ras_sha256": None}
        else:
            self.runtime = _runtime(source, stage)
            _require_local_output(_source_input_paths(source, number)[-1])

    def _artifacts(self, output, runs, timeout):
        if self.stage == "unsteady":
            return _unsteady_artifacts(runs)
        if self.stage == "precompute":
            return _precompute(self.source, self.number, output, self.cli, timeout)
        return _geometry(self.source, self.number, output, self.cli, timeout, self.runtime["version"])

    def issue(self, result, output, *, timeout=None):
        """Compare the stage artifacts and record the receipt on ``result``.

        The geometry and pre-compute stages run here. The unsteady stage reads
        the two runs already recorded in ``result.runs``.
        """
        status, differences, refusals, native_issue = "not_run", [], [], None
        if self.cli is not None:
            try:
                reference, candidate, refusals, partial = self._artifacts(output, result.runs, timeout)
                if refusals:
                    status = "refused"
                else:
                    status, differences = compare_artifacts(
                        reference, candidate, _ARTIFACTS[self.stage], tolerances=self.tolerances,
                    )
                    if partial:
                        differences[0].issues.append("coverage")
                        if status != "mismatch":
                            status = "partial"
            except NativeIncomplete as exc:
                status, native_issue = "native_incomplete", exc.issue
                logger.warning("%s", exc)
            if _hash(self.cli) != self.engine["sha256"] or _runtime(self.source, self.stage) != self.runtime:
                raise RuntimeError("An engine binary changed during validation")
        if _project_identity(self.source, self.number, self.flow_prefix) != self.model:
            raise RuntimeError("Project inputs changed during validation")
        rust = result.runs.get("Rust") or {}
        omitted = _omitted_families(rust) if differences and self.stage == "unsteady" else []
        engine = dict(self.engine)
        if self.cli is not None and rust.get("intel_libm"):
            engine["intel_libm_sha256"] = _hash(rust["intel_libm"])
        data = self._document(status, differences, refusals, native_issue, engine, omitted)
        path = output / "receipt.json"
        with path.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
        result.receipt_path, result.receipt_status = path, status
        result.differences, result.refusal_keys = differences, refusals
        result.native_issue = native_issue
        logger.info("Engine receipt for %s records %s.", self.stage, status)

    def _document(self, status, differences, refusals, native_issue, engine, omitted):
        machine = platform.machine().lower()
        system = platform.system()
        release = re.match(r"[0-9]+(?:\.[0-9]+){0,3}", platform.release())
        data = {
            "schema": "ras-engine-validation/v1",
            "stage": self.stage,
            "status": status,
            "engine": engine,
            "hecras": self.runtime,
            "tools": {
                "ras_commander": _release(__version__),
                "python": _release(platform.python_version()),
                "h5py": _release(h5py.__version__),
                "numpy": _release(np.__version__),
            },
            "os": {
                "system": system if system in {"Windows", "Linux", "Darwin"} else "other",
                "release": release.group() if release else "unknown",
                "machine": machine if machine in {"amd64", "x86_64", "arm64", "aarch64", "x86"} else "other",
            },
            "cores": 1,
            "model": self.model,
            "files_compared": len({row.artifact for row in differences}),
            "differences": [
                {"artifact": row.artifact, "path_sha256": row.path_sha256,
                 "object_kind": row.object_kind,
                 "issues": row.issues, "max_abs_diff": row.max_abs_diff,
                 "abs_tolerance": row.abs_tolerance,
                 **({"dataset_name": row.dataset_name} if row.dataset_name is not None else {})}
                for row in differences
            ],
            "refusal_keys": refusals,
            "omitted_outputs": omitted,
        }
        if native_issue is not None:
            data["native_issue"] = native_issue
        return data
