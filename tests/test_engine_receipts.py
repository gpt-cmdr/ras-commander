"""Engine stage verification and submission evidence regressions."""

import importlib.util
import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import RasExamples, RasPrj, get_ras_exe, init_ras_project
from ras_commander.RasValidate import RasValidate
from ras_commander._engine_receipt_compare import compare_artifacts

ROOT = Path(__file__).resolve().parents[1]
ROLE = "results_hdf"
RESULTS = "/Results/Unsteady"
WSE = RESULTS + "/Water Surface"
SPEC = {ROLE: RESULTS}


def _hdf(path, data=(240.0, 241.0), *, layout=None, summary_time="clock", units="Feet",
         dataset="Water Surface", dtype="f4", extra=False):
    with h5py.File(path, "w") as hdf:
        group = hdf.create_group(RESULTS)
        group.create_group("Summary").attrs["Run Time Window"] = summary_time
        group.create_dataset(dataset, data=np.asarray(data, dtype=dtype), chunks=layout)
        group[dataset].attrs["Units"] = units
        if extra:
            group.create_dataset("Extra", data=[1])


def _compare(left, right, tolerances=None):
    return compare_artifacts({ROLE: left}, {ROLE: right}, SPEC, tolerances=tolerances)


def test_volatile_and_exact(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    assert _compare(a, a)[0] == "bitwise"
    _hdf(b, summary_time="another run")
    outcome, rows = _compare(a, b)
    assert outcome == "L1"
    assert {issue for row in rows for issue in row.issues} == {"volatile"}


def test_missing_volatile_attribute_is_a_mismatch(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    _hdf(b)
    with h5py.File(b, "r+") as hdf:
        del hdf[RESULTS + "/Summary"].attrs["Run Time Window"]
    for pair in ((a, b), (b, a)):
        outcome, rows = _compare(*pair)
        assert outcome == "mismatch"
        assert next(row for row in rows if row.path.endswith("/Summary")).issues == ["attributes"]


def test_comparison_reads_every_block(tmp_path, monkeypatch):
    module = importlib.import_module("ras_commander._engine_receipt_compare")
    monkeypatch.setattr(module, "_BLOCK_BYTES", 16)
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    data = np.zeros((3, 7))
    _hdf(a, data=data, layout=(2, 3))
    for index in ((0, 0), (1, 4), (2, 6)):
        changed = data.copy()
        changed[index] = 2.0
        _hdf(b, data=changed, layout=(2, 3))
        outcome, rows = _compare(a, b)
        assert outcome == "mismatch"
        assert next(row for row in rows if row.path == WSE).max_abs_diff == 2.0


@pytest.mark.parametrize(
    ("update", "issue"),
    [
        ({"dtype": "f8"}, "dtype"),
        ({"data": (240.0,)}, "shape"),
        ({"layout": (1,)}, "layout"),
        ({"units": "Meters"}, "attributes"),
        ({"dataset": "Stage"}, "missing_reference"),
        ({"data": (np.nan, 241.0)}, "values"),
    ],
)
def test_typed_mismatch(tmp_path, update, issue):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    _hdf(b, **update)
    outcome, rows = _compare(a, b)
    assert outcome == "mismatch"
    assert issue in {issue for row in rows for issue in row.issues}


def test_selected_float_tolerance_and_sidecar(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    _hdf(b, data=(240.0, 241.125))
    outcome, rows = _compare(a, b, {ROLE: {WSE: 0.125}})
    assert outcome == "L2"
    assert next(row for row in rows if row.path == WSE).max_abs_diff == 0.125
    assert _compare(a, b, {ROLE: {WSE: 0.12}})[0] == "mismatch"
    with pytest.raises(ValueError, match="tolerance path"):
        _compare(a, b, {ROLE: {RESULTS + "/Invalid": 0.125}})

    a.write_bytes(b"input\r\n")
    b.write_bytes(b"input\n")
    boundary = "boundary_sidecar"
    outcome, _ = compare_artifacts({boundary: a}, {boundary: b}, {boundary: None})
    assert outcome == "mismatch"


def test_hdf_hard_link_topology(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    _hdf(b)
    for path in (a, b):
        with h5py.File(path, "r+") as hdf:
            hdf[RESULTS + "/Alias"] = hdf[WSE]
    assert _compare(a, b)[0] in {"bitwise", "L1"}

    with h5py.File(b, "r+") as hdf:
        data = hdf[WSE][:]
        del hdf[WSE]
        hdf.create_dataset(WSE, data=data)
        hdf[WSE].attrs["Units"] = "Feet"
    outcome, rows = _compare(a, b)
    assert outcome == "mismatch"
    assert next(row for row in rows if row.path == WSE).issues == ["layout"]

    with h5py.File(a, "r+") as hdf:
        hdf[RESULTS + "/Cycle"] = hdf[RESULTS]
    with pytest.raises(ValueError, match="cycles"):
        _compare(a, b)


def test_incomplete_results_are_errors(tmp_path):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    with pytest.raises(ValueError, match="Missing or empty"):
        _compare(a, b)
    _hdf(b, extra=True)
    status, rows = _compare(b, a)
    assert status == "mismatch"
    missing = next(row for row in rows if row.path.endswith("/Extra"))
    assert missing.object_kind == "dataset"
    assert missing.issues == ["missing_candidate"]
    status, rows = _compare(a, b)
    assert status == "mismatch"
    assert next(row for row in rows if row.path.endswith("/Extra")).issues == ["missing_reference"]
    for path in (a, b):
        with h5py.File(path, "w") as hdf:
            hdf.create_group(RESULTS)
    with pytest.raises(ValueError, match="no nonempty datasets"):
        _compare(a, b)
    with pytest.raises(ValueError, match="nonempty stage contract"):
        compare_artifacts({}, {}, {})


@pytest.fixture
def submission():
    Draft202012Validator = pytest.importorskip("jsonschema").Draft202012Validator
    script = ROOT / "scripts" / "validate_engine_receipts.py"
    spec = importlib.util.spec_from_file_location("validate_engine_receipts", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    schema = json.loads((module.DIRECTORY / "receipt.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return module, Draft202012Validator(schema)


def _receipt():
    digest = "1" * 64
    inputs = dict.fromkeys(("project", "plan", "geometry_text", "flow"), digest)
    return {
        "schema": "ras-engine-validation/v1",
        "stage": "unsteady",
        "status": "L2",
        "engine": {"name": "ras-commander-fast-unsteady", "version": "0.1.1", "sha256": digest},
        "hecras": {"version": "7.0.2", "ras_sha256": digest},
        "tools": dict.fromkeys(("ras_commander", "python", "h5py", "numpy"), "1.0.0"),
        "os": {"system": "Windows", "release": "11", "machine": "amd64"},
        "cores": 1,
        "model": {"sha256": sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest(),
                  "input_sha256": inputs, "features": {"flow": "unsteady", "geometry_type": "2d"}},
        "files_compared": 1,
        "differences": [{"artifact": "results_hdf", "path_sha256": digest,
                         "issues": ["within_tolerance"], "max_abs_diff": 0.1, "abs_tolerance": 0.2}],
        "refusal_keys": [],
        "omitted_outputs": [],
    }


def test_receipt_and_generated_cells(tmp_path, submission):
    mod, validator = submission
    path = tmp_path / "receipt.json"
    formatted = json.dumps(_receipt(), indent=2).encode("utf-8")
    path.write_bytes(formatted)
    receipt, name, canonical = mod.read_receipt(path, validator)
    path.write_bytes(formatted.replace(b"\n", b"\r\n"))
    assert mod.read_receipt(path, validator) == (receipt, name, canonical)
    assert b"\r\n" not in canonical
    assert name.endswith(".json")
    row = mod.render_table([(name, receipt)])
    assert "| not run | not run | L2 (" in row
    assert name in row
    page = f"before\n{mod.BEGIN}\nstale\n{mod.END}\nafter\n"
    updated = mod.update_page(page, row)
    assert updated.startswith("before\n") and updated.endswith("\nafter\n")
    assert row in updated and "stale" not in updated
    assert mod.update_page(updated, row) == updated
    with pytest.raises(ValueError, match="generated receipt section"):
        mod.update_page("no markers", row)


def test_published_table_matches_the_submissions(submission):
    mod, _ = submission
    assert mod.main(["--check"]) == 0


@pytest.mark.parametrize("defect", [
    "private_field", "wrong_count", "wrong_bound", "wrong_stage", "nan", "hidden_difference",
    "unmarked_omission", "omission_called_l2", "private_omission", "newline", "bounded_mismatch",
])
def test_invalid_submission(tmp_path, submission, defect):
    mod, validator = submission
    receipt = _receipt()
    if defect == "private_field":
        receipt["project_path"] = r"C:\Clients\Project"
    elif defect == "wrong_count":
        receipt["files_compared"] = 0
    elif defect == "wrong_bound":
        receipt["differences"][0]["abs_tolerance"] = 0.01
    elif defect == "wrong_stage":
        receipt["stage"] = "precompute"
    elif defect == "hidden_difference":
        receipt["status"] = "L1"
        receipt["differences"][0]["issues"] = []
    elif defect == "unmarked_omission":
        receipt.update(status="partial", omitted_outputs=["dss_output"])
    elif defect == "omission_called_l2":
        receipt["omitted_outputs"] = ["dss_output"]
    elif defect == "private_omission":
        receipt.update(status="partial", omitted_outputs=["client_gauge"])
        receipt["differences"][0]["issues"].append("coverage")
    elif defect == "newline":
        receipt["os"]["release"] = "11\n"
    elif defect == "bounded_mismatch":
        receipt["status"] = "mismatch"
        receipt["differences"][0]["issues"] = ["values"]
    else:
        receipt["differences"][0]["max_abs_diff"] = float("nan")
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError):
        mod.read_receipt(path, validator)


def test_validator_errors_hide_local_paths(tmp_path, submission, capsys):
    mod, _ = submission
    assert mod.main(["--add", str(tmp_path / "ClientProject.json")]) == 1
    message = capsys.readouterr().err
    assert "Receipt validation failed" in message
    assert "ClientProject" not in message and str(tmp_path) not in message


def test_refusal_keys_exclude_model_text():
    from ras_commander._engine_receipt import _refusal_keys

    components = [{"component": "cross-sections", "reason": "smithcreek", "location": "smithcreek"},
                  {"reason": "smithcreek"}]
    assert _refusal_keys(components, {"reason": "unqualified-components", "message": "Smith Creek"}) == [
        "cross-sections", "unqualified-components",
    ]
    with pytest.raises(RuntimeError, match="structured refusal key"):
        _refusal_keys([{"reason": "smithcreek"}, "smithcreek"])


@pytest.mark.parametrize(("text", "expected"), [
    ("fast-unsteady 0.2.0-exp", "0.2.0-exp"),
    ("engine 0.1.0.", "0.1.0"),
    (r"cannot read \\192.0.2.10\share", None),
    ("cannot connect to 192.0.2.10", None),
    ("Python 3.14.0rc1", None),
])
def test_engine_version_is_a_whole_version(text, expected):
    from ras_commander._engine_receipt import _version

    if expected:
        assert _version(text) == expected
    else:
        with pytest.raises(ValueError, match="recognized version"):
            _version(text)


def test_prerelease_tools_record_their_release():
    from ras_commander._engine_receipt import _release

    assert [_release(v) for v in ("3.14.0rc1", "2.5.5.dev0+g1", "0.128.0")] == ["3.14.0", "2.5.5", "0.128.0"]


def test_precompute_v1_written_and_refused(monkeypatch, tmp_path):
    from ras_commander._engine_receipt import _precompute_report

    def respond(_, args, __):
        command = args[0]
        if command == "build":
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "schema": "fast-precompute-build/v1", "verdict": "written", "output_written": True,
            }))
        return SimpleNamespace(returncode=3, stdout=json.dumps({
            "schema": "fast-precompute-capabilities/v1", "verdict": "refused",
            "output_written": False, "features": [{"key": "profile.unqualified", "support": "refused"}],
        }))

    module = importlib.import_module("ras_commander._engine_receipt")
    monkeypatch.setattr(module, "_engine_command", respond)
    assert _precompute_report("cli", "build", tmp_path / "model.p01", 1) == []
    assert _precompute_report("cli", "capabilities", tmp_path / "model.p01", 1) == ["profile.unqualified"]


@pytest.fixture
def stub_source(tmp_path, monkeypatch):
    """Initialized-project stand-in with a fixed identity, runtime and CLI."""
    module = importlib.import_module("ras_commander._engine_receipt")
    folder = tmp_path / "source"
    folder.mkdir()
    source = SimpleNamespace(project_folder=folder, project_name="Example")
    evidence = _receipt()
    # ras_commander exposes the RasValidate class under its module name.
    validate = sys.modules["ras_commander.RasValidate"]
    monkeypatch.setattr(validate, "_source_plan", lambda *_: ("01", "u"))
    monkeypatch.setattr(module, "_project_identity", lambda *_: evidence["model"])
    monkeypatch.setattr(module, "_resolve_engine", lambda *_: (tmp_path / "cli", "0.1.1", "1" * 64))
    monkeypatch.setattr(module, "_runtime", lambda *_: evidence["hecras"])
    monkeypatch.setattr(module, "_hash", lambda *_: "1" * 64)
    monkeypatch.setattr(module, "_source_input_paths", lambda *_: [folder / "model.u01"])
    monkeypatch.setattr(module, "_require_local_output", lambda *_: None)
    script = tmp_path / "compare.py"
    script.write_text("")
    return SimpleNamespace(module=module, validate=validate, source=source, script=script)


def test_missing_precompute_cli_writes_no_run_receipt(tmp_path, submission, stub_source, monkeypatch):
    mod, validator = submission

    def unavailable(*_):
        raise FileNotFoundError("unavailable")

    monkeypatch.setattr(stub_source.module, "_resolve_engine", unavailable)
    monkeypatch.setattr(stub_source.module, "_runtime", unavailable)
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "validation", stage="precompute",
    )
    assert result.status == result.receipt_status == "not_run" and not result.differences
    assert not result.at_parity and "unavailable" in result.failure
    receipt, _, _ = mod.read_receipt(result.receipt_path, validator)
    assert receipt["hecras"]["ras_sha256"] is None
    assert "| Stage | precompute |" in result.report_path.read_text(encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        RasValidate.compare_engines(
            "01", ras_object=stub_source.source, output_folder=tmp_path / "explicit",
            stage="precompute", rust_executable="missing",
        )
    assert not (tmp_path / "explicit").exists()


@pytest.mark.parametrize(("runtime_timed_out", "verified", "expected"), [
    (True, False, "timeout"),
    (False, False, "execution_unverified"),
    ("raised", False, "timeout"),
])
def test_native_incomplete_skips_comparison(
    tmp_path, submission, stub_source, monkeypatch, runtime_timed_out, verified, expected,
):
    from ras_commander.ComputeResults import ComputeResult

    mod, validator = submission

    def compute_plan(*_, engine="native", **__):
        if engine == "rust":
            return ComputeResult(True, completion_verified=True, execution_details={
                "solver_report": {"engine_report": {"run_s": 1.0}}, "result_hdf": "rust.hdf",
            })
        if runtime_timed_out == "raised":
            raise TimeoutError("deadline")
        return ComputeResult(verified, completion_verified=verified,
                             execution_details={"runtime_timed_out": runtime_timed_out})

    def forbidden(*_, **__):
        pytest.fail("Native output without verified completion must not be compared")

    monkeypatch.setattr(stub_source.validate.RasCmdr, "compute_plan", compute_plan)
    monkeypatch.setattr(stub_source.module, "compare_artifacts", forbidden)
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "validation",
        compare_script=stub_source.script, receipt=True,
    )
    assert result.status == "failed" and result.failure
    assert result.receipt_status == "native_incomplete" and result.native_issue == expected
    receipt, _, _ = mod.read_receipt(result.receipt_path, validator)
    assert receipt["files_compared"] == 0 and receipt["differences"] == []


def _solved(tmp_path, stub_source, monkeypatch, rust_data, **rust_details):
    """Simulate both solver runs and an L1 harness verdict."""
    from ras_commander.ComputeResults import ComputeResult

    _hdf(tmp_path / "native.hdf")
    _hdf(tmp_path / "rust.hdf", data=rust_data)

    def compute_plan(*_, engine="native", **__):
        details = {"solver_report": {"engine_report": {"run_s": 1.0}},
                   "result_hdf": str(tmp_path / "rust.hdf"), **rust_details} if engine == "rust" else {}
        return ComputeResult(True, completion_verified=True, execution_details=details)

    level = {"pass": True, "reasons": []}
    metrics = {"wse": {"max_abs": 0}, "flow": {"max_abs": 0, "max_rel": 0},
               "volume": {"baseline_error_acre_ft": 0, "candidate_error_acre_ft": 0}}
    report = {"l1": dict(level), "l2": {**level, "metrics": metrics}, "datasets": [],
              "baseline": {"program_version": "7.0.2"}}
    validate = stub_source.validate
    monkeypatch.setattr(validate.RasCmdr, "compute_plan", compute_plan)
    monkeypatch.setattr(validate, "get_plan_result_artifact_paths",
                        lambda *_, **__: SimpleNamespace(hdf=tmp_path / "native.hdf"))
    monkeypatch.setattr(validate.HdfResultsPlan, "get_runtime_data", lambda *_: None)
    monkeypatch.setattr(validate, "run_harness", lambda *_: report)
    monkeypatch.setattr(validate, "collect_evidence", lambda *_: True)


def test_unsteady_receipt_uses_the_compare_engines_runs(tmp_path, submission, stub_source, monkeypatch):
    mod, validator = submission
    _solved(tmp_path, stub_source, monkeypatch, (240.0, 241.125))

    def compare(name, **kwargs):
        return RasValidate.compare_engines(
            "01", ras_object=stub_source.source, output_folder=tmp_path / name,
            compare_script=stub_source.script, **kwargs,
        )

    plain = compare("plain")
    assert plain.parity_level == "L1" and plain.receipt_path is None
    assert not (tmp_path / "plain" / "receipt.json").exists()

    strict = compare("strict", receipt=True)
    assert strict.parity_level == "L1" and strict.status == "at_parity"
    assert strict.receipt_status == "mismatch"
    assert f"| results_hdf | {WSE} | values | 0.125 |" in strict.report_path.read_text(encoding="utf-8")

    bounded = compare("bounded", receipt=True, receipt_tolerances={ROLE: {WSE: 0.125}})
    assert bounded.receipt_status == "L2"
    for result in (strict, bounded):
        receipt, _, _ = mod.read_receipt(result.receipt_path, validator)
        assert receipt["status"] == result.receipt_status
        text = result.receipt_path.read_text(encoding="utf-8")
        assert "Water Surface" not in text and "source" not in text


@pytest.mark.parametrize(("rust_data", "status"), [((240.0, 241.0), "partial"), ((240.0, 242.0), "mismatch")])
def test_omitted_outputs_never_read_as_a_match(tmp_path, submission, stub_source, monkeypatch, rust_data, status):
    from ras_commander.RasFastUnsteady import OMISSION_FAMILIES

    mod, validator = submission
    schema = json.loads((mod.DIRECTORY / "receipt.schema.json").read_text(encoding="utf-8"))
    assert schema["properties"]["omitted_outputs"]["items"]["enum"] == list(OMISSION_FAMILIES)
    libm = tmp_path / "ClientFolder.dll"
    _solved(tmp_path, stub_source, monkeypatch, rust_data, intel_libm=str(libm), omitted_outputs={
        "entries": [{"family": "dss_output", "output": "Client Gauge", "reason": "Client Gauge",
                     "requests": [{"plan_key": "DSS File", "value": "Client.dss"}]}],
        "unchecked": [{"family": "restart_write", "reason": "Client"}],
    })
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "out",
        compare_script=stub_source.script, receipt=True,
        rust_accept_omitted_outputs=("dss_output", "restart_write"),
    )
    # The harness verdict covers the results HDF only and is unchanged.
    assert result.parity_level == "L1" and result.receipt_status == status
    receipt, name, _ = mod.read_receipt(result.receipt_path, validator)
    assert receipt["omitted_outputs"] == ["dss_output", "restart_write"]
    assert receipt["engine"]["intel_libm_sha256"] == "1" * 64
    assert "Client" not in result.receipt_path.read_text(encoding="utf-8")
    assert "omitted dss_output and restart_write" in mod.render_table([(name, receipt)])


def test_receipt_failure_keeps_the_parity_result(tmp_path, stub_source, monkeypatch):
    _solved(tmp_path, stub_source, monkeypatch, (240.0, 241.0))
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "out",
        compare_script=stub_source.script, receipt=True,
        receipt_tolerances={ROLE: {RESULTS + "/Invalid": 0.1}},
    )
    assert result.parity_level == "L1" and result.failure is None
    assert result.receipt_path is None and "tolerance path" in result.receipt_failure
    assert "No receipt was written" in result.report_path.read_text(encoding="utf-8")


