# Compare native and experimental Rust precompute

Run both precompute paths on the same model and plan with
`RasPrecompute.compare()`. Use the comparison to establish model-specific
evidence before relying on experimental Rust precompute in production. Keep the
native precompute and Rust artifacts alongside the comparison report.

## Select the model and compiler

Start with an authored HEC-RAS project, the selected plan, and its dependencies,
including the compiled geometry HDF. The bundled experimental compiler targets
specific English-unit HEC-RAS 7.0.1 fixture revisions. It checks the inputs against
the profile it implements. A different model or source revision requires a
compiler that supports those inputs. The validation API also accepts a
compatible compiler supplied by the caller.

Place the project and its dependencies under a common source directory. Keep
references to terrain, DSS, projection and other files relative within that
directory tree so both project copies resolve the same dependencies. Set
`source_root` to the common parent when dependencies such as an external
DSS file sit beside the project folder. By default, the API copies the folder
containing the `.prj` file.

Run the native step in an environment supported by `RasPreprocess`. Select the
installed HEC-RAS version with `ras_version`, or supply the path to the exact
`Ras.exe` to use. Build the two Rust executables from the repository root.

```shell
cargo build --locked --release --manifest-path native/plan-precompute/rust/Cargo.toml
cargo build --locked --release --manifest-path native/plan-precompute/rust-writer/Cargo.toml
```

Look for `ras-plan-precompute-prototype` and `ras-plan-hdf-writer` under
the respective `target/release` directories. Windows adds the `.exe`
suffix. Set `compiler` and `writer` to the resulting paths. The public
compiler build covers the fixture profiles without the optional DSS reader.
The source-backed Bald Eagle gridded DSS6 rainfall and Klawitter DSS7 discharge
profiles require the optional DSS build and access to the separate checkout
listed in `native/plan-precompute/README.md`.

A compatible compiler accepts the following command.

```text
COMPILER build PROJECT.prj PLAN_NUMBER WRITER NEW_BUNDLE_DIR
```

The compiler receives the authored plan in a separate source copy and an
unused destination. It writes the temporary plan HDF, boundary sidecar
`.b##` and execution sidecar `.x##` for the chosen plan and geometry.

## Compare the prepared artifacts

Pick a fresh working directory outside the source tree. The API retains
separate native and Rust source copies, the precompute artifacts, and a JSON
report in `comparison.json`. Native capture preserves the sidecar line endings and disables
automatic point-precipitation repair so the comparison uses the supplied
inputs.

```python
from pathlib import Path

from ras_commander import RasPrecompute

report = RasPrecompute.compare(
    Path("projects/model/Model.prj"),
    "01",
    source_root=Path("projects/model"),
    work_directory=Path("qualification/model-p01"),
    compiler=Path("tools/ras-plan-precompute-prototype.exe"),
    writer=Path("tools/ras-plan-hdf-writer.exe"),
    ras_version="7.0.1",
    max_wait=300,
    compiler_timeout=600,
)
print(report["status"], report["equivalent"], report["report_path"])
```

The `equivalent` flag applies to the prepared input comparison. Review
`hdf`, `sidecars`, `external_inputs` and `artifact_paths` for
mismatches and file digests. For each extra dependency emitted by the Rust
compiler, the report checks for a file at the same project-relative path
in the native copy and compares its SHA-256 hash.

A preparation error raises an exception and leaves an error report when the
working directory has been created. The comparison checks HDF paths, link
relationships, and dataset and attribute types, shapes, and values. It
compares both sidecars byte for byte. Three expected metadata differences
are recorded separately and excluded from the default equivalence decision.

- `Geometry Time` on `/Geometry`
- `Date Processed` on `/Event Conditions`
- `Project Filename` on `/Plan Data/Plan Information`

Use `ignored_attributes=()` to compare all attributes. A caller-supplied list
replaces these defaults. Each entry identifies the exact HDF object path and
attribute name.

Before production use, review any recorded HDF encoding or storage
differences and verify external solver dependencies, including referenced
DSS input files. Confirm that the actual execution configuration uses the
qualified inputs, executable and settings. Repeat the validation after model,
compiler or HEC-RAS changes. Artifact equivalence establishes reproducibility
against native precompute for the tested plan and inputs. Evaluate hydraulic
accuracy separately.

## Compare existing pre-solve bundles

