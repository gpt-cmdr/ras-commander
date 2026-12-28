"""Contract tests for fast-unsteady exit 4 and the omitted-outputs record.

The engine exits 0 when it wrote the results HDF and found nothing omitted,
and 4 when it admitted and solved the plan but did not produce outputs the
plan requests. It lists those in ``<RESULT_HDF>.omitted_outputs.json``
(schema ``fast-unsteady-omitted-outputs/v1``) and in its reports. A family it
could not check, such as a plan-text key when the plan text is not beside the
plan HDF, is listed under ``unchecked``.

These tests run ``RasFastUnsteady._compute`` on the real JunctionHydraulics
example with native preprocessing replaced by a double and the CLI replaced
by a stand-in that follows the documented rules. No HEC-RAS or fast-unsteady
executable runs.
"""

import importlib
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ras_commander import RasCmdr, RasExamples, init_ras_project
from ras_commander.RasPreprocess import RasPreprocess

fu = importlib.import_module("ras_commander.RasFastUnsteady")

PLAN = "04"

#: One plan request per family, as the engine reports it.
REQUESTS = {
    "dss_output": ("dss_file", "boundary_sidecar", "b04", "Write DSS File", "T"),
    "dss_calibrated_roughness": (
        "calibrated_roughness_records",
        "boundary_sidecar",
        "b04",
        "Write DSS File",
        "T",
    ),
    "reference_output": (
        "reference_lines",
        "geometry_hdf",
        "g01.hdf",
        "Reference Lines",
        "1",
    ),
    "connection_output": (
        "connection_series",
        "geometry_hdf",
        "g01.hdf",
        "Connections",
        "1",
    ),
    "encroachment_output": (
        "unsteady_encroachment_results",
        "plan_hdf",
        "p04.tmp.hdf",
        "Plan Data/Encroachments",
        "present",
    ),
    "restart_write": (
        "restart_file_at_time",
        "boundary_sidecar",
        "b04",
        "Write Restart File",
        "T T",
    ),
    "write_detailed": ("detailed_output", "plan_text", "p04", "Write Detailed", "1"),
    "computation_level_output": (
        "computation_level_output",
        "plan_text",
        "p04",
        "Computation Level Output Flow",
        "True",
    ),
    "hdf_additional_output": (
        "additional_output_variables",
        "plan_hdf",
        "p04.tmp.hdf",
        "HDF Additional Output Variables",
        "Cell Velocity",
    ),
}
#: Every ``FAMILY_*`` constant of the engine's ``omitted_outputs.rs``, on its main
#: branch and on the open branches that add one (``--dss-by-host``), 2026-12-26.
ENGINE_FAMILIES = {
    "restart_write",
    "dss_output",
    "dss_calibrated_roughness",
    "write_detailed",
    "computation_level_output",
    "hdf_additional_output",
    "connection_output",
    "encroachment_output",
    "reference_output",
}
PLAN_TEXT_FAMILIES = ("write_detailed", "computation_level_output")


