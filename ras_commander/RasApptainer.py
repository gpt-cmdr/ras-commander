"""Native-Linux HEC-RAS unsteady execution on Slurm through Apptainer.

``RasApptainer`` takes the artifacts produced by Windows preprocessing
(``<project>.p##.tmp.hdf``, ``<project>.b##``, ``<project>.x##``; see
``RasPreprocess``), renders a self-contained job folder plus an ``sbatch``
script, and drives it over a pluggable SSH transport.

Those artifacts can come from a Windows workstation or from a Slurm prepare
job: ``render_prepare_job`` stages a complete project and runs Windows
preprocessing under Wine in a separate executor SIF (``prepare_image``), and
``collect_prepare`` verifies the results and assembles a prepared project for
``render_job``. This mirrors ``RasDocker.preprocess_plan`` followed by
``RasDocker.compute_plan``.

Nothing here contacts a cluster unless a transport is supplied and
``dry_run=False``. ``render_job``, ``render_prepare_job`` and
``submit(..., dry_run=True)`` are fully offline. Receipts written by jobs are
computational/transfer evidence only; they are never a statement that results
are acceptable engineering output.
"""

from __future__ import annotations

from dataclasses import MISSING, asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import subprocess
import uuid
from typing import Any, Mapping, Optional, Sequence, Union

from .Decorators import log_call
from .fast_hdf import read_attr, read_typed
from .LoggingConfig import get_logger
from .RasSlurm import (
    _CONTAINER_IDENTITY,
    _ENV_NAME,
    _MEMORY,
    _MODULE,
    _REMOTE_PATH,
    _SHA256,
    _TIME,
    _TOKEN,
)
from .remote.ExecutionContract import atomic_write_json, sha256_file

logger = get_logger(__name__)

PROFILE_SCHEMA = "ras-commander-apptainer-profile/v1"
JOB_SCHEMA = "ras-commander-apptainer-job/v1"
PREPARE_JOB_SCHEMA = "ras-commander-apptainer-prepare-job/v1"
RECEIPT_SCHEMA = "ras-commander-apptainer-receipt/v1"

_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_PLAN_NUMBER = re.compile(r"[0-9]{2}\Z")
_JOB_ID = re.compile(r"[1-9][0-9]*\Z")
TERMINAL_STATES = frozenset({
    "COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY",
    "NODE_FAIL", "BOOT_FAIL", "DEADLINE", "PREEMPTED",
})
# Default image layout is derived from its Dockerfile and registry metadata.  It has not
# been qualified by a live run through this API; sites must qualify their own profile.
DEFAULT_OCI_SOURCE = "docker://rascommander/hec-ras-linux-unsteady_6.6:v1"
DEFAULT_HECRAS_DIR = "/opt/hecras-runtime/engine"
DEFAULT_LD_LIBRARY_PATH = (
    f"{DEFAULT_HECRAS_DIR}/libs", f"{DEFAULT_HECRAS_DIR}/libs/mkl",
    f"{DEFAULT_HECRAS_DIR}/libs/rhel_8",
)
# Native solver library layouts inside the image.  ``canonical`` is the HEC-RAS 6.1+/7.x
# ``RasUnsteady`` engine with a ``libs/`` tree; ``bin_ras`` is the HEC-RAS 5.0.7
# ``rasUnsteady64`` engine with libraries colocated in ``hecras_dir`` (the image provides
# the ``libgfortran.so.3`` soname link).
NATIVE_LAYOUTS = ("canonical", "bin_ras")
_BIN_RAS_VERSIONS = frozenset({"5.0.7"})
# Solver argument conventions, chosen by HEC-RAS release independently of the library
# layout: ``cfile`` (releases before 6.3.1, e.g. 5.0.7 and 6.1) runs
# ``<engine> <proj>.c## b##`` and needs the computed-geometry ``.c##`` file; ``tmphdf``
# (6.3.1 and later) runs ``RasUnsteady <proj>.p##.tmp.hdf x##``.
SOLVER_ARGUMENTS = ("cfile", "tmphdf")
_STACK_SIZE = re.compile(r"[1-9][0-9]*[KMGkmg]?\Z")
_OCI_SOURCE = re.compile(
    r"docker://[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|@sha256:[0-9a-f]{64})\Z"
)
_ZERO_SHA256 = "0" * 64
_WINDOWS_ABSOLUTE_DSS = re.compile(r"^[A-Za-z]:[\\/].*\.dss\s*$", re.IGNORECASE)
_WRITE_DSS_FILE = re.compile(r"^\s*Write DSS File\s*=\s*T\s*$", re.IGNORECASE)
_WINDOWS_EXECUTABLE = re.compile(r"[A-Za-z]:\\[A-Za-z0-9 ._()+\\-]+\.exe\Z", re.IGNORECASE)


# --------------------------------------------------------------------------
# Site profile
# --------------------------------------------------------------------------

class ApptainerProfileError(ValueError):
    """Raised with every problem found in a site profile, one per line."""

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__("Invalid Apptainer site profile:\n- " + "\n- ".join(self.problems))


@dataclass(frozen=True)
class ApptainerSiteProfile:
    """Cluster, image and resource settings for one site (no secrets).

    ``scratch_root`` is the shared filesystem root visible to the login node
    and the compute nodes; job folders are staged beneath it. ``node_scratch_root``
    is node-local scratch; the job works in ``<node_scratch_root>/$SLURM_JOB_ID``.
    ``image`` is a shared SIF that an administrator pulled once from the OCI
    reference in ``container_identity``; its bytes are SHA-256 verified by every job.

    ``native_layout`` selects the engine's library layout inside the image:
    ``"canonical"`` (HEC-RAS 6.1+/7.x ``RasUnsteady`` with a ``libs/`` tree) or
    ``"bin_ras"`` (HEC-RAS 5.0.7 ``rasUnsteady64`` with colocated libraries). ``None``
    derives it from ``ras_version``. When ``ld_library_path`` is omitted it defaults to
    the canonical ``libs/`` tree, or to ``(hecras_dir,)`` for ``bin_ras``.

    ``solver_arguments`` selects the solver argument convention independently of the
    layout: ``"cfile"`` (``<engine> <proj>.c## b##``, which also consumes the
    computed-geometry ``.c##`` file) or ``"tmphdf"`` (``RasUnsteady <proj>.p##.tmp.hdf
    x##``). ``None`` derives it from ``ras_version``: releases before 6.3.1 (5.0.7, 6.1;
    6.2/6.3 are treated the same) use ``cfile``, 6.3.1 and later use ``tmphdf``. The
    ``bin_ras`` layout always uses ``cfile``.

    ``prepare_image`` and ``prepare_image_sha256`` optionally name a shared Wine
    executor SIF (``containers/hecras-wine-executor``) for
    :meth:`RasApptainer.render_prepare_job`. ``prepare_ras_executable`` defaults
    to the standard ``C:\\Program Files (x86)\\HEC\\HEC-RAS\\<ras_version>\\Ras.exe``.
    """

    site_name: str
    host: str
    ssh_user: str
    scratch_root: str
    image: str
    apptainer_image_sha256: str
    container_identity: str
    ssh_port: int = 22
    identity_file: Optional[str] = None
    known_hosts_file: Optional[str] = None
    node_scratch_root: str = "/scratch"
    # None = layout default: the engine root of the native image, or its
    # ``bin_ras`` folder for HEC-RAS 5.0.7.
    hecras_dir: Optional[str] = None
    # None = layout default (DEFAULT_LD_LIBRARY_PATH, or (hecras_dir,) for bin_ras).
    ld_library_path: Optional[tuple[str, ...]] = None
    native_layout: Optional[str] = None
    # None = derived from ras_version (<6.3.1 -> "cfile", else "tmphdf").
    solver_arguments: Optional[str] = None
    ras_version: str = "6.6"
    num_cores: int = 2
    slurm_memory: Optional[str] = None
    time_limit: str = "08:00:00"
    account: Optional[str] = None
    partition: Optional[str] = None
    qos: Optional[str] = None
    nodelist: Optional[str] = None
    modules: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    geom_preprocess: bool = False
    oci_source: str = DEFAULT_OCI_SOURCE
    stack_unlimited: bool = True
    omp_stacksize: str = "2G"
    kmp_stacksize: str = "2G"
    apptainer_executable: str = "apptainer"
    sbatch_executable: str = "sbatch"
    scancel_executable: str = "scancel"
    sacct_executable: str = "sacct"
    squeue_executable: str = "squeue"
    ssh_executable: str = "ssh"
    scp_executable: str = "scp"
    prepare_image: Optional[str] = None
    prepare_image_sha256: Optional[str] = None
    prepare_ras_executable: Optional[str] = None
    prepare_python_executable: str = "python"
    prepare_timeout_seconds: int = 3600

    def __post_init__(self) -> None:
        object.__setattr__(self, "modules", tuple(self.modules))
        if self.hecras_dir is None:
            object.__setattr__(self, "hecras_dir", f"{DEFAULT_HECRAS_DIR}/bin_ras"
                               if self.layout == "bin_ras" else DEFAULT_HECRAS_DIR)
        if self.ld_library_path is None:
            default_ld = ((self.hecras_dir,) if self.layout == "bin_ras" and isinstance(self.hecras_dir, str)
                          else DEFAULT_LD_LIBRARY_PATH)
            object.__setattr__(self, "ld_library_path", default_ld)
        else:
            object.__setattr__(self, "ld_library_path", tuple(self.ld_library_path))
        object.__setattr__(self, "environment", dict(self.environment))
        problems = _profile_problems(self)
        if problems:
            raise ApptainerProfileError(problems)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["modules"] = list(self.modules)
        data["ld_library_path"] = list(self.ld_library_path)
        for derived in ("native_layout", "solver_arguments"):
            if data[derived] is None:
                # Omitted when derived so canonical profiles (and their request hashes) are unchanged.
                del data[derived]
        return data

    @property
    def layout(self) -> str:
        """The effective native layout: explicit ``native_layout`` or derived from ``ras_version``."""
        if self.native_layout is not None:
            return self.native_layout
        return "bin_ras" if (isinstance(self.ras_version, str)
                             and self.ras_version in _BIN_RAS_VERSIONS) else "canonical"

    @property
    def arguments(self) -> str:
        """The effective solver argument convention: explicit ``solver_arguments`` or
        derived from ``ras_version`` (``cfile`` before 6.3.1, ``tmphdf`` otherwise)."""
        if self.solver_arguments is not None:
            return self.solver_arguments
        if self.layout == "bin_ras":
            return "cfile"
        from .RasCmdr import RasCmdr

        derived = (RasCmdr._linux_solver_arguments_for_release(self.ras_version)
                   if isinstance(self.ras_version, str) else None)
        return derived or "tmphdf"


def _safe_posix(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(_REMOTE_PATH.fullmatch(value))
        and not any(part in {".", ".."} for part in value.split("/"))
    )


def _ras_version_problems(version: Any) -> list[str]:
    """Explain why a release cannot run this API's native solve, if it cannot."""
    from .RasContainerImages import applicable_roles, normalize_version

    try:
        folder = normalize_version(version)
    except ValueError as exc:
        return [f"ras_version must be a HEC-RAS release such as '6.6' or '7.0.1': {exc}"]
    if "linux-unsteady" not in applicable_roles(folder):
        return [f"ras_version {folder} has no HEC Linux engine; run it under Wine with "
                "RasSlurm and a Wine executor image instead"]
    if folder != version:
        return [f"ras_version must be the install folder name {folder!r}"]
    return []


def _profile_problems(p: ApptainerSiteProfile) -> list[str]:
    bad: list[str] = []
    for name in ("site_name", "ssh_user", "partition", "account", "qos", "nodelist"):
        v = getattr(p, name)
        if v is not None and not (isinstance(v, str) and _TOKEN.fullmatch(v)):
            bad.append(f"{name} must be a safe token (letters, digits, . _ + -)")
    if not (isinstance(p.host, str) and _TOKEN.fullmatch(p.host)):
        bad.append("host must be a hostname token without shell characters")
    if type(p.ssh_port) is not int or not 1 <= p.ssh_port <= 65535:
        bad.append("ssh_port must be an integer from 1 through 65535")
    for name in ("scratch_root", "node_scratch_root", "image", "hecras_dir"):
        if not _safe_posix(getattr(p, name)):
            bad.append(f"{name} must be a safe absolute POSIX path")
    for entry in p.ld_library_path:
        if not _safe_posix(entry):
            bad.append(f"ld_library_path entry {entry!r} must be a safe absolute POSIX path")
    if not p.ld_library_path:
        bad.append("ld_library_path must not be empty")
    if not (isinstance(p.apptainer_image_sha256, str) and _SHA256.fullmatch(p.apptainer_image_sha256)):
        bad.append("apptainer_image_sha256 is required and must be a lowercase 64-hex SHA-256")
    if not (isinstance(p.container_identity, str) and _CONTAINER_IDENTITY.fullmatch(p.container_identity)):
        bad.append(
            "container_identity must be an immutable reference: "
            "'sif:sha256:<hex>' or '<registry>/<repo>@sha256:<hex>' (mutable tags are rejected)"
        )
    bad.extend(_ras_version_problems(p.ras_version))
    if type(p.num_cores) is not int or not 1 <= p.num_cores <= 256:
        bad.append("num_cores must be an integer from 1 through 256")
    if p.slurm_memory is not None and not (isinstance(p.slurm_memory, str) and _MEMORY.fullmatch(p.slurm_memory)):
        bad.append("slurm_memory must be omitted or look like '14336M' or '14G'")
    if not (isinstance(p.time_limit, str) and _TIME.fullmatch(p.time_limit)):
        bad.append("time_limit must use [[days-]HH:]MM:SS form")
    for module in p.modules:
        if not (isinstance(module, str) and _MODULE.fullmatch(module)):
            bad.append(f"module name {module!r} contains unsupported shell characters")
    for key, value in p.environment.items():
        if not _ENV_NAME.fullmatch(str(key)) or "\x00" in str(value) or "\n" in str(value):
            bad.append(f"environment entry {key!r} is invalid")
    if type(p.geom_preprocess) is not bool:
        bad.append("geom_preprocess must be true or false")
    if p.native_layout is not None and p.native_layout not in NATIVE_LAYOUTS:
        bad.append(f"native_layout must be omitted or one of {list(NATIVE_LAYOUTS)}")
    elif isinstance(p.ras_version, str) and not _ras_version_problems(p.ras_version):
        if p.layout == "bin_ras" and p.ras_version not in _BIN_RAS_VERSIONS:
            bad.append(f"native_layout 'bin_ras' is the HEC-RAS 5.0.7 engine layout; "
                       f"ras_version {p.ras_version} uses 'canonical'")
        elif p.layout == "canonical" and p.ras_version in _BIN_RAS_VERSIONS:
            bad.append(f"ras_version {p.ras_version} ships only the 'bin_ras' engine layout "
                       "(rasUnsteady64); native_layout 'canonical' is not available")
    if p.solver_arguments is not None and p.solver_arguments not in SOLVER_ARGUMENTS:
        bad.append(f"solver_arguments must be omitted or one of {list(SOLVER_ARGUMENTS)}")
    elif p.layout == "bin_ras" and p.solver_arguments == "tmphdf":
        bad.append("solver_arguments 'tmphdf' is not available for the bin_ras (HEC-RAS 5.0.7) "
                   "layout; rasUnsteady64 is invoked as '<proj>.c## b##' (cfile)")
    if p.geom_preprocess is True and p.layout == "bin_ras":
        bad.append("geom_preprocess is not available for the bin_ras (HEC-RAS 5.0.7) layout: "
                   "its Linux distribution has no RasGeomPreprocess; preprocess on Windows")
    elif (p.geom_preprocess is True and p.solver_arguments in (None, *SOLVER_ARGUMENTS)
          and p.arguments == "cfile"):
        bad.append("geom_preprocess is only qualified for 'tmphdf' (HEC-RAS 6.3.1+) releases; "
                   "'cfile' releases consume the Windows-computed .c## geometry, so "
                   "preprocess on Windows")
    if type(p.stack_unlimited) is not bool:
        bad.append("stack_unlimited must be true or false")
    for name in ("omp_stacksize", "kmp_stacksize"):
        if not (isinstance(getattr(p, name), str) and _STACK_SIZE.fullmatch(getattr(p, name))):
            bad.append(f"{name} must look like '2G' or '512M'")
    if not (isinstance(p.oci_source, str) and _OCI_SOURCE.fullmatch(p.oci_source)):
        bad.append(
            "oci_source must look like 'docker://<repo>:<tag>' or "
            "'docker://<repo>@sha256:<digest>'"
        )
    for name in ("identity_file", "known_hosts_file"):
        v = getattr(p, name)
        if v is not None and (not isinstance(v, str) or "\x00" in v):
            bad.append(f"{name} must be a path string")
    if (p.prepare_image is None) != (p.prepare_image_sha256 is None):
        bad.append("prepare_image and prepare_image_sha256 must be set together")
    if p.prepare_image is not None and not _safe_posix(p.prepare_image):
        bad.append("prepare_image must be a safe absolute POSIX path")
    if p.prepare_image_sha256 is not None and not (
            isinstance(p.prepare_image_sha256, str) and _SHA256.fullmatch(p.prepare_image_sha256)):
        bad.append("prepare_image_sha256 must be a lowercase 64-hex SHA-256")
    if p.prepare_ras_executable is not None and not (
            isinstance(p.prepare_ras_executable, str)
            and _WINDOWS_EXECUTABLE.fullmatch(p.prepare_ras_executable)):
        bad.append("prepare_ras_executable must be an absolute Windows .exe path")
    if type(p.prepare_timeout_seconds) is not int or not 60 <= p.prepare_timeout_seconds <= 172800:
        bad.append("prepare_timeout_seconds must be an integer from 60 through 172800")
    for name in ("apptainer_executable", "sbatch_executable", "scancel_executable", "sacct_executable",
                 "squeue_executable", "ssh_executable", "scp_executable", "prepare_python_executable"):
        value = getattr(p, name)
        if not (isinstance(value, str) and (_MODULE.fullmatch(value) or _safe_posix(value))):
            bad.append(f"{name} contains unsupported characters")
    return bad


