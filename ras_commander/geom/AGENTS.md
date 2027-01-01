# Geometry Subpackage Contract

This file is the canonical local instruction file for `ras_commander/geom/`.

## Scope

- Parent guidance from `ras_commander/AGENTS.md` and the repo root still applies.
- This directory handles plain-text HEC-RAS geometry parsing and modification.

## Core Modules

- Parsing utilities: `GeomParser`
- Cross sections: `GeomCrossSection`
- 1D network topology (reaches, junctions): `GeomNetwork`
- Storage and 2D areas: `GeomStorage`, `GeomLandCover`
- `GeomStorage.lock_2d_mesh(geom_file, flow_area_names=None)` checks the selected
  stored meshes and sets the lock in the geometry text and HDF together under
  `GeometryExclusion`. RAS Mapper meshes need no precomputed hydraulic tables.
  Restore both originals from the same `.bak` directory to undo the edit.
  `RasPreprocess.preprocess_plan(keep_mesh=True)` locks stored meshes before launch
  and logs skipped areas without cells.
  See `examples/240_keep_stored_mesh.ipynb`.
- 2D calibration-region Flow Roughness Factors: `GeomLandCover.get_flow_roughness_factors()`,
  `set_flow_roughness_factors()`, `remove_flow_roughness_factors()`, `screen_flow_roughness_table()`.
  Curves are global `Roughness Change=` blocks appended to the `.g##` file. Any reader or writer
  that finds the end of a Manning's table or region must stop at that prefix.
- Structures: `GeomLateral`, `GeomInlineWeir`, `GeomBridge`, `GeomCulvert`, `GeomCulvertGIS`
- HTAB logic: `GeomHtab`, `GeomHtabUtils`
- Metadata and reference features: `GeomMetadata`, `GeomReferenceFeatures`
- Pump stations: `GeomPump` (`get_pump_stations`, `add_pump_station`, `remove_pump_station`)
- Preprocessor helpers: `GeomPreprocessor`
- Mesh engine selection: `GeomMeshEngine` (native HEC-RAS default; opt-in fast-mesh adapter in `_fast_mesh_engine.py`)

## Mesh Engine Selection (`GeomMeshEngine`)

- `GeomMeshEngine.build_mesh(geometry, dest_folder, engine=...)` always writes a new
  project copy; the source project is never meshed in place.
  - `native` (default): copy, optionally run `GeomMesh.generate_all` (`seeds="generated"`),
    then `GeomPreprocessor.run_geometry_preprocessor`.
  - `fast-mesh`: explicit opt-in (released engine). It runs `ras-commander-fast-mesh mesh ... --out-dir`
    as a subprocess, which is allowed because it is not `Ras.exe`. It emits
    `ExperimentalEngineWarning`.
  - `auto`: fast-mesh only with a valid approval from `RasEngineQualification`, else native.
- Executable discovery: `engine_path`, then `RAS_COMMANDER_FAST_MESH_EXE`, the installed wheel,
  then `PATH`. Never build, download or install the engine at runtime. Log its path at DEBUG
  only.
- Branch on `FastMeshEngineError.code` (from `fast-mesh-error/v1`), never on the message.
  Return the run manifest unchanged.
- Equivalence is byte equality of the 15 per-area mesh tables
  (`RasEngineQualification.MESH_TABLES`). Only `hec701-exact` is qualifiable here, and
  `auto` never selects `ras2025-exact`.
- Thread count (`threads=` / `FAST_MESH_THREADS`): from `ras-commander-fast-mesh 0.1.1`,
  fast-mesh defaults to `min(4, logical CPUs)` when `FAST_MESH_THREADS` is unset. Pass
  `threads=N` to `GeomMeshEngine.build_mesh` (fast-mesh engine only; sets `FAST_MESH_THREADS`
  for the subprocess only without mutating `os.environ`) or set `FAST_MESH_THREADS` to override
  it (on `0.1.0`, set `FAST_MESH_THREADS=4` on hosts with 4 or more cores, fewer on smaller
  hosts). Four threads is typically the best balance of performance and efficiency (typical,
  not universal; measured on an 8-core Windows host: `84%–98%` of 8-thread speed, `36%–44%`
  parallel efficiency vs `19%–26%` at 8 threads, because triangulation and HDF5 library writes
  are serialized while HDF5 chunk precompression runs in parallel). The 15 geometry HDF mesh
  tables are deterministic across thread counts (verified byte-identical across 1, 2, 4, 6,
  and 8 threads on the 6-area eBFE benchmark; HDF5 timestamps vary per run).
