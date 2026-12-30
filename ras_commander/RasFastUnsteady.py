"""Opt-in adapter for the fast-unsteady CLI and native pre-solve bundles."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from .ComputeResults import ComputeResult, PreprocessResult, RustEnsembleResult
from .Decorators import log_call
from .ExecutionArtifacts import (
    get_plan_result_artifact_paths,
    remove_plan_execution_artifacts,
)
from .LoggingConfig import get_logger
from .RasDialogWatchdog import _DialogWatchdogRequiredError
from .RasPlan import RasPlan, _read_plan_text
from .RasPreprocess import RasPreprocess
from .RasPrj import RasPrj, _copied_prj_init_kwargs, _inherit_ras_version
from .RasUtils import RasUtils
from ._destination_lease import PROMOTION_LOCK_SUFFIX as _PROMOTION_LOCK_SUFFIX, DestinationLease
from ._ras_text import _replace_ras_bytes

logger = get_logger(__name__)

_UNSTEADY = "Results/Unsteady"
_BASE_SERIES = f"{_UNSTEADY}/Output/Output Blocks/Base Output/Unsteady Time Series"
_BASE_SUMMARY = f"{_UNSTEADY}/Output/Output Blocks/Base Output/Summary Output"
_TIME_AXES = ("Time", "Time Date Stamp")
_PLAN_HDF_NAME = re.compile(r"\.p(\d{2})(?:\.tmp)?\.hdf$", re.IGNORECASE)
#: Longest ``--bundles`` list passed on the command line, in characters.
#: Windows limits a whole command line to 32,767.
_MAX_BUNDLES_ARGUMENT = 24_000
_PRODUCER = "Fast Unsteady Producer"
_LIBM = "FAST_UNSTEADY_INTEL_LIBM"
_WRITE_REFERENCE_OUTPUT = "FAST_UNSTEADY_WRITE_REFERENCE_OUTPUT"
_REFERENCE_FAMILY = "reference_output"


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
#: output the engine does not write. ``encroachment_output`` (the unsteady
#: encroachment analysis results) is listed for a plan with encroachment inputs.
OMISSION_FAMILIES = (
    "restart_write",
    "dss_output",
    "dss_calibrated_roughness",
    "reference_output",
    "connection_output",
    "encroachment_output",
    "write_detailed",
    "computation_level_output",
    "hdf_additional_output",
)
#: Exit codes of a run that wrote results: 0, and 4 with listed omissions.
_WRITTEN_EXIT_CODES = (0, 4)
_OMISSIONS_EXIT_CODE = 4
#: Receipt verdicts of a solve that produced results. ``staged`` means that,
#: with ``--stage-dir``, the file was still on its way to the output folder
#: when the receipt was written. The library checks the file itself.
_SOLVED_VERDICTS = ("written", "staged")
#: Values of the engine's ``--output-profile`` and ``--linear-solver``.
OUTPUT_PROFILES = ("full", "envelope-only", "fim-slim", "fim-slim-full-geom")
LINEAR_SOLVERS = ("auto", "direct")
_CAMPAIGN_PACK_SCHEMA = "fast-unsteady-campaign-pack/v1"
#: Opens the one-line solver tag, in a plan description as in the engine's messages.
_TAG_NAME = "ras-commander-fast-unsteady"
_TAG_AT_LINE_START = re.compile(
    rf"([ \t]*)\[{_TAG_NAME} "
    r"[^|\]]+\| solver=[^|\]]+\| target=[^|\]]+\| physics=[^|\]]+\| tier=[^|\]]+\]"
)
_UNQUALIFIED_TIER = "unqualified"
_CAMPAIGN_PACK_FLAGS = ("--campaign-pack", "--envelope-pack")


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


_NO_DSS_FLAG = "--no-dss"
#: Flags the library sets itself on every engine command.
_MANAGED_FLAGS = frozenset(
    {"--x", "--out", "--placeholder", "--out-dir", "--bundles", "--manifest"}
)
_SOLVER_FLAGS = ("--solver", "--backend", "--fv-backend")
#: Refuses every feature not qualified against HEC-RAS that no key admits.
#: Builds without the flag always do that.
_QUALIFIED_ONLY_FLAG = "--qualified-only"
_FOLLOW_RAS_EXACTLY_FLAG = "--follow-ras-exactly"
#: Flags that decide whether a plan is admitted, with their number of values.
#: ``capabilities`` must see them too, or it refuses a plan ``solve`` accepts.
#: It rejects some other solve flags, so only these are passed on to it.
_ADMISSION_FLAGS = {
    **dict.fromkeys(_SOLVER_FLAGS, 1),
    # Not about admission, but it changes the omitted outputs that are reported.
    _NO_DSS_FLAG: 0,
    "--allow-unqualified-feature": 1,
    "--allow-unqualified-ruleset": 0,
    _QUALIFIED_ONLY_FLAG: 0,
    "--physics": 1,
}


def _text_tuple(value, name):
    """Validate an optional sequence of non-empty text and return a tuple."""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise TypeError(f"{name} must be a sequence of text, not one string")
    items = tuple(value)
    if not all(isinstance(item, str) and item.strip() for item in items):
        raise TypeError(f"{name} entries must be non-empty text")
    return items


def _choice(value, name, choices):
    """Validate an optional text setting that has a fixed set of values."""
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if value is not None and value not in choices:
        raise ValueError(f"{name} must be one of: " + ", ".join(choices))
    return value


def _bounded_int(value, name, low, high):
    """Validate an optional integer setting."""
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    ):
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def _path_text(value, name):
    """Return an optional path as absolute text.

    The engine stores or resolves some of these paths relative to its own
    files, so a path relative to the caller's folder would not reach them.
    ``os.path.abspath`` keeps mapped drive letters.
    """
    if value is None:
        return None
    if not isinstance(value, (str, Path)):
        raise TypeError(f"{name} must be a path")
    if not str(value).strip():
        raise ValueError(f"{name} must not be empty")
    return os.path.abspath(value)


def _flag_value(args, flag):
    """The value after ``flag`` in an argument list, or ``None``."""
    return next(
        (value for name, value in zip(args, (*args[1:], None)) if name == flag), None
    )


@dataclass(frozen=True)
class _EngineOptions:
    """Validated optional engine settings. The defaults add no argument."""

    solver: str | None = None
    threads: int | None = None
    features: tuple[str, ...] = ()
    write_reference_output: bool | None = None
    extra: tuple[str, ...] = ()
    #: ``(flag, value)`` of each remaining setting that was given.
    settings: tuple[tuple[str, str], ...] = ()
    qualified_only: bool = False
    #: False once the build is known to have no ``--qualified-only``.
    qualified_only_flag: bool = True
    follow_ras_exactly: bool = False
    #: Only solve commands on builds advertising the flag may receive it.
    follow_ras_exactly_flag: bool = False

    @classmethod
    def build(
        cls,
        solver=None,
        threads=None,
        allow_unqualified_features=None,
        write_reference_output=None,
        extra_args=None,
        *,
        no_dss=False,
        linear_solver=None,
        output_profile=None,
        slim_deflate_level=None,
        shared_geometry=None,
        mesh_cache=None,
        stage_dir=None,
        qualified_only=None,
        follow_ras_exactly=False,
    ):
        if qualified_only is not None and not isinstance(qualified_only, bool):
            raise TypeError("qualified_only must be a bool or None")
        if solver is not None:
            if not isinstance(solver, str):
                raise TypeError("solver must be text")
            solver = solver.strip()
            if not solver or solver.startswith("-"):
                raise ValueError("solver must be an engine solver name")
        if threads is not None and (
            isinstance(threads, bool) or not isinstance(threads, int) or threads < 1
        ):
            raise ValueError("threads must be a positive integer")
        if write_reference_output is not None and not isinstance(
            write_reference_output, bool
        ):
            raise TypeError("write_reference_output must be a bool or None")
        if not isinstance(follow_ras_exactly, bool):
            raise TypeError("follow_ras_exactly must be a bool")
        if not isinstance(no_dss, bool):
            raise TypeError("no_dss must be a bool")
        features = tuple(
            dict.fromkeys(
                item.strip()
                for item in _text_tuple(
                    allow_unqualified_features, "allow_unqualified_features"
                )
            )
        )
        if any(item.startswith("-") for item in features):
            raise ValueError("allow_unqualified_features takes feature keys, not flags")
        extra = _text_tuple(extra_args, "extra_args")
        if _FOLLOW_RAS_EXACTLY_FLAG in extra:
            follow_ras_exactly = True
            extra = tuple(item for item in extra if item != _FOLLOW_RAS_EXACTLY_FLAG)
        if _QUALIFIED_ONLY_FLAG in extra:
            if qualified_only is False:
                raise ValueError(
                    f"extra_args has {_QUALIFIED_ONLY_FLAG} but qualified_only is False"
                )
            # One request, given either way.
            qualified_only = True
            extra = tuple(item for item in extra if item != _QUALIFIED_ONLY_FLAG)
        _choice(linear_solver, "linear_solver", LINEAR_SOLVERS)
        _choice(output_profile, "output_profile", OUTPUT_PROFILES)
        _bounded_int(slim_deflate_level, "slim_deflate_level", 0, 9)
        shared_geometry = _path_text(shared_geometry, "shared_geometry")
        if no_dss and _NO_DSS_FLAG not in extra:
            extra = (*extra, _NO_DSS_FLAG)
        settings = tuple(
            (flag, str(value))
            for flag, value in (
                ("--linear-solver", linear_solver),
                ("--output-profile", output_profile),
                ("--slim-deflate-level", slim_deflate_level),
                ("--shared-geometry", shared_geometry),
                ("--mesh-cache", _path_text(mesh_cache, "mesh_cache")),
                ("--stage-dir", _path_text(stage_dir, "stage_dir")),
            )
            if value is not None
        )
        reserved = set(_MANAGED_FLAGS)
        reserved.update(flag for flag, _value in settings)
        if solver is not None:
            reserved.update(_SOLVER_FLAGS)
        if threads is not None:
            reserved.add("--threads")
        clash = sorted(reserved.intersection(extra))
        if clash:
            raise ValueError(
                "extra_args repeats arguments that are already set: " + ", ".join(clash)
            )
        options = cls(
            solver,
            threads,
            features,
            write_reference_output,
            extra,
            settings,
            qualified_only=bool(qualified_only),
            follow_ras_exactly=follow_ras_exactly,
        )
        # The engine ignores these two, or stops, with the other profiles.
        profile = options.output_profile
        if slim_deflate_level is not None and profile == "full":
            raise ValueError("slim_deflate_level needs a compact output_profile")
        if shared_geometry is not None:
            if profile not in ("envelope-only", "fim-slim"):
                raise ValueError(
                    "shared_geometry needs output_profile envelope-only or fim-slim"
                )
            # The engine only stores a link and does not look for the file.
            if not Path(shared_geometry).is_file():
                raise FileNotFoundError(
                    f"Shared geometry HDF not found: {shared_geometry}"
                )
        return options

    def solve_args(self):
        args = [] if self.solver is None else ["--solver", self.solver]
        if self.threads is not None:
            args += ["--threads", str(self.threads)]
        for key in self.features:
            args += ["--allow-unqualified-feature", key]
        if self.qualified_only and self.qualified_only_flag:
            args.append(_QUALIFIED_ONLY_FLAG)
        if self.follow_ras_exactly_flag:
            args.append(_FOLLOW_RAS_EXACTLY_FLAG)
        for setting in self.settings:
            args += setting
        return [*args, *self.extra]

    def for_engine(self, cli, env, known=None):
        """Select flags for this build. Version 0.6.0 does both by default.

        With unreadable help, keep a strict request so unqualified features
        cannot run unnoticed. Only send the step switch on positive evidence.
        """
        if not (self.qualified_only or self.follow_ras_exactly):
            return self
        known = _engine_help(cli, env) if known is None else known
        follow = self.follow_ras_exactly and _FOLLOW_RAS_EXACTLY_FLAG in known
        if self.follow_ras_exactly and not follow:
            logger.info(
                "fast-unsteady help does not list %s. Using the engine's default "
                "step handling (0.6.0 already follows HEC-RAS).",
                _FOLLOW_RAS_EXACTLY_FLAG,
            )
        return replace(
            self,
            qualified_only_flag=not known.strip() or _QUALIFIED_ONLY_FLAG in known,
            follow_ras_exactly_flag=follow,
        )

    def admission_args(self):
        """The part of :meth:`solve_args` that ``capabilities`` must also see."""
        args, admitted = self.solve_args(), []
        position = 0
        while position < len(args):
            values = _ADMISSION_FLAGS.get(args[position])
            if values is None:
                position += 1
                continue
            admitted += args[position : position + 1 + values]
            position += 1 + values
        return admitted

    def apply_environment(self, env):
        if self.write_reference_output is not None:
            env[_WRITE_REFERENCE_OUTPUT] = "1" if self.write_reference_output else "0"

    def pending(self, accepted, record=None):
        """Omissions to let through before the solve.

        ``capabilities`` always lists reference output. Only the solve drops
        it, once it has written the series, so a run that will write the
        series is judged on the solve's own record. Engines from 0.6 write
        them unless the switch is 0, and say so in the reason they give.
        """
        written = self.write_reference_output
        if written is None and os.environ.get(_WRITE_REFERENCE_OUTPUT, "") in ("", "1"):
            entries = record.get("entries") if isinstance(record, dict) else None
            written = any(
                isinstance(entry, dict)
                and entry.get("family") == _REFERENCE_FAMILY
                and f"{_WRITE_REFERENCE_OUTPUT} is 0" in str(entry.get("reason"))
                for entry in entries or ()
            )
        return (*accepted, _REFERENCE_FAMILY) if written else accepted

    @property
    def no_dss(self):
        """Whether the engine is told not to write the project DSS file."""
        return _NO_DSS_FLAG in self.extra

    @property
    def output_profile(self):
        """The profile the engine will write, given either way."""
        if "--envelope-only" in self.extra:
            return "envelope-only"
        return _flag_value(self.solve_args(), "--output-profile") or "full"

    @property
    def envelope_only(self):
        """Whether the results HDF holds only summary extrema."""
        return self.output_profile == "envelope-only"

    def check_arguments(self):
        """The :meth:`RasFastUnsteady.check_bundle` arguments, without defaults."""
        arguments = {
            "solver": self.solver,
            "allow_unqualified_features": self.features,
            "extra_args": self.extra,
            "qualified_only": self.qualified_only,
        }
        return {name: value for name, value in arguments.items() if value}

    def record(self):
        """The options as JSON evidence, empty when none was given."""
        record = {}
        if self.solve_args():
            record["arguments"] = self.solve_args()
        if self.write_reference_output is not None:
            record["write_reference_output"] = self.write_reference_output
        if self.qualified_only:
            record["qualified_only"] = True
        if self.follow_ras_exactly:
            record["follow_ras_exactly"] = True
        return record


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
    # One document, printed over several lines or, with --events ndjson, on one.
    documents = _json_documents(response.stdout)
    payload = next(
        (item for item in reversed(documents) if item.get("schema") == schema),
        documents[-1] if documents else None,
    )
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


@contextmanager
def _timed(timings, name):
    """Record the seconds a publication phase takes, also when it fails."""
    start = perf_counter()
    try:
        yield
    finally:
        timings[name] = perf_counter() - start


def _exit_code(report):
    """The process exit code of a report, falling back to its own field."""
    if isinstance(report, _CliPayload):
        return report.exit_code
    code = report.get("exit_code")
    return code if isinstance(code, int) else 0


def _qualification(*reports):
    """What engine reports of one run say about unqualified features.

    ``run_with_warning`` lists the features the engine ran without a key,
    each with what is known of it. ``unqualified_features_used`` lists every
    unqualified feature. Engine 0.6.0 has no ``run_with_warning``, and solve
    receipts leave out empty lists; both read as empty here.
    """
    warned, used = {}, []
    for report in reports:
        for item in (report or {}).get("run_with_warning") or ():
            if isinstance(item, dict) and item.get("key"):
                warned.setdefault(str(item["key"]), dict(item))
        used += (report or {}).get("unqualified_features_used") or ()
    return {
        "run_with_warning": list(warned.values()),
        "unqualified_features_used": list(dict.fromkeys(map(str, used))),
    }


def _log_run_with_warning(qualification, name):
    """Pass on the engine's warnings, which only its captured stderr shows."""
    for item in qualification["run_with_warning"]:
        logger.warning(
            "fast-unsteady runs %s with %s, which is not qualified against HEC-RAS: %s",
            name,
            item["key"],
            item.get("known") or "no comparison is known",
        )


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


