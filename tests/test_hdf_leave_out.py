"""Tests for HDF5 leave-out slimming and its independent check.

Builds small synthetic HEC-RAS-like HDF5 files with h5py and numpy only; no HEC-RAS
installation or external fixtures are needed.
"""

from __future__ import annotations

import ast
import ctypes
import errno
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pytest
from h5py import h5a, h5d, h5g, h5o, h5p, h5s, h5t, h5z

from ras_commander.hdf import _hdf_leave_out_check as checker
from ras_commander.hdf import _hdf_leave_out_engine as engine
from ras_commander.hdf.HdfSlim import HdfSlim, HdfSlimError


SERIES_ROOT = (
    "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/2D Flow Areas"
)
UNSTEADY_TS = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
TIME_PATH = f"{UNSTEADY_TS}/Time"
GEOM_2D = "Geometry/2D Flow Areas"

T = 12
CELLS = 20
FACES = 35


def _write_fixed_str_attr(
    loc: Any,
    name: bytes,
    text: bytes,
    *,
    strpad: int = h5t.STR_NULLTERM,
    cset: int = h5t.CSET_ASCII,
) -> None:
    raw = text + (b"\x00" if strpad == h5t.STR_NULLTERM else b"")
    tid = h5t.C_S1.copy()
    tid.set_size(len(raw))
    tid.set_strpad(strpad)
    tid.set_cset(cset)
    sid = h5s.create(h5s.SCALAR)
    aid = h5a.create(loc, name, tid, sid)
    aid.write(np.frombuffer(raw, dtype=np.uint8), mtype=tid)
    aid.close()


def _make_ras_hdf(
    path: Path,
    *,
    file_version: str | None = "HEC-RAS 6.6 September 2024",
    areas: tuple[str, ...] = ("Area A",),
    series_66: tuple[str, ...] = (
        "Face Shear Stress",
        "Cell Velocity - Velocity X",
        "Cell Velocity - Velocity Y",
        "Face Water Surface",
        "Cell Eddy Viscosity - Eddy Viscosity X",
        "Cell Eddy Viscosity - Eddy Viscosity Y",
        "Face Eddy Viscosity",
    ),
    include_depth: bool = False,
    include_alias_ts: bool = True,
    track_root_order: bool = False,
    userblock_size: int = 0,
    libver: str = "earliest",
    extra_setup: Any = None,
) -> Path:
    """Create a compact synthetic HDF5 reproducing HEC-RAS 2D result layout."""
    rng = np.random.default_rng(42)
    kwargs: dict[str, Any] = {"libver": libver}
    if userblock_size:
        kwargs["userblock_size"] = userblock_size
    if track_root_order:
        kwargs["track_order"] = True
    with h5py.File(path, "w", **kwargs) as h:
        if file_version is not None:
            _write_fixed_str_attr(
                h.id, b"File Version", file_version.encode("ascii"), strpad=h5t.STR_NULLTERM
            )
        _write_fixed_str_attr(
            h.id, b"File Type", b"HEC-RAS Results", strpad=h5t.STR_NULLTERM
        )
        _write_fixed_str_attr(
            h.id, b"Units System", b"US Customary", strpad=h5t.STR_NULLPAD
        )

        # Retained scalar value (321) to test scalar byte checks
        plan_grp = h.create_group("Plan Data")
        plan_grp.create_dataset("ScalarFlag", data=np.int32(321))

        g2d = h.create_group(GEOM_2D)
        for area in areas:
            ag = g2d.create_group(area)
            ag.create_dataset(
                "Cells Center Coordinate",
                data=rng.random((CELLS, 2)).astype("<f8"),
            )
            ag.create_dataset(
                "Faces FacePoint Indexes",
                data=rng.integers(0, 50, size=(FACES, 2), dtype="<i4"),
            )

        ts = h.create_group(UNSTEADY_TS)
        ts.create_dataset("Time", data=np.arange(T, dtype="<f8") / 24.0)
        s2d = ts.create_group("2D Flow Areas")

        cell_names = {
            "Depth",
            "Cell Velocity - Velocity X",
            "Cell Velocity - Velocity Y",
            "Cell Eddy Viscosity - Eddy Viscosity X",
            "Cell Eddy Viscosity - Eddy Viscosity Y",
        }

        for area in areas:
            s = s2d.create_group(area)
            ws = (100.0 + rng.random((T, CELLS))).astype("<f4")
            ws[1, 2] = np.nan
            d_ws = s.create_dataset(
                "Water Surface",
                data=ws,
                chunks=(4, CELLS),
                compression="gzip",
                compression_opts=4,
            )
            _write_fixed_str_attr(d_ws.id, b"Location", b"Cells", strpad=h5t.STR_NULLTERM)

            d_ff = s.create_dataset(
                "Face Flow",
                data=rng.normal(size=(T, FACES)).astype("<f4"),
                chunks=(4, FACES),
                compression="gzip",
                compression_opts=4,
            )
            _write_fixed_str_attr(d_ff.id, b"Location", b"Faces", strpad=h5t.STR_NULLTERM)

            s.create_dataset(
                "Cell Courant",
                data=rng.random((T, CELLS)).astype("<f4"),
                chunks=(4, CELLS),
                compression="gzip",
                compression_opts=4,
            )

            stored_names = {
                "Depth": b"Depth",
                "Face Shear Stress": b"Shear Stress",
                "Cell Velocity - Velocity X": b"Velocity X",
                "Cell Velocity - Velocity Y": b"Velocity Y",
                "Face Water Surface": b"Face Water Surface",
                "Cell Eddy Viscosity - Eddy Viscosity X": b"Eddy Viscosity X",
                "Cell Eddy Viscosity - Eddy Viscosity Y": b"Eddy Viscosity Y",
                "Face Eddy Viscosity": b"Eddy Viscosity",
            }
            is_v507 = bool(file_version and file_version.startswith("HEC-RAS 5.0.7"))

            to_add = list(series_66)
            if include_depth and "Depth" not in to_add:
                to_add.append("Depth")
            for name in to_add:
                cols = CELLS if name in cell_names else FACES
                ds = s.create_dataset(
                    name,
                    data=rng.normal(size=(T, cols)).astype("<f4"),
                    chunks=(4, cols),
                    compression="gzip",
                    compression_opts=4,
                )
                if not is_v507:
                    loc = b"Cells" if name in cell_names else b"Faces"
                    _write_fixed_str_attr(ds.id, b"Location", loc, strpad=h5t.STR_NULLTERM)
                    if name in stored_names:
                        _write_fixed_str_attr(ds.id, b"Name", stored_names[name], strpad=h5t.STR_NULLTERM)

            bc = s.create_group("Boundary Conditions")
            bc.create_dataset("BC_1", data=rng.random((T, 5)).astype("<f4"))

        if include_alias_ts:
            # HEC-RAS gives Unsteady Time Series a second root-level hard link
            h["Unsteady Time Series"] = ts

        if extra_setup is not None:
            extra_setup(h)

    if userblock_size:
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(b"CUSTOM-USER-BLOCK-HEADER" + b"\xab" * (userblock_size - 24))
    return path


# ---------------------------------------------------------------------------
# 1. Cases that broke the prototype
# ---------------------------------------------------------------------------


def test_listed_series_with_second_hard_link_outside_area_is_refused(tmp_path: Path) -> None:
    """Prototype bug: listed series with a second name outside its area made both vanish."""
    src = _make_ras_hdf(
        tmp_path / "src.hdf",
        extra_setup=lambda h: h.create_group("Archive").__setitem__(
            "Saved_FWS", h[f"{SERIES_ROOT}/Area A/Face Water Surface"]
        ),
    )
    out = tmp_path / "out.hdf"
    plan = engine.plan_leave_out(src)
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_SERIES_HARD_LINKED"

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_SERIES_HARD_LINKED"
    assert not out.exists()


def test_parent_group_with_two_names_containing_listed_series_succeeds(tmp_path: Path) -> None:
    """Prototype bug: parent group with two hard links caused KeyError on second unlink."""
    src = _make_ras_hdf(tmp_path / "src.hdf", include_alias_ts=True)
    out = tmp_path / "out.hdf"

    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert res["reason_code"] == "HDF_SLIM_VERIFIED"
    assert checker.check(src, out) == []

    with h5py.File(out, "r") as h:
        addr1 = h5o.get_info(h[UNSTEADY_TS].id).addr
        addr2 = h5o.get_info(h["Unsteady Time Series"].id).addr
        assert addr1 == addr2
        assert "Face Water Surface" not in h[f"{SERIES_ROOT}/Area A"]
        assert "Face Water Surface" not in h["Unsteady Time Series/2D Flow Areas/Area A"]
        assert "Water Surface" in h["Unsteady Time Series/2D Flow Areas/Area A"]


def test_non_table_name_removed_is_caught_by_check(tmp_path: Path) -> None:
    """Prototype bug: a name not in the table removed anyway must be caught."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    engine.leave_out(src, out, allow_unproven=True)
    assert checker.check(src, out) == []

    with h5py.File(out, "r+") as h:
        del h[f"{SERIES_ROOT}/Area A/Cell Courant"]

    findings = checker.check(src, out)
    assert findings
    assert any("Cell Courant" in f for f in findings)


def test_listed_name_under_unrelated_branch_stays_and_removal_caught(tmp_path: Path) -> None:
    """Prototype bug: a listed name under an unrelated branch was removed."""
    def _add_unrelated(h: h5py.File) -> None:
        arch = h.create_group("Archive")
        arch.create_dataset("Face Water Surface", data=np.ones((T, FACES), dtype="<f4"))
        other = h.create_group(
            "Results/Unsteady/Output/Output Blocks/Other Block/Unsteady Time Series/2D Flow Areas/Area A"
        )
        other.create_dataset("Face Water Surface", data=np.full((T, FACES), 7.0, dtype="<f4"))
        h[f"{SERIES_ROOT}/Area A/Boundary Conditions"].create_dataset(
            "Face Shear Stress", data=np.ones((T, FACES), dtype="<f4")
        )

    src = _make_ras_hdf(tmp_path / "src.hdf", extra_setup=_add_unrelated)
    out = tmp_path / "out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []

    with h5py.File(out, "r") as h:
        assert "Archive/Face Water Surface" in h
        assert (
            "Results/Unsteady/Output/Output Blocks/Other Block/"
            "Unsteady Time Series/2D Flow Areas/Area A/Face Water Surface" in h
        )
        assert f"{SERIES_ROOT}/Area A/Boundary Conditions/Face Shear Stress" in h
        assert f"{SERIES_ROOT}/Area A/Face Water Surface" not in h

    # If the unrelated copy is removed, independent check catches it
    with h5py.File(out, "r+") as h:
        del h["Archive/Face Water Surface"]
    findings = checker.check(src, out)
    assert any("Archive" in f and "Face Water Surface" in f for f in findings)


def test_listed_name_that_is_scalar_is_refused(tmp_path: Path) -> None:
    """Prototype bug: a listed name that is a single scalar value was removed."""
    def _make_scalar(h: h5py.File) -> None:
        g = h[f"{SERIES_ROOT}/Area A"]
        del g["Face Water Surface"]
        g.create_dataset("Face Water Surface", data=np.float32(12.5))

    src = _make_ras_hdf(tmp_path / "src.hdf", extra_setup=_make_scalar)
    out = tmp_path / "out.hdf"
    plan = engine.plan_leave_out(src)
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert not out.exists()


def test_retained_scalar_changed_from_321_to_0_is_caught(tmp_path: Path) -> None:
    """Prototype bug: a retained single scalar value changed from 321 to 0 went unnoticed."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    engine.leave_out(src, out, allow_unproven=True)

    with h5py.File(out, "r") as h:
        assert int(h["Plan Data/ScalarFlag"][()]) == 321

    with h5py.File(out, "r+") as h:
        h["Plan Data/ScalarFlag"][()] = np.int32(0)

    findings = checker.check(src, out)
    assert findings
    assert any("ScalarFlag" in f for f in findings)


def test_user_block_512_bytes_is_refused_and_caught_by_check(tmp_path: Path) -> None:
    """Prototype bug: a 512-byte user block was silently lost and not noticed."""
    src = _make_ras_hdf(tmp_path / "src_ub.hdf", userblock_size=512)
    out = tmp_path / "out.hdf"

    plan = engine.plan_leave_out(src)
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_USER_BLOCK"

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_USER_BLOCK"
    assert not out.exists()

    # Also prove the independent check notices if a naive copy drops the user block
    naive = _make_ras_hdf(tmp_path / "naive.hdf", userblock_size=0)
    findings = checker.check(src, naive)
    assert any("user block" in f.lower() or "signature" in f.lower() for f in findings)


