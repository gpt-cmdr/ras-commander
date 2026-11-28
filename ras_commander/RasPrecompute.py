"""Experimental comparison of native and Rust plan precompute."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess

import h5py

from .Decorators import log_call
from .RasPreprocess import RasPreprocess
from .RasPrj import RasPrj, init_ras_project
from .RasUtils import RasUtils
from ._precompute_compare import compare_hdf

_PRECOMPUTE_METADATA = (
    ("/Geometry", "Geometry Time"),
    ("/Event Conditions", "Date Processed"),
    ("/Plan Data/Plan Information", "Project Filename"),
)
_SOLVER_METADATA = tuple(
    ("/Results/Unsteady/Summary", name)
    for name in ("Computation Time Total", "Computation Time DSS", "Run Time Window")
)


def _artifact(path):
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return {"path": str(path), "sha256": digest.hexdigest(), "size_bytes": path.stat().st_size}


def _handoff(path):
    with h5py.File(path, "r") as handle:
        if "Results" in handle:
            raise RuntimeError(f"Expected a pre-solver HDF, found Results in {path}")
        conditions = handle.get("Event Conditions")
        value = None if conditions is None else conditions.attrs.get("Completed Successfully")
        if value not in (b"True", "True"):
            raise RuntimeError(f"Event Conditions did not complete in {path}")


def _run_solver(solver, snapshot, destination, relative_project, plan, artifacts):
    shutil.copytree(snapshot, destination)
    project = destination / relative_project
    expected = project.with_suffix(f".p{plan}.hdf")
    expected.unlink(missing_ok=True)
    for filename, source in artifacts.items():
        target = project.parent / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    result = Path(solver(project.parent, project.stem, plan)).resolve(strict=True)
    if result != expected.resolve():
        raise ValueError(f"Solver callback must return {expected}, received {result}")
    return result


def _relative_bundle_name(value):
    path = PurePosixPath(value.replace(chr(92), "/"))
    if path.is_absolute() or ".." in path.parts or ":" in value or not path.parts:
        raise ValueError(f"Expected a relative bundle file path, received {value!r}")
    return path.as_posix()


def _compare_prepared(native, rust, rust_directory, native_directory, plan_name, ignored_attributes,
                      required_external_inputs):
    hdf_name, *sidecar_names = native
    _handoff(native[hdf_name])
    _handoff(rust[hdf_name])
    artifact_paths = {
        side: {name: _artifact(path) for name, path in paths.items()}
        for side, paths in (("native", native), ("rust", rust))
    }
    hdf = compare_hdf(native[hdf_name], rust[hdf_name], ignored_attributes=ignored_attributes)
    sidecars = {
        name: artifact_paths["native"][name]["sha256"] == artifact_paths["rust"][name]["sha256"]
        for name in sidecar_names
    }
    reserved = {*rust, plan_name, "build-receipt.json"}
    dependencies = {
        path.relative_to(rust_directory).as_posix()
        for path in rust_directory.rglob("*") if path.is_file()
    }
    receipt = rust_directory / "build-receipt.json"
    if receipt.is_file():
        build = json.loads(receipt.read_text(encoding="utf-8"))
        dependencies.update(_relative_bundle_name(item["path"]) for item in build["outputs"])
    dependencies.update(_relative_bundle_name(name) for name in required_external_inputs)
    external = {}
    for relative in sorted(dependencies - reserved):
        candidate = native_directory / relative
        dependency = rust_directory / relative
        left = _artifact(candidate) if candidate.is_file() else None
        right = _artifact(dependency) if dependency.is_file() else None
        external[relative] = {
            "native": left, "rust": right,
            "equivalent": left is not None and right is not None and left["sha256"] == right["sha256"],
        }

    return {
        "equivalent": hdf["equivalent"] and all(sidecars.values())
        and all(item["equivalent"] for item in external.values()),
        "hdf": hdf, "sidecars": sidecars,
        "artifact_paths": artifact_paths, "external_inputs": external,
    }


class RasPrecompute:
    """Experimental HEC-RAS and Rust precompute qualification."""

    @staticmethod
    @log_call
    def compare_prepared(
        native_directory,
        rust_directory,
        project_name,
        plan_number,
        geometry_number,
        *,
        ignored_attributes=_PRECOMPUTE_METADATA,
        required_external_inputs=(),
    ):
        """Compare retained pre-solver bundles without running either engine.

        Supply the native project folder and Rust bundle folder. Plan and
        geometry numbers select the temporary HDF and both legacy sidecars.
        Additional and declared Rust bundle files are checked against native-relative
        paths. Supply required_external_inputs for dependencies a compiler might omit.
        Returns the same input equivalence fields as compare().
        """
        if not isinstance(project_name, str) or not project_name or any(
            separator in project_name for separator in ("/", chr(92), ":")
        ) or project_name in {".", ".."}:
            raise ValueError("project_name must be a project basename")
        plan = RasUtils.normalize_ras_number(plan_number)
        geometry = RasUtils.normalize_ras_number(geometry_number)
        native_root = Path(native_directory).resolve(strict=True)
        rust_root = Path(rust_directory).resolve(strict=True)
        names = (f"{project_name}.p{plan}.tmp.hdf", f"{project_name}.b{plan}",
                 f"{project_name}.x{geometry}")
        return _compare_prepared(
            {name: native_root / name for name in names},
            {name: rust_root / name for name in names},
            rust_root, native_root, f"{project_name}.p{plan}", ignored_attributes,
            required_external_inputs,
        )

    @staticmethod
    @log_call
    def compare(
        project_file,
        plan_number,
        *,
        work_directory,
        compiler,
        writer,
        ras_version="7.0.1",
        source_root=None,
        solver=None,
        repeat_native=False,
        ignored_attributes=_PRECOMPUTE_METADATA,
        required_external_inputs=(),
        max_wait=300,
        compiler_timeout=600,
    ):
        """Compare native and Rust precompute in isolated project copies.

        Use this experimental gate on each model and plan. Specify a fresh
        work directory outside the source tree. Set source_root to a common
        ancestor for relative sibling inputs. Set compiler and writer to local
        executables. The compiler runs as build PROJECT PLAN WRITER NEW_BUNDLE_DIR.

        An optional solver(directory, project_name, plan_number) callback must
        run the prepared bundle, verify completion and return its plan HDF path.
        Use matching runtime and core settings. Set repeat_native to measure
        native run-to-run variation. Result differences have no automatic
        tolerance and are reported separately from precompute equivalence.

        Supply required_external_inputs to check any compiler dependencies not
        discoverable from the emitted files or its build receipt.

        Returns a dictionary and retains its JSON report and artifacts.
        Incomplete attempts retain an error report and raise an exception.
        """
        project = Path(project_file).resolve(strict=True)
        if not project.is_file() or project.suffix.lower() != ".prj":
            raise ValueError("project_file must identify a HEC-RAS project file")
        root = project.parent if source_root is None else Path(source_root).resolve(strict=True)
        relative_project = project.relative_to(root)
        destination = Path(work_directory).resolve()
        if destination.is_relative_to(root):
            raise ValueError("work_directory must be outside source_root")
        if repeat_native and solver is None:
            raise ValueError("repeat_native requires a solver callback")
        if solver is not None and not callable(solver):
            raise TypeError("solver must be a callable")
        plan = RasUtils.normalize_ras_number(plan_number)
        compiler = Path(compiler).resolve(strict=True)
        writer = Path(writer).resolve(strict=True)
        if not compiler.is_file() or not writer.is_file():
            raise ValueError("compiler and writer must be executable files")
        destination.mkdir(parents=True, exist_ok=False)
        report_path = destination / "comparison.json"
        report = {
            "status": "failed", "equivalent": False, "project": str(project),
            "plan_number": plan, "ras_version": str(ras_version),
            "report_path": str(report_path), "solver_results": None,
        }

        try:
            report["tools"] = {"compiler": _artifact(compiler), "writer": _artifact(writer)}
            snapshot = destination / "source"
            native_root = destination / "native"
            shutil.copytree(root, snapshot)
            shutil.copytree(snapshot, native_root)
            rust_bundle = destination / "rust"
            command = [str(compiler), "build", str(snapshot / relative_project), plan,
                       str(writer), str(rust_bundle)]
            with (destination / "rust.log").open("wb") as log:
                completed = subprocess.run(
                    command, stdout=log, stderr=subprocess.STDOUT, timeout=compiler_timeout,
                )
            if completed.returncode != 0:
                raise RuntimeError(
                    f"Rust precompute failed ({completed.returncode}); see {destination / 'rust.log'}"
                )

            native_project = init_ras_project(
                native_root / relative_project, ras_version, ras_object=RasPrj(),
                load_results_summary=False, hide_intro=True,
            )
            report["tools"]["native"] = _artifact(Path(native_project.ras_exe_path))
            native = RasPreprocess.preprocess_plan(
                plan, ras_object=native_project, max_wait=max_wait, fix_line_endings=False,
                precipitation_repair_attempts=0, require_pre_solver=True,
            )
            if not native.success or native.full_result_copied:
                raise RuntimeError(f"Native pre-solver capture failed: {native.error or native.signal_source}")

            report["native_handoff"] = native.signal_source
            hdf_name = f"{project.stem}.p{plan}.tmp.hdf"
            boundary_name = f"{project.stem}.b{plan}"
            execution_name = f"{project.stem}.x{native.geometry_number}"
            native_artifacts = {
                hdf_name: Path(native.tmp_hdf_path),
                boundary_name: Path(native.b_file_path),
                execution_name: Path(native.x_file_path),
            }
            rust_artifacts = {name: rust_bundle / name for name in native_artifacts}
            report.update(_compare_prepared(
                native_artifacts, rust_artifacts, rust_bundle,
                native_root / relative_project.parent,
                relative_project.with_suffix(f".p{plan}").name,
                ignored_attributes, required_external_inputs,
            ))
            native_dependencies = {
                name: Path(item["native"]["path"])
                for name, item in report["external_inputs"].items() if item["native"] is not None
            }
            rust_dependencies = {
                name: Path(item["rust"]["path"])
                for name, item in report["external_inputs"].items() if item["rust"] is not None
            }

            if solver is not None:
                native_result = _run_solver(
                    solver, snapshot, destination / "solve-native", relative_project, plan,
                    {**native_artifacts, **native_dependencies},
                )
                rust_result = _run_solver(
                    solver, snapshot, destination / "solve-rust", relative_project, plan,
                    {**rust_artifacts, **rust_dependencies},
                )
                report["solver_results"] = {
                    "native_to_rust": compare_hdf(
                        native_result, rust_result, subtree="/Results",
                        ignored_attributes=_SOLVER_METADATA,
                    ),
                    "native_result": _artifact(native_result),
                    "rust_result": _artifact(rust_result),
                }
                if repeat_native:
                    repeated = _run_solver(
                        solver, snapshot, destination / "solve-native-repeat",
                        relative_project, plan, {**native_artifacts, **native_dependencies},
                    )
                    report["solver_results"]["native_repeat"] = compare_hdf(
                        native_result, repeated, subtree="/Results",
                        ignored_attributes=_SOLVER_METADATA,
                    )
                    report["solver_results"]["native_repeat_result"] = _artifact(repeated)
            report["status"] = "completed"
        except Exception as error:
            report["error"] = str(error)
            raise
        finally:
            report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return report
