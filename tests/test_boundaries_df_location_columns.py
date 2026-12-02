"""Regression tests for ``boundaries_df`` Boundary Location columns (issue #911).

``Boundary Location=`` fields are positional: river, reach, river station,
downstream river station, structure/connection, storage area or 2D flow area,
pump station, and 2D BC line. Before the fix, 1D rows put the reach in
``river_station`` and the river station in ``storage_area_name``.

The real-project tests extract official example projects into pytest
temporary folders and only parse text; they never run HEC-RAS.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ras_commander import RasExamples, RasPrj, init_ras_project

LOCATION_COLUMNS = [
    "river_reach_name",
    "river",
    "reach",
    "river_station",
    "downstream_river_station",
    "structure_name",
    "storage_area_name",
    "pump_station_name",
    "area_2d",
    "bc_line_name",
]


def _boundaries(project_name: str, tmp_path: Path, suffix: str):
    try:
        project_path = RasExamples.extract_project(
            project_name, output_path=tmp_path, suffix=suffix
        )
    except Exception as exc:  # pragma: no cover - depends on example availability
        pytest.skip(
            f"RasExamples project {project_name!r} is unavailable: "
            f"{type(exc).__name__}: {exc}"
        )
    ras_object = init_ras_project(
        Path(project_path),
        "7.0",
        ras_object="new",
        load_results_summary=False,
        hide_intro=True,
    )
    frame = ras_object.boundaries_df
    assert set(LOCATION_COLUMNS) <= set(frame.columns)
    return frame


def _rows(frame, unsteady_number):
    return [
        tuple(row[c] for c in ("river", "reach", "river_station", "bc_type"))
        for _, row in frame[frame["unsteady_number"] == unsteady_number].iterrows()
    ]


def test_location_fields_map_by_position():
    fields = RasPrj._parse_boundary_location_fields(
        "Fall River      ,Upper Reach     ,10.4    ,9.9     ,Gate 1          ,"
        "Pond            ,PS 1            ,Upstream Q      \r\n"
    )
    assert fields == {
        "river_reach_name": "Fall River",
        "river": "Fall River",
        "reach": "Upper Reach",
        "river_station": "10.4",
        "downstream_river_station": "9.9",
        "structure_name": "Gate 1",
        "storage_area_name": "Pond",
        "pump_station_name": "PS 1",
        "area_2d": "Pond",
        "bc_line_name": "Upstream Q",
    }


def test_short_location_and_nul_padding_are_blank():
    fields = RasPrj._parse_boundary_location_fields(
        "                ,                ,        ,\x00\x00\x00\x00\x00\x00\x00\x00,"
        "                ,STO DS"
    )
    assert fields["river"] == fields["reach"] == fields["river_station"] == ""
    assert fields["downstream_river_station"] == ""
    assert fields["storage_area_name"] == "STO DS"
    assert fields["pump_station_name"] == fields["bc_line_name"] == ""


def test_1d_junction_project_columns(tmp_path):
    frame = _boundaries("JunctionHydraulics", tmp_path, "b911_1d")
    assert _rows(frame, "01") == [
        ("Fall River", "Upper Reach", "10.4", "Flow Hydrograph"),
        ("Fall River", "Lower Reach", "9.3", "Normal Depth"),
        ("Butte Cr.", "Butte Cr.", "0.4", "Flow Hydrograph"),
    ]
    assert (frame["river_reach_name"] == frame["river"]).all()
    for column in ("storage_area_name", "pump_station_name", "area_2d", "bc_line_name"):
        assert (frame[column] == "").all(), column


def test_downstream_station_and_storage_area(tmp_path):
    frame = _boundaries("Dam Breaching", tmp_path, "b911_sa")
    u02 = frame[frame["unsteady_number"] == "02"]
    pairs = set(zip(u02["river_station"], u02["downstream_river_station"]))
    assert {("136948", "82303"), ("80720", "67130"), ("66041", "1")} <= pairs

    sa = frame[(frame["unsteady_number"] == "04") & (frame["storage_area_name"] != "")]
    assert len(sa) == 1
    row = sa.iloc[0]
    assert row["storage_area_name"] == "Sayers Res"
    assert row["river"] == row["reach"] == row["river_station"] == ""


def test_2d_area_and_bc_line_columns(tmp_path):
    frame = _boundaries("Chippewa_2D", tmp_path, "b911_2d")
    u04 = frame[frame["unsteady_number"] == "04"]
    assert list(zip(u04["area_2d"], u04["bc_line_name"])) == [
        ("Chippewa", "Chippewa"),
        ("Chippewa", "Lake Pepin"),
        ("Chippewa", "LD4"),
        ("Perimeter 1", "Upstream"),
        ("Perimeter 1", "Downstream"),
    ]
    assert (u04["storage_area_name"] == u04["area_2d"]).all()
    assert (u04[["river", "reach", "river_station"]] == "").all().all()


def test_structure_and_pump_station_columns(tmp_path):
    gates = _boundaries("Example 21 - Overflow Gates", tmp_path, "b911_gate")
    gate_rows = gates[gates["structure_name"] != ""]
    assert list(gate_rows["structure_name"]) == ["SA1toSA2"]
    gate = gate_rows.iloc[0]
    assert gate["unsteady_number"] == "04"
    assert gate["river"] == gate["river_station"] == gate["storage_area_name"] == ""

    pumps = _boundaries("Pumping Station with Rules", tmp_path, "b911_pump")
    assert "PUMP STA #1" in set(pumps["pump_station_name"])
    pump = pumps[pumps["pump_station_name"] == "PUMP STA #1"].iloc[0]
    assert pump["river_station"] == pump["storage_area_name"] == ""


def test_schema_declares_location_columns_in_parser_order():
    from ras_commander.schemas import DATAFRAME_SCHEMAS, SCHEMA_VERSION

    declared = [c["name"] for c in DATAFRAME_SCHEMAS["boundaries_df"]["columns"]]
    assert declared[2 : 2 + len(LOCATION_COLUMNS)] == LOCATION_COLUMNS
    assert SCHEMA_VERSION == "1.37"
    parsed = RasPrj._parse_boundary_location_fields(",,,,,,,")
    assert list(parsed) == LOCATION_COLUMNS
