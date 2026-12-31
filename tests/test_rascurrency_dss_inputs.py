"""Results currency must follow the DSS files an unsteady flow file reads.

A newer DSS file means a rerun, if the run can read every DSS file the plan uses.
If it cannot, the plan fails and the project is not changed. With no newer DSS file, one that
cannot be checked is a warning and the results are kept.

The text records use the layout HEC-RAS writes in the BaldEagleDamBrk example
(``.u07`` boundary DSS links and ``.u03`` gridded precipitation).
"""

import contextlib
import importlib
import logging
import os
from pathlib import Path

import h5py
import pytest
from _plan_hdf_doubles import write_minimal_plan_hdf

from ras_commander import RasPrj, init_ras_project
from ras_commander._preprocess_inputs import _missing_preprocess_inputs
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasCurrency import RasCurrency
from ras_commander.RasFlowOptimization import RasFlowOptimization

RESULT_TIME = 1_700_000_000
OLD, NEW = RESULT_TIME - 3600, RESULT_TIME + 3600


def _boundary(dss_file, use_dss="True", prefix="", station="137520"):
    return (
        f"Boundary Location=Bald Eagle Cr.  ,Lock Haven      ,{station}  ,        ,"
        "                ,                ,                ,                \r\n"
        "Interval=15MIN\r\nFlow Hydrograph= 0 \r\n"
        f"{prefix}DSS File={dss_file}\r\n"
        f"{prefix}DSS Path=//BALD EAGLE 40/FLOW/01JAN1999/15MIN/RUN:PMF-EVENT/\r\n"
        f"{prefix}Use DSS={use_dss}\r\n"
    )


def _gate(number, dss_file, use_dss="True"):
    return (
        f"Gate Name=Gate #{number}     \r\n"
        f"Gate DSS File={dss_file}\r\n"
        "Gate DSS Path=//GATE/OPENING/01JAN1999/1HOUR/RUN/\r\n"
        f"Gate Use DSS={use_dss}\r\nGate Time Interval=1HOUR\r\nGate Openings= 0 \r\n"
    )


def _gridded_precipitation(dss_file, enabled="Enable", mode="Gridded", source="DSS"):
    return (
        f"Precipitation Mode={enabled}\r\nWind Mode=No Wind Forces\r\n"
        f"Met BC=Precipitation|Mode={mode}\r\n"
        f"Met BC=Precipitation|Gridded Source={source}\r\n"
        f"Met BC=Precipitation|Gridded DSS Filename={dss_file}\r\n"
    )


def _stamp(path, when, content=b"dss"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (when, when))
    return path


def _project(root, flow_text, *, plan_dss="dss", flow="u01"):
    """Write a one-plan project with complete results newer than its text files."""
    folder = root / "model"
    executable = root / "6.6" / "Ras.exe"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    _stamp(
        folder / "Demo.prj", OLD,
        (
            "Proj Title=Demo\r\nCurrent Plan=p01\r\nDefault Exp/Contr=0.3,0.1\r\n"
            "English Units\r\nGeom File=g01\r\n"
            f"{'Unsteady' if flow[0] == 'u' else 'Flow'} File={flow}\r\n"
            "Plan File=p01\r\nDSS File=dss\r\nDSS File=inflow.dss\r\n"
        ).encode(),
    )
    _stamp(
        folder / "Demo.p01", OLD,
        (
            "Plan Title=Demo\r\nProgram Version=6.60\r\nShort Identifier=Demo\r\n"
            f"Geom File=g01\r\nFlow File={flow}\r\nDSS File={plan_dss}\r\n"
        ).encode(),
    )
    _stamp(folder / "Demo.g01", OLD, b"Geom Title=Demo\r\n")
    _stamp(
        folder / f"Demo.{flow}", OLD,
        ("Flow Title=Demo\r\nProgram Version=6.60\r\n" + flow_text).encode("cp1252"),
    )
    results = write_minimal_plan_hdf(folder / "Demo.p01.hdf")
    os.utime(results, (RESULT_TIME, RESULT_TIME))
    return init_ras_project(
        folder / "Demo.prj", executable, ras_object=RasPrj(), hide_intro=True,
        load_hdf_metadata=False, load_results_summary=False,
    )


def _current(project):
    public = RasCurrency.are_plan_results_current("01", project)
    execution = RasCurrency._are_plan_results_current_for_execution(
        "01", project, output_format="hdf"
    )
    assert public == execution
    return public


