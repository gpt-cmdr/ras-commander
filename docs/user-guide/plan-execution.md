# Plan Execution

RAS Commander provides three modes for executing HEC-RAS plans, each optimized for different workflows.

## Execution Capabilities and Return Values

| Entry point | Run arrangement | `stream_callback` | `max_runtime` | `verify` | Return |
|---|---|---|---|---|---|
| `compute_plan()` | One plan; call in a loop for serial monitoring | Supported | Supported, seconds | Supported | `ComputeResult` |
| `compute_test_mode()` | Serial plans in a copied project | Not accepted | Not accepted | Supported | `ComputeParallelResult` |
| `compute_parallel()` | Independent worker folders | Not accepted | Not accepted | Supported | `ComputeParallelResult` |

`ComputeResult` supports existing boolean checks: `bool(result)` is
`result.success`. Its `completion_verified` is `None` when verification was not
requested, or a boolean when checked; `results_df_row` can be `None`.
`execution_details` records available execution and artifact evidence.

`ComputeParallelResult` preserves mapping access (`results[plan]`, `.items()`,
`.values()`). `bool(results)` only means the mapping has entries; use
`bool(results) and all(results.values())` to require a nonempty set of successful
plans. Its `results_df` can be empty, and `execution_details_by_plan` keeps the
available per-plan evidence. See the [execution API reference](../api/core.md#rascmdr).

Execution success and optional completion verification do not establish hydraulic
acceptability. Check the selected result family, model diagnostics, and study
criteria separately. Completion can verify even when later artifact handling
fails and the overall result reports failure.

## Keep a stored 2D mesh

To prepare a plan with a newer HEC-RAS release and keep the original 2D
mesh, use a working copy with its matching geometry HDF. Close the project
in HEC-RAS first. The following example uses Muncie plan 03 after
preprocessing it with HEC-RAS 6.4.1.

```python
from ras_commander import RasPreprocess, init_ras_project

project = init_ras_project("models/Muncie", "7.0.2")
result = RasPreprocess.preprocess_plan("03", ras_object=project, keep_mesh=True)
print(result.mesh_locked, result.success, result.error)
```

`keep_mesh=True` locks each stored 2D mesh **in place** before launch.
It sets `2D Locked=-1` in the geometry text and `Locked=1` in the
geometry HDF. The lock persists for other plans sharing this geometry,
even if preprocessing fails. To undo the edit, restore both original
files from the same adjacent `.bak` directory. The default
`keep_mesh=False` leaves existing lock settings alone.

To lock just one area before a separate `RasCmdr.compute_plan()` call,
import `GeomStorage` from `ras_commander` and call
`GeomStorage.lock_2d_mesh("models/Muncie/Muncie.g02", "2D Interior Area")`.
Pass a list of names for several areas or omit the second argument for all.
The helper logs the names of areas without cells and leaves them unchanged.
It raises `ValueError` if none of the selected areas has a mesh. HEC-RAS
preprocessing with an empty, unlocked area alongside a locked mesh remains
unverified.

The helper checks the geometry title and area names, then checks the
topology, computation points, cell centers and perimeter of each selected
mesh. Corresponding computation point and perimeter coordinates can differ
by up to `1e-6` model units between the text and HDF. The helper preserves
the coordinates in both files. With an exact fixed-width match, a simple
perimeter can start at a different vertex or include an extra point on a
straight edge.

Copying or extracting the project can change file timestamps.
The helper ignores those timestamps and warns if the points and perimeter
date differs from the mesh's `Data Date`. If a required check fails, both
files stay unchanged and `preprocess_plan()` returns an error before launch.

A new breakline can appear in the prepared geometry without changing any
cells in the locked mesh. If the change should reshape the mesh, regenerate
it with the lock removed before preparing the plan.

A mesh saved in RAS Mapper can be locked before its first preprocessing
run. The lock keeps the 16 tables that define the mesh itself. HEC-RAS
may still compute or update hydraulic property tables. If any of those
tables are present, the helper requires the complete set for that area.
The mesh checks require Shapely 2 or later, included in `ras-commander[full]`.

On the [original Muncie example](../notebooks/240_keep_stored_mesh.md),
HEC-RAS 6.6 and 7.0.2 both kept all 16 mesh tables for plan 03 with the
lock set. Each kept three without the lock. For the same plan prepared
first in 6.4.1, both releases also kept all nine hydraulic tables with
the lock set.

`mesh_locked` reports the pre-launch operation. It does not compare the
output mesh or establish hydraulic equivalence.

## Compare a plan with the Rust unsteady engine

<p align="center"><img src="../../assets/ras-commander-fast-unsteady_logo.svg" alt="RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    `fast-unsteady` is **experimental** and strictly **opt-in** — native HEC-RAS
    (`engine="native"`) stays the default solver. Use `RasValidate.compare_engines()`
    below to run native HEC-RAS and `fast-unsteady` side by side on your own plan and
    grade the result (**L1**, **L2**, **L3**, or **other / not at parity / refused**) so
    you can decide whether its outputs are useful for your **research and non-regulatory**
    work. Floodplain studies, permits, and regulatory submittals must use official HEC-RAS.

The experimental `fast-unsteady` engine starts from a HEC-RAS preprocessing
bundle and writes an HDF with `Results/Unsteady`. Use a Windows HEC-RAS
installation and a compatible `fast-unsteady` CLI with the `capabilities` and
`solve` commands. The CLI routes each plan by its content: 1D
finite-difference, 1D finite-volume (including bridges and culverts), 2D
diffusion wave, 2D SWE-ELM, 2D SWE-LIA (qualified one-area structure-free plans
in `0.2.0-exp`), and 1D finite-difference reaches coupled to one 2D
diffusion-wave area through lateral structures. The CLI reports supported
features and refusals for the specific bundle; see
[Deploy the CLI for finite-volume and 2D plans](#deploy-the-cli-for-finite-volume-and-2d-plans). Keep referenced model inputs and output paths local to the
project when comparing independent copies. For the plan stages fast-unsteady
replaces and the features it supports next to the other native engines, see
[Native engine compatibility](../engine-compatibility.md).

```python
from pathlib import Path

from ras_commander import RasCmdr, RasValidate, init_ras_project

project = init_ras_project(Path("models/JunctionHydraulics"), "7.0.2")
cli = Path("tools/fast-unsteady.exe")

run = RasCmdr.compute_plan(
    "04",
    ras_object=project,
    engine="rust",
    rust_executable=cli,
    dest_folder="junction-rust",
    verify=True,
)
print(run.execution_details)
```

The default `engine="native"` selects HEC-RAS. Rust runs always compute fresh
results. With no `dest_folder`, the Rust run preprocesses a disposable project
copy and publishes the computed plan HDF back to the original project. An
explicit destination retains the copied project and preprocessing bundle. Use
`RasFastUnsteady.check_bundle(tmp_hdf, executable=cli)` to inspect an existing
bundle without starting either solver. Keep the matching `.b##` and `.x##` files
beside the HDF.

fast-unsteady writes only the results HDF. A plan that also requests the DSS
output file, a restart file, detailed output or additional HDF variables
makes the engine exit 4 and list each output in an omitted-outputs record.
RAS Commander does not produce these outputs for a Rust run, so the run fails
unless you accept each listed output by family name:

```python
run = RasCmdr.compute_plan(
    "04",
    ras_object=project,
    engine="rust",
    rust_executable=cli,
    dest_folder="junction-rust",
    rust_accept_omitted_outputs=["dss_output", "write_detailed"],
)
print(run.execution_details["omitted_outputs"]["accepted"])
```

The failure message names the families to accept. A family the engine could
not check is listed under `unchecked` and needs the same acceptance.

These options go to the engine. Without them, the engine uses its own defaults:

| Option | Engine setting |
|---|---|
| `rust_solver` | `--solver`: `mkl`, `faer`, `amg`, `gpu-amg` or `gpu-amg-vram`, if the build has it |
| `rust_threads` | `--threads`; `num_cores` only affects native preprocessing |
| `rust_allow_unqualified_features` | One `--allow-unqualified-feature` for each key; the results are unqualified |
| `rust_follow_ras_exactly` | `True` asks the solver to accept unconverged 2D steps as HEC-RAS does. Defaults to `False` |
| `rust_qualified_only` | `--qualified-only`: refuse every unqualified feature without such a key |
| `rust_write_reference_output` | `FAST_UNSTEADY_WRITE_REFERENCE_OUTPUT`, 1 or 0 |
| `rust_linear_solver` | `--linear-solver`: `auto` or `direct` |
| `rust_output_profile` | `--output-profile`: `full`, `envelope-only`, `fim-slim` or `fim-slim-full-geom` |
| `rust_slim_deflate_level` | `--slim-deflate-level`, 0 to 9, for a compact profile |
| `rust_shared_geometry` | `--shared-geometry`: a geometry HDF that an `envelope-only` or `fim-slim` result links to. It must be outside `dest_folder` |
| `rust_mesh_cache` | `--mesh-cache`: a folder for prepared mesh tables |
| `rust_stage_dir` | `--stage-dir`: a local folder for results on their way to a slower destination |
| `rust_extra_args` | Any other `solve` arguments, unchanged |
| `rust_no_dss` | `--no-dss` when `True`: do not write the project DSS file. This also accepts the `dss_output` omission. Needs a build after 0.6.0 |

The options from `rust_linear_solver` to `rust_stage_dir` need a 0.6 engine build.
An older build stops with "unknown flag". The compact profiles need a 2D-only plan and
a `dest_folder`, because their results lack data that the project's own plan HDF must
hold. `rust_shared_geometry` stores an absolute path in the result. Neither RAS
Commander nor the engine checks that the file has the same mesh.

!!! warning "Compact results of SI models"
    Early 0.6 builds write wrong water surfaces for SI plans with `fim-slim` and
    `fim-slim-full-geom`, without a message. Use `full` for SI models unless the
    release notes of your engine build say that this is fixed.

By default, fast-unsteady 0.7.0 retries unconverged 2D steps with smaller time steps.
To compare with HEC-RAS runs that accepted those steps, set `rust_follow_ras_exactly=True`
on `compute_plan()` or `compute_ensemble_rust()` (`follow_ras_exactly=True` on
`RasFastUnsteady.solve_ensemble()`). Only `solve` and `solve-ensemble` receive
`--follow-ras-exactly`, and only when the engine lists it in `--help`. Otherwise the
wrapper logs the omission and leaves the engine default in place. Version 0.6.0 already
accepts unconverged steps.

Engine 0.6.0 refuses a plan with a feature that is not qualified against HEC-RAS.
Later builds run it if nobody has compared the feature, or if it matched in the few runs
compared. RAS Commander logs a warning for each of these features and lists them in
`execution_details`:

- `run_with_warning`: features that ran without a key, each with its `key` and what is
  `known` of it.
- `unqualified_features_used`: every unqualified feature of the run.

Both lists are empty for a qualified run. `rust_qualified_only=True` refuses such plans with
any build, both in the check before the solve and in the solve.
`RasFastUnsteady.check_bundle()` returns the same two lists and takes `qualified_only`.

```python
run = RasCmdr.compute_plan(
    "18",
    ras_object=project,
    engine="rust",
    rust_executable=cli,
    dest_folder="bald-eagle-rust",
    rust_solver="faer",
    rust_threads=4,
    rust_write_reference_output=True,
    rust_accept_omitted_outputs=["dss_output"],
)
```

#### Solver tag in the plan description

After a successful Rust run, RAS Commander writes one line to the description of the
plan file beside the results, so that HEC-RAS shows which solver produced them:

```text
[ras-commander-fast-unsteady 0.6.0 | solver=mkl | target=host | physics=hecras-702 | tier=L1]
```

`(EXPERIMENTAL)` follows the tier if the run is unqualified, uses an unqualified feature or
applies a correction. A run that repeats steps can report `tier=unqualified` for
`steps.redone` even when both feature lists are empty. A value that the engine build
does not report is `unknown`. The next run replaces the line and keeps the rest of the
description. The plan file keeps its modification time, so the results stay current.

`execution_details["plan_description_tag"]` has the line. It is `None`, with a warning in
the log, if the plan file is missing or read-only. The run still succeeds. Without a
`dest_folder`, the line goes into the project's own plan file. A later successful HEC-RAS
run with `RasCmdr.compute_plan()` removes it. `compute_parallel()`, `compute_test_mode()`
and runs from the HEC-RAS window do not. Ensembles write no tag, because their results have
no plan file beside them.

#### Project DSS file

Engine builds after 0.6.0 write the project DSS file of a plan with `Write DSS File` on. RAS
Commander puts it beside the results HDF and returns its path in
`execution_details["project_dss_file"]`. The engine replaces only the records of the plan it
solved. Other records in the file, such as input hydrographs, stay.

If the file changes while the plan is being solved, the run fails and publishes nothing. With
`rust_accept_omitted_outputs=["dss_output"]` it publishes the HDF, leaves the DSS file as it is
and logs a warning. `rust_no_dss=True` leaves the DSS file alone.

#### Several storms on one mesh

`RasCmdr.compute_ensemble_rust()` runs `fast-unsteady solve-ensemble`, which
reads the mesh once and solves several plans in one process. It is experimental
and needs an engine build later than `0.3.0-exp`. The plans must have identical
geometry, and one call takes up to 64 of them. Preprocess each plan first:

```python
from ras_commander import RasFastUnsteady, RasPreprocess

bundles = {}
for plan in ["01", "02", "03"]:
    prepared = RasPreprocess.preprocess_plan(plan, ras_object=project)
    bundles[plan] = RasFastUnsteady.save_bundle(prepared, f"runs/bundles/{plan}")

sweep = RasCmdr.compute_ensemble_rust(
    bundles,
    "runs/sweep",
    rust_executable=cli,
    rust_solver="faer",
    rust_accept_omitted_outputs=["dss_output", "write_detailed"],
    rust_extra_args=["--cpu-workers", "4"],
)
for plan, ok in sweep.items():
    print(plan, ok, sweep.execution_details_by_plan[plan]["result_hdf"])
```

- Save each bundle before you preprocess the next plan. Plans of one geometry use
  the same `.x##` file name, so the next plan replaces the file.
- Without `--cpu-workers`, the engine solves all plans at the same time.
- Native preprocessing turns on `Write Detailed` in the plan file, so accept
  `write_detailed` unless you restore the file.
- The result HDFs stay in the output folder. They are not copied to the project.
- Give each ensemble its own output folder. A second run that uses the same folder or
  campaign pack at the same time stops with `FileExistsError` before it solves anything.
- `sweep` is true only if every plan succeeded. A failed plan does not affect
  the others.
- `warmup_fork=True` shares the warm-up of SWE-ELM plans whose warm-up is
  identical, and `False` turns that off. By default the engine decides.
- `cluster_storms=True` needs an engine build with that option. It never runs
  different plans at the same time, so here it solves them one after another.
  Engine 0.6 clusters by default. RAS Commander turns that off unless you set
  `cluster_storms=True`.
- `envelope_only=True` writes only the summary extrema. `campaign_pack="peaks.h5"`
  writes the extrema of all plans to that one file instead. Its rows follow the order
  of `bundles`. The engine writes the file only if every plan solves. With
  `--cpu-workers`, also set `writer_threads`. The file never holds reference line or
  point series, so a plan that requests them needs `reference_output` accepted.
- With `rust_stage_dir`, a plan counts as successful only once its result is in the
  output folder.

`max_runtime` bounds the Rust solve process. Native preprocessing has its own
deadline. A Rust run acknowledges the HEC-RAS bridge-curve regeneration notice
by default. With `dialog_watchdog=False`, native preprocessing runs with no
watchdog, so that notice, or any other dialog, blocks preprocessing until
someone dismisses it or the preprocessing deadline expires. `max_runtime`
cannot shorten that wait. If the native solver completes before early termination, the
preprocessor can supply its fresh HDF as bundle input. The Rust solver computes
its own initial conditions and replaces the bundle's results. The run records
this fallback as `preprocess_signal="full_result_copy"`.

To measure parity, supply the matching fast-unsteady checkout's
`harness/compare.py` and a fresh output folder. The API retains the two project
copies, the comparator's original evidence, and a Markdown report with timings
and the worst difference for each comparable dataset.

```python
comparison = RasValidate.compare_engines(
    "04",
    ras_object=project,
    rust_executable=cli,
    compare_script=Path("tools/fast-unsteady/harness/compare.py"),
    output_folder=Path("runs/junction-parity"),
    rust_accept_omitted_outputs=["dss_output"],
    num_cores=1,
)
print(comparison.parity_level, comparison.report_path)
```

`rust_accept_omitted_outputs=["dss_output"]` is needed if the plan writes a DSS file, as this
one does. For a 2D plan, `rust_follow_ras_exactly=True` keeps the steps that do not converge,
as HEC-RAS does. Engine 0.7.0 otherwise repeats a diffusion-wave or SWE-ELM step in up to 16
pieces, and the results can then differ. It never repeats warm-up steps or steps of a plan
that couples a 2D area to a 1D reach. An engine without the option keeps its own handling.
The report gives the engine's options and the number of repeated steps. SI plans need the
script of fast-unsteady 0.6.0 or newer.

| Level | Criterion |
|---|---|
| **L1** | Identical dataset values byte for byte, matching shapes and dtypes, and matching non-volatile summary attributes under `Results/Unsteady`. |
| **L2** | Max absolute water surface elevation difference ≤ 0.01 ft, or 0.003 m for an SI plan (with the argmin-threshold membership rule for 2D `Min`/`Max Water Surface` tie cells in `0.2.0-exp`). For each flow series, max absolute difference ≤ `flow_rel_tol` × max absolute native flow, default 0.001. Difference of the two volume errors ≤ `volume_rel_tol` × the native run's boundary inflow, default 0.001. If the run starts with more water than flows in, the measure is starting volume plus inflow. The compared axes and nonfinite values must match. The 0.7.0 script also holds the cumulative inflow and outflow of each 2D area to the volume limit, and measures a flow series that peaks below 0.2% of the largest boundary flow against that 0.2%. |
| **L3** | With `check_l3=True`, a same-core native repeat measures a noise floor when L1 and L2 fail. Each dataset's empirical absolute-error distribution must stay within the native repeat's distribution. |
| **Other** (`not_at_parity` / `refused`) | `comparison.parity_level` is `None`. Either differences exceed the L1/L2/L3 bounds (detailed per dataset in `report.md` and `report.json`) or the scope guard refused an unsupported feature before writing output. |

Use `comparison.status`, `comparison.parity_level`, and the retained `report.md`
(timings plus worst per-dataset deltas) to decide whether `fast-unsteady` outputs
are fit for your **research or non-regulatory** workflow.

For Intel libm parity mode, pass `intel_libm=Path(...)` pointing at the native
installation's `x64/libmmd.dll`, or set `FAST_UNSTEADY_INTEL_LIBM`. RAS Commander
passes the setting to the Rust process and checks that the CLI reports loading
the DLL. The report gives both wall times and the Rust solve process and
engine times, with the native unsteady computation time when the HDF records it.

### Deploy the CLI for finite-volume and 2D plans

Finite-volume and 2D plans have these deployment requirements. 1D
finite-difference plans run in either CLI build.

- **Use a build with a linked solver backend.** Release builds carry both
  oneMKL and faer (`cargo build --release -p fast-unsteady-cli --features
  faer,mkl-link`); an `mkl-link`-only build also works. The default build
  refuses finite-volume and 2D plans with `route.backend_unavailable`.
- **Solver selection.** A CLI that carries both backends selects the linear
  solver with `--solver mkl|faer`; `mkl` is the default, and `faer` is
  opt-in. Earlier builds use `--backend faer|mkl` (alias `--fv-backend`).
  `engine_report.solver` records the solver that ran. RAS Commander does not
  pass `--solver`, so `compute_plan(engine="rust")` and
  `RasValidate.compare_engines()` run the CLI default, oneMKL.
- **Keep one thread.** fast-unsteady 0.1.1-exp adds `--threads N` for the SWE-ELM face loops;
  other routes run one worker. RAS Commander does not pass it. In the
  [thread-scaling benchmark](../fast-unsteady-benchmarks.md#unsteady-thread-scaling), every value above 1 was
  slower on the qualified SWE-ELM plans (with bitwise-identical results), so one thread, the
  default, is the recommended setting.
- **Put `mkl_rt.3.dll` (oneMKL 2026.1) on the `PATH`** of the Python process.
  The CLI links it dynamically and cannot start without it, even for
  `capabilities`. RAS Commander passes its environment to the CLI unchanged.
- **MKL thread variables are not needed.** The CLI sets the solver thread
  count itself, so `MKL_NUM_THREADS`, `OMP_NUM_THREADS` and `MKL_DYNAMIC` can
  stay unset.
- **Allow for 2D runtimes.** A 2D solve can take minutes; set `max_runtime`
  to fit the mesh.
- **Validate 2D at one core.** The Rust 2D engines run on one core, and 2D
  results are reproducible bit for bit only at a fixed core count. Keep
  `num_cores=1` in `RasValidate.compare_engines()` for 2D plans.

A refused plan fails before the Rust solve, and RAS Commander reports the CLI's
refusal payload unchanged. Besides the existing feature keys, the routed CLI
reports keys such as these. A supported plan names its route with an
`engine.*` feature (`engine.fv1d`, `engine.2d_diffusion_wave`,
`engine.2d_swe_elm` or `engine.1d_2d_coupled_diffusion_wave`); 1D
finite-difference plans carry none.

| Key | Meaning |
|---|---|
| `route.backend_unavailable` | The CLI build has no finite-volume or 2D solver backend. |
| `route.unqualified_feature` | The routed engine is not qualified for a feature the bundle uses; the detail names it. |
| `route.model_rejected` | The 2D model rejected the plan; the detail gives the reason. |
| `route.solve_rejected` | `solve` only: the routed engine returned an error before writing anything. |
| `plan.2d_with_fv1d` | Finite-volume 1D reaches with 2D areas. |
| `plan.2d_equation_set` | A 2D equation set other than diffusion wave or uncoupled SWE-ELM. |
| `plan.2d_matrix_solver` | A 2D matrix solver other than PARDISO. |
| `plan.2d_adaptive_time_step` | A Courant-controlled computation interval. |
| `geometry.2d_multiple_areas` | More than one 2D flow area. |
| `ic.2d_startup_mode` | A restart or other non-computed 2D start. |


## HEC-RAS 7.0.2 single-plan execution

Use an installed, registered 7.0.2 runtime and initialize the project with its
exact version or executable path. On this release, the command-line launcher
was observed to ignore the requested plan and compute the project's listed
plans in sequence. RAS Commander applies a release-specific workaround to
every route that launches one plan through `Ras.exe -c`:
`RasCmdr.compute_plan()` (and therefore `compute_parallel()`,
`compute_test_mode()`, and the local remote worker),
`RasPreprocess.preprocess_plan()`,
`GeomPreprocessor.run_geometry_preprocessor()`, and the PsExec remote worker.
It temporarily exposes only the requested `Plan File=` entry and matching
`Current Plan=`. Other model files remain in place. The PsExec worker writes
the single-plan declaration into its disposable staged project copy, whose
`.prj` is never copied back.

The guard applies to 7.0.2 and every later release until a release is
qualified as honoring the requested plan. Hiding other plan declarations for
one launch is harmless on a release that honors the plan argument; assuming a
fix that is absent would compute and overwrite every plan in the project.
Releases through 7.0.1 honor the plan argument (5.x uses `Current Plan=`) and
never engage the guard.

The guard takes an exclusive project claim and retains the original `.prj`
bytes in `<project>.prj.single-plan.orig`. After owned processes are proved
stopped, it restores the original bytes and mode and removes the backup and
claim. `ComputeResult.execution_details["single_plan_project"]` (and
`GeometryPreprocessResult.completion_contract["single_plan_project"]`) records
the transaction and restoration outcome. Failed cleanup or restoration fails the
API result and retains recovery files with an actionable diagnostic. If owned
processes may still be running, the single-plan declaration stays in place;
restore the original from backup only after those processes have stopped.

While one plan is exposed, other processes that use RAS Commander behave as
follows:

- `init_ras_project()` and the project DataFrames list every plan. They read
  the retained original, also after a run that crashed.
- `compute_plan()`, `preprocess_plan()` and `run_geometry_preprocessor()` on
  the same folder stop before they change a file. The error names the plan and
  process that use the project. Wait for that run, then call again.
- Calls that edit the `.prj`, such as `RasPlan.clone_plan()` and
  `set_current_plan()`, raise `SinglePlanProjectError`, a `RuntimeError`.
- Copies made by `dest_folder=`, `compute_parallel()`, `compute_test_mode()`,
  `RasPermutation` and the remote workers get the full `.prj`.

To compute plans of one project at the same time, give each run its own copy
with `dest_folder=`, or use `compute_parallel()`. Two runs in one project
folder are not supported. If a run crashes, the next launch or `.prj` edit
restores the original file once the crashed process and its HEC-RAS processes
have ended.

Use a project copy or `dest_folder=` and keep the project closed in the GUI
during execution. The active-launch check sees command-line project references;
it cannot detect every interactive GUI session. The version gate uses the
executable's versioned parent folder or the recorded version term, so a copied
executable in an unversioned folder is outside this qualification.

For an explicitly installed local CLI patch, RAS Commander skips the project
guard only when the executable's SHA-256 is
`039863ff8d31cf9d2ae2aa5fdc1d4024a61a75f46ba49f2448672acc0336a0b6`.
It checks the executable bytes on each decision; unknown or unreadable builds
retain the guard. This recognition does not install or distribute a patched
HEC-RAS executable.

On Windows, this exact patched frontend completed public BaldEagle plan 03
through `RasCmdr.compute_plan()` with all project plan declarations retained
and the `.prj` unchanged throughout the run. The solver reported the requested
two cores and no other plan ran. HEC-RAS still writes normal plan, geometry,
and result artifacts during computation. The same patched frontend also
preprocessed plan 04 through the updated library with the guard bypassed,
the `.prj` unchanged, and no owned engine processes remaining. These checks do
not qualify other patched builds, steady plans, or GUI/COM behavior.

Native Windows checks on the public BaldEagle project preprocessed plans 03
and 04 individually, completed and verified unsteady plan 03 without starting
another plan, and restored the original project after a bounded timeout.
The 7.0.1 preprocessing control did not engage the guard.

Before the guard covered `GeomPreprocessor.run_geometry_preprocessor()`, a
7.0.2 call for public Muncie plan 03 started plan 01 first (`.b01`, `.x01`,
and `.p01.tmp.hdf` were written). The 7.0.1 control wrote only plan 03
outputs. With the guard, the same 7.0.2 call wrote only plan 03 outputs and
restored the original `.prj`. These checks do not
qualify steady plans, COM execution, parallel publication, or Linux/Wine
execution on 7.0.2.

## Lean Batch Installation

Batch workers that only need project inventory, plan computation, computation
messages, and HDF result extraction can install the compute dependency profile:

```bash
pip install "ras-commander[compute]"
```

Use the intentionally narrow facade in integration code:

```python
from ras_commander.compute import (
    HdfResultsPlan,
    RasCmdr,
    ResultsParser,
    init_ras_project,
)
```

This facade does not export `RasControl` or `RasControlResult`. Call
`RasCmdr.compute_plan()` rather than constructing a `Ras.exe -c` command in the
integrating application. The method retains normal ras-commander behavior:
command construction, process and dialog supervision, compute-message handling,
caller-controlled semantic verification, and post-compute project/result
DataFrame refresh.

## Single Plan Execution

Execute one plan with full parameter control using `RasCmdr.compute_plan()`.

```python
from ras_commander import init_ras_project, RasCmdr

init_ras_project("/path/to/project", "6.5")

# Basic execution
success = RasCmdr.compute_plan("01")
```

### Parameters

| Parameter | Type | Description |
|-----------|------|-------------|
| `plan_number` | str | Plan identifier ("01", "02", etc.) |
| `dest_folder` | str/Path | Directory for computation (None = in-place) |
| `ras_object` | RasPrj | Project object (default: global `ras`) |
| `clear_geompre` | bool | Clear geometry preprocessor files first |
| `num_cores` | int | Number of CPU cores to use |
| `overwrite_dest` | bool | Overwrite destination if exists |
| `max_runtime` | float/None | Optional positive finite execution limit in seconds |

### Examples

```python
# Execute with specific core count
success = RasCmdr.compute_plan("01", num_cores=4)

# Execute to separate folder (preserves original)
success = RasCmdr.compute_plan(
    "01",
    dest_folder="/results/run1",
    overwrite_dest=True
)

# Force geometry preprocessing
success = RasCmdr.compute_plan("01", clear_geompre=True)
```

### Destination folder lease

A run that is given a destination leases that folder from before it is cleared
until the run ends. This applies to `compute_plan()` with either engine,
`compute_parallel()`, `compute_test_mode()`, and `Ras8Cmdr`. A second run that
needs the folder stops before it deletes anything, whatever its project name:

- `compute_plan()` returns a failed result. For the native engine,
  `execution_details["failure_stage"]` is `"destination_lease"`, and
  `failure_detail` names the run that holds the folder.
- The other methods raise `RuntimeError` with the same message.

Runs in different folders are independent. A run that clears a folder also stops
when another run uses a folder inside or above it. `compute_parallel()` without
`dest_folder` leases the project folder, because its worker folders are named
after that folder.

The lease is a lock on `.<folder name>.ras-commander-dest.lock`, beside the
destination. The operating system releases it when the process exits, so a file
that remains after a crash does not block later runs. The lease coordinates RAS
Commander runs only. It does not cover the HEC-RAS GUI, plans that run in place,
or an engine process that is still running after its Python process has ended.
File systems without byte-range locks log a warning and run without a lease.

### Bounded Execution and Launch Evidence

`max_runtime` is an additive execution-safety option for direct
`RasCmdr.compute_plan()` runs. Supply a positive finite number of seconds when
the caller needs a hard plan-specific engine deadline:

```python
result = RasCmdr.compute_plan(
    "01",
    force_rerun=True,
    verify=True,
    max_runtime=900,
)

details = result.execution_details
if details["runtime_timed_out"]:
    print(details["failure_stage"], details["cancellation_details"])
```

Boolean values, strings, zero, negative values, NaN, infinity, and values above
4,294,967.294 seconds are rejected before project access or execution begins.
The upper limit keeps the value representable by the Windows subprocess wait
API. An explicit value establishes one monotonic engine deadline immediately
before `Ras.exe` launch, after executable proof, process preflight, and
result-artifact preparation. The remaining budget is shared by compute-message
callback monitoring, the direct launcher wait, asynchronous solver completion,
and exact-plan quiescence confirmation; each phase does not receive a fresh
timeout.

`max_runtime=None` is the compatibility default. It does not add a deadline to
the direct `Ras.exe` launcher wait or to an asynchronous `RasUnsteady.exe`
solver that outlives its launcher; both are waited for until they exit.

When an explicit deadline expires, ras-commander records the timeout and calls
only `RasCmdr.cancel_plan_exact()` for that initialized project and plan. It
does not fall back to a process-name kill. Opposing result-family artifacts are
finalized only when the structured cancellation or final process inspection
positively confirms exact-plan quiescence. An uncertain cancellation therefore
returns a failed `ComputeResult` and leaves potentially active artifacts
untouched. Exact-plan cancellation and terminal evidence collection can extend
the method's wall-clock return time beyond `max_runtime`; the deadline limits
the engine attempt, not the safety work needed to prove what remains running.

Plan-specific cancellation currently has qualified command signatures for the
core steady and unsteady launchers/solvers. Sediment, quasi-unsteady, and
water-quality engines are inventoried and make quiescence fail closed when they
can be linked to the plan, but they are not signalled until their exact native
command signatures are qualified. A timeout involving one of these engines can
therefore return an uncertain, failed cancellation while leaving the process
running for manual review.

`ComputeResult.execution_details` provides JSON-safe audit evidence, including:

- `max_runtime_seconds` and `runtime_timed_out`;
- `launch_details`, with the exact command, working directory, executable path
  and SHA-256, project and plan paths, and launcher PID/create-time identity;
- `launcher_returncode`, which can remain nonzero when a delegated modern solver
  nevertheless produces a verified final HDF;
- `failure_stage`, `failure_type`, and `failure_detail`;
- structured `cancellation_details`, including tri-state quiescence evidence;
  and
- `artifact_preparation_cleanup` and `artifact_finalization_cleanup`, which
  report the exact removed and already-missing target paths before and after
  execution; and
- `result_artifacts_finalized` plus `artifact_finalization_failure`, which keep
  a cleanup defect separate from an earlier timeout or execution failure; and
- `completion_evidence`, the plan-HDF completion check described below.

Within either cleanup record, `result_format` is the result family targeted for
deletion—the opposing family—not the run's selected output format. On a
successful cleanup, `removed_paths` and `missing_paths` are disjoint and their
union is the complete plan-scoped target set. Both cleanup fields are `None`
when calculation is skipped before cleanup.

### Completion Evidence After a Zero Exit Code

A zero launcher exit code does not prove that HEC-RAS finished. The solver can
stop early while `Ras.exe` still exits normally and leaves a truncated plan HDF.
After every modern (HDF) run, with or without `verify=True`, `compute_plan()`
inspects the plan HDF and returns `success=False` when:

| `failure_reason` | Evidence |
|---|---|
| `result_hdf_unreadable` | The plan HDF cannot be opened, for example a truncated file |
| `plan_information_missing` | `Plan Data/Plan Information` is missing or is not an HDF group |
| `complete_process_missing` | Compute messages exist but have no `Complete Process` record |
| `simulation_window_incomplete` | The stored output clock ends before the simulation end by more than one output interval |
| `result_hdf_not_updated` | A plan HDF that existed before the launch is unchanged, so its evidence belongs to an earlier run |

The one-interval allowance accepts a completed run whose end time falls between
output times. The interval is the plan's `Base Output Interval` when the HDF
records it; otherwise it is inferred from the distinct stored output times. When
neither gives an interval, for example a run shorter than one output interval
that stored only its first row, the window is recorded but not judged. A nonzero
launcher exit with an incomplete plan HDF is also reported at this stage. The evidence is recorded in
`execution_details["completion_evidence"]`. A failed run has `failure_stage`
`result_completion`, and `ComputeResult.failure_reason` gives a readable cause:

```python
result = RasCmdr.compute_plan("01", force_rerun=True)
if not result:
    print(result.failure_reason)
    # None when the run stopped before HEC-RAS was launched, for example at
    # the Terms and Conditions preflight.
    evidence = result.execution_details.get("completion_evidence")
    if evidence is not None:
        print(evidence["failure_reason"], evidence["simulation_window"])
```

Without `verify=True`, a run whose compute messages or output clock cannot be
read is recorded but not failed, as before. A zero exit that writes no plan HDF
fails as a missing result; see [Data errors and missing results](#data-errors-and-missing-results).
`verify=True` still requires a current plan HDF with a `Complete Process`
record and no compute-message errors, and it also applies the output-window
check. Legacy `.O##` runs are not inspected by this check.

### Data errors and missing results

When HEC-RAS rejects plan input, it writes `<project>.p##.data_errors.txt`,
exits 0, and computes nothing. `compute_plan()` checks for that report after the
solver stops. A non-empty report that this run wrote fails the run, with or
without `verify`, even when its text matches an earlier report:

- `success` is `False`, `failure_stage` is `"hec_ras_data_errors"`, and
  `failure_type` is `"HecRasDataError"`;
- `execution_details["data_errors"]` lists the entries, each prefixed with its
  location, and `failure_detail` summarizes them; and
- the entries are logged at ERROR level.

A report left by an earlier run keeps the identity (mtime, size, SHA-256)
recorded before launch and is ignored. After a nonzero launcher exit, the
entries are still logged and recorded. HEC-RAS writes no plan HDF for a
rejected run, so data errors are checked before the plan HDF completion
evidence above; a run is reported once, by its first failing check.

With `verify=False`, a zero exit that leaves no result file (`.p##.hdf`, or
`.O##` for legacy engines) also fails, with `failure_stage="result_missing"` and
`failure_type="PlanResultMissingError"`. With `verify=True`, result verification
already requires a complete, current result.

Both failures call `on_exec_complete(plan_number, False, duration)` on a
`stream_callback`, because HEC-RAS computed nothing. With `verify=True`, a
data-errors failure also calls `on_verify_result(plan_number, False)`.

```python
result = RasCmdr.compute_plan("04", dest_folder="run_fv", force_rerun=True)
details = result.execution_details
if not result.success and details["failure_stage"] == "hec_ras_data_errors":
    for entry in details["data_errors"]:
        print(entry)
```

`completion_verified` is independent of overall `ComputeResult.success`. For
example, a complete HDF may verify and then result-family finalization may fail;
that outcome is `success=False`, `completion_verified=True`, and remains safe to
inspect as a failed execution receipt when exact-plan quiescence is proven.

Advanced supervisors can implement the optional duck-typed
`on_exec_launched(plan_number, launch_details)` callback to persist the launch
identity immediately after it is captured. This additive hook does not change
the exported `ExecutionCallback` protocol.

## Sequential Execution

Run multiple plans in order using `RasCmdr.compute_test_mode()`. Plans execute in a copy of the project.

```python
results = RasCmdr.compute_test_mode(
    plan_number=["01", "02", "03"],
    dest_folder_suffix="[Test]"
)

for plan, success in results.items():
    print(f"Plan {plan}: {'OK' if success else 'FAILED'}")
```

### When to Use

- Plans have dependencies (e.g., plan 02 needs results from 01)
- Controlled resource usage is needed
- Debugging complex multi-plan workflows

### Parameters

| Parameter | Type | Description |
|-----------|------|-------------|
| `plan_number` | list | Plans to run in order |
| `dest_folder_suffix` | str | Suffix for test folder name |
| `clear_geompre` | bool | Clear preprocessor before each plan |
| `num_cores` | int | Cores per plan |
| `overwrite_dest` | bool | Overwrite test folder |

## Parallel Execution

Run multiple independent plans simultaneously using `RasCmdr.compute_parallel()`. Creates temporary worker folders.

```python
results = RasCmdr.compute_parallel(
    plan_number=["01", "02", "03"],
    max_workers=3,
    num_cores=2,
    dest_folder="/results/parallel_run"
)
```

### Resource Optimization

Balance workers and cores based on your system:

```python
import psutil

# Calculate optimal configuration
physical_cores = psutil.cpu_count(logical=False)
cores_per_worker = 2
max_workers = physical_cores // cores_per_worker

# Also consider RAM (each HEC-RAS instance needs 2-4GB+)
available_ram_gb = psutil.virtual_memory().available / (1024**3)
ram_limited_workers = int(available_ram_gb // 4)

# Use the more restrictive limit
optimal_workers = min(max_workers, ram_limited_workers)

results = RasCmdr.compute_parallel(
    plan_number=["01", "02", "03", "04"],
    max_workers=optimal_workers,
    num_cores=cores_per_worker
)
```

### Parameters

| Parameter | Type | Description |
|-----------|------|-------------|
| `plan_number` | list | Plans to run concurrently |
| `max_workers` | int | Maximum parallel HEC-RAS instances |
| `num_cores` | int | Cores assigned to each worker |
| `dest_folder` | str/Path | Final results location |
| `clear_geompre` | bool | Clear preprocessor in worker folders |
| `overwrite_dest` | bool | Overwrite destination folder |

### How It Works

1. Creates temporary worker folders (copies of project)
2. Assigns plans to workers
3. Executes plans in parallel
4. Consolidates results to destination folder
5. Cleans up worker folders

## Execution Mode Comparison

| Feature | Single | Sequential | Parallel |
|---------|--------|------------|----------|
| Speed | Fast (1 plan) | Moderate | Fastest (many plans) |
| Resource Usage | Low | Low | High |
| Dependencies | N/A | Supported | Not supported |
| Disk Space | Low | Medium | High (temp folders) |
| Use Case | Testing, debugging | Dependent plans | Batch processing |

## Plan Modification Before Execution

Modify plan parameters programmatically before running:

```python
from ras_commander import RasPlan, RasCmdr

# Clone and modify
new_plan = RasPlan.clone_plan("01", new_plan_shortid="Modified Run")

# Change parameters
RasPlan.set_num_cores(new_plan, 4)
RasPlan.update_plan_intervals(new_plan, computation_interval="5MIN")
RasPlan.update_plan_description(new_plan, "Run with finer timestep")

# Execute modified plan
success = RasCmdr.compute_plan(new_plan)
```

## Native Flow Hydrograph Optimization

HEC-RAS native automated flow optimization scales selected flow hydrographs until a stage or flow target is met at a reference point or line. RAS Commander exposes this through `RasFlowOptimization` while keeping execution inside `RasCmdr`.

```python
from ras_commander import init_ras_project, RasFlowOptimization, RasCmdr

init_ras_project("/path/to/tutorial-13-project", "6.5")

# Copy a plan and enable native HEC-RAS flow optimization on the copy.
opt_plan = RasFlowOptimization.copy_plan_with_optimization(
    "01",
    new_plan_shortid="Native Flow Opt",
    mode="stage",
    reference_location="Yosemite Falls Vantage Point",
    target_value=3963.5,
    tolerance=0.1,
    hydrographs=["BCLine: Inflow"],
    min_ratio=0.5,
    max_ratio=1.0,
    max_iterations=10,
)

# Execute through RAS Commander, not a direct Ras.exe call.
success = RasCmdr.compute_plan(opt_plan)

# After compute, read native trial output from the plan HDF or compute messages.
trials = RasFlowOptimization.get_trial_results(opt_plan)
print(trials[["trial", "ratio", "difference", "target", "computed"]])
```

Use `RasFlowOptimization.get_settings()` to audit an existing plan and `RasFlowOptimization.list_flow_hydrographs()` to discover flow hydrographs that can be selected for scaling. `RasFlowOptimization.compute_plan_and_get_trials()` is a convenience wrapper around `RasCmdr.compute_plan()` followed by trial extraction. See `examples/301_flow_hydrograph_optimization.ipynb` for the Tutorial 13 workflow and fallback guidance.

`RasCalibrate` remains the ras-commander-native calibration/search API for broader parameter sweeps, arbitrary model edits, and custom objective metrics. Native flow optimization is narrower: it delegates HEC-RAS' built-in flow-ratio trial loop to HEC-RAS and reports the resulting trial table where available. See the [official HEC-RAS flow hydrograph optimization tutorial](https://www.hec.usace.army.mil/confluence/rasdocs/hgt/latest/tutorials/2d-unsteady-flow/flow-hydrograph-optimization) for the corresponding GUI workflow.

## Checking Results

After execution, verify results were generated and the run completed without errors. This is critical for determining if the simulation succeeded.

### Structured Mechanical Evidence

Use `inspect_execution_evidence()` when automation must distinguish an
inspected false value from an unavailable, uninspected, or unreadable channel.
The method is read-only: it does not run HEC-RAS, preprocess the plan, or open
the legacy COM controller.

```python
from ras_commander import RasCmdr

evidence = RasCmdr.inspect_execution_evidence(
    "01",
    ras_object=ras,
    hash_files=True,
)

completion = evidence.mechanical_completion
print(completion.state, completion.value, completion.reason_code)

errors = evidence.observations["message_error_count"]
print(errors.state, errors.value, errors.source_locator)
```

The four observation states have distinct meanings:

- `available` means inspection produced a value, including `False` or zero.
- `not_available_in_version` is used only for a positively established
  producer-version limitation.
- `not_inspected` means no trustworthy observation was possible or requested.
- `failed` means inspection was attempted but the source was unreadable,
  malformed, unstable, or contradictory.

If `result_modified_after` is supplied, pass a timezone-aware `datetime` so
the freshness comparison is reproducible across machines. Message-health
counts prefer embedded HDF messages and fall back to stored messages; the two
completion-message observations remain separate.

Result-family selection reads `Program Version=` from the current `.p##` bytes,
not from cached `plan_df` metadata. When only one result family exists, that
artifact is selected even if its family differs from the declaration; the
evidence records `unexpected_result_format`. This supports a copied legacy plan
that was cleanly rerun by a newer engine without rewriting its declaration.

When both `.p##.hdf` and `.O##` exist, the inspector applies stricter rules:

| Plan declaration | Selection |
|---|---|
| HEC-RAS 5 or newer, `.O##` timestamp after HDF | Raise `ResultArtifactAmbiguityError`. |
| HEC-RAS 5 or newer, `.O##` timestamp equal to or before HDF | Select HDF, warn, and record `multiple_result_formats_present`. Legacy output does not contribute to the selected evidence. |
| HEC-RAS 4 or older, HDF timestamp after `.O##` | Raise `ResultArtifactAmbiguityError`. The timestamp is only a conservative ambiguity trigger, not proof of run chronology. |
| HEC-RAS 4 or older, HDF timestamp equal to or before `.O##` | Select `.O##`, warn, and record `multiple_result_formats_present`. HDF completion and runtime do not contribute to the selected evidence. |
| Missing or unreadable declaration | Raise `ResultArtifactAmbiguityError`. |

```mermaid
flowchart TD
    A["Inspect existing project"] --> B{"Both HDF and .O##?"}
    B -- "No" --> C["Read sole existing format<br/>record a conflict if unexpected"]
    B -- "Yes" --> D{"Declared plan family"}
    D -- "HEC-RAS 5+" --> E{"HDF mtime >= .O## mtime?"}
    E -- "Yes" --> F["Select HDF<br/>warn about ignored .O##"]
    E -- "No" --> G["Raise ResultArtifactAmbiguityError"]
    D -- "HEC-RAS 4 or older" --> H{".O## mtime >= HDF mtime?"}
    H -- "Yes" --> I["Select .O##<br/>warn about ignored HDF"]
    H -- "No" --> G
    D -- "Unresolved" --> G
```

Copied-folder timestamps can be misleading. The error therefore asks the user
to resolve the formats rather than claiming which computation is newest.

An actual ras-commander computation does not use those timestamps to decide
what to remove. It normalizes artifacts using the selected HEC-RAS executable
or controller, not the plan declaration: HEC-RAS 5+ runs preserve HDF and
remove `.O##`; legacy runs preserve `.O##` and remove the plan HDF. Cleanup is
coupled to the real launch after skip decisions, plan preparation, callbacks,
watchdog startup, and log creation have succeeded. It runs again after every
launched attempt once solver completion or termination is confirmed, because
modern HEC-RAS 1D engines recreate `.O##` during computation. If solver
quiescence cannot be confirmed, the run fails and leaves the opposing artifact
visible rather than racing an active writer. Remote PsExec staging is also
retained when completion is unconfirmed. Skipped runs do not change plan bytes
or delete result artifacts.

```mermaid
flowchart TD
    A["Resolve selected executable or controller"] --> B{"Engine family reliable?"}
    B -- "No or conflicting" --> C["Fail without deleting results"]
    B -- "Yes" --> D{"Skip calculation?"}
    D -- "Yes" --> E["Return without changing<br/>plan bytes or results"]
    D -- "No" --> F["Finish plan preparation,<br/>callbacks, watchdog, and log setup"]
    F --> G{"Selected engine family"}
    G -- "HEC-RAS 5+" --> H["Remove exact .O##<br/>and stale messages"]
    G -- "HEC-RAS 3-4" --> I["Remove exact plan HDF<br/>and stale messages"]
    H --> J["Launch calculation"]
    I --> J
    J --> K["Wait for launcher, solver children,<br/>and temporary HDF state"]
    K --> L{"Solver quiescence confirmed?"}
    L -- "No" --> M["Fail and preserve visible conflict<br/>and remote staging"]
    L -- "Yes" --> N["Remove any opposing result<br/>recreated during execution"]
    N --> O["Return normalized result set"]
```

For command-line execution, a versioned `ras_exe_path` is authoritative and
`ras_version` is the fallback for an unversioned executable name. If both are
resolvable but imply different result families, automatic cleanup fails closed
without deleting either family. `RasControl.run_plan()` instead follows the
version of the selected COM controller. An unversioned `Ras.exe` path with no
resolvable version is not assumed to be modern, because that guess could
permanently remove a valid legacy result.

This automatic normalization belongs to full plan-calculation APIs.
`RasPreprocess.preprocess_plan()` and
`GeomPreprocessor.run_geometry_preprocessor()` are preflight/preprocessing
operations. `GeomPreprocessor.run_geometry_preprocessor()` disables hydraulic
run flags by default and waits for normal process completion; diagnostic
messages never authorize early termination. With `geometry_only=False`, it
waits for all enabled plan work. See its [completion contract](../api/geometry.md#geompreprocessor-source-reference).
Neither operation normalizes an ambiguous final-result family.

To resolve an existing project manually, explicitly select the family to
remove:

```python
from ras_commander import RasCmdr

# Permanent, exact plan-scoped removal. Geometry HDF, DSS, terrain, and
# .p##.tmp.hdf preprocessing files are never included.
cleanup = RasCmdr.remove_plan_execution_artifacts(
    "01",
    result_format="legacy",  # or "hdf" / "both"
    include_message_sidecars=False,
    ras_object=ras,
)
print(cleanup.removed_paths)
```

The helper validates its complete, project-contained target list before the
first deletion. If an operating-system error occurs during deletion,
`PlanExecutionCleanupError.cleanup` records any paths already removed and
`failed_path` identifies the file that could not be removed.

Alternatively, rerun with the intended HEC-RAS version through
`RasCmdr.compute_plan()` or `RasControl.run_plan()`; the execution path removes
the opposing result family and stale compute-message sidecars.

Mechanical completion is deliberately independent from message errors,
warnings, result freshness, volume accounting, convergence quality, and
hydraulic acceptance. Review those observations separately.

For native Linux unsteady runs, an HDF `Event Conditions` completion attribute
can be inherited from the prepared `.tmp.hdf`. An `available / True`
observation from that attribute describes the file; it does not establish that
the subsequent native calculation finished. Native results may also omit the
Windows `Complete Process` message. Use the native execution API's solver-log
and populated-result checks, then verify the requested output time window,
array dimensions, and finite values. Keep the structured observations alongside
these checks rather than using the inherited attribute as the acceptance gate.

### Quick Verification

```python
from ras_commander import init_ras_project, ras, HdfResultsPlan

# Refresh project data to see new results
init_ras_project(ras.project_folder, "6.5")

# Check for HDF results
hdf_entries = ras.get_hdf_entries()
print(f"Found {len(hdf_entries)} HDF result files")
```

### Check Compute Messages for Errors

The compute messages contain the HEC-RAS log output. Always check for errors:

```python
from ras_commander import HdfResultsPlan

# Get computation messages (accepts plan number or HDF path)
msgs = HdfResultsPlan.get_compute_messages("01")

if msgs:
    # Check for error keywords
    if 'ERROR' in msgs.upper() or 'FAILED' in msgs.upper():
        print("ERRORS DETECTED in computation!")
        # Print error lines
        for line in msgs.split('\n'):
            if 'ERROR' in line.upper() or 'FAILED' in line.upper():
                print(f"  {line}")
    else:
        print("Computation completed without errors")
else:
    print("No compute messages - run may not have completed")
```

### Check Volume Accounting

Volume accounting verifies mass conservation. A large imbalance indicates problems:

```python
from ras_commander import HdfResultsPlan

volume_df = HdfResultsPlan.get_volume_accounting("01")

if volume_df is not None:
    print("Volume Accounting Data:")
    # Display as transposed for readability
    print(volume_df.T)
else:
    print("No volume accounting - run may have failed")
```

### Check Unsteady Results Exist

Verify unsteady results were written to the HDF:

```python
from ras_commander import HdfResultsPlan

# Basic unsteady info
try:
    info = HdfResultsPlan.get_unsteady_info("01")
    print("Unsteady results present")
    print(info.T)
except KeyError:
    print("No unsteady results found")

# Detailed unsteady summary
try:
    summary = HdfResultsPlan.get_unsteady_summary("01")
    print("\nUnsteady Summary:")
    print(summary.T)
except KeyError:
    print("No unsteady summary - check if run completed")
```

### Check Runtime Performance

Review computation timing and performance:

```python
from ras_commander import HdfResultsPlan

runtime = HdfResultsPlan.get_runtime_data("01")

if runtime is not None:
    print(f"Plan: {runtime['Plan Name'].iloc[0]}")
    print(f"Simulation: {runtime['Simulation Time (hr)'].iloc[0]:.1f} hr")
    print(f"Compute Time: {runtime['Complete Process (hr)'].iloc[0]:.3f} hr")
    print(f"Speed: {runtime['Complete Process Speed (hr/hr)'].iloc[0]:.0f}x realtime")
```

### Complete Verification Example

```python
from ras_commander import init_ras_project, HdfResultsPlan

init_ras_project("/path/to/project", "6.5")

def check_run_success(plan_number):
    """Check if a plan run was successful."""
    print(f"\n{'='*50}")
    print(f"Verifying Plan {plan_number}")
    print('='*50)

    success = True

    # 1. Check compute messages
    msgs = HdfResultsPlan.get_compute_messages(plan_number)
    if msgs:
        has_errors = any(kw in msgs.upper()
                        for kw in ['ERROR', 'FAILED', 'UNSTABLE'])
        if has_errors:
            print("[FAIL] Errors found in compute messages")
            success = False
        else:
            print("[OK] No errors in compute messages")
    else:
        print("[FAIL] No compute messages found")
        success = False

    # 2. Check volume accounting
    volume = HdfResultsPlan.get_volume_accounting(plan_number)
    if volume is not None:
        print("[OK] Volume accounting data present")
    else:
        print("[WARN] No volume accounting data")

    # 3. Check unsteady results
    try:
        HdfResultsPlan.get_unsteady_summary(plan_number)
        print("[OK] Unsteady results present")
    except:
        print("[WARN] No unsteady summary")

    # 4. Runtime data
    runtime = HdfResultsPlan.get_runtime_data(plan_number)
    if runtime is not None:
        speed = runtime['Complete Process Speed (hr/hr)'].iloc[0]
        print(f"[INFO] Compute speed: {speed:.0f}x realtime")

    print(f"\nOverall: {'SUCCESS' if success else 'NEEDS REVIEW'}")
    return success

# Usage
check_run_success("01")
```

See [Workflows and Patterns](workflows-and-patterns.md#verifying-run-success) for more detailed verification patterns including batch verification.

## Detailed Compute Message Logging

Monitor HEC-RAS execution in real-time with stream callbacks. This provides live feedback during computation and enables automated error detection.

### Stream Callbacks

The `stream_callback` parameter accepts callback objects for real-time monitoring:

```python
from ras_commander import RasCmdr
from ras_commander.callbacks import ConsoleCallback

# Monitor execution with console output
success = RasCmdr.compute_plan(
    "01",
    stream_callback=ConsoleCallback(verbose=True)
)
```

### Available Callbacks

```python
from ras_commander.callbacks import (
    ConsoleCallback,      # Print to console
    FileLoggerCallback,   # Log to file
    ProgressBarCallback,  # Show progress bar (requires tqdm)
)

# Console callback
RasCmdr.compute_plan("01", stream_callback=ConsoleCallback(verbose=True))

# File logger callback
RasCmdr.compute_plan("01", stream_callback=FileLoggerCallback("run.log"))

# Progress bar (requires: pip install tqdm)
RasCmdr.compute_plan("01", stream_callback=ProgressBarCallback())
```

### Custom Callbacks

Create custom callbacks for specialized monitoring:

```python
from ras_commander.callbacks import ExecutionCallback

class ErrorDetectionCallback(ExecutionCallback):
    """Print messages containing error or warning keywords for review."""

    def on_exec_message(self, plan_number, message):
        # Check for error keywords
        if any(kw in message.upper() for kw in ['ERROR', 'FAILED', 'UNSTABLE']):
            print(f"❌ ERROR DETECTED: {message}")
        elif 'warning' in message.lower():
            print(f"⚠ WARNING: {message}")
        else:
            # Normal message
            print(f"ℹ {message}")

# Use custom callback
RasCmdr.compute_plan("01", stream_callback=ErrorDetectionCallback())
```

### Callback Methods

Custom callbacks can implement the hooks they need. Prep hooks bracket plan
setup (including requested preprocessor-file clearing and core settings), not
the engine's full geometry preprocessing. Message callbacks are notifications;
printing an error does not stop computation or establish result validity.

```python
from ras_commander.callbacks import ExecutionCallback

class MyCallback(ExecutionCallback):
    def on_prep_start(self, plan_number):
        print(f"Preparing plan {plan_number}")

    def on_prep_complete(self, plan_number):
        print(f"Plan {plan_number} setup complete")

    def on_exec_start(self, plan_number, command):
        print(f"Launching plan {plan_number}")

    def on_exec_message(self, plan_number, message):
        print(f"Plan {plan_number}: {message}")

    def on_exec_complete(self, plan_number, success, duration):
        print(f"Plan {plan_number}: success={success}, duration={duration:.1f}s")

    def on_verify_result(self, plan_number, verified):
        # Called for completion verification when verify=True
        print(f"Plan {plan_number}: completion verified={verified}")
```

### Monitor Several Plans Serially

`compute_parallel()` and `compute_test_mode()` do not accept `stream_callback`.
`SynchronizedCallback` can protect a callback shared by caller-managed threads,
but does not add a parameter to either API. For monitored serial execution:

```python
from ras_commander import RasCmdr
from ras_commander.callbacks import ConsoleCallback

callback = ConsoleCallback(verbose=True)
for plan in ["01", "02", "03"]:
    result = RasCmdr.compute_plan(plan, stream_callback=callback, verify=True)
    print(plan, result.success, result.completion_verified)
```

### Post-Execution Message Review

Review compute messages after execution completes:

```python
from ras_commander import HdfResultsPlan

# Get all compute messages
msgs = HdfResultsPlan.get_compute_messages("01")

# Parse for specific information
for line in msgs.split('\n'):
    if 'time step' in line.lower():
        print(line)  # Timestep information
    elif 'iterations' in line.lower():
        print(line)  # Iteration counts
    elif 'error' in line.lower():
        print(f"⚠ {line}")  # Errors
```

## Windows session 0 and dialog monitoring

Windows services, SSH sessions, and scheduled tasks can launch HEC-RAS in
session 0. A hidden modal dialog can block a run there until the dialog is
dismissed or the run times out.

`RasCmdr.compute_plan()`, `RasPreprocess.preprocess_plan()`, and native
`GeomPreprocessor.run_geometry_preprocessor()` warn before launching in
session 0 without an active dialog watchdog. To require a running watchdog,
install `pywin32` in the Python environment that launches HEC-RAS, keep
`dialog_watchdog=True`, and pass `require_dialog_watchdog=True`. The launch
then raises `RuntimeError` if the watchdog is disabled or cannot start.
Run from an interactive Windows session if a user needs to dismiss dialogs.
For `compute_plan()`, use `max_runtime` to bound the wait if a dialog still
blocks HEC-RAS.

HEC-RAS reports some fatal input errors, such as a missing boundary DSS file, in
its own error form instead of a message box, and does not continue when the form
is closed. The watchdog recognizes such a form in this run's processes, also in
session 0, and `compute_plan()` then cancels the plan:

```python
details = result.execution_details
if details["failure_type"] == "RasBlockingDialogError":
    for dialog in details["blocking_dialogs"]:
        print(dialog["title"], dialog["body"])
```

`details["dialog_watchdog"]` records whether the watchdog was `requested` and
`active`, and the `reason` when it was not. Without `pywin32` the plan is still
launched with a warning, and an error form then blocks it until `max_runtime`.

### Stalled preprocessing

HEC-RAS can also stop working without a window that a watchdog could find.
`RasPreprocess.preprocess_plan()` has no default time limit, but it ends such a
launch when, for the whole `stall_window` (default 1800 seconds):

- the same processes of this launch are alive, a HEC-RAS engine among them;
- together they use at most 0.1% of one CPU core and transfer at most 1 MiB;
- no file in the project folder or its subfolders is created, changed or removed;
- none of them shows a window.

Any activity restarts the window, so a run that takes hours is not affected. A
signal that cannot be read also restarts it. The call then stops only the
processes it started and returns a failed result:

```python
result = RasPreprocess.preprocess_plan("03")
if result.signal_source == "native_process_stalled":
    print(result.error)
```

The error gives each process with its PID, Windows session, CPU growth and
thread states, and the last write in the project folder. Pass a larger
`stall_window` if the project waits longer than this on slow storage, or `None`
to turn the check off. The check does not end a launch that shows a window, for
example in an interactive session; close that window or set `max_wait`. It is
inactive under Wine and does not cover `compute_plan()`.

Plans that set `UNET Convert EG Bridges= 1` make HEC-RAS 7.0.2 show a notice
that the geometry preprocessor will be rerun to create the internal bridge
curves. Pass `acknowledge_bridge_reprocess=True` to `compute_plan()`,
`compute_parallel()`, `compute_test_mode()`, or `preprocess_plan()` to
acknowledge that notice explicitly. For the three compute methods, each plan's
`execution_details["bridge_reprocess_acknowledgement"]` records whether the
notice appeared and was acknowledged. In a non-interactive session, these plans
are still refused before launch with `LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE`.

## Error Handling

```python
from ras_commander import RasCmdr
import logging

# Enable debug logging
logging.getLogger('ras_commander').setLevel(logging.DEBUG)

try:
    success = RasCmdr.compute_plan("01")
    if not success:
        print("Plan execution failed - check HEC-RAS logs")
except FileNotFoundError as e:
    print(f"Plan file not found: {e}")
except ValueError as e:
    print(f"Invalid parameter: {e}")
```

## Best Practices

1. **Test first**: Use `compute_plan()` with `dest_folder` to test without modifying original
2. **Monitor resources**: Watch CPU and RAM during parallel execution
3. **Clear preprocessor**: Use `clear_geompre=True` after geometry changes
4. **Check return values**: Always verify execution success
5. **Use logging**: Enable DEBUG level for troubleshooting


## Per-plan execution limits

`RasCmdr.compute_parallel(..., max_runtime=3600)` forwards one deadline per plan
to `compute_plan`. The clock starts at engine launch and excludes project copying
and preprocessing. `None` preserves existing limits. Plans assigned to one worker
project run sequentially; different workers remain concurrent.

Timeouts use exact-plan cancellation. If quiescence cannot be confirmed, that
worker's remaining plans are not attempted and its artifacts are not published.
Timeout worker folders and diagnostics are retained even when cancellation is
confirmed; successful sibling plans can still be published. Inspect
`execution_details_by_plan` for cancellation evidence and recovery paths.

`RasPermutation.execute_and_summarize(timeout_sec=...)` and
`RasMonteCarlo.run_ensemble(timeout_sec=...)` forward this local limit. Remote
worker overrides are rejected explicitly; configure their separate worker
runtime policy instead.
