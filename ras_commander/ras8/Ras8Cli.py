"""Run Ras8 command-line commands through ras-commander.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta (see
``Ras8Install.SUPPORTED_BUILD``). Older builds are not supported.

Ras8 publishes no API. Its automation surface is the ``ras.exe`` and
``migrate.exe`` command-line drivers. This module is the only place
ras-commander launches them; callers use these static methods instead of raw
subprocess calls. Command forms were read from ``--help`` and exercised on
the supported build.

Exit status: Ras8 exits 0 on success and -1 (4294967295 on Windows) on
failure, with ``FAIL: <step>`` lines in its output. ``Ras8CliResult``
exposes those lines as ``failed_steps``.

Side effects to know: ``plan prepare``/``solve`` write property tables back
into the geometry ``.h5``; ``solve`` appends numbered result files unless
``if_exists`` says otherwise. Work on a copy when the source must stay
unchanged.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Sequence, Union

from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .Ras8Install import Ras8Install

logger = get_logger(__name__)

PathLike = Union[str, Path]

IF_EXISTS = ("default", "force", "append", "error")
PROCESSORS = ("CPU", "GPU")
EQUATIONS = ("SWE", "DWE")
TIME_STEPPING = ("Explicit", "Implicit")
LAYER_TYPES = ("terrain", "geometry", "plan", "boundarycondition")
GENERATE_1D_LINES = ("no", "if-needed", "yes")

_NOISE = re.compile(r"^\s*(Progress: \d+%|Environment does not allow .*)$")


class Ras8CliError(RuntimeError):
    """A Ras8 command exited with a nonzero status."""

    def __init__(self, result: "Ras8CliResult"):
        self.result = result
        tail = "\n".join(result.output.strip().splitlines()[-8:])
        steps = "; ".join(result.failed_steps)
        detail = f"{steps}\n{tail}" if steps else tail
        super().__init__(f"{' '.join(result.args[1:3])} exited {result.returncode}: {detail}")


@dataclass
class Ras8CliResult:
    """Outcome of one command-line invocation."""

    args: List[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed_seconds: float
    cwd: Optional[str] = None
    outputs: List[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """Combined stdout and stderr without progress-bar noise."""
        lines = (self.stdout + self.stderr).splitlines()
        return "\n".join(line for line in lines if not _NOISE.match(line))

    @property
    def failed_steps(self) -> List[str]:
        """Steps Ras8 reported as ``FAIL: <step>``."""
        return [line.split("FAIL:", 1)[1].strip() for line in self.output.splitlines() if line.startswith("FAIL:")]

    def json(self) -> Any:
        """Parse stdout from a ``--format Json`` command."""
        return json.loads(self.stdout)


def _flag(args: List[str], name: str, value) -> None:
    """Append ``name value`` when value is set; append a bare flag for True."""
    if value is None or value is False:
        return
    if value is True:
        args.append(name)
    else:
        args.extend([name, str(value)])


def _choice(value: Optional[str], allowed: Sequence[str], name: str) -> Optional[str]:
    if value is None:
        return None
    for option in allowed:
        if value.lower() == option.lower():
            return option
    raise ValueError(f"{name} must be one of {list(allowed)}, got {value!r}")


def _positional(args: List[str], *values) -> None:
    for value in values:
        if value is not None:
            args.append(str(value))


class Ras8Cli:
    """Static wrappers for Ras8 ``ras.exe`` and ``migrate.exe`` commands.

    Every method accepts ``ras_exe`` (explicit ``ras.exe`` or install folder)
    or ``ras_object`` (an initialized ``Ras8Prj``); otherwise the supported
    install is discovered. Methods raise :class:`Ras8CliError` on failure.
    """

    # ------------------------------------------------------------------ core

    @staticmethod
    @log_call
    def run(
        args: Sequence[Any],
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        tool: str = "ras",
        cwd: Optional[PathLike] = None,
        timeout: Optional[float] = None,
        check: bool = True,
    ) -> Ras8CliResult:
        """Run ``ras.exe`` (``tool="ras"``) or ``migrate.exe`` (``tool="migrate"``).

        Arguments are passed as a list, never through a shell. The executable
        comes from ``ras_exe``, else ``ras_object.ras8_exe_path``, else
        ``Ras8Install.resolve()``.

        Raises:
            Ras8CliError: The command failed and ``check`` is True.
            subprocess.TimeoutExpired: ``timeout`` elapsed.
        """
        if tool not in ("ras", "migrate"):
            raise ValueError("tool must be 'ras' or 'migrate'")
        if ras_exe is None and ras_object is not None:
            ras_object.check_initialized()
            ras_exe = ras_object.ras8_exe_path
        exe = Ras8Install.resolve(ras_exe)
        if tool == "migrate":
            exe = exe.parent / "migrate.exe"
        command = [str(exe), *[str(a) for a in args]]
        logger.info("Ras8 %s %s", tool, " ".join(command[1:3]))
        logger.debug("Ras8 command: %s", command)
        start = time.perf_counter()
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        result = Ras8CliResult(
            args=command,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            elapsed_seconds=time.perf_counter() - start,
            cwd=str(cwd) if cwd else None,
        )
        if check and not result.ok:
            raise Ras8CliError(result)
        return result

    @staticmethod
    @log_call
    def help(*command: str, ras_exe: Optional[PathLike] = None, ras_object=None, tool: str = "ras") -> str:
        """Return help text, e.g. ``help("plan", "solve")`` for ``ras plan solve --help``."""
        result = Ras8Cli.run([*command, "--help"], ras_exe=ras_exe, ras_object=ras_object, tool=tool, check=False)
        return result.output.strip()

    @staticmethod
    def _json(args: List[Any], ras_exe, ras_object, timeout) -> Any:
        return Ras8Cli.run([*args, "--format", "Json"], ras_exe=ras_exe, ras_object=ras_object, timeout=timeout).json()

    # ------------------------------------------------------------------ info

    @staticmethod
    @log_call
    def info(source: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> dict:
        """Return ``ras info`` for any Ras8 file (type auto-detected) as a dict."""
        return Ras8Cli._json(["info", source], ras_exe, ras_object, timeout)

    @staticmethod
    @log_call
    def project_info(project: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> dict:
        """Return ``ras project info`` (name, units, projection, layer lists) as a dict."""
        return Ras8Cli._json(["project", "info", "-p", project], ras_exe, ras_object, timeout)

    @staticmethod
    @log_call
    def list_plans(project: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> list:
        """Return ``ras project list-plan --detailed`` (associations, solver, time window) as a list of dicts."""
        return Ras8Cli._json(["project", "list-plan", project, "--detailed"], ras_exe, ras_object, timeout)

    @staticmethod
    @log_call
    def plan_info(plan: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> dict:
        """Return ``ras plan info`` for a plan ``.h5`` as a dict."""
        return Ras8Cli._json(["plan", "info", plan], ras_exe, ras_object, timeout)

    @staticmethod
    @log_call
    def result_info(result: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> dict:
        """Return ``ras result info`` (success flag, failure reason, timing, plan, geometry) as a dict."""
        return Ras8Cli._json(["result", "info", result], ras_exe, ras_object, timeout)

    # --------------------------------------------------------------- compute

    @staticmethod
    @log_call
    def plan_prepare(
        plan: PathLike,
        output: Optional[PathLike] = None,
        if_exists: Optional[str] = None,
        core_count: Optional[int] = None,
        processor: Optional[str] = None,
        equation: Optional[str] = None,
        time_stepping: Optional[str] = None,
        name: Optional[str] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Build a ready-to-run file for one plan (``ras plan prepare``).

        Args:
            plan: Plan ``.h5`` inside a project.
            output: Destination ``.r2r.h5``; default ``Plans/<plan>/<plan>.r2r.h5``.
            if_exists: ``default``, ``force``, ``append``, or ``error``.
            core_count: Override plan cores; ``-1`` uses all.
            processor: ``CPU`` or ``GPU`` (GPU implies SWE + Explicit).
            equation: ``SWE`` or ``DWE`` (DWE is implicit, CPU only).
            time_stepping: ``Explicit`` or ``Implicit`` (CPU SWE only).
            name: Plan name embedded in the output.
        """
        args: List[Any] = ["plan", "prepare"]
        _positional(args, plan, output)
        Ras8Cli._compute_options(args, if_exists, core_count, processor, equation, time_stepping, name)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)
        if output is not None:
            completed.outputs.append(Path(output))
        return completed

    @staticmethod
    @log_call
    def plan_solve(
        plan: PathLike,
        output: Optional[PathLike] = None,
        if_exists: Optional[str] = None,
        core_count: Optional[int] = None,
        processor: Optional[str] = None,
        equation: Optional[str] = None,
        time_stepping: Optional[str] = None,
        name: Optional[str] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Solve one plan ``.h5`` or ready-to-run ``.r2r.h5`` (``ras plan solve``).

        A plan source re-runs any stale preparation and writes
        ``Results/<plan>.h5`` (numbered or ``(Result)`` when it exists). A
        ready-to-run source needs no project and writes ``<base>.res.h5``
        beside it. Options are as for :meth:`plan_prepare`.
        """
        args: List[Any] = ["plan", "solve"]
        _positional(args, plan, output)
        Ras8Cli._compute_options(args, if_exists, core_count, processor, equation, time_stepping, name)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)
        if output is not None:
            completed.outputs.append(Path(output))
        return completed

    @staticmethod
    @log_call
    def project_prepare(
        project: PathLike,
        output: Optional[PathLike] = None,
        if_exists: Optional[str] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Prepare every plan in a project (``ras project prepare``)."""
        args: List[Any] = ["project", "prepare"]
        _positional(args, project, output)
        _flag(args, "--if-exists", _choice(if_exists, IF_EXISTS, "if_exists"))
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    @log_call
    def project_solve(
        project: PathLike,
        output: Optional[PathLike] = None,
        if_exists: Optional[str] = None,
        max_cores: Optional[int] = None,
        gpu_slots: Optional[int] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Solve every plan in a project (``ras project solve``).

        Args:
            max_cores: Total CPU core budget across concurrent plans (0 = all).
            gpu_slots: Concurrent GPU plans (default 1).
        """
        args: List[Any] = ["project", "solve"]
        _positional(args, project, output)
        _flag(args, "--if-exists", _choice(if_exists, IF_EXISTS, "if_exists"))
        _flag(args, "--max-cores", max_cores)
        _flag(args, "--gpu-slots", gpu_slots)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    def _compute_options(args, if_exists, core_count, processor, equation, time_stepping, name) -> None:
        _flag(args, "--if-exists", _choice(if_exists, IF_EXISTS, "if_exists"))
        _flag(args, "--core-count", core_count)
        _flag(args, "--processor", _choice(processor, PROCESSORS, "processor"))
        _flag(args, "--equation", _choice(equation, EQUATIONS, "equation"))
        _flag(args, "--time-stepping", _choice(time_stepping, TIME_STEPPING, "time_stepping"))
        _flag(args, "--name", name)

    # --------------------------------------------------------------- results

    @staticmethod
    @log_call
    def result_map(
        result: PathLike,
        map_type: str,
        output: Optional[PathLike] = None,
        profile: Optional[Union[str, int]] = None,
        calculation: Optional[str] = None,
        context: Optional[Union[str, float]] = None,
        terrain: Optional[PathLike] = None,
        cell_size: Optional[float] = None,
        projection: Optional[str] = None,
        force: bool = False,
        no_infer: bool = False,
        dry_run: bool = False,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Write a map raster from a result (``ras result map``).

        Args:
            map_type: ``depth``, ``velocity``, ``watersurface``, ...
            output: Destination ``.tif``; default is under the result's export folder.
            profile: Index, timestamp name, ``max``/``min``, ``last``, or ``^N``.
                Required for single-profile types unless ``calculation`` is set.
            calculation: ``max``, ``duration-over``, or ``arrival-time``;
                ``context`` gives the threshold.
            terrain: Terrain override; by default inferred from the parent project.
            cell_size: Cell size override; by default inferred from the terrain.
            projection: Projection override; by default inferred from the parent project.
            no_infer: Do not open the parent project (requires ``terrain`` and ``output``).
            dry_run: Report resolved inputs without writing.
        """
        if profile is not None and calculation is not None:
            raise ValueError("Pass profile or calculation, not both.")
        args: List[Any] = ["result", "map"]
        _positional(args, result, output)
        _flag(args, "--type", map_type)
        _flag(args, "-p", profile)
        _flag(args, "--calculation", calculation)
        _flag(args, "--context", context)
        _flag(args, "--terrain", terrain)
        _flag(args, "--cell-size", cell_size)
        _flag(args, "--projection", projection)
        _flag(args, "-f", force)
        _flag(args, "--no-infer", no_infer)
        _flag(args, "--dry-run", dry_run)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)
        if output is not None and not dry_run:
            completed.outputs.append(Path(output))
        return completed

    @staticmethod
    @log_call
    def result_postprocess(
        result: PathLike, force: bool = False, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None
    ) -> Ras8CliResult:
        """Write transposed time-series datasets to ``<result>/PostProcess.h5`` (``ras result postprocess``)."""
        args: List[Any] = ["result", "postprocess", result]
        _flag(args, "--force", force)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    # -------------------------------------------------------------- authoring

    @staticmethod
    @log_call
    def project_create(
        output: PathLike, projection: str, ras_exe: Optional[PathLike] = None, timeout: Optional[float] = None
    ) -> Ras8CliResult:
        """Create an empty project (``ras project create``).

        Args:
            output: Destination ``<name>.ras``; its folder must exist.
            projection: ESRI ``.prj`` path, ``EPSG:<code>``, or ``PROJ:<string>``.
        """
        completed = Ras8Cli.run(
            ["project", "create", "--output", output, "--projection", projection], ras_exe=ras_exe, timeout=timeout
        )
        completed.outputs.append(Path(output))
        return completed

    @staticmethod
    @log_call
    def project_add_new(
        project: PathLike, layer_type: str, name: str, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None
    ) -> Ras8CliResult:
        """Create a new empty layer in a project (``ras project add-new``).

        ``layer_type`` is ``terrain``, ``geometry``, ``plan``, or
        ``boundarycondition`` (alias ``bc``). Results cannot be created.
        """
        alias = "boundarycondition" if layer_type.lower() == "bc" else layer_type
        layer = _choice(alias, LAYER_TYPES, "layer_type")
        return Ras8Cli.run(
            ["project", "add-new", "-p", project, "-t", layer, "-n", name],
            ras_exe=ras_exe, ras_object=ras_object, timeout=timeout,
        )

    @staticmethod
    @log_call
    def project_add(project: PathLike, layer_file: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> Ras8CliResult:
        """Copy an existing layer ``.h5`` into a project (``ras project add``); the type is detected."""
        return Ras8Cli.run(["project", "add", "-p", project, "-f", layer_file], ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    @log_call
    def generate_mesh(
        geometry: PathLike, squeeze: bool = False, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None
    ) -> Ras8CliResult:
        """Generate the computational mesh in place (``ras geometry generate-mesh``)."""
        args: List[Any] = ["geometry", "generate-mesh", geometry]
        _flag(args, "--squeeze", squeeze)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    # ---------------------------------------------------------------- samples

    @staticmethod
    @log_call
    def sample_list(tag: Optional[str] = None, text_filter: Optional[str] = None, ras_exe: Optional[PathLike] = None, timeout: Optional[float] = None) -> list:
        """List HEC's published Ras8 sample projects (``ras sample list``)."""
        args: List[Any] = ["sample", "list"]
        _flag(args, "-t", tag)
        _flag(args, "--filter", text_filter)
        return Ras8Cli._json(args, ras_exe, None, timeout)

    @staticmethod
    @log_call
    def sample_pull(
        title: str, directory: PathLike, force: bool = False, ras_exe: Optional[PathLike] = None, timeout: Optional[float] = None
    ) -> Ras8CliResult:
        """Download a sample project into an empty ``directory`` (``ras sample pull``).

        ``force`` wipes ``directory`` first.
        """
        args: List[Any] = ["sample", "pull", title, directory]
        _flag(args, "-f", force)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, timeout=timeout)
        completed.outputs.append(Path(directory))
        return completed

    # -------------------------------------------------------------- migration

    @staticmethod
    def _check_1d_lines(generate_1d_lines: str, allow_source_modification: bool) -> str:
        value = _choice(generate_1d_lines, GENERATE_1D_LINES, "generate_1d_lines")
        if value != "no" and not allow_source_modification:
            raise ValueError(
                "generate_1d_lines other than 'no' saves lines back into the source "
                "HEC-RAS 6.x HDF files. Migrate a copy, or pass allow_source_modification=True."
            )
        return value

    @staticmethod
    @log_call
    def migrate_project(
        source: PathLike,
        destination: PathLike,
        force: bool = False,
        classic: bool = False,
        use_symlinks: bool = False,
        generate_1d_lines: str = "no",
        allow_source_modification: bool = False,
        ras_exe: Optional[PathLike] = None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Convert a HEC-RAS 6.x project or result to Ras8 (``migrate project``).

        Args:
            source: 6.x ``.prj``, result ``.hdf``, or project folder.
            destination: Empty or missing folder (project) or file/folder (result).
            force: Delete ``destination`` first.
            classic: Import as a "Classic" (6.x/7.x) geometry, keeping more 1D
                data but unusable in some Ras8 workflows.
            generate_1d_lines: ``no``, ``if-needed``, or ``yes``. Anything but
                ``no`` writes into the source 6.x HDF files, so it requires
                ``allow_source_modification=True``.
        """
        lines = Ras8Cli._check_1d_lines(generate_1d_lines, allow_source_modification)
        args: List[Any] = ["project", "-s", source, "-d", destination]
        _flag(args, "-f", force)
        _flag(args, "--classic", classic)
        _flag(args, "--use-symlinks", use_symlinks)
        if lines != "no":
            _flag(args, "--generate-1d-lines", lines)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, tool="migrate", timeout=timeout)
        completed.outputs.append(Path(destination))
        return completed

    @staticmethod
    @log_call
    def migrate_geometry(
        source: PathLike,
        destination: PathLike,
        classic: bool = False,
        generate_1d_lines: str = "no",
        allow_source_modification: bool = False,
        ras_exe: Optional[PathLike] = None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Convert a HEC-RAS 6.x geometry ``.hdf`` to Ras8 (``migrate geometry``).

        ``generate_1d_lines`` follows the same source-modification rule as
        :meth:`migrate_project`.
        """
        lines = Ras8Cli._check_1d_lines(generate_1d_lines, allow_source_modification)
        args: List[Any] = ["geometry", "-s", source, "-d", destination]
        _flag(args, "--classic", classic)
        if lines != "no":
            _flag(args, "--generate-1d-lines", lines)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, tool="migrate", timeout=timeout)
        completed.outputs.append(Path(destination))
        return completed

    @staticmethod
    @log_call
    def export_mesh_v6(
        geometry: PathLike,
        destination: PathLike,
        mesh_name: str,
        force: bool = False,
        use_exact: bool = False,
        ras_exe: Optional[PathLike] = None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Export a Ras8 mesh to a HEC-RAS 6.x geometry ``.hdf`` (``migrate exportmesh``).

        ``use_exact`` keeps the stored mesh instead of regenerating it from the
        conceptual mesh; the GUI's version 6 export uses it.
        """
        args: List[Any] = ["exportmesh", "-s", geometry, "-d", destination, "-n", mesh_name]
        _flag(args, "-f", force)
        _flag(args, "--use-exact", use_exact)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, tool="migrate", timeout=timeout)
        completed.outputs.append(Path(destination))
        return completed