class FakeEngine:
    """Stand-in for the fast-unsteady CLI, following its documented rules."""

    def __init__(
        self,
        families=(),
        *,
        unknown=None,
        exit_code=None,
        unchecked=(),
        record_file=True,
        schema=fu.OMITTED_OUTPUTS_SCHEMA,
        solve_extra=(),
    ):
        self.families = tuple(families)
        self.unknown = unknown
        self.forced_exit = exit_code
        self.unchecked = tuple(unchecked)
        self.record_file = record_file
        self.schema = schema
        self.solve_extra = tuple(solve_extra)
        self.calls = []
        self.plan_text_seen = None

    def _record(self, plan_hdf, command):
        stem = plan_hdf.name.split(".p", 1)[0]
        plan_text = plan_hdf.with_name(f"{stem}.p{PLAN}")
        self.plan_text_seen = plan_text.is_file()
        entries, unchecked = [], []
        families = self.families + (self.solve_extra if command == "solve" else ())
        for family in families:
            if family in PLAN_TEXT_FAMILIES and not plan_text.is_file():
                unchecked.append(
                    {
                        "family": family,
                        "reason": "no plan text beside the plan HDF: the key is "
                        "not in the bundle",
                    }
                )
                continue
            output, source, suffix, key, value = REQUESTS[family]
            entries.append(
                {
                    "family": family,
                    "output": output,
                    "requests": [
                        {
                            "source": source,
                            "file": f"{stem}.{suffix}",
                            "plan_key": key,
                            "value": value,
                        }
                    ],
                    "reason": f"fast-unsteady does not produce {output}.",
                }
            )
        if self.unknown:
            entries.append(
                {
                    "family": self.unknown,
                    "output": "something_new",
                    "requests": [],
                    "reason": "a family this library does not know",
                }
            )
        for family in self.unchecked:
            unchecked.append({"family": family, "reason": "could not be checked"})
        return {
            "schema": self.schema,
            "parity_scope": "results_hdf_only",
            "warning_exit_code": 4,
            "entries": entries,
            "unchecked": unchecked,
            "inspected": {
                "boundary_sidecar": f"{stem}.b{PLAN}",
                "plan_text": plan_text.name if plan_text.is_file() else None,
            },
        }

    def _code(self, record):
        if self.forced_exit is not None:
            return self.forced_exit
        return 4 if record["entries"] else 0

    def run(self, argv, **_kwargs):
        command = argv[1]
        self.calls.append(command)
        plan_hdf = Path(argv[2])
        record = self._record(plan_hdf, command)
        code = self._code(record)
        if command == "capabilities":
            report = {
                "schema": "fast-unsteady-capabilities/v1",
                "verdict": "supported",
                "features": [],
                "omitted_outputs": record,
            }
        else:
            out = Path(argv[argv.index("--out") + 1])
            out.write_bytes(b"rust result")
            record_path = Path(f"{out}{fu.OMITTED_OUTPUTS_SUFFIX}")
            if record["entries"] and self.record_file:
                record_path.write_text(json.dumps(record), encoding="utf-8")
            report = {
                "schema": "fast-unsteady-solve/v1",
                "verdict": "written",
                "solution": "computed",
                "exit_code": code,
                "omitted_outputs_file": (
                    str(record_path) if record["entries"] and self.record_file else None
                ),
            }
            if self.record_file:
                report["omitted_outputs"] = record
        return subprocess.CompletedProcess(argv, code, json.dumps(report), "")


@pytest.fixture
def source(tmp_path, monkeypatch):
    project = RasExamples.extract_project(
        "JunctionHydraulics", output_path=tmp_path / "src"
    )
    ras = init_ras_project(project, "7.0", ras_object="new")
    cli = tmp_path / "fast-unsteady.exe"
    cli.write_bytes(b"not run")
    monkeypatch.setattr(fu, "_resolve_cli", lambda executable: cli)
    monkeypatch.setattr(fu, "_environment", lambda libm: (dict(os.environ), None))
    monkeypatch.setattr(fu, "_verify_output", lambda path: None)
    monkeypatch.setattr(
        RasCmdr,
        "inspect_plan_processes",
        staticmethod(
            lambda *a, **k: SimpleNamespace(complete=True, matched=[], to_dict=lambda: {})
        ),
    )
    return ras


def _bundle_preprocess(subfolder=None, *, enable_detailed=False):
    def preprocess(number, *, ras_object, **_kwargs):
        folder = Path(ras_object.project_folder)
        if enable_detailed:
            from ras_commander.RasBco import BcoMonitor

            BcoMonitor.enable_detailed_logging(folder / f"{ras_object.project_name}.p{number}")
        if subfolder:
            folder = folder / subfolder
            folder.mkdir()
        paths = []
        for suffix in ("tmp.hdf", f"b{number}", f"x{number}"):
            path = folder / f"{ras_object.project_name}.p{number}.{suffix}"
            path.write_bytes(b"bundle")
            paths.append(path)
        return SimpleNamespace(
            elapsed_seconds=0.1,
            signal_source="test",
            full_result_copied=False,
            tmp_hdf_path=paths[0],
            b_file_path=paths[1],
            x_file_path=paths[2],
            error=None,
        )

    return preprocess


def _install(monkeypatch, engine, *, subfolder=None):
    monkeypatch.setattr(
        RasPreprocess, "preprocess_plan", staticmethod(_bundle_preprocess(subfolder))
    )
    monkeypatch.setattr(
        fu,
        "subprocess",
        SimpleNamespace(run=engine.run, TimeoutExpired=subprocess.TimeoutExpired),
    )


def _run(ras, tmp_path, accept=None, dest="run"):
    return fu.RasFastUnsteady._compute(
        PLAN,
        ras,
        tmp_path / dest,
        executable=None,
        intel_libm=None,
        num_cores=None,
        overwrite_dest=False,
        verify=False,
        max_runtime=None,
        dialog_watchdog=False,
        accept_omitted_outputs=accept,
    )


