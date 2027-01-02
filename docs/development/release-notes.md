# Release Notes

## Version History

This website follows `main`. An installed release can lack APIs described here;
check `ras_commander.__version__` and the documentation's
[build provenance](https://rascommander.info/ras/version.json). A package version
alone does not identify a development checkout.

### Unreleased

### 0.130.1 — 2027-01-02

- [Locking a stored 2D mesh](../user-guide/plan-execution.md#keep-a-stored-2d-mesh)
  now allows coordinate rounding up to `1e-6` model units and skips areas
  without cells. Preprocessing checks accept retained cell centers in locked
  meshes and perimeter rewrites that match the geometry text after rounding.
  `GeomStorage.lock_2d_mesh()` rejects figure-eight perimeters
  with holes, leaves no lock file when the geometry HDF is missing and reports
  where to find both originals if rollback is interrupted (#1150, #1145).

### 0.130.0 — 2026-12-31

- [Keep a stored 2D mesh](../user-guide/plan-execution.md#keep-a-stored-2d-mesh)
  with `RasPreprocess.preprocess_plan("03", keep_mesh=True)` or lock selected areas
  with `GeomStorage.lock_2d_mesh()`. Both check mesh content independently of
  file timestamps and edit the geometry text and HDF in place.

- The agent skill `ras-rust-engines` introduces the Rust engines and tests one
  of them against HEC-RAS on the user's own model. The plugin contains it.

- `RasValidate.compare_engines()` works with the comparison script of
  fast-unsteady 0.7.0 and other public releases. It failed after both runs
  because it passed `--volume-tol`, which the script does not have. The
  parameter `volume_tol` is now `volume_rel_tol`, a share of the native run's
  boundary inflow, or of starting volume plus inflow. SI plans are held to 0.003 m instead of 0.01 m and need the script of
  0.6.0 or newer. The report names their units, the engine's options and how
  many 2D steps it repeated. `rust_follow_ras_exactly=True` compares without the
  repeated steps of engine 0.7.0.

- `RasCopy` no longer stops a plan because of an AdH boundary file that is
  missing. HEC-RAS 6.6 and 7.0.2 computed Muncie plan 04 without it.

- Pass `reviewed=report.fingerprint` to `RasCopy.copy()` to copy only the
  inventory you reviewed. Even with `make_anyway=True`, a change on retry
  raises `CopyChanged` with a fresh report. The planner respects disabled
  wind, recognizes extensionless DSS inputs and warns about map name
  conflicts. Verification handles scalar compound HDF values and mixed
  encoding markers. String overflow errors identify the original file.

- **Make a project copy with `RasCopy.copy()`.** Select plans and optional
  results, bring external inputs along, and check paths and file contents
  before publishing. `CopyBlocked.report` explains why a plan needs review.
  Missing external references stay in place and appear in
  `result.missing_external` with their locations. Missing optional layers
  need no override. A missing required input needs explicit approval with
  `make_anyway=True`. Example 105 makes a copy and checks which plans it
  contains. HEC-RAS prepares every copied plan again.
  The writer leaves GeoRAS import history unchanged and skips downloads
  of excluded cloud results and prepared files. It verifies text edits
  against the original and can lengthen scalar HDF path attributes. It
  checks for cancellation during each hash pass and releases HDF sessions
  before cleaning up a stopped copy on a share.

- **Preview a project copy with `RasCopy.plan()`.** Select plans, compare
  source sizes with and without results, and inspect proposed path edits,
  omitted files and per-plan blockers. Missing map layers and historical
  sources appear separately from computation and preparation blockers.
  The read-only planner keeps required prior results and flags unverified
  prepared sets for preparation. It checks spatial raster companions,
  Mapper inputs for rebuilding 2D geometry, and active weather sources.
  Same-folder links to `.hdf` files are followed. Other external links, external
  storage and virtual datasets in required files block the plan.
  See [Plan a project copy](../api/core.md#plan-a-project-copy) for the
  versioned JSON report and scope.

- **In-place fast-unsteady runs no longer copy the results of other plans.**
  `RasCmdr.compute_plan(engine="rust")` without `dest_folder` prepares the plan in a temporary
  copy of the project. That copy included every result HDF in the folder, so each plan of a batch
  needed more time and disk space than the one before. A result that the plan or its unsteady
  flow file names, such as in `Prior WS Filename`, is still copied.
- **Starting a run from an earlier result now works.** `RasUnsteady.set_prior_ws_filename()` and
  `set_initial_flow_method("prior_ws")` wrote the file and the profile without `Use Prior WS=-1`, so
  HEC-RAS ignored them and started as if they weren't there. They now switch the option on, write the
  name of the result file (`Project.p01` becomes `Project.p01.hdf`), and refuse an empty profile,
  which HEC-RAS doesn't accept. Checked with HEC-RAS 6.6 and 7.0.2.
  **Check older work:** a run set up with these functions before this fix didn't use the earlier
  result.
    - A run has one starting point. `set_initial_flow_method()` with any other method switches the
      option off, and so do `set_restart_settings(use_restart=True)`, `update_restart_settings()` and
      `stage_restart_file()`.
    - `get_initial_flow_method()` answers `prior_ws` only while the option is on and no restart file is
      used. `get_prior_ws_filename()` still returns a name that is there while the option is off; its
      new key `use_prior_ws` tells whether it's on.
    - `inspect_project_assets()`, the ScienceBase check and the check before preprocessing ask for the
      file only when HEC-RAS reads it.
    - These functions read a flow file the way HEC-RAS 6.6 and 7.0.2 do: the settings count wherever they
      stand in it, also after the boundaries, but not inside `BEGIN FILE DESCRIPTION:` or
      `BEGIN BOUNDARY DESCRIPTION:`. That text is never read or changed. No other block hides settings
      in a flow file.
    - Names saved in the Windows code page, such as `Río`, keep their bytes.
- **Optional 2D time series can be left out of result HDF files without repacking.**
  `HdfSlim.plan_leave_out()` reports which table-listed optional 2D series would be
  omitted, their stored sizes, and whether the file must stay full. `HdfSlim.leave_out()`
  copies the file via a working copy and a single `H5Ocopy` so every retained name,
  hard-link identity, datatype, dataspace, attribute, creation property, comment, and
  raw stored chunk or byte sequence stays equal to the original, except for two storage
  hints of the root group that h5py can't read. It records the omissions in the root
  attribute `RAS Commander Left Out`, runs an independent check
  (`_hdf_leave_out_check.py`), and gives exactly the checked bytes their name without
  overwriting an existing file. Meanwhile no other program can change the original. The
  temporary files go away even if Python is ended, except that ending it just as the checked
  copy gets its name can leave that copy as `<output>.partial`. Writing works on Windows only; planning
  and checking work everywhere. It is switched on for HEC-RAS 6.6 and 7.0.2. For both versions, RAS
  Mapper's stored maps from full and smaller files were compared for a diffusion wave, a full
  momentum, a mixed 1D/2D and a multi-area model and one of more than 500,000 cells, and leaving the
  series out changed none of them. A few pixels of some maps can differ between any two runs of RAS
  Mapper, also from the same full file. Results of 5.0.7 haven't been compared and need
  `allow_unproven=True`. Results of all other versions stay full, and so do files with unsupported HDF5
  features (variable-length types, references, external/virtual storage, non-hard links, link
  loops, user blocks, unavailable filters, hard-linked or mismatched series).
  A listed series that HEC-RAS made with one row and never wrote to stays in the file and doesn't
  stop the rest from being left out. HEC-RAS 6.6 does that with `Face Water Surface` when a full
  momentum plan asks for all the other optional outputs too.

### 0.129.0 — 2026-12-30

- **The native mapping engine requirement is now ras-commander-fast-map
  0.26.x.** `pip install ras-commander[fast-map]` (and the `fim` extra)
  installs `ras-commander-fast-map>=0.26.0,<0.27` on Windows x64 and Linux
  x86_64 (was `>=0.23.0,<0.24`). Mapping is faster, mostly in grouped depth
  frames and derived maximum products. The mapping and terrain suites give the
  same results on the published 0.23.0 and 0.26.0 Windows wheels, and the 2,048
  raster files they write hold the same pixels.
    - Effective terrain with modifications can change on some cells,
      because Fast-Map 0.24.0 moved its profile arithmetic closer to RAS Mapper's.
      Compressed effective-terrain GeoTIFFs can also differ in bytes with the
      same pixels.
    - Fast-Map 0.24.0 can sample polygon boundary elevations from the terrain
      under the 7.0.1 rule. By default, `RasFim.build_effective_terrain()` still
      refuses those polygons, as before.
    - See the
      [Fast-Map changelog](https://github.com/gpt-cmdr/ras-commander-fast-map/blob/main/CHANGELOG.md).
- **Ensembles of 2D models no longer log two misleading warnings.** `RasPermutation` and
  `RasMonteCarlo` warned that cross-section results were missing from every plan without cross
  sections. `HdfResultsPlan.get_runtime_data()` divided by zero for runs that store no compute
  time, such as fast-unsteady runs. Their speed is now `NaN` instead of infinity.
- **Failed ensemble runs are now counted.** When one plan of a batch failed without writing a
  result HDF, `RasPermutation.execute_and_summarize()` left its status blank, and
  `RasMonteCarlo.run_ensemble()` did not include it in `failed`. The plan is now `failed`.
- **Ensembles can run on fast-unsteady.** `RasMonteCarlo.run_ensemble()` and
  `RasPermutation.execute_and_summarize()` accept `engine="rust"`, and `engine_options` for
  further `RasCmdr.compute_plan()` arguments. HEC-RAS still preprocesses every plan. Up to
  `max_workers` batch folders run at the same time, and the plans of one folder run one after
  another, so choose `max_plans_per_batch` to create enough folders.
- **One subdomain at a time can run beside other HEC-RAS jobs.**
  `RasSubdomain.compute_subdomains(max_workers=1)` now solves each breakout in the working
  project. It used a worker folder before, and copying the results back stopped when any other
  HEC-RAS process was running on the machine, although the solve had succeeded.
- **HEC-RAS 6.6 keeps the mesh of an exact-cell cut.** When the geometry HDF is newer than its
  `.g##` text file, HEC-RAS 6.6 discards the stored 2D mesh and builds another one from the
  cell points. `GeomPreprocessor.run_geometry_preprocessor()` rewrote the HDF just before the
  launch, so a subdomain cut in 6.6 could stop with "face errors detected on the perimeter of
  the mesh". Removing old tables no longer changes the date of the HDF, and
  `GeomMesh.apply_cell_subset()` leaves the text file as the newer one.
- **Subdomain outlets must use exactly the faces of their split line.**
  `RasSubdomain.apply_breakouts()` accepted an outlet or inflow line as soon as HEC-RAS gave
  it at least one face and not all of them. On Salt Draw, HEC-RAS gave a three-face outlet
  five faces, and the breakout drained through a wider opening than the parent's split line.
  Such a line now moves to its next placement. `validate_breakouts()` reports missing and
  extra faces as a failure. When HEC-RAS stops because a line crosses the 2D area perimeter,
  only that line now moves, and faces left in the file by an earlier pass are no longer read.
  A new placement follows the perimeter between trimmed ends, for boundaries that bend within a
  face.
  **Validate earlier breakouts again; those that fail need new
  boundary lines and a new run.**
- **Monte Carlo flow multipliers now stay with their sample.** Every sample of
  `RasMonteCarlo.run_ensemble()` used the unsteady flow file of the template plan, and
  `make_flow_multiplier_apply_fn()` wrote each multiplier into that one file. All samples
  in a batch folder therefore ran with the multiplier of the last sample, while the master
  log listed the intended values. Each sample now gets its own flow file. **Rerun earlier
  ensembles that varied a flow multiplier.**
- **Mesh generation clips breaklines to the 2D area perimeter.** Breaklines and structure
  lines that extend past the perimeter are clipped before cell points are generated, and
  lines fully outside are left out. They no longer trigger a containment warning. The lines
  stored in the geometry do not change.
- **A 2D cell with two faces now gets a polygon.** HEC-RAS can cut a cell so that one straight
  face and one bent perimeter face enclose it. `HdfMesh.get_mesh_cell_polygons()` and
  `fast_hdf.packed_meshes()` skipped such cells as if they were ghost cells. They are now
  returned when the two face lines close. Large meshes keep the native reader: only the
  two-face cells are built in Python. One-face ghost cells and unclosed two-face cells are
  still left out.
- **`GeomBridge.set_hydraulic_methods()` refuses `highest_energy` without an enabled
  method.** HEC-RAS 7.0 and 7.0.2 stop such a plan with "must select at least one low flow
  method". The call now raises `ValueError` before the file is changed.
- **Two notebooks check more of what HEC-RAS computed.** Notebook 208 adds the
  highest-energy selection, and notebook 209 compares the culvert sizes in the geometry HDF
  with the requested sizes.
- **The 2D areas of a mixed 1D/2D model can be mapped with an explicit opt-in.** Pass
  `allow_mixed_2d_only=True` to `RasFim.prepare_sloping_model()` or
  `RasFim.validate_2d_model()`, or set it in a sloping `RasFim.map_catalog()` job. Water
  carried by the 1D network is not mapped. The model scope records
  `mixed_model_mode: two_d_only`. Without the option, mixed models are refused as before.
- **A repeated EnDMC download keeps its checksum record.**
  `LouisianaEndmc.download_resource()` skips files already present, but replaced their
  receipt entries and erased the earlier checksum result. It now keeps that result while the
  size and ETag of the object are unchanged.
- **`dss_part_a` to `dss_part_f` in `boundaries_df` are now the official DSS parts.** A
  blank part A was skipped, so for HEC-HMS paths such as `//SUBBASIN/FLOW/...` every value
  was one column to the left: the subbasin was in `dss_part_a`. It is now in `dss_part_b`,
  as in `RasUnsteady.get_dss_boundaries()`, and `dss_part_a` is an empty string. **Scripts
  that read the subbasin from `dss_part_a` must read `dss_part_b`.** Paths with a filled
  part A do not change.
    - `update_dss_path_by_station()` and `update_boundary_dss_paths()` still replace the
      first name in the path. Their `old_a_part` now also accepts the blank `dss_part_a` of
      an HEC-HMS path, so passing that column still works.
- **The gauge catalog no longer reports a failed USGS request as "no data".** A timeout was
  recorded like a gauge without data, and the summary showed 0 failures. Failed requests are
  now listed in `failed_downloads` in the summaries of `generate_gauge_catalog()` and
  `update_gauge_catalog()`, and `check_data_availability()` returns the text in `error`.
- **Gauges that started after the first day of the period are found.** The availability check
  looked only at the first day, so such gauges were left without data. It now also looks at
  the last day.
- **Found gauges have latitude and longitude again.** `UsgsGaugeSpatial.find_gauges_in_project()`
  documents `dec_lat_va` and `dec_long_va`, but the current USGS service returns only a point
  geometry. The two columns are now filled from it. Without them, gauge matching stopped and
  catalog distances were empty.

- **USGS gauge distances are in meters.** `GaugeMatcher.match_gauge_to_cross_section()` and
  `auto_match_gauges()` compared distances in project units with limits in meters. In a model
  in feet, `distance_m` was in feet, and the search limit and quality grades were about 3.3
  times too strict. Such models can now match more gauges and report better grades. Reduce
  `max_distance_m` to keep the earlier limit. Both methods also accept coordinates that USGS
  returns as text, which stopped them before.
- **The gauge catalog gives the distance to the model.** `distance_to_project_km` was 0.0 for
  every gauge, because nothing calculated it. It is now the distance to the model footprint:
  0 inside it, and empty if it cannot be calculated. `upstream_downstream` is still `unknown`,
  and the catalog README no longer shows it.
- **The USGS marker for a missing value, -999999, is read as missing.** It could have been
  taken for a discharge or stage.
- **Subhourly inline rainfall in HEC-RAS 7.0, 7.0.1 and 7.0.2.** At some subhourly
  interval ends, these versions apply the next interval's rate one computation step early.
  The native total then differs from the written total. The written rainfall is correct and
  stays unchanged. `RasUnsteady.set_precipitation_hyetograph()` now warns when the
  project's version and the table match the conditions shown in native runs. The new
  `HdfResultsMesh.compare_precipitation_depths()` compares written and applied depths after
  a run. See
  [Subhourly rainfall](../user-guide/atlas14-precipitation.md#subhourly-rainfall-in-hec-ras-70-701-and-702)
  and [issue 398](https://github.com/gpt-cmdr/ras-commander/issues/398).

- **`RasPreprocess.preprocess_plan()` ends a launch that is alive but idle.** A HEC-RAS
  7.0.2 launch in session 0 sat without CPU use, file changes or a window for more than an
  hour, and the call kept waiting. It now fails with
  `signal_source="native_process_stalled"` when its processes show no activity of any kind
  for the new `stall_window` (default 1800 seconds; `None` turns the check off), and stops
  only the processes it started. The error starts with `NATIVE_PROCESS_STALLED` and gives
  the PIDs, session, CPU growth, last project write and thread states. This is not a time
  limit: any activity, or a signal that cannot be read, restarts the window. See
  [Stalled preprocessing](../user-guide/plan-execution.md#stalled-preprocessing).

- **A second process no longer reports a valid plan as missing while HEC-RAS
  7.0.2 runs** ([#1064](https://github.com/gpt-cmdr/ras-commander/issues/1064)).
  During a launch on 7.0.2 or later, the `.prj` lists only the plan being run.
  Another process then stopped with `Plan file not found`, and
  `RasPlan.clone_plan()` could choose the number of a hidden plan.
  `init_ras_project()` now lists every plan. A launch or a `.prj` edit in the
  same folder stops before it changes a file, and the error names the running
  plan. Copies made with `dest_folder=` or `compute_parallel()` during a run get
  the full plan list. After a crashed run, the next launch or `.prj` edit
  restores the original file. See
  [HEC-RAS 7.0.2 single-plan execution](../user-guide/plan-execution.md#hec-ras-702-single-plan-execution).

- **`results_df` shows which HEC-RAS version ran a plan.** `ras_version` comes from the plan
  file, which can name an older version. The new column `hdf_file_version` gives the version
  that wrote the result HDF, such as `HEC-RAS 7.0 April 2026`.
- **Map layer checks no longer pass without checking.** `RasMap.check_land_cover_layer()`
  passed for any name, and said that the check was not implemented.
  `check_terrain_layer()` only looked for the name. Both now fail if the layer is not in the
  `.rasmap` file or if its data file is missing. They do not check the contents of the file,
  and their message says so.
- **Raster resolution is reported in the units of the raster.** `check_raster_metadata()`
  called every cell size meters, so a 200 ft raster was reported as 200 meters. The size is
  now converted before it is compared with `max_resolution`. A raster in degrees or without
  a coordinate system is not compared, and gives a warning.
- **DSS pathname checks no longer warn about letter case.** HEC-DSS ignores case in
  pathnames, and version 7 files hold `01JAN2020/1HOUR` as `01Jan2020/1Hour`.
  `RasDss.check_pathname_exists()` reported this as a warning for most valid pathnames.
- **Channel capacity results show where the two banks disagree.**
  `HdfChannelCapacity.determine_capacity()` measures capacity against the higher bank
  station, because one bank station can be artificially low at a confluence. Where the lower
  bank is real, that overstates capacity. If left and right bank elevations are present, the
  result has two new columns. `last_contained_storm_lower_bank` gives the result at the lower
  bank, and `bank_capacity_differs` marks sections where the two differ. Review the marked
  sections. Capacity levels do not change.
- **Opening HEC-RAS from the GUI tools opens the project again.** When the project path had no
  space, HEC-RAS started without a project, because it accepts the path only in quotes. RAS
  Mapper then had no geometry, and the layer workflows stopped with "Could not find RASMapper
  tree node". The path is now always in quotes.
- **RasCheck compares neighbouring cross sections, and profiles in order of severity.** The
  cross-section, Manning's n and floodway checks sorted river stations as text. Where
  stations differ in length, such as `99452.75` and `138154.4`, a check of two neighbouring
  sections compared distant ones. Stations are now sorted as numbers. Checks of the starting
  floodway surcharge could use the wrong downstream section for the same reason.
    - Profile checks assumed that the most severe profile was listed first. They now order
      profiles by the return period or exceedance percentage in the names, or by median
      discharge if a name gives neither.
    - The floodway was compared with the first profile listed. It is now compared with the
      profile whose discharge is closest to its own.

    Message counts from earlier versions are not comparable. Run RasCheck again on models
    that were checked before.
- **Bridge section roughness is written in the layout that HEC-RAS reads.**
  `GeomBridge.set_approach_sections()` wrote Manning's n as (station, n, 0) triplets, as in
  cross-section records. HEC-RAS reads (station, n) pairs in a bridge's own sections, so it
  assigned roughness to the wrong stations. Copying the adjacent cross sections of the
  Singler Bridge example into the bridge raised the upstream water surface by 236.6 ft. With
  pairs, the result matches the unmodified model to within 0.01 ft. The layout was
  established with controlled HEC-RAS 7.0 runs. `get_approach_sections()` still reads files
  written by an earlier version, and warns. Write the sections again to repair such files,
  and rerun the affected plans.
- **SA/2D connection culverts no longer exchange span and rise.**
  `GeomLateral.set_connection_culverts()` wrote span first, but HEC-RAS stores rise first.
  A box requested 8 ft wide and 6 ft high was built 6 ft wide and 8 ft high.
  `get_connection_culverts()` exchanged the reported values in the same way. All shapes
  except circular were affected. Check connection culverts written with an earlier version,
  write them again with the intended `Span` and `Rise`, and rerun the affected plans. Remove
  any workaround that exchanged the values. `Rise` is now optional for circular and
  semi-circular connection culverts.

- **Semi-circular culverts are built at the requested width.** HEC-RAS stores the rise of a
  semi-circle and doubles it to get the span. `GeomCulvert` and `GeomLateral` wrote the span
  there, so a culvert requested with a span of 6 ft was built 12 ft wide. Reading one
  reported half the real span. `Span` is now the full width and `Rise` is half of it. A
  `Rise` that is not half of `Span` raises `ValueError`. Both corrections were confirmed
  with HEC-RAS 7.0 geometry HDF files for all nine shapes.
- **DSS date checks work with one date.** `RasDss.check_data_availability()` and
  `check_pathname()` compared the record with the expected dates only if both the start and
  the end were given. With one date, a record that was too short gave no warning. Each date is
  now checked by itself, and a record that is short at both ends reports both. `2400` is
  accepted as the end of the day; it raised `ValueError` before. The result is still a warning
  with `passed=True`, so `is_valid` and `is_pathname_available()` do not change. Check
  `has_warnings` as well.

- **Runs no longer wait on unrelated Windows processes.** Several times per run, RAS
  Commander looks for HEC-RAS processes. It read the start time, command line and working
  folder of every process on the computer. On one workstation with psutil 7.2.2,
  the first scan took 1 to 21 seconds, depending on what else was running, and now takes at
  most 0.3 seconds. It reads names first, and those details only for HEC-RAS processes. For a process whose name Windows
  withholds, it reads the start time as well. A process whose name shows that it is
  unrelated no longer makes the scan incomplete when its details cannot be read. The scan
  also no longer mixes up two processes when Windows gives one's process ID to the other.
- **Rust runs report where the time after the solve goes.** `execution_details` now has
  `post_solve_seconds`, and the seconds of each phase in `publication_timings`.
- **Rust runs name their solver in the plan description.** After a successful
  `RasCmdr.compute_plan(engine="rust")` run, the description of the plan file beside the
  results has one line with the engine version, solver, target, physics and accuracy tier.
  A new run replaces the line, and a successful native `compute_plan()` run removes it. See
  [Plan execution](../user-guide/plan-execution.md#solver-tag-in-the-plan-description).
- **Rust runs keep the project DSS file.** Engine builds after 0.6.0 write it, but
  `compute_plan(engine="rust")` left it in a temporary folder, which it then deleted. The file
  is now published with the results HDF, and its other records are kept.
- **`rust_follow_ras_exactly=True` accepts unconverged 2D steps as HEC-RAS does.**
  By default, fast-unsteady 0.7.0 retries them with smaller time steps. Single plans and
  ensembles pass `--follow-ras-exactly` only when the engine advertises it. Version 0.6.0
  already accepts these steps without the flag.
- **`rust_no_dss=True` passes `--no-dss` to the Rust engine.** Builds after 0.6.0 then do not
  write the project DSS file. Runs without the option use the same command line as before.
- **Plan descriptions keep their special characters and indentation.**
  `RasPlan.update_plan_description()` replaced characters such as `°` anywhere in a plan
  file that was not UTF-8 with a placeholder. It now keeps them.
  `RasPlan.read_plan_description()` reads such characters, and no longer removes spaces at
  the start and end of each line.
- **More fast-unsteady options.** `RasCmdr.compute_plan(engine="rust")` accepts
  `rust_solver`, `rust_threads`, `rust_allow_unqualified_features`,
  `rust_write_reference_output` and `rust_extra_args`. Runs without them use the same
  command line as before.
- **Storm ensembles.** `RasCmdr.compute_ensemble_rust()` and
  `RasFastUnsteady.solve_ensemble()` solve several preprocessed plans on one mesh with
  `fast-unsteady solve-ensemble`, and report the status of each plan.
  `RasFastUnsteady.save_bundle()` keeps the bundle of each plan apart.
  Each ensemble locks its output folder and campaign pack, so a second run started at
  the same time cannot overwrite them. A campaign pack cannot be named `storm-<k>.hdf`,
  the name of a result file, because another run could be writing that file.
- **Support for fast-unsteady 0.6.** `compute_plan(engine="rust")` and
  `compute_ensemble_rust()` accept `rust_linear_solver`, `rust_output_profile`,
  `rust_slim_deflate_level`, `rust_shared_geometry`, `rust_mesh_cache` and
  `rust_stage_dir`. Ensembles also accept `campaign_pack` and `writer_threads`. A run
  without them sends the engine the same `solve` command as before.
    - `compute_ensemble_rust()` reported every plan of a successful 0.6 run as failed,
      because 0.6 prints the receipt of each plan only on request. RAS Commander now
      requests it if the build can print it. Older builds still work.
    - Engine 0.6 clusters storms by default, which runs the plans of an ensemble one
      after another. `cluster_storms=False`, the default, now turns that off, and
      `warmup_fork=False` turns off warm-up sharing.
    - A plan with reference lines or points was refused unless you accepted their
      omission, although 0.6 writes them by default.
    - A run refuses a `rust_shared_geometry` file inside its `dest_folder`. With
      `overwrite_dest=True` it would have deleted the file its result links to.
    - Without a `dest_folder`, a `fim-slim` or `fim-slim-full-geom` run now fails before
      it starts. It would have replaced the project's plan HDF with a compact one.
- **Rust runs report unqualified features.** Builds after fast-unsteady 0.6.0 run a plan with
  features that nobody has compared with HEC-RAS, and warn only on stderr, which RAS
  Commander did not pass on. It now logs each warning. `execution_details` and the report of
  `RasFastUnsteady.check_bundle()` have `run_with_warning` and `unqualified_features_used`.
- **`rust_qualified_only=True` refuses such plans.** The check before the solve did not see
  `--qualified-only` in `rust_extra_args`, so it admitted plans that the solve then refused.
  Both now get the flag. Version 0.6.0 does not have it and refuses these plans anyway, so
  RAS Commander leaves it out there.
- **`encroachment_output` is a known omitted output.** A Rust run of a plan with
  encroachments failed with "unknown omission kind", even if the output was accepted.
- **Areas, volumes and flows are converted to the unit in their name.** Five functions
  labeled numbers in model units as square meters, square feet, acres, acre-feet or cfs
  without converting them. The release given is the first in which the error was
  demonstrated. It was present up to 0.128.0. Column and key names do not change.
    - `HdfInfiltration.get_infiltration_stats()` and `get_soil_raster_stats()` (0.73.0), for
      models in feet: areas were 10.76 times too large. Up to 0.98.2 the tables also left out
      all land cover classes but the first.
    - `HdfResultsQuery.flood_extent()` (0.94.0) and
      `HdfBenefitAreas.identify_benefit_areas()` (0.99.1), for SI models: areas were 10.76
      times too small.
    - `RasModPuls.extract_storage_outflow()` (0.90.0), for SI models: storage and outflow
      were 35.3 times too small.

    These functions, `RasTauDem.delineate()` (0.108.1) and
    `RasBenefits.create_benefit_area()` (0.99.1) also accepted projections whose planar area
    is not ground area. In Web Mercator (EPSG:3857) it is 1.3 times too large at 29°N, 1.76
    times at 41°N and 2.2 times at 47.6°N. They now raise `ValueError` if planar area is
    more than 2% off at any of nine sampled points of the extent that they use.

    For such models and rasters, run these functions again. Then redo what used their
    results, such as infiltration and loss volumes, Modified Puls tables in HEC-HMS, flooded
    and benefited acres, drainage areas and stream networks. Transform data in a distorting
    projection first; giving the same coordinates another CRS does not transform them.
    Compute the results again instead of scaling the old ones, and check the inputs for the
    known errors below.

- **Errors for models with unclear units or projection.** The five functions above read
  both from the model's own files. Another loaded project does not count, with one
  exception. If a plan HDF has no mesh, its geometry HDF is not beside it, and no plan file
  beside it names a geometry, `flood_extent()` can take the geometry of a loaded project, from
  the plan with the same number. It then
  checks the unit and projection of that geometry too, so the loaded project can decide
  whether there is a result or an error.
  [Areas and volumes](../user-guide/spatial-data.md#areas-and-volumes) lists the statements
  that they read. Other statements are not compared. The functions raise `ValueError`:
    - if these files do not state the unit system, contradict each other or use unknown
      words. RAS Mapper writes `SI Units` = `False` into every new geometry, so that value is
      inconclusive. An SI model is refused if its files say nothing more than this and
      `Units System` = `SI Units`, for example if its project file is missing.
    - if a projection cannot be read or the only one named is in a missing file. For
      `flood_extent()` and `extract_storage_outflow()` also if a model has a projection, but
      not the perimeter of every 2D mesh to check it at.
    - if a plan HDF and its plan file name two different geometry HDFs, or if a plan HDF is
      not named after its model and that model's `.prj` or `.rasmap` file beside it would be
      left out.

    A model with known units that names no projection gives a result and a warning. Its foot
    is taken as 0.3048 m. `flood_extent()` now needs pyproj if the model has a projection.

- **Known errors in areas and volumes that remain.**
    - The infiltration functions do not check that soil and land cover rasters are in the
      projection of the geometry. If they are not, the table is empty or describes another
      place. The total can look right while the shares of the classes are wrong. A missing
      or unreadable layer file gives an empty or partial table.
    - `get_soils_raster_stats()` and `get_landcover_raster_stats()` accept rasters in a
      projection that distorts area.
    - For a file of one project while another is loaded: the infiltration functions use the
      layers of the loaded project if none are passed. `extract_storage_outflow()` takes the
      mesh faces, and the `HdfResultsQuery` functions the geometry of a plan HDF without a
      mesh, from the loaded plan of the same number.
    - `HdfResultsQuery` functions use the first mesh that a Python session read at a path,
      also after the geometry was rebuilt there.
    - `HdfStorageArea.compute_stage_storage_curve()`, for an SI model whose geometry says
      `SI Units` = `False`: storage can be cubic meters divided by 43,560 and labeled
      acre-feet (0.99.1 and later), and `storage_area_acres` can be 10.76 times too small
      (0.97.1 and later).
    - `HdfFluvialPluvial` and the 2D cell area check of `RasCheck` accept a projection that
      distorts area.
    - `identify_benefit_areas()` does not check that both plans have the same units,
      projection and vertical datum.
    - `extract_storage_outflow()` adds up absolute face flows, and takes storage as depth
      above the lowest point of a cell times its full area. That can overstate the volume
      many times over.
    - `flood_extent()` and `extract_storage_outflow()` count a cell with a missing (NaN)
      level as dry.
    - `delineate(cell_size=...)` treats resampled cells as square. Those of a DEM only a few
      cells wide may not be, which shifts the stream threshold.

- **Flow Roughness Factors can be read, screened, and written.** `RasPlan` handles
  1D curves in the plan file and `GeomLandCover` handles 2D calibration-region
  curves in the geometry file, each through `get_flow_roughness_factors()`,
  `set_flow_roughness_factors()`, `remove_flow_roughness_factors()` and
  `screen_flow_roughness_table()`. Setters check the values as rounded to the
  8-character fields that HEC-RAS stores, and warn about segments where steady
  uniform flow has more than one discharge for a stage.
  `HdfResultsPlan.get_calibration_region_timeseries()` reads calibration-region
  output from a computed 2D plan. Notebook 239 shows the text-file methods.

- **Portable execution receipts report reference-line repairs and the failure reason.**
  When `RasCmdr.compute_plan()` failed inside a Docker or Slurm executor, the receipt
  dropped its reason and guidance. `receipt.error` now holds that reason. For unsteady
  plans, `compute_diagnostics["reference_lines"]` holds the repair record and a warning,
  given before the solve, when HEC-RAS 7.x under Wine cannot repair 2D reference lines.
  See [2D reference lines under Wine](../user-guide/slurm-portable-execution.md#2d-reference-lines-under-wine).

- **Long inline hydrographs and rating curves are read in full.**
  `RasUnsteady.get_inline_hydrograph_boundaries()` stopped after 5,010 values,
  so it could miss a later peak, and `validate_unsteady_results()` left the
  inflow of a longer run unchecked. It now reads the number of values in the
  table header. It also no longer takes a number from an indented keyword line,
  or skips a data line that starts with `.` or `+`; a text line ends the table.
  `extract_boundary_and_tables()`, `identify_tables()` and `extract_tables()`
  read a `Rating Curve=` count as values, but it counts (stage, flow) pairs, so
  they returned only part of the curve. They now return both values of every
  pair. A header count larger than the data no longer reads into the next
  record or past the end of the file, and `extract_tables()` no longer returns
  fields after the declared count.
  Not changed: `extract_tables()` still reads only part of an
  `Observed Stage and Flow Hydrograph=` table (use
  `get_stage_flow_hydrograph()`), and `extract_boundary_and_tables()` still
  leaves out that table and `Uniform Lateral Inflow Hydrograph=`.

- **Station-based unsteady edits change the boundary you name.**
  `RasUnsteady.update_flow_multiplier_by_station()`,
  `update_dss_path_by_station()` and `update_boundary_dss_paths()` matched
  `river_station` as text anywhere in the location, so `"0.4"` could edit
  station `10.4`. An exact station, area, connection or BC line name now wins,
  then an equal station number (`.4` and `0.40`), then the downstream station
  of a lateral inflow if only one boundary has it. A number must be a whole
  station: `"12727"` no longer finds `12727.63`, nor `"5.26"` the interpolated
  `5.26*`; both count as not found. Other text can still match part of a
  location. If it finds several boundaries, the call raises `ValueError` and
  does not change the file. The multiplier and batch methods also raise when an
  exact name occurs at several locations, such as one station number on two
  rivers; pass the full `Boundary Location=` value. An empty `river_station`
  raises, and the batch method skips it. All three methods now read the whole
  boundary block, so a table longer than about 45 lines no longer gets a second
  `Flow Hydrograph QMult=` line or hides its `DSS Path=`.
- **DSS A-part edits no longer shift the other pathname parts.**
  `update_dss_path_by_station()` and `update_boundary_dss_paths()` added a slash
  to `/A/B/C/D/E/F/`, which moved every part one position. They now return
  `/NEW/B/C/D/E/F/`. In `//SUBBASIN/FLOW/...`, the form HEC-HMS writes, they
  replace the first name (the subbasin), as before. A blank or malformed
  `DSS Path=` stays as it is.

- **Smart skip now notices rewritten inflow DSS files.** `compute_plan()`, the
  local and PsExec workers and `RasCurrency.are_plan_results_current()` compared
  the results only with the plan, geometry and flow files. When HEC-HMS rewrote
  the DSS file a plan reads, the plan was skipped and the old results were
  returned as current. The check now includes each DSS file used by a boundary
  or gate opening with `Use DSS` enabled, or by enabled gridded precipitation.
  Some plans that were skipped before will now rerun.
    When a DSS file is the only possible reason to rerun:

    - No input DSS file is newer, but one is missing or cannot be opened: the results are kept, with a warning.
    - An input DSS file is newer and the run can read all of them: the plan reruns.
    - An input DSS file is newer but the run cannot read all of them: the plan fails and the project is not changed.

    Equal times count as current. A newer DSS file that HEC-RAS also writes (the
    project's own DSS file or the plan's `DSS File`) gives a warning only.
    `force_rerun=True` runs the plan in every case.

    - "Can read" includes reading the same file as the original project. DSS
      files outside the project folder are still not copied to `dest_folder`
      or to workers. For PsExec, a path with a drive letter counts as
      unreadable, because the other computer has its own drives. Network paths
      are tested only from this computer, not with the account on the other
      one. A plan that runs there for another reason logs a warning.
    - A run in `dest_folder` or a worker uses the files as they were copied. If
      an input is rewritten after it is copied, the results still count as
      current, as before for the plan, geometry and flow files.
    - `RasFlowOptimization.compute_plan_and_get_trials()` returns no trials when
      the plan is refused for this reason, instead of those of the earlier run.
    - The skip message names the files that were checked. Terrain, land cover,
      restart files, raster precipitation, and DSS weather other than gridded
      precipitation are still not checked.

- **Runs that share a destination folder no longer delete each other's files.** With
  `overwrite_dest=True`, `RasCmdr.compute_plan()`, `compute_parallel()` and
  `compute_test_mode()` cleared the folder without checking for a run of another project
  in it. Each run now leases its destination from before the clear until it ends, and a
  second run stops before it deletes anything. `Ras8Cmdr`,
  `RasPermutation.generate_plans()`, `GeomProjection.reproject_model_geometry()` and
  `RasSubdomain.apply_breakouts()` do the same. Two `compute_parallel()` runs of one
  project no longer clear each other's worker folders.
    - A native run now also refuses to clear a folder that holds a
      `.ras-commander-promotion.lock` file, as the Rust engine already did. If a crashed run
      left the file, delete it.
    - Copied projects no longer include promotion lock files.

    See [Destination folder lease](../user-guide/plan-execution.md#destination-folder-lease).

- **SA/2D bridge edits change only the edited record.**
  `GeomLateral.set_bridge_deck()`, `set_bridge_piers()`, `set_bridge_xs()`,
  `set_bridge_approach_xs()` and `set_bridge_coefficients()` rewrote every
  `Conn BR:` record from a partial model. That cleared the pier skew, the deck
  low and high chord limits and the last deck and pier fields, and deleted
  record types the library does not read. In files with a `BR Skew` record the
  approach sections were not read, so an edit cleared them. Each method now
  replaces its own record, updates `Connection Last Edited Time` and leaves the
  text of every other line as it was. As with the other geometry writers, the
  file is saved with CRLF line endings, so a file with LF endings changes on
  every line.
    - A blank low chord reads as `NaN` and is written back as a blank field.
      Before, it shifted the values after it.
    - Pier width and elevation lists longer than 10 points are read in full.
    - `set_bridge_deck()` keeps the existing distance and weir coefficient when
      `deck_distance` or `weir_coef` is omitted. Before, it reset them to 50.0
      and 2.6. A new deck still gets those defaults.
    - Station, elevation, width and Manning's n values are written with as many
      decimals as fit the 8-character field, not rounded to 2 (3 for Manning's
      n). Numbers in comma-separated fields keep every decimal, and numeric
      text is written as supplied.
    - `set_bridge_piers()` edits each existing pier at most once. It finds the
      pier by `PierIndex`, then by its two stations, then by position if the
      number of piers is unchanged. Any other pier is new and copies nothing
      from an existing pier. A missing value (`NaN` or `None`) in a table or a
      dict means the existing value stays; pass `[]` to clear a width or
      elevation list and `""` to blank the skew.
    - A bridge record whose point counts are not whole numbers or do not match
      its data, or a deck record without its line of values, now raises
      `ValueError` when it is read or edited. Before, the extra points were
      dropped.
    - These cases also raise `ValueError` before anything is written:
        - a deck, section or coefficient record that occurs twice;
        - a deck row whose `Location` is not `upstream` or `downstream`;
        - a header value that is not a finite number, a new pier without both
          stations, or an empty pier record (an empty list still removes all
          piers);
        - pier width and elevation lists of different lengths, or Manning's n
          points that are not pairs;
        - a repeated or invalid `PierIndex`, or piers at the same stations
          without one;
        - adding, removing or reordering piers when other lines stand between
          them;
        - a connection name that matches more than one connection, or a
          connection with more than one bridge.

- **Rust geometry write-back into HEC-RAS 6.6 geometry.**
  `GeomPreprocessor.compute_rust_experimental(..., sort="legacy")` now writes
  the engine's 2D tables into a HEC-RAS 6.6 `.g##.hdf`. Before, it failed with
  `Faces Profile Info does not exist`. HEC-RAS 6.6 does not store the face
  profiles or `FacePoints Elevation`, so the write-back skips those datasets
  where the file lacks them. It lists them in
  `writeback["hecras_66_writeback"]` and each area's `omitted_datasets`, and it
  never creates a dataset. A 6.6 write-back requires `sort="legacy"`. Any other
  missing dataset or version still fails closed and leaves the file unchanged.
  See [HEC-RAS 6.6 geometry](../user-guide/experimental-rust-geometry-preprocessing.md#hec-ras-66-geometry).

- **Unsteady runs from compiled Windows inputs.**
  `RasCmdr.compute_plan_precompiled()` runs the HEC-RAS 7.0.2 unsteady solver on
  a `.p##.tmp.hdf`, `.b##` and `.x##` bundle that HEC-RAS already compiled, in a
  new project copy. It repeats a run without repeating geometry preprocessing.
  Outdated or mismatched bundles are refused. The result holds unsteady solver
  output only, without detailed 1D post-processed profiles or compute records.
  See [Precompiled Windows unsteady runs](../api/core.md#precompiled-windows-unsteady-runs).
- **`compute_plan()` fails fast on HEC-RAS blocking error forms.** HEC-RAS 6.x
  reports fatal unsteady-flow input errors, such as a missing boundary DSS file,
  in a VB6 form ("The following errors were found preparing unsteady flow data
  for simulation:") rather than a Win32 message box, and Ras.exe does not
  continue after the form is closed. The dialog watchdog now reads these forms
  for the run's own process tree, closes them, and `compute_plan()` cancels the
  plan and returns a failure with `failure_type="RasBlockingDialogError"` and the
  form text in `execution_details["blocking_dialogs"]`. Before this change the
  run waited until `max_runtime` (or indefinitely). A form shown by a child
  process after the launcher exits is reported the same way. A form known only
  by "error" in its title is not acted on while a HEC-RAS engine still computes.
  The forms are also recognized in a non-interactive session, such as an SSH
  session, where Windows reports no window as visible. `preprocess_plan()` and
  `run_geometry_preprocessor()` stop on such a form too.
  `DialogWatchdog.get_blocking_errors()` returns the recorded forms, and the
  classifier is `ras_commander.RasDialogWatchdog.classify_ras_dialog()`.

- **A launch without the dialog watchdog is reported every time.** Detection
  needs pywin32. Without it HEC-RAS is still launched, each launch logs a
  warning (previously only the first), and `compute_plan()` records
  `requested`, `active` and `reason` in `execution_details["dialog_watchdog"]`.
  Pass `require_dialog_watchdog=True` to refuse the launch instead.
- **`RasFim.build_effective_terrain()` stages the forms Fast-Map 0.23.0
  advertises.** Rectangles, triangles, piers, trees, shape-Z polygons, short
  ground-line profiles, and named controls and levees no longer need the RAS
  Mapper export within the scope the engine advertises.
  `read_terrain_modifications()` reports the same decision.
    - `Levee1` and encroachment layers are refused with reason
      `unproven_modification` unless `allow_unproven_modifications=True`,
      because no RAS Mapper export has confirmed them through this library.
      `Levee1`, and encroachment with both results files, need an installed
      HEC-RAS 6.6 or 7.0.1, which opens scratch copies only.
      `read_terrain_modifications()` describes these layers in
      `unproven_modifications` and `native_preparation`.
    - Single-source terrains can be downsampled for crops. A terrain with
      several sources is refused with reason `multi_source_downsampling`
      unless `allow_multi_source_downsampling=True`, because cells on a source
      seam can differ from RAS Mapper's export by tens of feet.
    - The receipt's `unqualified_options` lists the options used that the
      engine's record marks as not qualified and the unproven forms built.
- **Qualified with ras-commander-fast-hdf 0.5.3.** The requirement stays
  `>=0.5.0,<0.6` (bridge API 12), so new installs get 0.5.3. 0.5.3 moves to
  hdf5-reader 0.13.1, which refuses at open a dataset whose contiguous storage
  runs past the end of the file. Reading such a dataset directly through the
  extension's `HdfSession` now raises `CorruptDataError` for every selection;
  with 0.5.2 a whole read was refused as `resource_limit` and a short prefix
  could be read. ras-commander's readers return the same result with either
  engine, because h5py cannot open such a dataset (`fast_hdf.read_datasets`
  raises h5py's `KeyError` in `auto` and `native` with 0.5.2 and 0.5.3).
  `test_patched_contiguous_extent_never_aborts` expects the new refusal on
  0.5.3 and the old behaviour on earlier engines.

### 0.128.0 — 2026-12-20

- **Experimental HEC-RAS 8 beta support.** `ras_commander.ras8` loads,
  computes and reads HEC-RAS 2025 beta projects (build 0.1.0.5048) through
  `Ras8Install`, `Ras8Cli`, `Ras8Prj`, `Ras8Cmdr`, `Ras8Results` and
  `Ras8Examples`. These classes may change without notice and are not exported
  from the top level. A plan run succeeds only when it wrote a new result;
  an earlier result of the same name is kept as `<name>.h5.previous-<N>`.
  See [HEC-RAS 8 beta (Ras8)](../user-guide/hec-ras-8-beta.md).
  `fast_results.temporal_reduce()` gains `magnitude=True`. The
  `ras-commander-fast-hdf` requirement is unchanged.

- **Copied projects keep the source project's `ras_version`.**
  `compute_plan(dest_folder=...)`, `compute_test_mode()`, `compute_parallel()`
  workers, fast-unsteady copies, permutation batches, local workers and 1D
  breakouts opened the copy from the executable path alone, so the version
  given to `init_ras_project()` was lost or replaced by that path. When the
  path does not name a release, `compute_test_mode()` could not choose a result
  format and computed no plans.

- **`compute_plan()` reports why HEC-RAS stopped while preparing a plan.**
  When RasProcess fails while writing the geometry or event conditions, for
  example gridded DSS precipitation in a project with no projection, HEC-RAS
  6.4.1 leaves a partial plan HDF whose compute messages are the only record
  of the cause (`Error: No projection set, so HEC-RAS cannot reproject these
  DSS rasters. ...`, then `Error processing event conditions`). The console
  log and `.bco` file do not contain it, so a failed run reported only a
  partial plan HDF. The error lines of those messages are now returned in
  `execution_details["preprocess_errors"]`, appended to `failure_detail`
  (`ComputeResult.failure_reason`) and logged at ERROR, and
  `failure_stage="hec_ras_preprocessing_failed"` replaces the generic
  `result_completion` stage. Only runs that already failed are affected.
  `ResultsParser.preprocessing_failure()` extracts them and leaves out known
  warnings, such as the 2D bridge rating-curve banner.

- **Native flood boundaries can accept terrain in another NAD83 realization.**
  `RasFim.map_inundation_boundaries()` and `compare_inundation_boundaries()`
  accept `crs_datum_realization="use_model_crs"` with `method="native_serial"`
  when the terrain and model CRS definitions differ only in NAD83 realization,
  such as EPSG:6588 and EPSG:2278. No coordinate is transformed, and the relabel
  is recorded in `crs_relabel`. The default still refuses, and the error names
  the option (#827).

- **Experimental Rust geometry preprocessing: shared-geometry lock, resume
  check and recovery (#932).** The engine options below apply only to
  `preprocess_engine="rust"`/`"auto"` and
  `run_geometry_preprocessor(engine="rust"|"auto")`; native preprocessing
  remains the default.
    - The Rust route holds an advisory operating-system lock on the geometry
      (`<project>.ras-commander-g##.lock`) from its in-use check through the
      write-back. `compute_plan()`, `run_geometry_preprocessor()` and
      `RasPreprocess.preprocess_plan()`, with the native engine too, hold it
      until the HEC-RAS process they launch is visible to that check, and
      remote executors check it before staging. The operating system or file
      server releases the lock when its owner exits. An empty lock file stays
      in the project folder.
    - A run rejected with `rust_preprocess_tables_recomputed` no longer
      satisfies a later `skip_existing=True` resume with
      `preprocess_engine="rust"`: the check outcome is bound to the result's
      SHA-256, mtime and size in `<result>.ras-commander-preprocess.json`.
      Results without a record stay eligible.
    - `compute_plan()` keeps the pre-attempt geometry backup until the run
      proves HEC-RAS used the Rust tables and reports its path otherwise
      (`execution_details["preprocess_engine"]["geometry_backup"]`).
    - The Rust write target and the harness's geometry selector come from
      `geom_df`, reconciled with the plan's `Geom File=`; a mismatch is
      refused (`geometry-metadata-mismatch`).
    - With the Rust route, `run_geometry_preprocessor()` honours
      `clear_messages`; `clear_geompre=True` raises for `"rust"` and runs
      natively for `"auto"`.
    - Native `run_geometry_preprocessor()` with a `max_wait` that expires
      before the launch returns a timed-out result and does not start HEC-RAS.
    - Equivalence harness: an `Info` count change is attributed to defect
      V-1 only when both sides have the paired `Values` table, a dtype change
      is never attributed, a product `Values` table missing from both sides is
      reported (`missing_both`), and HDF5 object and region references are
      compared by target and region instead of their `repr()`.
    - The selector's post-baseline budget check treats the exact deadline as
      expired, as `remaining()` does.

- **fast-unsteady exit 4 is read as "solved, outputs omitted".** The engine
  exits 4 when it admits and solves a plan but does not produce an output the
  plan requests, such as the DSS file, a restart file, detailed output or
  additional HDF variables, and lists each one in
  `<results HDF>.omitted_outputs.json`. `RasCmdr.compute_plan(engine="rust")`
  and `RasFastUnsteady.check_bundle()` treated exit 4 as a failure. They now
  read the record (schema `fast-unsteady-omitted-outputs/v1`), log each
  omitted output at INFO and each family the engine could not check at
  WARNING, and return them in `execution_details["omitted_outputs"]`.
  ras-commander produces none of these outputs yet, so a run succeeds only
  when the caller names every listed output in the new
  `rust_accept_omitted_outputs` option (also on
  `RasValidate.compare_engines()`); otherwise it fails before the solve, or
  before publication if only the solve lists it. An unknown family, an
  unsupported record schema, or exit 4 without a record also fails. A record
  that lists outputs is read the same way when the run exits 0.

- **`RasDssPlanExport` writes plan HDF hydrographs to the plan's DSS file.**
  It derives 1D cross-section `STAGE` and `FLOW` series and writes them into an
  existing DSS file on request only. A series already in the file is replaced,
  which needs ras-commander-fast-dss 0.3.0; with an older engine that export is
  refused and nothing is written. `compare_native()` compares the records with
  a native DSS file. The DSS extras now request
  `ras-commander-fast-dss>=0.3.0,<0.4`, also on macOS arm64 and x86_64.

- **Releases upload to PyPI with an API token.** The publish job reads the token
  from the protected `pypi` environment. Release files no longer carry PEP 740
  attestations, which PyPI accepts only with trusted publishing.

- **The HEC-RAS single-plan guard now covers every PsExec launch and stays on
  for releases after 7.0.2.** HEC-RAS 7.0.2 `Ras.exe -c` computes every plan
  listed in the project. The PsExec worker previously applied the guard only with
  `force_geompre=True`. It now declares only the requested plan in the staged
  project copy for every launch; that `.prj` is never copied back. The guard
  now applies to 7.0.2 and every later release (7.0.3, 7.1, ...) until a release
  is listed in `PLAN_ARGUMENT_QUALIFIED_RELEASES` as honoring the requested
  plan; before, it applied to exactly 7.0.2. Releases through 7.0.1 are
  unchanged.

- **A one-point breakline stub outside a 2D area no longer fails that
  area's containment audit.** `GeomMesh.audit_domain_containment()`
  checks stubs inside the area or on its boundary. Other malformed
  rows still fail the audit when their area cannot be determined.

- **`RasMap.set_project_projection()` sets the RAS Mapper projection.** It
  writes an ESRI `.prj` inside the project, points the `.rasmap` at it, and
  refreshes `rasmap_df` and `project_crs`. HEC-RAS needs this projection for
  spatial inputs such as gridded precipitation. Geometry is not transformed.

- **The Controller watchdog no longer refuses a run on a loaded host.**
  `RasControl.run_plan(use_watchdog=True)` gave the watchdog process 5 s to
  start and identify itself, and otherwise did not start the computation. It
  now waits until the watchdog identifies itself or exits, within
  `max_runtime`. A watchdog that exits early is reported at once with its exit
  status.

- **Behaviour change: the native DSS engine is the default backend.** `RasDss.backend`
  now defaults to `"auto"`: `native` when `ras-commander-fast-dss` 0.1.3 or later is
  installed and provides the features the default needs, otherwise `java`. The first DSS
  call logs the choice once: `native` at INFO, the `java` fallback at WARNING with the
  reason, the install command and the difference in missing values. Under `native`:
    - missing time-series values are `NaN` instead of -3.4028235e38. Replace tests for
      that number with `pandas.isna()`. Under `auto`, the first read that returns missing
      values says so once at INFO;
    - `start_date` and `end_date` are honored, errors are typed, and `get_catalog` on a
      missing file raises `FileNotFoundError` instead of creating it;
    - input that the Java path truncated or stored unreadably is refused.

  Every difference is listed in
  [DSS Read and Write Backends](../user-guide/dss-native-backend.md). **To keep Java,**
  set `RasDss.backend = "java"` or the environment variable
  `RAS_COMMANDER_DSS_BACKEND=java`, and install `ras-commander[dss]` (pyjnius) with
  Java 8+. An explicit `java`, `native` or `shadow` is never overridden, and a call that
  runs on `native` never falls back to Java.

- **`ras-commander-fast-dss>=0.3.0,<0.4` is a core dependency** on CPython for Windows
  x64, Linux x86_64/aarch64 and macOS arm64/x86_64. It requires only NumPy and pandas;
  the default install does not pin NumPy below 2. 0.3.0 adds the macOS wheels.

- **Java-route DSS6 grid writes no longer lose data.** HEC Monolith stored two kinds of
  DSS6 grid with every cell missing and reported success. `write_grid_timeseries` on
  `java` now refuses an uncompressed DSS6 grid with `DssUnsupportedRecordError`, whether
  given as `compression="NONE"` or as HEC's numeric code 0 or 1. When it writes into an
  existing DSS6 file without `dss_version`, it applies the scale and base that Monolith
  needs, also for the numeric code 101001. Rewrite affected grids from their source; the
  native route raises `DssFormatError` for them.

- **Native DSS6 grid writes name the Java scale/base convention.** Under `native`,
  `compression_base=100` with `compression_scale_factor=0` raises a `ValueError` that
  explains the Java route's swapped DSS6 convention; the values are never reinterpreted.

- **Behaviour change: time-series writes refuse times HEC-DSS would move, on every
  backend.** `write_timeseries` and `write_timeseries_from_dataframe` check a regular
  series before any write: fixed intervals need a constant step; week, month,
  semi-month, tri-month and year intervals must follow HEC-DSS's calendar placement
  (single values included); DSS6 yearly series from a leap year after 2 March are
  refused for DSS6. HEC Monolith stored such values at other times and reported success.
  The message names the value, where HEC would store it and what works. See
  [Time placement](../user-guide/dss-native-backend.md#time-placement).

- **Behaviour change for Java-only installs: calendar times need the engine.** When the
  placement of week, month, semi-month, tri-month or year times cannot be qualified (no
  `ras-commander-fast-dss`, an engine too old to probe, or a failed probe), the write
  raises `DssCapabilityError` before the file is touched, naming the cause and the fix.
  Pass `allow_unverified_calendar_times=True` to write such times unchecked, with a
  WARNING. Minute, hour and day intervals and irregular series are unaffected.

- `RasDss.get_capabilities().attrs` adds `backend_source`, `auto_backend` and
  `default_backend_reason`. `RasDss.shutdown_jvm()` is a silent no-op under `auto` on the
  native engine. `ras_commander.usgs` logs the geometry HDF file name at INFO and its
  full path at DEBUG.

- **Boundary condition lines with no 2D flow area can be inspected and removed.**
  `GeomBcLines.inspect_bc_line_blocks()` reports them, and
  `delete_unassigned_bc_lines()` removes named ones from a hash-verified clone
  without changing any other byte.
- **`HdfBndry.get_bc_lines()` keeps its columns and CRS when the group is absent.**
  The empty frame now has the declared columns and
  `attrs["boundary_condition_lines"]["status"] == "not_present_in_hdf"`.
- **Portable receipts list weirs that HEC-RAS raised during the run** in
  `compute_diagnostics["native_geometry_adjustments"]`.
- `SCHEMA_VERSION` is `1.46`. The versions since 0.127.0 (`1.41`) include
  `geometry_bc_line_blocks` and `hdf_bc_lines` (`1.44`), the Ras8 frames (`1.45`)
  and the plan DSS export frames (`1.46`).

- **Lost Manning's n overrides are reported for geometries with 2D structures.**
  HEC-RAS can rename land-cover classes such as `Shrub/Scrub` while it
  preprocesses geometry and drop their calibration overrides.
  `GeomPreprocessor.run_geometry_preprocessor()` did not compare the table when
  the geometry had 2D structures, so the loss was silent. It now logs a WARNING
  that names each class and column and lists them in
  `completion_contract["calibration_table"]`. These runs still succeed, with the
  status `not_qualified_for_structures`. Without structures, a lost override
  still fails the call.

- **Multi-part 2D breaklines and refinement regions can be authored** in the
  compiled geometry HDF with `GeomMesh.set_breakline_parts()` and
  `GeomMesh.replace_refinement_regions()`. The `.g##` text has no part field, so
  a later compile from text writes a single-part breakline back.
- **`GeomStorage` reads and writes the HEC-RAS 7.x `2D Locked` key** through the
  `locked` setting of `get_2d_flow_area_settings()` and
  `set_2d_flow_area_settings()`.
- **`HdfBase.compare_geometry_hdfs()` compares two compiled geometry HDFs** and
  reports the first difference.
- **`RasCmdr.compute_plan(acknowledge_bridge_reprocess=True)`** answers the
  HEC-RAS 7.0.2 bridge-reprocess notice and records the result. The default is
  unchanged.

- **Geometry and mesh fixes.**
    - A failed automatic perimeter repair in `GeomMesh.generate()` restores the
      geometry text and HDF.
    - The compiled-mesh consistency check detects changed coordinates, not only
      changed counts.
    - Preprocessing accepts a rewritten Manning's n calibration table when every
      override value is intact. A lost override still fails the call for
      geometries without 2D structures; with them, it logs a warning.
    - Classification parameters set to the unset value `-9999` save and read back.
    - HEC-RAS 5.0.3 geometry HDFs that hold both cross-section layouts are read
      instead of returning no cross sections.

- **Execution and staging fixes.**
    - The HEC-RAS version is read only from version folders, so an unrelated
      folder such as `hecras-0.2.5` is no longer taken for a release.
    - Plan `Simulation Date=` times written as `HH:MM` are accepted.
    - The HEC-RAS 2D bridge rating-curve extrapolation banner is a warning, not a
      failed run.
    - `RasApptainer` staging and SSH transfers keep file modification times.
    - `RasPreprocess.preprocess_plan()` fails promptly when the process list stays
      unreadable, and a blocked single-plan restore names the blocking processes.

### 0.127.0 — 2026-12-14

- **HEC-RAS 7.0.2 under Wine repairs missing 2D reference-line connectivity.**
  RAS Commander checks for internal-face records, asks HEC-RAS to rebuild missing
  connectivity, and retries the affected plan once after validating the repair.
  The shared Wine runtime supplies the Python.NET and RasMapper GDAL components
  needed by the precompute and executor images. The two affected Muncie plan 04
  runs under Wine reproduced the expected 289-step flow hydrographs byte for
  byte. The rebuilt precompute image handed off successfully to the native Linux
  solver for those cases, a control without reference lines, and Bald Eagle with
  a 6.6 geometry HDF.

- **`validate_unsteady_results()` no longer fails a run when no inflow
  hydrograph could be integrated.** When HEC-RAS reported boundary inflow but no
  `Boundary Location=` block held an inline series to integrate, the authored
  volume was taken as zero and a completed run failed with
  `UNSTEADY_INFLOW_MISMATCH` (relative difference 1.0, no reasons). The inflow
  reconciliation is now `not_applicable` with reason
  `UNSTEADY_INFLOW_NO_HYDROGRAPHS_INTEGRATED`, and the volume-error check still
  gates the result. Runs with integrated hydrographs are reconciled as before.
  A plan whose only inflow is a DSS-linked `Precipitation Hydrograph=` is
  already `not_applicable` since the per-boundary reconciliation; receipts
  written by older releases can still show the failure. Execution receipts now
  record `compute_diagnostics["ras_commander_version"]`, so a receipt
  identifies the release that validated it.

- **Typed getters for unsteady tolerances, iteration limits and theta.**
  `RasPlan.get_1d_unsteady_options()` returns the 1D water-surface,
  storage-area and flow tolerances, the maximum iterations, the maximum
  iterations without improvement, theta and theta warmup from a plan file.
  `RasPlan.get_1d_2d_coupling_options()` returns the 1D-2D coupling
  water-surface, flow and minimum flow tolerances and the maximum coupling
  iterations. Both return `float` or `int` values, `None` for a blank or
  absent record, and log no unknown-key warnings; before this change these
  settings were readable only as strings through `get_plan_value()`.
  `RasPlan.get_2d_flow_options()` and `HdfPlan.get_2d_flow_options()` also
  return the 2D water-surface maximum, RMS and stalling tolerances
  (`water_surface_max_tolerance`, `water_surface_rms_tolerance`,
  `water_surface_stalling_tolerance`) when the source holds them; existing
  keys are unchanged, and `set_2d_flow_options()` does not write the new
  keys. `HdfPlan.get_plan_parameters_typed()` returns the plan HDF
  `Plan Parameters` as a dict of Python values, with per-area 2D values keyed
  by area name; `get_plan_parameters()` still returns its DataFrame. The plan
  text and plan HDF values agree within float32 rounding on previously computed
  Muncie plan 03 and BaldEagleCrkMulti2D plan 03 results (32 settings compared).

- **`RasCurrency.clear_geom_hdf()` no longer deletes a geometry HDF that holds
  HDF-only data.** A `.g##.hdf` with infiltration base or region overrides or a
  pipe network has no `.g##` text source, so deleting it lost that data for good.
  The method now raises `ValueError` and leaves the file in place, naming the
  groups it found; so does a file that cannot be opened as HDF5. Pass
  `force=True` to delete anyway. `RasCurrency.get_hdf_only_geometry_groups()`
  reports the groups without deleting anything. See
  [HDF structure](../reference/hdf-structure.md).

- **`RasPlan` reads and writes the SWE-EM 2D equation set.**
  `RasPlan.set_2d_equation_set()` and `set_2d_flow_options(equation_set=...)`
  accept `"SWE-EM"` or `2` and write `UNET D2 Equation= 2`;
  `get_2d_flow_options()` returns `"SWE-EM"` for that code, and
  `HdfPlan.get_2d_flow_options()` already maps the HDF `2D Equation Set` text
  `SWE-EM` to the same name. Before this change, a plan saved with SWE-EM made
  `get_2d_flow_options()` raise `ValueError`. The code was checked by
  computing a 2D example plan with each value through `RasCmdr` on HEC-RAS 6.6
  and 7.0.2 and reading `2D Equation Set` back from the plan HDF: `0` is
  Diffusion Wave, `1` is SWE-ELM, `2` is SWE-EM. Existing names and aliases
  (`DWE`, `SWE`, `SWE-ELM`, `Shallow Water`) keep their codes. Other codes
  still raise `ValueError`. The fast-unsteady engine continues to refuse
  SWE-EM plans.

- **Non-Newtonian parameter setters report a missing block.** On a `.u##` file
  without a Non-Newtonian block, `RasUnsteady.set_non_newtonian_concentration()`,
  `_shear()`, `_herschel_bulkley()` and `_clastic()` changed nothing but logged
  success. They now log a warning. Call
  `set_non_newtonian_method(..., create_if_missing=True)` first to add the block.

- **Initial condition lines keep HEC-RAS widths and every station decimal.**
  `InitialConditions.create_ic_line()` and `write_initial_conditions()`, used by
  `RasUnsteady.set_initial_conditions()`, pad river, reach and area names to 16
  characters (they used 17) and write the station in its 8-character field
  without rounding: Muncie's 15696.24 had been written as 15696, which names a
  different station. Whole-number values and stations are written without `.0`;
  a station that does not fit in 8 characters raises `ValueError`; a string
  station is written as given, and the reader returns a station that is not a
  plain number, such as `601322.*`, as text (it raised `ValueError`). Records
  added after an unterminated last line start on their own line.
  Rewritten entries go where the first existing
  entry was, and `set_initial_flow_method()` keeps a `Use Restart=` line whose
  value already matches. Reading then writing the same entries now reproduces
  the file for BaldEagleCrkMulti2D u07 and Muncie u01.

- **`RasPlan.set_2d_flow_options()` writes every copy of a duplicated key, and
  `get_2d_flow_options()` reports the `UNET D2` keys it does not return.**
  HEC-RAS plans can hold the same key twice in one 2D section; the default
  section of BaldEagleCrkMulti2D p06 has two `UNET D2 Cores` records. The
  setter used to rewrite only the last copy, leaving a stale value in the
  other; it now rewrites every copy in each targeted section. The reader
  still returns the last copy, and it warns when copies disagree. Which copy
  HEC-RAS uses has not been tested. `UNET D2` keys outside
  `TWO_D_FLOW_AREA_OPTION_KEYS` (the iteration, turbulence and tolerance
  records HEC-RAS 6.x writes) are listed in one INFO message with their
  lines, not dropped silently. A named section now ends at the next
  `UNET D2 Name=` record, at the end of the file, or at the first `UNET D1D2`
  or `PS` record; a `UNET D2` record after that point is logged as a warning
  and no longer assigned to the last area. The return shape is unchanged.

- **HDF output names can be written exactly as given.** HEC-RAS example plan
  `BaldEagleCrkMulti2D/BaldEagleDamBrk.p06` (6.6 and 7.0 example archives)
  stores four `HDF Additional Output Variable` names in a short form:
  `Cell Invert Depth`, `Cell Flow Balance`, `Face Tangential Velocity` and
  `Face Point (Node) Velocities`. `RasPlan.set_hdf_output_variables`,
  `set_hdf_output_variable` and `add_hdf_output_variable` take a new opt-in,
  `literal=True`, that writes each name as given. It accepts catalogue labels
  and only those four short forms (`RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS`);
  any other name, or a name with leading or trailing whitespace, is refused
  before any write. A line for the same label, in
  either form, is replaced at its position, so writing p06's own names back
  leaves the plan byte-identical. Without the opt-in nothing changes: short
  forms are still rewritten as full labels with a warning. Writing a short
  name does not mean HEC-RAS will produce that output; the default full label
  is the safe choice unless an existing plan must be kept as is. A stored
  short form is recognised in every mode: disabling either spelling removes
  the line, and adding the full label replaces it instead of adding a second
  line. `literal=True` also gives the node-velocity warning.

- **Geometry authoring can remove bridges, inline structures, and 2D flow
  areas.** `GeomBridge.delete_bridges`, `GeomInlineWeir.delete_inline_structures`
  and `GeomStorage.delete_2d_flow_areas` follow
  `GeomLateral.delete_lateral_structures` and `GeomStorage.delete_storage_areas`:
  each proves the block extent from record grammar, refuses an absent or wrong
  object and any remaining geometry, plan or unsteady reference before writing,
  and returns the geometry backup. Description text is never read as records,
  and an unterminated description is refused. The geometry is rewritten with
  CRLF line endings: every other line keeps its text, but an LF or
  mixed-ending file comes back as CRLF throughout. The written file is
  compared in full with the expected result and restored from the backup on
  any difference. Inline-structure deletion removes plan breach blocks at the
  removed stations; 2D flow area deletion removes the areas' plan
  `UNET D2 Name=` option sections (refusing a section record it does not
  recognise) and, with `delete_breaklines=True`, breaklines that lie only in
  the removed areas. Edited plan files keep every byte outside the removed
  blocks.

- **Lateral, storage area and connection deletes read descriptions as text
  and check flow-file references.** `GeomLateral.delete_lateral_structures`,
  `GeomStorage.delete_storage_areas` and `GeomLateral.delete_connection` no
  longer read `BEGIN DESCRIPTION` ... `END DESCRIPTION` text as records and
  refuse an unterminated description. `delete_storage_areas` now refuses an
  unsteady `Boundary Location=`, `Initial Storage Elev=` or
  `Elev Controlled Gate Stage Diff=` record that names a removed area, and
  `delete_connection` refuses an unsteady `Boundary Location=` or plan
  `Breach Loc=` that names the connection, or a name shared by two blocks.
  Callers that relied on these records being left behind must remove them
  first. All three compare the written geometry in full with the expected
  result; `delete_connection` now keeps bytes that are not UTF-8.
  Every structure and area delete also treats the description text of the
  plan and unsteady flow files it reads as text: a note is not a reference,
  is not removed as a breach block, and is refused when unterminated.

- **Unsteady inflow reconciliation is reported per boundary and no longer
  counts uncomputable inflow as zero.** `validate_unsteady_results()` lists every
  `Boundary Location=` block in `inflow_reconciliation["boundaries"]` as
  `checked`, `not_checked` (with reasons), or `no_inflow`. Inflow it cannot
  compute (DSS series, stage-driven or groundwater boundaries, precipitation
  hydrographs, fixed start times, `Flow Hydrograph QMult=`, an active
  `Flow Hydrograph QMin=`, or a block of an unrecognized type) is not checked
  instead of being integrated as zero, which had produced a false
  `UNSTEADY_INFLOW_MISMATCH`. When other boundaries are checked, their volume
  is a lower bound on the reported inflow: the new `partial` status passes,
  and a checked volume above the reported total still fails. Inline
  `Uniform Lateral Inflow Hydrograph=` tables are now integrated, and
  `RasUnsteady.get_inline_hydrograph_boundaries()` returns them.

- **`SlurmSiteConfig` accepts absolute scheduler paths and sets placement at
  submit.** `sbatch_executable` and the other scheduler commands now accept a
  safe absolute POSIX path, such as a site `sbatch` wrapper; the client-side
  commands also accept a drive-absolute Windows path with the local transport.
  New `cluster`, `exclude`, and `nice` fields join `partition`, `account`,
  `qos`, and `time_limit` as `#SBATCH` directives in the submitted script, so
  node exclusion and priority are in force before the job can start. Existing
  submission handles remain valid.

- **A geometry HDF rebuild that drops the land-cover association now warns.**
  When a geometry is compiled headlessly after its `.g##.hdf` was deleted,
  HEC-RAS can write a new geometry HDF without `Land Cover Filename` and
  `Land Cover Layername`, and Manning's n falls back to the 2D flow area
  defaults without an error. `RasCmdr.compute_plan()`,
  `RasPreprocess.preprocess_plan()`, and native
  `GeomPreprocessor.run_geometry_preprocessor()` now record the association
  before launch (from the geometry HDF, or from the land-cover layers in the
  `.rasmap` when the geometry HDF is missing). When the file HEC-RAS leaves
  has none, they log a warning that names the geometry HDF and the layer. The
  check is recorded in `execution_details["landcover_association"]` and in the
  new `PreprocessResult.landcover_association` and
  `GeometryPreprocessResult.landcover_association` fields. Runs are not
  stopped. `HdfLandCover.capture_landcover_association()` and
  `HdfLandCover.check_landcover_association_retained()` expose the check.
  The guard reads the two attributes with h5py, releases any native HDF session
  before returning, and never raises (including in required-native mode). When
  the warning follows `compute_plan()`, re-run the affected plan after
  re-associating the layer (`force_rerun=True`): that run used the default
  Manning's n.

- **`GeomPump` reads, adds, and removes plain-text `Pump Station=` blocks.**
  `GeomPump.get_pump_stations`, `GeomPump.add_pump_station`, and
  `GeomPump.remove_pump_station` parse and author standalone 2D-to-2D,
  1D-cross-section-to-2D, 1D-to-1D, and pipe-node pump stations in `.g##`
  files, writing per-pump GIS centerlines (`Pump Station Group Pump Centerline=`)
  in HEC-RAS's 16-character fixed-width XY format and head-discharge tables
  (`Pump Station Group HQ=`) in the 8-character fixed-width format. Operations
  edit plain-text geometry only without invoking HEC-RAS or RAS Mapper; native
  preprocessing and hydraulic acceptance remain separate caller verification steps.
  Edits encode the full CRLF payload before touching the file and publish it
  atomically, use the geometry's UTF-8 or CP1252 encoding for lookup and
  serialization (field widths checked in encoded bytes), preserve a missing final
  newline, ignore `BEGIN DESCRIPTION` blocks, and reject malformed or oversized
  HQ and centerline tables before any edit. Groups returned by
  `get_pump_stations` can be passed back to `add_pump_station`; a `None` required
  endpoint raises `ValueError`. `SCHEMA_VERSION` is `1.41` for the new
  `geometry_pump_stations` contract.

- **Geometry failures under Wine report the HEC-RAS error.** When
  `RasProcess.compute_geometry()` fails under Wine on Linux, the returned error
  was the first `error:` line on stderr, which could be Wine's
  `error: XDG_RUNTIME_DIR is invalid…` notice instead of HEC-RAS's own message.
  That notice is no longer treated as a native failure line, so the HEC-RAS
  failure that follows it is reported. Success detection is unchanged.

### 0.126.0 — 2026-12-08

New features since 0.125.1. Read the preprocessing and solver wait default
change (no time limit) and the `GeomMesh.fix_bc_conflicts` refusal before
upgrading. Plans that request legacy bridge conversion now fail before launch in
non-interactive sessions.

- **`GeomMesh.fix_bc_conflicts` now refuses the global BC table layout.**
  HEC-RAS 6.x/7.x geometry HDFs store 2D BC lines in
  `Geometry/Boundary Condition Lines`, which `detect_bc_conflicts` reads.
  `fix_bc_conflicts` only reads and writes per-area
  `Geometry/2D Flow Areas/<area>/BC Lines` groups, so on those files it
  returned an empty `BCFixResult` that looked like "no conflicts". When the
  global table holds any BC line it now raises `NotImplementedError` before
  reading or writing anything, in dry-run mode too, and the file is
  unchanged. Callers that relied on the empty result must catch the error or
  use `detect_bc_conflicts`. Per-area inputs and `detect_bc_conflicts` are
  unchanged.

- **`RasUtils.relocate_project_reference` rewrites one delivered plan path.**
  On a caller-owned project copy, it changes exactly one `Plan File=` record
  (for example `Plan File=.\delivered\Model.p01`) to the canonical
  `Plan File=p01` once the plan sits beside the project. The target plan must
  match an explicit SHA-256. Every other project byte, the encoding, and each
  record terminator are preserved; the plan file is unchanged. The function
  writes a byte-exact backup, publishes atomically, and returns a hash receipt.
  It does not require an initialized project or a HEC-RAS installation.

- **`fast_hdf.packed_meshes` works without the native extension.** The h5py
  path packs the reference polygonizer's rings and is used with
  `backend="h5py"`, when the extension is absent, and in `auto` mode after a
  native failure. It returns the same buffers, byte for byte, as the native
  engine on the BaldEagleCrkMulti2D and Muncie example geometries.
  `export_pmtiles` and `export_mesh_pmtiles` still need the extension. Without
  it they now fail before packing any mesh, and the `FastHdfError` message
  names both supported routes (install the extension, or GeoParquet plus
  `ras2cng pmtiles`).
- **Native preprocessing and solver waits have no time limit by default.**
  Example models can take one to two hours to preprocess, so wall-clock
  defaults stopped valid runs. Each default below is now `None`, which means
  no time limit: the call waits until HEC-RAS signals readiness, exits, or
  reports a blocking error. An explicit positive value bounds the call exactly
  as before. `run_geometry_preprocessor`, `preprocess_plan`,
  `validate_rust_equivalence`, `BcoMonitor`, `compute_plan_linux`, and
  `preprocess_geometry_linux` reject zero, negative, and non-numeric limits
  before any work starts.
  - `GeomPreprocessor.run_geometry_preprocessor(max_wait=...)` (was 600 s);
    `compute_rust_experimental(timeout=...)` and
    `validate_rust_equivalence(timeout=...)` (were 3,600 s).
  - `RasPreprocess.preprocess_plan(max_wait=...)` (was 300 s) and
    `run_ras_geom_preprocess(timeout_sec=...)` (was 300 s).
  - `BcoMonitor.max_wait_seconds` (was 300 s).
  - `RasCmdr` asynchronous `RasUnsteady.exe` completion wait when
    `max_runtime` is omitted (was 7,200 s), reference-line native geometry
    completion (was 1,800 s), `compute_plan_linux(timeout_sec=...)` (was
    14,400 s), and `preprocess_geometry_linux(timeout_sec=...)` (was 7,200 s).
  - `RasProcess.compute_geometry(timeout=...)` (was 1,800 s) and the native
    RASMapper property-table worker behind `RasMap.recompute_property_tables`
    (was 1,800 s).
  - `GeomMeshEngine.build_mesh(timeout=...)` and
    `RasEngineQualification.validate_mesh(timeout=...)` (were 3,600 s), and
    `RasBreakout2D.prepare_cloned_geometry(timeout=...)` preprocessing (was
    600 s).
  - Waits without a time limit end on evidence instead of a clock. The
    `RasPreprocess` BCO handoff wait fails when the launcher exited and no
    launch-owned `Ras.exe`, `CompletePreProcess` writer, or solver remains
    for the writer quiescence window, or after 50 consecutive process
    inventory failures. Either failure ends exactly the launch-owned
    HEC-RAS processes; when their shutdown cannot be proved, the error says
    `PREPROCESS_SHUTDOWN_UNCONFIRMED` and the new
    `PreprocessResult.shutdown_confirmed` field is `False`. An orphaned
    solver keeps the wait alive until it exits. The `RasCmdr` asynchronous `RasUnsteady.exe` wait raises
    `ASYNC_SOLVER_SUPERVISION_FAILED` after 12 consecutive inspection
    failures while the `.tmp.hdf` remains. When a run cannot confirm that
    its solver stopped, `compute_test_mode` and `compute_parallel` keep
    that folder, mark it `worker_folder_unsafe`, publish nothing from it,
    and run no further plans in it (`worker_reuse_blocked`). `GeomPreprocessor` stops waiting
    when a preprocessing child fails and ends the remaining owned children.
    The RASMapper property-table worker sends output to files rather than
    pipes and suppresses Windows crash dialogs, so a crashed worker exits
    and fails the call.
  - `validate_rust_equivalence(timeout=...)` now also bounds the native pipe
    network rebuild.
- **Plans that request legacy bridge conversion are refused in
  non-interactive sessions.** HEC-RAS 7 shows a modal notice for
  `UNET Convert EG Bridges= 1` (runtime conversion of energy-method bridges,
  which HEC-RAS 7 discontinued). In Windows session 0 or a window station
  without an interactive desktop, nobody can answer it and `Ras.exe` waits
  indefinitely. `RasCmdr.compute_plan` and `RasPreprocess.preprocess_plan`
  now fail before launch with `LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE` for
  HEC-RAS 7 or an unresolved version. The plan is never edited; setting the
  flag to 0 in a copy is a modeling decision. `preprocess_plan` also fails
  with `OWNED_MODAL_DIALOG_BLOCKING` when an owned dialog survives three
  consecutive watchdog dismissal scans (`DialogWatchdog.blocking_dialogs()`).

- **2D reference lines run in HEC-RAS 7.0.1 and 7.0.2.** When a 7.0.x plan
  computation imports new or changed 2D reference lines, including 6.x
  reference-line tables upgraded during the run, HEC-RAS can write
  `Geometry/Reference Lines/Internal Cells` without `Internal Faces`
  (observed for projects on a mapped network drive, not on a local disk).
  The solver then
  stops in `READ_UN_HDF_REF_PROF2` before the first time step.
  `RasCmdr.compute_plan` now recognizes that failure and asks HEC-RAS to
  complete the geometry HDF through `RasProcess.compute_geometry`. It confirms
  that `Internal Faces` exists, then relaunches the plan once.
  `execution_details["reference_line_connectivity"]` records the native
  completion and the relaunch.
  On a mapped drive HEC-RAS 7.0.2 can also fail to create the geometry HDF
  (`H5Fcreate` `Permission denied` in the captured console output) and stop
  with the same message. `compute_plan` then relaunches once so HEC-RAS
  creates the file, and checks that it holds `Internal Faces`. When recovery
  fails, `failure_detail` asks the user to run from a local NTFS folder. A
  missing optional dependency of `RasProcess` now yields a failed result
  instead of an exception from `compute_plan`. The new
  `GeomReferenceFeatures.get_reference_line_connectivity` and
  `complete_reference_line_connectivity` methods check or prepare a geometry
  HDF. See [2D profiles and reference locations](../user-guide/2d-profile-and-reference-workflows.md#hec-ras-701-and-702-reference-line-face-connectivity).
- **`ras-commander-fast-mesh` 0.1.1 is published on PyPI and crates.io (`FAST_MESH_PUBLISHED = True`), and `GeomMeshEngine.build_mesh` adds `threads=`.**
  `pip install "ras-commander[fast-mesh]"` (and the `full` and `all` extras) now installs
  `ras-commander-fast-mesh>=0.1.1,<0.2` on Windows x64 and Linux x86_64
  (`manylinux_2_28_x86_64`, glibc 2.28+) wheels. macOS and non-x86_64 hosts are skipped by
  the environment marker (Linux x86_64 hosts with musl or glibc older than 2.28 still match
  the marker; pass `--only-binary :all:` or omit `fast-mesh` there). From `0.1.1`,
  `fast-mesh` defaults to `min(4, logical CPUs)` when `FAST_MESH_THREADS` is unset;
  `GeomMeshEngine.build_mesh(..., threads=N)` overrides `FAST_MESH_THREADS` for the
  fast-mesh subprocess only without mutating `os.environ`. Install hints,
  gap-report repository metadata (`REPOSITORY_STATUS`), and the
  [Mesh engine](../native-mesh-engine.md) documentation now point to the
  public repository
  ([gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh)),
  [PyPI](https://pypi.org/project/ras-commander-fast-mesh/), and
  [crates.io](https://crates.io/crates/ras-commander-fast-mesh). Native HEC-RAS
  (`engine="native"`) remains the default mesh engine.
- **`RasTauDem` and `RasTerrain` import on the core install.** On
  `pip install ras-commander` without extras, `from ras_commander.terrain
  import RasTauDem` raised `ModuleNotFoundError: No module named 'psutil'`
  ([#942](https://github.com/gpt-cmdr/ras-commander/issues/942)).
  `ras_commander.RasterPerformance` now imports psutil on first use, so
  `ras_commander.terrain`, `RasTauDem` and the raster option and result types
  load without it. `get_system_memory_snapshot()` and `ProcessTreeProfiler`
  still need psutil; without it they raise `OptionalDependencyError` (an
  `ImportError`) that names `pip install "ras-commander[compute]"`.

- **Session 0 launches without a dialog watchdog warn, and the watchdog can be
  required.** `RasCmdr.compute_plan()`, `RasPreprocess.preprocess_plan()`, and
  native `GeomPreprocessor.run_geometry_preprocessor()` log a warning before
  they launch HEC-RAS in Windows session 0 without an active dialog watchdog.
  `compute_plan()` previously warned for every session 0 launch. Each method
  adds `require_dialog_watchdog` (default `False`). With `True`, the call raises
  `RuntimeError` before launch when the watchdog is disabled or cannot start
  (for example, without pywin32). `preprocess_plan()` starts its one owned
  watchdog, including the `acknowledge_bridge_reprocess` handling, just before
  launch and stops it on every exit path. `compute_plan(engine="rust")` passes
  the option to its native preprocessing.
- **Also in this release:**
  - Geometry authoring: `GeomLateral.delete_lateral_structures` and
    `GeomStorage.delete_storage_areas` (#972); `GeomLandCover.remove_mannings_region`
    (#964); `GeomMesh` seed-only computation point repair (#960), a configurable
    midpoint repair budget (#852), selected-area breakline audits with opt-in
    boundary SA/2D connections (#882), and an opt-in warn-only pre-mesh
    containment policy (#892).
  - Results and HDF readers: `HdfResultsPlan.get_observed_timeseries`,
    `HdfResultsPlan.get_steady_cross_section_results`, and
    `HdfBndry.get_initial_condition_points` (#800); a mapping-only plan HDF cut
    to an exact subset of parent cells, `HdfResultsMesh.write_cell_subset` (#637).
  - Execution: `RasUnsteady.stage_restart_file` stages a restart file inside the
    project (#968); preflight of HEC-RAS input paths and strict pre-solve capture
    (#976); an experimental Windows preprocessing stop at solver creation,
    `preprocess_plan(pre_solve_stop="solver_create")` (#985, #991); recognition
    of unsteady warm-up termination (#984) and exact Mapper-bound preprocessing
    processes (#810); 1D/2D flow residuals classified as warnings (#974);
    `Complete Geometry=False` and `PROGRESS=-100` after CompleteGeometry rejected
    (#981); inflow reconciliation skipped for Precipitation Hydrograph boundaries
    (#936).
  - Fixes: GEOM/FILE DESCRIPTION blocks preserved when cloning geometry and
    unsteady files (#962); HDF seed tables replaced on mesh regeneration with
    native area names kept (#886); 1D storage areas with leftover points no
    longer treated as 2D areas (#890); zero-length replacement breaklines
    rejected (#610) and native 1-point breaklines accepted (#893); a warning
    when perimeter holes are dropped (#978); HEC-owned `Projection` attributes,
    empty `Faces Perimeter Values`, and 1-ULP center rounding accepted in the
    preprocess contract (#891, #881, #879); Multiple Opening bridge coefficient
    sets read (#894); empty Manning calibration skeleton expansion allowed
    (#825); RASMapperLib sidecar and association calls isolated from h5py's
    HDF5 (#965) and the GDAL/PROJ environment restored after RasMapperLib loads
    (#992); atomic `RasExamples` archive downloads (#934); a warning when a
    folder contains multiple HEC-RAS projects (#977); Wine preprocessing runs
    offline (#759); the Alabama BLE FeatureServer renumbering followed (#693).

### 0.125.1 — 2026-12-03

- **taudem-fast now installs with ras-commander.** On Windows x64 and Linux
  x86_64, `pip install ras-commander` installs the
  [`taudem-fast`](https://pypi.org/project/taudem-fast/) package
  (`taudem-fast>=0.1.1,<0.2`), which carries the release executable, so
  `RasTauDem`'s default `engine="auto"` runs on taudem-fast with no download or
  `PATH` setup. `RasTauDem` finds it after `taudem_fast_path` and
  `TAUDEM_FAST_EXE` and before `PATH`, from the package's install record
  (`importlib.metadata`); the GPL package is never imported, and the executable
  only runs as a separate process. `get_taudem_info()["taudem_fast_source"]` is
  `"taudem-fast package"` when it is used. Other platforms are unchanged.
### 0.125.0 — 2026-12-03

One default change: `RasTauDem` runs the TauDEM tools on taudem-fast when it is
installed, and `engine="taudem"` restores C++ TauDEM. `java` remains the default
DSS backend. Read the `boundaries_df` column correction before upgrading.

- **`RasTauDem` runs on taudem-fast by default when it is installed.**
  `get_taudem_info()` and `delineate()` take `engine="auto"` (the default, or the
  `TAUDEM_ENGINE` environment variable), `"taudem-fast"` or `"taudem"`, and
  `taudem_fast_path`. `"auto"` runs PitRemove, D8FlowDir, AreaD8, Threshold and
  StreamNet on [taudem-fast](https://github.com/gpt-cmdr/TauDEM-fast), a Rust
  port found through `taudem_fast_path`, `TAUDEM_FAST_EXE` or `PATH`. Without it,
  they run on C++ TauDEM as before. taudem-fast needs no MPI. Its StreamNet
  emulates `num_processes` ranks, so link numbers match a C++ run under
  `mpiexec -n num_processes`. `TauDemDelineation` records `engine` and
  `tool_engines`, and `taudem.log` names the engine. On the Logan test DEM, the
  two engines wrote identical rasters and the same links, topology and
  catchments. `get_taudem_info()["executables"]` now maps each tool to the
  executable that runs it, and `cpp_executables` lists the C++ tools found.
  Pass `engine="taudem"` to keep the previous behavior.
- **Geometry associations can set % Impervious.**
  `RasMap.set_geometry_association()` and
  `GeomMesh.set_geometry_association()` accept `percent_impervious_hdf_path`,
  a land-cover HDF whose `Percent Impervious` variable supplies the class
  values (it can be the Manning's n land cover). RasMapperLib's
  `SetGeometryAssociationCommand` has no slot for it in HEC-RAS 6.6 through
  7.0.2, so the API sets the native `RASGeometry.PercentImperviousLayer`
  property in the isolated RASMapper worker, checks the `/Geometry` extents
  before any association is written, and reads the attributes back.
  `get_geometry_association()` reports
  `percent_impervious_hdf_path`, `percent_impervious_layer_name` and both
  dates. With HEC-RAS 6.6 on the Muncie example, geometry preprocessing then
  wrote the per-cell `Percent Impervious` dataset with each cell's class
  value.
- **Geometry associations can clear % Impervious.**
  `RasMap.clear_geometry_percent_impervious()` removes the % Impervious
  association from an independent copy of a compiled geometry HDF and returns
  the removed attributes by HDF group in `before`. It uses the same
  `percent_impervious_hdf_path` association entry as the setter, so
  `get_geometry_association()` reports no % Impervious path afterward. The
  Manning's n association, the shared land-cover file and its `.rasmap`
  registration are unchanged. `RasMap.clear_geometry_infiltration()` shares the
  same backup, byte rollback and verification, and now also removes the
  association attributes stored on the compiled `Infiltration` group of each
  2D flow area. Rebuild the native property tables after either clear.
- **The native mapping engine requirement is now ras-commander-fast-map
  0.23.x.** `pip install ras-commander[fast-map]` (and the `fim` extra)
  installs `ras-commander-fast-map>=0.23.0,<0.24` on Windows x64 and Linux
  x86_64. Fast-Map 0.23.0 advertises stored-map composition
  `rasmapper-stored-map-composition/2`, which clamps the 8-connected
  neighbourhood at the outer bounds of the union grid for the 7.0.1 rule
  family; `RasFim.build_effective_terrain(basis="stored_map")` accepts it for
  multi-source terrains (and still accepts `/1` from older engines), and the
  receipt's new `composition_rule_id` names the rule applied (`None` for a
  single source or the export basis). Schema-1 terrain values can change
  with this engine for the 6.6 single-source, factor-1 full export and for
  the 7.0.1 aligned multi-source stored-map terrain; see the
  [Fast-Map changelog](https://github.com/gpt-cmdr/ras-commander-fast-map/blob/main/CHANGELOG.md).
  The mapping and terrain test suites pass against the published 0.23.0
  wheel.
- **Experimental fast-mesh engine, opt-in per project after qualification.**
  `GeomMeshEngine.build_mesh(engine=...)` writes a meshed project copy. It runs HEC-RAS
  (`"native"`, the default), the experimental Rust engine `ras-commander-fast-mesh`
  (`"fast-mesh"`, explicit opt-in, with `profile` and `repair`), or `"auto"`. `"auto"`
  uses fast-mesh only when the project holds a valid approval. fast-mesh is
  independent of HEC and is not official HEC software.
  `RasEngineQualification.validate_mesh()` builds the HEC-RAS 7.0.1 mesh and the
  fast-mesh mesh on staged copies and compares the 15 per-area mesh tables byte for
  byte. It also checks the run manifest and confirms the source is unchanged.
  `approve()` saves `<project>/.ras-commander/engine_approvals.json`, which is bound to
  SHA-256 fingerprints of the geometry text, the geometry HDF and the `.prj`, and to
  the engine version, commit and executable digest. Approvals belong to one `.prj`, and
  `hec701-exact` qualifies only against a HEC-RAS 7.0.1 reference. `status()`, `list_approvals()` and `revoke()` manage approvals.
  `write_gap_report()` writes an issue-ready markdown and JSON bundle with no project
  data unless the user opts in. It never posts. Run the validation on your project
  before relying on fast-mesh, and file an issue or PR for any gap. Muncie g02 and
  BaldEagleCrkMulti2D g10 validate 15/15 against HEC-RAS 7.0.1 with fast-mesh
  0.1.0-rc.1. An engine registry (`EngineSpec`, `register_engine`) generalizes
  approvals to later engines. fast-hdf, fast-map and fast-dss keep their current
  default behavior. The new `fast-mesh` extra (`ras-commander-fast-mesh>=0.1,<0.2`)
  is pending PyPI publication and stays out of `full` and `all` until then.
  `SCHEMA_VERSION` 1.37 adds the `engine_mesh_qualification`, `engine_approvals` and
  `engine_registry` frames. See
  [Experimental mesh engine](../native-mesh-engine.md).
- **`GeomBridge` writes the low-flow method code that HEC-RAS reads.** The
  selector in `BR Coef=` field 11 is now 0 = `highest_energy`, 1 = `energy`,
  2 = `yarnell`, 3 = `wspro` and 6 = `momentum`. Before,
  `set_hydraulic_methods(low_flow_method="momentum")` wrote 1, which HEC-RAS
  7.0.2 computes as energy, so a momentum request silently ran energy; and
  `"energy"` wrote 0, which keeps the highest energy answer. Native 7.0.2 runs
  on Bridge Hydraulics (Kentwood 5.4) store momentum only for code 6, and
  HEC-saved examples use 2 for Yarnell (SIAM `hick85`) and 3 for WSPRO
  (Example 13 `BOGCHIT`). `get_hydraulic_methods()` decodes with the same
  table, so geometries that store 1 now read as `energy` instead of
  `momentum`. Other codes read as `low_flow_method=None` with the integer kept
  in `low_flow_method_code` and are preserved on write. Notebook 208 was rerun
  with the corrected codes and its outputs are refreshed; outputs committed
  before this release are historical, and their Momentum scenario ran energy.
- **HEC-RAS data errors are reported.** When HEC-RAS rejects the model data it
  writes `<project>.p##.data_errors.txt` in the project folder and nothing else
  says why. `GeomPreprocessor.run_geometry_preprocessor()` now reads a report
  written by the run: its entries, each prefixed with the location, lead the
  error (`HEC_RAS_DATA_ERRORS: ...`), set `first_error_line`, are logged at
  ERROR and are kept in the new `data_errors` and `data_errors_path` result
  fields. Before, a bridge with `BC Use User HTab Curves= -1` and no user curve
  (Bridge Hydraulics, HEC-RAS 7.0.2) reported only
  `GEOMETRY_PRODUCTS_INCOMPLETE`. `RasCmdr.compute_plan()` adds the entries to
  `execution_details["data_errors"]` and `failure_detail`, and a run that
  produces such a report now fails with `failure_stage="hec_ras_data_errors"`:
  with the default `verify=False` it used to return an unverified success
  although HEC-RAS wrote no results. Only a report the run wrote counts: the
  report's identity (mtime, size, SHA-256) is recorded before launch, so a
  report left by a previous attempt seconds earlier no longer fails a retry.
- **`compute_plan()` fails a run HEC-RAS terminated early.** When an unsteady
  run goes unstable, HEC-RAS 7.0.2 writes `Pipe Flow Solution went unstable in
  system: ...` and `Unsteady Flow Simulation Terminated`, still writes a plan
  HDF whose footer has `Complete Process`, and exits 0, so the default
  `verify=False` returned `SUCCESS (unverified)`. Those records in compute
  messages the run wrote now fail it with
  `failure_stage="hec_ras_simulation_terminated"`; they are kept in
  `execution_details["terminal_messages"]` and `failure_detail` and logged at
  ERROR. A plan HDF that cannot be read no longer hides these records in the
  run's `.computeMsgs.txt` or `.comp_msgs.txt`. Verified with a native 7.0.2
  run of a Davis storm-system plan that went unstable at node N12-DMH010.
  When the incomplete-plan-HDF check also fails such a run, HEC-RAS's own
  diagnosis (`hec_ras_data_errors`, then `hec_ras_simulation_terminated`)
  becomes `failure_stage`, and the generic stage is kept in
  `execution_details["superseded_failure_stage"]`.
- **Geometry preprocessing always restores the plan's run flags.** When
  restoring the HEC-RAS 7.0.2 project plan list failed,
  `run_geometry_preprocessor(geometry_only=True)` skipped the plan restore and
  left `Run HTab`/`Run UNet` changed. The plan is now restored in its own
  cleanup step and both failures are reported together. While HEC-RAS engines
  still use the project the plan is not written and the error names
  `GEOMETRY_PLAN_RESTORE_DEFERRED`. The original plan is first saved in
  `<plan>.geompre-backup`, which a deferred or failed restore keeps
  (`completion_contract["plan_backup_path"]`). The next geometry preprocessor
  run of the plan restores from it while the plan is unchanged since; if the
  plan was edited, the backup is renamed with a `.stale-<time>` suffix and the
  edited plan is kept.
- **`DialogWatchdog(owned_only=True)` checks process identity, not just PID.**
  Each owned process is stored with its creation time, entries whose process
  exited or whose PID now names another process are dropped, and the identity
  is checked again before a dialog is dismissed. Before, a descendant PID was
  kept forever, so a PID Windows reused could let another session's dialog be
  dismissed.
- **`DialogWatchdog(owned_only=True)` fails closed on unknown identities and
  follows children past an exited launcher.** A registered PID whose creation
  time cannot be read is no longer trusted, and each discovered descendant's
  children are found from it even after its parent exits. Before, such a PID
  authorised dismissal for whatever process later received it, and a solver
  started after its launcher exited was never watched, so its dialog could
  hang the run.
- **Cross-section HTAB authoring writes the record HEC-RAS reads.**
  `GeomCrossSection.set_xs_htab_params()`, `set_all_xs_htab_params()` and
  `optimize_xs_htab_from_results()` now write the native
  `XS HTab Starting El and Incr=start,increment, count` record after
  `XS Rating Curve=`. When a section had no native record they used to insert
  separate `HTAB Starting El and Incr=` and `HTAB Number of Points=` lines,
  which are not HEC-RAS keys: HEC-RAS 7.0.2 ignored them and used its defaults
  (start = invert + 0.5, increment 1, count 20 on JunctionHydraulics g03). Those
  legacy lines are migrated and removed on the next write, the start elevation
  is no longer rounded to 0.1, and a new record must have all three values
  (otherwise `ValueError`). `get_xs_htab_params()` scans the whole section and
  reports `record_format` (`"native"` or `"legacy"`). A new record goes after
  the whole `XS Rating Curve=` block, including the data rows of a nonzero
  count, and on its own line when the file's last line has no line ending.
  Text inside `BEGIN DESCRIPTION:`/`END DESCRIPTION:` is never read or removed
  as a record and no longer ends the section, even when it starts with
  `River Reach=`. Numbers are written exactly as validated: six decimals when
  they reproduce the value, else up to ten, else the shortest exact decimal
  digits. A small positive increment is no longer written as `0`; one that
  rounds to `0` at ten decimals raises `ValueError`.
- **`GeomBridge.set_htab()` no longer switches on user-entered curves.**
  `use_user_curves` now defaults to `None` (unchanged). Curve-point counts go to
  the native `BC HTab FreeFlow Pts=`, `BC HTab Sub Flow Curves=` and
  `BC HTab Sub Flow Pts=` records instead of the user-curve records, records not
  named in the call are kept instead of being dropped, and records follow
  HEC-RAS's order. Before, a call such as `set_htab(..., max_flow=60000)` wrote
  `BC Use User HTab Curves= -1` and removed `HWMax`/`TWMax`; HEC-RAS 7.0.2
  rejected the plan ("user defined internal boundary curves are selected but
  there are less than 2 points in the freeflow curve"). `use_user_curves=-1`
  without a user curve of at least two points (a count of two or more and its
  data rows) now raises `ValueError`. Blocks
  written by earlier releases (with the non-native
  `BC User HTab Pts/SubCrv(D)=`, or only `BC Use User HTab Curves= -1` and a
  `BC User HTab FreeFlow(D)=` count with no curve rows) are migrated on the
  next write; a user curve with data rows is kept, with its flag, even when a
  leftover `BC User HTab Pts/SubCrv(D)=` record is present. With `validate=True`,
  values not supplied (for example in `set_htab(..., use_user_curves=0)`) are
  validated with the geometry's current HTab limits instead of being reported
  missing.
  `get_htab()`/`get_htab_dict()` report the native counts and, separately,
  `user_free_flow_points` and `user_submerged_curves`.
  `set_all_structures_htab()` and the structure HTab optimizer follow the same
  rules.
- **Culvert `Chart #` and `Scale#` are reported as `ChartID` and `ScaleID`.**
  `GeomCulvert.get_culverts()`/`get_all()` labelled record fields 7 and 8
  `InletType` and `OutletType`. Those names remain as deprecated duplicate
  columns; authoring with only the old names works with a `DeprecationWarning`,
  and different values under both names raise `ValueError`.
  `set_culvert(..., culvert_index=0, ChartID=9, ScaleID=2)` now updates an
  existing culvert: the read-back record's deprecated duplicates are dropped
  before the update is merged, so only a conflict in the caller's own update
  is refused.
- **`geometry_only=True` preprocesses only the requested plan on HEC-RAS
  7.0.2.** `GeomPreprocessor.run_geometry_preprocessor()` now exposes only the
  selected plan to the 7.0.2 launch, as `RasCmdr.compute_plan()` already did.
  Before, a geometry-only request for JunctionHydraulics plan 04 also
  preprocessed and ran plans 01, 02 and 03.
- **Dialog watchdogs act only on processes the call started.**
  `DialogWatchdog(owned_only=True)` watches the registered processes and their
  RAS descendants only. `RasCmdr.compute_plan()` and the geometry preprocessor
  use it, so they can no longer dismiss dialogs of HEC-RAS runs other sessions
  started. The default for other callers is unchanged.
- **`GeomBridge.get_deck()` reads decks with a blank low chord.** A
  culvert-only deck (Culvert Hydraulics, RS 5.4) stores its low chord as a line
  of spaces; the reader used to fail with "Expected 6 fixed-width values,
  found 0". Blank fields now read as NaN and are written back as blanks.
- **The geometry-preprocessing completion check matches native structure
  products.** It now counts lateral structures (type 6 sections), which it
  missed (Dam Breaching g03: 10 expected, 19 native), and requires
  `Structures/Property Tables` only when the geometry has bridges or culverts;
  HEC-RAS 7.0.2 builds none for inline, lateral or connection structures.
- **`RasCmdr.compute_plan()` warns when it launches from Windows session 0.**
  Services, SSH sessions, and non-interactive scheduled tasks run in session 0,
  where HEC-RAS can stop at a modal dialog that cannot be dismissed. The
  warning names the cause and recommends an interactive session or
  `max_runtime`. The launch itself is unchanged.
- **1D geometry authoring: vertical faces, new ineffective records, reaches
  and junctions.**
    - `GeomCrossSection.set_station_elevation()` accepts two consecutive points
      at one station, which is how HEC-RAS represents a vertical face, and writes
      them in the order given. A decreasing station or a third point at one
      station raises `ValueError` before the file changes. **Behavior change:**
      input is no longer re-sorted, so out-of-order stations that were silently
      sorted before now raise.
    - `GeomCrossSection.set_ineffective_flow()` creates a `#XS Ineff=` record
      on a cross section that has none (normal or blocked mode), in the layout
      and position HEC-RAS writes. Ineffective values now use the shortest text
      that fits each 8-character field (`210`, `952.5518`) instead of two fixed
      decimals, which previously rounded values such as `952.5518` to `952.55`.
      Header rewrites use the native `#XS Ineff= 2 , 0` spacing.
    - New `GeomNetwork` class: `add_reach()` writes a `River Reach=` block with
      its centerline and cross sections (`build_cross_section()` results or
      native node blocks), `add_junction()` writes a `Junct Name=` confluence or
      flow split, and `get_junctions()` reads junctions (schema
      `geometry_junctions`; `SCHEMA_VERSION` 1.36).
    - Removing a native record, reach or junction from the `JunctionHydraulics`
      (6.30) and Example 24 (6.50) geometries and re-adding it through these
      methods reproduces the file byte for byte. HEC-RAS 7.0.2 preprocessed the
      authored geometry without errors and ran the unsteady plan to completion.
- **Column correction: `boundaries_df` location columns now match the
  `Boundary Location=` fields (#911).** Code that read the shifted columns must
  change. Through 0.124.0, 1D rows put the reach in `river_station`, the river
  station in `storage_area_name`, and field 4 in `pump_station_name`, so a
  storage-area boundary never filled `storage_area_name`. Each column now holds
  its documented field:

  | Column | Field | Content |
  |---|---|---|
  | `river` (new) | 1 | River |
  | `reach` (new) | 2 | Reach |
  | `river_station` | 3 | River station (was the reach) |
  | `downstream_river_station` (new) | 4 | Downstream river station of uniform lateral inflow and groundwater interflow BCs |
  | `structure_name` (new) | 5 | Structure or SA/2D connection of gate and rule BCs |
  | `storage_area_name` | 6 | Storage area or 2D flow area (was the river station) |
  | `pump_station_name` | 7 | Pump station (was field 4) |
  | `area_2d` | 6 | Unchanged; same value as `storage_area_name` |
  | `bc_line_name` | 8 | Unchanged |

  `river_reach_name` still holds the river and is kept as an alias of `river`.
  To migrate, replace `reach=row['river_station']` with `reach=row['reach']`
  and `station=row['storage_area_name']` with `station=row['river_station']`.
  Notebooks 312 and 320 are updated. `RasMonteCarlo` boundary-name matching
  now checks `river` and `reach` against `boundaries_df`, as it already did
  against the unsteady file. `schemas.SCHEMA_VERSION` is now 1.35.
- **`RasPlan` sets the 1D unsteady method and the computation reproducibility
  mode.** `set_1d_methodology()` writes `UNET 1D Methodology=Finite Difference`
  or `Finite Volume`. `set_computation_reproducibility_mode()` writes
  `Computation Reproducibility Mode=0`, `1` or `2` (Hydraulics Accurate, More
  Reproducible, Most Reproducible). Both replace existing lines or insert one in
  the plan's default scope.
- **`RasExamples` downloads the HEC-RAS 7.0.2 example projects.**
  `get_example_projects("7.0.2")` fetches `Example_Projects_7_0_2.zip`
  (hec-downloads release 1.0.48). That archive wraps its categories in a
  `7.0.2 Examples/` folder, which the index and `extract_project()` now skip.
  The default version stays 7.0.
- **`RasCmdr.compute_plan()` reports data errors first and fails a run that
  writes no result.** After a zero exit, a data-errors report the run wrote is
  now checked before the plan HDF completion evidence, so a rejected run is
  reported once, with `failure_stage="hec_ras_data_errors"`, instead of as an
  unchanged or incomplete plan HDF. Example: a 1D plan switched to the finite
  volume method whose upstream flow hydrograph has no energy slope (HEC-RAS
  7.0.2). The data-errors parser now also reads that report's message, which
  is indented under its location without a leading dash. With
  `verify=False`, a zero exit that leaves no result file fails with
  `failure_stage="result_missing"`. Both failures call
  `on_exec_complete(..., False, ...)`, and a data-errors failure with
  `verify=True` also calls `on_verify_result(..., False)`.
- **Experimental: choose the geometry-preprocessing engine.**
  `GeomPreprocessor.run_geometry_preprocessor(engine=...)` and
  `RasCmdr.compute_plan(preprocess_engine=...)` take `"native"` (the default;
  behaviour unchanged), `"rust"` or `"auto"`, with `rust_engine_path=` for the
  `ras-preprocess` executable. `"rust"` writes the engine's tables into the
  project's HEC-RAS 7.0.2 geometry HDF and, in `compute_plan()`, runs the plan
  with `Run HTab= 0` and `UNET Use Existing IB Tables=-1` (restored afterwards)
  so HEC-RAS uses those tables; a run in which HEC-RAS changed a Rust-written
  dataset fails with `failure_stage="rust_preprocess_tables_recomputed"`. A
  refused component (bridges, culverts, inline structures, SA/2D connections
  and the rest of the engine's refusal list), a geometry or runtime other than
  HEC-RAS 7.0.2, a missing, incomplete or stale geometry HDF, or a missing
  engine stops `"rust"` with the reason and the refused components
  (`RustPreprocessRefusedError` from `run_geometry_preprocessor()`,
  `failure_stage="rust_preprocess"` from `compute_plan()`). `"auto"` falls back
  to native preprocessing in those cases, and only when the geometry HDF is
  unchanged, so one geometry never mixes engine outputs. The engine used, the
  fallback reason and the refused components are in
  `GeometryPreprocessResult.preprocess_engine` and
  `execution_details["preprocess_engine"]`, and are logged at INFO. The engine
  is found from `rust_engine_path`, then the new
  `RAS_COMMANDER_PREPROCESS_ENGINE` variable (the earlier
  `RAS_COMMANDER_PREPROCESS_EXE` is still read after it), then `PATH`; an
  entry-point group, `ras_commander.engines`, is reserved for a future
  `ras-commander[engines]` extra. Experimental, not for regulatory use. See
  [Select the engine](../user-guide/experimental-rust-geometry-preprocessing.md#select-the-engine-for-preprocessing-and-plan-runs).
- **Experimental: Rust 2D geometry preprocessing and an equivalence harness.**
  `GeomPreprocessor.validate_rust_equivalence()` runs native HEC-RAS 7.0.1
  preprocessing (`RasMap.recompute_property_tables`) and the external
  `ras-preprocess` engine on separate copies of a project. It compares every
  dataset of every 2D flow area and reports the verdict (`equivalent`,
  `not equivalent` or `refused`), per-dataset differences with the differing
  cell and face IDs, and labels for known native defects (D-4, D-5, L-1, N-1,
  N-2). Evidence is written as JSON and markdown. Stored products are
  overwritten with NaN before each side runs, so the engine provably reads none
  of them and a native area that RAS Mapper skips while reporting success fails
  loudly. `GeomPreprocessor.compute_rust_experimental()` writes the engine's
  products into a copy of a 7.0.1 geometry HDF through a validated, backed-up
  write-back, with engine version, SHA-256 and options as provenance. The engine
  is not distributed; pass `engine_exe` or set `RAS_COMMANDER_PREPROCESS_ENGINE`.
  Both methods emit `ExperimentalWarning`, and neither replaces native
  preprocessing: qualify the engine on your own model first. On
  BaldEagleCrkMulti2D g09 and on Muncie g02 with a polygon terrain modification,
  every product was bitwise equal to native; a rotated-ellipse modification was
  refused with the layer named. Native HEC-RAS output is the default, so a
  qualified model gets the tables the harness proved. With
  `restamp_currency=True` (the default), the write-back sets
  `Property Tables Last Computed` as native HEC-RAS 7.0.1 does: local time,
  `DDMONYYYY HH:MM:SS`, in the existing attribute's stored type. The choice and
  the stamps are recorded in `result.currency`. `Property Tables LC Hash`, the
  only other attribute native recomputation changes, cannot be reproduced
  exactly. It is kept from the source with an `ExperimentalWarning`. On Muncie
  and Bald Eagle, RAS Mapper and a `RasCmdr.compute_plan()` run both reported
  the Rust tables as current. The harness report lists Infiltration and
  Percent Impervious datasets that are present but not compared: the engine's
  `--compare` covers Stage 2 only through cell Manning's n until its
  workstream P lands. Comparison against the plan-compute preprocessor is out
  of scope here. See
  [Experimental Rust geometry preprocessing](../user-guide/experimental-rust-geometry-preprocessing.md).
  HEC-RAS 7.0.2: geometry labeled 7.0.1 or 7.0.2 is accepted, and any other
  label now runs with a warning; `require_supported_version=True` refuses it
  (`allow_file_version_mismatch` is deprecated). The harness's native side
  defaults to the newest checked HEC-RAS installed (7.0.2, else 7.0.1). Engine
  notices are passed through as `notices` and logged once. Against native
  7.0.1, differences from defect V-1 (line terrain modifications grouped by
  `System Name`, fixed in 7.0.2) are reported as expected differences, located
  to the affected faces, separate from real mismatches. With engine `45a5804`
  or later, `correct_rotated_ellipse_crossings=True` opts in to the engine's
  correction of defect W-1 (rotated ellipses); corrected output is listed in
  `result.corrections` and marked with the root attribute
  `ras-commander Corrections`, and the harness reports the correction's effect
  separately while still comparing the uncorrected output. With engine
  `511fcb9` or later, `correct_composite_mask=True` (defect D-4, Composite LC)
  and `correct_face_mann_overrides=True` (defect D-5, Multiple Face Mann n)
  opt in the same way; their records name the 2D `areas` they changed, and
  `hecras_workers` states the RAS Mapper worker count (1 to 4, default 1)
  whose D-4 result is reproduced, with the notice
  `hecras-composite-mask-worker-dependent` on Composite LC areas. RAS Commander
  now passes each correction as its own engine flag instead of `--mode`.
  `native_compatible` is deprecated (`DeprecationWarning`): `False` still means
  both Stage 2 corrections and `units="root"`. See
  [HEC-RAS version compatibility](../user-guide/experimental-rust-geometry-preprocessing.md#hec-ras-version-compatibility).
  With the integrated engine (`feat/integration-1d-pipes`, 2026-12-01), the
  experimental API also covers storage areas, lateral structures and SA/SA
  connections in 1D-only HEC-RAS 7.0.2 geometry: the compiled solver
  connectivity (`Geometry/GeomPreprocess`) and `Polygon Area` are written
  through the engine's 1D writer, and the harness removes the stored
  connectivity on both sides before they run and compares every dataset and
  group attribute with native. Pump stations in a 7.0.2 pipe geometry are
  qualified: their `Inlet Cells` and `Outlet Cells` are written and compared
  (the harness seeds them with an invalid cell first). User Manning's n region
  tables are compared (`land_cover_regions`), not written. New keyword options:
  `hecras_processors` (D-4; default: this host's logical processors, as native
  HEC-RAS sees them), `correct_green_ampt_optional` (D-2) and
  `correct_node_terrain_mods` (pipe defect P1-7); `hecras_workers` is no
  longer limited to 4. `result.qualified_components` reports the engine's
  scope. On `RasExamples` LatMultXS (storage area and lateral weir) and Davis
  (pump station, no override), native HEC-RAS 7.0.2 and the engine were
  bitwise in every compared dataset.

- **`RasPreprocess.preprocess_plan()` now dismisses blocking HEC-RAS dialogs.**
  It runs the same `DialogWatchdog` as `RasCmdr.compute_plan()`, from just
  before the HEC-RAS launch until the method returns, and watches the launched
  process tree and any `CompletePreProcess` repair. Before this change, HEC-RAS
  7.0.2 could stop preprocessing at its modal notice that runtime conversion of
  energy-method bridges to cross sections with lids has been discontinued, and
  the call waited until `max_wait` expired. The new keyword-only
  `dialog_watchdog` parameter defaults to `True`, as in `compute_plan()`; pass
  `False` to disable it. The TCU wizard is still handled only through
  `accept_tcu`. Existing calls are unchanged.
- **Compare native and Rust unsteady compute engines.**
  `RasCmdr.compute_plan(engine="rust")` uses native preprocessing and the
  opt-in fast-unsteady CLI. `RasValidate.compare_engines()` computes independent
  project copies, reports dataset parity and timings, and preserves the comparison
  evidence. See [plan execution](../user-guide/plan-execution.md#compare-a-plan-with-the-rust-unsteady-engine).
  With `dialog_watchdog` on, its native preprocessing explicitly acknowledges
  the HEC-RAS 7.0.2 bridge-curve regeneration notice through the new
  `RasPreprocess.preprocess_plan(acknowledge_bridge_reprocess=True)` option.
  The option defaults to `False` in `preprocess_plan()`, but a default
  `compute_plan(engine="rust")` call enables it, because `dialog_watchdog`
  defaults to `True`. `preprocess_plan()` still runs exactly one
  owned-only `DialogWatchdog`: with the option, that watchdog answers the exact
  notice with OK and records it as `acknowledged=True`, through the new
  keyword-only `DialogWatchdog(allowed_dialog=(title, body),
  dismiss_others=True)` arguments, and keeps dismissing other dialogs of the
  launched process tree. `acknowledge_bridge_reprocess=True` with
  `dialog_watchdog=False` raises `ValueError`. With `dialog_watchdog=False`,
  `compute_plan(engine="rust")` runs native preprocessing with no watchdog.
- **Constant precipitation now runs on unsteady files without meteorology
  records.** `RasUnsteady.set_constant_precipitation()` and
  `set_met_precipitation_mode("Constant")` complete absent or blank
  `Met BC=Evapotranspiration|Mode`, `Met BC=Air Density|Mode`, and
  `Met BC=Air Pressure|Mode` records with the HEC-RAS defaults, as the gridded
  setters already did. Before this change, BaldEagleCrkMulti2D plan 03 (u13)
  stopped with `Error processing event conditions` and wrote no results in
  HEC-RAS 6.6 and 7.0.1. Existing nonblank modes are preserved.
- **`HdfSlim` writes lossless slim copies of 2D plan result HDFs.** `plan()`
  reports what a policy keeps and drops, `slim()` writes a copy that keeps only
  the selected per-mesh time series, re-chunked for fast reads and verified
  object by object against the source, and `verify()` re-checks an existing copy.
  Everything outside the 2D series is copied unchanged, so readers and RAS Mapper
  open the copy like the original; hard links outside the series are kept as
  hard links, listed in the manifest's `hard_links`, and verification counts
  every link path in `objects_checked`. The `inundation-mapping` preset and
  user-defined policies are supported; a JSON manifest
  (`ras-commander-hdf-slim/v1`) records the policy, every dataset kept or dropped,
  and the source and output SHA-256 values. Also available as
  `python -m ras_commander.hdf.HdfSlim`.
- **`RasApptainer.render_job(hdf_slim=...)` slims the result HDF on node scratch
  before copy-back.** Opt-in; with it off, `job.sh` and request hashes are
  unchanged. Any slim failure publishes the full HDF. Receipts of slimmed jobs
  carry `full_hdf` and `hdf_slim` blocks, which `validate_receipt` and `collect`
  check.

### 0.124.0 — 2026-11-16

`java` remains the default DSS backend. Notebook 731's template now defaults to the
`"native"` route (see below).

- **`HdfMesh.iter_mesh_cell_property_tables` reads cell elevation-volume tables in
  bounded batches.** It yields `(mesh_name, DataFrame)` pairs of at most `batch_cells`
  source cells (default 65,536), in original cell and point order, with the legacy
  getter's columns and dtypes (`Cell ID`, `Elevation`, `Volume`). Values keep their
  source units and vertical datum. Use it instead of loading a whole mesh's tables
  when memory is bounded.
- **Experimental native geometry writers:** replacing and removing reference points
  (#865), 2D Event Conditions (#855), and compiled boundary-face computation with a
  recovery writer (#854). See each pull request for scope and tests.
- **Releases publish from CLB self-hosted Linux runners.** No CI or release job uses a
  GitHub-hosted Linux runner. PyPI publishing uses trusted publishing (OIDC) with
  attestations, from a published GitHub release, behind the `pypi` environment's
  required review.
- **Corrected notebook 731's DSS export.** Its earlier grids, from HEC-Vortex or the
  native importer's `align="vortex"`, had 7 corner cells missing in every record. They
  were not NOAA NoData: they were corners of an unsnapped rectangular output lattice
  that lay outside the reprojected crop, so the warp left them missing. Separately,
  rounding the declared origin to whole cells on write moved the whole array, missing
  cells included, by less than one cell, which put the stored storm totals up to
  0.05 in (RMSE 0.018 in on totals near 14 in) from a warp of the complete NOAA grid. No model
  cell was missing. The native route now writes to a stated envelope (the model
  footprint snapped to whole cells, plus one cell). The notebook stops on any missing
  cell, on a difference above 0.005 in from the complete-grid warp, and on any mesh
  cell centre or bilinear stencil that is off the lattice or on a missing cell.
  `"native"` is now the template's default route; the Vortex route stops at the
  missing-cell check on the public preset. Earlier 731 exports in the
  [qualification report](dss-native-notebook-qualification.md) are labelled as having
  failed source-spatial qualification.
- **Notebook 728 no longer uses `np.nansum`.** It counts missing cells in every DSS grid
  it reads and stops on any, sums the window plainly, and checks that every mesh cell
  samples present forcing. Its source is finite by construction, so the earlier sum hid
  nothing: the rerun's results equal the previous ones.

### 0.123.0 — 2026-11-14

**Read before upgrading.** `java` remains the default DSS backend; no default changes
for callers who do not select `native` or `shadow`.

- **Corrected notebooks 916 and 926.** Both now drive HEC-RAS with native forcing
  imported by `RasDssGrid.import_gridded`, and stop when a forcing cell is missing.
  Their earlier `qpkit` forcing left cells missing in every frame (69 for 916's HRRR
  cycle, read as zero rain; 126 for 926's WPC cycle). Earlier 916 and 926 runs in the
  [qualification report](dss-native-notebook-qualification.md) are labelled as
  execution and read-back evidence whose forcing failed spatial qualification. Re-run
  results that relied on them. See the two notebook entries below.
- **Failed Java DSS writes now raise.** `write_timeseries` and
  `write_timeseries_from_dataframe` refuse read-only files with `RuntimeError`, raise on
  HEC library failure messages and confirm the record in the catalog (one extra catalog
  read per time-series or paired-data write). They used to return normally with nothing
  written.
- **The `dss`, `dss-native` and `all` extras now install `ras-commander-fast-dss>=0.1.2,<0.2`**
  on CPython for Windows x64 and Linux x86_64/aarch64. 0.122.0 did not install it. There
  are no macOS wheels; macOS users can build it from source. With 0.1.2, `sync=True`
  means one flush per write call, and a `DssFile` session holds its native handle until
  closed.
- **The development engine name `dss_commander` is no longer recognized.** The
  `native` and `shadow` backends import `ras_commander_fast_dss`.
- **HEC Monolith messages no longer reach the console.** They go to a private temporary
  file; failure lines are logged at WARNING (`RasDss.hec_message_level`, default 1).
- **`RasDss.extract_boundary_timeseries` now returns data for `DSS File=dss`**
  boundaries, which returned none before.
- **Under `native`, `read_grid` reads grids natively by default** with an engine that
  advertises `grid_srs_monolith_parity` (0.1.2 does).

**Added:** `RasDssGrid` (native gridded import and grid tools), `RasDss` profile and
location readers and writers, `RasDss.write_paired_data`, `RasDss.repair`, `sync=` on
the RasDss writers, the `dss_grid_zonal_statistics` schema (`SCHEMA_VERSION` 1.33), the
DSS performance section (qualitative; no figures), HEC-RAS acceptance tests for
native-written DSS files (including HEC-RAS 4.0 and 4.1 on DSS6), notebooks 322 and
732, and a native DSS engine CI job.

The entries below record each change in the order it merged. Entries that name the
`ras-commander-fast-dss` 0.1.0 or 0.1.1 floors were superseded within this release by
the 0.1.2 floor.

- **The notebook contract tests for 916, 917 and 926 pass again and run in CI.**
  `test_rasplan_hdf_default_outputs` now finds each notebook's literal
  `hdf_output_variables` request wherever its cell sits; the requested variables are
  unchanged. Notebook 916 was re-executed with ras-commander-fast-hdf 0.5.0, which
  removes the saved "incompatible ras-commander-fast-hdf extension" warning; its
  computational cells and results are unchanged. Notebook 917's execution provenance
  now matches its saved compute run, and its gallery runtime is corrected from 5.3 to
  48.5 minutes (916's is now 8.6 minutes). The Text API contract workflow runs these
  tests offline.
- **Without pyjnius, `RasDss` no longer downloads HEC Monolith.** The Java backend
  checks for pyjnius first and raises `ImportError` before the Monolith download, so a
  native-only environment without pyjnius makes no Monolith download request to HEC's
  servers.
- **Notebook 926 now drives HEC-RAS with native WPC forcing.** Its qpkit route left 126
  forcing cells missing in every six-hour frame of its committed WPC cycle, and the
  notebook's NaN-aware sums hid them. The notebook now downloads the published WPC GRIB2
  files directly, imports them with `RasDssGrid.import_gridded`, validates all 28 frames
  against a full-source GDAL warp, and stops if a forcing cell is missing or a mesh cell
  samples none. The qpkit route remains only as a disclosed comparison that drives no plan.
  Earlier 926 runs in the [qualification report](dss-native-notebook-qualification.md)
  are labelled as execution and read-back evidence whose forcing failed spatial
  qualification. On that cycle the missing cells form an edge band that neither the mesh
  cell centres nor their four-centre bilinear stencils reach, which suggests they did not
  affect cell-centre rainfall; their effect in the earlier HEC-RAS runs has not been
  independently established.
- **Notebook 916 now drives HEC-RAS with native hourly HRRR forcing.** The qpkit route
  it used before left 69 forcing cells missing in every hour for its HRRR cycle, which
  the notebook read as zero rain, and did not match a full-source warp of the same HRRR
  messages. The notebook now imports HRRR's one-hour APCP messages with
  `RasDssGrid.import_gridded`, validates every hourly grid against a full-source GDAL
  warp, and stops if a forcing cell is missing or a mesh cell samples none. The qpkit
  route remains only as a disclosed comparison. Earlier 916 runs in the
  [qualification report](dss-native-notebook-qualification.md) are labelled as execution
  and read-back evidence whose forcing failed spatial qualification.
- **`RasDssGrid.zonal_statistics` has a schema contract.** `schemas.py`
  (`SCHEMA_VERSION` 1.33) registers `dss_grid_zonal_statistics`: thirteen fixed columns
  (`zone`, `variable`, `units`, `start`, `end` and the eight statistics) on a default
  RangeIndex, one row per frame and zone.

- **The DSS extras move to `ras-commander-fast-dss` 0.1.2.** The `dss`,
  `dss-native` and `all` extras now request `ras-commander-fast-dss>=0.1.2,<0.2`,
  with the same platform marker (no macOS wheels; build from source there).
  `java` remains the default backend. What changes for RAS Commander users
  ([engine changelog](https://github.com/gpt-cmdr/ras-commander-fast-dss/blob/main/CHANGELOG.md);
  [details](../native-dss-engine.md#dss-0-1-2)):
  `sync=True` now means one flush per write call (`"end"`, the engine default);
  `"step"` is the 0.1.1 per-step behaviour and `"none"`/`False` does not flush.
  A `DssFile` session holds one native handle after its first write: close it
  before renaming, replacing or deleting the file. Gridded import reads Stage IV
  GRIB1, PRISM BIL and packages, SNODAS and GeoTIFFs with a nodata-only
  `.aux.xml`, and uses every core by default (pathnames, grid values and metadata
  equal those of `threads=1`; file bytes can differ by write timestamps). DSS6
  irregular-pattern writes need an engine opt-in that RasDss does not pass, so
  they are refused.
- **Engine wrappers for the native-only operations.** New static class
  `RasDssGrid` (gridded import of files, arrays and local Zarr v2; calculator,
  raster calculator, sanitizer, clipper, normalizer, time shift and resampling,
  window/nearest/min-max reads and grid-to-point/zonal statistics). New
  `RasDss.read_profile`, `write_profile`, `read_location`,
  `read_associated_location` and `write_location`. Each runs on the native engine
  on every backend, is gated on the engine's `FEATURES`, passes its options
  through and returns the engine's result unchanged.
- **`sync=` on the RasDss writers and `RasDss.repair`.** `write_timeseries`,
  `write_timeseries_from_dataframe`, `write_paired_data`,
  `write_grid_timeseries`, `copy_grid_with_zero_tail`, `write_precip_grid_arrays`,
  the profile and location writers and `repair` pass `sync=` to the engine
  unchanged; unstated, the engine's default applies. `java` does not use it.
  `get_capabilities().attrs` adds `native_write_sync_available` and
  `native_write_sync_modes_available`.
- **A refused file replacement names the session rule.** When a caller's
  `DssFile` session holds the destination of `copy_grid_with_zero_tail(overwrite=True)`
  or `write_precip_grid_arrays(overwrite=True)`, the `PermissionError` says to close
  the session first; the destination is unchanged.
- **DSS performance section.** [DSS performance](../native-dss-engine.md#dss-performance)
  replaces the placeholder. It states which calls use the default `java` backend
  and which use the native engine, and summarizes internal evaluations on a
  private corpus without figures; the engine's `benchmarks/bench_public.py`
  reproduces measurements on generated data. The section now has its own anchor,
  so links to the HDF [Performance](../native-hdf-engine.md#performance) section
  resolve to the HDF benchmark again. A DSS read speed-up figure was removed from
  [DSS Read and Write Backends](../user-guide/dss-native-backend.md).
- **HEC-RAS 4.0 and 4.1 acceptance tests for native DSS6 boundaries.**
  `tests/test_rasdss_ras4_dss6_acceptance.py` rewrites the BaldEagleDamBrk
  boundary file of HEC's 4.x example archive natively and checks that HEC-RAS 4.0
  and 4.1 (through `RasControl`) produce identical `.b##` input, messages and
  results, including five DSS6 merge/extend cases against HEC Monolith merges. The
  tests skip without HEC-RAS 4.x, its example archive, an accepted TCU or the
  engine. `RasControl.cleanup_orphans` and `force_cleanup_all` no longer end in
  `UnicodeEncodeError` on a cp1252 console.
- **The DSS extras move to `ras-commander-fast-dss` 0.1.1.** The `dss`,
  `dss-native` and `all` extras now request `ras-commander-fast-dss>=0.1.1,<0.2`.
  The platform marker matches the 0.1.1 wheels: CPython on Windows x64 and
  Linux x86_64 and aarch64. macOS is no longer in the marker, because 0.1.1
  publishes no macOS wheels; macOS users can build the engine from source with
  `pip install ras-commander-fast-dss`. `java` remains the default backend.
  0.1.1 fixes how an interrupted DSS7 write is completed (the guarantee covers
  process death, not power loss), adds an opt-in `sync=False` on the engine's
  writers and adds `repair`, and speeds up DSS7 reads and catalog filtering
  ([engine changelog](https://github.com/gpt-cmdr/ras-commander-fast-dss/blob/main/CHANGELOG.md)).
- **New `RasDss.repair(src, dest)`.** A thin wrapper around
  `ras_commander_fast_dss.repair`: it copies the readable records of a damaged
  DSS7 file that the engine's discovery procedure reaches into a new file and
  returns the engine's report. It runs natively on every backend, refuses an
  existing `dest`, and logs a warning when `complete` is `False`; a partial
  recovery is still published, so check `complete` and `not_copied`.
  `get_capabilities()` adds a `repair` row and
  `attrs["native_repair_available"]`. For `sync=` on the RasDss writers and
  `repair`, see the entries above and
  [Interrupted writes, `sync=` and `repair`](../native-dss-engine.md#dss-repair).
- **`ras-commander-fast-dss` 0.1.0 is published, and the DSS extras install it.**
  FAST-DSS is on PyPI
  ([pypi.org/project/ras-commander-fast-dss](https://pypi.org/project/ras-commander-fast-dss/);
  source: [gpt-cmdr/ras-commander-fast-dss](https://github.com/gpt-cmdr/ras-commander-fast-dss)).
  The `dss`, `dss-native` and `all` extras now request
  `ras-commander-fast-dss>=0.1.0,<0.2` on CPython for the published wheel
  platforms (Windows x64, Linux x86_64 and aarch64, macOS arm64 and x86_64). It
  is not a core dependency, `dss-native` keeps pydsstools, and `java` remains
  the default backend. The `native` backend's `ImportError` and the MRMS
  importer's install hint now say `pip install ras-commander-fast-dss` or
  `pip install "ras-commander[dss]"`. [Native Rust Engines](../native-dss-engine.md#dss-attributions)
  adds a DSS attributions and acknowledgments section.
- **FAST-DSS documented as a released engine.** The DSS section of
  [Native Rust Engines](../native-dss-engine.md) now covers reads and
  writes, the [gridded importer and tools](../native-dss-engine.md#gridded-import-and-tools)
  that replace HEC-Vortex, the backends and how to choose one, the intended
  differences, the notebook qualification and the HEC-RAS acceptance results.
  Install with `pip install ras-commander-fast-dss` (published on PyPI from 0.1.0).
  The DSS performance section is now written (see the DSS performance entry above).
- **WPC QPF through the FAST-DSS importer.** The gridded precipitation guide adds
  [WPC QPF to DSS with FAST-DSS](../user-guide/gridded-precipitation.md#wpc-qpf-to-dss-with-fast-dss),
  which reads WPC's published GRIB2 without `qpkit`, HEC-Vortex, Java or GDAL.
  Notebook 926 now drives HEC-RAS through this route (see the 926 entry above).
- **Notebook 731 has a native DSS export route.** `DSS_EXPORT_ROUTE = "native"`
  projects the Float32 interval NetCDF to SHG DSS with the FAST-DSS importer;
  `"vortex"` stays the default. `SOURCE_BUFFER_PERCENT` (default 10) sets the
  crop buffer, which small models need to raise for bilinear edges.
  `tests/test_atlas14_native_dss_export.py` covers the route.
- **Notebook 926 can re-run a fixed WPC cycle.** Set
  `RAS_COMMANDER_WPC_QPF_CYCLE=YYYYMMDDHH` to use that cycle's GRIB files,
  downloading only missing ones; `RAS_COMMANDER_WPC_QPF_GRIB_DIR` shares one GRIB
  folder between runs. Live current-day mode stays the default.
- **Notebooks 916, 917 and 926 run again after #534.** With ghost cells excluded
  from results by default, 916 and 926 match them with
  `get_mesh_cell_points(..., include_ghost_cells=False)`, and 917, which checks
  that boundary cells receive no rain, reads results with
  `include_ghost_cells=True`.
- **Notebook 318 no longer deletes the shared example-projects folder.** Its
  clean-up removes only the project it extracted.
- **HEC-RAS acceptance tests for `RasDss`-written DSS files.**
  `tests/test_rasdss_hecras_acceptance.py` runs real example plans through
  `RasCmdr.compute_plan` on grids and boundary time series written by the Java
  and native backends. It skips without the local HEC-RAS version.
- **`RasDss.extract_boundary_timeseries` resolves `DSS File=dss`.** HEC-RAS opens
  that bare value as the project's `.dss` file. It previously returned no data
  for those boundaries and logged a warning, on every backend.
- **`RasDss.write_paired_data` adds a paired-data writer.** It writes one
  record with any number of curves on the `java`, `native` and `shadow`
  backends, from arrays or from the DataFrame that `read_paired_data` returns.
  Java and native write the same records, and both read them back equal, on
  DSS6 and DSS7. The native writer refuses some input the Java path truncates
  or replaces, such as DSS6 units over 8 characters; see
  [DSS Read and Write Backends](../user-guide/dss-native-backend.md#intended-differences).
- **HEC Monolith messages can no longer corrupt DSS files.** Monolith prints
  through a stdout handle that it caches at its first message. If the process
  then redirects file descriptor 1, as pytest's output capture does, Windows
  can give that handle to the next DSS file opened, and later messages are
  written into the file. On DSS6 this returned wrong values (5 of 30 reads in a
  reproducer). `RasDss` now connects the library's messages to a private
  temporary file before the first Java DSS call, so they no longer reach the
  console. `RasDss.hec_message_level` sets their level (default 1). Failure
  lines are logged at WARNING as `HEC-DSS library reported: ...`.
- **Failed Java DSS writes now raise.** `write_timeseries` and
  `write_timeseries_from_dataframe` returned normally from a DSS6 write to a
  read-only file, with nothing written. On DSS7, time-series writes to a damaged
  file could return normally and leave a record that could not be read. Java
  writers now refuse read-only files with `RuntimeError` before any Java call,
  raise on library failure messages, and confirm time-series and paired-data
  records in the file's catalog, which adds a catalog read to each of those
  writes. `write_grid_timeseries` raises `RuntimeError`, not a bare Java
  exception, when it cannot create a new file. Under `shadow`, these errors
  reach the caller as other Java write errors do. Writing to a damaged DSS6 file
  can still crash the JVM inside HEC's library; see
  [Failed Java writes](../user-guide/dss-native-backend.md#failed-java-writes).
- **`RasDss.read_paired_data` releases the file under `java`.** It left the DSS
  file open after reading.
- **The native DSS engine is renamed `ras-commander-fast-dss`.** `RasDss`
  imports `ras_commander_fast_dss` (FAST-DSS) for the `native` and `shadow`
  backends; the earlier development name `dss_commander` is no longer
  recognized and has no compatibility alias. Install it with
  `pip install ras-commander-fast-dss` (published on PyPI from 0.1.0; the DSS
  extras install it, see above). `java` remains the default. The
  [Native Rust Engines](../native-dss-engine.md) page now describes the
  DSS engine.
- **`RasDss` writes run on the native backend.** Under `RasDss.backend =
  "native"`, `write_timeseries`, `write_timeseries_from_dataframe`,
  `write_paired_data`, `write_grid_timeseries`, `copy_grid_with_zero_tail` and
  `write_precip_grid_arrays` write through the optional ras-commander-fast-dss engine
  without a JVM. They need a ras-commander-fast-dss build with writer support
  (`native_writes_available()`); otherwise they raise `DssCapabilityError` and
  never fall back to Java. `RasDss.get_capabilities()` reports the writers as `gated` and
  adds `attrs["native_writes_available"]`. Native writes store what the Java
  path stores: DSS6 and DSS7, regular and irregular series, the existing file's
  version (new files DSS7 unless `dss_version=6`), `NaN` as Java stores it.
  Java reads the native-written RasExamples records (`BaldEagleCrkMulti2D`
  series, SHG precipitation grids and a zero-tail derivative of the 120-record
  WPC-QPF family) equal to the Java-written ones. The native writer refuses some
  input that the Java path truncates or writes as an unreadable record, and
  DSS6 PRECIP_2_BYTE grids no longer need the swapped base/scale workaround;
  [DSS Read and Write Backends](../user-guide/dss-native-backend.md) lists
  every difference. Under `shadow`, writes stay on Java (the caller gets the
  Java result); the write is repeated natively on a temporary copy and the two
  files are compared and logged (copy limit 256 MB, configurable with
  `RasDss.shadow_copy_limit_mb` or `RAS_COMMANDER_DSS_SHADOW_COPY_LIMIT_MB`).
  `java` remains the default.
- **Native grid reads pass their gate with the current engine.** ras-commander-fast-dss
  built from engine `main` advertises `grid_srs_monolith_parity`, so
  `read_grid` under `native` reads grids natively by default. On 250 records
  from the ten grid families of the RasExamples precipitation file
  `precip.2018.09.dss`, the native and Java dictionaries were identical.

### 0.122.0 — 2026-11-13

- **Mapping engine dependency:** mapping extras (`fim`, `fast-map`, `full`
  and `all`) select `ras-commander-fast-map>=0.21.0,<0.22` (was
  `>=0.20.0,<0.21`). As before, the extras install the engine only on
  Windows x64 and Linux x86_64. Fast-Map 0.21.0 keeps the output bytes of
  every request 0.20.0 accepts and adds the stored-map basis for several
  sources on one lattice (`rasmapper-stored-map-composition/1`), the
  staged-session follow-ups and duration with storage-area level pools.

- **Whole-simulation products on untagged RAS Mapper sources:**
  `RasFim.map_whole_simulation` now reads a terrain source TIFF with no CRS
  tags in the CRS of the terrain HDF that registers it (`terrain_hdf` when
  given), as horizontal and sloping mapping already do. The request carries
  `crs_identity: untagged` and GDAL's GeoKeys for that CRS, for engines whose
  `whole_simulation` record advertises `crs_any` (ras-commander-fast-map
  0.20+). Older engines keep the refusal. Tagged terrains send the same
  requests as before.

- **Inundation boundaries on modified terrains:**
  `RasFim.map_inundation_boundaries` (deterministic and `native_serial`)
  accepts a modified single-source terrain's stored-map effective terrain
  (`build_effective_terrain(..., basis="stored_map")`, its receipt beside it)
  as `terrain_path`. Tile masks stay the terrain HDF's; staged tile perimeters
  take the effective values where modifications changed them. Before, any
  non-empty `/Modifications` refused. On Helena with edge-crossing polygon
  modifications the boundaries equal RAS Mapper 7.0.1's (0 ft² difference,
  horizontal and sloping). Unmodified terrains send unchanged requests.

- **Stored-map basis for multi-source terrains:** `build_effective_terrain(...,
  basis="stored_map")` sends a multi-source terrain to engines whose
  `effective_terrain.stored_map.multi_source` record names
  `rasmapper-stored-map-composition/1` (ras-commander-fast-map with that
  record; new probe `_effective_terrain.engine_composes_stored_map_sources`).
  The engine composes sources on one lattice as RAS Mapper's stored maps do
  and refuses other layouts. Older engines keep the single-source refusal,
  before any request.

### 0.121.0 — 2026-11-12

- **Mapping engine dependency:** mapping extras (`fim`, `fast-map`, `full`
  and `all`) select `ras-commander-fast-map>=0.20.0,<0.21` (was
  `>=0.19.0,<0.20`). As before, the extras install the engine only on
  Windows x64 and Linux x86_64. Fast-Map 0.20.0 keeps the output bytes of
  every request 0.19.0 accepts and adds `crs_any` (CRSs without an EPSG code),
  the HEC-RAS release table with the 6.7 rule (`effective_terrain.hecras_versions`)
  and the opt-in stored-map effective-terrain basis.

- **Behaviour changes (read before upgrading):**
  - A *modified* terrain whose project release is outside 6.6 to 7.0.2 (6.5
    and earlier, after 7.0.2) is now refused by `RasFim.build_effective_terrain`
    (`FimUnsupportedError`, `reason="unqualified_hecras_version"`), and
    `RasFim.read_terrain_modifications` reports it as `refused`. Earlier
    releases applied the 7.0.1 rule, which the 2026-11-12 per-release
    qualification showed does not reproduce those releases' exports. Passing
    `hecras_version="7.0.1"` explicitly keeps the previous result.
  - HEC-RAS 6.7 projects take the engine's `6.7` rule with Fast-Map 0.20.0.
    With an engine that has no release table (0.19.0 and older, supplied
    explicitly), they take the `6.6` rule instead of `7.0.1`; under it,
    boundary polygons that need a stored profile are refused.
  - Unmodified terrains and requests on 6.6 and 7.0.x are unchanged.

- **Effective terrain for HEC-RAS 6.6 to 7.0.2:** `RasFim.build_effective_terrain`
  and `RasFim.read_terrain_modifications` map the project's HEC-RAS release to
  the engine's modification rule from a table: 7.0, 7.0.1 and 7.0.2 to
  `7.0.1`, 6.6 to `6.6`, and the 6.7 betas to `6.7` when the engine
  advertises `effective_terrain.hecras_versions` (otherwise `6.6`). **Every
  other release is now refused** (`reason` `unqualified_hecras_version`)
  instead of following 7.0.1, which was wrong for 6.7 (narrow ground lines,
  named systems) and for 6.5 and earlier (their exports match no rule). The
  table is read from the engine when it advertises one; `read_terrain_modifications`
  takes `engine_path` for that. Per-release qualification, 2026-11-12:
  0 mask and 0 value differences on every accepted layer for 6.6, 6.7 Beta 4/5,
  7.0, 7.0.1 and 7.0.2.
- **Boundary polygons follow the engine's control-point test:** the reader
  stages a polygon with boundary elevations only when a control point lies
  outside its ring within Elev Pt Tolerance, or it has a stored profile (not
  under 6.6). Points inside the ring are mass points, so such polygons were
  staged before and then refused by the engine.
- **Writer: perimeter control points.**
  `RasTerrainModWriter.add_modification_polygon(..., perimeter_control_points=...)`
  stores boundary control points outside the ring (within `elev_pt_tolerance`)
  in the layer's `Control Points` group, with
  `elevation_method="boundary_from_terrain"`. RAS Mapper 6.6, 6.7 Beta 4/5,
  7.0, 7.0.1 and 7.0.2 exports of such polygons are identical to each other and
  to the engine. This is the only boundary-elevation form HEC-RAS 6.6 renders
  as the later releases do.
- **RAS Mapper export unchanged:** `RasTerrain.export_rasmapper_terrain` still
  refuses the 6.7 betas (prerelease) and 7.0.0 (HEC's documented
  modification-export defect). The qualification did not reproduce that
  defect on one minimum-Y window, which does not rule it out. Projects on
  those releases can use the native effective terrain instead.

- **CRSs without an EPSG code on the native route.** With an engine that
  advertises `crs_any` (ras-commander-fast-map 0.20+), the following accept a
  terrain whose CRS has no EPSG code, such as ESRI:102630 (NAD83 / Alabama
  West, US survey feet):
  - `RasFim.build_effective_terrain`;
  - sloping mapping and `prepare_sloping_model`;
  - horizontal mapping;
  - 1D `final_format`.

  Requests carry the CRS as `crs_geokeys`: the terrain's own GeoKey tags, or,
  for RAS Mapper terrain sources that carry no CRS, GDAL's tags for the
  terrain HDF's `Projection`, checked by a GDAL round trip. The engine writes
  them verbatim, so outputs read back in exactly the source CRS. New helpers:
  `_engine.crs_any`, `request_crs` and `geokeys_for_crs`; the
  effective-terrain receipt gains `crs`. Engines without `crs_any` still
  refuse with a clear message. EPSG terrains send the same requests as before.
  Boundaries (GeoJSON labelled with GDAL's WKT of the terrain CRS; native
  boundaries also on untagged RAS Mapper sources), Step05 `map_profiles`
  (terrain by GeoKeys, `output_crs` without an EPSG code by WKT),
  whole-simulation products and coupled mapping take the same route when
  their engine methods advertise `crs_any`.
- **FIM: untagged RAS Mapper terrain sources on every native route.** A
  source TIFF with no CRS tags (RAS Mapper writes none for a CRS without an
  EPSG code) now takes the `Projection` of the one sibling HEC terrain HDF
  that registers it (`_effective_terrain.registered_source_crs`), for sloping,
  prepared sloping, horizontal and both boundary methods, and only with an
  engine that advertises `crs_any` (`_engine.source_identity`). The terrain
  CRS must still equal the model CRS. Boundary staging takes the same CRS for
  `crs_wkt`, and the boundary AOI is resolved in it. On unmodified Helena
  (ESRI:102630) WSE/Depth now map on the source TIFF with the same valid mask
  as RAS Mapper.
- **FIM fix (not CRS): boundary staging treats empty stitch TIN arrays as no
  stitch TIN.** Single-source terrains store `(0, 0)` `Stitch TIN Points` and
  `Stitch TIN Triangles`; boundary staging refused them as an unsupported
  shape, which also refused EPSG terrains. They are now absent, as effective
  terrain already treats them. One empty and one non-empty array still refuse.
- **Effective terrain, stored-map basis (opt-in):**
  `RasFim.build_effective_terrain(..., basis="stored_map")` builds the
  terrain RAS Mapper's stored maps read (Fast-Map rule
  `rasmapper-stored-map-terrain/1`): a single-source terrain's own cells on
  its own grid, with the modifications applied unrounded. RAS Mapper's export,
  which the default `basis="export"` reproduces, leaves the source's last cell
  row and column nodata and rounds to 1/32, so maps on it differ from RAS
  Mapper's stored maps there. `RasFim.supports_effective_terrain_basis()`
  reports whether the engine offers it. Multi-source terrains are refused on
  this basis. Default requests are unchanged (no `basis` field is sent);
  receipts gain `basis` and `basis_rule_id`.

### 0.120.0 — 2026-11-12

- **Mapping engine dependency:** mapping extras (`fim`, `fast-map`, `full`
  and `all`) select `ras-commander-fast-map>=0.19.0,<0.20` (was
  `>=0.18.0,<0.19`). As before, the extras install the engine only on
  Windows x64 and Linux x86_64. Fast-Map 0.19.0 keeps every earlier JSON
  request unchanged and adds staged cell subsets (capability `staged_cells`,
  `ras-commander-staged-cells/1`).

- **Staged cell subsets (opt-in):** `_sloping.staged_cell_subsets` returns, for
  each mesh, the ascending global cells whose WSE can reach an owner cell's
  pixels. That set is Fast-Map's stencil closure: owner face endpoints, every
  face at those vertices, and both cells of each face, ghost cells included.
  `_sloping.write_staged_cells` writes them as the request's
  `staged_cells_files`. `_stage_profiles(..., cell_subsets=...)` then stages
  only those cells' WSE, and the staged-byte budget counts the subset. Every
  complete source row is still read and checked finite.
  `staged_cells_supported(capabilities, method)` reports whether the
  installed engine advertises the capability. Fast-Map refuses a subset that
  misses a closure cell, so Depth and WSE stay bit-identical to the complete
  mesh. Velocity, shear, storage areas, terrain scope, a stored grid,
  `reduce_max` and derived products, and ownership export do not take
  subsets. Default staging is unchanged (#842).

- **Terrain export failure diagnostics:** `RasTerrain.export_rasmapper_terrain`
  now classifies failures in `TerrainExportResult.failure_kind`, including
  `out_of_memory` for a .NET `System.OutOfMemoryException` and `empty_extent`
  when RAS Mapper's "does not have embedded statistics" error is confirmed by a
  full-resolution scan of the registered sources. The new `empty_extent="nodata"`
  option writes an all-nodata GeoTIFF for a confirmed empty window.
  `helper_invocations` and the receipt keep each helper request, exit code,
  response, and stderr. A failure summary no longer quotes Wine's
  `XDG_RUNTIME_DIR` warning. A helper that reports success and then exits
  non-zero keeps its validated output instead of failing the export.
  The empty-window scan, the all-nodata write and the final commit honour
  `timeout_seconds`, and a timed-out helper's partial stderr and response stay
  in `helper_invocations`.

- **Coupled mapping with storage areas:** `RasFim.prepare_coupled_model()` and
  `RasFim.map_coupled_profiles()` accept mixed 1D/2D models with storage areas
  when the engine is `ras-commander-fast-map` 0.18.0 or later. Earlier
  releases refused them with `FimUnsupportedError: mixed models with storage
  areas are unsupported`. Storage areas are mapped as level pools and composed
  with the XS and 2D components through coupled schema `/2`. Storage areas
  that physically overlap a 2D flow area, storage with the native stored-grid
  contract and older engines are still refused before any write. Results stay
  `qualified=False` and still require `allow_unqualified=True`.

### 0.119.0 — 2026-11-12

- **Mapping engine dependency:** mapping extras (`fim`, `fast-map`, `full`
  and `all`) select `ras-commander-fast-map>=0.18.0,<0.19` (was
  `>=0.17.0,<0.18`). As before, the extras install the engine only on
  Windows x64 and Linux x86_64. Fast-Map 0.18.0 keeps every earlier JSON
  request unchanged, adds the 1D capabilities below and confines its terrain
  reader's thread pool, so a request never has more busy threads than it was
  given. It also identifies some terrains whose CRS 0.17.0 could not match to
  an EPSG code: the Davis terrain now reads as EPSG:2871 with its HARN datum
  and maps without `terrain_crs_fnv1a64`, with outputs identical to the
  override route.

- **Effective terrain `/2`:** `RasFim.build_effective_terrain` uses
  `rasmapper-effective-terrain/2`, which Fast-Map 0.18.0 runs for both request
  schemas. **Unmodified terrains (schema 1) get different values from `/1`
  engines** (RAS Mapper render-block sampling and its export TIN), and their
  receipts report `/2`; ras-commander accepts a `/2` receipt for a schema 1
  request. Terrain modifications now go through the engine when it advertises
  `/2` with a `modifications` record: ground lines (high ground and channels,
  control points, NaN templates, `Add`/`SetValue`), constant and
  boundary-elevation polygons, and ellipses, following HEC-RAS 7.0.1 or 6.6
  rules (`hecras_version`, resolved from the project by default). Forms the
  engine does not reproduce are refused with `FimUnsupportedError` before it
  runs, so callers use the RAS Mapper export; engines advertising only `/1`
  still refuse every modified terrain. (#790, #833)

- **Terrain-modification writers:** `RasTerrainModWriter` layers export
  exactly like layers drawn in RAS Mapper (HEC-RAS 6.6 and 7.0.1 round trips:
  0 differing pixels): an empty `System Name`, absolute channel inverts
  (`depth=` now means below the sampled terrain), new layers on top
  (Priority 0), `add_ellipse_modification` and `add_modification_layer` (the
  inverse of the reader), and varying polygon boundaries stored as vertex Z.
  Example notebook 321 writes every layer kind, reads it back and checks the
  RAS Mapper exports. (#790, #833, #835)

- **Terrain-modification group name:** HEC-RAS 6.6 and 7.0.1 RAS Mapper
  apply a terrain's modifications only when the `.rasmap` group holding them
  is named exactly `Modifications`; under any other name the export applies
  none of them, silently. `RasTerrainModWriter` now always registers layers in
  `Modifications`: `group_name` accepts only that name and raises
  `ValueError` otherwise (before anything is written), and an existing group
  under another name is renamed with a warning. The module note that RAS
  Mapper's export does not need the `.rasmap` XML is corrected.
  `RasFim.top_priority_terrain_source` and the `build_effective_terrain`
  receipt add `rasmap_warnings` (`modification_group_misnamed`,
  `modification_group_missing`), and a terrain whose modification group has
  another name is treated as unmodified, as RAS Mapper treats it. (#837)

- **Multi-ring modification polygons refused up front:** the terrain
  modification reader (used by `build_effective_terrain` and
  `read_terrain_modifications`) refuses a polygon feature with more than one
  ring (holes in any winding, separate or overlapping parts) before the engine
  runs, as Fast-Map 0.18.0 does. The `FimUnsupportedError` carries
  `reason="multi_ring_polygon"` (also in the message) so callers route those
  terrains to the RAS Mapper export. `FimUnsupportedError` gains an optional
  `reason` attribute (default `None`). (#837)

- **Effective terrain CRS refusal:** `RasFim.build_effective_terrain` refuses
  a source CRS with no EPSG code (for example `ESRI:102630`) before staging,
  with a message that states why: the engine's `rasmapper-effective-terrain`
  request carries the CRS as an EPSG code and the engine labels the output
  GeoTIFF from it, so `terrain_crs_fnv1a64` cannot replace it. Use the RAS
  Mapper export for such terrains. The shared engine CRS check states the
  same requirement. (#837)

- **Public terrain-modification reader:** `RasFim.read_terrain_modifications()`
  returns a terrain's modification layers in the form the native effective
  terrain (`rasmapper-effective-terrain/2`) stages them, with the resolved
  HEC-RAS version and unit system and how each was resolved (`*_basis`;
  `"default"` when assumed), the reason when a form is refused (`refusal`,
  plus the error's `reason` code as `refusal_reason`, for example
  `multi_ring_polygon`; `status` `"staged"`, `"none"` or `"refused"`), and
  rasmap registration `warnings` (misnamed or missing group, layers the rasmap
  lists that the HDF does not store). `status` describes the layers the HDF
  stores; `top_priority_terrain_source()["modified"]` says whether RAS Mapper
  applies them. Record schema
  `ras-commander-terrain-modifications/1`. It wraps the reader that
  `build_effective_terrain` already uses, so callers such as ras2cng no
  longer import the private `ras_commander.fim._terrain_mods` module. No change
  to the staged layers or the engine request. (#836)

- **1D mapping throughput:** `RasFim.map_one_d_profiles()` and
  `FimPreparedOneDModel.map_profiles()` use Fast-Map 0.18.0's 1D capabilities
  when the engine advertises them: all selected profiles in one request
  (`multi_profile`), XS rendering on up to `threads` workers reduced to fit
  `max_working_mib` (`render_workers`), storage pools composed inside that
  request (`inline_storage`) and a direct read of the source terrain GeoTIFF
  (`terrain_tiff`; terrains with a dataset or alpha mask keep the staged
  read). Products are bit-identical to the sequential route; manifests record
  `xs_render_workers`, `xs_profiles_per_request`, `storage_inline` and a
  `threads_effective` that counts only the requests issued. Older engines
  receive byte-identical requests. 1D mapping remains unqualified
  (`qualified=False`). (#834)

- **1D `final_format`:** both 1D entry points accept `final_format` with the
  `map_sloping_profiles()` contract. With an engine advertising
  `native_final_format` on the delivering method, the engine writes each
  Depth/WSE GeoTIFF once in delivery form; manifest rows record the delivered
  grid. There is no Rasterio fallback; a model CRS without an EPSG code or an
  engine without the capability is refused with `FimUnsupportedError`. (#834)

### 0.118.0 — 2026-11-11

- **Final-format delivery:** `RasFim.map_sloping_profiles(final_format=...)`
  has the engine write sloping Depth/WSE once in delivery form: full-grid
  placement (`grid="terrain"` or an explicit window), numeric nodata, tiled
  DEFLATE and average overviews matching GDAL 3.10.3 `AVERAGE`, so callers no
  longer re-encode the rasters in Python. It requires `product_writer="native"`
  Depth/WSE delivery and an engine advertising `native_final_format`; other
  deliveries and older engines are refused with `FimUnsupportedError`, with no
  Rasterio fallback. Spring River p02 Max, installed Fast-Map 0.17.0 wheels
  on Windows and Linux: 0 mask and 0 bit differences against the stock route
  plus GDAL normalization at base, overview 2 and overview 4. See
  [final-format delivery](../native-mapping-engine.md). (#829)

- **Cell-validation reuse:** a successful horizontal cell validation is cached
  per geometry and terrain grid plan, in process and on disk
  (`RAS_COMMANDER_FIM_VALIDATION_CACHE` overrides the location), so repeated
  maps of the same model skip it. Passes that relied on the coordinate-roundoff
  tolerance are not cached. A multi-threaded validity check no longer drops the
  caller's warnings. (#829)

- **Coordinate-roundoff overlap tolerance:** the horizontal overlap check
  accepts unsampled coordinate-roundoff residue between cells, with a
  `RuntimeWarning` for each tolerated overlap. The tolerance from #803 is carried
  into the faster check by #829, which supersedes #803.

- **Mapping engine dependency:** mapping extras select
  `ras-commander-fast-map>=0.17.0,<0.18`. 0.17.0 adds `native_final_format` with
  no change to existing requests or products. As before, the extras install the
  engine only on Windows x64 and Linux x86_64; elsewhere no engine is installed
  and `final_format` is refused with `FimUnsupportedError`.

### 0.117.0 — 2026-11-09

- **slopingPretty velocity and derived Max:** `map_sloping_profiles(velocity=True)`
  and `map_derived_max` accept `reduce_shallow_to_horizontal` and
  `use_depth_weighted_faces` when the engine advertises
  `velocity_with_faces` (`rasmapper-with-faces-velocity-derived/1`);
  `map_derived_max` also takes `postprocessing_hdf`. Native 7.0.1 Max on
  bridges p05 and Davis p02 in all four slopingPretty option combinations:
  velocity, D x V, D x V^2 and Froude have 0 mask and 0 bit differences. The
  earlier bridges slopingPretty mask gap was a reference made with shallow
  reduction (the `store_maps` default for `"slopingPretty"`) compared with a
  plain run. Engines without the record keep refusing those options.

- **Max shear stress:** `RasFim.map_sloping_profiles(shear_stress=True,
  shear_depth="rendered"|"horizontal")` renders RAS Mapper's Shear Stress (Max)
  through the engine's `rasmapper-face-shear-max/1` method, adding
  `shear_stress_tif` to the product manifest; `RasFim.supports_shear_stress()`
  detects it. Native HEC-RAS 7.0.1 bridges p05 and Davis p02, sloping and
  horizontal: 0 mask and 0 bit differences. Fast-Map 0.16.0 has the method;
  older engines refuse with `FimUnsupportedError`. See
  [Max shear stress](../native-mapping-engine.md#max-shear-stress).

- **Mapping engine dependency:** mapping extras select
  `ras-commander-fast-map>=0.16.0,<0.17`. Fast-Map 0.16.0 advertises both
  records above (`shear_stress`, `velocity_with_faces`), so a plain
  `ras-commander[full]` or `[fim]` install maps Max shear stress and
  slopingPretty velocity and derived Max products. These products are
  qualified against RAS Mapper 7.0.1 output on the models named above, for
  pure 2D models.

- **HDF engine dependency:** the core requirement is
  `ras-commander-fast-hdf>=0.5.0,<0.6` (was `>=0.3.0,<0.4`). 0.5.0 is the
  first published build with bridge API 12, which this adapter has accepted
  since 0.114.0; the engine API stays 10 and no binding is removed or renamed.
  What changes for a plain install:
    - HEC-RAS 5.0.x and 6.1 plan files read natively in more places: 2D
      summaries that store no `Location` (qualified by name and width) and
      mesh inventories from the legacy `Names` dataset. Layouts the engine
      cannot prove stay refused, so automatic mode reads them with h5py and
      required-native mode raises.
    - The engine's HDF5 reader is 0.12.1 (fast-hdf 0.4.0). Files with a user
      block are refused at open, SZIP stays refused, and a zero-width datatype
      or a missing variable-length heap object fails the native read instead
      of returning a partial result. HEC-RAS does not write such files. See
      the engine's
      [changelog](https://github.com/gpt-cmdr/ras-commander-fast-hdf/blob/main/CHANGELOG.md).

### 0.116.0 — 2026-11-09

- **Native serial boundaries:** the existing boundary map and comparison APIs
  accept supported canonical cross-section, storage, mixed and original-source
  terrain inputs with complete source/tile/stitch history and explicit
  qualification opt-in. See the [mapping guide](../native-mapping-engine.md#compare-native-polygons)
  for fixture, runtime and platform limits.
- **Raw geometry diagnostics:** `preserve_raw_geometry=True` retains completed
  invalid vectors with verified aborted receipts and raises `FimGeometryError`.
  Complete raw ring-bit comparisons remain distinct from valid-polygon delivery.
- **Native execution controls:** serial polygon-loop verification, helper/runtime
  provenance and optional aggregate private-commit limits cover merge children.
- **Mapping engine dependency:** mapping extras select
  `ras-commander-fast-map>=0.15.0,<0.16`.

### 0.115.0 — 2026-11-08

- **Prepared 1D and mixed mapping:** canonical receipt-bound preparation and
  Depth/WSE mapping, with explicit diagnostic opt-in, global-lattice AOI
  delivery and atomic failure manifests. Supported 1D inputs include stored
  steady/unsteady profiles and disjoint storage pools.
- **Native stored-tile grid:** mixed preparation can bind the advertised
  source-preserving grid contract. Unsupported layouts and combinations
  refuse; capability discovery separates API stability from numerical scope.
- **Exactness evidence:** the pinned 7.0.1 matrix passes all 32 mandatory
  products. Pinned 6.6 controls and the distinct 1D stripe-pilot limits are
  recorded in the [mapping guide](../native-mapping-engine.md#native-runtime-comparison-scope).
  Davis original-source raw framing and terrain modifications remain outside
  this qualification.
- **Native steady export controls:** one aggregate helper accepts the typed
  GDAL thread/cache and native CPU settings. Unsupported scheduler controls
  refuse before project mutation. Product manifests preserve binary64
  transforms through JSON serialization.
- **Mapping engine dependency:** mapping extras select
  `ras-commander-fast-map>=0.14.0,<0.15`.

### 0.114.0 — 2026-11-07

- **Published HDF wheel compatibility:** accepts native bridge API 11 and the
  compatible API 12 legacy-layout extension. Current public `main` had required
  API 12 globally, rejecting the published API 11 wheel even for supported
  layouts. The core dependency stays `>=0.3.0,<0.4`; required-native reads
  continue to refuse layouts the installed engine cannot read.

- **Optional native row delivery:** `RasFim.map_sloping_profiles()` and the
  prepared sloping context accept `row_stream_rows=1..4096` with
  `product_writer="native"`. Zero preserves the existing path. The engine
  must advertise the matching capability; cell-face, velocity, storage-area
  and reduction combinations are refused. Ownership and terrain remain
  resident, and Commander retains conservative memory admission.
- **Mapping engine floor:** mapping extras require
  `ras-commander-fast-map>=0.13.0,<0.14`. The engine release adds bounded
  TIFF writing and other measured performance paths without changing the
  ordinary 1D/mixed support guards. Historical benchmark results belong to
  their recorded builds and options. The Creek repeat-export difference
  remains unresolved; this release does not claim exactness on every model.
- **`PrecipMrms.to_dss` behaviour change (#801):** for MRMS QPE, the default
  HEC-Vortex route and `backend="shadow"` now refuse durations other than one
  hour (15M, 03H to 72H) with a `ValueError`, before the import starts and with
  nothing written. They also refuse a file name HEC-Vortex gives no period, such
  as `storm.grib2`. Both were written as PRECIPITATION, INST-VAL, with a D part
  only, and HEC-HMS has read this shape as no rain. Pass
  `allow_instantaneous_precip=True` to keep the previous output, with a warning.
  A file whose name would get a one-hour period, with another accumulation
  stated, is refused even then. Other GRIB2 files with their variable stated, and
  `VortexCli.import_gridded` called directly, are not affected.
- **`PrecipMrms.to_dss` backends (#801):** `backend="native"` and
  `backend="shadow"` use the optional `ras-commander-fast-dss` importer, which
  writes one-hour QPE only. The default stays `java`.
- **RadarOnly default variable (#801):** with no variable stated, the Java route
  reads the name from the file, so `RadarOnly_QPE_01H_altitude_above_msl` now
  works where the old default name failed, and it is the name used if the file
  cannot be listed. File names without the `MRMS_` prefix are recognized as
  RadarOnly.
- **`VortexCli.get_grib2_variables`:** adds an optional `jython_jar`.

### 0.113.0 — 2026-10-31

This minor release adds Rust mapping products and RAS Mapper's Final n
Values raster without HEC-RAS. It includes **7 change PRs** absent from
`v0.112.0`, plus the release-preparation PR; the CI runner change (#796) is
excluded from the count. Every new mapping path is opt-in through `RasFim`
and checks the engine's advertised capabilities at run time; existing
methods keep their numerical contracts.

- **Deterministic Rust inundation boundaries (#755):**
  `RasFim.map_inundation_boundaries()` and
  `RasFim.compare_inundation_boundaries()`. They are a deterministic contour
  method, close to RAS Mapper's polygons but not identical to them. This
  supersedes #709.
- **Storage areas as level pools (#757):** `storage_areas=True` on sloping,
  horizontal and whole-simulation mapping (Fast-Map
  `storage-area-level-pool/1`).
- **Velocity, derived products and duration (#758):**
  - velocity in every render mode;
  - D x V, D x V² and Froude, including `RasFim.map_derived_max()` (one pass
    over all output times);
  - duration by RAS Mapper's backward-window rule, without
    `allow_unqualified`.
- **Effective terrain without HEC-RAS (#788):**
  `RasFim.build_effective_terrain()` rebuilds RAS Mapper's multi-source
  terrain mosaic in Rust. Terrains with modifications are refused.
- **Final n Values without HEC-RAS (#786):**
  `HdfLandCover.export_final_mannings_raster()` writes the raster that RAS
  Mapper 7.0.1 *Export Raster* produces for "Final n Values", for pure 2D
  geometries. `estimate_final_mannings_raster` remains as the older
  estimate.
- **Engine floors (#795, #797):**
  - mapping extras: `ras-commander-fast-map>=0.12.0,<0.13`;
  - core HDF requirement: `ras-commander-fast-hdf>=0.3.0,<0.4`. Bridge API 11
    and engine API 10 are unchanged. 0.3.0 removes
    `export_geoparquet_ipc_files`, which ras-commander never called.
- **CI (#796):** the native HDF job runs on macos-15, because GitHub retires
  the macOS 14 image on 2026-11-02.

See the
[complete source comparison](https://github.com/gpt-cmdr/ras-commander/compare/v0.112.0...v0.113.0).

### Implementation notes (0.113.0)

**Qualification against native HEC-RAS 7.0.1** (pixel counts are valid
pixels; "0 / 0" is mask / float32 bit differences):

- Storage areas, Bald Eagle p07 and p04:
  - Max sloping, slopingPretty and horizontal: 0 / 0, for example 1,345,691 px
    on p07 sloping;
  - arrival and percent time at 0.5 ft: 0 / 0.
- Bald Eagle bridges p05:
  - WSE, Depth, Velocity, D x V, D x V², Froude (Max over 433 output times),
    arrival, duration and percent, in sloping and horizontal mode: 0 / 0.
- Davis p02:
  - masks are identical;
  - at most 5 velocity pixels differ, each within 2 ulp.
- Effective terrain, Bald Eagle Terrain50:
  - 197,179,058 px with 0 mask differences;
  - 8 values differ, at stitch-TIN corners where RAS Mapper's own exports
    disagree.
- Final n Values, Bald Eagle g01: 0 of 96,626,208 px differ.

Fast-Map 0.12 refuses `duration` together with `storage_areas=True`.

**Deterministic Rust inundation boundaries**

`RasFim.map_inundation_boundaries()` adds horizontal/plain-sloping zero-depth
contours, bbox/polygon clipping and bounded tile/timestep concurrency.
`RasFim.compare_inundation_boundaries()` generates native reference polygons
through the stored-map API or accepts retained exports, and reports complete
geometry differences and separate workflow clocks. The vector method is
explicitly distinct from native stored polygons; existing raster methods retain
their numerical contracts. See the [API](../native-mapping-engine.md#deterministic-inundation-boundaries)
and [qualification](fim-mapping-performance.md#deterministic-vector-boundary-qualification)
for terrain and engine prerequisites, measured differences and scope.

**FIM velocity, derived products and duration (needs a Fast-Map engine advertising the new capabilities)**

- `map_sloping_profiles(velocity=True)` accepts plain `slopingPretty`
  (`velocity_render_modes`), `velocity_depth="horizontal"` (RAS Mapper's
  horizontal-mode velocity) and `derived_products` (D x V, D x V^2, Froude;
  `rasmapper-depth-velocity-products/1`). The manifest gains
  `depth_x_velocity_tif`, `depth_x_velocity_squared_tif` and `froude_tif`.
- `RasFim.map_derived_max()` maps RAS Mapper's Max of those products in one
  pass over every stored output time (`reduce_max/1`).
- `map_whole_simulation` delivers duration without `allow_unqualified` when
  the engine advertises `duration_rule` `rasmapper-backward-window-recession/1`.
- Native HEC-RAS 7.0.1 qualification: see the
  [velocity table](../native-mapping-engine.md#sloping-velocity).

**Fast-Map 0.12 is the minimum mapping engine**

The `fim`, `fast-map`, `full` and `all` extras now require
`ras-commander-fast-map>=0.12.0,<0.13` (was `>=0.10.1,<0.12`). Fast-Map 0.12.0
adds storage-area level pools, the native effective terrain, RAS Mapper's
backward-window duration rule, velocity in every render mode and the Max
derived pass; Commander features that use them still check the engine's
advertised capabilities at run time. Existing user pins are not updated.

### 0.112.0 — 2026-10-31

This minor release includes **21 change PRs** absent from the published
`v0.110.3` source tag, plus the 0.112.0 release-preparation PR. Seven
test-only PRs (#769–#774, #781) and the `CITATION.cff` update (#784) are
excluded from the change count. Several readers now return data where they
used to return empty or placeholder results, so outputs change; see the
details below.

- **Readers now read what HEC-RAS stores:**
  - pump station summaries (#760), reference summaries (#762) and starting
    WSE boundaries (#763);
  - infiltration class parameters (#761), with unset (-9999) values no longer
    averaged (#767);
  - floodway encroachment, boundary and lateral-weir data (#764), with blank
    Method 4/5 targets kept visible (#768);
  - 2D BC-line conflicts (#765) and legacy land-cover layers (#776);
  - the unsteady initialization as the starting method, with each boundary
    screened (#775).
- **HEC-RAS 7.0.2:** `RasCmdr.compute_plan` and `RasPreprocess.preprocess_plan`
  run only the requested plan on 7.0.2, which otherwise computes every
  listed plan from a single-plan command line (the project's plan list is
  narrowed for the launch and restored afterwards). `702` versions and their
  `RasProcess.exe` resolve, and the terrain-export helper is rebuilt for the
  7.0.2 RAS Mapper API (#750).
- **Flow optimization works:** `RasFlowOptimization` now writes
  `Flow Ratio Mode`, so HEC-RAS really runs the trials, and it reads the
  stored trial table (#785).
- **Native `auto` mode covers more readers:**
  - unsteady storage-area time series through the identity-checked reader
    (#753);
  - metadata-only readers and the qualified projection check (#754);
  - soils raster statistics and the final Manning's n rasters, where a stored
    no-data n is now no data (#766);
  - three private HDF helpers (#780);
  - the flow-optimization trial table (#785).

  Native output is identical to h5py on every routed fixture.
- **Robustness and packaging:**
  - `ras_commander.geom` imports without Shapely (#777);
  - `affine>=3` is required with the FIM stack (#778);
  - native reference-point names may contain commas (#779);
  - native sessions under a folder are released before the folder is
    renamed, moved or removed (#782);
  - names pyflakes reported as undefined are now bound (#783).

The core HDF requirement becomes `ras-commander-fast-hdf>=0.2.5,<0.3`
(engine API 11, unchanged). Fast-HDF 0.2.5 adds a process-wide in-flight
decode budget (4 GiB by default; `RAS_FAST_HDF_DECODE_BUDGET_BYTES`). A read
it refuses is an `UnsupportedError` with `engine_code == "resource_limit"`,
from which `auto` mode falls back to h5py. The final release gate (all 11
stages; routed native-vs-h5py stages plus the suite in h5py, `auto` and
`required` modes) passed with 0 failures. See the
[complete source comparison](https://github.com/gpt-cmdr/ras-commander/compare/v0.110.3...v0.112.0).

### Implementation notes (0.112.0)

- **HEC-RAS 7.0.2 single-plan execution and terrain export (#750).** HEC-RAS
  7.0.2 ignores the selected plan in single-plan command-line launches and
  computes the project's listed plans in sequence. On an unpatched 7.0.2
  runtime, `compute_plan` and `preprocess_plan` temporarily expose only the
  requested plan for the launch and restore the original project file after
  the processes stop; a failed restore fails the call with the recovery
  paths. A locally installed patched frontend, recognized by its exact
  SHA-256, bypasses the guard; the library installs no vendor patch. `702`
  aliases and the version-matched `RasProcess.exe` resolve, and the genuine
  `HEC-RAS 7.0.2` temporary-HDF label is accepted after the native
  schema/readback checks. The packaged terrain-export helper selects the
  7.0.2 `SpatialIndex<int>.Add` overload at runtime; bounded exports on 6.6,
  7.0.1 and 7.0.2 are byte-identical. Steady plans, COM execution and
  Linux/Wine execution remain unqualified on 7.0.2.

- **`RasFlowOptimization` now really enables HEC-RAS flow optimization and
  reads the stored trial table.** `set_settings` / `enable_plan` /
  `copy_plan_with_optimization` did not write `Flow Ratio Mode`, so HEC-RAS
  ran the plan once with no optimization and `get_trial_results` returned an
  empty table. They now write `Flow Ratio Mode=Stage` (or `Flow` for flow
  targets; only the stage mode has been run). With it, HEC-RAS 7.0.1 ran and
  converged the trials. `get_settings()["enabled"]` is
  now true only when `Flow Ratio Mode` is Stage or Flow (previously any
  `Flow Ratio` key, which every shipped plan has). `get_trial_results` now
  reads the table HEC-RAS writes (`Results/Unsteady/Flow Optimization Hydro
  Scaling/Results` plus `Plan Data/Flow Ratio Optimization`) at full float32
  precision, with `source="hdf"`; converged/failed flags and `message` still
  come from the compute messages. It falls back to parsing compute messages
  when the table is absent. Columns are unchanged. The reader now runs
  natively in `auto` mode (native output identical to h5py).

- **`GeomMesh.fix_bc_conflicts` documentation now states its limit.** It reads
  and writes the old per-area `Geometry/2D Flow Areas/<area>/BC Lines`
  layout, so on HEC-RAS 6.x/7.x geometry HDFs it finds no conflicts and
  changes nothing; use `detect_bc_conflicts` for detection. No behaviour change.

- **`HdfLandCover.estimate_final_mannings_raster` and
  `compute_final_mannings_raster` run natively in `auto` mode, and stored
  no-data Manning's n is now no data.** A class whose stored Manning's n is a
  no-data value (NaN, -9999 in current layers, float32 max in legacy layers:
  the `NoData` class, and every class of a legacy combined layer such as
  Muncie `LandCoverCombined`) used to be written into the raster as that
  number (for example 3.4e38). Those pixels are now no data, like unmapped
  pixels: 0.0 in the returned array and the GeoTIFF's nodata value (-9999).
  The geometry-extent fallback now reads `Geometry@Extents` through the native
  reader. Native output (array and written GeoTIFF) is identical to h5py on all
  32 public geometry/land-cover pairs of the HEC-RAS 6.2-7.0 examples
  (BaldEagleCrkMulti2D, Muncie, Weise_2D) and their 6.6/7.0.1 re-runs.
- **`HdfLandCover.get_landcover_raster_map` reads legacy land-cover layers.**
  Legacy RAS Mapper layers, still shipped in the HEC-RAS 7.0 example projects
  (Muncie `LandCover/*.hdf`, Weise_2D `LandCover.hdf`, the 6.1 BaldEagle
  `LandUse.hdf`), store their classes as parallel `IDs`, `Names` and
  `ManningsN` arrays and no `Raster Map`. The method used to log "No Raster
  Map" and return `None` for them, so `estimate_final_mannings_raster` and
  `compute_final_mannings_raster` returned `None` on those projects. It now
  maps each stored ID (the pixel value) to its name and stored Manning's n;
  arrays of different lengths are refused. Native output is identical to h5py
  on all six public legacy layers.
- **`HdfInfiltration.get_soils_raster_stats` runs natively in `auto` mode.**
  Its reads were already the real layout (the soils layer's `Raster Map` and
  its raster); the routed equivalence case used to pass the infiltration layer
  as `soil_hdf_path`, so no fixture qualified it. The case now passes the
  project's soils layer, and on the public HEC-RAS 7.0 BaldEagleCrkMulti2D
  example (geometry g02, `Hydrologic Soil Groups.hdf`) native output is
  identical to h5py (seven soil groups). Values are unchanged.
- **`HdfInfiltration.calculate_weighted_parameters()` no longer averages
  unset values.** HEC-RAS layers store `-9999.0` for a parameter that is not
  set (for example `Residual Soil Water Content` and `Pore Size Distribution
  Index` in 7.0.1 Green-Ampt layers), and weighting produced values such as
  `-4999.475`. A parameter is now left out of the result, with a warning, when
  any contributing class has it missing, NaN or `-9999.0`. When no class
  contributes (no parameter sets, no matching mukey, or a total `Percentage`
  that is not positive) it now returns an empty dict with a warning instead of
  `0.0` for every key (the legacy keys when `infiltration_params` was empty).
  `get_infiltration_parameters()` still returns the stored values unchanged.

- **Floodway encroachment parameters no longer hide blank Method 4/5
  targets.** A blank target at one node was dropped, so the other nodes' value
  was reported as the profile's `target_surcharge`. It is now omitted when any
  Method 4/5 node lacks a target, and the result carries `targets_complete`
  and `nodes_missing_target` (river, reach, node, method).
- **Unsteady starting method is the initialization; every boundary is
  screened (behaviour change).** For unsteady plans
  `HdfPlan.get_starting_wse_method` now sets `method` from the stored
  `Initial Conditions` `Startup Mode` (`"Computed"`: initial flows plus
  backwater and warm-up; `"Restart File"`, with `restart_file`; `"Unknown"`
  when HEC-RAS 5.0.x stored none) instead of from the outlet boundary, and
  adds `warmup_steps`. Boundaries stay in `boundaries`; unsteady results no
  longer carry an aggregate `slope`. `CheckProfiles` reports `PF_IC_00` only
  when the initialization is unknown, and screens each boundary separately
  (`PF_IC_02` per normal-depth slope, with river, reach, station and
  location), so differing slopes no longer switch the check off. Steady
  results are unchanged.
- **Three internal HDF readers now run natively in `auto` mode, values
  unchanged.** The precipitation-ratio preflight used by the
  `RasUnsteady` gridded-precipitation writers (it reads the `Ratio`
  attribute that HEC-RAS stores on
  `Event Conditions/Meteorology/Precipitation`), the container worker's
  prepared-HDF simulation window check, and the RASMapper land-cover
  postcondition (`IDs` / `Raster Map` class IDs) no longer force h5py.
  Native output is identical to h5py on land-cover layers from the HEC-RAS
  6.5, 6.6 and 7.0 example projects and a 7.0.1-authored layer,
  a HEC-RAS 7.0.1 prepared `.tmp.hdf`, and HEC-RAS 7.0.1 unsteady and plan
  HDFs carrying a precipitation `Ratio`. No behaviour change.

- **`HdfPump.get_pump_station_summary` now returns real data.** It used to
  read `/Results/Unsteady/Summary/Pump Station`, which HEC-RAS never writes,
  so it always returned an empty DataFrame. It now returns one row per pump
  station derived from the stored `DSS Hydrograph Output` pump time series
  (`Pumping Stations/<station>/Structure Variables`): stored max/min flow,
  headwater and tailwater stage with the time of each, start/end time, sample
  count, maximum pumps on, and the stored `Highest Elev Pump Line` (NaN where
  HEC-RAS omits it). Unrecognized layouts raise `ValueError`; files without
  pump results still return an empty DataFrame. It now runs natively in
  `auto` mode (native output identical to h5py on 6.6 and 7.0.1 pump plans).
- **`HdfResultsPlan.get_reference_summary` now returns real data.** It used
  to read `Base Output/Summary Output/Reference Lines|Points`, which HEC-RAS
  never writes, so it always returned an empty DataFrame. It now derives the
  summary from the stored reference time series (the same series
  `get_reference_timeseries` returns): one row per reference feature,
  variable and statistic (`Maximum`/`Minimum` of the stored samples) with the
  stored time of first occurrence. The columns are now `Reference`,
  `Mesh Name`, `Variable`, `Statistic`, `Value`, `Time` and `Units`. Plans
  without reference output still return an empty DataFrame. It now runs
  natively in `auto` mode (native output identical to h5py on 6.3.1, 6.6, 7.0
  and 7.0.1 plans).

- **`HdfPlan.get_starting_wse_method` returns real boundary conditions
  (behaviour change).** It looked for plan attributes HEC-RAS never writes and
  returned `method='Unknown'` for every real plan. It now reads the unsteady
  water-surface boundaries (normal depth slope, rating curve, stage
  hydrograph) from `Event Conditions/Unsteady/Boundary Conditions` in the plan
  HDF, and for steady plans the `.f##` flow file named by the HDF (with the
  plan file's flow regime choosing downstream/upstream boundaries). The
  result adds `boundaries`, `source` and `startup_mode`; `slope`/`wse` are set
  only when all selected boundaries agree, and the old Plan Information
  `regime` lookup is replaced by the steady plan file's regime line.
  `CheckProfiles` no longer reports `PF_IC_00` for unsteady plans whose
  boundaries are readable, and its `PF_IC_02` slope screen now runs. The
  method is native-qualified (73 native-identical route-2 fixtures).
- **`HdfInfiltration.get_infiltration_parameters()` reads real infiltration
  layers.** It used to look for a root `Infiltration Parameters` table that
  HEC-RAS never writes, so on every real layer it raised `KeyError`. It now
  returns the matching row of the layer's `Variables` table (keyed by class
  `Name`). **The returned keys changed** to the HEC-RAS parameter names of the
  layer's method (for example `Maximum Deficit`, `Initial Deficit`,
  `Potential Percolation Rate` for Deficit and Constant; `Curve Number`,
  `Abstraction Ratio`, `Minimum Infiltration Rate` for SCS). The old keys
  `Initial Loss (in)`, `Constant Loss Rate (in/hr)` and `Impervious Area (%)`
  are not stored by HEC-RAS and are no longer returned. Layers built from land
  cover and soils key rows as `"<land cover> : <soil>"`; a bare soil class
  raises `ValueError` there. `calculate_weighted_parameters()` now averages the
  keys it is given. The method is qualified for native reads (identical to
  h5py on the corpus layers).

- **Floodway check reads encroachment, boundary and lateral-weir data where
  HEC-RAS stores it (behaviour change).** Three `CheckFloodways` helpers read
  HDF groups HEC-RAS never writes and returned nothing for every real plan.
  Encroachment parameters now come from the plan file (`RasFloodway`) and
  `FW_BC_*` from the steady flow file (`RasSteady`), both found next to the
  plan HDF; `FW_BC_01` (floodway Known WS differs from base, INFO) is now
  emitted, and `FW_BC_02`/`FW_BC_03` carry river, reach and value.
  `FW_LW_01` uses the `Geometry/Structures` lateral rows and `FW_LW_02` the
  steady `Lateral Structures/<name>/Structure Variables` (`Total Flow` versus
  `Flow HW US`). Missing text files or results produce no message, as before;
  `FW_EM_08` still cannot run (no known iteration-limit field). The helpers
  are native-qualified.
- **`GeomMesh.detect_bc_conflicts()` reads real HEC-RAS geometry.** It used to
  look for per-area `2D Flow Areas/<area>/BC Lines/<name>/Coordinates` groups
  that HEC-RAS never writes, so it returned an empty list for every real file.
  It now reads the BC lines from `Geometry/Boundary Condition Lines`
  (`Attributes` `Name`/`SA-2D`/`Type`, `Polyline Info`/`Parts`/`Points`). It
  finds perimeter faces by their ghost cell (`Faces Cell Indexes` at or above
  the area's `Cell Count`, including `Faces Perimeter Values` points), and can
  now report real conflicts. **`bc_types` now holds the geometry line type as
  stored (`External`/`Internal`).** `normal_depth_bc` is filled from a plan
  HDF's `Event Conditions` Normal Depth entries; it is `None` for a geometry
  HDF, which does not record the hydraulic boundary type. The method is
  qualified for native reads (identical to h5py on 105 real files).
  `fix_bc_conflicts()` is unchanged and still reads the per-area layout.

- **DSS shadow mode labels HEC's DSS6 "no data" rule.** When a native read
  raises not-found, `RasDss` shadow mode repeats it with dss-commander's
  opt-in `no_data="refuse"` and logs a refusal as
  `D4 HEC DSS6 no-data rule (native refusal, status 4)`. Returned results are
  unchanged. The Java window cut keeps stored NaN values, as heclib's
  `ztsTrim` does. Wheels without `DssNoDataError` keep the previous labels.

### 0.110.3 — 2026-10-29

This patch release includes **20 change PRs** absent from the published
`v0.110.2` source tag, plus the 0.110.3 release-preparation PR. The old
0.110.2 release merge (#735) is housekeeping and is excluded from the change
count. The comparison baseline is the published tag, rather than PR merge
dates; this also captures the DSS work that was not in that tagged source.

- **FIM catalogs and Fast-Map 0.11:** bounded reach/timestep scheduling (#739),
  retained mapping state and optional native TIFF delivery (#741), and the
  multi-watershed recipe plus compatible dependency range (#748).
- **Mapping inputs and native helpers:** terrain export diagnostics (#725),
  temporary-HDF face-table qualification (#728), native helper CPU limits
  (#729, #738), writable private result staging (#730), horizontal extent
  qualification (#731), the polygon-capable engine floor (#736), sloping
  terrain-CRS overrides (#744), and invalid-cell policies across horizontal,
  whole-simulation and comparison mapping (#745).
- **HDF and fluvial-pluvial paths:** extensible-array read qualification (#737),
  Fast-HDF 0.2.4 as the minimum HDF engine (#740), and pandas 3 classification
  dtype parity (#743).
- **Other library updates:** native/shadow DSS reads (#592), paired-data and
  native grid/file-version routes (#718), modern USGS retrieval (#726), early
  refusal of oversized direct soils inputs (#732), and portable plugin
  generation/marketplace notification fixes (#747).

The mapping extras accept `ras-commander-fast-map>=0.10.1,<0.12`; install
0.11.0 for retained hydraulic/window caches and native TIFF delivery. The
core HDF requirement is `ras-commander-fast-hdf>=0.2.4,<0.3`. Capabilities
remain checked at runtime, and existing user pins are not silently updated.
See the [catalog recipe](../native-mapping-engine.md#build-jobs-from-a-watershed-layer) and
[complete source comparison](https://github.com/gpt-cmdr/ras-commander/compare/v0.110.2...v0.110.3).

### Implementation notes

**Multi-polygon/timestep catalog guidance and Fast-Map 0.11 compatibility**

The catalog guide now shows how to select individual watersheds from one
vector layer, supply different ordered timestep lists, choose reuse or
parallel workers, budget per-worker memory and inspect partial results.
The `fim` and `fast-map` extras accept Fast-Map 0.11 alongside 0.10.1. Version
0.11 adds the retained-state and native-writer capabilities; inspect advertised
flags before selecting them.
See the [catalog recipe](../native-mapping-engine.md#build-jobs-from-a-watershed-layer).

**Retained reach mapping state and optional native raster delivery**

Prepared sloping contexts and catalogs accept bounded hydraulic and window
cache ceilings. Capable Fast-Map 0.11 engines reuse reconstructed timesteps
across reaches and retain multiple terrain/ownership windows. Passed geometry
validation is reused only for identical immutable cell subsets. Source changes
still invalidate the context; complete hydraulic topology is retained.

`product_writer="native"` opts into terrio LZW GeoTIFF encoding on prepared
sloping calls and sloping catalogs. It preserves the raster grid, masks and
float32 values, requires an advertised engine capability, and currently
excludes templates, floodplain polygonization and velocity. Rasterio remains
the default. Catalog telemetry samples known owned processes at 100 ms and
refreshes descendant discovery at 500 ms to reduce Windows monitoring cost.
The memory guard remains sampled, with its cadence and CPU cost recorded.

**Bounded reach/timestep FIM catalogs**

`RasFim.map_catalog()` batches known timestep lists per reach, retains compatible
prepared inputs/native sessions, and schedules optional independent workers
under shared CPU-affinity and planned-memory budgets. Results preserve job and
timestep order, including duplicate selectors, in the declared
`fim_catalog_manifest` schema. Atomic receipts retain acknowledged products on
cancellation/failure; uncommitted products and owned workers are cleaned up.

Prepared sloping contexts now support `native_session=True` (default on capable
engines). HDF staging uses bounded contiguous-timestep reads; horizontal catalog
tables assign columns directly instead of repeatedly merging profile tables.
Mapping arithmetic, AOI inclusion and depth thresholds are unchanged.
See the [catalog API](../native-mapping-engine.md#schedule-reachtimestep-catalogs) and
[measured scope](fim-mapping-performance.md#reach-timestep-catalog-throughput).

**Fast-HDF 0.2.4 is the minimum HDF engine**

The core dependency and the `fast`/`fast-hdf` extras now require
`ras-commander-fast-hdf>=0.2.4,<0.3` (was `>=0.2.3,<0.3`). 0.2.4 restores the
speed of `HdfResultsXsec.get_ref_lines_timeseries` and `get_xsec_timeseries`
in `auto` and `native` mode, which 0.2.2 and 0.2.3 had slowed (fast-HDF #32;
values were never affected). It also enables the columnar PMTiles properties
of #715, which remain capability-detected. The 0.2.4 file-type and pipe-network
readers are Rust-only and not used by Commander.

**Fluvial-pluvial `classification` dtype is the same on every engine under pandas 3** (#743)

With `min_polygon_area_acres`, `engine="native"` built its classification
labels as `object`, while the Python reference uses the pandas default for
strings (`object` on pandas 2, `str` on pandas 3). On pandas 3 the native and
`auto` results therefore had an `object` `classification` column where `h5py`
had `str`. The native path now builds the labels as the reference does; values
and geometry are unchanged, and pandas 2 results are unchanged.

**Terrain-CRS override for sloping mapping** (#744)

`RasFim.map_sloping_profiles()` and `prepare_sloping_model()` accept
`terrain_crs_fnv1a64`, with the same validation as `map_profiles()`. Terrains
whose WKT the engine cannot map to an EPSG code, such as Davis 7.0.1's
`PROJCS["unknown", ...]`, can now be mapped directly, without an EPSG copy.
The manifest records the accepted identity as `terrain_crs_identity`. See
[FIM](../native-mapping-engine.md).

**Invalid-cell policy for horizontal, whole-simulation and comparison mapping**

`RasFim.get_cells_from_plan_hdf()`, `map_horizontal_profiles()`,
`map_whole_simulation()` and `compare_with_rasmapper()` take `invalid_cells=`,
with the values, default (`"repair"`) and `fim-invalid-cells/1` manifest record
of sloping mapping (#733). A mesh with self-intersecting cell rings now maps
instead of raising `MeshCellPolygonError`. `"raise"` keeps the refusal, but only
when the AOI (or the whole mesh, without one) intersects an affected cell.

- Strict assembly still runs first. The policy applies only when strict
  assembly refuses the mesh, so valid meshes produce identical polygons and
  products.
- `get_cells_from_plan_hdf()` fixes ownership. A split cell is one MultiPolygon
  row, and the policy and cells are in `attrs["fim_invalid_cells"]`.
  `map_horizontal_profiles()` must be called with the same value.
- `compare_with_rasmapper()` keeps omitted and consumed cells in the compared
  footprint, and records `invalid_cells` in `comparison.json`.
- Step 05 `map_profiles()` and `prepare_profile()` refuse tables with rebuilt
  cells (`FimUnsupportedError`).

On Glaise Creek p01, `repair` reproduced native HEC-RAS 7.0.1 horizontal depth,
and whole-simulation arrival time and percent inundated, on every pixel of
three windows around the cells. See
[Invalid cell polygons](../native-mapping-engine.md#horizontal-whole-simulation-and-comparison-mapping).

**Native fluvial-pluvial polygons on meshes with invalid cells**

`HdfFluvialPluvial.generate_fluvial_pluvial_polygons` no longer falls back to
Python when some cells have invalid source geometry.

- Classification runs natively on the cells the Python reference keeps (the
  induced subgraph without the cells it omits).
- The reference's own dissolve (and, with `min_polygon_area_acres`, its swap)
  then builds the regions over the same h5py cell polygons. Native ring
  assembly is not used for such meshes.
- The result is identical to `engine="h5py"`: columns, dtypes, values and WKB.

On the 582,934-cell Glaise Creek p01 model (three self-intersecting cells),
`auto` took 133 s (Python) and now takes 79 s, with identical output. Meshes
without invalid cells are unchanged. With `diagnostics=True`,
`attrs["fluvial_native"]["geometry"]` records `assembly="reference_dissolve"`
and the cells.

**Fast-Map 0.10.1 is the minimum mapping engine** (#736)

The `fim`, `fast-map`, `full` and `all` extras now require
`ras-commander-fast-map>=0.10.1,<0.11` (was `>=0.8,<0.11`). 0.10.1 is the first
release with the `global-terrain-lattice/1` polygon AOI mask that Commander
requires since 0.110.2; with the old floor pip could keep 0.8.0, and polygon AOIs
then failed at run time. The FIM container example now pins 0.10.1.

**Opt-in native and shadow read backends for RasDss** (#592)

- `RasDss.backend` (`"java"`, `"native"` or `"shadow"`) and
  `RasDss.get_backend()` select how catalogs and time series are read. The
  `RAS_COMMANDER_DSS_BACKEND` environment variable overrides the attribute.
- `native` reads DSS6 and DSS7 through the optional `dss-commander` package
  without a JVM; `shadow` runs both readers and logs every difference.
- `java` stays the default, and writes stay on Java. Intended differences are
  listed in [DSS Read Backends](../user-guide/dss-native-backend.md).

**RasDss reads paired data on every backend; typed errors for grids and file version** (#718)

- `RasDss.read_paired_data(dss_file, pathname, *, ignore_d_part=True, dtype="stored")`
  is new. It returns every curve as a DataFrame (ordinate index, one column per
  curve, stored `float32`/`float64` precision) with labels, units, types,
  parameters and precision in `attrs`, on the `java`, `native` and `shadow`
  backends.
- `RasDss.get_file_version()` now follows `RasDss.backend`.
- `RasDss.read_grid()` gains a keyword-only `allow_unqualified_native` argument
  and a gated native route. Under `native` it raises `DssCapabilityError` until
  the native engine advertises qualified grid CRS strings. `shadow` always
  returns Java's grid. The result dictionary gains the additive key
  `row_order="south_up"`; existing keys are unchanged.
- `RasDss.get_capabilities()` is new and reports the per-backend support matrix.
- Typed exceptions are exported from `ras_commander.dss`. Each keeps the builtin
  previously raised for its condition: `DssPathnameNotFoundError` (`ValueError`),
  `DssRecordTypeError` (`TypeError`), `DssInvalidFileError` (`ValueError`),
  `DssReadError`, `DssCapabilityError` (`NotImplementedError`).
- Defaults are unchanged: `java` remains the default backend, and writes stay
  on Java. See [DSS Read Backends](../user-guide/dss-native-backend.md).

### v0.110.2 (October 2026)

**For FIM users**

- `RasFim.map_sloping_profiles()` and `prepare_sloping_model()` take
  `invalid_cells=`, default `"repair"`. A mesh with self-intersecting cell
  rings now maps instead of raising `MeshCellPolygonError`; pass
  `invalid_cells="raise"` to keep the old refusal.
- `fim_manifest.json` (and `attrs["invalid_cells"]`) gains an `invalid_cells`
  record, schema `fim-invalid-cells/1`, with the policy, a count and one entry
  per affected cell. Each entry's `action` is `repaired`, `convex_hull`,
  `omitted`, `overlap_trimmed` or `overlap_consumed`, and `pieces` gives the
  number of polygon pieces the cell kept (0 when it owns no pixels).
- Polygon AOIs need Fast-Map **0.10.1** or later (`global-terrain-lattice/1`);
  older engines raise rather than use the old edge rule. Bbox AOIs and
  unbounded mapping still work on Fast-Map 0.8.0. The `fim`/`fast-map` extras
  now accept `ras-commander-fast-map>=0.8,<0.11`.

The `ras-commander-fast-hdf` requirement is unchanged (`>=0.2.3,<0.3`); every
change below works with the published 0.2.3 engine. Columnar PMTiles
properties (#715) are capability-detected and take effect only with a later
engine release; 0.2.3 receives the equivalent lists.

**DSS files are released when a Java-bridge call returns** (#727)

With HEC Monolith, `HecDss.done()` only drops the bridge's file-cache
reference. The native file stayed open, with its DSS locks held, until a
deferred close ran a few seconds later. During that window other programs
could refuse to write the file, and Windows could not rename or delete it.
`RasDss.get_catalog()`, `read_timeseries()`, `read_grid()`,
`write_timeseries()` and `write_grid_timeseries()` now also close the file
through `HecDSSFileAccess.close(path, True)`, using the same resolved path
string that opened it. A failed release is logged at DEBUG and never masks the
call's own error. Public signatures and return values are unchanged.

**Crop-invariant polygon AOI edges** (#722)

Horizontal/sloping masks use global source pixel coordinates and an explicit
half-open edge rule, eliminating crop-origin differences at pixel-center
boundary ties. Polygon mapping requires Fast-Map's
`global-terrain-lattice/1` capability (0.10.1+); older engines raise rather than
silently use the old coverage. Unbounded/same-CRS bbox compatibility remains.
The NumPy reference and bbox planning use the same normalized convention.
This intentionally changes legacy edge inclusion, while leaving hydraulic
cell ownership and surface arithmetic unchanged. See the
[AOI contract](../native-mapping-engine.md#global-terrain-lattice-aoi-coverage).

**Sloping maps no longer fail a whole mesh for one invalid cell** (#733)

`RasFim.map_sloping_profiles()` and `prepare_sloping_model()` previously
refused a mesh with any self-intersecting cell ring (`MeshCellPolygonError`),
whatever the AOI. They now take `invalid_cells="repair" | "hull" | "omit" |
"raise"`. The default, `"repair"`, maps the cell's polygonized face regions
that no valid cell owns. Overlapping neighbours are resolved by cell ID: split
cells keep every piece, and fully overlapped cells own no pixels. `"raise"`
keeps the strict refusal, scoped to AOIs that intersect an affected cell.
Affected cells and actions are recorded under `invalid_cells` in
`fim_manifest.json` and `attrs["invalid_cells"]`. Valid meshes are unchanged.

Around three Glaise Creek cells, the default reproduced native RAS Mapper 7.0.1
sloping Max pixels and `"omit"` left 22 holes. That is limited evidence, not
general equivalence. Horizontal, whole-simulation and comparison mapping remain
strict. Published fast-hdf 0.2.3 already provides the non-strict assembly; no
engine release is needed. See
[Invalid cell polygons](../native-mapping-engine.md#invalid-cell-polygons).

**FIM: priority-1 terrain source, whole-simulation products and velocity** (#724)

`RasFim.top_priority_terrain_source()` identifies a registered terrain's
priority-1 source TIFF from its `Priority` attributes or VRT order.
`map_sloping_profiles()`, `map_horizontal_profiles()` and the new
`map_whole_simulation()` accept `terrain_hdf=` to map on that TIFF without a
RAS Mapper terrain export. `map_whole_simulation()` writes arrival time and
percent time inundated (duration opt-in), and `map_sloping_profiles(velocity=True)`
adds a `velocity_tif` manifest column. All need a Fast-Map engine that
advertises the matching methods; engine refusals raise `FimUnsupportedError`,
and storage-area plans are refused. Products are qualified against RAS Mapper
output on Davis p02 and BaldEagleCrkMulti2D bridges p05 for pure 2D FIM
library creation. See [the FIM guide](../native-mapping-engine.md#map-on-the-priority-1-terrain-source-no-terrain-export).

**Columnar PMTiles properties** (#715)

`fast_hdf.export_mesh_pmtiles()` builds its property columns as NumPy arrays
(`mesh_name` as a categorical, result columns gathered by cell ID, masked where
a mesh lacks the column) and `fast_hdf.export_pmtiles()` passes typed arrays,
`(values, valid)` pairs and `{"codes", "categories"}` columns to an engine
that reads them without a Python object per value. Support is detected by
capability; older engines receive the equivalent lists, and the archives are
byte-identical either way. On Bald Eagle p07 (87,039 cells, 15 columns,
z10-14) Python preparation drops from 2.9 s to 0.4 s and peak working set from
400 MiB to 352 MiB. See [HDF API](../api/hdf.md).

**Caller-supplied cell WSEL profiles for native sloping mapping** (#710)

`RasFim.map_sloping_profiles()` and `prepare_sloping_model()` now accept
`wsel_profiles=`, a wide DataFrame keyed by `mesh_name` and `cell_id`, instead
of HDF Max/timestep selectors. Complete physical/ghost coverage is required;
NaN explicitly means dry. The original HDF still supplies geometry and
hydraulic properties, and the caller independently selects one mapping TIFF.
Existing defaults are unchanged, and Fast-Map 0.8.0 needs no rebuild. See the
[input and installation contract](../native-mapping-engine.md#supply-cell-wsel-profiles) and
[selector-equivalence evidence](fim-mapping-performance.md#caller-supplied-wsel-qualification).

**Native fluvial-pluvial boundary on meshes with invalid cells** (#708)

`HdfFluvialPluvial.calculate_fluvial_pluvial_boundary` no longer refuses the
native engine when some cells have invalid geometry (for example
self-intersecting rings). The Python reference leaves a cell out when its faces
polygonize to nothing, and with it every cell pair it belongs to. The native
path now decides this for each invalid cell with the reference polygonizer's
own rule and drops those pairs, so the lines are identical to the reference's.
On a 582,934-cell FEMA eBFE model with three self-intersecting cells, `auto`
took about 92 s (Python fallback) and now takes about 18 s, with identical
output. `generate_fluvial_pluvial_polygons` still uses the Python reference for
such meshes. With `diagnostics=True`, `attrs["fluvial_native"]` lists the
omitted cells as `reference_omitted_cells`.

**Bounded memory in depth raster exports** (#716, #719, #720)

`HdfResultsMesh` max-depth and timestep depth exports interpolate in blocks of
at most 262,144 pixels and write bounded windows straight to the GeoTIFF, so
neither the query grid nor the complete output raster is held in memory.
Multi-timestamp linear/cubic exports reuse one triangulation per call. Pixels,
masks, profiles, tags and overviews are unchanged. On a synthetic
4096 x 4096 export, peak memory fell from about 752 MiB to 191 MiB for the
query step, and the writer from 306 MiB to 246 MiB; four linear timestep
exports on BaldEagleCrkMulti2D p05 went from 1.2 s to 0.47 s.

**HEC-RAS 7.x geometry refresh and empty-area bootstrap** (#721)

Stale 7.x geometry HDFs no longer fail derived-product invalidation.
`GeomMesh.generate(recompile_via_rasexe=True)` now bootstraps computation
points for an area left empty by a perimeter edit before regenerating the mesh.
Preprocessing process inventory recovers names of unnamed processes, so
unrelated processes no longer block handoff.

**Large soils layers** (#723)

`RasMap.add_soils_layer()` filters source polygons to the buffered extent and
rasterizes aligned tiles of at most 10 million cells into one native soils
layer, avoiding the RasMapperLib confirmation dialog above 100 million cells.
`list_soils_layers()` now reads the HDF's `LC Type`, so custom-named soils
outputs are no longer classified as land cover.

### v0.110.1 (October 2026)

**Faster mesh results, cell polygons and native fluvial-pluvial analysis** (#699)

Python overhead that dominated several public HDF calls on large models is
removed; results are unchanged (values, dtypes, index, column order, attrs, CRS
and geometry WKB) in `h5py`, `auto` and `native` mode.

- `HdfFluvialPluvial.calculate_fluvial_pluvial_boundary` and
  `generate_fluvial_pluvial_polygons` (native path): the snapshot handed to the
  Rust kernels is built with NumPy instead of per-face and per-cell Python
  loops (BaldEagleDamBrk.p07, 87,039 cells: about 6.9 s to 0.9 s).
- `get_mesh_max_ws`, `get_mesh_max_face_v`, `get_mesh_summary` and the other
  summary readers: geometry is joined by position when it is provably in the
  same order (the key merge remains the fallback), summary times are converted
  once per distinct value, and `mesh_name` columns are built without Python
  lists.
- `HdfMesh.get_mesh_cell_polygons` (native): large meshes are built and
  validated in chunks on worker threads; `get_mesh_cell_faces` and
  `get_mesh_cell_points` concatenate per-mesh arrays.
- Eager `get_mesh_timeseries` finds the trimmed rows without comparing the
  whole array; CRS strings are parsed once per process.

Proven identical on all 139 release-gate fixtures (6,038 result digests in
three modes) and by release gate route1/route2 (every record identical). The
`ras-commander-fast-hdf` requirement is unchanged (`>=0.2.3,<0.3`).

**Mapping engine moved to its own crate and wheel** (#698)

The Rust mapping engine is now maintained in
[ras-commander-fast-map](https://github.com/gpt-cmdr/ras-commander-fast-map),
published as a Rust crate and Python binary wheel of the same name. The `fim`
extra installs its Windows/Linux x64 wheel; `fast-map` installs the engine alone.
The `ras2fim-batch` command, request/method contracts and `RasFim` signatures
remain compatible. Commander also locates the installed package's executable
when its scripts directory is absent from `PATH`.

Engine source, release CI and retained wheels move out of this repository;
Commander keeps model preparation, public APIs, delivery, comparisons and
cross-platform integration tests. The 0.8 extraction preserves numerical-module
fingerprints and makes no new performance claim. The
[mapping guide](../native-mapping-engine.md) links source, crate, wheel setup,
release provenance and qualification. Preparing missing corners still requires
explicit Windows/pythonnet/HEC-RAS preparation; that operation is not Rust-native.

### v0.110.0 (October 2026)

**Depth-weighted sloping FIM mapping** (#694)

The optional 0.8.0 mapping engine adds
`RasFim.map_sloping_profiles(..., render_mode="slopingPretty", use_depth_weighted_faces=True)`
and stored corner-elevation inputs. `RasFim.prepare_corner_elevations()` explicitly
prepares a fresh native cache on Windows/HEC-RAS 7.0.1 when the plan lacks them;
mapping then runs without HEC-RAS on Windows/Linux. Cache provenance is verified
and watched by prepared contexts. Bbox/polygon constraints and bounded timestep
concurrency remain available. Native cell-face donor history is preserved across
pixel batches, including predecessors outside an output mask.

Weighted/shallow Max Depth/WSE comparisons match complete masks and float32 bits
on five real models. Measured mapping ratios range from 1.78× to 7.34× under the
reported workflow scopes. See the [per-model table and qualification limits](fim-mapping-performance.md#depth-weighted-sloping-faces-engine-08).
Updated Windows/Linux test wheels, hashes, API usage and benchmarks are included.
The original source terrain grid/tile layout must be preserved for cell-face
matching; arbitrary retiled rasters and multi-source mosaics are unqualified.

`RasFim.map_sloping_profiles` reads stored corner elevations with
`HdfMesh.get_mesh_corner_elevations`, which reads natively with the required
`ras-commander-fast-hdf>=0.2.3,<0.3` (unchanged from 0.109.0). The optional
mapping engine (`ras2fim-engine` 0.8.0, Windows and Linux x86-64) was installed
separately from the [bundled wheel snapshot](https://github.com/gpt-cmdr/ras-commander/tree/c7f910139af3c4df18ae421473dfbebbcf85fec5/wheels)
and was not published to PyPI at that release. For the external package's
current installation, see [Native mapping engine](../native-mapping-engine.md).

**Documentation**

- New [Native mapping engine](../native-mapping-engine.md) page; the native
  engine page covers the HDF and mapping engines and the DSS roadmap.
- FIM navigation no longer produces duplicate HTML IDs.
- Measured geometry timings for 0.109.0 (#696): `HdfResultsMesh.get_mesh_max_face_v`,
  convenient and fast output, before and after, in h5py, auto and native mode.
  See [Geometry: convenient or fast](../native-hdf-engine.md#geometry-convenient-or-fast).

### v0.109.0 (October 2026)

**Native engine 0.2.3 required**

ras-commander now requires `ras-commander-fast-hdf>=0.2.3,<0.3` (bridge API
11, unchanged). Engine 0.2.3 adds the two native reads used below: mesh corner
ground elevations and mesh face lines as packed buffers. Both are detected at
run time, so an older 0.2.x engine still works and those two reads fall back
to h5py/NumPy.

Qualified with the release equivalence gate on Windows (pandas 2.3.2, numpy
2.3.3, h5py 3.14.0) against today's previous `main` with engine 0.2.2: every
stage has the same pass and skip counts, except route 2, which gains the 140
new corner-elevation cases (13,057 tests, previously 12,917). No result,
outcome or refusal changed in any of the 28,447 compared records. 190 records
read differently and give identical results: the face-line readers read the
packed face lines, and `FacePoints Elevation` is now read through the new
typed family.

**Mesh corner elevations: what was qualified.** Both stored layouts are read.
The RASMapper mapping cache was qualified on two caches that RASMapper 7.0.1
copied from an existing `FacePoints Elevation` (Muncie p03,
BaldEagleCrkMulti2D p15). It was also checked on one cache that RASMapper
7.0.1 computed from terrain because the geometry lacks the dataset: the
HEC-RAS 6.6 Davis example, plan p02, which has 2,851 and 25 corners.
`get_mesh_corner_elevations` reads that cache natively, bit-identical to h5py,
with the plan's corner counts. When the cache's terrain date differs from the
date the mesh was preprocessed against, the result is reported as `"stale"`
with no values, in both backends. The maintainer's own Davis/Bald Eagle caches
and the Spring River/Spring Creek projects were not available for this check.

**Rust sloping FIM mapping (`RasFim.map_sloping_profiles`)**

`RasFim.map_sloping_profiles()` maps depth and water-surface rasters with the
optional Rust mapping engine using RASMapper's Sloping (Cell Corners)
interpolation; plain sloping is the default, and unweighted Cell Corners + Cell
Faces and shallow-to-horizontal selection are explicit options.
`RasFim.prepare_sloping_model()` keeps staged inputs for repeated reach
requests. The horizontal method now applies native binary32
`WSE >= float32(terrain + 0.001)` before depth subtraction, fixing pixel
visibility at the plotting tolerance. Mapping is physical-2D only and needs no
HEC-RAS installation. The optional FIM engine wheels are not published to PyPI.
See [FIM API](../native-mapping-engine.md).

**`RasProcess.store_maps` accepts sloping render-mode flags**

`RasProcess.store_maps` and `store_maps_at_steady_profiles` now accept
`render_mode="slopingPretty:a:b"` (for example `"slopingPretty:true:true"`)
and a dict such as `{"mode": "slopingPretty", "use_depth_weighted_faces": True}`.
Before, these raised `ValueError` or `AttributeError` before any map was made.
The mode is validated before the `.rasmap` is written, and its
`ReduceShallowToHorizontal` and `UseDepthWeightedFaces` settings now match the
mode that is rendered. Plain mode names behave as before.

**Known open item: the `"sloped"` alias**

`RasMap.set_water_surface_render_mode` treats `"sloped"` as `slopingPretty`,
but `normalize_store_map_render_mode` treats it as `sloping`, so
`store_maps(render_mode="sloped")` writes `slopingPretty` to the `.rasmap`
while the helper renders `sloping`. This is unchanged and awaits a maintainer
decision; pass `"slopingPretty"` or `"sloping"` explicitly.

**Mesh corner ground elevations**

`HdfMesh.get_mesh_corner_elevations(hdf_path, mesh_name=None, *, postprocessing_hdf=None, source="auto", engine="auto")`
reads the stored corner (face-point) ground elevations that RASMapper's
depth-weighted sloping interpolation uses: the geometry layout
`Geometry/2D Flow Areas/<mesh>/FacePoints Elevation` and the RASMapper mapping
cache `.../Processed Data/Profile (Horizontal)/FacePoint Elevation` in
`PostProcessing.hdf`. Values are float32 in `FacePoints Coordinate` order, bit
for bit as stored, with the source file, dataset, attributes and terrain
metadata. Source selection is explicit; disagreeing sources are reported as a
conflict, and a cache is checked for staleness against the mesh and terrain.
The method only reads and never generates elevations. Native reads need
ras-commander-fast-hdf 0.2.3; with 0.2.2 `auto` uses h5py. See
[HDF API](../api/hdf.md#mesh-corner-elevations).

**Mesh geometry built in one vectorized call: convenient or fast output**

- `HdfMesh.get_mesh_cell_faces` builds all face lines of a mesh in one
  `shapely.from_ragged_array` call from packed coordinate buffers instead of
  one `LineString` per face. The buffers come from the native engine
  (`HdfSession.read_mesh_face_lines`, ras-commander-fast-hdf 0.2.3 and later) in
  `auto` and `native` mode, or from NumPy with h5py or an older extension.
  The geometry is identical (WKB, coordinate order, validity); layouts that
  neither builder can prove keep the per-face loop. Face results with
  geometry (`get_mesh_max_face_v`, `get_mesh_min_face_v`, `get_mesh_summary`
  for face variables), the reference cell polygonizer, fluvial/pluvial and
  ModPuls get faster with it. `get_mesh_max_depth` builds its cell-center
  points with one `shapely.points` call.
- The docs now name the two outputs: the default `include_geometry=True`
  GeoDataFrame is the **convenient** output; `include_geometry=False` is the
  **fast** output, keyed by `mesh_name` plus `cell_id`/`face_id`. Read the
  geometry once per model with `HdfMesh.get_mesh_cell_faces` or
  `get_mesh_cell_points` and join the tables to it. See
  [Geometry: convenient or fast](../native-hdf-engine.md#geometry-convenient-or-fast).

**Hydraulic subdomains: optional closed-edge outflow**

`RasSubdomain.plan_breakouts(..., closed_edge_outflow=True)` puts Normal Depth
outflow lines (slope `closed_edge_friction_slope`, default 0.00033) along a
breakout's closed edges, each kept `boundary_gap_cells` (default 2) cell faces
from the outlet, inflow and perimeter lines so no two BC lines share a face. It
is off by default: it lets water out only, and where flow passes between basins
both ways the domain should include both basins.

### v0.108.1 (October 2026)

**Public test fixtures (engine 0.2.1)**

The native-engine qualification tests, benchmarks and documentation no longer
use a non-public HEC-RAS 5.0.7 model. HEC-RAS 5.0.7 2D cases now use the public
FEMA eBFE Austin-Oyster plan `AustinOyster.p03` (1,872,746 cells; Source: FEMA
estimated Base Flood Elevation (eBFE) program). Invalid-cell cases use a copy of
the public `AustinOyster.p01` with two known invalid cells, written at test time
(`tests/mesh_invalid_cells.py`). Engine 0.2.1 makes the same fixture change; it
has no API or behaviour change, and ras-commander still requires
`ras-commander-fast-hdf>=0.2,<0.3`. The fixture change does not affect library behaviour.

**Hydraulic subdomains: breakout authoring, runs and parent comparison**

`RasSubdomain.plan_breakouts` / `apply_breakouts` / `validate_breakouts` turn
subdomains into exact-cell breakout models (HEC-RAS 6.6) with normal-depth
outlets, perimeter normal depth and upstream inflow hydrographs.
`compute_subdomains` runs them tier by tier with the hydrograph hand-off, and
`compare_to_parent` reports maximum-WSE and outlet agreement. Children are held
at the parent's minimum time step by default. Natively compiled parent geometry
HDFs (stamped `HEC-RAS Results`, sole root group `Geometry`) are now accepted as
cell-subset sources.

**Hydraulic subdomains: split lines and nested subdomains (`RasSubdomain`)**

`ras_commander.subdomain.RasSubdomain.find_split_lines()` finds normal-depth
split lines in a 2D parent's native `Face Flow` along TauDEM stream links.
`build_subdomains()` traces and nests their footprints into tiered subdomains
plus a remainder. New frames: `subdomain_split_lines`,
`subdomain_split_candidates`, `subdomain_partition`, `subdomain_cell_owner`.
Read only; feet models only in this release.

**TauDEM delineation (`RasTauDem`)**

`ras_commander.terrain.RasTauDem` runs the TauDEM 5 D8 tools (PitRemove,
D8FlowDir, AreaD8, Threshold, StreamNet) on a DEM and returns the stream links
and catchments as GeoDataFrames (schemas `taudem_streams`, `taudem_catchments`).
TauDEM and MPI are external programs, found by argument, environment variable
or `PATH`; RAS Commander does not install them. It is the first part of the
hydraulic-subdomain workflow, which takes its pour points and contributing
areas from these links.

**Typed tables for per-cell HDF results; geometry-free imports**

- **`include_geometry=False`** (keyword-only) returns a pandas `DataFrame`
  instead of a GeoDataFrame from `HdfResultsMesh.get_mesh_max_ws`,
  `get_mesh_min_ws`, `get_mesh_max_face_v`, `get_mesh_min_face_v`,
  `get_mesh_max_ws_err`, `get_mesh_max_iter`, `get_mesh_last_iter`,
  `get_mesh_summary`, `get_mesh_summary_output` and `get_mesh_max_depth`;
  `HdfMesh.get_mesh_cell_points`; `HdfResultsSediment.get_cell_bed_change`,
  `get_cell_bed_elevation` and `get_active_layer_grain_class`; and
  `HdfPump.get_pump_stations`. The table has the same rows, order, values and
  `attrs`, keeps the stored value dtypes (no `float64` upcast), uses `int64`
  IDs and a string `mesh_name` (never `object`), and needs no
  GeoPandas/Shapely. Point readers give `x`/`y` columns. The default is
  unchanged. See
  [Typed tables without geometry](../user-guide/hdf-data-extraction.md#typed-tables-without-geometry).
- **Geometry-free imports:** `HdfBndry`, `HdfXsec` and `HdfStruc` (and so
  `HdfStorageArea`, `HdfProject` and `HdfResultsBreach.get_breaching_variables`)
  import without GeoPandas, Shapely or pyproj; the geometry functions load
  them when called.
- **Internal callers use the tables** where they need no geometry:
  `CheckUnsteady.check_stability`/`check_mesh_quality`, `HdfResultsQuery`
  point queries, `HdfFluvialPluvial` boundary/polygon timing, the native
  fluvial-pluvial peaks, `RasFim.get_cells_from_plan_hdf`, `RasMonteCarlo`,
  `RasPermutation` and `PrecipMrms` flood points. Their results are unchanged.

### v0.108.0 (October 2026)

**Native HDF engine 0.2.0; faster small native reads**

`ras-commander-fast-hdf>=0.2,<0.3` is now the core dependency, so
`pip install ras-commander` installs engine 0.2.x on Windows x64, Linux x64
and macOS arm64 (same environment marker as 0.107.1).

- **Engine 0.2.0** is one Rust crate, published on PyPI and, for Rust
  programs, on [crates.io](https://crates.io/crates/ras-commander-fast-hdf).
  Its Python API, `API_VERSION` (11) and results are unchanged. HEC-RAS 5.0
  row-label water-surface summaries (`domain_rule` `legacy_row_labels`) now
  read natively; values are the same as before.
- **Faster small reads.** A public `Hdf*` call opens each HDF once and shares
  that native session across its typed reads; it used to open the file 3 to
  23 times. In the release benchmark (50 method × file cases, results identical
  in every mode), the native engine is 1.17× faster than h5py on a first call
  and 1.41× on repeat calls (geometric mean; 0.107.1 with engine 0.1.1: 1.07×
  and 1.27×). Cross-section reads no longer decode the property-table values
  they do not use (`get_cross_sections` first call on BaldEagle: 141 → 26 ms; h5py 17 ms),
  and `HdfMesh.get_mesh_area_attributes` reads its table once.
- **HDFs rewritten during a call are read anew.** File identity (size and
  modification time) is checked on every native read, so a file rewritten in
  the middle of a public call (in place with h5py, after
  `fast_hdf.release_native_sessions`, or by HEC-RAS / RAS Mapper) is never
  served from a stale cache.
- **Licence file names:** the engine's licence in the wheel is now
  `ras-commander-fast-hdf-LICENSE.txt` (was `ras-commander-rust-LICENSE.txt`).
- **Contributors:** the optional source-checkout tests follow the engine's
  single-crate layout (`src/python/`, `src/exports/`, `tests/`).

See [Native Rust HDF engine](../native-hdf-engine.md#performance).

### v0.107.1 (October 2026)

**The native Rust HDF engine is installed by default**

`ras-commander-fast-hdf>=0.1,<0.2` is now a core dependency, so
`pip install ras-commander` installs the native HDF engine. An environment
marker limits it to the platforms with published wheels: CPython on Windows x64
(`platform_system == "Windows" and platform_machine == "AMD64"`), Linux x64
(`"Linux"`, `"x86_64"`) and macOS arm64 (`"Darwin"`, `"arm64"`). pip therefore
never tries to compile the Rust source distribution on other platforms.

- **Behaviour:** unchanged public results. The default `auto` mode reads
  natively where the method is qualified and uses h5py, the reference
  implementation, for any read the engine refuses and for methods not yet
  proven on the test corpus.
- **Opt out:** set `RAS_COMMANDER_FAST_HDF=h5py` to use h5py for every read.
  The package stays installed, but no HDF read uses it.
- **Other platforms** (for example Linux aarch64, macOS x86_64, Windows ARM64,
  PyPy): the engine is not installed, and every read uses h5py, as in 0.107.0.
  `pip install "ras-commander[fast]"` still requests it there, which builds it
  from source and needs Rust. On Linux x64 with glibc older than 2.28 or musl,
  and on free-threaded CPython, the marker matches but no wheel does; see
  [Installation](../native-hdf-engine.md#installation).
- **Extras:** `fast` and `fast-hdf` are no longer needed and are kept so
  existing install commands keep working.

See [Native Rust HDF engine](../native-engine.md).

### v0.107.0 (October 2026)

**Native HDF extension moved to its own repository and published on PyPI**

The optional native extension, `ras-commander-fast-hdf`, and its engine now
live in
[gpt-cmdr/ras-commander-fast-hdf](https://github.com/gpt-cmdr/ras-commander-fast-hdf)
(MIT licence). It is published on PyPI, so install it with
`pip install "ras-commander[fast]"` or `pip install ras-commander-fast-hdf`
instead of building it from this repository. The `rust/fast-hdf` folder is
removed. ras-commander's behaviour and the required extension `API_VERSION`
(11) do not change. The extension's `ENGINE_COMMIT` is now the commit of the
new repository the wheel was built from (`b2ab828` for 0.1.0). See
[Native Rust HDF engine](../native-hdf-engine.md#installing-the-extension).

**Optional native (Rust) HDF backend (additive; default results unchanged)**

`ras_commander.fast_hdf` adds an optional native backend for HDF reads, mesh
polygon assembly and direct PMTiles/Arrow export. It is used only when the
separately installed `ras-commander-fast-hdf` extension (API version 11) is
installed; ordinary installations are unaffected. In the default automatic
mode every public `Hdf*` result, dtype, column, attribute and exception is
the h5py result: any native failure falls back to h5py.

- Engine vocabulary: every selector and `RAS_COMMANDER_FAST_HDF` use `auto`
  (default; native first, h5py on any refusal), `h5py` (never native) and
  `native` (native or `FastHdfError`). Legacy spellings `0`/`python` and
  `required`/`rust` are still accepted. Functions whose native path the test
  corpus has not yet exercised run on h5py in auto mode
  (`fast_hdf.UNQUALIFIED_NATIVE`).
- Environment: `RAS_COMMANDER_FAST_HDF`, `RAS_COMMANDER_HDF_SESSION_CACHE` (native file sessions; none stays
  open after a public call returns unless set to `persist`) and
  `RAS_COMMANDER_FAST_TEXT` (only for direct `fast_text` callers).
- Supported `fast_hdf` names: `available`, `close_sessions`, `FastHdfError`,
  `FastHdfPanicError`, `mesh_polygons`, `packed_meshes`, `export_pmtiles`,
  `export_mesh_pmtiles`, `export_arrow` and `export_arrow_pmtiles`. Other
  `fast_hdf`/`fast_results` names and `hdf/HdfFluvialNative` are internal.
- New keyword-only parameters: `HdfMesh.get_mesh_cell_polygons(..., engine="auto",
  threads=None, diagnostics=False)` and
  `HdfMesh.diagnose_mesh_cell_polygons(..., engine="auto")`;
  `HdfFluvialPluvial.calculate_fluvial_pluvial_boundary(..., engine="auto")`
  and `generate_fluvial_pluvial_polygons(..., engine="auto")`, with
  `FluvialNativeUnsupportedError` (a `ValueError`, in
  `ras_commander.hdf.HdfFluvialPluvial`) for inputs the native engine cannot
  reproduce. In auto mode every result is the reference result.
- Behaviour change: `HdfMesh.get_mesh_cell_polygons` attaches
  `attrs["cell_polygon_diagnostics"]` only with `diagnostics=True` (it was
  always attached); `diagnose_mesh_cell_polygons` is unchanged. Fluvial results
  carry `attrs["fluvial_engine"]` (which engine produced them); native kernel
  timings and counts (`attrs["fluvial_native"]`) only with `diagnostics=True`.
- New `HdfUtils` helpers: `get_units_system`, `linear_unit_to_meters`,
  `area_to_square_meters`, `get_stored_ras_version` and
  `parse_ras_file_version`.

See [Optional Rust acceleration](../api/hdf.md#optional-rust-acceleration).

**Legacy 2D `Log Hydraulics` diagnostic reader (new API)**

`HdfResultsMesh.get_mesh_log_hydraulics(hdf_path, mesh_name)` reads the
per-mesh `Log Hydraulics` table that HEC-RAS 6.0-6.3.x can write beside 2D
Base Output. It returns the ten producer-labelled fields as named columns with
Base Output time provenance. It accepts only HEC-RAS 6.0-6.3.x files and the
producer's exact `Column N` labels. Units come only from label suffixes that
agree with the file's `Units System`; values are never converted. Row semantics
within an output interval and the cell-location index base are not
established. The table is a diagnostic, not proof of convergence.
`get_mesh_timeseries()` and `iter_mesh_timeseries()` continue to refuse the
dataset, so its columns are never read as cells or faces.

**Raw diagnostic for unqualified mesh series; viscosity refusal retained**

`HdfResultsMesh.inspect_mesh_series_raw()` is a new read-only diagnostic for one
stored Base Output mesh series. It returns the dataset path, file version,
shape, dtype, stored attributes, Time row match, stored geometry counts and the
typed readers' qualification outcome or refusal reason. Axes are `raw_row` and
`raw_column`; `physical_domain` and `units_interpretation` are always
`"unqualified"`. It assigns no cell or face identifiers, timestamps or unit
conversions. Existing typed readers are unchanged: `Face Mixture Dynamic
Viscosity`, whose `Location=Faces` label contradicts its stored-cell width in
the inspected HEC-RAS 6.6 and 7.0.1 output, remains refused. `Face Yield Stress`
and `Face Viscous Stress` remain qualified face series. Public synthetic tests
pin both contracts. Readable output does not establish hydraulic convergence.

**Compute-message classification rejects observed early termination**

`ResultsParser` classifies `Unsteady Flow Simulation Terminated` and the
observed pipe-solution instability record as fatal, even when a normal
`Complete Process` timing footer follows. Diagnostics retain the matched
message and a reason code. `completed` still records footer presence;
`is_successful_completion()` additionally requires no classified errors.
Zero process exit codes are no longer errors; nonzero codes remain errors.
Public return keys and method signatures are unchanged.

This correction covers the reported HEC-RAS 7.0 diagnostic excerpts and
synthetic controls. It does not qualify all plan types or independently
verify the final result timestamp. The broader message corpus and endpoint
coverage checks in #403 remain open. Existing HDF structure, freshness and
explicit error-check opt-outs are unchanged.

**Mesh series availability diagnostics for one-row placeholders**

Eager, view and streamed `HdfResultsMesh` time-series reads still refuse a
dataset whose rows differ from the Base Output `Time` axis. They now raise
`MeshSeriesAvailabilityError`, a `ValueError` subclass with the historical
message prefix. It names the dataset, its row count, the clock length,
stored bytes and a `disposition`. `"unwritten_placeholder"` means that the
producer stored no data, so the readable values are only HDF5 fill values.
`"row_count_mismatch"` means stored data that cannot be aligned. The new
`HdfResultsMesh.get_mesh_timeseries_availability()` reports these
dispositions per dataset from metadata only.

HEC-RAS 6.6 and 7.0.1 public-example runs without wind forcing leave
`Face Wind Term` as an extendable one-row dataset with no stored chunks.
HEC-RAS 6.6 Diffusion Wave runs also leave `Face Water Surface` this way;
7.0.1 writes it in full. These datasets are reported as unavailable. They
are not broadcast, given timestamps or interpreted as a constant zero field.
Successful reads, signatures and the face/cell discovery skips are unchanged.

**Mesh operations use one successful status (API behavior change)**

`GeomMesh.generate_computation_points()` now returns `status="complete"`,
matching full mesh generation, so successful bootstrap is truthy. Replace
comparisons to the previous bootstrap `"success"` string with `result.ok`.
The appended `MeshResult.operation` field distinguishes `"computation_points"`
from `"mesh_generation"` without changing existing positional arguments.
Bootstrap `cell_count` counts points and does not establish a compiled mesh
or hydraulic acceptance.

**Breakline protection flags validate correctly under NumPy 2**

Preprocessing validation accepts native text `Protection Radius=-1` as enabled,
matching HDF flag `1`; `0` remains disabled. Previously the unsigned cast raised
`OverflowError` under NumPy 2 and could report a valid preprocessing result as a
failure. Text-to-HDF spacing synchronization now uses the same Boolean mapping.
Invalid or nonrepresentable authored controls remain validation issues rather
than being wrapped or truncated. Public signatures are unchanged.

**SI sediment results resolve despite the RasMapper geometry unit flag (behavior change)**

HEC-RAS 6.6 and 7.0 write `/Geometry/@SI Units = False` in every result HDF
whose geometry RasMapper has saved, including SI projects: RasMapper starts
the flag at `False` and never updates it from the project units. Since the
strict unit metadata added in v0.100.0, SI 2D results such as the Weise_2D
sediment example (root `/@Units System = SI Units`, every dataset labelled
`m`) were refused as contradictory by `HdfResultsSediment`,
`HdfResultsQuery` velocity qualification and profile attrs, and
`HdfResultsProducts`.

- `HdfBase.get_result_unit_metadata()` accepts root `SI Units` with
  `/Geometry/@SI Units = False` as SI only when at least one result dataset
  `Units` label in the same file is `m` and none is `ft`. The record carries a
  `warnings` entry naming the ignored attribute and keeps both attributes in
  `evidence`; a warning is also logged. Every other disagreement, including
  root `US Customary` with `/Geometry/@SI Units = True`, still raises.
- New `project_file=` makes the `.prj` marker authoritative
  (`source="project_file"`); a root `/@Units System` that disagrees with it
  raises. New `unit_system="SI"`/`"US Customary"` overrides everything
  (`source="override"`), and resolution errors name it. All records now
  include a `warnings` list.
- `HdfResultsSediment` readers accept `unit_system=` and use the project `.prj`
  marker when `ras_object` is given, or when the initialized global project
  contains the HDF.
- `HdfResultsSediment.get_active_layer_grain_class()` validates diameters
  against the dataset's own `Units` attribute (`mm`; any other label raises,
  an unlabelled dataset is read as mm with a warning). Unresolvable model
  units no longer block it; `attrs["length_unit"]` is then None.

**Project CRS comes from cross-checked evidence (behavior change)**

`HdfBase.get_projection()`, `HdfProject.get_project_crs()` and
`RasPrj.project_crs` now share one rule. Previously each helper returned the
first CRS it found, in a different order, so one project could report two
different CRS values.

- Evidence, strongest first: the HDF `Projection` attribute (root, else the
  `Geometry` group), the `.rasmap` `RASProjectionFilename` file, then each
  `.rasmap` terrain HDF. `RasPrj.project_crs` also reads every geometry and
  plan HDF, and reads terrain rasters only when nothing else has a CRS.
- All CRSs found must be equivalent (`HdfUtils.crs_equivalent`: WKT dialect
  and names are ignored; datum realization, projection parameters and units
  are not). **If they conflict, the result is `None`** and a warning names the
  sources. `RasPrj.project_crs_status` reports `resolved`, `missing` or
  `conflict`.
- The return form is unchanged: `"EPSG:n"` when an EPSG code identifies the
  CRS, otherwise the source WKT. The EPSG code must now be strictly
  equivalent rather than a 70%-confidence `pyproj` match. `"ESRI:n"` is never
  returned.
- `get_projection()` now consults terrain HDFs, so Baxter (`EPSG:2227`) and
  Chippewa_2D (Albers WKT) resolve where they returned `None`. On the other
  56 RasExamples HDFs and 70 projects, results match v0.106.1.
- New `HdfUtils` helpers: `collect_hdf_crs_evidence`,
  `collect_rasmap_crs_evidence`, `read_crs_evidence`, `resolve_crs_evidence`,
  `crs_equivalent`, `get_equivalent_epsg`, `format_crs`, `get_crs_identity`
  and `resolve_ras_relative_path`. RASMapper paths containing `..\` now
  resolve to the parent folder instead of being stripped.

**Fluvial/pluvial classification no longer depends on input order (behavior change)**

`HdfFluvialPluvial.generate_fluvial_pluvial_polygons()` and
`calculate_fluvial_pluvial_boundary()` depended on GeoDataFrame row order and
ring vertex order. Reversing the rows of identical cell polygons moved 54,980
sq ft between classes on AustinOyster at `delta_t=1`, and 432,713 sq ft on
DavisStormSystem `area2`. The python and native polygon backends also gave
different classifications. Two mechanisms caused it:

- A cell in several boundary pairs kept the label of the last pair processed.
- Only the last shared ring segment between two cells was kept.

Results now depend only on the stored mesh and results:

- Adjacency comes from the stored `Faces Cell Indexes` topology. An
  order-invariant shared-ring-segment fallback is used, with a WARNING, only
  when a mesh lacks that dataset.
- In each boundary pair, the later-peaking cell is `fluvial` evidence and the
  earlier one `pluvial` evidence. A cell with evidence for both is seeded
  `ambiguous` and does not grow. Equal times, which are possible only with
  `delta_t <= 0`, seed nothing.
- There is one boundary line per cell pair, holding every face the pair
  shares, with the stored coordinates. It is a MultiLineString when the shared
  faces are not contiguous.
- Cells are dissolved in sorted `(mesh_name, cell_id)` order with normalized
  rings. The `cell_id` column is the smallest cell in each class.

Public signatures are unchanged. `(mesh_name, cell_id)` keying and
projected-unit acreage are preserved. Results change once. The change is
concentrated at small `delta_t`, almost entirely in the cells now seeded
`ambiguous`. Class areas on the original presentation, before and after, in
sq ft:

| Fixture | `delta_t` | ambiguous | fluvial | pluvial |
|---|---|---:|---:|---:|
| AustinOyster p01 | 1 h | +215,969 | −137,884 | −78,085 |
| AustinOyster p01 | 12 h | 0 | 0 | 0 |
| BaldEagleDamBrk p07 | 1 h | +189,972 | −119,459 | −70,513 |
| BaldEagleDamBrk p07 | 12 h | +30,000 | −20,000 | −10,000 |
| BaldEagleDamBrk refpts p03 | 1 h | +347,820 | −222,821 | −125,000 |
| BaldEagleDamBrk refpts p03 | 12 h | 0 | 0 | 0 |
| DavisStormSystem p02 `area2` | 1 h | +2,216,417 | −1,258,980 | −957,437 |
| DavisStormSystem p02 (both meshes) | 12 h | 0 | 0 | 0 |
| Homewood p02 | 1 h | +22,212 | −24,655 | +2,444 |
| Homewood p02 | 12 h | 0 | 0 | 0 |

Boundary-line geometry also changes: lines carry exact stored face coordinates
instead of values rounded to 8 decimals, and a curved shared face is returned
whole instead of as one segment.

### v0.106.1 (October 2026)

**Fixed-width overflow corrections are available in the published package**

The [PyPI 0.106.1 wheel](https://pypi.org/project/ras-commander/0.106.1/),
uploaded October 16, 2026, contains the unsteady inline-table correction
from #488 and the remaining writer corrections from #497. An October 22
audit downloaded the wheel, verified its PyPI SHA-256, and passed all 274
regressions in `test_fixed_width_decimal_compatibility.py` and
`test_remaining_fixed_width.py` against its extracted package. No native
HEC-RAS execution was performed in this release-artifact audit.

For a reproducible installation containing these corrections, pin
`ras-commander==0.106.1`. This is a verified release, not a claim that it was
the first release containing both fixes. The inspected release tags
v0.99.1 through v0.104.0 contain the remaining defective writers; the
v0.104.0 tag also predates #488. Re-author affected tables from their
original numeric inputs: upgrading does not repair existing corrupted
files. See the affected-writer details under v0.105.0 below.

Artifact: `ras_commander-0.106.1-py3-none-any.whl`, SHA-256
`9f94bc25aaf8ceb533056b4df0b00b6b03c27b54060625965548fadcd0cc6d0d`.
[PyPI artifact metadata](https://pypi.org/pypi/ras-commander/0.106.1/json)
records the published file and digest. At the audit date, the latest
GitHub release record remained v0.104.0; it does not identify the current
PyPI package. This audit does not establish a Git commit for the wheel,
create a retrospective tag, or publish another package.

**Point-precipitation preprocessing repairs HEC-RAS's intermittent failure**

HEC-RAS's own `RasProcess.exe CompletePreProcess` intermittently writes no
point precipitation for identical inputs ("No valid precipitation time-series
data found for this time-window") while Ras.exe exits 0. #511 rejects that
temporary HDF. #510 suspected the early-stop logic as one cause; the failure
originates in HEC-RAS.
`RasPreprocess.preprocess_plan()` now re-runs only `CompletePreProcess` on the
same temporary HDF, from the project folder, and re-validates after each
attempt. `precipitation_repair_attempts` (default 6; 0 disables) and
`precipitation_repair_timeout` (default `max_wait`) bound the repair.
`PreprocessResult.precipitation_repair_attempts` records each attempt, and a
repaired result reports `signal_source="completepreprocess_repair"`. Gridded
precipitation is unchanged. See
[point precipitation repair](../user-guide/slurm-apptainer-execution.md#point-precipitation-repair).

**2D cell results exclude ghost cells by default (behavior change)**

HEC-RAS writes cell results for the physical cells of a 2D flow area followed
by ghost cells outside the perimeter. `Geometry/2D Flow Areas/Attributes`
`Cell Count` is the physical count. Ghost values are placeholders, not
solution results: summary maximum and minimum water surface are 0.0, and
minimum elevation is NaN. Including them produced wrong results. On
DavisStormSystem p02, the `HdfResultsProducts` maximum-WSE raster published
73,004 pixels at 0.0. `HdfResultsQuery` point queries near the perimeter
snapped to ghost centers and returned a maximum WSE of 0.0. Monte Carlo
statistics also carried permanently-zero columns.

- Cell results from `get_mesh_summary()`, `get_mesh_summary_values()`,
  `get_mesh_max_ws()`, `get_mesh_min_ws()`, `get_mesh_max_ws_err()`,
  `get_mesh_max_iter()`, `get_mesh_last_iter()`, `get_mesh_max_depth()`,
  `get_mesh_timeseries()`, `iter_mesh_timeseries()`, and
  `get_mesh_cells_timeseries()` now contain physical cells only. Pass
  `include_ghost_cells=True` for the previous shapes.
- Results carry an `is_ghost_cell` column, or a `cell_id` coordinate for
  xarray results.
- For `get_mesh_timeseries()` and `iter_mesh_timeseries()`, negative
  `spatial_selection` positions now count back from the last physical cell.
- When an HDF has no `Cell Count`, every cell is kept and a warning is logged.
- Face results are unchanged.
- `HdfMesh.get_mesh_cell_points()` accepts `include_ghost_cells=False`; its
  default is unchanged.
- `HdfResultsQuery`, `HdfResultsProducts`, `PrecipMrms` flood animation,
  `RasMonteCarlo` full-domain extraction, `export_depth_rasters_at_times()`,
  and `HdfResultsSediment` now use physical cells only. The depth-raster grid
  extent is unchanged; only ghost-derived values are removed.
- `check_stability` iteration averages no longer include ghost zeros.
- **Migration:** code that pairs cell results by position with the full
  `Cells Center Coordinate` array must join on `cell_id`, use
  `HdfMesh.get_mesh_cell_points(..., include_ghost_cells=False)`, or pass
  `include_ghost_cells=True`.

**Unreadable boundary groups raise instead of returning an empty frame**

`HdfBndry.get_bc_lines()`, `get_reference_lines()`, and `get_reference_points()`
caught every read error and returned an empty GeoDataFrame. A malformed or
unreadable group was therefore indistinguishable from a geometry with no
features. As `get_breaklines()` and `get_refinement_regions()` already do, they
now raise a `ValueError` naming the HDF and group. An HDF without the group
still returns an empty GeoDataFrame.

**AORC precipitation works with current xarray**

The `precip`, `notebooks`, and `all` extras pinned `zarr<3`, but current
xarray releases require zarr 3 and pass `zarr_format` to `zarr.open_group()`.
A fresh install therefore paired xarray 2026.9 with zarr 2.18 and failed every
AORC read with `TypeError: open_group() got an unexpected keyword argument
'zarr_format'`. The cap is removed (`zarr>=2.14.0`). AORC downloads were
verified with xarray 2026.9.0 and zarr 3.4.1.

**HdfBase timestamp readers accept paths**

`HdfBase.get_unsteady_timestamps()` and `HdfBase.get_simulation_start_time()`
accept a `str` or `Path` as well as an open `h5py.File`. A path previously
failed with `TypeError: string indices must be integers`.
`get_unsteady_timestamps()` also reads `Time Date Stamp` when a plan HDF has
no `Time Date Stamp (ms)` dataset, as in HEC-RAS 5.0.x, and raises a
`ValueError` naming both datasets when neither exists.

**Missing optional packages name the extra to install**

A public export whose module needs a package outside the core install now
raises an `ImportError` naming the package and the extra that provides it,
instead of a bare `ModuleNotFoundError`. psutil and pywin32 point to
`pip install "ras-commander[compute]"`; other packages point to
`pip install "ras-commander[full]"`. `RasCmdr.compute_plan()`,
`compute_parallel()`, `compute_test_mode()`, and `inspect_plan_processes()`
check for psutil before launching HEC-RAS, and `RasControl` reports missing
pywin32 before opening the COM interface.

**Terrain qualification evidence and limits are documented**

The terrain subset guide records the paired-sampling and complete-polygon evidence,
retains known whole-support collar differences, and separates those checks from
fresh runtime qualification and hydraulic acceptance. See
[receipt-bound downstream qualification](../terrain-input-subsets.md#receipt-bound-downstream-qualification).

### v0.106.0 (October 2026)

**Multi-area computation points regenerate correctly**

`GeomMesh.generate()` now regenerates the selected 2D area's computation
points on geometries with multiple 2D areas. Previously, RAS Mapper caught
its own multiple-multipoint error and the library accepted the stored points
as regenerated. The seed helper merges the editing collection in memory,
clears the selected area's old points, and returns only that area's regenerated
points. Other areas retain their points. A native call that leaves the selected
area empty returns an error instead of falling back to a plain lattice.
Public signatures and the grid-anchor path are unchanged.

**HDF result classes import under the compute install**

`HdfResultsMesh`, `HdfResultsXsec`, `HdfResultView`, `HdfPipe`, and `HdfPump`
now import without xarray, geopandas, or shapely. DataFrame results, such as
`HdfResultsMesh.get_mesh_summary_values()`, work with the `compute` extra.
Functions that return xarray objects or GeoDataFrames raise an `ImportError`
that names the missing package and `pip install "ras-commander[full]"`. The
installation guide no longer states that the `compute` extra covers all
direct HDF result extraction.

**Stage hydrograph edits stay within the selected boundary**

Stage hydrograph authoring now bounds every edit to the selected boundary block,
including long inline tables and repeated edits. The new
`RasUnsteady.set_stage_hydrograph_initial_stage()` setter can preserve dry
initialization when an owned 2D child changes from normal depth to a stage
hydrograph. It preserves sibling boundaries and source bytes and reports
pre/post digests; it does not resolve native HEC-RAS `USXSID` solver errors
(#517).

**Removed unimplemented remote worker stubs**

Removed: unimplemented SlurmWorker, SshWorker, WinrmWorker, AwsEc2Worker and
AzureFrWorker stubs and the remote-ssh/remote-winrm/remote-aws/remote-azure
extras. `init_ras_worker()` now accepts only `"psexec"`, `"local"`, and
`"docker"`; other worker types raise `ValueError`. For Slurm/HPC clusters use
`RasSlurm` or `RasApptainer`.

**Slurm and Apptainer parity with the Docker workflow**

- `RasApptainer.render_prepare_job()` and `collect_prepare()` run Windows
  HEC-RAS preprocessing under Wine on Slurm in a Wine executor SIF and assemble
  a prepared project for `render_job()`, mirroring `RasDocker.preprocess_plan()`
  followed by `compute_plan()`. New optional profile fields: `prepare_image`,
  `prepare_image_sha256`, `prepare_ras_executable`, `prepare_python_executable`,
  `prepare_timeout_seconds`.
- `RasApptainer` profiles accept native HEC-RAS 7.x (`ras_version="7.0.1"`).
- `RasSlurm` adds `execution_mode="array"` with `array_throttle`: one Slurm array
  task per request, validated with the same per-request step accounting.
- Every portable Slurm step now runs `apptainer exec --contain --cleanenv` with a
  step-private `<node_scratch_root>/<jobid>/ras-commander-<execution_id>-*` bound as
  `/tmp` (new `SlurmSiteConfig.node_scratch_root`, default `/tmp`), so Wine
  prefixes never share host `/tmp`. The launcher is now
  `ras-portable-slurm-launcher/v2`.
- The portable executor preloads a CPU-numbering shim named by
  `RAS_COMMANDER_WINE_CPU_SHIM` for Wine processes, fixing intermittent
  `RasProcess.exe` `0xC0000005` crashes in Slurm CPU sets that do not start at
  CPU 0, and disables the Wine debugger so crashes exit.
- New container recipes: `containers/hecras-wine-precompute` (source of the
  `rascommander/hec-ras-wine-precompute` images, now with the CPU shim),
  `containers/hecras-wine-executor` (portable executor derived from it), and
  `containers/apptainer/build_sif_from_archive.sbatch` (daemon-free archive to
  SIF conversion as a Slurm job). See *Apptainer Images* in the user guide.
- `remote/docker/setup_docker.py` lists its HEC-RAS 6.6 entry under `6.6`
  again; it was mislabeled `7.0`, so `--version 6.6` was rejected.

- `RasContainerImages` adds a packaged, digest-pinned image catalog and a
  local SIF cache: `resolve_sif(role, version, sif_path=..., cache_dir=...,
  pull="never"|"missing"|"always")` uses a supplied or cached SIF before
  pulling, and `ensure_sif_command()` fills a shared cluster cache over SSH.
  `applicable_roles()` reports which image roles apply to HEC-RAS 5.0 through
  7.x: `wine-executor` for every release, and `wine-precompute` +
  `linux-unsteady` only where HEC publishes a Linux engine (5.0.7, 6.1, 6.5,
  6.6, 7.x). HEC-RAS 4.x versions are refused with a pointer to `RasControl`
  (4.x computes only through COM on Windows).
- `containers/hecras-wine-runtime/build_release_images.sh` builds the
  pre-compute and executor images for any Windows release from 5.0 through 7.x
  from HEC's official installer; all of them (and native 5.0.7, 6.1, 6.5, 6.6,
  7.0, 7.0.1) were qualified live on Slurm on October 13–14, 2026.
- HEC-RAS 5.0.7 runs natively: `RasApptainer`, `RasCmdr.compute_plan_linux`, and
  `RasDocker` support HEC's `bin_ras` layout with the `.c##` solver arguments,
  and 6.1 uses the same `cfile` arguments with the canonical layout.
- HEC-RAS 6.0 and earlier record terms acceptance per machine: set
  `RAS_COMMANDER_WINE_ACCEPT_TCU=1` (under Apptainer,
  `APPTAINERENV_RAS_COMMANDER_WINE_ACCEPT_TCU=1`) to accept them through
  HEC-RAS's dialog in each task; without it the executor refuses to start.
- `validate_unsteady_results()` reads HEC-RAS 5.x volume accounting
  (`Vol Accounting …` attributes on `Results/Unsteady/Summary`).
- The Wine executor sets `KMP_AFFINITY=disabled` unless set, avoiding
  HEC-RAS 7.0's `OMP: Error #179` under Wine.
- `ensure_sif_command(..., work_dir=...)` unpacks image layers outside a
  network-backed cache.

**Breaking changes**

- Removed `SlurmSiteConfig.memory_per_task`, which never set memory; use
  `slurm_memory`. Slurm submission handles and batch manifests are now
  `ras-commander-slurm-submission/v2` and `ras-commander-slurm-batch/v2`; a v1
  handle is rejected with an explanation. Check status and collect in-flight v1
  submissions with the version that rendered them. Execution requests and
  receipts are unchanged.
- `RasApptainer` profiles no longer accept fim-commander-only fields
  (`memory_per_task`, `max_concurrent`, `ras_executable`, `transfer_mode`,
  `timeout_seconds`, `rsync_executable`, `launcher_python_executable`) as
  no-ops; unknown fields are rejected.

**Parent-grid mesh anchoring and geometry reliability**

`GeomMesh.get_grid_anchor()` and `GeomMesh.generate(..., grid_anchor=...)` let
child meshes follow a parent's regular grid while RAS Mapper applies
refinement regions and breaklines. `RasBreakout2D.prepare_cloned_geometry()`
can pass the parent anchor through; an optional breakline perimeter-crossing
limit can discard lines that weave across a child trim boundary (#529).
Multi-area geometries now regenerate the selected area's computation points
instead of silently retaining stale points (#531).

**Clear compiled 2D-area infiltration associations**

`RasMap.clear_geometry_infiltration()` now removes stale infiltration
associations from both geometry-level and per-area HDF attributes while
preserving unrelated area attributes. It refuses redirected paths and unsafe
HDF/filesystem links before writing (#530).

**Native GDAL NetCDF precipitation import**

`RasUnsteady.configure_gridded_gdal_precipitation()` and
`import_gridded_gdal_precipitation()` add a vendor-GDAL route for cumulative
depth and interval-ending hourly average rates. The import validates CF time
and units, stages the accumulated-raster sidecar, then atomically replaces it
after validation. Qualification is limited to the documented platform and
release profiles and requires physical-input and hydraulic gates. Wine 7.0
rate-attempt intermittency remains under investigation (#536), and Wine 6.0
preprocessing/startup remains unqualified (#532); neither limitation is
resolved by this release (#533).

### v0.105.0 (October 2026)

**HDF structure types appear in geometry summaries**

Geometry HDF structure `Type` values are now decoded as text, so bridges,
culverts, inline weirs, lateral structures, and connections contribute to
their corresponding `geom_df` counts. Legacy integer codes remain supported,
and text fallback runs only when the HDF field is absent to prevent
double-counting (#520).

**Core installation supports project inspection**

Geometry HDF cross-section counts now use a lightweight schema helper, so
`geom_df` can inspect HDF files without importing geopandas. `RasExamples`
loads without optional `requests` and `tqdm`; downloading without `requests`
now gives an actionable installation error, and progress output is skipped
when `tqdm` is unavailable. The installation guide and README clarify that
the `full` extra provides the geospatial stack used by examples (#521).

**Read-only initialization is quieter without HEC-RAS**

On non-Windows hosts without a discovered HEC-RAS installation, project
initialization now reports one warning that read-only file and HDF operations
remain available. Executable discovery details stay at DEBUG; Windows and
hosts with a discovered installation keep their existing behavior (#522).

**Portable project asset references**

Project inventory now resolves supported Windows-style relative paths on
POSIX and preserves foreign Windows anchors as lexical evidence. Foreign
anchors receive the additive `reference_foreign_windows_anchor` reason code
without invented local file facts or changes to public columns and signatures
(#471).

**Traceable native terrain input and verification**

Terrain primitives now support shared-coordinate point sampling, relative
terrain registration, result-map reassociation and audits, polygon-complete
modification handling, and lossless native terrain creation and queries
(#504, #515). These primitives provide input and inspection evidence; each
model child still requires its own qualification before hydraulic acceptance.

**Geometry and mesh reliability**

Mesh generation follows HEC-RAS constraint semantics and includes opt-in
robustness screening and recorded seed repairs. Polygon unions preserve
containment and native breakline flags; bounded geometry authoring, breakout
identity, gate GIS support, connection endpoints, and cloned-geometry
infiltration association handling received fixes (#496, #499–#506).
Geometry reference feature names may contain commas (#494).

**Execution and forcing fixes**

Boundary-only children no longer inherit meteorological forcing (#514).
Point-rainfall workflows reject incomplete preprocessing and event conditions
(#511), and RASMapper HDF5 access isolates its runtime while recovering
regional mappings (#512). Apptainer receipts now escape backslashes correctly
(#492).

**Documentation**

Docker Hub and Slurm/Apptainer execution paths are documented (#493), and the
library guide credits the Rivia query design and related companion libraries
(#519).

**Remaining fixed-width table writers reject overflow**

The USGS flow/stage table generator, central geometry formatter (including
storage elevation-volume, cross-section station/elevation, bridge, culvert,
lateral connection, and pump tables), Manning's n triplets, blocked-obstruction
writers, and breach table writer now share PR #488's field-fitting loop. They
retain requested decimals where they fit, reduce one decimal at a time, and
raise `ValueError` if even an integer cannot fit. Overflow never introduces
scientific notation or truncates a numeric field. For example, an 8-character
field writes `108765.38` as `108765.4` and `163148.07725` as `163148.1`.

Already-fitting finite fields keep their previous bytes, including signed
zero in geometry/USGS tables and already-fitting legacy breach notation.
Geometry, USGS, and private fixit formatters preserve `Decimal` rounding;
for example, `Decimal('1.015')` writes `    1.02` at the default precision
with the default decimal context.
PR #488's unsteady formatter and the steady-flow formatter keep their existing
behavior. Non-finite values raise `ValueError`.

The remaining defects are present in the inspected release tags v0.99.1
through v0.104.0: geometry and USGS writers could silently shift adjacent
fields, obstruction writers emitted `********`, and breach writers could
truncate scientific notation into a different value. Earlier versions were
not surveyed. PR #488 fixed unsteady overflow after v0.104.0 was tagged. The published
PyPI 0.106.1 wheel has since been verified to contain both corrections;
see its release-artifact audit above. Re-author affected tables from their
original numeric inputs; these fixes do not recover corrupted files.

Opt-in HEC-RAS 6.6 read-back tests in
`tests/test_remaining_fixed_width_native.py` compile disposable public Bald
Eagle and Muncie examples through `RasPreprocess`. Enable them with
`RAS_COMMANDER_RUN_HECRAS_INTEGRATION=1`. They check compiled storage volumes
and a USGS-generated flow hydrograph with ordinates above 100,000, using a
0.02-unit tolerance for the engine's float32 representation. These are
format-interpretation checks, not hydraulic acceptance.

**Refinement-region constraints and child areas**

`GeomMesh.generate()` and `generate_all()` now default to saved-point compile
constraints: breaklines and structures, with refinement regions shaping point
generation. Pass `refinement_region_constraints=True` for the earlier RAS
Mapper mesh with constrained region edges. Point writes refresh the native
mesh timestamp; successful generation persists the effective face-length ratio.
Valid regions may extend beyond the 2D perimeter, and generated outside/boundary
points are removed. `strict_refinement_containment=True` retains the earlier
one-cell inward region margin.

`clip_refinement_regions()` prepares delivered regions for a child perimeter
and reports each source region's disposition. `replace_refinement_regions()`
now preserves optional native transition and protection properties. Clipping
can change grid origins and perimeter transitions; spacing preservation does
not reproduce the original point pattern exactly. See the
[meshing guide](../api/meshing.md#carry-refinement-regions-into-a-child-area).

### v0.104.0 (October 2026)

**Read-only text metadata API**

`RasText.read_project_metadata()` and `RasText.read_plan_metadata()` read
selected project and plan fields from caller-supplied text or bytes. They do
not open files, initialize projects or resolve component references; the
caller owns file access and size limits. Results keep source strings, list
repeated occurrences and report absent fields. Bytes decode as UTF-8 (with or
without a byte-order mark) and fall back to Latin-1 with a warning. The
constrained ras-commander-mcp 0.4 server uses this API (#482).

**Frequency storms from depth-duration inputs**

`FrequencyStormDdf.generate_hyetograph()` builds balanced storms from eight or
ten explicitly labelled depth-duration values, with 50% or 67% peak placement
and optional dry tails. `Tp40Reduction` applies a bounded, explicit
point-to-area reduction for 0–400 mi². Results were compared against HEC-HMS
4.10 reference series (#480, #481).

**Gridded precipitation writing and consumer checks**

`RasDss.write_precip_grid_arrays()` writes interval-depth arrays to DSS7
through the optional native backend (`ras-commander[dss-native]`); the existing
Monolith writer is unchanged (#476). Native precipitation writing accepts
`grid_reference_origin` so receiving models keep fixed global cell indexes,
midnight DSS paths are returned exactly, conflicting legacy precipitation
hydrographs are rejected before mutation, and
`HdfPlan.get_plan_met_precip_values()` inspects the solver's precipitation
datasets (#483).

**Plan output intervals and HDF compression**

`RasPlan.get_plan_intervals()`, `validate_plan_intervals()` and
`interval_to_seconds()` read and check plan intervals; `update_plan_intervals()`
validates the result unless `validate=False`. `get_hdf_compression()` and
`set_hdf_compression()` manage HDF write settings, and `plan_df` exposes the
interval and HDF write keys (#473).

**Slurm/Apptainer execution (offline-tested)**

`RasApptainer` renders, submits, polls and collects one native HEC-RAS 6.6
unsteady plan per Slurm allocation from Windows preprocessing artifacts, with
hash-verified inputs and outputs. Testing so far is offline only (#484).

**Gridded precipitation rejects an inherited non-unit ratio**

The gridded NetCDF, GeoTIFF, GRIB, and DSS setters, and the direct native-HDF
writer, reject an omitted `ratio` when either the unsteady file or its HDF
sidecar retains a non-unit precipitation ratio. The error identifies the
retained value and requires an explicit decision: `historic=True` (or
`ratio=1.0`) for observed/analysis rainfall, or `ratio=<value>` to deliberately
keep a design-storm ARF. The boundary setters write the chosen ratio to both
text and HDF. The payload-only direct writer writes an explicit ratio to HDF
only after verifying that the sibling text already matches; otherwise it raises
without changing either file and directs callers to `RasUnsteady`. On an
existing payload it can repair that HDF attribute without rewriting the raster.
`historic=True` requires 1.0; an explicit non-unit design ratio remains
supported when both representations agree.

**Report duplicate native BC face ownership during read-only inspection**

`HdfBndry.get_bc_external_faces()` and `HdfMesh.get_mesh_perimeter_faces()` accept
`on_duplicate_ownership="report"` for delivered geometry with repeated native
BC face associations. Default `"raise"` remains unchanged. Report mode marks
`duplicate_ownership`, lists `owning_bc_line_ids` / `owning_bc_line_names`, and
records the duplicate summary in DataFrame attrs. The association reader keeps
every native row; the perimeter inventory keeps one row per face and nulls
scalar BC fields when ownership is ambiguous. Other validation stays active
and source files are read-only. The legacy `validate_unique_faces=False`
diagnostic shape is preserved. DataFrame schema contract version is 1.20.

**Empty SA/2D profile records no longer block retention**

`GeomLateral.get_connection_data()` reports explicit zero-count centerline and
BR/XS profiles, and complete empty bridge skeletons, in `EmptyRecords` with their
raw text preserved. These records contribute no spatial support and no longer
block connection retention. Nonzero, malformed and unfamiliar records still fail
closed; native mesh attachment verification remains a separate requirement.

**Complete SA/2D connections, retention on clip and breakout, native attachment checks**

`GeomLateral` reads every SA/2D connection completely as a DataFrame (crest and terrain profiles,
culverts, gates, breach and unknown records) and writes them back losslessly. `GeomLateral.set_connection`
now requires explicit width, coefficient and crest profile; `allow_defaults=True` requests and records the
legacy defaults, and area names are validated instead of silently truncated (intentionally stricter).
`GeomStorage.clip_2d_flow_area` keeps complete internal connections unchanged, reports external removals and
rejects partial or unknown support before writing. `RasBreakout2D` retains qualified internal connections and
returns native attachment evidence separately from text retention; missing evidence reports
`CONNECTION_ATTACHMENT_UNVERIFIED`.

**Cross-platform HEC-RAS text serialization**

Model text writers now serialize CRLF on every platform, including steady flow,
plan, project, geometry, and unsteady flow files. Existing LF and CRLF inputs
remain readable; fields, encodings, and terminal-newline state are preserved.
This fixes Linux-authored steady flow files failing to load in HEC-RAS 6.6 under
Wine. The native-Linux solver path still converts to LF at execution
(`dos2unix=True` and `fix_line_endings=True` remain the defaults).

**Complete 2D perimeter inventory and area-scoped BC replacement**

`HdfMesh.get_mesh_perimeter_faces()` returns all native perimeter faces of a
named area, including unassigned faces, with native topology, full geometry,
length, and exact BC ownership. It rejects duplicate/stale ownership and
unavailable association evidence. `GeomBcLines.replace_bc_lines()` stages
complete target-area geometry and unsteady forcing replacement with backups
and rollback, preserving other areas and area-wide rainfall. Explicit clone
paths are required; native preprocessing remains a separate step. Existing
upsert and boundary-location methods retain their behavior. See the
[geometry API](../api/geometry.md#geombclines) and
[HDF API](../api/hdf.md#hdfmesh).

**Inline precipitation timing and input validation**

`RasUnsteady.set_precipitation_hyetograph()` now preserves one zero-depth start
ordinate and rounds cumulative depths before deriving native interval depths.
The written count includes that start ordinate. Regular interval-end input starts
at one interval, or includes a zero-depth row at hour zero. Align absolute observed
timestamps with the existing boundary start before writing; a depth at time `t`
represents the preceding interval.

Calls now raise `ValueError` for inconsistent cumulative depths, invalid timing,
ambiguous or unmatched named boundaries, DSS-backed precipitation boundaries,
or mixed source newlines. Named selection is exact and case-insensitive; it no
longer falls back to the first boundary. Recompute `cumulative_depth` from
`incremental_depth` when importing rounded CSV values. Convert DSS boundaries
deliberately and verify the selected area, units, start time and written values.
See the [precipitation guide](../user-guide/atlas14-precipitation.md#writing-hyetographs-to-unsteady-files)
and notebooks 721 and 917 for bounded HEC-RAS 7.0 evidence; other configurations
remain unqualified.

**MRMS absolute-time alignment and retained native evidence**

Notebook 917 now excludes MRMS accumulations ending at or before the model
start, preserves source precision, and appends an explicitly assumed dry tail.
Raw GRIB validity times, the converted hyetograph, the written boundary and
native cumulative rainfall are checked on the same UTC-equivalent model clock.
The applied boundary is the arithmetic mean of the configured rectangular
MRMS clip; the intermediate spatial DSS grids are inspected separately.

Four hourly, US-customary HEC-RAS 7.0 baseline/event computations verify
505 times across 2,705 physical Davis cells and 361 times across 19,711 New
Orleans cells. Maximum event cumulative errors against the written curves
are 2.10e-7 and 5.85e-7 inches, respectively. Saved outputs inspect those
retained computations and regenerate diagnostic figures; a fresh notebook
run defaults to native computation, but the refactored compute recipe was
only definition-executed during this inspection run and was not rerun through
the solver. Inspection/render runtime is reported separately from native run
durations.

Diagnostic maps show invert depth (water surface minus cell minimum elevation)
using one HDF-derived rendering method; reference-cell hydrographs identify
hydraulic depth separately. Maps omit network basemaps and the misregistered
optional terrain background ([issue 441](https://github.com/gpt-cmdr/ras-commander/issues/441)).
Combined animations align hourly source intervals with hydraulic frames and
label the assumed dry tail. A New Orleans detailed-polygon omission is recorded in [issue 438](https://github.com/gpt-cmdr/ras-commander/issues/438);
the omitted physical cell remains included through independent native
connectivity checks. Shared animation semantics are tracked in
[issue 440](https://github.com/gpt-cmdr/ras-commander/issues/440).
New Orleans retains a pipe-network iteration diagnostic for node 426,
"Mine Blvd - Node 1," with native `ERROR` value 0.450. Successful computation
and rainfall agreement do not establish hydraulic acceptance or spatial
rain-on-grid qualification; broader precipitation configurations remain in
[issue 398](https://github.com/gpt-cmdr/ras-commander/issues/398).

Notebook inventory now counts recorded `execution_count` values, including
silent definition cells, rather than counting only cells with saved output.
Execution counts do not establish success or freshness; evidence scope remains
explicit in the catalog.

**Fixes and documentation**

- `StormGenerator` Atlas 14 return-period labels started one class too high;
  PDS and AMS columns now match NOAA's labelled export (#470).
- API reference reorganized, with mesh diagnostics and repair coverage (#474).

### v0.103.0 (September 2026)

**Portable Execution Contracts and Request Identity**

- Run both steady and unsteady 1D/2D plans through the scheduler-neutral
  portable execution contract, with isolated runtime copies, preprocessing
  evidence, hydraulic validation, Docker/Wine execution, and Slurm transport
  (#387).
- Preserve the retained request's optional-field omissions when binding new
  execution receipts, while normalizing supplied paths, plan identifiers,
  numeric tolerances, and nested stored-map options into their portable wire
  representation (#310, #389).
- Expose separate `payload_sha256` and `specification_sha256` identities for
  retained-evidence authentication and conservative semantic comparisons.
  Receipt validation remains compatible with all earlier v1 normalized
  digests, including integer tolerance spellings.
- Credit Harris Bienn for identifying the retained-request identity defect and
  supplying the original correction and regression case. The generalized
  upstream implementation deliberately remains independent of any particular
  forecasting application or orchestration policy.


**Changes since v0.102.1 included in v0.103.0**

The following additions are absent from tag `v0.102.1` and present in
`v0.103.0`, including `RasUnsteady.get_gridded_precipitation_capabilities()`,
`set_gridded_precipitation_geotiff()` and `RasMap.list_geometry_associations()`.
Installing `ras-commander==0.102.1` is insufficient for these APIs.

**Version-Aware GeoTIFF/GRIB Precipitation Ingestion**

- Complete the HEC-RAS gridded-meteorology text block for every imported-raster,
  GeoTIFF/GRIB, and DSS authoring route (#324). Existing nonblank settings stay
  authoritative; absent or blank evapotranspiration, air-density, and
  air-pressure modes receive the RAS-authored defaults, and all `Met BC=`
  records remain contiguous after the top-level meteorology headers. This
  prevents HEC-RAS 7.0 from reporting `Error processing event conditions`
  while returning a misleading zero process exit code. Requalify the exact
  patched route end to end on Windows with HEC-RAS 7.0 and on CLB07/Wine 11
  with HEC-RAS 6.6, including temporary-HDF rainfall, completed final rainfall
  and hydraulics, and runtime-message review.
- Correct the translated NetCDF GeoTransform to GDAL ordering, with an
  independent rasterio reopen check for transform, CRS, extent, and values.
- Preserve AORC's first hourly accumulation in `create_storm_plans()` by
  passing explicit amount/mm/one-hour semantics; add a RasExamples HDF regression.
- Refresh precipitation documentation to use implemented APIs. Retire the
  obsolete notebook 722 authoring cells in favor of 727; add temporary-HDF
  checks to Atlas 14, AORC, historical-event, and HRRR workflows, correct the
  MRMS precompute plot label, and clarify uniform-boundary/WPC example scope.
- Requalify notebook 916 with archived 8 August 2024 15Z HRRR precipitation,
  18 native DSS interval grids, a no-rain control, temporary-plan-HDF forcing,
  final active-cell precipitation, hydraulic response, mass balance, runtime
  messages, and six review figures under HEC-RAS 7.0. DSS-to-temporary-HDF
  maximum error was 0.000002 inch; the final active-cell comparison had
  -0.00185-inch mean error and 0.02654-inch RMSE. Three localized cells exceeded
  0.1 foot maximum water-surface error, so the notebook maps those cells and
  retains an explicit manual-review requirement rather than presenting the
  instructional model as uniformly converged.
- Re-execute notebook 917 with two archived MRMS events and correct its
  misleading rain-on-grid title and scope. The notebook now inspects 61
  spatial DSS grids, then clearly applies intentionally area-averaged boundary
  hyetographs in four HEC-RAS 7.0 baseline/event runs. It verifies exact
  boundary totals in the final HDF, records zero flagged BCO diagnostics, and
  preserves eight review figures plus six videos. A configurable short run
  root accommodates HEC-Vortex's legacy path handling, and any unavailable
  Mapper frames are explicitly replaced from final-HDF depth results. The
  notebook retains manual review of diagnostics, rainfall, timing, terrain
  coverage, and hydraulic response; notebook 924 remains the spatial MRMS
  rain-on-grid qualification.
- Replace notebook 926's catalog-only WPC sketch with a fully executed
  DSS-to-HEC-RAS 7.0 rain-on-grid qualification using the complete 26 September
  2026 00Z WPC cycle. The notebook verifies 28 downloaded and translated grids,
  objectively selects the wettest 24-hour model window, matches DSS to the
  temporary plan HDF within 0.0000002 inch, completes no-rain and forecast
  simulations, and compares 18,066 active final-HDF cells with -0.000229-inch
  mean error and 0.003105-inch RMSE. Five embedded figures include source/DSS,
  precompute, final-forcing, hydraulic-response, and mapped convergence review.
  It also works around `qpkit 0.1.0`'s unreliable `QPFGridOptions.extents`
  result by cropping/reopening each GRIB in its native projection before the
  public DSS writer; all BCO diagnostic gates were clear, while three localized
  cells above 0.1-foot maximum WSEL error remain explicitly mapped for manual
  review.
- Replace notebook 728's unexecuted file-preparation sketch with a real
  RasExamples qualification of `copy_grid_with_zero_tail()`. The source DSS
  remains byte-for-byte unchanged; three copied records and three appended dry
  records drive a five-hour HEC-RAS 7.0 plan. The derivative matches the
  temporary plan HDF within 0.0000002 inch, the final HDF preserves an exact
  three-hour zero-rain plateau, and 18,066 active cells compare to nearest DSS
  values with 0.000005-inch mean error and 0.000693-inch RMSE. Four figures
  retain the source field, derivative timeline, temporary-HDF plateau,
  final-HDF comparison, and hydraulic result, with explicit manual diagnostics.
- Replace notebook 914's ambiguous historical-validation workflow with a fully
  executed HEC-RAS 7.0 historical-event diagnostic. The notebook verifies 48
  archived AORC hourly amounts through the durable import HDF, temporary plan
  HDF, and 18,066 active final-HDF cells within 0.000003 inch; records zero
  flagged BCO diagnostics and 0.001523% volume error; and preserves five review
  figures. USGS UTC observations are converted to Eastern local time and
  interpolated with explicit nanosecond-normalized timestamps. The gauge result
  is labeled diagnostic rather than calibration validation because reviewed
  historical boundary hydrographs, initial conditions, and gate operations are
  not included with the fixture.
- Replace notebook 915's stale live-download sketch with a deterministic,
  fully executed forecast orchestration/readiness artifact. It validates the
  current public API signatures, converts a UTC forecast cycle to the model's
  documented local time, builds and plots a contiguous production manifest,
  and visually audits the committed 916/923/924/926 component artifacts. It
  removes nonexistent APIs, invalid date-update keywords, fabricated fallback
  output, mismatched live-cycle dates, and recursive cleanup of shared data.
  The notebook explicitly does not claim independent format, model-compute, or
  HEC-RAS version qualification.
- Document notebook 916's isolated-environment requirement: `qpkit==0.1.0`
  currently uses a `pydsstools` wheel that requires NumPy 1.x, so the example
  pins NumPy below 2 and SciPy below 1.17 instead of leaving an incompatible
  latest-SciPy combination in the user's general ras-commander environment.
- Preserve native CRLF line endings when
  `configure_gridded_dss_precipitation()` writes an explicit precipitation
  ratio. Converting a HEC-RAS unsteady-flow file to mixed/LF endings could make
  valid boundary-condition and gate-control blocks appear missing during
  preprocessing.
- Qualify native DSS on CLB07/Wine 11 with HEC-RAS 6.6. The prior timeout was
  caused by the harness's disabling DLL override; removing the combined
  `mscoree,mshtml` override restored preprocessing and verified computation.
- Prevent beta versions from inheriting stable-release qualification.

- Add first-class `RasUnsteady.set_gridded_precipitation_geotiff()` support for
  one multiband GeoTIFF or a timestamped sequence of single-band GeoTIFFs.
  Inputs are normalized to cumulative precipitation, written to a validated
  content-addressed project NetCDF, and materialized through the native HDF
  writer. The `.u##` references the durable NetCDF rather than advertising
  GeoTIFF as a vendor-native HEC-RAS meteorology source.
- Add the same explicit normalization route for projected GRIB/GRIB2 through
  `set_gridded_precipitation_grib()`. WPC QPF's vendor-documented compression
  limitation remains routed through HEC-Vortex/HEC-MetVue to DSS when the local
  GDAL stack cannot decode it.
- Exercise the GRIB route with a real filtered NOAA HRRR GRIB2 precipitation
  record, including explicit message selection and positive-value native HDF
  authoring. This is format-decoding/authoring evidence; native HEC-RAS GRIB
  preprocessing remains documentation-backed until its executable matrix is
  complete.
- Require explicit timestamps, units, and rate/amount/cumulative semantics;
  validate CRS, affine orientation, square cells, band counts, monotonic time,
  nonnegative precipitation, and consistent grids. NoData fails by default and
  is converted to dry cells only with `nodata_policy="zero"`.
- Validate raster and GRIB unit metadata as temporal semantics as well as depth
  units, including HEC-RAS rate spellings such as `mmph` and GDAL's
  `GRIB_UNIT`; reject rate/amount mismatches and non-hourly rates that require
  an explicit conversion.
- Make the persistent cache genuinely semantic: source paths no longer affect
  identity, and reuse verifies values, time/x/y coordinates, CRS, transform,
  units, and temporal type before accepting an existing NetCDF.
- Add `PrecipCapabilities` and
  `RasUnsteady.get_gridded_precipitation_capabilities()` so HEC-RAS 5.x is
  rejected for global gridded meteorology and the 6.0-6.1 ratio and
  6.0-6.3.1 period-average timing defects are visible to callers.
- Make source/route qualification fail closed for invalid combinations and
  retain exact release-level evidence rather than extrapolating to patch
  releases that were not tested.
- Apply the HEC-RAS 6.0-6.1 ratio safeguard to DSS as well as raster inputs,
  including retained text settings, while allowing `ratio=1.0` to clear an
  ineffective value. Preserve the established
  `set_gridded_precipitation()` `None` return contract; the new source-specific
  adapters provide structured result objects.
- Extend the process-local WMIC compatibility shim from HEC-RAS 6.3 to the
  executable-evidence-backed 6.1-6.3 family. This repairs modern-Windows solver
  startup without modifying HEC-RAS or the caller's environment.
- Add notebook 729 and an opt-in RasExamples qualification test. A native
  Windows HEC-RAS 6.6 run imported a deterministic 4-by-17-by-24 cumulative
  GeoTIFF-derived cube, materialized fresh temporary-plan-HDF rainfall,
  completed the Bald Eagle p06 simulation, and produced positive final
  per-cell precipitation and hydraulic results. The notebook preserves the
  source, precompute, rainfall, and hydraulic figures for manual review.
- Qualify the same public GeoTIFF workflow end to end on CLB07 with HEC-RAS
  6.6 under Wine 11.0: preprocessing emitted the expected four solver rows,
  runtime messages contained no precipitation error, and the final HDF held
  positive cumulative rainfall and hydraulic depth across the mesh.

**Native Gridded-Precipitation Authoring and Precompute Readiness (#371)**

- Add `RasPrecipHdf`, a focused writer for HEC-RAS's native
  `Precipitation/Imported Raster Data` payload. Grids are normalized to
  north-up/west-first order, regular square cells are required, dataset chunking
  follows native HEC-RAS specimens, and invalid inputs are rejected before the
  HDF is changed.
- Make `RasUnsteady.set_gridded_precipitation()` fail fast for missing files,
  dependencies, and variables; create a missing `.u##.hdf`; write the HDF
  before changing the `.u##` text; and expose source `units`, `value_type`,
  `first_timestep_hours`, and precipitation `ratio`. Rate, interval-amount, and
  cumulative inputs are now converted explicitly instead of assuming an hourly
  rate and silently discarding the first band.
- Require solver-ready precipitation during `RasPreprocess.preprocess_plan()`.
  For a gridded-rain plan, the early `.bco` marker is no longer sufficient:
  preprocessing waits for fresh, complete artifacts and the materialized
  plan-HDF `Precipitation/Values` and `Timestamp` datasets. An `Imported
  Raster Data` payload by itself is reported as incomplete rather
  than being returned as a successful Linux precompute.
- Qualify the complete public-API workflow on CLB07 with HEC-RAS 6.6 under
  Wine 11.0 and the native Linux solver. Both a 7-by-25 test payload and the
  reported 76-by-1190 dimensions materialized correctly and were read by the
  solver with no precipitation errors. The native `Imported Raster Data`
  group is the correct authoring location; HEC-RAS preprocessing creates the
  shallower solver-facing datasets.
- Restore the remaining safeguards from the earlier unmerged feature branch:
  AORC storm-plan creation now validates each caller-supplied NetCDF before
  cloning, gridded DSS configuration preserves mapped-drive paths with
  `RasUtils.safe_resolve()`, and unreadable precipitation sidecars emit a
  diagnostic warning instead of being silently ignored.
- Expand notebook 924 into an explicit authoring/precompute/postcompute
  qualification. A Windows HEC-RAS 7.0 run materialized a 5-by-30 source grid,
  produced positive cumulative rainfall in 18,066 mesh cells, and produced a
  nonzero hydraulic response. The finalized code also requalified on CLB07
  with HEC-RAS 6.6/Wine 11.0, materializing aligned 7-by-25 `Values` and
  7-element `Timestamp` datasets.

**Geometry Association Preflight and Manning Diagnostics (#370)**

- Add `RasMap.list_geometry_associations()` for a live, one-row-per-geometry
  inventory of compiled-HDF terrain, land-cover, infiltration, and sediment
  associations, including every referencing plan and resolved-path health.
  Add `RasMap.validate_geometry_associations()` for explicit preflight gates;
  `.rasmap` layer registration is not treated as a geometry association.
- Make partial `RasMap.set_geometry_association()` updates verify that omitted
  associations survive the native HEC-RAS command. Ambiguous implicit
  selection among multiple registered classification layers now warns and
  recommends an exact path.
- Warn before both property-table entry points when the compiled geometry has
  no land-cover association or references a missing file. HEC-RAS can report
  property-table and plan-compute success in this condition while silently
  falling back to the 2D area's scalar Manning value.
- Extend `HdfLandCover.audit_final_mannings_n()` with independent cell-center
  and face-value requirements. This permits the solver-authoritative
  `Cells Center Manning's n` array to be a required pre- and post-compute gate
  instead of inferring success from face tables.
- Qualify the missing-association and explicit-association cases end to end on
  Muncie with HEC-RAS 6.6 under Wine 11.0 on CLB07. The missing case completed
  without a relevant HEC-RAS message and remained uniformly 0.06; the explicit
  association preserved terrain and propagated 0.123 into the temporary and
  final plan HDFs.

### v0.102.1 (September 2026)

**FEMA eBFE Source Library and Example Dashboard**

- Add fail-closed source adapters for Austin–Oyster (12040205), Upper
  Guadalupe (12100201), Pedernales (12090206), Cibolo (12100304), and Medina
  (12100302), including immutable source identity checks, deterministic
  delivery repairs, reusable-output audits, and study-specific Records of
  Deficiencies (#373, #377, #378).
- Add exact API-derived model polygons and linked source records to the example
  projects dashboard. Pedernales is represented by the union of all 530 active
  1D model footprints; Upper Guadalupe and Medina retain their individual 2D
  submodel extents rather than watershed bounding boxes.
- Record reviewed runtime qualification without overstating completed results:
  all 530 Pedernales plan-01 runs passed; Cibolo plan 14 and four source-complete
  Medina projects reached owned unsteady-solver startup; Upper Medina
  Headwaters remains blocked by its undelivered modified terrain.
- Preserve fresh organizer manifests as pending until those exact organized
  copies run, while keeping durable isolated-copy qualification in the source
  registry. Large 2D runs use fixed local execution copies while authoritative
  sources and receipts remain in the CEWS data library.

**HEC-RAS 5.0.7 Unsteady Startup Detection**

- Recognize `RasUnsteady64.exe` and its extensionless process name as owned
  unsteady-solver startup signals while retaining exact process ownership,
  fresh-artifact, and quiescence checks (#373).

**Refinement-Region Authoring and Mesh Density (#369)**

- Author real geometry through RAS Mapper's native `MeshRegions` layer on
  Windows/Wine, with a same-file backup and a fresh product reload before
  success is reported. The portable/synthetic fallback now writes all nine
  native Attributes fields and the semantic polygon dataset metadata instead
  of the incomplete three-field record that RAS Mapper silently ignored.
- Pass every active refinement-region FID to
  `PointGenerator.RegenerateMeshPoints`; previously the region argument was
  always empty, so valid regions still had no effect on seed density.
- Add a region-only `RasExamples` Chippewa_2D integration gate. A 200-ft base
  mesh becomes a locally 40-ft mesh, with product reload and measured
  inside-polygon nearest-neighbor spacing asserted. Native Windows results are
  identical on installed HEC-RAS 6.0, 6.1, 6.2, 6.3, 6.3.1, 6.5, 6.6, and
  6.7 Beta 5; 6.4/6.4.1 was not locally installed for qualification. HEC-RAS
  6.6 also passes under Wine 11.0 on CLB07 for both the product-layer writer
  and the native-schema fallback: 2,118 generated computation points, 4,376
  faces, 1,600 centers inside the region at 40-ft median nearest-neighbor
  spacing, and 122.327 ft outside. The Wine runner prepares the documented
  task-local `C:\Python311\GDAL` link from Linux before loading RAS Mapper.

Implementation provenance: an anticipatory version of these corrections was
preserved in July on the unmerged `codex/h-native-mesh-authoring` branch
([commit `9a963aa37`](https://github.com/gpt-cmdr/ras-commander/commit/9a963aa3781729a9d0db31fe0c3206c3e3566c78)).
That work was never opened as a PR or merged because refinement-region
authoring had not yet been needed directly. This release ports only the focused
authoring, schema, activation, and regression-test changes rather than the
branch's larger native-host experiment.

### v0.102.0 (September 2026)

**Headless Mesh Generation on HEC-RAS 6.0 – 7.0.1**

- `GeomMesh.generate()` now works with HEC-RAS 6.0 through 7.0.1, including
  the 6.7 betas. Previously it required 6.6 or later and failed on 6.0 – 6.5
  with a .NET "No method matches" error (#367).
- Adapt to the RasMapperLib signatures that changed between releases: the
  `MeshFV2D` constructor (minimum face-length ratio added in 6.6), the
  breakline-aware `RegenerateMeshPoints` seeding (4, 6, or 7 parameters), and
  `CreatePropertyTables`, so `GeomMesh.compute_property_tables()` also works on
  6.0 – 6.2. Before 6.6 the minimum face-length ratio step of the retry ladder
  is skipped because RasMapperLib has no such parameter.
- Find HEC-RAS 6.0 – 6.5 when no newer release is installed, and replace the
  misleading "HEC-RAS 6.6 not found" error.
- Meshes and seed points are identical to 6.6 on every release tested, natively
  on Windows and under Wine for 6.5, 6.6, and 7.0.1.

**Preprocessing on HEC-RAS 6.0 – 6.2**

- `RasPreprocess.preprocess_plan()` no longer reports success when HEC-RAS
  6.0 – 6.2 skip the geometry because a referenced land-cover, infiltration,
  or sediment file is missing. With those releases it now fails before launch
  and names each missing file. HEC-RAS 6.3 and later are unaffected (#367).

**Documentation**

- Add "HEC-RAS Version Support for Headless Mesh Generation" to the geometry
  API docs: supported releases, why each needs different calls, known
  limitations, version selection, and Wine notes (#367).

### v0.101.0 (September 2026)

**RasMapperLib Saves Under Wine**

- Fix `GeomMesh.generate()` under Wine, where it reported success but left the
  geometry HDF unchanged and wrote stale perimeter-cell centers as 2D seed
  points, so HEC-RAS preprocessing failed with "N point(s) detected outside
  the perimeter of the 2D-area" (#361, #363).
- Fix `RasGeometryCompute.audit_reach_lengths()` under Wine, where the
  recomputed reach lengths were discarded before they were saved (#363).
- Hold RASMapper's own `MultiLayerReloadSuppressor` over in-process geometry
  edits and saves through the new
  `ras_commander.dotnet.geometry_save.suppress_feature_table_reloads()`, so a
  feature layer's file watcher can no longer reload stale data from disk
  partway through `RASGeometry.Save()`. Results under Wine now match native
  Windows for HEC-RAS 6.6 and 7.0.1.

**Portable Steady Execution**

- Add the portable container steady execution stack: the v1 request and
  receipt contract, the in-container `execute_request` entry point with the
  Linux-to-Wine handoff, `RasPortableDocker`, `RasSlurm`, and a stdlib-only
  Slurm launcher (#358).
- Add an optional `stored_maps` block to portable steady requests. Stored
  steady-profile maps are generated only after the hydraulic results pass
  validation, and the outcome is recorded in the receipt (#360).
- Add `RasQualification.stage_project()`,
  `RasQualification.project_tree_fingerprint()`, and
  `validate_steady_results()` (#355).

**Steady Flow Files and Stored Maps**

- Keep every numeric field written to steady flow files within HEC-RAS's
  8-character fixed-width columns (#356).
- Treat `map_types` as exact for `RasMap.store_all_maps(mode="steady_profiles")`
  and allow `inundation_boundary` to be combined with it, so callers can turn
  off the inundation boundary polygon (#357).
- Recognize RASMapper's inundation boundary file names that carry the
  specified depth, and keep the map products that were produced when one is
  missing (#359).
- Run the stored-map helper from local storage when the project is on a
  network filesystem, avoiding the .NET remote-assembly load failure
  (`0x80131515`) (#362).

**USGS 3DEP Terrain**

- Select 3DEP projects by coverage, newest per area, instead of a single
  newest project, closing silent coverage gaps (#354).
- Add `Usgs3depAws.build_terrain_raster()` for one gap-free, project-CRS
  GeoTIFF with prioritized backfill and explicit vertical unit conversion,
  plus `plan_terrain_tiles()` and `prefetch_terrain_tiles()` for offline
  builds from a shared tile store (#354).
- Record per-tile download provenance, and locate 1 m tiles by their north
  edge (#354).

### v0.100.0 (September 2026)

**Text and HDF Geometry Extents**

- Build 1D model footprints directly from plain-text `XS GIS Cut Line`
  endpoints when compiled geometry HDF content is absent or incomplete.
- Prefer usable HDF geometry component by component, then fill missing 1D,
  2D, and storage-area geometry from the matching text geometry file.
- Enable the fallback by default across project extents, WGS84 bounds, and
  GeoJSON export. Set `fallback_to_plaintext=False` to require HDF-only
  results.
- Make `include_storage=True` include storage-area polygons from HDF through
  `HdfStruc.get_storage_area_polygons()` before considering text geometry.
- Preserve geometry provenance in 1D breakout catalogs and improve HDF
  cross-section handling for legacy schemas, multipart cut lines, explicit
  project context, and exact edge-line diagnostics.

**1D Breakout and Network Conflation**

- Add generic, extent-first `RasNetworkConflation` workflows with pluggable
  NWM Hydrofabric and NextGen adapters, candidate evidence, coverage metrics,
  and fail-closed topology handling.
- Add `RasBreakout1D` for independent one-reach steady-flow breakouts with
  separate buffered compute and one-cross-section-overlap raster domains.
- Add `RasBreakout1D.assemble_network_edge()` to combine adjacent source-model
  slices into one restationed project while preserving complete node blocks,
  source provenance, steady-flow changes, and endpoint boundaries.
- Resolve joins against source centerlines, reject intersecting cross-source
  cut lines, recompute main-channel lengths, and expose station and seam
  GeoDataFrames. Overbank reach lengths remain provisional until the caller
  selects complete regeneration or join-boundary-only recomputation.

**Exact 2D Geometry Preparation**

- Add guarded, atomic replacement of breaklines, refinement regions, and
  reference lines, plus exact geometry-text-to-HDF refresh through the
  explicitly initialized HEC-RAS version.
- Add `RasBreakout2D` for contained pure-2D breakout preparation with
  one-base-cell inward-containment checks, transactional restoration of
  non-target HDFs, association preservation, remeshing, and parent cut-face
  flux evidence. It prepares geometry but does not author boundary conditions
  or claim a hydraulic run.

**Cross-Section and Steady-Map Primitives**

- Add `RasCrossSections.get_points()` and `HdfXsec.get_xs_coords()` as the
  unified text/HDF cross-section point export, preserving native elevations,
  point order, Manning zones, banks, CRS, units, and source metadata.
- Add batched steady-profile mapping through
  `RasMap.store_all_maps(mode="steady_profiles")` and
  `RasProcess.store_maps_at_steady_profiles()`, using one temporary RASMapper
  transaction and one aggregate helper launch per plan.
- Add strict standalone-result unit metadata through
  `HdfBase.get_result_unit_metadata()` while retaining the project text marker
  as authoritative when a `.prj` file is available.

**Federal Model Sources and Archive Recovery**

- Add Alabama BLE watershed discovery, verified download, safe extraction,
  organization, portable inventory generation, and map-catalog integration.
- Add Alabama Flood Effective and Preliminary model adapters using the shared
  hardened ArcGIS, provenance, download, and extraction machinery;
  Preliminary sources remain explicitly non-regulatory.
- Add a bounded, forward-walking reader for eBFE ZIP deliveries that lack an
  End of Central Directory record, with CRC and size verification and explicit
  truncation reporting.
- Add the optional `ebfe` extra for Deflate64 ZIP method 9 on supported Python
  versions, plus a common renderer for engineer-facing eBFE audit and repair
  documents.

**Named eBFE Workflows and Example Library**

- Add source, organization, and deficiency-review workflows for the five-model
  San Gabriel suite, the 2,378-project Lower Colorado-Cummins steady 1D
  collection, and the four linked Double Mountain Fork Brazos 2D projects.
- Preserve delivered terrain and resource relationships, guard source-specific
  repairs with fingerprints, and distinguish static delivery closure,
  preprocessing readiness, and full hydraulic qualification.
- Publish exact API-derived project footprints in the Example Projects
  dashboard, including distinct San Gabriel and Double Mountain Fork model
  extents, project-specific evidence links, and guarded viewer links that are
  disabled when manifests are unavailable or invalid.
- Document the San Gabriel supplied-versus-rebuilt maximum-WSE COG comparison
  and validate its COG layout, CRS, masks, and pixel statistics without
  overstating source-terrain reproducibility.

**RASMapper and Legacy Execution Compatibility**

- Make `rasmap_df` parse outcomes observable through additive path, lifecycle,
  document-error, and field-error provenance while preserving its single-row
  summary and valid sibling layers after partial parsing.
- Use the verified project-first command layout for HEC-RAS 5.x, retain the
  explicit project/plan layout for 6.0+, and safely match project-only legacy
  launches during cancellation.
- Validate exact, release-specific Terms and Conditions sentinels, fail before
  compute when acceptance is definitively absent, and mutate acceptance state
  only through explicit `RasTcu.accept()` calls.

**Execution Evidence and Cleanup**

- Add `RasCmdr.inspect_execution_evidence()` for immutable, source-aware
  completion observations across HDF, stored-message, legacy-output, process,
  and Controller channels.
- Preserve unavailable, uninspected, failed, and explicit-false states rather
  than collapsing them into one boolean, and require exact `Complete Process`
  records instead of matching misleading substrings.
- Select the result family from the plan program version, fail closed on unsafe
  ambiguity or conflicting completion evidence, and keep mechanical completion
  separate from errors, freshness, runtime, and hydraulic acceptance.
- Add `RasCmdr.remove_plan_execution_artifacts()` and apply exact artifact
  ownership, cleanup, freshness, process-exit, and transactional publication
  rules across local, parallel, Controller, Docker, PsExec, and remote
  workflows. Opposing result formats are normalized around each owned run.
- Preserve mapped-drive launch paths, reject stale byte-identical results, and
  report structured preflight and execution details through `ComputeResult`.

**Matched Docker Compute**

- Add a matched Wine preprocessing and native Linux unsteady-compute workflow
  for HEC-RAS 6.5, 6.6, and 7.0.1.
- Add CPU selection, progress callbacks, validated resume behavior, sequential
  batch execution, host-side receipt verification, and a stable batch-summary
  schema.
- Include the scoped container build assets and operational guidance while
  excluding generated qualification payloads and duplicate release records.

### v0.99.2 (August 2026)

**Native Registered-Terrain Export**

- Add `RasTerrain.export_rasmapper_terrain()` for supervised, bounded RAS
  Mapper single-raster export with native source ordering, stitches, masks,
  optional vector modifications, semantic validation, and Windows/Wine support.
- Deprecate the row-sampled
  `RasTerrainMod.compute_modified_terrain_raster()` compatibility method in
  0.99.2. New callers should use the native registered-terrain export; removal
  is scheduled for 1.1.

**Lean Command-Line Compute Integration**

- Add `ras-commander[compute]` (and the `execution` alias) for command-line
  `RasCmdr.compute_plan()` workers without RasControl/COM or the geospatial and
  plotting dependency stack.
- Add `ras_commander.compute` as a narrow integration facade for project
  inventory, plan execution, compute-message parsing, and direct steady-result
  HDF extraction.
- Preserve normal compute semantics, including ras-commander-owned command
  construction and post-compute DataFrame refreshes; no reduced-refresh flags
  were added.
- Lazy-load optional top-level and HDF exports so the lean install remains
  import-safe, while retaining the historical public import names. The `full`
  extra restores the previous broad dependency surface.
- Keep lightweight map option types available from their historical modules,
  including their documented and pickle-visible module identities, without
  importing the optional geospatial stack into a compute-only worker.
- Correct HDF steady `max_depth` extraction to use `Maximum Depth Total`
  instead of `Hydraulic Depth Channel`, expose hydraulic depth separately, and
  join downstream channel reach length by full river/reach/station identity.
  Result arrays now fail closed when profile or cross-section dimensions do
  not align. Immutable HEC-RAS 6.0.0, 6.3.1, 6.4.1, 6.6, and 7.0 fixtures
  cover the available 6.x-to-7.0 steady-result schemas and sentinel
  normalization behavior.
- Qualify the narrow `RasCmdr.compute_plan()` path against exact HEC-RAS
  6.3.0.2 under Wine without RasControl/COM. The real 38-row ras2fim result CSV
  is byte-identical to the immutable Windows Controller baseline; the
  [qualification report](hec-ras-6302-wine-compute-plan-qualification.md)
  records identities, TCU handling, failed experiments, parity, and remaining
  downstream gates.
- Extend the lean `ras_commander.compute` facade for Linux-hosted unsteady
  workflows. `RasPreprocess.preprocess_plan()` now recognizes an owned
  `RasUnsteady.exe` plus complete `.tmp.hdf`/`.b##`/`.x##` artifacts when a
  release leaves `.bco` empty, records the exact stop or full-result-copy path,
  fails closed on timeout and legal-assent dialogs, and supervises only the
  launched process tree. `run_ras_geom_preprocess()` adds the matching bounded
  vendor geometry-preprocessor step with hashes, message parsing, and semantic
  HDF checks.

**C01-C06 Reliability Hardening**

- Preserve the existing precipitation-file line endings and surrounding bytes
  during targeted key replacement, and fail closed on malformed or ambiguous
  records instead of rewriting them speculatively.
- Fail closed when DSS boundary selection or timestamp representation is
  ambiguous rather than silently selecting a pathname or truncating time.
- Reject timezone-aware DSS writer inputs until the caller explicitly selects
  a model clock, expose explicit DSS6/DSS7 selection for grid creation, and use
  canonical `area_2d` / `bc_line_name` inventory columns while retaining the
  deprecated `sa_2d_name` / `bc_line` aliases for compatibility.
- Treat native HDF result datasets as read-only inputs when deriving missing
  depth products, and fail closed when required mesh topology or result
  alignment cannot be established.
- Require exact legacy completion evidence before exporting result products,
  exclude nonfinite result samples from raster interpolation, and omit
  unavailable hydrograph variables from exported Parquet metadata.
- Treat equivalent HRRR timestamps as equal across differing NumPy datetime
  storage resolutions, avoiding false cycle-plus-step validation failures.
- Allow initial-condition method mutation against an explicit unsteady-flow
  path without requiring unrelated global project initialization.
- Match 1D and 2D unsteady boundary blocks with exact semantic selectors and
  fail closed on ambiguous or index-mismatched DSS-link mutations.
- Restore the concise plan-geometry mutation summary at INFO while retaining
  file paths and refreshed DataFrames at DEBUG.
- Normalize relative components in mapped-drive fallbacks without converting
  HEC-RAS-compatible drive-letter paths to UNC paths.

### v0.99.1 (July 2026)

**Qualified Raster Processing on Linux/Wine**

- Add the `hecras-setup-linux-wine-ras2cng` skill, fail-closed host preflight,
  and notebook 511 for isolated headless deployments.
- Serialize RASMapper stored-map helpers under Wine and constrain the inherited
  helper process tree to one CPU, avoiding nondeterministic CLR access
  violations and non-returning mapper calls observed with unsafe CPU topology.
- Require one writable Wine prefix and project copy per task; scale concurrent
  work across isolated tasks rather than sharing an active prefix or HDF model.
- Qualify Muncie HEC-RAS 7.0.1 WSE, depth, and velocity rasters against the
  Windows golden with exact dimensions, georeferencing, and pixel hashes.
- Deprecate `mode="native"` in favor of `mode="configured"`; configured maps use
  the packaged RAS Mapper helper because `RasProcess.exe StoreAllMaps` does not
  preserve the required stored-map interpolation/render behavior.

**Raster Processing Performance**

- Add typed StoreMap performance policies, physical-memory and Windows-commit
  admission, terrain-based worker estimates, and child-scoped GDAL controls.
- Add memory-aware independent-map processing on Windows with profiling and
  self-contained performance decision reports.
- Preserve ordered serial handling for products that cannot safely be generated
  as independent map-helper processes.

**Raster BenefitArea Analysis**

- Add pair-aware `RasProcess.store_maps(..., benefit_area=...)` orchestration
  with Depth-only defaults and optional supplemental WSE outputs.
- Add categorical BenefitArea GeoTIFF generation from aligned pre/post Depth
  maps, configurable thresholds and boundaries, and optional four-connected
  component filtering.
- Add optional exact-cell-edge polygon outputs in GeoPackage, Shapefile,
  GeoJSON, and GeoParquet formats.
- Require one readable, projected, one-band single-TIFF terrain and provide
  actionable terrain creation, registration, and selection guidance.
- Verify both plan HDFs and populated 2D flow areas reference that same terrain
  before mapping; RAS Mapper terrain visibility does not override plan-HDF
  terrain associations.

**HRRR Forecast Timing**

- `PrecipHrrr.get_basin_average()` now returns source-derived `valid_time` and
  fractional `forecast_lead_hours` columns for hourly and subhourly products.
- The legacy 1-based `forecast_hour` record index remains available for
  compatibility but is no longer described as elapsed forecast time.
- Basin-average INFO logging now reports record count, valid-time spacing, and
  the lead-hour range instead of treating every record as one hour.

### v0.98 series (June 2026)

These concise entries reconstruct source-version changes, rather than asserting
unverified package-upload dates:

- **0.98.0:** include `sources.state` and `remote.docker` in built wheels
  ([packaging fix](https://github.com/gpt-cmdr/ras-commander/commit/34f5f8529e1f94212847b32d08cadee906951d7c)).
- **0.98.1:** finish the documentation-host migration and synchronize version
  metadata ([source change](https://github.com/gpt-cmdr/ras-commander/commit/d5f770e61d8ed5b8a80684421f80580fdffe35a6)).
- **0.98.2:** add library discovery helpers `docs()`, `agent_guide_text()` and
  `agent_guide_path()`, packaged agent guidance and documentation links in errors
  ([source change](https://github.com/gpt-cmdr/ras-commander/commit/f7b77fb03a6e233f08c27d124e2f281d5d8165c2)).

### v0.97.0 (May 2026)

The [version-setting commit](https://github.com/gpt-cmdr/ras-commander/commit/52b3bc593883f8d901d4a4bcbf6b054f62625ed4)
revised notebook 414's depth-varying Manning workflow to retain a baseline
comparison and removed its multiplier demonstration. This is a source-history
summary, not a claim that every intervening change was newly introduced here.

### v0.96.2 (May 2026)

**Precipitation & Dependencies**

- Bump hms-commander dependency to >=0.3.1 (probability_column support)
- Add ABM textbook validation notebook (723) with hms-commander integration
- Fix precipitation hydrograph incremental-depth formatting in RasUnsteady
- Fix Plan 07 uniform precipitation and mode conflict in 722 notebook

### v0.96.0

**1D Geometry Authoring Sprint**

- **GeomCrossSection**: Robust 1D cross-section builder API with terrain sampling, NLCD Manning's n, Douglas-Peucker reduction
- **GeomBridge**: Bridge geometry authoring API (deck, piers, abutments, approach sections)
- **GeomLevee**: Levee read/write API with station-only parsing support
- **GeomCrossSection**: Blocked obstruction read/write exposed as public API
- **HdfStorageArea**: Volume-elevation curve extraction from HDF
- **ManningsFromLandCover**: NLCD-to-Manning's n assignment with block limit enforcement
- **Breaking**: `CoastalBoundary` moved to `ras_commander.boundaries` subpackage

### v0.95.0

**Mesh Generation & Land Classification**

- **GeomMesh**: Headless 2D mesh generation via RasMapperLib.dll (text-first architecture, auto GDAL, cell size sync)
- **GeomStorage**: 2D flow area perimeter writer with breakline spacing, refinement regions, property tables
- **RasPermutation**: Parameter sweep framework with Cartesian product generation
- **HdfResultsQuery**: Spatial query class for 2D mesh results
- **HdfLandCover**: `set_landcover_mannings_n()` for native RASMapper sidecar updates (`set_landcover_raster_map()` remains a compatibility alias)
- **RasCalibrate**: Calibration framework with grid search and scipy optimize
- **GeomReferenceFeatures**: Reference lines and points for 2D calibration
- Cloud-native export notebooks (960–962) with GeoParquet and COG workflows
- eBFE delivery validation notebook suite (950–957)

### v0.94.0

**HEC-RAS 7.0 Support**

- Default HEC-RAS version bumped from 6.6 to 7.0 across repo
- Release tag mapping for HEC-RAS 7.0 in RasExamples
- Blank HEC-RAS 7.0 template project scaffold
- `RasUtils.discover_ras_versions()` with Registry and Wine/Linux support
- `UsgsObservations` and `UsgsDrainageAreaComparison` study primitives
- STOFS-3D coastal boundary notebook rewrite (917)

### v0.93.0

**Notebook QAQC & Stability**

- QAQC all 69 example notebooks — 59 pass, 15 issues fixed
- Filter non-XS types in HTAB/check consumers
- GeomStorage Round 2 QAQC (precision overflow, control chars)
- `RasProcess`: Honor configured Wine executable for Linux builds
- Papermill as primary notebook execution engine

### v0.92.0

**Plan Management & Map Storage**

- `RasPlan.delete()` and `renumber()` for plans, geometries, and flow files
- `RasMap.add_calculated_layer()` for WSE comparison layers
- `compute_modified_terrain_raster()` for full-resolution terrain mod export
- `RasCmdr`: Scope parallel consolidation to plan outputs
- `RasProcess`: Adaptive render mode for cross-version compatibility
- `GeomStorage`: 2D subgrid sampling options API (spatially varied Manning's on faces, composite classification)
- Fix `RasCheck` HTAB defaults and surface notebook errors

### v0.91.0

**Terrain Modifications & GUI Automation**

- `RasTerrainModWriter`: Line and polygon terrain modification HDF/rasmap writing (high ground, channel, fill surface, detention pond)
- `RasTerrainMod`: Terrain profile and volume comparison via RasMapperLib.dll
- `HdfInfiltration`: Final Manning's n and infiltration APIs
- `HdfLandCover`: Land-cover sidecar extraction
- GUI floodplain mapping automation with HDF completion detection
- `RasPreprocess`: Public API for Linux preprocessing (Phase 1)

### v0.90.1

**Linux Execution & Agent Integration**

- `RasCmdr.compute_plan_linux()` for native Linux HEC-RAS execution
- `RasProcess`: Output path parameter and `store_all_maps()` method
- SA polygon extraction from geometry HDF
- GUI subpackage extracted from monolithic `RasGuiAutomation`
- Linux execution notebook (510)

### v0.89.0–v0.89.2

**DSS ReLink, File Operations, XYZ Extraction**

- DSS ReLink primitives for HMS-RAS boundary matching
- `RasPlan.delete()` and `renumber()` operations for all file types
- `RasProcess`: Linux/Wine support for headless map generation
- `GeomCrossSection.get_xs_coords()` for plain-text XYZ extraction
- Description read/write for all HEC-RAS file types
- `results_df` returned from compute functions
- Dynamic section-end search (replace fixed `DEFAULT_SEARCH_RANGE`)

### v0.88.0–v0.88.6

**Precipitation, Callbacks, USGS, Remote**

- `StormGenerator`: Static API for Atlas 14 DDF download and hyetograph generation
- `Atlas14Storm`, `FrequencyStorm`, `ScsTypeStorm`: HMS-equivalent precipitation methods
- `stream_callback` parameter for real-time execution monitoring
- `ConsoleCallback`, `FileLoggerCallback`, `ProgressBarCallback`, `SynchronizedCallback`
- USGS gauge integration (spatial discovery, data retrieval, gauge matching, BC generation)
- `RasModPuls`: Modified Puls routing extraction from 2D simulations
- `HdfChannelCapacity`: 1D channel capacity analysis (multi-AEP)
- `AbmHyetographGrid`: ABM hyetograph grid generation
- `results_df` fallback for HEC-RAS pre-6.4 versions
- Remote execution subpackage reorganization

### v0.85.0

**Remote Execution Subpackage**

- Refactored `ras_commander.remote` from module to subpackage
- Added `DockerWorker` for container-based execution
- Lazy loading for remote dependencies
- Optional extras: `[remote-ssh]`, `[remote-aws]`, `[remote-all]`

### Earlier Versions

See [GitHub Releases](https://github.com/gpt-cmdr/ras-commander/releases) for complete history.

## Upgrade Guide

### From v0.95 to v0.96+

**Breaking Changes**:

- `CoastalBoundary` moved from `ras_commander` to `ras_commander.boundaries`

**Migration**:
```python
# Old
from ras_commander import CoastalBoundary

# New
from ras_commander.boundaries import CoastalBoundary
```

**New Features**:
- Import `GeomCrossSection` for the cross-section builder
- Import `GeomBridge` for bridge authoring
- Import `HdfStorageArea` for volume-elevation curves
- Import `ManningsFromLandCover` for NLCD Manning's n

### From v0.93 to v0.94+

**Breaking Changes**: None

**New Features**:
- Default version is now HEC-RAS 7.0 (pass `"6.6"` explicitly for older versions)
- Import `RasPermutation` for parameter sweeps
- Import `RasCalibrate` for calibration workflows
- Import `HdfResultsQuery` for spatial queries

### From v0.90 to v0.91+

**Breaking Changes**: None

**New Features**:
- Import `RasTerrainModWriter` for terrain modifications
- Import `RasTerrainMod` for terrain comparison (Windows only)
- Import `HdfInfiltration`, `HdfLandCover` for land-cover APIs

### From v0.88 to v0.89+

**Breaking Changes**: None

**New Features**:
- `StormGenerator` instance API deprecated (use static methods with `ddf_data=`)
- Import `RasModPuls` for Modified Puls routing
- `stream_callback` on sequential `compute_plan()` / `compute_test_mode()`;
  `compute_parallel()` does not accept this callback

## Deprecation Policy

- Consult each API's deprecation warning and migration notes for its replacement
  and removal schedule; there is no universal two-minor-version removal rule.
- Pre-1.0 releases have included breaking changes, including the `CoastalBoundary`
  import relocation described above. Review migration notes when upgrading.
- Pin the package version or source commit for reproducible workflows, and retain
  the HEC-RAS runtime version separately. A successful run on one runtime does
  not qualify other releases.
