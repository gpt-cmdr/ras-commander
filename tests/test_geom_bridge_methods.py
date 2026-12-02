"""
Regression tests for bridge hydraulic method selection APIs.

These tests cover exact BR Coef text changes, unsupported method combinations,
and parsing against a real HEC-RAS bridge example.
"""

import re
import sys
from pathlib import Path

import numpy as np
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

    assert methods["low_flow_method"] == "momentum"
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

    assert geom_file.read_text(encoding="utf-8") == expected_after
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


# WSPRO inputs for the Kentwood bridge (RS 5.4) of the HEC-RAS Bridge
# Hydraulics example. The embankment tops are the deck high chord (216.93 ft),
# the abutment toes are the approach ground at the opening edges (stations 450
# and 647), and the embankment top width is the deck width (40 ft).
KENTWOOD_WSPRO = {
    "left_top_elevation": 216.93,
    "right_top_elevation": 216.93,
    "left_toe_elevation": 213.4,
    "right_toe_elevation": 213.5,
    "abutment_type": 1,
    "bridge_opening_width": 40.0,
}
KENTWOOD = ("Beaver Creek", "Kentwood", "5.4")
WSPRO_STUB = "WSPro=,,,, 1 ,,,, 0 ,,,, 0 ,,,,-1 ,-1 ,-1 , 0 , 0 , 0 , 0 , 0 "


@pytest.mark.parametrize(
    "kwargs",
    [
        {"low_flow_method": "wspro"},
        {"use_wspro": True},
        {"low_flow_method": "wspro", "use_energy": False, "use_wspro": True},
    ],
    ids=["selected", "enabled", "selected-only"],
)
def test_set_hydraulic_methods_refuses_wspro_without_required_inputs(tmp_path, kwargs):
    """HEC-RAS 7.0.2 rejects these WSPRO records; the setter must not write them."""
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")

    with pytest.raises(ValueError) as excinfo:
        GeomBridge.set_hydraulic_methods(geom_file, *KENTWOOD, create_backup=False, **kwargs)

    message = str(excinfo.value)
    for name in (
        "left_top_elevation",
        "right_top_elevation",
        "left_toe_elevation",
        "right_toe_elevation",
        "bridge_opening_width (top width of the embankment)",
    ):
        assert name in message
    assert "abutment_slope" not in message
    assert geom_file.read_text(encoding="utf-8") == before_text


