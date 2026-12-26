"""Opt-in adapter for the fast-unsteady CLI and native pre-solve bundles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from .ComputeResults import ComputeResult
from .Decorators import log_call
from .ExecutionArtifacts import (
    get_plan_result_artifact_paths,
    remove_plan_execution_artifacts,
)
from .LoggingConfig import get_logger
from .RasDialogWatchdog import _DialogWatchdogRequiredError
from .RasPlan import RasPlan
from .RasPreprocess import RasPreprocess
from .RasPrj import RasPrj, _copied_prj_init_kwargs, _inherit_ras_version
from .RasUtils import RasUtils
from ._destination_lease import PROMOTION_LOCK_SUFFIX as _PROMOTION_LOCK_SUFFIX, DestinationLease
from ._ras_text import _replace_ras_bytes

logger = get_logger(__name__)

_UNSTEADY = "Results/Unsteady"
_BASE_SERIES = f"{_UNSTEADY}/Output/Output Blocks/Base Output/Unsteady Time Series"
_TIME_AXES = ("Time", "Time Date Stamp")
_PRODUCER = "Fast Unsteady Producer"
_LIBM = "FAST_UNSTEADY_INTEL_LIBM"


#: Record schema the engine writes beside ``--out`` and embeds in its reports.
OMITTED_OUTPUTS_SCHEMA = "fast-unsteady-omitted-outputs/v1"
#: Suffix the engine appends to the results HDF name for the record file.
OMITTED_OUTPUTS_SUFFIX = ".omitted_outputs.json"
#: Omission families that record schema v1 defines. ``dss_calibrated_roughness``
#: (calibrated-roughness DSS records) is listed only when the engine runs with
#: ``--dss-by-host``, and keeps exit code 4. ``reference_output`` (reference line
#: and reference point series) is listed for 2D plans with reference items:
#: the engine writes their geometry but no reference series. ``connection_output``
#: (SA/2D connection result series) is listed when a plan requests connection
#: output the engine does not write.
OMISSION_FAMILIES = (
    "restart_write",
    "dss_output",
    "dss_calibrated_roughness",
    "reference_output",
    "connection_output",
    "write_detailed",
    "computation_level_output",
    "hdf_additional_output",
)
#: Exit codes of a run that wrote results: 0, and 4 with listed omissions.
_WRITTEN_EXIT_CODES = (0, 4)
_OMISSIONS_EXIT_CODE = 4


class _CliError(RuntimeError):
    def __init__(self, detail, state, payload=None):
        super().__init__(detail)
        self.state = state
        self.payload = payload


class _CliPayload(dict):
    """A CLI JSON report that also carries the process exit code."""

    exit_code = 0


def _resolve_cli(executable):
    path = shutil.which(str(executable) if executable is not None else "fast-unsteady")
    if path is None:
        raise FileNotFoundError(
            f"fast-unsteady executable not found: {executable or 'fast-unsteady on PATH'}"
        )
    return Path(path).resolve()


def _environment(intel_libm):
    env = os.environ.copy()
    env.pop("FAST_UNSTEADY_PROFILE_REPEAT", None)
    configured = intel_libm if intel_libm is not None else env.get(_LIBM)
    libm = Path(configured).resolve() if configured else None
    if libm is not None:
        if not libm.is_file():
            raise FileNotFoundError(f"{_LIBM} DLL not found: {libm}")
        env[_LIBM] = str(libm)
    return env, libm


def _cli_json(argv, env, timeout, schema, ok_codes=(0,)):
    """Run one CLI command and return its JSON report.

    ``ok_codes`` lists the exit codes that still produce a report: 4 means
    the plan was admitted with omitted outputs, which the caller must read.
    """
    # Safe: an argv list with no shell; argv[0] is the engine executable
    # _resolve_cli resolved to an absolute, existing path, and the other
    # arguments are fixed subcommands, flags and resolved file paths.
    response = subprocess.run(
        [str(arg) for arg in argv],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    try:
        payload = json.loads(response.stdout)
        if not isinstance(payload, dict):
            payload = None
    except ValueError:
        payload = None
    if payload and payload.get("verdict") == "refused":
        raise _CliError("The Rust engine refused the plan", "refused", payload)
    if response.returncode not in ok_codes:
        detail = response.stderr.strip() or response.stdout.strip()
        raise _CliError(
            f"{argv[1]} exited {response.returncode}: {detail}",
            "failed",
            payload,
        )
    if payload is None or payload.get("schema") != schema:
        raise _CliError(
            f"Unexpected fast-unsteady {argv[1]} response", "failed", payload
        )
    report = _CliPayload(payload)
    report.exit_code = response.returncode
    return report


def _exit_code(report):
    """The process exit code of a report, falling back to its own field."""
    if isinstance(report, _CliPayload):
        return report.exit_code
    code = report.get("exit_code")
    return code if isinstance(code, int) else 0


def _normalize_accepted(accept_omitted_outputs):
    """Return the accepted omission tokens as a sorted tuple of text."""
    if accept_omitted_outputs is None:
        return ()
    if isinstance(accept_omitted_outputs, (str, bytes)):
        raise TypeError(
            "accept_omitted_outputs must be a collection of family or "
            "family/output names, not one string"
        )
    tokens = tuple(accept_omitted_outputs)
    if not all(isinstance(token, str) and token.strip() for token in tokens):
        raise TypeError("accept_omitted_outputs entries must be non-empty text")
    return tuple(sorted({token.strip() for token in tokens}))


def _read_omitted_outputs(report, result_hdf=None):
    """Return the omitted-outputs record of a run, or ``None``.

    The record file the engine writes beside the results HDF takes
    precedence; otherwise the copy embedded in the report is used.
    """
    if result_hdf is not None:
        path = Path(f"{result_hdf}{OMITTED_OUTPUTS_SUFFIX}")
        if path.is_file():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise _CliError(
                    f"Unreadable omitted-outputs record {path.name}: {exc}", "failed"
                ) from exc
            if not isinstance(record, dict):
                raise _CliError(
                    f"Unreadable omitted-outputs record {path.name}", "failed"
                )
            return record
    if "omitted_outputs" not in report:
        return None
    embedded = report["omitted_outputs"]
    if not isinstance(embedded, dict):
        raise _CliError("Malformed embedded omitted-outputs record", "failed")
    return embedded


def _omission_label(item):
    family = str(item.get("family", "?"))
    output = item.get("output")
    return f"{family}/{output}" if output else family


def _is_accepted(item, accepted):
    family = str(item.get("family", ""))
    return family in accepted or _omission_label(item) in accepted


def _assess_omitted_outputs(record, exit_code, accepted):
    """Check a run's omitted outputs against what the caller accepted.

    Exit 4 means the engine admitted and solved the plan but did not produce
    the outputs its record lists. The library writes none of them, so each
    listed output, and each family the engine could not check, must be
    accepted by the caller. Anything else, an unknown family included, is
    a failure. Returns a JSON-safe summary for ``execution_details``.
    """
    if record is None:
        if exit_code == _OMISSIONS_EXIT_CODE:
            raise _CliError(
                "fast-unsteady exited 4 (omitted outputs) without an "
                "omitted-outputs record",
                "failed",
            )
        return {"exit_code": exit_code, "entries": [], "unchecked": [], "accepted": []}
    if record.get("schema") != OMITTED_OUTPUTS_SCHEMA:
        raise _CliError(
            "Unsupported omitted-outputs record schema "
            f"{record.get('schema')!r}; expected {OMITTED_OUTPUTS_SCHEMA}",
            "failed",
            record,
        )
    entries = record.get("entries", [])
    unchecked = record.get("unchecked", [])
    if not isinstance(entries, list) or not isinstance(unchecked, list) or not all(
        isinstance(item, dict) for item in (*entries, *unchecked)
    ):
        raise _CliError("Malformed omitted-outputs record", "failed", record)
    if exit_code == _OMISSIONS_EXIT_CODE and not entries:
        raise _CliError(
            "fast-unsteady exited 4 (omitted outputs) but its record lists "
            "no omitted output",
            "failed",
            record,
        )
    for entry in entries:
        requests = entry.get("requests", [])
        if not isinstance(requests, list) or not all(isinstance(item, dict) for item in requests):
            raise _CliError("Malformed requests in omitted-outputs record", "failed", record)
        first = requests[0] if requests else {}
        logger.info(
            "fast-unsteady omitted output %s (%s = %s): %s",
            _omission_label(entry),
            first.get("plan_key", "?"),
            first.get("value", "?"),
            entry.get("reason", "no reason given"),
        )
    for item in unchecked:
        logger.warning(
            "fast-unsteady could not check output family %s: %s",
            _omission_label(item),
            item.get("reason", "no reason given"),
        )

    problems = []
    for items, reason in ((entries, "not produced"), (unchecked, "not checked by the engine")):
        for item in items:
            label = _omission_label(item)
            if item.get("family") not in OMISSION_FAMILIES:
                problems.append(f"{label} (unknown omission kind)")
            elif not _is_accepted(item, accepted):
                problems.append(f"{label} ({reason})")
    if problems:
        raise _CliError(
            "fast-unsteady did not produce outputs the plan requests and "
            "ras-commander cannot produce them: "
            + "; ".join(problems)
            + ". Pass rust_accept_omitted_outputs with these family names to "
            "accept the results HDF without them.",
            "failed",
            record,
        )
    return {
        "exit_code": exit_code,
        "entries": [
            {
                "family": entry.get("family"),
                "output": entry.get("output"),
                "reason": entry.get("reason"),
                "requests": entry.get("requests") or [],
            }
            for entry in entries
        ],
        "unchecked": [
            {"family": item.get("family"), "reason": item.get("reason")}
            for item in unchecked
        ],
        "accepted": sorted(
            {_omission_label(item) for item in (*entries, *unchecked)}
        ),
        "parity_scope": record.get("parity_scope"),
    }


def _source_plan(plan_number, project):
    entries = project.get_plan_entries()
    number = RasUtils.normalize_ras_number(plan_number)
    rows = entries.loc[entries["plan_number"] == number]
    if len(rows) != 1:
        raise ValueError(f"Could not resolve one plan {number} in {project.prj_file}")
    row = rows.iloc[0]
    if (
        isinstance(plan_number, (str, Path))
        and Path(plan_number).is_file()
        and Path(plan_number).resolve() != Path(row["full_path"]).resolve()
    ):
        raise ValueError("The requested plan file belongs to a different project")
    return number, row["flow_file_prefix"]


def _ignore_for_copy(directory, names):
    """Skip reserved names and other runs' promotion locks when copying."""
    ignored = set(RasUtils.ignore_windows_reserved(directory, names))
    ignored.update(name for name in names if name.endswith(_PROMOTION_LOCK_SUFFIX))
    return ignored


