"""Keep a native 2D mesh through a change of HEC-RAS release."""

import importlib
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from datetime import datetime
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import GeomStorage, RasExamples, RasPreprocess, fast_hdf, init_ras_project
from ras_commander._geometry_exclusion import GeometryExclusion, acquire_launch_gate
from ras_commander.geom._mesh_lock import _matches_ring
from ras_commander.geom._preprocess_contract import AREA, CELL_PRODUCTS, FACE_PRODUCTS
from test_geom_preprocessor_contract import products
from test_raspreprocess_gridded_precipitation import _seed_project


def _pair(folder, encoding="cp1252", ending="\r\n"):
    geom = folder / "fixture.g03"
    hdf = folder / "fixture.g03.hdf"
    ring = [(0., 0.), (1., 0.), (1., 1.), (0., 0.)]
    lines = ["Geom Title=fixture", "BEGIN DESCRIPTION:", "Café", "2D Locked=0", "END DESCRIPTION:"]
    for name in ("Synthetic", "Second"):
        lines += [
            f"Storage Area={name},0,0", "Storage Area Surface Line= 4",
            *(f"{x:16}{y:16}                " for x, y in ring),
            "Storage Area Is2D=-1", "Storage Area 2D Points= 2",
            "".join(f"{v:16}" for v in (0.2, 0.2, 0.6, 0.6)),
            "Storage Area 2D PointsPerimeterTime=01Jan2022 01:00:00",
            "Storage Area Mannings=0.0300",
        ]
    geom.write_bytes(ending.join(lines).encode(encoding))
    with h5py.File(hdf, "w") as f:
        c = f.create_group(AREA)
        f["Geometry"].attrs["Title"] = b"fixture"
        stamp = datetime.fromtimestamp(geom.stat().st_mtime).strftime("%d%b%Y %H:%M:%S")
        f["Geometry"].attrs["Geometry Time"] = stamp
        table = c.create_dataset("Attributes", data=np.array(
            [(b"Second", 2, 0.04), (b"Synthetic", 2, 0.08)],
            dtype=[("Name", "S16"), ("Cell Count", "i4"), ("Mann", "f4")],
        ))
        table.attrs["units"] = np.bytes_("test")
        c["Cell Info"] = [[0, 2], [2, 2]]
        c["Cell Points"] = [[0.2, 0.2], [0.6, 0.6]] * 2
        c["Polygon Info"] = [[0, 4, 0, 1], [4, 4, 1, 1]]
        c["Polygon Points"] = ring * 2
    products(hdf)
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        c["Synthetic"].attrs["Data Date"] = b"01Jan2022 01:00:00"
        c["Synthetic/Perimeter"] = ring[::-1]
        c.copy("Synthetic", "Second")
    return geom, hdf


def _tables(path, group):
    with h5py.File(path) as f:
        data = {}
        def collect(name, obj):
            if isinstance(obj, h5py.Dataset):
                data[name] = fast_hdf.read_dataset(obj)
        f[group].visititems(collect)
        return data


def _bytes(pair):
    return tuple(p.read_bytes() if p.exists() else None for p in pair)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("encoding,ending", [("cp1252", "\r\n"), ("utf-8", "\n")])
