"""Completion regressions with real HDF inventories and controlled processes."""

import importlib
import os
import time
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander.geom.GeomPreprocessor import GeomPreprocessor as GP


def test_geometry_reference_uses_disk_instead_of_stale_plan_cache(tmp_path):
    plan = tmp_path / "Synthetic.p08"
    plan.write_text("Geom File=g02\n")
    obj = SimpleNamespace(
        check_initialized=lambda: None,
        plan_df=pd.DataFrame([{"plan_number": "08", "geometry_number": "01"}]),
    )
    assert GP._resolve_geometry_number(plan, "08", obj) == "02"


@pytest.mark.parametrize("reference", [None, "", "bad02", "g02.hdf", "g02extra"])
def test_missing_or_invalid_disk_geometry_never_uses_stale_cache(tmp_path, reference):
    plan = tmp_path / "Synthetic.p08"
    plan.write_text(
        "Plan Title=Synthetic\n"
        + (f"Geom File={reference}\n" if reference is not None else "")
    )
    obj = SimpleNamespace(
        check_initialized=lambda: None,
        plan_df=pd.DataFrame([{"plan_number": "08", "geometry_number": "01"}]),
    )
    with pytest.raises(ValueError, match="GEOMETRY_PLAN_REFERENCE_INVALID"):
        GP._resolve_geometry_number(plan, "08", obj)


def test_clear_geompre_targets_disk_geometry_and_ignores_plan_sidecars(tmp_path):
    plan = tmp_path / "Synthetic.p08"
    plan.write_text("Geom File=g02\n")
    (tmp_path / "Synthetic.p08.hdf").write_bytes(b"not a plan")
    paths = [tmp_path / f"Synthetic.c{n}" for n in ["01", "02", "08"]]
    for path in paths:
        path.write_bytes(b"cache")
    obj = SimpleNamespace(
        check_initialized=lambda: None,
        project_folder=tmp_path,
        plan_df=pd.DataFrame([{"plan_number": "08", "geometry_number": "01"}]),
        get_geom_entries=lambda: pd.DataFrame(),
    )
    GP.clear_geompre_files(ras_object=obj)
    assert paths[0].exists() and not paths[1].exists() and paths[2].exists()


def geometry(path):
    with h5py.File(path, "w") as handle:
        handle.attrs["File Type"] = "HEC-RAS Geometry"
        handle.create_dataset("Projection", data=np.bytes_("synthetic projected CRS"))
        mesh = handle.create_group("Geometry/2D Flow Areas")
        mesh.create_dataset("Attributes", data=[1])
        area = mesh.create_group("Synthetic")
        area.create_dataset("Cells Center Coordinate", data=[[1.0, 2.0]])
        area.create_dataset("Faces FacePoint Indexes", data=[[0, 1]])
        handle.create_dataset(
            "Geometry/Land Cover (Manning's n)/Calibration Table", data=[0.04]
        )
        handle["Geometry"].attrs["AutoUpdateParameters"] = True
    return path


def test_inventory_closes_its_handles_and_includes_auxiliary_objects(tmp_path):
    path = geometry(tmp_path / "Synthetic.g01.hdf")
    before = h5py.h5f.get_obj_count(types=h5py.h5f.OBJ_FILE)
    inventory = GP._geometry_hdf_inventory(path)
    assert inventory["Projection"]["kind"] == "dataset"
    assert "AutoUpdateParameters" in inventory["Geometry"]["attributes"]
    assert h5py.h5f.get_obj_count(types=h5py.h5f.OBJ_FILE) == before


def test_open_target_handle_is_rejected_without_closing_callers_file(tmp_path):
    path = geometry(tmp_path / "Synthetic.g01.hdf")
    with h5py.File(path, "r") as handle:
        with pytest.raises(RuntimeError, match="GEOMETRY_HDF_OPEN"):
            GP._require_closed_geometry_hdf(path)
        assert handle.id.valid
    GP._require_closed_geometry_hdf(path)


def test_unrelated_open_hdf_is_allowed(tmp_path):
    path = geometry(tmp_path / "Synthetic.g01.hdf")
    other = geometry(tmp_path / "Other.g01.hdf")
    with h5py.File(other, "r"):
        GP._require_closed_geometry_hdf(path)


@pytest.mark.synthetic_hdf_layout
def test_inventory_detects_lost_roughness_projection_and_attributes(tmp_path):
    path = geometry(tmp_path / "Synthetic.g01.hdf")
    expected = GP._geometry_hdf_inventory(path)
    with h5py.File(path, "r+") as handle:
        del handle["Projection"]
        del handle["Geometry/Land Cover (Manning's n)/Calibration Table"]
        del handle["Geometry"].attrs["AutoUpdateParameters"]
    actual = GP._geometry_hdf_inventory(path)
    assert GP._missing_geometry_inventory(expected, actual) == [
        "Geometry/Land Cover (Manning's n)/Calibration Table",
        "Geometry@AutoUpdateParameters",
        "Projection",
    ]
    assert GP._geometry_hdf_readiness(path, "unsteady_2d")[0]


def test_native_recomputation_can_change_values_and_add_objects(tmp_path):
    path = geometry(tmp_path / "Synthetic.g01.hdf")
    expected = GP._geometry_hdf_inventory(path)
    with h5py.File(path, "r+") as handle:
        handle["Geometry/2D Flow Areas/Synthetic/Cells Center Coordinate"][...] = [
            [3.0, 4.0]
        ]
        handle.create_dataset("Geometry/New native table", data=[2])
    assert (
        GP._missing_geometry_inventory(expected, GP._geometry_hdf_inventory(path)) == []
    )