def test_unsteady_refusal_is_recorded(tmp_path, submission, stub_source, monkeypatch):
    from ras_commander.ComputeResults import ComputeResult

    mod, validator = submission
    monkeypatch.setattr(stub_source.validate.RasCmdr, "compute_plan", lambda *_, **__: ComputeResult(
        False, completion_verified=False, execution_details={
            "status": "refused", "failure_detail": "refused",
            "capabilities": {"features": [{"key": "sediment", "support": "refused"},
                                          {"key": "flow.1d", "support": "supported"}]},
        }))
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "out",
        compare_script=stub_source.script, receipt=True,
    )
    assert result.status == result.receipt_status == "refused"
    assert mod.read_receipt(result.receipt_path, validator)[0]["refusal_keys"] == ["sediment"]


@pytest.mark.parametrize(("change", "partial", "receipt_status", "status", "level"), [
    (None, False, "L1", "at_parity", "L1"),
    (None, True, "partial", "not_at_parity", None),
    (None, "stale", "partial", "not_at_parity", None),
    ((240.0, 242.0), False, "mismatch", "not_at_parity", None),
])
def test_geometry_stage_uses_validate_rust_equivalence(
    tmp_path, submission, stub_source, monkeypatch, change, partial, receipt_status, status, level,
):
    from ras_commander.geom.GeomPreprocessor import GeomPreprocessor

    mod, validator = submission
    _hdf(tmp_path / "native.g01.hdf")
    _hdf(tmp_path / "rust.g01.hdf", **({"data": change} if change else {}))
    with h5py.File(tmp_path / "rust.g01.hdf", "r+") as hdf:
        hdf.create_group("Geometry/2D Flow Areas/Area").attrs["Property Tables Last Computed"] = "now"
    with h5py.File(tmp_path / "native.g01.hdf", "r+") as hdf:
        hdf.create_group("Geometry/2D Flow Areas/Area").attrs["Property Tables Last Computed"] = "then"
    stub_source.source.prj_file = tmp_path / "source" / "model.prj"
    monkeypatch.setattr(stub_source.module, "_source_input_paths",
                        lambda *_: [None, None, "model.g01", None, "model.u01"])
    calls = []

    def equivalence(*_, **kwargs):
        calls.append(kwargs)
        rows = [SimpleNamespace(category="product", status="bitwise", passed=True)]
        if partial is True:
            rows.append(SimpleNamespace(category="carried", status="not_compared", passed=True))
        return SimpleNamespace(
            verdict="not equivalent" if partial == "stale" else "equivalent", comparisons=rows,
            native_geometry_hdfs=[tmp_path / "native.g01.hdf"],
            rust_geometry_hdf=tmp_path / "rust.g01.hdf",
        )

    monkeypatch.setattr(GeomPreprocessor, "validate_rust_equivalence", staticmethod(equivalence))
    result = RasValidate.compare_engines(
        "01", ras_object=stub_source.source, output_folder=tmp_path / "out", stage="geometry",
    )
    assert (result.receipt_status, result.status, result.parity_level) == (receipt_status, status, level)
    assert calls[0]["timeout"] is None and calls[0]["threads"] == 1
    assert mod.read_receipt(result.receipt_path, validator)[0]["stage"] == "geometry"


