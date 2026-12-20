"""Compare Rust engines with native HEC-RAS on independent project copies."""

from __future__ import annotations

import math
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import gettempdir, mkdtemp
from time import perf_counter
from typing import Literal

from ._engine_parity import (
    collect_evidence,
    format_report,
    run_harness,
    statistical_floor,
)
from ._engine_receipt import ReceiptSession
from ._engine_receipt_compare import Difference
from .Decorators import log_call
from .ExecutionArtifacts import get_plan_result_artifact_paths
from .hdf.HdfResultsPlan import HdfResultsPlan
from .LoggingConfig import get_logger
from .RasCmdr import RasCmdr
from .RasFastUnsteady import _contains, _source_plan
from .RasPrj import RasPrj, ras

logger = get_logger(__name__)


@dataclass
class EngineComparisonResult:
    """Parity verdict and retained evidence from a native/Rust plan comparison.

    The status is "at_parity", "not_at_parity", "refused", "failed", or
    "not_run" when a receipt was requested and no engine was found.
    parity_level is "L1", "L2", "L3", or None. Timing values are seconds.
    runs contains per-engine execution details and comparison contains the
    dataset, attribute, and parity evidence from the HDF comparison.

    receipt_path is the shareable JSON receipt, when one was written.
    receipt_status is its verdict from the strict typed comparison, which is
    separate from parity_level for the unsteady stage. differences lists each
    compared HDF object or sidecar with its readable path; the receipt stores
    only path hashes. native_issue explains a "native_incomplete" receipt and
    receipt_failure explains a receipt that could not be written.
    """

    plan_number: str
    report_path: Path
    status: str = "failed"
    parity_level: str | None = None
    timings: dict[str, float] = field(default_factory=dict)
    runs: dict = field(default_factory=dict)
    comparison: dict = field(default_factory=dict)
    failure: str | None = None
    stage: str = "unsteady"
    receipt_path: Path | None = None
    receipt_status: str | None = None
    receipt_failure: str | None = None
    differences: list[Difference] = field(default_factory=list)
    refusal_keys: list[str] = field(default_factory=list)
    native_issue: str | None = None

    @property
    def at_parity(self) -> bool:
        """Whether the run reached a defined parity level."""
        return self.parity_level is not None


def _run_native(source, number, destination, num_cores, max_runtime, result, label):
    started = perf_counter()
    try:
        run = RasCmdr.compute_plan(
            number,
            ras_object=source,
            dest_folder=destination,
            num_cores=num_cores,
            force_rerun=True,
            verify=True,
            max_runtime=max_runtime,
        )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        result.runs[label] = {"runtime_timed_out": True}
        raise RuntimeError(f"{label} HEC-RAS execution timed out") from exc
    result.timings[f"{label} wall"] = perf_counter() - started
    details = result.runs[label] = dict(run.execution_details)
    if not run or not run.completion_verified:
        raise RuntimeError(f"{label} did not complete verified HEC-RAS execution")
    hdf = get_plan_result_artifact_paths(
        number,
        project_folder=destination,
        project_name=source.project_name,
    ).hdf
    details["result_hdf"] = str(hdf)
    exe = details.get("selected_executable_path")
    if exe:
        solver = Path(exe).parent / "x64" / "RasUnsteady.exe"
        if solver.is_file():
            details["native_solver_sha256"] = RasCmdr._artifact_sha256(solver)
    runtime = HdfResultsPlan.get_runtime_data(hdf)
    if runtime is not None:
        hours = runtime.iloc[0]["Unsteady Flow Computations (hr)"]
        if hours != "N/A" and math.isfinite(hours):
            result.timings[f"{label} unsteady computation"] = float(hours) * 3600
    return hdf


def _output_folder(output_folder, source):
    project = Path(source.project_folder).resolve()
    if output_folder is None:
        if _contains(project, Path(gettempdir())):
            raise ValueError("Set output_folder outside the source project")
        return Path(mkdtemp(prefix="ras-parity-"))
    output = Path(output_folder).resolve()
    if output == project or project in output.parents:
        raise ValueError("output_folder must be outside the source project")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError(f"Comparison output folder is not empty: {output}")
    return output


