"""Map layer checks report what they checked, in the units of the raster."""

import numpy as np
import pytest

from ras_commander import RasExamples, RasMap
from ras_commander.RasMapValidation import RasMapValidation


def _raster(path, crs, cell):
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    with rasterio.open(
        path, "w", driver="GTiff", width=4, height=4, count=1, dtype="float32",
        crs=crs, transform=from_origin(0, 40, cell, cell),
    ) as dst:
        dst.write(np.ones((1, 4, 4), dtype="float32"))
    return path


def _resolution(path, limit=100.0):
    results = RasMapValidation.check_raster_metadata(path, max_resolution=limit)
    return next(r for r in results if r.check_name == "resolution_check")


def test_resolution_in_feet_is_reported_in_feet_and_compared_in_meters(tmp_path):
    raster = _raster(tmp_path / "feet.tif", "EPSG:2965", 200)  # US survey feet

    result = _resolution(raster)

    assert result.severity.name == "INFO"  # 200 ft is 61 m
    assert "200 US survey foot (60.96 m)" in result.message
    assert result.details["resolution"] == 200
    assert result.details["resolution_m"] == pytest.approx(60.96, abs=0.01)
    assert _resolution(raster, limit=50).severity.name == "WARNING"


def test_resolution_in_meters_needs_no_conversion(tmp_path):
    result = _resolution(_raster(tmp_path / "metre.tif", "EPSG:26916", 30))
    assert result.message == "Raster resolution acceptable: 30 metre"


def test_resolution_in_degrees_is_not_compared_with_a_limit_in_meters(tmp_path):
    result = _resolution(_raster(tmp_path / "degrees.tif", "EPSG:4326", 0.01))
    assert result.severity.name == "WARNING"
    assert "not compared" in result.message


@pytest.fixture
def rasmap(tmp_path):
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path)
    return next(folder.glob("*.rasmap"))


def test_layer_checks_need_the_file_behind_the_layer(rasmap):
    terrain = RasMap.get_terrain_names(rasmap)[0]
    result = RasMapValidation.check_terrain_layer(rasmap, terrain)
    assert result.passed
    assert "contents of the file were not checked" in result.message

    # Present in the .rasmap, but the file is gone
    moved = rasmap.with_name("moved") / rasmap.name
    moved.parent.mkdir()
    moved.write_bytes(rasmap.read_bytes())
    result = RasMapValidation.check_terrain_layer(moved, terrain)
    assert not result.passed
    assert "missing file" in result.message


def test_land_cover_check_does_not_pass_an_absent_layer(rasmap):
    result = RasMapValidation.check_land_cover_layer(rasmap, "No such layer")
    assert not result.passed
    assert not RasMapValidation.is_valid_layer(rasmap, "No such layer", "Land Cover")


def test_land_cover_layer_with_a_file_passes(tmp_path):
    (tmp_path / "Land").mkdir()
    (tmp_path / "Land" / "LandCover.hdf").write_bytes(b"")
    rasmap = tmp_path / "Model.rasmap"
    rasmap.write_text(
        '<RASMapper><MapLayers><Layer Name="LandCover" Type="LandCoverLayer" '
        'Filename=".\\Land\\LandCover.hdf" /></MapLayers></RASMapper>',
        encoding="utf-8",
    )
    assert RasMapValidation.check_land_cover_layer(rasmap, "LandCover").passed


def test_terrain_without_type_and_with_an_environment_variable_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("RAS_TEST_TERRAIN", str(tmp_path))
    (tmp_path / "Terrain.hdf").write_bytes(b"")
    rasmap = tmp_path / "project" / "Model.rasmap"
    rasmap.parent.mkdir()
    rasmap.write_text(
        '<RASMapper><Terrains><Layer Name="Ground" '
        'Filename="%RAS_TEST_TERRAIN%\\Terrain.hdf" /></Terrains></RASMapper>',
        encoding="utf-8",
    )
    assert RasMapValidation.check_terrain_layer(rasmap, "Ground").passed
