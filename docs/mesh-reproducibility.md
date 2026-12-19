# Reproduce a 2D mesh across runs

Identical geometry inputs can yield two meshes if HEC-RAS reuses a stored mesh in one run and rebuilds it in another. Forced HEC-RAS 7.0.2 rebuilds on different machines matched bit for bit in our tests. For equivalence testing, pin a verified native geometry HDF by SHA-256 and reuse a copy in every working project.

## Why an unchanged project can produce a different mesh

In a controlled 7.0.2 test based on HEC's BaldEagleCrkMulti2D example, changing `Storage Area 2D PointsPerimeterTime` by one second switched preprocessing from retaining a 54,636-face legacy mesh to building a 54,655-face mesh. The staged file modification time and numerical inputs stayed fixed. All forced rebuilds on the two test hosts had identical ordered topology and breakline arrays. The rebuild added 19 faces while the physical cell count stayed fixed. The cache decision reproduced the mesh difference. The precise staging trigger in an earlier run remains unknown.

### How HEC-RAS checks the cached mesh

Our tests and analysis found that HEC-RAS checks the named 2D flow area and its mesh version before comparing the stored `Data Date` with the date supplied by the caller.

| HEC-RAS release | Observed date comparison |
| --- | --- |
| 7.0.1 | Compares the stored and supplied dates as text, ignoring case. |
| 7.0.2 | Interprets both values as dates and requires an exact match. Equivalent spellings can match, such as an omitted `:00` seconds field or `24:00` for midnight at the start of the next day. |

With the area and version present, a missing stored date and an empty supplied date count as matching in 7.0.2. Verify the compiled topology when dates are missing or invalid. The observed comparison uses the date values with zero time tolerance and no time-zone or filesystem modification time adjustment. `RasPreprocess.preprocess_plan(clear_existing=True)` clears stale plan preprocessing files. Refreshing those files can preserve the geometry mesh cache.

### Record the build path

The fast-mesh reproduction of HEC-RAS 7.0.1 found that mesh results can depend on which HEC-RAS process builds the mesh. Record whether the reference came from the GUI or a headless workflow, along with the HEC-RAS build. HEC-RAS 7.0.2 applies `Computation Reproducibility Mode` in the unsteady solver after it receives the compiled geometry. Verify the mesh separately when comparing solver modes. [Reproduce an HEC-RAS unsteady solve](hec-ras-reproducibility.md)

For HEC's descriptions of computation points, triangulation, and the minimum face-length ratio, see [Development of the 2D Computational Mesh](https://www.hec.usace.army.mil/confluence/rasdocs/r2dum/7.0/development-of-a-2d-or-combined-1d-2d-model/development-of-the-2d-computational-mesh) and [2D Flow Areas](https://www.hec.usace.army.mil/confluence/rasdocs/rmum/7.0/geometry-data/2d-flow-areas).

## Build and pin the reference mesh

1. Start with a disposable project copy and the target HEC-RAS release. Keep the geometry text, terrain, land cover, and associated files with it.
2. To regenerate, use RAS Mapper to build and save the mesh. To retain an explicit set of authored computation points in a RAS Commander workflow, use `GeomMesh.write_computation_points` with the complete set in the project's native coordinates. This writes to the geometry text and refreshes the mesh timestamp. Run `RasPreprocess.preprocess_plan` from the copy initialized with the target HEC-RAS release. Verify the resulting geometry and pre-solve bundle. If you already have a verified native mesh from the target release, use it as the reference.
3. Archive the verified `*.g##.hdf` and its SHA-256. Record the geometry and supporting input identities, HEC-RAS build, and how the reference was generated. Treat this archived HDF as read-only. Use a byte-for-byte copy in each working project and verify its checksum before preprocessing.

   For every 2D flow area, the geometry text's `Storage Area 2D PointsPerimeterTime` must match the date and time in the pinned HDF's `Data Date`. A different date makes HEC-RAS 7.0.2 update or rebuild the mesh the next time it checks the cache during preprocessing. Look for the mesh update in the HEC-RAS preprocessing log.

   Read both dates before preprocessing. This example uses BaldEagleCrkMulti2D and prints the text date followed by the cached date for each area in the pinned HDF.

   ```python
   from pathlib import Path

   import h5py
   from ras_commander import GeomParser, HdfMesh

   text_file = Path("BaldEagleDamBrk.g03")
   pinned_hdf = Path("BaldEagleDamBrk.g03.hdf")
   key = "Storage Area 2D PointsPerimeterTime"
   text_dates = {}
   area = None
   raw_text = text_file.read_bytes()
   try:
       text = raw_text.decode("utf-8-sig")
   except UnicodeDecodeError:
       text = raw_text.decode("cp1252")
   for line in text.splitlines():
       if line.startswith("Storage Area="):
           area = GeomParser.extract_keyword_value(line, "Storage Area").split(",", 1)[0].strip()
       elif area and line.startswith(f"{key}="):
           text_dates[area] = GeomParser.extract_keyword_value(line, key)

   areas = HdfMesh.get_mesh_area_names(pinned_hdf)
   if not areas:
       raise ValueError(f"No readable 2D flow areas in {pinned_hdf}")
   with h5py.File(pinned_hdf, "r") as hdf:
       for area in areas:
           cached = hdf[f"Geometry/2D Flow Areas/{area}"].attrs.get("Data Date")
           if isinstance(cached, bytes):
               cached = cached.decode("ascii")
           print(area, text_dates.get(area), cached)
   ```

4. After preprocessing, check the ordered arrays in the bundle that the run consumed. Use a retained execution bundle or a run receipt that identifies the consumed bundle by SHA-256. When the comparison fails, resolve the mesh difference before comparing indexed results. Use one frozen geometry for an equivalence claim. To study mesher repeatability itself, compare separately generated meshes as a distinct experiment.

### Compare ordered topology arrays

The example uses the BaldEagleCrkMulti2D file names. Substitute the reference HDF and the pre-solve `*.p##.tmp.hdf` you want to verify. The check compares these two files. For a run equivalence claim, use the prepared bundle retained by that execution or verify that its SHA-256 matches the bundle the run consumed. `HdfMesh.get_mesh_geometry_inventory` reads the selected datasets in order and returns their native dtype, shape, and SHA-256. Coordinate values retain the source project CRS and units.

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
prepared_areas = sorted(HdfMesh.get_mesh_area_names(prepared))
if not areas or not prepared_areas:
    raise ValueError("Both files must contain a readable 2D flow area inventory")
if areas != prepared_areas:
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

A missing requested dataset fails the check. If an HEC-RAS release uses a different layout, resolve the corresponding array paths and record the scope of the comparison. Compare terrain-derived quantities such as `Cells Minimum Elevation` after confirming that the cells and faces correspond. The HDF checksum identifies the frozen file. The array check verifies the ordered datasets in the selected bundle even if serialization changes unrelated bytes.

### Compare the internal land-cover records by value

In repeated same-host 7.0.1 runs of BaldEagleCrkMulti2D, `Geometry/Land Cover (Manning's n)/Internal Cells` contained the same 694 `(Region ID, Cell Index)` records in varying row order. Compare this table as a multiset of typed rows, preserving duplicate counts. Continue comparing topology arrays in stored order because their row indices identify mesh elements.

See [Native Engine Compatibility](engine-compatibility.md) and [Engine Parity by Model](engine-parity.md) for the scope of other comparisons.