# --------------------------------------------------------------------------
# Results and receipt
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ApptainerJob:
    """Durable handle for a rendered (and possibly submitted) job."""

    job_name: str
    request_sha256: str
    job_directory: Path
    remote_directory: str
    project_name: str
    plan_number: str
    geometry_token: str
    attempt_id: str
    state: str = "RENDERED"  # RENDERED | SUBMITTING | SUBMITTED
    slurm_job_id: Optional[str] = None
    dry_run: bool = False
    submitted_at: Optional[str] = None
    kind: str = "solve"  # solve | prepare

    @property
    def script_path(self) -> Path:
        return Path(self.job_directory) / "job.sh"


@dataclass(frozen=True)
class ApptainerStatus:
    """Scheduler view of the allocation. ``state`` is UNKNOWN until accounting appears."""

    slurm_job_id: str
    state: str
    terminal: bool
    exit_code: Optional[str] = None
    elapsed: Optional[str] = None
    node: Optional[str] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class ApptainerCollection:
    """Collected evidence. ``success`` needs scheduler AND receipt AND hash agreement."""

    slurm_job_id: str
    scheduler_state: str
    directory: Path
    receipt: Optional[dict]
    success: bool
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApptainerPrepareCollection:
    """Collected Wine-preparation evidence and, on success, a prepared project.

    ``project_folder`` holds the staged project overlaid with the files the
    preparation changed or created (``.p##.tmp.hdf``, ``.b##``, ``.x##``, the
    plan file); pass it to :meth:`RasApptainer.render_job`.
    """

    slurm_job_id: str
    scheduler_state: str
    directory: Path
    project_folder: Optional[Path]
    receipt: Optional[dict]
    success: bool
    problems: tuple[str, ...] = ()


def _safe_input_path(name: Any) -> bool:
    """Return whether a staged project-relative path is safe for scripts and SHA256SUMS."""
    if not isinstance(name, str) or not name or name.startswith(("/", "-")):
        return False
    if any(character in name for character in "\\\n\r\x00") or name != name.strip():
        return False
    return all(part not in {"", ".", ".."} for part in name.split("/"))


_SLIM_RECEIPT_KEYS = frozenset({"full_hdf", "hdf_slim"})
_SLIM_COMPLETED_KEYS = frozenset({
    "output_path", "status", "reason_code", "manifest", "bytes", "sha256", "policy",
    "applied_keep", "implementation_sha256", "image_sha256", "copy_back_sha256_verified",
})
_SLIM_FAILED_KEYS = frozenset({
    "output_path", "status", "reason_code", "copy_back_sha256_verified", "image_sha256",
})
#: Failure codes the in-job step adds to the HdfSlim engine's own reason codes.
_SLIM_JOB_REASON_CODES = frozenset({
    "HDF_SLIM_IMAGE_MISMATCH", "HDF_SLIM_STAGING_FAILED", "HDF_SLIM_ENGINE_MISMATCH",
    "HDF_SLIM_RUNTIME_UNAVAILABLE", "HDF_SLIM_RECEIPT_CHECK_FAILED", "HDF_SLIM_NO_MANIFEST",
    "HDF_SLIM_SWAP_FAILED", "HDF_SLIM_COPY_BACK_FAILED",
})


def _validate_slim_receipt(payload: Mapping[str, Any]) -> None:
    """Validate the optional in-job slim blocks (``render_job(hdf_slim=...)``)."""
    full, slim = payload["full_hdf"], payload["hdf_slim"]
    outputs = payload["outputs"]
    if (not isinstance(full, dict) or set(full) != {"name", "bytes", "sha256"}
            or not _SAFE_NAME.fullmatch(str(full["name"])) or not str(full["name"]).endswith(".hdf")
            or type(full["bytes"]) is not int or full["bytes"] < 1
            or not _SHA256.fullmatch(str(full["sha256"]))):
        raise ValueError("Invalid receipt full_hdf")
    if not isinstance(slim, dict) or slim.get("output_path") != f"project/{full['name']}":
        raise ValueError("Invalid receipt hdf_slim output_path")
    reason = slim.get("reason_code")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Invalid receipt hdf_slim reason_code")
    image_sha = slim.get("image_sha256")
    if not _SHA256.fullmatch(str(image_sha)):
        raise ValueError("Invalid receipt hdf_slim image_sha256")
    payload_record = outputs.get(slim["output_path"])
    if slim.get("status") == "completed":
        manifest = slim.get("manifest")
        expected_manifest = f"project/{full['name'][:-len('.hdf')]}.hdf_slim.json"
        if (set(slim) != _SLIM_COMPLETED_KEYS or reason != "HDF_SLIM_VERIFIED"
                or slim["copy_back_sha256_verified"] is not True
                or type(slim["bytes"]) is not int or slim["bytes"] < 1
                or not _SHA256.fullmatch(str(slim["sha256"]))
                or not _SHA256.fullmatch(str(slim["implementation_sha256"]))
                or not isinstance(slim["policy"], dict) or not isinstance(slim["applied_keep"], dict)
                or not isinstance(manifest, dict) or set(manifest) != {"path", "bytes", "sha256"}
                or manifest["path"] != expected_manifest):
            raise ValueError("Invalid completed receipt hdf_slim")
        if payload_record != {"sha256": slim["sha256"], "size_bytes": slim["bytes"]}:
            raise ValueError("Receipt hdf_slim does not match outputs for the slim HDF")
        if outputs.get(manifest["path"]) != {"sha256": manifest["sha256"], "size_bytes": manifest["bytes"]}:
            raise ValueError("Receipt hdf_slim manifest does not match outputs")
    elif slim.get("status") == "failed":
        from .hdf._hdf_slim_engine import REASON_CODES

        known = (set(REASON_CODES) | _SLIM_JOB_REASON_CODES) - {"HDF_SLIM_VERIFIED"}
        if (not _SLIM_FAILED_KEYS <= set(slim)
                or not set(slim) <= _SLIM_FAILED_KEYS | {"problems", "exit_code"}
                or slim["copy_back_sha256_verified"] is not False or reason not in known):
            raise ValueError("Invalid failed receipt hdf_slim")
        if payload_record is None and payload["status"] == "succeeded":
            raise ValueError("Failed hdf_slim receipt must publish the full HDF")
        if payload_record is not None and payload_record != {
                "sha256": full["sha256"], "size_bytes": full["bytes"]}:
            raise ValueError("Failed hdf_slim receipt must publish the full HDF")
    else:
        raise ValueError("Invalid receipt hdf_slim status")


def validate_receipt(payload: Any) -> dict:
    """Validate the receipt schema; raise ValueError on any inconsistency.

    Receipts of jobs rendered with ``hdf_slim`` carry exactly two additional top-level
    blocks, ``full_hdf`` and ``hdf_slim``, which are validated against ``outputs``.
    """
    required = {
        "schema", "request_sha256", "job_name", "slurm_job_id", "node",
        "container_identity", "apptainer_image_sha256", "status", "reason_code",
        "exit_code", "started_at", "finished_at", "elapsed_seconds", "num_cores",
        "input_hashes", "outputs", "copy_verified", "dss_output_rewrite", "detail",
    }
    slimmed = isinstance(payload, dict) and bool(_SLIM_RECEIPT_KEYS & set(payload))
    if slimmed:
        required = required | _SLIM_RECEIPT_KEYS  # both blocks or neither
    if not isinstance(payload, dict) or set(payload) != required:
        missing = sorted(required - set(payload)) if isinstance(payload, dict) else "not an object"
        extra = sorted(set(payload) - required) if isinstance(payload, dict) else ""
        raise ValueError(f"Invalid receipt fields (missing={missing}, extra={extra})")
    if payload["schema"] != RECEIPT_SCHEMA:
        raise ValueError("Unsupported receipt schema")
    for key in ("request_sha256", "apptainer_image_sha256"):
        if not _SHA256.fullmatch(str(payload[key])):
            raise ValueError(f"Invalid receipt {key}")
    if not _JOB_ID.fullmatch(str(payload["slurm_job_id"])):
        raise ValueError("Invalid receipt slurm_job_id")
    if type(payload["exit_code"]) is not int or type(payload["copy_verified"]) is not bool:
        raise ValueError("Invalid receipt exit_code/copy_verified")
    rewrite = payload["dss_output_rewrite"]
    if rewrite is not None:
        if (not isinstance(rewrite, dict) or set(rewrite) != {"input", "source_path", "staged_path"}
                or not _SAFE_NAME.fullmatch(str(rewrite["input"]))
                or not isinstance(rewrite["source_path"], str)
                or not _SAFE_NAME.fullmatch(str(rewrite["staged_path"]))):
            raise ValueError("Invalid receipt dss_output_rewrite")
    if payload["status"] not in {"succeeded", "failed"}:
        raise ValueError("Invalid receipt status")
    if payload["status"] == "succeeded" and (
        payload["exit_code"] != 0 or not payload["copy_verified"]
        or payload["reason_code"] != "COMPLETED" or not payload["outputs"]
    ):
        raise ValueError("Inconsistent successful receipt")
    if payload["status"] == "failed" and payload["reason_code"] == "COMPLETED":
        raise ValueError("Inconsistent failed receipt")
    for key in ("started_at", "finished_at"):
        if datetime.fromisoformat(payload[key]).tzinfo is None:
            raise ValueError(f"Receipt {key} must include a timezone")
    if type(payload["elapsed_seconds"]) not in {int, float} or payload["elapsed_seconds"] < 0:
        raise ValueError("Invalid receipt elapsed_seconds")
    for key in ("input_hashes", "outputs"):
        if not isinstance(payload[key], dict):
            raise ValueError(f"Receipt {key} must be an object")
        for name, record in payload[key].items():
            parts = re.split(r"[\\\\/]", name)
            if name.startswith(("/", "\\")) or any(x in {"", ".", ".."} for x in parts):
                raise ValueError(f"Unsafe receipt path: {name!r}")
            if (not isinstance(record, dict) or set(record) != {"sha256", "size_bytes"}
                    or type(record["size_bytes"]) is not int or record["size_bytes"] < 0
                    or not _SHA256.fullmatch(str(record["sha256"]))):
                raise ValueError(f"Invalid artifact record for {name!r}")
    if slimmed:
        _validate_slim_receipt(payload)
    return payload


# --------------------------------------------------------------------------
# Transport (pluggable, mockable)
# --------------------------------------------------------------------------

