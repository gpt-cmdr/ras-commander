---
title: Experimental Rust Unsteady Engine (fast-unsteady v0.7.0)
description: Compare fast-unsteady v0.7.0 with native HEC-RAS 7.0.2. Explore quiet-cloud timings, MIDG02 ensemble costs, GPU throughput and the limits of stage agreement.
social_image: assets/ras-commander-fast-unsteady_social.png
social_image_alt: "RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)"
---
<a id="unsteady-engine"></a>

# Experimental unsteady engine (fast-unsteady)

<p align="center"><img src="../assets/ras-commander-fast-unsteady_logo.svg" alt="RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    Native HEC-RAS (`engine="native"`) remains the default. `fast-unsteady` is an
    independent research solver with no HEC or USACE endorsement. Do not use it for
    FEMA flood studies, permitting or certification. Compare the actual plan, solver
    and outputs before using results for non-regulatory research.

Opt in with `RasCmdr.compute_plan(engine="rust")`. RAS Commander runs HEC-RAS 7.0.2
preprocessing on a project copy. [fast-unsteady v0.7.0](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/releases/tag/v0.7.0)
([`e6fd5c8`](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/tree/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2))
reads that bundle and writes `Results/Unsteady` in the plan HDF for the `Hdf*` readers.

- **Converged-by-default 2D stepping.** The solver retries failed steps with smaller
  time steps. A retry caps the reported accuracy tier at `unqualified`. For strict
  parity tests, `--follow-ras-exactly` opts out of retries and can retain unconverged steps.
