# Ras8 Subpackage Contract

This file is the canonical local instruction file for `ras_commander/ras8/`.
Parent guidance from `ras_commander/AGENTS.md` and the repository root applies.

## Naming

Ras8 is ras-commander's name for HEC's next-generation HEC-RAS, which HEC
distributes as "HEC-RAS 2025" (beta builds 0.1.0.x). Use `Ras8` in code,
modules, environment variables, schemas, and docs, following the existing
`RasPrj`/`RasCmdr` naming. Mention HEC's product name only where a reader
needs it to find HEC material.

## Experimental policy

**Every Ras8 API is experimental.** It is subject to change without notice
and without backwards compatibility, and it always tracks the latest Ras8
beta. Only `Ras8Install.SUPPORTED_BUILD` (currently `0.1.0.5048`, HEC's
2026-08-31 beta) is supported. When HEC ships a new beta:

1. Update `SUPPORTED_BUILD`.
2. Re-read the help tree (`Ras8Cli.help(...)` for every group and command)
   and change wrappers to the new forms. Delete the old forms; do not keep
   compatibility paths for earlier builds.
3. Re-run the live tests (`RAS_COMMANDER_RUN_RAS8_LIVE=1`, marker `real_ras`).

The subpackage is not exported from the top-level `ras_commander` namespace.

## Status (2026-12-03)

- HEC has not published an API. Its product page lists "a documented,
  public API" as a goal; no release note through 0.1.0.5048 announces one.
- The automation surface is the `ras.exe` and `migrate.exe` command-line
  drivers plus the project files. `ras.exe` is organized into command groups
  (`project`, `plan`, `result`, `geometry`, `terrain`, `boundarycondition`,
  `sample`, `raster`, `h5`, `helpers`, `s3`, `benchmark`), and most `info`
  and `list-*` commands emit JSON with `--format Json`.
- There is no COM controller, external plugin loader, scripting host, or
  network server.

## Architecture

- `Ras8Install` - locate portable installs. A folder qualifies only when
  `ras.exe`, `ras.dll`, and `migrate.exe` are side by side, so a HEC-RAS
  6.x/7.x `Ras.exe` is never mistaken for Ras8. Search order:
  `RAS_COMMANDER_RAS8_EXE`, `RAS_COMMANDER_RAS8_ROOT`, then
  `%LOCALAPPDATA%\CLB\hec-ras-8\<build>`. The newest build wins; any build
  other than `SUPPORTED_BUILD` logs a warning.
- `Ras8Examples` - the Ras8 counterpart of `RasExamples`: `get_example_projects()`,
  `list_projects()`, `list_categories()`, `extract_project()`,
  `is_project_extracted()`, `clean_projects_directory()`, plus
  `download_project()`. Samples come from HEC's example server through
  `ras sample pull`, are verified against the manifest SHA-256 and length,
  and are cached once per manifest under `<user data dir>/ras8_examples`.
  Extraction copies the pristine cache. `PROJECT_STATUS` records how each
  sample behaves on `SUPPORTED_BUILD`; re-run the qualification and update it
  with every new beta.
- `Ras8Cli` - the only code path that launches Ras8 executables. Arguments
  go as a list, never through a shell. Info methods return parsed JSON.
- `Ras8Cmdr` - the Ras8 counterpart of `RasCmdr`. `compute_plan()` copies
  the project to `dest_folder` (a name beside the project or a full path),
  runs `plan prepare` then `plan solve` into `Results/<plan or
  result_name>.h5`, and checks `ComputedSuccessfully` with `result info`.
  `compute_project()` wraps `project solve` and reports one result per plan.
  Solver failures return `success=False` with `error`, `failed_steps`, and
  the raw `commands`; argument errors, a missing install, and timeouts raise.
  Ras8 can exit 0 without writing a file, so `compute_plan()` renames an
  existing result to `<name>.h5.previous-<N>` before the solve: a file at the
  target afterwards was written by this run. The earlier result is never
  deleted; it is renamed back when the run writes nothing. `result_name` must
  be a plain file name. Keep both rules when changing the compute path.
