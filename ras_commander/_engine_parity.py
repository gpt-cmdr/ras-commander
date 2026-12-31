"""Result evidence layered on the fast-unsteady v1 comparison harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import h5py
import numpy as np

ROOT = "Results/Unsteady"
BASE_SERIES = f"{ROOT}/Output/Output Blocks/Base Output/Unsteady Time Series"
XS_ATTRIBUTES = f"{ROOT}/Geometry Info/Cross Section Attributes"


HARNESS_TIMEOUT_SECONDS = 3600

# Scripts before 0.6.0 hold every result to 0.01, whatever its unit, and report no units.
US_ONLY_SCRIPT = (
    "This comparison script does not know SI units. Before fast-unsteady 0.6.0 it held every "
    "result to 0.01, which is wrong for metres. Use harness/compare.py of 0.6.0 or newer."
)


def script_knows_si(script):
    """Tell from its text, to save two long runs. run_harness checks the report itself."""
    return "SI Units" in Path(script).read_text(encoding="utf-8", errors="replace")


def _is_us(path):
    with h5py.File(path, "r") as hdf:
        units = np.ravel(hdf.attrs.get("Units System", ""))
        return units.size == 1 and _text(units[0]) == "US Customary"


def run_harness(
    script,
    baseline,
    candidate,
    output,
    label,
    flow_tolerance,
    volume_tolerance,
    timeout=HARNESS_TIMEOUT_SECONDS,
):
    script = Path(script).resolve(strict=True)
    if not script.is_file():
        raise ValueError(f"Comparison script is not a file: {script}")
    # The script picks the water surface limit itself: 0.01 ft, or 0.003 m in SI.
    # Safe: an argv list with no shell, run by this interpreter. The script
    # is a resolved, existing file; the other arguments are fixed flags,
    # numbers and paths the caller resolved.
    try:
        response = subprocess.run(
            [
                sys.executable,
                str(script),
                "--baseline",
                str(baseline),
                "--candidate",
                str(candidate),
                "--out-dir",
                str(output),
                "--label",
                str(label),
                "--flow-rel-tol",
                str(float(flow_tolerance)),
                "--volume-rel-tol",
                str(float(volume_tolerance)),
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"fast-unsteady comparison exceeded {timeout} seconds"
        ) from exc
    if response.returncode:
        raise RuntimeError(
            f"fast-unsteady comparison failed: {response.stderr or response.stdout}"
        )
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    if report.get("schema") != "fast-unsteady-parity/v1":
        raise ValueError("Expected the fast-unsteady v1 comparison report")
    if "units" not in report and not (_is_us(baseline) and _is_us(candidate)):
        raise ValueError(US_ONLY_SCRIPT)
    return report


def _text(value):
    if isinstance(value, bytes):
        return value.decode("latin-1").strip(" \x00")
    return str(value)


def _axes(hdf, path, index, shape):
    parent = path.split("/Cross Sections/", 1)[0]
    if parent == path:
        parent = path.rsplit("/", 1)[0]
    coords = {"index": list(index)}
    stamp = hdf.get(f"{parent}/Time Date Stamp")
    time = hdf.get(f"{parent}/Time")
    if stamp is not None and stamp.shape == (shape[0],):
        coords["time"] = _text(stamp[index[0]])
    elif time is not None and time.shape == (shape[0],):
        coords["time"] = float(time[index[0]])
        coords["time_units"] = _text(
            time.attrs.get("Units", "days from simulation start")
        )
    sections = hdf.get(XS_ATTRIBUTES)
    if (
        "/Cross Sections/" in path
        and sections is not None
        and len(index) >= 2
        and sections.shape == (shape[-1],)
        and sections.dtype.names
    ):
        coords["location"] = {
            key: _text(sections[key][index[-1]])
            for key in ("River", "Reach", "Station", "River Station")
            if key in sections.dtype.names
        }
    return coords


def _deltas(a, b):
    """Use the harness's absolute finite delta and track any nonfinite mismatch."""
    x = np.asarray(a[()], dtype=np.float64)
    y = np.asarray(b[()], dtype=np.float64)
    finite = np.isfinite(x) & np.isfinite(y)
    mismatch = ~finite & (x != y) & ~(np.isnan(x) & np.isnan(y))
    return x, y, finite, mismatch