def test_root_tracked_order_is_preserved_and_change_caught(tmp_path: Path) -> None:
    """Prototype bug: a root with tracked link and attribute order was changed."""
    def _add_ordered(h: h5py.File) -> None:
        # Add groups and attrs in deliberate non-alphabetical order
        h.create_group("z_last_created")
        h.create_group("a_created_after_z")
        _write_fixed_str_attr(h.id, b"z_root_attr", b"first", strpad=h5t.STR_NULLTERM)
        _write_fixed_str_attr(h.id, b"a_root_attr", b"second", strpad=h5t.STR_NULLTERM)

    src = _make_ras_hdf(tmp_path / "src_ord.hdf", track_root_order=True, extra_setup=_add_ordered)
    out = tmp_path / "out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []

    # Verify root link order and attribute order directly
    with h5py.File(src, "r") as s, h5py.File(out, "r") as d:
        sr = h5g.open(s.id, b"/")
        dr = h5g.open(d.id, b"/")
        assert sr.get_create_plist().get_link_creation_order() == dr.get_create_plist().get_link_creation_order()
        assert sr.get_create_plist().get_attr_creation_order() == dr.get_create_plist().get_attr_creation_order()
        s_links: list[bytes] = []
        d_links: list[bytes] = []
        sr.links.iterate(s_links.append, idx_type=h5py.h5.INDEX_CRT_ORDER)
        dr.links.iterate(d_links.append, idx_type=h5py.h5.INDEX_CRT_ORDER)
        assert s_links == d_links
        assert s_links.index(b"z_last_created") < s_links.index(b"a_created_after_z")
        s_attrs = [
            h5a.open(sr, index=i, index_type=h5py.h5.INDEX_CRT_ORDER).get_name()
            for i in range(h5a.get_num_attrs(sr))
        ]
        d_attrs = [
            h5a.open(dr, index=i, index_type=h5py.h5.INDEX_CRT_ORDER).get_name()
            for i in range(h5a.get_num_attrs(dr))
        ]
        assert d_attrs == s_attrs + [engine.MARKER_ATTR.encode("ascii")]
        sr.close()
        dr.close()

    # Check catches losing root tracked order
    broken = tmp_path / "broken.hdf"
    with h5py.File(out, "r") as o, h5py.File(broken, "w") as b:
        for k in o:
            o.copy(k, b, name=k)
        for k in o.attrs:
            b.attrs.create(k, o.attrs[k], dtype=o.attrs.get_id(k).dtype)
    findings = checker.check(src, broken)
    assert any("link_creation_order" in f or "order" in f.lower() for f in findings)


def test_existing_top_level_object_with_temp_group_name_succeeds(tmp_path: Path) -> None:
    """Prototype bug: existing top-level object with temporary group's name collided."""
    temp_name = engine.TEMP_GROUP_BASE.decode("ascii")

    def _add_collision(h: h5py.File) -> None:
        g = h.create_group(temp_name)
        g.create_dataset("KeepMe", data=np.array([10, 20, 30], dtype="<i4"))
        # Also collide with the _1 suffix!
        h.create_dataset(f"{temp_name}_1", data=np.int64(999))

    src = _make_ras_hdf(tmp_path / "src_col.hdf", extra_setup=_add_collision)
    out = tmp_path / "out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []
    with h5py.File(out, "r") as h:
        assert h[f"{temp_name}/KeepMe"][...].tolist() == [10, 20, 30]
        assert int(h[f"{temp_name}_1"][()]) == 999


def test_variable_length_numeric_sequence_is_refused(tmp_path: Path) -> None:
    """Prototype bug: a variable-length numeric sequence dataset must be refused."""
    def _add_vlen_num(h: h5py.File) -> None:
        dt = h5py.vlen_dtype(np.dtype("int32"))
        ds = h.create_dataset("Plan Data/Ragged", shape=(2,), dtype=dt)
        ds[0] = np.array([1, 2], dtype="int32")
        ds[1] = np.array([3, 4, 5], dtype="int32")

    src = _make_ras_hdf(tmp_path / "src_vlen.hdf", extra_setup=_add_vlen_num)
    out = tmp_path / "out.hdf"
    plan = engine.plan_leave_out(src)
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_VLEN_OR_REFERENCE"

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_VLEN_OR_REFERENCE"
    assert not out.exists()


def test_hard_link_cycle_stops_and_is_refused(tmp_path: Path) -> None:
    """Prototype bug: a loop of hard links never ended."""
    def _add_cycle(h: h5py.File) -> None:
        a = h.create_group("CycleA")
        b = a.create_group("CycleB")
        b["back_to_a"] = a

    src = _make_ras_hdf(tmp_path / "src_cycle.hdf", extra_setup=_add_cycle)
    out = tmp_path / "out.hdf"

    plan = engine.plan_leave_out(src)
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_LINK_CYCLE"

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_LINK_CYCLE"
    assert not out.exists()

    # Independent check must also terminate and report the cycle
    findings = checker.check(src, src)
    assert any("cycle" in f.lower() for f in findings)


def test_hard_link_cycle_to_root_is_refused(tmp_path: Path) -> None:
    """A hard link pointing back to root '/' must also be detected as a cycle."""
    def _add_root_cycle(h: h5py.File) -> None:
        g = h.create_group("BackGroup")
        g["to_root"] = h["/"]

    src = _make_ras_hdf(tmp_path / "src_rcycle.hdf", extra_setup=_add_root_cycle)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, tmp_path / "out.hdf", allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_LINK_CYCLE"


def test_attr_null_terminated_changed_to_null_padded_is_caught(tmp_path: Path) -> None:
    """Prototype bug: attribute type changed from null-terminated to null-padded."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    engine.leave_out(src, out, allow_unproven=True)

    # Confirm File Type stayed STR_NULLTERM after leave_out
    with h5py.File(out, "r") as h:
        aid = h5a.open(h.id, b"File Type")
        assert aid.get_type().get_strpad() == h5t.STR_NULLTERM
        aid.close()

    # Mutate File Type in output to STR_NULLPAD with the EXACT SAME 16 raw bytes
    # (including trailing NUL) so raw value bytes stay identical and only the HDF5
    # datatype padding metadata differs.
    with h5py.File(out, "r+") as h:
        h5a.delete(h.id, b"File Type")
        same_raw = b"HEC-RAS Results\x00"
        tid = h5t.C_S1.copy()
        tid.set_size(len(same_raw))
        tid.set_strpad(h5t.STR_NULLPAD)
        tid.set_cset(h5t.CSET_ASCII)
        aid = h5a.create(h.id, b"File Type", tid, h5s.create(h5s.SCALAR))
        aid.write(np.frombuffer(same_raw, dtype=np.uint8), mtype=tid)
        aid.close()

    findings = checker.check(src, out)
    assert findings
    assert any("File Type" in f and "datatype" in f.lower() for f in findings)


def test_chunk_filter_mask_change_is_caught(tmp_path: Path) -> None:
    """A chunk whose filter mask differs (even with identical decoded values) must be caught."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    engine.leave_out(src, out, allow_unproven=True)

    with h5py.File(out, "r+") as h:
        ds = h[f"{SERIES_ROOT}/Area A/Water Surface"]
        did = ds.id
        fmask, _raw = did.read_direct_chunk((0, 0))
        assert fmask == 0
        # Store the same chunk values uncompressed with filter_mask=1 (skip gzip)
        uncompressed = np.ascontiguousarray(ds[0:4, 0:CELLS]).tobytes()
        did.write_direct_chunk((0, 0), uncompressed, filter_mask=1)

    with h5py.File(src, "r") as s, h5py.File(out, "r") as o:
        # Normal HDF5 reads still match, proving only direct chunk inspection catches it
        assert np.array_equal(
            s[f"{SERIES_ROOT}/Area A/Water Surface"][...],
            o[f"{SERIES_ROOT}/Area A/Water Surface"][...],
            equal_nan=True,
        )
        assert o[f"{SERIES_ROOT}/Area A/Water Surface"].id.read_direct_chunk((0, 0))[0] == 1

    findings = checker.check(src, out)
    assert findings
    assert any("filter_mask" in f or "filter mask" in f.lower() for f in findings)


