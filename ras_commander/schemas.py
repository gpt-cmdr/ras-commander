"""
schemas.py -- canonical, declarative column contracts for ras-commander's public DataFrames.

This module is the **single source of truth** for stable public DataFrame columns,
including project frames attached to a :class:`RasPrj` instance
(``plan_df`` / ``geom_df`` / ``boundaries_df`` / ``rasmap_df``), fixed-schema
exports such as cross-section points, and a documented note for HDF result
frames whose columns are only known at runtime.

It is consumed by ``.claude/scripts/generate_api_surface.py`` to emit the machine-readable
agent surface published at ``/ras/llms/api/dataframes.json`` (so LLMs and ras-commander-mcp can
resolve "what columns does ``plan_df`` have?" without scraping rendered HTML).

Why a declarative file rather than re-deriving columns from construction code: the construction
methods (``RasPrj.get_plan_entries`` / ``get_geom_entries`` / ``get_boundary_conditions``, and
``_rasmap_schema.create_rasmap_dataframe``) remain the **runtime authority** and may
add extra, project-specific columns beyond this stable core. Pinning the documented contract here
gives agents a stable, reviewable schema and one place to update when a frame's columns change.
Where a frame is built from a static shape (``rasmap_df``), the generator cross-checks this
contract against the live construction and flags drift.

Each entry of :data:`DATAFRAME_SCHEMAS`:
    description   -- one-line summary of the frame
    accessor      -- how a caller obtains the frame
    source        -- the construction site (for maintainers)
    columns       -- list of {name, dtype, description} for the STABLE core columns
    extra_columns -- True if additional project-parsed columns may appear at runtime
    dynamic       -- True if the full column set is only knowable at runtime (HDF frames)
"""

# Schema contract version -- bump when the documented column surface changes meaningfully.
SCHEMA_VERSION = "1.47"

_GEOMETRY_ASSOCIATION_COLUMNS = [
    {"name": "geom_number", "dtype": "str", "description": "Normalized geometry identifier."},
    {"name": "geom_path", "dtype": "str", "description": "Plain-text geometry path."},
    {"name": "geom_hdf_path", "dtype": "str", "description": "Expected compiled geometry HDF path."},
    {"name": "geom_hdf_exists", "dtype": "bool", "description": "Whether the compiled geometry HDF exists."},
    {"name": "plan_numbers", "dtype": "tuple[str, ...]", "description": "Plans that reference this geometry."},
    {"name": "has_2d_mesh", "dtype": "bool | None", "description": "Project metadata indication that the geometry contains a 2D flow area."},
    {"name": "has_spatial_mannings", "dtype": "bool", "description": "Whether geometry text contains a non-empty base or regional LCMann definition."},
    *[
        column
        for layer, description in (
            ("terrain", "terrain"),
            ("landcover", "land-cover/Manning's n"),
            ("infiltration", "infiltration"),
            ("sediment_soils", "sediment bed-material"),
        )
        for column in (
            {"name": f"{layer}_associated", "dtype": "bool", "description": f"Whether the geometry HDF stores a {description} association."},
            {"name": f"{layer}_raw_filename", "dtype": "str | None", "description": f"Raw HEC-RAS {description} filename attribute."},
            {"name": f"{layer}_layer_name", "dtype": "str | None", "description": f"Stored HEC-RAS {description} layer name."},
            {"name": f"{layer}_hdf_path", "dtype": "str | None", "description": f"Resolved {description} HDF path."},
            {"name": f"{layer}_path_exists", "dtype": "bool", "description": f"Whether the resolved {description} path exists."},
        )
    ],
    {"name": "inspection_status", "dtype": "str", "description": "available, missing_hdf, or failed."},
    {"name": "inspection_error", "dtype": "str | None", "description": "Geometry-HDF inspection diagnostic."},
]

