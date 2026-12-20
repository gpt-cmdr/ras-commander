"""Recorded opt-in for terrain that differs from the model only in NAD83 realization."""

import json
import shutil
from contextlib import contextmanager
from pathlib import Path

import h5py
import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
pyproj = pytest.importorskip("pyproj")
from pyproj import CRS  # noqa: E402

from ras_commander.fim import RasFim, _boundary_model, _boundary_native as native  # noqa: E402
from ras_commander.fim import _boundary_comparison as comparison  # noqa: E402
from ras_commander.fim._crs_realization import OPTION, admit, compare_crs  # noqa: E402
from ras_commander.fim.errors import FimUnsupportedError  # noqa: E402
from ras_commander.hdf.HdfBase import HdfBase  # noqa: E402
from test_fim_boundary_native import invoke, mapping  # noqa: E402, F401
from test_fim_coupled import _prep_environment  # noqa: E402
from test_fim_one_d import files  # noqa: E402, F401

OPT_IN = {"crs_datum_realization": "use_model_crs"}


def edited(epsg, change):
    definition = CRS.from_epsg(epsg).to_json_dict()
    definition.pop("id", None)
    change(definition)
    return CRS.from_json_dict(definition)


def wgs84_base(definition):
    definition["base_crs"] = CRS.from_epsg(4326).to_json_dict()
    definition["base_crs"].pop("id")


def shifted_false_easting(definition):
    parameter = next(p for p in definition["conversion"]["parameters"] if "asting" in p["name"])
    parameter["value"] += 0.01


def swapped_axes(definition):
    definition["coordinate_system"]["axis"].reverse()


@pytest.mark.parametrize("style", ["WKT2_2019", "WKT1_GDAL", "WKT1_ESRI"])
@pytest.mark.parametrize("pair", [(6588, 2278), (2278, 6588), (2919, 6588), (6479, 3452)])
def test_realization_only_pairs_are_recognized_in_every_wkt_style(pair, style):
    terrain, model = (CRS.from_wkt(CRS.from_epsg(code).to_wkt(style)) for code in pair)
    assert terrain != model
    assert compare_crs(terrain, model)[0] == "datum_realization"


@pytest.mark.parametrize("other,reason", [
    pytest.param(2277, "parameters", id="different-zone"),
    pytest.param(32140, "units", id="same-datum-metres"),
    pytest.param(6587, "units", id="other-realization-metres"),
    pytest.param(32040, "NAD83", id="nad27"),
    pytest.param(4269, "projected", id="geographic"),
])
def test_other_pairs_are_different(other, reason):
    kind, why = compare_crs(CRS.from_epsg(6588) if other != 32140 else CRS.from_epsg(2919), CRS.from_epsg(other))
    assert kind == "different" and reason in why


@pytest.mark.parametrize("change,reason", [
    (wgs84_base, "NAD83"), (shifted_false_easting, "parameters"), (swapped_axes, "axes"),
])
def test_one_changed_definition_element_is_different(change, reason):
    kind, why = compare_crs(CRS.from_epsg(6588), edited(2278, change))
    assert kind == "different" and reason in why


def test_locally_adjusted_datum_is_not_a_realization():
    def anoka(definition):
        definition["base_crs"]["datum"]["name"] = "D_NAD_1983_HARN_Adj_MN_Anoka"
        definition["base_crs"]["datum"].pop("id", None)
    assert compare_crs(CRS.from_epsg(6588), edited(2278, anoka))[0] == "different"


def test_vertical_components_must_match():
    def compound(horizontal, vertical):
        return CRS.from_user_input(f"EPSG:{horizontal}+{vertical}")
    # 6360: NAVD88 height (ftUS); 5703: NAVD88 height (metre).
    assert compare_crs(compound(6588, 6360), compound(2278, 6360))[0] == "datum_realization"
    for other in (compound(2278, 5703), CRS.from_epsg(2278)):
        kind, why = compare_crs(compound(6588, 6360), other)
        assert kind == "different" and "vertical" in why


