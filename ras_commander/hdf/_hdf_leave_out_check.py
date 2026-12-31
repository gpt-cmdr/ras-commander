"""Independent check for HEC-RAS HDF5 leave-out copies.

Compares an original HEC-RAS result HDF5 file against a leave-out copy without
importing the writer or receiving any omission list from it. Derives allowed
omissions solely from the original file and ``_hdf_leave_out_table.json``, then
checks file creation properties, graph structure, hard-link equivalence classes
(both directions), reference counts, object comments, group/dataset creation
properties (including full ``PropDCID.equal`` checks for fill values), tracked
link/attribute order, exact encoded datatypes and dataspaces, committed datatype
identity, exact attribute raw bytes, allocated chunk sets with raw bytes and
filter masks, and bounded-memory streaming of contiguous/compact/scalar bytes
(< 200 MB).

Not compared, because h5py can't read them: ``link_phase_change`` and ``est_link_info`` of groups,
and in files with a version 2 or 3 superblock the node sizes ``sym_k`` and ``istore_k``. All of them
only tune how HDF5 stores its index.

Standalone CLI (stdlib, h5py, numpy only)::

    python _hdf_leave_out_check.py ORIGINAL.hdf OUTPUT.hdf [--table TABLE.json]

Exit codes: 0 equal (no findings), 1 findings reported, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO

import h5py
import numpy as np
from h5py import h5, h5a, h5d, h5g, h5l, h5o, h5p, h5s, h5t, h5z

HDF5_SIGNATURE = b"\x89HDF\r\n\x1a\n"
TABLE_SCHEMA = "ras-commander-hdf-leave-out-table/v1"
MARKER_SCHEMA = "ras-commander-hdf-left-out/v1"
MARKER_ATTR = "RAS Commander Left Out"
MARKER_ATTR_BYTES = MARKER_ATTR.encode("ascii")
TABLE_FILENAME = "_hdf_leave_out_table.json"
MAX_READ_BUFFER_BYTES = 32 << 20  # 32 MiB per file (~64 MiB total, well below 200 MB)
MAX_FINDINGS = 500
_HADDR_UNDEF = (1 << 64) - 1
_MONTHS = (
    "January|February|March|April|May|June|"
    "July|August|September|October|November|December"
)
_VERSION_RE = re.compile(rf"^HEC-RAS (\d+(?:\.\d+)+) ({_MONTHS}) (\d{{4}})$")
_VALID_ROW_LABELS = frozenset({"times", "time", "time steps", "timesteps"})
_VALID_COL_LABELS = {
    "cells": frozenset({"cells", "cell"}),
    "faces": frozenset({"faces", "face"}),
}
_LEGACY_NO_LOCATION_SERIES = frozenset(
    {"Depth", "Water Surface", "Face Velocity", "Face Shear Stress", "Face Area", "Face Manning's n"}
)


def load_table(table_path: str | Path | None = None) -> dict[str, Any]:
    """Load and check the leave-out table JSON structure."""
    path = Path(table_path) if table_path is not None else Path(__file__).with_name(TABLE_FILENAME)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != TABLE_SCHEMA:
        raise ValueError(f"Unsupported leave-out table schema in {path.name}")
    if type(data.get("table_version")) is not int or data["table_version"] < 1:
        raise ValueError(f"Invalid table_version in {path.name}")
    if not isinstance(data.get("series_root"), str) or not data["series_root"].strip("/"):
        raise ValueError(f"Invalid series_root in {path.name}")
    dims = data.get("dimension_sources")
    if not isinstance(dims, dict) or not all(
        isinstance(dims.get(k), str) and dims[k].strip("/") for k in ("rows", "cells", "faces")
    ):
        raise ValueError(f"Missing or malformed dimension_sources in {path.name}")
    versions = data.get("versions")
    if not isinstance(versions, dict):
        raise ValueError(f"Malformed versions mapping in {path.name}")
    for ver_key, entry in versions.items():
        if not isinstance(ver_key, str) or not isinstance(entry, dict):
            raise ValueError(f"Malformed version entry {ver_key!r} in {path.name}")
        if entry.get("state") not in ("proven", "unproven"):
            raise ValueError(f"Invalid state for version {ver_key!r} in {path.name}")
        series = entry.get("series")
        if not isinstance(series, list) or not all(
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and bool(item["name"])
            and isinstance(item.get("stored_name"), str)
            and bool(item["stored_name"])
            and item.get("columns") in ("cells", "faces")
            for item in series
        ):
            raise ValueError(f"Malformed series list for version {ver_key!r} in {path.name}")
    return data


def _add(findings: list[str], message: str) -> None:
    if len(findings) < MAX_FINDINGS:
        findings.append(message)


def _fmt_path(parts: tuple[bytes, ...]) -> str:
    if not parts:
        return "/"
    return "/" + "/".join(p.decode("utf-8", errors="replace") for p in parts)


def _header(file: Path | BinaryIO) -> bytes:
    if isinstance(file, Path):
        with open(file, "rb") as fh:
            return fh.read(26)
    file.seek(0)
    return file.read(26)


def _index_sizes(header: bytes) -> bytes:
    """The sizes of index nodes (``H5Pget_sym_k``, ``H5Pget_istore_k``), which h5py can't read."""
    version = header[8]
    return {0: header[16:20], 1: header[16:20] + header[24:26]}.get(version, b"")


def _obj_addr(oid: Any) -> int | None:
    addr = int(h5o.get_info(oid).addr)
    return None if addr in (0, _HADDR_UNDEF) else addr


def _safe_numpy_dtype(tid: h5t.TypeID) -> np.dtype[Any] | None:
    try:
        return tid.dtype
    except (TypeError, ValueError):
        return None


def _find_vlen_or_ref(tid: h5t.TypeID) -> str | None:
    """Return a description if ``tid`` contains any variable-length type or reference."""
    cls = tid.get_class()
    if cls == h5t.VLEN:
        return "variable-length sequence type"
    if cls == h5t.REFERENCE:
        return "object or region reference type"
    if cls == h5t.STRING and tid.is_variable_str():
        return "variable-length string type"
    if cls == h5t.COMPOUND:
        for i in range(tid.get_nmembers()):
            with closing(tid.get_member_type(i)) as mt:
                reason = _find_vlen_or_ref(mt)
                if reason is not None:
                    return f"compound member {i} has {reason}"
    elif cls in (h5t.ARRAY, h5t.ENUM):
        with closing(tid.get_super()) as st:
            reason = _find_vlen_or_ref(st)
            if reason is not None:
                return f"nested {reason}"
    if tid.detect_class(h5t.VLEN):
        return "variable-length type"
    if tid.detect_class(h5t.REFERENCE):
        return "object or region reference type"
    return None


