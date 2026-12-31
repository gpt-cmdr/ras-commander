import importlib
import logging
from pathlib import Path

import pandas as pd
import psutil
import h5py
import pytest


raspreprocess_module = importlib.import_module("ras_commander.RasPreprocess")
RasPreprocess = raspreprocess_module.RasPreprocess

PREPROCESS_LOGGER = "ras_commander.RasPreprocess"


@pytest.fixture(autouse=True)
def _available_owned_tcu_supervision(monkeypatch):
    """Logging units simulate the Windows supervision available to their launcher."""
    monkeypatch.setattr(
        RasPreprocess,
        "_tcu_supervision_availability_error",
        staticmethod(lambda: None),
    )


class _FakeRasProject:
    def __init__(self, project_folder: Path):
        self.project_folder = Path(project_folder)
        self.project_name = "PreprocessProject"
        self.ras_exe_path = self.project_folder / "Ras.exe"
        self.plan_df = pd.DataFrame(
            [{"plan_number": "01", "Geom File": "g03"}]
        )

    def check_initialized(self):
        return None


class _FakeProcess:
    pid = 12345
    returncode = None

    def poll(self):
        return None


def _preprocess_records(caplog):
    return [record for record in caplog.records if record.name == PREPROCESS_LOGGER]


def _seed_project(tmp_path: Path) -> _FakeRasProject:
    project = _FakeRasProject(tmp_path / "project")
    project.project_folder.mkdir(parents=True)
    project.ras_exe_path.write_text("", encoding="utf-8")
    (project.project_folder / "PreprocessProject.prj").write_text(
        "Proj Title=PreprocessProject\n",
        encoding="utf-8",
    )
    (project.project_folder / "PreprocessProject.g03").write_text(
        "Geom Title=Preprocess Test\n", encoding="utf-8",
    )
    (project.project_folder / "PreprocessProject.p01").write_text(
        "Plan Title=Preprocess Test\nGeom File=g03\n",
        encoding="utf-8",
    )
    return project


def _write_preprocess_outputs(project_folder: Path):
    with h5py.File(project_folder / "PreprocessProject.p01.tmp.hdf", "w") as hdf:
        hdf.create_group("Event Conditions").attrs["Completed Successfully"] = True
        hdf.create_dataset("Payload", data=b"t" * 1024 * 1024)
    (project_folder / "PreprocessProject.b01").write_bytes(b"b" * 2048)
    (project_folder / "PreprocessProject.x03").write_bytes(b"x" * 4096)


def test_verify_preprocessing_is_debug_only(tmp_path, caplog):
    ras_obj = _seed_project(tmp_path)
    _write_preprocess_outputs(ras_obj.project_folder)
    caplog.set_level(logging.DEBUG, logger=PREPROCESS_LOGGER)

    assert RasPreprocess.verify_preprocessing("01", ras_object=ras_obj) is True

    records = _preprocess_records(caplog)
    info_messages = [
        record.getMessage()
        for record in records
        if record.levelno == logging.INFO
    ]
    debug_messages = [
        record.getMessage()
        for record in records
        if record.levelno == logging.DEBUG
    ]
    assert info_messages == []
    assert "All preprocessing files verified for plan 01" in debug_messages


@pytest.mark.synthetic_hdf_layout
def test_preprocess_plan_logs_start_and_final_info_only(
    tmp_path,
    monkeypatch,
    caplog,
):
    ras_obj = _seed_project(tmp_path)

    class FakeBcoMonitor:
        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, *, project_path, **_kwargs):
            self.project_path = Path(project_path)

        def monitor_until_signal(self, _process):
            _write_preprocess_outputs(self.project_path)
            return True

    monkeypatch.setattr(raspreprocess_module, "BcoMonitor", FakeBcoMonitor)
    monkeypatch.setattr(
        raspreprocess_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: _FakeProcess(),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_process_tree",
        staticmethod(
            lambda _process: raspreprocess_module.logger.debug(
                "HEC-RAS process tree terminated"
            )
        ),
    )
    caplog.set_level(logging.DEBUG, logger=PREPROCESS_LOGGER)

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras_obj,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is True
    records = _preprocess_records(caplog)
    info_messages = [
        record.getMessage()
        for record in records
        if record.levelno == logging.INFO
    ]
    debug_messages = [
        record.getMessage()
        for record in records
        if record.levelno == logging.DEBUG
    ]

    assert info_messages[0] == "Starting HEC-RAS preprocessing for plan 01"
    assert len(info_messages) == 2
    assert info_messages[1].startswith("Preprocessing complete for plan 01 in ")
    assert "tmp.hdf=1.0MB, b=2KB, x=4KB" in info_messages[1]
    assert all(str(ras_obj.project_folder) not in message for message in info_messages)
    assert any("Preprocessing signal detected; terminating HEC-RAS" in message for message in debug_messages)
    assert "HEC-RAS process tree terminated" in debug_messages
    assert any(str(result.tmp_hdf_path) in message for message in debug_messages)


