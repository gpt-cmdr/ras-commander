"""
Tests for HdfResultsSediment: 2D mobile-bed (sediment) plan-HDF results reader.

These tests build a minimal synthetic plan HDF that mimics the HEC-RAS
``Sediment Bed`` output block plus the embedded geometry datasets the reader
needs, so they run fast and deterministically without HEC-RAS. Real-HEC-RAS
integration coverage lives in examples/230 and examples/232.

Covered:
- unit-system detection (SI vs US Customary) and native-unit volumes
- zero-area perimeter/ghost cells dropping out of volume integrals and extrema
- GeoDataFrame column/attrs contracts
- optional active-layer gradation present vs. missing (clear ValueError)
- timeseries DataArray shape/coords
"""

from __future__ import annotations

import numpy as np
import pytest

h5py = pytest.importorskip("h5py")
pytest.importorskip("geopandas")

from ras_commander.hdf import HdfResultsSediment

_BED = ("Results/Unsteady/Output/Output Blocks/Sediment Bed/"
        "Unsteady Time Series/2D Flow Areas")


def _write_synthetic_plan_hdf(path, *, si_units, area="Perimeter 1",
                              with_d50=True):
    """Create a minimal plan-HDF-like file the reader can parse.

    5 cells; 2 of them (indices 2 and 4) are zero-area ghost cells.
    Final bed change = [-1, +2, +5(ghost), -0.5, +9(ghost)].
    Surface area     = [10, 20,  0,        30,    0].
    """
    surface_area = np.array([10.0, 20.0, 0.0, 30.0, 0.0], dtype="f4")
    centers = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [4, 0]], dtype="f8")
    # two time steps; final row is the one read by default (time_index=-1)
    bed_change = np.array([[0, 0, 0, 0, 0],
                           [-1.0, 2.0, 5.0, -0.5, 9.0]], dtype="f4")
    bed_elev = bed_change + 100.0
    d50 = np.array([[2.0] * 5, [2.5, 3.0, 0.0, 4.0, 0.0]], dtype="f4")

    with h5py.File(path, "w") as f:
        f.attrs["Units System"] = np.bytes_("SI Units" if si_units else "US Customary")
        geom = f.create_group("Geometry")
        geom.attrs["SI Units"] = np.bytes_("True" if si_units else "False")
        ga = geom.create_group(f"2D Flow Areas/{area}")
        ga.create_dataset("Cells Surface Area", data=surface_area)
        ga.create_dataset("Cells Center Coordinate", data=centers)

        base = f.create_group(f"{_BED}/{area}")
        base.create_dataset("Cell Bed Change", data=bed_change)
        base.create_dataset("Cell Bed Elevation", data=bed_elev)
        base.create_dataset("Cell Initial Bed Elevation", data=bed_elev[:1])
        if with_d50:
            base.create_dataset("Cell Active Layer Percentile Diameters - D50", data=d50)
        f.create_dataset(
            "Results/Unsteady/Output/Output Blocks/Sediment Bed/"
            "Unsteady Time Series/Time", data=np.array([0.0, 1.0]))
    return path


@pytest.fixture
def si_hdf(tmp_path):
    return str(_write_synthetic_plan_hdf(tmp_path / "Weise.p01.hdf", si_units=True,
                                         area="2DArea"))


@pytest.fixture
def us_hdf(tmp_path):
    return str(_write_synthetic_plan_hdf(tmp_path / "River.p01.hdf", si_units=False))


@pytest.fixture
def us_hdf_no_d50(tmp_path):
    return str(_write_synthetic_plan_hdf(tmp_path / "River.p02.hdf", si_units=False,
                                         with_d50=False))


class TestDiscovery:
    def test_is_sediment_plan(self, us_hdf):
        assert HdfResultsSediment.is_sediment_plan(us_hdf) is True

    def test_is_sediment_plan_false(self, tmp_path):
        empty = tmp_path / "Empty.p01.hdf"
        with h5py.File(empty, "w") as f:
            f.create_group("Results")
        assert HdfResultsSediment.is_sediment_plan(str(empty)) is False

    def test_get_sediment_mesh_areas(self, si_hdf):
        assert HdfResultsSediment.get_sediment_mesh_areas(si_hdf) == ["2DArea"]


class TestVolumes:
    @pytest.mark.synthetic_hdf_layout
    def test_us_units_and_values(self, us_hdf):
        df = HdfResultsSediment.get_bed_change_volumes(us_hdf)
        assert len(df) == 1
        row = df.iloc[0]
        assert row["length_unit"] == "ft"
        # only the 3 non-zero-area cells count
        assert row["n_cells"] == 3
        # net = -1*10 + 2*20 + -0.5*30 = 15 ; erosion = -25 ; deposition = 40
        assert row["net_bed_volume"] == pytest.approx(15.0)
        assert row["erosion_volume"] == pytest.approx(-25.0)
        assert row["deposition_volume"] == pytest.approx(40.0)
        # ghost cell (+9) must NOT become max_deposition; wet max is +2
        assert row["max_deposition"] == pytest.approx(2.0)
        assert row["max_scour"] == pytest.approx(-1.0)

    @pytest.mark.synthetic_hdf_layout
    def test_si_unit_detection(self, si_hdf):
        df = HdfResultsSediment.get_bed_change_volumes(si_hdf)
        assert df.iloc[0]["length_unit"] == "m"