def test_flow_start_and_quiet_geometry_do_not_end_monitor(tmp_path, monkeypatch):
    message = tmp_path / "Synthetic.bco01"
    message.write_text("Starting Unsteady Flow Computations")
    polls = iter([None, None, None, 0])
    process = SimpleNamespace(pid=os.getpid(), poll=lambda: next(polls))
    pauses = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    monkeypatch.setattr(
        GP, "_geometry_hdf_readiness", lambda *a, **k: pytest.fail("opened active HDF")
    )
    result = GP._monitor_compute_messages(
        process,
        [message],
        time.time(),
        60,
        ["Starting Unsteady Flow Computations"],
    )
    assert len(pauses) == 3
    assert result == {
        "signal_detected": "Starting Unsteady Flow Computations",
        "timed_out": False,
        "children": (),
        "errors": [],
    }


def test_monitor_timeout_is_not_readiness_success(tmp_path):
    process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    assert GP._monitor_compute_messages(process, [], time.time() - 2, 1, []) == {
        "signal_detected": None,
        "timed_out": True,
        "children": (),
        "errors": [],
    }


def project_run(
    tmp_path,
    monkeypatch,
    *,
    exit_code=0,
    remove=False,
    timeout=False,
    changed_reference=False,
    monitor_hook=None,
    launch_hook=None,
    use_watchdog=False,
    require_dialog_watchdog=False,
    owned_children=(),
    real_cleanup=False,
    messages="",
    write_products=True,
    geometry_text="Geom Title=Synthetic\n",
    clear_geompre=False,
    stdout="",
    verify_restoration=True,
    require_complete_products=False,
    max_wait=600,
    previous_process_inventory=(),
    clear_messages=True,
    keep_plan=False,
):
    module = importlib.import_module("ras_commander.geom.GeomPreprocessor")
    import psutil

    from ras_commander import RasPreprocess

    # This harness substitutes the launched process tree below. Its prior
    # process inventory must be equally isolated from the workstation.
    monkeypatch.setattr(RasPreprocess, "_preprocess_process_inventory", lambda: previous_process_inventory)

    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 1.0,
            is_running=lambda: True,
            children=lambda **kwargs: list(owned_children),
        ),
    )
    folder = tmp_path
    path = geometry(folder / "Synthetic.g01.hdf")
    (folder / "Synthetic.g01").write_text(geometry_text)
    plan = folder / "Synthetic.p01"
    if not (keep_plan and plan.exists()):
        plan.write_text("Geom File=g01\nRun UNet=-1\nRun HTab=0\n")
    original = plan.read_bytes()
    prj = folder / "Synthetic.prj"
    prj.write_text("Current Plan=p01\n")
    exe = folder / "Ras.exe"
    exe.touch()
    obj = SimpleNamespace(
        project_folder=folder,
        project_name="Synthetic",
        prj_file=prj,
        ras_exe_path=exe,
        check_initialized=lambda: None,
        get_geom_entries=lambda: pd.DataFrame(),
    )
    monkeypatch.setattr(GP, "_resolve_plan_path", lambda *args: plan)
    if changed_reference:
        references = iter(("01", "02"))
        monkeypatch.setattr(GP, "_resolve_geometry_number", lambda *args: next(references))
    monkeypatch.setattr(GP, "_resolve_flow_type", lambda *args: "unsteady_2d")
    monkeypatch.setattr(
        module.BcoMonitor, "enable_detailed_logging", lambda *args: None
    )
    monkeypatch.setattr(
        GP, "_read_compute_messages", lambda *args, **kwargs: ([], messages)
    )
    monkeypatch.setattr(GP, "_preprocessor_artifacts", lambda *args, **kwargs: [path])
    monkeypatch.setattr(
        GP, "_wait_for_preprocess_child", lambda **kwargs: {"timed_out": False}
    )
    monkeypatch.setattr(
        GP,
        "_monitor_compute_messages",
        monitor_hook
        or (lambda **kwargs: {"timed_out": timeout, "signal_detected": "Diagnostic"}),
    )
    killed = []

    def launch(*args, **kwargs):
        if launch_hook is not None:
            launch_hook()
        assert module.RasPlan.get_use_existing_ib_tables(plan) is False
        assert b"Run HTab= -1 " in plan.read_bytes()
        kwargs["stdout"].write(stdout.encode())
        kwargs["stdout"].flush()
        assert kwargs["shell"] is False
        assert kwargs["stdout"] is not module.subprocess.PIPE
        assert h5py.h5f.get_obj_count(types=h5py.h5f.OBJ_FILE) == 0
        if write_products:
            with h5py.File(path, "r+") as handle:
                handle.create_dataset("Geometry/GeomPreprocess/Native", data=[1])
        if remove:
            with h5py.File(path, "r+") as handle:
                del handle["Projection"]
        return SimpleNamespace(
            pid=12345,
            returncode=exit_code,
            poll=lambda: exit_code,
            wait=lambda *args, **kwargs: exit_code,
            kill=lambda: killed.append(12345),
        )

    monkeypatch.setattr(module.subprocess, "Popen", launch)
    if not real_cleanup:
        monkeypatch.setattr(
            GP,
            "_terminate_process_tree",
            lambda process, **kwargs: killed.append(process.pid),
        )
    result = GP.run_geometry_preprocessor(
        "01",
        ras_object=obj,
        dialog_watchdog=use_watchdog,
        require_dialog_watchdog=require_dialog_watchdog,
        clear_geompre=clear_geompre,
        require_complete_products=require_complete_products,
        max_wait=max_wait,
        clear_messages=clear_messages,
    )
    if verify_restoration:
        assert plan.read_bytes() == original
    return result, killed


def test_unqualified_structures_preserve_geometry_cache_before_launch(
    tmp_path, monkeypatch
):
    cache = tmp_path / "Synthetic.c01"
    cache.write_bytes(b"retained native cache")
    text = (
        "Storage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
        + "".join(f"{x:16.6f}{y:16.6f}" for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)])
        + "\nStorage Area Is2D=-1\nStorage Area 2D Points= 1\n"
        + f"{0.2:16.6f}{0.2:16.6f}\nConnection=Bridge,0,0\n"
    )
    result, killed = project_run(
        tmp_path,
        monkeypatch,
        geometry_text=text,
        clear_geompre=True,
        require_complete_products=True,
    )
    assert not result.success
    assert "GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED" in result.error
    assert cache.read_bytes() == b"retained native cache"
    assert killed == []


