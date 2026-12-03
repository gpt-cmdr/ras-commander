"""Experimental Ras8 support.

Ras8 is HEC's next-generation HEC-RAS, distributed by HEC as "HEC-RAS 2025"
(currently in beta). It does not yet publish an API. This subpackage
gives ras-commander a Python layer over the parts Ras8 does
expose: its ``ras.exe``/``migrate.exe`` command-line verbs and its project
folder (``.ras`` XML plus HDF5 component files).

EXPERIMENTAL: every Ras8 API is subject to change without notice or
backwards compatibility and always tracks the latest Ras8 beta. Only
``Ras8Install.SUPPORTED_BUILD`` is supported.

Usage:
    from ras_commander.ras8 import Ras8Cli, Ras8Install, init_ras8_project

    installs = Ras8Install.find_installations()
    ras8 = init_ras8_project("C:/models/Tulsa")          # work on a copy
    plan_file = ras8.plan_df.loc[0, "plan_file"]
    result = ras8.project_folder / "Results" / "Run 1.h5"
    Ras8Cli.plan_solve(plan_file, result, if_exists="force", ras_object=ras8)
    assert Ras8Cli.result_info(result, ras_object=ras8)["ComputedSuccessfully"]
    Ras8Cli.result_map(result, "depth", "depth_max.tif", profile="max", ras_object=ras8)
"""

from .Ras8Cli import Ras8Cli, Ras8CliError, Ras8CliResult
from .Ras8Install import SUPPORTED_BUILD, Ras8Install, Ras8NotFoundError
from .Ras8Prj import Ras8Prj, init_ras8_project

__all__ = [
    "Ras8Cli",
    "Ras8CliError",
    "Ras8CliResult",
    "Ras8Install",
    "Ras8NotFoundError",
    "SUPPORTED_BUILD",
    "Ras8Prj",
    "init_ras8_project",
]
