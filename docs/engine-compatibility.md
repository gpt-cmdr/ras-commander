---
title: Native Engine Compatibility
description: Which HEC-RAS plan stages and model features RAS Commander's native Rust engines (fast-mesh, fast-preprocess, fast-precompute, and fast-unsteady) support, refuse or have not yet qualified, and which models each engine was benchmarked on.
---
# Native engine compatibility

Four of RAS Commander's native Rust engines each replace one stage of HEC-RAS
plan computation, and each one refuses inputs it does not reproduce. This page shows
which stage each engine covers, which model features each engine supports, and
which models each engine was benchmarked on. **HEC-RAS stays the default for every
stage** — all four engines are strictly **opt-in**, and `fast-preprocess`,
`fast-precompute`, and `fast-unsteady` are **experimental and not for regulatory use**.
The engines are independent open-source projects; they are not HEC software and are
not endorsed by HEC.

Each engine's own page is the authority for its scope. This page summarizes
them; where a cell here and an engine page disagree, the engine page and the
engine's scope guard decide.

For the parity result each engine records on every published model it was
compared on, see [Engine Parity by Model](engine-parity.md).

| Engine | Stage | Release and status | HEC-RAS version it reproduces | Details |
|---|---|---|---|---|
| fast-mesh | 2D mesh generation | 0.1.0, released, opt-in | 7.0.1 (`hec701-exact`); RAS2025 build 0.1.0.5048 mesher (`ras2025-exact`) | [Mesh engine](native-mesh-engine.md) |
| fast-preprocess | Geometry preprocessing | 0.2.0, **experimental, opt-in** (not for regulatory use) | 7.0.1 and 7.0.2 for 2D / mixed SA+2D areas; 7.0.2 only for 1D geometry, structures, mixed 1D/2D lateral weirs, pipe networks, and `build-hdf`; the `compute_plan` hook is qualified for 7.0.2 only | [Experimental geometry preprocessing](user-guide/experimental-rust-geometry-preprocessing.md) |
| fast-precompute | Plan pre-compute | 0.1.0, **experimental, opt-in** (not for regulatory use) | 7.0.2 (plus 7.0.1 regression cases); profile- and input-fingerprinted fail-closed CLI | [Plan pre-compute engine](native-precompute-engine.md) |
| fast-unsteady | Unsteady solve | 0.3.0-exp, **experimental, opt-in** (not for regulatory use) | 7.0.2 (standard oneMKL 2026.1 build) and 6.6 (DW / dedicated oneMKL 2021.3 archive for 6.6 SWE-ELM) | [Unsteady engine](native-unsteady-engine.md) |
| taudem-fast | Terrain analysis (outside the plan pipeline) | 0.1.2 on PyPI and crates.io (`taudem-fast>=0.1.1,<0.2` installed with RAS Commander on Windows x64 and Linux x86_64); GPL-3.0 | Reproduces C++ TauDEM, not HEC-RAS | [RasTauDem](api/terrain.md#rastaudem) |

## Plan pipeline

HEC-RAS computes an unsteady plan in stages. The diagram shows each stage, the
opt-in native engine that can replace it, and what still comes from HEC-RAS.

```text
 HEC-RAS stage                                  Native engine (opt-in)                  Default
 ---------------------------------------------  --------------------------------------  -------
 0. 2D mesh                                     fast-mesh 0.1.0                         HEC-RAS
    cell centres, faces, the 15 mesh tables     GeomMeshEngine.build_mesh(
    of each 2D area in the geometry HDF           engine="fast-mesh" | "auto")
                     |
                     v
 1. Geometry preprocessing                      fast-preprocess 0.2.0 (experimental)    HEC-RAS
    2D/SA+2D face & cell property tables,       GeomPreprocessor.run_geometry_
    Manning's n & classification layers, 1D       preprocessor(engine="rust" | "auto")
    XS/structure tables, pipes, `build-hdf`     RasCmdr.compute_plan(
                                                  preprocess_engine="rust" | "auto")
                                                GeomPreprocessor.validate_rust_equivalence()
                     |
                     v
 2. Plan pre-compute                            fast-precompute 0.1.0 (experimental)    HEC-RAS
    ("Completing Geometry, Flow and Plan")      fast-precompute capabilities / build    (7.0.2 for
    writes the pre-solve bundle:                (standalone fingerprinted CLI;          fast-unsteady)
    <project>.p##.tmp.hdf + .b## + .x##          no automatic RasCmdr hook yet)
                     |
                     v
 3. Unsteady solve (RasUnsteady)                fast-unsteady 0.3.0-exp (experimental)  HEC-RAS
    initial conditions, time stepping,          RasCmdr.compute_plan(engine="rust")
    results in the plan HDF                     RasValidate.compare_engines()
                                                  -> grades L1, L2, L3, or other
```

Reading the diagram:

- **Each engine replaces one stage and reads the previous stage's output.**
  `fast-preprocess` writes its tables into the geometry HDF that HEC-RAS (or `fast-precompute` on
  its seven measured plans) then uses; it takes the mesh from that geometry HDF and does not build
  one. `fast-precompute` builds the Stage 2 pre-solve bundle (`.pNN.tmp.hdf`, `.bNN`, `.xGG`) for
  qualified fingerprinted plans. `fast-unsteady` reads the Stage 2 bundle and computes its own
  initial conditions and time steps.
- **"Pre-compute" is stage 2, a separate stage.** It is often used loosely for
  everything before the solve (stages 1 and 2). Stage 1 is covered by `fast-preprocess` (0.2.0)
  and Stage 2 by `fast-precompute` (0.1.0, experimental, opt-in CLI: 90 of 92 stock HEC-RAS 7.0.2
  example plans pass, 11 of 11 BaldEagle one-core plans equivalent on Windows, plus Klawitter,
  USGS, and FEMA eBFE Amite WA2/WA3 evidence; refuses unqualified/modified inputs with exit code 3).
  Elsewhere in these docs, "precompute" also names the Wine/Linux `hec-ras-wine-precompute`
  runtime images, which run HEC-RAS itself.
- **What comes from HEC-RAS today.** `compute_plan(engine="rust")` runs native
  HEC-RAS 7.0.2 for stages 1 and 2 on a copy of the project and then `fast-unsteady`, so HEC-RAS
  7.0.2 is required. Chaining `fast-preprocess` → `fast-precompute` → `fast-unsteady` is not
  wired automatically in `compute_plan` and is outside `fast-unsteady`'s qualification. An input
  an engine refuses is computed by HEC-RAS instead: `fast-preprocess`'s `"auto"` mode falls back
  to native preprocessing on a refusal; `fast-mesh`'s `"auto"` mode uses HEC-RAS unless the
  project holds a valid approval; and `fast-precompute` and `fast-unsteady` do not fall back, so
  rerun a refused plan with official HEC-RAS.
- **Built-in comparison harnesses for research and non-regulatory decisions.** Do not rely on
  published test-model parity to assume parity on your own model. Run
  `GeomPreprocessor.validate_rust_equivalence()` for Stage 1 and `RasValidate.compare_engines()`
  (wrapping `fast-unsteady`'s `harness/compare.py`, grading **L1**, **L2**, **L3**, or
  `not_at_parity` / `refused`) for Stage 3 so the responsible engineer can inspect the exact grade
  and dataset deltas before deciding whether outputs fit research or non-regulatory work.
- **Outside the pipeline.** taudem-fast (`RasTauDem`) delineates streams and
  catchments from a DEM; it is not part of HEC-RAS plan computation. The HDF,
  Mapping and DSS engines read and write results and data around the pipeline;
  see [Native Rust Engines](native-engine.md).

## Feature matrix

Each cell uses one of these values, with a short qualifier:

| Value | Meaning |
|---|---|
| **Supported** | The engine's documentation or scope guard lists the feature as qualified, in the forms named. |
| **Refused** | The engine's scope guard rejects the input before writing anything. Use HEC-RAS. |
| **Not yet qualified** | The engine accepts the feature or passes it through, but no qualified model covers it. |
| **Not applicable** | The feature is not an input to this stage. |
| **Not documented** | The engine's documentation does not say. Do not assume support. |

Qualified HEC-RAS versions: fast-mesh 7.0.1; fast-preprocess 7.0.1 and 7.0.2
(2D / SA+2D), 7.0.2 (1D, structures, mixed 1D/2D lateral weirs, pipe networks,
`build-hdf`); fast-precompute 7.0.2 (plus 7.0.1 regression cases; profile- and
input-fingerprinted); fast-unsteady 7.0.2 (and 6.6 DW / dedicated 6.6 SWE-ELM
archive). Because `fast-precompute 0.1.0` admits only fingerprinted qualified
profiles rather than arbitrary geometries, its per-plan scope is summarized in
[Plan pre-compute engine](native-precompute-engine.md) and its
[equivalence record](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md).

| HEC-RAS feature | fast-mesh 0.1.0 | fast-preprocess 0.2.0 (experimental) | fast-unsteady 0.3.0-exp (experimental) |
|---|---|---|---|
| 2D mesh generation (perimeter, breaklines, refinement regions) | **Supported**: 32 of 34 corpus areas match all 15 mesh tables from stored seeds; refinement regions are read from the geometry HDF and shape generated seeds only | **Not applicable**: uses the mesh in the geometry HDF; generate it natively | **Not applicable**: uses the preprocessed mesh in the bundle |
| 1D cross sections, reaches and junctions | **Not applicable**: meshes 2D areas only (Muncie g02, with a 1D reach, matches 15/15) | **Supported** in 1D-only 7.0.2 geometry; **Refused** in mixed 1D/2D geometry, and for lidded cross sections and pilot channels | **Supported**: 1D finite difference and finite volume, qualified plan classes |
| 2D areas, diffusion wave and SWE | **Supported**: the mesh does not depend on the equation set | **Supported**: 2D property tables for 7.0.1 and 7.0.2 | **Supported**: diffusion wave (one area, or two joined by the qualified SA/2D Dam connection), SWE-ELM (2D-only), and SWE-LIA (one-area structure-free with flow/stage BCs); SWE-EM, mixed equation sets, and unqualified Courant/multi-area forms **Refused** (see `known-gaps.md`) |
| Storage areas | **Not applicable**: not meshed (BaldEagle g01, with a storage area, matches 15/15) | **Supported** in 1D-only 7.0.2 geometry with cross sections; **Refused** otherwise | **Supported** in qualified 1D forms and the 2D level-pool form; multi-pool 1D networks opt-in (`geometry.pool_network`); other forms **Refused** |
| SA/2D and 2D/2D connections | **Supported**: connection centrelines are enforced (eBFE DMF2 and DMF3 match 15/15 with `--source-hdf`) | 2D/2D connections (weir and bridge-opening modes) **Supported**; SA/2D connections **Refused**; SA/SA connections **Supported** in 1D-only 7.0.2 geometry without a rating family | Qualified SA/2D Dam connection between two DW areas **Supported**; outlet-free same-mesh connections supported on opt-in paths; gated/culverted/unqualified same-mesh connections **Refused** |
| Inline structures | **Not applicable** (1D) | **Refused** | **Supported** in qualified 1D forms (weirs with or without gates, inline culverts without gates, and qualified gate controls) |
| Lateral structures | **Supported** with a source geometry HDF; text-only runs do not enforce lateral-structure centrelines and withhold `official_equivalent` (gap L701-16) | **Supported** in 1D-only 7.0.2 geometry; **Refused** in mixed 1D/2D geometry | **Supported** in qualified 1D forms; to one 2D DW area: qualified lateral weir, plus one sluice-gate group or one circular-culvert group |
| Bridges and culverts | **Not applicable** for 1D; 2D connection bridges as in the connections row | 1D bridges, culverts and multiple openings **Refused**; 2D/2D connections in bridge-opening mode **Supported** | **Supported** in 1D (FD, FV river crossings, inline culverts without gates, and one circular-culvert group on a 1D→2D lateral); 2D bridges and other 2D culverts **Refused** |
| Pipe networks and pump stations | **Supported** (pipes, 15/15 on Davis) / **Not yet qualified** (pumps). Pipe networks: DavisStormSystem g02 matches 15/15 (`area2`, 2,705 cells, stored and generated seeds; `DS Channel`, stored seeds); pipes are ignored during meshing and their `.g##` text is kept verbatim; no HEC-RAS plan run with pipes after fast-mesh yet. Pump stations: ignored during meshing with their text kept; no pump-station model in the corpus | **Supported**: 7.0.2 pipe networks with their pump stations; pipes outside 7.0.2 and pump stations outside a pipe geometry **Refused** | Pipe networks **Refused**; pool-fed pump stations (curves, ramps, and qualified operation rules) **Supported** in 1D FD |
| Terrain modifications | **Not applicable**: mesh tables are compared with terrain-less HEC-RAS 7.0.1 compiles | **Supported**, including face crossings, for polygons, circles, ellipses and channel and levee ground lines; Encroachment Polygon, Levee1, Pier, Tree, Rectangle and Triangle types, vertex-Z polygons and named ground-line systems with layer control points **Refused** | **Not applicable**: uses the tables in the bundle |
| Land cover and Manning's n | **Not applicable** to the mesh tables; standalone HDF mode drops land-cover, soil and sediment associations (gap EXP-01) | **Supported**: point sampling, `LCMann Table` overrides, calibration regions, Composite LC and Multiple Face Mann n; user Manning's n regions are compared, not written | **Supported** through the bundle's tables (the Muncie p04 derivative is L1, including its calibration-region layout) |
| Rain-on-grid and precipitation | **Not applicable** | **Not applicable** (plan input) | **Supported** on graded fixed-step gridded-rain forms (see `known-gaps.md`); area-wide precipitation hydrographs opt-in (`bc.2d_precipitation_hydrograph`); other precipitation forms **Refused** |
| Infiltration and percent impervious | **Not applicable** | **Supported**: classification families computed (BaldEagle g09 SCS, bitwise); the engine's own `--compare` does not yet cover them | **Supported** on graded fixed-step forms (Green-Ampt with dry spells on DW/SWE-ELM with gridded rain, constant ET beside deficit-and-constant, deficit-and-constant beside percent impervious, CN restarts on fixed-step DW); other loss combinations **Refused** |
| Dam and levee breach | **Not applicable** | **Not applicable** (plan input) | **Refused** by default when active (opt-in `--allow-unqualified-feature plan.breach` admits graded 1D/2D breach forms; plans with breach disabled may run) |
| Boundary condition types | **Not applicable** | **Not applicable**: boundary-condition lines are part of the 2D areas and series are plan input | **Supported**: flow and stage hydrographs and normal depth (1D and 2D); rating curves and lateral inflows on 1D finite-difference plans; internal stage and flow, gates, navigation dams and rule operations in qualified 1D forms; other types **Refused** |
| Reference lines and points | **Not applicable**: they do not affect the mesh and are neither read nor refused; their text is kept. Not qualified end to end on a corpus model that has them | **Not applicable**: `Geometry/Reference Lines` and `Geometry/Reference Points` are neither computed nor refused; write-back leaves them as stored, so HEC-RAS owns them | **Refused** (2D reference output) |

Sources, per column:

- **fast-mesh:** [Mesh engine](native-mesh-engine.md) and the engine's
  [known gaps](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/main/docs/known-gaps.md)
  (L701-16, EXP-01). Pipe networks, pump stations and reference lines: the
  engine repository at `a0d6fba`, in
  [corpus-expanded](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/a0d6fba/docs/corpus-expanded.md),
  [corpus-results](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/a0d6fba/docs/corpus-results.md),
  [hdf-writer](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/a0d6fba/docs/hdf-writer.md)
  and the sources `src/gtext.rs`, `src/pipeline/lines.rs` and `src/pipeline/text.rs`.
  In replace mode the HDF writer leaves groups other than `Geometry/2D Flow Areas`
  untouched; a standalone HDF holds only that group, and HEC-RAS rebuilds the
  rest from the geometry text.
- **fast-preprocess:** [Geometry scope](user-guide/experimental-rust-geometry-preprocessing.md#geometry-scope)
  and [Supported and refused inputs](user-guide/experimental-rust-geometry-preprocessing.md#supported-and-refused-inputs);
  `result.qualified_components` reports the engine's own list for a model.
  Reference lines and points: the engine repository's component list
  (`crates/ras-preprocess-hdf/src/features.rs`), its qualified scope
  (`crates/ras-preprocess-cli/src/scope.rs`) and the write-back check in
  `scripts/hdf_writeback.py`, which asserts that datasets outside the
  engine's components are unchanged.
- **fast-unsteady:** [Supported and refused inputs](native-unsteady-engine.md#unsteady-supported-inputs),
  the engine's [known gaps](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/docs/known-gaps.md)
  and its [equivalence record](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/equivalence/evidence.json).
  `fast-unsteady capabilities <plan HDF>` reports the decision for a specific plan.

A supported cell means the feature is inside the engine's qualified scope; it
does not qualify your model. Validate each model with the engine's own check
before relying on it: `RasEngineQualification.validate_mesh`,
`GeomPreprocessor.validate_rust_equivalence` or `RasValidate.compare_engines`.

## Benchmark model set

The engines' benchmarks use public models. Where an engine could not use a
model the others used, the table says why.

| Engine | Models benchmarked | Baseline | Excluded, and why |
|---|---|---|---|
| fast-mesh 0.1.0 ([thread scaling](native-mesh-engine.md#thread-scaling-and-peak-memory-public-ebfe-corpus)) | BaldEagle g01 (87,039 cells); Texas eBFE areas A to D: LBSG_505 g06 (291,423), LBSG_504 g05 (403,801), DMF3 g01 (440,086), DMF2 g01 (460,815); Cummins2D (1,511,766). The earlier timing figure used four 15/15 areas from 3,439 to 1,511,766 cells | HEC-RAS 7.0.1 terrain-less geometry preprocessing through RAS Commander, one worker | The benchmarks timed only areas verified at 15/15. The two corpus areas below 15/15 (one Texas eBFE area at 13/15 and LWI Lower Red at 11/15) are not in them |
| fast-preprocess 0.1.0 ([thread scaling](native-preprocess-engine.md#preprocess-thread-scaling)) | 8 public 2D models (`18k–1.51M` cells): BaldEagle g09 (18,066), Cummins2D 10 m (191,810), Upper Guadalupe 3 (292,677, 806 mods), Texas eBFE C / DMF3 g01 (440,086), Texas eBFE D / DMF2 g01 (460,815), Tickfaw eBFE (508,891), Lake Maurepas (593,581), Cummins2D 1 m (1,511,766 — the same 1.51M-cell mesh as fast-mesh); plus 2 HEC-RAS 7.0.2 release-gate models: LatMultXS g01 (57 XS, 1 SA, lateral weir) and Davis g02 (2,847 cells + pipe network and pump station) | HEC-RAS 7.0.1 full geometry preprocessing with terrain, 1 worker (2D cases); HEC-RAS 7.0.2 (1D and pipe cases) | BaldEagle g01: refused by the scope guard (mixed storage area and SA/2D connection, [issue #2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/issues/2)); BaldEagle g09 takes its place. Texas eBFE A (`LBSG_505 g06`) and B (`LBSG_504 g05`): both are in scope (`refused: null`), but FEMA's `12070205` delivery omits the original compiled terrain and 3 terrain-modification layers; checking `LBSG_505 g06` on a diagnostic 3-TIFF mosaic exposed a Stage 4 seam gap (`stitch_tin_masked_nodata`, 2,457 cells along the mosaic seam + 6 Stage 1 faces, [issue #1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/issues/1)), so A and B are excluded from the 0.1.0 benchmark until resolved |
| taudem-fast 0.1.1 ([thread scaling](api/terrain.md#thread-scaling-and-peak-memory)) | Logan (1.64 M cells), Muncie (35.8 M), Spring Creek (55.5 M), HEC-RAS 7.0 template mosaic (83.2 M), Lake Maurepas eBFE (608.1 M) | C++ TauDEM 5.3.7 with MS-MPI, 4 ranks (TauDEM has no HEC-RAS baseline) | None excluded. On Lake Maurepas the C++ run stopped at the 1,200 s `D8FlowDir` timeout, so its speedup is a lower bound |
| fast-unsteady 0.3.0-exp ([0.3.0-exp benchmarks](native-unsteady-engine.md#unsteady-benchmarks), [thread scaling](native-unsteady-engine.md#unsteady-thread-scaling)) | Nine qualified parity cases (12 XS to 5,391 cells); anonymous large 2D DW watersheds (292k cells / 6 h and 980k cells / 3 h) on CPU `faer` 8c and opt-in GPU `gpu-amg-vram` (GTX 1660 Ti); opt-in GPU SWE-ELM on OB-Ref (252k cells) and BaldEagle p19 (4,026 cells); concurrent `solve-ensemble` throughput | HEC-RAS 7.0.2 unsteady computation (1-core and 8-core baselines; GPU SWE-ELM 252k vs. 8-core CPU) | Large regional meshes and opt-in GPU runs are benchmarks rather than qualified parity rows; validate every model with `RasValidate.compare_engines()` |

Models shared across engines: Cummins2D (fast-mesh and fast-preprocess),
Texas eBFE C (`DMF3`) and D (`DMF2`) (fast-mesh and fast-preprocess; A and B in fast-mesh only pending issue #1),
Lake Maurepas (taudem-fast terrain and fast-preprocess), Muncie
(taudem-fast terrain, fast-mesh qualification, fast-unsteady p03) and Bald
Eagle Creek (fast-mesh g01, fast-preprocess g09, fast-unsteady p18 and p19).