def _list_links(gid: h5g.GroupID, link_crt_order: int) -> list[tuple[bytes, int, int]]:
    names: list[bytes] = []
    idx_type = h5.INDEX_CRT_ORDER if (link_crt_order & h5p.CRT_ORDER_TRACKED) else h5.INDEX_NAME
    gid.links.iterate(names.append, idx_type=idx_type, order=h5.ITER_INC)
    return [(n, int((li := gid.links.get_info(n)).type), int(li.cset)) for n in names]


def _list_attrs(oid: Any, attr_crt_order: int) -> list[bytes]:
    idx_type = h5.INDEX_CRT_ORDER if (attr_crt_order & h5p.CRT_ORDER_TRACKED) else h5.INDEX_NAME
    out: list[bytes] = []
    for i in range(h5a.get_num_attrs(oid)):
        with closing(h5a.open(oid, index=i, index_type=idx_type, order=h5.ITER_INC)) as aid:
            out.append(aid.get_name())
    return out


def _open_by_parts(root_gid: h5g.GroupID, parts: Sequence[bytes]) -> Any | None:
    """Open a hard-linked object step by step from ``root_gid``; caller closes returned ID."""
    cur: Any = root_gid
    owned = False
    for idx, comp in enumerate(parts):
        if not cur.links.exists(comp) or cur.links.get_info(comp).type != h5l.TYPE_HARD:
            if owned:
                cur.close()
            return None
        nxt = h5o.open(cur, comp)
        if owned:
            cur.close()
        cur, owned = nxt, True
        if idx < len(parts) - 1 and h5o.get_info(cur).type != h5o.TYPE_GROUP:
            cur.close()
            return None
    return cur if owned else None


def _read_attr_raw(oid: Any, name: bytes) -> tuple[bytes, bytes, bytes, int, bool, int | None, str | None]:
    ai = h5a.get_info(oid, name)
    with closing(h5a.open(oid, name)) as aid, closing(aid.get_type()) as tid, closing(aid.get_space()) as sid:
        vlen_reason = _find_vlen_or_ref(tid)
        t_enc, s_enc = tid.encode(), sid.encode()
        committed = bool(tid.committed())
        ct_addr = _obj_addr(tid) if committed else None
        if vlen_reason is not None or sid.get_simple_extent_type() == h5s.NULL or sid.get_simple_extent_npoints() == 0:
            raw = b""
        else:
            buf = np.empty(int(tid.get_size()) * int(sid.get_simple_extent_npoints()), dtype=np.uint8)
            aid.read(buf, mtype=tid)
            raw = buf.tobytes()
        return t_enc, s_enc, raw, int(ai.cset), committed, ct_addr, vlen_reason


def _read_single_fixed_str(oid: Any, name: bytes, *, allow_len1_array: bool = False) -> tuple[str | None, str | None]:
    if not h5a.exists(oid, name):
        return None, "missing"
    with closing(h5a.open(oid, name)) as aid, closing(aid.get_type()) as tid, closing(aid.get_space()) as sid:
        if tid.get_class() != h5t.STRING or tid.is_variable_str():
            return None, "not a fixed-length string"
        stype = sid.get_simple_extent_type()
        if stype == h5s.SCALAR:
            pass
        elif allow_len1_array and stype == h5s.SIMPLE and sid.get_simple_extent_dims() == (1,):
            pass
        else:
            return None, "not a single text value"
        buf = np.empty(int(tid.get_size()), dtype=np.uint8)
        aid.read(buf, mtype=tid)
        raw = buf.tobytes()
        if tid.get_strpad() == h5t.STR_NULLTERM:
            nul = raw.find(b"\x00")
            if nul != -1:
                raw = raw[:nul]
        elif tid.get_strpad() == h5t.STR_SPACEPAD:
            raw = raw.rstrip(b" ")
        else:
            raw = raw.rstrip(b"\x00")
        try:
            return raw.decode("utf-8"), None
        except UnicodeDecodeError:
            return None, "not valid UTF-8"


def _parse_file_version(root_gid: h5g.GroupID) -> tuple[str | None, str | None]:
    text, err = _read_single_fixed_str(root_gid, b"File Version")
    if err is not None or text is None:
        return None, f"root attribute 'File Version' is {err}"
    cleaned = text.strip()
    m = _VERSION_RE.match(cleaned)
    if m is None:
        return None, f"root attribute 'File Version' ({cleaned!r}) does not match 'HEC-RAS <version> <Month> <YYYY>'"
    return m.group(1), None


def _read_expected_rows(root_gid: h5g.GroupID, rows_path: str) -> tuple[int | None, str | None]:
    parts = tuple(p.encode("utf-8") for p in rows_path.strip("/").split("/"))
    oid = _open_by_parts(root_gid, parts)
    if oid is None:
        return None, f"original /{rows_path}: Time dataset missing"
    with closing(oid):
        if h5o.get_info(oid).type != h5o.TYPE_DATASET:
            return None, f"original /{rows_path}: Time path is not a dataset"
        with closing(oid.get_space()) as sid, closing(oid.get_type()) as tid:
            if sid.get_simple_extent_type() != h5s.SIMPLE:
                return None, f"original /{rows_path}: Time dataset is not 1D"
            dims = sid.get_simple_extent_dims()
            if len(dims) != 1 or dims[0] < 1:
                return None, f"original /{rows_path}: Time shape {dims} invalid"
            np_dt = _safe_numpy_dtype(tid)
            if tid.get_class() not in (h5t.FLOAT, h5t.INTEGER) or np_dt is None or np_dt.kind not in "iuf":
                return None, f"original /{rows_path}: Time dataset is not numeric"
            return int(dims[0]), None


def _read_geom_count(root_gid: h5g.GroupID, template: str, area: str, col_kind: str) -> tuple[int | None, str | None]:
    g_path = template.replace("{area}", area)
    oid = _open_by_parts(root_gid, tuple(p.encode("utf-8") for p in g_path.strip("/").split("/")))
    if oid is None:
        return None, f"geometry count for {col_kind!r} missing at /{g_path}"
    with closing(oid):
        if h5o.get_info(oid).type != h5o.TYPE_DATASET:
            return None, f"/{g_path} is not a dataset"
        with closing(oid.get_space()) as sid, closing(oid.get_type()) as tid:
            if sid.get_simple_extent_type() != h5s.SIMPLE:
                return None, f"/{g_path} is not a 2D geometry table"
            dims = sid.get_simple_extent_dims()
            if len(dims) != 2 or dims[1] != 2 or dims[0] < 1:
                return None, f"/{g_path} has shape {dims}, expected (N, 2)"
            np_dt = _safe_numpy_dtype(tid)
            if col_kind == "faces":
                if tid.get_class() != h5t.INTEGER or np_dt is None or np_dt.kind not in "iu":
                    return None, f"/{g_path} must have an integer datatype"
            else:
                if tid.get_class() not in (h5t.FLOAT, h5t.INTEGER) or np_dt is None or np_dt.kind not in "iuf":
                    return None, f"/{g_path} must have a numeric datatype"
            return int(dims[0]), None


