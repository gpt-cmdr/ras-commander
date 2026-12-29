"""Pass-through options and the ensemble wrapper of the fast-unsteady adapter.

The CLI is replaced by a stand-in that records its arguments and environment.
No HEC-RAS or fast-unsteady executable runs.
"""

import importlib
import json
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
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


#: The ensemble flags that ``--help`` of a 0.6 build names. 0.5 has none of them.
V06 = "[--no-warmup-fork] [--no-cluster-storms] [--events ndjson]"
#: ``--help`` of a build after 0.6.0 (0.6.1), which also runs plans with a warning.
V061 = f"{V06} [--qualified-only]"
FOLLOW = "--follow-ras-exactly"
V07 = f"{V061} [{FOLLOW}]"
V06_FLAGS = ["--no-cluster-storms", "--events", "ndjson"]
#: Reason a 0.6 build gives for reference output in ``capabilities``.
V06_REASON = f"no writer for this route, or {SWITCH} is 0"


def _write_pack(path, codes):
    with h5py.File(path, "w") as hdf:
        hdf.attrs["Schema"] = "fast-unsteady-campaign-pack/v1"
        hdf["Campaign/Storms/Storm Index"] = list(codes)
        hdf["Campaign/Storms/Exit Code"] = list(codes.values())
        hdf["Campaign/2D Flow Areas/A/Maximum Water Surface"] = [[1.0, 2.0]] * len(codes)


class FakeCli:
    """Answer ``capabilities``, ``solve`` and ``solve-ensemble`` like the engine.

    With ``help_text=V06`` it prints the receipt of a storm only for
    ``--events ndjson``, as 0.6 does.
    """

    def __init__(
        self,
        *,
        omitted=(),
        written=(),
        storms=None,
        raw=None,
        help_text="",
        silent=False,
        verdict="written",
        lost=(),
        reason="not written",
        uncompared=(),
        used=(),
    ):
        #: Features of the plan that nobody has compared with HEC-RAS, and
        #: unqualified ones that a key admits.
        self.uncompared, self.used = tuple(uncompared), tuple(used)
        self.help_text, self.silent, self.verdict = help_text, silent, verdict
        #: Storms whose staged file never reaches the output folder.
        self.lost = lost
        self.reason = reason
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

    def _qualify(self, argv, report):
        """Judge the plan's uncompared features as the build does.

        Returns the refusal, or ``None`` with the build's lists in ``report``.
        Like the engine, it leaves out lists without entries.
        """
        if "--qualified-only" in argv and "--qualified-only" not in self.help_text:
            return subprocess.CompletedProcess(argv, 2, "", "unknown flag --qualified-only")
        warns = "--qualified-only" in self.help_text
        if self.uncompared and (not warns or "--qualified-only" in argv):
            refusal = {"schema": report["schema"], "verdict": "refused"}
            return subprocess.CompletedProcess(argv, 3, json.dumps(refusal), "")
        if self.uncompared:
            report["run_with_warning"] = [
                {"key": key, "known": f"{key} was never compared"} for key in self.uncompared
            ]
        if self.uncompared or self.used:
            report["unqualified_features_used"] = [*self.used, *self.uncompared]
        return None

    def _solve(self, plan, out, envelope):
        record = _record(*(f for f in self.omitted if f not in self.written))
        _write_result(out, envelope=envelope)
        code = 4 if record["entries"] else 0
        return code, {
            "schema": "fast-unsteady-solve/v1",
            "verdict": self.verdict,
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
        if command == "--help":
            return subprocess.CompletedProcess(argv, 0, self.help_text, "")
        if command == "capabilities":
            record = _record(*self.omitted)
            for entry in record["entries"]:
                entry["reason"] = self.reason
            report = {
                "schema": "fast-unsteady-capabilities/v1",
                "verdict": "supported",
                "omitted_outputs": record,
            }
            code = 4 if record["entries"] else 0
            if refusal := self._qualify(argv, report):
                return refusal
            return subprocess.CompletedProcess(argv, code, json.dumps(report), "")
        if command == "solve":
            out = Path(argv[argv.index("--out") + 1])
            report = {"schema": "fast-unsteady-solve/v1"}
            if refusal := self._qualify(argv, report):
                return refusal
            code, solved = self._solve(argv[2], out, envelope)
            report |= solved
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
        pack = argv[argv.index("--campaign-pack") + 1] if "--campaign-pack" in argv else None
        events = "--events" in argv
        marks = {"schema": "fast-unsteady-solve/v1"}
        if refusal := self._qualify(argv, marks):
            return refusal
        # As in the engine, the summary has no ``run_with_warning``.
        used = marks.get("unqualified_features_used", [])
        for storm, plan in enumerate(plans):
            out = folder / f"storm-{storm}.hdf"
            code = self.storms.get(storm)
            if code is None and pack:
                code = 4 if self.omitted else 0
            elif code is None:
                code, report = self._solve(plan, out, envelope)
                report |= marks
                if code and self.help_text:
                    Path(f"{out}{fu.OMITTED_OUTPUTS_SUFFIX}").write_text(
                        json.dumps(report["omitted_outputs"])
                    )
                if storm in self.lost:
                    out.unlink()
                if events or not (self.help_text or self.silent):
                    printed.append(json.dumps(report, indent=None if events else 2))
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
                    "unqualified_features_used": used if code in (0, 4) else None,
                }
            )
        ok = all(item["ok"] for item in items)
        if pack and ok:
            _write_pack(pack, {item["storm"]: 4 if self.omitted else 0 for item in items})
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
        ({"rust_qualified_only": 1}, TypeError),
        ({"rust_follow_ras_exactly": 1}, TypeError),
        (
            {"rust_qualified_only": False, "rust_extra_args": ["--qualified-only"]},
            ValueError,
        ),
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
        {"rust_qualified_only": True},
        {"rust_follow_ras_exactly": True},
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