- **CPU and CUDA.** Standalone 2D diffusion wave (DW) defaults to `faer`. Standalone
  SWE-ELM uses Jacobi-preconditioned conjugate gradients (Jacobi-PCG) with a direct
  fallback. The [release's 0-FMA checks](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/CHANGELOG.md#release-highlights)
  cover CPU executables, CUDA host code and user-kernel PTX. Disabling fused
  multiply-add removes one rounding difference. It cannot guarantee matching results.
- **Output and inputs.** A pure-Rust writer produces supported HEC-DSS 7 records.
  Eligible 2D plans can use gridded rainfall (`event.meteorology`), Courant-adaptive
  stepping and DW output row streaming. Supported `plan.breach` forms include
  unequal left and right side slopes.
- **GPU options.** Mode 1 includes full-VRAM DW (`--solver gpu-amg-vram`) and
  concurrent `solve-ensemble` sessions. The separate [experimental explicit solver](#explicit-lts)
  uses local time stepping (LTS). Its large windows are hydraulically ungraded and
  for non-regulatory research only. Timing against official HEC-RAS 2025 awaits
  cloud Windows GPU credentials.

[Quiet-cloud benchmarks](#unsteady-benchmarks) · [Research papers](#unsteady-research-paper) ·
[Supported inputs](#unsteady-supported-inputs) · [Installation](#unsteady-installation)

## Native vs. fast-unsteady comparison harness (L1, L2, L3, or other) {#unsteady-comparison-harness}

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
Use a one-core native reference for parity tests. The timing baseline below uses a separate core allocation.

## v0.7.0 quiet-cloud benchmarks and Pareto frontier {#unsteady-benchmarks}

**Which clock matters?** A single plan includes initialization, stepping and output.
A campaign occupies accelerators across batches. For a solver with different physics,
the useful measure is simulated time per wall second. Each figure opens at full size.

The [FloodProofs extracts and measurement protocol](https://github.com/gpt-cmdr/floodproofs/tree/475c7cb88d95f0af3c3d5818ae155b05cb5a842e/papers/multi_storm_ensemble_batched_engine/data)
cover isolated OCI E5.Flex CPU and Lambda A10 and A100 SXM4 runs, one solve or batch
per machine at a time. Native means Linux HEC-RAS 7.0.2. The CPU tests used the
published Linux CLI. The Mode 1 tests used the release source built with CUDA support.
The tables use mean elapsed seconds for repeated runs. Most GPU cases ran once.

### MIDG02 Monte Carlo campaign

**A10 completed 100/100 storms in 7.46 occupied hours at an estimated $9.62.**
The total sums batch wall times across machines. It measures occupied compute time,
which can differ from elapsed calendar time. Each batch ran
**10 concurrent solver sessions sharing one device copy of identical static arrays**. Each storm kept its own
state, solver hierarchy and CUDA stream. The inputs varied face roughness, curve
numbers and precipitation.

[![MIDG02 cloud cost against log campaign hours with the measured A10 batches and the A100 repeat](assets/fast-unsteady/v070-pareto-ensemble-cost-throughput.svg)](assets/fast-unsteady/v070-pareto-ensemble-cost-throughput.svg)

| Platform | Basis for 100 storms | Hours | Storms/h | USD per 100 | Native / GPU time | Native / GPU cost |
|---|---|---:|---:|---:|---:|---:|
| Native, 8 OCI cores | Projected from 4 storms | 90.5 | 1.11 | $33.29 | — | — |
| Mode 1 A10 | Measured, 100 storms | 7.46 | 13.41 | $9.62 | 12.13× | 3.46× |
| Mode 1 A100 SXM4 | Projected from 10 storms | 3.14 | 31.83 | $6.25 | 28.80× | 5.33× |

The A100 projection is the only point on the estimated Pareto frontier because it
minimizes both time and cost. It rests on **one repeat of the first batch** at
1,131 s. The ten A10 batches took 2,525–2,852 s each and used up to 6.58 GiB of
device memory. List rates were $0.368/h for native, $1.29/h for A10 and $1.99/h
for A100, excluding provisioning, idle time and storage. The paper divides the
native estimate rounded to 90.5 h by unrounded GPU hours and compares costs rounded to cents.

**Outputs differ.** `solve-ensemble` wrote HDF and omitted DSS for each member
(warning `4`). Batch processes exited `0`. The campaign has no full native
comparison for each storm. The public batch records contain whole-process times
only, so there is no measured setup/loop split for this campaign.

### Single plans and time by stage

At matched requested core counts, the default CPU policy finished sooner in every
one-core case. BaldEagle p19 DW was the only eight-core loss. The counts below
compare times regardless of the stage grade.

| CPU settings faster than native | Initialization | Stepping loop | Overall wall |
|---|---:|---:|---:|
| 1 core | 12/14 | 14/14 | **14/14** |
| 8 cores, original inputs | 21/23 | 21/23 | **22/23** |
| 8 cores, including the outlet edit | 22/24 | 22/24 | **23/24** |

[![Single-plan wall speedups by cell count with open markers for stage misses and stacked wall times for six inputs](assets/fast-unsteady/v070-pareto-single-plan-scaling.svg)](assets/fast-unsteady/v070-pareto-single-plan-scaling.svg)

Read each triplet as **native / default CPU / named Mode 1 GPU**, in seconds.
Native initialization ends at entry to unsteady computations. Engine setup includes
bundle loading, model construction, solver setup, initial conditions and any ramp-up.
The stepping loop uses elapsed time. File I/O, teardown and other overhead remain
in wall time. The last column divides native wall by GPU wall.

| Plan | GPU | Init / setup (s) | Stepping loop (s) | Overall wall (s) | Wall ratio |
|---|---|---:|---:|---:|---:|
| Kalamazoo SWE | A100 | 329.17 / 206.03 / 78.18 | 16.82 / 12.01 / 2.35 | 346.17 / 218.12 / 80.79 | 4.28× |
| MIDG02 SWE | A100 | 10.60 / 2.65 / 4.31 | 386.64 / 143.80 / 30.12 | 398.12 / 147.30 / 36.02 | 11.05× |
| Galveston SWE | A100 | 38.11 / 1.60 / 2.79 | 118.81 / 40.73 / 8.67 | 157.65 / 42.87 / 12.29 | 12.83× |
| Cummins SWE | A100 | 23.35 / 8.22 / 13.35 | 565.63 / 171.96 / 28.20 | 591.32 / 181.76 / 44.09 | 13.41× |
| Guadalupe DW · original | A10 | 82.24 / 22.96 / 11.23 | 410.64 / 120.11 / 44.50 | 500.93 / 147.72 / 59.79 | 8.38× |
| Guadalupe DW · 152 outlets | A10 | 458.07 / 22.97 / 11.37 | 418.57 / 121.57 / 46.88 | 884.92 / 149.54 / 63.60 | **13.91× diagnostic** |

**Kalamazoo** illustrates why timing only the loop can mislead. Native initialization
included a 6 h ramp before a 30 min event. The A100 solver session took 78.04 s
within 78.18 s of total setup. The loop fell from 16.82 s to 2.35 s, while the
whole process fell from 346.17 s to 80.79 s.

!!! warning "Guadalupe · Check the outlet flows even when stages match"
    On the original 5,365,818-cell input, CPU and A10 matched cell stages bit for bit
    (0.0 ft difference). The [boundary audit](https://github.com/gpt-cmdr/floodproofs-preprints/blob/2f98321cb5a8243b6acaff56919c1608a1346d1a/papers/converged-2d-cpu-parity-and-boundary-qa/manuscript.md#41-read-the-compiled-node-table)
    found that most outlets were closed. Opening all 152 outlets raised native
    initialization to 458.07 s of 884.92 s. A10 took 63.60 s and peaked at 19.4 GiB
    of **host RSS** versus 55.6 GiB for native. **Both GPUs missed stage by 0.192 ft**.
    CPU retained bitwise cell-stage agreement. The edit has no full grade.

### Where agreement breaks down

All **144/144** recorded OCI CPU runs wrote DSS and exited `0`. Across solver and
policy variants, **69/75** compact CPU cell-stage tests passed and **20/23** full
comparisons reached L2, counting an ungraded report in the denominator. The two
tests use different native files. A completed run or a cell-stage pass alone
cannot establish full parity.

- **BaldEagle p01 breach.** The first hour passed. Over 72 h the default maximum
  stage difference reached **5.56 ft**. The [peak-stage and rising-limb checks](https://github.com/gpt-cmdr/floodproofs-preprints/blob/2f98321cb5a8243b6acaff56919c1608a1346d1a/papers/converged-2d-cpu-parity-and-boundary-qa/manuscript.md#32-account-for-every-exception)
  also found a peak miss with default retries. Follow mode reduced the peak error
  while retaining a large time-series error.
- **MIDG02.** DW missed tolerance in 4 pit cells with `faer` and 3 with oneMKL.
  The cause remains unresolved. Converged SWE passed cell-stage and flow checks,
  but boundary-face stages diverged where native flow was zero. The full report
  was ungraded. Follow mode passed the full check.
- **UPGU3 DW.** Default curve-number loss rounding missed stage by 0.0121 ft.
  `--cn-loss-mode linux` gave a bitwise CPU stage match. A10 still missed by
  0.021362 ft. Check each solver separately.

### Experimental explicit GPU local time stepping {#explicit-lts}

!!! danger "Mode 2b · Experimental · Non-regulatory · Hydraulically ungraded on large windows"
    `--physics ras2025-explicit` solves different equations. Head-to-head timing against
    official HEC-RAS 2025 is **deferred pending cloud Windows GPU credentials**.
    No large window below has a reference hydraulic grade.

[![Experimental Mode 2b nominal cell-step rates on A10 and A100 and simulated time per A100 wall second](assets/fast-unsteady/v070-pareto-explicit-lts-ladder.svg)](assets/fast-unsteady/v070-pareto-explicit-lts-ladder.svg)

**Nominal cell-steps/s** = total mesh cells × accepted global steps / `solve_s`.
For multiple areas, sum the products before dividing. The numerator includes
dry cells and excludes local substeps and retries. Actual updates vary with wetting
and rainfall. Real-time factors divide simulated duration by total process wall time.
Solve time includes setup inside the explicit solver. The extract has no separate
loop clock for that solver.

| Complete dry-start plan | Cells | A10 solve / wall (s) | A100 solve / wall (s) | Nominal M cell-steps/s, A10 / A100 | A100 × real time |
|---|---:|---:|---:|---:|---:|
| Tuolumne | 25,462 | 91.45 / 91.69 | 79.80 / 80.19 | 21.9 / 25.1 | 1,077× |
| Kalamazoo | 48,124 | 7.19 / 7.52 | 6.70 / 7.22 | 55.5 / 59.5 | 249× |
| MIDG02 · rain | 507,853 | 186.13 / 189.16 | 81.67 / 85.83 | 23.6 / 53.7 | 25.2× |
| MIDG02 · flow | 507,853 | 13.53 / 16.53 | 9.40 / 13.35 | 324.3 / 466.7 | 162× |
| Galveston | 533,639 | 41.71 / 43.45 | 18.82 / 21.25 | 18.4 / 40.7 | 16.9× |
| Cummins | 1,511,766 | 35.96 / 44.69 | 14.27 / 25.64 | 25.2 / 63.5 | 23.4× |
| Guadalupe · 10 areas | 5,365,818 | 24.47 / 55.66 | 16.83 / 56.77 | 260.4 / 378.5 | 21.1× |

The two rain-on-grid comparisons share a dry start, zero warm-up and the same
window. Native HEC-RAS 7.0.2 wall / A100 wall and native loop / explicit solve
were **23.1× / 39.6×** for Cummins and **4.64× / 4.73×** for MIDG02 rain.
These ratios give timing context only. The explicit solver lacks infiltration
and [missed some prescribed rain on both plans](https://github.com/gpt-cmdr/floodproofs-preprints/blob/bb9d54880f0d7a447e9ce34fbdde58ebb8c058fc/papers/gpu-local-time-stepping-explicit-subgrid-2d/manuscript.md#55-context-hec-ras-702-timings-stage-by-stage).
The two papers report missed-rain fractions and the breach peak error from
archived diagnostics. The public CSVs lack those fields.

MIDG02 flow uses synthetic inflow without rain. Kalamazoo skipped the native ramp,
and Galveston started dry instead of using the native hotstart. The original
Guadalupe input was refused. Its replacement uses different forcing and advances
independent areas in sequence. Across the control and comparison sets, numerical
payloads matched bit for bit in **16/16 CPU–GPU** and **11/11 A10–A100** pairs.
These are reproducibility checks. The CPU set includes a shortened Cummins window.

### Reproduce the figures

Run `python scripts/generate_fast_unsteady_v070_figures.py DATA` in the RAS Commander
checkout, passing the [permanent data directory](https://github.com/gpt-cmdr/floodproofs/tree/475c7cb88d95f0af3c3d5818ae155b05cb5a842e/papers/multi_storm_ensemble_batched_engine/data)
as `DATA`. The script verifies the extracts and writes SVG, PNG and
[summary JSON](assets/fast-unsteady/v070-pareto.json). Rebuilding the charts
does not rerun the underlying simulations. The raw execution archives are unpublished.

## Research papers · FloodProofs portfolio {#unsteady-research-paper}

These four complementary working preprints are **not peer-reviewed** and **not for
regulatory use**. Each link fixes the manuscript to its merged revision.

| Preprint | What it examines | Revision |
|---|---|---|
| [Semi-implicit 2D subgrid diffusion-wave hydrodynamics on GPUs](https://github.com/gpt-cmdr/floodproofs-preprints/blob/b66e810b5387a386b59cc06773731c32b6adb467/papers/gpu-semi-implicit-2d-diffusion-wave/manuscript.md) | Aggregation multigrid, matrix reuse and limits of single-plan scaling | `b66e810b` |
| [Multi-storm flood ensembles on one GPU](https://github.com/gpt-cmdr/floodproofs/blob/475c7cb88d95f0af3c3d5818ae155b05cb5a842e/papers/multi_storm_ensemble_batched_engine/manuscript.md) | Campaign measurements, cost projections and the public benchmark extracts | `475c7cb8` |
| [Bit-reproducible local time stepping on a GPU](https://github.com/gpt-cmdr/floodproofs-preprints/blob/bb9d54880f0d7a447e9ce34fbdde58ebb8c058fc/papers/gpu-local-time-stepping-explicit-subgrid-2d/manuscript.md) | Explicit subgrid stepping, nominal work and device reproducibility | `bb9d5488` |
| [When matching water levels hide closed outlets](https://github.com/gpt-cmdr/floodproofs-preprints/blob/2f98321cb5a8243b6acaff56919c1608a1346d1a/papers/converged-2d-cpu-parity-and-boundary-qa/manuscript.md) | CPU convergence policy, stage checks and boundary-flow diagnostics | `2f98321c` |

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

## Supported and refused inputs {#unsteady-supported-inputs}

Run `fast-unsteady describe` to check the build and `fast-unsteady capabilities <plan HDF>`
to inspect the bundle. Some ungraded forms run with a warning. Use `--qualified-only`
to stop on those as well. A refusal (exit `3`) identifies the unsupported feature.
RAS Commander does not silently switch solvers.

| Input | v0.7.0 scope | Limits to check |
|---|---|---|
| 1D finite difference and finite volume | Qualified reaches, cross sections, junctions and river crossings. Finite difference includes supported pump curves, operation rules, ramps, weirs, culverts and encroachments. | Finite volume with 2D areas is refused. Crossing and boundary support depends on the solver. |
| 2D equations | Standalone DW, SWE-ELM and eligible single-area SWE-LIA. Mode 1 supports eligible VRAM-resident runs. | Check structure, startup and boundary combinations. Mixed equation sets and unsupported routes are refused. GPU SWE requires the `solver.gpu_swe` opt-in. |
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

### Historical thread scaling {#unsteady-thread-scaling}

??? info "Small-mesh workstation results · 0.1.1-exp only"
    This earlier test compared whole-process `fast-unsteady` time with the unsteady
    computation time recorded by HEC-RAS, which excludes startup and post-processing.
    It used a different release, solver policy and timing basis from the cloud study.

    ![Historical small-mesh thread scaling, speedup, efficiency and peak memory](assets/fast-unsteady/fast-unsteady-thread-scaling.png)

    See the [historical protocol](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/docs/benchmarks/2026-12-04-thread-scaling.md)
    and [underlying measurements](assets/fast-unsteady/fast-unsteady-thread-scaling.json).

## Installation {#unsteady-installation}

Download the appropriate [v0.7.0 archive](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/releases/tag/v0.7.0)
and keep the executable and runtime files together. Pass `rust_executable=` or put the
folder on `PATH`. Use the standard build for HEC-RAS 7.0 plans and 6.6 DW, and the
`hecras66` build for 6.6 SWE-ELM. Check `fast-unsteady describe` for the compiled
solvers. Mode 1 GPU runs need a CUDA-enabled build and the matching device plugin.
See the [release build instructions](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/README.md)
for platform and solver details.
