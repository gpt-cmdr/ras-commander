import logging
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander import HdfXsec, RasPlan
from ras_commander.RasPrj import RasPrj
from ras_commander.geom.GeomMetadata import GeomMetadata
from ras_commander.hdf.HdfBase import HdfBase


def _write_legacy_geometry_hdf(path: Path) -> None:
    float32_missing = np.finfo(np.float32).max
    with h5py.File(path, "w") as hdf:
        xs = hdf.create_group("Geometry/Cross Sections")
        xs.create_dataset(
            "Polyline Info",
            data=np.array([[0, 2, 0, 1], [2, 3, 1, 1]], dtype=np.int32),
        )
        xs.create_dataset(
            "Polyline Parts",
            data=np.array([[0, 2], [0, 3]], dtype=np.int32),
        )
        xs.create_dataset(
            "Polyline Points",
            data=np.array(
                [[0.0, 10.0], [10.0, 10.0], [0.0, 0.0], [5.0, 1.0], [10.0, 0.0]],
                dtype=np.float64,
            ),
        )
        xs.create_dataset(
            "Station Elevation Info",
            data=np.array([[0, 3], [3, 3]], dtype=np.int32),
        )
        xs.create_dataset(
            "Station Elevation Values",
            data=np.array(
                [
                    [0.0, 101.0],
                    [5.0, 99.0],
                    [10.0, 101.0],
                    [0.0, 98.0],
                    [5.0, 96.0],
                    [10.0, 98.0],
                ],
                dtype=np.float32,
            ),
        )
        xs.create_dataset(
            "Station Manning's n Info",
            data=np.array([[0, 3], [3, 4]], dtype=np.int32),
        )
        xs.create_dataset(
            "Station Manning's n Values",
            data=np.array(
                [
                    [0.0, 0.04],
                    [2.0, 0.03],
                    [8.0, 0.05],
                    [0.0, 0.045],
                    [2.0, 0.035],
                    [8.0, 0.04],
                    [10.0, 0.05],
                ],
                dtype=np.float32,
            ),
        )
        xs.create_dataset("River Names", data=np.array([b"River A", b"River A"], dtype="S16"))
        xs.create_dataset("Reach Names", data=np.array([b"Reach 1", b"Reach 1"], dtype="S16"))
        xs.create_dataset("River Stations", data=np.array([b"200", b"100"], dtype="S8"))
        xs.create_dataset("Node Names", data=np.array([b"Upper", b"Lower"], dtype="S16"))
        xs.create_dataset(
            "Node Descriptions",
            data=np.array([b"Upstream section", b"Downstream section"], dtype="S64"),
        )
        xs.create_dataset(
            "Lengths",
            data=np.array(
                [[100.0, 110.0, 120.0], [float32_missing] * 3],
                dtype=np.float32,
            ),
        )
        xs.create_dataset(
            "Bank Stations",
            data=np.array([[2.0, 8.0], [2.0, 8.0]], dtype=np.float32),
        )
        xs.create_dataset(
            "Contr Expan Coef",
            data=np.array([[0.1, 0.3], [0.2, 0.4]], dtype=np.float32),
        )
        xs.create_dataset(
            "Hydraulic Tables Starting Elevation and Increment Size",
            data=np.array([[95.0, 1.0], [94.0, 0.5]], dtype=np.float32),
        )
        xs.create_dataset(
            "Hydraulic Tables Vertical and Horizontal Slices",
            data=np.array([[20, 5, 6, 7], [30, 8, 9, 10]], dtype=np.int32),
        )
        xs.create_dataset(
            "Blocked Ineffective Info",
            data=np.array([[0, 1], [1, 0]], dtype=np.int32),
        )
        xs.create_dataset(
            "Blocked Ineffective Values",
            data=np.array([[0.0, 1.5, 100.0]], dtype=np.float32),
        )

        centerline = hdf.create_group("Geometry/River Centerlines")
        centerline.create_dataset(
            "Polyline Info", data=np.array([[0, 3, 0, 1]], dtype=np.int32)
        )
        centerline.create_dataset(
            "Polyline Parts", data=np.array([[0, 3]], dtype=np.int32)
        )
        centerline.create_dataset(
            "Polyline Points",
            data=np.array([[5.0, 12.0], [5.0, 5.0], [5.0, -2.0]], dtype=np.float64),
        )
        centerline.create_dataset("River Names", data=np.array([b"River A"], dtype="S16"))
        centerline.create_dataset("Reach Names", data=np.array([b"Reach 1"], dtype="S16"))
        for name in ("US Junction", "US SA-2D", "DS Junction", "DS SA-2D"):
            centerline.create_dataset(name, data=np.array([b""], dtype="S16"))

        bank_lines = hdf.create_group("Geometry/River Bank Lines")
        bank_lines.create_dataset(
            "Bank Lines Info",
            data=np.array([[0, 2, 0, 1], [2, 2, 1, 1]], dtype=np.int32),
        )
        bank_lines.create_dataset(
            "Bank Lines Parts", data=np.array([[0, 2], [0, 2]], dtype=np.int32)
        )
        bank_lines.create_dataset(
            "Bank Lines Points",
            data=np.array(
                [[2.0, 12.0], [2.0, -2.0], [8.0, 12.0], [8.0, -2.0]],
                dtype=np.float64,
            ),
        )