# --- engine 0.6 -------------------------------------------------------------


@pytest.mark.parametrize("omitted", [(), ("dss_output",)])
@pytest.mark.parametrize("help_text", ["", V06])
@pytest.mark.parametrize("envelope_only", [False, True])
def test_solved_plans_succeed_with_either_engine_generation(
    bundles, tmp_path, monkeypatch, omitted, help_text, envelope_only
):
    """0.6 prints no plan receipts without ``--events ndjson``; 0.5 rejects it."""
    cli = FakeCli(omitted=omitted, help_text=help_text)
    _install(monkeypatch, tmp_path, cli)

    sweep = fu.RasFastUnsteady.solve_ensemble(
        bundles,
        tmp_path / "out",
        envelope_only=envelope_only,
        accept_omitted_outputs=omitted,
    )

    assert sweep, sweep.execution_details_by_plan
    flags = cli.argv("solve-ensemble")[6:]
    assert flags[2 if envelope_only else 0 :] == (V06_FLAGS if help_text else [])
    for details in sweep.execution_details_by_plan.values():
        assert details["solver_report"]["schema"] == "fast-unsteady-solve/v1"


def test_plans_without_a_receipt_are_judged_on_their_files(
    bundles, tmp_path, monkeypatch
):
    cli = FakeCli(silent=True, lost=[1])
    _install(monkeypatch, tmp_path, cli)
    sweep = fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")
    assert dict(sweep.items()) == {"01": True, "02": False, "11": True}
    assert sweep.execution_details_by_plan["01"]["solver_report"]["storm"] == 0

    # Without a receipt, nothing shows that the requested DLL was used.
    dll = tmp_path / "libmmd.dll"
    dll.write_bytes(b"")
    unconfirmed = fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "libm", intel_libm=dll
    )
    assert not any(unconfirmed.values())


def test_warm_up_and_clustering_flags(bundles, tmp_path, monkeypatch):
    cli = FakeCli(help_text=V06)
    _install(monkeypatch, tmp_path, cli)
    solve = fu.RasFastUnsteady.solve_ensemble
    for number, (options, expected) in enumerate(
        [
            ({"warmup_fork": False}, ["--no-warmup-fork", *V06_FLAGS]),
            (
                {"warmup_fork": True, "cluster_storms": True},
                ["--warmup-fork", "--cluster-storms", "--events", "ndjson"],
            ),
            # What the caller wrote out is not contradicted or repeated.
            (
                {"extra_args": ["--cluster-storms", "--events", "ndjson"]},
                ["--cluster-storms", "--events", "ndjson"],
            ),
        ]
    ):
        cli.calls.clear()
        assert solve(bundles, tmp_path / f"out{number}", **options)
        assert cli.argv("solve-ensemble")[6:] == expected


