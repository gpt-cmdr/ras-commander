"""Apply and verify the edits in a RasCopy inventory."""

from collections import Counter, defaultdict
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import hashlib
from html import unescape
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import time
from typing import TYPE_CHECKING
from uuid import uuid4
from xml.sax.saxutils import escape

import h5py
import numpy as np

from ._ras_text import _split_ras_records
from .fast_hdf import read_attr, read_dataset
from .RasProject import _publish_directory_noreplace, _release_native_tree
from .RasUtils import RasUtils


if TYPE_CHECKING:
    from .RasCopy import CopyPlan


@dataclass(frozen=True)
class CopyResult:
    """Published folder, original inventory, verified edits and recent saves.

    Each missing_external entry groups the places in the finished copy
    that still name a missing external file or an omitted import source.
    """

    folder: Path
    report: "CopyPlan"
    changed: list[dict]
    warnings: list[str]
    missing_external: list[dict]

    def to_dict(self):
        """Return detached JSON-compatible records, including source names."""
        return dict(asdict(self), folder=str(self.folder))


class CopyChanged(ValueError):
    """The new inventory differs from the one reviewed before copying."""

    def __init__(self, report):
        self.report = report
        super().__init__("The copy inventory changed. Review the new report before copying.")


class CopyBlocked(ValueError):
    """The selected plans need review before copying."""

    def __init__(self, report):
        self.report = report
        super().__init__(report.answer + ". Only a person who reviewed the report can approve make_anyway=True.")


_observed = ContextVar("copy_files", default=None)


class _CloudFile(OSError):
    pass


class _Changed(OSError):
    pass


def _text_spans(raw, edits):
    """Yield non-overlapping byte ranges in the original encoding."""
    bom = 3 if raw.startswith(b"\xef\xbb\xbf") else 0
    try:
        text, encoding = raw[bom:].decode(), "utf-8"
    except UnicodeError:
        bom = 0
        text, encoding = raw.decode("cp1252"), "cp1252"
    if "element" in edits[0]:
        data = text.encode()
        for edit in edits:
            pos = edit["element"]
            tail = data[pos:].decode()
            old, new = edit["old"], edit["new"]
            if not new:
                if not tail.startswith(old):
                    raise ValueError("Mapper layer differs from inventory")
                a, b = 0, len(old)
            else:
                opening = re.match(r"""<(?:[^"'>]|"[^"]*"|'[^']*')*>""", tail)[0]
                key = edit["attribute"].lower()
                attrs = {m[1].lower(): m.span(3) for m in re.finditer(
                    r"""([^\s=]+)\s*=\s*(["'])(.*?)\2""", opening, re.S)}
                if key == "text":
                    a = len(opening)
                    b = tail.index("</", a)
                    a += len(tail[a:b]) - len(tail[a:b].lstrip())
                    b = len(tail[:b].rstrip())
                elif key in attrs:
                    a, b = attrs[key]
                elif key == "relativetovrt" and not old:
                    a = b = len(opening) - 1
                    new = ' relativeToVRT="1"'
                else:
                    raise ValueError(f"Missing attribute {key} at line {edit['line']}")
                value = tail[a:b]
                decoded = (value[9:-3] if value.startswith("<![CDATA[") and value.endswith("]]>")
                           else unescape(value))
                if decoded != old:
                    raise ValueError(f"Unexpected XML value for {key} at line {edit['line']}")
                if a != b:
                    new = escape(new, {'"': "&quot;", "'": "&apos;"})
            start = bom + (pos if encoding == "utf-8" else len(data[:pos].decode().encode(encoding)))
            yield start + len(tail[:a].encode(encoding)), start + len(tail[:b].encode(encoding)), new.encode(encoding)
        return

    lines = _split_ras_records(raw[bom:])
    offsets = [bom]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    for edit in edits:
        i = edit["line"] - 1
        old, new = edit["old"].encode(encoding), edit["new"].encode(encoding)
        start = offsets[i]
        if "insert_before" in edit:
            ending = lines[0][len(lines[0].rstrip(b"\r\n")):]
            yield start, start, new + ending if ending else b"\r\n" + new
        elif "key" not in edit and lines[i].rstrip(b"\r\n") == old:
            yield start, start + len(old) if new else offsets[i + 1], new
        else:
            at = lines[i].rfind(old)
            if at < 0 or "key" not in edit or (lines[i].count(old) > 1 and
                    not lines[i][:at].rstrip(b' "').endswith(b"=")):
                raise ValueError(f"Unexpected value on line {i+1}")
            yield start + at, start + at + len(old), new


