"""Regression tests for GeomPump plain-text pump station reading and authoring.

Uses real HEC-RAS example geometry files extracted via RasExamples
(``Pumping Station`` / ``Pumps.g01`` and ``Davis`` / ``DavisStormSystem.g02``)
to verify parsing, standalone 1D-XS-to-2D and 2D-to-2D authoring with 16-char
fixed-width GIS centerlines, and byte-identical add/remove round trips.
"""

from pathlib import Path

import pytest

import ras_commander
from ras_commander import GeomPump, RasExamples
from ras_commander.geom import GeomPump as SubpkgGeomPump


def _extract_example(project_name: str, ras_version: str, output_path: Path) -> Path:
    """Extract a RasExamples project for a specific version without leaking global state."""
    previous_zip = RasExamples._zip_file_path
    previous_folders = RasExamples._folder_df
    try:
        RasExamples.get_example_projects(ras_version)
        return RasExamples.extract_project(project_name, output_path=output_path)
    finally:
        RasExamples._zip_file_path = previous_zip
        RasExamples._folder_df = previous_folders


def _assert_pairs_close(actual, expected):
    assert len(actual) == len(expected)
    for got, want in zip(actual, expected):
        assert got[0] == pytest.approx(want[0])
        assert got[1] == pytest.approx(want[1])


def test_geom_pump_public_exports():
    assert GeomPump is SubpkgGeomPump
    assert "GeomPump" in ras_commander.__all__
    assert "GeomPump" in ras_commander.geom.__all__


def test_pumps_g01_read_add_reread_remove_byte_identical(tmp_path):
    """Read Pumps.g01, add an XS-to-2D pump with 16-char centerline, re-read, and remove byte-identically."""
    project_path = _extract_example("Pumping Station", "6.6", tmp_path / "pumps_66")
    geom_file = project_path / "Pumps.g01"
    assert geom_file.exists()
    original_bytes = geom_file.read_bytes()

    # 1. Read existing station from Pumps.g01
    existing = GeomPump.get_pump_stations(geom_file)
    assert len(existing) == 1
    row = existing.iloc[0]
    assert row["Name"] == "Pumps"
    assert row["FromArea"] == "Bayou"
    assert row["ToRiver"] == "Beaver Creek"
    assert row["ToReach"] == "Kentwood"
    assert row["ToRS"] == "5.39"
    assert row["ReferenceArea"] == "Bayou"
    assert row["TWMin"] == pytest.approx(220.0)
    assert row["NumGroups"] == 1
    assert row["NumPumps"] == 3
    grp0 = row["Groups"][0]
    assert grp0["name"] == "Group #1"
    assert [p["name"] for p in grp0["pumps"]] == ["Pump #1", "Pump#2", "Pump#3"]
    assert grp0["pumps"][0]["centerline"] == []
    assert grp0["hq_curve"] == [
        (0.0, 300.0),
        (10.0, 270.0),
        (15.0, 240.0),
        (18.0, 180.0),
        (20.0, 90.0),
        (21.0, 0.0),
    ]

    # 2. Add a standalone 1D-XS-to-2D pump station with a 16-char fixed-width centerline
    centerline = [(648224.43125, 4551425.84375), (648250.0, 4551460.25)]
    hq_curve = [(0.0, 120.0), (5.0, 95.0), (12.0, 0.0)]
    backup = GeomPump.add_pump_station(
        geom_file,
        name="XS2D Pump",
        from_location={"river": "Beaver Creek", "reach": "Kentwood", "rs": "5.39"},
        to_location={"area": "Bayou"},
        groups=[
            {
                "name": "Grp 1D2D",
                "inlet_width": 8.0,
                "outlet_width": 8.0,
                "width": 8.0,
                "pumps": [
                    {
                        "name": "Unit 1",
                        "on_elev": 208.5,
                        "off_elev": 206.0,
                        "centerline": centerline,
                    }
                ],
                "hq_curve": hq_curve,
            }
        ],
        tw_min=215.5,
        create_backup=True,
    )
    assert backup is not None and backup.exists()
    assert backup.read_bytes() == original_bytes

    # Verify exact 16-character fixed-width XY line in plain-text .g01
    lines = geom_file.read_bytes().decode("latin-1").splitlines()
    cl_idx = lines.index("Pump Station Group Pump Centerline= 2 ")
    cl_line = lines[cl_idx + 1]
    assert len(cl_line) == 64  # 2 (X, Y) pairs * 2 coords * 16 chars
    assert cl_line[0:16].strip() == "648224.43125000"
    assert cl_line[16:32].strip() == "4551425.84375000"
    assert cl_line[32:48].strip() == "648250.00000000"
    assert cl_line[48:64].strip() == "4551460.25000000"

    # 3. Re-read and verify both stations
    after_add = GeomPump.get_pump_stations(geom_file)
    assert list(after_add["Name"]) == ["Pumps", "XS2D Pump"]
    added = after_add.iloc[1]
    assert added["FromRiver"] == "Beaver Creek"
    assert added["FromReach"] == "Kentwood"
    assert added["FromRS"] == "5.39"
    assert added["ToArea"] == "Bayou"
    assert added["TWMin"] == pytest.approx(215.5)
    assert added["NumGroups"] == 1
    assert added["NumPumps"] == 1
    added_grp = added["Groups"][0]
    assert added_grp["name"] == "Grp 1D2D"
    assert added_grp["width"] == pytest.approx(8.0)
    assert added_grp["pumps"][0]["name"] == "Unit 1"
    assert added_grp["pumps"][0]["on_elev"] == pytest.approx(208.5)
    assert added_grp["pumps"][0]["off_elev"] == pytest.approx(206.0)
    _assert_pairs_close(added_grp["pumps"][0]["centerline"], centerline)
    _assert_pairs_close(added_grp["hq_curve"], hq_curve)

    # 4. Remove the added station and assert byte-identical restoration
    rem_backup = GeomPump.remove_pump_station(geom_file, "XS2D Pump", create_backup=False)
    assert rem_backup is None
    assert geom_file.read_bytes() == original_bytes