def _snapshot(folder):
    return {
        str(path.relative_to(folder)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in folder.rglob("*") if path.is_file()
    }


def _with_messages(project):
    """Add the message files of the prior run, and return every project file's bytes."""
    folder = project.project_folder
    _stamp(folder / "Demo.p01.computeMsgs.txt", RESULT_TIME, b"Complete Process\r\n")
    _stamp(folder / "Demo.bco01", RESULT_TIME, b"prior run\r\n")
    return _snapshot(folder)


@contextlib.contextmanager
def _locked(path):
    """Hold a file open with no sharing, as another Windows program can."""
    import _winapi

    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        with pytest.raises(PermissionError):
            path.open("rb")
        yield
    finally:
        _winapi.CloseHandle(handle)


windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and drives")


def _warnings(caplog):
    return [
        record.getMessage() for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name == "ras_commander.RasCurrency"
    ]


@pytest.mark.parametrize(
    "flow_text",
    [
        pytest.param(_boundary("inflow.dss"), id="boundary"),
        pytest.param(_boundary("inflow.dss", prefix="Gate "), id="gate-openings"),
        pytest.param(_gridded_precipitation(".\\inflow.dss"), id="gridded-precipitation"),
    ],
)
def test_newer_enabled_dss_makes_results_stale(tmp_path, flow_text):
    project = _project(tmp_path, flow_text)
    dss = _stamp(project.project_folder / "inflow.dss", OLD)
    assert _current(project)[0] is True

    os.utime(dss, (NEW, NEW))

    assert _current(project) == (
        False, "Plan 01 stale: inflow.dss modified after results"
    )


def test_equal_time_is_current(tmp_path):
    project = _project(tmp_path, _boundary("inflow.dss"))
    _stamp(project.project_folder / "inflow.dss", RESULT_TIME)
    assert _current(project)[0] is True


@pytest.mark.parametrize(
    "first, second, newer, stale",
    [
        ("True", "True", "gate1.dss", True),
        ("True", "True", "gate2.dss", True),
        ("True", "False", "gate1.dss", True),
        ("True", "False", "gate2.dss", False),
        ("False", "True", "gate1.dss", False),
        ("False", "True", "gate2.dss", True),
    ],
)
def test_each_gate_has_its_own_dss_file_and_flag(tmp_path, first, second, newer, stale):
    header = _boundary("", use_dss="False")
    project = _project(tmp_path, header + _gate(1, "gate1.dss", first) + _gate(2, "gate2.dss", second))
    folder = project.project_folder
    for name in ("gate1.dss", "gate2.dss"):
        _stamp(folder / name, NEW if name == newer else OLD)
    assert _current(project)[0] is not stale

    # The preprocessing check shares this parser: it needs each enabled file only.
    def missing():
        return _missing_preprocess_inputs(
            project.prj_file, folder / "Demo.p01", folder / "Demo.g01", folder / "Demo.u01"
        )

    assert missing() == []
    (folder / newer).unlink()
    assert missing() == ([f"Gate DSS File={folder / newer}"] if stale else [])


@pytest.mark.parametrize(
    "flow_text",
    [
        pytest.param(_boundary("inflow.dss", use_dss="False"), id="boundary"),
        pytest.param(_boundary("inflow.dss", "False", "Gate "), id="gate-openings"),
        pytest.param(
            _gridded_precipitation("inflow.dss", enabled="Disable"), id="precipitation-off"
        ),
        pytest.param(
            _gridded_precipitation("inflow.dss", mode="Constant"), id="constant-precipitation"
        ),
        pytest.param(
            _gridded_precipitation("inflow.dss", source="GDAL Raster File(s)"),
            id="raster-precipitation",
        ),
    ],
)
@pytest.mark.parametrize("when", [NEW, None], ids=["newer", "missing"])
def test_disabled_dss_does_not_affect_currency(tmp_path, caplog, flow_text, when):
    project = _project(tmp_path, flow_text)
    if when is not None:
        _stamp(project.project_folder / "inflow.dss", when)

    assert _current(project)[0] is True
    assert _warnings(caplog) == []


@pytest.mark.parametrize("newer", ["upstream.dss", "lateral.dss"])
def test_every_boundary_dss_is_checked(tmp_path, newer):
    project = _project(
        tmp_path, _boundary("upstream.dss") + _boundary("lateral.dss", station="81454")
    )
    for name in ("upstream.dss", "lateral.dss"):
        _stamp(project.project_folder / name, NEW if name == newer else OLD)

    assert _current(project) == (False, f"Plan 01 stale: {newer} modified after results")


@pytest.mark.parametrize(
    "plan_dss, reference, filename",
    [
        pytest.param("dss", "dss", "Demo.dss", id="project-dss-keyword"),
        pytest.param("dss", ".\\DEMO.dss", "Demo.dss", id="project-dss-by-name",
                     marks=pytest.mark.skipif(os.name != "nt", reason="Case-insensitive path")),
        pytest.param("shared.dss", "shared.dss", "shared.dss", id="plan-output-dss"),
    ],
)
def test_newer_dss_that_is_also_output_warns_and_stays_current(
    tmp_path, caplog, plan_dss, reference, filename,
):
    """HEC-RAS writes this file, so its time cannot show an inflow change.

    Rerunning on it would never settle: each plan's run would make the other
    plans in the project look stale.
    """
    project = _project(tmp_path, _boundary(reference), plan_dss=plan_dss)
    dss = _stamp(project.project_folder / filename, OLD)
    assert _current(project)[0] is True
    assert _warnings(caplog) == []

    os.utime(dss, (NEW, NEW))
    is_current, reason = RasCurrency.are_plan_results_current("01", project)

    assert is_current is True
    assert f"not verified: {filename}".lower() in reason.lower()
    (warning,) = _warnings(caplog)
    assert filename.lower() in warning.lower()
    assert "force_rerun=True" in warning


def test_repeated_references_to_one_file_warn_once(tmp_path, caplog):
    project = _project(
        tmp_path,
        _boundary("Demo.dss") + _boundary(".\\Demo.dss") + _boundary("dss")
        + _boundary("gone.dss") + _boundary(".\\gone.dss"),
    )
    _stamp(project.project_folder / "Demo.dss", NEW)

    _, reason = RasCurrency.are_plan_results_current("01", project)

    assert reason.endswith("DSS input not verified: Demo.dss, gone.dss")
    assert len(_warnings(caplog)) == 2


def test_separate_input_listed_in_project_file_is_still_an_input(tmp_path):
    """The .prj ``DSS File=`` list names viewed files, not only the output file."""
    project = _project(tmp_path, _boundary("inflow.dss"))
    assert "DSS File=inflow.dss" in Path(project.prj_file).read_text()
    _stamp(project.project_folder / "Demo.dss", NEW)
    _stamp(project.project_folder / "inflow.dss", NEW)

    assert _current(project) == (
        False, "Plan 01 stale: inflow.dss modified after results"
    )


def _directory(folder):
    (folder / "inflow.dss").mkdir()
    os.utime(folder / "inflow.dss", (NEW, NEW))


@pytest.mark.parametrize(
    "flow_text, prepare, name",
    [
        pytest.param(_boundary("inflow.dss"), None, "inflow.dss", id="missing-boundary"),
        pytest.param(_gridded_precipitation("inflow.dss"), None, "inflow.dss", id="missing-rain"),
        pytest.param(_gridded_precipitation(""), None, "file name is blank", id="unset-rain"),
        pytest.param(_boundary("inflow.dss"), _directory, "inflow.dss", id="directory"),
        pytest.param(_boundary("in\0flow.dss"), None, "in?flow.dss", id="embedded-nul"),
        pytest.param(_boundary("dss"), None, "Demo.dss", id="missing-project-dss"),
    ],
)
def test_dss_that_cannot_be_checked_warns_and_keeps_results(
    tmp_path, caplog, flow_text, prepare, name,
):
    project = _project(tmp_path, flow_text)
    if prepare:
        prepare(project.project_folder)

    is_current, reason = RasCurrency.are_plan_results_current("01", project)

    assert is_current is True
    assert "not verified" in reason and name in reason.split("not verified")[1]
    (warning,) = _warnings(caplog)
    assert name in warning and "force_rerun=True" in warning


def test_dss_records_in_a_description_are_ignored(tmp_path, caplog):
    """A description can quote a boundary. It must not count as one."""
    quoted = _boundary("quoted.dss") + _gate(1, "quoted.dss") + _gridded_precipitation("quoted.dss")
    project = _project(
        tmp_path,
        "BEGIN FILE DESCRIPTION:\r\n" + quoted + "END FILE DESCRIPTION:\r\n"
        + _boundary("inflow.dss", "False"),
    )
    folder = project.project_folder
    assert _current(project)[0] is True
    assert _warnings(caplog) == []
    assert _missing_preprocess_inputs(
        project.prj_file, folder / "Demo.p01", folder / "Demo.g01", folder / "Demo.u01"
    ) == []

    _stamp(folder / "quoted.dss", NEW)
    assert _current(project)[0] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and UNC references")
@pytest.mark.parametrize("anchor", ["absolute", "relative", "unmapped-drive"])
def test_windows_references_resolve_or_are_reported(tmp_path, anchor):
    external = tmp_path / "hydrology" / "inflow.dss"
    reference = {
        "absolute": str(external),
        "relative": "..\\hydrology\\inflow.dss",
        "unmapped-drive": "?:\\hydrology\\inflow.dss",
    }[anchor]
    project = _project(tmp_path, _boundary(reference))
    _stamp(external, OLD)
    assert _current(project)[0] is True
    if anchor == "unmapped-drive":
        assert "not verified: ?:\\hydrology\\inflow.dss" in _current(project)[1]
        return
    os.utime(external, (NEW, NEW))
    assert _current(project)[0] is False


def test_windows_reference_on_another_host_warns_and_stays_current(
    tmp_path, monkeypatch, caplog,
):
    """A drive path cannot be checked on Linux, so it must not force reruns."""
    project = _project(tmp_path, _boundary("Z:\\hydrology\\inflow.dss"))
    if os.name == "nt":
        module = importlib.import_module("ras_commander._preprocess_inputs")
        monkeypatch.setattr(module, "_resolve_reference", lambda owner, raw: None)

    is_current, reason = RasCurrency.are_plan_results_current("01", project)

    assert is_current is True
    assert "not verified: Z:\\hydrology\\inflow.dss" in reason
    (warning,) = _warnings(caplog)
    assert "Z:\\hydrology\\inflow.dss" in warning


def test_unreadable_flow_file_warns_and_keeps_results(tmp_path, monkeypatch, caplog):
    project = _project(tmp_path, _boundary("inflow.dss"))
    module = importlib.import_module("ras_commander._preprocess_inputs")

    def deny(path, **_kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(module, "_input_lines", deny)

    assert RasCurrency.are_plan_results_current("01", project)[0] is True
    (warning,) = _warnings(caplog)
    assert "references in Demo.u01" in warning


def test_steady_plan_ignores_dss_records(tmp_path, caplog):
    project = _project(tmp_path, _boundary("inflow.dss"), flow="f01")
    _stamp(project.project_folder / "inflow.dss", NEW)
    _stamp(project.project_folder / "Demo.dss", NEW)

    assert _current(project)[0] is True
    assert _warnings(caplog) == []


def test_current_reason_names_checked_files_and_limits(tmp_path):
    project = _project(tmp_path, _boundary("inflow.dss"))
    _stamp(project.project_folder / "inflow.dss", OLD)

    is_current, reason = _current(project)

    assert is_current is True
    assert "all inputs" not in reason
    for name in ("Demo.p01", "Demo.g01", "Demo.u01", "inflow.dss"):
        assert name in reason
    assert "terrain, land cover and other linked files are not checked" in reason


def test_input_file_mapping_is_unchanged(tmp_path):
    """Callers iterate this mapping, so DSS files stay out of it."""
    project = _project(tmp_path, _boundary("inflow.dss"))
    files = RasCurrency.get_plan_input_files("01", project)
    assert {key: path.name for key, path in files.items()} == {
        "plan": "Demo.p01", "geom": "Demo.g01", "flow": "Demo.u01",
    }


class _Launched(Exception):
    """Raised in place of launching HEC-RAS."""


@pytest.fixture
def launches(monkeypatch):
    """Stop compute_plan at the first step after every skip decision."""
    calls = []

    def record(plan_path, **_kwargs):
        calls.append(Path(plan_path))
        raise _Launched("HEC-RAS would launch here")

    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", staticmethod(lambda _ras: False))
    monkeypatch.setattr(
        "ras_commander._legacy_bridge_preflight.legacy_bridge_conversion_blocker", record
    )
    return calls


def test_compute_plan_reruns_after_inflow_dss_is_rewritten(tmp_path, launches):
    project = _project(tmp_path, _boundary("inflow.dss"))
    dss = _stamp(project.project_folder / "inflow.dss", OLD)

    assert RasCmdr.compute_plan("01", ras_object=project).success is True
    assert launches == []

    os.utime(dss, (NEW, NEW))
    result = RasCmdr.compute_plan("01", ras_object=project)

    assert result.success is False
    assert launches == [project.project_folder / "Demo.p01"]


def test_archived_results_without_their_dss_are_left_untouched(tmp_path, launches):
    """A rerun without the DSS file cannot succeed, so good results must survive."""
    project = _project(tmp_path, _boundary("inflow.dss"))
    before = _with_messages(project)
    assert RasCmdr.compute_plan("01", ras_object=project).success is True
    assert launches == []
    assert _snapshot(project.project_folder) == before


UNAVAILABLE = [
    pytest.param(_boundary("gone.dss"), "gone.dss", id="missing-boundary"),
    pytest.param(_gate(1, "gone.dss"), "gone.dss", id="missing-gate"),
    pytest.param(_gridded_precipitation("gone.dss"), "gone.dss", id="missing-rain"),
    pytest.param(_gridded_precipitation(""), "file name is blank", id="unset-rain"),
    pytest.param(_boundary("folder.dss"), "folder.dss", id="directory"),
    pytest.param(_boundary("in\0flow.dss"), "in?flow.dss", id="embedded-nul"),
]


@pytest.mark.parametrize("flow_text, name", UNAVAILABLE)
def test_newer_dss_with_another_unavailable_fails_and_changes_nothing(
    tmp_path, launches, flow_text, name,
):
    project = _project(tmp_path, _boundary("inflow.dss") + flow_text)
    _stamp(project.project_folder / "inflow.dss", NEW)
    (project.project_folder / "folder.dss").mkdir()
    before = _with_messages(project)

    assert RasCurrency.are_plan_results_current("01", project) == (
        False, "Plan 01 stale: inflow.dss modified after results"
    )
    result = RasCmdr.compute_plan("01", ras_object=project)

    assert result.success is False
    assert launches == []
    assert _snapshot(project.project_folder) == before
    error = result.execution_details["failure_detail"]
    assert "inflow.dss is newer" in error
    assert name in error and "force_rerun=True" in error

    RasCmdr.compute_plan("01", ras_object=project, force_rerun=True)
    assert len(launches) == 1


@windows_only
@pytest.mark.parametrize("newer", ["locked.dss", "inflow.dss"])
def test_newer_dss_with_a_locked_file_fails_and_changes_nothing(tmp_path, launches, newer):
    """The other program's lock lets the file be found and dated, but not read."""
    project = _project(tmp_path, _boundary("locked.dss") + _boundary("inflow.dss"))
    folder = project.project_folder
    for dss in ("locked.dss", "inflow.dss"):
        _stamp(folder / dss, NEW if dss == newer else OLD)
    before = _with_messages(project)

    with _locked(folder / "locked.dss"):
        assert RasCurrency.are_plan_results_current("01", project)[0] is False
        result = RasCmdr.compute_plan("01", ras_object=project)
        assert launches == []

    assert result.success is False
    assert "could not read locked.dss" in result.execution_details["failure_detail"]
    assert _snapshot(folder) == before
    RasCmdr.compute_plan("01", ras_object=project)
    assert len(launches) == 1, "the plan must rerun once the lock is gone"


@windows_only
def test_locked_dss_that_is_not_newer_warns_and_keeps_results(tmp_path, launches, caplog):
    project = _project(tmp_path, _boundary("locked.dss"))
    with _locked(_stamp(project.project_folder / "locked.dss", OLD)):
        assert RasCmdr.compute_plan("01", ras_object=project).success is True
    assert launches == []
    (warning,) = _warnings(caplog)
    assert "locked.dss" in warning


@pytest.mark.parametrize("reason", ["plan", "geometry", "flow", "no-results", "fast-unsteady"])
def test_another_reason_to_rerun_ignores_an_unavailable_dss(
    tmp_path, launches, monkeypatch, reason,
):
    project = _project(tmp_path, _boundary("inflow.dss") + _boundary("gone.dss"))
    folder = project.project_folder
    _stamp(folder / "inflow.dss", NEW)
    newer = {"plan": "Demo.p01", "geometry": "Demo.g01", "flow": "Demo.u01"}.get(reason)
    if newer:
        os.utime(folder / newer, (NEW, NEW))
    elif reason == "no-results":
        (folder / "Demo.p01.hdf").unlink()
    else:
        module = importlib.import_module("ras_commander.RasFastUnsteady")
        monkeypatch.setattr(module, "_published_by_rust", lambda _path: True)

    RasCmdr.compute_plan("01", ras_object=project)

    assert launches == [folder / "Demo.p01"]


# --- Staged copies whose DSS reference leaves the project folder -----------


EXTERNAL = "..\\hydrology\\inflow.dss"


def _external_project(tmp_path, dss_time):
    project = _project(tmp_path / "source", _boundary(EXTERNAL))
    dss = _stamp(tmp_path / "source" / "hydrology" / "inflow.dss", dss_time)
    return project, dss


@pytest.mark.parametrize("beside_copy", [None, OLD, NEW], ids=["absent", "older", "newer"])
@pytest.mark.parametrize("dss_time", [OLD, NEW], ids=["old", "new"])
def test_dest_folder_copy_never_uses_an_unrelated_dss(
    tmp_path, launches, caplog, dss_time, beside_copy,
):
    """An unrelated file beside the copy must not decide currency or be computed from."""
    project, _ = _external_project(tmp_path, dss_time)
    before = _with_messages(project)
    destination = tmp_path / "elsewhere" / "copy"
    if beside_copy is not None:
        _stamp(tmp_path / "elsewhere" / "hydrology" / "inflow.dss", beside_copy)
    if dss_time == NEW:
        _stamp(destination / "Demo.p01.hdf", RESULT_TIME, b"earlier run kept here")

    result = RasCmdr.compute_plan(
        "01", ras_object=project, dest_folder=destination, overwrite_dest=True
    )

    assert launches == []
    assert _warnings(caplog) == []
    assert _snapshot(project.project_folder) == before
    assert result.success is (dss_time == OLD)
    if dss_time == NEW:
        assert EXTERNAL in result.execution_details["failure_detail"]
        assert [path.read_bytes() for path in destination.iterdir()] == [b"earlier run kept here"]


def test_dest_folder_copy_reruns_when_it_reads_the_same_dss(tmp_path, launches, caplog):
    project, _ = _external_project(tmp_path, NEW)
    destination = tmp_path / "source" / "copy"
    RasCmdr.compute_plan("01", ras_object=project, dest_folder=destination)
    assert launches == [destination / "Demo.p01"]
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "project_folder, copy, reference, same_file",
    [
        pytest.param("model", "elsewhere/Demo", "..\\Demo\\inflow.dss", False, id="into-the-copy"),
        pytest.param("Demo", "elsewhere/copy", "..\\Demo\\inflow.dss", False, id="out-of-the-copy"),
        pytest.param("Demo", "source/copy", "..\\Demo\\inflow.dss", True, id="same-parent"),
        pytest.param("Demo", "elsewhere/Demo", "..\\Demo\\inflow.dss", True, id="same-name"),
        pytest.param("model", "elsewhere/copy", ".\\inflow.dss", True, id="inside"),
        pytest.param("model", "elsewhere/copy", "absolute", True, id="absolute"),
    ],
)
def test_reference_meaning_comes_from_the_original_project(
    tmp_path, launches, project_folder, copy, reference, same_file,
):
    """The copy's own folder name must not turn an outside file into an inside one."""
    parent = tmp_path / "source"
    if reference == "absolute":
        reference = str(parent / "model" / "inflow.dss")
    project = _project(parent, _boundary(reference))
    if project_folder != "model":
        project.project_folder.rename(parent / project_folder)
        project = init_ras_project(
            parent / project_folder / "Demo.prj", project.ras_exe_path, ras_object=RasPrj(),
            hide_intro=True, load_hdf_metadata=False, load_results_summary=False,
        )
    folder = project.project_folder
    _stamp(folder / "inflow.dss", OLD)  # Inside the project, and so inside each copy.
    _stamp(folder / reference.replace("\\", "/"), NEW)

    result = RasCmdr.compute_plan("01", ras_object=project, dest_folder=tmp_path / copy)

    assert result.success is False
    assert len(launches) == (1 if same_file else 0)
    assert (tmp_path / copy).exists() is same_file


@pytest.mark.parametrize("same_file", [True, False])
def test_forced_copy_warns_only_when_its_dss_is_not_the_original(
    tmp_path, launches, caplog, same_file,
):
    project, _ = _external_project(tmp_path, OLD)
    parent = tmp_path / ("source" if same_file else "elsewhere")

    RasCmdr.compute_plan(
        "01", ras_object=project, dest_folder=parent / "copy", force_rerun=True
    )

    assert len(launches) == 1
    assert len(_warnings(caplog)) == (0 if same_file else 1)


@pytest.mark.parametrize("error, hidden", [(PermissionError, True), (TypeError, False)])
def test_only_file_errors_are_ignored_by_the_copy_warning(
    tmp_path, launches, monkeypatch, error, hidden,
):
    """An unreadable file must not stop a forced run. A programming error must show."""
    project, _ = _external_project(tmp_path, OLD)

    def fail(*_args, **_kwargs):
        raise error("no")

    monkeypatch.setattr("ras_commander._preprocess_inputs._input_lines", fail)
    result = RasCmdr.compute_plan(
        "01", ras_object=project, dest_folder=tmp_path / "elsewhere" / "copy", force_rerun=True
    )

    assert result.success is False
    assert len(launches) == (1 if hidden else 0)


@pytest.mark.parametrize("dss_name", ["Demo.dss", "shared.dss"])
def test_copy_recognises_the_original_projects_output_dss(
    tmp_path, launches, caplog, dss_name,
):
    output = tmp_path / "source" / "model" / dss_name
    project = _project(tmp_path / "source", _boundary(output), plan_dss=dss_name)
    _stamp(output, NEW)

    assert _current(project)[0] is True
    caplog.clear()
    result = RasCmdr.compute_plan(
        "01", ras_object=project, dest_folder=tmp_path / "elsewhere" / "copy"
    )

    assert result.success is True
    assert launches == []
    assert len(_warnings(caplog)) == 1


@pytest.fixture
def local_worker(tmp_path, monkeypatch):
    """LocalWorker with a solver that, like HEC-RAS, needs the DSS file it reads."""
    module = importlib.import_module("ras_commander.remote.LocalWorker")
    runs = []

    def solve(plan_number, ras_object, **_kwargs):
        folder = Path(ras_object.project_folder)
        flow = (folder / "Demo.u01").read_text()
        reference = flow.split("DSS File=")[1].splitlines()[0]
        readable = (folder / reference.replace("\\", "/")).is_file()
        runs.append(readable)
        if readable:
            written = write_minimal_plan_hdf(folder / "Demo.p01.hdf", marker="worker run")
            os.utime(written, (NEW + 60, NEW + 60))
        return readable

    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(solve))

    def execute(project):
        worker = module.LocalWorker(
            worker_type="local", worker_id="local-dss", queue_priority=0,
            worker_folder=str(tmp_path / "workers"), ras_exe_path=str(project.ras_exe_path),
        )
        return module.execute_local_plan(
            worker=worker, plan_number="01", ras_obj=project, num_cores=1,
            clear_geompre=False, copy_geometry_outputs=False,
        )

    return execute, runs


