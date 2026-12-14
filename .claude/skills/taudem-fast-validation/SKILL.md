---
name: taudem-fast-validation
description: "Validate taudem-fast outputs against the original C++ TauDEM: a spot check on the user's DEM, the TauDEM-Test-Data parity run, end-to-end delineate gates, and the Commander parity tests. Lists the accepted, documented differences and how to report evidence. Use before relying on taudem-fast for a project, after any change to a ported tool, and when a result looks wrong."
shared_corpus: true
harness_scope: shared
source_owner: gpt-cmdr
security_review: internal
---

# Validating taudem-fast against C++ TauDEM

> Canonical source: [gpt-cmdr/TauDEM-fast](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/.claude/skills/taudem-fast-validation/SKILL.md).
> ras-commander and hms-commander ship identical copies; change the canonical file first, then copy it.

C++ TauDEM is the specification. "Equivalent" means identical raster samples
and nodata masks (not identical file bytes), byte-identical StreamNet text
products, and the same stream links, attributes and feature order. Never call
taudem-fast equivalent for a project without evidence from one of the levels
below, and never widen a tolerance to make a run pass.

The harness is in [bench/](https://github.com/gpt-cmdr/TauDEM-fast/tree/main/bench)
of gpt-cmdr/TauDEM-fast ([bench/README.md](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/bench/README.md)
has every option). It needs Python 3.10+ with `numpy`, `rasterio` and `psutil`
(`uv run` in `bench/` reads its `pyproject.toml`); `geopandas` for shapefile
checks. Work in a scratch folder outside every repository.

## 1. Get both implementations

- **taudem-fast:** the executable under test (`taudem-fast --version`). For a
  release, use the downloaded archive or the PyPI package, not a local build.
- **C++ TauDEM (reference):**
  - Windows: the TauDEM 5.3.7 installer (`C:\Program Files\TauDEM\TauDEM5Exe`)
    with Microsoft MPI (`mpiexec`).
  - Linux, or any newer reference: build `src/` of TauDEM-fast or upstream
    (`cmake -S src -B build && cmake --build build -j`, needs GDAL and MPI).
  - D-infinity comparisons need a C++ build with double-precision VSLOPE
    (TauDEM 5.5.0, upstream commit `a6ba0f5`); 5.3.7's single-precision
    D-infinity differs by design.
  - Record the C++ version and build source with the results.

## 2. Choose the level

| Need | Level |
|---|---|
| Rely on taudem-fast for one project's DEM | A: spot check on that DEM |
| A change to a ported tool, or a new release | B: TauDEM-Test-Data parity, plus A on one real terrain |
| A change to `delineate`, `polygonize` or COG/GeoParquet output | C: end-to-end delineate gates |
| Working through ras-commander or hms-commander | D: Commander parity tests (plus A) |

### A. Spot check on a DEM

Run the same chain with both engines, with the same rank count N, threshold
and edge setting, into two folders with the same file names:

```text
C++ (reference, folder cpp/):
  mpiexec -n N pitremove -z dem.tif -fel fel.tif
  mpiexec -n N d8flowdir -fel fel.tif -p p.tif -sd8 sd8.tif
  mpiexec -n N aread8 -p p.tif -ad8 ad8.tif            [-nc]
  mpiexec -n N threshold -ssa ad8.tif -src src.tif -thresh T
  mpiexec -n N streamnet -fel fel.tif -p p.tif -ad8 ad8.tif -src src.tif \
          -ord ord.tif -tree tree.dat -coord coord.dat -net net.shp -w w.tif
taudem-fast (candidate, folder rs/): the same commands without mpiexec,
  with `taudem-fast <tool>` and `--emulate-ranks N` on streamnet.
```

Then compare:

```text
python bench/parity.py compare cpp rs --rtol 0          # every raster: dtype, nodata, grid, CRS, cells
python bench/rastercompare.py cpp/ad8.tif rs/ad8.tif --rtol 0 --json   # one raster, detail
cmp cpp/tree.dat rs/tree.dat && cmp cpp/coord.dat rs/coord.dat         # (fc /b on Windows)
python -c "import sys; sys.path.insert(0, 'bench'); from pathlib import Path; \
from streamnet_compare import compare_streamnet_output as c; \
print(c(Path('rs/net.shp'), Path('cpp/net.shp')))"                     # needs geopandas
```

When the shapefile comparison is not `EXACT`, list what differs:

```text
python -c "import geopandas as g; a=g.read_file('cpp/net.shp'); b=g.read_file('rs/net.shp'); \
print(len(a), len(b), a.geometry.geom_equals_exact(b.geometry, 0).all()); \
[print(c, int((a[c]!=b[c]).sum()), (a[c]-b[c]).abs().max() if a[c].dtype.kind=='f' else '') \
 for c in a.columns if c!='geometry' and (a[c]!=b[c]).any()]"
```

Pass: every raster `EXACT` (or `CRSDIFF` only, see below), both `.dat` files
byte-identical, and the shapefile comparison `EXACT` or differing only as
listed in section 3. Reference run (TauDEM 5.3.7 on Windows, 4 ranks, Logan,
threshold 200, taudem-fast after #7): all seven rasters `EXACT`, both `.dat`
files identical, geometry and all 3,592 DBF records identical
([bench/results/wp-d2-streamnet-2026-12.md](https://github.com/gpt-cmdr/TauDEM-fast/blob/main/bench/results/wp-d2-streamnet-2026-12.md#logan-dbf-after-the-6-fix-2026-12-03)).
taudem-fast 0.1.1 and earlier wrote 3 of those `Slope` values 1e-12 apart; #7 fixed it. To use one fill for
both engines (isolating a downstream tool), feed the C++ `fel.tif` to both;
`parity.py run --inputs reference` does this for the test data.

### B. TauDEM-Test-Data parity

```text
git clone --depth 1 https://github.com/dtarb/TauDEM-Test-Data <data>     (about 1.8 GB)
set TAUDEM_TEST_DATA=<data>, TAUDEM_BENCH_WORK=<scratch>
python bench/parity.py run --impl cpp:<C++ dir> --impl rs:<taudem-fast> --rtol 0 \
       --skip-tags ogr filegdb [--cases Base,fts,Geographic] [--tags d1|d6]
```

- Runs each `cases.json` step with its rank count, compares with
  `ReferenceResult/` and between implementations, and writes
  `<work>/results/parity-<stamp>.json` and `.md`. Exit code 0 only when every
  output is clean.
- Statuses: `EXACT`, `PASS` (within `--atol`/`--rtol`; use `--rtol 0` for
  ported tools), `CRSDIFF`, `FAIL`, `MISSING`, `ERROR`, `NOREF`, `SKIP`
  (tool not ported, `"rs": null` in `tools.json`).
- `--tags d1` covers Threshold and dual AreaD8; `--tags d6` covers DinfFlowDir
  and AreaDinf (C++ at `a6ba0f5`). Add `--rs-arg=--mode --rs-arg=tiled` to
  check tiled mode against the same references.
- ReferenceResult was made with a newer GDAL than 5.3.7's bundled GDAL 2.1;
  C++ 5.3.7 itself shows CRS-text, SAGA nodata and GeoJSON-layer differences
  there. Compare taudem-fast with your C++ run as well as with ReferenceResult.

### C. End-to-end `delineate`

`bench/delineate_e2e.py` runs the legacy C++ MPI chain plus fim-commander's
Python normalization and `taudem-fast delineate --write-native-rasters` on one
DEM, then gates native rasters bit for bit, `.dat`/`.shp`/`.shx` byte for
byte, the four COGs at every overview (`cog_compare.py`), and the GeoParquet
and `qa.json` (`polygonize_parity.py`). It needs fim-commander's
`methods/rog/delineate.py` and the `polygonize` extra; see its docstring.
Without fim-commander, use level A with `delineate --write-native-rasters`
and compare the native rasters to the C++ chain's (names: `filled_dem.tif` =
fel, `d8.tif` = p, `d8_slope.tif` = sd8, `d8_area_checked.tif` = ad8,
`stream_mask.tif` = src, `original_strahler_order.tif` = ord,
`catchment_labels.tif` = w, `stream_tree.dat`, `stream_coordinates.dat`,
`streams.shp`). `delineate` defaults to `--emulate-ranks 8`.

### D. Through ras-commander or hms-commander

- ras-commander: `tests/test_ras_taudem_parity.py` with `TAUDEM_PARITY_DEM`
  set runs `RasTauDem.delineate` on both engines (1 and 4 ranks) and compares
  rasters, links, topology, stream geometry and catchments.
- hms-commander: `tests/test_taudem_fast_parity.py` with `TAUDEM_PARITY_DEM`
  and `TAUDEM_PARITY_OUTLETS` compares a mixed `auto` run with an all-C++ run.
- For a user's project, run the delineation twice, `engine="taudem"` and
  `engine="taudem-fast"`, into separate folders, and compare as in level A.
  Both tests skip when the variables or C++ TauDEM are missing; a skip is not
  a pass.

## 3. Accepted differences (and nothing else)

| Difference | Why | How to treat it |
|---|---|---|
| `sd8` flat cells `-0.0` vs `0.0` | C++ D8FlowDir under MPI writes the zero's sign nondeterministically; two C++ runs differ the same way | value-equal; count and report the cells |
| `streams.dbf` / `net.dbf` final `0x1A` byte, header date bytes | 5.3.7's GDAL 2.1 omits the end marker; dates are write dates | compare records and field descriptors |
| CRS WKT or PROJJSON text (`CRSDIFF`, `/base_crs/remarks`) | different GDAL/PROJ text for the same CRS | pass only if the CRS compares equal; report it |
| Raster file bytes (compression, tiling, BigTIFF) | taudem-fast writes tiled Deflate | compare samples, never file hashes, across engines |
| `aread8 --exact-area` above 2^24 cells | opt-in exact rounding | do not use it for equivalence runs |
| `.dat` / DBF decimal ties on non-Windows | taudem-fast follows 5.3.7's legacy ties on Windows, ties-to-even elsewhere | compare against a C++ run on the same OS family |
| StreamNet link IDs / record order | depend on the MPI rank count | always match `--emulate-ranks` to C++ `-n` |
| taudem-fast 0.1.1 and earlier only: shapefile DBF `Slope` values 1e-12 apart (one unit in the 12th decimal) for a few links | these releases rounded DBF numbers by the exact binary value; 5.3.7's MSVCR120 runtime rounds to 17 digits first. Fixed by #7 (Logan, threshold 200: 3 of 3,592 links on 0.1.1, 0 after #7) | on 0.1.1 or earlier, report the count and max difference. The DBF comparison passes only if every differing DBF value is in `Slope` and at most 1e-12 apart; any other DBF difference is a defect. The other rows of this table still apply. A build with #7 must match every DBF record |

Any other difference is a defect until explained: rerun once to rule out
setup errors (different threshold, `-nc`, rank count, input, or C++ version),
then report it with the inputs needed to reproduce it.

## 4. Report

Give: both versions (taudem-fast version and commit, C++ version and build),
OS, input (name, size in cells, CRS, nodata, SHA-256), commands and rank
count, per-output status (EXACT / accepted difference with counts / FAIL with
max difference and worst cell), and the paths of the parity JSON/markdown.
For a defect, open an issue on gpt-cmdr/TauDEM-fast with the smallest public
input that reproduces it; never attach client data.
