# DSS Subpackage Contract

This file is the canonical local instruction file for `ras_commander/dss/`.

## Scope

- Parent guidance from `ras_commander/AGENTS.md` and the repo root still applies.
- This directory handles HEC-DSS access through the native engine
  (ras-commander-fast-dss: reads and writes; the default backend through `auto`), the
  Java-based Monolith bridge (`java`, `shadow`, and `auto` where the engine is absent),
  and optional precipitation-grid writing through pydsstools on `java`.

## Architecture

- Public API: `RasDss`, `RasDssGrid`, `RasDssPlanExport`
- `RasDssPlanExport` derives DSS records from a plan HDF's `Output Blocks` and writes them
  with FAST-DSS `write_batch` into an existing run-folder DSS copy (opt-in, never creates a
  file, writes the plan Short Identifier F part only, never prunes, refuses a locked file and
  unmeasured DSS versions). A series already in the file is written with `mode="replace"`
  (feature `write_ts_replace_mode`, engine 0.3.0) and refused without it, because a merge keeps the tail of a
  longer earlier run. Replace mode does not touch other blocks of the series, so those are
  refused too unless `keep_other_blocks=True`. Keep both checks. It contains no DSS encoder or format code. This
  release derives 1D cross-section `STAGE`/`FLOW` only; `compare_native()` lists every other
  native record as `not_derived`. Add a family only after `compare_native()` shows bit-equal
  records against a retained native run.
