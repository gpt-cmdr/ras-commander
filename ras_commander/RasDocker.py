"""Run the published HEC-RAS preprocessing and native Linux compute images.

The Docker CLI must address a local daemon that can bind the supplied host
paths. Docker Desktop in Linux-container mode is supported. These helpers do
not transfer files to a remote daemon or require HEC-RAS on the Python host.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from numbers import Integral
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple, Union
import uuid

from .Decorators import log_call
from .LoggingConfig import get_logger
from .RasUtils import RasUtils
from ._container_process import run_streaming
from ._container_resume import find_resume, record_resume


logger = get_logger(__name__)
# Releases with the published Docker Hub v4/v1 pairs used as defaults. Other
# releases with a HEC Linux engine take their defaults from the packaged image
# catalog (RasContainerImages) or an explicit ``image=``.
_DOCKER_HUB_DEFAULT_VERSIONS = {"6.5", "6.6", "7.0.1"}
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_OWNER_LABEL = "info.rascommander.docker-run-owner"
_RESERVED_MOUNTS = {
    "job", "runtime", "opt", "usr", "etc", "proc", "dev", "sys", "run",
    "tmp", "bin", "sbin", "lib", "lib64", "home", "root",
}


@dataclass
class ContainerResult:
    """A Docker stage result, including its unmodified container receipt.

    ``success`` requires both Docker exit zero and a successful receipt matching
    this invocation. ``receipt_path`` is the expected host path, even when a
    failure prevented receipt creation. ``error`` explains host-side failures;
    container diagnostics remain available in ``receipt``, ``stdout`` and
    ``stderr``. The result is bool-compatible.
    """

    success: bool
    stage: str
    project_path: Path
    plan_number: str
    receipt_path: Path
    receipt: Dict[str, Any] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    returncode: Optional[int] = None
    error: Optional[str] = None
    resumed: bool = False
    duration_seconds: float = 0.0

    def __bool__(self) -> bool:
        return self.success


@dataclass(frozen=True)
class ContainerEvent:
    """A host lifecycle or live output event, scoped to one project and stage.

    ``kind`` is ``start``, ``message``, ``complete`` or ``resumed``. Messages
    preserve the source stream. Completion success includes receipt validation.
    No estimated simulation percentage is inferred from elapsed time.
    """

    kind: str
    stage: str
    project_path: Path
    plan_number: str
    run_id: str
    message: str = ""
    stream: Optional[str] = None
    success: Optional[bool] = None


@dataclass
class ContainerBatchResult:
    """Ordered per-job stage results and a stable, exportable ``summary_df``.

    Failed jobs remain in the summary. ``success`` is true only if every job
    succeeded; an empty batch is successful. Batch execution is on the host.
    """

    results: list = field(default_factory=list)
    rows: list = field(default_factory=list)

    @property
    def success(self) -> bool:
        return all(row["success"] for row in self.rows)

    def __bool__(self) -> bool:
        return self.success

    @property
    def summary_df(self):
        """One row per submitted job, including skipped stages and failures."""
        import pandas as pd
        from .schemas import DATAFRAME_SCHEMAS

        columns = DATAFRAME_SCHEMAS["container_batch_summary"]["columns"]
        return pd.DataFrame({
            item["name"]: pd.Series(
                [row.get(item["name"]) for row in self.rows],
                dtype=item["dtype"],
            )
            for item in columns
        })


class RasDocker:
    """Static API for the two-container HEC-RAS workflow.

    Use a disposable, complete model copy: both stages modify the project bind
    mount. Dependency mounts are read-only. A preprocessing success means the
    compiled inputs are ready; native computation subsequently produces the
    final plan HDF with unsteady results.
    """

    @staticmethod
    @log_call
    def preprocess_plan(
        project_path: Union[str, Path], plan_number: Union[str, int], *,
        version: str = "6.5", image: Optional[str] = None,
        mounts: Optional[Mapping[str, Union[str, Path]]] = None,
        timeout: int = 900, num_cores: int = 2,
        replace_generated: bool = False, docker_executable: str = "docker",
        pull: str = "missing", run_id: Optional[str] = None, user: str = "root",
        stream_callback: Optional[Any] = None, resume: bool = False,
        apparmor_profile: Optional[str] = None,
    ) -> ContainerResult:
        """Create ``.tmp.hdf``, ``.b##`` and ``.x##`` in the Wine image.

        Preparation runs with Docker networking disabled. Supply all model
        inputs through the project folder and dependency mounts.

        Args:
            project_path: Explicit host ``.prj`` file in a working model copy.
            plan_number: Plan number, such as ``"01"`` or ``1``.
            version: Matching HEC-RAS image version: ``"6.5"``, ``"6.6"`` or ``"7.0.1"``.
            image: Image override. Defaults to the published version's ``v4``.
            mounts: Container absolute destination to host source mapping, for
                example ``{"/source_terrain": terrain, "/projection": crs}``.
                These mounts are read-only; the project folder is ``/job`` RW.
            timeout: In-container timeout in seconds. Docker startup, pulling
                and shutdown receive an additional 120 seconds on the host.
                Pull a large image separately if the initial download is slow.
            num_cores: Integer from 1 through 8 (default 2). Sets Docker's CPU
                quota and passes the same count to the in-container worker,
                which sets the selected HEC-RAS plan's processor count.
            replace_generated: Explicit permission to replace existing outputs.
                Defaults to False; use a fresh model copy when enabling it.
            docker_executable: Docker CLI executable path, not a shell command.
            pull: Docker pull policy: ``"always"``, ``"missing"`` or ``"never"``.
                Use ``"always"`` to refresh an image published under the same tag.
            run_id: Optional unique 1–64 character run ID. IDs cannot be reused,
                including after failed launches; omitted IDs are generated.
            user: Container user; ``"root"`` supports Windows bind mounts.
            apparmor_profile: Optional AppArmor profile for the container
                (``--security-opt apparmor=<profile>``). Hosts whose default
                Docker profile denies Wine's sockets (``wineserver: socket:
                Permission denied``) need ``"unconfined"`` or a site profile.
            stream_callback: Partial ExecutionCallback object. An optional
                ``on_container_event(event)`` receives project/stage identity,
                live stdout/stderr, validated completion and resume events.
                Ordinary callback exceptions are logged; interrupts propagate.
            resume: Reuse an unchanged successful stage recorded by this host
                API. Checks model, dependencies, options and output contents.
                A miss executes normally; it does not authorize replacement.

        Returns:
            ContainerResult: Receipt and process diagnostics; failed receipts
            are retained. Invalid inputs or reused run IDs raise before launch.
        """
        return RasDocker._execute(
            "prepare", project_path, plan_number, version=version, image=image,
            mounts=mounts, timeout=timeout, num_cores=num_cores,
            replace_generated=replace_generated, docker_executable=docker_executable,
            pull=pull, run_id=run_id, user=user, prepare_receipt=None,
            apparmor_profile=apparmor_profile,
            stream_callback=stream_callback, resume=resume,
        )

    @staticmethod
    @log_call
    def compute_plan(
        project_path: Union[str, Path], plan_number: Union[str, int], *,
        version: str = "6.5", image: Optional[str] = None,
        mounts: Optional[Mapping[str, Union[str, Path]]] = None,
        timeout: int = 14400, num_cores: int = 2,
        replace_generated: bool = False, docker_executable: str = "docker",
        pull: str = "missing", run_id: Optional[str] = None, user: str = "root",
        prepare_receipt: Optional[Union[str, Path]] = None,
        stream_callback: Optional[Any] = None, resume: bool = False,
        apparmor_profile: Optional[str] = None,
    ) -> ContainerResult:
        """Run preprocessed inputs with the native Linux unsteady solver image.

        Parameters follow :meth:`preprocess_plan`. The default image is
        ``rascommander/hec-ras-linux-unsteady_{version}:v1``. This stage passes
        ``num_cores`` to the container, whose worker calls
        :meth:`RasCmdr.compute_plan_linux`. Prepare matching-version inputs first.
        Successful native computation promotes ``.p##.tmp.hdf`` to ``.p##.hdf``.
        ``prepare_receipt`` may explicitly select a ``prepare.json`` inside the
        project folder. Otherwise the worker selects the latest matching valid
        preparation receipt.
        """
        return RasDocker._execute(
            "compute", project_path, plan_number, version=version, image=image,
            mounts=mounts, timeout=timeout, num_cores=num_cores,
            replace_generated=replace_generated, docker_executable=docker_executable,
            pull=pull, run_id=run_id, user=user, prepare_receipt=prepare_receipt,
            apparmor_profile=apparmor_profile,
            stream_callback=stream_callback, resume=resume,
        )

    @staticmethod
    @log_call
    def run_plan(
        project_path: Union[str, Path], plan_number: Union[str, int], *,
        version: str = "6.5", preprocess_image: Optional[str] = None,
        compute_image: Optional[str] = None,
        mounts: Optional[Mapping[str, Union[str, Path]]] = None,
        preprocess_timeout: int = 900, compute_timeout: int = 14400,
        num_cores: int = 2, replace_generated: bool = False,
        docker_executable: str = "docker", pull: str = "missing",
        run_id: Optional[str] = None, user: str = "root",
        stream_callback: Optional[Any] = None, resume: bool = False,
        apparmor_profile: Optional[str] = None,
    ) -> Tuple[ContainerResult, Optional[ContainerResult]]:
        """Prepare then compute, stopping if preparation fails.

        Returns ``(preparation, computation)``. Computation is None after a
        failed preparation. The native image reference must resolve before
        preparation. Pass ``compute_image`` for releases without a cataloged solver.
        An optional run ID is a prefix of at most 56 characters. The
        ``-prepare`` and ``-compute`` suffixes identify separate receipts.
        """
        if run_id is not None and (
            not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)
            or len(run_id) > 56
        ):
            raise ValueError("run_plan run_id must be a valid run ID of at most 56 characters")
        RasDocker._validate_version(version)
        compute_image = RasDocker._resolve_image(
            "compute", version, compute_image, image_option="compute_image"
        )
        common = dict(
            version=version, mounts=mounts, num_cores=num_cores,
            replace_generated=replace_generated, docker_executable=docker_executable,
            pull=pull, user=user,
            stream_callback=stream_callback, resume=resume,
            apparmor_profile=apparmor_profile,
        )
        prepared = RasDocker.preprocess_plan(
            project_path, plan_number, image=preprocess_image,
            timeout=preprocess_timeout, run_id=f"{run_id}-prepare" if run_id else None,
            **common,
        )
        if not prepared:
            return prepared, None
        computed = RasDocker.compute_plan(
            project_path, plan_number, image=compute_image,
            timeout=compute_timeout, run_id=f"{run_id}-compute" if run_id else None,
            prepare_receipt=prepared.receipt_path,
            **common,
        )
        return prepared, computed

    @staticmethod
    @log_call
    def run_batch(jobs: Iterable[Mapping[str, Any]], *, stage: str = "run", **options) -> ContainerBatchResult:
        """Run independent working copies sequentially and collect every outcome.

        Each job maps ``project_path`` and ``plan_number`` plus optional overrides
        accepted by :meth:`run_plan` (``stage='run'``), :meth:`preprocess_plan`
        (``'prepare'``), or :meth:`compute_plan` (``'compute'``). Shared options,
        including ``resume`` and ``stream_callback``, are keyword arguments.
        Job overrides win. A failed job does not prevent later jobs from running.
        KeyboardInterrupt stops the batch and cleans up the active container.

        No pool runs inside a container. For concurrent jobs, an external
        scheduler can call the single-plan APIs on separate working folders.
        Summary rows identify success, reuse, durations, receipts and errors.
        """
        methods = {"run": RasDocker.run_plan, "prepare": RasDocker.preprocess_plan,
                   "compute": RasDocker.compute_plan}
        if stage not in methods:
            raise ValueError("stage must be 'run', 'prepare' or 'compute'")
        batch = ContainerBatchResult()
        for index, job in enumerate(jobs):
            prepared = computed = None
            started = time.monotonic()
            row = {"job_index": index, "project_path": None, "plan_number": None,
                   "stage": stage, "success": False, "resumed": False,
                   "status": "failed", "duration_seconds": 0.0,
                   "prepare_receipt": None, "compute_receipt": None, "error": None}
            try:
                if not isinstance(job, Mapping):
                    raise TypeError("Each batch job must be a mapping")
                kwargs = {**options, **job}
                row["project_path"] = str(
                    RasUtils.safe_resolve(Path(kwargs["project_path"]).expanduser())
                )
                row["plan_number"] = RasDocker._normalize_plan(kwargs["plan_number"])
                value = methods[stage](**kwargs)
                if stage == "run":
                    prepared, computed = value
                elif stage == "prepare":
                    prepared = value
                else:
                    computed = value
                stages = [item for item in (prepared, computed) if item is not None]
                row["success"] = all(item.success for item in stages)
                if stage == "run" and computed is None:
                    row["success"] = False
                row["resumed"] = row["success"] and all(item.resumed for item in stages)
                row["status"] = "resumed" if row["resumed"] else ("succeeded" if row["success"] else "failed")
                row["error"] = "; ".join(item.error or str(item.receipt.get("error", "Container stage failed"))
                                            for item in stages if not item.success) or None
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
            row["duration_seconds"] = time.monotonic() - started
            if prepared is not None:
                row["prepare_receipt"] = str(prepared.receipt_path)
            if computed is not None:
                row["compute_receipt"] = str(computed.receipt_path)
            batch.results.append((prepared, computed))
            batch.rows.append(row)
        return batch

    @staticmethod
    def _notify(callback, method, *args):
        if callback is None:
            return
        try:
            function = getattr(callback, method, None)
            if function is not None:
                function(*args)
        except Exception:
            logger.warning("Container callback %s failed", method, exc_info=True)

    @staticmethod
    def _validate_version(version):
        from .RasContainerImages import applicable_roles, normalize_version

        try:
            folder = normalize_version(version)
        except ValueError as exc:
            raise ValueError(f"version must be a HEC-RAS release such as '6.6': {exc}") from exc
        if folder != version:
            raise ValueError(f"version must be the install folder name {folder!r}")
        if "linux-unsteady" not in applicable_roles(version):
            raise ValueError(
                f"RasDocker runs Wine preprocessing then a native Linux solve; HEC-RAS {version} "
                "has no HEC Linux engine. Run it entirely under Wine with RasPortableDocker or RasSlurm."
            )

    @staticmethod
    def _resolve_image(stage, version, image, *, image_option="image"):
        family = "wine-precompute" if stage == "prepare" else "linux-unsteady"
        tag = "v4" if stage == "prepare" else "v1"
        if image is None and version in _DOCKER_HUB_DEFAULT_VERSIONS:
            image = f"rascommander/hec-ras-{family}_{version}:{tag}"
        elif image is None:
            from .RasContainerImages import RasContainerImages

            try:
                image = RasContainerImages.get(family, version).reference
            except LookupError as exc:
                raise ValueError(
                    f"No published {family} image for HEC-RAS {version}. "
                    f"To use a matching local or registry image, pass {image_option}=."
                ) from exc
        if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() or c == "\x00" for c in image):
            raise ValueError("image must be a Docker image reference, not CLI options")
        known_image = re.search(r"(?:^|/)hec-ras-(wine-precompute|linux-unsteady)_([^:@/]+)(?=[:@]|$)", image)
        if known_image and (known_image.group(1) != family or known_image.group(2) != version):
            raise ValueError("Image stage/version does not match the requested stage/version")
        return image

    @staticmethod
    def _execute(stage, project_path, plan_number, *, version, image, mounts,
                 timeout, num_cores, replace_generated, docker_executable, pull,
                 run_id, user, prepare_receipt, stream_callback=None, resume=False,
                 apparmor_profile=None):
        started = time.monotonic()
        RasDocker._validate_version(version)
        for name, value in (("timeout", timeout), ("num_cores", num_cores)):
            if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if num_cores > 8:
            raise ValueError("num_cores must be between 1 and 8")
        if not isinstance(resume, bool):
            raise ValueError("resume must be a bool")
        if not isinstance(replace_generated, bool):
            raise ValueError("replace_generated must be a bool")
        if pull not in {"always", "missing", "never"}:
            raise ValueError("pull must be 'always', 'missing' or 'never'")
        for name, value in (("docker_executable", docker_executable), ("user", user)):
            if not isinstance(value, str) or not value.strip() or any(c in value for c in "\x00\r\n"):
                raise ValueError(f"{name} must be a nonempty string without control characters")
        if apparmor_profile is not None and not (
                isinstance(apparmor_profile, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", apparmor_profile)):
            raise ValueError("apparmor_profile must be a profile name such as 'unconfined'")
        project = RasUtils.safe_resolve(Path(project_path).expanduser())
        if not project.is_file() or project.suffix.lower() != ".prj":
            raise ValueError("project_path must point to an existing .prj file")
        plan = RasDocker._normalize_plan(plan_number)
        image = RasDocker._resolve_image(stage, version, image)
        mount_args, normalized_mounts = RasDocker._mount_arguments(project.parent, mounts)
        selected_receipt = None
        if prepare_receipt is not None:
            selected = RasUtils.safe_resolve(Path(prepare_receipt).expanduser())
            if (not selected.is_file() or selected.name != "prepare.json"
                    or not selected.is_relative_to(project.parent)
                    or not selected.resolve(strict=True).is_relative_to(
                        project.parent.resolve(strict=True)
                    )):
                raise ValueError("prepare_receipt must be a prepare.json file inside the project folder")
            selected_receipt = "/job/" + selected.relative_to(project.parent).as_posix()
        if run_id is None:
            run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:16]
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must use 1–64 letters, digits, periods, underscores or hyphens, starting with a letter or digit")
        identity = {"version": version, "image": image, "num_cores": int(num_cores),
                    "mounts": {destination: str(source)
                               for destination, source in normalized_mounts.items()},
                    "prepare_receipt": str(selected) if prepare_receipt is not None else None}
        if resume:
            cached = find_resume(project, plan, stage, identity)
            if cached is not None:
                result = ContainerResult(True, stage, project, plan, Path(cached["receipt_path"]),
                                         receipt=cached["receipt"], resumed=True,
                                         duration_seconds=time.monotonic() - started)
                RasDocker._notify(stream_callback, "on_container_event", ContainerEvent(
                    "resumed", stage, project, plan, result.receipt["run_id"], success=True))
                return result
        runs = project.parent / ".ras-commander" / "runs"
        # An exclusive claim prevents concurrent calls from crediting each
        # other's receipt. Keep it after launch failures to prohibit ID reuse.
        if not runs.resolve().is_relative_to(project.parent.resolve(strict=True)):
            raise ValueError("Receipt directory must remain inside the project folder")
        runs.mkdir(parents=True, exist_ok=True)
        run_dir = runs / run_id
        if run_dir.exists() or run_dir.is_symlink():
            raise FileExistsError(f"Run ID already exists: {run_id}")
        claim = runs / f".{run_id}.docker-claim"
        with claim.open("x", encoding="utf-8") as handle:
            json.dump({"run_id": run_id, "stage": stage, "image": image}, handle)
        receipt_path = run_dir / f"{'prepare' if stage == 'prepare' else 'compute'}.json"
        result = ContainerResult(False, stage, project, plan, receipt_path)
        owner = uuid.uuid4().hex
        name = f"ras-commander-{stage}-{owner}"
        logger.info("Starting Docker %s for plan %s with HEC-RAS %s", stage, plan, version)
        with tempfile.TemporaryDirectory(prefix="ras-docker-") as control_dir:
            cid_file = Path(control_dir) / "container.id"
            command = [docker_executable, "run", "--rm", "--pull", pull,
                       "--name", name, "--label", f"{_OWNER_LABEL}={owner}",
                       "--cidfile", str(cid_file), "--user", user,
                       *(["--security-opt", f"apparmor={apparmor_profile}"] if apparmor_profile else []),
                       *(["--network", "none"] if stage == "prepare" else []),
                       "--cpus", str(num_cores), *mount_args,
                       image, stage, "--project", f"/job/{project.name}", "--plan", plan,
                       "--timeout", str(timeout), "--run-id", run_id,
                       "--num-cores", str(num_cores)]
            if selected_receipt is not None:
                command += ["--prepare-receipt", selected_receipt]
            if replace_generated:
                command.append("--replace-generated")
            try:
                RasDocker._notify(stream_callback, "on_container_event", ContainerEvent(
                    "start", stage, project, plan, run_id))
                if stage == "prepare":
                    RasDocker._notify(stream_callback, "on_prep_start", plan)
                else:
                    RasDocker._notify(stream_callback, "on_exec_start", plan, subprocess.list2cmdline(command))
                def on_line(stream, message):
                    RasDocker._notify(stream_callback, "on_container_event", ContainerEvent(
                        "message", stage, project, plan, run_id, message=message, stream=stream))
                    RasDocker._notify(stream_callback, "on_exec_message", plan, message)
                completed = run_streaming(command, timeout=int(timeout) + 120, on_line=on_line)
                result.stdout = completed.stdout or ""
                result.stderr = completed.stderr or ""
                result.returncode = completed.returncode
            except subprocess.TimeoutExpired as exc:
                result.stdout = RasDocker._text(exc.stdout)
                result.stderr = RasDocker._text(exc.stderr)
                result.error = f"Docker exceeded the {int(timeout) + 120}s host timeout"
                cleanup_error = RasDocker._cleanup_owned(docker_executable, name, owner, cid_file)
                if cleanup_error:
                    result.error += f"; {cleanup_error}"
            except OSError as exc:
                if getattr(exc, "_ras_container_cli_started", False):
                    result.error = f"Docker output transport failed: {exc}"
                    cleanup_error = RasDocker._cleanup_owned(docker_executable, name, owner, cid_file)
                    if cleanup_error:
                        result.error += f"; {cleanup_error}"
                else:
                    result.error = f"Could not launch Docker: {exc}"
            except BaseException:
                RasDocker._cleanup_owned(docker_executable, name, owner, cid_file)
                raise
        RasDocker._read_receipt(result, run_id, version)
        result.duration_seconds = time.monotonic() - started
        if result.success and resume:
            record_resume(project, plan, stage, identity, result.receipt_path)
        if stage == "prepare":
            if result.success:
                RasDocker._notify(stream_callback, "on_prep_complete", plan)
        else:
            RasDocker._notify(stream_callback, "on_exec_complete", plan, result.success, result.duration_seconds)
            RasDocker._notify(stream_callback, "on_verify_result", plan, result.success)
        RasDocker._notify(stream_callback, "on_container_event", ContainerEvent(
            "complete", stage, project, plan, run_id, success=result.success,
            message=result.error or ""))
        logger.info("Docker %s for plan %s: %s", stage, plan, "succeeded" if result else "failed")
        return result

    @staticmethod
    def _normalize_plan(value):
        if isinstance(value, bool) or not isinstance(value, (str, Integral)):
            raise ValueError("plan_number must be an integer or one or two digits")
        text = str(value)
        if not re.fullmatch(r"[0-9]{1,2}", text) or int(text) < 1:
            raise ValueError("plan_number must be between 01 and 99")
        return text.zfill(2)

    @staticmethod
    def _mount_arguments(project_folder, mounts):
        if mounts is not None and not isinstance(mounts, Mapping):
            raise TypeError("mounts must map container destinations to host paths")
        entries = [("/job", project_folder, False)]
        destinations = []
        for destination, source in (mounts or {}).items():
            if not isinstance(destination, str):
                raise ValueError("Mount destinations must be absolute container paths")
            path = PurePosixPath(destination)
            if (not destination.startswith("/") or destination.startswith("//")
                    or "\\" in destination or ".." in path.parts or len(path.parts) < 2
                    or path.parts[1] in _RESERVED_MOUNTS):
                raise ValueError(f"Unsafe or reserved mount destination: {destination}")
            normalized = path.as_posix()
            if any(path == prior or path in prior.parents or prior in path.parents for prior in destinations):
                raise ValueError(f"Overlapping dependency mount destination: {destination}")
            destinations.append(path)
            source_path = RasUtils.safe_resolve(Path(source).expanduser())
            if not source_path.exists():
                raise FileNotFoundError(f"Dependency mount source does not exist: {source_path}")
            entries.append((normalized, source_path, True))
        arguments = []
        for destination, source, readonly in entries:
            # Docker --mount is a CSV mini-language even with shell=False.
            # Reject delimiters rather than allowing extra mount properties.
            if any(char in str(source) + destination for char in ',"\x00\r\n'):
                raise ValueError("Docker bind paths cannot contain commas, quotes, NUL or newlines")
            spec = f"type=bind,src={source},dst={destination}"
            if readonly:
                spec += ",readonly"
            arguments += ["--mount", spec]
        return arguments, {
            destination: source
            for destination, source, _readonly in entries
            if destination != "/job"
        }

    @staticmethod
    def _read_receipt(result, run_id, version):
        diagnostics = []
        try:
            receipt_file = RasUtils.safe_resolve(result.receipt_path)
            if (not receipt_file.is_relative_to(result.project_path.parent)
                    or not receipt_file.resolve(strict=True).is_relative_to(
                        result.project_path.parent.resolve(strict=True)
                    )):
                raise ValueError("Receipt path escapes the project folder")
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict):
                raise ValueError("Receipt must be a JSON object")
            result.receipt = receipt
            if receipt.get("schema") != "ras-commander-job/v1":
                diagnostics.append("Container receipt schema is not ras-commander-job/v1")
            expected = {"run_id": run_id, "command": result.stage,
                        "project": result.project_path.name, "plan": result.plan_number}
            for field_name, value in expected.items():
                if receipt.get(field_name) != value:
                    diagnostics.append(f"Receipt {field_name} does not match this invocation")
            runtime = receipt.get("runtime")
            expected_kind = "wine" if result.stage == "prepare" else "native"
            if not isinstance(runtime, dict) or runtime.get("kind") != expected_kind:
                diagnostics.append(f"Container receipt runtime kind is not {expected_kind}")
            versions = [receipt.get("hec_ras_version")]
            if isinstance(runtime, dict):
                versions.append(runtime.get("hec_ras_version"))
            else:
                versions.append(None)
            if not isinstance(runtime, dict) or runtime.get("hec_ras_version") is None:
                diagnostics.append("Container receipt runtime lacks a HEC-RAS version")
            if any(str(value) != version for value in versions if value is not None):
                diagnostics.append("Receipt HEC-RAS version does not match the requested version")
            if receipt.get("status") != "succeeded":
                diagnostics.append("Container receipt does not report success")
            stage_result = receipt.get("result")
            if not isinstance(stage_result, dict):
                diagnostics.append("Container receipt lacks a stage result")
            elif result.stage == "prepare":
                if (stage_result.get("timed_out") is not False
                        or stage_result.get("full_result_copied") is not False):
                    diagnostics.append("Preparation receipt records incomplete or fallback output")
            elif (stage_result.get("success") is not True
                    or stage_result.get("completion_verified") is not True):
                diagnostics.append("Compute receipt does not verify successful completion")
            artifacts = receipt.get("artifacts")
            if not isinstance(artifacts, list) or not artifacts:
                diagnostics.append("Container receipt lacks an artifact inventory")
            else:
                artifact_paths = set()
                malformed_artifact = False
                for item in artifacts:
                    path_value = item.get("path") if isinstance(item, dict) else None
                    relative = PurePosixPath(path_value) if isinstance(path_value, str) else None
                    if (
                        not isinstance(item, dict)
                        or relative is None
                        or relative.is_absolute()
                        or ".." in relative.parts
                        or "\\" in path_value
                        or ":" in path_value
                        or relative.as_posix() != path_value
                        or isinstance(item.get("size_bytes"), bool)
                        or not isinstance(item.get("size_bytes"), int)
                        or item["size_bytes"] <= 0
                        or not isinstance(item.get("sha256"), str)
                        or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                    ):
                        malformed_artifact = True
                        continue
                    artifact_paths.add(path_value)
                    artifact_file = RasUtils.safe_resolve(
                        result.project_path.parent.joinpath(*relative.parts)
                    )
                    try:
                        canonical_artifact = artifact_file.resolve(strict=True)
                        canonical_root = result.project_path.parent.resolve(strict=True)
                        linked = artifact_file.is_symlink() or (
                            hasattr(artifact_file, "is_junction")
                            and artifact_file.is_junction()
                        )
                        if (not artifact_file.is_relative_to(result.project_path.parent)
                                or not canonical_artifact.is_relative_to(canonical_root)):
                            raise ValueError("path escapes the project folder")
                        if linked or not artifact_file.is_file():
                            raise ValueError("path is not a regular file")
                        actual = RasDocker._stable_artifact_state(artifact_file)
                        if actual["size_bytes"] != item["size_bytes"]:
                            raise ValueError("size does not match the receipt")
                        if actual["sha256"] != item["sha256"]:
                            raise ValueError("SHA-256 does not match the receipt")
                    except (OSError, ValueError) as exc:
                        diagnostics.append(
                            f"Container receipt artifact {path_value!r} is invalid: {exc}"
                        )
                if malformed_artifact or len(artifact_paths) != len(artifacts):
                    diagnostics.append("Container receipt has a malformed artifact inventory")
                if result.stage == "prepare":
                    geometry = receipt.get("geometry")
                    if not isinstance(geometry, str) or not re.fullmatch(r"[0-9]{2}", geometry):
                        diagnostics.append("Preparation receipt lacks a geometry number")
                        expected_artifacts = set()
                    else:
                        expected_artifacts = {
                            result.project_path.with_suffix(suffix).name
                            for suffix in (
                                f".p{result.plan_number}.tmp.hdf",
                                f".b{result.plan_number}",
                                f".x{geometry}",
                            )
                        }
                else:
                    expected_artifacts = {
                        result.project_path.with_suffix(f".p{result.plan_number}.hdf").name
                    }
                if not expected_artifacts.issubset(artifact_paths):
                    diagnostics.append("Container receipt lacks expected output artifacts")
        except (OSError, ValueError) as exc:
            diagnostics.append(f"Could not validate container receipt: {exc}")
        if result.returncode != 0:
            diagnostics.append(f"Docker return code: {result.returncode}")
        if diagnostics:
            result.error = "; ".join(([result.error] if result.error else []) + diagnostics)
        result.success = result.error is None

    @staticmethod
    def _stable_artifact_state(path):
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        after = path.stat()
        before_identity = (before.st_size, before.st_mtime_ns, before.st_ino)
        after_identity = (after.st_size, after.st_mtime_ns, after.st_ino)
        if before_identity != after_identity:
            raise ValueError("file changed while validating receipt evidence")
        return {"size_bytes": after.st_size, "sha256": digest.hexdigest()}

    @staticmethod
    def _text(value):
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")

    @staticmethod
    def _cleanup_owned(executable, name, owner, cid_file):
        """Remove only a container carrying this invocation's random label."""
        target = name
        try:
            if cid_file.is_file():
                candidate = cid_file.read_text(encoding="utf-8").strip()
                if re.fullmatch(r"[a-f0-9]{64}", candidate):
                    target = candidate
            inspected = subprocess.run(
                [executable, "inspect", "--format", "{{json .Config.Labels}}", target],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                shell=False, timeout=15,
            )
            if inspected.returncode != 0:
                return "Container cleanup could not verify whether the owned container remains; check Docker"
            labels = json.loads(inspected.stdout)
            if not isinstance(labels, dict) or labels.get(_OWNER_LABEL) != owner:
                return "Container cleanup refused an ownership-label mismatch"
            removed = subprocess.run(
                [executable, "rm", "--force", target], capture_output=True,
                text=True, encoding="utf-8", errors="replace", shell=False, timeout=30,
            )
            if removed.returncode != 0:
                return "Docker could not remove the owned container: " + removed.stderr.strip()
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return f"Owned-container cleanup failed: {exc}"
        return None