def test_local_worker_settles_after_one_run_when_dss_is_in_the_project(tmp_path, local_worker):
    execute, runs = local_worker
    project = _project(tmp_path / "source", _boundary("inflow.dss"))
    _stamp(project.project_folder / "inflow.dss", NEW)

    assert execute(project) is True
    assert runs == [True]
    assert execute(project) is True
    assert runs == [True], "the plan stayed stale after its run"


@pytest.mark.parametrize("beside_copy", [False, True], ids=["absent", "unrelated"])
@pytest.mark.parametrize("reference", ["..\\..\\hydrology\\inflow.dss", "..\\Demo\\inflow.dss"])
def test_local_worker_refuses_a_dss_its_copy_would_not_read(
    tmp_path, local_worker, caplog, reference, beside_copy,
):
    """Known limit: the copy does not carry DSS files from outside the project."""
    execute, runs = local_worker
    project = _project(tmp_path / "source" / "jobs", _boundary(reference))
    dss = _stamp(project.project_folder / reference.replace("\\", "/"), OLD)
    if beside_copy:
        _stamp(tmp_path / "workers" / "hydrology" / "inflow.dss", NEW, b"unrelated")
        _stamp(project.project_folder / "inflow.dss", NEW, b"unrelated")
    before = _with_messages(project)

    assert execute(project) is True
    assert runs == [], "a current plan was rerun because its copy lost the DSS file"
    assert _warnings(caplog) == []

    os.utime(dss, (NEW, NEW))
    caplog.clear()
    assert execute(project) is False
    assert runs == []
    assert _snapshot(project.project_folder) == before
    assert any(
        reference in record.getMessage() and "force_rerun=True" in record.getMessage()
        for record in caplog.records if record.levelno == logging.ERROR
    )


