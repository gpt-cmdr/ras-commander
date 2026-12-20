# DSS Modules

Classes for reading and writing HEC-DSS files.

## RasDss

Read HEC-DSS files for boundary condition extraction and write DSS time-series
or gridded precipitation records.

`RasDss.backend` defaults to `auto`: the native ras-commander-fast-dss engine when
it is installed and ready, otherwise HEC Monolith (Java). Set
`RasDss.backend = "java"` or `RAS_COMMANDER_DSS_BACKEND=java` to keep Java; see
[DSS Read and Write Backends](../user-guide/dss-native-backend.md#auto-default).
`write_grid_timeseries()` writes arrays directly to grids on either backend.
`write_precip_grid_arrays()` writes through the native engine, or through
pydsstools under `java`.

### Methods

#### write_precip_grid_arrays(dss_file, pathname, data, interval_bounds, *, transform, crs, units, nodata=None, overwrite=False)

Write NumPy interval-depth arrays directly to DSS7 specified-time grids. The
native backend (the default) writes through ras-commander-fast-dss and needs
`affine` and `pyproj`; the `java` backend uses the optional
`ras-commander[dss-native]` extra (gyanz/pydsstools). Neither needs Java or Vortex.
The notes below apply to the pydsstools route.
Windows still requires the Visual C runtime and UCRT; a compatible wheel does
not require a compiler. Tested pydsstools 3.1.0 provides Windows x64 wheels for
CPython 3.9–3.13, not 3.14. See the
[runtime and Python dependency details](../user-guide/dss-operations.md#direct-precipitation-arrays-to-dss7)
before selecting this backend.
`data` is `(time, row, column)` with row zero north. Provide `n_times+1`
timezone-naive whole-minute boundaries, projected CRS, square north-up Affine
transform, and explicit inches or mm units. Records use PER-CUM depth. No
reprojection or numeric unit conversion is performed. NaN/masked values and
`nodata` become native DSS missing values. Existing files fail unless
`overwrite=True`, which replaces the whole file after writing and readback.

Returns exact pathnames with D/E interval start/end times. See
[Direct precipitation arrays](../user-guide/dss-operations.md#direct-precipitation-arrays-to-dss7)
for an example and compatibility limits.

#### get_catalog(dss_file)
Get catalog of all paths in a DSS file.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file

**Returns:** DataFrame with one `pathname` column containing full DSS paths

#### read_timeseries(dss_file, pathname)
Read a single time series from DSS.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file
- `pathname` (str): Full DSS pathname

**Returns:** DataFrame with datetime index and value column

#### read_multiple_timeseries(dss_file, pathnames)
Read multiple time series at once.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file
- `pathnames` (list): List of DSS pathnames

**Returns:** Dict of {pathname: DataFrame}

#### read_paired_data(dss_file, pathname, *, ignore_d_part=True, dtype="stored")
Read one paired-data record with every curve.

**Returns:** DataFrame indexed by the ordinates (`"ordinate"`), one column per
curve, stored precision by default (`float32` PD, `float64` PDD). `attrs` carry
`pathname`, `record_pathname`, `dss_file`, `record_type`, `dss_version`,
`stored_dtype`, `n_ordinates`, `n_curves`, `x_parameter`, `y_parameter`,
`x_units`, `x_type`, `y_units`, `y_type`, `labels`, `x_precision`,
`y_precision` and `time_zone`. Raises `DssPathnameNotFoundError` or
`DssRecordTypeError` on every backend. See the
[canonical DSS API](../user-guide/dss-native-backend.md#canonical-dss-api-for-consumers-hms-conformance-target).

#### read_grid(dss_file, pathname, *, allow_unqualified_native=False)
Read one exact grid record as a dictionary (`data` float32, row zero south,
`row_order="south_up"`). Under `backend="native"` it raises
`DssCapabilityError` unless the installed ras-commander-fast-dss advertises qualified
grid CRS strings (`grid_srs_monolith_parity`) or
`allow_unqualified_native=True` is passed.

#### get_capabilities()
DataFrame of `operation`, `java`, `native`, `shadow` and `note`: which
backend supports each public DSS operation.

#### write_paired_data(dss_file, pathname, x_values, y_values=None, x_units=None, y_units=None, x_type=None, y_type=None, labels=None, create_if_missing=True, *, x_precision=None, y_precision=None, value_type="auto", dss_version=None)
Write one paired-data record with one or more curves, as a new record or a whole
replacement.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file
- `pathname` (str): DSS pathname with exactly six parts
- `x_values` (array|DataFrame|Series): The ordinates, or the frame from
  `read_paired_data` (then omit `y_values`; its `attrs` supply metadata left as `None`)
- `y_values` (array): The curves: 1-D, or 2-D with shape `(len(x_values), n_curves)`
- `x_units`, `y_units`, `x_type`, `y_type` (str): Units and axis types. Blank if `None`
  and not in `attrs`
- `labels` (list): Curve names, one per curve. Default: a frame's string column names
- `create_if_missing` (bool): Create a missing file, default `True`
- `x_precision`, `y_precision` (int): Display precision, both -1 or both 0-9
- `value_type` (str): `"auto"` (float32 input stores PD, type 200; anything else PDD,
  type 205), `"float"` or `"double"`
- `dss_version` (int): 6 or 7 for a new file; an existing file must match

**Returns:** `None`. A failed write raises. See
[Writes](../user-guide/dss-native-backend.md#writes) for what the native writer refuses.

#### write_timeseries(dss_file, pathname, times, values, ..., dss_version=None)
Write a single time series to DSS.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file
- `pathname` (str): Full DSS pathname
- `times` (list|DatetimeIndex|ndarray): Datetime values
- `values` (list|ndarray): Numeric values
- `units` (str): Units, default `CFS`
- `data_type` (str): DSS data type, default `INST-VAL`
- `create_if_missing` (bool): Create a missing file, default `True`
- `dss_version` (int|None): Keyword-only DSS 6 or DSS 7 selection for new
  files. The default `None` preserves the bridge's current default. An explicit
  value must match an existing file.

Datetime values must be timezone-naive and aligned exactly to whole minutes.
Callers with timezone-aware data must explicitly convert it to the intended
HEC-RAS model clock and remove timezone metadata before writing.
For simulations spanning a daylight-saving fallback, choose a fixed-offset or
otherwise strictly increasing model clock; merely stripping timezone metadata
from a repeated local hour creates ambiguous duplicate model times.

Backends: `java` writes through HEC Monolith. `native` writes through
ras-commander-fast-dss (no JVM; `DssCapabilityError` when the wheel has no writers) and
keeps the same file, version and missing-value rules. `shadow` writes with
Java and compares a native repeat on a temporary copy. The native writer
refuses some input that Java truncates (see
[Writes](../user-guide/dss-native-backend.md#writes)).

#### repair(src, dest, *, sync=None)
Copy the readable records of a damaged DSS7 file into a new DSS7 file through
ras-commander-fast-dss 0.1.1 or later (`sync=` from 0.1.2), on every backend (there is no Java
equivalent). `src` is opened read-only; `dest` must not exist. A partial
recovery is still published, so always check `complete` and `not_copied` in the
returned `dict`. See
[Interrupted writes and `repair`](../native-dss-engine.md#dss-repair).

**Parameters:**
- `src` (str|Path): Existing DSS7 file
- `dest` (str|Path): New file to create
- `sync` (keyword, optional): The engine's flush policy (`"end"`, `"step"`,
  `"none"`, `True` or `False`), passed unchanged; `None` leaves the engine default

**Returns:** The engine's result `dict` (`records_copied`, `not_copied`,
`ledger`, `complete`, ...). Raises `FileExistsError` if `dest` exists,
`ImportError` without ras-commander-fast-dss and `DssCapabilityError` when the
installed engine has no `repair`.

#### get_file_version(dss_file)
Return the HEC-DSS major file version. Uses the selected backend; a non-DSS
file raises `DssInvalidFileError` (a `ValueError`).

**Parameters:**
- `dss_file` (str|Path): Existing DSS file

**Returns:** Integer `6` or `7`.

#### write_grid_timeseries(dss_file, pathname, data, times, grid_info, ..., dss_version=None)
Write a time-varying spatial grid series to DSS.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file
- `pathname` (str): DSS grid pathname template; A/B/C/F are preserved and D/E
  are replaced per timestep
- `data` (ndarray): Shape `(n_times, n_rows, n_cols)`
- `times` (list|DatetimeIndex|ndarray): `n_times + 1` interval boundaries or
  `n_times` interval end times
- `grid_info` (dict): Grid metadata such as `cellsize`, `origin`, `crs`,
  `units`, and `data_type`
- `create_if_missing` (bool): Create a missing file, default `True`
- `dss_version` (int|None): Keyword-only DSS 6 or DSS 7 selection for new
  files. The default `None` preserves the bridge's current default. An explicit
  value must match an existing file. Explicit DSS6 writes use the Monolith's
  version-specific safe precipitation-compression base/scale ordering unless
  those values are supplied in `grid_info`. The `native` backend needs no such
  workaround: it stores `compression_base` and `compression_scale_factor` as
  named (see [Writes](../user-guide/dss-native-backend.md#writes)).

**Returns:** List of DSS pathnames written.

Grid timestamps must also be timezone-naive. ras-commander does not infer a
model timezone or silently convert aware timestamps.

#### copy_grid_with_zero_tail(source_dss, output_dss, pathname, tail_intervals, ...)

Create a non-destructive DSS grid derivative containing one selected grid
family followed by explicit zero-valued intervals.

The intended workflow is to prepare a run-local gridded precipitation or
rainfall-excess DSS derivative for a HEC-RAS rain-on-grid scenario. A caller can
keep an AORC-like source immutable, optionally express UTC grid timestamps on
the model clock with an explicitly chosen shift, optionally rename the forcing
family and apply an approved whole-cell origin translation, then append
explicit zero-forcing intervals. Those zero intervals allow the model run to
continue through post-storm routing or recession after the source rainfall
ends.

In the source PR workflow, `RasScenario` accepted this already-prepared
`forcing_excess_dss` and wired it to Gridded/DSS precipitation. The derivative
was prepared upstream; `RasScenario` did not directly call this method.

This method does not calculate rainfall or rainfall excess, scientifically
transpose a storm, reproject, resample, or interpolate grids, infer a time
zone, or decide engineering suitability. The caller remains responsible for
those scientific and study-specific decisions.

**Parameters:**

- `source_dss` (str|Path): Existing DSS6 or DSS7 source. It is never modified.
- `output_dss` (str|Path): Destination derivative. It must differ from the
  source. An output symlink, junction, or other reparse point is rejected
  before it can be followed. Only its parent directory is safely resolved;
  the requested final path component is preserved lexically through
  publication.
- `pathname` (str): Exact A/B/C/F family selector with blank D and E parts,
  such as `/SHG/BASIN/PRECIPITATION///AORC/`.
- `tail_intervals` (int): Positive number of zero-valued intervals to append.
- `time_shift_minutes` (int): Optional signed whole-minute shift applied to
  every source and tail window.
- `output_pathname` (str|None): Optional output A/B/C/F family, also with blank
  D/E parts. When omitted, the caller selector's A/B/C/F casing is preserved;
  source selection itself remains case-insensitive and rejects case-ambiguous
  families.
- `x_shift`, `y_shift` (float): Optional origin translations in the grid's
  horizontal units. Each must be an exact whole-cell increment.
- `overwrite` (bool): If `True`, atomically replace an existing destination
  after complete temporary readback. If `False`, publish atomically with a
  create-if-absent hard link; a filesystem without hard-link support fails
  closed and never falls back to replacement.

**Returns:** A summary dictionary containing DSS version, accepted source
SHA-256, source/output coverage, interval, translations, rewritten source
paths, and appended paths.

The output always contains only the selected family plus its tail; unrelated
source records are not copied. The source DSS major version is preserved. All
matched records must form one unambiguous, uniform, contiguous family with
consistent shape, spatial reference, resolution, origin, parameter metadata,
NoData value and footprint, and compression configuration. Tail cells are zero
where the source footprint contains data and remain NoData everywhere else.
The safe-rewrite path currently supports Albers/SHG and specified grids; other
grid metadata classes fail closed rather than being converted implicitly.
Accepted legacy double-leading pathname syntax is canonicalized to the normal
single-leading `/A/B/C/D/E/F/` form before records are written. D/E parts must
use exact minute-granularity `DDMMMYYYY:HHMM` syntax with English uppercase
month tokens. The narrow valid `2400` spelling means next-day midnight;
`24:01` through `24:59` are rejected. Native HEC-DSS grid catalogs spell a
midnight record end as prior-day `2400` and the same instant as a following
record start as next-day `0000`. Returned derivative pathnames use this
role-specific native spelling, while raw timing and parsed instants must still
match exactly.

The method validates the source in a streaming first pass, then rereads and
writes one source frame per writer call and reuses one zero frame for the tail.
It does not stack the source family or materialize the complete tail in memory.
The source file is hashed in chunks before catalog access, after prevalidation,
and after the write-read pass. Any detected digest mismatch aborts before
publication; these checkpoints are not a continuous file lock.

After writing, the temporary derivative must preserve the source DSS major
version and contain the independently derived exact catalog. Every temporary
record is then reopened one at a time. Rewritten source frames must match an
exact normalized float32 digest (canonical NaN and signed zero), tails must
contain exact zero on data cells and the stable source NoData mask, raw timing
must match the expected window, and all write-relevant metadata must match the
source reference except for the requested mechanical origin translation.

For `overwrite=False`, hard-link creation is the atomic no-clobber instruction:
if another writer wins the final race, `FileExistsError` is raised and that
destination is preserved. Unsupported hard links raise `OSError` and leave the
destination absent. For `overwrite=True`, same-directory `os.replace()` is
atomic, but the new derivative replaces the old destination's timestamps,
permissions/ACL details, hard-link identity, and other file metadata.
Because the final output component is not resolved or followed after its
initial reparse-point check, a competing entry at that exact name either wins
the no-clobber hard-link race or is itself replaced under `overwrite=True`;
the implementation does not redirect publication through that entry to a
different target.

Time, pathname, and origin changes are lexical/mechanical metadata transforms,
not scientific transformations of the forcing.

Stable failures include `FileNotFoundError` for a missing source,
`FileExistsError` for no-clobber conflicts, `IsADirectoryError` for non-file DSS
paths, `ValueError` for unsafe inputs/families/metadata, `ImportError` when the
optional Java bridge is unavailable, `OSError` for filesystem publication
failures, and `RuntimeError` for source-stability or DSS I/O/readback failures.

```python
result = RasDss.copy_grid_with_zero_tail(
    "source.dss",
    "derivative.dss",
    "/SHG/BASIN/PRECIPITATION///AORC/",
    3,
    time_shift_minutes=-300,
    output_pathname="/SHG/BASIN/PRECIPITATION///AORC-SHIFTED/",
    x_shift=2000,
    y_shift=3000,
)
print(result["appended_pathnames"])
```

Common SHG precipitation metadata:

```python
grid_info = {
    "cellsize": 2000,
    "origin": (1096000, 1516000),
    "crs": "SHG",
    "units": "mm",
    "data_type": "PER-CUM",
}
```

<a id="extract_boundary_timeseriesboundaries_df-ras_object"></a>

#### extract_boundary_timeseries(boundaries_df, project_dir=None, ras_object=None)
Extract all DSS boundary conditions from a project.

**Parameters:**
- `boundaries_df` (DataFrame): From ras.boundaries_df
- `project_dir` (str|Path|None): Directory for resolving relative DSS paths
- `ras_object` (RasPrj|None): Project object, passed by keyword

**Returns:** Copy of the boundary DataFrame with a `dss_timeseries`
column. Unread or unsuccessful entries remain `None`; inspect logged warnings
for missing paths and read failures.

#### get_info(dss_file)
Get DSS file information.

**Parameters:**
- `dss_file` (str|Path): Path to DSS file

**Returns:** Dict with filepath, filename, file size, total pathname count, and
a preview of the first five catalog rows.

## RasDssGrid

Gridded import and grid tools for DSS files: thin wrappers around the
`ras_commander_fast_dss.gridded` namespace. Every method runs on the optional
ras-commander-fast-dss engine, whatever `RasDss.backend` is, and returns the
engine's result unchanged. See
[Engine-only operations](../user-guide/dss-native-backend.md#engine-only-operations) and
notebook [732](../notebooks/732_native_gridded_import_and_grid_tools.md).

::: ras_commander.dss.RasDssGrid.RasDssGrid
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

## RasDssPlanExport

Host-side export of plan HDF results into the plan's DSS file, written through
ras-commander-fast-dss `write_batch`. It is opt-in, writes only the plan's own F part
(the plan Short Identifier stored in the HDF), never deletes a record, and refuses a
locked file. `export` modifies the existing DSS file you pass, in place, and does not check
that it is a copy. To preserve the original, copy it first and pass the copy.

A series the file already holds is replaced, so a shorter re-run leaves none of the earlier
run's values in the blocks it writes. This needs ras-commander-fast-dss 0.3.0 or later, which
lists `write_ts_replace_mode` in `FEATURES`. Older engines can only merge, so `export` raises
`DssCapabilityError` and writes nothing; a series the file does not hold yet exports on either.
If the file also holds blocks that the new run does not reach, such as the later months of a
longer run, `export` raises `ValueError`. Pass `keep_other_blocks=True` to keep those blocks;
the report lists them with status `kept`.

This release derives
1D cross-section `STAGE` and `FLOW` hydrograph series; `compare_native` reports every
other native record (`FLOW-CUM`, profile paired data, structure and area series) as
`not_derived`. The column contracts are `dss_plan_export_comparison` and
`dss_plan_export_report` in `ras_commander.schemas`.

::: ras_commander.dss.RasDssPlanExport.RasDssPlanExport
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

## Usage

```python
from ras_commander.dss import RasDss

# Get catalog of DSS contents
catalog = RasDss.get_catalog("/path/to/file.dss")
print(catalog)

# Read time series
pathname = "/BASIN/GAGE1/FLOW/01JAN2020/1HOUR/OBS/"
df = RasDss.read_timeseries("/path/to/file.dss", pathname)
print(df)

# Write a small SHG gridded precipitation DSS
import numpy as np
import pandas as pd

data = np.arange(5 * 10 * 10, dtype="float32").reshape(5, 10, 10)
times = pd.date_range("2020-01-01 01:00", periods=5, freq="h")
written = RasDss.write_grid_timeseries(
    "/path/to/precip.dss",
    "/SHG/WATERSHED/PRECIP/01JAN2020:0000/01JAN2020:0100/SYNTHETIC/",
    data,
    times,
    {
        "cellsize": 2000,
        "origin": (1096000, 1516000),
        "crs": "SHG",
        "units": "mm",
        "data_type": "PER-CUM",
    },
)
print(written)

# Extract all boundary conditions from project
from ras_commander import init_ras_project, ras
init_ras_project("/path/to/project", "6.5")
bc_data = RasDss.extract_boundary_timeseries(ras.boundaries_df, ras_object=ras)
```

## Grid Java API Mapping

`write_grid_timeseries()` uses the same lazy pyjnius/HEC Monolith setup as the
time-series methods. The Python inputs map to Java objects as follows:

| Python input | HEC Monolith class/member |
| --- | --- |
| `dss_file` | `hec.heclib.grid.GriddedData.setDSSFileName()` |
| A/B/C/F parts of `pathname` | `GriddedData.setGriddedPathnameParts()` |
| Generated D/E timestep windows | `GridInfo.setGridTimes()` and `GriddedData.setGriddedTimeWindow()` |
| `data[i]` flattened row-major | `hec.heclib.grid.GridData(float[], GridInfo)` |
| `grid_info["crs"] == "SHG"` | `hec.heclib.grid.AlbersInfo` with NAD83 SHG parameters |
| Other WKT CRS strings | `hec.heclib.grid.SpecifiedGridInfo.setSpatialReference()` |
| `cellsize`, `origin`, cell counts | `GridInfo.setCellInfo()` |
| `units`, `data_type` | `GridInfo.setParameterInfo()` |
| compression settings | `GridInfo.setCompressionInfo()` |

The bundled HEC Monolith exposes `hec.io.GridContainer`, but the ras-commander
Monolith cache does not include a `SpatialGridBean` class. The equivalent grid
payload is `GridData` plus a `GridInfo` subclass (`AlbersInfo`,
`SpecifiedGridInfo`, or `HrapInfo`). This writer stores records through
`GriddedData.storeGriddedData()` because that is the stable grid write path from
pyjnius for the Monolith version used by ras-commander.

## RasUnsteady DSS inventory

### get_dss_boundaries(unsteady_file, ras_object=None)

Return the DSS-linked boundary inventory for one unsteady-flow file. Canonical
2D identity columns are `area_2d` and `bc_line_name`, matching
`ras.boundaries_df`. The older `sa_2d_name` and `bc_line` columns remain equal
compatibility aliases but are deprecated. The returned DataFrame records this
mapping in `df.attrs["deprecated_columns"]`.

The current mutation methods retain their compatibility parameter names. For
example, pass `sa_2d_name=row["area_2d"]` and
`bc_line=row["bc_line_name"]` to `set_boundary_dss_link()`. Canonical mutation
keyword aliases are not added in this release.

## Read behavior

`read_timeseries()` accepts `start_date` and `end_date`. The Java backend
returns the complete series without applying those filters; the native and
shadow backends apply the window (see
[DSS Read and Write Backends](../user-guide/dss-native-backend.md)). Returned
`attrs` retain pathname, units, type, interval, and source path.

Java DSS handles are write-capable. Check that a source exists before opening it;
some read paths can create a missing file. Use a verified disposable copy when
source immutability is required. These APIs do not guarantee read-only file access.

## Requirements

- `pip install pyjnius`
- Java 8+ (JRE or JDK)
- HEC Monolith libraries (auto-downloaded on first use)

## Complete source reference

### RasDss source reference

::: ras_commander.dss.RasDss.RasDss
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - check_data_availability
        - check_file_exists
        - check_pathname
        - check_pathname_exists
        - check_pathname_format
        - copy_grid_with_zero_tail
        - extract_boundary_timeseries
        - find_matching_pathnames
        - get_catalog
        - get_file_version
        - get_info
        - is_pathname_available
        - is_valid_pathname
        - read_associated_location
        - read_grid
        - read_location
        - read_multiple_timeseries
        - read_profile
        - read_timeseries
        - repair
        - shutdown_jvm
        - write_grid_timeseries
        - write_location
        - write_paired_data
        - write_profile
        - write_timeseries
        - write_timeseries_from_dataframe
