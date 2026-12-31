"""HEC-RAS 6.6 write-back of Rust preprocessor bundles (synthetic geometry, no engine, no HEC-RAS).

HEC-RAS 6.6 geometry HDFs do not store the face-profile products
(``Faces Profile Info``, ``Faces Profile Values``, ``FacePoints Elevation``)
that the engine computes for 7.0.x. The write-back skips exactly those
datasets on a 6.6 file, only for a bundle computed with ``--sort legacy``,
and never creates a dataset, group or attribute. Every other gap still
fails closed and leaves the file unchanged.

Each test builds a one-cell 2D mesh with h5py, so the HDF layout is
explicit and nothing is downloaded.
"""

from __future__ import annotations

import hashlib
import json
import warnings
from pathlib import Path
from typing import Dict, Iterable, Optional

import h5py
import numpy as np
import pytest

from ras_commander import ExperimentalWarning, GeomPreprocessor, RustPreprocessError
from ras_commander.geom import _rust_preprocess as rp

AREA = "Perimeter 1"
GROUP = f"{rp.AREAS}/{AREA}"
V66 = "HEC-RAS 6.6 September 2024"
V65 = "HEC-RAS 6.5 June 2024"
V701 = rp.SUPPORTED_FILE_VERSIONS[0]
PROFILES = ("Faces Profile Info", "Faces Profile Values", "FacePoints Elevation")
AREA_ATTRS = {"Manning's n": 0.04, "Cell Volume Tolerance": 0.01, "Face Area Elevation Tolerance": 0.01}
STALE_STAMP = b"01JAN2025 00:00:00"


@pytest.fixture(autouse=True)
def _quiet_experimental():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        yield


def _products(rows_per_face: int = 2) -> Dict[str, np.ndarray]:
    """Valid products for one real cell (index 0) and four ghost cells.

    ``rows_per_face`` sets the face table length, so a bundle can resize a
    stored table whose ``maxshape`` allows it.
    """
    n_faces, n_cells = 4, 5
    fmin = np.array([10.5, 10.6, 10.7, 10.8], np.float32)
    face_rows = []
    for z in fmin:
        for k in range(rows_per_face):
            face_rows.append([z + k, k * 1.0, k * 1.0, 0.04])
    face_info = np.array([[i * rows_per_face, rows_per_face] for i in range(n_faces)], np.int32)
    return {
        "Cells Center Manning's n": np.full(n_cells, 0.04, np.float32),
        "Cells Minimum Elevation": np.array([10.0, np.nan, np.nan, np.nan, np.nan], np.float32),
        "Cells Surface Area": np.array([1.0, 0, 0, 0, 0], np.float32),
        "Cells Volume Elevation Info": np.array([[0, 3], [3, 0], [3, 0], [3, 0], [3, 0]], np.int32),
        "Cells Volume Elevation Values": np.array([[10.0, 0.0], [11.0, 0.5], [12.0, 1.0]], np.float32),
        "Faces Area Elevation Info": face_info,
        "Faces Area Elevation Values": np.array(face_rows, np.float32),
        "Faces Low Elevation Centroid": np.array([0.5, 0.5, 0.5, 0.5], np.float32),
        "Faces Minimum Elevation": fmin,
        "Faces Profile Info": np.array([[0, 2], [2, 2], [4, 2], [6, 2]], np.int32),
        "Faces Profile Values": np.array([[s, 10.5 + 0.1 * f] for f in range(4) for s in (0.0, 1.0)], np.float32),
        "FacePoints Elevation": np.array([10.5, 10.6, 10.7, 10.8], np.float32),
    }


