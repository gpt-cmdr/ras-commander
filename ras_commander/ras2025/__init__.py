"""Experimental HEC-RAS 2025 support.

HEC-RAS 2025 (currently in beta) does not yet publish an API. This subpackage
gives ras-commander a stable Python layer over the parts HEC-RAS 2025 does
expose: its ``ras.exe``/``migrate.exe`` command-line verbs and its project
folder (``.ras`` XML plus HDF5 component files).

Formats and verbs change between beta builds. Pin a build with
``Ras2025Install.resolve(build=...)`` for repeatable work.

Usage:
    from ras_commander.ras2025 import Ras2025Install, Ras2025Cli, Ras2025Project

    installs = Ras2025Install.find_installations()
    prj = Ras2025Project("C:/models/Tabletop")
    Ras2025Cli.prepare(prj.project_file)
    Ras2025Cli.solve(prj.project_file)
"""

from .Ras2025Cli import Ras2025Cli, Ras2025CliError, Ras2025CliResult
from .Ras2025Install import Ras2025Install, Ras2025NotFoundError
from .Ras2025Project import Ras2025Project

__all__ = [
    "Ras2025Cli",
    "Ras2025CliError",
    "Ras2025CliResult",
    "Ras2025Install",
    "Ras2025NotFoundError",
    "Ras2025Project",
]
