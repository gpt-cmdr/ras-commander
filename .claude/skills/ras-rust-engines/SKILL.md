---
name: ras-rust-engines
description: "Introduce RAS Commander's Rust engines for HEC-RAS stages (fast-mesh, fast-preprocess, fast-precompute, fast-unsteady, fast-map, fast-dss, fast-hdf) and offer to test them on the user's own model against HEC-RAS. Use when someone wants faster or many runs, asks about the Rust engines or a GPU solver, or asks whether an engine gives the same answer for their model."
shared_corpus: true
harness_scope: shared
source_owner: gpt-cmdr
security_review: internal
---

# Offer and Test the Rust Engines

Each engine replaces one stage of HEC-RAS or reads and writes its files. They are independent open source software, not HEC software. The four compute engines (mesh, geometry tables, plan pre-compute, unsteady solve) are experimental and opt-in. HEC-RAS stays the default for every compute stage and the tool for regulatory work.

Published agreement on test models says nothing certain about another model. Whether an engine gives the same answer is shown on the user's own plan, or it is not known.

## Offer once

Offer when the user runs many plans, waits long for HEC-RAS, or asks about the engines:

> RAS Commander has experimental Rust engines that may compute this faster. Shall I test the solver on one of your plans against your HEC-RAS version first? I would work on copies and show you the differences.

- **The user declines the engines,** or the work is for a permit, a floodplain study, or another regulatory use: use HEC-RAS and do not ask again.
- **The user asks for a Rust engine directly:** that is agreement for this engine and this run, subject to the regulatory restriction above. Offer the comparison once. If the user declines it, follow the same project safeguards and run the requested engine without a separate reference run. Say that no comparison was made in this run.
- **Never** switch a stage to a Rust engine without telling the user.

## The engines and their tests

| Stage | Engine | Test on the user's model |
|---|---|---|
| 2D mesh | `fast-mesh` | `RasEngineQualification.validate_mesh(project, geometry)`. Works on copies. This test needs HEC-RAS 7.0.1 |
| Geometry tables | `fast-preprocess` | `GeomPreprocessor.validate_rust_equivalence(project, geom, work_dir=...)`. Works on copies |
| Plan pre-compute | `fast-precompute` | None in the library yet. `fast-precompute capabilities PLAN` says whether the plan is accepted. 0.1.0 accepts only plans it has a stored fingerprint for, mostly HEC's examples, so expect a refusal |
| Unsteady solve | `fast-unsteady` | `RasValidate.compare_engines(plan, ...)`. Works on copies, see below |
| Maps | `fast-map` | The `ras-mapping` skill: same terrain, grid, method, and profile as RAS Mapper |
| DSS | `fast-dss`, used by default where it is installed and complete | `RasDss.backend = "shadow"` also runs the Java path, which may download HEC's Java libraries first, and logs differences. `RasDss.get_backend()` says what is really in use. Shadow skips what one side cannot do. Use it on a copy of the file, because a shadow write changes the file it is given |
| HDF | `fast-hdf`, used by default where it is installed, with h5py for the rest | Do the same read with the environment variable `RAS_COMMANDER_FAST_HDF=h5py` and with `native`. `native` raises an error where the engine cannot read |