Use `RasPrecompute.compare_prepared(native_directory, rust_directory, project_name,
plan_number, geometry_number)` to check previously captured files without
launching either engine. It uses the same HDF, sidecar, and dependency
checks as `compare()`. The native directory is the captured project folder.
Supply the geometry number independently of the plan number.

Both methods check dependencies listed in a Rust build receipt. Supply
`required_external_inputs=("relative/path.dss",)` to enforce a dependency
omission check when its path is absent from the receipt.

For active sediment plans, `compare()` captures the handoff at owned sediment
engine startup and verifies both native sediment input groups. It rejects a
completed result as a substitute for the temporary HDF.

The Ether Hollow profile accepts a normal-depth slope edit when all other
guarded source values match the qualified profile. The retained native test
used a slope of 0.09.

Chippewa p02 additionally accepts the tested morphological acceleration
variant 2 alongside the stock value 1, with the other sediment input bytes
pinned. Compare both variants before further changes. A fresh Chippewa
capture can refresh the `Data Date` and `Property Tables Last Computed`
attributes for `/Geometry/2D Flow Areas/Perimeter 1`. The default gate reports
both differences. If you establish they are timestamps for your comparison,
list those exact attributes explicitly alongside the default exceptions.

The pinned wet Bald Eagle p06 profile reproduces the native DSS6 grid weights
using the captured HEC-RAS 7.0.1 projection and interpolation conventions.
The archived Windows handoff matched all 141 pre-solve HDF datasets, both
sidecars, and the DSS6 source. Revalidate if the model, grid, or platform changes.

## Optionally compare solver results

Pass a `solver` callback to execute both prepared bundles. The callback takes
`(bundle_directory, project_name, plan_number)` and returns the path to the
new `<project>.p##.hdf` in that directory. Keep any external solver
dependencies in the copied source tree. The API stages any extra dependencies
it recorded from the compiler bundle with the files for its solver callback.
Use a RAS Commander prepared-plan execution backend and raise an exception if
execution or verification fails. Keep the HEC-RAS build, core count and
other solver controls fixed across both runs.
A supplied callback also runs when the precompute report contains differences,
which can help diagnose them.

This example uses an existing HEC-RAS 7.0.1 Slurm site profile. The profile
must use an engine that supports the plan and set `geom_preprocess` to false
so the solver consumes the prepared artifacts.
See [Slurm and Apptainer execution](slurm-apptainer-execution.md).

```python
from pathlib import Path
from shutil import copyfile
from time import sleep

from ras_commander import RasApptainer, RasPrecompute, SshApptainerTransport

profile = RasApptainer.load_profile("my-site.json")
transport = SshApptainerTransport(profile)


def solve_bundle(bundle_directory, project_name, plan_number):
    job = RasApptainer.render_job(
        project_folder=bundle_directory,
        project_name=project_name,
        plan_number=plan_number,
        profile=profile,
        job_directory=bundle_directory / "slurm-job",
    )
    job = RasApptainer.submit(job, transport=transport, profile=profile, dry_run=False)
    while not RasApptainer.status(job, transport, profile).terminal:
        sleep(10)
    collected = RasApptainer.collect(job, transport, profile)
    if not collected.success:
        raise RuntimeError(f"Solver verification failed: {collected.problems}")
    name = f"{project_name}.p{plan_number}.hdf"
    result = bundle_directory / name
    copyfile(collected.directory / "project" / name, result)
    return result

report = RasPrecompute.compare(
    Path("projects/model/Model.prj"),
    "01",
    work_directory=Path("qualification/model-p01-with-solve"),
    compiler=Path("tools/ras-plan-precompute-prototype.exe"),
    writer=Path("tools/ras-plan-hdf-writer.exe"),
    solver=solve_bundle,
    repeat_native=True,
)
print(report["solver_results"])
```

The optional result comparison checks `/Results` and reports separately
under `solver_results`. It excludes only the recorded clock attributes
`Computation Time Total`, `Computation Time DSS` and `Run Time Window`
on `/Results/Unsteady/Summary`. Small run-to-run differences can occur even
with identical prepared inputs. Set `repeat_native=True` to compare two
native solves from equivalent inputs and assess observed variability. The
report applies no automatic tolerance. Investigate differences beyond the
observed native variation before relying on the experimental path.
