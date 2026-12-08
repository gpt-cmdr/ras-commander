"""Focused regression coverage for experimental native/Rust engine validation."""

import os
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr, RasPrj, RasValidate, init_ras_project
from ras_commander._engine_parity import (
    BASE_SERIES,
    XS_ATTRIBUTES,
    collect_evidence,
    statistical_floor,
)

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
    import sys

    from ras_commander._engine_parity import run_harness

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