def _text_bytes(raw, edits):
    data = bytearray(raw)
    for a, b, replacement in sorted(_text_spans(raw, edits), reverse=True):
        data[a:b] = replacement
    return bytes(data)


def _verify_text(source, target, edits, check):
    original, written = _read_bytes(source, check), _read_bytes(target, check)
    i = j = 0
    for a, b, replacement in sorted(_text_spans(original, edits)):
        end = j + a - i
        if (a < i or original[i:a] != written[j:end]
                or written[end:end + len(replacement)] != replacement):
            raise ValueError(f"Text verification failed: {target}")
        i, j = b, end + len(replacement)
    if original[i:] != written[j:]:
        raise ValueError(f"Text verification failed: {target}")


def _replacement(obj, key, edits, source):
    field = obj.id if key is None else obj.attrs.get_id(key)
    tid = field.get_type().copy()
    value = obj[()] if key is None else obj.attrs[key]
    result = np.array(value, copy=True, dtype=object)
    for edit in edits:
        i = edit["index"]
        old, new = result.flat[i], edit["new"]
        if isinstance(old, bytes):
            try:
                old = old.decode()
                new = new.encode()
            except UnicodeError:
                old = old.decode("cp1252")
                new = new.encode("cp1252")
        if old.strip(" \0") != edit["old"]:
            raise ValueError("HDF value differs from inventory")
        if not tid.is_variable_str():
            size = len(new) + (tid.get_strpad() == h5py.h5t.STR_NULLTERM)
            if size > tid.get_size():
                if key is None or field.shape != ():
                    raise ValueError(f"{source} {obj.name} {key or ''}: fixed HDF string "
                                     f"holds {tid.get_size()} bytes, needs {size}")
                tid.set_size(size)
        result.flat[i] = new
    return result.astype(tid.dtype)[()], tid


def _same_values(a, b, original, copy):
    if isinstance(a, h5py.Reference):
        if type(a) is not type(b) or bool(a) != bool(b):
            return False
        if not a:
            return True
        if original[a].name != copy[b].name:
            return False
        if isinstance(a, h5py.RegionReference):
            return (h5py.h5r.get_region(a, original.id).encode()
                    == h5py.h5r.get_region(b, copy.id).encode())
        return True
    a, b = np.asarray(a), np.asarray(b)
    if a.shape != b.shape or a.dtype != b.dtype:
        return False
    if not a.dtype.hasobject:
        return a.tobytes() == b.tobytes()
    if a.dtype.names:
        return all(_same_values(a[k], b[k], original, copy) for k in a.dtype.names)
    if not a.shape:
        # Scalar compound fields can wrap an HDF reference or a variable-length array.
        left, right = a.item(), b.item()
        if isinstance(left, (h5py.Reference, np.ndarray)):
            return _same_values(left, right, original, copy)
        return left == right
    return all(_same_values(x, y, original, copy) for x, y in zip(a.flat, b.flat))