def _convert_fixture_to_modern_schema(path: Path) -> None:
    attributes_dtype = np.dtype(
        [
            ("River", "S16"),
            ("Reach", "S16"),
            ("RS", "S8"),
            ("Name", "S16"),
            ("Description", "S64"),
            ("Len Left", "f4"),
            ("Len Channel", "f4"),
            ("Len Right", "f4"),
            ("Left Bank", "f4"),
            ("Right Bank", "f4"),
            ("Contr", "f4"),
            ("Expan", "f4"),
        ]
    )
    attributes = np.array(
        [
            (
                b"River A",
                b"Reach 1",
                b"200",
                b"Upper",
                b"Upstream section",
                100.0,
                110.0,
                120.0,
                2.0,
                8.0,
                0.1,
                0.3,
            ),
            (
                b"River A",
                b"Reach 1",
                b"100",
                b"Lower",
                b"Downstream section",
                0.0,
                0.0,
                0.0,
                2.0,
                8.0,
                0.2,
                0.4,
            ),
        ],
        dtype=attributes_dtype,
    )
    ineffective_dtype = np.dtype(
        [
            ("Left Sta", "f4"),
            ("Right Sta", "f4"),
            ("Elevation", "f4"),
            ("Permanent", "?"),
        ]
    )

    with h5py.File(path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        xs.create_dataset("Attributes", data=attributes)
        xs.move("Station Manning's n Info", "Manning's n Info")
        xs.move("Station Manning's n Values", "Manning's n Values")
        xs.create_dataset("Ineffective Info", data=xs["Blocked Ineffective Info"][()])
        xs.create_dataset(
            "Ineffective Blocks",
            data=np.array([(0.0, 1.5, 100.0, True)], dtype=ineffective_dtype),
        )
        legacy_only = (
            "River Names",
            "Reach Names",
            "River Stations",
            "Node Names",
            "Node Descriptions",
            "Lengths",
            "Bank Stations",
            "Contr Expan Coef",
            "Hydraulic Tables Starting Elevation and Increment Size",
            "Hydraulic Tables Vertical and Horizontal Slices",
            "Blocked Ineffective Info",
            "Blocked Ineffective Values",
        )
        for name in legacy_only:
            del xs[name]

        centerline = hdf["Geometry/River Centerlines"]
        centerline_dtype = np.dtype(
            [
                ("River Name", "S16"),
                ("Reach Name", "S16"),
                ("US Type", "S16"),
                ("US Name", "S16"),
                ("DS Type", "S16"),
                ("DS Name", "S16"),
            ]
        )
        centerline.create_dataset(
            "Attributes",
            data=np.array(
                [(b"River A", b"Reach 1", b"External", b"", b"External", b"")],
                dtype=centerline_dtype,
            ),
        )

        bank_lines = hdf["Geometry/River Bank Lines"]
        bank_lines.move("Bank Lines Info", "Polyline Info")
        bank_lines.move("Bank Lines Parts", "Polyline Parts")
        bank_lines.move("Bank Lines Points", "Polyline Points")


@pytest.mark.synthetic_hdf_layout
def test_reads_hec_ras_5_separated_cross_section_schema(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: "EPSG:26916")

    cross_sections = HdfXsec.get_cross_sections(hdf_path)

    assert len(cross_sections) == 2
    assert cross_sections.crs.to_epsg() == 26916
    assert cross_sections["River"].tolist() == ["River A", "River A"]
    assert cross_sections["Reach"].tolist() == ["Reach 1", "Reach 1"]
    assert cross_sections["RS"].tolist() == ["200", "100"]
    assert cross_sections["Name"].tolist() == ["Upper", "Lower"]
    assert cross_sections.geometry.apply(lambda geometry: len(geometry.coords)).tolist() == [2, 3]
    assert cross_sections.iloc[0]["station_elevation"].shape == (3, 2)
    assert cross_sections.iloc[1]["mannings_n"]["Mann n"] == pytest.approx(
        [0.045, 0.035, 0.04, 0.05]
    )
    assert cross_sections["n_lob"].tolist() == pytest.approx([0.04, 0.045])
    assert cross_sections["n_channel"].tolist() == pytest.approx([0.03, 0.035])
    assert cross_sections["n_rob"].tolist() == pytest.approx([0.05, 0.04])
    assert cross_sections["Len Channel"].iloc[0] == pytest.approx(110.0)
    assert np.isnan(cross_sections["Len Channel"].iloc[1])
    assert cross_sections["Contr"].tolist() == pytest.approx([0.1, 0.2])
    assert cross_sections["Expan"].tolist() == pytest.approx([0.3, 0.4])
    assert cross_sections["HP Count"].tolist() == [20, 30]
    assert cross_sections["HP Chan Slices"].tolist() == [6, 9]
    assert cross_sections.iloc[0]["ineffective_blocks"] == [
        {
            "Left Sta": 0.0,
            "Right Sta": 1.5,
            "Elevation": 100.0,
            "Permanent": False,
        }
    ]
    assert cross_sections.iloc[1]["ineffective_blocks"] == []


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("selector", [1, "01", "p01"])
def test_get_cross_sections_resolves_selector_with_ras_object(
    tmp_path,
    monkeypatch,
    selector,
):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)

    class FakeRasProject:
        plan_df = pd.DataFrame(
            [{"plan_number": "01", "geometry_number": "01"}]
        )

        @staticmethod
        def check_initialized():
            return None

    monkeypatch.setattr(
        RasPlan,
        "get_geom_path",
        staticmethod(lambda *_args, **_kwargs: hdf_path.with_suffix("")),
    )

    cross_sections = HdfXsec.get_cross_sections(
        selector,
        ras_object=FakeRasProject(),
    )

    assert len(cross_sections) == 2
    assert cross_sections["RS"].tolist() == ["200", "100"]


