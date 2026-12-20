---
title: Native Rust Engines
description: RAS Commander's native Rust engines for HDF extraction, 2D flood inundation mapping, HEC-DSS, and the experimental opt-in compute pipeline (fast-mesh, fast-preprocess, fast-precompute, and fast-unsteady), with L1/L2 comparison harnesses and measured performance.
social_image: assets/ras-commander-rust-engines-dss_social.png
social_image_alt: "RAS Commander Native Rust Engines: FAST-HDF, FAST-MAP and FAST-DSS"
---
# Native Rust Engines

<p align="center"><img src="../assets/ras-commander-rust-engines-dss_logo.svg" alt="RAS Commander Native Rust Engines: FAST-HDF, FAST-MAP and FAST-DSS" width="450"></p>

RAS Commander ships two groups of native Rust engines:

- **Data, mapping, and terrain engines:** [HDF Engine](#hdf-engine) (`ras-commander-fast-hdf`, default `Hdf*` reader with automatic h5py fallback), [Mapping Engine](#mapping-engine) (`ras-commander-fast-map` via `RasFim`), [DSS Engine](#dss-engine) (`ras-commander-fast-dss` via `RasDss` and gridded import), and TauDEM (`taudem-fast` via `RasTauDem`).
- **Opt-in compute-pipeline engines (experimental, not for regulatory use):** [Mesh Engine](#mesh-engine) (`fast-mesh`, Stage 0), [Geometry Preprocessing Engine](#preprocess-engine) (`fast-preprocess`, Stage 1), [Plan Pre-Compute Engine](#precompute-engine) (`fast-precompute`, Stage 2), and [Unsteady Engine](#unsteady-engine) (`fast-unsteady`, Stage 3). **Native HEC-RAS stays the default for every stage.** The experimental engines are strictly **opt-in**, fail closed on unsupported features, and ship with side-by-side comparison harnesses — including `RasValidate.compare_engines()` / `harness/compare.py`, which runs native HEC-RAS against `fast-unsteady` and grades the result (**L1**, **L2**, **L3**, or **other / not at parity / refused**) — so engineers can decide whether outputs are fit for their **research and non-regulatory** uses.

| Engine | Operation | Python entry points | Installation and status |
|---|---|---|---|
| **HDF Engine** | Read stored results, geometry, text and attributes; assemble mesh geometry | `Hdf*`, `fast_hdf` | `ras-commander-fast-hdf`; installed with RAS Commander on supported wheel platforms. Default `auto` mode retains h5py fallback. |
| **Mapping Engine** | Map computed physical 2D cells to Depth/WSE rasters using horizontal or sloping interpolation | `RasFim.map_horizontal_profiles`, `RasFim.map_sloping_profiles` | External `ras-commander-fast-map` crate and wheel; the optional Python `fim` extra installs the wheel on supported platforms. Explicit native mapping; no automatic Python fallback. |
| **DSS Engine** (FAST-DSS) | Read and write DSS6 and DSS7 catalogs, time series, paired data and grids without Java; import gridded data to DSS without HEC-Vortex | `RasDss` (the default `auto` backend uses it when installed; `RasDss.backend = "java"` keeps Java) | `ras-commander-fast-dss` ([install](#dss-installation)); a default dependency where wheels are published. |
| **Mesh Engine** ([fast-mesh](#mesh-engine), opt-in) | Build 2D meshes with the HEC-RAS 7.0.1 or RAS2025 mesher rules | `GeomMeshEngine.build_mesh`, `RasEngineQualification` | External `ras-commander-fast-mesh>=0.1.1,<0.2` executable; published on PyPI and crates.io ([install](#mesh-installation)). Opt-in; HEC-RAS (`engine="native"`) remains the default. |
| **Geometry Preprocessing Engine** ([fast-preprocess](#preprocess-engine), **experimental, opt-in**) | Stage 1: compute geometry property tables for HEC-RAS 7.0.1/7.0.2 (2D face/cell tables, terrain mods, classification layers, mixed SA+2D; for 7.0.2, 1D XS/bridge/culvert/inline tables, connectivity, pipes, and standalone `build-hdf`) | `GeomPreprocessor.run_geometry_preprocessor(engine="rust" \| "auto")`, `RasCmdr.compute_plan(preprocess_engine=...)`, `GeomPreprocessor.compute_rust_experimental`, `GeomPreprocessor.validate_rust_equivalence` | External `ras-commander-fast-preprocess` **0.2.0** (`ras-preprocess`), published on PyPI, crates.io, and GitHub ([install](#preprocess-installation)). **Experimental, opt-in only, not for regulatory use.** HEC-RAS remains the default. |
| **Plan Pre-Compute Engine** ([fast-precompute](#precompute-engine), **experimental, opt-in**) | Stage 2: reproduce HEC-RAS "Completing Geometry, Flow and Plan" for qualified fingerprinted unsteady plans, writing `.pNN.tmp.hdf`, `.bNN`, and `.xGG` | External CLI (`fast-precompute capabilities` / `fast-precompute build`); no automatic RAS Commander hook yet | External `ras-commander-fast-precompute` **0.1.0** from [gpt-cmdr/ras-commander-fast-precompute](https://github.com/gpt-cmdr/ras-commander-fast-precompute) ([install](#precompute-installation)). **Experimental, opt-in only, not for regulatory use.** HEC-RAS remains the default. |
| **Unsteady Engine** ([fast-unsteady](#unsteady-engine), **experimental, opt-in**) | Stage 3: solve qualified 1D (FD/FV), 2D (DW, SWE-ELM, SWE-LIA), and coupled 1D/2D unsteady plans from a HEC-RAS pre-solve bundle | `RasCmdr.compute_plan(engine="rust")`, `RasValidate.compare_engines`, `RasFastUnsteady` | External `fast-unsteady` **0.2.0-exp** CLI from [gpt-cmdr/ras-commander-fast-unsteady](https://github.com/gpt-cmdr/ras-commander-fast-unsteady) ([install](#unsteady-installation)). **Experimental, opt-in only, not for regulatory use.** Includes native-vs-Rust L1/L2/L3 comparison harness; HEC-RAS (`engine="native"`) remains the default. |
| **TauDEM Engine** (taudem-fast) | D8 stream links and catchments from a DEM (PitRemove, D8FlowDir, AreaD8, Threshold, StreamNet), with the same rasters as C++ TauDEM | `RasTauDem.delineate`, `RasTauDem.get_taudem_info` | `taudem-fast` (GPL-3.0; 0.1.2 on PyPI and crates.io), installed with RAS Commander as `taudem-fast>=0.1.1,<0.2` on Windows x64 and Linux x86_64 ([RasTauDem](api/terrain.md#rastaudem)). `RasTauDem` uses it by default when it is found (`engine="auto"`) and C++ TauDEM otherwise. It does not replace a HEC-RAS stage. |

The HEC-RAS plan stage each engine replaces, the model features each one supports or
refuses, and the models each one was benchmarked on are in
[Native engine compatibility](engine-compatibility.md).

## Choose an engine workflow

For result extraction, keep using the existing `Hdf*` API. The
[HDF installation](#installation), [mode controls](#engine-modes),
[equivalence contract](#the-equivalence-contract) and [HDF benchmarks](#performance)
below describe the default native reader and its h5py reference path.

<a id="native-rust-hdf-engine"></a>

## HDF engine

<p align="center"><img src="../assets/ras-commander-fast-hdf_logo.svg" alt="RAS Commander Fast-HDF: Native Rust HDF Engine" width="450"></p>

RAS Commander reads HEC-RAS HDF files (plan results, geometry, terrain and
land-cover sidecars) through its native HDF engine, written in Rust. h5py
remains the reference implementation and serves every read the engine does
not. This page explains what the engine is, how it is installed and selected,
what "identical results" means and how that was proven, how fast it is, and
what it does not do. The remaining sections retain the detailed HDF guide and
its existing section links.

!!! info "Short version"
    - The native engine is ras-commander's **default HDF engine**. Its
      open-source (MIT) package, `ras-commander-fast-hdf`, is installed
      automatically by `pip install ras-commander` (0.107.1 and later; 0.108.0 and
      later install engine 0.2.x) on
      Windows x64, Linux x64 and macOS arm64. No extra is needed.
    - The default mode, `auto`, reads natively where the native path is
      qualified and uses h5py for any read the engine refuses. **Public
      results are identical to h5py**: same values, dtypes, columns, index,
      CRS, attributes and exceptions.
    - Calls that take noticeable time on large models are much faster than
      before the engine. On the largest test models, against ras-commander
      0.106.1: cell polygons 42×, per-cell and per-face summaries 10–16×,
      mesh time series 7–8×, and the fluvial-pluvial boundary 690× on an
      18,066-cell mesh (ras-commander 0.112.0, October 2026). Small calls stay
      within a few milliseconds (see [Performance](#performance)).
    - Set `RAS_COMMANDER_FAST_HDF=h5py` to switch the engine off. On
      platforms without a wheel the engine is not installed, and every read
      uses h5py automatically.

## What it is and why

For native 2D inundation mapping, the optional FIM engine uses this HDF reader
to stage model inputs, then reconstructs horizontal or sloping surfaces in Rust.
Depth-weighted sloping additionally requires the stored-corner reader capability.
See [depth-weighted mapping](native-mapping-engine.md#depth-weighted-sloping-faces) and
[five-model RASMapper comparison](development/fim-mapping-performance.md#depth-weighted-sloping-faces-engine-08)
for setup, retained Windows/Linux wheels, exact mask/value qualification, and
mapping times. Those mapping measurements are separate from the HDF-read
benchmarks on this page.

ras-commander's `Hdf*` classes originally read HDF5 only through h5py and the
HDF5 C library. The native engine replaces the *value reads* underneath those
classes, not the classes themselves:

- **Same public API.** No method was renamed or removed, and no positional
  parameter or default changed. Your code does not change.
- **One reader for numbers, text and attributes.** Numeric datasets, compound
  tables, fixed-length text (compute messages, timestamps, profile names) and
  attributes are decoded by the engine, then handed to the same pandas,
  xarray and GeoPandas construction code as before.
- **Mesh geometry in Rust.** 2D cell polygons are assembled natively, with the
  same ring order, vertex order and WKB as the Python polygonizer. Face lines
  are packed natively too, and every mesh's lines become Shapely geometry in
  one vectorized call (see [Geometry: convenient or fast](#geometry-convenient-or-fast)).
- **Hardened against damaged files.** The engine is written in safe Rust
  (`#![forbid(unsafe_code)]`), budgets every read before allocating, and turns
  a panic into a Python exception instead of a process crash. A truncated or
  corrupted HDF gives an ordinary exception; in `auto` mode it gives exactly
  the h5py outcome.

Why: faster bulk and sparse reads of large result datasets (especially
compressed 2D time series), fewer HDF5 C-library failure modes in long batch
jobs, and the same code path on Windows and Linux. The largest measured gains
are in the steps that dominate h5py-based extraction from large 2D models:
building cell polygons and reading time series from compressed meshes. That
makes it practical to extract results from many large models in one study,
for flood science, research and new kinds of analysis, with results that are
identical to the h5py reference.

The engine is not a general HDF5 library. It reads what HEC-RAS writes and
refuses anything it cannot reproduce exactly (see
[Limitations and refusals](#known-limitations-and-refusals)).

<a id="installing-the-extension"></a>

## Installation

The engine and its Python extension are open source (MIT) in their own
repository,
[gpt-cmdr/ras-commander-fast-hdf](https://github.com/gpt-cmdr/ras-commander-fast-hdf),
and published on PyPI as `ras-commander-fast-hdf` (and, from 0.2.0, on
crates.io as a Rust crate of the same name). ras-commander 0.107.1 and later
list it as a core dependency (0.108.0 and later: `>=0.2,<0.3`; 0.109.0 and later: `>=0.2.3,<0.3`; 0.112.0 and later: `>=0.2.5,<0.3`; 0.113.0 and later: `>=0.3.0,<0.4`; 0.117.0 and later: `>=0.5.0,<0.6`), limited by an environment marker to the
platforms that have wheels, so the normal install is enough:

```bash
pip install ras-commander
```

Wheels are published for CPython 3.10 and later (`abi3`):

| Platform | Wheel tag | Installed with ras-commander | Status |
|---|---|---|---|
| Windows x64 | `cp310-abi3-win_amd64` | Yes | Qualified |
| Linux x64 (glibc 2.28+, e.g. Rocky/RHEL 9, Ubuntu 20.04+) | `cp310-abi3-manylinux_2_28_x86_64` | Yes | Qualified |
| macOS arm64 (Apple silicon) | `cp310-abi3-macosx_*_arm64` | Yes | Builds and passes its tests, but not yet qualified on the HEC-RAS corpus |

Installing a wheel needs no Rust toolchain and no HDF5 C library.

**Other platforms.** On any other platform or interpreter (for example Linux
aarch64, macOS x86_64, Windows ARM64 or PyPy), pip does not install the
engine, and ras-commander uses h5py for every read with the same public
results. To use the engine there, build it from source, which needs Rust:
`pip install "ras-commander[fast]"` requests the engine without the platform
marker, so pip builds the source distribution. See
[Building](https://github.com/gpt-cmdr/ras-commander-fast-hdf/blob/main/docs/building.md)
in the extension's repository.

**Systems the marker cannot exclude.** The marker cannot test the C library
or the interpreter build. On Linux x64 with glibc older than 2.28 or with musl
(for example Alpine), and on free-threaded CPython builds, the marker matches
but no wheel does, so pip tries to build
the source distribution and fails without Rust. Either install a Rust
toolchain, or install ras-commander without its dependency list and add the
others yourself (`pip install h5py numpy pandas` followed by
`pip install --no-deps ras-commander`); ras-commander then uses h5py.

**The `fast` and `fast-hdf` extras** are no longer needed. They remain so that
existing install commands keep working; on the three wheel platforms they add
nothing. With ras-commander 0.107.0, which does not install the engine
automatically, use `pip install "ras-commander[fast]"` or
`pip install ras-commander-fast-hdf`.

### Verify the installation

```python
import ras_commander_fast_hdf as native
print(native.API_VERSION)      # 12 (0.5.0 and later; 11 before: no legacy mesh layouts)
print(native.ENGINE_COMMIT)    # Source revision of the installed engine
print(native.ENGINE_FEATURES)  # ('catalog', 'hdf', 'mesh', 'results')

from ras_commander import fast_hdf
print(fast_hdf.available())    # True
```

RAS Commander accepts the compatible extension contracts 11 and 12. API 12
adds native legacy mesh metadata support without changing the API 11 function
signatures. Published API 11 wheels retain their supported layouts; unsupported
legacy typed reads still raise in required-native mode. Other API versions are ignored
with one logged warning, and every read uses h5py; in `native` mode it raises
`FastHdfError` instead. `fast_hdf.available()` returns `False` in both cases.
If the extension is not installed at all, `available()` returns `False` and
every read uses h5py without a warning.

The legacy metadata compatibility build reads 2D area names from
`Geometry/2D Flow Areas/Names` when `Attributes` is absent. It qualifies the
physical-cell count from contiguous cell-face ranges: polygon cells must
precede the one-face boundary ghosts, with one range per stored cell center.
Ambiguous layouts raise instead of using a stale `Cell Maximum Index` or a
result width to infer the boundary. Both the Python fallback and native engine
apply this rule; a present `Attributes` table continues to take precedence.

## Engine modes

There are three modes. The environment variable selects the mode for every
routed read in the process; methods that take an `engine=` argument let you
choose per call.

| Mode | Behaviour | Use it for |
|---|---|---|
| `auto` (default) | Native first. **Any** native refusal or failure (unsupported layout, over-budget read, corrupt data, checksum error, contained panic) falls back to h5py for that read, so the public result or exception is the h5py one. Methods whose native path is not yet qualified run on h5py. | Normal use. |
| `h5py` | Never touches the native extension. Exactly the pre-engine behaviour. | Comparison, troubleshooting, or if you do not want native code in the process. |
| `native` | Native or fail: a refusal raises `FastHdfError` instead of falling back. | Qualification and testing; proving that a workflow really ran natively. |

### Environment variable

```powershell
$env:RAS_COMMANDER_FAST_HDF = "h5py"    # auto | h5py | native
```

```bash
export RAS_COMMANDER_FAST_HDF=h5py
```

| Value | Mode |
|---|---|
| unset, empty, `auto` (also `1`, `on`, `true`) | `auto` |
| `h5py` (legacy aliases `0`, `off`, `false`, `python`) | `h5py` |
| `native` (legacy aliases `required`, `rust`) | `native` |

An unrecognised value (for example a typo) is treated as `auto` and logged
once; it can never turn reads into empty results. Set the variable before the
first read; the value is read on each routed call.

### Per-call `engine=` argument

The methods that historically had their own backend switch take `engine=`
with the same three values, default `"auto"`:

- `HdfMesh.get_mesh_cell_polygons` and `HdfMesh.diagnose_mesh_cell_polygons`
- `HdfFluvialPluvial.calculate_fluvial_pluvial_boundary` and
  `HdfFluvialPluvial.generate_fluvial_pluvial_polygons`

```python
from ras_commander import HdfMesh
cells = HdfMesh.get_mesh_cell_polygons("model.p01.hdf")                   # auto
cells = HdfMesh.get_mesh_cell_polygons("model.p01.hdf", engine="h5py")    # reference path
```

An explicit `engine="h5py"` or `engine="native"` overrides the environment
variable for that call. `engine="auto"` follows the environment variable, so
`RAS_COMMANDER_FAST_HDF=h5py` turns native off everywhere.

The fluvial/pluvial methods record what ran in
`result.attrs["fluvial_engine"]` (`requested`, `used`, and the fallback reason
when `auto` used the Python reference). Native kernel timings and counts
(`attrs["fluvial_native"]`) are attached only with `diagnostics=True`.

**Mesh polygon diagnostics are opt-in.** `get_mesh_cell_polygons` attaches the
per-cell `cell_polygon_diagnostics` records only with `diagnostics=True`
(default `False`). Geometry, `mesh_name` and `cell_id` do not depend on this
flag.

## What is identical, and how it was proven

### The equivalence contract

In `auto` mode, every public `Hdf*` method returns what it returns in `h5py`
mode:

- the same values, bit for bit (floating-point values are not recomputed;
  they are the stored bytes);
- the same dtypes, including `datetime64[ns]` timestamps (and `[us]` beyond
  2262), stored byte order and fixed-string types;
- the same columns, index, row order, CRS and `attrs`;
- the same geometry, compared as WKB (ring orientation, ring start vertex and
  vertex order included);
- the same exception type and message when the h5py path raises.

The engine never "repairs" data that h5py would return differently. When it
cannot reproduce the h5py result exactly, it refuses, and `auto` uses h5py.

### Qualified methods

A method runs natively in `auto` mode only when the test corpus has shown that
its native output is identical to h5py. Methods that are not yet qualified run
on h5py in `auto` mode (they still work; they are just not faster). The table
below lists each public method and its status in this release.

<!-- QUALIFIED_METHODS_TABLE -->

Evidence: the release gate route suites on the final branch (route-1 and extents: gate1; route-2: the
requalification run on the full corpus manifest, 137 fixtures).
A *case* is one public method or one parameterised variant of it. *Qualified* means at
least one real fixture made a native read and returned a result identical to h5py
(values, dtypes, columns, index, attrs, CRS, exceptions). Cases with no native-identical
fixture run on h5py in auto mode until a fixture proves them
(`ras_commander.fast_hdf.UNQUALIFIED_NATIVE`, decorator `h5py_until_qualified`).

| Class | Cases qualified native | Native-identical method x fixture pairs | Cases running on h5py in auto |
|---|---:|---:|---:|
| `HdfBase` | 11 | 244 | 0 |
| `HdfBndry` | 7 | 40 | 0 |
| `HdfChannelCapacity` | 4 | 58 | 0 |
| `HdfCompletion` | 1 | 53 | 0 |
| `HdfHydraulicTables` | 3 | 66 | 0 |
| `HdfInfiltration` | 14 | 148 | 0 |
| `HdfLandCover` | 15 | 466 | 0 |
| `HdfMesh` | 15 | 168 | 1 |
| `HdfPipe` | 22 | 191 | 0 |
| `HdfPlan` | 12 | 657 | 0 |
| `HdfProject` | 7 | 175 | 0 |
| `HdfPump` | 5 | 33 | 0 |
| `HdfResultsAnalysis` | 2 | 14 | 0 |
| `HdfResultsBreach` | 4 | 92 | 0 |
| `HdfResultsMesh` | 24 | 277 | 0 |
| `HdfResultsPlan` | 15 | 312 | 0 |
| `HdfResultsProducts` | 1 | 13 | 0 |
| `HdfResultsQuery` | 12 | 192 | 0 |
| `HdfResultsSediment` | 6 | 28 | 0 |
| `HdfResultsXsec` | 4 | 24 | 0 |
| `HdfStorageArea` | 6 | 129 | 0 |
| `HdfStruc` | 6 | 214 | 0 |
| `HdfStruc1D` | 1 | 10 | 0 |
| `HdfUtils` | 4 | 248 | 0 |
| `HdfXsec` | 10 | 181 | 0 |
| **Total** | **211** | **4033** | **1** |

Public methods running on h5py in auto mode (no corpus fixture made a native read that could prove them:
their data is absent from every fixture, or they read only metadata):


`HdfMesh.get_mesh_geometry_inventory`, `HdfResultsSediment.is_sediment_plan` and
`HdfResultsSediment.get_sediment_mesh_areas` read only HDF metadata (group membership)
through h5py and have no native read path, so they are not marked.
Internal helpers outside `ras_commander/hdf` are marked the same way (see
`UNQUALIFIED_NATIVE`).
<!-- /QUALIFIED_METHODS_TABLE -->

### How it was proven

The release gate (engine `3c2d479`, bridge API 11, pandas 2.3.2, numpy 2.3.3,
h5py 3.14.0, Windows) ran these equivalence suites. Each routed case is run in
`h5py`, `auto` and `native` mode and compared; a case passes only if the
native read was actually made *and* its public result equals the h5py result.

| Suite | What it covers | Result |
|---|---|---|
| Existing native contract tests | bridge, sessions, conservatism | 178 passed, 84 skipped |
| Quarantine | mesh-result layouts held back from earlier releases | 51 passed |
| Route 1 | 2D mesh geometry and results, 1D geometry, cross-section results, structures | 2,119 passed, 3 skipped |
| Route 2 | pipes, pumps, reference lines/points, breach, plan metadata, land cover, infiltration, terrain, sediment, encroachments, steady output | 5,635 passed |
| Route 3 | 2D mesh series domains (`Location` rule, legacy layouts) | 100 passed, 159 skipped |
| Extents | project extents, point/profile queries, max depth, raster products | 1,220 passed, 12 skipped |
| Non-HDF modules | HDF reads made outside `ras_commander.hdf` (131 call sites in 60 modules) | 3,868 passed, 510 skipped |
| Fluvial/pluvial | native classification and boundary lines vs the order-invariant reference | 98 passed, 22 skipped |

Skips are fixtures that do not contain the data a case needs (for example a
1D-only geometry for a 2D method). In total 4,415 (method, fixture) pairs were
recorded as "native read made and identical to h5py", and every injected
native failure was confirmed to give the h5py outcome in `auto` and
`FastHdfError` in `native`.

**Fixture corpus.** About 65 real HEC-RAS HDF files plus 8 crafted excerpts:

- HEC-RAS example projects computed with HEC-RAS 6.6 and 7.0.1 (Bald Eagle
  Creek, Muncie, Davis storm system, Baxter, Beaver bridge, ConSpan culvert,
  Orleans urban model, inline gated spillways, junctions, lateral structures,
  encroachments, water quality, Weise and MBex sediment, Chippewa 2D);
- reference-line and reference-point variants of Bald Eagle dam break;
- geometry, terrain, land-cover, soils and infiltration sidecar HDFs;
- large production models: `BaldEagleDamBrk.p07` (87,039 cells, 865 output
  times, 460 MB), the FEMA eBFE Austin-Oyster HEC-RAS 5.0.7 plan
  `AustinOyster.p03` (1,872,746 cells, 3.2 GB), Homewood (68,743 cells) and the
  Glaise Creek eBFE model (Source: FEMA estimated Base Flood Elevation (eBFE)
  program);
- crafted excerpts with invalid `Location` attributes, missing time axes, wrong
  counts and missing geometry, to prove that error behaviour is identical.

**Damaged and hostile files.** An independent QA re-check of the engine ran
265 public-API calls on crafted malformed files (each in its own process), a
fuzzing pass, and about 1.16 million concurrent native calls, including files
being corrupted and truncated while they were read. No call aborted the
process; every one returned a value or raised an ordinary Python exception.

**Notebooks.** The 31 Tier 1A example notebooks ran in `h5py`, `auto` and
`native` mode with zero errors in every mode. The remaining output differences
were traced to a harness artifact (an extra internal call shifting the call
log) and to polygon ring order, which was fixed in engine API 10 and confirmed
identical on 87,039 / 28,449 / 5,391 / 2,716-cell meshes. A re-run of Tier 1A
on the final combined release, and the Tier 1B and Tier 2 notebooks, are
pending.

## Performance

### Release benchmark (public methods)

Measured on October 30, 2026 on a Windows workstation (CLB01, Intel Core
i7-11700K, 8 logical CPUs) after a quiet-machine check: **ras-commander
0.106.1**, the last release before the native engine and the vectorization
work, installed without the engine (pure h5py), against **ras-commander
0.112.0 with ras-commander-fast-hdf 0.2.5**, measured as the release
candidates the release gate qualified (ras-commander `29a2085ef`, engine wheel
built from `4013987`); 0.112.0 also contains #750, which changes none of the
measured methods. All columns ran on the same Python 3.13.9, numpy 2.3.3,
pandas 2.3.2, h5py 3.14.0 and Shapely 2.1.2, measuring 20 public methods on 9
HEC-RAS result files. Each measurement used a fresh process, with three timed
processes per column. Every result was hashed: in 0.112.0 it was identical in
`h5py`, `auto` and `native` mode, and identical to ras-commander-fast-hdf
0.2.4. The full tables, charts, the load during the run and the method are on
the extension's [Performance](https://rascommander.info/fasthdf/performance/)
page.

**Calls that take 100 ms or more with 0.106.1 on the largest test model**,
repeat calls on that model, ranked by the 0.106.1 time:

| Method | Largest test model | 0.106.1 | 0.112.0 `auto` | Speed-up vs 0.106.1 | Native vs h5py (0.112.0) |
|---|---|---:|---:|---:|---:|
| `HdfFluvialPluvial.calculate_fluvial_pluvial_boundary` | BaldEagleDamBrk.p03 (18,066 cells) | 164,253 ms | 238 ms | **690×** | 7.4× |
| `HdfMesh.get_mesh_cell_polygons` | Glaise Creek (582,931 cells) | 37,853 ms | 906 ms | **41.8×** | 25.9× |
| `HdfResultsMesh.get_mesh_max_face_v` | Glaise Creek (1,393,564 faces) | 16,270 ms | 1,242 ms | **13.1×** | 1.1× |
| `HdfMesh.get_mesh_cell_faces` | JUL2020_D100RAS.p04 (705,332 faces) | 7,713 ms | 403 ms | **19.2×** | 1.1× |
| `HdfResultsMesh.get_mesh_max_ws` | Glaise Creek (582,934 cells) | 4,509 ms | 440 ms | **10.3×** | 1.1× |
| `HdfMesh.get_mesh_cell_points` | Glaise Creek (586,935 cells) | 4,086 ms | 252 ms | **16.2×** | 1.1× |
| `HdfResultsMesh.get_mesh_max_depth` | JUL2020_D100RAS.p04 (340,248 cells) | 3,258 ms | 262 ms | **12.5×** | 2.5× |
| `HdfResultsMesh.get_mesh_summary` (maximum face velocity) | BaldEagleDamBrk.p07 (177,301 faces) | 2,209 ms | 177 ms | **12.5×** | 1.2× |
| `HdfResultsMesh.get_mesh_timeseries` (face velocity) | BaldEagleDamBrk.p07 (865 × 177,301) | 1,521 ms | 187 ms | **8.1×** | 7.7× |
| `HdfResultsMesh.get_mesh_timeseries` (water surface) | BaldEagleDamBrk.p07 (865 × 87,039) | 1,464 ms | 210 ms | **7.0×** | 6.5× |
| `HdfResultsMesh.get_mesh_cells_timeseries` (one cell) | BaldEagleDamBrk.p07 (87,039 cells) | 1,348 ms | 188 ms | **7.2×** | 7.3× |

Glaise Creek is the Glaise Creek–White River model (1101001306.p01) from
FEMA's estimated Base Flood Elevation (eBFE) program; BaldEagleDamBrk.p03 is
the single 2D area plan of HEC's BaldEagleCrkMulti2D example. On
BaldEagleDamBrk.p07 (87,039 cells) the fluvial-pluvial boundary did not finish
with 0.106.1 within 30 minutes; 0.112.0 takes 927 ms in `auto` mode.

- **Speed-up vs 0.106.1** is what you notice after upgrading. **Native vs
  h5py** (0.112.0 in h5py mode ÷ `auto` mode) is the Rust engine's share. Where
  it is about 1.0× but the speed-up is large, the gain is from vectorizing
  ras-commander itself (face lines and points built in one Shapely call,
  geometry joined by position, summary times converted once per distinct
  value), so h5py mode gets it too. The remaining time in those calls is
  mostly building the Shapely geometry, which is the same in both modes.
- **Engine 0.2.5 against 0.2.4:** the same ras-commander with the published
  ras-commander-fast-hdf 0.2.4 in native mode differs from 0.2.5 only in the
  engine. Over the 58 cases, the geometric mean of the 0.2.5 ÷ 0.2.4
  repeat-call ratios is 0.98. Two cases that looked slower were timed again
  in eight alternating rounds and are within noise.
- **Small calls** (under 100 ms even on the largest models: structures,
  boundary lines, run statistics, timestamps and the like) stay within a few
  milliseconds of 0.106.1 either way; opening the file and building the
  result dominate them. Their absolute times are on the
  [Performance](https://rascommander.info/fasthdf/performance/#small-calls-under-100-ms)
  page.
- Timings were taken with the files in the operating system's cache.

### Geometry: convenient or fast

Per-cell and per-face result readers (`get_mesh_max_ws`, `get_mesh_max_face_v`,
`get_mesh_max_depth` and the others listed in [HDF API](api/hdf.md)) have two
outputs:

| Output | Call | Returns | Use it when |
|---|---|---|---|
| **Convenient** (default) | `include_geometry=True` | GeoDataFrame: every row carries its cell-center point or face line, with the CRS | you want a layer to map or export in one call |
| **Fast** | `include_geometry=False` | pandas DataFrame with the same rows, order, values, dtypes and `attrs`, keyed by `mesh_name` plus `cell_id` or `face_id`; no GeoPandas or Shapely needed | you only need the numbers, or you read several results of one model |

For several results of one model, read the geometry **once** and join each
fast table to it. `HdfMesh.get_mesh_cell_faces` (face lines) and
`HdfMesh.get_mesh_cell_points` (cell centers; pass `include_ghost_cells=False`
to match the default ghost-free cell results) return exactly the geometry the
convenient output attaches:

```python
from ras_commander import HdfMesh, HdfResultsMesh

faces = HdfMesh.get_mesh_cell_faces(plan_hdf)                      # once
vmax = HdfResultsMesh.get_mesh_max_face_v(plan_hdf, include_geometry=False)
vmin = HdfResultsMesh.get_mesh_min_face_v(plan_hdf, include_geometry=False)
face_results = (faces.merge(vmax, on=["mesh_name", "face_id"])
                     .merge(vmin, on=["mesh_name", "face_id"]))    # GeoDataFrame

cells = HdfMesh.get_mesh_cell_points(plan_hdf, include_ghost_cells=False)
wse = HdfResultsMesh.get_mesh_max_ws(plan_hdf, include_geometry=False)
cell_results = cells.merge(wse, on=["mesh_name", "cell_id"])
```

**How the convenient output is built.** Geometry is no longer built one
Shapely object per row. Each mesh's face lines are packed into coordinate and
offset buffers and turned into lines by one `shapely.from_ragged_array` call;
cell-center points use one `shapely.points` call. In `auto` and `native`
mode the native engine builds the face-line buffers
(`HdfSession.read_mesh_face_lines`, ras-commander-fast-hdf 0.2.3 and later); with
h5py, or an older extension, NumPy builds the same buffers. A layout that
neither builder can prove identical to the per-face loop (for example a
negative endpoint index, an out-of-range perimeter span or a non-finite
coordinate) keeps the per-face loop; in `native` mode an engine refusal raises
`FastHdfError`. The geometry is identical in every case: WKB, coordinate order
and validity were compared on all 139 release-gate fixtures in `h5py`, `auto`
and `native` mode. The fast output is still the faster of the two, because it
builds no geometry at all.

The convenient output's current timings are in the
[release benchmark](#release-benchmark-public-methods) above
(`get_mesh_max_face_v`, `get_mesh_max_ws`, `get_mesh_summary`,
`get_mesh_cell_points`).

The figures below come from the earlier engine performance work. They measure
the **HDF read layer** (the reads under the public methods), not complete
public calls.

### Earlier evidence: read layer, Linux

Measured on `clb12-fim-hpc` (Rocky Linux 9, 8 vCPU Xeon W-1370P, 24 GiB, local
XFS), as an exclusive Slurm job, October 2026, with an earlier engine build
(bridge API 8). Each value is the median of 7 interleaved rounds; every output
hash was identical between native and h5py. "Fresh" opens the file for the
read; "reused" reads again through an open handle.

| Fixture | Read pattern | h5py fresh ms | native fresh ms | Native faster by |
|---|---|---:|---:|---:|
| BaldEagleDamBrk.p07 (87k cells) | whole 2D series (Water Surface) | 2,527 | 389 | 6.5x |
| BaldEagleDamBrk.p07 | whole dataset | 1,293 | 125 | 10.4x |
| BaldEagleDamBrk.p07 | 500 cells x 24 times, 10 repeats | 385 | 55 | 6.9x |
| BaldEagleDamBrk.p07 | one cell, full history | 1,265 | 851 | 1.5x |
| BaldEagleDamBrk.p07 | maximum WSE summary | 8.3 | 5.3 | 1.6x |
| Glaise Creek eBFE model | face area tables | 514 | 67 | 7.7x |
| Glaise Creek eBFE model | 500 cells x 24 times, 10 repeats | 1,947 | 255 | 7.6x |
| BaldEagleDamBrk.p18 (5k cells) | whole 2D series | 187 | 262 | 0.7x (slower) |
| BaldEagleDamBrk.p18 | one boundary-condition series | 3.1 | 14.9 | 0.2x (slower) |
| AustinOyster.p01 (3.6k cells) | maximum WSE summary | 2.1 | 3.3 | 0.6x (slower) |

Across all 45 measured patterns (9 workloads on 5 fixtures):

- **fresh reads:** native had the lower median in 36 of 45 patterns against
  default h5py, and in 35 of 45 against h5py with a 64 MiB chunk cache;
- **reused handles:** native had the lower median in 29 of 45 against default
  h5py, but only 21 of 45 against h5py with a 64 MiB chunk cache.

### Earlier evidence: reads above 2 GiB, Windows

Whole-dataset reads on this release's engine (`3c2d479`), one process per run;
cold = first run (OS file cache cold), warm = second run. SHA-256 of every
result was identical between h5py and native.

| Dataset | Storage | Size | h5py s cold / warm | native s cold / warm |
|---|---|---|---|---|
| synthetic 288 x 2,097,152 float32 | gzip, chunked | 2.25 GiB | 9.04 / 6.24 | 2.58 / 2.48 |
| synthetic 640 x 2,097,152 float32 | gzip, chunked | 5.0 GiB | 20.61 / 13.62 | 5.15 / 4.80 |
| BaldEagleDamBrk.p07 Face Velocity (865 x 177,301) | gzip, chunked | 0.57 GiB | 1.54 / 1.53 | 0.88 / 0.96 |
| synthetic 288 x 2,097,152 float32 | contiguous | 2.25 GiB | 5.87 / 0.67 | 3.84 / 3.75 |
| synthetic 640 x 2,097,152 float32 | contiguous | 5.0 GiB | 13.41 / 1.82 | 7.64 / 8.04 |

### Where native is faster, equal or slower, and why

- **Faster: bulk and sparse reads of compressed result data.** HEC-RAS stores
  2D time series gzip-compressed in chunks. The engine decompresses chunks in
  parallel and gathers only the requested cells from each decoded chunk, where
  h5py decompresses chunk by chunk on one thread. This is where the 6-10x
  read-layer gains above come from, and it grows with model size.
- **Faster: first read of a large file.** The engine caches the file's layout
  (group names, heaps, dataset descriptors) per session, so metadata-heavy
  operations on large models are much cheaper on first touch (an internal
  catalogue scan of a 340,000-cell HEC-RAS 5.0.7 plan went from 30.5 s to
  0.21 s during the engine performance work).
- **Equal: most of a public call is not the read.** Public methods build
  pandas, xarray and GeoPandas objects (cell points and polygons, CRS
  resolution, timestamp conversion). That code runs the same in both modes,
  so a method's end-to-end native gain is smaller than its read gain, and on
  small models it can be negligible. ras-commander 0.109.0 and 0.110.1
  vectorized much of it, which made those calls faster in h5py mode too (see
  the [release benchmark](#release-benchmark-public-methods)).
- **Slower: very small reads, and reused h5py handles.** For reads of a few
  milliseconds (single boundary-condition series, small summaries on
  3-5k-cell models), the engine's fixed per-read cost (selection checks,
  typed-layout validation, session setup) can exceed h5py's. With a handle
  held open and a large chunk cache, h5py serves sub-millisecond repeat reads
  from memory, and native has no advantage there.
- **Slower: uncompressed (contiguous) data from a warm OS cache.** h5py copies
  contiguous data straight from the page cache (0.67 s for 2.25 GiB warm),
  while the native block path takes about 3.8 s. Native is still faster cold.
  For this reason contiguous reads above the 2 GiB budget go to h5py in
  `auto` mode.

## Sessions and open files

The engine reads through a session that holds the HDF file open. By default:

- a session opens inside the first public `Hdf*` call that needs it, is shared
  by every read of that call, and **closes when the call returns** (also when
  it raises);
- a read outside any public call (direct use of `fast_hdf`, or a lazy iterator
  such as `HdfResultsMesh.iter_mesh_timeseries` or `HdfResultView.iter_batches`
  consumed after its call returned) opens and closes its own session.

So no HDF stays open after an `Hdf*` method returns. Renaming, deleting,
replacing or re-extracting a project folder works exactly as without the
engine, which matters on Windows and on network shares, where an open file
blocks these operations.

`RAS_COMMANDER_HDF_SESSION_CACHE` changes the trade-off:

| Value | Behaviour |
|---|---|
| unset or `1` (default) | One session per public call, as above. |
| `0` | Open and close the file around every individual native read (slowest). |
| `persist` | Keep up to four sessions open across public calls (fastest for many repeated calls on the same files). Call `fast_hdf.close_sessions()` (or `close_sessions(path)`) before moving, replacing or deleting the files and before running HEC-RAS. `RasCmdr.compute_plan()` already does this. |

Keeping sessions across calls (`persist`) saves a few percent on repeated
reads of one file; the default favours never holding a file open.

**Rewriting an HDF during a public call.** An HDF's size and modification time
identify its cached session and typed results. They are read once per native
read (one `read_typed`, `read_attrs` or typed engine call, which may look them
up several times) and again by the next read. So an HDF rewritten in the middle
of a public call is read anew by every later read of that call. That covers an
in-place `h5py` write, a replacement after `fast_hdf.release_native_sessions(path)`,
and HEC-RAS or RAS Mapper rewriting the file in another process, as
ras-commander's own breakout and remesh workflows do. A writer that replaces or
renames a file must still call `release_native_sessions` first (Windows refuses
to replace a mapped file); ras-commander's own writers do.

## Large reads

- **Per-call budget.** The engine refuses any single read larger than 2 GiB
  *before allocating*, so a damaged or crafted header cannot make it reserve
  memory the file does not hold.
- **Chunked, compressed datasets above 2 GiB** (the usual layout of large 2D
  time series) are read natively as bounded 256 MiB hyperslab blocks, aligned
  to the stored chunks, into one NumPy array. The result is the array h5py
  returns.
- **Plausibility check.** Before the output is allocated, the declared size is
  checked against the storage the file really holds: contiguous data must be
  allocated and inside the file; chunked data must not decode to more than its
  stored bytes allow for its filters (deflate at most 1,100x, LZ4 256x, n-bit
  64x; scale-offset, szip and unknown filters cannot be bounded and are
  refused); at most 2 GiB may come from the fill value of unallocated chunks.
- **Contiguous (uncompressed) datasets above 2 GiB** go to h5py in `auto`
  mode, because h5py's direct copy from the OS page cache is faster for them
  (see [Performance](#performance)). In `native` mode they raise
  `FastHdfError`.
- **Memory.** A native read above the budget peaks about 0.4 GiB (compressed)
  to 0.8 GiB (contiguous) above h5py: the output array plus block buffers in
  flight.

No HEC-RAS model in the test corpus comes close to the budget: the largest
single dataset is 585 MiB (`BaldEagleDamBrk.p07` face velocity).

## Known limitations and refusals

The engine refuses, rather than approximates, anything it cannot reproduce
exactly. In `auto` mode each of these reads uses h5py; in `native` mode it
raises `FastHdfError`.

| Case | Behaviour |
|---|---|
| **Variable-length strings** (datasets and attributes) | Not decoded natively. Variable-length text datasets and all-text identity tables (for example cross-section River/Reach/RS rows) are read through h5py in every mode, as metadata. Variable-length, compound and enum *attributes* fall back. |
| **Big-endian datasets** | Keep their h5py path at any size. |
| **Virtual, external and SWMR datasets** | Refused. |
| **2 GiB per-call budget** | See [Large reads](#large-reads). The budget cannot be changed from Python in this release. |
| **Unsupported selections** | Basic slices and single increasing integer index vectors are read natively. Field names, boolean masks and other fancy indexing stay on h5py. Invalid selections raise h5py's own exception in every mode. |
| **Group walks, `in` checks, shape probes** | Always h5py. `native` mode guarantees native *value and attribute* reads, not that h5py is never opened. |
| **Fluvial/pluvial with `delta_t=0`** | Not supported natively (the native kernel would mark equal-time cell pairs ambiguous; the reference marks nothing). `auto` uses the Python reference. Native is also refused when a mesh lacks `Faces Cell Indexes` or when the cell set differs from the one the reference can polygonize. Cells with invalid geometry (for example cells whose curved faces cross another cell boundary): the boundary runs natively, deciding for each such cell with the reference polygonizer's own rule whether the reference leaves it out (no polygon) and then dropping its cell pairs as the reference does; the polygons are refused. |
| **Mesh polygon diagnostics** | Automatic mode returns the native polygons only when their diagnostic records, warnings and `strict` outcome are provably the Python polygonizer's. Ambiguous or multi-polygon cells and other edge cases use the Python polygonizer. In `native` mode, the diagnostics records of a `no_polygon` cell can carry extra `native_reason_code`/`reason` keys. Diagnostics are attached only with `diagnostics=True`. |
| **Mesh face lines** | `auto`/`native` build face lines from native buffers only when each face table is `(rows, 2)`, the tables have one row per face, every endpoint index and perimeter span is in range, counts are not negative and coordinates are finite. Otherwise `auto` builds them in NumPy or with the per-face loop (same geometry); `native` raises `FastHdfError`. |
| **Methods not yet qualified** | Run on h5py in `auto` mode; see the [qualified-methods table](#qualified-methods). |

Other notes:

- A panic inside the extension is contained and raised as `FastHdfPanicError`,
  but Rust still prints its default "thread ... panicked at ..." line to
  stderr. In `auto` mode the read then completes on h5py.
- The engine only reads. Every HDF write in ras-commander still uses h5py.

## Troubleshooting

**`FastHdfError: Native read failed ...`** You are in `native` mode (through
`RAS_COMMANDER_FAST_HDF=native`/`required` or `engine="native"`) and the engine
refused a read. The message names the dataset and the reason (over budget,
unsupported layout, corrupt data). Use `auto` to fall back to h5py, or report
the file if you expected it to be supported. `FastHdfError` is importable from
`ras_commander.fast_hdf`.

**`FastHdfPanicError`** (a subclass of `FastHdfError`) means the extension hit
an internal error and contained it. The session survives, and in `auto` mode
the read is served by h5py. In `native` mode it is raised. Please report it
with the file and the call.

**Force h5py.** To rule the engine out of any problem:

```powershell
$env:RAS_COMMANDER_FAST_HDF = "h5py"
```

or pass `engine="h5py"` to the methods that take it. If the problem persists
in `h5py` mode, it is not an engine problem.

**See which backend served a read.** `fast_hdf.trace_reads()` is a context
manager that records the backend of each routed read (`native-typed`,
`native-generic`, `h5py`, `h5py-fallback`, ...). It is a diagnostic aid, not a
complete I/O audit:

```python
from ras_commander import HdfResultsMesh, fast_hdf
with fast_hdf.trace_reads() as records:
    HdfResultsMesh.get_mesh_max_ws("model.p01.hdf")
print({r["backend"] for r in records})
```

**The extension is installed but not used.** Check
`ras_commander_fast_hdf.API_VERSION` (must be 11 or 12) and the log for "Ignoring
incompatible ras-commander-fast-hdf extension". Also check that
`RAS_COMMANDER_FAST_HDF` is not set to `h5py`/`0`.

**A project folder cannot be renamed or deleted on Windows.** With default
settings no HDF stays open after a call returns. If you set
`RAS_COMMANDER_HDF_SESSION_CACHE=persist`, call `fast_hdf.close_sessions()`
first.

## Versions and licence

| Component | Documented HDF qualification baseline |
|---|---|
| Engine | `ras-commander-fast-hdf` crate 0.2.0 ([crates.io](https://crates.io/crates/ras-commander-fast-hdf); source in [gpt-cmdr/ras-commander-fast-hdf](https://github.com/gpt-cmdr/ras-commander-fast-hdf)), engine API 10 |
| Bridge | Python package `ras-commander-fast-hdf` 0.2.0 (module `ras_commander_fast_hdf`), `API_VERSION` 11, text API 1, features `catalog, hdf, mesh, results`, `ENGINE_COMMIT` = the commit of tag `v0.2.0` |
| ras-commander | 0.108.0 and later require `ras-commander-fast-hdf>=0.2,<0.3` and bridge API 11; 0.109.0 and later require `>=0.2.3,<0.3`; 0.112.0 and later require `>=0.2.5,<0.3`; 0.113.0 and later require `>=0.3.0,<0.4` (bridge API 11 unchanged); 0.117.0 and later require `>=0.5.0,<0.6` (bridge API 12, the first published build with the legacy mesh layouts) |
| Wheels | On PyPI: Windows `cp310-abi3-win_amd64`, Linux `cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64` and `cp310-abi3-musllinux_1_2_x86_64`, macOS `cp310-abi3-macosx_11_0_arm64` (not yet qualified); source distribution |

`ENGINE_COMMIT` is the commit of the ras-commander-fast-hdf repository the
wheel was built from. Internal wheels built before the engine was published
report `0b024adc7857e9fb2d364997ad002e01a939cec1`; their engine source is
identical to 0.1.0.

The engine and extension are released under the MIT licence, copyright CLB
Engineering Corporation. The wheel's `.dist-info/licenses/` folder contains
`THIRD-PARTY-NOTICES.md`, which lists every Rust crate linked into the
extension with its licence text, and the licence files of the engine,
ras-commander (`ras-commander-fast-hdf-LICENSE.txt` is the engine's), the embedded
`hdf5-reader` (MIT), `freestiler` (ISC/MIT) and `i_float`/`i_overlay`. Keep these files with any copy of the wheel you
redistribute.

Report engine problems (a refusal you did not expect, a crash, a difference
from h5py) at
[ras-commander-fast-hdf issues](https://github.com/gpt-cmdr/ras-commander-fast-hdf/issues).

## Mapping engine

For inundation catalogs, use the [Mapping Engine guide](native-mapping-engine.md).
Mapping supports bounded shared-timestep/window caches and
optional native terrio GeoTIFF delivery. The
[retained-state measurements](development/fim-mapping-performance.md#retained-state-and-native-output-optimization)
separate complete catalog calls from repeated warm-context requests.
It covers horizontal, cell-corner sloping and depth-weighted cell-face mapping,
bbox/polygon masks, shared terrain, bounded timestep concurrency, and reusable
prepared inputs. `RasFim.map_catalog()` schedules known reach/timestep groups
with shared model state, bounded staging and optional CPU-partitioned workers;
see [reach/timestep catalogs](native-mapping-engine.md#schedule-reachtimestep-catalogs).
These methods map already-computed hydraulics; they do not
run the HEC-RAS hydraulic solver. Models containing 1D river or cross-section
elements are rejected, and standalone storage-area surfaces are outside the
physical-2D mapping scope.

The [mapping comparison report](development/fim-mapping-performance.md)
measure complete mapping calls against native RAS Mapper, separately from HDF
read timings. Matching requires the same interpolation options and effective
terrain. Raw qualification compares complete valid/nodata masks and float32
Depth/WSE values, without an added depth cutoff.

!!! note "Independent engine packages"
    HDF extraction is published as `ras-commander-fast-hdf`; mapping is
    published as `ras-commander-fast-map`. The latter preserves the compatible
    `ras2fim-batch` executable and 0.8 mapping contracts. Weighted mapping needs
    the corner-reader capability included in fast-HDF 0.2.3. Historical 0.2.2
    development wheels and the published 0.2.2 release differ in that capability;
    current installations should use 0.2.3 or newer; ras-commander 0.112.0
    requires 0.2.5, and 0.113.0 requires 0.3.0.

<a id="mesh-engine"></a>

## Mesh engine (fast-mesh, opt-in)

<p align="center"><img src="../assets/ras-commander-fast-mesh_logo.svg" alt="RAS Commander Fast-Mesh: Native Rust Mesh Engine" width="450"></p>

!!! note "Released and opt-in, independent of HEC, native by default"
    fast-mesh (`ras-commander-fast-mesh`) is a released (0.1.0), opt-in Rust reimplementation
    of HEC-RAS 2D mesh generation. It is independent of HEC, and it is not official HEC
    software or endorsed by HEC. HEC-RAS stays the default mesh engine.
    A project uses fast-mesh by default only after it has been qualified on that
    project and an approval is saved.

fast-mesh offers two profiles. `hec701-exact` reproduces the HEC-RAS 7.0.1 mesher, and
`ras2025-exact` reproduces the RAS2025 mesher (build 0.1.0.5048). Optional repair
(`--repair`) ports RAS Commander's seed and perimeter repairs. fast-mesh writes a
meshed copy of the project: the geometry text, the geometry HDF and a run manifest
(`fast-mesh-run-manifest/v1`). The manifest records the profile, its label and
`official_equivalent`, and the validation codes. The area is locked, so HEC-RAS
keeps the written mesh when it preprocesses the copy.

HEC-RAS 7.0.1 writes 15 mesh tables per 2D area in the geometry HDF. These are every
per-area mesh dataset except `Perimeter`. fast-mesh's equivalence claim is byte
equality of all 15 ("15/15") on qualified inputs. Every claim depends on your
project's inputs, so verify it on your own project before relying on the engine.
Which model features fast-mesh handles, next to the preprocessing and unsteady
engines, is in [Native engine compatibility](engine-compatibility.md).

![fast-mesh 0.1.0 mesh over terrain on BaldEagleCrkMulti2D g01 with breakline refinement inset](assets/fast-mesh/fast-mesh-hero-baldeagle.png)

*Figure 1: `ras-commander-fast-mesh 0.1.0` (`hec701-exact`) mesh rendered over terrain on the public HEC example project `BaldEagleCrkMulti2D` (`g01`, 87,039 real cells, 177,301 faces), with a zoomed inset showing breakline-aligned cell refinement. All 15 geometry HDF mesh tables match HEC-RAS 7.0.1 byte for byte.*

### Choosing the engine

`GeomMeshEngine.build_mesh` writes a meshed copy of the project into a new folder. It
never changes the source project.

| `engine=` | What runs |
|---|---|
| `"native"` (default) | HEC-RAS: the project is copied, then `GeomPreprocessor.run_geometry_preprocessor` compiles the mesh. With `seeds="generated"`, `GeomMesh.generate_all` regenerates the seeds first. |
| `"fast-mesh"` | fast-mesh, by explicit opt-in. Emits an `ExperimentalEngineWarning` and logs the engine version and profile. |
| `"auto"` | fast-mesh only when the project holds a valid approval for this geometry, profile, `repair` and `seeds`. Otherwise HEC-RAS. `auto` never selects `ras2025-exact`. |

```python
from ras_commander import GeomMeshEngine

result = GeomMeshEngine.build_mesh("02", r"D:\work\Muncie_meshed",
                                   engine="auto", project=r"D:\models\Muncie")
print(result.engine, result.resolution_reason)

# Optional per-call thread override for fast-mesh (sets FAST_MESH_THREADS for the subprocess only)
result = GeomMeshEngine.build_mesh("02", r"D:\work\Muncie_meshed_8t",
                                   engine="fast-mesh", project=r"D:\models\Muncie",
                                   threads=8)
```

For fast-mesh runs, the optional `threads` parameter sets `FAST_MESH_THREADS` for the
fast-mesh subprocess only without modifying `os.environ`. When `threads=None` (default),
`FAST_MESH_THREADS` is inherited if set in the environment; otherwise
`ras-commander-fast-mesh` (`>=0.1.1`) defaults to 4 threads (`min(4, logical CPUs)`).
Passing `threads` with `engine="native"` raises `ValueError`; with `engine="auto"`, it
applies only when fast-mesh is selected.

### Validate before relying on it

Run the validation API on your own project first.
`RasEngineQualification.validate_mesh` stages copies of the project and builds the
HEC-RAS 7.0.1 mesh both ways: natively through RAS Commander, and with fast-mesh. It
then compares the 15 tables of every 2D area byte for byte. It also checks the run
manifest: schema, mesh validation, profile and label, `official_equivalent`, and the
output hashes. Finally it confirms the source project is unchanged.

When the report shows full equivalence, `report.approve()` saves an approval in
`<project>/.ras-commander/engine_approvals.json`. An approval is bound to the SHA-256
of the geometry text, the source geometry HDF and the `.prj`, and to the engine
version, commit and executable SHA-256. A change to any of them makes it invalid, and `auto` reverts to
HEC-RAS until you validate again.

When a validation finds a gap, it writes a gap report. File an issue or prepare a pull request with it at
[gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh/issues)
(wrapper issues belong in [gpt-cmdr/ras-commander](https://github.com/gpt-cmdr/ras-commander/issues)).
This is crowdsourced validation: the gap report holds no coordinates, values, paths or
project names unless you opt in, and it is never posted automatically.

The step-by-step procedure is in
[Validating, approving and reporting gaps for fast-mesh](user-guide/fast-mesh-validation.md).

### Evidence and limits (0.1.0)

On the RAS Commander wrapper side, `RasEngineQualification.validate_mesh` reported 15/15
identical tables against HEC-RAS 7.0.1 on two HEC example projects using stored seeds:

| Project | Geometry | Real cells | Tables identical |
|---|---|---|---|
| Muncie | g02 | 5,391 | 15 / 15 |
| BaldEagleCrkMulti2D | g10 | 5,330 | 15 / 15 |

![Native HEC-RAS 7.0.1 vs fast-mesh 0.1.0 side-by-side on Muncie g02 with 15/15 byte-for-byte verification](assets/fast-mesh/fast-mesh-native-vs-fastmesh-muncie.png)

*Figure 2: Side-by-side comparison of native HEC-RAS 7.0.1 (`Muncie.g02.hdf`) and `ras-commander-fast-mesh 0.1.0` (`hec701-exact`) on the public HEC example project `Muncie` (`g02`, 5,391 real cells, 11,164 faces, 2 enforced breaklines), showing full extent (top) and a 76-cell breakline-junction zoom (bottom). All 15 geometry HDF mesh tables match byte for byte with identical SHA-256 digests.*

Engine qualification for `ras-commander-fast-mesh` **0.1.0**:

- **Reference fixtures (`legacy-compare`):** 93 fixtures with mesher inputs pass stored-
  and generated-seed checks (`legacy_matches_reference_topology`).
- **Expanded corpus (34 areas, 11 to 1,511,766 cells):** 32 of 34 areas match all 15
  native HEC-RAS 7.0.1 geometry HDF mesh tables byte for byte from stored seeds
  (`hec701-exact`), including the 1.5M-cell public FEMA eBFE area (`Cummins2D`, 1,511,766
  real cells: 15/15 stored-seed on Windows and Linux; 15/15 generated-seed with `--repair`
  on Windows using the bundled `netpow32.exe` x86 helper; 6/15 generated-seed with
  `--repair` on Linux against the archived Windows native HDF where `netpow32.exe` cannot
  run and `official_equivalent` is withheld). All 32 areas under the 600k-cell cap mesh
  with `ras2025-exact`. Output is identical between 1 thread and the default thread count
  across all runs.
- **RAS2025 controls:** 134 native RAS2025 projects read (129 bit-exact facepoints, with
  documented exceptions unchanged) and 142 face-centric parity controls (1,704 compared
  fields) match.

![1,511,766-cell public FEMA eBFE Cummins2D mesh rendered from fast-mesh 0.1.0](assets/fast-mesh/fast-mesh-scale-cummins-1p5m.png)

*Figure 3: Full watershed extent and cell-level breakline zoom of the 1,511,766-cell public FEMA eBFE `Cummins2D` 200 ft mesh (3,103,758 faces, 899 enforced breaklines) generated by `ras-commander-fast-mesh 0.1.0` (`hec701-exact`). All 15 geometry HDF mesh tables match native HEC-RAS 7.0.1 byte for byte on stored seeds (Windows and Linux) and on generated seeds with `--repair` on Windows (bundled `netpow32.exe`).*

![Controlled timing benchmark comparing fast-mesh 0.1.0 and terrain-less HEC-RAS 7.0.1 geometry preprocessing](assets/fast-mesh/fast-mesh-timing-benchmark.png)

*Figure 4: Controlled wall-clock timing (`n = 5` interleaved medians after warm-up, same Windows host, stored seeds) on the four identity-checked 15/15 areas from 3,439 to 1,511,766 cells at 1 and 8 threads. HEC-RAS 7.0.1 timings measure terrain-less geometry preprocessing launched via RAS Commander (`native_worker_threads=1`); HEC-RAS also performs geometry work (process startup, connections, boundary lines, and property-table checks) that `fast-mesh` does not.*

#### Thread scaling and peak memory (public eBFE corpus)

Measured in a single quiet-host session on an 8-core Windows 11 workstation (Intel Xeon W-1370P, 8C/8T @ 3.60 GHz, 24 GiB RAM) comparing published `ras-commander-fast-mesh 0.1.0` (`a46d6774`) across `FAST_MESH_THREADS` = `1, 2, 4, 6, 8` against HEC-RAS 7.0.1 terrain-less geometry preprocessing launched through `GeomPreprocessor.run_geometry_preprocessor` (`native_worker_threads=1`). All values are medians of `n = 5` interleaved runs after a discarded warm-up round; all 30 `(area, thread)` pairs verified **15/15 byte-identical** to HEC-RAS 7.0.1 and cross-thread byte-deterministic across `1–8` threads.

![fast-mesh 0.1.0 thread scaling, speedup vs HEC-RAS 7.0.1, parallel efficiency, and peak memory on public eBFE models](assets/fast-mesh/fast-mesh-ebfe-thread-scaling.png)

*Figure 5: Wall-clock time (log scale), speedup vs HEC-RAS 7.0.1 terrain-less preprocessing, parallel efficiency `T₁ / (p · Tₚ)`, and peak working set (GiB, `1 GiB = 1,024 MiB`) across `1–8` threads on five public Texas eBFE areas (`291k–1.51M` cells) plus `BaldEagle g01` (`87k` cells). Areas C and D include internal SA/2D bridge connections and use `--source-hdf` for 15/15 equivalence. HEC-RAS 7.0.1 also performs geometry work (process startup, connections, boundary lines, and property-table checks) that `fast-mesh` does not.*

| Area (real cells) | HEC-RAS 7.0.1 (1w) | HEC Peak RAM | `fast-mesh` 1T | `fast-mesh` 2T | `fast-mesh` 4T | `fast-mesh` 6T | `fast-mesh` 8T | Speedup vs HEC (1T → 8T) | Efficiency (4T / 8T) | `fast-mesh` Peak RAM (1T → 8T) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| BaldEagle g01 (87,039) | 13.99 s | 0.33 GiB | 0.727 s | 0.626 s | 0.494 s | 0.476 s | 0.482 s | 19.2× → 29.0× | 37% / 19% | 0.08 → 0.09 GiB |
| Texas eBFE area A (291,423) | 48.22 s | 0.63 GiB | 4.177 s | 3.383 s | 2.461 s | 2.187 s | 2.105 s | 11.5× → 22.9× | 42% / 25% | 0.29 → 0.34 GiB |
| Texas eBFE area B (403,801) | 70.67 s | 0.80 GiB | 6.101 s | 5.038 s | 3.661 s | 3.300 s | 3.140 s | 11.6× → 22.5× | 42% / 24% | 0.41 → 0.50 GiB |
| Texas eBFE area C (440,086)* | 154.95 s | 1.03 GiB | 8.875 s | 7.357 s | 6.142 s | 5.752 s | 5.606 s | 17.5× → 27.6× | 36% / 20% | 1.19 → 1.19 GiB |
| Texas eBFE area D (460,815)* | 180.18 s | 1.00 GiB | 8.240 s | 6.836 s | 5.463 s | 5.082 s | 4.992 s | 21.9× → 36.1× | 38% / 21% | 0.78 → 0.78 GiB |
| Cummins2D eBFE (1,511,766) | 178.28 s | 1.98 GiB | 16.000 s | 12.566 s | 9.024 s | 7.991 s | 7.610 s | 11.1× → 23.4× | 44% / 26% | 1.16 → 1.37 GiB |

*\*Areas C and D include internal SA/2D bridge connections and run with `--hdf standalone --source-hdf` to match all 15 HEC-RAS 7.0.1 tables. Peak memory reports Windows kernel `PeakWorkingSetSize` for `fast-mesh` and the simultaneous `Ras.exe` process-tree peak working set for HEC-RAS 7.0.1.*

- **Default and recommended thread count (`min(4, logical CPUs)`):** **4 threads is typically the best balance of performance and efficiency** on hosts with 4 or more cores (use fewer threads on smaller hosts). From `ras-commander-fast-mesh 0.1.1`, `fast-mesh` defaults to `min(4, logical CPUs)` when `FAST_MESH_THREADS` is unset (in `0.1.0`, unset defaulted to all logical CPUs); pass `threads=N` to `GeomMeshEngine.build_mesh` (subprocess-only) or set `FAST_MESH_THREADS` to override it. This is typical rather than universal, measured on an 8-core Windows host: 4 threads deliver **`84%–98%`** of 8-thread speed (`19.3×–33.0×` vs HEC-RAS 7.0.1) at **`36%–44%`** parallel efficiency (`36.1%–44.3%`) versus **`19%–26%`** (`18.8%–26.3%`) at 8 threads, because triangulation and HDF5 library writes run on one thread (while HDF5 chunk precompression runs in parallel) and limit further gains. The 15 geometry HDF mesh tables are deterministic across thread counts (verified **byte-identical across `1, 2, 4, 6, 8` threads** on all six benchmarked areas; HDF5 container timestamps such as `Data Date` still vary per run).
- **Scaling by area:** `Cummins2D 1.51M` reaches `2.10×` at 8 threads vs 1 thread (`44%` efficiency at 4T), text-only `291k–404k` eBFE areas reach `1.94×–1.98×`, `--source-hdf` `440k–461k` areas reach `1.58×–1.65×`, and `BaldEagle 87k` reaches `1.51×`.
- **Peak memory:** `fast-mesh 0.1.0` uses **less peak memory than HEC-RAS 7.0.1 on 5 of 6 areas** (`1.37 GiB` vs `1.98 GiB` at `1.51M` cells, `-31%`; `0.09` vs `0.33 GiB` at `87k` cells, `-73%`), and `1.19` vs `1.03 GiB` (`+16%`) on Area C (`--source-hdf`). Peak memory steps up once from `1` to `2` threads on text-only models (overlapped pipeline buffers) and stays flat from `2` to `8` threads.
- **HEC-RAS native thread check:** Repeating HEC-RAS 7.0.1 with `native_worker_threads=8` and `None` (default) on `87k`, `404k`, and `1.51M` cells (`n = 3`) changed wall time by only `-2.2%` to `-3.6%` (`172.8 s` / `172.2 s` vs `178.3 s` at `1.51M` cells) while raising HEC-RAS peak memory by `4%–14%` (`2.07` vs `1.98 GiB` at `1.51M` cells). The full raw protocol and per-run spreads are in the engine repository's [eBFE thread-scaling benchmark](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/main/docs/benchmarks/2026-12-03-ebfe-thread-scaling.md).

![fast-mesh 0.1.0 qualification summary and honest stated limits](assets/fast-mesh/fast-mesh-qualification-summary.png)

*Figure 6: Qualification summary and documented residuals for `ras-commander-fast-mesh 0.1.0` across reference fixtures (93/93), the 34-area expanded corpus (32/34 at 15/15 stored-seed, with two documented areas below 15/15), RAS2025 face-centric parity controls (142/142), and RAS2025 native projects (129/134 bit-exact facepoints).*

Stated limits in 0.1.0:

- **Stored-seed corpus residuals:** one Texas eBFE area matches 13/15 native tables,
  and one 1.05M-cell corpus area matches 11/15 (known gap `L701-21`).
- **Curved RAS2025 channels (`FC-05`):** short, strongly curved RAS2025 channel regions
  can fail to mesh on both quad paths.
- **Non-Windows `--out-dir` publishing (`EXP-05`):** on Linux and other non-Windows hosts,
  the directory rename is not race-free against an empty directory created at the
  destination after the preflight check.
- **Platform helper (`netpow32.exe`):** the deterministic x86 `Math.Pow` helper runs on
  Windows only. Linux builds cannot invoke it and withhold the `official_equivalent` label
  when x86 helper calls are needed.
- **Out of scope for 0.1.0:** `hec701-fast`, `ras2025-fast`, and `rascmdr-7x` profiles.
  See the engine's [known gaps](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/main/docs/known-gaps.md)
  register for the full list. The `--repair` path, generated seeds, and larger models
  should still be validated on your project before relying on the engine.

### Installation and discovery {#mesh-installation}

!!! note "Published on PyPI and crates.io"
    The current release of `ras-commander-fast-mesh` is **0.1.1** (MIT license):
    [PyPI](https://pypi.org/project/ras-commander-fast-mesh/),
    [crates.io](https://crates.io/crates/ras-commander-fast-mesh), and
    [gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh)
    ([changelog](https://github.com/gpt-cmdr/ras-commander-fast-mesh/blob/main/CHANGELOG.md)).

The engine ships as a Python wheel that installs the `ras-commander-fast-mesh` executable
(plus the verified `netpow32.exe` helper on Windows), and as a Rust crate on crates.io.
RAS Commander drives the executable as a subprocess; this does not launch HEC-RAS.

Install with `pip` through the `fast-mesh` extra (pins `ras-commander-fast-mesh>=0.1.1,<0.2`)
or directly from PyPI:

```bash
pip install "ras-commander[fast-mesh]"
# or install the standalone engine wheel directly:
pip install ras-commander-fast-mesh
```

Or install/use the Rust crate from crates.io:

```bash
cargo install ras-commander-fast-mesh --features hdf5
# or add it as a Rust dependency:
cargo add ras-commander-fast-mesh
```

Wheels are published for Windows x64 (`win_amd64`) and Linux x86_64
(`manylinux_2_28_x86_64`, glibc 2.28+). The `fast-mesh`, `full`, and `all` extras use
an OS/architecture environment marker so macOS and non-x86_64 hosts skip the dependency;
Linux x86_64 hosts using musl or glibc older than 2.28 still match the marker and cannot
use the `manylinux_2_28_x86_64` wheel (use `pip install --only-binary :all:` or install
without the `fast-mesh` extra on those hosts). HEC-RAS (`engine="native"`) remains the
default mesh engine even when the wheel is installed.

The executable is found in this order:
1. an explicit `engine_path=`;
2. the `RAS_COMMANDER_FAST_MESH_EXE` environment variable;
3. the installed `ras-commander-fast-mesh` wheel;
4. `PATH`.

`GeomMeshEngine.get_engine_info()` reports the version, commit and capabilities.
Logs record the executable path at DEBUG only.

### Other engines

`RasEngineQualification` keeps a registry of engines, so later engines can register
an equivalence check and a fingerprint function without changing the approval store:
`register_engine(EngineSpec(...))`. The other engines are registered without checks
(`registered_engines()`), and their behavior is unchanged:
- the HDF engine remains the platform default;
- mapping still runs only through explicit `RasFim` calls;
- `java` remains the default DSS backend.

fast-preprocess is registered with status `optional` (released, opt-in) and fast-unsteady
with status `experimental`. Neither has a check registered here: qualify fast-preprocess
with `GeomPreprocessor.validate_rust_equivalence` and fast-unsteady with
`RasValidate.compare_engines`. HEC-RAS stays the default for both. See
[Native engine compatibility](engine-compatibility.md) for what each engine supports.

<a id="preprocess-engine"></a>

## Geometry preprocessing engine (fast-preprocess, experimental)

<p align="center"><img src="../assets/ras-commander-fast-preprocess_logo.svg" alt="RAS Commander Fast-Preprocess: Experimental Rust Geometry Preprocessor (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    `ras-commander-fast-preprocess` (`ras-preprocess`) is an **experimental, opt-in** open-source
    (MIT) Rust geometry preprocessor. It is independent of HEC, is not official HEC software or
    endorsed by HEC/USACE, and is **not for regulatory use**. Native HEC-RAS (`engine="native"`)
    remains the default geometry preprocessor. Qualify each model with
    `GeomPreprocessor.validate_rust_equivalence()` (or `ras-preprocess all --compare`) before
    deciding whether its outputs are fit for your research or non-regulatory work.

`fast-preprocess` (**0.2.0**) computes the hydraulic property tables that HEC-RAS 7.0.1 and 7.0.2
write into a geometry HDF (`.g##.hdf`): all four 2D property-table stages (face profiles,
classification layers, face area-elevation tables, cell elevation-volume tables) with terrain
modifications and mixed Storage Area + 2D geometries; plus for HEC-RAS 7.0.2, 1D cross-section
tables, solver connectivity, qualified standalone flat-soffit 1D bridges, 1D culverts, inline
structures, 1D/pipe pump stations, mixed single-reach 1D/2D geometries with weir-only laterals,
pipe-network tables, guarded 1D write-back (`write-back-1d`), and carrier-free standalone geometry
HDF creation (`build-hdf`). Any unqualified component is refused **before anything is written**
(exit code 3). See
[Experimental Rust Geometry Preprocessing](user-guide/experimental-rust-geometry-preprocessing.md)
for the RAS Commander workflow, the
[Fast-Preprocess Developer Docs](https://rascommander.info/fastpreprocess/) for full CLI usage,
validation records, and known gaps, and
[Native engine compatibility](engine-compatibility.md) for cross-engine stage coverage.

<a id="preprocess-thread-scaling"></a>

### Thread scaling, per-stage breakdown, and peak memory

Measured in one quiet-host session (2026-12-04 EST / 2026-12-05 UTC) on an 8-core Windows 11
workstation (Intel Xeon W-1370P, 8C/8T @ 3.60 GHz, 24 GiB RAM) comparing published PyPI
`ras-commander-fast-preprocess 0.1.0` (`ras-preprocess.exe`, SHA-256 `48f6052c...`) across
`--threads` = `1, 2, 4, 6, 8` against:

- **HEC-RAS 7.0.1** full terrain-backed 2D property-table preprocessing (`RasMap.recompute_property_tables`, `native_worker_threads=1`) on **8 public 2D models (`18k–1.51M` real cells)**; and
- **HEC-RAS 7.0.2** native preprocessing on **2 release-gate models** (`latweir_1d` 1D + storage area + lateral weir, and `davis_pipes` 2D + pipe network).

All values are medians of `n = 5` interleaved rounds after a discarded warm-up (`n = 7` adaptive on
`be_g09`/`cummins1m`, `n = 3` native on `dmf3_g01`/`dmf2_g01`, `n = 1` completed native on
`cummins1m`).

All **50 `(model, thread)` pairs** tested in this 10-model benchmark were verified **100% cross-thread byte-deterministic** across the tested thread counts `1, 2, 4, 6, 8` (`10/10` models identical bundle digest). Nine of ten models matched native HEC-RAS
**100% bitwise (`0` differing values)** on CLB-04; the tenth (`dmf2_g01`) matched CLB01 native
HEC-RAS 7.0.1 **100% bitwise (`17/17` datasets, `979,858/979,858` faces)** while CLB-04's native
7.0.1 run shifted `1` of `979,858` faces (`2` of `188.6M` profile floats, `2.4e-4 ft` max diff,
consistent with HEC-RAS's documented N-2 binary32 station-tie behavior).

![fast-preprocess 0.1.0 thread scaling, speedup vs HEC-RAS 7.0.1, parallel efficiency, and peak memory on 8 public 2D models](assets/fast-preprocess/fast-preprocess-thread-scaling.png)

*Wall-clock time (log scale), speedup vs native HEC-RAS 7.0.1 (1 worker), parallel efficiency `T₁ / (p · Tₚ)`, and peak working set (GiB, `1 GiB = 1,024 MiB`) across `1–8` threads on 8 public 2D models (`18k–1.51M` cells, full terrain). Regenerate (requires `matplotlib`, `numpy`, `pillow`) with `python scripts/generate_fast_preprocess_scaling_figure.py` for the embedded CLB-04 dataset, or pass `--summary <path>/summary.json --records <path>/records.jsonl` for raw evidence.*

| Model (real cells) | HEC-RAS 7.0.1 (1w) | HEC Peak RAM | `fp` 1T | `fp` 2T | `fp` 4T | `fp` 6T | `fp` 8T | Speedup vs HEC (`1T → 6T → 8T`) | Efficiency (`4T / 6T / 8T`) | `fp` Peak RAM (`1T → 8T`) | Write-back (`n=3`) |
|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|
| BaldEagle g09 (18,066) | 18.08 s | 0.32 GiB | 2.874 s (`2.706`*) | 1.670 s (`1.540`*) | 1.064 s (`0.896`*) | 0.763 s (`0.722`*) | 0.728 s (`0.581`*) | `6.3× → 23.7× → 24.8×` | `76% / 63% / 58%`* | `0.19 → 0.19 GiB` (`-41%`) | 0.38 s |
| Cummins2D 10m (191,810) | 124.41 s | 1.05 GiB | 22.201 s | 11.943 s | 6.667 s | 4.884 s | 4.243 s | `5.6× → 25.5× → 29.3×` | `83% / 76% / 65%` | `0.74 → 0.74 GiB` (`-29%`) | 3.02 s |
| Up. Guadalupe 3 (292,677, 806 mods) | 468.08 s | 3.71 GiB | 123.065 s | 91.233 s | 75.098 s | 69.148 s | 66.435 s | `3.8× → 6.8× → 7.0×` | `41% / 30% / 23%` | `2.20 → 2.20 GiB` (`-41%`) | 11.07 s |
| Texas eBFE C / DMF3 (440,086) | 722.67 s | 6.68 GiB | 220.591 s | 124.567 s | 74.477 s | 60.481 s | 55.965 s | `3.3× → 11.9× → 12.9×` | `74% / 61% / 49%` | `2.48 → 2.72 GiB` (`-59%`) | 18.89 s |
| Texas eBFE D / DMF2 (460,815) | 907.95 s | 5.06 GiB | 120.189 s | 66.347 s | 39.058 s | 29.719 s | 26.720 s | `7.6× → 30.6× → 34.0×` | `77% / 67% / 56%` | `2.82 → 2.85 GiB` (`-44%`) | 18.33 s |
| Tickfaw eBFE (508,891) | 659.11 s | 4.74 GiB | 106.893 s | 58.937 s | 33.304 s | 24.332 s | 20.798 s | `6.2× → 27.1× → 31.7×` | `80% / 73% / 64%` | `2.01 → 2.03 GiB` (`-57%`) | 12.56 s |
| Lake Maurepas (593,581) | 363.82 s | 2.56 GiB | 63.406 s | 35.542 s | 19.089 s | 13.705 s | 11.233 s | `5.7× → 26.5× → 32.4×` | `83% / 77% / 71%` | `1.81 → 1.80 GiB` (`-30%`) | 6.14 s |
| Cummins2D 1m (1,511,766) | 2,478.71 s | 13.66 GiB | 389.241 s | 220.158 s | 131.356 s | 102.896 s | 95.403 s | `6.4× → 24.1× → 26.0×` | `74% / 63% / 51%` | `5.14 → 5.55 GiB` (`-59%`) | 48.98 s |

*\*Speedups compare `ras-preprocess all` compute wall time against native HEC-RAS 7.0.1 and exclude the separately measured HDF write-back column (e.g., on `DMF2` at 6T, `29.72 s` compute gives `30.6×`, or `18.9×` including `18.33 s` write-back; on `Cummins2D 1m` at 6T, `102.9 s` compute gives `24.1×`, or `16.3×` including `48.98 s` write-back). On sub-second cases (`BaldEagle g09`, plus 7.0.2 `latweir_1d` and `davis_pipes`), the harness process sampler polled at `0.15 s` intervals, quantizing external `wall_s` to `~0.15 s` multiples; exact microsecond Rust internal times (`total_internal_s`) are shown in parentheses and used for `BaldEagle g09` efficiency.*

On the two HEC-RAS 7.0.2 release-gate models, `latweir_1d` (57 XS, 1 SA, 1 lateral weir, compiled connectivity; `72/72` 1D + `47/47` connectivity bitwise) ran in `0.023 s` internal (`0.156 s` wall, single-threaded, `0.012 GiB` vs `0.205 GiB`, `-94%`) versus `8.72 s` natively; `davis_pipes` (`2,847` cells + `Davis` pipe network, `24/24` 2D + pipes bitwise) ran in `0.159–0.364 s` internal (`0.308–0.458 s` wall, `0.040 GiB` vs `0.121 GiB`, `-67%`) versus `6.55 s` natively.

![Per-stage wall-time breakdown and scaling bottlenecks for fast-preprocess 0.1.0 vs native HEC-RAS 7.0.1](assets/fast-preprocess/fast-preprocess-stage-breakdown.png)

*Left: On the six plotted large models (`293k–1.51M`), native HEC-RAS 7.0.1 spends `61%–75%` of wall time in Stage 4 cell tables; `fast-preprocess 0.1.0` fuses Stage 1 and the terrain half of Stage 4 into one shared-tile sweep. Right: Per-stage parallel scaling (`T₁ / Tₚ`) showing what scales (`stage3` `6.47×`, fused sweep `4.29×–6.29×`) versus what stays serial (`geometry_read`, `write`, `upgu3` uninstrumented post-stage `38.8 s`).*

- **Recommended typical thread count (`--threads 6` single-job; `--threads 4` concurrent batches, small, or modification-heavy models):**
  Pass `threads=6` to `GeomPreprocessor.compute_rust_experimental()` / `validate_rust_equivalence()` (or `--threads 6` directly on the CLI) on 8+ core hosts (scale down on smaller hosts). This guidance is **typical, not universal**, reflecting measurements on this 8-core Windows host:
  - Across the six standard 2D eBFE models (`Cummins2D 10m`, `DMF3`, `DMF2`, `Tickfaw`, `Lake Maurepas`, `Cummins2D 1m`; `192k–1.51M`), `4T → 6T` cuts wall time by **`18.8%–28.2%`** while retaining **`61%–77%`** parallel efficiency (`63%` on `1.51M` `Cummins2D 1m`, `77%` on `594k` `Lake Maurepas`) and capturing **`82%–93%`** of 8-thread speed (`93%` on `Cummins2D 1m`, `93%` on `DMF3`; separately, modification-heavy `UPGU3` captures `96%`), while leaving 2 cores for OS/storage I/O. Going `6T → 8T` adds `+33%` cores while reducing wall time by **`3.9%–18.0%`** across all 8 2D models (`7.3%` wall-time reduction / `7.9%` faster on `Cummins2D 1m`; `18.0%` wall-time reduction / `22.0%` faster on `Lake Maurepas`).
  - Use **`--threads 4`** for concurrent multi-model batches, small (`< 50k`-cell) models, or modification/region-heavy models like `UPGU3` (`74%–83%` efficiency on the six standard 2D eBFE models with `33%` fewer cores per job).
- **Peak memory:** `fast-preprocess 0.1.0` uses **`29%–60%` less peak working set** than native HEC-RAS 7.0.1 across all 8 2D models (`5.52 GiB` at 6T / `5.55 GiB` at 8T vs `13.66 GiB` on `Cummins2D 1m`) and stays nearly flat from `2T → 8T` (`< 0.07 GiB` spread across all 8 models; `<= 0.022 GiB` on the six models other than `Cummins2D 1m` and `DMF3`) thanks to a shared bounded 1 GiB terrain tile cache.
- **What limits scaling beyond 6 threads:** (1) terrain tile-cache eviction/decode contention on multi-GB DEMs (`Cummins2D 1m`: `~91k` evictions; cumulative tile-load time jumps `195.5 s → 285.9 s` from `6T → 8T`), (2) fixed serial I/O (`geometry_read`, `terrain_open`, `write`: `~8.7 s` on `Cummins2D 1m`), (3) serial uninstrumented post-stage internal time (`38.8 s`, primarily post-area calibration regions per code inspection of `all.rs`, not separately timed in `0.1.0`) + Stage 2 raster load (`11.8 s`) on `UPGU3` (`78%` serial at 8T), and (4) large Stage 2 classification rasters on `DMF3` (`33.9 s` at 6T, `56%` of total time).
- **Native HEC-RAS worker check & HDF write-back:** Enabling `native_worker_threads=8` or `None` in HEC-RAS 7.0.1 (`n = 3`, `0` diffs vs `1w`) was **`6.5%–8.4%` slower** than `native_worker_threads=1` on `Cummins2D 10m` (`132.5 s` vs `124.4 s`) and `Lake Maurepas` (`394.2 s` vs `363.8 s`), confirming RAS Commander's `1`-worker default. Standalone HDF write-back (`scripts/hdf_writeback.py`, `n = 3`) adds `0.38–48.98 s`; even including full write-back, `6T` `fast-preprocess` remains **`16.3×` faster** than native HEC-RAS 7.0.1 on `Cummins2D 1m` (`151.9 s` vs `2,478.7 s`).
- **Case-set note (`8 + 2` models):** Includes the 6 core 2D preprocessing models, **Texas eBFE C (`DMF3 g01`) and D (`DMF2 g01`)** pulled from public FEMA S3 for cross-engine consistency with `fast-mesh`, plus 2 HEC-RAS 7.0.2 release-gate models (`latweir_1d`, `davis_pipes`). Texas eBFE A (`LBSG_505 g06`) and B (`LBSG_504 g05`) are in scope (`refused: null`) but excluded from this `0.1.0` benchmark because FEMA's `12070205` archive omits the original terrain and 3 modification layers and diagnostic 3-TIFF mosaic testing exposed a Stage 4 seam gap (`stitch_tin_masked_nodata`, [issue #1](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/issues/1)). `BaldEagle g01` is refused for its mixed storage area + SA/2D connection ([issue #2](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/issues/2)) and replaced by `BaldEagle g09`. Full tables, raw protocol, and quiet-host audit receipts are in the engine repository's [2026-12-04 thread-scaling benchmark](https://github.com/gpt-cmdr/ras-commander-fast-preprocess/blob/main/docs/benchmarks/2026-12-04-thread-scaling.md).

### Installation {#preprocess-installation}

`ras-commander-fast-preprocess` **0.2.0** (experimental, MIT license) is published on
[PyPI](https://pypi.org/project/ras-commander-fast-preprocess/),
[crates.io](https://crates.io/crates/ras-commander-fast-preprocess), and
[gpt-cmdr/ras-commander-fast-preprocess](https://github.com/gpt-cmdr/ras-commander-fast-preprocess)
(not installed automatically with RAS Commander):

```bash
pip install ras-commander-fast-preprocess
# or from crates.io:
cargo install ras-commander-fast-preprocess-cli
```

Wheels are published for Windows x64 (`win_amd64`) and Linux x86_64 (`manylinux_2_28_x86_64`). See
[Get the engine](user-guide/experimental-rust-geometry-preprocessing.md#get-the-engine) for
executable discovery order and `scripts/` write-back setup.

<a id="precompute-engine"></a>

## Plan pre-compute engine (fast-precompute, experimental)

<p align="center"><img src="../assets/ras-commander-fast-precompute_logo.svg" alt="RAS Commander Fast-Precompute: Experimental Rust Plan Pre-Compute Engine (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    `ras-commander-fast-precompute` (`fast-precompute`) is an **experimental, opt-in** open-source
    (MIT) Rust reproduction of HEC-RAS Stage 2 ("Completing Geometry, Flow and Plan"). It is not
    HEC-RAS, is independent of HEC/USACE, and is **not for regulatory use**. Native HEC-RAS remains
    the default plan pre-compute engine in RAS Commander. Unqualified plans or unverified inputs
    are refused fail-closed before anything is written. Always compare outputs and downstream
    solves against native HEC-RAS before relying on them for research or non-regulatory work.

`fast-precompute` (**0.1.0**) replaces **Stage 2** of the unsteady plan pipeline: given a qualified
project, plan, flow, and geometry cache (`.gNN.hdf`), it writes the same pre-solve handoff bundle
that HEC-RAS hands to `RasUnsteady`: the temporary plan HDF (`.pNN.tmp.hdf`), the `.bNN` boundary
sidecar, and the `.xGG` execution sidecar. It sits directly between
[`fast-preprocess`](#preprocess-engine) (Stage 1) and [`fast-unsteady`](#unsteady-engine) (Stage 3).

### Qualified scope and fail-closed guard (0.1.0) {#precompute-scope}

`fast-precompute` admits a plan **only** when its project, plan number, and every fingerprinted
input revision match a qualified profile and qualified geometry cache. Any other project, modified
input, steady (`.fNN`) or quasi-unsteady (`.qNN`) plan, or missing DSS feature is **refused with
exit code 3 before anything is written**:

```text
fast-precompute capabilities Project.p01           # exit 3 and a named reason if refused
fast-precompute build Project.p01 --out NEW_DIR    # writes .pNN.tmp.hdf, .bNN, and .xGG atomically
```

Published **0.1.0** qualification record (receipt SHA-256 hashes in
[docs/equivalence.md](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md)):

| Scope | HEC-RAS | Result |
|---|---|---|
| Official HEC-RAS example archive (92 registered unsteady plans: 1D, 2D, coupled, pipes, sediment, rules, breaches, DSS6) | 7.0.2 (8-core archived references) | **90 of 92 pass** (88 bitwise, 2 equivalent under a scoped allowlist; `BaldEagleCrkMulti2D` p03 and p06 refused on stock `g09` with `input.fingerprint`) |
| `BaldEagleCrkMulti2D` stock plans `p01–p06`, `p13`, `p15`, `p17–p19` | 7.0.2 (1 core) | **11 of 11 equivalent on Windows** (`p06` bitwise on Windows; on Linux, `p06` differs at rounding level `<= 1.16e-10` in 3 precipitation-weight entries) |
| Klawitter `p01` (DSS7, pipes) & USGS Toro Negro Lower `p08` (1D restart) | 7.0.2 | **Bitwise** (152 datasets / 80 datasets + byte-identical sidecars) |
| USGS Siletz River `p08` & FEMA eBFE Amite `WA2 p01` | 7.0.1 | **Bitwise** (regression cases; not requalified at 7.0.2) |
| FEMA eBFE Amite `WA3 p01` (same-area 2D DW, same-mesh weirs, DSS6) | 7.0.2 (1 core) | **Equivalent** under default allowlist (130 datasets; `.b01`/`.x01` byte-identical; single witness with `--cores 1 --frozen-geometry-ledger`) |

`fast-precompute` reads native HEC-RAS 7.0.2 geometry HDFs by default; geometry HDFs written by
`fast-preprocess 0.2.0` are accepted only for the seven plans recorded in
[docs/equivalence.md](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md#geometry-written-by-fast-preprocess-020).

### Installation {#precompute-installation}

`ras-commander-fast-precompute` **0.1.0** (experimental, MIT license) is distributed via
[GitHub Releases](https://github.com/gpt-cmdr/ras-commander-fast-precompute/releases) and source at
[gpt-cmdr/ras-commander-fast-precompute](https://github.com/gpt-cmdr/ras-commander-fast-precompute)
for Windows `x86_64` and Linux `x86_64` (glibc 2.28+), with full CLI usage, equivalence, and
92-plan records in the [Fast-Precompute Developer Docs](https://rascommander.info/fastprecompute/).
It is not published to PyPI or crates.io and is not installed automatically with RAS Commander.

<a id="unsteady-engine"></a>

## Experimental unsteady engine (fast-unsteady)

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

`fast-unsteady` (**0.2.0-exp**) reads the pre-solve bundle that HEC-RAS 7.0.2 preprocessing writes
and writes a `Results/Unsteady` tree in the plan HDF layout, so RAS Commander's `Hdf*` readers open
it like a native run. It routes each plan by its content: 1D finite difference, 1D finite volume,
2D diffusion wave, 2D SWE-ELM, 2D SWE-LIA (one-area structure-free plans with flow and stage
boundaries), and a 1D finite-difference reach coupled to one 2D diffusion-wave area. A plan with
any unsupported feature is **refused before any output is written** (exit code 3).

### Native vs. fast-unsteady comparison harness (L1, L2, L3, or other) {#unsteady-comparison-harness}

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

### Evidence and limits (0.2.0-exp)

- **Parity.** The qualified plan classes are listed in the engine repository's
  [equivalence record](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/main/equivalence/evidence.json).
  With the default oneMKL solver, most qualified 1D FD, 1D FV, 2D diffusion-wave, and 2D SWE-ELM
  plans reproduce one-core HEC-RAS 7.0.2 results bit for bit (**L1**), and qualified 2D SWE-LIA
  plans reach **L2**. The opt-in `faer` solver reaches L1 or L2 on qualified diffusion-wave and
  select FV plans, and is not qualified on every SWE-ELM or river-crossing plan.
- **Large diffusion-wave meshes (0.2.0-exp benchmarks).** On anonymous 2D diffusion-wave benchmark
  watersheds graded against one-core HEC-RAS 7.0.2, `--solver faer --threads 8` ran a 980k-cell
  (3 h) plan in 646.6 s (`6.84×` 1-core / `1.63×` 8-core HEC-RAS, `0.014 ft` max WSE envelope) and
  a 292k-cell (6 h) plan in 71.4 s (`3.47×` / `1.20×`, `0.0007 ft` envelope); an opt-in
  VRAM-resident CUDA solver (`--solver gpu-amg-vram`, GTX 1660 Ti) ran those in 195.9 s
  (`0.041 ft` envelope) and 40.4 s (`0.0020 ft` envelope), and a 138k-cell plan with two same-mesh
  connections ran 88 h on `faer` 8c (`0.0003 ft` envelope). These large-mesh runs are **benchmarks,
  not qualified parity rows** — validate any large model against native HEC-RAS with the comparison
  harness before relying on it.
- **Platforms.** Windows x86-64 is the qualified platform (standard oneMKL 2026.1 build for HEC-RAS
  7.0 and 6.6 DW, plus a dedicated oneMKL 2021.3 archive for HEC-RAS 6.6 SWE-ELM). Linux builds are
  experimental.

### How it relates to preprocessing and pre-compute {#unsteady-preprocessing}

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
- **`fast-precompute` (stage 2):** ([experimental plan pre-compute](#precompute-engine), **0.1.0**)
  is a separate opt-in experimental CLI that builds the stage 2 pre-solve bundle for fingerprinted
  qualified plans. `fast-unsteady` does not invoke `fast-precompute` automatically, and RAS
  Commander still uses native HEC-RAS 7.0.2 for stage 2 during `compute_plan(engine="rust")`.

### Supported and refused inputs {#unsteady-supported-inputs}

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

| Input | Status in 0.1.1-exp | Scope-guard behaviour |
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

#### eBFE models (assessment, 2026-12-04)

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

#### Thread scaling and peak memory (qualified parity cases)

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

### Installation {#unsteady-installation}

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

## DSS engine

FAST-DSS is RAS Commander's native HEC-DSS engine, written in Rust. It reads and
writes DSS6 and DSS7 files without Java: no JVM is started and HEC Monolith is
not downloaded. For DSS files it is not a separate API. It is a backend of the
existing `RasDss` methods, which keep their signatures and return types. The same
package also carries a gridded importer and grid tools that replace HEC-Vortex
for precipitation and other gridded data, with no Java, Jython or GDAL.

!!! info "Short version"
    - The engine package is `ras-commander-fast-dss` (import name
      `ras_commander_fast_dss`), a default dependency of ras-commander where wheels
      are published; see [Installation](#dss-installation).
    - The default `RasDss` backend is `auto`: `native` when the engine is installed
      and qualifies, otherwise `java` (HEC Monolith through pyjnius) with a warning
      that says why and how the results differ. Set `RasDss.backend = "java"` (or
      `RAS_COMMANDER_DSS_BACKEND=java`) to keep Java.
      HEC-Vortex remains the default `PrecipMrms.to_dss` route.
    - `native` uses FAST-DSS only. `shadow` runs both and logs every difference.
    - Native data matches the Java path. The differences are intended changes and
      corrections of Java-path defects, each listed with its evidence in
      [DSS Read and Write Backends](user-guide/dss-native-backend.md).

### Backends and how to choose one

| Backend | Reads and writes through | Returns | Use it to |
|---|---|---|---|
| `auto` (default) | `native` when the engine is ready, otherwise `java` | As the resolved backend | Use the native engine wherever it is installed |
| `java` | HEC Monolith via pyjnius; needs Java 8+ | Java result | Keep the Java behavior |
| `native` | FAST-DSS; no JVM | Native result | Require the native engine |
| `shadow` | Both | Reads: the native result (grids: Java's). Writes: the Java write, repeated natively on a temporary copy for comparison | Check `native` against your own files before switching |

Set `RasDss.backend`, or the environment variable `RAS_COMMANDER_DSS_BACKEND`,
which overrides the attribute. Either forces `java`, `native` or `shadow`:

```python
from ras_commander import RasDss

print(RasDss.get_backend())          # "native" with the engine installed, else "java"
RasDss.backend = "java"              # "auto" (default) | "java" | "native" | "shadow"
caps = RasDss.get_capabilities()     # support matrix per operation
print(caps.attrs)                    # backend_source, default_backend_reason, native_installed, ...
```

```powershell
$env:RAS_COMMANDER_DSS_BACKEND = "java"   # keep the Java backend for a whole process
```

**How `auto` resolves.** `auto` selects `native` when `ras_commander_fast_dss`
imports, reports a `__version__` that is a final release of at least 0.1.3, provides
the writers and lists the features `grid_srs_monolith_parity`, `write_sync_modes` and
`repair_copy_out` in `FEATURES`. Otherwise it selects `java`. The first DSS call logs
the choice once: at INFO for `native` (`DSS backend: native (ras-commander-fast-dss
0.3.0)`), at WARNING for the `java` fallback, with the reason, the install command and
the main difference in results (Java returns missing time-series values as
-3.4028235e38 instead of `NaN`). A broken wheel counts as absent. A call that runs on
`native` never falls back to Java, whatever it raises.

Under an explicit `native`, a missing engine raises `ImportError`, and an
operation the installed engine does not support raises `DssCapabilityError`. An
explicit `native` or `shadow` is not subject to the version requirement.
Under `shadow` without the engine, `RasDss` uses Java and logs one warning. An
explicit `java` does not use the engine for reading or writing, and a missing or
broken wheel cannot break it; the time-placement check of `write_timeseries` uses the
engine when it is installed, on every backend
(see [Time placement](user-guide/dss-native-backend.md#time-placement)).

**Choosing.** The default suits most workflows. Before upgrading a workflow that
depends on the Java results, run it once under `shadow` on your own files: it
returns the Java result for writes and grids, and logs each comparison as
`identical`, `expected` (an intended difference, named) or `unexpected`. Keep
`java` where a workflow depends on a Java-path behavior listed under
[intended differences](#dss-intended-differences).

### Reads and writes

| Area | `RasDss` methods | Native coverage |
|---|---|---|
| Catalog and file version | `get_catalog`, `get_info`, `get_file_version` | DSS6 and DSS7 |
| Time series | `read_timeseries`, `read_multiple_timeseries`, `extract_boundary_timeseries` | Regular and irregular series, `start_date`/`end_date` windows, base dates and sub-minute intervals |
| Paired data | `read_paired_data` | Every curve, labels, units, types and stored precision |
| Grids | `read_grid` | HRAP, Albers (SHG) and specified grids; native once the engine advertises the `grid_srs_monolith_parity` feature (current builds do) |
| Validation | `check_pathname_exists`, `check_data_availability`, `check_pathname`, `is_pathname_available` | Through the catalog and time-series reads above |
| Writes | `write_timeseries`, `write_timeseries_from_dataframe`, `write_paired_data`, `write_grid_timeseries`, `copy_grid_with_zero_tail`, `write_precip_grid_arrays` | DSS6 and DSS7, regular and irregular series, paired data and grids; needs an engine build with writers (`attrs["native_writes_available"]`) |

Native writes keep the existing file's DSS version (new files are DSS7 unless
`dss_version=6`). Java reads native-written records equal to Java-written ones.

### Gridded import and tools (HEC-Vortex replacement) {#gridded-import-and-tools}

`ras_commander_fast_dss.gridded` imports gridded data to DSS grids in the calling
process; in RAS Commander, `RasDssGrid` wraps it (see
[Engine-only operations](user-guide/dss-native-backend.md#engine-only-operations)).
It reads GRIB2, NCEP Stage IV GRIB1 (2002 to July 2020), NetCDF (classic and
NetCDF-4), HDF5, GeoTIFF (with an optional `.aux.xml` that sets only nodata) and
ASCII grids, PRISM BIL files and packages, SNODAS daily files, local Zarr v2
stores, and NumPy arrays; reprojects to SHG, HRAP or a WKT
target with `near`, `bilinear` or `average` resampling; and writes DSS6 or DSS7
through the same writer as `RasDss`. Each run is planned before a cell is read:
every pathname, window and unit is decided first, so a refusal leaves the output
file untouched. It follows HEC-Vortex's importer rules for products, C parts,
units and time windows. From 0.1.2 an import uses every core by default
(`threads=None`). The records it writes have the same pathnames, grid values and
metadata as with `threads=1`; the file bytes can differ, because DSS stores write
timestamps.

SNODAS times come from the checked NOHRSC header by default
(`snodas_times="header"`): a daily total is `PER-CUM` over the 24 hours ending at
06:00 UTC of the file's date. `snodas_times="vortex"` gives HEC-Vortex 1.1.0's
timing and types for compatibility (Vortex puts each daily total one day later and
types it `PER-AVER`). Products without a qualified interpretation (snowpack average
temperature, historical melt and sublimation variants) are refused unless one of
those options is named. Clip SNODAS to the model envelope: the whole grid exceeds
the per-record cell limit.

| Task | Function | HEC-Vortex tool it replaces |
|---|---|---|
| Import files or arrays to DSS grids | `import_gridded`, `import_arrays`, `import_zarr`, `list_variables` | Importer |
| Grid to point or basin time series; zone masks and statistics | `grid_to_point`, `zonal_statistics`, `zone_masks` | Grid-to-point converter |
| Shift times; resample to another time step | `shift_times`, `resample_times` | Time shifter, time-step resampler |
| Arithmetic with a constant or another raster; clean, rescale and clip grids | `calculate`, `calculate_raster`, `sanitize`, `normalize`, `clip` | Calculator, sanitizer, normalizer, clipper |
| Read a window, the nearest grid, or min/max over a grid series | `read_window`, `read_nearest`, `read_min_max`, `series_info` | (inspection) |

RAS Commander routes that use the importer:

- **MRMS QPE.** `PrecipMrms.to_dss(..., backend="native")` (or `"shadow"`, or the
  `RAS_COMMANDER_MRMS_BACKEND` environment variable). The default stays HEC-Vortex.
  See [MRMS hourly QPE](user-guide/gridded-precipitation.md#mrms-hourly-qpe).
- **Atlas 14 design storms.** Notebook 731 sets `DSS_EXPORT_ROUTE = "native"` to
  project its Float32 interval NetCDF to SHG DSS without Vortex, onto a stated
  envelope, and checks the grids against a warp of the complete NOAA grid.
- **WPC QPF.** The importer reads WPC's published GRIB2 directly; see
  [WPC QPF](user-guide/gridded-precipitation.md#wpc-qpf-to-dss-with-fast-dss).

```python
from ras_commander import RasDssGrid

result = RasDssGrid.import_gridded(
    grib_files, "forcing.dss",
    product="total_precipitation",              # or variable="..." from list_variables()
    envelope=(1494000, 2120000, 1564000, 2188000),  # SHG metres: west, south, east, north
    target_crs="SHG", cell_size=2000, method="bilinear",
    parts={"A": "SHG", "B": "MY_BASIN", "F": "WPC-QPF"},
)
print(len(result.records), result.records[0]["pathname"])
```

**Agreement with HEC-Vortex.** The engine was qualified against HEC-Vortex 0.13.3
and 1.1.0 on 115 GRIB2, GeoTIFF and ASCII grid cases (including MRMS, Stage IV and
AORC) and 252 NetCDF cases. In DSS7, every case that both sides wrote has identical
cell bits, masks and record metadata, with no tolerance, apart from the listed
differences below; the remaining cases are the refusals in that list. The warp
kernels matched both Vortex versions on MRMS, HRRR, Stage IV and WPC samples. These
are measurements on those inputs, not a proof over all inputs. In a run of notebook
731 on the public NewOrleansMetro example with NOAA's Volume 9 100-year 24-hour
grid, the native (with `align="vortex"`) and HEC-Vortex 0.13.3 routes wrote the same
144 records, equal cell for cell; the stored null value was the only difference (label
W2 below). Equal here means both behaved the same way, in two separate steps. The warp
onto GDAL's unsnapped rectangular extent left 7 corner cells outside the reprojected
crop, so they were missing. Rounding the declared origin to whole cells on write then
moved the whole array, missing cells included, which displaced the stored totals by up
to 0.05 in from a warp of the complete NOAA grid. The notebook now states an envelope instead; see the
[notebook qualification report](development/dss-native-notebook-qualification.md).

### Intended differences {#dss-intended-differences}

**`RasDss` reads and writes.** Under `native`, missing values are `NaN` instead of
HEC's numeric marker, `start_date` and `end_date` are honored, errors are typed,
and several datasets that the Java path misreads are read correctly. The native
writer refuses some input that the Java path truncates or stores as an unreadable
record, and DSS7 SHG grids store a null value of -FLT_MAX where Monolith stores
0.0 (label W2; cells are equal). Each difference, with its evidence, is listed in
[DSS Read and Write Backends](user-guide/dss-native-backend.md#differences-from-the-java-backend)
(reads) and in its [Writes section](user-guide/dss-native-backend.md#intended-differences)
(writes).

**Confirmed engine behaviors.** Three native-writer behaviors are intended and
are kept:

- **DSS6 compressed blocks.** A native merge into a DSS6 block that HEC stored with
  delta compression leaves the values outside the written window exactly as stored,
  and stores the block uncompressed. HEC's library re-quantizes the whole block. See
  the engine's
  [DSS6 format notes, section 9.4](https://github.com/gpt-cmdr/ras-commander-fast-dss/blob/main/docs/format/dss6.md#94-regular-merge-and-extend-into-existing-blocks).
- **Pathnames outside printable ASCII** are refused for writing.
- **DSS6 irregular-pattern writes** (an `IR-` E part with a `TS-` D part) need the
  engine's explicit opt-in `allow_unconfirmed_dss6_irregular_pattern=True`. No RasDss
  writer passes it; see [What 0.1.2 changes](#dss-0-1-2).

**Gridded import.** HEC-Vortex behaviors that move or relabel data are refused by
default, each with an opt-in argument that reproduces Vortex where one exists:

| HEC-Vortex behavior | Native default | Opt-in for Vortex's result |
|---|---|---|
| Rounds an origin that is not on whole cells, moving the grid | Refused, naming the corner | `align="vortex"`, or state an `envelope` and `cell_size` |
| Stores precipitation at an instant as `INST-VAL` with a D part only (HEC-HMS has read this as no rain) | Refused | `data_type="INST-VAL"` |
| Gives a file name's window to a record that states another (e.g. a 24-hour file renamed `01H`) | Refused, naming both windows | `window_rule="vortex"` |
| Writes one pathname twice in a run, keeping the last | Refused | `duplicates="last"` |
| Stores PER-CUM DSS6 grids as PRECIP_2_BYTE, rounding cells to 0.01 (Vortex 0.13.3) | ZLIB, keeping each cell's bits | none |

### Notebook qualification

Every example notebook that reads or writes DSS was run on the `java`, `native`
and `shadow` backends, and its outputs, DSS files and HEC-RAS results were compared.
No notebook behaves differently on `native`; every shadow comparison was
`identical` or `expected`; every HEC-RAS physical-cell result was bit-identical
across backends. Results per notebook are in the
[DSS native backend notebook qualification](development/dss-native-notebook-qualification.md).

Notebooks that teach the native engine directly:

- [322: Native DSS Records, Backends, and Copy-Out Recovery](notebooks/322_native_dss_records_and_recovery.md):
  DSS6/DSS7 round trips and merges, `sync=` policies, a backend comparison, paired data,
  locations and `RasDss.repair`, on public HEC data.
- [732: Native Gridded Import and Grid Tools on Real Precipitation](notebooks/732_native_gridded_import_and_grid_tools.md):
  `RasDssGrid` on AORC Zarr/NetCDF, IMERG HDF5, Stage IV GRIB1/GRIB2 and MRMS GRIB2, every grid tool
  and the zonal statistics.
- [731](notebooks/731_atlas14_shared_temporal_existing_model.md) (Atlas 14 export through
  `RasDssGrid` or HEC-Vortex), [916](notebooks/916_hrrr_precipitation_forecast.md) (HEC-RAS
  runs driven by native hourly HRRR forcing, validated against a full-source warp) and [917](notebooks/917_mrms_precipitation_qpe.md) (MRMS
  accumulation windows, overlaps, shapefile clipping and threads).

### HEC-RAS acceptance

`tests/test_rasdss_hecras_acceptance.py` runs public example plans through
`RasCmdr.compute_plan` on grids and boundary series written by each backend:

- boundary time series rewritten by either backend, as DSS6 or DSS7, gave results
  identical to the original example file;
- period grids (`PER-CUM`) are applied evenly over the period ending at part E;
  moving the period one hour moved the results one hour;
- zero-length grids (D = E), which the Java path can write and the native writer
  refuses, gave the same HEC-RAS results as one-hour periods in the tested runs.

Details are under
[HEC-RAS acceptance of written files](user-guide/dss-native-backend.md#hec-ras-acceptance-of-written-files).
HEC-RAS is run only through RAS Commander's APIs.

### Installation {#dss-installation}

!!! note "Published on PyPI"
    The current release of `ras-commander-fast-dss` is **0.3.0**:
    [pypi.org/project/ras-commander-fast-dss](https://pypi.org/project/ras-commander-fast-dss/)
    ([changelog](https://github.com/gpt-cmdr/ras-commander-fast-dss/blob/main/CHANGELOG.md)).
    The source is the public repository
    [gpt-cmdr/ras-commander-fast-dss](https://github.com/gpt-cmdr/ras-commander-fast-dss)
    (licence MIT AND BSD-3-Clause).

```bash
pip install ras-commander-fast-dss
```

`pip install ras-commander` already includes it, as a core dependency on CPython
wherever a wheel exists. You can also install it on its own, as above,
or install it with the DSS extras, which request
`ras-commander-fast-dss>=0.3.0,<0.4`:

```bash
pip install "ras-commander[dss]"          # + pyjnius, for the java and shadow backends
pip install "ras-commander[dss-native]"   # + pydsstools, affine, pyproj
```

Wheels (abi3, CPython 3.10 and later) are published for Windows x64, for Linux
x86_64 and aarch64 (manylinux and musllinux) and, from 0.3.0, for macOS arm64
and x86_64. ras-commander requests the engine only on those platforms. On any
other platform or interpreter (Windows ARM64, PyPy),
`pip install ras-commander-fast-dss` builds it from the source distribution,
which needs a Rust toolchain; installing ras-commander or its DSS extras never
starts a Rust build.

Where the engine is not installed, `auto` selects `java`.

pydsstools 3.1.0 requires NumPy below 2 on CPython 3.10 to 3.12. It is only in the
opt-in `dss-native` extra (used by `write_precip_grid_arrays` under `java`), so the
default install does not constrain NumPy.

`import ras_commander` never imports the engine; a DSS call resolves the backend. Check
the installed engine with:

```python
import importlib.metadata
import ras_commander_fast_dss as fast_dss

print(importlib.metadata.version("ras-commander-fast-dss"))
print(sorted(fast_dss.FEATURES))   # e.g. grid_srs_monolith_parity, gridded_import
```

Test for a capability with its `FEATURES` flag, not with a version number.

Existing [DSS operations](user-guide/dss-operations.md) keep their signatures on
every backend; the differences under `native` are listed in
[DSS Read and Write Backends](user-guide/dss-native-backend.md#differences-from-the-java-backend).

### What 0.1.2 changes for RAS Commander {#dss-0-1-2}

- **`sync=` names three flush policies.** See [below](#dss-repair). `True` now
  means one flush per write call; code that wants the 0.1.1 per-step behaviour
  passes `sync="step"`.
- **A `ras_commander_fast_dss.DssFile` session holds one native handle** after its
  first write, until it is closed. Close the session before renaming, replacing or
  deleting its file; on Windows, `os.replace` onto a file that a session holds
  fails. RasDss opens its own sessions for reading only, and closes them before it
  publishes a file. See [Sessions and file replacement](#dss-sessions).
- **New gridded sources:** NCEP Stage IV GRIB1, PRISM BIL and its zipped and 2025
  packages, SNODAS (header timing by default), and a loose GeoTIFF with an
  `.aux.xml` that sets only nodata. `RasDssGrid.get_features()` reports their
  flags (`gridded_grib1_stage4`, `gridded_prism_bil`, `gridded_snodas`).
- **Gridded import uses every core by default.** Pathnames, grid values and
  metadata equal those of `threads=1`; file bytes can differ by write timestamps. Kilometre-to-metre axis conversion now matches HEC-Vortex exactly.
- **DSS6.** Regular time-series merge and extend into existing records is now
  qualified against HEC's libraries. Writing a DSS6 *irregular pattern* (an `IR-`
  E part with a `TS-` D part) needs the engine's explicit opt-in
  `allow_unconfirmed_dss6_irregular_pattern=True`, because no HEC reader has
  confirmed such records. No RasDss writer passes that opt-in, so `RasDss` refuses
  those writes with `DssUnsupportedRecordError` and leaves no new file behind.
  Ordinary DSS6 irregular series are unaffected. Pathnames that are not printable
  ASCII are refused for writing (as in 0.1.1; now documented).

### Interrupted writes, `sync=` and `repair` {#dss-repair}

The scope is the engine's, and RAS Commander does not widen it:

- **Interrupted writes.** The engine's guarantee covers **process death**: the
  writing process killed at any point. The next native write reconciles the
  interrupted one when the file was consistent before it. It is not a power-loss
  or operating-system-crash guarantee, and a normal write never repairs damage it
  did not cause.
- **`sync=` (flush policy).** Every public writer of the engine accepts `sync=`,
  and the RasDss writers (`write_timeseries`, `write_timeseries_from_dataframe`,
  `write_paired_data`, `write_grid_timeseries`, `copy_grid_with_zero_tail`,
  `write_precip_grid_arrays`, `write_profile`, `write_location`), `RasDss.repair`
  and the `RasDssGrid` methods that write pass it through unchanged. In
  ras-commander-fast-dss 0.1.2:

    | `sync=` | Flushing |
    |---|---|
    | `"end"` (engine default; `True` means the same) | One `fsync` at the end of each write call. A call that stores several records (gridded import, grid tools, grid-to-point) flushes once, after its last record |
    | `"step"` | An `fsync` at every flush point of the transaction (the 0.1.1 meaning of `True`) |
    | `"none"` (`False` means the same) | No flush; the operating system writes the data later |

    The three policies make the same writes in the same order, so the
    process-death behaviour is the same in each. No policy is a power-loss
    guarantee: after a power loss or an operating-system crash, writes that were
    not flushed may be missing or torn. Use `"none"` only for scratch or
    regenerable files:

    ```python
    from ras_commander import RasDss

    RasDss.backend = "native"
    RasDss.write_timeseries("scratch.dss", "/A/B/FLOW//1HOUR/RUN/", times, values,
                            units="CFS", data_type="INST-VAL", sync="none")
    ```

    Left unstated (`sync=None`), RasDss sends nothing and the installed engine's
    own default applies; that default belongs to the engine, so state a value when
    a workflow depends on one. The `java` backend does not use `sync` (HEC's
    library manages its own flushing), and `shadow` applies it to the native repeat
    only. `RasDss.get_capabilities().attrs` reports
    `native_write_sync_available` (`FEATURES` flag `write_sync_policy`) and
    `native_write_sync_modes_available` (`write_sync_modes`); stating `sync` under
    `native` without the first raises `DssCapabilityError`. An unknown value is
    the engine's `ValueError`, raised before anything is written.

- **`repair(src, dest)`** is the recovery path for a damaged DSS7 file. It opens
  `src` read-only, copies the readable records that its documented discovery
  procedure reaches into a new file `dest`, verifies every copied record against
  its source, and reports what it did not copy. Bytes that no pointer reaches are
  out of scope. **A partial recovery is still published**, so always check
  `complete` and `not_copied`. A complete copy is not an integrity certificate
  for `src`, and copying a healthy file shows the mechanics, not salvage of a
  damaged one. `dest` must not exist. `repair` is for DSS7 files only. A DSS6
  file is not repaired by a copy: the next native write to it reconciles an
  interrupted write in place. In RAS Commander, `RasDss.repair` calls it on
  every backend (there is no Java equivalent):

    ```python
    from ras_commander import RasDss

    result = RasDss.repair("damaged.dss", "recovered.dss")
    if not result["complete"]:
        for pathname, reason in result["not_copied"]:
            print(pathname, reason)
    ```

    `ras_commander_fast_dss.repair(src, dest)` returns the same `dict`. The engine
    builds `dest` under a temporary name that no reader sees until it is
    published; `sync="end"` and `"step"` flush it once before it is verified and
    published, and `"none"` does not flush it.
    `RasDss.get_capabilities().attrs["native_repair_available"]` reports
    whether the installed engine has it (`FEATURES` flag `repair_copy_out`).

The engine's README section "Interrupted writes, `sync=` and `repair`" and its
DSS7 format notes give the full crash model and known limitations.

### Sessions and file replacement {#dss-sessions}

Code that uses the engine directly can keep a file open across calls with
`ras_commander_fast_dss.open(path)`, which returns a `DssFile`. From 0.1.2, the
first write through a `DssFile` opens one read+write handle, which the session
keeps until `close()` or the end of its `with` block. Every write still takes and
releases HEC's lock, so other programs see the file unlocked between writes.

**Coordination rule: close the `DssFile` before renaming, replacing or deleting
its file.** On Windows, `os.replace` onto a held file fails. RAS Commander's own
publish steps (`copy_grid_with_zero_tail(overwrite=True)`,
`write_precip_grid_arrays(overwrite=True)`) write to a temporary file, close every
handle they opened and only then replace the destination. If a caller's session
still holds the destination, the replace raises `PermissionError` naming this
rule, and the destination is left unchanged.

```python
import ras_commander_fast_dss as fast_dss

with fast_dss.open("forcing.dss") as session:
    session.write_timeseries(pathname, values, times=times, units="MM",
                             data_type="PER-CUM", sync="none")
# The session is closed here, so RasDss may now replace forcing.dss.
```

### Performance {#dss-performance}

**Which engine your calls use.** `RasDss` calls run on the native engine when the
default `auto` finds it, and on `java` (HEC Monolith through pyjnius) otherwise;
`PrecipMrms.to_dss` runs HEC-Vortex unless you pass `backend="native"`.
`RasDssGrid`, `repair` and the profile and location methods always run on the
native engine. The statements below describe the native engine,
`ras-commander-fast-dss` 0.1.2. Under `shadow` each call runs both paths, so it
is for qualification rather than speed.

Performance of the native engine is qualified internally against HEC's DSS C
library, pydsstools, hecdss, HEC Monolith and HEC-Vortex on a private corpus of
production model files; those files and the detailed results are not published.
The statements below summarize those evaluations. To measure on your own machine,
run `benchmarks/bench_public.py` from the
[engine repository](https://github.com/gpt-cmdr/ras-commander-fast-dss), which
generates its own data and checks every result. Absolute times depend on storage,
antivirus scanning and file layout.

- **Reads and catalogs** are on par with HEC's C library and pydsstools. On very
  large DSS7 catalogs pydsstools is somewhat faster, because FAST-DSS validates
  and normalizes every pathname it returns.
- **Compared with the Java path (HEC Monolith, RAS Commander's default `java`
  backend) and hecdss,** whole-dataset reads are many times faster on the
  `native` backend, because FAST-DSS decodes records directly into NumPy arrays
  without a per-record Python or Java crossing. The `native` backend also starts
  no JVM.
- **Gridded import** (`RasDssGrid.import_gridded`,
  `PrecipMrms.to_dss(backend="native")`) is on par with HEC-Vortex for
  continental grids and faster for smaller imports, with no JVM start-up. The
  grid tools and grid-to-point are slower than Vortex, because each output record
  is written separately.
- **Writes are durable by default and therefore slower.** By default the engine
  flushes to disk at the end of every write call (`sync="end"`), so that a killed
  process leaves a file HEC can read. The other tools, including the `java`
  backend, leave flushing to the operating system. For bulk loads of regenerable
  output, write inside a `DssFile` session with `sync="none"` (or pass
  `sync="none"` to the RasDss writers). Bulk series writes are then on par with
  the C-based tools. Writing many small records or paired-data records one call
  at a time remains noticeably slower than the C libraries, because of per-call
  overhead; reducing it is planned in the engine.

### Attributions and acknowledgments {#dss-attributions}

FAST-DSS is an independent, pure-Rust implementation of the HEC-DSS file format,
versions 6 and 7. It was written from HEC's published, MIT-licensed `hec-dss` C
and Fortran source; each format rule in the engine cites the HEC source file and
routine it follows. No HEC code is copied into the engine, and no HEC library is
linked or bundled.

HEC's software was the reference throughout development: the HEC-DSS C library
(through HEC's `hecdss` Python package) for DSS7, HEC Monolith for DSS6, paired
data, grids and Java-path parity, HEC-Vortex 1.1.0 and 0.13.3 (with their bundled
PROJ and GDAL) for the gridded importer, and public HEC-DSSVue, HEC-RAS and
HEC-HMS example data for the test fixtures. HEC-RAS runs through RAS Commander
confirmed that HEC-RAS reads the files the engine writes.

As a final independent check, the engine's output was compared with
[pydsstools](https://github.com/gyanz/pydsstools) 3.1.0 (MIT), a widely used
third-party Python library for HEC-DSS. The comparison covered 4,727 records
(21.6 million values) in 122 DSS6 and DSS7 files: 4,080 records were identical
bit for bit, 182 more were identical under a documented rule, and 183 of the 196
records that differed differed only in metadata. pydsstools could not read 209
of the records. HEC Monolith was used to break ties.

Thanks to the HEC developers for publishing `hec-dss`, HEC-Vortex and their
example data as open source, and to the pydsstools maintainers. The full
statement is in the engine README's
[Attributions and acknowledgments](https://github.com/gpt-cmdr/ras-commander-fast-dss#attributions-and-acknowledgments).
FAST-DSS is an independent open-source project, not affiliated with, endorsed by
or supported by HEC or USACE.
