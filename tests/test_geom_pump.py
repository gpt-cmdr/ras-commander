"""Regression tests for GeomPump plain-text pump station reading and authoring.

Uses real HEC-RAS example geometry files extracted via RasExamples
(``Pumping Station`` / ``Pumps.g01`` and ``Davis`` / ``DavisStormSystem.g02``)
to verify parsing, standalone 1D-XS-to-2D and 2D-to-2D authoring with 16-char
fixed-width GIS centerlines, and byte-identical add/remove round trips.
"""

import importlib
from pathlib import Path

import pytest

import ras_commander
from ras_commander import GeomPump, RasExamples
from ras_commander.geom import GeomPump as SubpkgGeomPump


def _extract_example(project_name: str, ras_version: str, output_path: Path) -> Path:
    """Extract a RasExamples project for a specific version without leaking global state.

    Skips cleanly when the official example archive is neither cached nor
    downloadable (offline machine, blocked network, missing ``requests``).
    """
    previous_zip = RasExamples._zip_file_path
    previous_folders = RasExamples._folder_df
    try:
        try:
            RasExamples.get_example_projects(ras_version)
            return RasExamples.extract_project(project_name, output_path=output_path)
        except Exception as exc:  # pragma: no cover - offline/no cache
            pytest.skip(
                f"HEC-RAS {ras_version} example project {project_name!r} "
                f"unavailable: {exc}"
            )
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
    if not geom_file.exists():
        pytest.skip(f"Pumps.g01 missing from extracted example: {project_path}")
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
    if not geom_file.exists():
        pytest.skip(f"DavisStormSystem.g02 missing from extracted example: {project_path}")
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


# ---------------------------------------------------------------------------
# Review-hardening regression tests (synthetic text fixtures exercise malformed
# or unusual geometry that the shipped examples do not contain).
# ---------------------------------------------------------------------------

_PUMP_MODULE = "ras_commander.geom.GeomPump"

_BASE_GEOM = (
    "Geom Title=Pump Free\r\n"
    "Program Version=7.02\r\n"
    "\r\n"
    "Chan Stop Cuts=-1 \r\n"
).encode("latin-1")


def _groups(
    centerline=((100.0, 200.0), (110.0, 200.0)),
    hq=((0.0, 20.0), (5.0, 10.0), (10.0, 0.0)),
):
    return [
        {
            "name": "G1",
            "width": 5.0,
            "pumps": [
                {
                    "name": "P1",
                    "on_elev": 10.0,
                    "off_elev": 8.0,
                    "centerline": list(centerline),
                }
            ],
            "hq_curve": list(hq),
        }
    ]


def _add(geom_file, name, groups=None, **kwargs):
    kwargs.setdefault("create_backup", False)
    return GeomPump.add_pump_station(
        geom_file,
        name=name,
        from_location=kwargs.pop("from_location", {"area": "Area A"}),
        to_location=kwargs.pop("to_location", {"area": "Area B"}),
        groups=groups if groups is not None else _groups(),
        **kwargs,
    )


def test_unencodable_name_raises_before_the_file_is_opened(tmp_path):
    """A name outside the geometry's encoding must fail with the file untouched."""
    geom_file = tmp_path / "legacy.g01"
    # Lone 0xE9 is invalid UTF-8, so the file is read as legacy CP1252.
    original = b"Geom Title=Caf\xe9 Model\r\nProgram Version=7.02\r\n"
    geom_file.write_bytes(original)

    with pytest.raises(ValueError, match="cannot be encoded"):
        _add(geom_file, "泵站", create_backup=True)

    assert geom_file.read_bytes() == original
    assert not list(tmp_path.glob("*.bak*"))


