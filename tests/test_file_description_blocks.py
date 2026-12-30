"""File-level description blocks in geometry and unsteady flow files.

HEC-RAS marks a geometry file's own description ``BEGIN GEOM DESCRIPTION:``
and an unsteady flow file's ``BEGIN FILE DESCRIPTION:``. A plain
``BEGIN DESCRIPTION:`` block in a geometry file belongs to a cross section or
structure. Earlier releases read and wrote the first plain block in the file,
so ``RasGeo.clone_geom(description=...)`` and
``RasPlan.update_geom_description`` overwrote the first cross section's
description, and ``RasUnsteady.update_unsteady_description`` added a second,
non-native block to unsteady files.
"""

from pathlib import Path

import pytest
from ras_commander import RasPlan, RasUnsteady
from ras_commander.RasUtils import RasUtils

XS_NOTE = "This is known levee system"

GEOM_WITH_DESC = (
    "Geom Title=Existing\n"
    "Program Version=6.00\n"
    "Viewing Rectangle= 0 , 100 , 200 , 0 \n"
    "\n"
    "BEGIN GEOM DESCRIPTION:\n"
    "Existing condition\n"
    "1. Effective model as base.\n"
    "END GEOM DESCRIPTION:\n"
    "River Reach=Creek           ,Reach 1         \n"
    "Reach XY= 2 \n"
    "       0     100     200       0\n"
    "\n"
    "Type RM Length L Ch R = 1 ,1000    ,100,100,100\n"
    "BEGIN DESCRIPTION:\n"
    f"Cross Section 1000\n{XS_NOTE}\n"
    "END DESCRIPTION:\n"
    "Node Last Edited Time=Jan/01/2024 00:00:00\n"
    "\n"
    "Type RM Length L Ch R = 1 ,900     ,0,0,0\n"
    "BEGIN DESCRIPTION:\n"
    "Cross Section 900\n"
    "END DESCRIPTION:\n"
)

GEOM_NO_DESC = GEOM_WITH_DESC.replace(
    "BEGIN GEOM DESCRIPTION:\nExisting condition\n1. Effective model as base.\n"
    "END GEOM DESCRIPTION:\n",
    "",
)

UNSTEADY_WITH_DESC = (
    "Flow Title=Existing_2-Yr\n"
    "Program Version=6.60\n"
    "BEGIN FILE DESCRIPTION:\n"
    "Existing 2-Year\n"
    "END FILE DESCRIPTION:\n"
    "Use Restart= 0 \n"
    "Boundary Location=Creek           ,Reach 1         ,1000    \n"
)

UNSTEADY_NO_DESC = (
    "Flow Title=Existing_2-Yr\n"
    "Program Version=6.60\n"
    "Use Restart= 0 \n"
    "Boundary Location=Creek           ,Reach 1         ,1000    \n"
)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _xs_descriptions(text: str) -> list:
    """Plain BEGIN DESCRIPTION blocks (cross sections) in file order."""
    blocks, current = [], None
    for line in text.splitlines():
        if line == "BEGIN DESCRIPTION:":
            current = []
        elif line == "END DESCRIPTION:":
            blocks.append("\n".join(current))
            current = None
        elif current is not None:
            current.append(line)
    return blocks


def test_geometry_description_reads_geom_block(tmp_path):
    g = _write(tmp_path / "m.g01", GEOM_WITH_DESC)
    assert RasPlan.read_geom_description(g) == (
        "Existing condition\n1. Effective model as base."
    )


def test_geometry_without_description_does_not_return_cross_section_text(tmp_path):
    g = _write(tmp_path / "m.g01", GEOM_NO_DESC)
    assert RasPlan.read_geom_description(g) == ""


def test_geometry_update_replaces_geom_block_and_keeps_cross_sections(tmp_path):
    g = _write(tmp_path / "m.g01", GEOM_WITH_DESC)
    before_xs = _xs_descriptions(GEOM_WITH_DESC)

    assert RasPlan.update_geom_description(g, "New note") is True

    text = g.read_text(encoding="utf-8")
    assert "BEGIN GEOM DESCRIPTION:\nNew note\nEND GEOM DESCRIPTION:\n" in text
    assert text.count("BEGIN GEOM DESCRIPTION:") == 1
    assert _xs_descriptions(text) == before_xs
    assert RasPlan.read_geom_description(g) == "New note"


