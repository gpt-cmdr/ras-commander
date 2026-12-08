"""Native effective terrain (``rasmapper-effective-terrain/1`` and ``/2``) wiring in RasFim.

Unit tests use synthetic terrain HDFs and, where an engine is needed, the
installed ``ras2fim-batch`` (skipped when it lacks the method). Conformance to
RAS Mapper's export is qualified in ras-commander-fast-map
(``scripts/qualify_effective_terrain.py``); set
RAS_COMMANDER_FIM_EFFECTIVE_TERRAIN_CASE to a JSON document with
``terrain_hdf`` and ``export`` (a retained native export), or a list of such
cases, to re-run them through RasFim. Cases can provide public keyword
arguments in ``build_options`` and require ``exact_bits`` for valid values.
"""

import json
import os
from pathlib import Path

import numpy as np
import pytest

h5py = pytest.importorskip("h5py")
rasterio = pytest.importorskip("rasterio")

from ras_commander.fim import RasFim, _effective_terrain  # noqa: E402
from ras_commander.fim.errors import FimEngineError, FimUnsupportedError  # noqa: E402

from test_fim_terrain_mods import _polygon  # noqa: E402
from test_fim_terrain_scope_adr_velocity import _terrain  # noqa: E402


def _engine_with_method():
    try:
        return RasFim.supports_effective_terrain()
    except Exception:
        return False


def test_sampled_boundaries_require_advertised_engine_before_input_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(_effective_terrain._engine, "find_engine", lambda _: Path("engine"))
    monkeypatch.setattr(_effective_terrain, "engine_supports", lambda *a, **kw: True)
    monkeypatch.setattr(_effective_terrain, "_record", lambda _: {})
    with pytest.raises(FimUnsupportedError, match="does not advertise terrain-sampled"):
        RasFim.build_effective_terrain(
            tmp_path / "missing.hdf", tmp_path / "out.tif", sample_terrain_boundaries=True,
        )
    assert not (tmp_path / "out.tif").exists()


@pytest.mark.parametrize("value", ["false", 1, None])
def test_sampled_boundaries_requires_a_boolean(tmp_path, value):
    with pytest.raises(ValueError, match="must be a Boolean"):
        RasFim.build_effective_terrain(
            tmp_path / "missing.hdf", tmp_path / "out.tif", sample_terrain_boundaries=value,
        )


@pytest.mark.parametrize("extent,basis", [
    ("1234", "export"),
    (b"1234", "export"),
    (["0", "0", "1", "1"], "export"),
    ([0, 0, 1], "export"),
    ([0, 0, float("inf"), 1], "export"),
    ([1, 0, 0, 1], "export"),
    ([0, 0, 1, 1], "stored_map"),
])
def test_invalid_effective_terrain_extent_refuses_before_reads(tmp_path, extent, basis):
    with pytest.raises(ValueError, match="extent"):
        RasFim.build_effective_terrain(
            tmp_path / "missing.hdf", tmp_path / "out.tif", extent=extent, basis=basis,
        )


def test_downsample_refuses_older_engine_before_reads(tmp_path, monkeypatch):
    _fake_engine(monkeypatch, {"method_id": V2, "modifications": {}}, V2)
    with pytest.raises(FimUnsupportedError, match="does not advertise single-source export overviews"):
        RasFim.build_effective_terrain(tmp_path / "missing.hdf", tmp_path / "out.tif", downsample_factor=2)


@pytest.mark.parametrize("factor,basis,extent", [
    (True, "export", None), (3, "export", None), (2, "stored_map", None), (2, "export", [0, 0, 1, 1]),
])
def test_invalid_downsample_request_refuses_before_reads(tmp_path, factor, basis, extent):
    with pytest.raises(ValueError, match="downsample_factor"):
        RasFim.build_effective_terrain(
            tmp_path / "missing.hdf", tmp_path / "out.tif", basis=basis, extent=extent,
            downsample_factor=factor,
        )


def test_source_groups_follow_proven_priority(tmp_path):
    hdf = _terrain(tmp_path, ["coarse", "channel"], priorities=[1, 0], vrt=["channel", "coarse"])
    info = RasFim.top_priority_terrain_source(hdf)
    assert info["source_groups"] == ["T.channel", "T.coarse"]


