"""Fast tests for the experimental Rust preprocessing harness (no engine, no HEC-RAS).

The comparator, report and guarded write-back run on the real Chippewa_2D g01
geometry HDF from ``RasExamples``. Perturbations are made on temporary copies.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import warnings
from pathlib import Path
from typing import Tuple

import h5py
import numpy as np
import pytest

from ras_commander import (
    ExperimentalWarning,
    GeomPreprocessor,
    RustEquivalenceReport,
    RustPreprocessError,
    RustPreprocessNotFoundError,
    RustPreprocessRefusedError,
)
from ras_commander.RasExamples import RasExamples
from ras_commander.geom import _rust_preprocess as rp
from ras_commander.schemas import DATAFRAME_SCHEMAS

AREA = "Perimeter 1"
GROUP = f"Geometry/2D Flow Areas/{AREA}"


@pytest.fixture(scope="module")
def geom_hdf(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("rust_pre_chippewa")
    project = RasExamples.extract_project("Chippewa_2D", output_path=root)
    g = project / "Chippewa_2D.g01.hdf"
    assert g.is_file()
    return g


@pytest.fixture
def pair(geom_hdf, tmp_path):
    a, b = tmp_path / "native.g02.hdf", tmp_path / "rust.g02.hdf"
    shutil.copy2(geom_hdf, a)
    shutil.copy2(geom_hdf, b)
    return a, b


def _by_name(comparisons):
    return {c.dataset: c for c in comparisons}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_identical_files_are_bitwise(pair):
    comparisons, attrs = rp.compare_geometry_hdfs(*pair)
    assert comparisons and all(c.status == "bitwise" and c.passed for c in comparisons)
    assert attrs == {}
    cats = {c.category for c in comparisons}
    assert cats == {"product", "input"}
    assert _by_name(comparisons)["Faces Cell Indexes"].category == "input"
    assert _by_name(comparisons)["Cells Minimum Elevation"].category == "product"


def test_one_ulp_cell_difference_is_located(pair):
    native, rust = pair
    with h5py.File(rust, "r+") as f:
        d = f[f"{GROUP}/Cells Minimum Elevation"]
        v = d[()]
        cell = int(np.flatnonzero(np.isfinite(v))[100])
        v[cell] = np.nextafter(v[cell], np.float32(np.inf), dtype=np.float32)
        d[...] = v
    c = _by_name(rp.compare_geometry_hdfs(native, rust)[0])["Cells Minimum Elevation"]
    assert c.status == "different" and not c.passed
    assert (c.n_different, c.max_ulp, c.id_kind, c.n_ids_different, c.ids_different) == (1, 1, "cell", 1, [cell])
    # A 0.01 bar accepts it; the same bar on an exact file is still "bitwise".
    tol = _by_name(rp.compare_geometry_hdfs(native, rust, tolerance=0.01)[0])
    assert tol["Cells Minimum Elevation"].status == "within_tolerance"
    assert tol["Cells Minimum Elevation"].passed
    assert tol["Faces Minimum Elevation"].status == "bitwise"
    # Per-dataset tolerance mapping: only the named dataset is relaxed.
    m = _by_name(rp.compare_geometry_hdfs(native, rust, tolerance={"Faces Minimum Elevation": 1.0})[0])
    assert m["Cells Minimum Elevation"].status == "different"


def test_packed_table_difference_maps_to_face(pair):
    native, rust = pair
    with h5py.File(rust, "r+") as f:
        info = f[f"{GROUP}/Faces Area Elevation Info"][()]
        d = f[f"{GROUP}/Faces Area Elevation Values"]
        v = d[()]
        face = 777  # of 814
        start, count = info[face]
        v[start + count - 1, 1] += np.float32(0.5)  # area of the top row
        d[...] = v
    c = _by_name(rp.compare_geometry_hdfs(native, rust)[0])["Faces Area Elevation Values"]
    assert c.id_kind == "face" and c.ids_different == [face] and c.n_different == 1
    assert c.max_abs_diff == pytest.approx(0.5, rel=1e-3)


def test_row_count_change_is_structural_even_with_tolerance(pair):
    native, rust = pair
    with h5py.File(rust, "r+") as f:
        gi = f[f"{GROUP}/Faces Area Elevation Info"]
        info = gi[()]
        face = 10
        # Move one row from face 10 to face 11: same total rows, different owners.
        assert info[face, 1] > 1
        info[face, 1] -= 1
        info[face + 1, 0] -= 1
        info[face + 1, 1] += 1
        gi[...] = info
    by = _by_name(rp.compare_geometry_hdfs(native, rust, tolerance=1e9)[0])
    vals = by["Faces Area Elevation Values"]
    assert vals.status == "different" and set(vals.ids_different) == {face, face + 1}
    # Integer datasets are always exact.
    assert by["Faces Area Elevation Info"].status == "different"


def test_missing_dataset_is_reported(pair):
    native, rust = pair
    with h5py.File(rust, "r+") as f:
        del f[f"{GROUP}/Cells Surface Area"]
    c = _by_name(rp.compare_geometry_hdfs(native, rust)[0])["Cells Surface Area"]
    assert c.status == "missing_rust" and not c.passed


def test_report_outputs(pair, tmp_path):
    native, rust = pair
    comparisons, _ = rp.compare_geometry_hdfs(native, rust)
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=tmp_path, geometry="Chippewa_2D.g01.hdf",
        hecras_version="7.0.1", engine=None, options={"mode": "native"}, tolerance=None,
        comparisons=comparisons, native_runs=1, labels={"D-4": rp.KNOWN_NATIVE_BEHAVIOURS["D-4"]},
    )
    j, md = report.write(tmp_path / "out")
    data = json.loads(j.read_text())
    assert data["verdict"] == "equivalent" and data["experimental"] is True
    assert data["summary"]["datasets"] == len(comparisons)
    text = md.read_text()
    assert "Experimental" in text and "**equivalent**" in text and "D-4" in text
    df = report.to_dataframe()
    schema = [c["name"] for c in DATAFRAME_SCHEMAS["rust_preprocess_equivalence"]["columns"]]
    assert list(df.columns) == schema
    assert len(df) == len(comparisons)


def _bundle_from(g: Path, out: Path, mutate=None) -> Path:
    """Write a bundle in the engine layout from a geometry HDF's own products."""
    out.mkdir()
    entries = []
    with h5py.File(g, "r") as f:
        grp = f[GROUP]
        attrs = {k: (int(grp.attrs[k]) if np.asarray(grp.attrs[k]).dtype.kind in "iu" else float(np.asarray(grp.attrs[k]).ravel()[0]))
                 for k in ("Manning's n", "Cell Volume Tolerance", "Face Area Elevation Tolerance") if k in grp.attrs}
        for name in ("Cells Center Manning's n", "Cells Minimum Elevation", "Cells Surface Area",
                     "Cells Volume Elevation Info", "Cells Volume Elevation Values",
                     "Faces Area Elevation Info", "Faces Area Elevation Values",
                     "Faces Low Elevation Centroid", "Faces Minimum Elevation"):
            a = grp[name][()]
            if mutate:
                a = mutate(name, a)
            file = name.replace(" ", "_").replace("'", "_") + ".bin"
            a.astype(a.dtype.newbyteorder("<")).tofile(out / file)
            entries.append({"area": AREA, "dataset": name, "stage": 0, "dtype": a.dtype.newbyteorder("<").str,
                            "shape": list(a.shape), "file": file})
    (out / "manifest.json").write_text(json.dumps({
        "mode": "native", "areas": [{"area": AREA, "attributes": attrs}], "datasets": entries}))
    return out


def _as_701(g: Path) -> None:
    with h5py.File(g, "r+") as f:
        f.attrs["File Version"] = np.bytes_(rp.SUPPORTED_FILE_VERSIONS[0])


def test_write_bundle_strict_refuses_other_file_versions(pair, tmp_path):
    native, rust = pair
    bundle = _bundle_from(native, tmp_path / "b")
    before = _sha(rust)
    with pytest.raises(RustPreprocessError, match="File Version"):
        rp.write_bundle(rust, bundle, require_supported_version=True)
    assert _sha(rust) == before
    # The deprecated strict spelling keeps working.
    with pytest.warns(DeprecationWarning, match="allow_file_version_mismatch"):
        with pytest.raises(RustPreprocessError, match="File Version"):
            rp.write_bundle(rust, bundle, allow_file_version_mismatch=False)
    assert _sha(rust) == before


def test_write_bundle_writes_only_bundle_datasets(pair, tmp_path):
    native, rust = pair
    _as_701(rust)

    def bump(name, a):
        if name == "Cells Surface Area":
            a = a.copy()
            a[5] = a[5] * np.float32(1.5)
        return a

    bundle = _bundle_from(rust, tmp_path / "b", bump)
    receipt = rp.write_bundle(rust, bundle)
    assert receipt["datasets_changed"] == [f"{GROUP}/Cells Surface Area"]
    assert "cell tables" in receipt["areas"][AREA]["validation"]
    c = _by_name(rp.compare_geometry_hdfs(native, rust)[0])["Cells Surface Area"]
    assert c.ids_different == [5]


def test_write_bundle_rejects_invalid_products_and_restores(pair, tmp_path):
    native, rust = pair
    _as_701(rust)

    def bad(name, a):
        if name == "Cells Center Manning's n":
            a = a.copy()
            a[0] = np.nan
        return a

    bundle = _bundle_from(rust, tmp_path / "b", bad)
    before = _sha(rust)
    with pytest.raises(RustPreprocessError, match="Manning's n"):
        rp.write_bundle(rust, bundle)
    assert _sha(rust) == before
    assert not list(rust.parent.glob(rust.name + ".*pre-rust.bak"))


def test_poison_and_unrecomputed_detection(pair):
    native, rust = pair
    masks = rp._nan_masks(rust)
    poisoned = rp._poison_products(rust)
    assert f"{AREA}/Cells Minimum Elevation" in poisoned
    assert all(not item.endswith("Info") for item in poisoned)  # integers are left alone
    stale = rp._unrecomputed(rust, poisoned, masks)
    assert stale and all("values" in s for s in stale)
    # Restoring one dataset clears it from the list; ghost-cell NaN does not count.
    with h5py.File(native, "r") as fn, h5py.File(rust, "r+") as fr:
        name = f"{GROUP}/Cells Minimum Elevation"
        fr[name][...] = fn[name][()]
    assert not any(s.startswith(f"{AREA}/Cells Minimum Elevation ") for s in rp._unrecomputed(rust, poisoned, masks))


