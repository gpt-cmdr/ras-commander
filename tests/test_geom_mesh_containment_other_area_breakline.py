"""A malformed breakline of another 2D area does not fail this area's audit."""

from shapely.geometry import LineString, Polygon

from ras_commander.geom.GeomMesh import _breakline_touches_area

SQUARE = Polygon([(0, 0), (100, 0), (100, 100), (0, 100)])


def _row(points, geometry=None, parse_error=""):
    return {
        "geometry": geometry,
        "parse_error": parse_error,
        "stub_xy": points[0] if len(points) == 1 else None,
    }


def test_one_point_breakline_elsewhere_is_not_this_areas_feature():
    assert not _breakline_touches_area(
        _row([(500.0, 500.0)], parse_error="fewer_than_two_points"), SQUARE
    )


def test_one_point_breakline_inside_is_still_audited():
    assert _breakline_touches_area(
        _row([(50.0, 50.0)], parse_error="fewer_than_two_points"), SQUARE
    )


def test_readable_lines_follow_intersection():
    inside = LineString([(10, 10), (90, 10)])
    outside = LineString([(200, 10), (290, 10)])
    assert _breakline_touches_area(_row(list(inside.coords), inside), SQUARE)
    assert not _breakline_touches_area(_row(list(outside.coords), outside), SQUARE)


def test_row_without_points_fails_closed():
    assert _breakline_touches_area(_row([], parse_error="fewer_than_two_points"), SQUARE)


def test_row_with_a_non_finite_point_fails_closed():
    assert _breakline_touches_area(
        _row([(float("nan"), 500.0)], parse_error="fewer_than_two_points"), SQUARE
    )


def test_malformed_multipart_row_can_cross_the_area_between_vertices():
    assert _breakline_touches_area(
        _row(
            [(-10.0, 50.0), (110.0, 50.0), (200.0, 200.0)],
            parse_error="multipart_feature_has_degenerate_part",
        ),
        SQUARE,
    )
