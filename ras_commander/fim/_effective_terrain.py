"""RAS Mapper's effective terrain without HEC-RAS (``rasmapper-effective-terrain/1`` and ``/2``).

The fast-map engine rebuilds the float32 grid that
``RasTerrain.export_rasmapper_terrain(downsample_factor=1,
rasterize_modifications=False)`` obtains from RasMapperLib for an
**unmodified** registered terrain, from the terrain's own source TIFFs, the
level-0 tile ``Mask`` of every source and the terrain's stitch TIN.

Qualified by the engine against native HEC-RAS 7.0.1 exports: Bald Eagle
Terrain50 (two sources, 197,179,058 valid pixels) has an identical valid mask
and 8 differing values, all in stitch-TIN corners where RAS Mapper's own
exports are not stable; four of five synthetic one-to-three-source terrains are
bit-identical and the fifth differs on 5 stitch-TIN corner pixels.

Terrain modifications (``rasmapper-effective-terrain/2``): every layer under
``/Modifications`` is staged by :mod:`._terrain_mods`, which raises
:class:`FimUnsupportedError` for any form not qualified against HEC-RAS 7.0.1
``rasterize_modifications=True`` exports, so such terrains still go to the RAS
Mapper export. An engine that advertises only ``/1`` still refuses every
modified terrain. Source priority is the one proven by
:func:`._terrain_scope.top_priority_source` (``Priority`` attributes or the
terrain VRT order), never inferred.

Stored-map basis (``basis="stored_map"``, engines whose record lists it in
``bases``): RAS Mapper's export and its stored maps read different terrains.
The export never answers a source's last cell row and column (render blocks lie
between cell centres) and rounds to 1/32; stored maps are written per source on
the source's own grid from its own cells, with the modifications unrounded. The
engine's stored-map basis writes that terrain (rule
``rasmapper-stored-map-terrain/1``) for single-source terrains, and for
several sources on one lattice on engines that advertise
``stored_map.multi_source`` (``rasmapper-stored-map-composition/1``, or ``/2``
from Fast-Map 0.23.0, which clamps the neighbourhood at the outer lattice
bounds for the 7.0.1 rule family); mapping
on it matches RAS Mapper's stored maps where mapping on the export does not.
The default stays the export.
"""

from __future__ import annotations

import json
from math import isfinite, ulp
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional

import numpy as np

from . import _engine, _terrain_mods, _terrain_scope
from .errors import FimEngineError, FimUnsupportedError

METHOD_ID = "rasmapper-effective-terrain/1"
METHOD_ID_V2 = "rasmapper-effective-terrain/2"
SCHEMA = "ras-commander-effective-terrain-request/1"
SCHEMA_V2 = "ras-commander-effective-terrain-request/2"
RECEIPT_SCHEMA = "ras-commander-effective-terrain/1"
NODATA = -9999.0
_TILE_PIXELS = 256 * 256
#: ``basis`` values: RAS Mapper's terrain export (default) or the terrain of
#: RAS Mapper's stored maps.
BASIS_EXPORT = "export"
BASIS_STORED_MAP = "stored_map"
BASES = (BASIS_EXPORT, BASIS_STORED_MAP)
STORED_MAP_RULE_ID = "rasmapper-stored-map-terrain/1"
_EXPORT_BASE_OVERVIEW = {"field": "base_overview", "scope": "single-source"}


def _record(engine: Path):
    try:
        method = _engine.engine_method(engine)
    except FileNotFoundError:
        return None
    record = method.get("effective_terrain")
    return record if isinstance(record, dict) else None


def engine_supports(engine: Path, modifications: bool = False) -> bool:
    """Whether ``engine`` builds the effective terrain.

    ``modifications=True`` asks for ``rasmapper-effective-terrain/2`` (terrain
    modifications, request schema 2); otherwise an engine advertising ``/1``
    or ``/2`` (as its method ID or a compatible ID) will do. When the record
    lists ``request_schemas``, schema 2 must be among them.
    """
    record = _record(engine)
    if record is None:
        return False
    ids = {record.get("method_id"), *(record.get("compatible_method_ids") or [])}
    if modifications:
        schemas = record.get("request_schemas")
        return (METHOD_ID_V2 in ids and isinstance(record.get("modifications"), dict)
                and (schemas is None or SCHEMA_V2 in schemas))
    return bool(ids & {METHOD_ID, METHOD_ID_V2})


