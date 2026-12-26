"""Execute Ras8 plans, the Ras8 counterpart of ``RasCmdr``.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta (see
``Ras8Install.SUPPORTED_BUILD``). Older builds are not supported.

Ras8 writes property tables back into geometry ``.h5`` files when it
prepares or solves a plan, so ``dest_folder`` copies the project first and
runs there, leaving the source untouched. Solver failures are returned as
``success=False`` with Ras8's ``FAIL:`` steps instead of being raised; bad
arguments, a missing install, or a timeout still raise.

``compute_plan`` moves an existing result of the same name aside before the
solve, so a file found afterwards was written by this run. It never deletes
the earlier result.

Example:
    >>> from ras_commander.ras8 import Ras8Cmdr, Ras8Examples, init_ras8_project
    >>> ras8 = init_ras8_project(Ras8Examples.extract_project("Culverts Example - Tulsa"))
    >>> run = Ras8Cmdr.compute_plan("Pl1", dest_folder="Tulsa run", ras_object=ras8)
    >>> run.success, run.result_file
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .._destination_lease import DestinationLease
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .Ras8Cli import Ras8Cli, Ras8CliError, Ras8CliResult
from .Ras8Prj import Ras8Prj, init_ras8_project

logger = get_logger(__name__)

PathLike = Union[str, Path]

# Characters Windows refuses in a file name, plus both path separators.
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAME = re.compile(r"(?i)(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])\s*(\..*)?")


@dataclass
class Ras8ComputeResult:
    """Outcome of one Ras8 plan computation.

    ``success`` is True only when every command exited 0, this run wrote
    ``result_file``, and Ras8 reports ``ComputedSuccessfully`` for it.
    ``result_file`` is None when this run wrote no file.
    ``previous_result_file`` is where ``compute_plan`` left an earlier result
    of the same name: set aside as ``<name>.h5.previous-<N>`` when this run
    wrote a new file, or back under its own name when it did not.

    On failure, ``error`` holds Ras8's ``FAIL:`` steps or, when it printed
    none (``plan prepare`` reports problems as plain messages), its last
    output line; the full output is in ``commands``. ``ras_object`` is the
    project that ran (the copy when ``dest_folder`` was used), refreshed
    after the run.
    """

    plan_name: str
    success: bool
    project_folder: Path
    plan_file: Optional[Path]
    result_file: Optional[Path]
    ready_to_run_file: Optional[Path] = None
    failed_steps: List[str] = field(default_factory=list)
    error: Optional[str] = None
    elapsed_seconds: float = 0.0
    result_info: Optional[Dict[str, Any]] = None
    commands: List[Ras8CliResult] = field(default_factory=list)
    ras_object: Optional[Ras8Prj] = field(default=None, repr=False)
    previous_result_file: Optional[Path] = None

    def __bool__(self) -> bool:
        return self.success


@dataclass
class Ras8ProjectComputeResult:
    """Outcome of ``Ras8Cmdr.compute_project``: the ``project solve`` command
    plus one :class:`Ras8ComputeResult` per plan in the project."""

    success: bool
    project_folder: Path
    plans: List[Ras8ComputeResult]
    command: Optional[Ras8CliResult] = None
    elapsed_seconds: float = 0.0
    ras_object: Optional[Ras8Prj] = field(default=None, repr=False)

    def __bool__(self) -> bool:
        return self.success

    @property
    def failed_plans(self) -> List[str]:
        return [plan.plan_name for plan in self.plans if not plan.success]


def _run(results: List[Ras8CliResult], method, *args, **kwargs) -> Ras8CliResult:
    """Call a Ras8Cli method, keeping its result whether it passed or failed."""
    try:
        result = method(*args, **kwargs)
    except Ras8CliError as error:
        result = error.result
    results.append(result)
    return result


def _check_result_name(result_name: str) -> str:
    """Return ``result_name`` when it is a plain file name, else raise ValueError."""
    if (
        not isinstance(result_name, str)
        or not result_name.strip()
        or _UNSAFE_NAME.search(result_name)
        or result_name[-1] in ". "
        or _RESERVED_NAME.fullmatch(result_name)
    ):
        raise ValueError(
            f"result_name must be a plain file name without folders, drive or reserved characters, got {result_name!r}"
        )
    return result_name


def _set_aside(result_file: Path) -> Optional[Path]:
    """Rename an existing result to an unused ``<name>.h5.previous-<N>``; None when there is none.

    The new name does not end in ``.h5``, so neither Ras8 nor ``Ras8Prj``
    lists it as a result.
    """
    if not result_file.exists():
        return None
    number = 1
    while (aside := result_file.with_name(f"{result_file.name}.previous-{number}")).exists():
        number += 1
    result_file.rename(aside)
    return aside


def _restore(aside: Optional[Path], result_file: Path) -> Optional[Path]:
    """Put a set-aside result back unless this run wrote ``result_file``; return where it is.

    Runs on failure paths, so a result that cannot be renamed back stays set
    aside and is reported instead of hiding the original failure.
    """
    if aside is None or result_file.exists():
        return aside
    try:
        aside.rename(result_file)
    except OSError as error:
        logger.error("Could not restore the earlier Ras8 result; it is kept as %s: %s", aside.name, error)
        return aside
    return result_file


class Ras8Cmdr:
    """Static methods that run Ras8 plans through :class:`Ras8Cli`.

    There is no global Ras8 project; pass ``ras_object`` from
    :func:`init_ras8_project`.
    """

    @staticmethod
    def _require(ras_object: Optional[Ras8Prj]) -> Ras8Prj:
        if ras_object is None:
            raise ValueError("ras_object is required; create one with init_ras8_project().")
        ras_object.check_initialized()
        return ras_object

    @staticmethod
    @log_call
    def prepare_destination(
        ras_object: Ras8Prj,
        dest_folder: Optional[PathLike] = None,
        overwrite_dest: bool = False,
    ) -> Ras8Prj:
        """Copy a project into ``dest_folder`` and return the copy as a ``Ras8Prj``.

        Args:
            ras_object: Source project.
            dest_folder: A folder name (placed beside the project folder) or a
                full path. None, or the project folder itself, returns
                ``ras_object`` unchanged so the run happens in place.
            overwrite_dest: Replace a non-empty ``dest_folder``.

        Raises:
            FileExistsError: ``dest_folder`` is not empty and ``overwrite_dest`` is False.
            RuntimeError: Another RAS Commander run uses ``dest_folder``. Nothing is deleted.
        """
        with DestinationLease("Ras8Cmdr.prepare_destination") as lease:
            return Ras8Cmdr._prepare_destination(ras_object, dest_folder, overwrite_dest, lease)

    @staticmethod
    def _prepare_destination(
        ras_object: Ras8Prj,
        dest_folder: Optional[PathLike],
        overwrite_dest: bool,
        lease: DestinationLease,
    ) -> Ras8Prj:
        """``prepare_destination`` under a lease that the caller releases."""
        source = Ras8Cmdr._require(ras_object)
        if dest_folder is None:
            return source
        dest = Path(dest_folder)
        if not dest.is_absolute() and len(dest.parts) == 1:
            dest = source.project_folder.parent / dest
        if dest.resolve() == source.project_folder.resolve():
            return source
        if source.project_folder.resolve() in dest.resolve().parents:
            raise ValueError(f"dest_folder must not be inside the source project: {dest}")
        if dest.resolve() in source.project_folder.resolve().parents:
            raise ValueError(f"dest_folder must not contain the source project: {dest}")
        lease.acquire(dest, clearing=overwrite_dest)
        if dest.exists() and any(dest.iterdir()):
            if not overwrite_dest:
                raise FileExistsError(f"Destination folder is not empty: {dest}. Use overwrite_dest=True to replace it.")
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source.project_folder, dest, dirs_exist_ok=True)
        logger.info("Copied Ras8 project %s to %s", source.project_name, dest.name)
        return init_ras8_project(dest / source.prj_file.name, ras8_exe=source.ras8_exe_path)

    @staticmethod
    def _plan_row(project: Ras8Prj, plan: Union[str, Path]):
        """Find a plan by name or by plan ``.h5`` path (a source-project path maps to the copy)."""
        name = str(plan)
        if name.lower().endswith(".h5"):
            name = Path(name).name[: -len(".h5")]
        rows = project.plan_df[project.plan_df["plan_name"].str.lower() == name.lower()]
        if rows.empty:
            available = ", ".join(project.plan_df["plan_name"])
            raise ValueError(f"Plan {plan!r} not found in {project.project_name}. Available: {available}")
        return rows.iloc[0]

    @staticmethod
    def _check_result(run: Ras8ComputeResult, project: Ras8Prj, timeout: Optional[float] = None) -> None:
        """Read ``result info`` and set ``success`` from ``ComputedSuccessfully``."""
        if run.result_file is None or not run.result_file.is_file():
            run.success = False
            run.result_file = None
            run.error = run.error or "Ras8 wrote no result file."
            return
        try:
            run.result_info = Ras8Cli.result_info(run.result_file, ras_object=project, timeout=timeout)
        except Ras8CliError as error:
            run.commands.append(error.result)
            run.success = False
            run.error = f"result info failed: {error}"
            return
        computed = bool(run.result_info.get("ComputedSuccessfully"))
        if not computed:
            run.error = run.error or "Ras8 reports ComputedSuccessfully = False."
        run.success = run.success and computed

    @staticmethod
    @log_call
    def compute_plan(
        plan: Union[str, Path],
        dest_folder: Optional[PathLike] = None,
        ras_object: Optional[Ras8Prj] = None,
        overwrite_dest: bool = False,
        result_name: Optional[str] = None,
        prepare: bool = True,
        num_cores: Optional[int] = None,
        processor: Optional[str] = None,
        equation: Optional[str] = None,
        time_stepping: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Ras8ComputeResult:
        """Prepare and solve one plan.

        Args:
            plan: Plan name (as in ``plan_df["plan_name"]``) or plan ``.h5`` path.
            dest_folder: Copy the project here and run the copy (see
                :meth:`prepare_destination`). None runs in place, which
                modifies the project's geometry files.
            ras_object: Initialized ``Ras8Prj`` (required).
            overwrite_dest: Replace a non-empty ``dest_folder``.
            result_name: Result file stem under ``Results/``; defaults to the
                plan name. It must be a plain file name: folders, drives and
                characters Windows reserves raise ``ValueError``. An existing
                file of that name is renamed to ``<name>.h5.previous-<N>``
                before the solve and kept (see
                ``Ras8ComputeResult.previous_result_file``); delete those
                files when they are no longer needed. If this run writes no
                file, the earlier result gets its name back.
            prepare: Run ``plan prepare`` before ``plan solve`` so a geometry
                failure is reported by the prepare step. False lets
                ``plan solve`` prepare as needed.
            num_cores: CPU cores for the solve (``-1`` uses all); default is the plan setting.
            processor: ``CPU`` or ``GPU``.
            equation: ``SWE`` or ``DWE``.
            time_stepping: ``Explicit`` or ``Implicit``.
            timeout: Seconds allowed for each command.

        Returns:
            :class:`Ras8ComputeResult`. It is falsy when the run failed,
            including when Ras8 exits 0 without writing a result file.

        Raises:
            RuntimeError: Another RAS Commander run uses ``dest_folder``. Nothing is deleted.
        """
        # Held from before the destination is cleared until its result is checked.
        with DestinationLease("Ras8Cmdr.compute_plan") as lease:
            return Ras8Cmdr._compute_plan(
                lease, plan, dest_folder, ras_object, overwrite_dest, result_name, prepare,
                num_cores, processor, equation, time_stepping, timeout,
            )

    @staticmethod
    def _compute_plan(
        lease: DestinationLease, plan, dest_folder, ras_object, overwrite_dest, result_name, prepare,
        num_cores, processor, equation, time_stepping, timeout,
    ) -> Ras8ComputeResult:
        start = time.perf_counter()
        if result_name is not None:
            _check_result_name(result_name)
        project = Ras8Cmdr._prepare_destination(ras_object, dest_folder, overwrite_dest, lease)
        row = Ras8Cmdr._plan_row(project, plan)
        name = row["plan_name"]
        plan_file = row["plan_file"]
        run = Ras8ComputeResult(
            plan_name=name,
            success=False,
            project_folder=project.project_folder,
            plan_file=plan_file,
            result_file=project.folder("result") / f"{name if result_name is None else result_name}.h5",
            ready_to_run_file=row["ready_to_run_file"],
            ras_object=project,
        )
        if plan_file is None:
            run.error = f"Plan file for {name!r} is missing."
            run.result_file = None
            run.elapsed_seconds = time.perf_counter() - start
            return run
        options = dict(core_count=num_cores, processor=processor, equation=equation, time_stepping=time_stepping)

        ok = True
        if prepare:
            result = _run(run.commands, Ras8Cli.plan_prepare, plan_file, if_exists="force",
                          ras_object=project, timeout=timeout, **options)
            ok = result.ok
        if ok:
            target = run.result_file
            target.parent.mkdir(parents=True, exist_ok=True)
            # Ras8 can exit 0 without writing a result. With the earlier file
            # out of the way, a file at the target can only come from this run.
            try:
                aside = _set_aside(target)
            except OSError as error:
                run.error = f"Could not set aside the existing result {target.name}; is it open elsewhere? {error}"
                run.result_file = None
                run.previous_result_file = target
                project.refresh()
                run.elapsed_seconds = time.perf_counter() - start
                logger.warning("Ras8 plan %s not solved: %s", name, run.error)
                return run
            try:
                result = _run(run.commands, Ras8Cli.plan_solve, plan_file, target, if_exists="force",
                              ras_object=project, timeout=timeout, **options)
            finally:
                if not target.is_file():
                    run.result_file = None
                run.previous_result_file = _restore(aside, target)
                if run.previous_result_file is not None and run.previous_result_file != target:
                    logger.info("Earlier Ras8 result kept as %s", run.previous_result_file.name)
            ok = result.ok
        else:
            run.result_file = None
        run.failed_steps = [step for command in run.commands for step in command.failed_steps]
        run.success = ok
        if ok:
            Ras8Cmdr._check_result(run, project, timeout)
        else:
            failed = run.commands[-1]
            lines = [line.strip() for line in failed.output.splitlines() if line.strip()]
            run.error = "; ".join(failed.failed_steps) or (lines[-1] if lines else
                                                            f"{' '.join(failed.args[1:3])} exited {failed.returncode}")
        project.refresh()
        run.elapsed_seconds = time.perf_counter() - start
        if run.success:
            logger.info("Ras8 plan %s computed in %.1f s", name, run.elapsed_seconds)
        else:
            logger.warning("Ras8 plan %s failed: %s", name, run.error)
        return run

    @staticmethod
    @log_call
    def compute_project(
        dest_folder: Optional[PathLike] = None,
        ras_object: Optional[Ras8Prj] = None,
        overwrite_dest: bool = False,
        max_cores: Optional[int] = None,
        gpu_slots: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> Ras8ProjectComputeResult:
        """Solve every plan with ``ras project solve``, which runs plans concurrently.

        Args:
            dest_folder: Copy the project here and run the copy; None runs in place.
            ras_object: Initialized ``Ras8Prj`` (required).
            overwrite_dest: Replace a non-empty ``dest_folder``.
            max_cores: Total CPU core budget across concurrent plans (0 = all).
            gpu_slots: Concurrent GPU plans.
            timeout: Seconds allowed for the whole command.

        Returns:
            :class:`Ras8ProjectComputeResult` with one entry per plan. Each
            plan's ``result_file`` is the newest result file created or
            rewritten during this run (None when Ras8 wrote none); ``failed_steps`` are reported on the project
            result's command, because Ras8 does not attribute them to plans.

        Raises:
            RuntimeError: Another RAS Commander run uses ``dest_folder``. Nothing is deleted.
        """
        # Held from before the destination is cleared until its results are checked.
        with DestinationLease("Ras8Cmdr.compute_project") as lease:
            return Ras8Cmdr._compute_project(
                lease, dest_folder, ras_object, overwrite_dest, max_cores, gpu_slots, timeout,
            )

    @staticmethod
    def _compute_project(
        lease: DestinationLease, dest_folder, ras_object, overwrite_dest, max_cores, gpu_slots, timeout,
    ) -> Ras8ProjectComputeResult:
        start = time.perf_counter()
        project = Ras8Cmdr._prepare_destination(ras_object, dest_folder, overwrite_dest, lease)
        # A result written since the project was loaded must count as existing.
        project.refresh()
        before = {path: path.stat().st_mtime_ns for paths in project.plan_df["result_files"] for path in paths}
        commands: List[Ras8CliResult] = []
        command = _run(commands, Ras8Cli.project_solve, project.prj_file, if_exists="force",
                       max_cores=max_cores, gpu_slots=gpu_slots, ras_object=project, timeout=timeout)
        project.refresh()
        plans = []
        for _, row in project.plan_df.iterrows():
            fresh = [p for p in row["result_files"] if before.get(p) != p.stat().st_mtime_ns]
            run = Ras8ComputeResult(
                plan_name=row["plan_name"],
                success=True,
                project_folder=project.project_folder,
                plan_file=row["plan_file"],
                result_file=max(fresh, key=lambda p: p.stat().st_mtime) if fresh else None,
                ready_to_run_file=row["ready_to_run_file"],
                ras_object=project,
            )
            Ras8Cmdr._check_result(run, project, timeout)
            plans.append(run)
        result = Ras8ProjectComputeResult(
            success=command.ok and all(plan.success for plan in plans),
            project_folder=project.project_folder,
            plans=plans,
            command=command,
            elapsed_seconds=time.perf_counter() - start,
            ras_object=project,
        )
        if result.success:
            logger.info("Ras8 project %s computed %d plans in %.1f s", project.project_name, len(plans), result.elapsed_seconds)
        else:
            logger.warning("Ras8 project %s: failed plans %s; %s", project.project_name,
                           result.failed_plans, "; ".join(command.failed_steps))
        return result