def set_model(monkeypatch, value):
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_: value)


def accept_relabel(monkeypatch, seen):
    original = native._prepare

    @contextmanager
    def prepare(*args, relabel=None):
        seen.append(relabel)
        with original(*args) as value:
            yield value

    monkeypatch.setattr(native, "_prepare", prepare)


def test_default_refuses_and_names_the_option(mapping, monkeypatch):  # noqa: F811
    set_model(monkeypatch, CRS.from_epsg(2278).to_wkt())
    with pytest.raises(FimUnsupportedError) as error:
        invoke(mapping)
    assert "model and terrain CRS differ" in str(error.value) and OPTION in str(error.value)
    assert not mapping.prepared and not mapping.args[2].exists()


@pytest.mark.parametrize("model", [
    pytest.param(2277, id="zone"), pytest.param(32140, id="units"), pytest.param(32040, id="nad27"),
])
@pytest.mark.parametrize("options", [{}, OPT_IN])
def test_other_differences_are_refused_with_and_without_opt_in(mapping, monkeypatch, model, options):  # noqa: F811
    set_model(monkeypatch, CRS.from_epsg(model).to_wkt())
    with pytest.raises(FimUnsupportedError, match="model and terrain CRS differ") as error:
        invoke(mapping, **options)
    # The option cannot help here, so it is not suggested.
    assert OPTION not in str(error.value)
    assert not mapping.args[2].exists()


@pytest.mark.parametrize("model", [None, "", "not a CRS"])
def test_unknown_model_crs_is_refused_with_opt_in(mapping, monkeypatch, model):  # noqa: F811
    set_model(monkeypatch, model)
    with pytest.raises(FimUnsupportedError, match="no valid projected CRS"):
        invoke(mapping, **OPT_IN)


def test_unknown_terrain_crs_is_refused_with_opt_in(mapping, monkeypatch):  # noqa: F811
    set_model(monkeypatch, "EPSG:2278")
    with rasterio.open(mapping.args[1]) as source:
        profile, values = source.profile, source.read()
    profile.pop("crs")
    with rasterio.open(mapping.args[1], "w", **profile) as terrain:
        terrain.write(values)
    with pytest.raises(FimUnsupportedError, match="projected CRS in US survey feet"):
        invoke(mapping, **OPT_IN)


def test_opt_in_relabels_products_and_records_the_decision(mapping, monkeypatch):  # noqa: F811
    set_model(monkeypatch, CRS.from_epsg(2278).to_wkt())
    seen = []
    accept_relabel(monkeypatch, seen)
    frame = invoke(mapping, bbox=[1, 2, 5, 8], **OPT_IN)
    # The engine still works in, and checks, the terrain's own label.
    assert mapping.request["model"]["epsg"] == 6588
    assert mapping.terrain_staging_options["model_crs"] == CRS.from_epsg(6588)
    assert seen[0].terrain_crs == CRS.from_epsg(6588)
    # Products carry the model CRS over unchanged coordinates.
    product = json.loads(Path(frame.boundary_geojson[0]).read_text())
    assert product["crs"]["properties"]["name"] == "EPSG:2278"
    ring = product["features"][0]["geometry"]["coordinates"][0][0]
    assert sorted(set(map(tuple, ring))) == [(1, 2), (1, 8), (5, 2), (5, 8)]
    assert frame.crs.tolist() == ["EPSG:2278"]
    manifest = json.loads(Path(frame.attrs["manifest"]).read_text())
    record = manifest["crs_relabel"]
    assert record == frame.attrs["crs_relabel"]
    assert record["option"] == OPT_IN and manifest["options"]["crs_datum_realization"] == "use_model_crs"
    assert CRS.from_wkt(record["terrain_crs"]["original_wkt"]) == CRS.from_epsg(6588)
    assert CRS.from_wkt(record["model_crs"]["original_wkt"]) == CRS.from_epsg(2278)
    assert record["crs_used"] == manifest["aoi"]["clip_crs"] == "EPSG:2278"
    assert record["coordinates_transformed"] is False


