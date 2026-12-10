"""The eBFE organizer must not remap a missing input DSS to an unrelated file.

Regression for the Spring Creek (12040102) delivery: ``Spring.u01`` reads
HEC-HMS precipitation excess from ``100YR.dss``, which the archive omits. The
project's only DSS file holds HEC-RAS flow and stage output. The organizer
remapped the reference to that file and logged "Verified: File exists", which
turned a visible missing input into a wrong-file reference that blocks
headless HEC-RAS with a modal dialog.

The model tree here is a minimal synthetic stand-in (no delivered data): the
DSS files are real, written with the native ``ras-commander-fast-dss``
engine, and the tests skip when that optional engine is absent.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

from ras_commander.dss import RasDss
from ras_commander.sources.federal.ebfe_models import RasEbfeModels


MISSING_REFERENCE = r"..\..\..\..\HEC-HMS_v43\Spring\100YR.dss"
PRECIP_PATH = "//SPR/PRECIP-EXCESS//5MIN/RUN:01% ACE/"
FLOW_REFERENCE = "//SPR/FLOW//1HOUR/SPR_100YR/"


def _unsteady_text(dss_file: str, dss_path: str, use_dss: str = "True") -> str:
    return "\n".join([
        "Flow Title=100YR",
        "Program Version=5.07",
        "Boundary Location=                ,                ,        ,        ,"
        "                ,SPR_Mesh        ,                ,                                ,",
        "Interval=5MIN",
        "Precipitation Hydrograph= 0",
        f"DSS File={dss_file}",
        f"DSS Path={dss_path}",
        f"Use DSS={use_dss}",
        "Use Fixed Start Time=False",
        "",
    ])


@pytest.fixture
def native_dss(monkeypatch):
    pytest.importorskip("ras_commander_fast_dss")
    # The CI shadow job sets RAS_COMMANDER_DSS_BACKEND, which overrides
    # RasDss.backend and would start the JVM for these native-only writes.
    monkeypatch.delenv("RAS_COMMANDER_DSS_BACKEND", raising=False)
    monkeypatch.setattr(RasDss, "backend", "native")


def _write_output_dss(dss_file):
    """A stand-in for HEC-RAS output: flow and stage only, no precipitation."""
    times = pd.date_range("2019-05-01", periods=48, freq="h")
    for parameter in ("FLOW", "STAGE"):
        RasDss.write_timeseries(
            dss_file,
            f"//SPR/{parameter}//1HOUR/SPR_100YR/",
            times,
            np.linspace(1.0, 2.0, len(times)),
            units="CFS" if parameter == "FLOW" else "FEET",
            dss_version=7,
        )


@pytest.fixture
def spring_like_model(tmp_path, native_dss):
    ras_folder = tmp_path / "RAS Model"
    project = ras_folder / "Spring"
    project.mkdir(parents=True)
    (project / "Spring.prj").write_text(
        "Proj Title=Spring\nUnsteady File=u01\n", encoding="utf-8"
    )
    u01 = project / "Spring.u01"
    u01.write_text(_unsteady_text(MISSING_REFERENCE, PRECIP_PATH), encoding="utf-8")
    _write_output_dss(project / "Spring.dss")
    return ras_folder, project, u01


def test_missing_input_dss_is_not_remapped_to_unrelated_single_dss(
    spring_like_model, caplog
):
    ras_folder, _project, u01 = spring_like_model
    before = u01.read_text(encoding="utf-8")
    issues = []

    with caplog.at_level(logging.WARNING):
        corrected = RasEbfeModels._correct_dss_paths(ras_folder, issues=issues)

    assert corrected == 0
    assert u01.read_text(encoding="utf-8") == before
    assert len(issues) == 1
    issue = issues[0]
    assert issue["file"] == "100YR.dss"
    assert issue["referenced_by"] == "Spring.u01"
    assert issue["rejected_remap_target"] == "Spring.dss"
    assert issue["missing_pathnames"] == [PRECIP_PATH]
    assert issue["model_blocking"] is True and issue["valid"] is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(PRECIP_PATH in message and "Not remapping" in message for message in warnings)


def test_tree_standardization_also_keeps_the_missing_reference(spring_like_model):
    _ras_folder, project, u01 = spring_like_model
    RasEbfeModels._standardize_dss_inputs(project)
    text = u01.read_text(encoding="utf-8")
    assert f"DSS File={MISSING_REFERENCE}" in text
    assert "DSS Inputs" not in text.split("DSS File=", 1)[1].splitlines()[0]


def test_repair_text_references_also_keeps_the_missing_reference(
    spring_like_model, monkeypatch
):
    _ras_folder, project, u01 = spring_like_model
    monkeypatch.setattr(
        RasEbfeModels,
        "_project_text_files_for_repair",
        staticmethod(lambda _folder, _version: [u01]),
    )
    assert RasEbfeModels._repair_dss_text_references(project, None) == 0
    assert f"DSS File={MISSING_REFERENCE}" in u01.read_text(encoding="utf-8")


def test_dss_validation_reports_the_missing_input_as_model_blocking(spring_like_model):
    ras_folder, _project, _u01 = spring_like_model
    RasEbfeModels._correct_dss_paths(ras_folder)

    results = RasEbfeModels._validate_dss_files(ras_folder)

    files = [r for r in results if r.get("kind") != "reference"]
    references = [r for r in results if r.get("kind") == "reference"]
    assert [r["file"] for r in files] == ["Spring.dss"]
    assert files[0]["valid"] is True
    assert len(references) == 1
    assert references[0]["file"] == "100YR.dss"
    assert references[0]["model_blocking"] is True
    assert references[0]["valid"] is False
    assert references[0]["missing_pathnames"] == [PRECIP_PATH]


def test_remap_is_accepted_when_the_single_dss_holds_the_records(
    tmp_path, native_dss
):
    ras_folder = tmp_path / "RAS Model"
    project = ras_folder / "Model"
    project.mkdir(parents=True)
    _write_output_dss(project / "Model.dss")
    u01 = project / "Model.u01"
    # Renamed in the delivery; blank D part as HEC-RAS writes it.
    u01.write_text(
        _unsteady_text(r"C:\eBFE\old_name.dss", FLOW_REFERENCE), encoding="utf-8"
    )
    issues = []

    assert RasEbfeModels._correct_dss_paths(ras_folder, issues=issues) == 1
    assert "DSS File=.\\Model.dss\n" in u01.read_text(encoding="utf-8")
    assert issues == []
    assert [
        r for r in RasEbfeModels._validate_dss_files(ras_folder)
        if r.get("kind") == "reference"
    ] == []


def test_reference_that_reads_no_records_may_still_be_remapped(tmp_path, native_dss):
    ras_folder = tmp_path / "RAS Model"
    project = ras_folder / "Model"
    project.mkdir(parents=True)
    _write_output_dss(project / "Model.dss")
    u01 = project / "Model.u01"
    u01.write_text(
        _unsteady_text(r"C:\eBFE\old_name.dss", PRECIP_PATH, use_dss="False"),
        encoding="utf-8",
    )
    assert RasEbfeModels._correct_dss_paths(ras_folder) == 1
    assert "DSS File=.\\Model.dss\n" in u01.read_text(encoding="utf-8")


def test_unreadable_candidate_is_not_accepted_as_verified(
    tmp_path, caplog, native_dss
):
    ras_folder = tmp_path / "RAS Model"
    project = ras_folder / "Model"
    project.mkdir(parents=True)
    (project / "Model.dss").write_bytes(b"not a dss file" * 64)
    u01 = project / "Model.u01"
    u01.write_text(_unsteady_text(MISSING_REFERENCE, PRECIP_PATH), encoding="utf-8")
    issues = []

    with caplog.at_level(logging.WARNING):
        assert RasEbfeModels._correct_dss_paths(ras_folder, issues=issues) == 0

    assert f"DSS File={MISSING_REFERENCE}" in u01.read_text(encoding="utf-8")
    assert len(issues) == 1
    assert "could not read the catalog" in issues[0]["error"]


def test_unreadable_reference_outside_the_model_is_reported(tmp_path, native_dss):
    ras_folder = tmp_path / "RAS Model"
    project = ras_folder / "Model"
    project.mkdir(parents=True)
    damaged = tmp_path / "elsewhere" / "inputs.dss"
    damaged.parent.mkdir()
    damaged.write_bytes(b"not a dss file" * 64)
    (project / "Model.u01").write_text(
        _unsteady_text(str(damaged), FLOW_REFERENCE), encoding="utf-8"
    )

    issues = RasEbfeModels._audit_dss_references(ras_folder)

    assert len(issues) == 1
    assert issues[0]["referenced_by"] == "Model.u01"
    assert issues[0]["model_blocking"] is True and issues[0]["valid"] is False
    assert issues[0]["missing_pathnames"] == [FLOW_REFERENCE]
    assert "Could not read the catalog" in issues[0]["error"]


def test_record_reference_parser_pairs_files_paths_and_usage():
    content = "\n".join([
        "Boundary Location=a",
        "DSS File=inputs.dss",
        "DSS Path=//A/FLOW//1HOUR/RUN/",
        "Use DSS=True",
        "Boundary Location=b",
        "DSS Path=//A/STAGE//1HOUR/RUN/",
        "DSS File=inputs.dss",
        "Use DSS=False",
        "Boundary Location=c",
        "Gate Name=G1",
        "Gate DSS File=gates.dss",
        "Gate DSS Path=//A/GATE1//1HOUR/RUN/",
        "Gate Name=G2",
        "Gate DSS File=gates2.dss",
        "Gate DSS Path=//A/GATE2//1HOUR/RUN/",
        "Met BC=Precipitation|Mode=Gridded",
        "Met BC=Precipitation|Gridded Source=DSS",
        "Met BC=Precipitation|Gridded DSS Filename=grid.dss",
        "Met BC=Precipitation|Gridded DSS Pathname=/SHG/A/PRECIP///AORC/",
        "Met BC=Evapotranspiration|Mode=None",
        "Met BC=Evapotranspiration|Gridded DSS Filename=grid.dss",
        "Met BC=Evapotranspiration|Gridded DSS Pathname=/SHG/A/ET///X/",
        "",
    ])

    assert RasEbfeModels._required_dss_pathnames(content, "inputs.dss") == [
        "//A/FLOW//1HOUR/RUN/"
    ]
    assert RasEbfeModels._required_dss_pathnames(content, "gates.dss") == [
        "//A/GATE1//1HOUR/RUN/"
    ]
    assert RasEbfeModels._required_dss_pathnames(content, "gates2.dss") == [
        "//A/GATE2//1HOUR/RUN/"
    ]
    assert RasEbfeModels._required_dss_pathnames(content, "grid.dss") == [
        "/SHG/A/PRECIP///AORC/"
    ]
    assert RasEbfeModels._required_dss_pathnames(content, "absent.dss") == []
