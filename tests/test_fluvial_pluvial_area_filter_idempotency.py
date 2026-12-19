"""Idempotency and non-inversion tests for ``min_polygon_area_acres`` filtering.

These tests verify that small-polygon area filtering in ``HdfFluvialPluvial``:
- Never blind-swaps two adjacent sub-threshold opposite-label polygons.
- Never flips an isolated sub-threshold polygon (or one touching only ambiguous
  or corner-only neighbors).
- Absorbs sub-threshold fluvial/pluvial polygons only into qualifying
  (>= threshold) opposite-class polygons with which they share a 1D edge,
  iterating to a fixed point so alternating chains converge cleanly.
- Is strictly idempotent: applying the area filter twice produces the exact
  same classifications, attributes, and geometries as applying it once.
- Preserves ambiguous exemption, total area conservation, mesh isolation, and
  input presentation invariance.
"""
from __future__ import annotations

import tracemalloc

import geopandas as gpd
import h5py
import numpy as np
import pandas as pd
import pytest
import shapely
from shapely.geometry import Point, Polygon, box

from ras_commander.hdf import HdfFluvialPluvial, HdfMesh, HdfResultsMesh

T0 = pd.Timestamp("2000-01-01")
PRESENTATIONS = ["original", "rows_reversed", "rows_shuffled", "rings_reversed", "rings_rotated"]


@pytest.fixture
def empty_hdf(tmp_path):
    path = tmp_path / "synthetic.p01.hdf"
    with h5py.File(path, "w"):
        pass
    return path


def _patch(monkeypatch, cells, results):
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_polygons", staticmethod(lambda *a, **k: cells.copy()))
    monkeypatch.setattr(HdfResultsMesh, "get_mesh_max_ws", staticmethod(lambda *a, **k: results.copy()))


def _present(cells: gpd.GeoDataFrame, how: str) -> gpd.GeoDataFrame:
    if how == "original":
        return cells.copy()
    if how == "rows_reversed":
        return cells.iloc[::-1].reset_index(drop=True)
    if how == "rows_shuffled":
        return cells.sample(frac=1.0, random_state=42).reset_index(drop=True)
    out = cells.copy()
    if how == "rings_reversed":
        out["geometry"] = shapely.reverse(cells.geometry.values)
        return out
    if how == "rings_rotated":
        rotated = []
        for geom in cells.geometry.values:
            ring = np.asarray(geom.exterior.coords)[:-1]
            rotated.append(shapely.polygons(np.vstack([ring[1:], ring[:1], ring[1:2]])))
        out["geometry"] = rotated
        return out
    raise ValueError(how)


def _regions(gdf: gpd.GeoDataFrame) -> dict[tuple[str, str], shapely.Geometry]:
    assert not gdf.empty
    assert not gdf.duplicated(["mesh_name", "classification"]).any()
    return {(row.mesh_name, row.classification): row.geometry for row in gdf.itertuples()}


def _assert_frames_equal(actual: gpd.GeoDataFrame, expected: gpd.GeoDataFrame) -> None:
    actual = actual.copy()
    expected = expected.copy()
    actual.attrs = {}
    expected.attrs = {}
    assert list(actual.columns) == list(expected.columns)
    assert actual.crs == expected.crs
    pd.testing.assert_frame_equal(
        pd.DataFrame(actual.drop(columns="geometry")),
        pd.DataFrame(expected.drop(columns="geometry")),
        check_exact=True,
    )
    assert len(actual) == len(expected)
    for a_geom, e_geom in zip(actual.geometry, expected.geometry):
        assert a_geom.wkb == e_geom.wkb


def test_adjacent_small_opposite_polygons_do_not_blind_swap_and_are_idempotent(empty_hdf, monkeypatch):
    """Two adjacent 100x100 ft (~0.23 ac) opposite-label cells must NOT swap at 1 ac."""
    cells = gpd.GeoDataFrame(
        {"mesh_name": ["mesh", "mesh"], "cell_id": [0, 1]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100)],
        crs=2271,
    )
    results = pd.DataFrame({
        "mesh_name": ["mesh", "mesh"],
        "cell_id": [0, 1],
        "maximum_water_surface_time": [T0, T0 + pd.Timedelta(hours=24)],
    })
    _patch(monkeypatch, cells, results)

    raw = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(empty_hdf, delta_t=12, engine="h5py")
    once = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, min_polygon_area_acres=1.0, engine="h5py"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    # Cell 0 (t=0h) must remain pluvial; Cell 1 (t=24h) must remain fluvial.
    once_map = _regions(once)
    raw_map = _regions(raw)
    assert set(once_map) == {("mesh", "pluvial"), ("mesh", "fluvial")}
    assert once_map[("mesh", "pluvial")].equals(cells.geometry.iloc[0])
    assert once_map[("mesh", "fluvial")].equals(cells.geometry.iloc[1])
    assert once_map[("mesh", "pluvial")].equals(raw_map[("mesh", "pluvial")])
    assert once_map[("mesh", "fluvial")].equals(raw_map[("mesh", "fluvial")])

    # Strict idempotency: F(F(R)) == F(R).
    _assert_frames_equal(twice, once)