@pytest.mark.parametrize(("options", "message"), [
    ({}, "compare_script"),
    ({"stage": "mesh"}, "stage must be"),
    ({"stage": "geometry", "check_l3": True}, "only to the unsteady stage"),
    ({"stage": "geometry", "compare_script": "compare.py"}, "only to the unsteady stage"),
    ({"stage": "precompute", "num_cores": 2}, "num_cores=1"),
    ({"stage": "precompute", "receipt_tolerances": {"plan_hdf": {"/x": 0}}}, "positive"),
])
def test_invalid_stage_options_raise_before_execution(tmp_path, stub_source, options, message):
    with pytest.raises(ValueError, match=message):
        RasValidate.compare_engines(
            "01", ras_object=stub_source.source, output_folder=tmp_path / "out", **options,
        )
    assert not (tmp_path / "out").exists()


def test_missing_standard_dataset_alias_is_named(tmp_path, submission):
    a, b = tmp_path / "a.hdf", tmp_path / "b.hdf"
    _hdf(a)
    _hdf(b)
    alias = RESULTS + "/Output/Output Blocks/Computation Block/Global/Cross Section Only"
    for path in (a, b):
        with h5py.File(path, "r+") as hdf:
            hdf.require_group(alias.rsplit("/", 1)[0])
            hdf.create_dataset(RESULTS + "/Geometry Info/Cross Section Only", data=[1])
            if path == a:
                hdf[alias] = hdf[RESULTS + "/Geometry Info/Cross Section Only"]
    status, rows = _compare(a, b)
    row = next(row for row in rows if row.path == alias)
    assert status == "mismatch"
    assert row.issues == ["missing_candidate"]
    assert row.object_kind == "dataset_alias" and row.dataset_name == "Cross Section Only"

    mod, validator = submission
    receipt = _receipt()
    receipt.update(status=status, differences=[{
        "artifact": row.artifact, "path_sha256": row.path_sha256,
        "object_kind": row.object_kind, "dataset_name": row.dataset_name,
        "issues": row.issues, "max_abs_diff": None, "abs_tolerance": None,
    }])
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    data, name, _ = mod.read_receipt(path, validator)
    assert "missing dataset alias Cross Section Only" in mod.render_table([(name, data)])

    receipt["differences"][0]["path_sha256"] = "1" * 64
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="schema"):
        mod.read_receipt(path, validator)


