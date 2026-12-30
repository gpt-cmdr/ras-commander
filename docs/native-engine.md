---
title: Native Rust Engines
description: Overview of RAS Commander's native Rust engines for HDF extraction, 2D inundation mapping, HEC-DSS, and the experimental opt-in compute pipeline (fast-mesh, fast-preprocess, fast-precompute, and fast-unsteady).
social_image: assets/ras-commander-rust-engines-dss_social.png
social_image_alt: "RAS Commander Native Rust Engines: FAST-HDF, FAST-MAP and FAST-DSS"
---
# Native Rust Engines

<p align="center"><img src="../assets/ras-commander-rust-engines-dss_logo.svg" alt="RAS Commander Native Rust Engines: FAST-HDF, FAST-MAP and FAST-DSS" width="450"></p>

Each native Rust engine in the RAS Commander ecosystem now has its own dedicated page below.
The engines fall into two distinct groups:

1. **Data, mapping, and terrain engines:** [HDF Engine](native-hdf-engine.md) (`fast-hdf`),
   [Mapping Engine](native-mapping-engine.md) (`fast-map`), [DSS Engine](native-dss-engine.md)
   (`fast-dss`), and TauDEM (`taudem-fast`, via [RasTauDem](api/terrain.md#rastaudem)).
2. **Opt-in compute-pipeline engines (experimental, not for regulatory use):**
   [Mesh Engine](native-mesh-engine.md) (`fast-mesh`, Stage 0),
   [Geometry Preprocessing Engine](native-preprocess-engine.md) (`fast-preprocess`, Stage 1),
   [Plan Pre-Compute Engine](native-precompute-engine.md) (`fast-precompute`, Stage 2), and
   [Unsteady Engine](native-unsteady-engine.md) (`fast-unsteady`, Stage 3).

!!! warning "Compute-pipeline engines are experimental, opt-in only, and not for regulatory use"
    **Native HEC-RAS stays the default for every compute stage.** `fast-preprocess`,
    `fast-precompute`, and `fast-unsteady` are independent open-source Rust engines, strictly
    **opt-in**, fail closed on unsupported features, and **not for regulatory use** (floodplain
    studies, permitting, and certification must use official HEC-RAS). They ship with side-by-side
    comparison harnesses — including `RasValidate.compare_engines()` / `harness/compare.py`, which
    runs native HEC-RAS against `fast-unsteady` and grades the output **L1**, **L2**, **L3**, or
    **other** (`not_at_parity` / `refused`) — so engineers can decide whether outputs are fit for
    their **research and non-regulatory** work.

## Data, Mapping, and Terrain Engines

<div class="grid cards" markdown>

-   <a id="hdf-engine"></a><a id="native-rust-hdf-engine"></a>**[HDF Engine (fast-hdf)](native-hdf-engine.md)**

    ---

    <p align="center"><img src="../assets/ras-commander-fast-hdf_logo.svg" alt="RAS Commander Fast-HDF: Native Rust HDF Engine" width="260"></p>

    RAS Commander's default HDF reader (`ras-commander-fast-hdf`). Same results as h5py with
    automatic `h5py` fallback in `auto` mode and large speedups on 2D mesh geometry and time series.

    [:octicons-arrow-right-24: HDF Engine guide](native-hdf-engine.md) ·
    [Developer docs](https://rascommander.info/fasthdf/)

-   <a id="mapping-engine"></a>**[Mapping Engine (fast-map)](native-mapping-engine.md)**

    ---

    <p align="center"><img src="../assets/ras-commander-fast-map_logo.svg" alt="RAS Commander Fast-Map: Native Rust Mapping Engine" width="260"></p>

    Native Rust 2D flood inundation mapping (`ras-commander-fast-map`) via `RasFim` — horizontal,
    sloping, velocity, derived products, and whole-simulation maps without GDAL or HEC-RAS.

    [:octicons-arrow-right-24: Mapping Engine guide](native-mapping-engine.md) ·
    [Source](https://github.com/gpt-cmdr/ras-commander-fast-map)

-   <a id="dss-engine"></a>**[DSS Engine (fast-dss)](native-dss-engine.md)**

    ---

    <p align="center"><img src="../assets/ras-commander-fast-dss_logo.svg" alt="RAS Commander Fast-DSS: Native Rust DSS Engine" width="260"></p>

    Java-free DSS6 and DSS7 reader/writer and HEC-Vortex gridded importer (`ras-commander-fast-dss`)
    powering `RasDss` and `HmsDss`, with crash-safe writes and DSS7 copy-out repair.

    [:octicons-arrow-right-24: DSS Engine guide](native-dss-engine.md) ·
    [Read/write backends](user-guide/dss-native-backend.md)

</div>

## Opt-In Compute-Pipeline Engines (Experimental)

<div class="grid cards" markdown>

-   <a id="mesh-engine"></a>**[Stage 0 · Mesh Engine (fast-mesh)](native-mesh-engine.md)** *(Opt-In)*

    ---

    <p align="center"><img src="../assets/ras-commander-fast-mesh_logo.svg" alt="RAS Commander Fast-Mesh: Native Rust Mesh Engine" width="260"></p>

    Standalone Rust 2D mesh generation (`ras-commander-fast-mesh`) reproducing HEC-RAS 7.0.1 and
    RAS2025 mesher rules; qualify per project with `RasEngineQualification.validate_mesh()`.

    [:octicons-arrow-right-24: Mesh Engine guide](native-mesh-engine.md) ·
    [Validation guide](user-guide/fast-mesh-validation.md)

-   <a id="preprocess-engine"></a>**[Stage 1 · Geometry Preprocessor (fast-preprocess)](native-preprocess-engine.md)** *(Experimental · Opt-In)*

    ---

    <p align="center"><img src="../assets/ras-commander-fast-preprocess_logo.svg" alt="RAS Commander Fast-Preprocess: Experimental Rust Geometry Preprocessor (Opt-In)" width="260"></p>

    Computes 2D/SA+2D/1D/pipe geometry property tables and standalone `build-hdf` (`0.2.0`),
    refusing unqualified components fail-closed. Validate with `GeomPreprocessor.validate_rust_equivalence()`.

    [:octicons-arrow-right-24: Preprocess Engine guide](native-preprocess-engine.md) ·
    [Developer docs](https://rascommander.info/fastpreprocess/)

-   <a id="precompute-engine"></a>**[Stage 2 · Plan Pre-Compute (fast-precompute)](native-precompute-engine.md)** *(Experimental · Opt-In)*

    ---

    <p align="center"><img src="../assets/ras-commander-fast-precompute_logo.svg" alt="RAS Commander Fast-Precompute: Experimental Rust Plan Pre-Compute Engine (Opt-In)" width="260"></p>

    Reproduces HEC-RAS "Completing Geometry, Flow and Plan" (`.pNN.tmp.hdf`, `.bNN`, `.xGG`) for
    fingerprinted qualified unsteady plans (`0.1.0`), refusing unqualified or modified inputs.

    [:octicons-arrow-right-24: Pre-Compute Engine guide](native-precompute-engine.md) ·
    [Developer docs](https://rascommander.info/fastprecompute/)

-   <a id="unsteady-engine"></a>**[Stage 3 · Unsteady Engine (fast-unsteady)](native-unsteady-engine.md)** *(Experimental · Opt-In)*

    ---

    <p align="center"><img src="../assets/ras-commander-fast-unsteady_logo.svg" alt="RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)" width="260"></p>

    `fast-unsteady` **v0.7.0** solves eligible 1D, 2D and coupled plans. It retries
    unconverged 2D steps by default and writes supported HEC-DSS 7 records in pure Rust.
    Check each plan with `RasValidate.compare_engines()`.

    [:octicons-arrow-right-24: Unsteady Engine guide](native-unsteady-engine.md) ·
    [Quiet-cloud benchmarks and Pareto figures](native-unsteady-engine.md#unsteady-benchmarks) ·
    [FloodProofs preprints](native-unsteady-engine.md#unsteady-research-paper) ·
    [Developer docs](https://rascommander.info/fastunsteady/)

</div>

## Summary Table

| Engine | Operation | Python entry points | Installation and status | Guide |
|---|---|---|---|---|
| **HDF Engine** (`fast-hdf`) | Read stored results, geometry, text and attributes; assemble mesh geometry | `Hdf*`, `fast_hdf` | `ras-commander-fast-hdf`; installed with RAS Commander on supported wheel platforms. Default `auto` mode retains h5py fallback. | [HDF Engine](native-hdf-engine.md) |
| **Mapping Engine** (`fast-map`) | Map computed physical 2D cells to Depth/WSE rasters using horizontal or sloping interpolation | `RasFim.map_horizontal_profiles`, `RasFim.map_sloping_profiles` | External `ras-commander-fast-map` crate and wheel (`ras-commander[fim]`). Explicit native mapping; no automatic Python fallback. | [Mapping Engine](native-mapping-engine.md) |
| **DSS Engine** (`fast-dss`) | Read and write DSS6 and DSS7 files without Java; import gridded data to DSS without HEC-Vortex | `RasDss` (`auto` uses it when installed; `java` keeps Java) | `ras-commander-fast-dss`; default dependency where wheels are published. | [DSS Engine](native-dss-engine.md) |
| **Mesh Engine** (`fast-mesh`, opt-in) | Stage 0: build 2D meshes with HEC-RAS 7.0.1 or RAS2025 mesher rules | `GeomMeshEngine.build_mesh`, `RasEngineQualification` | External `ras-commander-fast-mesh>=0.1.1,<0.2` on PyPI/crates.io. Opt-in; HEC-RAS remains the default. | [Mesh Engine](native-mesh-engine.md) |
| **Geometry Preprocessor** (`fast-preprocess`, **experimental, opt-in**) | Stage 1: compute 2D/SA+2D/1D/pipe geometry property tables and standalone `build-hdf` | `GeomPreprocessor.run_geometry_preprocessor(engine="rust" \| "auto")`, `RasCmdr.compute_plan(preprocess_engine=...)`, `GeomPreprocessor.validate_rust_equivalence` | External `ras-commander-fast-preprocess` **0.2.0** on PyPI/crates.io. **Experimental, opt-in only, not for regulatory use.** HEC-RAS remains the default. | [Preprocess Engine](native-preprocess-engine.md) |
| **Plan Pre-Compute** (`fast-precompute`, **experimental, opt-in**) | Stage 2: reproduce HEC-RAS "Completing Geometry, Flow and Plan" (`.pNN.tmp.hdf`, `.bNN`, `.xGG`) | External CLI (`fast-precompute capabilities` / `build`) | External `ras-commander-fast-precompute` **0.1.0** on GitHub. **Experimental, opt-in only, not for regulatory use.** HEC-RAS remains the default. | [Pre-Compute Engine](native-precompute-engine.md) |
| **Unsteady Engine** (`fast-unsteady`, **experimental, opt-in**) | Stage 3: solve qualified 1D (FD/FV), 2D (DW, SWE-ELM, SWE-LIA), and coupled 1D/2D unsteady plans | `RasCmdr.compute_plan(engine="rust")`, `RasValidate.compare_engines`, `RasFastUnsteady` | External `fast-unsteady` **[v0.7.0](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/releases/tag/v0.7.0)** with converged-by-default 2D stepping and pure-Rust HEC-DSS 7 output. **Experimental, opt-in only, not for regulatory use.** HEC-RAS remains the default. | [Unsteady Engine](native-unsteady-engine.md) · [Quiet-cloud benchmarks and Pareto figures](native-unsteady-engine.md#unsteady-benchmarks) · [FloodProofs papers](native-unsteady-engine.md#unsteady-research-paper) |
| **TauDEM Engine** (`taudem-fast`) | D8 stream links and catchments from a DEM (PitRemove, D8FlowDir, AreaD8, Threshold, StreamNet) | `RasTauDem.delineate`, `RasTauDem.get_taudem_info` | `taudem-fast` (GPL-3.0; 0.1.2 on PyPI/crates.io), installed with RAS Commander on Windows x64 and Linux x86_64. Does not replace a HEC-RAS stage. | [RasTauDem](api/terrain.md#rastaudem) |

## Cross-Engine Compatibility and Parity

- **[Native Engine Compatibility](engine-compatibility.md):** which HEC-RAS stage each engine
  replaces, the model features each supports or refuses, and benchmark model sets.
- **[Engine Parity by Model](engine-parity.md):** every published HEC-RAS, USGS, FEMA eBFE, and
  LWI model compared against native HEC-RAS, with each engine's recorded parity result.

<script>
(function () {
  var LEGACY_FRAGMENTS = {
    "hdf-engine": "../native-hdf-engine/",
    "native-rust-hdf-engine": "../native-hdf-engine/",
    "what-it-is-and-why": "../native-hdf-engine/#what-it-is-and-why",
    "installation": "../native-hdf-engine/#installation",
    "installing-the-extension": "../native-hdf-engine/#installing-the-extension",
    "verify-the-installation": "../native-hdf-engine/#verify-the-installation",
    "engine-modes": "../native-hdf-engine/#engine-modes",
    "what-is-identical-and-how-it-was-proven": "../native-hdf-engine/#what-is-identical-and-how-it-was-proven",
    "the-equivalence-contract": "../native-hdf-engine/#the-equivalence-contract",
    "performance": "../native-hdf-engine/#performance",
    "release-benchmark-public-methods": "../native-hdf-engine/#release-benchmark-public-methods",
    "geometry-convenient-or-fast": "../native-hdf-engine/#geometry-convenient-or-fast",
    "sessions-and-open-files": "../native-hdf-engine/#sessions-and-open-files",
    "large-reads": "../native-hdf-engine/#large-reads",
    "known-limitations-and-refusals": "../native-hdf-engine/#known-limitations-and-refusals",
    "troubleshooting": "../native-hdf-engine/#troubleshooting",
    "versions-and-licence": "../native-hdf-engine/#versions-and-licence",
    "mapping-engine": "../native-mapping-engine/",
    "mesh-engine": "../native-mesh-engine/",
    "mesh-installation": "../native-mesh-engine/#mesh-installation",
    "thread-scaling-and-peak-memory-public-ebfe-corpus": "../native-mesh-engine/#thread-scaling-and-peak-memory-public-ebfe-corpus",
    "preprocess-engine": "../native-preprocess-engine/",
    "preprocess-thread-scaling": "../native-preprocess-engine/#preprocess-thread-scaling",
    "preprocess-installation": "../native-preprocess-engine/#preprocess-installation",
    "precompute-engine": "../native-precompute-engine/",
    "precompute-scope": "../native-precompute-engine/#precompute-scope",
    "precompute-installation": "../native-precompute-engine/#precompute-installation",
    "unsteady-engine": "../native-unsteady-engine/",
    "unsteady-comparison-harness": "../native-unsteady-engine/#unsteady-comparison-harness",
    "unsteady-benchmarks": "../native-unsteady-engine/#unsteady-benchmarks",
    "unsteady-research-paper": "../native-unsteady-engine/#unsteady-research-paper",
    "unsteady-preprocessing": "../native-unsteady-engine/#unsteady-preprocessing",
    "unsteady-supported-inputs": "../native-unsteady-engine/#unsteady-supported-inputs",
    "unsteady-thread-scaling": "../native-unsteady-engine/#unsteady-thread-scaling",
    "unsteady-installation": "../native-unsteady-engine/#unsteady-installation",
    "dss-engine": "../native-dss-engine/",
    "dss-installation": "../native-dss-engine/#dss-installation",
    "gridded-import-and-tools": "../native-dss-engine/#gridded-import-and-tools",
    "dss-intended-differences": "../native-dss-engine/#dss-intended-differences",
    "dss-0-1-2": "../native-dss-engine/#dss-0-1-2",
    "dss-repair": "../native-dss-engine/#dss-repair",
    "dss-sessions": "../native-dss-engine/#dss-sessions",
    "dss-performance": "../native-dss-engine/#dss-performance",
    "dss-attributions": "../native-dss-engine/#dss-attributions"
  };
  var frag = (window.location.hash || "").replace(/^#/, "");
  if (frag && Object.prototype.hasOwnProperty.call(LEGACY_FRAGMENTS, frag)) {
    window.location.replace(LEGACY_FRAGMENTS[frag]);
  }
})();
</script>
