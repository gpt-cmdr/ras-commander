# Working with Spatial Data and RASMapper

For station profiles and hydrographs across many lines, use
[2D profiles and reference workflows](2d-profile-and-reference-workflows.md).
It distinguishes mapped postprocessing from solver-recorded reference output
and explains how terrain, time selection, and the requested variable affect
the extraction route.

RAS Commander provides comprehensive tools for working with HEC-RAS spatial datasets, including terrain, land cover, infiltration layers, and automated map generation. This guide covers accessing RASMapper configuration data and modifying spatial parameters for model calibration.

## Overview

When you initialize a RAS project, the library looks for the RASMapper file
(`.rasmap`) and populates the single-row `rasmap_df` DataFrame. The row contains
spatial paths when parsing succeeds and explicit provenance when the file is
missing, malformed, or only partly readable.

## Authoritative Extents for Raster Inputs

Raster and acquisition workflows that accept an analysis/model extent use one
shared validation contract. You can pass:

- a non-empty, valid Shapely `Polygon`;
- a `MultiPolygon` only when removing empty parts leaves exactly one polygon;
- a GeoSeries or GeoDataFrame with exactly one effective polygonal part;
- a legacy `(minx, miny, maxx, maxy)` tuple/list;
- a bounds dict or object using `left/bottom/right/top`,
  `xmin/ymin/xmax/ymax`, or `minx/miny/maxx/maxy`; or
- `RasMapperLib.Extent`.

True multipart geometry is ambiguous for lower-level raster/native APIs and
fails closed. Empty, invalid, `Point`, `LineString`, `GeometryCollection`, and
other non-polygon geometries also raise `ValueError`; ras-commander does not
silently repair or replace the authoritative geometry.

`buffer_distance` defaults to `0.0`, preserving existing raster bounds. The
buffer is applied before bounds are derived and uses the units of the supplied
geometry:

- `RasMap.add_landcover_layer()` and `RasMap.add_soils_layer()` expect the
  geometry and buffer in the project CRS.
- `Usgs3depAws` acquisition methods and `PrecipAorc` methods expect WGS84, so
  their buffer distance is in decimal degrees. The exception is
  `Usgs3depAws.build_terrain_raster()`, which takes the model geometry or an
  AOI in the caller-supplied project CRS and an absolute buffer distance
  (default 100 US survey feet).

No CRS transformation is inferred from a Shapely geometry. Reproject a
GeoSeries/GeoDataFrame to the workflow's documented CRS before passing it.
Legacy bounds inputs remain supported.

```python
from ras_commander import RasMap

# basin_polygon is already in the HEC-RAS project CRS.
landcover_hdf = RasMap.add_landcover_layer(
    ras_project_path=project_path,
    source_path=landcover_source,
    classification_table=classification_table,
    cell_size=30.0,
    restrict_to_extent=basin_polygon,
    buffer_distance=300.0,
)

soils_hdf = RasMap.add_soils_layer(
    ras_project_path=project_path,
    gssurgo_path=gssurgo_path,
    cell_size=30.0,
    restrict_to_extent=basin_polygon,
    buffer_distance=300.0,
)
```

### Extent API Audit

| Workflow | Extent behavior |
|----------|-----------------|
| `RasMap.add_landcover_layer()` | Normalizes polygon or legacy bounds, applies a project-CRS buffer, then derives raster bounds. |
| `RasMap.add_soils_layer()` | Uses the same normalization and buffer contract as land cover. |
| `Usgs3depAws.query_tiles_api()`, `find_tiles_for_bbox()`, `list_projects_for_bbox()`, `download_tiles()`, `select_projects_for_coverage()` | Use the shared contract for WGS84 terrain acquisition; polygon intersection is preserved where the tile workflow supports it. `download_tiles(project_selection="coverage")` covers the normalized extent with the newest project available per sub-area instead of the single newest project. |
| `Usgs3depAws.build_terrain_raster()` | Builds the AOI in the project CRS from the model footprint unioned with the full cross-section cut lines, applies an absolute buffer, and requires zero nodata pixels inside that buffered polygon in the single output raster. The default cell size is the smallest integer multiple of the dominant source resolution that is at least 5 project units. |
| `Usgs3depAws.plan_terrain_tiles()`, `prefetch_terrain_tiles()` | `plan_terrain_tiles()` computes the same project-CRS AOI as `build_terrain_raster()` and records it as WKT in the plan; `build_terrain_raster(tile_plan=...)` reuses that AOI instead of recomputing it, so offline builds need neither geometry parsing nor network access. |
| `PrecipAorc.download()`, `check_availability()`, `get_storm_catalog()`, `create_storm_plans()` | Normalize a WGS84 polygon/legacy extent and optional degree buffer before precipitation subsetting. |
| `RasMap.add_infiltration_layer()` | Registration/combination only. Its raster extent comes from the prepared land-cover and soils inputs, so no artificial extent parameter is added. |
| `RasMap.add_terrain_layer()` | Registration only for an existing terrain HDF; terrain acquisition owns the analysis extent. |
| `RasUnsteady.set_gridded_precipitation()` and `configure_gridded_dss_precipitation()` | Registration only for an existing NetCDF/DSS input; precipitation preparation owns the analysis extent. |

### Downstream Spring Creek Validation

Before treating the Commander change as consumable downstream:

1. Update the reviewed ras-commander pin or capability evidence to a release or
   commit containing this extent contract.
2. Run the fresh Spring Creek HEC-RAS 6.6 workflow with the authoritative basin
   polygon passed unchanged to land-cover and soils preparation.
3. Confirm the derived raster bounds include the explicit purpose-specific
   buffer and that legacy bounds calls still produce their prior extents.
4. Rebuild/associate infiltration inputs and prove the final Manning's n and
   curve-number arrays are populated, aligned to the 2D mesh, and solver-ready.

Do not unblock the downstream adoption solely from source changes; use a
released or otherwise reviewed, consumable ras-commander revision.

## Understanding rasmap_df

The `rasmap_df` DataFrame is automatically populated when you call `init_ras_project()`. It contains paths and metadata for all spatial datasets referenced in your RASMapper configuration.

```python
from ras_commander import init_ras_project, ras

# Initialize project - automatically parses .rasmap file
init_ras_project(r"C:\Projects\MyRasModel", "7.0")

# Access rasmap DataFrame
print(ras.rasmap_df)
```

### Available Spatial Data Types

The `rasmap_df` typically contains paths to:

- **Terrain data** - Digital elevation models (DEM/DTM)
- **Land cover datasets** - Manning's n roughness layers
- **Soil layers** - Hydrologic soil groups for infiltration
- **Infiltration data** - Green-Ampt or SCS CN parameters
- **Profile lines** - Cross-section locations
- **Boundary features** - Flow and stage boundary locations

### Accessing Specific Data Paths

```python
# rasmap_df is always one row. Check provenance before reading path values.
summary = ras.rasmap_df.iloc[0]

if summary["rasmap_status"] == "failed":
    raise RuntimeError(summary["rasmap_error"])
if summary["rasmap_status"] == "absent":
    raise FileNotFoundError(summary["rasmap_path"])
if summary["rasmap_field_errors"]:
    print("Some fields could not be extracted:", summary["rasmap_field_errors"])

terrain_paths = summary["terrain_hdf_path"]
landcover_paths = summary["landcover_hdf_path"]
soil_paths = summary["soil_layer_path"]
infiltration_paths = summary["infiltration_hdf_path"]

print(terrain_paths)
```

For discoverable automation, prefer the layer-list methods below. They return one row per RASMapper layer rather than one compact project-summary row.

## Discovering RASMapper Layers

`RasMap` can list terrain, land-cover, soils, and infiltration layers directly from the `.rasmap` catalog. These methods are useful when building QA/QC tools because they expose the layer names that users see in RASMapper and the paths that automation needs.

```python
from ras_commander import RasExamples, RasMap

project_path = RasExamples.extract_project("BaldEagleCrkMulti2D")

terrain_layers = RasMap.list_terrain_layers(project_path)
landcover_layers = RasMap.list_landcover_layers(project_path)
soils_layers = RasMap.list_soils_layers(project_path)
infiltration_layers = RasMap.list_infiltration_layers(project_path)

print(terrain_layers[[
    "name",
    "filename",
    "resolved_path",
    "checked",
    "type",
    "resample_method",
    "surface_on",
]])

print(landcover_layers[[
    "name",
    "classification_kind",
    "resolved_path",
    "selected_parameter",
]])
```

