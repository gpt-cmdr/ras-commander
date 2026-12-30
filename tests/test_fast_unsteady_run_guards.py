"""Regression tests for the Rust engine's staging and publication guards.

They run ``RasFastUnsteady._compute`` on the real JunctionHydraulics example
with the CLI, native preprocessing and the solve replaced by doubles, so no
HEC-RAS or fast-unsteady executable runs.
"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import importlib

fu = importlib.import_module("ras_commander.RasFastUnsteady")
from ras_commander import RasCmdr, RasExamples, init_ras_project
from ras_commander.RasDialogWatchdog import DialogWatchdog, _DialogWatchdogRequiredError
from ras_commander.RasPreprocess import RasPreprocess
from ras_commander.RasUtils import RasUtils

PLAN = "04"


@pytest.fixture
def source(tmp_path, monkeypatch):
    project = RasExamples.extract_project(
        "JunctionHydraulics", output_path=tmp_path / "src"
    )
    ras = init_ras_project(project, "7.0", ras_object="new")
    cli = tmp_path / "fast-unsteady.exe"
    cli.write_bytes(b"not run")
    monkeypatch.setattr(fu, "_resolve_cli", lambda executable: cli)
    monkeypatch.setattr(fu, "_environment", lambda libm: (dict(os.environ), None))
    return ras


def _run(ras, dest_folder=None, overwrite_dest=False):
    return fu.RasFastUnsteady._compute(
        PLAN,
        ras,
        dest_folder,
        executable=None,
        intel_libm=None,
        num_cores=None,
        overwrite_dest=overwrite_dest,
        verify=False,
        max_runtime=None,
        dialog_watchdog=False,
    )


def _lock_name(ras):
    return f".{ras.project_name}.ras-commander-promotion.lock"


def _fake_pipeline(monkeypatch, *, during_solve=None):
    """Replace preprocessing, capabilities, the solve and HDF verification."""

    def preprocess(number, *, ras_object, **_kwargs):
        folder = Path(ras_object.project_folder)
        paths = []
        for suffix in ("tmp.hdf", "b04", "x04"):
            path = folder / f"{ras_object.project_name}.p{number}.{suffix}"
            path.write_bytes(b"bundle")
            paths.append(path)
        return SimpleNamespace(
            elapsed_seconds=0.1,
            signal_source="test",
            full_result_copied=False,
            tmp_hdf_path=paths[0],
            b_file_path=paths[1],
            x_file_path=paths[2],
            error=None,
        )

    def solve(argv, env, timeout, schema, ok_codes=(0,)):
        candidate = Path(argv[argv.index("--out") + 1])
        candidate.write_bytes(b"rust result")
        if during_solve is not None:
            during_solve()
        return {"verdict": "written", "solution": "computed"}

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(preprocess))
    monkeypatch.setattr(
        fu.RasFastUnsteady,
        "check_bundle",
        staticmethod(lambda *a, **k: {"verdict": "supported"}),
    )
    monkeypatch.setattr(fu, "_cli_json", solve)
    monkeypatch.setattr(fu, "_verify_output", lambda path: None)
    monkeypatch.setattr(
        RasCmdr,
        "inspect_plan_processes",
        staticmethod(
            lambda *a, **k: SimpleNamespace(
                complete=True, matched=[], to_dict=lambda: {}
            )
        ),
    )


def test_overwrite_refuses_a_destination_owned_by_another_run(source, tmp_path):
    destination = tmp_path / "dest"
    destination.mkdir()
    keep = destination / "other-run-input.txt"
    keep.write_text("in use", encoding="utf-8")
    other_lock = destination / _lock_name(source)
    other_lock.write_text("owned by another run", encoding="utf-8")

    result = _run(source, destination, overwrite_dest=True)

    assert result.success is False
    assert result.execution_details["failure_stage"] == "staging"
    assert "lock already exists" in result.execution_details["failure_detail"]
    assert keep.read_text(encoding="utf-8") == "in use"
    assert other_lock.read_text(encoding="utf-8") == "owned by another run"


def test_rust_compute_propagates_watchdog_refusal_from_native_preprocessing(
    source, monkeypatch
):
    _fake_pipeline(monkeypatch, during_solve=lambda: pytest.fail("launched the solver"))

    def refuse_preprocessing(*args, dialog_watchdog, require_dialog_watchdog, **kwargs):
        assert not dialog_watchdog
        assert require_dialog_watchdog
        raise _DialogWatchdogRequiredError("Watchdog required before HEC-RAS launch")

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(refuse_preprocessing))

    with pytest.raises(RuntimeError, match="Watchdog required before HEC-RAS launch"):
        RasCmdr.compute_plan(
            PLAN, ras_object=source, engine="rust", dialog_watchdog=False,
            require_dialog_watchdog=True,
        )


def test_destination_is_locked_before_clearing_and_released(
    source, tmp_path, monkeypatch
):
    destination = tmp_path / "dest"
    destination.mkdir()
    stale = destination / "stale.txt"
    stale.write_text("old", encoding="utf-8")
    seen = {}

    def preprocess(number, *, ras_object, **_kwargs):
        seen["locked"] = (destination / _lock_name(source)).is_file()
        seen["stale_removed"] = not stale.exists()
        raise RuntimeError("stop after staging")

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(preprocess))

    result = _run(source, destination, overwrite_dest=True)

    assert result.success is False
    assert seen == {"locked": True, "stale_removed": True}
    assert result.execution_details["publication_lock_released"] is True
    assert not (destination / _lock_name(source)).exists()


def test_in_place_run_refuses_to_publish_after_an_input_changed(
    source, monkeypatch
):
    plan_file = Path(source.project_folder) / f"{source.project_name}.p{PLAN}"
    result_hdf = plan_file.with_name(plan_file.name + ".hdf")
    before = result_hdf.read_bytes() if result_hdf.exists() else None

    def user_saves_plan():
        with plan_file.open("a", encoding="utf-8") as stream:
            stream.write("\n")

    _fake_pipeline(monkeypatch, during_solve=user_saves_plan)

    result = _run(source)

    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "publication"
    assert details["changed_inputs"] == [plan_file.name]
    assert details["publication_lock_released"] is True
    after = result_hdf.read_bytes() if result_hdf.exists() else None
    assert after == before


def test_in_place_publication_reports_the_time_of_each_phase(source, monkeypatch):
    _fake_pipeline(monkeypatch)
    details = _run(source).execution_details
    timings = details["publication_timings"]
    assert set(timings) == {
        "process_gate", "input_check", "transaction", "results_refresh"
    }
    assert 0 <= sum(timings.values()) <= details["post_solve_seconds"]


def test_in_place_publication_refreshes_plan_df(source, monkeypatch):
    _fake_pipeline(monkeypatch)

    def publish(number, *, source_primary, destination_folder, project_name, **_kw):
        target = Path(destination_folder) / f"{project_name}.p{number}.hdf"
        target.write_bytes(Path(source_primary).read_bytes())
        return True, {}

    monkeypatch.setattr(
        RasCmdr, "_publish_plan_artifacts_transaction", staticmethod(publish)
    )
    source.plan_df.loc[
        source.plan_df["plan_number"] == PLAN, "HDF_Results_Path"
    ] = None

    result = _run(source)

    assert result.success is True, result.execution_details
    row = source.plan_df.loc[source.plan_df["plan_number"] == PLAN].iloc[0]
    assert Path(row["HDF_Results_Path"]).name == f"{source.project_name}.p{PLAN}.hdf"


def test_paths_resolve_through_safe_resolve(source, tmp_path, monkeypatch):
    calls = []
    original = RasUtils.safe_resolve

    def spy(path):
        calls.append(Path(path))
        return original(path)

    monkeypatch.setattr(RasUtils, "safe_resolve", staticmethod(spy))
    monkeypatch.setattr(
        RasPreprocess,
        "preprocess_plan",
        staticmethod(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop"))),
    )

    _run(source, tmp_path / "dest")

    assert Path(source.project_folder) in calls
    assert tmp_path / "dest" in calls


def _alias(target, link):
    """Give ``target`` a second spelling, as a mapped drive gives a share."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("cannot create a directory alias on this host")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    return link


