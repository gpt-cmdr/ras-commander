"""Focused regression coverage for experimental native/Rust engine validation."""

import importlib
import os
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr, RasPrj, RasValidate, init_ras_project
from ras_commander._engine_parity import (
    BASE_SERIES,
    XS_ATTRIBUTES,
    collect_evidence,
    format_report,
    run_harness,
    statistical_floor,
)
from ras_commander.RasValidate import EngineComparisonResult

# "ras_commander.RasValidate" is the class once the package is imported.
VALIDATE = importlib.import_module("ras_commander.RasValidate")

WSE = f"{BASE_SERIES}/Cross Sections/Water Surface"
TIME = f"{BASE_SERIES}/Time Date Stamp"


def _write_results(path, values):
    with h5py.File(path, "w") as hdf:
        hdf[WSE] = values
        hdf[TIME] = [b"01JAN2000 00:00:00", b"01JAN2000 01:00:00"]
        hdf[XS_ATTRIBUTES] = np.array(
            [(b"Main", b"Lower", b"20"), (b"Main", b"Lower", b"10")],
            dtype=[("River", "S8"), ("Reach", "S8"), ("Station", "S8")],
        )


def _report(max_abs, *, extra=0):
    return {
        "baseline": {"placeholder": False},
        "candidate": {"placeholder": False},
        "counts": {
            "baseline_datasets": 3,
            "candidate_datasets": 3 + extra,
            "extra_in_candidate": extra,
        },
        "datasets": [
            {
                "path": WSE,
                "status": "numeric",
                "cat": "wse",
                "bitwise": False,
                "max_abs": max_abs,
            },
        ],
        "summary_attrs": [],
        "l1": {"reasons": ["1 dataset differs"]},
        "l2": {"reasons": [], "metrics": {"volume": {"baseline_error_acre_ft": 0.0}}},
    }


def test_worst_difference_links_to_cross_section_and_time(tmp_path):
    a, b = tmp_path / "native.hdf", tmp_path / "rust.hdf"
    _write_results(a, [[20.0, 21.0], [22.0, 23.0]])
    _write_results(b, [[20.0, 21.0], [22.0, 23.005]])
    report = _report(0.005)
    assert collect_evidence(report, a, b)
    assert report["l2"]["pass"]
    assert report["datasets"][0]["worst_difference"] == {
        "index": [1, 1],
        "time": "01JAN2000 01:00:00",
        "location": {"River": "Main", "Reach": "Lower", "Station": "10"},
        "baseline": 23.0,
        "candidate": 23.005,
    }


def test_different_time_axis_and_infinite_wse_fail_l2(tmp_path):
    a, b = tmp_path / "native.hdf", tmp_path / "rust.hdf"
    _write_results(a, [[20.0, 21.0], [22.0, 23.0]])
    _write_results(b, [[20.0, 21.0], [22.0, float("inf")]])
    with h5py.File(b, "r+") as hdf:
        hdf[TIME][1] = b"01JAN2000 01:30:00"
    report = _report(0.0)
    assert not collect_evidence(report, a, b)
    assert not report["l2"]["pass"]
    assert report["datasets"][0]["nonfinite_mismatches"] == 1


def test_l3_compares_distribution_beyond_the_maximum(tmp_path):
    a, b, c = [tmp_path / name for name in ("native.hdf", "rust.hdf", "repeat.hdf")]
    _write_results(a, [[20.0, 21.0], [22.0, 23.0]])
    _write_results(b, [[20.0, 21.5], [22.0, 23.25]])
    _write_results(c, [[20.0, 21.5], [22.0, 23.0]])
    assert statistical_floor(_report(0.5), _report(0.5), a, b, c)
    _write_results(c, [[20.0, 21.75], [22.0, 23.25]])
    assert not statistical_floor(_report(0.5), _report(0.75), a, b, c)


