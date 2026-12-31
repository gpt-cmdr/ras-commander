"""Gauge distances and coordinates, checked on the Muncie example (US survey feet)."""

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point

from ras_commander import RasExamples
from ras_commander.hdf import HdfXsec
from ras_commander.usgs import catalog
from ras_commander.usgs.gauge_matching import GaugeMatcher, GaugeMatchingError
from ras_commander.usgs.spatial import UsgsGaugeSpatial


def test_gauge_coordinates_can_be_text():
    as_text = GaugeMatcher.transform_gauge_coords("-85.4", "40.2", "EPSG:2965")
    as_number = GaugeMatcher.transform_gauge_coords(-85.4, 40.2, "EPSG:2965")
    assert as_text == as_number


def test_gauge_with_text_coordinates_matches_cross_section(tmp_path):
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path)
    hdf = folder / "Muncie.g01.hdf"
    sections = HdfXsec.get_cross_sections(hdf)
    centre = sections.geometry.iloc[[10]].centroid.to_crs(4326).iloc[0]

    match = GaugeMatcher.match_gauge_to_cross_section(str(centre.x), str(centre.y), hdf)

    assert match["station"] == str(sections["RS"].iloc[10])
    assert GaugeMatcher.match_gauge_to_2d_area(str(centre.x), str(centre.y), hdf) is None


def test_gauge_distance_is_in_meters(tmp_path):
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path)
    hdf = folder / "Muncie.g01.hdf"
    sections = HdfXsec.get_cross_sections(hdf)
    crs = sections.crs
    assert "foot" in crs.axis_info[0].unit_name.lower()
    # 1,500 ft directly away from the river at the most upstream section
    centroids = sections.geometry.centroid
    top = centroids.loc[centroids.y.idxmax()]
    gauge = gpd.GeoSeries([Point(top.x, top.y + 1500)], crs=crs).to_crs(4326).iloc[0]
    nearest_ft = centroids.distance(Point(top.x, top.y + 1500)).min()

    match = GaugeMatcher.match_gauge_to_cross_section(gauge.x, gauge.y, hdf, max_distance_m=500)

    assert match["distance_m"] == pytest.approx(nearest_ft * 1200 / 3937, abs=0.5)
    assert match["match_quality"] == "good"
    assert GaugeMatcher.match_gauge_to_cross_section(
        gauge.x, gauge.y, hdf, max_distance_m=400) is None


def test_gauge_distance_rejects_geographic_crs():
    with pytest.raises(GaugeMatchingError, match="projected"):
        GaugeMatcher._meters_per_crs_unit("EPSG:4326")


def test_catalog_distance_is_measured_from_the_model_footprint(tmp_path):
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path)
    hdf = folder / "Muncie.g01.hdf"
    sections = HdfXsec.get_cross_sections(hdf)
    inside = sections.geometry.iloc[10].centroid
    west, _, _, _ = sections.total_bounds
    far = Point(west - 52800, inside.y)  # ten miles west of the model
    points = gpd.GeoSeries([inside, far], crs=sections.crs).to_crs(4326)
    # USGS services can return coordinates as text
    gauges = pd.DataFrame({"dec_long_va": points.x.astype(str), "dec_lat_va": points.y.astype(str)})

    result = catalog._add_distance_to_project(gauges, hdf)

    assert result["distance_km"].iloc[0] == 0
    assert result["distance_km"].iloc[1] == pytest.approx(16.1, abs=0.5)
    assert "distance_km" not in gauges


def test_catalog_distance_is_missing_when_not_calculated(tmp_path):
    gauges = pd.DataFrame({"dec_long_va": [-85.4], "dec_lat_va": [40.2]})
    result = catalog._add_distance_to_project(gauges, tmp_path / "missing.g01.hdf")
    assert result["distance_km"].isna().all()


def test_found_gauges_have_the_documented_coordinates(tmp_path, monkeypatch):
    """The current USGS service returns coordinates only as point geometry."""
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path)
    hdf = folder / "Muncie.g01.hdf"
    centre = HdfXsec.get_cross_sections(hdf).geometry.iloc[[10]].centroid.to_crs(4326).iloc[0]
    response = gpd.GeoDataFrame(
        {
            "monitoring_location_id": ["USGS-03347000"],
            "monitoring_location_number": ["03347000"],
            "monitoring_location_name": ["White River at Muncie, IN"],
            "site_type_code": ["ST"],
        },
        geometry=[centre],
        crs=4326,
    )
    monkeypatch.setattr(UsgsGaugeSpatial, "_query_modern_sites", lambda *args: response)

    gauges = UsgsGaugeSpatial.find_gauges_in_project(hdf)

    assert gauges["dec_long_va"].iloc[0] == pytest.approx(centre.x)
    assert gauges["dec_lat_va"].iloc[0] == pytest.approx(centre.y)
    assert catalog._add_distance_to_project(gauges, hdf)["distance_km"].iloc[0] == 0