def _make_geometry(path: Path, file_version: Optional[str], *, stored: Iterable[str]) -> Path:
    """A complete geometry HDF whose area stores ``stored`` products, all stale.

    Topology (inputs) and products use the dtypes, packed ``Info``/``Values``
    layout and resizable chunked tables of native geometry HDFs.
    """
    good = _products()
    with h5py.File(path, "w") as f:
        if file_version is not None:
            f.attrs["File Version"] = np.bytes_(file_version)
        f.attrs["Units System"] = np.bytes_("US Customary")
        geometry = f.create_group("Geometry")
        geometry.attrs["Complete Geometry"] = np.bytes_("True")
        g = f.create_group(GROUP)
        for k, v in AREA_ATTRS.items():
            g.attrs[k] = np.float32(v)
        aid_type = h5py.h5t.C_S1.copy()
        aid_type.set_size(18)
        aid_type.set_strpad(h5py.h5t.STR_NULLTERM)
        attr = h5py.h5a.create(g.id, rp.LAST_COMPUTED_ATTR.encode(), aid_type, h5py.h5s.create(h5py.h5s.SCALAR))
        attr.write(np.array(STALE_STAMP, dtype="S18"), mtype=aid_type)
        g.create_dataset("FacePoints Coordinate", data=np.array([[0, 0], [1, 0], [1, 1], [0, 1]], np.float64))
        g.create_dataset("Faces FacePoint Indexes", data=np.array([[0, 1], [1, 2], [2, 3], [3, 0]], np.int32))
        g.create_dataset("Cells Face and Orientation Info",
                         data=np.array([[0, 4], [4, 1], [5, 1], [6, 1], [7, 1]], np.int32))
        g.create_dataset("Cells Face and Orientation Values",
                         data=np.array([[0, 1], [1, 1], [2, 1], [3, 1], [0, -1], [1, -1], [2, -1], [3, -1]], np.int32))
        for name in stored:
            a = good[name].copy()
            if a.dtype.kind == "f" and name not in ("Cells Minimum Elevation",):
                a = a + np.float32(0.25)  # stale values the write-back must replace
            if name.endswith(" Values"):
                g.create_dataset(name, data=a, maxshape=(None,) + a.shape[1:], chunks=True, compression="gzip")
            else:
                g.create_dataset(name, data=a)
    return path


ALL_PRODUCTS = tuple(_products())
STORED_66 = tuple(n for n in ALL_PRODUCTS if n not in PROFILES)


def _bundle(out: Path, products: Optional[Dict[str, np.ndarray]] = None) -> Path:
    """An engine-layout bundle (manifest plus little-endian raw arrays)."""
    out.mkdir()
    products = _products(rows_per_face=3) if products is None else products
    entries = []
    for name, a in products.items():
        le = a.astype(a.dtype.newbyteorder("<"))
        file = name.replace(" ", "_").replace("'", "_") + ".bin"
        le.tofile(out / file)
        entries.append({"area": AREA, "dataset": name, "stage": 0, "dtype": le.dtype.str,
                        "shape": list(a.shape), "file": file})
    (out / "manifest.json").write_text(json.dumps({
        "mode": "native", "areas": [{"area": AREA, "attributes": AREA_ATTRS}], "datasets": entries}))
    return out


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _layout(path: Path) -> Dict[str, tuple]:
    """Every object's kind, and every dataset's dtype, chunks, compression and maxshape."""
    out: Dict[str, tuple] = {}
    with h5py.File(path, "r") as f:
        def visit(name, obj):
            if isinstance(obj, h5py.Dataset):
                out[name] = ("dataset", obj.dtype.str, obj.chunks is not None, obj.compression, obj.maxshape[1:],
                             obj.maxshape[0] is None)
            else:
                out[name] = ("group",)
        f.visititems(visit)
    return out


def _attrs(path: Path) -> Dict[str, bytes]:
    return rp._attribute_snapshot(path)


# ---------------------------------------------------------------------------
# write_bundle on HEC-RAS 6.6 geometry
# ---------------------------------------------------------------------------


