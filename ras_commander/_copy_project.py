"""Apply and verify the edits in a RasCopy inventory."""

from collections import Counter, defaultdict
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import time
from typing import TYPE_CHECKING
from uuid import uuid4
from xml.sax.saxutils import escape, unescape

import h5py
import numpy as np

from ._ras_text import _split_ras_records
from .fast_hdf import read_attr, read_dataset
from .RasProject import _assert_regular_path, _publish_directory_noreplace, _sha256_file


if TYPE_CHECKING:
    from .RasCopy import CopyPlan


@dataclass(frozen=True)
class CopyResult:
    """Published folder, original inventory, verified edits and recent saves."""

    folder: Path
    report: "CopyPlan"
    changed: list[dict]
    warnings: list[str]
    missing_external: list[dict]

    def to_dict(self):
        return dict(asdict(self), folder=str(self.folder))


class CopyBlocked(ValueError):
    """The selected plans need review before copying."""

    def __init__(self, report):
        self.report = report
        super().__init__(report.answer + ". Review the report before using make_anyway=True.")


_observed = ContextVar("copy_files", default=None)


class _CloudFile(OSError):
    pass


class _Changed(OSError):
    pass


def _text_bytes(raw, edits):
    try:
        text, encoding = raw.decode(), "utf-8"
    except UnicodeError:
        text, encoding = raw.decode("cp1252"), "cp1252"
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    text = text[len(bom):]
    if "element" in edits[0]:
        # Planner offsets refer to UTF-8, even for a legacy Windows file.
        data = text.encode()
        for e in sorted(edits, key=lambda e: e["element"], reverse=True):
            i, old, new = e["element"], e["old"], e["new"]
            tail = data[i:].decode()
            if not new:
                if not tail.startswith(old):
                    raise ValueError("Mapper layer differs from inventory")
                tail = tail[len(old):]
            else:
                opening = re.match(r"""<(?:[^"'>]|"[^"]*"|'[^']*')*>""", tail)[0]
                key = e["attribute"]
                if key == "text":
                    a, b = len(opening), tail.index("<", len(opening))
                    a += len(tail[a:b]) - len(tail[a:b].lstrip())
                    b = len(tail[:b].rstrip())
                elif not old:
                    if key != "relativeToVRT":
                        raise ValueError(key)
                    tail = opening[:-1] + ' relativeToVRT="1"' + tail[len(opening)-1:]
                    data = data[:i] + tail.encode()
                    continue
                else:
                    match = re.search(r"\s" + re.escape(key) + r"""\s*=\s*(["'])(.*?)\1""", opening, re.I)
                    if not match:
                        raise ValueError(key)
                    a, b = match.span(2)
                if unescape(tail[a:b], {"&quot;": '"', "&apos;": "'"}) != old:
                    raise ValueError(f"Unexpected XML value for {key}")
                tail = tail[:a] + escape(new, {'"': "&quot;", "'": "&apos;"}) + tail[b:]
            data = data[:i] + tail.encode()
        text = data.decode()
    else:
        lines = _split_ras_records(text)
        for e in sorted(edits, key=lambda e: (e["line"], "insert_before" not in e), reverse=True):
            i, old, new = e["line"] - 1, e["old"], e["new"]
            if "insert_before" in e:
                ending = lines[0][len(lines[0].rstrip("\r\n")):] or "\r\n"
                lines.insert(i, new + ending)
                continue
            line = lines[i]
            if line.rstrip("\r\n") == old and "key" not in e:
                lines[i] = new + line[len(old):] if new else ""
            elif line.count(old) == 1 and "key" in e:
                lines[i] = line.replace(old, new)
            else:
                raise ValueError(f"Unexpected value on line {i+1}")
        text = "".join(lines)
    return (bom + text).encode(encoding)


def _replacement(value, edits):
    result = np.array(value, copy=True, dtype=object if isinstance(value, str) else None)
    for edit in edits:
        i = edit["index"]
        old = result.flat[i]
        new = edit["new"]
        if isinstance(old, bytes):
            try:
                old = old.decode()
                new = new.encode()
            except UnicodeError:
                old = old.decode("cp1252")
                new = new.encode("cp1252")
            if result.dtype.kind == "S" and len(new) > result.itemsize:
                raise ValueError(f"Path too long for fixed HDF field: {new!r}")
        if old.strip(" \0") != edit["old"]:
            raise ValueError("HDF value differs from inventory")
        result.flat[i] = new
        if result.flat[i] != new:
            raise ValueError("Truncated HDF replacement")
    return result[()]