def test_engine_not_found(monkeypatch, tmp_path):
    monkeypatch.delenv(rp.ENGINE_ENV_VAR, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RustPreprocessNotFoundError, match=rp.ENGINE_ENV_VAR):
        rp.resolve_engine()
    monkeypatch.setenv(rp.ENGINE_ENV_VAR, str(tmp_path / "missing.exe"))
    with pytest.raises(RustPreprocessNotFoundError, match=rp.ENGINE_ENV_VAR):
        rp.resolve_engine()
    with pytest.raises(RustPreprocessNotFoundError, match="engine_exe"):
        rp.resolve_engine(tmp_path / "nope.exe")


@pytest.mark.parametrize("message, refused", [
    ("opening terrain T.hdf: /Modifications holds 1 layer(s); the terrain is refused because ...", True),
    ("terrain modification: rotated ellipse not supported", True),
    ("T.hdf: terrain TIFF is not tiled", True),
    ("Perimeter 1: stage 2: Land Cover Filename resolves to X.hdf, which does not exist; "
     "the Rust preprocessor does not resolve layers through the .rasmap", True),
    ("stage 3: Face Area Elevation Tolerance", False),
    ("opening g.hdf: No such file or directory", False),
])
def test_refusal_classification(message, refused):
    assert rp._is_refusal(message) is refused


def test_refused_error_names_what_was_refused(tmp_path):
    err = RustPreprocessRefusedError("Basin (Type=\"Circle\": rotated ellipse)", tmp_path / "g.hdf")
    assert "Basin" in str(err) and err.refusal.startswith("Basin")
    assert isinstance(err, RustPreprocessError)


def test_compute_guards_and_warning(geom_hdf, tmp_path):
    with pytest.warns(ExperimentalWarning):
        with pytest.raises(ValueError, match="out_path is required"):
            GeomPreprocessor.compute_rust_experimental(geom_hdf)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(ValueError, match="in_place"):
            GeomPreprocessor.compute_rust_experimental(geom_hdf, out_path=geom_hdf)
        # The shipped Chippewa HDF is HEC-RAS 6.4: strict mode refuses it before the
        # engine is even located.
        with pytest.raises(RustPreprocessError, match="File Version"):
            GeomPreprocessor.compute_rust_experimental(
                geom_hdf, out_path=tmp_path / "o.g02.hdf", require_supported_version=True)
        with pytest.raises(ValueError, match="sort"):
            rp._engine_options("quick", None, None)


# ---------------------------------------------------------------------------
# Currency restamp (restamp_currency)
# ---------------------------------------------------------------------------

LC = rp.LAST_COMPUTED_ATTR


def _stamp_type(path: Path):
    with h5py.File(path, "r") as f:
        aid = f[GROUP].attrs.get_id(LC)
        t = aid.get_type()
        return str(aid.dtype), aid.shape, t.get_size(), t.get_strpad(), t.get_cset()


def test_native_timestamp_format():
    from datetime import datetime

    assert rp._native_timestamp(datetime(2026, 11, 27, 22, 59, 52)) == "27NOV2026 22:59:52"
    assert rp._native_timestamp(datetime(2027, 1, 5, 3, 4, 5)) == "05JAN2027 03:04:05"
    assert len(rp._native_timestamp()) == 18


def test_write_bundle_restamps_last_computed_like_native(pair, tmp_path):
    from datetime import datetime

    _, rust = pair
    _as_701(rust)
    type_before = _stamp_type(rust)
    with h5py.File(rust, "r") as f:
        lc_hash_before = np.asarray(f[GROUP].attrs.get(rp.LC_HASH_ATTR)).tobytes()
    bundle = _bundle_from(rust, tmp_path / "b")
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        receipt = rp.write_bundle(rust, bundle, stamp_time=datetime(2026, 11, 27, 23, 1, 2))
    cur = receipt["currency"]
    assert cur["restamp_currency"] and cur["stamp"] == "27NOV2026 23:01:02"
    assert cur["areas"][AREA][LC]["status"] == "restamped"
    # Only the stamp changed, among every attribute of every object.
    assert cur["attributes_changed"] == [f"{GROUP}@{LC}"]
    with h5py.File(rust, "r") as f:
        assert bytes(f[GROUP].attrs[LC]) == b"27NOV2026 23:01:02"  # all 18 characters
        assert np.asarray(f[GROUP].attrs.get(rp.LC_HASH_ATTR)).tobytes() == lc_hash_before
    assert _stamp_type(rust) == type_before  # same fixed-length type, padding and charset
    # Chippewa carries an LC hash: it is kept, reported and warned about.
    assert rp.LC_HASH_ATTR in cur["not_restamped"][AREA]
    assert any(rp.LC_HASH_ATTR in str(x.message) for x in w)


def test_write_bundle_without_restamp_writes_no_attribute(pair, tmp_path):
    _, rust = pair
    _as_701(rust)
    with h5py.File(rust, "r") as f:
        before = bytes(f[GROUP].attrs[LC])
    receipt = rp.write_bundle(rust, _bundle_from(rust, tmp_path / "b"), restamp_currency=False)
    assert receipt["currency"]["restamp_currency"] is False
    assert receipt["currency"]["attributes_changed"] == []
    with h5py.File(rust, "r") as f:
        assert bytes(f[GROUP].attrs[LC]) == before


def test_write_bundle_never_creates_a_missing_stamp(pair, tmp_path):
    _, rust = pair
    _as_701(rust)
    with h5py.File(rust, "r+") as f:
        del f[GROUP].attrs[LC]
    receipt = rp.write_bundle(rust, _bundle_from(rust, tmp_path / "b"))
    assert receipt["currency"]["areas"][AREA][LC]["status"] == "absent"
    assert receipt["currency"]["attributes_changed"] == []
    with h5py.File(rust, "r") as f:
        assert LC not in f[GROUP].attrs


def test_report_states_stage2_coverage_and_attribute_meaning(pair, tmp_path):
    native, rust = pair
    with h5py.File(native, "r+") as f:
        g = f[GROUP]
        g.create_dataset("Infiltration/Curve Number", data=np.arange(5, dtype=np.float32))
        g.create_dataset("Percent Impervious/Percent Impervious", data=np.zeros(5, np.float32))
    shutil.copy2(native, rust)
    with h5py.File(rust, "r+") as f:
        f[GROUP].attrs.modify(LC, np.bytes_("01JAN2027 00:00:00"))
    comparisons, attrs = rp.compare_geometry_hdfs(native, rust)
    cov = rp._stage2_coverage(comparisons, {AREA: {"Infiltration/Curve Number"}})
    assert cov[AREA]["compared"] == ["Infiltration/Curve Number"]
    assert cov[AREA]["not_compared"] == ["Percent Impervious/Percent Impervious"]
    carried = _by_name(comparisons)["Percent Impervious/Percent Impervious"]
    assert carried.category == "carried" and any("not compared" in x for x in carried.labels)
    rep = RustEquivalenceReport(
        verdict="equivalent", project_folder=tmp_path, geometry="x.g01.hdf", hecras_version="7.0.1",
        engine=None, options={}, tolerance=None, comparisons=comparisons,
        attribute_differences=attrs, stage2_coverage=cov)
    md = rep.to_markdown()
    assert "Stage 2 infiltration and impervious coverage" in md
    assert "workstream P" in md and "**not compared**" in md and "does **not** compare" in md
    assert "(timestamp; expected)" in md
    assert rep.to_dict()["stage2_coverage"] == cov


# ---------------------------------------------------------------------------
# File Version gate (require_supported_version; allow_file_version_mismatch deprecated)
# ---------------------------------------------------------------------------

RP_LOGGER = "ras_commander.geom._rust_preprocess"


def _set_file_version(g: Path, value) -> None:
    with h5py.File(g, "r+") as f:
        if value is None:
            del f.attrs["File Version"]
        else:
            f.attrs["File Version"] = np.bytes_(value)


def _fake_engine(monkeypatch, tmp_path):
    """Replace only the engine invocation: the 'engine' returns the file's own products."""
    calls = []
    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "ras-preprocess.exe", version="fake 0", sha256="0" * 64, source="engine_exe"))

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        calls.append(Path(geom_hdf))
        _bundle_from(Path(geom_hdf), Path(out_bundle))
        return {"areas": []}, ["ras-preprocess", "all", str(geom_hdf)]

    monkeypatch.setattr(rp, "run_engine", run_engine)
    return calls


V702 = "HEC-RAS 7.0.2 October 2026"
OTHER_LABEL = "HEC-RAS 7.1 March 2027"


def test_supported_labels_are_701_and_702():
    assert rp.SUPPORTED_FILE_VERSIONS == ("HEC-RAS 7.0.1 June 2026", V702)
    for label in rp.SUPPORTED_FILE_VERSIONS:
        assert rp.check_file_version("g.hdf", label) is None
        assert rp.check_file_version("g.hdf", label, require_supported_version=True) is None


@pytest.mark.parametrize("label", [OTHER_LABEL, "HEC-RAS 7.0.2 November 2026", "HEC-RAS 6.6 July 2024", None])
def test_check_file_version_warns_by_default_and_strict_refuses(label, caplog):
    caplog.set_level("WARNING", logger=RP_LOGGER)
    with pytest.warns(ExperimentalWarning, match="results may"):
        msg = rp.check_file_version("g.hdf", label)
    assert msg and (repr(label) if label else "missing") in msg
    assert sum("proceeding with a warning" in r.getMessage() for r in caplog.records) == 1
    with pytest.raises(RustPreprocessError, match="require_supported_version=True"):
        rp.check_file_version("g.hdf", label, require_supported_version=True)


def test_version_policy_backward_compatibility():
    assert rp.resolve_version_policy() is False
    assert rp.resolve_version_policy(True) is True
    with pytest.warns(DeprecationWarning):
        assert rp.resolve_version_policy(False, False) is True   # old strict default, explicit
    with pytest.warns(DeprecationWarning):
        assert rp.resolve_version_policy(False, True) is False   # old opt-out: now the default
    with pytest.warns(DeprecationWarning):
        with pytest.raises(ValueError, match="contradicts"):
            rp.resolve_version_policy(True, True)