@pytest.mark.synthetic_hdf_layout
def test_default_structure_path_runs_without_claiming_qualified_products(
    tmp_path, monkeypatch
):
    text = (
        "Storage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
        + "".join(f"{x:16.6f}{y:16.6f}" for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)])
        + "\nStorage Area Is2D=-1\nStorage Area 2D Points= 1\n"
        + f"{0.2:16.6f}{0.2:16.6f}\nConnection=Bridge,0,0\n"
    )
    result, killed = project_run(
        tmp_path,
        monkeypatch,
        geometry_text=text,
        stdout="WRITE ATTR ERROR: ERROR: Geometry not found in WriteAttributePreCheck\n",
    )
    assert result.success and not killed
    contract = result.completion_contract
    assert contract["status"] == "not_qualified_for_structures"
    assert contract["reason_code"] == "GEOMETRY_COMPLETION_NOT_QUALIFIED_FOR_STRUCTURES"
    assert contract["products_complete"] is False
    assert contract["inputs_preserved"] is None
    assert contract["invalidated_products"] == []
    assert contract["lifecycle_verified"] is True and contract["plan_restored"] is True
    assert "WRITE ATTR ERROR" in result.stdout


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("lost", [True, False])
def test_structure_run_warns_about_lost_calibration_override(
    tmp_path, monkeypatch, caplog, lost
):
    """A lost override is a WARNING with 2D structures; an accepted rewrite is silent."""
    from ras_commander.geom._preprocess_contract import CALIBRATION

    dtype = [("Land Cover Name", "S32"), ("Base Manning's n Value", "f4"), ("Main Channel", "f4")]
    text = (
        "Storage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
        + "".join(f"{x:16.6f}{y:16.6f}" for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)])
        + "\nStorage Area Is2D=-1\nStorage Area 2D Points= 1\n"
        + f"{0.2:16.6f}{0.2:16.6f}\nConnection=Dam,0,0\n"
    )
    hdf = tmp_path / "Synthetic.g01.hdf"
    make_geometry = geometry

    def with_table(path):
        result = make_geometry(path)
        with h5py.File(path, "r+") as handle:
            handle.pop(CALIBRATION, None)
            handle[CALIBRATION] = np.array([(b"Shrub/Scrub", 0.08, 0.04)], dtype=dtype)
        return result

    def rewrite():
        values = (np.nan, np.nan) if lost else (0.08, 0.04)
        with h5py.File(hdf, "r+") as handle:
            del handle[CALIBRATION]
            handle[CALIBRATION] = np.array([(b"Shrub-Scrub", *values)], dtype=dtype)

    monkeypatch.setitem(globals(), "geometry", with_table)
    with caplog.at_level("WARNING"):
        result, _ = project_run(tmp_path, monkeypatch, geometry_text=text, launch_hook=rewrite)

    assert result.success, result.error
    contract = result.completion_contract
    assert contract["status"] == "not_qualified_for_structures"
    table = contract["calibration_table"]
    warned = [r.getMessage() for r in caplog.records if "calibration table" in r.getMessage()]
    if lost:
        assert table["status"] == "overrides_changed" and len(warned) == 1
        assert "override lost: Shrub/Scrub [Base Manning's n Value]" in warned[0]
        assert "override lost: Shrub/Scrub [Main Channel]" in warned[0]
    else:
        assert table["status"] == "equivalent_rewrite" and not warned


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "dataset", ["FacePoints Coordinate", "Cells Center Coordinate"]
)
def test_public_wrapper_rejects_translated_regenerated_mesh(
    tmp_path, monkeypatch, dataset
):
    import runpy
    from pathlib import Path

    helpers = runpy.run_path(
        str(Path(__file__).with_name("test_geom_preprocessor_contract.py"))
    )
    template = tmp_path / "template"
    template.mkdir()
    text, _, _ = helpers["fixture"](template)
    folder = tmp_path / "model"
    folder.mkdir()
    monkeypatch.setitem(
        project_run.__globals__,
        "geometry",
        lambda path: helpers["fixture"](path.parent)[1],
    )
    original_setattr = monkeypatch.setattr

    def intercept(target, name, value):
        if name == "_resolve_geometry_number":
            value = lambda *a: "01"
        if name == "Popen":
            launch = value

            def regenerate(*args, **kwargs):
                result = launch(*args, **kwargs)
                path = folder / "Synthetic.g01.hdf"
                with h5py.File(path, "r+") as hdf:
                    del hdf[helpers["AREA"] + "/Synthetic"]
                helpers["products"](path)
                with h5py.File(path, "r+") as hdf:
                    obj = hdf[helpers["AREA"] + "/Synthetic/" + dataset]
                    obj[...] = obj[()] + 1_000_000
                return result

            value = regenerate
        return original_setattr(target, name, value)

    monkeypatch.setattr = intercept
    result, killed = project_run(
        folder, monkeypatch, geometry_text=text.read_text(), write_products=False
    )
    assert not result.success and not killed
    assert "GEOMETRY_PRODUCTS_INCOMPLETE" in result.error
    assert result.completion_contract["inputs_preserved"] is True
    assert result.completion_contract["products_complete"] is False


@pytest.mark.synthetic_hdf_layout
def test_normal_exit_with_complete_inventory_never_kills(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch)
    assert result.success and result.return_code == 0
    assert result.missing_geometry_inventory == []
    assert killed == []
    assert result.completion_contract["lifecycle_verified"] is True
    assert result.completion_contract["plan_restored"] is True