def test_set_hydraulic_methods_writes_wspro_inputs(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")
    expected_wspro = (
        "WSPro=216.93,216.93,213.4,213.5, 1 ,,40,, 0 ,,,, 0 ,,,,-1 ,-1 ,-1 , 0 , 0 , 0 , 0 , 0 "
    )
    expected_br_coef = "BR Coef=0 , 0 , 0 ,, -1 ,,0.34,0.7,0,,3,"

    result = GeomBridge.set_hydraulic_methods(
        geom_file,
        *KENTWOOD,
        low_flow_method="wspro",
        use_energy=False,
        wspro=KENTWOOD_WSPRO,
        create_backup=False,
    )

    expected_text = before_text.replace(WSPRO_STUB, expected_wspro).replace(
        "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,", expected_br_coef
    )
    # A structure editor may also stamp the node's edit time (PR #909), which
    # HEC-RAS uses to decide whether to rebuild its curves.
    edit_stamp = r"(?m)^Node Last Edited Time=[^\n]*\n"
    assert re.sub(edit_stamp, "", geom_file.read_text(encoding="utf-8")) == re.sub(
        edit_stamp, "", expected_text
    )
    assert result["wspro_before"] == WSPRO_STUB
    assert result["wspro_after"] == expected_wspro
    assert result["br_coef_after"] == expected_br_coef
    assert result["low_flow_method"] == "wspro"
    wspro = result["after"]["wspro"]
    for name, value in KENTWOOD_WSPRO.items():
        assert wspro[name] == pytest.approx(value)
    assert wspro["centroid_station"] is None
    assert result["after"]["enabled_low_flow_methods"] == {
        "energy": False,
        "momentum": False,
        "yarnell": False,
        "wspro": True,
    }


def test_set_hydraulic_methods_wspro_inputs_without_method_change(tmp_path):
    """Supplying inputs alone updates WSPro= and leaves BR Coef= unchanged."""
    geom_file = _write_bridge_fixture(tmp_path)

    result = GeomBridge.set_hydraulic_methods(
        geom_file,
        *KENTWOOD,
        wspro={"left_top_elevation": 217.5, "centroid_station": 548.5},
        create_backup=False,
    )

    assert result["br_coef_after"] == result["br_coef_before"]
    assert result["wspro_after"].startswith("WSPro=217.5,,,, 1 ,,,548.5, 0 ,")
    assert result["after"]["wspro"]["centroid_station"] == pytest.approx(548.5)


@pytest.mark.parametrize(
    ("extra", "missing", "absent"),
    [
        ({"abutment_type": 3}, ["abutment_slope (slope of the abutments)"], []),
        ({"abutment_type": 2}, [], ["abutment_slope"]),
        ({"abutment_type": 4}, [], ["abutment_slope"]),
        (
            {"wing_wall_type": 1},
            ["wing_wall_width (length of the wing walls)", "wing_wall_angle"],
            ["wing_wall_radius"],
        ),
        (
            {"wing_wall_type": 2},
            ["wing_wall_width", "wing_wall_radius"],
            ["wing_wall_angle"],
        ),
        (
            {"guide_bank_type": 1},
            ["guide_bank_length", "guide_bank_offset", "guide_bank_angle (skew"],
            [],
        ),
        (
            {"guide_bank_type": 2},
            ["guide_bank_length", "guide_bank_offset"],
            ["guide_bank_angle"],
        ),
        ({"abutment_type": 5}, ["abutment_type must be one of [1, 2, 3, 4]"], []),
        ({"wing_wall_type": 3}, ["wing_wall_type must be one of [0, 1, 2]"], []),
        ({"abutment_type": None}, ["abutment_type (abutment type)"], []),
    ],
)
def test_set_hydraulic_methods_wspro_conditional_inputs(tmp_path, extra, missing, absent):
    """Conditional WSPRO inputs follow the HEC-RAS 7.0.2 data checks."""
    geom_file = _write_bridge_fixture(tmp_path)
    inputs = {**KENTWOOD_WSPRO, **extra}

    if not missing:
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, low_flow_method="wspro", wspro=inputs, create_backup=False
        )
        return

    before_text = geom_file.read_text(encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, low_flow_method="wspro", wspro=inputs, create_backup=False
        )
    message = str(excinfo.value)
    for text in missing:
        assert text in message
    for text in absent:
        assert text not in message
    assert geom_file.read_text(encoding="utf-8") == before_text


def test_set_hydraulic_methods_rejects_bad_wspro_arguments(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)

    with pytest.raises(ValueError, match="Unknown WSPRO input"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, wspro={"left_top": 216.93}, create_backup=False
        )
    with pytest.raises(ValueError, match="integer code"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, wspro={"abutment_type": 1.5}, create_backup=False
        )

    no_record = tmp_path / "no_wspro.g01"
    no_record.write_text(
        BRIDGE_FIXTURE_TEXT.replace(WSPRO_STUB + "\n", ""), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="existing WSPro= record"):
        GeomBridge.set_hydraulic_methods(
            no_record, *KENTWOOD, wspro=KENTWOOD_WSPRO, create_backup=False
        )
    with pytest.raises(ValueError, match="existing WSPro= record"):
        GeomBridge.set_hydraulic_methods(no_record, *KENTWOOD, use_wspro=True, create_backup=False)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"use_momentum": True}, "use_momentum=True requires momentum_cd"),
        ({"use_yarnell": True}, "use_yarnell=True requires yarnell_k"),
    ],
)
def test_set_hydraulic_methods_refuses_enabled_method_without_coefficient(
    tmp_path, kwargs, message
):
    """HEC-RAS checks the coefficient of every computed low-flow method."""
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        GeomBridge.set_hydraulic_methods(geom_file, *KENTWOOD, create_backup=False, **kwargs)
    assert geom_file.read_text(encoding="utf-8") == before_text

    GeomBridge.set_hydraulic_methods(
        geom_file, *KENTWOOD, create_backup=False, momentum_cd=2.0, yarnell_k=1.05, **kwargs
    )