class TestPerCell:
    @pytest.mark.synthetic_hdf_layout
    def test_cell_bed_change_gdf_contract(self, us_hdf):
        gdf = HdfResultsSediment.get_cell_bed_change(us_hdf)
        assert list(gdf.columns) == ["mesh_name", "cell_id", "bed_change",
                                     "surface_area", "geometry"]
        assert len(gdf) == 5
        assert gdf.attrs["length_unit"] == "ft"
        assert gdf.attrs["units"] == "ft"
        # final-timestep values
        assert gdf["bed_change"].tolist() == [-1.0, 2.0, 5.0, -0.5, 9.0]

    @pytest.mark.synthetic_hdf_layout
    def test_cell_bed_elevation(self, si_hdf):
        gdf = HdfResultsSediment.get_cell_bed_elevation(si_hdf)
        assert "bed_elevation" in gdf.columns
        assert gdf.attrs["length_unit"] == "m"


class TestActiveLayer:
    @pytest.mark.synthetic_hdf_layout
    def test_d50_present(self, us_hdf):
        gdf = HdfResultsSediment.get_active_layer_grain_class(us_hdf, "D50")
        assert "d50_mm" in gdf.columns
        assert gdf.attrs["units"] == "mm"  # grain size always mm

    def test_d50_missing_raises(self, us_hdf_no_d50):
        with pytest.raises(ValueError, match="not found"):
            HdfResultsSediment.get_active_layer_grain_class(us_hdf_no_d50, "D50")

    def test_invalid_percentile(self, us_hdf):
        with pytest.raises(ValueError, match="D10, D50, or D90"):
            HdfResultsSediment.get_active_layer_grain_class(us_hdf, "D55")


class TestTimeseries:
    def test_timeseries_shape(self, us_hdf):
        da = HdfResultsSediment.get_cell_bed_change_timeseries(us_hdf)
        assert da.dims == ("time", "cell_id")
        assert da.shape == (2, 5)
        assert da.attrs["units"] == "ft"
        assert list(da.coords["time"].values) == [0.0, 1.0]

    def test_timeseries_si_units(self, si_hdf):
        # SI model -> timeseries units must be 'm', not hardcoded 'ft'
        da = HdfResultsSediment.get_cell_bed_change_timeseries(si_hdf)
        assert da.attrs["units"] == "m"


class TestTimeIndexAndPercentiles:
    @pytest.mark.synthetic_hdf_layout
    def test_time_index_selects_row(self, us_hdf):
        # time_index=0 is the all-zero first snapshot; default -1 is the active one
        first = HdfResultsSediment.get_cell_bed_change(us_hdf, time_index=0)
        assert first["bed_change"].tolist() == [0.0, 0.0, 0.0, 0.0, 0.0]
        last = HdfResultsSediment.get_cell_bed_change(us_hdf, time_index=-1)
        assert last["bed_change"].tolist() == [-1.0, 2.0, 5.0, -0.5, 9.0]

    @pytest.mark.synthetic_hdf_layout
    @pytest.mark.parametrize("pct", ["D10", "D50", "D90"])
    def test_each_percentile(self, tmp_path, pct):
        # write a model that requests all three percentiles
        p = tmp_path / f"Grain_{pct}.p01.hdf"
        with h5py.File(p, "w") as f:
            f.attrs["Units System"] = np.bytes_("US Customary")
            g = f.create_group("Geometry")
            g.attrs["SI Units"] = np.bytes_("False")
            ga = g.create_group("2D Flow Areas/A")
            ga.create_dataset("Cells Surface Area", data=np.ones(3, dtype="f4"))
            ga.create_dataset("Cells Center Coordinate", data=np.zeros((3, 2), dtype="f8"))
            b = f.create_group(f"{_BED}/A")
            b.create_dataset("Cell Bed Change", data=np.zeros((1, 3), dtype="f4"))
            for q in ("D10", "D50", "D90"):
                b.create_dataset(f"Cell Active Layer Percentile Diameters - {q}",
                                 data=np.full((1, 3), 1.0, dtype="f4"))
        gdf = HdfResultsSediment.get_active_layer_grain_class(str(p), pct)
        assert f"{pct.lower()}_mm" in gdf.columns


