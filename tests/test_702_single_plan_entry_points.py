"""HEC-RAS 7.0.2+ single-plan declaration on the remaining launch routes.

``RasCmdr.compute_plan`` (and therefore ``compute_parallel`` and
``compute_test_mode``, which launch through it) and
``RasPreprocess.preprocess_plan`` are pinned in ``test_702_plan_selection.py``.
This file pins ``GeomPreprocessor.run_geometry_preprocessor`` and the PsExec
worker, which build their own ``Ras.exe -c`` launch.  On HEC-RAS 7.0.2 the
geometry preprocessor launch computed every listed plan in order (Muncie,
requested p03: the engine started p01 first).  Fake launchers record the project
bytes HEC-RAS would read; nothing here runs HEC-RAS.
"""

import importlib
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from ras_commander import _single_plan_project as single_plan
from ras_commander.RasBco import BcoMonitor
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasCurrency import RasCurrency

geompre_module = importlib.import_module("ras_commander.geom.GeomPreprocessor")
psexec_module = importlib.import_module("ras_commander.remote.PsexecWorker")

# Requested plan p01 listed second; Current Plan names another plan.
PROJECT_BYTES = (
    b"Proj Title=Synthetic\r\n"
    b"Current Plan=p02\r\n"
    b"Geom File=g01\r\n"
    b"Plan File=p02\r\n"
    b"Plan File=p01\r\n"
    b"Plan File=p03\r\n"
)
FILTERED_BYTES = (
    b"Proj Title=Synthetic\r\n"
    b"Current Plan=p01\r\n"
    b"Geom File=g01\r\n"
    b"Plan File=p01\r\n"
)


def _residue(prj: Path):
    return sorted(p.name for p in prj.parent.iterdir() if ".single-plan." in p.name)


# ------------------------------------- GeomPreprocessor.run_geometry_preprocessor

def _run_geometry_preprocessor(tmp_path, monkeypatch, *, guard, project=PROJECT_BYTES, **kwargs):
    """Drive the shared persistence harness with a multi-plan project file."""
    harness = runpy.run_path(
        str(Path(__file__).with_name("test_geom_preprocessor_persistence.py"))
    )
    prj = tmp_path / "Synthetic.prj"
    gate_calls = []
    launches = []
    original_setattr = monkeypatch.setattr

    def gate(**gate_kwargs):
        gate_calls.append(gate_kwargs)
        return guard

    def intercept(target, name, value):
        if name == "_resolve_plan_path":
            # The harness has written its one-line project by now.
            prj.write_bytes(project)
        if name == "Popen":
            launch = value

            def record(*args, **popen_kwargs):
                launches.append({"project_bytes": prj.read_bytes(), "residue": _residue(prj)})
                return launch(*args, **popen_kwargs)

            value = record
        return original_setattr(target, name, value)

    original_setattr(geompre_module, "single_plan_project_required", gate)
    # The harness replaces psutil.Process for its fake launch tree, so the real
    # engine inventory is replaced by one that finds no prior launch.
    original_setattr(single_plan, "active_project_launches", lambda _project: ([], True))
    original_setattr(geompre_module, "active_project_launches", lambda _project: ([], True))
    monkeypatch.setattr = intercept
    try:
        result, killed = harness["project_run"](tmp_path, monkeypatch, **kwargs)
    finally:
        monkeypatch.setattr = original_setattr
    return result, killed, prj, gate_calls, launches


@pytest.mark.synthetic_hdf_layout
def test_geometry_preprocessor_exposes_only_requested_plan_when_guarded(tmp_path, monkeypatch):
    result, killed, prj, gate_calls, launches = _run_geometry_preprocessor(
        tmp_path, monkeypatch, guard=True
    )

    assert result.success, result.error
    assert killed == []
    assert gate_calls == [{"ras_exe_path": tmp_path / "Ras.exe", "ras_version": None}]
    assert len(launches) == 1
    assert launches[0]["project_bytes"] == FILTERED_BYTES
    assert launches[0]["residue"] == [
        "Synthetic.prj.single-plan.claim", "Synthetic.prj.single-plan.orig",
    ]
    assert prj.read_bytes() == PROJECT_BYTES
    assert _residue(prj) == []
    guard = result.completion_contract["single_plan_project"]
    assert guard["launch_owner"] == "GeomPreprocessor.run_geometry_preprocessor"
    assert guard["plan_number"] == "01"
    assert guard["removed_plan_entries"] == ["p02", "p03"]
    assert guard["applied"] is True and guard["released"] is True
    assert guard["restore"]["restored"] is True and guard["restore"]["proved"] is True


@pytest.mark.synthetic_hdf_layout
def test_geometry_preprocessor_timeout_restores_project(tmp_path, monkeypatch):
    result, killed, prj, _gate_calls, launches = _run_geometry_preprocessor(
        tmp_path, monkeypatch, guard=True, timeout=True
    )

    assert result.success is False and result.timed_out is True
    assert killed == [12345]
    assert launches[0]["project_bytes"] == FILTERED_BYTES
    assert prj.read_bytes() == PROJECT_BYTES
    assert _residue(prj) == []


def test_geometry_preprocessor_invalid_declaration_fails_before_launch(tmp_path, monkeypatch):
    project = PROJECT_BYTES.replace(b"Plan File=p01\r\n", b"")
    monkeypatch.setattr(single_plan, "ras_release_tuple", lambda **_kwargs: (7, 1, 0))
    result, killed, prj, _gate_calls, launches = _run_geometry_preprocessor(
        tmp_path, monkeypatch, guard=True, project=project
    )

    assert result.success is False
    assert launches == [] and killed == []
    assert "does not declare 'Plan File=p01'" in result.error
    assert "HEC-RAS 7.1.0 project plan" in result.error
    assert prj.read_bytes() == project
    assert _residue(prj) == []


