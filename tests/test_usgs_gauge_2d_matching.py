"""Offline contracts for gauge -> 2D cell / face matching (synthetic mesh, no HEC-RAS)."""

import geopandas as gpd
import pytest
from pyproj import Transformer
from shapely.geometry import LineString, Point

from ras_commander.hdf import HdfBase, HdfMesh
from ras_commander.usgs import GaugeMatcher
from ras_commander.usgs.gauge_matching import GaugeMatchingError

FT_CRS = "EPSG:2277"  # NAD83 / Texas Central (ftUS)
M_CRS = "EPSG:32614"  # WGS 84 / UTM 14N (metres)
FT_TO_M = 1200.0 / 3937.0  # US survey foot

GAUGE_LON, GAUGE_LAT = -98.0, 30.0


def _anchor(crs):
    return Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform(GAUGE_LON, GAUGE_LAT)


def _mesh(crs, mesh_name="Area A", spacing=100.0, origin_shift=(0.0, 0.0)):
    """3x3 cells (ids 0-8, row-major) plus their shared vertical faces.

    Cell 4 (centre) sits exactly on the gauge unless ``origin_shift`` moves it.
    """
    ax, ay = _anchor(crs)
    ax, ay = ax + origin_shift[0], ay + origin_shift[1]
    cells = []
    for row in range(3):
        for col in range(3):
            cells.append((mesh_name, row * 3 + col,
                          Point(ax + (col - 1) * spacing, ay + (row - 1) * spacing)))
    cell_gdf = gpd.GeoDataFrame(
        {"mesh_name": [c[0] for c in cells], "cell_id": [c[1] for c in cells],
         "is_ghost_cell": [False] * len(cells)},  # reader that carries ghost flags
        geometry=[c[2] for c in cells], crs=crs)
    # Vertical faces halfway between columns, one per row-gap.
    faces = []
    fid = 0
    for row in range(3):
        for col in range(2):
            x = ax + (col - 0.5) * spacing
            y0 = ay + (row - 1) * spacing - spacing / 2
            faces.append((mesh_name, fid, LineString([(x, y0), (x, y0 + spacing)])))
            fid += 1
    face_gdf = gpd.GeoDataFrame(
        {"mesh_name": [f[0] for f in faces], "face_id": [f[1] for f in faces]},
        geometry=[f[2] for f in faces], crs=crs)
    return cell_gdf, face_gdf


# --------------------------------------------------------------------------- cells
def test_cell_match_returns_contract_fields():
    cells, _ = _mesh(FT_CRS)
    match = GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=50.0)
    assert match["mesh_name"] == "Area A"
    assert match["cell_id"] == 4
    assert match["distance"] == pytest.approx(0.0, abs=1e-3)
    assert match["distance_m"] == pytest.approx(0.0, abs=1e-3)
    assert match["crs"] == FT_CRS or "2277" in match["crs"]
    assert match["crs_unit"].lower().startswith("us survey foot")
    assert match["max_distance_m"] == 50.0
    assert match["gauge_lon"] == GAUGE_LON and match["gauge_lat"] == GAUGE_LAT


def test_cell_match_picks_nearest_cell_not_centre():
    cells, _ = _mesh(FT_CRS, origin_shift=(-95.0, 0.0))  # centre column pushed west of gauge
    match = GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=100.0)
    # gauge is 5 ft west of column +1 -> cell 5 (row 1, col 2)
    assert match["cell_id"] == 5
    assert match["distance"] == pytest.approx(5.0, abs=1e-3)


@pytest.mark.parametrize("crs,factor", [(FT_CRS, FT_TO_M), (M_CRS, 1.0)])
def test_distance_m_converts_crs_units(crs, factor):
    cells, _ = _mesh(crs, origin_shift=(20.0, 0.0))  # 20 CRS units from gauge
    match = GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=1000.0)
    assert match["distance"] == pytest.approx(20.0, abs=1e-3)
    assert match["distance_m"] == pytest.approx(20.0 * factor, abs=1e-3)


def test_max_distance_is_metres_not_crs_units():
    cells, _ = _mesh(FT_CRS, origin_shift=(20.0, 0.0))  # 20 ftUS = 6.096 m
    assert GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, max_distance_m=7.0) is not None
    assert GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, max_distance_m=6.0) is None  # 20 would pass if mixed up


def test_max_distance_cutoff_rejects_far_gauge():
    cells, _ = _mesh(M_CRS, origin_shift=(5000.0, 0.0))
    assert GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, max_distance_m=500.0) is None


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), "far"])
def test_invalid_max_distance_is_rejected(bad):
    cells, _ = _mesh(M_CRS)
    with pytest.raises(ValueError, match="max_distance_m"):
        GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=bad)