@pytest.mark.parametrize(
    "hook_name",
    [
        "_copy_to_working",
        "_unlink_listed_series",
        "_build_output_from_working",
        "_run_independent_check",
    ],
)
def test_interruption_at_each_step_leaves_no_artifacts_and_source_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_name: str
) -> None:
    """Interruption after each real pre-publish step leaves no output, partial or working file."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    before_sha = engine.sha256_file(src)
    orig_fn = getattr(engine, hook_name)

    def _interrupt(*args: Any, **kwargs: Any) -> Any:
        orig_fn(*args, **kwargs)
        raise KeyboardInterrupt(f"simulated interrupt after real {hook_name}")

    monkeypatch.setattr(engine, hook_name, _interrupt)

    with pytest.raises(KeyboardInterrupt):
        engine.leave_out(src, out, allow_unproven=True)

    assert not out.exists()
    assert not out.with_name(out.name + ".partial").exists()
    assert not out.with_name(out.name + ".working").exists()
    assert engine.sha256_file(src) == before_sha


def test_existing_output_and_race_before_publish_never_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing output (before start or appearing before publish) is never overwritten."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    out.write_bytes(b"keep-existing-output")

    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_OUTPUT_EXISTS"
    assert out.read_bytes() == b"keep-existing-output"

    # Also test output appearing right before publish!
    out.unlink()
    orig_publish = engine._publish_exclusive

    def _race_publish(partial: Path, target: Path) -> None:
        target.write_bytes(b"appeared-mid-run")
        orig_publish(partial, target)

    monkeypatch.setattr(engine, "_publish_exclusive", _race_publish)
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_OUTPUT_EXISTS"
    assert out.read_bytes() == b"appeared-mid-run"
    assert not out.with_name(out.name + ".partial").exists()
    assert not out.with_name(out.name + ".working").exists()


def test_full_disk_simulated_refuses_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated full disk refuses cleanly when free < working copy + result + reserve."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    usage_cls = type(engine.shutil.disk_usage(tmp_path))

    # Not even enough for working copy + result
    just_source = src.stat().st_size
    monkeypatch.setattr(
        engine.shutil, "disk_usage", lambda p: usage_cls(just_source * 4, just_source * 3, just_source)
    )
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_INSUFFICIENT_SPACE"
    assert not list(tmp_path.glob("out.hdf*"))


def test_source_on_read_only_path_succeeds(tmp_path: Path) -> None:
    """A read-only source file in a separate directory works and stays untouched."""
    ro_dir = tmp_path / "ro_src"
    ro_dir.mkdir()
    src = _make_ras_hdf(ro_dir / "plan.p01.hdf")
    before_sha = engine.sha256_file(src)
    out_dir = tmp_path / "writable_out"
    out_dir.mkdir()
    out = out_dir / "plan.p01.hdf"

    os.chmod(src, stat.S_IREAD)
    try:
        res = engine.leave_out(src, out, allow_unproven=True)
        assert res["status"] == "completed"
        assert checker.check(src, out) == []
        assert engine.sha256_file(src) == before_sha
    finally:
        os.chmod(src, stat.S_IREAD | stat.S_IWRITE)


def test_two_processes_making_same_output(tmp_path: Path) -> None:
    """Two processes racing on the same output: one succeeds, one fails cleanly."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "shared_out.hdf"
    engine_file = Path(engine.__file__).resolve()
    go_flag = tmp_path / "go.flag"

    # Both children wait for go_flag so they race tightly on creating <out>.partial
    runner = (
        "import sys, time; from pathlib import Path; "
        f"sys.path.insert(0, {str(engine_file.parent)!r}); "
        "import _hdf_leave_out_engine as eng; "
        f"flag = Path({str(go_flag)!r}); "
        "deadline = time.monotonic() + 10; "
        "\nwhile not flag.exists() and time.monotonic() < deadline: time.sleep(0.005)\n"
        f"code = eng.main([{str(src)!r}, {str(out)!r}, '--allow-unproven'])\n"
        "sys.exit(code)\n"
    )
    p1 = subprocess.Popen([sys.executable, "-c", runner], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", runner], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        go_flag.write_text("go", encoding="utf-8")
        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.kill()

    codes = sorted([p1.returncode, p2.returncode])
    assert codes == [0, 2], f"expected [0, 2], got {codes}; err1={err1!r}, err2={err2!r}"
    errs = err1 + err2
    assert "HDF_SLIM_OUTPUT_EXISTS" in errs
    assert out.is_file()
    assert not out.with_name(out.name + ".partial").exists()
    assert not out.with_name(out.name + ".working").exists()
    assert checker.check(src, out) == []


# ---------------------------------------------------------------------------
# 2. All additional preflight guards (vlen, ref, storage, links, filters, layout)
# ---------------------------------------------------------------------------


def test_vlen_string_dataset_and_nested_vlen_and_references_refused(tmp_path: Path) -> None:
    """Every form of variable-length type and object/region reference is refused."""
    cases = []

    # 1. Variable-length string dataset
    def _vstr_ds(h: h5py.File) -> None:
        h.create_dataset("Plan Data/VStr", data=np.array(["a", "b"], dtype=object), dtype=h5py.string_dtype())

    cases.append(("vstr_ds", _vstr_ds))

    # 2. Variable-length string attribute on a child object
    def _vstr_attr(h: h5py.File) -> None:
        h["Plan Data"].attrs["note"] = "variable length string"

    cases.append(("vstr_attr", _vstr_attr))

    # 3. Variable-length string nested inside a compound dataset
    def _vstr_compound(h: h5py.File) -> None:
        dt = np.dtype([("id", "<i4"), ("label", h5py.string_dtype())])
        h.create_dataset("Plan Data/CompVStr", data=np.array([(1, "hi")], dtype=dt))

    cases.append(("vstr_compound", _vstr_compound))

    # 4. Variable-length string nested inside an HDF5 ARRAY type
    def _vstr_array(h: h5py.File) -> None:
        vstr = h5t.C_S1.copy()
        vstr.set_size(h5t.VARIABLE)
        arr_t = h5t.array_create(vstr, (2,))
        ds = h5d.create(h.id, b"Plan Data/ArrVStr", arr_t, h5s.create_simple((1,)))
        ds.close()

    cases.append(("vstr_array", _vstr_array))

    # 5. Variable-length numeric nested inside a compound type
    def _vnum_compound(h: h5py.File) -> None:
        vnum = h5t.vlen_create(h5t.NATIVE_INT32)
        ct = h5t.create(h5t.COMPOUND, vnum.get_size())
        ct.insert(b"seq", 0, vnum)
        ds = h5d.create(h.id, b"Plan Data/CompVNum", ct, h5s.create_simple((1,)))
        ds.close()

    cases.append(("vnum_compound", _vnum_compound))

    # 6. Object reference dataset
    def _obj_ref(h: h5py.File) -> None:
        ref = h["Plan Data/ScalarFlag"].ref
        h.create_dataset("Plan Data/ObjRef", data=np.array([ref], dtype=h5py.ref_dtype))

    cases.append(("obj_ref", _obj_ref))

    # 7. Region reference attribute
    def _reg_ref_attr(h: h5py.File) -> None:
        rref = h[TIME_PATH].regionref[0:2]
        h["Plan Data"].attrs.create("RegRef", rref, dtype=h5py.regionref_dtype)

    cases.append(("reg_ref_attr", _reg_ref_attr))

    for label, setup_fn in cases:
        src = _make_ras_hdf(tmp_path / f"src_{label}.hdf", extra_setup=setup_fn)
        with pytest.raises(engine.HdfLeaveOutError, match=r".+") as exc:
            engine.leave_out(src, tmp_path / f"out_{label}.hdf", allow_unproven=True)
        assert exc.value.reason_code == "HDF_SLIM_VLEN_OR_REFERENCE", label


def test_external_storage_and_virtual_dataset_are_refused(tmp_path: Path) -> None:
    """External storage datasets and virtual datasets must stay full."""
    ext_bin = tmp_path / "ext_data.bin"
    ext_bin.write_bytes(np.arange(4, dtype="<i4").tobytes())

    def _add_ext(h: h5py.File) -> None:
        h.create_dataset("Plan Data/Ext", shape=(4,), dtype="<i4", external=[(str(ext_bin), 0, 16)])

    src_ext = _make_ras_hdf(tmp_path / "src_ext.hdf", extra_setup=_add_ext)
    with pytest.raises(engine.HdfLeaveOutError) as exc1:
        engine.leave_out(src_ext, tmp_path / "out_ext.hdf", allow_unproven=True)
    assert exc1.value.reason_code == "HDF_SLIM_UNSUPPORTED_STORAGE"

    def _add_vds(h: h5py.File) -> None:
        layout = h5py.VirtualLayout(shape=(T,), dtype="<f8")
        layout[:] = h5py.VirtualSource(".", TIME_PATH, shape=(T,))
        h.create_virtual_dataset("Plan Data/VirtTime", layout)

    src_vds = _make_ras_hdf(tmp_path / "src_vds.hdf", extra_setup=_add_vds)
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src_vds, tmp_path / "out_vds.hdf", allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_UNSUPPORTED_STORAGE"


def test_soft_and_external_links_are_refused(tmp_path: Path) -> None:
    """Soft and external links anywhere in the file must stay full."""
    src_soft = _make_ras_hdf(
        tmp_path / "src_soft.hdf",
        extra_setup=lambda h: h["Plan Data"].__setitem__("Soft", h5py.SoftLink("/Plan Data/ScalarFlag")),
    )
    with pytest.raises(engine.HdfLeaveOutError) as exc1:
        engine.leave_out(src_soft, tmp_path / "out_soft.hdf", allow_unproven=True)
    assert exc1.value.reason_code == "HDF_SLIM_UNSUPPORTED_LINK"

    src_ext = _make_ras_hdf(
        tmp_path / "src_extlink.hdf",
        extra_setup=lambda h: h["Plan Data"].__setitem__("ExtL", h5py.ExternalLink("other.hdf", "/x")),
    )
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src_ext, tmp_path / "out_extlink.hdf", allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_UNSUPPORTED_LINK"


def test_unavailable_filter_is_refused(tmp_path: Path) -> None:
    """A dataset with a filter not available in this HDF5 build must stay full."""
    def _add_unknown_filter(h: h5py.File) -> None:
        dcpl = h5p.create(h5p.DATASET_CREATE)
        dcpl.set_chunk((4,))
        dcpl.set_filter(32005, h5z.FLAG_OPTIONAL, (1,))
        ds = h5d.create(h.id, b"Plan Data/UnknownFilter", h5t.NATIVE_INT32, h5s.create_simple((4,)), dcpl=dcpl)
        ds.write_direct_chunk((0,), b"\x01\x02\x03\x04" * 4, filter_mask=0)
        ds.close()

    src = _make_ras_hdf(tmp_path / "src_uf.hdf", extra_setup=_add_unknown_filter)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, tmp_path / "out_uf.hdf", allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_UNSUPPORTED_FILTER"


def test_wrong_dimensions_or_misplaced_listed_series_is_refused(tmp_path: Path) -> None:
    """Wrong row/column dimensions, wrong location, or non-dataset at listed path refused."""
    # Wrong columns (cells instead of faces for Face Water Surface)
    def _wrong_cols(h: h5py.File) -> None:
        g = h[f"{SERIES_ROOT}/Area A"]
        del g["Face Water Surface"]
        g.create_dataset("Face Water Surface", data=np.ones((T, CELLS), dtype="<f4"))

    src1 = _make_ras_hdf(tmp_path / "src_wc.hdf", extra_setup=_wrong_cols)
    with pytest.raises(engine.HdfLeaveOutError) as exc1:
        engine.leave_out(src1, tmp_path / "out1.hdf", allow_unproven=True)
    assert exc1.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # Wrong rows (T - 1)
    def _wrong_rows(h: h5py.File) -> None:
        g = h[f"{SERIES_ROOT}/Area A"]
        del g["Face Water Surface"]
        g.create_dataset("Face Water Surface", data=np.ones((T - 1, FACES), dtype="<f4"))

    src2 = _make_ras_hdf(tmp_path / "src_wr.hdf", extra_setup=_wrong_rows)
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src2, tmp_path / "out2.hdf", allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # Listed name is a Group inside the area
    def _group_at_listed(h: h5py.File) -> None:
        g = h[f"{SERIES_ROOT}/Area A"]
        del g["Face Water Surface"]
        g.create_group("Face Water Surface")

    src3 = _make_ras_hdf(tmp_path / "src_grp.hdf", extra_setup=_group_at_listed)
    with pytest.raises(engine.HdfLeaveOutError) as exc3:
        engine.leave_out(src3, tmp_path / "out3.hdf", allow_unproven=True)
    assert exc3.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # Listed name directly under SERIES_ROOT (not inside an area)
    def _direct_under_root(h: h5py.File) -> None:
        h[SERIES_ROOT].create_dataset("Face Water Surface", data=np.ones((T, FACES), dtype="<f4"))

    src4 = _make_ras_hdf(tmp_path / "src_direct.hdf", extra_setup=_direct_under_root)
    with pytest.raises(engine.HdfLeaveOutError) as exc4:
        engine.leave_out(src4, tmp_path / "out4.hdf", allow_unproven=True)
    assert exc4.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # Missing geometry count dataset for an area with a listed series
    def _missing_geom(h: h5py.File) -> None:
        del h[f"{GEOM_2D}/Area A/Faces FacePoint Indexes"]

    src5 = _make_ras_hdf(tmp_path / "src_mg.hdf", extra_setup=_missing_geom)
    with pytest.raises(engine.HdfLeaveOutError) as exc5:
        engine.leave_out(src5, tmp_path / "out5.hdf", allow_unproven=True)
    assert exc5.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"


# ---------------------------------------------------------------------------
# 3. Version gating, table rules, no-op cases, and plan_leave_out
# ---------------------------------------------------------------------------


def test_version_gating_unproven_and_unknown(tmp_path: Path) -> None:
    """Unproven versions require allow_unproven=True; unknown versions are always refused."""
    src66 = _make_ras_hdf(tmp_path / "v66.hdf", file_version="HEC-RAS 6.6 September 2024")
    plan = engine.plan_leave_out(src66)
    assert plan["must_stay_full"] is True
    assert plan["requires_allow_unproven"] is True
    assert plan["version"] == "6.6"
    assert plan["version_state"] == "unproven"
    assert plan["reason_code"] == "HDF_SLIM_UNPROVEN_VERSION"
    assert len(plan["would_leave_out"]) == 7

    # Refused without allow_unproven
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src66, tmp_path / "out66.hdf")
    assert exc.value.reason_code == "HDF_SLIM_UNPROVEN_VERSION"
    assert not (tmp_path / "out66.hdf").exists()

    # Unknown version 7.0.2 is ALWAYS refused, even with allow_unproven=True
    for bad_ver in ("HEC-RAS 7.0.2 April 2026", "HEC-RAS 6.6 Beta 1", None):
        tag = str(bad_ver).replace(" ", "_")
        src_bad = _make_ras_hdf(tmp_path / f"bad_{tag}.hdf", file_version=bad_ver)
        p_bad = engine.plan_leave_out(src_bad)
        assert p_bad["must_stay_full"] is True
        assert p_bad["reason_code"] == "HDF_SLIM_UNSUPPORTED_VERSION"
        with pytest.raises(engine.HdfLeaveOutError) as exc_bad:
            engine.leave_out(src_bad, tmp_path / f"out_{tag}.hdf", allow_unproven=True)
        assert exc_bad.value.reason_code == "HDF_SLIM_UNSUPPORTED_VERSION"


def test_version_507_leaves_out_only_507_series(tmp_path: Path) -> None:
    """For 5.0.7, Depth and Face Shear Stress go; 6.6-only Face Water Surface stays."""
    src = _make_ras_hdf(
        tmp_path / "v507.hdf",
        file_version="HEC-RAS 5.0.7 March 2019",
        series_66=("Face Shear Stress", "Face Water Surface"),
        include_depth=True,
    )
    out = tmp_path / "out507.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert res["areas_left_out"] == {"Area A": ["Depth", "Face Shear Stress"]}
    assert checker.check(src, out) == []
    with h5py.File(out, "r") as h:
        area = h[f"{SERIES_ROOT}/Area A"]
        assert "Depth" not in area
        assert "Face Shear Stress" not in area
        assert "Face Water Surface" in area


def test_version_66_keeps_depth(tmp_path: Path) -> None:
    """For 6.6, Depth is NOT in the 6.6 table and must stay."""
    src = _make_ras_hdf(
        tmp_path / "v66_depth.hdf",
        file_version="HEC-RAS 6.6 September 2024",
        include_depth=True,
    )
    out = tmp_path / "out66_depth.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert "Depth" not in res["areas_left_out"]["Area A"]
    assert checker.check(src, out) == []
    with h5py.File(out, "r") as h:
        assert "Depth" in h[f"{SERIES_ROOT}/Area A"]


def test_nothing_to_leave_out_and_already_marked_write_nothing(tmp_path: Path) -> None:
    """When nothing matches the table or file already has the mark, nothing is written."""
    src_none = _make_ras_hdf(tmp_path / "none.hdf", series_66=())
    out_none = tmp_path / "out_none.hdf"
    plan_none = engine.plan_leave_out(src_none)
    assert plan_none["must_stay_full"] is True
    assert plan_none["reason_code"] == "HDF_SLIM_NOTHING_TO_LEAVE_OUT"

    res_none = engine.leave_out(src_none, out_none, allow_unproven=True)
    assert res_none["status"] == "skipped"
    assert res_none["written"] is False
    assert res_none["reason_code"] == "HDF_SLIM_NOTHING_TO_LEAVE_OUT"
    assert not out_none.exists()

    # Run leave_out once, then run again on the already-marked output
    src_full = _make_ras_hdf(tmp_path / "full.hdf")
    slim1 = tmp_path / "slim1.hdf"
    slim2 = tmp_path / "slim2.hdf"
    engine.leave_out(src_full, slim1, allow_unproven=True)

    plan_again = engine.plan_leave_out(slim1)
    assert plan_again["must_stay_full"] is True
    assert plan_again["reason_code"] == "HDF_SLIM_ALREADY_LEFT_OUT"

    res_again = engine.leave_out(slim1, slim2, allow_unproven=True)
    assert res_again["status"] == "skipped"
    assert res_again["written"] is False
    assert res_again["reason_code"] == "HDF_SLIM_ALREADY_LEFT_OUT"
    assert not slim2.exists()


# ---------------------------------------------------------------------------
# 4. Preservation of subtle HDF5 features + independent check sensitivity
# ---------------------------------------------------------------------------


