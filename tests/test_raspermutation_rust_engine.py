"""Ensembles solved with fast-unsteady: folder-level parallelism and refusals."""

import sys
import threading
from types import SimpleNamespace

import pandas as pd
import pytest

import ras_commander
from ras_commander import RasMonteCarlo, RasPermutation


def _matrix(tmp_path, folders):
    rows = []
    paths = []
    for name, plans in folders.items():
        folder = tmp_path / name
        folder.mkdir()
        log = pd.DataFrame(
            {
                "absolute_perm_id": range(len(rows) + 1, len(rows) + 1 + len(plans)),
                "plan_number": plans,
                "batch_folder": str(folder),
            }
        )
        log.to_csv(folder / "permutations_log.csv", index=False)
        rows.extend(log.to_dict("records"))
        paths.append(folder)
    master = tmp_path / "master.csv"
    pd.DataFrame(rows).to_csv(master, index=False)
    return {"master_log": master, "batch_folders": paths}


def test_batch_folders_run_together_and_plans_of_one_folder_in_order(
    tmp_path, monkeypatch
):
    matrix = _matrix(tmp_path, {"batch_1": ["02", "03"], "batch_2": ["02", "03"]})
    calls = []
    both_started = threading.Barrier(2, timeout=30)

    def fake_init(project_folder, ras_exe_path, ras_object=None, **kwargs):
        ras_object.folder = project_folder
        ras_object.project_name = "Model"
        ras_object.update_results_df = lambda plan_numbers=None: pd.DataFrame(
            {
                "plan_number": plan_numbers,
                "completed": [True] * len(plan_numbers),
                "has_errors": [False] * len(plan_numbers),
                "hdf_exists": [True] * len(plan_numbers),
                "hdf_path": [None] * len(plan_numbers),
            }
        )
        return ras_object

    def fake_compute_plan(plan_number, **kwargs):
        folder = kwargs.pop("ras_object").folder.name
        calls.append((folder, plan_number, kwargs))
        if plan_number == "02":
            # Passes only if the other folder's first plan runs at the same time.
            both_started.wait()
        return folder != "batch_2" or plan_number != "03"

    monkeypatch.setattr(
        sys.modules["ras_commander.RasPrj"], "init_ras_project", fake_init
    )
    monkeypatch.setattr(
        ras_commander.RasCmdr, "compute_plan", staticmethod(fake_compute_plan)
    )
    result = RasPermutation.execute_and_summarize(
        matrix,
        max_workers=2,
        num_cores=1,
        ras_object=SimpleNamespace(ras_exe_path="Ras.exe"),
        timeout_sec=60,
        engine="rust",
        engine_options={
            "rust_executable": "fast-unsteady.exe",
            # Every plan needs the approvals, although this iterator can be read only once.
            "rust_accept_omitted_outputs": iter(["write_detailed"]),
        },
    )

    for folder in ("batch_1", "batch_2"):
        assert [plan for name, plan, _ in calls if name == folder] == ["02", "03"]
    assert all(
        kwargs
        == {
            "engine": "rust",
            "num_cores": 1,
            "max_runtime": 60.0,
            "rust_executable": "fast-unsteady.exe",
            "rust_accept_omitted_outputs": ("write_detailed",),
        }
        for _, _, kwargs in calls
    )
    assert len(result) == 4
    # Measured around each run: the engine's HDF has no HEC-RAS process timings.
    assert (result["runtime_seconds"] >= 0).all()
    assert result["status"].tolist()[:3] == ["completed"] * 3
    assert result["status"].tolist()[3] != "completed"


@pytest.mark.parametrize("engine", ["native", "rust"])
@pytest.mark.parametrize("summarized", [["02"], []])
def test_a_failed_plan_without_result_hdf_is_reported_as_failed(
    tmp_path, monkeypatch, engine, summarized
):
    """The results summary holds no row for a plan that left no result HDF."""
    matrix = _matrix(tmp_path, {"batch_1": ["02", "03"]})
    summary = pd.DataFrame(
        {
            "plan_number": summarized,
            "completed": [True] * len(summarized),
            "has_errors": [False] * len(summarized),
            "hdf_exists": [True] * len(summarized),
            "hdf_path": [None] * len(summarized),
        }
    )

    def fake_init(project_folder, ras_exe_path, ras_object=None, **kwargs):
        ras_object.folder = project_folder
        ras_object.project_name = "Model"
        ras_object.update_results_df = lambda plan_numbers=None: summary.copy()
        return ras_object

    succeeded = {plan: plan in summarized for plan in ("02", "03")}
    monkeypatch.setattr(
        sys.modules["ras_commander.RasPrj"], "init_ras_project", fake_init
    )
    monkeypatch.setattr(
        ras_commander.RasCmdr,
        "compute_plan",
        staticmethod(lambda plan_number, **kwargs: succeeded[plan_number]),
    )
    monkeypatch.setattr(
        ras_commander.RasCmdr,
        "compute_parallel",
        staticmethod(
            lambda **kwargs: SimpleNamespace(
                execution_results=succeeded, results_df=summary.copy()
            )
        ),
    )
    result = RasPermutation.execute_and_summarize(
        matrix, ras_object=SimpleNamespace(ras_exe_path="Ras.exe"), engine=engine
    ).set_index("plan_number")

    assert result["status"].tolist() == [
        "completed" if succeeded[plan] else "failed" for plan in ("02", "03")
    ]
    if engine == "rust":
        assert (result["runtime_seconds"] >= 0).all()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"engine": "gpu"}, "engine must be"),
        ({"engine_options": {"rust_solver": "faer"}}, "require engine"),
        ({"engine": "rust", "workers": [object()]}, "does not accept: workers"),
        ({"engine": "rust", "clear_geompre": True}, "does not accept: clear_geompre"),
        ({"engine": "rust", "engine_options": {"dest_folder": "x"}}, "cannot set: dest_folder"),
    ],
)
def test_invalid_engine_settings_are_refused_before_projects_are_generated(
    monkeypatch, kwargs, message
):
    def unexpected(*args, **kw):
        raise AssertionError("No projects should be generated for invalid settings")

    monkeypatch.setattr(RasPermutation, "generate_plans", staticmethod(unexpected))
    with pytest.raises(ValueError, match=message):
        RasMonteCarlo.run_ensemble("01", None, lambda *a: None, **kwargs)


def test_max_wse_of_a_2d_only_plan_does_not_warn_about_cross_sections(
    tmp_path, monkeypatch, caplog
):
    import h5py

    from ras_commander.hdf import HdfResultsMesh

    hdf_path = tmp_path / "model.p01.hdf"
    h5py.File(hdf_path, "w").close()
    monkeypatch.setattr(
        HdfResultsMesh,
        "get_mesh_max_ws",
        staticmethod(lambda *a, **k: pd.DataFrame({"maximum_water_surface": [10.0, 12.5]})),
    )

    with caplog.at_level("WARNING"):
        assert RasPermutation._extract_max_wse(hdf_path) == 12.5

    assert not caplog.records
