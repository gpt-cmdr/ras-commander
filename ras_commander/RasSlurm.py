"""Slurm/Apptainer adapter for portable one-core steady and unsteady requests.

Local and SSH transports use the same staged directory. Remote jobs never
contain workstation paths: each request is rebuilt as a self-contained bundle
under ``bundles/<execution_id>`` and the batch manifest stores relative paths.

Two scheduling modes share the request, launcher, and receipt contract:
``execution_mode="pool"`` runs every request inside one exclusive-node
allocation; ``execution_mode="array"`` submits one Slurm array task per request
so the scheduler can spread requests across nodes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
from typing import Mapping, Optional, Sequence, Union
import uuid

from .Decorators import log_call
from .LoggingConfig import get_logger
from .remote.ExecutionContract import (
    RasExecutionReceipt,
    RasExecutionRequest,
    atomic_write_json,
    sha256_file,
    validate_execution_receipt,
)
from .remote.portable_slurm_launcher import LAUNCHER_VERSION


logger = get_logger(__name__)
SLURM_BATCH_SCHEMA = "ras-commander-slurm-batch/v2"
SLURM_SUBMISSION_SCHEMA = "ras-commander-slurm-submission/v2"
_LEGACY_SUBMISSION_SCHEMA = "ras-commander-slurm-submission/v1"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z")
_MODULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+:-]{0,127}\Z")
_MEMORY = re.compile(r"[1-9][0-9]*(?:[KMGTP])?\Z", re.IGNORECASE)
_TIME = re.compile(r"(?:[0-9]+-)?[0-9]{1,2}:[0-9]{2}:[0-9]{2}\Z")
_REMOTE_PATH = re.compile(r"/[A-Za-z0-9._/+-]+(?:/[A-Za-z0-9._+-]+)*\Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_CONTAINER_IDENTITY = re.compile(
    r"(?:sif:sha256:[0-9a-f]{64}|[A-Za-z0-9._-]+(?::[0-9]+)?"
    r"(?:/[A-Za-z0-9._-]+)+@sha256:[0-9a-f]{64})\Z"
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# Windows drive-absolute executable (local transport on a Windows client only).
_WINDOWS_ABSOLUTE = re.compile(
    r"[A-Za-z]:[\\/](?:[A-Za-z0-9 ._()+-]+[\\/])*[A-Za-z0-9 ._()+-]+\Z"
)
# Slurm node list or host-list expression, for example ``n01,gpu[1-4]``.
_NODE_LIST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._,\[\]-]{0,1023}\Z")
_NICE_LIMIT = 2147483645
# Commands run on the submitting client (locally or through SSH).
_CLIENT_EXECUTABLES = (
    "sbatch_executable",
    "sacct_executable",
    "squeue_executable",
    "scancel_executable",
)
# Commands run on the compute node, inside the batch script or launcher.
_NODE_EXECUTABLES = (
    "srun_executable",
    "apptainer_executable",
    "python_executable",
    "launcher_python_executable",
)


def _safe_posix_absolute(value: str) -> bool:
    return bool(_REMOTE_PATH.fullmatch(value)) and not any(
        part in {".", ".."} for part in value.split("/")
    )


def _windows_absolute(value: str) -> bool:
    return bool(_WINDOWS_ABSOLUTE.fullmatch(value)) and not any(
        part.strip() in {".", ".."} for part in re.split(r"[\\/]", value[3:])
    )


def _valid_executable(value: str, *, allow_windows: bool) -> bool:
    """A bare command name, a safe absolute POSIX path, or (client only) a
    drive-absolute Windows path."""
    if _safe_posix_absolute(value):
        return True
    if _windows_absolute(value) or re.match(r"[A-Za-z]:[\\/]", value):
        return allow_windows and _windows_absolute(value)
    return bool(_MODULE.fullmatch(value)) and ".." not in value.split("/")


def _allocation_memory(per_task: str, slots: int) -> str:
    """Return the node allocation needed for ``slots`` bounded task steps."""

    match = re.fullmatch(r"([1-9][0-9]*)([KMGTP]?)", per_task, re.IGNORECASE)
    if match is None:  # SlurmSiteConfig validates this before rendering.
        raise ValueError("per-task Slurm memory has an unsupported format")
    amount, suffix = match.groups()
    return f"{int(amount) * slots}{suffix.upper()}"


@dataclass(frozen=True)
class SlurmSiteConfig:
    """Scheduler-only settings kept outside hydraulic request manifests.

    ``execution_mode="pool"`` (default) reserves one exclusive node and runs up
    to ``slots_per_node`` one-core requests concurrently. ``"array"`` submits one
    single-core array task per request, at most ``array_throttle`` at once.
    ``slurm_memory`` is the memory for each request step; pool mode reserves it
    once per slot. Each step binds a private directory below
    ``node_scratch_root`` (node-local disk; ``/tmp`` by default) to ``/tmp`` in
    a ``--contain`` container, so Wine prefixes and temporary files never share
    host ``/tmp`` or the request bundle.
    ``stage_bundles_to_node_scratch=True`` additionally copies each request
    bundle to private scratch on the sole allocated node. Runtime model I/O
    stays there; verified byte copies of outputs are published back afterward.
    Scratch is retained if publication fails. The default preserves shared
    runtime-project placement.

    Scheduling policy is fixed at submission: ``partition``, ``account``,
    ``qos``, ``cluster``, ``exclude``, ``nice``, and ``time_limit`` are all
    written as ``#SBATCH`` directives in the submitted script, so none has to
    be applied to a job that may already be running. ``cluster`` names one
    cluster (not ``all``) and is also passed on the ``sbatch`` command line,
    where it overrides an inherited ``SBATCH_CLUSTERS``, and to ``sacct``,
    ``squeue``, and ``scancel``.

    Executables may be bare command names or safe absolute POSIX paths, such
    as a site ``sbatch`` wrapper. The client-side scheduler commands
    (``sbatch``, ``sacct``, ``squeue``, ``scancel``) may also be drive-absolute
    Windows paths, which are accepted only with the local transport.
    """

    site_name: str
    apptainer_image: str
    apptainer_image_sha256: str
    container_identity: str
    slots_per_node: int = 8
    slurm_memory: Optional[str] = None
    time_limit: str = "02:00:00"
    execution_mode: str = "pool"
    array_throttle: Optional[int] = None
    node_scratch_root: str = "/tmp"
    partition: Optional[str] = None
    account: Optional[str] = None
    qos: Optional[str] = None
    modules: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    sbatch_executable: str = "sbatch"
    sacct_executable: str = "sacct"
    squeue_executable: str = "squeue"
    scancel_executable: str = "scancel"
    srun_executable: str = "srun"
    apptainer_executable: str = "apptainer"
    python_executable: str = "python"
    launcher_python_executable: str = "python3"
    stage_bundles_to_node_scratch: bool = False
    # Appended last so existing positional construction keeps its meaning.
    cluster: Optional[str] = None
    exclude: Optional[str] = None
    nice: Optional[int] = None

    def __post_init__(self) -> None:
        if type(self.stage_bundles_to_node_scratch) is not bool:
            raise ValueError("stage_bundles_to_node_scratch must be Boolean")
        object.__setattr__(self, "modules", tuple(self.modules))
        object.__setattr__(self, "environment", dict(self.environment))
        for name, value in (
            ("site_name", self.site_name),
            ("partition", self.partition),
            ("account", self.account),
            ("qos", self.qos),
            ("cluster", self.cluster),
        ):
            if value is not None and not _TOKEN.fullmatch(value):
                raise ValueError(f"{name} contains unsupported Slurm characters")
        if self.cluster is not None and self.cluster.lower() == "all":
            # 'all' selects every cluster; a cancel by numeric ID could then
            # reach a different job on another cluster.
            raise ValueError("cluster must name one cluster, not 'all'")
        if self.exclude is not None and not (
            isinstance(self.exclude, str) and _NODE_LIST.fullmatch(self.exclude)
        ):
            raise ValueError("exclude must be a Slurm node list such as 'n01,gpu[1-4]'")
        if self.nice is not None and (
            type(self.nice) is not int or not -_NICE_LIMIT <= self.nice <= _NICE_LIMIT
        ):
            raise ValueError("nice must be omitted or an integer Slurm nice value")
        if not 1 <= self.slots_per_node <= 256:
            raise ValueError("slots_per_node must be from 1 through 256")
        if self.execution_mode not in {"pool", "array"}:
            raise ValueError("execution_mode must be 'pool' or 'array'")
        if self.array_throttle is not None and (
            type(self.array_throttle) is not int or self.array_throttle < 1
        ):
            raise ValueError("array_throttle must be omitted or a positive integer")
        if self.array_throttle is not None and self.execution_mode != "array":
            raise ValueError("array_throttle requires execution_mode='array'")
        if not _REMOTE_PATH.fullmatch(self.node_scratch_root) or any(
            part in {".", ".."} for part in self.node_scratch_root.split("/")
        ):
            raise ValueError("node_scratch_root must be a safe absolute POSIX path")
        if self.slurm_memory is not None and not _MEMORY.fullmatch(self.slurm_memory):
            raise ValueError("slurm_memory must be omitted or look like '3072M' or '3G'")
        if not _TIME.fullmatch(self.time_limit):
            raise ValueError("time_limit must use [[days-]HH:]MM:SS form")
        if not _REMOTE_PATH.fullmatch(self.apptainer_image) or any(
            part in {".", ".."} for part in self.apptainer_image.split("/")
        ):
            raise ValueError("apptainer_image must be a safe absolute POSIX path")
        if not _SHA256.fullmatch(self.apptainer_image_sha256):
            raise ValueError("apptainer_image_sha256 must be a lowercase SHA-256")
        if not _CONTAINER_IDENTITY.fullmatch(self.container_identity):
            raise ValueError(
                "container_identity must be an immutable OCI reference or SIF digest"
            )
        if any(not _MODULE.fullmatch(module) for module in self.modules):
            raise ValueError("module names contain unsupported shell characters")
        for name, value in self.environment.items():
            if not _ENV_NAME.fullmatch(name) or "\x00" in str(value):
                raise ValueError("Invalid environment name or value")
        for names, allow_windows in (
            (_CLIENT_EXECUTABLES, True),
            (_NODE_EXECUTABLES, False),
        ):
            for name in names:
                value = getattr(self, name)
                if not isinstance(value, str) or not _valid_executable(
                    value, allow_windows=allow_windows
                ):
                    raise ValueError(
                        f"{name} must be a command name or a safe absolute path"
                    )


@dataclass(frozen=True)
class SlurmTransportConfig:
    """Local scheduler or SSH transport using rsync or recursive SCP."""

    mode: str = "local"
    transfer_mode: str = "rsync"
    hostname: Optional[str] = None
    username: Optional[str] = None
    remote_scratch: Optional[str] = None
    port: int = 22
    identity_file: Optional[str] = None
    ssh_executable: str = "ssh"
    rsync_executable: str = "rsync"
    scp_executable: str = "scp"

    def __post_init__(self) -> None:
        if self.mode not in {"local", "ssh"}:
            raise ValueError("transport mode must be 'local' or 'ssh'")
        if self.transfer_mode not in {"rsync", "scp"}:
            raise ValueError("transfer_mode must be 'rsync' or 'scp'")
        if not 1 <= self.port <= 65535:
            raise ValueError("SSH port must be from 1 through 65535")
        if self.mode == "ssh":
            if not self.hostname or not _TOKEN.fullmatch(self.hostname):
                raise ValueError("SSH hostname contains unsupported characters")
            if not self.username or not _TOKEN.fullmatch(self.username):
                raise ValueError("SSH username contains unsupported characters")
            if not self.remote_scratch or not _REMOTE_PATH.fullmatch(
                self.remote_scratch
            ) or any(
                part in {".", ".."} for part in self.remote_scratch.split("/")
            ):
                raise ValueError("remote_scratch must be an absolute safe POSIX path")
        if self.identity_file is not None and "\x00" in self.identity_file:
            raise ValueError("identity_file contains a null byte")
        for name in ("ssh_executable", "rsync_executable", "scp_executable"):
            if not _MODULE.fullmatch(str(getattr(self, name))):
                raise ValueError(f"{name} contains unsupported characters")


@dataclass(frozen=True)
class SlurmTaskAccounting:
    """One ``sacct`` allocation, batch, extern, or step record."""

    job_id: str
    job_name: str
    state: str
    exit_code: str
    max_rss: str
    elapsed: str


@dataclass(frozen=True)
class SlurmStatus:
    """Allocation state plus task-level exit and peak-memory evidence."""

    allocation_state: str
    records: tuple[SlurmTaskAccounting, ...] = ()


@dataclass(frozen=True)
class SlurmSubmission:
    """Rendered, staged, or submitted allocation identity."""

    submission_id: str
    submission_directory: Path
    request_paths: tuple[Path, ...]
    site: SlurmSiteConfig
    batch_sha256: str
    launcher_sha256: str
    submit_sha256: str
    launcher_version: str
    transport: SlurmTransportConfig = field(default_factory=SlurmTransportConfig)
    remote_directory: Optional[str] = None
    job_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not _TOKEN.fullmatch(self.submission_id):
            raise ValueError("Slurm submission_id contains unsupported characters")
        directory = Path(self.submission_directory)
        if not directory.is_absolute():
            raise ValueError("Slurm submission_directory must be absolute")
        if directory.is_symlink():
            raise ValueError("Slurm submission_directory cannot be a symbolic link")
        object.__setattr__(self, "submission_directory", directory.resolve())
        raw_request_paths = tuple(Path(p) for p in self.request_paths)
        object.__setattr__(
            self, "request_paths", tuple(path.resolve() for path in raw_request_paths)
        )
        if not self.request_paths:
            raise ValueError("Slurm submission must contain request paths")
        for raw_path, path in zip(raw_request_paths, self.request_paths):
            if raw_path.is_symlink() or raw_path.parent.is_symlink():
                raise ValueError("Slurm request path cannot traverse a symbolic link")
            try:
                relative = path.relative_to(self.submission_directory)
            except ValueError as exc:
                raise ValueError("Slurm request path is outside submission directory") from exc
            if (
                len(relative.parts) != 3
                or relative.parts[0] != "bundles"
                or relative.parts[2] != "request.json"
                or not _TOKEN.fullmatch(relative.parts[1])
            ):
                raise ValueError("Slurm request path is not canonical")
            if path.is_file():
                request = RasExecutionRequest.read(path)
                if request.execution_id != relative.parts[1]:
                    raise ValueError(
                        "Slurm request execution_id does not match bundle directory"
                    )
        if not _SHA256.fullmatch(self.batch_sha256):
            raise ValueError("Slurm batch_sha256 must be a lowercase SHA-256")
        if not _SHA256.fullmatch(self.launcher_sha256):
            raise ValueError("Slurm launcher_sha256 must be a lowercase SHA-256")
        if not _SHA256.fullmatch(self.submit_sha256):
            raise ValueError("Slurm submit_sha256 must be a lowercase SHA-256")
        if self.launcher_version != LAUNCHER_VERSION:
            raise ValueError("Unsupported portable Slurm launcher version")
        if self.job_id is not None and not re.fullmatch(r"[0-9]+", self.job_id):
            raise ValueError("Slurm job_id must contain digits only")
        if self.transport.mode == "local":
            if self.remote_directory is not None:
                raise ValueError("Local Slurm transport cannot have remote_directory")
        else:
            if self.remote_directory is None:
                raise ValueError("SSH Slurm handle requires remote_directory")
            expected = str(
                PurePosixPath(self.transport.remote_scratch) / self.submission_id
            )
            if self.remote_directory != expected:
                raise ValueError("Slurm remote_directory is not canonical")

    def to_dict(self) -> dict:
        """Serialize the complete later-process lifecycle handle."""
        return {
            "schema": SLURM_SUBMISSION_SCHEMA,
            "submission_id": self.submission_id,
            "submission_directory": str(self.submission_directory),
            "request_paths": [str(path) for path in self.request_paths],
            "site": asdict(self.site),
            "batch_sha256": self.batch_sha256,
            "launcher_sha256": self.launcher_sha256,
            "submit_sha256": self.submit_sha256,
            "launcher_version": self.launcher_version,
            "transport": asdict(self.transport),
            "remote_directory": self.remote_directory,
            "job_id": self.job_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping) -> "SlurmSubmission":
        """Validate and rehydrate a stored lifecycle handle."""
        values = dict(payload)
        schema = values.pop("schema", None)
        if schema == _LEGACY_SUBMISSION_SCHEMA:
            raise ValueError(
                "This Slurm submission handle uses the v1 schema written by "
                "ras-commander 0.105.0 or earlier; check status and collect it "
                "with the version that rendered it"
            )
        if schema != SLURM_SUBMISSION_SCHEMA:
            raise ValueError("Unsupported Slurm submission schema")
        expected = {
            "submission_id",
            "submission_directory",
            "request_paths",
            "site",
            "batch_sha256",
            "launcher_sha256",
            "submit_sha256",
            "launcher_version",
            "transport",
            "remote_directory",
            "job_id",
        }
        if set(values) != expected:
            raise ValueError("Slurm submission fields do not match the v2 schema")
        values["submission_directory"] = Path(values["submission_directory"])
        values["request_paths"] = tuple(Path(path) for path in values["request_paths"])
        values["site"] = SlurmSiteConfig(**values["site"])
        values["transport"] = SlurmTransportConfig(**values["transport"])
        return cls(**values)

    def write(self, path: Union[str, Path]) -> Path:
        """Write this lifecycle handle atomically."""
        return atomic_write_json(path, self.to_dict())

    @classmethod
    def read(cls, path: Union[str, Path]) -> "SlurmSubmission":
        """Rehydrate a lifecycle handle in a later process."""
        with Path(path).open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
        if not isinstance(payload, dict):
            raise ValueError("Slurm submission JSON must contain an object")
        return cls.from_dict(payload)


@dataclass(frozen=True)
class SlurmCollection:
    """Collected receipts and scheduler accounting evidence."""

    receipts: Mapping[str, Optional[RasExecutionReceipt]]
    errors: Mapping[str, str]
    accounting: Optional[SlurmStatus] = None

    @property
    def success(self) -> bool:
        receipts_ok = bool(self.receipts) and all(
            receipt is not None and receipt.success
            for receipt in self.receipts.values()
        )
        scheduler_ok = (
            self.accounting is None
            or self.accounting.allocation_state == "COMPLETED"
        )
        return receipts_ok and scheduler_ok and not self.errors


_ACTIVE_STATES = frozenset({"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "REQUEUED", "RESIZING", "SUSPENDED"})


def _array_state(records: Sequence["SlurmTaskAccounting"], submission: "SlurmSubmission") -> str:
    """Summarize array-task allocations: active, all completed, or first failure.

    Array tasks have their own raw job IDs and share the submission's job name;
    their ``.batch``/``.extern`` and ``rc-###`` step records are excluded.
    """
    tasks = [item for item in records if item.job_name == submission.submission_id]
    states = [item.state for item in tasks]
    active = [state for state in states if state in _ACTIVE_STATES]
    if active:
        return "RUNNING" if "RUNNING" in active else active[0]
    # Cancelled pending tasks can appear as one range record (``<id>_[k-n]``),
    # so a terminal failure ends the array even with fewer records than tasks.
    failures = [state for state in states if state != "COMPLETED"]
    if failures:
        return failures[0]
    if len(tasks) < len(submission.request_paths):
        return "PENDING" if not tasks else "RUNNING"
    return "COMPLETED"


def _ssh_base(transport: SlurmTransportConfig) -> list[str]:
    command = [transport.ssh_executable, "-p", str(transport.port)]
    if transport.identity_file:
        command.extend(("-i", transport.identity_file))
    command.append(f"{transport.username}@{transport.hostname}")
    return command


def _scp_base(transport: SlurmTransportConfig) -> list[str]:
    command = [
        transport.scp_executable,
        "-r",
        "-P",
        str(transport.port),
    ]
    if transport.identity_file:
        command.extend(("-i", transport.identity_file))
    return command


def _copy_request_bundle(request_path: Path, destination: Path) -> Path:
    request = RasExecutionRequest.read(request_path)
    source, _ = request.resolve_paths(request_path)
    destination.mkdir(parents=True, exist_ok=False)
    source_destination = destination / request.source_project_path
    source_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source.parent, source_destination.parent, dirs_exist_ok=True)
    staged = destination / "request.json"
    request.write(staged)
    # Resolve the staged copy before it is eligible to submit.
    RasExecutionRequest.read(staged).resolve_paths(staged)
    return staged


def _paths_overlap(left: Path, right: Path) -> bool:
    left = left.resolve()
    right = right.resolve()
    return left == right or left in right.parents or right in left.parents


def _preflight_request_paths(paths: Sequence[Path]) -> None:
    resolved = []
    for path in paths:
        request = RasExecutionRequest.read(path)
        source, output = request.resolve_paths(path)
        resolved.append((request.execution_id, source.parent.resolve(), output.resolve()))
    outputs = [item[2] for item in resolved]
    if len(outputs) != len(set(outputs)):
        raise ValueError("Execution request output directories must be unique")
    for index, (execution_id, _, output) in enumerate(resolved):
        for other_id, source_tree, _ in resolved:
            if _paths_overlap(output, source_tree):
                raise ValueError(
                    f"Output for {execution_id} overlaps source tree for {other_id}"
                )
        for other in outputs[index + 1 :]:
            if _paths_overlap(output, other):
                raise ValueError("Execution request output directories overlap")


def _validate_submission_files(submission: SlurmSubmission) -> None:
    batch = submission.submission_directory / "slurm_batch.json"
    launcher = submission.submission_directory / "portable_slurm_launcher.py"
    submit = submission.submission_directory / "submit.sbatch"
    if sha256_file(batch) != submission.batch_sha256:
        raise ValueError("Slurm batch manifest digest does not match submission")
    if sha256_file(launcher) != submission.launcher_sha256:
        raise ValueError("Slurm launcher digest does not match submission")
    if sha256_file(submit) != submission.submit_sha256:
        raise ValueError("Slurm submit script digest does not match submission")
    payload = json.loads(batch.read_text(encoding="utf-8"))
    if payload.get("schema") != SLURM_BATCH_SCHEMA:
        raise ValueError("Slurm batch schema does not match submission")
    if payload.get("submission_id") != submission.submission_id:
        raise ValueError("Slurm batch submission_id does not match handle")
    normalized_site = json.loads(json.dumps(asdict(submission.site)))
    recorded_site = payload.get("site")
    if isinstance(recorded_site, dict):
        recorded_site = dict(recorded_site)
        # Pre-option v2 handles and batch manifests imply the default False.
        # Keep every existing digest and all other site comparisons exact.
        recorded_site.setdefault("stage_bundles_to_node_scratch", False)
        for name in ("cluster", "exclude", "nice"):
            recorded_site.setdefault(name, None)
    if recorded_site != normalized_site:
        raise ValueError("Slurm batch site does not match handle")
    if payload.get("launcher") != {
        "path": launcher.name,
        "version": submission.launcher_version,
        "sha256": submission.launcher_sha256,
    }:
        raise ValueError("Slurm batch launcher does not match handle")
    relative_paths = [
        path.relative_to(submission.submission_directory).as_posix()
        for path in submission.request_paths
    ]
    if payload.get("request_paths") != relative_paths:
        raise ValueError("Slurm batch request set does not match handle")
    steps = payload.get("steps")
    if not isinstance(steps, list) or len(steps) != len(submission.request_paths):
        raise ValueError("Slurm batch steps do not match handle")
    for step, path, relative in zip(steps, submission.request_paths, relative_paths):
        request = RasExecutionRequest.read(path)
        if not (
            step.get("execution_id") == request.execution_id
            and step.get("request_path") == relative
            and step.get("request_sha256") == request.digest
            and step.get("output_directory") == request.output_directory
            and step.get("timeout_seconds") == request.execution_timeout_seconds
        ):
            raise ValueError("Slurm batch request digest or contract does not match")


def _validate_local_apptainer_paths(submission: SlurmSubmission) -> None:
    paths = [submission.submission_directory]
    for request_path in submission.request_paths:
        request = RasExecutionRequest.read(request_path)
        _, output = request.resolve_paths(request_path)
        paths.extend((request_path.parent, output))
    for path in paths:
        text = str(path)
        if "," in text or (os.name != "nt" and ":" in text):
            raise ValueError(
                "Local Apptainer bind host paths cannot contain ',' or ':'"
            )


class RasSlurm:
    """Render, transport, and manage a Slurm request pool or job array."""

    @staticmethod
    @log_call
    def render_submission(
        request_paths: Sequence[Union[str, Path]],
        submission_directory: Union[str, Path],
        *,
        site: SlurmSiteConfig,
        submission_id: Optional[str] = None,
    ) -> SlurmSubmission:
        """Stage self-contained bundles and write a safe static sbatch script.

        Each request is copied to ``bundles/<execution_id>/request.json`` with
        its project tree, so the submission directory holds no workstation
        paths. Writes ``slurm_batch.json``, ``portable_slurm_launcher.py``,
        ``submit.sbatch``, and ``slurm_submission.json``. Nothing is submitted.

        Args:
            request_paths (Sequence[Union[str, Path]]): Request files to run in
                one exclusive-node allocation or as one array task each.
            submission_directory (Union[str, Path]): Absent or empty directory.
            site (SlurmSiteConfig): Scheduler, image, and memory settings.
            submission_id (Optional[str]): Allocation name; random if omitted.

        Returns:
            SlurmSubmission: Rendered handle with ``transport.mode == "local"``.

        Raises:
            ValueError: If no requests are given, execution IDs or outputs
                collide, a request's ``container_identity`` differs from the
                site, or ``submission_directory`` is not empty.
        """
        source_paths = tuple(Path(path).resolve() for path in request_paths)
        requests = tuple(RasExecutionRequest.read(path) for path in source_paths)
        if not source_paths:
            raise ValueError("At least one execution request is required")
        _preflight_request_paths(source_paths)
        execution_ids = [request.execution_id for request in requests]
        if len(execution_ids) != len(set(execution_ids)):
            raise ValueError("Every Slurm request must have a unique execution_id")
        for request in requests:
            if request.container_identity != site.container_identity:
                raise ValueError(
                    f"Request {request.execution_id} container identity does not "
                    "match the Slurm site configuration"
                )

        identifier = submission_id or f"ras-{uuid.uuid4().hex[:12]}"
        if not _TOKEN.fullmatch(identifier):
            raise ValueError("submission_id contains unsupported characters")
        directory = Path(submission_directory).resolve()
        if directory.exists() and any(directory.iterdir()):
            raise ValueError("submission_directory must be absent or empty")
        directory.mkdir(parents=True, exist_ok=True)

        staged_paths = tuple(
            _copy_request_bundle(path, directory / "bundles" / request.execution_id)
            for path, request in zip(source_paths, requests)
        )
        relative_paths = [
            path.relative_to(directory).as_posix() for path in staged_paths
        ]
        steps = [
            {
                "execution_id": request.execution_id,
                "step_name": f"rc-{index:03d}-{request.digest[:12]}",
                "request_path": relative,
                "request_sha256": request.digest,
                "output_directory": request.output_directory,
                # Solver plus stored-map budget; the launcher adds its margin.
                "timeout_seconds": request.execution_timeout_seconds,
            }
            for index, (request, relative) in enumerate(zip(requests, relative_paths))
        ]
        launcher_path = directory / "portable_slurm_launcher.py"
        shutil.copyfile(
            Path(__file__).parent / "remote" / "portable_slurm_launcher.py",
            launcher_path,
        )
        launcher_sha256 = sha256_file(launcher_path)
        batch_payload = {
            "schema": SLURM_BATCH_SCHEMA,
            "submission_id": identifier,
            "request_paths": relative_paths,
            "steps": steps,
            "site": asdict(site),
            "launcher": {
                "path": launcher_path.name,
                "version": LAUNCHER_VERSION,
                "sha256": launcher_sha256,
            },
        }
        atomic_write_json(directory / "slurm_batch.json", batch_payload)
        batch_sha256 = sha256_file(directory / "slurm_batch.json")

        if site.execution_mode == "array":
            array = f"0-{len(steps) - 1}"
            if site.array_throttle is not None:
                array += f"%{site.array_throttle}"
            directives = [
                "#!/bin/bash",
                f"#SBATCH --job-name={identifier}",
                f"#SBATCH --array={array}",
                "#SBATCH --nodes=1",
                "#SBATCH --ntasks=1",
                "#SBATCH --cpus-per-task=1",
                f"#SBATCH --time={site.time_limit}",
                "#SBATCH --output=slurm-%A_%a.out",
                "#SBATCH --error=slurm-%A_%a.err",
            ]
            if site.slurm_memory is not None:
                directives.append(f"#SBATCH --mem={site.slurm_memory}")
            launch = (
                f"{site.launcher_python_executable} portable_slurm_launcher.py "
                'slurm_batch.json --array-index "$SLURM_ARRAY_TASK_ID"'
            )
        else:
            directives = [
                "#!/bin/bash",
                f"#SBATCH --job-name={identifier}",
                "#SBATCH --nodes=1",
                f"#SBATCH --ntasks={site.slots_per_node}",
                "#SBATCH --cpus-per-task=1",
                f"#SBATCH --time={site.time_limit}",
                "#SBATCH --exclusive",
                "#SBATCH --output=slurm-%j.out",
                "#SBATCH --error=slurm-%j.err",
            ]
            launch = (
                f"{site.launcher_python_executable} "
                "portable_slurm_launcher.py slurm_batch.json"
            )
        if site.execution_mode == "pool" and site.slurm_memory is not None:
            # An exclusive allocation receives every CPU on the node even when
            # the request pool uses fewer slots.  --mem-per-cpu would therefore
            # be multiplied by the physical CPU count and can make a valid
            # one-task retry unschedulable.  Reserve the reviewed per-step
            # budget for exactly the configured slots; the launcher still
            # enforces site.slurm_memory independently on every srun step.
            directives.append(
                f"#SBATCH --mem={_allocation_memory(site.slurm_memory, site.slots_per_node)}"
            )
        for option, value in (
            ("partition", site.partition),
            ("account", site.account),
            ("qos", site.qos),
            ("clusters", site.cluster),
            ("exclude", site.exclude),
        ):
            if value:
                directives.append(f"#SBATCH --{option}={value}")
        if site.nice is not None:
            directives.append(f"#SBATCH --nice={site.nice}")
        directives.append("set -euo pipefail")
        if site.modules:
            directives.append("module load " + " ".join(site.modules))
        directives.extend(
            f"export {name}={shlex.quote(str(value))}"
            for name, value in sorted(site.environment.items())
        )
        directives.extend(
            (
                (
                    f"echo '{launcher_sha256}  portable_slurm_launcher.py' "
                    "| sha256sum --check --strict -"
                ),
                (
                    f"echo '{batch_sha256}  slurm_batch.json' "
                    "| sha256sum --check --strict -"
                ),
                launch,
                "",
            )
        )
        (directory / "submit.sbatch").write_text(
            "\n".join(directives), encoding="utf-8", newline="\n"
        )
        submit_sha256 = sha256_file(directory / "submit.sbatch")
        submission = SlurmSubmission(
            submission_id=identifier,
            submission_directory=directory,
            request_paths=staged_paths,
            site=site,
            batch_sha256=batch_sha256,
            launcher_sha256=launcher_sha256,
            submit_sha256=submit_sha256,
            launcher_version=LAUNCHER_VERSION,
        )
        submission.write(directory / "slurm_submission.json")
        return submission

    @staticmethod
    @log_call
    def stage(
        submission: SlurmSubmission,
        transport: SlurmTransportConfig,
    ) -> SlurmSubmission:
        """Stage locally or transfer the complete bundle over SSH.

        Args:
            submission (SlurmSubmission): Handle from :meth:`render_submission`.
            transport (SlurmTransportConfig): ``mode="local"`` validates
                Apptainer bind paths in place; ``mode="ssh"`` creates
                ``<remote_scratch>/<submission_id>`` (failing if it exists) and
                copies with rsync or recursive scp per ``transfer_mode``.

        Returns:
            SlurmSubmission: Handle bound to ``transport``, rewritten to
            ``slurm_submission.json``.

        Raises:
            ValueError: If rendered files no longer match their digests.
            RuntimeError: If the remote ``mkdir`` or transfer fails.
        """
        _validate_submission_files(submission)
        if transport.mode == "local":
            _validate_local_apptainer_paths(submission)
            staged = SlurmSubmission(
                submission_id=submission.submission_id,
                submission_directory=submission.submission_directory,
                request_paths=submission.request_paths,
                site=submission.site,
                batch_sha256=submission.batch_sha256,
                launcher_sha256=submission.launcher_sha256,
                submit_sha256=submission.submit_sha256,
                launcher_version=submission.launcher_version,
                transport=transport,
            )
            staged.write(staged.submission_directory / "slurm_submission.json")
            return staged
        remote_directory = str(
            PurePosixPath(transport.remote_scratch) / submission.submission_id
        )
        # ``mkdir`` without ``-p`` is an ownership claim: staging fails rather
        # than merging into or deleting an unproven pre-existing directory.
        mkdir = subprocess.run(
            (*_ssh_base(transport), "mkdir", remote_directory),
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
        if mkdir.returncode != 0:
            raise RuntimeError(f"Remote staging mkdir failed: {mkdir.stderr.strip()}")
        if transport.transfer_mode == "scp":
            names = (
                "bundles",
                "portable_slurm_launcher.py",
                "slurm_batch.json",
                "submit.sbatch",
            )
            entries = [submission.submission_directory / name for name in names]
            if any(not entry.exists() or entry.is_symlink() for entry in entries):
                raise ValueError("SCP staging entries are missing or symbolic links")
            transfer = _scp_base(transport)
            transfer.extend(str(entry) for entry in entries)
            transfer.append(
                f"{transport.username}@{transport.hostname}:{remote_directory}/"
            )
        else:
            transfer = [
                transport.rsync_executable,
                "--archive",
                "--exclude=slurm_submission.json",
            ]
            if transport.port != 22 or transport.identity_file:
                remote_shell = [transport.ssh_executable, "-p", str(transport.port)]
                if transport.identity_file:
                    remote_shell.extend(("-i", transport.identity_file))
                transfer.extend(("-e", shlex.join(remote_shell)))
            transfer.extend(
                (
                    str(submission.submission_directory) + "/",
                    f"{transport.username}@{transport.hostname}:{remote_directory}/",
                )
            )
        copied = subprocess.run(
            transfer,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
        if copied.returncode != 0:
            raise RuntimeError(
                f"{transport.transfer_mode} staging failed: {copied.stderr.strip()}"
            )
        staged = SlurmSubmission(
            submission_id=submission.submission_id,
            submission_directory=submission.submission_directory,
            request_paths=submission.request_paths,
            site=submission.site,
            batch_sha256=submission.batch_sha256,
            launcher_sha256=submission.launcher_sha256,
            submit_sha256=submission.submit_sha256,
            launcher_version=submission.launcher_version,
            transport=transport,
            remote_directory=remote_directory,
        )
        staged.write(staged.submission_directory / "slurm_submission.json")
        return staged

    @staticmethod
    def _scheduler_command(
        submission: SlurmSubmission, executable: str, *arguments: str
    ) -> tuple[str, ...]:
        if submission.transport.mode == "local":
            return (executable, *arguments)
        if _windows_absolute(executable):
            raise ValueError(
                "A Windows executable path cannot be run through the SSH transport"
            )
        return tuple((*_ssh_base(submission.transport), executable, *arguments))

    @staticmethod
    def _cluster_arguments(submission: SlurmSubmission) -> tuple[str, ...]:
        cluster = submission.site.cluster
        return (f"--clusters={cluster}",) if cluster else ()

    @staticmethod
    @log_call
    def submit(submission: SlurmSubmission) -> SlurmSubmission:
        """Submit a staged batch without invoking a local shell.

        Args:
            submission (SlurmSubmission): Staged handle without a ``job_id``.

        Returns:
            SlurmSubmission: Handle with the numeric ``job_id``, rewritten to
            ``slurm_submission.json``.

        Raises:
            ValueError: If files were tampered with, the handle already has a
                job ID, or an SSH handle was not staged.
            RuntimeError: If ``sbatch`` fails or returns a non-numeric ID.
        """
        _validate_submission_files(submission)
        if submission.job_id is not None:
            raise ValueError("Submission already has a Slurm job_id")
        if submission.transport.mode == "ssh":
            if not submission.remote_directory:
                raise ValueError("SSH submission must be staged before submit")
            script = str(PurePosixPath(submission.remote_directory) / "submit.sbatch")
            command = RasSlurm._scheduler_command(
                submission,
                submission.site.sbatch_executable,
                *RasSlurm._cluster_arguments(submission),
                f"--chdir={submission.remote_directory}",
                "--parsable",
                script,
            )
            cwd = None
        else:
            command = RasSlurm._scheduler_command(
                submission,
                submission.site.sbatch_executable,
                *RasSlurm._cluster_arguments(submission),
                "--parsable",
                str(submission.submission_directory / "submit.sbatch"),
            )
            cwd = submission.submission_directory
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"sbatch failed: {completed.stderr.strip()}")
        job_id = completed.stdout.strip().split(";", 1)[0]
        if not re.fullmatch(r"[0-9]+", job_id):
            raise RuntimeError(f"sbatch returned an invalid job ID: {completed.stdout!r}")
        submitted = SlurmSubmission(
            submission_id=submission.submission_id,
            submission_directory=submission.submission_directory,
            request_paths=submission.request_paths,
            site=submission.site,
            batch_sha256=submission.batch_sha256,
            launcher_sha256=submission.launcher_sha256,
            submit_sha256=submission.submit_sha256,
            launcher_version=submission.launcher_version,
            transport=submission.transport,
            remote_directory=submission.remote_directory,
            job_id=job_id,
        )
        submitted.write(submitted.submission_directory / "slurm_submission.json")
        return submitted

    @staticmethod
    @log_call
    def submit_batch(
        request_paths: Sequence[Union[str, Path]],
        submission_directory: Union[str, Path],
        *,
        site: SlurmSiteConfig,
        transport: SlurmTransportConfig = SlurmTransportConfig(),
        submission_id: Optional[str] = None,
    ) -> SlurmSubmission:
        """Render, stage, and submit one request pool or job array.

        Args:
            request_paths (Sequence[Union[str, Path]]): Request files.
            submission_directory (Union[str, Path]): Absent or empty directory.
            site (SlurmSiteConfig): Scheduler, image, and memory settings.
            transport (SlurmTransportConfig): Local or SSH transport.
            submission_id (Optional[str]): Allocation name; random if omitted.

        Returns:
            SlurmSubmission: Submitted handle with ``job_id``.

        Raises:
            ValueError: As raised by :meth:`render_submission`, :meth:`stage`,
                and :meth:`submit`.
            RuntimeError: As raised by :meth:`stage` and :meth:`submit`.
        """
        rendered = RasSlurm.render_submission(
            request_paths,
            submission_directory,
            site=site,
            submission_id=submission_id,
        )
        return RasSlurm.submit(RasSlurm.stage(rendered, transport))

    @staticmethod
    @log_call
    def status(submission: SlurmSubmission) -> SlurmStatus:
        """Read allocation and per-step state, exit, elapsed, and MaxRSS.

        Args:
            submission (SlurmSubmission): Submitted handle.

        Returns:
            SlurmStatus: ``NOT_SUBMITTED`` without a job ID; otherwise the
            ``sacct`` records, with ``squeue`` state for active jobs.

        Raises:
            RuntimeError: If ``sacct`` fails and ``squeue`` reports no job.
        """
        if submission.job_id is None:
            return SlurmStatus("NOT_SUBMITTED")
        command = RasSlurm._scheduler_command(
            submission,
            submission.site.sacct_executable,
            *RasSlurm._cluster_arguments(submission),
            "--jobs",
            submission.job_id,
            "--noheader",
            "--parsable2",
            "--format=JobIDRaw,JobName,State,ExitCode,MaxRSS,Elapsed",
        )
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
        if completed.returncode != 0:
            active = subprocess.run(
                RasSlurm._scheduler_command(
                    submission,
                    submission.site.squeue_executable,
                    *RasSlurm._cluster_arguments(submission),
                    "--jobs",
                    submission.job_id,
                    "--noheader",
                    "--format=%T",
                ),
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
            if active.returncode == 0 and active.stdout.strip():
                return SlurmStatus(
                    allocation_state=active.stdout.strip().splitlines()[0].upper()
                )
            raise RuntimeError(
                f"sacct failed and squeue had no active job: {completed.stderr.strip()}"
            )
        records = []
        for line in completed.stdout.splitlines():
            if not line.strip():
                continue
            columns = (line.split("|") + ["", "", "", "", "", ""])[:6]
            records.append(
                SlurmTaskAccounting(
                    job_id=columns[0].strip(),
                    job_name=columns[1].strip(),
                    state=columns[2].strip().split("+", 1)[0],
                    exit_code=columns[3].strip(),
                    max_rss=columns[4].strip(),
                    elapsed=columns[5].strip(),
                )
            )
        if submission.site.execution_mode == "array":
            allocation = _array_state(records, submission)
        else:
            allocation = next(
                (item.state for item in records if item.job_id == submission.job_id),
                records[0].state if records else "UNKNOWN",
            )
        if not records or allocation in {"PENDING", "RUNNING", "CONFIGURING", "UNKNOWN"}:
            # squeue reports the first listed state for arrays; sacct remains
            # the authority once every task has a terminal record.
            active = subprocess.run(
                RasSlurm._scheduler_command(
                    submission,
                    submission.site.squeue_executable,
                    *RasSlurm._cluster_arguments(submission),
                    "--jobs",
                    submission.job_id,
                    "--noheader",
                    "--format=%T",
                ),
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
            if active.returncode == 0 and active.stdout.strip():
                allocation = active.stdout.strip().splitlines()[0].strip().upper()
        return SlurmStatus(allocation_state=allocation, records=tuple(records))

    @staticmethod
    @log_call
    def cancel(submission: SlurmSubmission) -> bool:
        """Cancel a submitted allocation through its configured transport.

        Args:
            submission (SlurmSubmission): Submitted handle.

        Returns:
            bool: ``False`` if the handle has no job ID, otherwise ``True``.

        Raises:
            RuntimeError: If ``scancel`` fails.
        """
        if submission.job_id is None:
            return False
        completed = subprocess.run(
            RasSlurm._scheduler_command(
                submission,
                submission.site.scancel_executable,
                *RasSlurm._cluster_arguments(submission),
                submission.job_id,
            ),
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"scancel failed: {completed.stderr.strip()}")
        return True

    @staticmethod
    @log_call
    def collect(submission: SlurmSubmission) -> SlurmCollection:
        """Retrieve remote outputs only, then bind receipts to frozen requests.

        For SSH transports each request's output directory is copied back and
        result HDF digests are re-verified. Every receipt is checked with
        :func:`validate_execution_receipt` against the SIF identity, and each
        ``rc-###`` scheduler step must be ``COMPLETED`` with exit ``0:0``.

        Args:
            submission (SlurmSubmission): Submitted handle.

        Returns:
            SlurmCollection: Receipts (``None`` where invalid), per-request
            errors, and scheduler accounting. Collection is best effort per
            request; one failed transfer or receipt does not raise.

        Raises:
            ValueError: If rendered files no longer match their digests.
        """
        _validate_submission_files(submission)
        receipts = {}
        errors = {}
        if submission.transport.mode == "ssh":
            if not submission.remote_directory:
                raise ValueError("SSH submission has no remote staging directory")
            for request_path in submission.request_paths:
                request = RasExecutionRequest.read(request_path)
                _, output = request.resolve_paths(request_path)
                output.mkdir(parents=True, exist_ok=True)
                remote_output = PurePosixPath(submission.remote_directory) / (
                    f"bundles/{request.execution_id}/{request.output_directory}"
                )
                remote = (
                    f"{submission.transport.username}@{submission.transport.hostname}:"
                    f"{remote_output}/"
                )
                if submission.transport.transfer_mode == "scp":
                    command = _scp_base(submission.transport)
                    command.extend((remote + ".", str(output)))
                else:
                    command = [
                        submission.transport.rsync_executable,
                        "--archive",
                        remote,
                    ]
                    if (
                        submission.transport.port != 22
                        or submission.transport.identity_file
                    ):
                        remote_shell = [
                            submission.transport.ssh_executable,
                            "-p",
                            str(submission.transport.port),
                        ]
                        if submission.transport.identity_file:
                            remote_shell.extend(
                                ("-i", submission.transport.identity_file)
                            )
                        command.extend(("-e", shlex.join(remote_shell)))
                    command.append(str(output) + "/")
                try:
                    completed = subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        check=False,
                        shell=False,
                    )
                    if completed.returncode != 0:
                        errors[request.execution_id] = (
                            f"{submission.transport.transfer_mode} output collection failed: "
                            f"{completed.stderr.strip()}"
                        )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    errors[request.execution_id] = (
                        f"{submission.transport.transfer_mode} output collection failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
        for path in submission.request_paths:
            request = RasExecutionRequest.read(path)
            _, output = request.resolve_paths(path)
            receipt_path = output / "execution_receipt.json"
            try:
                expected_runtime = (
                    f"sif:sha256:{submission.site.apptainer_image_sha256}"
                )
                receipt = validate_execution_receipt(
                    path,
                    receipt_path,
                    expected_runtime_identity=expected_runtime,
                    verify_result_hdf_digest=submission.transport.mode == "ssh",
                )
                receipts[request.execution_id] = receipt
            except Exception as exc:
                receipts[request.execution_id] = None
                receipt_error = f"{type(exc).__name__}: {exc}"
                if request.execution_id in errors:
                    errors[request.execution_id] += f"; {receipt_error}"
                else:
                    errors[request.execution_id] = receipt_error
        accounting = None
        if submission.job_id:
            try:
                accounting = RasSlurm.status(submission)
            except Exception as exc:
                errors["__scheduler__"] = f"{type(exc).__name__}: {exc}"
        if accounting is not None:
            batch = json.loads(
                (submission.submission_directory / "slurm_batch.json").read_text(
                    encoding="utf-8"
                )
            )
            step_names = {
                item["execution_id"]: item["step_name"] for item in batch["steps"]
            }
            for execution_id, step_name in step_names.items():
                matches = [item for item in accounting.records if item.job_name == step_name]
                if len(matches) != 1:
                    errors[execution_id] = (
                        f"Expected exactly one scheduler record for {step_name}; "
                        f"found {len(matches)}"
                    )
                    receipts[execution_id] = None
                elif matches[0].state != "COMPLETED" or matches[0].exit_code != "0:0":
                    errors[execution_id] = (
                        f"Scheduler step {step_name} ended {matches[0].state} "
                        f"with {matches[0].exit_code}"
                    )
                    receipts[execution_id] = None
        return SlurmCollection(
            receipts=receipts, errors=errors, accounting=accounting
        )
