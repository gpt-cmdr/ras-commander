"""Subprocess adapter for the opt-in ``ras-commander-fast-mesh`` engine.

fast-mesh is an independent Rust reimplementation of HEC-RAS 2D mesh
generation. It is not HEC software and is not endorsed by HEC. RAS Commander
drives its command-line executable as a subprocess, following the engine
contract in fast-mesh's ``docs/integration.md``:

- ``--version``, ``capabilities --json`` (schema ``fast-mesh-capabilities/v1``);
- ``mesh <g##> --out-dir <new dir> ...`` writes a meshed project copy plus a
  ``<g##>.fast-mesh.json`` run manifest (schema ``fast-mesh-run-manifest/v1``);
- ``--json-errors``: a typed failure prints one ``fast-mesh-error/v1`` JSON line
  on stderr and exits 2.

This module never builds, downloads, or installs the engine, and it never
launches HEC-RAS. It is internal plumbing for ``GeomMeshEngine`` and
``RasEngineQualification``; it may change without notice.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from ..LoggingConfig import get_logger

logger = get_logger(__name__)

ENGINE_NAME = "fast-mesh"
DISTRIBUTION = "ras-commander-fast-mesh"
EXECUTABLE = DISTRIBUTION + (".exe" if os.name == "nt" else "")
ENV_VAR = "RAS_COMMANDER_FAST_MESH_EXE"
THREADS_ENV_VAR = "FAST_MESH_THREADS"
MANIFEST_SCHEMA = "fast-mesh-run-manifest/v1"
CAPABILITIES_SCHEMA = "fast-mesh-capabilities/v1"
ERROR_SCHEMA = "fast-mesh-error/v1"
ISSUES_URL = "https://github.com/gpt-cmdr/ras-commander-fast-mesh/issues/new"
REPOSITORY_URL = "https://github.com/gpt-cmdr/ras-commander-fast-mesh"
#: Public repository status included in generated gap reports.
REPOSITORY_STATUS = (
    "public: https://github.com/gpt-cmdr/ras-commander-fast-mesh (open fast-mesh "
    "engine issues there; wrapper issues belong in https://github.com/gpt-cmdr/ras-commander/issues)."
)

#: Profiles the engine reports as official-equivalent. ``hec701-exact`` is the
#: only profile with a native reference reachable through RAS Commander.
PROFILES = ("hec701-exact", "ras2025-exact")
QUALIFIABLE_PROFILES = ("hec701-exact",)
SEED_SOURCES = ("stored", "generated")

_VERSION_RE = re.compile(
    r"^ras-commander-fast-mesh\s+(?P<version>\S+)\s+\((?P<commit>[^,)]+)(?:,\s*(?P<features>[^)]*))?\)"
)
_STDERR_TAIL = 4000


class FastMeshEngineError(RuntimeError):
    """fast-mesh failed, refused the request, or broke its output contract.

    Attributes mirror ``fast-mesh-error/v1``: ``code`` (branch on it, never on
    the message), ``area``, ``path``, plus the process ``exit_code`` and the
    argument list in ``command``.
    """

    def __init__(self, code: str, message: str, *, area: Optional[str] = None,
                 path: Optional[str] = None, exit_code: Optional[int] = None,
                 command: Optional[Sequence[str]] = None):
        self.code = code
        self.message = message
        self.area = area
        self.path = path
        self.exit_code = exit_code
        self.command = list(command) if command is not None else None
        detail = f"fast-mesh error [{code}]: {message}"
        if area:
            detail += f" (area {area!r})"
        if path:
            detail += f" (path {path})"
        super().__init__(detail)


class FastMeshNotFoundError(FastMeshEngineError):
    """The fast-mesh executable could not be located."""

    def __init__(self, message: str):
        super().__init__("not_installed", message)


def find_executable(engine_path: Optional[Union[str, Path]] = None) -> Path:
    """Resolve the executable: explicit path, environment, installed wheel, PATH."""
    source = "engine_path"
    if engine_path is None:
        engine_path = os.environ.get(ENV_VAR) or None
        source = ENV_VAR
    if engine_path is not None:
        path = Path(os.fspath(engine_path)).expanduser()
        if not path.is_file():
            raise FastMeshNotFoundError(f"{source}: fast-mesh executable not found: {path}")
        return path.resolve()
    found = _installed_executable() or shutil.which(EXECUTABLE)
    if found is None:
        raise FastMeshNotFoundError(
            "The fast-mesh engine was not found. Install it with "
            "`pip install \"ras-commander[fast-mesh]\"` (or `pip install ras-commander-fast-mesh`), "
            f"set {ENV_VAR} to the executable, or pass engine_path. RAS Commander "
            "never builds or downloads the engine. HEC-RAS (engine='native') remains the "
            "default mesh engine."
        )
    return Path(found).resolve()


def _installed_executable() -> Optional[Path]:
    """Locate the executable that the ``ras-commander-fast-mesh`` wheel installed."""
    try:
        distribution = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None
    for entry in distribution.files or ():
        if entry.name == EXECUTABLE:
            path = Path(distribution.locate_file(entry))
            if path.is_file():
                return path.resolve()
    return None


def is_available(engine_path: Optional[Union[str, Path]] = None) -> bool:
    """True when the executable resolves (it is not run)."""
    try:
        find_executable(engine_path)
    except FastMeshNotFoundError:
        return False
    return True


def run(args: Sequence[str], *, engine_path: Optional[Union[str, Path]] = None,
        timeout: Optional[float] = None, what: str = "fast-mesh",
        env_overrides: Optional[Mapping[str, str]] = None) -> subprocess.CompletedProcess:
    """Run the engine with ``--json-errors`` and no shell; raise typed errors.

    Exit 0 and 1 are returned (1 only occurs with ``--force``); exit 2 raises
    the parsed ``fast-mesh-error/v1``; anything else raises ``crash``.
    When ``env_overrides`` is given, it is merged onto a copy of ``os.environ``
    for the subprocess only without mutating the current process environment.
    """
    exe = find_executable(engine_path)
    command = [str(exe), "--json-errors", *[str(a) for a in args]]
    proc_env: Optional[Dict[str, str]] = None
    if env_overrides:
        proc_env = os.environ.copy()
        proc_env.update({str(k): str(v) for k, v in env_overrides.items()})
    try:
        proc = subprocess.run(command, capture_output=True, text=True, check=False,
                              timeout=timeout, encoding="utf-8", errors="replace",
                              env=proc_env)
    except subprocess.TimeoutExpired as exc:
        raise FastMeshEngineError("timeout", f"{what} did not finish within {timeout} s",
                                  command=command) from exc
    except OSError as exc:
        raise FastMeshEngineError("crash", f"{what}: cannot execute the engine: {exc}",
                                  command=command) from exc
    if proc.returncode == 2:
        lines = (proc.stderr or "").strip().splitlines()
        payload: Dict[str, Any] = {}
        if lines:
            try:
                payload = json.loads(lines[-1])
            except ValueError:
                payload = {}
        if payload.get("schema") == ERROR_SCHEMA:
            raise FastMeshEngineError(
                str(payload.get("code") or "error"), str(payload.get("message") or ""),
                area=payload.get("area"), path=payload.get("path"), exit_code=2,
                command=command)
        raise FastMeshEngineError("unknown", (proc.stderr or "")[-_STDERR_TAIL:],
                                  exit_code=2, command=command)
    if proc.returncode not in (0, 1):
        raise FastMeshEngineError(
            "crash", f"{what} exited {proc.returncode}: {(proc.stderr or '')[-_STDERR_TAIL:]}",
            exit_code=proc.returncode, command=command)
    return proc


def sha256_file(path: Union[str, Path]) -> str:
    """Hex SHA-256 of a file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def executable_digest(path: Union[str, Path]) -> str:
    """SHA-256 of the engine executable; an unreadable file is a typed ``io`` error.

    The executable can be replaced, removed or locked between probes. Raising
    ``FastMeshEngineError`` keeps that inside the engine-error paths, so
    ``auto`` falls back to native instead of failing with a raw ``OSError``.
    """
    try:
        return sha256_file(path)
    except OSError as exc:
        raise FastMeshEngineError("io", f"cannot read the fast-mesh executable: {exc}",
                                  path=str(path)) from exc