def test_geometry_insert_goes_in_header_and_keeps_cross_sections(tmp_path):
    g = _write(tmp_path / "m.g01", GEOM_NO_DESC)
    before_xs = _xs_descriptions(GEOM_NO_DESC)

    assert RasPlan.update_geom_description(g, "Inserted note") is True

    text = g.read_text(encoding="utf-8")
    assert text.startswith(
        "Geom Title=Existing\n"
        "Program Version=6.00\n"
        "Viewing Rectangle= 0 , 100 , 200 , 0 \n"
        "\n"
        "BEGIN GEOM DESCRIPTION:\nInserted note\nEND GEOM DESCRIPTION:\n"
        "River Reach="
    )
    assert _xs_descriptions(text) == before_xs
    assert RasPlan.read_geom_description(g) == "Inserted note"


def test_geometry_legacy_plain_header_block_is_migrated(tmp_path):
    legacy = GEOM_NO_DESC.replace(
        "Viewing Rectangle= 0 , 100 , 200 , 0 \n",
        "Viewing Rectangle= 0 , 100 , 200 , 0 \n"
        "BEGIN DESCRIPTION:\nOld note\nEND DESCRIPTION:\n",
    )
    g = _write(tmp_path / "m.g01", legacy)
    assert RasPlan.read_geom_description(g) == "Old note"

    RasPlan.update_geom_description(g, "Migrated note")

    text = g.read_text(encoding="utf-8")
    assert "Old note" not in text
    assert "BEGIN GEOM DESCRIPTION:\nMigrated note\nEND GEOM DESCRIPTION:\n" in text
    assert _xs_descriptions(text) == _xs_descriptions(GEOM_NO_DESC)


def test_geometry_update_keeps_crlf_endings(tmp_path):
    g = tmp_path / "m.g01"
    g.write_bytes(GEOM_WITH_DESC.replace("\n", "\r\n").encode("utf-8"))

    RasPlan.update_geom_description(g, "CRLF note")

    data = g.read_bytes()
    expected = GEOM_WITH_DESC.replace(
        "Existing condition\n1. Effective model as base.\n", "CRLF note\n"
    ).replace("\n", "\r\n")
    assert data == expected.encode("utf-8")


def test_unsteady_description_reads_file_block(tmp_path):
    u = _write(tmp_path / "m.u01", UNSTEADY_WITH_DESC)
    assert RasUnsteady.read_unsteady_description(u) == "Existing 2-Year"


def test_unsteady_update_replaces_file_block(tmp_path):
    u = _write(tmp_path / "m.u01", UNSTEADY_WITH_DESC)

    assert RasUnsteady.update_unsteady_description(u, "Harvey in place") is True

    text = u.read_text(encoding="utf-8")
    assert text == UNSTEADY_WITH_DESC.replace("Existing 2-Year\n", "Harvey in place\n")


def test_unsteady_insert_after_program_version(tmp_path):
    u = _write(tmp_path / "m.u01", UNSTEADY_NO_DESC)

    RasUnsteady.update_unsteady_description(u, "New storm")

    assert u.read_text(encoding="utf-8") == (
        "Flow Title=Existing_2-Yr\n"
        "Program Version=6.60\n"
        "BEGIN FILE DESCRIPTION:\nNew storm\nEND FILE DESCRIPTION:\n"
        "Use Restart= 0 \n"
        "Boundary Location=Creek           ,Reach 1         ,1000    \n"
    )


def test_plan_files_keep_plain_description_marker(tmp_path):
    p = _write(
        tmp_path / "m.p01",
        "Plan Title=Run 1\nProgram Version=6.60\nShort Identifier=run1\n"
        "BEGIN DESCRIPTION:\nOld\nEND DESCRIPTION:\nGeom File=g01\n",
    )
    assert RasUtils._read_description_block(p) == "Old"

    RasUtils._write_description_block(p, "New", "Plan Title")

    assert p.read_text(encoding="utf-8") == (
        "Plan Title=Run 1\nProgram Version=6.60\nShort Identifier=run1\n"
        "BEGIN DESCRIPTION:\nNew\nEND DESCRIPTION:\nGeom File=g01\n"
    )


def test_description_marker_by_extension():
    assert RasUtils._description_marker("a.g01") == "GEOM DESCRIPTION"
    assert RasUtils._description_marker("a.G12") == "GEOM DESCRIPTION"
    assert RasUtils._description_marker("a.u03") == "FILE DESCRIPTION"
    assert RasUtils._description_marker("a.p01") == "DESCRIPTION"
    assert RasUtils._description_marker("a.g01.hdf") == "DESCRIPTION"


