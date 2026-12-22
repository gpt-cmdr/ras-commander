"""Regression tests for perimeter clipping of mesh breakline constraints."""

from shapely.geometry import LineString, box
import pytest

from ras_commander.geom.GeomMesh import (
    _build_breaklines,
    _line_parts_inside_perimeter,
)


def test_breakline_extending_beyond_perimeter_is_clipped():
    perimeter = box(0, 0, 10, 10)
    breakline = LineString([(-5, 5), (5, 5), (15, 5)])

    parts = _line_parts_inside_perimeter(breakline, perimeter)

    assert parts == [[(0.0, 5.0), (5.0, 5.0), (10.0, 5.0)]]
    assert all(perimeter.covers(LineString(part)) for part in parts)


def test_breakline_outside_perimeter_produces_no_constraint():
    perimeter = box(0, 0, 10, 10)
    breakline = LineString([(-5, -5), (-1, -1)])

    assert _line_parts_inside_perimeter(breakline, perimeter) == []


def test_mesh_constraint_builder_clips_breakline_without_editing_source():
    class Point:
        def __init__(self, x, y):
            self.X, self.Y = x, y

    class Points(list):
        def Add(self, x, y):
            self.append(Point(x, y))

    class Polyline:
        def __init__(self, points):
            self.points = points
            self.Count = len(points)

        def PointM(self, index):
            return self.points[index]

        @staticmethod
        def IsValidPolyline(_feature):
            return True

    class FeatureLayer:
        def __init__(self, _name):
            self.features = []

        def AddFeature(self, feature):
            self.features.append(feature)

        def CopyToMultiPartPolyline(self):
            return self.features

    original = Polyline(Points([Point(-5, 5), Point(5, 5), Point(15, 5)]))

    class Geometry:
        BreakLines = type("Lines", (), {"Polylines": staticmethod(lambda: [original])})
        Structures = type("Structures", (), {"Polylines": staticmethod(lambda: [])})

    d2fa = type("Area", (), {"Geometry": Geometry()})()
    ns = {"Polyline": Polyline, "PolylineFeatureLayer": FeatureLayer, "PointMs": Points}

    constraints = _build_breaklines(d2fa, ns, perimeter=box(0, 0, 10, 10))

    assert len(constraints) == 1
    assert [(p.X, p.Y) for p in constraints[0].points] == [
        (0.0, 5.0), (5.0, 5.0), (10.0, 5.0)
    ]
    assert [(p.X, p.Y) for p in original.points] == [
        (-5, 5), (5, 5), (15, 5)
    ]


def test_mesh_constraint_builder_fails_closed_for_unusable_perimeter():
    class FeatureLayer:
        def __init__(self, _name):
            pass

    d2fa = type("Area", (), {"Geometry": object()})()
    ns = {"Polyline": object, "PolylineFeatureLayer": FeatureLayer}

    with pytest.raises(ValueError, match="invalid perimeter"):
        _build_breaklines(d2fa, ns, perimeter=object())
