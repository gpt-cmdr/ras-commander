"""Experimental comparison of native and Rust plan precompute."""

from hashlib import sha256
import json
from pathlib import Path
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


class RasPrecompute:
    """Experimental HEC-RAS and Rust precompute qualification."""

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
                precipitation_repair_attempts=0,
            )
            if not native.success or native.full_result_copied:
                raise RuntimeError(f"Native pre-solver capture failed: {native.error or native.signal_source}")

            hdf_name = f"{project.stem}.p{plan}.tmp.hdf"
            boundary_name = f"{project.stem}.b{plan}"
            execution_name = f"{project.stem}.x{native.geometry_number}"
            native_artifacts = {
                hdf_name: Path(native.tmp_hdf_path),
                boundary_name: Path(native.b_file_path),
                execution_name: Path(native.x_file_path),
            }
            rust_artifacts = {name: rust_bundle / name for name in native_artifacts}
            _handoff(native_artifacts[hdf_name])
            _handoff(rust_artifacts[hdf_name])
            report["artifact_paths"] = {
                side: {name: _artifact(path) for name, path in paths.items()}
                for side, paths in (("native", native_artifacts), ("rust", rust_artifacts))
            }
            report["hdf"] = compare_hdf(
                native_artifacts[hdf_name], rust_artifacts[hdf_name],
                ignored_attributes=ignored_attributes,
            )
            report["sidecars"] = {
                name: report["artifact_paths"]["native"][name]["sha256"]
                == report["artifact_paths"]["rust"][name]["sha256"]
                for name in (boundary_name, execution_name)
            }
            native_dependencies = {}
            rust_dependencies = {}
            reserved = {*rust_artifacts, relative_project.with_suffix(f".p{plan}").name,
                        "build-receipt.json"}
            for dependency in rust_bundle.rglob("*"):
                relative = dependency.relative_to(rust_bundle).as_posix()
                if dependency.is_file() and relative not in reserved:
                    rust_dependencies[relative] = dependency
                    candidate = (native_root / relative_project.parent) / relative
                    if candidate.is_file():
                        native_dependencies[relative] = candidate
            report["external_inputs"] = {}
            for name, dependency in rust_dependencies.items():
                left = _artifact(native_dependencies[name]) if name in native_dependencies else None
                right = _artifact(dependency)
                report["external_inputs"][name] = {
                    "native": left, "rust": right,
                    "equivalent": left is not None and left["sha256"] == right["sha256"],
                }
            report["equivalent"] = (
                report["hdf"]["equivalent"] and all(report["sidecars"].values())
                and all(item["equivalent"] for item in report["external_inputs"].values())
            )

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