def test_clone_geom_description_does_not_touch_cross_sections(tmp_path):
    from ras_commander import RasGeo, RasPrj, init_ras_project

    (tmp_path / "m.prj").write_text(
        "Proj Title=m\nCurrent Plan=\nDefault Exp/Contr=0.3,0.1\n"
        "English Units\nGeom File=g01\n",
        encoding="utf-8",
    )
    _write(tmp_path / "m.g01", GEOM_WITH_DESC)
    ras = RasPrj()
    init_ras_project(tmp_path, "6.6", ras_object=ras)

    new_num = RasGeo.clone_geom(
        "01", new_title="Harvey ext", description="Copy for Harvey", ras_object=ras
    )

    new_file = tmp_path / f"m.g{new_num}"
    text = new_file.read_text(encoding="utf-8")
    assert RasPlan.read_geom_description(new_file) == "Copy for Harvey"
    assert _xs_descriptions(text) == _xs_descriptions(GEOM_WITH_DESC)
    assert (tmp_path / "m.g01").read_text(encoding="utf-8") == GEOM_WITH_DESC


# An unsteady file that an earlier release updated: the old writer did not
# recognise ``BEGIN FILE DESCRIPTION:`` and inserted a plain block after
# ``Program Version=``, leaving the original native block in place.
UNSTEADY_MIXED = (
    "Flow Title=Existing_2-Yr\n"
    "Program Version=6.60\n"
    "BEGIN DESCRIPTION:\n"
    "Updated by older release\n"
    "END DESCRIPTION:\n"
    "BEGIN FILE DESCRIPTION:\n"
    "Existing 2-Year\n"
    "END FILE DESCRIPTION:\n"
    "Use Restart= 0 \n"
    "Boundary Location=Creek           ,Reach 1         ,1000    \n"
)


def test_unsteady_mixed_blocks_read_returns_legacy_update(tmp_path):
    u = _write(tmp_path / "m.u01", UNSTEADY_MIXED)
    assert RasUnsteady.read_unsteady_description(u) == "Updated by older release"


def test_unsteady_mixed_blocks_write_leaves_single_native_block(tmp_path):
    u = _write(tmp_path / "m.u01", UNSTEADY_MIXED)

    assert RasUnsteady.update_unsteady_description(u, "Harvey in place") is True

    assert u.read_text(encoding="utf-8") == UNSTEADY_WITH_DESC.replace(
        "Existing 2-Year\n", "Harvey in place\n"
    )
    assert RasUnsteady.read_unsteady_description(u) == "Harvey in place"


def test_geometry_mixed_blocks_write_leaves_single_native_block(tmp_path):
    mixed = GEOM_WITH_DESC.replace(
        "Program Version=6.00\n",
        "Program Version=6.00\nBEGIN DESCRIPTION:\nOld legacy note\nEND DESCRIPTION:\n",
    )
    g = _write(tmp_path / "m.g01", mixed)
    assert RasPlan.read_geom_description(g) == "Old legacy note"

    RasPlan.update_geom_description(g, "Fresh note")

    text = g.read_text(encoding="utf-8")
    assert "Old legacy note" not in text
    assert text.count("BEGIN GEOM DESCRIPTION:") == 1
    assert "BEGIN GEOM DESCRIPTION:\nFresh note\nEND GEOM DESCRIPTION:\n" in text
    assert _xs_descriptions(text) == _xs_descriptions(GEOM_WITH_DESC)


def test_project_dataframes_read_file_level_descriptions(tmp_path):
    from ras_commander import RasPrj, init_ras_project

    (tmp_path / "m.prj").write_text(
        "Proj Title=m\nCurrent Plan=\nDefault Exp/Contr=0.3,0.1\n"
        "English Units\nGeom File=g01\nGeom File=g02\n"
        "Unsteady File=u01\nUnsteady File=u02\n",
        encoding="utf-8",
    )
    _write(tmp_path / "m.g01", GEOM_WITH_DESC)
    _write(tmp_path / "m.g02", GEOM_NO_DESC)
    _write(tmp_path / "m.u01", UNSTEADY_WITH_DESC)
    _write(tmp_path / "m.u02", UNSTEADY_MIXED)
    ras = RasPrj()
    init_ras_project(tmp_path, "6.6", ras_object=ras)

    geom = ras.geom_df.set_index("geom_number")["description"]
    assert geom["01"] == "Existing condition\n1. Effective model as base."
    # A geometry without a file description must not report a cross
    # section's description.
    assert geom["02"] is None

    unsteady = ras.unsteady_df.set_index("unsteady_number")["description"]
    assert unsteady["01"] == "Existing 2-Year"
    assert unsteady["02"] == "Updated by older release"


