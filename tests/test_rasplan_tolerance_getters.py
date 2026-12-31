"""Typed getters for unsteady tolerances, iteration limits and theta.

Covers ``RasPlan.get_1d_unsteady_options``, ``RasPlan.get_1d_2d_coupling_options``,
the 2D water-surface max/RMS/stalling tolerances in ``RasPlan.get_2d_flow_options``,
and ``HdfPlan.get_plan_parameters_typed`` on HEC example projects.
"""

import logging
import math
import os
import shutil

import numpy as np
import pytest

from ras_commander import RasExamples, init_ras_project
from ras_commander.RasPlan import RasPlan
from ras_commander.hdf.HdfPlan import HdfPlan


ONE_D_KEYS = list(RasPlan.ONE_D_UNSTEADY_OPTION_KEYS)
COUPLING_KEYS = list(RasPlan.ONE_D_TWO_D_COUPLING_OPTION_KEYS)
WS_KEYS = list(RasPlan.TWO_D_FLOW_AREA_READ_ONLY_OPTION_KEYS)


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("ras_commander")
    ]


def _open(project, tmp_path_factory, name):
    folder = RasExamples.extract_project(project, output_path=tmp_path_factory.mktemp(name))
    return init_ras_project(folder, "7.0", ras_object="new")


@pytest.fixture(scope="module")
def muncie(tmp_path_factory):
    return _open("Muncie", tmp_path_factory, "muncie")


@pytest.fixture(scope="module")
def bald_eagle(tmp_path_factory):
    return _open("BaldEagleCrkMulti2D", tmp_path_factory, "bald_eagle")


@pytest.fixture(scope="module")
def weise(tmp_path_factory):
    return _open("Weise_2D", tmp_path_factory, "weise")


# Values as written in the HEC example plan files. A blank record ("UNET QTol=")
# reads as None.
EXPECTED_1D = {
    ("muncie", "03"): {
        "water_surface_tolerance": 0.01,
        "storage_area_tolerance": 0.01,
        "flow_tolerance": None,
        "max_iterations": 20,
        "max_iterations_without_improvement": 0,
        "theta": 1.0,
        "theta_warmup": 1.0,
    },
    ("bald_eagle", "19"): {
        "water_surface_tolerance": 0.02,
        "storage_area_tolerance": 0.02,
        "flow_tolerance": None,
        "max_iterations": 20,
        "max_iterations_without_improvement": 0,
        "theta": 1.0,
        "theta_warmup": 1.0,
    },
}

EXPECTED_COUPLING = {
    ("muncie", "03"): {
        "water_surface_tolerance": 0.01,
        "flow_tolerance": 0.1,
        "min_flow_tolerance": 1.0,
        "max_iterations": 0,
    },
    ("bald_eagle", "19"): {
        "water_surface_tolerance": 0.02,
        "flow_tolerance": 1.0,
        "min_flow_tolerance": None,
        "max_iterations": 0,
    },
}


def _assert_typed(options, keys, expected):
    assert list(options) == keys
    assert options == expected
    for api_key, value in options.items():
        if value is None:
            continue
        table = {**RasPlan.ONE_D_UNSTEADY_OPTION_KEYS, **RasPlan.ONE_D_TWO_D_COUPLING_OPTION_KEYS}
        wanted = int if table[api_key]["type"] == "int" else float
        assert type(value) is wanted, (api_key, value)


@pytest.mark.parametrize("project, plan", list(EXPECTED_1D))
def test_get_1d_unsteady_options_typed_without_warnings(request, caplog, project, plan):
    ras = request.getfixturevalue(project)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        options = RasPlan.get_1d_unsteady_options(plan, ras_object=ras)
    _assert_typed(options, ONE_D_KEYS, EXPECTED_1D[(project, plan)])
    assert _warnings(caplog) == []


@pytest.mark.parametrize("project, plan", list(EXPECTED_COUPLING))
def test_get_1d_2d_coupling_options_typed_without_warnings(request, caplog, project, plan):
    ras = request.getfixturevalue(project)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        options = RasPlan.get_1d_2d_coupling_options(plan, ras_object=ras)
    _assert_typed(options, COUPLING_KEYS, EXPECTED_COUPLING[(project, plan)])
    assert _warnings(caplog) == []