def _compare_unsteady(
    result,
    source,
    number,
    output,
    *,
    script,
    rust_executable,
    intel_libm,
    rust_accept_omitted_outputs,
    num_cores,
    flow_rel_tol,
    volume_tol,
    check_l3,
    max_runtime,
):
    """Run both solvers and record the parity evidence on ``result``."""
    try:
        rust = RasCmdr.compute_plan(
            number,
            ras_object=source,
            dest_folder=output / "rust",
            engine="rust",
            rust_executable=rust_executable,
            intel_libm=intel_libm,
            rust_accept_omitted_outputs=rust_accept_omitted_outputs,
            num_cores=num_cores,
            verify=True,
            max_runtime=max_runtime,
        )
        result.runs["Rust"] = details = rust.execution_details
        for key, label in (
            ("wall_seconds", "Rust wall"),
            ("preprocess_seconds", "Rust native preprocessing"),
            ("solve_seconds", "Rust solve process"),
        ):
            if key in details:
                result.timings[label] = details[key]
        if not rust:
            result.status = details.get("status", "failed")
            result.failure = details.get("failure_detail", "Rust execution failed")
            return
        result.timings["Rust engine"] = details["solver_report"]["engine_report"][
            "run_s"
        ]
        candidate = Path(details["result_hdf"])
        native = _run_native(
            source,
            number,
            output / "native",
            num_cores,
            max_runtime,
            result,
            "Native",
        )
        report = run_harness(
            script,
            native,
            candidate,
            output / "harness",
            f"Plan {number}",
            flow_rel_tol,
            volume_tol,
        )
        aligned = collect_evidence(report, native, candidate)
        report["l3"] = {"pass": None, "reasons": []}
        result.comparison = report
        if report["l1"]["pass"]:
            result.parity_level = "L1"
        elif report["l2"]["pass"]:
            result.parity_level = "L2"
        elif check_l3 and aligned:
            try:
                repeat = _run_native(
                    source,
                    number,
                    output / "native-repeat",
                    num_cores,
                    max_runtime,
                    result,
                    "Native repeat",
                )
                floor = run_harness(
                    script,
                    native,
                    repeat,
                    output / "native-noise-floor",
                    f"Plan {number} native repeat",
                    flow_rel_tol,
                    volume_tol,
                )
                if collect_evidence(floor, native, repeat):
                    reasons = statistical_floor(
                        report, floor, native, candidate, repeat
                    )
                else:
                    reasons = [
                        "The native repeat has incompatible result axes or values"
                    ]
                report["l3"] = {"pass": not reasons, "reasons": reasons}
                if not reasons:
                    result.parity_level = "L3"
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                report["l3"]["reasons"].append(
                    f"Could not measure the native repeat: {exc}"
                )
        elif not aligned:
            report["l3"]["reasons"].append(
                "The primary outputs have incompatible axes or values"
            )
        else:
            report["l3"]["reasons"].append(
                "Enable check_l3 to measure a native repeat"
            )
        report["verdict"] = result.parity_level or "not at parity"
        report["at_parity"] = result.at_parity
        result.status = "at_parity" if result.at_parity else "not_at_parity"
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        result.failure = str(exc)


def _issue_receipt(session, result, output, max_runtime):
    """Write the receipt. Geometry and pre-compute take their verdict from it."""
    failure = None
    try:
        session.issue(result, output, timeout=max_runtime)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
        logger.warning("No engine receipt was written. %s", failure)
    result.receipt_failure = failure
    if session.cli is None:
        result.status = "not_run"
        result.failure = result.failure or f"{session.engine['name']} is unavailable"
    elif result.stage != "unsteady":
        status = result.receipt_status
        result.failure = failure
        result.parity_level = {"bitwise": "L1", "L1": "L1", "L2": "L2"}.get(status)
        if result.parity_level:
            result.status = "at_parity"
        elif status in ("mismatch", "partial"):
            result.status = "not_at_parity"
        elif status == "refused":
            result.status = "refused"
        elif status == "native_incomplete":
            result.failure = f"Native reference is incomplete ({result.native_issue})"