def test_preserves_comments_committed_types_fill_sparse_dense_unicode(tmp_path: Path) -> None:
    """Comments, committed types, fill values, unwritten chunks, dense attrs, non-ASCII names."""
    def _torture(h: h5py.File) -> None:
        h5o.set_comment(h.id, b"root object comment")
        g = h.create_group("Área_café\\sub／dir", track_order=True)
        h5o.set_comment(g.id, b"child comment")
        g.create_dataset("z_ds", data=np.array([1.0, -0.0, np.nan], dtype="<f4"))
        g.create_dataset("a_ds", data=np.int16(-7))

        # Committed datatype used by both a dataset AND a root attribute
        ct = h5t.NATIVE_INT32.copy()
        ct.commit(h.id, b"Plan Data/SharedIntType")
        ds_ct = h5d.create(h.id, b"Plan Data/UsingShared", ct, h5s.create_simple((3,)))
        ds_ct.write(h5s.ALL, h5s.ALL, np.array([11, 22, 33], dtype="<i4"))
        ds_ct.close()
        a_ct = h5a.create(h.id, b"RootCommittedAttr", ct, h5s.create(h5s.SCALAR))
        a_ct.write(np.array(55, dtype="<i4"), mtype=ct)
        a_ct.close()

        # Sparse chunked dataset with custom fill value and unwritten chunks
        ds_sp = h.create_dataset(
            "Plan Data/SparseChunks", shape=(10, 10), chunks=(5, 5), dtype="<f4", fillvalue=-999.5
        )
        ds_sp[0:5, 0:5] = 42.0  # 1 of 4 chunks allocated

        # Dense attributes (> 50) on root and on a child group
        for i in range(60):
            h.attrs[f"root_dense_{i:03d}"] = np.int32(i)
            g.attrs[f"child_dense_{i:03d}"] = np.int32(i * 2)

        # Compact dataset and null dataspace dataset
        dcpl_c = h5p.create(h5p.DATASET_CREATE)
        dcpl_c.set_layout(h5d.COMPACT)
        ds_c = h5d.create(h.id, b"Plan Data/Compact", h5t.NATIVE_INT32, h5s.create_simple((4,)), dcpl=dcpl_c)
        ds_c.write(h5s.ALL, h5s.ALL, np.array([1, 2, 3, 4], dtype="<i4"))
        ds_c.close()
        ds_n = h5d.create(h.id, b"Plan Data/NullSpace", h5t.NATIVE_INT32, h5s.create(h5s.NULL))
        ds_n.close()

    src = _make_ras_hdf(tmp_path / "torture.hdf", track_root_order=True, libver="v110", extra_setup=_torture)
    out = tmp_path / "torture_out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []

    # Check root marker attribute is fixed-length UTF-8 JSON with expected fields
    with h5py.File(out, "r") as h:
        aid = h5a.open(h.id, engine.MARKER_ATTR.encode("ascii"))
        tid = aid.get_type()
        assert tid.get_class() == h5t.STRING
        assert not tid.is_variable_str()
        assert tid.get_cset() == h5t.CSET_UTF8
        aid.close()
        marker = json.loads(bytes(h.attrs[engine.MARKER_ATTR]).decode("utf-8"))
        assert marker["schema"] == engine.MARKER_SCHEMA
        assert marker["table_version"] == 1
        assert marker["areas"] == res["areas_left_out"]
        assert h5o.get_comment(h.id, b".") == b"root object comment"
        assert h["Plan Data/SparseChunks"].id.get_num_chunks() == 1
        # Committed type identity preserved on both dataset and root attribute
        ds_t = h["Plan Data/UsingShared"].id.get_type()
        ra_t = h5a.open(h.id, b"RootCommittedAttr").get_type()
        named_addr = h5o.get_info(h["Plan Data/SharedIntType"].id).addr
        assert ds_t.committed() and h5o.get_info(ds_t).addr == named_addr
        assert ra_t.committed() and h5o.get_info(ra_t).addr == named_addr


def test_independent_check_catches_equivalence_class_split_and_merge(tmp_path: Path) -> None:
    """Independent check verifies link equivalence classes in BOTH directions."""
    def _add_two_distinct(h: h5py.File) -> None:
        h.create_dataset("Plan Data/Dup1", data=np.array([1, 2, 3], dtype="<i4"))
        h.create_dataset("Plan Data/Dup2", data=np.array([1, 2, 3], dtype="<i4"))

    src = _make_ras_hdf(tmp_path / "eq_src.hdf", include_alias_ts=True, extra_setup=_add_two_distinct)
    out = tmp_path / "eq_out.hdf"
    engine.leave_out(src, out, allow_unproven=True)
    assert checker.check(src, out) == []

    # Direction 1: split one shared group into two distinct copies
    out_split = tmp_path / "eq_split.hdf"
    out_split.write_bytes(out.read_bytes())
    with h5py.File(out_split, "r+") as h:
        del h["Unsteady Time Series"]
        h.copy(UNSTEADY_TS, h, name="Unsteady Time Series")
    findings_split = checker.check(src, out_split)
    assert any("link" in f.lower() or "identity" in f.lower() or "rc" in f.lower() for f in findings_split)

    # Direction 2: merge two distinct datasets into one hard link
    out_merge = tmp_path / "eq_merge.hdf"
    out_merge.write_bytes(out.read_bytes())
    with h5py.File(out_merge, "r+") as h:
        del h["Plan Data/Dup2"]
        h["Plan Data/Dup2"] = h["Plan Data/Dup1"]
    findings_merge = checker.check(src, out_merge)
    assert any("link" in f.lower() or "identity" in f.lower() or "rc" in f.lower() for f in findings_merge)


def test_independent_check_catches_unwritten_chunk_allocated_and_comment_changed(tmp_path: Path) -> None:
    """Allocating a previously unwritten chunk or changing a comment is caught."""
    def _setup(h: h5py.File) -> None:
        h5o.set_comment(h["Plan Data"].id, b"orig comment")
        ds = h.create_dataset("Plan Data/Sparse", shape=(10,), chunks=(5,), dtype="<f4", fillvalue=-1.0)
        ds[0:5] = 5.0

    src = _make_ras_hdf(tmp_path / "sp_src.hdf", extra_setup=_setup)
    out = tmp_path / "sp_out.hdf"
    engine.leave_out(src, out, allow_unproven=True)
    assert checker.check(src, out) == []

    # Writing even the fill value to the unwritten chunk allocates it!
    out_chunk = tmp_path / "sp_chunk.hdf"
    out_chunk.write_bytes(out.read_bytes())
    with h5py.File(out_chunk, "r+") as h:
        h["Plan Data/Sparse"][5:10] = -1.0
    findings_c = checker.check(src, out_chunk)
    assert any("chunk" in f.lower() for f in findings_c)

    # Changing a comment is caught
    out_cmt = tmp_path / "sp_cmt.hdf"
    out_cmt.write_bytes(out.read_bytes())
    with h5py.File(out_cmt, "r+") as h:
        h5o.set_comment(h["Plan Data"].id, b"changed comment")
    findings_m = checker.check(src, out_cmt)
    assert any("comment" in f.lower() for f in findings_m)


def test_bounded_memory_streaming_catches_tail_byte_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contiguous multi-dimensional data is read in bounded slabs and catches a tail change."""
    def _add_contig(h: h5py.File) -> None:
        h.create_dataset("Plan Data/Grid3D", data=np.arange(3 * 4 * 5, dtype="<i4").reshape(3, 4, 5))

    src = _make_ras_hdf(tmp_path / "st_src.hdf", extra_setup=_add_contig)
    out = tmp_path / "st_out.hdf"
    engine.leave_out(src, out, allow_unproven=True)

    # Force very small read slabs (32 bytes) to exercise multi-piece hyperslab iteration
    monkeypatch.setattr(checker, "MAX_READ_BUFFER_BYTES", 32)
    assert checker.check(src, out) == []

    with h5py.File(out, "r+") as h:
        h["Plan Data/Grid3D"][2, 3, 4] = -999
    findings = checker.check(src, out)
    assert any("Grid3D" in f and "raw bytes differ" in f for f in findings)


@pytest.mark.parametrize("libver", ["earliest", "v108", "v110", "latest"])
def test_superblock_versions_and_exotic_fixed_types_preserved(tmp_path: Path, libver: str) -> None:
    """Superblock versions and ARRAY/ENUM/OPAQUE/0-chunk datasets are preserved identically."""
    def _add_types(h: h5py.File) -> None:
        at = h5t.array_create(h5t.NATIVE_INT32, (3,))
        ds_a = h5d.create(h.id, b"Plan Data/ArrDS", at, h5s.create_simple((2,)))
        ds_a.write(h5s.ALL, h5s.ALL, np.array([[1, 2, 3], [4, 5, 6]], dtype="<i4"), mtype=at)
        ds_a.close()
        et = h5t.enum_create(h5t.NATIVE_INT8)
        et.enum_insert(b"DRY", 0)
        et.enum_insert(b"WET", 1)
        ds_e = h5d.create(h.id, b"Plan Data/EnumDS", et, h5s.create_simple((3,)))
        ds_e.write(h5s.ALL, h5s.ALL, np.array([0, 1, 0], dtype=np.int8), mtype=et)
        ds_e.close()
        ot = h5t.create(h5t.OPAQUE, 4)
        ot.set_tag(b"tag4")
        ds_o = h5d.create(h.id, b"Plan Data/OpaqueDS", ot, h5s.create_simple((2,)))
        ds_o.write(h5s.ALL, h5s.ALL, np.frombuffer(b"abcdEFGH", dtype=np.uint8), mtype=ot)
        ds_o.close()
        h.create_dataset("Plan Data/ZeroChunks", shape=(10,), chunks=(5,), dtype="<f4", fillvalue=-5.0)

    src = _make_ras_hdf(tmp_path / f"sb_{libver}.hdf", libver=libver, extra_setup=_add_types)
    out = tmp_path / f"sb_{libver}_out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []


def test_contradictory_location_and_duplicate_area_group_refused(tmp_path: Path) -> None:
    """Contradictory Location attr or duplicate hard-linked area group inside SERIES_ROOT refused."""
    def _bad_loc(h: h5py.File) -> None:
        ds = h[f"{SERIES_ROOT}/Area A/Face Water Surface"]
        h5a.delete(ds.id, b"Location")
        _write_fixed_str_attr(ds.id, b"Location", b"Cells", strpad=h5t.STR_NULLTERM)

    src1 = _make_ras_hdf(tmp_path / "bad_loc.hdf", extra_setup=_bad_loc)
    with pytest.raises(engine.HdfLeaveOutError) as exc1:
        engine.leave_out(src1, tmp_path / "out1.hdf", allow_unproven=True)
    assert exc1.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    def _dup_area(h: h5py.File) -> None:
        h[SERIES_ROOT]["Area A Duplicate"] = h[f"{SERIES_ROOT}/Area A"]
        h[GEOM_2D]["Area A Duplicate"] = h[f"{GEOM_2D}/Area A"]

    src2 = _make_ras_hdf(tmp_path / "dup_area.hdf", extra_setup=_dup_area)
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src2, tmp_path / "out2.hdf", allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert "duplicate" in str(exc2.value).lower()


# ---------------------------------------------------------------------------
# 5. CLI, standalone execution, isolation, LF, wording, and HdfSlim wrapper
# ---------------------------------------------------------------------------


def test_standalone_cli_writer_and_independent_checker(tmp_path: Path) -> None:
    """Both writer and independent checker run as standalone scripts."""
    src = _make_ras_hdf(tmp_path / "cli_src.hdf")
    out = tmp_path / "cli_out.hdf"
    man = tmp_path / "cli_man.json"
    writer_py = Path(engine.__file__).resolve()
    checker_py = Path(checker.__file__).resolve()

    # Dry-run
    p_dry = subprocess.run(
        [sys.executable, str(writer_py), str(src), "--dry-run"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_dry.returncode == 0
    assert json.loads(p_dry.stdout)["schema"] == engine.PLAN_SCHEMA

    # Without --allow-unproven -> exit 1
    p_ref = subprocess.run(
        [sys.executable, str(writer_py), str(src), str(out), "--manifest", str(man)],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_ref.returncode == 1
    assert json.loads(man.read_text(encoding="utf-8"))["reason_code"] == "HDF_SLIM_UNPROVEN_VERSION"

    # Reusing an existing manifest path is refused with exit 2 (never overwrites)
    p_dup_man = subprocess.run(
        [sys.executable, str(writer_py), str(src), str(out), "--manifest", str(man), "--allow-unproven"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_dup_man.returncode == 2
    assert "HDF_SLIM_OUTPUT_EXISTS" in p_dup_man.stderr
    assert not out.exists()

    # With --allow-unproven and a fresh manifest path -> exit 0
    man_ok = tmp_path / "cli_man_ok.json"
    p_ok = subprocess.run(
        [sys.executable, str(writer_py), str(src), str(out), "--manifest", str(man_ok), "--allow-unproven"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_ok.returncode == 0
    assert json.loads(man_ok.read_text(encoding="utf-8"))["reason_code"] == "HDF_SLIM_VERIFIED"

    # Independent checker standalone -> exit 0
    p_chk = subprocess.run(
        [sys.executable, str(checker_py), str(src), str(out)],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_chk.returncode == 0


def test_isolation_lf_and_no_forbidden_words() -> None:
    """Checker never imports writer; both are standalone LF files without forbidden wording."""
    writer_path = Path(engine.__file__).resolve()
    checker_path = Path(checker.__file__).resolve()
    table_path = writer_path.with_name("_hdf_leave_out_table.json")

    for p in (writer_path, checker_path, table_path):
        raw = p.read_bytes()
        assert b"\r\n" not in raw, f"CRLF found in {p.name}"
        text = raw.decode("utf-8").lower()
        assert "validated" not in text, f"forbidden word 'validated' in {p.name}"
        assert "approved" not in text, f"forbidden word 'approved' in {p.name}"

    # AST check: checker imports ONLY stdlib, h5py, numpy (never writer or ras_commander)
    checker_tree = ast.parse(checker_path.read_text(encoding="utf-8"))
    for node in ast.walk(checker_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "leave_out_engine" not in alias.name
                assert "ras_commander" not in alias.name
                assert "HdfSlim" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            mod = node.module or ""
            assert "leave_out_engine" not in mod
            assert "ras_commander" not in mod
            assert "HdfSlim" not in mod

    # AST check: writer has no ras_commander or relative imports
    writer_tree = ast.parse(writer_path.read_text(encoding="utf-8"))
    for node in ast.walk(writer_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "ras_commander" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert "ras_commander" not in (node.module or "")


def test_hdf_slim_public_wrappers(tmp_path: Path) -> None:
    """HdfSlim.plan_leave_out and HdfSlim.leave_out wrap the engine with HdfSlimError."""
    src = _make_ras_hdf(tmp_path / "pub.hdf")
    out = tmp_path / "pub_out.hdf"
    man = tmp_path / "pub_man.json"

    plan = HdfSlim.plan_leave_out(src)
    assert plan["schema"] == engine.PLAN_SCHEMA
    assert plan["must_stay_full"] is True
    assert plan["reason_code"] == "HDF_SLIM_UNPROVEN_VERSION"

    with pytest.raises(HdfSlimError) as exc:
        HdfSlim.leave_out(src, out)
    assert exc.value.reason_code == "HDF_SLIM_UNPROVEN_VERSION"

    res = HdfSlim.leave_out(src, out, manifest_path=man, allow_unproven=True)
    assert res["status"] == "completed"
    assert man.is_file()
    assert checker.check(src, out) == []


# ---------------------------------------------------------------------------
# 6. Regression tests for review findings 1-9
# ---------------------------------------------------------------------------


def _hdf5_c_lib() -> ctypes.CDLL:
    h5_dir = Path(h5py.__file__).parent
    for cand in (h5_dir / "hdf5.dll", *sorted(h5_dir.glob("*hdf5*.dll")), *sorted(h5_dir.glob("libhdf5*.so*"))):
        if cand.is_file():
            lib = ctypes.CDLL(str(cand))
            lib.H5Pset_fill_value.argtypes = [ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p]
            lib.H5Pset_fill_value.restype = ctypes.c_int
            return lib
    pytest.skip("HDF5 shared library not found beside h5py")


def test_finding1_unsafe_output_and_manifest_names_refused(tmp_path: Path) -> None:
    """Finding 1: names ending in dot/space or containing ':' after drive are refused."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    existing = tmp_path / "slim.hdf"
    existing.write_bytes(b"precious-existing-hdf")

    for bad_name in ("slim.hdf.", "slim.hdf ", "slim.hdf::$DATA"):
        with pytest.raises(engine.HdfLeaveOutError) as exc:
            engine.leave_out(src, tmp_path / bad_name, allow_unproven=True)
        assert exc.value.reason_code == "HDF_SLIM_INPUT_INVALID", bad_name
        assert existing.read_bytes() == b"precious-existing-hdf"

    out = tmp_path / "real_out.hdf"
    for bad_man in ("slim.hdf.", "slim.hdf ", "slim.hdf::$DATA"):
        with pytest.raises(engine.HdfLeaveOutError) as exc:
            engine.leave_out(src, out, manifest_path=tmp_path / bad_man, allow_unproven=True)
        assert exc.value.reason_code == "HDF_SLIM_INPUT_INVALID", bad_man
        assert existing.read_bytes() == b"precious-existing-hdf"
        assert not out.exists()


