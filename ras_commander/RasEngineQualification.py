"""Per-project qualification and approval of experimental engines.

An engine runs by default for a project only when it is the platform default
(as the native HDF engine is today) or when the project holds a saved,
still-valid qualification for it. This module provides:

- an engine registry (:class:`EngineSpec`), with a fully implemented
  equivalence check for the opt-in fast-mesh engine and documented
  extension points for the others;
- :meth:`RasEngineQualification.validate_mesh`, which stages copies of a
  project, builds the HEC-RAS 7.0.1 mesh natively and with fast-mesh, and
  compares the 15 geometry-HDF mesh tables byte for byte;
- an approval store, ``<project>/.ras-commander/engine_approvals.json``. A
  record is valid only while the SHA-256 fingerprints of its inputs and the
  engine version still match. Any change reverts the project to native;
- a gap-report writer that prepares an issue for the engine repository
  without project data, and never posts anything.

fast-mesh is an independent reimplementation; it is not HEC software and is
not endorsed by HEC. Run the validation API on your own project before relying
on a Rust engine, and file an issue or prepare a pull request for any gap it
finds. This is crowdsourced validation: keep private project data out.
"""

from __future__ import annotations

import datetime as _dt
import getpass
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

import numpy as np
import pandas as pd

from .Decorators import log_call
from .LoggingConfig import get_logger

logger = get_logger(__name__)

APPROVALS_DIR = ".ras-commander"
APPROVALS_FILE = "engine_approvals.json"
APPROVALS_SCHEMA = "ras-commander-engine-approvals/v1"
REPORT_SCHEMA = "ras-commander-engine-qualification/v1"
GAP_REPORT_SCHEMA = "ras-commander-engine-gap-report/v1"
GAP_REPORT_STEM = "fast-mesh-gap-report"

#: The 15 per-area mesh datasets HEC-RAS 7.0.1 writes under
#: ``Geometry/2D Flow Areas/<area>/`` (all mesh tables except ``Perimeter``).
#: fast-mesh's equivalence claim ("15/15") is byte equality of these tables.
MESH_TABLES = (
    "Cells Center Coordinate",
    "Cells Face and Orientation Info",
    "Cells Face and Orientation Values",
    "Cells FacePoint Indexes",
    "Faces FacePoint Indexes",
    "Faces Cell Indexes",
    "Faces NormalUnitVector and Length",
    "Faces Perimeter Info",
    "Faces Perimeter Values",
    "FacePoints Coordinate",
    "FacePoints Cell Info",
    "FacePoints Cell Index Values",
    "FacePoints Is Perimeter",
    "FacePoints Face and Orientation Info",
    "FacePoints Face and Orientation Values",
)

#: Engine identity fields a report and an approval are bound to.
_IDENTITY_KEYS = ("version", "git_commit", "executable_sha256")

#: HEC-RAS version a profile's equivalence claim names. A reference built with
#: any other version cannot qualify the profile.
REFERENCE_VERSIONS = {"hec701-exact": "7.0.1"}

#: Engine that runs for a family when no approval applies and no platform
#: default exists.
NATIVE_ENGINES = {
    "mesh": "native",
    "hdf": "h5py",
    "map": "native",
    "dss": "java",
    "preprocess": "native",
    "unsteady": "native",
}

_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


@dataclass
class EngineSpec:
    """Registration of an engine for qualification and default resolution.

    Attributes:
        name: Engine identifier (for example ``"fast-mesh"``).
        family: Operation family: ``mesh``, ``hdf``, ``map``, ``dss``,
            ``preprocess`` or ``unsteady``.
        platform_default: True when the engine already runs by default
            (approvals are then not needed and not consulted).
        status: ``"experimental"``, ``"default"``, ``"optional"`` or ``"planned"``.
        description: One-line description.
        validator: Equivalence check ``validator(project, **kwargs) -> EngineQualificationReport``.
            ``None`` marks an extension point without a check yet.
        fingerprint: ``fingerprint(project_folder, scope) -> {name: {"path", "sha256"}}``
            of the inputs an approval is bound to.
        version_probe: ``version_probe(engine_path) -> {"version", "git_commit", "executable_sha256"}``;
            raises when the engine is unavailable.
    """

    name: str
    family: str
    platform_default: bool = False
    status: str = "experimental"
    description: str = ""
    validator: Optional[Callable[..., "EngineQualificationReport"]] = None
    fingerprint: Optional[Callable[[Path, str], Dict[str, Dict[str, Optional[str]]]]] = None
    version_probe: Optional[Callable[[Optional[Union[str, Path]]], Dict[str, Any]]] = None


@dataclass
class EngineQualificationReport:
    """Result of an engine equivalence check (for fast-mesh: :meth:`RasEngineQualification.validate_mesh`).

    ``tables`` has one row per area and mesh table (schema
    ``engine_mesh_qualification``). ``equivalent`` is True only when every
    table is byte-identical, every engine check passed and the source project
    was not modified. Call :meth:`approve` to save an approval.
    """

    engine: str
    family: str
    scope: str
    config: Dict[str, Any]
    project_folder: str
    equivalent: bool
    status: str
    project_file: Optional[str] = None
    engine_identity: Dict[str, Any] = field(default_factory=dict)
    reference: Dict[str, Any] = field(default_factory=dict)
    fingerprints: Dict[str, Dict[str, Optional[str]]] = field(default_factory=dict)
    tables: pd.DataFrame = field(default_factory=pd.DataFrame)
    checks: Dict[str, Any] = field(default_factory=dict)
    areas: List[Dict[str, Any]] = field(default_factory=list)
    source_unchanged: Optional[bool] = None
    workspace: Optional[str] = None
    report_path: Optional[str] = None
    gap_report: Optional[Dict[str, str]] = None
    created_utc: str = ""
    ras_commander_version: str = ""

    def summary(self) -> Dict[str, Any]:
        """Counts only: no paths, names or coordinates."""
        tables = self.tables
        identical = int((tables["status"] == "identical").sum()) if not tables.empty else 0
        return {
            "status": self.status,
            "equivalent": self.equivalent,
            "areas": len(self.areas),
            "real_cells": int(sum(a.get("real_cells") or 0 for a in self.areas)),
            "tables_compared": int(len(tables)),
            "tables_identical": identical,
            "tables_mismatched": int(len(tables)) - identical,
            "checks_failed": sorted(k for k, v in self.checks.items()
                                    if isinstance(v, dict) and v.get("passed") is False),
        }

    def to_dict(self) -> Dict[str, Any]:
        """JSON-serializable form (``ras-commander-engine-qualification/v1``)."""
        data = {k: v for k, v in asdict(self).items() if k != "tables"}
        data["schema"] = REPORT_SCHEMA
        data["tables"] = json.loads(self.tables.to_json(orient="records")) if not self.tables.empty else []
        data["summary"] = self.summary()
        return data

    def approve(self, user: Optional[str] = None, note: Optional[str] = None,
                engine_path: Optional[Union[str, Path]] = None) -> "EngineApprovalStatus":
        """Save an approval for this report; see :meth:`RasEngineQualification.approve`."""
        return RasEngineQualification.approve(self, user=user, note=note, engine_path=engine_path)


#: Backwards-friendly name used in the fast-mesh documentation.
MeshQualificationReport = EngineQualificationReport


