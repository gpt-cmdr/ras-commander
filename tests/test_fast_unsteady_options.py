"""Pass-through options and the ensemble wrapper of the fast-unsteady adapter.

The CLI is replaced by a stand-in that records its arguments and environment.
No HEC-RAS or fast-unsteady executable runs.
"""

import importlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import h5py
import pytest

from ras_commander import RasCmdr, RasExamples, RustEnsembleResult, init_ras_project
from ras_commander.ComputeResults import PreprocessResult
from ras_commander.RasPreprocess import RasPreprocess

fu = importlib.import_module("ras_commander.RasFastUnsteady")

PLAN = "04"
SWITCH = "FAST_UNSTEADY_WRITE_REFERENCE_OUTPUT"


def _record(*families):
    return {
        "schema": fu.OMITTED_OUTPUTS_SCHEMA,
        "entries": [
            {"family": family, "output": "x", "requests": [], "reason": "not written"}
            for family in families
        ],
        "unchecked": [],
    }


def _write_result(path, *, envelope=False):
    with h5py.File(path, "w") as hdf:
        group = hdf.create_group(fu._UNSTEADY)
        group.attrs[fu._PRODUCER] = "test"
        base = fu._BASE_SUMMARY if envelope else fu._BASE_SERIES
        hdf[f"{base}/2D Flow Areas/A/Water Surface"] = [1.0, 2.0]


class FakeCli:
    """Answer ``capabilities``, ``solve`` and ``solve-ensemble`` like the engine."""

    def __init__(self, *, omitted=(), written=(), storms=None, raw=None):
        #: Families ``capabilities`` lists, and those of them the solve writes.
        self.omitted, self.written = tuple(omitted), tuple(written)
        #: Exit code by storm number, 0 when absent.
        self.storms = storms or {}
        self.raw = raw
        self.calls = []
        self.environments = []

    def argv(self, command):
        return next(argv for argv in self.calls if argv[1] == command)

    def environment(self, command):
        return self.environments[self.calls.index(self.argv(command))]

    def _solve(self, plan, out, envelope):
        record = _record(*(f for f in self.omitted if f not in self.written))
        _write_result(out, envelope=envelope)
        code = 4 if record["entries"] else 0
        return code, {
            "schema": "fast-unsteady-solve/v1",
            "verdict": "written",
            "solution": "computed",
            "input": plan,
            "output": str(out),
            "omitted_outputs": record,
            "exit_code": code,
        }

    def run(self, argv, *, env, **_kwargs):
        self.calls.append(argv)
        self.environments.append(dict(env))
        command, envelope = argv[1], "envelope-only" in argv
        if command == "capabilities":
            record = _record(*self.omitted)
            report = {
                "schema": "fast-unsteady-capabilities/v1",
                "verdict": "supported",
                "omitted_outputs": record,
            }
            code = 4 if record["entries"] else 0
            return subprocess.CompletedProcess(argv, code, json.dumps(report), "")
        if command == "solve":
            out = Path(argv[argv.index("--out") + 1])
            code, report = self._solve(argv[2], out, envelope)
            return subprocess.CompletedProcess(argv, code, json.dumps(report), "")
        assert command == "solve-ensemble"
        if self.raw is not None:
            return subprocess.CompletedProcess(argv, *self.raw)
        if "--bundles" in argv:
            plans = argv[argv.index("--bundles") + 1].split(",")
        else:
            manifest = argv[argv.index("--manifest") + 1]
            plans = json.loads(Path(manifest).read_text(encoding="utf-8"))
        folder = Path(argv[argv.index("--out-dir") + 1])
        printed, items = [], []
        for storm, plan in enumerate(plans):
            out = folder / f"storm-{storm}.hdf"
            code = self.storms.get(storm)
            if code is None:
                code, report = self._solve(plan, out, envelope)
                printed.append(json.dumps(report, indent=2))
            items.append(
                {
                    "storm": storm,
                    "plan": plan,
                    "out": str(out),
                    "ok": code in (0, 4),
                    "exit": f"ExitCode(unix_exit_status({code}))"
                    if storm % 2
                    else f"ExitCode({code})",
                    "wall_seconds": 1.5,
                    "gpu_device": None,
                }
            )
        ok = all(item["ok"] for item in items)
        # Storms finish in any order; the summary comes last.
        printed = [*reversed(printed)]
        printed.append(
            json.dumps({"solve_ensemble": {"all_ok": ok, "per_storm": items}})
        )
        return subprocess.CompletedProcess(argv, 0 if ok else 1, "\n".join(printed), "")


