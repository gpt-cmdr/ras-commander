"""Regression tests for solver-ready gridded precipitation preprocessing."""

import importlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import h5py
import pandas as pd
import pytest

raspreprocess_module = importlib.import_module("ras_commander.RasPreprocess")
RasPreprocess = raspreprocess_module.RasPreprocess


class _FakeRas:
    def __init__(self, project_folder: Path):
        self.project_folder = project_folder
        self.project_name = "fixture"
        self.ras_exe_path = project_folder / "Ras.exe"
        self.plan_df = pd.DataFrame(
            [{"plan_number": "01", "Geom File": "g03"}]
        )

    def check_initialized(self):
        return None


class _RunningProcess:
    pid = 12345
    returncode = None

    def poll(self):
        return self.returncode


class _ExitedProcess(_RunningProcess):
    returncode = 0


def _seed_project(tmp_path: Path, *, gridded: bool = True) -> _FakeRas:
    project = _FakeRas(tmp_path)
    project.ras_exe_path.write_bytes(b"fixture executable")
    (tmp_path / "fixture.prj").write_text(
        "Proj Title=fixture\n",
        encoding="utf-8",
    )
    (tmp_path / "fixture.g03").write_text("Geom Title=fixture\n", encoding="utf-8")
    (tmp_path / "fixture.p01").write_text(
        "Plan Title=fixture\nGeom File=g03\nFlow File=u02\n",
        encoding="utf-8",
    )
    mode = "Gridded" if gridded else "None"
    enabled = "Enable" if gridded else "Disable"
    (tmp_path / "fixture.u02").write_text(
        f"Precipitation Mode={enabled}\n"
        f"Met BC=Precipitation|Mode={mode}\n",
        encoding="utf-8",
    )
    return project


def _write_artifacts(folder: Path, *, materialized: bool) -> None:
    tmp_hdf = folder / "fixture.p01.tmp.hdf"
    with h5py.File(tmp_hdf, "w") as hdf:
        hdf.require_group("Event Conditions").attrs["Completed Successfully"] = True
        imported = hdf.require_group(
            "Event Conditions/Meteorology/Precipitation/Imported Raster Data"
        )
        imported.create_dataset("Values", data=[[0.0, 1.0]])
        if materialized:
            precipitation = hdf["Event Conditions/Meteorology/Precipitation"]
            precipitation.create_dataset("Values", data=[[0.0, 1.0]])
            precipitation.create_dataset("Timestamp", data=[0.0])
            geometry = hdf.require_group("Geometry")
            areas = geometry.require_group("2D Flow Areas")
            attributes = areas.create_dataset(
                "Attributes", shape=(1,), dtype=[("Name", "S32")]
            )
            attributes["Name"] = [b"Fixture Area"]
            areas.require_group("Fixture Area")
            geometry.require_group("GeomPreprocess").create_dataset(
                "Marker", data=[1]
            )
            mapping = precipitation.require_group(
                "2D Flow Areas/Fixture Area"
            )
            for name in RasPreprocess._GRIDDED_PRECIPITATION_INTERPOLATION_DATASETS:
                mapping.create_dataset(name, data=[1])
    (folder / "fixture.b01").write_bytes(b"ready")
    (folder / "fixture.x03").write_bytes(b"ready")


def _patch_launch(monkeypatch, monitor, process, terminated):
    monkeypatch.setattr(raspreprocess_module, "BcoMonitor", monitor)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        RasPreprocess,
        "_tcu_supervision_availability_error",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_process_tree",
        staticmethod(
            lambda child: (terminated.append(child), setattr(child, "returncode", 0))
        ),
    )


def test_plan_uses_gridded_precipitation_reads_active_unsteady_text(tmp_path):
    ras = _seed_project(tmp_path, gridded=True)
    assert RasPreprocess._plan_uses_gridded_precipitation(
        tmp_path / "fixture.p01",
        tmp_path,
        ras.project_name,
    )

    (tmp_path / "fixture.u02").write_text(
        "Precipitation Mode=Disable\n"
        "Met BC=Precipitation|Mode=Gridded\n",
        encoding="utf-8",
    )
    assert not RasPreprocess._plan_uses_gridded_precipitation(
        tmp_path / "fixture.p01",
        tmp_path,
        ras.project_name,
    )


