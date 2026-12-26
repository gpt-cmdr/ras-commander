"""Geometry-preprocessing engine selection: native HEC-RAS or the experimental Rust engine.

``GeomPreprocessor.run_geometry_preprocessor(engine=...)`` and
``RasCmdr.compute_plan(preprocess_engine=...)`` select the engine:

- ``"native"`` (default): HEC-RAS preprocesses the geometry, as before.
- ``"rust"``: the experimental ``ras-preprocess`` engine writes the geometry
  tables into the project's geometry HDF. Anything outside its qualified scope
  (refused components, a geometry or runtime other than HEC-RAS 7.0.2, a
  missing, incomplete or stale geometry HDF, a missing engine) raises.
- ``"auto"``: try the Rust engine and fall back to native HEC-RAS
  preprocessing when the engine refuses the geometry, is not installed, or
  fails without changing the geometry HDF.

One geometry never mixes engine outputs. The engine refuses before writing,
and its writer restores the geometry HDF from a backup on any failure; the
fallback runs only when the geometry HDF is byte-identical to its state
before the attempt. Otherwise the call fails.

This module is internal. Its records are surfaced as
``GeometryPreprocessResult.preprocess_engine`` and
``ComputeResult.execution_details["preprocess_engine"]``.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..LoggingConfig import get_logger
from . import _rust_preprocess as rp

logger = get_logger(__name__)

__all__ = [
    "PREPROCESS_ENGINES",
    "RUST_HECRAS_RELEASE",
    "RUST_FILE_VERSION",
    "GeometryInUseError",
    "PreprocessEngineSelection",
    "ensure_geometry_not_in_use",
    "normalize_engine",
    "select_and_run_rust",
    "verify_rust_tables_unchanged",
    "geometric_preprocessor_ran",
    "rust_geometry_hdf",
    "discard_geometry_backup",
    "unlocked_fallback",
]

PREPROCESS_ENGINES = ("native", "rust", "auto")
# The engine hook is qualified for HEC-RAS 7.0.2 only: the geometry HDF label
# and the runtime that computes the plan must both be 7.0.2.
RUST_HECRAS_RELEASE = (7, 0, 2)
RUST_FILE_VERSION = "HEC-RAS 7.0.2 October 2026"


class GeometryInUseError(RuntimeError):
    """A HEC-RAS run may be using the geometry HDF the Rust engine would write."""


def _plans_using_geometry(ras_obj, geometry_number: str, plan_number: str) -> List[str]:
    """Plans that currently use ``geometry_number``, read from the files on disk.

    The project file's ``Plan File=`` list and each plan file's ``Geom File=``
    are read now, not taken from ``plan_df`` (which can be stale after a plan
    is relinked). ``plan_number`` is always included. A project or plan file
    that cannot be read, or a plan that names no geometry, refuses: its run
    could use this geometry.
    """
    import re

    from ..RasUtils import RasUtils

    norm = RasUtils.normalize_ras_number
    folder = Path(ras_obj.project_folder)
    name = ras_obj.project_name
    prj = Path(getattr(ras_obj, "prj_file", None) or folder / f"{name}.prj")
    try:
        project_text = prj.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise GeometryInUseError(
            f"cannot read {prj.name} to find the plans that use g{geometry_number} ({exc}); "
            "the geometry was not touched") from exc
    listed = {norm(m) for m in re.findall(r"^\s*Plan File\s*=\s*p?(\w+)\s*$", project_text, re.M | re.I)}
    target = norm(geometry_number)
    plans = {norm(plan_number)}
    for plan in sorted(listed | plans):
        plan_file = folder / f"{name}.p{plan}"
        try:
            match = re.search(r"^\s*Geom File\s*=\s*g?(\w+)\s*$",
                              plan_file.read_text(encoding="utf-8", errors="replace"), re.M | re.I)
        except OSError as exc:
            raise GeometryInUseError(
                f"cannot read {plan_file.name} to tell whether it uses g{geometry_number} ({exc}); "
                "the geometry was not touched") from exc
        if match is None:
            raise GeometryInUseError(
                f"{plan_file.name} names no geometry, so it may use g{geometry_number}; "
                "the geometry was not touched")
        if norm(match.group(1)) == target:
            plans.add(plan)
    return sorted(plans)


def ensure_geometry_not_in_use(ras_obj, geometry_number: str, plan_number: str) -> List[str]:
    """Refuse when any plan that uses the geometry may be running.

    Runs the exact-plan process inventory for every plan whose plan file on
    disk names this geometry (and for ``plan_number``). An active run, an
    incomplete inventory, or a plan whose geometry cannot be read raises
    :class:`GeometryInUseError`. Returns the plans checked.

    The check alone is a snapshot. Callers hold the geometry's advisory
    exclusion (:class:`ras_commander._geometry_exclusion.GeometryExclusion`)
    from before this check through the write-back. ``RasCmdr.compute_plan``,
    ``GeomPreprocessor.run_geometry_preprocessor`` and
    ``RasPreprocess.preprocess_plan`` honour it, so their launches cannot start
    in between. The inventory covers this host only.
    """
    from ..RasCmdr import RasCmdr

    plans = _plans_using_geometry(ras_obj, geometry_number, plan_number)
    for plan in plans:
        inventory = RasCmdr.inspect_plan_processes(plan, ras_object=ras_obj)
        if not inventory.complete:
            raise GeometryInUseError(
                f"the process inventory of plan {plan} (geometry g{geometry_number}) was incomplete, "
                "so its ownership cannot be verified; the geometry was not touched")
        if inventory.matched:
            raise GeometryInUseError(
                f"an exact-plan HEC-RAS process was already active for plan {plan}, which uses "
                f"geometry g{geometry_number}; the geometry was not touched")
    return plans


def _geometry_metadata_row(ras_obj, geometry_number: str):
    """The single ``geom_df`` row of ``g##``, or ``None`` with the reason."""
    from ..RasUtils import RasUtils

    geom_df = getattr(ras_obj, "geom_df", None)
    if geom_df is None or not hasattr(geom_df, "columns") or "geom_number" not in geom_df.columns:
        return None, "the project's geom_df is not available"
    num = RasUtils.normalize_ras_number(geometry_number)
    try:
        numbers = geom_df["geom_number"].map(lambda v: RasUtils.normalize_ras_number(str(v)))
    except Exception as exc:
        return None, f"geom_df geometry numbers cannot be read ({exc})"
    rows = geom_df[numbers == num]
    if len(rows) != 1:
        return None, (f"geom_df lists g{num} {len(rows)} times" if len(rows)
                      else f"geom_df does not list g{num}")
    return rows.iloc[0], None