def test_staged_results_count_once_they_arrive(bundles, tmp_path, monkeypatch):
    cli = FakeCli(help_text=V06, verdict="staged", lost=[2])
    _install(monkeypatch, tmp_path, cli)
    sweep = fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "out", stage_dir=tmp_path / "stage"
    )
    argv = cli.argv("solve-ensemble")
    assert argv[argv.index("--stage-dir") + 1] == str(tmp_path / "stage")
    assert dict(sweep.items()) == {"01": True, "02": True, "11": False}
    lost = sweep.execution_details_by_plan["11"]
    assert lost["result_hdf"] is None and "was not written" in lost["failure_detail"]


@pytest.mark.parametrize("omitted", [(), ("dss_output",)])
@pytest.mark.parametrize("check_bundles", [True, False])
def test_campaign_pack_replaces_the_result_files(
    bundles, tmp_path, monkeypatch, omitted, check_bundles
):
    cli = FakeCli(help_text=V06, omitted=omitted)
    _install(monkeypatch, tmp_path, cli)
    pack = tmp_path / "pack.h5"

    sweep = RasCmdr.compute_ensemble_rust(
        bundles,
        tmp_path / "out",
        campaign_pack=pack,
        writer_threads=2,
        check_bundles=check_bundles,
        rust_slim_deflate_level=3,
        rust_accept_omitted_outputs=omitted,
        rust_extra_args=["--cpu-workers", "2"],
    )

    assert sweep, sweep.execution_details_by_plan
    assert cli.argv("solve-ensemble")[6:] == [
        "--slim-deflate-level", "3", "--cpu-workers", "2",
        "--output-profile", "envelope-only",
        "--campaign-pack", str(pack), "--writer-threads", "2", *V06_FLAGS,
    ]
    for storm, details in enumerate(sweep.execution_details_by_plan.values()):
        assert (details["storm"], details["campaign_pack"]) == (storm, str(pack))
        assert details["result_hdf"] is None
        assert len(details["omitted_outputs"]["entries"]) == len(omitted)
    with pytest.raises(FileExistsError, match="pack"):
        fu.RasFastUnsteady.solve_ensemble(
            bundles, tmp_path / "again", campaign_pack=pack
        )


@pytest.mark.parametrize("name", ["storm-0.hdf", "Storm-12.HDF", "storm-0.hdf.tmp"])
def test_campaign_pack_cannot_use_a_result_name(bundles, tmp_path, monkeypatch, name):
    cli = FakeCli(help_text=V06)
    _install(monkeypatch, tmp_path, cli)
    # Another ensemble could be writing this file to its own output folder.
    pack = tmp_path / "other" / name
    with pytest.raises(ValueError, match="result name"):
        fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out", campaign_pack=pack)
    assert not pack.parent.exists() and not (tmp_path / "out").exists()


def test_failed_plan_loses_the_campaign_pack(bundles, tmp_path, monkeypatch):
    cli = FakeCli(help_text=V06, storms={1: 3})
    _install(monkeypatch, tmp_path, cli)
    sweep = fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "out", campaign_pack=tmp_path / "pack.h5"
    )
    details = sweep.execution_details_by_plan
    assert not any(sweep.values())
    assert details["02"]["failure_stage"] == "solve"
    assert details["01"]["failure_stage"] == "campaign_pack"
    assert "no campaign pack" in details["01"]["failure_detail"]


def test_output_options_reach_compute_plan(source, tmp_path, monkeypatch):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    monkeypatch.chdir(tmp_path)
    Path("mesh.g01.hdf").write_bytes(b"geometry")

    result = _compute(
        source,
        tmp_path,
        rust_linear_solver="direct",
        rust_output_profile="fim-slim",
        rust_slim_deflate_level=0,
        rust_shared_geometry="mesh.g01.hdf",
        rust_mesh_cache="cache",
        rust_stage_dir=Path("stage"),
        rust_extra_args=["--extra-series", "Face Velocity"],
    )

    assert result, result.failure_reason
    solve = cli.argv("solve")
    assert solve[solve.index("--out") + 2 :] == [
        "--linear-solver", "direct", "--output-profile", "fim-slim",
        "--slim-deflate-level", "0",
        "--shared-geometry", str(tmp_path / "mesh.g01.hdf"),
        "--mesh-cache", str(tmp_path / "cache"),
        "--stage-dir", str(tmp_path / "stage"),
        "--extra-series", "Face Velocity",
    ]
    assert len(cli.argv("capabilities")) == 5, "none of these decides admission"