def test_materialized_precipitation_requires_values_and_interpolation_mappings(tmp_path):
    _write_artifacts(tmp_path, materialized=False)
    ready, detail = RasPreprocess._validate_materialized_gridded_precipitation(
        tmp_path / "fixture.p01.tmp.hdf"
    )
    assert ready is False
    assert "Precipitation/Values" in detail
    assert "Precipitation/Timestamp" in detail

    _write_artifacts(tmp_path, materialized=True)
    ready, detail = RasPreprocess._validate_materialized_gridded_precipitation(
        tmp_path / "fixture.p01.tmp.hdf"
    )
    assert ready is True
    assert detail == "ready"


def test_materialized_precipitation_rejects_missing_per_area_mapping(tmp_path):
    _write_artifacts(tmp_path, materialized=True)
    with h5py.File(tmp_path / "fixture.p01.tmp.hdf", "a") as hdf:
        del hdf[
            "Event Conditions/Meteorology/Precipitation/2D Flow Areas/"
            "Fixture Area/Face Weights"
        ]

    ready, detail = RasPreprocess._validate_materialized_gridded_precipitation(
        tmp_path / "fixture.p01.tmp.hdf"
    )

    assert ready is False
    assert "Fixture Area/Face Weights" in detail


@pytest.mark.synthetic_hdf_layout
def test_completed_preprocessing_rejects_incomplete_geometry_tables(tmp_path):
    _write_artifacts(tmp_path, materialized=True)
    with h5py.File(tmp_path / "fixture.p01.tmp.hdf", "a") as hdf:
        hdf[
            "Geometry/2D Flow Areas/Fixture Area"
        ].create_dataset("Cells Volume Elevation Values", data=[[float("nan")]])

    ready, detail = RasPreprocess._validate_completed_gridded_preprocessing(
        tmp_path / "fixture.p01.tmp.hdf"
    )

    assert ready is False
    assert (
        "NaN in Geometry/2D Flow Areas/Fixture Area/Cells Volume Elevation Values"
        in detail
    )