DATAFRAME_SCHEMAS = {
    "geometry_pump_stations": {
        "description": (
            "Plain-text HEC-RAS Pump Station= records parsed from a .g## geometry file, "
            "including endpoints, TWMin, group/pump counts, and per-group pump/centerline/HQ dicts."
        ),
        "accessor": "GeomPump.get_pump_stations(geom_file)",
        "source": "ras_commander.geom.GeomPump.GeomPump.get_pump_stations()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "Name", "dtype": "str", "description": "Unpadded pump station name (up to 16 characters)."},
            {"name": "X", "dtype": "float | None", "description": "Station schematic X coordinate."},
            {"name": "Y", "dtype": "float | None", "description": "Station schematic Y coordinate."},
            {"name": "FromRiver", "dtype": "str", "description": "Inlet 1D river name, or empty string."},
            {"name": "FromReach", "dtype": "str", "description": "Inlet 1D reach name, or empty string."},
            {"name": "FromRS", "dtype": "str", "description": "Inlet 1D river station, or empty string."},
            {"name": "FromArea", "dtype": "str", "description": "Inlet storage area or 2D flow area name, or empty string."},
            {"name": "FromPipeNode", "dtype": "str", "description": "Inlet pipe network node name, or empty string."},
            {"name": "ToRiver", "dtype": "str", "description": "Outlet 1D river name, or empty string."},
            {"name": "ToReach", "dtype": "str", "description": "Outlet 1D reach name, or empty string."},
            {"name": "ToRS", "dtype": "str", "description": "Outlet 1D river station, or empty string."},
            {"name": "ToArea", "dtype": "str", "description": "Outlet storage area or 2D flow area name, or empty string."},
            {"name": "ToPipeNode", "dtype": "str", "description": "Outlet pipe network node name, or empty string."},
            {"name": "ReferenceRiver", "dtype": "str", "description": "Reference 1D river name, or empty string."},
            {"name": "ReferenceReach", "dtype": "str", "description": "Reference 1D reach name, or empty string."},
            {"name": "ReferenceRS", "dtype": "str", "description": "Reference 1D river station, or empty string."},
            {"name": "ReferenceArea", "dtype": "str", "description": "Reference storage or 2D area name, or empty string."},
            {"name": "ReferencePipeNode", "dtype": "str", "description": "Reference pipe network node name, or empty string."},
            {"name": "TWMin", "dtype": "float | None", "description": "Optional minimum tailwater elevation."},
            {"name": "NumGroups", "dtype": "int", "description": "Number of Pump Station Group= blocks in the station."},
            {"name": "NumPumps", "dtype": "int", "description": "Total number of Pump Station Group Pump= entries across all groups."},
            {"name": "Groups", "dtype": "list[dict]", "description": "Parsed pump group dicts with name, widths, pumps (including 16-char XY centerlines), and 8-char HQ curves."},
        ],
    },
    "mesh_cell_property_batch": {
        "description": (
            "Frame in each (mesh_name, frame) cell-property iterator pair, in source "
            "cell/point order. Values retain source elevation/volume units and vertical "
            "datum; no coordinates or CRS transformation. Missing datasets yield an empty "
            "three-column object frame; present tables with no rows yield no columns, "
            "matching the original full-table getter. Dtypes below describe nonempty frames."
        ),
        "accessor": "HdfMesh.iter_mesh_cell_property_tables(hdf_path, mesh_name=None, batch_cells=65536)",
        "source": "ras_commander.hdf.HdfMesh.HdfMesh.iter_mesh_cell_property_tables()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "Cell ID", "dtype": "int64", "description": "Zero-based source mesh-local cell ID, including stored ghost ranges."},
            {"name": "Elevation", "dtype": "float64", "description": "Stored elevation in the source length units and vertical datum."},
            {"name": "Volume", "dtype": "float64", "description": "Stored volume in the source volume units."},
        ],
    },
    "geometry_breaklines": {
        "description": "Authored geometry-text breaklines, source coordinates and units; CRS unset.",
        "accessor": "GeomStorage.get_breaklines(geom_file)",
        "source": "ras_commander.geom.GeomStorage.GeomStorage.get_breaklines()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {
                "name": "Name",
                "dtype": "str",
                "description": "Unpadded authored name, in file order."
            },
            {
                "name": "cell_size_min",
                "dtype": "float | None",
                "description": "Stored minimum cell spacing; None for a blank field."
            },
            {
                "name": "cell_size_max",
                "dtype": "float | None",
                "description": "Stored maximum cell spacing; None for a blank field."
            },
            {
                "name": "declared_points",
                "dtype": "int",
                "description": "Declared vertex count, validated against the packed payload."
            },
            {
                "name": "geometry",
                "dtype": "LineString",
                "description": "Ordered authored vertices; degenerate blocks are named in attrs.skipped_degenerate."
            }
        ]
    },
    "geometry_2d_computation_points": {
        "description": "Authored 2D seed points from geometry text, source coordinates and units; CRS unset.",
        "accessor": "GeomStorage.get_2d_computation_points(geom_file)",
        "source": "ras_commander.geom.GeomStorage.GeomStorage.get_2d_computation_points()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {
                "name": "flow_area",
                "dtype": "str",
                "description": "Exact unpadded storage-area name."
            },
            {
                "name": "point_index",
                "dtype": "int",
                "description": "Zero-based point index local to the area, in file order."
            },
            {
                "name": "geometry",
                "dtype": "Point",
                "description": "Authored seed point; not a compiled mesh cell. All declarations are retained in attrs.declared_counts."
            }
        ]
    },
    "rust_preprocess_equivalence": {
        "description": (
            "EXPERIMENTAL. One row per 2D flow-area dataset compared between a native HEC-RAS "
            "geometry HDF and the Rust preprocessor's geometry HDF, from the equivalence harness. "
            "Values keep the datasets' own units; tolerances are absolute in those units."
        ),
        "accessor": "GeomPreprocessor.validate_rust_equivalence(project, geom, work_dir=...).to_dataframe()",
        "source": "ras_commander.geom._rust_preprocess.RustEquivalenceReport.to_dataframe()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "area", "dtype": "str", "description": "2D flow area name, or the component group of a non-2D row: '1d', 'connectivity', 'pipes' or 'pumps'."},
            {"name": "dataset", "dtype": "str", "description": "Dataset path below the area group for 2D rows (e.g. 'Faces Area Elevation Values' or 'Infiltration/Curve Number'); for component rows the full HDF path, or a group path ending in ' (attributes)' for a group-attribute comparison."},
            {"name": "category", "dtype": "str", "description": "'product' (a preprocessing output), 'input' (topology and other datasets neither side should change) or 'carried' (a Stage 2 family dataset the engine does not compute; listed as not compared and outside the verdict)."},
            {"name": "status", "dtype": "str", "description": "'bitwise', 'within_tolerance', 'matches_other_native_run', 'expected_difference' (explained by a known HEC-RAS defect the engine follows the fix of, such as V-1 against native 7.0.1), 'not_compared' (a carried dataset the engine does not write; coverage evidence outside the verdict), 'different', 'missing_native' or 'missing_rust'."},
            {"name": "passed", "dtype": "bool", "description": "Whether the dataset counts as equivalent."},
            {"name": "dtype", "dtype": "str", "description": "Stored dtype of the Rust dataset."},
            {"name": "values", "dtype": "int64", "description": "Number of values compared."},
            {"name": "n_different", "dtype": "int64", "description": "Values that are not bitwise equal."},
            {"name": "max_abs_diff", "dtype": "float64", "description": "Largest absolute difference, in dataset units; inf for shape or row-count mismatches."},
            {"name": "max_ulp", "dtype": "int64", "description": "Largest float32 units-in-the-last-place distance (0 for non-float32 datasets)."},
            {"name": "id_kind", "dtype": "str", "description": "'cell', 'face', 'facepoint' or 'row': what ids_different indexes."},
            {"name": "n_ids_different", "dtype": "int64", "description": "Cells, faces or face points with any difference (Info/Values tables are compared per owner)."},
            {"name": "ids_different", "dtype": "list[int]", "description": "First differing IDs, up to max_ids."},
            {"name": "tolerance", "dtype": "float64 | None", "description": "Absolute tolerance applied; None means bitwise."},
            {"name": "labels", "dtype": "list[str]", "description": "Known native behaviours bearing on the dataset (D-4, D-5, L-1, N-1/N-2) and alternate-native-run matches."},
        ],
    },
    "taudem_streams": {
        "description": "TauDEM StreamNet stream links, one row per link, in the DEM CRS.",
        "accessor": "RasTauDem.delineate(dem_path, dest_folder).streams",
        "source": "ras_commander.terrain.RasTauDem.RasTauDem.delineate()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "LINKNO", "dtype": "int64", "description": "TauDEM link id."},
            {"name": "DSLINKNO", "dtype": "int64", "description": "Downstream link id; -1 at an outlet."},
            {"name": "USLINKNO1", "dtype": "int64", "description": "First upstream link id; -1 at a headwater."},
            {"name": "USLINKNO2", "dtype": "int64", "description": "Second upstream link id; -1 when absent."},
            {"name": "strmOrder", "dtype": "int64", "description": "Strahler order."},
            {"name": "Length", "dtype": "float", "description": "Link length in DEM horizontal units."},
            {"name": "Slope", "dtype": "float", "description": "Link drop over length (dimensionless)."},
            {"name": "DSContArea", "dtype": "float", "description": "Contributing area at the link outlet, DEM horizontal units squared."},
            {"name": "contributing_area_sqmi", "dtype": "float", "description": "DSContArea in square miles."},
            {"name": "geometry", "dtype": "LineString", "description": "Link line; its first vertex is the link outlet."},
        ],
    },
    "subdomain_breakout_checks": {
        "description": "Checks of planned or authored subdomain breakouts; blocking rows stop apply_breakouts.",
        "accessor": "RasSubdomain.plan_breakouts(...).checks / RasSubdomain.validate_breakouts(breakout_set)",
        "source": "ras_commander.subdomain._breakouts",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "subdomain_id", "dtype": "str", "description": "Subdomain, or '*' for a plan-wide check."},
            {"name": "check", "dtype": "str", "description": "Check name, for example breakout_preflight, preprocess, bc_line:<name>."},
            {"name": "passed", "dtype": "bool", "description": "Whether the check passed."},
            {"name": "blocking", "dtype": "bool", "description": "True when a failed check blocks authoring."},
            {"name": "detail", "dtype": "str", "description": "Human-readable evidence."},
        ],
    },
    "subdomain_compute_runs": {
        "description": "One row per computed subdomain breakout.",
        "accessor": "RasSubdomain.compute_subdomains(breakout_set)",
        "source": "ras_commander.subdomain._breakouts.compute_subdomains()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "subdomain_id", "dtype": "str", "description": "Subdomain."},
            {"name": "tier", "dtype": "int", "description": "Tier it ran in."},
            {"name": "plan_number", "dtype": "str", "description": "Child plan in the working project."},
            {"name": "success", "dtype": "bool", "description": "Plan computed."},
            {"name": "tier_wall_clock_s", "dtype": "float", "description": "Wall clock of the tier's compute_parallel call, s."},
            {"name": "plan_hdf_path", "dtype": "str", "description": "Child plan HDF."},
        ],
    },
    "subdomain_parent_comparison": {
        "description": "Per-subdomain comparison of a computed breakout with the parent on the same cells and outlet faces.",
        "accessor": "RasSubdomain.compare_to_parent(breakout_set, parent_plan_hdf_path)",
        "source": "ras_commander.subdomain._breakouts.compare_to_parent()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "subdomain_id", "dtype": "str", "description": "Subdomain."},
            {"name": "status", "dtype": "str", "description": "compared or no results."},
            {"name": "cells", "dtype": "int", "description": "Child cells."},
            {"name": "cells_matched_to_parent", "dtype": "int", "description": "Child cells whose centre matches a parent cell."},
            {"name": "wet_cells_compared", "dtype": "int", "description": "Cells wet above the depth threshold in both."},
            {"name": "wse_diff_p50_ft", "dtype": "float", "description": "Median absolute maximum-WSE difference, ft."},
            {"name": "wse_diff_p95_ft", "dtype": "float", "description": "95th percentile, ft."},
            {"name": "wse_diff_p99_ft", "dtype": "float", "description": "99th percentile, ft."},
            {"name": "wse_diff_max_ft", "dtype": "float", "description": "Largest absolute difference, ft."},
            {"name": "wse_diff_mean_ft", "dtype": "float", "description": "Mean signed difference (child minus parent), ft."},
            {"name": "wet_extent_iou", "dtype": "float", "description": "Intersection over union of the wet cells."},
            {"name": "outlet_peak_parent_cfs", "dtype": "float", "description": "Parent peak flow across the outlet split line."},
            {"name": "outlet_peak_child_cfs", "dtype": "float", "description": "Child outlet BC peak flow."},
            {"name": "outlet_peak_diff_pct", "dtype": "float", "description": "Peak difference, percent."},
            {"name": "outlet_peak_time_diff_h", "dtype": "float", "description": "Child minus parent peak time, h."},
            {"name": "outlet_volume_diff_pct", "dtype": "float", "description": "Event volume difference, percent."},
            {"name": "outlet_nse", "dtype": "float", "description": "Nash-Sutcliffe efficiency of the child outlet against the parent."},
        ],
    },
    "subdomain_split_lines": {
        "description": "Accepted normal-depth split lines, one per TauDEM pour point; per-event metrics carry an _<event> suffix.",
        "accessor": "RasSubdomain.find_split_lines(...).split_lines",
        "source": "ras_commander.subdomain.RasSubdomain.RasSubdomain.find_split_lines()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "split_line_id", "dtype": "int64", "description": "TauDEM LINKNO of the pour point."},
            {"name": "also_link_ids", "dtype": "list[int]", "description": "Other pour points whose chosen line is the same set of faces."},
            {"name": "walk_step", "dtype": "int", "description": "Walk-up step of the chosen line (0 at the link outlet)."},
            {"name": "distance_up_ft", "dtype": "float", "description": "Distance up the link from its outlet, ft."},
            {"name": "seed_face_id", "dtype": "int", "description": "Face the channel crosses where the line grew from."},
            {"name": "face_ids", "dtype": "list[int]", "description": "Parent faces of the line, bank to bank."},
            {"name": "face_signs", "dtype": "list[float]", "description": "+1 where the stored face normal points downstream, else -1."},
            {"name": "line_length_ft", "dtype": "float", "description": "Sum of face lengths, ft."},
            {"name": "downstream_x", "dtype": "float", "description": "Unit downstream direction, x."},
            {"name": "downstream_y", "dtype": "float", "description": "Unit downstream direction, y."},
            {"name": "link_slope", "dtype": "float", "description": "TauDEM link slope."},
            {"name": "normal_depth_slope", "dtype": "float", "description": "Mean best-fit normal-depth friction slope over the events."},
            {"name": "contributing_area_sqmi", "dtype": "float", "description": "Area of the link's upstream catchments, sq mi."},
            {"name": "contributing_inside_fraction", "dtype": "float", "description": "Share of that area inside the parent mesh."},
            {"name": "labels", "dtype": "list[str]", "description": "Information labels: SHARED_LINE, CONTRIBUTING_AREA_EXTENDS_PAST_MESH."},
            {"name": "geometry", "dtype": "LineString", "description": "Line along the parent faces, parent CRS."},
        ],
    },
    "subdomain_split_candidates": {
        "description": "Every scored walk-up step and event of the split-line search, with the criteria it failed.",
        "accessor": "RasSubdomain.find_split_lines(...).candidates",
        "source": "ras_commander.subdomain.RasSubdomain.RasSubdomain.find_split_lines()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "split_line_id", "dtype": "int64", "description": "TauDEM LINKNO of the pour point."},
            {"name": "event", "dtype": "str", "description": "Event label (plan ShortID)."},
            {"name": "walk_step", "dtype": "int", "description": "Walk-up step."},
            {"name": "distance_up_ft", "dtype": "float", "description": "Distance up the link, ft."},
            {"name": "seed_face_id", "dtype": "int", "description": "Seed face."},
            {"name": "face_count", "dtype": "int", "description": "Faces in the line."},
            {"name": "line_length_ft", "dtype": "float", "description": "Line length, ft."},
            {"name": "closed", "dtype": "bool", "description": "Both banks closed on the wet edge."},
            {"name": "link_slope", "dtype": "float", "description": "TauDEM link slope."},
            {"name": "peak_flow", "dtype": "float", "description": "Peak native flow across the line, ft3/s."},
            {"name": "line_volume", "dtype": "float", "description": "Net event volume across the line, ft3."},
            {"name": "reverse_fraction", "dtype": "float | None", "description": "Upstream share of gross volume."},
            {"name": "best_slope", "dtype": "float | None", "description": "Best single normal-depth slope."},
            {"name": "rmse_ft", "dtype": "float | None", "description": "Stage RMSE at the best slope, ft."},
            {"name": "peak_error_ft", "dtype": "float | None", "description": "Stage error at the flow peak, ft."},
            {"name": "loop_ft", "dtype": "float | None", "description": "Rising minus falling mean error, ft."},
            {"name": "rmse_bed_slope_ft", "dtype": "float | None", "description": "Stage RMSE at the link slope, ft."},
            {"name": "contributing_outflow", "dtype": "float", "description": "Outward event volume of the contributing area, ft3."},
            {"name": "outflow_share", "dtype": "float | None", "description": "line_volume over contributing_outflow."},
            {"name": "failed_criteria", "dtype": "list[str]", "description": "LINE_OPEN, REVERSE_FLOW, NORMAL_DEPTH_RMSE, NORMAL_DEPTH_PEAK, NORMAL_DEPTH_LOOP, SLOPE_RATIO, OUTFLOW_SHARE, NO_FLOW."},
            {"name": "passes", "dtype": "bool", "description": "No failed criteria in this event."},
            {"name": "chosen", "dtype": "bool", "description": "The accepted step of an accepted split line."},
        ],
    },
    "subdomain_partition": {
        "description": "Nested subdomains of a parent plus the remainder; per-event exchange volumes carry an _<event> suffix.",
        "accessor": "RasSubdomain.build_subdomains(search).subdomains",
        "source": "ras_commander.subdomain.RasSubdomain.RasSubdomain.build_subdomains()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "subdomain_id", "dtype": "str", "description": "Split-line id as text, or 'remainder'."},
            {"name": "split_line_id", "dtype": "int64 | None", "description": "Outlet split line; None for the remainder."},
            {"name": "tier", "dtype": "int", "description": "1 for headwater subdomains; upstream tiers run first."},
            {"name": "role", "dtype": "str", "description": "headwater, downstream or remainder."},
            {"name": "upstream_subdomain_ids", "dtype": "list[str]", "description": "Subdomains whose outlets flow into this one."},
            {"name": "cell_count", "dtype": "int", "description": "Parent cells owned."},
            {"name": "area_sqmi", "dtype": "float", "description": "Area of the owned cells, sq mi."},
            {"name": "footprint_cell_count", "dtype": "int", "description": "Cells of the full traced footprint."},
            {"name": "dropped_area_sqmi", "dtype": "float", "description": "Footprint parts dropped as detached, sq mi."},
            {"name": "labels", "dtype": "list[str]", "description": "CLOSED_EDGE_LEAKAGE, FOOTPRINT_OVERLAP, FOOTPRINT_PARTS_DROPPED, MULTIPART, STRUCTURE_ON_SPLIT_LINE, INTERIOR_SUBDOMAIN, HOLES."},
            {"name": "geometry", "dtype": "Polygon | MultiPolygon", "description": "Union of the owned cells, parent CRS."},
        ],
    },
    "subdomain_cell_owner": {
        "description": "Owning subdomain of every physical parent cell.",
        "accessor": "RasSubdomain.build_subdomains(search).cell_owner",
        "source": "ras_commander.subdomain.RasSubdomain.RasSubdomain.build_subdomains()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "cell_id", "dtype": "int64", "description": "Parent physical cell id."},
            {"name": "subdomain_id", "dtype": "str", "description": "Owning subdomain."},
        ],
    },
    "taudem_catchments": {
        "description": "Polygonized TauDEM StreamNet watershed grid, one row per link.",
        "accessor": "RasTauDem.delineate(dem_path, dest_folder).catchments",
        "source": "ras_commander.terrain.RasTauDem.RasTauDem.delineate()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "LINKNO", "dtype": "int64", "description": "Link whose local catchment this is."},
            {"name": "DSLINKNO", "dtype": "int64", "description": "Downstream link id; -1 at an outlet."},
            {"name": "strmOrder", "dtype": "int64", "description": "Strahler order of the link."},
            {"name": "area", "dtype": "float", "description": "Catchment area, DEM horizontal units squared."},
            {"name": "area_sqmi", "dtype": "float", "description": "Catchment area in square miles."},
            {"name": "geometry", "dtype": "Polygon | MultiPolygon", "description": "Catchment polygon in the DEM CRS."},
        ],
    },
    "geometry_bc_lines": {
        "description": "Authored BC line identities and ordered vertices from plain-text geometry, in file order.",
        "accessor": "GeomBcLines.get_bc_lines(geom_file)",
        "source": "ras_commander.geom.GeomBcLines.GeomBcLines.get_bc_lines()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "name", "dtype": "str", "description": "BC line name with surrounding whitespace removed."},
            {"name": "storage_area", "dtype": "str", "description": "Associated storage-area name with surrounding whitespace removed."},
            {"name": "coordinates", "dtype": "list[tuple[float, float]]", "description": "Ordered (x, y) vertices in source coordinates and units, without CRS inference or rounding."},
            {"name": "coordinate_count", "dtype": "int", "description": "Declared vertex count, validated against the coordinate payload."},
        ],
    },
    "geometry_bc_line_blocks": {
        "description": "Authored BC lines from plain-text geometry, in file order, including lines with no associated area.",
        "accessor": "GeomBcLines.inspect_bc_line_blocks(geom_file)",
        "source": "ras_commander.geom.GeomBcLines.GeomBcLines.inspect_bc_line_blocks()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "name", "dtype": "str", "description": "BC line name with surrounding whitespace removed; unique in the file."},
            {"name": "storage_area", "dtype": "str", "description": "Associated storage-area name; empty when the file leaves it blank."},
            {"name": "coordinates", "dtype": "list[tuple[float, float]]", "description": "Ordered (x, y) vertices in source coordinates and units, without CRS inference or rounding."},
            {"name": "authored_type", "dtype": "str | None", "description": "BC Line Type text when the file stores it; never inferred."},
            {"name": "area_association_status", "dtype": "str", "description": "assigned, or unassigned when storage_area is empty."},
        ],
    },
    "hdf_bc_lines": {
        "description": "Compiled 2D boundary condition lines from geometry or plan HDF. A file without the group returns the same declared columns, the file CRS, and attrs['boundary_condition_lines'] with status not_present_in_hdf and dataset_path.",
        "accessor": "HdfBndry.get_bc_lines(hdf_path)",
        "source": "ras_commander.hdf.HdfBndry.HdfBndry.get_bc_lines()",
        "extra_columns": True,
        "dynamic": True,
        "columns": [
            {"name": "Name", "dtype": "str", "description": "BC line name."},
            {"name": "SA-2D", "dtype": "str", "description": "Associated 2D flow area."},
            {"name": "Type", "dtype": "str", "description": "External or Internal."},
            {"name": "Length", "dtype": "float", "nullable": True, "description": "Line length in model units; present only when the HDF stores it."},
            {"name": "geometry", "dtype": "LineString | MultiLineString", "description": "BC line in the source CRS."},
            {"name": "bc_line_id", "dtype": "int64", "description": "Zero-based position in the HDF."},
        ],
    },
    "geometry_junctions": {
        "description": "1D junction blocks (Junct Name=) from plain-text geometry, in file order.",
        "accessor": "GeomNetwork.get_junctions(geom_file)",
        "source": "ras_commander.geom.GeomNetwork.GeomNetwork.get_junctions()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "name", "dtype": "str", "description": "Junction name with surrounding whitespace removed."},
            {"name": "description", "dtype": "str", "description": "Junct Desc text before the trailing integer flags."},
            {"name": "junction_flags", "dtype": "list[int]", "description": "Up to four trailing Junct Desc integer tokens, in file order, as read (not restricted to 0 and -1); empty when the block has no Junct Desc= record. The writer accepts 0 or -1. In a complete four-flag record the first is -1 for momentum and the last is -1 for unsteady junction hydraulics."},
            {"name": "x", "dtype": "float", "description": "Junction X in source coordinates."},
            {"name": "y", "dtype": "float", "description": "Junction Y in source coordinates."},
            {"name": "text_x", "dtype": "float", "description": "Label X in source coordinates."},
            {"name": "text_y", "dtype": "float", "description": "Label Y in source coordinates."},
            {"name": "upstream", "dtype": "list[tuple[str, str]]", "description": "(river, reach) of reaches flowing into the junction."},
            {"name": "downstream", "dtype": "list[tuple[str, str]]", "description": "(river, reach) of reaches flowing out of the junction."},
            {"name": "lengths", "dtype": "list[float]", "description": "Junc L&A lengths across the junction, in file order."},
            {"name": "angles", "dtype": "list[float | None]", "description": "Junc L&A angles in degrees; None when blank."},
        ],
    },
    "mesh_geometry_inventory": {
        "description": "Read-only exact identities of native 2D geometry datasets; no hydraulic acceptance.",
        "accessor": "HdfMesh.get_mesh_geometry_inventory(hdf_path, dataset_paths=None)",
        "source": "ras_commander.hdf.HdfMesh.HdfMesh.get_mesh_geometry_inventory()",
        "extra_columns": False, "dynamic": False,
        "columns": [
            {"name": "dataset_path", "dtype": "str", "description": "Exact unique native path below Geometry/2D Flow Areas."},
            {"name": "dtype", "dtype": "str", "description": "Canonical JSON of fixed-width native dtype descriptors and metadata."},
            {"name": "shape", "dtype": "tuple[int, ...]", "description": "Native array shape; empty tuple for a scalar."},
            {"name": "bytes", "dtype": "int", "description": "Uncompressed logical array byte count."},
            {"name": "sha256", "dtype": "str", "description": "SHA-256 of exact native C-order array bytes."},
        ],
    },
    "connection_gate_lines": {
        "description": "Explicit native gate opening GIS lines in source coordinates, without an inferred CRS.",
        "accessor": "GeomLateral.get_connection_gate_lines(geom_file, connection_name)",
        "source": "ras_commander.geom.GeomLateral.GeomLateral.get_connection_gate_lines()",
        "extra_columns": False, "dynamic": False,
        "columns": [
            {"name": "opening_index", "dtype": "int", "description": "Unique consecutive one-based opening index."},
            {"name": "opening_name", "dtype": "str", "description": "Delivered opening name."},
            {"name": "geometry", "dtype": "geometry", "description": "Complete valid opening LineString in model units."},
        ],
    },
    "connection_area_remap": {
        "description": "Read-only endpoint-name mapping with all other native connection records preserved.",
        "accessor": "GeomLateral.remap_connection_areas(geom_file, area_name_map)",
        "source": "ras_commander.geom.GeomLateral.GeomLateral.remap_connection_areas()",
        "extra_columns": False, "dynamic": False,
        "columns": [
            {"name": "Name", "dtype": "str", "description": "Source connection identity."},
            {"name": "RawBlock", "dtype": "str", "description": "Authoritative native record with only recognized endpoint names replaced."},
        ],
    },
    "connection_classification": {
        "description": "Fail-closed complete-support decisions against a child in source CRS and units.",
        "accessor": "GeomLateral.classify_connections(geom_file, child_boundary)",
        "source": "ras_commander.geom.GeomLateral.GeomLateral.classify_connections()",
        "extra_columns": False, "dynamic": False,
        "columns": [
            {"name": name, "dtype": "str", "description": description}
            for name, description in (("Name", "Connection identity"), ("From", "Upstream area"),
                                      ("To", "Downstream area"), ("action", "keep, drop or block"),
                                      ("reason", "Stable decision reason code"))
        ] + [
            {"name": "geometry", "dtype": "geometry | None", "description": "Conservative complete support in source model units when available."},
        ],
    },
    "connection_classification_extended": {
        "description": "Explicit opt-in complete-support decisions including verified gate GIS support.",
        "accessor": "GeomLateral.classify_connections(geom_file, child_boundary, allow_extended_support=True)",
        "source": "ras_commander.geom.GeomLateral.GeomLateral.classify_connections()",
        "extra_columns": False, "dynamic": False,
        "columns": [
            {"name": name, "dtype": "str", "description": description}
            for name, description in (("Name", "Connection identity"), ("From", "Upstream area"),
                                      ("To", "Downstream area"), ("action", "keep, drop or block"),
                                      ("reason", "Stable decision reason code"))
        ] + [
            {"name": "gate_group_count", "dtype": "int", "description": "Number of verified gate GIS groups regardless of overall action; other unknown support still blocks."},
            {"name": "geometry", "dtype": "geometry | None", "description": "Conservative complete support in source model units when available."},
        ],
    },
    "refinement_region_clip_report": {
        "description": "One disposition row per source refinement region clipped to a child perimeter.",
        "accessor": "GeomMesh.clip_refinement_regions(geom_number, perimeter, ...)[1]",
        "source": "GeomMesh.clip_refinement_regions()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "source_fid", "dtype": "int64", "description": "Zero-based source refinement-region FID, matching its native Attributes row."},
            {"name": "name", "dtype": "str", "description": "Source region name; duplicate names are permitted."},
            {"name": "status", "dtype": "str", "description": "kept for an unchanged region, clipped for retained intersections, or dropped when no output region remains."},
            {"name": "reason", "dtype": "str", "description": "Disposition reason: inside_child_perimeter, child_perimeter_intersection, intersection_fragments_below_min_area, no_polygon_overlap, below_min_area, invalid_source_geometry, or unsupported_interior_rings."},
            {"name": "source_area", "dtype": "float64", "description": "Source polygon area in squared project length units."},
            {"name": "retained_area", "dtype": "float64", "description": "Sum of retained fragment areas in squared project length units; zero for dropped regions."},
            {"name": "output_fids", "dtype": "list[int]", "description": "Zero-based indices into the returned regions list; one per retained fragment, or an empty list for dropped regions."},
            {"name": "touches_perimeter", "dtype": "bool", "description": "Whether any retained fragment intersects the child perimeter boundary; False for dropped regions."},
            {"name": "below_one_cell_area", "dtype": "bool", "description": "Whether any retained fragment area is below source spacing_dx * spacing_dy; False for dropped regions. This does not assert that a grid point will be generated."},
        ],
    },
    "frequency_storm_ddf": {
        "description": "Duration-dependent frequency storm with a zero start row and interval-end depths.",
        "accessor": "FrequencyStormDdf.generate_hyetograph(depths_inches, durations_minutes)",
        "source": "ras_commander.precip.FrequencyStormDdf.generate_hyetograph()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "hour", "dtype": "float64", "description": "Elapsed hours; zero start followed by five-minute interval ends."},
            {"name": "incremental_depth", "dtype": "float64", "description": "Rainfall depth in inches for the ending interval; zero at the start."},
            {"name": "cumulative_depth", "dtype": "float64", "description": "Cumulative rainfall depth in inches through the interval end."},
        ],
    },
    "precipitation_depth_comparison": {
        "description": "Inline 2D-area precipitation compared with the cumulative depth applied by HEC-RAS.",
        "accessor": "HdfResultsMesh.compare_precipitation_depths(hdf_path, mesh_name=None, tolerance=0.001, ras_object=None)",
        "source": "HdfResultsMesh.compare_precipitation_depths()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "mesh_name", "dtype": "string", "description": "Exact native 2D flow area name."},
            {"name": "hecras_version", "dtype": "string", "description": "Version and build text from the plan HDF, without the HEC-RAS prefix."},
            {"name": "units", "dtype": "string", "description": "Native cumulative precipitation depth units."},
            {"name": "last_output_hours", "dtype": "float64", "description": "Last output time in hours from simulation start. A run that stopped early ends before the plan window."},
            {"name": "authored_depth", "dtype": "float64", "description": "Cumulative inline depth stored in the plan HDF at the last output time."},
            {"name": "native_depth", "dtype": "float64", "description": "Cumulative depth applied by HEC-RAS at the last output time, for the physical cell with the largest final error."},
            {"name": "depth_difference", "dtype": "float64", "description": "native_depth minus authored_depth."},
            {"name": "max_abs_difference", "dtype": "float64", "description": "Largest absolute cumulative difference over all physical cells and output times."},
            {"name": "max_abs_difference_hours", "dtype": "float64", "description": "Output time of max_abs_difference, in hours from simulation start."},
            {"name": "known_timing_difference", "dtype": "float64", "description": "Final difference expected from the HEC-RAS 7.0, 7.0.1 and 7.0.2 subhourly timing defect at a fixed base computation step. NaN for other versions."},
            {"name": "within_tolerance", "dtype": "bool", "description": "True when max_abs_difference does not exceed the caller's tolerance."},
        ],
    },
    "mesh_perimeter_faces": {
        "description": "Every native perimeter face of one 2D area, including confirmed unassigned faces.",
        "accessor": "HdfMesh.get_mesh_perimeter_faces(hdf_path, mesh_name, ras_object=None)",
        "source": "HdfMesh.get_mesh_perimeter_faces()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {
                "name": "mesh_name",
                "dtype": "string",
                "description": "Exact native 2D area name.",
            },
            {
                "name": "face_id",
                "dtype": "int64",
                "description": "Zero-based native mesh-local face ID.",
            },
            {
                "name": "cell0",
                "dtype": "int64",
                "description": "First native adjacent cell ID.",
            },
            {
                "name": "cell1",
                "dtype": "int64",
                "description": "Second native adjacent cell ID.",
            },
            {
                "name": "interior_cell_id",
                "dtype": "int64",
                "description": "Physical cell adjacent to the perimeter face.",
            },
            {
                "name": "exterior_cell_id",
                "dtype": "int64",
                "description": "Native ghost cell ID or exterior sentinel -1.",
            },
            {
                "name": "fp_start_index",
                "dtype": "int64",
                "description": "Native start face-point ID.",
            },
            {
                "name": "fp_end_index",
                "dtype": "int64",
                "description": "Native end face-point ID.",
            },
            {
                "name": "face_length",
                "dtype": "float64",
                "description": "Native length in model units, geometry fallback indicated in attrs.",
            },
            {
                "name": "bc_line_id",
                "dtype": "Int64",
                "description": "Native BC Attributes row ID; null for confirmed unassigned face.",
            },
            {
                "name": "bc_line_name",
                "dtype": "string",
                "description": "Native associated BC name, nullable.",
            },
            {
                "name": "bc_line_type",
                "dtype": "string",
                "description": "Native geometry BC type, nullable; not the flow forcing type.",
            },
            {
                "name": "geometry",
                "dtype": "geometry",
                "description": "Face LineString including stored intermediate perimeter vertices.",
            },
        ],
    },
    "bc_line_replacement": {
        "description": "New named-area BC lines and forcing written to explicitly supplied cloned files.",
        "accessor": "GeomBcLines.replace_bc_lines(geom_file, unsteady_files, area_2d=..., lines=..., ras_object=None)",
        "source": "GeomBcLines.replace_bc_lines()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {
                "name": "geom_file",
                "dtype": "str",
                "description": "Explicit cloned geometry path.",
            },
            {
                "name": "unsteady_file",
                "dtype": "str",
                "description": "Explicit cloned unsteady flow path.",
            },
            {
                "name": "area_2d",
                "dtype": "str",
                "description": "Exact target 2D area name.",
            },
            {"name": "bc_line", "dtype": "str", "description": "New BC line name."},
            {
                "name": "bc_type",
                "dtype": "str",
                "description": "Normal Depth, Flow Hydrograph, or Stage Hydrograph forcing.",
            },
        ],
    },
    "sa2d_connection_attachments": {
        "description": "Native named-end SA/2D cell and face evidence, independently qualified from text retention.",
        "accessor": "HdfStruc.get_connection_attachments(...) or Breakout2DPreparationResult.connection_attachments",
        "source": "HdfStruc.get_connection_attachments()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": name, "dtype": dtype, "description": description}
            for name, dtype, description in (
                ("Name", "str", "Expected/native connection name."),
                ("From", "str", "Exact named upstream area."),
                ("To", "str", "Exact named downstream area."),
                (
                    "from_cells",
                    "object",
                    "Tuple of native zero-based mesh-local headwater segment cell IDs.",
                ),
                (
                    "from_faces",
                    "object",
                    "Tuple of exact headwater face IDs mapped through native point topology.",
                ),
                (
                    "to_cells",
                    "object",
                    "Tuple of native zero-based mesh-local tailwater segment cell IDs.",
                ),
                (
                    "to_faces",
                    "object",
                    "Tuple of exact tailwater face IDs mapped through native point topology.",
                ),
                (
                    "attachment_verified",
                    "bool",
                    "Both named-end active cell and face incidences are verified.",
                ),
                (
                    "reason_code",
                    "str",
                    "CONNECTION_ATTACHMENT_VERIFIED or CONNECTION_ATTACHMENT_UNVERIFIED.",
                ),
                (
                    "orientation_verified",
                    "bool",
                    "False; attachment does not qualify structure orientation.",
                ),
                (
                    "flux_sign_verified",
                    "bool",
                    "False; attachment does not qualify conservative flow sign.",
                ),
                (
                    "evidence_paths",
                    "object",
                    "Tuple of native source dataset paths checked.",
                ),
                (
                    "details",
                    "str",
                    "Diagnostic for absent, ambiguous or invalid native evidence.",
                ),
                (
                    "source_hdf",
                    "str",
                    "Resolved HDF source path; currentness must be established by caller receipts.",
                ),
                ("native_version", "str", "Actual HDF native version declaration."),
            )
        ],
        "note": "Positive evidence is currently qualified for HEC-RAS 6.6 result schema; geometry-only preprocessing and storage-area ends remain unverified.",
    },
    "sa2d_connection_data": {
        "description": "Complete SA/2D text connection inventory with authoritative lossless raw blocks.",
        "accessor": "GeomLateral.get_connection_data(geom_file)",
        "source": "GeomLateral.get_connection_data()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": name, "dtype": dtype, "description": description}
            for name, dtype, description in (
                ("Name", "str", "Exact stripped connection name."),
                ("Type", "str", "Named endpoint area-type classification."),
                ("From", "str | None", "Exact upstream area name."),
                ("To", "str | None", "Exact downstream area name."),
                ("NumPoints", "int64", "Declared crest profile point count."),
                ("Header", "str", "Native connection header keyword."),
                ("RawName", "str", "Unstripped source name."),
                (
                    "CenterX",
                    "float64 | None",
                    "Source header X coordinate in model units.",
                ),
                (
                    "CenterY",
                    "float64 | None",
                    "Source header Y coordinate in model units.",
                ),
                ("LinePoints", "int64 | None", "Declared centerline point count."),
                (
                    "Conn Routing Type",
                    "int64 | None",
                    "Native routing code; unknown is not defaulted.",
                ),
                ("HasGate", "bool", "Whether a gate section occurs."),
                ("HasCulvert", "bool", "Whether a culvert section occurs."),
                (
                    "StartLine",
                    "int64",
                    "One-based source start line; positional metadata.",
                ),
                (
                    "EndLine",
                    "int64",
                    "One-based last source line; positional metadata.",
                ),
                (
                    "RawBlock",
                    "str",
                    "Exact source block, including unknown records/newlines; authoritative for writing.",
                ),
                (
                    "LineCoordinates",
                    "object",
                    "Nested X/Y DataFrame in source horizontal CRS/units.",
                ),
                (
                    "CrestProfile",
                    "object",
                    "Nested Station/Elevation DataFrame in source model units/datum.",
                ),
                (
                    "WeirWidth",
                    "float64 | None",
                    "Physical weir width in source length units.",
                ),
                (
                    "WeirCoefficient",
                    "float64 | None",
                    "Source discharge coefficient; units follow source convention.",
                ),
                (
                    "Culverts",
                    "object",
                    "Nested culvert/barrel DataFrame from the existing reader.",
                ),
                ("Gates", "object", "Nested gate DataFrame from the existing reader."),
                ("Breach", "object", "Undecoded breach records, preserved exactly."),
                (
                    "TerrainProfile",
                    "object",
                    "Nested Station/Elevation DataFrame when persisted; no implicit sampling.",
                ),
                (
                    "DefaultsUsed",
                    "object",
                    "List of explicitly requested compatibility default fields.",
                ),
                (
                    "EmptyRecords",
                    "object",
                    "Raw recognized zero-count profiles and complete empty bridge metadata.",
                ),
                (
                    "UnknownRecords",
                    "object",
                    "Preserved records whose support/physics are not decoded.",
                ),
                (
                    "ParseIssues",
                    "object",
                    "List of malformed or missing physical-section diagnostics.",
                ),
            )
        ],
        "note": "RawBlock is authoritative; nested fields must match it when supplied to the lossless writer.",
    },
    "sa2d_connection_actions": {
        "description": "Read-only complete-support connection retention/removal decisions.",
        "accessor": "GeomLateral.classify_connections(...) or GeomStorage.clip_2d_flow_area(...)",
        "source": "GeomLateral.classify_connections()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "Name", "dtype": "str", "description": "Connection name."},
            {
                "name": "From",
                "dtype": "str | None",
                "description": "Named upstream area.",
            },
            {
                "name": "To",
                "dtype": "str | None",
                "description": "Named downstream area.",
            },
            {
                "name": "action",
                "dtype": "str",
                "description": "keep, drop or block; no silent omission.",
            },
            {
                "name": "reason",
                "dtype": "str",
                "description": "Stable decision reason code.",
            },
            {
                "name": "geometry",
                "dtype": "geometry",
                "description": "Full decoded physical support in source CRS/units, or null if unverified.",
            },
        ],
        "note": "Tolerance guards external separation without expanding retention across physical crossings.",
    },
    "container_batch_summary": {
        "description": "Ordered outcomes of host-side container jobs, including failures and reused stages.",
        "accessor": "RasDocker.run_batch(...).summary_df",
        "source": "ContainerBatchResult.summary_df",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "job_index", "dtype": "int64", "description": "Zero-based submitted job position."},
            {"name": "project_path", "dtype": "str", "description": "Absolute host project path, or None if invalid."},
            {"name": "plan_number", "dtype": "str", "description": "Two-digit plan, or None if invalid."},
            {"name": "stage", "dtype": "str", "description": "Requested run, prepare or compute workflow."},
            {"name": "success", "dtype": "bool", "description": "Every requested stage succeeded or was safely reused."},
            {"name": "resumed", "dtype": "bool", "description": "Every requested stage reused validated existing evidence."},
            {"name": "status", "dtype": "str", "description": "succeeded, resumed or failed."},
            {"name": "duration_seconds", "dtype": "float64", "description": "Host elapsed time for this call, including resume checks."},
            {"name": "prepare_receipt", "dtype": "str", "description": "Expected preparation receipt path, or None if not invoked."},
            {"name": "compute_receipt", "dtype": "str", "description": "Expected computation receipt path, or None if not invoked."},
            {"name": "error", "dtype": "str", "description": "Failure diagnostic, or None on success."},
        ],
    },
    "flow_path_policy_xs_metrics": {
        "description": (
            "Per-cross-section stored-versus-regenerated reach-length evidence "
            "used for flow-path policy selection and channel QA."
        ),
        "accessor": "RasGeometryCompute.assess_flow_path_policy(...).xs_metrics_df",
        "source": "RasGeometryCompute.assess_flow_path_policy()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "River", "dtype": "str", "description": "Exact river identifier."},
            {"name": "Reach", "dtype": "str", "description": "Exact reach identifier."},
            {"name": "RS", "dtype": "str", "description": "Exact source river-station identifier."},
            {"name": "len_left_stored", "dtype": "float64", "description": "Stored downstream LOB length."},
            {"name": "len_left_recomputed", "dtype": "float64", "description": "LOB length recomputed from regenerated flow paths."},
            {"name": "delta_left", "dtype": "float64", "description": "Recomputed minus stored LOB length."},
            {"name": "len_channel_stored", "dtype": "float64", "description": "Stored downstream channel length."},
            {"name": "len_channel_recomputed", "dtype": "float64", "description": "Channel length recomputed along the river centerline."},
            {"name": "delta_channel", "dtype": "float64", "description": "Recomputed minus stored channel length."},
            {"name": "len_right_stored", "dtype": "float64", "description": "Stored downstream ROB length."},
            {"name": "len_right_recomputed", "dtype": "float64", "description": "ROB length recomputed from regenerated flow paths."},
            {"name": "delta_right", "dtype": "float64", "description": "Recomputed minus stored ROB length."},
            {"name": "reach_end", "dtype": "bool", "description": "Whether the XS is the downstream reach terminus."},
            {"name": "invalid_recompute", "dtype": "bool", "description": "Whether only some recomputed side lengths are missing."},
            {"name": "changed", "dtype": "bool", "description": "Whether any recomputed length changed at the absolute audit tolerance."},
            {"name": "geometry", "dtype": "geometry", "description": "Cross-section GIS cut line."},
            {"name": "relative_error_left", "dtype": "float64", "description": "Absolute LOB delta divided by stored LOB length."},
            {"name": "left_within_tolerance", "dtype": "bool", "description": "Whether usable LOB evidence is within the policy tolerance."},
            {"name": "relative_error_channel", "dtype": "float64", "description": "Absolute channel delta divided by stored channel length."},
            {"name": "channel_within_tolerance", "dtype": "bool", "description": "Whether usable channel evidence is within the QA tolerance."},
            {"name": "relative_error_right", "dtype": "float64", "description": "Absolute ROB delta divided by stored ROB length."},
            {"name": "right_within_tolerance", "dtype": "bool", "description": "Whether usable ROB evidence is within the policy tolerance."},
            {"name": "stored_left_vs_channel_relative_difference", "dtype": "float64", "description": "Stored LOB difference relative to stored channel length."},
            {"name": "stored_right_vs_channel_relative_difference", "dtype": "float64", "description": "Stored ROB difference relative to stored channel length."},
            {"name": "stored_overbanks_differ_from_channel", "dtype": "bool", "description": "Whether either stored overbank length differs from channel beyond tolerance."},
            {"name": "overbank_lengths_within_tolerance", "dtype": "bool", "description": "Whether regenerated LOB and ROB both reproduce stored values."},
            {"name": "main_channel_flagged", "dtype": "bool", "description": "Informative channel-centerline QA flag."},
        ],
    },
    "flow_path_policy_reach_metrics": {
        "description": "One conservative flow-path policy decision and channel QA summary per river/reach.",
        "accessor": "RasGeometryCompute.assess_flow_path_policy(...).reach_metrics_df",
        "source": "RasGeometryCompute.assess_flow_path_policy()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "River", "dtype": "str", "description": "Exact river identifier."},
            {"name": "Reach", "dtype": "str", "description": "Exact reach identifier."},
            {"name": "source_flow_paths_present", "dtype": "bool", "description": "Whether at least two source flow paths span intervals on this reach."},
            {"name": "source_flow_path_count", "dtype": "int64", "description": "Source flow paths spatially associated with this reach."},
            {"name": "interval_count", "dtype": "int64", "description": "Non-terminal XS intervals evaluated."},
            {"name": "overbank_match_count", "dtype": "int64", "description": "Intervals whose regenerated LOB and ROB both match."},
            {"name": "overbank_match_fraction", "dtype": "float64", "description": "Fraction of intervals matching within tolerance."},
            {"name": "max_relative_error_left", "dtype": "float64", "description": "Maximum LOB relative error."},
            {"name": "max_relative_error_right", "dtype": "float64", "description": "Maximum ROB relative error."},
            {"name": "stored_overbanks_differ_from_channel", "dtype": "bool", "description": "Whether stored overbank lengths contain evidence distinct from channel lengths."},
            {"name": "main_channel_flagged_count", "dtype": "int64", "description": "Channel intervals outside the informative tolerance."},
            {"name": "max_relative_error_channel", "dtype": "float64", "description": "Maximum channel relative error."},
            {"name": "recommended_policy", "dtype": "str", "description": "regenerate_and_recompute or preserve_and_recompute_only_at_join_boundary."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable conservative-policy reasons."},
            {"name": "tolerance_fraction", "dtype": "float64", "description": "Relative comparison tolerance."},
        ],
    },
    "flow_path_join_segments": {
        "description": "Regenerated LOB/ROB review segments clipped between the two cross sections adjacent to a proposed join.",
        "accessor": "RasGeometryCompute.assess_flow_path_policy(...).join_segments_gdf",
        "source": "RasGeometryCompute.assess_flow_path_policy()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "River", "dtype": "str", "description": "Destination river identifier."},
            {"name": "Reach", "dtype": "str", "description": "Destination reach identifier."},
            {"name": "upstream_rs", "dtype": "str", "description": "Join-adjacent upstream river station."},
            {"name": "downstream_rs", "dtype": "str", "description": "Join-adjacent downstream river station."},
            {"name": "side", "dtype": "str", "description": "left or right overbank."},
            {"name": "flow_path_id", "dtype": "int64", "description": "Regenerated flow-path feature identifier."},
            {"name": "length", "dtype": "float64", "description": "Clipped join-interval flow-path length."},
            {"name": "geometry", "dtype": "geometry", "description": "Reviewable clipped flow-path segment."},
        ],
    },
    "main_channel_length_audit": {
        "description": "Informative stored-versus-centerline channel reach-length QA by cross section.",
        "accessor": "RasGeometryCompute.audit_main_channel_lengths(...)",
        "source": "RasGeometryCompute.audit_main_channel_lengths()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "River", "dtype": "str", "description": "Exact river identifier."},
            {"name": "Reach", "dtype": "str", "description": "Exact reach identifier."},
            {"name": "RS", "dtype": "str", "description": "Exact river station."},
            {"name": "len_channel_stored", "dtype": "float64", "description": "Stored channel reach length."},
            {"name": "len_channel_recomputed", "dtype": "float64", "description": "River-centerline-derived channel length."},
            {"name": "delta_channel", "dtype": "float64", "description": "Recomputed minus stored channel length."},
            {"name": "relative_error_channel", "dtype": "float64", "description": "Absolute channel delta divided by stored length."},
            {"name": "channel_within_tolerance", "dtype": "bool", "description": "Whether the usable interval is within tolerance."},
            {"name": "reach_end", "dtype": "bool", "description": "Whether the XS is the downstream reach terminus."},
            {"name": "intersection_count", "dtype": "int64", "description": "Number of point intersections between the XS cut line and river centerline."},
            {"name": "intersection_valid", "dtype": "bool", "description": "Whether the XS intersects its river centerline at exactly one point."},
            {"name": "main_channel_flagged", "dtype": "bool", "description": "Whether the usable channel interval needs review."},
            {"name": "geometry", "dtype": "geometry", "description": "Cross-section GIS cut line."},
        ],
    },
    "ras_breakout_2d_boundaries": {
        "description": (
            "Parent and normalized child polygon evidence used by a contained "
            "RasBreakout2D preflight."
        ),
        "accessor": (
            "Breakout2DPreflight.parent_boundary / child_boundary or "
            "RasBreakout2D.normalize_child_boundary(...)"
        ),
        "source": "RasBreakout2D.preflight() and normalize_child_boundary()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "geometry", "dtype": "geometry", "description": "Parent or child polygon in the parent mesh CRS."},
        ],
        "note": (
            "Parent rows add mesh_name. Child rows add breakout_id, "
            "topology_repaired, and hole_count."
        ),
    },
    "ras_breakout_2d_boundary_segments": {
        "description": (
            "Ordered child-perimeter segments classified as inherited parent "
            "boundary or artificial cut."
        ),
        "accessor": (
            "Breakout2DPreflight.boundary_segments or "
            "RasBreakout2D.classify_boundary_segments(...)"
        ),
        "source": "RasBreakout2D.classify_boundary_segments()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "segment_type", "dtype": "str", "description": "inherited or artificial_cut."},
            {"name": "station", "dtype": "float64", "description": "Distance along the child exterior to the segment midpoint."},
            {"name": "length", "dtype": "float64", "description": "Segment length in project horizontal units."},
            {"name": "geometry", "dtype": "geometry", "description": "Classified child-perimeter line geometry."},
            {"name": "segment_id", "dtype": "str", "description": "Stable display identifier within the classified perimeter."},
        ],
    },
    "ras_breakout_2d_feature_actions": {
        "description": (
            "One auditable keep, clip, drop, replace, or preserve decision per "
            "2D geometry or unsteady-boundary feature."
        ),
        "accessor": (
            "Breakout2DPreflight.feature_actions or "
            "Breakout2DPreparationResult.feature_actions"
        ),
        "source": "RasBreakout2D.preflight()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "feature_type", "dtype": "str", "description": "Mesh area, breakline, refinement, reference, BC-line, or unsteady-boundary category."},
            {"name": "feature_id", "dtype": "str", "description": "Source feature identifier."},
            {"name": "name", "dtype": "str", "description": "Source feature name."},
            {"name": "action", "dtype": "str", "description": "keep, clip, drop, replace, or preserve."},
            {"name": "reason", "dtype": "str", "description": "Machine-readable rationale for the disposition."},
            {"name": "source_measure", "dtype": "float64", "description": "Source area or length in project units."},
            {"name": "retained_measure", "dtype": "float64", "description": "Retained area or length after the proposed action."},
            {"name": "retained_fraction", "dtype": "float64", "description": "Retained measure divided by source measure."},
            {"name": "gate_group_count", "dtype": "int", "description": "Verified gate GIS groups for connections; zero for other features. Overall connection support must also pass."},
            {"name": "geometry", "dtype": "geometry | None", "description": "Retained geometry when the feature has a spatial representation."},
        ],
    },
    "ras_breakout_2d_checks": {
        "description": "One pass/fail qualification check for a proposed pure-2D breakout.",
        "accessor": "Breakout2DPreflight.checks",
        "source": "RasBreakout2D.preflight()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "check_id", "dtype": "str", "description": "Stable qualification-check identifier."},
            {"name": "passed", "dtype": "bool", "description": "Whether the check passed."},
            {"name": "blocking", "dtype": "bool", "description": "Whether failure prevents preparation."},
            {"name": "message", "dtype": "str", "description": "Human-readable requirement."},
            {"name": "details", "dtype": "dict", "description": "Structured check evidence."},
        ],
    },
    "ras_breakout_2d_boundary_faces": {
        "description": (
            "Parent mesh faces separating retained and discarded cell centers, "
            "or those faces augmented with flux-review metrics."
        ),
        "accessor": (
            "RasBreakout2D.select_parent_boundary_faces(...) or "
            "Breakout2DFluxReview.faces"
        ),
        "source": (
            "RasBreakout2D.select_parent_boundary_faces() and "
            "review_parent_boundary_flux()"
        ),
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "mesh_name", "dtype": "str", "description": "Parent 2D flow-area name."},
            {"name": "face_id", "dtype": "int64", "description": "Zero-based parent mesh face index."},
            {"name": "cell_0", "dtype": "int64", "description": "First native adjacent cell index."},
            {"name": "cell_1", "dtype": "int64", "description": "Second native adjacent cell index."},
            {"name": "inside_cell", "dtype": "int64", "description": "Adjacent cell retained by the child polygon."},
            {"name": "outside_cell", "dtype": "int64", "description": "Adjacent cell discarded by the child polygon."},
            {"name": "normal_x", "dtype": "float64", "description": "Native face-normal X component."},
            {"name": "normal_y", "dtype": "float64", "description": "Native face-normal Y component."},
            {"name": "face_length", "dtype": "float64", "description": "Face length in project horizontal units."},
            {"name": "orientation_multiplier", "dtype": "float64", "description": "Multiplier orienting native flux positive outward from the child."},
            {"name": "boundary_station", "dtype": "float64", "description": "Face-midpoint distance along the child exterior."},
            {"name": "geometry", "dtype": "geometry", "description": "Parent mesh-face line geometry."},
        ],
        "note": (
            "Flux-review faces additionally expose peak/volume metrics, "
            "dominant_direction, significant, and arrow_dx/arrow_dy."
        ),
    },
    "ras_breakout_2d_flux_zones": {
        "description": (
            "Adjacent significant parent faces combined by perimeter gap and "
            "dominant flow direction for engineering review only."
        ),
        "accessor": "Breakout2DFluxReview.zones",
        "source": "RasBreakout2D.review_parent_boundary_flux()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "zone_id", "dtype": "str", "description": "Review-only combined-zone identifier."},
            {"name": "dominant_direction", "dtype": "str", "description": "inflow or outflow by integrated parent flux."},
            {"name": "face_count", "dtype": "int64", "description": "Number of significant adjacent faces in the zone."},
            {"name": "face_ids", "dtype": "str", "description": "JSON array of parent face indexes."},
            {"name": "peak_flow", "dtype": "float64", "description": "Signed peak simultaneous zone flow; positive leaves the child."},
            {"name": "peak_abs_flow", "dtype": "float64", "description": "Absolute value of peak_flow."},
            {"name": "absolute_volume_fraction", "dtype": "float64", "description": "Zone absolute-flow volume divided by all cut-face absolute-flow volume."},
            {"name": "arrow_dx", "dtype": "float64", "description": "Unit X component of dominant flow direction."},
            {"name": "arrow_dy", "dtype": "float64", "description": "Unit Y component of dominant flow direction."},
            {"name": "geometry", "dtype": "geometry", "description": "Merged parent face-line geometry."},
        ],
    },
    "ras_breakout_2d_face_flow": {
        "description": (
            "Parent cut-face flow time series oriented positive outward from "
            "the proposed child domain."
        ),
        "accessor": "Breakout2DFluxReview.face_flow_outward",
        "source": "RasBreakout2D.review_parent_boundary_flux()",
        "extra_columns": True,
        "dynamic": True,
        "columns": [],
        "note": (
            "The index is parent-result time and each integer column is a "
            "parent face_id selected at the child partition."
        ),
    },
    "ras_breakout_1d_validation": {
        "description": (
            "One row per structural validation check for a RasBreakout1D "
            "extraction."
        ),
        "accessor": "Breakout1DResult.validation.checks_df",
        "source": "RasBreakout1D.validate()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "check", "dtype": "str", "description": "Stable structural check identifier."},
            {"name": "severity", "dtype": "str", "description": "ERROR or WARNING."},
            {"name": "passed", "dtype": "bool", "description": "Whether the check passed."},
            {"name": "detail", "dtype": "str", "description": "Human-readable evidence for the check."},
        ],
    },
    "ras_breakout_1d_geometry_comparison": {
        "description": (
            "One row per retained cross section comparing complete source and "
            "destination geometry payloads."
        ),
        "accessor": "RasBreakout1D.compare_geometry(...)",
        "source": "RasBreakout1D.compare_geometry()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "River", "dtype": "str", "description": "Exact river identifier."},
            {"name": "Reach", "dtype": "str", "description": "Exact reach identifier."},
            {"name": "RS", "dtype": "str", "description": "Exact retained river station."},
            {"name": "content_equal", "dtype": "bool", "description": "Whether the full node payload after the reach-length header matches."},
            {"name": "source_block_sha256", "dtype": "str", "description": "Source node-payload SHA-256."},
            {"name": "destination_block_sha256", "dtype": "str", "description": "Destination node-payload SHA-256."},
        ],
    },
    "ras_breakout_1d_results_comparison": {
        "description": (
            "Retained-section steady results joined by river, reach, station, "
            "and profile with source/destination values and numeric deltas."
        ),
        "accessor": "RasBreakout1D.compare_results(...)",
        "source": "RasBreakout1D.compare_results()",
        "extra_columns": True,
        "dynamic": True,
        "columns": [
            {"name": "river", "dtype": "str", "description": "Exact river identifier."},
            {"name": "reach", "dtype": "str", "description": "Exact reach identifier."},
            {"name": "node_id", "dtype": "str", "description": "Retained cross-section station."},
            {"name": "profile", "dtype": "str", "description": "Steady profile name."},
            {"name": "_merge", "dtype": "category", "description": "Source/destination join presence."},
        ],
    },
    "cross_section_points": {
        "description": (
            "One row per native cross-section station/elevation point from a "
            "text geometry or geometry HDF, with spatial and vertical provenance."
        ),
        "accessor": "RasCrossSections.get_points(project, geometry, ...)",
        "source": (
            "RasCrossSections.get_points() using GeomCrossSection.get_xs_coords() "
            "or HdfXsec.get_xs_coords()"
        ),
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "model_id", "dtype": "str", "description": "HEC-RAS project/model identifier."},
            {"name": "geometry_id", "dtype": "str", "description": "Geometry number or explicit geometry identifier."},
            {"name": "geometry_title", "dtype": "str | None", "description": "Geometry title from the text geometry when available."},
            {"name": "reach_id", "dtype": "str", "description": "Stable River|Reach identifier."},
            {"name": "xs_id", "dtype": "str", "description": "Stable River|Reach|river-station identifier."},
            {"name": "river", "dtype": "str", "description": "Exact HEC-RAS river name."},
            {"name": "reach", "dtype": "str", "description": "Exact HEC-RAS reach name."},
            {"name": "river_station", "dtype": "str", "description": "Exact HEC-RAS river-station string."},
            {"name": "point_order", "dtype": "int", "description": "Zero-based point order in the native station/elevation block."},
            {"name": "station_order", "dtype": "int", "description": "Zero-based stable rank after ordering by station."},
            {"name": "station", "dtype": "float", "description": "Native cross-section station value."},
            {"name": "relative_distance", "dtype": "float", "description": "Distance from the GIS cut-line start in horizontal coordinate units."},
            {"name": "x", "dtype": "float", "description": "Point X coordinate."},
            {"name": "y", "dtype": "float", "description": "Point Y coordinate."},
            {"name": "z", "dtype": "float", "description": "Native or explicitly transformed elevation."},
            {"name": "mannings_n", "dtype": "float", "description": "Manning's n active at this station."},
            {"name": "bank_region", "dtype": "str", "description": "left_overbank, channel, right_overbank, or unknown."},
            {"name": "is_bank_station", "dtype": "bool", "description": "Whether the point coincides with a stored bank station."},
            {"name": "bank_side", "dtype": "str | None", "description": "left or right when the point is a bank station."},
            {"name": "left_bank_station", "dtype": "float", "description": "Stored left-bank station for the cross section."},
            {"name": "right_bank_station", "dtype": "float", "description": "Stored right-bank station for the cross section."},
            {"name": "horizontal_crs", "dtype": "str | None", "description": "Horizontal or compound CRS definition/code associated with XYZ."},
            {"name": "horizontal_units", "dtype": "str | None", "description": "Horizontal CRS axis units or project text units for text extraction when CRS is unavailable."},
            {"name": "vertical_units", "dtype": "str | None", "description": "Native or target vertical units."},
            {"name": "vertical_units_source", "dtype": "str", "description": "Unit provenance: explicit, project_text, geometry_hdf_explicit, or unknown."},
            {"name": "vertical_datum", "dtype": "str | None", "description": "Explicit native or target vertical datum; never inferred from horizontal location."},
            {"name": "source_file", "dtype": "str", "description": "Absolute source geometry or geometry-HDF path."},
            {"name": "extraction_method", "dtype": "str", "description": "text_geometry or geometry_hdf."},
            {"name": "vertical_transform_applied", "dtype": "bool", "description": "Whether an explicit per-point XYZ transform changed coordinates."},
            {"name": "vertical_transform_provenance", "dtype": "str", "description": "Deterministic JSON operation provenance, including explicit no-transform state."},
        ],
    },
    "steady_encroachment_stations": {
        "description": (
            "Stored station pairs for one exact steady profile, joined to result-owned "
            "cross-section identities. None means unavailable datasets, not validation "
            "success. Present malformed evidence raises. Values retain native model "
            "length units and stored NaNs; no encroachment method is inferred."
        ),
        "accessor": "HdfResultsPlan.get_steady_encroachment_stations(hdf_path, profile_name)",
        "source": "ras_commander.hdf.HdfResultsPlan.HdfResultsPlan.get_steady_encroachment_stations()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "river", "dtype": "str", "description": "Result-owned river name."},
            {"name": "reach", "dtype": "str", "description": "Result-owned reach name."},
            {"name": "station", "dtype": "str", "description": "Exact result-owned river station, preserving native interpolation markers."},
            {"name": "encr_sta_l", "dtype": "float64", "description": "Stored left encroachment station in native model length units; NaN remains unavailable."},
            {"name": "encr_sta_r", "dtype": "float64", "description": "Stored right encroachment station in native model length units; NaN remains unavailable."},
        ],
    },
    "bridge_coefficient_sets": {
        "description": (
            "Every stored Bridge Coefficient Attributes set, one row per set in stored "
            "order. A Multiple Opening structure may store one set per bridge opening; "
            "HEC-RAS applies the first set to openings without their own. Read-only; "
            "values and units are as stored. Empty with no columns when the file stores "
            "no bridge coefficients."
        ),
        "accessor": "HdfStruc.get_bridge_coefficients(hdf_path)",
        "source": "ras_commander.hdf.HdfStruc.HdfStruc.get_bridge_coefficients()",
        "extra_columns": True,
        "dynamic": True,
        "columns": [
            {"name": "Structure ID", "dtype": "int64", "description": "One-based structure display ID, matching get_structures()."},
            {"name": "Native Structure ID", "dtype": "int64", "description": "Zero-based Geometry/Structures/Attributes row index stored in the HDF."},
            {"name": "Coefficient Set", "dtype": "int64", "description": "One-based coefficient-set ordinal within the structure, in stored order."},
            {"name": "Type", "dtype": "str", "description": "Structure type from Geometry/Structures/Attributes (for example Bridge or Multiple Opening)."},
        ],
        "note": (
            "After the four leading columns, every remaining Bridge Coefficient "
            "Attributes field is passed through with its stored name and value; "
            "the field set depends on the HEC-RAS version that wrote the file."
        ),
    },
    "steady_profile_stored_maps": {
        "description": (
            "One row per logical steady-profile stored-map product generated "
            "by one aggregate StoreAllMaps launch."
        ),
        "accessor": "RasProcess.store_maps_at_steady_profiles(plan_number, ...)",
        "source": "RasProcess.store_maps_at_steady_profiles()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "plan_number", "dtype": "str", "description": "Normalized two-digit plan number."},
            {"name": "result_hdf_path", "dtype": "str", "description": "Absolute source plan-result HDF path."},
            {"name": "profile_index", "dtype": "int64", "description": "Zero-based profile index in the steady result HDF."},
            {"name": "profile_name", "dtype": "str", "description": "Exact steady profile name stored in the result HDF."},
            {"name": "map_type", "dtype": "str", "description": "Canonical ras-commander product key."},
            {"name": "output_mode", "dtype": "str", "description": "Logical raster or polygon output mode."},
            {"name": "primary_path", "dtype": "str | None", "description": "VRT for rasters or SHP for polygons; None when the product is missing."},
            {"name": "files", "dtype": "list[str]", "description": "All physical product files, including tiles or sidecars."},
            {"name": "file_count", "dtype": "int64", "description": "Number of physical files in files."},
            {"name": "status", "dtype": "str", "description": "generated, or missing when StoreAllMaps did not produce the requested product."},
        ],
    },
    "project_asset_inventory": {
        "description": (
            "One row per HEC-RAS project asset reference or linked dataset, "
            "with provenance, filesystem identity, inspection state, and readiness."
        ),
        "accessor": "inspect_project_assets(project, ...)",
        "source": "RasProject.inspect_project_assets()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "inventory_schema_version", "dtype": "int64[pyarrow]", "description": "Row-schema version; currently 1."},
            {"name": "inventory_id", "dtype": "string[pyarrow]", "description": "UUID shared by one inspection snapshot."},
            {"name": "inspection_depth", "dtype": "string[pyarrow]", "description": "Requested project, current_plan, or all_plans depth."},
            {"name": "asset_id", "dtype": "string[pyarrow]", "description": "Stable identity for this reference within the snapshot."},
            {"name": "parent_asset_id", "dtype": "string[pyarrow] | null", "description": "Containing asset row, when applicable."},
            {"name": "asset_kind", "dtype": "string[pyarrow]", "description": "Mechanical asset/reference category."},
            {"name": "asset_role", "dtype": "string[pyarrow]", "description": "Declared input, derived prerequisite, existing result, display reference, or unknown."},
            {"name": "plan_number", "dtype": "string[pyarrow] | null", "description": "Owning plan number when plan-scoped."},
            {"name": "unsteady_number", "dtype": "string[pyarrow] | null", "description": "Owning unsteady-flow number when applicable."},
            {"name": "required", "dtype": "bool[pyarrow] | null", "description": "Whether the reference is mechanically required; null means unknown."},
            {"name": "owner_file", "dtype": "string[pyarrow] | null", "description": "File containing the reference."},
            {"name": "owner_sha256", "dtype": "string[pyarrow] | null", "description": "Snapshot hash of owner_file when hashing was requested."},
            {"name": "reference_raw", "dtype": "string[pyarrow] | null", "description": "Exact stored reference text."},
            {"name": "resolved_path", "dtype": "string[pyarrow] | null", "description": "Mapped-drive-preserving resolved display path."},
            {"name": "path_scope", "dtype": "string[pyarrow] | null", "description": "Internal, external, or ambiguous project scope."},
            {"name": "portable", "dtype": "bool[pyarrow] | null", "description": "Whether the path is self-contained under the project root."},
            {"name": "exists", "dtype": "bool[pyarrow] | null", "description": "Observed path existence."},
            {"name": "is_file", "dtype": "bool[pyarrow] | null", "description": "Whether the path is a regular file."},
            {"name": "is_dir", "dtype": "bool[pyarrow] | null", "description": "Whether the path is a directory."},
            {"name": "volume_id", "dtype": "string[pyarrow] | null", "description": "Filesystem volume identity when obtainable."},
            {"name": "file_id", "dtype": "string[pyarrow] | null", "description": "Filesystem object identity when obtainable."},
            {"name": "size_bytes", "dtype": "int64[pyarrow] | null", "description": "Observed regular-file size."},
            {"name": "mtime_ns", "dtype": "int64[pyarrow] | null", "description": "Observed nanosecond modification time."},
            {"name": "sha256", "dtype": "string[pyarrow] | null", "description": "Streamed file digest when requested."},
            {"name": "dataset_name", "dtype": "string[pyarrow] | null", "description": "Exact HDF, DSS, or GDAL dataset/pathname reference."},
            {"name": "expected_start", "dtype": "timestamp[ns, tz=UTC][pyarrow] | null", "description": "Plan-window start applicable to the dataset."},
            {"name": "expected_end", "dtype": "timestamp[ns, tz=UTC][pyarrow] | null", "description": "Plan-window end applicable to the dataset."},
            {"name": "available_start", "dtype": "timestamp[ns, tz=UTC][pyarrow] | null", "description": "Observed dataset coverage start."},
            {"name": "available_end", "dtype": "timestamp[ns, tz=UTC][pyarrow] | null", "description": "Observed dataset coverage end."},
            {"name": "inspection_state", "dtype": "string[pyarrow]", "description": "Available, missing, ambiguous, not_inspected, failed, or not_applicable."},
            {"name": "readiness", "dtype": "string[pyarrow]", "description": "Ready, not_ready, unknown, or not_required."},
            {"name": "reason_code", "dtype": "string[pyarrow] | null", "description": "Machine-readable inspection reason."},
            {"name": "detail", "dtype": "string[pyarrow] | null", "description": "Bounded human-readable diagnostic."},
            {"name": "source_api", "dtype": "string[pyarrow]", "description": "Parser or API that produced the row."},
        ],
    },
    "boundary_block_inventory": {
        "description": (
            "One exact, snapshot-bound row per unsteady-flow Boundary Location block "
            "in an atomically staged project."
        ),
        "accessor": (
            "RasUnsteady.inspect_boundary_blocks(staged_project, "
            "unsteady_number=...)"
        ),
        "source": "RasBoundary.inspect_boundary_blocks()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "inventory_schema_version", "dtype": "int64[pyarrow]", "description": "Boundary inventory row-schema version."},
            {"name": "inventory_id", "dtype": "string[pyarrow]", "description": "UUID shared by one exact boundary snapshot."},
            {"name": "stage_operation_id", "dtype": "string[pyarrow]", "description": "Owning atomic-stage operation identity."},
            {"name": "staged_project_file", "dtype": "string[pyarrow]", "description": "Exact staged HEC-RAS project file."},
            {"name": "staged_root", "dtype": "string[pyarrow]", "description": "Verified staged project root."},
            {"name": "unsteady_number", "dtype": "string[pyarrow]", "description": "Two-digit staged unsteady-flow number."},
            {"name": "owner_relative_path", "dtype": "string[pyarrow]", "description": "Unsteady file path relative to the stage root."},
            {"name": "owner_sha256", "dtype": "string[pyarrow]", "description": "Exact unsteady-file content digest."},
            {"name": "owner_size_bytes", "dtype": "int64[pyarrow]", "description": "Exact unsteady-file byte length."},
            {"name": "owner_mtime_ns", "dtype": "int64[pyarrow]", "description": "Observed unsteady-file nanosecond mtime."},
            {"name": "volume_id", "dtype": "string[pyarrow]", "description": "Filesystem volume identity bound into the snapshot."},
            {"name": "file_id", "dtype": "string[pyarrow]", "description": "Filesystem file identity bound into the snapshot."},
            {"name": "boundary_index", "dtype": "int64[pyarrow]", "description": "Zero-based raw block order."},
            {"name": "boundary_condition_number", "dtype": "int64[pyarrow]", "description": "One-based compatibility ordinal."},
            {"name": "occurrence_ordinal", "dtype": "int64[pyarrow]", "description": "Zero-based occurrence among equal location/type blocks."},
            {"name": "boundary_count", "dtype": "int64[pyarrow]", "description": "Total block count in this file snapshot."},
            {"name": "boundary_location_raw", "dtype": "string[pyarrow]", "description": "Exact text following Boundary Location=."},
            {"name": "location_kind", "dtype": "string[pyarrow]", "description": "Proved 1d or 2d location shape."},
            {"name": "river", "dtype": "string[pyarrow]", "description": "First 1D location field."},
            {"name": "reach", "dtype": "string[pyarrow]", "description": "Second 1D location field."},
            {"name": "river_station", "dtype": "string[pyarrow]", "description": "Third 1D location field."},
            {"name": "area_2d", "dtype": "string[pyarrow]", "description": "2D flow-area location field."},
            {"name": "bc_line", "dtype": "string[pyarrow]", "description": "2D boundary-condition line field."},
            {"name": "bc_type", "dtype": "string[pyarrow]", "description": "Exactly detected boundary block type."},
            {"name": "start_byte", "dtype": "int64[pyarrow]", "description": "Inclusive block start byte."},
            {"name": "end_byte_exclusive", "dtype": "int64[pyarrow]", "description": "Exclusive block end byte."},
            {"name": "block_length_bytes", "dtype": "int64[pyarrow]", "description": "Exact byte length of the block."},
            {"name": "block_sha256", "dtype": "string[pyarrow]", "description": "Exact block-content digest."},
            {"name": "encoding", "dtype": "string[pyarrow]", "description": "Strictly detected source encoding."},
            {"name": "has_bom", "dtype": "bool[pyarrow]", "description": "Whether the file begins with a supported BOM."},
            {"name": "newline", "dtype": "string[pyarrow]", "description": "Uniform CRLF, LF, or CR convention."},
            {"name": "boundary_id", "dtype": "string[pyarrow]", "description": "Snapshot-, identity-, extent-, and digest-bound selector."},
            {"name": "inspection_state", "dtype": "string[pyarrow]", "description": "Available or explicit failed inspection state."},
            {"name": "reason_code", "dtype": "string[pyarrow]", "description": "Machine-readable inspection reason when present."},
            {"name": "detail", "dtype": "string[pyarrow]", "description": "Bounded human-readable diagnostic when present."},
        ],
    },
    "ras8_examples_catalog": {
        "description": "Experimental. HEC's published Ras8 sample projects, newest manifest per title.",
        "accessor": "Ras8Examples.get_example_projects()",
        "source": "ras_commander.ras8.Ras8Examples.Ras8Examples._build_catalog()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "Project", "dtype": "object", "description": "Sample title, used as the extraction folder name."},
            {"name": "Description", "dtype": "object", "description": "HEC's description, or None."},
            {"name": "Tags", "dtype": "object", "description": "List of HEC tags (for example '2D')."},
            {"name": "PublishDate", "dtype": "object", "description": "UTC pandas Timestamp of the manifest, or NaT."},
            {"name": "ManifestKey", "dtype": "object", "description": "HEC manifest key identifying the sample version."},
            {"name": "Server", "dtype": "object", "description": "Example-project server URL."},
            {"name": "Bucket", "dtype": "object", "description": "Example-project bucket."},
            {"name": "File_Count", "dtype": "object", "description": "Manifest file count once downloaded, else None."},
            {"name": "Size_Bytes", "dtype": "object", "description": "Manifest total bytes once downloaded, else None."},
            {"name": "Status", "dtype": "object", "description": "Qualification note for the supported build, or None."},
        ],
    },
    "ras8_files": {
        "description": "Experimental. Ras8 component files found in a project's default folders; ready-to-run files excluded.",
        "accessor": "init_ras8_project(project).files_df",
        "source": "ras_commander.ras8.Ras8Prj.Ras8Prj._load_project_data()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "kind", "dtype": "object", "description": "geometry, plan, boundary_condition, result, terrain, or surface_layer."},
            {"name": "name", "dtype": "object", "description": "File name without the .h5 extension."},
            {"name": "path", "dtype": "object", "description": "pathlib.Path to the file."},
            {"name": "size_bytes", "dtype": "int64", "description": "Observed file size."},
            {"name": "mtime", "dtype": "datetime64[ns]", "description": "Observed modification time (UTC, naive)."},
        ],
    },
    "ras8_plan_df": {
        "description": "Experimental. One row per Ras8 plan file or plan association, with associated components and run artifacts.",
        "accessor": "init_ras8_project(project).plan_df",
        "source": "ras_commander.ras8.Ras8Prj.Ras8Prj._load_project_data()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "plan_name", "dtype": "object", "description": "Plan name (Plans/<name>.h5)."},
            {"name": "plan_file", "dtype": "object", "description": "Plan file Path, or None when missing."},
            {"name": "geometry_name", "dtype": "object", "description": "Associated geometry from the .ras file, or None."},
            {"name": "boundary_condition_name", "dtype": "object", "description": "Associated boundary conditions from the .ras file, or None."},
            {"name": "geometry_file", "dtype": "object", "description": "Existing geometry file Path, or None."},
            {"name": "boundary_condition_file", "dtype": "object", "description": "Existing boundary-condition file Path, or None."},
            {"name": "ready_to_run_file", "dtype": "object", "description": "Default ready-to-run Path, Plans/<plan>/<plan>.r2r.h5."},
            {"name": "ready_to_run_exists", "dtype": "bool", "description": "Whether the ready-to-run file exists."},
            {"name": "result_files", "dtype": "object", "description": "List of matching Results/*.h5 Paths."},
        ],
    },
    "ras8_geom_df": {
        "description": "Experimental. One row per Ras8 geometry file or geometry association.",
        "accessor": "init_ras8_project(project).geom_df",
        "source": "ras_commander.ras8.Ras8Prj.Ras8Prj._load_project_data()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_name", "dtype": "object", "description": "Geometry name (Geometries/<name>.h5)."},
            {"name": "geometry_file", "dtype": "object", "description": "Geometry file Path, or None when missing."},
            {"name": "terrain_name", "dtype": "object", "description": "Associated terrain, else the project default terrain, or None."},
            {"name": "n_value_layer_name", "dtype": "object", "description": "Associated Manning's n layer, or None."},
        ],
    },
    "ras8_mesh_cells": {
        "description": "Experimental. One row per Ras8 2D mesh cell read from a result file.",
        "accessor": "Ras8Results.get_mesh_cells(result, flow_area=None, include_geometry=True)",
        "source": "ras_commander.ras8.Ras8Results.Ras8Results.get_mesh_cells()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "flow_area", "dtype": "object", "description": "2D flow area name."},
            {"name": "cell_id", "dtype": "int64", "description": "Zero-based cell index."},
            {"name": "x", "dtype": "float64", "description": "Cell center x in the project projection."},
            {"name": "y", "dtype": "float64", "description": "Cell center y in the project projection."},
            {"name": "min_elevation", "dtype": "float64", "description": "Cell minimum elevation from the property tables."},
        ],
        "note": "include_geometry=True returns a GeoDataFrame with a point 'geometry' column.",
    },
    "ras8_mesh_faces": {
        "description": "Experimental. One row per Ras8 2D mesh face read from a result file.",
        "accessor": "Ras8Results.get_mesh_faces(result, flow_area=None, include_geometry=True)",
        "source": "ras_commander.ras8.Ras8Results.Ras8Results.get_mesh_faces()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "flow_area", "dtype": "object", "description": "2D flow area name."},
            {"name": "face_id", "dtype": "int64", "description": "Zero-based face index."},
            {"name": "cell_a", "dtype": "int64", "description": "Cell on the A side; positive velocity flows A to B."},
            {"name": "cell_b", "dtype": "int64", "description": "Cell on the B side, or -1 outside the perimeter."},
            {"name": "min_elevation", "dtype": "float64", "description": "Face minimum elevation from the property tables."},
        ],
        "note": "include_geometry=True returns a GeoDataFrame with a line 'geometry' column.",
    },
    "ras8_mesh_max": {
        "description": "Experimental. Per-cell or per-face maximum over a Ras8 output block.",
        "accessor": "Ras8Results.get_mesh_max(result, variable='depth', flow_area=None, include_geometry=True)",
        "source": "ras_commander.ras8.Ras8Results.Ras8Results.get_mesh_max()",
        "extra_columns": True,
        "dynamic": False,
        "columns": [
            {"name": "flow_area", "dtype": "object", "description": "2D flow area name."},
            {"name": "element_id", "dtype": "int64", "description": "Cell id (depth, water_surface) or face id (velocity)."},
            {"name": "max_value", "dtype": "float64", "description": "Maximum over output times; velocity uses magnitude."},
            {"name": "max_time", "dtype": "datetime64[ns]", "description": "First output time at which the maximum occurs."},
        ],
        "note": "include_geometry=True returns a GeoDataFrame with a 'geometry' column.",
    },
    "ras8_culvert_barrels": {
        "description": "Experimental. One row per Ras8 culvert barrel in a result file's geometry.",
        "accessor": "Ras8Results.get_culvert_barrels(result)",
        "source": "ras_commander.ras8.Ras8Results.Ras8Results.get_culvert_barrels()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "barrel_id", "dtype": "int64", "description": "Zero-based barrel index; column order of culvert results."},
            {"name": "name", "dtype": "object", "description": "Barrel name."},
            {"name": "barrel_properties", "dtype": "object", "description": "Barrel properties name."},
            {"name": "upstream_invert", "dtype": "float64", "description": "Upstream invert elevation."},
            {"name": "upstream_opening", "dtype": "object", "description": "Upstream opening name."},
            {"name": "downstream_invert", "dtype": "float64", "description": "Downstream invert elevation."},
            {"name": "downstream_opening", "dtype": "object", "description": "Downstream opening name."},
        ],
    },
    "ras8_result_timeseries": {
        "description": "Experimental. Ras8 time series frames: mesh cells or faces, culvert barrels, and Ras8's cell statistics.",
        "accessor": "Ras8Results.get_mesh_timeseries(...), get_culvert_timeseries(...), get_cell_statistics(...)",
        "source": "ras_commander.ras8.Ras8Results.Ras8Results",
        "extra_columns": True,
        "dynamic": True,
        "columns": [],
        "note": (
            "Time series frames are indexed by 'time' with one column per cell_id, face_id, or barrel name. "
            "get_cell_statistics is indexed by cell_id with one column per statistic named by Ras8 "
            "('Cell Max Depth' on the supported build)."
        ),
    },
    "plan_df": {
        "description": "One row per HEC-RAS plan in the project, with its linked geometry and flow files.",
        "accessor": "ras.plan_df  (or RasPrj instance .plan_df; refreshed by RasPrj.get_plan_entries())",
        "source": "RasPrj.get_plan_entries()",
        "extra_columns": True,  # additional key=value entries parsed from the .prj plan block
        "dynamic": False,
        "columns": [
            {"name": "plan_number", "dtype": "str", "description": "Plan identifier, e.g. '01'."},
            {"name": "unsteady_number", "dtype": "str | None", "description": "Linked unsteady-flow number, if the plan is unsteady."},
            {"name": "flow_type", "dtype": "str", "description": "Flow computation mode: 'Steady', 'Unsteady', 'Quasi-Unsteady', or 'Unknown'; orthogonal features such as sediment or dam breach are not flow types."},
            {"name": "geometry_number", "dtype": "str | None", "description": "Linked geometry number."},
            {"name": "geometry_type", "dtype": "str", "description": "Derived geometry class: '1D', '2D', '1D/2D', or 'Unknown'."},
            {"name": "has_1d_xs", "dtype": "boolean", "description": "Nullable flag indicating whether the linked geometry contains 1D cross sections."},
            {"name": "has_2d_mesh", "dtype": "boolean", "description": "Nullable flag indicating whether the linked geometry contains a 2D mesh."},
            {"name": "num_cross_sections", "dtype": "Int64", "description": "Nullable count of 1D cross sections in the linked geometry."},
            {"name": "mesh_cell_count", "dtype": "Int64", "description": "Nullable total 2D mesh cell count in the linked geometry."},
            {"name": "mesh_area_names", "dtype": "list[str] | None", "description": "Names of 2D flow areas in the linked geometry, when metadata is available."},
            {"name": "geometry_metadata_source", "dtype": "str", "description": "Metadata source used for classification: 'hdf', 'text', or 'unavailable'."},
            {"name": "geometry_metadata_valid", "dtype": "boolean", "description": "Whether linked-geometry metadata was successfully classified."},
            {"name": "geometry_metadata_error", "dtype": "str | None", "description": "Diagnostic retained when geometry metadata inspection failed or fell back."},
            {"name": "plan_type", "dtype": "str", "description": "Finite compute class: 'steady_1d', 'unsteady_1d', 'unsteady_2d', 'unsteady_1d_2d', 'quasi_unsteady_1d', or 'unknown'."},
            {"name": "plan_classification_valid", "dtype": "boolean", "description": "Whether flow and geometry metadata produce a supported, unambiguous compute class."},
            {"name": "plan_classification_reason", "dtype": "str | None", "description": "Reason an unsupported or ambiguous plan classified as 'unknown'."},
            {"name": "Geom File", "dtype": "str", "description": "Geometry file name (e.g. 'project.g01')."},
            {"name": "Geom Path", "dtype": "str", "description": "Absolute path to the geometry file."},
            {"name": "Flow File", "dtype": "str", "description": "Normalized flow-file number for steady .f##, unsteady .u##, or quasi-unsteady .q## input."},
            {"name": "Flow Path", "dtype": "str", "description": "Absolute path to the flow file."},
            {"name": "Sediment File", "dtype": "str | None", "description": "Normalized sediment-file number selected by the plan, if present."},
            {"name": "Sediment Path", "dtype": "str | None", "description": "Absolute path expected for the selected sediment file; existence/readiness is reported by the asset inventory."},
            {"name": "breach_definition_count", "dtype": "Int64", "description": "Number of stored Breach Loc definitions; zero means none were found and null means inspection failed."},
            {"name": "breach_active_count", "dtype": "Int64", "description": "Number of stored definitions whose local RasBreach is_active flag is true; not evidence that a breach initiated."},
            {"name": "Output Interval", "dtype": "str | None", "description": "Hydrograph output interval string (`Output Interval=`), e.g. '15MIN'; None when absent."},
            {"name": "Instantaneous Interval", "dtype": "str | None", "description": "Detailed output interval string (`Instantaneous Interval=`); None when absent."},
            {"name": "Write Detailed", "dtype": "str | None", "description": "Detailed-log flag string (`Write Detailed=`); None when absent."},
            {"name": "HDF Write Warmup", "dtype": "str | None", "description": "HDF5 write-warmup toggle as written in the plan (`-1` on, `0` off); None when absent."},
            {"name": "HDF Write Time Slices", "dtype": "str | None", "description": "HDF5 write-time-slices toggle as written in the plan; None when absent."},
            {"name": "HDF Flush", "dtype": "str | None", "description": "HDF5 commit-writes toggle as written in the plan; None when absent."},
            {"name": "HDF Compression", "dtype": "str | None", "description": "HDF5 gzip level string (`HDF Compression=`, 0 = off); None when absent (HEC-RAS default 1)."},
            {"name": "HDF Chunk Size", "dtype": "str | None", "description": "HDF5 maximum chunk size in MB as written in the plan; None when absent."},
            {"name": "HDF Spatial Parts", "dtype": "str | None", "description": "HDF5 spatial chunk parts as written in the plan; None when absent."},
            {"name": "HDF Use Max Rows", "dtype": "str | None", "description": "HDF5 use-maximum-rows toggle as written in the plan; None when absent."},
            {"name": "HDF Fixed Rows", "dtype": "str | None", "description": "HDF5 fixed time rows per chunk as written in the plan; None when absent."},
            {"name": "full_path", "dtype": "str", "description": "Absolute path to the plan file (e.g. 'project.p01')."},
        ],
    },
    "geom_df": {
        "description": "One row per geometry file, with parsed structure counts and 1D/2D presence flags.",
        "accessor": "ras.geom_df  (refreshed by RasPrj.get_geom_entries())",
        "source": "RasPrj.get_geom_entries() (counts via GeomMetadata.get_geometry_counts(), HDF-preferred)",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geom_file", "dtype": "str", "description": "Geometry file name (e.g. 'project.g01')."},
            {"name": "geom_number", "dtype": "str", "description": "Geometry identifier, e.g. '01'."},
            {"name": "full_path", "dtype": "str", "description": "Absolute path to the geometry file."},
            {"name": "hdf_path", "dtype": "str | None", "description": "Absolute path to the geometry HDF (.g##.hdf), if present."},
            {"name": "geom_title", "dtype": "str", "description": "Title from the 'Geom Title=' line."},
            {"name": "description", "dtype": "str", "description": "Text from the BEGIN/END DESCRIPTION block."},
            {"name": "geometry_type", "dtype": "str", "description": "Derived geometry class: '1D', '2D', '1D/2D', or 'Unknown'."},
            {"name": "has_1d_xs", "dtype": "boolean", "description": "Nullable flag indicating whether the geometry contains 1D cross sections."},
            {"name": "has_2d_mesh", "dtype": "boolean", "description": "Nullable flag indicating whether geometry text declares a 2D flow area or HDF metadata identifies a mesh area."},
            {"name": "num_cross_sections", "dtype": "Int64", "description": "Nullable count of 1D cross sections."},
            {"name": "num_inline_structures", "dtype": "Int64", "description": "Nullable count of inline structures."},
            {"name": "num_bridges", "dtype": "Int64", "description": "Nullable count of bridges."},
            {"name": "num_culverts", "dtype": "Int64", "description": "Nullable count of culverts."},
            {"name": "num_weirs", "dtype": "Int64", "description": "Nullable count of weirs."},
            {"name": "num_gates", "dtype": "Int64", "description": "Nullable count of gates."},
            {"name": "num_lateral_structures", "dtype": "Int64", "description": "Nullable count of lateral structures."},
            {"name": "num_sa_2d_connections", "dtype": "Int64", "description": "Nullable count of storage-area / 2D connections."},
            {"name": "mesh_cell_count", "dtype": "Int64", "description": "Nullable total 2D mesh cell count across areas."},
            {"name": "mesh_area_names", "dtype": "list[str]", "description": "Names of the 2D flow areas."},
            {"name": "geometry_metadata_source", "dtype": "str", "description": "Metadata source used for classification: 'hdf', 'text', or 'unavailable'."},
            {"name": "geometry_metadata_valid", "dtype": "boolean", "description": "Whether geometry metadata was successfully classified."},
            {"name": "geometry_metadata_error", "dtype": "str | None", "description": "Diagnostic retained when HDF or text metadata inspection failed or fell back."},
        ],
    },
    "geometry_associations": {
        "description": "Live compiled-HDF terrain and classification associations, one row per project geometry.",
        "accessor": "RasMap.list_geometry_associations(...)",
        "source": "RasMap.list_geometry_associations()",
        "extra_columns": False,
        "dynamic": False,
        "columns": _GEOMETRY_ASSOCIATION_COLUMNS,
        "note": "Values are read live and are intentionally not cached on geom_df or plan_df.",
    },
    "geometry_association_validation": {
        "description": "Live geometry-association inventory with required-layer validation results.",
        "accessor": "RasMap.validate_geometry_associations(...)",
        "source": "RasMap.validate_geometry_associations()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            *_GEOMETRY_ASSOCIATION_COLUMNS,
            {"name": "missing_required_layers", "dtype": "tuple[str, ...]", "description": "Required association types absent from the compiled geometry HDF."},
            {"name": "broken_association_layers", "dtype": "tuple[str, ...]", "description": "Associated layer paths that do not resolve to existing HDF files."},
            {"name": "passed", "dtype": "bool", "description": "Whether every requested association validation gate passed."},
            {"name": "failure_reason", "dtype": "str", "description": "Human-readable validation failures, or an empty string on success."},
        ],
        "note": "Values are read live and are intentionally not cached on geom_df or plan_df.",
    },
    "boundaries_df": {
        "description": "One row per boundary condition across the project's unsteady flow files.",
        "accessor": "ras.boundaries_df  (refreshed by RasPrj.get_boundary_conditions())",
        "source": "RasPrj.get_boundary_conditions() / RasPrj._parse_boundary_condition()",
        "extra_columns": True,  # merged columns from unsteady_df
        "dynamic": False,
        "columns": [
            {"name": "unsteady_number", "dtype": "str", "description": "Unsteady-flow file number the BC belongs to."},
            {"name": "boundary_condition_number", "dtype": "int", "description": "1-based index of the BC within its unsteady file."},
            {"name": "river_reach_name", "dtype": "str", "description": "Compatibility alias of `river` (Boundary Location field 1). Prefer `river` and `reach`."},
            {"name": "river", "dtype": "str", "description": "River name of a 1D BC (Boundary Location field 1); empty otherwise."},
            {"name": "reach", "dtype": "str", "description": "Reach name of a 1D BC (Boundary Location field 2); empty otherwise."},
            {"name": "river_station", "dtype": "str", "description": "River station of a 1D BC (Boundary Location field 3); empty otherwise. Through 0.124.0 this column held the reach name."},
            {"name": "downstream_river_station", "dtype": "str", "description": "Downstream river station for uniform lateral inflow and groundwater interflow BCs (Boundary Location field 4); empty otherwise."},
            {"name": "structure_name", "dtype": "str", "description": "Structure or SA/2D connection name for gate and rule BCs (Boundary Location field 5); empty otherwise."},
            {"name": "storage_area_name", "dtype": "str", "description": "Storage area or 2D flow area named by the BC (Boundary Location field 6); the unsteady file uses one field for both. Through 0.124.0 this column held the 1D river station."},
            {"name": "pump_station_name", "dtype": "str", "description": "Pump station the BC is attached to (Boundary Location field 7); empty otherwise. Through 0.124.0 this column held field 4."},
            {"name": "area_2d", "dtype": "str", "description": "Storage area or 2D flow area named by the BC (Boundary Location field 6); same value as `storage_area_name`."},
            {"name": "bc_line_name", "dtype": "str", "description": "Named 2D BC line (Boundary Location field 8), if any."},
            {"name": "bc_type", "dtype": "str", "description": "Boundary type, e.g. 'Flow Hydrograph', 'Stage Hydrograph', 'Rating Curve', 'Normal Depth', 'Lateral Inflow', 'Uniform Lateral Inflow', 'Gate Opening', 'T.S. Gate Openings', 'Unknown'."},
        ],
    },
    "rasmap_df": {
        "description": "Single-row frame of RASMapper paths, settings, and parse provenance.",
        "accessor": "ras.rasmap_df  (built by RasMap.initialize_rasmap_df())",
        "source": "_rasmap_schema.create_rasmap_dataframe() (shape) + RasMap.parse_rasmap() (.rasmap XML)",
        # shape_fn: zero-arg callable returning this frame's empty shape; the docs build's schema
        # validator (validate_api_schemas.py) calls it and fails the build if these columns drift.
        "shape_fn": "ras_commander._rasmap_schema.create_rasmap_dataframe",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "projection_path", "dtype": "str | None", "description": "Path to the projection (.prj) referenced by the .rasmap."},
            {"name": "profile_lines_path", "dtype": "list", "description": "Profile-line layer paths."},
            {"name": "soil_layer_path", "dtype": "list", "description": "Soil-layer (infiltration) paths."},
            {"name": "infiltration_hdf_path", "dtype": "list", "description": "Infiltration HDF layer paths."},
            {"name": "landcover_hdf_path", "dtype": "list", "description": "Land-cover HDF layer paths."},
            {"name": "terrain_hdf_path", "dtype": "list", "description": "Terrain HDF layer paths."},
            {"name": "reference_map_layer_names", "dtype": "list", "description": "Names of reference map layers."},
            {"name": "reference_map_layer_path", "dtype": "list", "description": "Paths of reference map layers."},
            {"name": "basemap_layer_names", "dtype": "list", "description": "Names of basemap layers."},
            {"name": "basemap_layer_path", "dtype": "list", "description": "Paths of basemap layers."},
            {"name": "current_settings", "dtype": "dict", "description": "RASMapper current-settings map (rendering/units/etc.)."},
            {"name": "rasmap_path", "dtype": "str | None", "description": "Expected or parsed .rasmap path."},
            {"name": "rasmap_status", "dtype": "str", "description": "absent, parsed, parsed_with_errors, or failed."},
            {"name": "rasmap_error", "dtype": "str | None", "description": "Document-level parse failure, when status is failed."},
            {"name": "rasmap_field_errors", "dtype": "dict", "description": "Per-field extraction errors retained after partial parsing."},
        ],
    },
    "network_edge_coverage": {
        "description": (
            "One extent-first row per retained HEC-RAS model footprint and "
            "network edge."
        ),
        "accessor": "RasNetworkConflation.classify_edges(...).coverage_df",
        "source": "RasNetworkConflation.classify_edges()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Owning HEC-RAS geometry/model identifier."},
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "inside_length", "dtype": "float64", "description": "Edge length inside the model footprint in analysis-CRS units."},
            {"name": "edge_length", "dtype": "float64", "description": "Full edge length in analysis-CRS units."},
            {"name": "inside_fraction", "dtype": "float64", "description": "inside_length divided by edge_length."},
            {"name": "extent_status", "dtype": "str", "description": "inside, partial, or optionally outside."},
            {"name": "to_edge_id", "dtype": "str | None", "description": "Adapter-normalized downstream edge identifier."},
            {"name": "from_node", "dtype": "str | None", "description": "Adapter-normalized upstream node or nexus identifier."},
            {"name": "to_node", "dtype": "str | None", "description": "Adapter-normalized downstream node or nexus identifier."},
            {"name": "stream_order", "dtype": "float64 | None", "description": "Adapter-normalized stream order."},
            {"name": "drainage_area", "dtype": "float64 | None", "description": "Adapter-normalized drainage area; total upstream area is preferred when available."},
            {"name": "hydrosequence", "dtype": "float64 | None", "description": "Adapter-normalized hydrosequence."},
            {"name": "adapter", "dtype": "str", "description": "Network schema adapter used for normalization."},
            {"name": "geometry", "dtype": "geometry", "description": "Full network edge geometry."},
        ],
    },
    "network_edge_coverage_parts": {
        "description": (
            "Directed contiguous portions of network edges inside individual "
            "HEC-RAS model footprints."
        ),
        "accessor": "RasNetworkConflation.classify_edges(...).coverage_parts_df",
        "source": "RasNetworkConflation.classify_edges()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Owning HEC-RAS geometry/model identifier."},
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "part_index", "dtype": "int64", "description": "Zero-based contiguous coverage-part index for the model/edge pair."},
            {"name": "part_length", "dtype": "float64", "description": "Length of this covered edge part."},
            {"name": "edge_length", "dtype": "float64", "description": "Full directed edge length."},
            {"name": "coverage_start", "dtype": "float64", "description": "Part start measure from the edge's first coordinate."},
            {"name": "coverage_end", "dtype": "float64", "description": "Part end measure from the edge's first coordinate."},
            {"name": "coverage_start_fraction", "dtype": "float64", "description": "Normalized start measure in [0, 1]."},
            {"name": "coverage_end_fraction", "dtype": "float64", "description": "Normalized end measure in [0, 1]."},
            {"name": "extent_status", "dtype": "str", "description": "Overall model/edge relationship: inside or partial."},
            {"name": "adapter", "dtype": "str", "description": "Network schema adapter used for normalization."},
            {"name": "geometry", "dtype": "geometry", "description": "Contiguous covered portion of the network edge."},
        ],
    },
    "network_edge_coverage_summary": {
        "description": "Combined multi-model footprint coverage for each directed network edge.",
        "accessor": "RasNetworkConflation.classify_edges(...).edge_summary_df",
        "source": "RasNetworkConflation.classify_edges()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "model_count", "dtype": "int64", "description": "Distinct models with positive edge coverage."},
            {"name": "coverage_part_count", "dtype": "int64", "description": "Total contiguous model coverage parts."},
            {"name": "inside_length_sum", "dtype": "float64", "description": "Sum of model-covered lengths, including overlap multiplicity."},
            {"name": "union_length", "dtype": "float64", "description": "Length covered by at least one model."},
            {"name": "edge_length", "dtype": "float64", "description": "Full directed edge length."},
            {"name": "union_fraction", "dtype": "float64", "description": "Fraction covered by the union of model footprints."},
            {"name": "overlap_length", "dtype": "float64", "description": "Coverage length counted by more than one model, including multiplicity."},
            {"name": "overlap_fraction", "dtype": "float64", "description": "Overlap length divided by edge length."},
            {"name": "gap_length", "dtype": "float64", "description": "Edge length not covered by any model."},
            {"name": "gap_fraction", "dtype": "float64", "description": "Gap length divided by edge length."},
            {"name": "fully_covered", "dtype": "bool", "description": "Whether union coverage reaches the entire edge within tolerance."},
            {"name": "has_overlap", "dtype": "bool", "description": "Whether material multi-model coverage overlap exists."},
            {"name": "has_gap", "dtype": "bool", "description": "Whether material uncovered edge length exists."},
            {"name": "source_geometry_ids", "dtype": "tuple[str, ...]", "description": "Sorted covering model identifiers."},
            {"name": "adapter", "dtype": "str", "description": "Network schema adapter used for normalization."},
            {"name": "geometry", "dtype": "geometry", "description": "Full directed network edge."},
        ],
    },
    "network_model_overlap": {
        "description": "Pairwise contiguous overlap zones between model footprints on one network edge.",
        "accessor": "RasNetworkConflation.classify_edges(...).model_overlap_df",
        "source": "RasNetworkConflation.classify_edges()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "geometry_id_a", "dtype": "str", "description": "First model identifier in deterministic lexical order."},
            {"name": "geometry_id_b", "dtype": "str", "description": "Second model identifier in deterministic lexical order."},
            {"name": "overlap_part_index", "dtype": "int64", "description": "Zero-based contiguous pair-overlap index."},
            {"name": "overlap_start", "dtype": "float64", "description": "Directed start measure of the overlap."},
            {"name": "overlap_end", "dtype": "float64", "description": "Directed end measure of the overlap."},
            {"name": "overlap_length", "dtype": "float64", "description": "Length of this overlap part."},
            {"name": "overlap_fraction", "dtype": "float64", "description": "Overlap-part length divided by edge length."},
            {"name": "geometry", "dtype": "geometry", "description": "Contiguous pairwise overlap geometry."},
        ],
    },
    "network_edge_coverage_plans": {
        "description": "One selected source-model coverage chain per directed network edge.",
        "accessor": "RasNetworkConflation.plan_edge_coverage(...).plans_df",
        "source": "RasNetworkConflation.plan_edge_coverage()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "status", "dtype": "str", "description": "single_source_ready, multi_source_ready, coverage_gap, or uncovered."},
            {"name": "edge_length", "dtype": "float64", "description": "Full directed edge length."},
            {"name": "selected_model_count", "dtype": "int64", "description": "Number of distinct source models selected for the chain."},
            {"name": "selected_slice_count", "dtype": "int64", "description": "Number of contiguous source coverage slices selected for the chain."},
            {"name": "source_geometry_ids", "dtype": "tuple[str, ...]", "description": "Distinct selected source identifiers in first-use order."},
            {"name": "source_slice_geometry_ids", "dtype": "tuple[str, ...]", "description": "Source identifier for each upstream-to-downstream coverage slice; identifiers may repeat."},
            {"name": "covered_length", "dtype": "float64", "description": "Target length covered by the selected chain."},
            {"name": "coverage_fraction", "dtype": "float64", "description": "Covered length divided by edge length."},
            {"name": "total_gap_length", "dtype": "float64", "description": "Sum of uncovered intervals in the selected chain."},
            {"name": "maximum_gap_length", "dtype": "float64", "description": "Largest uncovered interval."},
            {"name": "fully_covered", "dtype": "bool", "description": "Whether all gaps are within the configured tolerance."},
            {"name": "orientation_source", "dtype": "str", "description": "Source used to define upstream-to-downstream measures."},
            {"name": "geometry", "dtype": "geometry", "description": "Full directed network edge."},
        ],
    },
    "network_edge_source_slices": {
        "description": "Selected source ownership intervals for a network-edge coverage plan.",
        "accessor": "RasNetworkConflation.plan_edge_coverage(...).source_slices_df",
        "source": "RasNetworkConflation.plan_edge_coverage()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "source_order", "dtype": "int64", "description": "Zero-based upstream-to-downstream source order."},
            {"name": "geometry_id", "dtype": "str", "description": "Selected HEC-RAS source model identifier."},
            {"name": "coverage_start", "dtype": "float64", "description": "Available source coverage start measure."},
            {"name": "coverage_end", "dtype": "float64", "description": "Available source coverage end measure."},
            {"name": "retained_start", "dtype": "float64", "description": "Planned start of source ownership."},
            {"name": "retained_end", "dtype": "float64", "description": "Planned end of source ownership."},
            {"name": "retained_length", "dtype": "float64", "description": "Length assigned to the source."},
            {"name": "geometry", "dtype": "geometry", "description": "Assigned directed network-edge portion."},
        ],
    },
    "network_edge_seams": {
        "description": "Planned transitions between consecutive source coverage slices on a network edge.",
        "accessor": "RasNetworkConflation.plan_edge_coverage(...).seams_df",
        "source": "RasNetworkConflation.plan_edge_coverage()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "seam_index", "dtype": "int64", "description": "Zero-based seam order."},
            {"name": "upstream_geometry_id", "dtype": "str", "description": "Source model upstream of the seam."},
            {"name": "downstream_geometry_id", "dtype": "str", "description": "Source model downstream of the seam."},
            {"name": "relationship", "dtype": "str", "description": "overlap, touching, or gap."},
            {"name": "overlap_start", "dtype": "float64 | None", "description": "Start measure of the shared coverage zone."},
            {"name": "overlap_end", "dtype": "float64 | None", "description": "End measure of the shared coverage zone."},
            {"name": "overlap_length", "dtype": "float64", "description": "Shared coverage length."},
            {"name": "gap_length", "dtype": "float64", "description": "Uncovered distance between sources."},
            {"name": "seam_measure", "dtype": "float64", "description": "Provisional directed handoff measure."},
            {"name": "seam_fraction", "dtype": "float64", "description": "Provisional handoff measure divided by edge length."},
            {"name": "geometry", "dtype": "geometry", "description": "Provisional handoff point on the network edge."},
        ],
    },
    "breakout_1d_source_models": {
        "description": "Normalized steady 1D source model metadata for network breakout planning.",
        "accessor": "RasBreakout1D.catalog_sources(...).models_df",
        "source": "RasBreakout1D.catalog_sources()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Stable caller-defined source geometry/model identifier."},
            {"name": "project_path", "dtype": "str", "description": "Absolute HEC-RAS project path."},
            {"name": "project_name", "dtype": "str", "description": "HEC-RAS project basename."},
            {"name": "plan_number", "dtype": "str", "description": "Selected steady plan number."},
            {"name": "geometry_path", "dtype": "str", "description": "Selected geometry text-file path."},
            {"name": "flow_path", "dtype": "str", "description": "Selected steady-flow file path."},
            {"name": "geometry_sha256", "dtype": "str", "description": "Exact source geometry SHA-256."},
            {"name": "duplicate_of", "dtype": "str | None", "description": "Canonical model ID for an exact geometry duplicate."},
            {"name": "included", "dtype": "bool", "description": "Whether the source participates in spatial planning."},
            {"name": "project_crs", "dtype": "str | None", "description": "Source project CRS when available."},
            {"name": "units_system", "dtype": "str | None", "description": "English or SI project units declaration."},
            {"name": "ras_version", "dtype": "str | None", "description": "Selected plan's HEC-RAS program version."},
            {"name": "profile_count", "dtype": "int64", "description": "Steady profile count."},
            {"name": "profile_names", "dtype": "tuple[str, ...]", "description": "Steady profile names in source order."},
        ],
    },
    "breakout_1d_source_footprints": {
        "description": "Deduplicated source model footprints used for network coverage classification.",
        "accessor": "RasBreakout1D.catalog_sources(...).footprints_gdf",
        "source": "RasBreakout1D.catalog_sources()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Stable source model identifier."},
            {"name": "footprint_source", "dtype": "str", "description": "supplied, geometry_hdf, geometry_text_footprint, or geometry_text_convex_hull."},
            {"name": "geometry", "dtype": "geometry", "description": "Source model footprint in the catalog analysis CRS."},
        ],
    },
    "breakout_1d_source_centerlines": {
        "description": "Source river centerlines keyed by globally unique model/reach identifiers.",
        "accessor": "RasBreakout1D.catalog_sources(...).centerlines_gdf",
        "source": "RasBreakout1D.catalog_sources()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Stable source model identifier."},
            {"name": "reach_id", "dtype": "str", "description": "Composite source-model/river/reach identifier."},
            {"name": "river", "dtype": "str", "description": "Source HEC-RAS river name."},
            {"name": "reach", "dtype": "str", "description": "Source HEC-RAS reach name."},
            {"name": "geometry", "dtype": "geometry", "description": "Source river centerline."},
        ],
    },
    "breakout_1d_source_cross_sections": {
        "description": "Source cross-section cut lines keyed by globally unique identifiers.",
        "accessor": "RasBreakout1D.catalog_sources(...).cross_sections_gdf",
        "source": "RasBreakout1D.catalog_sources()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Stable source model identifier."},
            {"name": "reach_id", "dtype": "str", "description": "Composite source-model/river/reach identifier."},
            {"name": "xs_id", "dtype": "str", "description": "Composite source reach and station identifier."},
            {"name": "river", "dtype": "str", "description": "Source HEC-RAS river name."},
            {"name": "reach", "dtype": "str", "description": "Source HEC-RAS reach name."},
            {"name": "station", "dtype": "str", "description": "Source HEC-RAS river station."},
            {"name": "geometry", "dtype": "geometry", "description": "Source cross-section GIS cut line."},
        ],
    },
    "breakout_1d_reach_assignments": {
        "description": "Best source-reach assignment for every extent candidate on one network edge.",
        "accessor": "RasBreakout1D.plan_network_edge(...).reach_assignments_df",
        "source": "RasBreakout1D.plan_network_edge()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Stable source model identifier."},
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "reach_id", "dtype": "str | None", "description": "Best matching composite source-reach identifier."},
            {"name": "river", "dtype": "str | None", "description": "Source HEC-RAS river name."},
            {"name": "reach", "dtype": "str | None", "description": "Source HEC-RAS reach name."},
            {"name": "xs_intersection_count", "dtype": "int64", "description": "Cross-section cut lines from the selected reach intersecting the edge or its tolerance buffer."},
            {"name": "xs_measure_start", "dtype": "float64 | None", "description": "First directed edge measure represented by an intersecting cross section."},
            {"name": "xs_measure_end", "dtype": "float64 | None", "description": "Last directed edge measure represented by an intersecting cross section."},
            {"name": "xs_sequence", "dtype": "str", "description": "with_edge, against_edge, ambiguous, insufficient, or unavailable."},
            {"name": "centerline_offset_mean", "dtype": "float64 | None", "description": "Mean sampled edge-to-source-centerline offset in analysis-CRS units."},
            {"name": "status", "dtype": "str", "description": "confirmed, ambiguous, or unmatched."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable rejection or ambiguity reasons."},
            {"name": "geometry", "dtype": "geometry | None", "description": "Selected source river centerline."},
        ],
    },
    "breakout_1d_handoff_diagnostics": {
        "description": "Cross-model centerline and cross-section eligibility checks at each planned handoff.",
        "accessor": "RasBreakout1D.plan_network_edge(...).handoff_diagnostics_df",
        "source": "RasBreakout1D.plan_network_edge()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized network edge identifier."},
            {"name": "seam_index", "dtype": "int64", "description": "Zero-based handoff order along the directed network edge."},
            {"name": "upstream_geometry_id", "dtype": "str", "description": "Planned upstream source model."},
            {"name": "downstream_geometry_id", "dtype": "str", "description": "Planned downstream source model."},
            {"name": "upstream_reach_id", "dtype": "str | None", "description": "Confirmed upstream source reach."},
            {"name": "downstream_reach_id", "dtype": "str | None", "description": "Confirmed downstream source reach."},
            {"name": "centerline_distance", "dtype": "float64 | None", "description": "Minimum distance between the two selected source centerlines."},
            {"name": "centerline_intersects", "dtype": "bool", "description": "Whether the selected source centerlines intersect."},
            {"name": "upstream_xs_intersect_both_count", "dtype": "int64", "description": "Upstream-source cross sections intersecting both selected centerlines."},
            {"name": "downstream_xs_intersect_both_count", "dtype": "int64", "description": "Downstream-source cross sections intersecting both selected centerlines."},
            {"name": "upstream_xs_intersect_both_ids", "dtype": "tuple[str, ...]", "description": "Upstream-source cross-section IDs intersecting both selected centerlines."},
            {"name": "downstream_xs_intersect_both_ids", "dtype": "tuple[str, ...]", "description": "Downstream-source cross-section IDs intersecting both selected centerlines."},
            {"name": "cross_centerline_xs_count", "dtype": "int64", "description": "Total source cross sections intersecting both selected centerlines."},
            {"name": "cross_centerline_xs_ids", "dtype": "tuple[str, ...]", "description": "All source cross-section IDs intersecting both selected centerlines."},
            {"name": "max_cross_centerline_xs", "dtype": "int64", "description": "Maximum permitted count before the handoff fails closed."},
            {"name": "handoff_eligible", "dtype": "bool", "description": "Whether the source pair passes the implemented handoff checks."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable handoff rejection reasons."},
            {"name": "geometry", "dtype": "geometry", "description": "Provisional footprint seam point on the network edge."},
        ],
    },
    "breakout_1d_assembly_station_map": {
        "description": "Source-to-destination node provenance and restationed reach lengths for a multi-source 1D assembly.",
        "accessor": "RasBreakout1D.assemble_network_edge(...).station_map_gdf",
        "source": "RasBreakout1D.assemble_network_edge()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "node_index", "dtype": "int64", "description": "Zero-based upstream-to-downstream destination node order."},
            {"name": "source_geometry_id", "dtype": "str", "description": "Stable source model identifier."},
            {"name": "source_reach_id", "dtype": "str", "description": "Composite source-model/river/reach identifier."},
            {"name": "source_river", "dtype": "str", "description": "Original source river name."},
            {"name": "source_reach", "dtype": "str", "description": "Original source reach name."},
            {"name": "source_node_type", "dtype": "int64", "description": "HEC-RAS Type RM node code; 1 identifies a natural cross section."},
            {"name": "source_station", "dtype": "str", "description": "Original source river station."},
            {"name": "destination_river", "dtype": "str", "description": "Assembled river name."},
            {"name": "destination_reach", "dtype": "str", "description": "Assembled reach name."},
            {"name": "destination_station", "dtype": "str", "description": "River station recomputed from the assembled downstream terminus."},
            {"name": "centerline_measure", "dtype": "float64", "description": "Distance downstream from the assembled centerline start."},
            {"name": "left_length", "dtype": "float64 | None", "description": "Written LOB reach length; null for non-cross-section nodes."},
            {"name": "channel_length", "dtype": "float64 | None", "description": "Written main-channel reach length; null for non-cross-section nodes."},
            {"name": "right_length", "dtype": "float64 | None", "description": "Written ROB reach length; null for non-cross-section nodes."},
            {"name": "length_policy", "dtype": "str", "description": "Source-preserved, regenerated, join-only, provisional, or terminal length treatment."},
            {"name": "in_direct_domain", "dtype": "bool", "description": "Whether this natural cross section directly intersects the target network edge in its owned interval."},
            {"name": "in_inundation_domain", "dtype": "bool", "description": "Whether this natural cross section belongs to the strict raster-export domain including requested overlap."},
            {"name": "is_join_upstream", "dtype": "bool", "description": "Whether this is the upstream cross section adjacent to a source seam."},
            {"name": "is_join_downstream", "dtype": "bool", "description": "Whether this is the downstream cross section adjacent to a source seam."},
            {"name": "source_payload_sha256", "dtype": "str", "description": "SHA-256 of the complete source node payload after the Type RM line."},
            {"name": "geometry", "dtype": "geometry", "description": "Source cross-section cut line or interpolated structure point."},
        ],
    },
    "breakout_1d_assembly_seams": {
        "description": "Resolved centerline joins and join-adjacent reach-length evidence for a multi-source 1D assembly.",
        "accessor": "RasBreakout1D.assemble_network_edge(...).seams_gdf",
        "source": "RasBreakout1D.assemble_network_edge()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "edge_id", "dtype": "str", "description": "Adapter-normalized target network edge identifier."},
            {"name": "seam_index", "dtype": "int64", "description": "Zero-based upstream-to-downstream seam order."},
            {"name": "upstream_geometry_id", "dtype": "str", "description": "Source model upstream of the resolved seam."},
            {"name": "downstream_geometry_id", "dtype": "str", "description": "Source model downstream of the resolved seam."},
            {"name": "join_method", "dtype": "str", "description": "centerline_intersection or nearest_connector."},
            {"name": "connector_length", "dtype": "float64", "description": "Length of the straight connection when source centerlines do not intersect."},
            {"name": "edge_measure", "dtype": "float64", "description": "Resolved seam measure along the directed network edge."},
            {"name": "upstream_source_measure", "dtype": "float64", "description": "Join measure on the upstream source centerline."},
            {"name": "downstream_source_measure", "dtype": "float64", "description": "Join measure on the downstream source centerline."},
            {"name": "upstream_source_station", "dtype": "str", "description": "Original upstream join-adjacent cross-section station."},
            {"name": "downstream_source_station", "dtype": "str", "description": "Original downstream join-adjacent cross-section station."},
            {"name": "upstream_destination_station", "dtype": "str", "description": "Restationed upstream join-adjacent cross section."},
            {"name": "downstream_destination_station", "dtype": "str", "description": "Restationed downstream join-adjacent cross section."},
            {"name": "join_left_length", "dtype": "float64", "description": "Written LOB length across the seam interval."},
            {"name": "join_channel_length", "dtype": "float64", "description": "Centerline-derived main-channel length across the seam interval."},
            {"name": "join_right_length", "dtype": "float64", "description": "Written ROB length across the seam interval."},
            {"name": "length_policy", "dtype": "str", "description": "Flow-path treatment applied to the seam interval."},
            {"name": "geometry", "dtype": "geometry", "description": "Resolved intersection point or nearest straight connector."},
        ],
    },
    "hydrofabric_matches": {
        "description": (
            "One explicit matched, ambiguous, or unmatched row per HEC-RAS "
            "geometry, reach, and cross section."
        ),
        "accessor": "RasNetworkConflation.conflate(...).matches",
        "source": "RasNetworkConflation.conflate()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "element_type", "dtype": "str", "description": "Model element granularity: geometry, reach, or cross_section."},
            {"name": "geometry_id", "dtype": "str", "description": "Owning HEC-RAS geometry/model identifier."},
            {"name": "reach_id", "dtype": "str | None", "description": "Reach identifier for reach and cross-section rows."},
            {"name": "xs_id", "dtype": "str | None", "description": "Cross-section identifier for cross-section rows."},
            {"name": "feature_id", "dtype": "str | None", "description": "Accepted hydrofabric identifier; null for ambiguous and unmatched rows."},
            {"name": "best_candidate_feature_id", "dtype": "str | None", "description": "Highest-scoring candidate retained for audit even when no match is accepted."},
            {"name": "status", "dtype": "str", "description": "Explicit matched, ambiguous, or unmatched status."},
            {"name": "confidence_score", "dtype": "float64", "description": "Top normalized multi-criteria score in [0, 1]."},
            {"name": "score_margin", "dtype": "float64 | None", "description": "Top score minus runner-up score."},
            {"name": "candidate_count", "dtype": "int64", "description": "Number of candidates evaluated for the element."},
            {"name": "match_method", "dtype": "str", "description": "Multi-criteria resolution or explicit no-candidate method."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable supporting and status reason codes."},
            {"name": "adapter", "dtype": "str", "description": "Hydrofabric adapter used for schema normalization."},
            {"name": "flowpath_measure", "dtype": "float64 | None", "description": "Cross-section measure from the flowpath geometry start in analysis-CRS units."},
            {"name": "flowpath_measure_fraction", "dtype": "float64 | None", "description": "Normalized cross-section measure from 0 at flowpath start to 1 at its end."},
            {"name": "flowpath_measure_from_end", "dtype": "float64 | None", "description": "Cross-section measure from the flowpath geometry end in analysis-CRS units."},
            {"name": "measure_method", "dtype": "str | None", "description": "intersection or nearest method used for an accepted cross-section measure."},
            {"name": "offset_distance", "dtype": "float64 | None", "description": "Cross-section-to-flowpath offset in analysis-CRS units."},
            {"name": "geometry", "dtype": "geometry", "description": "Source HEC-RAS model-element geometry."},
        ],
    },
    "hydrofabric_candidates": {
        "description": (
            "Ranked hydrofabric candidates with all spatial, topological, and "
            "hydrologic score evidence."
        ),
        "accessor": "RasNetworkConflation.conflate(...).candidates",
        "source": "RasNetworkConflation.conflate()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "element_type", "dtype": "str", "description": "Model element granularity: geometry, reach, or cross_section."},
            {"name": "geometry_id", "dtype": "str", "description": "Owning HEC-RAS geometry/model identifier."},
            {"name": "reach_id", "dtype": "str | None", "description": "Reach identifier when applicable."},
            {"name": "xs_id", "dtype": "str | None", "description": "Cross-section identifier when applicable."},
            {"name": "feature_id", "dtype": "str", "description": "Candidate hydrofabric feature identifier normalized as text."},
            {"name": "candidate_rank", "dtype": "int64", "description": "One-based score rank within the model element."},
            {"name": "confidence_score", "dtype": "float64", "description": "Normalized multi-criteria score in [0, 1]."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable evidence reason codes."},
            {"name": "adapter", "dtype": "str", "description": "Hydrofabric adapter used for schema normalization."},
            {"name": "footprint_overlap_score", "dtype": "float64", "description": "Flowpath length fraction inside the model footprint."},
            {"name": "footprint_overlap_ratio", "dtype": "float64", "description": "Raw flowpath/model-footprint overlap ratio."},
            {"name": "centerline_distance_score", "dtype": "float64", "description": "Normalized symmetric centerline-proximity score."},
            {"name": "centerline_mean_distance", "dtype": "float64", "description": "Sampled symmetric mean distance in analysis-CRS units."},
            {"name": "direction_agreement_score", "dtype": "float64 | None", "description": "Directed angular agreement score."},
            {"name": "angular_difference_deg", "dtype": "float64 | None", "description": "Directed angular difference in degrees."},
            {"name": "xs_intersection_score", "dtype": "float64 | None", "description": "Fraction of reach cross sections intersected by the candidate."},
            {"name": "xs_intersection_count", "dtype": "int64", "description": "Reach cross sections intersected by the candidate."},
            {"name": "xs_total_count", "dtype": "int64", "description": "Cross sections associated with the reach."},
            {"name": "topological_continuity_score", "dtype": "float64 | None", "description": "Connectivity support across adjacent model reaches."},
            {"name": "hydrologic_score", "dtype": "float64 | None", "description": "Stream-order and drainage-area support score."},
            {"name": "stream_order", "dtype": "float64 | None", "description": "Adapter-normalized candidate stream order."},
            {"name": "drainage_area", "dtype": "float64 | None", "description": "Adapter-normalized candidate drainage area; total upstream area is preferred when available."},
            {"name": "sequence_consistency_score", "dtype": "float64 | None", "description": "Reach/cross-section ordering agreement along the flowpath."},
            {"name": "to_feature_id", "dtype": "str | None", "description": "Adapter-normalized downstream edge identifier; raw nexus identity remains in to_node."},
            {"name": "hydrosequence", "dtype": "float64 | None", "description": "Adapter-normalized hydrosequence value."},
            {"name": "flowpath_measure", "dtype": "float64 | None", "description": "Candidate cross-section measure from flowpath start."},
            {"name": "flowpath_measure_fraction", "dtype": "float64 | None", "description": "Candidate normalized flowpath measure."},
            {"name": "flowpath_measure_from_end", "dtype": "float64 | None", "description": "Candidate cross-section measure from flowpath end."},
            {"name": "measure_method", "dtype": "str | None", "description": "intersection or nearest measure method."},
            {"name": "offset_distance", "dtype": "float64 | None", "description": "Cross-section-to-candidate offset in analysis-CRS units."},
            {"name": "geometry", "dtype": "geometry", "description": "Candidate hydrofabric flowpath geometry."},
        ],
    },
    "hydrofabric_reach_metrics": {
        "description": (
            "One row per HEC-RAS reach with its network-edge association, "
            "cross-section limits, alignment metrics, coverage, and flags."
        ),
        "accessor": "RasNetworkConflation.conflate(...).reach_metrics",
        "source": "RasNetworkConflation._build_reach_metrics()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "Owning HEC-RAS geometry/model identifier."},
            {"name": "reach_id", "dtype": "str", "description": "HEC-RAS reach identifier."},
            {"name": "feature_id", "dtype": "str | None", "description": "Accepted network-edge identifier; null unless matched."},
            {"name": "best_candidate_feature_id", "dtype": "str | None", "description": "Best network-edge candidate retained for review."},
            {"name": "status", "dtype": "str", "description": "Matched, ambiguous, or unmatched association state."},
            {"name": "confidence_score", "dtype": "float64", "description": "Top multi-criteria association score."},
            {"name": "upstream_xs_id", "dtype": "str | None", "description": "First intersecting cross section from the directed network geometry start."},
            {"name": "downstream_xs_id", "dtype": "str | None", "description": "Last intersecting cross section from the directed network geometry start."},
            {"name": "xs_intersection_count", "dtype": "int64", "description": "Distinct RAS cross sections intersecting the selected network edge."},
            {"name": "coverage_start", "dtype": "float64 | None", "description": "Upstream cross-section measure divided by network-edge length."},
            {"name": "coverage_end", "dtype": "float64 | None", "description": "Downstream cross-section measure divided by network-edge length."},
            {"name": "coverage_ratio", "dtype": "float64 | None", "description": "Network-edge fraction between the selected XS limits."},
            {"name": "ras_length", "dtype": "float64 | None", "description": "RAS centerline length between selected XS limits."},
            {"name": "network_length", "dtype": "float64 | None", "description": "Network length between selected XS limits."},
            {"name": "network_to_ras_ratio", "dtype": "float64 | None", "description": "Network length divided by RAS centerline length."},
            {"name": "centerline_offset_count", "dtype": "int64", "description": "Cross sections contributing centerline offsets."},
            {"name": "centerline_offset_mean", "dtype": "float64 | None", "description": "Mean RAS-centerline to network crossing offset."},
            {"name": "centerline_offset_std", "dtype": "float64 | None", "description": "Population standard deviation of centerline offsets."},
            {"name": "centerline_offset_min", "dtype": "float64 | None", "description": "Minimum centerline offset."},
            {"name": "centerline_offset_max", "dtype": "float64 | None", "description": "Maximum centerline offset."},
            {"name": "thalweg_offset_count", "dtype": "int64", "description": "Cross sections contributing thalweg offsets."},
            {"name": "thalweg_offset_mean", "dtype": "float64 | None", "description": "Mean thalweg-point to network crossing offset."},
            {"name": "thalweg_offset_std", "dtype": "float64 | None", "description": "Population standard deviation of thalweg offsets."},
            {"name": "thalweg_offset_min", "dtype": "float64 | None", "description": "Minimum thalweg offset."},
            {"name": "thalweg_offset_max", "dtype": "float64 | None", "description": "Maximum thalweg offset."},
            {"name": "ambiguous", "dtype": "bool", "description": "Whether candidate scores are too close to resolve."},
            {"name": "eclipsed", "dtype": "bool", "description": "Whether no two distinct XS limits intersect the selected edge."},
            {"name": "connectivity_evaluable", "dtype": "bool", "description": "Whether normalized network node fields permit divergence review."},
            {"name": "divergent", "dtype": "bool", "description": "Whether the selected edge belongs to or terminates at a network split."},
            {"name": "insufficient_coverage", "dtype": "bool", "description": "Whether XS limits span less than the configured minimum edge fraction."},
            {"name": "flagged", "dtype": "bool", "description": "Any ambiguous, unmatched, eclipsed, divergent, or insufficient-coverage condition."},
            {"name": "reason_codes", "dtype": "tuple[str, ...]", "description": "Machine-readable review reasons."},
            {"name": "geometry", "dtype": "geometry", "description": "HEC-RAS reach centerline geometry."},
        ],
    },
    "hydrofabric_huc_intersections": {
        "description": "Model-footprint intersections with an optional HUC polygon layer.",
        "accessor": "RasNetworkConflation.conflate(...).huc_intersections",
        "source": "RasNetworkConflation.conflate()",
        "extra_columns": False,
        "dynamic": False,
        "columns": [
            {"name": "geometry_id", "dtype": "str", "description": "HEC-RAS geometry/model identifier."},
            {"name": "huc_id", "dtype": "str", "description": "HUC identifier preserved as text."},
            {"name": "intersection_area", "dtype": "float64", "description": "Intersection area in squared analysis-CRS units."},
            {"name": "geometry_area_fraction", "dtype": "float64 | None", "description": "Fraction of the model footprint within the HUC."},
            {"name": "huc_area_fraction", "dtype": "float64 | None", "description": "Fraction of the HUC within the model footprint."},
            {"name": "geometry", "dtype": "geometry", "description": "Footprint/HUC intersection geometry."},
        ],
    },
    "hdf_result_frames": {
        "description": "Result DataFrames returned by the Hdf* classes (mesh/xsec/plan/breach results).",
        "accessor": "Hdf*.<method>(plan_hdf)  -- e.g. HdfResultsMesh.get_mesh_timeseries(...), HdfResultsXsec.get_xsec_timeseries(...)",
        "source": "ras_commander.hdf.HdfResults* (columns derived from HDF group attributes & datasets at runtime)",
        "extra_columns": True,
        "dynamic": True,
        "columns": [],
        "note": (
            "HDF result frames are constructed from the HDF5 file's group attributes and dataset "
            "schemas at call time, so their exact columns depend on the model and plan and are not "
            "statically enumerable. See the HdfResultsMesh / HdfResultsXsec / HdfResultsPlan / "
            "HdfResultsBreach API pages for per-method return shapes."
        ),
    },
    "infiltration_override_table_df": {
        "description": (
            "Class-ordered geometry infiltration parameter table for either "
            "the geometry-wide base fallback or one selected native region."
        ),
        "accessor": (
            "HdfInfiltration.get_infiltration_baseoverrides(...) or "
            "HdfInfiltration.get/set/scale_infiltration_region_overrides(...)"
        ),
        "source": (
            "HdfInfiltration and _infiltration_override_native "
            "(native ParameterSet class order)"
        ),
        "extra_columns": True,
        "dynamic": True,
        "columns": [
            {
                "name": "Land Cover Name",
                "dtype": "str",
                "description": (
                    "Native combined land-cover/soil classification name."
                ),
            },
        ],
        "note": (
            "Remaining numeric parameter columns are supplied by the active "
            "HEC-RAS infiltration ParameterSet and vary by method/version "
            "(for SCS Curve Number these include Curve Number, Abstraction "
            "Ratio, and Minimum Infiltration Rate). Regional native reads add "
            "geometry_hdf_path, region_name, and zero-based region_id attrs; "
            "mutations also add backup_path and recompute_required."
        ),
    },
}