def _install(monkeypatch, tmp_path, cli):
    executable = tmp_path / "fast-unsteady.exe"
    executable.write_bytes(b"not run")
    monkeypatch.setattr(fu, "_resolve_cli", lambda _executable: executable)
    monkeypatch.delenv(fu._LIBM, raising=False)
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setattr(
        fu,
        "subprocess",
        SimpleNamespace(run=cli.run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    return executable


@pytest.fixture
def source(tmp_path, monkeypatch):
    project = RasExamples.extract_project(
        "JunctionHydraulics", output_path=tmp_path / "src"
    )

    def preprocess(number, *, ras_object, **_kwargs):
        stem = Path(ras_object.project_folder) / f"{ras_object.project_name}.p{number}"
        paths = [Path(f"{stem}.{end}") for end in ("tmp.hdf", "b04", "x04")]
        for path in paths:
            path.write_bytes(b"bundle")
        return SimpleNamespace(
            elapsed_seconds=0.1,
            signal_source="test",
            full_result_copied=False,
            tmp_hdf_path=paths[0],
            b_file_path=paths[1],
            x_file_path=paths[2],
            error=None,
        )

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(preprocess))
    return init_ras_project(project, "7.0", ras_object="new")


def _compute(source, tmp_path, **options):
    return RasCmdr.compute_plan(
        PLAN, ras_object=source, engine="rust", dest_folder=tmp_path / "run", **options
    )


def test_default_command_lines_and_environment_are_unchanged(
    source, tmp_path, monkeypatch
):
    cli = FakeCli()
    executable = _install(monkeypatch, tmp_path, cli)

    result = _compute(source, tmp_path)

    assert result, result.failure_reason
    bundle = str(tmp_path / "run" / f"{source.project_name}.p{PLAN}.tmp.hdf")
    solve = cli.argv("solve")
    assert cli.argv("capabilities") == [
        str(executable), "capabilities", bundle, "--x", "x04"
    ]
    assert solve == [
        str(executable), "solve", bundle, "--x", "x04", "--out", solve[-1]
    ]
    assert SWITCH not in cli.environment("solve")
    assert "engine_options" not in result.execution_details
    assert result.execution_details["post_solve_seconds"] >= 0


def test_every_option_reaches_the_engine(source, tmp_path, monkeypatch):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)

    result = _compute(
        source,
        tmp_path,
        rust_solver="gpu-amg-vram",
        rust_threads=6,
        rust_allow_unqualified_features=["solver.gpu_dw_vram", "plan.breach"],
        rust_write_reference_output=True,
        rust_extra_args=["--physics", "auto", "--spd-cache-mb", "64"],
    )

    assert result, result.failure_reason
    solve = cli.argv("solve")
    admission = [
        "--solver", "gpu-amg-vram",
        "--allow-unqualified-feature", "solver.gpu_dw_vram",
        "--allow-unqualified-feature", "plan.breach",
        "--physics", "auto",
    ]
    assert solve[solve.index("--out") + 2 :] == [
        *admission[:2], "--threads", "6", *admission[2:], "--spd-cache-mb", "64"
    ]
    # The capability check must judge the plan under the same admission flags.
    assert cli.argv("capabilities")[5:] == admission
    assert cli.environment("solve")[SWITCH] == "1"
    assert result.execution_details["engine_options"]["write_reference_output"] is True


