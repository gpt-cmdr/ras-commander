"""Live opt-in test: ``RasCmdr.compute_plan(preprocess_engine="rust")`` on HEC-RAS 7.0.2.

Runs only with ``RAS_COMMANDER_RUN_HECRAS_INTEGRATION=1``, HEC-RAS 7.0.2 installed
and a ``ras-preprocess`` engine resolvable (``RAS_COMMANDER_PREPROCESS_ENGINE`` or
``PATH``; its ``scripts/`` directory beside it or in
``RAS_COMMANDER_PREPROCESS_SCRIPTS``). HEC-RAS runs only through RAS Commander, one
job at a time, on project copies pruned to the target plan.

Case: ``RasExamples`` "Lateral Structure Overflow Weir" (LatMultXS g01), a 1D-only
geometry with cross sections, a storage area and a lateral weir, all in the
engine's qualified scope for HEC-RAS 7.0.2. The geometry is converted to 7.0.2
natively once; then the same copy is computed twice, natively and with the Rust
tables. The Rust run must keep every Rust-written dataset, must not run HEC-RAS's
geometric preprocessor (the native run does), must restore the plan flags, and
must give the same cross-section results as the native run.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

import pytest

HECRAS_INTEGRATION_ENV = "RAS_COMMANDER_RUN_HECRAS_INTEGRATION"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_ras,
    pytest.mark.destructive_copy,
    pytest.mark.slow,
    pytest.mark.filterwarnings("ignore::ras_commander.geom._rust_preprocess.ExperimentalWarning"),
    pytest.mark.skipif(
        sys.platform != "win32" or os.environ.get(HECRAS_INTEGRATION_ENV) != "1",
        reason=f"set {HECRAS_INTEGRATION_ENV}=1 on Windows with HEC-RAS 7.0.2 to run",
    ),
]

PROJECT = "Lateral Structure Overflow Weir"
PLAN = "01"
XS_WSE = (
    "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/"
    "Cross Sections/Water Surface"
)


@pytest.fixture(scope="module")
def engine() -> Path:
    from ras_commander.geom import _rust_preprocess as rp

    try:
        return rp.resolve_engine().path
    except (rp.RustPreprocessNotFoundError, rp.RustPreprocessError) as exc:
        pytest.skip(f"ras-preprocess engine not available: {exc}")


@pytest.fixture(scope="module")
def hecras_702():
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        install = find_hecras_install("7.0.2")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.2 is not installed")
    if not (install / "Ras.exe").is_file():
        pytest.skip("HEC-RAS 7.0.2 Ras.exe is not installed")
    return install


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _init(folder: Path):
    from ras_commander import RasPrj, init_ras_project

    return init_ras_project(folder, "7.0.2", ras_object=RasPrj(), hide_intro=True,
                            load_results_summary=False)


def _prune_to_plan(project: Path, plan: str) -> None:
    """Keep only ``plan`` in the project copy (HEC-RAS 7.0.2 runs every listed plan)."""
    from ras_commander import RasPlan

    prj = _init(project)
    others = [p for p in prj.plan_df["plan_number"].tolist() if str(p) != plan]
    for other in others:
        RasPlan.delete_plan(other, permanent_delete=True, ras_object=prj)
    prj = _init(project)
    assert prj.plan_df["plan_number"].tolist() == [plan]
    prj.set_current_plan(plan)
    prj_bytes = Path(prj.prj_file).read_bytes()
    assert b"\r\n" in prj_bytes and b"\n" not in prj_bytes.replace(b"\r\n", b""), "project file lost CRLF"


def _plan_flags(plan_file: Path) -> dict:
    flags = {}
    for line in plan_file.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in ("Run HTab", "UNET Use Existing IB Tables"):
            flags[key.strip()] = value.strip()
    return flags


def test_compute_plan_rust_engine_runs_on_rust_tables(engine, hecras_702, tmp_path):
    import h5py

    from ras_commander import GeomPreprocessor, RasCmdr
    from ras_commander.RasExamples import RasExamples
    from ras_commander.hdf import HdfResultsPlan

    src = RasExamples.extract_project(PROJECT, output_path=tmp_path / "src")
    _prune_to_plan(src, PLAN)
    staged = _init(src)
    # Native conversion to a complete HEC-RAS 7.0.2 geometry HDF (the Rust
    # engine writes into an existing one).
    converted = GeomPreprocessor.run_geometry_preprocessor(PLAN, ras_object=staged)
    assert converted.success, converted.error
    assert converted.preprocess_engine == {"requested": "native", "engine_used": "native"}

    native_dir, rust_dir = tmp_path / "native", tmp_path / "rust"
    shutil.copytree(src, native_dir)
    shutil.copytree(src, rust_dir)

    native = _init(native_dir)
    native_result = RasCmdr.compute_plan(PLAN, ras_object=native, force_rerun=True)
    assert native_result.success, native_result.failure_reason
    assert "preprocess_engine" not in native_result.execution_details

    ras = _init(rust_dir)
    plan_file = Path(ras.plan_df.iloc[0]["full_path"])
    flags_before = _plan_flags(plan_file)
    plan_before = plan_file.read_bytes()
    result = RasCmdr.compute_plan(PLAN, ras_object=ras, force_rerun=True,
                                  preprocess_engine="rust", rust_engine_path=engine)
    details = result.execution_details
    record = details.get("preprocess_engine")
    assert result.success, (result.failure_reason, details.get("failure_detail"), record)
    assert record["requested"] == "rust" and record["engine_used"] == "rust"
    assert record["fallback_reason"] is None and record["refused_components"] == []
    assert {"cross-sections", "storage-areas", "lateral-structures"} <= {c["id"] for c in record["components"]}
    assert record["rust_written_datasets"], record
    # HEC-RAS used the Rust tables: none changed, and its geometric preprocessor did
    # not run (the native control run below shows that it does run otherwise).
    assert record["tables_unchanged_by_run"] is True, record["changed_by_run"]
    assert record["hecras_geometry_preprocessor_ran"] is False
    # The temporary Run HTab / IB-table flags were restored. compute_plan() always
    # sets "Write Detailed= 1" (compute-message logging); every other line is unchanged.
    assert flags_before == {"Run HTab": "1", "UNET Use Existing IB Tables": "-1"}
    assert _plan_flags(plan_file) == flags_before

    def _without_write_detailed(data: bytes) -> list:
        return [ln for ln in data.split(b"\r\n") if not ln.startswith(b"Write Detailed=")]

    assert _without_write_detailed(plan_file.read_bytes()) == _without_write_detailed(plan_before)

    msgs = HdfResultsPlan.get_compute_messages(rust_dir / f"{ras.project_name}.p{PLAN}.hdf")
    assert "Finished Unsteady Flow Simulation" in msgs, msgs
    assert "Geometric Preprocessor" not in msgs, msgs
    native_msgs = HdfResultsPlan.get_compute_messages(native_dir / f"{native.project_name}.p{PLAN}.hdf")
    assert "Geometric Preprocessor" in native_msgs, native_msgs

    # Same hydraulics as the native run on the same staged geometry.
    with h5py.File(native_dir / f"{native.project_name}.p{PLAN}.hdf", "r") as fn, \
            h5py.File(rust_dir / f"{ras.project_name}.p{PLAN}.hdf", "r") as fr:
        assert fn[XS_WSE][()].tobytes() == fr[XS_WSE][()].tobytes()