@pytest.mark.synthetic_hdf_layout
def test_get_cross_sections_accepts_path_string_and_open_hdf(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)

    from_path = HdfXsec.get_cross_sections(hdf_path)
    from_string = HdfXsec.get_cross_sections(str(hdf_path))
    with h5py.File(hdf_path, "r") as hdf:
        from_open_hdf = HdfXsec.get_cross_sections(hdf)

    expected_stations = ["200", "100"]
    assert from_path["RS"].tolist() == expected_stations
    assert from_string["RS"].tolist() == expected_stations
    assert from_open_hdf["RS"].tolist() == expected_stations


def test_get_cross_sections_unresolved_input_raises_file_not_found(tmp_path):
    missing = tmp_path / "missing.g01.hdf"

    with pytest.raises(FileNotFoundError, match="HDF file not found"):
        HdfXsec.get_cross_sections(missing)


@pytest.mark.synthetic_hdf_layout
def test_multipart_cross_section_preserves_disjoint_parts(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Polyline Info"]
        del xs["Polyline Parts"]
        del xs["Polyline Points"]
        xs.create_dataset(
            "Polyline Info",
            data=np.array([[0, 4, 0, 2], [4, 3, 2, 1]], dtype=np.int32),
        )
        xs.create_dataset(
            "Polyline Parts",
            data=np.array([[0, 2], [2, 2], [0, 3]], dtype=np.int32),
        )
        xs.create_dataset(
            "Polyline Points",
            data=np.array(
                [
                    [0.0, 10.0],
                    [4.0, 10.0],
                    [6.0, 10.0],
                    [10.0, 10.0],
                    [0.0, 0.0],
                    [5.0, 1.0],
                    [10.0, 0.0],
                ],
                dtype=np.float64,
            ),
        )

    cross_sections = HdfXsec.get_cross_sections(hdf_path)

    assert len(cross_sections) == 2
    assert cross_sections.geometry.iloc[0].geom_type == "MultiLineString"
    assert len(cross_sections.geometry.iloc[0].geoms) == 2
    assert cross_sections.geometry.iloc[1].geom_type == "LineString"


def test_legacy_schema_count_classifies_as_1d(tmp_path):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)

    metadata = GeomMetadata.get_geometry_counts(None, hdf_path)

    assert metadata["geometry_metadata_source"] == "hdf"
    assert metadata["geometry_metadata_valid"] is True
    assert metadata["num_cross_sections"] == 2
    assert metadata["has_1d_xs"] is True
    assert metadata["has_2d_mesh"] is False
    assert RasPrj._classify_geometry(pd.Series(metadata)) == "1D"


