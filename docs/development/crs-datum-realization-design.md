# Design note: CRS evidence that differs only by datum realization

Status: decided and implemented for the native boundary route
(`RasFim.map_inundation_boundaries` and `RasFim.compare_inundation_boundaries`
with `method="native_serial"`). The shared CRS resolver is unchanged.

## Problem

HEC-RAS projects often label the terrain and the model with two realizations of
NAD83. The projection, its parameters and its units are the same, and only the
datum name differs:

| Property | EPSG:6588 | EPSG:2278 |
|---|---|---|
| Datum | NAD83 (National Spatial Reference System 2011) | North American Datum 1983 |
| Ellipsoid | GRS 1980 | GRS 1980 (equal) |
| Projection method and parameters | Lambert Conic Conformal (2SP), Texas South Central | identical |
| Linear unit | US survey foot | US survey foot |
| `CRS.equals` | false | |

EPSG:6479 and EPSG:3452 (Louisiana South) are another such pair. HEC-RAS uses
the terrain coordinates as stored; it does not transform between the two labels.

Two checks stop such a project:

- The native boundary route refuses a terrain CRS that differs from the model CRS.
- `HdfUtils.resolve_crs_evidence` reports `conflict` with `crs=None` when the
  `.rasmap` lists a terrain layer with the other label, so
  `HdfBase.get_projection` returns no CRS. The test
  `tests/test_crs_datum_realization_conflict.py` pins this.

## Decision

The default still refuses. A caller who knows that the stored coordinates belong
together opts in with `crs_datum_realization="use_model_crs"`, and the decision is
recorded.

The default is strict because NAD83 and NAD83(2011) are different datums.
Positions in two realizations can differ by a metre or more, depending on
location. The label difference often reflects metadata only, but it can also mean
that data were collected in one realization and never transformed. The files
cannot show which case applies.

### Accepted pairs

The definitions are compared, not a list of EPSG codes. Both CRSs must have:

- type projected, with the same coordinate operation method and parameters;
- the same axis order and units;
- the same ellipsoid and prime meridian;
- the same vertical CRS, datum and units included, when either defines one;
- a datum of the NAD83 family: NAD83, HARN, FBN, CORS96, NSRS2007, 2011, PA11 or
  MA11.

Everything else is refused with and without the option: another zone, other units,
NAD27, WGS 84, NAD83(CSRS), locally adjusted ESRI datums and an unknown CRS. The
error names the option only when the option would admit the pair.

### What the option does

- No coordinate is transformed. The terrain, hydraulic geometry and products keep
  their stored values.
- The engine checks the terrain label it reads, so preparation and the engine
  request use the terrain CRS. Delivered products carry the model CRS.
- AOI bounds default to the model CRS. An AOI given in the terrain CRS is also
  used as stored. An AOI in any other CRS is transformed to the model CRS, as before.
- If the project's own terrain layers are the only conflicting evidence, the model
  CRS comes from the plan HDF, then the RAS Mapper projection. Each terrain layer
  must itself differ at most in realization.
- Terrain sources must agree with each other: the terrain HDF projection and every
  TIFF need the same CRS.

### Record

`boundary_manifest.json`, `boundary_comparison.json` and the returned
`attrs["crs_relabel"]` hold the original terrain CRS, the original model CRS, the
CRS used, the option, the reason and `coordinates_transformed: false`. The value is
`null` when no relabel was needed. Cross-section preparation receipts hold the same
record and are checked again from their source files.

`preserve_raw_geometry=True` is refused with the option, because raw artifacts keep
the engine's bytes and therefore the terrain label.

## Not covered

- `HdfUtils.resolve_crs_evidence`, `HdfBase.get_projection` and
  `RasPrj.project_crs` stay strict. A general precedence rule would change every
  caller and needs its own decision.
- Raster mapping (`map_sloping_profiles`, prepared 1D and coupled models) and the
  `deterministic` boundary method have their own checks and no such option.
- Realizations of other datums, such as WGS 84, are a separate decision.