def _metadata_paths(row) -> tuple:
    """(geometry text, expected geometry HDF, recorded HDF or None) of a geom_df row."""
    import pandas as pd

    text = Path(str(row.get("full_path") or row.get("geom_file") or ""))
    recorded = row.get("hdf_path")
    recorded = None if recorded is None or (not isinstance(recorded, (str, Path)) and pd.isna(recorded)) else Path(str(recorded))
    return text, text.with_name(text.name + ".hdf"), recorded


def rust_geometry_hdf(ras_obj, geometry_number: str) -> Path:
    """The geometry HDF of ``g##`` for the Rust route, from project metadata.

    Uses ``geom_df`` (``full_path``/``hdf_path``). When the metadata cannot
    name it, returns ``<project>.g##.hdf``; the engine selector then refuses
    with the reason (see :func:`_check_geometry_metadata`).
    """
    from ..RasUtils import RasUtils

    row, _reason = _geometry_metadata_row(ras_obj, geometry_number)
    if row is not None:
        text, expected, _recorded = _metadata_paths(row)
        if text.name:
            return expected
    num = RasUtils.normalize_ras_number(geometry_number)
    return Path(ras_obj.project_folder) / f"{ras_obj.project_name}.g{num}.hdf"


def _same_path(a: Path, b: Path) -> bool:
    import os

    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _recorded_hdf_mismatch(text: Path, expected: Path, recorded: Optional[Path]) -> Optional[str]:
    """Why the HDF recorded in ``geom_df`` is not the geometry text's HDF."""
    if recorded is None or _same_path(recorded, expected):
        return None
    return f"geom_df records {recorded.name} as the HDF of {text.name}, not {expected.name}"