@pytest.mark.parametrize("profile", ["envelope-only", "fim-slim", "fim-slim-full-geom"])
def test_compact_results_never_replace_the_plan_hdf(
    source, tmp_path, monkeypatch, profile
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    result = RasCmdr.compute_plan(
        PLAN, ras_object=source, engine="rust", rust_output_profile=profile
    )
    assert not result and "dest_folder" in result.failure_reason
    assert cli.calls == []


@pytest.mark.parametrize(
    "option, error",
    [
        ({"rust_linear_solver": "pcg"}, ValueError),
        ({"rust_output_profile": "slim"}, ValueError),
        ({"rust_output_profile": 1}, TypeError),
        ({"rust_slim_deflate_level": 3}, ValueError),
        ({"rust_slim_deflate_level": 10, "rust_output_profile": "fim-slim"}, ValueError),
        ({"rust_shared_geometry": __file__}, ValueError),
        (
            {"rust_shared_geometry": __file__, "rust_output_profile": "fim-slim-full-geom"},
            ValueError,
        ),
        (
            {"rust_shared_geometry": "none.hdf", "rust_output_profile": "fim-slim"},
            FileNotFoundError,
        ),
        ({"rust_mesh_cache": " "}, ValueError),
        ({"rust_stage_dir": 5}, TypeError),
        (
            {
                "rust_output_profile": "full",
                "rust_extra_args": ["--output-profile", "fim-slim"],
            },
            ValueError,
        ),
    ],
)
def test_invalid_output_options_raise_before_anything_runs(
    source, tmp_path, monkeypatch, option, error
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    with pytest.raises(error):
        _compute(source, tmp_path, **option)
    assert cli.calls == [] and not (tmp_path / "run").exists()
    with pytest.raises(ValueError, match=next(iter(option))):
        RasCmdr.compute_plan("01", **option)


@pytest.mark.parametrize(
    "option",
    [
        {"writer_threads": 0},
        {"writer_threads": 17},
        {"writer_threads": 2, "extra_args": ["--writer-threads", "2"]},
        {"extra_args": ["--campaign-pack", "p.h5"]},
        {"campaign_pack": "p.h5", "output_profile": "fim-slim"},
        {"campaign_pack": "p.h5", "extra_args": ["--output-profile", "full"]},
        {"campaign_pack": "p.h5", "extra_args": ["--cpu-workers", "2"]},
        {"envelope_only": True, "output_profile": "full"},
    ],
)
def test_invalid_ensemble_options(bundles, tmp_path, monkeypatch, option):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    with pytest.raises(ValueError):
        fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out", **option)
    assert cli.calls == [] and not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "reason, ambient, admitted",
    [
        (V06_REASON, None, True),
        (V06_REASON, "1", True),
        (V06_REASON, "0", False),
        ("not written", None, False),
    ],
)
def test_reference_output_written_by_default_needs_no_acceptance(
    source, tmp_path, monkeypatch, reason, ambient, admitted
):
    """0.6 writes the series by default, though ``capabilities`` lists them."""
    cli = FakeCli(
        omitted=["reference_output"], written=["reference_output"], reason=reason
    )
    _install(monkeypatch, tmp_path, cli)
    if ambient is not None:
        monkeypatch.setenv(SWITCH, ambient)
    result = _compute(source, tmp_path)
    assert bool(result) is admitted
    if not admitted:
        assert result.execution_details["failure_stage"] == "capabilities"


@pytest.mark.integration
@pytest.mark.parametrize("envelope_only", [False, True])
def test_real_engine_reports_every_solved_plan(tmp_path, envelope_only):
    """Contract test: the receipts of the real CLI, not of the stand-in."""
    bundle = os.environ.get("RAS_FAST_UNSTEADY_ENSEMBLE_BUNDLE")
    executable = os.environ.get("RAS_FAST_UNSTEADY_EXECUTABLE", "fast-unsteady")
    if not bundle or not shutil.which(executable):
        pytest.skip("Requires fast-unsteady and a 2D pre-solve bundle")
    sweep = fu.RasFastUnsteady.solve_ensemble(
        {"a": bundle, "b": bundle},
        tmp_path / "out",
        executable=executable,
        envelope_only=envelope_only,
        accept_omitted_outputs=fu.OMISSION_FAMILIES,
    )
    assert sweep.receipt["all_ok"] is True
    assert sweep, sweep.execution_details_by_plan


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


@pytest.mark.parametrize("how", ["option", "dotted", "extra_args"])
@pytest.mark.parametrize("overwrite_dest", [True, False])
def test_shared_geometry_inside_the_destination_is_never_deleted(
    source, tmp_path, monkeypatch, how, overwrite_dest
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    mesh = tmp_path / "run" / "shared" / "mesh.g01.hdf"
    mesh.parent.mkdir(parents=True)
    mesh.write_bytes(b"geometry")
    earlier = tmp_path / "run" / "earlier.hdf"
    earlier.write_bytes(b"links to the mesh")
    options = {"rust_shared_geometry": mesh}
    if how == "dotted":
        options = {"rust_shared_geometry": f"{tmp_path}/src/../run/shared/mesh.g01.hdf"}
    elif how == "extra_args":
        options = {"rust_extra_args": ["--shared-geometry", str(mesh)]}

    result = _compute(
        source,
        tmp_path,
        overwrite_dest=overwrite_dest,
        rust_output_profile="fim-slim",
        **options,
    )

    assert not result and "outside the compute destination" in result.failure_reason
    assert mesh.read_bytes() == b"geometry"
    assert earlier.read_bytes() == b"links to the mesh"
    assert cli.calls == []


def test_shared_geometry_outside_the_destination_survives_overwrite(
    source, tmp_path, monkeypatch
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    # A sibling whose name starts like the destination is not inside it.
    mesh = tmp_path / "run-shared" / "mesh.g01.hdf"
    mesh.parent.mkdir()
    mesh.write_bytes(b"geometry")
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "old.txt").write_text("old")

    result = _compute(
        source,
        tmp_path,
        overwrite_dest=True,
        rust_output_profile="fim-slim",
        rust_shared_geometry=mesh,
    )

    assert result, result.failure_reason
    assert mesh.read_bytes() == b"geometry"
    assert not (tmp_path / "run" / "old.txt").exists()


def _locks(folder):
    return [path.name for path in folder.rglob(f"*{fu._PROMOTION_LOCK_SUFFIX}")]


class PausingCli(FakeCli):
    """Hold the first ``solve-ensemble`` until ``resume`` is set."""

    def __init__(self, **options):
        super().__init__(**options)
        self.solving, self.resume = threading.Event(), threading.Event()

    def run(self, argv, *, env, **kwargs):
        if argv[1] == "solve-ensemble" and not self.solving.is_set():
            self.solving.set()
            assert self.resume.wait(30)
        return super().run(argv, env=env, **kwargs)


@pytest.mark.parametrize("shared", ["folder", "pack"])
def test_second_ensemble_cannot_use_the_outputs_of_a_running_one(
    bundles, tmp_path, monkeypatch, shared
):
    cli = PausingCli(help_text=V06)
    _install(monkeypatch, tmp_path, cli)
    solve = fu.RasFastUnsteady.solve_ensemble
    first, second = tmp_path / "out", tmp_path / "out"
    options = {}
    if shared == "pack":
        second = tmp_path / "other"
        options = {"campaign_pack": tmp_path / "packs" / "peaks.h5"}

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(solve, bundles, first, **options)
        try:
            assert cli.solving.wait(30)
            with pytest.raises(FileExistsError, match="Another ensemble run"):
                solve(bundles, second, **options)
        finally:
            cli.resume.set()
        assert running.result(30)

    assert sum(argv[1] == "solve-ensemble" for argv in cli.calls) == 1
    assert _locks(tmp_path) == []


def test_ensembles_started_together_never_share_a_folder(bundles, tmp_path, monkeypatch):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    start = threading.Barrier(4)

    def solve():
        start.wait(30)
        try:
            return fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")
        except FileExistsError as exc:
            return exc

    with ThreadPoolExecutor(4) as pool:
        results = [run.result(60) for run in [pool.submit(solve) for _ in range(4)]]

    solved = [item for item in results if isinstance(item, RustEnsembleResult)]
    assert len(solved) == 1 and solved[0]
    assert sum(argv[1] == "solve-ensemble" for argv in cli.calls) == 1
    assert _locks(tmp_path) == []


def test_ensembles_can_write_different_packs_to_one_folder(
    bundles, tmp_path, monkeypatch
):
    cli = PausingCli(help_text=V06)
    _install(monkeypatch, tmp_path, cli)
    solve = fu.RasFastUnsteady.solve_ensemble
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(
            solve, bundles, tmp_path / "a", campaign_pack=tmp_path / "packs" / "a.h5"
        )
        try:
            assert cli.solving.wait(30)
            assert solve(
                bundles, tmp_path / "b", campaign_pack=tmp_path / "packs" / "b.h5"
            )
        finally:
            cli.resume.set()
        assert running.result(30)


def test_single_plan_run_cannot_clear_the_folder_of_a_running_ensemble(
    source, bundles, tmp_path, monkeypatch
):
    cli = PausingCli()
    _install(monkeypatch, tmp_path, cli)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(
            fu.RasFastUnsteady.solve_ensemble, bundles, tmp_path / "run"
        )
        try:
            assert cli.solving.wait(30)
            result = _compute(source, tmp_path, overwrite_dest=True)
        finally:
            cli.resume.set()
        assert running.result(30)
    assert not result and "in use by another run" in result.failure_reason
    assert len(list((tmp_path / "run").glob("storm-*.hdf"))) == len(bundles)


def test_ensemble_stays_out_of_a_folder_a_single_plan_run_owns(
    bundles, tmp_path, monkeypatch
):
    cli = FakeCli()
    _install(monkeypatch, tmp_path, cli)
    lock = tmp_path / "out" / f".Project{fu._PROMOTION_LOCK_SUFFIX}"
    lock.parent.mkdir()
    lock.write_text("owner")
    with pytest.raises(FileExistsError, match="Another run is using"):
        fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")
    assert cli.calls == [] and _locks(tmp_path) == [lock.name]


def test_ensemble_releases_its_locks_after_a_failure(bundles, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, FakeCli(omitted=["dss_output"]))
    assert not fu.RasFastUnsteady.solve_ensemble(
        bundles, tmp_path / "out", campaign_pack=tmp_path / "pack.h5"
    )
    assert _locks(tmp_path) == []
    _install(monkeypatch, tmp_path, FakeCli())
    assert fu.RasFastUnsteady.solve_ensemble(bundles, tmp_path / "out")


@pytest.mark.parametrize("check_bundles", [True, False])
def test_campaign_pack_needs_reference_output_accepted(
    bundles, tmp_path, monkeypatch, check_bundles
):
    """0.6 writes the series to a result HDF by default, but never to a pack."""
    cli = FakeCli(help_text=V06, omitted=["reference_output"], reason=V06_REASON)
    _install(monkeypatch, tmp_path, cli)
    solve = fu.RasFastUnsteady.solve_ensemble
    options = {"check_bundles": check_bundles}
    refused = solve(bundles, tmp_path / "a", campaign_pack=tmp_path / "a.h5", **options)
    assert not any(refused.values())
    assert solve(
        bundles,
        tmp_path / "b",
        campaign_pack=tmp_path / "b.h5",
        accept_omitted_outputs=["reference_output"],
        **options,
    )


@pytest.mark.parametrize(
    "help_text, options, expected",
    [
        (V07, {}, False),
        (V07, {"rust_follow_ras_exactly": False}, False),
        (V07, {"rust_follow_ras_exactly": True}, True),
        (V07, {"rust_follow_ras_exactly": True, "rust_extra_args": [FOLLOW]}, True),
        (V06, {"rust_follow_ras_exactly": True}, False),
        (V06, {"rust_extra_args": [FOLLOW]}, False),
        ("", {"rust_follow_ras_exactly": True}, False),
    ],
)
def test_follow_ras_exactly_on_supported_solves_only(
    source, tmp_path, monkeypatch, help_text, options, expected
):
    cli = FakeCli(help_text=help_text)
    _install(monkeypatch, tmp_path, cli)
    result = _compute(source, tmp_path, **options)

    assert result, result.failure_reason
    assert FOLLOW not in cli.argv("capabilities")
    assert cli.argv("solve").count(FOLLOW) == expected
    record = result.execution_details.get("engine_options", {})
    assert (FOLLOW in record.get("arguments", [])) == expected
    if any(options.values()):
        assert record["follow_ras_exactly"] is True
    else:
        assert not any(argv[1] == "--help" for argv in cli.calls)


@pytest.mark.parametrize("help_text", [V06, V07])
def test_follow_ras_exactly_ensemble(bundles, tmp_path, monkeypatch, help_text):
    cli = FakeCli(help_text=help_text)
    _install(monkeypatch, tmp_path, cli)
    result = RasCmdr.compute_ensemble_rust(
        bundles, tmp_path / "out", rust_follow_ras_exactly=True, rust_qualified_only=True
    )

    assert result, result.execution_details_by_plan
    assert all(FOLLOW not in argv for argv in cli.calls if argv[1] == "capabilities")
    solve = cli.argv("solve-ensemble")
    assert solve.count(FOLLOW) == (help_text == V07)
    assert solve.count("--qualified-only") == (help_text == V07)


QUALIFIED_ONLY = "--qualified-only"
STRICT = [{"rust_qualified_only": True}, {"rust_extra_args": [QUALIFIED_ONLY]}]


@pytest.mark.parametrize("help_text", [V06, V061])
@pytest.mark.parametrize("strict", STRICT)
def test_strict_check_and_solve_agree(source, tmp_path, monkeypatch, help_text, strict):
    """0.6.0 rejects the flag and is strict without it; 0.6.1 needs it on both commands."""
    cli = FakeCli(help_text=help_text)
    _install(monkeypatch, tmp_path, cli)

    result = _compute(source, tmp_path, **strict)

    assert result, result.failure_reason
    for command in ("capabilities", "solve"):
        assert cli.argv(command).count(QUALIFIED_ONLY) == (help_text == V061), command
    options = result.execution_details["engine_options"]
    assert options["qualified_only"] is True
    assert (QUALIFIED_ONLY in options.get("arguments", [])) == (help_text == V061)


@pytest.mark.parametrize("help_text", [V06, V061])
@pytest.mark.parametrize("strict", STRICT)
def test_strict_run_refuses_an_uncompared_feature_before_solving(
    source, tmp_path, monkeypatch, help_text, strict
):
    cli = FakeCli(help_text=help_text, uncompared=["event.wind"])
    _install(monkeypatch, tmp_path, cli)

    result = _compute(source, tmp_path, **strict)

    assert not result
    details = result.execution_details
    assert (details["status"], details["failure_stage"]) == ("refused", "capabilities")
    assert not any(argv[1] == "solve" for argv in cli.calls)


def test_unreadable_help_never_drops_the_strict_request(source, tmp_path, monkeypatch):
    cli = FakeCli(help_text="")
    _install(monkeypatch, tmp_path, cli)
    result = _compute(source, tmp_path, rust_qualified_only=True)
    assert not result, "a build that may run with a warning must not do so unnoticed"
    assert QUALIFIED_ONLY in cli.argv("capabilities")


def test_run_with_warning_is_reported_and_logged(source, tmp_path, monkeypatch, caplog):
    cli = FakeCli(help_text=V061, uncompared=["event.wind"], used=["plan.breach"])
    _install(monkeypatch, tmp_path, cli)
    monkeypatch.setattr(fu.logger, "propagate", True)

    with caplog.at_level("WARNING", logger=fu.logger.name):
        result = _compute(source, tmp_path)

    assert result, result.failure_reason
    warned = [{"key": "event.wind", "known": "event.wind was never compared"}]
    for report in (result.execution_details, result.execution_details["capabilities"]):
        assert report["run_with_warning"] == warned
        assert report["unqualified_features_used"] == ["plan.breach", "event.wind"]
    logged = [r.getMessage() for r in caplog.records if "event.wind" in r.getMessage()]
    assert len(logged) == 1 and "never compared" in logged[0]


@pytest.mark.parametrize("help_text", ["", V06, V061])
def test_qualified_run_has_empty_lists(source, tmp_path, monkeypatch, help_text):
    """No build prints an empty list; the result has both lists all the same."""
    cli = FakeCli(help_text=help_text)
    _install(monkeypatch, tmp_path, cli)
    details = _compute(source, tmp_path).execution_details
    for report in (details, details["capabilities"]):
        assert report["run_with_warning"] == report["unqualified_features_used"] == []


def test_run_that_fails_before_the_check_has_both_lists(source, tmp_path, monkeypatch):
    def missing(_executable):
        raise FileNotFoundError("no engine")

    monkeypatch.setattr(fu, "_resolve_cli", missing)
    result = _compute(source, tmp_path)
    assert not result and "no engine" in result.execution_details["failure_detail"]
    assert result.execution_details["run_with_warning"] == []
    assert result.execution_details["unqualified_features_used"] == []


def test_check_bundle_refuses_like_the_solve(tmp_path, monkeypatch):
    cli = FakeCli(help_text=V061, uncompared=["event.wind"])
    _install(monkeypatch, tmp_path, cli)
    check = fu.RasFastUnsteady.check_bundle
    assert check("x.p01.tmp.hdf")["run_with_warning"][0]["key"] == "event.wind"
    refused = check("x.p01.tmp.hdf", qualified_only=True)
    assert refused["verdict"] == "refused" and refused["run_with_warning"] == []


@pytest.mark.parametrize("pack", [False, True])
@pytest.mark.parametrize("check_bundles", [True, False])
def test_ensemble_reports_run_with_warning_for_each_plan(
    bundles, tmp_path, monkeypatch, caplog, pack, check_bundles
):
    cli = FakeCli(help_text=V061, uncompared=["event.wind"])
    _install(monkeypatch, tmp_path, cli)
    monkeypatch.setattr(fu.logger, "propagate", True)
    with caplog.at_level("WARNING", logger=fu.logger.name):
        sweep = RasCmdr.compute_ensemble_rust(
            bundles,
            tmp_path / "out",
            check_bundles=check_bundles,
            campaign_pack=tmp_path / "pack.h5" if pack else None,
        )
    assert sweep, sweep.execution_details_by_plan
    logged = [r.getMessage() for r in caplog.records if "event.wind" in r.getMessage()]
    assert len(logged) == len(bundles), "each plan warns once"
    for details in sweep.execution_details_by_plan.values():
        assert [item["key"] for item in details["run_with_warning"]] == ["event.wind"]
        assert details["unqualified_features_used"] == ["event.wind"]


@pytest.mark.parametrize("help_text", [V06, V061])
@pytest.mark.parametrize("uncompared", [(), ("event.wind",)])
def test_strict_ensemble(bundles, tmp_path, monkeypatch, help_text, uncompared):
    cli = FakeCli(help_text=help_text, uncompared=uncompared)
    _install(monkeypatch, tmp_path, cli)
    sweep = RasCmdr.compute_ensemble_rust(
        bundles, tmp_path / "out", rust_qualified_only=True
    )
    solved = [argv for argv in cli.calls if argv[1] == "solve-ensemble"]
    checks = [argv for argv in cli.calls if argv[1] == "capabilities"]
    assert bool(sweep) is not bool(uncompared)
    assert len(checks) == 3 and len(solved) == (not uncompared)
    for argv in (*checks, *solved):
        assert (QUALIFIED_ONLY in argv) == (help_text == V061)
    for details in sweep.execution_details_by_plan.values():
        assert details["status"] == ("refused" if uncompared else "completed")
        assert details["engine_options"]["qualified_only"] is True


@pytest.mark.integration
def test_real_engine_strict_check_matches_its_solve(tmp_path):
    """Contract test: any real build, 0.6.0 included, judges a plan alike in both commands."""
    bundle = os.environ.get("RAS_FAST_UNSTEADY_ENSEMBLE_BUNDLE")
    executable = os.environ.get("RAS_FAST_UNSTEADY_EXECUTABLE", "fast-unsteady")
    if not bundle or not shutil.which(executable):
        pytest.skip("Requires fast-unsteady and a 2D pre-solve bundle")
    for strict in (None, True):
        report = fu.RasFastUnsteady.check_bundle(
            bundle, executable=executable, qualified_only=strict
        )
        sweep = fu.RasFastUnsteady.solve_ensemble(
            {"a": bundle},
            tmp_path / f"out-{strict}",
            executable=executable,
            check_bundles=False,
            qualified_only=strict,
            accept_omitted_outputs=fu.OMISSION_FAMILIES,
        )
        assert bool(sweep) is (report["verdict"] == "supported"), strict
        details = sweep.execution_details_by_plan["a"]
        if strict:
            assert details["run_with_warning"] == []
        elif sweep:
            assert details["run_with_warning"] == report["run_with_warning"]
