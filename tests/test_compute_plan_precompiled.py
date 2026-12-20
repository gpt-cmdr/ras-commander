"""Native Windows regression for reusing a compiled Muncie unsteady plan."""

import hashlib
import shutil
import sys
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr, RasExamples, RasPlan, RasPreprocess, RasPrj, init_ras_project
from ras_commander.dotnet.clr_bootstrap import find_hecras_install


pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_ras,
    pytest.mark.destructive_copy,
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform != "win32", reason="requires Windows HEC-RAS 7.0.2"),
]


def _content(value):
    """Comparable content; object arrays hold pointers, so use their values."""
    array = np.asarray(value)
    if array.dtype.hasobject:
        return repr(array.tolist()).encode()
    return array.tobytes()


def _datasets(path, group):
    datasets = {}
    with h5py.File(path, "r") as hdf:
        def add(name, node):
            if isinstance(node, h5py.Dataset):
                data = node[()]
                datasets[name] = (node.dtype, node.shape, hashlib.sha256(_content(data)).hexdigest())

        hdf[group].visititems(add)
    assert datasets
    return datasets


LAUNCHER_RECORDS = {
    "Summary/Compute Messages (rtf)", "Summary/Compute Messages (text)", "Summary/Compute Processes",
}


def _summary_attributes(path):
    volatile = {"Run Time Window", "Computation Time Total", "Computation Time DSS", "Project Filename"}
    attributes = {}
    with h5py.File(path, "r") as hdf:
        summary = hdf["Results/Unsteady/Summary"]

        def add(name, node):
            for attr, value in node.attrs.items():
                if attr not in volatile:
                    array = np.asarray(value)
                    attributes[name, attr] = (array.dtype, array.shape, _content(array))

        add("", summary)
        summary.visititems(add)
    return attributes


def test_compiled_muncie_plan_reuses_windows_geometry(tmp_path):
    try:
        install = find_hecras_install("7.0.2")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 7.0.2 is unavailable")
    try:
        source = RasExamples.extract_project("Muncie", output_path=tmp_path / "source")
    except (OSError, ValueError) as exc:
        pytest.skip(f"Public Muncie example unavailable: {exc}")
    if source is None:
        pytest.skip("Public Muncie example unavailable")
    source = Path(source)
    exe = str(install / "Ras.exe")
    normal = tmp_path / "normal"
    shutil.copytree(source, normal)
    native = init_ras_project(normal, exe, ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    baseline = RasCmdr.compute_plan("04", ras_object=native, num_cores=1, force_rerun=True, verify=True)
    assert baseline.success, baseline.failure_reason

    staged = init_ras_project(source, exe, ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    RasPlan.set_num_cores("04", num_cores=1, ras_object=staged)
    prepared = RasPreprocess.preprocess_plan(
        "04", ras_object=staged, fix_line_endings=False, require_pre_solve=True
    )
    assert prepared.success, prepared.error
    plan_hdf = source / "Muncie.p04.tmp.hdf"
    with h5py.File(plan_hdf, "r") as hdf:
        assert "Results" not in hdf, "Expected the pre-solve handoff from HEC-RAS"
    original_hash = hashlib.sha256(plan_hdf.read_bytes()).digest()
    geometry = _datasets(plan_hdf, "Geometry")

    replay = RasCmdr.compute_plan_precompiled("04", tmp_path / "replay", ras_object=staged, num_cores=1)
    assert replay.success, replay.failure_reason
    assert replay.completion_verified is None
    result_path = Path(replay.execution_details["result_hdf"])
    assert hashlib.sha256(plan_hdf.read_bytes()).digest() == original_hash
    assert _datasets(result_path, "Geometry") == geometry
    normal_hdf = normal / "Muncie.p04.hdf"
    assert _datasets(result_path, "Results/Unsteady") == _datasets(normal_hdf, "Results/Unsteady")
    assert _summary_attributes(result_path) == _summary_attributes(normal_hdf)

    # The run file holds flows that HEC-RAS computed in the normal run, so this
    # checks the native post-processor, not a pipeline without the launcher.
    post = RasCmdr._postprocess_precompiled(
        tmp_path / "replay", normal / "Muncie.r04", tmp_path / "post", "04", exe
    )
    post_results, normal_results = _datasets(post["result_hdf"], "Results"), _datasets(normal_hdf, "Results")
    assert normal_results.keys() - post_results.keys() == LAUNCHER_RECORDS
    assert post_results == {
        name: value for name, value in normal_results.items() if name not in LAUNCHER_RECORDS
    }