- `Ras8Results` - reads result `.h5` files without HEC software:
  `get_result_summary`, `get_output_times`, `get_flow_areas`,
  `get_mesh_cells` / `get_mesh_faces` (optional geometry),
  `get_mesh_timeseries` and `get_mesh_max` for `depth`, `water_surface`,
  and `velocity`, `get_cell_statistics` (Ras8's own summary table; refuses a
  result with several flow areas, because the table does not say which columns
  belong to which area), and
  `get_culvert_barrels` / `get_culvert_timeseries`. Methods accept a path or
  a `Ras8ComputeResult`. The module docstring records the layout read; any
  other layout raises `Ras8ResultLayoutError`. Every read goes through the
  native engine adapter (`fast_hdf.read_dataset`, `read_typed`, `read_attrs`)
  and maxima use the shared bounded reduction (`fast_results`), so
  `RAS_COMMANDER_FAST_HDF` applies as for the `Hdf*` classes with h5py as
  the reference. `tests/test_ras8_results.py` checks every reader is
  identical under h5py, auto, and native. Native-only reads need
  ras-commander-fast-hdf 0.5.2, which added the culvert barrel table,
  `fast_hdf.ras8_face_lines` for face geometry, and
  `temporal_reduce(magnitude=True)` for velocity maxima. The package
  requirement stays at `>=0.5.0`: older engines fall back to h5py and Python
  in `auto`, with the same values.
- `Ras8Prj` / `init_ras8_project()` - the Ras8 counterparts of `RasPrj` /
  `init_ras_project()`. Read the `.ras` XML and inventory `.h5` layers into
  `files_df`, `plan_df`, and `geom_df` without HEC software. Attribute names
  follow `RasPrj` (`project_folder`, `project_name`, `prj_file`,
  `initialized`). There is no global Ras8 project object; pass `ras_object=`
  to `Ras8Cli` methods.

## Observed behavior (0.1.0.5048)