def test_legacy_schema_row_mismatch_fails_closed(tmp_path):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        del hdf["Geometry/Cross Sections/Node Names"]
        hdf["Geometry/Cross Sections"].create_dataset(
            "Node Names", data=np.array([b"Only one"], dtype="S16")
        )

    metadata = GeomMetadata.get_geometry_counts(None, hdf_path)

    assert metadata["geometry_metadata_valid"] is False
    assert metadata["has_1d_xs"] is None
    assert "row count mismatch" in metadata["geometry_metadata_error"]
    assert HdfXsec.get_cross_sections(hdf_path).empty


@pytest.mark.synthetic_hdf_layout
def test_legacy_schema_out_of_bounds_profile_slice_fails_closed(tmp_path):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        hdf["Geometry/Cross Sections/Station Elevation Info"][1] = [5, 2]

    assert HdfXsec.get_cross_sections(hdf_path).empty


@pytest.mark.synthetic_hdf_layout
def test_legacy_schema_fractional_profile_slice_fails_closed(tmp_path):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Station Elevation Info"]
        xs.create_dataset(
            "Station Elevation Info",
            data=np.array([[0.0, 3.0], [3.5, 2.0]], dtype=np.float64),
        )

    assert HdfXsec.get_cross_sections(hdf_path).empty


@pytest.mark.synthetic_hdf_layout
def test_legacy_schema_out_of_bounds_declared_polyline_fails_closed(tmp_path):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        hdf["Geometry/Cross Sections/Polyline Info"][0] = [0, 99, 0, 1]

    assert HdfXsec.get_cross_sections(hdf_path).empty


@pytest.mark.synthetic_hdf_layout
def test_reads_legacy_centerline_and_bank_line_schemas(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)

    centerlines = HdfXsec.get_river_centerlines(hdf_path)
    reaches = HdfXsec.get_river_reaches(hdf_path)
    bank_lines = HdfXsec.get_river_bank_lines(hdf_path)

    assert len(centerlines) == 1
    assert centerlines.loc[0, "River Name"] == "River A"
    assert centerlines.loc[0, "Reach Name"] == "Reach 1"
    assert centerlines.loc[0, "US Type"] == "External"
    assert centerlines.loc[0, "DS Type"] == "External"
    assert len(centerlines.geometry.iloc[0].coords) == 3
    assert reaches["river_id"].tolist() == [0]
    assert reaches["River Name"].tolist() == ["River A"]
    assert reaches["length"].tolist() == pytest.approx([14.0])
    assert len(bank_lines) == 2
    assert bank_lines["bank_side"].tolist() == ["Left", "Right"]
    assert bank_lines.geometry.apply(lambda geometry: len(geometry.coords)).tolist() == [2, 2]


