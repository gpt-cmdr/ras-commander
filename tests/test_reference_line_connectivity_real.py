"""Real HEC-RAS: a 2D reference line added in text runs in HEC-RAS 7.0.2.

For a project on a mapped network drive, HEC-RAS 7.0.1 and 7.0.2 plan
computations wrote new 2D reference lines to the geometry HDF without
``Geometry/Reference Lines/Internal Faces`` in every observed run (7 of 7). The
unsteady solver then stops in ``READ_UN_HDF_REF_PROF2``. The same case on a
local disk wrote the dataset (5 of 5), as did HEC-RAS 6.6 on the network drive.
``RasCmdr.compute_plan`` asks HEC-RAS to complete the geometry (RasProcess
CompleteGeometry) and relaunches once.

The stock BaldEagleCrkMulti2D example has no reference lines. The test adds the
reference line used by example notebook 207 and runs six simulated hours of
plan 03.

Opt in with ``RAS_COMMANDER_RUN_REAL_RAS=1``. ``RAS_COMMANDER_REFLINE_RAS_VERSION``
selects the HEC-RAS version (default ``7.0.2``). Set
``RAS_COMMANDER_REFLINE_WORKDIR`` to a folder on a mapped network drive, and
``RAS_COMMANDER_REFLINE_EXPECT_RELAUNCH=1``, to require the completion path.
Run from an interactive desktop session.
"""

import os
import uuid
from datetime import datetime
from pathlib import Path

import h5py
import pytest

from ras_commander import (
    GeomReferenceFeatures,
    HdfResultsXsec,
    RasCmdr,
    RasPlan,
    init_ras_project,
)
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

RAS_VERSION = os.environ.get("RAS_COMMANDER_REFLINE_RAS_VERSION", "7.0.2")
PLAN = "03"
REFERENCE_LINE = {
    "name": "RL_Mid",
    "coordinates": [(2017750.0, 325250.0), (2016750.0, 325750.0), (2015750.0, 326250.0)],
}


def _work_folder(tmp_path):
    """Local tmp_path, or a fresh folder below RAS_COMMANDER_REFLINE_WORKDIR.

    The omission was observed only for projects on a mapped network drive.
    Point the variable at a folder on such a drive to exercise the native
    completion and relaunch. The path is kept as given, because a
    resolved UNC path changes how HEC-RAS opens the project.
    """
    root = os.environ.get("RAS_COMMANDER_REFLINE_WORKDIR")
    if not root:
        return tmp_path
    folder = Path(root) / f"refline_{uuid.uuid4().hex[:8]}"
    folder.mkdir(parents=True)
    return folder


def test_new_2d_reference_line_runs_after_native_completion(tmp_path):
    tmp_path = _work_folder(tmp_path)
    project_path = RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path / "source"
    )
    ras = init_ras_project(project_path, RAS_VERSION, ras_object="new")
    plan = ras.plan_df.loc[ras.plan_df["plan_number"] == PLAN].iloc[0]
    geom = Path(plan["Geom Path"])
    GeomReferenceFeatures.add_reference_lines(
        geom, [REFERENCE_LINE], storage_area="BaldEagleCr"
    )
    RasPlan.update_simulation_date(
        PLAN, datetime(1999, 1, 1, 12), datetime(1999, 1, 1, 18), ras_object=ras
    )
    run_folder = tmp_path / "run"

    result = RasCmdr.compute_plan(
        PLAN,
        ras_object=ras,
        dest_folder=run_folder,
        clear_geompre=True,
        force_rerun=True,
        num_cores=4,
        verify=True,
        max_runtime=1800,
    )

    details = result.execution_details
    assert result.success is True, details
    geom_hdf = run_folder / f"{geom.name}.hdf"
    status = GeomReferenceFeatures.get_reference_line_connectivity(geom_hdf)
    assert status["lines_with_faces"] == ["RL_Mid"], status
    # On a mapped network drive, every observed 7.0.1/7.0.2 run of this case
    # stopped in READ_UN_HDF_REF_PROF2; on a local disk none did. When the
    # first launch stopped, the record must show the native completion and the
    # single relaunch.
    record = details.get("reference_line_connectivity")
    if os.environ.get("RAS_COMMANDER_REFLINE_EXPECT_RELAUNCH") == "1":
        assert record is not None, details
    if record is not None:
        assert record["solver_signature"] == "READ_UN_HDF_REF_PROF2"
        assert record["native_completion"]["success"] is True
        assert record["relaunched"] is True and record["relaunch_success"] is True

    plan_hdf = run_folder / f"{Path(ras.prj_file).stem}.p{PLAN}.hdf"
    with h5py.File(plan_hdf, "r") as hdf:
        assert "Internal Faces" in hdf["Geometry/Reference Lines"]
    series = HdfResultsXsec.get_ref_lines_timeseries(plan_hdf)
    assert "Flow" in series
    assert series.sizes["time"] > 1
