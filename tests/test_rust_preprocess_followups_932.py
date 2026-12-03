"""Regression tests for the deferred Rust preprocessing items of issue #932.

1. Geometry-scoped advisory exclusion, held by the Rust route from its in-use
   check through write-back and honoured by every launch route.
2. A run rejected by the post-run Rust check cannot satisfy a later
   ``skip_existing`` resume with ``preprocess_engine="rust"``.
3. The pre-attempt geometry backup is kept until the run proves the Rust
   tables were used, and reported otherwise.
4. The Rust write target and harness selectors come from ``geom_df``.
5. ``clear_geompre`` / ``clear_messages`` on the Rust route.
6. Equivalence harness: V-1 attribution needs both ``Values`` tables and equal
   dtypes; product ``Values`` missing from both sides are reported; HDF5
   references are compared by target and region; the exact deadline is spent.

Launchers and engines are doubles; nothing here runs HEC-RAS.
"""

# ruff: noqa: F811  (pytest fixtures imported from test_preprocess_engine_hook)
from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pandas as pd
import psutil
import pytest

from ras_commander import RasCmdr
from ras_commander import _geometry_exclusion as ge
from ras_commander.geom import GeomPreprocessor
from ras_commander.geom import _preprocess_engine as pe
from ras_commander.geom import _rust_preprocess as rp
from ras_commander.geom._rust_preprocess import RustPreprocessError, RustPreprocessRefusedError

# Fixtures shared with the engine-hook tests (pytest collects imported fixtures).
from test_preprocess_engine_hook import (  # noqa: F401
    _geom_df,
    _rust_selection,
    _sha,
    chippewa_hdf,
    fake_engine,
    geom,
    ras_702,
    simulated_tcu,
    stub_project,
)


def _foreign_live_lock(folder: Path, name: str = "TestProject", geometry: str = "01", **overrides) -> Path:
    """A lock held by a live process other than this one (the test runner's parent)."""
    parent = psutil.Process(os.getppid())
    record = {"schema": 1, "token": "foreign", "owner": "OtherCaller", "purpose": "Rust write",
              "geometry": f"g{geometry}", "host": socket.gethostname(), "pid": parent.pid,
              "create_time": parent.create_time(), "acquired_utc": "2026-12-03T00:00:00+00:00"}
    record.update(overrides)
    path = ge.geometry_lock_path(folder, name, geometry)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 1. exclusion


def test_exclusion_is_exclusive_reentrant_and_released(tmp_path):
    lock = ge.geometry_lock_path(tmp_path, "P", "1")
    assert lock.name == "P.g01.ras-commander-lock"
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="outer") as outer:
        assert outer.held and lock.is_file()
        holder = json.loads(lock.read_text(encoding="utf-8"))
        assert holder["pid"] == os.getpid() and holder["host"] == socket.gethostname()
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="inner"):
            ge.check_geometry_not_excluded(tmp_path, "P", "01")  # this thread holds it
        assert lock.is_file()  # the inner release keeps the outer hold
    assert not lock.exists()


def test_live_foreign_owner_blocks_acquire_and_check(tmp_path):
    lock = _foreign_live_lock(tmp_path, "P")
    with pytest.raises(ge.GeometryExclusionHeldError) as info:
        ge.GeometryExclusion(tmp_path, "P", "01", owner="me", wait=0).acquire()
    assert str(lock) in str(info.value) and "OtherCaller" in str(info.value)
    assert info.value.holder["token"] == "foreign"
    with pytest.raises(ge.GeometryExclusionHeldError):
        ge.check_geometry_not_excluded(tmp_path, "P", "01")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "foreign"


def test_owner_that_exited_is_taken_over(tmp_path):
    # Same PID, different creation time: the recorded owner is gone.
    lock = _foreign_live_lock(tmp_path, "P", create_time=1.0)
    ge.check_geometry_not_excluded(tmp_path, "P", "01")  # stale: not honoured
    exclusion = ge.GeometryExclusion(tmp_path, "P", "01", owner="me").acquire()
    try:
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
        assert exclusion.reclaimed and "another process" in exclusion.reclaimed[0]["reason"]
    finally:
        exclusion.release()
    assert not lock.exists()