### Layer Discovery Methods

| Method | Reads | Typical use |
|--------|-------|-------------|
| `RasMap.list_terrain_layers(project_path)` | `.rasmap` `Terrains/Layer` entries | Find valid terrain layer names and HDF paths |
| `RasMap.list_land_classification_layers(project_path)` | `.rasmap` `Type="LandCoverLayer"` entries | Inspect every land-classification style layer |
| `RasMap.list_landcover_layers(project_path)` | Filtered land-classification rows | Manning's n / land-cover sidecar workflows |
| `RasMap.list_soils_layers(project_path)` | Filtered land-classification rows | Hydrologic soils discovery |
| `RasMap.list_infiltration_layers(project_path)` | Filtered land-classification rows | Infiltration sidecar discovery |

!!! note "rasmap_df vs list methods"
    `ras.rasmap_df` remains a compact initialization summary. Use it when you want a quick project overview. Use `RasMap.list_*_layers()` when users need names, per-layer metadata, and paths for a workflow.

## Geometry HDF Associations

HEC-RAS stores layer availability in the `.rasmap` file, but compiled geometry and plan/result HDF files also carry `/Geometry` attributes that record which terrain, land-cover, infiltration, and sediment bed-material layers are associated with a geometry.

### Project-Wide Inventory and Validation

Inspect the live compiled-HDF state across every geometry rather than copying
association columns into `geom_df` or `plan_df`, where they could become stale:

```python
from ras_commander import RasMap

inventory = RasMap.list_geometry_associations(ras_object=ras)
print(inventory[[
    "geom_number",
    "plan_numbers",
    "terrain_hdf_path",
    "landcover_hdf_path",
    "landcover_path_exists",
]])

preflight = RasMap.validate_geometry_associations(
    geom_number="04",
    required_layers=("terrain", "landcover"),
    require_existing_paths=True,
    ras_object=ras,
)
```

The validator reads each `.g##.hdf` directly. A land-cover layer visible in
`.rasmap` does not satisfy the gate unless the geometry HDF contains a valid
`Land Cover Filename` association.

When a geometry is compiled headlessly after its `.g##.hdf` was deleted,
HEC-RAS can write a new geometry HDF without `Land Cover Filename` and
`Land Cover Layername`. Preprocessing still succeeds, and the 2D cells use the
flow area's default Manning's n. `RasCmdr.compute_plan()`,
`RasPreprocess.preprocess_plan()`, and native
`GeomPreprocessor.run_geometry_preprocessor()` record the association before
they launch HEC-RAS. If the geometry HDF had one, or was missing while the
`.rasmap` registers a land-cover layer, and the file HEC-RAS leaves has none,
they log a warning that names the geometry HDF and the layer. The check is
recorded in `execution_details["landcover_association"]` or in the
`landcover_association` field of `PreprocessResult` and
`GeometryPreprocessResult`. The run is not stopped. The check reads only
whether `Land Cover Filename` is nonempty; it does not compare the filename
or layer name with the captured association. When the geometry HDF is
unreadable, the guard returns None and stores no record, so a missing record
does not show that the association was retained. Re-associate the layer
(for example with `RasMap.associate_geometry_layers()`) and recompute the
geometry. **Then re-run the affected plan.** When the warning fires after
`compute_plan()`, that run computed with the 2D flow area's default Manning's n,
so its results stay invalid until the plan is run again on the repaired
geometry; re-associating and re-preprocessing alone does not correct them.
Call `RasCmdr.compute_plan(plan_number, force_rerun=True)` so the results
currency check cannot skip the run. To
check another workflow, call
`HdfLandCover.capture_landcover_association()` before it and
`HdfLandCover.check_landcover_association_retained()` after it.

Use `RasMap.get_hdf_geometry_association()` for read-only QA/QC:

```python
from pathlib import Path
from ras_commander import RasMap

project_path = Path(r"C:\Projects\MyModel")
geometry_hdf = project_path / "MyModel.g01.hdf"
plan_hdf = project_path / "MyModel.p01.hdf"

geometry_assoc = RasMap.get_hdf_geometry_association(geometry_hdf)
plan_assoc = RasMap.get_hdf_geometry_association(plan_hdf)

print(geometry_assoc.get("terrain_hdf_path"))
print(geometry_assoc.get("terrain_layer_name"))
print(plan_assoc.get("landcover_hdf_path"))
```

Common returned keys include:

| Key | HEC-RAS attribute |
|-----|-------------------|
| `terrain_hdf_path` | `Terrain Filename` |
| `terrain_layer_name` | `Terrain Layername` |
| `landcover_hdf_path` | `Land Cover Filename` |
| `landcover_layer_name` | `Land Cover Layername` |
| `infiltration_hdf_path` | `Infiltration Filename` |
| `infiltration_layer_name` | `Infiltration Layername` |
| `sediment_soils_hdf_path` | `SedimentSoilsFilename` |
| `percent_impervious_hdf_path` | `Percent Impervious Filename` |
| `percent_impervious_layer_name` | `Percent Impervious Layername` |

### Writing Geometry Associations

Use `RasMap.set_geometry_association()` when the exact association paths are
known. Omitted layer arguments preserve their existing associations and that
preservation is verified after the native HEC-RAS call.

`percent_impervious_hdf_path` sets RAS Mapper's separate % Impervious
association. Pass a land-cover HDF whose
`Percent Impervious` variable holds the class values; the same file can also be
the Manning's n association. HEC-RAS writes per-cell values to
`/Geometry/2D Flow Areas/<area>/Percent Impervious/Percent Impervious` the next
time geometry preprocessing or `RasMap.recompute_property_tables()` runs.
`RasProcess.validate_geometry_association_cli()` cannot check this slot
because RasProcess.exe has no argument for it.

