"""Regression tests for the PR #929 review of the experimental Rust preprocessor.

No engine and no HEC-RAS: the comparator and harness helpers run on small
arrays, and the guarded write-back on the real ``RasExamples`` Chippewa_2D
geometry HDF (temporary copies).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import ExperimentalWarning, RustPreprocessError
from ras_commander.RasExamples import RasExamples
from ras_commander.geom import _rust_preprocess as rp

from test_rust_preprocess_experimental import _as_701, _bundle_from

AREA = "Perimeter 1"


def _sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def chippewa(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("review_chippewa")
    project = RasExamples.extract_project("Chippewa_2D", output_path=root)
    return project / "Chippewa_2D.g01.hdf"


@pytest.fixture
def geom(chippewa, tmp_path) -> Path:
    g = tmp_path / "work" / "Model.g01.hdf"
    g.parent.mkdir()
    shutil.copy2(chippewa, g)
    _as_701(g)
    return g


# --- Packed-table comparison with no shared rows (Greptile P2, CodeRabbit) ---------


def test_packed_count_change_on_every_owner_is_reported_not_raised():
    info_a = np.array([[0, 1]]), np.array([[0.0]], np.float32)
    info_b = np.array([[0, 2]]), np.array([[0.0], [1.0]], np.float32)
    cmp = rp._compare_packed("A", "Faces Area Elevation Values", "product",
                             info_a[0], info_a[1], info_b[0], info_b[1], None, {}, 20)
    assert cmp.passed is False and cmp.status == "different"
    assert cmp.ids_different == [0]


def test_two_empty_packed_tables_are_bitwise():
    info = np.zeros((0, 2), np.int32)
    vals = np.zeros((0, 2), np.float32)
    cmp = rp._compare_packed("A", "Faces Area Elevation Values", "product", info, vals, info, vals,
                             None, {}, 20)
    assert cmp.passed is True and cmp.status == "bitwise"


# --- Topology is exact under a product tolerance (CodeRabbit) ----------------------


def test_tolerance_does_not_relax_input_datasets():
    native = {"FacePoints Coordinate": np.array([[0.0, 0.0], [1.0, 1.0]]),
              "Cells Minimum Elevation": np.array([1.0, 2.0], np.float32)}
    rust = {"FacePoints Coordinate": np.array([[0.0, 0.0], [1.005, 1.0]]),
            "Cells Minimum Elevation": np.array([1.0, 2.005], np.float32)}
    out = {c.dataset: c for c in rp.compare_area_arrays("A", native, rust, tolerance=0.01)}
    assert out["FacePoints Coordinate"].category == "input"
    assert out["FacePoints Coordinate"].passed is False and out["FacePoints Coordinate"].tolerance is None
    assert out["Cells Minimum Elevation"].status == "within_tolerance"


# --- Packed offsets start at zero before the V-1 count exemption (CodeRabbit) ------


def test_packed_info_must_start_at_offset_zero():
    assert rp._contiguous(np.array([[0, 2]]))
    assert not rp._contiguous(np.array([[1, 3]]))
    assert rp._contiguous(np.zeros((0, 2)))
    native = {"Faces Profile Info": np.array([[0, 2]])}
    rust = {"Faces Profile Info": np.array([[1, 3]])}
    assert rp._differing_owners("Faces Profile Info", native, rust) is None


# --- Unique, owned write-back backup (Greptile P2, CodeRabbit) ---------------------


def test_write_bundle_never_overwrites_a_retained_backup(geom, tmp_path):
    retained = geom.with_name(geom.name + ".pre-rust.bak")
    retained.write_bytes(b"earlier recovery copy")
    receipt = rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"))
    assert retained.read_bytes() == b"earlier recovery copy"
    assert Path(receipt["backup"]) != retained and Path(receipt["backup"]).is_file()


def test_failed_write_restores_only_its_own_backup(geom, tmp_path, monkeypatch):
    retained = geom.with_name(geom.name + ".pre-rust.bak")
    retained.write_bytes(b"earlier recovery copy")
    real_snapshot = rp._attribute_snapshot
    calls = []

    def snapshot(path):
        # The post-write check sees an unexpected attribute change, after the
        # tables were written, so the call must restore from its own backup.
        calls.append(path)
        out = real_snapshot(path)
        return {**out, "/@unexpected": b"1"} if len(calls) > 1 else out

    monkeypatch.setattr(rp, "_attribute_snapshot", snapshot)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="attributes other than"):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"))
    assert _sha(geom) == before and retained.read_bytes() == b"earlier recovery copy"
    assert [p.name for p in geom.parent.glob("*.pre-rust.bak")] == [retained.name]


# --- Finalization inside the write-back transaction (CodeRabbit) -------------------


def test_failed_timestamp_restore_rolls_the_write_back(geom, tmp_path, monkeypatch):
    before = _sha(geom)
    real_utime = rp.os.utime

    def broken_utime(path, *args, **kwargs):
        # shutil.copystat (backup and restore) passes follow_symlinks; only the
        # write-back's own timestamp restore fails.
        if "follow_symlinks" not in kwargs and Path(path) == geom:
            raise PermissionError("utime denied")
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(rp.os, "utime", broken_utime)
    with pytest.raises(PermissionError):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"))
    monkeypatch.undo()
    assert _sha(geom) == before
    assert not list(geom.parent.glob("*.pre-rust.bak"))


def test_lc_hash_warning_promoted_to_error_rolls_the_write_back(geom, tmp_path):
    with h5py.File(geom, "r+") as f:
        f[f"{rp.AREAS}/{AREA}"].attrs[rp.LC_HASH_ATTR] = np.bytes_(b"x" * 32)
    before = _sha(geom)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ExperimentalWarning)
        with pytest.raises(ExperimentalWarning, match=rp.LC_HASH_ATTR):
            rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"))
    assert _sha(geom) == before


# --- Engine launch and report errors are domain errors (CodeRabbit, Greptile P1) ---


def _options():
    return rp._engine_options("introsort", None, None, require_supported_version=False, corrections=(),
                              hecras_workers=None, hecras_processors=1,
                              hecras_network_share_mfn_drop=False, rebuild_pipes=False)


def test_engine_launch_failure_is_a_rust_preprocess_error(tmp_path):
    info = rp.RustEngineInfo(path=tmp_path / "gone" / "ras-preprocess.exe", version="x", sha256="0", source="t")
    with pytest.raises(RustPreprocessError, match="cannot launch"):
        rp.run_engine(info, tmp_path / "Model.g01.hdf", out_bundle=None, options=_options(), timeout=30)


def test_malformed_engine_report_is_a_rust_preprocess_error(tmp_path, monkeypatch):
    def fake_run(cmd, capture_output, text, timeout, env=None):
        Path(cmd[cmd.index("--report") + 1]).write_text("{not json", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    info = rp.RustEngineInfo(path=tmp_path / "ras-preprocess.exe", version="x", sha256="0", source="t")
    with pytest.raises(RustPreprocessError, match="unreadable report"):
        rp.run_engine(info, tmp_path / "Model.g01.hdf", out_bundle=None, options=_options(), timeout=30)


# --- Harness: drive-preserving workspace, failed native pipe run (CodeRabbit) ------


def test_harness_resolves_work_dir_with_safe_resolve(tmp_path, monkeypatch):
    from ras_commander.RasUtils import RasUtils

    project = tmp_path / "project"
    project.mkdir()
    (project / "P.prj").write_text("Proj Title=P\n", encoding="utf-8")
    seen = []

    def spy(path, *args, **kwargs):
        seen.append(Path(path))
        return Path(path).absolute()

    monkeypatch.setattr(RasUtils, "safe_resolve", staticmethod(spy))
    monkeypatch.setattr(rp, "resolve_engine", lambda *a, **k: rp.RustEngineInfo(
        path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="t"))
    with pytest.raises(ValueError, match="outside the source project"):
        rp.validate_rust_equivalence(project, "01", work_dir=project / "work", hecras_version="7.0.2")
    assert project / "work" in seen


def test_failed_native_pipe_rebuild_is_never_the_reference(tmp_path, monkeypatch):
    from ras_commander.RasProcess import RasProcess

    g = tmp_path / "Model.g01.hdf"
    with h5py.File(g, "w") as f:
        f.create_group("Geometry/Pipe Networks/Net")

    def failing(path, **kwargs):
        with h5py.File(path, "r+") as f:  # wrote outputs, then reported failure
            f["Geometry/Pipe Networks/Net"].attrs["Version"] = np.bytes_("1.0.19")
        # The real return shape of RasProcess.compute_geometry(): a dict.
        return {"return_code": 1, "stdout": "", "stderr": "mesh build failed", "success": False}

    monkeypatch.setattr(RasProcess, "compute_geometry", staticmethod(failing))
    with pytest.raises(RustPreprocessError, match="reported failure.*mesh build failed"):
        rp._native_pipe_rebuild(g, ["Net"], 1, object(), "7.0.2")


def test_successful_native_pipe_rebuild_dict_is_accepted(tmp_path, monkeypatch):
    from ras_commander.RasProcess import RasProcess

    g = tmp_path / "Model.g01.hdf"
    with h5py.File(g, "w") as f:
        f.create_group("Geometry/Pipe Networks/Net")

    def ok(path, **kwargs):
        with h5py.File(path, "r+") as f:
            f["Geometry/Pipe Networks/Net"].attrs["Version"] = np.bytes_("1.0.19")
        return {"return_code": 0, "stdout": "", "stderr": "", "success": True}

    monkeypatch.setattr(RasProcess, "compute_geometry", staticmethod(ok))
    rp._native_pipe_rebuild(g, ["Net"], 1, object(), "7.0.2")


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows-only")
def test_harness_containment_uses_canonical_paths(tmp_path, monkeypatch):
    """Review (CodeRabbit): a drive-preserving alias of the source is still inside it.

    A junction stands in for a mapped drive: ``_resolve_project`` resolves the
    project to its canonical path while ``safe_resolve`` keeps the alias spelling.
    """
    from ras_commander.RasUtils import RasUtils

    real = tmp_path / "real"
    project = real / "project"
    project.mkdir(parents=True)
    (project / "P.prj").write_text("Proj Title=P\n", encoding="utf-8")
    alias = tmp_path / "alias"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(real)], capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip(f"cannot create a junction: {made.stderr.strip()}")
    monkeypatch.setattr(RasUtils, "safe_resolve", staticmethod(lambda path: Path(path).absolute()))
    monkeypatch.setattr(rp, "resolve_engine", lambda *a, **k: rp.RustEngineInfo(
        path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="t"))
    monkeypatch.setattr(rp.shutil, "copytree", lambda *a, **k: pytest.fail("staged a copy inside the source"))
    try:
        with pytest.raises(ValueError, match="outside the source project"):
            rp.validate_rust_equivalence(project, "01", work_dir=alias / "project" / "work",
                                         hecras_version="7.0.2")
        assert not (project / "work").exists()
    finally:
        os.rmdir(alias)


# --- Carried Stage 2 rows do not decide the verdict (CodeRabbit) -------------------


def test_carried_stage2_row_is_coverage_not_a_failure():
    carried = rp.RustDatasetComparison(area="A", dataset="Infiltration/Properties", category="product",
                                       status="different", passed=False)
    written = rp.RustDatasetComparison(area="A", dataset="Infiltration/Curve Number", category="product",
                                       status="bitwise", passed=True)
    cov = rp._stage2_coverage([carried, written], {"A": {"Infiltration/Curve Number"}})
    assert carried.category == "carried" and carried.status == "not_compared" and carried.passed is True
    assert cov["A"]["not_compared"] == ["Infiltration/Properties"]
    assert cov["A"]["compared"] == ["Infiltration/Curve Number"]


# --- Round 3 (CodeRabbit) -----------------------------------------------------------


def test_packed_layout_must_cover_all_values_rows():
    """Info=[[0, 1]] on both sides: an extra Rust Values row is a difference, not bitwise."""
    info = np.array([[0, 1]])
    native = np.array([[10.0]], np.float32)
    rust = np.array([[10.0], [99.0]], np.float32)
    cmp = rp._compare_packed("A", "Faces Perimeter Values", "input", info, native, info, rust, None, {}, 20)
    assert cmp.passed is False and cmp.status == "different"
    assert any("does not cover" in label for label in cmp.labels)
    # A properly packed count change stays on the per-owner path.
    ok = rp._compare_packed("A", "Faces Perimeter Values", "input", np.array([[0, 1]]), native,
                            np.array([[0, 2]]), rust, None, {}, 20)
    assert ok.ids_different == [0] and not any("does not cover" in label for label in ok.labels)


def test_write_bundle_rejects_datasets_of_undeclared_areas(geom, tmp_path):
    bundle = _bundle_from(geom, tmp_path / "b")
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["areas"] = []  # the dataset entries still name "Perimeter 1"
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="undeclared 2D areas"):
        rp.write_bundle(geom, bundle)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))


def test_write_bundle_deadline_before_and_during_the_write(geom, tmp_path, monkeypatch):
    import time as _time

    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="before the write-back"):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b1"), deadline=_time.perf_counter() - 1)
    assert _sha(geom) == before
    real_hashes = rp._dataset_hashes
    calls = []

    def slow(path):
        calls.append(path)
        if len(calls) == 2:  # the post-write hash: the budget runs out here
            _time.sleep(0.6)
        return real_hashes(path)

    monkeypatch.setattr(rp, "_dataset_hashes", slow)
    with pytest.raises(RustPreprocessError, match="geometry HDF was restored"):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b2"), deadline=_time.perf_counter() + 0.4)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))


def test_compute_budget_includes_the_geometry_checks(geom, tmp_path, monkeypatch):
    """Review (CodeRabbit): time spent in the checks comes out of the engine's timeout."""
    import time as _time

    real_pre = rp.geometry_preconditions

    def slow_preconditions(path):
        _time.sleep(1.0)
        return real_pre(path)

    seen = []

    def run_engine(engine, geom_hdf, *, out_bundle, options, compare=False, timeout=None):
        seen.append(timeout)
        _bundle_from(Path(geom_hdf), Path(out_bundle))
        return {"areas": [], "components": []}, ["ras-preprocess", "all", str(geom_hdf)]

    monkeypatch.setattr(rp, "geometry_preconditions", slow_preconditions)
    monkeypatch.setattr(rp, "run_engine", run_engine)
    info = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="t")
    rp.compute_rust_experimental(geom, out_path=tmp_path / "out" / geom.name, engine_exe=info, timeout=30.0)
    assert seen and seen[0] <= 29.0