class RasValidate:
    """Compare Rust engines with native HEC-RAS on one plan."""

    @staticmethod
    @log_call
    def compare_engines(
        plan_number,
        *,
        ras_object: RasPrj | None = None,
        output_folder: str | Path | None = None,
        rust_executable: str | Path | None = None,
        compare_script: str | Path | None = None,
        intel_libm: str | Path | None = None,
        num_cores: int = 1,
        flow_rel_tol: float = 1e-3,
        volume_tol: float = 1e-3,
        check_l3: bool = False,
        max_runtime: float | None = None,
        rust_accept_omitted_outputs: Iterable[str] | None = None,
        stage: Literal["unsteady", "geometry", "precompute"] = "unsteady",
        receipt: bool = False,
        receipt_tolerances: Mapping[str, Mapping[str, float]] | None = None,
    ) -> EngineComparisonResult:
        """Run both engines in separate copies and write a Markdown comparison.

        stage selects the engine. "unsteady" (default) solves the plan with
        fast-unsteady. "geometry" rebuilds the plan's geometry HDF with
        fast-preprocess through GeomPreprocessor.validate_rust_equivalence.
        "precompute" builds the temporary plan HDF and its boundary and
        execution sidecars with the fast-precompute CLI. rust_executable
        selects that stage's CLI.

        compare_script points to harness/compare.py from fast-unsteady. The
        unsteady stage requires it and the other stages do not use it.
        output_folder is a new or empty directory outside the project. With
        no directory supplied, a fresh temporary directory retains all evidence.

        L1 requires byte-equivalent dataset values and matching non-volatile
        summary attributes. L2 uses the harness's 0.01 ft WSE bound, relative
        flow bound, and volume-error allowance in acre-ft. check_l3=True checks
        the candidate error distributions against a same-core native repeat
        when neither L1 nor L2 passes. The default native baseline uses one core.

        Rust refusals and execution or comparison failures are recorded in the
        result and Markdown report. Configuration errors raise before execution.

        rust_accept_omitted_outputs is passed to ``RasCmdr.compute_plan`` for
        the Rust run. The comparison covers the results HDF only, so outputs
        the engine omits (for example the DSS file) are not compared; name
        them here to let the Rust run complete. A receipt of such a run names
        the omitted families and is at most "partial".

        receipt=True also writes receipt.json, a shareable record of the stage
        with hashes in place of paths, names and model values. The geometry and
        precompute stages always write it and take their verdict from it. A
        receipt needs num_cores=1 and records its own strict status: every HDF
        object, type, layout, link and attribute is compared, and L2 applies
        only to datasets listed in receipt_tolerances, as
        {artifact: {absolute HDF path: absolute tolerance}} in dataset units.
        See the engine parity page for submission.

        max_runtime limits each native or Rust operation in seconds. The
        default sets no limit.
        """
        if stage not in ("unsteady", "geometry", "precompute"):
            raise ValueError("stage must be 'unsteady', 'geometry' or 'precompute'")
        source = ras_object if ras_object is not None else ras
        number, flow_prefix = _source_plan(plan_number, source)
        script = None
        if stage == "unsteady":
            if compare_script is None:
                raise ValueError("The unsteady stage requires compare_script")
            script = Path(compare_script).resolve(strict=True)
            if not script.is_file():
                raise ValueError(
                    "compare_script must identify fast-unsteady's harness/compare.py"
                )
        elif check_l3 or any(
            option is not None
            for option in (compare_script, intel_libm, rust_accept_omitted_outputs)
        ):
            raise ValueError(
                "compare_script, intel_libm, check_l3 and rust_accept_omitted_outputs "
                "apply only to the unsteady stage"
            )
        write_receipt = receipt or stage != "unsteady"
        if (
            isinstance(num_cores, bool)
            or not isinstance(num_cores, int)
            or num_cores < 1
        ):
            raise ValueError("num_cores must be a positive integer")
        if write_receipt and num_cores != 1:
            raise ValueError("Engine receipts require num_cores=1")
        if receipt_tolerances is not None and not write_receipt:
            raise ValueError("receipt_tolerances requires receipt=True")
        if any(not math.isfinite(tol) or tol < 0 for tol in (flow_rel_tol, volume_tol)):
            raise ValueError(
                "Flow and volume tolerances must be finite and nonnegative"
            )
        max_runtime = RasCmdr._normalize_max_runtime(max_runtime)
        session = None
        if write_receipt:
            session = ReceiptSession(
                stage,
                source,
                number,
                flow_prefix,
                executable=rust_executable,
                tolerances=receipt_tolerances,
            )
        output = _output_folder(output_folder, source)

        result = EngineComparisonResult(number, output / "report.md", stage=stage)
        try:
            if stage == "unsteady" and (session is None or session.cli is not None):
                _compare_unsteady(
                    result,
                    source,
                    number,
                    output,
                    script=script,
                    rust_executable=rust_executable if session is None else session.cli,
                    intel_libm=intel_libm,
                    rust_accept_omitted_outputs=rust_accept_omitted_outputs,
                    num_cores=num_cores,
                    flow_rel_tol=flow_rel_tol,
                    volume_tol=volume_tol,
                    check_l3=check_l3,
                    max_runtime=max_runtime,
                )
            if session is not None:
                _issue_receipt(session, result, output, max_runtime)
        finally:
            result.report_path.write_text(
                format_report(result, num_cores), encoding="utf-8"
            )
        return result