class TestMultiArea:
    @pytest.fixture
    def two_area_hdf(self, tmp_path):
        p = tmp_path / "Multi.p01.hdf"
        with h5py.File(p, "w") as f:
            f.attrs["Units System"] = np.bytes_("US Customary")
            g = f.create_group("Geometry")
            g.attrs["SI Units"] = np.bytes_("False")
            for area, n, bc in [("A", 3, -1.0), ("B", 2, 2.0)]:
                ga = g.create_group(f"2D Flow Areas/{area}")
                ga.create_dataset("Cells Surface Area", data=np.full(n, 10.0, dtype="f4"))
                ga.create_dataset("Cells Center Coordinate", data=np.zeros((n, 2), dtype="f8"))
                b = f.create_group(f"{_BED}/{area}")
                b.create_dataset("Cell Bed Change", data=np.full((1, n), bc, dtype="f4"))
        return str(p)

    def test_areas_listed(self, two_area_hdf):
        assert set(HdfResultsSediment.get_sediment_mesh_areas(two_area_hdf)) == {"A", "B"}

    @pytest.mark.synthetic_hdf_layout
    def test_volumes_one_row_per_area(self, two_area_hdf):
        df = HdfResultsSediment.get_bed_change_volumes(two_area_hdf)
        assert len(df) == 2

    @pytest.mark.synthetic_hdf_layout
    def test_mesh_name_selects_one(self, two_area_hdf):
        df = HdfResultsSediment.get_bed_change_volumes(two_area_hdf, mesh_name="B")
        assert len(df) == 1 and df.iloc[0]["mesh_name"] == "B"

    def test_ambiguous_area_raises(self, two_area_hdf):
        # multiple areas with no mesh_name -> per-cell getters must raise
        with pytest.raises(ValueError, match="Multiple sediment 2D areas"):
            HdfResultsSediment.get_cell_bed_change(two_area_hdf)


class TestErrorContracts:
    def test_bad_mesh_name_raises_per_cell(self, us_hdf):
        with pytest.raises(ValueError, match="not found"):
            HdfResultsSediment.get_cell_bed_change(us_hdf, mesh_name="NOPE")

    def test_bad_mesh_name_raises_volumes(self, us_hdf):
        # previously returned an empty DataFrame; must now raise
        with pytest.raises(ValueError, match="not found"):
            HdfResultsSediment.get_bed_change_volumes(us_hdf, mesh_name="NOPE")

    @pytest.mark.synthetic_hdf_layout
    def test_length_mismatch_raises(self, tmp_path):
        p = tmp_path / "Mismatch.p01.hdf"
        with h5py.File(p, "w") as f:
            f.attrs["Units System"] = np.bytes_("US Customary")
            g = f.create_group("Geometry")
            g.attrs["SI Units"] = np.bytes_("False")
            ga = g.create_group("2D Flow Areas/A")
            ga.create_dataset("Cells Surface Area", data=np.ones(2, dtype="f4"))      # 2 cells
            ga.create_dataset("Cells Center Coordinate", data=np.zeros((2, 2), dtype="f8"))
            b = f.create_group(f"{_BED}/A")
            b.create_dataset("Cell Bed Change", data=np.ones((1, 4), dtype="f4"))      # 4 cells
        with pytest.raises(ValueError, match="length mismatch"):
            HdfResultsSediment.get_bed_change_volumes(str(p))

    @pytest.mark.synthetic_hdf_layout
    def test_one_d_dataset_handled(self, tmp_path):
        p = tmp_path / "OneD.p01.hdf"
        with h5py.File(p, "w") as f:
            f.attrs["Units System"] = np.bytes_("US Customary")
            g = f.create_group("Geometry")
            g.attrs["SI Units"] = np.bytes_("False")
            ga = g.create_group("2D Flow Areas/A")
            ga.create_dataset("Cells Surface Area", data=np.ones(3, dtype="f4"))
            ga.create_dataset("Cells Center Coordinate", data=np.zeros((3, 2), dtype="f8"))
            b = f.create_group(f"{_BED}/A")
            b.create_dataset("Cell Bed Change", data=np.array([1.0, 2.0, 3.0], dtype="f4"))  # 1-D
        gdf = HdfResultsSediment.get_cell_bed_change(str(p))
        assert gdf["bed_change"].tolist() == [1.0, 2.0, 3.0]
        ts = HdfResultsSediment.get_cell_bed_change_timeseries(str(p))
        assert ts.shape == (1, 3)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("column", ["HDF_Results_Path", "full_path"])
@pytest.mark.parametrize("owns_result", [False, True])
def test_implicit_project_units_require_plan_ownership(tmp_path, monkeypatch, column, owns_result):
    import importlib
    from types import SimpleNamespace
    import pandas as pd

    path = _write_synthetic_plan_hdf(tmp_path / "A.p01.hdf", si_units=True)
    project_file = tmp_path / "B.prj"
    project_file.write_text("Proj Title=B\nEnglish Units\n")
    candidate = path if owns_result else tmp_path / "B.p01.hdf"
    if column == "full_path":
        candidate = candidate.with_suffix("")
    project = SimpleNamespace(
        initialized=True, project_folder=tmp_path, prj_file=project_file,
        plan_df=pd.DataFrame({column: [str(candidate)]}),
    )
    monkeypatch.setattr(importlib.import_module("ras_commander.RasPrj"), "ras", project)
    if owns_result:
        # A verified owning project's conflicting units still must raise.
        with pytest.raises(ValueError, match="Project file marker"):
            HdfResultsSediment.get_cell_bed_change(path)
    else:
        frame = HdfResultsSediment.get_cell_bed_change(path)
        assert frame.attrs["length_unit"] == "m"
        assert frame.attrs["units"] == "m"