@pytest.mark.synthetic_hdf_layout
def test_captured_native_error_rejects_complete_products_and_zero_exit(
    tmp_path, monkeypatch
):
    result, killed = project_run(
        tmp_path,
        monkeypatch,
        stdout="Error processing Precipitation data, exiting...\n",
    )
    assert not result.success and result.return_code == 0
    assert result.completion_contract["products_complete"] is True
    assert "Error processing Precipitation" in result.stdout
    assert "Precipitation" in result.error and result.error_count > 0
    assert not killed


@pytest.mark.synthetic_hdf_layout
def test_nonspatial_compute_profile_does_not_require_shapely(tmp_path, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "shapely", None)
    monkeypatch.setitem(sys.modules, "shapely.geometry", None)
    result, killed = project_run(
        tmp_path, monkeypatch, geometry_text="Geom Title=1D text\n"
    )
    assert result.success and result.return_code == 0
    assert not killed


@pytest.mark.parametrize("authored_2d", [False, True])
def test_failed_backup_invalidates_no_cache_messages_or_products(
    tmp_path, monkeypatch, authored_2d
):
    import shutil

    from test_geom_preprocessor_contract import fixture

    geometry_text = "Geom Title=Synthetic\n"
    if authored_2d:
        template = tmp_path / "template"
        template.mkdir()
        text, _, _ = fixture(template)
        geometry_text = text.read_text()
        monkeypatch.setitem(
            project_run.__globals__, "geometry", lambda _: fixture(tmp_path)[1]
        )

    cache = tmp_path / "Synthetic.c01"
    cache.write_bytes(b"original cache")
    message = tmp_path / "Synthetic.bco01"
    message.write_bytes(b"original messages")
    original_hdf = []

    def fail_backup(source, destination):
        original_hdf.append(source.read_bytes())
        raise OSError("injected backup failure")

    monkeypatch.setattr(shutil, "copy2", fail_backup)
    result, killed = project_run(
        tmp_path, monkeypatch, clear_geompre=True, geometry_text=geometry_text
    )
    assert not result.success and result.error == "injected backup failure"
    assert result.return_code is None and not killed
    assert cache.read_bytes() == b"original cache"
    assert message.read_bytes() == b"original messages"
    assert (tmp_path / "Synthetic.g01.hdf").read_bytes() == original_hdf[0]


def test_real_wrapper_restoration_failure_has_no_successful_lifecycle_proof(
    tmp_path, monkeypatch
):
    def fail_restore(path, original):
        assert path.read_bytes() != original
        raise RuntimeError("GEOMETRY_PLAN_RESTORE_FAILED: injected write failure")

    monkeypatch.setattr(GP, "_restore_plan_file", fail_restore)
    result, _ = project_run(tmp_path, monkeypatch, verify_restoration=False)
    assert not result.success and result.return_code == 0
    assert "GEOMETRY_PLAN_RESTORE_FAILED" in result.error
    assert result.completion_contract["lifecycle_verified"] is False
    assert result.completion_contract["plan_restored"] is False
    assert (
        tmp_path / "Synthetic.p01"
    ).read_bytes() != b"Geom File=g01\nRun UNet=-1\nRun HTab=0\n"


@pytest.mark.synthetic_hdf_layout
def test_native_precipitation_error_with_zero_launcher_exit_fails(
    tmp_path, monkeypatch
):
    result, killed = project_run(
        tmp_path,
        monkeypatch,
        messages="Error processing Precipitation data, exiting...",
    )
    assert not result.success and result.return_code == 0
    assert "Precipitation" in result.error
    assert not killed


def test_native_worker_override_is_local_and_hex_encoded(monkeypatch):
    monkeypatch.setenv("COMPlus_ThreadPool_ForceMaxWorkerThreads", "40")
    environment = GP._native_worker_environment(16)
    assert environment["COMPlus_ThreadPool_ForceMaxWorkerThreads"] == "10"
    assert environment["COMPlus_ThreadPool_ForceMinWorkerThreads"] == "10"
    assert os.environ["COMPlus_ThreadPool_ForceMaxWorkerThreads"] == "40"
    inherited = GP._native_worker_environment(None)
    assert (
        next(
            value
            for key, value in inherited.items()
            if key.casefold() == "complus_threadpool_forcemaxworkerthreads"
        )
        == "40"
    )
    assert (
        sum(
            key.casefold() == "complus_threadpool_forcemaxworkerthreads"
            for key in environment
        )
        == 1
    )


@pytest.mark.parametrize("workers", [0, -1, True, 1.5, "1"])
def test_invalid_native_worker_limit_fails_before_project_setup(workers):
    result = GP.run_geometry_preprocessor("01", native_worker_threads=workers)
    assert not result.success
    assert "GEOMETRY_PREPROCESS_INVALID_WORKERS" in result.error


@pytest.mark.synthetic_hdf_layout
def test_missing_geompreprocess_products_with_normal_exit_fails(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch, write_products=False)
    assert not result.success and result.return_code == 0
    assert result.missing_geometry_products == ["Geometry/GeomPreprocess"]
    assert "GEOMETRY_PRODUCTS_INCOMPLETE" in result.error
    assert not killed


def test_plan_reference_changed_during_setup_fails_before_launch(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch, changed_reference=True)
    assert not result.success and result.return_code is None
    assert "GEOMETRY_PLAN_REFERENCE_CHANGED" in result.error
    assert killed == []


@pytest.mark.synthetic_hdf_layout
def test_nonzero_exit_cannot_be_waived_by_diagnostic_signal(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch, exit_code=15)
    assert not result.success
    assert "exited with code 15" in result.error
    assert killed == []


@pytest.mark.synthetic_hdf_layout
def test_populated_mesh_with_inventory_loss_is_failure(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch, remove=True)
    assert not result.success
    assert result.missing_geometry_inventory == ["Projection"]
    assert "GEOMETRY_INPUT_CHANGED" in result.error
    assert killed == []


