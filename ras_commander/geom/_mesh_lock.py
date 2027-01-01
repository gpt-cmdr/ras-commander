"""Validate a stored native mesh before setting both HEC-RAS lock flags."""

import os
import shutil
from pathlib import Path
from uuid import uuid4

import h5py
import numpy as np

from .._geometry_exclusion import GeometryExclusion, GeometryExclusionUnavailableError
from .._ras_text import _mark_descriptions, _split_ras_records
from ..fast_hdf import backend_scope, native_required, read_attr, read_typed, release_native_sessions
from ..LoggingConfig import get_logger
from ._preprocess_contract import (
    AREA, CELL_PRODUCTS, FACE_PRODUCTS, _mesh_binding_issues,
    _perimeter_serialization_matches, _topology_issues,
)
from .GeomStorage import GeomStorage

logger = get_logger(__name__)

# Allow 20 times Chippewa_2D's 5e-9 ft rounding, independent of coordinate magnitude.
_TEXT_TOLERANCE = 1e-7


def _decode(value):
    if isinstance(value, str):
        value = value.encode("utf-8", "surrogateescape")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("cp1252")


def _points_match(native, text):
    return native.shape == text.shape and np.all(np.abs(native - text) <= _TEXT_TOLERANCE)


def _matches_ring(native, ring):
    import shapely

    if _perimeter_serialization_matches(native, ring, max_rounding=_TEXT_TOLERANCE):
        return True
    if not (_points_match(native, ring) or _points_match(native[::-1], ring)):
        return False
    for outline in (native, ring):
        if shapely.Polygon(outline).is_valid:
            continue
        # A keyhole traces both sides of a cut to a hole in a single polygon.
        domain = shapely.build_area(shapely.node(shapely.LineString(outline)))
        if not isinstance(domain, shapely.Polygon) or not domain.interiors:
            return False
    return True


def _check_area(group, area, index, row, block, info):
    name = info["header"]["name"]
    issues = _topology_issues(area)
    if issues:
        raise ValueError(f"Incomplete mesh for {name}: {issues[0]}")
    # RAS Mapper can save just the mesh. A partial set of products is suspect.
    if any(key in area for key in CELL_PRODUCTS + FACE_PRODUCTS):
        for keys, size, width in ((CELL_PRODUCTS, len(area["Cells Center Coordinate"]), 2),
                                  (FACE_PRODUCTS, len(area["Faces Cell Indexes"]), 4)):
            for key in keys:
                data = area[key]
                if key.endswith(" Values"):
                    if not data.size or data.shape[1:] != (width,):
                        raise ValueError(f"Incomplete mesh for {name}: {key}")
                elif key.endswith(" Info"):
                    ranges = read_typed(data)
                    if (ranges.shape != (size, 2) or np.any(ranges < 0)
                            or not np.array_equal(ranges[:, 0], np.cumsum(ranges[:, 1]) - ranges[:, 1])
                            or ranges[:, 1].sum() != len(area[key[:-4] + "Values"])):
                        raise ValueError(f"Incomplete mesh for {name}: {key} ranges")
                elif data.shape != (size,):
                    raise ValueError(f"Incomplete mesh for {name}: {key}")

    pos = info["points_idx"]
    if pos is None or info["surface_line_idx"] is None:
        raise ValueError(f"Missing computation points or perimeter for {name}")
    count = int(block[pos].split("=")[1])
    start, length = read_typed(group["Cell Info"])[index, :2]
    if count <= 0 or start < 0 or length != count or row["Cell Count"] != count:
        raise ValueError(f"Cell count differs for {name}")
    points, _ = GeomStorage._read_2d_text_coordinates(block, pos + 1, count, name)
    seeds = read_typed(group["Cell Points"], slice(int(start), int(start) + count))
    if not _points_match(seeds, np.asarray(points)):
        raise ValueError(f"Computation points differ from the stored mesh for {name}")

    ring = np.asarray(GeomStorage._parse_surface_line_coords(block, info))
    start, length = read_typed(group["Polygon Info"])[index, :2]
    polygon = read_typed(group["Polygon Points"], slice(int(start), int(start + length)))
    perimeter = read_typed(area["Perimeter"])
    if (start < 0 or len(ring) != int(block[info["surface_line_idx"]].split("=")[1])
            or not _matches_ring(polygon, ring) or not _matches_ring(perimeter, ring)):
        raise ValueError(f"Perimeter differs from the stored mesh for {name}")
    issues = _mesh_binding_issues(area, seeds, perimeter)
    if issues:
        raise ValueError(f"Invalid mesh for {name}: {issues[0]}")
    stamp = info["points_time_idx"]
    date = _decode(read_attr(area, "Data Date", b""))
    authored = block[stamp].split("=", 1)[1] if stamp is not None else ""
    if "".join(date.split()).casefold() != "".join(authored.split()).casefold():
        logger.warning("Points and perimeter dates differ for %s. Keeping the matching stored mesh.", name)


