# Terrain Modules

Classes for terrain creation, terrain modification writing, and terrain modification analysis.

!!! note "Platform Requirements"
    `RasTerrainMod` requires Windows with pythonnet and a HEC-RAS installation (uses RasMapperLib.dll via .NET interop). `RasTerrain.export_rasmapper_terrain()` runs natively on Windows and through a configured Wine runtime on Linux. Other `RasTerrain` and `RasTerrainModWriter` methods retain their documented platform requirements.

## RasTerrain

Terrain HDF creation from rasters using `RasProcess.exe CreateTerrain`.

### Terrain Creation Methods

- `create_terrain_hdf(input_rasters, output_hdf, projection_prj, units="Feet", stitch=True, hecras_version="7.0", timeout_seconds=600)` - Create HEC-RAS terrain HDF from input rasters
- `create_terrain_from_rasters(input_rasters, output_folder, terrain_name="Terrain", units="Feet", stitch=True, hecras_version="7.0", generate_prj=True)` - Convenience wrapper with automatic PRJ generation

### Native Registered-Terrain Export

- `export_rasmapper_terrain(ras_project_path, output_tif, terrain_name=None, extent=None, downsample_factor=1, rasterize_modifications=True, overwrite=False, timeout_seconds=1800, hecras_version=None, ras_object=None, receipt_path=None)` - Consolidate a registered RAS Mapper terrain to one semantically validated GeoTIFF

The native export loads the exact terrain entry from the project's `.rasmap`.
Consequently, source priority/order, stitches, masks, and terrain-modification
surfaces remain HEC-RAS behavior. The base raster always uses nearest-neighbor
and the output cell size is exactly the finest registered source cell size
times `1`, `2`, `4`, or `8`. Requested bounds snap outward to the authoritative
source grid. Registered sources may have different, non-integer-related cell
sizes: the API passes the exact selected output cell size to RAS Mapper with
**Export to Single Raster** enabled, and RAS Mapper performs the consolidation
and downsampling using the loaded source order, stitches, and masks. Preflight
rejects only missing, non-finite, or non-positive level-zero source grids.

The method writes to a unique same-directory partial, validates the GeoTIFF,
then atomically promotes it. `overwrite=False` is the default. A JSON receipt
is written beside the TIFF by default, and the returned `TerrainExportResult`
is bool-compatible. The derivative is not registered back into the project.
Windows-drive and UNC project/input paths retain their supported normalization.
Direct output to a real UNC share is not qualified: the host stages its owned
GDAL junction beside the output, and Windows junction creation generally cannot
target a remote volume. This fails before export rather than silently changing
destinations. Write to a short local path, then copy the committed TIFF and
receipt to the share. A qualification path whose fully qualified helper response
name exceeded the legacy .NET 260-character limit also failed cleanly; long-path
output staging remains unqualified.

A failed export returns `success=False` with a `failure_kind` that callers can
act on without parsing the error text:

| `failure_kind` | Condition | Next action |
|---|---|---|
| `out_of_memory` | The helper raised .NET `System.OutOfMemoryException`, including when it is wrapped in a type-initializer exception | Retry with more memory available to the helper process |
| `empty_extent` | RAS Mapper reported that its partial TIFF "does not have embedded statistics", and a full-resolution scan of every registered source that intersects the window found no valid cell | Skip the window, or pass `empty_extent="nodata"` |
| `empty_extent_unconfirmed` | RAS Mapper reported the same error, but the coverage scan could not read a source or rasterio is not installed | Check the source paths listed in `empty_extent_check` |
| `no_response`, `invalid_response` | The helper wrote no response file, or a response that failed schema validation | Inspect the exit code and stderr in `helper_invocations` |
| `native_error` | Any other exception reported by the helper | Read `error` and the helper response |
| `timeout`, `error` | The bounded runtime expired, or a host-side step such as GeoTIFF validation failed | Read `error` |

With `empty_extent="nodata"`, a confirmed empty window produces an all-nodata
Float32 GeoTIFF (nodata `-9999`) on the snapped export grid, using the
`.rasmap` projection file's CRS, and the result sets `empty_extent=True`. If
the scan finds any valid cell, the export fails as `native_error`; RAS Commander
does not replace a native failure with nodata output.

`helper_invocations` records each native helper call: the request, process
exit code, parsed response, the last 20,000 characters of stderr, and a status.
The receipt carries the same records, so the evidence remains after the
task-local stage is removed. Under Wine, stderr often holds only the
`XDG_RUNTIME_DIR is invalid or not set` warning, which also appears in
successful runs. RAS Commander keeps that line in the record but never uses it
as the failure summary. A helper that reports success and then exits non-zero,
for example after a crash during runtime shutdown, is not treated as a failure.
Its response must still validate, an export's TIFF must exist, and the output
goes through the same semantic GeoTIFF validation. The record status is
`success_nonzero_exit`, and `messages` notes the exit code.

Supported HEC-RAS versions are deliberately narrow:

