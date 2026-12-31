"""Native preprocessing and solver waits have no default time limit.

Unit-level: no HEC-RAS executable is launched.
"""

import inspect
import math
import time
from pathlib import Path

import pytest

from ras_commander import _time_budget as tb
from ras_commander.RasBco import BcoMonitor
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPreprocess import RasPreprocess
from ras_commander.RasProcess import RasProcess
from ras_commander.geom import _rust_preprocess as rp
from ras_commander.geom.GeomPreprocessor import GeomPreprocessor
from ras_commander.geom._reference_line_connectivity import (
    complete_reference_line_connectivity,
)


def _default(func, name):
    return inspect.signature(func).parameters[name].default


@pytest.mark.parametrize(
    "func, name",
    [
        (GeomPreprocessor.run_geometry_preprocessor, "max_wait"),
        (GeomPreprocessor._run_native_geometry_preprocessor, "max_wait"),
        (GeomPreprocessor.compute_rust_experimental, "timeout"),
        (GeomPreprocessor.validate_rust_equivalence, "timeout"),
        (RasPreprocess.preprocess_plan, "max_wait"),
        (RasPreprocess._preprocess_plan_lifecycle, "max_wait"),
        (RasPreprocess.run_ras_geom_preprocess, "timeout_sec"),
        (RasCmdr._wait_for_async_plan_completion, "timeout_seconds"),
        (RasCmdr.compute_plan_linux, "timeout_sec"),
        (RasCmdr.preprocess_geometry_linux, "timeout_sec"),
        (RasProcess.compute_geometry, "timeout"),
        (complete_reference_line_connectivity, "timeout"),
    ],
)
def test_native_wait_defaults_are_unlimited(func, name):
    assert _default(func, name) is None


def test_mesh_and_breakout_defaults_are_unlimited():
    from ras_commander.RasBreakout2D import RasBreakout2D
    from ras_commander.RasEngineQualification import RasEngineQualification
    from ras_commander.geom.GeomMeshEngine import GeomMeshEngine

    assert _default(GeomMeshEngine.build_mesh, "timeout") is None
    assert _default(RasEngineQualification.validate_mesh, "timeout") is None
    assert _default(RasBreakout2D.prepare_cloned_geometry, "timeout") is None


def test_module_level_defaults_are_unlimited():
    from ras_commander import _landcover_native

    assert rp.DEFAULT_ENGINE_TIMEOUT is None
    assert _landcover_native._RASMAPPER_WORKER_TIMEOUT_SECONDS is None
    monitor = BcoMonitor(project_path=Path("."), plan_number="01", project_name="x")
    assert monitor.max_wait_seconds is None


def test_none_budget_produces_no_deadline():
    assert tb.validate_time_limit(None, "max_wait") is None
    assert tb.deadline_after(100.0, None) == math.inf
    assert tb.remaining_budget(None, 1e9) == math.inf
    assert tb.wait_timeout(math.inf, time.monotonic()) is None
    assert tb.as_limit(math.inf) is None
    assert tb.describe_limit(None) == "no time limit"


def test_positive_budget_is_unchanged():
    assert tb.validate_time_limit(600, "max_wait") == 600.0
    assert tb.deadline_after(100.0, 600) == 700.0
    assert tb.remaining_budget(600, 100) == 500.0
    assert tb.remaining_budget(600, 900) == 0.0
    assert tb.wait_timeout(110.0, 100.0) == 10.0
    assert tb.wait_timeout(90.0, 100.0) == 0.0
    assert tb.as_limit(5.0) == 5.0


@pytest.mark.parametrize("bad", [0, -1, -0.5, True, "600", math.inf, math.nan])
def test_invalid_budgets_still_rejected(bad):
    with pytest.raises(ValueError):
        tb.validate_time_limit(bad, "max_wait")


@pytest.mark.parametrize("bad", [0, -5])
def test_run_geometry_preprocessor_rejects_non_positive_wait(bad):
    result = GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=object(), max_wait=bad
    )
    assert not result.success
    assert result.error.startswith("GEOMETRY_PREPROCESS_INVALID_TIMEOUT")


class _SlowProcess:
    """A fake process that exits after a few polls."""

    def __init__(self, polls_before_exit):
        self._polls = polls_before_exit
        self.returncode = None

    def poll(self):
        if self._polls <= 0:
            self.returncode = 0
            return 0
        self._polls -= 1
        return None


def test_bco_monitor_without_limit_waits_for_process_exit(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    monitor = BcoMonitor(
        project_path=tmp_path, plan_number="01", project_name="x", check_interval=0.5
    )
    process = _SlowProcess(polls_before_exit=5)
    assert monitor.monitor_until_signal(process) is False
    assert process.returncode == 0
    assert len(sleeps) == 5
    assert all(s == 0.5 for s in sleeps)


def test_bco_monitor_explicit_limit_still_bounds(tmp_path):
    monitor = BcoMonitor(
        project_path=tmp_path,
        plan_number="01",
        project_name="x",
        check_interval=0.01,
        max_wait_seconds=0.05,
    )
    started = time.monotonic()
    assert monitor.monitor_until_signal(_SlowProcess(polls_before_exit=10**9)) is False
    assert time.monotonic() - started < 5


def test_tcu_acceptance_keeps_own_bound_without_overall_limit():
    assert RasPreprocess._tcu_acceptance_budget(math.inf) == 30.0
    remaining = RasPreprocess._tcu_acceptance_budget(time.monotonic() + 100)
    # The deadline and the budget come from two clock reads; allow rounding.
    assert 0 < remaining <= 100 + 1e-6
