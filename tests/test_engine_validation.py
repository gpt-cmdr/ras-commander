"""Engine stage verification and submission evidence regressions."""

import importlib.util
import json
import os
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest
from jsonschema import Draft202012Validator

from ras_commander import RasEngineValidation, RasExamples, RasPrj, get_ras_exe, init_ras_project
from ras_commander._engine_validation_compare import compare_artifacts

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
    row = mod.render_tracking([(name, receipt)])
    assert "| ⬜ not run | ⬜ not run | 🟢 L2" in row
    assert name in row


@pytest.mark.parametrize("defect", ["private_field", "wrong_count", "wrong_bound", "wrong_stage", "nan"])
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
    else:
        receipt["differences"][0]["max_abs_diff"] = float("nan")
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError):
        mod.read_receipt(path, validator)


def test_precompute_v1_written_and_refused(monkeypatch, tmp_path):
    from ras_commander.RasEngineValidation import _precompute_report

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

    module = importlib.import_module("ras_commander.RasEngineValidation")
    monkeypatch.setattr(module, "_engine_command", respond)
    assert _precompute_report("cli", "build", tmp_path / "model.p01", 1) == []
    assert _precompute_report("cli", "capabilities", tmp_path / "model.p01", 1) == ["profile.unqualified"]


def test_missing_precompute_cli_writes_no_run_receipt(tmp_path, submission, monkeypatch):
    mod, validator = submission
    module = importlib.import_module("ras_commander.RasEngineValidation")
    source_path = tmp_path / "source"
    source_path.mkdir()
    source = SimpleNamespace(project_folder=source_path, check_initialized=lambda: None)
    model = _receipt()["model"]
    monkeypatch.setattr(module, "_source_plan", lambda *_: ("01", "u"))
    monkeypatch.setattr(module, "_project_identity", lambda *_: model)

    def unavailable(*_):
        raise FileNotFoundError("unavailable")

    monkeypatch.setattr(module, "_resolve_engine", unavailable)
    monkeypatch.setattr(module, "_runtime", unavailable)
    result = RasEngineValidation.validate_precompute(
        "01", ras_object=source, output_folder=tmp_path / "validation",
    )
    assert result.status == "not_run" and not result.differences
    receipt, _, _ = mod.read_receipt(result.receipt_path, validator)
    assert receipt["hecras"]["ras_sha256"] is None
    assert not list(source_path.iterdir())


@pytest.mark.parametrize(("runtime_timed_out", "verified", "expected"), [
    (True, True, "timeout"),
    (False, False, "execution_unverified"),
])
def test_native_incomplete_skips_comparison(
    tmp_path, submission, monkeypatch, runtime_timed_out, verified, expected,
):
    from ras_commander.ComputeResults import ComputeResult

    mod, validator = submission
    module = importlib.import_module("ras_commander.RasEngineValidation")
    source_path = tmp_path / "source"
    source_path.mkdir()
    source = SimpleNamespace(project_folder=source_path, check_initialized=lambda: None)
    evidence = _receipt()
    monkeypatch.setattr(module, "_source_plan", lambda *_: ("01", "u"))
    monkeypatch.setattr(module, "_project_identity", lambda *_: evidence["model"])
    monkeypatch.setattr(module, "_resolve_engine", lambda *_: (tmp_path / "cli", "0.1.1", "1" * 64))
    monkeypatch.setattr(module, "_runtime", lambda *_: evidence["hecras"])
    monkeypatch.setattr(module, "_hash", lambda *_: "1" * 64)
    monkeypatch.setattr(module, "_source_input_paths", lambda *_: [source_path / "model.u01"])
    monkeypatch.setattr(module, "_require_local_output", lambda *_: None)

    def compute_plan(*_, engine, **__):
        if engine == "rust":
            return ComputeResult(True, completion_verified=True)
        return ComputeResult(verified, completion_verified=verified,
                             execution_details={"runtime_timed_out": runtime_timed_out})

    def forbidden(*_, **__):
        pytest.fail("Native output without verified completion must not be compared")

    monkeypatch.setattr(module.RasCmdr, "compute_plan", compute_plan)
    monkeypatch.setattr(module, "compare_artifacts", forbidden)
    result = RasEngineValidation.validate_unsteady(
        "01", ras_object=source, output_folder=tmp_path / "validation",
    )
    assert result.status == "native_incomplete" and result.native_issue == expected
    receipt, _, _ = mod.read_receipt(result.receipt_path, validator)
    assert receipt["files_compared"] == 0 and receipt["differences"] == []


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
    assert "missing dataset alias Cross Section Only" in mod.render_tracking([(name, data)])

    receipt["differences"][0]["path_sha256"] = "1" * 64
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="schema"):
        mod.read_receipt(path, validator)


def test_precompute_compares_geometry_numbered_execution_sidecar(tmp_path, monkeypatch):
    import pandas as pd

    module = importlib.import_module("ras_commander.RasEngineValidation")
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
    from ras_commander.RasEngineValidation import _resolve_engine

    executable = os.environ.get(f"RAS_COMMANDER_TEST_ENGINE_{stage.upper()}")
    try:
        binary, _, _ = _resolve_engine(stage, executable, 15)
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
    result = getattr(RasEngineValidation, f"validate_{stage}")(
        plan, ras_object=project, executable=executable,
        output_folder=tmp_path / "evidence", timeout=180,
    )
    assert result.status in {"bitwise", "L1", "L2", "partial", "mismatch", "refused"}
    data = json.loads(result.receipt_path.read_text(encoding="utf-8"))
    assert data["cores"] == 1 and data["status"] == result.status
    assert result.refusal_keys if result.status == "refused" else result.differences
    after = {path: sha256(path.read_bytes()).digest() for path in Path(extracted).rglob("*") if path.is_file()}
    assert before == after