- Private support: `_hec_monolith.py`, `_backend.py`, `_errors.py`, `_native_grid.py`
- Backends (`_backend.py`): `RasDss.backend` = `"auto"` (default) | `"java"` |
  `"native"` | `"shadow"`; the environment variable `RAS_COMMANDER_DSS_BACKEND`
  overrides it when set. `RasDss.get_backend()` returns the effective backend.
  - `auto` resolves to `native` when `_backend.native_default_ready()` (engine
    imports, writer API, `DEFAULT_REQUIRED_FEATURES`), otherwise `java`, and logs
    the choice once at INFO. Never fall back to Java per operation: an engine gap
    is a typed error or a documented refusal, not a silent backend switch.
    `_backend.explicit_backend()` is `None` under `auto`.
  - Tests and workers that exercise the Java route must pin
    `RasDss.backend = "java"` (unsetting the environment variable now selects
    `auto`, i.e. native).
  - `native` reads through the `ras_commander_fast_dss` package (a core dependency
    where wheels exist). It never calls `_configure_jvm()` or `_ensure_monolith()`.
  - `shadow` returns the native result, also runs the Java path, and logs
    every difference without raising.
  - `get_catalog`, `read_timeseries`, `read_multiple_timeseries`,
    `read_paired_data`, `get_file_version` and the methods built on them
    (`get_info`, `extract_boundary_timeseries`, the `check_*` /
    `is_pathname_available` validators) switch.
  - `read_grid` is gated: under `native` it raises `DssCapabilityError`
    unless `_backend.native_grid_qualified()` (the wheel lists
    `"grid_srs_monolith_parity"` in `ras_commander_fast_dss.FEATURES`) or the caller
    passes `allow_unqualified_native=True`. Shadow always returns Java's grid
    (and Java's error) and only compares the native grid. Never fall back to
    Java from `native`. Current ras-commander-fast-dss development builds advertise
    the feature, so the gate is open with them.
  - Writes switch too: `write_timeseries` (and `write_timeseries_from_dataframe`
    through it), `write_paired_data`, `write_grid_timeseries`,
    `copy_grid_with_zero_tail` and `write_precip_grid_arrays`. `native` writes through ras-commander-fast-dss and
    requires `_backend.native_writes_available()` (the wheel exposes
    `NATIVE_WRITE_API`); otherwise `require_native_writes()` raises
    `DssCapabilityError`. Never fall back to Java. Native writes must store
    what Java stores (version rules, NaN as NaN in DSS7 and -901 in DSS6,
    doubles, DSS7 grids ZLIB, Monolith's specified-grid defaults, INST grid
    time in D); every intended difference (W1-W10) is listed in
    `docs/user-guide/dss-native-backend.md#writes`. A failed native write that
    created the file removes it.
  - `shadow` writes return Java's result: the write runs on Java, then is
    repeated natively on a temporary copy (`_shadow_write_snapshot`; targets
    above `shadow_copy_limit_bytes()` are skipped: `RasDss.shadow_copy_limit_mb`,
    default 256, overridden by `RAS_COMMANDER_DSS_SHADOW_COPY_LIMIT_MB`) and both files are read
    back natively and compared (`compare_written_timeseries`,
    `compare_written_grids`, `compare_written_paired_data`, `classify_write`;
    labels W1-W3, W10; a
    `DssCapabilityError` or `DssLockedError` from the native repeat is
    `skipped`). Public writers
    called inside `_backend.forced_java_writes()` use Java under shadow (the
    shadow `copy_grid_with_zero_tail` writes through the public grid writer).
  - `copy_grid_with_zero_tail` takes its file operations from
    `_copy_grid_ops(native)`; the Java ops are looked up at call time so test
    doubles of `get_catalog`, `_read_grid_java`, `write_grid_timeseries` etc.
    still apply.
  - The Java backend must never import `ras_commander_fast_dss`. `_errors` resolves
    classes from `sys.modules` only, and every native import is guarded with
    `except Exception`, so a broken wheel cannot break Java.
  - Each switched method dispatches to `_<method>_java`, `_<method>_native` or
    `_<method>_shadow`. Internal Java-only code (the Java grid and
    time-series writers) must call the `_java` variant directly
    (`_read_grid_java`, `_get_file_version_java`), and tests that stub those
    paths must patch the `_java` names and pin `RasDss.backend = "java"`
    (unset `RAS_COMMANDER_DSS_BACKEND`). Native write code calls the
    `_native` variants.
  - `RasDss.get_capabilities()` reports `_backend.CAPABILITIES`; keep that
    table in step with the dispatch code.
- Direct arrays: `RasDss.write_precip_grid_arrays()` and private
  `_native_grid.py` (`_prepare` validation shared by the pydsstools writer,
  used under `java`/`shadow`, and the ras-commander-fast-dss writer, used under
  `native`). Both write DSS7 PER-CUM specified-time grids with explicit units,
  projected square-cell geometry, and interval boundaries, without Java/Vortex.
- Loading is intentionally staged:
  1. parent package lazy-import
  2. lightweight subpackage import
  3. JVM and pyjnius initialization (java/shadow) or `ras_commander_fast_dss` import
     (native/shadow) on first real DSS call

## Critical Rules

- Configure the JVM before importing Java classes with `jnius`.
- Resolve DSS paths to absolute paths before opening files.
- Close DSS handles in `finally` blocks (native: `with ras_commander_fast_dss.open(...)`).
  On the Java path, `HecDss.done()` and `GriddedData.done()` do not close the
  native file; follow each with
  `RasDss._release_dss_file(<exact path string used to open>)`. Never call
  `HecDSSFileAccess.closeAllFiles()`, which closes every DSS file in the JVM.
- Remember that the JVM can only be started once per process.
- `_configure_jvm` calls `_route_hec_messages`, which connects the library's message
  unit to a private file before any file opens (so it starts the JVM once the classpath
  is set). Do not silence the library instead: HEC Monolith caches a stdout handle at its
  first message, and after a redirect of fd 1 Windows can reuse that handle for a DSS file,
  while level 0 hides refused writes (`tests/test_rasdss_hec_messages.py`). Tests with a
  fake `jnius_config` must stub `_route_hec_messages`.
- A new Java writer must not report success because `put` returned: call
  `_require_writable_dss_file` first, `_drain_hec_messages` before opening,
  `_raise_hec_write_failures` after the write and on what `_release_dss_file` returns,
  and `_require_java_record_stored` where HEC gives no status.
- Java readers check the container class before any cast, so `read_timeseries` on a
  paired-data record raises `TypeError`. Keep that check.
- Paired-data arguments go through `_paired_data_spec` on every backend, so invalid
  arguments raise the same classes before any JVM start or file change. Backend
  refusals beyond it are W1.
- Keep Part D blank when writing standard DSS pathnames unless the method explicitly requires otherwise.
- Typed errors live in `_errors.py` and are exported lazily from
  `ras_commander.dss`. The four base classes are the `ras_commander_fast_dss` classes
  when installed (local stand-ins otherwise). Do not wrap native exceptions in
  unrelated types. The only additions are subclasses that keep a historical
  builtin (D32): `DssRecordTypeError` (`TypeError`), `DssInvalidFileError`
  (`ValueError`), `DssReadError` (`DssFormatError`; existing record failed to read),
  `DssCapabilityError` (`NotImplementedError`). New APIs must
  raise the same class on the Java and native paths.
- Shadow comparisons must never raise. Do not run Java in shadow mode where
  the native result shows it is unsafe:
  - non-time-series records in `read_timeseries` (Java crashes the JVM);
  - a record of another kind in `read_paired_data`;
  - missing files (Java creates them).
- Shadow classifications (`_backend.classify_*`) name every known difference
  (D*, J*, PD1-PD4, G-CRS, G1-G4; G-CRS only while the grid CRS is unqualified). Anything else is `unexpected`; do not widen
  an allowance without corpus evidence.
- The maintainer made `native` the default (`auto`) after the shadow release
  (decision D4, 2026-11-14). Keep `java` selectable explicitly, and keep `shadow`
  unchanged. Never make the choice silent: the `java` fallback of `auto` is a WARNING that
  names the missing-value difference (`_backend.FALLBACK_NOTE`), and the first missing
  values `auto` returns as NaN are noted once at INFO (`_backend.note_missing_values`).
- Java DSS6 grid writes: keep the two data-loss guards. Uncompressed grids are refused, by
  name or by HEC's numeric code (0, 1), and an existing DSS6 target selects the swapped
  scale/base defaults even when `dss_version` is not given.
- Time-series writes: `RasDss._check_write_times` (`_times.py`) runs once in the public
  `write_timeseries`, before any backend, and refuses times HEC-DSS would store elsewhere
  (fixed-interval steps; calendar placement by an engine DSS7 dry run; the DSS6 leap-year
  yearly rule; single values included). Never bypass it in a public writer, never shift
  caller times to satisfy a writer, and keep its cases in `tests/test_rasdss_write_times.py`
  tied to the HEC Monolith oracle.

## Dependency Rules

- `pyjnius` and Java are optional runtime prerequisites and should fail with clear installation guidance when missing.
- `setup.py` also requests the engine as a core dependency, because `auto` (the default)
  uses it. Where it is not installed, `auto` selects `java`.
- `ras_commander_fast_dss` (distribution `ras-commander-fast-dss`, on PyPI from
  0.1.0) is requested by `setup.py` as `ras-commander-fast-dss>=0.3.0,<0.4` in the
  `dss`, `dss-native` and `all` extras, with a marker limited to the published
  CPython abi3 wheel platforms (Windows AMD64, Linux x86_64/aarch64 and, from 0.3.0,
  macOS arm64/x86_64); never make
  it a core dependency while `java` is the default. `RasDss.repair` wraps the
  engine's `repair` (gated on the `repair_copy_out` feature, on every backend).
  The `dss-native` extra also keeps pydsstools for
  `write_precip_grid_arrays` on the `java` backend. `native` without it raises `ImportError`. `shadow` without it
  falls back to Java and logs one warning.
- Keep the monolith download flow lazy and on-demand.

## Engine-Only Wrappers

- `RasDss.read_profile`, `write_profile`, `read_location`, `read_associated_location`,
  `write_location` and every `RasDssGrid` method (the engine's `gridded` namespace:
  import, calculator, sanitizer, clipper, normalizer, time tools, zonal statistics)
  run on ras-commander-fast-dss on every backend, like `repair`. They have no Java
  path, no shadow comparison and no dispatch triple.
- Keep them thin: resolve paths, check the gate (`_backend.require_native_feature`,
  `require_gridded`; a capability check, never a version pin), pass the remaining
  arguments through `**kwargs` and return the engine's result unchanged. Do not
  re-validate, rename or default engine options here.
- `sync=`: public writers take `sync: Optional[Any] = None`. `None` sends nothing, so
  the engine's default applies. **Never write the engine's default into code or
  state it as RasDss behavior**: it changes between engine releases (0.1.2 changes
  it). A stated value is passed unchanged, without type checks. Backend-switched
  writers set it with `_backend.write_sync(sync, backend)` and each `dc.write_*`
  call adds `**_backend.native_sync_kwargs()`; a nested public writer called with
  `None` keeps the outer value. Under `native` a stated value needs the
  `write_sync_policy` feature (`DssCapabilityError` before any file change); `java`
  does not use it; `shadow` applies it to the native repeat. `RasDssGrid` and
  `RasDss.repair` check the engine function's own signature (`engine_sync_kwargs`).
- Held handle (0.1.2): a `ras_commander_fast_dss.DssFile` that has written keeps
  its handle until closed, and on Windows `os.replace` onto it fails. Native
  sessions in RasDss are read-only and are closed before any publish. Every
  replace of a published file goes through `_backend.replace_published`, which
  names the coordination rule on `PermissionError`; never call `os.replace` on a
  DSS destination directly, and never publish while a `dc.open(...)` block on the
  destination is still open.
- DSS6 irregular patterns: no RasDss writer passes the engine's
  `allow_unconfirmed_dss6_irregular_pattern` opt-in; the engine's refusal reaches
  the caller. Add the opt-in only with a wrapper that must write such records and
  HEC-reader evidence for them.
- Tests: `tests/test_rasdss_wrappers.py` (synthetic files and the public grid
  fixture; no JVM) and `tests/test_rasdss_fast_dss_012.py` (0.1.2 behaviour).

## Common API Surface (quick reference)

```python
from ras_commander import RasDss

RasDss.backend = "native"            # or env RAS_COMMANDER_DSS_BACKEND=native
RasDss.get_backend()                 # effective backend

cat = RasDss.get_catalog("file.dss")                   # DataFrame['pathname']
df = RasDss.read_timeseries("file.dss", "/A/B/FLOW//1HOUR/F/")
win = RasDss.read_timeseries("file.dss", path, "01JAN2020 0000", "02JAN2020 2400")  # dates honored by native/shadow
many = RasDss.read_multiple_timeseries("file.dss", paths)  # one open file under native
info = RasDss.get_info("file.dss")
pdf = RasDss.read_paired_data("file.dss", "/A/B/STAGE-FLOW///F/")  # every curve, attrs metadata
RasDss.get_file_version("file.dss")   # 6 or 7, selected backend
g = RasDss.read_grid("file.dss", grid_path)   # Java; native gated (allow_unqualified_native=True)
RasDss.get_capabilities()             # support matrix
RasDss.check_pathname("file.dss", path); RasDss.is_pathname_available("file.dss", path)  # HEC-compatible D part; strict_d_part=True for exact
RasDss.find_matching_pathnames(path, catalog["pathname"])  # records a reference selects; blank D = any block
RasDss.write_timeseries(...)          # selected backend (native: ras-commander-fast-dss writers)
RasDss.write_paired_data("out.dss", "/A/B/STAGE-FLOW///F/", pdf)    # frame from read_paired_data, or x, y arrays
RasDss.get_capabilities().attrs["native_writes_available"]
RasDss.write_timeseries(..., sync=False)   # passed to the engine unchanged; None = engine default
profile = RasDss.read_profile("file.dss", "/A/B/TEMP//1Day/F/")     # engine Profile, any backend
RasDss.write_location("file.dss", path, x=1.0, y=2.0)               # engine, any backend

from ras_commander import RasDssGrid
RasDssGrid.import_gridded(files, "out.dss", product="mrms_qpe")     # engine ImportResult
RasDssGrid.grid_to_point("out.dss", "zones.geojson", "NAME", "points.dss")
```

Under native/shadow:

- Missing values are NaN (Java returns `-3.4028235e38`).
- Not-found raises `ras_commander_fast_dss.DssPathnameNotFoundError`.
- Paired data and grids in `read_timeseries` raise `DssUnsupportedRecordError`.
- A missing file raises `FileNotFoundError` and nothing is created.
- `shutdown_jvm()` is a deprecated no-op.

The full migration note, with the canonical consumer (HMS conformance) API, is
`docs/user-guide/dss-native-backend.md`.

## Testing

- Validate against real DSS files and pathnames whenever possible.
- Be careful with notebook or REPL sessions that already started a JVM.
- Backend tests: `tests/test_rasdss_backend.py` (selection, fallback, native
  errors, shadow) and `tests/test_rasdss_native_parity.py` (native vs Java on
  RasExamples projects; Java runs in `tests/_rasdss_parity_java_worker.py`).
  Both skip cleanly without `ras_commander_fast_dss`; the parity tests also skip
  without Java.
- Paired data, grids, file version and typed errors:
  `tests/test_rasdss_paired_grid_version.py` (synthetic public fixtures in
  `tests/fixtures/dss_native_public/`, Java in
  `tests/_rasdss_pd_grid_java_worker.py`, which also authors Java-written PD
  fixtures at test time). Java bridge workers drop
  `RAS_COMMANDER_DSS_BACKEND`, because they test the Java path.
- Native writes: `tests/test_rasdss_native_writes.py` (RasExamples
  `BaldEagleCrkMulti2D` series, grids and zero-tail copies written natively
  and through Java in `tests/_rasdss_native_writes_java_worker.py`, read back
  on both backends; shadow write records; native refusals and the gate).
- Paired-data writes: `tests/test_rasdss_paired_data_write.py` (same worker; curves
  derived from RasExamples series and the public fixtures, on DSS6 and DSS7).
- Run the existing DSS tests under each backend with
  `RAS_COMMANDER_DSS_BACKEND=native` (or `shadow`).