Set `RasDss.backend` and the environment variable back afterwards. Read [Native Engine Compatibility](https://rascommander.info/ras/engine-compatibility/) and ask the installed engine before promising anything. [Engine Parity by Model](https://rascommander.info/ras/engine-parity/) lists the published comparisons.

## Before a test

1. **Check what is there.** Report the versions of HEC-RAS and the engine (`--version`), and where `ras_commander` is loaded from. The compute engines are not installed with RAS Commander. Ask before downloading one, and give the source and version.
2. **Check whether the plan is accepted.** For the solver, `RasFastUnsteady.check_bundle(plan_hdf)` needs a plan that HEC-RAS has prepared, with its `.b##` (number of the plan) and `.x##` (number of the geometry) files beside it. It does not solve the plan. It returns three separate things: `verdict` (a refusal says why), `unqualified_features_used` (accepted, but nobody has compared this feature with HEC-RAS), and `omitted_outputs`. If files are missing, go on: `compare_engines` prepares its own copy.
3. **Agree on what counts.** Ask which results matter (levels, flow, velocity, volume) and which difference would still be acceptable, and of what a percentage is taken. Fix the tolerances before the run, not after seeing the numbers.
4. **Say how long it will take.** HEC-RAS runs in the test too, on one core, and can take longer than the user's usual run. Ask before starting a long one.
5. **Protect the project.** Give the test a new output folder outside the project. `ras_commander.inspect_project_assets()` lists files that the project names outside its folder, but not the DSS file that a plan writes. Look at `DSS File=` in the plan, and if it leads out of the project, ask before running.

## Test the solver

`compare_engines` works with the solver's released versions only if it has the argument `rust_follow_ras_exactly`. Look at `inspect.signature(RasValidate.compare_engines)`. RAS Commander 0.129.0 and older do not have it. Update with the user's agreement.

```python
from pathlib import Path
from ras_commander import RasValidate, init_ras_project

project = init_ras_project(Path("C:/models/creek"), "7.0.2")
result = RasValidate.compare_engines(
    "03",
    ras_object=project,
    rust_executable=Path("C:/tools/fast-unsteady/fast-unsteady.exe"),
    compare_script=Path("C:/tools/fast-unsteady-source/harness/compare.py"),
    output_folder=Path("C:/work/creek-p03-comparison"),
    rust_accept_omitted_outputs=["dss_output"],
    rust_follow_ras_exactly=True,
)
print(result.status, result.parity_level, result.failure, result.report_path)
```

- `compare_script` is `harness/compare.py` from the [engine's repository](https://github.com/gpt-cmdr/ras-commander-fast-unsteady), at the tag of the engine's release. An SI model needs the script of 0.6.0 or newer.
- `rust_accept_omitted_outputs` names outputs the user agrees to do without in this run. Leave it out if the plan writes no DSS file.
- Engine 0.7.0 repeats a 2D step that does not converge in smaller pieces. HEC-RAS does not. With `rust_follow_ras_exactly=True` the engine keeps such a step as it is, like HEC-RAS, which is what a comparison needs. If the user will run without it, test that setting as well and say that the results can then differ by design. The report gives the number of repeated steps.
- The Rust side goes first, and HEC-RAS prepares its copy. If that side fails or the engine refuses the plan, the HEC-RAS run to compare with is left out. `result.failure` gives the reason.
- If HEC-RAS stalls while it prepares the copy, look at the line endings of the model's text files. A project that went through Git can have lost its Windows line endings. Correct them in a copy, never in the project.
- 2D results of HEC-RAS itself change slightly with the number of cores. Keep one core on both sides.

Test one stage at a time, with everything before it from HEC-RAS. To use several engines in a row, test that chain as a whole too, because the stages were compared one by one.

## Report

Show numbers and let the engineer judge:

- the largest difference of each quantity, where and when it occurs, its unit, and the tolerance agreed before. If there is no difference at all, say so instead of naming a place;
- how many values were compared, and what was not compared and why, such as an omitted output, a refused stage, or a quantity the script does not check;
- plan, HEC-RAS version, engine version, solver, options, cores, and both run times;
- every entry of `unqualified_features_used`, with its reason;
- the path of the kept report.

`report.md` has the differences and the times. The rest is in `result.runs["Rust"]` (solver, features, omitted outputs) and in `harness/report.json` in the output folder (number of values `n` of each dataset, limits, units).

The grades use the limits of the comparison, not the user's. **L1:** every compared dataset of the results is identical, bit for bit. That does not cover the whole files, and the DSS file is not compared. **L2:** water levels within 0.01 ft (0.003 m), and flow and volume within their relative limits (`flow_rel_tol`, a share of each peak flow with a floor for small flows, and `volume_rel_tol`). **L3,** only with `check_l3=True`: within the spread of a repeated HEC-RAS run.

Do not write "validated", and write "equivalent" only when the function returned that word, together with the plan, versions, and settings. A refusal is a result too: say what the engine refused, that no comparison was made, and offer the run with HEC-RAS. Close with:

> This holds for this plan, these versions, and these settings. The Rust compute engines are experimental and not for regulatory use.

After a change to the model, the engine, or the settings, the comparison is out of date. Offer to repeat it.

## Use an engine after the test

Only with the user's agreement, and named in what you deliver. Work on a separate copy of the project for all of this, also for preparing plans: `RasPreprocess.preprocess_plan()` changes the plan file and deletes earlier prepared files, and a Rust run without `dest_folder` replaces the plan's results, HEC-RAS results included. Change the user's own project only if the user asks for exactly that.

- **Solver:** `RasCmdr.compute_plan(plan, engine="rust", dest_folder=...)` with a new folder outside the project and the options that were tested.
- **Several storms on one mesh:** in the copy, prepare each plan with `RasPreprocess.preprocess_plan()`, save it with `RasFastUnsteady.save_bundle()` before preparing the next one, and pass the saved bundles and a new output folder to `RasCmdr.compute_ensemble_rust()`.
- **Geometry tables:** `preprocess_engine="rust"` in `compute_plan`, also with a new `dest_folder`, or `"auto"`, which uses HEC-RAS where the engine refuses.
- **Mesh:** `report.approve()` writes `.ras-commander/engine_approvals.json` into the project, so ask first. `engine="auto"` then uses fast-mesh as long as geometry, settings, and engine stay the same. Never edit the approval file by hand.

If something differs or is refused, offer to prepare an issue for the engine's repository. For the mesh, `RasEngineQualification.write_gap_report()` writes it without project data. For the others, include versions, model size, features, and differences, but no names, paths, coordinates, or files of the project. The user reads it and decides whether to post it.
