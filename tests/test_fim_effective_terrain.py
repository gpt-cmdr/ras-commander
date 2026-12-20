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


@pytest.mark.parametrize("value", ["false", 1, None])
def test_multi_source_downsampling_requires_a_boolean(tmp_path, value):
    with pytest.raises(ValueError, match="must be a Boolean"):
        RasFim.build_effective_terrain(
            tmp_path / "missing.hdf", tmp_path / "out.tif", allow_multi_source_downsampling=value,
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
    (True, "export", None), (3, "export", None), (2, "stored_map", None),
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


def _is_same_crs(a, b, bounds) -> bool:
    """Whether two definitions give the same coordinates (0.001 units) over ``bounds``.

    RAS Mapper labels an export from the project's projection file and Fast-Map
    from the source TIFF. The same CRS then often has rounded parameters in one
    and an EPSG code in the other, which ``==`` reports as different.
    """
    from pyproj import CRS, Transformer

    if not a or not b:
        return not a and not b
    if a == b:
        return True
    a, b = CRS.from_wkt(a.to_wkt()), CRS.from_wkt(b.to_wkt())
    units = [{axis.unit_conversion_factor for axis in crs.axis_info} for crs in (a, b)]
    if a.is_projected != b.is_projected or abs(max(units[0]) / max(units[1]) - 1) > 1e-9:
        return False
    if a.geodetic_crs.datum.name != b.geodetic_crs.datum.name:
        return False
    x = [bounds.left, bounds.right, bounds.left, bounds.right, (bounds.left + bounds.right) / 2]
    y = [bounds.bottom, bounds.bottom, bounds.top, bounds.top, (bounds.bottom + bounds.top) / 2]
    moved = Transformer.from_crs(a, b, always_xy=True).transform(x, y)
    return bool(np.allclose(moved, (x, y), rtol=0, atol=1e-3))


def test_same_crs_accepts_rounded_parameters_but_not_another_zone():
    from types import SimpleNamespace

    from rasterio.crs import CRS

    bounds = SimpleNamespace(left=384977., right=424437., bottom=1788863., top=1811553.)
    epsg = CRS.from_epsg(2965)
    wkt = epsg.to_wkt(version="WKT1_GDAL")
    rounded = CRS.from_wkt(wkt.replace(',AUTHORITY["EPSG","2965"]]', "]").replace(".333]", ".333333333]"))
    assert rounded != epsg
    assert _is_same_crs(rounded, epsg, bounds)
    assert not _is_same_crs(CRS.from_epsg(2966), epsg, bounds)
    assert not _is_same_crs(CRS.from_epsg(26973), epsg, bounds)
    assert not _is_same_crs(None, epsg, bounds)


@pytest.mark.skipif(not _CASE, reason="set RAS_COMMANDER_FIM_EFFECTIVE_TERRAIN_CASE for real qualification")
def test_real_terrain_matches_the_rasmapper_export(tmp_path):
    suite = json.loads(Path(_CASE).read_text(encoding="utf-8"))
    for index, case in enumerate(suite if isinstance(suite, list) else [suite]):
        out = tmp_path / f"effective-{index}.tif"
        options = dict(threads=4, max_working_mib=6144) | case.get("build_options", {})
        RasFim.build_effective_terrain(case["terrain_hdf"], out, **options)
        with rasterio.open(out) as a, rasterio.open(case["export"]) as b:
            assert (a.shape, a.transform, a.nodata, a.dtypes) == (b.shape, b.transform, b.nodata, b.dtypes)
            assert _is_same_crs(a.crs, b.crs, b.bounds), (a.crs, b.crs)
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


@pytest.mark.parametrize("advertised,argument,project,expected", [
    (True, "6.60", None, "6.6"),
    (True, None, "6.6", "6.6"),
    (True, "7.0.1", "6.6", None),
    (True, None, "7.1", None),
    (False, "6.6", None, None),
])
def test_unmodified_export_routes_legacy_edge_rule(tmp_path, monkeypatch, advertised,
                                                   argument, project, expected):
    from types import SimpleNamespace

    record = {"method_id": V2, "request_schemas": [S1, S2], "modifications": {}}
    if advertised:
        record["export_tin_legacy_edges"] = {
            "rule_id": "rasmapper-export-tin-legacy-edge/1", "basis": "export",
            "request_field": "hecras_version", "release": "6.6", "scope": "single-source-level-zero",
        }
    requests = _fake_engine(monkeypatch, record, V2)
    original = _effective_terrain._engine.run_engine

    def run_engine(args, what, timeout=None):
        proc = original(args, what, timeout)
        if requests[-1].get("hecras_version") == "6.6":
            report_path = Path(args[3]) / "report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["export_tin"] = {"legacy_edge_rule": "rasmapper-export-tin-legacy-edge/1"}
            report_path.write_text(json.dumps(report), encoding="utf-8")
        return proc

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    hdf = _terrain(tmp_path, ["only"], priorities=[0])
    receipt = RasFim.build_effective_terrain(
        hdf, tmp_path / "out.tif", hecras_version=argument,
        ras_object=SimpleNamespace(ras_version=project),
    )
    assert requests[0]["modifications"] == 0
    assert requests[0].get("hecras_version") == expected
    assert receipt["hecras_version"] == expected
    assert (receipt["hecras_version_basis"] is not None) == (expected is not None)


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


@pytest.mark.parametrize("source_has_data", [False, True])
def test_empty_crop_requires_opt_in_and_confirmed_source_coverage(tmp_path, monkeypatch, source_has_data):
    from types import SimpleNamespace

    from rasterio.transform import from_origin

    hdf = _terrain(tmp_path, ["only"], priorities=[0], mask_tiles=1)
    source_data = np.full((8, 8), -9999, dtype=np.float32)
    source_data[0, 0] = 100
    if source_has_data:
        source_data[3, 3] = 100
    with rasterio.open(
        tmp_path / "T.only.tif", "w", driver="GTiff", width=8, height=8, count=1,
        dtype="float32", nodata=-9999, crs="EPSG:2275", transform=from_origin(500000, 4000000, 2, 2),
    ) as source:
        source.write(source_data, 1)
    _fake_engine(monkeypatch, {"method_id": V2, "modifications": {}}, V2)
    extent = [500004, 3999988, 500012, 3999996]

    def run_engine(args, what, timeout=None):
        out = Path(args[3])
        out.mkdir()
        with rasterio.open(
            out / "effective_terrain.tif", "w", driver="GTiff", width=4, height=4, count=1,
            dtype="float32", nodata=-9999, crs="EPSG:2275",
            transform=from_origin(extent[0], extent[3], 2, 2),
        ) as cropped:
            cropped.write(np.full((4, 4), -9999, dtype=np.float32), 1)
        (out / "report.json").write_text(json.dumps({"status": "complete", "valid_pixels": 0}))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    output = tmp_path / "crop.tif"
    if source_has_data:
        with pytest.raises(FimEngineError, match=r"could not confirm an empty extent \(has_data\)"):
            RasFim.build_effective_terrain(hdf, output, extent=extent, empty_extent="nodata")
        assert not output.exists()
        return
    with pytest.raises(FimEngineError, match="No terrain data"):
        RasFim.build_effective_terrain(hdf, output, extent=extent)
    assert not output.exists()
    receipt = RasFim.build_effective_terrain(hdf, output, extent=extent, empty_extent="nodata")
    assert receipt["empty_extent"] and receipt["empty_extent_check"]["status"] == "empty"
    with rasterio.open(output) as raster:
        assert not raster.read_masks(1).any()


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


@pytest.mark.parametrize("cell,release,expected_hash", [
    (4.0, None, None), (3.28, None, None), (4.0, "6.6", "AXYZM"), (4.0, "7.0.1", "AX"),
])
def test_full_downsample_stages_overview_and_keeps_original_source(
    tmp_path, monkeypatch, cell, release, expected_hash,
):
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
    record = {"method_id": V2, "modifications": {}, "export_base_overview": capability}
    if release is not None:
        record["export_tin_registered_overview_order"] = {
            "rule_id": "rasmapper-registered-overview-segment-order/1",
            "request_field": "hecras_version", "releases": ["6.6", "7.0.1"],
        }
    _fake_engine(monkeypatch, record, V2)

    def run_engine(args, what, timeout=None):
        if what == "terrain-info":
            assert timeout == 15
            return SimpleNamespace(returncode=0, stdout='{"epsg":2275}', stderr="")
        request_path, out = Path(args[2]), Path(args[3])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request["schema"] == S2
        assert request.get("hecras_version") == release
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
        grid = request["grid"]
        with rasterio.open(
            out / "effective_terrain.tif", "w", driver="GTiff", count=1, dtype="float32",
            width=grid["width"] + off_grid.get("width", 0), height=grid["height"],
            transform=from_origin(grid["origin_x"] + off_grid.get("x", 0), grid["origin_y"],
                                  grid["cell_size"], grid["cell_size"]),
        ):
            pass
        report = {"status": "complete", "grid": request["grid"]}
        if expected_hash is not None:
            report["export_tin"] = {
                "registered_overview_order_rule": "rasmapper-registered-overview-segment-order/1",
                "hash_type_id": 65, "segment_hash_coordinates": expected_hash,
            }
        (out / "report.json").write_text(json.dumps(report))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    output = tmp_path / "out.tif"
    # A correct report does not stand in for the delivered GeoTIFF's own grid.
    for off_grid in ({"width": 1}, {"x": cell}):
        with pytest.raises(FimEngineError, match="not on the requested grid"):
            RasFim.build_effective_terrain(hdf, output, downsample_factor=4, timeout=15, hecras_version=release)
        assert not output.exists()
    off_grid = {}
    if release is not None:
        with pytest.raises(FimUnsupportedError, match="measured for HEC-RAS 6.6 and 7.0.1, not 7.0.2"):
            RasFim.build_effective_terrain(hdf, output, downsample_factor=4, timeout=15, hecras_version="7.0.2")
        assert not output.exists()
        # A release with no rule at all must not fall back to 7.0.1's order.
        with pytest.raises(FimUnsupportedError, match="'6.5' has no qualified"):
            RasFim.build_effective_terrain(hdf, output, downsample_factor=4, timeout=15, hecras_version="6.5")
        assert not output.exists()
    report = RasFim.build_effective_terrain(hdf, output, downsample_factor=4, timeout=15, hecras_version=release)
    assert report["downsample_factor"] == 4
    assert report["base_overview_level"] == 1
    assert output.is_file()

    with h5py.File(hdf, "a") as file:
        del file["Terrain/T.only/1/Mask"]
    with pytest.raises(FimUnsupportedError, match="level-1 render mask"):
        RasFim.build_effective_terrain(hdf, tmp_path / "missing-mask.tif", downsample_factor=4)
    assert not (tmp_path / "missing-mask.tif").exists()


@pytest.mark.parametrize("deep_factor, supported", [(4, True), (8, False)])
def test_rounded_overview_ratio_uses_registered_dimensions(tmp_path, deep_factor, supported):
    from rasterio.enums import Resampling
    from rasterio.transform import from_origin

    hdf = _terrain(tmp_path, ["only"], priorities=[0], mask_tiles=1)
    original = tmp_path / "T.only.tif"
    values = np.arange(17 * 32, dtype=np.float32).reshape(32, 17)
    with rasterio.open(
        original, "w", driver="GTiff", width=17, height=32, count=1,
        dtype="float32", crs="EPSG:2275", nodata=-9999,
        transform=from_origin(740000, 3800000, 4, 4),
    ) as dataset:
        dataset.write(values, 1)
        dataset.build_overviews([2, deep_factor], Resampling.average)
    with h5py.File(hdf, "a") as file:
        source_group = file["Terrain/T.only"]
        for level in ("1", "2"):
            source_group.create_group(level).create_dataset(
                "Mask", data=np.ones((1, 65536), dtype=np.uint8)
            )
    layout = _effective_terrain._overview_layout(original)
    assert layout["overviews"][1] != 4
    source = {"path": str(original)}
    info = {"terrain_hdf": hdf, "source_groups": ["T.only"]}
    if not supported:
        with pytest.raises(FimUnsupportedError, match="registered internal power-of-two overviews"):
            _effective_terrain._stage_source_overview(info, source, 0, layout, tmp_path, 8.0)
        assert not (tmp_path / "base-overview-0.u1").exists()
        return

    level = _effective_terrain._stage_source_overview(info, source, 0, layout, tmp_path, 8.0)
    assert level == 1
    with (rasterio.open(source["base_overview"]["path"]) as staged,
          rasterio.open(original, overview_level=0) as expected):
        np.testing.assert_array_equal(staged.read(1), expected.read(1))


@pytest.mark.parametrize("fine_size, second_cell, expected_levels", [
    ((32, 32), 8, [1, 0]),
    ((33, 35), 8, [1, 0]),
    ((33, 35), 4.0000000004, [1, 1]),
    ((33, 35), 7.9, [1, 1]),
    ((33, 35), 7.99998, [1, 1]),
    ((33, 35), 7.999995, [1, 0]),
])
def test_mixed_crop_selects_registered_level_for_each_source(
    tmp_path, monkeypatch, fine_size, second_cell, expected_levels,
):
    from types import SimpleNamespace

    from rasterio.enums import Resampling

    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1], mask_tiles=1)
    for name, cell in [("fine", 4), ("coarse", second_cell)]:
        path = tmp_path / f"T.{name}.tif"
        width, height = fine_size if name == "fine" or expected_levels[1] else (32, 32)
        with rasterio.open(
            path, "w", driver="GTiff", width=width, height=height, count=1, dtype="float32",
            crs="EPSG:2275", transform=rasterio.Affine(cell, 0, 740000, 0, -cell, 3800000), nodata=-9999,
        ) as dataset:
            dataset.write(np.arange(height * width, dtype=np.float32).reshape(height, width), 1)
            dataset.build_overviews([2], Resampling.average)
        with h5py.File(hdf, "a") as file:
            group = file[f"Terrain/T.{name}"].create_group("1")
            group.create_dataset("Mask", data=np.full((1, 65536), cell, dtype=np.uint8))
            group.create_dataset("Perimeter", data=np.arange(513, dtype="<f4").reshape(1, 513))

    capability = {"request_field": "downsample_factor", "factors": [2, 4, 8], "perimeter_field": "perimeter"}
    _fake_engine(monkeypatch, {"method_id": V2, "modifications": {}, "export_downsampling": capability}, V2)
    extent = [740009, 3799929, 740077, 3799983]
    grid = {"origin_x": 740008, "origin_y": 3799984, "cell_size": 8, "width": 9, "height": 7}

    def run_engine(args, what, timeout=None):
        if what == "terrain-info":
            return SimpleNamespace(returncode=0, stdout='{"epsg":2275}', stderr="")
        request_path, out = Path(args[2]), Path(args[3])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request["downsample_factor"] == 2
        assert request["extent"] == extent
        assert "grid" not in request
        [fine, coarse] = request["sources"]
        assert Path(fine["path"]).name == "T.fine.tif"
        assert Path(coarse["path"]).name == "T.coarse.tif"
        assert ("base_overview" in coarse) == bool(expected_levels[1])
        if expected_levels[1]:
            with rasterio.open(coarse["base_overview"]["path"]) as staged:
                assert staged.transform.a == -staged.transform.e == second_cell * 2
                assert (staged.width, staged.height) == tuple((size + 1) // 2 for size in fine_size)
        mask_file = request_path.parent / fine["base_overview"]["mask"]["path"]
        assert mask_file.read_bytes() == bytes([4]) * 65536
        perimeter = fine["base_overview"]["perimeter"]
        assert perimeter["shape"] == [1, 513] and perimeter["dtype"] == "<f4"
        assert (request_path.parent / perimeter["path"]).read_bytes() == np.arange(513, dtype="<f4").tobytes()
        with (
            rasterio.open(fine["base_overview"]["path"]) as staged,
            rasterio.open(fine["path"], overview_level=0) as original,
        ):
            assert (staged.width, staged.height) == tuple((size + 1) // 2 for size in fine_size)
            assert staged.transform == rasterio.Affine(8, 0, 740000, 0, -8, 3800000)
            np.testing.assert_array_equal(staged.read(1), original.read(1))
        out.mkdir()
        with rasterio.open(
            out / "effective_terrain.tif", "w", driver="GTiff",
            width=grid["width"], height=grid["height"], count=1, dtype="float32",
            transform=rasterio.Affine(8, 0, grid["origin_x"], 0, -8, grid["origin_y"]),
        ):
            pass
        (out / "report.json").write_text(json.dumps({"status": "complete", "grid": grid}))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_effective_terrain._engine, "run_engine", run_engine)
    with pytest.raises(FimUnsupportedError, match="source seam") as refused:
        RasFim.build_effective_terrain(hdf, tmp_path / "crop.tif", downsample_factor=2, extent=extent)
    assert refused.value.reason == "multi_source_downsampling"
    assert not (tmp_path / "crop.tif").exists()
    receipt = RasFim.build_effective_terrain(
        hdf, tmp_path / "crop.tif", downsample_factor=2, extent=extent, allow_multi_source_downsampling=True)
    assert receipt["unqualified_options"] == ["downsample_factor"]
    assert receipt["base_overview_levels"] == expected_levels
    assert receipt["extent"] == extent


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


@pytest.mark.parametrize("composition_rule", [
    "rasmapper-stored-map-composition/1", "rasmapper-stored-map-composition/2",
])
def test_stored_map_basis_sends_multi_source_terrains_to_a_composing_engine(
    tmp_path, monkeypatch, composition_rule,
):
    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1])
    record = dict(_COMPOSING, stored_map={
        **_COMPOSING["stored_map"], "multi_source": {"composition_rule_id": composition_rule},
    })
    requests = _fake_basis_engine(monkeypatch, record, "stored_map")
    # Lower-source CRS checks are covered by the multi-source export tests.
    monkeypatch.setattr(_effective_terrain, "_source_identities", lambda *a, **k: None)
    assert _effective_terrain.engine_composes_stored_map_sources(Path("engine.exe")) is True
    receipt = RasFim.build_effective_terrain(
        hdf, tmp_path / "out.tif", basis="stored_map", hecras_version="6.6",
    )
    assert requests[0]["basis"] == "stored_map" and len(requests[0]["sources"]) == 2
    if composition_rule == "rasmapper-stored-map-composition/2":
        assert requests[0]["hecras_version"] == "6.6"
    else:
        assert "hecras_version" not in requests[0]
    assert receipt["basis"] == "stored_map"
    assert receipt["composition_rule_id"] == composition_rule


@pytest.mark.parametrize("project,sent,recorded", [
    ("6.6", "6.6", "6.6"), ("7.0.1", None, "7.0.1"), ("5.0.7", None, None),
])
def test_unmodified_stored_map_composition_follows_the_project_release(
    tmp_path, monkeypatch, caplog, project, sent, recorded,
):
    from types import SimpleNamespace

    hdf = _terrain(tmp_path, ["fine", "coarse"], priorities=[0, 1])
    record = dict(_COMPOSING, stored_map={
        **_COMPOSING["stored_map"],
        "multi_source": {"composition_rule_id": _effective_terrain.STORED_MAP_COMPOSITION_ID_V2},
    })
    requests = _fake_basis_engine(monkeypatch, record, "stored_map")
    monkeypatch.setattr(_effective_terrain, "_source_identities", lambda *a, **k: None)
    receipt = RasFim.build_effective_terrain(
        hdf, tmp_path / "out.tif", basis="stored_map", ras_object=SimpleNamespace(ras_version=project))
    assert requests[0].get("hecras_version") == sent
    assert receipt["hecras_version"] == recorded
    assert ("uses the engine's default rule" in caplog.text) == (recorded is None)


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
