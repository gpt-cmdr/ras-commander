"""Tests for 1D/2D Flow Roughness Factor authoring, monotonicity screening, and HDF reading."""

from __future__ import annotations

import logging
import math
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander.RasPlan import RasPlan
from ras_commander.geom.GeomLandCover import GeomLandCover
from ras_commander.hdf.HdfResultsPlan import HdfResultsPlan


EP45 = [(0.0, 4.0), (1.0, 1.0), (2.0, 0.5)]
MONO = [(0.0, 1.5), (1.0, 1.0), (2.0, 0.75), (3.0, 0.65)]
KNIFE = [(0.0, 2.0), (1.0, 1.0), (4.0, 1.0)]


SAMPLE_PLAN_TEXT = (
    "Plan Title=Flume Test\r\n"
    "Program Version=6.60\r\n"
    "BEGIN DESCRIPTION:\r\n"
    "Roughness Change=Fake            ,Reach           ,100     ,0       , 1 \r\n"
    "       0       9\r\n"
    "END DESCRIPTION:\r\n"
    "Echo Output=False\r\n"
    "Write Detailed= 0 \r\n"
    "XS Output Flag= 0 \r\n"
    "Specific Gage Flag= 0 \r\n"
)


def _sample_geom_text(storage_n: float = 0.03) -> str:
    return (
        "Geom Title=2D Flume\r\n"
        "Program Version=6.60\r\n"
        f"Storage Area Mannings={storage_n:g}\r\n"
        "LCMann Time=Jan/01/2000 00:00:00\r\n"
        "LCMann Region Time=Jan/01/2000 00:00:00\r\n"
        "LCMann Table=0\r\n"
        "LCMann Region Name=Chan\r\n"
        "LCMann Region Table=0\r\n"
        "LCMann Region Polygon=4\r\n"
        "          0.0000          0.0000        100.0000          0.0000\r\n"
        "        100.0000        100.0000          0.0000          0.0000\r\n"
        "LCMann Region Name=Overbank\r\n"
        "LCMann Region Table=0\r\n"
        "LCMann Region Polygon=4\r\n"
        "        100.0000          0.0000        200.0000          0.0000\r\n"
        "        200.0000        100.0000        100.0000          0.0000\r\n"
        "Composite Channel Slope=5\r\n"
    )