def test_lock_from_another_host_is_honoured(tmp_path):
    _foreign_live_lock(tmp_path, "P", host="some-other-host", pid=1, create_time=1.0)
    with pytest.raises(ge.GeometryExclusionHeldError, match="some-other-host"):
        ge.GeometryExclusion(tmp_path, "P", "01", owner="me").acquire()


def test_unreadable_lock_is_stale_only_after_the_grace_period(tmp_path):
    lock = ge.geometry_lock_path(tmp_path, "P", "01")
    lock.write_bytes(b"{partial")
    with pytest.raises(ge.GeometryExclusionHeldError, match="unreadable"):
        ge.GeometryExclusion(tmp_path, "P", "01", owner="me").acquire()
    old = time.time() - ge.UNREADABLE_LOCK_GRACE_SECONDS - 5
    os.utime(lock, (old, old))
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="me") as exclusion:
        assert exclusion.reclaimed
    assert not lock.exists()


def test_another_thread_of_this_process_must_wait(tmp_path):
    held, done = threading.Event(), threading.Event()

    def other():
        with ge.GeometryExclusion(tmp_path, "P", "01", owner="thread"):
            held.set()
            done.wait(5)

    t = threading.Thread(target=other)
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(ge.GeometryExclusionHeldError):
            ge.GeometryExclusion(tmp_path, "P", "01", owner="main", wait=0.3).acquire()
        with pytest.raises(ge.GeometryExclusionHeldError):
            ge.check_geometry_not_excluded(tmp_path, "P", "01")
    finally:
        done.set()
        t.join(5)
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="main", wait=1):
        pass


def test_waiter_acquires_once_the_owner_releases(tmp_path):
    first = ge.GeometryExclusion(tmp_path, "P", "01", owner="first")
    acquired = {}

    def other():
        first.acquire()
        time.sleep(0.4)
        first.release()

    t = threading.Thread(target=other)
    t.start()
    time.sleep(0.1)
    with ge.GeometryExclusion(tmp_path, "P", "01", owner="second", wait=5) as second:
        acquired["ok"] = second.held
    t.join(5)
    assert acquired["ok"]


def test_compute_plan_native_launch_honours_a_held_exclusion(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    lock = _foreign_live_lock(tmp_path)
    monkeypatch.setattr(ge, "LAUNCH_GATE_WAIT_SECONDS", 0.0)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False)
    details = result.execution_details
    assert not result.success and not calls["ran"]
    assert details["failure_stage"] == "geometry_exclusion"
    assert str(lock) in details["failure_detail"]
    assert lock.is_file()  # never removed: its owner is alive


def test_compute_plan_native_launch_releases_the_exclusion(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False)
    assert result.success and calls["ran"]
    assert not ge.geometry_lock_path(tmp_path, "TestProject", "01").exists()
    assert "geometry_exclusion" not in result.execution_details


def test_compute_plan_rust_holds_the_exclusion_from_check_through_write(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    lock = ge.geometry_lock_path(tmp_path, "TestProject", "01")
    seen = []
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: seen.append(("inventory", lock.is_file()))
        or SimpleNamespace(complete=True, matched=[])))
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")

    def fake_select(*args, **kwargs):
        seen.append(("write", lock.is_file()))
        assert kwargs["keep_backup"] is True
        return sel

    monkeypatch.setattr(pe, "select_and_run_rust", fake_select)
    RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                         preprocess_engine="rust")
    assert ("inventory", True) in seen and ("write", True) in seen
    assert calls["ran"] and not lock.exists()