- Agents recommend `RasEngineQualification.validate_mesh` before relying on fast-mesh,
  keep native as the default unless an approval exists, and suggest an issue or PR, with
  the gap report, for any gap (see the root `AGENTS.md`, "Experimental Engines").

## Experimental Geometry Preprocessor (`ras-preprocess` / `fast-preprocess`)

- Native HEC-RAS remains the default geometry preprocessor (`engine="native"`). Qualify
  each model with `GeomPreprocessor.validate_rust_equivalence()` before relying on
  `ras-preprocess` (`compute_rust_experimental` or `engine="rust"|"auto"`).
- Thread count (`threads=` / `--threads N` — supported by `compute_rust_experimental()` and
  `validate_rust_equivalence()`, not `run_geometry_preprocessor(engine="rust"|"auto")`):
  follow the canonical policy in the root `AGENTS.md` ("Experimental Engines") — typically
  `threads=6` single-job on 8+ core hosts, or `threads=4` for concurrent batches, small
  (`< 50k`-cell), or modification-heavy models (`docs/native-preprocess-engine.md#preprocess-thread-scaling`).

## Critical Geometry Rules

- HEC-RAS geometry files use fixed-width numeric formatting.
- Standard numeric formatting is 8-character fields with 10 values per line.
- Count declarations can describe pairs rather than raw scalar count. Interpret them carefully before reading or writing.
- Preserve exact river, reach, and river-station identifiers. They are case-sensitive and must match the source file.
- Respect the HEC-RAS cross-section point-count limit (500) when modifying cross sections.
- Respect the Manning's n block limit of 20 per cross section (`GeomCrossSection.MAX_MANNINGS_N_BLOCKS`). HEC-RAS 6.6 rejects 21+ blocks at compute time.
- Create or preserve `.bak` backups before destructive writes.

## Modification Rules

- Use existing parser and formatter helpers rather than hand-rolling string slicing.
- Keep bank stations explicit when writing cross-section geometry.
- When changing HTAB or geometry settings, preserve nearby formatting conventions and required terminators.
- Write only record keys HEC-RAS reads; check the release's `Ras.exe` keyword table
  or a native geometry before adding one. HEC-RAS 7.0.2 facts verified by native runs:
  - Cross-section HTAB is one record, `XS HTab Starting El and Incr=start,incr, count `,
    after `XS Rating Curve=`. `HTAB Starting El and Incr=` / `HTAB Number of Points=`
    are not HEC-RAS keys and are ignored; `set_xs_htab_params` migrates them.
  - Structure HTab records, in order: `BC HTab FreeFlow Pts=`, `BC HTab Sub Flow Curves=`,
    `BC HTab Sub Flow Pts=` (curve-point counts), `BC HTab HWMax=`, `BC HTab TWMax=`,
    `BC HTab MaxFlow=`, then `BC Use User HTab Curves=` and `BC User HTab FreeFlow(D)=` /
    `BC User HTab Sub Curve(D)=`, which describe user-entered rating curves, not counts.
    `BC Use User HTab Curves=-1` without a user free-flow curve of 2+ points is rejected.
  - Culvert record fields 7 and 8 are `Chart #` and `Scale#` (`ChartID`/`ScaleID`;
    `InletType`/`OutletType` are deprecated aliases).
  - A blank fixed-width field (for example an unset culvert-deck low chord) is a missing
    value, not an absent one: read it as NaN and write it back as blanks.
  - `Structures/Attributes` has one row per bridge/culvert, inline, lateral (type 6
    section) and connection; `Structures/Property Tables` exist for bridges and culverts only.
- Prefer geometry-specific helper classes over direct text surgery when an existing helper already handles the section.

## Common Use Cases