def _source_input_paths(source, number):
    """Return the source files a run of this plan reads."""
    entries = source.get_plan_entries()
    row = entries.loc[entries["plan_number"] == number].iloc[0]
    paths = [Path(source.prj_file), Path(row["full_path"])]
    for column in ("Geom Path", "Flow Path"):
        value = row.get(column)
        if isinstance(value, str) and value:
            paths.append(Path(value))
            if column == "Geom Path":
                paths.append(Path(f"{value}.hdf"))
    return paths


def _snapshot_inputs(paths):
    """Fingerprint every input, the geometry HDF included, by SHA-256.

    A replacement that keeps the size and modification time still changes
    the content hash.
    """
    from .RasCmdr import RasCmdr

    return {
        str(path): RasCmdr._artifact_sha256(path) if path.is_file() else None
        for path in paths
    }


def _changed_inputs(paths, snapshot, staged_root=None):
    """Names of inputs whose fingerprint differs from ``snapshot``.

    With ``staged_root``, compare each input's copy there instead. Project,
    plan, geometry and flow files all sit in the project folder itself.
    """
    changed = []
    for path in paths:
        candidate = path if staged_root is None else Path(staged_root) / path.name
        if _snapshot_inputs([candidate])[str(candidate)] != snapshot[str(path)]:
            changed.append(path.name)
    return sorted(changed)


