"""Test harness orchestration with real HDF files and isolated process stand-ins."""

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import h5py

from ras_commander import RasPrecompute

workflow = importlib.import_module("ras_commander.RasPrecompute")


def test_compare_independent_precompute_and_solver_copies(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    project = source / "Model.prj"
    project.write_text("Proj Title=Model")
    (source / "Model.p01.hdf").write_bytes(b"stale result")
    (source / "rain.dss").write_bytes(b"original")
    compiler = tmp_path / "compiler"
    compiler.touch()
    writer = tmp_path / "writer"
    writer.touch()

    def bundle(folder, processed):
        hdf = folder / "Model.p01.tmp.hdf"
        with h5py.File(hdf, "w") as file:
            file.create_group("Geometry").attrs["Geometry Time"] = processed
            event = file.create_group("Event Conditions")
            event.attrs["Completed Successfully"] = "True"
            event.attrs["Date Processed"] = processed
            event.create_dataset("Inflow", data=[1.0, 2.0])
        boundary = folder / "Model.b01"
        execution = folder / "Model.x02"
        boundary.write_bytes(b"boundary")
        execution.write_bytes(b"geometry 02")
        return SimpleNamespace(
            success=True, full_result_copied=False, geometry_number="02", signal_source="bco",
            tmp_hdf_path=hdf, b_file_path=boundary, x_file_path=execution,
        )

    def run_compiler(command, **kwargs):
        isolated_project, folder = map(Path, (command[2], command[-1]))
        assert isolated_project != project
        folder.mkdir()
        bundle(folder, "rust")
        (folder / "rain.dss").write_bytes(b"original")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(workflow.subprocess, "run", run_compiler)
    monkeypatch.setattr(workflow, "init_ras_project", lambda path, *args, **kwargs:
                        SimpleNamespace(project=path, ras_exe_path=compiler))
    monkeypatch.setattr(workflow.RasPreprocess, "preprocess_plan",
                        lambda plan, ras_object, **kwargs: bundle(ras_object.project.parent, "native"))

    solve_folders = []

    def solver(folder, name, plan):
        assert folder != source
        solve_folders.append(folder)
        result = folder / f"{name}.p{plan}.hdf"
        assert not result.exists()
        assert (folder / "Model.x02").read_bytes() == b"geometry 02"
        assert (folder / "rain.dss").read_bytes() == b"original"
        with h5py.File(result, "w") as file:
            file.create_dataset("Results/Depth", data=[1.0])
        return result

    report = RasPrecompute.compare(
        project, "01", work_directory=tmp_path / "validation",
        compiler=compiler, writer=writer, solver=solver, repeat_native=True,
    )
    assert report["equivalent"]
    prepared = RasPrecompute.compare_prepared(
        tmp_path / "validation/native", tmp_path / "validation/rust", "Model", "01", "02",
    )
    assert prepared["equivalent"]
    assert prepared["hdf"] == report["hdf"]
    assert ["/Geometry", "Geometry Time"] in [
        item["attribute"] for item in report["hdf"]["ignored_attribute_differences"]
    ]
    native_dir, rust_dir = (tmp_path / "validation" / side for side in ("native", "rust"))
    absent = RasPrecompute.compare_prepared(
        native_dir, rust_dir, "Model", "01", "02",
        required_external_inputs=("missing.dss",),
    )
    assert not absent["equivalent"]
    assert not absent["external_inputs"]["missing.dss"]["equivalent"]
    (rust_dir / "rain.dss").unlink()
    (rust_dir / "build-receipt.json").write_text(json.dumps({"outputs": [{"path": "rain.dss"}]}))
    omitted = RasPrecompute.compare_prepared(native_dir, rust_dir, "Model", "01", "02")
    assert not omitted["equivalent"]
    assert omitted["external_inputs"]["rain.dss"]["rust"] is None
    strict = RasPrecompute.compare(
        project, "01", work_directory=tmp_path / "strict",
        compiler=compiler, writer=writer, ignored_attributes=(),
    )
    assert not strict["equivalent"]
    assert ["/Geometry", "Geometry Time"] in [
        item["attribute"] for item in strict["hdf"]["attribute_differences"]
    ]
    assert report["external_inputs"]["rain.dss"]["equivalent"]
    assert report["solver_results"]["native_to_rust"]["equivalent"]
    assert report["solver_results"]["native_repeat"]["equivalent"]
    assert len(set(solve_folders)) == 3
    assert (source / "Model.p01.hdf").read_bytes() == b"stale result"
    assert not (source / "Model.p01.tmp.hdf").exists()
    assert json.loads(Path(report["report_path"]).read_text())["status"] == "completed"
