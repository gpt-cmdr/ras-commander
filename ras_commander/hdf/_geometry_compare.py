"""Equivalence comparison of two compiled HEC-RAS geometry HDFs."""

from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple, Union

import h5py
import numpy as np

#: Attributes HEC-RAS rewrites on every geometry compile.
DEFAULT_IGNORED_ATTRIBUTES = ("Geometry Time",)
_ABSENT = "<absent>"


@dataclass(frozen=True)
class GeometryHdfDifference:
    """First difference found between two geometry HDFs.

    Attributes:
        kind: ``missing_object``, ``object_type``, ``link``,
            ``missing_attribute``, ``attribute_dtype``, ``attribute_shape``,
            ``attribute_value``, ``dtype``, ``shape`` or ``value``.
        path: HDF path of the group or dataset.
        attribute: Attribute name for the attribute kinds, otherwise ``None``.
        field: Compound field name of a differing value, otherwise ``None``.
        index: Array index of a differing value, otherwise ``None``.
        first: Type, shape or value in the first file (``"<absent>"`` if missing).
        second: The same for the second file.
    """

    kind: str
    path: str
    attribute: Optional[str] = None
    field: Optional[str] = None
    index: Optional[Tuple[int, ...]] = None
    first: Any = None
    second: Any = None

    def __str__(self) -> str:
        where = self.path
        if self.attribute is not None:
            where += f" attribute {self.attribute!r}"
        if self.field:
            where += f" field {self.field!r}"
        if self.index:
            where += f" index {list(self.index)}"
        return f"{self.kind}: {where}: {self.first!r} != {self.second!r}"


