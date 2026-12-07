# Reproduce a 2D mesh across runs

For an HEC-RAS equivalence test, generate or verify a current native geometry HDF once. Save that file as a reference, record its SHA-256, and copy it into each working project. Compare the prepared geometry in each run with that reference before comparing cell-indexed or face-indexed results.

## Why an unchanged project can produce a different mesh

HEC-RAS can reuse the computational mesh stored in `*.g##.hdf` or generate one from the geometry inputs. A comparison can show different connectivity if one run retains an older mesh and another builds a new mesh, even with identical computation points, perimeter, and breakline coordinates.

In a controlled 7.0.2 test based on HEC's BaldEagleCrkMulti2D example, changing `Storage Area 2D PointsPerimeterTime` by one second switched preprocessing from retaining a 54,636-face legacy mesh to building a 54,655-face mesh. The staged file modification time and numerical inputs stayed fixed. All forced rebuilds on the two test hosts had identical ordered topology and breakline arrays. The rebuild added 19 faces while the physical cell count stayed fixed. The cache decision reproduced the mesh difference. The precise staging trigger in an earlier run remains unknown.

### How HEC-RAS checks the cached mesh

The dated reuse check requires a readable named 2D flow area in the geometry HDF with a mesh-group `Version` string that matches `1.0` exactly. This group version identifies the mesh schema. The HDF root can record a different HEC-RAS release. With the required group present, HEC-RAS compares its `Data Date` with the date supplied by the caller.

| HEC-RAS release | Date comparison |
| --- | --- |
| 7.0.1 | String equality with `StringComparison.CurrentCultureIgnoreCase` |
| 7.0.2 | Exact `DateTime.Equals` comparison after both date strings pass through `DSS.ConvertFromDSSDateTime` |

In 7.0.2, the parser removes spaces and colons. An omitted zero seconds field, an explicit `.000`, and DSS `24:00:00` for midnight at the start of the next day can compare equal to other forms of the same time. An unrecognized three-letter month can resolve to January. Date and number parsing still use the current culture.

If the group and version checks pass, an absent `Data Date` uses the fallback string `No Date`. That fallback and an empty caller date both parse to `DateTime.MinValue` and count as a cache hit in 7.0.2. Their strings differ under the 7.0.1 check. Verify the compiled topology when dates are missing or invalid.

The equality check has zero time tolerance and uses the date values without time-zone conversion or a filesystem modification time check. `RasPreprocess.preprocess_plan(clear_existing=True)` clears stale plan preprocessing files. Refreshing those files can preserve the geometry mesh cache.

### Process architecture can also affect mesh generation

The 7.0.1 mesh reproduction found arithmetic differences between execution paths near triangulation thresholds. The 32-bit `Ras.exe` in-process path uses x87 extended precision for 2D flow areas of up to 5,500 cells. The 64-bit RAS Mapper path uses binary64 arithmetic. A 32-bit caller can forward larger areas to the 64-bit `PipeServer.exe`. The 7.0.2 controlled rebuilds above used the same headless path and produced the same mesh on both hosts. Record the executable, bitness, and HEC-RAS build when qualifying a reference. The HEC-RAS 7.0.2 unsteady solver applies `Computation Reproducibility Mode` after it receives the compiled geometry. Verify the mesh separately when comparing solver modes.

For HEC's descriptions of computation points, triangulation, and the minimum face-length ratio, see [Development of the 2D Computational Mesh](https://www.hec.usace.army.mil/confluence/rasdocs/r2dum/7.0/development-of-a-2d-or-combined-1d-2d-model/development-of-the-2d-computational-mesh) and [2D Flow Areas](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/7.0/geometry-data/2d-flow-areas).

## Build and pin the reference mesh

