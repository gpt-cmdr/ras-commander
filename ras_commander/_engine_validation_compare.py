"""Strict typed comparisons for engine-stage receipts."""

import math
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import product
from pathlib import Path

import h5py
import numpy as np


# The fast-unsteady parity harness identifies these run-clock attributes.
_UNSTEADY = "/Results/Unsteady"
_SUMMARY = f"{_UNSTEADY}/Summary"
_CLOCK = {"Run Time Window", "Computation Time Total", "Computation Time DSS"}
# Preserve this fixed HEC-RAS name in receipts. Other logical paths can contain
# model-authored names and are represented by hashes in public evidence.
_PUBLIC_DATASET_NAMES = {
    f"{_UNSTEADY}/Output/Output Blocks/Computation Block/Global/Cross Section Only":
        "Cross Section Only",
}
# Geometry preprocessing restamps this per-area attribute after a new run.
_GEOMETRY_CLOCK = "Property Tables Last Computed"
_PRECOMPUTE_VOLATILE = {
    ("/Geometry", "Geometry Time"),
    ("/Event Conditions", "Date Processed"),
    ("/Plan Data/Plan Information", "Project Filename"),
}
_BLOCK_BYTES = 4 * 1024**2


class NativeIncomplete(ValueError):
    """The native artifact cannot serve as a comparison reference."""

    def __init__(self, issue: str, message: str):
        super().__init__(message)
        self.issue = issue


@dataclass
class Difference:
    """Comparison of one HDF object or sidecar."""

    artifact: str
    path: str
    issues: list[str] = field(default_factory=list)
    max_abs_diff: float | None = None
    abs_tolerance: float | None = None
    object_kind: str | None = None
    dataset_name: str | None = None

    @property
    def path_sha256(self):
        return sha256(self.path.encode("utf-8")).hexdigest()


def _typed_equal(a, b):
    if a is None or b is None:
        return a is b
    if isinstance(a, h5py.Empty) or isinstance(b, h5py.Empty):
        return isinstance(a, h5py.Empty) and isinstance(b, h5py.Empty) and a.dtype == b.dtype
    a, b = np.asarray(a), np.asarray(b)
    if a.shape != b.shape or a.dtype != b.dtype:
        return False
    if a.dtype.names:
        return all(_typed_equal(a[name], b[name]) for name in a.dtype.names)
    if a.dtype.hasobject:
        return all(
            _typed_equal(x, y) if isinstance(x, np.ndarray) and isinstance(y, np.ndarray)
            else type(x) is type(y) and isinstance(x, (str, bytes)) and x == y
            for x, y in zip(a.flat, b.flat)
        )
    return a.tobytes() == b.tobytes()


def _volatile(path, name, artifact):
    return (
        artifact == "results_hdf" and (path == _SUMMARY or path.startswith(_SUMMARY + "/"))
        and name in _CLOCK
    ) or (
        artifact == "geometry_hdf" and path.startswith("/Geometry/2D Flow Areas/")
        and path.count("/") == 3 and name == _GEOMETRY_CLOCK
    ) or (
        artifact == "plan_hdf" and (path, name) in _PRECOMPUTE_VOLATILE
    )


def _attributes(a, b, artifact):
    issues = []
    for name in sorted(a.attrs.keys() | b.attrs.keys()):
        both = name in a.attrs and name in b.attrs
        if both:
            aid, bid = a.attrs.get_id(name), b.attrs.get_id(name)
            same = (
                aid.get_type().equal(bid.get_type()) and aid.shape == bid.shape
                and _typed_equal(a.attrs[name], b.attrs[name])
            )
        else:
            same = False
        if not same:
            issue = "volatile" if _volatile(a.name, name, artifact) else "attributes"
            if issue not in issues:
                issues.append(issue)
    return issues


def _layout(dataset):
    props = dataset.id.get_create_plist()
    if props.get_external_count() or dataset.is_virtual:
        raise ValueError("External and virtual HDF data storage cannot be compared")
    return (
        props.get_layout(), dataset.chunks, dataset.maxshape,
        tuple(props.get_filter(i) for i in range(props.get_nfilters())),
        props.fill_value_defined(), props.get_fill_time(), props.get_alloc_time(),
        props.get_attr_creation_order(),
    )


