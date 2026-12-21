---
title: Experimental Rust Unsteady Engine (fast-unsteady)
description: Opt-in experimental Rust unsteady-flow solver engine (ras-commander-fast-unsteady 0.3.0-exp) with linear-scaling GPU AMG, 0.3.0-exp CPU/GPU benchmarks, and a built-in native-vs-Rust L1/L2/L3 comparison harness for research and non-regulatory use.
social_image: assets/ras-commander-fast-unsteady_social.png
social_image_alt: "RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)"
---
<a id="unsteady-engine"></a>

# Experimental Unsteady Engine (fast-unsteady)

<p align="center"><img src="../assets/ras-commander-fast-unsteady_logo.svg" alt="RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    `fast-unsteady` (`ras-commander-fast-unsteady`) is an **experimental, opt-in** Rust
    unsteady-flow engine. It is not HEC-RAS, is independent of HEC/USACE, and is **not for
    regulatory use** (including FEMA flood studies, permitting, or certification). Native HEC-RAS
    (`engine="native"`) stays the default unsteady solver. Opt in per call only, and run the
    built-in native-vs-Rust comparison harness (`RasValidate.compare_engines()` /
    `harness/compare.py`) to grade each plan (**L1**, **L2**, **L3**, or **not at parity /
    refused**) so you can decide whether its outputs are useful for your **research and
    non-regulatory** work.

`fast-unsteady` (**0.3.0-exp**) reads the pre-solve bundle that HEC-RAS 7.0.2 preprocessing writes
and writes a `Results/Unsteady` tree in the plan HDF layout, so RAS Commander's `Hdf*` readers open
it like a native run. It routes each plan by its content: 1D finite difference (including pump
curves/rules/ramps, inline culverts and ungated weirs, and encroachments in qualified forms), 1D
finite volume, 2D diffusion wave (including graded Green-Ampt with dry spells, constant ET with
deficit-and-constant, and curve-number restarts), 2D SWE-ELM, 2D SWE-LIA (one-area structure-free
plans with flow and stage boundaries), and a 1D finite-difference reach coupled to one 2D
diffusion-wave area (lateral weirs plus one sluice-gate or circular-culvert group). A plan with
any unsupported feature is **refused before any output is written** (exit code 3).

## Native vs. fast-unsteady comparison harness (L1, L2, L3, or other) {#unsteady-comparison-harness}

Every `fast-unsteady` release ships with a parity comparison harness (`harness/compare.py`), which
RAS Commander wraps in `RasValidate.compare_engines()`. It executes **native HEC-RAS** and
**`fast-unsteady`** on independent copies of your project, compares every dataset and non-volatile
summary attribute under `Results/Unsteady`, and grades the run so engineers can judge fitness for
research and non-regulatory work:

| Grade | Criterion |
|---|---|
| **L1** (exact) | Every compared result dataset is byte-for-byte identical (matching shape and dtype) and every non-volatile `Results/Unsteady/Summary` attribute matches one-core native HEC-RAS. |
| **L2** (engineering) | Max absolute water-surface difference `<= 0.01 ft`, flow series within `flow_rel_tol` (default `0.001`) of peak native flow, volume-accounting error within tolerance, and wet/dry agreement (with the [argmin-threshold rule](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/docs/argmin-threshold-rule.md) for 2D `Min`/`Max Water Surface` tie cells). |
| **L3** (statistical) | Opt-in (`check_l3=True`): when L1 and L2 do not pass, compares dataset error distributions against a same-core native HEC-RAS repeat noise floor. |
| **Other** (`not_at_parity` / `refused`) | Either differences exceed L1/L2/L3 bounds (retaining per-dataset worst deltas and timings in `report.md` and `report.json`) or the scope guard refused an unsupported feature with a named key before writing output. |