# --- Round 4 (CodeRabbit) -----------------------------------------------------------


class _Clock:
    """A controllable perf_counter for rp; every other time function is the real one."""

    def __init__(self):
        import time as _time

        self._time = _time
        self.now = 0.0

    def perf_counter(self):
        return self.now

    def __getattr__(self, name):
        return getattr(self._time, name)


def test_negative_packed_counts_fall_back_to_whole_array_comparison():
    info = np.array([[0, 2], [2, -1], [1, 1]])
    values = np.array([[1.0], [2.0]], np.float32)
    assert not rp._contiguous(info) and not rp._covers(info, values)
    assert not rp._covers(np.array([[-1, 1], [0, 1]]), values)
    cmp = rp._compare_packed("A", "Faces Area Elevation Values", "product", info, values, info,
                             values.copy(), None, {}, 20)
    assert cmp.passed is True and any("does not cover" in label for label in cmp.labels)
    assert rp._differing_owners("Faces Profile Info", {"Faces Profile Info": info},
                                {"Faces Profile Info": info}) is None


def test_write_bundle_overrun_during_the_final_hash_rolls_back(geom, tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(rp, "time", clock)
    real_sha = rp._sha256
    calls = []

    def sha(path):
        calls.append(path)
        if len(calls) == 2:  # the post-write hash runs past the deadline
            clock.now = 10.0
        return real_sha(path)

    monkeypatch.setattr(rp, "_sha256", sha)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="geometry HDF was restored"):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"), deadline=5.0)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))