def can_stage_shape_z(record: dict) -> bool:
    """Whether the engine record advertises the single-ring XYZ polygon form."""
    return bool(record.get("modifications", {}).get("supported", {}).get("polygon", {}).get("shape_z"))


def engine_supports_basis(engine: Path, basis: str) -> bool:
    """Whether ``engine`` builds the effective terrain on ``basis``.

    ``"export"`` needs only the method; ``"stored_map"`` needs it listed in the
    record's ``bases`` with a ``stored_map`` record naming
    ``rasmapper-stored-map-terrain/1``.
    """
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}, not {basis!r}")
    record = _record(engine)
    if record is None or not engine_supports(engine):
        return False
    if basis == BASIS_EXPORT:
        return True
    stored = record.get("stored_map")
    return (BASIS_STORED_MAP in (record.get("bases") or ())
            and isinstance(stored, dict) and stored.get("rule_id") == STORED_MAP_RULE_ID)


def _input_identity(path: Path) -> dict:
    """``{"path", "size", "mtime_ns"}`` of a build input."""
    stat = Path(path).stat()
    return {"path": str(Path(path).resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _build_inputs(info: dict) -> dict:
    """Identities of the terrain HDF and each source named in ``info``."""
    terrain_hdf = Path(info["terrain_hdf"])
    return {"terrain_hdf": _input_identity(terrain_hdf),
            "sources": [_input_identity(terrain_hdf.parent / name) for name in info["sources"]]}


#: Multi-source composition on the stored-map basis (Fast-Map 0.21.0+).
STORED_MAP_COMPOSITION_ID = "rasmapper-stored-map-composition/1"
#: Fast-Map 0.23.0+: the 7.0.1 rule family clamps the 8-connected neighbourhood
#: at the outer lattice bounds; it advertises ``/1`` as ``legacy_composition_rule_id``.
STORED_MAP_COMPOSITION_ID_V2 = "rasmapper-stored-map-composition/2"
STORED_MAP_COMPOSITION_IDS = (STORED_MAP_COMPOSITION_ID, STORED_MAP_COMPOSITION_ID_V2)


def engine_stored_map_composition(engine: Path) -> str | None:
    """The composition rule ``engine`` applies to several stored-map sources
    on one lattice (``stored_map.multi_source.composition_rule_id``), or None
    when it does not compose them or names an unknown rule."""
    if not engine_supports_basis(engine, BASIS_STORED_MAP):
        return None
    multi = (_record(engine) or {}).get("stored_map", {}).get("multi_source")
    rule = multi.get("composition_rule_id") if isinstance(multi, dict) else None
    return rule if rule in STORED_MAP_COMPOSITION_IDS else None


def engine_composes_stored_map_sources(engine: Path) -> bool:
    """Whether ``engine`` builds the stored-map basis for several sources
    on one lattice (its ``stored_map.multi_source`` record names
    ``rasmapper-stored-map-composition/1`` or ``/2``). The engine still refuses
    sources whose cell size or origin is off the lattice."""
    return engine_stored_map_composition(engine) is not None


def _receipt_method(report: dict, schema: str) -> str:
    """The method the engine reports, checked against the request schema.

    Schema 2 requests must report ``/2``. Schema 1 requests report ``/1``
    from older engines and ``/2`` from engines that run the ``/2`` rule for
    both schemas. A report without ``method_id`` (older engines) is read as
    the method the schema implies.
    """
    expected = METHOD_ID_V2 if schema == SCHEMA_V2 else METHOD_ID
    reported = report.get("method_id", expected)
    allowed = {METHOD_ID_V2} if schema == SCHEMA_V2 else {METHOD_ID, METHOD_ID_V2}
    if reported not in allowed:
        raise FimEngineError(
            f"effective-terrain reported method {reported!r} for a {schema} request "
            f"(expected one of {sorted(allowed)})"
        )
    return reported


def _write_mask(dataset, path: Path) -> list:
    """Copy a ``[tiles, 65536]`` uint8 level-0 mask as raw bytes, in slabs."""
    shape = [int(v) for v in dataset.shape]
    if dataset.ndim != 2 or shape[0] == 0 or shape[1] != _TILE_PIXELS or dataset.dtype.itemsize != 1:
        raise FimUnsupportedError(f"terrain mask {dataset.name} is not a [tiles, 65536] byte array")
    with path.open("wb") as out:
        for start in range(0, shape[0], 256):
            block = dataset[start:start + 256]
            out.write(np.ascontiguousarray(block).view(np.uint8).tobytes())
    return shape


def _source_identities(engine: Path, sources: list, crs, identity: dict, timeout=None) -> None:
    """Pin each lower-priority source's own WKT hash when its CRS equals the first's.

    RAS terrain sources often store the same CRS with different WKT text; the
    engine compares WKT hashes, so each source carries its caller-verified hash.
    Sources whose CRS differs (by rasterio/PROJ equality) are refused.

    With ``crs_geokeys`` (a CRS without an EPSG code): when the first source
    carries no CRS (``untagged``), every source must carry none; otherwise a
    source whose GeoKey tags differ from the first's but whose CRS is equal
    is pinned by its own WKT hash.
    """
    import rasterio
    from pyproj import CRS

    kind = identity["crs_identity"].get("kind")
    first = CRS.from_user_input(crs)
    for source in sources[1:]:
        path = Path(source["path"])
        with rasterio.open(path) as src:
            other = CRS.from_user_input(src.crs) if src.crs else None
        if kind == "untagged":
            if other is not None:
                raise FimUnsupportedError(
                    f"terrain source {path.name} carries a CRS but the first source carries none")
            source["crs_identity"] = {"kind": "untagged"}
            continue
        if other is None or other != first:
            raise FimUnsupportedError(f"terrain source {path.name} is not in the first source's CRS")
        command = [str(engine), "terrain-info", str(path)]
        probe = (_engine.run_engine(command, "terrain-info") if timeout is None else
                 _engine.run_engine(command, "terrain-info", timeout))
        info = _engine._json_stdout(probe, "ras2fim-batch terrain-info")
        fnv = info.get("crs_wkt_fnv1a64")
        if kind == "geokeys":
            if info.get("geokeys") != identity["crs_geokeys"]:
                if not fnv:
                    raise FimUnsupportedError(f"the engine reads no CRS from terrain source {path.name}")
                source["crs_identity"] = {"kind": "caller_verified_wkt", "fnv1a64": fnv}
            continue
        if kind == "caller_verified_wkt" and fnv:
            source["crs_identity"] = {"kind": "caller_verified_wkt", "fnv1a64": fnv}


def _registers(hdf, tif) -> bool:
    """True when ``hdf`` is a HEC terrain HDF with a ``Terrain/<source>`` whose
    ``File`` (relative to the HDF) is ``tif``."""
    import h5py

    try:
        with h5py.File(hdf, "r") as handle:
            kind = handle.attrs.get("File Type")
            kind = kind.decode("utf-8", "replace") if isinstance(kind, bytes) else kind
            terrain = handle.get("Terrain")
            if kind != "HEC Terrain" or not isinstance(terrain, h5py.Group):
                return False
            names = []
            for group in terrain.values():
                value = getattr(group, "attrs", {}).get("File")
                if value is not None:
                    names.append(value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value))
    except OSError:
        return False
    target = Path(tif).resolve()
    return any((Path(hdf).parent / name.replace("\\", "/")).resolve() == target for name in names)


def registered_source_hdf(tif, terrain_hdf=None):
    """The HEC terrain HDF that registers terrain source ``tif``, or None.

    With ``terrain_hdf`` (the caller's selection) only that HDF is checked.
    Without it, exactly one sibling ``*.hdf`` must register ``tif``; none or
    several leave it unresolved. Evidence, never inference.
    """
    tif = Path(tif)
    candidates = [Path(terrain_hdf)] if terrain_hdf is not None else sorted(tif.parent.glob("*.hdf"))
    found = [hdf for hdf in candidates if _registers(hdf, tif)]
    return found[0].resolve() if len(found) == 1 else None


def registered_source_crs(tif, terrain_hdf=None):
    """The CRS of a RAS Mapper terrain source TIFF that carries none, or None:
    the root ``Projection`` of :func:`registered_source_hdf`."""
    hdf = registered_source_hdf(tif, terrain_hdf)
    return _terrain_hdf_crs(hdf) if hdf is not None else None


def _terrain_hdf_crs(terrain_hdf):
    """The terrain CRS stored in the terrain HDF's root ``Projection`` attribute, or None."""
    import h5py
    from pyproj import CRS

    import numpy as np

    with h5py.File(terrain_hdf, "r") as hdf:
        value = hdf.attrs.get("Projection")
    if isinstance(value, np.ndarray):
        # A one-element string array is the same definition (the HDF CRS
        # reader accepts it); several definitions are ambiguous.
        if value.size != 1:
            return None
        value = value.reshape(-1)[0]
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return CRS.from_wkt(value.strip())
    except Exception:
        return None


def _require_epsg(crs, tif: Path, terrain_crs_fnv1a64: Optional[str], crs_any: bool = False) -> None:
    """Refuse a terrain CRS with no EPSG code before any staging, unless the
    engine advertises ``crs_any``.

    Engines without ``crs_any`` (Fast-Map 0.18 and older) carry the CRS as an
    integer ``epsg`` and write the output GeoTIFF's CRS from that code alone.
    ``crs_identity`` (including a ``caller_verified_wkt`` pin from
    ``terrain_crs_fnv1a64``) only proves that the engine reads each source in
    that CRS; it cannot label the output. A CRS that PROJ identifies only by
    another authority, such as ``ESRI:102630`` (NAD83 / Alabama West, US
    feet), therefore has no valid request for them. Engines with ``crs_any``
    take its GeoKey tags (``crs_geokeys``) and write them verbatim.
    """
    from pyproj import CRS

    parsed = CRS.from_user_input(crs) if crs else None
    if crs_any or parsed is None or parsed.to_epsg() is not None:
        return  # no CRS at all is refused by the engine identity check
    pinned = (
        f" terrain_crs_fnv1a64={terrain_crs_fnv1a64!r} does not replace it: the hash only pins "
        "the engine's WKT reading of the sources."
        if terrain_crs_fnv1a64 else ""
    )
    raise FimUnsupportedError(
        f"terrain source {Path(tif).name} has CRS {parsed.to_string()} ({parsed.name}), which "
        "has no EPSG code. The native effective terrain needs one: the engine request carries "
        "the CRS as an EPSG code and the engine writes the output GeoTIFF's CRS from it."
        f"{pinned} Use ras-commander-fast-map 0.20+ (crs_any), the RAS Mapper export "
        "(RasTerrain.export_rasmapper_terrain) for this terrain, or rebuild the terrain from "
        "sources in a CRS with an EPSG code."
    )


def stage(info: dict, root: Path) -> dict:
    """Write every source mask and the stitch TIN beside the request.

    Returns the request's ``sources`` and ``stitch_tin`` fields.
    """
    import h5py

    root = Path(root)
    sources = []
    stitch_tin = None
    with h5py.File(info["terrain_hdf"], "r") as hdf:
        for index, (group, file_name) in enumerate(zip(info["source_groups"], info["sources"])):
            mask = hdf.get(f"Terrain/{group}/0/Mask")
            if not isinstance(mask, h5py.Dataset):
                raise FimUnsupportedError(f"terrain source {group!r} has no level-0 Mask")
            name = f"mask{index}.u1"
            shape = _write_mask(mask, root / name)
            tif = (Path(info["terrain_hdf"]).parent / file_name).resolve()
            if not tif.is_file():
                raise FimUnsupportedError(f"terrain source {tif.name} is missing")
            sources.append({"path": str(tif), "mask": {"path": name, "dtype": "|u1", "shape": shape}})
        points = hdf.get("Terrain/Stitch TIN Points")
        triangles = hdf.get("Terrain/Stitch TIN Triangles")
        if isinstance(points, h5py.Dataset) and isinstance(triangles, h5py.Dataset):
            p = np.ascontiguousarray(points[()], dtype="<f8")
            t = np.ascontiguousarray(triangles[()], dtype="<i4")
            if p.size and t.size:
                if p.ndim != 2 or p.shape[1] != 4 or t.ndim != 2 or t.shape[1] != 3:
                    raise FimUnsupportedError("terrain stitch TIN arrays have unexpected shapes")
                (root / "tin_points.f8").write_bytes(p.tobytes())
                (root / "tin_triangles.i4").write_bytes(t.tobytes())
                stitch_tin = {
                    "points": {"path": "tin_points.f8", "dtype": "<f8", "shape": list(p.shape)},
                    "triangles": {"path": "tin_triangles.i4", "dtype": "<i4", "shape": list(t.shape)},
                }
    return {"sources": sources, "stitch_tin": stitch_tin}


def _verify_crop(path: Path, extent: list[float]) -> None:
    """Require the written TIFF to cover the requested bounds within one cell."""
    import rasterio

    with rasterio.open(path) as raster:
        transform = raster.transform
        cell = transform.a
        if not isfinite(cell) or cell <= 0 or (transform.b, transform.d, transform.e) != (0, 0, -cell):
            raise FimEngineError("effective-terrain returned an invalid crop grid")
        bounds = raster.bounds
    for i, (requested, actual) in enumerate(zip(extent, bounds)):
        slack = max(8 * ulp(requested), 8 * ulp(actual), cell * 1e-8)
        expansion = requested - actual if i < 2 else actual - requested
        if not isfinite(actual) or not -slack <= expansion < cell:
            raise FimEngineError("effective-terrain output does not match the requested extent")


def _publish(produced: Path, output: Path, receipt: dict, work: Path) -> None:
    """Serialize publication and retire the old receipt before changing the raster."""
    sidecar = output.with_suffix(output.suffix + ".json")
    staged = work / "receipt.json"
    staged.write_text(json.dumps(receipt, indent=2, default=str), encoding="utf-8")
    old_tif, old_receipt = work / "previous.tif", work / "previous.json"
    # Keep the lock inode. Removing it would allow two processes to lock
    # different files after one had opened the original inode.
    with output.with_name(f".{output.name}.lock").open("a+b") as lock:
        try:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise FimEngineError(f"effective-terrain output is locked: {output}") from exc
        had_receipt = sidecar.exists()
        if had_receipt:
            os.replace(sidecar, old_receipt)
        published = False
        try:
            if output.exists():
                os.replace(output, old_tif)
            os.replace(produced, output)
            published = True
            os.replace(staged, sidecar)
        except OSError:
            try:
                if old_tif.exists():
                    os.replace(old_tif, output)
                elif published:
                    output.unlink()
                if had_receipt:
                    os.replace(old_receipt, sidecar)
            except OSError as exc:
                raise FimEngineError(f"effective-terrain publication needs recovery in {work}") from exc
            raise


def _stage_base_overview(info: dict, source: dict, work: Path, factor: int) -> tuple[dict, int]:
    """Materialize registered overview pixels and their corresponding native render mask."""
    import h5py
    import rasterio

    path = source["path"]
    with rasterio.open(path) as original:
        transform = original.transform
        width, height = original.width, original.height
        bounds = original.bounds
        cell = transform.a
        if (original.driver != "GTiff" or original.dtypes != ("float32",)
                or original.nodata != NODATA or not original.crs or not original.crs.is_projected
                or abs(original.crs.linear_units_factor[1] - 1200 / 3937) > 1e-12
                or not all(map(isfinite, transform)) or not isfinite(cell) or cell <= 0
                or not isfinite(cell * factor) or transform.b != 0 or transform.d != 0
                or transform.e != -cell or width % factor or height % factor
                or width // factor < 2 or height // factor < 2 or len(original.files) != 1):
            raise FimUnsupportedError(
                "downsample_factor requires a self-contained north-up square Float32 terrain in "
                "US survey feet on an exact export grid divisible by the requested factor"
            )
        registered_cell = max((bounds.right - bounds.left) / width, (bounds.top - bounds.bottom) / height)
        if not isfinite(registered_cell * factor) or registered_cell <= 0:
            raise FimUnsupportedError(
                "experimental downsampling requires a finite, positive extent-derived cell size"
            )
        overviews = original.overviews(1)
        crs = original.crs
    with h5py.File(info["terrain_hdf"], "r") as hdf:
        registered = hdf[f"Terrain/{info['source_groups'][0]}"]
        levels = {key for key in registered if key.isdecimal()}
        if (not overviews or overviews != [2**i for i in range(1, len(overviews) + 1)]
                or levels != {str(i) for i in range(len(overviews) + 1)}):
            raise FimUnsupportedError("terrain has no matching registered internal power-of-two overviews")
        level = max(i for i, scale in enumerate(overviews, 1) if scale <= factor)
        mask = registered.get(f"{level}/Mask")
        scale = overviews[level - 1]
        expected_width, expected_height = width // scale, height // scale
        tiles = ((expected_width + 255) // 256) * ((expected_height + 255) // 256)
        if not isinstance(mask, h5py.Dataset) or mask.shape != (tiles, _TILE_PIXELS):
            raise FimUnsupportedError(f"terrain has no matching level-{level} render mask")
        mask_name = "base-overview.u1"
        mask_shape = _write_mask(mask, work / mask_name)

    tif = work / "base-overview.tif"
    expected_transform = rasterio.Affine(cell * scale, 0, transform.c, 0, -cell * scale, transform.f)
    with rasterio.open(path, overview_level=level - 1) as overview:
        if ((overview.width, overview.height) != (expected_width, expected_height)
                or overview.transform != expected_transform
                or overview.dtypes != ("float32",) or overview.crs != crs
                or overview.nodata != NODATA or len(overview.files) != 1):
            raise FimUnsupportedError(f"registered level-{level} overview does not preserve the source grid")
        with rasterio.open(
            tif, "w", driver="GTiff", width=expected_width, height=expected_height,
            count=1, dtype="float32", crs=crs, transform=overview.transform, nodata=NODATA,
            tiled=True, blockxsize=256, blockysize=256, compress="deflate", BIGTIFF="IF_SAFER",
        ) as dst:
            for _, window in dst.block_windows(1):
                dst.write(overview.read(1, window=window), 1, window=window)
    source["base_overview"] = {
        "path": str(tif), "mask": {"path": mask_name, "dtype": "|u1", "shape": mask_shape},
    }
    return {
        "origin_x": transform.c, "origin_y": transform.f, "cell_size": registered_cell * factor,
        "width": width // factor, "height": height // factor,
    }, level


def build(
    terrain_hdf,
    output_path,
    *,
    rasmap_path=None,
    engine_path=None,
    threads: int = 1,
    max_working_mib: int = 4096,
    timeout: Optional[float] = None,
    terrain_crs_fnv1a64: Optional[str] = None,
    hecras_version: Optional[str] = None,
    ras_object=None,
    basis: str = BASIS_EXPORT,
    should_sample_terrain_boundaries: bool = False,
    extent=None,
    downsample_factor: int = 1,
) -> dict:
    """Write the effective terrain GeoTIFF; return the receipt (also written as JSON)."""
    import rasterio

    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}, not {basis!r}")
    if type(downsample_factor) is not int or downsample_factor not in (1, 2, 4, 8):
        raise ValueError("downsample_factor must be one of 1, 2, 4, or 8")
    if downsample_factor != 1 and (basis != BASIS_EXPORT or extent is not None):
        raise ValueError("downsample_factor requires a full export with no extent")
    if not isinstance(should_sample_terrain_boundaries, bool):
        raise ValueError("sample_terrain_boundaries must be a Boolean")
    if should_sample_terrain_boundaries and basis != BASIS_EXPORT:
        raise ValueError("sample_terrain_boundaries requires basis='export'")
    if extent is not None:
        if basis != BASIS_EXPORT:
            raise ValueError("extent requires basis='export'")
        if isinstance(extent, (str, bytes)):
            raise ValueError("extent must contain xmin, ymin, xmax, ymax")
        try:
            coordinates = tuple(extent)
            if any(isinstance(value, (str, bytes, bool)) for value in coordinates):
                raise ValueError("extent coordinates must be numeric")
            xmin, ymin, xmax, ymax = map(float, coordinates)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("extent must contain xmin, ymin, xmax, ymax") from exc
        extent = [xmin, ymin, xmax, ymax]
        if not all(map(isfinite, extent)) or xmin >= xmax or ymin >= ymax:
            raise ValueError("extent must be finite and nonempty")

    output_path = Path(output_path)
    if output_path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("output_path must be a .tif")
    if not 1 <= int(threads) <= 64:
        raise ValueError("threads must be 1..64")
    if int(max_working_mib) < 1:
        raise ValueError("max_working_mib must be positive")
    engine = _engine.find_engine(engine_path)
    if not engine_supports(engine):
        raise FimUnsupportedError(
            f"engine lacks {METHOD_ID}; install ras-commander-fast-map with effective-terrain support "
            "or export the terrain through RAS Mapper"
        )
    if should_sample_terrain_boundaries:
        capability = (_record(engine) or {}).get("terrain_sampled_boundaries")
        if (not isinstance(capability, dict)
                or capability.get("request_field") != "sample_terrain_boundaries"
                or capability.get("schema") != SCHEMA_V2
                or capability.get("basis") != BASIS_EXPORT
                or not engine_supports(engine, modifications=True)):
            raise FimUnsupportedError(
                "the engine does not advertise terrain-sampled polygon boundaries for export"
            )
    if basis == BASIS_STORED_MAP and not engine_supports_basis(engine, basis):
        raise FimUnsupportedError(
            f"engine does not advertise the effective-terrain basis {basis!r} "
            f"({STORED_MAP_RULE_ID}); install a newer ras-commander-fast-map or use basis='export'"
        )
    v2 = engine_supports(engine, modifications=True)
    if downsample_factor != 1:
        capability = (_record(engine) or {}).get("export_base_overview")
        if (not v2 or not isinstance(capability, dict)
                or any(capability.get(key) != value for key, value in _EXPORT_BASE_OVERVIEW.items())):
            raise FimUnsupportedError("the engine does not advertise single-source export overviews")
    info = _terrain_scope.top_priority_source(terrain_hdf, rasmap_path)
    if downsample_factor != 1 and len(info["sources"]) != 1:
        raise FimUnsupportedError("downsample_factor requires exactly one registered terrain source")
    if (basis == BASIS_STORED_MAP and len(info["sources"]) != 1
            and not engine_composes_stored_map_sources(engine)):
        raise FimUnsupportedError(
            f"basis {basis!r} needs an engine that composes several sources "
            f"({' or '.join(STORED_MAP_COMPOSITION_IDS)}, ras-commander-fast-map 0.21.0+); "
            f"{info['terrain_hdf'].name} has {len(info['sources'])} sources (use basis='export')"
        )
    layers = []
    version, version_basis = None, None
    if info["modified"]:
        hdf_names = {name[4:] for name in info["modifications"] if name.startswith("hdf:")}
        rasmap_only = sorted(
            name[7:] for name in info["modifications"]
            if name.startswith("rasmap:") and name[7:] not in hdf_names
        )
        if rasmap_only:
            raise FimUnsupportedError(
                f"rasmap modification layers {rasmap_only} are not stored in {info['terrain_hdf'].name}"
            )
        if not engine_supports(engine, modifications=True):
            raise FimUnsupportedError(
                f"terrain {info['terrain_hdf'].name} has modifications {info['modifications']}; "
                f"the engine lacks {METHOD_ID_V2} (use the RAS Mapper export)"
            )
        record = _record(engine) or {}
        # The engine's advertised release table, else the Fast-Map 0.18.0
        # mapping; a release without a rule is refused (RAS Mapper export).
        rules = record.get("hecras_versions")
        if hecras_version is not None:
            version, version_basis = _terrain_mods.hecras_version_for(hecras_version, rules), "argument"
        else:
            version, version_basis = _terrain_mods.project_hecras_version(
                info["terrain_hdf"], rasmap_path, ras_object, rules)
        if version != "7.0.1" and "hecras_version" not in record.get("modifications", {}):
            raise FimUnsupportedError(
                f"the engine does not advertise hecras_version; HEC-RAS {version} modification rules "
                "need a newer ras-commander-fast-map (use the RAS Mapper export)"
            )
        # Raises FimUnsupportedError for any modification form not qualified.
        layers = _terrain_mods.read_layers(
            info["terrain_hdf"],
            length_units=_terrain_mods.project_length_units(
                info["terrain_hdf"], rasmap_path, ras_object),
            hecras_version=version,
            should_sample_terrain_boundaries=should_sample_terrain_boundaries,
            can_use_shape_z=can_stage_shape_z(record),
        )
    with rasterio.open(info["tif"]) as src:
        crs = src.crs
    # Asked of the engine only for a CRS that has no EPSG code (or no CRS at all).
    any_crs = (not crs or crs.to_epsg() is None) and _engine.crs_any(_record(engine))
    declared = None
    if not crs and any_crs:
        # RAS Mapper writes terrain sources whose CRS has no EPSG code without
        # any CRS tags; the terrain HDF's Projection is the terrain's CRS.
        declared = _terrain_hdf_crs(info["terrain_hdf"])
        if declared is None:
            raise FimUnsupportedError(
                f"terrain source {Path(info['tif']).name} has no CRS and "
                f"{Path(info['terrain_hdf']).name} has no readable Projection")
    _require_epsg(crs or declared, info["tif"], terrain_crs_fnv1a64, any_crs)
    started = time.perf_counter()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".effective-terrain-", dir=output_path.parent))
    is_published = False
    try:
        # Identities taken before staging, so an input edited during the build
        # is caught below and never recorded in its new state.
        inputs = _build_inputs(info)
        staged = stage(info, work)
        if declared is not None:
            # GDAL's GeoKeys for the declared CRS, verified by a GDAL round trip;
            # the engine checks that the sources carry no CRS of their own.
            keys = _engine.geokeys_for_crs(engine, declared, work / "crs", timeout=timeout)
            identity = {"path": str(info["tif"]), "epsg": None, "crs_identity": {"kind": "untagged"},
                        "crs_geokeys": keys}
            crs_record = {"kind": "geokeys", "basis": "terrain_hdf_projection",
                          "source_identity": "untagged", "crs": declared.to_wkt()}
        else:
            identity = _engine.terrain_identity(engine, Path(info["tif"]), crs, terrain_crs_fnv1a64,
                                                timeout=timeout,
                                                **({"crs_any": True} if any_crs else {}))
            crs_record = ({"kind": "epsg", "code": int(identity["epsg"])} if identity["epsg"] is not None
                          else {"kind": "geokeys", "basis": "source_tiff_geokeys",
                                "source_identity": "geokeys"})
        if v2 or declared is not None:
            _source_identities(engine, staged["sources"], crs or declared, identity, timeout)
        request = {
            "schema": SCHEMA_V2 if v2 else SCHEMA,
            "sources": staged["sources"],
            "stitch_tin": staged["stitch_tin"],
            **_engine.request_crs(identity),
            "crs_identity": identity["crs_identity"],
            "modifications": len(layers),
            "threads": int(threads),
            "max_working_bytes": int(max_working_mib) << 20,
        }
        if v2:
            request["modification_layers"] = layers
            if should_sample_terrain_boundaries:
                request["sample_terrain_boundaries"] = True
            if layers and version != "7.0.1":
                request["hecras_version"] = version
        if basis != BASIS_EXPORT:
            # Only sent when asked for, so export requests stay as before.
            request["basis"] = basis
        if extent is not None:
            request["extent"] = extent
        if downsample_factor != 1:
            source = staged["sources"][0]
            request["grid"], base_level = _stage_base_overview(info, source, work, downsample_factor)
            _source_identities(engine, [source, source["base_overview"]], crs, identity, timeout)
        request_path = work / "request.json"
        request_path.write_text(json.dumps(request, indent=1), encoding="utf-8")
        out_dir = work / "out"
        proc = _engine.run_engine(
            [str(engine), "effective-terrain", str(request_path), str(out_dir)],
            "effective-terrain", timeout,
        )
        if proc.returncode != 0:
            refusal = _engine.read_refusal(out_dir, proc.stderr)
            if refusal is not None:
                raise refusal
            raise FimEngineError(
                f"effective-terrain failed with exit {proc.returncode}: {proc.stderr.strip()[-2000:]}"
            )
        try:
            report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FimEngineError(f"effective-terrain wrote no readable report: {exc}") from exc
        produced = out_dir / "effective_terrain.tif"
        if report.get("status") != "complete" or not produced.is_file():
            raise FimEngineError(f"effective-terrain did not complete: {report.get('status')!r}")
        if _build_inputs(info) != inputs:
            raise FimEngineError("effective-terrain input changed during the build; nothing was published")
        method_id = _receipt_method(report, request["schema"])
        reported_basis = report.get("basis", BASIS_EXPORT)
        if reported_basis != basis:
            raise FimEngineError(
                f"effective-terrain reported basis {reported_basis!r} for a {basis!r} request"
            )
        if downsample_factor != 1 and report.get("grid") != request["grid"]:
            raise FimEngineError("effective-terrain reported an unexpected downsampled grid")
        if extent is not None:
            _verify_crop(produced, extent)
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "method_id": method_id,
            "basis": basis,
            "basis_rule_id": STORED_MAP_RULE_ID if basis == BASIS_STORED_MAP else None,
            "composition_rule_id": (
                engine_stored_map_composition(engine)
                if basis == BASIS_STORED_MAP and len(info["sources"]) > 1 else None
            ),
            "modification_layers": [
                {"name": layer["name"], "kind": layer["kind"], "priority": layer["priority"],
                 "features": len(layer["features"])}
                for layer in layers
            ],
            "hecras_version": version,
            "hecras_version_basis": version_basis,
            "terrain_hdf": str(info["terrain_hdf"]),
            "sources_in_priority_order": info["sources"],
            "priority_basis": info["priority_basis"],
            "stitch_tin": staged["stitch_tin"] is not None,
            "rasmap_checked": info["rasmap_checked"],
            "rasmap_warnings": info["rasmap_warnings"],
            "output": str(output_path),
            "crs": crs_record,
            "nodata": NODATA,
            "seconds": time.perf_counter() - started,
            # Size and mtime of the terrain HDF and each source as built, so a
            # consumer of this receipt can tell a stale effective terrain.
            "inputs": inputs,
            "engine_report": report,
        }
        if downsample_factor != 1:
            receipt.update(downsample_factor=downsample_factor, base_overview_level=base_level)
        if extent is not None:
            receipt["extent"] = extent
        receipt["engine_report"]["output"] = str(output_path)
        _publish(produced, output_path, receipt, work)
        is_published = True
        return receipt
    finally:
        if is_published or not any((work / name).exists() for name in ("previous.tif", "previous.json")):
            shutil.rmtree(work, ignore_errors=True)
