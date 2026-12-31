"""Portable execution runs any HEC-RAS plan; only validation depends on its type.

The solver path is agnostic to model type: 1D, 2D, and combined models, steady
and unsteady, run through ``execute_request`` identically. The plan's flow file
selects the validator -- ``.f##`` steady, ``.u##`` unsteady -- and anything else
fails the receipt before HEC-RAS is started.
"""

import os
from pathlib import Path

import h5py
import pandas as pd
import pytest

from ras_commander.ComputeResults import ComputeResult
from ras_commander.remote import PortableExecution
from ras_commander.remote.ExecutionContract import PreprocessPolicy, RasExecutionRequest
from ras_commander.remote.RasPortableDocker import RasPortableDocker

OCI = "registry.example/hecras/any@sha256:" + "b" * 64
MAPS = {"terrain_name": "Terrain 1m", "profiles": ["PF 1", 1], "timeout_seconds": 900}

# A 2D inline flow boundary in the layout HEC-RAS writes, as a firehose plan
# authors it: 100 cfs held for one hour.
_BOUNDARY = (
    "Boundary Location=                ,                ,        ,        ,"
    "                ,SLDR_004        ,                ,wb-1                "
    "            ,                                "
)


def _flow_text(
    ordinates=("     100     100",),
    count=2,
    interval="1HOUR",
    precipitation="Disable",
    use_dss="False",
    fixed_start="False",
) -> str:
    return "\n".join(
        [
            "Flow Title=firehose",
            "Program Version=6.60",
            "Use Restart= 0 ",
            _BOUNDARY,
            f"Interval={interval}",
            f"Flow Hydrograph= {count} ",
            *ordinates,
            "Stage Hydrograph TW Check=0",
            "Flow Hydrograph Slope= 0.001 ",
            "DSS File=",
            "DSS Path=",
            f"Use DSS={use_dss}",
            f"Use Fixed Start Time={fixed_start}",
            "Fixed Start Date/Time=,",
            "Is Critical Boundary=False",
            "Critical Boundary Flow=",
            "Met Station Name=x",
            f"Precipitation Mode={precipitation}",
            "",
        ]
    )


def _plan_text(start="01JAN2024,0000", end="01JAN2024,0100") -> str:
    return f"Plan Title=firehose\nSimulation Date={start},{end}\nFlow File=u01\n"


def _result_hdf(path: Path, **overrides) -> Path:
    """A result HDF carrying HEC-RAS's whole-model volume accounting."""
    attributes = {
        "Error": 1.231e-7,
        "Error Percent": 8.127e-7,
        "Total Boundary Flux of Water In": 8.264,
        "Total Boundary Flux of Water Out": 0.0,
        "Volume Starting": 6.887,
        "Volume Ending": 15.15,
        "Vol Accounting in": b"Acre Feet",
    }
    attributes.update(overrides)
    with h5py.File(path, "w") as handle:
        group = handle.create_group("Results/Unsteady/Summary/Volume Accounting")
        for key, value in attributes.items():
            if value is not None:
                group.attrs[key] = value
    return path


def _files(tmp_path: Path, **flow) -> tuple[Path, Path, Path]:
    flow_path = tmp_path / "m.u01"
    flow_path.write_text(_flow_text(**flow))
    plan_path = tmp_path / "m.p01"
    plan_path.write_text(_plan_text())
    return _result_hdf(tmp_path / "m.p01.hdf"), flow_path, plan_path


# --- classification ----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [("m.f01", "steady"), ("m.F12", "steady"), ("m.u01", "unsteady"), ("m.u99", "unsteady"),
     ("m.q01", None), ("m.p01", None), ("m.f1", None)],
)
def test_flow_type_comes_from_the_exact_flow_file_suffix(name, expected):
    """A quasi-unsteady .q## plan is neither; RasPlan's inference calls it steady."""
    assert PortableExecution._plan_flow_type(Path(name)) == expected


def test_simulation_window_reads_ras_dates_including_2400(tmp_path):
    path = tmp_path / "m.p01"
    path.write_text("Simulation Date=01JAN2024,0000,01JAN2024,2400\n")

    assert PortableExecution._simulation_seconds(path) == 24 * 3600.0


def test_hydrograph_integration_is_linear_and_truncates_at_the_window():
    # Constant 100 cfs for one hour.
    assert PortableExecution._integrate_hydrograph([100, 100], 3600, 3600) == 360000.0
    # A step from 0 to 100 over one hour ramps linearly: half the rectangle.
    assert PortableExecution._integrate_hydrograph([0, 100], 3600, 3600) == 180000.0
    # Truncated halfway through a ramp from 0 to 100: area to t=1800 s.
    assert PortableExecution._integrate_hydrograph([0, 100], 3600, 1800) == 45000.0
    # Ordinates that end before the run cannot be integrated as authored.
    assert PortableExecution._integrate_hydrograph([100, 100], 3600, 7200) is None