@pytest.mark.parametrize("ambient", [None, "0", "1"])
@pytest.mark.parametrize("option, expected", [(True, "1"), (False, "0"), (None, None)])
def test_reference_output_switch(
    source, tmp_path, monkeypatch, ambient, option, expected
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    if ambient is not None:
        monkeypatch.setenv(SWITCH, ambient)

    assert _compute(source, tmp_path, rust_write_reference_output=option)

    assert cli.environment("solve").get(SWITCH) == (expected or ambient)
    assert os.environ.get(SWITCH) == ambient, "the caller's environment is not changed"


def test_written_reference_output_needs_no_acceptance(source, tmp_path, monkeypatch):
    """``capabilities`` lists reference output even when the solve will write it."""
    cli = FakeCli(omitted=["reference_output"], written=["reference_output"])
    _install(monkeypatch, tmp_path, cli)

    result = _compute(source, tmp_path, rust_write_reference_output=True)

    assert result, result.failure_reason
    assert result.execution_details["omitted_outputs"]["entries"] == []


def test_unwritten_reference_output_still_fails(source, tmp_path, monkeypatch):
    cli = FakeCli(omitted=["reference_output"])
    _install(monkeypatch, tmp_path, cli)

    result = _compute(source, tmp_path, rust_write_reference_output=True)

    assert not result
    assert result.execution_details["failure_stage"] == "omitted_outputs"
    assert not (tmp_path / "run" / f"{source.project_name}.p{PLAN}.hdf").exists()


@pytest.mark.parametrize(
    "option, error",
    [
        ({"rust_solver": ""}, ValueError),
        ({"rust_solver": "--threads"}, ValueError),
        ({"rust_solver": 3}, TypeError),
        ({"rust_threads": 0}, ValueError),
        ({"rust_threads": True}, ValueError),
        ({"rust_threads": "4"}, ValueError),
        ({"rust_allow_unqualified_features": "plan.breach"}, TypeError),
        ({"rust_allow_unqualified_features": ["--threads"]}, ValueError),
        ({"rust_write_reference_output": 1}, TypeError),
        ({"rust_extra_args": "--physics auto"}, TypeError),
        ({"rust_extra_args": ["--threads", 4]}, TypeError),
        ({"rust_extra_args": ["--out", "x.hdf"]}, ValueError),
        ({"rust_solver": "faer", "rust_extra_args": ["--backend", "mkl"]}, ValueError),
        ({"rust_threads": 2, "rust_extra_args": ["--threads", "4"]}, ValueError),
    ],
)
def test_invalid_options_raise_before_anything_runs(
    source, tmp_path, monkeypatch, option, error
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    with pytest.raises(error):
        _compute(source, tmp_path, **option)
    assert cli.calls == []
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(
    "option",
    [
        {"rust_solver": "faer"},
        {"rust_threads": 2},
        {"rust_allow_unqualified_features": ["plan.breach"]},
        {"rust_write_reference_output": False},
        {"rust_extra_args": ["--physics", "auto"]},
    ],
)
def test_options_require_the_rust_engine(option):
    with pytest.raises(ValueError, match=next(iter(option))):
        RasCmdr.compute_plan("01", **option)


ENVELOPE = {"rust_extra_args": ["--output-profile", "envelope-only"]}


def test_envelope_result_is_verified_and_kept_out_of_the_source_project(
    source, tmp_path, monkeypatch
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)

    in_place = RasCmdr.compute_plan(PLAN, ras_object=source, engine="rust", **ENVELOPE)
    assert not in_place and "dest_folder" in in_place.failure_reason
    assert cli.calls == []

    separate = _compute(source, tmp_path, **ENVELOPE)
    assert separate, separate.failure_reason


# --- ensembles ---------------------------------------------------------------


@pytest.fixture
def bundles(tmp_path):
    paths = {}
    for plan in ("01", "02", "11"):
        paths[plan] = tmp_path / f"Storms.p{plan}.tmp.hdf"
        paths[plan].write_bytes(b"bundle")
    return paths


def test_ensemble_maps_each_plan_to_its_result(bundles, tmp_path, monkeypatch):
    cli = FakeCli(omitted=["dss_output"])
    executable = _install(monkeypatch, tmp_path, cli)

    sweep = RasCmdr.compute_ensemble_rust(
        list(bundles.values()),
        tmp_path / "out",
        rust_solver="faer",
        rust_threads=2,
        rust_allow_unqualified_features=["solver.gpu_swe"],
        rust_write_reference_output=False,
        rust_accept_omitted_outputs=["dss_output"],
        rust_extra_args=["--cpu-workers", "2"],
        warmup_fork=True,
        cluster_storms=True,
        envelope_only=True,
    )

    assert isinstance(sweep, RustEnsembleResult) and sweep
    assert dict(sweep.items()) == {"01": True, "02": True, "11": True}
    assert cli.argv("solve-ensemble") == [
        str(executable), "solve-ensemble",
        "--bundles", ",".join(map(str, bundles.values())),
        "--out-dir", str(tmp_path / "out"),
        "--solver", "faer", "--threads", "2",
        "--allow-unqualified-feature", "solver.gpu_swe",
        "--cpu-workers", "2",
        "--warmup-fork", "--cluster-storms", "--output-profile", "envelope-only",
    ]
    assert cli.environment("solve-ensemble")[SWITCH] == "0"
    for storm, plan in enumerate(bundles):
        details = sweep.execution_details_by_plan[plan]
        assert details["result_hdf"] == str(tmp_path / "out" / f"storm-{storm}.hdf")
        assert details["solver_report"]["input"] == str(bundles[plan])
        assert (details["status"], details["exit_code"]) == ("completed", 4)
        assert details["omitted_outputs"]["accepted"] == ["dss_output/x"]
        assert details["solve_seconds"] == 1.5
    assert sweep.receipt["all_ok"] is True
    assert sum(argv[1] == "capabilities" for argv in cli.calls) == 3


@pytest.mark.parametrize("warmup_fork", [None, False])
def test_ensemble_defaults_add_no_flag(bundles, tmp_path, monkeypatch, warmup_fork):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    assert fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "out", warmup_fork=warmup_fork
    )
    assert cli.argv("solve-ensemble")[6:] == []


def test_one_failed_storm_does_not_hide_the_others(bundles, tmp_path, monkeypatch):
    cli = FakeCli(storms={1: 3, 2: 1})
    _install(monkeypatch, tmp_path, cli)

    sweep = fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")

    assert not sweep
    assert dict(sweep.items()) == {"01": True, "02": False, "11": False}
    details = sweep.execution_details_by_plan
    assert (details["02"]["status"], details["02"]["exit_code"]) == ("refused", 3)
    assert (details["11"]["status"], details["11"]["exit_code"]) == ("failed", 1)
    assert details["11"]["result_hdf"] is None


def test_unaccepted_omission_stops_the_sweep_before_solving(
    bundles, tmp_path, monkeypatch
):
    cli = FakeCli(omitted=["dss_output"])
    _install(monkeypatch, tmp_path, cli)

    sweep = fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")
    assert not sweep
    assert {argv[1] for argv in cli.calls} == {"capabilities"}
    assert "dss_output/x (not produced)" in (
        sweep.execution_details_by_plan["01"]["failure_detail"]
    )

    # Without the check, the engine's own record still decides.
    late = fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "late", check_bundles=False
    )
    assert not any(late.values())
    assert late.execution_details_by_plan["01"]["failure_stage"] == "omitted_outputs"