def test_max_distance_is_required():
    cells, _ = _mesh(M_CRS)
    with pytest.raises(TypeError):
        GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells)  # type: ignore[call-arg]


def test_gauge_given_in_projected_crs_is_reprojected_to_mesh_crs():
    cells, _ = _mesh(M_CRS)
    gx, gy = _anchor(FT_CRS)  # gauge supplied in feet, mesh is in metres
    match = GaugeMatcher.match_gauge_to_2d_cell(
        gx, gy, cells, gauge_crs=FT_CRS, max_distance_m=1.0)
    assert match is not None
    assert match["cell_id"] == 4
    assert match["distance_m"] < 0.01


# ------------------------------------------------------------------- CRS validation
def test_mesh_without_crs_is_refused():
    cells, _ = _mesh(FT_CRS)
    cells = cells.set_crs(None, allow_override=True)
    with pytest.raises(GaugeMatchingError, match="CRS"):
        GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=50.0)


def test_geographic_mesh_crs_is_refused_degrees_vs_feet():
    cells, _ = _mesh(FT_CRS)
    geographic = cells.to_crs("EPSG:4326")
    with pytest.raises(GaugeMatchingError, match="geographic|degrees"):
        GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, geographic, max_distance_m=50.0)


def test_geographic_gauge_crs_with_projected_mesh_is_reprojected_not_compared_raw():
    # A raw lon/lat compared against feet would be ~1e6 units away.
    cells, _ = _mesh(FT_CRS)
    match = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, gauge_crs="EPSG:4326", max_distance_m=50.0)
    assert match["distance_m"] < 0.01


@pytest.mark.parametrize("lon,lat", [(float("nan"), 30.0), (-98.0, float("inf")), (-98.0, 91.0), (-181.0, 30.0)])
def test_invalid_geographic_coordinates_rejected(lon, lat):
    cells, _ = _mesh(M_CRS)
    with pytest.raises(ValueError, match="longitude|latitude|coordinate"):
        GaugeMatcher.match_gauge_to_2d_cell(lon, lat, cells, max_distance_m=50.0)


# -------------------------------------------------------------- mesh selection
def test_multi_mesh_returns_mesh_with_nearest_cell_even_when_cell_ids_repeat():
    near, _ = _mesh(M_CRS, mesh_name="Near")
    far, _ = _mesh(M_CRS, mesh_name="Far", origin_shift=(300.0, 0.0))
    both = gpd.GeoDataFrame(
        {"mesh_name": list(near["mesh_name"]) + list(far["mesh_name"]),
         "cell_id": list(near["cell_id"]) + list(far["cell_id"])},
        geometry=list(near.geometry) + list(far.geometry), crs=M_CRS)
    match = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, both, max_distance_m=50.0, assume_physical_cells=True)
    assert (match["mesh_name"], match["cell_id"]) == ("Near", 4)


def test_explicit_mesh_name_filters_candidates():
    near, _ = _mesh(M_CRS, mesh_name="Near")
    far, _ = _mesh(M_CRS, mesh_name="Far", origin_shift=(300.0, 0.0))
    both = gpd.GeoDataFrame(
        {"mesh_name": list(near["mesh_name"]) + list(far["mesh_name"]),
         "cell_id": list(near["cell_id"]) + list(far["cell_id"])},
        geometry=list(near.geometry) + list(far.geometry), crs=M_CRS)
    match = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, both, mesh_name="Far", max_distance_m=1000.0,
        assume_physical_cells=True)
    assert match["mesh_name"] == "Far"
    assert match["distance"] == pytest.approx(200.0, abs=1e-3)  # cell centre 200 m away, not 0


def test_unknown_mesh_name_raises():
    cells, _ = _mesh(M_CRS)
    with pytest.raises(GaugeMatchingError, match="Missing"):
        GaugeMatcher.match_gauge_to_2d_cell(
            GAUGE_LON, GAUGE_LAT, cells, mesh_name="Missing", max_distance_m=50.0)


def test_empty_cells_returns_none():
    empty = gpd.GeoDataFrame({"mesh_name": [], "cell_id": []}, geometry=[], crs=M_CRS)
    assert GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, empty, max_distance_m=50.0) is None


def test_ghost_cells_are_excluded_by_default():
    cells, _ = _mesh(M_CRS)
    cells["is_ghost_cell"] = False
    cells.loc[cells["cell_id"] == 4, "is_ghost_cell"] = True  # the exact-hit cell is a ghost
    match = GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, cells, max_distance_m=500.0)
    assert match["cell_id"] != 4
    keep = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, max_distance_m=500.0, exclude_ghost_cells=False)
    assert keep["cell_id"] == 4