See [Compare a plan with the Rust unsteady engine](user-guide/plan-execution.md#compare-a-plan-with-the-rust-unsteady-engine)
for complete Python examples, omitted-output handling, and report interpretation, and the
[Fast-Unsteady Developer Docs](https://rascommander.info/fastunsteady/) for solver routes,
rulesets, GPU/CPU benchmarks, and known gaps.

## Research paper: linear scaling with HEC-RAS 6.x/7.x implicit continuity {#unsteady-research-paper}

The solver architecture and scaling model behind `fast-unsteady`'s GPU diffusion-wave engine are
documented in the FloodProofs working preprint:

> **[Semi-Implicit 2D Subgrid Diffusion-Wave Hydrodynamics on GPUs: Unscaled Aggregation AMG, Two-Tier Casulli Matrix Reuse, and Formally Checked Exact-Arithmetic Model Properties](https://floodproofs.com/papers/gpu-semi-implicit-2d-diffusion-wave)**
> — William M. Katzenmeyer, P.E., C.F.M. (CLB Engineering Corporation, 2026-12-12, working preprint; not journal peer-reviewed and not for regulatory use).

Why this matters for large regional 2D models:

- **Explicit GPU solvers scale linearly, but break solver continuity.** Explicit finite-volume GPU
  codes achieve O(N) scaling with mesh size, yet are bound by global explicit CFL stability steps
  and solve a different discrete formulation whose outputs diverge from HEC-RAS 6.x/7.x baselines.
- **Traditional semi-implicit direct solvers preserve continuity, but scale superlinearly.**
  Standard HEC-RAS semi-implicit Casulli subgrid runs permit large timesteps on irregular meshes,
  but sparse direct Cholesky/PARDISO factorization incurs superlinear fill-in and solve cost on
  large 200k–1M+ cell meshes.
- **`fast-unsteady` combines linear O(N) mesh scaling with HEC-RAS 6.x/7.x implicit continuity.**
  By pairing **unscaled double-pairwise aggregation algebraic multigrid (AMG)** with **two-tier
  Casulli matrix reuse** and **VRAM-resident 2D diffusion-wave kernels**, `fast-unsteady` avoids
  repeated sparse direct refactorization. Its work scales **linearly with mesh size like explicit
  GPU methods** while **maintaining computational continuity with the semi-implicit solver
  solutions from the HEC-RAS 6.x/7.x solver series** (targeting L2 stage parity ≤ 0.01 ft
  on qualifying 2D diffusion-wave plans, with exact-arithmetic model properties checked by 207
  Lean 4 theorems).

As the preprint emphasizes, large-mesh speedups do not substitute for project-level validation:
validate the exact solver configuration you intend to use before relying on outputs for research
or non-regulatory work. `RasValidate.compare_engines()` invokes `compute_plan(engine="rust")` with
the default oneMKL solver; to grade a non-default `--solver faer` or GPU (`--solver gpu-amg`,
`--solver gpu-amg-vram`) run, run `fast-unsteady solve` with those exact flags and pass the
native one-core HDF and candidate HDF directly to
`harness/compare.py --baseline <native.p##.hdf> --candidate <rust.p##.hdf> --out-dir <dir>`.

## Benchmarks and evidence (0.3.0-exp) {#unsteady-benchmarks}

The latest production experimental release, **`0.3.0-exp`** (2026-12-21), delivers faster CPU
direct solves (improved nested-dissection ordering for `faer`, path refactorization, and
thread-invariant parallel non-solver loops), faster VRAM-resident GPU diffusion wave (now also
supporting multi-area, storage-pool, two-mesh-link, outlet-free same-mesh fixed-step, Prior WS,
and restart plans), experimental opt-in VRAM-resident GPU SWE-ELM/SWE-LIA, and batched multi-GPU
storm ensembles (`solve-ensemble`).

### Large 2D diffusion-wave meshes (0.3.0-exp vs. 0.2.0-exp vs. HEC-RAS 7.0.2)

Measured on the same anonymous benchmark watersheds, simulation windows, and hardware as
`0.2.0-exp`, graded against one-core HEC-RAS 7.0.2 of the same window (one or two runs per
entry; native 8-core exclusive node vs. GTX 1660 Ti 6 GB for GPU runs):

| Plan | Configuration | 0.3.0-exp wall | × HEC-RAS 1c / 8c | 0.2.0-exp wall | Native HEC-RAS 1c / 8c | WSE envelope vs. HEC-RAS |
|---|---|---:|---:|---:|---:|---:|
| 980k cells, 3 h (628 steps) | `--solver faer --threads 8` (CPU) | **372.8 s** | **11.9× / 2.83×** | 646.6 s | 4,422.4 s / 1,056.1 s | 0.014 ft (not L2) |
| 980k cells, 3 h (628 steps) | `--solver gpu-amg-vram`, GTX 1660 Ti (opt-in) | **185.3 s** | **23.9× / 5.70×** | 195.9 s | 4,422.4 s / 1,056.1 s | 0.015 ft env / 0.590 ft max series (0.029 ft vs. CPU; not L2) |
| 292k cells, 6 h (480 steps) | `--solver faer --threads 8` (CPU) | **45.8 s** | **5.41× / 1.88×** | 71.4 s | 248.0 s / 86.0 s | 0.0007 ft |
| 292k cells, 6 h (480 steps) | `--solver gpu-amg-vram`, GTX 1660 Ti (opt-in) | **34.8 s** | **7.13× / 2.47×** | 40.4 s | 248.0 s / 86.0 s | 0.0006 ft env / 0.0012 ft max series |

These two rows compare **different anonymous watersheds and simulation windows** (292k cells / 480
steps vs. 980k cells / 628 steps), so they report measured end-to-end speedups rather than a
controlled single-watershed mesh-refinement sweep. On the 292k-cell plan, `gpu-amg-vram` reaches
**7.13×** 1-core / **2.47×** 8-core HEC-RAS within `0.0012 ft` max WSE (`0.0006 ft` envelope); on
the 980k-cell plan it reaches **23.9×** 1-core / **5.70×** 8-core HEC-RAS with a `0.015 ft` WSE
envelope (`0.029 ft` envelope vs. CPU `faer` 8c, and `0.590 ft` largest instantaneous WSE delta
at isolated cycling cells — **not at L2 parity**; see
[docs/gpu-dw-vram.md](https://rascommander.info/fastunsteady/gpu-dw-vram/)). For the
architectural complexity analysis and per-phase solver breakdowns behind linear `O(N)` scaling,
see the [FloodProofs preprint](https://floodproofs.com/papers/gpu-semi-implicit-2d-diffusion-wave)
and the engine's [GPU benchmark reports](https://rascommander.info/fastunsteady/benchmarks/2026-12-17-gpu-wave5/).

### VRAM-resident GPU SWE-ELM / SWE-LIA (0.3.0-exp, opt-in)

Single-area 2D SWE-ELM and SWE-LIA plans can step in VRAM via
`--solver gpu-amg-vram --allow-unqualified-feature solver.gpu_swe` (median of 3 runs on one node:
8-core Intel i9-11900K `--solver mkl --threads 8` vs. GTX 1660 Ti; see
[GPU SWE-ELM/SWE-LIA docs](https://rascommander.info/fastunsteady/gpu-swe-vram/)):

| Plan | Cells | 8-core CPU (s) | GPU (s) | GPU speedup | Parity note |
|---|---:|---:|---:|---:|---|
| OB-Ref SWE-ELM with rain, first 0.5 h (released build) | 252,000 | 122.30 | **20.86** | **5.86×** | No native run yet (ungraded); 0.0022 ft max WSE envelope vs. 8-core CPU |
| BaldEagle p19, breach disabled, 72 h | 4,026 | 81.70 | **75.97** | **1.08×** | **L2** vs. HEC-RAS 7.0.2 (0.0066 ft max WSE, 0 wet/dry) |
| Chippewa SWE-LIA / SWE-ELM (fixed 20 s / Courant) | 433 | 0.41 / 0.62 | 1.22 / 1.68 | 0.34× / 0.37× | **L2** vs. HEC-RAS 7.0.2 (433-cell Chippewa plans stay faster on CPU) |

### Concurrent & multi-GPU storm ensembles (`solve-ensemble`, 0.3.0-exp)

`fast-unsteady solve-ensemble` shares one host copy of the plan and reference-counted static mesh
arrays per CUDA device. On one card (GTX 1660 Ti 6 GB, 8 host CPUs; see
[GPU DW VRAM docs](https://rascommander.info/fastunsteady/gpu-dw-vram/)), every concurrent storm
is **bitwise identical** to running that storm alone. Spreading storms across several cards
(`--gpu-devices auto`) is implemented and unit-tested with simulated devices, but has not yet been
tested or timed on real multi-card hardware:

| Mesh, window | Concurrent storms | Throughput (storms/h) | Device VRAM | Host RSS (shared plan) | Parity vs. solo run |
|---|---:|---:|---:|---:|---|
| 292k cells, 6 h | 1 (34.8 s) | 103.5 | 988 MiB | 2,318 MiB | Bitwise identical |
| 292k cells, 6 h | 4 (92.3 s) | **156.1** | 2,050 MiB | 3,147 MiB | 4/4 bitwise identical |
| 292k cells, 6 h | 8 | 150.6 | 3,358 MiB | 4,580 MiB | 8/8 bitwise identical |
| 980k cells, 3 h | 1 (185.3 s) | 19.4 | 2,018 MiB | 4,215 MiB | Bitwise identical |
| 980k cells, 3 h | 4 | **21.5** | 4,874 MiB | 7,254 MiB | 4/4 bitwise identical |

### Qualified parity record and platforms

- **Parity.** The qualified plan classes are listed in the engine repository's
  [equivalence record](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/equivalence/evidence.json).
  With the default oneMKL solver, most qualified 1D FD, 1D FV, 2D diffusion-wave, and 2D SWE-ELM
  plans reproduce one-core HEC-RAS 7.0.2 results bit for bit (**L1**), and qualified 2D SWE-LIA,
  new 0.3.0-exp 1D structure, 2D hydrology, and 1D→2D lateral culvert/gate fixtures reach **L2**.
  The opt-in `faer` solver reaches L1 or L2 on qualified diffusion-wave and select FV plans, and
  is not qualified on every SWE-ELM or river-crossing plan. Large regional meshes and opt-in GPU
  runs above are **benchmarks, not qualified parity rows** — validate any model with the exact
  solver configuration you plan to use (use `RasValidate.compare_engines()` for the default oneMKL
  solver, or run `fast-unsteady solve --solver ...` and grade its HDF directly against one-core
  native HEC-RAS with `harness/compare.py --baseline ... --candidate ... --out-dir ...` for
  `faer` and GPU runs) before relying on it.
- **Platforms & release builds.** Windows x86-64 is the qualified platform (standard oneMKL 2026.1
  archive for HEC-RAS 7.0 and 6.6 DW, plus a dedicated `hecras66` oneMKL 2021.3 archive for 6.6
  SWE-ELM). Linux archives are also published (experimental). The opt-in CUDA GPU solvers
  (`--solver gpu-amg`, `gpu-amg-vram`) require a build with `--features gpu-amg` and the
  separately built CUDA plugin; the shipped CPU archives refuse GPU flags cleanly without silent
  fallback.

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

The engine refuses any plan feature it does not reproduce, **before any output is written**:
`fast-unsteady capabilities <plan HDF>` lists every feature with a stable key, and a refused plan
exits with code 3. RAS Commander reports the refusal and does not fall back to HEC-RAS. The policy
is default-deny: an unrecognised plan, event or geometry group is refused.

A supported plan can also request outputs the engine does not produce: the DSS output file,
restart files outside the qualified 1D form, detailed or computation-level output, and additional
HDF result variables. The engine still solves the plan and writes the results HDF, exits with code
4, and lists each omitted output in `<results HDF>.omitted_outputs.json`. RAS Commander reads that
record on every run and logs each entry. A run succeeds only when every listed output, and every
family the engine could not check, is named in `rust_accept_omitted_outputs`; RAS Commander produces
none of them for a Rust run.

The table below summarizes the baseline `0.1.1-exp` scope guard; **`0.3.0-exp`** additionally
admits by default (on graded forms) 2D SWE-LIA, 1D pump rules/ramps, inline ungated weirs and
culverts, encroachments, slice limits, graded 2D hydrology (Green-Ampt with dry spells on
fixed-step DW/SWE-ELM with gridded rain, constant ET beside deficit-and-constant, curve-number
restarts on fixed-step DW), and one sluice-gate or circular-culvert group beside a 1D→2D lateral
weir (one reach, one area), plus opt-in `plan.breach` and GPU paths. Always run
`fast-unsteady capabilities <plan HDF>` and check
[docs/known-gaps.md](https://rascommander.info/fastunsteady/known-gaps/) for the authoritative
`0.3.0-exp` scope guard on a given plan.

| Input | Baseline status (0.1.1-exp; see note above for 0.3.0-exp additions) | Scope-guard behaviour |
|---|---|---|
| 1D cross sections and junctions, finite difference | **Supported** for the qualified plan classes (31 HEC example plans and 12 USGS ScienceBase plans, L1) | `plan.1d_finite_difference`, `geometry.cross_sections`, `geometry.junctions` |
| 1D finite volume | **Supported**: river reaches, junctions, rated river crossings (oneMKL), a level-pool lateral weir | `plan.1d_finite_volume`; FV with 2D areas refused (`plan.2d_with_fv1d`) |
| 1D methods and options outside the qualified set (theta, windows, friction-slope methods, warm-up output) | **Refused** | `plan.1d_methodology`, `plan.theta`, `plan.window`, `plan.friction_slope_method`, `plan.hdf_write_warmup` |
| 2D diffusion wave | **Supported**: one 2D area; or two areas joined only by the qualified SA/2D Dam connection | `engine.2d_diffusion_wave`; others `geometry.2d_multiple_areas`, `route.model_rejected` |
| 2D SWE-ELM | **Supported** in 2D-only plans (one area, structure-free or level-pool) | `engine.2d_swe_elm`; with 1D reaches `plan.2d_equation_set` |
| 2D SWE-EM and other or mixed equation sets | **Refused** | `plan.2d_equation_set` |
| 2D mesh authoring (breaklines, refinement regions) | **Supported**: the preprocessed mesh already contains them | handled by the 2D path (`geometry.2d_mesh_authoring`) |
| 2D time step | Fixed step **supported**; Courant-adaptive step **refused** | `plan.2d_adaptive_time_step` |
| 2D matrix solver | PARDISO **supported**; iterative solvers **refused** | `plan.2d_matrix_solver` |
| 1D–2D coupling | **Supported**: one finite-difference reach to one diffusion-wave area through the qualified lateral-weir form | `structure.lateral_to_2d` for other forms or active breach |
| Storage areas | **Supported** in qualified 1D forms (storage-area connections, lateral and gated pools) and the 2D level-pool form | `geometry.storage_areas`, `structure.storage_*` for other forms |
| SA/2D connections | Only the qualified Dam form between two diffusion-wave areas **supported**; same-mesh connections (levees, dams inside one area) **refused** | `geometry.sa_2d_connections`, `route.model_rejected` |
| Inline structures (weirs, gates, elevation-controlled and overflow gates) | **Supported** in qualified 1D forms | `geometry.inline_structure`, `structure.*` for other forms |
| Lateral structures (weirs, culverts, gates) | **Supported** in qualified 1D forms; to 2D only the qualified lateral weir | `structure.lateral_*`, `structure.lateral_to_2d` |
| Bridges and culverts | **Supported** in 1D (finite difference, and finite-volume river crossings) using the preprocessed rating tables; 2D bridges and culverts **refused** | `geometry.structures`, `geometry.river_crossings`, `route.model_rejected` |
| Pump stations | **Supported** in qualified 1D forms | `geometry.pump_station` |
| Pipe networks | **Refused** (out of scope) | `geometry.pipe_networks` |
| Rain-on-grid and precipitation (gridded meteorology, precipitation hydrographs) | **Refused**; not yet qualified | `event.meteorology`; `bc.unsupported_type` (Precipitation Hydrographs) |
| Infiltration and percent impervious | **Refused** | `geometry.2d_infiltration` |
| Dam and levee breach | **Refused** when active; plans with breach data disabled may run | `plan.breach` |
| Boundary conditions | Flow and stage hydrographs and normal depth **supported** (1D and 2D); rating curves and lateral and uniform lateral inflow hydrographs **supported** on 1D finite-difference plans; internal stage and flow, gate openings, elevation-controlled gates, navigation dams and rule operations **supported** in qualified 1D forms; other types and forms **refused** | `bc.*`, `bc.unsupported_type` |
| Initial conditions | Computed startup **supported** (fast-unsteady computes it); 1D restart files **supported** in qualified forms; 2D IC points and other startup modes **refused** | `ic.computed`, `ic.restart_file`, `ic.2d_startup_mode`, `geometry.2d_ic_points`, `ic.*` |
| 2D ineffective flow areas | **Refused** | `geometry.2d_ineffective_areas` |
| 2D reference lines and points | **Refused** | `geometry.2d_reference_output` |
| Units | US Customary **supported**; SI **refused** | `units.other` |
| Sediment, water quality and other unrecognised groups | **Refused** (default-deny) | `*.unknown_group` |
| Model size | No coded limit; qualified up to 5,391 cells | — |

### eBFE models (assessment, 2026-12-04)

None of the FEMA eBFE anchor models used by the other engines runs in 0.1.1-exp. Every one
applies rainfall to the 2D area:

| Model | Cells | Engine | Refused for |
|---|---:|---|---|
| Cummins2D (12090301) | 1,511,766 | 2D DW | gridded rainfall (`event.meteorology`); adaptive time step |
| LBSG_505 (12070205) | 291,423 | 2D DW | precipitation hydrograph; reference lines; infiltration layer (association to be confirmed) |
| LBSG_504 (12070205) | 403,801 | 2D DW | precipitation hydrograph; reference lines; infiltration layer (association to be confirmed) |
| DMF3 (12050004) | 440,086 | 2D DW | gridded rainfall; adaptive time step; same-mesh SA/2D connection; reference lines |
| DMF2 (12050004) | 460,815 | 2D DW | gridded rainfall; adaptive time step; four same-mesh SA/2D connections |
| Upper Guadalupe 3 (12100201) | 292,677 | 2D DW | gridded rainfall; adaptive time step; reference lines |
| Tickfaw (08070203) | about 510,000 | 2D DW | precipitation hydrograph; four same-mesh SA/2D connections |
| Lake Maurepas (08070204) | 593,581 | 2D DW | precipitation hydrograph |

Rain-on-grid support (precipitation hydrographs, then gridded rainfall), the Courant-adaptive
time step and same-mesh connections are the gaps that matter for eBFE models.

<a id="unsteady-thread-scaling"></a>

### Thread scaling and peak memory (qualified parity cases)

Measured in one quiet-host session on an 8-core Windows 11 workstation (Intel Xeon W-1370P, 24 GB
RAM): fast-unsteady 0.1.1-exp at `--threads` 1, 2, 4, 6 and 8 with `--solver mkl` (default) and
`--solver faer`, against HEC-RAS 7.0.2 unsteady computation run through `RasCmdr.compute_plan` at its
default core setting (All Available) and at matched core counts. Medians of `n = 5` interleaved runs
after a discarded warm-up. **These are small cases** (12 cross sections to 5,391 cells), and
**`--threads` acts only on SWE-ELM**; the other routes run one worker.

![fast-unsteady 0.1.1-exp thread scaling, speedup over HEC-RAS 7.0.2, parallel efficiency and peak memory on the qualified parity cases](assets/fast-unsteady/fast-unsteady-thread-scaling.png)

*fast-unsteady time is the whole `solve` process (read the bundle, run, write the HDF). HEC-RAS time
is the "Unsteady Flow Computations" time HEC-RAS records, which excludes its start-up,
preprocessing and post-processing. Memory: kernel `PeakWorkingSetSize` for fast-unsteady, the
Ras.exe process-tree peak for HEC-RAS.*

| Case | Engine | Size | HEC-RAS unsteady, 1 core / default | fast-unsteady mkl | fast-unsteady faer | Peak memory, fast-unsteady mkl / HEC-RAS |
|---|---|---|---:|---:|---:|---:|
| JunctionHydraulics p04 | 1D FD | 12 XS | 0.44 / 0.38 s | 0.025 s | — | 9 / 292 MiB |
| Canal p01 | 1D FD | 775 XS | 3.70 / 3.84 s | 0.40 s | — | 133 / 722 MiB |
| MixedFlow p02 | 1D FV | 153 XS | 7.72 / 30.23 s | 3.77 s | — | 26 / 295 MiB |
| Chippewa p02 | 2D DW | 354 cells | 12.73 / 34.69 s | 10.30 s | 3.00 s | 38 / 271 MiB |
| Chippewa p02 | 2D SWE-ELM | 354 cells | 21.09 / 54.36 s | 16.66 s | 7.93 s | 48 / 273 MiB |
| BaldEagle p19 | 2D DW | 3,439 cells | 73.94 / 62.05 s | 62.15 s | 20.55 s | 150 / 427 MiB |
| BaldEagle p19 | 2D SWE-ELM | 3,439 cells | 142.41 / 151.27 s | 110.96 s | 53.80 s | 122 / 434 MiB |
| BaldEagle p18 (2 areas) | 2D DW | 4,425 cells | 95.11 / 98.41 s | 81.55 s | 27.02 s | 226 / 445 MiB |
| Muncie p03 | 1D FD + 2D DW | 5,391 cells + 61 XS | 31.50 / 23.88 s | 27.19 s | 12.69 s | 190 / 475 MiB |

- **Speed.** 1D plans solve 2–15× faster than HEC-RAS's recorded unsteady time (at its best
  measured core count and at its default). 2D plans run at 0.6–3.4× HEC-RAS speed with oneMKL and
  1.3–11.6× with faer, depending on HEC-RAS's core setting.
- **Threads.** On both SWE-ELM plans, every `--threads` value above 1 was slower than one thread,
  with both solvers (1.1–1.9× slower at 2 threads; 6–10% parallel efficiency at 8). Results were
  bitwise identical at every thread count, and peak memory did not change.
- **Recommended setting: one thread** (the CLI default, which `compute_plan(engine="rust")` uses).
  Keep `--threads` for experiments; larger SWE-ELM meshes are not yet qualified or measured.
- **HEC-RAS cores.** HEC-RAS's default (All Available) was slower than one core on Chippewa and
  MixedFlow, and its multi-core results differ from its one-core results (up to 0.136 ft WSE on
  Chippewa SWE-ELM). Validate engines at one core, as `RasValidate.compare_engines(num_cores=1)` does.
- **Correctness.** Every fast-unsteady configuration kept its qualified level against the one-core
  HEC-RAS reference (110 comparisons, including thread invariance and run-to-run repeatability).

The full protocol, per-step times, spreads and every configuration are in the engine repository's
[thread-scaling benchmark](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/docs/benchmarks/2026-12-04-thread-scaling.md).

## Installation {#unsteady-installation}

Download the platform archive from the
[GitHub Releases](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/releases): each archive
holds `fast-unsteady` and the oneMKL runtime it needs (use the standard oneMKL 2026.1 archive for
HEC-RAS 7.0 plans and 6.6 diffusion-wave plans, or the `hecras66` oneMKL 2021.3 archive for 6.6
SWE-ELM plans). Keep the files together in one folder and pass the executable as `rust_executable=`
(or put the folder on `PATH`). A pure-Rust build (`faer` only, no oneMKL) can also be built from
source:

```powershell
cargo build --release -p ras-commander-fast-unsteady-cli --features faer
```