- Cross-section extraction and modification: `GeomCrossSection`
- Text-only 1D footprints from cross-section endpoints: `GeomParser.get_1d_footprint()`
- 2D flow area settings and storage curves: `GeomStorage`
- SA/2D connections and laterals: `GeomLateral`
- Structure geometry and metadata: `GeomBridge`, `GeomInlineWeir`, `GeomCulvert`
- Culvert GIS reconstruction / hydraulic-validity checks: `GeomCulvertGIS`
- HTAB optimization from results: `GeomHtab`

## 1D authoring: vertical faces, ineffective records, reaches, junctions

- `GeomCrossSection.set_station_elevation` accepts two consecutive points at one
  station (a vertical face) and writes them in the given order. Stations must be
  non-decreasing as supplied; decreases and a third point at one station raise
  before writing. Input is not re-sorted. A bank snap moves both face points.
- `GeomCrossSection.set_ineffective_flow` creates a missing `#XS Ineff=` record
  directly after the `#Mann=` data (after `Levee=` when present), before
  `Bank Sta=`. Header: `#XS Ineff= 2 , 0` (normal, exactly two rows) or
  `#XS Ineff= N ,-1` (blocked, finite ascending non-overlapping rows), then
  8-character triplets and `Permanent Ineff=` with right-aligned `T`/`F`.
  Fields use the shortest text that fits (`210`, `81.9`, `952.5518`), as HEC-RAS
  writes them. Recreating a removed native record is byte-exact.
- `GeomNetwork.add_reach` appends `River Reach=<river:16>,<reach:16>`,
  `Reach XY= n` (16-character fields, two points per line), `Rch Text X Y=`,
  `Reverse River Text= 0`, a blank line, then node blocks each followed by a
  blank line. It inserts after the last reach, before `Storage Area=`,
  `Connection=`, `LCMann` or the global settings records, and appends to an
  existing `User Specified Reach Order=` list.
- `GeomNetwork.add_junction` writes `Junct Name=<name:16>`,
  `Junct Desc=<text>, f1 , f2 , f3 ,f4`, `Junct X Y & Text X Y=`, `Up River,Reach=`
  / `Dn River,Reach=` (`<river:16>,<reach>` unpadded), and one `Junc L&A=len,angle`
  per reach on the multi-reach side, before all reach blocks. Only confluences
  and flow splits are accepted. `get_junctions` reads the blocks back.
- Removing a reach and junction from `JunctionHydraulics.g02` (6.30) or
  `Manning'snCalibra.g01` (6.50) and re-adding them reproduces the file byte for
  byte. HEC-RAS 7.0.2 geometry preprocessing accepted authored vertical faces,
  created ineffective records and a re-authored reach plus junction
  (`tests/test_geom_1d_authoring.py`, opt-in integration test).

## Packed refinement-region audits

- `GeomMesh.audit_domain_containment()` assembles refinement rings by containment,
  preserving holes, disjoint shells and islands without changing coordinates.
  Parts offsets are local to each feature's Info point range; malformed spans
  raise instead of silently dropping or truncating rings.

## Culvert GIS Validation (`GeomCulvertGIS`)

Reconstruct and validate culvert placement from geometry; complements `GeomCulvert`
(plain-text record authoring). All static.

- **1D inline culverts** (`reconstruct_barrels`, `validate_placement`): a 1D culvert has
  no stored GIS line; the barrel is *reconstructed* from the bounding XS GIS cut lines +
  culvert US/DS stations + `US Distance` + reach lengths (one per-barrel reach-length
  basis). Accuracy ~mean 2.6% vs HEC-RAS, so the length check is an informational
  `REVIEW`. `validate_placement` runs: invert vs the **local bed under the opening**
  (not a far-off XS minimum), HDS-5 entrance/exit-loss guidance, and the length indicator.
  The `US Distance` (trailing field of each plain-text `Culvert=` / `Multiple Barrel Culv=`
  record) is exposed by `GeomCulvert.get_culverts` as the `UsDistance` column and preserved
  by `set_culverts` -- it is a float (do not treat it as the integer chart number).
- **2D connection culverts** (`mesh_cell_min_from_terrain`, `validate_2d_inverts`): for a
  culvert/structure end on a SA/2D connection, the relevant streambed is the minimum
  terrain elevation of the nearest 2D mesh cell. Computed **directly from the terrain
  raster** (rasterio zonal-min over the `HdfMesh` cell polygon), so it needs no 2D
  hydraulic-table preprocessor (a generated mesh is still required). `all_touched=False`
  by default (pixel-center; `True` understates a minimum). Off-mesh points (beyond
  `max_dist_to_cell`) report `OFF_MESH`. Requires `rasterio`.