def _check_single_file_safety(h: h5py.File, label: str, findings: list[str]) -> bool:
    """Walk one file by object address (3-color DFS) to catch cycles, bad links, vlen/ref, storage, filters."""
    ok = True
    with closing(h5g.open(h.id, b"/")) as root_gid:
        root_addr = _obj_addr(root_gid)
        if root_addr is None:
            _add(findings, f"{label} /: object address unavailable")
            return False
        gray: set[int] = set()
        black: set[int] = set()

        def _check_attrs(oid: Any, path_str: str) -> None:
            nonlocal ok
            for i in range(h5a.get_num_attrs(oid)):
                with closing(h5a.open(oid, index=i, index_type=h5.INDEX_NAME, order=h5.ITER_INC)) as aid:
                    aname_b = aid.get_name()
                    try:
                        aname = aname_b.decode("utf-8")
                    except UnicodeDecodeError:
                        ok = False
                        _add(findings, f"{label} {path_str}: attribute name {aname_b!r} is not valid UTF-8")
                        aname = aname_b.decode("utf-8", errors="replace")
                    if b"\x00" in aname_b:
                        ok = False
                        _add(findings, f"{label} {path_str}: attribute name {aname_b!r} contains NUL byte")
                    with closing(aid.get_type()) as tid:
                        reason = _find_vlen_or_ref(tid)
                        if reason is not None:
                            ok = False
                            _add(findings, f"{label} {path_str} @{aname}: {reason}")

        def _dfs(gid: h5g.GroupID, addr: int, parts: tuple[bytes, ...]) -> None:
            nonlocal ok
            gray.add(addr)
            _check_attrs(gid, _fmt_path(parts))
            with closing(gid.get_create_plist()) as gcpl:
                link_ord = int(gcpl.get_link_creation_order())
            for name_b, ltype, _ in _list_links(gid, link_ord):
                c_parts = parts + (name_b,)
                c_str = _fmt_path(c_parts)
                try:
                    name_b.decode("utf-8")
                except UnicodeDecodeError:
                    ok = False
                    _add(findings, f"{label} {c_str}: link name {name_b!r} is not valid UTF-8")
                    continue
                if b"/" in name_b or b"\x00" in name_b:
                    ok = False
                    _add(findings, f"{label} {c_str}: link name {name_b!r} contains '/' or NUL")
                    continue
                if ltype != h5l.TYPE_HARD:
                    ok = False
                    _add(findings, f"{label} {c_str}: non-hard link (type {ltype})")
                    continue
                with closing(h5o.open(gid, name_b)) as oid:
                    info = h5o.get_info(oid)
                    c_addr = _obj_addr(oid)
                    if c_addr is None:
                        ok = False
                        _add(findings, f"{label} {c_str}: object address unavailable")
                        continue
                    if info.type == h5o.TYPE_GROUP:
                        if c_addr in gray:
                            ok = False
                            _add(findings, f"{label} {c_str}: hard-link cycle detected")
                            continue
                        if c_addr not in black:
                            _dfs(oid, c_addr, c_parts)
                    elif info.type == h5o.TYPE_DATASET:
                        if c_addr not in black:
                            black.add(c_addr)
                            _check_attrs(oid, c_str)
                            with closing(oid.get_type()) as tid:
                                reason = _find_vlen_or_ref(tid)
                                if reason is not None:
                                    ok = False
                                    _add(findings, f"{label} {c_str}: {reason}")
                            with closing(oid.get_create_plist()) as dcpl:
                                if dcpl.get_external_count() > 0:
                                    ok = False
                                    _add(findings, f"{label} {c_str}: external storage unsupported")
                                if dcpl.get_layout() == h5d.VIRTUAL:
                                    ok = False
                                    _add(findings, f"{label} {c_str}: virtual dataset unsupported")
                                nfilters = int(dcpl.get_nfilters())
                                if nfilters > 0:
                                    if not dcpl.all_filters_avail() or any(
                                        not h5z.filter_avail(dcpl.get_filter(fi)[0]) for fi in range(nfilters)
                                    ):
                                        ok = False
                                        _add(findings, f"{label} {c_str}: dataset uses an unavailable HDF5 filter")
                    elif info.type == h5o.TYPE_NAMED_DATATYPE:
                        if c_addr not in black:
                            black.add(c_addr)
                            _check_attrs(oid, c_str)
                            reason = _find_vlen_or_ref(oid)
                            if reason is not None:
                                ok = False
                                _add(findings, f"{label} {c_str}: committed datatype has {reason}")
                    else:
                        ok = False
                        _add(findings, f"{label} {c_str}: unsupported HDF5 object type {info.type}")
            gray.remove(addr)
            black.add(addr)

        _dfs(root_gid, root_addr, ())
    return ok


