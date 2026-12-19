# Validate a Rust engine on your HEC-RAS model

Initialize the project with the HEC-RAS version you want to compare. Start with
7.0.2, then repeat with 6.6 or 6.4.1 where the stage and engine support that
release. Each call runs one stage for one selected plan, using the plan's
geometry for geometry preprocessing. Native and Rust execution use one core
or worker in separate project copies.

```python
from pathlib import Path

from ras_commander import RasEngineValidation, RasPrj, init_ras_project

project = init_ras_project(Path("public-example/MyModel.prj"), "7.0.2", ras_object=RasPrj())
report = RasEngineValidation.validate_geometry(
    "01", ras_object=project, output_folder=Path("validation/geometry-702")
)
print(report.status, report.receipt_path)
```

Use `validate_precompute` for the temporary plan HDF and its `.b##` and `.x##`
sidecars. Use `validate_unsteady` for the `/Results/Unsteady` tree. Both calls
need an unsteady plan. Solve validation uses the native plan preprocessor for
both solvers. Pre-compute validation requires the `fast-precompute` CLI with
`capabilities` and `build`, and the companion HDF writer required by that CLI.

Geometry validation also needs the write-back scripts from the matching
fast-preprocess release. If the executable was installed separately or from
a wheel, set `RAS_COMMANDER_PREPROCESS_SCRIPTS` to that release's `scripts/`
directory. Activate the environment containing the executable or pass its
path explicitly. [fast-preprocess releases](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/releases)

All three calls accept `executable` for an explicit Rust CLI, `timeout` in
seconds for each stage operation, and `output_folder` for a new directory
outside the model. Omitting the output directory creates a fresh temporary
directory and retains it. Use a self-contained project copy with relative
references to terrain, DSS files, and other dependencies. Both sides run in
the same project units without conversion. For an English-unit model, verify
the intended projected CRS, horizontal and vertical datums, and units in RAS
Mapper before interpreting results.

## Interpret the receipt

| Status | Meaning |
| --- | --- |
| `bitwise` | All compared files have identical bytes and the typed inventory passes. |
| `L1` | Compared values are bitwise equal with matching HDF paths, types, shapes, filter and chunk layout, and nonvolatile attributes. HDF container serialization can differ. |
| `L2` | Complete typed coverage with float differences within the stated per-dataset absolute tolerances. |
| `partial` | Geometry evidence includes products carried from the input by the engine. |
| `refused` | The engine returned structured refusal keys. |
| `mismatch` | The comparison found a difference outside the accepted rules, including a missing dataset or hard link. |
| `native_incomplete` | The native run failed, timed out, or lacked verified reference artifacts. The receipt records the reason and zero comparisons. |
| `not_run` | Engine discovery found no executable. |

The exact profile excludes `Property Tables Last Computed` on individual 2D
geometry areas and the run-clock attributes `Run Time Window`,
`Computation Time Total`, and `Computation Time DSS` under the unsteady summary.
Pre-compute excludes `Geometry Time` on `/Geometry`,
`Date Processed` on `/Event Conditions`, and `Project Filename` on
`/Plan Data/Plan Information`. The API checks both pre-solve HDF handoffs for
completed event conditions. Sidecars use exact bytes. A verified reference can produce a `mismatch`
even when the file inventories differ. A `missing_candidate` row identifies
the absent dataset, group, or hard link by its path hash. The Python result
contains its readable HDF path. The fixed HEC-RAS label
`Cross Section Only` is also retained for a missing computation-block dataset
or alias. Missing or invalid Rust artifacts raise an exception. Inspect the
retained local run folders for execution diagnostics.

To set L2 bounds, supply a mapping from artifact role to an absolute HDF path
and a positive tolerance in that dataset's units. For example,
`{"results_hdf": {"/Results/Unsteady/<exact dataset path>": 0.01}}` would set an
absolute 0.01 ft bound for a selected WSE dataset in English units. Replace
the placeholder with the exact path. The default applies zero tolerances.
The receipt records the maximum absolute difference and the bound for each
changed, tolerance-eligible dataset. Explain the units and justification for
any submitted bounds in the PR. A tolerance-based result applies to the
specified datasets on this model and engine revision.

The receipt includes hashes of the selected project, plan, geometry and flow
inputs and standard companions when present. This fingerprint covers those
files. Record the public model revision in the PR so reviewers can reproduce
any auxiliary terrain or DSS inputs. Older fast-unsteady binaries may report
their version as `unreported`. Use the executable SHA-256 to identify those
builds.

## Submit evidence

1. Use a publicly shareable model. Review the receipt and PR text for
   confidentiality. Keep private data, client names, local paths, model
   files, native logs, and raw engine reports out of the PR.
2. Install the receipt validator dependency with
   `python -m pip install "jsonschema>=4.18"` if needed. From the RAS Commander checkout, run
   `python scripts/validate_engine_receipts.py --add <path-to-receipt.json>`.
   The script validates the receipt, copies it to the
   `docs/engine-equivalence/submissions/`, and regenerates the interim
   tracking table at the repository root.
3. Run `python scripts/validate_engine_receipts.py --check`. Submit the receipt
   and `engine-equivalence-interim.md` in a PR with the public model source
   and revision, plan selection, versions, status, and tolerance rationale if
   used. Keep any dataset labels in the PR confined to the public model.

Receipt JSON contains hashes and a categorical feature summary. Logical HDF
paths may contain model names, so the receipt identifies each comparison row
by a path hash. The Python result retains readable paths for local diagnosis.
The [receipt schema](receipt.schema.json) and validator check the evidence
format and its internal consistency. Reviewers evaluate model shareability
and the scope of the claimed result.