def test_named_then_all_areas(tmp_path, encoding, ending):
    geom, hdf = pair = _pair(tmp_path, encoding, ending)
    original = _bytes(pair)
    before = _tables(hdf, AREA)
    assert GeomStorage.lock_2d_mesh(str(geom), "Synthetic") == geom
    backup, = tmp_path.glob("*.bak")
    assert _bytes([backup / p.name for p in pair]) == original
    key = b"Storage Area Is2D=-1"
    assert geom.read_bytes() == original[0].replace(key, key + ending.encode() + b"2D Locked=-1", 1)
    with h5py.File(hdf) as f:
        assert fast_hdf.read_attr(f[AREA + "/Attributes"], "units") == b"test"
    after = _tables(hdf, AREA)
    attrs = after.pop("Attributes")
    old = before.pop("Attributes")
    assert attrs.dtype.names == ("Name", "Locked", "Cell Count", "Mann")
    assert attrs["Locked"].tolist() == [0, 1]
    for name in old.dtype.names:
        np.testing.assert_array_equal(attrs[name], old[name])
    assert before.keys() == after.keys()
    for key in before:
        np.testing.assert_array_equal(before[key], after[key])
    GeomStorage.lock_2d_mesh(geom)
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == [1, 1]
    locked = _bytes(pair)
    GeomStorage.lock_2d_mesh(geom, ["Synthetic", "Second"])
    assert _bytes(pair) == locked
    assert len(list(tmp_path.glob("*.bak"))) == 2


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("offset", [-86400, 86400, None], ids=["older", "newer", "missing"])
def test_file_time_does_not_identify_mesh(tmp_path, offset):
    geom, hdf = _pair(tmp_path)
    if offset is None:
        with h5py.File(hdf, "r+") as f:
            del f["Geometry"].attrs["Geometry Time"]
    else:
        changed = geom.stat().st_mtime + offset
        os.utime(geom, (changed, changed))
    stamp = geom.stat().st_mtime_ns
    GeomStorage.lock_2d_mesh(geom)
    assert geom.stat().st_mtime_ns == stamp
    assert geom.read_bytes().count(b"2D Locked=-1") == 2
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == [1, 1]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("date,warning", [(" 01JAN2022   01:00:00 ", False), ("02Jan2022 01:00:00", True)])
def test_area_date_is_advisory_after_coordinate_checks(tmp_path, date, warning, caplog):
    geom, hdf = _pair(tmp_path)
    with h5py.File(hdf, "r+") as f:
        f[AREA + "/Synthetic"].attrs["Data Date"] = date
    GeomStorage.lock_2d_mesh(geom)
    assert ("Points and perimeter dates differ" in caplog.text) == warning


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("link", ["Rivière", b"Rivi\xe8re"])
def test_accented_area_name(tmp_path, link):
    geom, hdf = _pair(tmp_path)
    geom.write_bytes(geom.read_bytes().replace(b"Synthetic", b"Rivi\xe8re"))
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        c["Attributes"]["Name"] = [b"Second", b"Rivi\xe8re"]
        c[link] = c["Synthetic"]
        del c["Synthetic"]
    GeomStorage.lock_2d_mesh(geom, "Rivière")
    assert b"Storage Area=Rivi\xe8re" in geom.read_bytes()
    with h5py.File(hdf) as f:
        assert fast_hdf.read_typed(f[AREA + "/Attributes"])["Locked"].tolist() == [0, 1]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("units", ["US Customary", "SI Units"])
@pytest.mark.parametrize("delta,accepted", [
    (1e-8, True), (9.99e-7, True), (1.001e-6, False), (1e-5, False), (0.01, False),
])
@pytest.mark.parametrize("outline", [False, True])
def test_text_rounding(tmp_path, units, delta, accepted, outline):
    geom, hdf = pair = _pair(tmp_path)
    with h5py.File(hdf, "r+") as f:
        f.attrs["Units System"] = np.bytes_(units)
    value = 1.0 if outline else 0.2
    geom.write_bytes(geom.read_bytes().replace(
        f"{value:16}".encode(), f"{value + delta:16.10f}".encode(), 1,
    ))
    before = _bytes(pair)
    if not accepted:
        with pytest.raises(ValueError, match="Perimeter" if outline else "Computation points"):
            GeomStorage.lock_2d_mesh(geom, "Synthetic")
        assert _bytes(pair) == before
        return
    tables = _tables(hdf, AREA)
    GeomStorage.lock_2d_mesh(geom, "Synthetic")
    assert geom.read_bytes().replace(b"2D Locked=-1\r\n", b"") == before[0]
    after = _tables(hdf, AREA)
    for key in tables.keys() - {"Attributes"}:
        np.testing.assert_array_equal(tables[key], after[key])