def _prepare(hdf, lines, names):
    records = ["" if hidden else line for line, hidden in _mark_descriptions(lines)]
    areas = {}
    for start, _, block in GeomStorage._iter_storage_area_blocks(records):
        info = GeomStorage._inspect_storage_area_block(block)
        if info["is_2d"]:
            name = info["header"]["name"]
            if name in areas or not name or "/" in name:
                raise ValueError(f"Ambiguous 2D flow area name {name!r}")
            areas[name] = start, block, info
    targets = set(areas) if names is None else {names} if isinstance(names, str) else set(names)
    if not targets:
        raise ValueError("No matching 2D flow areas to lock")
    if targets - areas.keys():
        raise ValueError(f"No matching 2D flow areas for {targets - areas.keys()}")

    title = next((r.split("=", 1)[1].strip() for r in records if r.startswith("Geom Title=")), "")
    geometry = hdf["Geometry"]
    if not title or title != _decode(read_attr(geometry, "Title", b"")).strip() or "Plan Data" in hdf:
        raise ValueError("Geometry HDF does not match the geometry title or is a plan HDF")
    # Complete Geometry describes the whole geometry, including unselected areas.
    group = hdf[AREA]
    table = group["Attributes"]
    if table.ndim != 1 or ("Locked" in (table.dtype.names or ()) and table.dtype["Locked"] != "u1"):
        raise ValueError("Invalid 2D flow area Attributes table")
    rows = read_typed(table)
    labels = {_decode(n).strip(): i for i, n in enumerate(rows["Name"])}
    if len(labels) != len(rows) or labels.keys() - areas.keys():
        raise ValueError("Geometry HDF and text have different 2D flow areas")
    # HEC-RAS can omit an empty area or keep a zero-cell row.
    for name, (_, block, info) in areas.items():
        if name in labels and name not in targets:
            continue
        pos = info["points_idx"]
        if pos is not None and int(block[pos].split("=")[1]) != 0:
            if name not in labels:
                raise ValueError("Geometry HDF and text have different 2D flow areas")
            continue
        if name in labels:
            index = labels[name]
            if rows[index]["Cell Count"] or read_typed(group["Cell Info"], (index, 1)):
                raise ValueError(f"Cell count differs for {name}")
        if name in targets:
            logger.warning("Leaving 2D flow area %s unchanged because it has no cells.", name)
            targets.remove(name)
    if not targets:
        raise ValueError("No selected 2D flow area has a mesh to lock")
    indexes = []
    for name in sorted(targets, key=lambda n: areas[n][0], reverse=True):
        start, block, info = areas[name]
        index = labels[name]
        # Older HDFs can use a CP1252 byte string for the group link.
        area = group[name] if name in group else group[bytes(rows[index]["Name"]).strip()]
        legacy = isinstance(area.name, bytes) and not native_required()
        with backend_scope("python" if legacy else "auto"):
            _check_area(group, area, index, rows[index], block, info)
        indexes.append(index)
        keys = [i for i, line in enumerate(block) if line.startswith("2D Locked=")]
        if len(keys) > 1:
            raise ValueError(f"Duplicate 2D Locked keys for {name}")
        if not info["settings"]["locked"]:
            pos = keys[0] if keys else info["is2d_line_idx"]
            ending = block[pos][len(block[pos].rstrip("\r\n")):]
            at = start + pos if keys else start + pos + 1
            if not keys and not ending:
                lines[at - 1] += block[0][len(block[0].rstrip("\r\n")):]
            lines[at:at + len(keys)] = ["2D Locked=-1" + ending]
    return rows, indexes