def _same_file(first, second):
    """Whether two paths name one filesystem object, whatever their spelling.

    A mapped drive and its UNC path, or two mapped letters for one share,
    spell one directory differently; ``os.path.samefile`` compares the
    volume and file identity instead of the text.
    """
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return False


def _contains(ancestor, path):
    """Whether ``path`` is ``ancestor`` or lies below it, by identity.

    Both the given and the canonical spellings are walked: ``resolve()``
    turns a mapped drive into its UNC path and follows links, so an alias
    that hides containment in one spelling shows it in the other.
    """
    try:
        canonical = path.resolve()
    except (OSError, RuntimeError):
        canonical = path
    candidates = {path, *path.parents, canonical, *canonical.parents}
    return any(_same_file(ancestor, candidate) for candidate in candidates)


def _copy_project(source, destination):
    shutil.copytree(
        source.project_folder,
        destination,
        dirs_exist_ok=True,
        ignore=_ignore_for_copy,
    )
    project = RasPrj()
    project.initialize(
        destination,
        source.ras_exe_path,
        load_results_summary=False,
        **_copied_prj_init_kwargs(destination, source.prj_file),
    )
    _inherit_ras_version(project, source)
    return project


def _published_by_rust(path):
    import h5py

    if not path.is_file():
        return False
    try:
        with h5py.File(path, "r") as hdf:
            group = hdf.get(_UNSTEADY)
            return group is not None and _PRODUCER in group.attrs
    except OSError:
        return False