def test_aoi_in_the_terrain_crs_is_also_used_as_stored(mapping, monkeypatch):  # noqa: F811
    set_model(monkeypatch, "EPSG:2278")
    accept_relabel(monkeypatch, [])
    frame = invoke(mapping, bbox=[1, 2, 5, 8], aoi_crs="EPSG:6588", **OPT_IN)
    assert frame.area.tolist() == [24.0]


def test_matching_crs_records_no_relabel(mapping):  # noqa: F811
    frame = invoke(mapping, **OPT_IN)
    assert frame.attrs["crs_relabel"] is None and frame.crs.tolist() == ["EPSG:6588"]


@pytest.mark.parametrize("entry", [RasFim.map_inundation_boundaries, RasFim.compare_inundation_boundaries])
def test_public_entry_points_validate_the_option(tmp_path, entry):
    args = (tmp_path / "a.hdf", tmp_path / "t.tif", tmp_path / "out")
    with pytest.raises(ValueError, match="crs_datum_realization must be one of"):
        entry(*args, terrain_hdf="t.hdf", method="native_serial", allow_unqualified=True, crs_datum_realization=True)
    with pytest.raises(ValueError, match="native_serial"):
        entry(*args, terrain_hdf="t.hdf", **OPT_IN)
    with pytest.raises(FimUnsupportedError, match="raw boundary diagnostics"):
        entry(*args, terrain_hdf="t.hdf", method="native_serial", allow_unqualified=True,
              preserve_raw_geometry=True, **OPT_IN)


def test_public_mapping_entry_forwards_the_option(mapping, monkeypatch):  # noqa: F811
    set_model(monkeypatch, "EPSG:2278")
    accept_relabel(monkeypatch, [])
    frame = RasFim.map_inundation_boundaries(*mapping.args, terrain_hdf=mapping.terrain_hdf,
        method="native_serial", allow_unqualified=True, **OPT_IN)
    assert frame.crs.tolist() == ["EPSG:2278"]


def test_comparison_reads_references_in_the_model_crs(mapping, monkeypatch, tmp_path):  # noqa: F811
    set_model(monkeypatch, "EPSG:2278")
    accept_relabel(monkeypatch, [])
    reference = tmp_path / "reference.geojson"
    ring = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]
    reference.write_text(json.dumps({"type": "FeatureCollection",
        "crs": {"type": "name", "properties": {"name": "EPSG:2278"}},
        "features": [{"type": "Feature", "properties": {},
                      "geometry": {"type": "Polygon", "coordinates": [ring]}}]}))
    monkeypatch.setattr(comparison, "_adopt_candidate_terrain_sources", lambda *_: None)
    hdf, terrain, output = mapping.args

    def compare(folder, **options):
        return RasFim.compare_inundation_boundaries(hdf, terrain, folder, terrain_hdf=mapping.terrain_hdf,
            native_boundaries={"Max": reference}, method="native_serial", allow_unqualified=True,
            bbox=[1, 2, 5, 8], **options)

    result = compare(output, **OPT_IN)
    assert result.coordinates_equal.all()
    report = json.loads(Path(result.attrs["comparison_report"]).read_text())
    assert report["crs_relabel"] == result.attrs["crs_relabel"]
    assert report["crs_relabel"]["crs_used"] == "EPSG:2278"
    with pytest.raises(ValueError, match="CRS differs"):
        compare(tmp_path / "refused")


def set_plan_crs(hdf, epsg):
    with h5py.File(hdf, "r+") as handle:
        handle.attrs["Projection"] = np.bytes_(CRS.from_epsg(epsg).to_wkt("WKT1_ESRI"))


