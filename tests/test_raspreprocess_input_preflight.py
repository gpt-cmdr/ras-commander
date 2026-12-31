"""Preprocessing launch and capture regressions using HEC-RAS examples."""

import importlib
import re
import shutil
import sys
from unittest.mock import Mock

import pytest

from ras_commander import RasExamples, init_ras_project
from ras_commander.RasPreprocess import RasPreprocess
from ras_commander._preprocess_inputs import _missing_preprocess_inputs

preprocess_module = importlib.import_module("ras_commander.RasPreprocess")


@pytest.fixture
def example_project(tmp_path, monkeypatch):
    requests = pytest.importorskip("requests")
    monkeypatch.setattr(RasExamples, "_zip_file_path", None)
    monkeypatch.setattr(RasExamples, "_folder_df", None)
    monkeypatch.setattr(RasExamples, "csv_file_path", tmp_path / "index.csv")
    try:
        RasExamples.get_example_projects("7.0.2")
    except requests.exceptions.RequestException as exc:
        pytest.skip(f"HEC-RAS 7.0.2 examples are unavailable: {exc}")

    executable = tmp_path / "7.0.1" / "Ras.exe"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(RasPreprocess, "_tcu_supervision_availability_error", lambda: None)
    monkeypatch.setattr(RasPreprocess, "_terminate_exact_preprocess_residue", lambda **_: ((), ()))

    def load(project_name, stem):
        folder = RasExamples.extract_project(project_name, output_path=tmp_path)
        return init_ras_project(
            folder / f"{stem}.prj", ras_version=executable, ras_object="new",
            hide_intro=True, load_hdf_metadata=False, load_results_summary=False,
        )

    return load


@pytest.mark.network
@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows filename resolution")
def test_inline_flow_case_variant_passes_preflight(example_project):
    project = example_project("Inline Structure with Gated Spillways", "Inline_3Gates")
    folder = project.project_folder
    plan = folder / "Inline_3Gates.p01"

    assert "Flow File=u01" in plan.read_text()
    assert "Inline_3gates.u01" in {path.name for path in folder.iterdir()}
    assert _missing_preprocess_inputs(
        project.prj_file, plan, folder / "Inline_3Gates.g01", folder / "Inline_3Gates.u01",
    ) == []


@pytest.mark.network
def test_preflight_ignores_unselected_components_and_warns_on_legacy_path(
    example_project, caplog,
):
    project = example_project("Example 17 - Unsteady Flow Application", "Diamond")
    folder = project.project_folder
    plan = folder / "Diamond.p01"
    flow = folder / "Diamond.u01"
    with project.prj_file.open("a") as stream:
        stream.write("\nPlan File=p99\nGeom File=g99\nUnsteady File=u99\n")
    with flow.open("a") as stream:
        stream.write("\nUse Restart=0\nPrior WS Filename=stale.ws\nRestart Filename=inactive.rst\n")

    assert _missing_preprocess_inputs(project.prj_file, plan, folder / "Diamond.g01", flow) == []
    assert "prior ws filename" in caplog.text
    assert "stale.ws" in caplog.text
    assert "inactive.rst" not in caplog.text


def _set_flow_setting(flow, key, value):
    """Replace a setting in the extracted flow file without recoding other lines."""
    entry = f"{key}={value}".encode("ascii")
    pattern = rb"(?m)^" + re.escape(key.encode("ascii")) + rb"=[^\r\n]*"
    content, replaced = re.subn(pattern, lambda _: entry, flow.read_bytes())
    if not replaced:
        content += b"\r\n" + entry + b"\r\n"
    flow.write_bytes(content)