def test_typed_getters_match_get_plan_value(muncie):
    # The typed getters own the key names; the generic getter returns raw strings.
    options = RasPlan.get_1d_unsteady_options("03", ras_object=muncie)
    for api_key, meta in RasPlan.ONE_D_UNSTEADY_OPTION_KEYS.items():
        raw = RasPlan.get_plan_value("03", meta["plan_key"], ras_object=muncie)
        assert options[api_key] == (None if raw in (None, "") else float(raw))


def test_absent_record_returns_none_quietly(muncie, tmp_path, caplog):
    source = RasPlan.get_plan_path("03", ras_object=muncie)
    plan = tmp_path / source.name
    lines = source.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    plan.write_text(
        "".join(line for line in lines if not line.startswith(("UNET ZSATol=", "UNET D1D2 "))),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        one_d = RasPlan.get_1d_unsteady_options(plan, ras_object=muncie)
        coupling = RasPlan.get_1d_2d_coupling_options(plan, ras_object=muncie)
    assert one_d["storage_area_tolerance"] is None
    assert one_d["water_surface_tolerance"] == 0.01
    assert coupling == dict.fromkeys(COUPLING_KEYS)
    assert _warnings(caplog) == []


def test_non_numeric_record_raises(muncie, tmp_path):
    source = RasPlan.get_plan_path("03", ras_object=muncie)
    plan = tmp_path / source.name
    text = source.read_text(encoding="utf-8", errors="replace")
    plan.write_text(text.replace("UNET MxIter= 20 ", "UNET MxIter= twenty "), encoding="utf-8")
    with pytest.raises(ValueError, match="UNET MxIter"):
        RasPlan.get_1d_unsteady_options(plan, ras_object=muncie)


def test_get_2d_flow_options_adds_ws_tolerances(weise, caplog):
    with caplog.at_level(logging.INFO, logger="ras_commander.RasPlan"):
        options = RasPlan.get_2d_flow_options("01", ras_object=weise)

    expected = {
        "water_surface_max_tolerance": 0.045,
        "water_surface_rms_tolerance": 0.006,
        "water_surface_stalling_tolerance": 1.0,
    }
    (area,) = options["areas"]
    assert area["name"] == "2DArea"
    for section in (options["default"], area):
        assert {key: section[key] for key in WS_KEYS} == expected
        # Existing keys are unchanged.
        assert section["max_iterations"] == 20
        assert "volume_tolerance" in section
    assert area["water_surface_tolerance"] == 0.001

    unmodeled = [
        record.getMessage() for record in caplog.records if "does not model" in record.getMessage()
    ]
    assert unmodeled, "other UNET D2 records are still reported"
    for key in ("WS Max Tol", "WS RMS Tol", "WS Stall Tol"):
        assert all(f"UNET D2 {key}" not in message for message in unmodeled)
    assert "UNET D2 Advanced Convergence" in unmodeled[0]


def test_ws_tolerances_absent_from_plan_are_not_reported(muncie):
    options = RasPlan.get_2d_flow_options("03", ras_object=muncie)
    for section in [options["default"], *options["areas"]]:
        assert not set(WS_KEYS) & set(section)


def test_set_2d_flow_options_still_rejects_and_preserves_ws_tolerances(weise, tmp_path):
    source = RasPlan.get_plan_path("01", ras_object=weise)
    plan = tmp_path / source.name
    shutil.copy2(source, plan)
    with pytest.raises(ValueError):
        RasPlan.set_2d_flow_options(
            plan, options={"water_surface_max_tolerance": 0.1}, ras_object=weise
        )

    before = [line for line in plan.read_text().splitlines() if "UNET D2 WS " in line]
    RasPlan.set_2d_flow_options(plan, mesh_name="2DArea", theta=0.9, ras_object=weise)
    after = [line for line in plan.read_text().splitlines() if "UNET D2 WS " in line]
    assert after == before
    area = RasPlan.get_2d_flow_options(plan, mesh_name="2DArea", ras_object=weise)["areas"][0]
    assert area["theta"] == 0.9
    assert area["water_surface_max_tolerance"] == 0.045


# --- Plan HDF -----------------------------------------------------------------


@pytest.fixture
def nutrient_plan_hdf(tmp_path, monkeypatch):
    """The HEC 6.6 Nutrient example, the only example archive entry with a computed plan HDF."""
    archive = RasExamples._user_data_dir / "Example_Projects_6_6.zip"
    if not archive.is_file():
        pytest.skip("cache the 6.6 archive with RasExamples.get_example_projects('6.6')")
    # Select the 6.6 catalog for this test only; keep the shared CSV index untouched.
    monkeypatch.setattr(RasExamples, "_zip_file_path", RasExamples._zip_file_path)
    monkeypatch.setattr(RasExamples, "_folder_df", RasExamples._folder_df)
    monkeypatch.setattr(RasExamples, "csv_file_path", tmp_path / "example_projects.csv")
    RasExamples.get_example_projects("6.6")
    folder = RasExamples.extract_project("Nutrient Example", output_path=tmp_path / "ex")
    return folder / "WaterQualityExamp.p01.hdf"


def _assert_python_scalar(value):
    assert not isinstance(value, (bytes, np.generic, np.ndarray)), value


def test_get_plan_parameters_typed_on_computed_example(nutrient_plan_hdf, caplog):
    with caplog.at_level(logging.WARNING):
        typed = HdfPlan.get_plan_parameters_typed(nutrient_plan_hdf)
    assert _warnings(caplog) == []

    assert typed["1D Cores"] == 0 and type(typed["1D Cores"]) is int
    assert typed["1D Methodology"] == "Finite Difference"
    assert typed["2D Coriolis"] is False
    assert type(typed["Gravity"]) is float
    assert typed["Gravity"] == pytest.approx(32.174, rel=1e-6)
    assert type(typed["HDF Chunk Size"]) is float
    for value in typed.values():
        _assert_python_scalar(value)

    # The DataFrame form is unchanged.
    frame = HdfPlan.get_plan_parameters(nutrient_plan_hdf)
    assert list(frame.columns) == ["Plan", "Parameter", "Value"]
    assert frame["Parameter"].tolist() == list(typed)


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_REAL_RAS") != "1",
    reason="set RAS_COMMANDER_RUN_REAL_RAS=1 to run real HEC-RAS",
)
def test_plan_text_and_plan_hdf_agree_after_compute(tmp_path):
    """Muncie plan 03 couples a 1D reach to a 2D area; compare text and HDF."""
    from ras_commander import RasCmdr

    version = os.environ.get("RAS_COMMANDER_TOLERANCE_RAS_VERSION", "7.0.2")
    project = RasExamples.extract_project("Muncie", output_path=tmp_path)
    ras = init_ras_project(project, version, ras_object="new")
    result = RasCmdr.compute_plan(
        "03", ras_object=ras, dest_folder=tmp_path / "run", force_rerun=True, verify=True
    )
    assert result.success is True, result.execution_details

    typed = HdfPlan.get_plan_parameters_typed(tmp_path / "run" / "Muncie.p03.hdf")
    tables = [
        (RasPlan.get_1d_unsteady_options("03", ras_object=ras), RasPlan.ONE_D_UNSTEADY_OPTION_KEYS),
        (RasPlan.get_1d_2d_coupling_options("03", ras_object=ras), RasPlan.ONE_D_TWO_D_COUPLING_OPTION_KEYS),
    ]
    for options, table in tables:
        for api_key, meta in table.items():
            text, stored = options[api_key], typed[meta["hdf_key"]]
            if text is None:
                assert stored is None, api_key
            else:
                assert math.isclose(text, stored, rel_tol=1e-6), (api_key, text, stored)

    area = RasPlan.get_2d_flow_options("03", ras_object=ras)["areas"][0]
    name = area["name"]
    for api_key, hdf_key in [
        ("water_surface_tolerance", "2D Water Surface Tolerance"),
        ("volume_tolerance", "2D Volume Tolerance"),
        ("max_iterations", "2D Maximum Iterations"),
        ("theta", "2D Theta"),
    ]:
        assert math.isclose(area[api_key], typed[hdf_key][name], rel_tol=1e-6)
