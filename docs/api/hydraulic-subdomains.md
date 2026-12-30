# Hydraulic Subdomains

Split a large 2D parent model, typically rain-on-grid, into breakout subdomains
whose boundaries sit where normal depth holds. Each subdomain can then run on
its own with simple normal-depth and inflow-hydrograph boundaries instead of
backwater-driven forcing.

Placing a model boundary where normal depth can be assumed is standard practice.
What `RasSubdomain` adds is a numerical way to find those places, directly from
the parent's own plan HDF:

- **Pour points:** candidate boundaries come from terrain-derived channels. Each
  pour point is the outlet of a TauDEM stream link (`RasTauDem.delineate`), and
  its contributing area is the union of that link's catchment and every
  catchment upstream.
- **Scoring:** each candidate line is scored against the parent's native
  `Face Flow` and cell stage, through the conveyance of the parent's own face
  property tables.
- **Extent:** each subdomain's extent is traced from the parent's cell-to-cell
  flow.

The method is expected to suit steep and moderate-slope domains. Where backwater
controls (flat, tidal or reservoir-influenced reaches), few lines pass and the
remainder stays large; the search reports that rather than forcing a split.

```python
from ras_commander.terrain import RasTauDem
from ras_commander.subdomain import RasSubdomain

taudem = RasTauDem.delineate("Terrain/dem.tif", "work/taudem",
                             stream_area_sqmi=0.5, cell_size=100.0)
search = RasSubdomain.find_split_lines(
    ["Model.p01.hdf", "Model.p02.hdf"],      # events of one geometry, with native Face Flow
    taudem.streams, taudem.catchments)
partition = RasSubdomain.build_subdomains(search)
partition.subdomains[["subdomain_id", "tier", "upstream_subdomain_ids", "area_sqmi", "labels"]]
```

## Requirements

- **Parent plan HDFs:** one or more events of one geometry, each with native
  `Face Flow` output. Add it with
  `RasPlan.add_hdf_output_variable(plan, "Face Flow")` and rerun the plan.
  Face flow is never estimated from Face Velocity.
- **Units:** US Customary (feet) models only in this release; SI raises
  `NotImplementedError`.
