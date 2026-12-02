"""
Regression tests for bridge hydraulic method selection APIs.

These tests cover exact BR Coef text changes, unsupported method combinations,
and parsing against a real HEC-RAS bridge example.
"""

import re
import sys
from pathlib import Path

import pytest


# Ensure we're using local source, not installed package
repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))


from ras_commander import RasExamples
from ras_commander.geom import GeomBridge


BRIDGE_FIXTURE_TEXT = """Geom Title=Bridge Methods Fixture
River Reach=Beaver Creek,Kentwood
Type RM Length L Ch R = 3 ,5.4     ,,,
Bridge Culvert--1,0,0,-1, 0 
Deck Dist Width WeirC Skew NumUp NumDn MinLoCord MaxHiCord MaxSubmerge Is_Ogee
30,40,2.6,0, 0, 0, , , 0.95, 0, 0,0,,
BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,
WSPro=,,,, 1 ,,,, 0 ,,,, 0 ,,,,-1 ,-1 ,-1 , 0 , 0 , 0 , 0 , 0 
BC Design=,, 0 ,, 0 ,,,,,,
Type RM Length L Ch R = 1 ,5.39    ,,,
"""


def _write_bridge_fixture(tmp_path: Path) -> Path:
    geom_file = tmp_path / "bridge_methods.g01"
    geom_file.write_text(BRIDGE_FIXTURE_TEXT, encoding="utf-8")
    return geom_file


def _get_geom_file(project_path: Path) -> Path:
    geom_files = sorted(
        path for path in project_path.iterdir()
        if path.is_file() and re.search(r"\.g\d\d$", path.name.lower())
    )
    assert geom_files, f"No geometry files found in {project_path}"
    return geom_files[0]


def test_get_hydraulic_methods_parses_bridge_records(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)

    methods = GeomBridge.get_hydraulic_methods(
        geom_file,
        "Beaver Creek",
        "Kentwood",
        "5.4",
    )

    # Code 1 with only the energy flag set is energy (HEC-RAS 7.0.2).
    assert methods["low_flow_method"] == "energy"
    assert methods["low_flow_method_code"] == 1
    assert methods["high_flow_method"] == "pressure_weir"
    assert methods["enabled_low_flow_methods"] == {
        "energy": True,
        "momentum": False,
        "yarnell": False,
        "wspro": False,
    }
    assert methods["deck"]["weir_coefficient"] == pytest.approx(2.6)
    assert methods["coefficients"]["weir_coefficient"] == pytest.approx(2.6)
    assert methods["coefficients"]["submerged_inlet_cd"] == pytest.approx(0.34)
    assert methods["coefficients"]["submerged_inlet_outlet_cd"] == pytest.approx(0.7)
    assert methods["wspro"]["abutment_type"] == pytest.approx(1.0)
    assert methods["wspro"]["piers_continuous"] is True
    assert methods["raw"]["br_coef_line"] == "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,"


