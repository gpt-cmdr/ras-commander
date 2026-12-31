"""Keep a native 2D mesh through a change of HEC-RAS release."""

import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import GeomStorage, RasExamples, RasPreprocess, fast_hdf, init_ras_project
from ras_commander.geom._preprocess_contract import AREA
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
@pytest.mark.parametrize("omitted", [False, True])
def test_named_area_alongside_empty_area(tmp_path, omitted):
    geom, hdf = _pair(tmp_path)
    lines = geom.read_bytes().splitlines(keepends=True)
    index = next(i for i, line in enumerate(lines) if line.startswith(b"Storage Area 2D Points="))
    lines[index:index + 2] = [b"Storage Area 2D Points= 0\r\n"]
    geom.write_bytes(b"".join(lines))
    with h5py.File(hdf, "r+") as f:
        f["Geometry"].attrs["Complete Geometry"] = b"False"
        c = f[AREA]
        del c["Synthetic"]
        if omitted:
            for key in ("Attributes", "Cell Info", "Polygon Info"):
                first = fast_hdf.read_typed(c[key])[:1]
                del c[key]
                c[key] = first
        else:
            c["Attributes"]["Cell Count"] = [2, 0]
            c["Cell Info"][1, 1] = 0
    GeomStorage.lock_2d_mesh(geom, "Second")
    assert geom.read_bytes().count(b"2D Locked=-1") == 1
    assert _tables(hdf, AREA)["Attributes"]["Locked"].tolist() == ([1] if omitted else [1, 0])
    original = _bytes((geom, hdf))
    with pytest.raises(ValueError):
        GeomStorage.lock_2d_mesh(geom)
    assert _bytes((geom, hdf)) == original


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("case,message", [
    ("missing", "Missing geometry HDF"), ("bad", "file signature"),
    ("unknown", "matching 2D"), ("foreign", "title"), ("plan", "plan HDF"),
    ("truncated", "Incomplete"), ("group", "Incomplete"),
    ("topology", "Incomplete"), ("product", "Incomplete"), ("count", "Cell count"),
    ("seed", "Computation points"), ("center", "Computation points"),
    ("text", "Computation points"), ("ring", "Perimeter"), ("polygon", "Perimeter"),
    ("areas", "different 2D"), ("empty", "matching 2D"),
])
def test_refusals_preserve_both_files(tmp_path, case, message):
    geom, hdf = pair = _pair(tmp_path)
    names = None
    with h5py.File(hdf, "r+") as f:
        c = f[AREA]
        a = c["Synthetic"]
        if case == "foreign":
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
        elif case == "areas":
            c["Attributes"]["Name"] = [b"Second", b"Second"]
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


@pytest.mark.synthetic_hdf_layout
def test_second_replace_failure(tmp_path, monkeypatch):
    geom, hdf = pair = _pair(tmp_path)
    original = _bytes(pair)
    replace = os.replace

    def fail_hdf(src, dst):
        if dst == hdf:
            assert geom.read_bytes() != original[0]
            raise PermissionError("busy HDF")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_hdf)
    with pytest.raises(PermissionError, match="busy HDF"):
        GeomStorage.lock_2d_mesh(geom)
    assert _bytes(pair) == original


def test_preprocess_refuses_before_cleanup(tmp_path, monkeypatch):
    project = _seed_project(tmp_path, gridded=False)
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
def test_muncie_upgrade(tmp_path, version):
    from ras_commander.RasPrj import get_ras_exe

    for release in ("6.4.1", version):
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

    assert not prepare(source, "6.4.1").mesh_locked
    group = AREA + "/2D Interior Area"
    before = _tables(source / "Muncie.g02.hdf", group)
    assert len(before) == 25
    for case, days in (("control", 0), ("older", -365), ("newer", 365)):
        folder = shutil.copytree(source, tmp_path / case)
        geom = folder / "Muncie.g02"
        keep = days != 0
        if keep:
            changed = geom.stat().st_mtime + days * 86400
            os.utime(geom, (changed, changed))
        result = prepare(folder, version, keep_mesh=keep)
        assert result.mesh_locked is keep
        for path in (folder / "Muncie.g02.hdf", result.tmp_hdf_path):
            after = _tables(path, group)
            changed = [k for k, v in before.items() if not np.array_equal(v, after[k], equal_nan=True)]
            print(version, case, path.name, "unchanged", len(before) - len(changed), "of", len(before))
            if keep:
                assert not changed, (version, case, path.name, changed)
            else:
                assert "Faces Cell Indexes" in changed