# --- the unsteady validator --------------------------------------------------


@pytest.mark.synthetic_hdf_layout
def test_unsteady_result_passes_and_reconciles_the_authored_inflow(tmp_path):
    """The Salt Draw firehose probe: 100 cfs x 1 h = 8.2645 acre-ft vs 8.264 reported."""
    summary = PortableExecution.validate_unsteady_results(*_files(tmp_path))

    assert summary["passed"], summary["reason_codes"]
    assert summary["flow_type"] == "unsteady"
    assert summary["volume_units"] == "Acre Feet"
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "passed"
    assert reconciliation["hydrographs_integrated"] == 1
    assert reconciliation["authored_inflow_volume"] == pytest.approx(360000.0 / 43560.0)
    assert reconciliation["relative_difference"] < 1e-4


@pytest.mark.synthetic_hdf_layout
def test_excess_volume_error_fails(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Error Percent": 2.5})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert not summary["passed"]
    assert summary["reason_codes"] == ["UNSTEADY_VOLUME_ERROR_EXCEEDED"]


@pytest.mark.synthetic_hdf_layout
def test_negative_volume_error_is_judged_by_magnitude(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Error Percent": -1.5})

    assert "UNSTEADY_VOLUME_ERROR_EXCEEDED" in (
        PortableExecution.validate_unsteady_results(hdf, flow, plan)["reason_codes"]
    )


@pytest.mark.synthetic_hdf_layout
def test_injected_volume_that_disagrees_with_the_hydrograph_fails(tmp_path):
    """A boundary that injected the wrong volume must not pass on volume error alone."""
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": 16.5})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert not summary["passed"]
    assert summary["reason_codes"] == ["UNSTEADY_INFLOW_MISMATCH"]
    assert summary["inflow_reconciliation"]["status"] == "failed"


def test_missing_volume_accounting_fails_closed(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    with h5py.File(hdf, "w") as handle:
        handle.create_group("Results/Unsteady/Summary")

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert not summary["passed"]
    assert summary["reason_codes"] == ["UNSTEADY_VOLUME_ACCOUNTING_MISSING"]


@pytest.mark.synthetic_hdf_layout
def test_a_partial_volume_accounting_block_names_what_is_missing(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Volume Ending": None})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["reason_codes"] == ["UNSTEADY_VOLUME_ACCOUNTING_MISSING"]
    assert summary["missing_attributes"] == ["Volume Ending"]


@pytest.mark.synthetic_hdf_layout
def test_nonfinite_volume_fails_closed(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Error Percent": float("nan")})

    assert PortableExecution.validate_unsteady_results(hdf, flow, plan)["reason_codes"] == [
        "UNSTEADY_NONFINITE_VOLUME"
    ]


def test_an_unreadable_result_fails_closed(tmp_path):
    _, flow, plan = _files(tmp_path)
    bogus = tmp_path / "not.hdf"
    bogus.write_bytes(b"not an hdf5 file")

    summary = PortableExecution.validate_unsteady_results(bogus, flow, plan)

    assert summary["reason_codes"] == ["UNSTEADY_RESULTS_UNREADABLE"]
    assert "error" in summary


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    ("flow", "reason", "status"),
    [
        # The flow boundary is still integrated; rain is extra, unchecked inflow.
        ({"precipitation": "Enable"}, "UNSTEADY_INFLOW_PRECIPITATION_ENABLED", "partial"),
        ({"use_dss": "True"}, "UNSTEADY_INFLOW_FROM_DSS", "not_applicable"),
        ({"fixed_start": "True"}, "UNSTEADY_INFLOW_FIXED_START_TIME", "not_applicable"),
        ({"interval": "1MON"}, "UNSTEADY_INFLOW_INTERVAL_UNSUPPORTED", "not_applicable"),
    ],
)
def test_undeterminable_inflow_is_recorded_never_assumed(tmp_path, flow, reason, status):
    """Volume error still gates; the reconciliation says why it did not run."""
    summary = PortableExecution.validate_unsteady_results(*_files(tmp_path, **flow))

    assert summary["passed"]
    assert summary["inflow_reconciliation"]["status"] == status
    assert reason in summary["inflow_reconciliation"]["reasons"]


# A direct precipitation boundary on a 2D area: 0.5 in over the first hour,
# authored in the .u## with meteorology off (Precipitation Mode=Disable).
_PRECIPITATION_BOUNDARY = (
    "Boundary Location=                ,                ,        ,        ,"
    "                ,Area 1          ,                ,"
    "                                ,                                \n"
    "Interval=1HOUR\n"
    "Precipitation Hydrograph= 2 \n"
    "     0.5       0\n"
    "DSS Path=\n"
    "Use DSS=False\n"
    "Use Fixed Start Time=False\n"
    "Fixed Start Date/Time=,\n"
    "Is Critical Boundary=False\n"
    "Critical Boundary Flow=\n"
)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("precipitation", ["Disable", "Enable"])
@pytest.mark.parametrize("with_flow_boundary", [False, True])
def test_a_direct_precipitation_hydrograph_is_not_reconciled(
    tmp_path, precipitation, with_flow_boundary
):
    """Rain on a 2D area enters as boundary inflow but has no inline flow ordinates.

    HEC-RAS counts the rain in ``Total Boundary Flux of Water In`` even with
    ``Precipitation Mode=Disable``, so integrating only the flow hydrographs
    would report a false mismatch. The reconciliation is not applicable; the
    volume-error check still gates the result.
    """
    hdf, flow, plan = _files(tmp_path, precipitation=precipitation)
    if with_flow_boundary:
        flow.write_text(_flow_text(precipitation=precipitation) + _PRECIPITATION_BOUNDARY)
    else:
        lines = _flow_text(precipitation=precipitation).splitlines()
        header = lines[:3]
        footer = [line for line in lines if line.startswith(("Met Station", "Precipitation Mode"))]
        flow.write_text("\n".join(header) + "\n" + _PRECIPITATION_BOUNDARY + "\n".join(footer) + "\n")

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    assert "UNSTEADY_INFLOW_MISMATCH" not in summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    # With a flow boundary, that boundary is still checked as a lower bound.
    assert reconciliation["status"] == ("partial" if with_flow_boundary else "not_applicable")
    assert "UNSTEADY_INFLOW_PRECIPITATION_HYDROGRAPH" in reconciliation["reasons"]


@pytest.mark.synthetic_hdf_layout
def test_a_precipitation_hydrograph_does_not_mask_a_volume_error(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(_flow_text() + _PRECIPITATION_BOUNDARY)
    _result_hdf(hdf, **{"Error Percent": 5.0})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert not summary["passed"]
    assert summary["reason_codes"] == ["UNSTEADY_VOLUME_ERROR_EXCEEDED"]
    assert summary["inflow_reconciliation"]["status"] == "partial"


@pytest.mark.synthetic_hdf_layout
def test_an_empty_precipitation_hydrograph_still_reconciles_the_flow(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(
        _flow_text() + _PRECIPITATION_BOUNDARY.replace(
            "Precipitation Hydrograph= 2 \n     0.5       0", "Precipitation Hydrograph= 0 "
        )
    )

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    assert summary["inflow_reconciliation"]["status"] == "passed"

@pytest.mark.synthetic_hdf_layout
def test_a_hydrograph_shorter_than_the_run_is_not_reconciled(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    plan.write_text(_plan_text(end="01JAN2024,0300"))

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["inflow_reconciliation"]["status"] == "not_applicable"
    assert summary["inflow_reconciliation"]["reasons"] == [
        "UNSTEADY_INFLOW_HYDROGRAPH_SHORTER_THAN_RUN"
    ]


@pytest.mark.synthetic_hdf_layout
def test_si_volume_units_are_not_reconciled_against_cfs(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    _result_hdf(hdf, **{"Vol Accounting in": b"1000 m3"})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert "UNSTEADY_INFLOW_UNITS_UNSUPPORTED" in summary["inflow_reconciliation"]["reasons"]
    boundary, = summary["inflow_reconciliation"]["boundaries"]
    assert boundary["status"] == "not_checked"
    assert boundary["reasons"] == ["UNSTEADY_INFLOW_UNITS_UNSUPPORTED"]


# Normal-depth boundaries only: HEC-RAS writes a bare location with a friction
# slope, which adds no authored inflow.
_NORMAL_DEPTH_ONLY = "\n".join(
    [
        "Flow Title=normal depth only",
        "Program Version=6.60",
        "Use Restart= 0 ",
        _BOUNDARY,
        "Friction Slope=0.001",
        _BOUNDARY.replace("wb-1", "wb-2"),
        "Friction Slope=0.002",
        "",
    ]
)


@pytest.mark.synthetic_hdf_layout
def test_reported_inflow_with_no_integrated_hydrograph_is_not_reconciled(tmp_path):
    """Nothing was integrated, so an authored volume of zero is unknown, not measured.

    A plan whose inflow comes from a source the validator does not read used to
    fail a completed run with ``UNSTEADY_INFLOW_MISMATCH`` (0 authored against
    the reported inflow). The volume-error check still gates the result.
    """
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(_NORMAL_DEPTH_ONLY)

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "not_applicable"
    assert reconciliation["reasons"] == ["UNSTEADY_INFLOW_NO_HYDROGRAPHS_INTEGRATED"]
    assert reconciliation["hydrographs_integrated"] == 0
    assert reconciliation["authored_inflow_volume"] is None
    assert reconciliation["reported_inflow_volume"] == pytest.approx(8.264)

    _result_hdf(hdf, **{"Error Percent": 2.5})
    assert PortableExecution.validate_unsteady_results(hdf, flow, plan)["reason_codes"] == [
        "UNSTEADY_VOLUME_ERROR_EXCEEDED"
    ]


@pytest.mark.synthetic_hdf_layout
def test_no_inflow_boundaries_and_no_reported_inflow_still_reconcile(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(_NORMAL_DEPTH_ONLY)
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": 0.0})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    assert summary["inflow_reconciliation"]["status"] == "passed"


@pytest.mark.synthetic_hdf_layout
def test_a_dss_linked_precipitation_boundary_is_not_reconciled(tmp_path):
    """A DSS-linked rain boundary authors ``Precipitation Hydrograph= 0``."""
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(
        _NORMAL_DEPTH_ONLY
        + _PRECIPITATION_BOUNDARY.replace(
            "Precipitation Hydrograph= 2 \n     0.5       0", "Precipitation Hydrograph= 0 "
        ).replace("Use DSS=False", "Use DSS=True")
    )

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "not_applicable"
    assert reconciliation["reasons"] == ["UNSTEADY_INFLOW_PRECIPITATION_HYDROGRAPH"]


# --- the executor: one path, validator by plan type ---------------------------


def _bundle(tmp_path: Path, flow_suffix: str, stored_maps=None) -> Path:
    bundle = tmp_path / "bundle"
    source = bundle / "input" / "sample.prj"
    source.parent.mkdir(parents=True)
    source.write_text("Proj Title=sample\nCurrent Plan=p01\nPlan File=p01\n")
    (source.parent / "sample.p01").write_text(
        f"Plan Title=portable\nGeom File=g01\nFlow File={flow_suffix}\n"
        "Simulation Date=01JAN2024,0000,01JAN2024,0100\n"
    )
    (source.parent / "sample.g01").write_text("Geom Title=sample\n")
    (source.parent / f"sample.{flow_suffix}").write_text(_flow_text())
    request = RasExecutionRequest.create(
        execution_id="sample-001",
        request_directory=bundle,
        source_project_path="input/sample.prj",
        plan_number="1",
        output_directory="output/sample-001",
        ras_executable="/opt/hec-ras/Ras.exe",
        container_identity=OCI,
        preprocess_policy=PreprocessPolicy.REBUILD,
        timeout_seconds=60,
        stored_maps=stored_maps,
    )
    return request.write(bundle / "request.json")


def _patch_run(monkeypatch, flow_suffix: str, calls: dict) -> None:
    def initialize(self, project_folder, ras_exe_path, **kwargs):
        self.project_folder = Path(project_folder)
        self.project_name = "sample"
        self.prj_file = self.project_folder / "sample.prj"
        self.initialized = True
        self.plan_df = pd.DataFrame(
            [{"plan_number": "01", "Flow Path": self.project_folder / f"sample.{flow_suffix}"}]
        )

    def compute(plan_number, **kwargs):
        calls["compute"] = calls.get("compute", 0) + 1
        project = kwargs["ras_object"].project_folder
        # A rebuild must leave fresh preprocessing output, as HEC-RAS would.
        (project / "sample.c01").write_bytes(b"fresh-c")
        (project / "sample.p01.hdf").write_bytes(b"hdf")
        return ComputeResult(success=True)

    def steady(*args, **kwargs):
        calls["steady"] = calls.get("steady", 0) + 1
        return {"passed": True, "reason_codes": []}

    def unsteady(*args, **kwargs):
        calls["unsteady"] = calls.get("unsteady", 0) + 1
        return {"passed": True, "reason_codes": [], "flow_type": "unsteady"}

    monkeypatch.setattr(PortableExecution.RasPrj, "initialize", initialize)
    monkeypatch.setattr(PortableExecution.RasCmdr, "compute_plan", compute)
    monkeypatch.setattr(
        PortableExecution.HdfResultsPlan,
        "get_compute_messages_hdf_only",
        lambda path: "Complete Process",
    )
    monkeypatch.setattr(PortableExecution, "validate_steady_results", steady)
    monkeypatch.setattr(PortableExecution, "validate_unsteady_results", unsteady)


def test_an_unsteady_plan_runs_and_is_validated_as_unsteady(tmp_path, monkeypatch):
    """The gate that refused every non-steady plan is gone."""
    calls: dict = {}
    _patch_run(monkeypatch, "u01", calls)

    receipt = PortableExecution.execute_request(_bundle(tmp_path, "u01"))

    assert receipt.success, receipt.error
    assert receipt.solver_verified and receipt.hydraulic_validated
    assert calls == {"compute": 1, "unsteady": 1}
    assert receipt.compute_diagnostics["plan"] == {
        "flow_type": "unsteady",
        "flow_file": "sample.u01",
        "validator": "validate_unsteady_results",
    }
    import ras_commander

    assert receipt.compute_diagnostics["ras_commander_version"] == ras_commander.__version__


def test_a_steady_plan_still_runs_the_steady_validator(tmp_path, monkeypatch):
    calls: dict = {}
    _patch_run(monkeypatch, "f01", calls)

    receipt = PortableExecution.execute_request(_bundle(tmp_path, "f01"))

    assert receipt.success, receipt.error
    assert calls == {"compute": 1, "steady": 1}
    assert receipt.compute_diagnostics["plan"]["flow_type"] == "steady"
    assert receipt.compute_diagnostics["plan"]["validator"] == "validate_steady_results"


def test_an_unsupported_flow_file_fails_without_starting_the_solver(tmp_path, monkeypatch):
    calls: dict = {}
    _patch_run(monkeypatch, "q01", calls)

    receipt = PortableExecution.execute_request(_bundle(tmp_path, "q01"))

    assert not receipt.success
    assert "compute" not in calls
    assert "only steady (.f##) and unsteady (.u##)" in receipt.error
    assert receipt.compute_diagnostics["plan"]["flow_file"] == "sample.q01"


def test_stored_maps_on_an_unsteady_plan_are_refused_before_any_solve(tmp_path, monkeypatch):
    """Maps are generated at steady profiles; spending a solve first would waste it."""
    calls: dict = {}
    _patch_run(monkeypatch, "u01", calls)

    receipt = PortableExecution.execute_request(_bundle(tmp_path, "u01", stored_maps=MAPS))

    assert not receipt.success
    assert "compute" not in calls
    assert "Stored maps are supported only for steady plans" in receipt.error


def test_a_failed_unsteady_validation_names_the_plan_type(tmp_path, monkeypatch):
    calls: dict = {}
    _patch_run(monkeypatch, "u01", calls)
    monkeypatch.setattr(
        PortableExecution,
        "validate_unsteady_results",
        lambda *a, **k: {"passed": False, "reason_codes": ["UNSTEADY_VOLUME_ERROR_EXCEEDED"]},
    )

    receipt = PortableExecution.execute_request(_bundle(tmp_path, "u01"))

    assert not receipt.success
    assert receipt.solver_verified and not receipt.hydraulic_validated
    assert receipt.error.startswith("Unsteady results failed hydraulic validation")


# --- the Docker launcher ------------------------------------------------------


def test_docker_names_the_entrypoint_and_passes_security_options(tmp_path):
    """An image's own ENTRYPOINT would otherwise be prepended to the executor.

    Wine inside the image also needs AppArmor relaxed on some hosts; the
    launcher has to be able to say so.
    """
    path = _bundle(tmp_path, "u01")
    command = RasPortableDocker.build_execute_command(
        path, security_options=("apparmor=unconfined",)
    )

    image = "registry.example/hecras/any@sha256:" + "b" * 64
    assert command[command.index("--security-opt") + 1] == "apparmor=unconfined"
    entry = command.index("--entrypoint")
    assert command[entry + 1] == "python"
    assert command[entry + 2] == image
    assert command[entry + 3 : entry + 5] == ("-m", "ras_commander.remote.execute_request")
    assert command[-2:] == ("execute-request", "/job/request.json")


def test_docker_rejects_an_empty_security_option(tmp_path):
    with pytest.raises(ValueError, match="security options"):
        RasPortableDocker.build_execute_command(
            _bundle(tmp_path, "u01"), security_options=(" ",)
        )


def _write_geometry_hdf(path: Path, elevations) -> None:
    with h5py.File(path, "w") as handle:
        group = handle.create_group("Geometry/2D Flow Areas/Area")
        group.attrs["Terrain Filename"] = b"./Terrain/Terrain.hdf"
        group.create_dataset("Cells Minimum Elevation", data=elevations)
        group.create_dataset("Names", data=["a", "b"], dtype=h5py.string_dtype())


def _reuse_runtime(tmp_path: Path) -> tuple[Path, Path, Path]:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    project = runtime / "sample.prj"
    project.write_text("project")
    plan = runtime / "sample.p01"
    plan.write_text("Geom File=g01\n")
    geometry = runtime / "sample.g01.hdf"
    _write_geometry_hdf(geometry, [1.0, 2.0, 3.0])
    return project, plan, geometry


@pytest.mark.synthetic_hdf_layout
def test_reuse_accepts_geometry_hdf_rewritten_without_content_change(tmp_path):
    """HEC-RAS reopens a 2D geometry HDF read-write; only bookkeeping changes."""
    project, plan, geometry = _reuse_runtime(tmp_path)
    evidence, retained = PortableExecution._prepare_preprocessing(
        PreprocessPolicy.REUSE.value, project, plan
    )
    before = geometry.stat()
    _write_geometry_hdf(geometry, [1.0, 2.0, 3.0])
    os.utime(geometry, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))

    assert PortableExecution._complete_preprocessing_evidence(evidence, retained, 0)
    after = evidence["retained_artifacts_after"][0]
    assert after["mtime_ns"] != evidence["retained_artifacts_before"][0]["mtime_ns"]
    assert after["content_sha256"] == evidence["retained_artifacts_before"][0]["content_sha256"]
    assert evidence["retained_unchanged"] is True


@pytest.mark.synthetic_hdf_layout
def test_reuse_rejects_geometry_hdf_with_changed_content(tmp_path):
    project, plan, geometry = _reuse_runtime(tmp_path)
    evidence, retained = PortableExecution._prepare_preprocessing(
        PreprocessPolicy.REUSE.value, project, plan
    )
    _write_geometry_hdf(geometry, [1.0, 2.0, 3.5])

    assert not PortableExecution._complete_preprocessing_evidence(evidence, retained, 0)
    assert evidence["retained_unchanged"] is False


@pytest.mark.synthetic_hdf_layout
def test_hdf_content_digest_ignores_file_layout_but_not_attributes(tmp_path):
    first, second, third = (tmp_path / f"{n}.hdf" for n in "abc")
    _write_geometry_hdf(first, [1.0, 2.0])
    _write_geometry_hdf(second, [1.0, 2.0])
    _write_geometry_hdf(third, [1.0, 2.0])
    with h5py.File(third, "a") as handle:
        handle["Geometry/2D Flow Areas/Area"].attrs["Terrain Filename"] = b"../Terrain/Terrain.hdf"

    digest = PortableExecution._hdf_content_digest
    assert digest(first) == digest(second)
    assert digest(first) != digest(third)


@pytest.mark.synthetic_hdf_layout
def test_reuse_accepts_compiled_file_rewritten_with_identical_bytes(tmp_path):
    """HEC-RAS may rewrite the legacy c## file byte for byte on a 2D run."""
    project, plan, geometry = _reuse_runtime(tmp_path)
    compiled = project.parent / "sample.c01"
    compiled.write_bytes(b"compiled")
    evidence, retained = PortableExecution._prepare_preprocessing(
        PreprocessPolicy.REUSE.value, project, plan
    )
    before = compiled.stat()
    compiled.write_bytes(b"compiled")
    os.utime(compiled, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))

    assert PortableExecution._complete_preprocessing_evidence(evidence, retained, 0)
    methods = {item["path"]: item["content_method"] for item in evidence["retained_artifacts_after"]}
    assert methods == {"sample.c01": "bytes", "sample.g01.hdf": "hdf5-objects"}


def test_docker_refuses_a_bare_string_of_security_options(tmp_path):
    with pytest.raises(ValueError, match="sequence of options"):
        RasPortableDocker.build_execute_command(
            _bundle(tmp_path, "u01"), security_options="apparmor=unconfined"
        )


def test_unsteady_validator_is_a_top_level_export():
    import ras_commander

    assert ras_commander.validate_unsteady_results is PortableExecution.validate_unsteady_results


# --- per-boundary reconciliation -----------------------------------------------
# Blocks below follow the layout HEC-RAS writes to a .u## file. Every inflow the
# validator cannot compute is reported as not checked, never counted as zero.

_ACRE_FEET_100_CFS_1_H = 360000.0 / 43560.0  # 8.2645


def _block(location: str, *lines: str) -> str:
    return "\n".join([f"Boundary Location={location}", *lines, ""])


def _extra_boundaries(tmp_path, *blocks, reported, flow_kwargs=None):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(_flow_text(**(flow_kwargs or {})) + "".join(blocks))
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": reported})
    return PortableExecution.validate_unsteady_results(hdf, flow, plan)


_SA = "                ,                ,        ,        ,                ,Area 1          "
_DS = "Main            ,Lower           ,100     ,        ,                ,                "
_DSS_PRECIPITATION = _block(
    _SA,
    "Interval=15MIN",
    "Precipitation Hydrograph= 0 ",
    "DSS File=.\\Input\\basin.dss",
    "DSS Path=//AREA 1/PRECIP-EXCESS/01JAN2024/15MIN/RUN:1PCT/",
    "Use DSS=True",
    "Use Fixed Start Time=False",
    "Fixed Start Date/Time=,",
    "Is Critical Boundary=False",
    "Critical Boundary Flow=",
)
_NORMAL_DEPTH = _block(_DS, "Friction Slope=0.0008,0")


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("separator", ["\f", "\v", "\u2028", "\u2029"])
def test_flow_title_characters_do_not_shift_hydrograph_records(tmp_path, separator):
    hdf, flow, plan = _files(tmp_path)
    text = _flow_text().replace("firehose", f"fire{separator}hose")
    flow.write_bytes(text.encode("utf-8"))

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "passed"
    boundary, = reconciliation["boundaries"]
    assert boundary["line"] == 4
    assert boundary["authored_inflow_volume"] == pytest.approx(_ACRE_FEET_100_CFS_1_H)


@pytest.mark.synthetic_hdf_layout
def test_unreadable_window_only_blocks_boundaries_pending_integration(tmp_path):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(_flow_text() + _DSS_PRECIPITATION + _NORMAL_DEPTH)
    plan.write_text(_plan_text(end="01JAN2024,0000"))

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "not_applicable"
    inline, rain, outlet = reconciliation["boundaries"]
    assert inline["status"] == "not_checked"
    assert inline["reasons"] == ["UNSTEADY_INFLOW_SIMULATION_WINDOW_UNREADABLE"]
    assert rain["reasons"] == ["UNSTEADY_INFLOW_PRECIPITATION_HYDROGRAPH"]
    assert outlet["status"] == "no_inflow"
    assert outlet["reasons"] == []


@pytest.mark.synthetic_hdf_layout
def test_dss_precipitation_excess_as_the_only_inflow_is_not_checked(tmp_path):
    """A model whose only inflow is a DSS precipitation-excess hydrograph.

    HEC-RAS reports the rain as boundary inflow; the validator cannot compute
    it, so that boundary is not checked and the result passes on volume error.
    """
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(
        "Flow Title=rain only\nProgram Version=5.03\nUse Restart= 0 \n"
        + _DSS_PRECIPITATION
        + _NORMAL_DEPTH
        + "Met Point Raster Parameters=,,,,\nPrecipitation Mode=Disable\n"
    )
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": 1850.0})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "not_applicable"
    assert reconciliation["reasons"] == ["UNSTEADY_INFLOW_PRECIPITATION_HYDROGRAPH"]
    assert reconciliation["boundaries_not_checked"] == 1
    assert [(b["location"], b["type"], b["status"]) for b in reconciliation["boundaries"]] == [
        ("Area 1", "Precipitation Hydrograph", "not_checked"),
        ("Main,Lower,100", "Friction Slope", "no_inflow"),
    ]


@pytest.mark.synthetic_hdf_layout
def test_unchecked_inflow_does_not_hide_a_mismatch_on_checked_boundaries(tmp_path):
    """The checked boundaries alone injected more than HEC-RAS reports in total."""
    summary = _extra_boundaries(tmp_path, _DSS_PRECIPITATION, reported=4.0)

    assert not summary["passed"]
    assert summary["reason_codes"] == ["UNSTEADY_INFLOW_MISMATCH"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "failed"
    assert reconciliation["authored_inflow_volume"] == pytest.approx(_ACRE_FEET_100_CFS_1_H)
    assert reconciliation["boundaries_not_checked"] == 1


@pytest.mark.synthetic_hdf_layout
def test_unchecked_inflow_on_top_of_checked_boundaries_is_partial(tmp_path):
    summary = _extra_boundaries(tmp_path, _DSS_PRECIPITATION, reported=900.0)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "partial"
    assert reconciliation["hydrographs_integrated"] == 1
    checked = [b for b in reconciliation["boundaries"] if b["status"] == "checked"]
    assert [b["type"] for b in checked] == ["Flow Hydrograph"]
    assert checked[0]["authored_inflow_volume"] == pytest.approx(_ACRE_FEET_100_CFS_1_H)


@pytest.mark.synthetic_hdf_layout
def test_inline_uniform_lateral_inflow_is_integrated(tmp_path):
    """HEC-RAS writes ``Uniform Lateral Inflow Hydrograph=``; it was integrated as 0."""
    uniform = _block(
        "Main            ,Upper           ,900     ,500     ,                ,                ",
        "Interval=1HOUR",
        "Uniform Lateral Inflow Hydrograph= 2 ",
        "      50      50",
        "DSS Path=",
        "Use DSS=False",
        "Use Fixed Start Time=False",
    )
    summary = _extra_boundaries(tmp_path, uniform, reported=1.5 * _ACRE_FEET_100_CFS_1_H)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "passed"
    assert reconciliation["hydrographs_integrated"] == 2
    assert reconciliation["relative_difference"] < 1e-9


@pytest.mark.synthetic_hdf_layout
def test_a_flow_multiplier_leaves_that_boundary_unchecked(tmp_path):
    """``Flow Hydrograph QMult=`` scales the series HEC-RAS applies."""
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(
        _flow_text().replace(
            "Flow Hydrograph Slope= 0.001 ", "Flow Hydrograph QMult= 0.7 \nFlow Hydrograph Slope= 0.001 "
        )
    )
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": 0.7 * _ACRE_FEET_100_CFS_1_H})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "not_applicable"
    assert reconciliation["reasons"] == ["UNSTEADY_INFLOW_FLOW_MULTIPLIER"]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    ("minimum", "reported", "status"),
    [("150", 1.5 * _ACRE_FEET_100_CFS_1_H, "not_applicable"), ("50", _ACRE_FEET_100_CFS_1_H, "passed")],
)
def test_an_active_minimum_flow_leaves_that_boundary_unchecked(
    tmp_path, minimum, reported, status
):
    hdf, flow, plan = _files(tmp_path)
    flow.write_text(
        _flow_text().replace(
            "Flow Hydrograph Slope= 0.001 ",
            f"Flow Hydrograph QMin= {minimum} \nFlow Hydrograph Slope= 0.001 ",
        )
    )
    _result_hdf(hdf, **{"Total Boundary Flux of Water In": reported})

    summary = PortableExecution.validate_unsteady_results(hdf, flow, plan)

    assert summary["passed"], summary["reason_codes"]
    assert summary["inflow_reconciliation"]["status"] == status


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    ("block", "reason"),
    [
        (
            _block(_SA, "Interval=1HOUR", "Ground Water Interflow= 2 ", "     202     201",
                   "Use DSS=False"),
            "UNSTEADY_INFLOW_GROUNDWATER_INTERFLOW",
        ),
        (
            _block(_SA, "Interval=1HOUR", "Future Inflow Series= 2 ", "      10      10",
                   "Use DSS=False"),
            "UNSTEADY_INFLOW_UNRECOGNIZED_BOUNDARY",
        ),
    ],
    ids=["groundwater-interflow", "unrecognized-type"],
)
def test_other_inflow_sources_are_not_counted_as_zero(tmp_path, block, reason):
    summary = _extra_boundaries(tmp_path, block, reported=2 * _ACRE_FEET_100_CFS_1_H)

    assert summary["passed"], summary["reason_codes"]
    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "partial"
    assert reconciliation["reasons"] == [reason]


def test_inline_hydrograph_reader_returns_uniform_lateral_inflow(tmp_path):
    from ras_commander import RasUnsteady

    path = tmp_path / "m.u01"
    path.write_text(
        "Flow Title=x\n"
        + _block(
            "Main            ,Upper           ,900     ,500     ,                ,                ",
            "Interval=1HOUR",
            "Uniform Lateral Inflow Hydrograph= 3 ",
            "      10      20      30",
            "Use DSS=False",
        )
    )

    rows = RasUnsteady.get_inline_hydrograph_boundaries(path)

    assert list(rows["bc_type"]) == ["Uniform Lateral Inflow Hydrograph"]
    assert list(rows.iloc[0]["values"]) == [10.0, 20.0, 30.0]


@pytest.mark.synthetic_hdf_layout
def test_a_bare_boundary_location_adds_no_inflow(tmp_path):
    """HEC-RAS writes locations with no series assigned; they keep the check strict."""
    summary = _extra_boundaries(tmp_path, _block(_DS), reported=_ACRE_FEET_100_CFS_1_H)

    reconciliation = summary["inflow_reconciliation"]
    assert reconciliation["status"] == "passed"
    assert reconciliation["boundaries"][-1]["status"] == "no_inflow"
