"""compute_parallel raises its documented pre-flight errors.

Errors raised before any worker starts (a non-empty ``dest_folder`` without
``overwrite_dest``, an unusable destination or worker folder, an invalid plan
filter) used to be caught by the outer ``except Exception`` and turned into an
empty ``ComputeParallelResult``. A caller looping over ``results.items()`` then
saw zero failures. These tests run without HEC-RAS.
"""

from pathlib import Path

import pytest

from ras_commander.ComputeResults import ComputeResult

from test_rascmdr_plan_number_normalization import (  # noqa: F401
    FakeRasProject,
    RasCmdr,
    _complete_destination_promotion_gate,  # autouse
    _seed_parallel_project,
    fake_init_ras_project,
    rascmdr_module,
)


@pytest.fixture
def parallel_setup(monkeypatch, tmp_path):
    project_folder = tmp_path / "parallel-project"
    project_folder.mkdir()
    _seed_parallel_project(project_folder)
    ras_object = FakeRasProject(
        project_folder=project_folder, plan_numbers=["01", "02"]
    )
    computed = []

    def fake_compute_plan(plan_number, **kwargs):
        computed.append(plan_number)
        worker_folder = Path(kwargs["ras_object"].project_folder)
        (worker_folder / f"TestProject.p{plan_number}.hdf").write_text(
            f"fresh hdf {plan_number}\n", encoding="utf-8"
        )
        return ComputeResult(success=True)

    monkeypatch.setattr(rascmdr_module, "RasPrj", FakeRasProject)
    monkeypatch.setattr(rascmdr_module, "init_ras_project", fake_init_ras_project)
    monkeypatch.setattr(rascmdr_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(fake_compute_plan))
    return tmp_path, project_folder, ras_object, computed


def test_non_empty_dest_folder_without_overwrite_raises(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    dest_folder = tmp_path / "results"
    dest_folder.mkdir()
    keep = dest_folder / "keep.txt"
    keep.write_text("existing\n", encoding="utf-8")

    with pytest.raises(ValueError, match="exists and is not empty"):
        RasCmdr.compute_parallel(
            plan_number=["01", "02"],
            max_workers=2,
            ras_object=ras_object,
            dest_folder=dest_folder,
            overwrite_dest=False,
        )

    assert computed == []
    assert keep.read_text(encoding="utf-8") == "existing\n"
    assert sorted(p.name for p in dest_folder.iterdir()) == ["keep.txt"]


def test_overwrite_dest_true_replaces_non_empty_dest_folder(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    dest_folder = tmp_path / "results"
    dest_folder.mkdir()
    (dest_folder / "stale.txt").write_text("old\n", encoding="utf-8")

    result = RasCmdr.compute_parallel(
        plan_number=["01", "02"],
        max_workers=2,
        ras_object=ras_object,
        dest_folder=dest_folder,
        overwrite_dest=True,
    )

    assert result.execution_results == {"01": True, "02": True}
    assert sorted(computed) == ["01", "02"]
    assert not (dest_folder / "stale.txt").exists()
    assert (dest_folder / "TestProject.p01.hdf").read_text(encoding="utf-8") == (
        "fresh hdf 01\n"
    )


def test_empty_existing_dest_folder_is_accepted(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    dest_folder = tmp_path / "results"
    dest_folder.mkdir()

    result = RasCmdr.compute_parallel(
        plan_number=["01", "02"],
        max_workers=2,
        ras_object=ras_object,
        dest_folder=dest_folder,
        overwrite_dest=False,
    )

    assert result.execution_results == {"01": True, "02": True}
    assert (dest_folder / "TestProject.p02.hdf").is_file()


def test_new_dest_folder_is_accepted(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    dest_folder = tmp_path / "does-not-exist-yet"

    result = RasCmdr.compute_parallel(
        plan_number=["01", "02"],
        max_workers=2,
        ras_object=ras_object,
        dest_folder=dest_folder,
    )

    assert result.execution_results == {"01": True, "02": True}
    assert (dest_folder / "TestProject.p01.hdf").is_file()


def test_dest_folder_equal_to_project_folder_raises(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup

    with pytest.raises(ValueError, match="is the active project folder"):
        RasCmdr.compute_parallel(
            ras_object=ras_object,
            dest_folder=project_folder,
            overwrite_dest=True,
        )

    assert computed == []
    assert (project_folder / "TestProject.prj").is_file()


def test_unremovable_dest_folder_raises_permission_error(
    monkeypatch, parallel_setup
):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    dest_folder = tmp_path / "results"
    dest_folder.mkdir()
    monkeypatch.setattr(
        rascmdr_module.RasUtils,
        "remove_with_retry",
        staticmethod(lambda *_args, **_kwargs: False),
    )

    with pytest.raises(PermissionError, match="destination folder"):
        RasCmdr.compute_parallel(
            ras_object=ras_object,
            dest_folder=dest_folder,
            overwrite_dest=True,
        )

    assert computed == []


def test_unremovable_worker_folder_raises_permission_error(
    monkeypatch, parallel_setup
):
    tmp_path, project_folder, ras_object, computed = parallel_setup
    stale_worker = tmp_path / "parallel-project [Worker 1]"
    stale_worker.mkdir()
    monkeypatch.setattr(
        rascmdr_module.RasUtils,
        "remove_with_retry",
        staticmethod(lambda *_args, **_kwargs: False),
    )

    with pytest.raises(PermissionError, match="existing worker folder"):
        RasCmdr.compute_parallel(
            plan_number=["01"], max_workers=1, ras_object=ras_object
        )

    assert computed == []


def test_invalid_plan_filter_raises_value_error(parallel_setup):
    tmp_path, project_folder, ras_object, computed = parallel_setup

    with pytest.raises(ValueError):
        RasCmdr.compute_parallel(plan_number=0, ras_object=ras_object)

    assert computed == []


def test_worker_plan_exception_is_still_reported_per_plan(
    monkeypatch, parallel_setup
):
    """Failures after workers start stay per-plan results, not exceptions."""
    tmp_path, project_folder, ras_object, computed = parallel_setup

    def failing_compute_plan(plan_number, **kwargs):
        raise RuntimeError("simulated engine failure")

    monkeypatch.setattr(
        RasCmdr, "compute_plan", staticmethod(failing_compute_plan)
    )

    result = RasCmdr.compute_parallel(
        plan_number=["01", "02"], max_workers=2, ras_object=ras_object
    )

    assert result.execution_results == {"01": False, "02": False}


def test_failed_first_worker_submit_raises(monkeypatch, parallel_setup):
    """If no worker task can be submitted, nothing ran and the error propagates."""
    tmp_path, project_folder, ras_object, computed = parallel_setup

    class _NoThreadsExecutor:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def submit(self, *args, **kwargs):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(rascmdr_module, "ThreadPoolExecutor", _NoThreadsExecutor)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        RasCmdr.compute_parallel(
            plan_number=["01", "02"], max_workers=2, ras_object=ras_object
        )

    assert computed == []