def test_completed_preprocessing_rejects_hdf_changed_during_validation(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    apptainer_module = importlib.import_module("ras_commander.RasApptainer")

    def mutate_during_check(path, *, geom_preprocess):
        assert geom_preprocess is False
        with h5py.File(path, "a") as hdf:
            hdf.attrs["changed during validation"] = 1
        return []

    monkeypatch.setattr(
        apptainer_module,
        "check_solver_ready",
        mutate_during_check,
    )

    ready, detail = RasPreprocess._validate_completed_gridded_preprocessing(
        tmp_path / "fixture.p01.tmp.hdf"
    )

    assert ready is False
    assert "changed during solver-readiness validation" in detail


def test_unobserved_completepreprocess_never_authorizes_handoff_or_hdf_read(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    state = {}
    monotonic_values = iter((10.0, 12.0, 14.0))
    monkeypatch.setattr(
        raspreprocess_module.time,
        "monotonic",
        lambda: next(monotonic_values),
    )
    args = (
        tmp_path / "fixture.p01.tmp.hdf",
        tmp_path / "fixture.b01",
        tmp_path / "fixture.x03",
        state,
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: ()),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(lambda *_args: (_ for _ in ()).throw(AssertionError("HDF opened"))),
    )

    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert "writer_observation" not in state


@pytest.mark.parametrize("action", ["CompletePreProcess", "CompleteEventConditions"])
def test_completepreprocess_inventory_requires_exact_launch_owned_hdf(
    tmp_path,
    monkeypatch,
    action,
):
    import psutil

    tmp_hdf = tmp_path / "fixture.p01.tmp.hdf"

    class Candidate:
        def __init__(self, info):
            self.info = info

    candidates = [
        Candidate(
            {
                "pid": 101,
                "name": "RasProcess.exe",
                "cmdline": ["RasProcess.exe", action, str(tmp_hdf)],
                "create_time": 1001.0,
            }
        ),
        Candidate(
            {
                "pid": 102,
                "name": "RasProcess.exe",
                "cmdline": ["RasProcess.exe", action, tmp_hdf.name],
                "create_time": 1001.0,
            }
        ),
        Candidate(
            {
                "pid": 103,
                "name": "RasProcess.exe",
                "cmdline": ["RasProcess.exe", action, str(tmp_hdf)],
                "create_time": 900.0,
            }
        ),
        Candidate(
            {
                "pid": 104,
                "name": "RasProcess.exe",
                "cmdline": ["RasProcess.exe", "OtherAction", str(tmp_hdf)],
                "create_time": 1001.0,
            }
        ),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: candidates)

    assert RasPreprocess._active_complete_preprocess_writers(
        tmp_hdf, 1000.0
    ) == (101,)


def test_completepreprocess_handoff_waits_for_seen_writer_exit_and_stat_stability(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    state = {}
    writer_states = iter(((202,), (), (), ()))
    monotonic_values = iter((10.0, 10.0, 10.0, 10.0))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    monkeypatch.setattr(
        raspreprocess_module.time,
        "monotonic",
        lambda: next(monotonic_values),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_GRIDDED_PRECIPITATION_STABLE_SECONDS",
        0,
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(lambda *_args: (_ for _ in ()).throw(AssertionError("HDF opened"))),
    )
    args = (
        tmp_path / "fixture.p01.tmp.hdf",
        tmp_path / "fixture.b01",
        tmp_path / "fixture.x03",
        state,
    )

    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert state["writer_observation"] == "writer_quiescent"


def test_handoff_stops_once_seen_writer_ended_and_owned_solver_started(
    tmp_path,
    monkeypatch,
):
    """The solver's own writes keep artifacts busy; its start is the handoff signal."""
    _write_artifacts(tmp_path, materialized=True)
    state = {}
    writer_states = iter(((444,), (), ()))
    solver = iter((False, True))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(lambda *_args: (_ for _ in ()).throw(AssertionError("HDF opened"))),
    )
    args = (
        tmp_path / "fixture.p01.tmp.hdf",
        tmp_path / "fixture.b01",
        tmp_path / "fixture.x03",
        state,
    )

    # Writer active: never ready, and the solver probe is not consulted.
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: next(solver)
    )
    # Writer gone, solver not yet running: falls through to the quiescence wait.
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: next(solver)
    )
    # Writer gone and the owned solver started: ready immediately.
    assert RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: next(solver)
    )
    assert state["writer_observation"] == "solver_started"


def test_failed_writer_scan_does_not_forget_a_writer_already_seen(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    writer_states = iter(((448,), (-1,), ()))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    state = {}
    args = (tmp_path / "fixture.p01.tmp.hdf", tmp_path / "fixture.b01", tmp_path / "fixture.x03", state)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000.0)
    # The scan fails: never ready on that poll, but the observation survives.
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: True)
    assert state.get("completepreprocess_seen") is True
    assert RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: True)


def test_solver_start_hands_off_when_a_release_runs_no_separate_writer(
    tmp_path,
    monkeypatch,
):
    """HEC-RAS 6.1 never runs a separate CompletePreProcess writer."""
    _write_artifacts(tmp_path, materialized=True)
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: ()),
    )
    state = {}
    args = (tmp_path / "fixture.p01.tmp.hdf", tmp_path / "fixture.b01", tmp_path / "fixture.x03", state)
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: False)
    assert RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: True)
    assert state["writer_observation"] == "solver_started_no_writer_observed"


def test_solver_start_never_hands_off_while_a_writer_runs_or_the_scan_fails(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    writer_states = iter(((448,), (-1,)))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    state = {}
    args = (tmp_path / "fixture.p01.tmp.hdf", tmp_path / "fixture.b01", tmp_path / "fixture.x03", state)
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: True)
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0, solver_started=lambda: True)