@pytest.fixture
def spelling_preserved(monkeypatch):
    """Keep path spellings, as ``safe_resolve`` does for a mapped drive."""
    monkeypatch.setattr(
        RasUtils, "safe_resolve", staticmethod(lambda path: Path(path).absolute())
    )


def _stop_at_preprocessing(monkeypatch, seen):
    def preprocess(number, *, ras_object, **_kwargs):
        seen["project_folder"] = Path(ras_object.project_folder)
        raise RuntimeError("stop at preprocessing")

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(preprocess))


def test_destination_that_is_the_source_under_another_spelling_runs_in_place(
    source, tmp_path, monkeypatch, spelling_preserved
):
    project = Path(source.project_folder)
    before = sorted(child.name for child in project.iterdir())
    alias = _alias(project, tmp_path / "alias")
    seen = {}
    _stop_at_preprocessing(monkeypatch, seen)

    result = _run(source, alias, overwrite_dest=True)

    assert result.execution_details["failure_stage"] == "preprocessing"
    assert sorted(child.name for child in project.iterdir()) == before
    # In place: preprocessing works on a disposable copy, never the source.
    assert seen["project_folder"].parent.name.startswith(".fu-")


@pytest.mark.parametrize("relation", ["contains_source", "inside_source"])
def test_destination_overlapping_the_source_by_identity_is_refused(
    source, tmp_path, monkeypatch, spelling_preserved, relation
):
    project = Path(source.project_folder)
    if relation == "inside_source":
        (project / "nested").mkdir()
        target = project / "nested"
    else:
        target = project.parent
    alias = _alias(target, tmp_path / "alias")
    before = sorted(path.name for path in project.rglob("*"))
    seen = {}
    _stop_at_preprocessing(monkeypatch, seen)

    result = _run(source, alias, overwrite_dest=True)

    assert result.execution_details["failure_stage"] == "staging"
    assert "separate" in result.execution_details["failure_detail"]
    assert sorted(path.name for path in project.rglob("*")) == before
    assert seen == {}