def _solver_tag(run):
    """The one-line solver tag of a solve receipt.

    It has the fields and the ``(EXPERIMENTAL)`` rule of the line that opens the
    engine's ``Compute Messages``. What a build does not report reads
    ``unknown``, and a run without a reported tier is unqualified.
    """

    def section(name):
        value = run.get(name)
        return value if isinstance(value, dict) else {}

    def text(value):
        # One line without the characters that delimit the tag.
        return re.sub(r"[\[\]|\s]+", " ", str(value or "")).strip() or "unknown"

    report, provenance = section("engine_report"), section("provenance")
    changed = run.get("corrections") or run.get("truncated_hours") is not None
    tier = _UNQUALIFIED_TIER if changed else report.get("accuracy_tier")
    tier = tier or _UNQUALIFIED_TIER
    experimental = tier == _UNQUALIFIED_TIER or run.get("unqualified_features_used")
    version = str(run.get("producer") or "").removeprefix(_TAG_NAME)
    return (
        f"[{_TAG_NAME} {text(version)}"
        f" | solver={text(report.get('solver') or provenance.get('linear_solver'))}"
        f" | target={text(provenance.get('execution_target'))}"
        f" | physics={text(provenance.get('physics'))}"
        f" | tier={text(tier)}{' (EXPERIMENTAL)' if experimental else ''}]"
    )