@pytest.mark.synthetic_hdf_layout
def test_negative_eight_digit_coordinates_round_to_six_decimals(tmp_path):
    geom, hdf = _pair(tmp_path)
    offset = [-14_000_000.0000004, 0.]
    with h5py.File(hdf, "r+") as f:
        group = f[AREA]
        for key in ("Cell Points", "Polygon Points"):
            group[key][...] += offset
        for name in ("Synthetic", "Second"):
            for key in ("Cells Center Coordinate", "FacePoints Coordinate", "Perimeter"):
                group[name][key][...] += offset
    text = geom.read_bytes()
    for x, y in ((0., 0.), (1., 0.), (1., 1.), (0.2, 0.2), (0.6, 0.6)):
        text = text.replace(f"{x:16}{y:16}".encode(), f"{x + offset[0]:16.6f}{y:16}".encode())
    geom.write_bytes(text)
    GeomStorage.lock_2d_mesh(geom)


@pytest.mark.parametrize("tail", [
    [(2, 2), (2, 4), (4, 4), (4, 2), (2, 2), (0, 0), (-5, 0), (-5, -5), (0, 0)],
    [(2, 2), (0, 0)],
    [(np.nan, 2), (0, 0)],
], ids=["figure-eight-with-hole", "cut-without-hole", "nan"])
def test_invalid_outline(tail):
    ring = np.array([(0., 0.), (10., 0.), (10., 10.), (0., 10.), (0., 0.), *tail])
    other = ring.copy()
    other[-3, 1] += 5e-7
    assert not _matches_ring(other, ring) and not _matches_ring(ring, other)


def test_outline_may_start_elsewhere_and_split_a_straight_edge():
    ring = np.array([(0., 0.), (1., 0.), (1., 1.), (0., 0.)])
    other = np.array([(1., 0.), (1., 1.), (0., 0.), (0.5, 0.), (1., 0.)])
    assert _matches_ring(other, ring)


def test_fixed_width_format_cannot_hide_large_rounding():
    ring = np.array([(0., 0.), (1e10, 0.), (1., 1.), (0., 0.)])
    native = ring.copy()
    native[1, 0] += 1e-5
    assert not _matches_ring(native, ring)


def _empty_areas(tmp_path, empty, omitted=False):
    geom, hdf = _pair(tmp_path)
    lines = geom.read_bytes().splitlines(keepends=True)
    name = None
    for i, line in enumerate(lines):
        if line.startswith(b"Storage Area="):
            name = line.split(b"=")[1].split(b",")[0].decode()
        elif line.startswith(b"Storage Area 2D Points=") and name in empty:
            lines[i], lines[i + 1] = b"Storage Area 2D Points= 0\r\n", b""
    geom.write_bytes(b"".join(lines))
    with h5py.File(hdf, "r+") as f:
        f["Geometry"].attrs["Complete Geometry"] = b"False"
        c = f[AREA]
        names = ("Second", "Synthetic")
        for name in empty:
            del c[name]
            c["Cell Info"][names.index(name), 1] = 0
        c["Attributes"]["Cell Count"] = [0 if n in empty else 2 for n in names]
        if omitted:
            keep = [n not in empty for n in names]
            for key in ("Attributes", "Cell Info", "Polygon Info"):
                remaining = fast_hdf.read_typed(c[key])[keep]
                del c[key]
                c[key] = remaining
    return geom, hdf


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("omitted", [False, True])
def test_named_area_alongside_empty_area(tmp_path, omitted):
    geom, hdf = _empty_areas(tmp_path, ["Synthetic"], omitted)
    GeomStorage.lock_2d_mesh(geom, "Second")
    assert geom.read_bytes().count(b"2D Locked=-1") == 1
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == ([1] if omitted else [1, 0])
    original = _bytes((geom, hdf))
    with pytest.raises(ValueError, match="No .*mesh"):
        GeomStorage.lock_2d_mesh(geom, "Synthetic")
    GeomStorage.lock_2d_mesh(geom)
    assert _bytes((geom, hdf)) == original


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("empty", ["Synthetic", "Second"])
@pytest.mark.parametrize("omitted", [False, True])
def test_lock_skips_empty_area(tmp_path, caplog, empty, omitted):
    geom, hdf = _empty_areas(tmp_path, [empty], omitted)
    before = geom.read_bytes()
    GeomStorage.lock_2d_mesh(geom)
    assert empty in caplog.text
    key = b"Storage Area Is2D=-1\r\nStorage Area 2D Points= 2"
    assert geom.read_bytes() == before.replace(key, key.replace(b"\r\n", b"\r\n2D Locked=-1\r\n"))
    flags = [1] if omitted else [int(n != empty) for n in ("Second", "Synthetic")]
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == flags


