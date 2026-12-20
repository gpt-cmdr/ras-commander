---
title: Native Rust Mesh Engine (fast-mesh)
description: RAS Commander's opt-in native Rust 2D mesh engine (ras-commander-fast-mesh) implementing HEC-RAS 7.0.1 and RAS2025 mesher rules, qualification workflow, and thread-scaling benchmarks.
social_image: assets/ras-commander-fast-mesh_logo_1024.png
social_image_alt: "RAS Commander Fast-Mesh: Native Rust Mesh Engine"
---
<a id="mesh-engine"></a>

# Mesh Engine (fast-mesh, opt-in)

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

## Choosing the engine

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

## Validate before relying on it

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

## Evidence and limits (0.1.0)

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

### Thread scaling and peak memory (public eBFE corpus)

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

## Installation and discovery {#mesh-installation}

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

## Other engines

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
