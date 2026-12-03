# Ras8 Subpackage Contract

This file is the canonical local instruction file for `ras_commander/ras8/`.
Parent guidance from `ras_commander/AGENTS.md` and the repository root applies.

## Naming

Ras8 is ras-commander's name for HEC's next-generation HEC-RAS, which HEC
distributes as "HEC-RAS 2025" (beta builds 0.1.0.x). Use `Ras8` in code,
modules, environment variables, schemas, and docs, following the existing
`RasPrj`/`RasCmdr` naming. Mention HEC's product name only where a reader
needs it to find HEC material.

## Status

Experimental. Ras8 is in beta, and HEC has not published an API.
This subpackage is ras-commander's API for Ras8, in the same role
`RasCmdr`, `RasPrj`, and `Hdf*` serve for HEC-RAS 4.x-7.x. It is not exported
from the top-level `ras_commander` namespace until the surface stabilizes.

As of 2026-12-03:

- HEC's product page lists "a documented, public API" as a goal; it is not on
  the published roadmap. A Fall 2024 HEC News article promised a selected,
  documented C# API and command-line compute and mapping.
- No release note through Beta 0.1.0.5048 (2026-08-31) announces an API,
  Python interface, plugins, or scripting.
- The shipped automation surface is the `ras.exe` and `migrate.exe`
  command-line drivers (CommandLineParser verbs) and the project files.
- There is no COM controller, external plugin loader, scripting host, or
  network server. Named pipes connect only HEC's own processes.

## Architecture

- `Ras8Install` - locate portable installs. A folder qualifies only when
  `ras.exe`, `ras.dll`, and `migrate.exe` are side by side, so a HEC-RAS
  6.x/7.x `Ras.exe` is never mistaken for Ras8. Search order:
  `RAS_COMMANDER_RAS8_EXE`, `RAS_COMMANDER_RAS8_ROOT`, then
  `%LOCALAPPDATA%\CLB\hec-ras-8\<build>`, then the older
  `%LOCALAPPDATA%\CLB\hec-ras-2025\<build>` folder.
- `Ras8Cli` - the only code path that launches Ras8 executables.
  Arguments go as a list, never through a shell.
- `Ras8Prj` / `init_ras8_project()` - the Ras8 counterparts of `RasPrj` /
  `init_ras_project()`. Read the `.ras` XML and inventory component folders
  into `files_df`, `plan_df`, and `geom_df` without HEC software. Attribute
  names follow `RasPrj` (`project_folder`, `project_name`, `prj_file`,
  `initialized`). There is no global Ras8 project object; pass
  `ras_object=` to `Ras8Cli` methods.

## Rules

- Never launch Ras8 executables outside `Ras8Cli`. Add a wrapper
  method when a new verb is needed.
- Tag every wrapper with the build its command form came from (*Alpha*
  0.1.0.2089 argument classes, or *Beta* 0.1.0.5048 observed runs). When a
  form changes between builds, keep both forms selectable and record which
  build each was verified on.
- Treat Ras8 HDF5 layouts as undocumented and build-specific. Gate
  readers on observed layout and fail clearly on an unknown one.
- Do not commit HEC binaries, decompiled HEC source, or reconstructed code.
  Archaeology output stays in the ignored `workspace/` tree; only prose
  findings may be committed.
- The GUI (`ras ui`) and any Terms and Conditions interaction are outside
  this layer. Command-line runs through 0.1.0.5048 showed no TCU prompt.

## Known CLI forms

| Purpose | Form | Source |
|---|---|---|
| Version | `ras --version` -> `ras 0.1.0.5048-dev` | Beta |
| Create project | `ras project create --projection <prj>` (in an empty folder) | Beta |
| Add component | `ras project add-new -t geometry` | Beta |
| Mesh | `ras geometry generate-mesh <geom.h5>` | Beta |
| Mesh (old) | `ras mesh -s <geom.h5> [--squeeze]` | Alpha |
| Prepare | `ras prepare -s <src> [-o out] [-f]` -> `Plans/<p>/<p>.r2r.h5` | Alpha |
| Solve | `ras solve -s <src> [-o out] [-f] [--core-count N] [--solver CPU\|GPU]` | Alpha |
| Map | `ras map -r <result.h5> -m <type> -t <terrain> -c <cell> -o <tif> (-p <profile> \| -l <calc> [-x ctx]) [-j prj] [--overwrite] [-i ramp]` | Alpha |
| Info | `ras info -s <file>` | Alpha |
| Migrate 6.x project | `migrate project -s <prj> -d <dir> [-f] [--use-symlinks]` | Alpha |
| Export mesh to 6.x | `migrate exportmesh -s <geom.h5> -d <out.hdf> -n <area> [-f] [--use-exact]` | Alpha, Beta |

## Roadmap

1. Re-qualify every Alpha form above on the current beta with `Ras8Cli.help`.
2. Plan, geometry, and boundary-condition HDF5 readers (`/Plan Data` group,
   `/Geometry/Mesh Topology`), gated by build.
3. Result readers for WSE, depth, and velocity, mirroring `HdfResultsMesh`.
4. Execution integration: callbacks, evidence, and a `compute_plan`-style
   wrapper over `prepare` + `solve`.
5. Project authoring beyond `project create`.