@pytest.mark.synthetic_hdf_layout
def test_multipart_legacy_centerline_preserves_disjoint_parts(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Legacy.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)
    with h5py.File(hdf_path, "a") as hdf:
        centerline = hdf["Geometry/River Centerlines"]
        del centerline["Polyline Info"]
        del centerline["Polyline Parts"]
        del centerline["Polyline Points"]
        centerline.create_dataset(
            "Polyline Info", data=np.array([[0, 4, 0, 2]], dtype=np.int32)
        )
        centerline.create_dataset(
            "Polyline Parts", data=np.array([[0, 2], [2, 2]], dtype=np.int32)
        )
        centerline.create_dataset(
            "Polyline Points",
            data=np.array(
                [[5.0, 12.0], [5.0, 8.0], [6.0, 2.0], [6.0, -2.0]],
                dtype=np.float64,
            ),
        )

    centerlines = HdfXsec.get_river_centerlines(hdf_path)

    assert len(centerlines) == 1
    assert centerlines.geometry.iloc[0].geom_type == "MultiLineString"
    assert len(centerlines.geometry.iloc[0].geoms) == 2

    with h5py.File(hdf_path, "a") as hdf:
        hdf["Geometry/River Centerlines/Polyline Parts"][:] = [[0, 2], [1, 2]]

    assert HdfXsec.get_river_centerlines(hdf_path).empty


def test_modern_compound_schema_remains_supported(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Modern.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _convert_fixture_to_modern_schema(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)

    cross_sections = HdfXsec.get_cross_sections(hdf_path)

    assert len(cross_sections) == 2
    assert cross_sections["RS"].tolist() == ["200", "100"]
    assert cross_sections["Len Channel"].tolist() == pytest.approx([110.0, 0.0])
    assert cross_sections.iloc[0]["mannings_n"]["Mann n"] == pytest.approx(
        [0.04, 0.03, 0.05]
    )
    assert cross_sections.iloc[0]["ineffective_blocks"][0]["Permanent"] is True

    centerlines = HdfXsec.get_river_centerlines(hdf_path)
    bank_lines = HdfXsec.get_river_bank_lines(hdf_path)
    assert centerlines["River Name"].tolist() == ["River A"]
    assert centerlines["US Type"].tolist() == ["External"]
    assert bank_lines["bank_side"].tolist() == ["Left", "Right"]


def test_current_layout_row_mismatch_is_logged_and_returns_empty(tmp_path, caplog):
    hdf_path = tmp_path / "Modern.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _convert_fixture_to_modern_schema(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Manning's n Info"]
        xs.create_dataset("Manning's n Info", data=np.array([[0, 3]], dtype=np.int32))

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "row count mismatch" in caplog.text


def test_corrupt_compound_table_is_logged_and_returns_empty(tmp_path, caplog):
    hdf_path = tmp_path / "Corrupt.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _convert_fixture_to_modern_schema(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Attributes"]
        xs.create_dataset("Attributes", data=np.zeros((2, 3), dtype=np.float32))

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "one-dimensional" in caplog.text


def test_unreadable_file_is_logged_and_returns_empty(tmp_path, caplog):
    hdf_path = tmp_path / "Truncated.g01.hdf"
    hdf_path.write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 64)

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "Error processing cross-section data" in caplog.text


def test_absent_and_zero_row_tables_return_empty_without_error(tmp_path, caplog):
    no_group = tmp_path / "TwoD.g01.hdf"
    with h5py.File(no_group, "w") as hdf:
        hdf.create_group("Geometry/2D Flow Areas")
    assert HdfXsec.get_cross_sections(no_group).empty

    zero_rows = tmp_path / "Empty.g01.hdf"
    with h5py.File(zero_rows, "w") as hdf:
        hdf.create_group("Geometry/Cross Sections").create_dataset(
            "Attributes", data=np.zeros((0,), dtype=np.dtype([("RS", "S8")]))
        )
    assert HdfXsec.get_cross_sections(zero_rows).empty

    assert not any(record.levelno >= logging.ERROR for record in caplog.records)