def test_unflagged_cell_table_fails_closed_when_ghosts_must_be_excluded():
    # HdfMesh.get_mesh_cell_points() returns ghost centres by default and no flag column.
    cells, _ = _mesh(M_CRS)
    unflagged = cells.drop(columns="is_ghost_cell")
    with pytest.raises(GaugeMatchingError, match="ghost"):
        GaugeMatcher.match_gauge_to_2d_cell(GAUGE_LON, GAUGE_LAT, unflagged, max_distance_m=50.0)


def test_unflagged_cell_table_ok_when_caller_asserts_physical_or_keeps_ghosts():
    cells, _ = _mesh(M_CRS)
    unflagged = cells.drop(columns="is_ghost_cell")
    asserted = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, unflagged, max_distance_m=50.0, assume_physical_cells=True)
    kept = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, unflagged, max_distance_m=50.0, exclude_ghost_cells=False)
    assert asserted["cell_id"] == kept["cell_id"] == 4


def test_assume_physical_cells_does_not_override_flagged_ghosts():
    cells, _ = _mesh(M_CRS)
    cells.loc[cells["cell_id"] == 4, "is_ghost_cell"] = True
    match = GaugeMatcher.match_gauge_to_2d_cell(
        GAUGE_LON, GAUGE_LAT, cells, max_distance_m=500.0, assume_physical_cells=True)
    assert match["cell_id"] != 4


# ------------------------------------------------------------------------ faces
def test_face_match_returns_contract_fields():
    _, faces = _mesh(FT_CRS, origin_shift=(-25.0, 0.0))
    match = GaugeMatcher.match_gauge_to_2d_face(GAUGE_LON, GAUGE_LAT, faces, max_distance_m=50.0)
    assert match["mesh_name"] == "Area A"
    # faces sit at x = -50 and +50 around the (shifted) centre; gauge is 25 ft east of centre-25
    assert match["face_id"] in {2, 3}  # middle row, left or right of centre
    assert match["distance"] == pytest.approx(25.0, abs=1e-3)
    assert match["distance_m"] == pytest.approx(25.0 * FT_TO_M, abs=1e-3)
    assert match["crs_unit"].lower().startswith("us survey foot")


def test_face_match_picks_nearest_shared_face():
    _, faces = _mesh(M_CRS, origin_shift=(-40.0, 0.0))  # gauge 40 m east of centre line; faces at +/-50 -> east face 10 m away
    match = GaugeMatcher.match_gauge_to_2d_face(GAUGE_LON, GAUGE_LAT, faces, max_distance_m=50.0)
    assert match["face_id"] == 3
    assert match["distance"] == pytest.approx(10.0, abs=1e-6)


def test_face_max_distance_cutoff():
    _, faces = _mesh(M_CRS, origin_shift=(2000.0, 0.0))
    assert GaugeMatcher.match_gauge_to_2d_face(
        GAUGE_LON, GAUGE_LAT, faces, max_distance_m=100.0) is None


def test_face_geographic_crs_refused():
    _, faces = _mesh(FT_CRS)
    with pytest.raises(GaugeMatchingError, match="geographic|degrees"):
        GaugeMatcher.match_gauge_to_2d_face(
            GAUGE_LON, GAUGE_LAT, faces.to_crs("EPSG:4326"), max_distance_m=50.0)


def test_face_multi_mesh_resolves_mesh_name():
    _, near = _mesh(M_CRS, mesh_name="Near")
    _, far = _mesh(M_CRS, mesh_name="Far", origin_shift=(400.0, 0.0))
    both = gpd.GeoDataFrame(
        {"mesh_name": list(near["mesh_name"]) + list(far["mesh_name"]),
         "face_id": list(near["face_id"]) + list(far["face_id"])},
        geometry=list(near.geometry) + list(far.geometry), crs=M_CRS)
    match = GaugeMatcher.match_gauge_to_2d_face(GAUGE_LON, GAUGE_LAT, both, max_distance_m=100.0)
    assert match["mesh_name"] == "Near"


# ------------------------------------------------------------- HDF-level wrapper
@pytest.fixture
def fake_hdf(monkeypatch, tmp_path):
    hdf = tmp_path / "model.g01.hdf"
    hdf.write_bytes(b"")
    cells, faces = _mesh(FT_CRS)
    calls = {}

    def get_cells(path, include_ghost_cells=True, **kw):
        calls["include_ghost_cells"] = include_ghost_cells
        return cells

    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points", staticmethod(get_cells))
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_faces", staticmethod(lambda path: faces))
    monkeypatch.setattr(HdfBase, "get_projection", staticmethod(lambda path: FT_CRS))
    return hdf, calls