def test_davis_g02_read_add_2d_to_2d_reread_remove_byte_identical(tmp_path):
    """Read DavisStormSystem.g02 (with 16-char centerline), add a 2D-to-2D station, re-read, and remove byte-identically."""
    project_path = _extract_example("Davis", "7.0", tmp_path / "davis_70")
    geom_file = project_path / "DavisStormSystem.g02"
    assert geom_file.exists()
    original_bytes = geom_file.read_bytes()

    # 1. Read existing station from DavisStormSystem.g02 (packed 16-char centerline with no inter-column spaces)
    existing = GeomPump.get_pump_stations(geom_file)
    assert len(existing) == 1
    row = existing.iloc[0]
    assert row["Name"] == "Pump Station #1"
    assert row["FromPipeNode"] == "Davis [O13-SDS03]"
    assert row["ToArea"] == "DS Channel"
    assert row["NumGroups"] == 1
    assert row["NumPumps"] == 1
    grp0 = row["Groups"][0]
    assert grp0["name"] == "Pump Station #1"
    assert grp0["inlet_width"] == pytest.approx(5.0)
    assert grp0["width"] == pytest.approx(5.0)
    assert grp0["pumps"][0]["name"] == "Pump Station 1 -"
    assert grp0["pumps"][0]["on_elev"] == pytest.approx(26.6)
    assert grp0["pumps"][0]["off_elev"] == pytest.approx(25.0)
    _assert_pairs_close(
        grp0["pumps"][0]["centerline"],
        [(6635025.76221785, 1966042.13426382), (6635056.1111278, 1966267.22201266)],
    )
    assert grp0["hq_curve"] == [
        (2.0, 70.0),
        (4.0, 60.0),
        (6.0, 55.0),
        (8.0, 50.0),
        (14.0, 40.0),
        (16.0, 25.0),
    ]

    # 2. Add a standalone 2D-to-2D station with a 3-vertex centerline (spans 2 fixed-width lines)
    centerline_3pt = [
        (6635025.76221785, 1966042.13426382),
        (6635040.5, 1966150.25),
        (6635056.1111278, 1966267.22201266),
    ]
    hq_6pt = [(0.0, 80.0), (2.0, 72.0), (4.0, 64.0), (6.0, 52.0), (10.0, 30.0), (14.0, 0.0)]
    GeomPump.add_pump_station(
        geom_file,
        name="2D Transfer",
        from_location={"area": "DS Channel"},
        to_location={"area": "DS Channel"},
        groups=[
            {
                "name": "Grp 2D",
                "width": 10.0,
                "pumps": [
                    {
                        "name": "P2D-1",
                        "on_elev": 27.0,
                        "off_elev": 24.5,
                        "centerline": centerline_3pt,
                    }
                ],
                "hq_curve": hq_6pt,
            }
        ],
        create_backup=False,
    )

    lines = geom_file.read_bytes().decode("latin-1").splitlines()
    cl_idx = lines.index("Pump Station Group Pump Centerline= 3 ")
    assert len(lines[cl_idx + 1]) == 64  # First 2 (X, Y) pairs = 4 * 16 chars
    assert len(lines[cl_idx + 2]) == 32  # Third (X, Y) pair = 2 * 16 chars

    # 3. Re-read and verify
    after_add = GeomPump.get_pump_stations(geom_file)
    assert list(after_add["Name"]) == ["Pump Station #1", "2D Transfer"]
    added = after_add.iloc[1]
    assert added["FromArea"] == "DS Channel"
    assert added["ToArea"] == "DS Channel"
    assert added["X"] == pytest.approx(centerline_3pt[0][0])
    assert added["Y"] == pytest.approx(centerline_3pt[0][1])
    _assert_pairs_close(added["Groups"][0]["pumps"][0]["centerline"], centerline_3pt)
    _assert_pairs_close(added["Groups"][0]["hq_curve"], hq_6pt)

    # 4. Remove and assert byte-identical restoration
    GeomPump.remove_pump_station(geom_file, "2D Transfer", create_backup=False)
    assert geom_file.read_bytes() == original_bytes