def _add_stale_compound_tables(path: Path) -> None:
    """Add compound tables that omit the second cross section.

    This mirrors HEC-RAS 5.0.3 hybrid geometry files, whose compound
    ``Attributes``, ``Manning's n Info`` and ``Ineffective Info`` tables can
    omit a cross section that the separated datasets and the plain-text
    geometry contain.
    The stale values differ from the separated ones so a test can tell which
    were read.
    """
    attributes_dtype = np.dtype(
        [("River", "S16"), ("Reach", "S16"), ("RS", "S8"), ("Len Channel", "f4")]
    )
    ineffective_dtype = np.dtype(
        [("Left Sta", "f4"), ("Right Sta", "f4"), ("Elevation", "f4"), ("Permanent", "?")]
    )
    with h5py.File(path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        xs.create_dataset(
            "Attributes",
            data=np.array([(b"River A", b"Reach 1", b"200", 999.0)], dtype=attributes_dtype),
        )
        xs.create_dataset("Manning's n Info", data=np.array([[0, 1]], dtype=np.int32))
        xs.create_dataset(
            "Manning's n Values", data=np.array([[0.0, 0.9]], dtype=np.float32)
        )
        xs.create_dataset("Ineffective Info", data=np.array([[0, 1]], dtype=np.int32))
        xs.create_dataset(
            "Ineffective Blocks",
            data=np.array([(0.0, 9.0, 999.0, True)], dtype=ineffective_dtype),
        )


def test_hybrid_schema_reads_separated_datasets(tmp_path, monkeypatch, caplog):
    hdf_path = tmp_path / "Hybrid.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _add_stale_compound_tables(hdf_path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)

    with caplog.at_level(logging.WARNING, logger="ras_commander.hdf.HdfXsec"):
        cross_sections = HdfXsec.get_cross_sections(hdf_path)

    assert "Ignoring stale compound cross-section datasets" in caplog.text
    assert "Attributes, Ineffective Info, Manning's n Info" in caplog.text
    assert len(cross_sections) == 2
    assert cross_sections["River"].tolist() == ["River A", "River A"]
    assert cross_sections["RS"].tolist() == ["200", "100"]
    assert cross_sections["Len Channel"].iloc[0] == pytest.approx(110.0)
    assert cross_sections.iloc[1]["mannings_n"]["Mann n"] == pytest.approx(
        [0.045, 0.035, 0.04, 0.05]
    )
    assert cross_sections.iloc[0]["ineffective_blocks"] == [
        {
            "Left Sta": 0.0,
            "Right Sta": 1.5,
            "Elevation": 100.0,
            "Permanent": False,
        }
    ]


def test_hybrid_without_live_ineffective_pair_keeps_cross_sections(tmp_path, monkeypatch):
    hdf_path = tmp_path / "Hybrid.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _add_stale_compound_tables(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Blocked Ineffective Info"]
        del xs["Blocked Ineffective Values"]
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)

    cross_sections = HdfXsec.get_cross_sections(hdf_path)

    assert cross_sections["RS"].tolist() == ["200", "100"]
    assert cross_sections["ineffective_blocks"].tolist() == [[], []]


def test_hybrid_without_live_mannings_pair_reports_missing_data(tmp_path, caplog):
    hdf_path = tmp_path / "Hybrid.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _add_stale_compound_tables(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Station Manning's n Info"]
        del xs["Station Manning's n Values"]

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "Missing cross-section info/value dataset pair" in caplog.text


def test_hybrid_schema_count_uses_separated_rows(tmp_path):
    hdf_path = tmp_path / "Hybrid.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _add_stale_compound_tables(hdf_path)

    metadata = GeomMetadata.get_geometry_counts(None, hdf_path)

    assert metadata["geometry_metadata_valid"] is True
    assert metadata["num_cross_sections"] == 2