def _keep_source_times(source: Path, destination: Path) -> None:
    """Give ``destination`` the access and modification times of ``source``."""
    stat = Path(source).stat()
    os.utime(destination, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def _copy_keeping_times(source: Path, destination: Path) -> None:
    """Copy file bytes and keep the source access and modification times.

    HEC-RAS decides whether preprocessor outputs are current by comparing
    file modification times, so staged project files must keep them. Only
    the times are copied, not the permission bits (unlike ``shutil.copy2``):
    a read-only source would otherwise give a read-only staged copy that the
    preparation job cannot update.
    """
    shutil.copyfile(source, destination)
    _keep_source_times(source, destination)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class ApptainerTransport:
    """Interface used by submit/status/collect. Subclass or mock in tests."""

    def run(self, argv: Sequence[str], timeout: Optional[float] = None) -> CommandResult:
        raise NotImplementedError

    def put_tree(self, local_dir: Path, remote_dir: str) -> None:
        """Copy the contents of ``local_dir`` into the existing ``remote_dir``."""
        raise NotImplementedError

    def get_tree(self, remote_dir: str, local_dir: Path) -> None:
        """Copy the contents of ``remote_dir`` into the new local ``local_dir``."""
        raise NotImplementedError


class SshApptainerTransport(ApptainerTransport):
    """OpenSSH/scp transport. Host keys are always checked (StrictHostKeyChecking=yes).

    Trees are copied with ``scp -rp`` so file modification times survive both
    directions: HEC-RAS compares geometry, plan, and preprocessor-output mtimes
    to decide whether preprocessing results are current.
    """

    def __init__(self, profile: ApptainerSiteProfile):
        self.profile = profile

    def _options(self, port_flag: str) -> list[str]:
        p = self.profile
        opts = [port_flag, str(p.ssh_port), "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes"]
        if p.identity_file:
            opts += ["-i", p.identity_file, "-o", "IdentitiesOnly=yes"]
        if p.known_hosts_file:
            opts += ["-o", f"UserKnownHostsFile={p.known_hosts_file}"]
        return opts

    def _target(self) -> str:
        return f"{self.profile.ssh_user}@{self.profile.host}"

    def run(self, argv: Sequence[str], timeout: Optional[float] = None) -> CommandResult:
        command = [self.profile.ssh_executable, *self._options("-p"), self._target(),
                   "--", shlex.join([str(a) for a in argv])]
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        return CommandResult(done.returncode, done.stdout, done.stderr)

    def put_tree(self, local_dir: Path, remote_dir: str) -> None:
        command = [self.profile.scp_executable, "-rp", *self._options("-P"),
                   f"{Path(local_dir)}/.", f"{self._target()}:{remote_dir}/"]
        subprocess.run(command, check=True, capture_output=True, text=True)

    def get_tree(self, remote_dir: str, local_dir: Path) -> None:
        local_dir = Path(local_dir)
        local_dir.mkdir(parents=True, exist_ok=False)
        command = [self.profile.scp_executable, "-rp", *self._options("-P"),
                   f"{self._target()}:{remote_dir}/.", str(local_dir)]
        subprocess.run(command, check=True, capture_output=True, text=True)


# --------------------------------------------------------------------------
# Pre-submit input check (solver-ready tmp.hdf)
# --------------------------------------------------------------------------

_PRECIP_GROUP = "Event Conditions/Meteorology/Precipitation"
_PRECIP_DATASETS = ("Cell Indexes", "Cell Info", "Cell Weights",
                    "Face Indexes", "Face Info", "Face Weights")
# ``Cells Minimum Elevation`` legitimately contains NaN in ghost cells.  Every
# other floating property table emitted for a 2D area is solver input and must
# be finite.  The named list documents the HEC-RAS 6.6 tables; the traversal
# below deliberately also catches future floating property tables.
_NAN_CHUNK_ROWS = 1_000_000


class InputCheckError(ValueError):
    """The tmp.hdf is not solver-ready; ``problems`` lists every finding."""

    def __init__(self, tmp_hdf: Union[str, Path], problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__(f"{tmp_hdf} is not solver-ready:\n- " + "\n- ".join(self.problems))


def _area_names(hdf: Any) -> list[str]:
    import h5py
    base = "Geometry/2D Flow Areas"
    if base not in hdf:
        return []
    group = hdf[base]
    attrs = group.get("Attributes")
    if attrs is not None and attrs.dtype.names and "Name" in attrs.dtype.names:
        return [n.decode("utf-8", "replace").strip() if isinstance(n, bytes) else str(n).strip()
                for n in read_typed(attrs)["Name"]]
    return [k for k, v in group.items() if isinstance(v, h5py.Group)]


def check_solver_ready(tmp_hdf: Union[str, Path], *, geom_preprocess: bool = False) -> list[str]:
    """Return the problems that would crash the Linux solver; an empty list means ready.

    Opens the LOCAL, completed file read-only with HDF5 locking disabled. Never call this
    on a tmp.hdf that HEC-RAS is still writing. Event Conditions must report
    Completed Successfully=True; point and gridded rainfall require non-empty
    two-dimensional Values. Additional checks: (1) when gridded precipitation is
    present, every 2D area has the
    ``.../Precipitation/2D Flow Areas/<area>/`` interpolation datasets, non-empty; (2) the 2D
    property tables contain no NaN; and (3) unless ``geom_preprocess=True`` (for an image that
    ships ``RasGeomPreprocess``), ``/Geometry/GeomPreprocess`` is present and non-empty.
    For HEC-RAS 7.0.2, check 2D reference-line polylines and face records.
    2D-specific checks are skipped for valid 1D/storage-area-only plans.

    Releases before 6.3.1 (root ``File Version`` ``HEC-RAS 5.*`` or ``HEC-RAS 6.1``-``6.3``,
    the ``cfile`` solver-argument releases) read their computed geometry, including the 2D
    property tables, from the ``.c##`` file instead of the HDF, so checks (2) and (3) are
    skipped for them; :meth:`RasApptainer.render_job` instead requires a non-empty ``.c##``
    file. The Completed Successfully flag is HDF content, not ``.c##`` content: it is
    skipped only for HEC-RAS 5.x (which never writes it) and stays required for 6.x.
    The 6.1 relaxation is inferred from the ``cfile`` invocation and has not been
    observed against a live 6.1 Windows preprocessing output.
    """
    import h5py
    import numpy as np

    problems: list[str] = []
    try:
        hdf = h5py.File(str(tmp_hdf), "r", locking=False)
    except (OSError, TypeError) as exc:
        return [f"cannot open as HDF5: {exc}"]
    with hdf:
        from ._preprocess_validation import _event_condition_errors, _hdf_ras_major_version

        from .RasCmdr import RasCmdr

        problems.extend(_event_condition_errors(hdf))
        major = _hdf_ras_major_version(hdf)
        release = RasCmdr._ras_release_tuple(read_attr(hdf, "File Version", None))
        if release == (7, 0, 2):
            from .geom._reference_line_connectivity import reference_line_bundle_errors

            problems.extend(reference_line_bundle_errors(hdf))
        # Geometry lives in the .c## file for pre-6.3.1 ("cfile") releases.
        cfile = (major is not None and major < 6) or (
            RasCmdr._linux_solver_arguments_for_release(release) == "cfile"
        )
        areas = _area_names(hdf)
        if not geom_preprocess and not cfile:
            geompre = hdf.get("Geometry/GeomPreprocess")
            if (geompre is None or not hasattr(geompre, "keys") or not len(geompre)):
                problems.append(
                    "missing or empty Geometry/GeomPreprocess; this profile does not run "
                    "RasGeomPreprocess in the image"
                )
        precip = hdf.get(_PRECIP_GROUP)
        mode = read_attr(precip, "Mode", None) if precip is not None else None
        if isinstance(mode, bytes):
            mode = mode.decode("utf-8", "replace")
        # Older completed HDFs did not persist Mode, so retain Values as a conservative
        # compatibility signal.  A non-gridded explicit mode always wins.
        gridded = bool(precip is not None and (
            str(mode).strip().casefold() == "gridded" or
            (mode is None and f"{_PRECIP_GROUP}/Values" in hdf)
        ))
        for area in areas:
            if gridded:
                base = f"{_PRECIP_GROUP}/2D Flow Areas/{area}"
                if base not in hdf:
                    problems.append(
                        f"missing {base}/ (gridded precipitation present; the solver fails with "
                        "'2D Flow Areas folder not found'; written by the Windows engine at start-up)")
                else:
                    for name in _PRECIP_DATASETS:
                        node = hdf.get(f"{base}/{name}")
                        if node is None or not getattr(node, "shape", None) or node.shape[0] == 0:
                            problems.append(f"missing or empty {base}/{name}")
            if cfile:
                continue  # pre-6.3.1 2D property tables live in the .c## file, not the HDF
            area_group = hdf[f"Geometry/2D Flow Areas/{area}"]
            float_tables: list[tuple[str, Any]] = []

            def find_float_tables(name: str, node: Any) -> None:
                if (getattr(node, "dtype", None) is not None and node.dtype.kind == "f"
                        and node.shape and name != "Cells Minimum Elevation"):
                    float_tables.append((name, node))

            area_group.visititems(find_float_tables)
            for table, node in float_tables:
                for start in range(0, node.shape[0], _NAN_CHUNK_ROWS):
                    if np.isnan(read_typed(node, slice(start, start + _NAN_CHUNK_ROWS))).any():
                        problems.append(
                            f"NaN in Geometry/2D Flow Areas/{area}/{table} (solver SIGSEGV)"
                        )
                        break
    return problems


# --------------------------------------------------------------------------
# Script templates
# --------------------------------------------------------------------------
# ENGINE_SCRIPT_TEMPLATE is the ONLY place that knows how the HEC-RAS 6.6 Linux
# binary is invoked inside the image. It mirrors RasCmdr.compute_plan_linux
# (io.* aliases, LD_LIBRARY_PATH, ``RasUnsteady <proj>.p##.tmp.hdf x##``) and the
# CLB T7.1 cluster scripts. If the image contract changes (different binary
# path, extra preprocessing, different validation), change this template only.
# Placeholders are ``@NAME@`` and are filled by ``_render_engine_script``.
# Pre-6.3.1 ("cfile") releases swap only the solver launch for HEC's own
# ``<engine> <proj>.c## b##`` convention (cwd-relative basenames, results in the
# tmp.hdf): ``rasUnsteady64`` for the ``bin_ras`` (5.0.7) layout and ``RasUnsteady``
# for the canonical layout (6.1). The canonical 6.3.1+ ("tmphdf") rendering is
# byte-identical to the pre-5.0.7 template.

ENGINE_SCRIPT_TEMPLATE = """#!/bin/bash
# Runs INSIDE the Apptainer image, cwd /job (writable node-scratch copy).
set -u
PROJECT=@PROJECT@
PLAN=@PLAN@
XTOKEN=@XTOKEN@@CTOKEN_LINE@
HECRAS=@HECRAS_DIR@
export LD_LIBRARY_PATH=@LD_LIBRARY_PATH@
export OMP_NUM_THREADS=@CORES@
export MKL_NUM_THREADS=@CORES@
@STACK@
cd /job || exit 1

# The Fortran solver opens files by the base name "io" (see RasCmdr.compute_plan_linux).
for f in "$PROJECT".*; do
  ln -s "$f" "io.${f#"$PROJECT".}"
done
ln -s "$PROJECT.b$PLAN" io.b
ln -s "$PROJECT.$XTOKEN" io.X
ln -s "$PROJECT.$XTOKEN" io.x
@GEOM_PREPROCESS@
@SOLVER_LAUNCH@
SOLVER_PID=$!
trap 'kill -TERM "$SOLVER_PID" 2>/dev/null; wait "$SOLVER_PID"; exit 143' TERM
wait "$SOLVER_PID"
RC=$?
find . -maxdepth 1 -type l -name 'io.*' -delete
[ "$RC" -eq 0 ] || exit "$RC"

grep -qi 'Finished Unsteady Flow Simulation' solver.log || { echo 'missing completion banner' >&2; exit 4; }
if grep -Eqi 'encountered an error|did not complete|failed to converge|computations were stopped|fatal error|forrtl:|segmentation fault|^\\s*(error\\s*:|hdf_error\\b)' solver.log; then
  echo 'fatal solver message' >&2; exit 4
fi
mv "$PROJECT.p$PLAN.tmp.hdf" "$PROJECT.p$PLAN.hdf" || exit 4
exit 0
"""

_CANONICAL_SOLVER_LAUNCH = '"$HECRAS/RasUnsteady" "$PROJECT.p$PLAN.tmp.hdf" "$XTOKEN" > solver.log 2>&1 &'
# libgfortran.so.3 (the soname of HEC's colocated libgfortran.so) is the image's job.
_BIN_RAS_SOLVER_LAUNCH = """[ -x "$HECRAS/rasUnsteady64" ] || { echo "HEC-RAS 5.0.7 solver $HECRAS/rasUnsteady64 is missing or not executable; the native image must provide it with its colocated libraries" >&2; exit 6; }
"$HECRAS/rasUnsteady64" "$PROJECT.$CTOKEN" "b$PLAN" > solver.log 2>&1 &"""
# HEC-RAS 6.1 (canonical libs/ tree, pre-6.3.1 argument convention; HEC's run_unsteady.sh).
_CANONICAL_CFILE_SOLVER_LAUNCH = '"$HECRAS/RasUnsteady" "$PROJECT.$CTOKEN" "b$PLAN" > solver.log 2>&1 &'

_GEOM_PREPROCESS_BLOCK = """"$HECRAS/RasGeomPreprocess" "$PROJECT.p$PLAN.tmp.hdf" "$XTOKEN" > geompre.log 2>&1 || exit 3
grep -q 'Finished Processing Geometry' geompre.log || exit 3"""

JOB_SCRIPT_TEMPLATE = """#!/bin/bash
@SBATCH@
set -u
umask 002
@MODULES@
JOB_ROOT=@JOB_ROOT@
IMAGE=@IMAGE@
IMAGE_SHA256=@IMAGE_SHA@
ENGINE_SHA256=@ENGINE_SHA@
REQUEST_SHA256=@REQUEST_SHA@
JOB_NAME=@JOB_NAME@
CONTAINER_IDENTITY=@IDENTITY@
NUM_CORES=@CORES@
NODE_SCRATCH_ROOT=@NODE_SCRATCH@
APPTAINER=@APPTAINER@
PROJECT=@PROJECT@
PLAN=@PLAN@
XTOKEN=@XTOKEN@
DSS_OUTPUT_REWRITE=@DSS_OUTPUT_REWRITE@
@ENVIRONMENT@
OUT_FINAL="$JOB_ROOT/out/$SLURM_JOB_ID"
OUT="$OUT_FINAL.partial"
SCRATCH="$NODE_SCRATCH_ROOT/$SLURM_JOB_ID/ras"
WORK="$SCRATCH/job"
STARTED=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
T0=$SECONDS
STATUS=failed; REASON=LAUNCH_FAILED; DETAIL=""; RC=1; COPY_OK=false
ENGINE_PID=""; TERMINATED=0
trap 'TERMINATED=1; [ -n "$ENGINE_PID" ] && kill -TERM "$ENGINE_PID" 2>/dev/null' TERM

sha_of() { sha256sum < "$1" | cut -d' ' -f1; }

inventory_json() {  # inventory_json <dir> <name-prefix>
  local dir=$1 prefix=$2 sep="" f n
  while IFS= read -r f; do
    n=${f#"$dir"/}
    printf '%s\\n    ' "$sep"
    json_string "$prefix$n"
    printf ': {"sha256": "%s", "size_bytes": %s}' "$(sha_of "$f")" "$(stat -c %s "$f")"
    sep=","
  done < <(find "$dir" -type f ! -name SHA256SUMS ! -name receipt.json | LC_ALL=C sort)
}

json_string() {  # JSON string without assuming python/jq in the image.
  local value=$1
  local char char_code i
  printf '"'
  for ((i=0; i<${#value}; i++)); do
    char=${value:i:1}
    case "$char" in
      '"') printf '%s' '\\\"' ;;
      $'\\n') printf '%s' '\\n' ;;
      $'\\r') printf '%s' '\\r' ;;
      $'\\t') printf '%s' '\\t' ;;
      *) printf -v char_code '%d' "'$char"; if [ "$char_code" -eq 92 ]; then printf '%s' '\\\\'; elif [ "$char_code" -lt 32 ]; then printf '\\\\u%04x' "$char_code"; else printf '%s' "$char"; fi ;;
    esac
  done
  printf '"'
}

write_receipt() {
  local finished node
  finished=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
  node=${SLURMD_NODENAME:-unknown}
  {
    printf '{\\n'
    printf '  "schema": "ras-commander-apptainer-receipt/v1",\\n'
    printf '  "request_sha256": "%s",\\n' "$REQUEST_SHA256"
    printf '  "job_name": '; json_string "$JOB_NAME"; printf ',\\n'
    printf '  "slurm_job_id": '; json_string "$SLURM_JOB_ID"; printf ',\\n'
    printf '  "node": '; json_string "$node"; printf ',\\n'
    printf '  "container_identity": '; json_string "$CONTAINER_IDENTITY"; printf ',\\n'
    printf '  "apptainer_image_sha256": '; json_string "$IMAGE_SHA256"; printf ',\\n'
    printf '  "status": '; json_string "$STATUS"; printf ',\\n'
    printf '  "reason_code": '; json_string "$REASON"; printf ',\\n'
    printf '  "exit_code": %s,\\n' "$RC"
    printf '  "started_at": "%s",\\n' "$STARTED"
    printf '  "finished_at": "%s",\\n' "$finished"
    printf '  "elapsed_seconds": %s,\\n' "$((SECONDS - T0))"
    printf '  "num_cores": %s,\\n' "$NUM_CORES"
    printf '  "input_hashes": {%s\\n  },\\n' "$(inventory_json "$JOB_ROOT/inputs" "")"
    printf '  "outputs": {%s\\n  },\\n' "$(inventory_json "$OUT" "")"
    printf '  "copy_verified": %s,\\n' "$COPY_OK"
    printf '  "dss_output_rewrite": %s,\\n' "$DSS_OUTPUT_REWRITE"@SLIM_RECEIPT@
    printf '  "detail": '; json_string "$DETAIL"; printf '\\n'
    printf '}\\n'
  } > "$OUT/receipt.json"
}

copy_back() {
  mkdir -p "$OUT/project" "$OUT/logs" || return 1
  local f n sum
  for f in "$WORK"/*; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    n=$(basename "$f"); sum=$(sha_of "$f")
    # Unchanged staged inputs are not copied back; everything else is hash-verified.
    if grep -qxF "$sum  $n" "$SCRATCH/input.sha256"; then continue; fi
    cp -p "$f" "$OUT/project/$n" || return 1
    [ "$(sha_of "$OUT/project/$n")" = "$sum" ] || return 1
  done
  [ -f "$SCRATCH/engine.log" ] && cp -p "$SCRATCH/engine.log" "$OUT/logs/engine.log"
  return 0
}@SLIM_FUNCTIONS@

run_job() {
  [ "$(sha_of "$IMAGE")" = "$IMAGE_SHA256" ] || { REASON=IMAGE_MISMATCH; return 1; }
  [ "$(sha_of "$JOB_ROOT/engine.sh")" = "$ENGINE_SHA256" ] || { REASON=ENGINE_SCRIPT_MISMATCH; return 1; }
  (cd "$JOB_ROOT/inputs" && sha256sum --quiet -c SHA256SUMS) || { REASON=INPUT_MISMATCH; return 1; }
  mkdir -p "$WORK" "$SCRATCH/tmp" "$SCRATCH/control" || { REASON=SCRATCH_FAILED; return 1; }
  while read -r _ name; do
    cp -p "$JOB_ROOT/inputs/$name" "$WORK/$name" || { REASON=STAGE_FAILED; return 1; }
  done < "$JOB_ROOT/inputs/SHA256SUMS"
  cp -p "$JOB_ROOT/inputs/SHA256SUMS" "$SCRATCH/input.sha256"
  cp -p "$JOB_ROOT/engine.sh" "$SCRATCH/control/engine.sh"
  (cd "$WORK" && sha256sum --quiet -c "$SCRATCH/input.sha256") || { REASON=STAGE_MISMATCH; return 1; }
  @HOST_STACK@

  "$APPTAINER" exec --cleanenv \\
    --bind "$WORK:/job" --bind "$SCRATCH/control:/control:ro" --bind "$SCRATCH/tmp:/tmp" \\
    --pwd /job "$IMAGE" bash /control/engine.sh > "$SCRATCH/engine.log" 2>&1 &
  ENGINE_PID=$!
  wait "$ENGINE_PID"; RC=$?
  if [ "$TERMINATED" -eq 1 ]; then wait "$ENGINE_PID" 2>/dev/null; REASON=TERMINATED; return 1; fi
  if [ "$RC" -ne 0 ]; then REASON=COMPUTE_FAILED; return 1; fi
  REASON=COMPLETED
  return 0
}

run_job
JOB_OK=$?
mkdir -p "$JOB_ROOT/out" && mkdir "$OUT" || { echo "output directory exists: $OUT" >&2; exit 2; }
mkdir -p "$OUT/logs" || { echo "could not create output logs directory" >&2; exit 2; }
# Preserve scheduler stdout even when image/input/scratch staging fails before copy-back.
[ -f "$JOB_ROOT/slurm-$SLURM_JOB_ID.out" ] && cp -p "$JOB_ROOT/slurm-$SLURM_JOB_ID.out" "$OUT/logs/slurm-$SLURM_JOB_ID.out"
if [ -d "$WORK" ]; then@SLIM_CALL@
  if copy_back@SLIM_FALLBACK@; then COPY_OK=true; else REASON=COPY_BACK_FAILED; DETAIL="copy-back or hash verification failed"; fi
fi
if [ "$JOB_OK" -eq 0 ] && [ "$COPY_OK" = true ]; then STATUS=succeeded; RC=0; else STATUS=failed; [ "$RC" -ne 0 ] || RC=1; fi
[ "$STATUS" = succeeded ] || [ "$REASON" != COMPLETED ] || REASON=COPY_BACK_FAILED
write_receipt
(cd "$OUT" && find . -type f ! -name SHA256SUMS | LC_ALL=C sort | sed 's#^\\./##' | xargs -d '\\n' sha256sum > SHA256SUMS)
mv "$OUT" "$OUT_FINAL" || exit 2
# Failed scratch is preserved as diagnostic evidence; only a verified success is removed.
if [ "$STATUS" = succeeded ]; then rm -rf "$NODE_SCRATCH_ROOT/$SLURM_JOB_ID/ras"; fi
[ "$STATUS" = succeeded ]
"""


PREPARE_JOB_SCRIPT_TEMPLATE = """#!/bin/bash
@SBATCH@
set -u
umask 002
@MODULES@
JOB_ROOT=@JOB_ROOT@
IMAGE=@IMAGE@
IMAGE_SHA256=@IMAGE_SHA@
REQUEST_SHA256=@REQUEST_SHA@
NODE_SCRATCH_ROOT=@NODE_SCRATCH@
APPTAINER=@APPTAINER@
PYTHON=@PYTHON@
PROJECT_FILE=@PROJECT_FILE@
PLAN=@PLAN@
NUM_CORES=@CORES@
PREPARE_TIMEOUT=@TIMEOUT@
RAS_EXECUTABLE=@RAS_EXECUTABLE@
ARTIFACTS=(@ARTIFACTS@)
@ENVIRONMENT@
OUT_FINAL="$JOB_ROOT/out/$SLURM_JOB_ID"
OUT="$OUT_FINAL.partial"
SCRATCH="$NODE_SCRATCH_ROOT/$SLURM_JOB_ID/ras-prepare"
WORK="$SCRATCH/job"
RC=1; REASON=LAUNCH_FAILED; COPY_OK=false
WORKER_PID=""; TERMINATED=0
trap 'TERMINATED=1; [ -n "$WORKER_PID" ] && kill -TERM "$WORKER_PID" 2>/dev/null' TERM

sha_of() { sha256sum < "$1" | cut -d' ' -f1; }

run_prepare() {
  [ "$(sha_of "$IMAGE")" = "$IMAGE_SHA256" ] || { REASON=IMAGE_MISMATCH; return 1; }
  (cd "$JOB_ROOT/inputs" && sha256sum --quiet -c SHA256SUMS) || { REASON=INPUT_MISMATCH; return 1; }
  mkdir -p "$WORK" "$SCRATCH/tmp" || { REASON=SCRATCH_FAILED; return 1; }
  cp -a "$JOB_ROOT/inputs/." "$WORK/" && rm -f "$WORK/SHA256SUMS" || { REASON=STAGE_FAILED; return 1; }
  cp -p "$JOB_ROOT/inputs/SHA256SUMS" "$SCRATCH/input.sha256"
  (cd "$WORK" && sha256sum --quiet -c "$SCRATCH/input.sha256") || { REASON=STAGE_MISMATCH; return 1; }
  "$APPTAINER" exec --contain --cleanenv \\
    --bind "$WORK:/job" --bind "$SCRATCH/tmp:/tmp" --pwd /job "$IMAGE" \\
    "$PYTHON" -m ras_commander.remote.apptainer_prepare prepare \\
    --project "/job/$PROJECT_FILE" --plan "$PLAN" --num-cores "$NUM_CORES" \\
    --timeout "$PREPARE_TIMEOUT" --ras-executable "$RAS_EXECUTABLE" \\
    --request-sha256 "$REQUEST_SHA256" --receipt /job/.prepare_receipt.json @PREPARE_FLAGS@\\
    > "$SCRATCH/prepare.log" 2>&1 &
  WORKER_PID=$!
  wait "$WORKER_PID"; RC=$?
  if [ "$TERMINATED" -eq 1 ]; then wait "$WORKER_PID" 2>/dev/null; REASON=TERMINATED; return 1; fi
  if [ "$RC" -ne 0 ]; then REASON=PREPARE_FAILED; return 1; fi
  REASON=COMPLETED
  return 0
}

copy_back() {
  mkdir -p "$OUT/project" "$OUT/logs" || return 1
  local f rel sum
  while IFS= read -r -d '' f; do
    rel=${f#"$WORK"/}
    [ "$rel" = .prepare_receipt.json ] && continue
    sum=$(sha_of "$f")
    # Unchanged staged inputs are not copied back, except the solver artifacts,
    # which are always returned; everything copied is hash-verified.
    if [[ " ${ARTIFACTS[*]} " != *" $rel "* ]] && grep -qxF "$sum  $rel" "$SCRATCH/input.sha256"; then continue; fi
    mkdir -p "$OUT/project/$(dirname "$rel")" || return 1
    cp -p "$f" "$OUT/project/$rel" || return 1
    [ "$(sha_of "$OUT/project/$rel")" = "$sum" ] || return 1
  done < <(find "$WORK" -type f ! -type l -print0)
  if [ -f "$WORK/.prepare_receipt.json" ]; then
    cp -p "$WORK/.prepare_receipt.json" "$OUT/prepare_receipt.json" || return 1
  fi
  # Staged inputs the preparation removed (for example stale geometry preprocessing).
  while read -r _ rel; do
    [ -e "$WORK/$rel" ] || printf '%s\\n' "$rel"
  done < "$SCRATCH/input.sha256" > "$OUT/deleted_inputs.txt" || return 1
  [ -f "$SCRATCH/prepare.log" ] && cp -p "$SCRATCH/prepare.log" "$OUT/logs/prepare.log"
  return 0
}

run_prepare
JOB_OK=$?
mkdir -p "$JOB_ROOT/out" && mkdir "$OUT" || { echo "output directory exists: $OUT" >&2; exit 2; }
mkdir -p "$OUT/logs" || exit 2
[ -f "$JOB_ROOT/slurm-$SLURM_JOB_ID.out" ] && cp -p "$JOB_ROOT/slurm-$SLURM_JOB_ID.out" "$OUT/logs/slurm-$SLURM_JOB_ID.out"
if [ -d "$WORK" ]; then
  if copy_back; then COPY_OK=true; else REASON=COPY_BACK_FAILED; fi
fi
printf '{"request_sha256": "%s", "slurm_job_id": "%s", "reason_code": "%s", "exit_code": %s, "copy_verified": %s}\\n' \\
  "$REQUEST_SHA256" "$SLURM_JOB_ID" "$REASON" "$RC" "$COPY_OK" > "$OUT/job_status.json"
(cd "$OUT" && find . -type f ! -path ./SHA256SUMS -print0 | LC_ALL=C sort -z | sed -z 's#^\\./##' | xargs -0 sha256sum > SHA256SUMS)
mv "$OUT" "$OUT_FINAL" || exit 2
# The Wine prefix copy lives in $SCRATCH/tmp; remove scratch only after a verified success.
if [ "$JOB_OK" -eq 0 ] && [ "$COPY_OK" = true ]; then rm -rf "$SCRATCH"; exit 0; fi
exit 1
"""

# In-job result HDF slimming (opt-in, ``render_job(hdf_slim=...)``). When it is off, every
# @SLIM_*@ placeholder renders empty and job.sh is byte-identical to earlier releases, so
# existing request hashes do not change. When it is on, render_job stages the self-contained
# slim engine (ras_commander/hdf/_hdf_slim_engine.py) and the resolved policy JSON under
# ``hdf_slim/`` and pins both SHA-256 values in the request. The order inside the job is:
# hash the full solver HDF on node scratch, slim it (every kept object verified byte for
# byte), check the manifest against the full hash and the staged policy, swap the slim in on
# scratch only, copy back with the existing NAS re-hash, and keep scratch (with the full
# file) unless copy-back verified. Any failure copies the full file back as before.
_SLIM_BLOCK_PY = r'''import hashlib, json, os, sys
man_path, slim_path, out_dir, name, full_sha, full_bytes, rc, image_sha, policy_path = sys.argv[1:]
output_path = "project/" + name
manifest_path = "project/" + name[:-len(".hdf")] + ".hdf_slim.json"
def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(16 << 20), b""):
            h.update(b)
    return h.hexdigest()
def dump(suffix, value):
    with open(out_dir + "/" + name + suffix, "w", encoding="utf-8") as f:
        json.dump(value, f, sort_keys=True)
dump(".full.json", {"name": name, "bytes": int(full_bytes), "sha256": full_sha})
problems, m = [], {}
try:
    with open(man_path, encoding="utf-8") as f:
        m = json.load(f)
except Exception:
    problems.append("no slim manifest")
code = m.get("reason_code") or "HDF_SLIM_NO_MANIFEST"
if int(rc) != 0 or m.get("status") != "completed" or code != "HDF_SLIM_VERIFIED":
    problems.append("slim did not complete verified")
if m and m.get("schema") != "ras-commander-hdf-slim/v1":
    problems.append("unexpected manifest schema")
with open(policy_path, encoding="utf-8") as f:
    if m and m.get("policy") != json.load(f):
        problems.append("manifest policy differs from the staged policy")
src = m.get("source", {})
if src.get("sha256") != full_sha or src.get("bytes") != int(full_bytes) or src.get("name") != name:
    problems.append("manifest source differs from full_hdf")
if src.get("sha256_verified") is not True:
    problems.append("manifest source sha256 not verified")
if m.get("verification", {}).get("problem_count") != 0:
    problems.append("object verification reported problems")
slim_sha = None
if not problems:
    slim_sha = sha(slim_path)
    if slim_sha != m.get("output", {}).get("sha256") or m.get("output", {}).get("name") != name:
        problems.append("slim file differs from manifest output")
if problems and code == "HDF_SLIM_VERIFIED":
    code = "HDF_SLIM_RECEIPT_CHECK_FAILED"
# Used only if the job cannot publish this verified slim (scratch swap failure).
failed_code = code if problems else "HDF_SLIM_SWAP_FAILED"
failed = {"output_path": output_path, "status": "failed", "reason_code": failed_code,
          "problems": problems, "exit_code": int(rc), "copy_back_sha256_verified": False,
          "image_sha256": image_sha}
dump(".slim-failed.json", failed)
dump(".slim-copy-failed.json", {**failed, "reason_code": "HDF_SLIM_COPY_BACK_FAILED",
                                "problems": problems or ["slim copy-back not verified"]})
if problems:
    sys.exit(0)
root = m["policy"]["series_root"]
paths = [r["path"] for r in m["rechunked"]]
applied = {mesh: sorted(p for p in paths if p.startswith("/" + root + "/" + mesh + "/"))
           for mesh in m["meshes"]}
dump(".slim-completed.json", {
    "output_path": output_path, "status": "completed", "reason_code": "HDF_SLIM_VERIFIED",
    "manifest": {"path": manifest_path, "bytes": os.path.getsize(man_path),
                 "sha256": sha(man_path)},
    "bytes": m["output"]["bytes"], "sha256": slim_sha, "policy": m["policy"],
    "applied_keep": applied, "implementation_sha256": m["software"]["implementation_sha256"],
    "image_sha256": image_sha, "copy_back_sha256_verified": True,
})
'''

_SLIM_FUNCTIONS = r'''

SLIM_IMAGE=@SLIM_IMAGE@
SLIM_IMAGE_SHA256=@SLIM_IMAGE_SHA@
SLIM_ENGINE_SHA256=@SLIM_ENGINE_SHA@
SLIM_POLICY_SHA256=@SLIM_POLICY_SHA@
SLIM_NAME="$PROJECT.p$PLAN.hdf"; SLIM_MANIFEST="$PROJECT.p$PLAN.hdf_slim.json"
SLIM_SWAPPED=false; SLIM_COPY_FAILED=false

slim_restore_full() {  # Put the full HDF back in $WORK; the slim copy and its manifest are dropped.
  $SLIM_SWAPPED || return 1  # nothing swapped: a copy-back failure stays a failure, as without slim
  rm -f "$WORK/$SLIM_MANIFEST" "$OUT/project/$SLIM_MANIFEST"
  mv -f "$SCRATCH/full/$SLIM_NAME" "$WORK/$SLIM_NAME" || return 1
  SLIM_SWAPPED=false; SLIM_COPY_FAILED=true
  return 0
}

slim_fail_code() {  # Record why slimming did not complete; the full HDF is published.
  printf '{"output_path": "project/%s", "status": "failed", "reason_code": "%s", "copy_back_sha256_verified": false, "image_sha256": "%s"}' \
    "$SLIM_NAME" "$1" "$SLIM_IMAGE_SHA256" > "$SCRATCH/slim/$SLIM_NAME.slim-failed.json"
}

slim_results() {  # Never fails the job: on any problem the full HDF stays and is copied back.
  local f="$WORK/$SLIM_NAME" d="$SCRATCH/slim" c="$SCRATCH/control" full bytes rc
  [ -f "$f" ] && [ ! -L "$f" ] || return 0
  mkdir -p "$d" "$SCRATCH/full" || return 0
  full=$(sha_of "$f"); bytes=$(stat -c %s "$f")  # full identity, on scratch, before slimming
  printf '{"name": "%s", "bytes": %s, "sha256": "%s"}' "$SLIM_NAME" "$bytes" "$full" > "$d/$SLIM_NAME.full.json"
  slim_fail_code HDF_SLIM_IMAGE_MISMATCH
  # The solver image was verified by run_job; a separate slim image is verified here.
  if [ "$SLIM_IMAGE" != "$IMAGE" ]; then
    [ -f "$SLIM_IMAGE" ] && [ "$(sha_of "$SLIM_IMAGE")" = "$SLIM_IMAGE_SHA256" ] || return 0
  fi
  slim_fail_code HDF_SLIM_STAGING_FAILED
  cp -p "$JOB_ROOT/hdf_slim/hdf_slim_engine.py" "$JOB_ROOT/hdf_slim/hdf_slim_policy.json" "$c/" || return 0
  cat > "$c/slim_block.py" <<'SLIMPY' || return 0
@SLIM_BLOCK_PY@SLIMPY
  slim_fail_code HDF_SLIM_ENGINE_MISMATCH
  [ "$(sha_of "$c/hdf_slim_engine.py")" = "$SLIM_ENGINE_SHA256" ] || return 0
  [ "$(sha_of "$c/hdf_slim_policy.json")" = "$SLIM_POLICY_SHA256" ] || return 0
  slim_fail_code HDF_SLIM_RUNTIME_UNAVAILABLE
  "$APPTAINER" exec --cleanenv "$SLIM_IMAGE" python3 -c 'import h5py, numpy' >> "$d/slim.log" 2>&1 || return 0
  slim_fail_code HDF_SLIM_RECEIPT_CHECK_FAILED
  "$APPTAINER" exec --cleanenv --bind "$WORK:/in:ro" --bind "$d:/out" --bind "$SCRATCH/tmp:/tmp" \
    --bind "$c:/control:ro" "$SLIM_IMAGE" python3 /control/hdf_slim_engine.py \
    "/in/$SLIM_NAME" "/out/$SLIM_NAME" --manifest "/out/$SLIM_MANIFEST" \
    --policy-json /control/hdf_slim_policy.json >> "$d/slim.log" 2>&1
  rc=$?
  "$APPTAINER" exec --cleanenv --bind "$d:/out" --bind "$c:/control:ro" "$SLIM_IMAGE" \
    python3 /control/slim_block.py "/out/$SLIM_MANIFEST" "/out/$SLIM_NAME" /out "$SLIM_NAME" \
    "$full" "$bytes" "$rc" "$SLIM_IMAGE_SHA256" /control/hdf_slim_policy.json >> "$d/slim.log" 2>&1 || return 0
  [ -f "$d/$SLIM_NAME.slim-completed.json" ] || return 0
  # Swap on scratch only; the full file stays in $SCRATCH/full until copy-back is verified.
  mv "$f" "$SCRATCH/full/$SLIM_NAME" || return 0
  SLIM_SWAPPED=true
  { mv "$d/$SLIM_NAME" "$f" && cp -p "$d/$SLIM_MANIFEST" "$WORK/$SLIM_MANIFEST"; } \
    || { slim_restore_full; SLIM_COPY_FAILED=false; }
  return 0
}

slim_receipt_blocks() {  # full_hdf + hdf_slim; "completed" only after a verified copy-back
  local d="$SCRATCH/slim" slim
  [ -f "$d/$SLIM_NAME.full.json" ] || return 0
  if $SLIM_SWAPPED && [ "$COPY_OK" = true ]; then slim="$d/$SLIM_NAME.slim-completed.json"
  elif $SLIM_COPY_FAILED && [ -f "$d/$SLIM_NAME.slim-copy-failed.json" ]; then slim="$d/$SLIM_NAME.slim-copy-failed.json"
  else slim="$d/$SLIM_NAME.slim-failed.json"; fi
  printf '  "full_hdf": %s,\n  "hdf_slim": %s,\n' "$(cat "$d/$SLIM_NAME.full.json")" "$(cat "$slim")"
}'''

_SLIM_RECEIPT = '\n    slim_receipt_blocks'
_SLIM_CALL = '\n  [ "$JOB_OK" -eq 0 ] && slim_results'
_SLIM_FALLBACK = ' || { slim_restore_full && copy_back; }'
_SLIM_DIR = "hdf_slim"
_SLIM_ENGINE_FILE = "hdf_slim_engine.py"
_SLIM_POLICY_FILE = "hdf_slim_policy.json"


def _slim_policy_bytes(policy: Mapping[str, Any]) -> bytes:
    """Canonical staged policy JSON (the engine's ``--policy-json`` input)."""
    return (json.dumps(policy, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def _slim_spec(hdf_slim: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate and resolve the opt-in in-job slim settings; None keeps job.sh unchanged.

    Accepts ``{"policy": preset name | policy mapping, "extra_series": [...], "image":
    <absolute SIF path>, "image_sha256": <64 hex>}``; every key is optional. Without
    ``image`` the solver image runs the slim. Returns the request block: the resolved
    policy, the engine and staged-policy SHA-256 values, and the image pin (None for the
    solver image). Raises ValueError for unknown keys, a bad image pin or an invalid policy.
    """
    if hdf_slim is None:
        return None
    if not isinstance(hdf_slim, Mapping):
        raise TypeError("hdf_slim must be a mapping")
    unknown = set(hdf_slim) - {"policy", "extra_series", "image", "image_sha256"}
    if unknown:
        raise ValueError(f"hdf_slim: unknown keys {sorted(unknown)}")
    from .hdf.HdfSlim import HdfSlim, HdfSlimError

    try:
        policy = HdfSlim.get_policy(hdf_slim.get("policy"), hdf_slim.get("extra_series")).to_dict()
    except HdfSlimError as exc:
        raise ValueError(f"hdf_slim.policy: {exc}") from exc
    image, digest = hdf_slim.get("image"), hdf_slim.get("image_sha256")
    if image is None:
        if digest is not None:
            raise ValueError("hdf_slim.image_sha256 needs hdf_slim.image (the solver image is already pinned)")
    else:
        if not isinstance(image, str) or not image.startswith("/") or "\n" in image:
            raise ValueError("hdf_slim.image must be an absolute path on the compute node")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("hdf_slim.image_sha256 must be 64 lowercase hex characters")
    return {
        "policy": policy,
        "policy_sha256": hashlib.sha256(_slim_policy_bytes(policy)).hexdigest(),
        "engine_sha256": HdfSlim.implementation_sha256(),
        "image": image,
        "image_sha256": digest,
    }


def _stage_slim(job_directory: Path, spec: Mapping[str, Any]) -> None:
    """Write the pinned engine and policy files under ``job_directory/hdf_slim``."""
    from .hdf.HdfSlim import HdfSlim

    folder = job_directory / _SLIM_DIR
    folder.mkdir()
    shutil.copyfile(HdfSlim.engine_path(), folder / _SLIM_ENGINE_FILE)
    (folder / _SLIM_POLICY_FILE).write_bytes(_slim_policy_bytes(spec["policy"]))
    if (sha256_file(folder / _SLIM_ENGINE_FILE) != spec["engine_sha256"]
            or sha256_file(folder / _SLIM_POLICY_FILE) != spec["policy_sha256"]):
        raise RuntimeError("Staged hdf_slim files do not match the resolved slim settings")


def _check_staged_slim(job_directory: Path, request: Mapping[str, Any]) -> None:
    """Raise RuntimeError unless the staged hdf_slim files match the rendered request."""
    spec = request.get("hdf_slim")
    if spec is None:
        return
    folder = Path(job_directory) / _SLIM_DIR
    if (sha256_file(folder / _SLIM_ENGINE_FILE) != spec.get("engine_sha256")
            or sha256_file(folder / _SLIM_POLICY_FILE) != spec.get("policy_sha256")):
        raise RuntimeError("Staged hdf_slim files do not match rendered request")


def _slim_collect_problems(receipt: Mapping[str, Any], request: Mapping[str, Any],
                           collected: Path | None = None) -> list[str]:
    """Bind a receipt's ``full_hdf``/``hdf_slim`` blocks to the rendered request.

    With ``collected`` (the downloaded ``out/<jobid>`` folder), a completed slim's
    manifest file is also read and checked against the receipt.
    """
    spec = request.get("hdf_slim")
    slimmed = "hdf_slim" in receipt
    if spec is None:
        return ["receipt has hdf_slim blocks but the request did not enable slimming"] if slimmed else []
    if not slimmed:
        if receipt["status"] == "succeeded":
            return ["request enabled hdf_slim but the receipt has no hdf_slim blocks"]
        return []
    problems = []
    slim = receipt["hdf_slim"]
    if receipt["full_hdf"]["name"] != f"{request['project']}.p{request['plan']}.hdf":
        problems.append("receipt full_hdf is not the requested plan result")
    image_sha = spec["image_sha256"] or request["profile"]["apptainer_image_sha256"]
    if slim["image_sha256"] != image_sha:
        problems.append("receipt hdf_slim image SHA-256 does not match the rendered request")
    if slim["status"] == "completed" and (
            slim["implementation_sha256"] != spec["engine_sha256"] or slim["policy"] != spec["policy"]):
        problems.append("receipt hdf_slim engine or policy does not match the rendered request")
    if slim["status"] == "completed" and collected is not None:
        try:
            manifest = json.loads((collected / slim["manifest"]["path"]).read_text(encoding="utf-8"))
            source, output = manifest["source"], manifest["output"]
            consistent = (
                manifest["schema"] == "ras-commander-hdf-slim/v1"
                and manifest["status"] == "completed"
                and manifest["reason_code"] == "HDF_SLIM_VERIFIED"
                and source == {**receipt["full_hdf"], "sha256_verified": True}
                and output == {"name": receipt["full_hdf"]["name"], "bytes": slim["bytes"],
                               "sha256": slim["sha256"]}
                and manifest["policy"] == slim["policy"]
                and manifest["software"]["implementation_sha256"] == slim["implementation_sha256"]
                and manifest["verification"]["problem_count"] == 0
            )
        except (OSError, ValueError, KeyError, TypeError):
            consistent = False
        if not consistent:
            problems.append("collected hdf_slim manifest does not match the receipt")
    return problems


def _slim_values(spec: Mapping[str, Any] | None) -> dict[str, str]:
    """Placeholder values for JOB_SCRIPT_TEMPLATE; all empty when slimming is off."""
    if spec is None:
        return {"SLIM_RECEIPT": "", "SLIM_FUNCTIONS": "", "SLIM_CALL": "", "SLIM_FALLBACK": ""}
    image = '"$IMAGE"' if spec["image"] is None else shlex.quote(spec["image"])
    digest = '"$IMAGE_SHA256"' if spec["image"] is None else spec["image_sha256"]
    functions = (_SLIM_FUNCTIONS
                 .replace("@SLIM_BLOCK_PY@", _SLIM_BLOCK_PY)
                 .replace("@SLIM_ENGINE_SHA@", spec["engine_sha256"])
                 .replace("@SLIM_POLICY_SHA@", spec["policy_sha256"])
                 .replace("@SLIM_IMAGE_SHA@", digest)
                 .replace("@SLIM_IMAGE@", image))  # user-controlled path last: no re-expansion
    return {"SLIM_RECEIPT": _SLIM_RECEIPT, "SLIM_FUNCTIONS": functions,
            "SLIM_CALL": _SLIM_CALL, "SLIM_FALLBACK": _SLIM_FALLBACK}


def _fill(template: str, values: Mapping[str, str]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace(f"@{key}@", value)
    leftover = re.findall(r"@[A-Z_]+@", out)
    if leftover:
        raise RuntimeError(f"Unfilled template placeholders: {sorted(set(leftover))}")
    return out


def _stack_block(profile: ApptainerSiteProfile) -> str:
    """Stack settings the solver needs on large 2D meshes (SIGSEGV at the first wet step otherwise)."""
    lines = []
    if profile.stack_unlimited:
        lines.append("ulimit -s unlimited || { echo 'ulimit -s unlimited refused' >&2; exit 5; }")
    lines.append(f"export OMP_STACKSIZE={shlex.quote(profile.omp_stacksize)}")
    lines.append(f"export KMP_STACKSIZE={shlex.quote(profile.kmp_stacksize)}")
    return "\n".join(lines)


def _host_stack_block(profile: ApptainerSiteProfile) -> str:
    """Return the host-side limit check only when unlimited stack is requested."""
    if not profile.stack_unlimited:
        return ""
    return ('ulimit -s unlimited || { REASON=STACK_LIMIT_FAILED; '
            'DETAIL="host ulimit -s unlimited failed"; return 1; }')


def _render_engine_script(profile: ApptainerSiteProfile, project: str, plan: str, xtoken: str,
                          ctoken: Optional[str] = None) -> str:
    bin_ras = profile.layout == "bin_ras"
    cfile = profile.arguments == "cfile"
    if cfile and (not ctoken or profile.geom_preprocess):
        raise ValueError("cfile engine requires a .c## token and no geometry preprocessing")
    if bin_ras and not cfile:
        raise ValueError("bin_ras engine supports only the cfile solver arguments")
    if bin_ras:
        launch = _BIN_RAS_SOLVER_LAUNCH
    elif cfile:
        launch = _CANONICAL_CFILE_SOLVER_LAUNCH
    else:
        launch = _CANONICAL_SOLVER_LAUNCH
    return _fill(ENGINE_SCRIPT_TEMPLATE, {
        "PROJECT": shlex.quote(project),
        "PLAN": shlex.quote(plan),
        "XTOKEN": shlex.quote(xtoken),
        "CTOKEN_LINE": f"\nCTOKEN={shlex.quote(ctoken)}" if cfile else "",
        "SOLVER_LAUNCH": launch,
        "HECRAS_DIR": shlex.quote(profile.hecras_dir),
        "LD_LIBRARY_PATH": shlex.quote(":".join(profile.ld_library_path)),
        "CORES": str(profile.num_cores),
        "STACK": _stack_block(profile),
        "GEOM_PREPROCESS": _GEOM_PREPROCESS_BLOCK if profile.geom_preprocess else "",
    })


def _sbatch_directives(profile: ApptainerSiteProfile, job_name: str, remote_dir: str) -> str:
    lines = [f"#SBATCH --job-name={job_name}"]
    for flag, value in (("account", profile.account), ("partition", profile.partition),
                        ("qos", profile.qos), ("nodelist", profile.nodelist)):
        if value:
            lines.append(f"#SBATCH --{flag}={value}")
    lines += ["#SBATCH --nodes=1", "#SBATCH --ntasks=1",
              f"#SBATCH --cpus-per-task={profile.num_cores}"]
    if profile.slurm_memory:
        lines.append(f"#SBATCH --mem={profile.slurm_memory}")
    lines += [f"#SBATCH --time={profile.time_limit}",
              f"#SBATCH --output={remote_dir}/slurm-%j.out",
              "#SBATCH --signal=B:TERM@600"]
    return "\n".join(lines)


def _plan_geometry_token(project_folder: Path, project: str, plan: str) -> str:
    plan_file = project_folder / f"{project}.p{plan}"
    if not plan_file.is_file():
        raise FileNotFoundError(f"Plan file not found: {plan_file}")
    for line in plan_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Geom File="):
            match = re.search(r"(\d+)", line.split("=", 1)[1])
            if match:
                return f"x{match.group(1)}"
            break
    raise ValueError(f"No parseable 'Geom File=' entry in {plan_file}; refusing to guess the x-file")


def _check_layout_matches_hdf(tmp_hdf: Path, profile: ApptainerSiteProfile) -> None:
    """Refuse a tmp.hdf whose release does not match the profile's engine.

    A 5.x tmp.hdf needs the bin_ras engine and a 6.x+ tmp.hdf a canonical one; and the
    tmp.hdf release's solver-argument convention (``cfile`` before 6.3.1, ``tmphdf``
    from 6.3.1) must equal the profile's (so a 6.1 file is refused by a 6.6 profile
    and vice versa). Files without a parseable ``File Version`` are accepted.
    """
    import h5py

    from ._preprocess_validation import _hdf_ras_major_version
    from .RasCmdr import RasCmdr

    try:
        with h5py.File(str(tmp_hdf), "r", locking=False) as hdf:
            major = _hdf_ras_major_version(hdf)
            release = RasCmdr._ras_release_tuple(read_attr(hdf, "File Version", None))
    except (OSError, TypeError):
        return  # unreadable files are reported by check_solver_ready / later staging
    if profile.layout == "bin_ras" and major != 5:
        raise ValueError(
            f"{tmp_hdf} File Version does not identify HEC-RAS 5.x (major={major}); the bin_ras "
            "(HEC-RAS 5.0.7) engine needs a 5.0.7 Windows preprocessing output"
        )
    if profile.layout == "canonical" and major is not None and major < 6:
        raise ValueError(
            f"{tmp_hdf} was written by HEC-RAS {major}.x; profile ras_version "
            f"{profile.ras_version} uses the canonical engine. Use ras_version '5.0.7'."
        )
    convention = RasCmdr._linux_solver_arguments_for_release(release)
    if convention is not None and convention != profile.arguments:
        written = ".".join(str(part) for part in release)
        raise ValueError(
            f"{tmp_hdf} was written by HEC-RAS {written}, whose native solver takes "
            f"'{convention}' arguments; profile ras_version {profile.ras_version} uses "
            f"'{profile.arguments}'. Use a profile (ras_version/solver_arguments) that "
            "matches the release that preprocessed the plan."
        )


def _canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _decode_hdf_string(value: Any) -> str:
    """Decode one HDF scalar string without changing its stored representation."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").rstrip("\x00")
    return str(value).rstrip("\x00")


def _gridded_dss_dependency(source_tmp_hdf: Path) -> Optional[dict[str, Any]]:
    """Resolve the external DSS dependency declared by a gridded plan HDF.

    This is deliberately limited to a materialized ``Mode=Gridded`` and
    ``Source=DSS`` precipitation group.  The referenced DSS must be a regular
    local file relative to the source temporary HDF; a staging job never
    follows an absolute or ambiguous reference.
    """
    import h5py

    source_tmp_hdf = Path(source_tmp_hdf)
    precipitation_path = "Event Conditions/Meteorology/Precipitation"
    with h5py.File(source_tmp_hdf, "r", locking=False) as hdf:
        precipitation = hdf.get(precipitation_path)
        if precipitation is None:
            return None
        mode = _decode_hdf_string(read_attr(precipitation, "Mode", ""))
        source = _decode_hdf_string(read_attr(precipitation, "Source", ""))
        if mode.strip().casefold() != "gridded" or source.strip().casefold() != "dss":
            return None
        if "DSS Filename" not in precipitation.attrs:
            raise ValueError("Gridded DSS precipitation lacks a DSS Filename attribute")
        reference_value = read_attr(precipitation, "DSS Filename")
        reference = _decode_hdf_string(reference_value).strip()
        pathname = _decode_hdf_string(
            read_attr(precipitation, "DSS Pathname", "")
        ).strip()
        if not reference:
            raise ValueError("Gridded DSS precipitation has an empty DSS Filename")
        if not pathname:
            raise ValueError("Gridded DSS precipitation lacks a DSS Pathname attribute")
        windows_path = PureWindowsPath(reference)
        if (
            windows_path.is_absolute()
            or windows_path.drive
            or windows_path.root
            or Path(reference.replace("\\", "/")).is_absolute()
        ):
            raise ValueError(
                "Gridded DSS Filename must be relative to the source temporary HDF"
            )
        parts = windows_path.parts
        if not parts:
            raise ValueError("Gridded DSS Filename has no usable path components")
        source_dss = (source_tmp_hdf.parent / Path(*parts)).resolve()
        try:
            source_dss.relative_to(source_tmp_hdf.parent.resolve().parent)
        except ValueError as exc:
            raise ValueError(
                "Gridded DSS Filename escapes the source project's parent directory"
            ) from exc
        if (
            source_dss.suffix.casefold() != ".dss"
            or not source_dss.is_file()
            or source_dss.is_symlink()
        ):
            raise FileNotFoundError(
                "Gridded DSS dependency must be a regular existing .dss file: "
                f"{source_dss}"
            )
        attr_dtype = precipitation.attrs.get_id("DSS Filename").dtype
        capacity = attr_dtype.itemsize if attr_dtype.kind == "S" else None

    source_sha256 = sha256_file(source_dss)
    # h5py's fixed-string attribute ``modify`` path reserves one NUL byte.
    # Retain that byte so exact staged-name readback works for native S25
    # attributes while keeping a collision-resistant digest-derived basename.
    max_digest_chars = 20 if capacity is None else min(20, capacity - 6)
    if max_digest_chars < 12:
        raise ValueError(
            "DSS Filename attribute cannot hold a collision-resistant staged name"
        )
    staged_name = f"d{source_sha256[:max_digest_chars]}.dss"
    if not _SAFE_NAME.fullmatch(staged_name):  # defensive; name is digest-derived
        raise ValueError(f"Derived staged DSS filename is unsafe: {staged_name!r}")
    return {
        "source_reference": reference,
        "source_path": str(source_dss),
        "source_sha256": source_sha256,
        "source_size_bytes": source_dss.stat().st_size,
        "staged_name": staged_name,
        "dss_pathname": pathname,
        "filename_capacity": capacity,
    }


def _stage_gridded_dss_dependency(
    source_tmp_hdf: Path,
    staged_tmp_hdf: Path,
    inputs: Path,
    dependency: Mapping[str, Any],
) -> dict[str, Any]:
    """Copy one declared DSS and rebind only the staged HDF's filename attr."""
    import h5py
    import numpy as np

    source_dss = Path(str(dependency["source_path"]))
    staged_name = str(dependency["staged_name"])
    staged_dss = Path(inputs) / staged_name
    if staged_dss.exists():
        raise FileExistsError(f"Staged DSS filename collision: {staged_dss.name}")
    if sha256_file(source_dss) != dependency["source_sha256"]:
        raise RuntimeError("Gridded DSS dependency changed while the job was being rendered")
    _copy_keeping_times(source_dss, staged_dss)
    staged_sha256 = sha256_file(staged_dss)
    if staged_sha256 != dependency["source_sha256"]:
        raise RuntimeError("Staged gridded DSS hash does not match its source dependency")

    precipitation_path = "Event Conditions/Meteorology/Precipitation"
    preserve_names = ("Mode", "Source", "DSS Pathname", "Ratio")
    with h5py.File(staged_tmp_hdf, "r+", locking=False) as hdf:
        precipitation = hdf.get(precipitation_path)
        if precipitation is None or "DSS Filename" not in precipitation.attrs:
            raise ValueError("Staged HDF lost its gridded DSS Filename attribute")
        before_reference = _decode_hdf_string(
            precipitation.attrs["DSS Filename"]
        ).strip()
        if before_reference != dependency["source_reference"]:
            raise ValueError("Staged HDF DSS Filename differs from the resolved source reference")
        preserved = {
            name: precipitation.attrs.get(name)
            for name in preserve_names
        }
        attr_dtype = precipitation.attrs.get_id("DSS Filename").dtype
        encoded_name = staged_name.encode("utf-8")
        if attr_dtype.kind == "S":
            if len(encoded_name) > attr_dtype.itemsize:
                raise ValueError("Staged DSS filename exceeds the HDF attribute capacity")
            precipitation.attrs.modify("DSS Filename", np.bytes_(encoded_name))
        else:
            precipitation.attrs.modify("DSS Filename", staged_name)
        hdf.flush()

    with h5py.File(staged_tmp_hdf, "r", locking=False) as hdf:
        precipitation = hdf.get(precipitation_path)
        if precipitation is None:
            raise ValueError("Staged HDF lacks its precipitation group after rebinding")
        readback = _decode_hdf_string(precipitation.attrs.get("DSS Filename", "")).strip()
        if readback != staged_name:
            raise ValueError("Staged HDF DSS Filename did not persist exactly")
        for name, value in preserved.items():
            current = precipitation.attrs.get(name)
            if not np.array_equal(np.asarray(current), np.asarray(value)):
                raise ValueError(f"Staged HDF changed precipitation attribute {name!r}")
    return {
        **dict(dependency),
        "staged_sha256": staged_sha256,
        "staged_size_bytes": staged_dss.stat().st_size,
    }


def _rewrite_windows_dss_output(flow_path: Path, project_name: str) -> Optional[dict[str, str]]:
    """Rewrite a requested Windows DSS output path in the staged flow file only."""
    lines = flow_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not _WRITE_DSS_FILE.fullmatch(line.rstrip("\n")):
            continue
        for candidate_index in range(index + 1, len(lines)):
            candidate = lines[candidate_index]
            source_path = candidate.strip()
            if not source_path:
                continue
            if not _WINDOWS_ABSOLUTE_DSS.fullmatch(source_path):
                break
            replacement = f"{project_name}.dss"
            indent = candidate[:len(candidate) - len(candidate.lstrip())]
            ending = "\n" if candidate.endswith("\n") else ""
            lines[candidate_index] = f"{indent}{replacement}{ending}"
            flow_path.write_text("".join(lines), encoding="utf-8", newline="\n")
            return {
                "input": flow_path.name,
                "source_path": source_path,
                "staged_path": replacement,
            }
    return None


def _job_script_request_hash(script: str) -> str:
    """Hash the job script with its self-referential request value normalized."""
    normalized = re.sub(r"^(REQUEST_SHA256=).*$", r"\1<REQUEST_SHA256>", script,
                        flags=re.MULTILINE)
    normalized = re.sub(r"attempt-[0-9a-f]{32}", "attempt-<ATTEMPT_ID>", normalized)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _expected_simulation_end(tmp_hdf: Path) -> str:
    """Read the authoritative planned end time carried by the compiled HDF."""
    import h5py

    with h5py.File(tmp_hdf, "r", locking=False) as hdf:
        info = hdf.get("Plan Data/Plan Information")
        value = read_attr(info, "Simulation End Time", None) if info is not None else None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value.strip() or value.strip().casefold() == "unknown":
        raise ValueError("Compiled plan HDF lacks a usable Plan Data/Plan Information Simulation End Time")
    return value.strip()


def _load_request(job: ApptainerJob) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and validate the immutable render evidence before an external action."""
    payload = json.loads((Path(job.job_directory) / "job.json").read_text(encoding="utf-8"))
    request = payload.get("request")
    if not isinstance(request, dict) or _canonical_sha256(request) != job.request_sha256:
        raise RuntimeError("Rendered request evidence is missing or does not match this job handle")
    inputs = request.get("input_hashes")
    if not isinstance(inputs, dict) or not inputs:
        raise RuntimeError("Rendered request has no staged input hashes")
    input_dir = Path(job.job_directory) / "inputs"
    safe_name = _safe_input_path if request.get("schema") == PREPARE_JOB_SCHEMA else (
        lambda value: bool(_SAFE_NAME.fullmatch(str(value))))
    for name, digest in inputs.items():
        path = input_dir / name
        if not safe_name(name) or sha256_file(path) != digest:
            raise RuntimeError(f"Staged input does not match rendered request: {name}")
    manifest = input_dir / "SHA256SUMS"
    if sha256_file(manifest) != request.get("input_manifest_sha256"):
        raise RuntimeError("Staged SHA256SUMS does not match rendered request")
    engine = Path(job.job_directory) / "engine.sh"
    if request.get("schema") == JOB_SCHEMA and sha256_file(engine) != request.get("engine_sha256"):
        raise RuntimeError("Staged engine.sh does not match rendered request")
    _check_staged_slim(Path(job.job_directory), request)
    script = Path(job.job_directory) / "job.sh"
    script_text = script.read_text(encoding="utf-8")
    if _job_script_request_hash(script_text) != request.get("job_sha256"):
        raise RuntimeError("Staged job.sh does not match rendered request")
    if sha256_file(script) != payload.get("job_file_sha256"):
        raise RuntimeError("Staged job.sh file hash changed after rendering")
    return request, payload


def _remote_input_check_command(remote: str, request: Mapping[str, Any]) -> str:
    """Return a shell fragment that verifies expected hashes, not remote metadata."""
    checks = "".join(
        f"{request['input_hashes'][name]}  {name}\n" for name in sorted(request["input_hashes"])
    )
    return (
        f"cd {shlex.quote(remote)}/inputs && "
        f"test \"$(sha256sum SHA256SUMS | cut -d' ' -f1)\" = {shlex.quote(str(request['input_manifest_sha256']))} && "
        f"printf %s {shlex.quote(checks)} | sha256sum --quiet -c -"
    )


def _normal_time(value: Any) -> str:
    """Canonicalize HEC-RAS timestamps, including its end-of-day ``2400`` spelling."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = " ".join(str(value).upper().split())
    parts = text.split()
    if len(parts) != 2:
        return text
    clock = parts[1].replace(":", "")
    if not clock.isdigit() or len(clock) not in {3, 4, 6}:
        return text
    if len(clock) == 3:
        clock = f"0{clock}"
    if len(clock) == 4:
        clock += "00"
    hour, minute, second = int(clock[:2]), int(clock[2:4]), int(clock[4:])
    if hour > 24 or minute > 59 or second > 59 or (hour == 24 and (minute or second)):
        return text
    try:
        parsed = datetime.strptime(parts[0], "%d%b%Y")
    except ValueError:
        return text
    canonical = parsed + timedelta(hours=hour, minutes=minute, seconds=second)
    return canonical.strftime("%d%b%Y %H:%M:%S").upper()


def _validate_collected_solve(destination: Path, job: ApptainerJob,
                              expected_end: str) -> Optional[str]:
    """Validate the promoted solve artifact, including its exact final time."""
    from .RasCmdr import RasCmdr

    result_hdf = destination / "project" / f"{job.project_name}.p{job.plan_number}.hdf"
    solver_log = destination / "project" / "solver.log"
    ok, reason = RasCmdr._validate_linux_solve(solver_log, result_hdf, job.plan_number)
    if not ok:
        return reason
    try:
        import h5py

        stamps: list[str] = []
        with h5py.File(result_hdf, "r", locking=False) as hdf:
            def collect_stamps(name: str, node: Any) -> None:
                if (isinstance(node, h5py.Dataset) and name.startswith("Results/Unsteady/")
                        and name.endswith("Time Date Stamp") and node.size):
                    stamps.append(_normal_time(node[-1]))
            hdf.visititems(collect_stamps)
        if _normal_time(expected_end) not in stamps:
            return f"result HDF does not contain expected final simulation time {expected_end!r}"
    except Exception as exc:
        return f"could not validate final simulation time: {exc}"
    return None


# --------------------------------------------------------------------------
# Public static API
# --------------------------------------------------------------------------

class RasApptainer:
    """Static namespace for native HEC-RAS unsteady execution via Slurm + Apptainer."""

    @staticmethod
    @log_call
    def check_solver_ready(tmp_hdf: Union[str, Path], *, geom_preprocess: bool = False) -> list[str]:
        """Return pre-submit solver-readiness findings for a completed tmp.hdf."""
        return check_solver_ready(tmp_hdf, geom_preprocess=geom_preprocess)

    @staticmethod
    @log_call
    def load_profile(path: Union[str, Path]) -> ApptainerSiteProfile:
        """Load and validate a site profile JSON; unknown fields are rejected."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return RasApptainer.profile_from_dict(data)

    @staticmethod
    def profile_from_dict(data: Mapping[str, Any]) -> ApptainerSiteProfile:
        if not isinstance(data, Mapping):
            raise ApptainerProfileError(["profile must be a JSON object"])
        data = dict(data)
        problems: list[str] = []
        schema = data.pop("schema", PROFILE_SCHEMA)
        if schema != PROFILE_SCHEMA:
            problems.append(f"unsupported schema {schema!r} (expected {PROFILE_SCHEMA!r})")
        data = {k: v for k, v in data.items() if not k.startswith("_")}  # "_comment" keys
        known = {f.name for f in fields(ApptainerSiteProfile)}
        for key in sorted(set(data) - known):
            problems.append(f"unknown field {key!r}")
        for f in fields(ApptainerSiteProfile):
            if f.default is MISSING and f.default_factory is MISSING and f.name not in data:
                problems.append(f"missing required field {f.name!r}")
        if problems:
            raise ApptainerProfileError(problems)
        return ApptainerSiteProfile(**data)

    @staticmethod
    def pull_command(profile: ApptainerSiteProfile) -> str:
        """The one-time, administrator-run command that creates the shared SIF (not executed here).

        Run it on a node, then record the printed SHA-256 in the profile
        (``apptainer_image_sha256`` and ``container_identity: sif:sha256:<digest>``).
        """
        return (f"{shlex.quote(profile.apptainer_executable)} pull {shlex.quote(profile.image)} "
                f"{shlex.quote(profile.oci_source)} && sha256sum {shlex.quote(profile.image)}")

    @staticmethod
    @log_call
    def render_job(
        project_folder: Union[str, Path],
        project_name: str,
        plan_number: Union[str, int],
        profile: ApptainerSiteProfile,
        job_directory: Union[str, Path],
        check_inputs: bool = True,
        hdf_slim: Mapping[str, Any] | None = None,
    ) -> ApptainerJob:
        """Stage Windows-preprocessed artifacts and write the sbatch script. No SSH.

        With ``check_inputs`` (default) the local tmp.hdf is first verified solver-ready
        (:func:`check_solver_ready`); ``InputCheckError`` is raised before anything is staged.

        ``hdf_slim`` (opt-in, default None) writes a lossless slim copy of the result plan HDF
        on node scratch before copy-back (see :class:`~ras_commander.hdf.HdfSlim`), so the
        full file never reaches shared storage. Keys, all optional: ``policy`` (preset name,
        default ``"inundation-mapping"``, or a policy mapping), ``extra_series`` (additional
        required series), and ``image`` plus ``image_sha256`` (absolute SIF path on the node
        and its 64-hex digest) to slim in a separate image instead of the solver image. The
        image must provide ``python3`` with h5py and numpy. The policy is validated here
        (``ValueError`` before anything is staged); the engine file and resolved policy JSON
        are staged under ``hdf_slim/`` and their SHA-256 values, the policy and the image pin
        become ``request["hdf_slim"]``, so slim and full jobs never share a request hash.

        The receipt gains two top-level blocks for ``project/<project>.p<plan>.hdf``:
        ``full_hdf`` {name, bytes, sha256}, hashed on scratch before slimming, and
        ``hdf_slim`` {output_path, status, reason_code, copy_back_sha256_verified,
        image_sha256, ...}. ``status`` is ``completed`` (HDF_SLIM_VERIFIED, plus manifest
        {path, bytes, sha256} for ``project/<project>.p<plan>.hdf_slim.json``, slim bytes and
        sha256, policy, per-mesh ``applied_keep`` and implementation_sha256) only when the
        slim copy-back re-hash passed; otherwise ``failed`` with a reason code, and the full
        file was copied back as without slimming. With ``hdf_slim=None`` job.sh and request
        hashes are unchanged.

        Writes ``job_directory`` containing ``inputs/`` (tmp.hdf, .b, .x with LF line
        endings, any declared external gridded-DSS input, and ``SHA256SUMS``),
        ``engine.sh``, ``job.sh`` and ``job.json``. The source project is never
        modified.

        For ``cfile`` releases (before 6.3.1: 5.0.7, 6.1) the non-empty computed-geometry
        ``<project>.c<geom>`` file is also required and staged byte-for-byte (it is binary),
        the compiled-HDF core attributes are left untouched (OMP/MKL_NUM_THREADS still set
        the threads), and the engine runs ``rasUnsteady64 <project>.c<geom> b<plan>``
        (``bin_ras`` layout, 5.0.7) or ``RasUnsteady <project>.c<geom> b<plan>``
        (canonical layout, 6.1) in the job directory.
        """
        project_folder = Path(project_folder)
        job_directory = Path(job_directory)
        plan = f"{int(plan_number):02d}" if not isinstance(plan_number, str) else plan_number
        if not _PLAN_NUMBER.fullmatch(plan):
            raise ValueError("plan_number must be two digits, e.g. '01'")
        if not _SAFE_NAME.fullmatch(project_name):
            raise ValueError("project_name must contain only letters, digits, '.', '_' and '-'")
        slim_spec = _slim_spec(hdf_slim)
        xtoken = _plan_geometry_token(project_folder, project_name, plan)
        bin_ras = profile.layout == "bin_ras"
        cfile = profile.arguments == "cfile"
        # Pre-6.3.1 releases consume the computed geometry (.c##) and are invoked with it
        # (CLB-886).
        ctoken = f"c{xtoken[1:]}" if cfile else None
        names = [f"{project_name}.p{plan}.tmp.hdf", f"{project_name}.b{plan}",
                 f"{project_name}.{xtoken}"]
        if ctoken:
            names.append(f"{project_name}.{ctoken}")
        missing = [n for n in names if not (project_folder / n).is_file()]
        if missing:
            raise FileNotFoundError(
                f"Missing Windows preprocessing artifacts in {project_folder}: {missing}. "
                "Run RasPreprocess.preprocess_plan() first."
            )
        if ctoken and (project_folder / names[3]).stat().st_size == 0:
            raise ValueError(
                f"Computed-geometry file {project_folder / names[3]} is empty; the HEC-RAS "
                f"{profile.ras_version} solver requires it. Re-run "
                "RasPreprocess.preprocess_plan() on Windows."
            )
        _check_layout_matches_hdf(project_folder / names[0], profile)
        if job_directory.exists() and any(job_directory.iterdir()):
            raise FileExistsError(f"job_directory must be new or empty: {job_directory}")
        if check_inputs:
            problems = check_solver_ready(project_folder / names[0], geom_preprocess=profile.geom_preprocess)
            if problems:
                raise InputCheckError(project_folder / names[0], problems)
        gridded_dss_dependency = _gridded_dss_dependency(project_folder / names[0])
        inputs = job_directory / "inputs"
        inputs.mkdir(parents=True, exist_ok=True)

        source_hashes: dict[str, str] = {}
        for name in names:
            source = project_folder / name
            source_hashes[name] = sha256_file(source)
            binary = name.endswith(".hdf") or name == f"{project_name}.{ctoken}"
            data = source.read_bytes() if not binary else None
            if data is None:
                # Large HDF / binary computed geometry: stream copy, never text-converted.
                _copy_keeping_times(source, inputs / name)
            else:
                (inputs / name).write_bytes(data.replace(b"\r\n", b"\n"))  # LF for Linux solver
        input_names = list(names)
        staged_gridded_dss = None
        if gridded_dss_dependency is not None:
            staged_gridded_dss = _stage_gridded_dss_dependency(
                project_folder / names[0],
                inputs / names[0],
                inputs,
                gridded_dss_dependency,
            )
            staged_name = str(staged_gridded_dss["staged_name"])
            source_hashes[staged_name] = str(staged_gridded_dss["source_sha256"])
            input_names.append(staged_name)
        dss_output_rewrite = _rewrite_windows_dss_output(inputs / names[1], project_name)
        # RasUnsteady reads these compiled-HDF attributes, not merely OMP/MKL.
        # The source tmp.hdf is immutable; only the staged copy is rewritten.
        from .RasCmdr import RasCmdr
        if bin_ras:
            # Mirrors RasCmdr.compute_plan_linux: 5.0.7 has no compiled-HDF core attributes
            # to rewrite; threads come from OMP/MKL_NUM_THREADS in engine.sh.
            core_evidence = {"skipped": "bin_ras (HEC-RAS 5.0.7): compiled-HDF core "
                             "attributes are not rewritten; OMP/MKL_NUM_THREADS set the threads",
                             "num_cores": profile.num_cores}
        elif cfile:
            # Mirrors RasCmdr.compute_plan_linux: pre-6.3.1 releases are not known to read
            # the compiled-HDF core attributes; threads come from OMP/MKL_NUM_THREADS.
            core_evidence = {"skipped": f"cfile (HEC-RAS {profile.ras_version}): compiled-HDF "
                             "core attributes are not rewritten; OMP/MKL_NUM_THREADS set the "
                             "threads", "num_cores": profile.num_cores}
        else:
            core_evidence = RasCmdr._set_linux_hdf_num_cores(inputs / names[0], profile.num_cores)
        if check_inputs:
            problems = check_solver_ready(
                inputs / names[0], geom_preprocess=profile.geom_preprocess
            )
            if problems:
                raise InputCheckError(inputs / names[0], problems)
        # The line-ending conversion above and the rebinding, DSS-output, and core-count edits
        # all rewrite staged copies, so restore the source times only once staging is finished.
        # HEC-RAS compares these times to decide whether preprocessor outputs are current.
        for name in names:
            _keep_source_times(project_folder / name, inputs / name)
        staged = {n: sha256_file(inputs / n) for n in input_names}
        (inputs / "SHA256SUMS").write_text(
            "".join(f"{staged[n]}  {n}\n" for n in sorted(input_names)), encoding="utf-8", newline="\n")
        manifest_sha = sha256_file(inputs / "SHA256SUMS")

        engine = _render_engine_script(profile, project_name, plan, xtoken, ctoken)
        (job_directory / "engine.sh").write_text(engine, encoding="utf-8", newline="\n")
        engine_sha = sha256_file(job_directory / "engine.sh")
        if slim_spec is not None:
            _stage_slim(job_directory, slim_spec)

        profile_view = profile.to_dict()
        for local_only in ("identity_file", "known_hosts_file"):
            profile_view.pop(local_only, None)
        # Job names intentionally do not encode the request: the normalized script hash below
        # is part of the request, and a unique attempt path prevents staging collisions.
        job_name = f"{profile.site_name}-{project_name}-p{plan}"[:128]
        if not _TOKEN.fullmatch(job_name):
            raise ValueError(f"Derived job name is not a safe Slurm token: {job_name!r}")
        attempt_id = uuid.uuid4().hex
        remote_dir = f"{profile.scratch_root.rstrip('/')}/{job_name}/attempt-{attempt_id}"

        env_lines = "\n".join(f"export {k}={shlex.quote(str(v))}"
                              for k, v in sorted(profile.environment.items()))
        module_lines = "\n".join(f"module load {shlex.quote(m)}" for m in profile.modules)
        script_values = {
            "SBATCH": _sbatch_directives(profile, job_name, remote_dir),
            "MODULES": module_lines,
            "JOB_ROOT": shlex.quote(remote_dir),
            "IMAGE": shlex.quote(profile.image),
            "IMAGE_SHA": profile.apptainer_image_sha256,
            "ENGINE_SHA": engine_sha,
            "REQUEST_SHA": "<REQUEST_SHA256>",
            "JOB_NAME": shlex.quote(job_name),
            "IDENTITY": shlex.quote(profile.container_identity),
            "CORES": str(profile.num_cores),
            "NODE_SCRATCH": shlex.quote(profile.node_scratch_root.rstrip("/")),
            "APPTAINER": shlex.quote(profile.apptainer_executable),
            "PROJECT": shlex.quote(project_name),
            "PLAN": shlex.quote(plan),
            "XTOKEN": shlex.quote(xtoken),
            "DSS_OUTPUT_REWRITE": shlex.quote(json.dumps(dss_output_rewrite, separators=(",", ":"))),
            "HOST_STACK": _host_stack_block(profile),
            "ENVIRONMENT": env_lines,
            **_slim_values(slim_spec),
        }
        template_job_sha = _job_script_request_hash(_fill(JOB_SCRIPT_TEMPLATE, script_values))
        request = {
            "schema": JOB_SCHEMA, "project": project_name, "plan": plan, "xtoken": xtoken,
            "input_hashes": staged, "input_manifest_sha256": manifest_sha,
            "engine_sha256": engine_sha, "job_sha256": template_job_sha,
            "expected_simulation_end": _expected_simulation_end(inputs / names[0]),
            "dss_output_rewrite": dss_output_rewrite,
            "gridded_dss_input": staged_gridded_dss,
            "profile": profile_view,
        }
        if bin_ras:
            # Extra fields only for bin_ras so canonical request hashes are unchanged.
            request.update({"native_layout": "bin_ras", "ctoken": ctoken})
        elif cfile:
            # Canonical libs + pre-6.3.1 arguments (6.1); tmphdf request hashes are unchanged.
            request.update({"native_layout": "canonical", "solver_arguments": "cfile",
                            "ctoken": ctoken})
        if slim_spec is not None:
            # Only when enabled, so requests without slimming keep their hashes.
            request["hdf_slim"] = slim_spec
        request_sha = _canonical_sha256(request)
        script_values["REQUEST_SHA"] = request_sha
        script = _fill(JOB_SCRIPT_TEMPLATE, script_values)
        (job_directory / "job.sh").write_text(script, encoding="utf-8", newline="\n")

        job = ApptainerJob(
            job_name=job_name, request_sha256=request_sha, job_directory=job_directory,
            remote_directory=remote_dir, project_name=project_name, plan_number=plan,
            geometry_token=xtoken, attempt_id=attempt_id,
        )
        RasApptainer._persist(job, extra={
            "source_input_sha256": source_hashes, "staged_input_sha256": staged,
            "core_evidence": core_evidence, "profile": profile_view, "request": request,
            "job_file_sha256": sha256_file(job_directory / "job.sh"),
        })
        return job

    @staticmethod
    @log_call
    def render_prepare_job(
        project_folder: Union[str, Path],
        project_name: str,
        plan_number: Union[str, int],
        profile: ApptainerSiteProfile,
        job_directory: Union[str, Path],
    ) -> ApptainerJob:
        """Stage a complete project for Wine preprocessing on Slurm. No SSH.

        The job runs ``RasPreprocess.preprocess_plan`` under Windows Python in
        the profile's ``prepare_image`` (a Wine executor SIF), with the plan's
        solver cores set to ``profile.num_cores``. Submit it with
        :meth:`submit`, then use :meth:`collect_prepare` and
        :meth:`render_job` on the prepared project it returns.

        Every regular file below ``project_folder`` is staged with its relative
        path (terrain and other subfolders included); external dependencies
        outside the folder are not followed. Writes ``inputs/`` with
        ``SHA256SUMS``, ``job.sh`` and ``job.json``.

        Raises:
            ApptainerProfileError: If the profile has no ``prepare_image``.
            ValueError: If names are unsafe or a staged path is unsupported.
            FileNotFoundError: If the project or plan file is missing.
            FileExistsError: If ``job_directory`` is not new or empty.
        """
        if profile.prepare_image is None or profile.prepare_image_sha256 is None:
            raise ApptainerProfileError(["render_prepare_job requires prepare_image and prepare_image_sha256"])
        project_folder = Path(project_folder)
        job_directory = Path(job_directory)
        plan = f"{int(plan_number):02d}" if not isinstance(plan_number, str) else plan_number
        if not _PLAN_NUMBER.fullmatch(plan):
            raise ValueError("plan_number must be two digits, e.g. '01'")
        if not _SAFE_NAME.fullmatch(project_name):
            raise ValueError("project_name must contain only letters, digits, '.', '_' and '-'")
        project_file = project_folder / f"{project_name}.prj"
        if not project_file.is_file():
            raise FileNotFoundError(f"Project file not found: {project_file}")
        xtoken = _plan_geometry_token(project_folder, project_name, plan)
        if job_directory.exists() and any(job_directory.iterdir()):
            raise FileExistsError(f"job_directory must be new or empty: {job_directory}")
        links = [path for path in project_folder.rglob("*") if path.is_symlink()]
        if links:
            raise ValueError(f"Project trees cannot contain symbolic links: {links[0]}")
        sources = sorted(
            (path for path in project_folder.rglob("*") if path.is_file()),
            key=lambda path: path.relative_to(project_folder).as_posix(),
        )
        inputs = job_directory / "inputs"
        inputs.mkdir(parents=True, exist_ok=True)
        staged: dict[str, str] = {}
        for source in sources:
            relative = source.relative_to(project_folder).as_posix()
            if relative == "SHA256SUMS" or not _safe_input_path(relative):
                raise ValueError(f"Unsupported project path for staging: {relative!r}")
            destination = inputs / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            _copy_keeping_times(source, destination)
            staged[relative] = sha256_file(destination)
        (inputs / "SHA256SUMS").write_text(
            "".join(f"{staged[n]}  {n}\n" for n in sorted(staged)), encoding="utf-8", newline="\n")
        manifest_sha = sha256_file(inputs / "SHA256SUMS")

        ras_executable = profile.prepare_ras_executable or (
            f"C:\\Program Files (x86)\\HEC\\HEC-RAS\\{profile.ras_version}\\Ras.exe")
        if not _WINDOWS_EXECUTABLE.fullmatch(ras_executable):
            raise ValueError(f"Derived Windows HEC-RAS path is unsupported: {ras_executable!r}")
        profile_view = profile.to_dict()
        for local_only in ("identity_file", "known_hosts_file"):
            profile_view.pop(local_only, None)
        job_name = f"{profile.site_name}-{project_name}-p{plan}-prep"[:128]
        if not _TOKEN.fullmatch(job_name):
            raise ValueError(f"Derived job name is not a safe Slurm token: {job_name!r}")
        attempt_id = uuid.uuid4().hex
        remote_dir = f"{profile.scratch_root.rstrip('/')}/{job_name}/attempt-{attempt_id}"
        # Releases before 6.3.1 also hand the .c## computed geometry to the solver.
        computed_geometry = profile.arguments == "cfile"
        prepare_artifacts = [f"{project_name}.p{plan}.tmp.hdf", f"{project_name}.b{plan}",
                             f"{project_name}.{xtoken}"]
        if computed_geometry:
            prepare_artifacts.append(f"{project_name}.c{xtoken[1:]}")
        script_values = {
            "SBATCH": _sbatch_directives(profile, job_name, remote_dir),
            "MODULES": "\n".join(f"module load {shlex.quote(m)}" for m in profile.modules),
            "JOB_ROOT": shlex.quote(remote_dir),
            "IMAGE": shlex.quote(profile.prepare_image),
            "IMAGE_SHA": profile.prepare_image_sha256,
            "REQUEST_SHA": "<REQUEST_SHA256>",
            "NODE_SCRATCH": shlex.quote(profile.node_scratch_root.rstrip("/")),
            "APPTAINER": shlex.quote(profile.apptainer_executable),
            "PYTHON": shlex.quote(profile.prepare_python_executable),
            "PROJECT_FILE": shlex.quote(project_file.name),
            "PLAN": shlex.quote(plan),
            "CORES": str(profile.num_cores),
            "TIMEOUT": str(profile.prepare_timeout_seconds),
            "RAS_EXECUTABLE": shlex.quote(ras_executable),
            "ARTIFACTS": " ".join(shlex.quote(name) for name in prepare_artifacts),
            "PREPARE_FLAGS": "--require-computed-geometry " if computed_geometry else "",
            "ENVIRONMENT": "\n".join(f"export {k}={shlex.quote(str(v))}"
                                     for k, v in sorted(profile.environment.items())),
        }
        template_job_sha = _job_script_request_hash(_fill(PREPARE_JOB_SCRIPT_TEMPLATE, script_values))
        request = {
            "schema": PREPARE_JOB_SCHEMA, "project": project_name, "plan": plan, "xtoken": xtoken,
            "input_hashes": staged, "input_manifest_sha256": manifest_sha,
            "job_sha256": template_job_sha, "ras_executable": ras_executable,
            "profile": profile_view,
        }
        if computed_geometry:
            request["computed_geometry"] = True
        request_sha = _canonical_sha256(request)
        script_values["REQUEST_SHA"] = request_sha
        (job_directory / "job.sh").write_text(
            _fill(PREPARE_JOB_SCRIPT_TEMPLATE, script_values), encoding="utf-8", newline="\n")
        job = ApptainerJob(
            job_name=job_name, request_sha256=request_sha, job_directory=job_directory,
            remote_directory=remote_dir, project_name=project_name, plan_number=plan,
            geometry_token=xtoken, attempt_id=attempt_id, kind="prepare",
        )
        RasApptainer._persist(job, extra={
            "profile": profile_view, "request": request,
            "job_file_sha256": sha256_file(job_directory / "job.sh"),
        })
        return job

    @staticmethod
    @log_call
    def collect_prepare(job: ApptainerJob, transport: ApptainerTransport,
                        profile: ApptainerSiteProfile,
                        project_destination: Union[str, Path],
                        destination: Optional[Union[str, Path]] = None) -> ApptainerPrepareCollection:
        """Download a terminal prepare job, verify it, and assemble the prepared project.

        ``success`` requires scheduler state COMPLETED, a matching
        ``SHA256SUMS``, and a succeeded prepare receipt bound to this request
        whose ``.p##.tmp.hdf``/``.b##``/``.x##`` hashes match the downloaded
        files. Only then is ``project_destination`` (new or empty) written: the
        staged project overlaid with every changed or new file.
        """
        if job.kind != "prepare":
            raise ValueError("collect_prepare requires a job from render_prepare_job")
        state = RasApptainer.status(job, transport, profile)
        if not state.terminal:
            raise RuntimeError(f"Job {state.slurm_job_id} is {state.state}; not terminal yet")
        dest = Path(destination) if destination else Path(job.job_directory) / "collected" / state.slurm_job_id
        if dest.exists():
            raise FileExistsError(f"Collect destination already exists: {dest}")
        project_destination = Path(project_destination)
        if project_destination.exists() and any(project_destination.iterdir()):
            raise FileExistsError(f"project_destination must be new or empty: {project_destination}")
        request, _ = _load_request(job)
        transport.get_tree(f"{job.remote_directory}/out/{state.slurm_job_id}", dest)
        problems: list[str] = []
        receipt: Optional[dict] = None
        try:
            listed = set()
            for line in (dest / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
                digest, name = line.split("  ", 1)
                listed.add(name)
                path = dest / name
                if not _safe_input_path(name) or not path.is_file() or sha256_file(path) != digest:
                    problems.append(f"output hash mismatch: {name}")
            present = {path.relative_to(dest).as_posix() for path in dest.rglob("*")
                       if path.is_file()} - {"SHA256SUMS"}
            if present != listed:
                problems.append("downloaded files differ from SHA256SUMS")
            status = json.loads((dest / "job_status.json").read_text(encoding="utf-8"))
            if status.get("request_sha256") != job.request_sha256 or status.get("slurm_job_id") != state.slurm_job_id:
                problems.append("job status is not bound to this request and allocation")
            if status.get("reason_code") != "COMPLETED" or status.get("copy_verified") is not True:
                problems.append(f"prepare job reports {status.get('reason_code')}")
            receipt = json.loads((dest / "prepare_receipt.json").read_text(encoding="utf-8"))
            if receipt.get("schema") != "ras-commander-apptainer-prepare-receipt/v1":
                problems.append("unsupported prepare receipt schema")
            if receipt.get("request_sha256") != job.request_sha256:
                problems.append("prepare receipt request_sha256 does not match the submitted job")
            if receipt.get("status") != "succeeded":
                problems.append(f"prepare receipt reports {receipt.get('status')} "
                                f"({receipt.get('reason_code')}): {receipt.get('detail')}")
            expected = [f"{job.project_name}.p{job.plan_number}.tmp.hdf",
                        f"{job.project_name}.b{job.plan_number}",
                        f"{job.project_name}.{job.geometry_token}"]
            if request.get("computed_geometry"):
                expected.append(f"{job.project_name}.c{job.geometry_token[1:]}")
            deleted = [line for line in (dest / "deleted_inputs.txt").read_text(
                encoding="utf-8").splitlines() if line]
            if any(name not in request["input_hashes"] for name in deleted):
                problems.append("deleted_inputs.txt names a file that was not staged")
            for name in expected:
                record = (receipt.get("outputs") or {}).get(name)
                path = dest / "project" / name
                if not record or not path.is_file() or sha256_file(path) != record.get("sha256"):
                    problems.append(f"prepared artifact missing or not bound to the receipt: {name}")
        except (OSError, ValueError, KeyError, AttributeError) as exc:
            problems.append(f"prepare evidence unusable: {exc}")
        if state.state != "COMPLETED":
            problems.append(f"scheduler state is {state.state}")
        prepared: Optional[Path] = None
        if not problems:
            inputs = Path(job.job_directory) / "inputs"
            shutil.copytree(
                inputs, project_destination, dirs_exist_ok=True,
                # Only the staging manifest is skipped; nested project files keep their names.
                ignore=lambda folder, names: ["SHA256SUMS"] if Path(folder) == inputs else [],
            )
            for name in deleted:
                (project_destination / name).unlink(missing_ok=True)
            shutil.copytree(dest / "project", project_destination, dirs_exist_ok=True)
            prepared = project_destination
        return ApptainerPrepareCollection(state.slurm_job_id, state.state, dest, prepared, receipt,
                                          success=not problems, problems=tuple(problems))

    @staticmethod
    def _persist(job: ApptainerJob, extra: Optional[Mapping[str, Any]] = None) -> None:
        path = Path(job.job_directory) / "job.json"
        payload: dict[str, Any] = {}
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
        payload.update({"schema": JOB_SCHEMA, **(extra or {})})
        payload["job"] = {k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(job).items()}
        atomic_write_json(path, payload)

    @staticmethod
    def load_job(job_directory: Union[str, Path]) -> ApptainerJob:
        """Reload a persisted handle (for status/collect from a later process)."""
        payload = json.loads((Path(job_directory) / "job.json").read_text(encoding="utf-8"))
        data = payload["job"]
        data["job_directory"] = Path(job_directory)
        return ApptainerJob(**data)

    @staticmethod
    @log_call
    def submit(
        job: ApptainerJob,
        transport: Optional[ApptainerTransport] = None,
        profile: Optional[ApptainerSiteProfile] = None,
        dry_run: bool = True,
    ) -> ApptainerJob:
        """Transfer the job folder and ``sbatch`` it. ``dry_run=True`` (default) never contacts SSH.

        The submission intent is persisted (state ``SUBMITTING``) before ``sbatch``; a job in
        that state is never resubmitted automatically because an ambiguous SSH failure may
        already have created the allocation. Reconcile on the cluster, then render a new job.
        """
        if dry_run:
            return replace(job, dry_run=True)
        if transport is None or profile is None:
            raise ValueError("A transport and profile are required unless dry_run=True")
        placeholder = (
            profile.prepare_image_sha256 == _ZERO_SHA256 if job.kind == "prepare"
            else profile.apptainer_image_sha256 == _ZERO_SHA256
            or profile.container_identity.endswith(_ZERO_SHA256)
        )
        if placeholder:
            raise ApptainerProfileError([
                "all-zero image digest is a placeholder and cannot be submitted; record the SIF SHA-256"
            ])
        # The caller may hold a stale immutable handle.  Consult durable state before
        # any remote reconciliation: only an untouched rendered attempt is safe to clean.
        job = RasApptainer.load_job(job.job_directory)
        if job.state != "RENDERED":
            raise RuntimeError(
                f"Job is in state {job.state}; refusing to submit again. "
                "Render a new job after reconciling the remote attempt."
            )
        request, _ = _load_request(job)
        remote = job.remote_directory
        root = remote.rsplit("/", 1)[0]
        # An interrupted upload can be retried only within its unique attempt
        # directory.  No request root or another attempt is ever reconciled.
        for argv in (["mkdir", "-p", root], ["bash", "-c",
                      f"rm -rf -- {shlex.quote(remote)} && mkdir -- {shlex.quote(remote)}"]):
            result = transport.run(argv)
            if result.returncode != 0:
                raise RuntimeError(f"Remote directory setup failed ({argv}): {result.stderr.strip()}")
        transport.put_tree(Path(job.job_directory), remote)
        check = transport.run(["bash", "-c", _remote_input_check_command(remote, request)])
        if check.returncode != 0:
            raise RuntimeError(
                f"Remote staged-input verification against request failed: {check.stderr.strip()}"
            )
        job = replace(job, state="SUBMITTING")
        RasApptainer._persist(job)
        result = transport.run([profile.sbatch_executable, "--parsable", f"{remote}/job.sh"])
        if result.returncode != 0:
            raise RuntimeError(
                "sbatch failed or its outcome is unknown; job left in SUBMITTING state: "
                + result.stderr.strip()
            )
        job_id = result.stdout.strip().split(";")[0]
        if not _JOB_ID.fullmatch(job_id):
            raise RuntimeError(f"Unparseable sbatch output: {result.stdout!r}")
        job = replace(job, state="SUBMITTED", slurm_job_id=job_id,
                      submitted_at=datetime.now(timezone.utc).isoformat())
        RasApptainer._persist(job)
        return job

    @staticmethod
    @log_call
    def status(job: ApptainerJob, transport: ApptainerTransport,
               profile: ApptainerSiteProfile) -> ApptainerStatus:
        """sacct-based status; falls back to squeue, then UNKNOWN until accounting appears."""
        if not job.slurm_job_id:
            raise ValueError("Job has not been submitted")
        jid = job.slurm_job_id
        result = transport.run([profile.sacct_executable, "-X", "-n", "-P", "-j", jid,
                                "-o", "JobID,State,ExitCode,Elapsed,NodeList"])
        sacct_reason = None
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                cols = line.split("|")
                if len(cols) >= 5 and cols[0] == jid:
                    state = cols[1].split()[0].rstrip("+") if cols[1].strip() else "UNKNOWN"
                    return ApptainerStatus(jid, state, state in TERMINAL_STATES,
                                           cols[2] or None, cols[3] or None, cols[4] or None)
        else:
            sacct_reason = f"sacct failed: {result.stderr.strip() or result.returncode}"
        queue = transport.run([profile.squeue_executable, "-h", "-j", jid, "-o", "%T"])
        if queue.returncode == 0 and queue.stdout.strip():
            state = queue.stdout.strip().split()[0]
            return ApptainerStatus(jid, state, state in TERMINAL_STATES, reason=sacct_reason)
        reason = sacct_reason or "sacct has no record yet"
        if queue.returncode != 0:
            reason += f"; squeue failed: {queue.stderr.strip() or queue.returncode}"
        return ApptainerStatus(jid, "UNKNOWN", False, reason=reason)

    @staticmethod
    @log_call
    def cancel(job: ApptainerJob, transport: ApptainerTransport,
               profile: ApptainerSiteProfile) -> CommandResult:
        """Cancel this explicitly identified allocation; no cluster contact occurs otherwise."""
        if not job.slurm_job_id:
            raise ValueError("Job has not been submitted")
        result = transport.run([profile.scancel_executable, job.slurm_job_id])
        if result.returncode != 0:
            raise RuntimeError(f"scancel failed for {job.slurm_job_id}: {result.stderr.strip()}")
        return result

    @staticmethod
    @log_call
    def collect(job: ApptainerJob, transport: ApptainerTransport,
                profile: ApptainerSiteProfile,
                destination: Optional[Union[str, Path]] = None) -> ApptainerCollection:
        """Download a terminal job's ``out/<jobid>`` folder and verify it.

        ``success`` requires: scheduler state COMPLETED, a schema-valid receipt bound to this
        request and Slurm job, a succeeded receipt, and every output hash matching locally.
        Failed jobs are collected too so their evidence is retained.
        """
        state = RasApptainer.status(job, transport, profile)
        if not state.terminal:
            raise RuntimeError(f"Job {state.slurm_job_id} is {state.state}; not terminal yet")
        dest = Path(destination) if destination else Path(job.job_directory) / "collected" / state.slurm_job_id
        if dest.exists():
            raise FileExistsError(f"Collect destination already exists: {dest}")
        request, _ = _load_request(job)
        if request.get("schema") != JOB_SCHEMA:
            raise ValueError("collect requires a solve job; use collect_prepare for prepare jobs")
        transport.get_tree(f"{job.remote_directory}/out/{state.slurm_job_id}", dest)
        problems: list[str] = []
        receipt: Optional[dict] = None
        try:
            receipt = validate_receipt(json.loads((dest / "receipt.json").read_text(encoding="utf-8")))
            if receipt["request_sha256"] != job.request_sha256:
                problems.append("receipt request_sha256 does not match the submitted job")
            if receipt["slurm_job_id"] != state.slurm_job_id:
                problems.append("receipt slurm_job_id does not match the allocation")
            expected_image = request["profile"]["apptainer_image_sha256"]
            if receipt["apptainer_image_sha256"] != expected_image:
                problems.append("receipt image SHA-256 does not match the rendered request")
            if receipt["container_identity"] != request["profile"]["container_identity"]:
                problems.append("receipt container identity does not match the rendered request")
            expected_inputs = request["input_hashes"]
            if (set(receipt["input_hashes"]) != set(expected_inputs)
                    or any(receipt["input_hashes"][name]["sha256"] != digest
                           for name, digest in expected_inputs.items())):
                problems.append("receipt input hashes do not match the rendered request")
            if receipt["dss_output_rewrite"] != request.get("dss_output_rewrite"):
                problems.append("receipt DSS output rewrite does not match the rendered request")
            problems.extend(_slim_collect_problems(receipt, request, dest))
            if receipt["status"] != "succeeded":
                problems.append(f"receipt reports {receipt['status']} ({receipt['reason_code']})")
            for name, record in receipt["outputs"].items():
                path = dest / name
                if not path.is_file() or path.stat().st_size != record["size_bytes"] \
                        or sha256_file(path) != record["sha256"]:
                    problems.append(f"output hash/size mismatch: {name}")
            if receipt["status"] == "succeeded":
                completion_problem = _validate_collected_solve(
                    dest, job, request["expected_simulation_end"]
                )
                if completion_problem:
                    problems.append(f"result validation failed: {completion_problem}")
        except (OSError, ValueError, KeyError) as exc:
            problems.append(f"receipt unusable: {exc}")
        if state.state != "COMPLETED":
            problems.append(f"scheduler state is {state.state}")
        return ApptainerCollection(state.slurm_job_id, state.state, dest, receipt,
                                   success=not problems, problems=tuple(problems))