def test_native_and_rust_only_options_are_distinct():
    with pytest.raises(ValueError, match="rust_executable"):
        RasCmdr.compute_plan("01", rust_executable="fast-unsteady")
    with pytest.raises(ValueError, match="skip_existing"):
        RasCmdr.compute_plan("01", engine="rust", skip_existing=True)


@pytest.mark.integration
@pytest.mark.parametrize(
    "project, stem, plan",
    [
        ("JunctionHydraulics", "JunctionHydraulics", "04"),
        ("Multiple_Reaches_with_Hydraulic_Structures", "3ReachUnsteady", "02"),
    ],
)
def test_engine_comparison_on_hec_ras_example(tmp_path, project, stem, plan):
    config = [
        os.environ.get(name)
        for name in (
            "RAS_FAST_UNSTEADY_TEST_EXAMPLES",
            "FAST_UNSTEADY_EXE",
            "FAST_UNSTEADY_COMPARE",
        )
    ]
    if not all(config):
        pytest.skip(
            "Set the example root, fast-unsteady CLI, and comparison script paths"
        )
    source_root, executable, compare_script = config
    source_path = Path(source_root) / project
    plan_path = source_path / f"{stem}.p{plan}"
    prj_path = source_path / f"{stem}.prj"
    original_input = (prj_path.read_bytes(), plan_path.read_bytes())
    source = init_ras_project(
        source_path,
        "7.0.2",
        ras_object=RasPrj(),
        hide_intro=True,
        load_results_summary=False,
    )

    result = RasValidate.compare_engines(
        plan_path,
        ras_object=source,
        output_folder=tmp_path / "comparison",
        rust_executable=executable,
        compare_script=compare_script,
        rust_accept_omitted_outputs=["dss_output"],
        num_cores=1,
    )

    assert result.parity_level == "L1", result.failure or result.comparison
    assert result.runs["Rust"]["capabilities"]["verdict"] == "supported"
    assert result.runs["Rust"]["publication_lock_released"]
    assert Path(result.runs["Native"]["result_hdf"]) != Path(
        result.runs["Rust"]["result_hdf"]
    )
    assert result.timings["Native unsteady computation"] > 0
    assert result.timings["Rust solve process"] > 0
    assert result.report_path.is_file()
    assert original_input == (prj_path.read_bytes(), plan_path.read_bytes())


def test_comparison_harness_has_a_timeout(tmp_path):
    script = tmp_path / "compare.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="exceeded"):
        run_harness(
            script, tmp_path / "a.hdf", tmp_path / "b.hdf", tmp_path / "out",
            "Plan 01", 1e-3, 1e-3, timeout=1,
        )
    with pytest.raises(FileNotFoundError):
        run_harness(
            tmp_path / "missing.py", tmp_path / "a.hdf", tmp_path / "b.hdf",
            tmp_path / "out", "Plan 01", 1e-3, 1e-3,
        )


# The options of harness/compare.py in the public fast-unsteady releases 0.2.0 to 0.7.0.
HARNESS = """
import argparse, json, pathlib
ap = argparse.ArgumentParser()
for name in ("--baseline", "--candidate", "--out-dir", "--label", "--noise-floor"):
    ap.add_argument(name)
for name in ("--wse-tol", "--flow-rel-tol", "--volume-rel-tol", "--wet-depth-tol"):
    ap.add_argument(name, type=float)
a = vars(ap.parse_args())
out = pathlib.Path(a["out_dir"])
out.mkdir()
report = {"schema": "fast-unsteady-parity/v1", "options": a}
report["units"] = {"system": "SI Units"}
(out / "report.json").write_text(json.dumps(report), encoding="utf-8")
"""
# Releases before 0.6.0 know no units and hold metres to 0.01 as well.
OLD_HARNESS = HARNESS.replace('report["units"] = {"system": "SI Units"}\n', "")


def _script(folder, text):
    script = folder / "compare.py"
    script.write_text(text, encoding="utf-8")
    return script


def _project(folder, units="English Units"):
    prj = folder / "Creek.prj"
    prj.write_text(f"Proj Title=Creek\n{units}\n", encoding="utf-8")
    return SimpleNamespace(project_folder=folder / "project", prj_file=prj)


