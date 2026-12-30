"""Tests for HDF5 leave-out slimming and its independent check.

Builds small synthetic HEC-RAS-like HDF5 files with h5py and numpy only; no HEC-RAS
installation or external fixtures are needed.
"""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pytest
from h5py import h5a, h5d, h5g, h5o, h5p, h5s, h5t, h5z

from ras_commander.hdf import _hdf_leave_out_check as checker
from ras_commander.hdf import _hdf_leave_out_engine as engine

try:
    from ras_commander.hdf.HdfSlim import HdfSlim, HdfSlimError
except Exception:  # pragma: no cover - namespace-only checkout without full package
    HdfSlim = None  # type: ignore[assignment]
    HdfSlimError = engine.HdfLeaveOutError  # type: ignore[assignment]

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
                loc = b"Cells" if name in cell_names else b"Faces"
                _write_fixed_str_attr(ds.id, b"Location", loc, strpad=h5t.STR_NULLTERM)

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
        "_publish_exclusive",
    ],
)
def test_interruption_at_each_step_leaves_no_artifacts_and_source_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_name: str
) -> None:
    """Interruption at each step leaves no output, partial or working file; original untouched."""
    src = _make_ras_hdf(tmp_path / "src.hdf")
    out = tmp_path / "out.hdf"
    before_sha = engine.sha256_file(src)
    orig_fn = getattr(engine, hook_name)

    def _interrupt(*args: Any, **kwargs: Any) -> Any:
        if hook_name == "_copy_to_working":
            # Simulate partial copy before interruption
            Path(args[1]).write_bytes(b"half-written")
            raise KeyboardInterrupt("simulated interrupt")
        if hook_name == "_publish_exclusive":
            raise KeyboardInterrupt("simulated interrupt")
        orig_fn(*args, **kwargs)
        raise KeyboardInterrupt("simulated interrupt after step work")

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

    # With --allow-unproven -> exit 0
    p_ok = subprocess.run(
        [sys.executable, str(writer_py), str(src), str(out), "--manifest", str(man), "--allow-unproven"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert p_ok.returncode == 0
    assert json.loads(man.read_text(encoding="utf-8"))["reason_code"] == "HDF_SLIM_VERIFIED"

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


@pytest.mark.skipif(HdfSlim is None, reason="HdfSlim class not importable in standalone mode")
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
