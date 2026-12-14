"""Storage area / 2D flow area perimeter holes must not be dropped silently.

HEC-RAS stores one perimeter ring per storage area. Excluded areas (holes)
can only appear in that ring as a keyhole (cut edges traversed twice).
``get_storage_area_polygons()`` returns the ring unchanged, and
``set_2d_flow_area_perimeter()`` writes only a Polygon's exterior. Both are
kept as-is; these tests pin the WARNING that reports the dropped holes and
check that the returned geometry is unchanged.

None of the HEC-RAS example geometries contains a keyhole perimeter, so a
minimal text fixture is used for this logging path.
"""

import logging

from shapely.geometry import Polygon

from ras_commander.geom.GeomStorage import GeomStorage

LOGGER = "ras_commander.geom.GeomStorage"

OUTER = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
HOLE = [(40.0, 40.0), (40.0, 60.0), (60.0, 60.0), (60.0, 40.0)]
# One keyhole ring: outer boundary, cut in at (0,0)->(40,40), the hole
# (clockwise), and back out along the same cut.
KEYHOLE = OUTER + [(0.0, 0.0)] + HOLE + [(40.0, 40.0)]


def _write_geometry(path, name, ring, is_2d=True):
    lines = [
        "Geom Title=Holes warning fixture\n",
        f"Storage Area={name},50,50\n",
        f"Storage Area Surface Line= {len(ring)} \n",
    ]
    lines += [f"{x:16.3f}{y:16.3f}\n" for x, y in ring]
    lines.append(f"Storage Area Is2D={-1 if is_2d else 0}\n")
    path.write_text("".join(lines))
    return path


def _hole_warnings(caplog):
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "hole" in r.getMessage()
    ]


def test_reading_keyhole_perimeter_warns_and_keeps_raw_ring(tmp_path, caplog):
    geom = _write_geometry(tmp_path / "keyhole.g01", "Perimeter 1", KEYHOLE)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        gdf = GeomStorage.get_storage_area_polygons(geom, exclude_2d=False)

    warnings = _hole_warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "'Perimeter 1'" in message
    assert "1 interior hole(s)" in message

    # Default output unchanged: the raw ring, no interior rings.
    polygon = gdf.geometry.iloc[0]
    assert len(polygon.interiors) == 0
    assert list(polygon.exterior.coords)[:-1] == KEYHOLE


def test_reading_plain_perimeter_does_not_warn(tmp_path, caplog):
    geom = _write_geometry(tmp_path / "plain.g01", "Perimeter 1", OUTER)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        gdf = GeomStorage.get_storage_area_polygons(geom, exclude_2d=False)

    assert _hole_warnings(caplog) == []
    assert gdf.geometry.iloc[0].is_valid


def test_reading_invalid_bowtie_without_holes_does_not_warn(tmp_path, caplog):
    bowtie = [(0.0, 0.0), (100.0, 100.0), (100.0, 0.0), (0.0, 100.0)]
    geom = _write_geometry(tmp_path / "bowtie.g01", "SA 1", bowtie, is_2d=False)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        GeomStorage.get_storage_area_polygons(geom)

    assert _hole_warnings(caplog) == []


def test_writing_polygon_with_hole_warns_and_writes_exterior_only(tmp_path, caplog):
    geom = tmp_path / "write.g01"
    geom.write_text("Geom Title=Test\n")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        GeomStorage.set_2d_flow_area_perimeter(
            geom, "AREA", geometry=Polygon(OUTER, [HOLE]), create_backup=False
        )

    warnings = _hole_warnings(caplog)
    assert len(warnings) == 1
    assert "'AREA'" in warnings[0].getMessage()
    assert "1 interior ring(s)" in warnings[0].getMessage()

    written = GeomStorage.get_storage_area_polygons(geom, exclude_2d=False)
    assert written.geometry.iloc[0].equals(Polygon(OUTER))


def test_writing_polygon_without_hole_does_not_warn(tmp_path, caplog):
    geom = tmp_path / "write.g01"
    geom.write_text("Geom Title=Test\n")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        GeomStorage.set_2d_flow_area_perimeter(
            geom, "AREA", geometry=Polygon(OUTER), create_backup=False
        )
    assert _hole_warnings(caplog) == []


def test_planning_polygon_with_hole_warns_without_changing_plan(caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with_hole = GeomStorage.plan_2d_flow_area_perimeter(
            geometry=Polygon(OUTER, [HOLE])
        )
    assert len(_hole_warnings(caplog)) == 1
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        plain = GeomStorage.plan_2d_flow_area_perimeter(geometry=Polygon(OUTER))
    assert _hole_warnings(caplog) == []
    assert with_hole["coordinates"] == plain["coordinates"]