def collect_evidence(report, baseline, candidate):
    """Attach extrema coordinates and checks for invalid or unaligned outputs."""
    issues = []
    nonfinite_hydraulics = []
    if (
        not report["counts"]["baseline_datasets"]
        or not report["counts"]["candidate_datasets"]
    ):
        issues.append("Both engines must produce non-empty Results/Unsteady datasets")
    if report["baseline"]["placeholder"] or report["candidate"]["placeholder"]:
        issues.append("Placeholder results cannot qualify for parity")

    with h5py.File(baseline, "r") as a, h5py.File(candidate, "r") as b:
        for path in (
            f"{BASE_SERIES}/Time",
            f"{BASE_SERIES}/Time Date Stamp",
            XS_ATTRIBUTES,
        ):
            if path in a and (
                path not in b or not np.array_equal(a[path][()], b[path][()])
            ):
                issues.append(f"Result axes differ at {path}")
        for row in report["datasets"]:
            if row["status"] != "numeric" or row["bitwise"]:
                continue
            path = row["path"]
            x, y, finite, mismatch = _deltas(a[path], b[path])
            if mismatch.any():
                index = tuple(
                    int(i) for i in np.unravel_index(mismatch.argmax(), x.shape)
                )
                row["nonfinite_mismatches"] = int(mismatch.sum())
                row["first_nonfinite_mismatch"] = (
                    _axes(a, path, index, x.shape) if x.ndim else {"index": []}
                )
                if path.startswith(BASE_SERIES + "/") and row["cat"] in ("wse", "flow"):
                    nonfinite_hydraulics.append(path)
            if row["max_abs"] > 0:
                delta = np.zeros_like(x)
                np.subtract(x, y, out=delta, where=finite)
                index = tuple(
                    int(i) for i in np.unravel_index(np.abs(delta).argmax(), x.shape)
                )
                row["worst_difference"] = {
                    **(_axes(a, path, index, x.shape) if x.ndim else {"index": []}),
                    "baseline": float(x[index]),
                    "candidate": float(y[index]),
                }

    l1, l2 = report["l1"], report["l2"]
    l1["reasons"].extend(issues)
    l2["reasons"].extend(issues)
    if report["counts"]["extra_in_candidate"]:
        l1["reasons"].append("Candidate contains extra unsteady datasets")
    if nonfinite_hydraulics:
        l2["reasons"].append("Nonfinite water surface or flow values differ")
    volume = l2["metrics"]["volume"]
    native_error = volume["baseline_error_acre_ft"]
    if native_error is not None and not np.isfinite(native_error):
        l2["reasons"].append("Native volume accounting error is nonfinite")
    l1["pass"] = not l1["reasons"]
    l2["pass"] = not l2["reasons"]
    return not issues and not nonfinite_hydraulics


def statistical_floor(report, native_report, baseline, candidate, repeat):
    """Compare the empirical absolute-error distributions to a native repeat.

    Each ordered error magnitude must be bounded by the corresponding
    native-vs-native error for that dataset. Check categorical datasets and
    non-volatile scalar summary attributes against the same repeat.
    """
    if any(
        side["placeholder"]
        for side in (native_report["baseline"], native_report["candidate"])
    ):
        return ["The native repeat produced placeholder results"]
    failures = []
    floor = {row["path"]: row for row in native_report["datasets"]}
    with (
        h5py.File(baseline, "r") as a,
        h5py.File(candidate, "r") as b,
        h5py.File(repeat, "r") as c,
    ):
        for row in report["datasets"]:
            path = row["path"]
            other = floor.pop(path, {})
            if row["status"] not in ("numeric", "non-numeric") or row[
                "status"
            ] != other.get("status"):
                failures.append(f"Incompatible dataset layout at {path}")
                continue
            if row["bitwise"]:
                continue
            if row["status"] != "numeric":
                failures.append(f"Non-numeric dataset differs at {path}")
                continue
            if other.get("bitwise"):
                failures.append(
                    f"Candidate differs above a bitwise native floor at {path}"
                )
                continue
            x, y, finite, bad = _deltas(a[path], b[path])
            _, z, floor_finite, floor_bad = _deltas(a[path], c[path])
            if bad.any() or floor_bad.any() or not np.array_equal(finite, floor_finite):
                failures.append(f"Incompatible finite values at {path}")
                continue
            if np.any(
                np.sort(np.abs(x[finite] - y[finite]))
                > np.sort(np.abs(x[finite] - z[finite]))
            ):
                failures.append(
                    f"Candidate error distribution exceeds native repeat at {path}"
                )
        if floor:
            failures.append("Native repeat contains extra unsteady datasets")
    native_attrs = {row["attr"]: row for row in native_report["summary_attrs"]}
    for row in report["summary_attrs"]:
        if row["bitwise"] or row["volatile"]:
            continue
        other = native_attrs.get(row["attr"], {})
        delta, limit = row.get("abs_diff"), other.get("abs_diff")
        if (
            delta is None
            or limit is None
            or not np.isfinite([delta, limit]).all()
            or delta > limit
        ):
            failures.append(
                f"Candidate summary difference exceeds native repeat at {row['attr']}"
            )
    return failures


