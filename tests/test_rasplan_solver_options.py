"""RasPlan.set_1d_methodology() and set_computation_reproducibility_mode().

The offline tests edit real example plans: JunctionHydraulics p04 (1D, no
``UNET 1D Methodology=`` line) and Muncie p04 (1D/2D, line present, named 2D
area sections). The real-HEC-RAS test is opt-in with
``RAS_COMMANDER_RUN_REAL_RAS=1``.
"""

import os

import pytest

from ras_commander import RasCmdr, RasPlan, RasUnsteady, init_ras_project
from ras_commander.RasExamples import RasExamples


def _plan_path(ras, plan_number):
    return ras.plan_df.loc[
        ras.plan_df["plan_number"] == plan_number, "full_path"
    ].iloc[0]


def _key_lines(path, key):
    lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    return [(i, line) for i, line in enumerate(lines) if line.startswith(f"{key}=")]


@pytest.fixture(scope="module")
def junction(tmp_path_factory):
    return RasExamples.extract_project(
        "JunctionHydraulics",
        output_path=tmp_path_factory.mktemp("junction"),
    )


@pytest.fixture(scope="module")
def muncie(tmp_path_factory):
    return RasExamples.extract_project(
        "Muncie",
        output_path=tmp_path_factory.mktemp("muncie"),
    )


def test_set_1d_methodology_inserts_missing_key_once(junction):
    ras = init_ras_project(junction, "7.0", ras_object="new")
    plan = _plan_path(ras, "04")
    assert _key_lines(plan, "UNET 1D Methodology") == []

    RasPlan.set_1d_methodology("04", "finite volume", ras_object=ras)
    RasPlan.set_1d_methodology("04", "Finite Volume", ras_object=ras)

    lines = _key_lines(plan, "UNET 1D Methodology")
    assert [line for _, line in lines] == ["UNET 1D Methodology=Finite Volume"]
    assert RasPlan.get_plan_value("04", "UNET 1D Methodology", ras_object=ras) == (
        "Finite Volume"
    )


def test_set_1d_methodology_replaces_existing_line_in_place(muncie):
    ras = init_ras_project(muncie, "7.0", ras_object="new")
    plan = _plan_path(ras, "04")
    before = _key_lines(plan, "UNET 1D Methodology")
    assert [line for _, line in before] == ["UNET 1D Methodology=Finite Difference"]
    line_count = len(open(plan, encoding="utf-8", errors="replace").read().splitlines())

    RasPlan.set_1d_methodology(plan, "Finite Volume", ras_object=ras)

    after = _key_lines(plan, "UNET 1D Methodology")
    assert after == [(before[0][0], "UNET 1D Methodology=Finite Volume")]
    assert len(open(plan, encoding="utf-8", errors="replace").read().splitlines()) == line_count


def test_reproducibility_mode_goes_in_plan_default_scope(muncie):
    ras = init_ras_project(muncie, "7.0", ras_object="new")
    plan = _plan_path(ras, "04")
    assert _key_lines(plan, "Computation Reproducibility Mode") == []

    RasPlan.set_computation_reproducibility_mode("04", 2, ras_object=ras)
    RasPlan.set_computation_reproducibility_mode("04", 1, ras_object=ras)

    lines = _key_lines(plan, "Computation Reproducibility Mode")
    assert [line for _, line in lines] == ["Computation Reproducibility Mode=1"]
    first_named_area = _key_lines(plan, "UNET D2 Name")[0][0]
    assert lines[0][0] < first_named_area


@pytest.mark.parametrize("value", ["Finite Element", "", None, 1])
def test_set_1d_methodology_rejects_unknown_values(junction, value):
    ras = init_ras_project(junction, "7.0", ras_object="new")
    with pytest.raises(ValueError, match="methodology must be one of"):
        RasPlan.set_1d_methodology("04", value, ras_object=ras)


@pytest.mark.parametrize("value", [-1, 3, True, 2.0, "2"])
def test_reproducibility_mode_rejects_unknown_values(junction, value):
    ras = init_ras_project(junction, "7.0", ras_object="new")
    with pytest.raises(ValueError, match="mode must be 0"):
        RasPlan.set_computation_reproducibility_mode("04", value, ras_object=ras)


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_REAL_RAS") != "1",
    reason="set RAS_COMMANDER_RUN_REAL_RAS=1 to run real HEC-RAS",
)
def test_hec_ras_runs_finite_volume_with_reproducibility_mode(tmp_path):
    """HEC-RAS 7.0.2 computes the plan the two setters wrote."""
    from ras_commander.hdf import HdfPlan, HdfResultsPlan

    version = os.environ.get("RAS_COMMANDER_SOLVER_OPTIONS_RAS_VERSION", "7.0.2")
    project = RasExamples.extract_project("JunctionHydraulics", output_path=tmp_path)
    ras = init_ras_project(project, version, ras_object="new")
    RasPlan.set_1d_methodology("04", "Finite Volume", ras_object=ras)
    RasPlan.set_computation_reproducibility_mode("04", 2, ras_object=ras)
    # Finite volume needs an energy slope on the upstream flow hydrograph.
    unsteady = ras.unsteady_df.loc[
        ras.unsteady_df["unsteady_number"] == "02", "full_path"
    ].iloc[0]
    RasUnsteady.set_flow_hydrograph_slope(
        unsteady,
        0.00262,
        river="Split",
        reach="Upper",
        station="101",
        ras_object=ras,
    )

    result = RasCmdr.compute_plan(
        "04",
        ras_object=ras,
        dest_folder=tmp_path / "run",
        force_rerun=True,
        verify=True,
    )

    assert result.success is True, result.execution_details
    hdf = tmp_path / "run" / "JunctionHydraulics.p04.hdf"
    parameters = HdfPlan.get_plan_parameters(hdf)
    mode = parameters.loc[
        parameters["Parameter"] == "Reproducibility Mode", "Value"
    ]
    assert len(mode) == 1
    assert int(mode.iloc[0]) == 2
    messages = HdfResultsPlan.get_compute_messages(hdf)
    assert "Finite Volume" in str(messages)
