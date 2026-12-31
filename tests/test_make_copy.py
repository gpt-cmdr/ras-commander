"""Exercise publication separately from the read-only inventory."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import CopyBlocked, RasCopy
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
        if stage == "recheck":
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
    assert len(attempts) == 2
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
        if stage == "recheck":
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
