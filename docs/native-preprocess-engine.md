---
title: Experimental Rust Geometry Preprocessor (fast-preprocess)
description: Opt-in experimental Rust HEC-RAS geometry preprocessing engine (ras-commander-fast-preprocess 0.2.0) — scope guard, thread-scaling benchmarks, installation, and validation harness. Not for regulatory use.
social_image: assets/ras-commander-fast-preprocess_social.png
social_image_alt: "RAS Commander Fast-Preprocess: Experimental Rust Geometry Preprocessor (Opt-In)"
---
<a id="preprocess-engine"></a>

# Geometry Preprocessing Engine (fast-preprocess, experimental)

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

## Thread scaling, per-stage breakdown, and peak memory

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

## Installation {#preprocess-installation}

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