def project_with_terrain_layer(hdf, terrain_epsg):
    """A project whose .rasmap lists a terrain layer with its own CRS."""
    folder = hdf.parent
    with h5py.File(folder / "Terrain.hdf", "w") as layer:
        layer.attrs["Projection"] = np.bytes_(CRS.from_epsg(terrain_epsg).to_wkt("WKT1_ESRI"))
        layer.create_group("Terrain")
    (folder / "model.rasmap").write_text(
        '<RASMapper><Terrains><Layer Name="Terrain" Type="TerrainLayer" '
        'Filename=".\\Terrain.hdf" /></Terrains></RASMapper>')


def test_project_terrain_layer_conflict_is_resolved_from_the_plan(files):  # noqa: F811
    hdf, _ = files
    set_plan_crs(hdf, 2278)
    project_with_terrain_layer(hdf, 6588)
    # The shared resolver stays strict, so the model has no CRS by default.
    assert HdfBase.get_projection(hdf) is None
    with pytest.raises(FimUnsupportedError) as error:
        admit(hdf, CRS.from_epsg(6588))
    assert OPTION in str(error.value)
    relabel = admit(hdf, CRS.from_epsg(6588), "use_model_crs")
    assert relabel.name == "EPSG:2278" and relabel.terrain_crs == CRS.from_epsg(6588)


def test_unrelated_project_terrain_layer_still_refuses(files):  # noqa: F811
    hdf, _ = files
    set_plan_crs(hdf, 2278)
    project_with_terrain_layer(hdf, 2277)
    with pytest.raises(FimUnsupportedError, match="terrain layer conflicts"):
        admit(hdf, CRS.from_epsg(6588), "use_model_crs")


def test_cross_section_preparation_uses_and_revalidates_the_relabel(files, tmp_path):  # noqa: F811
    hdf, terrain = files
    set_plan_crs(hdf, 2278)
    with pytest.raises(FimUnsupportedError, match="terrain and model CRS differ"):
        RasFim.prepare_one_d_model(hdf, terrain, tmp_path / "default", allow_unqualified=True)
    relabel = admit(hdf, CRS.from_epsg(6588), "use_model_crs")
    with _boundary_model.prepare_boundary_xs(hdf, terrain, tmp_path, {"Max": "Max"}, engine_path=None,
            threads=1, max_working_mib=64, crs_relabel=relabel) as prepared:
        receipt = prepared["receipt"]
        assert receipt["crs_relabel"] == relabel.record
        assert CRS.from_wkt(receipt["grid"]["crs"]) == CRS.from_epsg(6588)
        # A saved receipt is checked against its sources, not trusted.
        kept = tmp_path / "kept"
        shutil.copytree(Path(prepared["xs"]["points_file"]).parent, kept)
    from ras_commander.fim import _one_d
    with pytest.raises(ValueError, match="relabel record differs"):
        _one_d._model_crs(hdf, CRS.from_epsg(6588), {**relabel.record, "crs_used": "EPSG:2277"})


def test_coupled_preparation_uses_and_revalidates_the_relabel(files, tmp_path, monkeypatch):  # noqa: F811
    from ras_commander.fim import _coupled
    hdf, terrain = files
    with rasterio.open(terrain, "r+") as source:
        source.nodata = float("nan")
    _prep_environment(tmp_path, monkeypatch)
    set_plan_crs(hdf, 2278)
    relabel = admit(hdf, CRS.from_epsg(6588), "use_model_crs")
    with pytest.raises(FimUnsupportedError, match="terrain and model CRS differ"):
        _coupled.prepare_coupled_model(hdf, terrain, tmp_path / "default", allow_unqualified=True)
    receipt = _coupled.prepare_coupled_model(
        hdf, terrain, tmp_path / "prep", allow_unqualified=True, _crs_relabel=relabel).validate()
    assert receipt["crs_relabel"] == relabel.record
    assert CRS.from_wkt(receipt["grid"]["crs"]) == CRS.from_epsg(6588)