class TestFlowRoughnessScreening:
    def test_ep45_table_violates_both_segments(self):
        df = RasPlan.screen_flow_roughness_table(EP45)
        assert len(df) == 2
        assert df.attrs["is_monotone"] is False
        assert df.attrs["violating_segments"] == 2
        assert list(df["Status"]) == ["VIOLATES", "VIOLATES"]
        assert list(df["Monotone"]) == [False, False]
        assert math.isclose(df.loc[0, "Zero Crossing"], 4.0 / 3.0)
        assert math.isclose(df.loc[0, "Min Safe Zero Crossing"], 2.0)
        assert math.isclose(df.loc[0, "Criterion"], -2.0)
        assert math.isclose(df.loc[1, "Zero Crossing"], 3.0)
        assert math.isclose(df.loc[1, "Min Safe Zero Crossing"], 4.0)
        assert math.isclose(df.loc[1, "Criterion"], -0.5)

    def test_mono_table_passes_all_segments(self):
        df = GeomLandCover.screen_flow_roughness_table(MONO)
        assert len(df) == 3
        assert df.attrs["is_monotone"] is True
        assert df.attrs["violating_segments"] == 0
        assert list(df["Status"]) == ["PASS", "PASS", "PASS"]
        assert math.isclose(df.loc[0, "Zero Crossing"], 3.0)
        assert math.isclose(df.loc[1, "Zero Crossing"], 5.0)
        assert math.isclose(df.loc[2, "Zero Crossing"], 9.5)

    def test_knife_edge_exact_equality_is_marginal_and_monotone(self):
        df = RasPlan.screen_flow_roughness_table(KNIFE)
        assert len(df) == 2
        assert df.attrs["is_monotone"] is True
        assert df.attrs["violating_segments"] == 0
        assert df.loc[0, "Status"] == "MARGINAL"
        assert df.loc[0, "Monotone"] == True  # noqa: E712
        assert df.loc[0, "Criterion"] == 0.0
        assert df.loc[0, "End Elasticity"] == -1.0
        assert df.loc[1, "Status"] == "PASS"
        assert math.isinf(df.loc[1, "Zero Crossing"])

    def test_rising_and_constant_single_point_tables(self):
        rising = RasPlan.screen_flow_roughness_table([(0.0, 1.0), (100.0, 1.5)])
        assert rising.attrs["is_monotone"] is True
        assert rising.loc[0, "Status"] == "PASS"
        assert math.isinf(rising.loc[0, "Zero Crossing"])

        const_one = RasPlan.screen_flow_roughness_table([(0.0, 2.0)])
        assert const_one.empty
        assert const_one.attrs["is_monotone"] is True
        assert const_one.attrs["violating_segments"] == 0

    def test_input_coercion_and_validation(self):
        df_in = pd.DataFrame({"Flow": [0, 1000, 2000], "Roughness Factor": [1.5, 1.0, 0.75]})
        res_df = RasPlan.screen_flow_roughness_table(df_in)
        res_map = RasPlan.screen_flow_roughness_table({0: 1.5, 1000: 1.0, 2000: 0.75})
        assert res_df.attrs["is_monotone"] is True
        assert res_map.attrs["is_monotone"] is True

        for bad in (
            [],
            [(-1.0, 1.0), (1.0, 1.0)],
            [(0.0, 1.0), (1.0, 0.0)],
            [(1.0, 1.0), (1.0, 0.8)],
            [(0.0, float("nan")), (1.0, 1.0)],
            [(False, 1.0)],
        ):
            with pytest.raises(ValueError):
                RasPlan.screen_flow_roughness_table(bad)


class TestRasPlan1DFlowRoughness:
    def test_round_trip_multiline_upsert_and_remove(self, tmp_path: Path):
        p01 = tmp_path / "flume.p01"
        p01.write_bytes(SAMPLE_PLAN_TEXT.encode("utf-8"))

        # Description block contains a fake Roughness Change line; must be ignored.
        assert RasPlan.get_flow_roughness_factors(p01).empty

        # 7 pairs -> forces 2 fixed-width data lines (5 pairs + 2 pairs).
        seven_pairs = [
            (0, 1.5),
            (100, 1.4),
            (200, 1.3),
            (300, 1.2),
            (400, 1.1),
            (500, 1.0),
            (600, 0.95),
        ]
        RasPlan.set_flow_roughness_factors(
            p01, "River", "Reach", 200, 0, seven_pairs, create_backup=True
        )
        assert (tmp_path / "flume.p01.bak").exists()

        raw = p01.read_bytes()
        assert b"\r\n" in raw
        text = raw.decode("utf-8")
        assert "Roughness Change=River           ,Reach           ,200     ,0       , 7 \r\n" in text
        # Inserted before XS Output Flag=
        assert text.index("Roughness Change=River") < text.index("XS Output Flag=")

        parsed = RasPlan.get_flow_roughness_factors(p01)
        assert len(parsed) == 7
        assert list(parsed["Flow"]) == [float(q) for q, _ in seven_pairs]
        assert list(parsed["Roughness Factor"]) == [float(f) for _, f in seven_pairs]
        assert parsed["River"].unique().tolist() == ["River"]
        assert parsed["Upstream RS"].unique().tolist() == ["200"]
        assert parsed["Downstream RS"].unique().tolist() == ["0"]

        # Upsert same reach replaces in place; adding a second reach appends cleanly.
        RasPlan.set_flow_roughness_factors(
            p01, "River", "Reach", "200", "0", MONO, create_backup=False
        )
        RasPlan.set_flow_roughness_factors(
            p01, "Trib", "Lower", "50", "10", [(0, 1.2), (100, 1.0)], create_backup=False
        )
        parsed2 = RasPlan.get_flow_roughness_factors(p01)
        assert len(parsed2) == len(MONO) + 2
        assert parsed2["Block Index"].nunique() == 2

        # Filtered remove removes only Trib; River stays intact.
        removed = RasPlan.remove_flow_roughness_factors(p01, river="Trib", create_backup=False)
        assert removed == 1
        remaining = RasPlan.get_flow_roughness_factors(p01)
        assert remaining["River"].unique().tolist() == ["River"]
        assert len(remaining) == len(MONO)

        # Remove all
        assert RasPlan.remove_flow_roughness_factors(p01, create_backup=False) == 1
        assert RasPlan.get_flow_roughness_factors(p01).empty

    def test_screening_warning_and_strict_rejection(self, tmp_path: Path, caplog):
        p01 = tmp_path / "flume.p01"
        p01.write_bytes(SAMPLE_PLAN_TEXT.encode("utf-8"))

        with pytest.raises(ValueError, match="monotonicity criterion"):
            RasPlan.set_flow_roughness_factors(
                p01, "River", "Reach", 200, 0, EP45, allow_non_monotone=False
            )
        # File remained unchanged on rejection.
        assert RasPlan.get_flow_roughness_factors(p01).empty

        with caplog.at_level(logging.WARNING):
            RasPlan.set_flow_roughness_factors(
                p01, "River", "Reach", 200, 0, EP45, allow_non_monotone=True
            )
        assert any("monotonicity criterion" in rec.message for rec in caplog.records)
        assert len(RasPlan.get_flow_roughness_factors(p01)) == 3