def test_set_hydraulic_methods_exact_before_after_file_change(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")
    expected_after = before_text.replace(
        "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,",
        "BR Coef=-1 , 0 , -1 ,1.05, 0 ,,0.36,0.72,-1,1.33,2,",
    ).replace(
        "30,40,2.6,0, 0, 0, , , 0.95, 0, 0,0,,",
        "30,40,3.1,0, 0, 0, , , 0.95, 0, 0,0,,",
    )

    result = GeomBridge.set_hydraulic_methods(
        geom_file,
        "Beaver Creek",
        "Kentwood",
        "5.4",
        low_flow_method="yarnell",
        high_flow_method="energy",
        yarnell_k=1.05,
        momentum_cd=1.33,
        pressure_flow_submerged_inlet_cd=0.36,
        pressure_flow_submerged_inlet_outlet_cd=0.72,
        weir_coefficient=3.1,
    )

    actual = geom_file.read_text(encoding="utf-8")
    actual, stamps = re.subn(
        r"(?m)^Node Last Edited Time=[A-Z][a-z]{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}\n",
        "",
        actual,
    )
    assert stamps == 1
    assert actual == expected_after
    assert result["br_coef_before"] == "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,"
    assert result["br_coef_after"] == "BR Coef=-1 , 0 , -1 ,1.05, 0 ,,0.36,0.72,-1,1.33,2,"
    assert result["deck_line_before"] == "30,40,2.6,0, 0, 0, , , 0.95, 0, 0,0,,"
    assert result["deck_line_after"] == "30,40,3.1,0, 0, 0, , , 0.95, 0, 0,0,,"
    assert result["low_flow_method"] == "yarnell"
    assert result["high_flow_method"] == "energy"
    assert result["after"]["coefficients"]["weir_coefficient"] == pytest.approx(3.1)

    backup_path = Path(result["backup_path"])
    assert backup_path.exists()
    assert backup_path.read_text(encoding="utf-8") == before_text


def test_set_hydraulic_methods_rejects_unsupported_combinations(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)

    with pytest.raises(ValueError, match="low_flow_method must be one of"):
        GeomBridge.set_hydraulic_methods(
            geom_file,
            "Beaver Creek",
            "Kentwood",
            "5.4",
            low_flow_method="culvert",
        )

    with pytest.raises(ValueError, match="selected low_flow_method 'yarnell' cannot be disabled"):
        GeomBridge.set_hydraulic_methods(
            geom_file,
            "Beaver Creek",
            "Kentwood",
            "5.4",
            low_flow_method="yarnell",
            use_yarnell=False,
            yarnell_k=1.05,
        )

    with pytest.raises(ValueError, match="low_flow_method 'momentum' requires momentum_cd"):
        GeomBridge.set_hydraulic_methods(
            geom_file,
            "Beaver Creek",
            "Kentwood",
            "5.4",
            low_flow_method="momentum",
        )

    with pytest.raises(ValueError, match="low_flow_method 'yarnell' requires yarnell_k"):
        GeomBridge.set_hydraulic_methods(
            geom_file,
            "Beaver Creek",
            "Kentwood",
            "5.4",
            low_flow_method="yarnell",
        )

    with pytest.raises(ValueError, match="weir_coefficient must be positive"):
        GeomBridge.set_hydraulic_methods(
            geom_file,
            "Beaver Creek",
            "Kentwood",
            "5.4",
            weir_coefficient=0,
        )


def test_get_hydraulic_methods_reads_real_bridge_example():
    project_path = RasExamples.extract_project(
        "Bridge Hydraulics",
        suffix="test_geom_bridge_methods_parse",
    )
    geom_file = _get_geom_file(project_path)
    bridges = GeomBridge.get_bridges(geom_file)

    assert not bridges.empty, "Expected at least one bridge in the example project"

    row = bridges.iloc[0]
    methods = GeomBridge.get_hydraulic_methods(
        geom_file,
        row["River"],
        row["Reach"],
        str(row["RS"]),
    )

    assert methods["raw"]["bridge_culvert_line"].startswith("Bridge Culvert-")
    assert methods["raw"]["br_coef_line"].startswith("BR Coef=")
    assert methods["low_flow_method"] in set(GeomBridge.LOW_FLOW_METHOD_CODES)
    assert methods["high_flow_method"] in {"energy", "pressure_weir"}
    assert methods["coefficients"]["weir_coefficient"] == pytest.approx(2.6)
    assert methods["coefficients"]["submerged_inlet_cd"] == pytest.approx(0.34)
    assert methods["coefficients"]["submerged_inlet_outlet_cd"] == pytest.approx(0.7)


# ---------------------------------------------------------------------------
# BR Coef= field 11 (low-flow method selector) code table.
#
# Native HEC-RAS 7.0.2 runs showed that only code 6 stores momentum; codes 1,
# 3, 4 and 5 store the energy answer and 0 keeps the highest energy answer.
# HEC GUI-saved examples use 2 for Yarnell (SIAM hick85) and 3 for WSPRO
# (Example 13 BOGCHIT).
# ---------------------------------------------------------------------------

FIXTURE_BR_COEF = "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,"


def _br_coef_fields(line: str) -> list:
    assert line.startswith("BR Coef=")
    return line[len("BR Coef="):].split(",")


def _fixture_with_br_coef(tmp_path: Path, br_coef_line: str) -> Path:
    geom_file = tmp_path / "bridge_methods.g01"
    geom_file.write_text(
        BRIDGE_FIXTURE_TEXT.replace(FIXTURE_BR_COEF, br_coef_line),
        encoding="utf-8",
    )
    return geom_file


def test_low_flow_method_code_table_matches_native_selector():
    assert GeomBridge.LOW_FLOW_METHOD_CODES == {
        "highest_energy": 0,
        "energy": 1,
        "yarnell": 2,
        "wspro": 3,
        "momentum": 6,
    }


def test_set_momentum_writes_code_6(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)

    result = GeomBridge.set_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4",
        low_flow_method="momentum",
        momentum_cd=1.33,
        create_backup=False,
    )

    assert result["br_coef_after"] == "BR Coef=-1 , -1 , 0 ,, 0 ,,0.34,0.7,0,1.33,6,"
    assert _br_coef_fields(result["br_coef_after"])[10] == "6"
    assert result["after"]["low_flow_method"] == "momentum"
    assert result["after"]["low_flow_method_code"] == 6


def test_set_energy_writes_code_1(tmp_path):
    geom_file = _fixture_with_br_coef(
        tmp_path, "BR Coef=-1 ,-1 , 0 ,, 0 ,,0.34,0.7,0,1.2,6,"
    )
    assert GeomBridge.get_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4"
    )["low_flow_method"] == "momentum"

    result = GeomBridge.set_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4",
        low_flow_method="energy",
        create_backup=False,
    )

    assert result["br_coef_after"] == "BR Coef=-1 ,-1 , 0 ,, 0 ,,0.34,0.7,0,1.2,1,"
    assert result["after"]["low_flow_method"] == "energy"