def test_timeout_fails_without_opening_postrun_hdf(tmp_path, monkeypatch):
    result, killed = project_run(tmp_path, monkeypatch, timeout=True)
    assert not result.success and result.timed_out
    assert "GEOMETRY_PREPROCESS_TIMEOUT" in result.error
    assert killed == [12345]


def test_monitor_exception_cleans_retained_orphan_before_restoring_plan(
    tmp_path, monkeypatch
):
    record, calls = child_record()
    original_kill = record["process"].kill

    def kill():
        assert "RunUNet=0" in (tmp_path / "Synthetic.p01").read_text().replace(" ", "")
        original_kill()

    record["process"].kill = kill
    inventory_calls = []
    inventory = GP._geometry_hdf_inventory

    def inspect(path):
        inventory_calls.append(path)
        return inventory(path)

    def monitor(**kwargs):
        assert kwargs["owned_registry"]["parent_identity"] == (12345, 1.0)
        kwargs["owned_registry"]["children"][record["identity"]] = record
        assert kwargs["process"].poll() == 0
        raise OSError(22, "diagnostic callback failed")

    monkeypatch.setattr(GP, "_geometry_hdf_inventory", inspect)
    result, killed = project_run(tmp_path, monkeypatch, monitor_hook=monitor)
    assert not result.success and result.return_code == 0
    assert result.plan_number == "01" and result.geometry_number == "01"
    assert result.command and result.flow_type == "unsteady_2d"
    assert "GEOMETRY_PROCESS_COMPLETION_UNVERIFIED" in result.error
    assert "diagnostic callback failed" in result.error
    assert killed == [12345] and calls == ["kill", "reap"]
    assert len(inventory_calls) == 1  # No postrun HDF read after uncertain completion.


def test_raw_cleanup_error_does_not_skip_remaining_owned_children():
    first, first_calls = child_record()
    second, second_calls = child_record()

    def broken():
        first_calls.append("kill")
        raise OSError(22, "invalid process handle")

    first["process"].kill = broken
    errors = GP._terminate_tracked_children((first, second))
    assert "invalid process handle" in errors[0]
    assert first_calls == ["kill"] and second_calls == ["kill", "reap"]


def test_tree_inspection_and_poll_errors_still_cancel_launcher(monkeypatch):
    import psutil

    def broken():
        raise OSError(22, "invalid process handle")

    parent = SimpleNamespace(
        is_running=lambda: True,
        create_time=lambda: 1.0,
        children=lambda **kwargs: broken(),
    )
    monkeypatch.setattr(psutil, "Process", lambda pid: parent)
    calls = []
    process = SimpleNamespace(
        pid=12345,
        poll=broken,
        kill=lambda: calls.append("kill"),
        wait=lambda **kwargs: calls.append("reap"),
    )
    errors = GP._terminate_process_tree(process, parent_identity=(12345, 1.0))
    assert calls == ["kill", "reap"]
    assert any("tree inspection" in error for error in errors)
    assert any("launcher inspection" in error for error in errors)


def test_reused_launcher_pid_does_not_enumerate_another_tree(monkeypatch):
    import psutil

    def unrelated_tree(**kwargs):
        pytest.fail("enumerated a reused launcher PID")

    parent = SimpleNamespace(
        is_running=lambda: True,
        create_time=lambda: 2.0,
        children=unrelated_tree,
    )
    monkeypatch.setattr(psutil, "Process", lambda pid: parent)
    process = SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda **kwargs: 0)
    assert GP._terminate_process_tree(process, (12345, 1.0)) == []


def test_missing_launcher_identity_is_explicit_cleanup_uncertainty():
    calls = []
    process = SimpleNamespace(
        pid=12345,
        poll=lambda: None,
        kill=lambda: calls.append("kill"),
        wait=lambda **kwargs: calls.append("reap"),
    )
    errors = GP._terminate_process_tree(process)
    assert calls == ["kill", "reap"]
    assert "launcher identity unavailable" in errors[0]


def test_watchdog_registration_error_keeps_launcher_identity(tmp_path, monkeypatch):
    module = importlib.import_module("ras_commander.RasDialogWatchdog")
    actions = []

    class BrokenWatchdog:
        def __init__(self, *args, **kwargs):
            # The preprocessor asks for an owned-only watchdog.
            assert kwargs.get("owned_only") is True

        def start(self):
            actions.append("start")

        def _is_running(self):
            return True

        def add_pid(self, pid):
            raise OSError(22, "watchdog registration failed")

        def stop(self):
            actions.append("stop")

    monkeypatch.setattr(module, "_WIN32", True)
    monkeypatch.setattr(module, "DialogWatchdog", BrokenWatchdog)
    record, child_calls = child_record()
    original_kill = record["process"].kill

    def kill_child():
        assert "RunUNet=0" in (tmp_path / "Synthetic.p01").read_text().replace(" ", "")
        original_kill()

    record["process"].kill = kill_child
    result, killed = project_run(
        tmp_path,
        monkeypatch,
        use_watchdog=True,
        exit_code=None,
        owned_children=(record["process"],),
        real_cleanup=True,
    )
    assert not result.success and result.return_code is None
    assert "GEOMETRY_PROCESS_COMPLETION_UNVERIFIED" in result.error
    assert "watchdog registration failed" in result.error
    assert killed == [12345] and actions == ["start", "stop"]
    assert child_calls == ["kill", "reap"]


def child_record(*, finished=False, exit_code=None, reused=False, kill_error=False):
    import psutil

    calls = []

    def kill():
        calls.append("kill")
        if kill_error:
            raise psutil.AccessDenied(54321)

    child = SimpleNamespace(
        pid=54321,
        create_time=lambda: 2.0 if reused else 1.0,
        is_running=lambda: not finished,
        name=lambda: "RasProcess.exe",
        cmdline=lambda: [
            "RasProcess.exe",
            "CompletePreProcess",
            "Synthetic.p01.tmp.hdf",
        ],
        kill=kill,
        wait=lambda **kwargs: calls.append("reap"),
    )
    return {
        "identity": (54321, 1.0),
        "process": child,
        "finished": finished,
        "exit_code": exit_code,
        "error": None,
    }, calls