def test_finding1_manifest_hard_link_race_cannot_truncate_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: a hard link to source appearing at manifest_path mid-run must not truncate source."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    before_sha = engine.sha256_file(src)
    out = tmp_path / "out.hdf"
    man = tmp_path / "race_man.json"

    orig_check = engine._run_independent_check

    def _inject_hardlink(*args: Any, **kwargs: Any) -> Any:
        result = orig_check(*args, **kwargs)
        os.link(src, man)
        return result

    monkeypatch.setattr(engine, "_run_independent_check", _inject_hardlink)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, manifest_path=man, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_OUTPUT_EXISTS"
    assert engine.sha256_file(src) == before_sha
    assert not out.exists()
    assert not out.with_name(out.name + ".partial").exists()
    assert not man.with_name(man.name + ".partial").exists()


def test_finding2_changed_fill_value_for_i24_array_opaque_and_fixed_text_caught(tmp_path: Path) -> None:
    """Finding 2: changed fill values for 3-byte int, array, opaque, and fixed-text raw bytes are caught."""
    lib = _hdf5_c_lib()

    def _add_exotic_fills(
        h: h5py.File,
        fv_i24: bytes,
        fv_arr: bytes,
        fv_opq: bytes,
        fv_str: bytes,
    ) -> None:
        t3 = h5t.STD_I32LE.copy()
        t3.set_size(3)
        dcpl3 = h5p.create(h5p.DATASET_CREATE)
        assert lib.H5Pset_fill_value(dcpl3.id, t3.id, fv_i24) >= 0
        h5d.create(h.id, b"Plan Data/FillI24", t3, h5s.create_simple((4,)), dcpl=dcpl3).close()

        ta = h5t.array_create(h5t.NATIVE_INT32, (2,))
        dcpla = h5p.create(h5p.DATASET_CREATE)
        assert lib.H5Pset_fill_value(dcpla.id, ta.id, fv_arr) >= 0
        h5d.create(h.id, b"Plan Data/FillArr", ta, h5s.create_simple((2,)), dcpl=dcpla).close()

        to = h5t.create(h5t.OPAQUE, 4)
        to.set_tag(b"op4")
        dcplo = h5p.create(h5p.DATASET_CREATE)
        assert lib.H5Pset_fill_value(dcplo.id, to.id, fv_opq) >= 0
        h5d.create(h.id, b"Plan Data/FillOpq", to, h5s.create_simple((2,)), dcpl=dcplo).close()

        ts = h5t.C_S1.copy()
        ts.set_size(8)
        ts.set_strpad(h5t.STR_NULLTERM)
        dcpls = h5p.create(h5p.DATASET_CREATE)
        assert lib.H5Pset_fill_value(dcpls.id, ts.id, fv_str) >= 0
        h5d.create(h.id, b"Plan Data/FillFStr", ts, h5s.create_simple((2,)), dcpl=dcpls).close()

    orig_fills = (b"\x01\x02\x03", np.array([1, 2], "<i4").tobytes(), b"ABCD", b"hi\x00\x11\x22\x33\x44\x55")
    src = _make_ras_hdf(tmp_path / "src.hdf", extra_setup=lambda h: _add_exotic_fills(h, *orig_fills))
    out = tmp_path / "out.hdf"
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert checker.check(src, out) == []

    # Mutate each exotic fill value one at a time and verify checker catches it
    mutated_cases = [
        ("FillI24", (b"\x09\x02\x03", orig_fills[1], orig_fills[2], orig_fills[3])),
        ("FillArr", (orig_fills[0], np.array([9, 2], "<i4").tobytes(), orig_fills[2], orig_fills[3])),
        ("FillOpq", (orig_fills[0], orig_fills[1], b"WXYZ", orig_fills[3])),
        ("FillFStr", (orig_fills[0], orig_fills[1], orig_fills[2], b"hi\x00\x99\x99\x99\x99\x99")),
    ]
    for ds_name, new_fills in mutated_cases:
        alt_src = _make_ras_hdf(tmp_path / f"alt_{ds_name}.hdf", extra_setup=lambda h, nf=new_fills: _add_exotic_fills(h, *nf))
        alt_out = tmp_path / f"alt_{ds_name}_out.hdf"
        engine.leave_out(alt_src, alt_out, allow_unproven=True)
        findings = checker.check(src, alt_out)
        assert any(ds_name in f for f in findings), f"missed changed fill value on {ds_name}: {findings}"


def test_finding3_original_modified_during_run_is_refused_with_dedicated_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: modifying original during run refuses with HDF_SLIM_SOURCE_CHANGED."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    orig_check = engine._run_independent_check

    def _mutate_src_mid_run(*args: Any, **kwargs: Any) -> Any:
        result = orig_check(*args, **kwargs)
        # Touch mtime + size on original before publish
        with open(src, "ab") as fh:
            fh.write(b"\x00")
        return result

    monkeypatch.setattr(engine, "_run_independent_check", _mutate_src_mid_run)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_SOURCE_CHANGED"
    assert not out.exists()
    assert not out.with_name(out.name + ".partial").exists()
    assert not out.with_name(out.name + ".working").exists()


def test_finding3_source_hashed_during_copy_and_output_hashed_before_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: source SHA-256 comes from copy stream; partial is hashed before check."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    events: list[str] = []

    orig_sha = engine.sha256_file
    orig_check = engine._run_independent_check

    def _tracked_sha(path: Path, *args: Any, **kwargs: Any) -> str:
        events.append(f"sha:{Path(path).name}")
        return orig_sha(path, *args, **kwargs)

    def _tracked_check(*args: Any, **kwargs: Any) -> Any:
        events.append("check")
        return orig_check(*args, **kwargs)

    monkeypatch.setattr(engine, "sha256_file", _tracked_sha)
    monkeypatch.setattr(engine, "_run_independent_check", _tracked_check)

    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["source"]["sha256"] == orig_sha(src)
    assert res["output"]["sha256"] == orig_sha(out)
    # Source was NOT hashed separately via sha256_file (hashed during copy), and partial was hashed BEFORE check
    assert f"sha:{src.name}" not in events
    assert events.index(f"sha:{out.name}.partial") < events.index("check")


def test_finding4_root_tuning_hints_documented() -> None:
    """Finding 4: root group tuning hints limitation is documented in module and leave_out docstrings."""
    for text in (engine.__doc__ or "", engine.leave_out.__doc__ or ""):
        assert "link_phase_change" in text
        assert "est_link_info" in text
    doc = HdfSlim.leave_out.__doc__ or ""
    assert "link_phase_change" in doc
    assert "est_link_info" in doc