def test_component_write_back_overrun_restores_the_target(geom, tmp_path, monkeypatch):
    """The staged 1D path: an overrun while replacing the target restores it."""
    scripts = tmp_path / "scripts" / "xs_tables"
    scripts.mkdir(parents=True)
    (scripts / "write_back.py").write_text(
        "import json, shutil, sys\n"
        "staged, bundle, written = sys.argv[1:4]\n"
        "shutil.copy2(staged, written)\n"
        "import h5py\n"
        "h5py.File(written, 'r+').attrs['ras-commander test sentinel'] = 1\n"
        "json.dump({'datasets_written': [], 'connectivity_groups_replaced': []},"
        " open(sys.argv[sys.argv.index('--receipt') + 1], 'w'))\n", encoding="utf-8")
    monkeypatch.setenv(rp.ENGINE_SCRIPTS_ENV_VAR, str(tmp_path / "scripts"))
    bundle = tmp_path / "bundle"
    (bundle / "1d").mkdir(parents=True)
    (bundle / "manifest.json").write_text(json.dumps({"areas": [], "datasets": [],
                                                      "one_d": {"bundle": "1d"}}), encoding="utf-8")
    clock = _Clock()
    monkeypatch.setattr(rp, "time", clock)
    real_replace = rp.os.replace

    def replace(src, dst):
        real_replace(src, dst)
        if Path(dst) == geom:  # the target was replaced, then the budget ran out
            clock.now = 10.0

    monkeypatch.setattr(rp.os, "replace", replace)
    info = rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="t")
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="restored from its backup"):
        rp._write_component_bundle(geom, bundle, info, timeout=5.0)
    monkeypatch.undo()
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))