@pytest.mark.parametrize(
    "raw, status",
    [
        ((2, "", "fast-unsteady: p02 is not on the mesh of p01"), "failed"),
        (
            (3, json.dumps({"solve_ensemble": {"verdict": "refused"}}), "refused"),
            "refused",
        ),
    ],
)
def test_run_without_a_storm_receipt_fails_every_plan(
    bundles, tmp_path, monkeypatch, raw, status
):
    cli = FakeCli(raw=raw)
    _install(monkeypatch, tmp_path, cli)
    sweep = fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")
    assert not any(sweep.values())
    for details in sweep.execution_details_by_plan.values():
        assert details["status"] == status
        assert raw[2] in details["failure_detail"]


def test_ensemble_timeout_fails_every_plan(bundles, tmp_path, monkeypatch):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)

    def run(argv, *, timeout, **kwargs):
        if argv[1] == "solve-ensemble":
            raise subprocess.TimeoutExpired(argv, timeout)
        return cli.run(argv, **kwargs)

    monkeypatch.setattr(fu.subprocess, "run", run)
    sweep = fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out", max_runtime=5)
    assert not any(sweep.values())
    assert "timed out" in sweep.execution_details_by_plan["01"]["failure_detail"]


def test_paths_with_commas_use_a_manifest(tmp_path, monkeypatch):
    folder = tmp_path / "AEP 1%, 24 h"
    folder.mkdir()
    bundle = folder / "Storms.p01.tmp.hdf"
    bundle.write_bytes(b"bundle")
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    assert fu.RasFastUnsteady.solve_ensemble([bundle], tmp_path / "out")
    assert "--manifest" in cli.argv("solve-ensemble")