def _verify_hdf(source, target, expected, check):
    """Compare each hard link by object address and visit each object once."""
    def equal(a, b, label):
        a, b = np.asarray(a), np.asarray(b)
        if (a.shape != b.shape or a.dtype != b.dtype or
                (not np.array_equal(a, b) if a.dtype.hasobject else a.tobytes() != b.tobytes())):
            raise ValueError(f"HDF value changed at {label}")

    def links(group):
        for key in group:
            link = group.get(key, getlink=True)
            if isinstance(link, h5py.HardLink):
                yield key, h5py.h5o.get_info(group[key].id).addr
            else:
                yield key, getattr(link, "filename", None), link.path

    with h5py.File(source, "r", locking=False) as original, h5py.File(target, "r") as copy:
        def visit(_, obj):
            check()
            other = copy[obj.name]
            name = obj.name
            if type(obj.id) != type(other.id) or set(obj.attrs) != set(other.attrs):
                raise ValueError(f"HDF object changed at {name}")
            for key in obj.attrs:
                a, b = obj.attrs.get_id(key), other.attrs.get_id(key)
                if a.get_type() != b.get_type() or a.shape != b.shape:
                    raise ValueError(f"HDF attribute type changed at {name} {key}")
                value = expected.get((name, key), read_attr(obj, key))
                equal(value, read_attr(other, key), (name, key))
            if isinstance(obj, h5py.Group):
                if list(links(obj)) != list(links(other)):
                    raise ValueError(f"HDF links changed at {name}")
            elif isinstance(obj, h5py.Dataset):
                if (obj.id.get_type() != other.id.get_type() or obj.shape != other.shape
                        or obj.maxshape != other.maxshape or obj.chunks != other.chunks
                        or obj.id.get_create_plist() != other.id.get_create_plist()):
                    raise ValueError(f"HDF dataset changed at {name}")
                if (name, None) in expected:
                    equal(expected[name, None], read_dataset(other), name)
                elif obj.shape == ():
                    equal(read_dataset(obj), read_dataset(other), name)
                elif obj.size:
                    rows = max(1, (4 << 20) // (obj.nbytes // obj.shape[0]))
                    for i in range(0, obj.shape[0], rows):
                        check()
                        block = slice(i, i + rows)
                        equal(read_dataset(obj, block), read_dataset(other, block), name)
            elif obj.id != other.id:
                raise ValueError(f"HDF datatype changed at {name}")
        visit("", original["/"])
        original.visititems(visit)


def _edit(source, target, edits, check):
    if target.suffix.lower() != ".hdf":
        expected = _text_bytes(target.read_bytes(), edits)
        target.write_bytes(expected)
        if target.read_bytes() != expected:
            raise ValueError(f"Text verification failed: {target}")
        return
    fields = defaultdict(list)
    for edit in edits:
        fields[edit["object"], None if edit.get("dataset") else edit["attribute"]].append(edit)
    expected = {}
    with h5py.File(target, "r+") as h:
        for (name, key), changes in fields.items():
            obj = h[name]
            value = obj[()] if key is None else obj.attrs[key]
            new = expected[name, key] = _replacement(value, changes)
            if key is None:
                obj[()] = new
            else:
                obj.attrs.modify(key, new)
    _verify_hdf(source, target, expected, check)


def _stamp(path):
    info = path.stat()
    # FILE_ATTRIBUTE_OFFLINE, RECALL_ON_OPEN and RECALL_ON_DATA_ACCESS.
    if getattr(info, "st_file_attributes", 0) & 0x441000:
        raise _CloudFile(f"Cloud-only file: {path} ({info.st_size} bytes)")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _observe(path):
    stamps = _observed.get()
    if stamps is not None:
        stamps.setdefault(path, _stamp(path))
    elif os.name == "nt":
        _stamp(path)  # Refuse online-only files even during a standalone preview.


def _destination(folder, root, report):
    if os.path.lexists(folder):
        raise FileExistsError(folder)
    parent = folder.parent.resolve(strict=True)
    if folder.name.rstrip(" .") != folder.name or ":" in folder.name:
        raise ValueError(f"Unsafe destination: {folder}")
    ancestors = set()
    for path in (parent, *parent.parents):
        info = path.stat()
        ancestors.add((info.st_dev, info.st_ino))
    for source in {Path(f["source"]).parent.resolve() for f in report.files}:
        info = source.stat()
        if (info.st_dev, info.st_ino) in ancestors:
            raise ValueError(f"Destination inside source folder: {source}")
    names = [f["destination"] for f in report.files]
    names.extend(p["destination"] for p in report.paths if "destination" in p)
    for name in names:
        if PureWindowsPath(name).anchor or ".." in PureWindowsPath(name).parts:
            raise ValueError(f"Unsafe path: {name}")
        for base in (folder, parent / folder.name, root):
            if len(str(base / name).encode("utf-16-le")) > 518:
                raise ValueError(f"Path exceeds 259 characters: {base / name}")
    if shutil.disk_usage(parent).free < report.sizes[report.results]:
        raise OSError(f"Insufficient free space for {folder}")
    return names


def _missing(plan):
    """Keep repeated references, using positions in the actual document."""
    names = {f["source"]: f["destination"] for f in plan.files}
    for item in plan.omitted:
        if item["reason"] == "already missing":
            for loc in item["places"]:
                yield item["source"], names[loc["file"]], loc
        elif item["reason"] == "import history":
            path = Path(item["old"].replace("\\", "/"))
            if not PureWindowsPath(item["old"]).drive:
                path = (Path(item["file"]).parent / path).resolve()
            if not path.is_file():
                yield str(path), names[item["file"]], item


def _check_sources(before, absent):
    for path, stamp in before.items():
        if not path.exists() or _stamp(path) != stamp:
            raise _Changed(f"Source changed: {path}")
    for path in absent:
        if path.is_file():
            raise _Changed(f"Source appeared: {path}")


def _validate(report, finished, root, initial_missing):
    def status(plan):
        return {k: v["can_run"] for k, v in plan.plans.items()}

    # Removing declarations and Mapper layers can shift lines and byte offsets.
    # Match by file and spelling, then report the locations in the finished copy.
    def references(rows):
        return Counter((name, loc["old"]) for _, name, loc in rows)

    missing = list(_missing(finished))
    original, current = references(initial_missing), references(missing)
    if original != current:
        name, old = next(iter((original - current) or (current - original)))
        raise _Changed(f"Missing reference changed in {name}: {old}")
    if status(report) != status(finished):
        raise ValueError("Changed plan status in copy")
    if finished.changes:
        raise ValueError(f"Unresolved edit: {finished.changes[0]}")
    for f in finished.files:
        if Path(f["source"]).resolve() != root.resolve() / f["destination"]:
            raise ValueError(f"External file: {f['source']}")
    for p in finished.paths:
        if "source" in p and not Path(p["source"]).resolve().is_relative_to(root.resolve()):
            raise ValueError(f"External reference: {p['source']}")
    difference = {f["destination"] for f in report.files} ^ {f["destination"] for f in finished.files}
    if difference:
        raise ValueError(f"Different files in copy: {sorted(difference)}")

    external = {}
    for source, name, loc in missing:
        path = Path(source)
        if path.is_absolute():
            if path.resolve().is_relative_to(root.resolve()):
                continue
        elif not PureWindowsPath(source).anchor:
            continue
        key = source.replace("\\", "/").casefold()
        item = external.setdefault(key, dict(source=source, places=[]))
        place = {k: loc[k] for k in ("old", "line", "element", "object", "attribute", "index", "dataset")
                 if k in loc}
        item["places"].append(dict(file=name, **place))
    return list(external.values())


def _hidden(root, hide):
    if os.name == "nt":
        import ctypes
        flags = root.stat().st_file_attributes
        if not ctypes.windll.kernel32.SetFileAttributesW(str(root), flags | 2 if hide else flags & ~2):
            raise ctypes.WinError()


def _check_tree(root, owned):
    seen = set()

    def visit(path):
        seen.add(path)
        if path not in owned:
            raise OSError(f"Unexpected entry: {path}")
        directory, identity = owned[path]
        info = _assert_regular_path(path, expected_directory=directory)
        if identity != (info.st_dev, info.st_ino) or not directory and info.st_nlink != 1:
            raise OSError(f"Replaced or linked entry: {path}")
        if directory:
            for child in path.iterdir():
                visit(child)
    visit(root)
    if seen != owned.keys():
        raise OSError(f"Missing staged entries: {owned.keys() - seen}")


def make_copy(planner, project, folder, plans, results, make_anyway, progress, stopped):
    def check(stage=None, name=None):
        if stage and progress:
            progress(stage, name)
        if stopped and stopped():
            raise InterruptedError("Project copy stopped")

    def inventory():
        observed = {}
        token = _observed.set(observed)
        try:
            report = planner(project, plans=plans, results=results)
            for f in report.files:
                path = Path(f["source"])
                stamp = _stamp(path)
                if stamp != observed.get(path, stamp) or stamp[2] != f["size"]:
                    raise _Changed(f"Source changed: {path}")
                observed[path] = stamp
            return report, observed
        finally:
            _observed.reset(token)

    def remember(path, directory=False):
        info = _assert_regular_path(path, expected_directory=directory)
        owned[path] = directory, (info.st_dev, info.st_ino)

    def attempt():
        check("plan")
        report, before = inventory()
        if not make_anyway and any(not p["can_run"] for p in report.plans.values()):
            raise CopyBlocked(report)
        check("destination")
        names = _destination(folder, root, report)
        initial_missing = list(_missing(report))
        absent = {Path(source) for source, _, _ in initial_missing}
        root.mkdir()
        remember(root, True)
        with marker.open("x") as stream:
            stream.write(nonce)
        remember(marker)
        _hidden(root, True)
        for name in names:
            directory = root
            for part in Path(name).parts[:-1]:
                directory /= part
                if directory not in owned:
                    directory.mkdir()
                    remember(directory, True)
        hashes, warnings, changed = {}, [], []
        edits = defaultdict(list)
        for edit in report.changes:
            edits[edit["file"]].append(edit)
        for f in report.files:
            source, target = Path(f["source"]), root / f["destination"]
            check("copy", f["destination"])
            digest = hashlib.sha256()
            try:
                with source.open("rb") as src, target.open("xb") as dst:
                    remember(target)
                    for chunk in iter(lambda: src.read(4 << 20), b""):
                        check()
                        digest.update(chunk)
                        dst.write(chunk)
            except FileNotFoundError as err:
                raise _Changed(f"Source disappeared: {source}") from err
            hashes[target] = digest.hexdigest()
            if time.time_ns() - before[source][3] < 120_000_000_000:
                warnings.append(f"Recently modified: {source}")
        check("recheck")
        _check_sources(before, absent)
        for f in report.files:
            check()
            source = Path(f["source"])
            try:
                actual = _sha256_file(source)
            except FileNotFoundError as exc:
                raise _Changed(f"Source disappeared: {source}") from exc
            if hashes[root / f["destination"]] != actual:
                raise _Changed(f"Source bytes changed: {source}")
        after, stamps = inventory()
        if after != report or before != stamps:
            diff = next((p for p in before.keys() | stamps.keys() if before.get(p) != stamps.get(p)), project)
            raise _Changed(f"Source inventory changed: {diff}")
        _check_tree(root, owned)
        for f in report.files:
            source, target = Path(f["source"]), root / f["destination"]
            if edits[f["source"]]:
                check("edit", f["destination"])
                _check_tree(root, owned)
                if hashes[target] != _sha256_file(target):
                    raise OSError(f"Hash mismatch: {target}")
                _edit(source, target, edits[f["source"]], check)
                changed.append(dict(destination=f["destination"], before=hashes[target],
                                    after=_sha256_file(target), changes=edits[f["source"]]))
                hashes[target] = changed[-1]["after"]
            os.utime(target, ns=(source.stat().st_atime_ns, before[source][3]))
        check("validate")
        prj = next(f["destination"] for f in report.files if f["kind"] == "project")
        _check_sources(before, absent)
        finished = planner(root / prj, results=results)
        missing_external = _validate(report, finished, root, initial_missing)
        check("verify")
        check("publish")
        _check_tree(root, owned)
        for target, digest in hashes.items():
            check()
            if digest != _sha256_file(target):
                raise OSError(f"Hash mismatch: {target}")
        check()
        _check_sources(before, absent | {Path(item["source"]) for item in missing_external})
        if marker.read_text() != nonce:
            raise OSError(f"Wrong copy marker: {root}")
        _hidden(root, False)
        marker.unlink()
        try:
            _publish_directory_noreplace(root, folder)
        except Exception:
            if root.exists():
                with marker.open("x") as stream:
                    stream.write(nonce)
                remember(marker)
            raise
        return CopyResult(folder, report, changed, warnings, missing_external)

    folder = Path(os.path.abspath(folder))
    if plans is not None and not isinstance(plans, (int, str)):
        plans = tuple(plans)
    for retry in range(2):
        nonce = uuid4().hex
        root = folder.with_name(".ras-" + nonce[:12])
        marker = root / ".copying"
        owned = {}
        try:
            return attempt()
        except _Changed:
            if retry:
                raise
        finally:
            if owned and os.path.lexists(root):
                try:
                    _check_tree(root, owned)
                    if marker.read_text() != nonce:
                        raise ValueError("Wrong marker")
                    for path, (directory, _) in reversed(owned.items()):
                        if directory:
                            path.rmdir()
                        else:
                            path.unlink(missing_ok=True)
                except Exception as exc:
                    raise OSError(f"Unfinished copy retained at {root}: {exc}") from exc