def test_handoff_preserves_writer_observation_until_artifacts_arrive(
    tmp_path,
    monkeypatch,
):
    state = {}
    writer_states = iter(((202,), (), (), (), ()))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_GRIDDED_PRECIPITATION_STABLE_SECONDS",
        0,
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(lambda *_args: (_ for _ in ()).throw(AssertionError("HDF opened"))),
    )
    args = (
        tmp_path / "fixture.p01.tmp.hdf",
        tmp_path / "fixture.b01",
        tmp_path / "fixture.x03",
        state,
    )

    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert state["completepreprocess_seen"] is True
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )

    _write_artifacts(tmp_path, materialized=True)
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert not RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )
    assert RasPreprocess._completepreprocess_handoff_ready(
        *args, started_at=1000.0
    )


def test_preprocessing_readiness_refuses_live_gridded_hdf_inspection(
    tmp_path,
    monkeypatch,
):
    _write_artifacts(tmp_path, materialized=True)
    monkeypatch.setattr(
        RasPreprocess,
        "_unsteady_compute_started",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(lambda *_args: (_ for _ in ()).throw(AssertionError("HDF opened"))),
    )

    kwargs = {
        "root_pid": 12345,
        "tmp_hdf": tmp_path / "fixture.p01.tmp.hdf",
        "b_file": tmp_path / "fixture.b01",
        "x_file": tmp_path / "fixture.x03",
    }
    assert RasPreprocess._preprocessing_ready(
        **kwargs,
        require_materialized_gridded_precipitation=False,
    )
    assert not RasPreprocess._preprocessing_ready(
        **kwargs,
        require_materialized_gridded_precipitation=True,
    )


def test_bco_readiness_does_not_require_short_lived_solver_process(tmp_path):
    _write_artifacts(tmp_path, materialized=True)
    assert RasPreprocess._materialized_gridded_precipitation_ready(
        tmp_path / "fixture.p01.tmp.hdf",
        tmp_path / "fixture.b01",
        tmp_path / "fixture.x03",
        artifact_baseline={
            tmp_path / "fixture.p01.tmp.hdf": None,
            tmp_path / "fixture.b01": None,
            tmp_path / "fixture.x03": None,
        },
    )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("require_linux", [True, False])
def test_alternate_handoff_never_opens_hdf_while_writer_or_root_is_active(
    tmp_path,
    monkeypatch,
    require_linux,
):
    ras = _seed_project(tmp_path, gridded=True)
    process = _RunningProcess()
    terminated = []

    class Monitor:
        blocked_reason = None
        signal_source = None

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **kwargs):
            self.alternate_signal_condition = kwargs[
                "alternate_signal_condition"
            ]

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            assert self.alternate_signal_condition() is False
            if require_linux:
                assert self.alternate_signal_condition() is False
                assert self.alternate_signal_condition() is False
            # Native mode can stop after writer exit; every HDF read still
            # waits for owned cleanup and post-stop stat quiescence.
            detected = self.alternate_signal_condition()
            assert detected is True
            self.signal_source = "alternate"
            return detected

    _patch_launch(monkeypatch, Monitor, process, terminated)
    writer_states = iter(((202,), (), (), ()))
    monkeypatch.setattr(
        RasPreprocess,
        "_active_complete_preprocess_writers",
        staticmethod(lambda *_args: next(writer_states)),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_GRIDDED_PRECIPITATION_STABLE_SECONDS",
        0,
    )
    validate_materialized = RasPreprocess._validate_materialized_gridded_precipitation

    def completed_file_only(path):
        assert process.poll() is not None
        return validate_materialized(path)

    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(completed_file_only),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras,
        max_wait=60,
        clear_existing=False,
        fix_line_endings=False,
        require_linux_solver_ready=require_linux,
    )

    assert result.success is True
    assert (
        result.signal_source
        == "completepreprocess_writer_quiescent"
    )
    assert terminated == [process]