@pytest.mark.parametrize("label", [OTHER_LABEL, None])
def test_compute_strict_refuses_other_file_version(pair, tmp_path, monkeypatch, label):
    _, src = pair
    _set_file_version(src, label)
    calls = _fake_engine(monkeypatch, tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(RustPreprocessError, match="require_supported_version=True"):
            GeomPreprocessor.compute_rust_experimental(
                src, out_path=tmp_path / "o.g02.hdf", require_supported_version=True)
        with pytest.warns(DeprecationWarning):
            with pytest.raises(RustPreprocessError, match="File Version"):
                GeomPreprocessor.compute_rust_experimental(
                    src, out_path=tmp_path / "o.g02.hdf", allow_file_version_mismatch=False)
    assert calls == []  # refused before the engine runs
    assert not (tmp_path / "o.g02.hdf").exists()


@pytest.mark.parametrize("label", [OTHER_LABEL, None])
def test_compute_other_label_warns_and_proceeds(pair, tmp_path, monkeypatch, caplog, label):
    _, src = pair
    _set_file_version(src, label)
    calls = _fake_engine(monkeypatch, tmp_path)
    out = tmp_path / "o.g02.hdf"
    caplog.set_level("WARNING", logger=RP_LOGGER)
    with pytest.warns(ExperimentalWarning, match="results may differ"):
        result = GeomPreprocessor.compute_rust_experimental(src, out_path=out)
    assert calls == [src.resolve()]
    assert result.geometry_hdf == out.resolve() and out.is_file()
    assert result.file_version == (label or "")
    shown = repr(label) if label else "missing"
    assert result.version_warning and shown in result.version_warning
    assert src.name in result.version_warning
    assert result.options["allow_file_version_mismatch"] is True
    assert result.options["require_supported_version"] is False
    assert result.writeback["file_version"] == result.file_version
    assert out.name in result.writeback["version_warning"]  # the receipt names the written copy
    d = result.to_dict()
    assert d["file_version"] == result.file_version and d["version_warning"] == result.version_warning
    logged = [r.getMessage() for r in caplog.records if r.name == RP_LOGGER and r.levelname == "WARNING"]
    assert sum("proceeding with a warning" in m for m in logged) == 1  # logged once, not per step


@pytest.mark.parametrize("label", list(rp.SUPPORTED_FILE_VERSIONS))
def test_compute_supported_version_records_no_warning(pair, tmp_path, monkeypatch, label):
    _, src = pair
    _set_file_version(src, label)
    _fake_engine(monkeypatch, tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ExperimentalWarning)
        warnings.filterwarnings("ignore", "compute_rust_experimental", ExperimentalWarning)
        warnings.filterwarnings("ignore", ".*LC Hash", ExperimentalWarning)
        result = GeomPreprocessor.compute_rust_experimental(
            src, out_path=tmp_path / "o.g02.hdf", require_supported_version=True)
    assert result.file_version == label
    assert result.version_warning is None
    assert result.notices == [] and result.corrections == []


def test_write_bundle_opt_out_records_version(pair, tmp_path):
    native, rust = pair
    bundle = _bundle_from(native, tmp_path / "b")
    with pytest.warns(ExperimentalWarning, match="File Version"):
        receipt = rp.write_bundle(rust, bundle)
    assert receipt["file_version"].startswith("HEC-RAS 6")
    assert "results may differ" in receipt["version_warning"]


def test_harness_conversion_decision():
    v701 = rp.SUPPORTED_FILE_VERSIONS[0]
    v71 = OTHER_LABEL
    v64 = "HEC-RAS 6.4 June 2023"
    for strict in (False, True):
        # Supported labels are used as is, whichever native version runs.
        for label in (v701, V702):
            for native in ("7.0.1", "7.0.2"):
                assert rp._needs_native_conversion(label, True, native, strict) is False
        # Incomplete or missing HDFs are always converted.
        assert rp._needs_native_conversion(None, None, "7.0.2", strict) is True
        assert rp._needs_native_conversion(v701, False, "7.0.1", strict) is True
        assert rp._needs_native_conversion(v64, True, "7.0.2", strict) is True
    # Not strict: an unsupported label already naming the native version is used as is.
    assert rp._needs_native_conversion(v71, True, "7.1", False) is False
    assert rp._needs_native_conversion(v71, True, "7.1", True) is True


def test_default_native_version_prefers_newest_checked():
    assert rp.default_hecras_version({"6.6": "x", "7.0.1": "y", "7.0.2": "z"}) == "7.0.2"
    assert rp.default_hecras_version({"6.6": "x", "7.0.1": "y"}) == "7.0.1"
    with pytest.raises(RustPreprocessError, match="hecras_version"):
        rp.default_hecras_version({"6.6": "x", "7.0": "y"})
    assert rp.CHECKED_HECRAS_VERSIONS == ("7.0.2", "7.0.1")


# ---------------------------------------------------------------------------
# Engine notices and corrections
# ---------------------------------------------------------------------------

V1_NOTICE = {
    "id": rp.V1_NOTICE_ID,
    "message": "This geometry has line terrain modifications grouped by System Name. ... " + rp.V1_URL,
    "url": rp.V1_URL,
    "layers": ["Levees"],
}


def test_engine_notices_report_then_manifest():
    assert rp.engine_notices({"notices": []}) == []
    assert rp.engine_notices({}) == []  # an engine without notices
    assert rp.engine_notices({"notices": [V1_NOTICE]}) == [V1_NOTICE]
    assert rp.engine_notices(None, {"notices": [V1_NOTICE]}) == [V1_NOTICE]
    assert rp.engine_corrections({"notices": []}) == []
    assert rp.engine_corrections({"corrections": [{"id": "x"}]}) == [{"id": "x"}]


W1_CORR = {"id": "hecras-rotated-ellipse-face-crossings", "name": "rotated-ellipse face crossings",
           "layers": ["Basin"]}


D4_CORR = {"id": "hecras-composite-mask-stale", "name": "Composite LC cell mask", "areas": ["BaldEagleCr"]}
D5_CORR = {"id": "hecras-face-mann-base-overrides", "name": "Multiple Face Mann n base overrides",
           "areas": ["BaldEagleCr"]}
D4_NOTICE = {"id": "hecras-composite-mask-worker-dependent",
             "message": "This geometry uses Composite LC Manning's n. ...", "areas": ["BaldEagleCr"],
             "hecras_workers": 2}


def test_engine_correction_options():
    assert rp.ENGINE_CORRECTIONS == {
        "rotated-ellipse-crossings": "--correct-rotated-ellipse-crossings",
        "composite-mask": "--correct-composite-mask",
        "face-mann-overrides": "--correct-face-mann-overrides",
        "green-ampt-optional": "--correct-green-ampt-optional",
        "node-terrain-mods": "--correct-node-terrain-mods",
    }
    assert rp.CORRECTION_IDS[rp.D2_CORRECTION] == "hecras-green-ampt-optional-mandatory"
    assert rp.CORRECTION_IDS[rp.P17_CORRECTION] == "hecras-pipe-node-terrain-mods"
    assert rp.CORRECTION_DEFECTS[rp.D2_CORRECTION] == "D-2"
    assert {"D-2", "P1-7", "R2-1"} <= set(rp.KNOWN_NATIVE_BEHAVIOURS)
    assert rp.CORRECTION_IDS[rp.D4_CORRECTION] == D4_CORR["id"]
    assert rp.CORRECTION_IDS[rp.D5_CORRECTION] == D5_CORR["id"]
    assert {"W-1", "D-4", "D-5"} <= set(rp.KNOWN_NATIVE_BEHAVIOURS)
    assert "--correct-composite-mask" in rp.KNOWN_NATIVE_BEHAVIOURS["D-4"]
    assert "--correct-face-mann-overrides" in rp.KNOWN_NATIVE_BEHAVIOURS["D-5"]
    with pytest.raises(ValueError, match="corrections"):
        rp._engine_options("introsort", None, None, corrections=["made-up"])
    assert rp._engine_options("introsort", None, None)["corrections"] == []
    opts = rp._engine_options("introsort", None, None, corrections=[rp.W1_CORRECTION])
    assert opts["corrections"] == [rp.W1_CORRECTION]
    # Engine flag order, duplicates dropped; no mode is recorded.
    opts = rp._engine_options("introsort", None, None, corrections=[
        rp.D5_CORRECTION, rp.W1_CORRECTION, rp.D4_CORRECTION, rp.D5_CORRECTION])
    assert opts["corrections"] == [rp.W1_CORRECTION, rp.D4_CORRECTION, rp.D5_CORRECTION]
    assert "mode" not in opts and opts["hecras_workers"] is None
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="hecras_workers"):
            rp._engine_options("introsort", None, None, hecras_workers=bad)
    assert rp._engine_options("introsort", None, None, hecras_workers=8)["hecras_workers"] == 8
    assert rp.engine_corrections(None, {"corrections": [W1_CORR]}) == [W1_CORR]


def _engine_command(tmp_path, monkeypatch, options):
    seen = {}

    def fake_run(cmd, capture_output, text, timeout, env=None):
        seen["cmd"] = cmd
        Path(cmd[cmd.index("--report") + 1]).write_text(
            json.dumps({"notices": [], "corrections": [], "components": [], "refused": None}))
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    eng = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")
    _, cmd = rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=None, options=options)
    assert cmd == seen["cmd"]
    return cmd


def test_command_uses_explicit_flags_never_mode(tmp_path, monkeypatch):
    cmd = _engine_command(tmp_path, monkeypatch, rp._engine_options("introsort", None, None))
    assert "--mode" not in cmd and "--units" not in cmd and "--hecras-workers" not in cmd
    assert not [c for c in cmd if c.startswith("--correct-")]
    assert cmd[cmd.index("--sort") + 1] == "introsort"
    cmd = _engine_command(tmp_path, monkeypatch, rp._engine_options(
        "legacy", "root", 3, hecras_workers=2,
        corrections=[rp.D5_CORRECTION, rp.D4_CORRECTION, rp.W1_CORRECTION]))
    assert "--mode" not in cmd
    assert cmd[cmd.index("--units") + 1] == "root" and cmd[cmd.index("--threads") + 1] == "3"
    assert cmd[cmd.index("--hecras-workers") + 1] == "2"
    assert [c for c in cmd if c.startswith("--correct-")] == [
        "--correct-rotated-ellipse-crossings", "--correct-composite-mask", "--correct-face-mann-overrides"]


def test_d5_share_opt_in_takes_precedence_over_legacy_flag(tmp_path, monkeypatch):
    options = rp._engine_options(
        "introsort", None, None, corrections=[rp.D5_CORRECTION], hecras_network_share_mfn_drop=True)
    cmd = _engine_command(tmp_path, monkeypatch, options)
    assert "--hecras-network-share-mfn-drop" in cmd
    assert "--correct-face-mann-overrides" not in cmd