def test_precompute_compares_geometry_numbered_execution_sidecar(tmp_path, monkeypatch):
    import pandas as pd

    module = importlib.import_module("ras_commander._engine_receipt")
    paths = {"plan_hdf": "Example.p06.tmp.hdf", "boundary_sidecar": "Example.b06",
             "execution_sidecar": "Example.x09"}

    def write_bundle(folder, project_filename, complete=True):
        with h5py.File(folder / paths["plan_hdf"], "w") as hdf:
            hdf.create_group("Event Conditions").attrs["Completed Successfully"] = complete
            hdf.create_group("Plan Data/Plan Information").attrs["Project Filename"] = project_filename
            hdf.create_dataset("Flow", data=[30.0])
        for role in ("boundary_sidecar", "execution_sidecar"):
            (folder / paths[role]).write_bytes(b"identical")

    def copy_project(_, folder):
        folder.mkdir()
        return SimpleNamespace(get_plan_entries=lambda: pd.DataFrame({
            "plan_number": ["06"], "full_path": [folder / "Example.p06"],
        }))

    def preprocess(*_, **__):
        native = tmp_path / "native"
        write_bundle(native, "native")
        return SimpleNamespace(full_result_copied=False,
                               tmp_hdf_path=native / paths["plan_hdf"],
                               b_file_path=native / paths["boundary_sidecar"],
                               x_file_path=native / paths["execution_sidecar"])

    def engine_report(_, command, __, ___, *args):
        if command == "build":
            candidate = args[-1]
            candidate.mkdir()
            write_bundle(candidate, "engine")
        return []

    monkeypatch.setattr(module, "_copy_project", copy_project)
    monkeypatch.setattr(module.RasPlan, "set_num_cores", lambda *_, **__: None)
    monkeypatch.setattr(module, "remove_plan_execution_artifacts", lambda *_, **__: None)
    monkeypatch.setattr(module.RasPreprocess, "preprocess_plan", preprocess)
    monkeypatch.setattr(module, "_precompute_report", engine_report)

    native, candidate, refusals, partial = module._precompute(None, "06", tmp_path, "cli", 2)
    assert not (refusals or partial)
    assert candidate["execution_sidecar"].name == "Example.x09"
    status, rows = compare_artifacts(native, candidate, module._ARTIFACTS["precompute"])
    assert status == "L1"
    assert {issue for row in rows for issue in row.issues} == {"volatile"}


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.parametrize(("stage", "plan"), [("geometry", "01"), ("precompute", "01"), ("unsteady", "03")])
def test_real_public_example(tmp_path, stage, plan):
    if os.environ.get("RAS_COMMANDER_TEST_ENGINE_VALIDATION") != "1":
        pytest.skip("Set RAS_COMMANDER_TEST_ENGINE_VALIDATION=1 for native and Rust execution")
    from ras_commander._engine_receipt import _resolve_engine

    executable = os.environ.get(f"RAS_COMMANDER_TEST_ENGINE_{stage.upper()}")
    try:
        binary, _, _ = _resolve_engine(stage, executable)
    except FileNotFoundError as error:
        pytest.skip(str(error))
    if stage == "geometry":
        from ras_commander.geom._rust_preprocess import ENGINE_SCRIPTS_ENV_VAR

        configured = os.environ.get(ENGINE_SCRIPTS_ENV_VAR)
        roots = [Path(configured)] if configured else [parent / "scripts" for parent in binary.parents]
        if not any((root / "xs_tables" / "write_back.py").is_file() for root in roots):
            pytest.skip(f"Set {ENGINE_SCRIPTS_ENV_VAR} to the matching engine release's scripts directory")

    available = next(
        (version for version in ("7.0.2", "6.6", "6.4.1") if Path(get_ras_exe(version)).is_file()),
        None,
    )
    if available is None:
        pytest.skip("HEC-RAS 7.0.2, 6.6 or 6.4.1 is required")
    extracted = RasExamples.extract_project("Muncie", output_path=tmp_path / "inputs")
    project = init_ras_project(extracted, available, ras_object=RasPrj(), hide_intro=True,
                               load_results_summary=False)
    plans = project.plan_df[project.plan_df["flow_file_prefix"] == "u"]
    assert plan in set(plans["plan_number"])
    before = {path: sha256(path.read_bytes()).digest() for path in Path(extracted).rglob("*") if path.is_file()}
    compare_script = os.environ.get("FAST_UNSTEADY_COMPARE") if stage == "unsteady" else None
    if stage == "unsteady" and not compare_script:
        pytest.skip("Set FAST_UNSTEADY_COMPARE to the fast-unsteady comparison script")
    result = RasValidate.compare_engines(
        plan, ras_object=project, rust_executable=executable, stage=stage, receipt=True,
        compare_script=compare_script, output_folder=tmp_path / "evidence", max_runtime=180,
    )
    assert result.receipt_status in {"bitwise", "L1", "L2", "partial", "mismatch", "refused"}
    data = json.loads(result.receipt_path.read_text(encoding="utf-8"))
    assert data["cores"] == 1 and data["status"] == result.receipt_status
    assert result.refusal_keys if result.receipt_status == "refused" else result.differences
    after = {path: sha256(path.read_bytes()).digest() for path in Path(extracted).rglob("*") if path.is_file()}
    assert before == after