@pytest.mark.parametrize("reference", ["dss", "gone.dss"], ids=["shared", "missing"])
def test_local_worker_checks_a_current_plan_once(
    tmp_path, local_worker, monkeypatch, caplog, reference,
):
    execute, runs = local_worker
    project = _project(tmp_path / "source", _boundary(reference))
    _stamp(project.project_folder / "Demo.dss", NEW)
    checks = []
    evaluate = RasCurrency._evaluate_result_currency
    monkeypatch.setattr(
        RasCurrency, "_evaluate_result_currency",
        staticmethod(lambda *a, **k: checks.append(a) or evaluate(*a, **k)),
    )

    assert execute(project) is True
    assert runs == []
    assert len(checks) == 1
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("route", ["compute_parallel", "compute_test_mode"])
def test_copies_beside_the_project_keep_their_external_dss(
    tmp_path, monkeypatch, caplog, route,
):
    """These copies sit beside the project, so ``..`` leads to the same file."""
    project, _ = _external_project(tmp_path, OLD)
    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(lambda *a, **k: False))

    getattr(RasCmdr, route)("01", ras_object=project)

    assert _warnings(caplog) == []


def test_parallel_copies_elsewhere_warn_about_external_dss(tmp_path, monkeypatch, caplog):
    project, _ = _external_project(tmp_path, OLD)
    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(lambda *a, **k: False))

    RasCmdr.compute_parallel(
        "01", ras_object=project, max_workers=1, dest_folder=tmp_path / "elsewhere" / "copy"
    )

    (warning,) = _warnings(caplog)
    assert EXTERNAL in warning