def test_native_compatible_is_deprecated_and_maps_to_former_corrected_mode():
    assert rp._resolve_native_compatible(None, False, False, None) == (False, False, None)
    assert rp._resolve_native_compatible(None, True, False, "us") == (True, False, "us")
    with pytest.warns(DeprecationWarning, match="native_compatible"):
        assert rp._resolve_native_compatible(False, False, False, None) == (True, True, "root")
    with pytest.warns(DeprecationWarning):
        assert rp._resolve_native_compatible(False, False, False, "si") == (True, True, "si")
    with pytest.warns(DeprecationWarning):
        assert rp._resolve_native_compatible(True, False, True, None) == (False, True, None)


@pytest.mark.parametrize("kwargs, corrections, units", [
    ({}, [], None),
    ({"correct_composite_mask": True}, ["composite-mask"], None),
    ({"correct_face_mann_overrides": True, "correct_rotated_ellipse_crossings": True},
     ["rotated-ellipse-crossings", "face-mann-overrides"], None),
    ({"native_compatible": False}, ["composite-mask", "face-mann-overrides"], "root"),
    ({"native_compatible": False, "units": "us"}, ["composite-mask", "face-mann-overrides"], "us"),
])
def test_compute_passes_requested_corrections(pair, tmp_path, monkeypatch, kwargs, corrections, units):
    _, src = pair
    _as_701(src)
    seen = _fake_engine_with(monkeypatch, tmp_path, [])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        result = GeomPreprocessor.compute_rust_experimental(
            src, out_path=tmp_path / "o.g02.hdf", hecras_workers=3, **kwargs)
    assert seen[0]["corrections"] == corrections and seen[0]["units"] == units
    assert seen[0]["hecras_workers"] == 3 and "mode" not in seen[0]
    assert result.options["correct_composite_mask"] is ("composite-mask" in corrections)
    assert result.options["correct_face_mann_overrides"] is ("face-mann-overrides" in corrections)


def test_compute_native_compatible_warns_deprecation(pair, tmp_path, monkeypatch):
    _, src = pair
    _as_701(src)
    _fake_engine_with(monkeypatch, tmp_path, [])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.warns(DeprecationWarning, match="native_compatible"):
            GeomPreprocessor.compute_rust_experimental(src, out_path=tmp_path / "o.g02.hdf",
                                                       native_compatible=False)


def test_stage2_correction_records_name_areas(pair, tmp_path, monkeypatch, caplog):
    _, src = pair
    _as_701(src)
    _fake_engine_with(monkeypatch, tmp_path, [D4_CORR, D5_CORR])
    caplog.set_level("WARNING", logger=RP_LOGGER)
    out = tmp_path / "o.g02.hdf"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        result = GeomPreprocessor.compute_rust_experimental(
            src, out_path=out, correct_composite_mask=True, correct_face_mann_overrides=True)
    assert result.corrections == [D4_CORR, D5_CORR]
    with h5py.File(out, "r") as f:
        assert rp._decode(f.attrs[rp.CORRECTIONS_ATTR]) == f"{D4_CORR['id']};{D5_CORR['id']}"
    logged = [r.getMessage() for r in caplog.records if "depart from native" in r.getMessage()]
    assert len(logged) == 2 and all("2D areas BaldEagleCr" in m for m in logged)
    assert "none listed" not in " ".join(logged)
    assert rp.affected_scope(W1_CORR) == "layers Basin"
    assert rp.affected_scope({"id": "x"}) == "none listed"


def test_d4_notice_keeps_areas_and_workers(caplog):
    got = rp.engine_notices({"notices": [D4_NOTICE, V1_NOTICE]})
    assert got[0] == {**D4_NOTICE, "url": None, "layers": []}
    assert got[1] == V1_NOTICE and "areas" not in got[1]
    caplog.set_level("WARNING", logger=RP_LOGGER)
    rp.log_notices(got + got, "g.g01.hdf")
    msgs = [r.getMessage() for r in caplog.records if rp.D4_NOTICE_ID in r.getMessage()]
    assert len(msgs) == 1 and "2D areas BaldEagleCr" in msgs[0]
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=Path("."), geometry="g.g01.hdf", hecras_version="7.0.2",
        engine=None, options={}, tolerance=None, notices=got,
        corrections=[D4_CORR], corrections_requested=[rp.D4_CORRECTION, rp.D5_CORRECTION])
    md = report.to_markdown()
    assert rp.D4_NOTICE_ID in md and "2D areas `BaldEagleCr`" in md
    assert "`--correct-composite-mask`" in md and "`--correct-face-mann-overrides`" in md
    assert f"`{D4_CORR['id']}` (2D areas `BaldEagleCr`)" in md
    d = report.to_dict()
    assert d["corrections_requested"] == ["composite-mask", "face-mann-overrides"]
    assert d["notices"][0]["hecras_workers"] == 2


def test_worker_refusal_is_a_refusal():
    msg = ("Composite LC with 8 HEC-RAS worker threads: native's cell partition is reproduced for 1 to 4 "
           "workers only (defect D-4; ...); use a worker count of 1 to 4, or --correct-composite-mask")
    assert rp._is_refusal(msg)


def _fake_engine_with(monkeypatch, tmp_path, corrections):
    seen = []
    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "ras-preprocess.exe", version="fake 0", sha256="0" * 64, source="engine_exe"))

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        seen.append(dict(options))
        _bundle_from(Path(geom_hdf), Path(out_bundle))
        corr = corrections if options.get("corrections") else []
        m = json.loads((Path(out_bundle) / "manifest.json").read_text())
        m["corrections"] = corr
        (Path(out_bundle) / "manifest.json").write_text(json.dumps(m))
        return {"areas": [], "notices": [], "corrections": corr}, ["ras-preprocess"]

    monkeypatch.setattr(rp, "run_engine", run_engine)
    return seen


def test_compute_with_correction_marks_the_file(pair, tmp_path, monkeypatch, caplog):
    _, src = pair
    _as_701(src)
    seen = _fake_engine_with(monkeypatch, tmp_path, [W1_CORR])
    caplog.set_level("WARNING", logger=RP_LOGGER)
    out = tmp_path / "o.g02.hdf"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        result = GeomPreprocessor.compute_rust_experimental(
            src, out_path=out, correct_rotated_ellipse_crossings=True)
    assert seen[0]["corrections"] == [rp.W1_CORRECTION]
    assert result.corrections == [W1_CORR] and result.to_dict()["corrections"] == [W1_CORR]
    assert result.options["correct_rotated_ellipse_crossings"] is True
    with h5py.File(out, "r") as f:
        assert rp._decode(f.attrs[rp.CORRECTIONS_ATTR]) == W1_CORR["id"]
    assert f"/@{rp.CORRECTIONS_ATTR}" in result.currency["attributes_changed"]
    assert any("depart from native" in r.getMessage() for r in caplog.records)
    # A later native-equivalent write into the same file clears the stale mark.
    _fake_engine_with(monkeypatch, tmp_path, [W1_CORR])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        again = GeomPreprocessor.compute_rust_experimental(out, in_place=True)
    Path(again.writeback["backup"]).unlink(missing_ok=True)
    assert again.corrections == []
    with h5py.File(out, "r") as f:
        assert rp.CORRECTIONS_ATTR not in f.attrs
    assert again.writeback["corrections_attribute"] == {"before": W1_CORR["id"], "after": None}


def test_compute_without_correction_writes_no_mark(pair, tmp_path, monkeypatch):
    _, src = pair
    _as_701(src)
    seen = _fake_engine_with(monkeypatch, tmp_path, [W1_CORR])
    out = tmp_path / "o.g02.hdf"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        result = GeomPreprocessor.compute_rust_experimental(src, out_path=out)
    assert seen[0]["corrections"] == [] and result.corrections == []
    assert result.options["correct_rotated_ellipse_crossings"] is False
    with h5py.File(out, "r") as f:
        assert rp.CORRECTIONS_ATTR not in f.attrs


def test_correction_effect_reports_faces_and_max_difference(chippewa_area):
    t = chippewa_area
    corrected = {(AREA, "Faces Minimum Elevation"): _bump(t, "Faces Minimum Elevation", {3, 7}, 0.25),
                 (AREA, "Cells Minimum Elevation"): np.asarray(t["Cells Minimum Elevation"])}
    eff = rp._correction_effect({AREA: t}, corrected, 20)
    by = _by_name(eff)
    fm = by["Faces Minimum Elevation"]
    assert fm.status == "different" and fm.ids_different == [3, 7] and fm.id_kind == "face"
    assert fm.max_abs_diff == pytest.approx(0.25)
    assert by["Cells Minimum Elevation"].bitwise
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=Path("."), geometry="g.g01.hdf", hecras_version="7.0.2",
        engine=None, options={}, tolerance=None, corrections=[W1_CORR], correction_effect=eff)
    md = report.to_markdown()
    assert "Opt-in correction effect" in md and W1_CORR["id"] in md
    assert report.to_dict()["correction_effect"][0]["dataset"] in {"Cells Minimum Elevation", "Faces Minimum Elevation"}


def test_compute_passes_notices_through_and_logs_once(pair, tmp_path, monkeypatch, caplog):
    _, src = pair
    _as_701(src)
    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "ras-preprocess.exe", version="fake 0", sha256="0" * 64, source="engine_exe"))

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        _bundle_from(Path(geom_hdf), Path(out_bundle))
        return {"areas": [], "notices": [V1_NOTICE, V1_NOTICE]}, ["ras-preprocess"]

    monkeypatch.setattr(rp, "run_engine", run_engine)
    caplog.set_level("WARNING", logger=RP_LOGGER)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        result = GeomPreprocessor.compute_rust_experimental(src, out_path=tmp_path / "o.g02.hdf")
    assert result.notices == [V1_NOTICE, V1_NOTICE]
    assert result.to_dict()["notices"] == result.notices
    logged = [r.getMessage() for r in caplog.records if rp.V1_NOTICE_ID in r.getMessage()]
    assert len(logged) == 1 and "Levees" in logged[0]


def test_strict_mode_passes_engine_flag(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, capture_output, text, timeout, env=None):
        seen["cmd"] = cmd
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"notices": [V1_NOTICE], "components": []}))
        return type("P", (), {"returncode": 0, "stderr": "ras-preprocess: notice: ...", "stdout": ""})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    eng = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")
    opts = rp._engine_options("introsort", None, None, require_supported_version=True)
    report, cmd = rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=None, options=opts)
    assert "--require-supported-version" in cmd and "--target-ras-version" not in cmd
    assert rp.engine_notices(report) == [V1_NOTICE]
    _, cmd = rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=None,
                           options=rp._engine_options("introsort", None, None))
    assert "--require-supported-version" not in cmd