def _set_flags(path, rows, indexes):
    with h5py.File(path, "r+") as hdf:
        group = hdf[AREA]
        table = group["Attributes"]
        if table.file != hdf or table.external or table.is_virtual:
            raise ValueError("Expected a local 2D flow area Attributes table")
        if "Locked" in rows.dtype.names:
            rows["Locked"][indexes] = 1
            table[...] = rows
            return
        # Older versions lack this member. Keep every original column and attribute.
        fields = [(n, rows.dtype[n]) for n in rows.dtype.names]
        fields.insert(1, ("Locked", "u1"))
        new = np.zeros(rows.shape, dtype=fields)
        for name in rows.dtype.names:
            new[name] = rows[name]
        new["Locked"][indexes] = 1
        replacement = group.create_dataset(
            None, data=new, chunks=table.chunks, maxshape=table.maxshape,
            compression=table.compression, compression_opts=table.compression_opts,
            shuffle=table.shuffle, fletcher32=table.fletcher32, scaleoffset=table.scaleoffset,
        )
        for key in table.attrs:
            value = read_attr(table, key)
            replacement.attrs.create(key, value, dtype=table.attrs.get_id(key).dtype)
        del group["Attributes"]
        group["Attributes"] = replacement


def lock_mesh(geom, names):
    geom.stat()  # Fail before creating a lock file. Recheck under the lock below.
    hdf = geom.with_name(geom.name + ".hdf")
    if not hdf.is_file():
        raise FileNotFoundError(f"Missing geometry HDF: {hdf}")
    try:
        with GeometryExclusion(geom.parent, geom.stem, geom.suffix[1:], owner="GeomStorage.lock_2d_mesh"):
            return _lock_mesh(geom, hdf, names)
    except GeometryExclusionUnavailableError as exc:
        if isinstance(exc.__cause__, PermissionError):
            raise PermissionError(str(exc)) from exc
        raise OSError(str(exc)) from exc


def _lock_mesh(geom, hdf, names):
    before = [p.stat() for p in (geom, hdf)]
    original = geom.read_bytes()
    text = _decode(original)
    encoding = "utf-8" if text.encode() == original else "cp1252"
    lines = _split_ras_records(text)
    try:
        with h5py.File(hdf, "r") as source:
            rows, indexes = _prepare(source, lines, names)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError(f"Incomplete geometry HDF or mesh in {hdf.name}: {exc}") from exc
    finally:
        release_native_sessions(hdf)
    updated = "".join(lines).encode(encoding)
    if updated == original and "Locked" in rows.dtype.names and np.all(rows["Locked"][indexes] == 1):
        return geom

    if os.name == "nt" and any(not os.access(path, os.W_OK) for path in (geom, hdf)):
        raise PermissionError(f"Read-only geometry or HDF for {geom.name}")
    # On Windows mkdtemp retries ACL failures as if the name were taken.
    saved = geom.with_name(f"{geom.name}.{uuid4().hex}.bak")
    tmp = saved.with_suffix(".tmp")
    tmp.mkdir()
    replaced = []
    try:
        staged, compiled = tmp / geom.name, tmp / hdf.name
        staged.write_bytes(updated)
        shutil.copystat(geom, staged)
        shutil.copy2(hdf, compiled)
        try:
            _set_flags(compiled, rows, indexes)
        finally:
            release_native_sessions(compiled)
        backup = tmp / "originals"
        backup.mkdir()
        for path in (geom, hdf):
            shutil.copy2(path, backup / path.name)
        for path, stat in zip((geom, hdf), before):
            current = path.stat()
            if (current.st_mtime_ns, current.st_size) != (stat.st_mtime_ns, stat.st_size):
                raise ValueError(f"{path.name} changed while locking the mesh")
        for src, dest in ((staged, geom), (compiled, hdf)):
            os.replace(src, dest)
            replaced.append(dest)
        backup.rename(saved)
        replaced.clear()
    except BaseException as error:
        try:
            while replaced:
                dest = replaced[-1]
                src = backup / dest.name
                # Keep the pair together until the last restore can move its original.
                os.replace(shutil.copy2(src, tmp) if len(replaced) > 1 else src, dest)
                replaced.pop()
        except BaseException as undo:
            raise OSError(f"{error}. Rollback failed: {undo}. Originals saved in {backup}") from error
        raise
    finally:
        if not replaced:
            shutil.rmtree(tmp)
    return geom