# Explicit report-mode contracts keep the default stable columns unchanged.
_BC_OWNERSHIP_REPORT_COLUMNS = [
    {
        "name": "duplicate_ownership",
        "dtype": "bool",
        "description": "Repeated native (mesh, face) association, including repeated rows for one owner.",
    },
    {
        "name": "owning_bc_line_ids",
        "dtype": "list[int | None]",
        "description": "Distinct owner ID/name pairs in native encounter order; parallel to owning_bc_line_names.",
    },
    {
        "name": "owning_bc_line_names",
        "dtype": "list[str | None]",
        "description": "Native BC names parallel to owning_bc_line_ids; missing metadata is None.",
    },
]
DATAFRAME_SCHEMAS["bc_external_faces"] = {
    "description": "Every native BC external-face association in native order; no inferred ownership.",
    "accessor": "HdfBndry.get_bc_external_faces(hdf_path, include_geometry=False)",
    "source": "HdfBndry.get_bc_external_faces()",
    "extra_columns": True,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("bc_line_id", "Int64", "Zero-based native BC Attributes row ID, nullable."),
            ("bc_line_name", "string", "Native BC name, nullable."),
            ("mesh_name", "string", "Native mesh name, nullable."),
            ("bc_line_type", "string", "Native geometry BC type, nullable."),
            ("face_id", "int64", "Zero-based mesh-local native face ID."),
            ("fp_start_index", "Int64", "Native start face-point ID, nullable."),
            ("fp_end_index", "Int64", "Native end face-point ID, nullable."),
            ("station_start", "float64", "Native start station in model units, nullable."),
            ("station_end", "float64", "Native end station in model units, nullable."),
        )
    ],
    "note": "Optional geometry is a native face LineString in the HDF CRS. Default raises on repeated face keys; legacy validate_unique_faces=False preserves rows and count attrs with the original columns.",
}
DATAFRAME_SCHEMAS["bc_external_faces_report"] = {
    **DATAFRAME_SCHEMAS["bc_external_faces"],
    "description": "Lossless native BC associations with explicit duplicate ownership diagnostics.",
    "accessor": "HdfBndry.get_bc_external_faces(hdf_path, on_duplicate_ownership='report')",
    "columns": DATAFRAME_SCHEMAS["bc_external_faces"]["columns"] + _BC_OWNERSHIP_REPORT_COLUMNS,
    "note": "Report mode only: attrs['duplicate_ownership'] is one record per repeated key with mesh_name, face_id and owner lists; [] when absent/empty/unique. Missing mesh metadata uses conservative global face-ID grouping and mesh_name=None. Existing counts/status attrs remain. Other validation stays active; files are read-only.",
}
DATAFRAME_SCHEMAS["mesh_perimeter_faces_report"] = {
    **DATAFRAME_SCHEMAS["mesh_perimeter_faces"],
    "description": "One row per native perimeter face with explicit ownership diagnostics.",
    "accessor": "HdfMesh.get_mesh_perimeter_faces(hdf_path, mesh_name, on_duplicate_ownership='report', ras_object=None)",
    "columns": [
        {
            **column,
            "description": "Scalar native BC ownership; null for unassigned or duplicate-owned faces.",
        } if column["name"] in ("bc_line_id", "bc_line_name", "bc_line_type") else column
        for column in DATAFRAME_SCHEMAS["mesh_perimeter_faces"]["columns"]
    ] + _BC_OWNERSHIP_REPORT_COLUMNS,
    "note": "Report mode only: unassigned faces have empty owner lists; single-owner faces have singleton lists; repeated native associations have null scalar BC fields and all distinct owners listed. attrs['duplicate_ownership'], duplicate_face_count, duplicate_face_row_count and face_ownership_unique summarize only the requested mesh. Other validation stays active; files are read-only.",
}