class TestGeomLandCover2DFlowRoughness:
    def test_2d_round_trip_upsert_filter_and_remove(self, tmp_path: Path):
        g01 = tmp_path / "flume.g01"
        g01.write_bytes(_sample_geom_text(storage_n=0.03).encode("utf-8"))

        assert GeomLandCover.get_flow_roughness_factors(g01).empty

        curve_chan = [(0, 1.5), (1000, 1.0), (2000, 0.75)]
        assert GeomLandCover.set_flow_roughness_factors(g01, "Chan", curve_chan, create_backup=True)
        assert (tmp_path / "flume.g01.bak").exists()

        text = g01.read_bytes().decode("utf-8")
        assert "Roughness Change=                ,                ,        ,        , 3 \r\n" in text
        assert "Roughness Change Calib Region=Chan\r\n" in text

        # Add second region curve
        curve_ob = [(0, 1.2), (500, 1.0)]
        GeomLandCover.set_flow_roughness_factors(g01, "Overbank", curve_ob, create_backup=False)

        all_df = GeomLandCover.get_flow_roughness_factors(g01)
        assert len(all_df) == 5
        assert set(all_df["Region Name"]) == {"Chan", "Overbank"}

        chan_df = GeomLandCover.get_flow_roughness_factors(g01, region_name="Chan")
        assert list(chan_df["Flow"]) == [0.0, 1000.0, 2000.0]
        assert list(chan_df["Roughness Factor"]) == [1.5, 1.0, 0.75]

        # Upsert Chan replaces in place
        GeomLandCover.set_flow_roughness_factors(g01, "Chan", [(0, 2.0)], create_backup=False)
        chan_updated = GeomLandCover.get_flow_roughness_factors(g01, region_name="Chan")
        assert len(chan_updated) == 1
        assert chan_updated.loc[0, "Roughness Factor"] == 2.0

        # Remove single region vs all
        assert GeomLandCover.remove_flow_roughness_factors(g01, "Chan", create_backup=False) == 1
        assert GeomLandCover.get_flow_roughness_factors(g01, "Chan").empty
        assert len(GeomLandCover.get_flow_roughness_factors(g01)) == 2
        assert GeomLandCover.remove_flow_roughness_factors(g01, create_backup=False) == 1
        assert GeomLandCover.get_flow_roughness_factors(g01).empty

    def test_require_region_and_n0_guard_warning(self, tmp_path: Path, caplog):
        g01 = tmp_path / "flume_high_n.g01"
        g01.write_bytes(_sample_geom_text(storage_n=0.091).encode("utf-8"))

        with pytest.raises(ValueError, match="not found"):
            GeomLandCover.set_flow_roughness_factors(g01, "MissingRegion", MONO)

        with caplog.at_level(logging.WARNING):
            GeomLandCover.set_flow_roughness_factors(
                g01, "Chan", MONO, check_n0_guard=True, create_backup=False
            )
        assert any("silently skipped where base Manning's n > 0.09" in r.message for r in caplog.records)

        # At n0 = 0.090 (at the inclusive boundary), no guard warning should be emitted.
        g02 = tmp_path / "flume_ok_n.g01"
        g02.write_bytes(_sample_geom_text(storage_n=0.090).encode("utf-8"))
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            GeomLandCover.set_flow_roughness_factors(
                g02, "Chan", MONO, check_n0_guard=True, create_backup=False
            )
        assert not any("silently skipped" in r.message for r in caplog.records)