def test_v1_values_branch_rejects_negative_counts():
    """Review (CodeRabbit): the Values branch of _differing_owners must not reach np.repeat."""
    info = np.array([[0, 2], [2, -1], [1, 1]])
    values = np.array([[1.0], [2.0]], np.float32)
    native = {"Faces Profile Info": info, "Faces Profile Values": values}
    rust = {"Faces Profile Info": info.copy(), "Faces Profile Values": values.copy()}
    assert rp._differing_owners("Faces Profile Values", native, rust) is None


def test_write_bundle_overrun_during_the_backup_copy_changes_nothing(geom, tmp_path, monkeypatch):
    """Review (CodeRabbit): the deadline is checked after the backup copy, before any change."""
    clock = _Clock()
    monkeypatch.setattr(rp, "time", clock)
    real_copy2 = rp.shutil.copy2

    def copy2(src, dst, *args, **kwargs):
        out = real_copy2(src, dst, *args, **kwargs)
        if str(dst).endswith(".pre-rust.bak"):
            clock.now = 10.0  # the backup copy ran past the deadline
        return out

    monkeypatch.setattr(rp.shutil, "copy2", copy2)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="while backing up the geometry HDF; it was not changed"):
        rp.write_bundle(geom, _bundle_from(geom, tmp_path / "b"), deadline=5.0)
    monkeypatch.undo()
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))



