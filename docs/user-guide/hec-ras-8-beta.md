---
title: HEC-RAS 8 beta (Ras8)
description: Load, compute and read HEC-RAS 2025 (next-generation HEC-RAS) beta projects with the experimental ras_commander.ras8 classes.
---

# HEC-RAS 8 beta (Ras8)

`ras_commander.ras8` automates HEC's next-generation HEC-RAS, which HEC distributes as
"HEC-RAS 2025" beta builds. RAS Commander calls it Ras8. HEC has not published an API for it,
so these classes use its `ras.exe` and `migrate.exe` command-line programs and its project
files.

!!! warning "Experimental"
    Every Ras8 class may change without notice or backwards compatibility. Only build
    `0.1.0.5048` (`Ras8Install.SUPPORTED_BUILD`) is supported; other builds log a warning.
    The classes are not exported from the top-level `ras_commander` namespace. For HEC-RAS
    6.x and 7.x, use [`RasCmdr`](plan-execution.md) and the `Hdf*` classes.

| Class | Purpose | Needs the HEC program |
|---|---|---|
| `Ras8Install` | Find an install and read its version | Version only |
| `Ras8Prj`, `init_ras8_project()` | Read a `.ras` project into `files_df`, `plan_df` and `geom_df` | No |
| `Ras8Cmdr` | Compute one plan or a whole project | Yes |
| `Ras8Results` | Read results from a result `.h5` file | No |
| `Ras8Cli` | Run the individual `ras` and `migrate` commands | Yes |
| `Ras8Examples` | Download and extract HEC's sample projects | Yes |

## Locate the install

`Ras8Install.find_installations()` looks in `RAS_COMMANDER_RAS8_EXE` (a `ras.exe`), then
`RAS_COMMANDER_RAS8_ROOT` (a folder of installs), then `%LOCALAPPDATA%\CLB\hec-ras-8`. You
can also pass `ras8_exe=` to `init_ras8_project()`. A HEC-RAS 6.x or 7.x `Ras.exe` is never
matched.

## Compute a plan

```python
from ras_commander.ras8 import Ras8Cmdr, Ras8Examples, Ras8Results, init_ras8_project

ras8 = init_ras8_project(Ras8Examples.extract_project("Culverts Example - Tulsa"))
print(ras8.plan_df[["plan_name", "geometry_name", "boundary_condition_name"]])

run = Ras8Cmdr.compute_plan("Pl1", dest_folder="Tulsa run", ras_object=ras8)
if not run:
    raise RuntimeError(run.error)
print(run.result_file)
```

There is no global Ras8 project, so pass `ras_object=`. Use `dest_folder=`: Ras8 writes property
tables into the geometry files when it prepares or solves a plan, and a copy leaves the source
project unchanged.

A run succeeds only when every command exits 0, the run wrote a result file, and Ras8 reports
`ComputedSuccessfully` for that file. Other outcomes return a falsy result with `error`,
`failed_steps` and the raw `commands`. If the run wrote no file, `result_file` is `None`.

`compute_plan()` never deletes an earlier result of the same name. It renames the file to
`<name>.h5.previous-<N>` before the solve and reports it as `previous_result_file`. If the run
writes no file, the earlier result gets its name back. The set-aside files are kept until you
delete them. Use `result_name=` to write under another name; it must be a plain file name.

`Ras8Cmdr.compute_project()` solves every plan and reports one result per plan. It passes Ras8's
`force` option, which replaces existing results, so run it with `dest_folder=` when you need
to keep them.

Compute calls have no default time limit; pass `timeout=` in seconds to set one for each command.
`Ras8Install.get_version()` is the exception. It only runs `ras --version`, and stops after
60 seconds by default.

## Read results

```python
Ras8Results.get_result_summary(run)                       # success, times, units, compute log
Ras8Results.get_mesh_max(run, "depth")                    # per cell; also "water_surface"
Ras8Results.get_mesh_max(run, "velocity")                 # per face, magnitude
Ras8Results.get_mesh_timeseries(run, "water_surface", element_ids=[10, 11])
Ras8Results.get_culvert_timeseries(run, "flow")
```

Each method takes a result file path or the object returned by `compute_plan()`. Pass
`flow_area=` to mesh readers when the result has more than one 2D flow area, and
`include_geometry=False` for plain DataFrames without `geopandas`.

`get_cell_statistics()` returns the summary table Ras8 stores. The file does not record which
flow area each column belongs to, so results with several flow areas raise
`Ras8ResultLayoutError`; use `get_mesh_max()` with `flow_area=` for those. The same error reports
any file whose layout the supported build does not write, including the result files shipped
with HEC's samples. Recompute those with `Ras8Cmdr` before you read them.

Column contracts are in `ras_commander.schemas.DATAFRAME_SCHEMAS`, under the names that start with
`ras8_`.

## Known limits

- `Ras8Cli.migrate_project()` converts a HEC-RAS 6.x project, but HEC's converter drops the
  boundary condition, terrain and Manning's n associations. Set them in Ras8 before you compute.
- Progress is not streamed while a plan runs.
- Several HEC sample projects do not solve on the supported build. `Ras8Examples.PROJECT_STATUS`
  records the result for each one.

## API reference

::: ras_commander.ras8.Ras8Prj.init_ras8_project

::: ras_commander.ras8.Ras8Prj.Ras8Prj

::: ras_commander.ras8.Ras8Cmdr.Ras8Cmdr

::: ras_commander.ras8.Ras8Cmdr.Ras8ComputeResult

::: ras_commander.ras8.Ras8Results.Ras8Results

::: ras_commander.ras8.Ras8Install.Ras8Install

::: ras_commander.ras8.Ras8Cli.Ras8Cli

::: ras_commander.ras8.Ras8Examples.Ras8Examples
