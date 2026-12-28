"""Portable one-core steady-plan execution and steady result validation.

:func:`execute_request` is the common in-container entry point for Docker and
Slurm/Apptainer. It never computes in the source project: a complete project
tree is copied to the request's isolated output directory before
:class:`RasCmdr` is initialized, and the outcome is written as a
``ras-commander-execution-receipt/v1`` JSON receipt.

:func:`validate_steady_results` checks that a computed steady plan HDF carries
finite results for every authored profile and that each result cross section's
flow matches the effective authored flow schedule. It is exported top-level as
``from ras_commander import validate_steady_results``.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Union

from ..Decorators import log_call
from ..fast_hdf import read_attr, read_attrs, read_typed, reraise_required
from ..LoggingConfig import get_logger
from ..RasCmdr import RasCmdr
from ..RasPrj import RasPrj
from ..RasSteady import RasSteady
from ..hdf.HdfResultsPlan import HdfResultsPlan
from ..results.ResultsParser import ResultsParser
from .ExecutionContract import (
    STORED_MAPS_OUTPUT_DIRECTORY,
    _validate_stored_maps_receipt,
    PreprocessPolicy,
    RasExecutionReceipt,
    RasExecutionRequest,
    sha256_file,
    utc_now,
)


logger = get_logger(__name__)
_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?")
_GEOMETRY_FILE = re.compile(r"^\s*Geom File\s*=\s*g([0-9]+)\s*$", re.IGNORECASE)


def _copytree_with_file_digest(
    source_root: Path,
    destination_root: Path,
    selected_file: Path,
) -> tuple[str, str]:
    """Copy one tree while hashing the exact bytes written to the runtime copy."""
    root = source_root.resolve()
    selected = selected_file.resolve()
    if not root.is_dir() or not selected.is_file() or not selected.is_relative_to(root):
        raise ValueError("Selected project must be a regular member of its project tree")
    if destination_root.exists():
        raise FileExistsError(f"Runtime project directory already exists: {destination_root}")

    items = list(root.rglob("*"))
    links = [item for item in items if item.is_symlink()]
    if links:
        raise ValueError(f"Project trees cannot contain symbolic links: {links[0]}")

    destination_root.mkdir(parents=True)
    directories = sorted(
        (item for item in items if item.is_dir()),
        key=lambda item: (len(item.relative_to(root).parts), item.as_posix()),
    )
    for directory in directories:
        (destination_root / directory.relative_to(root)).mkdir()

    tree_digest = hashlib.sha256()
    project_digest = hashlib.sha256()
    selected_seen = False
    files = sorted(
        (item for item in items if item.is_file()),
        key=lambda item: item.relative_to(root).as_posix(),
    )
    for source in files:
        relative = source.relative_to(root)
        destination = destination_root / relative
        is_selected = source.resolve() == selected
        selected_seen = selected_seen or is_selected
        tree_digest.update(relative.as_posix().encode("utf-8"))
        tree_digest.update(b"\0")
        with source.open("rb") as reader, destination.open("xb") as writer:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                writer.write(block)
                tree_digest.update(block)
                if is_selected:
                    project_digest.update(block)
        tree_digest.update(b"\0")
        shutil.copystat(source, destination, follow_symlinks=False)

    if not selected_seen:
        raise ValueError("Selected project disappeared while staging the runtime tree")
    for directory in reversed(directories):
        shutil.copystat(
            directory,
            destination_root / directory.relative_to(root),
            follow_symlinks=False,
        )
    shutil.copystat(root, destination_root, follow_symlinks=False)
    return tree_digest.hexdigest(), project_digest.hexdigest()


def _retained_content(path: Path) -> dict[str, str]:
    """Digest a retained compiled artifact by content, not file stats."""
    if path.suffix.lower() == ".hdf" and _is_hdf5(path):
        return {"content_method": "hdf5-objects", "content_sha256": _hdf_content_digest(path)}
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return {"content_method": "bytes", "content_sha256": digest.hexdigest()}


def _is_hdf5(path: Path) -> bool:
    import h5py

    return bool(h5py.is_hdf5(path))


def _hdf_content_digest(path: Path) -> str:
    """Return a SHA-256 of an HDF5 file's groups, datasets and attributes.

    Object names are visited in sorted order; each contributes its name, its
    attributes (sorted by name, as dtype and bytes) and, for datasets, dtype,
    shape and raw bytes read in row blocks. Free space and object-header
    bookkeeping are excluded, so rewriting an unchanged file keeps its digest.
    """
    import h5py
    import numpy as np

    digest = hashlib.sha256()

    def raw(array: Any) -> bytes:
        # Variable-length strings load as object arrays, whose bytes are pointers.
        if array.dtype.kind == "O":
            return b"\0".join(repr(item).encode("utf-8") for item in array.ravel())
        return np.ascontiguousarray(array).tobytes()

    def add(value: Any) -> None:
        array = np.asarray(value)
        digest.update(str(array.dtype).encode())
        digest.update(str(array.shape).encode())
        digest.update(raw(array))

    with h5py.File(path, "r") as handle:
        names = [""]
        handle.visit(names.append)
        for name in sorted(names):
            node = handle[name] if name else handle
            digest.update(b"\0" + name.encode("utf-8") + b"\0")
            for key in sorted(node.attrs):
                digest.update(key.encode("utf-8"))
                add(read_attr(node, key))
            if isinstance(node, h5py.Dataset):
                digest.update(str(node.dtype).encode())
                digest.update(str(node.shape).encode())
                if node.shape and node.shape[0]:
                    step = max(1, (64 * 1024 * 1024) // max(1, read_typed(node, slice(None, 1)).nbytes))
                    for start in range(0, node.shape[0], step):
                        digest.update(raw(read_typed(node, slice(start, start + step))))
                elif node.shape == ():
                    add(read_typed(node))
    return digest.hexdigest()


def _geometry_number(plan_path: Path) -> str:
    for line in plan_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _GEOMETRY_FILE.match(line)
        if match:
            return match.group(1)
    raise ValueError(f"Plan has no Geom File reference: {plan_path}")


def _prepare_preprocessing(
    policy: str, runtime_project: Path, plan_path: Path
) -> tuple[dict[str, Any], tuple[Path, ...]]:
    """Perform fail-closed preprocessing cleanup before RasCmdr is invoked."""
    geometry_number = _geometry_number(plan_path)
    c_path = runtime_project.parent / f"{runtime_project.stem}.c{geometry_number}"
    geom_hdf = runtime_project.parent / (
        f"{runtime_project.stem}.g{geometry_number}.hdf"
    )
    candidates = (c_path, geom_hdf)
    value = PreprocessPolicy(policy)
    targets = ()
    required_outputs = ()
    retained = []
    if value is PreprocessPolicy.REUSE:
        for path in candidates:
            if path.is_file() and path.stat().st_size > 0:
                item = {
                    "path": path.name,
                    "size_bytes": path.stat().st_size,
                    "mtime_ns": path.stat().st_mtime_ns,
                }
                item.update(_retained_content(path))
                retained.append(item)
        if not retained:
            raise ValueError(
                "REUSE requires an existing nonempty compiled geometry artifact: "
                f"{c_path.name} or {geom_hdf.name}"
            )
        required_outputs = tuple(
            runtime_project.parent / item["path"] for item in retained
        )
    elif value is PreprocessPolicy.REBUILD:
        targets = (c_path,)
        required_outputs = candidates
    elif value is PreprocessPolicy.FORCE_REBUILD:
        targets = candidates
        required_outputs = candidates
    preexisting = [
        {
            "path": path.name,
            "size_bytes": path.stat().st_size,
            "mtime_ns": path.stat().st_mtime_ns,
        }
        for path in candidates
        if path.is_file() and path.stat().st_size > 0
    ]
    verified_absent = {path.name for path in candidates if not path.exists()}
    removed = []
    for path in targets:
        if path.exists():
            before = path.stat()
            path.unlink()
            if path.exists():
                raise RuntimeError(f"Preprocessor artifact could not be removed: {path}")
            removed.append(
                {
                    "path": path.name,
                    "size_bytes": before.st_size,
                    "mtime_ns": before.st_mtime_ns,
                }
            )
        verified_absent.add(path.name)
    evidence = {
        "requested_policy": value.value,
        "effective_action": (
            "reuse" if value is PreprocessPolicy.REUSE else "explicit-clean-and-rebuild"
        ),
        "removed_artifacts": removed,
        "retained_artifacts_before": retained,
        "preexisting_artifacts": preexisting,
        "verified_absent_before_compute": sorted(verified_absent),
        "candidate_outputs": [path.name for path in candidates],
        "required_outputs": [path.name for path in required_outputs],
        "passed": False,
    }
    return evidence, required_outputs


def _complete_preprocessing_evidence(
    evidence: dict[str, Any], required_outputs: tuple[Path, ...], run_started_ns: int
) -> bool:
    if evidence["effective_action"] == "reuse":
        after = []
        for path, prior in zip(
            required_outputs, evidence["retained_artifacts_before"]
        ):
            if not path.is_file() or path.stat().st_size <= 0:
                evidence["error"] = f"Retained preprocessor artifact missing: {prior['path']}"
                evidence["passed"] = False
                return False
            item = {
                "path": path.name,
                "size_bytes": path.stat().st_size,
                "mtime_ns": path.stat().st_mtime_ns,
            }
            item.update(_retained_content(path))
            after.append(item)
        evidence["retained_artifacts_after"] = after
        # HEC-RAS may reopen or rewrite compiled geometry on any run: a 2D
        # geometry HDF gets new HDF5 bookkeeping bytes, and the legacy c## file
        # can be rewritten byte for byte. Neither changes the geometry, so a
        # retained artifact is unchanged when its content digest matches.
        evidence["retained_unchanged"] = all(
            item["content_method"] == prior["content_method"]
            and item["content_sha256"] == prior["content_sha256"]
            for item, prior in zip(after, evidence["retained_artifacts_before"])
        )
        evidence["passed"] = bool(after) and evidence["retained_unchanged"]
        return bool(evidence["passed"])
    generated = []
    verified_absent = set(evidence["verified_absent_before_compute"])
    for path in required_outputs:
        if not path.is_file() or path.stat().st_size <= 0:
            continue
        fresh_for_run = (
            path.name in verified_absent or path.stat().st_mtime_ns >= run_started_ns
        )
        generated.append(
            {
                "path": path.name,
                "size_bytes": path.stat().st_size,
                "mtime_ns": path.stat().st_mtime_ns,
                "fresh_for_run": fresh_for_run,
                "created_after_verified_absence": path.name in verified_absent,
            }
        )
    evidence["generated_artifacts"] = generated
    # HEC-RAS 6.6 may compile 1D geometry to either the legacy c## file or the
    # geometry HDF. Reappearance after verified absence is strongest; a
    # rewritten pre-existing alternate is accepted only when fresh for this run.
    evidence["passed"] = any(item["fresh_for_run"] for item in generated)
    if not evidence["passed"]:
        evidence["error"] = "No fresh compiled geometry artifact was produced"
    return bool(evidence["passed"])


def _reference_line_preflight(plan_path: Path, ras_executable: str) -> dict[str, Any]:
    """Report 2D reference lines and warn when this runtime cannot repair them."""
    from ..geom._reference_line_connectivity import (
        geometry_text_has_2d_reference_lines,
        reference_line_runtime_warning,
    )

    geom_text = plan_path.with_suffix(f".g{_geometry_number(plan_path)}")
    present = geometry_text_has_2d_reference_lines(geom_text)
    warning = reference_line_runtime_warning(ras_executable) if present else None
    if warning:
        logger.warning("%s", warning)
    return {"two_d_lines_present": present, "warning": warning, "recovery": None}


def _relative(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _station(value: Any) -> float:
    match = _NUMBER.search(str(value))
    if not match:
        raise ValueError(f"River station is not numeric: {value!r}")
    return float(match.group())


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


@log_call
def validate_steady_results(
    hdf_path: Union[str, Path],
    flow_path: Union[str, Path],
    *,
    absolute_tolerance: float = 0.01,
    relative_tolerance: float = 1e-6,
) -> dict[str, Any]:
    """Validate steady HDF rows and the effective authored flow schedule.

    Flow changes are applied downstream in descending river-station order for
    each river/reach. Every steady result cross section must map to an authored
    effective flow for its profile within ``max(abs_tol, rel_tol * |flow|)``.
    The function never raises for unreadable or inconsistent inputs; it fails
    closed with ``passed=False`` and one or more reason codes.

    Args:
        hdf_path (Union[str, Path]): Computed steady plan HDF (``.p##.hdf``).
        flow_path (Union[str, Path]): Steady flow file (``.f##``) the plan ran with.
        absolute_tolerance (float): Absolute flow tolerance (model units).
        relative_tolerance (float): Relative flow tolerance.

    Returns:
        dict[str, Any]: Summary with ``passed`` (bool), ``reason_codes``
        (list of str), ``result_row_count``, ``authored_profile_count``,
        ``result_profile_count``, ``flow_rows_compared``,
        ``flow_rows_unmatched``, ``flow_mismatch_count``,
        ``max_absolute_flow_mismatch``, ``max_relative_flow_mismatch``, the two
        tolerances, and ``error``/``missing_columns`` when applicable. Reason
        codes: ``STEADY_RESULTS_UNREADABLE``, ``STEADY_RESULTS_EMPTY``,
        ``STEADY_PROFILE_MISMATCH``, ``STEADY_RESULT_COLUMNS_MISSING``,
        ``STEADY_NONFINITE_FLOW``, ``STEADY_NONFINITE_WSEL``,
        ``STEADY_FLOW_SCHEDULE_INVALID``, ``STEADY_FLOW_SCHEDULE_UNMATCHED``,
        ``STEADY_FLOW_SCHEDULE_MISMATCH``, ``STEADY_FLOW_ROWS_NOT_COMPARED``.

    Examples:
        >>> from ras_commander import validate_steady_results
        >>> summary = validate_steady_results("Model.p01.hdf", "Model.f01")
        >>> summary["passed"], summary["reason_codes"]  # doctest: +SKIP
        (True, [])
    """
    reason_codes = []
    summary = {
        "passed": False,
        "reason_codes": reason_codes,
        "result_row_count": 0,
        "authored_profile_count": 0,
        "result_profile_count": 0,
        "flow_rows_compared": 0,
        "flow_rows_unmatched": 0,
        "flow_mismatch_count": 0,
        "max_absolute_flow_mismatch": None,
        "max_relative_flow_mismatch": None,
        "flow_tolerance_absolute": absolute_tolerance,
        "flow_tolerance_relative": relative_tolerance,
    }
    try:
        authored = RasSteady.read_flow_file(Path(flow_path))
        authored_profiles = [str(item).strip() for item in authored["profile_names"]]
        result_profiles = [
            str(item).strip()
            for item in HdfResultsPlan.get_steady_profile_names(Path(hdf_path))
        ]
        results = HdfResultsPlan.get_steady_results(Path(hdf_path))
    except Exception as exc:
        reason_codes.append("STEADY_RESULTS_UNREADABLE")
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return summary

    summary["result_row_count"] = len(results)
    summary["authored_profile_count"] = len(authored_profiles)
    summary["result_profile_count"] = len(result_profiles)
    if results.empty:
        reason_codes.append("STEADY_RESULTS_EMPTY")
    if len(authored_profiles) != len(result_profiles) or set(authored_profiles) != set(
        result_profiles
    ):
        reason_codes.append("STEADY_PROFILE_MISMATCH")
    required = {"river", "reach", "node_id", "profile", "flow", "wsel"}
    if not required.issubset(results.columns):
        reason_codes.append("STEADY_RESULT_COLUMNS_MISSING")
        summary["missing_columns"] = sorted(required - set(results.columns))
        return summary

    finite_flow = results["flow"].map(_finite)
    finite_wsel = results["wsel"].map(_finite)
    if not finite_flow.all():
        reason_codes.append("STEADY_NONFINITE_FLOW")
    if not finite_wsel.all():
        reason_codes.append("STEADY_NONFINITE_WSEL")

    schedule = {}
    try:
        for change in authored["flow_changes"]:
            key = (str(change["river"]).strip(), str(change["reach"]).strip())
            schedule.setdefault(key, []).append(
                (
                    _station(change["station"]),
                    [float(item) for item in change["flows"]],
                )
            )
    except (KeyError, TypeError, ValueError) as exc:
        reason_codes.append("STEADY_FLOW_SCHEDULE_INVALID")
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return summary
    for changes in schedule.values():
        changes.sort(key=lambda item: item[0], reverse=True)

    profile_index = {name: index for index, name in enumerate(authored_profiles)}
    absolute_mismatches = []
    relative_mismatches = []
    unmatched = 0
    mismatches = 0
    compared = 0
    for row in results.itertuples(index=False):
        key = (str(row.river).strip(), str(row.reach).strip())
        try:
            station = _station(row.node_id)
            index = profile_index[str(row.profile).strip()]
            candidates = [item for item in schedule.get(key, []) if item[0] >= station]
            selected = min(candidates, key=lambda item: item[0])
            expected = selected[1][index]
        except (KeyError, ValueError, IndexError):
            unmatched += 1
            continue
        if not _finite(row.flow):
            continue
        actual = float(row.flow)
        compared += 1
        absolute = abs(actual - expected)
        relative = absolute / max(abs(expected), absolute_tolerance, 1e-12)
        absolute_mismatches.append(absolute)
        relative_mismatches.append(relative)
        tolerance = max(absolute_tolerance, relative_tolerance * abs(expected))
        if absolute > tolerance:
            mismatches += 1

    summary.update(
        {
            "flow_rows_compared": compared,
            "flow_rows_unmatched": unmatched,
            "flow_mismatch_count": mismatches,
            "max_absolute_flow_mismatch": (
                max(absolute_mismatches) if absolute_mismatches else None
            ),
            "max_relative_flow_mismatch": (
                max(relative_mismatches) if relative_mismatches else None
            ),
        }
    )
    if unmatched:
        reason_codes.append("STEADY_FLOW_SCHEDULE_UNMATCHED")
    if mismatches:
        reason_codes.append("STEADY_FLOW_SCHEDULE_MISMATCH")
    if not compared:
        reason_codes.append("STEADY_FLOW_ROWS_NOT_COMPARED")
    summary["passed"] = not reason_codes
    return summary


#: Whole-model volume error, in percent, above which unsteady results fail.
#: HEC-RAS guidance treats a volume error under about one percent as sound.
UNSTEADY_VOLUME_ERROR_PERCENT_LIMIT = 1.0

#: Relative tolerance between the authored inline inflow volume and the
#: boundary inflow HEC-RAS reports, applied only when the inflow is determinable.
UNSTEADY_INFLOW_RELATIVE_TOLERANCE = 0.01

_VOLUME_ACCOUNTING_GROUP = "Results/Unsteady/Summary/Volume Accounting"
_VOLUME_ACCOUNTING_FIELDS = {
    "volume_error": "Error",
    "volume_error_percent": "Error Percent",
    "boundary_inflow_volume": "Total Boundary Flux of Water In",
    "boundary_outflow_volume": "Total Boundary Flux of Water Out",
    "volume_starting": "Volume Starting",
    "volume_ending": "Volume Ending",
}
# HEC-RAS 5.x has no Volume Accounting group: the same accounting is a set of
# "Vol Accounting ..." attributes on the summary group, with the units inside
# the "Vol Accounting" text ("Volume Accounting in Acre Feet").
_LEGACY_VOLUME_ACCOUNTING_GROUP = "Results/Unsteady/Summary"
_LEGACY_VOLUME_ACCOUNTING_FIELDS = {
    "volume_error": "Vol Accounting Error",
    "volume_error_percent": "Vol Accounting Error Percentage",
    "boundary_outflow_volume": "Vol Accounting DS Outflow",
    "volume_starting": "Vol Accounting Cell Start",
    "volume_ending": "Vol Accounting Cell End",
}
_LEGACY_INFLOW_ATTRIBUTES = ("Vol Accounting US Inflow", "Vol Accounting Lat Hydro")
# Net exchange terms: when nonzero, total inflow cannot be separated from outflow.
_LEGACY_NET_ATTRIBUTES = (
    "Vol Accounting 2D Bdry", "Vol Accounting Groundwater", "Vol Accounting LS, Pump Div")
_CUBIC_FEET_PER_ACRE_FOOT = 43560.0
_INTERVAL_UNIT_SECONDS = {"SEC": 1, "MIN": 60, "HOUR": 3600, "DAY": 86400}
_INFLOW_HYDROGRAPH_KEYS = (
    "Flow Hydrograph=",
    "Lateral Inflow Hydrograph=",
    "Uniform Lateral Inflow Hydrograph=",
    "Uniform Lateral Inflow=",
)
_STAGE_DRIVEN_KEYS = (
    "Stage Hydrograph=",
    "Stage and Flow Hydrograph=",
    "Observed Stage and Flow Hydrograph=",
)
_PRECIPITATION_HYDROGRAPH_KEY = "Precipitation Hydrograph="
_GROUNDWATER_INTERFLOW_KEY = "Ground Water Interflow="
_NUMERIC_ROW = re.compile(r"[0-9.+\-Ee ]+")
_FLOW_MULTIPLIER_KEY = "Flow Hydrograph QMult="
_FLOW_MINIMUM_KEY = "Flow Hydrograph QMin="
# Boundary types that put no water into the model through an authored series:
# outflow conditions and structure operations.
_NO_INFLOW_KEYS = (
    "Rating Curve=",
    "Friction Slope=",
    "Gate Name=",
    "Elev Controlled Gate=",
    "Navigation Dam=",
    "Rule Operation=",
)


def _plan_flow_type(flow_path: Path) -> str | None:
    """Classify a plan by the flow file it runs: ``.f##`` or ``.u##``.

    The suffix is exact. ``RasPlan.get_plan_flow_type`` infers from project
    tables and reports a quasi-unsteady sediment plan as steady.
    """
    suffix = flow_path.suffix.lower()
    if re.fullmatch(r"\.f\d{2}", suffix):
        return "steady"
    if re.fullmatch(r"\.u\d{2}", suffix):
        return "unsteady"
    return None


def _interval_seconds(token: Any) -> float | None:
    match = re.fullmatch(r"\s*(\d+)\s*(SEC|MIN|HOUR|DAY)S?\s*", str(token).upper())
    if not match:
        return None
    return float(int(match.group(1)) * _INTERVAL_UNIT_SECONDS[match.group(2)])


def _ras_datetime(day: str, clock: str):
    from datetime import datetime, timedelta

    try:
        base = datetime.strptime(day.strip(), "%d%b%Y")
    except ValueError:
        return None
    text = clock.replace(":", "").strip()
    if not text.isdigit() or len(text) not in (3, 4):
        return None
    # HEC-RAS writes midnight at the end of a day as 2400.
    return base + timedelta(hours=int(text[:-2]), minutes=int(text[-2:]))


def _simulation_seconds(plan_path: Path) -> float | None:
    """Length of the plan's simulation window, from ``Simulation Date=``."""
    for line in Path(plan_path).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Simulation Date="):
            parts = [part.strip() for part in line.split("=", 1)[1].split(",")]
            if len(parts) != 4:
                return None
            start = _ras_datetime(parts[0], parts[1])
            end = _ras_datetime(parts[2], parts[3])
            if start is None or end is None or end <= start:
                return None
            return (end - start).total_seconds()
    return None


def _count_value(line: str) -> str:
    return line.split("=", 1)[1].strip()


def _positive_count(count: str) -> bool:
    return not count.isdigit() or int(count) > 0


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _classify_boundaries(flow_text: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Classify each ``Boundary Location=`` block for inflow reconciliation.

    Returns ``(model_reasons, boundaries)``. ``model_reasons`` name inflow that
    is not tied to one boundary block. Each boundary carries ``line`` (1-based,
    the ``Boundary Location=`` line), ``location``, ``type``, ``status``, and
    ``reasons``. ``status`` is ``"integrate"`` for an inline inflow series the
    validator can integrate, ``"no_inflow"`` for a boundary that adds no
    authored inflow, and ``"not_checked"`` for any inflow it cannot compute.
    A block of an unrecognized type that carries data rows or a DSS link is
    ``not_checked``; it is never counted as zero inflow. A bare location
    with no series is ``no_inflow``.
    """
    model_reasons: set[str] = set()
    # Match the hydrograph reader's text-mode readlines(). A form feed or a
    # Unicode separator within a record must not shift the boundary's line number.
    lines = re.split(r"\r\n?|\n", flow_text)
    if any(
        line.strip().replace(" ", "").lower() == "precipitationmode=enable"
        for line in lines
    ):
        model_reasons.add("UNSTEADY_INFLOW_PRECIPITATION_ENABLED")

    blocks: list[tuple[int, str, list[str]]] = []
    for number, line in enumerate(lines, start=1):
        if line.startswith("Boundary Location="):
            parts = [part.strip() for part in line.split("=", 1)[1].split(",")]
            blocks.append((number, ",".join(part for part in parts if part), []))
        elif blocks:
            blocks[-1][2].append(line.strip())

    boundaries: list[dict[str, Any]] = []
    for number, location, block in blocks:
        uses_dss = any(line.replace(" ", "").lower() == "usedss=true" for line in block)
        fixed_start = any(
            line.replace(" ", "").lower() == "usefixedstarttime=true" for line in block
        )
        entry: dict[str, Any] = {
            "line": number,
            "location": location,
            "type": None,
            "status": "not_checked",
            "reasons": [],
        }
        reasons: list[str] = entry["reasons"]
        for line in block:
            if line.startswith(_INFLOW_HYDROGRAPH_KEYS):
                entry["type"] = line.split("=", 1)[0]
                if uses_dss:
                    reasons.append("UNSTEADY_INFLOW_FROM_DSS")
                elif not _positive_count(_count_value(line)):
                    entry["status"] = "no_inflow"
                else:
                    entry["status"] = "integrate"
                if fixed_start and entry["status"] != "no_inflow":
                    reasons.append("UNSTEADY_INFLOW_FIXED_START_TIME")
                break
            if line.startswith(_STAGE_DRIVEN_KEYS):
                entry["type"] = line.split("=", 1)[0]
                if uses_dss or _positive_count(_count_value(line)):
                    reasons.append("UNSTEADY_INFLOW_STAGE_DRIVEN_BOUNDARY")
                else:
                    entry["status"] = "no_inflow"
                break
            if line.startswith(_PRECIPITATION_HYDROGRAPH_KEY):
                # Rain on a 2D area is boundary inflow whatever the Precipitation
                # Mode; its volume needs the area, which is not read here.
                entry["type"] = "Precipitation Hydrograph"
                if uses_dss or _positive_count(_count_value(line)):
                    reasons.append("UNSTEADY_INFLOW_PRECIPITATION_HYDROGRAPH")
                else:
                    entry["status"] = "no_inflow"
                break
            if line.startswith(_GROUNDWATER_INTERFLOW_KEY):
                entry["type"] = "Ground Water Interflow"
                if uses_dss or _positive_count(_count_value(line)):
                    reasons.append("UNSTEADY_INFLOW_GROUNDWATER_INTERFLOW")
                else:
                    entry["status"] = "no_inflow"
                break
            if line.startswith(_NO_INFLOW_KEYS):
                entry["type"] = line.split("=", 1)[0]
                entry["status"] = "no_inflow"
                break
        if entry["type"] is None:
            # HEC-RAS also writes bare locations with no series assigned; only
            # a block that carries data or a DSS link can add inflow.
            has_data = any(
                line and _NUMERIC_ROW.fullmatch(line) for line in block
            )
            if uses_dss or has_data:
                reasons.append("UNSTEADY_INFLOW_UNRECOGNIZED_BOUNDARY")
            else:
                entry["status"] = "no_inflow"
        if entry["status"] == "integrate":
            for line in block:
                if line.startswith(_FLOW_MULTIPLIER_KEY):
                    value = _count_value(line)
                    if value and _number(value) != 1.0:
                        reasons.append("UNSTEADY_INFLOW_FLOW_MULTIPLIER")
                elif line.startswith(_FLOW_MINIMUM_KEY):
                    value = _count_value(line)
                    if value:
                        minimum = _number(value)
                        if minimum is None:
                            reasons.append("UNSTEADY_INFLOW_MINIMUM_FLOW")
                        else:
                            entry["minimum_flow"] = minimum
        if reasons:
            entry["status"] = "not_checked"
        boundaries.append(entry)
    return sorted(model_reasons), boundaries


def _inflow_not_determinable(flow_text: str) -> list[str]:
    """Every reason some boundary inflow cannot be predicted from inline ordinates."""
    model_reasons, boundaries = _classify_boundaries(flow_text)
    reasons = set(model_reasons)
    for boundary in boundaries:
        reasons.update(boundary["reasons"])
    return sorted(reasons)


def _integrate_hydrograph(values: list[float], step_seconds: float, window: float) -> float | None:
    """Volume under a linearly interpolated hydrograph over ``[0, window]``.

    Returns ``None`` when the ordinates end before the window does, since
    HEC-RAS would not have run such a plan as authored.
    """
    if len(values) < 2 or (len(values) - 1) * step_seconds < window - 1e-6:
        return None
    total = 0.0
    for index in range(len(values) - 1):
        start = index * step_seconds
        if start >= window:
            break
        first, second = float(values[index]), float(values[index + 1])
        end = start + step_seconds
        if end <= window:
            total += (first + second) / 2.0 * step_seconds
        else:
            fraction = (window - start) / step_seconds
            at_window = first + (second - first) * fraction
            total += (first + at_window) / 2.0 * (window - start)
    return total


@log_call
def _legacy_volume_accounting(legacy: dict) -> tuple[Union[dict, None], list[str]]:
    """Map HEC-RAS 5.x summary attributes onto the 6.x Volume Accounting names.

    Returns ``(attributes, not_determinable)``; ``attributes`` is None when a
    required 5.x attribute is absent.
    """
    names = list(_LEGACY_VOLUME_ACCOUNTING_FIELDS.values()) + list(_LEGACY_INFLOW_ATTRIBUTES)
    if any(name not in legacy for name in names):
        return None, []
    attributes = {
        _VOLUME_ACCOUNTING_FIELDS[field]: legacy[name]
        for field, name in _LEGACY_VOLUME_ACCOUNTING_FIELDS.items()
    }
    try:
        inflow = sum(float(legacy[name]) for name in _LEGACY_INFLOW_ATTRIBUTES)
    except (TypeError, ValueError):
        inflow = float("nan")
    attributes[_VOLUME_ACCOUNTING_FIELDS["boundary_inflow_volume"]] = inflow
    label = legacy["Vol Accounting"]
    if isinstance(label, bytes):
        label = label.decode("utf-8", errors="replace")
    match = re.fullmatch(r"\s*Volume Accounting in\s+(.+?)\s*", str(label))
    attributes["Vol Accounting in"] = match.group(1) if match else None
    net_terms = []
    for name in _LEGACY_NET_ATTRIBUTES:
        try:
            nonzero = float(legacy.get(name, 0.0)) != 0.0
        except (TypeError, ValueError):
            nonzero = True
        if nonzero:
            net_terms.append("UNSTEADY_INFLOW_NET_EXCHANGE_TERMS")
    return attributes, net_terms


_WEIR_RAISE_PATTERN = re.compile(
    r"The weir was raised a maximum of:\s*(?P<amount>{0})\s+at station:\s*(?P<station>{0})".format(
        r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[Ee][-+]?\d+)?"
    ),
    re.IGNORECASE,
)


def _native_geometry_adjustment_diagnostics(messages: str, diagnostics: dict) -> dict:
    """Add weir elevations that HEC-RAS raised by itself to the diagnostics.

    HEC-RAS can raise a weir to the minimum elevation of the connected 2D cells
    and continue. The run then uses geometry that differs from the authored
    weir, so each raise counts as a warning. Amounts and stations stay in model
    units. ``connection_context`` is the most recent SA/2D connection heading.
    Completion and error fields are not changed.
    """
    connection = None
    adjustments = []
    for line_number, line in enumerate(messages.splitlines(), 1):
        heading = re.search(r"The SA 2D Connection at\s+(.+?)\s*$", line, re.IGNORECASE)
        if heading:
            connection = heading.group(1)
        raised = _WEIR_RAISE_PATTERN.search(line)
        if raised:
            adjustments.append({
                "reason_code": "NATIVE_STRUCTURE_ELEVATION_AUTOMATICALLY_RAISED",
                "connection_context": connection,
                "maximum_raise_model_units": float(raised["amount"]),
                "station_model_units": float(raised["station"]),
                "line_number": line_number,
                "native_message": line.strip(),
            })
    result = dict(diagnostics)
    if adjustments:
        # A raise inside a labeled HEC-RAS warning is already counted once.
        counted = {
            text
            for item in diagnostics.get("diagnostics", [])
            for text in (item["message"], *item.get("details", []))
        }
        new = sum(item["native_message"] not in counted for item in adjustments)
        result.update(
            native_geometry_adjustments=adjustments,
            engineering_review_required=True,
            has_warnings=True,
            warning_count=int(diagnostics.get("warning_count", 0)) + new,
        )
    return result


def validate_unsteady_results(
    hdf_path: Union[str, Path],
    flow_path: Union[str, Path],
    plan_path: Union[str, Path],
    *,
    volume_error_percent_limit: float = UNSTEADY_VOLUME_ERROR_PERCENT_LIMIT,
    inflow_relative_tolerance: float = UNSTEADY_INFLOW_RELATIVE_TOLERANCE,
) -> dict[str, Any]:
    """Validate an unsteady result from HEC-RAS's own volume accounting.

    Model-agnostic across 1D, 2D, and combined models: HEC-RAS writes whole-model
    volume accounting to ``Results/Unsteady/Summary/Volume Accounting`` for
    every unsteady run. The result passes when that block exists, its values are
    finite, and the absolute volume error is within
    ``volume_error_percent_limit``.

    Inflow is reconciled boundary by boundary. Each inline flow, lateral
    inflow, or uniform lateral inflow hydrograph is integrated over the
    simulation window. A boundary whose inflow cannot be computed here -- a
    DSS-sourced series, a stage-driven or groundwater boundary, a
    ``Precipitation Hydrograph=``, a fixed start time, a flow multiplier, an
    active minimum flow, or an unrecognized boundary type -- is listed as
    ``not_checked`` with its reasons; it is never counted as zero inflow.

    - When every inflow boundary is integrated and precipitation is disabled,
      the authored volume must match HEC-RAS's ``Total Boundary Flux of Water
      In`` within ``inflow_relative_tolerance`` (status ``passed`` or
      ``failed``).
    - When some boundaries are integrated and others are not checked, the
      integrated volume is a lower bound: it fails only if it exceeds the
      reported inflow by more than the tolerance (status ``partial`` or
      ``failed``).
    - When nothing can be integrated, or the accounting itself is not
      comparable (units, simulation window, HEC-RAS 5.x net exchange terms),
      the status is ``not_applicable``. This includes a run where HEC-RAS
      reports boundary inflow but no boundary holds an inline series to
      integrate (reason ``UNSTEADY_INFLOW_NO_HYDROGRAPHS_INTEGRATED``); the
      authored volume is then unknown, not zero.

    The function never raises for unreadable or inconsistent inputs; it fails
    closed with ``passed=False`` and one or more reason codes.

    Args:
        hdf_path (Union[str, Path]): Computed unsteady plan HDF (``.p##.hdf``).
        flow_path (Union[str, Path]): Unsteady flow file (``.u##``) the plan
            ran with.
        plan_path (Union[str, Path]): Plan file (``.p##``), for the
            simulation window.
        volume_error_percent_limit (float): Largest acceptable
            ``|Error Percent|``.
        inflow_relative_tolerance (float): Relative tolerance for inflow
            reconciliation.

    Returns:
        dict[str, Any]: ``passed``, ``reason_codes``, ``flow_type``,
        ``volume_units``, the volume-accounting values, the limit, and an
        ``inflow_reconciliation`` section with a ``boundaries`` list (one
        entry per ``Boundary Location=`` block: ``location``, ``type``,
        ``status`` of ``checked``, ``not_checked``, or ``no_inflow``,
        ``reasons``, and ``authored_inflow_volume`` when checked). Reason codes:
        ``UNSTEADY_RESULTS_UNREADABLE``, ``UNSTEADY_VOLUME_ACCOUNTING_MISSING``,
        ``UNSTEADY_NONFINITE_VOLUME``, ``UNSTEADY_VOLUME_ERROR_EXCEEDED``,
        ``UNSTEADY_INFLOW_MISMATCH``.

    Examples:
        >>> from ras_commander import validate_unsteady_results
        >>> summary = validate_unsteady_results("M.p01.hdf", "M.u01", "M.p01")  # doctest: +SKIP
        >>> summary["passed"], summary["inflow_reconciliation"]["status"]  # doctest: +SKIP
        (True, 'passed')
    """
    reason_codes: list[str] = []
    reconciliation: dict[str, Any] = {
        "status": "not_applicable",
        "reasons": [],
        "authored_inflow_volume": None,
        "reported_inflow_volume": None,
        "relative_difference": None,
        "tolerance": inflow_relative_tolerance,
        "hydrographs_integrated": 0,
        "boundaries_not_checked": 0,
        "boundaries": [],
    }
    summary: dict[str, Any] = {
        "passed": False,
        "reason_codes": reason_codes,
        "flow_type": "unsteady",
        "volume_units": None,
        "volume_error_percent_limit": volume_error_percent_limit,
        "inflow_reconciliation": reconciliation,
        **{field: None for field in _VOLUME_ACCOUNTING_FIELDS},
    }

    try:
        import h5py

        with h5py.File(hdf_path, "r") as handle:
            group = handle.get(_VOLUME_ACCOUNTING_GROUP)
            attributes = read_attrs(group) if group is not None else None
            legacy_group = handle.get(_LEGACY_VOLUME_ACCOUNTING_GROUP)
            legacy = read_attrs(legacy_group) if legacy_group is not None else {}
    except Exception as exc:  # noqa: BLE001 - fail closed on any read error
        reraise_required(exc)
        summary["error"] = f"{type(exc).__name__}: {exc}"
        reason_codes.append("UNSTEADY_RESULTS_UNREADABLE")
        return summary

    legacy_net_terms: list[str] = []
    if attributes is None and "Vol Accounting" in legacy:
        attributes, legacy_net_terms = _legacy_volume_accounting(legacy)
        summary["volume_accounting_layout"] = "hec-ras-5-summary-attributes"
    missing = (
        list(_VOLUME_ACCOUNTING_FIELDS.values())
        if attributes is None
        else [name for name in _VOLUME_ACCOUNTING_FIELDS.values() if name not in attributes]
    )
    if missing:
        summary["missing_attributes"] = missing
        reason_codes.append("UNSTEADY_VOLUME_ACCOUNTING_MISSING")
        return summary

    units = attributes.get("Vol Accounting in")
    if isinstance(units, bytes):
        units = units.decode("utf-8", errors="replace")
    summary["volume_units"] = str(units).strip() if units is not None else None
    values = {}
    for field, attribute in _VOLUME_ACCOUNTING_FIELDS.items():
        try:
            values[field] = float(attributes[attribute])
        except (TypeError, ValueError):
            values[field] = float("nan")
    summary.update(values)
    if not all(_finite(value) for value in values.values()):
        reason_codes.append("UNSTEADY_NONFINITE_VOLUME")
        return summary
    if abs(values["volume_error_percent"]) > volume_error_percent_limit:
        reason_codes.append("UNSTEADY_VOLUME_ERROR_EXCEEDED")

    # --- inflow reconciliation, boundary by boundary ---------------------------
    # Reasons that make the reported accounting itself not comparable.
    blocking: list[str] = list(legacy_net_terms)
    model_reasons: list[str] = []
    boundaries: list[dict[str, Any]] = []
    try:
        flow_text = Path(flow_path).read_text(encoding="utf-8", errors="replace")
        model_reasons, boundaries = _classify_boundaries(flow_text)
    except OSError:
        blocking.append("UNSTEADY_INFLOW_FLOW_FILE_UNREADABLE")
    if (summary["volume_units"] or "").lower() != "acre feet":
        blocking.append("UNSTEADY_INFLOW_UNITS_UNSUPPORTED")
    window = _simulation_seconds(Path(plan_path))
    if window is None:
        blocking.append("UNSTEADY_INFLOW_SIMULATION_WINDOW_UNREADABLE")

    authored_cubic_feet = 0.0
    pending = {b["line"]: b for b in boundaries if b["status"] == "integrate"}
    if not blocking and pending:
        from ..RasUnsteady import RasUnsteady

        try:
            hydrographs = RasUnsteady.get_inline_hydrograph_boundaries(Path(flow_path))
            rows = {
                int(getattr(row, "line_number")): row
                for row in hydrographs.itertuples(index=False)
            } if len(hydrographs) else {}
        except Exception as exc:  # noqa: BLE001 - the validator never raises
            reconciliation["error"] = f"{type(exc).__name__}: {exc}"
            blocking.append("UNSTEADY_INFLOW_HYDROGRAPHS_UNREADABLE")
            rows = {}
        for line, boundary in ([] if blocking else sorted(pending.items())):
            reasons = boundary["reasons"]
            try:
                row = rows.get(line)
                # ``values`` is a NumPy array: test it for None, never for truth.
                raw = None if row is None else getattr(row, "values", None)
                step = None if row is None else _interval_seconds(getattr(row, "interval", None))
                ordinates = [] if raw is None else [float(v) for v in list(raw)]
                if row is None or not ordinates:
                    reasons.append("UNSTEADY_INFLOW_HYDROGRAPHS_UNREADABLE")
                elif step is None:
                    reasons.append("UNSTEADY_INFLOW_INTERVAL_UNSUPPORTED")
                elif any(not _finite(v) for v in ordinates):
                    reasons.append("UNSTEADY_INFLOW_NONFINITE_ORDINATE")
                elif boundary.get("minimum_flow", 0.0) > min(ordinates):
                    # HEC-RAS raises flows below the minimum; not reproduced here.
                    reasons.append("UNSTEADY_INFLOW_MINIMUM_FLOW")
                else:
                    volume = _integrate_hydrograph(ordinates, step, window)
                    if volume is None:
                        reasons.append("UNSTEADY_INFLOW_HYDROGRAPH_SHORTER_THAN_RUN")
                    else:
                        boundary["status"] = "checked"
                        boundary["authored_inflow_volume"] = (
                            volume / _CUBIC_FEET_PER_ACRE_FOOT
                        )
                        authored_cubic_feet += volume
                        reconciliation["hydrographs_integrated"] += 1
            except Exception as exc:  # noqa: BLE001 - the validator never raises
                reconciliation["error"] = f"{type(exc).__name__}: {exc}"
                reasons.append("UNSTEADY_INFLOW_HYDROGRAPHS_UNREADABLE")
            if boundary["status"] != "checked":
                boundary["status"] = "not_checked"
    for boundary in boundaries:
        boundary.pop("minimum_flow", None)
        if boundary["status"] == "integrate":  # not reached: accounting blocked
            boundary["status"] = "not_checked"
            boundary["reasons"].extend(blocking)
    reconciliation["boundaries"] = boundaries

    unchecked = [b for b in boundaries if b["status"] == "not_checked"]
    reconciliation["boundaries_not_checked"] = len(unchecked)
    not_determinable = set(blocking) | set(model_reasons)
    for boundary in unchecked:
        not_determinable.update(boundary["reasons"])
    checked = reconciliation["hydrographs_integrated"]

    if blocking or (not_determinable and not checked):
        reconciliation["reasons"] = sorted(not_determinable)
    elif not checked and values["boundary_inflow_volume"] != 0:
        # HEC-RAS reports inflow, yet no boundary carries an inline series to
        # integrate: the source is one this validator does not read, so an
        # authored volume of zero would be an assumption, not a measurement.
        reconciliation.update(
            reasons=["UNSTEADY_INFLOW_NO_HYDROGRAPHS_INTEGRATED"],
            reported_inflow_volume=values["boundary_inflow_volume"],
        )
        logger.warning(
            "Inflow reconciliation not applicable for %s: HEC-RAS reports "
            "boundary inflow but no authored hydrograph could be integrated",
            Path(hdf_path).name,
        )
    else:
        authored = authored_cubic_feet / _CUBIC_FEET_PER_ACRE_FOOT
        reported = values["boundary_inflow_volume"]
        scale = max(abs(authored), abs(reported))
        difference = 0.0 if scale == 0 else abs(reported - authored) / scale
        reconciliation.update(
            authored_inflow_volume=authored,
            reported_inflow_volume=reported,
            relative_difference=difference,
        )
        if not not_determinable:
            mismatch = difference > inflow_relative_tolerance
            reconciliation["status"] = "failed" if mismatch else "passed"
        else:
            # Unchecked inflow only adds to the reported total, so the checked
            # boundaries alone must not exceed it.
            reconciliation["reasons"] = sorted(not_determinable)
            mismatch = authored > reported and difference > inflow_relative_tolerance
            reconciliation["status"] = "failed" if mismatch else "partial"
        if mismatch:
            reason_codes.append("UNSTEADY_INFLOW_MISMATCH")

    summary["passed"] = not reason_codes
    return summary


def _ras_commander_version() -> str:
    """The running ras-commander version, recorded in each receipt."""
    from .. import __version__

    return str(__version__)


@log_call
def execute_request(request_path: Union[str, Path]) -> RasExecutionReceipt:
    """Execute a validated request and write ``execution_receipt.json``.

    The source project is verified once immediately before execution.  Hydraulic
    success requires all of the following: ``RasCmdr.compute_plan`` success,
    a non-empty plan HDF, a ``Complete Process`` compute message, no parsed
    compute errors. The solver runs only on an isolated source-tree copy.

    Execution is agnostic to model type: 1D, 2D, and combined models, steady
    and unsteady, run through the same path. Only hydraulic validation depends
    on the plan, chosen by the flow file it runs -- ``validate_steady_results``
    for ``.f##`` and ``validate_unsteady_results`` for ``.u##``. The plan type,
    flow file, and validator are recorded in the receipt's
    ``compute_diagnostics["plan"]``. Any other flow file fails the receipt.
    ``compute_diagnostics["native_geometry_adjustments"]`` lists weirs that
    HEC-RAS raised during the run, when there are any.
    ``compute_diagnostics["ras_commander_version"]`` records the ras-commander
    version that ran the request.
    ``compute_diagnostics["reference_lines"]`` (unsteady plans) says whether the
    geometry text has 2D reference lines, gives a ``warning`` when the Wine
    runtime cannot repair their face connectivity, and holds the ``recovery``
    record from ``RasCmdr.compute_plan`` when a repair was needed. The warning
    does not stop the run.

    When the request carries a ``stored_maps`` block, maps are generated only
    after the steady results pass hydraulic validation, by
    ``RasProcess.store_maps_at_steady_profiles`` on the runtime copy with a
    freshly initialized project object, into ``<output>/maps``. The receipt's
    ``stored_maps`` section records the requested block, ``status``
    (``passed``, ``failed``, or ``skipped``), a reason code, elapsed seconds,
    one row per product with paths relative to the output directory, and any
    error. A mapping failure never changes ``solver_verified``,
    ``hydraulic_validated``, or ``result_validation``. Receipt ``success``
    requires hydraulic success and, when maps were requested, ``passed`` maps.

    Args:
        request_path: Path to a ``ras-commander-execution-request/v1`` JSON.

    Returns:
        RasExecutionReceipt: The validated hydraulic (and stored-map) execution
        evidence.

    Raises:
        ValueError: If request identity, source hashes, plan type, or isolation
            constraints are invalid.  Operational solver failures are recorded
            as failed receipts rather than raised.
    """
    request_file = Path(request_path).resolve()
    request = RasExecutionRequest.read(request_file)
    source_project, output_root = request.resolve_paths(request_file)
    if not source_project.is_file() or source_project.suffix.lower() != ".prj":
        raise ValueError(f"Missing source HEC-RAS project: {source_project}")

    source_tree = source_project.parent.resolve()
    _validate_initial_output(output_root, request)
    output_root.mkdir(parents=True, exist_ok=True)
    runtime_root = output_root / "runtime_project"
    receipt_path = output_root / "execution_receipt.json"
    tree_digest_before, project_digest_before = _copytree_with_file_digest(
        source_tree,
        runtime_root,
        source_project,
    )
    if project_digest_before != request.source_project_sha256:
        raise ValueError("Source project hash does not match execution request")
    if tree_digest_before != request.source_tree_sha256:
        raise ValueError("Source project tree hash does not match execution request")
    runtime_project = runtime_root / source_project.name
    started_at = utc_now()
    error = None
    diagnostics = {}
    messages = ""
    hdf_path = None
    result_hdf_digest = None
    compute_success = False
    solver_verified = False
    hydraulic_validated = False
    result_validation = {
        "passed": False,
        "reason_codes": ["STEADY_RESULTS_NOT_EVALUATED"],
    }
    plan_evidence: dict[str, Any] = {
        "flow_type": None,
        "flow_file": None,
        "validator": None,
    }
    preprocessing_evidence = {
        "requested_policy": request.preprocess_policy,
        "effective_action": "not-started",
        "passed": False,
    }
    fresh_result_evidence = {"passed": False, "reason": "not-started"}
    reference_line_evidence = None

    try:
        ras_object = RasPrj()
        ras_object.initialize(
            runtime_root,
            request.ras_executable,
            prj_file=runtime_project,
            load_results_summary=False,
        )
        plan_row = ras_object.plan_df[
            ras_object.plan_df["plan_number"] == request.plan_number
        ]
        if plan_row.empty or not str(plan_row.iloc[0].get("Flow Path", "")).strip():
            raise ValueError(
                f"Plan {request.plan_number} has no resolvable flow file"
            )
        flow_path = Path(plan_row.iloc[0]["Flow Path"])
        plan_path = runtime_root / f"{runtime_project.stem}.p{request.plan_number}"
        if not plan_path.is_file():
            raise ValueError(f"Selected plan file is missing: {plan_path}")

        # The solver is agnostic to model type; only validation depends on it.
        flow_type = _plan_flow_type(flow_path)
        plan_evidence["flow_file"] = flow_path.name
        if flow_type is None:
            raise ValueError(
                f"Plan {request.plan_number} runs flow file {flow_path.name}; "
                "only steady (.f##) and unsteady (.u##) plans are supported"
            )
        plan_evidence["flow_type"] = flow_type
        plan_evidence["validator"] = (
            "validate_steady_results" if flow_type == "steady" else "validate_unsteady_results"
        )
        result_validation["reason_codes"] = [f"{flow_type.upper()}_RESULTS_NOT_EVALUATED"]
        if request.stored_maps is not None and flow_type != "steady":
            # Stored maps are generated at steady profiles; refuse before
            # spending a solve rather than skip them after one.
            raise ValueError(
                "Stored maps are supported only for steady plans; "
                f"plan {request.plan_number} is unsteady"
            )

        if flow_type == "unsteady":
            reference_line_evidence = _reference_line_preflight(
                plan_path, request.ras_executable
            )
        preprocessing_evidence, required_preprocess_outputs = _prepare_preprocessing(
            request.preprocess_policy, runtime_project, plan_path
        )
        # A copied historic result can never satisfy this execution request.
        hdf_path = runtime_root / (
            f"{runtime_project.stem}.p{request.plan_number}.hdf"
        )
        prior_hdf = None
        if hdf_path.exists():
            prior_hdf = {
                "size_bytes": hdf_path.stat().st_size,
                "mtime_ns": hdf_path.stat().st_mtime_ns,
            }
            hdf_path.unlink()
        if hdf_path.exists():
            raise RuntimeError("Pre-existing result HDF could not be removed")
        run_started_ns = time.time_ns()
        # RasCmdr.compute_plan launches Ras.exe shell-free with a quoted argv
        # command line, so no invocation override is needed here.  Geometry
        # preprocessor cleanup was performed and verified explicitly above.
        result = RasCmdr.compute_plan(
            request.plan_number,
            ras_object=ras_object,
            clear_geompre=False,
            force_geompre=False,
            force_rerun=True,
            num_cores=1,
            verify=True,
            max_runtime=float(request.timeout_seconds),
        )
        if reference_line_evidence is not None:
            reference_line_evidence["recovery"] = result.execution_details.get(
                "reference_line_connectivity"
            )
        preprocess_ok = _complete_preprocessing_evidence(
            preprocessing_evidence, required_preprocess_outputs, run_started_ns
        )
        if hdf_path.is_file() and hdf_path.stat().st_size > 0:
            messages = HdfResultsPlan.get_compute_messages_hdf_only(hdf_path) or ""
            diagnostics = _native_geometry_adjustment_diagnostics(
                messages, ResultsParser.parse_compute_messages(messages)
            )
            result_hdf_digest = sha256_file(hdf_path)
            fresh_result_evidence = {
                "passed": True,
                "prior_hdf": prior_hdf,
                "verified_absent_before_compute": True,
                "created_after_run_start": hdf_path.stat().st_mtime_ns
                >= run_started_ns,
                "size_bytes": hdf_path.stat().st_size,
                "mtime_ns": hdf_path.stat().st_mtime_ns,
                "sha256": result_hdf_digest,
            }
        else:
            diagnostics = {
                "completed": False,
                "has_errors": True,
                "has_warnings": False,
                "error_count": 1,
                "warning_count": 0,
                "first_error_line": "Missing or empty plan HDF",
            }
        solver_verified = bool(
            result
            and preprocess_ok
            and hdf_path.is_file()
            and hdf_path.stat().st_size > 0
            and fresh_result_evidence["passed"]
            and diagnostics.get("completed")
            and not diagnostics.get("has_errors")
        )
        if solver_verified:
            if flow_type == "steady":
                result_validation = validate_steady_results(
                    hdf_path,
                    flow_path,
                    absolute_tolerance=request.flow_tolerance_absolute,
                    relative_tolerance=request.flow_tolerance_relative,
                )
            else:
                result_validation = validate_unsteady_results(
                    hdf_path, flow_path, plan_path
                )
            hydraulic_validated = bool(result_validation["passed"])
        compute_success = solver_verified and hydraulic_validated
        if not solver_verified:
            error = result.failure_reason or diagnostics.get(
                "first_error_line"
            ) or "HEC-RAS compute did not pass HDF and compute-message validation"
        elif not hydraulic_validated:
            error = (
                f"{flow_type.capitalize()} results failed hydraulic validation: "
                + ", ".join(result_validation["reason_codes"])
            )
    except Exception as exc:
        logger.exception("Portable execution failed for %s", request.execution_id)
        error = f"{type(exc).__name__}: {exc}"

    # The copied snapshot matched the request before use, and the solver only
    # targets that isolated copy. Preserve v1 fields without a post-run source read.
    tree_digest_after = tree_digest_before
    source_unchanged = True

    message_path = output_root / "compute_messages.txt"
    if messages:
        message_path.write_text(messages, encoding="utf-8", newline="\n")

    stored_maps = None
    if request.stored_maps is not None:
        if compute_success:
            stored_maps = _run_stored_maps(
                request,
                runtime_root,
                runtime_project,
                output_root,
                hdf_path,
                result_hdf_digest,
            )
        else:
            stored_maps = _stored_maps_section(
                request,
                "skipped",
                "STORED_MAPS_SKIPPED_HYDRAULICS_NOT_VALIDATED",
            )
        if compute_success and stored_maps["status"] != "passed" and error is None:
            error = (
                f"Stored maps failed ({stored_maps['reason_code']}): "
                f"{stored_maps['error']}"
            )

    success = bool(
        compute_success
        and source_unchanged
        and (stored_maps is None or stored_maps["status"] == "passed")
    )
    diagnostics = dict(diagnostics)
    diagnostics["source_validation"] = {
        "passed": True,
        "method": "single-pass-runtime-copy-and-hash",
        "post_compute_rehash": False,
        "execution_target": "isolated-runtime-copy",
    }
    diagnostics["preprocessing"] = preprocessing_evidence
    diagnostics["fresh_result"] = fresh_result_evidence
    diagnostics["plan"] = plan_evidence
    if reference_line_evidence is not None:
        diagnostics["reference_lines"] = reference_line_evidence
    diagnostics["ras_commander_version"] = _ras_commander_version()
    runtime_identity = os.environ.get(
        "RAS_COMMANDER_RUNTIME_CONTAINER_IDENTITY", request.container_identity
    )
    receipt = RasExecutionReceipt(
        execution_id=request.execution_id,
        request_sha256=request.digest,
        container_identity=request.container_identity,
        runtime_container_identity=runtime_identity,
        success=success,
        status="succeeded" if success else "failed",
        started_at=started_at,
        finished_at=utc_now(),
        source_tree_sha256_before=tree_digest_before,
        source_tree_sha256_after=tree_digest_after,
        source_unchanged=source_unchanged,
        solver_verified=solver_verified,
        hydraulic_validated=hydraulic_validated,
        result_validation=result_validation,
        runtime_project_path=_relative(runtime_root, output_root),
        result_hdf_path=(
            _relative(hdf_path, output_root)
            if hdf_path is not None and hdf_path.is_file()
            else None
        ),
        result_hdf_sha256=result_hdf_digest,
        compute_messages_sha256=None,
        compute_messages_length=len(messages),
        compute_diagnostics=diagnostics,
        error=error,
        stored_maps=stored_maps,
    )
    receipt.write(receipt_path)
    return receipt


def _stored_maps_section(
    request: RasExecutionRequest,
    status: str,
    reason_code: str,
    *,
    elapsed_seconds: float | None = None,
    products: list[dict[str, Any]] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Return one receipt ``stored_maps`` section."""
    return {
        "requested": request.stored_maps.to_dict(),
        "status": status,
        "reason_code": reason_code,
        "elapsed_seconds": elapsed_seconds,
        "output_directory": STORED_MAPS_OUTPUT_DIRECTORY,
        "products": products or [],
        "error": error,
    }


def _stored_map_products(frame: Any, output_root: Path) -> list[dict[str, Any]]:
    """Convert the steady stored-map frame to receipt product rows."""
    required = {"profile_index", "profile_name", "map_type", "primary_path", "file_count"}
    missing = required - set(getattr(frame, "columns", ()))
    if missing:
        raise _StoredMapsError(
            "STORED_MAPS_OUTPUT_INVALID",
            "Stored-map frame is missing columns: " + ", ".join(sorted(missing)),
        )
    maps_root = (output_root / STORED_MAPS_OUTPUT_DIRECTORY).resolve()
    products = []
    for row in frame.itertuples(index=False):
        if getattr(row, "status", "generated") != "generated":
            raise _StoredMapsError(
                "STORED_MAPS_PRODUCT_MISSING",
                f"StoreAllMaps did not produce {row.map_type} ({row.profile_name})",
            )
        primary_text = row.primary_path
        if not isinstance(primary_text, (str, Path)) or not str(primary_text).strip():
            raise _StoredMapsError(
                "STORED_MAPS_PRODUCT_MISSING",
                f"No primary file for {row.map_type} ({row.profile_name})",
            )
        primary = Path(primary_text)
        if not primary.is_absolute():
            primary = maps_root / primary
        primary = primary.resolve()
        try:
            primary.relative_to(maps_root)
        except ValueError as exc:
            raise _StoredMapsError(
                "STORED_MAPS_OUTPUT_OUTSIDE_RESULTS",
                f"Stored-map product is outside {STORED_MAPS_OUTPUT_DIRECTORY}/: {primary}",
            ) from exc
        if not primary.is_file():
            raise _StoredMapsError(
                "STORED_MAPS_PRODUCT_MISSING",
                f"Stored-map primary file is missing: {primary.name}",
            )
        products.append(
            {
                "profile_index": int(row.profile_index),
                "profile_name": str(row.profile_name),
                "map_type": str(row.map_type),
                "primary_path": _relative(primary, output_root),
                "file_count": int(row.file_count),
            }
        )
    if not products:
        raise _StoredMapsError(
            "STORED_MAPS_NO_PRODUCTS", "StoreAllMaps returned no products"
        )
    return products


class _StoredMapsError(RuntimeError):
    """Stored-map failure with a stable receipt reason code."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _run_stored_maps(
    request: RasExecutionRequest,
    runtime_root: Path,
    runtime_project: Path,
    output_root: Path,
    hdf_path: Path,
    result_hdf_digest: str,
) -> dict[str, Any]:
    """Generate requested steady-profile maps on the validated runtime copy.

    Never raises: every failure is returned as a ``failed`` section so the
    hydraulic receipt fields are preserved.
    """
    from ..RasProcess import RasProcess, StoredMapProductsIncompleteError

    block = request.stored_maps
    partial_products: list[dict[str, Any]] = []
    started = time.monotonic()
    try:
        ras_object = RasPrj()
        ras_object.initialize(
            runtime_root,
            request.ras_executable,
            prj_file=runtime_project,
            load_results_summary=False,
        )
        frame = RasProcess.store_maps_at_steady_profiles(
            request.plan_number,
            profiles=None if block.profiles is None else list(block.profiles),
            output_path=output_root / STORED_MAPS_OUTPUT_DIRECTORY,
            map_types=list(block.map_types),
            ras_object=ras_object,
            timeout=block.timeout_seconds,
            terrain_name=block.terrain_name,
            inundation_boundary=block.inundation_boundary,
        )
        products = _stored_map_products(frame, output_root)
        # The receipt's result HDF digest is the hydraulically validated
        # bytes. Mapping must not have rewritten them.
        if sha256_file(hdf_path) != result_hdf_digest:
            raise _StoredMapsError(
                "STORED_MAPS_RESULT_HDF_CHANGED",
                "Stored-map generation changed the validated result HDF",
            )
        section = _stored_maps_section(
            request,
            "passed",
            "STORED_MAPS_COMPLETED",
            elapsed_seconds=time.monotonic() - started,
            products=products,
        )
        # Apply the receipt contract here so an unexpected product row becomes
        # a failed maps section instead of losing the hydraulic receipt.
        try:
            _validate_stored_maps_receipt(section)
        except ValueError as exc:
            raise _StoredMapsError("STORED_MAPS_OUTPUT_INVALID", str(exc)) from exc
    except _StoredMapsError as exc:
        reason, message = exc.reason_code, str(exc)
    except StoredMapProductsIncompleteError as exc:
        # RasProcess preserves generated products; record them as evidence.
        reason, message = "STORED_MAPS_PRODUCT_MISSING", f"{type(exc).__name__}: {exc}"
        try:
            generated = exc.frame[exc.frame["status"] == "generated"]
            if not generated.empty:
                partial_products = _stored_map_products(generated, output_root)
        except Exception:
            logger.warning("Could not record partial stored-map products", exc_info=True)
            partial_products = []
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        reason, message = "STORED_MAPS_TIMEOUT", f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        logger.exception("Stored-map generation failed for %s", request.execution_id)
        reason, message = "STORED_MAPS_FAILED", f"{type(exc).__name__}: {exc}"
    else:
        return section
    return _stored_maps_section(
        request,
        "failed",
        reason,
        elapsed_seconds=time.monotonic() - started,
        products=partial_products,
        error=message,
    )


def _validate_initial_output(
    output_root: Path, request: RasExecutionRequest
) -> None:
    """Reject preexisting output except the active, isolated Wine task root."""
    if not output_root.exists():
        return
    entries = list(output_root.iterdir())
    if not entries:
        return
    if os.environ.get("RAS_COMMANDER_WINE_DELEGATED") != "1" or len(entries) != 1:
        raise ValueError(
            f"Output directory must be absent or empty for an immutable run: {output_root}"
        )
    prefix_value = os.environ.get("RAS_COMMANDER_WINE_PREFIX_WINDOWS", "")
    prefix = Path(prefix_value)
    output_resolved = output_root.resolve()
    expected_name_start = f".ras-wine-runtime-{request.execution_id}-"
    try:
        prefix_resolved = prefix.resolve(strict=True)
        task_root = prefix_resolved.parent
        entry_resolved = entries[0].resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Active Wine runtime path cannot be resolved") from exc
    valid = (
        prefix_value
        and prefix.is_absolute()
        and not prefix.is_symlink()
        and prefix_resolved.is_dir()
        and prefix_resolved.name == "prefix"
        and task_root.parent == output_resolved
        and re.fullmatch(
            rf"{re.escape(expected_name_start)}[A-Za-z0-9_-]{{6,}}",
            task_root.name,
        )
        is not None
        and entries[0].is_dir()
        and not entries[0].is_symlink()
        and entry_resolved == task_root
    )
    if not valid:
        raise ValueError(
            f"Output directory must be absent or empty for an immutable run: {output_root}"
        )