DATAFRAME_SCHEMAS["terrain_modification_features"] = {
    "description": "Complete native polyline and SetValue polygon terrain modification identities and support distances.",
    "accessor": "RasTerrainModWriter.get_modification_features(terrain_hdf_path, crs)",
    "source": "ras_commander._terrain_modification_subset.read_features()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": "group_name", "dtype": "str", "description": "Native modification group name."},
        {"name": "feature_index", "dtype": "int64", "description": "Zero-based native Attributes row within the group."},
        {"name": "support_distance", "dtype": "float64", "description": "Native Max Reach/Max Extent in terrain horizontal CRS units; zero for complete SetValue polygons; no conversion."},
        {"name": "geometry", "dtype": "geometry", "description": "Complete LineString/MultiLineString, Polygon, or Point for a native single-vertex record, in the caller-declared terrain CRS."},
    ],
    "note": "Read-only. Unknown layouts or unavailable support fail. No terrain grid is loaded or CRS inferred. Empty frames retain the same columns and explicit CRS.",
}


DATAFRAME_SCHEMAS["fim_cell_wsel_profiles"] = {
    "description": "Caller-supplied complete cell WSEL profiles for native sloping reconstruction.",
    "accessor": "RasFim.map_sloping_profiles(wsel_profiles=...) / prepare_sloping_model(wsel_profiles=...)",
    "source": "Caller-owned DataFrame; identities bound to the supplied source HDF.",
    "extra_columns": True,
    "dynamic": True,
    "columns": [
        {"name": "mesh_name", "dtype": "str", "description": "Exact HDF mesh name; all source meshes required."},
        {"name": "cell_id", "dtype": "int64", "description": "Zero-based mesh-local source cell ID, physical and ghost rows exactly once."},
    ],
    "note": "Every additional column is a safely named real numeric WSEL profile in model vertical units/datum. NaN explicitly means dry; infinities/float32 overflow refuse. IDs must cover the full HDF meshes, including ghosts, regardless of AOI. Optional attrs fim_source_hdf/crs must match. No automatic time aggregation, rounding policy, unit conversion or native parity claim.",
}