@pytest.mark.synthetic_hdf_layout
def test_no_mesh_to_lock(tmp_path):
    pair = _empty_areas(tmp_path, ["Synthetic", "Second"])
    original = _bytes(pair)
    with pytest.raises(ValueError, match="No .*mesh"):
        GeomStorage.lock_2d_mesh(pair[0])
    assert _bytes(pair) == original


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("source", ["text", "Attributes", "Cell Info"])
def test_conflicting_counts_do_not_skip_an_area(tmp_path, source):
    geom, hdf = pair = _empty_areas(tmp_path, ["Synthetic"])
    if source == "text":
        geom.write_bytes(geom.read_bytes().replace(b"2D Points= 0", b"2D Points= 1"))
    else:
        with h5py.File(hdf, "r+") as f:
            if source == "Attributes":
                f[AREA + "/Attributes"]["Cell Count"] = [2, 1]
            else:
                f[AREA + "/Cell Info"][1, 1] = 1
    before = _bytes(pair)
    with pytest.raises(ValueError):
        GeomStorage.lock_2d_mesh(geom)
    assert _bytes(pair) == before
    GeomStorage.lock_2d_mesh(geom, "Second")


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("case,message", [
    ("missing", "Missing geometry HDF"), ("bad", "file signature"),
    ("unknown", "matching 2D"), ("foreign", "title"), ("plan", "plan HDF"),
    ("truncated", "Incomplete"), ("group", "Incomplete"),
    ("topology", "Incomplete"), ("product", "Incomplete"), ("count", "Cell count"),
    ("seed", "Computation points"), ("center", "computation points"),
    ("text", "Computation points"), ("ring", "Perimeter"), ("polygon", "Perimeter"),
    ("outside", "outside"), ("columns", "Incomplete"), ("duplicate", "Duplicate"),
    ("flag_type", "Attributes"), ("external", "local"),
    ("areas", "different 2D"), ("extra", "different 2D"), ("empty", "matching 2D"), ("point_count", "Cell count"),
    ("short_points", "Computation points"), ("missing_row", "different 2D"),
])
def test_refusals_preserve_both_files(tmp_path, case, message):
    geom, hdf = pair = _pair(tmp_path)
    names = None
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        a = c["Synthetic"]
        if case == "outside":
            a["FacePoints Coordinate"][...] = fast_hdf.read_typed(a["FacePoints Coordinate"]) + 1000.
        elif case == "columns":
            del a["Cells Volume Elevation Values"]
            a["Cells Volume Elevation Values"] = np.ones((4, 99))
        elif case == "duplicate":
            geom.write_bytes(geom.read_bytes() + b"\r\n2D Locked=0\r\n2D Locked=-1")
        elif case == "flag_type":
            table = fast_hdf.read_typed(c["Attributes"])
            new = np.zeros(2, dtype=[(n, table.dtype[n]) for n in table.dtype.names] + [("Locked", "f4")])
            for key in table.dtype.names:
                new[key] = table[key]
            del c["Attributes"]
            c["Attributes"] = new
        elif case == "external":
            extra = tmp_path / "extra.hdf"
            with h5py.File(extra, "w") as other:
                c.copy("Attributes", other)
            del c["Attributes"]
            c["Attributes"] = h5py.ExternalLink(str(extra), "/Attributes")
        elif case == "foreign":
            f["Geometry"].attrs["Title"] = b"elsewhere"
        elif case == "plan":
            f.create_group("Plan Data")
        elif case == "truncated":
            del a["Cells Volume Elevation Values"]
            a["Cells Volume Elevation Values"] = np.ones((1, 2))
        elif case == "group":
            del c["Synthetic"]
        elif case == "topology":
            a["Faces Cell Indexes"][0, 0] = 99
        elif case == "product":
            del a["Cells Minimum Elevation"]
        elif case == "count":
            c["Cell Info"][1, 1] = 1
        elif case == "point_count":
            geom.write_bytes(geom.read_bytes().replace(b"2D Points= 2", b"2D Points= 1", 1))
        elif case == "short_points":
            c["Cell Info"][1, 0] = 3
            geom.write_bytes(geom.read_bytes().replace(b"0.2", b"0.6", 2))
        elif case in ("missing_row", "areas", "extra"):
            rows = fast_hdf.read_typed(c["Attributes"])
            del c["Attributes"]
            extra = rows[:1].copy()
            if case == "extra":
                extra["Name"] = b"Extra"
            c["Attributes"] = rows[:1] if case == "missing_row" else np.append(rows, extra)
            names = "Second"
        elif case == "seed":
            c["Cell Points"][3, 0] = 0.61
        elif case == "center":
            a["Cells Center Coordinate"][0, 1] = 0.21
        elif case == "polygon":
            c["Polygon Points"][4, 1] = 0.01
        elif case == "ring":
            a["Perimeter"][1, 0] = 0.99
        elif case == "text":
            stamp = geom.stat().st_mtime_ns
            geom.write_bytes(geom.read_bytes().replace(b"0.6", b"0.7", 1))
            os.utime(geom, ns=(stamp, stamp))
    if case == "missing":
        hdf.unlink()
    elif case == "bad":
        hdf.write_bytes(b"invalid")
    elif case == "unknown":
        names = ["Synthetic", "Unknown"]
    elif case == "empty":
        names = []
    original = _bytes(pair)
    with pytest.raises((ValueError, OSError), match=message):
        GeomStorage.lock_2d_mesh(geom, names)
    assert _bytes(pair) == original
    assert not list(tmp_path.glob("*.bak"))
    if case == "missing":
        assert not list(tmp_path.glob("*.lock"))