def _steps(run):
    """Say how unconverged 2D steps were taken, and with which options the engine ran."""
    if "solve_seconds" not in run:  # Never started: these are only the options asked for.
        return
    options = run.get("engine_options") or {}
    arguments = options.get("arguments") or []
    if arguments:
        yield f"- engine options {' '.join(arguments)}"
    if options.get("follow_ras_exactly") and "--follow-ras-exactly" not in arguments:
        yield (
            "- exact steps were requested, but the solve command left out --follow-ras-exactly: "
            "the engine's help does not name the option or could not be read"
        )
    engine = (run.get("solver_report") or {}).get("engine_report") or {}
    if steps := engine.get("converged_steps"):
        yield (
            f"- steps kept as HEC-RAS keeps them {steps.get('follow_ras_exactly')}, "
            f"steps repeated {steps.get('steps_redone')}, "
            f"steps not converged {steps.get('steps_not_converged')}"
        )


def format_report(result, native_cores):
    lines = [
        f"# Engine comparison for plan {result.plan_number}",
        "",
        "| Run | Value |",
        "|---|---|",
        f"| Verdict | {result.parity_level or result.status.replace('_', ' ')} |",
        f"| Native HEC-RAS cores requested | {native_cores} |",
        "",
        "## Timings",
        "",
        "| Measurement | Seconds |",
        "|---|---:|",
    ]
    for name, seconds in result.timings.items():
        lines.append(f"| {name} | {seconds:.6g} |")
    for name, run in result.runs.items():
        lines.extend(("", f"## {name}"))
        for key in (
            "selected_executable_sha256",
            "native_solver_sha256",
            "selected_executable_path",
            "result_hdf",
            "preprocess_signal",
            "intel_libm",
            "failure_stage",
            "failure_detail",
            "cli_diagnostic",
        ):
            if run.get(key) is not None:
                lines.append(f"- {key.replace('_', ' ')} {run[key]}")
        lines.extend(_steps(run))
    if result.failure:
        lines.extend(("", result.failure))
    if not result.comparison:
        return "\n".join(lines) + "\n"

    report = result.comparison
    lines.extend(
        ("", f"Native program version {report['baseline']['program_version']}")
    )
    for level in ("l1", "l2", "l3"):
        check = report[level]
        status = {True: "pass", False: "fail", None: "unevaluated"}[check["pass"]]
        lines.extend(("", f"## {level.upper()} {status}", ""))
        lines.extend(f"- {reason}" for reason in check["reasons"])
    metrics = report["l2"]["metrics"]
    units = {"length": "ft", "flow": "cfs", "volume": "acre-ft"} | report.get("units", {})
    lines.extend(
        (
            "",
            "## Engineering metrics",
            "",
            f"- Maximum absolute WSE difference ({units['length']}) {metrics['wse']['max_abs']}",
            f"- Maximum absolute flow difference ({units['flow']}) {metrics['flow']['max_abs']}",
            f"- Maximum relative flow difference {metrics['flow']['max_rel']}",
            f"- Native volume error ({units['volume']}) {metrics['volume']['baseline_error_acre_ft']}",
            f"- Rust volume error ({units['volume']}) {metrics['volume']['candidate_error_acre_ft']}",
            "",
            "## Datasets",
            "",
            "| Dataset | Status | Bitwise | Max absolute difference | Worst index, time and location |",
            "|---|---|---|---:|---|",
        )
    )
    for row in report["datasets"]:
        diff = row.get("worst_difference", row.get("first_nonfinite_mismatch", {}))
        location = ", ".join(f"{k}={v}" for k, v in diff.items())
        lines.append(
            f"| {row['path'].removeprefix(ROOT + '/')} | {row['status']} | "
            f"{row['bitwise']} | {row.get('max_abs', '')} | {location} |"
        )
    lines.extend(
        (
            "",
            "The comparator's original evidence is in [harness/report.md](harness/report.md).",
        )
    )
    if units["length"] != "ft":
        lines.append(
            "Scripts up to 0.7.0 write ft and cfs beside some values there. The values are in "
            f"{units['length']} and {units['flow']}."
        )
    return "\n".join(lines) + "\n"