def _determine_allowed_omissions(
    orig: h5py.File, table: dict[str, Any], findings: list[str]
) -> tuple[set[int], dict[str, list[str]]]:
    """Derive allowed omitted object addresses and area->names solely from ``orig`` and ``table``."""
    allowed_addrs: set[int] = set()
    expected_areas: dict[str, list[str]] = {}
    with closing(h5g.open(orig.id, b"/")) as root_gid:
        if h5a.exists(root_gid, MARKER_ATTR_BYTES):
            _add(findings, f"original /: already has '{MARKER_ATTR}' attribute")
            return allowed_addrs, expected_areas
        version, ver_err = _parse_file_version(root_gid)
        if ver_err is not None or version is None:
            _add(findings, f"original /: {ver_err}")
            return allowed_addrs, expected_areas
        ver_entry = table["versions"].get(version)
        if not isinstance(ver_entry, dict):
            _add(findings, f"original /: HEC-RAS version {version!r} is not in leave-out table v{table['table_version']}")
            return allowed_addrs, expected_areas
        listed_map = {
            item["name"]: (item["columns"], item["stored_name"]) for item in ver_entry.get("series", [])
        }
        dim_sources = table["dimension_sources"]
        expected_rows, row_err = _read_expected_rows(root_gid, dim_sources["rows"])
        if row_err is not None or expected_rows is None:
            _add(findings, row_err or "original /: Time dataset invalid")
            return allowed_addrs, expected_areas

        sr_str = table["series_root"].strip("/")
        sr_oid = _open_by_parts(root_gid, tuple(p.encode("utf-8") for p in sr_str.split("/")))
        if sr_oid is None:
            _add(findings, f"original /{sr_str}: 2D series root group missing")
            return allowed_addrs, expected_areas
        with closing(sr_oid):
            if h5o.get_info(sr_oid).type != h5o.TYPE_GROUP:
                _add(findings, f"original /{sr_str}: 2D series root is not a group")
                return allowed_addrs, expected_areas
            with closing(sr_oid.get_create_plist()) as sr_gcpl:
                sr_lord = int(sr_gcpl.get_link_creation_order())
            seen_area_addrs: set[int] = set()
            for child_b, ltype, _ in _list_links(sr_oid, sr_lord):
                if ltype != h5l.TYPE_HARD:
                    continue
                area = child_b.decode("utf-8")
                with closing(h5o.open(sr_oid, child_b)) as area_oid:
                    if h5o.get_info(area_oid).type != h5o.TYPE_GROUP:
                        if area in listed_map:
                            _add(findings, f"original /{sr_str}/{area}: listed name sits directly under 2D Flow Areas")
                        continue
                    area_addr = _obj_addr(area_oid)
                    if area_addr is not None:
                        if area_addr in seen_area_addrs:
                            _add(findings, f"original /{sr_str}/{area}: duplicate hard-linked area group")
                            continue
                        seen_area_addrs.add(area_addr)
                    with closing(area_oid.get_create_plist()) as ag_gcpl:
                        ag_lord = int(ag_gcpl.get_link_creation_order())
                    geom_counts: dict[str, tuple[int | None, str | None]] = {}
                    for ser_b, sltype, _ in _list_links(area_oid, ag_lord):
                        if sltype != h5l.TYPE_HARD:
                            continue
                        ser = ser_b.decode("utf-8")
                        if ser not in listed_map:
                            continue
                        col_kind, expected_stored_name = listed_map[ser]
                        s_path = f"/{sr_str}/{area}/{ser}"
                        with closing(h5o.open(area_oid, ser_b)) as s_oid:
                            s_info = h5o.get_info(s_oid)
                            if s_info.type != h5o.TYPE_DATASET:
                                _add(findings, f"original {s_path}: listed name is not a dataset")
                                continue
                            if int(s_info.rc) != 1:
                                _add(findings, f"original {s_path}: listed series has {int(s_info.rc)} hard links (expected 1)")
                                continue
                            if col_kind not in geom_counts:
                                geom_counts[col_kind] = _read_geom_count(root_gid, dim_sources[col_kind], area, col_kind)
                            expected_cols, g_err = geom_counts[col_kind]
                            if g_err is not None or expected_cols is None:
                                _add(findings, f"original {s_path}: {g_err}")
                                continue
                            with closing(s_oid.get_space()) as dsid, closing(s_oid.get_type()) as dtid:
                                stype = dsid.get_simple_extent_type()
                                ddims = dsid.get_simple_extent_dims() if stype == h5s.SIMPLE else ()
                                tcls = dtid.get_class()
                                np_dt = _safe_numpy_dtype(dtid)
                            if ddims == (1, expected_cols) and expected_rows != 1 and s_oid.get_storage_size() == 0:
                                continue  # one row that was never written: it has to stay
                            if stype != h5s.SIMPLE or ddims != (expected_rows, expected_cols):
                                _add(findings, f"original {s_path}: shape {ddims} != expected {(expected_rows, expected_cols)}")
                                continue
                            if tcls != h5t.FLOAT or np_dt is None or np_dt.kind != "f":
                                _add(findings, f"original {s_path}: listed series must be a floating-point dataset")
                                continue

                            loc_text, loc_err = _read_single_fixed_str(s_oid, b"Location", allow_len1_array=True)
                            if loc_err == "missing":
                                if version != "5.0.7" or ser not in _LEGACY_NO_LOCATION_SERIES:
                                    _add(findings, f"original {s_path}: missing required Location attribute for HEC-RAS {version}")
                                    continue
                            elif loc_err is not None or loc_text is None:
                                _add(findings, f"original {s_path}: Location attribute malformed ({loc_err})")
                                continue
                            else:
                                valid_locs = ("Cells", "Cell") if col_kind == "cells" else ("Faces",)
                                if loc_text not in valid_locs:
                                    _add(findings, f"original {s_path}: Location={loc_text!r} contradicts {col_kind!r}")
                                    continue

                            name_text, name_err = _read_single_fixed_str(s_oid, b"Name", allow_len1_array=True)
                            if name_err == "missing":
                                if version != "5.0.7" or ser not in _LEGACY_NO_LOCATION_SERIES:
                                    _add(findings, f"original {s_path}: missing required Name attribute for HEC-RAS {version}")
                                    continue
                            elif name_err is not None or name_text is None:
                                _add(findings, f"original {s_path}: Name attribute malformed ({name_err})")
                                continue
                            elif name_text != expected_stored_name:
                                _add(
                                    findings,
                                    f"original {s_path}: Name={name_text!r} contradicts expected {expected_stored_name!r}",
                                )
                                continue

                            rows_text, rows_err = _read_single_fixed_str(s_oid, b"Rows", allow_len1_array=True)
                            if rows_err != "missing":
                                if rows_err is not None or rows_text is None or rows_text.strip().lower() not in _VALID_ROW_LABELS:
                                    _add(findings, f"original {s_path}: Rows attribute ({rows_text!r}, {rows_err}) contradicts time axis")
                                    continue

                            cols_text, cols_err = _read_single_fixed_str(s_oid, b"Columns", allow_len1_array=True)
                            if cols_err != "missing":
                                if cols_err is not None or cols_text is None or cols_text.strip().lower() not in _VALID_COL_LABELS[col_kind]:
                                    _add(findings, f"original {s_path}: Columns attribute ({cols_text!r}, {cols_err}) contradicts {col_kind!r}")
                                    continue

                            s_addr = _obj_addr(s_oid)
                            if s_addr is not None:
                                allowed_addrs.add(s_addr)
                                expected_areas.setdefault(area, []).append(ser)
    expected_areas = {a: sorted(ns) for a, ns in sorted(expected_areas.items())}
    if not allowed_addrs and not findings:
        _add(findings, "original /: no listed series are eligible to be left out")
    return allowed_addrs, expected_areas


def _compare_fcpl(orig: h5py.File, out: h5py.File, findings: list[str]) -> None:
    with closing(orig.id.get_create_plist()) as sf, closing(out.id.get_create_plist()) as of:
        if sf.get_userblock() != 0:
            _add(findings, f"original /: non-zero user block ({sf.get_userblock()} bytes)")
        if of.get_userblock() != 0:
            _add(findings, f"output /: non-zero user block ({of.get_userblock()} bytes)")
        for name, sv, ov in (
            ("version", sf.get_version(), of.get_version()),
            ("sizes", sf.get_sizes(), of.get_sizes()),
            ("userblock", sf.get_userblock(), of.get_userblock()),
            ("file_space_strategy", sf.get_file_space_strategy(), of.get_file_space_strategy()),
            ("file_space_page_size", sf.get_file_space_page_size(), of.get_file_space_page_size()),
            ("obj_track_times", sf.get_obj_track_times(), of.get_obj_track_times()),
        ):
            if sv != ov:
                _add(findings, f"/: file creation property {name} differs ({sv!r} vs {ov!r})")