def _check_geometry_metadata(ras_obj, geometry_number: str, geom_hdf: Path) -> None:
    """Refuse unless ``geom_df`` names exactly ``geom_hdf`` for ``g##``.

    ``geometry_number`` is the plan's live ``Geom File=`` reference. The Rust
    route writes only the geometry HDF that project metadata records for it:
    a missing or duplicated row, a text file whose suffix is not ``g##``, a
    recorded ``hdf_path`` other than ``<text>.hdf``, or a write target other
    than that HDF refuses before anything is read or written.
    """
    from ..RasUtils import RasUtils

    num = RasUtils.normalize_ras_number(geometry_number)
    row, reason = _geometry_metadata_row(ras_obj, num)
    if row is None:
        raise _refuse("geometry-metadata-mismatch",
                      f"{reason}, so the plan's Geom File=g{num} cannot be reconciled with project "
                      "metadata; reinitialize the project", geom_hdf)
    text, expected, recorded = _metadata_paths(row)
    if not text.name.lower().endswith(f".g{num}"):
        raise _refuse("geometry-metadata-mismatch",
                      f"geom_df names {text.name or '(no file)'} for g{num}", geom_hdf)
    mismatch = _recorded_hdf_mismatch(text, expected, recorded)
    if mismatch:
        raise _refuse("geometry-metadata-mismatch", mismatch, geom_hdf)
    if not _same_path(geom_hdf, expected):
        raise _refuse("geometry-metadata-mismatch",
                      f"the Rust write target {Path(geom_hdf).name} is not {expected.name}, the HDF of "
                      f"g{num} in geom_df", geom_hdf)


def discard_geometry_backup(selection: "PreprocessEngineSelection") -> None:
    """Delete a pre-attempt geometry backup kept with ``keep_backup=True``."""
    if selection.geometry_backup:
        Path(selection.geometry_backup).unlink(missing_ok=True)
        if selection.rust_result is not None:
            selection.rust_result.writeback["backup"] = None
        selection.geometry_backup = None


def normalize_engine(engine: Any, argument: str = "engine") -> str:
    """Validate an engine selector and return it in lower case."""
    if not isinstance(engine, str) or engine.strip().lower() not in PREPROCESS_ENGINES:
        raise ValueError(f"{argument} must be one of {', '.join(map(repr, PREPROCESS_ENGINES))}; got {engine!r}")
    return engine.strip().lower()


def _describe_components(components: Sequence[Dict[str, Any]]) -> str:
    parts = []
    for c in components:
        name = c.get("id") or c.get("label") or "component"
        count = c.get("count")
        parts.append(f"{name} ({count})" if count is not None else str(name))
    return ", ".join(parts)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_datasets(path: Path, names: Sequence[str]) -> Dict[str, Optional[str]]:
    """SHA-256 of each named dataset (dtype, shape and bytes); ``None`` when absent."""
    import h5py
    import numpy as np

    out: Dict[str, Optional[str]] = {}
    with h5py.File(path, "r") as f:
        for name in names:
            obj = f.get(name)
            if not isinstance(obj, h5py.Dataset):
                out[name] = None
                continue
            out[name] = hashlib.sha256(str(obj.dtype).encode() + str(obj.shape).encode()
                                       + rp._value_bytes(obj[()], f)).hexdigest()
    return out