def test_compute_plan_rust_refuses_while_another_owner_holds_the_geometry(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    _foreign_live_lock(tmp_path)
    monkeypatch.setattr(ge, "LAUNCH_GATE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust wrote a held geometry"))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert not result.success and not calls["ran"]
    assert details["failure_stage"] == "rust_preprocess"
    assert details["failure_type"] == "GeometryExclusionHeldError"


def test_run_geometry_preprocessor_rust_holds_the_exclusion(stub_project, geom, fake_engine, monkeypatch):
    ras_obj, _native = stub_project
    lock = ge.geometry_lock_path(geom.parent, "Hook", "01")
    real = pe.select_and_run_rust
    held = []

    def spy(*args, **kwargs):
        held.append(lock.is_file())
        return real(*args, **kwargs)

    monkeypatch.setattr(pe, "select_and_run_rust", spy)
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine)
    assert result.success and held == [True] and not lock.exists()


def test_run_geometry_preprocessor_rust_fails_on_a_held_geometry(stub_project, geom, fake_engine, monkeypatch):
    ras_obj, native = stub_project
    _foreign_live_lock(geom.parent, "Hook")
    monkeypatch.setattr(ge, "LAUNCH_GATE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(GeomPreprocessor, "_run_rust_route", GeomPreprocessor._run_rust_route)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust wrote a held geometry"))
    before = _sha(geom)
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine, max_wait=1)
    assert not result.success and "OtherCaller" in result.error and not native
    assert _sha(geom) == before


def test_remote_dispatch_refuses_a_held_geometry(monkeypatch, tmp_path):
    from ras_commander.remote import Execution

    _foreign_live_lock(tmp_path)
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="TestProject")
    monkeypatch.setattr(GeomPreprocessor, "_resolve_plan_path", staticmethod(lambda p, r: tmp_path / "TestProject.p01"))
    monkeypatch.setattr(GeomPreprocessor, "_resolve_geometry_number", staticmethod(lambda path, p, r: "01"))
    with pytest.raises(ge.GeometryExclusionHeldError, match="remote execution of plan 01"):
        Execution._check_source_geometry_exclusion("01", ras_obj)
    worker = SimpleNamespace(worker_id="w", worker_type="psexec")
    import importlib

    psexec = importlib.import_module("ras_commander.remote.PsexecWorker")
    monkeypatch.setattr(psexec, "execute_psexec_plan", lambda **k: pytest.fail("staged a held geometry"))
    result = Execution._execute_single_plan(worker, "01", ras_obj, 1, False, False, False, 1)
    assert not result.success and "OtherCaller" in result.error_message


# ------------------------------------------- 2 + 3. resume record and backup


def _write_result(tmp_path: Path, payload: bytes = b"complete plan hdf") -> Path:
    result = tmp_path / "TestProject.p01.hdf"
    result.write_bytes(payload)
    return result


def test_rust_resume_rejects_only_a_bound_failed_check(tmp_path, monkeypatch):
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="TestProject")
    result = _write_result(tmp_path)
    monkeypatch.setattr(RasCmdr, "_plan_result_path", staticmethod(lambda p, r, fmt: result))
    record = tmp_path / ("TestProject.p01.hdf" + RasCmdr.RUST_CHECK_SUFFIX)

    # No record: eligible (results from before the record existed, native runs).
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    assert RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=False) == record
    stored = json.loads(record.read_text(encoding="utf-8"))
    assert stored["rust_tables_used"] is False and stored["size"] == result.stat().st_size
    assert not RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")
    # Only a "rust" resume is restricted.
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "native", "hdf")
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "auto", "hdf")

    # A result rewritten after the record no longer matches it: eligible.
    _write_result(tmp_path, b"a later native run")
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    # A passing record keeps the result eligible.
    RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=True)
    assert RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")

    # An unreadable record never lets a resume skip.
    record.write_text("{broken", encoding="utf-8")
    assert not RasCmdr._rust_resume_eligible("01", ras_obj, "rust", "hdf")