class TestHdfCalibrationRegionTimeseries:
    def test_reads_calibration_region_timeseries_and_startup_drop(self, tmp_path: Path):
        hdf_path = tmp_path / "flume.p01.hdf"
        ts_base = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
        with h5py.File(hdf_path, "w") as hf:
            attrs_dtype = np.dtype([("Name", "S16")])
            attrs = np.array([(b"Chan",), (b"Overbank",)], dtype=attrs_dtype)
            hf.create_dataset("Geometry/Land Cover (Manning's n)/Attributes", data=attrs)

            stamps = np.array(
                [b"01Jan2000 00:00:00", b"01Jan2000 00:01:00", b"01Jan2000 00:02:00", b"01Jan2000 00:03:00"],
                dtype="S20",
            )
            hf.create_dataset(f"{ts_base}/Time Date Stamp", data=stamps)

            cr = hf.create_group(f"{ts_base}/Calibration Regions")
            cr.create_dataset(
                "Flow Roughness Factor",
                data=np.array([[4.0, 1.0], [2.5, 1.0], [1.5, 1.0], [1.0, 1.0]], dtype=np.float32),
            )
            cr.create_dataset(
                "Outflow - Perimeter",
                data=np.array([[9999.0, 0.0], [9999.0, 0.0], [500.0, 10.0], [1000.0, 20.0]], dtype=np.float32),
            )

        df = HdfResultsPlan.get_calibration_region_timeseries(hdf_path)
        assert len(df) == 8
        assert list(df.columns) == ["Time", "Region Name", "Flow Roughness Factor", "Outflow - Perimeter"]
        assert set(df["Region Name"]) == {"Chan", "Overbank"}

        df_chan = HdfResultsPlan.get_calibration_region_timeseries(
            hdf_path,
            region_name="Chan",
            variables=["Flow Roughness Factor", "Outflow - Perimeter"],
            drop_startup_records=True,
        )
        assert len(df_chan) == 2
        assert list(df_chan["Outflow - Perimeter"]) == [500.0, 1000.0]
        assert list(df_chan["Flow Roughness Factor"]) == [1.5, 1.0]

        with pytest.raises(KeyError):
            HdfResultsPlan.get_calibration_region_timeseries(hdf_path, variables=["NoSuchVar"])

    def test_missing_calibration_regions_returns_empty(self, tmp_path: Path):
        hdf_path = tmp_path / "empty.p01.hdf"
        with h5py.File(hdf_path, "w") as hf:
            hf.create_group("Results/Unsteady")
        assert HdfResultsPlan.get_calibration_region_timeseries(hdf_path).empty