def _tagged_description(description, tag):
    """``description`` with ``tag`` in place of an earlier tag, or as a new last line.

    Without a ``tag``, an earlier one is removed.
    """
    if not description.strip():
        return tag or description
    lines, placed = [], tag is None
    for line in description.split("\n"):
        match = _TAG_AT_LINE_START.match(line)
        if match:
            rest = line[match.end() :]
            if not placed:
                line, placed = f"{match[1]}{tag}{rest}", True
            elif rest.strip():
                line = rest.lstrip()
            else:
                continue
        lines.append(line)
    return "\n".join(lines if placed else [*lines, tag])


def _set_plan_tag(plan, number, project, tag):
    """Write ``tag`` to the description of the file ``plan``, or remove it if ``None``.

    Returns whether the description is as asked. A problem is only logged,
    because the results of the run already exist.
    """
    try:
        original, times = plan.read_bytes(), plan.stat()
        if tag is None and f"[{_TAG_NAME} ".encode() not in original:
            return True
        if not os.access(plan, os.W_OK):
            logger.warning(
                "%s is read-only; the solver tag in its description was not updated",
                plan.name,
            )
            return False
        markers = [
            line.strip().upper().removesuffix(b":")
            for line in original.splitlines()
            if line.strip().upper().startswith((b"BEGIN DESCRIPTION", b"END DESCRIPTION"))
        ]
        if markers not in ([], [b"BEGIN DESCRIPTION", b"END DESCRIPTION"]):
            # RasPlan would read or replace the wrong lines of such a file.
            logger.warning(
                "%s has a malformed description block; its solver tag was not updated",
                plan.name,
            )
            return False
        description = RasPlan.read_plan_description(plan, ras_object=project)
        tagged = _tagged_description(description, tag)
        if tagged == description:
            return True
        # The tag is not an input. A plan file newer than its results would make
        # RasCurrency report them as out of date. A file whose times this user
        # may not set raises here, before it is changed.
        keep_times = {"ns": (times.st_atime_ns, times.st_mtime_ns)}
        os.utime(plan, **keep_times)
        written = False
        try:
            written = RasPlan.update_plan_description(
                number, tagged, ras_object=project, keep_trailing_space=True
            )
        finally:
            if not written and plan.read_bytes() != original:
                _replace_ras_bytes(plan, original)
            os.utime(plan, **keep_times)
        if written:
            if tag is None:
                # Native attempts refreshed plan_df before final recovery checks.
                project.plan_df = project.get_plan_entries()
            return True
        logger.warning("Could not update the solver tag in the description of %s", plan.name)
    except Exception as exc:
        logger.warning(
            "Could not update the solver tag in the description of plan %s: %s", number, exc
        )
    return False


def _tag_plan_description(number, project, folder, run):
    """Write the solver tag of ``run`` to the description of the plan in ``folder``.

    Returns the tag, or ``None`` if it was not written.
    """
    try:
        plan = RasPlan.get_plan_path(number, ras_object=project)
        found = plan is not None and plan.is_file() and _same_file(plan.parent, folder)
        tag = _solver_tag(run)
    except Exception as exc:
        logger.warning("Could not write the solver tag of plan %s: %s", number, exc)
        return None
    if not found:
        logger.warning(
            "Plan %s has no plan file beside its results; the solver tag was not "
            "written to its description",
            number,
        )
        return None
    return tag if _set_plan_tag(plan, number, project, tag) else None


def _dss_file_name(b_file):
    """The project DSS file that a ``.b##`` asks for, or ``None``.

    HEC-RAS writes the name on the line after ``Write DSS File = T``.
    """
    lines = iter(_read_plan_text(b_file)[0].splitlines())
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "Write DSS File" and value.strip().upper() == "T":
            name = next(lines, "").strip()
            return name if name.lower().endswith(".dss") else None
    return None


def _copy_over(source, target):
    """Copy a file to ``target`` so that readers see the old or the new file."""
    staged = target.with_name(f".{target.name}.{uuid4().hex[:16]}.tmp")
    existing = target.is_file()
    if existing and os.name == "nt" and not os.access(target, os.W_OK):
        # Windows also blocks cleanup of a read-only replacement file.
        raise PermissionError(f"Cannot replace read-only DSS file {target}")
    # Keep the temporary copy private until the target's mode is in place.
    staged.touch(mode=0o600 if existing else 0o666, exist_ok=False)
    try:
        shutil.copyfile(source, staged)
        if existing:
            shutil.copymode(target, staged)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