def test_isolated_small_polygons_separated_by_ambiguous_do_not_invert(empty_hdf, monkeypatch):
    """3-cell strip [0h, 24h, 48h] with delta_t=12h -> [pluvial, ambiguous, fluvial].

    Neither sub-threshold end cell touches any opposite-class polygon, so neither
    may flip its label and filtering must be idempotent.
    """
    cells = gpd.GeoDataFrame(
        {"mesh_name": ["mesh"] * 3, "cell_id": [0, 1, 2]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100), box(200, 0, 300, 100)],
        crs=2271,
    )
    results = pd.DataFrame({
        "mesh_name": ["mesh"] * 3,
        "cell_id": [0, 1, 2],
        "maximum_water_surface_time": [
            T0,
            T0 + pd.Timedelta(hours=24),
            T0 + pd.Timedelta(hours=48),
        ],
    })
    _patch(monkeypatch, cells, results)

    once = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, temporal_tolerance_hours=1.0, min_polygon_area_acres=1.0, engine="h5py"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert once_map[("mesh", "pluvial")].equals(cells.geometry.iloc[0])
    assert once_map[("mesh", "ambiguous")].equals(cells.geometry.iloc[1])
    assert once_map[("mesh", "fluvial")].equals(cells.geometry.iloc[2])
    _assert_frames_equal(twice, once)


def test_small_island_absorbs_into_qualifying_neighbor_and_is_idempotent(empty_hdf, monkeypatch):
    """A 0.23 ac pluvial cell touching a 2.07 ac fluvial cell merges into fluvial."""
    cells = gpd.GeoDataFrame(
        {"mesh_name": ["mesh", "mesh"], "cell_id": [0, 1]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 1000, 100)],
        crs=2271,
    )
    results = pd.DataFrame({
        "mesh_name": ["mesh", "mesh"],
        "cell_id": [0, 1],
        "maximum_water_surface_time": [T0, T0 + pd.Timedelta(hours=24)],
    })
    _patch(monkeypatch, cells, results)

    once = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, min_polygon_area_acres=1.0, engine="h5py"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert set(once_map) == {("mesh", "fluvial")}
    assert once_map[("mesh", "fluvial")].equals(shapely.union_all(cells.geometry.values))
    _assert_frames_equal(twice, once)


def test_alternating_small_chain_attached_to_qualifying_region_converges_idempotently():
    """Chain Q(pluvial, 5.74 ac) - s1(fluvial, 0.23 ac) - s2(pluvial, 0.23 ac) - s3(fluvial, 0.23 ac).

    Single-pass absorption would merge s1 and s2 into Q on pass 1 and leave s3
    unmerged until pass 2, violating F(F(R)) == F(R). Fixed-point absorption must
    converge in one call so F(F(R)) == F(R).
    """
    q = box(0, 0, 500, 500)        # ~5.74 acres (pluvial)
    s1 = box(500, 0, 600, 100)     # ~0.23 acres (fluvial)
    s2 = box(600, 0, 700, 100)     # ~0.23 acres (pluvial)
    s3 = box(700, 0, 800, 100)     # ~0.23 acres (fluvial)
    regions = gpd.GeoDataFrame(
        {
            "mesh_name": ["mesh", "mesh"],
            "classification": ["fluvial", "pluvial"],
            "cell_id": [1, 0],
        },
        geometry=[shapely.union_all([s1, s3]), shapely.union_all([q, s2])],
        crs=2271,
    )

    once = HdfFluvialPluvial._swap_small_polygons(regions, 1.0)
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert set(once_map) == {("mesh", "pluvial")}
    assert once_map[("mesh", "pluvial")].equals(shapely.union_all([q, s1, s2, s3]))
    _assert_frames_equal(twice, once)


def test_corner_only_contact_does_not_flip_and_is_idempotent():
    """A small fluvial cell touching a large pluvial cell at a single vertex cannot merge."""
    large_pluvial = box(0, 0, 500, 500)       # ~5.74 acres
    small_fluvial = box(500, 500, 600, 600)   # ~0.23 acres, touches only at (500, 500)
    regions = gpd.GeoDataFrame(
        {
            "mesh_name": ["mesh", "mesh"],
            "classification": ["fluvial", "pluvial"],
            "cell_id": [1, 0],
        },
        geometry=[small_fluvial, large_pluvial],
        crs=2271,
    )

    once = HdfFluvialPluvial._swap_small_polygons(regions, 1.0)
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert once_map[("mesh", "fluvial")].equals(small_fluvial)
    assert once_map[("mesh", "pluvial")].equals(large_pluvial)
    _assert_frames_equal(twice, once)