@dataclass
class PreprocessEngineSelection:
    """Which engine preprocessed a geometry, and why.

    Attributes:
        requested: ``"native"``, ``"rust"`` or ``"auto"``.
        engine_used: ``"rust"`` when the Rust engine wrote the tables,
            ``"native"`` when native HEC-RAS preprocessing is (or was) used.
        geometry_number: The geometry, e.g. ``"01"``.
        geometry_hdf: The geometry HDF path.
        fallback_reason: Why ``"auto"`` fell back to native (``None`` otherwise).
        refusal_reason: The engine's or RAS Commander's refusal reason id, for
            example ``"unqualified-geometry-components"``,
            ``"unsupported-hecras-version"`` or ``"geometry-hdf-stale"``.
        refusal_message: The refusal text.
        refused_components: Refused components as the engine reports them
            (``id``, ``label``, ``count``, ``source``, ``location``).
        components: Every component the engine found (on success).
        rust_engine: Engine path, version, SHA-256 and discovery source.
        rust_written_datasets: Datasets the Rust engine wrote.
        rust_written_hashes: SHA-256 of those datasets just after the write.
        rust_result: The full :class:`RustPreprocessResult` (not serialized).
        tables_unchanged_by_run: After a plan compute, whether HEC-RAS left
            the Rust-written datasets unchanged (``None`` before a run).
        changed_by_run: Rust-written datasets HEC-RAS changed during the run.
        geometry_backup: The pre-attempt geometry HDF backup, kept when the
            caller asked for it (``keep_backup=True``) until the plan run
            proves HEC-RAS used the Rust tables; ``None`` once discarded.
        hecras_geometry_preprocessor_ran: After a plan compute, whether the
            run's compute messages show HEC-RAS's geometric preprocessor
            (``None`` when the messages could not be read). Tables equal to
            native would hide a native recompute from the dataset check, so
            this is the direct evidence that HEC-RAS used the stored tables.
        elapsed_seconds: Time spent in the Rust attempt.
    """

    requested: str
    engine_used: Optional[str] = None
    geometry_number: Optional[str] = None
    geometry_hdf: Optional[str] = None
    fallback_reason: Optional[str] = None
    refusal_reason: Optional[str] = None
    refusal_message: Optional[str] = None
    refused_components: List[Dict[str, Any]] = field(default_factory=list)
    components: List[Dict[str, Any]] = field(default_factory=list)
    rust_engine: Optional[Dict[str, str]] = None
    rust_written_datasets: List[str] = field(default_factory=list)
    rust_written_hashes: Dict[str, Optional[str]] = field(default_factory=dict)
    rust_result: Any = None
    tables_unchanged_by_run: Optional[bool] = None
    changed_by_run: List[str] = field(default_factory=list)
    rust_written_attributes: Dict[str, str] = field(default_factory=dict)
    hecras_geometry_preprocessor_ran: Optional[bool] = None
    geometry_backup: Optional[str] = None
    elapsed_seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        result = self.rust_result
        return {
            "requested": self.requested,
            "engine_used": self.engine_used,
            "experimental": self.requested != "native",
            "geometry_number": self.geometry_number,
            "geometry_hdf": self.geometry_hdf,
            "fallback_reason": self.fallback_reason,
            "refusal_reason": self.refusal_reason,
            "refusal_message": self.refusal_message,
            "refused_components": [dict(c) for c in self.refused_components],
            "components": [dict(c) for c in self.components],
            "rust_engine": dict(self.rust_engine) if self.rust_engine else None,
            "rust_command": list(result.command) if result is not None else None,
            "rust_notices": [dict(n) for n in result.notices] if result is not None else [],
            "rust_file_version": result.file_version if result is not None else None,
            "rust_written_datasets": list(self.rust_written_datasets),
            "tables_unchanged_by_run": self.tables_unchanged_by_run,
            "changed_by_run": list(self.changed_by_run),
            "hecras_geometry_preprocessor_ran": self.hecras_geometry_preprocessor_ran,
            "geometry_backup": self.geometry_backup,
            "elapsed_seconds": self.elapsed_seconds,
        }