def test_child_wait_ignores_quiet_file_until_child_exits(tmp_path, monkeypatch):
    record, calls = child_record()
    path = tmp_path / "Synthetic.p01.tmp.hdf"
    path.write_bytes(b"quiet file")
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])

    def complete(_seconds):
        record.update(finished=True, exit_code=0)

    monkeypatch.setattr(time, "sleep", complete)
    result = GP._wait_for_preprocess_child(path, time.time(), 60, (record,))
    assert not result["timed_out"] and result["errors"] == []
    assert result["saw_child"] and calls == []


def test_child_timeout_kills_only_retained_identity(tmp_path, monkeypatch):
    record, calls = child_record()
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 0, (record,)
    )
    assert result["timed_out"]
    assert calls == ["kill", "reap"]


def test_child_pid_reuse_is_never_signalled(tmp_path, monkeypatch):
    record, calls = child_record(reused=True)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 0, (record,)
    )
    assert result["timed_out"]
    assert calls == []


def test_process_query_denial_is_failure_and_cleans_owned_children(
    tmp_path, monkeypatch
):
    record, calls = child_record()

    def denied(path):
        raise RuntimeError("GEOMETRY_PROCESS_INSPECTION_FAILED")

    monkeypatch.setattr(GP, "_ras_processes_using_path", denied)
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, (record,)
    )
    assert "GEOMETRY_PROCESS_INSPECTION_FAILED" in result["errors"]
    assert calls == ["kill", "reap"]


def test_unknown_child_exit_status_is_failure(tmp_path, monkeypatch):
    record, calls = child_record(finished=True)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, (record,)
    )
    assert "exit status None" in result["errors"][0]
    assert calls == []


def test_child_cleanup_denial_is_retained(tmp_path, monkeypatch):
    record, calls = child_record(kill_error=True)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 0, (record,)
    )
    assert result["timed_out"]
    assert "owned child cleanup failed" in result["errors"][0]
    assert calls == ["kill"]


def test_child_wait_thread_timeout_is_reported_as_timeout(tmp_path, monkeypatch):
    # Portable psutil waiter (Wine/Linux); the Windows native-handle waiter
    # is covered by tests/test_geom_preprocessor_child_exit.py.
    monkeypatch.setattr(GP, "_NATIVE_EXIT_HANDLES", False)
    import threading

    import psutil

    class ImmediateThread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    def expired(**kwargs):
        raise psutil.TimeoutExpired(kwargs["timeout"], pid=54321)

    child = SimpleNamespace(
        pid=54321,
        create_time=lambda: 1.0,
        wait=expired,
        is_running=lambda: False,
    )
    monkeypatch.setattr(threading, "Thread", ImmediateThread)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    record = GP._watch_preprocess_child(child, time.monotonic())
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, (record,)
    )
    assert result["timed_out"]
    assert "timed out" in result["errors"][0]


def test_child_wait_raw_os_error_is_retained(monkeypatch):
    # Portable psutil waiter (Wine/Linux); the Windows native-handle waiter
    # is covered by tests/test_geom_preprocessor_child_exit.py.
    monkeypatch.setattr(GP, "_NATIVE_EXIT_HANDLES", False)
    import threading

    class ImmediateThread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    def broken(**kwargs):
        raise OSError(22, "invalid wait handle")

    child = SimpleNamespace(pid=123, create_time=lambda: 1.0, wait=broken)
    monkeypatch.setattr(threading, "Thread", ImmediateThread)
    record = GP._watch_preprocess_child(child, time.monotonic() + 60)
    assert record["finished"] and record["exit_code"] is None
    assert "invalid wait handle" in record["error"]


def test_monitor_role_os_error_retains_child_for_failure_cleanup(monkeypatch):
    import psutil

    record, calls = child_record()
    child = record["process"]
    parent = SimpleNamespace(create_time=lambda: 1.0, children=lambda **kwargs: [child])

    def broken(child):
        raise OSError(22, "invalid role-query handle")

    monkeypatch.setattr(psutil, "Process", lambda pid: parent)
    monkeypatch.setattr(GP, "_is_wine_display_child", broken)
    registry = {"children": {}, "parent_identity": None}
    result = GP._monitor_compute_messages(
        SimpleNamespace(pid=123, poll=lambda: None),
        [],
        time.time(),
        60,
        [],
        owned_registry=registry,
    )
    assert "invalid role-query handle" in result["errors"][0]
    assert registry["parent_identity"] == (123, 1.0)
    assert result["children"][0]["identity"] == record["identity"]
    assert GP._terminate_tracked_children(tuple(registry["children"].values())) == []
    assert calls == ["kill", "reap"]


def test_exact_path_query_os_error_cleans_retained_children(tmp_path, monkeypatch):
    record, calls = child_record()

    def broken(path):
        raise OSError(22, "invalid path-query handle")

    monkeypatch.setattr(GP, "_ras_processes_using_path", broken)
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, (record,)
    )
    assert "invalid path-query handle" in result["errors"][0]
    assert calls == ["kill", "reap"]


def test_inaccessible_process_name_fails_exact_path_scan(tmp_path, monkeypatch):
    import psutil

    def denied():
        raise psutil.AccessDenied(54321)

    monkeypatch.setattr(psutil, "process_iter", lambda: [SimpleNamespace(name=denied)])
    with pytest.raises(RuntimeError, match="GEOMETRY_PROCESS_INSPECTION_FAILED"):
        GP._ras_processes_using_path(tmp_path / "Synthetic.p01.tmp.hdf")


