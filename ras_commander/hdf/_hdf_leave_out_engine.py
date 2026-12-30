"""Self-contained engine for leaving out optional 2D time series from HEC-RAS HDF5 files.

Removes only the optional 2D unsteady time series listed in ``_hdf_leave_out_table.json``
and changes nothing else in the HDF5 file: every retained name, hard-link identity,
datatype, dataspace, attribute, creation property, comment, and raw stored chunk or
byte sequence stays equal to the original.

Method:
1. Read-only preflight on the original file (never opened for writing).
2. Copy the original to a writable working copy beside the output and unlink listed series.
3. Create ``<output>.partial`` with the original's file creation and root group creation
   properties, copy the working tree with one ``H5Ocopy`` into a non-colliding temporary
   group, move its children to the root in order, and write the root comment and root
   attributes with their exact HDF5 types via low-level ``h5a``.
4. Add one root attribute ``RAS Commander Left Out`` (fixed-length UTF-8 JSON).
5. Run ``_hdf_leave_out_check.py`` independently on original and ``<output>.partial``.
6. Publish ``<output>.partial`` to ``<output>`` without ever overwriting an existing file.

On any failure or interruption, neither the output nor temporary files stay and the
original is untouched. Imports only stdlib, h5py, and numpy so a Linux job can run it
standalone alongside ``_hdf_leave_out_check.py`` and ``_hdf_leave_out_table.json``.

Command line::

    python _hdf_leave_out_engine.py SOURCE.hdf OUTPUT.hdf [--manifest MANIFEST.json]
        [--allow-unproven] [--table TABLE.json] [--no-source-hash]
    python _hdf_leave_out_engine.py SOURCE.hdf --dry-run [--manifest PLAN.json]

Exit codes: 0 completed or skipped, 1 refused or failed, 2 bad arguments or existing output.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import h5py
import numpy as np
from h5py import h5, h5a, h5d, h5f, h5g, h5l, h5o, h5p, h5s, h5t, h5z

SCHEMA = "ras-commander-hdf-leave-out/v1"
PLAN_SCHEMA = "ras-commander-hdf-leave-out-plan/v1"
TABLE_SCHEMA = "ras-commander-hdf-leave-out-table/v1"
MARKER_SCHEMA = "ras-commander-hdf-left-out/v1"
MARKER_ATTR = "RAS Commander Left Out"
MARKER_ATTR_BYTES = MARKER_ATTR.encode("ascii")
TABLE_FILENAME = "_hdf_leave_out_table.json"
TEMP_GROUP_BASE = b"__ras_commander_leave_out_staging__"
HDF5_SIGNATURE = b"\x89HDF\r\n\x1a\n"
SPACE_RESERVE_BYTES = 64 << 20  # 64 MiB safety margin above working copy + estimated output
_HADDR_UNDEF = (1 << 64) - 1
_VERSION_RE = re.compile(r"^HEC-RAS\s+(\d+(?:\.\d+)+)(?:\s+(.*))?$")
_PRERELEASE_RE = re.compile(r"\b(alpha|beta|rc|dev|preview|test)\b", re.IGNORECASE)

BAD_REQUEST_CODES = ("HDF_SLIM_INPUT_INVALID", "HDF_SLIM_OUTPUT_EXISTS")
REASON_CODES = (
    "HDF_SLIM_VERIFIED",
    "HDF_SLIM_READY",
    "HDF_SLIM_NOTHING_TO_LEAVE_OUT",
    "HDF_SLIM_ALREADY_LEFT_OUT",
    "HDF_SLIM_UNSUPPORTED_VERSION",
    "HDF_SLIM_UNPROVEN_VERSION",
    "HDF_SLIM_USER_BLOCK",
    "HDF_SLIM_VLEN_OR_REFERENCE",
    "HDF_SLIM_UNSUPPORTED_STORAGE",
    "HDF_SLIM_UNSUPPORTED_LINK",
    "HDF_SLIM_LINK_CYCLE",
    "HDF_SLIM_UNSUPPORTED_FILTER",
    "HDF_SLIM_SERIES_HARD_LINKED",
    "HDF_SLIM_UNSUPPORTED_LAYOUT",
    "HDF_SLIM_INSUFFICIENT_SPACE",
    "HDF_SLIM_VERIFY_FAILED",
    "HDF_SLIM_INPUT_INVALID",
    "HDF_SLIM_OUTPUT_EXISTS",
    "HDF_SLIM_IO_ERROR",
    "HDF_SLIM_UNEXPECTED_ERROR",
)


class HdfLeaveOutError(Exception):
    """Failure with a stable ``HDF_SLIM_*`` reason code and plain-language message."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def sha256_file(path: Path, block: int = 16 << 20) -> str:
    """Return the SHA-256 hex digest of ``path``, read in 16 MiB blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(block), b""):
            digest.update(chunk)
    return digest.hexdigest()


def implementation_sha256() -> str:
    """SHA-256 of this engine file."""
    return sha256_file(Path(__file__))


def _default_library_version() -> str:
    try:
        return importlib.metadata.version("ras-commander")
    except importlib.metadata.PackageNotFoundError:
        return "standalone"


def load_table(table_path: str | Path | None = None) -> dict[str, Any]:
    """Load the data-only leave-out table JSON."""
    path = Path(table_path) if table_path is not None else Path(__file__).with_name(TABLE_FILENAME)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HdfLeaveOutError(
            "HDF_SLIM_INPUT_INVALID",
            f"Could not read leave-out table {path.name}: {exc}. Check that the table JSON is installed.",
        ) from exc
    if not isinstance(data, dict) or data.get("schema") != TABLE_SCHEMA:
        raise HdfLeaveOutError(
            "HDF_SLIM_INPUT_INVALID",
            f"Leave-out table {path.name} has an unsupported schema. Keep the full file.",
        )
    if type(data.get("table_version")) is not int or data["table_version"] < 1:
        raise HdfLeaveOutError(
            "HDF_SLIM_INPUT_INVALID",
            f"Leave-out table {path.name} has an invalid table_version. Keep the full file.",
        )
    return data


def _fmt_path(parts: tuple[bytes, ...]) -> str:
    if not parts:
        return "/"
    return "/" + "/".join(p.decode("utf-8", errors="surrogateescape") for p in parts)


def _obj_addr(oid: Any) -> int | None:
    addr = int(h5o.get_info(oid).addr)
    return None if addr in (0, _HADDR_UNDEF) else addr


def _find_vlen_or_ref(tid: h5t.TypeID) -> str | None:
    """Return a plain description if ``tid`` contains any variable-length type or reference."""
    cls = tid.get_class()
    if cls == h5t.VLEN:
        return "variable-length sequence datatype"
    if cls == h5t.REFERENCE:
        return "object or region reference datatype"
    if cls == h5t.STRING and tid.is_variable_str():
        return "variable-length string datatype"
    if cls == h5t.COMPOUND:
        for i in range(tid.get_nmembers()):
            with closing(tid.get_member_type(i)) as mt:
                reason = _find_vlen_or_ref(mt)
                if reason is not None:
                    return f"compound field {i} with {reason}"
    elif cls in (h5t.ARRAY, h5t.ENUM):
        with closing(tid.get_super()) as st:
            reason = _find_vlen_or_ref(st)
            if reason is not None:
                return f"nested {reason}"
    if tid.detect_class(h5t.VLEN):
        return "variable-length datatype"
    if tid.detect_class(h5t.REFERENCE):
        return "object or region reference datatype"
    return None


def _list_links(gid: h5g.GroupID, link_crt_order: int) -> list[tuple[bytes, int, int]]:
    names: list[bytes] = []
    idx_type = h5.INDEX_CRT_ORDER if (link_crt_order & h5p.CRT_ORDER_TRACKED) else h5.INDEX_NAME
    gid.links.iterate(names.append, idx_type=idx_type, order=h5.ITER_INC)
    return [(n, int((li := gid.links.get_info(n)).type), int(li.cset)) for n in names]


def _open_by_parts(root_gid: h5g.GroupID, parts: Sequence[bytes]) -> Any | None:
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


def _read_scalar_fixed_str(oid: Any, name: bytes) -> tuple[str | None, str | None]:
    if not h5a.exists(oid, name):
        return None, "missing"
    with closing(h5a.open(oid, name)) as aid, closing(aid.get_type()) as tid, closing(aid.get_space()) as sid:
        if tid.get_class() != h5t.STRING or tid.is_variable_str():
            return None, "not a fixed-length string"
        if sid.get_simple_extent_type() != h5s.SCALAR:
            return None, "not scalar"
        buf = np.empty(int(tid.get_size()), dtype=np.uint8)
        aid.read(buf, mtype=tid)
        raw = buf.tobytes()
        if tid.get_strpad() == h5t.STR_NULLTERM:
            nul = raw.find(b"\x00")
            if nul != -1:
                raw = raw[:nul]
        else:
            raw = raw.rstrip(b"\x00")
        try:
            return raw.decode("utf-8"), None
        except UnicodeDecodeError:
            return raw.decode("latin-1"), None


def _parse_file_version(root_gid: h5g.GroupID) -> tuple[str | None, str | None, str | None]:
    text, err = _read_scalar_fixed_str(root_gid, b"File Version")
    if err is not None or text is None:
        return None, None, f"Root attribute 'File Version' is {err}."
    cleaned = text.strip()
    m = _VERSION_RE.match(cleaned)
    if m is None:
        return cleaned, None, f"Root attribute 'File Version' ({cleaned!r}) does not start with 'HEC-RAS <version>'."
    ver, tail = m.group(1), (m.group(2) or "").strip()
    if tail and _PRERELEASE_RE.search(tail):
        return cleaned, f"{ver} {tail}", None
    return cleaned, ver, None


def _read_expected_rows(root_gid: h5g.GroupID, rows_path: str) -> tuple[int | None, str | None]:
    oid = _open_by_parts(root_gid, tuple(p.encode("utf-8") for p in rows_path.strip("/").split("/")))
    if oid is None:
        return None, f"Cannot check time-step count because /{rows_path} is missing. Keep the full file."
    with closing(oid):
        if h5o.get_info(oid).type != h5o.TYPE_DATASET:
            return None, f"/{rows_path} is not a dataset, so time-step count cannot be read. Keep the full file."
        with closing(oid.get_space()) as sid:
            if sid.get_simple_extent_type() != h5s.SIMPLE:
                return None, f"/{rows_path} is not a 1D dataset. Keep the full file."
            dims = sid.get_simple_extent_dims()
            if len(dims) != 1 or dims[0] < 1:
                return None, f"/{rows_path} has invalid shape {dims}. Keep the full file."
            return int(dims[0]), None


def _read_geom_count(root_gid: h5g.GroupID, template: str, area: str, col_kind: str) -> tuple[int | None, str | None]:
    g_path = template.replace("{area}", area)
    oid = _open_by_parts(root_gid, tuple(p.encode("utf-8") for p in g_path.strip("/").split("/")))
    if oid is None:
        return None, f"Cannot check expected {col_kind} count for area {area!r} because /{g_path} is missing. Keep the full file."
    with closing(oid):
        if h5o.get_info(oid).type != h5o.TYPE_DATASET:
            return None, f"/{g_path} is not a dataset. Keep the full file."
        with closing(oid.get_space()) as sid:
            if sid.get_simple_extent_type() != h5s.SIMPLE:
                return None, f"/{g_path} is not a 2D geometry table. Keep the full file."
            dims = sid.get_simple_extent_dims()
            if len(dims) != 2 or dims[1] != 2 or dims[0] < 1:
                return None, f"/{g_path} has unexpected shape {dims}; expected (N, 2). Keep the full file."
            return int(dims[0]), None


def _preflight_scan_tree(src: h5py.File) -> tuple[tuple[str, str] | None, dict[int, tuple[bytes, ...]]]:
    """Scan the entire HDF5 graph by object address (3-color DFS) for unsupported features."""
    committed_paths: dict[int, tuple[bytes, ...]] = {}
    with closing(h5g.open(src.id, b"/")) as root_gid:
        root_addr = _obj_addr(root_gid)
        if root_addr is None:
            return ("HDF_SLIM_UNSUPPORTED_LAYOUT", "Root object address is unavailable. Keep the full file."), committed_paths
        gray: set[int] = set()
        black: set[int] = set()

        def _check_attrs(oid: Any, path_str: str, is_root: bool) -> tuple[str, str] | None:
            for i in range(h5a.get_num_attrs(oid)):
                with closing(h5a.open(oid, index=i, index_type=h5.INDEX_NAME, order=h5.ITER_INC)) as aid:
                    aname_b = aid.get_name()
                    aname = aname_b.decode("utf-8", errors="surrogateescape")
                    if is_root and int(h5a.get_info(oid, aname_b).cset) != h5t.CSET_ASCII:
                        return (
                            "HDF_SLIM_UNSUPPORTED_LAYOUT",
                            f"Root attribute {aname!r} uses non-ASCII name encoding that h5py cannot preserve. Keep the full file.",
                        )
                    with closing(aid.get_type()) as tid:
                        reason = _find_vlen_or_ref(tid)
                        if reason is not None:
                            return (
                                "HDF_SLIM_VLEN_OR_REFERENCE",
                                f"Attribute {aname!r} on {path_str} uses a {reason}. Keep the full file.",
                            )
            return None

        def _dfs(gid: h5g.GroupID, addr: int, parts: tuple[bytes, ...]) -> tuple[str, str] | None:
            gray.add(addr)
            err = _check_attrs(gid, _fmt_path(parts), is_root=(len(parts) == 0))
            if err is not None:
                return err
            with closing(gid.get_create_plist()) as gcpl:
                link_ord = int(gcpl.get_link_creation_order())
            for name_b, ltype, _ in _list_links(gid, link_ord):
                c_parts = parts + (name_b,)
                c_str = _fmt_path(c_parts)
                if b"/" in name_b:
                    return ("HDF_SLIM_UNSUPPORTED_LAYOUT", f"Link {c_str} contains '/' in its name. Keep the full file.")
                if ltype != h5l.TYPE_HARD:
                    kind = "soft link" if ltype == h5l.TYPE_SOFT else "external link" if ltype == h5l.TYPE_EXTERNAL else f"user-defined link (type {ltype})"
                    return ("HDF_SLIM_UNSUPPORTED_LINK", f"{c_str} is a {kind}. Only hard links are supported. Keep the full file.")
                with closing(h5o.open(gid, name_b)) as oid:
                    info = h5o.get_info(oid)
                    c_addr = _obj_addr(oid)
                    if c_addr is None:
                        return ("HDF_SLIM_UNSUPPORTED_LAYOUT", f"{c_str}: object address unavailable. Keep the full file.")
                    if info.type == h5o.TYPE_GROUP:
                        if c_addr in gray:
                            return ("HDF_SLIM_LINK_CYCLE", f"{c_str} is a hard link back to an ancestor group (a loop). Keep the full file.")
                        if c_addr not in black:
                            err = _dfs(oid, c_addr, c_parts)
                            if err is not None:
                                return err
                    elif info.type == h5o.TYPE_DATASET:
                        if c_addr not in black:
                            black.add(c_addr)
                            err = _check_attrs(oid, c_str, is_root=False)
                            if err is not None:
                                return err
                            with closing(oid.get_type()) as tid:
                                reason = _find_vlen_or_ref(tid)
                                if reason is not None:
                                    return ("HDF_SLIM_VLEN_OR_REFERENCE", f"Dataset {c_str} uses a {reason}. Keep the full file.")
                            with closing(oid.get_create_plist()) as dcpl:
                                if dcpl.get_external_count() > 0:
                                    return ("HDF_SLIM_UNSUPPORTED_STORAGE", f"Dataset {c_str} uses external file storage. Keep the full file.")
                                if dcpl.get_layout() == h5d.VIRTUAL:
                                    return ("HDF_SLIM_UNSUPPORTED_STORAGE", f"Dataset {c_str} is a virtual dataset. Keep the full file.")
                                nfilters = int(dcpl.get_nfilters())
                                if nfilters > 0:
                                    if not dcpl.all_filters_avail() or any(
                                        not h5z.filter_avail(dcpl.get_filter(fi)[0]) for fi in range(nfilters)
                                    ):
                                        return (
                                            "HDF_SLIM_UNSUPPORTED_FILTER",
                                            f"Dataset {c_str} uses a filter not available in this HDF5 build. Keep the full file.",
                                        )
                    elif info.type == h5o.TYPE_NAMED_DATATYPE:
                        committed_paths.setdefault(c_addr, c_parts)
                        if c_addr not in black:
                            black.add(c_addr)
                            err = _check_attrs(oid, c_str, is_root=False)
                            if err is not None:
                                return err
                            reason = _find_vlen_or_ref(oid)
                            if reason is not None:
                                return ("HDF_SLIM_VLEN_OR_REFERENCE", f"Committed datatype {c_str} uses a {reason}. Keep the full file.")
                    else:
                        return ("HDF_SLIM_UNSUPPORTED_LAYOUT", f"{c_str} has unsupported HDF5 object type {info.type}. Keep the full file.")
            gray.remove(addr)
            black.add(addr)
            return None

        blocker = _dfs(root_gid, root_addr, ())
        if blocker is not None:
            return blocker, committed_paths
        for i in range(h5a.get_num_attrs(root_gid)):
            with closing(h5a.open(root_gid, index=i, index_type=h5.INDEX_NAME, order=h5.ITER_INC)) as aid:
                aname = aid.get_name().decode("utf-8", errors="surrogateescape")
                with closing(aid.get_type()) as tid:
                    if tid.committed():
                        ct_addr = _obj_addr(tid)
                        if ct_addr is None or ct_addr not in committed_paths:
                            return (
                                "HDF_SLIM_UNSUPPORTED_LAYOUT",
                                f"Root attribute {aname!r} uses an unlinked committed datatype that cannot be preserved. Keep the full file.",
                            ), committed_paths
        return None, committed_paths


def _preflight(source: Path, table: dict[str, Any]) -> tuple[dict[str, Any], dict[int, tuple[bytes, ...]]]:
    """Inspect ``source`` read-only and return ``(plan_dict, committed_type_paths)``."""
    source = Path(source)
    if not source.is_file():
        raise HdfLeaveOutError("HDF_SLIM_INPUT_INVALID", f"Source file not found: {source.name}. Check the path.")

    source_bytes = source.stat().st_size
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "table_version": table["table_version"],
        "source": {"name": source.name, "bytes": source_bytes},
        "file_version_raw": None,
        "version": None,
        "version_state": None,
        "must_stay_full": True,
        "requires_allow_unproven": False,
        "reason_code": None,
        "reason": None,
        "dimension_sources": dict(table["dimension_sources"]),
        "would_leave_out": [],
        "areas_left_out": {},
        "total_leave_out_stored_bytes": 0,
        "total_leave_out_raw_bytes": 0,
        "estimated_output_bytes": source_bytes,
        "required_free_bytes": source_bytes * 2 + SPACE_RESERVE_BYTES,
    }

    def _stop(code: str, reason: str, ct_paths: dict[int, tuple[bytes, ...]] | None = None):
        plan["reason_code"] = code
        plan["reason"] = reason
        return plan, (ct_paths or {})

    try:
        with open(source, "rb") as fh:
            sig = fh.read(8)
    except OSError as exc:
        return _stop("HDF_SLIM_INPUT_INVALID", f"Cannot read {source.name}: {exc}.")

    if sig != HDF5_SIGNATURE:
        return _stop(
            "HDF_SLIM_USER_BLOCK",
            f"{source.name} has a user block or bytes before the HDF5 signature at byte 0. Keep the full file.",
        )

    try:
        src = h5py.File(source, "r")
    except OSError as exc:
        return _stop("HDF_SLIM_INPUT_INVALID", f"{source.name} cannot be opened as an HDF5 file ({exc}).")

    with src:
        with closing(src.id.get_create_plist()) as fcpl:
            ub = int(fcpl.get_userblock())
        if ub != 0:
            return _stop(
                "HDF_SLIM_USER_BLOCK",
                f"{source.name} has a {ub}-byte HDF5 user block that H5Ocopy would drop. Keep the full file.",
            )

        with closing(h5g.open(src.id, b"/")) as root_gid:
            if h5a.exists(root_gid, MARKER_ATTR_BYTES):
                return _stop(
                    "HDF_SLIM_ALREADY_LEFT_OUT",
                    f"{source.name} already carries '{MARKER_ATTR}'; nothing will be written.",
                )
            raw_ver, parsed_ver, ver_err = _parse_file_version(root_gid)
            plan["file_version_raw"] = raw_ver
            plan["version"] = parsed_ver

        if ver_err is not None or parsed_ver is None:
            return _stop(
                "HDF_SLIM_UNSUPPORTED_VERSION",
                f"{ver_err} Only versions in leave-out table v{table['table_version']} "
                f"({', '.join(sorted(table['versions']))}) are supported; keep the full file.",
            )

        ver_entry = table["versions"].get(parsed_ver)
        if not isinstance(ver_entry, dict):
            return _stop(
                "HDF_SLIM_UNSUPPORTED_VERSION",
                f"HEC-RAS version {parsed_ver!r} (from {raw_ver!r}) is not in leave-out table "
                f"v{table['table_version']} (supported: {', '.join(sorted(table['versions']))}). Keep the full file.",
            )

        ver_state = str(ver_entry.get("state", "unproven"))
        plan["version_state"] = ver_state
        listed_map = {item["name"]: item["columns"] for item in ver_entry.get("series", [])}

        blocker, committed_paths = _preflight_scan_tree(src)
        if blocker is not None:
            return _stop(blocker[0], blocker[1], committed_paths)

        would_leave_out: list[dict[str, Any]] = []
        areas_left_out: dict[str, list[str]] = {}
        expected_rows: int | None = None
        dim_sources = table["dimension_sources"]
        sr_str = table["series_root"].strip("/")

        with closing(h5g.open(src.id, b"/")) as root_gid:
            sr_oid = _open_by_parts(root_gid, tuple(p.encode("utf-8") for p in sr_str.split("/")))
            if sr_oid is not None:
                with closing(sr_oid):
                    if h5o.get_info(sr_oid).type != h5o.TYPE_GROUP:
                        return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", f"/{sr_str} is not a group. Keep the full file.", committed_paths)
                    with closing(sr_oid.get_create_plist()) as sr_gcpl:
                        sr_lord = int(sr_gcpl.get_link_creation_order())
                    seen_area_addrs: set[int] = set()
                    for child_b, _, _ in _list_links(sr_oid, sr_lord):
                        area = child_b.decode("utf-8", errors="surrogateescape")
                        with closing(h5o.open(sr_oid, child_b)) as area_oid:
                            if h5o.get_info(area_oid).type != h5o.TYPE_GROUP:
                                if area in listed_map:
                                    return _stop(
                                        "HDF_SLIM_UNSUPPORTED_LAYOUT",
                                        f"/{sr_str}/{area} sits directly under 2D Flow Areas instead of inside an area group. Keep the full file.",
                                        committed_paths,
                                    )
                                continue
                            area_addr = _obj_addr(area_oid)
                            if area_addr is not None:
                                if area_addr in seen_area_addrs:
                                    return _stop(
                                        "HDF_SLIM_UNSUPPORTED_LAYOUT",
                                        f"/{sr_str}/{area} is a duplicate hard link to another 2D Flow Area group. Keep the full file.",
                                        committed_paths,
                                    )
                                seen_area_addrs.add(area_addr)
                            with closing(area_oid.get_create_plist()) as ag_gcpl:
                                ag_lord = int(ag_gcpl.get_link_creation_order())
                            area_counts: dict[str, int] = {}
                            for ser_b, _, _ in _list_links(area_oid, ag_lord):
                                ser = ser_b.decode("utf-8", errors="surrogateescape")
                                if ser not in listed_map:
                                    continue
                                col_kind = listed_map[ser]
                                s_path = f"/{sr_str}/{area}/{ser}"
                                with closing(h5o.open(area_oid, ser_b)) as s_oid:
                                    s_info = h5o.get_info(s_oid)
                                    if s_info.type != h5o.TYPE_DATASET:
                                        return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", f"{s_path} is not a dataset. Keep the full file.", committed_paths)
                                    if int(s_info.rc) != 1:
                                        return _stop(
                                            "HDF_SLIM_SERIES_HARD_LINKED",
                                            f"{s_path} has {int(s_info.rc)} hard links (reference count > 1). Removing it would affect another link, so keep the full file.",
                                            committed_paths,
                                        )
                                    if expected_rows is None:
                                        expected_rows, row_err = _read_expected_rows(root_gid, dim_sources["rows"])
                                        if row_err is not None or expected_rows is None:
                                            return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", row_err or "Time dataset invalid.", committed_paths)
                                    if col_kind not in area_counts:
                                        cnt, g_err = _read_geom_count(root_gid, dim_sources[col_kind], area, col_kind)
                                        if g_err is not None or cnt is None:
                                            return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", g_err or "Geometry count missing.", committed_paths)
                                        area_counts[col_kind] = cnt
                                    expected_cols = area_counts[col_kind]
                                    with closing(s_oid.get_space()) as dsid, closing(s_oid.get_type()) as dtid:
                                        stype = dsid.get_simple_extent_type()
                                        ddims = dsid.get_simple_extent_dims() if stype == h5s.SIMPLE else ()
                                        if stype != h5s.SIMPLE or ddims != (expected_rows, expected_cols):
                                            return _stop(
                                                "HDF_SLIM_UNSUPPORTED_LAYOUT",
                                                f"{s_path} has shape {ddims} instead of expected {(expected_rows, expected_cols)}. Keep the full file.",
                                                committed_paths,
                                            )
                                        if dtid.get_class() not in (h5t.FLOAT, h5t.INTEGER):
                                            return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", f"{s_path} is not a numeric dataset. Keep the full file.", committed_paths)
                                        raw_bytes = int(dtid.get_size()) * expected_rows * expected_cols
                                        dtype_str = str(dtid.dtype)
                                    loc_text, loc_err = _read_scalar_fixed_str(s_oid, b"Location")
                                    if loc_err != "missing":
                                        if loc_err is not None or loc_text is None:
                                            return _stop("HDF_SLIM_UNSUPPORTED_LAYOUT", f"{s_path} has a malformed Location attribute ({loc_err}). Keep the full file.", committed_paths)
                                        valid_locs = ("Cells", "Cell") if col_kind == "cells" else ("Faces",)
                                        if loc_text.strip() not in valid_locs:
                                            return _stop(
                                                "HDF_SLIM_UNSUPPORTED_LAYOUT",
                                                f"{s_path} has Location={loc_text.strip()!r}, contradicting {col_kind!r}. Keep the full file.",
                                                committed_paths,
                                            )
                                    would_leave_out.append(
                                        {
                                            "area": area,
                                            "name": ser,
                                            "path": s_path,
                                            "columns": col_kind,
                                            "shape": [expected_rows, expected_cols],
                                            "dtype": dtype_str,
                                            "stored_bytes": int(s_oid.get_storage_size()),
                                            "raw_bytes": raw_bytes,
                                        }
                                    )
                                    areas_left_out.setdefault(area, []).append(ser)

        would_leave_out.sort(key=lambda r: (r["area"], r["name"]))
        areas_left_out = {a: sorted(ns) for a, ns in sorted(areas_left_out.items())}
        total_stored = sum(r["stored_bytes"] for r in would_leave_out)
        est_output = max(0, source_bytes - total_stored)
        plan.update(
            would_leave_out=would_leave_out,
            areas_left_out=areas_left_out,
            total_leave_out_stored_bytes=total_stored,
            total_leave_out_raw_bytes=sum(r["raw_bytes"] for r in would_leave_out),
            estimated_output_bytes=est_output,
            required_free_bytes=source_bytes + est_output + SPACE_RESERVE_BYTES,
        )
        if not would_leave_out:
            return _stop(
                "HDF_SLIM_NOTHING_TO_LEAVE_OUT",
                f"{source.name} has none of the optional 2D series listed for HEC-RAS {parsed_ver}. Nothing will be written.",
                committed_paths,
            )
        if ver_state != "proven":
            plan["requires_allow_unproven"] = True
            return _stop(
                "HDF_SLIM_UNPROVEN_VERSION",
                f"HEC-RAS {parsed_ver} is marked '{ver_state}' in leave-out table v{table['table_version']} "
                "because the five-model RAS Mapper map comparison is not complete. Keep the full file, "
                "or pass allow_unproven=True to opt in.",
                committed_paths,
            )
        plan["must_stay_full"] = False
        plan["reason_code"] = "HDF_SLIM_READY"
        return plan, committed_paths


def plan_leave_out(source: str | Path, *, table_path: str | Path | None = None) -> dict[str, Any]:
    """Report what ``leave_out`` would omit, sizes, and whether the file must stay full; writes nothing."""
    table = load_table(table_path)
    plan, _ = _preflight(Path(source), table)
    return plan


def _pick_temp_group_name(existing: set[bytes]) -> bytes:
    if TEMP_GROUP_BASE not in existing:
        return TEMP_GROUP_BASE
    idx = 1
    while True:
        cand = f"{TEMP_GROUP_BASE.decode('ascii')}_{idx}".encode("ascii")
        if cand not in existing:
            return cand
        idx += 1


def _claim_exclusive_file(path: Path, label: str) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o666)
    except FileExistsError as exc:
        raise HdfLeaveOutError(
            "HDF_SLIM_OUTPUT_EXISTS",
            f"{label} already exists ({path.name}), or another process is writing it. Choose another output path.",
        ) from exc
    os.close(fd)


def _copy_to_working(source: Path, work: Path) -> None:
    """Copy raw bytes to writable ``work`` without copying read-only permission bits."""
    shutil.copyfile(source, work)


def _unlink_listed_series(work: Path, plan: Mapping[str, Any], table: Mapping[str, Any]) -> None:
    sr_parts = tuple(p.encode("utf-8") for p in str(table["series_root"]).strip("/").split("/"))
    with h5py.File(work, "r+") as h, closing(h5g.open(h.id, b"/")) as root_gid:
        sr_gid = _open_by_parts(root_gid, sr_parts)
        if sr_gid is None:
            raise HdfLeaveOutError("HDF_SLIM_UNSUPPORTED_LAYOUT", "2D series root missing in working copy.")
        with closing(sr_gid):
            for area, names in plan["areas_left_out"].items():
                with closing(h5o.open(sr_gid, area.encode("utf-8", errors="surrogateescape"))) as ag_gid:
                    for name in names:
                        ag_gid.unlink(name.encode("utf-8", errors="surrogateescape"))


def _build_output_from_working(
    source: Path,
    work: Path,
    partial: Path,
    committed_paths: Mapping[int, tuple[bytes, ...]],
    marker: Mapping[str, Any],
) -> None:
    """Create ``partial`` with original FCPL/root GCPL, single H5Ocopy, root attrs, and marker."""
    with h5py.File(source, "r") as src, h5py.File(work, "r") as wrk, closing(
        h5g.open(src.id, b"/")
    ) as src_root, closing(h5g.open(wrk.id, b"/")) as wrk_root:
        with closing(src.id.get_create_plist()) as fcpl_s, closing(src_root.get_create_plist()) as gcpl_s:
            fcpl_d = fcpl_s.copy()
            root_link_ord = int(gcpl_s.get_link_creation_order())
            root_attr_ord = int(gcpl_s.get_attr_creation_order())
            fcpl_d.set_link_creation_order(root_link_ord)
            fcpl_d.set_attr_creation_order(root_attr_ord)
            fcpl_d.set_attr_phase_change(*gcpl_s.get_attr_phase_change())
            fcpl_d.set_obj_track_times(gcpl_s.get_obj_track_times())
            fapl_d = h5p.create(h5p.FILE_ACCESS)
            sb_ver = int(fcpl_s.get_version()[0])
            if sb_ver >= 3:
                fapl_d.set_libver_bounds(h5f.LIBVER_V110, h5f.LIBVER_LATEST)
            elif sb_ver == 2:
                fapl_d.set_libver_bounds(h5f.LIBVER_V18, h5f.LIBVER_V18)
            else:
                fapl_d.set_libver_bounds(h5f.LIBVER_EARLIEST, h5f.LIBVER_LATEST)

        wrk_links = _list_links(wrk_root, root_link_ord)
        tmp_name = _pick_temp_group_name({nm for nm, _, _ in wrk_links})
        with closing(fcpl_d), closing(fapl_d):
            fid_d = h5f.create(os.fsencode(partial), flags=h5f.ACC_TRUNC, fcpl=fcpl_d, fapl=fapl_d)

        with h5py.File(fid_d) as dst:
            with closing(h5p.create(h5p.OBJECT_COPY)) as ocpypl:
                h5o.copy(wrk.id, b"/", dst.id, tmp_name, copypl=ocpypl)
            with closing(h5g.open(dst.id, b"/")) as dst_root:
                with closing(h5g.open(dst.id, tmp_name)) as tmp_gid:
                    for name_b, _, cset in wrk_links:
                        with closing(h5p.create(h5p.LINK_CREATE)) as lcpl:
                            lcpl.set_char_encoding(cset)
                            tmp_gid.links.move(name_b, dst_root, name_b, lcpl=lcpl)
                dst_root.unlink(tmp_name)

                root_comment = h5o.get_comment(src_root, b".")
                if root_comment:
                    h5o.set_comment(dst_root, root_comment)

                a_idx = h5.INDEX_CRT_ORDER if (root_attr_ord & h5p.CRT_ORDER_TRACKED) else h5.INDEX_NAME
                for i in range(h5a.get_num_attrs(src_root)):
                    with closing(h5a.open(src_root, index=i, index_type=a_idx, order=h5.ITER_INC)) as s_aid, closing(
                        s_aid.get_type()
                    ) as s_tid, closing(s_aid.get_space()) as s_sid:
                        aname_b = s_aid.get_name()
                        opened_dst_tid = None
                        dst_tid = s_tid
                        try:
                            if s_tid.committed():
                                ct_addr = _obj_addr(s_tid)
                                ct_parts = committed_paths.get(ct_addr) if ct_addr is not None else None
                                if ct_parts is None:
                                    raise HdfLeaveOutError("HDF_SLIM_UNSUPPORTED_LAYOUT", f"Committed type for {aname_b!r} not found.")
                                opened_dst_tid = _open_by_parts(dst_root, ct_parts)
                                if opened_dst_tid is None:
                                    raise HdfLeaveOutError("HDF_SLIM_UNSUPPORTED_LAYOUT", f"Committed type for {aname_b!r} missing in output.")
                                dst_tid = opened_dst_tid
                            with closing(h5a.create(dst_root, aname_b, dst_tid, s_sid)) as d_aid:
                                if s_sid.get_simple_extent_type() != h5s.NULL and s_sid.get_simple_extent_npoints() > 0:
                                    buf = np.empty(int(s_tid.get_size()) * int(s_sid.get_simple_extent_npoints()), dtype=np.uint8)
                                    s_aid.read(buf, mtype=s_tid)
                                    d_aid.write(buf, mtype=dst_tid)
                        finally:
                            if opened_dst_tid is not None:
                                opened_dst_tid.close()

                payload = json.dumps(marker, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
                with closing(h5t.C_S1.copy()) as m_tid, closing(h5s.create(h5s.SCALAR)) as m_sid:
                    m_tid.set_size(len(payload))
                    m_tid.set_cset(h5t.CSET_UTF8)
                    m_tid.set_strpad(h5t.STR_NULLPAD)
                    with closing(h5a.create(dst_root, MARKER_ATTR_BYTES, m_tid, m_sid)) as m_aid:
                        m_aid.write(np.frombuffer(payload, dtype=np.uint8), mtype=m_tid)


def _load_check_module() -> Any:
    if __package__:
        return importlib.import_module(f"{__package__}._hdf_leave_out_check")
    check_path = Path(__file__).with_name("_hdf_leave_out_check.py")
    spec = importlib.util.spec_from_file_location("_hdf_leave_out_check", check_path)
    if spec is None or spec.loader is None:
        raise HdfLeaveOutError("HDF_SLIM_IO_ERROR", f"Cannot load independent check module {check_path.name}.")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_independent_check(source: Path, partial: Path, table_path: str | Path | None) -> list[str]:
    return list(_load_check_module().check(source, partial, table_path=table_path))


def _publish_exclusive(partial: Path, output: Path) -> None:
    """Publish ``partial`` to ``output`` atomically without ever overwriting an existing file."""
    if os.name == "nt":
        os.rename(partial, output)
        return
    os.link(partial, output)
    os.unlink(partial)


def manifest_aliases(manifest: Path, protected: Sequence[Path]) -> bool:
    """Return True if ``manifest`` resolves to, or hard-links to, any protected path."""
    for path in protected:
        if manifest.resolve() == path.resolve():
            return True
        if manifest.exists() and path.exists() and manifest.samefile(path):
            return True
    return False


def write_manifest(path: str | Path, manifest: Mapping[str, Any]) -> None:
    """Write indented, key-sorted UTF-8 JSON with LF line endings."""
    text = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text + "\n")


def leave_out(
    source: str | Path,
    output: str | Path,
    *,
    allow_unproven: bool = False,
    manifest_path: str | Path | None = None,
    table_path: str | Path | None = None,
    library_version: str | None = None,
    hash_source: bool = True,
) -> dict[str, Any]:
    """Write a leave-out copy of ``source`` to ``output`` after independent checking.

    Never opens ``source`` for writing and never overwrites an existing ``output``. When
    nothing matches the table or ``source`` already carries ``RAS Commander Left Out``,
    nothing is written and the returned dict reports ``status='skipped'`` and
    ``written=False``.
    """
    src_path, out_path = Path(source), Path(output)
    partial = out_path.with_name(out_path.name + ".partial")
    work = out_path.with_name(out_path.name + ".working")

    if manifest_path is not None:
        man_p = Path(manifest_path)
        if manifest_aliases(man_p, [src_path, out_path, partial, work]):
            raise HdfLeaveOutError("HDF_SLIM_INPUT_INVALID", "manifest_path aliases a protected HDF path.")
        if not man_p.parent.is_dir():
            raise HdfLeaveOutError("HDF_SLIM_INPUT_INVALID", f"Manifest folder does not exist: {man_p.parent.name}.")

    table = load_table(table_path)
    plan, committed_paths = _preflight(src_path, table)
    code = plan["reason_code"]

    if code in ("HDF_SLIM_ALREADY_LEFT_OUT", "HDF_SLIM_NOTHING_TO_LEAVE_OUT"):
        result = {
            "schema": SCHEMA,
            "status": "skipped",
            "written": False,
            "reason_code": code,
            "message": plan["reason"],
            "table_version": table["table_version"],
            "version": plan["version"],
            "version_state": plan["version_state"],
            "source": plan["source"],
            "output": None,
            "areas_left_out": {},
            "left_out": [],
            "finished_at": _stamp(),
        }
        if manifest_path is not None:
            try:
                write_manifest(manifest_path, result)
            except OSError as exc:
                raise HdfLeaveOutError("HDF_SLIM_IO_ERROR", f"Manifest not written: {exc}") from exc
        return result

    if code == "HDF_SLIM_UNPROVEN_VERSION":
        if not allow_unproven:
            raise HdfLeaveOutError(code, str(plan["reason"]))
    elif code != "HDF_SLIM_READY":
        raise HdfLeaveOutError(str(code), str(plan["reason"]))

    if not out_path.parent.is_dir():
        raise HdfLeaveOutError("HDF_SLIM_INPUT_INVALID", f"Output folder does not exist: {out_path.parent.name}.")
    if out_path.exists():
        raise HdfLeaveOutError(
            "HDF_SLIM_OUTPUT_EXISTS",
            f"Output file already exists: {out_path.name}. Leave-out never overwrites an existing file.",
        )

    free_bytes = shutil.disk_usage(out_path.parent).free
    required_free = int(plan["required_free_bytes"])
    if free_bytes < required_free:
        raise HdfLeaveOutError(
            "HDF_SLIM_INSUFFICIENT_SPACE",
            f"Not enough free space in {out_path.parent.name}: {free_bytes} bytes free, need {required_free} bytes "
            "(working copy plus result plus safety margin). Free disk space or choose another drive.",
        )

    lib_ver = library_version or _default_library_version()
    marker = {
        "schema": MARKER_SCHEMA,
        "table_version": table["table_version"],
        "library_version": lib_ver,
        "areas": plan["areas_left_out"],
    }
    started, t0 = _stamp(), time.monotonic()
    created_partial = created_work = published = False

    try:
        _claim_exclusive_file(partial, "Partial output")
        created_partial = True
        _claim_exclusive_file(work, "Working copy")
        created_work = True

        _copy_to_working(src_path, work)
        _unlink_listed_series(work, plan, table)
        _build_output_from_working(src_path, work, partial, committed_paths, marker)
        write_seconds = time.monotonic() - t0

        work.unlink(missing_ok=True)
        created_work = False

        t_chk = time.monotonic()
        findings = _run_independent_check(src_path, partial, table_path)
        check_seconds = time.monotonic() - t_chk
        if findings:
            raise HdfLeaveOutError(
                "HDF_SLIM_VERIFY_FAILED",
                f"Independent check found {len(findings)} difference(s): {'; '.join(findings[:5])}. "
                "Output was discarded and the original file is untouched.",
            )

        source_sha = sha256_file(src_path) if hash_source else None
        _publish_exclusive(partial, out_path)
        published, created_partial = True, False
        source_bytes, output_bytes = src_path.stat().st_size, out_path.stat().st_size
        output_sha = sha256_file(out_path)
    except HdfLeaveOutError:
        if created_work:
            work.unlink(missing_ok=True)
        if created_partial and not published:
            partial.unlink(missing_ok=True)
        raise
    except FileExistsError as exc:
        if created_work:
            work.unlink(missing_ok=True)
        if created_partial and not published:
            partial.unlink(missing_ok=True)
        raise HdfLeaveOutError(
            "HDF_SLIM_OUTPUT_EXISTS",
            f"Output file appeared before publish: {out_path.name}. Existing file was kept untouched.",
        ) from exc
    except OSError as exc:
        if created_work:
            work.unlink(missing_ok=True)
        if created_partial and not published:
            partial.unlink(missing_ok=True)
        raise HdfLeaveOutError("HDF_SLIM_IO_ERROR", f"I/O error while creating leave-out copy: {exc}") from exc
    except BaseException:
        if created_work:
            work.unlink(missing_ok=True)
        if created_partial and not published:
            partial.unlink(missing_ok=True)
        raise

    manifest = {
        "schema": SCHEMA,
        "status": "completed",
        "written": True,
        "reason_code": "HDF_SLIM_VERIFIED",
        "hydraulic_review": "not_reviewed",
        "table_version": table["table_version"],
        "version": plan["version"],
        "version_state": plan["version_state"],
        "allow_unproven": bool(allow_unproven),
        "started_at": started,
        "finished_at": _stamp(),
        "write_seconds": round(write_seconds, 2),
        "check_seconds": round(check_seconds, 2),
        "source": {
            "name": src_path.name,
            "bytes": source_bytes,
            "sha256": source_sha,
            "sha256_checked": bool(hash_source),
        },
        "output": {"name": out_path.name, "bytes": output_bytes, "sha256": output_sha},
        "size_ratio": round(output_bytes / source_bytes, 4) if source_bytes else 1.0,
        "dimension_sources": plan["dimension_sources"],
        "areas_left_out": plan["areas_left_out"],
        "left_out": plan["would_leave_out"],
        "root_marker_attribute": MARKER_ATTR,
        "independent_check": {"finding_count": 0, "findings": []},
        "software": {
            "library_version": lib_ver,
            "python": platform.python_version(),
            "h5py": h5py.__version__,
            "hdf5": h5py.version.hdf5_version,
            "numpy": np.__version__,
            "implementation_sha256": implementation_sha256(),
        },
    }
    if manifest_path is not None:
        try:
            write_manifest(manifest_path, manifest)
        except OSError as exc:
            raise HdfLeaveOutError("HDF_SLIM_IO_ERROR", f"Manifest not written: {exc}") from exc
    return manifest


def failure_manifest(reason_code: str, message: str, source: Path, output: Path | None) -> dict[str, Any]:
    """Manifest written when a CLI run did not complete (file names only, no host paths)."""
    return {
        "schema": SCHEMA,
        "status": "failed",
        "written": False,
        "reason_code": reason_code,
        "message": message,
        "hydraulic_review": "not_reviewed",
        "source": {"name": Path(source).name},
        "output": {"name": Path(output).name} if output is not None else None,
        "finished_at": _stamp(),
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Leave out optional 2D time series from a HEC-RAS HDF5 file without changing anything else."
    )
    p.add_argument("source", type=Path)
    p.add_argument("output", type=Path, nargs="?", help="output HDF5 path (omit with --dry-run)")
    p.add_argument("--manifest", type=Path, default=None, help="optional manifest JSON path")
    p.add_argument("--table", type=Path, default=None, help="override leave-out table JSON path")
    p.add_argument("--allow-unproven", action="store_true", help="allow unproven table versions")
    p.add_argument("--no-source-hash", action="store_true", help="skip hashing the source file")
    p.add_argument("--dry-run", action="store_true", help="report the plan; write no HDF5")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 completed/skipped, 1 refused/failed, 2 bad input or output exists."""
    args = _parser().parse_args(argv)
    if not args.dry_run and args.output is None:
        print("error: HDF_SLIM_INPUT_INVALID: OUTPUT is required unless --dry-run is set", file=sys.stderr)
        return 2
    if args.manifest is not None:
        protected = [args.source]
        if args.output is not None:
            protected += [
                args.output,
                args.output.with_name(args.output.name + ".partial"),
                args.output.with_name(args.output.name + ".working"),
            ]
        if manifest_aliases(args.manifest, protected):
            print("error: HDF_SLIM_INPUT_INVALID: manifest aliases a protected HDF path", file=sys.stderr)
            return 2

    failure: tuple[str, str] | None = None
    manifest: dict[str, Any] = {}
    try:
        if args.dry_run:
            manifest = plan_leave_out(args.source, table_path=args.table)
            if args.manifest is not None:
                write_manifest(args.manifest, manifest)
        else:
            manifest = leave_out(
                args.source,
                args.output,
                allow_unproven=args.allow_unproven,
                manifest_path=args.manifest,
                table_path=args.table,
                hash_source=not args.no_source_hash,
            )
        code = 0
    except HdfLeaveOutError as exc:
        failure = (exc.reason_code, str(exc))
        code = 2 if exc.reason_code in BAD_REQUEST_CODES else 1
    except Exception as exc:  # noqa: BLE001
        failure = ("HDF_SLIM_UNEXPECTED_ERROR", f"{type(exc).__name__}: {exc}")
        code = 1

    if failure is not None:
        manifest = failure_manifest(failure[0], failure[1], args.source, args.output)
        print(f"error: {failure[0]}: {failure[1]}", file=sys.stderr)
        if args.manifest is not None:
            try:
                write_manifest(args.manifest, manifest)
            except OSError as exc:
                print(f"error: HDF_SLIM_IO_ERROR: manifest not written: {exc}", file=sys.stderr)
                return 1

    if args.dry_run and failure is None and args.manifest is None:
        print(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        print(json.dumps({k: manifest.get(k) for k in ("status", "reason_code", "size_ratio")}))
    return code


if __name__ == "__main__":
    sys.exit(main())
