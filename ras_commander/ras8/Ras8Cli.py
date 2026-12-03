"""Run Ras8 command-line verbs through ras-commander.

Ras8 has no public API yet. Its supported automation surface is the
``ras.exe`` and ``migrate.exe`` command-line drivers. This module is the only
place ras-commander should launch them; callers use these static methods
instead of raw subprocess calls.

Verb forms are build-specific. Each method documents the build its command
form was read from. Option names marked *Alpha* were read from the
0.1.0.2089 Alpha argument classes; forms marked *Beta* were observed running
0.1.0.5048-dev. Use :meth:`Ras8Cli.help` to confirm a verb on the build
you run, and add a qualification note when a form changes.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Union

from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .Ras8Install import Ras8Install

logger = get_logger(__name__)

PathLike = Union[str, Path]


class Ras8CliError(RuntimeError):
    """A Ras8 command exited with a nonzero status."""

    def __init__(self, result: "Ras8CliResult"):
        self.result = result
        tail = (result.stderr or result.stdout or "").strip()[-2000:]
        super().__init__(f"{' '.join(result.args)} exited {result.returncode}: {tail}")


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


def _flag(args: List[str], name: str, value) -> None:
    """Append ``name value`` when value is set; append a bare flag for True."""
    if value is None or value is False:
        return
    if value is True:
        args.append(name)
    else:
        args.extend([name, str(value)])


class Ras8Cli:
    """Static wrappers for Ras8 ``ras.exe`` and ``migrate.exe`` verbs."""

    @staticmethod
    @log_call
    def run(
        args: Sequence[str],
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        tool: str = "ras",
        cwd: Optional[PathLike] = None,
        timeout: Optional[float] = None,
        check: bool = True,
    ) -> Ras8CliResult:
        """Run a verb on ``ras.exe`` (``tool="ras"``) or ``migrate.exe`` (``tool="migrate"``).

        Arguments are passed as a list, never through a shell. The executable
        comes from ``ras_exe``, else ``ras_object.ras8_exe_path`` (a
        ``Ras8Prj``), else ``Ras8Install.resolve()``.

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
        logger.info("Ras8 %s %s", tool, " ".join(command[1:2]))
        logger.debug("Ras8 command: %s", command)
        start = time.perf_counter()
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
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
    def help(verb: Optional[str] = None, ras_exe: Optional[PathLike] = None, ras_object=None, tool: str = "ras") -> str:
        """Return the tool's help text, or one verb's help, for the selected build."""
        args = [verb, "--help"] if verb else ["--help"]
        result = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, tool=tool, check=False)
        return (result.stdout + result.stderr).strip()

    @staticmethod
    @log_call
    def info(source: PathLike, ras_exe: Optional[PathLike] = None, ras_object=None, timeout: Optional[float] = None) -> str:
        """Return ``ras info -s <source>`` output for a Ras8 file. *Alpha*."""
        return Ras8Cli.run(["info", "-s", source], ras_exe=ras_exe, ras_object=ras_object, timeout=timeout).stdout

    @staticmethod
    @log_call
    def prepare(
        source: PathLike,
        out: Optional[PathLike] = None,
        force: bool = False,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Build ready-to-run (``*.r2r.h5``) files. *Alpha*.

        Args:
            source: Project file (``*.ras``), its folder (all plans), or a plan
                file (``Plans/<name>.h5``).
            out: Destination folder (project source) or file (plan source).
                Defaults to ``Plans/<plan>/<plan>.r2r.h5`` inside the project.
            force: Overwrite existing output.
        """
        args = ["prepare", "-s", str(source)]
        _flag(args, "-o", out)
        _flag(args, "-f", force)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    @log_call
    def solve(
        source: PathLike,
        out: Optional[PathLike] = None,
        force: bool = False,
        core_count: Optional[int] = None,
        solver: Optional[str] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Run the solver. *Alpha*.

        Args:
            source: Project file or folder (every plan), plan file, or a
                ready-to-run ``*.r2r.h5``.
            out: Destination folder (project) or result ``.h5`` file.
            force: Overwrite existing output.
            core_count: Override the plan's core count; ``-1`` uses all cores.
            solver: ``"CPU"`` or ``"GPU"`` to override the plan's solver.
        """
        if solver is not None and solver.upper() not in ("CPU", "GPU"):
            raise ValueError("solver must be 'CPU' or 'GPU'")
        args = ["solve", "-s", str(source)]
        _flag(args, "-o", out)
        _flag(args, "-f", force)
        _flag(args, "--core-count", core_count)
        _flag(args, "--solver", solver.upper() if solver else None)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    @log_call
    def map(
        result: PathLike,
        map_type: str,
        terrain: PathLike,
        cell_size: float,
        out: PathLike,
        profile: Optional[Union[str, int]] = None,
        calculation: Optional[str] = None,
        context: Optional[Union[str, float]] = None,
        projection: Optional[str] = None,
        overwrite: bool = False,
        image_color_ramp: Optional[str] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Write a result map raster. *Alpha*.

        Give exactly one of ``profile`` (index, timestamp name, ``"Max"``, or
        ``"^N"``) or ``calculation`` (``"max"``, ``"duration-over"``,
        ``"arrival-time"``; ``context`` supplies the threshold).
        """
        if (profile is None) == (calculation is None):
            raise ValueError("Pass exactly one of profile or calculation.")
        args = ["map", "-r", str(result), "-m", map_type, "-t", str(terrain), "-c", str(cell_size), "-o", str(out)]
        _flag(args, "-p", profile)
        _flag(args, "-l", calculation)
        _flag(args, "-x", context)
        _flag(args, "-j", projection)
        _flag(args, "--overwrite", overwrite)
        _flag(args, "-i", image_color_ramp)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)
        completed.outputs.append(Path(out))
        return completed

    @staticmethod
    @log_call
    def generate_mesh(
        geometry: PathLike,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        legacy_verb: bool = False,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Generate the computational mesh for a geometry ``.h5``.

        Uses ``ras geometry generate-mesh <file>`` (*Beta*, 0.1.0.5048). Set
        ``legacy_verb=True`` for ``ras mesh -s <file>`` (*Alpha*).
        """
        args = ["mesh", "-s", str(geometry)] if legacy_verb else ["geometry", "generate-mesh", str(geometry)]
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, timeout=timeout)

    @staticmethod
    @log_call
    def create_project(
        folder: PathLike,
        projection: Optional[PathLike] = None,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Create a project with ``ras project create``. *Beta*.

        Ras8 allows one project per folder; run in an empty folder.
        """
        args = ["project", "create"]
        _flag(args, "--projection", projection)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, cwd=folder, timeout=timeout)

    @staticmethod
    @log_call
    def migrate_project(
        source: PathLike,
        destination: PathLike,
        force: bool = False,
        use_symlinks: bool = False,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Convert a HEC-RAS 6.x project (``.prj`` or folder) to Ras8. *Alpha*.

        HEC describes this import as best effort; review the result.
        ``force`` deletes ``destination`` first.
        """
        args = ["project", "-s", str(source), "-d", str(destination)]
        _flag(args, "-f", force)
        _flag(args, "--use-symlinks", use_symlinks)
        return Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, tool="migrate", timeout=timeout)

    @staticmethod
    @log_call
    def export_mesh_v6(
        geometry: PathLike,
        destination: PathLike,
        mesh_name: str,
        force: bool = False,
        use_exact: bool = False,
        ras_exe: Optional[PathLike] = None,
        ras_object=None,
        timeout: Optional[float] = None,
    ) -> Ras8CliResult:
        """Export a Ras8 mesh to a HEC-RAS 6.x geometry ``.hdf``. *Alpha*, *Beta*.

        ``use_exact`` keeps the stored mesh instead of regenerating it from
        the conceptual mesh; this is what the GUI's version 6 export runs.
        """
        args = ["exportmesh", "-s", str(geometry), "-d", str(destination), "-n", mesh_name]
        _flag(args, "-f", force)
        _flag(args, "--use-exact", use_exact)
        completed = Ras8Cli.run(args, ras_exe=ras_exe, ras_object=ras_object, tool="migrate", timeout=timeout)
        completed.outputs.append(Path(destination))
        return completed