To remove the association again, call
`RasMap.clear_geometry_percent_impervious()` on an independent copy of the
geometry HDF. It clears the same `percent_impervious_hdf_path` entry and keeps
the Manning's n association. See
[Clearing a percent-impervious association](../api/geometry.md#clearing-a-percent-impervious-association).

```python
from pathlib import Path
from ras_commander import RasMap

project_path = Path(r"C:\Projects\MyModel")
geometry_hdf = project_path / "MyModel.g01.hdf"
terrain_hdf = project_path / "Terrain" / "ExistingTerrain.hdf"
landcover_hdf = project_path / "Land Classification" / "LandCover.hdf"

RasMap.set_geometry_association(
    geometry_hdf,
    terrain_hdf_path=terrain_hdf,
    landcover_hdf_path=landcover_hdf,
)

updated = RasMap.get_hdf_geometry_association(geometry_hdf)
print(updated["terrain_hdf_path"])
print(updated["landcover_hdf_path"])
```

!!! warning "Existing compiled geometry HDF required"
    Association setters update an existing `.g##.hdf`. They do not compile a plain-text `.g##` file into HDF and do not create missing geometry datasets. Treat true `.g##` to `.g##.hdf` generation as HEC-RAS/Ras.exe behavior unless a native endpoint is explicitly available.

`RasMap.associate_geometry_layers()` remains a project-path convenience
wrapper. Pass exact paths in new workflows. If more than one registered layer
matches an omitted classification argument, implicit selection warns because
the first registered layer is not a reliable hydraulic choice.

!!! warning "Successful property tables are not proof of Manning propagation"
    HEC-RAS may complete property tables and a plan computation with no land-cover association, emit no useful runtime message, and populate `Cells Center Manning's n` with the 2D area's scalar default. Inspect the temporary plan HDF before compute and the final plan HDF afterward. Manual review in RAS Mapper remains advisable.

### Native RasProcess Reference Validator

`RasProcess.validate_geometry_association_cli()` wraps the native `RasProcess.exe SetGeometryAssociation` command as a reference validator. It is intentionally not the primary workflow because the native command mutates the supplied HDF in place.

```python
from ras_commander import RasProcess

result = RasProcess.validate_geometry_association_cli(
    geometry_hdf,
    terrain_hdf_path=terrain_hdf,
    landcover_hdf_path=landcover_hdf,
    ras_version="7.0",
)

print(result["passed"])
print(result["command_args"])
print(result["mismatches"])
```

!!! danger "Validation/reference only"
    Run the native validator only on a disposable copy or a model you intentionally want `RasProcess.exe` to mutate. Normal automation should use `RasMap.associate_geometry_layers()`.

## Map Layer Management

`RasMap` can read and write top-level RASMapper `MapLayers` entries. These include reference map layers such as shapefiles and GeoJSON, plus standard HEC-RAS basemap layers such as USGS Topo or Google Hybrid.

### Discovering Map Layers

```python
from ras_commander import RasMap

all_layers = RasMap.list_map_layers(r"C:\Projects\MyModel")
reference_layers = RasMap.list_reference_map_layers(r"C:\Projects\MyModel")
basemap_layers = RasMap.list_basemap_layers(r"C:\Projects\MyModel")
standard_basemaps = RasMap.list_standard_basemap_layers()

print(all_layers[["name", "type", "category", "filename"]])
print(standard_basemaps["name"].tolist())
```

`RasMap.list_map_layers()` returns a DataFrame when called with an explicit project path. The legacy active-project call shape, `RasMap.list_map_layers()`, is still available for older notebooks and returns `list[dict]` with a `FutureWarning`.

### Adding Reference Map Layers

```python
from ras_commander import RasMap

RasMap.add_reference_map_layer(
    r"C:\Projects\MyModel",
    r"C:\Projects\MyModel\custom_layers\boundaries.geojson",
    layer_name="Boundary Conditions",
    layer_type="PolylineFeatureLayer",
)

RasMap.add_reference_map_layer(
    r"C:\Projects\MyModel",
    r"C:\GIS\levee_centerline.shp",
    layer_name="Levee Centerline",
)
```

!!! warning "WGS84 Requirement for GeoJSON"
    GeoJSON files for RASMapper must be in WGS84 (EPSG:4326) coordinates. `RasMap.add_reference_map_layer()` validates this before editing the `.rasmap` and raises `ValueError` when the source is projected or otherwise not WGS84-compatible.

    ```python
    gdf_wgs84 = gdf.to_crs("EPSG:4326")
    gdf_wgs84.to_file("output.geojson", driver="GeoJSON")
    ```

### Adding Basemap Layers

```python
RasMap.add_basemap_layer(r"C:\Projects\MyModel", "USGS Topo", checked=True)
RasMap.add_basemap_layer(r"C:\Projects\MyModel", "Google Hybrid", checked=False)
```

### Removing Layers

```python
RasMap.remove_map_layer("Old Analysis Layer")
```

## Geometry Visibility Control

Control which geometry layers are visible in RASMapper. This is useful when a project has multiple geometries and you want to focus on a specific one. For documentation and QA/QC workflows, you can also toggle child geometry elements, set a deterministic RASMapper view, open standalone RASMapper, and capture a screenshot.

### Listing Geometries

```python
# List all geometry layers with visibility status
geoms = RasMap.list_geometries()
for g in geoms:
    status = "✓" if g['checked'] else " "
    print(f"[{status}] {g['geom_number']}: {g['name']}")
```

Example output:
```
[✓] 06: Original 1D Model
[ ] 08: 1D-2D Dam Break Model Refined Grid
[ ] 09: Alternative Geometry
```

### Setting Visibility

```python
# Show a specific geometry
RasMap.set_geometry_visibility("08", visible=True)

# Hide a specific geometry
RasMap.set_geometry_visibility("06", visible=False)

# Hide all geometries except one
RasMap.set_all_geometries_visibility(visible=False, except_geom="08")
RasMap.set_geometry_visibility("08", visible=True)
```

### Geometry Identifier Formats

The geometry visibility functions accept multiple identifier formats:

| Format | Example | Notes |
|--------|---------|-------|
| Number | `"08"` or `"8"` | Geometry number |
| With prefix | `"g08"` or `"G08"` | Common notation |
| By name | `"1D-2D Dam Break Model"` | Full geometry name |
| Filename | `"g08.hdf"` | Filename pattern |

### Geometry Element View Control

Use `RasMap.list_geometry_layers()` when you need the geometry tree that users
see inside RASMapper. The returned DataFrame includes one row for each compiled
geometry and one row for each child element such as cross sections, 2D flow
areas, mesh perimeters, and structures.

```python
from ras_commander import RasMap

layers = RasMap.list_geometry_layers(r"C:\Projects\MyModel")
print(layers[[
    "layer_id",
    "category",
    "geometry_number",
    "layer_type",
    "checked",
    "geometry_hdf_path",
]])
```

Toggle child geometry elements with `set_geometry_layer_visibility()`. The
`exclusive=True` option hides other geometry elements first, which is useful for
clean screenshots. For structure or breakline review, keep the 2D flow area
visible with the target structure layer so the mesh/area context remains in the
snapshot.

```python
RasMap.set_geometry_layer_visibility(
    r"C:\Projects\MyModel",
    geometry_number="04",
    layer_type=["RASD2FlowArea", "LateralStructureLayer"],
    checked=True,
    exclusive=True,
)
```

Use the matching result and map-layer state helpers to build figure recipes.
Calling them without a selector targets all layers in that section; calling them
with `exclusive=True` hides non-matching layers and shows only the selected
context.

```python
# Hide all result rasters for a clean geometry/terrain figure
RasMap.set_result_layer_visibility(
    r"C:\Projects\MyModel",
    checked=False,
)

# Or show only one plan/layer result
RasMap.set_result_layer_visibility(
    r"C:\Projects\MyModel",
    plan_name="Existing Conditions",
    layer_name="Depth",
    checked=True,
    exclusive=True,
)

# Show only land-classification map layers, or select by name/type
RasMap.set_map_layer_visibility(
    r"C:\Projects\MyModel",
    category="land_classification",
    checked=True,
    exclusive=True,
)
```

RASMapper visibility is layer-based, but ras-commander can build
feature-focused viewports from compiled geometry HDFs. This does not hide the
rest of the RASMapper layer. It uses the selected feature only to center the
viewport, then zooms out enough to show the surrounding mesh, terrain, land
cover, and profile context. Use `list_geometry_features()` to discover feature
names and ids for supported layer types such as 2D flow areas, lateral
structures, breaklines, and cross sections.

```python
features = RasMap.list_geometry_features(
    r"C:\Projects\MyModel\MyModel.g04.hdf",
    layer_type="LateralStructureLayer",
)
print(features[[
    "feature_id",
    "feature_index",
    "feature_name",
    "min_x",
    "min_y",
    "max_x",
    "max_y",
]])
```

RASMapper stores the current viewport in project coordinates. You can write it
directly or let ras-commander compute bounds from the compiled geometry HDF:

```python
# Write an exact project-coordinate viewport
RasMap.set_current_view(
    r"C:\Projects\MyModel",
    min_x=402800,
    min_y=1799900,
    max_x=413100,
    max_y=1806400,
)

# Or zoom to a geometry element using HDF coordinate datasets
RasMap.zoom_to_geometry_layer(
    r"C:\Projects\MyModel",
    geometry_number="04",
    layer_type="LateralStructureLayer",
    feature_name="Lateral Structure 1",
)
```

When a feature selector is provided and `padding_fraction` is omitted,
ras-commander expands the feature extent by 50% overall, which is 25% padding on
each side. Pass `padding_fraction=` explicitly when a tighter or wider view is
needed.

For terrain-backed review images, turn on the terrain layer and ask RASMapper
to update raster legends from the current view. The legend checkbox is stored as
`RegenerateForScreen="True"` on `SurfaceFill` XML entries; ras-commander sets it
for terrain and result surfaces by default.

```python
RasMap.set_terrain_layer_visibility(
    r"C:\Projects\MyModel",
    terrain_name="TerrainWithChannel",
    checked=True,
    exclusive=True,
)
RasMap.set_update_legend_with_view(r"C:\Projects\MyModel")
```

Then launch standalone RASMapper and capture what it draws:

```python
process = RasMap.open_rasmapper(r"C:\Projects\MyModel", ras_version="6.6")
snapshot = RasMap.capture_rasmapper_snapshot(
    pid=process.pid,
    output_path=r"C:\Projects\MyModel\qa\lateral_structure_view.png",
    delay_seconds=3,
    timeout_seconds=1800,
)
RasMap.close_rasmapper(pid=process.pid)
```

!!! note "Standalone RASMapper endpoint"
    `RasMap.open_rasmapper()` launches `RasMapper.exe model.rasmap` directly.
    It does not automate HEC-RAS menus. Configure the `.rasmap` layer and
    `CurrentView` state before opening the window.

### Spatial Review Packages

For agentic QA/QC and repeatable documentation, use
`RasMap.create_spatial_review_package()` as the higher-level workflow. It writes
an evidence bundle with before/after `.rasmap` XML, layer catalogs, preflight
checks, view metadata, and a findings template. Screenshot capture is optional
so the same workflow can run headlessly in tests or with standalone RASMapper on
a Windows review machine.

The current worked examples for this workflow family are
[122_rasmapper_spatial_review.ipynb](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/122_rasmapper_spatial_review.ipynb)
for review-bundle orchestration and
[123_rasmapper_geometry_layer_updates.ipynb](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/123_rasmapper_geometry_layer_updates.ipynb)
for mutation-backed geometry refresh and validation.

By default, review packages and screenshots are written to a project subfolder
named `RASMapper Screenshots`. Pass `output_dir=` only when a workflow needs a
different location.

```python
review = RasMap.create_spatial_review_package(
    r"C:\Projects\MyModel",
    geometry_number="04",
    layer_type=["RASD2FlowArea", "LateralStructureLayer"],
    feature_name="Lateral Structure 1",
    terrain_name="TerrainWithChannel",
    result_plan_name="Existing Conditions",
    result_layer_name="Depth",
    map_layer_category="land_classification",
    capture_snapshot=True,
    snapshot_timeout_seconds=1800,
    ras_version="6.6",
)

print(review["artifacts"])
print(review["preflight"])
```

The package includes:

- `review_state.json` - machine-readable setup, preflight, view, and artifact metadata
- `rasmap_before.xml` / `rasmap_after.xml` - presentation-state audit trail
- `geometry_layers.csv`, `result_layers.csv`, `map_layers.csv`, and `layers.csv` - discoverable layer catalogs
- `geometry_features.csv` and `selected_features.csv` - HDF feature catalog and selected viewport target
- `selected_result_layers.csv` and `selected_map_layers.csv` - selected figure context
- `findings.md` - review template for agent or engineer notes
- `rasmapper_spatial_review.png` - optional RASMapper screenshot

By default, `create_spatial_review_package()` hides result and map layers so
geometry, terrain, and selected structure context are not obscured. Pass
`include_results=True`, `include_map_layers=True`, or specific result/map layer
selectors to intentionally include those layers in the figure.

The standalone RASMapper wait timeout defaults to 1800 seconds because large
projects can take many minutes to open. Override `timeout_seconds` on
`capture_rasmapper_snapshot()` or `snapshot_timeout_seconds` on
`create_spatial_review_package()` when a workflow needs a shorter smoke-test
timeout or a longer review window.

## Terrain Data Access

The `RasMap` class provides methods for working with terrain datasets.

### Getting RASMapper File Path

```python
from ras_commander import RasMap

# Get path to .rasmap file
rasmap_file = RasMap.get_rasmap_path()
print(f"RASMapper file: {rasmap_file}")
```

### Listing Available Terrains

```python
# Get list of all terrain names in project
terrains = RasMap.get_terrain_names(rasmap_file)
print(f"Available terrains: {terrains}")
# Output: ['Terrain50', 'Terrain10', 'LiDAR_2020']
```

This is useful when you have multiple terrain datasets and need to specify which one to use for map generation or analysis.

For richer terrain metadata, use `RasMap.list_terrain_layers(project_path)` as shown above.

## Land Cover and Soil Layers

Land cover and soil data are critical for 2D modeling, controlling Manning's n roughness and infiltration parameters.

### Accessing Land Cover Data

Land cover datasets define Manning's n values across 2D flow areas. These are typically stored as HDF files referenced in the RASMapper configuration.

```python
# Discover land-cover sidecars and RASMapper layer names
landcover_layers = RasMap.list_landcover_layers(project_path)
landcover_path = landcover_layers.iloc[0]["resolved_path"]

# Land cover is used for Manning's n assignment
# See Manning's n Calibration section below for modification
```

### Accessing Soil Layer Data

Soil layers define hydrologic soil groups (A, B, C, D) used for infiltration calculations.

```python
# Discover hydrologic soils layers
soils_layers = RasMap.list_soils_layers(project_path)
soil_path = soils_layers.iloc[0]["resolved_path"]

# Soil data is used with infiltration methods
# See Infiltration Data Handling section below
```

## Areas and volumes

HEC-RAS stores results in the units of the model, which are based on feet or meters. These
functions convert areas to the unit in the name of the result:

- `HdfInfiltration.get_infiltration_stats()` and `get_soil_raster_stats()`
- `HdfResultsQuery.flood_extent()`
- `HdfBenefitAreas.identify_benefit_areas()`, by the unit of the existing plan. The proposed
  plan is not checked.
- `RasModPuls.extract_storage_outflow()`, also for flow

They raise `ValueError` if the model's files do not establish its unit, or if its projection
distorts area at a sampled point of the model.

**Unit system.** These statements in the files of the model must agree:

- the line `SI Units` or `English Units` in the project file, for example `Model.prj` beside
  `Model.p01.hdf`
- the attributes `Units System` and `SI Units` of the plan HDF and of the geometry HDF that
  the plan names
- the `Units` of `Water Surface`, `Depth`, `Maximum Water Surface` and `Face Flow` in the 2D
  results
- the unit of the projection

Other statements are not read, such as the `Units` of `Face Velocity`. RAS Mapper writes
`SI Units` = `False` into the geometry of SI models too. That value is inconclusive: alone it
is no evidence, and next to it an SI `Units System` needs a second statement. So an SI model
without its project file can be refused. If a model is refused, put the right line into its
project file and correct what contradicts it.

**Files.** The geometry HDF is the one that the plan HDF or its plan file names. If it is not
where the name says, it is looked for beside the plan HDF. The two names must not lead to
different geometries. A plan HDF with another name than its model, such as `Archived.p01.hdf`
for a plan of `Model`, is refused if `Model.prj` or `Model.rasmap` is beside it and the
geometry HDF is not. Rename it after the model, or compute the plan again.

**Other projects.** Their files do not count for the unit and projection, whether they are
loaded or in the same folder. `flood_extent()` makes one exception. If the plan HDF has no
mesh, its geometry HDF is not beside it, and no plan file beside it names a geometry, it can
take the geometry of a loaded project, from the plan with the same number. That can be another
project, also if the plan HDF names a geometry in another folder. It then checks the unit and
projection of that geometry too, and the unit must be that of the plan. So a loaded project
can decide whether such a call gives a result or an error. Whether it is the right geometry is
not checked.

**Projection.** The plan and geometry HDFs and the projection file named in `Model.rasmap`
must have one projection, with one datum, origin, axis direction and unit. If none of them
has one, that of the terrains in `Model.rasmap` counts. A projection file that is missing is
an error only if nothing else gives the projection. A model that names no projection gives a
result and a warning.

Planar area is compared with ground area at nine points of an extent: corners, edge
midpoints and center. Each ratio must be within 2% of 1. The extent is

- that of each 2D mesh for `flood_extent()` and `extract_storage_outflow()`. If a mesh has no
  perimeter, a model with a projection is refused.
- that of all 2D meshes together for the infiltration functions and
  `identify_benefit_areas()`
- that of the DEM for `RasTauDem.delineate()`
- that of the Depth rasters, or of their part in the analysis boundary, for
  `RasBenefits.create_benefit_area()`

This finds a projection that is wrong for the place, but is no bound for every cell. State
Plane and UTM zones pass within their own areas, and equal-area projections within their
valid domain. Web Mercator (EPSG:3857) passes only near the equator: at 41°N its areas are
1.76 times too large. Transform refused data, for example with `gdalwarp -t_srs`. Giving the
same coordinates another CRS does not transform them.

**Feet.** US survey feet and international feet both count as feet, so an acre is 43,560
square feet of either. Meters are converted to international feet. The square meters in the
infiltration tables use the exact foot of the projection, or 0.3048 m if there is none, and
their acres are square meters times 0.000247105. The two feet differ by 4 parts per million
in area and 6 in volume.

**Not checked.** The infiltration functions do not check that the soil and land cover rasters
are in the projection of the geometry. `identify_benefit_areas()` does not check that both
plans have the same units, projection and vertical datum.

## Automating Stored Map Generation

HEC-RAS can generate stored maps (raster outputs like depth and water surface elevation) through the GUI. RAS Commander provides two approaches for automation:

1. **`RasProcess.store_maps()`** - Headless CLI-based generation (recommended)
2. **`RasMap.postprocess_stored_maps()`** - GUI automation approach

### Headless Generation with RasProcess (Recommended)

The canonical `RasMap.store_all_maps()` facade and its `RasProcess` engine use
ras-commander's packaged RAS Mapper helper and the mapping libraries installed
with HEC-RAS. They generate stored maps without opening the GUI and support the
same aggregate path on Windows and Wine.

```python
from ras_commander import RasCmdr, RasProcess

# First, ensure the simulation has been run
RasCmdr.compute_plan("01")

# Generate stored maps (headless - no GUI)
results = RasProcess.store_maps(
    plan_number="01",
    profile="Max",
    wse=True,
    depth=True,
    velocity=True
)

# Results is a dict of generated file paths
for map_type, files in results.items():
    print(f"{map_type}: {len(files)} file(s)")
    for f in files:
        print(f"  - {f}")
```

Native pipe-network rasterization can fail intermittently on multiple CPUs
([issue #678](https://github.com/gpt-cmdr/ras-commander/issues/678)). A helper
process count of one does not restrict native rasterization threads. To opt
into a CPU-affinity restriction for each helper:

```python
from ras_commander import StoreMapPerformanceOptions

results = RasProcess.store_maps(
    "02", depth=True, wse=True, velocity=False,
    performance=StoreMapPerformanceOptions(max_workers=1, native_cpu_limit=1),
)
```

On native Windows, Commander creates each opted-in helper suspended, selects
CPUs from its inherited allowed mask, verifies the child mask, and resumes the
primary thread before CLR startup. The helper verifies the mask again before
loading Mapper libraries and reports its CLR thread-pool minimum. Python's CPU
mask stays unchanged, including while independent helpers launch concurrently.
`None` preserves the default launch behavior. The existing Wine launch policy
is unchanged; this Windows change does not qualify Wine.

This is a scoped mitigation, not a repair of vendor code or a guarantee for
every model/runtime. A one-CPU mask does not serialize native rendering:
multiple threads can still interleave on that CPU. Parallel helpers select the
same lowest allowed CPU when `native_cpu_limit=1`, which can reduce throughput.
On native Windows, a limit exceeding the inherited CPU count raises
`ValueError` before helper code runs. Affinity setup, readback, or ambiguous
primary-thread state fails explicitly and terminates the owned child. Hosts
with security software that injects startup threads or ambiguous affinity
masks may therefore refuse the opt-in launch. The qualification did not cover
32-bit Python or hosts with more than 64 logical CPUs.

The retained public Davis 7.0.1 qualification used an eight-CPU Windows host
and the packaged helper. Unrestricted aggregate controls failed in four of
six exports. The pre-CLR one-CPU launch completed 24/24 aggregate and 24/24
independent Depth/WSE exports, with two helper processes on the independent
route. All 100 bands from the 50 successful matrix calls had 20,560 valid
pixels and matched the reference's values, masks, grid, and EPSG:2871 CRS.
All 54 matrix calls preserved the in-project result HDF bytes and permissions,
`.rasmap`, retained source HDF, and caller affinity, including failed controls.
No helper processes or staging files remained after each call.

A matched mechanism check with the same rebuilt helper recorded a CLR
thread-pool minimum of eight for the earlier in-child mask and one for the
pre-CLR mask. Both one-CPU mechanisms had zero failures in that comparison;
the results do not establish a lower failure rate for the new launcher.
The demonstrated change is earlier runtime sizing. These observations cover
this fixture and installed HEC-RAS 7.0.1 runtime; the native vendor race remains
separate from the supported opt-in mitigation.

The same retained Davis fixture was tested with the official HEC-RAS 7.0.2
Windows runtime. Unrestricted controls failed in two of six aggregate exports;
`native_cpu_limit=1` completed 24/24 aggregate and 24/24 independent exports.
The first successful 7.0.2 depth/WSE reference matched the retained 7.0.1
reference exactly. All 54 calls restored the result HDF, `.rasmap`, and caller
affinity, with no surviving helpers or staging files. The intermittent failure
remains observable on 7.0.2; this bounded result supports the opt-in mitigation for
this fixture, rather than a guarantee for every model.

`scripts/qualification/qualify_native_pipe_maps.py` creates a disposable copy
of a complete computed project and repeats both routes while recording runtime
identity and restoration. It does not run a solver. Stage every dependency
before using the harness; retain failed exports as failures.

#### Available Map Types

| Parameter | Description | Default |
|-----------|-------------|---------|
| `wse` | Water Surface Elevation | True |
| `depth` | Water Depth | True |
| `velocity` | Velocity Magnitude | True |
| `froude` | Froude Number | False |
| `shear_stress` | Bed Shear Stress | False |
| `depth_x_velocity` | D×V Hazard Index | False |
| `depth_x_velocity_sq` | D×V² Impact Index | False |
| `inundation_boundary` | Native zero-depth Inundation Boundary stored polygon | False |

For a boundary-only export, set `wse=False`, `depth=False`, `velocity=False`,
and `inundation_boundary=True`. Returned `inundation_boundary` paths point to
SHP files; their companion files move with them when `output_path` is supplied.
See the [native inundation boundary contract](../api/stored-maps.md#native-inundation-boundary)
for native layer parameters, missing-product behavior, and qualification limits.

#### Profile Selection

```python
# Generate Max values (default)
results = RasProcess.store_maps(plan_number="01", profile="Max")

# Generate Min values
results = RasProcess.store_maps(plan_number="01", profile="Min")

# Generate for specific timestep
timestamps = RasProcess.get_plan_timestamps("01")
results = RasProcess.store_maps(plan_number="01", profile=timestamps[10])
```

For several unsteady output times, use the timestamp-aware wrapper. Froude and
bed-shear-stress maps follow the same routing as the core map types:

```python
selected = [timestamps[len(timestamps) // 2], timestamps[-1]]
results_by_time = RasProcess.store_maps_at_timesteps(
    plan_number="01",
    timesteps=selected,
    wse=False,
    depth=False,
    velocity=False,
    froude=True,
    shear_stress=True,
)
```

The plan must contain the results needed by RAS Mapper. Configure detailed
outputs such as `Cell Velocity` and `Face Shear Stress` with
`RasPlan.set_hdf_output_variables()`, compute the plan, and confirm the final
plan HDF before exporting. The fully executed
[Froude and shear-stress timestep example](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/963_froude_shear_timestep_maps.ipynb)
demonstrates configuration, computation, HDF inspection, georeferencing checks,
and visual review on the Muncie RasExamples project.

!!! warning "Manual hydraulic review remains necessary"
    Stored-map generation proves that RAS Mapper could produce a raster; it
    does not establish hydraulic reasonableness. Review computation messages,
    units, wet/dry fronts, structures, localized extreme Froude values, mesh
    transitions, and the native results before accepting the maps.

#### All Steady Profiles in One Launch

For a steady plan, use the canonical `steady_profiles` mode. It resolves names
and zero-based indexes from the result HDF, writes every selected layer to the
temporary `.rasmap` in one transaction, and launches aggregate `StoreAllMaps`
once for the plan. `map_types` accepts `wse`, `depth`, `velocity`, `froude`,
`shear_stress`, `depth_x_velocity`, `depth_x_velocity_sq`, and `flow`.

```python
from ras_commander import RasMap

summary = RasMap.store_all_maps(
    "01",
    mode="steady_profiles",
    profiles=None,                 # every HDF profile, in HDF order
    map_types=("depth",),
    inundation_boundary=True,      # one polygon for the final selected profile
    output_path="steady_maps",
)
```

`map_types` is exact: `map_types=("depth",)` generates Depth rasters only.
Pass `inundation_boundary=True` (or list `"inundation_boundary"` in
`map_types`) to add the boundary polygon; `inundation_boundary=False` omits it.
With neither `map_types` nor any product flag, steady mode keeps its historic
default of Depth plus one boundary polygon.

The final selected profile is not assumed to be hydraulically highest for an
arbitrary model. ras2fim constructs ascending discharge ladders, so its final
profile is the highest ladder step. Exact names and zero-based indexes can be
mixed when a subset or custom order is needed.

The lower-level
`RasProcess.store_maps_at_steady_profiles()` returns one DataFrame row per
logical profile/product. It records the VRT or SHP primary path, all TIFF tiles
or shapefile sidecars, and performance metadata including configuration time,
helper time, helper launch count, and generated file count. The original
`.rasmap` is restored after success or failure.

Each row has a `status` of `generated` or `missing`. If StoreAllMaps omits a
requested product, every generated product is still moved to `output_path`
and kept, and `StoredMapProductsIncompleteError` (a `RuntimeError`) is raised
with the per-product frame in `error.frame`; pass `raise_on_missing=False` to
receive the frame instead. `RasMap.store_all_maps` reports such a plan with
`success=False` plus the preserved `files`, `stored_maps`, and `missing`.
RASMapper names boundary polygons with the specified depth appended, for
example `Inundation Boundary (flow_075 Value_0).shp`.

#### Batch Processing All Plans

```python
# Generate maps for ALL plans with HDF results
all_results = RasProcess.store_all_maps(
    profile="Max",
    wse=True,
    depth=True,
    velocity=True,
    froude=True
)

for plan_num, files in all_results.items():
    total = sum(len(f) for f in files.values())
    print(f"Plan {plan_num}: {total} files generated")
```

### GUI-Based Generation with RasMap

The `RasMap.postprocess_stored_maps()` method opens the HEC-RAS GUI to generate maps. Use this when RasProcess is not available or for compatibility with older HEC-RAS versions.

```python
from ras_commander import RasCmdr, RasMap

# First, ensure the simulation has been run
RasCmdr.compute_plan("01")

# Generate stored maps (opens HEC-RAS GUI)
success = RasMap.postprocess_stored_maps(
    plan_number="01",
    specify_terrain="Terrain50",
    layers=["Depth", "WSEL"]
)

if success:
    print("Stored maps generated successfully!")
```

### Available Map Layers

Common layer types you can generate:

- `"Depth"` - Flow depth (ft or m)
- `"WSEL"` - Water surface elevation (ft or m)
- `"Velocity"` - Flow velocity magnitude (ft/s or m/s)
- `"Shear"` - Bed shear stress (lb/ft² or N/m²)
- `"Froude Number"` - Froude number (dimensionless)

### Advanced Map Generation Options

```python
# Generate multiple layers for multiple plans
for plan_num in ["01", "02", "03"]:
    RasMap.postprocess_stored_maps(
        plan_number=plan_num,
        specify_terrain="Terrain50",
        layers=["Depth", "WSEL", "Velocity"]
    )

# Generate maximum values for unsteady flow
RasMap.postprocess_stored_maps(
    plan_number="05",
    specify_terrain="LiDAR_2020",
    layers=["Depth (Max)", "WSEL (Max)", "Velocity (Max)"]
)
```

### Custom Output Path

By default, RasProcess.exe writes output to a folder named after the plan's ShortID (e.g., `./PlanShortID/`). This is hardcoded in RasProcess.exe and cannot be overridden via CLI arguments.

The `output_path` parameter works around this by using individual `StoreMap` XML commands with an absolute `OutputBaseFilename`, writing files directly to your requested directory:

```python
# Output to a custom directory
results = RasProcess.store_maps(
    plan_number="01",
    output_path="C:/MyProject/FloodMaps",
    profile="Max",
    wse=True,
    depth=True
)

# Files are now in C:/MyProject/FloodMaps/
for map_type, files in results.items():
    for f in files:
        print(f"  {f}")
```

Relative paths are resolved against the project folder:

```python
# Relative path - resolves to <project_folder>/exported_rasters/
results = RasProcess.store_maps(
    plan_number="01",
    output_path="exported_rasters",
    depth=True
)
```

!!! note "How It Works"
    The default `StoreAllMaps` CLI command hardcodes output to `<project_folder>/<Plan ShortID>/` with no override. When `output_path` is specified, `store_maps()` uses individual `StoreMap` XML commands instead, passing the resolved absolute path as `OutputBaseFilename`. C#'s `Path.Combine()` discards the ShortID prefix when the second argument is absolute, so files are written directly to the requested directory.

### Default Output Location

Without `output_path`, generated stored maps are saved in the project directory:

```
MyRasModel/
├── MyRasModel.rasmap
├── MyRasModel.p01
├── MyRasModel.p01.hdf
└── MyRasModel.p01/
    ├── Depth (Max).tif
    ├── WSEL (Max).tif
    └── Velocity (Max).tif
```

### Projects on Network Shares

Stored maps work for projects reached over a network filesystem (an SMB/UNC
share on Windows, an NFS mount inside a container, or a Wine drive backed by
one). The project, terrain, and output paths are used exactly as given.

The mapping helper itself is never executed from a network location. .NET
Framework refuses to load the HEC-RAS mapping runtime for an assembly that runs
from a remote path:

```
ERROR loading RasMapperLib: Could not load file or assembly
'file:///C:\Program Files (x86)\HEC\HEC-RAS\6.6\RasMapperLib.dll' or one of
its dependencies. Operation is not supported. (Exception from HRESULT: 0x80131515)
```

ras-commander copies `RasStoreMapHelper.exe` to local storage before launching
it whenever the packaged or staged helper is on a network filesystem, and ships
`RasStoreMapHelper.exe.config` (which enables `loadFromRemoteSources`) beside
every copy as a second line of defense. Set
`RAS_COMMANDER_MAP_HELPER_STAGE_DIR` to choose the staging directory; a remote
value is skipped in favor of a local one.

## Raster BenefitArea

`RasProcess.store_maps()` can treat a pre/post plan pair as a custom BenefitArea
product. It generates aligned Depth rasters for both plans and classifies cells
as No Change (`1`), Partially Benefited (`2`), or Fully Benefited (`3`), with
`0` reserved for NoData/background.

BenefitArea mode is Depth-only by default. WSE is optional and does not affect
the classification; enable it only when the additional review raster is worth
the StoreMaps time and storage.

```python
from ras_commander import BenefitAreaConfig, RasBenefits, RasProcess

terrain_tif = RasBenefits.get_registered_terrain_source(
    r"C:\Projects\FloodModel\Terrain\BenefitsTerrain.hdf"
)

config = BenefitAreaConfig(
    pre_plan_number="01",
    terrain_tif=terrain_tif,
    terrain_name="BenefitsTerrain",
    minimum_region_pixels=16,  # use None to disable pixel filtering
    polygon_output=True,       # writes a GeoPackage beside the raster
)

outputs = RasProcess.store_maps(
    plan_number="02",          # post-project plan
    output_path="Benefits/01-to-02",
    profile="Max",
    benefit_area=config,
)

print(outputs["benefit_area"][0])
```

The terrain must be a readable, one-band GeoTIFF and the sole source recorded
by a terrain HDF registered in the project `.rasmap`. If the current terrain
has multiple sources, use `RasTerrain.vrt_to_tiff()` to consolidate a VRT,
create a one-source HDF with `RasTerrain.create_terrain_from_rasters()` or
`RasTerrain.create_terrain_hdf()`, and register it with
`RasMap.add_terrain_layer()`. Associate both source geometries through
`RasMap.associate_geometry_layers(..., terrain_hdf_path=...)` and recompute the
plans so both result HDFs record that same terrain. The workflow verifies those
associations, selects the terrain exclusively for each StoreMaps call, and
restores the original RASMapper configuration. Visibility alone does not
override a different terrain stored in a plan HDF.

Set `include_wse=True` in `BenefitAreaConfig` (or pass `wse=True` to
`store_maps()`) to retain pre/post WSE maps. Set `minimum_region_pixels=None` to
skip the four-connected component filter. `polygon_output=True` creates exact
raster-edge polygons; an explicit `.gpkg`, `.shp`, `.geojson`, `.parquet`, or
`.geoparquet` path is also accepted. The required core `pyarrow` dependency
supports both GeoParquet suffixes.

This raster workflow is distinct from `HdfBenefitAreas`, which reads maximum
WSE at 2D mesh cells and returns benefit/rise GeoDataFrames rather than a
categorical raster. See the [Benefits Analysis API](../api/benefits.md)
for thresholds, class definitions, terrain setup, and direct-raster usage.

## Calculated Layers (WSE Comparison)

RASMapper Calculated Layers perform raster algebra on plan results. The most common use case is comparing Water Surface Elevation (WSE) between Existing and Proposed conditions to identify benefits and adverse impacts.

### Listing Plan Results and Existing Calculated Layers

```python
from ras_commander import init_ras_project, RasMap

init_ras_project(r"C:\Projects\FloodModel", "7.0")

# Discover available plan result layers
plans = RasMap.list_results_plans()
for p in plans:
    print(f"  {p['name']}")

# List any existing calculated layers
layers = RasMap.list_calculated_layers()
for l in layers:
    print(f"  {l['name']} (under {l['parent_plan']})")
```

### Batch WSE Comparison (Existing vs Proposed)

Generate comparison layers for multiple AEP/boundary condition pairs at once. The formula is `Proposed WSE - Existing WSE`:

- **Positive values** = WSE raised by project (adverse impact)
- **Negative values** = WSE lowered by project (benefit)

```python
created = RasMap.add_wse_comparison_layers(
    plan_pairs=[
        {"exist_plan": "Exist_10yr_Reg_BO", "prop_plan": "Prop_10yr_Reg_BO", "tag": "10yr_Reg"},
        {"exist_plan": "Exist_10yr_Loc_BO", "prop_plan": "Prop_10yr_Loc_BO", "tag": "10yr_Loc"},
        {"exist_plan": "Exist_25yr_Reg_BO", "prop_plan": "Prop_25yr_Reg_BO", "tag": "25yr_Reg"},
        {"exist_plan": "Exist_25yr_Loc_BO", "prop_plan": "Prop_25yr_Loc_BO", "tag": "25yr_Loc"},
        {"exist_plan": "Exist_100yr_Reg_BO", "prop_plan": "Prop_100yr_Reg_BO", "tag": "100yr_Reg"},
        {"exist_plan": "Exist_100yr_Loc_BO", "prop_plan": "Prop_100yr_Loc_BO", "tag": "100yr_Loc"},
    ],
    exist_terrain="Bathy_QESDrone_",
    prop_terrain="Terrain_Proposed_20260313",
)
print(f"Created {len(created)} comparison layers")
```

Each call generates:

1. A `.rasscript` file (VB.NET raster algebra) in `Calculated Layers/`
2. A `<Layer Type="CalculatedLayer">` XML entry in the `.rasmap`
3. A viewport-dynamic diverging color ramp (blue=benefit, red=adverse)

### Custom Calculated Layers

For non-standard comparisons, use `add_calculated_layer()` directly with custom VB.NET script content:

```python
RasMap.add_calculated_layer(
    layer_name="CustomDiff",
    host_plan_name="Prop_10yr_Reg_BO",
    script_content=my_vbnet_script,
    raster_maps=[
        {"result": "Exist_10yr_Reg_BO"},
        {"result": "Prop_10yr_Reg_BO"},
    ],
    terrain_names=["Bathy_QESDrone_", "Terrain_Proposed_20260313"],
)
```

### Removing Calculated Layers

```python
# Remove a single layer (optionally delete the .rasscript file too)
RasMap.remove_calculated_layer("CompareWSE_10yr_Reg", delete_script=True)
```

!!! note "Dry Cell Handling"
    When a cell is wet in one plan but dry in the other, the terrain elevation for the
    dry plan's scenario is substituted as the WSE estimate. Each plan uses its own terrain
    for this fallback (existing terrain for existing-dry cells, proposed terrain for
    proposed-dry cells).

## Manning's n Calibration Workflow

Calibrating Manning's n roughness coefficients is a common modeling task. RAS Commander provides tools to programmatically adjust Manning's n values for 2D flow areas.

### Reading Current Manning's n Values

```python
from ras_commander import GeomLandCover, GeomPreprocessor, RasCmdr, RasPlan

# Get geometry file path for the plan
geom_path = RasPlan.get_geom_path("01")

# Extract current Manning's n values
mannings_df = GeomLandCover.get_base_mannings_n(geom_path)
print(mannings_df)
```

The returned DataFrame contains:

- `Land Cover Class` - Land cover type name
- `Base Manning's n Value` - Current roughness coefficient
- Other metadata depending on your model configuration

### Modifying Manning's n Values

```python
# Increase all Manning's n values by 20%
mannings_df['Base Manning\'s n Value'] *= 1.2

# Or modify specific land cover classes
mannings_df.loc[
    mannings_df['Land Cover Class'] == 'Forest',
    'Base Manning\'s n Value'
] = 0.15

# Write modified values back to geometry file
GeomLandCover.set_base_mannings_n(geom_path, mannings_df)
```

### Clearing Geometry Preprocessor Files

!!! warning "Critical Step: Clear Geometry Preprocessor"
    After modifying Manning's n values (or any geometry parameters), you **must** clear the geometry preprocessor files. Otherwise, HEC-RAS will use the cached preprocessed geometry and ignore your changes.

```python
# Clear preprocessed geometry files
GeomPreprocessor.clear_geompre_files()

# Now re-run the simulation with updated Manning's n
RasCmdr.compute_plan("01")
```

### Calibration Loop Example

```python
# Automated calibration loop
calibration_factors = [0.8, 1.0, 1.2, 1.4]

for factor in calibration_factors:
    # Modify Manning's n
    geom_path = RasPlan.get_geom_path("01")
    mannings_df = GeomLandCover.get_base_mannings_n(geom_path)
    mannings_df['Base Manning\'s n Value'] *= factor
    GeomLandCover.set_base_mannings_n(geom_path, mannings_df)

    # Clear preprocessor and run
    GeomPreprocessor.clear_geompre_files()
    RasCmdr.compute_plan("01", dest_folder=f"run_n_factor_{factor}")

    # Extract and compare results
    # (See HDF data extraction guide)
```

## Infiltration Data Handling

For 2D unsteady flow models with infiltration, distinguish three attribution
surfaces: the geometry-wide Base Overrides fallback, named geometry-region
tables, and the separate infiltration sidecar. Geometry overrides take
precedence. Ras Commander reads these artifacts with `h5py`, but delegates all
authoring to the native RASMapper API.

### Geometry Base Overrides

```python
from ras_commander import HdfInfiltration, RasCurrency, ras

geom_hdf = RasCurrency.get_geom_hdf_path("01", ras)
infil_df = HdfInfiltration.get_infiltration_baseoverrides(geom_hdf)

# Active values are scaled; the native -9999 "no override" sentinel is kept.
scale_factors = {
    "Curve Number": 1.02,
    "Minimum Infiltration Rate": 0.8,
}

updated_df = HdfInfiltration.scale_infiltration_base_overrides(
    geom_hdf,
    infil_df,
    scale_factors,
    hecras_version="7.0",
)
```

The Base Overrides table applies to all cells after classification; a copied
region polygon does not constrain it. The geometry writer is qualified for
HEC-RAS 6.x and 7.0.x and creates a durable pre-edit backup. If a geometry has
no override regions, call `create_infiltration_override_regions()` first; it
copies the existing native Manning-region polygons and lets RASMapper author
the full schema.

### Named Geometry-Region Overrides

Use a region table for spatially bounded parameter values:

```python
regional_df = HdfInfiltration.set_infiltration_region_overrides(
    geom_hdf,
    infil_df,
    region_name="Main Channel",
    hecras_version="7.0",
)
```

The setter uses HEC-RAS's public `GetParameterTable` /
`SetParameterTable` surface and verifies that the geometry-wide Base Overrides,
other region tables, names, and polygons remain unchanged. Regions containing
holes fail closed because HEC-RAS 6.0–7.0.1 loses interior-ring topology in
the native parameter-resampling conversion; use explicit non-overlapping,
hole-free polygons instead.

### Infiltration Sidecar

The map and parameter readers accept an explicit sidecar path or resolve the
first configured infiltration sidecar from an initialized project:

```python
raster_map = HdfInfiltration.get_infiltration_map(ras_object=ras)
parameters = HdfInfiltration.get_infiltration_parameters(
    mukey="Mixed Forest : B",  # a Variables Name of the layer
    ras_object=ras,
)
# e.g. {'Curve Number': 60.0, 'Abstraction Ratio': 0.2,
#       'Minimum Infiltration Rate': 0.12} for an SCS layer
```

The parameters are the layer's `Variables` row for that class, keyed by the
HEC-RAS names of the layer's method. Layers built from a soils layer only key
classes by soil class (for example a mukey); layers built from land cover and
soils key them as `"<land cover> : <soil>"`, and a bare soil class raises
`ValueError` there.

The implicit lookup checks `rasmap_status` and `rasmap_field_errors`. It raises
`ValueError` with map/path context when the map is absent or failed, the target
field could not be extracted, or no matching layer is configured. A valid
sibling path remains usable after another declaration fails. Supplying the HDF
path explicitly bypasses the project lookup.

The four raster-statistics helpers use the same resolver but retain their
legacy recovery contract: a lookup problem is logged and returned as an empty
DataFrame. This applies to `get_soils_raster_stats()`,
`get_soil_raster_stats()`, `get_infiltration_stats()`, and
`get_landcover_raster_stats()`.

Edit a sidecar explicitly when the geometry has no active Base Overrides:

```python
summary = ras.rasmap_df.iloc[0]
if summary["rasmap_status"] not in {"parsed", "parsed_with_errors"}:
    raise ValueError(
        f"Cannot select infiltration sidecar: {summary['rasmap_status']} - "
        f"{summary['rasmap_error']}"
    )
infiltration_paths = summary["infiltration_hdf_path"]
if not infiltration_paths:
    raise ValueError("No infiltration layer is configured in RASMapper")
infiltration_path = infiltration_paths[0]
sidecar_df = HdfInfiltration.get_infiltration_layer_data(infiltration_path)

updated_sidecar = HdfInfiltration.scale_infiltration_sidecar_parameters(
    infiltration_path,
    sidecar_df,
    {"Curve Number": 1.02},
    geometry_hdf_path=geom_hdf,
    hecras_version="7.0",
)
```

`scale_infiltration_data()` is intentionally fail-closed because its
historical argument did not distinguish these two HDF types. Use one of the
explicit methods above.

### Infiltration Calibration Workflow

```python
from ras_commander import (
    GeomPreprocessor, HdfInfiltration, RasCmdr, RasCurrency, RasPlan, ras
)

geom_hdf = RasCurrency.get_geom_hdf_path("01", ras)
infil_df = HdfInfiltration.get_infiltration_baseoverrides(geom_hdf)

updated_df = HdfInfiltration.scale_infiltration_base_overrides(
    geom_hdf,
    infil_df,
    {"Curve Number": 1.03},
    hecras_version="7.0",
)

# Delete only the .c## cache; never selectively delete geometry-HDF datasets.
GeomPreprocessor.clear_geompre_files(RasPlan.get_plan_path("01"))

RasCmdr.compute_plan("01", dest_folder="calibration_infil_run1")
```

### Common Infiltration Parameters

**Green-Ampt Method:**

- `Hydraulic Conductivity` - Rate of water movement through soil
- `Suction Head` - Soil capillary suction
- `Initial Moisture Deficit` - Initial soil moisture deficit

**SCS Curve Number Method:**

- `Curve Number` - Composite CN based on soil type and land use
- `Initial Abstraction Ratio` - Ia/S ratio (typically 0.2)

## Complete Spatial Data Workflow Example

This example demonstrates a complete workflow combining terrain, Manning's n, and infiltration adjustments:

```python
from ras_commander import (
    GeomLandCover, GeomPreprocessor, HdfInfiltration, RasCmdr,
    RasCurrency, RasMap, RasPlan, init_ras_project, ras
)

# 1. Initialize project
init_ras_project(r"C:\Projects\FloodModel", "7.0")

# 2. Check available spatial data
print("Available terrains:", RasMap.get_terrain_names(RasMap.get_rasmap_path()))
print("Rasmap data:\n", ras.rasmap_df)

# 3. Calibration: Adjust Manning's n
geom_path = RasPlan.get_geom_path("01")
mannings_df = GeomLandCover.get_base_mannings_n(geom_path)

# Increase forest roughness
mannings_df.loc[
    mannings_df['Land Cover Class'] == 'Forest',
    'Base Manning\'s n Value'
] = 0.18

GeomLandCover.set_base_mannings_n(geom_path, mannings_df)

# 4. Calibration: Adjust infiltration
geom_hdf = RasCurrency.get_geom_hdf_path("01", ras)
infil_df = HdfInfiltration.get_infiltration_baseoverrides(geom_hdf)

scale_factors = {
    'Curve Number': 1.02,
    'Minimum Infiltration Rate': 0.85,
}
HdfInfiltration.scale_infiltration_base_overrides(
    geom_hdf,
    infil_df,
    scale_factors,
    hecras_version="7.0",
)

# 5. Clear preprocessor and run
GeomPreprocessor.clear_geompre_files(RasPlan.get_plan_path("01"))
RasCmdr.compute_plan("01", dest_folder="calibrated_run")

# 6. Generate result maps
RasMap.postprocess_stored_maps(
    plan_number="01",
    specify_terrain="Terrain50",
    layers=["Depth (Max)", "WSEL (Max)", "Velocity (Max)"]
)

print("Calibration run complete with updated spatial parameters!")
```

## Best Practices

### Always Clear Geometry Preprocessor

!!! warning "Critical for Geometry Changes"
    Whenever you modify geometry-related data (Manning's n, cross sections, structures, etc.), always call:
    ```python
    GeomPreprocessor.clear_geompre_files()
    ```
    This ensures HEC-RAS rebuilds the geometry from your modified files rather than using cached preprocessed data.

### Version Control Spatial Data

When calibrating models:

1. Keep original spatial datasets backed up
2. Use `dest_folder` parameter to create separate run directories
3. Document scaling factors and modifications in your scripts
4. Track which parameters changed between calibration iterations

### Verify Changes Before Running

```python
# Good practice: Verify changes before running expensive simulations
mannings_df = GeomLandCover.get_base_mannings_n(geom_path)
print("Manning's n summary:")
print(mannings_df['Base Manning\'s n Value'].describe())

# Check for unrealistic values
if (mannings_df['Base Manning\'s n Value'] > 0.5).any():
    print("Warning: Some Manning's n values exceed 0.5!")
```

### Use Descriptive Folder Names

```python
# Good: Descriptive folder names for calibration runs
RasCmdr.compute_plan("01", dest_folder="n_increased_20pct_infil_decreased_15pct")

# Bad: Generic folder names
RasCmdr.compute_plan("01", dest_folder="run1")
```

## Troubleshooting

### Maps Not Generating

If `postprocess_stored_maps()` fails:

1. Verify the simulation completed successfully
2. Check that the HDF file exists (`MyModel.p01.hdf`)
3. Ensure terrain name matches exactly (case-sensitive)
4. Confirm RASMapper file is not corrupted

### Manning's n Changes Not Applied

If Manning's n modifications don't affect results:

1. **Most common:** Forgot to call `GeomPreprocessor.clear_geompre_files()`
2. Check that you're modifying the correct geometry file
3. Verify the plan references the geometry file you modified
4. Ensure no errors in `set_mannings_baseoverrides()`

### Infiltration Changes Not Applied

If infiltration modifications don't affect results:

1. Call `GeomPreprocessor.clear_geompre_files()` after infiltration changes
2. Verify the infiltration HDF path is correct
3. Check that your plan uses infiltration (2D unsteady flow)
4. Ensure infiltration is enabled in the unsteady flow file

## Related Topics

- [Geometry Operations](geometry-operations.md) - Modifying cross sections, structures, and connections
- [HDF Data Extraction](hdf-data-extraction.md) - Reading simulation results from HDF files
- [Plan Execution](plan-execution.md) - Running simulations and parallel execution
- [Workflows & Patterns](workflows-and-patterns.md) - Common workflow patterns including calibration

## Additional Resources

- HEC-RAS Mapper User's Manual - Understanding RASMapper data structures
- HEC-RAS 2D Modeling User's Manual - Manning's n and infiltration guidance
- RAS Commander API Reference - Complete method documentation