def test_hecras_66_writeback_skips_unstored_face_profiles_and_round_trips(tmp_path):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    bundle = _bundle(tmp_path / "b")
    layout, attrs = _layout(g), _attrs(g)

    receipt = rp.write_bundle(g, bundle, sort="legacy", warn_on_mismatch=False)

    omitted = sorted(PROFILES)
    assert receipt["areas"][AREA]["omitted_datasets"] == omitted
    assert receipt["areas"][AREA]["datasets"] == sorted(STORED_66)
    assert receipt["hecras_66_writeback"] == {
        "profile": rp.HECRAS_66_WRITEBACK_PROFILE, "sort": "legacy",
        "omitted_datasets": {AREA: omitted},
    }
    assert receipt["datasets_written"] == len(STORED_66)
    assert receipt["file_version"] == V66 and receipt["version_warning"]
    # Round trip: every stored product now equals the bundle exactly, the
    # resizable face table took the bundle's longer row count.
    want = _products(rows_per_face=3)
    with h5py.File(g, "r") as f:
        grp = f[GROUP]
        for name in STORED_66:
            assert grp[name][()].tobytes() == want[name].astype(grp[name].dtype).tobytes(), name
        assert grp["Faces Area Elevation Values"].shape == (12, 4)
        for name in PROFILES:
            assert name not in grp  # never created
        assert rp._decode(f.attrs["File Version"]) == V66
    # Same objects, dtypes, chunking, compression and maxshape: no dataset or
    # group was created or removed, and storage settings are unchanged.
    assert _layout(g) == layout
    # Only the existing currency stamp changed; its stored type is kept.
    changed = sorted(k for k in attrs.keys() | _attrs(g).keys() if attrs.get(k) != _attrs(g).get(k))
    assert changed == [f"{GROUP}@{rp.LAST_COMPUTED_ATTR}"]
    with h5py.File(g, "r") as f:
        aid = f[GROUP].attrs.get_id(rp.LAST_COMPUTED_ATTR)
        assert aid.get_type().get_size() == 18 and aid.get_type().get_strpad() == h5py.h5t.STR_NULLTERM
    assert receipt["currency"]["areas"][AREA][rp.LAST_COMPUTED_ATTR]["status"] == "restamped"
    # The written file passes the receipt's own guards, so a second identical write changes nothing.
    again = rp.write_bundle(g, bundle, sort="legacy", warn_on_mismatch=False, restamp_currency=False)
    assert again["datasets_changed"] == []


def test_hecras_66_writeback_logs_the_omission(tmp_path, caplog):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    caplog.set_level("WARNING", logger="ras_commander.geom._rust_preprocess")
    rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", warn_on_mismatch=False)
    logged = [r.getMessage() for r in caplog.records if "HEC-RAS 6.6" in r.getMessage()]
    assert len(logged) == 1 and all(name in logged[0] for name in PROFILES)


@pytest.mark.parametrize("sort", ["introsort", None])
def test_hecras_66_writeback_requires_legacy_sort(tmp_path, sort):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="sort='legacy'"):
        rp.write_bundle(g, _bundle(tmp_path / "b"), sort=sort, warn_on_mismatch=False)
    assert _sha(g) == before
    assert not list(g.parent.glob(g.name + ".*pre-rust.bak"))


@pytest.mark.parametrize("sort", ["introsort", "unknown-sort", None])
def test_hecras_66_writeback_storing_every_profile_still_requires_legacy_sort(tmp_path, sort):
    # A 6.6 label on a file that stores all three profile datasets omits nothing,
    # and the legacy sort is still required.
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=ALL_PRODUCTS)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="sort='legacy'"):
        rp.write_bundle(g, _bundle(tmp_path / "b"), sort=sort, warn_on_mismatch=False)
    assert _sha(g) == before
    assert not list(g.parent.glob(g.name + ".*pre-rust.bak"))


def test_hecras_66_writeback_storing_every_profile_writes_with_legacy_sort(tmp_path):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=ALL_PRODUCTS)
    receipt = rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", warn_on_mismatch=False)
    assert receipt["areas"][AREA]["omitted_datasets"] == []
    assert receipt["hecras_66_writeback"] is None
    assert receipt["datasets_written"] == len(ALL_PRODUCTS)


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("Faces Profile Values", lambda a: np.where(np.arange(a.size).reshape(a.shape) == 3, np.nan, a)),
        ("Faces Profile Values", lambda a: np.where(np.arange(a.size).reshape(a.shape) == 0, np.inf, a)),
        ("Faces Profile Info", lambda a: np.vstack([a, [[8, 0]]])),
        ("Faces Profile Info", lambda a: a[:, :1].copy()),
    ],
)
def test_hecras_66_omitted_face_profiles_are_validated_before_omission(tmp_path, name, bad):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    products = _products(rows_per_face=3)
    products[name] = bad(products[name]).astype(products[name].dtype)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="Faces Profile"):
        rp.write_bundle(g, _bundle(tmp_path / "b", products), sort="legacy", warn_on_mismatch=False)
    assert _sha(g) == before
    assert not list(g.parent.glob(g.name + ".*pre-rust.bak"))