def test_edits_publish_through_replace_ras_bytes(tmp_path, monkeypatch):
    """The CRLF payload is staged and published atomically, never via a 'w' open."""
    geom_file = tmp_path / "atomic.g01"
    geom_file.write_bytes(_BASE_GEOM)
    module = importlib.import_module(_PUMP_MODULE)
    published = []
    real_replace = module._replace_ras_bytes

    def recording_replace(path, data):
        published.append(bytes(data))
        return real_replace(path, data)

    monkeypatch.setattr(module, "_replace_ras_bytes", recording_replace)
    _add(geom_file, "Solo")
    assert len(published) == 1
    assert published[0] == geom_file.read_bytes()
    assert b"\n" not in published[0].replace(b"\r\n", b"")

    GeomPump.remove_pump_station(geom_file, "Solo", create_backup=False)
    assert len(published) == 2
    assert geom_file.read_bytes() == _BASE_GEOM


def test_failed_publish_leaves_geometry_unchanged(tmp_path, monkeypatch):
    geom_file = tmp_path / "failed.g01"
    geom_file.write_bytes(_BASE_GEOM)
    module = importlib.import_module(_PUMP_MODULE)

    def failing_replace(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(module, "_replace_ras_bytes", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        _add(geom_file, "Solo")
    assert geom_file.read_bytes() == _BASE_GEOM


def test_utf8_geometry_uses_utf8_for_lookup_and_serialization(tmp_path):
    geom_file = tmp_path / "utf8.g01"
    original = (
        "Geom Title=Café Model\r\n"
        "Storage Area=Café           ,100,200\r\n"
        "Chan Stop Cuts=-1 \r\n"
    ).encode("utf-8")
    geom_file.write_bytes(original)

    _add(
        geom_file,
        "Pümp",
        from_location={"area": "Café"},
        to_location={"area": "Area B"},
    )
    data = geom_file.read_bytes()
    assert b",Caf\xc3\xa9" in data  # area field, same bytes as the area record
    assert b"\xe9" not in data.replace("é".encode("utf-8"), b"")

    stations = GeomPump.get_pump_stations(geom_file)
    assert list(stations["Name"]) == ["Pümp"]
    assert stations.iloc[0]["FromArea"] == "Café"

    GeomPump.remove_pump_station(geom_file, "Pümp", create_backup=False)
    assert geom_file.read_bytes() == original


def test_legacy_cp1252_geometry_round_trips_and_validates_encoded_width(tmp_path):
    geom_file = tmp_path / "cp1252.g01"
    original = b"Geom Title=Caf\xe9 Model\r\nChan Stop Cuts=-1 \r\n"
    geom_file.write_bytes(original)

    _add(geom_file, "Café Pump", from_location={"area": "Café"})
    data = geom_file.read_bytes()
    assert b"Pump Station=Caf\xe9 Pump" in data
    assert b",Caf\xe9" in data
    assert list(GeomPump.get_pump_stations(geom_file)["Name"]) == ["Café Pump"]
    GeomPump.remove_pump_station(geom_file, "Café Pump", create_backup=False)
    assert geom_file.read_bytes() == original

    # Nine accented characters are nine bytes in CP1252, so they fit 16 ...
    _add(geom_file, "é" * 9)
    GeomPump.remove_pump_station(geom_file, "é" * 9, create_backup=False)
    assert geom_file.read_bytes() == original

    # ... but eighteen bytes in UTF-8, so the same name must be refused there.
    utf8_file = tmp_path / "utf8_width.g01"
    utf8_original = "Geom Title=Café\r\n".encode("utf-8")
    utf8_file.write_bytes(utf8_original)
    with pytest.raises(ValueError, match="16-character"):
        _add(utf8_file, "é" * 9)
    assert utf8_file.read_bytes() == utf8_original


def test_short_hq_table_does_not_consume_the_next_station_header(tmp_path):
    geom_file = tmp_path / "tables.g01"
    geom_file.write_bytes(_BASE_GEOM)
    five_pairs = [(float(i), float(50 - 10 * i)) for i in range(5)]
    _add(geom_file, "A", groups=_groups(hq=five_pairs))
    _add(geom_file, "B")
    text = geom_file.read_bytes().decode("latin-1")
    # Station A now declares 6 pairs (2 rows) but holds one full row; drop the
    # blank separator so the next record is B's header.
    text = text.replace("Pump Station Group HQ= 5 ", "Pump Station Group HQ= 6 ", 1)
    text = text.replace("\r\n\r\nPump Station=B", "\r\nPump Station=B", 1)
    corrupted = text.encode("latin-1")
    geom_file.write_bytes(corrupted)

    with pytest.raises(ValueError, match="not table data"):
        GeomPump.get_pump_stations(geom_file)
    with pytest.raises(ValueError, match="not table data"):
        GeomPump.remove_pump_station(geom_file, "B", create_backup=False)
    with pytest.raises(ValueError, match="not table data"):
        _add(geom_file, "C")
    assert geom_file.read_bytes() == corrupted


def test_short_centerline_table_is_rejected_before_editing(tmp_path):
    geom_file = tmp_path / "short_cl.g01"
    geom_file.write_bytes(_BASE_GEOM)
    four_pairs = [(1.0, 2.0), (3.0, 4.0), (5.0, 6.0), (7.0, 8.0)]
    _add(geom_file, "A", groups=_groups(centerline=four_pairs))
    text = geom_file.read_bytes().decode("latin-1")
    # 4 pairs = 2 full rows; declare 6 pairs = 3 rows, so the third row is the
    # HQ header.
    text = text.replace(
        "Pump Station Group Pump Centerline= 4 ",
        "Pump Station Group Pump Centerline= 6 ",
    )
    corrupted = text.encode("latin-1")
    geom_file.write_bytes(corrupted)
    with pytest.raises(ValueError, match="not table data"):
        GeomPump.remove_pump_station(geom_file, "A", create_backup=False)
    assert geom_file.read_bytes() == corrupted


def test_extra_values_in_declared_tables_are_rejected(tmp_path):
    geom_file = tmp_path / "extra.g01"
    geom_file.write_bytes(_BASE_GEOM)
    _add(geom_file, "A")
    good = geom_file.read_bytes()
    text = good.decode("latin-1")

    # HQ header declares 2 pairs but the row holds 3.
    hq_extra = text.replace("Pump Station Group HQ= 3 ", "Pump Station Group HQ= 2 ")
    geom_file.write_bytes(hq_extra.encode("latin-1"))
    with pytest.raises(ValueError, match="expected 4"):
        GeomPump.get_pump_stations(geom_file)

    # Centerline header declares 1 pair but the row holds 2.
    cl_extra = text.replace(
        "Pump Station Group Pump Centerline= 2 ",
        "Pump Station Group Pump Centerline= 1 ",
    )
    geom_file.write_bytes(cl_extra.encode("latin-1"))
    with pytest.raises(ValueError, match="expected 2"):
        GeomPump.get_pump_stations(geom_file)

    # Correctly sized rows still parse.
    geom_file.write_bytes(good)
    curve = GeomPump.get_pump_stations(geom_file).iloc[0]["Groups"][0]["hq_curve"]
    assert curve[2] == (10.0, 0.0)


def test_description_blocks_are_ignored_by_both_scans(tmp_path):
    geom_file = tmp_path / "described.g01"
    original = (
        "Geom Title=Described\r\n"
        "BEGIN DESCRIPTION:\r\n"
        "Pump Station=Example,1,2\r\n"
        "Chan Stop Cuts=-1\r\n"
        "END DESCRIPTION:\r\n"
        "Program Version=7.02\r\n"
    ).encode("latin-1")
    geom_file.write_bytes(original)

    assert GeomPump.get_pump_stations(geom_file).empty
    with pytest.raises(KeyError):
        GeomPump.remove_pump_station(geom_file, "Example", create_backup=False)

    _add(geom_file, "Solo")
    text = geom_file.read_bytes().decode("latin-1")
    # The trailer key inside the description must not move the insertion point.
    assert text.index("Pump Station=Solo") > text.index("END DESCRIPTION:")
    assert list(GeomPump.get_pump_stations(geom_file)["Name"]) == ["Solo"]

    GeomPump.remove_pump_station(geom_file, "Solo", create_backup=False)
    assert geom_file.read_bytes() == original


def test_missing_final_newline_state_is_preserved(tmp_path):
    geom_file = tmp_path / "no_eol.g01"
    original = b"Geom Title=No Trailer\r\nProgram Version=7.02"
    geom_file.write_bytes(original)

    _add(geom_file, "Solo")
    data = geom_file.read_bytes()
    assert not data.endswith((b"\r", b"\n"))
    assert list(GeomPump.get_pump_stations(geom_file)["Name"]) == ["Solo"]

    GeomPump.remove_pump_station(geom_file, "Solo", create_backup=False)
    assert geom_file.read_bytes() == original


@pytest.mark.parametrize("which", ["from_location", "to_location"])
def test_none_required_endpoint_is_rejected(tmp_path, which):
    geom_file = tmp_path / "none_endpoint.g01"
    geom_file.write_bytes(_BASE_GEOM)
    with pytest.raises(ValueError, match="requires"):
        _add(geom_file, "Solo", **{which: None})
    assert geom_file.read_bytes() == _BASE_GEOM

    # reference=None is still the supported blank record.
    _add(geom_file, "Solo", reference=None)
    assert "Pump Station Reference=" in geom_file.read_bytes().decode("latin-1")


def test_empty_centerline_is_treated_as_absent(tmp_path):
    geom_file = tmp_path / "empty_cl.g01"
    geom_file.write_bytes(_BASE_GEOM)
    _add(geom_file, "NoCL", groups=_groups(centerline=[]))
    text = geom_file.read_bytes().decode("latin-1")
    assert "Pump Station Group Pump Centerline=" not in text
    row = GeomPump.get_pump_stations(geom_file).iloc[0]
    assert row["Groups"][0]["pumps"][0]["centerline"] == []

    # Groups returned by the reader can be passed straight back to the writer.
    _add(geom_file, "Copy", groups=row["Groups"])
    copy = GeomPump.get_pump_stations(geom_file).iloc[1]
    assert copy["Groups"][0]["pumps"][0]["centerline"] == []
    assert copy["Groups"][0]["hq_curve"] == row["Groups"][0]["hq_curve"]


def test_pumps_g01_groups_round_trip_into_add_pump_station(tmp_path):
    """Real Pumps.g01 reports centerline=[]; those groups must be reusable."""
    project_path = _extract_example("Pumping Station", "6.6", tmp_path / "pumps_copy")
    geom_file = project_path / "Pumps.g01"
    if not geom_file.exists():
        pytest.skip(f"Pumps.g01 missing from extracted example: {project_path}")
    original = geom_file.read_bytes()
    row = GeomPump.get_pump_stations(geom_file).iloc[0]

    def location(prefix):
        return {
            "river": row[f"{prefix}River"],
            "reach": row[f"{prefix}Reach"],
            "rs": row[f"{prefix}RS"],
            "area": row[f"{prefix}Area"],
            "pipe_node": row[f"{prefix}PipeNode"],
        }

    GeomPump.add_pump_station(
        geom_file,
        "Pumps Copy",
        location("From"),
        location("To"),
        row["Groups"],
        tw_min=row["TWMin"],
        create_backup=False,
    )
    copy = GeomPump.get_pump_stations(geom_file).iloc[1]
    assert copy["NumPumps"] == row["NumPumps"]
    assert copy["Groups"][0]["hq_curve"] == row["Groups"][0]["hq_curve"]
    GeomPump.remove_pump_station(geom_file, "Pumps Copy", create_backup=False)
    assert geom_file.read_bytes() == original