- **Python packages:** geopandas, shapely 2 and pyproj (`pip install ras-commander[full]`).
- **TauDEM:** taudem-fast (default when installed) or C++ TauDEM 5 for the stream network
  (see [Terrain Modules](terrain.md#rastaudem)).

## Finding split lines

`RasSubdomain.find_split_lines(plan_hdf_paths, streams, catchments, *, mesh_name=None, growth_plan_hdf_path=None, criteria=None, link_ids=None)`

1. **Walk-up.** From each pour point whose contributing area is at least
   `min_contributing_area_sqmi`, the search walks up the link (and its larger
   upstream link) in `step_spacing_ft` steps, out to `walk_length_ft`.
2. **Line growth.** At each step a line grows across the valley from the face
   the channel crosses. It follows the faces carrying the most downstream
   volume in the growth event (default: the event with the most volume) and
   stops at the edge of the `wet_depth_ft` wet extent.
3. **Scoring.** In every event the line is scored as a normal-depth boundary.
   Native `Q(t)` across the line is set against the stage of the cell above the
   seed face through `K(z) = sum (1.486/n) A R^(2/3)`, at the best single
   slope. The scores are RMSE, peak error, rising/falling loop width, reverse
   fraction and the share of the contributing area's outflow.
4. **Acceptance.** A line passes in an event when all of these hold:
   - both banks close;
   - reverse flow is at most 5%;
   - RMSE, peak error and loop width are each at most 0.5 ft;
   - the best slope is within 1/3 to 3 times the link slope;
   - the line carries 80% to 120% of the contributing area's outflow.

   A split line must pass in every event at its step and at a neighbouring
   step; the lowest mean RMSE wins.

These defaults are the project-engineer values of 2026-10-14
(`SplitLineCriteria`). `link_ids` limits the search to chosen TauDEM links, for
example one headwater.

`SplitLineSearch.split_lines` (schema `subdomain_split_lines`) holds the
accepted lines. `candidates` (schema `subdomain_split_candidates`) holds every
scored step and event, with the criteria it failed.

## Building subdomains

`RasSubdomain.build_subdomains(search, *, split_line_ids=None)`

- **Footprints:** the footprint of a split line is every cell whose drainage
  path (each cell to the neighbour receiving most of its event volume) crosses
  the line, in any event, with holes filled.
- **Nesting:** footprints nest, and each cell goes to the smallest footprint
  holding it. Tier 1 has nothing upstream; cells no line drains form the
  `remainder`.
- **Outputs:** `subdomains` (schema `subdomain_partition`) and `cell_owner`
  (schema `subdomain_cell_owner`, every physical cell once).

Labels are information, not gates:

- `CLOSED_EDGE_LEAKAGE`: gross exchange across closed edges is over 5% of
  outlet volume.
- `FOOTPRINT_OVERLAP`
- `FOOTPRINT_PARTS_DROPPED`
- `MULTIPART`
- `STRUCTURE_ON_SPLIT_LINE`
- `INTERIOR_SUBDOMAIN`: touches no parent perimeter face (for example a band
  between two split lines on one stem). It can still be cut.
- `HOLES`: a nested subdomain lies wholly inside this one, so this one has a
  hole.

The authoring step refuses `HOLES`, `MULTIPART` and `STRUCTURE_ON_SPLIT_LINE`
in this release.

On the Salt Draw HEC-RAS 6.6 parent (794,332 cells, 1% AEP, native Face Flow)
with TauDEM links at 100 ft and 0.5 sq mi, the search scored 1,304 pour points
in 27,188 walk-up steps. It accepted 148 split lines, which nest into 30
tiers. The search took 16 minutes and the partition 5 more on a workstation;
most of the time goes to streaming the 12.6 GB of face flow.

## Authoring, running and comparing breakouts

```python
breakout_plan = RasSubdomain.plan_breakouts(partition, "01", ras_object=parent, subdomain_ids=["2568"])
assert breakout_plan.is_ready
breakouts = RasSubdomain.apply_breakouts(breakout_plan, "work/breakouts")
checks = RasSubdomain.validate_breakouts(breakouts)
runs = RasSubdomain.compute_subdomains(breakouts, max_workers=2, num_cores=4)
comparison = RasSubdomain.compare_to_parent(breakouts, "Model.p01.hdf")
```

### `plan_breakouts`

`plan_breakouts(partition, plan_number, *, ras_object, perimeter_friction_slope=0.01, subdomain_ids=None, closed_edge_outflow=False, closed_edge_friction_slope=0.00033, boundary_gap_cells=2)`
writes nothing. Per subdomain it records:

- the exact parent cells to keep;
- the BC lines:
  - the outlet split line as Normal Depth at its fitted slope;
  - one Flow Hydrograph line per upstream subdomain, carrying the parent's own
    flow across that split line until the upstream child has run. The flow comes
    from the parent run of the same plan: the search event whose plan HDF was
    forced by that plan's unsteady file. Without one, the
    `inflow_event_matches_plan` check blocks the plan;
  - Normal Depth along each stretch of the parent perimeter.

Every other edge, the divide with a neighbouring subdomain, is a closed wall
unless `closed_edge_outflow` is set. It runs `RasBreakout2D.preflight` against
the parent and checks that the parent geometry HDF is the mesh that was searched.
`HOLES`, `MULTIPART` and `STRUCTURE_ON_SPLIT_LINE` become blocking checks.

#### Optional closed-edge outflow

In a rain-on-grid parent, sheet flow does not respect a terrain-derived divide
exactly, and some water leaves the subdomain across its closed edges. A wall
holds that water back: on Salt Draw headwater 2864, cells just inside the walls
peaked up to 0.53 ft higher than in the parent.

`closed_edge_outflow=True` puts Normal Depth outflow lines along the closed
edges so that water can leave as it does in the parent:

- **Slope:** `closed_edge_friction_slope`, default 0.00033. This is a
  conservative minimum that stays numerically stable while letting water
  escape.
- **Spacing:** each line stops `boundary_gap_cells` cell faces (default 2) short
  of the outlet, inflow and perimeter lines along the perimeter. No two BC lines
  then share a boundary face, which HEC-RAS rejects.
- **Outflow only:** a normal-depth edge only lets water out. Inflow the parent
  received across the divide is still not represented.

It is off by default because it is not always appropriate. Where significant
flow passes between basins in both directions, extend the breakout domain to
include both basins instead.

On Salt Draw headwater 2864 (HEC-RAS 6.4.1, 1% AEP) the option made agreement
with the parent worse, so the walled default is kept there:

| Headwater 2864 vs parent | Walled (default) | `closed_edge_outflow=True` |
|---|---|---|
| Max-WSE diff p95 / p99 / max (ft) | 0.017 / 0.083 / 1.15 | 0.032 / 0.42 / 2.98 |
| Cells within 300 ft of a closed edge, p95 (ft) | 0.26 | 1.23 (mean −0.28) |
| Outlet volume | +2.0% | −1.8% |

The three closed-edge lines passed 4.1% of the outlet volume, against the
parent's net 1.7% (2.6% out, 0.8% in) across the same edges. They also drained a
4.7 ft pond that the parent's terrain and the water on the far side of the
divide hold. Use the option where the parent shows mostly one-way spill across
a divide with no ponded storage against it.

### `apply_breakouts`

`apply_breakouts(breakout_plan, dest_folder, *, overwrite_dest=False, hecras_version=None, time_step="parent_minimum")`:

- **Working copy:** copies the parent project to `dest_folder`. The copy roots
  at the smallest folder holding the project file and its RAS Mapper assets
  (so eBFE layouts with `Terrain/` beside `Input/` keep resolving), and leaves
  out parent result HDFs.
- **Per subdomain:**
  - clones plan, geometry and unsteady file (`RasBreakout2D.clone_plan_components`);
  - removes the parent's perimeter BC lines from the cloned geometry;
  - cuts the clone to the exact parent cells in the parent's HEC-RAS version
    (6.4.1 or 6.6)
    (`prepare_cloned_geometry(parent_cell_ids=...)`);
  - writes the BC lines and their forcing (`GeomBcLines.replace_bc_lines`).
- **BC line placement:** HEC-RAS can misclassify a line drawn on the perimeter
  or assign a short line to the whole ring. It can also give an outlet more
  faces than its split line has. After each full preprocess, these lines move to
  their next placement:
  - an outlet or inflow line whose external faces are not exactly the faces of
    its split line;
  - any line that HEC-RAS rejects, that attaches to no face, that shares faces
    with another line, or that spreads over the whole perimeter.

  If HEC-RAS stops on the geometry, only the lines it names move.

  The placements, in order: on the perimeter; offset 1 ft outward with ends
  trimmed 10 ft; following the perimeter with ends trimmed 10 ft; extended 50 ft; following the perimeter 200, 400 or 800 ft past each
  end. If none works, `apply_breakouts` logs a warning, the record in
  `preparation[subdomain_id]["bc_placement"]` has `passed=False`, and
  `validate_breakouts` reports the line as failed.
- **Time step:** `time_step="parent_minimum"` fixes each child at the shortest
  step the parent can take, with the Courant-adaptive step off. A child must
  not out-step its parent, whose adaptive step is set by its most restrictive
  cells anywhere in the domain.

### `validate_breakouts`, `compute_subdomains` and `compare_to_parent`

- **`validate_breakouts`** preprocesses every child and checks each line
  against its compiled external faces (schema `subdomain_breakout_checks`). For
  an outlet or inflow line, the detail gives the number of split line faces
  that are missing and the number of extra faces.
- **`compute_subdomains`** runs one tier at a time through
  `RasCmdr.compute_parallel`. With `max_workers=1` the children run one after
  another in the working project through `RasCmdr.compute_plan`, which also works
  while other HEC-RAS runs are active on the machine. Before each tier, each upstream child's outlet
  flow is written into the matching inflow line downstream (schema
  `subdomain_compute_runs`).
- **`compare_to_parent`** compares each child cell with the same parent cell
  (schema `subdomain_parent_comparison`):
  - maximum-WSE difference percentiles over cells wet in both;
  - wet-extent IoU;
  - outlet peak, timing, volume and NSE against the parent's native flow
    across the same faces.

### Salt Draw headwater 2568

5.1 sq mi, 2,407 parent cells, 1% AEP. The breakout ran in 1 min on a
workstation (4 cores).

| Child time step | Max-WSE diff p50 / p95 / p99 / max (ft) | Outlet peak | Outlet volume | Outlet NSE |
|---|---|---|---|---|
| Inherited adaptive (30 s, Courant 2) | 0.007 / 0.67 / 1.53 / 3.10 | +2.1% | -0.4% | 0.58 |
| Parent minimum (fixed 15 s), the default | 0.0015 / 0.018 / 0.079 / 0.26 | +2.6% | +2.0% | 0.89 |

The parent dropped to 15 s at 12:03 on the event day, forced by its most
restrictive cells elsewhere in the HUC. The child alone stayed at 30 s until
12:30, and a transient at its wetting front set summary maxima up to 3 ft high.

### Salt Draw headwater 2864, run in the delivered version (HEC-RAS 6.4.1)

The parent is the delivered 6.4.1 model with its delivered mesh, re-run in
6.4.1 with native Face Flow for the 1% and 0.2% AEP events. The two-event
search accepted 116 split lines in 25 tiers. Headwater 2864 (5.9 sq mi, 2,592
cells) was cut, preprocessed and run in 6.4.1, held at the parent's 15 s:

| Max-WSE diff p50 / p95 / p99 / max (ft) | Outlet peak | Outlet volume | Outlet NSE |
|---|---|---|---|
| 0.0005 / 0.017 / 0.083 / 1.15 | +2.1% | +2.0% | 0.9994 |

### Salt Draw headwater 3081, run in HEC-RAS 6.6 on the delivered mesh

This is the same area as headwater 2864, under the split-line number of a different search run. The
parent was re-run in 6.6 without a re-mesh. The search again accepted 116 split lines in 25 tiers.
The outlet line drains exactly the three faces of the split line; the 6.4.1 breakout above drained
five.

| Max-WSE diff p50 / p95 / p99 / max (ft) | Outlet peak | Outlet volume | Outlet NSE |
|---|---|---|---|
| 0.0005 / 0.016 / 0.082 / 1.15 | +0.6% | +1.7% | 0.9996 |

HEC-RAS 6.6 runs the delivered mesh without repair, as long as the `.g##`
text file is newer than its HDF. Otherwise it builds the mesh again and rejects
48 cells that have more than eight sides.

## Example notebook

`examples/237_hydraulic_subdomain_breakout.ipynb` runs the whole workflow on
Salt Draw in HEC-RAS 6.6, on the mesh delivered in 6.4.1:

1. organize the eBFE delivery;
2. run the delivered parent once with native Face Flow for the 1% and 0.2% AEP
   events (cached; no re-mesh);
3. delineate TauDEM links;
4. search the HUC for split lines that pass in both events;
5. author, validate and run a headwater and a larger main-stem subdomain;
6. compare each with the parent.

## Provenance

Ported from fim-commander's rain-on-grid subdomain research on Salt Draw
(HUC-8 13070004, one HEC-RAS 6.6 parent of about 794,000 cells). Six cookie-cut
children plus the main channel reproduced the parent's 1% AEP results:

- **Main channel:** maximum WSE p95 within 0.008 ft over 466,000 cells; HUC
  outlet peak within 0.2%, volume within 0.13%, NSE 0.99999.
- **Wall clock:** the subdomain runs took about 28% less time than the parent
  run.

That research took its pour points from the NextGen hydrofabric. This port uses
TauDEM links and catchments instead.

## Source reference

::: ras_commander.subdomain.RasSubdomain
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - RasSubdomain
        - SplitLineCriteria
        - SplitLineSearch
        - SubdomainPartition

::: ras_commander.subdomain._breakouts
    options:
      show_root_heading: false
      heading_level: 3
      show_source: false
      members:
        - SubdomainBreakout
        - SubdomainBreakoutPlan
        - SubdomainBreakoutSet