def unlocked_fallback(engine: str, error: Exception) -> PreprocessEngineSelection:
    """The ``"auto"`` selection where the geometry cannot be locked: native."""
    reason = f"the geometry cannot be locked: {error}"
    logger.info("Geometry preprocessing engine: native HEC-RAS (requested %r; %s)", engine, reason)
    return PreprocessEngineSelection(requested=engine, engine_used="native", fallback_reason=reason)


def _refuse(reason: str, message: str, geom_hdf: Optional[Path]) -> rp.RustPreprocessRefusedError:
    return rp.RustPreprocessRefusedError(message, geom_hdf, reason=reason)


def _preconditions(plan_number: str, ras_obj, geom_hdf: Path, geometry_number: Optional[str] = None) -> None:
    """Refuse anything the hook is not qualified for, before the engine runs."""
    from .._single_plan_project import ras_release_tuple

    if geometry_number is not None:
        _check_geometry_metadata(ras_obj, geometry_number, geom_hdf)

    release = ras_release_tuple(
        ras_exe_path=getattr(ras_obj, "ras_exe_path", None),
        ras_version=getattr(ras_obj, "ras_version", None),
    )
    if release != RUST_HECRAS_RELEASE:
        found = ".".join(map(str, release)) if release else "unknown"
        raise _refuse(
            "unsupported-hecras-version",
            f"the Rust preprocessing hook is qualified for HEC-RAS 7.0.2 only; this project "
            f"is set up for HEC-RAS {found}",
            geom_hdf,
        )
    if not geom_hdf.is_file():
        raise _refuse(
            "geometry-hdf-missing",
            f"{geom_hdf.name} does not exist; the Rust engine writes tables into an existing "
            "HEC-RAS 7.0.2 geometry HDF, which native HEC-RAS creates from the geometry text",
            geom_hdf,
        )
    # Freshness of exactly the geometry the engine will write: its own .g##
    # text against its HDF (not the plan_df geometry, which can be stale).
    geom_text = geom_hdf.with_suffix("")
    if not geom_text.is_file():
        raise _refuse(
            "geometry-text-missing",
            f"{geom_text.name} does not exist, so {geom_hdf.name} cannot be shown to be current",
            geom_hdf,
        )
    if geom_text.stat().st_mtime_ns > geom_hdf.stat().st_mtime_ns:
        raise _refuse(
            "geometry-hdf-stale",
            f"{geom_hdf.name} is older than {geom_text.name}; the Rust engine reads the geometry "
            "HDF only, so native HEC-RAS must import the edit first",
            geom_hdf,
        )
    file_version, complete, _areas = rp.geometry_preconditions(geom_hdf)
    if file_version != RUST_FILE_VERSION:
        raise _refuse(
            "unsupported-file-version",
            f"{geom_hdf.name} has File Version {file_version or '(none)'!r}; the Rust "
            f"preprocessing hook requires {RUST_FILE_VERSION!r}",
            geom_hdf,
        )
    if not complete:
        raise _refuse(
            "incomplete-geometry",
            f"{geom_hdf.name} is not a complete geometry (Complete Geometry is not True)",
            geom_hdf,
        )