def test_hybrid_schema_with_disagreeing_anchors_fails_closed(tmp_path, caplog):
    hdf_path = tmp_path / "Hybrid.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    _add_stale_compound_tables(hdf_path)
    with h5py.File(hdf_path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        del xs["Node Names"]
        xs.create_dataset("Node Names", data=np.array([b"Only one"], dtype="S16"))

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "row count mismatch" in caplog.text


@pytest.mark.parametrize(
    "rows",
    [
        [(b"River A", b"Reach 1", b"999")],
        [
            (b"River A", b"Reach 1", b"200"),
            (b"River A", b"Reach 1", b"100"),
            (b"River A", b"Reach 1", b"50"),
        ],
    ],
    ids=["unknown-station", "more-compound-rows"],
)
def test_compound_table_that_is_not_an_omission_fails_closed(tmp_path, caplog, rows):
    hdf_path = tmp_path / "Conflicting.g01.hdf"
    _write_legacy_geometry_hdf(hdf_path)
    dtype = np.dtype([("River", "S16"), ("Reach", "S16"), ("RS", "S8")])
    with h5py.File(hdf_path, "a") as hdf:
        hdf["Geometry/Cross Sections"].create_dataset(
            "Attributes", data=np.array(rows, dtype=dtype)
        )

    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(hdf_path).empty
    assert "row count mismatch" in caplog.text
    metadata = GeomMetadata.get_geometry_counts(None, hdf_path)
    assert metadata["geometry_metadata_valid"] is False


@pytest.mark.parametrize("backend", ["python", "auto"])
def test_compound_schema_remains_authoritative_with_aligned_separated_extras(tmp_path, monkeypatch, backend):
    """Extra identity/roughness tables must not change valid compound results."""
    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", backend)
    path = tmp_path / "ModernWithExtras.g01.hdf"
    _write_legacy_geometry_hdf(path)
    _convert_fixture_to_modern_schema(path)
    monkeypatch.setattr(HdfBase, "get_projection", lambda *_args, **_kwargs: None)
    baseline = HdfXsec.get_cross_sections(path)
    with h5py.File(path, "a") as hdf:
        xs = hdf["Geometry/Cross Sections"]
        xs.create_dataset("River Stations", data=np.array([b"X", b"Y"], dtype="S8"))
        xs.create_dataset("Node Names", data=np.array([b"Other upper", b"Other lower"], dtype="S16"))
        xs.create_dataset("Station Manning's n Info", data=np.array([[0, 1], [1, 1]], dtype=np.int32))
        xs.create_dataset("Station Manning's n Values", data=np.array([[0, 0.9], [0, 0.9]], dtype=np.float32))
    result = HdfXsec.get_cross_sections(path)
    assert result["RS"].tolist() == baseline["RS"].tolist() == ["200", "100"]
    assert result["Name"].tolist() == baseline["Name"].tolist()
    assert result["n_channel"].tolist() == pytest.approx(baseline["n_channel"].tolist())
    for index in range(len(result)):
        assert result.iloc[index]["mannings_n"]["Mann n"] == pytest.approx(
            baseline.iloc[index]["mannings_n"]["Mann n"])
        assert result.iloc[index].geometry.equals(baseline.iloc[index].geometry)
    metadata = GeomMetadata.get_geometry_counts(None, path)
    assert metadata["geometry_metadata_valid"] is True
    assert metadata["num_cross_sections"] == len(result) == 2


def test_disagreeing_compound_and_separated_row_anchors_remain_unresolved(tmp_path, monkeypatch, caplog):
    """Contradictory row counts cannot identify which representation is current."""
    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", "python")
    path = tmp_path / "ConflictingLayouts.g01.hdf"
    _write_legacy_geometry_hdf(path)
    dtype = np.dtype([("River", "S16"), ("Reach", "S16"), ("RS", "S8")])
    with h5py.File(path, "a") as hdf:
        hdf["Geometry/Cross Sections"].create_dataset("Attributes", data=np.zeros(3, dtype=dtype))
    with caplog.at_level(logging.ERROR, logger="ras_commander.hdf.HdfXsec"):
        assert HdfXsec.get_cross_sections(path).empty
    assert "row count mismatch" in caplog.text
    metadata = GeomMetadata.get_geometry_counts(None, path)
    assert metadata["geometry_metadata_valid"] is False