- Exit code 0 on success, -1 (4294967295 on Windows) on failure.
  `project` commands print `FAIL: <step>` lines, which
  `Ras8CliResult.failed_steps` collects. `plan prepare` prints the cause as
  a plain message (for example, a boundary condition that "doesn't cover the
  necessary time-window") and no `FAIL:` line; `Ras8Cmdr` uses the last
  output line as `error`.
- Some HEC samples ship result files (Tabletop has `Results/Pl1.h5`), so a
  result file's presence does not show that a run succeeded.
- `plan prepare` writes `Plans/<plan>/<plan>.r2r.h5`. `plan prepare` and
  `plan solve` write property tables back into the geometry `.h5`.
- `plan solve` on a plan writes `Results/<plan>.h5`, or `<plan> (Result).h5`
  / a numbered copy when that exists (`--if-exists` controls this).
- `result map` infers terrain, cell size, and projection from the parent
  project; `--dry-run` reports them.
- `migrate ... --generate-1d-lines if-needed|yes` saves lines into the
  source 6.x HDF files. `Ras8Cli` refuses this unless
  `allow_source_modification=True`.
- Sample qualification (`project solve` on every HEC sample): Tulsa, Muncie
  2025, and Tuolumne River solve; Escondida and Iao solve one plan each (other
  geometries lack terrain or Manning's n associations); Berryessa goes
  unstable; Tabletop's boundary condition does not cover its plan window.
  Details are in `Ras8Examples.PROJECT_STATUS`.
- `migrate project` on RasExamples "Muncie" (6.x) succeeds in about 2 s and
  `init_ras8_project` loads the result, but the migrated plans have no
  boundary-condition association and the geometries have no terrain or
  Manning's n association, so `plan solve` fails at "Prepare Geometry"
  until those are set. Steady flow files are not migrated.
- Result files are self-contained: `Plan Data`, `Geometry`, and
  `Boundary Conditions` copies sit beside `Results`. Output `Time` is in
  days from `Plan Data` "Compute Start Time" (.NET ticks). Cells store
  `Cell Depth`, not water surface; `Ras8Results` derives water surface as
  depth plus cell minimum elevation. `Summary/Cell Statistics` "Cell Max
  Depth" equalled the maximum over output times on all six samples that
  solve. `result postprocess` only writes transposed copies of depth and
  velocity to `<result>/PostProcess.h5`; the readers do not need it.
- Plans whose time window comes from the boundary conditions keep an
  unrelated `Compute Duration` in `Plan Data`; the run ends at the last
  output time.
- Face velocity on a few perimeter faces with near-zero flow area reaches
  thousands of ft/s (Tulsa: 2 faces, 0.005% of values). This is Ras8
  output; `Ras8Results` returns it unchanged.
- The result files HEC ships with its samples come from other builds
  (0.1.0.995 to 0.1.0.1235, which store `Water Surface` and no
  `Compute Summary`, and 0.1.0.5299 for Tulsa). `Ras8Results` reads only
  the supported layout; recompute with `Ras8Cmdr` to read a sample's results.
- Command-line runs showed no Terms and Conditions prompt. The GUI
  (`ras ui`) is outside this layer.

## Rules

- No default wall-clock limits on compute, map, migration or download calls.
  `Ras8Install.get_version()` keeps 60 s because it only runs `--version`.
- Never launch Ras8 executables outside `Ras8Cli`. Add a wrapper method
  when a new command is needed, using the form shown by `--help` on the
  supported build.
- Run compute and authoring commands on project copies; Ras8 modifies
  geometry files in place.
- Treat Ras8 HDF5 layouts as undocumented. Prefer Ras8's JSON `info`
  output; when reading HDF5 directly, fail clearly on an unexpected layout.
- Do not commit HEC binaries, sample projects, decompiled HEC source, or
  reconstructed code. Archaeology output stays in the ignored `workspace/`
  tree; only prose findings may be committed.

## Command forms (0.1.0.5048)

| Wrapper | Command |
|---|---|
| `info` | `ras info <file> --format Json` |
| `project_info` | `ras project info -p <project> --format Json` |
| `list_plans` | `ras project list-plan <project> --detailed --format Json` |
| `plan_info` | `ras plan info <plan.h5> --format Json` |
| `result_info` | `ras result info <result.h5> --format Json` |
| `plan_prepare` / `plan_solve` | `ras plan prepare\|solve <plan.h5\|r2r.h5> [output] [--if-exists] [--core-count] [--processor CPU\|GPU] [--equation SWE\|DWE] [--time-stepping] [--name]` |
| `project_prepare` | `ras project prepare <project> [output] [--if-exists]` |
| `project_solve` | `ras project solve <project> [output] [--if-exists] [--max-cores] [--gpu-slots]` |
| `result_map` | `ras result map <result.h5> [output] --type <type> (-p <profile> \| --calculation <calc> [--context]) [--terrain] [--cell-size] [--projection] [-f] [--no-infer] [--dry-run]` |
| `result_postprocess` | `ras result postprocess <result.h5> [--force]` |
| `project_create` | `ras project create --output <name.ras> --projection <prj\|EPSG:n\|PROJ:...>` |
| `project_add_new` | `ras project add-new -p <project> -t <type> -n <name>` |
| `project_add` | `ras project add -p <project> -f <layer.h5>` |
| `generate_mesh` | `ras geometry generate-mesh <geometry.h5> [--squeeze]` |
| `sample_list` / `sample_pull` | `ras sample list [-t tag] [--filter] --format Json` / `ras sample pull <title> <dir> [-f]` |
| `migrate_project` | `migrate project -s <prj\|hdf\|dir> -d <dir> [-f] [--classic] [--use-symlinks] [--generate-1d-lines]` |
| `migrate_geometry` | `migrate geometry -s <geom.hdf> -d <dest> [--classic] [--generate-1d-lines]` |
| `export_mesh_v6` | `migrate exportmesh -s <geom.h5> -d <out.hdf> -n <area> [-f] [--use-exact]` |

## Roadmap

1. Execution integration: progress callbacks and run evidence for
   `Ras8Cmdr` (output is currently captured, not streamed).
2. Result readers for remaining outputs: culvert outside depth (its
   column order is unverified), boundary-condition lines, and cell
   polygons.
3. Migration qualification: migrate RasExamples 6.x projects and compare
   results with HEC-RAS 6.x/7.x.
4. Plan, geometry, and boundary-condition authoring (`plan modify`,
   `geometry modify`, terrain commands).