def select_and_run_rust(
    plan_number: str,
    geometry_number: str,
    geom_hdf: Path,
    ras_obj,
    *,
    engine: str,
    rust_engine_path=None,
    timeout: Optional[float] = rp.DEFAULT_ENGINE_TIMEOUT,
    keep_backup: bool = False,
) -> PreprocessEngineSelection:
    """Run the Rust engine for ``engine="rust"`` or ``"auto"``.

    Returns a selection with ``engine_used="rust"`` when the tables were
    written. With ``"auto"`` a refusal, a missing engine or an engine failure
    that left the geometry HDF unchanged returns ``engine_used="native"`` and a
    ``fallback_reason``; the caller then runs native preprocessing. With
    ``"rust"`` those cases raise.

    ``geom_hdf`` must be the HDF that ``geom_df`` records for
    ``geometry_number`` (see :func:`rust_geometry_hdf`); anything else is
    refused (reason ``"geometry-metadata-mismatch"``).

    With ``keep_backup=True`` the writer's pre-attempt backup of the geometry
    HDF is kept on success and named in ``selection.geometry_backup``; the
    caller discards it (:func:`discard_geometry_backup`) once a plan run has
    proved HEC-RAS used the Rust tables, and reports it otherwise.

    Raises:
        RustPreprocessRefusedError: ``"rust"`` and the geometry is out of scope.
        RustPreprocessNotFoundError: ``"rust"`` and no engine was found.
        RustPreprocessError: ``"rust"`` and the engine failed, or (any mode)
            the geometry HDF changed although the write did not complete.
    """
    engine = normalize_engine(engine)
    if engine == "native":
        raise ValueError("select_and_run_rust() is for engine='rust' or 'auto'")
    geom_hdf = Path(geom_hdf)
    selection = PreprocessEngineSelection(
        requested=engine, geometry_number=geometry_number, geometry_hdf=str(geom_hdf))
    t0 = time.perf_counter()
    before_sha = _sha256(geom_hdf) if geom_hdf.is_file() else None

    def unchanged() -> bool:
        return (_sha256(geom_hdf) if geom_hdf.is_file() else None) == before_sha

    def fall_back(reason: str, exc: BaseException) -> PreprocessEngineSelection:
        if not unchanged():
            raise rp.RustPreprocessError(
                f"{geom_hdf.name} changed although the Rust write did not complete; refusing "
                "to fall back to native preprocessing on a partly written geometry") from exc
        selection.engine_used = "native"
        selection.fallback_reason = reason
        selection.elapsed_seconds = time.perf_counter() - t0
        refused = (f"; refused components: {_describe_components(selection.refused_components)}"
                   if selection.refused_components else "")
        logger.info(
            "Geometry preprocessing engine for g%s: native HEC-RAS (requested 'auto'; Rust "
            "fallback: %s%s)", geometry_number, reason, refused)
        return selection

    def remaining() -> Optional[float]:
        if timeout is None:
            return None
        left = float(timeout) - (time.perf_counter() - t0)
        if left <= 0:
            raise rp.RustPreprocessError(f"the {timeout:g} s time budget ran out before the Rust engine finished")
        return left

    try:
        try:
            probe = remaining()
            info = rp.resolve_engine(rust_engine_path, timeout=min(60.0, probe) if probe else 60.0)
            selection.rust_engine = info.to_dict()
            _preconditions(plan_number, ras_obj, geom_hdf, geometry_number)
            # Pass the probed engine itself: compute_rust_experimental reuses it
            # instead of probing again, and spends only what is left.
            result = rp.compute_rust_experimental(
                geom_hdf, in_place=True, engine_exe=info,
                require_supported_version=True, timeout=remaining(),
            )
        except (rp.RustPreprocessError, rp.RustPreprocessNotFoundError):
            raise
        except Exception as exc:
            # Any other failure of the engine or its output (malformed bundle,
            # unreadable report, I/O) is an engine failure: "auto" falls back
            # when the geometry is unchanged, "rust" raises the domain error.
            raise rp.RustPreprocessError(f"{type(exc).__name__}: {exc}") from exc
    except rp.RustPreprocessRefusedError as exc:
        selection.refusal_reason = exc.reason
        selection.refusal_message = exc.refusal
        selection.refused_components = list(exc.components)
        if exc.report:
            selection.components = list(exc.report.get("components") or [])
        if engine == "auto":
            return fall_back(f"refused ({exc.reason or 'refused'}): {exc.refusal}", exc)
        if not unchanged():  # pragma: no cover - the engine refuses before writing
            raise rp.RustPreprocessError(f"{geom_hdf.name} changed during a refused Rust run") from exc
        listed = (f" Refused components: {_describe_components(exc.components)}."
                  if exc.components else "")
        logger.error("Rust geometry preprocessing refused g%s: %s.%s", geometry_number, exc.refusal, listed)
        raise rp.RustPreprocessRefusedError(
            f"{exc.refusal}.{listed} Use preprocess engine 'native' (or 'auto' to fall back "
            "automatically).",
            exc.geometry_hdf or geom_hdf, reason=exc.reason, components=exc.components, report=exc.report,
        ) from exc
    except rp.RustPreprocessNotFoundError as exc:
        if engine == "auto":
            return fall_back(f"engine unavailable: {exc}", exc)
        raise
    except rp.RustPreprocessError as exc:
        if engine == "auto":
            return fall_back(f"engine failed: {exc}", exc)
        if not unchanged():
            raise rp.RustPreprocessError(
                f"{exc} ({geom_hdf.name} changed during the failed Rust run)") from exc
        raise

    # Success. The in-place writer kept a backup beside the geometry; it is
    # removed only after the baseline the post-run check needs is recorded.
    backup = Path(result.writeback["backup"]) if result.writeback.get("backup") else None
    written: List[str] = []
    for area, record in (result.writeback.get("areas") or {}).items():
        written += [f"{rp.AREAS}/{area}/{d}" for d in record.get("datasets") or ()]
    for paths in (result.writeback.get("component_datasets") or {}).values():
        written += list(paths)
    try:
        written_hashes = _hash_datasets(geom_hdf, sorted(set(written)))
        written_attributes = _hash_group_attributes(geom_hdf, sorted(set(written)))
    except Exception as exc:
        if backup is not None and backup.is_file():
            # Raises RustPreprocessError, keeping the backup, unless the
            # restored file matches the original checksum.
            rp._restore(backup, geom_hdf, before_sha)
            restored = True
        else:
            restored = False
        failure = rp.RustPreprocessError(
            f"the Rust tables were written but could not be read back for verification ({exc}); "
            + (f"{geom_hdf.name} was restored from its backup" if restored
               else f"restore {geom_hdf.name} manually" + (f" from {backup}" if backup else "")))
        if engine == "auto" and restored:
            return fall_back(f"engine failed: {failure}", failure)
        raise failure from exc
    # At the exact deadline the budget is spent, as remaining() treats it.
    if timeout is not None and time.perf_counter() - t0 >= float(timeout):
        # The baseline reads ran past the budget: undo the write instead of
        # reporting a late success.
        if backup is not None and backup.is_file():
            rp._restore(backup, geom_hdf, before_sha)
        failure = rp.RustPreprocessError(
            f"the {timeout:g} s time budget ran out while verifying the Rust tables; "
            f"{geom_hdf.name} was restored from its backup")
        if engine == "auto" and backup is not None:
            return fall_back(f"engine failed: {failure}", failure)
        raise failure
    if backup is not None and keep_backup and backup.is_file():
        selection.geometry_backup = str(backup)
    elif backup is not None:
        backup.unlink(missing_ok=True)
        result.writeback["backup"] = None
    selection.rust_result = result
    selection.engine_used = "rust"
    selection.components = result.components
    selection.rust_written_datasets = sorted(set(written))
    selection.rust_written_hashes = written_hashes
    selection.rust_written_attributes = written_attributes
    selection.elapsed_seconds = time.perf_counter() - t0
    logger.info(
        "Geometry preprocessing engine for g%s: Rust (requested '%s'; %d datasets written by %s in %.2f s)",
        geometry_number, engine, len(selection.rust_written_datasets), info.version, selection.elapsed_seconds)
    return selection