@pytest.mark.parametrize("relative", ["missing.g03", "absent/missing.g03"])
def test_missing_geometry_creates_no_lock(tmp_path, relative):
    with pytest.raises(FileNotFoundError, match="missing.g03"):
        GeomStorage.lock_2d_mesh(tmp_path / relative)
    assert not list(tmp_path.iterdir())


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("failure,initial,undo,expected", [
    ("hdf", PermissionError, PermissionError, OSError),
    ("backup", PermissionError, PermissionError, OSError),
    ("hdf", KeyboardInterrupt, KeyboardInterrupt, KeyboardInterrupt),
    ("hdf", KeyboardInterrupt, PermissionError, KeyboardInterrupt),
    ("hdf", PermissionError, SystemExit, SystemExit),
])
def test_failed_rollback_keeps_originals(tmp_path, monkeypatch, failure, initial, undo, expected):
    geom, hdf = pair = _pair(tmp_path)
    original = _bytes(pair)
    replace = os.replace
    first = initial(f"busy {failure}")

    def fail_publish(src, dst):
        raise first

    def fail_twice(src, dst):
        if failure != "backup" and dst == hdf:
            raise first
        if dst == geom and geom.read_bytes() != original[0]:
            raise undo("busy text")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_twice)
    if failure == "backup":
        monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(expected, match="busy text") as error:
        GeomStorage.lock_2d_mesh(geom)
    backup, = tmp_path.glob("*.tmp/originals")
    assert str(backup) in str(error.value)
    assert error.value.__cause__ is first
    assert _bytes([backup / p.name for p in pair]) == original


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("target", ["text", "hdf", "backup"])
def test_replace_failure(tmp_path, monkeypatch, target):
    geom, hdf = pair = _pair(tmp_path)
    original = _bytes(pair)
    replace = os.replace

    def fail_replace(src, dst):
        if target == "text" and dst == geom:
            raise PermissionError("busy text")
        if target == "hdf" and dst == hdf:
            assert geom.read_bytes() != original[0]
            raise PermissionError("busy HDF")
        replace(src, dst)

    def fail_backup(src, dst):
        assert geom.read_bytes() != original[0] and hdf.read_bytes() != original[1]
        raise PermissionError("busy backup")

    monkeypatch.setattr(os, "replace", fail_replace)
    if target == "backup":
        monkeypatch.setattr(Path, "rename", fail_backup)
    with pytest.raises(PermissionError, match="busy"):
        GeomStorage.lock_2d_mesh(geom)
    assert _bytes(pair) == original
    assert not list(tmp_path.glob("*.bak"))
    assert not any(p.is_dir() for p in tmp_path.iterdir())