@pytest.mark.network
@pytest.mark.parametrize(
    "flag, key, filename",
    [
        pytest.param("Use Prior WS", "Prior WS Filename", "prior.p99.hdf", id="prior-water-surface"),
        pytest.param("Use Restart", "Restart Filename", "prior.rst", id="restart"),
    ],
)
def test_preflight_requires_initial_condition_source_only_when_enabled(
    example_project, monkeypatch, flag, key, filename,
):
    project = example_project("Example 17 - Unsteady Flow Application", "Diamond")
    folder = project.project_folder
    plan, flow = folder / "Diamond.p01", folder / "Diamond.u01"
    geometry = folder / "Diamond.g01"
    source = folder / filename
    # This preflight checks path presence. Reuse a shipped HEC file for the
    # staged reference because the test never runs an initial-condition reader.
    shutil.copyfile(folder / "Diamond.g01.hdf", source)
    _set_flow_setting(flow, "Use Prior WS", "0")
    _set_flow_setting(flow, "Use Restart", "0")
    _set_flow_setting(flow, flag, "-1")
    _set_flow_setting(flow, key, source.name)
    assert _missing_preprocess_inputs(project.prj_file, plan, geometry, flow) == []

    source.unlink()
    launch = Mock(side_effect=AssertionError("HEC-RAS must not launch with missing inputs"))
    monkeypatch.setattr(preprocess_module.subprocess, "Popen", launch)
    result = RasPreprocess.preprocess_plan("01", ras_object=project, dialog_watchdog=False)
    launch.assert_not_called()
    assert not result.success
    assert f"{key}={source.resolve()}" in result.error

    _set_flow_setting(flow, flag, "0")
    assert _missing_preprocess_inputs(project.prj_file, plan, geometry, flow) == []


@pytest.mark.network
def test_preflight_asks_only_for_the_restart_file_when_both_are_on(example_project):
    project = example_project("Example 17 - Unsteady Flow Application", "Diamond")
    folder = project.project_folder
    flow = folder / "Diamond.u01"
    for key, value in [
        ("Use Prior WS", "-1"), ("Prior WS Filename", "prior.p99.hdf"),
        ("Use Restart", "-1"), ("Restart Filename", "prior.rst"),
    ]:
        _set_flow_setting(flow, key, value)
    missing = _missing_preprocess_inputs(project.prj_file, folder / "Diamond.p01", folder / "Diamond.g01", flow)
    assert missing == [f"Restart Filename={(folder / 'prior.rst').absolute()}"]


@pytest.mark.network
def test_preflight_requires_gridded_dss_only_when_precipitation_enabled(example_project, monkeypatch):
    project = example_project("BaldEagleCrkMulti2D", "BaldEagleDamBrk")
    folder = project.project_folder
    plan, flow = folder / "BaldEagleDamBrk.p06", folder / "BaldEagleDamBrk.u03"
    geometry = folder / "BaldEagleDamBrk.g09"
    source = folder / "Precipitation" / "precip.2018.09.dss"
    assert _missing_preprocess_inputs(project.prj_file, plan, geometry, flow) == []

    source.unlink()
    launch = Mock(side_effect=AssertionError("HEC-RAS must not launch with missing inputs"))
    monkeypatch.setattr(preprocess_module.subprocess, "Popen", launch)
    result = RasPreprocess.preprocess_plan("06", ras_object=project, dialog_watchdog=False)
    launch.assert_not_called()
    assert not result.success
    assert f"Gridded DSS Filename={source.resolve()}" in result.error

    _set_flow_setting(flow, "Precipitation Mode", "Disable")
    assert _missing_preprocess_inputs(project.prj_file, plan, geometry, flow) == []