@pytest.mark.parametrize(
    "reference, reaches_host",
    [
        pytest.param(EXTERNAL, False, id="outside"),
        pytest.param("inflow.dss", True, id="inside"),
        pytest.param("dss", True, id="project-dss"),
        pytest.param("absolute", False, id="local-drive", marks=windows_only),
    ],
)
@pytest.mark.parametrize("force", [False, True])
def test_psexec_needs_a_dss_the_other_computer_can_read(
    tmp_path, monkeypatch, caplog, reference, reaches_host, force,
):
    module = importlib.import_module("ras_commander.remote.PsexecWorker")
    if reference == "absolute":
        reference = str(tmp_path / "source" / "model" / "inflow.dss")
    # The plan's own output DSS never makes it stale, so another input does.
    project = _project(tmp_path / "source", _boundary(reference) + _boundary("other.dss"))
    folder = project.project_folder
    for name in (reference, "Demo.dss", "other.dss"):
        _stamp(folder / name.replace("\\", "/"), NEW)
    before = _with_messages(project)
    launched = []

    def launch(*_args, **_kwargs):
        launched.append(_warnings(caplog))
        raise OSError("no remote host in this test")

    monkeypatch.setattr(module.subprocess, "run", launch)
    monkeypatch.setattr(module, "convert_unc_to_local_path", lambda name, *_args: name)
    share = tmp_path / "share"
    share.mkdir()
    worker = module.PsexecWorker(
        worker_type="psexec", worker_id="ps", hostname="host", share_path=str(share),
        worker_folder=str(share), ras_exe_path=str(project.ras_exe_path), session_id=1,
        psexec_path="fake",
    )

    assert module.execute_psexec_plan(
        worker, "01", project, 1, False, force_rerun=force, autoclean=False
    ) is False

    assert _snapshot(folder) == before
    assert len(launched) == (1 if reaches_host or force else 0)
    if launched:
        about = [text for text in launched[0] if "does not lead to" in text]
        assert len(about) == (0 if reaches_host else 1)
    else:
        assert list(share.iterdir()) == []
        assert any(
            reference in record.getMessage() for record in caplog.records
            if record.levelno == logging.ERROR
        )