def test_threshold_above_all_polygons_preserves_all_labels():
    """When no polygon meets min_polygon_area_acres, zero labels invert."""
    regions = gpd.GeoDataFrame(
        {
            "mesh_name": ["mesh", "mesh", "mesh"],
            "classification": ["ambiguous", "fluvial", "pluvial"],
            "cell_id": [2, 1, 0],
        },
        geometry=[box(500, 0, 600, 100), box(100, 0, 400, 300), box(0, 0, 100, 100)],
        crs=2271,
    )

    once = HdfFluvialPluvial._swap_small_polygons(regions, 1e9)
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1e9)

    once_map = _regions(once)
    orig_map = _regions(regions)
    assert set(once_map) == set(orig_map)
    for key in orig_map:
        assert once_map[key].equals(orig_map[key])
    _assert_frames_equal(twice, once)


def test_ambiguous_exemption_and_non_absorption():
    """Ambiguous polygons are neither reclassified nor allowed to absorb small polygons."""
    large_ambiguous = box(0, 0, 500, 500)     # ~5.74 ac
    small_fluvial = box(500, 0, 600, 100)     # ~0.23 ac, touches only ambiguous
    large_pluvial = box(1000, 0, 1500, 500)   # ~5.74 ac
    small_ambiguous = box(1500, 0, 1600, 100) # ~0.23 ac, touches large pluvial
    regions = gpd.GeoDataFrame(
        {
            "mesh_name": ["mesh"] * 3,
            "classification": ["ambiguous", "fluvial", "pluvial"],
            "cell_id": [0, 1, 2],
        },
        geometry=[
            shapely.union_all([large_ambiguous, small_ambiguous]),
            small_fluvial,
            large_pluvial,
        ],
        crs=2271,
    )

    once = HdfFluvialPluvial._swap_small_polygons(regions, 1.0)
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert once_map[("mesh", "fluvial")].equals(small_fluvial)
    assert once_map[("mesh", "pluvial")].equals(large_pluvial)
    assert once_map[("mesh", "ambiguous")].equals(shapely.union_all([large_ambiguous, small_ambiguous]))
    _assert_frames_equal(twice, once)


def test_area_filter_is_mesh_isolated_with_coincident_coordinates():
    """A large polygon in mesh A must not absorb a small coincident polygon in mesh B."""
    regions = gpd.GeoDataFrame(
        {
            "mesh_name": ["A", "B"],
            "classification": ["pluvial", "fluvial"],
            "cell_id": [0, 0],
        },
        geometry=[box(0, 0, 500, 500), box(0, 0, 100, 100)],
        crs=2271,
    )

    once = HdfFluvialPluvial._swap_small_polygons(regions, 1.0)
    twice = HdfFluvialPluvial._swap_small_polygons(once, 1.0)

    once_map = _regions(once)
    assert once_map[("A", "pluvial")].equals(box(0, 0, 500, 500))
    assert once_map[("B", "fluvial")].equals(box(0, 0, 100, 100))
    _assert_frames_equal(twice, once)


@pytest.mark.parametrize("how", PRESENTATIONS)
def test_area_filter_is_presentation_invariant_and_idempotent(empty_hdf, monkeypatch, how):
    """Row order, ring winding, and start vertex do not affect filtered output."""
    rows = []
    times = []
    cid = 0
    for r in range(6):
        for c in range(6):
            rows.append({
                "mesh_name": "M",
                "cell_id": cid,
                "geometry": box(c * 100, r * 100, (c + 1) * 100, (r + 1) * 100),
            })
            # West half fluvial, east half pluvial, with one 0.23 ac island in each half
            late = c < 3
            if (r, c) == (2, 1):
                late = False
            if (r, c) == (3, 4):
                late = True
            times.append({
                "mesh_name": "M",
                "cell_id": cid,
                "maximum_water_surface_time": T0 + pd.Timedelta(hours=48 if late else 0),
            })
            cid += 1
    cells = gpd.GeoDataFrame(rows, geometry="geometry", crs=2271)
    ws = pd.DataFrame(times)

    _patch(monkeypatch, cells, ws)
    baseline = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, min_polygon_area_acres=1.0, engine="h5py"
    )
    _patch(monkeypatch, _present(cells, how), ws)
    other = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, min_polygon_area_acres=1.0, engine="h5py"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(other, 1.0)

    _assert_frames_equal(other, baseline)
    _assert_frames_equal(twice, other)
    # Both 0.23 ac islands merged into their ~4.13 ac surrounding halves.
    out_map = _regions(other)
    assert set(out_map) == {("M", "fluvial"), ("M", "pluvial")}
    assert len(getattr(out_map[("M", "fluvial")], "geoms", [out_map[("M", "fluvial")]])) == 1
    assert len(getattr(out_map[("M", "pluvial")], "geoms", [out_map[("M", "pluvial")]])) == 1