def test_set_hydraulic_methods_validate_false_still_writes_incomplete_wspro(tmp_path):
    """validate=False keeps its documented escape hatch."""
    geom_file = _write_bridge_fixture(tmp_path)

    result = GeomBridge.set_hydraulic_methods(
        geom_file, *KENTWOOD, low_flow_method="wspro", validate=False, create_backup=False
    )

    assert result["low_flow_method"] == "wspro"
    assert result["wspro_after"] == WSPRO_STUB


def _hecras_702_exe():
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        install = find_hecras_install("7.0.2")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.2 is not installed")
    ras_exe = install / "Ras.exe"
    if not ras_exe.exists():
        pytest.skip("HEC-RAS 7.0.2 Ras.exe is not installed")
    return ras_exe


def _preprocess_kentwood(project_root: Path, ras_exe: Path, **method_kwargs):
    from ras_commander import RasPlan, RasPrj, init_ras_project
    from ras_commander.geom import GeomPreprocessor

    ras = RasPrj()
    init_ras_project(project_root, str(ras_exe), ras_object=ras, hide_intro=True)
    plan = ras.plan_df.iloc[0]
    geom_file = Path(RasPlan.get_geom_path(plan["geometry_number"], ras_object=ras))
    GeomBridge.set_hydraulic_methods(
        geom_file,
        *KENTWOOD,
        low_flow_method="wspro",
        high_flow_method="energy",
        use_energy=False,
        use_momentum=False,
        use_yarnell=False,
        use_wspro=True,
        create_backup=False,
        **method_kwargs,
    )
    result = GeomPreprocessor.run_geometry_preprocessor(
        plan["plan_number"], ras_object=ras, max_wait=900, geometry_only=True
    )
    errors = sorted(project_root.glob("*.data_errors.txt"))
    error_text = "".join(path.read_text(errors="replace") for path in errors)
    return result, error_text


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
def test_wspro_bridge_set_through_api_preprocesses_in_hecras_702(tmp_path):
    """A WSPRO-only Kentwood bridge authored through the API passes 7.0.2 checks.

    The control copy writes the same selection with ``validate=False`` and no
    WSPRO inputs, which is the record the setter produced before it required
    them. HEC-RAS must reject that record, so the passing copy demonstrates
    that the supplied inputs, not the method selection, satisfy the engine.
    """
    ras_exe = _hecras_702_exe()
    try:
        control = RasExamples.extract_project("Bridge Hydraulics", output_path=tmp_path / "control")
        authored = RasExamples.extract_project("Bridge Hydraulics", output_path=tmp_path / "wspro")
    except Exception as exc:  # download or archive unavailable
        pytest.skip(f"Bridge Hydraulics example unavailable: {exc}")

    failed, failed_errors = _preprocess_kentwood(control, ras_exe, validate=False)
    assert not failed.success
    assert "WSPro method selected for low flow" in failed_errors

    passed, passed_errors = _preprocess_kentwood(authored, ras_exe, wspro=KENTWOOD_WSPRO)
    assert passed.success, passed
    assert passed_errors == ""


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_set_hydraulic_methods_rejects_non_finite_wspro_inputs(tmp_path, bad):
    """A NaN or infinite dimension is not a usable WSPRO input."""
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="left_top_elevation must be finite"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD,
            low_flow_method="wspro",
            wspro={**KENTWOOD_WSPRO, "left_top_elevation": bad},
            create_backup=False,
        )
    assert geom_file.read_text(encoding="utf-8") == before_text