1. Start with a disposable project copy and the target HEC-RAS release. Keep the geometry text, terrain, land cover, and associated files with it.
2. To regenerate, use RAS Mapper to build and save the mesh. To retain an explicit set of authored computation points in a RAS Commander workflow, use `GeomMesh.write_computation_points` with the complete set in the project's native coordinates. This writes to the geometry text and refreshes the mesh timestamp. Run `RasPreprocess.preprocess_plan` from the copy initialized with HEC-RAS 7.0.2. Verify the resulting geometry and pre-solve bundle. If you already have a verified native mesh from the target release, use it as the reference.
3. Archive the verified `*.g##.hdf` and its SHA-256. Record the geometry and supporting input identities, HEC-RAS build, and how the reference was generated. Treat this archived HDF as read-only. Use a byte-for-byte copy in each working project and verify its checksum before preprocessing.
4. After preprocessing, check the ordered arrays in the geometry used by the run. When the comparison fails, resolve the mesh difference before comparing indexed results. Use one frozen geometry for an equivalence claim. To study mesher repeatability itself, compare separately generated meshes as a distinct experiment.

### Compare ordered topology arrays

The example uses the BaldEagleCrkMulti2D file names. Substitute the reference HDF and the pre-solve `*.p##.tmp.hdf` that RAS Commander produced for your run. `HdfMesh.get_mesh_geometry_inventory` reads the selected datasets in order and returns their native dtype, shape, and SHA-256. Coordinate values retain the source project CRS and units.

```python
import hashlib
from pathlib import Path

from ras_commander import HdfMesh

reference = Path("reference/BaldEagleDamBrk.g03.hdf")
prepared = Path("run/BaldEagleDamBrk.p05.tmp.hdf")
digest = hashlib.sha256()
with reference.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
print("Reference HDF SHA-256", digest.hexdigest())

base = "Geometry/2D Flow Areas"
areas = sorted(HdfMesh.get_mesh_area_names(reference))
if areas != sorted(HdfMesh.get_mesh_area_names(prepared)):
    raise ValueError("2D flow area names differ")

area_arrays = (
    "Cells Center Coordinate",
    "Cells Face and Orientation Info",
    "Cells Face and Orientation Values",
    "Cells FacePoint Indexes",
    "FacePoints Cell Info",
    "FacePoints Cell Index Values",
    "FacePoints Coordinate",
    "FacePoints Face and Orientation Info",
    "FacePoints Face and Orientation Values",
    "FacePoints Is Perimeter",
    "Faces Cell Indexes",
    "Faces FacePoint Indexes",
    "Faces NormalUnitVector and Length",
    "Faces Perimeter Info",
    "Faces Perimeter Values",
    "Perimeter",
)
area_group_arrays = ("Cell Info", "Cell Points", "Polygon Info", "Polygon Parts", "Polygon Points")
paths = [f"{base}/{name}" for name in area_group_arrays]
paths.extend(f"{base}/{area}/{name}" for area in areas for name in area_arrays)

expected = HdfMesh.get_mesh_geometry_inventory(reference, dataset_paths=paths)
observed = HdfMesh.get_mesh_geometry_inventory(prepared, dataset_paths=paths)
fields = ["dtype", "shape", "sha256"]
changed = (expected[fields] != observed[fields]).any(axis=1)
if changed.any():
    raise ValueError(f"2D mesh arrays differ: {expected.loc[changed, 'dataset_path'].tolist()}")
```

A missing requested dataset fails the check. If an HEC-RAS release uses a different layout, resolve the corresponding array paths and record the scope of the comparison. Compare terrain-derived quantities such as `Cells Minimum Elevation` after confirming that the cells and faces correspond. The HDF checksum identifies the frozen file. The array check verifies the geometry used in a run even if serialization changes unrelated bytes.

### Compare the internal land-cover records by value

In repeated same-host 7.0.1 runs of BaldEagleCrkMulti2D, `Geometry/Land Cover (Manning's n)/Internal Cells` contained the same 694 `(Region ID, Cell Index)` records in varying row order. Compare this table as a multiset of typed rows, preserving duplicate counts. Continue comparing topology arrays in stored order because their row indices identify mesh elements.

See [Native Engine Compatibility](engine-compatibility.md) and [Engine Parity by Model](engine-parity.md) for the scope of other comparisons.