def test_highest_energy_reads_and_writes_code_0(tmp_path):
    geom_file = _fixture_with_br_coef(
        tmp_path, "BR Coef=-1 ,-1 , 0 ,, 0 ,,0.34,0.7,0,1.2,6,"
    )

    result = GeomBridge.set_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4",
        low_flow_method="highest_energy",
        create_backup=False,
    )

    assert result["br_coef_after"] == "BR Coef=-1 ,-1 , 0 ,, 0 ,,0.34,0.7,0,1.2,0,"
    assert result["after"]["low_flow_method"] == "highest_energy"
    assert result["after"]["low_flow_method_code"] == 0


@pytest.mark.parametrize("code", [4, 5, 9])
def test_unknown_low_flow_code_is_preserved_not_coerced(tmp_path, code):
    line = f"BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,{code},"
    geom_file = _fixture_with_br_coef(tmp_path, line)

    methods = GeomBridge.get_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4"
    )
    assert methods["low_flow_method"] is None
    assert methods["low_flow_method_code"] == code

    result = GeomBridge.set_hydraulic_methods(
        geom_file, "Beaver Creek", "Kentwood", "5.4",
        high_flow_method="energy",
        create_backup=False,
    )
    assert _br_coef_fields(result["br_coef_after"])[10] == str(code)
    assert result["after"]["low_flow_method_code"] == code


def _first_bridge(geom_file: Path):
    bridges = GeomBridge.get_bridges(geom_file)
    assert not bridges.empty
    row = bridges.iloc[0]
    return row["River"], row["Reach"], str(row["RS"])


def test_gui_saved_hick85_decodes_yarnell_and_energy():
    project_path = RasExamples.extract_project(
        "SIAM Example", suffix="test_geom_bridge_low_flow_hick85"
    )
    geom_file = project_path / "hick85.g01"
    bridges = GeomBridge.get_bridges(geom_file)
    decoded = []
    for _, row in bridges.iterrows():
        methods = GeomBridge.get_hydraulic_methods(
            geom_file, row["River"], row["Reach"], str(row["RS"])
        )
        decoded.append(methods)

    codes = {m["low_flow_method_code"] for m in decoded}
    assert codes == {1, 2}
    for methods in decoded:
        enabled = methods["enabled_low_flow_methods"]
        if methods["low_flow_method_code"] == 2:
            # GUI-saved Yarnell: only the Yarnell compute flag is set.
            assert methods["low_flow_method"] == "yarnell"
            assert enabled["yarnell"] is True and enabled["momentum"] is False
        else:
            # GUI-saved energy: only the energy compute flag is set.
            assert methods["low_flow_method"] == "energy"
            assert enabled["energy"] is True and enabled["momentum"] is False


def test_gui_saved_bogchit_decodes_wspro_and_round_trips(tmp_path):
    project_path = RasExamples.extract_project(
        "Example 13 - Singler Bridge (WSPRO)",
        suffix="test_geom_bridge_low_flow_bogchit",
    )
    source = project_path / "BOGCHIT.g01"
    geom_file = tmp_path / "BOGCHIT.g01"
    geom_file.write_bytes(source.read_bytes())
    original_bytes = geom_file.read_bytes()
    river, reach, rs = _first_bridge(geom_file)

    methods = GeomBridge.get_hydraulic_methods(geom_file, river, reach, rs)
    assert methods["low_flow_method"] == "wspro"
    assert methods["low_flow_method_code"] == 3
    before_line = methods["raw"]["br_coef_line"]

    to_momentum = GeomBridge.set_hydraulic_methods(
        geom_file, river, reach, rs,
        low_flow_method="momentum",
        create_backup=False,
    )
    before_fields = _br_coef_fields(before_line)
    after_fields = _br_coef_fields(to_momentum["br_coef_after"])
    assert after_fields[10] == "6"
    assert after_fields[:10] == before_fields[:10]
    assert after_fields[11:] == before_fields[11:]

    back = GeomBridge.set_hydraulic_methods(
        geom_file, river, reach, rs,
        low_flow_method="wspro",
        create_backup=False,
    )
    assert back["br_coef_after"] == before_line
    # Structure edits may stamp ``Node Last Edited Time=`` so HEC-RAS rebuilds
    # the curves; everything else must round-trip byte for byte.
    edit_stamp = re.compile(rb"(?m)^Node Last Edited Time=[^\n]*\n")
    assert edit_stamp.sub(b"", geom_file.read_bytes()) == edit_stamp.sub(
        b"", original_bytes
    )
