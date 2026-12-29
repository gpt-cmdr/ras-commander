# Geometry Modules

Classes for parsing and modifying HEC-RAS geometry files.

## Removing a Manning's n calibration region

`GeomLandCover.remove_mannings_region(geom_file, region_name)` deletes one
`LCMann Region Name=` block from a `.g##` file: the name record, its
`LCMann Region Table=` override rows and its `LCMann Region Polygon=` block.
Other regions, the base `LCMann Table` and all other records keep their exact
bytes and line endings. The `LCMann Region Time=` stamp is set to the current
time, as the other region setters do. A missing or duplicated region name raises
`ValueError`, and `create_backup=True` (the default) writes a `.bak` copy first.

```python
from ras_commander import GeomLandCover, RasMap

GeomLandCover.remove_mannings_region("study.g01", "Calibration Area")
RasMap.recompute_property_tables("study.prj", "study.g01", hecras_version="7.0")
```

The edit changes only the text geometry. The compiled `.g##.hdf` keeps the old
region polygon and calibration row until HEC-RAS preprocesses the geometry
again, so rebuild it before computing. Then confirm the region is gone with
`HdfLandCover.get_mannings_region_polygons()` and
`HdfLandCover.get_mannings_calibration_table()`.

## Clearing a percent-impervious association

