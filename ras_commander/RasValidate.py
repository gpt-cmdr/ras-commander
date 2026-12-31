"""Run native HEC-RAS and fast-unsteady on independent project copies."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter

from ._engine_parity import (
    US_ONLY_SCRIPT,
    collect_evidence,
    format_report,
    run_harness,
    script_knows_si,
    statistical_floor,
)
from .Decorators import log_call
from .ExecutionArtifacts import get_plan_result_artifact_paths
from .hdf.HdfResultsPlan import HdfResultsPlan
from .RasCmdr import RasCmdr
from .RasFastUnsteady import _source_plan
from .RasPrj import RasPrj, ras


@dataclass
class EngineComparisonResult:
    """Parity verdict and retained evidence from a native/Rust plan comparison.

    The status is "at_parity", "not_at_parity", "refused", or "failed".
    parity_level is "L1", "L2", "L3", or None. Timing values are seconds.
    runs contains per-engine execution details and comparison contains the
    dataset, attribute, and parity evidence from the HDF comparison.
    """

    plan_number: str
    report_path: Path
    status: str = "failed"
    parity_level: str | None = None
    timings: dict[str, float] = field(default_factory=dict)
    runs: dict = field(default_factory=dict)
    comparison: dict = field(default_factory=dict)
    failure: str | None = None

    @property
    def at_parity(self) -> bool:
        """Whether the run reached a defined parity level."""
        return self.parity_level is not None


def _run_native(source, number, destination, num_cores, max_runtime, result, label):
    started = perf_counter()
    run = RasCmdr.compute_plan(
        number,
        ras_object=source,
        dest_folder=destination,
        num_cores=num_cores,
        force_rerun=True,
        verify=True,
        max_runtime=max_runtime,
    )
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


class RasValidate:
    """Compare the results of native and Rust unsteady plan execution."""

    @staticmethod
    @log_call
    def compare_engines(
        plan_number,
        *,
        ras_object: RasPrj | None = None,
        output_folder: str | Path | None = None,
        rust_executable: str | Path | None = None,
        compare_script: str | Path,
        intel_libm: str | Path | None = None,
        num_cores: int = 1,
        flow_rel_tol: float = 1e-3,
        volume_rel_tol: float = 1e-3,
        check_l3: bool = False,
        max_runtime: float | None = None,
        rust_accept_omitted_outputs: Iterable[str] | None = None,
        rust_follow_ras_exactly: bool = False,
    ) -> EngineComparisonResult:
        """Run both engines in separate copies and write a Markdown comparison.

        compare_script points to harness/compare.py from fast-unsteady.
        output_folder is a new or empty directory outside the project. With
        no directory supplied, a fresh temporary directory retains all evidence.

        L1 requires byte-equivalent dataset values and matching non-volatile
        summary attributes. L2 uses the harness's WSE bound (0.01 ft, or 0.003 m
        for an SI plan, which needs the script of fast-unsteady 0.6.0 or newer).
        flow_rel_tol is a share of each native peak flow (the 0.7.0 script has a
        floor for small flows, see the user guide). volume_rel_tol is a
        share of the native boundary inflow, or of starting volume plus inflow
        if the run starts with more water than flows in. check_l3=True checks
        the candidate error distributions against a same-core native repeat
        when neither L1 nor L2 passes. The default native baseline uses one core.

        Rust refusals and execution or comparison failures are recorded in the
        result and Markdown report. Configuration errors raise before execution.

        rust_accept_omitted_outputs is passed to ``RasCmdr.compute_plan`` for
        the Rust run. The comparison covers the results HDF only, so outputs
        the engine omits (for example the DSS file) are not compared; name
        them here to let the Rust run complete.

        rust_follow_ras_exactly=True keeps 2D steps that do not converge, as
        HEC-RAS does. fast-unsteady 0.7.0 otherwise repeats them in up to 16
        pieces, and the results can then differ from HEC-RAS. Warm-up steps and
        plans that couple 1D and 2D are never repeated. An engine without the
        option keeps its own handling, and the report says so.
        """
        source = ras_object if ras_object is not None else ras
        number, _ = _source_plan(plan_number, source)
        script = Path(compare_script).resolve(strict=True)
        if not script.is_file():
            raise ValueError(
                "compare_script must identify fast-unsteady's harness/compare.py"
            )
        si = RasPrj.get_project_units(source.prj_file) == "m"
        if si and not script_knows_si(script):
            raise ValueError(US_ONLY_SCRIPT)
        if (
            isinstance(num_cores, bool)
            or not isinstance(num_cores, int)
            or num_cores < 1
        ):
            raise ValueError("num_cores must be a positive integer")
        if any(not math.isfinite(tol) or tol < 0 for tol in (flow_rel_tol, volume_rel_tol)):
            raise ValueError(
                "Flow and volume tolerances must be finite and nonnegative"
            )
        max_runtime = RasCmdr._normalize_max_runtime(max_runtime)
        if output_folder is None:
            output = Path(mkdtemp(prefix="ras-parity-"))
        else:
            output = Path(output_folder).resolve()
            project = Path(source.project_folder).resolve()
            if output == project or project in output.parents:
                raise ValueError("output_folder must be outside the source project")
            output.mkdir(parents=True, exist_ok=True)
            if any(output.iterdir()):
                raise FileExistsError(
                    f"Comparison output folder is not empty: {output}"
                )

        result = EngineComparisonResult(number, output / "report.md")
        try:
            rust = RasCmdr.compute_plan(
                number,
                ras_object=source,
                dest_folder=output / "rust",
                engine="rust",
                rust_executable=rust_executable,
                intel_libm=intel_libm,
                rust_accept_omitted_outputs=rust_accept_omitted_outputs,
                rust_follow_ras_exactly=rust_follow_ras_exactly,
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
                return result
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
                volume_rel_tol,
            )
            if si and report.get("units", {}).get("length") != "m":
                raise ValueError("The project uses SI units, but its results do not say so")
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
                        volume_rel_tol,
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
        finally:
            result.report_path.write_text(
                format_report(result, num_cores), encoding="utf-8"
            )
        return result