DATAFRAME_SCHEMAS["fim_product_manifest"] = {
    "description": "One row per mapped WSE profile; the file manifest identifies the selected RasFim method.",
    "accessor": "RasFim.map_profiles(...), RasFim.map_ras2fim_results(...), RasFim.map_horizontal_profiles(...), RasFim.map_sloping_profiles(...), RasFim.map_one_d_profiles(...), or RasFim.map_coupled_profiles(...)",
    "source": "ras_commander.fim.RasFim.RasFim.map_profiles()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("profile", "str", "WSE profile column name; products use it in their file names."),
            ("status", "str", "complete, no_flooded_pixels, empty_aoi, failed, or not_run."),
            ("wet_cells", "int | None", "Wet cells (non-NaN WSE) in the prepared cell set for the selected method."),
            ("samples", "int | None", "Interpolation samples: wet centres plus merged hull-exterior vertices; 0 for horizontal mapping."),
            ("depth_tif", "str | None", "Product 09 depth GeoTIFF path (float32, NaN nodata)."),
            ("wse_tif", "str | None", "Product 10 WSE GeoTIFF path (float32, NaN nodata)."),
            ("floodplain_gpkg", "str | None", "Product 11 floodplain GeoPackage path; None when not written."),
            ("col_off", "int | None", "Column offset on the full output grid; the derived delivery lattice for native-grid coupled mapping."),
            ("row_off", "int | None", "Row offset on the full output grid; the derived delivery lattice for native-grid coupled mapping."),
            ("width", "int | None", "Written raster width in pixels."),
            ("height", "int | None", "Written raster height in pixels."),
            ("transform", "tuple[float, ...] | None", "Affine (a, b, c, d, e, f) of the written raster."),
            ("crs", "str | None", "Output CRS."),
            ("depth_finite_pixels", "int | None", "Finite depth pixels in the written raster."),
            ("flooded_pixels", "int | None", "Pixels with 0 < depth <= 10000, the floodplain polygon support."),
            ("error", "str | None", "Failure diagnostic for failed or not_run rows."),
            ("velocity_tif", "str | None", "Velocity magnitude GeoTIFF (float32, NaN nodata) from map_sloping_profiles(velocity=True); None otherwise."),
            ("depth_x_velocity_tif", "str | None", "D x V GeoTIFF (float32, NaN nodata) from map_sloping_profiles(derived_products=...); None otherwise."),
            ("depth_x_velocity_squared_tif", "str | None", "D x V^2 GeoTIFF (float32, NaN nodata) from map_sloping_profiles(derived_products=...); None otherwise."),
            ("froude_tif", "str | None", "Froude number GeoTIFF (float32, NaN nodata) from map_sloping_profiles(derived_products=...); None otherwise."),
            ("shear_stress_tif", "str | None", "Max shear stress GeoTIFF (float32, NaN nodata, lb/ft2 or N/m2) from map_sloping_profiles(shear_stress=True); None otherwise."),
        )
    ],
    "note": "The same rows, engine method record, engine reports, options, AOI and input identities are written to fim_manifest.json. Native-grid coupled mapping additionally records grid_contract, source_geo_transform, output_geo_transform and options.grid_contract in JSON/attrs; its preparation receipt is ras-commander-coupled-preparation/2. Source/output geotransforms use GDAL order; row transform uses Affine order and col_off/row_off locate the delivered window on the full derived lattice. The option is limited to mixed preparation/path mapping; prepared mixed models inherit it without override. Standalone 1D/sloping and catalogs do not expose it. Sloping engine_returncode is the observed natural exit or null; live persistent success records engine_command_status=complete. engine_cleanup_termination_requested/engine_cleanup_returncode describe supervisory cleanup. Coupled reports include kind=engine_execution, component/profile_id, engine_returncode, bounded engine_stderr and execution status; final profile status also validates the products. Step05 prepares every wet cell before AOI selection; horizontal mapping prepares ownership and terrain for the constrained window. Sloping, horizontal and whole-simulation manifests (and the comparison report) add invalid_cells (also attrs['invalid_cells']): {schema: 'fim-invalid-cells/1', policy, count, cells: [{mesh, cell_id, reason, action (repaired|convex_hull|omitted|overlap_trimmed|overlap_consumed), original_area, fallback_area, pieces, overlap_with, intersects_aoi}]}; empty for valid meshes.",
}


