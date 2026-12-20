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
    from ras_commander.ras8 import Ras8Cli, Ras8Cmdr, Ras8Examples, Ras8Results, init_ras8_project

    folder = Ras8Examples.extract_project("Culverts Example - Tulsa")
    ras8 = init_ras8_project(folder)
    plan = ras8.plan_df.loc[0, "plan_name"]
    run = Ras8Cmdr.compute_plan(plan, dest_folder="Tulsa run", ras_object=ras8)
    assert run.success, run.error
    Ras8Results.get_mesh_max(run, "depth").nlargest(5, "max_value")
    Ras8Cli.result_map(run.result_file, "depth", "depth_max.tif", profile="max", ras_object=run.ras_object)
"""

from .Ras8Cli import Ras8Cli, Ras8CliError, Ras8CliResult
from .Ras8Cmdr import Ras8Cmdr, Ras8ComputeResult, Ras8ProjectComputeResult
from .Ras8Examples import Ras8Examples
from .Ras8Install import SUPPORTED_BUILD, Ras8Install, Ras8NotFoundError
from .Ras8Prj import Ras8Prj, init_ras8_project
from .Ras8Results import Ras8ResultLayoutError, Ras8Results

__all__ = [
    "Ras8Cli",
    "Ras8CliError",
    "Ras8CliResult",
    "Ras8Cmdr",
    "Ras8ComputeResult",
    "Ras8ProjectComputeResult",
    "Ras8Examples",
    "Ras8Install",
    "Ras8NotFoundError",
    "SUPPORTED_BUILD",
    "Ras8Prj",
    "Ras8ResultLayoutError",
    "Ras8Results",
    "init_ras8_project",
]