@pytest.mark.synthetic_hdf_layout
def test_geometry_preprocessor_unguarded_release_leaves_project_untouched(tmp_path, monkeypatch):
    result, _killed, prj, gate_calls, launches = _run_geometry_preprocessor(
        tmp_path, monkeypatch, guard=False
    )

    assert result.success, result.error
    assert len(gate_calls) == 1
    assert launches[0]["project_bytes"] == PROJECT_BYTES
    assert launches[0]["residue"] == []
    assert "single_plan_project" not in result.completion_contract
    assert prj.read_bytes() == PROJECT_BYTES


# ------------------------------------------------------------ PsExec worker

def _run_psexec(
    tmp_path, monkeypatch, ras_exe_path, *,
    project=PROJECT_BYTES, read_only=False, autoclean=False,
):
    source = tmp_path / "source"
    source.mkdir()
    share = tmp_path / "share"
    share.mkdir()
    source_prj = source / "TestProject.prj"
    source_prj.write_bytes(project)
    if read_only:
        source_prj.chmod(0o444)
    for number in ("01", "02", "03"):
        (source / f"TestProject.p{number}").write_text("Plan Title=Test\n", encoding="utf-8")

    ras_obj = SimpleNamespace(project_folder=source, project_name="TestProject")
    worker = SimpleNamespace(
        worker_id="psexec-test",
        hostname="TESTHOST",
        share_path=str(share),
        worker_folder=r"C:\RasRemote",
        credentials={},
        psexec_path="PsExec.exe",
        ras_exe_path=ras_exe_path,
        system_account=False,
        session_id=2,
        process_priority="normal",
        max_runtime_minutes=2,
    )
    launches = []

    def fake_run(*args, **kwargs):
        staged = next(share.glob("TestProject_01_SW1_*/TestProject"))
        batch = next(staged.parent.glob("run_plan_01.bat"))
        launches.append({
            "project_bytes": (staged / "TestProject.prj").read_bytes(),
            "batch": batch.read_text(),
        })
        (staged / "TestProject.p01.hdf").write_text("completed result", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        RasCurrency, "_are_plan_results_current_for_execution",
        staticmethod(lambda *args, **kwargs: (False, "forced")),
    )
    monkeypatch.setattr(
        RasCurrency, "check_plan_hdf_complete", staticmethod(lambda path: True)
    )
    monkeypatch.setattr(psexec_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        BcoMonitor, "enable_detailed_logging", staticmethod(lambda path: None)
    )
    monkeypatch.setattr(
        psexec_module, "RasPlan",
        SimpleNamespace(set_num_cores=lambda *args, **kwargs: None), raising=False,
    )
    monkeypatch.setattr(
        psexec_module, "convert_unc_to_local_path", lambda value, *_: str(value)
    )
    monkeypatch.setattr(psexec_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        RasCmdr, "_destination_promotion_process_gate",
        staticmethod(lambda *args, **kwargs: (True, {})),
    )
    monkeypatch.setattr(
        psexec_module, "copy_geometry_outputs_back", lambda *args, **kwargs: []
    )

    success = psexec_module.execute_psexec_plan(
        worker=worker, plan_number="01", ras_obj=ras_obj, num_cores=2,
        clear_geompre=False, force_geompre=False, force_rerun=True, autoclean=autoclean,
    )
    return success, source / "TestProject.prj", launches


def test_psexec_staged_project_declares_only_requested_plan_on_702(tmp_path, monkeypatch):
    success, source_prj, launches = _run_psexec(
        tmp_path, monkeypatch, r"C:\HEC-RAS\7.0.2\Ras.exe"
    )

    assert success is True
    assert len(launches) == 1
    assert launches[0]["project_bytes"] == FILTERED_BYTES
    assert "TestProject.p01" in launches[0]["batch"]
    # Only the disposable staged copy is filtered.
    assert source_prj.read_bytes() == PROJECT_BYTES


def test_psexec_prior_release_stages_project_unchanged(tmp_path, monkeypatch):
    success, source_prj, launches = _run_psexec(
        tmp_path, monkeypatch, r"C:\HEC-RAS\6.6\Ras.exe"
    )

    assert success is True
    assert launches[0]["project_bytes"] == PROJECT_BYTES
    assert source_prj.read_bytes() == PROJECT_BYTES


def test_psexec_guard_handles_read_only_project(tmp_path, monkeypatch):
    success, source_prj, launches = _run_psexec(
        tmp_path, monkeypatch, r"C:\HEC-RAS\7.0.2\Ras.exe", read_only=True
    )
    source_prj.chmod(0o644)

    assert success is True
    assert launches[0]["project_bytes"] == FILTERED_BYTES


@pytest.mark.parametrize("autoclean", [True, False])
def test_psexec_undeclared_plan_fails_before_launch(tmp_path, monkeypatch, autoclean):
    success, _source_prj, launches = _run_psexec(
        tmp_path, monkeypatch, r"C:\HEC-RAS\7.0.2\Ras.exe",
        project=PROJECT_BYTES.replace(b"Plan File=p01\r\n", b""),
        autoclean=autoclean,
    )

    assert success is False
    assert launches == []
    # Nothing was launched, so autoclean removes the staged copy.
    staged = list((tmp_path / "share").glob("TestProject_01_SW1_*"))
    assert len(staged) == (0 if autoclean else 1)