@dataclass
class _ProjectDss:
    """The project DSS file of a run whose results are staged in a scratch folder.

    The engine writes the file beside ``--out``. If one is there already, it
    replaces only the plan's own records. The project's file can hold input and
    the results of other plans, so the engine must start from a copy of it.
    """

    #: Where the engine writes the file, and where it belongs.
    staged: Path
    target: Path
    #: Content of ``target`` before the solve, ``None`` if there was no file.
    before: str | None
    backup: Path | None = None
    published: bool = False

    @staticmethod
    def _sha256(path):
        from .RasCmdr import RasCmdr

        return RasCmdr._artifact_sha256(path) if path.is_file() else None

    @classmethod
    def prepare(cls, b_file, scratch, project_folder, destination):
        """Stage the DSS file the bundle asks for; ``None`` if none is staged.

        A name that leads out of the scratch folder is left alone: the engine
        then writes the file in its final place.
        """
        name = _dss_file_name(b_file)
        if name is None:
            return None
        staged = Path(os.path.normpath(Path(scratch) / name))
        # The bundle can name its own folder, which is a scratch copy of the
        # project in an in-place run and the destination otherwise.
        folder = next(
            (Path(f) for f in (project_folder, scratch) if staged.is_relative_to(f)), None
        )
        if folder is None or folder == destination:
            return None
        target = destination / staged.relative_to(folder)
        if target.is_symlink():
            target = target.resolve()
        staged.unlink(missing_ok=True)
        if target.is_file():
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, staged)
        return cls(staged, target, cls._sha256(staged))

    def publish(self):
        """Put the file the engine wrote in place; ``None`` if it wrote none."""
        if self._sha256(self.staged) in (None, self.before):
            return None
        if self._sha256(self.target) != self.before:
            raise RuntimeError(
                f"{self.target.name} changed during the Rust run; the new file would "
                "lose those changes and was not published"
            )
        try:
            if self.before is not None:
                # Reserve a unique recovery file outside the solve's scratch folder.
                # A failed restore may leave no space to save another copy.
                with self.target.open("rb") as original, NamedTemporaryFile(
                    dir=self.target.parent, prefix=f"{self.target.name}.recovery-",
                    suffix=".bak", delete=False,
                ) as backup:
                    self.backup = Path(backup.name)
                    shutil.copyfileobj(original, backup)
            _copy_over(self.staged, self.target)
        except BaseException:
            self.discard_backup()
            raise
        self.published = True
        return str(self.target)

    def discard_backup(self):
        """Remove a recovery copy only once the project no longer needs it."""
        if self.backup is not None:
            try:
                self.backup.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove DSS backup %s: %s", self.backup, exc)
            else:
                self.backup = None

    def restore(self):
        """Undo :meth:`publish` after the results HDF could not be published."""
        if not self.published:
            return
        try:
            if self.backup is None:
                self.target.unlink(missing_ok=True)
            else:
                _copy_over(self.backup, self.target)
        except OSError as exc:
            logger.error("Could not restore %s: %s", self.target, exc)
            if self.backup is not None:
                logger.error("Original DSS retained for recovery at %s", self.backup)
        else:
            self.discard_backup()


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


#: Names under which an ensemble locks its output folder and its campaign pack.
_ENSEMBLE_LOCK_NAME = "fast-unsteady-ensemble"
_PACK_LOCK_SUFFIX = ".campaign-pack"
_SHARED_LOCK_ENDINGS = (
    f".{_ENSEMBLE_LOCK_NAME}{_PROMOTION_LOCK_SUFFIX}",
    f"{_PACK_LOCK_SUFFIX}{_PROMOTION_LOCK_SUFFIX}",
)


@contextmanager
def _ensemble_outputs_claimed(output, pack):
    """Own the output folder and the pack path of one ensemble run.

    The locks are the ones single-plan runs use, so neither kind of run
    clears or writes a folder the other one holds. Ensembles write different
    packs to one folder at the same time, so they ignore each other's locks
    on other names.
    """
    from .RasCmdr import RasCmdr

    claims = [(output, _ENSEMBLE_LOCK_NAME)]
    if pack is not None:
        claims.append((Path(pack).parent, Path(pack).name + _PACK_LOCK_SUFFIX))
    leases = []
    try:
        for folder, name in claims:
            folder.mkdir(parents=True, exist_ok=True)
            lease, evidence = RasCmdr._acquire_destination_promotion_lock(
                project_folder=folder, project_name=name
            )
            if lease is None and evidence["reason_code"] == "lock_exists":
                raise FileExistsError(
                    "Another ensemble run is writing to the same output. If none is "
                    f"active, delete its lock file: {evidence['lock_path']}"
                )
            if lease is None:
                raise OSError(evidence["reason"])
            leases.append(lease)
        for folder, _name in claims:
            foreign = sorted(
                child.name
                for child in folder.iterdir()
                if child.name.endswith(_PROMOTION_LOCK_SUFFIX)
                and not child.name.endswith(_SHARED_LOCK_ENDINGS)
            )
            if foreign:
                raise FileExistsError(
                    f"Another run is using the folder {folder}: " + ", ".join(foreign)
                )
        yield
    finally:
        for lease in reversed(leases):
            if not RasCmdr._release_destination_promotion_lock(lease):
                logger.warning("Did not remove the ensemble lock %s", lease["path"])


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


def _other_plan_results(source, number, input_paths):
    """Names of the result HDFs that a run of plan ``number`` does not read.

    A result that the plan or flow text names is kept: ``Prior WS Filename``
    starts a run from the water surface of another plan.
    """
    result = re.compile(
        re.escape(source.project_name) + r"(\.p\d\d)\.hdf", re.IGNORECASE
    )
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="replace").lower()
        for path in input_paths
        if re.fullmatch(r"\.[pu]\d\d", path.suffix, re.IGNORECASE) and path.is_file()
    )
    names = set()
    for child in Path(source.project_folder).iterdir():
        match = result.fullmatch(child.name)
        if match is None:
            continue
        plan = match.group(1).lower()
        if plan != f".p{number}" and plan not in text:
            names.add(child.name)
    return names


