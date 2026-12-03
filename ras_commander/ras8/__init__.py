"""Experimental Ras8 support.

Ras8 is HEC's next-generation HEC-RAS, distributed by HEC as "HEC-RAS 2025"
(currently in beta). It does not yet publish an API. This subpackage
gives ras-commander a stable Python layer over the parts Ras8 does
expose: its ``ras.exe``/``migrate.exe`` command-line verbs and its project
folder (``.ras`` XML plus HDF5 component files).

Formats and verbs change between beta builds. Pin a build with
``Ras8Install.resolve(build=...)`` for repeatable work.

Usage:
    from ras_commander.ras8 import Ras8Cli, Ras8Install, init_ras8_project

    installs = Ras8Install.find_installations()
    ras8 = init_ras8_project("C:/models/Tabletop")
    Ras8Cli.prepare(ras8.prj_file, ras_object=ras8)
    Ras8Cli.solve(ras8.prj_file, ras_object=ras8)
"""

from .Ras8Cli import Ras8Cli, Ras8CliError, Ras8CliResult
from .Ras8Install import Ras8Install, Ras8NotFoundError
from .Ras8Prj import Ras8Prj, init_ras8_project

__all__ = [
    "Ras8Cli",
    "Ras8CliError",
    "Ras8CliResult",
    "Ras8Install",
    "Ras8NotFoundError",
    "Ras8Prj",
    "init_ras8_project",
]