def test_report_records_file_version_warning(tmp_path):
    msg = f"g.g01.hdf: File Version '{OTHER_LABEL}' is not ... results may differ"
    report = RustEquivalenceReport(
        verdict="refused", project_folder=tmp_path, geometry="g.g01.hdf", hecras_version="7.0.2",
        engine=None, options={"allow_file_version_mismatch": True}, tolerance=None,
        file_version=OTHER_LABEL, version_warning=msg, notices=[V1_NOTICE])
    j, m = report.write(tmp_path)
    d = json.loads(j.read_text(encoding="utf-8"))
    assert d["file_version"] == OTHER_LABEL and d["version_warning"] == msg
    assert d["notices"] == [V1_NOTICE] and d["corrections"] == [] and d["expected_differences"] == []
    assert d["correction_effect"] == []
    md = m.read_text(encoding="utf-8")
    assert OTHER_LABEL in md and "File Version mismatch" in md
    assert rp.V1_NOTICE_ID in md and "`Levees`" in md


# ---------------------------------------------------------------------------
# Expected differences: V-1 against a native 7.0.1 oracle
# ---------------------------------------------------------------------------


def _feature(name, pts, reach=20.0, et="Use Profile", tol=0.5):
    return {"name": name, "elevation_type": et, "tolerance": tol, "max_reach": reach,
            "points": np.asarray(pts, float)}


def test_v1_skipped_features_follow_the_engine_rule():
    # ID order: lone 0, system "A" = 1 -> 2 (end of 1 meets start of 2), lone 3, system "B" = 4 -> 5.
    feats = [
        _feature("", [[0, 0], [100, 0]]),
        _feature("A", [[0, 50], [100, 50]]),
        _feature("A", [[110, 50], [200, 50]]),     # starts 10 ft from feature 1's end
        _feature("", [[0, 200], [100, 200]], reach=7.0),
        _feature("B", [[0, 300], [100, 300]]),
        _feature("B", [[100, 300], [200, 300]], reach=30.0),
    ]
    of, systems = rp.ground_line_systems(feats)
    assert of == [None, 0, 0, None, 1, 1] and systems == [[1, 2], [4, 5]]
    skipped = rp.v1_skipped_features(feats)
    # Cutoff = feature 2 (last member of the first multi-member system): 3 and system B are skipped.
    assert [r for _, r in skipped] == [7.0, 30.0]
    assert len(skipped[1][0]) == 4  # both members' points
    # Same name but too far apart: not one system, so nothing is skipped.
    far = [feats[0], feats[1], _feature("A", [[300, 50], [400, 50]]), feats[3]]
    assert rp.v1_skipped_features(far) == []
    # Different Elev Pt Tolerance: not joined either.
    tol = [feats[1], _feature("A", [[110, 50], [200, 50]], tol=1.0), feats[3]]
    assert rp.v1_skipped_features(tol) == []


def test_polyline_distance():
    assert rp.polyline_distance(np.array([[0, -1], [0, 1]]), np.array([[-1, 0], [1, 0]])) == 0.0
    assert rp.polyline_distance(np.array([[0, 5], [10, 5]]), np.array([[0, 0], [10, 0]])) == pytest.approx(5.0)
    assert rp.polyline_distance(np.array([[13, 4], [20, 4]]), np.array([[0, 0], [10, 0]])) == pytest.approx(5.0)


def _perturb_profiles(t, faces, dz=1.0, add_point=()):
    """Copy of an area's arrays with face profiles of ``faces`` changed (optionally one point added)."""
    out = dict(t)
    info = np.asarray(t["Faces Profile Info"]).copy()
    vals = np.asarray(t["Faces Profile Values"])
    pieces, starts = [], []
    pos = 0
    for j in range(info.shape[0]):
        s0, n = int(info[j, 0]), int(info[j, 1])
        seg = vals[s0:s0 + n].copy()
        if j in faces:
            seg[:, 1] += np.float32(dz)
        if j in add_point:
            seg = np.vstack([seg, seg[-1:]])
        pieces.append(seg)
        starts.append((pos, len(seg)))
        pos += len(seg)
    out["Faces Profile Values"] = np.vstack(pieces).astype(vals.dtype)
    out["Faces Profile Info"] = np.asarray(starts, dtype=info.dtype)
    return out


def _bump(t, name, ids, dz=0.5):
    a = np.asarray(t[name]).copy()
    a[list(ids)] = a[list(ids)] + np.asarray(dz, a.dtype)
    return a


@pytest.fixture(scope="module")
def chippewa_area(geom_hdf):
    """The real Chippewa mesh. Its HEC-RAS 6.4 HDF has no face profiles or face-point
    elevations, so those two products are added, packed as HEC-RAS 7 packs them."""
    with h5py.File(geom_hdf, "r") as f:
        t = rp._read_area(f, AREA)
    n_faces = len(t["Faces FacePoint Indexes"])
    if "Faces Profile Info" not in t:
        counts = np.full(n_faces, 3, np.int32)
        starts = np.concatenate([[0], np.cumsum(counts)[:-1]]).astype(np.int32)
        t["Faces Profile Info"] = np.stack([starts, counts], axis=1)
        st = np.tile(np.array([0.0, 5.0, 10.0], np.float32), n_faces)
        z = np.repeat(np.asarray(t["Faces Minimum Elevation"], np.float32), 3)
        t["Faces Profile Values"] = np.stack([st, z], axis=1).astype(np.float32)
    if "FacePoints Elevation" not in t:
        t["FacePoints Elevation"] = np.zeros(len(t["FacePoints Coordinate"]), np.float32)
    return t


def _v1_case(t, root, extra_face=None):
    rust = _perturb_profiles(t, set(root) | ({extra_face} if extra_face is not None else set()),
                             add_point={root[0]})
    fpi = np.asarray(t["Faces FacePoint Indexes"])
    fci = np.asarray(t["Faces Cell Indexes"])
    rust["Faces Minimum Elevation"] = _bump(t, "Faces Minimum Elevation", root)
    rust["FacePoints Elevation"] = _bump(t, "FacePoints Elevation", {int(fpi[root[0], 0])})
    cell = int(fci[root[0], 0])
    rust["Cells Minimum Elevation"] = _bump(t, "Cells Minimum Elevation", {cell}, 0.01)
    return rust, cell


def _gate(faces_in_gate):
    return lambda faces: np.isin(np.asarray(faces), list(faces_in_gate))


def test_v1_all_explained_differences_pass(chippewa_area):
    t = chippewa_area
    root = [10, 11, 12]
    rust, _ = _v1_case(t, root)
    comparisons = rp.compare_area_arrays(AREA, t, rust)
    assert any(not c.passed for c in comparisons)
    entries = rp.classify_v1_differences(AREA, t, rust, comparisons, _gate(root), V1_NOTICE)
    by = _by_name(comparisons)
    for name in ("Faces Profile Values", "Faces Profile Info", "Faces Minimum Elevation",
                 "FacePoints Elevation", "Cells Minimum Elevation"):
        assert by[name].status == "expected_difference" and by[name].passed, name
        assert any("defect V-1, fixed in 7.0.2" in label for label in by[name].labels)
    assert all(c.passed for c in comparisons)
    assert {e["dataset"] for e in entries} >= {"Faces Profile Values", "Cells Minimum Elevation"}
    e = next(e for e in entries if e["dataset"] == "Faces Profile Values")
    assert e["ids"] == root and e["all_explained"] and e["url"] == rp.V1_URL and e["layers"] == ["Levees"]


def test_v1_outside_the_gate_stays_a_mismatch(chippewa_area):
    t = chippewa_area
    root = [10, 11, 12]
    rust, _ = _v1_case(t, root, extra_face=500)
    comparisons = rp.compare_area_arrays(AREA, t, rust)
    entries = rp.classify_v1_differences(AREA, t, rust, comparisons, _gate(root), V1_NOTICE)
    by = _by_name(comparisons)
    prof = by["Faces Profile Values"]
    assert prof.status == "different" and not prof.passed
    assert any("1 unexplained" in label for label in prof.labels)
    e = next(e for e in entries if e["dataset"] == "Faces Profile Values")
    assert e["n_explained"] == 3 and e["unexplained_ids"] == [500] and not e["all_explained"]
    # Derived datasets confined to the root faces are still explained.
    assert by["Faces Minimum Elevation"].status == "expected_difference"


def test_v1_derived_difference_without_a_profile_difference_is_unexplained(chippewa_area):
    t = chippewa_area
    root = [10, 11, 12]
    rust, cell = _v1_case(t, root)
    # A cell minimum and a Manning's n value change far from the root faces.
    fci = np.asarray(t["Faces Cell Indexes"])
    far = next(c for c in range(len(t["Cells Minimum Elevation"])) if c not in set(fci[root].ravel()))
    rust["Cells Minimum Elevation"] = _bump(rust, "Cells Minimum Elevation", {far}, 0.01)
    rust["Cells Center Manning's n"] = _bump(t, "Cells Center Manning's n", {far}, 0.01)
    comparisons = rp.compare_area_arrays(AREA, t, rust)
    rp.classify_v1_differences(AREA, t, rust, comparisons, _gate(root), V1_NOTICE)
    by = _by_name(comparisons)
    assert by["Cells Minimum Elevation"].status == "different"
    assert by["Cells Center Manning's n"].status == "different"  # V-1 never touches Manning's n
    assert not any("V-1" in label for label in by["Cells Center Manning's n"].labels)


def test_v1_nothing_in_gate_explains_nothing(chippewa_area):
    t = chippewa_area
    rust, _ = _v1_case(t, [10, 11, 12])
    comparisons = rp.compare_area_arrays(AREA, t, rust)
    entries = rp.classify_v1_differences(AREA, t, rust, comparisons, _gate([]), V1_NOTICE)
    assert entries == []
    assert all(c.status != "expected_difference" for c in comparisons)


def test_v1_face_gate_uses_face_lines(chippewa_area):
    t = chippewa_area
    lines = rp.face_polylines(t, [10])
    mid = lines[0].mean(axis=0)
    feature = (np.array([mid - [1.0, 0.0], mid + [1.0, 0.0]]), 2.0)
    gate = rp.v1_face_gate(t, [feature])
    mask = gate(np.arange(len(t["Faces FacePoint Indexes"])))
    assert mask[10]
    assert mask.sum() < 50  # local, not the whole mesh