DATAFRAME_SCHEMAS["fim_catalog_manifest"] = {
    "description": "One row per requested reach/timestep occurrence, in original job and timestep order.",
    "accessor": "RasFim.map_catalog(jobs, output_folder)",
    "source": "ras_commander.fim.RasFim.RasFim.map_catalog()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("job_id", "str", "Unique caller job identifier; also the output subfolder."),
            ("reach_id", "str", "Caller reach identifier; defaults to job_id."),
            ("request_ordinal", "int", "Zero-based position in this job's requested timestep list, including duplicates."),
            ("timestep", "int | str", "Zero-based saved output index or Max selector."),
        )
    ] + DATAFRAME_SCHEMAS["fim_product_manifest"]["columns"],
    "note": "Catalog statuses additionally include cancelled. Complete masks/value bits follow the selected existing mapping method. catalog_manifest.json records planned admission, CPU partitions, sampled worker memory and per-request evidence; these budgets are not hard RSS limits.",
}


DATAFRAME_SCHEMAS["fim_whole_simulation_manifest"] = {
    "description": "One row per whole-simulation product (arrival time, percent time inundated, optional duration).",
    "accessor": "RasFim.map_whole_simulation(...)",
    "source": "ras_commander.fim.RasFim.RasFim.map_whole_simulation()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("product", "str", "arrival_time, percent_inundated or duration."),
            ("status", "str", "complete, empty_aoi, failed or not_run."),
            ("tif", "str | None", "Product GeoTIFF path (float32, NaN where never wet)."),
            ("units", "str", "hours (since simulation start for arrival_time) or percent."),
            ("threshold", "float", "Wet depth threshold in model vertical units."),
            ("output_times", "int", "Stored output times evaluated."),
            ("wet_pixels", "int | None", "Pixels wet at least once."),
            ("qualified", "bool", "True for arrival_time and percent_inundated; duration is unqualified."),
            ("col_off", "int | None", "Column offset of the written window on the terrain grid."),
            ("row_off", "int | None", "Row offset of the written window on the terrain grid."),
            ("width", "int | None", "Written raster width in pixels."),
            ("height", "int | None", "Written raster height in pixels."),
            ("transform", "tuple[float, ...] | None", "Affine (a, b, c, d, e, f) of the written raster."),
            ("crs", "str | None", "Output CRS."),
            ("error", "str | None", "Failure diagnostic."),
        )
    ],
    "note": "fim_manifest.json records the engine report, time reference, unqualified-case counts and input identities.",
}