def test_native_marker_inside_cross_section_text_is_not_the_file_block(tmp_path):
    tricky = GEOM_NO_DESC.replace(
        f"Cross Section 1000\n{XS_NOTE}\n",
        "Cross Section 1000\nBEGIN GEOM DESCRIPTION:\nquoted\nEND GEOM DESCRIPTION:\n",
    )
    g = _write(tmp_path / "m.g01", tricky)
    assert RasPlan.read_geom_description(g) == ""

    RasPlan.update_geom_description(g, "File note")

    text = g.read_text(encoding="utf-8")
    assert RasPlan.read_geom_description(g) == "File note"
    assert _xs_descriptions(text) == _xs_descriptions(tricky)


def test_preprocess_records_skip_native_description_text():
    from ras_commander._preprocess_inputs import _file_records

    lines = [
        "Flow Title=Existing",
        "BEGIN FILE DESCRIPTION:",
        "Use Prior WS=1",
        "Prior WS Filename=old.hdf",
        "END FILE DESCRIPTION:",
        "BEGIN GEOM DESCRIPTION:",
        "Gridded DSS Filename=narrative.dss",
        "END GEOM DESCRIPTION:",
        "Use Prior WS=0",
    ]
    assert list(_file_records(lines)) == [
        ("flow title", "Existing"),
        ("use prior ws", "0"),
    ]


def test_a_flow_file_s_dss_references_follow_its_own_description(tmp_path):
    """HEC-RAS reads the settings in any block of a flow file but its own description and a boundary's."""
    from ras_commander._preprocess_inputs import _dss_references

    def boundary(name):
        return f"Boundary Location=Creek           ,Reach 1         ,1000    \nDSS File={name}\nUse DSS=True\n"

    def precipitation(name):
        return (
            "Precipitation Mode=Enable\nMet BC=Precipitation|Mode=Gridded\n"
            f"Met BC=Precipitation|Gridded Source=DSS\nMet BC=Precipitation|Gridded DSS Filename={name}\n"
        )

    flow = tmp_path / "M.u01"
    text = "BEGIN FILE DESCRIPTION:\nEND DESCRIPTION:\n" + precipitation("a.dss") + boundary("b.dss")
    flow.write_text(
        text + "END FILE DESCRIPTION:\nBEGIN DESCRIPTION:\n" + precipitation("c.dss") + "END DESCRIPTION:\n"
        + boundary("d.dss").replace("DSS File", "BEGIN DESCRIPTION:\nDSS File") + "END DESCRIPTION:\n"
        + "BEGIN BOUNDARY DESCRIPTION:\nDSS File=e.dss\nUse DSS=True\n" + precipitation("f.dss")
        + "END BOUNDARY DESCRIPTION:\n"
    )
    assert _dss_references(tmp_path / "M.prj", flow) == ["c.dss", "d.dss"]


# A vertical tab ends no line.
@pytest.mark.parametrize("begin", ["BEGIN DESCRIPTION:", "BEGIN FILE DESCRIPTION: ", "BEGIN FILE DESCRIPTION:\vnote"])
def test_the_check_before_preprocessing_reads_the_settings_in_another_block(tmp_path, begin):
    from ras_commander._preprocess_inputs import _missing_preprocess_inputs

    for name, text in {
        "M.prj": "", "M.g01": "", "M.p01": "Geom File=g01\nFlow File=u01\n",
        "M.u01": f"{begin}\nUse Prior WS=-1\nPrior WS Filename=M.p04.hdf\nEND DESCRIPTION:\n",
    }.items():
        (tmp_path / name).write_text(text)
    missing = _missing_preprocess_inputs(*(tmp_path / f"M.{kind}" for kind in ("prj", "p01", "g01", "u01")))
    assert missing == [f"Prior WS Filename={tmp_path / 'M.p04.hdf'}"]


def test_a_plan_file_knows_no_description_of_a_boundary(tmp_path):
    """Whether HEC-RAS does isn't known, so the check asks for the file rather than miss one."""
    from ras_commander._preprocess_inputs import _missing_preprocess_inputs

    for name, text in {
        "M.prj": "", "M.g01": "", "M.u01": "",
        "M.p01": "Geom File=g01\nBEGIN BOUNDARY DESCRIPTION:\nFlow File=u99\nEND BOUNDARY DESCRIPTION:\n",
    }.items():
        (tmp_path / name).write_text(text)
    missing = _missing_preprocess_inputs(*(tmp_path / f"M.{kind}" for kind in ("prj", "p01", "g01", "u01")))
    assert missing == [f"Flow File={tmp_path / 'M.u99'}"]
