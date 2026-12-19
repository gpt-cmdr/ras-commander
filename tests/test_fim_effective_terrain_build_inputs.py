"""Build-input identities are captured before staging and compared before publishing."""

import os
from types import SimpleNamespace

import pytest

from ras_commander.fim import _effective_terrain as et


def _info(tmp_path):
    hdf = tmp_path / "Terrain.hdf"
    src = tmp_path / "Terrain.source.tif"
    hdf.write_bytes(b"h" * 8)
    src.write_bytes(b"s" * 16)
    return {"terrain_hdf": str(hdf), "sources": [src.name]}, src


def test_build_inputs_record_terrain_hdf_and_sources(tmp_path):
    info, src = _info(tmp_path)
    inputs = et._build_inputs(info)
    assert inputs["terrain_hdf"]["size"] == 8
    assert [s["size"] for s in inputs["sources"]] == [16]
    assert inputs["sources"][0]["path"] == str(src.resolve())


def test_build_inputs_detect_a_source_edited_during_the_build(tmp_path):
    info, src = _info(tmp_path)
    before = et._build_inputs(info)
    assert et._build_inputs(info) == before
    stat = src.stat()
    src.write_bytes(b"s" * 17)
    os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert et._build_inputs(info) != before


def test_encroachment_copy_admission_checks_space_before_writing(tmp_path, monkeypatch):
    _, source = _info(tmp_path)
    terrain = tmp_path / "Terrain.hdf"
    results = tmp_path / "plan.p01.hdf"
    results.write_bytes(b"r" * 32)
    rasmap = tmp_path / "Project.rasmap"
    rasmap.write_text(
        '<RASMapper><Terrains><Layer Filename="Terrain.hdf"/></Terrains></RASMapper>',
        encoding="utf-8",
    )
    target = tmp_path / "native-project"
    monkeypatch.setattr(et.shutil, "disk_usage", lambda path: SimpleNamespace(free=55))
    with pytest.raises(et.FimEngineError, match="need 56 free bytes"):
        et._stage_encroachment_inputs(
            rasmap, terrain, source, "Encroachment", [results, results], target,
        )
    assert not target.exists()


def test_encroachment_stages_only_one_copy_of_a_shared_result(tmp_path, monkeypatch):
    h5py = pytest.importorskip("h5py")
    _, source = _info(tmp_path)
    terrain = tmp_path / "Terrain.hdf"
    results = tmp_path / "plan.p01.hdf"
    results.write_bytes(b"r" * 32)
    with h5py.File(terrain, "w") as f:
        layer = f.create_group("Modifications/Encroachment")
        for key in ("BaseResultsSourceFilename", "ResultsSourceFilename"):
            layer.attrs[key] = results.name.encode("ascii")
    rasmap = tmp_path / "Project.rasmap"
    rasmap.write_text(
        '<RASMapper><Terrains><Layer Filename="Terrain.hdf"/></Terrains></RASMapper>',
        encoding="utf-8",
    )
    originals = {p: p.read_bytes() for p in (terrain, source, results, rasmap)}
    # Archived inputs are often read-only; the scratch copies must not be.
    for path in originals:
        path.chmod(0o444)
    target = tmp_path / "native-project"
    required = sum(p.stat().st_size for p in (terrain, source, results))
    monkeypatch.setattr(et.shutil, "disk_usage", lambda path: SimpleNamespace(free=required))
    staged_map, staged_terrain, ancillary = et._stage_encroachment_inputs(
        rasmap, terrain, source, "Encroachment", [results, results], target,
    )
    assert staged_map.is_file() and not ancillary
    with h5py.File(staged_terrain) as f:
        staged_attrs = f["Modifications/Encroachment"].attrs
        assert staged_attrs["BaseResultsSourceFilename"] == staged_attrs["ResultsSourceFilename"]
        staged_result = (staged_terrain.parent /
                         os.fsdecode(staged_attrs["ResultsSourceFilename"])).resolve()
    assert list(target.glob("Results/*/*.hdf")) == [staged_result]
    copies = (staged_terrain, staged_result, staged_terrain.parent / source.name)
    assert all(path.stat().st_mode & 0o200 for path in copies)
    assert not any(path.stat().st_mode & 0o200 for path in originals)
    for path in originals:
        path.chmod(0o644)
    assert staged_result.read_bytes() == results.read_bytes()
    assert not staged_result.samefile(results)
    assert {p: p.read_bytes() for p in originals} == originals
