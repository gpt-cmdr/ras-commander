"""Session 0 launch policy with fake HEC-RAS subprocesses."""

import logging
import os
import subprocess

import pytest

import ras_commander.RasDialogWatchdog as watchdog_module
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPreprocess import RasPreprocess

from test_702_plan_selection import (
    RELEASE_702,
    _make_executable,
    _patch_preprocess_route,
    _PreprocessRas,
    _write_project,
    simulated_engine_tcu,  # noqa: F401 (autouse TCU fixture)
)
from test_geom_preprocessor_persistence import project_run
from test_rascmdr_compute_plan_control_flow import _make_skip_scenario


@pytest.mark.skipif(os.name != "nt", reason="Windows session IDs only")
def test_current_windows_session_id_reads_this_process():
    session_id = RasCmdr._current_windows_session_id()
    assert isinstance(session_id, int)
    assert session_id >= 0


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("entry_point", ["compute", "preprocess", "geometry"])
@pytest.mark.parametrize(
    "session_id, watchdog, required, warning_reason",
    [
        pytest.param(0, "off", False, "dialog_watchdog=False", id="disabled"),
        pytest.param(0, "missing", False, "pywin32 (win32gui)", id="missing-pywin32"),
        pytest.param(0, "broken", False, "cannot start thread", id="start-failure"),
        pytest.param(0, "stopped", False, "failed to start", id="no-running-thread"),
        pytest.param(1, "off", False, None, id="interactive-disabled"),
        pytest.param(None, "off", False, None, id="unknown-session"),
        pytest.param(0, "working", False, None, id="working"),
        pytest.param(0, "off", True, None, id="require-disabled"),
        pytest.param(0, "missing", True, None, id="require-missing-pywin32"),
        pytest.param(0, "broken", True, None, id="require-start-failure"),
        pytest.param(1, "off", True, None, id="require-interactive-disabled"),
        pytest.param(0, "working", True, None, id="require-working"),
    ],
)
def test_dialog_watchdog_launch_policy(
    monkeypatch, tmp_path, caplog, entry_point, session_id, watchdog, required, warning_reason
):
    monkeypatch.setattr(RasCmdr, "_current_windows_session_id", lambda: session_id)
    monkeypatch.setattr(watchdog_module, "_WIN32", watchdog != "missing")
    monkeypatch.setattr(watchdog_module, "_WIN32_UNAVAILABLE_WARNED", False)
    # Keep the real watchdog thread alive without touching any Win32 windows.
    monkeypatch.setattr(watchdog_module.DialogWatchdog, "_poll_loop", lambda self: self._stop.wait())
    if watchdog == "broken":
        def fail_start(self):
            raise RuntimeError("cannot start thread")

        monkeypatch.setattr(watchdog_module.DialogWatchdog, "start", fail_start)
    elif watchdog == "stopped":
        monkeypatch.setattr(watchdog_module.DialogWatchdog, "start", lambda self: None)

    launches = []
    enabled = watchdog != "off"

    def run():
        if entry_point == "compute":
            ras_obj, _ = _make_skip_scenario(monkeypatch, tmp_path)
            monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", lambda ras: False)
            fake_popen = subprocess.Popen

            def record_popen(*args, **kwargs):
                launches.append(True)
                return fake_popen(*args, **kwargs)

            monkeypatch.setattr(subprocess, "Popen", record_popen)
            return RasCmdr.compute_plan(
                "01", force_rerun=True, ras_object=ras_obj, dialog_watchdog=enabled,
                require_dialog_watchdog=required,
            )
        if entry_point == "preprocess":
            _write_project(tmp_path)
            executable = _make_executable(tmp_path, RELEASE_702)
            ras_obj = _PreprocessRas(tmp_path, executable, "7.0.2")
            _, preprocessor_launches, _ = _patch_preprocess_route(monkeypatch, tmp_path)
            try:
                return RasPreprocess.preprocess_plan(
                    "03", ras_object=ras_obj, clear_existing=False, fix_line_endings=False,
                    require_linux_solver_ready=False, dialog_watchdog=enabled,
                    require_dialog_watchdog=required,
                )
            finally:
                launches.extend(preprocessor_launches)
        result, _ = project_run(
            tmp_path, monkeypatch, use_watchdog=enabled, require_dialog_watchdog=required,
            launch_hook=lambda: launches.append(True),
        )
        return result

    logger_name = "ras_commander.RasDialogWatchdog"
    with caplog.at_level(logging.WARNING, logger=logger_name):
        if required and watchdog != "working":
            with pytest.raises(RuntimeError, match="Launch refused because require_dialog_watchdog=True"):
                run()
            assert launches == []
        else:
            assert run().success is True
            assert len(launches) == 1

    warnings = [
        record.getMessage() for record in caplog.records
        if record.levelno == logging.WARNING
        and (record.name == logger_name or "Windows session 0" in record.getMessage())
    ]
    if warning_reason is None:
        assert warnings == []
    else:
        warning, = warnings
        assert "Windows session 0" in warning
        assert warning_reason in warning
        assert "A hidden modal dialog can block the run" in warning
        assert "Install pywin32 in this Python environment" in warning
        assert "upgrade ras-commander" in warning
        assert "keep dialog_watchdog=True" in warning
        assert "run in an interactive Windows session" in warning
