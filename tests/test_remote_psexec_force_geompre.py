"""Regression coverage for PsExec force_geompre staging semantics."""

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

from ras_commander.RasBco import BcoMonitor
from ras_commander.RasCurrency import RasCurrency
from ras_commander.RasCmdr import RasCmdr
from ras_commander.geom import GeomPreprocessor


psexec_module = import_module("ras_commander.remote.PsexecWorker")


def test_force_geompre_bypasses_skip_and_preserves_source(monkeypatch, tmp_path):
    """force_geompre clears only the staged copy, even when source results are current."""
    _run_force_geompre(monkeypatch, tmp_path, r"C:\\HEC-RAS\\6.6\\Ras.exe")


def test_force_geompre_guards_remote_702_despite_patched_controller_exe(
    monkeypatch, tmp_path
):
    """The controller's executable bytes cannot exempt a remote 7.0.2 launch.

    PsExec runs the pathname on the worker host. A recognized patched
    executable at the same path on the controller says nothing about the
    remote engine, so the single-plan project guard still applies.
    """
    single_plan = import_module("ras_commander._single_plan_project")
    controller_exe = tmp_path / "HEC-RAS" / "7.0.2" / "Ras.exe"
    controller_exe.parent.mkdir(parents=True)
    controller_exe.write_bytes(b"patched controller executable")
    digest = single_plan.hashlib.sha256(controller_exe.read_bytes()).hexdigest()
    monkeypatch.setattr(
        single_plan,
        "_SINGLE_PLAN_CLI_SHA256",
        frozenset(single_plan._SINGLE_PLAN_CLI_SHA256) | {digest},
    )
    assert not single_plan.single_plan_project_required(ras_exe_path=controller_exe)

    launched = _run_force_geompre(
        monkeypatch, tmp_path, str(controller_exe),
        project="Proj Title=Test\nCurrent Plan=p02\nPlan File=p02\nPlan File=p01\n",
    )

    assert launched == [b"Proj Title=Test\nCurrent Plan=p01\nPlan File=p01\n"]


def _run_force_geompre(
    monkeypatch, tmp_path, ras_exe_path,
    project="Proj Title=Test\nCurrent Plan=p01\nPlan File=p01\n",
):
    """Run one forced launch and return the staged project bytes it exposed."""
    source = tmp_path / "source"
    source.mkdir()
    share = tmp_path / "share"
    share.mkdir()

    (source / "TestProject.prj").write_bytes(project.encode("utf-8"))
    launched = []
    original_plan = (
        b"Plan Title=Test\r\nGeom File=g01\r\nRun HTab=0\r\n"
        b"UNET Use Existing IB Tables=-1\r\n"
    )
    (source / "TestProject.p01").write_bytes(original_plan)
    source_geom = source / "TestProject.g01.hdf"
    source_geom.write_text("source geometry association", encoding="utf-8")
    source_geompre = source / "TestProject.c01"
    source_geompre.write_text("source preprocessor", encoding="utf-8")

    ras_obj = SimpleNamespace(project_folder=source, project_name="TestProject")
    worker = SimpleNamespace(
        worker_id="psexec-test",
        hostname="TESTHOST",
        share_path=str(share),
        worker_folder=r"C:\\RasRemote",
        credentials={},
        psexec_path="PsExec.exe",
        ras_exe_path=ras_exe_path,
        system_account=False,
        session_id=2,
        process_priority="normal",
        max_runtime_minutes=2,
    )

    currency_calls = {"count": 0}
    cleared = {}

    def fake_currency(*args, **kwargs):
        currency_calls["count"] += 1
        return True, "results are current"

    def fake_clear(plan_files, ras_object=None):
        staged_plan = Path(plan_files)
        assert share in staged_plan.parents
        assert source not in staged_plan.parents
        staged_geom = staged_plan.with_name("TestProject.g01.hdf")
        staged_geompre = staged_plan.with_name("TestProject.c01")
        assert staged_geom.read_text(encoding="utf-8") == "source geometry association"
        staged_geompre.unlink()
        cleared["plan"] = staged_plan

    def fake_run(*args, **kwargs):
        staged_projects = list(share.glob("TestProject_01_SW1_*/TestProject"))
        assert len(staged_projects) == 1
        staged = staged_projects[0]
        launched.append((staged / "TestProject.prj").read_bytes())
        assert (staged / "TestProject.g01.hdf").read_text(
            encoding="utf-8"
        ) == "source geometry association"
        assert psexec_module.RasPlan.get_use_existing_ib_tables(staged / "TestProject.p01") is False
        assert b"Run HTab= -1 " in (staged / "TestProject.p01").read_bytes()
        assert not (staged / "TestProject.c01").exists()
        (staged / "TestProject.p01.hdf").write_text(
            "completed result", encoding="utf-8"
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        RasCurrency, "are_plan_results_current", staticmethod(fake_currency)
    )
    clock = {"seconds": 0.0}

    def complete_after_recreating_legacy(path):
        if clock["seconds"] < 65:
            return False
        Path(path).with_name("TestProject.O01").write_bytes(
            b"recreated by asynchronous solver"
        )
        return True

    monkeypatch.setattr(
        RasCurrency,
        "check_plan_hdf_complete",
        staticmethod(complete_after_recreating_legacy),
    )
    monkeypatch.setattr(
        psexec_module.time,
        "monotonic",
        lambda: clock["seconds"],
    )
    monkeypatch.setattr(
        psexec_module.time,
        "sleep",
        lambda seconds: clock.__setitem__(
            "seconds", clock["seconds"] + seconds
        ),
    )
    monkeypatch.setattr(
        GeomPreprocessor, "clear_geompre_files", staticmethod(fake_clear)
    )
    monkeypatch.setattr(
        BcoMonitor, "enable_detailed_logging", staticmethod(lambda path: None)
    )
    monkeypatch.setattr(
        psexec_module.RasPlan,
        "set_num_cores",
        staticmethod(lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(
        psexec_module, "convert_unc_to_local_path", lambda value, *_: str(value)
    )
    monkeypatch.setattr(psexec_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        RasCmdr,
        "_destination_promotion_process_gate",
        staticmethod(lambda *args, **kwargs: (True, {})),
    )
    monkeypatch.setattr(
        psexec_module, "copy_geometry_outputs_back", lambda *args, **kwargs: []
    )

    success = psexec_module.execute_psexec_plan(
        worker=worker,
        plan_number="01",
        ras_obj=ras_obj,
        num_cores=2,
        clear_geompre=False,
        force_geompre=True,
        force_rerun=False,
        autoclean=False,
    )

    assert success is True
    assert currency_calls["count"] == 0
    assert "plan" in cleared
    assert cleared["plan"].read_bytes() == original_plan
    assert (source / "TestProject.p01").read_bytes() == original_plan
    assert not cleared["plan"].with_name("TestProject.O01").exists()
    assert source_geom.read_text(encoding="utf-8") == "source geometry association"
    assert source_geompre.read_text(encoding="utf-8") == "source preprocessor"
    assert (source / "TestProject.prj").read_bytes() == project.encode("utf-8")
    return launched
