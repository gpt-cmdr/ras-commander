"""The rule that decides whether planar area in a CRS is ground area."""

import math

import numpy as np
import pytest
from pyproj import CRS, Transformer

from ras_commander._areal_scale import (
    _areal_scale, extent_points, feet_per_unit, horizontal_crs, require_area_true
)

SEATTLE, PHOENIX, PANAMA = (-122.3, 47.6), (-112.0, 33.4), (-79.5, 9.0)
FAIRBANKS, PARIS = (-147.7, 64.8), (2.35, 48.85)
US_FOOT = 1200 / 3937

ACCEPTED = {  # CRS, place, meters per unit
    "UTM-10N": ("EPSG:26910", SEATTLE, 1.0),
    "Washington-North-US-feet": ("EPSG:2285", SEATTLE, US_FOOT),
    "Arizona-Central-feet": ("EPSG:2223", PHOENIX, 0.3048),
    "with-heights": ("EPSG:2285+5703", SEATTLE, US_FOOT),
    "Albers": ("EPSG:5070", FAIRBANKS, 1.0),
    "Lambert-93": ("EPSG:2154", PARIS, 1.0),
    # Its geographic CRS counts grads from Paris
    "NTF-Paris": ("EPSG:27572", PARIS, 1.0),
    # A Mercator is right where its scale is true
    "Mercator-true-at-site": ("+proj=merc +lat_ts=47.6 +datum=WGS84 +units=m", SEATTLE, 1.0),
}
REFUSED = {  # CRS, place, planar over ground area
    "Web-Mercator-Seattle": ("EPSG:3857", SEATTLE, 2.198),
    "Web-Mercator-Panama": ("EPSG:3857", PANAMA, 1.0317),
    "Web-Mercator-with-heights": ("EPSG:3857+5703", SEATTLE, 2.198),
    "Equidistant-Cylindrical": ("EPSG:4087", SEATTLE, 1.480),
    "UTM-two-zones-away": ("EPSG:32615", (-105.0, 30.0), 1.0326),
}
UNUSABLE = {
    "missing": (None, "is missing"),
    "unreadable": ("not a CRS", "cannot be read"),
    "geographic": ("EPSG:4326", "is not projected"),
    "geographic-with-heights": ("EPSG:4269+5703", "is not projected"),
    "heights-only": ("EPSG:5703", "is not projected"),
    "local": ('LOCAL_CS["plant grid",UNIT["metre",1]]', "is not projected"),
}


def _planar(crs, place):
    """A longitude and latitude in the CRS, to the nearest 1000 units."""
    to_plane = Transformer.from_crs("EPSG:4326", horizontal_crs(crs), always_xy=True)
    return tuple(round(value, -3) for value in to_plane.transform(*place))


def _points(crs, place, side=10_000.0):
    x, y = _planar(crs, place)
    return extent_points((x, y, x + side, y + side))


@pytest.mark.parametrize("crs, place, unit", ACCEPTED.values(), ids=ACCEPTED)
def test_accepts_a_crs_that_preserves_area_at_the_site(crs, place, unit):
    assert require_area_true(crs, _points(crs, place)) == pytest.approx(unit, rel=1e-9)


@pytest.mark.parametrize("crs, place, scale", REFUSED.values(), ids=REFUSED)
def test_refuses_a_crs_that_distorts_area_at_the_site(crs, place, scale):
    points = _points(crs, place)

    with pytest.raises(ValueError, match="^DEM CRS '.*' does not preserve area here: .*State Plane"):
        require_area_true(crs, points, "DEM CRS")
    assert _areal_scale(horizontal_crs(crs), 1.0, points) == pytest.approx(scale, rel=5e-3)


@pytest.mark.parametrize("crs, message", UNUSABLE.values(), ids=UNUSABLE)
def test_refuses_a_crs_without_a_plane(crs, message):
    with pytest.raises(ValueError, match=message):
        require_area_true(crs, extent_points((0, 0, 1000, 1000)))


@pytest.mark.parametrize("name", [*ACCEPTED, *REFUSED])
def test_scale_matches_the_geodesic_area_of_a_small_square(name):
    """The ratio is checked against an algorithm that shares none of its code."""
    crs, place, _ = {**ACCEPTED, **REFUSED}[name]
    system = horizontal_crs(crs)
    unit = system.axis_info[0].unit_conversion_factor
    x, y = _planar(crs, place)
    steps, half = np.linspace(-0.5, 0.5, 21), np.full(21, 0.5)
    edge = np.concatenate([
        np.column_stack(side)
        for side in ((steps, -half), (half, steps), (steps[::-1], half), (-half, steps[::-1]))
    ]) * 100.0 / unit + (x, y)
    a, b = system.ellipsoid.semi_major_metre, system.ellipsoid.semi_minor_metre
    same_ellipsoid = CRS.from_dict({"proj": "longlat", "a": a, "b": b})
    lon, lat = Transformer.from_crs(system, same_ellipsoid, always_xy=True).transform(*edge.T)
    ground = abs(same_ellipsoid.get_geod().polygon_area_perimeter(lon, lat)[0])

    # Nine points, as in use: pyproj 3.6 returns scalars for one
    assert _areal_scale(system, unit, [(x, y)] * 9)[0] == pytest.approx(100.0 ** 2 / ground, rel=1e-6)


@pytest.mark.parametrize("place", range(9))
def test_one_distorted_point_of_the_nine_is_enough(place):
    points = [(1000.0 * i, 0.0) for i in range(9)]  # on the equator, where Web Mercator is right
    assert require_area_true("EPSG:3857", points) == 1.0

    points[place] = _planar("EPSG:3857", SEATTLE)
    with pytest.raises(ValueError, match=r"planar area is 1\.007 to 2\.1\d+ times ground area"):
        require_area_true("EPSG:3857", points)


@pytest.mark.parametrize("scale, right", [(0.97999, False), (0.98001, True), (1.01999, True), (1.02001, False)])
def test_the_limit_is_two_percent_either_way(scale, right):
    """On its central meridian a transverse Mercator enlarges area by k squared."""
    crs = f"+proj=tmerc +lat_0=40 +lon_0=-90 +k={scale ** 0.5:.15f} +datum=WGS84 +units=m"
    points = extent_points((-50, -50, 50, 50))
    if right:
        assert require_area_true(crs, points) == 1.0
    else:
        with pytest.raises(ValueError, match="does not preserve area here"):
            require_area_true(crs, points)


@pytest.mark.parametrize("bounds", [(4e7, 4e7, 5e7, 5e7), [math.nan] * 4])
def test_refuses_coordinates_outside_the_projection(bounds):
    with pytest.raises(ValueError, match="not defined over this extent"):
        require_area_true("EPSG:32615", extent_points(bounds))


@pytest.mark.parametrize(
    "crs", ["EPSG:2285+5703", "+proj=utm +zone=10 +ellps=clrk66 +towgs84=-8,160,176 +type=crs"]
)
def test_heights_and_datum_shifts_are_left_out(crs):
    """To compare them, PROJ would search for grids."""
    horizontal = horizontal_crs(crs)
    assert horizontal.is_projected and not horizontal.is_compound and not horizontal.is_bound


def test_nine_points_of_an_extent():
    points = [(x, y) for x in (100, 150, 200) for y in (300, 400, 500)]

    assert sorted(extent_points((100, 300, 200, 500))) == points


def test_both_feet_count_as_one_foot():
    assert feet_per_unit(US_FOOT) == feet_per_unit(0.3048) == 1.0
    assert feet_per_unit(1.0) == pytest.approx(3.280839895)
