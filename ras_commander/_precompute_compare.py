"""Compare closed HEC-RAS HDF artifacts by logical objects and decoded values."""

from pathlib import Path, PurePosixPath

import h5py
import numpy as np


_BLOCK_BYTES = 4 * 1024**2
_LOCATION_LIMIT = 8


def _text(name):
    return name.decode("utf-8", errors="surrogateescape") if isinstance(name, bytes) else name


def _inventory(file, subtree):
    """Visit each hard-linked object once, retaining every incoming link."""
    root = file
    for part in PurePosixPath(subtree).parts[1:]:
        name = part.encode("utf-8", errors="surrogateescape")
        if not isinstance(root, h5py.Group) or not isinstance(
            root.get(name, getlink=True), h5py.HardLink
        ):
            return {}, {}
        root = root[name]
    objects, links, canonical = {}, {}, {}
    pending = [(subtree, root)]
    while pending:
        path, obj = pending.pop()
        address = h5py.h5o.get_info(obj.id).addr
        target = canonical.setdefault(address, path)
        links[path] = ("hard", target)
        if target != path:
            continue
        objects[path] = obj
        if isinstance(obj, h5py.Group):
            for name in sorted(obj, key=_text, reverse=True):
                child = f"{path.rstrip('/')}/{_text(name)}"
                link = obj.get(name, getlink=True)
                if isinstance(link, h5py.HardLink):
                    pending.append((child, obj[name]))
                elif isinstance(link, h5py.SoftLink):
                    links[child] = ("soft", _text(link.path))
                else:
                    links[child] = ("external", _text(link.filename), _text(link.path))
    return objects, links