DATAFRAME_SCHEMAS["fim_comparison"] = {
    "description": "One row per Rust horizontal/native horizontal stored-map comparison.",
    "accessor": "RasFim.compare_with_rasmapper(...)",
    "source": "ras_commander.fim.RasFim.RasFim.compare_with_rasmapper()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("profile", "str", "Candidate WSE column."),
            ("native_profile", "str", "Exact native Max or timestamp selector."),
            ("candidate_wet", "int", "Candidate valid depth pixels; positive optional cutoff excludes shallower pixels, zero preserves all valid depths."),
            ("reference_wet", "int", "Native valid depth pixels; positive optional cutoff excludes shallower pixels, zero preserves all valid depths."),
            ("common_wet", "int", "Pixels retained in both depth masks."),
            ("extra_wet", "int", "Candidate-only retained depth pixels."),
            ("missing_wet", "int", "Native-only retained depth pixels."),
            ("csi", "float", "Intersection of retained depth masks divided by their union; 1 for an empty union."),
            ("depth_exact_fraction", "float", "Bitwise float32 exact fraction on common retained depth pixels; NaN if none."),
            ("depth_mae", "float", "Mean absolute depth difference on common wet pixels, model units."),
            ("depth_max_abs", "float", "Maximum absolute depth difference on common wet pixels, model units."),
            ("wse_pairs", "int", "Jointly finite WSE pairs on common wet pixels."),
            ("wse_exact_fraction", "float", "Bitwise float32 exact fraction on finite WSE pairs; NaN if none."),
            ("wse_mae", "float", "Mean absolute difference on finite WSE pairs, model units."),
            ("wse_max_abs", "float", "Maximum absolute difference on finite WSE pairs, model units."),
            ("reference_missing_wse", "int", "Native wet pixels with missing WSE."),
            ("candidate_missing_wse", "int", "Candidate wet pixels with missing WSE."),
            ("terrain_pairs", "int", "Native wet pixels with finite WSE, depth and exported terrain."),
            ("terrain_mae", "float", "Mean absolute native WSE-minus-depth-minus-terrain residual, model units."),
            ("terrain_max_abs", "float", "Maximum absolute native implied-terrain residual, model units."),
            ("depth_tif", "str", "Candidate depth raster."),
            ("reference_depth_tif", "str", "Native depth raster, retained unmodified."),
            ("wse_tif", "str", "Candidate WSE raster."),
            ("reference_wse_tif", "str", "Native WSE raster, retained unmodified."),
            ("native_seconds", "float", "Native StoreMaps call wall time; not a controlled benchmark."),
            ("native_postprocess_seconds", "float", "Independent strict depth-filter/LZW native delivery writing time; zero when disabled."),
            ("native_total_seconds", "float", "Native stored-map generation plus delivery postprocessing."),
            ("candidate_batch_seconds", "float", "Complete Rust batch call time, repeated for context; do not sum across rows."),
            ("candidate_seconds", "float", "Complete candidate call time for a single-profile request; NaN for shared batches."),
            ("comparison_seconds", "float", "Raster equality/metric scan time; excluded from mapping times."),
            ("reference_filtered_depth_tif", "str", "Separately written thresholded native depth; None when disabled."),
            ("reference_filtered_wse_tif", "str", "Separately written depth-masked native WSE; None when disabled."),
        )
    ],
    "note": "2D-only model gate; same-lattice comparison inside selected cells/AOI, independently thresholded. Additional performance dictionary is in DataFrame attrs and comparison.json; ratios withheld for unmatched scopes. No per-profile allocation of shared Rust setup.",
}