def _compare_gcpl(
    path_str: str, s_gid: h5g.GroupID, o_gid: h5g.GroupID, findings: list[str]
) -> tuple[int, int, int, int]:
    with closing(s_gid.get_create_plist()) as sg, closing(o_gid.get_create_plist()) as og:
        s_lo, o_lo = int(sg.get_link_creation_order()), int(og.get_link_creation_order())
        s_ao, o_ao = int(sg.get_attr_creation_order()), int(og.get_attr_creation_order())
        for name, sv, ov in (
            ("link_creation_order", s_lo, o_lo),
            ("attr_creation_order", s_ao, o_ao),
            ("attr_phase_change", sg.get_attr_phase_change(), og.get_attr_phase_change()),
            ("obj_track_times", sg.get_obj_track_times(), og.get_obj_track_times()),
        ):
            if sv != ov:
                _add(findings, f"{path_str}: group creation property {name} differs ({sv!r} vs {ov!r})")
        return s_lo, o_lo, s_ao, o_ao


def _compare_marker_attr(
    out_root: h5g.GroupID,
    table: dict[str, Any],
    expected_areas: dict[str, list[str]],
    findings: list[str],
) -> None:
    if not h5a.exists(out_root, MARKER_ATTR_BYTES):
        _add(findings, f"output /: missing required root attribute '{MARKER_ATTR}'")
        return
    with closing(h5a.open(out_root, MARKER_ATTR_BYTES)) as aid, closing(aid.get_type()) as tid, closing(aid.get_space()) as sid:
        if tid.get_class() != h5t.STRING or tid.is_variable_str():
            _add(findings, f"output / @{MARKER_ATTR}: must be a fixed-length string")
            return
        if tid.get_cset() != h5t.CSET_UTF8:
            _add(findings, f"output / @{MARKER_ATTR}: must use UTF-8 character set")
            return
        if sid.get_simple_extent_type() != h5s.SCALAR:
            _add(findings, f"output / @{MARKER_ATTR}: must be a scalar attribute")
            return
        buf = np.empty(int(tid.get_size()), dtype=np.uint8)
        aid.read(buf, mtype=tid)
        raw = buf.tobytes()
        if tid.get_strpad() == h5t.STR_NULLTERM:
            nul = raw.find(b"\x00")
            if nul != -1:
                raw = raw[:nul]
        elif tid.get_strpad() == h5t.STR_SPACEPAD:
            raw = raw.rstrip(b" ")
        else:
            raw = raw.rstrip(b"\x00")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        _add(findings, f"output / @{MARKER_ATTR}: invalid UTF-8 JSON ({exc})")
        return
    expected_keys = {"schema", "table_version", "library_version", "areas"}
    if not isinstance(data, dict) or set(data.keys()) != expected_keys:
        _add(findings, f"output / @{MARKER_ATTR}: malformed JSON keys")
        return
    if data["schema"] != MARKER_SCHEMA:
        _add(findings, f"output / @{MARKER_ATTR}: schema {data['schema']!r} != {MARKER_SCHEMA!r}")
    if data["table_version"] != table["table_version"]:
        _add(findings, f"output / @{MARKER_ATTR}: table_version {data['table_version']!r} != {table['table_version']!r}")
    if not isinstance(data["library_version"], str) or not data["library_version"].strip():
        _add(findings, f"output / @{MARKER_ATTR}: library_version must be a non-empty string")
    if data["areas"] != expected_areas:
        _add(findings, f"output / @{MARKER_ATTR}: areas {data['areas']!r} != expected {expected_areas!r}")


def _compare_attrs(
    path_str: str,
    s_oid: Any,
    o_oid: Any,
    s_ao: int,
    o_ao: int,
    is_root: bool,
    s_to_o: dict[int, int],
    findings: list[str],
) -> None:
    s_names = _list_attrs(s_oid, s_ao)
    o_names = _list_attrs(o_oid, o_ao)
    expected_o = s_names + [MARKER_ATTR_BYTES] if is_root else s_names
    s_set, o_set = set(expected_o), set(o_names)
    for m in sorted(s_set - o_set):
        _add(findings, f"{path_str}: missing attribute {m.decode('utf-8', errors='replace')!r}")
    for e in sorted(o_set - s_set):
        _add(findings, f"{path_str}: unexpected attribute {e.decode('utf-8', errors='replace')!r}")
    if (s_ao & h5p.CRT_ORDER_TRACKED) and (o_ao & h5p.CRT_ORDER_TRACKED) and s_set == o_set and expected_o != o_names:
        _add(findings, f"{path_str}: tracked attribute creation order differs")
    for name in s_names:
        if name not in o_set:
            continue
        aname = name.decode("utf-8", errors="replace")
        s_te, s_se, s_raw, s_cset, s_com, s_cta, s_vr = _read_attr_raw(s_oid, name)
        o_te, o_se, o_raw, o_cset, o_com, o_cta, o_vr = _read_attr_raw(o_oid, name)
        if s_vr is not None or o_vr is not None:
            _add(findings, f"{path_str} @{aname}: unsupported variable-length or reference attribute")
            continue
        if s_cset != o_cset:
            _add(findings, f"{path_str} @{aname}: attribute name encoding differs ({s_cset} vs {o_cset})")
        if s_te != o_te:
            _add(findings, f"{path_str} @{aname}: encoded attribute datatype differs")
        if s_com != o_com:
            _add(findings, f"{path_str} @{aname}: committed datatype status differs ({s_com} vs {o_com})")
        elif s_com and s_cta is not None and o_cta is not None and s_to_o.get(s_cta) != o_cta:
            _add(findings, f"{path_str} @{aname}: committed datatype object identity differs")
        if s_se != o_se:
            _add(findings, f"{path_str} @{aname}: encoded attribute dataspace differs")
        if s_raw != o_raw:
            _add(findings, f"{path_str} @{aname}: attribute raw value bytes differ")


def _fill_value_bytes(dcpl: h5p.PropDCID, tid: h5t.TypeID) -> tuple[int, bytes | None]:
    defined = int(dcpl.fill_value_defined())
    if defined == h5d.FILL_VALUE_UNDEFINED:
        return defined, None
    try:
        arr = np.zeros((), dtype=tid.dtype)
        dcpl.get_fill_value(arr)
        return defined, arr.tobytes()
    except (TypeError, ValueError, RuntimeError):
        return defined, None