def _verify_output(path):
    import h5py

    with h5py.File(path, "r") as hdf:
        group = hdf[_UNSTEADY]
        if (
            _PRODUCER not in group.attrs
            or group.attrs.get("Fast Unsteady Placeholder") in ("TRUE", b"TRUE")
            or not len(group)
        ):
            raise ValueError("Expected computed fast-unsteady Results/Unsteady output")
        # A producer-marked group is not enough: the base time series must
        # hold at least one populated result dataset besides the time axes.
        series = hdf.get(_BASE_SERIES)
        populated = []
        if isinstance(series, h5py.Group):

            def visit(name, item):
                if (
                    isinstance(item, h5py.Dataset)
                    and item.size
                    and name.rsplit("/", 1)[-1] not in _TIME_AXES
                ):
                    populated.append(name)

            series.visititems(visit)
        if not populated:
            raise ValueError(
                "Expected populated fast-unsteady results in " + _BASE_SERIES
            )


class RasFastUnsteady:
    """Check and run the experimental Rust engine on a native unsteady bundle."""

    @staticmethod
    @log_call
    def check_bundle(
        plan_hdf: str | Path,
        *,
        executable: str | Path | None = None,
        execution_sidecar: str | Path | None = None,
        timeout: float = 60,
    ) -> dict:
        """Return the CLI capabilities report for a preprocessed plan HDF.

        The boundary and execution sidecars must be beside the HDF. A valid
        refusal is returned with a "refused" verdict and feature diagnostics.
        Invalid bundles or CLI errors raise an exception.

        A supported plan that requests outputs the engine does not produce
        exits 4; its report is returned like exit 0, with those outputs listed
        under ``omitted_outputs`` (schema ``fast-unsteady-omitted-outputs/v1``).
        """
        argv = [_resolve_cli(executable), "capabilities", Path(plan_hdf).resolve()]
        if execution_sidecar is not None:
            argv.extend(
                ("--x", Path(execution_sidecar).suffix.lstrip(".") or execution_sidecar)
            )
        try:
            return _cli_json(
                argv,
                os.environ,
                timeout,
                "fast-unsteady-capabilities/v1",
                ok_codes=_WRITTEN_EXIT_CODES,
            )
        except _CliError as exc:
            if (
                exc.state == "refused"
                and exc.payload.get("schema") == "fast-unsteady-capabilities/v1"
            ):
                return exc.payload
            raise

    @staticmethod
    def _compute(
        plan_number,
        source,
        dest_folder,
        *,
        executable,
        intel_libm,
        num_cores,
        overwrite_dest,
        verify,
        max_runtime,
        dialog_watchdog,
        require_dialog_watchdog=False,
        accept_omitted_outputs=None,
    ):
        from .RasCmdr import RasCmdr

        start = perf_counter()
        details = {"engine_kind": "fast-unsteady", "status": "failed"}
        stage = "configuration"
        # A separate destination is leased, whatever the project names, from
        # before it is cleared until this method returns.
        destination_lease = DestinationLease("RasCmdr.compute_plan(engine='rust')")
        # Destination promotion lock. A separate destination is owned from
        # before it is cleared until publication; in place, only publication.
        lease = None
        try:
            accepted = _normalize_accepted(accept_omitted_outputs)
            number, flow_prefix = _source_plan(plan_number, source)
            if flow_prefix != "u":
                raise _CliError(
                    "fast-unsteady requires an unsteady flow plan", "refused"
                )
            if num_cores is not None and (
                isinstance(num_cores, bool)
                or not isinstance(num_cores, int)
                or num_cores < 0
            ):
                # Checked before the destination is cleared: RasPlan.set_num_cores
                # would reject it only after the old contents were gone.
                raise ValueError("num_cores must be a nonnegative integer")
            cli = _resolve_cli(executable)
            env, libm = _environment(intel_libm)
            details.update(
                selected_executable_path=str(cli),
                selected_executable_sha256=RasCmdr._artifact_sha256(cli),
                intel_libm=str(libm) if libm else None,
            )

            stage = "staging"
            # safe_resolve keeps mapped drive letters: HEC-RAS cannot
            # preprocess a project addressed by a UNC path.
            original = RasUtils.safe_resolve(Path(source.project_folder))
            destination = (
                original
                if dest_folder is None
                else RasUtils.safe_resolve(original.parent / dest_folder)
                if isinstance(dest_folder, str)
                else RasUtils.safe_resolve(Path(dest_folder))
            )
            # Compare identities, not spellings: a destination that is the
            # source under another spelling is an in-place run, and keeps
            # the source's spelling for native preprocessing.
            in_place = _same_file(original, destination)
            if in_place:
                destination = original
            input_paths = _source_input_paths(source, number) if in_place else []
            source_inputs = _snapshot_inputs(input_paths)
            if not in_place:
                if _contains(original, destination) or _contains(destination, original):
                    raise ValueError(
                        "The compute destination must be separate from the source project"
                    )
                # The promotion locks in the folder are checked below, once this
                # run holds its own.
                destination_lease.acquire(
                    destination, clearing=overwrite_dest, check_promotion_locks=False
                )
                destination.mkdir(parents=True, exist_ok=True)
                # Own the destination before clearing it, so a concurrent run
                # that holds it is never deleted.
                lease, lock_evidence = RasCmdr._acquire_destination_promotion_lock(
                    project_folder=destination,
                    project_name=source.project_name,
                )
                details["publication_lock"] = lock_evidence
                if lease is None:
                    raise RuntimeError(lock_evidence["reason"])
                lock_path = Path(lease["path"])
                # The lock path may be spelled differently from the listing
                # (UNC against a mapped drive): exclude it by identity.
                existing = [
                    child
                    for child in destination.iterdir()
                    if not _same_file(child, lock_path)
                ]
                # The lock is named for the project, but clearing affects the
                # whole folder: another run's promotion lock in it, for any
                # project, is a conflict. Of two racing runs, each sees the
                # other's lock, so neither clears.
                foreign = sorted(
                    child.name
                    for child in existing
                    if child.name.endswith(_PROMOTION_LOCK_SUFFIX)
                )
                if foreign:
                    raise RuntimeError(
                        "Compute destination is in use by another run: "
                        + ", ".join(foreign)
                    )
                if existing and not overwrite_dest:
                    raise FileExistsError(
                        f"Compute destination is not empty: {destination}"
                    )
                for child in existing:
                    if not RasUtils.remove_with_retry(
                        child, is_folder=child.is_dir(), ras_object=source
                    ):
                        raise PermissionError(
                            f"Could not clear compute destination: {destination}"
                        )

            # The native preprocessor changes plan text and may also write
            # native results. In-place preprocessing uses a disposable copy.
            with TemporaryDirectory(prefix=".fu-", dir=destination.parent) as scratch:
                stage_root = Path(scratch)
                project = _copy_project(
                    source, stage_root / "project" if in_place else destination
                )
                if in_place:
                    # The copy must hold the snapshotted inputs: an edit made
                    # and reverted around the copy would otherwise be solved
                    # and still pass the publication check.
                    changed = _changed_inputs(
                        input_paths,
                        source_inputs,
                        staged_root=stage_root / "project",
                    )
                    if changed:
                        details["changed_inputs"] = changed
                        raise RuntimeError(
                            "Source inputs changed while the project was "
                            "copied; the Rust run was refused: "
                            + ", ".join(changed)
                        )
                if num_cores is not None:
                    RasPlan.set_num_cores(
                        number, num_cores, ras_object=project, refresh_dataframes=False
                    )

                stage = "preprocessing"
                plan_text = RasPlan.get_plan_path(number, ras_object=project)
                if plan_text is None:
                    raise RuntimeError(f"Could not resolve staged plan {number}")
                plan_bytes = plan_text.read_bytes()
                remove_plan_execution_artifacts(
                    number,
                    result_format="both",
                    include_message_sidecars=True,
                    ras_object=project,
                )
                bundle = RasPreprocess.preprocess_plan(
                    number,
                    ras_object=project,
                    fix_line_endings=False,
                    require_linux_solver_ready=False,
                    dialog_watchdog=dialog_watchdog,
                    require_dialog_watchdog=require_dialog_watchdog,
                    acknowledge_bridge_reprocess=dialog_watchdog,
                )
                details.update(
                    preprocess_seconds=bundle.elapsed_seconds,
                    preprocess_signal=bundle.signal_source,
                    preprocess_full_result_copied=bundle.full_result_copied,
                )
                if not bundle:
                    raise RuntimeError(bundle.error or "Native preprocessing failed")
                if not all(
                    path is not None and Path(path).is_file()
                    for path in (
                        bundle.tmp_hdf_path,
                        bundle.b_file_path,
                        bundle.x_file_path,
                    )
                ):
                    raise RuntimeError(
                        "The native preprocessor returned an incomplete bundle"
                    )

                # The native preprocessor can finish a short simulation. Its
                # bundle is retained separately from the Rust result path.
                if bundle.full_result_copied:
                    remove_plan_execution_artifacts(
                        number,
                        result_format="both",
                        ras_object=project,
                    )
                stage = "capabilities"
                # The engine checks the plan-text output requests only when
                # the plan text sits beside the plan HDF.
                if not plan_text.is_file() or not _same_file(
                    plan_text.parent, Path(bundle.tmp_hdf_path).parent
                ):
                    raise RuntimeError(
                        "The plan text is not beside the pre-solve plan HDF: "
                        f"{plan_text.name}"
                    )
                # Native preprocessing enables Write Detailed so its
                # completion monitor can read the log. The engine needs the
                # caller's staged plan to determine the requested outputs.
                if plan_text.read_bytes() != plan_bytes:
                    _replace_ras_bytes(plan_text, plan_bytes)
                capabilities = RasFastUnsteady.check_bundle(
                    bundle.tmp_hdf_path,
                    executable=cli,
                    execution_sidecar=bundle.x_file_path,
                )
                details["capabilities"] = dict(capabilities)
                if capabilities.get("verdict") != "supported":
                    raise _CliError(
                        "The Rust engine refused the plan", "refused", capabilities
                    )
                # Refuse before solving when the plan requests an output that
                # neither the engine nor ras-commander will produce.
                _assess_omitted_outputs(
                    _read_omitted_outputs(capabilities),
                    _exit_code(capabilities),
                    accepted,
                )

                result_hdf = get_plan_result_artifact_paths(
                    number, ras_object=project
                ).hdf
                candidate = stage_root / result_hdf.name
                stage = "solve"
                solve_start = perf_counter()
                try:
                    run = _cli_json(
                        [
                            cli,
                            "solve",
                            bundle.tmp_hdf_path,
                            "--x",
                            Path(bundle.x_file_path).suffix.lstrip("."),
                            "--out",
                            candidate,
                        ],
                        env,
                        max_runtime,
                        "fast-unsteady-solve/v1",
                        ok_codes=_WRITTEN_EXIT_CODES,
                    )
                finally:
                    details["solve_seconds"] = perf_counter() - solve_start
                details["solver_report"] = dict(run)
                if run.get("verdict") != "written" or run.get("solution") != "computed":
                    raise RuntimeError("fast-unsteady did not report a computed result")
                if libm is not None and run.get("engine_report", {}).get("powf") != {
                    "IntelDll": str(libm)
                }:
                    raise RuntimeError(
                        f"fast-unsteady did not load the requested Intel libm DLL: {libm}"
                    )

                # The solve's record is authoritative: exit 0 with listed
                # entries (host-handled outputs) is read the same way.
                stage = "omitted_outputs"
                details["omitted_outputs"] = _assess_omitted_outputs(
                    _read_omitted_outputs(run, candidate),
                    _exit_code(run),
                    accepted,
                )

                stage = "publication"
                _verify_output(candidate)
                target = destination / result_hdf.name
                if lease is None:
                    lease, lock_evidence = RasCmdr._acquire_destination_promotion_lock(
                        project_folder=destination,
                        project_name=project.project_name,
                    )
                    details["publication_lock"] = lock_evidence
                    if lease is None:
                        raise RuntimeError(lock_evidence["reason"])
                try:
                    if in_place:
                        inventory = RasCmdr.inspect_plan_processes(
                            number, ras_object=source
                        )
                        details["publication_process_gate"] = inventory.to_dict()
                        if not inventory.complete or inventory.matched:
                            raise RuntimeError(
                                "Could not confirm the active project's plan is idle"
                            )
                        changed = _changed_inputs(input_paths, source_inputs)
                        if changed:
                            details["changed_inputs"] = changed
                            raise RuntimeError(
                                "Source inputs changed during the Rust run; the "
                                "result was not published: " + ", ".join(changed)
                            )
                    published, evidence = RasCmdr._publish_plan_artifacts_transaction(
                        number,
                        source_primary=candidate,
                        source_sidecars=[],
                        geometry_source=None,
                        output_format="hdf",
                        ras_object=project,
                        destination_folder=destination,
                        project_name=project.project_name,
                    )
                    details["publication"] = evidence
                    if not published:
                        raise RuntimeError(evidence["failure_detail"])
                finally:
                    details["publication_lock_released"] = (
                        RasCmdr._release_destination_promotion_lock(lease)
                    )
                    lease = None

            details.update(
                status="completed",
                result_hdf=str(target),
                wall_seconds=perf_counter() - start,
            )
            result_row = None
            if in_place:
                try:
                    # Rebuild plan_df first, as native compute_plan does, so
                    # DataFrame lookups see the published result path.
                    source.plan_df = source.get_plan_entries()
                    source.update_results_df(plan_numbers=[number])
                    rows = source.results_df.loc[
                        source.results_df["plan_number"] == number
                    ]
                    if not rows.empty:
                        result_row = rows.iloc[0].copy()
                except (AttributeError, KeyError, OSError, ValueError) as exc:
                    logger.warning(
                        "Could not refresh results for plan %s: %s", number, exc
                    )
            return ComputeResult(True, result_row, True if verify else None, details)
        except _DialogWatchdogRequiredError:
            raise
        except (
            KeyError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.TimeoutExpired,
        ) as exc:
            if lease is not None:
                details["publication_lock_released"] = (
                    RasCmdr._release_destination_promotion_lock(lease)
                )
                lease = None
            details.update(
                status=exc.state if isinstance(exc, _CliError) else "failed",
                failure_stage=stage,
                failure_detail=str(exc),
                wall_seconds=perf_counter() - start,
            )
            if isinstance(exc, _CliError) and exc.payload is not None:
                details["cli_diagnostic"] = exc.payload
            logger.error("fast-unsteady %s: %s", stage, exc)
            return ComputeResult(
                False,
                completion_verified=False if verify else None,
                execution_details=details,
            )
        finally:
            try:
                if lease is not None:
                    details["publication_lock_released"] = (
                        RasCmdr._release_destination_promotion_lock(lease)
                    )
            finally:
                destination_lease.release()