@dataclass
class EngineApprovalStatus:
    """Validity of one saved approval (see :meth:`RasEngineQualification.status`)."""

    engine: str
    scope: str
    config: Dict[str, Any]
    valid: bool
    reasons: List[str]
    record: Optional[Dict[str, Any]] = None


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _ras_commander_version() -> str:
    try:
        from . import __version__
        return str(__version__)
    except Exception:  # pragma: no cover - import-time fallback
        return "unknown"


def _sha256(path: Path) -> str:
    from .geom._fast_mesh_engine import sha256_file
    return sha256_file(path)


def _normalize_config(config: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    return {str(k): config[k] for k in sorted(config)} if config else {}


def _record_id(engine: str, scope: str, config: Mapping[str, Any],
               project_file: Optional[str] = None) -> str:
    # Exact case: Model.prj and model.prj are different projects on a
    # case-sensitive filesystem. Lookups use _same_project_file.
    parts = [engine, project_file or "", scope]
    parts += [f"{k}={json.dumps(v)}" for k, v in sorted(config.items())]
    return "|".join(parts)


# ---------------------------------------------------------------------------
# fast-mesh registration
# ---------------------------------------------------------------------------

def _mesh_fingerprint(project: Path, scope: str) -> Dict[str, Dict[str, Optional[str]]]:
    """SHA-256 of the geometry text, the source geometry HDF and the owning ``.prj``.

    ``project`` is the project folder or, to avoid guessing in a folder with
    several projects, the ``.prj`` path.
    """
    from .geom.GeomMeshEngine import resolve_project_files

    files = resolve_project_files(project, scope)
    out: Dict[str, Dict[str, Optional[str]]] = {}
    for key, name in (("geometry_text", "geometry_file"), ("geometry_hdf", "geometry_hdf"),
                      ("project_file", "project_file")):
        path = files[name]
        out[key] = {"path": path.name, "sha256": _sha256(path) if path.is_file() else None}
    return out


def _mesh_version_probe(engine_path=None) -> Dict[str, Any]:
    from .geom import _fast_mesh_engine as engine

    info = engine.engine_info(engine_path)
    return {k: info[k] for k in ("version", "git_commit", "executable_sha256")}


def _hdf_version_probe(engine_path=None) -> Dict[str, Any]:
    from importlib import metadata

    return {"version": metadata.version("ras-commander-fast-hdf"), "git_commit": None,
            "executable_sha256": None}


_REGISTRY: Dict[str, EngineSpec] = {}


def _register_builtin() -> None:
    _REGISTRY["fast-mesh"] = EngineSpec(
        name="fast-mesh", family="mesh", platform_default=False, status="optional",
        description="Rust 2D mesh engine (HEC-RAS 7.0.1 and RAS2025 meshers); not HEC software.",
        validator=lambda project, **kwargs: RasEngineQualification.validate_mesh(project, **kwargs),
        fingerprint=_mesh_fingerprint, version_probe=_mesh_version_probe)
    _REGISTRY["fast-hdf"] = EngineSpec(
        name="fast-hdf", family="hdf", platform_default=True, status="default",
        description="Native HDF reader; the platform default with h5py fallback (unchanged).",
        version_probe=_hdf_version_probe)
    _REGISTRY["fast-map"] = EngineSpec(
        name="fast-map", family="map", status="optional",
        description="Rust mapping engine behind explicit RasFim calls (unchanged).")
    _REGISTRY["fast-dss"] = EngineSpec(
        name="fast-dss", family="dss", status="default",
        description=("Native DSS backend; RasDss.backend='auto' uses it when it is installed and "
                     "ready, otherwise Java. RasDss.get_backend() returns the backend in use."))
    _REGISTRY["fast-preprocess"] = EngineSpec(
        name="fast-preprocess", family="preprocess", status="optional",
        description=("Released, opt-in Rust geometry preprocessor behind GeomPreprocessor and "
                     "compute_plan(preprocess_engine=); native stays the default. Qualify with "
                     "GeomPreprocessor.validate_rust_equivalence (not registered here)."))
    _REGISTRY["fast-unsteady"] = EngineSpec(
        name="fast-unsteady", family="unsteady", status="experimental",
        description=("Experimental Rust unsteady solver behind compute_plan(engine='rust'); native "
                     "stays the default. Compare with RasValidate.compare_engines (not registered here)."))


# ---------------------------------------------------------------------------
# Approval store
# ---------------------------------------------------------------------------

def _store_path(project_folder: Path) -> Path:
    return Path(project_folder) / APPROVALS_DIR / APPROVALS_FILE


def _read_store(project_folder: Path) -> Dict[str, Any]:
    path = _store_path(project_folder)
    if not path.is_file():
        return {"schema": APPROVALS_SCHEMA, "approvals": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable approval store {path}: {exc}") from exc
    _validate_store(data, path)
    return data


def _validate_store(data: Any, path: Path) -> None:
    """Raise ``ValueError`` unless ``data`` is a well-formed approval store.

    Every field the lookups use must have its documented type, so a malformed
    record can never raise later (and ``auto`` falls back to native) and can
    never be written back. An empty ``fingerprints`` map is well formed; it
    reads as an invalid approval.
    """
    def bad(reason: str) -> ValueError:
        return ValueError(f"approval store {path} is not {APPROVALS_SCHEMA}: {reason}")

    if not isinstance(data, dict) or data.get("schema") != APPROVALS_SCHEMA:
        raise bad("wrong root or schema")
    records = data.get("approvals")
    if not isinstance(records, list):
        raise bad("approvals is not an array")
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise bad(f"record {index} is not an object")
        for key in ("engine", "scope"):
            if not isinstance(record.get(key), str):
                raise bad(f"record {index} {key} is not a string")
        for key in ("project_file", "engine_version", "engine_git_commit", "engine_executable_sha256"):
            if record.get(key) is not None and not isinstance(record[key], str):
                raise bad(f"record {index} {key} is not a string")
        for key in ("config", "fingerprints"):
            if not isinstance(record.get(key, {}), dict):
                raise bad(f"record {index} {key} is not an object")
        for name, value in (record.get("fingerprints") or {}).items():
            if not isinstance(value, dict) or not (value.get("sha256") is None
                                                   or isinstance(value.get("sha256"), str)):
                raise bad(f"record {index} fingerprint {name} is malformed")
        if record.get("reference") is not None and not isinstance(record["reference"], dict):
            raise bad(f"record {index} reference is not an object")


@contextmanager
def _store_lock(project_folder: Path, timeout: float = 60.0):
    """Hold an OS advisory lock on the approval store for a read-modify-write.

    ``approve`` and ``revoke`` both take this lock, so neither can write back a
    stale snapshot over the other's change. The lock file is never unlinked:
    another process may already hold a descriptor to it (same pattern as
    ``_container_compute._acquire_job_lock``).
    """
    path = Path(project_folder) / APPROVALS_DIR / "engine_approvals.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    try:
        if path.stat().st_size == 0:
            stream.write(b"\x00")
            stream.flush()
        deadline = time.monotonic() + timeout
        while True:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"approval store is locked by another process: {path}")
                time.sleep(0.05)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def _project_identity(project) -> tuple:
    """``(folder, prj name or None)`` for an approval lookup.

    A ``RasPrj`` or ``.prj`` path names its project. A folder names one only when
    it holds exactly one ``.prj``; otherwise the identity is ``None`` (folder-wide
    listing, never enough for ``auto``).
    """
    folder = _project_folder(project)
    if hasattr(project, "prj_file") and getattr(project, "prj_file", None):
        return folder, Path(project.prj_file).name
    if project is None:
        from .RasPrj import ras as global_ras
        return folder, Path(global_ras.prj_file).name
    path = Path(project)
    if path.is_file() and path.suffix.lower() == ".prj":
        return folder, path.name
    prjs = [p for p in folder.glob("*.prj") if p.is_file()]
    return folder, (prjs[0].name if len(prjs) == 1 else None)


def _same_project_file(folder: Path, a: Optional[str], b: Optional[str]) -> bool:
    """Whether two ``.prj`` names in ``folder`` identify the same project file.

    Exact names match. Names that differ only in case match only when the
    filesystem resolves both to one file (case-insensitive volumes); on a
    case-sensitive filesystem ``Model.prj`` and ``model.prj`` stay separate.
    """
    if not a or not b:
        return False
    a, b = Path(str(a)).name, Path(str(b)).name
    if a == b:
        return True
    if a.lower() != b.lower():
        return False
    first, second = Path(folder) / a, Path(folder) / b
    try:
        return first.exists() and second.exists() and os.path.samefile(first, second)
    except OSError:
        return False


def _write_store(project_folder: Path, data: Dict[str, Any]) -> Path:
    path = _store_path(project_folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".engine_approvals.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def _project_folder(project) -> Path:
    if project is None:
        from .RasPrj import ras as global_ras
        global_ras.check_initialized()
        return Path(global_ras.project_folder).resolve()
    if hasattr(project, "project_folder"):
        project.check_initialized()
        return Path(project.project_folder).resolve()
    path = Path(project)
    if path.is_file() and path.suffix.lower() == ".prj":
        return path.parent.resolve()
    if not path.is_dir():
        raise FileNotFoundError(f"project folder not found: {path}")
    return path.resolve()


def _project_ref(folder: Path, project_file: Optional[str]) -> Path:
    """The ``.prj`` that owns an approval when recorded, else the folder."""
    if project_file:
        candidate = Path(folder) / Path(project_file).name
        if candidate.is_file():
            return candidate
    return Path(folder)


def _version_label(value: Any) -> str:
    """A HEC-RAS version label without any local path (``7.0.1`` from ``.../7.0.1/Ras.exe``)."""
    text = str(value)
    if "/" in text or "\\" in text:
        # Parse by the path's own syntax, not the host's: a Windows Ras.exe path
        # recorded on Windows must give the same label when read on Linux.
        from pathlib import PurePosixPath, PureWindowsPath

        path = PureWindowsPath(text) if "\\" in text or re.match(r"^[A-Za-z]:", text) else PurePosixPath(text)
        parent = path.parent.name if path.suffix.lower() == ".exe" else path.name
        match = re.search(r"\d+(?:\.\d+)*(?:\s*Beta\s*\d+)?", parent)
        return match.group(0) if match else "unknown"
    return text


def _scope_of(engine: str, scope) -> str:
    if scope is None:
        raise ValueError("scope is required")
    spec = _REGISTRY.get(engine)
    if spec is not None and spec.family == "mesh":
        from .geom.GeomMeshEngine import _geometry_suffix
        return _geometry_suffix(scope)
    return str(scope)


# ---------------------------------------------------------------------------
# Mesh comparison
# ---------------------------------------------------------------------------

def _area_names(hdf) -> List[str]:
    if "Geometry/2D Flow Areas/Attributes" not in hdf:
        return []
    names = hdf["Geometry/2D Flow Areas/Attributes"]["Name"]
    return [n.decode("utf-8", "replace").strip() if isinstance(n, bytes) else str(n).strip()
            for n in names]


def _cell_count(hdf, area: str) -> Optional[int]:
    if "Geometry/2D Flow Areas/Attributes" not in hdf:
        return None
    attrs = hdf["Geometry/2D Flow Areas/Attributes"][()]
    for row in attrs:
        name = row["Name"]
        name = name.decode("utf-8", "replace").strip() if isinstance(name, bytes) else str(name).strip()
        if name == area and "Cell Count" in attrs.dtype.names:
            return int(row["Cell Count"])
    return None


def _compare_arrays(reference: np.ndarray, candidate: np.ndarray) -> Dict[str, Any]:
    row = {
        "reference_shape": str(tuple(reference.shape)),
        "candidate_shape": str(tuple(candidate.shape)),
        "reference_dtype": str(reference.dtype),
        "candidate_dtype": str(candidate.dtype),
        "differing_elements": None,
        "differing_rows": None,
        "first_differing_row": None,
        "max_abs_difference": None,
    }
    if reference.shape != candidate.shape:
        row["status"] = "shape_mismatch"
        return row
    if reference.dtype != candidate.dtype:
        row["status"] = "dtype_mismatch"
        return row
    if reference.tobytes() == candidate.tobytes():
        row.update(status="identical", differing_elements=0, differing_rows=0)
        return row
    width = reference.dtype.itemsize
    bits_r = np.ascontiguousarray(reference).view(f"u{width}") if width in (1, 2, 4, 8) else None
    bits_c = np.ascontiguousarray(candidate).view(f"u{width}") if width in (1, 2, 4, 8) else None
    if bits_r is None:
        row["status"] = "value_mismatch"
        return row
    differs = bits_r != bits_c
    per_row = differs.reshape(differs.shape[0], -1).any(axis=1) if differs.ndim > 1 else differs
    rows = np.flatnonzero(per_row)
    row.update(status="value_mismatch", differing_elements=int(differs.sum()),
               differing_rows=int(rows.size),
               first_differing_row=int(rows[0]) if rows.size else None)
    if np.issubdtype(reference.dtype, np.number):
        with np.errstate(invalid="ignore", over="ignore"):
            delta = np.abs(reference.astype(np.float64) - candidate.astype(np.float64))
        finite = delta[np.isfinite(delta)]
        row["max_abs_difference"] = float(finite.max()) if finite.size else None
    return row


def _manifest_checks(manifest: Optional[Dict[str, Any]], hashes: Dict[str, bool],
                     profile: str) -> Dict[str, Any]:
    if manifest is None:
        return {"manifest": {"passed": False, "detail": "no run manifest"}}
    from .geom._fast_mesh_engine import MANIFEST_SCHEMA

    areas = manifest.get("areas") if isinstance(manifest.get("areas"), list) else []
    validations = [a.get("validation") for a in areas if isinstance(a, dict)]
    codes = sorted({str(c) for v in validations if isinstance(v, dict)
                    for c in (v.get("codes") if isinstance(v.get("codes"), list) else [])})
    raw_reasons = manifest.get("equivalence_reasons")
    reasons = [str(r) for r in raw_reasons] if isinstance(raw_reasons, list) else []
    return {
        "manifest_schema": {"passed": manifest.get("schema") == MANIFEST_SCHEMA,
                            "value": manifest.get("schema")},
        "validation_passed": {"passed": manifest.get("validation_passed") is True,
                              "codes": codes},
        "official_equivalent": {"passed": manifest.get("official_equivalent") is True,
                                "label": manifest.get("label"), "reasons": reasons},
        "profile": {"passed": manifest.get("profile") == profile, "value": manifest.get("profile")},
        "output_hashes": {"passed": bool(hashes) and all(hashes.values()), "files": hashes},
        # Informational: engine warnings (for example a projection note) do not
        # by themselves block equivalence, which the table comparison decides.
        "warnings": {"count": len(manifest.get("warnings") or [])},
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

class RasEngineQualification:
    """Qualify, approve and resolve experimental engines per project.

    All methods are static; do not instantiate this class.

    The native engine stays the default. An experimental engine runs by
    default for a project only with a saved approval whose input fingerprints
    and engine version still match. Run the validation API on your project
    before relying on a Rust engine; file an issue or PR for any gap it finds,
    and keep private project data out.
    """

    MESH_TABLES = MESH_TABLES
    APPROVALS_DIR = APPROVALS_DIR
    APPROVALS_FILE = APPROVALS_FILE

    # -- registry ---------------------------------------------------------

    @staticmethod
    @log_call
    def register_engine(spec: EngineSpec, replace: bool = False) -> EngineSpec:
        """Register an engine and its equivalence check (extension point).

        Args:
            spec: Engine registration. ``validator`` and ``fingerprint`` make
                approvals possible; without them the engine can only be the
                platform default or run by explicit request.
            replace: Allow replacing an existing registration.

        Returns:
            EngineSpec: The registered spec.
        """
        if spec.family not in NATIVE_ENGINES:
            raise ValueError(f"family must be one of {sorted(NATIVE_ENGINES)}, got {spec.family!r}")
        if spec.name in _REGISTRY and not replace:
            raise ValueError(f"engine {spec.name!r} is already registered")
        _REGISTRY[spec.name] = spec
        return spec

    @staticmethod
    @log_call
    def unregister_engine(name: str) -> None:
        """Remove a registration added with :meth:`register_engine`. Built-ins are re-registered on reset."""
        _REGISTRY.pop(name, None)
        if name in ("fast-mesh", "fast-hdf", "fast-map", "fast-dss", "fast-preprocess", "fast-unsteady"):
            _register_builtin()

    @staticmethod
    @log_call
    def registered_engines() -> pd.DataFrame:
        """List registered engines (schema ``engine_registry``).

        Returns:
            pd.DataFrame: ``engine``, ``family``, ``platform_default``, ``status``,
            ``has_equivalence_check``, ``description``.
        """
        return pd.DataFrame([
            {"engine": s.name, "family": s.family, "platform_default": s.platform_default,
             "status": s.status, "has_equivalence_check": s.validator is not None,
             "description": s.description}
            for s in _REGISTRY.values()
        ], columns=["engine", "family", "platform_default", "status",
                    "has_equivalence_check", "description"])

    @staticmethod
    @log_call
    def validate(engine: str, project: Optional[Union[str, Path, Any]] = None, **kwargs) -> EngineQualificationReport:
        """Run the registered equivalence check for ``engine``.

        Raises:
            KeyError: Unknown engine.
            NotImplementedError: The engine has no equivalence check yet.
        """
        spec = _REGISTRY.get(engine)
        if spec is None:
            raise KeyError(f"unknown engine {engine!r}; registered: {sorted(_REGISTRY)}")
        if spec.validator is None:
            raise NotImplementedError(
                f"{engine} has no per-project equivalence check in RAS Commander yet "
                f"(status {spec.status}). Register one with RasEngineQualification.register_engine. "
                "Its existing behaviour is unchanged.")
        return spec.validator(project, **kwargs)

    # -- mesh validation --------------------------------------------------

    @staticmethod
    @log_call
    def compare_mesh_tables(reference_hdf: Union[str, Path],
                            candidate_hdf: Union[str, Path]) -> pd.DataFrame:
        """Compare the 15 mesh tables of every 2D area in two geometry HDF files.

        Comparison is exact: same shape, same dtype, same bytes (``-0.0`` and
        ``0.0`` differ). Only counts and indices are reported, never values.

        Args:
            reference_hdf: Native HEC-RAS geometry HDF (the reference).
            candidate_hdf: Candidate geometry HDF (for example fast-mesh's).

        Returns:
            pd.DataFrame: One row per area and table (schema ``engine_mesh_qualification``).
        """
        import h5py

        rows = []
        with h5py.File(reference_hdf, "r") as ref, h5py.File(candidate_hdf, "r") as cand:
            ref_areas, cand_areas = _area_names(ref), _area_names(cand)
            ordered = ref_areas + [a for a in cand_areas if a not in ref_areas]
            for area in ordered:
                for table in MESH_TABLES:
                    key = f"Geometry/2D Flow Areas/{area}/{table}"
                    row = {"area": area, "table": table}
                    in_ref, in_cand = key in ref, key in cand
                    if not in_ref or not in_cand:
                        row.update(status="missing_reference" if not in_ref else "missing_candidate")
                        for col in ("reference_shape", "candidate_shape", "reference_dtype",
                                    "candidate_dtype", "differing_elements", "differing_rows",
                                    "first_differing_row", "max_abs_difference"):
                            row[col] = None
                    else:
                        row.update(_compare_arrays(ref[key][()], cand[key][()]))
                    rows.append(row)
        columns = ["area", "table", "status", "reference_shape", "candidate_shape",
                   "reference_dtype", "candidate_dtype", "differing_elements",
                   "differing_rows", "first_differing_row", "max_abs_difference"]
        return pd.DataFrame(rows, columns=columns)

    @staticmethod
    @log_call
    def validate_mesh(
        project: Optional[Union[str, Path, Any]] = None,
        geometry: Union[str, int, Path] = None,
        profile: str = "hec701-exact",
        repair: bool = False,
        seeds: str = "stored",
        plan: Optional[Union[str, int]] = None,
        hecras_version: str = "7.0.1",
        workspace: Optional[Union[str, Path]] = None,
        keep_projects: bool = False,
        engine_path: Optional[Union[str, Path]] = None,
        timeout: Optional[float] = None,
        write_gap_report: bool = True,
        ras_object: Optional[Any] = None,
    ) -> EngineQualificationReport:
        """Prove (or disprove) that fast-mesh reproduces HEC-RAS's mesh for one geometry.

        Run this on your own project before relying on the experimental
        fast-mesh engine. The source project is never modified:

        1. The native reference is built on a staged copy: HEC-RAS
           ``hecras_version`` geometry preprocessing through
           ``GeomPreprocessor.run_geometry_preprocessor`` (after
           ``GeomMesh.generate_all`` when ``seeds="generated"``).
        2. fast-mesh meshes another copy (``mesh --out-dir``) from the source
           geometry text and source geometry HDF.
        3. The 15 mesh tables of every 2D area are compared byte for byte, and
           the run manifest is checked (schema, validation, profile and label,
           ``official_equivalent``, output hashes, warnings).
        4. The source tree fingerprint is checked before and after.

        When the result is not equivalent and the native reference succeeded,
        a gap report (markdown and JSON, no project data) is written to the
        workspace. Nothing is posted. When it is equivalent, call
        ``report.approve()`` to let ``engine="auto"`` use fast-mesh for this
        geometry and these settings.

        Args:
            project: ``RasPrj``, project folder or ``.prj`` (default: ``ras_object``).
            geometry: Geometry number, ``"gNN"`` or ``.g##`` path.
            profile: Must be ``"hec701-exact"``; RAS2025 has no native reference here.
            repair: fast-mesh ``--repair`` (and native ``GeomMesh.generate_all`` repair).
            seeds: ``"stored"`` (default) or ``"generated"``.
            plan: Plan for native preprocessing (default: first plan using the geometry).
            hecras_version: Reference HEC-RAS version (default ``"7.0.1"``).
            workspace: Folder for staged copies and reports (default: a new temp folder).
                Keep it short; HEC-RAS needs short paths.
            keep_projects: Keep the two meshed project copies after comparison.
            engine_path: Explicit fast-mesh executable.
            timeout: Optional seconds allowed for each engine run. ``None``
                (default) sets no time limit.
            write_gap_report: Write the gap-report bundle on non-equivalence.
            ras_object: Optional ``RasPrj`` for the source project.

        Returns:
            EngineQualificationReport: ``status`` is ``equivalent``,
            ``not_equivalent``, ``fast_mesh_failed``, ``comparison_failed`` (an
            output could not be compared), ``native_reference_failed``, or
            ``reference_not_qualifying`` (the reference was not HEC-RAS 7.0.1, which
            ``hec701-exact`` requires), or ``engine_changed`` (the fast-mesh
            executable resolved at the start is not the build that produced the
            candidate). Only ``equivalent`` can be approved.
        """
        from .geom import _fast_mesh_engine as engine
        from .geom.GeomMeshEngine import GeomMeshEngine, _geometry_suffix, resolve_project_files
        from .RasQualification import RasQualification

        if profile not in engine.QUALIFIABLE_PROFILES:
            raise NotImplementedError(
                f"profile {profile!r} cannot be qualified through RAS Commander: there is no "
                "native reference for it. Only 'hec701-exact' (HEC-RAS 7.0.1) is qualifiable.")
        if seeds not in engine.SEED_SOURCES:
            raise ValueError(f"seeds must be one of {engine.SEED_SOURCES}, got {seeds!r}")
        files = resolve_project_files(project if project is not None else ras_object, geometry,
                                      ras_object)
        source = files["project_folder"]
        scope = _geometry_suffix(files["geometry_file"])
        config = {"profile": profile, "repair": bool(repair), "seeds": seeds}
        if workspace is not None:
            requested = Path(workspace).absolute().resolve()
            if requested == source or source in requested.parents:
                raise ValueError(f"workspace must be outside the source project: {requested}")
        # Resolve the engine once and pin that executable for the whole validation,
        # so the report can only credit the build that produced the candidate.
        resolved_engine = engine.engine_info(engine_path)
        pinned_executable = resolved_engine["executable"]
        identity = {k: resolved_engine[k] for k in _IDENTITY_KEYS}
        before = RasQualification.project_tree_fingerprint(source)
        fingerprints = _mesh_fingerprint(files["project_file"], scope)
        if workspace is None:
            work = Path(tempfile.mkdtemp(prefix="rasq-mesh-"))
        else:
            requested.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix=f"mesh-{scope}-", dir=requested))
        logger.info("Validating fast-mesh %s (%s, seeds %s, repair %s) against HEC-RAS %s for %s",
                    identity["version"], profile, seeds, repair, _version_label(hecras_version), scope)
        report = EngineQualificationReport(
            engine="fast-mesh", family="mesh", scope=scope, config=config,
            project_folder=str(source), project_file=files["project_file"].name,
            equivalent=False, status="running",
            engine_identity=identity,
            reference={"hecras_version": _version_label(hecras_version), "method":
                       "GeomPreprocessor.run_geometry_preprocessor", "plan": None},
            fingerprints=fingerprints, workspace=str(work), created_utc=_utc_now(),
            ras_commander_version=_ras_commander_version())

        native_dir = work / "native" / source.name
        fast_dir = work / "fast-mesh" / source.name
        native = fast = None
        try:
            try:
                native = GeomMeshEngine.build_mesh(
                    files["geometry_file"], native_dir, engine="native", seeds=seeds, repair=repair,
                    plan=plan, hecras_version=hecras_version, timeout=timeout,
                    project=files["project_file"])
                report.reference["plan"] = native.engine_details.get("plan")
                report.reference["hecras_version_resolved"] = native.engine_version
            except Exception as exc:  # native failure is not an engine gap
                report.status = "native_reference_failed"
                report.checks["native_reference"] = {"passed": False, "error": type(exc).__name__,
                                                     "detail": str(exc)[:2000]}
                logger.error("Native reference failed; fast-mesh not judged: %s", exc)
            if native is not None:
                report.checks["native_reference"] = {"passed": True}
                # hec701-exact claims HEC-RAS 7.0.1 equivalence, so only a 7.0.1
                # reference can qualify it (the resolved install's version folder).
                resolved = str(native.engine_version)
                report.checks["reference_version"] = {
                    "passed": resolved == REFERENCE_VERSIONS[profile],
                    "required": REFERENCE_VERSIONS[profile], "value": _version_label(resolved)}
                if not report.checks["reference_version"]["passed"]:
                    report.status = "reference_not_qualifying"
                try:
                    fast = GeomMeshEngine.build_mesh(
                        files["geometry_file"], fast_dir, engine="fast-mesh", profile=profile,
                        seeds=seeds, repair=repair, engine_path=pinned_executable, timeout=timeout,
                        project=files["project_file"])
                    report.checks["fast_mesh_run"] = {"passed": True}
                    built = {k: fast.engine_details.get(k) for k in _IDENTITY_KEYS}
                    changed = sorted(k for k in _IDENTITY_KEYS if built[k] != identity[k])
                    report.checks["engine_identity"] = {"passed": not changed, "changed": changed}
                    if changed:
                        if report.status == "running":
                            report.status = "engine_changed"
                        logger.error("The fast-mesh executable changed during validation (%s); "
                                     "the result is not credited to either build.", ", ".join(changed))
                except engine.FastMeshEngineError as exc:
                    if report.status == "running":
                        report.status = "fast_mesh_failed"
                    report.checks["fast_mesh_run"] = {"passed": False, "code": exc.code,
                                                      "area": exc.area, "detail": exc.message[:2000]}
                if fast is not None:
                    try:
                        report.tables = RasEngineQualification.compare_mesh_tables(
                            native.geometry_hdf, fast.geometry_hdf)
                        hashes = engine.verify_outputs(fast.manifest, fast.project_folder, expected={
                            "geometry_hdf": fast.geometry_hdf.name,
                            "geometry_text": fast.geometry_file.name})
                        report.checks.update(_manifest_checks(fast.manifest, hashes, profile))
                        import h5py
                        with h5py.File(native.geometry_hdf, "r") as ref:
                            report.areas = [{"name": a, "real_cells": _cell_count(ref, a)}
                                            for a in _area_names(ref)]
                        tables_ok = not report.tables.empty and bool(
                            (report.tables["status"] == "identical").all())
                        report.checks["mesh_tables"] = {
                            "passed": tables_ok,
                            "identical": int((report.tables["status"] == "identical").sum()),
                            "compared": int(len(report.tables))}
                    except Exception as exc:  # unreadable/unsupported HDF: not equivalent
                        if report.status == "running":
                            report.status = "comparison_failed"
                        report.checks["mesh_comparison"] = {
                            "passed": False, "error": type(exc).__name__, "detail": str(exc)[:2000]}
                        logger.error("Mesh comparison failed; reported as not equivalent: %s", exc)
            if report.tables.empty and "table" not in report.tables:
                report.tables = pd.DataFrame(columns=["area", "table", "status"])
        finally:
            # Always check the source and clean up, whatever failed above.
            after = RasQualification.project_tree_fingerprint(source)
            report.source_unchanged = before == after
            report.checks["source_unchanged"] = {"passed": report.source_unchanged}
            if not keep_projects:
                for folder in (work / "native", work / "fast-mesh"):
                    shutil.rmtree(folder, ignore_errors=True)
        if report.status == "running":
            report.equivalent = all(v.get("passed") for v in report.checks.values()
                                    if isinstance(v, dict) and "passed" in v)
            report.status = "equivalent" if report.equivalent else "not_equivalent"
        else:
            report.equivalent = False
        if (not report.equivalent and write_gap_report
                and report.status not in ("native_reference_failed", "reference_not_qualifying",
                                          "engine_changed")):
            report.gap_report = RasEngineQualification.write_gap_report(report, work / "gap-report")
        report_path = work / "qualification_report.json"
        report.report_path = str(report_path)
        report_path.write_text(json.dumps(report.to_dict(), indent=2, default=str) + "\n",
                               encoding="utf-8")
        summary = report.summary()
        logger.info("fast-mesh qualification for %s: %s (%d/%d tables identical)", scope,
                    report.status, summary["tables_identical"], summary["tables_compared"])
        if report.equivalent:
            logger.info("Equivalent. Call report.approve() to let engine='auto' use fast-mesh "
                        "for %s with these settings.", scope)
        elif report.gap_report:
            logger.warning("Not equivalent. Review the gap report at %s and file an issue or PR "
                           "(nothing was posted; keep private data out).",
                           report.gap_report.get("markdown"))
        return report

    # -- approvals --------------------------------------------------------

    @staticmethod
    @log_call
    def approve(report: EngineQualificationReport, user: Optional[str] = None,
                note: Optional[str] = None,
                engine_path: Optional[Union[str, Path]] = None) -> EngineApprovalStatus:
        """Save an approval from a fully equivalent qualification report.

        Writes ``<project>/.ras-commander/engine_approvals.json`` (the only
        write this module makes to a project). The inputs and the installed
        engine must still match the report.

        Args:
            report: Report from :meth:`validate_mesh` (or another registered check).
            user: Recorded approver (default: the signed-in user name).
            note: Optional free-text note.
            engine_path: Explicit engine executable for the version check.

        Returns:
            EngineApprovalStatus: The saved record, valid.

        Raises:
            ValueError: The report is not equivalent, or the inputs or engine changed.
        """
        if not report.equivalent:
            raise ValueError(f"cannot approve: report status is {report.status!r}, not equivalent")
        spec = _REGISTRY.get(report.engine)
        if spec is None or spec.fingerprint is None or spec.version_probe is None:
            raise ValueError(f"engine {report.engine!r} has no registered fingerprint and version probe")
        folder = Path(report.project_folder)
        current = spec.fingerprint(_project_ref(folder, report.project_file), report.scope)
        if current != report.fingerprints:
            changed = sorted(k for k in set(current) | set(report.fingerprints)
                             if current.get(k) != report.fingerprints.get(k))
            raise ValueError(f"cannot approve: inputs changed since validation: {changed}")
        identity = spec.version_probe(engine_path)
        for key in ("version", "git_commit", "executable_sha256"):
            if identity.get(key) != report.engine_identity.get(key):
                raise ValueError(f"cannot approve: engine {key} changed since validation "
                                 f"({report.engine_identity.get(key)} -> {identity.get(key)})")
        if not report.project_file:
            raise ValueError("cannot approve: the report does not name its project file")
        config = _normalize_config(report.config)
        record = {
            "id": _record_id(report.engine, report.scope, config, report.project_file),
            "engine": report.engine,
            "family": report.family,
            "scope": report.scope,
            "project_file": report.project_file,
            "config": config,
            "engine_version": identity.get("version"),
            "engine_git_commit": identity.get("git_commit"),
            "engine_executable_sha256": identity.get("executable_sha256"),
            "fingerprints": report.fingerprints,
            "reference": report.reference,
            "approved_utc": _utc_now(),
            "approved_by": user or getpass.getuser(),
            "ras_commander_version": _ras_commander_version(),
            "report_summary": report.summary(),
            "validated_utc": report.created_utc,
            "note": note,
        }
        with _store_lock(folder):
            data = _read_store(folder)
            data["approvals"] = [r for r in data["approvals"] if not (
                r.get("engine") == record["engine"] and r.get("scope") == record["scope"]
                and r.get("config") == record["config"]
                and _same_project_file(folder, r.get("project_file"), record["project_file"]))] + [record]
            _validate_store(data, _store_path(folder))
            path = _write_store(folder, data)
        logger.info("Saved %s approval for %s (%s) in %s", report.engine, report.scope,
                    record["id"], path.name)
        return EngineApprovalStatus(engine=report.engine, scope=report.scope, config=config,
                                    valid=True, reasons=[], record=record)

    @staticmethod
    @log_call
    def status(project: Optional[Union[str, Path, Any]] = None, engine: str = "fast-mesh",
               scope: Optional[Union[str, int, Path]] = None,
               config: Optional[Mapping[str, Any]] = None,
               engine_path: Optional[Union[str, Path]] = None) -> List[EngineApprovalStatus]:
        """Check saved approvals against the current inputs and installed engine.

        Approvals belong to one project file. A ``RasPrj``, a ``.prj`` path or a
        folder with a single ``.prj`` returns only that project's records; a
        folder holding several projects returns every project's records.

        Args:
            project: ``RasPrj``, project folder or ``.prj`` (default: global ``ras``).
            engine: Engine name.
            scope: Limit to one scope (for fast-mesh, the geometry: ``"02"``, ``"g02"``).
            config: Limit to records with exactly this configuration
                (for fast-mesh: ``profile``, ``repair``, ``seeds``).
            engine_path: Explicit engine executable for the version check.

        Returns:
            list[EngineApprovalStatus]: One entry per matching record, with
            ``valid`` and every reason it is not.
        """
        folder, prj_name = _project_identity(project)
        spec = _REGISTRY.get(engine)
        wanted_scope = _scope_of(engine, scope) if scope is not None else None
        wanted_config = _normalize_config(config) if config is not None else None
        records = [r for r in _read_store(folder)["approvals"] if r.get("engine") == engine
                   and (prj_name is None or _same_project_file(folder, r.get("project_file"), prj_name))
                   and (wanted_scope is None or r.get("scope") == wanted_scope)
                   and (wanted_config is None or r.get("config") == wanted_config)]
        identity: Optional[Dict[str, Any]] = None
        identity_error: Optional[str] = None
        if records and spec is not None and spec.version_probe is not None:
            try:
                identity = spec.version_probe(engine_path)
            except Exception as exc:
                identity_error = f"engine unavailable: {type(exc).__name__}"
        results = []
        for record in records:
            reasons: List[str] = []
            if spec is None or spec.fingerprint is None:
                reasons.append(f"engine {engine!r} is not registered with a fingerprint")
            else:
                saved_prints = record.get("fingerprints") or {}
                try:
                    current = spec.fingerprint(_project_ref(folder, record.get("project_file")),
                                               record["scope"])
                except (OSError, ValueError) as exc:
                    current = {}
                    reasons.append(f"inputs unavailable: {exc}")
                if not saved_prints:
                    reasons.append("no input fingerprints recorded")
                for key in sorted(set(current) - set(saved_prints)):
                    reasons.append(f"{key} not fingerprinted in the approval")
                for key, saved in sorted(saved_prints.items()):
                    now = current.get(key)
                    if now is None and current:
                        reasons.append(f"{key} no longer tracked")
                    elif now is not None and now.get("sha256") != saved.get("sha256"):
                        reasons.append(f"{key} changed" if now.get("sha256") else f"{key} missing")
            if spec is None or spec.version_probe is None:
                # Matching inputs alone never validate an approval: the engine's
                # identity must be checkable too.
                reasons.append(f"engine {engine!r} registration cannot check engine identity "
                               "(no version probe)")
            elif identity_error:
                reasons.append(identity_error)
            elif identity is not None:
                if identity.get("version") != record.get("engine_version"):
                    reasons.append(f"engine version changed ({record.get('engine_version')} -> "
                                   f"{identity.get('version')})")
                if identity.get("git_commit") != record.get("engine_git_commit"):
                    reasons.append("engine commit changed")
                if identity.get("executable_sha256") != record.get("engine_executable_sha256"):
                    reasons.append("engine executable changed")
            results.append(EngineApprovalStatus(engine=engine, scope=record["scope"],
                                                config=record.get("config") or {},
                                                valid=not reasons, reasons=reasons, record=record))
        return results

    @staticmethod
    @log_call
    def list_approvals(project: Optional[Union[str, Path, Any]] = None,
                       engine_path: Optional[Union[str, Path]] = None) -> pd.DataFrame:
        """List every saved approval with its current validity (schema ``engine_approvals``).

        Returns:
            pd.DataFrame: One row per record.
        """
        folder = _project_folder(project)
        engines = sorted({r.get("engine") for r in _read_store(folder)["approvals"]})
        rows = []
        for name in engines:
            for st in RasEngineQualification.status(folder, engine=name, engine_path=engine_path):
                rec = st.record or {}
                rows.append({
                    "engine": st.engine, "family": rec.get("family"), "scope": st.scope,
                    "config": json.dumps(st.config, sort_keys=True),
                    "engine_version": rec.get("engine_version"),
                    "hecras_version": (rec.get("reference") or {}).get("hecras_version"),
                    "approved_utc": rec.get("approved_utc"), "approved_by": rec.get("approved_by"),
                    "valid": st.valid, "reasons": "; ".join(st.reasons),
                })
        return pd.DataFrame(rows, columns=["engine", "family", "scope", "config", "engine_version",
                                           "hecras_version", "approved_utc", "approved_by",
                                           "valid", "reasons"])

    @staticmethod
    @log_call
    def revoke(project: Optional[Union[str, Path, Any]] = None, engine: str = "fast-mesh",
               scope: Optional[Union[str, int, Path]] = None,
               config: Optional[Mapping[str, Any]] = None) -> int:
        """Remove saved approvals; the project reverts to the native engine for them.

        Args:
            project: ``RasPrj``, project folder or ``.prj``.
            engine: Engine name.
            scope: Limit to one scope (default: every scope of ``engine``).
            config: Limit to exactly this configuration.

        Returns:
            int: Number of records removed.
        """
        folder, prj_name = _project_identity(project)
        if not _store_path(folder).is_file():
            return 0
        wanted_scope = _scope_of(engine, scope) if scope is not None else None
        wanted_config = _normalize_config(config) if config is not None else None
        with _store_lock(folder):
            data = _read_store(folder)
            keep = [r for r in data["approvals"] if not (
                r.get("engine") == engine
                and (prj_name is None or _same_project_file(folder, r.get("project_file"), prj_name))
                and (wanted_scope is None or r.get("scope") == wanted_scope)
                and (wanted_config is None or r.get("config") == wanted_config))]
            removed = len(data["approvals"]) - len(keep)
            if removed:
                data["approvals"] = keep
                _write_store(folder, data)
        if removed:
            logger.info("Revoked %d %s approval(s)", removed, engine)
        return removed

    @staticmethod
    @log_call
    def resolve_engine(project: Union[str, Path, Any], family: str,
                       scope: Optional[Union[str, int, Path]] = None,
                       config: Optional[Mapping[str, Any]] = None,
                       engine_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        """Decide which engine runs by default for a family, scope and configuration.

        The platform default wins when the family has one. Otherwise the first
        registered engine with a valid approval runs; without one, the native
        engine runs. Only ``GeomMeshEngine.build_mesh(engine="auto")`` consults
        this today; the HDF, mapping and DSS paths are unchanged.

        Returns:
            dict: ``engine`` and ``reason``.
        """
        if family not in NATIVE_ENGINES:
            raise ValueError(f"family must be one of {sorted(NATIVE_ENGINES)}, got {family!r}")
        specs = [s for s in _REGISTRY.values() if s.family == family]
        if family == "dss":
            # RasDss decides its own default; report that decision, never change it.
            from .dss import _backend as dss_backend

            backend, reason = dss_backend.default_backend(announce=False)
            return {"engine": "fast-dss" if backend == "native" else backend,
                    "reason": f"RasDss automatic default: {reason}"}
        for spec in specs:
            if spec.platform_default:
                return {"engine": spec.name, "reason": "platform default"}
        native = NATIVE_ENGINES[family]
        if any(s.validator is not None and s.fingerprint is not None for s in specs):
            _, prj_name = _project_identity(project)
            if prj_name is None:
                return {"engine": native, "reason": "no single project file identified; approvals "
                                                    "apply only to the .prj they were made for"}
        reasons = []
        for spec in specs:
            if spec.validator is None or spec.fingerprint is None:
                continue
            try:
                statuses = RasEngineQualification.status(project, engine=spec.name, scope=scope,
                                                         config=config, engine_path=engine_path)
            except ValueError as exc:  # unreadable or malformed store: fail safe to native
                logger.warning("Approval store unusable; using the native engine: %s", exc)
                reasons.append(f"approval store unusable: {exc}")
                continue
            for st in statuses:
                if st.valid:
                    return {"engine": spec.name,
                            "reason": f"valid approval ({st.record.get('approved_utc')}, "
                                      f"{spec.name} {st.record.get('engine_version')})",
                            # The exact build the approval names; callers must run
                            # only this build (see GeomMeshEngine.build_mesh).
                            "approved_identity": {
                                "version": st.record.get("engine_version"),
                                "git_commit": st.record.get("engine_git_commit"),
                                "executable_sha256": st.record.get("engine_executable_sha256")}}
                reasons.append(f"{spec.name} approval invalid: {', '.join(st.reasons)}")
            if not statuses:
                reasons.append(f"no {spec.name} approval")
        native = NATIVE_ENGINES[family]
        return {"engine": native, "reason": "; ".join(reasons) or "no approvable engine registered"}

    # -- gap reports ------------------------------------------------------

    @staticmethod
    @log_call
    def write_gap_report(report: EngineQualificationReport, output_dir: Union[str, Path],
                         include_project_data: bool = False) -> Dict[str, str]:
        """Write a gap-report bundle (markdown and JSON) for a non-equivalent result.

        By default the bundle holds no project data: area names become
        ``area-1``, ``area-2``, ..., and no coordinates, values, paths, project
        names or user names are written. ``include_project_data=True`` adds
        area names and file names; review the bundle before sharing it.

        The bundle includes a pre-filled GitHub issue for the fast-mesh
        repository and guidance for preparing a PR. Nothing is posted.

        Args:
            report: A qualification report.
            output_dir: Folder for ``fast-mesh-gap-report.md`` and ``.json``.
            include_project_data: Opt in to area and file names.

        Returns:
            dict: ``markdown`` and ``json`` paths.
        """
        from .geom._fast_mesh_engine import ISSUES_URL, REPOSITORY_STATUS, REPOSITORY_URL

        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        aliases = {a["name"]: (a["name"] if include_project_data else f"area-{i}")
                   for i, a in enumerate(report.areas, 1)}
        tables = report.tables
        mismatches = []
        if not tables.empty and "status" in tables:
            for _, row in tables[tables["status"] != "identical"].iterrows():
                area = row.get("area")
                mismatches.append({
                    "area": aliases.get(area, area if include_project_data else "area-?"),
                    "table": row.get("table"),
                    "status": row.get("status"),
                    "reference_shape": row.get("reference_shape"),
                    "candidate_shape": row.get("candidate_shape"),
                    "differing_elements": _int_or_none(row.get("differing_elements")),
                    "differing_rows": _int_or_none(row.get("differing_rows")),
                    "first_differing_row": _int_or_none(row.get("first_differing_row")),
                })
        checks = {}
        for name, value in report.checks.items():
            if not isinstance(value, dict):
                continue
            entry = {"passed": value.get("passed")}
            for key in ("codes", "reasons"):
                if value.get(key):
                    entry[key] = [c for c in value[key] if _SAFE_CODE.match(str(c))]
            if "code" in value and _SAFE_CODE.match(str(value["code"])):
                entry["code"] = value["code"]
            if "count" in value:
                entry["count"] = value["count"]
            if include_project_data and value.get("detail"):
                entry["detail"] = value["detail"]
            checks[name] = entry
        identity = report.engine_identity
        environment = {
            "engine": report.engine,
            "engine_version": identity.get("version"),
            "engine_git_commit": identity.get("git_commit"),
            "profile": report.config.get("profile"),
            "seeds": report.config.get("seeds"),
            "repair": report.config.get("repair"),
            "reference": f"HEC-RAS {report.reference.get('hecras_version')} via "
                         f"{report.reference.get('method')}",
            "ras_commander_version": report.ras_commander_version,
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.machine()}",
        }
        area_cells = [{"area": aliases.get(a["name"]), "real_cells": a.get("real_cells")}
                      for a in report.areas]
        n_bad = len({(m["area"], m["table"]) for m in mismatches})
        title = (f"{report.config.get('profile')}: {report.status.replace('_', ' ')} vs HEC-RAS "
                 f"{report.reference.get('hecras_version')} ({n_bad} mesh table(s) differ, "
                 f"seeds {report.config.get('seeds')}, repair {report.config.get('repair')})")
        body = _issue_body(environment, report.summary(), mismatches, checks, area_cells,
                           include_project_data)
        bundle = {
            "schema": GAP_REPORT_SCHEMA,
            "created_utc": _utc_now(),
            "contains_project_data": bool(include_project_data),
            "status": report.status,
            "environment": environment,
            "summary": report.summary(),
            "areas": area_cells,
            "mismatching_tables": mismatches,
            "checks": checks,
            "issue": {"repository": REPOSITORY_URL, "new_issue_url": ISSUES_URL,
                      "repository_status": REPOSITORY_STATUS,
                      "title": title, "body": body},
            "posted": False,
        }
        json_path = out / f"{GAP_REPORT_STEM}.json"
        md_path = out / f"{GAP_REPORT_STEM}.md"
        json_path.write_text(json.dumps(bundle, indent=2, default=str) + "\n", encoding="utf-8")
        md_path.write_text(_gap_markdown(title, body, include_project_data), encoding="utf-8")
        logger.info("Wrote fast-mesh gap report (nothing posted): %s", md_path)
        return {"markdown": str(md_path), "json": str(json_path)}


def _int_or_none(value) -> Optional[int]:
    try:
        if value is None or (isinstance(value, float) and np.isnan(value)):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _issue_body(environment: Dict[str, Any], summary: Dict[str, Any], mismatches: List[Dict[str, Any]],
                checks: Dict[str, Any], area_cells: List[Dict[str, Any]], include_project_data: bool) -> str:
    lines = ["### Summary", "",
             f"RAS Commander's `RasEngineQualification.validate_mesh` found that fast-mesh does not "
             f"reproduce the HEC-RAS mesh for one geometry: {summary['tables_identical']} of "
             f"{summary['tables_compared']} mesh tables are byte-identical "
             f"({summary['areas']} area(s), {summary['real_cells']} real cells).", "",
             "### Environment", ""]
    lines += [f"- {k}: `{v}`" for k, v in environment.items()]
    lines += ["", "### Mismatching tables", ""]
    if mismatches:
        lines += ["| Area | Table | Status | Shapes (reference / fast-mesh) | Differing elements | Differing rows | First differing row |",
                  "|---|---|---|---|---|---|---|"]
        for m in mismatches:
            lines.append(f"| {m['area']} | {m['table']} | {m['status']} | {m['reference_shape']} / "
                         f"{m['candidate_shape']} | {m['differing_elements']} | {m['differing_rows']} | "
                         f"{m['first_differing_row']} |")
    else:
        lines.append("No table comparison was possible (see checks).")
    lines += ["", "### Checks", ""]
    for name, entry in checks.items():
        extra = ", ".join(f"{k}={v}" for k, v in entry.items() if k != "passed")
        state = {True: "pass", False: "FAIL"}.get(entry.get("passed"), "info")
        lines.append(f"- {name}: {state}" + (f" ({extra})" if extra else ""))
    lines += ["", "### Areas", ""]
    lines += [f"- {a['area']}: {a['real_cells']} real cells" for a in area_cells] or ["- (none)"]
    lines += ["", "### Reproduction", "",
              "1. Reproduce the gap on a public project (`RasExamples.extract_project(...)`) or cut the case "
              "down to one area with synthetic coordinates. Do not attach private model files.",
              "2. Re-run `RasEngineQualification.validate_mesh(project, geometry, profile=..., seeds=..., repair=...)` "
              "with the settings above and attach the new gap report.",
              "3. If you can, run fast-mesh's `legacy-compare` on a reference fixture exported from the "
              "HEC-RAS geometry HDF, and check the known-gaps register (`docs/known-gaps.md`).", "",
              "### Data",
              "",
              "This report contains no coordinates, values, paths or project names."
              if not include_project_data else
              "The reporter opted in to area and file names. Review before posting."]
    return "\n".join(lines) + "\n"


def _gap_markdown(title: str, body: str, include_project_data: bool) -> str:
    from .geom._fast_mesh_engine import ISSUES_URL, REPOSITORY_STATUS, REPOSITORY_URL

    return "\n".join([
        "# fast-mesh gap report", "",
        "Nothing has been posted. fast-mesh is an opt-in engine, independent of HEC and "
        "not official HEC software; the native HEC-RAS engine remains the default.", "",
        "## File an issue", "",
        f"Open {ISSUES_URL} and paste the title and body below. Search the existing issues "
        f"(label `known-gap`) at {REPOSITORY_URL}/issues first; add evidence to a matching issue "
        "instead of opening a duplicate.", "",
        f"Repository status: {REPOSITORY_STATUS}", "",
        f"**Title:** {title}", "",
        "**Body:**", "",
        body,
        "## Prepare a pull request", "",
        "1. Fork or branch the fast-mesh repository and add a failing conformance case built from a "
        "public or synthetic fixture (never private model data).",
        "2. Fix the mesher, run `cargo test --locked`, and show the case reaching 15/15 against the "
        "HEC-RAS reference tables.",
        "3. Link this report's summary in the PR. If the gap is in RAS Commander's wrapper rather than "
        "the engine, open the PR at https://github.com/gpt-cmdr/ras-commander instead.", "",
        "## Data in this bundle", "",
        ("Area names, file names and engine messages are included at the reporter's request. "
         "Review before sharing." if include_project_data else
         "Area names are replaced with `area-N`; no coordinates, values, paths, project names or "
         "user names are included. Re-run with `include_project_data=True` only if you are allowed "
         "to share them."), "",
    ])


_register_builtin()

__all__ = [
    "RasEngineQualification",
    "EngineSpec",
    "EngineQualificationReport",
    "MeshQualificationReport",
    "EngineApprovalStatus",
    "MESH_TABLES",
]