Use [`RasMap.clear_geometry_percent_impervious()`](rasmapper/index.md#ras_commander.RasMap.RasMap.clear_geometry_percent_impervious)
on an independent copy of a compiled geometry HDF. RAS Mapper stores the
percent-impervious and Manning's n associations separately, even when both
refer to the same land-cover layer. See the [HEC-RAS 7.0 2D User's Manual](https://www.hec.usace.army.mil/confluence/rasdocs/r2dum/7.0/developing-a-terrain-model-and-geospatial-layers/creating-land-cover-mannings-n-values-and-impervious-layers).

```python
from ras_commander import RasMap

geometry = "Child.g09.hdf"
RasMap.clear_geometry_infiltration(geometry)
cleared = RasMap.clear_geometry_percent_impervious(geometry)
print(cleared["before"])
```

`RasMap.set_geometry_association(..., percent_impervious_hdf_path=...)` sets
the same association; after the clear, `get_geometry_association()` reports no
`percent_impervious_hdf_path`.
The return value lists the removed attributes by HDF group in `before`.
An empty `after` confirms that the percent-impervious association was cleared.
The existing property tables still contain values from the previous associations.
Rebuild the native property tables before using the edited geometry.

## Native property tables and regional mapping recovery

Use `RasMap.recompute_property_tables(project, geometry, hecras_version="6.6")`
on a disposable model copy. For modern HEC-RAS versions, the computation runs
in a separate Python process launched with `-I` to ignore `PYTHONPATH` and
user-site startup hooks. It rejects preloaded foreign HDF5 DLLs, loads the
selected installation's `bin64` DLLs by absolute path, and checks their module
handles and filenames. A native object probe verifies that managed HDF calls
share reference-count changes with that exact DLL; version and thread-safety
checks also run before computation. Installation, geometry, and recovery-source
paths become absolute in the caller before the worker changes directories;
mapped drive letters are preserved.
The call raises on a native process failure (it has no time limit), then
checks the existing complete-geometry and nonempty table-pair postconditions.
It preserves the geometry's source CRS and units and does not establish
hydraulic acceptance. The HEC-RAS 5.x route is unchanged.
The isolated worker requires Windows Python, either on Windows or under Wine,
and the `mesh` extra (`pythonnet>=3.0.5`). Native run qualification here covers
HEC-RAS 6.6; other modern releases require their own qualification.

A compiled child with regional roughness polygons but no calibration table
can fail in the native land-cover resampler. Recover a missing regional
mapping from a same-source geometry whose native region attributes and polygon
datasets are byte-identical:

```python
from ras_commander import GeomLandCover, RasMap

recovery = GeomLandCover.restore_mannings_region_mappings(
    "reference.g02.hdf", "child.g02.hdf", hecras_version="6.6"
)
RasMap.recompute_property_tables("study.prj", "child.g02", hecras_version="6.6")
```

The recovery is qualified with HEC-RAS 6.6. The caller must use geometries from
the same source CRS and unit system; the method performs no coordinate or unit
conversion. It refuses an existing target calibration table, changed region
identities, duplicate class names, or finite base-table overrides.
The method accepts only float32 numeric calibration columns. HEC-RAS
writes the original regional mappings through its native mapping methods;
the method verifies class names and float32 value bytes afterward. Native
string storage widths may differ, so the returned source/target table hashes
need not match. The receipt dictionary records those hashes, the backup path,
class count, identity checks, and `recompute_required=True`.
Native writing may also resize region-name storage and add an empty `2D Area
Name` attribute. Existing attribute values and all polygon datasets must
remain unchanged; other attribute additions fail verification and roll back.
Postwrite verification also preserves `Complete Geometry`, permits only the
new calibration dataset, and compares every unrelated dataset with the backup.

The source remains read-only. The target is backed up and restored if recovery
fails. No cell or face hydraulic dataset is copied, and recovery does not mark
an incomplete geometry complete. Run native geometry/property computation and
normal QA before accepting the child. These operations do not repair a changed
mesh or establish equivalence between full and cropped terrains.

## Unified Cross-Section Points

`RasCrossSections.get_points(project, geometry)` exports the same stable point
schema from a plain-text `.g##` geometry or compiled `.g##.hdf`. Pass a
`RasPrj`, project folder, or `.prj` file for `project`; pass a geometry number,
title, text path, or HDF path for `geometry`. `source="auto"` prefers an
available HDF for project geometry selectors, while an explicit source path
keeps its source type.

```python
from ras_commander import RasCrossSections

points = RasCrossSections.get_points("Muncie.prj", "01")
points.to_csv("muncie-xs-points.csv", index=False)
```

The frame includes model/geometry/reach/XS identifiers; exact river, reach, and
river-station strings; native and station order; cut-line relative distance;
XYZ; Manning's n and bank fields; horizontal CRS/units; vertical units/datum;
`vertical_units_source`; and source/extraction provenance. Native elevations are preserved by default.
A vertical datum is never inferred from a horizontal CRS or a model centroid.
When the source does not store a datum, pass `vertical_datum=` explicitly;
`vertical_units=` is the highest-priority override, followed by the full
project's text `.prj` marker. A direct `HdfXsec.get_xs_coords()` call uses only
genuinely explicit HDF vertical-unit metadata and does not infer units from
generic HDF unit-system flags. The source column reports `explicit`,
`project_text`, `geometry_hdf_explicit`, or `unknown`.

The identifiers are deterministic within one export; collection-wide model
identity remains the responsibility of the consuming catalog. Prefer Parquet
for large exports because the complete transform-provenance JSON is repeated
per point and can make CSV files unnecessarily large.

Vertical conversion is opt-in through `VerticalTransform`. Use either an exact
PROJ pipeline or explicit source and target 3D/compound CRSs. The operation is
run against every point's own X/Y/Z coordinate, and the requested operation,
resolved PROJ definition, datum/unit labels, and PROJ/pyproj versions are
stored in `vertical_transform_provenance` and `DataFrame.attrs`.

```python
from ras_commander import RasCrossSections, VerticalTransform

transform = VerticalTransform(
    source_vertical_datum="NAVD88",
    target_vertical_datum="Local project datum",
    source_vertical_units="ft",
    target_vertical_units="ft",
    pipeline="+proj=pipeline +step +proj=affine +zoff=1.25",
)

adjusted = RasCrossSections.get_points(
    "Muncie.prj",
    "01",
    vertical_datum="NAVD88",
    vertical_transform=transform,
)
```

An affine offset is shown only to make the explicit operation easy to inspect.
For geodetic vertical transformations, use the project-approved PROJ pipeline
or full compound CRS definitions and confirm required grid files are installed.

## RAS Mapper Reach-Length QA

`RasGeometryCompute.assess_flow_path_policy()` determines whether a joined 1D
reach may safely regenerate its overbank flow paths. It copies the whole project,
forces RAS Mapper to regenerate flow paths on the copy, recomputes LOB/channel/ROB
reach lengths, and compares them with the stored values. The source project is
never modified.

```python
from ras_commander import RasGeometryCompute

policy = RasGeometryCompute.assess_flow_path_policy(
    "JoinedModel.g01.hdf",
    tolerance_fraction=0.01,
)

print(policy.recommended_policy)
display(policy.reach_metrics_df)
display(policy.xs_metrics_df)
```

The recommendation is `regenerate_and_recompute` only when every usable LOB and
ROB interval reproduces its stored length within 1%. Otherwise it is
`preserve_and_recompute_only_at_join_boundary`. The preserve policy is also selected
when no source flow paths span a reach but its stored overbank lengths differ
from the channel lengths. This prevents an automatically generated path from
silently replacing evidence of intentionally different overbank routing.

For a provisional joined reach, pass the two cross sections adjacent to the
join. The method returns exactly one regenerated left and right segment clipped
between those cut lines. Save the review evidence directly as GeoParquet when
desired:

```python
policy = RasGeometryCompute.assess_flow_path_policy(
    "JoinedModel.g01.hdf",
    join_upstream_xs=("Walnut", "Main", "5304.8"),
    join_downstream_xs=("Walnut", "Main", "4884.4"),
    review_segments_path="working/walnut_join_flow_paths.parquet",
)

display(policy.join_segments_gdf[["side", "length", "geometry"]])
```

Join selectors may use the full-precision restationed values returned by
`RasBreakout1D.assemble_network_edge().seams_gdf`. Compiled geometry HDF files
can store those values at a shorter displayed precision; the selector accepts a
unique match within one unit of that displayed precision and still fails closed
when more than one cross section could match.

The clipped segment lengths supply only the new join interval's LOB/ROB values;
the remaining stored source lengths stay unchanged under the preserve policy.
The returned geometries should be retained for visual review.

`audit_main_channel_lengths()` is the independent, read-only informative QA
check. It accepts either a plain-text `.g##` geometry or a compiled `.g##.hdf`,
measures the distance between adjacent cross-section intersections along the
river centerline, and compares that distance with the stored channel reach
length. It flags non-terminal intervals outside the supplied relative tolerance
or with an invalid centerline intersection.

```python
channel_audit = RasGeometryCompute.audit_main_channel_lengths(
    "WALNUT 0229.g01",
    tolerance_fraction=0.01,
)
display(channel_audit[channel_audit["main_channel_flagged"]])
```

These APIs follow HEC's documented distinction: channel length comes from the
river line, while LOB/ROB lengths come from flow paths. Automatically generated
flow paths are review starting points rather than reconstructions of engineering
judgment. See the official HEC-RAS Mapper pages for
[Cross Sections](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/latest/geometry-data/cross-sections)
[Rivers](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/latest/geometry-data/rivers),
[River Station Markers](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/latest/geometry-data/river-station-markers),
and [Flow Path Lines](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/latest/geometry-data/flow-path-lines).

## GeomProjection

Model geometry reprojection helpers for copied HEC-RAS projects and plain-text
geometry files.

### Methods

- `reproject_model_geometry(project_path, source_crs, destination_crs, dest_folder=None, ...)` - Copy a project folder, transform authored `.g##` model geometry coordinates, write a destination ESRI projection file, update copied `.rasmap` `RASProjectionFilename` references, and return terrain / compiled-geometry rebuild requirements.
- `reproject_geometry(geom_file, source_crs, destination_crs, output_geom=None, ...)` - Transform one plain-text `.g##` file. By default writes a sibling copied geometry named `*_reprojected.g##`.

Both methods accept CRS inputs supported by `pyproj.CRS.from_user_input()`,
plus ESRI `.prj` file paths or WKT text. Datum shifts are rejected by default
because HEC-RAS project reprojection cannot reproduce geodetic datum
transformations. Set `allow_datum_shift=True` only after a project-specific
engineering review.

`reproject_model_geometry()` always works on a copied project folder. The
destination cannot be the source project folder or a child of it, even with
`overwrite=True`.

```python
from ras_commander import GeomProjection

report = GeomProjection.reproject_model_geometry(
    project_path="Muncie.prj",
    source_crs="EPSG:5070",
    destination_crs="EPSG:26915",
    dest_folder="Muncie_reprojected",
)

print(report["projection_file"])
print(report["terrain_requirements"])
```

The reprojection writer transforms authored text geometry such as river reach
XY lines, cross-section GIS cut lines, storage-area and 2D perimeters, 2D seed
points, breaklines, SA/2D connection lines, BC lines, reference lines, and IC
point positions. It intentionally does **not** transform station/elevation
tables, bank stations, compiled `.g##.hdf` geometry, refinement-region HDF
datasets, terrain HDF/raster pixels, land-cover rasters, infiltration rasters,
or sediment bed-material rasters. The returned report identifies compiled
geometry preprocessing requirements, refinement-region HDF integrity findings,
and terrain layers whose CRS no longer matches the destination project CRS.

Use existing CRS inspection and validation APIs with the returned report:

- `RasPrj.refresh_project_crs()` to refresh the active project's inferred CRS.
- `RasMap.parse_rasmap()` to inspect `.rasmap` projection and terrain paths.
- `RasMapValidation.check_layer_crs()` to validate GIS/raster layers against an expected EPSG code.
- `HdfBase.get_projection()` to inspect HDF or rasmap-associated projection metadata.

## RasGeometry

Comprehensive 1D geometry parsing and modification.

### Cross Section Methods

- `get_cross_sections(geom)` - List all cross sections
- `build_cross_section(input_spec=None, **kwargs)` - Build a complete Type 1 cross-section geometry entry from station/elevation, terrain, adjacent XS, bank, Manning's n, and reach-length inputs
- `get_station_elevation(geom, river, reach, station)` - Get station-elevation pairs
- `set_station_elevation(geom, river, reach, station, sta_elev)` - Modify station-elevation
- `get_mannings_n(geom, river, reach, station)` - Get Manning's n values
- `get_bank_stations(geom, river, reach, station)` - Get bank station locations

### Cross Section Builder

`GeomCrossSection.build_cross_section()` returns a `CrossSectionBuildResult`
with resolved station/elevation, bank stations, Manning's n breakpoints, reach
lengths, fallback messages, and formatted `.g##` geometry lines. The method
accepts either keyword arguments or a `CrossSectionBuildInput` dataclass.

```python
from ras_commander import (
    CrossSectionBankStations,
    CrossSectionManningsN,
    CrossSectionReachLengths,
    GeomCrossSection,
)

result = GeomCrossSection.build_cross_section(
    river="Example River",
    reach="Main",
    rs="1000",
    terrain_profile=terrain_df,  # columns: station/elevation or Station/Elevation
    cut_line=[(0.0, 0.0), (500.0, 0.0)],
    river_centerline=[(250.0, -50.0), (250.0, 50.0)],
)

entry_text = result.text
```

Fallback behavior is intentionally visible. Every fallback logs at `ERROR`
level with `river|reach|RS` and also appears in `result.fallback_messages`.
The builder always writes required `Bank Sta=`, `#Sta/Elev=`, and `#Mann=`
records when enough station/elevation data can be resolved.

Resolution order:

- Station/elevation: explicit `station_elevation`, terrain profile or
  `RasTerrainMod.get_terrain_profile()`, then adjacent XS interpolation.
- Bank stations: explicit station/elevation, explicit stations with terrain
  elevations, river-centerline intersection with default 20-unit main-channel
  width, then profile-interpolated bank elevations when terrain is unavailable.
- Manning's n: controlled by `mannings_strategy`. `auto` prefers land cover,
  neighboring XS interpolation, user values, then defaults (`MC=0.06`,
  `LOB=ROB=0.08`). Strategies `landcover`, `neighbor`, `user`, and `default`
  make a source preferred.
- Point count: station/elevation output is capped at 500 points using a
  Douglas-Peucker-style reducer that preserves endpoints, banks, the thalweg,
  and major slope breaks.

Fully specified inputs avoid fallbacks:

```python
result = GeomCrossSection.build_cross_section(
    river="Example River",
    reach="Main",
    rs="1000",
    station_elevation=survey_df,
    bank_stations=CrossSectionBankStations(120.0, 180.0, 534.2, 533.8),
    mannings_n=CrossSectionManningsN(lob=0.08, channel=0.05, rob=0.08),
    reach_lengths=CrossSectionReachLengths(left=400.0, channel=390.0, right=410.0),
)
assert result.fallback_messages == []
```

### Storage Area Methods

- `get_storage_areas(geom)` - List storage areas
- `get_storage_elevation_volume(geom, name)` - Get elevation-volume curve

### Lateral Structure Methods

- `get_lateral_structures(geom)` - List lateral structures
- `get_lateral_weir_profile(geom, name)` - Get weir profile

### Connection Methods

- `get_connections(geom)` - List SA/2D connections
- `get_connection_weir_profile(geom, name)` - Get connection weir profile
- `get_connection_gates(geom, name)` - Get gate data

## RasGeometryUtils

Parsing utilities for HEC-RAS geometry files.

### Methods

- `parse_fixed_width(line, width=8)` - Parse fixed-width formatted line
- `parse_count_line(line)` - Parse count header line
- `interpolate_bank_station(sta_elev, bank)` - Interpolate bank station elevation

## GeomReferenceFeatures

Reference line and reference point helpers for 2D calibration and native
reference-line output.

### Reference Line Methods

- `add_reference_lines(geom_file, lines, storage_area)` - Insert manually
  supplied reference lines into a `.g##` file
- `replace_reference_lines(geom_file, storage_area, reference_lines, *, expected_existing_names=..., create_backup=True)` - Atomically replace or remove one existing 2D area's complete reference-line collection while preserving other areas; returns the backup path, or `None` when backups are disabled
- `generate_reference_lines_from_longitudinal_line(...)` - Generate
  transverse reference-line dictionaries at regular station intervals along a
  named longitudinal line
- `add_reference_lines_from_longitudinal_line(...)` - Generate and write
  transverse reference lines through the existing `.g##` writer
- `get_reference_lines(geom_file)` - Read reference lines from a `.g##` file

### Automated Reference Lines

```python
from ras_commander import GeomReferenceFeatures

reference_lines = GeomReferenceFeatures.generate_reference_lines_from_longitudinal_line(
    centerlines_gdf,
    longitudinal_line_name="Main River",
    spacing=500.0,
    line_length=1500.0,
    name_template="MainRiver_{station_int}",
)

GeomReferenceFeatures.add_reference_lines(
    "MyModel.g01",
    reference_lines,
    storage_area="Perimeter 1",
)
```

For result-guided orientation, pass `orientation="velocity"` or
`orientation="depth_velocity"` with `orientation_plan_hdf`. Generated lines fall
back to normal-to-line orientation unless `orientation_fallback="raise"` is set.

## GeomMesh

See [Meshing: Generation, Diagnostics and Repair](meshing.md) for the complete
method reference, runtime matrix, diagnostics, and repair evidence.

<a id="domain-and-mesh-methods"></a>
<a id="hec-ras-version-support-for-headless-mesh-generation"></a>
<a id="hec-ras-refinement-region-caveats"></a>
<a id="refinement-region-methods"></a>

The [repair contract](meshing.md#repair-persistence-and-failure-contract),
[version support](meshing.md#hec-ras-version-support-for-headless-mesh-generation),
and [refinement caveats](meshing.md#hec-ras-refinement-region-caveats) retain the
existing qualification and failure limits.

## Structure APIs

Inline structures are exposed through the public `GeomInlineWeir`,
`GeomBridge`, and `GeomCulvert` classes. There is no public `RasStruct` class.

### Inline Weir Methods

- `GeomInlineWeir.get_weirs(geom, river=None, reach=None)` - List inline weirs
- `GeomInlineWeir.get_profile(geom, river, reach, station)` - Get weir profile
- `GeomInlineWeir.get_gates(geom, river, reach, station)` - Get gate data
- `GeomInlineWeir.delete_inline_structures(geom, river, reach, stations)` -
  Remove Type 5 inline structure nodes (weir, gates, culverts) at exact station
  strings in one reach. It raises before writing when a block contains a record
  outside inline-structure grammar, or when an unsteady flow record (for example
  a gate-opening boundary condition) or a non-breach plan record used with this
  geometry names a removed station. After the geometry write, it removes plan
  breach blocks at those stations and leaves a unique `.bak` of each edited
  plan. `Initial RRR Elev=` records name a cross section and are not edited.
  The geometry is rewritten with CRLF line endings, so an LF or mixed-ending
  file comes back as CRLF; plan files keep every byte outside the removed
  blocks.

### Bridge Methods

- `GeomBridge.get_bridges(geom)` - List bridges
- `GeomBridge.get_deck(geom, river, reach, station)` - Get deck profile
- `GeomBridge.get_piers(geom, river, reach, station)` - Get pier data
- `GeomBridge.get_abutment(geom, river, reach, station)` - Get abutment data
- `GeomBridge.get_approach_sections(geom, river, reach, station)` - Get approach sections
- `GeomBridge.get_coefficients(geom, river, reach, station)` - Get coefficients
- `GeomBridge.get_hydraulic_methods(geom, river, reach, station)` - Get bridge low-flow/high-flow method selections from `Bridge Culvert-`, `Deck Dist Width WeirC`, `BR Coef=`, and `WSPro=` records
- `GeomBridge.set_hydraulic_methods(geom, river, reach, station, low_flow_method=..., high_flow_method=..., weir_coefficient=..., wspro=...)` - Set bridge modeling approach method selections, related coefficients, and named WSPRO inputs
- `GeomBridge.get_htab(geom, river, reach, station)` - Get HTAB settings

Accepted `low_flow_method` values are `highest_energy`, `energy`, `yarnell`, `wspro`, and `momentum`. They are stored in `BR Coef=` field 11 as 0, 1, 2, 3, and 6. HEC-RAS 7.0.2 computes momentum only for code 6, and code 0 keeps the highest energy answer among the computed methods. `highest_energy` therefore needs at least one enabled method; `set_hydraulic_methods()` raises `ValueError` when all are disabled, because HEC-RAS stops with a data error. `get_hydraulic_methods()` decodes with the same table; any other code returns `low_flow_method=None`, keeps the integer in `low_flow_method_code`, and is preserved when other fields are written.
Accepted `high_flow_method` values are `energy` and `pressure_weir`.
Optional compute flags are `use_energy`, `use_momentum`, `use_yarnell`, and `use_wspro`.
Optional coefficient fields include `momentum_cd`, `yarnell_k`, `pressure_flow_submerged_inlet_cd`, `pressure_flow_submerged_inlet_outlet_cd`, and positive `weir_coefficient`.
Optional `wspro` is a dictionary of named WSPRO inputs, using the keys that `get_hydraulic_methods()` returns under `wspro`; it is merged into the opening's existing `WSPro=` record.
Unsupported combinations, such as disabling the selected low-flow method, raise `ValueError`. HEC-RAS checks the inputs of every computed low-flow method, so the setter applies these checks when a call selects or enables a method:

- Momentum requires `momentum_cd`, and Yarnell requires `yarnell_k`, from the call or the existing record.
- WSPRO requires the left and right embankment top elevations, the left and right abutment toe elevations, the embankment top width (`bridge_opening_width`), and an abutment type from 1 to 4.
- WSPRO abutment type 3 also requires `abutment_slope`. Angular wing walls require length (`wing_wall_width`) and angle; rounded wing walls require length and radius. Straight guide banks require length, offset, and skew (`guide_bank_angle`); elliptical guide banks require length and offset.

The refusal names each missing input. The checks follow the WSPRO data description in the HEC-RAS 6.1 User's Manual ([Entering and Editing Bridge Data](https://www.hec.usace.army.mil/confluence/rasdocs/rasum/6.1/entering-and-editing-geometric-data/bridges-and-culverts/entering-and-editing-bridge-data)) and the data errors that HEC-RAS 7.0.2 geometry preprocessing reported for the Bridge Hydraulics example. No WSPRO value is defaulted, because the inputs describe the physical bridge. `validate=False` skips the checks.

### Culvert Methods

- `GeomCulvert.get_culverts(geom, river, reach, station)` - Get all culverts at a bridge/culvert structure
- `GeomCulvert.get_all(geom, river=None, reach=None)` - Get all culverts in a geometry file
- `GeomCulvert.set_culverts(geom, river, reach, station, culverts)` - Replace culvert records at an existing bridge/culvert structure
- `GeomCulvert.set_culvert(geom, river, reach, station, culvert=None, culvert_index=None, culvert_name=None, **kwargs)` - Update one culvert by index/name or append a new one
- `GeomCulvert.get_adjacent_cross_sections(geom, river, reach, station)` - Find the nearest upstream and downstream cross sections around a structure
- `GeomCulvert.set_adjacent_ineffective_flow(geom, river, reach, station, upstream_ineffective=None, downstream_ineffective=None, ...)` - Coordinate ineffective-flow writes on adjacent cross sections

`set_culverts()` accepts a DataFrame, list of dictionaries, or one dictionary. Shape can be supplied as `Shape` code or `ShapeName` for any taxonomy-backed HEC-RAS culvert shape: Circular, Box, Pipe Arch, Ellipse, Arch, Semi-Circle, Low Profile Arch, High Profile Arch, or Con Span. Required fields are validated against `culvert_taxonomy.json`, including shape-specific dimensions, positive/nonnegative numeric ranges, `Chart #`/`Scale#` combinations, a maximum of 10 culvert groups per crossing, and a maximum of 25 identical barrels per group. HEC-RAS `Chart #` and `Scale#` are the `ChartID` and `ScaleID` fields (RASMapper's names). `InletType` and `OutletType` are deprecated aliases: `get_culverts()` still returns them as duplicate columns, and authoring with only those names raises a `DeprecationWarning`. Single-barrel records require `UpstreamStation` and `DownstreamStation`. Multi-barrel records require `NumBarrels` and matching `BarrelStations` pairs.

```python
from ras_commander.geom.GeomCulvert import GeomCulvert

GeomCulvert.set_culverts(
    "model.g01",
    "River",
    "Reach",
    "1000",
    [
        {
            "ShapeName": "Circular",
            "Span": 6,
            "Length": 50,
            "ManningsN": 0.013,
            "EntranceLoss": 0.5,
            "ExitLoss": 1.0,
            "ChartID": 1,
            "ScaleID": 1,
            "UpstreamInvert": 25.1,
            "UpstreamStation": 996,
            "DownstreamInvert": 25.0,
            "DownstreamStation": 996,
            "CulvertName": "Culvert #1",
        },
        {
            "ShapeName": "Pipe Arch",
            "Span": 7,
            "Rise": 5,
            "Length": 48,
            "ManningsN": 0.024,
            "EntranceLoss": 0.4,
            "ExitLoss": 1.0,
            "ChartID": 34,
            "ScaleID": 1,
            "UpstreamInvert": 26.2,
            "UpstreamStation": 1000,
            "DownstreamInvert": 25.8,
            "DownstreamStation": 1000,
            "CulvertName": "Pipe Arch",
        },
        {
            "ShapeName": "Box",
            "Span": 4,
            "Rise": 4,
            "Length": 55,
            "ManningsN": 0.015,
            "EntranceLoss": 0.3,
            "ExitLoss": 1.0,
            "ChartID": 8,
            "ScaleID": 1,
            "UpstreamInvert": 27.5,
            "DownstreamInvert": 27.0,
            "NumBarrels": 2,
            "BarrelStations": [(980, 980), (1020, 1020)],
            "CulvertName": "Twin Box",
        },
    ],
)
```

## GeomCrossSection

Cross-section authoring and blocked-obstruction management.

### Cross Section Builder

- `build_cross_section(input_spec=None, **kwargs)` - Build complete cross-section geometry entry from terrain, survey, or adjacent XS data
- `get_blocked_obstructions(geom_file, river, reach, rs)` - Read blocked obstructions for a cross section
- `set_blocked_obstructions(geom_file, river, reach, rs, obstructions)` - Write blocked obstructions

See the [Cross Section Builder](#cross-section-builder) section above for resolution order and fallback behavior.

### Vertical faces

`set_station_elevation()` accepts two consecutive points at the same station,
which is how HEC-RAS represents a vertical face such as a wall or a vertical
channel bank. The two points are written in the order given, so the order
defines whether the face rises or falls. Stations must otherwise be
non-decreasing in the order supplied: a decreasing station, or a third point at
one station, raises `ValueError` before the file changes. When a bank station
snaps to a vertical face, both points move with it.

```python
from ras_commander import GeomCrossSection

sta_elev = GeomCrossSection.get_station_elevation(geom, river, reach, rs)
# Wall at the left bank: 3 ft vertical drop into the channel.
left_bank, _ = GeomCrossSection.get_bank_stations(geom, river, reach, rs)
i = sta_elev.index[sta_elev["Station"] == left_bank][0]
top = {"Station": left_bank, "Elevation": sta_elev.loc[i, "Elevation"] + 3.0}
walled = pd.concat(
    [sta_elev.iloc[:i], pd.DataFrame([top]), sta_elev.iloc[i:]], ignore_index=True
)
GeomCrossSection.set_station_elevation(geom, river, reach, rs, walled)
```

### Ineffective flow areas

`get_ineffective_flow()` and `set_ineffective_flow()` read and write the
`#XS Ineff=` record. When a cross section has no record, `set_ineffective_flow()`
creates one in the layout HEC-RAS writes: the header (`#XS Ineff= 2 , 0` for
normal mode, `#XS Ineff= 1 ,-1` for blocked mode), 8-character fixed-width
`left right elevation` triplets, and `Permanent Ineff=` with one `T`/`F` per row.
The record goes directly after the `#Mann=` data (after `Levee=` when present)
and before `Bank Sta=`. Values use the shortest text that fits each field
(`210`, `81.9`, `952.5518`).

- Normal mode (`fmt_flag=0`): exactly two rows. Row 0 is the left area, with the
  left activation station in `right_station`; row 1 is the right area, with the
  right activation station in `left_station`. Use NaN for the unbounded outer
  endpoint, and NaN station and elevation for an undefined side.
- Blocked mode (`fmt_flag=-1`): one row per block, with
  `left_station < right_station`, in ascending, non-overlapping order.

```python
blocks = pd.DataFrame({
    "left_station": [0.0, 1190.25],
    "right_station": [412.5, 1700.0],
    "elevation": [952.55, 951.0],
})
GeomCrossSection.set_ineffective_flow(
    geom, "White", "Muncie", "15696.24", blocks,
    fmt_flag=-1, permanent_flags=[False, True],
)
```

## GeomNetwork

Author 1D river network topology: reaches (`River Reach=` blocks with their
centerline and cross sections) and junctions (`Junct Name=` blocks).

### Methods

- `get_junctions(geom_file)` - Read junctions as a DataFrame: `name`,
  `description`, `junction_flags`, `x`, `y`, `text_x`, `text_y`, `upstream`,
  `downstream`, `lengths`, `angles`
- `add_reach(geom_file, river, reach, centerline, cross_sections=None, text_xy=None, reverse_text=False, create_backup=True)` -
  Append a reach after the last existing reach. `centerline` is ordered upstream
  to downstream. `cross_sections` holds `build_cross_section()` results or native
  node blocks (text or lines starting with `Type RM Length L Ch R =`) in
  descending river-station order. A `User Specified Reach Order=` list, when
  present, gains the new reach.
- `add_junction(geom_file, name, upstream, downstream, lengths, angles=None, location=None, text_location=None, description="", junction_flags=(0, 0, -1, 0), create_backup=True)` -
  Connect existing reaches. A junction is a confluence (several upstream
  reaches, one downstream) or a flow split (one upstream, several downstream).
  `lengths` holds one value per reach on the multi-reach side. The default flags
  are those HEC-RAS 6.5 writes for a new energy junction. The first flag is `-1`
  for the momentum method, and the last is `-1` to turn on unsteady junction
  hydraulics.

The text layout matches the HEC-RAS 6.30 and 6.50 example geometries byte for
byte: removing a reach and its junction from `JunctionHydraulics.g02` or
`Manning'snCalibra.g01` and adding them back with these methods reproduces the
original file. Text authoring does not establish hydraulic validity; run
`GeomPreprocessor.run_geometry_preprocessor()` or a plan to confirm that HEC-RAS
accepts the network.

```python
from ras_commander import GeomCrossSection, GeomNetwork

xs = [
    GeomCrossSection.build_cross_section(
        river="Trib", reach="Lower", rs=rs, station_elevation=profile,
        bank_left=40, bank_right=60, n_lob=0.06, n_channel=0.035, n_rob=0.06,
        length_left=200, length_channel=200, length_right=200,
    )
    for rs in ("0.5", "0.3")
]
GeomNetwork.add_reach(geom, "Trib", "Lower", [(0.45, 0.5), (0.40, 0.47)], cross_sections=xs)
GeomNetwork.add_junction(
    geom, "Confluence",
    upstream=[("Main", "Upper"), ("Trib", "Lower")],
    downstream=[("Main", "Lower")],
    lengths=[100, 120],
)
```

## GeomBridge

Bridge geometry authoring (deck profiles, piers, abutments, approach sections).

### Methods

- `get_bridges(geom_file, river=None, reach=None)` - List bridges
- `get_deck(geom_file, river, reach, rs)` - Read bridge deck profile
- `set_deck(geom_file, river, reach, rs, deck_data, ...)` - Write bridge deck profile
- `delete_bridges(geom_file, river, reach, stations)` - Remove Type 3
  bridge/culvert nodes at exact station strings in one reach; the bounding
  cross sections stay. It raises before writing when a block contains a record
  outside bridge/culvert grammar or when any record of a plan or unsteady flow
  file used with this geometry names a removed station. Plan and unsteady files
  are not edited. Returns the geometry backup path. The geometry is rewritten
  with CRLF line endings, so an LF or mixed-ending file comes back as CRLF.

## GeomBcLines

Read and author boundary condition line geometry.

`GeomBcLines.get_bc_lines(geom_file)` reads a plain-text `.g##` file into a
DataFrame with `name`, `storage_area`, `coordinates`, and `coordinate_count`
columns, in file order. Each `coordinates` value is a list of `(x, y)` tuples
in the source coordinate system and units. The reader preserves stored
precision, strips surrounding name padding, and rejects missing headers,
invalid arc counts, truncated or non-finite coordinates, and missing
text-position terminators. A file without BC lines returns an empty frame
with the same columns. The call leaves the file unchanged and requires no
initialized project, geometry HDF, or HEC-RAS installation.
Start, middle, end, and text-position records must be present; their display
position values are ignored. Returned vertices come only from the arc payload.

```python
from ras_commander import GeomBcLines

bc_lines = GeomBcLines.get_bc_lines("child.g01")
outlets = bc_lines.loc[bc_lines["storage_area"] == "Perimeter 1"]
```

Use `HdfBndry.get_bc_lines()` to read compiled geometry HDF lines instead.
The text reader does not establish mesh attachment or boundary forcing.

`replace_bc_lines(geom_file, unsteady_files, *, area_2d, lines, ras_object=None)`
replaces the complete named-area line set and its forcing in one staged
transaction. Pass explicit paths in a disposable cloned project. Each line
specification contains `name`, `coordinates`, and `bc_type`: `Normal Depth`
requires `friction_slope`; `Flow Hydrograph` requires `hydrograph_df` and
`friction_slope`; `Stage Hydrograph` requires `hydrograph_df`. Hydrographs use
`hour` and `value` columns. The supplied forcing applies to every supplied flow
file. An empty `lines` list clears the target area's named perimeter boundaries.

Other areas, 1D boundaries, and area-wide rainfall remain intact. Supply every
associated unsteady file; an initialized clone `ras_object` verifies this set
through project DataFrames and rejects flows shared with other geometries.
Without that context, completeness is the caller's responsibility. The result
is a DataFrame with `geom_file`, `unsteady_file`, `area_2d`, `bc_line`, and
`bc_type`, plus removed names and backup paths in `attrs`.

```python
from ras_commander.geom import GeomBcLines

written = GeomBcLines.replace_bc_lines(
    "child.g01", ["child.u01"], area_2d="Perimeter 1",
    lines=[dict(name="OUTLET", coordinates=[(100, 200), (300, 200)],
                bc_type="Normal Depth", friction_slope=0.001)],
)
```

All inputs are validated and staged before replacement, with backups and
byte-exact rollback on write exceptions. This is exception atomicity across
the supplied files; individual file swaps are atomic. It does not provide
crash-atomic visibility across multiple files. Exclude concurrent readers and
writers. The method does not create the clone or update compiled HDF files.
Run native preprocessing, then inspect `HdfMesh.get_mesh_perimeter_faces()`
before relying on native face attachment. A complete disposable example is
provided in `scripts/validate_perimeter_bc.py`; the companion fleet shell script
targets `fim-hecras-wine:6.6-clb-v8`.

### Methods

- `get_bc_lines(geom_file)` - Read BC line identities and vertices from geometry text
- `add_bc_lines(geom_file, lines, replace_existing=False)` - Add or upsert named geometry lines
- `inspect_bc_line_blocks(geom_file)` - Strict inventory that also reports BC lines with no associated area
- `delete_bc_line(geom_file, name)` - Delete a named geometry line
- `delete_unassigned_bc_lines(geom_file, names, *, source_geometry, expected_geometry_sha256, active_boundary_names)` - Remove unassigned lines from a verified clone; see [Geometry operations](../user-guide/geometry-operations.md#inspect-and-remove-unassigned-boundary-condition-lines)
- `rename_bc_line(geom_file, old_name, new_name)` - Rename a geometry line
- `replace_bc_lines(...)` - Replace all target-area lines and supplied unsteady references
- `set_bc_line_types(geom_file, line_types, *, hecras_dir=None, expected_geometry_sha256=None)` - Persist explicit `Internal`/`External` classifications in a current compiled geometry through native RAS Mapper APIs. Supply exact BC names and types from the authored placement; lines not named keep their current type. The method requires matching text/HDF BC identities and coordinates, retains a sibling HDF backup, and returns before/after hashes and `lines`, one type decision per compiled line (unnamed lines included, unchanged). It uses an isolated process with HEC-RAS's bundled HDF5; it does not edit BC coordinates or forcing. Re-run geometry preprocessing after a type changes to rebuild connectivity.

Matching types return with `changed=false`, identical hashes and no backup or
native write. For a real change, native export can omit the compiled `Length`
field and compact identity string storage. The API validates the native row
identities and every other retained value, then preserves the original attribute
schema, metadata and quantities while copying only verified `Type` decisions.
It never invents a missing length. The native receipt must list every compiled
line exactly once with its expected type. Unknown field loss, input changes, an
invalid or incomplete decision receipt, a type change on an unnamed line or type
truncation fail and restore the whole HDF backup.
The additive `attribute_schema_preserved` flag and, after native work,
`native_attribute_fields` list describe this preservation in the existing
`ras-bc-line-types/v1` record. Recompile geometry after an actual type change;
these fields do not establish native product completion or hydraulic acceptance.

## GeomLateral

### Complete SA/2D connection records

Use `GeomLateral.get_connection_data(geom_file)` to read one row per connection.
The existing `get_connections()` metadata interface is unchanged. The complete
reader adds `LineCoordinates`, `CrestProfile`, `TerrainProfile`, `Culverts` and
`Gates` as nested DataFrames; `WeirWidth` and `WeirCoefficient` as model-unit
scalars; `Breach`, `UnknownRecords`, `ParseIssues` and `DefaultsUsed` as lists;
and exact `RawBlock` text. Reference-line and IC-point headers terminate a
connection block; replacing external BC lines preserves those independent
features and the connection inventory. Profiles use `Station`/`Elevation`, coordinates use
`X`/`Y`. Unknown/version-specific records are preserved in raw form, not claimed
to be decoded hydraulic parameters. An absent terrain profile is empty; no
terrain is silently sampled. CRS, elevation units and vertical datum inherit
the source model and are not converted or inferred.

`write_connection_data(geom_file, connections_df, create_backup=True)` replaces
the connection inventory with the supplied complete rows, preserving unrelated
geometry text. Omitted rows are removed deliberately. `RawBlock` is authoritative:
decoded columns are checked against it; use focused setters to edit a physical
field and reread before a lossless write. Duplicate names and inconsistent rows
fail before mutation. Both APIs accept strings or `Path` objects; they operate
on explicit geometry files, with no global project state.

```python
from pathlib import Path
import shutil
from ras_commander import GeomLateral, RasExamples

project = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path="working/sa2d")
source = project / "BaldEagleDamBrk.g13"
child = Path("working/sa2d/roundtrip.g13")
shutil.copy2(source, child)
records = GeomLateral.get_connection_data(source)
GeomLateral.write_connection_data(child, records)
assert records.RawBlock.tolist() == GeomLateral.get_connection_data(child).RawBlock.tolist()
```

A runnable example is `scripts/sa2d_connection_roundtrip.py`.

### Explicit physical authoring and clipping

`GeomStorage.replace_breaklines()` preserves the supplied native protection
flag in geometry text: `-1` and `1` enable one-cell protection; `0` disables it.
Other integer values and fractional flags are rejected before mutation. Native
HEC-RAS HDF/readback uses Boolean `True`/`1` for the delivered text value `-1`.

`set_connection(..., weir_width=..., weir_coef=..., crest_profile=...)` requires
explicit physical inputs. `crest_profile` is a DataFrame with `Station` and
`Elevation`. Supply both exact existing area names and finite line coordinates.
The historical width 100, coefficient 3 and zero crest are only available with
`allow_defaults=True`; `DefaultsUsed` records which fields used that choice.
These numbers are compatibility defaults, not qualified physical geometry.
Callers supplying the former implicit defaults must opt in or provide measured
parameters. Use culvert, gate, bridge and profile setters for specialized edits.

`classify_connections(geom_file, child_boundary, retained_area_names=None,
tolerance=0, allow_extended_support=False)` returns a GeoDataFrame with `Name`,
`From`, `To`, `action`, `reason` and support `geometry`. The default preserves
the existing acceptance policy: gates and undecoded records block classification.
The child geometry must use the source horizontal CRS and model units.
Width-expanded line support and explicit culvert barrel coordinates are considered.

Pass `allow_extended_support=True` to include verified gate GIS support and
accept cell-size metadata and the additional verified empty native bridge template.
This adds `gate_group_count` before `geometry` in the return frame. The choice
applies only to that read-only call; `GeomStorage.clip_2d_flow_area()` continues
to use the default acceptance policy. Gate support requires explicit opening GIS lines,
positive finite opening widths/heights and consistent opening counts/stations.
The support includes each GIS line buffered by half its delivered gate width.
`gate_group_count` counts verified native gate groups; unknown gate/bridge/breach
support still blocks the edit. Empty native bridge templates do not establish
physical bridge support. The expanded weir line is a conservative spatial screen;
the delivered weir width is a schematic field, not a surveyed embankment footprint.
Actions are `keep`, `drop`, `block`. Every decision has a stable reason code.
Positive tolerance guards external separation; it does not excuse a physical
footprint crossing the child perimeter. Named endpoints must remain present.

`get_connection_gate_lines(geom_file, connection_name)` reads only explicitly
stored opening GIS lines and returns `opening_index`, `opening_name`, `geometry`
in source model coordinates without an inferred CRS. Missing, incomplete,
duplicated or nonconsecutive indexes and invalid coordinates raise `ValueError`;
no gate GIS records return an empty frame. Station-derived substitute lines are
not inferred. The [HEC-RAS 6.6 User's Manual, Storage Area and 2D Flow Area
Connections](https://www.hec.usace.army.mil/confluence/rasdocs/rasum/6.6/entering-and-editing-geometric-data/storage-area-and-2d-flow-area-connections)
describes individual hydraulic-outlet GIS lines, including gates, and the
schematic use of weir width. This parser's supported format is tested separately.

`remap_connection_areas(geom_file, area_name_map)` returns source-ordered `Name`
and authoritative `RawBlock` pairs without changing the source. Only recognized
endpoint area-name records change; physical and control records remain exact.
Filter the returned frame and pass it to `write_connection_data` on a clone.
Ambiguous endpoint records or invalid mapping names raise `ValueError`. Mapping
names does not establish native attachment or hydraulic equivalence.

`GeomStorage.clip_2d_flow_area(geom_file, flow_area_name, geometry,
containment_tolerance=0, create_backup=True)` stages all changes, retains internal
records exactly and explicitly reports fully external removals. Partial or
unknown affected support raises a reason-bearing error before changing the
original. Unrelated areas and connections are retained. Its return value uses
the six default decision columns; `attrs['backup_path']` identifies the backup and
`attrs['attachment_status']` remains `CONNECTION_ATTACHMENT_UNVERIFIED`.
It accepts a contained Polygon; hole-aware/multipart perimeter authoring remains
outside this API. Existing `set_2d_flow_area_perimeter()` stays compatible and
does not provide this connection-classification workflow.

Text retention does not establish attachment or hydraulic equivalence. After
fresh native preprocessing, inspect `HdfStruc.get_connection_attachments()`.
Missing native evidence remains unverified; an offset line inside only one area
cannot establish the other attachment. Forward flow, tailwater reversal, wet/dry
transitions and engineer-selected WSE/volume/peak gates still need hydraulic
qualification against an unsplit control.

Lateral structure parsing and modification.

### Methods

- `get_lateral_structures(geom_file)` - List lateral structures
- `get_lateral_weir_profile(geom_file, name)` - Get weir profile data
- `delete_lateral_structures(geom_file, river, reach, stations)` - Remove Type 6
  lateral weir blocks at the exact station identifiers in one reach. Pass a
  sequence of station strings. The method validates every station before it
  replaces the geometry file and returns the backup path. It raises when a
  removed block contains a record outside lateral-structure grammar, or when an
  unsteady flow file used with this geometry has a boundary condition at a
  removed lateral. After the geometry write, it removes plan breach blocks at
  the removed stations and leaves a unique `.bak` backup of each edited plan.
  Description text is never read as records, and an unterminated description
  is refused. The geometry is rewritten with CRLF line endings.
- `delete_connection(geom_file, connection_name, create_backup=True)` - Remove
  one SA/2D connection block. It raises before writing when the name is absent
  or not unique, or when an unsteady `Boundary Location=` or a plan
  `Breach Loc=` used with this geometry names the connection. Description text
  is never read as records. The geometry is rewritten with CRLF line endings
  and compared in full with the expected result.

## GeomStorage

Storage area and 2D flow area geometry parsing and writing.

### Methods

- `get_storage_areas(geom_file)` - List storage areas with elevation-volume data
- `delete_storage_areas(geom_file, names)` - Remove named storage area blocks
  after removing their geometry references. Each area must have an explicit
  non-2D flag. The method rejects references from lateral weirs, reach ends,
  SA/2D connections, and associated geometry lines and points. Geometries with
  pump stations are outside its scope. It also raises before writing when an
  unsteady file used with this geometry names an area in a
  `Boundary Location=`, `Initial Storage Elev=` or
  `Elev Controlled Gate Stage Diff=` record; remove those with
  `RasUnsteady.delete_boundary` or `RasUnsteady.set_initial_conditions` first.
  Description text is never read as records. The geometry is rewritten with
  CRLF line endings and compared in full with the expected result. The method
  returns the backup path.
- `delete_2d_flow_areas(geom_file, names, *, delete_breaklines=False)` - Remove
  2D flow area blocks (`Storage Area Is2D=-1`: perimeter, computation points,
  2D settings). It raises before writing on the same geometry references as
  `delete_storage_areas`, on an unsteady `Boundary Location=` or
  `Initial Storage Elev=` that names an area, and on breaklines that intersect a
  removed perimeter unless `delete_breaklines=True`. A breakline that also
  intersects a remaining 2D area is always refused. After the geometry write, it
  removes the areas' `UNET D2 Name=` option sections from plans that use the
  geometry and leaves a unique `.bak` of each edited plan. A section runs over
  every following `UNET D2` record; an unknown record there is refused with
  its file and line. The geometry is rewritten with CRLF line endings, so an
  LF or mixed-ending file comes back as CRLF; plan files keep every byte
  outside the removed sections.
- `get_2d_flow_areas(geom_file)` - List 2D flow areas with settings
- `get_2d_flow_area_settings(geom_file)` - Read 2D flow area computation settings
- `set_2d_flow_area_settings(geom_file, area_name, **settings)` - Write 2D flow area settings (subgrid sampling, composite classification)
- `write_2d_flow_area_perimeter(geom_file, area_name, coordinates, ...)` - Write 2D flow area perimeter
- `plan_2d_flow_area_perimeter(coordinates=..., geometry=...)` - Plan native serialization without mutation. Removes only adjacent serialized XY pairs within the existing `GeomMesh.PERIMETER_NEAR_DUPLICATE_TOL` of 1e-6 source horizontal units, including closure. Uses the last retained point to bound chained removal; preserves distinct 0.003-unit edges. Returns original removed indexes, source/authored WKB hashes, tolerance, validity, boundary displacement and signed area change in source units (square units for area). The authored polygon must be valid, and removal-only displacement must stay within the near-duplicate tolerance. `set_2d_flow_area_perimeter()` uses this plan; callers retain their own final geometry/feature acceptance checks and canonical input artifacts.
- `replace_breaklines(geom_file, flow_area_name, breaklines, expected_existing_names=..., ...)` - Atomically replace the geometry-global breakline collection while preserving supplied near/far spacing, near-repeat, and protection-radius values.

`GeomMesh.clip_refinement_regions()` accepts a valid, positive-area Polygon or
MultiPolygon mask without holes. An inward buffer can split a narrow-necked
child polygon into disconnected pieces; clipping retains every positive-area
intersection fragment by default and preserves all native refinement controls.
The read-only clip report retains its existing schema. This internal mask does
not change the requirement to author one computational-domain polygon.

## MeshRegenerationWorkflow

Exact RAS Mapper geometry import and legacy mesh-regeneration GUI workflows.

### Methods

- `refresh_geometry_hdf_from_text(geom_number=..., geometry_name=..., flow_area_name=..., ras_object=..., ...)` - Transactionally displace one exact geometry HDF, let the explicitly initialized HEC-RAS version rebuild it from task-local `.g##` text, validate the exact 2D perimeter and sibling-HDF isolation, and roll back on failure. This imports geometry features but does not create computation cells.
- `regenerate_mesh(geom_number=..., geometry_name=..., flow_area_name=..., ras_object=..., ...)` - Open/save and validate an already-current exact geometry and compiled mesh.
- `regenerate_mesh_iterative(...)` - Legacy retry workflow; exact geometry selectors are supported and no first-registration fallback is used.

<a id="geomlevee"></a>

## Cross-section levees

`GeomLevee` is not a public class. Use `GeomCrossSection.get_levees()` and
`GeomCrossSection.set_levees()`; their full contracts appear below.

Levee station-elevation parsing and modification.

### Methods

- `GeomCrossSection.get_levees(...)` - Read left/right levee points; unset points are NaN
- `GeomCrossSection.set_levees(...)` - Write explicitly selected left/right station and elevation values

## RasBreach

Breach discovery and parameter modification in plan files. Detailed computed
results are read separately through `HdfResultsBreach`.

### Methods

- `list_breach_structures_plan(plan_input, *, ras_object=None)` - Return one dictionary per stored definition with `structure`, `river`, `reach`, `station`, and local stored `is_active`
- `read_breach_block(plan_input, structure_name, *, ras_object=None)` - Return the named definition's location, raw `values`, and parsed `table_rows`
- `update_breach_block(plan_input, structure_name, *, is_active=None, method=None, geom_values=None, start_values=None, progression_mode=None, progression_pairs=None, downcutting_pairs=None, widening_pairs=None, calculator_data=None, dlb_methods=None, dlb_soil_type=None, dlb_soil_properties=None, dlb_core_soil_type=None, dlb_cover_option=None, dlb_cover_soil_properties=None, dlb_breach_direction=None, user_growth_flag=None, user_growth_ratio=None, mass_wasting_option=None, create_backup=True, ras_object=None)` - Update complete stored fields and tables
- `set_breach_geom(plan_input, structure_name, *, centerline=None, final_bottom_width=None, final_bottom_elev=None, left_slope=None, right_slope=None, failure_mode=None, piping_coefficient=None, initial_piping_elevation=None, formation_time=None, weir_coefficient=None, initial_width=None, weir_coef=None, active=None, top_elev=None, formation_method=None, ras_object=None)` - Update selected fields in the `Breach Geom` record; `initial_width`/`weir_coef` are deprecated safe aliases, while the three other legacy keywords fail closed with migration guidance
- `create_breach_block(plan_input, structure_name, *, river="", reach="", station="", is_active=True, create_backup=True, ras_object=None)` - Create a new minimal stored breach block

The list output is the structure-level discovery API. Project-level
`plan_df` contains only `breach_definition_count` and
`breach_active_count`; it does not duplicate the full definition records.

## Usage Examples

### Cross Section Modification

```python
from ras_commander import RasGeometry, init_ras_project

init_ras_project("/path/to/project", "6.5")

# Get station-elevation
sta_elev = RasGeometry.get_station_elevation("01", "River", "Reach", "1000")

# Modify and save
sta_elev['elevation'] = sta_elev['elevation'] - 2.0
RasGeometry.set_station_elevation("01", "River", "Reach", "1000", sta_elev)
```

### Breach Parameter Update

```python
from ras_commander import RasBreach

# Update named fields in Breach Geom
RasBreach.set_breach_geom(
    "01",
    "Dam1",
    formation_time=2.0,
    final_bottom_width=100.0,
    weir_coefficient=2.6,
)
```

## Complete source reference

The sections above explain common operations. The source-derived reference below
includes the remaining public methods and their full signatures. Method-specific
prerequisites and return contracts take precedence over abbreviated summaries.

### GeomParser source reference

::: ras_commander.geom.GeomParser.GeomParser
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - create_backup
        - extract_comma_list
        - extract_keyword_value
        - extract_river_reach
        - format_fixed_width
        - get_1d_footprint
        - get_geom_title
        - get_river_centerlines
        - get_xs_cut_lines
        - identify_section
        - interpret_count
        - parse_fixed_width
        - rollback_geometry
        - safe_write_geometry
        - set_geom_title
        - update_timestamp
        - validate_river_reach_rs

### GeomPreprocessor source reference

Run `GeomPreprocessor.run_geometry_preprocessor(plan_number, ras_object=project)`
on a writable project copy. Close any h5py handles to that geometry HDF first.
The method temporarily changes plan flags and restores them by default; native
geometry and preprocessing artifacts remain in the copy. It preserves the
project's CRS and units.

Completion requires normal engine and preprocessing-child exit within
`max_wait` (seconds), unchanged authored inputs, and complete native products.
The selected geometry text defines area perimeters and computation points,
breaklines, BC/reference lines and structure records. It must remain
byte-identical. Compiled area/feature mirrors are checked against that text;
an incoming HDF can still describe a parent and does not define child features.
Existing valid native BC types are retained when their compiled names and
coordinates match the authored lines. A subsequent type change fails input
preservation. Unrelated parent BC mirrors do not establish a child type; explicit
type intent can be authored with `GeomBcLines.set_bc_line_types` before recomputation.
HDF-only refinement regions, Projection, terrain/classification associations
and Manning calibration are preserved semantically. Projection definitions are
compared with axis-aware `pyproj.CRS.equals`: equivalent WKT serialization,
including native standard-parallel ordering and numeric formatting, is allowed;
a different CRS or axis order fails. Other retained values are unchanged,
allowing native fixed-string widths to differ.

For authored 2D areas, the method retains a unique sibling HDF backup and removes
recognized native product tables before launch, including `.c##` caches even when
`clear_geompre=False`. This invalidation is restricted to HEC-RAS 5/6 geometry
HDFs and geometry-only results copies named `.g##.hdf`; results/time-series
hierarchies are rejected. Failed native work leaves the backup and diagnostics,
and does not restore obsolete products. Completion requires a freshly written
`Geometry/GeomPreprocess`, cell/face property pairs with valid packed ranges,
tables sized for the current topology, BC/reference attachments and associated
infiltration tables. Infiltration uses interior-cell counts; volume tables
also include ghost cells, whose zero-length entries are permitted.
Topology validation checks integer index domains, contiguous packed ranges,
reciprocal cell/face and point/face incidence with signed orientation,
reciprocal cell/point membership, and trailing `-1` cell-point padding.
Face coordinates must be finite, nondegenerate and consistent with native
normals and lengths at float32 storage precision. Fresh child regeneration
can replace stale parent topology; no parent indexes are restored.
The leading interior center rows must exactly equal the current regenerated
`2D Flow Areas/Cell Points` mirror in the qualified float64 native schema. That
mirror must match the current authored text within one float64 ULP per coordinate,
the native decimal-parsing precision; it must be finite and have the exact shape.
No incoming parent seed mirror is used for this binding. Remaining rows are two-vertex
ghost cells and are not compared to authored seeds. Every native face polyline
(endpoint, indexed `Faces Perimeter Values` intermediate vertices, endpoint)
must lie on or inside the current authored perimeter, including interior and
ghost-adjacent boundary faces. Both vertices and segments are checked with
vectorized, prepared geometry predicates in bounded batches. Concavities and
keyhole-encoded holes are honored; a bent boundary face is never replaced by its
endpoint chord. The boundary tolerance is eight
float64 ULPs at the perimeter's coordinate magnitude, in the geometry CRS units.
The predicate subtracts the first perimeter vertex uniformly from perimeter,
face endpoints and intermediate vertices before geometric operations, retaining
the tolerance computed in original coordinates. This avoids numerical false
exclusions at large projected offsets without editing arrays, scaling, snapping
or expanding the permitted boundary allowance. Interior-center binding remains
an exact comparison in original coordinates.
Coherent translations of either coordinate array fail completion.
Reference-line terrain profiles are checked when authored. Manning polygon
names and coordinates are checked against the geometry text; attachment families
are required for regions intersecting a current 2D perimeter. A valid disjoint
polygon remains an authored input, with `outside_current_mesh` evidence, and
does not require absent cell/face mappings. Present mappings still require valid
region IDs and current mesh indexes. A calibration table name alone does not
establish a polygon interaction. Invalid or multipart polygon interaction schemas
fail before mutation. The dimensioned product contract covers structure-free HEC-RAS
5/6 geometry with authored 2D areas; it does not qualify pure 1D completion.
`require_complete_products=False` is the public default. Structure-bearing 2D
or mixed geometry runs with normal engine/writer lifecycle, native-error and
plan-restoration checks, without the unqualified product invalidation/checks.
Its `completion_contract.status` is `not_qualified_for_structures`, with reason
`GEOMETRY_COMPLETION_NOT_QUALIFIED_FOR_STRUCTURES`, message "completion contract
not qualified for structures", `inputs_preserved=None`, and `products_complete=False`.
Process success therefore does not claim qualified structure products.
The Manning's n calibration-table comparison described below still runs for these
geometries. A changed, lost or added override is logged as a WARNING that names
each class and column and is listed in `calibration_table["issues"]`; the call
still succeeds. Check that list before using the results. `calibration_table` is
absent when the incoming geometry HDF had no table, or only a blank one.
Set `require_complete_products=True` for fail-closed workflows: these geometries
fail before cache invalidation with `GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED`.
`RasBreakout2D.prepare_cloned_geometry`, `GeomMesh.generate`, `generate_all`,
and `audit_domain_containment` expose the same option, defaulting to False.
They forward it to all native recompilation and numeric/perimeter-repair calls.
In this compatibility path, captured stdout remains diagnostic; blocking errors
are parsed from native compute-message files, as on the prior default path.
Structure-free geometries always receive the complete contract checks, including
blocking-error parsing of captured stdout.
The structure-property schema has not been qualified. A nonempty native group does not
prove complete structure products. Native infiltration region definitions and
overrides are preserved as authored HDF-only inputs.
A quiet file or flow-start message does not end the wait.
`native_worker_threads=1` requests a managed preprocessing worker-pool limit of
one by default. This is separate from hydraulic solver
core settings and does not guarantee deterministic native products. Positive integers select another limit; `None` retains inherited
managed-pool settings. The override is local to the launched process environment
and applies only to `geometry_only=True`. `completion_contract` records the
requested limit; it does not claim that every native thread was measured.
The separate isolated native property/calibration/BC worker also uses a
one-worker managed pool; the preprocessor's `None` option does not change that
isolated-worker policy.
Recognized Wine desktop, console and plot-display invocations may outlive the
geometry writers and are excluded from writer completion; unknown children
still require a confirmed exit. A transient Wine invalid-handle error while
querying a child's role leaves it supervised. The role query is retried while
that same process identity remains active, including after the launcher exits.
The geometry reference is read from the selected on-disk plan; a stale project
DataFrame cannot redirect inventory validation or `.c##` cleanup to another
geometry. Missing or malformed geometry references fail before engine launch.
`geometry_only=False` also waits for all enabled plan work, so its runtime can
include hydraulic computation.

`GeometryPreprocessResult` remains bool-compatible. `return_code` records the
actual launcher exit; a nonzero exit always fails. `timed_out=True` fails even
if geometry topology exists. `missing_geometry_inventory` now lists changed or
missing authored inputs, rather than every incoming cache object;
`GEOMETRY_INPUT_CHANGED` identifies this failure. `missing_geometry_products`
lists missing or malformed required products; the corresponding reason is
`GEOMETRY_PRODUCTS_INCOMPLETE`. Both lists default to empty.
`completion_contract` records the contract version, text hash, area counts,
preservation/completeness decisions, invalidated tables and backup path.
HEC-RAS can rewrite the land-cover Manning's n `Calibration Table` while it
preprocesses. The contract compares override values by class and column, where
NaN means no override. It accepts a dropped blank-name row, reordered rows,
class names with `/` or `\` replaced by `-`, and added all-NaN rows, and records
them in `completion_contract["calibration_table"]`. A removed named class, or a
changed, lost or added base or regional override, fails with the reason in
`calibration_table["issues"]`. With 2D structures the same issues are a WARNING,
not a failure. A table that is absent afterwards then has the status
`table_missing`, and an unreadable geometry HDF has `not_compared`.
Classes whose names collide after that replacement are compared by exact name
and never merged. A table that existed before and is absent afterwards is
reported as both a changed input and a missing product.
It also records `lifecycle_verified` and `plan_restored`, both false until
normal launcher/writer completion and exact original-plan restoration are
positively established. Disabling restoration leaves `plan_restored=false`.
The explicit `clear_geompre=True` path completes the unique geometry backup
and input preflight before deleting caches, messages, or native products.
A target open in the caller's h5py runtime
returns `GEOMETRY_HDF_OPEN`; its handle is left with the caller. Captured stdout
and stderr participate in blocking native-error parsing even with complete
products and launcher exit 0; the merged stream is retained as `stdout`.
Nonspatial preprocessing does not require Shapely; spatial imports occur only
when authored Manning polygons require intersection checks.
A timeout returns `GEOMETRY_PREPROCESS_TIMEOUT`; uncertain process
inspection or an unconfirmed child exit returns
`GEOMETRY_PROCESS_COMPLETION_UNVERIFIED`. Unexpected monitoring or process-query
errors also attempt bounded cancellation of retained owned writers before
restoring the plan, even if the launcher has already exited. Launcher ownership
is captured immediately after launch, before optional monitoring hooks. Cleanup
preserves PID/create-time identities,
continues after individual OS errors, and bounds each cleanup phase to a shared
ten-second wait budget. Cleanup errors remain in the failed result; uncertain
completion never triggers a postrun HDF read. These completion checks do not
constitute hydraulic acceptance.

::: ras_commander.geom.GeomPreprocessor.GeomPreprocessor
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - clear_geompre_files
        - clear_geompre_hdf
        - invalidate_legacy_geometry_hdf_preprocessor_cache
        - run_geometry_preprocessor
        - compute_rust_experimental
        - validate_rust_equivalence

### Experimental Rust geometry preprocessing

!!! warning "Experimental"
    `compute_rust_experimental()` and `validate_rust_equivalence()` drive the
    external, non-public `ras-preprocess` engine. Neither is a drop-in
    replacement for native preprocessing: qualify the engine on your own
    model with `validate_rust_equivalence()` before any production use. See
    [Experimental Rust geometry preprocessing](../user-guide/experimental-rust-geometry-preprocessing.md)
    for the qualification workflow, the supported and refused inputs and the
    native defect register.

The engine path comes from `engine_exe`, then `RAS_COMMANDER_PREPROCESS_ENGINE`
(the earlier `RAS_COMMANDER_PREPROCESS_EXE` is still read after it), then
`ras-preprocess` on `PATH`. Both methods emit `ExperimentalWarning`. The engine
is experimental and not for regulatory use.

`run_geometry_preprocessor(engine="native" | "rust" | "auto")` and
`RasCmdr.compute_plan(preprocess_engine=...)` select the engine for a plan's
geometry (default `"native"`). The selection record is
`GeometryPreprocessResult.preprocess_engine` and
`ComputeResult.execution_details["preprocess_engine"]`; see
[Select the engine](../user-guide/experimental-rust-geometry-preprocessing.md#select-the-engine-for-preprocessing-and-plan-runs).
`RustEquivalenceReport.to_dataframe()` follows the
`rust_preprocess_equivalence` schema in `ras_commander/schemas.py`.
`compute_rust_experimental()` and `validate_rust_equivalence()` are documented
with the other `GeomPreprocessor` methods above.

::: ras_commander.geom._rust_preprocess
    options:
      show_root_heading: false
      heading_level: 4
      show_source: false
      members:
        - RustPreprocessResult
        - RustEquivalenceReport
        - RustDatasetComparison
        - RustEngineInfo
        - ExperimentalWarning
        - RustPreprocessError
        - RustPreprocessNotFoundError
        - RustPreprocessRefusedError

### GeomLandCover source reference

::: ras_commander.geom.GeomLandCover.GeomLandCover
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_base_mannings_n
        - get_flow_roughness_factors
        - get_region_mannings_n
        - override_2d_mannings_n
        - remove_flow_roughness_factors
        - remove_mannings_region
        - replace_base_mannings_n
        - screen_flow_roughness_table
        - set_base_mannings_n
        - set_flow_roughness_factors
        - set_mannings_region_polygons
        - set_region_mannings_n

### ManningsFromLandCover source reference

::: ras_commander.geom.ManningsFromLandCover.ManningsFromLandCover
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - assign
        - default_landcover_classification_table
        - default_mannings_table
        - preview

### GeomCrossSection source reference

::: ras_commander.geom.GeomCrossSection.GeomCrossSection
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - build_cross_section
        - format_blocked_obstructions
        - get_bank_stations
        - get_blocked_obstructions
        - get_cross_sections
        - get_expansion_contraction
        - get_ineffective_flow
        - get_levees
        - get_mannings_n
        - get_station_elevation
        - get_xs_coords
        - get_xs_htab_params
        - interpolate_cross_section
        - interpolate_station_elevation
        - optimize_xs_htab_from_results
        - parse_blocked_obstructions
        - set_all_xs_htab_params
        - set_bank_stations
        - set_blocked_obstructions
        - set_expansion_contraction
        - set_ineffective_flow
        - set_levees
        - set_mannings_n
        - set_station_elevation
        - set_xs_htab_params
        - validate_blocked_obstructions_hdf

### CrossSectionBankStations source reference

::: ras_commander.geom.GeomCrossSection.CrossSectionBankStations
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### CrossSectionBuildInput source reference

::: ras_commander.geom.GeomCrossSection.CrossSectionBuildInput
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### CrossSectionBuildResult source reference

::: ras_commander.geom.GeomCrossSection.CrossSectionBuildResult
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### CrossSectionManningsN source reference

::: ras_commander.geom.GeomCrossSection.CrossSectionManningsN
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### CrossSectionReachLengths source reference

::: ras_commander.geom.GeomCrossSection.CrossSectionReachLengths
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false

### GeomStorage source reference

::: ras_commander.geom.GeomStorage.GeomStorage
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - clip_2d_flow_area
        - delete_2d_flow_areas
        - delete_storage_areas
        - get_2d_flow_area_settings
        - get_elevation_volume
        - get_storage_area_polygons
        - get_storage_areas
        - repair_viewing_rectangle_from_2d_areas
        - replace_breaklines
        - set_2d_flow_area_perimeter
        - set_2d_flow_area_settings
        - set_breaklines
        - set_elevation_volume

### GeomProjection source reference

::: ras_commander.geom.GeomProjection.GeomProjection
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - reproject_geometry
        - reproject_model_geometry

### GeomLateral source reference

::: ras_commander.geom.GeomLateral.GeomLateral
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - classify_connections
        - get_connection_gate_lines
        - remap_connection_areas
        - delete_connection
        - delete_lateral_structures
        - get_bridge_approach_xs
        - get_bridge_data
        - get_bridge_deck
        - get_bridge_piers
        - get_bridge_xs
        - get_connection_culverts
        - get_connection_data
        - get_connection_gates
        - get_connection_line_coords
        - get_connection_profile
        - get_connections
        - get_lateral_structures
        - get_weir_profile
        - set_bridge_approach_xs
        - set_bridge_coefficients
        - set_bridge_deck
        - set_bridge_piers
        - set_bridge_xs
        - set_connection
        - set_connection_culverts
        - set_connection_gates
        - set_connection_profile
        - set_connection_profile_from_terrain
        - write_connection_data

### GeomInlineWeir source reference

::: ras_commander.geom.GeomInlineWeir.GeomInlineWeir
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - delete_inline_structures
        - get_gates
        - get_profile
        - get_weirs

### GeomBridge source reference

::: ras_commander.geom.GeomBridge.GeomBridge
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - delete_bridges
        - get_abutment
        - get_approach_sections
        - get_bridge_opening_xs
        - get_bridges
        - get_coefficients
        - get_deck
        - get_htab
        - get_htab_dict
        - get_hydraulic_methods
        - get_piers
        - optimize_all_structures_from_results
        - optimize_htab_from_results
        - set_abutments
        - set_all_structures_htab
        - set_approach_sections
        - set_coefficients
        - set_deck
        - set_htab
        - set_hydraulic_methods
        - set_piers

### GeomCulvert source reference

::: ras_commander.geom.GeomCulvert.GeomCulvert
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_adjacent_cross_sections
        - get_all
        - get_culverts
        - set_adjacent_ineffective_flow
        - set_culvert
        - set_culverts

### GeomCulvertGIS source reference

::: ras_commander.geom.GeomCulvertGIS.GeomCulvertGIS
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - mesh_cell_min_from_terrain
        - reconstruct_barrels
        - validate_2d_inverts
        - validate_placement

### GeomHtabUtils source reference

::: ras_commander.geom.GeomHtabUtils.GeomHtabUtils
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - calculate_optimal_structure_htab
        - calculate_optimal_xs_htab
        - get_structure_htab_defaults
        - get_xs_htab_defaults
        - validate_structure_htab_params
        - validate_xs_htab_params

### GeomHtab source reference

::: ras_commander.geom.GeomHtab.GeomHtab
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_optimization_report
        - optimize_all_htab_from_results
        - optimize_structures_htab_from_results
        - optimize_xs_htab_from_results

### GeomMetadata source reference

::: ras_commander.geom.GeomMetadata.GeomMetadata
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_geometry_counts

### GeomReferenceFeatures source reference

::: ras_commander.geom.GeomReferenceFeatures.GeomReferenceFeatures
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - add_reference_lines
        - add_reference_lines_from_longitudinal_line
        - add_reference_points
        - generate_reference_lines_from_longitudinal_line
        - get_reference_lines
        - get_reference_points
        - replace_reference_lines

### GeomBcLines source reference

::: ras_commander.geom.GeomBcLines.GeomBcLines
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - inspect_bc_line_blocks
        - add_bc_lines
        - delete_bc_line
        - delete_unassigned_bc_lines
        - rename_bc_line
        - replace_bc_lines
        - set_bc_line_types

### GeomPipeNetwork source reference

::: ras_commander.geom.GeomPipeNetwork.GeomPipeNetwork
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - set_conduit_dimensions
        - set_pump_group_hq_curve

### GeomPump source reference

`GeomPump` reads, adds, and removes plain-text `Pump Station=` blocks in HEC-RAS
`.g##` geometry files, including standalone 2D-to-2D and 1D-cross-section-to-2D
stations with 16-character fixed-width GIS centerlines
(`Pump Station Group Pump Centerline=`) and 8-character fixed-width HQ curves
(`Pump Station Group HQ=`). Methods operate on plain-text geometry records only;
they do not invoke HEC-RAS or RAS Mapper and do not establish native preprocessing
or hydraulic acceptance.

::: ras_commander.geom.GeomPump.GeomPump
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_pump_stations
        - add_pump_station
        - remove_pump_station


### RasGeometry source reference

::: ras_commander.RasGeometry.RasGeometry
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_bank_stations
        - get_connection_gates
        - get_connection_weir_profile
        - get_connections
        - get_cross_sections
        - get_expansion_contraction
        - get_lateral_structures
        - get_lateral_weir_profile
        - get_mannings_n
        - get_station_elevation
        - get_storage_areas
        - get_storage_elevation_volume
        - interpolate_cross_section
        - interpolate_station_elevation
        - set_bank_stations
        - set_connection_weir_profile
        - set_expansion_contraction
        - set_station_elevation


### RasGeometryUtils source reference

::: ras_commander.RasGeometryUtils.RasGeometryUtils
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - create_backup
        - extract_comma_list
        - extract_keyword_value
        - format_fixed_width
        - identify_section
        - interpret_count
        - parse_fixed_width
        - update_timestamp
        - validate_river_reach_rs


### RasBreach source reference

::: ras_commander.RasBreach.RasBreach
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - create_breach_block
        - list_breach_structures_plan
        - read_breach_block
        - set_breach_geom
        - update_breach_block


### RasCrossSections source reference

::: ras_commander.RasCrossSections.RasCrossSections
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - get_points


### VerticalTransform source reference

::: ras_commander.RasCrossSections.VerticalTransform
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - apply

### Numeric breakline containment retry

`RasBreakout2D.prepare_cloned_geometry` permits one automatic retry only when
native containment violations exclusively identify breaklines outside the
one-cell inward buffer. The planner clips each identified line against the
exact compiled collection perimeter eroded by cell spacing plus
`max(1e-6, cell_spacing * 1e-8)` source horizontal units, intersected with the
strict buffer. A repair must preserve one valid positive LineString, its name,
child FID and all native spacing/repeat/protection controls, with Hausdorff
movement at most 0.01 source horizontal units. No source file is changed.

A cloned geometry sidecar `<geometry>.breakline_containment_repair.json`
(`ras-numeric-breakline-containment-repair/v1`) is written before mutation.
It records `reason_code=NUMERIC_BREAKLINE_CONTAINMENT_CLIP` or
`NUMERIC_BREAKLINE_CONTAINMENT_VERTEX_REPAIR`, with each line's `method` set to
`endpoint_clip` or `bounded_vertex_projection`, horizontal units,
maximum movement, one-cell spacing, additional margin, compiled perimeter WKB
SHA256, perimeter/control preservation flags, and per-line before/after WKB
hashes, lengths, removed length and movement. The plan binds the current text
and HDF SHA256. Status advances from `planned` to `applied` (with preprocessing
success) to `validated` or `failed` (with native mesh success and final hashes).
Exceptions preserve the last sidecar. The result's default-empty
`breakline_containment_repairs` list returns completed retry records. Native
compilation and the original strict containment audit still must pass.

### Fresh geometry preprocessor evidence

`GeomPreprocessor.run_geometry_preprocessor(..., geometry_only=True)` waits for
normal launcher and owned-child exits before inspecting the geometry HDF.
Messages and fresh sidecars cannot shorten that wait. The post-completion
contract checks fresh products, authored inputs, topology, native face binding,
process errors and exact plan restoration. Run against a disposable project
copy and inspect the returned completion evidence. FIM callers require
`require_complete_products=True`, including repair and mesh-generation paths.
The upstream default remains `False` for explicitly unqualified structure
schemas; it does not waive qualified structure-free checks. These checks
establish software geometry completion, not hydraulic acceptance.


## Recorded refinement and generated-point repairs

### Supplied parent-seed repair

Use `GeomMesh.plan_computation_point_repair` when a child should start with its
parent's computation points, allowing recorded native repairs at the cut edge.
The default `write_computation_points` path still writes supplied points without
repair. Coordinates and spacing use the geometry's horizontal CRS and units.

```python
from ras_commander.geom import GeomMesh

plan = GeomMesh.plan_computation_point_repair(
    child_geometry, parent_points, mesh_name="ChildArea", ras_object=child_project,
)
evidence = plan.to_dict()  # inspect seed additions, exclusions and removed vertices
result = GeomMesh.apply_computation_point_repair(plan)
readback = GeomMesh.validate_computation_point_repair(plan)
```

Planning performs native previews without changing the target text or compiled
HDF. It follows the supplied-seed recipe retained in the Salt Draw subdomain
assembly research: up to seven MaxFaces repairs at face-length ratios 0.0025,
0.05 and 0.1, and up to six perimeter-connection repairs. MaxFaces is checked
again after each perimeter change, sharing the same seven-repair budget. New
midpoints are rounded to three decimal places before being moved inside, then
deduplicated by exact equality. It removes perimeter vertices nearest native
error locations and records seeds excluded by the repaired perimeter. Final previews must
complete at all three ratios, both before and after native text serialization.
Breakline and connection-line constraints participate in the native previews.
Kept breaklines and complete connection footprints must remain contained, and
boundary-condition line ends must still touch the repaired perimeter (within
1e-6 model unit for text serialization). Breakout also audits compiled feature
containment and connection/BC geometry after native preprocessing.

#### Seed-only mode

Pass `seed_only=True` when only computation points may change, for example to let
HEC-RAS 7.0.x regenerate a mesh authored in an earlier version. It previews at
the area's own face-length ratio (`2D Face Min Length Ratio` in the geometry
text, or 0.05 when the text sets none). It never edits the perimeter.

- **MaxFaces:** repairs add midpoint seeds as in the default mode.
- **Perimeter connection:** a `FacePerimeterConnectionError` removes the supplied
  seeds that native RasMapper reports in `BadIndexes`, and fails when it reports
  none.
- **Evidence:** removed seeds count toward `max_parent_seed_loss_fraction`. The
  evidence records `mode`, `validation_ratios`, `ratio_source` and each round's
  `removed_seeds`.
- **Containment audit:** because the perimeter is unchanged, the breakline and
  connection audit is recorded as skipped. A breakline that already crosses the
  authored perimeter does not block the repair.

```python
plan = GeomMesh.plan_computation_point_repair(
    geometry, existing_points, mesh_name="Area", ras_object=project, seed_only=True,
)
```

The single-ratio validation is narrower than the default three-ratio ladder. It
establishes that the selected runtime builds the mesh at the area's setting, not
that the mesh is robust to other ratios.

The default loss limits are 0.001 of supplied parent seeds and 0.001 of the
original perimeter area. Set `max_parent_seed_loss_fraction` and
`max_area_loss_fraction` explicitly when planning if the reviewed workflow needs
different limits. Loss uses the original polygon's excluded area, not net area
change. Exceeding either limit raises with a `repair_evidence` dictionary; no
successful plan or target mutation occurs. Failure or exhausted repair budgets
also leave the target unchanged.

Application requires unchanged input bytes, preserves a numbered backup and
atomically replaces only the geometry text. The explicitly supplied project's runtime must
agree with the actual loaded RasMapperLib assembly; use a fresh worker to switch
runtimes. Without `ras_object`, supply explicit geometry and installation paths;
the global project is never selected. A project's unresolved `Ras.exe` fallback
accepts an explicit installation instead of resolving against the working folder.
Successful readback establishes that the text matches the plan. It
does not establish identical parent face topology or hydraulic equivalence.
Run native Geometry and Event Conditions preprocessing and review the resulting
compiled mesh and hydraulics separately.

For breakout authoring, opt in with
`RasBreakout2D.prepare_cloned_geometry(computation_points=parent_points,
repair_computation_points=True, refresh_method="rasexe", remesh=False, ...)`.
The returned `computation_points_result.seed_repair` retains the plan and
application readback. Omitting the repair flag preserves existing behavior.

The recipe was adapted from FIM Commander's retained
`pipelines/rog/subdomain_assembly/author_piece.py` at commit `2384719e`.
It uses GeomMesh's existing native repair helpers; no optimesh dependency is
required.

### Synchronize cloned area association caches

After relocating a clone's terrain or classification sidecars, compiled 2D areas
may retain filenames from the parent even when `/Geometry` has current links.
Inspect and synchronize those caches through RasMap:

```python
plan = RasMap.plan_geometry_area_association_sync(child_hdf, ["ChildArea"])
# Review plan["changes"] before application.
receipt = RasMap.apply_geometry_area_association_sync(plan)
```

Planning requires existing current geometry-wide sidecars and records every
selected area's filename/layer change. Application rejects changed input or a
modified plan, verifies staged readback, preserves a numbered backup and replaces
the HDF atomically. Area-only associations are preserved when no geometry-wide
filename is declared. A stale area layer name is removed when the current
geometry filename has no corresponding layer name.

Absent optional area layer names remain absent; current filename links are still
synchronized. In a HEC-RAS 6.6 geometry-refresh readback, the native save retained
the child terrain filename but omitted the area `Terrain Layername` even though
the canonical geometry association named the layer. The API preserves that
cache representation instead of introducing a label that native save removes.
An existing area layer name is still updated or removed to match the canonical
association.

Only the selected cached association attributes change. Calibration overrides,
mesh datasets, other area attributes and canonical geometry links remain intact.
An already synchronized plan preserves the file bytes and creates no backup.
These APIs do not execute HEC-RAS or establish native/hydraulic acceptance;
preprocess and review the child afterwards.

`GeomMesh.clip_refinement_regions(..., invalid_regions="repair")` reads delivered
geometry without changing the source HDF. GEOS `make_valid` supplies valid
polygon coverage; every positive-area component survives before clipping.
Holes are partitioned into hole-free pieces without filling them. Zero-area
remnants are recorded explicitly. The returned DataFrame keeps its existing
columns and stores source repair records in `report.attrs["repairs"]`, including
validity, source/repaired WKB hashes and areas, nonpolygon remnants and the
positive-area preservation check. Default `invalid_regions="raise"` is unchanged.
Breakout preflight normalizes invalid source refinements before intersection,
and marks the corresponding feature-action reason.

`GeomMeshRepair.plan_refinement_support` plans a bounded grid for a retained
region whose final cells fail local-resolution QA. Coordinates and dx/dy share
the source projected CRS and project length units. Plans preserve source region
coverage and spacing controls, retain existing points, record each added XY
coordinate, and fail before mutation if the candidate budget is exceeded.
When the bounding box exceeds the remaining budget, the planner intersects grid
columns with the support polygon. It bounds each fallback region's column count
and the total examined grid sites by `max_points`, preserving the original lattice, ordering
and strict containment checks. `candidate_count` still records the bounding-box
count. Such plans also record `candidate_generation` and
`examined_candidate_count`; ordinary plans keep their existing evidence shape.
`GeomMeshRepair.apply_refinement_support` requires a hash-guarded child geometry,
an exact serialized-seed match and strictly interior additions. It changes only
the selected child's point block. Use attempt-owned copies and then refresh
native mesh metadata, recompile and recheck all engineering gates.

`GeomMeshRepair.plan_native_seed_removal` reads specific native topology errors.
It requires native error indexes or fewer-than-three-face cells, and proves
each cell point matches the corresponding generated seed within 1e-6 project
units. It never changes perimeter vertices.
`DuplicatePoints` repairs use native `BadIndexes` referring to input seeds,
because this state may have no physical cell collection. Every index must be
integral and within the supplied finite XY seed array. The plan records the
index basis, native index count, seed count, selected coordinates and removal
budget (`max_removals`, default 8192). Missing indexes, indexes outside the input
array, removing every seed, or exceeding the budget hold before mutation.
Remaining seed order and all perimeter and feature controls are preserved.
Successful native recompilation and all final spacing checks remain required.
Optional
`generate_computation_points(..., repair_generated_points=True)` applies at most
five such bootstrap repairs and emits each plan to `evidence_callback` before
writing geometry text. Observer errors abort generation and appear in the
returned `MeshResult` error. Supply the persisted dimensionless minimum face
length ratio for the preview. The option defaults to `False`.

These repair plans support native meshing; they do not establish hydraulic
acceptance. Successful native recompilation and the caller's spatial and
hydraulic review remain required.

Numeric breakline containment repairs keep their maximum geometry displacement
of 0.01 in project horizontal units and the exact one-cell inward containment
gate. The usual endpoint clip is unchanged. At an acute intersection, clipping
can remove a long endpoint despite a microscopic normal deficit; a bounded
fallback projects exterior vertices into the guarded polygon. It must retain
one valid line, satisfy the original displacement cap and exact containment,
and preserve controls and the perimeter. Material deficits and disconnected
fragments still fail closed. Each record identifies `endpoint_clip` or
`bounded_vertex_projection` in `repairs[].method`; projection uses reason
`NUMERIC_BREAKLINE_CONTAINMENT_VERTEX_REPAIR`, while endpoint clipping keeps
`NUMERIC_BREAKLINE_CONTAINMENT_CLIP`. Coordinates remain in the same CRS.

`removed_length` is the signed original length minus repaired length in project
units; bounded vertex projection can make this diagnostic negative.

`GeomMeshRepair.plan_compiled_polygon_seed_removal` accepts serialized XY seeds,
native-index-ordered physical centers and public HDF polygon diagnostics in one
projected CRS/project unit system. Both complete center arrays must have the
same count and agree by index within 1e-6 units. Only consistent `no_polygon`
and `multiple_polygons` records for physical cells authorize a plan; ghost IDs
and unrelated diagnostics do not. Duplicate/inconsistent diagnostics fail.
The caller may lower the removal budget from its hard maximum of 32; removing
every seed is prohibited. The method returns `ras-compiled-polygon-seed-repair/v1`
with diagnostic and coordinate evidence, and changes nothing. Hash-guarded
application to disposable geometry, native rebuilding, exhaustive physical
polygon reconstruction and all feature/hydraulic gates remain caller duties.