@pytest.mark.synthetic_hdf_layout
def test_mapper_mesh_without_properties(tmp_path):
    geom, hdf = _pair(tmp_path)
    group = AREA + "/Synthetic"
    with h5py.File(hdf, "r+") as f:
        for key in (*CELL_PRODUCTS, *FACE_PRODUCTS, "Infiltration"):
            del f[group][key]
    before = _tables(hdf, group)
    assert len(before) == 16
    GeomStorage.lock_2d_mesh(geom)
    after = _tables(hdf, group)
    assert before.keys() == after.keys()
    for key in before:
        np.testing.assert_array_equal(before[key], after[key])


@pytest.mark.synthetic_hdf_layout
def test_denied_directory_is_not_retried(tmp_path, monkeypatch):
    pair = _pair(tmp_path)
    original = _bytes(pair)
    attempts = []

    def deny(path, *args, **kwargs):
        attempts.append(path)
        raise PermissionError("creation denied")

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "TMP_MAX", 3)
        patch.setattr(os, "mkdir", deny)
        patch.setattr(os, "access", lambda *_: True)
        with pytest.raises(PermissionError, match="creation denied"):
            GeomStorage.lock_2d_mesh(pair[0])
    assert len(attempts) == 1
    assert _bytes(pair) == original


@pytest.mark.synthetic_hdf_layout
def test_lock_uses_launch_gate_for_both_files(tmp_path, monkeypatch):
    geom, hdf = _pair(tmp_path)
    contended = Event()
    acquire = GeometryExclusion._try_acquire

    def observe(self, key):
        result = acquire(self, key)
        if not result[0]:
            contended.set()
        return result

    monkeypatch.setattr(GeometryExclusion, "_try_acquire", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with acquire_launch_gate(tmp_path, "fixture", "03", owner="preprocess", purpose="test"):
            pending = pool.submit(GeomStorage.lock_2d_mesh, geom, "Second")
            assert contended.wait(3)
            GeomStorage.lock_2d_mesh(geom, "Synthetic")
            assert not pending.done()
        pending.result(timeout=5)
    assert geom.read_bytes().count(b"2D Locked=-1") == 2
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == [1, 1]


@pytest.mark.synthetic_hdf_layout
def test_keep_filters_and_unrelated_dataset(tmp_path):
    geom, hdf = _pair(tmp_path)
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        rows = fast_hdf.read_typed(c["Attributes"])
        del c["Attributes"]
        c.create_dataset("Attributes", data=rows, compression="gzip", compression_opts=4,
                         chunks=(1,), shuffle=True, fletcher32=True)
        c["Attributes.new"] = [42]
    GeomStorage.lock_2d_mesh(geom)
    with h5py.File(hdf) as f:
        t = f[AREA + "/Attributes"]
        assert t.shuffle and t.fletcher32
        assert (t.chunks, t.compression, t.compression_opts) == ((1,), "gzip", 4)
        assert fast_hdf.read_typed(f[AREA + "/Attributes.new"]).tolist() == [42]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("full_polygon", [False, True])
def test_native_perimeter_has_more_digits_than_text(tmp_path, reverse, full_polygon):
    geom, hdf = _pair(tmp_path)
    native = np.array([[0., 0.], [14000000.00000004, 0.], [1., 1.], [0., 0.]])
    rows = GeomStorage._format_surface_line_lines(native.tolist())
    lines = geom.read_text(encoding="cp1252").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("Storage Area Surface Line="))
    lines[start + 1:start + 5] = rows
    geom.write_bytes("".join(lines).encode("cp1252"))
    with h5py.File(hdf, "r+") as f:
        f[AREA + "/Polygon Points"][4:8] = native if full_polygon else native.round(7)
        f[AREA + "/Synthetic/Perimeter"][...] = native[::-1] if reverse else native
    GeomStorage.lock_2d_mesh(geom, "Synthetic")


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("reverse", [False, True])
def test_keyhole_matches_each_rounded_vertex(tmp_path, reverse):
    geom, hdf = pair = _pair(tmp_path)
    native = np.array([(0, 0), (14000000.00000004, 0), (10, 10), (0, 10), (0, 0),
                       (4, 4), (4, 6), (6, 6), (6, 4), (4, 4), (0, 0)])
    lines = geom.read_text(encoding="cp1252").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("Storage Area Surface Line="))
    lines[start:start + 5] = [f"Storage Area Surface Line= {len(native)}\n",
                              *GeomStorage._format_surface_line_lines(native.tolist())]
    geom.write_bytes("".join(lines).encode("cp1252"))
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        c["Polygon Info"][1, 1] = len(native)
        other = fast_hdf.read_typed(c["Polygon Points"])[:4]
        del c["Polygon Points"], c["Synthetic/Perimeter"]
        c["Polygon Points"] = np.vstack([other, native])
        c["Synthetic/Perimeter"] = native[::-1] if reverse else native
    for key, index in (("Polygon Points", 10), ("Synthetic/Perimeter", 6)):
        with h5py.File(hdf, "r+") as f:
            f[AREA][key][index, 0] += 0.25
        before = _bytes(pair)
        with pytest.raises(ValueError, match="Perimeter"):
            GeomStorage.lock_2d_mesh(geom, "Synthetic")
        assert _bytes(pair) == before
        with h5py.File(hdf, "r+") as f:
            f[AREA][key][index, 0] -= 0.25
    GeomStorage.lock_2d_mesh(geom, "Synthetic")


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("ending", [b"\r\n", b"\n"])
def test_is2d_at_unterminated_eof(tmp_path, ending):
    geom, _ = _pair(tmp_path, ending=ending.decode())
    lines = geom.read_bytes().splitlines()
    lines.append(lines.pop(max(i for i, line in enumerate(lines) if line.startswith(b"Storage Area Is2D="))))
    geom.write_bytes(ending.join(lines))
    GeomStorage.lock_2d_mesh(geom, "Second")
    assert geom.read_bytes().endswith(b"Storage Area Is2D=-1" + ending + b"2D Locked=-1")