def test_report_lists_expected_differences(tmp_path):
    entry = {"area": AREA, "dataset": "Faces Profile Values", "id_kind": "face", "defect": "V-1",
             "reason": rp.V1_REASON, "notice_id": rp.V1_NOTICE_ID, "url": rp.V1_URL, "layers": ["Levees"],
             "n_explained": 3, "n_unexplained": 0, "ids": [10, 11, 12], "unexplained_ids": [],
             "all_explained": True}
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=tmp_path, geometry="g.g01.hdf", hecras_version="7.0.1",
        engine=None, options={}, tolerance=None, notices=[V1_NOTICE], expected_differences=[entry])
    assert report.summary()["expected_differences"] == [f"{AREA}/Faces Profile Values"]
    md = report.to_markdown()
    assert "Expected differences" in md and rp.V1_REASON in md and rp.V1_URL in md


def test_v1_run_requires_the_rule_to_reproduce_the_notice(geom_hdf, chippewa_area):
    # Chippewa has no ground-line layer named in the notice: nothing may be explained.
    t = chippewa_area
    rust, _ = _v1_case(t, [10, 11, 12])
    comparisons = rp.compare_area_arrays(AREA, t, rust)
    notes = []
    entries = rp._classify_v1_run(geom_hdf, {AREA: t}, {AREA: rust}, comparisons, V1_NOTICE, 20, notes)
    assert entries == [] and any("no difference is classified as expected" in n for n in notes)
    assert all(c.status != "expected_difference" for c in comparisons)


# ---------------------------------------------------------------------------
# Geometry scope check: the engine refuses 1D, storage-area and pipe-network
# components (exit code 3, a ``refused`` record); RAS Commander maps it to
# RustPreprocessRefusedError and never falls back on its own.
# ---------------------------------------------------------------------------

SCOPE_COMPONENTS = [
    {"id": "river-reaches", "label": "1D river reaches", "count": 1, "source": "hdf",
     "location": "Geometry/River Centerlines/Attributes"},
    {"id": "cross-sections", "label": "1D cross sections", "count": 61, "source": "hdf",
     "location": "Geometry/Cross Sections/Attributes"},
    {"id": "lateral-structures", "label": "lateral structures", "count": 2, "source": "hdf",
     "location": "Geometry/Structures/Attributes Type=Lateral"},
]
SCOPE_MESSAGE = ("refused: M.g02.hdf: the geometry has components this engine is not qualified to "
                 "preprocess: 1 1D river reaches [river-reaches] (...); 61 1D cross sections "
                 "[cross-sections] (...); 2 lateral structures [lateral-structures] (...). The engine "
                 "computes 2D flow-area tables only; preprocess this geometry with native HEC-RAS "
                 "(nothing was written)")


def _scope_report():
    return {"status": "refused", "command": "all", "components": SCOPE_COMPONENTS,
            "refused": {"reason": "unqualified-geometry-components", "message": SCOPE_MESSAGE,
                        "components": SCOPE_COMPONENTS},
            "unqualified_components_allowed": []}


def _refusing_engine(monkeypatch, *, write_report=True, stdout=True):
    seen = {}

    def fake_run(cmd, capture_output, text, timeout, env=None):
        seen["cmd"], seen["env"] = cmd, env
        if write_report:
            Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps(_scope_report()))
        return type("P", (), {"returncode": rp.ENGINE_EXIT_REFUSED,
                              "stderr": "ras-preprocess: " + SCOPE_MESSAGE,
                              "stdout": json.dumps(_scope_report()) if stdout else ""})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    return seen


def _fake_info(tmp_path):
    return rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")


@pytest.mark.parametrize("write_report, stdout", [(True, True), (True, False), (False, True)])
def test_scope_refusal_maps_to_refused_error_with_components(tmp_path, monkeypatch, write_report, stdout):
    _refusing_engine(monkeypatch, write_report=write_report, stdout=stdout)
    with pytest.raises(RustPreprocessRefusedError) as exc:
        rp.run_engine(_fake_info(tmp_path), tmp_path / "M.g02.hdf", out_bundle=None,
                      options=rp._engine_options("introsort", None, None))
    err = exc.value
    assert isinstance(err, RustPreprocessError)
    assert err.reason == "unqualified-geometry-components"
    assert [(c["id"], c["count"]) for c in err.components] == [
        ("river-reaches", 1), ("cross-sections", 61), ("lateral-structures", 2)]
    assert err.refusal == SCOPE_MESSAGE and "native HEC-RAS" in str(err)
    assert err.report["status"] == "refused"
    assert err.geometry_hdf == tmp_path / "M.g02.hdf"


def test_scope_refusal_without_any_report_still_refuses(tmp_path, monkeypatch):
    _refusing_engine(monkeypatch, write_report=False, stdout=False)
    with pytest.raises(RustPreprocessRefusedError) as exc:
        rp.run_engine(_fake_info(tmp_path), tmp_path / "M.g02.hdf", out_bundle=None,
                      options=rp._engine_options("introsort", None, None))
    assert exc.value.components == [] and exc.value.reason is None
    assert "cross sections" in exc.value.refusal


def test_engine_environment_never_lifts_the_scope_check(tmp_path, monkeypatch):
    monkeypatch.setenv(rp.ENGINE_ALLOW_ENV, "all")
    seen = _refusing_engine(monkeypatch)
    with pytest.raises(RustPreprocessRefusedError):
        rp.run_engine(_fake_info(tmp_path), tmp_path / "M.g02.hdf", out_bundle=None,
                      options=rp._engine_options("introsort", None, None))
    assert rp.ENGINE_ALLOW_ENV not in seen["env"]
    assert "--allow-unqualified-component" not in seen["cmd"]


def test_allow_unqualified_components_is_validated_and_passed(tmp_path, monkeypatch):
    opts = rp._engine_options("introsort", None, None,
                              allow_unqualified_components=["lateral-structures", "cross-sections",
                                                            "cross-sections"])
    assert opts["allow_unqualified_components"] == ["cross-sections", "lateral-structures"]
    assert rp._engine_options("introsort", None, None)["allow_unqualified_components"] == []
    assert rp._engine_options("introsort", None, None,
                              allow_unqualified_components="all")["allow_unqualified_components"] == ["all"]
    with pytest.raises(ValueError, match="unknown geometry components"):
        rp._engine_options("introsort", None, None, allow_unqualified_components=["pipes"])
    cmd = _engine_command(tmp_path, monkeypatch, opts)
    flags = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--allow-unqualified-component"]
    assert flags == ["cross-sections", "lateral-structures"]
    # The qualified set itself: test_qualified_components_cover_the_integrated_scope.
    assert set(rp.QUALIFIED_GEOMETRY_COMPONENTS) <= set(rp.GEOMETRY_COMPONENTS)


def test_engine_without_the_scope_check_is_an_error(tmp_path, monkeypatch):
    def fake_run(cmd, capture_output, text, timeout, env=None):
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"notices": [], "corrections": []}))
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    with pytest.raises(RustPreprocessError, match="predates the engine's geometry scope check"):
        rp.run_engine(_fake_info(tmp_path), tmp_path / "g.hdf", out_bundle=None,
                      options=rp._engine_options("introsort", None, None))


def test_compute_propagates_scope_refusal_and_writes_nothing(pair, tmp_path, monkeypatch):
    """compute_rust_experimental raises the refusal unchanged (the same path as every
    other engine refusal); the source is untouched and no output or bundle is left."""
    _, src = pair
    _as_701(src)
    before = _sha(src)
    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: _fake_info(tmp_path))
    _refusing_engine(monkeypatch)
    out = tmp_path / "out" / "o.g02.hdf"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(RustPreprocessRefusedError) as exc:
            GeomPreprocessor.compute_rust_experimental(src, out_path=out)
    assert [c["id"] for c in exc.value.components] == ["river-reaches", "cross-sections", "lateral-structures"]
    assert not out.exists() and _sha(src) == before
    assert not list(out.parent.glob("ras-preprocess-bundle-*"))


def test_compute_without_2d_areas_is_a_refusal(tmp_path, monkeypatch):
    g = tmp_path / "OneD.g01.hdf"
    with h5py.File(g, "w") as f:
        f.attrs["File Version"] = np.bytes_("HEC-RAS 7.0.1 June 2026")
        f.create_group("Geometry").attrs["Complete Geometry"] = np.bytes_("True")
    calls = _fake_engine(monkeypatch, tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(RustPreprocessRefusedError, match="no 2D flow areas") as exc:
            GeomPreprocessor.compute_rust_experimental(g, out_path=tmp_path / "o.g01.hdf")
    assert exc.value.reason == "no-2d-flow-areas" and calls == []


def test_harness_report_lists_refused_components(tmp_path):
    report = RustEquivalenceReport(
        verdict="refused", project_folder=tmp_path, geometry="Muncie.g02.hdf", hecras_version="7.0.1",
        engine=None, options={}, tolerance=None, refusal=SCOPE_MESSAGE,
        refused_components=SCOPE_COMPONENTS)
    j, m = report.write(tmp_path)
    d = json.loads(j.read_text(encoding="utf-8"))
    assert d["verdict"] == "refused" and d["refused_components"] == SCOPE_COMPONENTS
    md = m.read_text(encoding="utf-8")
    assert "## Refused" in md and "`cross-sections` (1D cross sections) | 61" in md
    assert "Preprocess this geometry with native HEC-RAS." in md


# --- 1D and pipe components (engine 1D cross sections and 7.0.2 pipe networks) ---


def _one_d_file(path: Path, *, sections: int = 3, label: str = V702) -> Path:
    """A minimal 1D-only geometry HDF: authored cross sections and stored 1D products."""
    with h5py.File(path, "w") as f:
        f.attrs["File Version"] = np.bytes_(label)
        g = f.create_group("Geometry")
        g.attrs["Complete Geometry"] = np.bytes_("True")
        g.create_dataset("Cross Sections/Attributes", data=np.zeros(sections, dtype=[("RS", "S8")]))
        g.create_dataset("Cross Sections/Property Tables/XSEC Value", data=np.arange(12, dtype="f4").reshape(4, 3))
        g.create_dataset("Cross Sections/Property Tables/XSEC Info", data=np.zeros((sections, 2), "i4"))
        fd = g.create_dataset("Cross Sections/Flow Distribution/Area", data=np.ones((2, 5), "f4"))
        fd[0, 4] = np.nan  # a NaN the native tables carry
        g.create_dataset("GeomPreprocess/XSEC Properties/ZMN", data=np.ones(sections, "f4"))
    return path


def test_poisoning_handles_1d_only_geometry(tmp_path):
    g = _one_d_file(tmp_path / "OneD.g01.hdf")
    assert rp._poison_products(g) == [] and rp._nan_masks(g) == {}
    paths = rp._one_d_product_paths(g)
    assert sorted(paths) == [
        "Geometry/Cross Sections/Flow Distribution/Area",
        "Geometry/Cross Sections/Property Tables/XSEC Value",
        "Geometry/GeomPreprocess/XSEC Properties/ZMN",
    ]  # integer tables are left alone
    masks = rp._nan_masks_paths(g, paths)
    assert rp._poison_paths(g, paths) == paths
    stale = rp._unrecomputed_paths(g, paths, masks)
    assert len(stale) == 3 and all("values" in s for s in stale)
    with h5py.File(g, "r+") as f:
        d = f["Geometry/Cross Sections/Flow Distribution/Area"]
        d[...] = 1.0
        d[0, 4] = np.nan  # the stored NaN does not count as unrecomputed
        del f["Geometry/GeomPreprocess/XSEC Properties/ZMN"]
    stale = rp._unrecomputed_paths(g, paths, masks)
    assert not any("Flow Distribution/Area" in s for s in stale)
    assert "Geometry/GeomPreprocess/XSEC Properties/ZMN (missing)" in stale


def test_rebuild_pipes_flag_only_with_a_bundle(tmp_path, monkeypatch):
    options = rp._engine_options("introsort", None, None, rebuild_pipes=True)
    assert "--rebuild-pipes" not in _engine_command(tmp_path, monkeypatch, options)
    seen = {}

    def fake_run(cmd, capture_output, text, timeout, env=None):
        seen["cmd"] = cmd
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"components": [], "refused": None}))
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    eng = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")
    rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=tmp_path / "b", options=options)
    assert "--rebuild-pipes" in seen["cmd"]