@dataclass(frozen=True)
class GeometryHdfComparison:
    """Result of ``HdfBase.compare_geometry_hdfs``; true when equivalent.

    Attributes:
        first_hdf: First file compared.
        second_hdf: Second file compared.
        equivalent: No difference outside the ignore list and tolerance.
        first_difference: The difference that ended the comparison, or ``None``.
        ignore_attributes: Attribute names that were ignored if present.
        ignored: One record per ignored attribute found: ``path``,
            ``attribute``, ``state`` (``identical``, ``different``,
            ``only_first`` or ``only_second``), ``first`` and ``second``.
        within_tolerance: One record per dataset whose values differ by no
            more than the tolerance: ``path``, ``tolerance``, ``max_abs_diff``.
        external_links: External links whose targets were not read.
        groups_compared: Groups compared.
        datasets_compared: Datasets compared.
        attributes_compared: Attributes compared, excluding ignored ones.

    When a difference is found, the comparison stops there, so the records and
    counts cover only what was reached before it.
    """

    first_hdf: Path
    second_hdf: Path
    equivalent: bool
    first_difference: Optional[GeometryHdfDifference] = None
    ignore_attributes: Tuple[str, ...] = ()
    ignored: List[Dict[str, Any]] = field(default_factory=list)
    within_tolerance: List[Dict[str, Any]] = field(default_factory=list)
    external_links: List[str] = field(default_factory=list)
    groups_compared: int = 0
    datasets_compared: int = 0
    attributes_compared: int = 0

    def __bool__(self) -> bool:
        return self.equivalent

    @property
    def identical(self) -> bool:
        """Equivalent without relying on the ignore list, tolerance or unread links."""
        return (
            self.equivalent
            and all(item["state"] == "identical" for item in self.ignored)
            and not self.within_tolerance
            and not self.external_links
        )

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe dictionary."""
        out = asdict(self)
        out.update(
            first_hdf=str(self.first_hdf),
            second_hdf=str(self.second_hdf),
            ignore_attributes=list(self.ignore_attributes),
            identical=self.identical,
        )
        difference = out["first_difference"]
        if difference and difference["index"] is not None:
            difference["index"] = list(difference["index"])
        return out


class _Difference(Exception):
    def __init__(self, **values):
        self.difference = GeometryHdfDifference(**values)


def _display(value: Any) -> Any:
    """Return a short JSON-safe form of one HDF value."""
    if isinstance(value, np.ndarray) and value.size == 1 and value.dtype.names is None:
        value = value.reshape(-1)[0]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="backslashreplace")
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= 200 else text[:197] + "..."


def _type_name(dtype: np.dtype) -> str:
    """Describe an HDF type, ignoring byte order and compound padding.

    NumPy treats every variable-length, string and reference type as
    ``object``, so plain dtype equality would miss those differences.
    """
    if dtype.names:
        return "{" + ", ".join(f"{n}: {_type_name(dtype[n])}" for n in dtype.names) + "}"
    if dtype.subdtype:
        base, shape = dtype.subdtype
        return f"{_type_name(base)}{list(shape)}"
    text = h5py.check_string_dtype(dtype)
    if text is not None:
        length = "variable" if text.length is None else text.length
        return f"string[{length}, {text.encoding}]"
    vlen = h5py.check_vlen_dtype(dtype)
    if vlen is not None:
        return f"vlen[{_type_name(np.dtype(vlen))}]"
    reference = h5py.check_ref_dtype(dtype)
    if reference is not None:
        return reference.__name__
    enum = h5py.check_enum_dtype(dtype)
    if enum is not None:
        return f"enum[{dtype.newbyteorder('=')}, {sorted(enum.items())}]"
    return str(dtype.newbyteorder("="))


def _blocks(shape: Tuple[int, ...], itemsize: int, chunks, block_bytes: int) -> Iterator[tuple]:
    """Yield selections covering ``shape``, each within ``block_bytes`` (or one element)."""
    if 0 in shape:
        return
    if not shape:
        yield ()
        return
    axis = 0
    while axis < len(shape) - 1 and itemsize * math.prod(shape[axis + 1:]) > block_bytes:
        axis += 1
    step = max(1, block_bytes // max(1, itemsize * math.prod(shape[axis + 1:])))
    if chunks and step > chunks[axis]:
        step -= step % chunks[axis]  # do not decompress a chunk twice
    for outer in np.ndindex(*shape[:axis]):
        lead = tuple(slice(i, i + 1) for i in outer)
        for start in range(0, shape[axis], step):
            yield (*lead, slice(start, min(start + step, shape[axis])))


class _Comparer:
    def __init__(self, ignore: Tuple[str, ...], tolerance, block_bytes: int):
        # One value comparison is shared with the Rust preprocessing comparison.
        from ..geom._rust_preprocess import _tolerance_for, _value_diffs

        self._value_diffs, self._tolerance_for = _value_diffs, _tolerance_for
        self.ignore, self.tolerance, self.block_bytes = ignore, tolerance, block_bytes
        self.ignored: List[Dict[str, Any]] = []
        self.within_tolerance: List[Dict[str, Any]] = []
        self.external_links: List[str] = []
        self.groups = self.datasets = self.attributes = 0
        self.visited = set()

    # -- values -----------------------------------------------------------

    def _object_equal(self, a: Any, b: Any, files) -> bool:
        if isinstance(a, h5py.RegionReference) or isinstance(b, h5py.RegionReference):
            raise TypeError("HDF region references are not supported by the comparison")
        if isinstance(a, h5py.Reference) and isinstance(b, h5py.Reference):
            return (files[0][a].name if a else None) == (files[1][b].name if b else None)
        if isinstance(a, np.ndarray) and isinstance(b, np.ndarray):
            return a.shape == b.shape and self._first(a, b, 0.0, files)[0] is None
        return type(a) is type(b) and a == b

    def _first(self, a: np.ndarray, b: np.ndarray, tolerance: float, files):
        """Return ``((index, field) or None, largest accepted difference)``."""
        if not a.size:
            return None, 0.0
        if a.dtype.names:
            found, accepted = [], 0.0
            for name in a.dtype.names:
                hit, used = self._first(a[name], b[name], tolerance, files)
                accepted = max(accepted, used)
                if hit is not None:
                    found.append((hit[0], f"{name}.{hit[1]}" if hit[1] else name))
            # The lowest element first; compound field order breaks ties.
            return (min(found, key=lambda hit: hit[0][: a.ndim]) if found else None), accepted
        accepted = 0.0
        if a.dtype.kind == "O":
            unequal = np.array(
                [not self._object_equal(x, y, files) for x, y in zip(a.ravel(), b.ravel())]
            ).reshape(a.shape)
        elif a.dtype.kind in "SU":
            unequal = a != b
        else:
            unequal, diff, _ulp = self._value_diffs(a, b)
            if a.dtype.kind == "f":
                allowed = unequal & (diff <= tolerance)
                if allowed.any():
                    accepted = float(diff[allowed].max())
                    unequal = unequal & ~allowed
        flat = np.flatnonzero(unequal)
        if not flat.size:
            return None, accepted
        return (tuple(int(i) for i in np.unravel_index(flat[0], unequal.shape)), None), accepted

    @staticmethod
    def _pick(array: np.ndarray, hit) -> Any:
        index, name = hit
        for part in (name or "").split(".") if name else ():
            array = array[part]
        return _display(array[index])

    # -- attributes -------------------------------------------------------

    @staticmethod
    def _attribute(obj, name: str) -> np.ndarray:
        value = obj.attrs[name]
        if isinstance(value, h5py.Empty):
            return np.empty(0)
        if isinstance(value, np.ndarray):
            return np.atleast_1d(value)
        boxed = np.empty(1, dtype=getattr(value, "dtype", object))
        boxed[0] = value
        return boxed

    def _compare_attributes(self, path: str, a, b, files) -> None:
        for name in sorted(set(a.attrs) | set(b.attrs)):
            in_a, in_b = name in a.attrs, name in b.attrs
            difference = None
            if not (in_a and in_b):
                kind = "missing_attribute"
                difference = [
                    _display(self._attribute(o, name)) if present else _ABSENT
                    for o, present in ((a, in_a), (b, in_b))
                ] + [None]
            else:
                ids = a.attrs.get_id(name), b.attrs.get_id(name)
                types = [_type_name(i.dtype) for i in ids]
                shapes = [None if o.attrs[name] is None or isinstance(o.attrs[name], h5py.Empty)
                          else tuple(i.shape) for o, i in zip((a, b), ids)]
                if types[0] != types[1]:
                    kind, difference = "attribute_dtype", [*types, None]
                    if shapes == [(), ()] and all(i.dtype.kind == "S" for i in ids):
                        # HEC-RAS sizes a string attribute to its text, so
                        # report different text rather than different lengths.
                        texts = [_display(self._attribute(o, name)) for o in (a, b)]
                        if texts[0] != texts[1]:
                            kind, difference = "attribute_value", [*texts, None]
                elif shapes[0] != shapes[1]:
                    kind, difference = "attribute_shape", [*map(_display, shapes), None]
                else:
                    va, vb = self._attribute(a, name), self._attribute(b, name)
                    hit, _ = self._first(va, vb, 0.0, files)
                    if hit is not None:
                        kind = "attribute_value"
                        difference = [self._pick(va, hit), self._pick(vb, hit), hit]
            if name in self.ignore:
                state = (
                    "only_first" if not in_b else "only_second" if not in_a
                    else "different" if difference else "identical"
                )
                self.ignored.append({
                    "path": path, "attribute": name, "state": state,
                    "first": _display(self._attribute(a, name)) if in_a else _ABSENT,
                    "second": _display(self._attribute(b, name)) if in_b else _ABSENT,
                })
                continue
            if difference:
                first, second, hit = difference
                raise _Difference(
                    kind=kind, path=path, attribute=name, first=first, second=second,
                    field=hit[1] if hit else None,
                    index=hit[0] if hit and va.size > 1 else None,
                )
            self.attributes += 1

    # -- objects ----------------------------------------------------------

    def _compare_dataset(self, path: str, a: h5py.Dataset, b: h5py.Dataset, files) -> None:
        types = _type_name(a.dtype), _type_name(b.dtype)
        if types[0] != types[1]:
            raise _Difference(kind="dtype", path=path, first=types[0], second=types[1])
        if a.shape != b.shape:
            raise _Difference(
                kind="shape", path=path, first=_display(a.shape), second=_display(b.shape)
            )
        self.datasets += 1
        if a.shape is None:
            return
        tolerance = self._tolerance_for(self.tolerance, path) or 0.0
        largest = 0.0
        for selection in _blocks(a.shape, a.dtype.itemsize, a.chunks, self.block_bytes):
            blocks = []
            for dataset in (a, b):
                value = dataset[selection]
                if not isinstance(value, np.ndarray):
                    boxed = np.empty(1, dtype=dataset.dtype)
                    boxed[0] = value
                    value = boxed
                blocks.append(value)
            hit, accepted = self._first(*blocks, tolerance, files)
            largest = max(largest, accepted)
            if hit is not None:
                offsets = [part.start for part in selection]
                offsets += [0] * (len(hit[0]) - len(offsets))
                index = tuple(i + start for i, start in zip(hit[0], offsets))
                raise _Difference(
                    kind="value", path=path, field=hit[1],
                    index=index if a.shape else None,
                    first=self._pick(blocks[0], hit), second=self._pick(blocks[1], hit),
                )
        if largest > 0.0:
            self.within_tolerance.append(
                {"path": path, "tolerance": tolerance, "max_abs_diff": largest}
            )

    def compare(self, path: str, a, b, files) -> None:
        kinds = [
            "group" if isinstance(o, h5py.Group)
            else "dataset" if isinstance(o, h5py.Dataset) else "named datatype"
            for o in (a, b)
        ]
        if kinds[0] != kinds[1]:
            raise _Difference(kind="object_type", path=path, first=kinds[0], second=kinds[1])
        # A hard-linked object may be reachable by several paths, or contain itself.
        pair = tuple(h5py.h5o.get_info(o.id).addr for o in (a, b))
        if pair in self.visited:
            return
        self.visited.add(pair)
        self._compare_attributes(path, a, b, files)
        if kinds[0] == "dataset":
            self._compare_dataset(path, a, b, files)
            return
        if kinds[0] == "named datatype":
            types = _type_name(a.dtype), _type_name(b.dtype)
            if types[0] != types[1]:
                raise _Difference(kind="dtype", path=path, first=types[0], second=types[1])
            return
        self.groups += 1
        names = set(a), set(b)
        for name in sorted(names[0] | names[1]):
            child = f"{path.rstrip('/')}/{name}"
            if name not in names[0] or name not in names[1]:
                owner = a if name in names[0] else b
                link = owner.get(name, getlink=True)
                label = (
                    ("group" if isinstance(owner[name], h5py.Group) else "dataset")
                    if isinstance(link, h5py.HardLink) else "link"
                )
                raise _Difference(
                    kind="missing_object", path=child,
                    first=label if owner is a else _ABSENT,
                    second=label if owner is b else _ABSENT,
                )
            links = a.get(name, getlink=True), b.get(name, getlink=True)
            targets = [
                "hard link" if isinstance(link, h5py.HardLink)
                else f"external link {link.filename}:{link.path}"
                if isinstance(link, h5py.ExternalLink) else f"soft link {link.path}"
                for link in links
            ]
            if targets[0] != targets[1]:
                raise _Difference(kind="link", path=child, first=targets[0], second=targets[1])
            if isinstance(links[0], h5py.ExternalLink):
                self.external_links.append(child)
            elif isinstance(links[0], h5py.HardLink):
                self.compare(child, a[name], b[name], files)


def _check_tolerance(tolerance: Union[None, float, Mapping[str, float]]) -> None:
    values = tolerance.values() if isinstance(tolerance, Mapping) else (
        () if tolerance is None else (tolerance,)
    )
    for value in values:
        if isinstance(value, bool) or not math.isfinite(float(value)) or float(value) < 0:
            raise ValueError("tolerance must be finite and not negative")


def compare_geometry_hdfs(
    first_hdf: Path,
    second_hdf: Path,
    *,
    ignore_attributes: Iterable[str],
    tolerance: Union[None, float, Mapping[str, float]],
    block_bytes: int,
) -> GeometryHdfComparison:
    """Implement ``HdfBase.compare_geometry_hdfs``."""
    if isinstance(ignore_attributes, (str, bytes)):
        raise TypeError("ignore_attributes must be an iterable of names, not one string")
    ignore = tuple(dict.fromkeys(ignore_attributes))
    if any(not isinstance(name, str) for name in ignore):
        raise TypeError("ignore_attributes must contain attribute names")
    if isinstance(block_bytes, bool) or not isinstance(block_bytes, int) or block_bytes < 1:
        raise ValueError("block_bytes must be a positive integer")
    _check_tolerance(tolerance)
    for path in (first_hdf, second_hdf):
        if not path.is_file():
            raise FileNotFoundError(f"Geometry HDF not found: {path}")

    comparer = _Comparer(ignore, tolerance, block_bytes)
    difference = None
    with h5py.File(first_hdf, "r") as a, h5py.File(second_hdf, "r") as b:
        for path, hdf in ((first_hdf, a), (second_hdf, b)):
            if not isinstance(hdf.get("Geometry"), h5py.Group):
                raise ValueError(f"Not a compiled geometry HDF (no Geometry group): {path}")
        try:
            comparer.compare("/", a, b, (a, b))
        except _Difference as found:
            difference = found.difference
    return GeometryHdfComparison(
        first_hdf=first_hdf,
        second_hdf=second_hdf,
        equivalent=difference is None,
        first_difference=difference,
        ignore_attributes=ignore,
        ignored=comparer.ignored,
        within_tolerance=comparer.within_tolerance,
        external_links=comparer.external_links,
        groups_compared=comparer.groups,
        datasets_compared=comparer.datasets,
        attributes_compared=comparer.attributes,
    )