@pytest.mark.synthetic_hdf_layout
def test_surrogate_escaped_title(tmp_path):
    geom, hdf = _pair(tmp_path)
    title = "Modèle".encode("cp1252")
    geom.write_bytes(geom.read_bytes().replace(b"Geom Title=fixture", b"Geom Title=" + title))
    with h5py.File(hdf, "r+") as f:
        f["Geometry"].attrs.create("Title", title, dtype=h5py.string_dtype("utf-8"))
    GeomStorage.lock_2d_mesh(geom)


@pytest.mark.synthetic_hdf_layout
def test_concurrent_edit_is_not_overwritten(tmp_path, monkeypatch):
    geom, hdf = _pair(tmp_path)
    before = hdf.read_bytes()
    copy = shutil.copy2

    def edit(src, dst):
        result = copy(src, dst)
        if src == geom:
            geom.write_bytes(b"external edit")
        return result

    monkeypatch.setattr(shutil, "copy2", edit)
    with pytest.raises(ValueError, match="changed while locking"):
        GeomStorage.lock_2d_mesh(geom)
    assert geom.read_bytes() == b"external edit"
    assert hdf.read_bytes() == before
    assert not list(tmp_path.glob("*.bak"))


def test_preprocess_refuses_before_cleanup(tmp_path, monkeypatch):
    module = importlib.import_module("ras_commander.RasPreprocess")
    monkeypatch.setattr(module, "single_plan_project_required", lambda **kwargs: True)
    monkeypatch.setattr(module.SinglePlanProjectTransaction, "apply",
                        lambda self: pytest.fail("Refusal must precede project mutation"))
    project = _seed_project(tmp_path, gridded=False)
    (tmp_path / "fixture.p01").write_text(
        "Plan Title=fixture\nBEGIN DESCRIPTION:\nGeom File=g04\nEND DESCRIPTION:\nGeom File=g03\nFlow File=u02\n"
    )
    artifact = tmp_path / "fixture.x03"
    artifact.write_bytes(b"existing")
    monkeypatch.setattr(RasPreprocess, "_tcu_supervision_availability_error", lambda: None)
    result = RasPreprocess.preprocess_plan("01", ras_object=project, keep_mesh=True, dialog_watchdog=False)
    assert not result and not result.mesh_locked and "Missing geometry HDF" in result.error
    assert artifact.read_bytes() == b"existing"
    (tmp_path / "fixture.g04").write_text("Geom Title=other\n")
    (tmp_path / "fixture.p01").write_text("Plan Title=fixture\nGeom File=g04\nFlow File=u02\n")
    result = RasPreprocess.preprocess_plan("01", ras_object=project, keep_mesh=True, dialog_watchdog=False)
    assert not result and not result.mesh_locked and "Reload the project" in result.error
    with pytest.raises(ValueError, match="keep_mesh"):
        RasPreprocess.preprocess_plan("01", ras_object=project, keep_mesh="False")


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.skipif(sys.platform != "win32", reason="Requires native HEC-RAS on Windows")
@pytest.mark.parametrize("version", ["6.6", "7.0.2"])
@pytest.mark.parametrize("prepared", [True, False], ids=["upgrade", "mapper"])
def test_muncie_upgrade(tmp_path, version, prepared):
    from ras_commander.RasPrj import get_ras_exe

    for release in (("6.4.1", version) if prepared else (version,)):
        try:
            if not Path(get_ras_exe(release)).is_file():
                pytest.skip(f"Requires HEC-RAS {release}")
        except (FileNotFoundError, ValueError):
            pytest.skip(f"Requires HEC-RAS {release}")

    source = RasExamples.extract_project("Muncie", output_path=tmp_path / "base")

    def prepare(folder, release, **kwargs):
        project = init_ras_project(folder, release, ras_object="new")
        result = RasPreprocess.preprocess_plan(
            "03", ras_object=project, require_linux_solver_ready=False, max_wait=75, **kwargs,
        )
        assert result, result.error
        return result

    if prepared:
        assert not prepare(source, "6.4.1").mesh_locked
    group = AREA + "/2D Interior Area"
    before = _tables(source / "Muncie.g02.hdf", group)
    assert len(before) == (25 if prepared else 16)
    cases = [("control", 0), ("older", -365), ("newer", 365)] if prepared else [("control", 0), ("locked", 0)]
    for case, days in cases:
        folder = shutil.copytree(source, tmp_path / case)
        geom = folder / "Muncie.g02"
        keep = case != "control"
        if days:
            stamp = geom.stat().st_mtime + days * 86400
            os.utime(geom, (stamp, stamp))
        result = prepare(folder, version, keep_mesh=keep)
        assert result.mesh_locked is keep
        for path in (folder / "Muncie.g02.hdf", result.tmp_hdf_path):
            after = _tables(path, group)
            assert set(CELL_PRODUCTS + FACE_PRODUCTS) <= after.keys()
            changed = [k for k, v in before.items() if not np.array_equal(v, after[k], equal_nan=True)]
            print(version, case, path.name, "unchanged", len(before) - len(changed), "of", len(before),
                  "new", len(after.keys() - before.keys()))
            if keep:
                assert not changed, (version, case, path.name, changed)
            else:
                assert "Faces Cell Indexes" in changed