def test_one_d_refusal_surfaces_the_engine_records(tmp_path, monkeypatch):
    """The engine's whole-geometry 1D refusal (exit 3, reason 1d-tables-refused) keeps its records."""
    report = {"status": "refused", "components": [{"id": "cross-sections", "count": 1808}],
              "refused": {"reason": "1d-tables-refused",
                          "message": "refused: g: reach cell 172 (nothing was written)",
                          "items": ["reach cell 172: vertical face"]}}

    def fake_run(cmd, capture_output, text, timeout, env=None):
        return type("P", (), {"returncode": rp.ENGINE_EXIT_REFUSED, "stdout": json.dumps(report),
                              "stderr": "ras-preprocess: refused: g: reach cell 172 (nothing was written)"})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    eng = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")
    with pytest.raises(RustPreprocessRefusedError) as exc:
        rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=tmp_path / "b",
                      options=rp._engine_options("introsort", None, None))
    assert exc.value.reason == "1d-tables-refused"
    assert exc.value.report["refused"]["items"] == ["reach cell 172: vertical face"]
    assert exc.value.report["components"] == report["components"]


def test_result_and_report_expose_components_and_refused(tmp_path):
    components = [{"id": "cross-sections", "label": "1D cross sections", "count": 178, "source": "hdf",
                   "location": "Geometry/Cross Sections/Attributes"}]
    result = rp.RustPreprocessResult(
        geometry_hdf=tmp_path / "g.hdf", source_geometry_hdf=tmp_path / "s.hdf", in_place=False,
        engine=rp.RustEngineInfo(path=tmp_path / "e.exe", version="0", sha256="0", source="engine_exe"),
        options={}, command=[], engine_report={"components": components, "refused": None},
        writeback={}, currency={}, source_sha256="0", elapsed_seconds=0.0, started_utc="")
    assert result.components == components and result.refused is None
    d = result.to_dict()
    assert d["components"] == components and d["refused"] is None
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=tmp_path, geometry="g.hdf", hecras_version="7.0.2",
        engine=None, options={"allow_unqualified_components": []}, tolerance=None, components=components)
    j, m = report.write(tmp_path)
    assert json.loads(j.read_text(encoding="utf-8"))["components"] == components
    assert "`cross-sections` (1D cross sections) | 178" in m.read_text(encoding="utf-8")


def test_component_write_needs_the_engine_scripts(tmp_path, monkeypatch):
    g = _one_d_file(tmp_path / "OneD.g01.hdf")
    bundle = tmp_path / "bundle"
    (bundle / "1d").mkdir(parents=True)
    (bundle / "manifest.json").write_text(json.dumps({"one_d": {"bundle": "1d"}, "areas": []}))
    monkeypatch.delenv(rp.ENGINE_SCRIPTS_ENV_VAR, raising=False)
    eng = rp.RustEngineInfo(path=tmp_path / "bin" / "e.exe", version="0", sha256="0", source="engine_exe")
    before = _sha(g)
    with pytest.raises(RustPreprocessError, match=rp.ENGINE_SCRIPTS_ENV_VAR):
        rp._write_component_bundle(g, bundle, eng)
    assert _sha(g) == before and not list(tmp_path.glob(".ras-preprocess-write-*"))


def test_compute_with_cross_sections_reaches_the_engine(tmp_path, monkeypatch):
    g = _one_d_file(tmp_path / "OneD.g01.hdf")
    seen = {}

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        seen["options"] = options
        raise RustPreprocessRefusedError("stop here", Path(geom_hdf), reason="test")

    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "e.exe", version="0", sha256="0", source="engine_exe"))
    monkeypatch.setattr(rp, "run_engine", run_engine)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(RustPreprocessRefusedError, match="stop here"):
            GeomPreprocessor.compute_rust_experimental(
                g, out_path=tmp_path / "o.g01.hdf", hecras_network_share_mfn_drop=True,
                correct_face_mann_overrides=True)
    opts = seen["options"]
    assert opts["hecras_network_share_mfn_drop"] is True and opts["rebuild_pipes"] is False
    # The legacy D-5 keyword is dropped when the share opt-in is given.
    assert rp.D5_CORRECTION not in opts["corrections"]
    assert not (tmp_path / "o.g01.hdf").exists()


# ---------------------------------------------------------------------------
# Integration scope (2026-12-01): storage areas, laterals, SA/SA connections,
# compiled connectivity (S2), pump stations (P1), regions and D-4/D-2 options (R2)
# ---------------------------------------------------------------------------


def test_qualified_components_cover_the_integrated_scope():
    assert set(rp.QUALIFIED_GEOMETRY_COMPONENTS) == {
        "2d-connections", "river-reaches", "cross-sections", "junctions", "storage-areas",
        "lateral-structures", "sa-connections", "pipe-networks", "pipe-conduits", "pipe-nodes",
        "pump-stations"}
    assert set(rp.QUALIFIED_GEOMETRY_COMPONENTS) <= set(rp.GEOMETRY_COMPONENTS)
    for refused in ("inline-structures", "bridges", "culverts", "multiple-openings", "other-structures"):
        assert refused not in rp.QUALIFIED_GEOMETRY_COMPONENTS


def test_hecras_processors_is_validated_and_passed(tmp_path, monkeypatch):
    for bad in (0, -2, 2.5, True, 1025):
        with pytest.raises(ValueError, match="hecras_processors"):
            rp._engine_options("introsort", None, None, hecras_processors=bad)
    assert 1 <= rp.default_hecras_processors() <= rp.MAX_HECRAS_WORKERS
    cmd = _engine_command(tmp_path, monkeypatch, rp._engine_options("introsort", None, None))
    assert "--hecras-processors" not in cmd
    cmd = _engine_command(tmp_path, monkeypatch, rp._engine_options(
        "introsort", None, None, hecras_workers=5, hecras_processors=12))
    assert cmd[cmd.index("--hecras-workers") + 1] == "5"
    assert cmd[cmd.index("--hecras-processors") + 1] == "12"


def test_new_correction_flags_are_passed(tmp_path, monkeypatch):
    cmd = _engine_command(tmp_path, monkeypatch, rp._engine_options(
        "introsort", None, None, corrections=[rp.P17_CORRECTION, rp.D2_CORRECTION]))
    assert [c for c in cmd if c.startswith("--correct-")] == [
        "--correct-green-ampt-optional", "--correct-node-terrain-mods"]
    assert rp._requested_corrections(green_ampt_optional=True, node_terrain_mods=True) == [
        rp.D2_CORRECTION, rp.P17_CORRECTION]


def test_engine_without_a_passed_option_is_a_clear_error(tmp_path, monkeypatch):
    def fake_run(cmd, capture_output, text, timeout, env=None):
        return type("P", (), {"returncode": 2, "stdout": "", "stderr":
                              "error: unexpected argument '--hecras-processors' found"})()

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    eng = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="engine_exe")
    with pytest.raises(RustPreprocessError, match="does not accept an option"):
        rp.run_engine(eng, tmp_path / "g.hdf", out_bundle=None,
                      options=rp._engine_options("introsort", None, None, hecras_processors=8))


def test_compute_defaults_processors_to_this_host_and_passes_corrections(tmp_path, monkeypatch):
    g = _one_d_file(tmp_path / "OneD.g01.hdf")
    seen = {}

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        seen["options"] = options
        raise RustPreprocessRefusedError("stop here", Path(geom_hdf), reason="test")

    monkeypatch.setattr(rp, "resolve_engine", lambda exe=None, **_kw: rp.RustEngineInfo(
        path=tmp_path / "e.exe", version="0", sha256="0", source="engine_exe"))
    monkeypatch.setattr(rp, "run_engine", run_engine)
    monkeypatch.setattr(rp.os, "cpu_count", lambda: 6)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        with pytest.raises(RustPreprocessRefusedError):
            GeomPreprocessor.compute_rust_experimental(
                g, out_path=tmp_path / "o.g01.hdf", correct_green_ampt_optional=True,
                correct_node_terrain_mods=True)
        assert seen["options"]["hecras_processors"] == 6
        assert seen["options"]["corrections"] == [rp.D2_CORRECTION, rp.P17_CORRECTION]
        with pytest.raises(RustPreprocessRefusedError):
            GeomPreprocessor.compute_rust_experimental(
                g, out_path=tmp_path / "o.g01.hdf", hecras_processors=16, hecras_workers=3)
    assert seen["options"]["hecras_processors"] == 16 and seen["options"]["hecras_workers"] == 3
    assert seen["options"]["corrections"] == []


