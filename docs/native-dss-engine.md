---
title: Native Rust DSS Engine (fast-dss)
description: RAS Commander's native Rust HEC-DSS 6 and 7 engine and gridded importer (ras-commander-fast-dss) — Java-free DSS reads/writes, HEC-Vortex replacement, crash-safe writes, and performance.
social_image: assets/ras-commander-fast-dss_social.png
social_image_alt: "RAS Commander Fast-DSS: Native Rust DSS Engine"
---
# DSS Engine (fast-dss)

<p align="center"><img src="../assets/ras-commander-fast-dss_logo.svg" alt="RAS Commander Fast-DSS: Native Rust DSS Engine" width="450"></p>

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

## Backends and how to choose one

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

## Reads and writes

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

## Gridded import and tools (HEC-Vortex replacement) {#gridded-import-and-tools}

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

## Intended differences {#dss-intended-differences}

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

## Notebook qualification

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

## HEC-RAS acceptance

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

## Installation {#dss-installation}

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

## What 0.1.2 changes for RAS Commander {#dss-0-1-2}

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

## Interrupted writes, `sync=` and `repair` {#dss-repair}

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

## Sessions and file replacement {#dss-sessions}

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

## Performance {#dss-performance}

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

## Attributions and acknowledgments {#dss-attributions}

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