def test_two_dimensional_preparation_receives_the_relabel(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ras_commander.fim import _sloping_context
    seen = {}

    class Prepared:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            raise FimUnsupportedError("stop")

    monkeypatch.setattr(_sloping_context, "FimPreparedSlopingModel", Prepared)
    relabel = object()
    with pytest.raises(FimUnsupportedError, match="stop"):
        with native._prepare(Path("hdf"), Path("tif"), tmp_path, {"max": "Max"},
                SimpleNamespace(dimension="2d", storage_area_names=()), Path("engine"), 1, 64, 32, None,
                relabel=relabel):
            pass
    assert seen["_crs_relabel"] is relabel


def test_two_dimensional_preparation_passes_the_terrain_identity_check(tmp_path, monkeypatch):
    """Run the real constructor; only engine calls and mesh staging are simulated."""
    import geopandas as gpd
    from shapely.geometry import box
    from ras_commander.fim import _engine, _invalid_cells, _sloping
    from ras_commander.fim._sloping_context import FimPreparedSlopingModel

    hdf, terrain, engine = (tmp_path / name for name in ("model.p01.hdf", "terrain.tif", "engine"))
    engine.write_bytes(b"engine")
    with h5py.File(hdf, "w") as stream:
        stream.attrs["Projection"] = CRS.from_epsg(2278).to_wkt()
    transform = rasterio.transform.from_origin(0, 256, 1, 1)
    with rasterio.open(terrain, "w", driver="GTiff", width=256, height=256, count=1, dtype="float32",
                       crs="EPSG:6588", transform=transform, nodata=-9999) as target:
        target.write(np.zeros((1, 256, 256), "float32"))
    cells = gpd.GeoDataFrame({"mesh_name": ["Area"], "cell_id": [0]}, geometry=[box(1, 2, 30, 40)], crs=2278)
    info = {"width": 256, "height": 256, "geo_transform": list(transform.to_gdal()), "epsg": 6588,
            "crs": {"epsg": 6588, "wkt": CRS.from_epsg(6588).to_wkt()}, "crs_wkt_fnv1a64": "0" * 16}
    monkeypatch.setattr(RasFim, "validate_2d_model", staticmethod(lambda _: {}))
    monkeypatch.setattr(_engine, "find_engine", lambda _: engine)
    monkeypatch.setattr(_engine, "engine_method", lambda _: {"sloping": {}})
    monkeypatch.setattr(_engine, "run_engine", lambda *a, **k: json.dumps(info).encode())
    monkeypatch.setattr(_engine, "_json_stdout", lambda raw, *a: json.loads(raw))
    monkeypatch.setattr(_invalid_cells, "load_cells", lambda *a, **k: (cells, []))
    monkeypatch.setattr(_sloping, "_validate_method", lambda *a: None)
    monkeypatch.setattr(_sloping, "write_binary_mesh_inputs", lambda *a, **k: ([], [], {}))
    monkeypatch.setattr(_sloping, "_stage_profiles", lambda *a, **k: ([], 0, 0))

    with pytest.raises(FimUnsupportedError, match="results CRS must equal the terrain CRS"):
        FimPreparedSlopingModel(hdf, terrain, profiles={"max": "Max"})
    relabel = admit(hdf, CRS.from_epsg(6588), "use_model_crs")
    with FimPreparedSlopingModel(hdf, terrain, profiles={"max": "Max"}, _crs_relabel=relabel) as prepared:
        assert prepared._cells.crs == CRS.from_epsg(6588)
        assert prepared._cells.geometry.iloc[0].equals(cells.geometry.iloc[0])
        assert prepared._terrain_identity["epsg"] == 6588
        assert prepared.info["physical_cells"] == 1
    assert cells.crs == CRS.from_epsg(2278)