def engine_info(engine_path: Optional[Union[str, Path]] = None,
                timeout: float = 60) -> Dict[str, Any]:
    """Version, commit, executable digest and capabilities of the installed engine.

    Raises ``FastMeshEngineError`` (``incompatible``) when the engine does not
    advertise the manifest schema this adapter reads.
    """
    exe = find_executable(engine_path)
    version_text = run(["--version"], engine_path=exe, timeout=timeout,
                       what="fast-mesh --version").stdout.strip()
    match = _VERSION_RE.match(version_text)
    if not match:
        raise FastMeshEngineError("incompatible", f"unrecognised --version output: {version_text!r}")
    proc = run(["capabilities", "--json"], engine_path=exe, timeout=timeout,
               what="fast-mesh capabilities")
    try:
        capabilities = json.loads(proc.stdout)
    except ValueError as exc:
        raise FastMeshEngineError("incompatible", f"capabilities is not JSON: {exc}") from exc
    schemas = capabilities.get("manifest_schemas") or []
    if MANIFEST_SCHEMA not in schemas:
        raise FastMeshEngineError("incompatible",
                                  f"engine does not write {MANIFEST_SCHEMA} (offers {schemas})")
    commit = match.group("commit")
    return {
        "engine": ENGINE_NAME,
        "version": match.group("version"),
        "git_commit": None if commit == "commit unknown" else commit,
        "hdf5_feature": bool((capabilities.get("tool") or {}).get("hdf5_feature")),
        "executable": str(exe),
        "executable_sha256": executable_digest(exe),
        "capabilities": capabilities,
    }