def test_the_options_are_those_of_the_released_harness(tmp_path):
    report = run_harness(
        _script(tmp_path, HARNESS), tmp_path / "a.hdf", tmp_path / "b.hdf",
        tmp_path / "out", "Plan 01", 2e-3, 3e-3,
    )
    options = report["options"]
    assert options["flow_rel_tol"] == 2e-3
    assert options["volume_rel_tol"] == 3e-3
    # The harness knows the unit system. A limit in feet would be wrong for an SI plan.
    assert options["wse_tol"] is None


@pytest.mark.parametrize(
    "systems, accepted",
    [
        (("US Customary", "US Customary"), True),
        ((["US Customary"], "US Customary"), True),
        (("SI Units", "SI Units"), False),
        (("US Customary", "SI Units"), False),
        (("US Customary", None), False),
    ],
)
def test_an_old_script_grades_only_results_in_feet(tmp_path, systems, accepted):
    paths = [tmp_path / "a.hdf", tmp_path / "b.hdf"]
    for path, system in zip(paths, systems):
        with h5py.File(path, "w") as hdf:
            if system:
                hdf.attrs["Units System"] = np.bytes_(system)
    call = (_script(tmp_path, OLD_HARNESS), *paths, tmp_path / "out", "Plan 01", 1e-3, 1e-3)
    if accepted:
        assert "units" not in run_harness(*call)
    else:
        with pytest.raises(ValueError, match="0.6.0 or newer"):
            run_harness(*call)


@pytest.mark.parametrize("text, units, refused", [
    (OLD_HARNESS, "SI Units", True),
    (OLD_HARNESS, "English Units", False),
    (HARNESS, "SI Units", False),
], ids=["old script, metres", "old script, feet", "new script, metres"])
def test_an_old_script_stops_an_si_project_before_the_runs(
    tmp_path, monkeypatch, text, units, refused
):
    ran = []

    def compute_plan(number, **options):
        ran.append(number)
        raise RuntimeError("stop here")

    monkeypatch.setattr(RasCmdr, "compute_plan", compute_plan)
    monkeypatch.setattr(VALIDATE, "_source_plan", lambda plan, source: ("01", None))
    options = {
        "ras_object": _project(tmp_path, units),
        "output_folder": tmp_path / "out",
        "compare_script": _script(tmp_path, text),
    }
    if refused:
        with pytest.raises(ValueError, match="0.6.0 or newer"):
            RasValidate.compare_engines("01", **options)
        assert not (tmp_path / "out").exists()
    else:
        assert RasValidate.compare_engines("01", **options).failure == "stop here"
    assert ran == ([] if refused else ["01"])


@pytest.mark.parametrize(
    "units, length, flow, volume",
    [
        (None, "ft", "cfs", "acre-ft"),
        ({"length": "m", "flow": "m^3/s", "volume": "1000 m^3"}, "m", "m^3/s", "1000 m^3"),
    ],
)
def test_the_report_names_the_units_of_the_results(tmp_path, units, length, flow, volume):
    level = {"pass": True, "reasons": []}
    metrics = {
        "wse": {"max_abs": 0.25},
        "flow": {"max_abs": 1.5, "max_rel": 0.1},
        "volume": {"baseline_error_acre_ft": 2.0, "candidate_error_acre_ft": 3.0},
    }
    report = {
        "baseline": {"program_version": "HEC-RAS 7.0.2"},
        "l1": level, "l2": {**level, "metrics": metrics}, "l3": level,
        "datasets": [],
    }
    if units:
        report["units"] = units
    result = EngineComparisonResult("01", tmp_path / "report.md", comparison=report)
    text = format_report(result, 1)
    assert f"WSE difference ({length}) 0.25" in text
    assert f"absolute flow difference ({flow}) 1.5" in text
    assert f"Native volume error ({volume}) 2.0" in text
    assert f"Rust volume error ({volume}) 3.0" in text
    # The harness's own report has ft and cfs beside some SI values.
    assert ("The values are in m and m^3/s." in text) is (length == "m")