@pytest.mark.synthetic_hdf_layout
def test_bco_handoff_never_opens_hdf_before_owned_process_termination(
    tmp_path,
    monkeypatch,
):
    ras = _seed_project(tmp_path, gridded=True)
    process = _RunningProcess()
    terminated = []
    readiness_checks = []

    class Monitor:
        blocked_reason = None
        signal_source = "bco"

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    def ready(*_args, **_kwargs):
        readiness_checks.append(True)
        return True

    _patch_launch(monkeypatch, Monitor, process, terminated)
    validate_materialized = RasPreprocess._validate_materialized_gridded_precipitation

    def completed_file_only(path):
        assert process.poll() is not None
        return validate_materialized(path)

    monkeypatch.setattr(
        RasPreprocess,
        "_validate_materialized_gridded_precipitation",
        staticmethod(completed_file_only),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_completepreprocess_handoff_ready",
        staticmethod(ready),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras,
        max_wait=60,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is True
    assert (
        result.signal_source
        == "bco_completepreprocess_writer_quiescent"
    )
    assert readiness_checks == [True]
    assert terminated == [process]


def test_preprocess_rejects_imported_only_precipitation_payload(
    tmp_path,
    monkeypatch,
):
    ras = _seed_project(tmp_path, gridded=True)
    process = _RunningProcess()
    terminated = []

    class Monitor:
        blocked_reason = None
        signal_source = "alternate"

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=False)
            return True

    _patch_launch(monkeypatch, Monitor, process, terminated)

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras,
        max_wait=60,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is False
    assert (
        result.signal_source
        == "completepreprocess_writer_quiescent"
    )
    assert result.tmp_hdf_path == tmp_path / "fixture.p01.tmp.hdf"
    assert "Imported Raster Data alone is not solver-ready" in result.error
    assert "Precipitation/Values" in result.error
    assert terminated == [process]


@pytest.mark.synthetic_hdf_layout
def test_naturally_exited_launcher_still_cleans_exact_plan_residue(
    tmp_path,
    monkeypatch,
):
    ras = _seed_project(tmp_path, gridded=True)
    process = _ExitedProcess()
    terminated = []
    cleanup_calls = []

    class Monitor:
        blocked_reason = None
        signal_source = "alternate"

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    _patch_launch(monkeypatch, Monitor, process, terminated)

    def cleanup(**kwargs):
        cleanup_calls.append(kwargs)
        return (30220,), ()

    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_exact_preprocess_residue",
        staticmethod(cleanup),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras,
        max_wait=60,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is True
    assert terminated == []
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["project_file"] == tmp_path / "fixture.prj"
    assert cleanup_calls[0]["plan_file"] == tmp_path / "fixture.p01"
    assert cleanup_calls[0]["tmp_hdf"] == tmp_path / "fixture.p01.tmp.hdf"


def test_preprocess_fails_when_exact_plan_residue_survives_cleanup(
    tmp_path,
    monkeypatch,
):
    ras = _seed_project(tmp_path, gridded=True)
    process = _ExitedProcess()
    terminated = []

    class Monitor:
        blocked_reason = None
        signal_source = "alternate"

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    _patch_launch(monkeypatch, Monitor, process, terminated)
    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_exact_preprocess_residue",
        staticmethod(lambda **_kwargs: ((), (30220,))),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras,
        max_wait=60,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is False
    assert "remained active after cleanup: 30220" in result.error


@pytest.mark.synthetic_hdf_layout
def test_bco_handoff_finishes_quiescence_after_launcher_exits(tmp_path, monkeypatch):
    ras = _seed_project(tmp_path, gridded=True)
    process = _RunningProcess()
    terminated, checks = [], []

    class Monitor:
        blocked_reason = None
        signal_source = "bco"
        enable_detailed_logging = staticmethod(lambda _plan: True)
        def __init__(self, **_kwargs):
            pass
        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    def ready(*_args, **_kwargs):
        checks.append(True)
        process.returncode = 0
        return len(checks) >= 2

    _patch_launch(monkeypatch, Monitor, process, terminated)
    monkeypatch.setattr(RasPreprocess, "_completepreprocess_handoff_ready", staticmethod(ready))
    result = RasPreprocess.preprocess_plan(
        "01", ras_object=ras, max_wait=60, clear_existing=False, fix_line_endings=False,
    )
    assert result.success
    assert result.signal_source == "bco_completepreprocess_writer_quiescent"
    assert len(checks) == 2