# --- Round 5 (CodeRabbit) -----------------------------------------------------------


def _component_bundle(tmp_path, monkeypatch):
    """A staged 1D write-back whose fake writer changes the file's bytes."""
    scripts = tmp_path / "scripts" / "xs_tables"
    scripts.mkdir(parents=True)
    (scripts / "write_back.py").write_text(
        "import json, shutil, sys\n"
        "import h5py\n"
        "staged, bundle, written = sys.argv[1:4]\n"
        "shutil.copy2(staged, written)\n"
        "h5py.File(written, 'r+').attrs['ras-commander test sentinel'] = 1\n"
        "json.dump({'datasets_written': [], 'connectivity_groups_replaced': []},"
        " open(sys.argv[sys.argv.index('--receipt') + 1], 'w'))\n", encoding="utf-8")
    monkeypatch.setenv(rp.ENGINE_SCRIPTS_ENV_VAR, str(tmp_path / "scripts"))
    bundle = tmp_path / "bundle"
    (bundle / "1d").mkdir(parents=True)
    (bundle / "manifest.json").write_text(json.dumps({"areas": [], "datasets": [],
                                                      "one_d": {"bundle": "1d"}}), encoding="utf-8")
    return bundle, rp.RustEngineInfo(path=tmp_path / "e.exe", version="ras-preprocess 0", sha256="0", source="t")


def test_scratch_cleanup_failure_after_replacement_restores_the_target(geom, tmp_path, monkeypatch):
    """Review (CodeRabbit): cleanup of the scratch folder is inside the transaction."""
    bundle, info = _component_bundle(tmp_path, monkeypatch)
    real = rp.tempfile.TemporaryDirectory

    class FailingCleanup(real):
        def __exit__(self, *exc):
            super().__exit__(*exc)
            raise PermissionError("scratch file still open")

    monkeypatch.setattr(rp.tempfile, "TemporaryDirectory", FailingCleanup)
    before = _sha(geom)
    with pytest.raises(PermissionError, match="scratch file still open"):
        rp._write_component_bundle(geom, bundle, info, timeout=60.0)
    monkeypatch.undo()
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))