@pytest.mark.parametrize("engine, reruns", [("rust", True), ("native", False)])
def test_skip_existing_rust_resume_reruns_a_rejected_result(monkeypatch, tmp_path, simulated_tcu,
                                                            engine, reruns):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    result_path = _write_result(tmp_path)
    monkeypatch.setattr(RasCmdr, "_plan_result_path", staticmethod(lambda p, r, fmt: result_path))
    monkeypatch.setattr(RasCmdr, "_verify_result", staticmethod(lambda *a, **k: True))
    RasCmdr._record_rust_check("01", ras_obj, "hdf", rust_tables_used=False)
    monkeypatch.setattr(pe, "select_and_run_rust",
                        lambda *a, **k: _rust_selection(tmp_path / "TestProject.g01.hdf"))
    RasCmdr.compute_plan("01", ras_object=ras_obj, skip_existing=True, dialog_watchdog=False,
                         preprocess_engine=engine)
    assert calls["ran"] is reruns


def test_rejected_run_keeps_the_backup_and_records_the_check(monkeypatch, tmp_path, simulated_tcu):
    from ras_commander.hdf import HdfResultsPlan
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    backup = tmp_path / "TestProject.g01.hdf.abc123.pre-rust.bak"
    backup.write_bytes(b"pre-attempt geometry")
    sel.geometry_backup = str(backup)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    monkeypatch.setattr(RasCmdr, "_fresh_compute_messages", staticmethod(
        lambda *a, **k: "Geometric Preprocessor\nFinished Processing Geometry"))
    monkeypatch.setattr(HdfResultsPlan, "get_compute_messages", staticmethod(lambda *a, **k: ""))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert calls["ran"] and not result.success
    assert details["failure_stage"] == "rust_preprocess_tables_recomputed"
    assert backup.is_file() and str(backup) in details["failure_detail"]
    assert details["preprocess_engine"]["geometry_backup"] == str(backup)
    records = list(tmp_path.glob("*" + RasCmdr.RUST_CHECK_SUFFIX))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["rust_tables_used"] is False


def test_verified_run_discards_the_backup(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    backup = tmp_path / "TestProject.g01.hdf.abc123.pre-rust.bak"
    backup.write_bytes(b"pre-attempt geometry")
    sel.geometry_backup = str(backup)
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    assert result.success, result.execution_details
    assert not backup.exists()
    assert result.execution_details["preprocess_engine"]["geometry_backup"] is None
    records = list(tmp_path.glob("*" + RasCmdr.RUST_CHECK_SUFFIX))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["rust_tables_used"] is True


def test_selector_keeps_the_backup_only_when_asked(geom, ras_702, fake_engine):
    before = geom.read_bytes()
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                                 keep_backup=True)
    backup = Path(sel.geometry_backup)
    assert backup.is_file() and backup.read_bytes() == before
    assert sel.to_dict()["geometry_backup"] == str(backup)
    pe.discard_geometry_backup(sel)
    assert not backup.exists() and sel.geometry_backup is None
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert sel.geometry_backup is None and not list(geom.parent.glob("*.pre-rust.bak"))


# ------------------------------------------------------ 4. geometry metadata


def test_write_target_comes_from_geom_df(ras_702, geom):
    assert pe.rust_geometry_hdf(ras_702, "1") == geom
    pe._check_geometry_metadata(ras_702, "01", geom)