def test_handoff_can_finish_after_fresh_final_consumes_temporary(tmp_path, monkeypatch):
    _write_artifacts(tmp_path, materialized=True)
    tmp = tmp_path / "fixture.p01.tmp.hdf"
    final = tmp_path / "fixture.p01.hdf"
    tmp.rename(final)
    state = {"completepreprocess_seen": True}
    monkeypatch.setattr(RasPreprocess, "_active_complete_preprocess_writers", staticmethod(lambda *_a: ()))
    monkeypatch.setattr(RasPreprocess, "_GRIDDED_PRECIPITATION_STABLE_SECONDS", 0)
    args = (tmp, tmp_path / "fixture.b01", tmp_path / "fixture.x03", state)
    baseline = {tmp: None, final: None}
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, artifact_baseline=baseline)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, artifact_baseline=baseline, allow_completed_hdf=True)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, artifact_baseline=baseline, allow_completed_hdf=True)
    assert RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, artifact_baseline=baseline, allow_completed_hdf=True)
    state.clear();state["completepreprocess_seen"] = True
    baseline[final] = RasPreprocess._artifact_state(final)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, artifact_baseline=baseline, allow_completed_hdf=True)


@pytest.mark.parametrize("exited", [False, True])
def test_tcu_scope_query_failure_only_blocks_a_running_launcher(monkeypatch, exited):
    polls = iter([None, 0 if exited else None])
    process = SimpleNamespace(pid=1234, poll=lambda: next(polls))
    failure = RasPreprocess._TCU_SUPERVISION_ERROR + " Detail: PID not found"
    monkeypatch.setattr(RasPreprocess, "_detect_first_run_tcu_dialog", staticmethod(lambda pid: failure))
    assert RasPreprocess._detect_running_tcu_dialog(process) == (None if exited else failure)


def test_detected_tcu_dialog_still_blocks_if_launcher_exits(monkeypatch):
    process = SimpleNamespace(pid=1234, poll=lambda: None)
    monkeypatch.setattr(RasPreprocess, "_detect_first_run_tcu_dialog", staticmethod(lambda pid: RasPreprocess._TCU_BLOCKING_ERROR))
    assert RasPreprocess._detect_running_tcu_dialog(process) == RasPreprocess._TCU_BLOCKING_ERROR


def test_transient_inventory_failure_preserves_observed_writer_but_blocks_handoff(tmp_path, monkeypatch):
    _write_artifacts(tmp_path, materialized=True)
    inventories = iter([(222,), (-1,), ()])
    monkeypatch.setattr(RasPreprocess, "_active_complete_preprocess_writers", staticmethod(lambda *a: next(inventories)))
    state = {}
    args = (tmp_path / "fixture.p01.tmp.hdf", tmp_path / "fixture.b01", tmp_path / "fixture.x03", state)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, defer_stat_quiescence=True)
    assert not RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, defer_stat_quiescence=True)
    assert state["completepreprocess_seen"] is True
    assert RasPreprocess._completepreprocess_handoff_ready(*args, started_at=1000, defer_stat_quiescence=True)


def _run_failed_handoff(tmp_path, monkeypatch, residue, *, launcher_running=True):
    """Drive preprocess_plan to a BCO handoff that fails on liveness."""
    ras = _seed_project(tmp_path, gridded=True)
    process = _RunningProcess()
    terminated, cleanup_calls = [], []

    class Monitor:
        blocked_reason = None
        signal_source = "bco"
        enable_detailed_logging = staticmethod(lambda _plan: True)

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    def failed_handoff(launched, _deadline, _ready, _alive, **_kwargs):
        if not launcher_running:
            launched.returncode = 0
        return False, (
            "HEC-RAS process inventory failed in 50 consecutive attempts"
        )

    def residue_cleanup(**kwargs):
        cleanup_calls.append(kwargs)
        return residue

    _patch_launch(monkeypatch, Monitor, process, terminated)
    monkeypatch.setattr(
        RasPreprocess,
        "_wait_for_bco_writer_handoff",
        staticmethod(failed_handoff),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_exact_preprocess_residue",
        staticmethod(residue_cleanup),
    )
    result = RasPreprocess.preprocess_plan(
        "01", ras_object=ras, max_wait=None, clear_existing=False,
        fix_line_endings=False,
    )
    return result, terminated, cleanup_calls


