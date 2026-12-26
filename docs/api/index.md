# API Reference

This section provides documentation for the RAS Commander Python API.

Use the [capability map](../capabilities.md) to choose an operation by its inputs
and outputs. The [example catalog](../examples/index.md) adds selected runtime
requirements and evidence scope; the [execution contract](../user-guide/plan-execution.md#execution-capabilities-and-return-values)
explains single-plan and batch return semantics.

## Core Classes

Primary classes for project management and execution:

- [`RasPrj`](core.md#rasprj) - Project management and data structures
- [`RasCmdr`](core.md#rascmdr) - Plan execution (single, parallel, sequential)
- [`RasPlan`](core.md#rasplan) - Plan file operations
- [`RasFlowOptimization`](core.md#rasflowoptimization) - Native HEC-RAS flow hydrograph optimization settings and trial results
- [`RasGeo`](core.md#rasgeo) - Geometry file operations
- [`RasUnsteady`](core.md#rasunsteady) - Unsteady flow file management
- [`RasSteady`](core.md#rassteady) - Steady flow file authoring and parsing
- [`RasUtils`](core.md#rasutils) - Utility functions
- [`RasExamples`](core.md#rasexamples) - Example project management
- [`RasMap`](core.md#rasmap) - RASMapper configuration, layer discovery, and geometry HDF associations
- [`RasProcess`](core.md#rasprocess) - RasProcess.exe CLI automation, stored maps, and native reference validators
- [`RasControl`](core.md#rascontrol) - Legacy COM interface

<a id="rasmapper-and-automated-mesh-generation"></a>

## Meshing and Spatial Operations

- [Meshing](meshing.md) — generation, layout/cell diagnostics, containment, BC conflicts, repairs, and property tables
- [RASMapper](rasmapper/index.md) — screenshots, map/geometry layers, display, associations, and geometry completion
- [Results Queries](results-queries.md) — offline sampling, native profiles, and recorded reference hydrographs
- [Stored Maps](stored-maps.md) — export existing results to raster products
- <a id="ras2fim-2d-flood-inundation-mapping-optional"></a>[Mapping computed results](../native-mapping-engine.md) — depth, WSE, velocity,
  derived and temporal products, storage-area level pools and inundation boundaries

## Benefits Analysis

Rasterized depth-comparison benefits and mesh-based WSE comparison:

- [`RasBenefits`](benefits.md) - Categorical BenefitArea GeoTIFF generation from aligned pre/post Depth rasters
- [`BenefitAreaConfig`](benefits.md#generate-prepost-maps-and-benefitarea) - Pair-aware configuration for `RasProcess.store_maps()`
- [`BenefitAreaResult`](benefits.md#calculate-from-existing-depth-rasters) - Raster paths, thresholds, and class-area statistics
- [`HdfBenefitAreas`](benefits.md#raster-benefitarea-versus-hdfbenefitareas) - Separate 2D mesh/WSE benefit and rise analysis

## Hydrofabric Conflation

- [`RasNetworkConflation`](hydrofabric.md) - Extent-first network-edge classification with optional multi-criteria QA
- [`NetworkEdgeCoverageResult`](hydrofabric.md#extent-first-edge-classification) - One model–edge row with inside length and fraction
- [`NetworkConflationResult`](hydrofabric.md#advanced-reach-edge-candidate-audit) - Resolved matches, ranked candidates, reach metrics, and HUC intersections
- [`NetworkAdapter`](hydrofabric.md#hydrofabric-adapters) - Generic directed-network schema normalization used by NHDPlus, NWM, NextGen, and custom adapters

## 1D Breakout Extraction

- [`RasBreakout1D`](breakout-1d.md) - Single- and multi-source steady 1D breakout selection, assembly, restationing, validation, execution, and comparison
- [`Breakout1DSelection`](breakout-1d.md#select-a-reach-slice) - Resolved contiguous cross-section selection
- [`Breakout1DSourceCatalog`](breakout-1d.md#catalog-multiple-source-models) - GeoParquet-ready source model, footprint, centerline, and cross-section catalog
- [`Breakout1DPlan`](breakout-1d.md#plan-one-network-edge-across-multiple-models) - Confirmed source reaches, directed ownership slices, provisional seams, and fail-closed handoff diagnostics
- [`Breakout1DResult`](breakout-1d.md#extract-and-validate) - Independent project artifacts, validation, and boundary provenance

## 2D Breakout Geometry Preparation

- [`RasBreakout2D`](breakout-2d.md) - Pure-2D qualification, component cloning, geometry trimming/remeshing, and parent-flux review without boundary authoring or plan execution
- [`Breakout2DSpec`](breakout-2d.md#qualify-the-proposed-child-domain) - Source plan, 2D area, and contained child-boundary contract
- [`Breakout2DPreflight`](breakout-2d.md#qualify-the-proposed-child-domain) - Spatial checks, feature dispositions, and existing-boundary inventory
- [`Breakout2DPreparationResult`](breakout-2d.md#clone-associations-and-prepare-geometry) - Clone associations, mesh audit, and byte-identical unsteady-file evidence
- [`Breakout2DFluxReview`](breakout-2d.md#review-parent-face-flux-locations) - Oriented parent-face series and unassigned candidate flux zones

## HDF Modules

Classes for reading HDF result files:

- [`HdfBase`](hdf.md#hdfbase) - Core HDF operations
- [`HdfPlan`](hdf.md#hdfplan) - Plan information
- [`HdfMesh`](hdf.md#hdfmesh) - Mesh geometry
- [`HdfResultsMesh`](hdf.md#hdfresultsmesh) - 2D mesh results
- [`HdfResultsProducts`](hdf.md#hdfresultsproducts) - Completed-result
  inspection and deterministic hydraulic product contracts
- [`HdfSlim`](hdf.md#hdfslim) - Lossless slim copies of 2D results (selected
  series, re-chunked, verified)
- [`HdfResultsPlan`](hdf.md#hdfresultsplan) - Plan-level results
- [`HdfResultsXsec`](hdf.md#hdfresultsxsec) - 1D cross-section results
- [`HdfStruc`](hdf.md#hdfstruc) - Structure data
- [`HdfResultsBreach`](hdf.md#hdfresultsbreach) - Dam breach results
- [`HdfHydraulicTables`](hdf.md#hdfhydraulictables) - Cross section HTAB data
- [`HdfStorageArea`](hdf.md#hdfstoragearea) - Storage area volume-elevation curves
- [`HdfChannelCapacity`](hdf.md#hdfchannelcapacity) - 1D channel capacity analysis
- [`HdfStruc1D`](hdf.md#hdfstruc1d) - 1D inline structure data
- [`HdfPipe`](hdf.md#hdfpipe) - Pipe network analysis
- [`HdfPump`](hdf.md#hdfpump) - Pump station analysis

## Geometry Modules

Classes for parsing and authoring geometry files:

- [`RasGeometry`](geometry.md#rasgeometry) - Cross sections, storage, connections
- [`GeomCrossSection`](geometry.md#geomcrosssection) - Cross-section builder and blocked obstructions
- [`GeomBridge`](geometry.md#geombridge) - Bridge geometry authoring
- [`GeomBcLines`](geometry.md#geombclines) - 2D boundary condition line authoring
- [`GeomLateral`](geometry.md#geomlateral) - Lateral structure parsing
- [`GeomStorage`](geometry.md#geomstorage) - Storage area and 2D flow area writing
- [Cross-section levees](geometry.md#cross-section-levees) - `GeomCrossSection` levee read/write
- [`RasGeometryUtils`](geometry.md#rasgeometryutils) - Parsing utilities
- [`GeomInlineWeir`, `GeomBridge`, and `GeomCulvert`](geometry.md#structure-apis) - Inline structures
- [`RasBreach`](geometry.md#rasbreach) - Breach parameters

## Terrain Modules

Classes for terrain creation, modification writing, and terrain-modification
analysis:

- [`RasTerrain`](terrain.md#rasterrain) - Terrain HDF creation and native registered-terrain GeoTIFF export
- [`RasTerrainModWriter`](terrain.md#rasterrainmodwriter) / `RasTerrainModification` - Line and polygon terrain modification HDF/.rasmap writing
- [`RasTerrainMod`](terrain.md#rasterrainmod) - Terrain profile and volume comparison with modifications applied

## Fixit Module

Automated geometry repair:

- [`RasFixit`](fixit.md#rasfixit) - Obstructions, HTAB starting elevations, bank stations, ineffective areas, and Manning’s n
- [`FixResults`](fixit.md#fixresults) - Fix operation results
- [`log_parser`](fixit.md#log-parser) - HEC-RAS log parsing for error detection

## DSS Modules

Classes for reading and writing DSS files:

- [`RasDss`](dss.md#rasdss) - DSS file operations
- [`RasDssGrid`](dss.md#rasdssgrid) - Gridded import and grid tools for DSS files
- [`RasDssPlanExport`](dss.md#rasdssplanexport) - Export plan HDF hydrograph results into the plan DSS file

## Containers and Slurm

- [`RasDocker`](containers.md#rasdocker) - Wine preprocessing and native Linux computation
- [`ContainerResult`](containers.md#containerresult) / [`ContainerBatchResult`](containers.md#containerbatchresult) - Stage and batch outcomes
- [`RasPortableDocker`](remote.md#rasportabledocker-source-reference) - Portable request execution through Docker
- [`RasSlurm`](remote.md#rasslurm-source-reference) - Portable request pools on Slurm/Apptainer
- [`RasApptainer`](remote.md#rasapptainer-source-reference) - Prepared native unsteady plans on Slurm

Compare [execution backends](../user-guide/execution-backends.md) and select a
compatible image from the [container catalog](../user-guide/container-images.md).

## Remote Modules

Classes for distributed execution:

- [`LocalWorker`](remote.md#localworker) - Local parallel execution
- [`PsexecWorker`](remote.md#psexecworker) - Windows remote execution
- [`DockerWorker`](remote.md#dockerworker) - Container execution
- [`init_ras_worker`](remote.md#factory-function) - Factory function
- [`compute_parallel_remote`](remote.md#execution) - Distributed execution

## Usage Pattern

Most operation classes, such as `RasCmdr` and `HdfMesh`, are static namespaces.
Call them directly. `RasPrj`, workers, result records, and configuration objects
are instances; follow their constructors rather than applying this pattern to
every exported type:

```python
# No instantiation needed
from ras_commander import RasCmdr, RasPlan

# Direct static method calls
RasCmdr.compute_plan("01")
RasPlan.set_num_cores("01", 4)
```

## Decorators

RAS Commander uses two key decorators that affect method behavior:

### @standardize_input

Automatically converts various input types to the correct HDF file path. Input support is method-specific; use the documented signature and decorator
for the selected method. Some low-level readers require an explicit path.

**Accepted Input Types:**

| Input Type | Example | Behavior |
|------------|---------|----------|
| Plan number (str) | `"01"`, `"p01"` | Looks up HDF path in `ras.plan_df` |
| Plan number (int) | `1`, `2` | Converted to string, then lookup |
| Path object | `Path("x.hdf")` | Used directly if file exists |
| String path | `"/path/to.hdf"` | Converted to Path, used directly |
| h5py.File | `hdf_file` | Extracts filename from object |

**file_type Parameter:**

```text
@standardize_input(file_type='plan_hdf')  # Default - looks for .p##.hdf
@standardize_input(file_type='geom_hdf')  # Looks for .g##.hdf
@standardize_input(file_type='plan')      # Looks for .p## (plain text)
```

**Usage Examples:**

```python
from pathlib import Path
from ras_commander import HdfResultsMesh, init_ras_project

init_ras_project("/path/to/project", "6.5")

# All of these are equivalent:
HdfResultsMesh.get_mesh_max_ws("01")           # Plan number string
HdfResultsMesh.get_mesh_max_ws(1)              # Integer
HdfResultsMesh.get_mesh_max_ws("p01")          # With 'p' prefix
HdfResultsMesh.get_mesh_max_ws(Path("x.hdf"))  # Path object
HdfResultsMesh.get_mesh_max_ws("/path/to.hdf") # String path
```

!!! warning "Project Initialization Required"
    When using plan/geometry numbers (not direct paths), you must first call `init_ras_project()` to populate the `ras.plan_df` lookup table.

### @log_call

Automatic logging decorator applied to most methods. Logs function entry/exit at DEBUG level.

```python
@log_call
def my_function():
    ...

# Logs: "Calling my_function"
# Logs: "Finished my_function"
```

Enable debug logging to see these messages:

```python
import logging
logging.getLogger('ras_commander').setLevel(logging.DEBUG)
```