def _locations(shape, dtype):
    if not shape:
        yield ()
        return
    if 0 in shape:
        return
    slots = max(1, _BLOCK_BYTES // max(1, dtype.itemsize))
    # h5py must allocate each variable-length value when it is decoded.
    if dtype.hasobject:
        slots = min(slots, 1024)
    tile = [1] * len(shape)
    for axis in reversed(range(len(shape))):
        tile[axis] = min(slots, shape[axis])
        slots = max(1, slots // tile[axis])
    counts = tuple((size + width - 1) // width for size, width in zip(shape, tile))
    for index in np.ndindex(counts):
        yield tuple(slice(i * width, (i + 1) * width) for i, width in zip(index, tile))


def _collapse(mask, ndim):
    """Reduce HDF array datatype dimensions to one flag per element."""
    return np.any(mask, axis=tuple(range(ndim, mask.ndim)))


def _object_equal(left, right):
    if isinstance(left, np.ndarray) and isinstance(right, np.ndarray):
        return (
            left.dtype == right.dtype and left.shape == right.shape
            and not _different_elements(left, right).any()
        )
    return type(left) is type(right) and bool(left == right)


def _different_elements(left, right):
    """Preserve signed zero and NaN payloads without comparing struct padding."""
    if left.dtype.fields:
        diff = np.zeros(left.shape, dtype=bool)
        for name in left.dtype.names:
            diff |= _collapse(_different_elements(left[name], right[name]), left.ndim)
        return diff
    if left.dtype.hasobject:
        bits = (not _object_equal(a, b) for a, b in zip(left.flat, right.flat))
        return np.fromiter(bits, dtype=bool, count=left.size).reshape(left.shape)
    if not left.dtype.itemsize:
        return np.zeros(left.shape, dtype=bool)
    raw_type = np.dtype((np.void, left.dtype.itemsize))
    a = np.ascontiguousarray(left).reshape(-1).view(raw_type)
    b = np.ascontiguousarray(right).reshape(-1).view(raw_type)
    return (a != b).reshape(left.shape)


def _contains_references(dtype):
    if h5py.check_ref_dtype(dtype) is not None:
        return True
    if dtype.fields:
        return any(_contains_references(dtype.fields[name][0]) for name in dtype.names)
    if dtype.subdtype:
        return _contains_references(dtype.subdtype[0])
    base = h5py.check_vlen_dtype(dtype)
    return isinstance(base, np.dtype) and _contains_references(base)


def _attribute_value(obj, key, attr):
    if attr.dtype.hasobject:
        return np.asarray(obj.attrs[key])
    # Explicit memory type preserves fixed strings and primitive bits. A zeroed
    # destination avoids depending on bytes in any compound alignment gaps.
    value = np.zeros(attr.shape, dtype=attr.dtype)
    attr.read(value, mtype=attr.get_type())
    return value


def _attributes(left, right, path, ignored, report):
    for name in sorted(set(left.attrs) | set(right.attrs), key=_text):
        label = [path, _text(name)]
        ignore = tuple(label) in ignored
        if name not in left.attrs or name not in right.attrs:
            reason = "missing_attribute"
        else:
            a, b = left.attrs.get_id(name), right.attrs.get_id(name)
            at, bt = a.get_type(), b.get_type()
            if at != bt or a.shape != b.shape:
                reason = "type_or_shape"
            elif _contains_references(a.dtype):
                if not ignore:
                    report["unsupported"].append({"attribute": label, "reason": "reference data"})
                    continue
                reason = "reference data not compared"
            else:
                if at.encode() != bt.encode():
                    report["type_encoding_differences"].append({"attribute": label})
                if a.shape is None:
                    continue
                x, y = _attribute_value(left, name, a), _attribute_value(right, name, b)
                if x.shape == y.shape and x.dtype == y.dtype and not _different_elements(x, y).any():
                    continue
                reason = "value"
        category = "ignored_attribute_differences" if ignore else "attribute_differences"
        report[category].append({"attribute": label, "reason": reason})


def _storage(dataset):
    props = dataset.id.get_create_plist()
    return {
        "layout": props.get_layout(),
        "chunks": dataset.chunks,
        "maxshape": dataset.maxshape,
        "filters": tuple(props.get_filter(i)[:3] for i in range(props.get_nfilters())),
        "allocation_time": props.get_alloc_time(),
        "fill_time": props.get_fill_time(),
        "fill_definition": props.fill_value_defined(),
    }


def _payload(left, right):
    count, locations, max_abs = 0, [], None
    if left.shape is None:
        return None
    for location in _locations(left.shape, left.dtype):
        a, b = np.asarray(left[location]), np.asarray(right[location])
        if not location and (a.shape != b.shape or a.dtype != b.dtype):
            diff = np.asarray(True)
        else:
            diff = _collapse(_different_elements(a, b), len(left.shape))
        different = int(np.count_nonzero(diff))
        if not different:
            continue
        count += different
        if len(locations) < _LOCATION_LIMIT:
            offsets = tuple(s.start for s in location)
            for flat in np.flatnonzero(diff)[:_LOCATION_LIMIT - len(locations)]:
                positions = np.unravel_index(flat, diff.shape) if diff.ndim else ()
                locations.append([int(i) + offset for i, offset in zip(positions, offsets)])
        if a.dtype.kind in "fiu" and a.shape == diff.shape:
            finite = diff & np.isfinite(a) & np.isfinite(b)
            if np.any(finite):
                x, y = a[finite], b[finite]
                if a.dtype.kind in "iu":
                    magnitude = max(abs(int(i) - int(j)) for i, j in zip(x, y))
                else:
                    with np.errstate(over="ignore"):
                        magnitudes = np.abs(x.astype(float) - y.astype(float))
                    representable = np.isfinite(magnitudes)
                    if not np.any(representable):
                        continue
                    magnitude = float(np.max(magnitudes[representable]))
                max_abs = magnitude if max_abs is None else max(max_abs, magnitude)
    if not count:
        return None
    return {"differing_values": count, "first_indexes": locations, "max_finite_abs_difference": max_abs}


def _dataset(left, right, path, report):
    a, b = left.id.get_type(), right.id.get_type()
    if a != b or left.shape != right.shape:
        report["structure_differences"].append({"path": path, "reason": "dataset type_or_shape"})
        return
    if a.encode() != b.encode():
        report["type_encoding_differences"].append({"path": path})
    before, after = _storage(left), _storage(right)
    changes = [key for key in before if before[key] != after[key]]
    if left.is_virtual or right.is_virtual or left.external or right.external:
        report["unsupported"].append({"path": path, "reason": "external or virtual dataset storage"})
    elif _contains_references(left.dtype):
        report["unsupported"].append({"path": path, "reason": "reference data"})
    else:
        x, y = np.asarray(left.fillvalue), np.asarray(right.fillvalue)
        if x.shape != y.shape or x.dtype != y.dtype or _different_elements(x, y).any():
            changes.append("fill_value")
        diff = _payload(left, right)
        if diff:
            report["payload_differences"][path] = diff
    if changes:
        report["storage_differences"][path] = changes


def compare_hdf(native: Path, rust: Path, *, subtree="/", ignored_attributes=()) -> dict:
    """Compare exact logical HDF values and report physical storage separately.

    Attribute exceptions are exact ``(absolute_object_path, attribute_name)``
    pairs. Soft and external link targets are recorded without following links.
    External links, reference-valued data and external or virtual datasets require separate
    validation and prevent an equivalence claim. Fixed-width dataset reads are
    tiled across dimensions. Vlen reads limit element counts because individual
    vlen sizes are available only when decoded.
    """
    if not subtree.startswith("/") or ".." in PurePosixPath(subtree).parts:
        raise ValueError("subtree must be an absolute HDF object path")
    subtree = "/" + str(PurePosixPath(subtree)).lstrip("/")
    ignored = set()
    for pair in ignored_attributes:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not all(isinstance(part, str) for part in pair)
                or not pair[0].startswith("/") or not pair[1]):
            raise ValueError("ignored_attributes must contain absolute object path and attribute name pairs")
        ignored.add(tuple(pair))

    with h5py.File(native, "r") as a, h5py.File(rust, "r") as b:
        left, left_links = _inventory(a, subtree)
        right, right_links = _inventory(b, subtree)
        if not left_links and not right_links:
            raise ValueError(f"No hard-linked HDF object at {subtree} in either file")
        report = {
            "native": str(native), "rust": str(rust), "subtree": subtree,
            "native_only": sorted(left_links.keys() - right_links.keys()),
            "rust_only": sorted(right_links.keys() - left_links.keys()),
            "link_differences": [], "structure_differences": [],
            "attribute_differences": [], "ignored_attribute_differences": [],
            "ignored_attributes": sorted(ignored), "payload_differences": {},
            "type_encoding_differences": [], "storage_differences": {},
            "unsupported": [], "dataset_count": 0,
        }
        for path in sorted(left_links.keys() & right_links.keys()):
            lnk, rnk = left_links[path], right_links[path]
            if lnk != rnk:
                report["link_differences"].append({"path": path, "native": lnk, "rust": rnk})
            if lnk[0] == "external" or rnk[0] == "external":
                report["unsupported"].append({"path": path, "reason": "external link target unchecked"})
        for path in sorted(left.keys() & right.keys()):
            x, y = left[path], right[path]
            if type(x) is not type(y):
                report["structure_differences"].append({"path": path, "reason": "object kind"})
                continue
            _attributes(x, y, path, ignored, report)
            if isinstance(x, h5py.Dataset):
                report["dataset_count"] += 1
                _dataset(x, y, path, report)
            elif isinstance(x, h5py.Datatype):
                if x.id != y.id:
                    report["structure_differences"].append({"path": path, "reason": "named datatype"})
                elif x.id.encode() != y.id.encode():
                    report["type_encoding_differences"].append({"path": path})
        report["equivalent"] = not any(report[key] for key in (
            "native_only", "rust_only", "link_differences", "structure_differences",
            "attribute_differences", "payload_differences", "unsupported",
        ))
        return report
