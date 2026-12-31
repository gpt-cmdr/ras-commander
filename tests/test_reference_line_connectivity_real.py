"""Real HEC-RAS: a 2D reference line added in text runs in HEC-RAS 7.0.2.

For a project on a mapped network drive, HEC-RAS 7.0.1 and 7.0.2 plan
computations with new 2D reference lines stop in ``READ_UN_HDF_REF_PROF2`` in
two observed forms:

* ``internal_faces_missing``: the geometry HDF is written without
  ``Geometry/Reference Lines/Internal Faces`` (BaldEagleCrkMulti2D plan 03).
  ``RasCmdr.compute_plan`` asks HEC-RAS to complete the geometry (RasProcess
  CompleteGeometry) and relaunches once.
* ``geometry_hdf_not_created``: HEC-RAS cannot create the geometry HDF at all
  (``H5Fcreate`` ``Permission denied``; Muncie plan 03). ``compute_plan``
  relaunches once and HEC-RAS creates the file.

The same cases on a local disk run without either failure. The stock examples
have no reference lines, so the test adds one across the 2D area.

Opt in with ``RAS_COMMANDER_RUN_REAL_RAS=1``. ``RAS_COMMANDER_REFLINE_RAS_VERSION``
selects the HEC-RAS version (default ``7.0.2``). Set
``RAS_COMMANDER_REFLINE_WORKDIR`` to a folder on a mapped network drive, and
``RAS_COMMANDER_REFLINE_EXPECT_RELAUNCH=1``, to require the recovery path.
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

CASES = {
    # 19,597 cells; six simulated hours. The line used by example notebook 207.
    "BaldEagleCrkMulti2D": dict(
        storage_area="BaldEagleCr",
        line={
            "name": "RL_Mid",
            "coordinates": [
                (2017750.0, 325250.0),
                (2016750.0, 325750.0),
                (2015750.0, 326250.0),
            ],
        },
        window=(datetime(1999, 1, 1, 12), datetime(1999, 1, 1, 18)),
        # Every observed mapped-drive run needed the recovery.
        relaunch_deterministic=True,
    ),
    # 5,765 cells; full 24-hour event. A line across the 2D Interior Area.
    "Muncie": dict(
        storage_area="2D Interior Area",
        line={
            "name": "RL_Mid",
            "coordinates": [
                (405799.9, 1803024.147),
                (407275.0, 1803024.147),
                (408750.2, 1803024.147),
            ],
        },
        window=None,
        # On a mapped drive HEC-RAS sometimes fails to create the geometry HDF
        # and stops (recovered by one relaunch), and sometimes completes the
        # plan without writing the geometry HDF at all.
        relaunch_deterministic=False,
    ),
}


def _work_folder(tmp_path):
    """Local tmp_path, or a fresh folder below RAS_COMMANDER_REFLINE_WORKDIR.

    The failures were observed only for projects on a mapped network drive.
    Point the variable at a folder on such a drive to exercise the recovery
    and relaunch. The path is kept as given, because a resolved UNC path
    changes how HEC-RAS opens the project.
    """
    root = os.environ.get("RAS_COMMANDER_REFLINE_WORKDIR")
    if not root:
        return tmp_path
    folder = Path(root) / f"refline_{uuid.uuid4().hex[:8]}"
    folder.mkdir(parents=True)
    return folder


@pytest.mark.parametrize("project_name", sorted(CASES))
def test_new_2d_reference_line_runs_after_recovery(tmp_path, project_name):
    case = CASES[project_name]
    tmp_path = _work_folder(tmp_path)
    project_path = RasExamples.extract_project(
        project_name, output_path=tmp_path / "source"
    )
    ras = init_ras_project(project_path, RAS_VERSION, ras_object="new")
    plan = ras.plan_df.loc[ras.plan_df["plan_number"] == PLAN].iloc[0]
    geom = Path(plan["Geom Path"])
    GeomReferenceFeatures.add_reference_lines(
        geom, [case["line"]], storage_area=case["storage_area"]
    )
    if case["window"]:
        RasPlan.update_simulation_date(PLAN, *case["window"], ras_object=ras)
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
    record = details.get("reference_line_connectivity")
    if (
        os.environ.get("RAS_COMMANDER_REFLINE_EXPECT_RELAUNCH") == "1"
        and case["relaunch_deterministic"]
    ):
        assert record is not None, details
    if record is not None or geom_hdf.is_file():
        status = GeomReferenceFeatures.get_reference_line_connectivity(geom_hdf)
        assert status["lines_with_faces"] == ["RL_Mid"], status
    if record is not None:
        assert record["solver_signature"] == "READ_UN_HDF_REF_PROF2"
        assert record["failure_form"] in (
            "internal_faces_missing",
            "geometry_hdf_not_created",
        )
        if record["failure_form"] == "internal_faces_missing":
            assert record["native_completion"]["success"] is True
        else:
            assert "H5Fcreate" in record["geometry_hdf_create_failure"] or (
                geom_hdf.name in record["geometry_hdf_create_failure"]
            )
        assert record["relaunched"] is True and record["relaunch_success"] is True
        assert record["geometry_verified"] is True

    plan_hdf = run_folder / f"{Path(ras.prj_file).stem}.p{PLAN}.hdf"
    with h5py.File(plan_hdf, "r") as hdf:
        assert "Internal Faces" in hdf["Geometry/Reference Lines"]
    series = HdfResultsXsec.get_ref_lines_timeseries(plan_hdf)
    assert "Flow" in series
    assert series.sizes["time"] > 1