DATAFRAME_SCHEMAS["fim_boundary_manifest"] = {
    "description": "One row per zero-depth contour product from the selected deterministic 2D or explicit native-order method.",
    "accessor": "RasFim.map_inundation_boundaries(...)",
    "source": "RasFim.map_inundation_boundaries()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("profile", "str", "Caller-defined safe profile name."),
            ("selector", "str | int", "Max or source profile index admitted by canonical model preparation."),
            ("status", "str", "complete or empty; failures write an aborted manifest and raise."),
            ("boundary_geojson", "str | None", "Selected-method contour MultiPolygon with stored projected CRS."),
            ("interpolation", "str", "horizontal or plain corner sloping for 2D; cross-section surfaces require sloping."),
            ("polygons", "int", "Polygon part count."),
            ("holes", "int", "Interior ring count."),
            ("vertices", "int", "Closed-ring coordinate count."),
            ("area", "float", "Polygon area in squared projected CRS units."),
            ("crs", "str", "Stored terrain/model projected CRS."),
            ("error", "str | None", "Failure diagnostic, if any."),
        )
    ],
    "note": "Deterministic contours use the 2D single-source contract. Native_serial requires explicit unqualified opt-in and admits supported canonical cross-section, storage-area, mixed and original-source mosaic inputs. It preserves native source/tile/global-stitch ordering with bounded Rust workers. Full engine vectors are validated before native_serial applies any final unrounded GIS AOI intersection. Method, ordered original-source SHA256 identities, preparation/source receipts, exact AOI clipping receipt and timings are retained in attrs and boundary_manifest.json; support does not establish native vector parity. Explicit preserve_raw_geometry=True requires native_serial, allow_unqualified=True and full extent. A completed vector that fails topology validation may be retained with an aborted diagnostic receipt and FimGeometryError; it never becomes a complete product row. A kernel refusal before a complete vector exists supplies no raw vector.",
}


DATAFRAME_SCHEMAS["fim_boundary_comparison"] = {
    "description": "Complete vector differences between selected-method Rust contours and native stored polygons.",
    "accessor": "RasFim.compare_inundation_boundaries(...)",
    "source": "RasFim.compare_inundation_boundaries()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("profile", "str", "Caller-defined candidate profile name."),
            ("native_profile", "str | int", "Native profile/timestamp or retained-reference selector."),
            ("status", "str", "Comparison completion status."),
            ("interpolation", "str", "horizontal or plain corner sloping."),
            ("candidate_polygons", "int", "Candidate polygon part count in comparison scope."),
            ("reference_polygons", "int", "Reference polygon part count in comparison scope."),
            ("candidate_holes", "int", "Candidate interior rings."),
            ("reference_holes", "int", "Reference interior rings."),
            ("candidate_vertices", "int", "Candidate closed-ring coordinate count."),
            ("reference_vertices", "int", "Reference closed-ring coordinate count."),
            ("candidate_area", "float", "Candidate area in squared projected CRS units."),
            ("reference_area", "float", "Reference area in squared projected CRS units."),
            ("extra_area", "float", "Candidate area outside the reference."),
            ("missing_area", "float", "Reference area outside the candidate."),
            ("symmetric_difference_area", "float", "Sum of extra and missing areas."),
            ("intersection_over_union", "float", "Area intersection divided by area union."),
            ("hausdorff_distance", "float | None", "Bounded discrete Hausdorff distance; null when excluded."),
            ("geometry_equal", "bool", "Topological equality without coordinate rounding or tolerance."),
            ("coordinates_equal", "bool", "Unrounded stored vertex equality, independent of ring start, orientation and part order; preserves collinear vertices."),
            ("quantized_coordinates_equal", "bool", "Canonical ring-coordinate equality on the 0.001-unit lattice; diagnostic distinct from exact unrounded equality."),
            ("candidate_path", "str", "Candidate contour GeoJSON."),
            ("reference_path", "str", "Native stored polygon vector source."),
            ("native_seconds", "float | None", "Native generation call time; null for retained references."),
            ("candidate_batch_seconds", "float", "Shared Rust batch clock, repeated per row and counted once."),
            ("comparison_seconds", "float", "Geometry scanning/metrics time for this row."),
        )
    ],
    "note": "Difference metrics retain complete polygons, holes and collinear vertices. Coordinates_equal uses unrounded stored XY; topology and quantized equality are separate metrics. Native_serial requires explicit unqualified opt-in and serial native polygon generation when references are generated; retained references need matching source/profile/runtime/policy provenance. Generated serial references bind requested runtime labels and helper/library content identities before and after export. Native geometry admission reserves both complete inputs and comparison scratch together. Any AOI uses the same unrounded final GIS intersection, with exact candidate clipping identity verified before avoiding a second clip. Every original mosaic TIFF remains hash-bound through comparison. Shared timing/provenance and exclusions are recorded in attrs and boundary_comparison.json; no blanket native vector parity is implied. Explicit full-extent preserve_raw_geometry=True can record raw Float64 point/ring comparisons for completed topology-invalid inputs. Such diagnostics carry false qualification/parity flags and profile-coverage accounting in an aborted receipt, then raise FimGeometryError instead of returning this DataFrame. Invalid inputs receive no overlay, area, IoU or Hausdorff metrics.",
}


DATAFRAME_SCHEMAS["dss_grid_zonal_statistics"] = {
    "description": "Zonal statistics of DSS (or other) grids by polygon zone, one row per grid frame and zone.",
    "accessor": "RasDssGrid.zonal_statistics(grids, zones, zone_field, **kwargs)",
    "source": "ras_commander.dss.RasDssGrid.RasDssGrid.zonal_statistics() -> ras_commander_fast_dss.gridded.zonal_statistics()",
    "extra_columns": False,
    "dynamic": False,
    "index": "Default RangeIndex; rows are ordered by grid frame, then by zone in the zones file.",
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("zone", "str", "Value of zone_field for the zone (the B part grid_to_point writes)."),
            ("variable", "str", "Grid variable: the C part of a DSS grid, or the source variable name."),
            ("units", "str", "Units of the grid values as stored (for example MM); every statistic except the two percentages is in these units."),
            ("start", "datetime64", "Start of the frame's period (naive, as stored; the unit, us or ns, follows pandas)."),
            ("end", "datetime64", "End of the frame's period (naive, as stored)."),
            ("average", "float64", "Mean of the zone's valid cells (area-weighted when area_weighted=True), in units."),
            ("min", "float64", "Minimum of the zone's valid cells, in units."),
            ("max", "float64", "Maximum of the zone's valid cells, in units."),
            ("median", "float64", "Median of the zone's valid cells, in units."),
            ("q1", "float64", "First quartile of the zone's valid cells, in units."),
            ("q3", "float64", "Third quartile of the zone's valid cells, in units."),
            ("pct_gt_0", "float64", "Percent (0-100) of the zone's valid cells above 0."),
            ("pct_gt_q1", "float64", "Percent (0-100) of the zone's valid cells above q1."),
        )
    ],
    "note": "The column set is fixed: zonal_statistics always returns all eight statistics, whatever grid_to_point's statistics argument would select. A statistic with no valid cell is NaN unless raw=True, which keeps the stored missing marker. The str columns are object dtype on pandas 2. The frame is the engine's result, returned unchanged; attrs are empty.",
}

DATAFRAME_SCHEMAS["dss_plan_export_comparison"] = {
    "description": "Record-by-record comparison of DSS records derived from a plan HDF with the plan's records in a native DSS file, one row per DSS block (record) pathname.",
    "accessor": "RasDssPlanExport.compare_native(plan_hdf, native_dss, pre_run_dss=None)",
    "source": "ras_commander.dss.RasDssPlanExport.RasDssPlanExport.compare_native()",
    "extra_columns": False,
    "dynamic": False,
    "index": "Default RangeIndex; derived blocks first (catalog order), then native-only blocks.",
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("pathname", "str", "Block pathname /A/B/C/D/E/F/ as stored in the file the row comes from."),
            ("family", "str", "Record family: xs_hydrograph, xs_flow_cum, profile or structure_or_area_series."),
            ("status", "str", "match, mismatch, missing_native, missing_derived, stale_preexisting or not_derived."),
            ("n_values", "int64", "Stored values in the native block (0 when there is no native block compared)."),
            ("n_diff", "int64", "Values that are not bit-equal (missing markers compare equal to each other)."),
            ("max_abs_diff", "float64", "Largest absolute difference among unequal pairs where both values are finite; 0.0 when no compared values are unequal, NaN when every unequal pair has a non-finite value. HEC missing markers are compared as the finite values stored."),
            ("detail", "str", "Semicolon-separated reasons for a mismatch, empty otherwise."),
        )
    ],
    "note": "A match means units, data_type, record type, interval, dtype, times and values are equal. Status values other than match and stale_preexisting are not parity. stale_preexisting means unchanged from the pre-run file; it does not show which run wrote the block. FLOW-CUM and paired-data profile records are reported as not_derived by this release.",
}

DATAFRAME_SCHEMAS["dss_plan_export_report"] = {
    "description": "Result of one RasDssPlanExport.export() call: one row per record written, then one per stored block of those series the run did not reach.",
    "accessor": "RasDssPlanExport.export(plan_hdf, dss_file)",
    "source": "ras_commander.dss.RasDssPlanExport.RasDssPlanExport.export()",
    "extra_columns": False,
    "dynamic": False,
    "index": "Default RangeIndex; written records in write order, then kept blocks.",
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("pathname", "str", "Record pathname written, with an empty D part that the engine fills per block; for a kept block, its stored pathname."),
            ("family", "str", "Record family (xs_hydrograph in this release)."),
            ("status", "str", "written, or kept (a stored block left in place with keep_other_blocks=True)."),
        )
    ],
    "note": "Empty when the plan HDF holds no derivable records.",
}


DATAFRAME_SCHEMAS["engine_mesh_qualification"] = {
    "description": "One row per 2D area and mesh table: exact comparison of a candidate engine's mesh with the native HEC-RAS mesh.",
    "accessor": "RasEngineQualification.validate_mesh(project, geometry).tables / RasEngineQualification.compare_mesh_tables(reference_hdf, candidate_hdf)",
    "source": "ras_commander.RasEngineQualification.RasEngineQualification.compare_mesh_tables()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("area", "str", "2D flow area name from Geometry/2D Flow Areas/Attributes (reference areas first)."),
            ("table", "str", "One of the 15 per-area mesh datasets (all HEC-RAS 7.0.1 mesh tables except Perimeter)."),
            ("status", "str", "identical, value_mismatch, shape_mismatch, dtype_mismatch, missing_reference or missing_candidate."),
            ("reference_shape", "str | None", "Reference dataset shape, as a tuple string."),
            ("candidate_shape", "str | None", "Candidate dataset shape, as a tuple string."),
            ("reference_dtype", "str | None", "Reference dataset dtype."),
            ("candidate_dtype", "str | None", "Candidate dataset dtype."),
            ("differing_elements", "int | None", "Elements whose bytes differ; None when shapes or dtypes differ."),
            ("differing_rows", "int | None", "Rows with at least one differing element."),
            ("first_differing_row", "int | None", "Zero-based index of the first differing row."),
            ("max_abs_difference", "float | None", "Largest finite absolute numeric difference; None when not computable."),
        )
    ],
    "note": "Byte equality: -0.0 and 0.0, or NaN payloads, differ. Values and coordinates are never copied into the frame. The report's checks, fingerprints and engine identity are on EngineQualificationReport and in qualification_report.json.",
}


DATAFRAME_SCHEMAS["engine_approvals"] = {
    "description": "One row per saved engine approval in <project>/.ras-commander/engine_approvals.json, with current validity.",
    "accessor": "RasEngineQualification.list_approvals(project)",
    "source": "ras_commander.RasEngineQualification.RasEngineQualification.list_approvals()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("engine", "str", "Approved engine, for example fast-mesh."),
            ("family", "str", "Engine family: mesh, hdf, map, dss, preprocess or unsteady."),
            ("scope", "str", "Approved scope; for fast-mesh the geometry, for example g02."),
            ("config", "str", "Sorted JSON of the approved configuration (fast-mesh: profile, repair, seeds)."),
            ("engine_version", "str", "Engine version recorded at approval."),
            ("hecras_version", "str | None", "HEC-RAS version of the native reference."),
            ("approved_utc", "str", "ISO 8601 UTC approval time."),
            ("approved_by", "str", "Recorded approver."),
            ("valid", "bool", "True only while every input fingerprint and the installed engine version and commit still match."),
            ("reasons", "str", "Semicolon-separated reasons the approval is invalid; empty when valid."),
        )
    ],
    "note": "Invalid approvals are kept until revoked; engine='auto' ignores them and runs the native engine.",
}


DATAFRAME_SCHEMAS["engine_registry"] = {
    "description": "Engines registered for qualification and default resolution.",
    "accessor": "RasEngineQualification.registered_engines()",
    "source": "ras_commander.RasEngineQualification.RasEngineQualification.registered_engines()",
    "extra_columns": False,
    "dynamic": False,
    "columns": [
        {"name": name, "dtype": dtype, "description": description}
        for name, dtype, description in (
            ("engine", "str", "Engine name."),
            ("family", "str", "Engine family."),
            ("platform_default", "bool", "True when the engine already runs by default; approvals are not consulted."),
            ("status", "str", "experimental, default, optional or planned."),
            ("has_equivalence_check", "bool", "Whether a per-project equivalence check is registered."),
            ("description", "str", "One-line description."),
        )
    ],
}

# Stored HDF samples and interval records. These readers do not change project metadata.
for _name, _accessor, _description, _columns, _dynamic in (
    (
        "hdf_observed_timeseries",
        "HdfResultsPlan.get_observed_timeseries()",
        "Stored observation samples in source dataset order, including duplicate dates.",
        (
            ("variable", "str", "Flow or Stage source group."),
            (
                "site_name",
                "str",
                "Exact source dataset name including feature type prefix.",
            ),
            (
                "sample_index",
                "int64",
                "Zero-based stored sample row within that dataset.",
            ),
            ("date_text", "str", "Stored date text with NUL padding removed."),
            (
                "time",
                "datetime64[us] | datetime64[ns]",
                "Parsed civil observation date; no inferred timezone.",
            ),
            (
                "simulation_time",
                "float32 | float64",
                "Literal stored elapsed value, or NaN when absent; metadata retains units evidence.",
            ),
            (
                "value",
                "float32 | float64",
                "Stored observation value without conversion or deduplication.",
            ),
        ),
        False,
    ),
    (
        "hdf_initial_condition_points",
        "HdfBndry.get_initial_condition_points()",
        "Stored 2D initial-condition points and exact cell assignments.",
        (
            ("point_id", "int64", "Zero-based stored Attributes row."),
            ("Name", "str", "Stored point name."),
            ("SA/2D", "str", "Stored mesh name."),
            ("Cell Index", "integer", "Stored cell index within that mesh."),
            (
                "geometry",
                "geometry",
                "Stored XY Point; CRS from source evidence or unset.",
            ),
        ),
        False,
    ),
    (
        "hdf_steady_cross_section_results",
        "HdfResultsPlan.get_steady_cross_section_results()",
        "One named steady XS dataset in profile-major and stored-section order.",
        (
            ("river", "str", "Stored river identity."),
            ("reach", "str", "Stored reach identity."),
            ("node_id", "str", "Stored river station identity."),
            ("xs_id", "int64", "Zero-based stored XS ordinal."),
            ("profile", "str", "Stored profile label."),
            ("profile_index", "int64", "Zero-based stored profile ordinal."),
            ("variable", "str", "Literal dataset path relative to Cross Sections."),
            (
                "value",
                "integer | float32 | float64",
                "Exact stored numeric values, without rounding or substitution.",
            ),
        ),
        False,
    ),
    (
        "hdf_blocked_obstructions",
        "HdfXsec.get_blocked_obstructions()",
        "Raw stored XS obstruction intervals; no inferred geometry or permanent flag.",
        (
            ("xs_id", "int64", "Zero-based stored XS Attributes row."),
            ("block_id", "int64", "Absolute stored Obstruction Blocks row."),
            ("River", "str", "Stored river identity."),
            ("Reach", "str", "Stored reach identity."),
            ("RS", "str", "Stored station identity."),
            ("Left Sta", "numeric", "Stored left station."),
            ("Right Sta", "numeric", "Stored right station."),
            ("Elevation", "numeric", "Stored obstruction elevation."),
        ),
        True,
    ),
):
    DATAFRAME_SCHEMAS[_name] = {
        "description": _description,
        "accessor": _accessor,
        "source": _accessor,
        "extra_columns": _dynamic,
        "dynamic": _dynamic,
        "columns": [
            {"name": name, "dtype": dtype, "description": description}
            for name, dtype, description in _columns
        ],
    }