def test_plan_restoration_failure_is_explicit(tmp_path, monkeypatch):
    path = tmp_path / "Synthetic.p01"
    path.mkdir()
    with pytest.raises(RuntimeError, match="GEOMETRY_PLAN_RESTORE_FAILED"):
        GP._restore_plan_file(path, b"original")


def test_monitor_retains_geometry_writers_without_waiting_for_display_helpers(
    tmp_path, monkeypatch
):
    import psutil

    from ras_commander import _native_helper

    names = (
        "explorer.exe",
        "conhost.exe",
        "RasPlotDriver.exe",
        "RasProcess.exe",
        "PipeServer.exe",
        "UnknownWorker.exe",
    )
    arguments = (
        ["/desktop"],
        ["--server", "0x30", "--headless"],
        ["65670"],
        [],
        [],
        [],
    )
    children = [
        SimpleNamespace(
            pid=pid,
            name=lambda name=name: name,
            is_running=lambda: True,
            create_time=lambda: 1.0,
            cmdline=lambda name=name, args=args: [name, *args],
        )
        for pid, (name, args) in enumerate(zip(names, arguments), 1)
    ]
    monkeypatch.setattr(_native_helper, "_is_wine_helper_runtime", lambda: True)
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 1.0, children=lambda **kwargs: children
        ),
    )
    retained = []

    def watch(child, deadline):
        retained.append(child.name())
        return {"identity": (child.pid, 1.0)}

    monkeypatch.setattr(GP, "_watch_preprocess_child", watch)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    states = iter((None, 0))
    process = SimpleNamespace(pid=123, poll=lambda: next(states))
    result = GP._monitor_compute_messages(process, [], time.time(), 60, [])
    assert not result["timed_out"]
    assert retained == ["RasProcess.exe", "PipeServer.exe", "UnknownWorker.exe"]


def test_display_named_worker_with_file_argument_is_not_exempt(monkeypatch):
    from ras_commander import _native_helper

    monkeypatch.setattr(_native_helper, "_is_wine_helper_runtime", lambda: True)
    child = SimpleNamespace(
        name=lambda: "RasPlotDriver.exe",
        cmdline=lambda: ["RasPlotDriver.exe", "Synthetic.p01.tmp.hdf"],
    )
    assert not GP._is_wine_display_child(child)
    monkeypatch.setattr(_native_helper, "_is_wine_helper_runtime", lambda: False)
    child.cmdline = lambda: ["RasPlotDriver.exe", "65670"]
    assert not GP._is_wine_display_child(child)


def test_wine_invalid_name_handle_remains_an_unknown_worker(monkeypatch):
    from ras_commander import _native_helper

    monkeypatch.setattr(_native_helper, "_is_wine_helper_runtime", lambda: True)
    error = OSError("invalid handle")
    error.winerror = 6

    def unavailable():
        raise error

    child = SimpleNamespace(name=unavailable)
    assert not GP._is_wine_display_child(child)
    error.winerror = 5
    with pytest.raises(OSError, match="invalid handle"):
        GP._is_wine_display_child(child)


def test_monitor_reclassifies_initially_unknown_wine_display_child(monkeypatch):
    import psutil

    child = SimpleNamespace(pid=432, is_running=lambda: True, create_time=lambda: 1.0)
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 1.0, children=lambda **kw: [child]
        ),
    )
    roles = iter((False, True))
    monkeypatch.setattr(GP, "_is_wine_display_child", lambda child: next(roles))
    watched = []

    def watch(child, deadline):
        watched.append(child.pid)
        return {"identity": (child.pid, 1.0)}

    monkeypatch.setattr(GP, "_watch_preprocess_child", watch)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    states = iter((None, None, 0))
    result = GP._monitor_compute_messages(
        SimpleNamespace(pid=123, poll=lambda: next(states)), [], time.time(), 60, []
    )
    assert watched == [432]
    assert result["children"] == ()
    assert not result["errors"]


def test_last_launcher_poll_unknown_display_role_is_retried(tmp_path, monkeypatch):
    import psutil

    record, calls = child_record()
    child = record["process"]
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 1.0, children=lambda **kw: [child]
        ),
    )
    roles = iter((False, True))
    monkeypatch.setattr(GP, "_is_wine_display_child", lambda child: next(roles))
    monkeypatch.setattr(GP, "_watch_preprocess_child", lambda *args: record)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    states = iter((None, 0))
    monitored = GP._monitor_compute_messages(
        SimpleNamespace(pid=123, poll=lambda: next(states)), [], time.time(), 60, []
    )
    assert monitored["children"] == (record,)
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, monitored["children"]
    )
    assert not result["timed_out"] and not result["errors"]
    assert not result["saw_child"] and calls == []


def test_child_wait_does_not_classify_reused_pid_as_display(tmp_path, monkeypatch):
    record, calls = child_record(reused=True)
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])
    monkeypatch.setattr(
        GP, "_is_wine_display_child", lambda child: pytest.fail("queried reused pid")
    )
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 0, (record,)
    )
    assert result["timed_out"] and calls == []


def test_child_wait_role_query_failure_is_retained(tmp_path, monkeypatch):
    record, calls = child_record()
    monkeypatch.setattr(GP, "_ras_processes_using_path", lambda path: [])

    def denied(child):
        raise OSError("role query failed")

    monkeypatch.setattr(GP, "_is_wine_display_child", denied)
    result = GP._wait_for_preprocess_child(
        tmp_path / "Synthetic.p01.tmp.hdf", time.time(), 60, (record,)
    )
    assert result["errors"] == ["role query failed"]
    assert calls == ["kill", "reap"]


class _FailingProjectRestore:
    """A single-plan guard whose project restoration always fails."""

    applied = True

    def __init__(self, *args, **kwargs):
        self.owned_quiescent = None

    def apply(self):
        return None

    def restore(self, *, owned_quiescent=True, blocking_detail=""):
        self.owned_quiescent = owned_quiescent
        return SimpleNamespace(
            ok=False,
            detail=f"injected project restore failure {blocking_detail}".rstrip(),
        )

    def to_dict(self):
        return {"applied": True, "restored": False}