def _hash_group_attributes(path: Path, dataset_names: Sequence[str]) -> Dict[str, str]:
    """SHA-256 of the attributes of each dataset's parent group (e.g. a 2D
    area's ``Property Tables Last Computed``), keyed ``<group> (attributes)``."""
    import h5py
    import numpy as np

    groups = sorted({name.rsplit("/", 1)[0] for name in dataset_names if "/" in name})
    out: Dict[str, str] = {}
    with h5py.File(path, "r") as f:
        for g in groups:
            obj = f.get(g)
            if obj is None:
                continue
            items = sorted((k, str(obj.attrs.get_id(k).dtype), rp._value_bytes(obj.attrs[k], f)) for k in obj.attrs)
            out[f"{g} (attributes)"] = hashlib.sha256(repr(items).encode()).hexdigest()
    return out


GEOMETRIC_PREPROCESSOR_MARKERS = ("geometric preprocessor", "finished processing geometry")


def geometric_preprocessor_ran(compute_messages: Optional[str]) -> Optional[bool]:
    """Whether HEC-RAS compute messages show its geometric preprocessor running."""
    if compute_messages is None or not compute_messages.strip():
        return None  # no compute evidence at all
    low = compute_messages.lower()
    return any(m in low for m in GEOMETRIC_PREPROCESSOR_MARKERS)