def test_stage_writes_every_mask_and_the_stitch_tin(tmp_path):
    hdf = _terrain(tmp_path, ["coarse", "channel"], priorities=[1, 0])
    points = np.array([[0, 0, 1, 2], [1, 0, 2, 2], [0, 1, 3, 2]], dtype="<f8")
    triangles = np.array([[0, 1, 2]], dtype="<i4")
    with h5py.File(hdf, "a") as f:
        f["Terrain"].create_dataset("Stitch TIN Points", data=points)
        f["Terrain"].create_dataset("Stitch TIN Triangles", data=triangles)
        f["Terrain/T.coarse/0/Mask"][0, :4] = [3, 0, 1, 2]
    info = RasFim.top_priority_terrain_source(hdf)
    staged = _effective_terrain.stage(info, tmp_path)
    assert [Path(s["path"]).name for s in staged["sources"]] == ["T.channel.tif", "T.coarse.tif"]
    with h5py.File(hdf, "r") as f:
        for index, group in enumerate(["T.channel", "T.coarse"]):
            raw = (tmp_path / f"mask{index}.u1").read_bytes()
            assert raw == f[f"Terrain/{group}/0/Mask"][()].tobytes()
            assert staged["sources"][index]["mask"] == {
                "path": f"mask{index}.u1", "dtype": "|u1", "shape": [4, 65536],
            }
    assert (tmp_path / "tin_points.f8").read_bytes() == points.tobytes()
    assert (tmp_path / "tin_triangles.i4").read_bytes() == triangles.tobytes()
    assert staged["stitch_tin"]["triangles"]["shape"] == [1, 3]


def test_stage_without_a_stitch_tin(tmp_path):
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    staged = _effective_terrain.stage(RasFim.top_priority_terrain_source(hdf), tmp_path)
    assert staged["stitch_tin"] is None and len(staged["sources"]) == 1