def _copy_project(source, destination, *, skip=()):
    """Copy the project folder, without the ``skip`` files at its top level."""
    root = os.path.normcase(str(source.project_folder))

    def ignore(directory, names):
        ignored = _ignore_for_copy(directory, names)
        if os.path.normcase(str(directory)) == root:
            ignored.update(skip)
        return ignored

    shutil.copytree(
        source.project_folder,
        destination,
        dirs_exist_ok=True,
        ignore=ignore,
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


def _verify_envelope(path):
    """Check a compact ``envelope-only`` HDF: summary extrema, no time series."""
    import h5py

    with h5py.File(path, "r") as hdf:
        summary = hdf.get(_BASE_SUMMARY)
        populated = []
        if isinstance(summary, h5py.Group):
            summary.visititems(
                lambda name, item: populated.append(name)
                if isinstance(item, h5py.Dataset) and item.size
                else None
            )
        if not populated:
            raise ValueError(
                "Expected populated fast-unsteady extrema in " + _BASE_SUMMARY
            )


def _verify_campaign_pack(path):
    """Check a campaign pack and return the exit code of each storm in it."""
    import h5py

    with h5py.File(path, "r") as hdf:
        schema = hdf.attrs.get("Schema", b"")
        schema = schema.decode() if isinstance(schema, bytes) else str(schema)
        if schema != _CAMPAIGN_PACK_SCHEMA:
            raise ValueError(f"Unsupported campaign pack schema {schema!r}")
        storms = [int(storm) for storm in hdf["Campaign/Storms/Storm Index"][()]]
        codes = [int(code) for code in hdf["Campaign/Storms/Exit Code"][()]]
        areas = list(hdf["Campaign/2D Flow Areas"].values())
        if not areas or any(
            area["Maximum Water Surface"].shape[0] != len(storms)
            or not area["Maximum Water Surface"].size
            for area in areas
        ):
            raise ValueError("Expected one water surface row for each storm in the pack")
    return dict(zip(storms, codes, strict=True))


def _engine_help(cli, env):
    """The engine's help text, which names the flags of that build.

    Builds with different flags report the same version, so the version does
    not tell them apart. Returns an empty string if the help is unavailable.
    """
    try:
        # Safe: an argv list with no shell; argv[0] is the engine executable
        # _resolve_cli resolved to an existing path.
        response = subprocess.run(
            [str(cli), "--help"],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Could not read the fast-unsteady help: %s", exc)
        return ""
    return f"{response.stdout}\n{response.stderr}"


def _require_solved(run, libm):
    """Raise unless a solve receipt reports a computed result."""
    if run.get("verdict") not in _SOLVED_VERDICTS or run.get("solution") != "computed":
        raise RuntimeError("fast-unsteady did not report a computed result")
    if libm is not None and run.get("engine_report", {}).get("powf") != {
        "IntelDll": str(libm)
    }:
        raise RuntimeError(
            f"fast-unsteady did not load the requested Intel libm DLL: {libm}"
        )


def _json_documents(text):
    """Return every JSON object printed to a stream, in order."""
    decoder, documents, position = json.JSONDecoder(), [], 0
    while (position := text.find("{", position)) >= 0:
        try:
            document, position = decoder.raw_decode(text, position)
        except ValueError:
            position += 1
            continue
        documents.append(document)
    return documents


def _named_bundles(bundles):
    """Return ``{plan label: resolved plan HDF}`` in the order given."""
    if isinstance(bundles, (str, bytes, Path)):
        raise TypeError("bundles must be a mapping or a sequence of plan HDF paths")
    if isinstance(bundles, Mapping):
        named = [(str(label), Path(path)) for label, path in bundles.items()]
    else:
        named = []
        for path in map(Path, bundles):
            match = _PLAN_HDF_NAME.search(path.name)
            if match is None:
                raise ValueError(
                    f"Could not read a plan number from {path.name}; pass a "
                    "mapping of plan names to bundles"
                )
            named.append((match.group(1), path))
    if not named:
        raise ValueError("bundles must name at least one plan HDF")
    labels = [label for label, _ in named]
    if len(set(labels)) != len(labels):
        raise ValueError(
            "Plan numbers repeat across the bundles; pass a mapping with unique names"
        )
    missing = [str(path) for _, path in named if not path.is_file()]
    if missing:
        raise FileNotFoundError("Plan HDF not found: " + ", ".join(missing))
    return {label: path.resolve() for label, path in named}


def _exit_status(item):
    """The exit code of one storm, from its number or ``ExitCode(...)`` text."""
    code = item.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    match = re.search(r"(\d+)\)*$", str(item.get("exit", "")))
    return int(match.group(1)) if match else None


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
        solver: str | None = None,
        allow_unqualified_features: Sequence[str] | None = None,
        extra_args: Sequence[str] | None = None,
        qualified_only: bool | None = None,
    ) -> dict:
        """Return the CLI capabilities report for a preprocessed plan HDF.

        The boundary and execution sidecars must be beside the HDF. A valid
        refusal is returned with a "refused" verdict and feature diagnostics.
        Invalid bundles or CLI errors raise an exception.

        A supported plan that requests outputs the engine does not produce
        exits 4; its report is returned like exit 0, with those outputs listed
        under ``omitted_outputs`` (schema ``fast-unsteady-omitted-outputs/v1``).

        ``solver``, ``allow_unqualified_features`` and ``extra_args`` are the
        settings of the solve that will follow. Those that decide whether the
        plan is admitted are passed on; the others are ignored here.

        Builds after 0.6.0 also admit a plan with features that nobody has
        compared with HEC-RAS. The report lists these under
        ``run_with_warning`` (``key`` and ``known``), and every unqualified
        feature under ``unqualified_features_used``. Both lists are always
        there, and empty for a build that does not report them.
        ``qualified_only=True`` refuses such a plan (``--qualified-only``);
        0.6.0 always does.
        """
        options = _EngineOptions.build(
            solver=solver,
            allow_unqualified_features=allow_unqualified_features,
            extra_args=extra_args,
            qualified_only=qualified_only,
        )
        cli = _resolve_cli(executable)
        options = options.for_engine(cli, os.environ)
        argv = [cli, "capabilities", Path(plan_hdf).resolve()]
        if execution_sidecar is not None:
            argv.extend(
                ("--x", Path(execution_sidecar).suffix.lstrip(".") or execution_sidecar)
            )
        argv.extend(options.admission_args())
        try:
            report = _cli_json(
                argv,
                os.environ,
                timeout,
                "fast-unsteady-capabilities/v1",
                ok_codes=_WRITTEN_EXIT_CODES,
            )
            report.update(_qualification(report))
            return report
        except _CliError as exc:
            if (
                exc.state == "refused"
                and exc.payload.get("schema") == "fast-unsteady-capabilities/v1"
            ):
                return {**exc.payload, **_qualification(exc.payload)}
            raise

    @staticmethod
    @log_call
    def save_bundle(prepared: PreprocessResult, folder: str | Path) -> Path:
        """Copy one plan's pre-solve bundle to its own folder.

        HEC-RAS names the ``.x##`` file for the geometry, but the file belongs
        to one plan. Preprocessing a second plan of the same geometry in the
        same project folder replaces it, and the engine then rejects the first
        bundle. Call this after each ``RasPreprocess.preprocess_plan`` when
        several plans share a geometry.

        Args:
            prepared: Result of ``RasPreprocess.preprocess_plan``.
            folder: New or empty folder for this plan's bundle.

        Returns:
            Path: The copied plan HDF, for :meth:`solve_ensemble`.

        Raises:
            FileExistsError: ``folder`` is not empty.
            ValueError: Preprocessing failed or its bundle is incomplete.
        """
        paths = [prepared.tmp_hdf_path, prepared.b_file_path, prepared.x_file_path]
        if not prepared or any(path is None or not Path(path).is_file() for path in paths):
            raise ValueError(prepared.error or "The pre-solve bundle is incomplete")
        plan_hdf = Path(paths[0])
        # The engine reads some output requests from the plan text.
        plan_text = plan_hdf.with_name(
            re.sub(r"(?:\.tmp)?\.hdf$", "", plan_hdf.name, flags=re.IGNORECASE)
        )
        if plan_text.is_file():
            paths.append(plan_text)
        target = Path(folder)
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            raise FileExistsError(f"Bundle folder is not empty: {target}")
        for path in paths:
            shutil.copy2(path, target)
        return target / plan_hdf.name

    @staticmethod
    @log_call
    def solve_ensemble(
        bundles: Mapping[str, str | Path] | Sequence[str | Path],
        output_folder: str | Path,
        *,
        executable: str | Path | None = None,
        intel_libm: str | Path | None = None,
        execution_sidecar: str | Path | None = None,
        solver: str | None = None,
        threads: int | None = None,
        allow_unqualified_features: Sequence[str] | None = None,
        write_reference_output: bool | None = None,
        warmup_fork: bool | None = None,
        cluster_storms: bool = False,
        envelope_only: bool = False,
        accept_omitted_outputs: Iterable[str] | None = None,
        check_bundles: bool = True,
        max_runtime: float | None = None,
        extra_args: Sequence[str] | None = None,
        linear_solver: str | None = None,
        output_profile: str | None = None,
        slim_deflate_level: int | None = None,
        shared_geometry: str | Path | None = None,
        mesh_cache: str | Path | None = None,
        stage_dir: str | Path | None = None,
        campaign_pack: str | Path | None = None,
        writer_threads: int | None = None,
        qualified_only: bool | None = None,
        follow_ras_exactly: bool = False,
    ) -> RustEnsembleResult:
        """Solve several preprocessed plans on one mesh in one engine process.

        Wraps ``fast-unsteady solve-ensemble --bundles``, which is experimental
        and needs a build that has it (later than 0.3.0-exp). The plans must
        have identical ``Geometry`` groups, as the storms of a design-storm
        sweep do. Make each bundle with ``RasPreprocess.preprocess_plan`` and
        :meth:`save_bundle`. No project file or ``results_df`` is changed.

        By default the engine solves every plan at the same time. On a CPU,
        limit that with ``extra_args=["--cpu-workers", "4"]`` or
        ``["--ensemble-mode", "sequential"]``.

        Args:
            bundles: Pre-solve plan HDFs, or a mapping of plan names to them.
                Without names, each plan number is read from the file name.
                The engine takes up to 64 plans.
            output_folder: Folder for ``storm-<k>.hdf``, numbered from 0 in the
                order of ``bundles``. It must not already hold such files.
            executable: fast-unsteady CLI path. Default: found on PATH.
            intel_libm: Intel libm DLL, as in ``RasCmdr.compute_plan``.
            execution_sidecar: ``.x##`` file, when the bundles need it named.
            solver: Engine ``--solver``.
            threads: Engine ``--threads``, for each plan.
            allow_unqualified_features: ``--allow-unqualified-feature`` keys.
            write_reference_output: As ``rust_write_reference_output`` in
                ``RasCmdr.compute_plan``.
            warmup_fork: True shares one warm-up between plans whose warm-up is
                identical (``--warmup-fork``, SWE-ELM only). False turns it
                off, with ``--no-warmup-fork`` where the build has that flag.
                None keeps the engine's default. Results do not change.
            cluster_storms: Pass ``--cluster-storms``, which only some engine
                builds have. It never runs two different plans at the same
                time, so for ``--bundles`` it solves them one after another.
                False passes ``--no-cluster-storms`` to builds that cluster by
                default, so the plans still run at the same time.
            envelope_only: Write compact HDFs with summary extrema only. The
                same as ``output_profile="envelope-only"``.
            accept_omitted_outputs: Output families the plans request that the
                engine may omit, as in ``RasCmdr.compute_plan``.
            check_bundles: Check every bundle first and solve nothing if one is
                refused or would omit an output that is not accepted.
            max_runtime: Seconds allowed for the whole engine run.
            extra_args: Further engine arguments, passed on unchanged.
            linear_solver: As ``rust_linear_solver`` in
                ``RasCmdr.compute_plan``; so are the next five options.
            output_profile: ``--output-profile``.
            slim_deflate_level: ``--slim-deflate-level``.
            shared_geometry: ``--shared-geometry``.
            mesh_cache: ``--mesh-cache`` folder.
            stage_dir: ``--stage-dir`` folder. A plan succeeds only once its
                result has reached ``output_folder``.
            campaign_pack: New HDF5 file that takes the extrema of every plan
                (``--campaign-pack``) instead of one result HDF for each. The
                engine writes it only if every plan solves. The name cannot be
                ``storm-<k>.hdf``, which is kept for results. With
                ``--cpu-workers``, also set ``writer_threads``.
            writer_threads: ``--writer-threads``, 1 to 16.
            follow_ras_exactly: As ``rust_follow_ras_exactly`` in ``RasCmdr.compute_plan``.
            qualified_only: As ``rust_qualified_only`` in
                ``RasCmdr.compute_plan``.

        Returns:
            RustEnsembleResult: Truthy only when every plan succeeded. Maps
            each plan name to its success. ``execution_details_by_plan`` has
            its status, result HDF, timing, omitted outputs, solver report,
            ``run_with_warning`` and ``unqualified_features_used``,
            and ``receipt`` has the engine's summary of the whole run. A plan
            that failed does not affect the result HDFs of the others. With
            ``campaign_pack``, ``result_hdf`` is None, ``campaign_pack`` names
            the pack and the plan's row in it is its ``storm`` number.

        Raises:
            FileExistsError: ``output_folder`` already holds ensemble results,
                ``campaign_pack`` exists, or another run is writing to either.
            FileNotFoundError: The CLI, a bundle or ``shared_geometry`` does
                not exist.
            TypeError, ValueError: An argument is invalid.
        """
        from .RasCmdr import RasCmdr

        start = perf_counter()
        for name, value in (
            ("cluster_storms", cluster_storms),
            ("envelope_only", envelope_only),
            ("check_bundles", check_bundles),
        ):
            if not isinstance(value, bool):
                raise TypeError(f"{name} must be a bool")
        if warmup_fork is not None and not isinstance(warmup_fork, bool):
            raise TypeError("warmup_fork must be a bool or None")
        _bounded_int(writer_threads, "writer_threads", 1, 16)
        pack = _path_text(campaign_pack, "campaign_pack")
        if pack and re.fullmatch(r"storm-\d+\.hdf.*", Path(pack).name, re.IGNORECASE):
            # Ensembles ignore each other's locks on other names, so a pack with
            # this name could be the result file of another run.
            raise ValueError("campaign_pack cannot use a result name, storm-<k>.hdf")
        extra = list(_text_tuple(extra_args, "extra_args"))
        given = frozenset(extra)
        if given.intersection(_CAMPAIGN_PACK_FLAGS):
            raise ValueError("Set campaign_pack instead of passing it in extra_args")
        if writer_threads is not None and "--writer-threads" in given:
            raise ValueError("extra_args repeats --writer-threads")
        if pack and "--cpu-workers" in given and not (
            writer_threads or "--writer-threads" in given
        ):
            # The engine would solve every plan and then find the pack empty.
            raise ValueError("campaign_pack with --cpu-workers needs writer_threads")
        for flags, selected in (
            (["--warmup-fork"], warmup_fork),
            (["--cluster-storms"], cluster_storms),
            (
                ["--output-profile", "envelope-only"],
                (envelope_only or pack) and output_profile is None,
            ),
        ):
            if selected and flags[0] not in extra:
                extra += flags
        options = _EngineOptions.build(
            solver,
            threads,
            allow_unqualified_features,
            write_reference_output,
            extra,
            linear_solver=linear_solver,
            output_profile=output_profile,
            slim_deflate_level=slim_deflate_level,
            shared_geometry=shared_geometry,
            mesh_cache=mesh_cache,
            stage_dir=stage_dir,
            qualified_only=qualified_only,
            follow_ras_exactly=follow_ras_exactly,
        )
        if (envelope_only or pack) and not options.envelope_only:
            raise ValueError(
                "envelope_only and campaign_pack need the envelope-only profile, but "
                f"the output profile is {options.output_profile}"
            )
        accepted = _normalize_accepted(accept_omitted_outputs)
        timeout = RasCmdr._normalize_max_runtime(max_runtime)
        plans = _named_bundles(bundles)
        cli = _resolve_cli(executable)
        env, libm = _environment(intel_libm)
        options.apply_environment(env)
        output = Path(output_folder).resolve()

        def refuse_existing():
            if output.is_dir() and any(output.glob("storm-*.hdf*")):
                raise FileExistsError(f"Folder already holds ensemble results: {output}")
            if pack and os.path.lexists(pack):
                raise FileExistsError(f"Campaign pack already exists: {pack}")

        refuse_existing()

        with _ensemble_outputs_claimed(output, pack):
            # Another run may have finished between the first check and the lock.
            refuse_existing()
            details = {
                label: {
                    "engine_kind": "fast-unsteady",
                    "status": "not_run",
                    "storm": storm,
                    "bundle": str(path),
                    "result_hdf": None,
                    "selected_executable_path": str(cli),
                    "intel_libm": str(libm) if libm else None,
                    **_qualification(),
                    **({"engine_options": options.record()} if options.record() else {}),
                }
                for storm, (label, path) in enumerate(plans.items())
            }

            def fail(label, stage, exc):
                details[label].update(
                    status=exc.state if isinstance(exc, _CliError) else "failed",
                    failure_stage=stage,
                    failure_detail=str(exc),
                )
                if isinstance(exc, _CliError) and exc.payload is not None:
                    details[label]["cli_diagnostic"] = exc.payload
                logger.error("fast-unsteady ensemble plan %s, %s: %s", label, stage, exc)

            def finish(receipt=None):
                return RustEnsembleResult(
                    execution_results={
                        label: item["status"] == "completed"
                        for label, item in details.items()
                    },
                    execution_details_by_plan=details,
                    receipt=receipt or {},
                    wall_seconds=perf_counter() - start,
                )

            def check(label, path):
                report = RasFastUnsteady.check_bundle(
                    path,
                    executable=cli,
                    execution_sidecar=execution_sidecar,
                    **options.check_arguments(),
                )
                details[label].update(_qualification(details[label], report))
                if report.get("verdict") != "supported":
                    raise _CliError("The Rust engine refused the plan", "refused", report)
                record = _read_omitted_outputs(report)
                # A pack holds extrema only, so it never has the reference series.
                admitted = accepted if pack else options.pending(accepted, record)
                return _assess_omitted_outputs(record, _exit_code(report), admitted)

            omissions = {}
            if check_bundles:
                refused = False
                with ThreadPoolExecutor(max_workers=min(4, len(plans))) as pool:
                    checks = {
                        label: pool.submit(check, label, path)
                        for label, path in plans.items()
                    }
                    for label, future in checks.items():
                        try:
                            omissions[label] = future.result()
                        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                            refused = True
                            fail(label, "capabilities", exc)
                if refused:
                    for item in details.values():
                        if item["status"] == "not_run":
                            item["failure_stage"] = "capabilities"
                            item["failure_detail"] = (
                                "Nothing was solved because another bundle failed its check"
                            )
                    return finish()

            # The engine prints the receipt of each plan only as an event, if the
            # build has events. Without the flag, older builds print it anyway.
            flags = [] if pack is None else ["--campaign-pack", pack]
            if writer_threads is not None:
                flags += ["--writer-threads", str(writer_threads)]
            known = _engine_help(cli, env)
            options = options.for_engine(cli, env, known)
            if options.record():
                for item in details.values():
                    item["engine_options"] = options.record()
            for name, off in (
                ("warmup-fork", warmup_fork is False),
                ("cluster-storms", not cluster_storms),
            ):
                both = (f"--{name}", f"--no-{name}")
                if off and not given.intersection(both) and both[1] in known:
                    flags.append(both[1])
            if pack and libm is not None and "--require-intel-libm" not in given:
                # A pack has no receipts that could confirm the DLL afterwards.
                flags.append("--require-intel-libm")
            if "--events" not in given and "--events ndjson" in known:
                flags += ["--events", "ndjson"]

            paths = [str(path) for path in plans.values()]
            joined = ",".join(paths)
            with TemporaryDirectory(prefix=".fu-") as scratch:
                # The engine splits --bundles at commas and trims each path.
                if (
                    any("," in path or path != path.strip() for path in paths)
                    or len(joined) > _MAX_BUNDLES_ARGUMENT
                ):
                    manifest = Path(scratch) / "manifest.json"
                    manifest.write_text(json.dumps(paths), encoding="utf-8")
                    selection = ["--manifest", str(manifest)]
                else:
                    selection = ["--bundles", joined]
                argv = [str(cli), "solve-ensemble", *selection, "--out-dir", str(output)]
                if execution_sidecar is not None:
                    argv += [
                        "--x",
                        Path(execution_sidecar).suffix.lstrip(".") or str(execution_sidecar),
                    ]
                argv += [*options.solve_args(), *flags]
                try:
                    # Safe: an argv list with no shell; argv[0] is the engine
                    # executable _resolve_cli resolved to an existing path.
                    response = subprocess.run(
                        argv,
                        env=env,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    for label in plans:
                        fail(label, "solve", exc)
                    return finish()

            documents = _json_documents(response.stdout)
            summary = next(
                (
                    item["solve_ensemble"]
                    for item in reversed(documents)
                    if isinstance(item.get("solve_ensemble"), dict)
                ),
                {},
            )
            storms = summary.get("per_storm")
            storms = (
                {item.get("storm"): item for item in storms if isinstance(item, dict)}
                if isinstance(storms, list)
                else {}
            )
            reports = {
                os.path.normcase(str(item["output"])): item
                for item in documents
                if item.get("schema") == "fast-unsteady-solve/v1" and item.get("output")
            }
            message = response.stderr.strip()
            packed, pack_problem = {}, None
            if pack:
                try:
                    if not Path(pack).is_file():
                        raise FileNotFoundError(
                            "The engine wrote no campaign pack. It writes one only if "
                            f"every plan solves: {message[-2000:]}"
                        )
                    packed = _verify_campaign_pack(pack)
                except (KeyError, OSError, ValueError) as exc:
                    pack_problem = exc
            for storm, (label, path) in enumerate(plans.items()):
                item, result_hdf = storms.get(storm), output / f"storm-{storm}.hdf"
                stage = "solve"
                try:
                    if item is None:
                        raise _CliError(
                            f"solve-ensemble exited {response.returncode} without a "
                            f"receipt for this plan: {message[:2000]}",
                            "refused" if summary.get("verdict") == "refused" else "failed",
                            summary or None,
                        )
                    code = _exit_status(item)
                    details[label].update(
                        exit_code=code,
                        solve_seconds=item.get("wall_seconds"),
                        gpu_device=item.get("gpu_device"),
                    )
                    run = reports.get(os.path.normcase(str(result_hdf)))
                    details[label].update(_qualification(details[label], item, run))
                    if item.get("plan") != str(path):
                        raise RuntimeError(
                            f"The receipt names another plan: {item.get('plan')}"
                        )
                    if item.get("ok") is not True or code not in _WRITTEN_EXIT_CODES:
                        raise _CliError(
                            f"The plan's solve exited {code}: {message[:2000]}",
                            "refused" if code == 3 else "failed",
                        )
                    if pack:
                        stage = "campaign_pack"
                        if pack_problem is not None:
                            raise pack_problem
                        if packed.get(storm) != code:
                            raise ValueError(f"The campaign pack has no row for storm {storm}")
                        stage = "omitted_outputs"
                        # Nothing beside the pack records what a plan omitted.
                        if label not in omissions:
                            omissions[label] = check(label, path)
                        details[label].update(
                            status="completed",
                            campaign_pack=pack,
                            omitted_outputs=omissions[label],
                            solver_report=item,
                        )
                        continue
                    if run is None:
                        # A build that prints no receipts. The summary reports the
                        # solve as good, and the checks below read its files.
                        if libm is not None:
                            raise RuntimeError(
                                "fast-unsteady printed no receipt for this plan, so the "
                                f"use of the Intel libm DLL is not confirmed: {libm}"
                            )
                        run = {}
                        details[label]["solver_report"] = item
                    else:
                        details[label]["solver_report"] = run
                        _require_solved(run, libm)
                    if not result_hdf.is_file():
                        # With --stage-dir the engine reports a result before it
                        # has moved the file to the output folder.
                        raise FileNotFoundError(
                            f"The engine solved the plan but {result_hdf} was not "
                            f"written: {message[-2000:]}"
                        )
                    stage = "omitted_outputs"
                    details[label]["omitted_outputs"] = _assess_omitted_outputs(
                        _read_omitted_outputs(run, result_hdf), code, accepted
                    )
                    stage = "verification"
                    (_verify_envelope if options.envelope_only else _verify_output)(result_hdf)
                    details[label].update(status="completed", result_hdf=str(result_hdf))
                except (
                    KeyError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    subprocess.TimeoutExpired,
                ) as exc:
                    fail(label, stage, exc)
                finally:
                    _log_run_with_warning(details[label], f"plan {label}")
            return finish(summary)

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
        solver=None,
        threads=None,
        allow_unqualified_features=None,
        write_reference_output=None,
        extra_args=None,
        **settings,
    ):
        from .RasCmdr import RasCmdr

        start = perf_counter()
        options = _EngineOptions.build(
            solver,
            threads,
            allow_unqualified_features,
            write_reference_output,
            extra_args,
            **settings,
        )
        details = {
            "engine_kind": "fast-unsteady",
            "status": "failed",
            **_qualification(),
        }
        if options.record():
            details["engine_options"] = options.record()
        stage = "configuration"
        # A separate destination is leased, whatever the project names, from
        # before it is cleared until this method returns.
        destination_lease = DestinationLease("RasCmdr.compute_plan(engine='rust')")
        # Destination promotion lock. A separate destination is owned from
        # before it is cleared until publication; in place, only publication.
        lease = None
        try:
            accepted = _normalize_accepted(accept_omitted_outputs)
            if options.no_dss:
                # The caller asked for a run without the DSS file.
                accepted = tuple(sorted({*accepted, "dss_output"}))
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
            options.apply_environment(env)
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
                if options.output_profile != "full":
                    raise ValueError(
                        f"A compact {options.output_profile} result lacks data of a "
                        "full plan HDF and cannot replace the project's plan HDF; "
                        "set dest_folder"
                    )
            input_paths = _source_input_paths(source, number) if in_place else []
            source_inputs = _snapshot_inputs(input_paths)
            if not in_place:
                if _contains(original, destination) or _contains(destination, original):
                    raise ValueError(
                        "The compute destination must be separate from the source project"
                    )
                # The run clears the destination, and the result only links to
                # this file.
                shared = _flag_value(options.solve_args(), "--shared-geometry")
                if shared is not None and _contains(destination, Path(shared)):
                    raise ValueError(
                        "The shared geometry HDF must be outside the compute "
                        f"destination, which the run clears: {shared}"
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
                    source,
                    stage_root / "project" if in_place else destination,
                    # A batch solves its plans in one project: copying the
                    # results so far would make each run slower than the last.
                    skip=(
                        _other_plan_results(source, number, input_paths)
                        if in_place
                        else ()
                    ),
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
                    **options.check_arguments(),
                )
                details["capabilities"] = dict(capabilities)
                details.update(_qualification(capabilities))
                if capabilities.get("verdict") != "supported":
                    raise _CliError(
                        "The Rust engine refused the plan", "refused", capabilities
                    )
                # Refuse before solving when the plan requests an output that
                # neither the engine nor ras-commander will produce.
                record = _read_omitted_outputs(capabilities)
                _assess_omitted_outputs(
                    record, _exit_code(capabilities), options.pending(accepted, record)
                )

                stage = "project_dss"
                dss = None
                if not options.no_dss:
                    dss = _ProjectDss.prepare(
                        bundle.b_file_path,
                        stage_root,
                        project.project_folder,
                        destination,
                    )
                result_hdf = get_plan_result_artifact_paths(
                    number, ras_object=project
                ).hdf
                candidate = stage_root / result_hdf.name
                stage = "solve"
                solve_options = options.for_engine(cli, env)
                if solve_options.record():
                    details["engine_options"] = solve_options.record()
                _log_run_with_warning(details, f"plan {number}")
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
                            *solve_options.solve_args(),
                        ],
                        env,
                        max_runtime,
                        "fast-unsteady-solve/v1",
                        ok_codes=_WRITTEN_EXIT_CODES,
                    )
                finally:
                    solve_end = perf_counter()
                    details["solve_seconds"] = solve_end - solve_start
                details["solver_report"] = dict(run)
                details.update(_qualification(details, run))
                _require_solved(run, libm)

                # The solve's record is authoritative: exit 0 with listed
                # entries (host-handled outputs) is read the same way.
                stage = "omitted_outputs"
                details["omitted_outputs"] = _assess_omitted_outputs(
                    _read_omitted_outputs(run, candidate),
                    _exit_code(run),
                    accepted,
                )

                stage = "publication"
                timings = details["publication_timings"] = {}
                (_verify_envelope if options.envelope_only else _verify_output)(candidate)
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
                        with _timed(timings, "process_gate"):
                            inventory = RasCmdr.inspect_plan_processes(
                                number, ras_object=source
                            )
                        details["publication_process_gate"] = inventory.to_dict()
                        if not inventory.complete or inventory.matched:
                            raise RuntimeError(
                                "Could not confirm the active project's plan is idle"
                            )
                        with _timed(timings, "input_check"):
                            changed = _changed_inputs(input_paths, source_inputs)
                        if changed:
                            details["changed_inputs"] = changed
                            raise RuntimeError(
                                "Source inputs changed during the Rust run; the "
                                "result was not published: " + ", ".join(changed)
                            )
                    if dss is not None:
                        # Before the HDF, so that no new results stand beside
                        # a DSS file with the old ones.
                        try:
                            details["project_dss_file"] = dss.publish()
                        except (OSError, RuntimeError) as exc:
                            if "dss_output" not in accepted:
                                raise
                            logger.warning("Published no project DSS file: %s", exc)
                    try:
                        with _timed(timings, "transaction"):
                            published, evidence = (
                                RasCmdr._publish_plan_artifacts_transaction(
                                    number,
                                    source_primary=candidate,
                                    source_sidecars=[],
                                    geometry_source=None,
                                    output_format="hdf",
                                    ras_object=project,
                                    destination_folder=destination,
                                    project_name=project.project_name,
                                )
                            )
                        details["publication"] = evidence
                        if not published:
                            raise RuntimeError(evidence["failure_detail"])
                    except BaseException:
                        if dss is not None:
                            dss.restore()
                        raise
                    if dss is not None:
                        dss.discard_backup()
                    details["plan_description_tag"] = _tag_plan_description(
                        number, source if in_place else project, destination, run
                    )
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
                    with _timed(timings, "results_refresh"):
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
            # Everything after the solver exits: checks, publication, cleanup
            # and the results_df refresh.
            details["post_solve_seconds"] = perf_counter() - solve_end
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