- 2D SA/2D connection culverts DO store explicit per-barrel GIS endpoint coordinates
  (`Connection Culv=` + `Conn Culvert Barrel=` + a packed `US_x US_y DS_x DS_y` line), so
  for 2D the +/-1% GIS-length rule is exact. 1D inline culverts do not store a GIS line.

## SA/2D Connection Culvert Authoring (`GeomLateral`)

- `get_connection_culverts(geom, connection_name)` reads the `Connection Culv=` group(s)
  on a connection -> one row per barrel (shape/dims/inverts/loss + per-barrel US/DS
  stations and GIS endpoint coordinates). `set_connection_culverts(geom, connection_name,
  culverts)` authors/replaces them (list of group dicts, each with a `barrels` list of
  `us_xy`/`ds_xy`); stations default to the connection-line projection of the barrel
  midpoint. Format verified against production LA LWI 2D models and the authored output
  confirmed to compute in HEC-RAS.
- Record layout: per group `Connection Culv=Shape,Rise,Span,Length,n,Ke,Kex,Chart,Scale,
  USinv,DSinv,NumBarrels,Name, 0 ,` then an 8-char fixed-width station line (one US/DS pair
  per barrel), then per barrel `Conn Culvert Barrel=<id>,<name>,2` + a 16-char fixed-width
  `US_x US_y DS_x DS_y` line, then `Conn Culv Bottom n=`. The 3 `Conn HTab` lines appear
  ONCE after the last group. Coordinate lines may be fixed-width *packed* (no delimiter) ->
  parse by column (`_parse_fw_floats`).
- `set_connection_culverts` warns when a barrel's GIS endpoint distance differs from the
  entered `Length` by > 1% (HEC-RAS may reject it).

## Pump Stations (`GeomPump`)

- `get_pump_stations(geom)` returns one row per `Pump Station=` block with endpoints, `TWMin`, and parsed `Groups` (pump `centerline` pairs, `hq_curve` pairs). `add_pump_station(...)` and `remove_pump_station(...)` edit plain-text geometry only; they never invoke HEC-RAS, so native preprocessing and hydraulic acceptance remain separate verification steps.
- Tables are fixed-width: centerline `Pump Station Group Pump Centerline= n` has 16-character columns, two pairs per row; `Pump Station Group HQ= n` has 8-character columns, five pairs per row. Each counted row must be table data holding exactly the declared values; a header or other record appearing early, or extra values, raises `ValueError` before any edit.
- Text uses the geometry's own encoding (strict UTF-8, else CP1252), for both name lookup and serialization; field widths are validated in encoded bytes. The full CRLF payload is encoded before the file is touched and published with `_replace_ras_bytes`; `create_backup` keeps a `.bak`. The terminal-newline state is preserved, and `Pump Station=` or trailer keys inside `BEGIN DESCRIPTION` blocks are ignored.
- An empty `centerline` list means no stored GIS line, so `Groups` from `get_pump_stations` can be passed back to `add_pump_station`. A `None` `from_location`/`to_location` raises `ValueError`; `reference=None` writes the blank reference record.

## Deleting geometry objects

- Delete methods: `GeomBridge.delete_bridges` (Type 3), `GeomInlineWeir.delete_inline_structures`
  (Type 5), `GeomLateral.delete_lateral_structures` (Type 6), `GeomLateral.delete_connection`,
  `GeomStorage.delete_storage_areas` (non-2D), `GeomStorage.delete_2d_flow_areas`,
  `GeomBcLines.delete_bc_line`, `GeomBcLines.delete_unassigned_bc_lines` (hash-bound, clones only).
- Node and area deletes prove the block extent from record grammar and raise before writing on an
  unknown record, an absent or wrong-type object, or a remaining reference. Never leave a dangling
  reference: delete referencing objects first (laterals and connections before areas, boundary
  conditions before structures).
- `BEGIN DESCRIPTION` ... `END DESCRIPTION` text is never read as records by the bridge,
  inline-structure, lateral, connection, storage-area and 2D-area deletes; an unterminated
  description is refused.