def test_exact_acreage_threshold_normalization_idempotency(empty_hdf, monkeypatch):
    """Ring normalization must not push a component across the exact acreage threshold
    after the final eligibility check (byte-identical WKB idempotency)."""
    x = 87.17928677525094
    y = 32.16114551584361
    z = 96.72938401962901
    cells = gpd.GeoDataFrame(
        {"mesh_name": ["M", "M", "M"], "cell_id": [0, 1, 2]},
        geometry=[
            box(0, -1, 1, 0),
            Polygon([(0, 0), (1, 0), (x, 0), (x, y / 2), (x, y), (0, y)]),
            box(x, 0, x + z, y / 2),
        ],
        crs=3857,
    )
    ws = pd.DataFrame(
        {
            "mesh_name": ["M", "M", "M"],
            "cell_id": [0, 1, 2],
            "maximum_water_surface_time": [
                pd.Timestamp("2000-01-03"),
                pd.Timestamp("2000-01-01"),
                pd.Timestamp("2000-01-01"),
            ],
        }
    )
    threshold = 1.077194041620494
    _patch(monkeypatch, cells, ws)
    once = HdfFluvialPluvial.generate_fluvial_pluvial_polygons(
        empty_hdf, delta_t=12, min_polygon_area_acres=threshold, engine="h5py"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(once, threshold)
    _assert_frames_equal(twice, once)
    assert set(once["classification"]) == {"pluvial"}


def test_long_alternating_chain_with_large_untouched_ring_bounded_memory():
    """Multi-pass chain absorption must converge cleanly and idempotently without
    retaining per-pass WKB snapshots of large unchanged geometries."""
    geoms = [box(-100, 0, 0, 100)]
    classes = ["pluvial"]
    for i in range(64):
        geoms.append(box(i, 0, i + 1, 1))
        classes.append("fluvial" if i % 2 == 0 else "pluvial")
    geoms.append(Point(0, 500).buffer(50, quad_segs=2000))
    classes.append("ambiguous")

    frame = (
        gpd.GeoDataFrame(
            {"mesh_name": ["M"] * len(geoms), "classification": classes},
            geometry=geoms,
            crs=3857,
        )
        .dissolve(by=["mesh_name", "classification"], aggfunc="first")
        .reset_index()
    )

    ring_wkb_bytes = len(geoms[-1].wkb)
    tracemalloc.start()
    try:
        once = HdfFluvialPluvial._swap_small_polygons(frame, min_polygon_area_acres=1.0)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # 32 absorption passes: retaining per-pass WKB snapshots would exceed 32 * ring_wkb_bytes (~4 MB).
    assert peak_bytes < 4 * ring_wkb_bytes, (
        f"Expected O(1) memory across passes, got {peak_bytes:,} B vs ring WKB {ring_wkb_bytes:,} B"
    )
    twice = HdfFluvialPluvial._swap_small_polygons(once, min_polygon_area_acres=1.0)
    _assert_frames_equal(twice, once)
    out_map = _regions(once)
    assert set(out_map) == {("M", "pluvial"), ("M", "ambiguous")}
    assert abs(once.geometry.area.sum() - frame.geometry.area.sum()) < 1e-6


def test_non_decreasing_component_count_raises_instead_of_silent_return(monkeypatch):
    """If an absorption pass ever fails to reduce the total polygon component count,
    the filter must raise RuntimeError rather than silently returning an unconverged frame."""
    frame = gpd.GeoDataFrame(
        {"mesh_name": ["M", "M"], "classification": ["fluvial", "pluvial"]},
        geometry=[box(0, 0, 10, 10), box(100, 100, 300, 300)],
        crs=3857,
    )

    def _force_isolated_flip(exploded, min_area):
        fluvial_mask = exploded["classification"] == "fluvial"
        pluvial_mask = pd.Series(False, index=exploded.index)
        return fluvial_mask, pluvial_mask

    monkeypatch.setattr(
        HdfFluvialPluvial,
        "_find_reclassifiable_small_polygons",
        staticmethod(_force_isolated_flip),
    )
    with pytest.raises(RuntimeError, match="component count did not strictly decrease"):
        HdfFluvialPluvial._swap_small_polygons(frame, min_polygon_area_acres=1.0)