def test_geom_pump_validation_and_empty_file_guards(tmp_path):
    """Validate error guards and adding/removing on a pump-free geometry."""
    geom_file = tmp_path / "empty.g01"
    original = (
        "Geom Title=Pump Free\r\n"
        "Program Version=7.02\r\n"
        "\r\n"
        "LCMann Time=Dec/30/1899 00:00:00\r\n"
        "Chan Stop Cuts=-1 \r\n"
    ).encode("latin-1")
    geom_file.write_bytes(original)

    empty_df = GeomPump.get_pump_stations(geom_file)
    assert empty_df.empty
    assert "Name" in empty_df.columns and "Groups" in empty_df.columns

    valid_groups = [
        {
            "name": "G1",
            "width": 5.0,
            "pumps": [
                {
                    "name": "P1",
                    "on_elev": 10.0,
                    "off_elev": 8.0,
                    "centerline": [(100.0, 200.0), (110.0, 200.0)],
                }
            ],
            "hq_curve": [(0.0, 20.0), (10.0, 0.0)],
        }
    ]

    # Add to pump-free file inserts before LCMann Time=
    GeomPump.add_pump_station(
        geom_file,
        name="Solo",
        from_location={"area": "Area A"},
        to_location={"area": "Area B"},
        groups=valid_groups,
        create_backup=False,
    )
    text = geom_file.read_bytes().decode("latin-1")
    assert text.index("Pump Station=Solo") < text.index("LCMann Time=")

    # Duplicate name refused (case-insensitive)
    with pytest.raises(ValueError, match="already exists"):
        GeomPump.add_pump_station(
            geom_file,
            name="solo",
            from_location={"area": "Area A"},
            to_location={"area": "Area B"},
            groups=valid_groups,
            create_backup=False,
        )

    # Missing name on remove raises KeyError
    with pytest.raises(KeyError, match="not found"):
        GeomPump.remove_pump_station(geom_file, "NonExistent", create_backup=False)

    # Name > 16 chars refused
    with pytest.raises(ValueError, match="16-character"):
        GeomPump.add_pump_station(
            geom_file,
            name="A" * 17,
            from_location={"area": "Area A"},
            to_location={"area": "Area B"},
            groups=valid_groups,
            create_backup=False,
        )

    # 1-point centerline refused
    with pytest.raises(ValueError, match="at least 2"):
        GeomPump.add_pump_station(
            geom_file,
            name="BadCL",
            from_location={"area": "Area A"},
            to_location={"area": "Area B"},
            groups=[
                {
                    "name": "G1",
                    "pumps": [
                        {
                            "name": "P1",
                            "on_elev": 10.0,
                            "off_elev": 8.0,
                            "centerline": [(100.0, 200.0)],
                        }
                    ],
                    "hq_curve": [(0.0, 20.0), (10.0, 0.0)],
                }
            ],
            create_backup=False,
        )

    # Remove restores original pump-free file byte-for-byte
    GeomPump.remove_pump_station(geom_file, "Solo", create_backup=False)
    assert geom_file.read_bytes() == original