def test_saved_bundles_survive_the_next_plan_of_the_same_geometry(tmp_path):
    """HEC-RAS names .x## for the geometry, so the next plan overwrites it."""
    project = tmp_path / "project"
    project.mkdir()

    def preprocess(plan):
        ends = (f"p{plan}.tmp.hdf", f"b{plan}", "x11", f"p{plan}")
        for end in ends:
            (project / f"Dam.{end}").write_text(f"{end} of plan {plan}")
        hdf, b_file, x_file = (project / f"Dam.{end}" for end in ends[:3])
        return PreprocessResult(
            success=True, plan_number=plan, tmp_hdf_path=hdf,
            b_file_path=b_file, x_file_path=x_file,
        )

    save = fu.RasFastUnsteady.save_bundle
    saved = {plan: save(preprocess(plan), tmp_path / plan) for plan in ("18", "07")}

    for plan, path in saved.items():
        assert path == tmp_path / plan / f"Dam.p{plan}.tmp.hdf"
        assert (path.parent / "Dam.x11").read_text() == f"x11 of plan {plan}"
        assert (path.parent / f"Dam.p{plan}").is_file()
    with pytest.raises(FileExistsError):
        save(preprocess("18"), tmp_path / "07")
    incomplete = preprocess("18")
    incomplete.x_file_path = None
    with pytest.raises(ValueError, match="incomplete"):
        save(incomplete, tmp_path / "new")


def test_ensemble_input_errors(bundles, tmp_path, monkeypatch):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    solve = fu.RasFastUnsteady.solve_ensemble
    unnamed = tmp_path / "bundle.hdf"
    unnamed.write_bytes(b"bundle")
    with pytest.raises(TypeError):
        solve(bundles["01"], tmp_path / "out")
    with pytest.raises(ValueError, match="at least one"):
        solve([], tmp_path / "out")
    with pytest.raises(ValueError, match="mapping"):
        solve([unnamed], tmp_path / "out")
    with pytest.raises(ValueError, match="repeat"):
        solve([bundles["01"], bundles["01"]], tmp_path / "out")
    with pytest.raises(FileNotFoundError):
        solve({"a": tmp_path / "none.hdf"}, tmp_path / "out")
    old = tmp_path / "old"
    old.mkdir()
    (old / "storm-0.hdf").write_bytes(b"earlier run")
    with pytest.raises(FileExistsError):
        solve(bundles, old)
    assert cli.calls == []