def _blocks(dataset):
    # Split along a later dimension if even one row exceeds the read budget.
    size = dataset.dtype.itemsize
    for axis in reversed(range(dataset.ndim)):
        if size * dataset.shape[axis] > (4 << 20) or axis == 0:
            break
        size *= dataset.shape[axis]
    step = max(1, (4 << 20) // size)
    for prefix in np.ndindex(dataset.shape[:axis]):
        for i in range(0, dataset.shape[axis], step):
            yield prefix + (slice(i, i + step),)


def _verify_hdf(source, target, expected, check, resized=None):
    """Compare each hard link by object address and visit each object once."""
    def equal(a, b, label):
        if not _same_values(a, b, original, copy):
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
                if (resized or {}).get((name, key), a.get_type()) != b.get_type() or a.shape != b.shape:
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
                    for block in _blocks(obj):
                        check()
                        equal(read_dataset(obj, block), read_dataset(other, block), name)
            elif obj.id != other.id:
                raise ValueError(f"HDF datatype changed at {name}")
        visit("", original["/"])
        original.visititems(visit)


def _edit(source, target, edits, check):
    if target.suffix.lower() != ".hdf":
        try:
            data = _text_bytes(_read_bytes(target, check), edits)
        except ValueError as exc:
            raise ValueError(f"{target.name}: {exc}") from exc
        target.write_bytes(data)
        _verify_text(source, target, edits, check)
        return
    fields = defaultdict(list)
    for edit in edits:
        fields[edit["object"], None if edit.get("dataset") else edit["attribute"]].append(edit)
    expected, resized = {}, {}
    with h5py.File(target, "r+") as h:
        for (name, key), changes in fields.items():
            obj = h[name]
            new, tid = _replacement(obj, key, changes, source)
            expected[name, key] = new
            if key is None:
                obj[()] = new
            elif tid != obj.attrs.get_id(key).get_type():
                # Only scalar fixed strings can grow. Preserve cset and padding.
                resized[name, key] = tid
                del obj.attrs[key]
                attr = h5py.h5a.create(obj.id, key.encode(), tid, h5py.h5s.create(h5py.h5s.SCALAR))
                attr.write(np.asarray(new, dtype=tid.dtype))
            else:
                obj.attrs.modify(key, new)
    _verify_hdf(source, target, expected, check, resized)


_poll = ContextVar("copy_poll", default=None)


def _chunks(stream, check):
    while True:
        if check:
            check()
        chunk = stream.read(4 << 20)
        if not chunk:
            break
        yield chunk


def _read_bytes(path, check=None):
    check = check or _poll.get()
    if not check:
        return path.read_bytes()
    with path.open("rb") as stream:
        return b"".join(_chunks(stream, check))


def _hash(path, check):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in _chunks(stream, check):
            digest.update(chunk)
    return digest.hexdigest()


def _regular(path, *, expected_directory=False):
    """Permit hydrated Windows cloud entries, never name-surrogate links."""
    info = path.lstat()
    flags = getattr(info, "st_file_attributes", 0)
    tag = getattr(info, "st_reparse_tag", 0)
    if (flags & 0x400 and (tag & ~0xF000 != 0x9000001A or flags & 0x441000)
            or not (stat.S_ISDIR if expected_directory else stat.S_ISREG)(info.st_mode)):
        raise OSError(f"Unexpected link, reparse point or file type: {path}")
    return info


def _identity(path):
    info = _regular(path, expected_directory=True)
    return info.st_dev, info.st_ino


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
        return Counter((name, loc["old"]) for _, name, loc in rows if loc.get("reason") != "import history")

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
        if loc.get("reason") == "import history":
            if path.is_file():
                continue
        elif path.is_absolute():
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
        info = _regular(path, expected_directory=directory)
        if identity != (info.st_dev, info.st_ino) or not directory and info.st_nlink != 1:
            raise OSError(f"Replaced or linked entry: {path}")
        if directory:
            for child in path.iterdir():
                visit(child)
    visit(root)
    if seen != owned.keys():
        raise OSError(f"Missing staged entries: {owned.keys() - seen}")


def make_copy(planner, project, folder, plans, results, make_anyway, progress, stopped, reviewed=None):
    if reviewed is not None and not isinstance(reviewed, str):
        raise TypeError("reviewed must be the fingerprint of a CopyPlan")
    if reviewed is not None and not reviewed.strip():
        raise ValueError("reviewed must be the fingerprint of a CopyPlan, not empty")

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
            return report, {Path(f["source"]): observed[Path(f["source"])] for f in report.files}
        finally:
            _observed.reset(token)

    def remember(path, directory=False):
        info = _regular(path, expected_directory=directory)
        owned[path] = directory, (info.st_dev, info.st_ino)

    def attempt():
        check("plan")
        report, before = inventory()
        if reviewed is not None and report.fingerprint != reviewed:
            raise CopyChanged(report)
        if not make_anyway and any(not p["can_run"] for p in report.plans.values()):
            raise CopyBlocked(report)
        check("destination")
        names = _destination(folder, root, report)
        initial_missing = list(_missing(report))
        absent = {Path(source) for source, _, loc in initial_missing if loc.get("reason") != "import history"}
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
                    for chunk in _chunks(src, check):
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
            check("recheck", f["destination"])
            source = Path(f["source"])
            try:
                actual = _hash(source, check)
            except FileNotFoundError as exc:
                raise _Changed(f"Source disappeared: {source}") from exc
            if hashes[root / f["destination"]] != actual:
                raise _Changed(f"Source bytes changed: {source}")
        after, stamps = inventory()
        if reviewed is not None and after.fingerprint != reviewed:
            raise CopyChanged(after)
        if (before != stamps or after.files != report.files or after.changes != report.changes
                or after.answer != report.answer):
            diff = next((p for p in before.keys() | stamps.keys() if before.get(p) != stamps.get(p)), project)
            raise _Changed(f"Source inventory changed: {diff}")
        _check_tree(root, owned)
        for f in report.files:
            source, target = Path(f["source"]), root / f["destination"]
            if edits[f["source"]]:
                check("edit", f["destination"])
                _check_tree(root, owned)
                if hashes[target] != _hash(target, check):
                    raise OSError(f"Hash mismatch: {target}")
                _edit(source, target, edits[f["source"]], check)
                changed.append(dict(destination=f["destination"], before=hashes[target],
                                    after=_hash(target, check), changes=edits[f["source"]]))
                hashes[target] = changed[-1]["after"]
            os.utime(target, ns=(source.stat().st_atime_ns, before[source][3]))
        check("validate")
        prj = next(f["destination"] for f in report.files if f["kind"] == "project")
        _check_sources(before, absent)
        finished = planner(root / prj, results=results)
        missing_external = _validate(report, finished, root, initial_missing)
        _check_tree(root, owned)
        verified = {}
        for target, digest in hashes.items():
            check("verify", target.relative_to(root).as_posix())
            verified[target] = _stamp(target)
            if digest != _hash(target, check):
                raise OSError(f"Hash mismatch: {target}")
        check("publish")
        _check_tree(root, owned)
        _check_sources(before, absent | {Path(item["source"]) for item in missing_external})
        for target, stamp in verified.items():
            if _stamp(target) != stamp:
                raise OSError(f"Hash mismatch after verification: {target}")
        if marker.read_text() != nonce:
            raise OSError(f"Wrong copy marker: {root}")
        for item in missing_external:
            path = Path(item["source"])
            if path.is_relative_to(root.resolve()):
                item["source"] = str(folder / path.relative_to(root.resolve()))
        _hidden(root, False)
        marker.unlink()
        try:
            _publish_directory_noreplace(root, folder, directory_identity=_identity)
        except Exception:
            if root.exists():
                with marker.open("x") as stream:
                    stream.write(nonce)
                remember(marker)
            raise
        return CopyResult(folder, report, changed, warnings, missing_external)

    raw = PureWindowsPath(folder)
    for part in raw.parts:
        if part in (raw.anchor, ".."):
            continue
        if (part.rstrip(" .") != part or re.search(r'[\x00-\x1f<>:"|?*]', part)
                or RasUtils.is_windows_reserved_name(part.split(".", 1)[0].rstrip())):
            raise ValueError(f"Unsafe destination: {folder}")
    folder = Path(os.path.abspath(folder))
    if plans is not None and not isinstance(plans, (int, str)):
        plans = tuple(plans)
    for retry in range(2):
        nonce = uuid4().hex
        root = folder.with_name(".ras-" + nonce[:12])
        marker = root / ".copying"
        owned = {}
        polling = _poll.set(check)
        try:
            return attempt()
        except BaseException as error:
            if owned and os.path.lexists(root):
                try:
                    _release_native_tree(root)
                    _check_tree(root, owned)
                    if marker.read_text() != nonce:
                        raise ValueError("Wrong marker")
                    for path, (directory, _) in reversed(owned.items()):
                        if directory:
                            path.rmdir()
                        else:
                            path.unlink(missing_ok=True)
                except Exception as exc:
                    note = f"Unfinished copy retained at {root}: {exc}"
                    if isinstance(error, OSError) and error.strerror:
                        error.strerror += ". " + note
                    else:
                        error.args = (f"{error}. {note}",)
                    raise error from exc
            if retry or not isinstance(error, _Changed):
                raise
        finally:
            _poll.reset(polling)