def test_hecras_66_other_missing_dataset_still_fails_closed(tmp_path):
    stored = [n for n in STORED_66 if n != "Cells Surface Area"]
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=stored)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="Cells Surface Area does not exist") as info:
        rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", warn_on_mismatch=False)
    assert V66 in str(info.value) and "never creates datasets" in str(info.value)
    assert _sha(g) == before


def test_hecras_66_stored_profile_dataset_is_written_not_skipped(tmp_path):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66 + ("FacePoints Elevation",))
    receipt = rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", warn_on_mismatch=False)
    assert receipt["areas"][AREA]["omitted_datasets"] == ["Faces Profile Info", "Faces Profile Values"]
    assert "FacePoints Elevation" in receipt["areas"][AREA]["datasets"]
    with h5py.File(g, "r") as f:
        assert f[GROUP]["FacePoints Elevation"][()].tobytes() == _products()["FacePoints Elevation"].tobytes()


def test_hecras_66_strict_version_policy_still_refuses(tmp_path):
    g = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="require_supported_version=True"):
        rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", require_supported_version=True)
    assert _sha(g) == before


@pytest.mark.parametrize("label", [V65, V701, "HEC-RAS 6.60 Fictional 2030", None])
def test_other_versions_never_skip_face_profiles(tmp_path, label):
    g = _make_geometry(tmp_path / "m.g01.hdf", label, stored=STORED_66)
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match="Faces Profile Info does not exist") as info:
        rp.write_bundle(g, _bundle(tmp_path / "b"), sort="legacy", warn_on_mismatch=False)
    assert "only HEC-RAS 6.6 geometry" in str(info.value)
    assert _sha(g) == before


def test_701_writeback_with_profiles_is_unchanged_and_needs_no_sort(tmp_path):
    g = _make_geometry(tmp_path / "m.g01.hdf", V701, stored=ALL_PRODUCTS)
    receipt = rp.write_bundle(g, _bundle(tmp_path / "b"))
    assert receipt["areas"][AREA]["omitted_datasets"] == []
    assert receipt["hecras_66_writeback"] is None
    assert receipt["datasets_written"] == len(ALL_PRODUCTS)


def test_is_hecras_66_reads_the_label():
    assert rp._is_hecras_66(V66) and rp._is_hecras_66("HEC-RAS 6.6.1 March 2025")
    for label in (V65, V701, "HEC-RAS 6.60 Fictional 2030", "6.6", "", None):
        assert not rp._is_hecras_66(label)


# ---------------------------------------------------------------------------
# compute_rust_experimental passes its sort to the write-back
# ---------------------------------------------------------------------------


def _fake_engine(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "ras-preprocess.exe", version="fake 0", sha256="0" * 64, source="engine_exe"))

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        calls.append(options["sort"])
        _bundle(Path(out_bundle))
        return {"components": []}, ["ras-preprocess", "all", str(geom_hdf), "--sort", options["sort"]]

    monkeypatch.setattr(rp, "run_engine", run_engine)
    return calls


def test_compute_legacy_sort_writes_hecras_66_copy(tmp_path, monkeypatch):
    src = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    calls = _fake_engine(monkeypatch, tmp_path)
    source_sha = _sha(src)
    out = tmp_path / "rust" / "m.g01.hdf"
    result = GeomPreprocessor.compute_rust_experimental(src, out_path=out, sort="legacy")
    assert calls == ["legacy"]
    assert _sha(src) == source_sha  # the source is never modified
    assert result.writeback["hecras_66_writeback"]["omitted_datasets"] == {AREA: sorted(PROFILES)}
    assert result.options["sort"] == "legacy"
    with h5py.File(out, "r") as f:
        assert all(name not in f[GROUP] for name in PROFILES)


def test_compute_default_sort_refuses_hecras_66_writeback(tmp_path, monkeypatch):
    src = _make_geometry(tmp_path / "m.g01.hdf", V66, stored=STORED_66)
    _fake_engine(monkeypatch, tmp_path)
    out = tmp_path / "rust" / "m.g01.hdf"
    with pytest.raises(RustPreprocessError, match="sort='legacy'"):
        GeomPreprocessor.compute_rust_experimental(src, out_path=out)
    assert not out.exists()  # the reserved copy is removed