@pytest.mark.parametrize("case", ["unlisted", "duplicated", "hdf-path", "text-name", "target", "no-geom-df"])
def test_geometry_metadata_mismatch_is_refused(ras_702, geom, fake_engine, case):
    df = _geom_df(geom.parent, "Hook")
    target = geom
    if case == "unlisted":
        df = _geom_df(geom.parent, "Hook", ("02",))
    elif case == "duplicated":
        df = pd.concat([df, df])
    elif case == "hdf-path":
        df.loc[0, "hdf_path"] = str(geom.parent / "Other.g01.hdf")
    elif case == "text-name":
        df.loc[0, "full_path"] = str(geom.parent / "Hook.g02")
    elif case == "target":
        target = geom.parent / "Copy.g01.hdf"
        target.write_bytes(geom.read_bytes())
    ras_702.geom_df = None if case == "no-geom-df" else df
    before = _sha(target)
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", target, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-metadata-mismatch"
    sel = pe.select_and_run_rust("01", "01", target, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and "geometry-metadata-mismatch" in sel.fallback_reason
    assert _sha(target) == before


def test_harness_geometry_selector_uses_geom_df(tmp_path):
    ras_obj = SimpleNamespace(project_folder=tmp_path, project_name="Proj",
                              geom_df=_geom_df(tmp_path, "Proj", ("01", "03")))
    assert rp._resolve_geom(ras_obj, 3) == ("03", tmp_path / "Proj.g03")
    assert rp._resolve_geom(ras_obj, "g01") == ("01", tmp_path / "Proj.g01")
    assert rp._resolve_geom(ras_obj, tmp_path / "Proj.g03.hdf") == ("03", tmp_path / "Proj.g03")
    with pytest.raises(ValueError, match="does not list g02"):
        rp._resolve_geom(ras_obj, "02")
    with pytest.raises(ValueError, match="does not match"):
        rp._resolve_geom(ras_obj, "Other.g01")


# ------------------------------------------------------- 5. cleanup options


def test_clear_geompre_is_a_native_request(stub_project, fake_engine, monkeypatch):
    ras_obj, native = stub_project
    with pytest.raises(ValueError, match="clear_geompre"):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                   rust_engine_path=fake_engine, clear_geompre=True)
    assert not native
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran"))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto",
                                                        rust_engine_path=fake_engine, clear_geompre=True)
    assert result.success and native == ["01"]
    assert "clear_geompre" in result.preprocess_engine["fallback_reason"]
    assert ras_obj.native_kwargs["clear_geompre"] is True


@pytest.mark.parametrize("clear_messages", [True, False])
def test_rust_route_honours_clear_messages(stub_project, fake_engine, monkeypatch, clear_messages):
    ras_obj, _native = stub_project
    cleared = []
    monkeypatch.setattr(GeomPreprocessor, "_wait_for_previous_native_exit", staticmethod(
        lambda prj, plan, tmp, *, paths_to_clear, timeout_seconds: cleared.extend(paths_to_clear)))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine,
                                                        clear_messages=clear_messages)
    assert result.success
    names = {Path(p).name for p in cleared}
    if clear_messages:
        assert {"Hook.p01.computeMsgs.txt", "Hook.bco01", "Hook.p01.data_errors.txt"} <= names
    else:
        assert not names


# ------------------------------------------------- 6. harness and selector


def _packed(counts):
    counts = np.asarray(counts, np.int32)
    starts = np.concatenate([[0], np.cumsum(counts)[:-1]]).astype(np.int32)
    return np.stack([starts, counts], axis=1)


def test_info_change_needs_both_values_tables():
    native = {"Faces Profile Info": _packed([2, 2])}
    rust = {"Faces Profile Info": _packed([2, 3])}
    assert rp._differing_owners("Faces Profile Info", native, rust) is None
    native["Faces Profile Values"] = np.zeros((4, 2), np.float32)
    rust["Faces Profile Values"] = np.zeros((5, 2), np.float32)
    assert rp._differing_owners("Faces Profile Info", native, rust).tolist() == [False, True]


def test_dtype_change_is_never_attributed_to_an_owner():
    native = {"Faces Minimum Elevation": np.array([1.0, 2.0], np.float32)}
    rust = {"Faces Minimum Elevation": np.array([1.0, 2.0], np.float64)}
    assert rp._differing_owners("Faces Minimum Elevation", native, rust) is None
    info = _packed([2, 2])
    native = {"Faces Profile Info": info, "Faces Profile Values": np.zeros((4, 2), np.float32)}
    rust = {"Faces Profile Info": info, "Faces Profile Values": np.zeros((4, 2), np.float64)}
    assert rp._differing_owners("Faces Profile Values", native, rust) is None
    assert rp._differing_owners("Faces Profile Info", native, rust) is None


