"""compute_plan() warns when it launches HEC-RAS from Windows session 0."""

import logging
import os

import pytest

from ras_commander.RasCmdr import RasCmdr

from test_rascmdr_compute_plan_control_flow import _make_skip_scenario


@pytest.mark.skipif(os.name != "nt", reason="Windows session IDs only")
def test_current_windows_session_id_reads_this_process():
    session_id = RasCmdr._current_windows_session_id()
    assert isinstance(session_id, int)
    assert session_id >= 0


@pytest.mark.parametrize("session_id, warns", [(0, True), (1, False), (None, False)])
def test_compute_plan_warns_only_in_session_zero(
    monkeypatch, tmp_path, caplog, session_id, warns
):
    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", staticmethod(lambda ras: False))
    monkeypatch.setattr(
        RasCmdr,
        "_current_windows_session_id",
        staticmethod(lambda: session_id),
    )

    with caplog.at_level(logging.WARNING, logger="ras_commander.RasCmdr"):
        result = RasCmdr.compute_plan(
            "01",
            force_rerun=True,
            ras_object=ras_obj,
            dialog_watchdog=False,
        )

    assert calls["ran"] is True  # the warning never blocks the launch
    assert result.success is True
    warned = "Windows session 0" in caplog.text
    assert warned is warns