def test_missing_wspro_inputs_treats_nan_as_not_set():
    record = {**KENTWOOD_WSPRO, "right_toe_elevation": float("nan")}

    missing = GeomBridge._missing_wspro_inputs(record)

    assert any(item.startswith("right_toe_elevation") for item in missing)


@pytest.mark.parametrize("flag", [1, -1, np.bool_(True)])
def test_set_hydraulic_methods_truthy_flag_still_requires_inputs(tmp_path, flag):
    """A flag that enables a method also triggers that method's input checks."""
    geom_file = _write_bridge_fixture(tmp_path)
    before_text = geom_file.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="requires momentum_cd"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, use_momentum=flag, create_backup=False
        )
    with pytest.raises(ValueError, match="missing required inputs"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, use_wspro=flag, create_backup=False
        )
    assert geom_file.read_text(encoding="utf-8") == before_text


@pytest.mark.parametrize("value", ["false", "0", 2, 0.5])
def test_set_hydraulic_methods_rejects_non_boolean_flags(tmp_path, value):
    geom_file = _write_bridge_fixture(tmp_path)

    with pytest.raises(ValueError, match="must be a boolean"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, use_yarnell=value, create_backup=False
        )
    with pytest.raises(ValueError, match="must be a boolean"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD,
            wspro={"use_ce_downstream_bridge": value},
            create_backup=False,
        )


def test_set_hydraulic_methods_rejects_non_string_wspro_keys(tmp_path):
    geom_file = _write_bridge_fixture(tmp_path)

    with pytest.raises(ValueError, match="names must be strings"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, wspro={1: 216.93}, create_backup=False
        )


def test_set_hydraulic_methods_keeps_wspro_precision(tmp_path):
    """Large stationing survives the write; six significant digits would not."""
    geom_file = _write_bridge_fixture(tmp_path)

    result = GeomBridge.set_hydraulic_methods(
        geom_file, *KENTWOOD,
        wspro={"centroid_station": 1234567.89},
        create_backup=False,
    )

    assert ",1234567.89," in result["wspro_after"]
    assert result["after"]["wspro"]["centroid_station"] == 1234567.89


def test_set_hydraulic_methods_warns_about_enabled_method_without_inputs(
    tmp_path, caplog
):
    """An existing enabled method with missing inputs is reported, not refused."""
    geom_file = _write_bridge_fixture(tmp_path)
    text = geom_file.read_text(encoding="utf-8")
    geom_file.write_text(
        text.replace(
            "BR Coef=-1 , 0 , 0 ,, 0 ,,0.34,0.7,0,,1,",
            "BR Coef=-1 , 0 , 0 ,, -1 ,,0.34,0.7,0,,1,",
        ),
        encoding="utf-8",
    )

    with caplog.at_level("WARNING", logger="ras_commander.geom.GeomBridge"):
        GeomBridge.set_hydraulic_methods(
            geom_file, *KENTWOOD, weir_coefficient=2.7, create_backup=False
        )

    assert "already computes low-flow methods with missing inputs" in caplog.text
    assert "WSPRO left_top_elevation" in caplog.text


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
    assert methods["low_flow_method"] in {"energy", "momentum", "yarnell", "wspro"}
    assert methods["high_flow_method"] in {"energy", "pressure_weir"}
    assert methods["coefficients"]["weir_coefficient"] == pytest.approx(2.6)
    assert methods["coefficients"]["submerged_inlet_cd"] == pytest.approx(0.34)
    assert methods["coefficients"]["submerged_inlet_outlet_cd"] == pytest.approx(0.7)