def verify_rust_tables_unchanged(
    selection: PreprocessEngineSelection, compute_messages: Optional[str] = None
) -> bool:
    """After a plan compute, check that HEC-RAS ran on the Rust tables.

    HEC-RAS must keep every Rust-written dataset and the attributes of their
    groups, and its compute messages must be readable and must not show its
    geometric preprocessor. Tables equal to native would hide a native
    recompute from the hashes, so missing messages fail the check. Records
    ``tables_unchanged_by_run``, ``changed_by_run`` and
    ``hecras_geometry_preprocessor_ran``.
    """
    if selection.engine_used != "rust" or not selection.geometry_hdf:
        return True
    geom_hdf = Path(selection.geometry_hdf)
    selection.hecras_geometry_preprocessor_ran = geometric_preprocessor_ran(compute_messages)
    after = _hash_datasets(geom_hdf, selection.rust_written_datasets)
    changed = sorted(n for n, h in selection.rust_written_hashes.items() if after.get(n) != h)
    if selection.rust_written_attributes:
        after_attrs = _hash_group_attributes(geom_hdf, selection.rust_written_datasets)
        changed += sorted(n for n, h in selection.rust_written_attributes.items() if after_attrs.get(n) != h)
    selection.changed_by_run = changed
    selection.tables_unchanged_by_run = not changed
    if changed:
        logger.error(
            "HEC-RAS changed %d Rust-written geometry dataset(s) of g%s during the plan run "
            "(first: %s); the run did not use the Rust tables as written",
            len(changed), selection.geometry_number, changed[0])
    else:
        logger.info("HEC-RAS kept all %d Rust-written geometry datasets of g%s",
                    len(selection.rust_written_datasets), selection.geometry_number)
    if selection.hecras_geometry_preprocessor_ran:
        logger.error(
            "HEC-RAS ran its geometric preprocessor on g%s during the plan run; the run did "
            "not use the Rust tables as written", selection.geometry_number)
    elif selection.hecras_geometry_preprocessor_ran is False:
        logger.info("HEC-RAS did not run its geometric preprocessor on g%s; the plan ran on "
                    "the Rust tables", selection.geometry_number)
    else:
        logger.error("The compute messages of g%s's plan run could not be read, so it is not "
                     "confirmed that HEC-RAS used the Rust tables", selection.geometry_number)
    return not changed and selection.hecras_geometry_preprocessor_ran is False