def _inventory(root):
    """Index hard-link paths and record their canonical target within the scope."""
    objects, seen = {}, {}
    pending = [(root.name, root, frozenset())]
    while pending:
        path, obj, parents = pending.pop()
        address = h5py.h5o.get_info(obj.id).addr
        if address in parents:
            raise ValueError("HDF group cycles cannot be compared")
        canonical = seen.setdefault(address, path)
        objects[path] = obj, canonical
        if path == canonical and isinstance(obj, h5py.Group):
            for name in sorted(obj, reverse=True):
                if not isinstance(obj.get(name, getlink=True), h5py.HardLink):
                    raise ValueError("Soft and external HDF links cannot be compared")
                child = f"{path.rstrip('/')}/{name}"
                pending.append((child, obj[name], parents | {address}))
    return objects


def _blocks(dataset):
    if not dataset.shape:
        yield ()
        return
    # Bound memory even when a single leading-axis row is very wide.
    remaining = max(1, _BLOCK_BYTES // max(dataset.dtype.itemsize, 1))
    sizes = []
    for length in reversed(dataset.shape):
        width = max(1, min(length, remaining))
        sizes.insert(0, width)
        remaining = max(1, remaining // width)
    for start in product(*(range(0, n, size) for n, size in zip(dataset.shape, sizes))):
        yield tuple(slice(i, i + size) for i, size in zip(start, sizes))


def _float_delta(a, b):
    a, b = a.astype(np.longdouble), b.astype(np.longdouble)
    if not np.array_equal(np.isnan(a), np.isnan(b)):
        return math.inf
    finite = np.isfinite(a)
    if not np.array_equal(finite, np.isfinite(b)) or not np.array_equal(
        a[~finite], b[~finite], equal_nan=True
    ):
        return math.inf
    with np.errstate(over="ignore"):
        return np.max(np.abs(a[finite] - b[finite]), initial=0)


def _dataset(a, b, row, tolerance):
    if not a.id.get_type().equal(b.id.get_type()):
        row.issues.append("dtype")
    if a.shape != b.shape:
        row.issues.append("shape")
    if _layout(a) != _layout(b) or not _typed_equal(a.fillvalue, b.fillvalue):
        row.issues.append("layout")
    if "dtype" in row.issues or "shape" in row.issues or a.shape is None:
        return
    if h5py.check_ref_dtype(a.dtype) is not None:
        raise ValueError("HDF references cannot be compared")
    changed, maximum = False, 0.0
    for index in _blocks(a):
        x, y = np.asarray(a[index]), np.asarray(b[index])
        if not _typed_equal(x, y):
            changed = True
            if a.dtype.kind == "f":
                maximum = max(maximum, _float_delta(x, y))
    if changed:
        if a.dtype.kind == "f" and math.isfinite(maximum):
            row.max_abs_diff = float(maximum)
            row.abs_tolerance = tolerance
        row.issues.append(
            "within_tolerance"
            if a.dtype.kind == "f" and tolerance is not None and maximum <= tolerance
            else "values"
        )


def _scope(hdf, root, artifact, *, reference):
    parent = hdf
    for part in root.strip("/").split("/") if root != "/" else ():
        link = parent.get(part, getlink=True) if isinstance(parent, h5py.Group) else None
        if link is None:
            message = f"{artifact} is missing the required HDF root"
            if reference:
                raise NativeIncomplete("artifact_unusable", message)
            raise ValueError(message)
        if not isinstance(link, h5py.HardLink):
            raise ValueError("The HDF comparison scope contains a non-hard link")
        parent = parent[part]
    return hdf[root]


def _compare_hdf(reference, candidate, artifact, root, tolerances):
    try:
        native = h5py.File(reference, "r")
    except OSError as exc:
        raise NativeIncomplete("artifact_unusable", f"Native {artifact} is unreadable") from exc
    with native:
        aa = _inventory(_scope(native, root, artifact, reference=True))
        if not any(isinstance(obj, h5py.Dataset) and obj.size for obj, _ in aa.values()):
            raise NativeIncomplete("artifact_unusable", f"Native {artifact} has no nonempty datasets")
        with h5py.File(candidate, "r") as rust:
            bb = _inventory(_scope(rust, root, artifact, reference=False))
            return _compare_inventory(aa, bb, artifact, tolerances)


def _compare_inventory(aa, bb, artifact, tolerances):
    datasets = {
        path: canonical for path, (obj, canonical) in aa.items() if isinstance(obj, h5py.Dataset)
    }
    limits = {}
    for path, value in tolerances.items():
        if path not in datasets:
            raise ValueError("A tolerance path does not identify a reference dataset")
        if limits.setdefault(datasets[path], value) != value:
            raise ValueError("A dataset and its hard links require the same tolerance")
    rows = []
    for path in sorted(aa.keys() | bb.keys()):
        row = Difference(artifact, path)
        x, x_canonical = aa.get(path, (None, None))
        y, y_canonical = bb.get(path, (None, None))
        present = x if x is not None else y
        if isinstance(present, h5py.Dataset):
            canonical = x_canonical if x is not None else y_canonical
            row.object_kind = "dataset" if path == canonical else "dataset_alias"
        elif isinstance(present, h5py.Group):
            row.object_kind = "group"
        else:
            row.object_kind = "datatype"
        if x is None or y is None:
            row.issues.append("missing_reference" if x is None else "missing_candidate")
            if isinstance(present, h5py.Dataset):
                row.dataset_name = _PUBLIC_DATASET_NAMES.get(path)
        elif type(x) is not type(y):
            row.issues.append("object_type")
        elif x_canonical != y_canonical:
            row.issues.append("layout")
        elif path == x_canonical:
            row.issues.extend(_attributes(x, y, artifact))
            if isinstance(x, h5py.Dataset):
                tolerance = limits.get(path)
                if tolerance is not None and x.dtype.kind != "f":
                    raise ValueError("Tolerances require floating-point datasets")
                _dataset(x, y, row, tolerance)
            elif isinstance(x, h5py.Datatype) and not x.id.equal(y.id):
                row.issues.append("dtype")
            elif isinstance(x, h5py.Group):
                left, right = x.id.get_create_plist(), y.id.get_create_plist()
                if (left.get_link_creation_order(), left.get_attr_creation_order()) != (
                    right.get_link_creation_order(), right.get_attr_creation_order()
                ):
                    row.issues.append("layout")
        rows.append(row)
    return rows


def _same_bytes(a: Path, b: Path):
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as x, b.open("rb") as y:
        return all(chunk == y.read(len(chunk)) for chunk in iter(lambda: x.read(_BLOCK_BYTES), b""))


def compare_artifacts(reference, candidate, expected, *, tolerances=None):
    """Compare explicit artifact roles; raise on missing or incomplete evidence."""
    if not expected or set(reference) != set(expected) or set(candidate) != set(expected):
        raise ValueError("Artifact sets must match the nonempty stage contract")
    tolerances = tolerances or {}
    if tolerances.keys() - {role for role, root in expected.items() if root}:
        raise ValueError("Tolerance artifact is outside the stage contract")
    for role, path in reference.items():
        if not path.is_file() or not path.stat().st_size:
            raise NativeIncomplete("artifact_unusable", f"Missing or empty native {role} artifact")
    rows, bytes_equal = [], True
    for role, root in expected.items():
        left, right = reference[role], candidate[role]
        if not right.is_file() or not right.stat().st_size:
            raise ValueError(f"Missing or empty candidate {role} artifact")
        if root:
            rows.extend(_compare_hdf(left, right, role, root, tolerances.get(role, {})))
        exact = _same_bytes(left, right)
        bytes_equal &= exact
        if root is None:
            rows.append(Difference(role, "/", [] if exact else ["values"], object_kind="sidecar"))
    issues = {issue for row in rows for issue in row.issues}
    if issues - {"volatile", "within_tolerance"}:
        status = "mismatch"
    elif "within_tolerance" in issues:
        status = "L2"
    else:
        status = "bitwise" if bytes_equal and not issues else "L1"
    return status, rows