def _storage_file(path: Path) -> Path:
    """A 1D geometry HDF with stored solver connectivity, Polygon Area and pump cells."""
    _one_d_file(path)
    cell = np.dtype([("Pump Station ID", "<i4"), ("Pump Group ID", "<i4"), ("Pump ID", "<i4"),
                     ("Cell Index", "<i4"), ("Station Start", "<f4"), ("Station End", "<f4")])
    with h5py.File(path, "r+") as f:
        for group in rp.CONNECTIVITY_GROUPS:
            g = f.create_group(f"{rp.GEOM_PREPROCESS}/{group}")
            g.attrs["N"] = np.int32(3)
            g.create_dataset("A", data=np.arange(3, dtype="i4"))
        f.create_dataset(rp.POLYGON_AREA, data=np.array([10.0, 20.0], "f8"))
        rows = np.zeros(3, cell)
        rows["Cell Index"] = [4, 5, 6]
        f.create_dataset(f"{rp.PUMP_CELLS}/Inlet Cells", data=rows)
    return path


def test_connectivity_is_stripped_and_missing_rebuilds_are_detected(tmp_path):
    g = _storage_file(tmp_path / "S.g01.hdf")
    paths = rp._connectivity_paths(g)
    assert paths == [f"{rp.GEOM_PREPROCESS}/{x}" for x in rp.CONNECTIVITY_GROUPS] + [rp.POLYGON_AREA]
    assert f"{rp.GEOM_PREPROCESS}/XSEC Properties" not in paths  # a float product, poisoned instead
    assert rp._strip_paths(g, paths) == paths
    assert rp._connectivity_paths(g) == [] and rp._missing_paths(g, paths) == paths
    with h5py.File(g, "r") as f:
        assert "Geometry/GeomPreprocess/XSEC Properties/ZMN" in f
    assert rp._missing_paths(g, []) == []


def test_pump_cells_are_seeded_and_stale_rows_detected(tmp_path):
    g = _storage_file(tmp_path / "P.g01.hdf")
    seeded = rp._invalidate_pump_cells(g)
    assert seeded == [f"{rp.PUMP_CELLS}/Inlet Cells"]
    assert rp._stale_pump_cells(g, seeded) == seeded
    with h5py.File(g, "r+") as f:
        d = f[seeded[0]]
        rows = d[()]
        rows["Cell Index"] = [7, 8, 9]
        d[...] = rows
    assert rp._stale_pump_cells(g, seeded) == []
    assert rp._invalidate_pump_cells(_one_d_file(tmp_path / "none.g01.hdf")) == []


REGION_CELLS = "Geometry/Land Cover (Manning's n)/Internal Cells"
REGION_ATTRS = "Geometry/Land Cover (Manning's n)/Attributes"


def _region_bundle(folder: Path, cells) -> Tuple[Path, dict]:
    folder.mkdir(parents=True, exist_ok=True)
    pair = np.dtype([("Region ID", "<i4"), ("Cell Index", "<i4")])
    attrs = np.array([(b"North", b"Perimeter 1")], dtype=[("Name", "S5"), ("2D Area Name", "S11")])
    rows = np.array(cells, dtype=pair)
    (folder / "cells.bin").write_bytes(rows.tobytes())
    (folder / "attrs.bin").write_bytes(attrs.tobytes())
    manifest = {"geometry_datasets": [
        {"dataset": REGION_CELLS, "dtype": "[('Region ID', '<i4'), ('Cell Index', '<i4')]",
         "shape": [len(rows)], "file": "cells.bin"},
        {"dataset": REGION_ATTRS, "dtype": "[('Name', 'S5'), ('2D Area Name', 'S11')]",
         "shape": [1], "file": "attrs.bin"},
    ]}
    return folder, manifest


def test_region_tables_are_read_and_compared_not_written(tmp_path):
    bundle, manifest = _region_bundle(tmp_path / "b", [(0, 3), (0, 1), (0, 2)])
    regions = rp._bundle_regions(bundle, manifest)
    assert regions[REGION_CELLS]["Cell Index"].tolist() == [3, 1, 2]
    g = _one_d_file(tmp_path / "R.g01.hdf")
    assert {r["status"] for r in rp.compare_regions(regions, g).values()} == {"missing"}
    with h5py.File(g, "r+") as f:
        f.create_dataset(REGION_CELLS, data=regions[REGION_CELLS][[1, 2, 0]])  # native order differs
        f.create_dataset(REGION_ATTRS, data=regions[REGION_ATTRS])
    record = rp.compare_regions(regions, g)
    assert record[REGION_CELLS]["status"] == "same_set"
    assert record[REGION_ATTRS]["status"] == "bitwise"
    with h5py.File(g, "r+") as f:
        d = f[REGION_CELLS]
        rows = d[()]
        rows["Cell Index"][0] = 99
        d[...] = rows
    assert rp.compare_regions(regions, g)[REGION_CELLS]["status"] == "different"


def _fake_writers(root: Path, xs_written, groups, pump_rows=()) -> Path:
    """Engine writer stand-ins: copy the target and write the receipt the real writers do."""
    (root / "xs_tables").mkdir(parents=True)
    (root / "pipe_networks").mkdir(parents=True)
    (root / "xs_tables" / "write_back.py").write_text(
        "import json, shutil, sys\n"
        "target, bundle, out = sys.argv[1:4]\n"
        "shutil.copyfile(target, out)\n"
        f"json.dump({{'datasets_written': {list(xs_written)!r}, "
        f"'connectivity_groups_replaced': {list(groups)!r}}}, open(sys.argv[5], 'w'))\n",
        encoding="utf-8")
    (root / "pipe_networks" / "write_back.py").write_text(
        "import json, shutil, sys\n"
        "bundle, out = sys.argv[1:3]\n"
        "m = json.load(open(bundle + '/manifest.json'))\n"
        "shutil.copyfile(m['geometry'], out)\n", encoding="utf-8")
    return root


def test_component_receipt_separates_connectivity_pumps_and_regions(tmp_path, monkeypatch):
    g = _storage_file(tmp_path / "S.g01.hdf")
    xs_written = ["Geometry/Cross Sections/Property Tables/XSEC Value",
                  "Geometry/GeomPreprocess/XSEC Properties/ZMN",
                  "Geometry/GeomPreprocess/IBC_CON/A", "Geometry/GeomPreprocess/Storage Areas/A",
                  rp.POLYGON_AREA]
    scripts = _fake_writers(tmp_path / "scripts", xs_written,
                            ["Geometry/GeomPreprocess/IBC_CON", "Geometry/GeomPreprocess/Storage Areas"])
    monkeypatch.setenv(rp.ENGINE_SCRIPTS_ENV_VAR, str(scripts))
    bundle, manifest = _region_bundle(tmp_path / "bundle", [(0, 1)])
    (bundle / "1d").mkdir()
    pipes = bundle / "pipes"
    pipes.mkdir()
    (pipes / "manifest.json").write_text(json.dumps({
        "geometry": str(g), "networks": [{"name": "Base", "datasets": [{"name": "Cell Info"}]}],
        "conduit_terrain_profiles": [{"name": "Terrain Profiles Info"}],
        "pump_cells": [{"name": "Inlet Cells"}, {"name": "Outlet Cells"}]}))
    manifest.update({"one_d": {"bundle": "1d"}, "pipe_bundle": "pipes", "areas": [],
                     "notices": [], "corrections": []})
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    eng = rp.RustEngineInfo(path=tmp_path / "bin" / "e.exe", version="0", sha256="0", source="engine_exe")
    receipt = rp._write_component_bundle(g, bundle, eng)
    products = receipt["component_datasets"]
    assert products["1d"] == xs_written[:2]
    assert products["connectivity"] == xs_written[2:]
    assert products["pumps"] == [f"{rp.PUMP_CELLS}/Inlet Cells", f"{rp.PUMP_CELLS}/Outlet Cells"]
    assert products["pipes"] == ["Geometry/Pipe Networks/Base/Cell Info",
                                 "Geometry/Pipe Conduits/Terrain Profiles Info"]
    assert receipt["connectivity_groups"] == ["IBC_CON", "Storage Areas"]
    assert {r["status"] for r in receipt["land_cover_regions"].values()} == {"missing"}
    Path(receipt["backup"]).unlink()
    with h5py.File(g, "r") as f:  # region tables are never written
        assert REGION_CELLS not in f


def test_connectivity_group_attributes_are_compared(tmp_path):
    a = _storage_file(tmp_path / "a.g01.hdf")
    b = _storage_file(tmp_path / "b.g01.hdf")
    rows = rp._compare_group_attributes(a, b, ["IBC_CON", "Skyline"])
    assert [(r.dataset, r.status) for r in rows] == [
        ("Geometry/GeomPreprocess/IBC_CON (attributes)", "bitwise"),
        ("Geometry/GeomPreprocess/Skyline (attributes)", "bitwise")]
    with h5py.File(b, "r+") as f:
        f["Geometry/GeomPreprocess/IBC_CON"].attrs["N"] = np.int32(4)
        del f["Geometry/GeomPreprocess/Skyline"]
    rows = rp._compare_group_attributes(a, b, ["IBC_CON", "Skyline"])
    assert [r.status for r in rows] == ["different", "missing_rust"]
    assert rows[0].labels == ["differing attributes: N"] and not rows[0].passed


def test_result_and_report_expose_qualified_scope_and_regions(tmp_path):
    regions = {REGION_CELLS: {"status": "same_set", "rows": 3}}
    result = rp.RustPreprocessResult(
        geometry_hdf=tmp_path / "g.hdf", source_geometry_hdf=tmp_path / "s.hdf", in_place=False,
        engine=rp.RustEngineInfo(path=tmp_path / "e.exe", version="0", sha256="0", source="engine_exe"),
        options={}, command=[], engine_report={"components": [], "refused": None,
                                               "qualified_components": ["storage-areas"]},
        writeback={"land_cover_regions": regions}, currency={}, source_sha256="0",
        elapsed_seconds=0.0, started_utc="")
    assert result.qualified_components == ["storage-areas"]
    assert result.to_dict()["land_cover_regions"] == regions
    result.engine_report.pop("qualified_components")
    assert result.qualified_components == list(rp.QUALIFIED_GEOMETRY_COMPONENTS)
    report = RustEquivalenceReport(
        verdict="equivalent", project_folder=tmp_path, geometry="g.hdf", hecras_version="7.0.2",
        engine=None, options={}, tolerance=None, land_cover_regions=regions)
    j, m = report.write(tmp_path)
    assert json.loads(j.read_text(encoding="utf-8"))["land_cover_regions"] == regions
    assert "User Manning's n regions" in m.read_text(encoding="utf-8")