@pytest.mark.synthetic_hdf_layout
def test_full_simulation_fallback_warning_is_concise(
    tmp_path,
    monkeypatch,
    caplog,
):
    ras_obj = _seed_project(tmp_path)
    (ras_obj.project_folder / "PreprocessProject.p01.hdf").write_bytes(b"h" * 1024)
    (ras_obj.project_folder / "PreprocessProject.b01").write_bytes(b"b" * 2048)
    (ras_obj.project_folder / "PreprocessProject.x03").write_bytes(b"x" * 4096)

    class CompletedProcess:
        pid = 12345
        returncode = 0

        def poll(self):
            return 0

    class FakeBcoMonitor:
        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            return None

        def monitor_until_signal(self, _process):
            # Represent the full simulation writing a fresh final HDF after
            # preprocessing began.
            with h5py.File(ras_obj.project_folder / "PreprocessProject.p01.hdf", "w") as hdf:
                hdf.create_group("Event Conditions").attrs["Completed Successfully"] = True
            return True

    monkeypatch.setattr(raspreprocess_module, "BcoMonitor", FakeBcoMonitor)
    monkeypatch.setattr(
        raspreprocess_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: CompletedProcess(),
    )
    caplog.set_level(logging.DEBUG, logger=PREPROCESS_LOGGER)

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras_obj,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is True
    assert result.signal_source == "full_result_copy"
    assert result.full_result_copied is True
    warning_messages = [
        record.getMessage()
        for record in _preprocess_records(caplog)
        if record.levelno == logging.WARNING
    ]
    debug_messages = [
        record.getMessage()
        for record in _preprocess_records(caplog)
        if record.levelno == logging.DEBUG
    ]

    assert warning_messages == [
        "Full simulation completed before early termination; copying "
        "PreprocessProject.p01.hdf to PreprocessProject.p01.tmp.hdf"
    ]
    assert all(str(ras_obj.project_folder) not in message for message in warning_messages)
    assert "Preprocessing complete; HEC-RAS process already exited" in debug_messages


@pytest.mark.synthetic_hdf_layout
def test_clear_existing_preserves_final_result_families(
    tmp_path,
    monkeypatch,
):
    ras_obj = _seed_project(tmp_path)
    hdf = ras_obj.project_folder / "PreprocessProject.p01.hdf"
    legacy = ras_obj.project_folder / "PreprocessProject.O01"
    hdf.write_bytes(b"existing hdf bytes")
    legacy.write_bytes(b"existing legacy bytes")

    class FakeBcoMonitor:
        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, *, project_path, **_kwargs):
            self.project_path = Path(project_path)

        def monitor_until_signal(self, _process):
            _write_preprocess_outputs(self.project_path)
            return True

    monkeypatch.setattr(raspreprocess_module, "BcoMonitor", FakeBcoMonitor)
    monkeypatch.setattr(
        raspreprocess_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: _FakeProcess(),
    )
    monkeypatch.setattr(
        RasPreprocess,
        "_terminate_process_tree",
        staticmethod(lambda _process: None),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras_obj,
        clear_existing=True,
        fix_line_endings=False,
    )

    assert result.success is True
    assert hdf.read_bytes() == b"existing hdf bytes"
    assert legacy.read_bytes() == b"existing legacy bytes"


def test_process_tree_cleanup_race_is_debug_when_direct_fallback_succeeds(
    monkeypatch,
    caplog,
):
    class VanishedLauncher:
        pid = 12345
        killed = False
        waited = False

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            assert timeout == 10
            self.waited = True

    launcher = VanishedLauncher()
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda _pid: (_ for _ in ()).throw(RuntimeError("launcher vanished")),
    )
    caplog.set_level(logging.DEBUG, logger=PREPROCESS_LOGGER)

    RasPreprocess._terminate_process_tree(launcher)

    assert launcher.killed is True
    assert launcher.waited is True
    records = _preprocess_records(caplog)
    assert not [record for record in records if record.levelno >= logging.WARNING]
    assert any(
        "falling back to process.kill()" in record.getMessage()
        for record in records
        if record.levelno == logging.DEBUG
    )


def test_full_simulation_fallback_rejects_unchanged_existing_hdf(
    tmp_path,
    monkeypatch,
):
    ras_obj = _seed_project(tmp_path)
    hdf = ras_obj.project_folder / "PreprocessProject.p01.hdf"
    hdf.write_bytes(b"unchanged existing result")
    (ras_obj.project_folder / "PreprocessProject.b01").write_bytes(b"b")
    (ras_obj.project_folder / "PreprocessProject.x03").write_bytes(b"x")

    class CompletedProcess:
        pid = 12345
        returncode = 0

        def poll(self):
            return 0

    class FakeBcoMonitor:
        @staticmethod
        def enable_detailed_logging(_plan_file):
            return True

        def __init__(self, **_kwargs):
            return None

        def monitor_until_signal(self, _process):
            return True

    monkeypatch.setattr(raspreprocess_module, "BcoMonitor", FakeBcoMonitor)
    monkeypatch.setattr(
        raspreprocess_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: CompletedProcess(),
    )

    result = RasPreprocess.preprocess_plan(
        "01",
        ras_object=ras_obj,
        clear_existing=False,
        fix_line_endings=False,
    )

    assert result.success is False
    assert result.full_result_copied is False
    assert result.signal_source == "bco"
    assert result.error == "Preprocessing did not generate: .p01.tmp.hdf"
    assert hdf.read_bytes() == b"unchanged existing result"


@pytest.mark.parametrize("plan_df", [None, pd.DataFrame()])
def test_preprocess_plan_falls_back_when_plan_df_missing_or_empty(
    tmp_path,
    monkeypatch,
    plan_df,
):
    """A None/empty plan_df falls back to plan-file parsing (PR #976 regression)."""
    ras_obj = _seed_project(tmp_path)
    ras_obj.plan_df = plan_df
    plan_file = ras_obj.project_folder / "PreprocessProject.p01"
    (ras_obj.project_folder / "PreprocessProject.prj").unlink()
    monkeypatch.setattr(
        raspreprocess_module.RasPlan,
        "get_plan_path",
        staticmethod(lambda _plan_number, _ras_object=None: str(plan_file)),
    )

    result = RasPreprocess.preprocess_plan("01", ras_object=ras_obj)

    assert result.success is False
    assert result.geometry_number == "03"
    assert "Project file not found" in result.error