def test_engine_without_the_method_is_refused(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["a", "b"], priorities=[0, 1])
    monkeypatch.setattr(_effective_terrain._engine, "find_engine", lambda path=None: Path("engine.exe"))
    monkeypatch.setattr(_effective_terrain._engine, "engine_method", lambda engine: {"sloping": {}})
    assert RasFim.supports_effective_terrain() is False
    with pytest.raises(FimUnsupportedError, match="rasmapper-effective-terrain/1"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif")


def test_modified_terrain_is_refused_before_the_engine(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["a", "b"], priorities=[0, 1], modifications=True)
    monkeypatch.setattr(_effective_terrain._engine, "find_engine", lambda path=None: Path("engine.exe"))
    monkeypatch.setattr(
        _effective_terrain._engine, "engine_method",
        lambda engine: {"effective_terrain": {"method_id": _effective_terrain.METHOD_ID}},
    )

    def no_engine(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("engine called for a modified terrain")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", no_engine)
    with pytest.raises(FimUnsupportedError, match="modifications"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif")
    assert not (tmp_path / "out.tif").exists()


def test_output_must_be_a_tif(tmp_path):
    with pytest.raises(ValueError, match=".tif"):
        RasFim.build_effective_terrain(tmp_path / "T.hdf", tmp_path / "out.vrt")


@pytest.mark.skipif(not _engine_with_method(), reason="installed engine lacks effective_terrain")
def test_real_engine_on_a_synthetic_single_source_terrain(tmp_path):
    """One source, mask everywhere: the effective terrain is the source on its own lattice."""
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    with h5py.File(hdf, "a") as f:
        f["Terrain/T.only/0/Mask"][...] = 1
    out = tmp_path / "out" / "effective.tif"
    receipt = RasFim.build_effective_terrain(hdf, out, threads=1, max_working_mib=256)
    assert receipt["method_id"] in (_effective_terrain.METHOD_ID, _effective_terrain.METHOD_ID_V2)
    assert receipt["modification_layers"] == []
    assert json.loads(out.with_suffix(".tif.json").read_text())["output"] == str(out)
    with rasterio.open(out) as a, rasterio.open(tmp_path / "T.only.tif") as b:
        assert a.nodata == -9999 and a.crs == b.crs
        got = a.read(1)
        assert got.shape[0] >= b.height - 1 and got.shape[1] >= b.width - 1
    assert not [p for p in out.parent.iterdir() if p.name.startswith(".effective-terrain-")]


_CASE = os.environ.get("RAS_COMMANDER_FIM_EFFECTIVE_TERRAIN_CASE")


@pytest.mark.skipif(not _CASE, reason="set RAS_COMMANDER_FIM_EFFECTIVE_TERRAIN_CASE for real qualification")
def test_real_terrain_matches_the_rasmapper_export(tmp_path):
    suite = json.loads(Path(_CASE).read_text(encoding="utf-8"))
    for index, case in enumerate(suite if isinstance(suite, list) else [suite]):
        out = tmp_path / f"effective-{index}.tif"
        options = dict(threads=4, max_working_mib=6144) | case.get("build_options", {})
        RasFim.build_effective_terrain(case["terrain_hdf"], out, **options)
        with rasterio.open(out) as a, rasterio.open(case["export"]) as b:
            assert (a.shape, a.transform, a.crs, a.nodata, a.dtypes) == (
                b.shape, b.transform, b.crs, b.nodata, b.dtypes,
            )
            for _, window in b.block_windows(1):
                mask = b.read_masks(1, window=window) != 0
                np.testing.assert_array_equal(a.read_masks(1, window=window) != 0, mask)
                if case.get("exact_bits"):
                    x, y = a.read(1, window=window), b.read(1, window=window)
                    np.testing.assert_array_equal(x[mask].view("u4"), y[mask].view("u4"))


def _fake_engine(monkeypatch, record, reported):
    """An engine advertising ``record`` that reports ``reported`` (None: no method_id)."""
    monkeypatch.setattr(_effective_terrain._engine, "find_engine", lambda path=None: Path("engine.exe"))
    monkeypatch.setattr(_effective_terrain._engine, "engine_method",
                        lambda engine: {"effective_terrain": record})
    monkeypatch.setattr(_effective_terrain._engine, "terrain_identity",
                        lambda *a, **k: {"epsg": 26915, "crs_identity": {"kind": "epsg"}})
    requests = []

    def run_engine(args, what, timeout=None):
        from types import SimpleNamespace

        requests.append(json.loads(Path(args[2]).read_text(encoding="utf-8")))
        out = Path(args[3])
        out.mkdir(parents=True)
        (out / "effective_terrain.tif").write_bytes(b"tif")
        report = {"status": "complete"}
        if reported is not None:
            report["method_id"] = reported
        (out / "report.json").write_text(json.dumps(report), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    return requests


V1, V2 = _effective_terrain.METHOD_ID, _effective_terrain.METHOD_ID_V2
S1, S2 = _effective_terrain.SCHEMA, _effective_terrain.SCHEMA_V2


@pytest.mark.parametrize("ignore_extent", [False, True])
def test_public_sampled_polygon_crop_verifies_output(tmp_path, monkeypatch, ignore_extent):
    from types import SimpleNamespace

    from rasterio.transform import from_origin

    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    with h5py.File(hdf, "a") as file:
        _polygon(file.create_group("Modifications"), "Pad", 0, gen=1)
    capability = {"request_field": "sample_terrain_boundaries", "schema": S2, "basis": "export"}
    _fake_engine(monkeypatch, {"method_id": V2, "modifications": {},
                              "terrain_sampled_boundaries": capability}, V2)
    extent = [500011, 3999951, 500029, 3999989]

    def run_engine(args, what, timeout=None):
        request_path, out = Path(args[2]), Path(args[3])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request["schema"] == S2
        assert request["sample_terrain_boundaries"] is True
        assert request["extent"] == extent
        [layer] = request["modification_layers"]
        assert layer["kind"] == "polygon" and layer["name"] == "Pad"
        assert layer["features"][0]["generate_boundary"]
        out.mkdir()
        origin = (500000, 4000000) if ignore_extent else (500010, 3999990)
        width, height = (300, 260) if ignore_extent else (10, 20)
        with rasterio.open(out / "effective_terrain.tif", "w", driver="GTiff", width=width,
                           height=height, count=1, dtype="float32", transform=from_origin(*origin, 2, 2)):
            pass
        (out / "report.json").write_text(json.dumps({"status": "complete", "method_id": V2}))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    output = tmp_path / "out.tif"
    if ignore_extent:
        with pytest.raises(FimEngineError, match="does not match the requested extent"):
            RasFim.build_effective_terrain(hdf, output, extent=extent, sample_terrain_boundaries=True)
        assert not output.exists()
    else:
        receipt = RasFim.build_effective_terrain(hdf, output, extent=extent, sample_terrain_boundaries=True)
        assert output.is_file() and receipt["extent"] == extent


def test_failed_publication_restores_previous_raster_and_receipt(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    produced = work / "result.tif"
    output = tmp_path / "terrain.tif"
    sidecar = tmp_path / "terrain.tif.json"
    produced.write_bytes(b"new terrain")
    output.write_bytes(b"old terrain")
    sidecar.write_bytes(b"old receipt")
    replace = os.replace

    def fail_receipt(source, destination):
        if Path(source) == work / "receipt.json" and destination == sidecar:
            assert not sidecar.exists()
            assert output.read_bytes() == b"new terrain"
            raise PermissionError("receipt blocked")
        return replace(source, destination)

    monkeypatch.setattr(_effective_terrain.os, "replace", fail_receipt)
    with pytest.raises(PermissionError, match="receipt blocked"):
        _effective_terrain._publish(produced, output, {"new": True}, work)
    assert output.read_bytes() == b"old terrain"
    assert sidecar.read_bytes() == b"old receipt"


def test_publication_refuses_overlapping_writer(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    output = tmp_path / "terrain.tif"
    sidecar = tmp_path / "terrain.tif.json"
    for work in (first, second):
        work.mkdir()
        (work / "result.tif").write_bytes(work.name.encode())
    replace = os.replace

    def try_second_writer(source, destination):
        if Path(source) == first / "receipt.json" and destination == sidecar:
            with pytest.raises(FimEngineError, match="output is locked"):
                _effective_terrain._publish(second / "result.tif", output, {"writer": "second"}, second)
        return replace(source, destination)

    monkeypatch.setattr(_effective_terrain.os, "replace", try_second_writer)
    _effective_terrain._publish(first / "result.tif", output, {"writer": "first"}, first)
    assert output.read_bytes() == b"first"
    assert json.loads(sidecar.read_text()) == {"writer": "first"}


@pytest.mark.parametrize("cell", [4.0, 3.28])
def test_full_downsample_stages_overview_and_keeps_original_source(tmp_path, monkeypatch, cell):
    from types import SimpleNamespace

    from rasterio.enums import Resampling
    from rasterio.transform import from_origin

    hdf = _terrain(tmp_path, ["only"], priorities=[0], mask_tiles=1)
    original = tmp_path / "T.only.tif"
    values = np.arange(64 * 32, dtype=np.float32).reshape(32, 64)
    with rasterio.open(
        original, "w", driver="GTiff", width=64, height=32, count=1, dtype="float32",
        crs="EPSG:2275", transform=from_origin(740000, 3800000, cell, cell), nodata=-9999,
    ) as dataset:
        dataset.write(values, 1)
        dataset.build_overviews([2], Resampling.average)
    registered_cell = max(((740000 + 64 * cell) - 740000) / 64, (3800000 - (3800000 - 32 * cell)) / 32)
    if cell != 4.0:
        assert cell != registered_cell
    with h5py.File(hdf, "a") as file:
        registered = file["Terrain/T.only"].create_group("1")
        mask = np.full((1, 65536), 3, dtype=np.uint8)
        registered.create_dataset("Mask", data=mask)

    capability = {"field": "base_overview", "scope": "single-source"}
    _fake_engine(monkeypatch, {"method_id": V2, "modifications": {}, "export_base_overview": capability}, V2)

    def run_engine(args, what, timeout=None):
        if what == "terrain-info":
            assert timeout == 15
            return SimpleNamespace(returncode=0, stdout='{"epsg":2275}', stderr="")
        request_path, out = Path(args[2]), Path(args[3])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request["schema"] == S2
        assert request["grid"] == {"origin_x": 740000, "origin_y": 3800000, "width": 16,
                                    "height": 8, "cell_size": registered_cell * 4}
        source = request["sources"][0]
        assert Path(source["path"]) == original
        staged = source["base_overview"]
        assert (request_path.parent / staged["mask"]["path"]).read_bytes() == mask.tobytes()
        with rasterio.open(staged["path"]) as dataset:
            with rasterio.open(original, overview_level=0) as reference:
                np.testing.assert_array_equal(dataset.read(1), reference.read(1))
            assert dataset.transform.a == cell * 2
        out.mkdir()
        (out / "effective_terrain.tif").write_bytes(b"tif")
        (out / "report.json").write_text(json.dumps({"status": "complete", "grid": request["grid"]}))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    output = tmp_path / "out.tif"
    report = RasFim.build_effective_terrain(hdf, output, downsample_factor=4, timeout=15)
    assert report["downsample_factor"] == 4
    assert report["base_overview_level"] == 1
    assert output.is_file()

    with h5py.File(hdf, "a") as file:
        del file["Terrain/T.only/1/Mask"]
    with pytest.raises(FimUnsupportedError, match="level-1 render mask"):
        RasFim.build_effective_terrain(hdf, tmp_path / "missing-mask.tif", downsample_factor=4)
    assert not (tmp_path / "missing-mask.tif").exists()


@pytest.mark.parametrize("record, reported, schema", [
    # Current engine: /2 only, both request schemas, /2 receipts for both.
    ({"method_id": V2, "request_schemas": [S1, S2], "modifications": {"supported": {}}}, V2, S2),
    # Interim engine: /2 with /1 listed as compatible.
    ({"method_id": V2, "compatible_method_ids": [V1], "modifications": {}}, V2, S2),
    # /2 without a modifications record: schema 1, which may report /2.
    ({"method_id": V2}, V2, S1),
    # Older /1-only engine, with and without a reported method_id.
    ({"method_id": V1}, V1, S1),
    ({"method_id": V1}, None, S1),
])
def test_unmodified_terrain_on_every_engine_generation(tmp_path, monkeypatch, record, reported, schema):
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    requests = _fake_engine(monkeypatch, record, reported)
    assert RasFim.supports_effective_terrain() is True
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif")
    assert requests[0]["schema"] == schema and requests[0]["modifications"] == 0
    assert receipt["method_id"] == (reported or V1)
    assert receipt["modification_layers"] == []


@pytest.mark.parametrize("record, reported", [
    ({"method_id": V2, "request_schemas": [S1, S2], "modifications": {}}, V1),  # schema 2 must report /2
    ({"method_id": V1}, "rasmapper-effective-terrain/9"),
])
def test_unexpected_reported_method_is_an_engine_error(tmp_path, monkeypatch, record, reported):
    from ras_commander.fim.errors import FimEngineError

    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    _fake_engine(monkeypatch, record, reported)
    with pytest.raises(FimEngineError, match="reported method"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif")
    assert not (tmp_path / "out.tif").exists()


def test_engine_without_schema_2_is_not_used_for_modifications(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    _fake_engine(monkeypatch, {"method_id": V2, "request_schemas": [S1], "modifications": {}}, V2)
    assert _effective_terrain.engine_supports(Path("engine.exe"), modifications=True) is False
    assert _effective_terrain.engine_supports(Path("engine.exe")) is True


# ESRI:102630 is NAD83 / Alabama West (US survey feet). PROJ identifies it only
# by its ESRI code: EPSG has no US-feet Alabama West CRS (EPSG:26930 is metres).
ESRI_ONLY_CRS = "ESRI:102630"


def _esri_only_terrain(root):
    """Synthetic single-source terrain whose source TIFF is in ESRI:102630."""
    from rasterio.crs import CRS

    hdf = _terrain(root, ["only"], priorities=[0])
    with h5py.File(hdf, "a") as f:
        f["Terrain/T.only/0/Mask"][...] = 1
    with rasterio.open(Path(root) / "T.only.tif", "r+") as src:
        src.crs = CRS.from_user_input(ESRI_ONLY_CRS)
    with rasterio.open(Path(root) / "T.only.tif") as src:
        assert src.crs.to_epsg() is None
    return hdf


@pytest.mark.parametrize("pin", [None, "f15e991dcc6bd62d"])
def test_esri_only_crs_is_refused_with_the_engine_epsg_requirement(tmp_path, monkeypatch, pin):
    """The effective-terrain request needs an EPSG code: the engine labels the
    output GeoTIFF from it. A WKT pin cannot replace it, so the refusal says
    so and names the RAS Mapper export, before anything is staged or run."""
    hdf = _esri_only_terrain(tmp_path)
    requests = _fake_engine(monkeypatch, {"method_id": V2, "request_schemas": [S1, S2],
                                          "modifications": {}}, V2)
    with pytest.raises(FimUnsupportedError) as caught:
        RasFim.build_effective_terrain(hdf, tmp_path / "out" / "e.tif", terrain_crs_fnv1a64=pin)
    message = str(caught.value)
    assert "ESRI:102630" in message and "has no EPSG code" in message
    assert "writes the output GeoTIFF's CRS" in message
    assert "export_rasmapper_terrain" in message
    assert ("does not replace it" in message) is (pin is not None)
    assert requests == []
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())


def _engine_with_crs_any():
    try:
        from ras_commander.fim import _engine
        return _engine.crs_any(_effective_terrain._record(_engine.find_engine(None)))
    except Exception:
        return False


@pytest.mark.skipif(not _engine_with_method() or _engine_with_crs_any(),
                    reason="installed engine lacks effective_terrain, or takes any CRS (test_fim_crs_any)")
def test_real_engine_reports_no_epsg_for_an_esri_only_terrain(tmp_path):
    """The installed engine identifies no EPSG code for ESRI:102630 either; the
    request is refused in RasFim with the actionable reason, even with the
    engine's own WKT hash supplied."""
    import subprocess

    from ras_commander.fim import _engine

    hdf = _esri_only_terrain(tmp_path)
    engine = _engine.find_engine(None)
    info = json.loads(subprocess.run(
        [str(engine), "terrain-info", str(tmp_path / "T.only.tif")],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert info.get("epsg") is None and info.get("crs_wkt_fnv1a64")
    with pytest.raises(FimUnsupportedError, match="has no EPSG code"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out" / "e.tif",
                                       terrain_crs_fnv1a64=info["crs_wkt_fnv1a64"])


def test_misnamed_rasmap_group_is_unmodified_and_reported_in_the_receipt(tmp_path, monkeypatch):
    """Layers in a "Hydroconnectors" group are not applied by RAS Mapper: the
    terrain builds unmodified and the receipt carries the reason code."""
    hdf = _terrain(tmp_path, ["only"], priorities=[0], modifications=True)
    rasmap = tmp_path / "m.rasmap"
    rasmap.write_text(
        '<RASMapper><Terrains><Layer Name="T" Type="TerrainLayer" Filename=".\\T.hdf">'
        '<Layer Name="Hydroconnectors" Type="ElevationModificationGroup">'
        '<Layer Name="Channel" Type="GroundLineModificationLayer" /></Layer>'
        "</Layer></Terrains></RASMapper>",
        encoding="utf-8",
    )
    requests = _fake_engine(monkeypatch, {"method_id": V2, "request_schemas": [S1, S2],
                                          "modifications": {}}, V2)
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", rasmap_path=rasmap)
    assert requests[0]["modifications"] == 0 and requests[0]["modification_layers"] == []
    assert receipt["modification_layers"] == [] and receipt["hecras_version"] is None
    assert [(w["code"], w["group"]) for w in receipt["rasmap_warnings"]] == [
        ("modification_group_misnamed", "Hydroconnectors")
    ]


_STORED = {"method_id": V2, "request_schemas": [S1, S2], "modifications": {},
           "bases": ["export", "stored_map"],
           "stored_map": {"rule_id": _effective_terrain.STORED_MAP_RULE_ID}}


def _fake_basis_engine(monkeypatch, record, reported_basis):
    """``_fake_engine`` whose report echoes ``reported_basis`` (None: no basis field)."""
    requests = _fake_engine(monkeypatch, record, V2)
    run = _effective_terrain._engine.run_engine

    def run_engine(args, what, timeout=None):
        proc = run(args, what, timeout)
        if reported_basis is not None:
            out = Path(args[3]) / "report.json"
            report = json.loads(out.read_text(encoding="utf-8"))
            report["basis"] = reported_basis
            out.write_text(json.dumps(report), encoding="utf-8")
        return proc

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    return requests


def test_export_basis_requests_are_unchanged(tmp_path, monkeypatch):
    """The default sends no ``basis`` field, so old and new engines get the same request."""
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    requests = _fake_basis_engine(monkeypatch, _STORED, None)
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif")
    assert "basis" not in requests[0]
    assert receipt["basis"] == "export" and receipt["basis_rule_id"] is None
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="export")
    assert "basis" not in requests[1]


def test_stored_map_basis_is_sent_and_checked(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    requests = _fake_basis_engine(monkeypatch, _STORED, "stored_map")
    assert RasFim.supports_effective_terrain_basis("stored_map") is True
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert requests[0]["basis"] == "stored_map"
    assert receipt["basis"] == "stored_map"
    assert receipt["basis_rule_id"] == "rasmapper-stored-map-terrain/1"
    assert json.loads((tmp_path / "out.tif.json").read_text())["basis"] == "stored_map"


def test_stored_map_basis_reported_as_export_is_an_engine_error(tmp_path, monkeypatch):
    from ras_commander.fim.errors import FimEngineError

    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    _fake_basis_engine(monkeypatch, _STORED, None)
    with pytest.raises(FimEngineError, match="reported basis"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert not (tmp_path / "out.tif").exists()


@pytest.mark.parametrize("record", [
    {"method_id": V2, "request_schemas": [S1, S2], "modifications": {}},
    {"method_id": V2, "bases": ["export", "stored_map"]},  # no stored_map record
    {"method_id": V2, "bases": ["export"], "stored_map": {"rule_id": _effective_terrain.STORED_MAP_RULE_ID}},
])
def test_stored_map_basis_needs_the_engine_record(tmp_path, monkeypatch, record):
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    requests = _fake_basis_engine(monkeypatch, record, "stored_map")
    assert RasFim.supports_effective_terrain_basis("stored_map") is False
    assert RasFim.supports_effective_terrain_basis("export") is True
    with pytest.raises(FimUnsupportedError, match="basis 'stored_map'"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert requests == []


def test_stored_map_basis_refuses_multi_source_terrains_before_the_engine(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1])
    requests = _fake_basis_engine(monkeypatch, _STORED, "stored_map")
    with pytest.raises(FimUnsupportedError, match="composes several sources"):
        RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert requests == []


_COMPOSING = dict(_STORED, stored_map={"rule_id": _effective_terrain.STORED_MAP_RULE_ID,
              "multi_source": {"composition_rule_id": _effective_terrain.STORED_MAP_COMPOSITION_ID}})


def test_stored_map_basis_sends_multi_source_terrains_to_a_composing_engine(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1])
    requests = _fake_basis_engine(monkeypatch, _COMPOSING, "stored_map")
    # Lower-source CRS checks are covered by the multi-source export tests.
    monkeypatch.setattr(_effective_terrain, "_source_identities", lambda *a, **k: None)
    assert _effective_terrain.engine_composes_stored_map_sources(Path("engine.exe")) is True
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert requests[0]["basis"] == "stored_map" and len(requests[0]["sources"]) == 2
    assert receipt["basis"] == "stored_map"
    assert receipt["composition_rule_id"] == _effective_terrain.STORED_MAP_COMPOSITION_ID


def test_fast_map_0_23_composition_v2_is_accepted_and_recorded(tmp_path, monkeypatch):
    # Fast-Map 0.23.0 advertises /2 and keeps /1 only as legacy_composition_rule_id.
    record = dict(_STORED, stored_map={
        "rule_id": _effective_terrain.STORED_MAP_RULE_ID,
        "multi_source": {"composition_rule_id": _effective_terrain.STORED_MAP_COMPOSITION_ID_V2,
                         "legacy_composition_rule_id": _effective_terrain.STORED_MAP_COMPOSITION_ID}})
    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1])
    requests = _fake_basis_engine(monkeypatch, record, "stored_map")
    monkeypatch.setattr(_effective_terrain, "_source_identities", lambda *a, **k: None)
    assert _effective_terrain.engine_stored_map_composition(Path("engine.exe")) == \
        _effective_terrain.STORED_MAP_COMPOSITION_ID_V2
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert len(requests[0]["sources"]) == 2
    assert receipt["composition_rule_id"] == _effective_terrain.STORED_MAP_COMPOSITION_ID_V2


def test_installed_engine_composition_rule_is_accepted():
    # Runs where a real ras2fim-batch is installed (optional-fim CI); skipped elsewhere.
    from ras_commander.fim import _engine
    from ras_commander.fim.errors import FimEngineNotFoundError
    try:
        engine = _engine.find_engine(os.environ.get("RAS_COMMANDER_FIM_HORIZONTAL_ENGINE") or None)
    except FimEngineNotFoundError:
        pytest.skip("no installed ras2fim-batch engine")
    record = _effective_terrain._record(engine) or {}
    multi = record.get("stored_map", {}).get("multi_source")
    if not isinstance(multi, dict):
        pytest.skip("installed engine does not compose stored-map sources")
    assert _effective_terrain.engine_stored_map_composition(engine) == multi["composition_rule_id"]
    assert multi["composition_rule_id"] in _effective_terrain.STORED_MAP_COMPOSITION_IDS


def test_unknown_composition_rule_is_refused(monkeypatch):
    record = dict(_STORED, stored_map={"rule_id": _effective_terrain.STORED_MAP_RULE_ID,
                                       "multi_source": {"composition_rule_id": "rasmapper-stored-map-composition/9"}})
    monkeypatch.setattr(_effective_terrain, "_record", lambda engine: record)
    monkeypatch.setattr(_effective_terrain, "engine_supports", lambda engine: True)
    assert _effective_terrain.engine_composes_stored_map_sources(Path("engine.exe")) is False


def test_single_source_receipt_has_no_composition_rule(tmp_path, monkeypatch):
    hdf = _terrain(tmp_path, ["fine"], priorities=[0])
    _fake_basis_engine(monkeypatch, _COMPOSING, "stored_map")
    monkeypatch.setattr(_effective_terrain, "_source_identities", lambda *a, **k: None)
    receipt = RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", basis="stored_map")
    assert receipt["composition_rule_id"] is None


def test_composition_needs_the_stored_map_basis_record(monkeypatch):
    composing_without_basis = dict(_COMPOSING, bases=["export"])
    for record, expected in ((_STORED, False), (composing_without_basis, False), (_COMPOSING, True)):
        monkeypatch.setattr(_effective_terrain, "_record", lambda engine, r=record: r)
        monkeypatch.setattr(_effective_terrain, "engine_supports", lambda engine: True)
        assert _effective_terrain.engine_composes_stored_map_sources(Path("engine.exe")) is expected


def test_unknown_basis_is_a_value_error(tmp_path):
    with pytest.raises(ValueError, match="basis"):
        RasFim.build_effective_terrain(tmp_path / "T.hdf", tmp_path / "out.tif", basis="renderer")
    with pytest.raises(ValueError, match="basis"):
        _effective_terrain.engine_supports_basis(Path("engine.exe"), "renderer")


def test_supports_basis_without_an_engine(monkeypatch):
    from ras_commander.fim.errors import FimEngineNotFoundError

    def missing(path=None):
        raise FimEngineNotFoundError("no engine")

    monkeypatch.setattr(_effective_terrain._engine, "find_engine", missing)
    assert RasFim.supports_effective_terrain_basis("stored_map") is False