def mesh_command(geometry_file: Path, out_dir: Path, *, profile: str, seeds: str,
                 repair: bool, source_hdf: Optional[Path], areas: Optional[Sequence[str]] = None,
                 extra_args: Optional[Sequence[str]] = None) -> List[str]:
    """Build the ``mesh`` argument list (project-copy mode, never in place)."""
    if profile not in PROFILES:
        raise ValueError(f"profile must be one of {PROFILES}, got {profile!r}")
    if seeds not in SEED_SOURCES:
        raise ValueError(f"seeds must be one of {SEED_SOURCES}, got {seeds!r}")
    args: List[str] = ["mesh", str(geometry_file), "--profile", profile]
    if profile == "hec701-exact":
        args += ["--seeds", seeds]
        if repair:
            args.append("--repair")
    elif repair or seeds != "stored":
        raise ValueError("ras2025-exact takes no seeds or repair controls")
    if source_hdf is not None:
        args += ["--source-hdf", str(source_hdf)]
    for area in areas or ():
        args += ["--area", str(area)]
    args += list(extra_args or ())
    args += ["--out-dir", str(out_dir)]
    return args


def read_manifest(out_dir: Path, geometry_name: str) -> Dict[str, Any]:
    """Read and check ``<g##>.fast-mesh.json`` in a written project copy."""
    path = Path(out_dir) / f"{geometry_name}.fast-mesh.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FastMeshEngineError("verify", f"cannot read run manifest: {exc}", path=str(path)) from exc
    if not isinstance(manifest, dict):
        raise FastMeshEngineError("incompatible",
                                  f"run manifest is not a JSON object ({type(manifest).__name__})",
                                  path=str(path))
    for key, kind in (("outputs", dict), ("areas", list), ("warnings", list)):
        if key in manifest and not isinstance(manifest[key], kind):
            raise FastMeshEngineError("incompatible",
                                      f"manifest {key} must be a JSON {'object' if kind is dict else 'array'}",
                                      path=str(path))
    if not all(isinstance(area, dict) for area in manifest.get("areas") or []):
        raise FastMeshEngineError("incompatible", "manifest areas must be JSON objects", path=str(path))
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise FastMeshEngineError("incompatible",
                                  f"manifest schema {manifest.get('schema')!r} is not {MANIFEST_SCHEMA}",
                                  path=str(path))
    for key in ("validation_passed", "official_equivalent"):
        if key in manifest and not isinstance(manifest[key], bool):
            raise FastMeshEngineError("incompatible",
                                      f"manifest {key} must be a JSON boolean, got {manifest[key]!r}",
                                      path=str(path))
    return manifest


def verify_outputs(manifest: Dict[str, Any], out_dir: Path,
                   expected: Optional[Dict[str, str]] = None) -> Dict[str, bool]:
    """Check each written output's SHA-256 against the manifest.

    Manifest paths may be relative to the engine's working directory, so each
    output is located by file name inside ``out_dir``. When ``expected`` maps
    an output key to the file name the caller will return, a manifest record
    naming any other file fails, so every returned path is a hashed path.
    """
    results: Dict[str, bool] = {}
    outputs = manifest.get("outputs") if isinstance(manifest, dict) else None
    if not isinstance(outputs, dict):
        return {"geometry_hdf": False, "geometry_text": False}
    for key in ("geometry_hdf", "geometry_text"):
        record = outputs.get(key)
        if not isinstance(record, dict) or not record.get("sha256"):
            results[key] = False  # a missing output record fails verification
            continue
        name = Path(str(record.get("path", "")).replace("\\", "/")).name
        if expected is not None and key in expected and name.lower() != expected[key].lower():
            results[key] = False
            continue
        candidate = Path(out_dir) / name
        try:
            results[key] = candidate.is_file() and sha256_file(candidate) == record["sha256"]
        except OSError:  # an unreadable output is an unverified output
            results[key] = False
    return results