def test_table_rows_are_not_decoded(tmp_path):
    """Large inflow tables are dropped before the settings are parsed."""
    module = importlib.import_module("ras_commander._preprocess_inputs")
    project = _project(tmp_path, "BEGIN FILE DESCRIPTION:\r\ncaf\xe9\r\nEND FILE DESCRIPTION:\r\n"
                       + _boundary("inflow.dss") + "       1       2\r\n" * 1000)
    flow = project.project_folder / "Demo.u01"
    lines = module._input_lines(flow, settings_only=True)
    assert len(lines) < 20
    assert list(module._file_records(lines)) == list(module._file_records(module._input_lines(flow)))


@pytest.mark.parametrize("staged", [False, True], ids=["in-place", "dest-folder"])
def test_refused_plan_returns_no_earlier_optimization_trials(tmp_path, launches, staged):
    project = _project(tmp_path, _boundary("inflow.dss") + _boundary("gone.dss", station="1"))
    dss = _stamp(project.project_folder / "inflow.dss", OLD)
    results = project.project_folder / "Demo.p01.hdf"
    with h5py.File(results, "a") as hdf:
        messages = hdf["Results/Summary/Compute Messages (text)"]
        text = messages[()]
        text = text[0] if messages.shape else text
        del hdf["Results/Summary/Compute Messages (text)"]
        hdf["Results/Summary/Compute Messages (text)"] = [
            b"Hydro Flow Optimization Stage, Target 3963.5 ft at Vantage\n"
            b"Optimization trial # 1 Ratio 0.900 Difference 0.1 Target 3963.5 Computed 3963.6\n"
            + text
        ]
    os.utime(results, (RESULT_TIME, RESULT_TIME))
    assert len(RasFlowOptimization.get_trial_results("01", ras_object=project)) == 1
    os.utime(dss, (NEW, NEW))
    options = {"dest_folder": tmp_path / "copy"} if staged else {}

    result = RasFlowOptimization.compute_plan_and_get_trials("01", ras_object=project, **options)

    assert not result["compute_result"]
    assert "The project was not changed." in result["compute_result"].execution_details["failure_detail"]
    assert result["trial_results"].empty
    assert list(result["trial_results"].columns) == RasFlowOptimization.TRIAL_RESULT_COLUMNS
    assert launches == []
    assert not (tmp_path / "copy").exists()