@pytest.mark.network
def test_preflight_warns_for_missing_observed_dss(example_project, caplog):
    project = example_project("Example 17 - Unsteady Flow Application", "Diamond")
    folder = project.project_folder
    plan, flow = folder / "Diamond.p01", folder / "Diamond.u01"
    observed = folder / "observed-stage.dss"
    shutil.copyfile(folder / "Diamond.dss", observed)
    _set_flow_setting(flow, "Observed DSS Filename", observed.name)
    observed.unlink()

    assert _missing_preprocess_inputs(project.prj_file, plan, folder / "Diamond.g01", flow) == []
    assert any(
        record.levelname == "WARNING"
        and "observed dss filename" in record.getMessage()
        and str(observed.resolve()) in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.network
def test_missing_flow_text_with_hdf_sidecar_fails_before_launch(example_project, monkeypatch):
    project = example_project("Inline Structure with Gated Spillways", "Inline_3Gates")
    folder = project.project_folder
    (folder / "Inline_3gates.u01").unlink()
    assert (folder / "Inline_3Gates.u01.hdf").is_file()
    launch = Mock(side_effect=AssertionError("HEC-RAS must not launch with missing inputs"))
    monkeypatch.setattr(preprocess_module.subprocess, "Popen", launch)
    plan = folder / "Inline_3Gates.p01"
    original_plan = plan.read_bytes()

    result = RasPreprocess.preprocess_plan("01", ras_object=project, dialog_watchdog=False)

    launch.assert_not_called()
    assert not result
    assert f"Flow File={folder / 'Inline_3Gates.u01'}" in result.error
    assert plan.read_bytes() == original_plan


@pytest.mark.network
def test_preflight_reports_all_missing_paths(example_project, monkeypatch):
    project = example_project("Dam Breaching", "BaldEagleDamBrk")
    missing = ("BaldEagleDamBrk.g02", "Bald_Eagle_Creek.dss")
    for name in missing:
        (project.project_folder / name).unlink()
    launch = Mock(side_effect=AssertionError("HEC-RAS must not launch with missing inputs"))
    monkeypatch.setattr(preprocess_module.subprocess, "Popen", launch)

    result = RasPreprocess.preprocess_plan("03", ras_object=project, dialog_watchdog=False)

    launch.assert_not_called()
    assert not result
    assert f"Geom File={project.project_folder / missing[0]}" in result.error
    assert f"DSS File={project.project_folder / missing[1]}" in result.error


@pytest.mark.network
@pytest.mark.parametrize(
    "options, signal_detected, capture",
    [
        pytest.param({}, False, False, id="default-fallback"),
        pytest.param({"require_pre_solve": True}, False, False, id="strict-no-signal"),
        pytest.param({"require_pre_solve": True}, True, False, id="strict-late-signal"),
        pytest.param({"require_pre_solve": True}, True, True, id="strict-native-capture"),
    ],
)
def test_fast_completion_only_uses_full_result_in_default_mode(
    example_project, monkeypatch, options, signal_detected, capture,
):
    project = example_project("Example 17 - Unsteady Flow Application", "Diamond")
    folder = project.project_folder
    final_hdf = folder / "Diamond.p01.hdf"
    tmp_hdf = folder / "Diamond.p01.tmp.hdf"

    # This DSS file is an output destination for Diamond plan 01.
    (folder / "Diamond.dss").unlink()
    artifacts = {path: path.read_bytes() for path in (folder / "Diamond.b01", folder / "Diamond.x01")}

    def simulate_launch(*_args, **_kwargs):
        # Reuse a shipped HDF as the file written by the simulated engine.
        # Event Conditions inspection is stubbed because this is geometry data.
        shutil.copyfile(folder / "Diamond.g01.hdf", tmp_hdf if capture else final_hdf)
        for path, data in artifacts.items():
            path.write_bytes(data)
        return Mock(pid=12345, returncode=0, poll=Mock(return_value=0))

    launch = Mock(side_effect=simulate_launch)
    monitor = Mock()
    monitor.return_value.monitor_until_signal.return_value = signal_detected
    monitor.return_value.blocked_reason = None
    monitor.return_value.signal_source = None
    monkeypatch.setattr(preprocess_module.subprocess, "Popen", launch)
    monkeypatch.setattr(preprocess_module, "BcoMonitor", monitor)
    monkeypatch.setattr("ras_commander._preprocess_validation._event_condition_errors", lambda *_: [])
    monkeypatch.setattr("ras_commander._preprocess_validation._hdf_ras_major_version", lambda *_: None)

    result = RasPreprocess.preprocess_plan(
        "01", ras_object=project, clear_existing=capture, fix_line_endings=False,
        dialog_watchdog=False, **options,
    )

    launch.assert_called_once()
    if capture:
        assert result.success
        assert result.signal_source == "bco"
        assert not result.full_result_copied
        assert result.tmp_hdf_path == tmp_hdf
    elif options:
        assert not result
        assert "completed before the pre-solve signal" in result.error
        assert "no strict pre-solve bundle was captured" in result.error
        assert not result.full_result_copied
        assert result.tmp_hdf_path is None
        assert not tmp_hdf.exists()
    else:
        assert result.success
        assert result.signal_source == "full_result_copy"
        assert result.full_result_copied
        assert tmp_hdf.read_bytes() == final_hdf.read_bytes()
