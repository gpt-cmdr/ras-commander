# Precipitation Contract

This file is the canonical local instruction file for `ras_commander/precip/`.

## Scope

- Parent guidance from `ras_commander/AGENTS.md` and the repo root still applies.
- This directory handles precipitation retrieval, design-storm generation, spatial Atlas 14 analysis, forecast ingestion, and grid-to-DSS tooling.

## Method Selection

- Use `Atlas14Storm`, `FrequencyStorm`, or `ScsTypeStorm` when the task requires HMS-equivalent design-storm behavior.
- Use `StormGenerator` when the task needs flexible peak placement and does not need HMS equivalence.
- Use `FrequencyStormDdf` for the duration-dependent Hydro-35 configuration qualified
  for 24h/5min, eight or ten knots, 50%/67% placement, and optional bounded
  TP-40 reduction. The sub-30-minute factor follows the explicit HMS compatibility
  convention; statistical-series conversion remains the caller's responsibility. `FrequencyStorm`
  is fixed-pattern scaling; do not treat it as a general DDF frequency-storm solver.
- Use `PrecipAorc` for historical precipitation and calibration workflows.
- Use `Atlas14Grid`, `Atlas14Variance`, and `AbmHyetographGrid` for spatial Atlas 14 analysis and rain-on-grid workflows.
- Use `Atlas14HyetographGrid` for a single-duration spatial depth raster multiplied by one explicitly selected NOAA temporal distribution. It does not construct per-cell depth-duration storms. Preserve the distinction from `AbmHyetographGrid`; do not silently switch methods or infer a temporal region.
- Use `AbmHyetographGrid.to_ras_netcdf()` to convert interval-ending ABM rate grids to projected HEC-RAS GDAL NetCDF forcing; keep storm-end and forcing-end metadata distinct when extending zero-rate frames through the plan end.
- Use `PrecipHrrr` for HRRR forecast download and `VortexCli` when the workflow needs gridded met conversion to DSS.
- `PrecipMrms.to_dss` takes a `backend` of `java` (default, HEC-Vortex), `native` (optional `ras-commander-fast-dss` importer, imported lazily in `_native_vortex.py`) or `shadow` (Java's output returned, native run on a temporary copy of the prior output and compared). The native route writes one-hour QPE only, and never states `data_type`: a precipitation grid without a period has read as no rain in HEC-HMS. For MRMS QPE, the `java` and `shadow` routes refuse those durations too, unless the caller passes `allow_instantaneous_precip=True`, which never allows a name that would get a one-hour period to hold another accumulation. `VortexCli.import_gridded` called directly is not guarded. Do not switch the default.
- Use `RasPrecipGrid` for explicit projected GeoTIFF/GRIB normalization and
  `RasUnsteady.set_gridded_precipitation_geotiff()` / `_grib()` for durable
  NetCDF plus native-HDF authoring. Timestamps are interval-ending for amounts
  and rates; explicit units are depth units, with `value_type` supplying time semantics.
- Use `PrecipCapabilities` or `RasUnsteady.get_gridded_precipitation_capabilities()`
  for exact-release and route evidence. NetCDF `native_hdf` qualification describes
  library-authored HDF; `native` describes vendor GDAL ingestion. Never conflate them.

- Use `PrecipQc.scan()` before converting observed radar/gridded depth cubes to hyetographs or
  NetCDF. It returns a frozen `PrecipQcReport` that flags (never alters) missing/negative/sentinel
  cells, empty frames, duplicate/out-of-order stamps, gaps, rate spikes against a caller-supplied
  `max_rate_per_hour`, and cumulative non-monotonicity. `PrecipQc.check_accumulation_alignment()`
  flags interval-ending (`PER-CUM`) frames stamped at or before the simulation start;
  `PrecipQc.gauge_bias()` summarizes radar-versus-gauge totals. numpy/pandas only.
- `PrecipMrms.to_hyetograph()`, `PrecipMrms.to_ras_netcdf()` and
  `RasPrecipHdf.convert_to_cumulative()` take `nan_policy`. The default raises on an entirely
  missing frame (it is never reported as dry); `"zero"`, `"propagate"` and `"raise"` are explicit.
  Negative values, including MRMS `-3`/`-9999`, are masked as missing. `to_hyetograph()` also
  rejects duplicate, out-of-order and irregular timestamps.

## Critical Rules

- Keep units explicit. Depth, duration, timestep, and interval handling must stay unambiguous.
- Inline precipitation uses interval-end depths and one zero-depth start ordinate.
  Align observed timestamps to the existing boundary start, cover the simulation
  window explicitly, and compare native cumulative forcing at matching times with
  `HdfResultsMesh.compare_precipitation_depths()`.
- HEC-RAS 7.0, 7.0.1 and 7.0.2 misapply correct inline rainfall at some subhourly
  interval ends (issue #398). Never adjust depths or times to hide it. The rule and
  version list are in `ras_commander/_precip_timing.py`; extend them only with native
  evidence in `tests/data/precip_subhourly_timing.json`.
- Observed or analysis gridded precipitation must use `historic=True` (or an
  explicit `ratio=1.0`). Generic boundary setters reject a retained non-unit
  text or HDF ratio until the caller explicitly chooses unit observed rainfall
  or a deliberate design-storm ARF.
- Preserve exact-depth conservation behavior for storm-generation methods that promise it.
- Do not describe `StormGenerator` as HMS-equivalent.
- Respect NOAA data-source assumptions, bounds, and duration limitations when exposing Atlas 14 methods.
- Keep forecast and gridded-met workflows honest about external prerequisites such as `cfgrib`, HEC-Vortex, or NOAA service availability.

## Validation

- Prefer real NOAA, Atlas 14, AORC, or HRRR data in examples and tests.
- Keep spatial variance decisions reviewable with explicit statistics or plots.

## Reference Notebooks

- `examples/720_precipitation_methods_comprehensive.ipynb`
- `examples/721_precipitation_hyetograph_comparison.ipynb`
- `examples/722_gridded_precipitation_atlas14.ipynb`
- `examples/725_atlas14_spatial_variance.ipynb`
- `examples/726_abm_hyetograph_grid.ipynb`
- `examples/727_atlas14_gridded_rain_on_grid_hecras.ipynb`
- `examples/900_aorc_precipitation.ipynb`
- `examples/915_realtime_forecast_workflow.ipynb`
- `examples/916_hrrr_precipitation_forecast.ipynb`
- `examples/919_operational_forecast_cycling.ipynb`