def _compare_dcpl(
    path_str: str,
    s_did: h5d.DatasetID,
    o_did: h5d.DatasetID,
    s_tid: h5t.TypeID,
    o_tid: h5t.TypeID,
    findings: list[str],
) -> tuple[int, int, int]:
    with closing(s_did.get_create_plist()) as sd, closing(o_did.get_create_plist()) as od:
        s_layout, o_layout = int(sd.get_layout()), int(od.get_layout())
        s_ao, o_ao = int(sd.get_attr_creation_order()), int(od.get_attr_creation_order())
        if s_layout != o_layout:
            _add(findings, f"{path_str}: dataset layout differs ({s_layout} vs {o_layout})")
        if s_layout == h5d.CHUNKED and o_layout == h5d.CHUNKED and sd.get_chunk() != od.get_chunk():
            _add(findings, f"{path_str}: chunk shape differs ({sd.get_chunk()} vs {od.get_chunk()})")
        s_nf, o_nf = int(sd.get_nfilters()), int(od.get_nfilters())
        if s_nf != o_nf:
            _add(findings, f"{path_str}: filter count differs ({s_nf} vs {o_nf})")
        else:
            for i in range(s_nf):
                if sd.get_filter(i) != od.get_filter(i):
                    _add(findings, f"{path_str}: filter {i} differs ({sd.get_filter(i)!r} vs {od.get_filter(i)!r})")
        if _fill_value_bytes(sd, s_tid) != _fill_value_bytes(od, o_tid):
            _add(findings, f"{path_str}: fill value differs")
        if not sd.equal(od):
            _add(findings, f"{path_str}: dataset creation property list (DCPL) differs")
        for name, sv, ov in (
            ("fill_time", sd.get_fill_time(), od.get_fill_time()),
            ("alloc_time", sd.get_alloc_time(), od.get_alloc_time()),
            ("external_count", sd.get_external_count(), od.get_external_count()),
            ("attr_creation_order", s_ao, o_ao),
            ("attr_phase_change", sd.get_attr_phase_change(), od.get_attr_phase_change()),
            ("obj_track_times", sd.get_obj_track_times(), od.get_obj_track_times()),
            ("space_status", s_did.get_space_status(), o_did.get_space_status()),
        ):
            if sv != ov:
                _add(findings, f"{path_str}: dataset property {name} differs ({sv!r} vs {ov!r})")
        return s_layout, s_ao, o_ao


def _compare_chunked_data(
    path_str: str, s_did: h5d.DatasetID, o_did: h5d.DatasetID, findings: list[str]
) -> None:
    s_chunks: dict[tuple[int, ...], tuple[int, int]] = {}
    o_chunks: dict[tuple[int, ...], tuple[int, int]] = {}
    if s_did.get_num_chunks() > 0:
        s_did.chunk_iter(lambda ci: s_chunks.__setitem__(tuple(ci.chunk_offset), (int(ci.filter_mask), int(ci.size))))
    if o_did.get_num_chunks() > 0:
        o_did.chunk_iter(lambda ci: o_chunks.__setitem__(tuple(ci.chunk_offset), (int(ci.filter_mask), int(ci.size))))
    if set(s_chunks.keys()) != set(o_chunks.keys()):
        missing = len(set(s_chunks) - set(o_chunks))
        extra = len(set(o_chunks) - set(s_chunks))
        _add(findings, f"{path_str}: allocated chunk set differs (missing={missing}, extra={extra})")
        return
    for offset in sorted(s_chunks.keys()):
        s_fmask, s_raw = s_did.read_direct_chunk(offset)
        o_fmask, o_raw = o_did.read_direct_chunk(offset)
        if s_fmask != o_fmask:
            _add(findings, f"{path_str}: chunk {offset} filter_mask differs ({s_fmask} vs {o_fmask})")
            return
        if s_raw != o_raw:
            _add(findings, f"{path_str}: chunk {offset} raw stored bytes differ")
            return