def _guard_project_restore(monkeypatch, *, engines_active):
    module = importlib.import_module("ras_commander.geom.GeomPreprocessor")
    monkeypatch.setattr(module, "single_plan_project_required", lambda **kwargs: True)
    monkeypatch.setattr(module, "SinglePlanProjectTransaction", _FailingProjectRestore)
    monkeypatch.setattr(
        module,
        "active_project_launches",
        lambda prj: (["Ras.exe PID 999"] if engines_active else [], True),
    )


def test_failed_project_restore_still_restores_plan_settings(tmp_path, monkeypatch):
    # Greptile #922: the project-restore raise skipped the plan restore, so
    # geometry_only left the plan's run flags disabled.
    _guard_project_restore(monkeypatch, engines_active=False)
    result, _ = project_run(tmp_path, monkeypatch)  # asserts the plan bytes
    assert not result.success
    assert "GEOMETRY_SINGLE_PLAN_RESTORE_FAILED" in result.error
    assert "injected project restore failure" in result.error
    assert result.completion_contract["plan_restored"] is True


def test_plan_restore_is_deferred_while_engines_remain_active(tmp_path, monkeypatch):
    _guard_project_restore(monkeypatch, engines_active=True)
    result, _ = project_run(tmp_path, monkeypatch, verify_restoration=False)
    assert not result.success
    assert "GEOMETRY_SINGLE_PLAN_RESTORE_FAILED" in result.error
    assert "Ras.exe PID 999" in result.error
    assert "GEOMETRY_PLAN_RESTORE_DEFERRED" in result.error
    assert result.completion_contract["plan_restored"] is False
    assert (
        tmp_path / "Synthetic.p01"
    ).read_bytes() != b"Geom File=g01\nRun UNet=-1\nRun HTab=0\n"


def test_deferred_plan_restore_keeps_the_original_for_the_next_run(tmp_path, monkeypatch):
    # CodeRabbit #924: a deferred restore kept the original plan bytes only
    # in memory. The next run read the plan with the temporary run flags as
    # its original and restored those, so the plan's settings were lost.
    plan = tmp_path / "Synthetic.p01"
    original = b"Geom File=g01\r\nRun UNet=-1\r\nRun HTab=0\r\nRun PostProcess=-1\r\n"
    plan.write_bytes(original)

    _guard_project_restore(monkeypatch, engines_active=True)
    deferred, _ = project_run(tmp_path, monkeypatch, verify_restoration=False, keep_plan=True)
    assert "GEOMETRY_PLAN_RESTORE_DEFERRED" in deferred.error
    assert plan.read_bytes() != original
    backup = Path(deferred.completion_contract["plan_backup_path"])
    assert backup.read_bytes() == original
    assert str(backup) in deferred.error

    # The engines exit; the next run puts the original plan back.
    _guard_project_restore(monkeypatch, engines_active=False)
    project_run(tmp_path, monkeypatch, verify_restoration=False, keep_plan=True)
    assert plan.read_bytes() == original
    assert not backup.exists()
    assert sorted(p.name for p in tmp_path.iterdir() if ".geompre-backup" in p.name) == []


def test_plan_backup_is_not_reused_after_the_plan_was_edited(tmp_path, monkeypatch):
    plan = tmp_path / "Synthetic.p01"
    original = b"Geom File=g01\r\nRun UNet=-1\r\nRun HTab=0\r\nRun PostProcess=-1\r\n"
    plan.write_bytes(original)
    _guard_project_restore(monkeypatch, engines_active=True)
    deferred, _ = project_run(tmp_path, monkeypatch, verify_restoration=False, keep_plan=True)
    backup = Path(deferred.completion_contract["plan_backup_path"])

    # The user rewrites the plan before the next run: that is the original now.
    edited = b"Geom File=g01\r\nRun UNet=0\r\nRun HTab=-1\r\nRun PostProcess=0\r\n"
    plan.write_bytes(edited)
    _guard_project_restore(monkeypatch, engines_active=False)
    project_run(tmp_path, monkeypatch, verify_restoration=False, keep_plan=True)
    assert plan.read_bytes() == edited
    assert not backup.exists()
    stale = [p for p in tmp_path.iterdir() if p.name.startswith(backup.name + ".stale-")]
    assert [p.read_bytes() for p in stale if p.suffix != ".json"] == [original]


def test_project_and_plan_restore_failures_are_both_reported(tmp_path, monkeypatch):
    _guard_project_restore(monkeypatch, engines_active=False)

    def fail_restore(path, original):
        raise OSError("injected plan write failure")

    monkeypatch.setattr(GP, "_restore_plan_file", fail_restore)
    result, _ = project_run(tmp_path, monkeypatch, verify_restoration=False)
    assert not result.success
    assert "GEOMETRY_SINGLE_PLAN_RESTORE_FAILED: injected project restore failure" in result.error
    assert "GEOMETRY_PLAN_RESTORE_FAILED: injected plan write failure" in result.error
    assert result.completion_contract["plan_restored"] is False


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("clear_messages", [True, False])
def test_previous_data_errors_report_does_not_fail_a_retry(
    tmp_path, monkeypatch, clear_messages
):
    # Greptile #922: with clear_messages=False a report left by a run seconds
    # earlier passed the modified_after tolerance and failed the retry.
    (tmp_path / "Synthetic.p01.data_errors.txt").write_text(
        'River: "R"   Reach: "A"   RS: 1      BR\n - rejected by the previous run\n',
        encoding="utf-8",
    )
    result, killed = project_run(tmp_path, monkeypatch, clear_messages=clear_messages)
    assert result.success, result.error
    assert result.data_errors == [] and result.data_errors_path is None
    assert not killed
