"""Exercise publication separately from the read-only inventory."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import CopyBlocked, CopyChanged, RasCopy
from ras_commander import _copy_project as writer
from test_ras_copy import model, put


def tree(root):
    return {p.relative_to(root): None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*")}


def test_move_and_recopy(tmp_path):
    source = tmp_path / "source"
    root = model(source, 4)
    put(root / "M.rasmap", '<Mapper><Layer Filename="M.p01"/><Layer Filename="M.g01"/></Mapper>')
    for i in (2, 4):
        put(source / str(i) / "Rain.dss", str(i))
        put(root / f"M.u0{i}", f'Flow Title=Müller €\r\nDSS File="../{i}/Rain.dss"\rEnd\n')
    before = tree(source)
    out = tmp_path / "out"
    result = RasCopy.copy(root, out, plans=iter([2, 4]))
    assert result.warnings and len(result.changed) == 4
    assert json.loads(json.dumps(result.to_dict()))["folder"] == str(out)
    for item in result.changed:
        assert item["before"] != item["after"] == tree(out)[Path(item["destination"])]
    assert tree(source) == before
    source.rename(tmp_path / "hidden")
    assert sorted(RasCopy.plan(out).plans) == ["02", "04"]
    assert b"Current Plan=p02" in (out / "M.prj").read_bytes()
    assert (out / "M.rasmap").read_bytes() == b'<Mapper><Layer Filename="M.g01"/></Mapper>'
    for i in (2, 4):
        data = (out / f"M.u0{i}").read_bytes()
        assert data.startswith(b'Flow Title=M\xfcller \x80\r\nDSS File="') and data.endswith(b'"\rEnd\n')
        assert (out / data.split(b'"')[1].decode().replace("\\", "/")).read_text() == str(i)
    assert RasCopy.copy(out, tmp_path / "again").changed == []


def test_readonly(tmp_path):
    root = model(tmp_path)
    f = root / "M.g01"
    f.chmod(stat.S_IREAD)
    try:
        out = RasCopy.copy(root, tmp_path / "out").folder / f.name
        assert out.stat().st_mtime_ns == f.stat().st_mtime_ns
        assert out.stat().st_mode & stat.S_IWRITE and not f.stat().st_mode & stat.S_IWRITE
        assert out.stat().st_nlink == 1 and not out.samefile(f)
    finally:
        f.chmod(stat.S_IWRITE | stat.S_IREAD)


def test_blocked(tmp_path):
    root = model(tmp_path)
    put(root / "M.u01", "DSS File=missing.dss")
    dest = tmp_path / "out"
    with pytest.raises(CopyBlocked) as error:
        RasCopy.copy(root, dest)
    assert not dest.exists() and error.value.report.plans["01"]["blockers"]
    assert RasCopy.copy(root, dest, make_anyway=True).report == error.value.report


@pytest.mark.parametrize("stage", ["plan", "destination", "copy", "recheck", "verify", "edit", "validate", "publish"])
def test_stop(tmp_path, stage):
    root = model(tmp_path, 2)
    before = tree(tmp_path)
    log = []
    with pytest.raises(InterruptedError):
        RasCopy.copy(root, tmp_path / "out", plans=[2], progress=lambda s, f: log.append(s),
                     stopped=lambda: stage in log)
    assert tree(tmp_path) == before


@pytest.mark.parametrize("twice", [True, False])
@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_retry(tmp_path, twice, change):
    root = model(tmp_path)
    side = root / "M.dss"
    if change == "remove":
        put(side)
    attempts = []

    def mutate(stage, name):
        if stage == "copy" and name == "M.prj":
            attempts.append(stage)
            if len(attempts) == 1 or twice:
                if change == "edit":
                    put(root / "M.u01", "Flow Title=" + "a" * len(attempts))
                elif side.exists():
                    side.unlink()
                else:
                    put(side)

    dest = tmp_path / "out"
    if twice:
        with pytest.raises(OSError, match=r"M\.(u01|dss)"):
            RasCopy.copy(root, dest, progress=mutate)
        assert not dest.exists()
    else:
        RasCopy.copy(root, dest, progress=mutate)
        assert tree(root) == tree(dest)
    assert len(attempts) == 2 and not list(tmp_path.glob(".ras-*"))


def test_destination(tmp_path):
    root = model(tmp_path)
    rain = put(tmp_path / "external/rain.dss")
    put(root / "M.u01", "DSS File=../external/rain.dss")
    for dest in [root, root.parent, root / "sub", rain.parent, rain.parent / "new", rain, tmp_path / ("x" * 240)]:
        with pytest.raises((ValueError, OSError)):
            RasCopy.copy(root, dest)
    if os.name == "nt":
        with pytest.raises(ValueError):
            RasCopy.copy(root, tmp_path / "MODEL/out")


@pytest.mark.skipif(os.name != "nt", reason="Windows directory aliases")
@pytest.mark.parametrize("network", [False, True])
def test_alias(tmp_path, network):
    import _winapi
    root = model(tmp_path)
    if network:
        alias = Path(r"\\localhost\C$") / root.relative_to(root.anchor)
        if root.drive.upper() != "C:" or not alias.is_dir():
            pytest.skip("localhost admin share unavailable")
    else:
        alias = tmp_path / "junction"
        _winapi.CreateJunction(str(root), str(alias))
    with pytest.raises(ValueError):
        RasCopy.copy(root, alias / "child")
    assert not (root / "child").exists()


def test_space(tmp_path, monkeypatch):
    root = model(tmp_path)
    before = tree(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(OSError, match="space"):
        RasCopy.copy(root, tmp_path / "out")
    assert tree(tmp_path) == before


@pytest.mark.parametrize("intrusion", ["marker", "extra", "race", "bytes"])
def test_publication(tmp_path, intrusion):
    root = model(tmp_path)
    before = tree(root)
    out = tmp_path / "out"

    def interfere(stage, name):
        if stage == "recheck" and name is None:
            hidden, = tmp_path.glob(".ras-*")
            if intrusion == "marker":
                put(hidden / ".copying", "different")
            elif intrusion == "extra":
                put(hidden / "unexpected")
            elif intrusion == "bytes":
                put(hidden / "M.u01", "tampered")
        if stage == "publish" and intrusion == "race":
            out.mkdir()

    with pytest.raises(Exception, match="retained|Destination appeared|Hash mismatch"):
        RasCopy.copy(root, out, progress=interfere)
    assert tree(root) == before
    assert out.exists() == (intrusion == "race") and not tree(out)
    assert bool(list(tmp_path.glob(".ras-*"))) == (intrusion in ("extra", "marker"))
    if intrusion == "extra":
        assert next(tmp_path.glob(".ras-*/unexpected")).read_text() == "data"


def test_hdf_xml(tmp_path):
    root = model(tmp_path)
    put(tmp_path / "data/a&b.tif")
    put(tmp_path / "data/T.vrt", '<VRTDataset><SourceFilename>../data/a&amp;b.tif</SourceFilename></VRTDataset>')
    with h5py.File(tmp_path / "data/T.hdf", "w"):
        pass
    put(root / "M.rasmap", '<Mapper><Layer Type="Terrain" Filename="../data/T.hdf"/></Mapper>')
    with h5py.File(root / "M.g01.hdf", "w") as h:
        group = h.create_group("Geometry")
        h["second"] = group
        group.attrs["Terrain Filename"] = "../data/T.hdf"
        group.create_dataset("Terrain Filename", data=[b"../data/T.hdf"], dtype="S80")
        group.create_dataset("cells", data=np.arange(200), chunks=(10,), compression="gzip")
    before = tree(root)
    out = RasCopy.copy(root, tmp_path / "out").folder
    assert tree(root) == before
    with h5py.File(out / "M.g01.hdf") as h:
        assert h["Geometry"] == h["second"]
        assert h["Geometry"].attrs["Terrain Filename"] == h["second/Terrain Filename"][0].decode()
        assert h["Geometry"].attrs["Terrain Filename"].startswith("Terrain")
    assert 'relativeToVRT="1">a&amp;b.tif' in next(out.rglob("*.vrt")).read_text()
    baseline = shutil.copyfile(out / "M.g01.hdf", tmp_path / "before.hdf")
    with h5py.File(out / "M.g01.hdf", "r+") as h:
        h["second/cells"][170] = 7
    with pytest.raises(ValueError, match="cells"):
        writer._verify_hdf(baseline, out / "M.g01.hdf", {}, lambda: None)


def test_missing_current_and_full_results(tmp_path):
    root = model(tmp_path)
    prj = root / "M.prj"
    prj.write_bytes(prj.read_bytes().replace(b"Current Plan=p01\n", b""))
    with h5py.File(root / "M.p01.hdf", "w") as h:
        h.create_group("Results")
        h.attrs["Project Filename"] = str(prj)
    put(root / "M.b01")
    out = RasCopy.copy(root, tmp_path / "full", results="full")
    assert (out.folder / "M.prj").read_bytes().splitlines()[1] == b"Current Plan=p01"
    assert (out.folder / "M.p01.hdf").is_file() and not (out.folder / "M.b01").exists()
    assert any(o["reason"] == "calculation history" for o in out.report.omitted)
    assert not (RasCopy.copy(root, tmp_path / "none").folder / "M.p01.hdf").exists()


def test_missing_external(tmp_path):
    root = model(tmp_path)
    flow = put(root / "M.u01", "Flow Title=T\r\nDSS File=../rain.dss")
    dest = tmp_path / "out"
    with pytest.raises(CopyBlocked) as blocked:
        RasCopy.copy(root, dest)
    assert not dest.exists()
    result = RasCopy.copy(root, dest, make_anyway=True)
    assert result.report == blocked.value.report
    assert result.report.plans["01"]["blockers"][0]["line"] == 2
    assert (dest / flow.name).read_bytes() == flow.read_bytes()
    item, = result.missing_external
    assert item["source"] == str(tmp_path / "rain.dss")
    place, = item["places"]
    assert place["file"] == "M.u01" and place["line"] == 2
    assert place["old"] == "../rain.dss"
    assert json.loads(json.dumps(result.to_dict()))["missing_external"] == [item]


def test_optional_missing(tmp_path):
    root = model(tmp_path)
    mapper = put(root / "M.rasmap", '<Mapper>\n<Layer Filename="../old.shp"/>\n'
                 '<Layer Filename="../old.shp"/>\n</Mapper>')
    put(root / "M.g01", "Geom Title=G\nGIS DTM=../gone.tif")
    result = RasCopy.copy(root, tmp_path / "out")
    assert result.report.plans["01"]["can_run"]
    assert (result.folder / mapper.name).read_bytes() == mapper.read_bytes()
    items = {Path(item["source"]).name: item["places"] for item in result.missing_external}
    assert set(items) == {"old.shp", "gone.tif"}
    assert [loc["line"] for loc in items["old.shp"]] == [2, 3]
    assert all(loc["element"] and loc["attribute"] == "filename" for loc in items["old.shp"])
    assert items["gone.tif"][0]["file"] == "M.g01"


def test_import_disappears_at_validation(tmp_path):
    root = model(tmp_path)
    history = put(tmp_path / "old.tif")
    put(root / "M.g01", "Geom Title=G\nGIS DTM=../old.tif")
    attempts = []

    def remove_history(stage, name):
        if stage == "validate":
            attempts.append(stage)
            history.unlink(missing_ok=True)

    result = RasCopy.copy(root, tmp_path / "out", progress=remove_history)
    assert len(attempts) == 1  # Import history is not a copied input.
    assert result.missing_external[0]["source"] == str(history)


def test_missing_hdf_attribute(tmp_path):
    root = model(tmp_path)
    with h5py.File(root / "M.g01.hdf", "w") as h:
        h.create_group("Geometry").attrs["Terrain Filename"] = "../gone.hdf"
    result = RasCopy.copy(root, tmp_path / "out", make_anyway=True)
    place, = result.missing_external[0]["places"]
    assert (place["file"], place["object"], place["attribute"]) == (
        "M.g01.hdf", "/Geometry", "Terrain Filename")


@pytest.mark.parametrize("present", [True, False])
@pytest.mark.parametrize("twice", [True, False])
def test_change_at_validation(tmp_path, present, twice):
    root = model(tmp_path)
    file = tmp_path / "weather/rain.dss"
    if present:
        put(file)
    put(root / "M.u01", "DSS File=../weather/rain.dss")
    attempts = []

    def change(stage, name):
        if stage == "validate":
            attempts.append(stage)
            if twice or len(attempts) == 1:
                if file.exists():
                    file.unlink()
                else:
                    put(file)

    dest = tmp_path / "out"
    if twice:
        with pytest.raises(OSError, match="rain.dss"):
            RasCopy.copy(root, dest, make_anyway=True, progress=change)
        assert not dest.exists()
    else:
        result = RasCopy.copy(root, dest, make_anyway=True, progress=change)
        assert bool(result.missing_external) == present
        assert result.report.plans["01"]["can_run"] != present
    assert len(attempts) == 2 and not list(tmp_path.glob(".ras-*"))


def test_external_target_at_new_location(tmp_path):
    root = model(tmp_path)
    put(root / "M.u01", "DSS File=../rain.dss")
    put(tmp_path / "delivery/rain.dss")
    dest = tmp_path / "delivery/out"
    with pytest.raises((ValueError, OSError), match="rain.dss"):
        RasCopy.copy(root, dest, make_anyway=True)
    assert not dest.exists()


def test_cloud(tmp_path, monkeypatch):
    root = model(tmp_path)
    actual = Path.stat

    def offline(path, *args, **kwargs):
        info = actual(path, *args, **kwargs)
        if path.name == "M.u01":
            return SimpleNamespace(st_file_attributes=0x400000, **{
                name: getattr(info, name) for name in dir(info)
                if name.startswith("st_") and name != "st_file_attributes"})
        return info

    monkeypatch.setattr(Path, "stat", offline)
    with pytest.raises(OSError, match=r"M.u01 .*15 bytes"):
        RasCopy.copy(root, tmp_path / "out")


def test_source_link(tmp_path):
    root = model(tmp_path)
    original = put(tmp_path / "data/rain.dss")
    os.link(original, root / "rain.dss")
    put(root / "M.u01", "DSS File=rain.dss")
    out = RasCopy.copy(root, tmp_path / "out").folder
    assert (out / "rain.dss").stat().st_nlink == 1 and not (out / "rain.dss").samefile(original)


@pytest.mark.parametrize("fault", ["alias", "type", "attribute", "chunk"])
def test_hdf_drift(tmp_path, fault):
    src = tmp_path / "original.hdf"
    with h5py.File(src, "w") as h:
        h["alias"] = h.create_group("G")
        h["G"].attrs["units"] = "feet"
        h.create_dataset("x", data=[1, 2], chunks=(2,))
    dst = shutil.copyfile(src, tmp_path / "other.hdf")
    with h5py.File(dst, "r+") as h:
        if fault == "alias":
            del h["alias"]
        elif fault == "attribute":
            h["G"].attrs.modify("units", "meters")
        else:
            del h["x"]
            h.create_dataset("x", data=[1, 2], dtype="f4" if fault == "type" else "i8",
                             chunks=(1,) if fault == "chunk" else (2,))
    with pytest.raises(ValueError, match="HDF"):
        writer._verify_hdf(src, dst, {}, lambda: None)


def test_last_minute_write(tmp_path):
    root = model(tmp_path)

    def change(stage, name):
        if stage == "publish":
            hidden, = tmp_path.glob(".ras-*")
            put(hidden / "M.u01", "Flow Title=other")

    with pytest.raises(OSError, match="Hash mismatch"):
        RasCopy.copy(root, tmp_path / "out", progress=change)


def test_restored_time(tmp_path):
    root = model(tmp_path)
    path = root / "M.u01"
    stamp = path.stat().st_mtime_ns
    attempts = []

    def save(stage, name):
        if stage == "recheck" and name is None:
            attempts.append(stage)
            if len(attempts) == 1:
                put(path, "Flow Title=Snow")
                os.utime(path, ns=(stamp, stamp))

    result = RasCopy.copy(root, tmp_path / "out", progress=save)
    assert len(attempts) == 2 and (result.folder / path.name).read_bytes() == path.read_bytes()


def test_full_during_write(tmp_path, monkeypatch):
    root = model(tmp_path)
    before = tree(tmp_path)
    real = Path.open

    def fail(path, mode="r", *args, **kwargs):
        if mode == "xb" and path.name == "M.u01":
            raise OSError(28, "full disk")
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail)
    with pytest.raises(OSError, match="full disk"):
        RasCopy.copy(root, tmp_path / "out")
    assert tree(tmp_path) == before


def test_junction_input(tmp_path):
    root = model(tmp_path)
    rain = put(tmp_path / "external/rain.dss")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(rain.parent), str(root / "data"))
    else:
        (root / "data").symlink_to(rain.parent, target_is_directory=True)
    put(root / "M.u01", "DSS File=data/rain.dss")
    out = RasCopy.copy(root, tmp_path / "out").folder
    rain.parent.rename(tmp_path / "gone")
    assert RasCopy.plan(out).plans["01"]["can_run"]
    assert next(out.rglob("rain.dss")).read_bytes() == b"data"


def test_changed_inventory(tmp_path):
    root = model(tmp_path)
    report = RasCopy.plan(root)
    changed = RasCopy.plan(root)
    changed.files.pop()
    with pytest.raises(ValueError, match="Different files"):
        writer._validate(report, changed, root, [])
    changed = RasCopy.plan(root)
    changed.plans["01"]["can_run"] = False
    with pytest.raises(ValueError, match="status"):
        writer._validate(report, changed, root, [])


@pytest.mark.parametrize("old", ["old.tif", "../old.tif"])
def test_omitted_import(tmp_path, old):
    root = model(tmp_path)
    put(root / old)
    src = put(root / "M.g01", "GIS DTM=" + old)
    (tmp_path / "delivery").mkdir()
    result = RasCopy.copy(root, tmp_path / "delivery/out")
    assert (result.folder / src.name).read_bytes() == src.read_bytes()
    assert not (result.folder / old).exists()
    assert result.missing_external[0]["places"][0]["old"] == old
    assert Path(result.missing_external[0]["source"]) == (result.folder / old).resolve()


def terrain_model(tmp_path):
    root = model(tmp_path)
    with h5py.File(tmp_path / "T.hdf", "w"):
        pass
    put(tmp_path / "T.vrt", "<VRTDataset/>")
    with h5py.File(root / "M.g01.hdf", "w") as h:
        h.create_group("Geometry").attrs["Terrain Filename"] = "../T.hdf"
    return root


@pytest.mark.parametrize("dataset,width", [(False, 80), (False, 8), (True, 80), (True, None), (True, 8)])
def test_hdf_capacity(tmp_path, dataset, width):
    root = terrain_model(tmp_path / "src")
    key = "Terrain Filename"
    with h5py.File(root / "M.g01.hdf", "r+") as h:
        g = h["Geometry"]
        del g.attrs[key]
        if dataset:
            g.create_dataset(key, data=b"../T.hdf", dtype=f"S{width}" if width else h5py.string_dtype())
        else:
            g.attrs.create(key, b"../T.hdf", dtype=f"S{width}")
    if dataset and width == 8:
        with pytest.raises(ValueError, match=r"M.g01.hdf.*Geometry/Terrain Filename.*8.*15"):
            RasCopy.copy(root, tmp_path / "out")
        return
    with h5py.File(RasCopy.copy(root, tmp_path / "out").folder / "M.g01.hdf") as h:
        g = h["Geometry"]
        assert (g[key][()] if dataset else g.attrs[key]) == rb"Terrain\1\T.hdf"
        tid = (g[key].id if dataset else g.attrs.get_id(key)).get_type()
        if width:
            assert tid.get_size() == max(15, width)
            assert tid.get_strpad() == h5py.h5t.STR_NULLPAD
            assert tid.get_cset() == h5py.h5t.CSET_ASCII
        else:
            assert tid.is_variable_str()


@pytest.mark.parametrize("kind", ["vlen", "compound", "reference", "region"])
def test_nested_hdf_values(tmp_path, kind):
    root = terrain_model(tmp_path / "src")
    def populate(h, index):
        if kind == "vlen":
            if "x" not in h:
                h.create_dataset("x", (1,), dtype=h5py.vlen_dtype(np.int32))
            h["x"][0] = np.array([index, 2], dtype="i4")
        elif kind == "compound":
            if "x" not in h:
                h.create_dataset("x", (1,), dtype=[("title", h5py.string_dtype()), ("n", "f4")])
            h["x"][0] = (str(index), np.nan)
        else:
            if "x" not in h:
                h["x"] = [1, 2, 3]
            h.attrs["pointer"] = (h["x"].regionref[index:] if kind == "region"
                                  else h["Geometry" if index else "x"].ref)
    with h5py.File(root / "M.g01.hdf", "r+") as h:
        populate(h, 0)
    out = RasCopy.copy(root, tmp_path / "out").folder / "M.g01.hdf"
    other = shutil.copyfile(out, tmp_path / "other.hdf")
    with h5py.File(other, "r+") as h:
        populate(h, 1)
    with pytest.raises(ValueError, match="HDF value"):
        writer._verify_hdf(out, other, {}, lambda: None)


def simulated_info(info, **flags):
    return SimpleNamespace(**{k: getattr(info, k) for k in dir(info)
                              if k.startswith("st_") and k not in flags}, **flags)


@pytest.mark.parametrize("tag", [0x9000001A, 0x9000501A, 0xA000000C, 0xA0000003, 0x88888888])
def test_cloud_tag(tmp_path, monkeypatch, tag):
    root = model(tmp_path)
    original = Path.lstat

    def tagged(path):
        info = original(path)
        if any(p.startswith(".ras-") or p == "out" for p in path.parts):
            return simulated_info(info, st_file_attributes=0x400, st_reparse_tag=tag)
        return info
    monkeypatch.setattr(Path, "lstat", tagged)
    out = tmp_path / "out"
    if tag in (0x9000001A, 0x9000501A):
        assert RasCopy.copy(root, out).folder == out
    else:
        with pytest.raises(Exception, match="reparse|link"):
            RasCopy.copy(root, out)
        assert not out.exists()


@pytest.mark.parametrize("share,retry", [(False, False), (True, False), (True, True)])
def test_stop_after_native_read(tmp_path, monkeypatch, share, retry):
    from ras_commander import fast_hdf
    parent = tmp_path
    if share:
        if os.name != "nt" or tmp_path.drive.upper() != "C:":
            pytest.skip("Windows admin share")
        parent = Path(r"\\localhost\C$") / tmp_path.relative_to(tmp_path.anchor)
        if not parent.is_dir():
            pytest.skip("localhost admin share unavailable")
    root = terrain_model(tmp_path / "src")
    with h5py.File(root / "M.g01.hdf", "r+") as h:
        h["large"] = np.zeros(1048576, dtype="f4")
    released, stages = [], []
    release = fast_hdf.release_native_sessions

    def record(*paths):
        released.extend(paths)
        return release(*paths)
    monkeypatch.setattr(fast_hdf, "release_native_sessions", record)
    def progress(stage, name):
        stages.append(stage)
        if retry and stage == "validate" and stages.count("validate") == 1:
            put(root / "M.u01", "Flow Title=Edited")

    if retry:
        result = RasCopy.copy(root, parent / "out", progress=progress)
        assert stages.count("plan") == 2
        assert (result.folder / "M.u01").read_bytes() == b"Flow Title=Edited"
    else:
        with pytest.raises(InterruptedError):
            RasCopy.copy(root, parent / "out", progress=progress, stopped=lambda: "validate" in stages)
    assert any(Path(p).name.startswith(".ras-") for p in released)
    assert not list(tmp_path.glob(".ras-*"))


def test_original_error_on_retention(tmp_path):
    root = model(tmp_path)

    def interfere(stage, name):
        if stage == "validate":
            put(next(tmp_path.glob(".ras-*")) / "unexpected")
            raise InterruptedError("cancelled by caller")

    with pytest.raises(InterruptedError, match=r"cancelled by caller.*retained.*\.ras-"):
        RasCopy.copy(root, tmp_path / "out", progress=interfere)


@pytest.mark.parametrize("phase", ["recheck", "verify"])
def test_hash_cancel(tmp_path, phase):
    root = model(tmp_path)
    (root / "M.dss").write_bytes(bytes(12 << 20))
    stages, polls = [], []

    def stop():
        if stages[-1] == (phase, "M.dss"):
            polls.append(1)
        return len(polls) == 4

    with pytest.raises(InterruptedError):
        RasCopy.copy(root, tmp_path / "out", progress=lambda *args: stages.append(args), stopped=stop)
    assert ("publish", None) not in stages


@pytest.mark.parametrize("part", ["p01.hdf", "O01", "p01.tmp.hdf", "b01", "x01"])
def test_excluded_cloud(tmp_path, monkeypatch, part):
    root = model(tmp_path)
    file = put(root / ("M." + part))
    original = Path.stat

    def offline(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        return simulated_info(info, st_file_attributes=0x400000) if path == file else info

    monkeypatch.setattr(Path, "stat", offline)
    result = RasCopy.copy(root, tmp_path / "out")
    assert not (result.folder / file.name).exists()
    if part in ("p01.hdf", "O01"):
        assert result.report.sizes["full"] - result.report.sizes["none"] == 4
        with pytest.raises(OSError, match="Cloud-only"):
            RasCopy.copy(root, tmp_path / "full", results="full")


@pytest.mark.parametrize("before", [True, False])
def test_changes_to_exclusions(tmp_path, before):
    root = model(tmp_path)
    made = [root / f"M.{name}" for name in ("O01", "p01.hdf", "b01", "x01", "p01.tmp.hdf")]
    for path in made if before else ():
        put(path)
    reviewed = RasCopy.plan(root).fingerprint
    for path in made if before else ():
        put(path, "DSS File=one.dss")
    attempts = []

    def save(stage, name):
        if stage == "recheck" and name is None:
            attempts.append(1)
            for path in made:
                put(path, "DSS File=../another.dss")
    RasCopy.copy(root, tmp_path / "out", progress=save, reviewed=reviewed)
    assert len(attempts) == 1


@pytest.mark.parametrize("attempts", [1, 2])
def test_reviewed_list_changes_while_copying(tmp_path, monkeypatch, attempts):
    root = model(tmp_path)
    first = RasCopy.plan(root)
    plan, stages = RasCopy.plan, []

    def later(*args, **kw):
        report = plan(*args, **kw)
        if stages.count("copying") == attempts and "recheck" in stages[-1:]:
            report.limitations.append("something new")
        return report

    def progress(stage, name):
        if stage == "copy" and name == "M.prj":
            stages.append("copying")
            if stages.count("copying") < attempts:  # Only its date, so that the copy is tried again.
                os.utime(root / "M.u01", (1, 1))
        elif name is None:
            stages.append(stage)
    monkeypatch.setattr(RasCopy, "plan", later)
    with pytest.raises(CopyChanged) as error:
        RasCopy.copy(root, tmp_path / "out", reviewed=first.fingerprint, progress=progress)
    assert "something new" in error.value.report.limitations
    assert stages.count("copying") == attempts and "validate" not in stages
    assert not (tmp_path / "out").exists() and not list(tmp_path.glob(".ras-*"))


@pytest.mark.parametrize("value", ["", "  ", 123, False, "plan"])
def test_reviewed_must_be_a_fingerprint(tmp_path, monkeypatch, value):
    root = model(tmp_path)
    value = RasCopy.plan(root) if value == "plan" else value
    monkeypatch.setattr(RasCopy, "plan", lambda *a, **kw: pytest.fail("the project was looked at"))
    with pytest.raises(ValueError if isinstance(value, str) else TypeError, match="fingerprint"):
        RasCopy.copy(root, tmp_path / "out", reviewed=value)


@pytest.mark.parametrize("name", ["out.", "out ", "CON", "con.txt", "LPT2.log", "bad?", "bad*", "bad|"])
def test_raw_destination(tmp_path, monkeypatch, name):
    root = model(tmp_path)
    monkeypatch.setattr(writer, "_publish_directory_noreplace", lambda *a, **kw: pytest.fail("unsafe rename"))
    with pytest.raises(ValueError, match="destination"):
        RasCopy.copy(root, tmp_path / name)


@pytest.mark.parametrize("xml", [False, True])
def test_independent_text_comparison(tmp_path, monkeypatch, xml):
    root = model(tmp_path, 2)
    if xml:
        put(root / "M.rasmap", '<Mapper Name="KEEP"><Layer Filename="M.p01"/></Mapper>')
    else:
        p = root / "M.prj"
        p.write_bytes(p.read_bytes().replace(b"Test", b"KEEP"))
    write = writer._text_bytes
    monkeypatch.setattr(writer, "_text_bytes", lambda *a, **kw: write(*a, **kw).replace(b"KEEP", b"LOST"))
    with pytest.raises(ValueError, match="verification"):
        RasCopy.copy(root, tmp_path / "out", plans=[2])


@pytest.mark.parametrize("content", ["../e/a&#38;b.tif", "<![CDATA[../e/a&b.tif]]>"])
def test_vrt_values(tmp_path, content):
    root = terrain_model(tmp_path / "src")
    put(tmp_path / "e/a&b.tif")
    put(tmp_path / "src/T.vrt", f'<VRTDataset><SourceFilename relativeToVRT="">{content}</SourceFilename></VRTDataset>')
    out = RasCopy.copy(root, tmp_path / "out").folder
    text = next(out.rglob("*.vrt")).read_text()
    assert text.count("relativeToVRT") == 1 and 'relativeToVRT="1"' in text


def test_xml_quoted_attribute(tmp_path):
    root = model(tmp_path)
    put(tmp_path / "e/a.tif")
    line = """<Mapper><Layer Name="see filename='../e/a.tif'" Filename="../e/a.tif"/></Mapper>"""
    put(root / "M.rasmap", line)
    out = RasCopy.copy(root, tmp_path / "out", make_anyway=True).folder
    assert """Name="see filename='../e/a.tif'" """ in (out / "M.rasmap").read_text()


def test_single_line_and_duplicate_value(tmp_path):
    root = model(tmp_path)
    put(root / "M.prj", "Plan File=p01")
    out = RasCopy.copy(root, tmp_path / "out").folder
    assert (out / "M.prj").read_bytes().splitlines() == [b"Plan File=p01", b"Current Plan=p01"]
    raw = b"Met BC=../e/a.dss|Point DSS Filename=../e/a.dss"
    edit = dict(line=1, key="point dss filename", old="../e/a.dss", new="new.dss")
    assert writer._text_bytes(raw, [edit]) == raw.rsplit(b"=", 1)[0] + b"=new.dss"


def test_human_decision(tmp_path):
    root = model(tmp_path)
    put(root / "M.u01", "DSS File=missing.dss")
    with pytest.raises(CopyBlocked, match="person.*make_anyway=True"):
        RasCopy.copy(root, tmp_path / "out")
    assert "person" in RasCopy.copy.__doc__ and "make_anyway=True" in RasCopy.copy.__doc__


def test_public_copy_api_docs():
    docs = (Path(__file__).parents[1] / "docs/api/core.md").read_text("utf8")
    for name in ("RasCopy", "CopyPlan", "CopyResult", "CopyChanged", "CopyBlocked"):
        assert re.search(rf"::: ras_commander\.RasCopy\.{name}\n    options:\n      show_root_heading: true", docs)



@pytest.mark.skipif(os.name != "nt", reason="Windows hidden attribute")
def test_hidden_until_publish(tmp_path):
    def observe(stage, name):
        if stage == "copy":
            assert next(tmp_path.glob(".ras-*")).stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN
    out = RasCopy.copy(model(tmp_path), tmp_path / "out", progress=observe).folder
    assert not out.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN


def test_edit_verifies_hdf(tmp_path, monkeypatch):
    root = terrain_model(tmp_path / "src")
    def reject(*args):
        raise ValueError("HDF check called")
    monkeypatch.setattr(writer, "_verify_hdf", reject)
    with pytest.raises(ValueError, match="HDF check called"):
        RasCopy.copy(root, tmp_path / "out")


def test_post_validation_hard_link(tmp_path):
    def link(stage, name):
        if stage == "publish":
            os.link(next(tmp_path.glob(".ras-*")) / "M.u01", tmp_path / "outside")
    with pytest.raises(OSError, match="linked"):
        RasCopy.copy(model(tmp_path), tmp_path / "out", progress=link)
    assert not (tmp_path / "out").exists()


def test_creation_properties(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    for path, level in [(a, 1), (b, 9)]:
        with h5py.File(path, "w") as h:
            h.create_dataset("x", data=[1, 2], chunks=(1,), compression="gzip", compression_opts=level)
    with pytest.raises(ValueError, match="HDF dataset"):
        writer._verify_hdf(a, b, {}, lambda: None)


def test_pre_edit_hash(tmp_path):
    def change(stage, name):
        if stage == "edit":
            f = next(tmp_path.glob(".ras-*")) / name
            f.write_bytes(f.read_bytes() + b"Extra=1\n")
    with pytest.raises(OSError, match="Hash mismatch"):
        RasCopy.copy(model(tmp_path, 2), tmp_path / "out", plans=[2], progress=change)


def test_late_source_change(tmp_path):
    root = model(tmp_path)
    def save(stage, name):
        if stage == "publish":
            with (root / "M.u01").open("ab") as stream:
                stream.write(b" ")
    with pytest.raises(OSError, match="M.u01"):
        RasCopy.copy(root, tmp_path / "out", progress=save)


@pytest.mark.parametrize("fault", ["edit", "file", "reference"])
def test_invalid_finished_inventory(tmp_path, fault):
    root = model(tmp_path)
    report, finished = RasCopy.plan(root), RasCopy.plan(root)
    if fault == "edit":
        finished.changes.append({"file": "M.prj"})
    elif fault == "file":
        finished.files[0]["source"] = str(put(tmp_path / "outside.prj"))
    else:
        finished.paths.append({"source": str(put(tmp_path / "outside.dss"))})
    with pytest.raises(ValueError, match="Unresolved edit|External"):
        writer._validate(report, finished, root, [])


def test_hdf_string_padding(tmp_path):
    root = terrain_model(tmp_path / "src")
    key = "Terrain Filename"
    with h5py.File(root / "M.g01.hdf", "r+") as h:
        obj = h["Geometry"]
        del obj.attrs[key]
        tid = h5py.h5t.C_S1.copy()
        tid.set_size(8)
        tid.set_cset(h5py.h5t.CSET_UTF8)
        tid.set_strpad(h5py.h5t.STR_SPACEPAD)
        attr = h5py.h5a.create(obj.id, key.encode(), tid, h5py.h5s.create(h5py.h5s.SCALAR))
        attr.write(np.array(b"../T.hdf"), mtype=tid)
    with h5py.File(RasCopy.copy(root, tmp_path / "out").folder / "M.g01.hdf") as h:
        dtype = h["Geometry"].attrs.get_id(key).get_type()
        assert dtype.get_size() == 15
        assert dtype.get_strpad() == h5py.h5t.STR_SPACEPAD
        assert dtype.get_cset() == h5py.h5t.CSET_UTF8


def test_cancel_reading_final_inventory(tmp_path):
    root = model(tmp_path)
    (root / "M.g01").write_bytes(b"Geom Title=G\n" + b" " * (8 << 20))
    stages, polls = [], []

    def stopped():
        if stages[-1] == "validate":
            polls.append(1)
        return len(polls) == 3

    with pytest.raises(InterruptedError):
        RasCopy.copy(root, tmp_path / "out", progress=lambda stage, name: stages.append(stage), stopped=stopped)
    assert not (tmp_path / "out").exists()


def test_wide_hdf_blocks(tmp_path, monkeypatch):
    root = terrain_model(tmp_path / "src")
    with h5py.File(root / "M.g01.hdf", "r+") as h:
        h.create_dataset("wide", (1, 3 << 20), dtype="f4")
    read = writer.read_dataset
    blocks = []

    def record(obj, *args):
        value = read(obj, *args)
        if obj.name == "/wide":
            blocks.append(value.nbytes)
        return value
    monkeypatch.setattr(writer, "read_dataset", record)
    RasCopy.copy(root, tmp_path / "out")
    assert sum(blocks) == 24 << 20 and max(blocks) <= 4 << 20


def test_repair_reviewed_retry(tmp_path):
    root = model(tmp_path, 2)
    for n in (1, 2):
        put(root / f"M.u0{n}", f"DSS File=Rain{n}.dss")
    good = put(root / "Rain2.dss")
    first = RasCopy.plan(root)
    assert first.fingerprint == RasCopy.plan(root).fingerprint

    def change(stage, name):
        if stage == "copy":
            good.unlink(missing_ok=True)

    with pytest.raises(writer.CopyChanged) as error:
        RasCopy.copy(root, tmp_path / "out", reviewed=first.fingerprint, make_anyway=True, progress=change)
    assert not error.value.report.plans["02"]["can_run"]
    assert not (tmp_path / "out").exists() and not list(tmp_path.glob(".ras-*"))


def test_repair_reviewed_size(tmp_path):
    root = model(tmp_path)
    first = RasCopy.plan(root)
    put(root / "M.u01", "DSS File=../inputs/Rain.dss")
    put(tmp_path / "inputs/Rain.dss", "x" * 10000)
    with pytest.raises(writer.CopyChanged) as error:
        RasCopy.copy(root, tmp_path / "out", reviewed=first.fingerprint)
    assert not (tmp_path / "out").exists()
    assert error.value.report.sizes["none"] > first.sizes["none"]


def test_repair_compound_reference(tmp_path):
    with h5py.File(tmp_path / "a.hdf", "w") as h:
        target = h.create_group("target")
        dtype = np.dtype([("link", h5py.ref_dtype), ("values", h5py.vlen_dtype(np.dtype("i4")))])
        def value():
            a = np.empty((), dtype=dtype)
            a["link"][()] = target.ref
            a["values"][()] = np.array([1, 2])
            return a[()]
        a, b = value(), value()
        assert writer._same_values(a, b, h, h)
        b["values"][1] = 3
        assert not writer._same_values(a, b, h, h)


def test_repair_encoding(tmp_path):
    raw = b"\xef\xbb\xbfName=\xe9\n"
    edit = dict(line=1, old=raw.decode("cp1252").strip(), new="Name=Test")
    assert writer._text_bytes(raw, [edit]) == b"Name=Test\n"


def test_repair_overflow(tmp_path):
    original = tmp_path / "source.hdf"
    target = tmp_path / "temporary.hdf"
    with h5py.File(original, "w") as h:
        h.create_dataset("name", data=np.bytes_("a"))
    shutil.copy(original, target)
    edit = dict(object="/name", dataset=True, index=0, old="a", new="long")
    with pytest.raises(ValueError, match="source.hdf"):
        writer._edit(original, target, [edit], lambda: None)


def test_repair_fingerprint_across_processes(tmp_path):
    import subprocess
    import sys
    from ras_commander import CopyChanged

    root = model(tmp_path)
    report = RasCopy.plan(root)
    script = "import sys; from ras_commander import RasCopy; print(RasCopy.plan(sys.argv[1]).fingerprint)"
    (root / "M.u01").touch()
    other = subprocess.check_output([sys.executable, "-B", "-c", script, str(root)], text=True)
    assert other.strip().splitlines()[-1] == report.fingerprint
    assert CopyChanged is writer.CopyChanged
    with pytest.raises(CopyChanged):
        RasCopy.copy(root, tmp_path / "out", results="full", reviewed=report.fingerprint)
    assert RasCopy.copy(root, tmp_path / "out", reviewed=report.fingerprint).folder.is_dir()