def test_failed_handoff_stops_exact_owned_residue(tmp_path, monkeypatch):
    result, terminated, cleanup_calls = _run_failed_handoff(
        tmp_path, monkeypatch, ((30220,), ()),
    )

    assert result.success is False
    assert result.signal_source == "launch_exited_without_handoff"
    assert result.shutdown_confirmed is True
    assert "50 consecutive attempts" in result.error
    assert "PREPROCESS_SHUTDOWN_UNCONFIRMED" not in result.error
    assert len(terminated) == 1
    # Cleanup is scoped to this exact launch.
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["project_file"] == tmp_path / "fixture.prj"
    assert cleanup_calls[0]["plan_file"] == tmp_path / "fixture.p01"
    assert cleanup_calls[0]["tmp_hdf"] == tmp_path / "fixture.p01.tmp.hdf"


def test_failed_handoff_after_launcher_exit_still_cleans_residue(
    tmp_path, monkeypatch,
):
    result, terminated, cleanup_calls = _run_failed_handoff(
        tmp_path, monkeypatch, ((), ()), launcher_running=False,
    )

    assert result.success is False
    assert result.shutdown_confirmed is True
    assert terminated == []
    assert len(cleanup_calls) == 1


@pytest.mark.parametrize(
    ("residue", "detail"),
    [
        (((), (-1,)), "process inventory failed"),
        (((), (30221,)), "surviving PIDs: 30221"),
    ],
)
def test_failed_handoff_reports_unproved_shutdown(
    tmp_path, monkeypatch, residue, detail,
):
    result, _terminated, cleanup_calls = _run_failed_handoff(
        tmp_path, monkeypatch, residue,
    )

    assert result.success is False
    assert result.shutdown_confirmed is False
    assert "PREPROCESS_SHUTDOWN_UNCONFIRMED" in result.error
    assert detail in result.error
    assert len(cleanup_calls) == 1


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("outcome", ["ready", "invalid", "timeout"])
def test_reference_line_repair_precedes_final_gridded_gate(tmp_path, monkeypatch, outcome):
    from ras_commander.geom import _reference_line_connectivity as connectivity

    ras = _seed_project(tmp_path, gridded=True)
    calls = []

    class Monitor:
        blocked_reason = None
        signal_source = "alternate"

        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            _write_artifacts(tmp_path, materialized=True)
            return True

    _patch_launch(monkeypatch, Monitor, _ExitedProcess(), [])
    monkeypatch.setattr(RasPreprocess, "_terminate_exact_preprocess_residue",
                        staticmethod(lambda **kwargs: ((), ())))
    monkeypatch.setattr(connectivity, "uses_guarded_wine_completion", lambda exe: True)

    def repair(path, geom, exe, *, timeout):
        assert timeout is not None
        calls.append("repair")
        if outcome == "timeout":
            raise TimeoutError("expired")
        return {"attempted": True, "after_errors": []}

    def validate(path):
        calls.append("readiness")
        return outcome == "ready", "invalid solver input"

    monkeypatch.setattr(connectivity, "complete_wine_reference_lines", repair)
    monkeypatch.setattr(RasPreprocess, "_validate_completed_gridded_preprocessing",
                        staticmethod(validate))

    result = RasPreprocess.preprocess_plan(
        "01", ras_object=ras, max_wait=60, clear_existing=False, fix_line_endings=False,
    )
    assert result.success is (outcome == "ready")
    assert result.timed_out is (outcome == "timeout")
    assert calls == (["repair"] if outcome == "timeout" else ["repair", "readiness"])
    if outcome == "timeout":
        assert "reference-line completion timed out" in result.error
    if outcome == "invalid":
        assert "invalid solver input" in result.error