def test_owned_lock_is_excluded_when_spelled_differently(
    source, tmp_path, monkeypatch, spelling_preserved
):
    real = tmp_path / "real-dest"
    real.mkdir()
    alias = _alias(real, tmp_path / "alias")
    seen = {}
    _stop_at_preprocessing(monkeypatch, seen)

    # The lock helper resolves the alias, so its path differs in spelling
    # from the destination listing.
    result = _run(source, alias, overwrite_dest=False)

    assert result.execution_details["failure_stage"] == "preprocessing"
    assert "project_folder" in seen


def test_rejected_dialog_handle_is_not_remembered(monkeypatch):
    module = importlib.import_module("ras_commander.RasDialogWatchdog")

    monkeypatch.setattr(
        module,
        "win32gui",
        SimpleNamespace(GetWindowText=lambda hwnd: "Other dialog"),
        raising=False,
    )
    watchdog = DialogWatchdog(allowed_dialog=("HEC-RAS", "expected notice"))
    monkeypatch.setattr(watchdog, "_read_body", lambda hwnd: "unrelated")
    watchdog._seen_hwnds.add(101)

    watchdog._dismiss(101, 4321)

    assert 101 not in watchdog._seen_hwnds
    assert watchdog.dismissed == []


def test_bridge_acknowledgement_watches_only_the_launched_process(tmp_path, monkeypatch):
    import pandas as pd

    pre = importlib.import_module("ras_commander.RasPreprocess")
    watchdog_module = importlib.import_module("ras_commander.RasDialogWatchdog")
    created = []

    class Recorder:
        def __init__(self, pids=None, *args, **kwargs):
            self.pids = set(pids or ())
            created.append((self.pids, kwargs))

        def start(self):
            pass

        def _is_running(self):
            return True

        def add_pid(self, pid):
            self.pids.add(pid)

        def stop(self):
            pass

    process = SimpleNamespace(pid=1234, returncode=1)
    process.poll = lambda: process.returncode
    ras = SimpleNamespace(
        project_folder=tmp_path, project_name="fixture", ras_exe_path=tmp_path / "Ras.exe",
        plan_df=pd.DataFrame([{"plan_number": "01", "Geom File": "g03"}]),
        check_initialized=lambda: None,
    )
    for filename in ["fixture.prj", "fixture.p01", "fixture.g03", "Ras.exe"]:
        (tmp_path / filename).write_text("fixture")
    monkeypatch.setattr(RasPreprocess, "_plan_precipitation_mode", lambda *_a: "none")
    monkeypatch.setattr(RasPreprocess, "_missing_land_classification_files", lambda *_a: [])
    # The Windows-only supervision preflight would stop non-Windows hosts
    # before the launch this test inspects.
    monkeypatch.setattr(
        RasPreprocess, "_tcu_supervision_availability_error", staticmethod(lambda: None)
    )
    monkeypatch.setattr(pre.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(RasPreprocess, "_terminate_process_tree", lambda _p: None)
    monkeypatch.setattr(watchdog_module, "_WIN32", True)
    monkeypatch.setattr(watchdog_module, "DialogWatchdog", Recorder)

    class Monitor:
        blocked_reason = None
        signal_source = None
        enable_detailed_logging = staticmethod(lambda _plan: True)

        def __init__(self, **_kwargs):
            pass

        def monitor_until_signal(self, _process):
            return False

    monkeypatch.setattr(pre, "BcoMonitor", Monitor)
    RasPreprocess.preprocess_plan(
        "01", ras_object=ras, clear_existing=False, acknowledge_bridge_reprocess=True
    )

    # One watchdog for the launch: the #916 owned-only watchdog also answers
    # the bridge notice; no second watchdog is created.
    assert len(created) == 1
    pids, kwargs = created[0]
    assert pids == {1234}
    assert kwargs["owned_only"] is True
    assert kwargs["allowed_dialog"] == pre._BRIDGE_REPROCESS_DIALOG
    assert kwargs["dismiss_others"] is True


def test_owned_allowed_dialog_watchdog_keeps_both_filters():
    watchdog = DialogWatchdog(owned_only=True, allowed_dialog=("HEC-RAS", "expected notice"))

    assert watchdog.owned_only is True
    assert watchdog._allowed_dialog == ("HEC-RAS", "expected notice")


def _geometry_hdf(ras):
    """The plan's geometry HDF, created when the example ships without one."""
    path = next(
        path
        for path in fu._source_input_paths(ras, PLAN)
        if path.name.lower().endswith(".hdf")
    )
    if not path.exists():
        path.write_bytes(b"geometry A")
    return path


def test_geometry_hdf_replaced_with_same_size_and_mtime_is_not_published(
    source, monkeypatch
):
    geometry = _geometry_hdf(source)
    plan_file = Path(source.project_folder) / f"{source.project_name}.p{PLAN}"
    result_hdf = plan_file.with_name(plan_file.name + ".hdf")
    before = result_hdf.read_bytes() if result_hdf.exists() else None

    def replace_geometry():
        stat = geometry.stat()
        content = geometry.read_bytes()
        geometry.write_bytes(bytes(b ^ 0xFF for b in content[:1]) + content[1:])
        os.utime(geometry, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert geometry.stat().st_size == stat.st_size
        assert geometry.stat().st_mtime_ns == stat.st_mtime_ns

    _fake_pipeline(monkeypatch, during_solve=replace_geometry)

    result = _run(source)

    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "publication"
    assert details["changed_inputs"] == [geometry.name]
    after = result_hdf.read_bytes() if result_hdf.exists() else None
    assert after == before


def test_input_changed_and_restored_around_the_copy_is_refused(
    source, monkeypatch
):
    plan_file = Path(source.project_folder) / f"{source.project_name}.p{PLAN}"
    original_text = plan_file.read_bytes()
    copy_project = fu._copy_project
    solved = []

    def copy_edited_plan(ras, destination, **kwargs):
        plan_file.write_bytes(original_text + b"\n")
        try:
            return copy_project(ras, destination, **kwargs)
        finally:
            plan_file.write_bytes(original_text)

    monkeypatch.setattr(fu, "_copy_project", copy_edited_plan)
    _fake_pipeline(monkeypatch, during_solve=lambda: solved.append(True))

    result = _run(source)

    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "staging"
    assert details["changed_inputs"] == [plan_file.name]
    assert solved == []


def test_in_place_run_does_not_copy_the_results_of_other_plans(
    source, tmp_path, monkeypatch
):
    folder = Path(source.project_folder)
    name = source.project_name
    results = {plan: folder / f"{name}.p{plan}.hdf" for plan in ("91", "92")}
    for path in results.values():
        path.write_bytes(b"result of another plan")
    unrelated = folder / "Other.p91.hdf"
    unrelated.write_bytes(b"not a result of this project")
    # The plan starts from the water surface of plan 92, so it reads that result.
    flow = next(p for p in fu._source_input_paths(source, PLAN) if ".u" in p.suffix)
    with flow.open("a", encoding="utf-8") as stream:
        stream.write(f"Prior WS Filename={name}.p92\n")
    copied = []
    copy_project = fu._copy_project

    def record_copy(ras, destination, **kwargs):
        project = copy_project(ras, destination, **kwargs)
        copied.append({path.name for path in Path(destination).iterdir()})
        return project

    monkeypatch.setattr(fu, "_copy_project", record_copy)
    _fake_pipeline(monkeypatch)

    assert _run(source).success is True
    assert _run(source, tmp_path / "dest").success is True

    in_place, separate = copied
    assert results["91"].name not in in_place
    assert {results["92"].name, unrelated.name, flow.name} <= in_place
    # A separate destination is a complete copy of the project.
    assert {results["91"].name, results["92"].name} <= separate
    assert all(p.read_bytes() == b"result of another plan" for p in results.values())


def test_overwrite_refuses_a_destination_locked_for_another_project(
    source, tmp_path
):
    destination = tmp_path / "dest"
    destination.mkdir()
    keep = destination / "other-project-input.txt"
    keep.write_text("in use", encoding="utf-8")
    other_lock = destination / ".OtherProject.ras-commander-promotion.lock"
    other_lock.write_text("owned by another project's run", encoding="utf-8")

    result = _run(source, destination, overwrite_dest=True)

    assert result.success is False
    details = result.execution_details
    assert details["failure_stage"] == "staging"
    assert "in use by another run" in details["failure_detail"]
    assert keep.read_text(encoding="utf-8") == "in use"
    assert other_lock.exists()
    assert not (destination / _lock_name(source)).exists()


@pytest.mark.parametrize("num_cores", [-1, 1.5, True])
def test_invalid_num_cores_fails_before_the_destination_is_cleared(
    source, tmp_path, num_cores
):
    destination = tmp_path / "dest"
    destination.mkdir()
    stale = destination / "previous-result.txt"
    stale.write_text("keep", encoding="utf-8")

    result = fu.RasFastUnsteady._compute(
        PLAN,
        source,
        destination,
        executable=None,
        intel_libm=None,
        num_cores=num_cores,
        overwrite_dest=True,
        verify=False,
        max_runtime=None,
        dialog_watchdog=False,
    )

    assert result.success is False
    assert result.execution_details["failure_stage"] == "configuration"
    assert "num_cores" in result.execution_details["failure_detail"]
    assert stale.read_text(encoding="utf-8") == "keep"


def _rust_output(path, populate):
    import h5py

    with h5py.File(path, "w") as hdf:
        group = hdf.create_group(fu._UNSTEADY)
        group.attrs[fu._PRODUCER] = "fast-unsteady"
        series = hdf.create_group(fu._BASE_SERIES)
        series["Time"] = [0.0, 1.0]
        if populate:
            series["Cross Sections/Water Surface"] = [[1.0, 2.0], [1.5, 2.5]]
        else:
            series.create_group("Cross Sections")


def test_verification_requires_populated_rust_results(tmp_path):
    empty = tmp_path / "empty.hdf"
    _rust_output(empty, populate=False)
    with pytest.raises(ValueError, match="populated"):
        fu._verify_output(empty)

    populated = tmp_path / "populated.hdf"
    _rust_output(populated, populate=True)
    fu._verify_output(populated)
