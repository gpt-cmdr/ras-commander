"""Real HEC-RAS: a run that writes data errors and no plan HDF must fail.

HEC-RAS 7.0.2 refuses a 1D plan computed with the finite volume method when an
upstream flow hydrograph has no energy slope. It writes
``<project>.p##.data_errors.txt``, exits 0, and writes no plan HDF. Before the
fix, ``RasCmdr.compute_plan()`` returned ``success=True`` for that run.

Opt in with ``RAS_COMMANDER_RUN_REAL_RAS=1``. ``RAS_COMMANDER_DATA_ERRORS_RAS_VERSION``
selects the HEC-RAS version (default ``7.0.2``). Run from an interactive desktop
session: HEC-RAS shows modal dialogs that the dialog watchdog cannot dismiss in
session 0.
"""

import os

import pytest

from ras_commander import RasCmdr, RasUtils, init_ras_project
from ras_commander.RasExamples import RasExamples

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_ras,
    pytest.mark.destructive_copy,
    pytest.mark.skipif(
        os.environ.get("RAS_COMMANDER_RUN_REAL_RAS") != "1",
        reason="set RAS_COMMANDER_RUN_REAL_RAS=1 to run real HEC-RAS",
    ),
]

RAS_VERSION = os.environ.get("RAS_COMMANDER_DATA_ERRORS_RAS_VERSION", "7.0.2")


def _use_finite_volume(lines):
    """Select the 1D finite volume method in a plan file's lines."""
    key = "UNET 1D Methodology="
    kept = [line for line in lines if not line.startswith(key)]
    return kept + [f"{key}Finite Volume\n"]


def test_compute_plan_fails_on_data_errors_without_plan_hdf(tmp_path):
    project_path = RasExamples.extract_project(
        "JunctionHydraulics",
        output_path=tmp_path,
    )
    ras = init_ras_project(project_path, RAS_VERSION, ras_object="new")
    plan_path = ras.plan_df.loc[
        ras.plan_df["plan_number"] == "04", "full_path"
    ].iloc[0]
    RasUtils.update_file(plan_path, _use_finite_volume)

    result = RasCmdr.compute_plan(
        "04",
        ras_object=ras,
        dest_folder=tmp_path / "run_fv",
        force_rerun=True,
    )

    details = result.execution_details
    assert result.success is False, details
    assert details["failure_stage"] == "hec_ras_data_errors"
    assert details["failure_type"] == "HecRasDataError"
    assert any("energy slope" in message for message in details["data_errors"])
    run_folder = tmp_path / "run_fv"
    assert (run_folder / "JunctionHydraulics.p04.data_errors.txt").is_file()
    assert not (run_folder / "JunctionHydraulics.p04.hdf").exists()
