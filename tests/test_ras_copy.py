"""Read-only copy planning on small, invented HEC-RAS projects."""

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
from time import perf_counter

import h5py
import pytest

from ras_commander import CopyPlan, RasCopy


def put(path, text="data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("cp1252"))
    return path


def model(tmp_path, count=1):
    root = tmp_path / "model"
    rows = "Proj Title=Test\nCurrent Plan=p01\nGeom File=g01\n"
    put(root / "M.g01", "Geom Title=G")
    for n in range(1, count + 1):
        rows += f"Plan File=p{n:02}\nUnsteady File=u{n:02}\n"
        put(root / f"M.p{n:02}", f"Plan Title={n}\nGeom File=g01\nFlow File=u{n:02}\n")
        put(root / f"M.u{n:02}", "Flow Title=Rain")
    put(root / "M.prj", rows)
    return root


def names(report):
    return {Path(f["source"]).name for f in report.files}


def test_missing_is_local_and_report_is_read_only(tmp_path):
    root = model(tmp_path, 2)
    put(root / "M.u01", "Precipitation Mode=Enable\nMet BC=Precipitation|Gridded DSS Filename=rain.dss")
    before = {f: f.read_bytes() for f in root.iterdir()}
    r = RasCopy.plan(root / "M.prj")
    assert isinstance(r, CopyPlan)
    assert json.loads(json.dumps(r.to_dict()))["version"] == 1 and r.schema
    with pytest.raises(FrozenInstanceError):
        r.answer = "ok"
    assert r.answer == "Can't be run as it is"
    assert not r.plans["01"]["can_run"] and r.plans["02"]["can_run"]
    assert any(b["line"] == 2 and b["old"] == "rain.dss" for b in r.plans["01"]["blockers"])
    assert {f: f.read_bytes() for f in root.iterdir()} == before


def test_off_and_gate_override(tmp_path):
    root = model(tmp_path)
    put(root / "M.u01", "Use Restart= 0\nRestart Filename=gone.rst\n"
        "Boundary Location=one\nDSS File=Z:\\absent\\rain.dss\nUse DSS=False\n"
        "Precipitation Mode=Disable\nMet BC=Precipitation|Gridded DSS Filename=rain.dss\n")
    r = RasCopy.plan(root)
    assert r.answer == "Every plan can be run"
    assert sum(p["access"] == "switched off" for p in r.paths) == 3
    assert sum(o["reason"] == "switched off" for o in r.omitted) == 3
    put(root / "M.u01", "Boundary Location=one\nGate Use DSS=True\nDSS File=Z:\\gone.dss\nUse DSS=False")
    assert not RasCopy.plan(root).plans["01"]["can_run"]


@pytest.mark.parametrize("line", [r"Invented=..\alien.xyz", "Invented=alien.dss", "Odd=/tmp/a.xyz"])
def test_unknown_blocks(tmp_path, line):
    root = model(tmp_path)
    put(root / "M.u01", line)
    assert any(b["access"] == "not understood" for b in RasCopy.plan(root).plans["01"]["blockers"])


def test_names_and_destinations(tmp_path):
    root = model(tmp_path)
    rain = put(tmp_path / "A/Rain.dss")
    put(tmp_path / "B/rain.dss", "different")
    put(tmp_path / "B/rain.dsc")
    put(tmp_path / "A/Müller.dss")
    put(root / "M.u01", f'DSS File="..\\A\\Rain.dss"\r\r\nDSS File={rain}\n'
        "DSS File=../a/RAIN.DSS\nDSS File=../B/rain.dss\nDSS File=../A/Müller.dss")
    put(root / "M.p01", "Geom File=g01\nFlow File=u01\nDSS File=../A/Rain.dss\nDSS Export Filename=../new/out.dss")
    r = RasCopy.plan(root)
    assert r.plans["01"]["can_run"]
    dss = [f["destination"] for f in r.files if f["kind"] == "DSS" and f["destination"].endswith(".dss")]
    catalog = next(Path(f["destination"]) for f in r.files if f["destination"].endswith(".dsc"))
    assert catalog.with_suffix(".dss").as_posix() in dss
    assert len(dss) == 3 and all(d.startswith("DSS/") for d in dss)
    assert len({Path(d).parent.as_posix().lower() for d in dss if d.lower().endswith("rain.dss")}) == 2
    assert len({p["destination"] for p in r.paths if p["access"] == "both"}) == 1
    assert sum(p["access"] == "both" for p in r.paths) == 4
    assert any(e["old"] == "../new/out.dss" and ".." not in e["new"] for e in r.changes)
    assert "Müller.dss" in names(r)


@pytest.mark.parametrize("results", ["none", "full"])
def test_subset_and_mapper(tmp_path, results):
    root = model(tmp_path, 5)
    put(root / "M.rasmap", '<RASMapper><Layer Filename="M.p01.hdf"><Layer Filename="gone.tif"/></Layer>'
        '<Layer Filename="keep.shp"/><RASProjectionFilename Filename="crs.prj"/>'
        '<Layer Type="Web Imagery" Filename="Z:\\Users\\Me\\AppData\\x.xml"/></RASMapper>')
    put(root / "crs.prj", "PROJCS[example]")
    for ext in ("shp", "shx", "dbf", "prj", "cpg"):
        put(root / f"keep.{ext}")
    r = RasCopy.plan(root, plans=["02", 4], results=results)
    assert set(r.plans) == {"02", "04"} and r.plans["02"]["can_run"]
    assert {"M.p02", "M.p04", "keep.dbf", "keep.shx", "keep.cpg", "keep.prj"} <= names(r)
    assert not {"M.p01", "M.u05", "gone.tif"} & names(r)
    assert sum(f["kind"] == "geometry" for f in r.files) == 1
    assert all("/" in f["destination"] for f in r.files if f["kind"] == "projection")
    assert any("gone.tif" in e["old"] and not e["new"] for e in r.changes)
    assert any("Current Plan=p02" in e["new"] for e in r.changes)
    assert any("Unsteady File=u03" in e["old"] and not e["new"] for e in r.changes)
    assert any("web" in o["reason"] for o in r.omitted)


def test_hdf_vrt_sidecars_and_metadata_only(tmp_path, monkeypatch):
    root = model(tmp_path)
    with h5py.File(root / "M.g01.hdf", "w") as h:
        node = h.create_dataset("Geometry/Deep/Cells", (10000000,), dtype="f4")
        node.attrs["Land Cover Filename"] = b"..\\Cover.hdf"
        h.attrs["Terrain Filename"] = "Terrain/T.hdf"
    (root / "Terrain").mkdir()
    for path in [root / "Terrain/T.hdf", tmp_path / "Cover.hdf", root / "M.u01.hdf"]:
        with h5py.File(path, "w"):
            pass
    put(tmp_path / "Cover.tif")
    tile = put(tmp_path / "elev.tif")
    put(root / "Terrain/T.vrt", f'<VRTDataset><SourceFilename relativeToVRT="0">{tile}</SourceFilename></VRTDataset>')
    for ext in ("dss", "dsc"):
        put(root / f"M.{ext}")
    monkeypatch.setattr(h5py.Dataset, "__getitem__", lambda *a: pytest.fail("read dataset"))
    r = RasCopy.plan(root)
    assert r.plans["01"]["can_run"]
    assert {"Cover.hdf", "Cover.tif", "T.vrt", "elev.tif", "M.u01.hdf", "M.dss", "M.dsc"} <= names(r)
    assert any(e.get("object") == "/Geometry/Deep/Cells" and e["attribute"] == "Land Cover Filename"
               and "Land cover" in e["new"] for e in r.changes)
    assert any(e["old"] == str(tile) and "elev.tif" in e["new"] for e in r.changes)
    assert any(e["old"] == "0" and e["new"] == "1" for e in r.changes)


def test_prior_result_and_sizes(tmp_path):
    root = model(tmp_path, 2)
    for n in (1, 2):
        with h5py.File(root / f"M.p0{n}.hdf", "w") as h:
            h.create_group("Results")
    put(root / "M.u02", "Prior WS Filename=M.p01.hdf")
    r = RasCopy.plan(root, plans=[2])
    assert "M.p01.hdf" in names(r) and "M.p02.hdf" not in names(r)
    assert "M.p01" not in names(r)
    full = RasCopy.plan(root, plans=[2], results="full")
    assert "M.p02.hdf" in names(full)
    assert full.sizes == r.sizes == {"none": sum(f["size"] for f in r.files),
                                     "full": sum(f["size"] for f in full.files)}


def test_prepared_set_never_mixed(tmp_path):
    root = model(tmp_path)
    put(root / "M.b01", "DSS File=../old.dss\nUse DSS=True")
    with h5py.File(root / "M.p01.tmp.hdf", "w"):
        pass
    r = RasCopy.plan(root)
    assert r.plans["01"]["prepare_again"]
    assert not {"M.b01", "M.p01.tmp.hdf"} & names(r)
    assert any("x01" in o["reason"] for o in r.omitted)
    assert any(p["old"] == "../old.dss" and p["access"] == "read" for p in r.paths)


def test_sediment_xml_and_encoding(tmp_path):
    root = model(tmp_path)
    put(root / "M.p01", "Geom File=g01\nFlow File=u01\nSediment File=s01")
    put(root / "M.s01", '<Data><DSS File="../a&amp;b.dss" Path="/A/B/"/></Data>')
    put(tmp_path / "a&b.dss")
    assert "a&b.dss" in names(RasCopy.plan(root))
    (root / "M.s01").write_bytes("<Data/>".encode("utf-16"))
    assert not RasCopy.plan(root).plans["01"]["can_run"]


def test_many_plans(tmp_path):
    root = model(tmp_path, 300)
    start = perf_counter()
    r = RasCopy.plan(root)
    print(f"300 plans in {perf_counter() - start:.3f} s")
    assert len(r.plans) == 300 and r.answer == "Every plan can be run"


def test_public_exports_and_bad_selection(tmp_path):
    import ras_commander

    assert {"RasCopy", "CopyPlan"} <= set(ras_commander.__all__)
    root = model(tmp_path)
    for kwargs in ({"plans": []}, {"plans": [2]}, {"results": "invalid"}):
        with pytest.raises(ValueError):
            RasCopy.plan(root, **kwargs)
    put(root / "another.prj", "Plan File=p01")
    with pytest.raises(ValueError):
        RasCopy.plan(root)


def test_missing_declared_flow_only_blocks_its_owner(tmp_path):
    root = model(tmp_path, 2)
    (root / "M.u01").unlink()
    r = RasCopy.plan(root)
    assert not r.plans["01"]["can_run"] and r.plans["02"]["can_run"]


def test_mapper_unknown_owner_and_root_shape(tmp_path):
    root = model(tmp_path)
    put(root / "M.rasmap", '<RASMapper><Layer Filename="area.shp"/><Layer Filename="overlay.tif"/></RASMapper>')
    for ext in ("shp", "dbf", "shx", "prj"):
        put(root / f"area.{ext}")
    put(root / "overlay.tif")
    r = RasCopy.plan(root)
    shape = [Path(f["destination"]) for f in r.files if Path(f["source"]).stem == "area"]
    assert len(shape) == 4 and len({f.parent for f in shape}) == 1
    assert shape[0].parent != Path(".")
    assert "overlay.tif" in names(r)


def test_virtual_dependencies_and_invalid_results(tmp_path):
    root = model(tmp_path)
    with h5py.File(root / "M.g01.hdf", "w") as h:
        h.attrs["Infiltration Filename"] = "loss.hdf"
    with h5py.File(root / "loss.hdf", "w") as h:
        h.attrs["Virtual Dependencies"] = [b"../Soil.hdf", b"../Other.hdf"]
    for name in ("Soil", "Other"):
        with h5py.File(tmp_path / f"{name}.hdf", "w"):
            pass
    with h5py.File(root / "M.p01.hdf", "w") as h:
        h.create_group("Geometry")
    r = RasCopy.plan(root, results="full")
    assert {"Soil.hdf", "Other.hdf"} <= names(r)
    assert not r.plans["01"]["can_run"]
    assert RasCopy.plan(root).plans["01"]["can_run"]


def test_prepared_continuation_and_unproven_complete_set(tmp_path):
    root = model(tmp_path)
    for suffix in ("c01", "x01"):
        put(root / f"M.{suffix}")
    put(root / "M.b01", " Write DSS File = T\r\r\n..\\unsafe.dss")
    with h5py.File(root / "M.p01.tmp.hdf", "w"):
        pass
    r = RasCopy.plan(root)
    assert any(p["access"] == "written" and p["old"] == "..\\unsafe.dss" and p["excluded"] for p in r.paths)
    assert r.plans["01"]["prepare_again"] and "M.b01" not in names(r)


def test_unresolved_restart_and_unknown_file(tmp_path):
    root = model(tmp_path)
    for content in ("Use Restart=-1\nRestart Filename=", "Mystery=unknown.xyz", "Unexpected=foo/bar"):
        put(root / "M.u01", content)
        assert not RasCopy.plan(root).plans["01"]["can_run"]


def test_prior_plan_token_and_data_file(tmp_path):
    root = model(tmp_path, 2)
    put(root / "M.p02", "Geom File=g01\nFlow File=u02\nPrior Plan File=p01")
    with h5py.File(root / "M.p01.hdf", "w") as h:
        h.create_group("Results")
    assert "M.p01.hdf" in names(RasCopy.plan(root, plans=[2]))


def test_named_output_relocated_and_unused_input_not_read(tmp_path):
    root = model(tmp_path)
    put(root / "M.p01", "Geom File=g01\nFlow File=u01\nDSS File=Z:\\unavailable\\out.dss")
    put(root / "M.u01", "Use DSS=False\nDSS File=../missing.dss")
    r = RasCopy.plan(root)
    assert r.plans["01"]["can_run"]
    assert any(e["new"].startswith("DSS\\") and e["new"].endswith("out.dss") for e in r.changes)
    assert not any(e["old"].endswith("missing.dss") for e in r.changes)


def test_missing_enabled_boundary_file(tmp_path):
    root = model(tmp_path)
    put(root / "M.u01", "Boundary Location=one\nUse DSS=True\nDSS File=\nBoundary Location=two\n"
        "DSS File=other.dss\nUse DSS=True")
    put(root / "other.dss")
    assert not RasCopy.plan(root).plans["01"]["can_run"]


def test_mapper_missing_geometry_local(tmp_path):
    root = model(tmp_path, 2)
    put(root / "M.p02", "Geom File=g02\nFlow File=u02")
    put(root / "M.g02", "Geom Title=G2")
    put(root / "M.rasmap", '<RASMapper><Layer Type="RASGeometry" Filename="M.g02.hdf"/></RASMapper>')
    r = RasCopy.plan(root)
    assert r.plans["01"]["can_run"] and not r.plans["02"]["can_run"]


def test_unrecognized_hdf_filename_and_unsafe_output(tmp_path):
    root = model(tmp_path)
    put(root / "M.p01", "Geom File=g01\nFlow File=u01\nDSS File=../bad?.dss")
    assert not RasCopy.plan(root).plans["01"]["can_run"]
    put(root / "M.p01", "Geom File=g01\nFlow File=u01")
    with h5py.File(root / "M.g01.hdf", "w") as h:
        h.attrs["Mystery Filename"] = "lost.dss"
    assert any(p["access"] == "not understood" for p in RasCopy.plan(root).paths)


def test_do_not_trust_ambiguous_edits(tmp_path):
    root = model(tmp_path)
    put(root / "M.p01", "Geom File=g01\nFlow File=u01\nDSS File=M.g01")
    assert not RasCopy.plan(root).plans["01"]["can_run"]
    put(root / "M.p01", "Geom File=g01\nFlow File=u01")
    put(root / "M.rasmap", "broken")
    assert not RasCopy.plan(root).plans["01"]["can_run"]


def test_dss_drive_relative_and_default_extension(tmp_path):
    root = model(tmp_path)
    put(root / "input.dss")
    put(root / "M.u01", f"DSS File={root.drive}input")
    r = RasCopy.plan(root)
    assert r.plans["01"]["can_run"] and "input.dss" in names(r)


def test_mapper_preserves_unassigned_layer_and_prior_result(tmp_path):
    root = model(tmp_path, 2)
    put(root / "M.u02", "Prior WS Filename=M.p01.hdf")
    for n in (1, 99):
        with h5py.File(root / f"M.p{n:02}.hdf", "w") as h:
            h.create_group("Results")
    put(root / "M.rasmap", '<RASMapper><Layer Filename="M.p01.hdf"/><Layer Filename="M.p99.hdf"/></RASMapper>')
    r = RasCopy.plan(root)
    assert {"M.p01.hdf", "M.p99.hdf"} <= names(r)
    assert not any(e["file"].endswith("rasmap") for e in r.changes)


def test_project_cannot_double_as_a_shape_projection(tmp_path):
    root = model(tmp_path)
    for ext in ("shp", "dbf", "shx"):
        put(root / f"M.{ext}")
    put(root / "M.rasmap", '<RASMapper><Layer Filename="M.shp"/></RASMapper>')
    r = RasCopy.plan(root)
    assert next(f for f in r.files if f["kind"] == "project")["destination"] == "M.prj"
    assert not r.plans["01"]["can_run"]


def test_case_insensitive_collision_with_project_folder(tmp_path):
    root = model(tmp_path)
    put(root / "dss/1/Rain.dss")
    put(tmp_path / "rain.dss")
    put(root / "M.u01", "DSS File=../rain.dss\nDSS File=dss/1/Rain.dss")
    r = RasCopy.plan(root)
    assert len({f["destination"].lower() for f in r.files}) == len(r.files)
    assert "dss/1/Rain.dss" in {f["destination"] for f in r.files}
