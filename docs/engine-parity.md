---
title: Engine Parity by Model
description: Every published HEC-RAS model on which RAS Commander's native Rust engines (fast-mesh, fast-preprocess, fast-precompute, and fast-unsteady) have been compared with native HEC-RAS, with the parity result each engine's repository records.
---
# Engine parity by model

This page lists the HEC-RAS models that the engine repositories of `fast-mesh`,
`fast-preprocess`, and `fast-unsteady` record a comparison against native HEC-RAS
for, and summarizes Stage 2 (`fast-precompute`). It complements the feature-level
[Native Engine Compatibility](engine-compatibility.md) page. Each engine is an
independent open-source project; none is HEC software, and none is reviewed or
endorsed by HEC. **`fast-preprocess`, `fast-precompute`, and `fast-unsteady` are
experimental, opt-in only, and not for regulatory use.**

Parity on these published models does not establish parity on your model.
Compare each model with native HEC-RAS before relying on an engine, using the
engine's own comparison harness: `RasEngineQualification.validate_mesh`,
`GeomPreprocessor.validate_rust_equivalence`, or `RasValidate.compare_engines`
(which grades a native HEC-RAS vs. `fast-unsteady` run **L1**, **L2**, **L3**,
or **other** — `not_at_parity` / `refused` — so engineers can decide whether the
outputs are useful for their **research and non-regulatory** work).
`compare_engines` can also write a receipt that you can submit for the
[receipt table](#submitted-receipts) on this page.

For **Stage 2 (`fast-precompute 0.1.0`, experimental, opt-in)**, qualification is
tracked per fingerprinted plan in its own repository
([`docs/equivalence.md`](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md)
and [`docs/stock-702-plans.md`](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/stock-702-plans.md)):
90 of 92 registered HEC-RAS 7.0.2 example plans pass (88 bitwise, 2 equivalent under
a scoped allowlist), 11 of 11 `BaldEagleCrkMulti2D` one-core stock plans are
equivalent on Windows, plus Klawitter `p01`, USGS Toro Negro Lower `p08` & Siletz `p08`,
and FEMA eBFE Amite `WA2 p01` / `WA3 p01`. See [Plan pre-compute engine](native-engine.md#precompute-engine).

## How to read the table

Each cell repeats the engine repository's own term. A dash (—) means the
repository holds no comparison for that model and engine. It does not mean the
engine refuses the model.

| Term | Engine | Definition, quoted from the engine repository |
|---|---|---|
| **15/15** | fast-mesh | The area matches "all 15 native geometry HDF mesh tables byte for byte" from stored seeds with the `hec701-exact` profile. The tables "are compared with the source HDF by bit pattern" ([README](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/README.md), [corpus-expanded](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md)). A lower count, such as 13/15, gives the number of tables that match. |
| **OE** | fast-mesh | The run carries the manifest label `Official equivalent: HEC-RAS 7.0.1`. |
| **Bitwise** | fast-preprocess | "A dataset is bitwise when it has the native name, dtype and shape and every stored element has the native bit pattern" ([validation record, section 2.2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md)). File bytes are not compared. |
| **Qualified** | fast-preprocess | "The component class is accepted by the scope guard without overrides and its tables are verified bit for bit against native HEC-RAS on the compared models in scope" ([README](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/README.md)). |
| **Refused by the scope guard; compared under the override** | fast-preprocess | The recorded 2D tables were compared under the validation-only override `--allow-unqualified-component`; the scope guard refuses the geometry "before anything is written" because it holds an unqualified component, named in the cell. |
| **L1** | fast-unsteady | "Every compared result dataset and nonvolatile summary attribute is bitwise identical to HEC-RAS 7.0.2 at one core" ([README](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md)). Status `exact` in the evidence record. |
| **L2** | fast-unsteady | "Maximum water-surface difference ≤ 0.01 ft, plus flow and volume checks." Status `near` in the evidence record. |
| **Derivative** | fast-unsteady | A plan derived from the stock plan by the engine's maintainers, for example with breach or sediment disabled, or with the 1D method set to finite volume (FV). The stock plan's own result is listed separately where recorded. |
| **oneMKL, faer** | fast-unsteady | The two linear-solver backends. oneMKL PARDISO is the default and "the parity backend"; faer's level "depends on the plan". |
| **Refused** | all | The engine stops before writing output, with a named reason. Use native HEC-RAS for that model. |

"HEC-RAS compared" gives, per engine (M: fast-mesh, P: fast-preprocess,
U: fast-unsteady), the HEC-RAS versions whose output was the reference.
fast-unsteady references are one-core runs. "Size" is the cell count or
cross-section (XS) count the evidence states; fast-mesh counts real cells,
fast-preprocess counts all cells, and "not stated" means the record gives none.

Evidence links: M1 [fast-mesh corpus-expanded](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md),
M2 [corpus-results](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-results.md),
M3 [line-crossings](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/line-crossings.md),
M4 [CHANGELOG, 0.1.0 qualification summary](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md);
P1 [fast-preprocess validation record](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md),
P2 [0.1.0 benchmark record](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/benchmarks/2026-12-04-thread-scaling.md) (parity columns only);
U1 [fast-unsteady evidence.json](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json),
U2 [fast-unsteady README solver table](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md).

## Models

### HEC-RAS example projects

| Model | Source | Size | fast-mesh 0.1.0 | fast-preprocess (`main`) | fast-unsteady 0.1.1-exp | HEC-RAS compared | Evidence |
|---|---|---|---|---|---|---|---|
| BaldEagleCrkMulti2D g01 (`BaldEagleCr`) | HEC example | 87,039 cells | 15/15, OE | Bitwise, Stages 1 to 4 and storage-area `Polygon Area` (7.0.1, 7.0.2); in scope on `main` since fast-preprocess #5 (mixed storage area and 2D; not in the published 0.1.0 package) | p01: **refused** (gated reservoir connection, same-mesh levees, breach) | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [PR #5](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/pull/5) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| BaldEagleCrkMulti2D g02 (`BaldEagleCr`) | HEC example | 28,449 cells | 15/15, OE | Bitwise (7.0.1) | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| BaldEagleCrkMulti2D g03 (`BaldEagleCr`) | HEC example | 24,718 cells | 15/15, OE | Bitwise (7.0.1) | p05: **refused** (2D bridge openings, same-mesh connections, breach) | M 7.0.1 · P 7.0.1 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| BaldEagleCrkMulti2D g06 (3 areas: `193`, `194`, `LockHaven`) | HEC example | 974 / 1,191 / 1,955 cells | 15/15, OE (each area) | Bitwise (7.0.1); **refused** by the scope guard; compared under the override (1D reach, bridges, lateral and inline structures, storage areas, SA/2D) | p13: **refused** (coupled storage rows) | M 7.0.1 · P 7.0.1 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| BaldEagleCrkMulti2D g08 (`BaldEagleCr`) | HEC example | 14,206 cells | 15/15, OE | Bitwise (7.0.1); **refused** by the scope guard; compared under the override (1D reach, structures) | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| BaldEagleCrkMulti2D g09 (`BaldEagleCr`) | HEC example | 18,066 cells | 15/15, OE | Bitwise, all stages (7.0.1, 7.0.2) | p03, p06: **refused** (breach routing; internal dam) | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| BaldEagleCrkMulti2D g10 (`Upstream2D`) | HEC example | 5,330 cells | 15/15, OE | Bitwise (7.0.1); **refused** by the scope guard; compared under the override (1D reach, structures) | p17: **refused** (direct upstream reach interface) | M 7.0.1 · P 7.0.1 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| BaldEagleCrkMulti2D g11 (2 areas: `BaldEagleCr`, `Upper 2D Area`) | HEC example | 3,359 / 1,066 cells | 15/15, OE (each area) | Bitwise (7.0.1) | p18 (two areas, SA/2D Dam): **L1** oneMKL; faer L2 | M 7.0.1 · P 7.0.1 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| BaldEagleCrkMulti2D g12 (`BaldEagleCr`) | HEC example | 3,439 cells | 15/15, OE | Bitwise, Stages 1 to 4 and storage-area `Polygon Area` (7.0.1, 7.0.2); in scope on `main` since fast-preprocess #5 (mixed storage area and 2D; not in the published 0.1.0 package) | p19 breach-disabled derivative: diffusion wave **L1**, SWE-ELM **L1** (oneMKL); faer L2 for both | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [PR #5](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/pull/5) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| BaldEagleCrkMulti2D g13 (`BaldEagleCr`) | HEC example | 14,364 cells | 15/15, OE | Bitwise, Stages 1 to 4 and storage-area `Polygon Area` (7.0.1, 7.0.2); in scope on `main` since fast-preprocess #5 (mixed storage area and 2D; not in the published 0.1.0 package) | p04: **refused** (breach routing) | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [PR #5](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/pull/5) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Muncie g02 (`2D Interior Area`) | HEC example | 5,391 cells | 15/15, OE | Bitwise (7.0.1, 7.0.2); **refused** by the scope guard; compared under the override (1D reach, lateral structures) | p03 stock: **refused** (lateral to 2D with active breach). Breach-disabled derivative: **L1** dry and active mesh (oneMKL release build); faer L1 dry, L2 active | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| Muncie g04 (`2D Interior Area`) | HEC example | 5,391 cells | 15/15 (2026-11-21 baseline; outside the 0.1.0 34-area set) | Bitwise (7.0.1); 7.0.2 Manning's n regions 7 of 8 datasets (`Internal Cells` order open); **refused** by the scope guard; compared under the override (1D reach, lateral structure) | p04 stock: **refused** (lateral to 2D with active breach). Breach-disabled derivative: **L1**; faer L1 | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M2](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-results.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| Chippewa_2D g01 (`Perimeter 1`) | HEC example | 354 cells | 15/15, OE | Bitwise as shipped (7.0.1). Public terrain-modification CI fixture and 9 Phase 2 modification cases (polygon sub-forms, Rectangle, Triangle, Pier, Tree): bitwise, Stages 1 to 4, against 7.0.1 and 7.0.2 | p02 sediment-off derivative: diffusion wave **L1** (faer L2); SWE-ELM **L1** (faer not qualified) | M 7.0.1 · P 7.0.1, 7.0.2 · U 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| Weise_2D g08 (`2DArea`, SI) | HEC example | 2,702 cells | 15/15, OE | Bitwise against both native producers (7.0.1) | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| DavisStormSystem g02 (`area2`, `DS Channel`; pipe network) | HEC example | 2,705 / 11 cells | 15/15, OE (each area) | 2D bitwise (7.0.1). As delivered (6.7 Beta 5 label) **refused**; converted to 7.0.2, pipe network and pump station bitwise | — | M 7.0.1 · P 7.0.1, 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Bridge Hydraulics (`beaver`) g01 | HEC example | 57 XS | — | 57/57 sections, 25 datasets bitwise (7.0.2) under the validation override; **refused** in production (bridges) | p03: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| JunctionHydraulics g01 | HEC example | 20 XS | — | 20/20 sections, 27 datasets bitwise (7.0.2) under the validation override; **refused** in production (structures) | p01: **L1** (FD); FV derivative **L1** oneMKL, faer not qualified | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| JunctionHydraulics g02 | HEC example | not stated | — | — | p02: **L1** (FD); FV derivative **L1** oneMKL, faer not qualified | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| JunctionHydraulics g03 | HEC example | 12 XS | — | Harness run H-06 (structure-free): 27/27 1D datasets bitwise, equivalent (7.0.2) | p04: **L1** (FD; PARDISO variant L1 oneMKL, L2 faer); FV derivative L2 (both solvers) | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| JunctionHydraulics g04 | HEC example | not stated | — | — | p03: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| 3ReachUnsteady g01 | HEC example | not stated | — | — | p01: **L1** (FD); FV derivative **L1** oneMKL, faer not qualified | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| 3ReachUnsteady g02 | HEC example | not stated | — | — | p02: **L1** (FD; PARDISO variant L2 on faer); FV derivative **L1** oneMKL and faer | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| Culverts with Flap Gates (`CulvertFlap`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Culvert Hydraulics (`Beav_Culvert`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Internal Stage and Flow Boundary g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Inline Structure with Gated Spillways (`Inline_3Gates`) g01 | HEC example | 35 XS | — | 35/35 sections + 1 auxiliary, 25 datasets bitwise (7.0.2); inline structure **refused** in production | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Lateral Structure with Culverts (`LatWeirCulverts`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Overflow Gates (App Guide Ex 21) g01, g02, g04, g05 | HEC example | 11 XS (g01, g02) | — | g01, g02: 11/11 sections + 1 auxiliary, 25 datasets bitwise (7.0.2); inline weir **refused** in production | p01, p02, p03, p04, p06, p07: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Storage Area Hydraulic Connection (`Beaver_LS_SAConn`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Lateral Structure with Gates (`TwoGateGrps`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Unsteady Flow Encroachment g01 | HEC example | not stated | — | — | p02: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| HagerLatWeir (App Guide Ex 20) g02, g04, g05 | HEC example | 21 XS (g02) | — | g02: 21/21 sections, 25 datasets bitwise (7.0.2) | p06: **L1** (FD); FV derivative **L1** oneMKL and faer. p07, p08: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| UngagedAreaInflows g02 | HEC example | not stated | — | — | p03: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Lateral Structure Overflow Weir (`LatMultXS`) g01 | HEC example | 57 XS, 1 storage area | — | Harness run H-09: 1D and connectivity datasets bitwise, equivalent (7.0.2); 72/72 1D and 47/47 connectivity datasets in the 0.1.0 benchmark run | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [P2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/benchmarks/2026-12-04-thread-scaling.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Diamond (App Guide Ex 17) g01 | HEC example | not stated | — | Storage-area and connectivity datasets bitwise (7.0.2); bridges unqualified, so **refused** in production | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Elevation Controlled Gates g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Mixed Flow Regime (`MixedFlow`) g01 | HEC example | not stated | — | — | p02: **L1** (FD); FV derivative **L1** oneMKL, faer refused | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) [U2](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/README.md) |
| Hydrologic Routing (App Guide Ex 19) g03 | HEC example | not stated | — | — | p06: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Pumping Station (`Pumps`) g01 | HEC example | not stated | — | — | p01: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rule Operations: `RuleTimeofDay` g01 | HEC example | 35 XS | — | 35/35 sections + 1 auxiliary, 25 datasets bitwise (7.0.2); inline weir **refused** in production | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rule Operations: `RulePoolAndLat` g01 | HEC example | 35 XS | — | 35/35 sections + 1 auxiliary, 25 datasets bitwise (7.0.2); inline weir **refused** in production | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rule Operations: `RuleAndTimeSeries` g01 | HEC example | 35 XS | — | Every 1D table bitwise (7.0.2); `all` **refuses** the inline weir | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rule Operations: `Canal` g01 | HEC example | 775 XS | — | 775/775 sections + 2 auxiliary, every dataset bitwise (7.0.2); inline weirs **refused** in production | p01: **L1** | P 7.0.2 · U 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Dam Breaching g03 (1D) | HEC example | 107 XS | — | Every 1D table bitwise (7.0.2); `all` **refuses** the inline weir | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Orleans g04 (1D) | HEC example | 335 XS | — | Every element bitwise, including 284 closed-lid sections (7.0.2); pump station **refused** in 1D geometry, so refused in production | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Manning's n Calibration g01 (1D) | HEC example | 394 XS | — | 388/394 sections bitwise; obstruction layouts **refused** (7.0.2) | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Levee Breaching (1D) | HEC example | not stated | — | Engine-written storage-area tables: HEC-RAS 7.0.2 computes the plan from them with results identical to native | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |

### Other 1D, pipe and retained fixtures

| Model | Source | Size | fast-mesh 0.1.0 | fast-preprocess (`main`) | fast-unsteady 0.1.1-exp | HEC-RAS compared | Evidence |
|---|---|---|---|---|---|---|---|
| Bald Eagle Creek, cross-section variant (1D) | Not stated in the record | 178 XS | — | 178/178 sections, 25 datasets bitwise (7.0.2) | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Beaver Creek obstruction (1D) | Not stated in the record | 57 XS | — | 57/57 sections, 25 datasets bitwise (7.0.2) under the validation override; **refused** in production (structures) | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| West Fork Calcasieu (1D) | Not stated in the record | 1,808 XS | — | Structure-free variant: 27/27 datasets bitwise, harness run H-08 equivalent (7.0.2); original **refused** in production (structures) | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| BeaverLake g01 (pipe network) | Not stated in the record | 16 conduits, 17 nodes | — | Converted to 7.0.2: pipe datasets bitwise | — | P 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Ether Hollow g01 (debris-flow fixture) | Not stated in the record | 10,647 cells | — | Bitwise, all stages; solver run from engine tables bitwise (7.0.1) | — | P 7.0.1 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |

### USGS models

| Model | Source | Size | fast-mesh 0.1.0 | fast-preprocess (`main`) | fast-unsteady 0.1.1-exp | HEC-RAS compared | Evidence |
|---|---|---|---|---|---|---|---|
| Scott AFB, Silver Creek (`SAFB_RAS2D` g01) | USGS ScienceBase | 27,957 cells | — | Bitwise, all stages, 13 terrain-modification layers (7.0.1, 7.0.2). Solver handoff SV-04: unsteady output bitwise with engine-written tables (7.0.1, 7.0.2) | — | P 7.0.1, 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| USGS Ithaca | USGS | 6 reaches, 168 XS | — | Not validated; **refused** (bridges, lateral structures, junctions) | — | — | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Rio Toro Negro Lower Reach g01 | USGS ScienceBase | not stated | — | — | p01, p03, p06, p07, p08: **L1** | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rio Grande de Manati Lower Reach g01, g02 | USGS ScienceBase | not stated | — | — | p01, p02: **L1** (engine-computed start). p03, p06, p07, p09: **L1** (restart start) | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |
| Rio Toro Negro Upper Reach g01 | USGS ScienceBase | not stated | — | — | p05: **L1**. p01, p03, p04: **refused** (breach) | U 7.0.2 | [U1](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/equivalence/evidence.json) |

### FEMA eBFE / BLE models

| Model | Source | Size | fast-mesh 0.1.0 | fast-preprocess (`main`) | fast-unsteady 0.1.1-exp | HEC-RAS compared | Evidence |
|---|---|---|---|---|---|---|---|
| San Gabriel LBSG_501 g01 (HUC8 12070205) | FEMA eBFE/BLE | 217,472 cells | 15/15 against the 2026-11-21 HEC-RAS compile; 13/15 against a later compile (the two HEC-RAS 7.0.1 compiles differ; cause open) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M4](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md) |
| San Gabriel LBSG_502 g03 | FEMA eBFE/BLE | 132,364 cells | 15/15 (2026-11-22 production path; outside the 0.1.0 34-area set) | — | — | M 7.0.1 | [M2](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-results.md) |
| San Gabriel LBSG_503 g04 | FEMA eBFE/BLE | 122,457 cells | 13/15, OE (one interior face line point; documented residual) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M4](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md) |
| San Gabriel LBSG_504 g05 | FEMA eBFE/BLE | 403,801 cells | 15/15, OE | In scope; not run. The public archive omits the original terrain and modification layers, so it is not part of the parity claim | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| San Gabriel LBSG_505 g06 | FEMA eBFE/BLE | 291,423 cells | 15/15, OE | In scope; not part of the parity claim (public archive omits the original terrain). On a diagnostic mosaic: 295,311 of 295,350 cell-volume curves with `--stitch-tin-type-id 175`, all 663,778 Stage 1 faces with `--sort legacy` | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Brazos DMF2 g01 (HUC8 12050004) | FEMA eBFE/BLE | 460,815 cells | 15/15, OE | 17/17 datasets bitwise against one native run; a second native run differed on 1 face (native nondeterminism N-2) | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [P2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/benchmarks/2026-12-04-thread-scaling.md) |
| Brazos DMF3 g01 | FEMA eBFE/BLE | 440,086 cells | 15/15, OE | 17/17 datasets bitwise | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) [P2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/benchmarks/2026-12-04-thread-scaling.md) |
| Brazos DMF4 g01 | FEMA eBFE/BLE | 504,323 cells | 15/15 (refused at 0.1.0-rc.1; matches after the empty-breakline rule) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M3](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/line-crossings.md) [M4](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md) |
| Cummins2D, 200 ft mesh, 1 m terrain (HUC8 12090301) | eBFE build (greenfield) | 1,511,766 cells | 15/15, OE (stored seeds, Windows and Linux); generated seeds with `--repair` 15/15 on Windows with the `netpow32.exe` helper, not stated for Linux | Bitwise, all stages (7.0.1) | — | M 7.0.1 · P 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M2](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-results.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Cummins2D, low detail, 10 m terrain (SI) | eBFE build (greenfield) | 191,810 cells | 15/15 from generated seeds with `--repair` (2026-11-22; outside the 0.1.0 34-area set) | Bitwise, all stages (7.0.1, 7.0.2) | — | M 7.0.1 · P 7.0.1, 7.0.2 | [M2](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-results.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Upper Guadalupe 3 (UPGU3 g01) | FEMA eBFE | 295,111 cells | — | Bitwise, all 14 datasets (7.0.1); 7.0.2 bitwise against the first of four native runs (native nondeterminism N-2) | — | P 7.0.1, 7.0.2 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Tickfaw (HUC8 08070203) | FEMA eBFE | 512,675 cells | — | Bitwise, all stages (7.0.1) | — | P 7.0.1 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Lake Maurepas (HUC8 08070204) | FEMA eBFE | 597,635 cells | — | Bitwise, all stages (7.0.1) | — | P 7.0.1 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Amite WA2 (HUC8 08070202) | FEMA eBFE | 140,893 cells | — | Bitwise, all stages (7.0.1) | — | P 7.0.1 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Amite WA1, WA3, WA4, WA5; Bosque | FEMA eBFE | not stated | — | Not validated: no native reference (HEC-RAS mesh error, stall or 2 h limit) | — | — | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |

### Louisiana Watershed Initiative (LWI) models

| Model | Source | Size | fast-mesh 0.1.0 | fast-preprocess (`main`) | fast-unsteady 0.1.1-exp | HEC-RAS compared | Evidence |
|---|---|---|---|---|---|---|---|
| Lower Calcasieu `LC_LowerCalcasieu` g01 (Region 4) | LWI | 132,178 cells | 15/15, OE | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) |
| Bayou Bartholomew `BW` g01 (Region 2, 5 areas) | LWI | 632 to 172,329 cells | 15/15, OE (each area) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) |
| Mermentau `Mermentau_DS` g01 (Region 5) | LWI | 307,151 cells | 15/15, OE (refused at 0.1.0-rc.1; fixed in fast-mesh #132) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M4](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md) |
| Lower Red `Lower_Red` g05 (Region 1) | LWI | 1,047,615 cells | 11/15, OE with `face_crossing` accepted (gap L701-21; three HEC-RAS 7.0.1 compiles differ from each other) | — | — | M 7.0.1 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [M4](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/CHANGELOG.md) |
| West Louisiana Coastal `WC` g04 (Region 6) | LWI | 458,630 cells | No reference: HEC-RAS 7.0.1 cannot mesh the stored seeds; fast-mesh **refuses** it likewise | — | — | — | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) |
| East Louisiana Coastal `EC_ELouisianaCoastal` g03 (Region 6) | LWI | 53,777 cells | No 7.0.1 reference | Every 2D dataset bitwise under the override (7.0.1, 7.0.2). Scope unverified: not yet re-run without the override against the mixed storage area and 2D guard | — | P 7.0.1, 7.0.2 | [M1](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d/docs/corpus-expanded.md) [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |
| Vermilion `VE_VermilionRiver` (Region 5) | LWI | 310,178 cells | — | Bitwise except 6 long-face tables (native nondeterminism L-1), 5 centroids and 1 cell's infiltration (open) | — | P 7.0.1 | [P1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e/docs/validation.md) |

## Summary per engine

- **fast-mesh 0.1.0:** 31 rows above. The release baseline is a 34-area
  HEC-RAS 7.0.1 corpus (26 areas in M1's main corpus and 8 LWI areas): 32 of
  34 areas match 15/15 from stored seeds; LBSG_503 (13/15) and Lower Red
  (11/15) are the documented residuals (M4). LBSG_502, Muncie g04 and the
  Cummins low-detail build come from earlier corpus runs (M2) and are not part
  of that count. West Louisiana Coastal and East Louisiana Coastal have no
  HEC-RAS 7.0.1 reference.
- **fast-preprocess:** 51 rows above. The validation record (P1, section 1)
  lists 29 real and example 2D geometries: 23 accepted by the scope guard
  without overrides on `main` (20 in the published 0.1.0 package, plus Bald
  Eagle g01, g12 and g13 from fast-preprocess #5), 1 unverified (LWI East
  Louisiana Coastal), and 5 refused and compared only under the override (Bald
  Eagle g06, g08 and g10, Muncie g02 and g04). Of the 23, LWI Vermilion keeps
  open residuals, DMF2 matched one of two native runs, and LBSG_504 and
  LBSG_505 are outside the parity claim because their public archives omit the
  original terrain. The record also lists four solver-handoff runs (SV-01 to
  SV-04).
- **fast-unsteady 0.1.1-exp:** 42 rows above, covering all 73 plan records in
  U1 (60 `exact`, 1 `near`, 12 `refused`); every reference is HEC-RAS 7.0.2.

## Aggregate-only evidence

Some engine claims count controlled or synthetic cases without naming a
published model for each. They are not rows in the table:

- **fast-mesh:** 93 reference fixtures (`legacy-compare`), 134 native RAS2025
  projects read and 142 face-centric parity controls (README); the
  `ras2025-exact` profile meshes the 32 corpus areas under 600,000 cells but
  carries no `Official equivalent` label on derived 7.x input.
- **fast-preprocess:** 83 controlled 2D cases across 9 workstreams, built on
  Bald Eagle and Muncie base geometries (P1, section 1.2), the 20 pump-station
  and pipe gap fixtures, and the constructed Junction Hydraulics g03 fixtures.
  The 9 Phase 2 terrain-modification cases are listed in the Chippewa_2D row.
- **fast-unsteady:** derived fixtures named only inside a plan record's detail
  (for example SCrev, MixedBlock and RuleTSArea), each reported as L1.

Restart starts are qualified in fast-unsteady for 1D finite-difference plans
when a HEC-RAS 7.0.2 Windows restart file is staged beside the bundle
([known gaps](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/122d600c1b8e85f2c3550f0448b6cb454645fb9c/docs/known-gaps.md),
fast-unsteady #7); on every other path a restart start is refused.

fast-unsteady work on rain-on-grid and Courant-controlled time steps against
HEC-RAS 6.6 and 7.0.x is not yet in the public repository, so this page does not
cite it. Those plans remain refused in the public record.

## Submitted receipts

Users submit these results for publicly shareable models. They are separate
from the engine repositories' records above. Each row is one model fingerprint
(a hash of the selected project, plan, geometry, flow and `.rasmap` files) and
one native runtime. The fingerprint does not cover files they link to, such as
terrain or DSS inputs. Each cell gives the receipt status and links the receipts
by engine version.

<!-- engine-receipts:begin (generated by scripts/validate_engine_receipts.py) -->

No receipts have been submitted.

<!-- engine-receipts:end -->

### Produce a receipt

Initialize the project with the HEC-RAS version to compare. Each call runs one
stage for one plan at one core, in separate project copies.

```python
from pathlib import Path

from ras_commander import RasPrj, RasValidate, init_ras_project

project = init_ras_project(Path("public-example/MyModel.prj"), "7.0.2", ras_object=RasPrj())
result = RasValidate.compare_engines(
    "01",
    ras_object=project,
    compare_script=Path("tools/fast-unsteady/harness/compare.py"),
    output_folder=Path("runs/unsteady-702"),
    receipt=True,
)
print(result.parity_level, result.receipt_status, result.receipt_path)
```

| `stage` | Engine | Compared artifacts |
|---|---|---|
| `"unsteady"` (default) | fast-unsteady | `/Results/Unsteady` of the results HDF |
| `"geometry"` | fast-preprocess, run by `GeomPreprocessor.validate_rust_equivalence` | The whole geometry HDF |
| `"precompute"` | fast-precompute CLI with `capabilities` and `build` | The temporary plan HDF and its `.b##` and `.x##` sidecars |

The geometry and pre-compute stages always write a receipt and take no
`compare_script`. Pass `rust_executable` when the stage's CLI is not discovered.
Geometry also needs the write-back scripts of the matching fast-preprocess
release; set `RAS_COMMANDER_PREPROCESS_SCRIPTS` when they are installed
separately. `max_runtime` sets a limit in seconds for each operation; there is
no default limit. The flow file's DSS output path must be inside the model
folder.

fast-precompute 0.1.0 accepts only plan files it has qualified by fingerprint.
The pre-compute stage sets one core in its copy of the plan, which can change
that fingerprint, so expect a `refused` receipt from it for now.

### Receipt status

The receipt uses its own strict comparison of every HDF object, type, shape,
layout, link and attribute. It can report `mismatch` where `parity_level`
reports L1 or L2, because the fast-unsteady harness compares fewer properties
and applies its own hydraulic tolerances.

| Status | Meaning |
|---|---|
| `bitwise` | All compared files have identical bytes |
| `L1` | All values, types, shapes, layouts, links and nonvolatile attributes match |
| `L2` | Complete coverage, with float differences inside the stated `receipt_tolerances` |
| `partial` | No mismatch in what was compared, but coverage is incomplete: geometry products the engine did not compute, or solver outputs listed in `omitted_outputs` |
| `refused` | The engine refused the input; the receipt lists its refusal keys |
| `mismatch` | A difference outside the rules above, including a missing dataset or hard link |
| `native_incomplete` | The native run failed, timed out or left no usable reference; nothing was compared |
| `not_run` | No engine executable was found |

These attributes are volatile and do not affect the status: the run clock
(`Run Time Window`, `Computation Time Total`, `Computation Time DSS`) under the
unsteady summary, `Property Tables Last Computed` on each 2D area, and, for
pre-compute, `Geometry Time`, `Date Processed` and the plan's
`Project Filename`. An attribute that only one file has is still a `mismatch`.

For L2, pass `receipt_tolerances={"results_hdf": {"/Results/Unsteady/<dataset path>": 0.01}}`
with absolute bounds in each dataset's units. `result.differences` holds the
readable HDF paths for local diagnosis. The receipt stores path hashes, input
hashes, versions and differences. It stores no project path, name or model
value. Two limits apply. A path hash can confirm a name that someone already
guesses, and a largest difference equals a model value where one engine wrote
zero. For both reasons, submit receipts from public models only.

`omitted_outputs` names each output family that fast-unsteady did not write or
could not check and that you accepted with `rust_accept_omitted_outputs`.
`engine.intel_libm_sha256` identifies the DLL of a run that used `intel_libm`.

`HdfBase.compare_geometry_hdfs` is the simpler check for two geometry HDFs of
your own. It stops at the first difference and ignores storage layout, so a
receipt does not use it.

### Submit a receipt

1. Use a publicly shareable model. Keep model files, logs, reports, local paths
   and client names out of the pull request.
2. Install `jsonschema>=4.18`, then run
   `python scripts/validate_engine_receipts.py --add <receipt.json>`. It
   validates the receipt against the
   [receipt schema](engine-parity/receipt.schema.json), copies it to
   `docs/engine-parity/submissions/` and updates the table above.
3. Run `python scripts/validate_engine_receipts.py --check` and open a pull
   request with both files. State the public model source and revision, the
   plan, and the units and reason for any tolerance.

A receipt covers one model, plan, stage and engine build. It does not approve
the engine for `engine="auto"`; approvals stay with `RasEngineQualification`.

## Engines not tabulated

- **fast-dss, taudem-fast and faer-fast** record parity against DSS files,
  C++ TauDEM and upstream faer respectively, not against HEC-RAS models, so
  they have no rows here.
- **fast-hdf and fast-map** are outside this page; see
  [Native Rust Engines](native-engine.md) and the
  [Mapping Engine](native-mapping-engine.md) guide.

## Evidence snapshot

Every cell was taken from these public repository commits, read on
2026-12-06:

| Repository | Commit |
|---|---|
| [gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh/tree/da5661f4ec74988ff4bbbbbbfe7147c28d8c568d) | `da5661f4ec74988ff4bbbbbbfe7147c28d8c568d` |
| [gpt-cmdr/ras-commander-fast-preprocess](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/tree/93bf5bf8f0196e77442c69b5aea1c67d0a373f0e) | `93bf5bf8f0196e77442c69b5aea1c67d0a373f0e` (includes #5 to #8) |
| [gpt-cmdr/ras-commander-fast-unsteady](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/tree/122d600c1b8e85f2c3550f0448b6cb454645fb9c) | `122d600c1b8e85f2c3550f0448b6cb454645fb9c` (includes #7) |
| [gpt-cmdr/ras-commander-fast-dss](https://github.com/gpt-cmdr/ras-commander-fast-dss/tree/b0615c4045f69315dc8ef9f81d1c7dc14e5d6535) | `b0615c4045f69315dc8ef9f81d1c7dc14e5d6535` (checked; no HEC-RAS model parity) |
| [gpt-cmdr/TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast/tree/2c3b4f14671328a59359cb4ff808aeb6a46f10a2) | `2c3b4f14671328a59359cb4ff808aeb6a46f10a2` (checked; no HEC-RAS model parity) |
| [gpt-cmdr/faer-fast](https://github.com/gpt-cmdr/faer-fast/tree/a847f5b2c7001ed2fc25751b6a280809defcf23f) | `a847f5b2c7001ed2fc25751b6a280809defcf23f` (checked; no HEC-RAS model parity) |

When an engine repository changes, its record governs; update this page from a
newer commit rather than editing a cell by hand. The receipt table is generated
from `docs/engine-parity/submissions/`.
