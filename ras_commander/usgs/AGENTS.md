# USGS Integration Contract

This file is the canonical local instruction file for `ras_commander/usgs/`.

## Scope

- Parent guidance from `ras_commander/AGENTS.md` and the repo root still applies.
- This directory handles USGS NWIS retrieval, gauge matching, boundary generation, validation metrics, and real-time monitoring.

## Workflow Stages

1. Discover gauges spatially.
2. Retrieve data and metadata.
3. Match gauges to model features.
4. Resample or align time series to model intervals.
5. Generate boundary-condition inputs or validation comparisons.
6. Produce metrics, plots, or a reusable gauge catalog.

## Core Modules

- Retrieval and metadata: `core.py`
- Spatial discovery: `spatial.py`
- Matching: `gauge_matching.py` (1D cross sections, 2D flow-area containment, and 2D
  cell/face matching: `GaugeMatcher.match_gauge_to_2d_cell()`, `match_gauge_to_2d_face()`,
  `match_gauge_to_2d_elements()`)
- Vertical datum: `datum.py` (`UsgsVerticalDatum`, `VerticalDatumError`); gauge metadata
  records `gage_datum_code` next to `gage_datum_ft`
- Time series handling: `time_series.py`
- Boundary generation: `boundary_generation.py`
- Initial conditions: `initial_conditions.py` (`generate_ic_from_usgs()`: auto-discover gauges, match to XS, retrieve USGS values, assemble IC table)
- Real-time workflows: `real_time.py`
- Catalogs and persistence: `catalog.py`, `file_io.py`
- Validation and plotting: `metrics.py`, `visualization.py`
- Rate limiting and study helpers: `rate_limiter.py`, `study.py`

## Critical Rules

- Respect USGS service limits. Keep rate limiting intact.
- Preserve GeoDataFrame-based spatial workflows where they already exist.
- Keep parameter-code handling explicit and correct for flow vs stage.
- Match gauges to model features using the established spatial and metadata heuristics rather than ad hoc nearest-point shortcuts.
- When generating boundary conditions, preserve HEC-RAS formatting expectations.
- 2D cell/face matching refuses geometry with a missing or geographic CRS, reprojects the
  gauge into the mesh CRS, and takes a required `max_distance_m` in metres (converted from
  the CRS linear unit); beyond it the match is `None`, never a far-away element. `cell_id`
  and `face_id` repeat between 2D areas, so keep `mesh_name` in the key. Ghost cells are
  excluded by default and fail closed: `HdfMesh.get_mesh_cell_points()` returns ghost centers
  without a flag, so a cell table lacking an `is_ghost_cell` column is refused unless the
  caller passes `assume_physical_cells=True` (read with `include_ghost_cells=False`) or
  `exclude_ghost_cells=False`. `match_gauge_to_2d_elements()` does this itself, and returns the
  cell with `face_id=None` when the matched mesh has no face topology.
- Never compare gauge and model elevations across vertical datums silently.
  `UsgsVerticalDatum.convert_elevation()` fails closed (`VerticalDatumError`) when datums
  differ or are unknown unless the caller supplies `datum_offset` (`to = from + offset`);
  `assume_same_datum=True` is an explicit acknowledgement for unknown datums only. The
  NGVD29/NAVD88 shift is location dependent and is not computed here.

## Validation Rules

- Use observed-vs-modeled alignment helpers before calculating metrics.
- Keep model-validation outputs reviewable: tables, plots, and explicit metric summaries.
- Prefer real historical events and actual gauges over synthetic validation examples.

## Reference Notebooks

- `examples/910_usgs_gauge_catalog.ipynb`
- `examples/911_usgs_gauge_data_integration.ipynb`
- `examples/912_usgs_real_time_monitoring.ipynb`
- `examples/913_bc_generation_from_live_gauge.ipynb`
- `examples/921_usgs_study_package_from_primitives.ipynb`
- `examples/922_model_validation_with_usgs.ipynb`