def test_finding5_strict_series_identity_rules_in_writer_and_checker(tmp_path: Path) -> None:
    """Finding 5: Location, Rows/Columns, Time/geometry dtypes, and float series enforced in both."""
    # 1. 6.6 series missing Location -> refused by writer AND flagged by checker
    def _drop_loc(h: h5py.File) -> None:
        h5a.delete(h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id, b"Location")

    src_noloc = _make_ras_hdf(tmp_path / "noloc66.hdf", extra_setup=_drop_loc)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src_noloc, tmp_path / "out_noloc.hdf", allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert any("Location" in f for f in checker.check(src_noloc, src_noloc))

    # 2. 5.0.7 series without Location -> allowed in both writer and checker
    def _drop_507_locs(h: h5py.File) -> None:
        for nm in ("Depth", "Face Shear Stress"):
            ds_id = h[f"{SERIES_ROOT}/Area A/{nm}"].id
            for aname in (b"Location", b"Name"):
                if h5a.exists(ds_id, aname):
                    h5a.delete(ds_id, aname)

    src_507 = _make_ras_hdf(
        tmp_path / "v507_noloc.hdf",
        file_version="HEC-RAS 5.0.7 March 2019",
        series_66=("Face Shear Stress",),
        include_depth=True,
        extra_setup=_drop_507_locs,
    )
    out_507 = tmp_path / "v507_out.hdf"
    assert engine.leave_out(src_507, out_507, allow_unproven=True)["status"] == "completed"
    assert checker.check(src_507, out_507) == []

    # 3. Contradictory Rows / Columns attributes -> refused by writer AND checker
    def _bad_rows_attr(h: h5py.File) -> None:
        _write_fixed_str_attr(h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id, b"Rows", b"Cells")

    def _bad_cols_attr(h: h5py.File) -> None:
        _write_fixed_str_attr(h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id, b"Columns", b"Cells")

    # 4. Non-numeric Time axis
    def _str_time(h: h5py.File) -> None:
        del h[TIME_PATH]
        h.create_dataset(TIME_PATH, data=np.array([f"t{i}".encode() for i in range(T)], dtype="S4"))

    # 5. Float face table (must be integer)
    def _float_faces(h: h5py.File) -> None:
        del h[f"{GEOM_2D}/Area A/Faces FacePoint Indexes"]
        h.create_dataset(f"{GEOM_2D}/Area A/Faces FacePoint Indexes", data=np.ones((FACES, 2), dtype="<f4"))

    # 6. Non-numeric cell table
    def _str_cells(h: h5py.File) -> None:
        del h[f"{GEOM_2D}/Area A/Cells Center Coordinate"]
        h.create_dataset(f"{GEOM_2D}/Area A/Cells Center Coordinate", data=np.full((CELLS, 2), b"xy", dtype="S2"))

    # 7. Integer listed series (must be floating-point)
    def _int_series(h: h5py.File) -> None:
        g = h[f"{SERIES_ROOT}/Area A"]
        del g["Face Water Surface"]
        ds = g.create_dataset("Face Water Surface", data=np.ones((T, FACES), dtype="<i4"))
        _write_fixed_str_attr(ds.id, b"Location", b"Faces")

    for label, fn in (
        ("bad_rows_attr", _bad_rows_attr),
        ("bad_cols_attr", _bad_cols_attr),
        ("str_time", _str_time),
        ("float_faces", _float_faces),
        ("str_cells", _str_cells),
        ("int_series", _int_series),
    ):
        s = _make_ras_hdf(tmp_path / f"f5_{label}.hdf", extra_setup=fn)
        assert engine.plan_leave_out(s)["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT", label
        with pytest.raises(engine.HdfLeaveOutError) as e:
            engine.leave_out(s, tmp_path / f"f5_{label}_out.hdf", allow_unproven=True)
        assert e.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT", label
        assert checker.check(s, s), f"checker did not flag {label}"


def test_finding6_strict_release_version_and_bool_allow_unproven(tmp_path: Path) -> None:
    """Finding 6: prerelease File Version strings refused; allow_unproven must be strict bool."""
    for bad_ver in (
        "HEC-RAS 6.6 Beta1",
        "HEC-RAS 6.6 RC2",
        "HEC-RAS 6.6 Preview_2",
        "HEC-RAS 6.6",
        "HEC-RAS 6.6 September 2024 Extra",
    ):
        tag = bad_ver.replace(" ", "_")
        src = _make_ras_hdf(tmp_path / f"ver_{tag}.hdf", file_version=bad_ver)
        plan = engine.plan_leave_out(src)
        assert plan["must_stay_full"] is True, bad_ver
        assert plan["reason_code"] == "HDF_SLIM_UNSUPPORTED_VERSION", bad_ver
        with pytest.raises(engine.HdfLeaveOutError) as exc:
            engine.leave_out(src, tmp_path / f"out_{tag}.hdf", allow_unproven=True)
        assert exc.value.reason_code == "HDF_SLIM_UNSUPPORTED_VERSION", bad_ver
        assert any("File Version" in f for f in checker.check(src, src)), bad_ver

    src_ok = _make_ras_hdf(tmp_path / "ok66.hdf")
    for bad_flag in ("False", "True", 1, 0, None):
        with pytest.raises(engine.HdfLeaveOutError) as exc:
            engine.leave_out(src_ok, tmp_path / "out_flag.hdf", allow_unproven=bad_flag)  # type: ignore[arg-type]
        assert exc.value.reason_code == "HDF_SLIM_INPUT_INVALID", repr(bad_flag)
        assert not (tmp_path / "out_flag.hdf").exists()


def test_publish_with_a_hard_link_as_on_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a rename that keeps existing files: the output is whole or not there, also when unlink fails."""
    monkeypatch.setattr(engine, "_RENAME_KEEPS_EXISTING", False)
    src = _make_ras_hdf(tmp_path / "src.hdf")
    folder = tmp_path / "out"
    folder.mkdir()
    out, man = folder / "out.hdf", folder / "out.json"
    real, refused = os.unlink, []

    def _refuse_once(path: Any, *args: Any, **kwargs: Any) -> None:
        if str(path).endswith("out.hdf.partial") and not refused:
            refused.append(path)
            raise PermissionError(13, "in use")
        real(path, *args, **kwargs)

    monkeypatch.setattr(engine.os, "unlink", _refuse_once)
    with pytest.raises(engine.HdfLeaveOutError) as exc:
        engine.leave_out(src, out, manifest_path=man, allow_unproven=True)
    assert exc.value.reason_code == "HDF_SLIM_IO_ERROR"
    assert refused and list(folder.iterdir()) == []

    engine.leave_out(src, out, manifest_path=man, allow_unproven=True)
    assert sorted(p.name for p in folder.iterdir()) == ["out.hdf", "out.json"]
    assert checker.check(src, out) == []
    partial = folder / "other.partial"
    partial.write_text("new", encoding="utf-8")
    with pytest.raises(FileExistsError):
        engine._publish_exclusive(partial, out)
    assert checker.check(src, out) == []


def test_finding7_unwritable_manifest_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 7: if manifest cannot be written (existing read-only or write OSError), nothing is published."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    man = tmp_path / "readonly_man.json"
    man.write_text("keep", encoding="utf-8")
    os.chmod(man, stat.S_IREAD)
    try:
        with pytest.raises(engine.HdfLeaveOutError) as exc:
            engine.leave_out(src, out, manifest_path=man, allow_unproven=True)
        assert exc.value.reason_code == "HDF_SLIM_OUTPUT_EXISTS"
        assert not out.exists()
        assert not out.with_name(out.name + ".partial").exists()
        assert not out.with_name(out.name + ".working").exists()
        assert man.read_text(encoding="utf-8") == "keep"
    finally:
        os.chmod(man, stat.S_IREAD | stat.S_IWRITE)

    # Also test manifest write OSError when manifest_path does not exist yet -> HDF is NOT published
    out2 = tmp_path / "out2.hdf"
    man2 = tmp_path / "fail_write_man.json"

    def _fail_write_manifest(path: Path, data: bytes, label: str) -> None:
        raise PermissionError("simulated unwritable manifest")

    monkeypatch.setattr(engine, "_write_exclusive_bytes", _fail_write_manifest)
    with pytest.raises(engine.HdfLeaveOutError) as exc2:
        engine.leave_out(src, out2, manifest_path=man2, allow_unproven=True)
    assert exc2.value.reason_code == "HDF_SLIM_IO_ERROR"
    assert not out2.exists()
    assert not man2.exists()
    assert not out2.with_name(out2.name + ".partial").exists()
    assert not out2.with_name(out2.name + ".working").exists()


def test_finding7_interrupt_right_after_partial_claim_and_after_real_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 7: interrupt right after partial claim deletes partial; after real publish keeps output."""
    src = _make_ras_hdf(tmp_path / "src.hdf")

    # 1. Interrupt immediately after claiming <output>.partial
    out1 = tmp_path / "out1.hdf"
    orig_claim = engine._claim_exclusive_file
    calls = {"n": 0}

    def _interrupt_after_first_claim(path: Path, label: str, **kwargs: Any) -> Any:
        claim = orig_claim(path, label, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            assert path.exists()
            raise KeyboardInterrupt("interrupt right after partial claim")
        return claim

    monkeypatch.setattr(engine, "_claim_exclusive_file", _interrupt_after_first_claim)
    with pytest.raises(KeyboardInterrupt):
        engine.leave_out(src, out1, allow_unproven=True)
    assert not out1.exists()
    assert not out1.with_name(out1.name + ".partial").exists()
    monkeypatch.setattr(engine, "_claim_exclusive_file", orig_claim)

    # 2. Interrupt right after real _copy_to_working (not instead of it)
    out2 = tmp_path / "out2.hdf"
    orig_copy = engine._copy_to_working

    def _interrupt_after_real_copy(*args: Any, **kwargs: Any) -> Any:
        orig_copy(*args, **kwargs)
        assert Path(args[1]).stat().st_size == src.stat().st_size
        raise KeyboardInterrupt("interrupt after real copy")

    monkeypatch.setattr(engine, "_copy_to_working", _interrupt_after_real_copy)
    with pytest.raises(KeyboardInterrupt):
        engine.leave_out(src, out2, allow_unproven=True)
    assert not out2.exists()
    assert not out2.with_name(out2.name + ".partial").exists()
    assert not out2.with_name(out2.name + ".working").exists()
    monkeypatch.setattr(engine, "_copy_to_working", orig_copy)

    # 3. Interrupt right after real _publish_exclusive rename -> finished checked file kept and reported
    out3 = tmp_path / "out3.hdf"
    orig_pub = engine._publish_exclusive

    def _interrupt_after_real_publish(partial: Path, target: Path) -> None:
        orig_pub(partial, target)
        assert target.is_file()
        raise KeyboardInterrupt("interrupt after real publish")

    monkeypatch.setattr(engine, "_publish_exclusive", _interrupt_after_real_publish)
    with pytest.raises(KeyboardInterrupt):
        engine.leave_out(src, out3, allow_unproven=True)
    err_text = capsys.readouterr().err
    assert out3.is_file()
    assert not out3.with_name(out3.name + ".partial").exists()
    assert checker.check(src, out3) == []
    assert out3.name in err_text and "kept" in err_text.lower()


def test_finding8_dedicated_single_property_checks_in_checker(tmp_path: Path) -> None:
    """Finding 8: one isolated test per comparison (hard-link swap, link_creation_order, link order, attr order, fill value)."""
    # 1. Hard-link identity swap with identical rc=2 on both objects and identical data
    def _add_two_pairs(h: h5py.File) -> None:
        g = h.create_group("Pairs")
        d1 = g.create_dataset("A1", data=np.array([1, 2, 3], dtype="<i4"))
        g["A2"] = d1
        d2 = g.create_dataset("B1", data=np.array([1, 2, 3], dtype="<i4"))
        g["B2"] = d2

    s_swap = _make_ras_hdf(tmp_path / "swap_s.hdf", extra_setup=_add_two_pairs)
    o_swap = tmp_path / "swap_o.hdf"
    engine.leave_out(s_swap, o_swap, allow_unproven=True)
    with h5py.File(o_swap, "r+") as h:
        g = h["Pairs"]
        del g["A2"]
        del g["B2"]
        g["A2"] = g["B1"]
        g["B2"] = g["A1"]
    assert any("hard-link identity" in f for f in checker.check(s_swap, o_swap))

    # 2. Group link_creation_order flag changed ONLY (children already alphabetical ['a', 'b'])
    def _add_alpha_tracked(h: h5py.File) -> None:
        g = h.create_group("AlphaTracked", track_order=True)
        g.create_dataset("a", data=np.int32(1))
        g.create_dataset("b", data=np.int32(2))

    s_flag = _make_ras_hdf(tmp_path / "flag_s.hdf", extra_setup=_add_alpha_tracked)
    o_flag = tmp_path / "flag_o.hdf"
    engine.leave_out(s_flag, o_flag, allow_unproven=True)
    with h5py.File(o_flag, "r+") as h:
        del h["AlphaTracked"]
        g = h.create_group("AlphaTracked", track_order=False)
        g.create_dataset("a", data=np.int32(1))
        g.create_dataset("b", data=np.int32(2))
    assert any("link_creation_order" in f for f in checker.check(s_flag, o_flag))

    # 3. Tracked link order swapped ONLY (both files track_order=True, same names)
    def _add_link_order(h: h5py.File) -> None:
        g = h.create_group("OrdLinks", track_order=True)
        g.create_dataset("z_child", data=np.int32(1))
        g.create_dataset("a_child", data=np.int32(2))

    s_lo = _make_ras_hdf(tmp_path / "lo_s.hdf", extra_setup=_add_link_order)
    o_lo = tmp_path / "lo_o.hdf"
    engine.leave_out(s_lo, o_lo, allow_unproven=True)
    with h5py.File(o_lo, "r+") as h:
        del h["OrdLinks"]
        g = h.create_group("OrdLinks", track_order=True)
        g.create_dataset("a_child", data=np.int32(2))
        g.create_dataset("z_child", data=np.int32(1))
    assert any("tracked link creation order" in f for f in checker.check(s_lo, o_lo))

    # 4. Tracked attribute order swapped ONLY (both files track_order=True, same attrs)
    def _add_attr_order(h: h5py.File) -> None:
        g = h.create_group("OrdAttrs", track_order=True)
        g.attrs["z_attr"] = np.int32(1)
        g.attrs["a_attr"] = np.int32(2)

    s_ao = _make_ras_hdf(tmp_path / "ao_s.hdf", extra_setup=_add_attr_order)
    o_ao = tmp_path / "ao_o.hdf"
    engine.leave_out(s_ao, o_ao, allow_unproven=True)
    with h5py.File(o_ao, "r+") as h:
        del h["OrdAttrs"]
        g = h.create_group("OrdAttrs", track_order=True)
        g.attrs["a_attr"] = np.int32(2)
        g.attrs["z_attr"] = np.int32(1)
    assert any("tracked attribute creation order" in f for f in checker.check(s_ao, o_ao))

    # 5. Standard float32 fill value changed ONLY
    def _add_fill(h: h5py.File) -> None:
        ds = h.create_dataset("Plan Data/WithFill", shape=(4,), dtype="<f4", fillvalue=-1.0)
        ds[:] = [1.0, 2.0, 3.0, 4.0]

    s_fv = _make_ras_hdf(tmp_path / "fv_s.hdf", extra_setup=_add_fill)
    o_fv = tmp_path / "fv_o.hdf"
    engine.leave_out(s_fv, o_fv, allow_unproven=True)
    with h5py.File(o_fv, "r+") as h:
        del h["Plan Data/WithFill"]
        ds = h.create_dataset("Plan Data/WithFill", shape=(4,), dtype="<f4", fillvalue=-2.0)
        ds[:] = [1.0, 2.0, 3.0, 4.0]
    assert any("WithFill" in f and ("fill value" in f or "DCPL" in f) for f in checker.check(s_fv, o_fv))


def test_finding8_checker_handles_object_kind_swap_and_refuses_disallowed_features(tmp_path: Path) -> None:
    """Finding 8: dataset<->group swap returns finding (no AttributeError); checker refuses filter 32005 etc."""
    src = _make_ras_hdf(tmp_path / "kind_s.hdf")
    out = tmp_path / "kind_o.hdf"
    engine.leave_out(src, out, allow_unproven=True)

    # Replace a dataset with a group
    out_d2g = tmp_path / "kind_d2g.hdf"
    out_d2g.write_bytes(out.read_bytes())
    with h5py.File(out_d2g, "r+") as h:
        del h["Plan Data/ScalarFlag"]
        h.create_group("Plan Data/ScalarFlag")
    findings1 = checker.check(src, out_d2g)
    assert any("ScalarFlag" in f and "object type differs" in f for f in findings1)

    # Replace a group with a dataset
    out_g2d = tmp_path / "kind_g2d.hdf"
    out_g2d.write_bytes(out.read_bytes())
    with h5py.File(out_g2d, "r+") as h:
        del h["Plan Data"]
        h.create_dataset("Plan Data", data=np.int32(1))
    findings2 = checker.check(src, out_g2d)
    assert any("Plan Data" in f and "object type differs" in f for f in findings2)

    # Checker itself refuses unavailable filter 32005, vlen, ref, external storage, and soft links
    def _add_uf(h: h5py.File) -> None:
        dcpl = h5p.create(h5p.DATASET_CREATE)
        dcpl.set_chunk((4,))
        dcpl.set_filter(32005, h5z.FLAG_OPTIONAL, (1,))
        ds = h5d.create(h.id, b"Plan Data/UF", h5t.NATIVE_INT32, h5s.create_simple((4,)), dcpl=dcpl)
        ds.write_direct_chunk((0,), b"\x01\x02\x03\x04" * 4, filter_mask=0)
        ds.close()

    uf_file = _make_ras_hdf(tmp_path / "uf.hdf", extra_setup=_add_uf)
    assert any("filter" in f.lower() for f in checker.check(uf_file, uf_file))

    def _add_vlen(h: h5py.File) -> None:
        h.create_dataset("Plan Data/VL", data=np.array([b"a", b"bc"], dtype=h5py.string_dtype("utf-8")))

    vl_file = _make_ras_hdf(tmp_path / "vl.hdf", extra_setup=_add_vlen)
    assert any("variable-length" in f.lower() for f in checker.check(vl_file, vl_file))

    def _add_ref(h: h5py.File) -> None:
        h.create_dataset("Plan Data/Ref", data=h["Plan Data/ScalarFlag"].ref, dtype=h5py.ref_dtype)

    ref_file = _make_ras_hdf(tmp_path / "ref.hdf", extra_setup=_add_ref)
    assert any("reference" in f.lower() for f in checker.check(ref_file, ref_file))

    ext_bin = tmp_path / "chk_ext.bin"
    ext_bin.write_bytes(b"\x00" * 16)

    def _add_ext(h: h5py.File) -> None:
        h.create_dataset("Plan Data/Ext", shape=(4,), dtype="<i4", external=[(ext_bin.name, 0, 16)])

    ext_file = _make_ras_hdf(tmp_path / "ext.hdf", extra_setup=_add_ext)
    assert any("external storage" in f.lower() for f in checker.check(ext_file, ext_file))

    def _add_soft(h: h5py.File) -> None:
        h["Plan Data/SLink"] = h5py.SoftLink("/Plan Data/ScalarFlag")

    soft_file = _make_ras_hdf(tmp_path / "soft.hdf", extra_setup=_add_soft)
    assert any("non-hard link" in f.lower() for f in checker.check(soft_file, soft_file))


def test_finding9_malformed_inputs_return_coded_refusals_in_plan_and_leave_out(tmp_path: Path) -> None:
    """Finding 9: bad table, 0xff area name, 3-byte series, output '.', and array/opaque fill values."""
    src = _make_ras_hdf(tmp_path / "base.hdf")

    # 1. Table missing dimension_sources -> HDF_SLIM_INPUT_INVALID (no KeyError)
    bad_tbl = tmp_path / "bad_table.json"
    bad_tbl.write_text(
        json.dumps({"schema": engine.TABLE_SCHEMA, "table_version": 1, "series_root": SERIES_ROOT, "versions": {"6.6": {"state": "unproven", "series": []}}}),
        encoding="utf-8",
    )
    with pytest.raises(engine.HdfLeaveOutError) as e1:
        engine.plan_leave_out(src, table_path=bad_tbl)
    assert e1.value.reason_code == "HDF_SLIM_INPUT_INVALID"
    with pytest.raises(engine.HdfLeaveOutError) as e1b:
        engine.leave_out(src, tmp_path / "out1.hdf", allow_unproven=True, table_path=bad_tbl)
    assert e1b.value.reason_code == "HDF_SLIM_INPUT_INVALID"
    assert any("table" in f.lower() for f in checker.check(src, src, table_path=bad_tbl))

    # 2. Area name with byte 0xff -> HDF_SLIM_UNSUPPORTED_LAYOUT (no UnicodeEncodeError)
    def _add_bad_utf8_area(h: h5py.File) -> None:
        sr = h5g.open(h.id, SERIES_ROOT.encode("ascii"))
        ag = h5g.create(sr, b"Area_\xff")
        ds = h5d.create(ag, b"Face Water Surface", h5t.NATIVE_FLOAT, h5s.create_simple((T, FACES)))
        _write_fixed_str_attr(ds, b"Location", b"Faces")
        ds.close()
        ag.close()
        sr.close()

    src_ff = _make_ras_hdf(tmp_path / "bad_utf8.hdf", extra_setup=_add_bad_utf8_area)
    p_ff = engine.plan_leave_out(src_ff)
    assert p_ff["must_stay_full"] is True and p_ff["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    with pytest.raises(engine.HdfLeaveOutError) as e2:
        engine.leave_out(src_ff, tmp_path / "out_ff.hdf", allow_unproven=True)
    assert e2.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert any("utf-8" in f.lower() for f in checker.check(src_ff, src_ff))

    # 3. Listed series of a 3-byte integer type -> HDF_SLIM_UNSUPPORTED_LAYOUT (no TypeError)
    def _add_i24_series(h: h5py.File) -> None:
        del h[f"{SERIES_ROOT}/Area A/Face Water Surface"]
        t3 = h5t.STD_I32LE.copy()
        t3.set_size(3)
        ag = h5g.open(h.id, f"{SERIES_ROOT}/Area A".encode("ascii"))
        ds = h5d.create(ag, b"Face Water Surface", t3, h5s.create_simple((T, FACES)))
        _write_fixed_str_attr(ds, b"Location", b"Faces")
        ds.close()
        ag.close()

    src_i24 = _make_ras_hdf(tmp_path / "i24_series.hdf", extra_setup=_add_i24_series)
    p_i24 = engine.plan_leave_out(src_i24)
    assert p_i24["must_stay_full"] is True and p_i24["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    with pytest.raises(engine.HdfLeaveOutError) as e3:
        engine.leave_out(src_i24, tmp_path / "out_i24.hdf", allow_unproven=True)
    assert e3.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # 4. Output '.' -> HDF_SLIM_INPUT_INVALID (no ValueError) in API and CLI
    with pytest.raises(engine.HdfLeaveOutError) as e4:
        engine.leave_out(src, Path("."), allow_unproven=True)
    assert e4.value.reason_code == "HDF_SLIM_INPUT_INVALID"
    assert engine.main([str(src), ".", "--allow-unproven"]) == 2


def test_sibling_edge_cases_from_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sibling edge cases: len-1 Location, reserved names, non-bool hash_source, partial tamper, rollback."""
    # 1. Location as 1D length-1 fixed string is accepted (per HdfResultsMesh.py); length-2 is refused
    def _loc_len1(h: h5py.File) -> None:
        ds_id = h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id
        h5a.delete(ds_id, b"Location")
        tid = h5t.C_S1.copy()
        tid.set_size(5)
        tid.set_strpad(h5t.STR_NULLPAD)
        sid = h5s.create_simple((1,))
        aid = h5a.create(ds_id, b"Location", tid, sid)
        aid.write(np.frombuffer(b"Faces", dtype=np.uint8), mtype=tid)
        aid.close()

    s_len1 = _make_ras_hdf(tmp_path / "loc1.hdf", extra_setup=_loc_len1)
    o_len1 = tmp_path / "loc1_out.hdf"
    assert engine.leave_out(s_len1, o_len1, allow_unproven=True)["status"] == "completed"
    assert checker.check(s_len1, o_len1) == []

    def _loc_len2(h: h5py.File) -> None:
        ds_id = h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id
        h5a.delete(ds_id, b"Location")
        tid = h5t.C_S1.copy()
        tid.set_size(5)
        tid.set_strpad(h5t.STR_NULLPAD)
        sid = h5s.create_simple((2,))
        aid = h5a.create(ds_id, b"Location", tid, sid)
        aid.write(np.frombuffer(b"FacesFaces", dtype=np.uint8), mtype=tid)
        aid.close()

    s_len2 = _make_ras_hdf(tmp_path / "loc2.hdf", extra_setup=_loc_len2)
    assert engine.plan_leave_out(s_len2)["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"

    # 2. Reserved Windows device names & non-bool hash_source refused with HDF_SLIM_INPUT_INVALID
    src = _make_ras_hdf(tmp_path / "audit_src.hdf")
    for bad in ("NUL.hdf", "CON.json"):
        with pytest.raises(engine.HdfLeaveOutError) as e_res:
            engine.leave_out(src, tmp_path / bad, allow_unproven=True)
        assert e_res.value.reason_code == "HDF_SLIM_INPUT_INVALID"
    with pytest.raises(engine.HdfLeaveOutError) as e_hs:
        engine.leave_out(src, tmp_path / "hs.hdf", allow_unproven=True, hash_source="False")  # type: ignore[arg-type]
    assert e_hs.value.reason_code == "HDF_SLIM_INPUT_INVALID"

    # 3. Partial modified during independent check (non-Windows path) -> refused with HDF_SLIM_VERIFY_FAILED
    monkeypatch.setattr(engine, "_USE_WINDOWS_GUARDS", False)
    orig_chk = engine._run_independent_check

    def _tamper_partial(s: Path, p: Path, tp: Any) -> list[str]:
        res = orig_chk(s, p, tp)
        with open(p, "ab") as fh:
            fh.write(b"\x00")
        return res

    monkeypatch.setattr(engine, "_run_independent_check", _tamper_partial)
    out_tp = tmp_path / "tamper_out.hdf"
    with pytest.raises(engine.HdfLeaveOutError) as e_tp:
        engine.leave_out(src, out_tp, allow_unproven=True)
    assert e_tp.value.reason_code == "HDF_SLIM_VERIFY_FAILED"
    assert not out_tp.exists()
    assert not out_tp.with_name(out_tp.name + ".partial").exists()
    monkeypatch.setattr(engine, "_run_independent_check", orig_chk)
    monkeypatch.setattr(engine, "_USE_WINDOWS_GUARDS", os.name == "nt")

    # 4. Manifest published then HDF publish hits FileExistsError -> manifest rolled back too
    out_rb = tmp_path / "rb_out.hdf"
    man_rb = tmp_path / "rb_man.json"
    orig_pub = engine._publish_exclusive

    def _race_second_publish(partial: Path, target: Path) -> None:
        if target == out_rb:
            out_rb.write_bytes(b"raced")
        orig_pub(partial, target)

    monkeypatch.setattr(engine, "_publish_exclusive", _race_second_publish)
    with pytest.raises(engine.HdfLeaveOutError) as e_rb:
        engine.leave_out(src, out_rb, manifest_path=man_rb, allow_unproven=True)
    assert e_rb.value.reason_code == "HDF_SLIM_OUTPUT_EXISTS"
    assert out_rb.read_bytes() == b"raced"
    assert not man_rb.exists()
    assert not out_rb.with_name(out_rb.name + ".partial").exists()
    assert not man_rb.with_name(man_rb.name + ".partial").exists()


# ---------------------------------------------------------------------------
# 7. Round-3 regression tests (temp-file guards, post-check freeze, Name attr, reverse hard-link guard)
# ---------------------------------------------------------------------------


def test_r3_temp_file_substitution_blocked_on_windows_for_partial_and_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point 1 (Windows): second thread cannot unlink/replace .partial or .working with hard link to source."""
    if os.name != "nt":
        pytest.skip("Windows share-mode guard test")

    # 1a. Attack .partial during _copy_to_working
    src1 = _make_ras_hdf(tmp_path / "src1.hdf")
    src1_sha = engine.sha256_file(src1)
    out1 = tmp_path / "out1.hdf"
    partial1 = out1.with_name(out1.name + ".partial")
    attack1_err: list[BaseException | None] = [None]
    orig_copy = engine._copy_to_working

    def _copy_with_partial_attack(*args: Any, **kwargs: Any) -> Any:
        done = threading.Event()

        def _attacker() -> None:
            try:
                partial1.unlink()
                os.link(src1, partial1)
            except BaseException as exc:  # noqa: BLE001
                attack1_err[0] = exc
            finally:
                done.set()

        t = threading.Thread(target=_attacker)
        t.start()
        assert done.wait(timeout=10)
        t.join(timeout=10)
        return orig_copy(*args, **kwargs)

    monkeypatch.setattr(engine, "_copy_to_working", _copy_with_partial_attack)
    res1 = engine.leave_out(src1, out1, allow_unproven=True)
    assert res1["status"] == "completed"
    assert isinstance(attack1_err[0], PermissionError), f"expected PermissionError blocking partial unlink, got {attack1_err[0]!r}"
    assert engine.sha256_file(src1) == src1_sha
    assert checker.check(src1, out1) == []
    monkeypatch.setattr(engine, "_copy_to_working", orig_copy)

    # 1b. Attack .working right before _unlink_listed_series
    src2 = _make_ras_hdf(tmp_path / "src2.hdf")
    src2_sha = engine.sha256_file(src2)
    out2 = tmp_path / "out2.hdf"
    work2 = out2.with_name(out2.name + ".working")
    attack2_err: list[BaseException | None] = [None]
    orig_unlink = engine._unlink_listed_series

    def _unlink_with_working_attack(*args: Any, **kwargs: Any) -> Any:
        done = threading.Event()

        def _attacker() -> None:
            try:
                work2.unlink()
                os.link(src2, work2)
            except BaseException as exc:  # noqa: BLE001
                attack2_err[0] = exc
            finally:
                done.set()

        t = threading.Thread(target=_attacker)
        t.start()
        assert done.wait(timeout=10)
        t.join(timeout=10)
        return orig_unlink(*args, **kwargs)

    monkeypatch.setattr(engine, "_unlink_listed_series", _unlink_with_working_attack)
    res2 = engine.leave_out(src2, out2, allow_unproven=True)
    assert res2["status"] == "completed"
    assert isinstance(attack2_err[0], PermissionError), f"expected PermissionError blocking working unlink, got {attack2_err[0]!r}"
    assert engine.sha256_file(src2) == src2_sha
    assert checker.check(src2, out2) == []


def test_r3_non_windows_identity_check_refuses_substituted_temp_and_protects_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point 1 (non-Windows path): identity check catches swapped .partial/.working and cleanup skips foreign files."""
    monkeypatch.setattr(engine, "_USE_WINDOWS_GUARDS", False, raising=False)

    # A. Substitute .partial during _copy_to_working -> refused before ACC_TRUNC; src untouched; foreign partial NOT unlinked
    src_a = _make_ras_hdf(tmp_path / "src_a.hdf")
    src_a_sha = engine.sha256_file(src_a)
    out_a = tmp_path / "out_a.hdf"
    partial_a = out_a.with_name(out_a.name + ".partial")
    orig_copy = engine._copy_to_working

    def _swap_partial(*args: Any, **kwargs: Any) -> Any:
        res = orig_copy(*args, **kwargs)
        done = threading.Event()

        def _attacker() -> None:
            partial_a.unlink()
            os.link(src_a, partial_a)
            done.set()

        t = threading.Thread(target=_attacker)
        t.start()
        assert done.wait(timeout=10)
        t.join(timeout=10)
        return res

    monkeypatch.setattr(engine, "_copy_to_working", _swap_partial)
    with pytest.raises(engine.HdfLeaveOutError) as exc_a:
        engine.leave_out(src_a, out_a, allow_unproven=True)
    assert exc_a.value.reason_code == "HDF_SLIM_VERIFY_FAILED"
    assert engine.sha256_file(src_a) == src_a_sha
    assert not out_a.exists()
    assert partial_a.exists() and partial_a.samefile(src_a)
    partial_a.unlink()
    monkeypatch.setattr(engine, "_copy_to_working", orig_copy)

    # B. Substitute .working right after copy -> refused before unlinking series; src untouched; foreign working NOT unlinked
    src_b = _make_ras_hdf(tmp_path / "src_b.hdf")
    src_b_sha = engine.sha256_file(src_b)
    out_b = tmp_path / "out_b.hdf"
    work_b = out_b.with_name(out_b.name + ".working")

    def _swap_working(*args: Any, **kwargs: Any) -> Any:
        res = orig_copy(*args, **kwargs)
        done = threading.Event()

        def _attacker() -> None:
            work_b.unlink()
            os.link(src_b, work_b)
            done.set()

        t = threading.Thread(target=_attacker)
        t.start()
        assert done.wait(timeout=10)
        t.join(timeout=10)
        return res

    monkeypatch.setattr(engine, "_copy_to_working", _swap_working)
    with pytest.raises(engine.HdfLeaveOutError) as exc_b:
        engine.leave_out(src_b, out_b, allow_unproven=True)
    assert exc_b.value.reason_code == "HDF_SLIM_VERIFY_FAILED"
    assert engine.sha256_file(src_b) == src_b_sha
    assert not out_b.exists()
    assert work_b.exists() and work_b.samefile(src_b)
    work_b.unlink()
    monkeypatch.setattr(engine, "_copy_to_working", orig_copy)

    # C. Substitute .partial right after independent check with a foreign file of matching size+mtime -> refused before publish
    src_c = _make_ras_hdf(tmp_path / "src_c.hdf")
    out_c = tmp_path / "out_c.hdf"
    partial_c = out_c.with_name(out_c.name + ".partial")
    decoy_c = tmp_path / "decoy_c.hdf"
    orig_chk = engine._run_independent_check

    def _swap_after_check(*args: Any, **kwargs: Any) -> Any:
        res = orig_chk(*args, **kwargs)
        st = os.stat(partial_c)
        decoy_c.write_bytes(b"\x00" * st.st_size)
        os.utime(decoy_c, ns=(st.st_atime_ns, st.st_mtime_ns))
        partial_c.unlink()
        os.link(decoy_c, partial_c)
        return res

    monkeypatch.setattr(engine, "_run_independent_check", _swap_after_check)
    with pytest.raises(engine.HdfLeaveOutError) as exc_c:
        engine.leave_out(src_c, out_c, allow_unproven=True)
    assert exc_c.value.reason_code == "HDF_SLIM_VERIFY_FAILED"
    assert not out_c.exists()
    assert partial_c.exists() and partial_c.samefile(decoy_c)
    partial_c.unlink()


def test_r3_partial_modification_after_check_with_restored_mtime_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point 2 (Windows): second thread cannot modify .partial in-place after check even with mtime restore."""
    if os.name != "nt":
        pytest.skip("Windows read-only guard test")

    src = _make_ras_hdf(tmp_path / "src_freeze.hdf")
    out = tmp_path / "out_freeze.hdf"
    partial = out.with_name(out.name + ".partial")
    attack_err: list[BaseException | None] = [None]
    orig_chk = engine._run_independent_check

    def _tamper_after_check(*args: Any, **kwargs: Any) -> Any:
        findings = orig_chk(*args, **kwargs)
        done = threading.Event()

        def _attacker() -> None:
            try:
                st = os.stat(partial)
                with open(partial, "r+b") as fh:
                    fh.seek(0)
                    b0 = fh.read(1)
                    fh.seek(0)
                    fh.write(bytes([b0[0] ^ 0xFF]))
                os.utime(partial, ns=(st.st_atime_ns, st.st_mtime_ns))
            except BaseException as exc:  # noqa: BLE001
                attack_err[0] = exc
            finally:
                done.set()

        t = threading.Thread(target=_attacker)
        t.start()
        assert done.wait(timeout=10)
        t.join(timeout=10)
        return findings

    monkeypatch.setattr(engine, "_run_independent_check", _tamper_after_check)
    res = engine.leave_out(src, out, allow_unproven=True)
    assert res["status"] == "completed"
    assert isinstance(attack_err[0], PermissionError), f"expected PermissionError blocking post-check write, got {attack_err[0]!r}"
    assert checker.check(src, out) == []
    assert engine.sha256_file(out) == res["output"]["sha256"]


def test_r3_stored_name_mismatch_and_missing_name_refused_in_writer_and_checker(tmp_path: Path) -> None:
    """Point 3: renamed series (Name=Velocity under Face Water Surface) and missing Name on 6.6 refused by both."""
    # 1. Face Velocity renamed to Face Water Surface: Location=Faces matches, but Name=Velocity contradicts table
    def _renamed_velocity(h: h5py.File) -> None:
        ds_id = h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id
        if h5a.exists(ds_id, b"Name"):
            h5a.delete(ds_id, b"Name")
        _write_fixed_str_attr(ds_id, b"Name", b"Velocity", strpad=h5t.STR_NULLTERM)

    src_ren = _make_ras_hdf(tmp_path / "renamed_vel.hdf", extra_setup=_renamed_velocity)
    plan_ren = engine.plan_leave_out(src_ren)
    assert plan_ren["must_stay_full"] is True
    assert plan_ren["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    with pytest.raises(engine.HdfLeaveOutError) as exc_ren:
        engine.leave_out(src_ren, tmp_path / "out_ren.hdf", allow_unproven=True)
    assert exc_ren.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert any("Name" in f for f in checker.check(src_ren, src_ren))

    # 2. Missing Name attribute on 6.6 series -> refused by writer and flagged by checker
    def _missing_name(h: h5py.File) -> None:
        ds_id = h[f"{SERIES_ROOT}/Area A/Face Water Surface"].id
        if h5a.exists(ds_id, b"Name"):
            h5a.delete(ds_id, b"Name")

    src_miss = _make_ras_hdf(tmp_path / "missing_name66.hdf", extra_setup=_missing_name)
    assert engine.plan_leave_out(src_miss)["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    with pytest.raises(engine.HdfLeaveOutError) as exc_miss:
        engine.leave_out(src_miss, tmp_path / "out_miss.hdf", allow_unproven=True)
    assert exc_miss.value.reason_code == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert any("Name" in f for f in checker.check(src_miss, src_miss))

    # 3. 5.0.7 with no attributes at all on Depth / Face Shear Stress -> allowed by both
    def _strip_507_attrs(h: h5py.File) -> None:
        for nm in ("Depth", "Face Shear Stress"):
            ds_id = h[f"{SERIES_ROOT}/Area A/{nm}"].id
            for aname in (b"Location", b"Name"):
                if h5a.exists(ds_id, aname):
                    h5a.delete(ds_id, aname)

    src_507 = _make_ras_hdf(
        tmp_path / "v507_noattrs.hdf",
        file_version="HEC-RAS 5.0.7 March 2019",
        series_66=("Face Shear Stress",),
        include_depth=True,
        extra_setup=_strip_507_attrs,
    )
    out_507 = tmp_path / "v507_noattrs_out.hdf"
    assert engine.leave_out(src_507, out_507, allow_unproven=True)["status"] == "completed"
    assert checker.check(src_507, out_507) == []

    # 4. 5.0.7 with a contradicting Name=Velocity on Face Shear Stress -> refused by both
    def _bad_507_name(h: h5py.File) -> None:
        _strip_507_attrs(h)
        _write_fixed_str_attr(h[f"{SERIES_ROOT}/Area A/Face Shear Stress"].id, b"Name", b"Velocity")

    src_507_bad = _make_ras_hdf(
        tmp_path / "v507_badname.hdf",
        file_version="HEC-RAS 5.0.7 March 2019",
        series_66=("Face Shear Stress",),
        include_depth=True,
        extra_setup=_bad_507_name,
    )
    assert engine.plan_leave_out(src_507_bad)["reason_code"] == "HDF_SLIM_UNSUPPORTED_LAYOUT"
    assert any("Name" in f for f in checker.check(src_507_bad, src_507_bad))


def test_r3_reverse_hard_link_guard_specifically_tested(tmp_path: Path) -> None:
    """Point 4: explicitly asserts 'hard-link identity merged' (o_caddr in o_to_s) with identical rc=2."""
    def _add_two_pairs_ab_cd(h: h5py.File) -> None:
        g = h.create_group("RevPairs")
        d1 = g.create_dataset("A1", data=np.array([7, 8, 9], dtype="<i4"))
        d2 = g.create_dataset("B1", data=np.array([7, 8, 9], dtype="<i4"))
        g["C_a2"] = d1
        g["D_b2"] = d2

    src = _make_ras_hdf(tmp_path / "rev_src.hdf", extra_setup=_add_two_pairs_ab_cd)
    out = tmp_path / "rev_out.hdf"
    engine.leave_out(src, out, allow_unproven=True)
    assert checker.check(src, out) == []

    # Re-wire so every dataset keeps rc=2 and identical data, while B1 merges onto A1's object in output
    with h5py.File(out, "r+") as h:
        g = h["RevPairs"]
        del g["B1"]
        del g["C_a2"]
        g["B1"] = g["A1"]
        g["C_a2"] = g["D_b2"]

    findings = checker.check(src, out)
    assert any("hard-link identity merged" in f for f in findings), findings
    assert any("hard-link identity split" in f for f in findings), findings


def test_r3_windows_no_hardlink_fallback_and_copy_uses_claimed_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows fallback when drive lacks hard links; non-Windows copy writes through claimed fd."""
    src = _make_ras_hdf(tmp_path / "fb_src.hdf")

    # 1. Windows hard-link unsupported fallback -> releases guard, checks identity, renames
    if os.name == "nt":
        out_fb = tmp_path / "fb_out.hdf"

        def _no_hardlinks(*args: Any, **kwargs: Any) -> None:
            err = OSError(errno.EOPNOTSUPP, "hard links unsupported")
            err.winerror = 50  # ERROR_NOT_SUPPORTED
            raise err

        monkeypatch.setattr(engine.os, "link", _no_hardlinks)
        res = engine.leave_out(src, out_fb, allow_unproven=True)
        assert res["status"] == "completed"
        assert checker.check(src, out_fb) == []
        assert not out_fb.with_name(out_fb.name + ".partial").exists()
        monkeypatch.setattr(engine.os, "link", os.link)

    # 2. Non-Windows path: _copy_to_working writes through claimed fd (never reopens work by name)
    monkeypatch.setattr(engine, "_USE_WINDOWS_GUARDS", False)
    src_fd = _make_ras_hdf(tmp_path / "fd_src.hdf")
    src_fd_sha = engine.sha256_file(src_fd)
    out_fd = tmp_path / "fd_out.hdf"
    work_fd = out_fd.with_name(out_fd.name + ".working")
    orig_copy = engine._copy_to_working
    orig_fdopen = engine.os.fdopen
    used_fd: list[int] = []

    def _track_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
        used_fd.append(fd)
        return orig_fdopen(fd, *args, **kwargs)

    def _check_claimed_fd(*args: Any, **kwargs: Any) -> Any:
        claims = engine._active_claims()
        assert claims is not None and claims[work_fd].fd is not None
        expected = claims[work_fd].fd
        res = orig_copy(*args, **kwargs)
        assert expected in used_fd
        assert claims[work_fd].fd is None
        return res

    monkeypatch.setattr(engine.os, "fdopen", _track_fdopen)
    monkeypatch.setattr(engine, "_copy_to_working", _check_claimed_fd)
    res_fd = engine.leave_out(src_fd, out_fd, allow_unproven=True)
    assert res_fd["status"] == "completed"
    assert engine.sha256_file(src_fd) == src_fd_sha
    assert checker.check(src_fd, out_fd) == []
    monkeypatch.setattr(engine.os, "fdopen", orig_fdopen)
    monkeypatch.setattr(engine, "_copy_to_working", orig_copy)

    # 3. Table missing stored_name is refused by both engine and checker
    bad_tbl = tmp_path / "no_stored_name.json"
    bad_tbl.write_text(
        json.dumps(
            {
                "schema": engine.TABLE_SCHEMA,
                "table_version": 1,
                "series_root": SERIES_ROOT,
                "dimension_sources": {
                    "rows": TIME_PATH,
                    "cells": f"{GEOM_2D}/{{area}}/Cells Center Coordinate",
                    "faces": f"{GEOM_2D}/{{area}}/Faces FacePoint Indexes",
                },
                "versions": {"6.6": {"state": "unproven", "series": [{"name": "Face Water Surface", "columns": "faces"}]}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(engine.HdfLeaveOutError) as e_tbl:
        engine.plan_leave_out(src_fd, table_path=bad_tbl)
    assert e_tbl.value.reason_code == "HDF_SLIM_INPUT_INVALID"
    assert any("table" in f.lower() for f in checker.check(src_fd, out_fd, table_path=bad_tbl))

    # 4. Docs mention source.sha256 meaning and non-Windows limitation
    for text in (engine.__doc__ or "", engine.leave_out.__doc__ or "", HdfSlim.leave_out.__doc__ or ""):
        norm = " ".join(text.lower().split())
        assert "source.sha256" in norm
        assert "non-windows" in norm or "other systems" in norm