- Plan and unsteady file descriptions (plain, `FILE` and `BOUNDARY`) are also read as text by
  every delete; an unterminated one is refused.
- Flow-file references refused: storage and 2D areas in unsteady `Boundary Location=` (field 6),
  `Initial Storage Elev=` and `Elev Controlled Gate Stage Diff=`; connections in unsteady
  `Boundary Location=` (field 5) and plan `Breach Loc=`.
- The geometry is rewritten with CRLF line endings (an LF or mixed-ending file comes back as CRLF)
  and compared in full with the expected lines; plan edits keep every other byte.
- Plan and unsteady files: bridge deletion edits neither; inline-structure deletion removes plan
  breach blocks; 2D flow area deletion removes plan `UNET D2 Name=` sections. Unsteady boundary
  conditions and initial storage elevations are refused, not edited: remove them with
  `RasUnsteady.delete_boundary` / `RasUnsteady.set_initial_conditions`.
- Preprocess the geometry again after any delete; the geometry HDF keeps the removed objects.

## Land Cover Manning's n Override Architecture

HEC-RAS resolves per-cell Manning's n through a layered override hierarchy:

1. **Sidecar HDF Variables** — authoritative base n-values per class
2. **LCMann Table= (plain text .g##)** — optional base overrides; the
   integer is the number of following base-table rows
3. **LCMann Region Table=** — optional per-region calibration overrides
4. **Geometry HDF Calibration Table** — final preprocessed values (NaN = use sidecar)

`LCMann Table=0` means no overrides are defined and must not be followed by
base-table rows. When overrides are present, the header count must equal the
number of emitted rows; HEC-RAS 7.0 otherwise ignores those rows. NaN in the
calibration table can be normal for an actually empty override table because
HEC-RAS reads the sidecar directly. There is no 16-class limit.

See `.claude/rules/hec-ras/land-cover-mannings-n.md` for full documentation.

## Testing

- Validate geometry changes against real `.g##` files.
- Re-run geometry preprocessing or model execution when a change can affect HEC-RAS interpretation.

## Packed polyline audit offsets

- `GeomMesh.audit_domain_containment()` uses feature-local offsets for packed
  polylines, valid when every part lies within the feature's point count.
  Legacy global offsets remain supported when the complete feature reconciles
  exactly; individual parts never guess their offset convention by numeric
  overlap. Invalid or truncated spans raise.

## Reference features

- `GeomReferenceFeatures.add_reference_points` writes native `Reference Point Name=`
  (40-byte padded field) and `Reference Point Position=X,Y` before LCMann. It keeps
  literal names, validates finite coordinates and duplicate names before writing,
  and uses atomic geometry writes with preserved numbered backups. Names may
  contain commas (the name is its own record; HEC-RAS 6.6 computes such points);
  `=`, CR/LF and control characters, and names over 40 bytes, are refused.
- `get_reference_points` reads only native records. IC Points are separate initial
  condition features; even old `IC Point Name=Reference Point ...` records are left
  untouched and excluded. No automatic migration or prefix insertion occurs.
- Both point APIs retain their signatures. Callers migrating old IC-authored gauges
  must explicitly supply the intended native names/coordinates. A text round trip
  is not sufficient: check mesh membership, preprocess and compute a new plan, then
  inspect `HdfBndry.get_reference_points` and `HdfResultsXsec.get_ref_points_timeseries`.
- Reference-line authoring validates field widths, finite coordinates and duplicate
  names. The getter uses the strict fixed-width parser and rejects truncated data.
  Native point blocks are recognised as insertion boundaries. Preserve vertex order
  and signed stored flow. The add method does not establish mesh membership or area
  semantics; computation/geometry validation remains necessary.
- Reference Areas have no authoring/reading API in this module; do not substitute
  storage areas or calibration regions. That is a separate feature gap.
- Notebook 207 demonstrates native point/line authoring, in-mesh checks and a
  one-day RasCmdr computation in a separate destination, followed by HDF reads.

Native Reference Point blocks terminate connection ownership/rewrite slices. Preserve
them in all connection editing paths. GeomProjection transforms their Position
records alongside IC Point Position; the two feature types remain distinct.