def test_v1_classification_keeps_a_dtype_change_a_mismatch():
    faces = np.array([[0, 1], [1, 2]], np.int32)
    native = {"Faces FacePoint Indexes": faces,
              "Faces Profile Info": _packed([2, 2]), "Faces Profile Values": np.zeros((4, 2), np.float32),
              "Faces Minimum Elevation": np.array([1.0, 2.0], np.float32)}
    rust = dict(native, **{"Faces Profile Values": np.ones((4, 2), np.float32),
                           "Faces Minimum Elevation": np.array([1.0, 2.0], np.float64)})
    comparison = rp.RustDatasetComparison(area="A", dataset="Faces Minimum Elevation", category="product",
                                          status="different", passed=False)
    entries = rp.classify_v1_differences("A", native, rust, [comparison], lambda ids: np.ones(len(ids), bool),
                                         {"id": rp.V1_NOTICE_ID})
    assert not entries and comparison.passed is False and comparison.status == "different"
    assert any("not classifiable" in label for label in comparison.labels)


def test_product_values_missing_from_both_sides_is_reported():
    info = _packed([1, 1])
    comparisons = rp.compare_area_arrays("A", {"Faces Profile Info": info}, {"Faces Profile Info": info})
    by_name = {c.dataset: c for c in comparisons}
    assert by_name["Faces Profile Values"].status == "missing_both"
    assert by_name["Faces Profile Values"].passed is False
    explicit = rp.compare_area_arrays("A", {}, {}, datasets=["Cells Minimum Elevation"])
    assert explicit[0].status == "missing_both" and not explicit[0].passed


def test_references_are_compared_by_target_and_region(tmp_path):
    path = tmp_path / "refs.h5"
    with h5py.File(path, "w") as f:
        x, y = f.create_dataset("x", data=np.arange(10)), f.create_dataset("y", data=np.arange(10))
        refs = f.create_dataset("refs", (2,), dtype=h5py.ref_dtype)
        refs[0], refs[1] = x.ref, x.ref
        other = f.create_dataset("other", (2,), dtype=h5py.ref_dtype)
        other[0], other[1] = x.ref, y.ref
        regions = f.create_dataset("regions", (2,), dtype=h5py.regionref_dtype)
        regions[0], regions[1] = x.regionref[1:3], x.regionref[2:4]
        f.attrs["target"] = y.ref
    with h5py.File(path, "r") as f:
        same = rp._value_bytes(f["refs"][()], f)
        assert same != rp._value_bytes(f["other"][()], f)
        assert b"/x" in same and b"/y" in rp._value_bytes(f["other"][()], f)
        first, second = (rp._value_bytes(r, f) for r in f["regions"][()])
        assert first != second and b"hyperslabs" in first
        assert b"/y" in rp._value_bytes(f.attrs["target"], f)
        with pytest.raises(TypeError, match="without the file"):
            rp._value_bytes(f["refs"][()])
    before = pe._hash_datasets(path, ["refs"])
    with h5py.File(path, "r+") as f:
        f["refs"][1] = f["y"].ref  # same repr() family, different target
    assert pe._hash_datasets(path, ["refs"]) != before


def test_exact_deadline_is_spent(geom, ras_702, fake_engine, monkeypatch):
    """Review (CodeRabbit): elapsed == timeout counts as expired, as remaining() does."""
    import time as _time

    class Clock:
        now = 0.0

        def perf_counter(self):
            return self.now

        def __getattr__(self, name):
            return getattr(_time, name)

    clock = Clock()
    monkeypatch.setattr(pe, "time", clock)
    real = pe._hash_group_attributes

    def exactly_at_deadline(path, names):
        clock.now = 60.0
        return real(path, names)

    monkeypatch.setattr(pe, "_hash_group_attributes", exactly_at_deadline)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="ran out while verifying"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                               timeout=60.0)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))