def _published(ras, tmp_path):
    return (tmp_path / "run" / f"{ras.project_name}.p{PLAN}.hdf").is_file()


def test_every_engine_omission_family_is_known_and_covered():
    assert set(fu.OMISSION_FAMILIES) == ENGINE_FAMILIES == set(REQUESTS)
    assert len(fu.OMISSION_FAMILIES) == len(ENGINE_FAMILIES)


def test_exit_0_without_record_is_success(source, tmp_path, monkeypatch):
    engine = FakeEngine()
    _install(monkeypatch, engine)

    result = _run(source, tmp_path)

    assert result.success, result.execution_details.get("failure_detail")
    assert engine.calls == ["capabilities", "solve"]
    summary = result.execution_details["omitted_outputs"]
    assert (summary["exit_code"], summary["entries"], summary["unchecked"]) == (
        0,
        [],
        [],
    )
    assert summary["accepted"] == []
    assert _published(source, tmp_path)


@pytest.mark.parametrize("family", sorted(REQUESTS))
def test_exit_4_omission_not_accepted_fails_before_solving(
    source, tmp_path, monkeypatch, family
):
    engine = FakeEngine([family])
    _install(monkeypatch, engine)

    result = _run(source, tmp_path)

    details = result.execution_details
    assert not result.success
    assert details["failure_stage"] == "capabilities"
    assert f"{family}/{REQUESTS[family][0]} (not produced)" in details["failure_detail"]
    assert details["cli_diagnostic"]["entries"][0]["family"] == family
    assert engine.calls == ["capabilities"], "the solver must not be launched"
    assert not _published(source, tmp_path)


@pytest.mark.parametrize("family", sorted(REQUESTS))
@pytest.mark.parametrize("token", ["family", "family/output"])
def test_exit_4_accepted_omission_is_success_and_reported(
    source, tmp_path, monkeypatch, caplog, family, token
):
    output = REQUESTS[family][0]
    engine = FakeEngine([family])
    _install(monkeypatch, engine)
    accept = [family if token == "family" else f"{family}/{output}"]

    with caplog.at_level(logging.INFO, logger=fu.logger.name):
        result = _run(source, tmp_path, accept=accept)

    assert result.success, result.execution_details.get("failure_detail")
    summary = result.execution_details["omitted_outputs"]
    assert summary["exit_code"] == 4
    assert summary["accepted"] == [f"{family}/{output}"]
    assert [(e["family"], e["output"]) for e in summary["entries"]] == [
        (family, output)
    ]
    assert summary["entries"][0]["requests"][0]["plan_key"] == REQUESTS[family][3]
    assert summary["unchecked"] == []
    assert summary["parity_scope"] == "results_hdf_only"
    assert any(
        r.levelno == logging.INFO and f"omitted output {family}/{output}" in r.getMessage()
        for r in caplog.records
    )
    assert _published(source, tmp_path)


def test_plan_text_is_staged_so_plan_text_families_are_checked(
    source, tmp_path, monkeypatch
):
    engine = FakeEngine(["dss_output", "write_detailed"])
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=["dss_output", "write_detailed"])

    assert engine.plan_text_seen is True
    summary = result.execution_details["omitted_outputs"]
    assert result.success
    assert {e["family"] for e in summary["entries"]} == {"dss_output", "write_detailed"}
    assert summary["unchecked"] == []


def test_bundle_without_plan_text_beside_it_is_refused(source, tmp_path, monkeypatch):
    engine = FakeEngine(["dss_output"])
    _install(monkeypatch, engine, subfolder="elsewhere")

    result = _run(source, tmp_path, accept=["dss_output", "write_detailed"])

    assert not result.success
    assert result.execution_details["failure_stage"] == "capabilities"
    assert "plan text is not beside" in result.execution_details["failure_detail"]
    assert engine.calls == []


def test_unchecked_family_is_not_reported_as_success(
    source, tmp_path, monkeypatch, caplog
):
    engine = FakeEngine(["dss_output"], unchecked=["restart_write"])
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=["dss_output"])

    assert not result.success
    assert "restart_write (not checked by the engine)" in (
        result.execution_details["failure_detail"]
    )
    assert engine.calls == ["capabilities"]

    with caplog.at_level(logging.WARNING, logger=fu.logger.name):
        accepted = _run(
            source, tmp_path, accept=["dss_output", "restart_write"], dest="run2"
        )
    assert accepted.success
    assert accepted.execution_details["omitted_outputs"]["unchecked"] == [
        {"family": "restart_write", "reason": "could not be checked"}
    ]
    assert any(
        r.levelno == logging.WARNING and "could not check" in r.getMessage()
        for r in caplog.records
    )