def test_write_bundle_rejects_a_packed_layout_that_does_not_cover_its_values(geom, tmp_path):
    """Review (CodeRabbit): a replaced Info table must still cover the stored Values rows."""
    with h5py.File(geom, "r") as f:
        g = f[f"{rp.AREAS}/{AREA}"]
        info = g["Faces Perimeter Info"][()].copy()
        attrs = {k: (int(np.asarray(g.attrs[k]).ravel()[0]) if np.asarray(g.attrs[k]).dtype.kind in "iu"
                     else float(np.asarray(g.attrs[k]).ravel()[0]))
                 for k in ("Manning's n", "Cell Volume Tolerance", "Face Area Elevation Tolerance") if k in g.attrs}
    info[0, 0] = 1  # offset 1: the first Values row is no longer owned
    bundle = tmp_path / "b"
    bundle.mkdir()
    info.astype(info.dtype.newbyteorder("<")).tofile(bundle / "info.bin")
    (bundle / "manifest.json").write_text(json.dumps({"mode": "native", "areas": [{"area": AREA, "attributes": attrs}],
        "datasets": [{"area": AREA, "dataset": "Faces Perimeter Info", "stage": 0,
                      "dtype": info.dtype.newbyteorder("<").str, "shape": list(info.shape), "file": "info.bin"}]}))
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="does not cover"):
        rp.write_bundle(geom, bundle)
    assert _sha(geom) == before


def test_object_backed_attributes_compare_by_value(tmp_path):
    """Review (CodeRabbit): variable-length string attributes are not compared by pointer."""
    def make(path):
        with h5py.File(path, "w") as f:
            f.attrs.create("names", ["alpha", "beta"], dtype=h5py.string_dtype())
            f.create_dataset("labels", data=np.array(["x", "y"], dtype=object), dtype=h5py.string_dtype())
    make(tmp_path / "a.hdf")
    make(tmp_path / "b.hdf")
    assert rp._attribute_snapshot(tmp_path / "a.hdf") == rp._attribute_snapshot(tmp_path / "b.hdf")
    assert rp._dataset_hashes(tmp_path / "a.hdf") == rp._dataset_hashes(tmp_path / "b.hdf")


def test_dtype_changes_are_differences_on_both_paths():
    a64 = np.array([[1.0, 2.0]], np.float64)
    a32 = a64.astype(np.float32)
    plain = rp._compare_plain("A", "FacePoints Coordinate", "input", a64, a32, None, {}, 20)
    assert plain.passed is False and plain.status == "different"
    info = np.array([[0, 1]])
    packed = rp._compare_packed("A", "Faces Perimeter Values", "input", info, a64, info, a32, None, {}, 20)
    assert packed.passed is False


def test_v1_info_exemption_requires_values_coverage():
    """Review (CodeRabbit): a count change on Info is only attributable when Values are covered."""
    values = np.array([[1.0], [2.0]], np.float32)
    native = {"Faces Profile Info": np.array([[0, 2]]), "Faces Profile Values": values}
    rust = {"Faces Profile Info": np.array([[0, 1]]), "Faces Profile Values": values.copy()}
    assert rp._differing_owners("Faces Profile Info", native, rust) is None
    covered = {"Faces Profile Info": np.array([[0, 1]]), "Faces Profile Values": values[:1]}
    assert rp._differing_owners("Faces Profile Info", native, covered).tolist() == [True]


def test_explicit_native_plan_must_use_the_requested_geometry(tmp_path):
    (tmp_path / "P.p02").write_text("Plan Title=Two\nGeom File=g02\n", encoding="utf-8")
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="P")
    with pytest.raises(RustPreprocessError, match="uses g02, not g01"):
        rp._plan_for_geom(ras_obj, "01", "02")
    assert rp._plan_for_geom(ras_obj, "02", "2") == "02"


def test_carried_stage2_values_are_restored_in_the_kept_rust_hdf(tmp_path):
    path = f"{rp.AREAS}/A/Infiltration/Properties"
    with h5py.File(tmp_path / "staged.hdf", "w") as f:
        f[path] = np.arange(4, dtype=np.float32)
        f[f"{rp.AREAS}/A/Infiltration/Curve Number"] = np.ones(4, np.float32)
    with h5py.File(tmp_path / "rust.hdf", "w") as f:
        f[path] = np.full(4, np.nan, np.float32)  # isolated, not written by the engine
        f[f"{rp.AREAS}/A/Infiltration/Curve Number"] = np.full(4, np.nan, np.float32)  # compared, failed
    coverage = {"A": {"not_compared": ["Infiltration/Properties"], "compared": ["Infiltration/Curve Number"]}}
    assert rp._restore_carried(tmp_path / "rust.hdf", tmp_path / "staged.hdf", coverage) == ["A/Infiltration/Properties"]
    with h5py.File(tmp_path / "rust.hdf", "r") as f:
        assert f[path][()].tolist() == [0.0, 1.0, 2.0, 3.0]
        assert np.isnan(f[f"{rp.AREAS}/A/Infiltration/Curve Number"][()]).all()
