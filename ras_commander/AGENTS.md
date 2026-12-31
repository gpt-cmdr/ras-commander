# ras_commander Library Contract

This file is the canonical local instruction file for the `ras_commander/` package.

## Scope

- Parent guidance from the repository root `AGENTS.md` still applies.
- This file adds library-local rules for code under `ras_commander/`.
- Read a deeper `AGENTS.md` in a subpackage when the task is centered in `hdf/`, `geom/`, `remote/`, `usgs/`, `check/`, `dss/`, `fixit/`, `precip/`, `gui/`, or `ras8/`.

## Core Module Groups

- Project management: `RasPrj`, `init_ras_project()`
- Project copies use `RasCopy.copy()` for verified publication in a new folder. Pass `reviewed=report.fingerprint` for the inventory the person saw. On `CopyChanged`, show its new report and ask again. Show `CopyBlocked.report` and reserve `make_anyway=True` for an explicit human decision. Ask before consuming disk space on an agent's behalf. Keep source files immutable and use `RasProject._publish_directory_noreplace()`. Re-prepare all plans in HEC-RAS.
- Copy planning: `RasCopy.plan()` inventories selected plans without running HEC-RAS. Check `CopyPlan.plans` for blockers and `limitations` for inspection scope. See `examples/105_plan_a_project_copy.ipynb`.
- Network conflation: `RasNetworkConflation`, `NetworkConflationResult`, and `NetworkAdapter` are the generic network-to-RAS API; keep NWM/NextGen behavior in their adapters rather than the core workflow.
- Plan execution: `RasCmdr`
- Experimental Rust unsteady engine: `RasCmdr.compute_plan(engine="rust")` runs native preprocessing and then the opt-in fast-unsteady CLI through `RasFastUnsteady`. `RasFastUnsteady.check_bundle(plan_hdf, executable=None, execution_sidecar=None, timeout=60)` returns the CLI capabilities report for an existing preprocessed `.tmp.hdf` bundle (keep its `.b##` and `.x##` beside it) without running either solver; a refusal is returned with `verdict="refused"`, and invalid bundles or CLI errors raise. `RasValidate.compare_engines()` runs both engines on independent copies and reports parity. See `docs/user-guide/plan-execution.md`. Keep the CLI defaults (`--solver mkl`, one thread): in the 0.1.1-exp benchmark (`docs/native-unsteady-engine.md#unsteady-thread-scaling`) every `--threads` value above 1 slowed the qualified SWE-ELM plans, and `--solver faer` is faster but L2 rather than L1.
- Precompiled Windows unsteady runs: `RasCmdr.compute_plan_precompiled(plan_number, dest_folder, ...)` runs the HEC-RAS 7.0.2 `RasUnsteady.exe` on an existing `.p##.tmp.hdf`, `.b##` and `.x##` bundle in an isolated copy. Create the bundle with `RasPreprocess.preprocess_plan(require_pre_solve=True)` and prepare it again after any plan, geometry or flow edit; outdated or mismatched bundles are refused. Like `compute_plan()`, it returns `failure_stage="tcu_preflight"` when the HEC-RAS Terms and Conditions are not accepted for the current Windows user. Input checks raise `OSError` or `ValueError` before copying; later failures return an unsuccessful `ComputeResult` with `failure_stage` and the retained `work_dir`. The result has no detailed 1D post-processed profiles, reports `result_scope="unsteady_solver"`, and leaves `completion_verified` as `None`. `RasCmdr._postprocess_precompiled()` is a private qualification helper; it needs a `.r##` file from a complete run. Build native solver command lines with `RasCmdr._native_solver_arguments()` and select the convention by release; do not hard-code them.
- Plan and model files: `RasPlan`, `RasMap`, `RasControl` (legacy COM execution, including exact Controller identity, blocking batch compute, and owned-process cleanup), `RasUnsteady` (includes BC CRUD: `delete_boundary()`; IC method selection: `get_initial_flow_method()`, `set_initial_flow_method()`, `get_prior_ws_filename()`, `set_prior_ws_filename()`; IC table: `get_initial_conditions()`, `set_initial_conditions()`, `validate_initial_flow_stations()`; Storage Area IC: `get_initial_storage_elevations()`, `set_initial_storage_elevation()`, `get_min_storage_elevations()`; IC from Output: `set_ic_from_output_profile()`; Non-Newtonian: `get_non_newtonian_method()`, `set_non_newtonian_method()`, `get_non_newtonian_concentration()`, `set_non_newtonian_concentration()`, `get_non_newtonian_shear()`, `set_non_newtonian_shear()`, `get_non_newtonian_herschel_bulkley()`, `set_non_newtonian_herschel_bulkley()`, `get_non_newtonian_clastic()`, `set_non_newtonian_clastic()`; Gate Openings: `get_gate_openings()`, `set_gate_openings()`; Groundwater Interflow: `get_groundwater_interflow()`, `set_groundwater_interflow()`; Navigation Dam: `get_navigation_dam()`, `set_navigation_dam()`; Rule Operations: `get_rules_bc()`, `set_rules_bc()`; Sediment Output: `get_sediment_output_variables()`, `set_sediment_output_variables()` — request optional per-cell 2D sediment outputs such as active-layer gradation, read back via `HdfResultsSediment`)
- Flow Roughness Factors: `RasPlan` handles 1D reach curves in `.p##`, `GeomLandCover` handles 2D calibration-region curves in `.g##`. Both offer `get_flow_roughness_factors()`, `set_flow_roughness_factors()`, `remove_flow_roughness_factors()` and `screen_flow_roughness_table()`; parsing, formatting and screening live in `_flow_roughness.py`. Setters validate and screen the values as rounded to 8-character fields, ignore description blocks, and leave unrelated bytes unchanged. Screening is a steady-flow diagnostic, not a solver-stability guarantee.
- Experimental HEC-RAS 8 beta (HEC-RAS 2025): `ras8/` with `Ras8Install`, `Ras8Cli` (the only code that launches its executables), `Ras8Prj` / `init_ras8_project()`, `Ras8Cmdr`, `Ras8Results` and `Ras8Examples`. Not exported from the top level; supports one beta build. See `ras_commander/ras8/AGENTS.md` and `docs/user-guide/hec-ras-8-beta.md`.
- Project projection: `RasMap.set_project_projection(projection, ras_object=None, rasmap_path=None, projection_filename=None, subfolder="Projection")` writes an ESRI `.prj` inside the project and points the `.rasmap` at it. It declares the CRS of the existing coordinates and does not transform geometry; `GeomProjection.reproject_model_geometry()` does. Pass a verified CRS, never a default, because `project_crs` is `None` when the evidence is missing or conflicts.
- Validation framework: `RasValidation`
- Uncertainty / ensembles: `RasPermutation` (parameter sweeps; `execute_and_summarize(workers=)` for distributed execution) and `RasMonteCarlo` (Monte Carlo uncertainty: `generate_samples()` LHS/truncnorm with a single threaded `default_rng`; `run_ensemble(workers=)` distributes plans across a remote fleet when workers are provided, falls back to local `compute_parallel()` otherwise; `engine="rust"` with `engine_options` solves batch folders in parallel, and the plans of one folder in sequence, with `compute_plan(engine="rust")`; returns a `status_histogram` and excludes `completed_with_errors` unless `include_error_runs=True`; statistics entry points guard on `min_valid_fraction` (default 0.95); `convergence()` running-statistic stabilization check; `prediction_intervals()`/`confidence_intervals(interval_type=...)`; `make_*_apply_fn` for Manning's n / breach / flow-multiplier perturbation. Flow multiplier is a uniform peak+volume ordinate scaler, not an AEP sample. Morris/Sobol sensitivity is out of scope in this version.)
- Ensemble/time field analytics (NumPy only, no new dependencies): `RasEnsembleFields.collect_matrix()` stacks a `RasMonteCarlo.run_ensemble` result into an `(n_samples, n_cells)` snapshot matrix with `HdfMesh.get_mesh_cell_areas()` aligned by `(mesh_name, cell_id)` (same sample accounting and `min_valid_fraction` guard as the statistics entry points; physical cells only); `collect_time_matrix()` does the same for one plan HDF's cell time series. `RasPca.fit(X, cell_areas=...)` is an exact area-weighted EOF decomposition (`numpy.linalg.svd` of `X_c W^{1/2}`): `components` are unscaled area-orthonormal spatial modes (`E W E^T = I`), `scores` are orthogonal PC scores, with `reconstruct()`/`project()`; `cell_areas=None` is the unweighted fit, non-positive areas are rejected, NaN cells raise unless `nan_policy="drop"` (dropped cells come back NaN, never filled), constant/dry cells are reported in `constant_cell_mask`. Area weighting makes results invariant to splitting a cell into equal-valued subcells; unweighted PCA is not. Context: Fraehr et al. (2024), doi:10.1016/j.watres.2024.121202.
- RASMapper geometry completion (pythonnet, in-process, Windows): `RasGeometryCompute` drives RasMapperLib's `RASGeometry` directly — `generate_edge_lines()`, `generate_interpolation_surface()`, `generate_flow_paths()` (each mutates the geometry HDF in place and self-saves), `compute_geometry()` (the whole pipeline; does NOT include flow paths), `validate_geometry()` / `is_valid_geometry()` (per-feature diagnostics from `ValidateGeometry`, returned as a GeoDataFrame with severity / River / Reach / RS / message), and `audit_reach_lengths()` (copies the whole project, recomputes XS reach/flow lengths from the flow paths, and returns a per-XS before/after diff — flow paths compute the LOB/channel/ROB reach lengths a 1D unsteady model requires, and they go stale when cut lines move). `generate_flow_paths()` defaults to skip-if-exists and backs up to a dated `.geojson.bak` before any `overwrite=True`; `audit_reach_lengths()` never modifies the original and leaves existing (possibly hand-edited) flow paths untouched by default. Prefer this over GUI automation and the CLI on Windows.
- RasProcess.exe CLI wrapper: `RasProcess` (stored maps; geometry association; `compute_geometry()` runs HEC-RAS's headless `CompleteGeometry` pipeline via `RasProcess.exe`). `compute_geometry()` is the same pipeline as `RasGeometryCompute.compute_geometry()` but as a subprocess; it is the supported path for **Linux/Wine**. On Windows prefer `RasGeometryCompute`. (`RasProcess.complete_geometry()` is a deprecated alias for `compute_geometry()`.)
- Engine qualification and approvals: `RasEngineQualification` (per-project approvals for experimental engines; fast-mesh mesh validation; see root `AGENTS.md`, "Experimental Engines")
- HDF access: `Hdf*` classes and `ras_commander/hdf/` (native engine backend, its environment variables `RAS_COMMANDER_FAST_HDF`, `RAS_COMMANDER_HDF_SESSION_CACHE`, `RAS_COMMANDER_FAST_TEXT` and the session rules: see `ras_commander/hdf/AGENTS.md`, "Native Backend")
- USGS IC generation: `usgs/initial_conditions.py` (`generate_ic_from_usgs()`: auto-discover gauges, match to XS, generate IC table from USGS snapshot)
- Domain subpackages: `geom/`, `remote/`, `usgs/`, `check/`, `dss/`, `fixit/`, `precip/`, `gui/`, `terrain/`, `subdomain/`, `ras8/` (experimental Ras8)
- Gridded precipitation: `RasPrecipGrid` normalizes projected raster inputs;
  `PrecipCapabilities` and `RasUnsteady.get_gridded_precipitation_capabilities()`
  expose version/route evidence. Use `set_gridded_precipitation_geotiff()` or
  `set_gridded_precipitation_grib()` for durable NetCDF plus native-HDF imports;
  use `RasPreprocess` and final plan HDF results to verify solver forcing.
- Terrain derivatives: `RasTerrain.export_rasmapper_terrain()` is the production
  path for a bounded, single-GeoTIFF export of an exact registered RAS Mapper
  terrain. It preserves native source order, stitches, masks, and optional
  vector modifications, returns a `TerrainExportResult`, and is qualified on
  Windows and Wine for HEC-RAS 6.4.1, 6.5, 6.6, and 7.0.1. Keep
  `RasTerrainMod.compute_modified_terrain_raster()` is a deprecated row-sampled
  compatibility path scheduled for removal in 1.1; do not use it for new work
  or as the production consolidation fallback.
- Terrain delineation: `terrain.RasTauDem.delineate()` runs the external TauDEM
  D8 tools and returns stream links and catchments (`taudem_streams`,
  `taudem_catchments`). `engine="auto"` (the default) runs them on taudem-fast
  (gpt-cmdr/TauDEM-fast, Rust, no MPI) when it is found, and on C++ TauDEM 5
  otherwise; `engine="taudem-fast"` and `engine="taudem"` select one. taudem-fast
  ports pitremove, d8flowdir, aread8, threshold, streamnet, dinfflowdir and
  areadinf (without `-o`); every other TauDEM tool is C++ only. Keep the engine
  recorded in results and logs. TauDEM and taudem-fast are GPL-3 and only ever
  run as separate processes: never import, link or vendor them. The `taudem-fast`
  PyPI package is a dependency on Windows x64 and Linux x86_64 only so pip
  installs its executable; `RasTauDem` finds it from the package's install record
  (`importlib.metadata`) and never imports it. Never install C++ TauDEM. Keep
  `RasTauDem` lazily exported so `import ras_commander.terrain` does not load
  geopandas. For `RAYON_NUM_THREADS` on 8+ core hosts, `6` is typically the
  best single-job balance of speed and efficiency (`4` as a practical heuristic
  for concurrent batches or `< 5 M`-cell DEMs; typical, not universal; see
  `docs/api/terrain.md`).

## Coding Rules

- `RasPlan` additional-HDF-output writers accept catalogue UI labels and the
  baseline 2D result names `Water Surface` and `Face Velocity`. Enabling either
  baseline name succeeds as a no-op, logs at INFO that it is always written for
  computed 2D results, and preserves existing plan text. These names remain
  outside the additional-output catalogue. For additional-output labels,
  known short aliases normalize with warnings and unknown labels raise before
  writing. Batch/profile enabling prevalidates the entire request. Existing
  matching short records are rewritten to the full label; removal matches both
  forms and still permits unknown literal tokens for cleanup. The 14
  spiral/curvature labels in `HDF_OUTPUT_VARIABLE_MIN_VERSIONS` require a plan
  Program Version of 7.0+ (unknown versions warn) and active secondary flow.
  The enabling writers (`add_/set_/enable_hdf_output_variable(s)`,
  `apply_hdf_output_profile`, `use_optimal_hdf_settings`) accept an opt-in,
  keyword-only `target_ras_version` (`"7.0"`, `"7.0.1"`, `"70"`, or a
  `Ras.exe` path whose parent folder is a version such as `7.0` or
  `6.7 Beta 5`; other folder names such as `x86` do not parse) that replaces
  the declared version as the gate, because shipped plans
  declare 5.x/6.x even when 7.0+ runs them. `RasCmdr.compute_plan` passes the
  executing engine version automatically, but only when it is newer than the
  declared version, so it never rejects what the declared gate accepted.
  `HDF_OUTPUT_VARIABLE_DATASETS` is a partial, observed one-to-many map of Base
  Output mesh dataset basenames, not a promise of presence or compatible time
  axes. The node-velocity label is retained with a warning: the 6.6/7.0.1 pilot
  produced no dataset and its working token remains unresolved. Do not infer
  mappings for unobserved conditional/spiral outputs from their UI labels.

- Prefer the existing static-class pattern. Most `Ras*` and `Hdf*` classes should be called directly, not instantiated.
- Use DataFrame-backed project metadata first. Prefer `ras.plan_df`, `ras.geom_df`, `ras.flow_df`, `ras.unsteady_df`, `ras.boundaries_df`, and related helpers over ad hoc filesystem scanning.
- `rasmap_df` is always one row; use `rasmap_status` (or the shared schema
  health helper), never row count, `.empty`, or non-`None`, to decide whether
  parsed values are usable.
- Use `pathlib.Path` consistently for file paths.
- Keep imports ordered `stdlib -> third-party -> local`.
- Public functions should use the repo logging pattern with `get_logger()` and `@log_call`.
- Accept `str` or `Path` when local patterns already do so; avoid introducing narrower path contracts than the surrounding code.

## Multi-Project Work

- Use `RasPrj` instances and the `ras_object=` parameter when a workflow touches more than one project.
- Avoid relying on the global `ras` object in code paths that are supposed to support multiple concurrent projects.

## Initialization Guidance

- Pass the intended `.prj` path to `init_ras_project()` when a folder holds
  multiple project files. Folder initialization warns and reports how it
  selected a project.
- Keep the friendly citation and sharing reminder in the user-facing
  `init_ras_project()` intro banner, at INFO level and inside the existing
  `hide_intro` control.
- Internal worker, staging, validation, and batch calls to
  `init_ras_project()` should pass `hide_intro=True` so the reminder is not
  repeated in non-user-facing logs.
- Keep the canonical citation URL at https://rascommander.info/ras/cite/.

## Execution Rules

- Preserve originals when practical. Prefer `dest_folder=` for plan execution and isolated working directories for derived artifacts.
- Use `RasPreprocess.preprocess_plan(require_pre_solve=True)` when the next
  step needs the native `.p##.tmp.hdf`, `.b##`, and `.x##` captured at the
  pre-solve handoff. Small models can finish before that capture. The default
  may substitute a fresh final HDF. Strict mode returns a failed result in
  that case. Both `poll` and `solver_create` apply `Write Detailed= 1`
  before launch. Pre-solve references use the staged plan with detailed
  logging enabled. Use a project copy to preserve the stock plan text.
- Copied project folders (`compute_plan`/`compute_parallel` `dest_folder`, parallel worker folders, `compute_test_mode`, permutation batches, local/Docker/PsExec remote staging) and in-place `RasPlan` refreshes re-initialize against the source project's own `.prj` file name via the module-level `ras_commander.RasPrj._matching_copied_prj_file()` (also reachable as the `RasPrj` static alias; call the module-level function so code paths that substitute the `RasPrj` class keep working). `DockerWorker` also passes `PROJECT_NAME` to the container, and `run_ras.sh` uses `${PROJECT_NAME}.prj` when it exists; images built before this change ignore it and still take the first `.prj`, so rebuild the image for multi-project folders. This only changes behavior when the folder holds several `.prj` files; single-project folders still use the normal `find_ras_prj()` folder search. New code that re-initializes a copied project must do the same instead of initializing by folder. It must also call `RasPrj._inherit_ras_version(copied, source)` (module-level function) when the copy uses the source's `ras_exe_path`, because `initialize()` does not set `ras_version`.
- Never delete a geometry HDF (`.g##.hdf`) without checking it for HDF-only data first.
  `RasCurrency.clear_geom_hdf(plan_number, ras_object, force=False)` raises `ValueError` and keeps
  the file when it holds groups with no `.g##` text source (infiltration base/region overrides,
  pipe networks; see `docs/reference/hdf-structure.md`) or cannot be opened as HDF5. Pass
  `force=True` only with the user's agreement. `RasCurrency.get_hdf_only_geometry_groups()` lists
  those groups without deleting anything. Keep this guard on any new geometry-HDF delete path.
- Be conservative with `max_workers * num_cores` when parallelizing runs.
- Remote execution details live in [ras_commander/remote/AGENTS.md](remote/AGENTS.md).
- `DialogWatchdog` inspects VB6 error forms only for registered PIDs and their
  identity-verified descendants. `classify_ras_dialog()` decides which forms
  block a run, `get_blocking_errors()` returns the recorded ones, and
  `compute_plan()` cancels the plan with `failure_type="RasBlockingDialogError"`.
  Never widen form dismissal to auto-discovered `Ras.exe` processes. In a
  non-interactive session `_form_is_shown()` uses the form's own `WS_VISIBLE`
  style, because `IsWindowVisible` is False for every window there.
- Waits on native HEC-RAS have no default time limit. `preprocess_plan()` ends an
  idle launch through `_native_stall.py`, which needs every signal (owned processes,
  CPU, I/O, project files, windows) to agree for the whole `stall_window`. Treat an
  unreadable signal as unknown and keep waiting; never turn this into a wall-clock limit.

## Testing Rules

- Validate against real example projects from `RasExamples` whenever the behavior depends on HEC-RAS semantics.
- Add focused pytest coverage for public APIs or regression fixes.
- Keep generated outputs out of the tracked package tree.

## Directory Navigation

- HDF architecture and extraction patterns: [ras_commander/hdf/AGENTS.md](hdf/AGENTS.md)
- Plain-text geometry parsing: [ras_commander/geom/AGENTS.md](geom/AGENTS.md)
- Remote and distributed execution: [ras_commander/remote/AGENTS.md](remote/AGENTS.md)
- USGS workflows: [ras_commander/usgs/AGENTS.md](usgs/AGENTS.md)
- QA and repair flows: [ras_commander/check/AGENTS.md](check/AGENTS.md), [ras_commander/fixit/AGENTS.md](fixit/AGENTS.md)
- DSS and precipitation helpers: [ras_commander/dss/AGENTS.md](dss/AGENTS.md), [ras_commander/precip/AGENTS.md](precip/AGENTS.md)
- Ras8 (experimental): [ras_commander/ras8/AGENTS.md](ras8/AGENTS.md)
- Optional ras2fim-2D FIM mapping (`RasFim`): [ras_commander/fim/AGENTS.md](fim/AGENTS.md)

## Update Discipline

- Shared library rules belong here or in deeper package `AGENTS.md` files.
- Keep `CLAUDE.md` in this directory as a thin loader only.

RasExamples validates its cached CSV against the selected ZIP central-directory
index, rather than treating a newer CSV timestamp as archive identity. Switching
example versions or loading an obsolete cache refreshes the index automatically.