def _iter_bounded_slabs(
    shape: tuple[int, ...], itemsize: int, max_bytes: int
) -> Iterator[tuple[tuple[int, ...], tuple[int, ...], int]]:
    ndim = len(shape)
    suffix = [1] * ndim
    for k in range(ndim - 2, -1, -1):
        suffix[k] = suffix[k + 1] * shape[k + 1]
    split_axis = next((k for k in range(ndim) if suffix[k] * itemsize <= max_bytes), ndim - 1)
    step = max(1, max_bytes // max(1, suffix[split_axis] * itemsize))

    def _rec(axis: int, prefix: tuple[int, ...]) -> Iterator[tuple[tuple[int, ...], tuple[int, ...], int]]:
        if axis == split_axis:
            tail = shape[axis + 1 :]
            tail0 = (0,) * len(tail)
            for pos in range(0, shape[axis], step):
                cnt = min(step, shape[axis] - pos)
                yield prefix + (pos,) + tail0, (1,) * len(prefix) + (cnt,) + tail, cnt * suffix[axis]
        else:
            for idx in range(shape[axis]):
                yield from _rec(axis + 1, prefix + (idx,))

    yield from _rec(0, ())


def _compare_unblocked_data(
    path_str: str,
    s_did: h5d.DatasetID,
    o_did: h5d.DatasetID,
    s_tid: h5t.TypeID,
    o_tid: h5t.TypeID,
    s_sid: h5s.SpaceID,
    findings: list[str],
) -> None:
    stype = s_sid.get_simple_extent_type()
    itemsize = int(s_tid.get_size())
    if stype == h5s.NULL or itemsize == 0:
        return
    if stype == h5s.SCALAR:
        s_buf = np.empty(itemsize, dtype=np.uint8)
        o_buf = np.empty(itemsize, dtype=np.uint8)
        s_did.read(h5s.ALL, h5s.ALL, s_buf, mtype=s_tid)
        o_did.read(h5s.ALL, h5s.ALL, o_buf, mtype=o_tid)
        if s_buf.tobytes() != o_buf.tobytes():
            _add(findings, f"{path_str}: scalar dataset bytes differ")
        return
    if int(s_sid.get_simple_extent_npoints()) == 0:
        return
    shape = tuple(int(d) for d in s_sid.get_simple_extent_dims())
    with closing(o_did.get_space()) as o_sid:
        for start, count, slab_pts in _iter_bounded_slabs(shape, itemsize, MAX_READ_BUFFER_BYTES):
            with closing(s_sid.copy()) as s_slab, closing(o_sid.copy()) as o_slab, closing(
                h5s.create_simple((slab_pts,))
            ) as mspace:
                s_slab.select_hyperslab(start, count)
                o_slab.select_hyperslab(start, count)
                s_buf = np.empty(slab_pts * itemsize, dtype=np.uint8)
                o_buf = np.empty(slab_pts * itemsize, dtype=np.uint8)
                s_did.read(mspace, s_slab, s_buf, mtype=s_tid)
                o_did.read(mspace, o_slab, o_buf, mtype=o_tid)
                if s_buf.tobytes() != o_buf.tobytes():
                    _add(findings, f"{path_str}: raw bytes differ at slice {start}")
                    return


def _compare_object(
    obj_parts: tuple[bytes, ...],
    orig_root: h5g.GroupID,
    out_root: h5g.GroupID,
    s_to_o: dict[int, int],
    findings: list[str],
) -> None:
    p_str = _fmt_path(obj_parts)
    is_root = len(obj_parts) == 0
    s_oid = orig_root if is_root else _open_by_parts(orig_root, obj_parts)
    o_oid = out_root if is_root else _open_by_parts(out_root, obj_parts)
    if s_oid is None or o_oid is None:
        if not is_root:
            if s_oid is not None:
                s_oid.close()
            if o_oid is not None:
                o_oid.close()
        _add(findings, f"{p_str}: object unreadable during comparison")
        return
    try:
        s_info, o_info = h5o.get_info(s_oid), h5o.get_info(o_oid)
        if s_info.type != o_info.type:
            _add(findings, f"{p_str}: HDF5 object type differs ({s_info.type} vs {o_info.type})")
            return
        if int(s_info.rc) != int(o_info.rc):
            _add(findings, f"{p_str}: hard-link reference count (rc) differs ({int(s_info.rc)} vs {int(o_info.rc)})")
        # Not h5o.get_comment: h5py 3.16 frees the memory before it reads the comment from it.
        name = b"/".join(obj_parts) or b"."
        s_cmt, o_cmt = orig_root.get_comment(name), out_root.get_comment(name)
        if s_cmt != o_cmt:
            _add(findings, f"{p_str}: object comment differs ({s_cmt!r} vs {o_cmt!r})")

        if s_info.type == h5o.TYPE_GROUP:
            with closing(s_oid.get_create_plist()) as sg, closing(o_oid.get_create_plist()) as og:
                s_ao, o_ao = int(sg.get_attr_creation_order()), int(og.get_attr_creation_order())
            _compare_attrs(p_str, s_oid, o_oid, s_ao, o_ao, is_root, s_to_o, findings)
        elif s_info.type == h5o.TYPE_NAMED_DATATYPE:
            if s_oid.encode() != o_oid.encode():
                _add(findings, f"{p_str}: encoded committed datatype differs")
            with closing(s_oid.get_create_plist()) as st, closing(o_oid.get_create_plist()) as ot:
                s_ao, o_ao = int(st.get_attr_creation_order()), int(ot.get_attr_creation_order())
                for name, sv, ov in (
                    ("attr_creation_order", s_ao, o_ao),
                    ("attr_phase_change", st.get_attr_phase_change(), ot.get_attr_phase_change()),
                    ("obj_track_times", st.get_obj_track_times(), ot.get_obj_track_times()),
                ):
                    if sv != ov:
                        _add(findings, f"{p_str}: committed datatype property {name} differs ({sv!r} vs {ov!r})")
            _compare_attrs(p_str, s_oid, o_oid, s_ao, o_ao, False, s_to_o, findings)
        elif s_info.type == h5o.TYPE_DATASET:
            with closing(s_oid.get_type()) as s_tid, closing(o_oid.get_type()) as o_tid, closing(
                s_oid.get_space()
            ) as s_sid, closing(o_oid.get_space()) as o_sid:
                type_ok = s_tid.encode() == o_tid.encode()
                if not type_ok:
                    _add(findings, f"{p_str}: encoded dataset datatype differs")
                s_com, o_com = bool(s_tid.committed()), bool(o_tid.committed())
                if s_com != o_com:
                    _add(findings, f"{p_str}: committed datatype status differs ({s_com} vs {o_com})")
                elif s_com:
                    s_cta, o_cta = _obj_addr(s_tid), _obj_addr(o_tid)
                    if s_cta is not None and o_cta is not None and s_to_o.get(s_cta) != o_cta:
                        _add(findings, f"{p_str}: committed datatype object identity differs")
                space_ok = s_sid.encode() == o_sid.encode()
                if not space_ok:
                    _add(findings, f"{p_str}: encoded dataset dataspace differs")
                layout, s_ao, o_ao = _compare_dcpl(p_str, s_oid, o_oid, s_tid, o_tid, findings)
                _compare_attrs(p_str, s_oid, o_oid, s_ao, o_ao, False, s_to_o, findings)
                if type_ok and space_ok:
                    if layout == h5d.CHUNKED:
                        _compare_chunked_data(p_str, s_oid, o_oid, findings)
                    elif layout in (h5d.CONTIGUOUS, h5d.COMPACT):
                        _compare_unblocked_data(p_str, s_oid, o_oid, s_tid, o_tid, s_sid, findings)
                    else:
                        _add(findings, f"{p_str}: unsupported dataset layout {layout}")
    finally:
        if not is_root:
            s_oid.close()
            o_oid.close()


def check(
    original: str | Path | BinaryIO,
    output: str | Path | BinaryIO,
    *,
    table_path: str | Path | None = None,
) -> list[str]:
    """Compare ``original`` and ``output`` (paths, or files open for reading) independently against the table.

    Returns a list of findings; an empty list means ``output`` matches ``original`` everywhere except for the table-allowed 2D series and the single
    ``RAS Commander Left Out`` root attribute.
    """
    findings: list[str] = []
    files: list[Path | BinaryIO] = []
    for label, file in (("original", original), ("output", output)):
        if hasattr(file, "read"):
            files.append(file)
            continue
        try:
            path = Path(file)
            is_file = path.is_file()
        except (TypeError, ValueError, OSError) as exc:
            return [f"invalid file path: {exc}"]
        if not is_file:
            return [f"{label} file not found: {path.name}"]
        files.append(path)
    orig_p, out_p = files
    try:
        table = load_table(table_path)
    except (OSError, ValueError) as exc:
        return [f"leave-out table unreadable: {exc}"]

    try:
        orig_header, out_header = _header(orig_p), _header(out_p)
        if not orig_header.startswith(HDF5_SIGNATURE):
            _add(findings, "original /: bytes before HDF5 signature (user block or non-HDF5 prefix)")
        if not out_header.startswith(HDF5_SIGNATURE):
            _add(findings, "output /: bytes before HDF5 signature (user block or non-HDF5 prefix)")
    except OSError as exc:
        return [f"cannot read HDF5 signature: {exc}"]

    try:
        orig = h5py.File(orig_p, "r")
    except OSError as exc:
        _add(findings, f"original /: cannot open as HDF5 ({exc})")
        return findings
    with orig:
        try:
            out = h5py.File(out_p, "r")
        except OSError as exc:
            _add(findings, f"output /: cannot open as HDF5 ({exc})")
            return findings
        with out:
            _compare_fcpl(orig, out, findings)
            if _index_sizes(orig_header) != _index_sizes(out_header):
                _add(findings, "/: file creation property sym_k or istore_k differs")
            if not _check_single_file_safety(orig, "original", findings) or not _check_single_file_safety(
                out, "output", findings
            ):
                return findings
            allowed_addrs, expected_areas = _determine_allowed_omissions(orig, table, findings)
            with closing(h5g.open(orig.id, b"/")) as orig_root, closing(h5g.open(out.id, b"/")) as out_root:
                _compare_marker_attr(out_root, table, expected_areas, findings)
                s_root_addr, o_root_addr = _obj_addr(orig_root), _obj_addr(out_root)
                if s_root_addr is None or o_root_addr is None:
                    _add(findings, "/: root object address unavailable")
                    return findings

                # Pass 1: traverse group DAG, verify links, object kinds, order, and address bijection
                s_to_o: dict[int, int] = {s_root_addr: o_root_addr}
                o_to_s: dict[int, int] = {o_root_addr: s_root_addr}
                matched: list[tuple[bytes, ...]] = [()]
                visited: set[int] = set()
                queue: list[tuple[tuple[bytes, ...], int]] = [((), s_root_addr)]

                while queue and len(findings) < MAX_FINDINGS:
                    g_parts, s_gaddr = queue.pop(0)
                    if s_gaddr in visited:
                        continue
                    visited.add(s_gaddr)
                    g_str = _fmt_path(g_parts)
                    s_gid = orig_root if not g_parts else _open_by_parts(orig_root, g_parts)
                    o_gid = out_root if not g_parts else _open_by_parts(out_root, g_parts)
                    if s_gid is None or o_gid is None:
                        if g_parts:
                            if s_gid is not None:
                                s_gid.close()
                            if o_gid is not None:
                                o_gid.close()
                        _add(findings, f"{g_str}: group disappeared during traversal")
                        continue
                    try:
                        if h5o.get_info(s_gid).type != h5o.TYPE_GROUP or h5o.get_info(o_gid).type != h5o.TYPE_GROUP:
                            _add(findings, f"{g_str}: HDF5 object type differs")
                            continue
                        s_lo, o_lo, _s_ao, _o_ao = _compare_gcpl(g_str, s_gid, o_gid, findings)
                        s_links, o_links = _list_links(s_gid, s_lo), _list_links(o_gid, o_lo)
                        o_map = {nm: (lt, cs) for nm, lt, cs in o_links}
                        kept_order: list[bytes] = []
                        kept_map: dict[bytes, tuple[int, int, int]] = {}
                        for nm, lt, s_cset in s_links:
                            if lt != h5l.TYPE_HARD:
                                continue
                            c_str = _fmt_path(g_parts + (nm,))
                            with closing(h5o.open(s_gid, nm)) as c_oid:
                                c_addr = _obj_addr(c_oid)
                                c_type = int(h5o.get_info(c_oid).type)
                            if c_addr is None:
                                _add(findings, f"{c_str}: object address unavailable")
                                continue
                            if c_addr in allowed_addrs:
                                if nm in o_map:
                                    _add(findings, f"{c_str}: allowed omitted series is still present")
                                continue
                            kept_order.append(nm)
                            kept_map[nm] = (c_addr, s_cset, c_type)
                            if nm not in o_map:
                                _add(findings, f"{c_str}: retained object missing in output")
                        for nm, _, _ in o_links:
                            if nm not in kept_map:
                                _add(findings, f"{_fmt_path(g_parts + (nm,))}: unexpected object in output")
                        if (
                            (s_lo & h5p.CRT_ORDER_TRACKED)
                            and (o_lo & h5p.CRT_ORDER_TRACKED)
                            and set(kept_order) == set(o_map)
                            and kept_order != [nm for nm, _, _ in o_links]
                        ):
                            _add(findings, f"{g_str}: tracked link creation order differs")
                        for nm in kept_order:
                            if nm not in o_map:
                                continue
                            c_parts = g_parts + (nm,)
                            c_str = _fmt_path(c_parts)
                            s_caddr, s_cset, s_ctype = kept_map[nm]
                            if s_cset != o_map[nm][1]:
                                _add(findings, f"{c_str}: link character encoding differs ({s_cset} vs {o_map[nm][1]})")
                            with closing(h5o.open(o_gid, nm)) as o_coid:
                                o_caddr = _obj_addr(o_coid)
                                o_ctype = int(h5o.get_info(o_coid).type)
                            if o_caddr is None:
                                _add(findings, f"{c_str}: output object address unavailable")
                                continue
                            if s_ctype != o_ctype:
                                _add(findings, f"{c_str}: HDF5 object type differs ({s_ctype} vs {o_ctype})")
                                continue
                            if s_caddr in s_to_o:
                                if s_to_o[s_caddr] != o_caddr:
                                    _add(findings, f"{c_str}: hard-link identity split")
                                continue
                            if o_caddr in o_to_s:
                                _add(findings, f"{c_str}: hard-link identity merged")
                                continue
                            s_to_o[s_caddr] = o_caddr
                            o_to_s[o_caddr] = s_caddr
                            matched.append(c_parts)
                            if s_ctype == h5o.TYPE_GROUP and o_ctype == h5o.TYPE_GROUP:
                                queue.append((c_parts, s_caddr))
                    finally:
                        if g_parts:
                            s_gid.close()
                            o_gid.close()

                # Pass 2: compare every matched unique object's metadata, attributes, and bytes
                for obj_parts in matched:
                    if len(findings) >= MAX_FINDINGS:
                        break
                    _compare_object(obj_parts, orig_root, out_root, s_to_o, findings)
    return findings


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Independently compare an original HEC-RAS HDF5 file with a leave-out copy."
    )
    p.add_argument("original", type=Path, help="original full HDF5 file")
    p.add_argument("output", type=Path, help="leave-out HDF5 copy to check")
    p.add_argument("--table", type=Path, default=None, help="override leave-out table JSON path")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 when equal, 1 when findings exist."""
    args = _parser().parse_args(argv)
    findings = check(args.original, args.output, table_path=args.table)
    if findings:
        for item in findings:
            print(item, file=sys.stderr)
        print(json.dumps({"equal": False, "finding_count": len(findings), "findings": findings[:50]}))
        return 1
    print(json.dumps({"equal": True, "finding_count": 0, "findings": []}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
