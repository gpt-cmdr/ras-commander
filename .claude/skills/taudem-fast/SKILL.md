---
name: taudem-fast
description: "Install and run taudem-fast, the Rust port of TauDEM (pitremove, d8flowdir, aread8, threshold, streamnet, dinfflowdir, areadinf, plus fused pipeline/delineate), correctly: C++ flag mapping, MPI rank emulation, memory modes, receipts, and what it refuses. Use for any terrain conditioning, flow routing, stream network or catchment delineation task that would otherwise call C++ TauDEM."
shared_corpus: true
harness_scope: shared
source_owner: gpt-cmdr
security_review: internal
---

# taudem-fast

> Canonical source: [gpt-cmdr/TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/.claude/skills/taudem-fast/SKILL.md).
> ras-commander and hms-commander ship identical copies; change the canonical file first, then copy it.

taudem-fast is a GPL-3.0 Rust port of [TauDEM](https://github.com/dtarb/TauDEM)
(repository: [gpt-cmdr/TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast)).
It gives the same results as C++ TauDEM for the tools it ports, runs each tool
in one multithreaded process without MPI, and can stay within a fixed memory
budget. Treat C++ TauDEM as the specification: when a result matters, prove
equivalence with the [taudem-fast-validation](../taudem-fast-validation/SKILL.md) skill.

## 1. Decide whether taudem-fast applies

- **Ported:** `pitremove`, `d8flowdir`, `aread8`, `threshold`, `streamnet`,
  `dinfflowdir`, `areadinf`. **Added:** `pipeline` (fused raster stages),
  `delineate` (DEM to COG rasters, GeoParquet streams/catchments/outlets and
  QA JSON), `polygonize`, `edge-qa`.
- **Refused (use C++ TauDEM):** `aread8 -o` and `-wg`, `areadinf -o`,
  `d8flowdir -sfdr`, `streamnet -o` and `-netlyr`, and every unported tool
  (`moveoutletstostrm`, `gridnet`, `peukerdouglas`, `dropanalysis`,
  `d8hdisttostrm`, `gagewatershed`, `slopearea`, `twi`, ...). taudem-fast
  exits with an error naming the option; never strip the option to make a
  command run.
- Inputs and outputs are GeoTIFF (first band). C++ TauDEM's other GDAL
  formats (VRT, IMG, ESRI grid, SAGA) are not read or written.

## 2. Get the executable

- **Python (Windows x64, Linux x86_64):** `pip install taudem-fast`. It
  installs the release executable as a script; locate it with
  `python -m taudem_fast --version` or `taudem_fast.find_taudem_fast_bin()`.
  ras-commander and hms-commander install it as a dependency.
- **Archives:** Windows x64 zip or static Linux x64 (musl) tarball from
  [GitHub Releases](https://github.com/gpt-cmdr/TauDEM-fast/releases); check
  `SHA256SUMS` before use.
- **Source:** Rust 1.99.1, `cargo build --release --locked` in `rust/`.
- Record `taudem-fast --version` with every result. Do not install into a
  user's or a shared environment without agreement.

## 3. Translate a C++ TauDEM command

The ported subcommands accept TauDEM's single-dash flags and lowercase tool
names. Drop the MPI launcher:

```text
mpiexec -n 8 PitRemove -z dem.tif -fel fel.tif
  -> taudem-fast pitremove -z dem.tif -fel fel.tif
mpiexec -n 8 D8FlowDir -fel fel.tif -p p.tif -sd8 sd8.tif
  -> taudem-fast d8flowdir -fel fel.tif -p p.tif -sd8 sd8.tif
mpiexec -n 8 AreaD8 -p p.tif -ad8 ad8.tif [-nc]
  -> taudem-fast aread8 -p p.tif -ad8 ad8.tif [-nc]          (--ad8-nc PATH writes both)
mpiexec -n 8 Threshold -ssa ad8.tif -src src.tif -thresh 100
  -> taudem-fast threshold -ssa ad8.tif -src src.tif -thresh 100
mpiexec -n 8 StreamNet -fel ... -p ... -ad8 ... -src ... -ord ... -tree ... -coord ... -net ... -w ...
  -> taudem-fast streamnet <same flags> --emulate-ranks 8
```

- **Ranks matter only for StreamNet.** C++ StreamNet numbers links and orders
  records by MPI partition. To reproduce an `mpiexec -n N` run, pass
  `--emulate-ranks N` (standalone `streamnet` defaults to 1; `delineate`
  defaults to 8). Every other tool's output is independent of rank and
  thread counts.
- **Threads:** `RAYON_NUM_THREADS` limits workers. On the five benchmarked
  public DEMs (`1.64 M–608.1 M` cells), outputs were verified cross-thread
  exact across `1–8` threads for the fused `pipeline` and standalone
  `pitremove`/`d8flowdir`/`aread8` (and across the four smaller DEMs up to
  `83.2 M` cells for `threshold`, `streamnet`, `dinfflowdir`, and `areadinf`);
  retain project-specific validation via
  [taudem-fast-validation](../taudem-fast-validation/SKILL.md) on other inputs.
  For the fused D8 `pipeline`, peak working set stayed flat across `1–8`
  threads and `72%–77%` below 4-rank C++ TauDEM 5.3.7 (including the partial
  C++ run on 608 M Lake Maurepas; standalone `pitremove` steps up once from
  `1T` to `2T` when tile-parallel Priority-Flood activates — e.g.,
  `0.161 → 0.240 GiB` on Muncie — and C++ D-infinity memory was not measured).
  On 8+ core hosts, `RAYON_NUM_THREADS=6` is typically the best single-job
  balance of speed and efficiency (`88%–91%` of 8-thread fused-pipeline speed
  at `65%–83%` efficiency on `36 M–608 M` DEMs). As practical guidance
  (concurrent multi-terrain batches were not directly benchmarked, and only
  one benchmarked DEM was under `5 M` cells — `1.64 M` Logan, at `41%`
  efficiency at `4T` vs `77%–95%` on `36 M–608 M` terrains),
  `RAYON_NUM_THREADS=4` is typically preferred for concurrent batches or
  `< 5 M`-cell DEMs. Treat these settings as typical, not universal (depends
  on DEM size, flat fraction, host cores, and concurrency; see the
  [2026-12-04 thread-scaling report](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/bench/results/2026-12-04-thread-scaling.md)).
- Output conventions match TauDEM: fel Float32 nodata `-3e38`, p and src
  Int16 nodata `-32768`, sd8 and ad8 Float32 nodata `-1`, D8 direction 1 =
  east, counterclockwise. Outputs are tiled Deflate GeoTIFF (BigTIFF when
  needed), so file bytes differ from C++ even when every sample is equal.

## 4. Prefer the fused commands for whole workflows

- `taudem-fast pipeline -z dem.tif [-fel] [-p] [-sd8] [-ad8] [-src -thresh N]`
  reads the DEM once and writes only the requested rasters.
- `taudem-fast delineate -z dem.tif --out DIR (--stream-area-sqmi SQMI | --thresh CELLS)`
  runs PitRemove through StreamNet and writes `filled_dem.tif`,
  `flow_direction.tif`, `flow_accumulation_sqmi.tif`, `edge_contamination.tif`
  (COGs), `subcatchments.geoparquet`, `streams.geoparquet`,
  `outlets.geoparquet` and `qa.json`. Useful options:
  - `--write-native-rasters DIR`: also write the files the C++ chain leaves
    (`d8.tif`, `d8_slope.tif`, `d8_area_checked.tif`, `stream_mask.tif`,
    `catchment_labels.tif`, `streams.shp`, `stream_tree.dat`, ...). Use this
    whenever results will be compared with C++.
  - `--no-edge-check` uses unchecked area (AreaD8 `-nc`) for streams.
  - `--flow-direction-method dinfinity` adds D-infinity rasters; streams and
    catchment labels still come from D8.
  - `--stream-area-sqmi` converts square miles to cells from the CRS linear
    unit (US survey foot handled exactly); `--thresh` gives cells directly.
  - `delineate` and `polygonize` need a projected CRS with a known linear
    unit and refuse others with `CRS_OR_UNITS_UNVERIFIED`. The raster tools
    accept geographic DEMs (TauDEM's latitude-dependent cell lengths), so a
    geographic DEM can run through `pipeline`/`streamnet` but must be
    reprojected for `delineate`.

## 5. Size the run

- `--mode auto|in-memory|tiled`, `--max-memory 4G`, `--scratch-dir DIR`.
  `auto` (default) goes tiled when the in-memory estimate exceeds the budget.
  In memory the pipeline peaks at about 9 to 12 bytes per cell (ELC, 1.14
  billion cells: 12.5 GiB); tiled runs stay within `--max-memory`.
- `delineate --mode tiled` may raise its budget for the stream and catchment
  stages up to `--max-memory-hard` (default twice the cap). Set both equal for
  a fixed budget; a raise is warned on stderr and recorded as
  `memory_budget_raise` in the receipt.
- Tiled and in-memory runs give the same products. `aread8 --exact-area`
  (tiled only) deliberately differs from TauDEM above 2^24 cells; do not use
  it when C++ equivalence is required.
- Put `--scratch-dir` on a fast local disk, never a cloud-synced folder.

## 6. Keep evidence

- `--receipt-json PATH` (delineate) records version, source and terrio
  revisions, input sizes and SHA-256, parameters (threshold text and Float32
  value), counts, outputs, stage timings and peak memory.
  `--input-digest PATH=SHA256` reuses a digest the caller already has.
- `--profile-json PATH` (every command) records read/compute/write time and
  memory high-water marks.
- Report: command line, version, mode and budget, threshold, rank emulation,
  outputs, and any validation status from the validation skill.

## 7. Through RAS Commander or HMS Commander

Prefer the library API when the work is part of a model workflow:
`RasTauDem.delineate()` (ras-commander) or `HmsTauDEM` (hms-commander) choose
taudem-fast per tool (`engine="auto"`), route refused options to C++ TauDEM,
emulate ranks to match `num_processes`/`mpi_processes`, and record the engine
used per step. `engine="taudem"` forces C++, `engine="taudem-fast"` forbids
the fallback. Report `engine` and `tool_engines` with the result.
