"""``acknowledge_bridge_reprocess`` on the ``RasCmdr`` entry points (#993)."""

import inspect
import json
from pathlib import Path

import pytest

import test_702_plan_selection as harness
from ras_commander import RasCmdr, RasPreprocess
from ras_commander import _legacy_bridge_preflight as bridge
from ras_commander.ComputeResults import ComputeResult
from ras_commander.RasDialogWatchdog import DismissedDialog
from ras_commander.RasPreprocess import _BRIDGE_REPROCESS_DIALOG

from test_rascmdr_plan_number_normalization import (  # noqa: F401
    FakeRasProject,
    _complete_destination_promotion_gate,  # autouse
    _seed_parallel_project,
    fake_init_ras_project,
    rascmdr_module,
)

FLAG = "acknowledge_bridge_reprocess"


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """Run ``compute_plan`` on a 7.0.2 project with a recording watchdog."""
    monkeypatch.setattr(
        harness.RasTcu, "status",
        staticmethod(lambda **_k: harness.TcuStatus(True, "test", None, None, "simulated-accepted")),
    )
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: None)
    created = []

    class RecordingWatchdog:
        dismissed = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            created.append(self)

        def start(self):
            pass

        def _is_running(self):
            return True

        def stop(self):
            pass

        def add_pid(self, _pid):
            pass

    monkeypatch.setattr("ras_commander.RasDialogWatchdog._WIN32", True)
    monkeypatch.setattr("ras_commander.RasDialogWatchdog.DialogWatchdog", RecordingWatchdog)
    source = tmp_path / "source"
    harness._write_project(source)
    executable = harness._make_executable(tmp_path, harness.RELEASE_702)
    ras_obj = harness._ComputeRas(source, executable, "7.0.2")
    launches = harness._patch_compute_route(monkeypatch)

    def run(dismissed=(), **kwargs):
        RecordingWatchdog.dismissed = list(dismissed)
        result = RasCmdr.compute_plan("03", ras_object=ras_obj, force_rerun=True, **kwargs)
        return result, created, launches

    run.source = source
    return run


def _dialog(acknowledged):
    title, body = _BRIDGE_REPROCESS_DIALOG
    return DismissedDialog(2468, "Ras.exe", title, body, "OK", acknowledged=acknowledged)


def test_default_keeps_the_existing_watchdog_and_writes_no_record(launch):
    result, created, launches = launch([_dialog(False)])
    assert len(launches) == 1
    assert [item.kwargs for item in created] == [{"owned_only": True}]
    assert "bridge_reprocess_acknowledgement" not in result.execution_details


@pytest.mark.parametrize("appeared", [True, False])
def test_acknowledgement_uses_the_launch_watchdog_and_is_recorded(launch, appeared):
    result, created, launches = launch(
        [_dialog(True)] if appeared else [], acknowledge_bridge_reprocess=True
    )
    assert len(launches) == 1
    assert [item.kwargs for item in created] == [{
        "owned_only": True,
        "allowed_dialog": _BRIDGE_REPROCESS_DIALOG,
        "dismiss_others": True,
    }]
    record = result.execution_details["bridge_reprocess_acknowledgement"]
    assert record["requested"] is True
    assert record["watchdog_active"] is True
    assert record["acknowledged"] is appeared
    assert [item["body"] for item in record["dialogs"]] == (
        [_BRIDGE_REPROCESS_DIALOG[1]] if appeared else []
    )
    json.dumps(record)


@pytest.mark.parametrize("acknowledge", [False, True])
def test_noninteractive_session_still_refuses_before_launch(
    launch, monkeypatch, caplog, acknowledge,
):
    monkeypatch.setattr(bridge, "noninteractive_session_reason", lambda: "session 0")
    plan = next(launch.source.glob("*.p03"))
    plan.write_bytes(plan.read_bytes() + b"UNET Convert EG Bridges= 1\r\n")
    before = plan.read_bytes()

    result, created, launches = launch(acknowledge_bridge_reprocess=acknowledge)

    assert result.success is False
    assert launches == [] and created == []
    assert plan.read_bytes() == before
    assert bridge.LEGACY_BRIDGE_CONVERSION_NONINTERACTIVE in caplog.text
    assert ("does not override this refusal" in caplog.text) is acknowledge


def test_invalid_combinations_match_preprocess_plan():
    for call in (RasCmdr.compute_plan, RasPreprocess.preprocess_plan):
        with pytest.raises(ValueError, match="requires dialog_watchdog=True"):
            call("03", dialog_watchdog=False, acknowledge_bridge_reprocess=True)
    for call in (
        RasCmdr.compute_plan, RasCmdr.compute_parallel,
        RasCmdr.compute_test_mode, RasPreprocess.preprocess_plan,
    ):
        with pytest.raises(ValueError, match=f"{FLAG} must be a bool"):
            call("03", acknowledge_bridge_reprocess=1)


def test_flag_is_keyword_only_and_off_by_default():
    for call in (RasCmdr.compute_plan, RasCmdr.compute_parallel, RasCmdr.compute_test_mode):
        parameter = inspect.signature(call).parameters[FLAG]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is False


@pytest.mark.parametrize("acknowledge", [False, True])
@pytest.mark.parametrize("method", ["compute_parallel", "compute_test_mode"])
def test_batch_methods_pass_the_flag_and_keep_each_record(
    tmp_path, monkeypatch, method, acknowledge,
):
    project = tmp_path / "project"
    project.mkdir()
    _seed_parallel_project(project)
    ras_object = FakeRasProject(project_folder=project, plan_numbers=["01", "02"])
    received = {}

    def fake_compute_plan(plan_number, **kwargs):
        received[plan_number] = kwargs.get(FLAG, False)
        folder = Path(kwargs["ras_object"].project_folder)
        (folder / f"TestProject.p{plan_number}.hdf").write_text("fresh\n", encoding="utf-8")
        details = {}
        if kwargs.get(FLAG):
            details["bridge_reprocess_acknowledgement"] = {"requested": True, "plan": plan_number}
        return ComputeResult(success=True, execution_details=details)

    monkeypatch.setattr(rascmdr_module, "RasPrj", FakeRasProject)
    monkeypatch.setattr(rascmdr_module, "init_ras_project", fake_init_ras_project)
    monkeypatch.setattr(rascmdr_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(fake_compute_plan))

    options = {FLAG: True} if acknowledge else {}
    result = getattr(RasCmdr, method)(["01", "02"], ras_object=ras_object, **options)

    assert result.execution_results == {"01": True, "02": True}
    assert received == {"01": acknowledge, "02": acknowledge}
    for plan in ("01", "02"):
        record = result.execution_details_by_plan[plan].get("bridge_reprocess_acknowledgement")
        assert record == ({"requested": True, "plan": plan} if acknowledge else None)
