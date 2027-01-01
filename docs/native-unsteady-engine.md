---
title: Experimental Rust Unsteady Engine (fast-unsteady v0.7.0)
description: Run supported HEC-RAS unsteady plans with the experimental fast-unsteady v0.7.0 solver. Covers installation, supported inputs, checking results against HEC-RAS, performance and known differences.
social_image: assets/ras-commander-fast-unsteady_social.png
social_image_alt: "RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)"
---
<a id="unsteady-engine"></a>

# Experimental unsteady engine (fast-unsteady)

<p align="center"><img src="../assets/ras-commander-fast-unsteady_logo.svg" alt="RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)" width="450"></p>

`fast-unsteady` is an open-source solver that runs supported HEC-RAS unsteady plans on
a CPU or an NVIDIA GPU. It reads the files HEC-RAS prepares for its own unsteady solver
and writes `Results/Unsteady` to the plan HDF, where the RAS Commander `Hdf*` classes can read it.

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    HEC-RAS (`engine="native"`) remains the default. `fast-unsteady` is an independent
    research solver with no HEC or USACE endorsement. Do not use it for FEMA flood
    studies, permitting or certification. Compare results with HEC-RAS on your own plan
    before using them for research.

[Installation](#unsteady-installation) · [Check results](#unsteady-comparison-harness) ·
[Supported inputs](#unsteady-supported-inputs) · [Performance](#unsteady-benchmarks) ·
[Known differences](#unsteady-known-differences) · [Explicit GPU solver](#explicit-lts) ·
[Research papers](#unsteady-research-paper)

## Installation {#unsteady-installation}

Download the appropriate [v0.7.0 archive](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/releases/tag/v0.7.0)
and keep the executable and runtime files together. Pass `rust_executable=` or put the
folder on `PATH`. Use the standard build for HEC-RAS 7.0 plans and 6.6 diffusion wave (DW), and the
`hecras66` build for 6.6 shallow water (SWE-ELM). Check `fast-unsteady describe` for the compiled
solvers. Implicit GPU runs need a CUDA-enabled build and the matching device plugin.
See the [release build instructions](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/README.md)
for platform and solver details.

## Run a plan {#unsteady-run}

Select the engine with `RasCmdr.compute_plan(engine="rust")`. RAS Commander runs the
HEC-RAS 7.0.2 preprocessing on a copy of the project, then runs `fast-unsteady`.

| Solver | Use | Python or command-line option |
|---|---|---|
| CPU | 1D, 2D and coupled plans | Default |
| Implicit GPU | Eligible 2D plans, using the same equations as the CPU solver | `rust_solver="gpu-amg-vram"` with an entry in `rust_allow_unqualified_features`: `solver.gpu_dw_vram` for diffusion wave or `solver.gpu_swe` for shallow water. |
| Ensemble | Many storms on one mesh, on a CPU or GPU | `RasCmdr.compute_ensemble_rust()` |
| [Explicit GPU](#explicit-lts) | Research with the HEC-RAS 2025 explicit scheme | `fast-unsteady solve --physics ras2025-explicit` (command line) |

See [Plan Execution](user-guide/plan-execution.md) for the full list of Python options.

If a 2D time step does not converge, the solver retries it with smaller steps. A run that
needed a retry is reported as `unqualified`. Use `--follow-ras-exactly` to keep the
HEC-RAS iteration rules instead, including steps that stop before converging.

## Check results against HEC-RAS {#unsteady-comparison-harness}

Every `fast-unsteady` release ships with a parity comparison harness (`harness/compare.py`), which
RAS Commander wraps in `RasValidate.compare_engines()`. It executes **native HEC-RAS** and
**`fast-unsteady`** on independent copies of your project, compares every dataset and non-volatile
summary attribute under `Results/Unsteady`, and grades the run for research and non-regulatory work.

| Grade | Criterion |
|---|---|
| **L1** (exact) | Every compared result dataset is byte-for-byte identical (matching shape and dtype) and every non-volatile `Results/Unsteady/Summary` attribute matches one-core native HEC-RAS. |
| **L2** (engineering) | Max absolute water-surface difference `<= 0.01 ft` (`0.003 m` for SI results from 0.6.0), flow series within `flow_rel_tol` (default `0.001`) of peak native flow, volume-accounting error within tolerance, and wet/dry agreement (with the [argmin-threshold rule](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/docs/argmin-threshold-rule.md) for 2D `Min`/`Max Water Surface` tie cells). |
| **L3** (statistical) | If L1 and L2 fail, `check_l3=True` compares dataset error distributions with the noise floor of a same-core native HEC-RAS repeat. |
| **Other** (`not_at_parity` / `refused`) | Either differences exceed L1/L2/L3 bounds (retaining per-dataset worst deltas and timings in `report.md` and `report.json`) or the scope guard refused an unsupported feature with a named key before writing output. |

See [Compare a plan with the Rust unsteady engine](user-guide/plan-execution.md#compare-a-plan-with-the-rust-unsteady-engine)
for complete Python examples, omitted-output handling, and report interpretation, and the
[Fast-Unsteady Developer Docs](https://rascommander.info/fastunsteady/) for solver routes,
rulesets, GPU/CPU benchmarks, and known gaps.

For a non-default configuration, run `fast-unsteady solve` with the intended flags,
then grade its HDF directly with `harness/compare.py --baseline <native.p##.hdf> --candidate <rust.p##.hdf> --out-dir <dir>`.
Use a one-core native reference for these comparisons.

## Supported and refused inputs {#unsteady-supported-inputs}

Run `fast-unsteady describe` to check the build and `fast-unsteady capabilities <plan HDF>`
to inspect the bundle. Some ungraded forms run with a warning. Use `--qualified-only`
to stop on those as well. A refusal (exit `3`) identifies the unsupported feature.
RAS Commander does not silently switch solvers.

| Input | v0.7.0 scope | Limits to check |
|---|---|---|
| 1D finite difference and finite volume | Qualified reaches, cross sections, junctions and river crossings. Finite difference includes supported pump curves, operation rules, ramps, weirs, culverts and encroachments. | Finite volume with 2D areas is refused. Crossing and boundary support depends on the solver. |
| 2D equations | Standalone DW, SWE-ELM and eligible single-area SWE-LIA. The implicit GPU solver supports eligible plans that fit in GPU memory. | Check structure, startup and boundary combinations. Mixed equation sets and unsupported routes are refused. GPU SWE requires the `solver.gpu_swe` opt-in. |
| Time step and output | Fixed steps and eligible Courant-adaptive forms (`plan.2d_adaptive_time_step`). CPU and full-VRAM DW can stream time-series rows to HDF. | Check the output interval and restart alignment. SWE-ELM does not stream these rows. |
| Rain and losses | Gridded rainfall (`event.meteorology`), eligible area precipitation hydrographs and supported curve-number, Green-Ampt and deficit-and-constant losses. | Check the equation, record alignment, loss combination and step policy together. |
| Coupling and structures | Qualified finite-difference reach to DW area via lateral weir, including supported sluice-gate or circular-culvert groups. Selected storage, multi-area and same-mesh connections run. | Gate, culvert, bridge, restart and GPU restrictions vary by route. Pipe networks are refused. |
| Dam and levee breach | Supported fixed-step CPU DW breaches within one 2D area or from storage into it run by default, including unequal left and right slopes. | Other forms may need `plan.breach` or be refused. An admitted breach can still fail stage checks. |
| Boundaries and initial conditions | Eligible flow and stage hydrographs, normal depth, computed startup, prior water surfaces and restarts. | Inspect the compiled outlet assignments and verify flows as well as stages. |
| Reference lines and points | Standalone 2D plans in US customary units write supported reference outputs by default. | Other routes may report omissions. A line name containing `centerline` is refused. |
| Units and other inputs | US customary units. Limited SI support on eligible standalone fixed-step 2D plans. | SI runs are unqualified and omit DSS. Unsupported groups such as sediment and water quality are refused. |

**Omitted outputs are separate from refusals.** A solve can write the results HDF but
omit requested DSS records, restart files or additional variables (exit `4`). Review
`<results HDF>.omitted_outputs.json`. RAS Commander requires explicit acceptance
of each omitted or unchecked family through `rust_accept_omitted_outputs`.
See the [release scope and known gaps](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/docs/known-gaps.md)
and [equivalence record](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/equivalence/evidence.json).

## Performance {#unsteady-benchmarks}
<a id="unsteady-thread-scaling"></a>

We timed v0.7.0 against Linux HEC-RAS 7.0.2 on cloud machines with eight CPU cores and
on NVIDIA A10 and A100 GPUs.

- **CPU:** faster than HEC-RAS on 22 of 23 plan setups at eight cores. The exception was
  BaldEagle p19, a 3,439-cell model.
- **GPU:** the benefit grows with mesh size. MIDG02 shallow water (507,853 cells) took
  36 seconds on an A100 and 398 seconds in HEC-RAS. Small models can run *slower* on a GPU:
  Chippewa (354 cells) took 2.5 seconds on an A10 and 0.5 seconds in HEC-RAS.
- **Ensembles:** an A10 ran 100 MIDG02 diffusion-wave storms in 7.5 hours of GPU time. We estimate about
  90 hours for HEC-RAS, based on four storms. We did not compare each storm's results
  with HEC-RAS.

See the [full benchmarks](fast-unsteady-benchmarks.md) for every plan, costs and methods, and the
[earlier thread-scaling test](fast-unsteady-benchmarks.md#unsteady-thread-scaling).

## Known differences from HEC-RAS {#unsteady-known-differences}

Agreement with HEC-RAS varies by plan and solver. Matching water levels do not guarantee
matching flows, so compare both on your own plan. Differences found in the v0.7.0 tests include:

- **BaldEagle p01 dam breach:** maximum stage differed by up to **5.56 ft** over 72 hours.
  The first hour was within tolerance.
- **MIDG02 diffusion wave:** water levels differed by up to **3.01 ft** in four of 507,853
  cells on the CPU. The GPU runs also exceeded the stage tolerance. HEC-RAS does not
  repeat itself in this area either: its own runs on different core counts
  [differ by up to 3.3 ft](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/a30b0c7/docs/known-gaps.md#near-misses-traced-for-061-2026-12-28).
- **MIDG02 shallow water:** cell stages and flows were within tolerance, but stages at some
  boundary faces with zero flow differed.
- **UPGU3 diffusion wave:** stage differed by up to **0.012 ft** on the CPU and **0.021 ft** on the
  A10, just over the 0.01 ft tolerance. `--cn-loss-mode linux` removed the CPU difference.
- **Guadalupe diffusion wave with all 152 outlets open:** the CPU matched HEC-RAS cell
  stages exactly. Both GPUs differed by up to **0.19 ft**.

!!! tip "Check outlet flows as well as stages"
    In the original Guadalupe input, CPU and GPU stages matched HEC-RAS exactly, yet most
    outlets were closed in the prepared model. A stage comparison alone did not reveal the input error.
    See the [boundary audit](https://github.com/gpt-cmdr/floodproofs-preprints/blob/2f98321cb5a8243b6acaff56919c1608a1346d1a/papers/converged-2d-cpu-parity-and-boundary-qa/manuscript.md#41-read-the-compiled-node-table).

## Experimental explicit GPU solver {#explicit-lts}

`--physics ras2025-explicit` runs the explicit 2D scheme of a HEC-RAS 2025 development
release (`0.1.0.5048-dev`) on a CPU or GPU. It uses local time stepping: small or fast-flowing
cells take shorter steps than the rest of the mesh. It reads prepared HEC-RAS 2025 files and needs
`--allow-unqualified-feature physics.ras2025_explicit`.

It solves different equations from the HEC-RAS 7.0.2 solvers, so the two are not expected to match.
In v0.7.0:

- **Infiltration is not supported.** The HEC-RAS 2025 development release has no loss input
  either. Subtract losses first and supply the remainder as gridded rain.
- **Rain that starts on dry ground can be missed for one global time step** in cells away from
  water. This follows HEC-RAS 2025. The run reports the volume as `rain_not_taken_ft3`.
- Results on the large benchmark models have not been checked for hydraulic accuracy.
- Bridges, weirs, gates and pumps are refused.

See [throughput on seven plans](fast-unsteady-benchmarks.md#explicit-lts) and the
[solver documentation](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/docs/ras2025-explicit.md).

## Research papers {#unsteady-research-paper}

These four working preprints are **not peer-reviewed** and **not for regulatory use**.

| Preprint | What it examines |
|---|---|
| [Semi-implicit 2D subgrid diffusion-wave hydrodynamics on GPUs](https://github.com/gpt-cmdr/floodproofs-preprints/blob/b66e810b5387a386b59cc06773731c32b6adb467/papers/gpu-semi-implicit-2d-diffusion-wave/manuscript.md) | Aggregation multigrid, matrix reuse and limits of single-plan scaling |
| [Multi-storm flood ensembles on one GPU](https://github.com/gpt-cmdr/floodproofs/blob/475c7cb88d95f0af3c3d5818ae155b05cb5a842e/papers/multi_storm_ensemble_batched_engine/manuscript.md) | Campaign measurements, cost projections and the public benchmark extracts |
| [Bit-reproducible local time stepping on a GPU](https://github.com/gpt-cmdr/floodproofs-preprints/blob/bb9d54880f0d7a447e9ce34fbdde58ebb8c058fc/papers/gpu-local-time-stepping-explicit-subgrid-2d/manuscript.md) | Explicit subgrid stepping, throughput and reproducibility across devices |
| [When matching water levels hide closed outlets](https://github.com/gpt-cmdr/floodproofs-preprints/blob/2f98321cb5a8243b6acaff56919c1608a1346d1a/papers/converged-2d-cpu-parity-and-boundary-qa/manuscript.md) | CPU convergence policy, stage checks and boundary-flow diagnostics |

## How it relates to preprocessing and pre-compute {#unsteady-preprocessing}

HEC-RAS runs an unsteady plan in three stages:

1. **Geometry preprocessing** computes the hydraulic property tables for cross sections and for 2D
   cells and faces, and the structure rating tables, and stores them with the geometry.
2. **Plan pre-compute** ("Completing Geometry, Flow and Plan") writes the *pre-solve bundle*: the
   plan HDF `<project>.p##.tmp.hdf` (geometry, plan settings, boundary and initial conditions), the
   boundary file `.b##` and the execution file `.x##`.
3. **The unsteady solver** (`RasUnsteady`) reads that bundle and writes the results.

`fast-unsteady` replaces **stage 3 only**. It reads the same bundle `RasUnsteady` reads, so it uses
the geometry property tables, the compiled network topology, the structure rating tables and the
boundary-condition series exactly as stages 1 and 2 prepared them. It computes everything after
that itself: the initial conditions (a computed startup), the time stepping, every hydraulic
calculation including structure flows and the 1D–2D exchange, and the results, summary and volume
accounting.

- **RAS Commander:** `compute_plan(engine="rust")` runs native HEC-RAS 7.0.2 for stages 1 and 2 on
  a copy of the project, then `fast-unsteady`. HEC-RAS 7.0.2 is therefore required.
- **`fast-preprocess` (stage 1):** ([experimental geometry preprocessing](user-guide/experimental-rust-geometry-preprocessing.md))
  is an opt-in experimental alternative for stage 1 that writes the same tables into the geometry
  HDF; HEC-RAS stage 2 then builds the bundle. `fast-unsteady` reads whichever tables the bundle
  carries and does not call `fast-preprocess`. Chaining them is not part of `fast-unsteady`'s
  qualification.
- **`fast-precompute` (stage 2):** ([experimental plan pre-compute](native-precompute-engine.md), **0.1.0**)
  is a separate opt-in experimental CLI that builds the stage 2 pre-solve bundle for fingerprinted
  qualified plans. `fast-unsteady` does not invoke `fast-precompute` automatically, and RAS
  Commander still uses native HEC-RAS 7.0.2 for stage 2 during `compute_plan(engine="rust")`.
