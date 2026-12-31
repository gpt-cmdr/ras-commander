---
name: ras-rust-engines
description: "Introduce RAS Commander's Rust engines for HEC-RAS stages (fast-mesh, fast-preprocess, fast-precompute, fast-unsteady, fast-map, fast-dss, fast-hdf) and offer to test them on the user's own model against HEC-RAS. Use when someone wants faster or many runs, asks about the Rust engines or a GPU solver, or asks whether an engine gives the same answer for their model."
shared_corpus: true
harness_scope: shared
source_owner: gpt-cmdr
security_review: internal
---

# Offer and Test the Rust Engines

Each engine replaces one stage of HEC-RAS or reads and writes its files. They are independent open source software, not HEC software. The four compute engines are experimental, opt-in, and refuse inputs they do not support. HEC-RAS stays the default for every compute stage and the tool for regulatory work.

Published agreement on test models says nothing certain about another model. Whether an engine gives the same answer is shown on the user's own plan, or it is not known.

## Offer once

Offer when the user runs many plans, waits long for HEC-RAS, or asks about the engines:

> RAS Commander has experimental Rust engines that may compute this faster. Shall I test one of your plans against your HEC-RAS version first? I would work on copies and show you the differences stage by stage.

If the user declines, or the work is for a permit, a floodplain study, or another regulatory use, use HEC-RAS and do not ask again. Never switch a stage to a Rust engine without telling the user.

## The engines and their tests

| Stage | Engine | Test on the user's model |
|---|---|---|
| 2D mesh | `fast-mesh` | `RasEngineQualification.validate_mesh(project, geometry)` |
| Geometry tables | `fast-preprocess` | `GeomPreprocessor.validate_rust_equivalence(project, geom, work_dir=...)` |
| Plan pre-compute | `fast-precompute` | None in the library yet. `fast-precompute capabilities PLAN` says whether the plan is accepted. 0.1.0 accepts only plans it has a stored fingerprint for, mostly HEC's examples, so expect a refusal |
| Unsteady solve | `fast-unsteady` | `RasValidate.compare_engines(plan, ...)` |
| Maps | `fast-map` | The `ras-mapping` skill: same terrain, grid, method, and profile as RAS Mapper |
| DSS | `fast-dss`, the default where installed | `RasDss.backend = "shadow"` runs both backends and logs every difference |
| HDF | `fast-hdf`, the default where installed | Read once with `RAS_COMMANDER_FAST_HDF=h5py` and once with `native` |

What each engine supports changes with every release. Read [Native Engine Compatibility](https://rascommander.info/ras/engine-compatibility/) and ask the installed engine before promising anything. [Engine Parity by Model](https://rascommander.info/ras/engine-parity/) lists the published comparisons.

## Before a test

1. **Check what is there.** Report the versions of `ras-commander`, HEC-RAS, and the engine (`--version`). The compute engines are not installed with RAS Commander. They are downloads from their GitHub releases. Ask before downloading, and give the source and version.
2. **Check whether the plan is accepted.** For the solver, `RasFastUnsteady.check_bundle()` on an existing prepared plan returns `verdict`, the refusal, and `unqualified_features_used` without a run.
3. **Agree on what counts.** Ask which results matter (levels, peak flow, velocity, volume) and which difference would still be acceptable. Fix the tolerances before the run, not after seeing the numbers.
4. **Give the time.** HEC-RAS runs in the test too, on one core, and can take longer than the user's usual run. Ask before starting a long one.
5. **Protect the project.** The three functions work on copies and leave the project alone. Give them a new output folder outside the project. Files that the project names outside its folder, such as terrain or DSS files, are not all copied. List them with `ras_commander.inspect_project_assets()`, and tell the user about DSS output paths that lead elsewhere.

## Test the solver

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
print(result.status, result.parity_level, result.report_path)
```

- `compare_script` is `harness/compare.py` from the [engine's repository](https://github.com/gpt-cmdr/ras-commander-fast-unsteady), at the tag of the engine's release. An SI model needs the script of 0.6.0 or newer.
- An error `unrecognized arguments: --volume-tol` means the installed RAS Commander is 0.128.0 or older. Update it, with the user's agreement.
- `rust_accept_omitted_outputs` names outputs the user agrees to do without in this run. Leave it out if the plan writes no DSS file.
- Engine 0.7.0 repeats 2D steps that do not converge in smaller pieces. `rust_follow_ras_exactly=True` keeps them as HEC-RAS does, which is what a comparison needs. If the user will run without it, test that setting as well and say that the results can then differ by design. The report gives the number of repeated steps.
- The grades are the comparison script's own. L1 is identical, bit for bit. L2 is within 0.01 ft (0.003 m) and the flow and volume limits. L3, with `check_l3=True`, is within the spread of a repeated HEC-RAS run. They use the script's limits, not the user's, so read the differences in `report.md` against what was agreed in step 3.
- 2D results of HEC-RAS itself change slightly with the number of cores. Keep one core on both sides.

Test one stage at a time, with everything before it from HEC-RAS. To use several engines in a row, test that chain as a whole too, because the stages were compared one by one.

## Report

Show numbers and let the engineer judge:

- the largest difference of each quantity, where and when it occurs, its unit, and the tolerance agreed before;
- how many values were compared, and what was not compared and why, such as an omitted output, a refused stage, or a quantity the script does not check;
- plan, HEC-RAS version, engine version, solver, options, cores, and both run times;
- every entry of `unqualified_features_used`, with its reason;
- the path of the kept report.

Do not write "validated", and write "equivalent" only when the function returned that word, together with the plan, versions, and settings. A refusal is a result: say what the engine refused and that HEC-RAS computes this stage. Close with:

> This holds for this plan, these versions, and these settings. The Rust compute engines are experimental and not for regulatory use.

After a change to the model, the engine, or the settings, the comparison is out of date. Offer to repeat it.

## Use an engine after the test

Only with the user's agreement, and named in what you deliver:

- **Solver:** `RasCmdr.compute_plan(plan, engine="rust", ...)` with the options that were tested. Several storms on one mesh: `RasCmdr.compute_ensemble_rust()`.
- **Geometry tables:** `preprocess_engine="rust"`, or `"auto"`, which falls back to HEC-RAS on a refusal.
- **Mesh:** `report.approve()` saves an approval for this project, and `engine="auto"` then uses fast-mesh. Never edit the approval file by hand.

If something differs or is refused, offer to prepare an issue for the engine's repository. For the mesh, `RasEngineQualification.write_gap_report()` writes it without project data. For the others, include versions, model size, features, and differences, but no names, paths, coordinates, or files of the project. The user reads it and decides whether to post it.