| Runtime | Status | Evidence |
|---------|--------|----------|
| 6.3 / 6.3.1 | Unsupported | The installed API lacks the bounded `GenerateNewRasTerrain(..., resampleVecMods, ...)` contract; its public single-file method always uses the full terrain extent |
| 6.4.0 | Unsupported | Not locally installed or qualified; HEC's [6.4.1 resolved issues](https://www.hec.usace.army.mil/confluence/rasdocs/rasrn/6.4.1/resolved-issues) report that creating a terrain in 6.4 could add 1.0 to elevations |
| 6.4.1 | Supported | Exact private contract reflected; bounded modification-aware, mixed-source, and two-source stitched exports qualified on native Windows and Wine |
| 6.5 | Supported | Exact private contract reflected; bounded modification-aware, mixed-source, and two-source stitched exports qualified on native Windows and Wine |
| 6.6 | Supported | Native Windows and Wine qualified with bounded modification-aware and stitched exports; HEC's [6.6 terrain manual](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/6.6/terrain-layer) explicitly documents the unified export options |
| 6.7 beta releases | Unsupported prereleases | HEC's [archive](https://www.hec.usace.army.mil/software/hec-ras/download.aspx) lists Beta, Beta 2, Beta 3, Beta 4a, and Beta 5 before 7.0. The locally installed Beta 4-labeled and Beta 5 runtimes passed bounded checks, but the API accepts no beta runtime |
| 7.0.0 | Unsupported | Although the checked windows completed, HEC documents a [terrain-modification export defect](https://www.hec.usace.army.mil/confluence/rasdocs/raski/7.0) that can omit the minimum-Y portion of a modification |
| 7.0.1 | Supported | The official installer's signature was validated, then the installed runtime was reflected and qualified on native Windows and Wine after HEC reported the 7.0.0 defect fixed in [7.0.1 resolved issues](https://www.hec.usace.army.mil/confluence/rasdocs/rasrn/latest/resolved-issues). Bounded modification-aware, mixed-source, and stitched exports passed |
| 7.0.2 | Supported on Windows for bounded raster export | The helper selects the changed spatial-index overload at runtime. A bounded two-source BaldEagle export matched the 7.0.1 control byte for byte. Vector modifications and Wine remain unqualified on this release |
| 7.1 | Forward-open; not yet qualified | The API and installation discovery accept the exact 7.1 term so the official release can run when installed. The helper still verifies the exact managed method contract at runtime. The official [HEC-RAS downloads page](https://www.hec.usace.army.mil/software/hec-ras/download.aspx) currently contains no HEC-RAS Classic 7.1 release |
| Other versions | Unsupported | Their exact mapper contract and semantics have not been qualified |

When `ras_object` is supplied, it must be an initialized `RasPrj`. The API
checks `ras_object.ras_version` and, when identifiable, the release folder in
`ras_object.ras_exe_path` before creating output directories or starting native
work. It raises `ValueError` for unsupported versions and for any mismatch
between the explicit version, project version, and executable release. The
existing `6.4` convenience term resolves to the qualified 6.4.1 installation;
an actual executable in a `6.4` folder remains rejected.

The four qualified releases all passed on native Windows and under Wine. The
Wine matrix used task-local runtime/project copies and nine successful receipts:
for each of 6.4.1, 6.5, and 7.0.1 it exported a bounded two-source Muncie terrain,
the mixed-resolution `Terrain50` terrain with modifications disabled, and the
same terrain with modifications enabled. Arrays and validity masks were
pixel-identical across those three releases; the modification comparison raised
264 cells by 0.15625 to 9.625 feet while 1,769 control cells remained exactly
unchanged. HEC-RAS 6.6 additionally passed exact-input native-Windows/Wine
pixel-parity checks.

HEC-RAS 7.1 is deliberately forward-open rather than pre-qualified. Until HEC
publishes the binary, no claim is made about its export semantics. When the
release is installed, version discovery accepts `7.1`, `7.1.0`, `7.10`, or
`71`; helper reflection fails closed if HEC changes the expected native contract.

```python
from pathlib import Path
from ras_commander import RasMap, RasTerrain

project = Path(r"C:\Models\Example\Example.prj")
print(RasMap.list_terrain_layers(project)[["name", "resolved_path"]])

result = RasTerrain.export_rasmapper_terrain(
    project,
    Path(r"C:\Exports\channel_window_2x.tif"),
    terrain_name="Terrain",
    extent=(100000.0, 200000.0, 101000.0, 201000.0),
    downsample_factor=2,
    rasterize_modifications=True,
    hecras_version="6.6",
)

if not result:
    raise RuntimeError(result.error)
print(result.output_path)
print(result.receipt_path)
print(result.source_inventory)
```

On Linux, configure `RasProcess.configure_wine()` first. The host clones the
configured Wine prefix into task-local state by default. An orchestration
system that already supplies a prefix owned exclusively by the current task
may set `RAS_COMMANDER_TERRAIN_WINE_PREFIX_IS_TASK_LOCAL=1`; do not set it for
a shared prefix.

`RasTerrainMod.compute_modified_terrain_raster()` is deprecated as of 0.99.2
and is scheduled for removal in 1.1. It samples one horizontal
`TerrainProfile` per row of a caller-supplied GeoTIFF grid and interpolates the
profile onto cell centers. Existing callers may use it during the compatibility
window, but new code should call `export_rasmapper_terrain()` with
`downsample_factor=1` and `rasterize_modifications=True`. Native export failures
are reported rather than rerouted through the numerically different sampler.

### Utility Methods

- `vrt_to_tiff(vrt_path, output_path, compression="LZW", create_overviews=True, overview_levels=None, nodata_value=None, hecras_version="7.0")` - Convert VRT to single optimized TIFF using HEC-RAS bundled GDAL
- `get_available_versions()` - List installed HEC-RAS versions with terrain creation support

### Bank Line Generation

- `compute_bank_lines(geom_path, crs=None, ras_object=None)` - Generate bank-line geometry from cross-section bank stations

### Usage

```python
from ras_commander import RasTerrain

# Create terrain from rasters
terrain_hdf = RasTerrain.create_terrain_from_rasters(
    input_rasters=["dem_north.tif", "dem_south.tif"],
    output_folder="terrain/",
    terrain_name="Project_Terrain",
    units="Feet",
    hecras_version="7.0",
)
```

## RasTerrainModWriter

Line and polygon terrain modification HDF/`.rasmap` writing. Also available as the alias `RasTerrainModification`.

### Line Modification Methods

- `add_high_ground_modification(terrain_hdf_path, rasmap_path, name, polyline_points, top_width=20.0, side_slope=2.0, ...)` - Add levee/road terrain modification with trapezoidal profile along polyline (TakeHigher mode)
- `add_fill_surface_modification(terrain_hdf_path, rasmap_path, name, polyline_points, top_width=20.0, side_slope=2.0, ...)` - Add fill-surface (SetValue) modification along polyline
- `add_channel_modification(terrain_hdf_path, rasmap_path, name, polyline_points, width=50.0, depth=None, ..., *, elevation=None, profile_points=None, ...)` - Add trapezoidal channel modification (TakeLower mode). The invert is an absolute elevation profile (`profile_points`, `elevation` or polyline Z); `depth` instead sets it below the terrain source sampled at each vertex.

Ground lines are written as RAS Mapper saves them: `Type=Levee`, an empty `System Name` (a non-empty one sends even a lone line through RAS Mapper's system path and changes its footprint at bends; pass `system_name` only for an intended join), NaN `Transition Percent`, and an absolute profile in `Profile Info`/`Profile Values`. A new layer goes on top of the list (`Priority` 0, which wins), as in the RAS Mapper GUI; pass `priority` to place it elsewhere. HEC-RAS 6.6 and 7.0.1 exports of writer layers equal those of the same features authored in RAS Mapper.

### Polygon and Ellipse Modification Methods

- `add_modification_polygon(terrain_hdf_path, name, polygon_coords, elevation_method="boundary_from_terrain", control_points=None, ..., elevation=None, priority=None, perimeter_control_points=None)` - Add polygon modification: constant (`elevation`), vertex-Z (`shape_z`/`provided`, portable across 6.6 and 7.x), terrain-sampled boundary, or a boundary from `perimeter_control_points` (outside the ring, within `elev_pt_tolerance`; rendered identically by HEC-RAS 6.6, 6.7 Beta 4/5, 7.0, 7.0.1 and 7.0.2). `control_points` are interior mass points
- `add_ellipse_modification(terrain_hdf_path, rasmap_path, name, ellipses, mode="set_value")` - Add ellipse/circle modifications (rotation in degrees)
- `add_modification_layer(terrain_hdf_path, rasmap_path, layer)` - Write one layer in the `read_layers` form (ground line, constant polygon, ellipse) back to a terrain

The RAS Mapper export (HEC-RAS 6.6 and 7.0.1) applies a terrain's HDF modifications only when its `.rasmap` terrain layer has an `ElevationModificationGroup` named exactly `Modifications`. Without that group, or with the group under any other name, the export applies none of them and reports nothing: a terrain written into a `Hydroconnectors` group exported unchanged, and renaming the group to `Modifications` applied it. The writers always register layers in `Modifications`. `group_name` accepts only `"Modifications"` (the default) and raises `ValueError` for any other name, before anything is written; an existing group under another name is renamed to `Modifications`, with a warning, because the terrain's other HDF layers then also apply. `RasFim.top_priority_terrain_source(terrain_hdf, rasmap_path=...)` flags an existing misnamed group in `rasmap_warnings` (code `modification_group_misnamed`) without changing either file.

### Group Management

- `add_modification_group(terrain_hdf_path, rasmap_path, group_name="Modifications")` - Add the empty `Modifications` group to terrain HDF and `.rasmap` (no other group name is accepted)

### Query Methods

- `list_modifications(terrain_hdf_path)` - List all terrain modifications stored in HDF sidecar group
- `get_modification_profile(terrain_hdf_path, name)` - Read modification station/elevation profile

To read the modification layers in the form the native effective-terrain
engine (`rasmapper-effective-terrain/2`) needs, with the reason for any form it
refuses, use
[`RasFim.read_terrain_modifications()`](../native-mapping-engine.md#read-the-modification-layers).

### Analysis Methods

- `sample_modification_surface(terrain_hdf_path, name, points, existing_elevations=None, ...)` - Evaluate line modification surface at XY points
- `apply_modification_to_profile(terrain_hdf_path, name, profile, ...)` - Apply line modification to existing terrain profile
- `compare_before_after_profiles(rasmap_existing, rasmap_modified, geom_hdf_path, x_coords, y_coords, ...)` - Compare terrain profiles before/after modification

### Usage

```python
from ras_commander import RasTerrainModWriter

# Add a levee (high ground)
RasTerrainModWriter.add_high_ground_modification(
    terrain_hdf_path="Terrain/Terrain.hdf",
    rasmap_path="Project.rasmap",
    name="Proposed Levee",
    polyline_points=[(x1, y1), (x2, y2), (x3, y3)],
    top_width=20.0,
    side_slope=3.0,
    elevation=25.0,
)

# Add a detention pond (polygon)
RasTerrainModWriter.add_modification_polygon(
    terrain_hdf_path="Terrain/Terrain.hdf",
    name="Detention Pond",
    polygon_coords=[(x1, y1), (x2, y2), (x3, y3), (x4, y4)],
    control_points=[(cx, cy, target_elev)],
    mode="set_value",
    rasmap_path="Project.rasmap",
)
```

## RasTerrainMod

Terrain profile and volume comparison with modifications applied. Uses RasMapperLib.dll via pythonnet to sample the actual modified terrain surface.

!!! warning "Windows Only"
    Requires Windows, pythonnet, and an installed HEC-RAS version. Call `setup_gdal_bridge()` once before other methods.

### Setup

- `setup_gdal_bridge(hecras_version="7.0", python_dir=None, create_junction=True)` - Configure HEC-RAS GDAL runtime for pythonnet before loading

### Terrain Sampling

- `get_terrain_extent(rasmap_path, geom_hdf_path, ras_object=None)` - Get terrain bounding box with modifications applied
- `get_terrain_profile(rasmap_path, geom_hdf_path, x_coords, y_coords, filter_tolerance=0.01, ras_object=None)` - Sample terrain elevation along polyline
- `iter_terrain_point_elevations(rasmap_path, terrain_name, point_batches, cell_size, use_obstructions=True, nodata_values=(-9999.0,))` - Read bounded original-coordinate Float64 batches as native Float32 elevations; isolated HEC-RAS 6.6, serial native calls of at most 65536 points with caller batch shape/order preserved, no interpolation/fallback.
- `get_terrain_volume_elevation(rasmap_path, geom_hdf_path, x_coords, y_coords, ...)` - Compute elevation-volume curve for polygon

### Comparison Methods

- `compare_terrain_profiles(rasmap_existing, rasmap_proposed, geom_hdf_path, x_coords, y_coords, ...)` - Compare terrain profiles between existing and proposed (cut/fill analysis)
- `compare_terrain_volumes(rasmap_existing, rasmap_proposed, geom_hdf_path, x_coords, y_coords, ...)` - Compare elevation-volume curves for no-net-fill analysis

### Raster Export

- `compute_modified_terrain_raster(rasmap_path, geom_hdf_path, terrain_tif_path, output_tif_path=None, ...)` - **Deprecated:** row-sampled compatibility raster; use `RasTerrain.export_rasmapper_terrain()`

### Usage

```python
from ras_commander.terrain import RasTerrainMod

# One-time setup
RasTerrainMod.setup_gdal_bridge("7.0")

# Compare existing vs proposed terrain along a profile
comparison = RasTerrainMod.compare_terrain_profiles(
    rasmap_existing="Existing.rasmap",
    rasmap_proposed="Proposed.rasmap",
    geom_hdf_path="Model.g01.hdf",
    x_coords=[x1, x2, x3],
    y_coords=[y1, y2, y3],
)
print(comparison[['station', 'existing_elevation', 'proposed_elevation', 'difference']])
```

## Usgs3depAws

USGS 3DEP elevation acquisition from the public AWS S3 bucket, plus VRT
mosaicking with HEC-RAS bundled GDAL. Direct download currently covers the 1m
project-based products; 10m and 30m are discovery only.

### Discovery Methods

- `download_tile_index(resolution, cache_folder=None)` - Download and cache the spatial metadata GeoPackage
- `query_tiles_api(bbox, resolution, buffer_distance=0.0)` - Query the National Map tile index REST API
- `find_tiles_for_bbox(bbox, resolution, cache_folder=None, buffer_distance=0.0)` - Projects intersecting a WGS84 extent
- `list_projects_for_bbox(bbox, resolution, cache_folder=None, buffer_distance=0.0)` - Same, with `_year` parsed from project names
- `select_projects_for_coverage(projects, bbox, min_coverage_fraction=0.999, min_project_area_fraction=0.0)` - Newest project per sub-area, plus a coverage report

### Download Methods

- `download_tiles(bbox, resolution, output_folder, cache_folder=None, overwrite_dest=False, max_workers=3, project_name=None, min_year=None, buffer_distance=0.0, *, project_selection="newest", min_coverage_fraction=0.999, min_project_area_fraction=0.0, return_provenance=False, exclude_tile_ids=None)` - Download the intersecting 1m tiles

`project_selection` controls what happens when several projects intersect the
extent:

| Mode | Behavior |
|------|----------|
| `"newest"` (default) | Keeps only the single most recent project. Any sub-area that project does not cover is silently absent from the mosaic. |
| `"coverage"` | Greedily covers the extent with the newest project available per sub-area, falls back to older projects only for the residual geometry, logs each project's contributed area, and warns when the extent cannot be fully covered. Tiles are returned oldest project first so the newest data wins on overlap in a `gdalbuildvrt` mosaic. |

With `return_provenance=True` the call returns `(tile_paths, provenance)`, where
each provenance record carries `tile_id`, `file_name`, `file_path`,
`source_url`, `project_name`, `project_year`, `etag`, `last_modified`,
`content_length`, and `local_size_bytes`. That is enough to record exactly which
tiles a terrain was built from without re-hashing the rasters.

### HEC-RAS Terrain Raster

- `build_terrain_raster(output_raster, project_crs, geom_path=None, aoi_geometry=None, *, buffer_distance=100.0, buffer_units="US survey foot", vertical_unit=None, minimum_cell_size=5.0, target_resolution=None, backfill_resolutions=(10, 30), exclude_tile_ids=None, download_folder=None, cache_folder=None, resampling_method="bilinear", nodata=-9999.0, src_nodata=None, max_workers=3, hecras_version=None, hec_terrain_hdf=None, receipt_path=None, overwrite=False, timeout_seconds=7200, tile_plan=None, require_cached_tiles=False)` - Build one gap-free GeoTIFF terrain in the project CRS

RASMapper creates result rasters that mirror the terrain VRT structure: when a
terrain references several rasters, every result output mirrors that
multi-raster structure. `build_terrain_raster()` therefore delivers exactly one
raster, already in the project CRS so HEC-RAS never reprojects, and can prove
the HEC-RAS terrain built from it has a single source member.

| Step | Behavior |
|------|----------|
| AOI | Buffered model extent in the project CRS. From `geom_path` it is the model footprint (`HdfProject.get_project_extent(..., geometry_type="footprint")`, text-only 1D supported) unioned with the full cross-section cut lines, which can protrude past the edge-line footprint. The buffer is an absolute distance (default 100 US survey feet), not a percentage. A caller geometry (`aoi_geometry`, project CRS) is buffered the same way. The project CRS is always caller-supplied. |
| Priority | 3DEP 1m project-based DEMs via `download_tiles(project_selection="coverage")` (newest project per sub-area), then seamless 1/3 arc-second (~10m), then 1 arc-second (~30m). A lower tier is downloaded only where higher tiers leave AOI pixels uncovered. |
| Cell size | The dominant resolution is the native resolution of the tier contributing the most AOI area, converted to project units with exact fractions (1m is 3937/1200 = 3.2808333333333333 US survey feet). The cell size is `k * dominant_resolution` for the smallest integer `k >= 1` reaching `minimum_cell_size` (default 5 project units): 1m in EPSG:2277 gives k=2 and 6.5616666666666667 ftUS; a 10m source (32.8 ft) already meets the minimum, so k=1. `target_resolution` overrides the rule; a value that is not an integer multiple of the dominant resolution is snapped to the nearest multiple (at least 1x) with a logged warning. The receipt records `multiple`, `dominant_resolution`, `minimum_cell_size`, `requested_resolution`, `snapped`, `chosen_by`, and the resulting `value`. |
| Composite | One HEC-RAS bundled `gdalwarp.exe` call, sources lowest priority first and highest last, bilinear resampling for every tier (`resampling_method`, default `"bilinear"`), `-t_srs`, `-tr`, `-tap`, `-te` snapped outward, tiled/compressed GeoTIFF with `BIGTIFF=IF_SAFER`. |
| Vertical units | 3DEP heights are NAVD88 metres. Reprojection changes horizontal units only, and the bundled GDAL 3.0.2 `gdalwarp` does not rescale Z even with compound CRSs, so valid pixels are explicitly scaled (x 3.2808333333333333 for US survey feet). |
| Gate | Nodata pixels inside the buffered AOI polygon (not its bounding rectangle; any touching pixel counts) must be zero. Otherwise `TerrainBuildError` is raised with `reason_code="terrain_aoi_nodata_after_backfill"`, the count, bounds, and sample locations. Terrain is never fabricated. |
| Receipt | `<output stem>.terrain_receipt.json`: per-tier projects, tiles (URL, ETag, Last-Modified, size), contributed AOI pixels and area; the cell-size rule inputs and result; vertical datum, units, and factor; target CRS; grid origin and shape; nodata-inside-AOI count. |
| HEC-RAS handoff | With `hec_terrain_hdf`, `RasTerrain.create_terrain_hdf` builds the terrain from the single raster with stitching disabled, and the resulting `Terrain.vrt` must have exactly one source member (`reason_code="hec_terrain_vrt_not_single_source"` otherwise). |

```python
from ras_commander.terrain import TerrainBuildError, Usgs3depAws

try:
    receipt = Usgs3depAws.build_terrain_raster(
        "Terrain/maha_creek_navd88_ftus_epsg2277.tif",
        project_crs="EPSG:2277",          # caller-asserted for text-only models
        geom_path="MAHA CREEK.g01",
        hecras_version="6.6",
        hec_terrain_hdf="Terrain/hec-terrain-6.6/Terrain.hdf",
    )
except TerrainBuildError as error:
    print(error.reason_code, error.details)
else:
    print(receipt["resolution"]["value"], receipt["hec_terrain"]["source_member_count"])
```

### Catalog Builds: Plan, Prefetch, Build Offline

For many models that share one tile store (for example a catalog built in
parallel in containers or on HPC nodes with no internet and a read-only store),
split acquisition from building:

- `plan_terrain_tiles(project_crs, geom_path=None, aoi_geometry=None, *, buffer_distance=100.0, buffer_units="US survey foot", backfill_resolutions=(10, 30), min_coverage_fraction=0.999, min_project_area_fraction=0.0, cache_folder=None, exclude_tile_ids=None)` - Network. Computes the same buffered AOI `build_terrain_raster()` uses (one shared routine) and every tile each tier needs, and returns a JSON-serializable plan.
- `prefetch_terrain_tiles(plans, download_folder, *, max_workers=4, overwrite=False)` - Network, single writer. Deduplicates tiles by URL across any number of plans, downloads each once into `download_folder/<product>/<filename>`, keeps size-matched existing files, and returns a manifest.
- `build_terrain_raster(..., tile_plan=plan, require_cached_tiles=True)` - No network. Uses the plan's AOI and tile lists and reads the store without writing to it.

| Plan field | Content |
|------------|---------|
| `schema`, `version`, `created_at`, `project_crs` | Identity (`ras-commander/usgs-3dep-terrain-tile-plan`, `1.0.0`) |
| `buffer` | Distance, units, and distance in project units |
| `aoi` | `wkt` (full precision, project CRS), `wkt_sha256`, `bounds`, `bounds_wgs84`, and the AOI report (cross-section counts) |
| `selection` | Coverage fractions, backfill resolutions, excluded tile ids |
| `tiers` | Highest priority first. Each tier has `tier`, `product`, `resolution`, and `tiles`; each tile has `tile_id`, `url`, `filename`, `relative_path`, `product`, `tier_resolution`, `project`, `project_folder`, `year`, `etag`, `last_modified`, and `content_length` (from a HEAD request). Tier 1 lists coverage-selected 1m tiles in composite order and adds `coverage` (covered and uncovered fraction, uncovered area, and uncovered geometry WKT). Backfill tiers list EVERY seamless 1-degree tile intersecting the AOI, unconditionally, because interior 1m voids cannot be predicted from the index; tiles missing on S3 are listed under `unavailable_tiles`. |

The prefetch manifest lists one entry per unique URL with `filename`,
`relative_path`, `local_path`, `url`, `tier_resolutions`, `products`,
`project`, `project_folder`, `year`, `etag`, `last_modified`,
`content_length`, `local_size_bytes`, `status` (`downloaded`, `cached`, or
`failed`), `error`, and `referenced_by_plans` (plan SHA-256 digests), plus
`counts`. Failures are reported per tile rather than raised; a partial or
size-mismatched download is removed so it can never pass as cached.

With `tile_plan`, `build_terrain_raster()` does not recompute the AOI and does
not query the tile index or S3 listings. `geom_path` and `aoi_geometry` must be
omitted, `project_crs` must match the plan, and `backfill_resolutions` must be
a subset of the planned tiers. With `require_cached_tiles=True` it never
downloads, never writes into `download_folder`, and makes no HEAD or other
network request. Every tile of every planned tier must already be in the
store, otherwise `TerrainBuildError` is raised with
`reason_code="terrain_tile_not_cached"` and the missing relative paths.
`require_cached_tiles=True` without `tile_plan` is rejected. The receipt
`build_mode` block records `offline`, `network_access`, the store folder, and
the plan's SHA-256. Per-tile provenance comes from the plan, plus the local
size and a `size_matches_plan` flag computed without network access. The
cell-size rule, bilinear composite, single raster, zero-nodata gate, and
single-member `Terrain.vrt` check are unchanged.

```python
import json
from concurrent.futures import ProcessPoolExecutor
from ras_commander.terrain import Usgs3depAws

# 1. Plan (network), one plan per model
plans = {name: Usgs3depAws.plan_terrain_tiles("EPSG:2277", geom_path=geom) for name, geom in models.items()}

# 2. Prefetch once, single writer
manifest = Usgs3depAws.prefetch_terrain_tiles(plans.values(), "tile-store", max_workers=8)
assert manifest["counts"]["failed"] == 0

# 3. Build offline in parallel against the read-only store
def build(name):
    return Usgs3depAws.build_terrain_raster(
        f"terrain/{name}.tif", "EPSG:2277",
        download_folder="tile-store", tile_plan=plans[name], require_cached_tiles=True,
        hec_terrain_hdf=f"terrain/{name}/Terrain.hdf", hecras_version="6.6",
    )

with ProcessPoolExecutor() as pool:
    receipts = list(pool.map(build, plans))
```

### Mosaic Methods

- `create_vrt(tile_files, output_vrt, hecras_version=None)` - Build a VRT mosaic of downloaded tiles with HEC-RAS bundled `gdalbuildvrt.exe`

`create_vrt()` inherits the source SRS and native cell size. Do not use a
multi-raster VRT as a HEC-RAS terrain source; use `build_terrain_raster()`.

## RasTauDem

D8 stream links and catchments from a DEM, using the TauDEM D8 tools
(PitRemove, D8FlowDir, AreaD8, Threshold, StreamNet). Two engines run them as
separate processes:

- **taudem-fast** ([gpt-cmdr/TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast)),
  a Rust port of these tools and the default when it is installed. It runs each
  tool in one multithreaded process and needs no MPI. Its rasters match C++
  TauDEM, and StreamNet's `--emulate-ranks` reproduces the C++ link numbering
  for a given MPI rank count.
- **C++ TauDEM 5** ([hydrology.usu.edu/taudem](https://hydrology.usu.edu/taudem/)).
  MPI (MS-MPI on Windows, MPICH or Open MPI on Linux) is optional: without
  `mpiexec` each tool runs as one process.

Both are GPL-3 software that RAS Commander runs only as separate processes.
`pip install ras-commander` installs taudem-fast on Windows x64 and Linux x86_64
(see below); RAS Commander never installs C++ TauDEM.

taudem-fast is listed with the other native engines, and its benchmark terrains
next to theirs, in [Native engine compatibility](../engine-compatibility.md).

`engine="auto"` (the default) uses taudem-fast when it is found and C++ TauDEM
otherwise. `engine="taudem-fast"` requires taudem-fast, and `engine="taudem"`
uses C++ TauDEM only. The `TAUDEM_ENGINE` environment variable sets the default.
The result's `engine` and `tool_engines`, `taudem.log` and the INFO log record
the engine that ran.

On the Logan DEM from TauDEM's test data (985 x 1,660 cells),
`RasTauDem.delineate` with taudem-fast 0.1.0 and with C++ TauDEM wrote
identical fel, p, sd8, ad8, src and watershed rasters. The two runs gave the
same link IDs, topology, stream geometries and catchments with 1 and 4 MPI
ranks (`tests/test_ras_taudem_parity.py`, opt-in through `TAUDEM_PARITY_DEM`).
In a direct StreamNet comparison at a 100-cell threshold, 3 of 7,287 DBF
`Slope` values differed, by at most 1e-12, from rounding in the text format.

### Speed, and how it compares with WhiteboxTools

Fill, flow direction and flow accumulation (PitRemove → D8FlowDir → AreaD8) on
real LiDAR terrains, outputs written:

| Terrain | Cells | C++ TauDEM | WhiteboxTools 2.4 | taudem-fast | TauDEM stream cells within 3 cells of a WhiteboxTools stream |
|---|---:|---:|---:|---:|---:|
| Spring Creek, IL | 56 M | 280 s | 7.5 s | 2.1 s | 90% |
| HEC-RAS 7.0 template mosaic | 83 M | 1,036 s | 18.3 s | 3.9 s | 87% |
| Muncie (HEC-RAS example), 73% flat | 36 M | 1,951 s | 17.5 s | 1.8 s | 36% |
| Lake Maurepas (FEMA eBFE) | 608 M | not finished in 3 h | 370 s | 35 s | 58% |

C++ TauDEM ran on a 6-core Linux server at its fastest MPI rank count. There
taudem-fast took 2.5, 4.6, 1.9 and 31 s. WhiteboxTools and the taudem-fast
column ran on an 8-core Windows workstation.

**The output does not change.** taudem-fast's rasters match C++ TauDEM's on
every cell of these terrains. The speed comes from doing TauDEM's own steps in a
cheaper order, not from approximating them. Almost all of the C++ time is flat
routing (Garbrecht and Martz): the C++ code rescans every flat cell once per
step of the longest drainage path across a flat, about 68 billion cell visits on
Muncie. The values it builds are distances from where each flat drains, so
taudem-fast computes the same values in one breadth-first pass that visits each
cell once. On Muncie that step takes 0.7 s instead of 32 minutes. Filling has a
single correct answer, so taudem-fast's parallel Priority-Flood gives the same
elevations, and accumulation adds each cell's upstream areas in TauDEM's order,
so the float32 values match. See
[Where the speed comes from](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/docs/why-its-fast.md).

**WhiteboxTools is fast but gives different answers.** WhiteboxTools, also written
in Rust, was 3.6 to 10.5 times slower than taudem-fast and differs from TauDEM:

- **Edges:** its `FillDepressions` raises flats and depressions that touch the
  raster edge or nodata, which TauDEM drains. On Muncie it raised 13% of cells,
  by up to 35 ft.
- **Flats:** its `--fix_flats` slope builds up across wide flats. It raised
  parts of Lake Maurepas by up to 9.6 ft.
- **Ties:** it breaks ties between equally steep neighbours differently.

On steep terrain the stream networks are close. On flat floodplain and coastal
terrain, where most HEC-RAS and HEC-HMS models are built, they are not. See the
[WhiteboxTools comparison](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/bench/results/whitebox-2026-12.md).

#### Thread scaling and peak memory

Measured in a single quiet-host session on an 8-core Windows 11 workstation
(Intel Xeon W-1370P, 8C/8T @ 3.60 GHz, 24 GiB RAM) comparing published
`taudem-fast 0.1.1` across `RAYON_NUM_THREADS` = `1, 2, 4, 6, 8` against
C++ TauDEM 5.3.7 + MS-MPI on five public DEMs (`1.64 M–608.1 M` cells). All
`taudem-fast` values are medians of `n = 5` interleaved rounds after one
discarded warm-up round (`pipeline --mode in-memory`, writing `fel`, `p`,
`sd8`, and `ad8`); all 25 `(dataset, thread)` pairs verified **100% cross-thread
exact** (`0` differing cells, `0` nodata-mask mismatches, byte-identical output
files across `1–8` threads). Against C++ TauDEM 5.3.7 on the four completed
terrains, all raster and network outputs matched exactly except for two
documented items in the full report: `3` of `3,592` Logan `net.dbf` `Slope`
values `1e-12` apart in published `0.1.1` (fixed on `main` in PR #7), and a
single-row `5,908`-cell `NaN` artifact in the single CLB-04 C++ `5.3.7` Muncie
`sd8.tif` run from uninitialized `fact[m][0]` heap memory in upstream C++
`src/d8.cpp` (5/5 fresh C++ `5.3.7` control runs matched `taudem-fast` with
`0` differing cells).

![TauDEM-fast 0.1.1 thread scaling, speedup vs C++ TauDEM 5.3.7, parallel efficiency, and peak memory on public DEMs](../assets/taudem-fast/taudem-fast-thread-scaling.png)

*Figure 1: Wall-clock time (log scale), speedup vs 4-rank C++ TauDEM 5.3.7 (log scale), parallel efficiency `T₁ / (p · Tₚ)`, and peak working set (GiB, `1 GiB = 1,024 MiB`, log scale) across `1–8` threads on five public DEMs (`1.64 M–608.1 M` cells). Lake Maurepas C++ 4r `PitRemove` finished in `430.1 s` (`19.61 GiB` observed peak) and `D8FlowDir` hit the `1,200 s` timeout cap (`AreaD8` unrun; `>1,630 s` lower bound; `>10,800 s` in the prior 3 h Linux run).*

| Dataset (public) | Cells | Flat % | C++ 5.3.7 (4r) | C++ Peak RAM | `taudem-fast` 1T | 2T | 4T | 6T | 8T | Speedup vs C++ (1T → 8T) | Efficiency (4T / 6T / 8T) | `taudem-fast` Peak RAM (1T → 8T) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Logan, UT (`logan.tif`) | 1.64 M | 1.3% | 1.04 s | 0.13 GiB | 0.397 s | 0.286 s | 0.243 s | 0.241 s | 0.248 s | 2.6× → 4.2× | 41% / 28% / 20% | 0.030 → 0.033 GiB |
| Muncie, IN (HEC-RAS ex.) | 35.8 M | 73.0% | 1,781.9 s | 1.51 GiB | 8.504 s | 4.699 s | 2.761 s | 2.187 s | 1.973 s | 210× → 903× | 77% / 65% / 54% | 0.361 → 0.369 GiB |
| Spring Creek, IL (3DEP) | 55.5 M | 12.7% | 248.7 s | 1.76 GiB | 10.063 s | 5.417 s | 3.125 s | 2.423 s | 2.213 s | 25× → 112× | 81% / 69% / 57% | 0.484 → 0.490 GiB |
| HEC-RAS 7.0 mosaic | 83.2 M | 16.8% | 908.3 s | 3.32 GiB | 20.711 s | 9.682 s | 5.432 s | 4.183 s | 3.694 s | 44× → 246× | 95% / 83% / 70% | 0.742 → 0.753 GiB |
| Lake Maurepas, LA (eBFE)* | 608.1 M | 48.4% | >1,630 s* | 19.61 GiB (partial)* | 129.76 s | 65.11 s | 37.25 s | 28.09 s | 24.94 s | >65×* (>433× vs 3h) | 87% / 77% / 65% | 5.167 → 5.180 GiB |

![Per-step stage time share and 7-tool thread scaling on HEC-RAS 7.0 mosaic](../assets/taudem-fast/taudem-fast-per-step-scaling.png)

*Figure 2: Left — On the three completed C++ LiDAR chains (`Muncie`, `Spring Creek`, `HEC-RAS 7.0 mosaic`), C++ TauDEM 5.3.7 spends `90%–99.6%` of wall time in `D8FlowDir` flat resolution, whereas `taudem-fast` balances all three raster stages; Lake Maurepas C++ stopped at the `1,200 s` `D8FlowDir` timeout cap (`PitRemove` `430 s`, `AreaD8` unrun) and is shown as a hatched stopped bar rather than completed-chain stage percentages. Right — thread scaling across all seven ported standalone tools on the `83.2 M`-cell HEC-RAS 7.0 mosaic (`pitremove` exceeds linear scaling at `2T–6T` because `T >= 2` activates tile-parallel `512×512` Priority-Flood with L2/L3 cache locality).*

- **Typical thread setting (`RAYON_NUM_THREADS`):** On 8+ core workstations,
  **`RAYON_NUM_THREADS=6`** is typically the best single-job balance of speed
  and parallel efficiency — capturing **`88%–91%`** of 8-thread fused-pipeline
  speed (`86%–99%` across all seven standalone tools on `36 M–608 M` terrains,
  and `87.5%–98.5%` on the `83.2 M` HEC-RAS 7.0 mosaic) at **`65%–83%`**
  parallel efficiency on `36 M–608 M` LiDAR terrains while leaving cores free
  for the OS and I/O. As **practical guidance** rather than a directly measured
  optimum (concurrent multi-terrain batches were not directly benchmarked, and
  only one benchmarked DEM was under `5 M` cells), **`RAYON_NUM_THREADS=4`** is
  typically preferred for concurrent batches on shared hosts — where
  `36 M–608 M` LiDAR terrains retain **`77%–95%`** fused-pipeline efficiency —
  as well as for smaller `< 5 M`-cell DEMs (where parallel efficiency drops
  quickly, e.g., `41%` at `4T` on `1.64 M` Logan) and
  `streamnet`/`areadinf`-dominated runs. Treat these recommendations as
  **typical, not universal**; optimal thread count depends on DEM size, flat
  fraction, core count, memory bandwidth, and concurrency.
- **Peak memory (fused D8 pipeline):** `taudem-fast` fused `pipeline` uses
  **`72%–77%` less peak working set** than 4-rank C++ TauDEM 5.3.7 on the four
  completed datasets (`0.75 GiB` vs `3.32 GiB` on 83.2 M RAS 7.0 mosaic) and
  `−74%` against the `19.61 GiB` highest observed peak before timeout on the
  partial C++ run for 608 M Lake Maurepas (`5.18 GiB`), and remains flat across
  `1–8` threads, whereas C++ memory grows with every added MPI rank (`+35%`
  from 1r to 8r on Spring Creek). (Standalone `pitremove` steps up once from
  `1T` to `2T` when tile-parallel Priority-Flood activates — e.g.,
  `0.161 → 0.240 GiB` on Muncie — and C++ D-infinity memory was not measured.)
- **Full report, figures, & benchmark harness:**
  [2026-12-04-thread-scaling.md](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/bench/results/2026-12-04-thread-scaling.md).
  Figures in this page can be regenerated from the recorded measurements (or a
  raw `summary.json` via `--summary-json`) with
  `scripts/generate_taudem_scaling_figure.py`; to rerun the underlying
  benchmark suite itself, use the harness in
  [`gpt-cmdr/TauDEM-fast/bench/`](https://github.com/gpt-cmdr/TauDEM-fast/tree/main/bench).

**taudem-fast installs with ras-commander.** On Windows x64 and Linux x86_64,
`pip install ras-commander` also installs the
[`taudem-fast`](https://pypi.org/project/taudem-fast/) package, which carries the
release executable, and `RasTauDem` finds it without any `PATH` setup. On other
platforms, build it from [TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast)
and put it on `PATH` or set `TAUDEM_FAST_EXE`; otherwise `engine="auto"` uses
C++ TauDEM. `RasTauDem.get_taudem_info()["taudem_fast_source"]` says where it
was found.

- `get_taudem_info(taudem_dir=None, mpiexec_path=None, *, engine=None, taudem_fast_path=None)` - Select the engine and locate it. taudem-fast: argument, then `TAUDEM_FAST_EXE`, then the installed `taudem-fast` package, then `PATH`; a named location without it raises. C++ tools: argument, then `RAS_COMMANDER_TAUDEM_DIR`, then `PATH`, then the default Windows folder. The launcher: argument, then `RAS_COMMANDER_MPIEXEC`, then `PATH`, then the default MS-MPI folder. Returns `engine`, `tool_engines`, `executables` (the executable that runs each tool), `cpp_executables`, `taudem_fast_version` and the launcher. Raises `TauDemNotFoundError` when the selected engine is missing
- `delineate(dem_path, dest_folder, *, stream_area_sqmi=0.1, cell_size=None, num_processes=4, edge_contamination_check=False, taudem_dir=None, mpiexec_path=None, overwrite=False, timeout=None, engine=None, taudem_fast_path=None)` - Returns `TauDemDelineation`. On C++ TauDEM, `num_processes` is the MPI rank count. On taudem-fast, StreamNet emulates `num_processes` ranks, so link numbers match a C++ run under `mpiexec -n num_processes`

`TauDemDelineation.streams` holds one row per link (schema `taudem_streams`):
`LINKNO`, `DSLINKNO` (-1 at an outlet), `USLINKNO1`, `USLINKNO2`, `strmOrder`,
`Length`, `Slope`, `DSContArea` (DEM units squared) and `contributing_area_sqmi`.
Each LineString starts at the link outlet. `catchments` (schema
`taudem_catchments`) is the polygonized StreamNet watershed grid. The DEM must
be in a projected CRS with square, north-up cells; geographic DEMs are refused,
and so are DEMs in a CRS that distorts area where they lie, such as Web Mercator
away from the equator (see
[Areas and volumes](../user-guide/spatial-data.md#areas-and-volumes)). That
check samples nine points of the DEM and accepts up to 2% difference from ground
area, so accepted drainage areas can still be off by about that much, and places
between the points are not checked.
`cell_size` resamples the DEM (average) before delineation, which keeps
HUC-scale runs tractable: the Salt Draw (HUC-8 13070004) 10 ft terrain at
`cell_size=100` delineated 3,204 links in 18 s on a workstation.

The AreaD8 edge-contamination check is off by default (TauDEM `-nc`). A terrain
clipped at its drainage divide touches the DEM edge everywhere, and the check
would remove every stream. Turn it on only for a DEM buffered well past the
divide.

```python
from ras_commander.terrain import RasTauDem

result = RasTauDem.delineate("Terrain/dem.tif", "work/taudem",
                             stream_area_sqmi=0.5, cell_size=100.0)
outlets = result.streams[result.streams["DSLINKNO"] < 0]
```

## Related Examples

| Notebook | Description |
|----------|-------------|
| `316_terrain_modifications.ipynb` | Terrain modification writer: high ground, channel, polygon |
| `321_terrain_modification_layer_writers.ipynb` | Every writer layer kind, `read_layers` / `add_modification_layer` round trip, pixel checks against RAS Mapper exports (6.6, 7.0.1) |
| `920_terrain_creation.ipynb` | Terrain HDF creation from rasters |
| `930_terrain_modification_analysis.ipynb` | Cut/fill analysis with RasTerrainMod |
| `931_native_rasmapper_terrain_export.ipynb` | Bounded native export, typed result, receipt, and visual grid evidence |

Notebooks 316, 920, 930, and 931 include freshly executed review outputs and
figures for their bounded terrain workflows. Notebook 612 retains its coherent
previously computed hydraulic outputs and four final maps; its four hydraulic
simulations were deliberately not rerun for this terrain-export change.

## Complete source reference

The sections above explain common operations. The source-derived reference below
includes the remaining public methods and their full signatures. Method-specific
prerequisites and return contracts take precedence over abbreviated summaries.

### RasTerrain source reference

::: ras_commander.terrain.RasTerrain.RasTerrain
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - compute_bank_lines
        - compute_xs_interpolation_surface
        - create_terrain_from_rasters
        - create_terrain_hdf
        - export_rasmapper_terrain
        - get_available_versions
        - profile_vrt_to_tiff
        - vrt_to_tiff

### Usgs3depAws source reference

::: ras_commander.terrain.Usgs3depAws.Usgs3depAws
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - build_terrain_raster
        - create_vrt
        - download_tile_index
        - download_tiles
        - find_tiles_for_bbox
        - list_projects_for_bbox
        - plan_terrain_tiles
        - prefetch_terrain_tiles
        - query_tiles_api
        - select_projects_for_coverage

### TauDEM source reference

::: ras_commander.terrain.RasTauDem
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - RasTauDem
        - TauDemDelineation
        - TauDemNotFoundError
        - TauDemError

### TerrainBuildError source reference

::: ras_commander.terrain.Usgs3depAws.TerrainBuildError
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### RasTerrainMod source reference

::: ras_commander.terrain.RasTerrainMod.RasTerrainMod
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - compare_terrain_profiles
        - compare_terrain_volumes
        - compute_modified_terrain_raster
        - get_terrain_extent
        - get_terrain_profile
        - iter_terrain_point_elevations
        - get_terrain_volume_elevation
        - setup_gdal_bridge

### RasTerrainModification source reference

::: ras_commander.terrain.RasTerrainModWriter.RasTerrainModification
    options:
      inherited_members: true
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - add_channel_modification
        - add_fill_surface_modification
        - add_high_ground_modification
        - add_modification_group
        - add_modification_polygon
        - apply_modification_to_profile
        - compare_before_after_profiles
        - get_modification_profile
        - list_modifications
        - sample_modification_surface

### RasTerrainModWriter source reference

::: ras_commander.terrain.RasTerrainModWriter.RasTerrainModWriter
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - add_channel_modification
        - add_fill_surface_modification
        - add_high_ground_modification
        - add_modification_group
        - add_modification_polygon
        - apply_modification_to_profile
        - compare_before_after_profiles
        - get_modification_profile
        - list_modifications
        - sample_modification_surface

### TerrainExportResult source reference

::: ras_commander.ComputeResults.TerrainExportResult
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false


### Isolated serial native sampling

`RasTerrainMod.run_serial_native_sampling(operation)` runs an eager callback on
one CLR ThreadPool worker and returns `(result, execution_evidence)`. Use it only
inside a caller-owned fresh Windows or Wine process without other native/CLR
work. Exhaust point iterators inside the callback; do not return a lazy iterator
or await separately queued CLR work. Calls cannot be concurrent or nested.

The helper selects one already-available processor through the public process
API, lowers the public CLR worker and completion-port limits to one, verifies
both controls, and dispatches the callback onto that sole pool worker. Native
nested `Parallel.For` work then cannot obtain a second pool worker. No HEC private
cache, coordinates, source records, profile tolerance, cell size or obstruction
parameter is changed. Runtime limitations fail before the callback is invoked.
Affinity and original minimum/maximum thread counts are restored and read back
on success or exception; restoration failure cannot yield a successful result.

Execution evidence records the mode `single-clr-pool-worker-v1`, original and
sampling processor-affinity masks, reported processor count, original minimum
and maximum thread limits, the sampling minimum and maximum `[1, 1]`, pool dispatch and
runtime restoration. The helper writes no artifacts. Units, CRS, mutation policy
and artifacts remain those of the callback. The caller retains this evidence.

The CLR may reject a requested thread limit; actual return values and readback
are required, not a presumed one-thread environment. See the public
[ThreadPool limit contract](https://learn.microsoft.com/en-us/dotnet/api/system.threading.threadpool.setmaxthreads)
and [default Parallel scheduler behavior](https://github.com/microsoft/referencesource/blob/main/mscorlib/system/threading/Tasks/Parallel.cs).
Source-parent first-profile controls under the qualified HEC-RAS 6.6 Wine runtime
crashed in native parallel HDF reads under the ordinary execution mode and
returned finite nonempty profiles under the verified serial mode. These controls
qualify the execution experiment; they do not establish complete-support,
corpus, hydraulic mesh or engineering acceptance.