def test_the_report_says_how_the_steps_were_taken(tmp_path):
    def text(started=True, **run):
        if started:
            run["solve_seconds"] = 1.0
        result = EngineComparisonResult("01", tmp_path / "report.md", runs={"Rust": run})
        return format_report(result, 1)

    steps = {"follow_ras_exactly": False, "steps_redone": 7, "steps_not_converged": 2}
    done = text(solver_report={"engine_report": {"converged_steps": steps}})
    assert "steps kept as HEC-RAS keeps them False, steps repeated 7, steps not converged 2" in done
    assert "engine options" not in done

    exact = {"arguments": ["--follow-ras-exactly"], "follow_ras_exactly": True}
    assert "- engine options --follow-ras-exactly" in text(engine_options=exact)
    assert "ran without --follow-ras-exactly" not in text(engine_options=exact)
    assert "ran without --follow-ras-exactly" in text(engine_options={"follow_ras_exactly": True})
    # Stopped before the solve: nobody has asked the engine yet.
    assert "steps" not in text(False, engine_options={"follow_ras_exactly": True})
    assert "engine options" not in text(False, engine_options=exact)
    assert "steps" not in text()


@pytest.mark.parametrize("options, exactly, flow, volume", [
    ({}, False, 1e-3, 1e-3),
    ({"rust_follow_ras_exactly": True, "flow_rel_tol": 2e-3, "volume_rel_tol": 3e-3},
     True, 2e-3, 3e-3),
])
def test_the_settings_reach_the_run_and_the_harness(
    tmp_path, monkeypatch, options, exactly, flow, volume
):
    seen = {}

    def compute_plan(number, **given):
        seen["exactly"] = given["rust_follow_ras_exactly"]
        return SimpleNamespace(execution_details={
            "solver_report": {"engine_report": {"run_s": 1.0}}, "result_hdf": "rust.hdf",
        })

    def harness(script, native, candidate, output, label, flow_tolerance, volume_tolerance):
        seen["tolerances"] = flow_tolerance, volume_tolerance
        raise ValueError("stop here")

    monkeypatch.setattr(RasCmdr, "compute_plan", compute_plan)
    monkeypatch.setattr(VALIDATE, "_source_plan", lambda plan, source: ("01", None))
    monkeypatch.setattr(VALIDATE, "_run_native", lambda *a: Path("native.hdf"))
    monkeypatch.setattr(VALIDATE, "run_harness", harness)
    result = RasValidate.compare_engines(
        "01",
        ras_object=_project(tmp_path),
        output_folder=tmp_path / "out",
        compare_script=_script(tmp_path, HARNESS),
        **options,
    )
    assert result.failure == "stop here"
    assert seen == {"exactly": exactly, "tolerances": (flow, volume)}


@pytest.mark.parametrize("length", [None, "ft"])
def test_results_that_do_not_say_si_are_not_graded_for_an_si_project(tmp_path, monkeypatch, length):
    run = SimpleNamespace(execution_details={
        "solver_report": {"engine_report": {"run_s": 1.0}}, "result_hdf": "rust.hdf",
    })
    monkeypatch.setattr(RasCmdr, "compute_plan", lambda number, **given: run)
    monkeypatch.setattr(VALIDATE, "_source_plan", lambda plan, source: ("01", None))
    monkeypatch.setattr(VALIDATE, "_run_native", lambda *a: Path("native.hdf"))
    report = {"units": {"length": length}} if length else {}
    monkeypatch.setattr(VALIDATE, "run_harness", lambda *a: report)
    result = RasValidate.compare_engines(
        "01",
        ras_object=_project(tmp_path, "SI Units"),
        output_folder=tmp_path / "out",
        compare_script=_script(tmp_path, HARNESS),
    )
    assert result.failure == "The project uses SI units, but its results do not say so"
    assert result.parity_level is None