def test_unknown_omission_kind_fails_even_with_known_families_accepted(
    source, tmp_path, monkeypatch
):
    engine = FakeEngine(["dss_output"], unknown="sediment_output")
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=sorted(REQUESTS))

    assert not result.success
    assert "sediment_output/something_new (unknown omission kind)" in (
        result.execution_details["failure_detail"]
    )
    assert engine.calls == ["capabilities"]


@pytest.mark.parametrize("list_name", ["entries", "unchecked"])
def test_unknown_omission_family_cannot_be_accepted(list_name):
    record = {"schema": fu.OMITTED_OUTPUTS_SCHEMA}
    record[list_name] = [{"family": "unknown_output"}]
    with pytest.raises(fu._CliError, match="unknown omission kind"):
        fu._assess_omitted_outputs(record, 0, {"unknown_output"})


@pytest.mark.parametrize("field, value", [
    ("entries", {}),
    ("unchecked", False),
    ("entries", [{"family": "dss_output", "requests": 1}]),
])
def test_malformed_omission_fields_are_rejected(field, value):
    record = {"schema": fu.OMITTED_OUTPUTS_SCHEMA, field: value}
    with pytest.raises(fu._CliError, match="Malformed"):
        fu._assess_omitted_outputs(record, 0, {"dss_output"})


def test_malformed_embedded_record_is_rejected():
    with pytest.raises(fu._CliError, match="Malformed"):
        fu._read_omitted_outputs({"omitted_outputs": []})


@pytest.mark.parametrize("detailed", [False, True])
def test_engine_sees_authored_detailed_setting(source, tmp_path, monkeypatch, detailed):
    from ras_commander import RasPlan

    plan = RasPlan.get_plan_path(PLAN, ras_object=source)
    records = [line for line in plan.read_bytes().splitlines() if not line.startswith(b"Write Detailed=")]
    records.append(b"Write Detailed= 1" if detailed else b"Write Detailed= 0")
    plan_bytes = b"\r\n".join(records) + b"\r\n"
    plan.write_bytes(plan_bytes)

    class DetailedEngine(FakeEngine):
        def _record(self, plan_hdf, command):
            plan_path = plan_hdf.with_suffix("").with_suffix("")
            assert plan_path.read_bytes() == plan_bytes
            return super()._record(plan_hdf, command)

    engine = DetailedEngine(["write_detailed"] if detailed else [])
    _install(monkeypatch, engine)
    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(
        _bundle_preprocess(enable_detailed=True)
    ))

    result = _run(source, tmp_path)

    assert result.success is (not detailed)
    assert engine.calls == (["capabilities"] if detailed else ["capabilities", "solve"])
    assert plan.read_bytes() == plan_bytes


def test_omission_first_listed_by_the_solve_blocks_publication(
    source, tmp_path, monkeypatch
):
    engine = FakeEngine(["dss_output"], solve_extra=["restart_write"])
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=["dss_output"])

    assert not result.success
    assert result.execution_details["failure_stage"] == "omitted_outputs"
    assert "restart_write/restart_file_at_time (not produced)" in (
        result.execution_details["failure_detail"]
    )
    assert engine.calls == ["capabilities", "solve"]
    assert not _published(source, tmp_path)


def test_exit_0_with_listed_entries_still_needs_acceptance(
    source, tmp_path, monkeypatch
):
    # A host-handled output (for example DSS under --dss-by-host) stays in
    # the record while the run exits 0.
    engine = FakeEngine(["dss_output", "write_detailed"], exit_code=0)
    _install(monkeypatch, engine)

    refused = _run(source, tmp_path)
    assert not refused.success
    assert "dss_output/dss_file (not produced)" in refused.execution_details[
        "failure_detail"
    ]

    accepted = _run(
        source, tmp_path, accept=["dss_output", "write_detailed"], dest="run2"
    )
    assert accepted.success
    summary = accepted.execution_details["omitted_outputs"]
    assert summary["exit_code"] == 0
    assert summary["accepted"] == ["dss_output/dss_file", "write_detailed/detailed_output"]