def test_hdf_wrapper_returns_cell_and_face(fake_hdf):
    hdf, calls = fake_hdf
    result = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)
    assert result["mesh_name"] == "Area A"
    assert result["cell_id"] == 4
    assert result["cell_distance_m"] == pytest.approx(0.0, abs=1e-3)
    assert result["face_id"] in {2, 3}
    assert result["face_distance_m"] == pytest.approx(50.0 * FT_TO_M, abs=1e-3)
    assert "2277" in result["crs"]
    assert calls["include_ghost_cells"] is False  # ghost guard on by default


def test_hdf_wrapper_ghost_cells_can_be_kept(fake_hdf):
    hdf, calls = fake_hdf
    GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0, exclude_ghost_cells=False)
    assert calls["include_ghost_cells"] is True


def test_hdf_wrapper_unknown_project_crs_fails_closed(fake_hdf, monkeypatch):
    hdf, _ = fake_hdf
    monkeypatch.setattr(HdfBase, "get_projection", staticmethod(lambda path: None))
    cells, faces = _mesh(FT_CRS)
    stripped = cells.set_crs(None, allow_override=True)
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points",
                        staticmethod(lambda path, include_ghost_cells=True, **kw: stripped))
    with pytest.raises(GaugeMatchingError, match="CRS"):
        GaugeMatcher.match_gauge_to_2d_elements(GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)


def test_hdf_wrapper_assigns_project_crs_to_crsless_geometry(fake_hdf, monkeypatch):
    hdf, _ = fake_hdf
    cells, faces = _mesh(FT_CRS)
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points", staticmethod(
        lambda path, include_ghost_cells=True, **kw: cells.set_crs(None, allow_override=True)))
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_faces", staticmethod(
        lambda path: faces.set_crs(None, allow_override=True)))
    result = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)
    assert result["cell_id"] == 4


def test_hdf_wrapper_conflicting_geometry_crs_fails_closed(fake_hdf, monkeypatch):
    hdf, _ = fake_hdf
    cells, _ = _mesh(M_CRS)  # metres cells vs feet project CRS
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points", staticmethod(
        lambda path, include_ghost_cells=True, **kw: cells))
    with pytest.raises(GaugeMatchingError, match="CRS"):
        GaugeMatcher.match_gauge_to_2d_elements(GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)


def test_hdf_wrapper_outside_max_distance_returns_none(fake_hdf):
    hdf, _ = fake_hdf
    assert GaugeMatcher.match_gauge_to_2d_elements(
        -97.9, 30.0, hdf, max_distance_m=50.0) is None


def test_hdf_wrapper_accepts_reader_output_without_ghost_flag(fake_hdf, monkeypatch):
    # The real reader, called with include_ghost_cells=False, returns no flag column.
    hdf, _ = fake_hdf
    cells, _ = _mesh(FT_CRS)
    unflagged = cells.drop(columns="is_ghost_cell")
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points", staticmethod(
        lambda path, include_ghost_cells=True, **kw: unflagged))
    result = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)
    assert result["cell_id"] == 4
    keep = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0, exclude_ghost_cells=False)
    assert keep["cell_id"] == 4


def test_hdf_wrapper_keeps_cell_when_matched_mesh_has_no_faces(fake_hdf, monkeypatch):
    # get_mesh_cell_faces() skips meshes without face topology.
    hdf, _ = fake_hdf
    near_cells, _ = _mesh(FT_CRS, mesh_name="Near")
    far_cells, far_faces = _mesh(FT_CRS, mesh_name="Far", origin_shift=(300.0, 0.0))
    both = gpd.GeoDataFrame(
        {"mesh_name": list(near_cells["mesh_name"]) + list(far_cells["mesh_name"]),
         "cell_id": list(near_cells["cell_id"]) + list(far_cells["cell_id"]),
         "is_ghost_cell": False},
        geometry=list(near_cells.geometry) + list(far_cells.geometry), crs=FT_CRS)
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_points", staticmethod(
        lambda path, include_ghost_cells=True, **kw: both))
    monkeypatch.setattr(HdfMesh, "get_mesh_cell_faces", staticmethod(lambda path: far_faces))
    result = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0)
    assert (result["mesh_name"], result["cell_id"]) == ("Near", 4)
    assert result["face_id"] is None and result["face_distance_m"] is None


def test_hdf_wrapper_face_lookup_can_be_disabled(fake_hdf):
    hdf, _ = fake_hdf
    result = GaugeMatcher.match_gauge_to_2d_elements(
        GAUGE_LON, GAUGE_LAT, hdf, max_distance_m=50.0, include_faces=False)
    assert result["face_id"] is None and result["face_distance_m"] is None