def test_exit_4_without_a_record_fails(source, tmp_path, monkeypatch):
    engine = FakeEngine(["dss_output"], record_file=False)
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=["dss_output"])

    assert not result.success
    assert result.execution_details["failure_stage"] == "omitted_outputs"
    assert "without an omitted-outputs record" in result.execution_details[
        "failure_detail"
    ]
    assert not _published(source, tmp_path)


def test_unsupported_record_schema_fails(source, tmp_path, monkeypatch):
    engine = FakeEngine(["dss_output"], schema="fast-unsteady-omitted-outputs/v2")
    _install(monkeypatch, engine)

    result = _run(source, tmp_path, accept=["dss_output"])

    assert not result.success
    assert "Unsupported omitted-outputs record schema" in result.execution_details[
        "failure_detail"
    ]


@pytest.mark.parametrize("code", [1, 2, 3])
def test_other_exit_codes_still_fail(source, tmp_path, monkeypatch, code):
    engine = FakeEngine(exit_code=code)
    _install(monkeypatch, engine)

    result = _run(source, tmp_path)

    assert not result.success
    assert f"capabilities exited {code}" in result.execution_details["failure_detail"]


def test_check_bundle_returns_the_report_on_exit_4(tmp_path, monkeypatch):
    plan_hdf = tmp_path / "Proj.p04.tmp.hdf"
    plan_hdf.write_bytes(b"bundle")
    (tmp_path / "Proj.p04").write_text("Plan Title=x\n", encoding="utf-8")
    engine = FakeEngine(["dss_output"])
    monkeypatch.setattr(fu, "_resolve_cli", lambda executable: tmp_path / "cli.exe")
    monkeypatch.setattr(
        fu,
        "subprocess",
        SimpleNamespace(run=engine.run, TimeoutExpired=subprocess.TimeoutExpired),
    )

    report = fu.RasFastUnsteady.check_bundle(plan_hdf)

    assert report["verdict"] == "supported"
    assert report.exit_code == 4
    assert report["omitted_outputs"]["entries"][0]["family"] == "dss_output"


def test_accept_option_type_and_engine_are_checked(source):
    with pytest.raises(TypeError, match="not one string"):
        fu._normalize_accepted("dss_output")
    with pytest.raises(ValueError, match="require engine=\"rust\""):
        RasCmdr.compute_plan(
            PLAN, ras_object=source, rust_accept_omitted_outputs=["dss_output"]
        )


@pytest.mark.integration
def test_native_chippewa_reference_point_omission(tmp_path):
    """Exercise a real Chippewa p02 pre-solve bundle with an authored reference point."""
    path = os.environ.get("RAS_FAST_UNSTEADY_CHIPPEWA_REFERENCE_BUNDLE")
    executable = os.environ.get("RAS_FAST_UNSTEADY_EXECUTABLE", "fast-unsteady")
    if not path or not shutil.which(executable):
        pytest.skip("Requires fast-unsteady and a Chippewa p02 reference-point pre-solve bundle")

    plan_hdf = Path(path).resolve()
    report = fu.RasFastUnsteady.check_bundle(plan_hdf, executable=executable, execution_sidecar="x01")
    assert report["verdict"] == "supported"
    assert fu._exit_code(report) == 4
    assert any(
        item["family"] == "reference_output" and item["output"] == "reference_points"
        for item in fu._read_omitted_outputs(report)["entries"]
    )

    candidate = tmp_path / "chippewa.p02.hdf"
    solve = fu._cli_json(
        [executable, "solve", plan_hdf, "--x", "x01", "--out", candidate],
        # Engine 0.6 writes the series by default. 0 turns that off in every build.
        {**os.environ, fu._WRITE_REFERENCE_OUTPUT: "0"},
        180, "fast-unsteady-solve/v1", ok_codes=fu._WRITTEN_EXIT_CODES,
    )
    assert fu._exit_code(solve) == 4 and solve["solution"] == "computed"
    fu._verify_output(candidate)
    record = fu._read_omitted_outputs(solve, candidate)
    with pytest.raises(fu._CliError, match="reference_output/reference_points"):
        fu._assess_omitted_outputs(record, 4, {"dss_output/dss_file"})
    summary = fu._assess_omitted_outputs(
        record, 4, {"dss_output/dss_file", "reference_output/reference_points"}
    )
    assert "reference_output/reference_points" in summary["accepted"]
