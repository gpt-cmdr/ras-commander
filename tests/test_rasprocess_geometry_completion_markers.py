"""Geometry completion must honor HEC-RAS failure markers.

Two markers can report a failed ``CompleteGeometry`` run while RasProcess.exe
returns exit code zero and the geometry HDF still holds earlier products:

* ``PROGRESS=-100`` on either output stream.
* ``Complete Geometry=False`` on the ``/Geometry`` group of the geometry HDF.

The HDF fixture uses the native dataset layout for one 2D flow area; no
HEC-RAS executable is launched.
"""

import os
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import RasProcess
from ras_commander._rasprocess_messages import (
    is_native_failure_line,
    native_failure_message,
)


def _write_complete_2d_geometry(path, complete_geometry=None):
    """Write a geometry HDF whose 2D property tables pass product checks."""
    with h5py.File(path, "w") as hdf:
        collection = hdf.create_group("Geometry/2D Flow Areas")
        collection.create_dataset("Attributes", data=[1])
        area = collection.create_group("Area")
        area.create_dataset("Cells Center Coordinate", data=[[0.0, 0.0], [1.0, 1.0]])
        area.create_dataset("Faces FacePoint Indexes", data=[[0, 1]])
        area.create_dataset("Cells Volume Elevation Info", data=[[0, 1], [1, 1]])
        area.create_dataset(
            "Cells Volume Elevation Values", data=[[0.0, 0.0], [1.0, 1.0]]
        )
        area.create_dataset("Faces Area Elevation Info", data=[[0, 1]])
        area.create_dataset(
            "Faces Area Elevation Values", data=[[0.0, 1.0, 1.0, 0.04]]
        )
        if complete_geometry is not None:
            hdf["Geometry"].attrs["Complete Geometry"] = complete_geometry
    return path


def _run_compute_geometry(monkeypatch, tmp_path, geom, stdout="", stderr=""):
    """Run compute_geometry with a stubbed process that updates the HDF."""
    module = __import__("ras_commander.RasProcess", fromlist=["_is_wine_helper_runtime"])
    monkeypatch.setattr(module, "_is_wine_helper_runtime", lambda: False)
    monkeypatch.setattr(
        RasProcess, "find_rasprocess", lambda *_: tmp_path / "RasProcess.exe"
    )

    def run(*args, **kwargs):
        stat = geom.stat()
        os.utime(geom, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(RasProcess, "_run_rasprocess", run)
    return RasProcess.compute_geometry(geom, ras_version="7.0")


# --- PROGRESS=-100 -----------------------------------------------------------


@pytest.mark.parametrize(
    "line", ["PROGRESS=-100", "progress = -100", "PROGRESS=-100.0", "  PROGRESS=-100  "]
)
def test_progress_minus_100_is_native_failure(line):
    assert is_native_failure_line(line.strip())


@pytest.mark.parametrize(
    "line", ["PROGRESS=0", "PROGRESS=100", "PROGRESS=-1000", "PROGRESS=-10", "PROGRESS=-100.5"]
)
def test_other_progress_values_are_not_failures(line):
    assert not is_native_failure_line(line)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_compute_geometry_rejects_progress_minus_100(monkeypatch, tmp_path, stream):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    output = {
        "stdout": "Writing Geometry...\nPROGRESS=0\nCompleted Writing Geometry\n",
        "stderr": "",
    }
    output[stream] = "Writing Geometry...\nPROGRESS=0\nPROGRESS=-100\n" + output[stream]

    result = _run_compute_geometry(monkeypatch, tmp_path, geom, **output)

    assert result["semantic_validation"]["success"] is True
    assert result["success"] is False
    assert result["error"] == "PROGRESS=-100"
    assert native_failure_message(output["stdout"], output["stderr"]) == "PROGRESS=-100"


def test_compute_geometry_accepts_normal_progress(monkeypatch, tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")
    result = _run_compute_geometry(
        monkeypatch,
        tmp_path,
        geom,
        stdout="PROGRESS=0\nPROGRESS=50\nPROGRESS=100\nCompleted Writing Geometry\n",
    )
    assert result["success"] is True
    assert result["error"] is None


# --- Complete Geometry attribute ---------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (np.bool_(True), True),
        (np.bool_(False), False),
        (np.bytes_("True"), True),
        (np.bytes_("False"), False),
        (" true ", True),
        ("FALSE", False),
        (1, True),
        (0, False),
    ],
)
def test_complete_geometry_attribute_decides_success(tmp_path, value, expected):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf", value)

    evidence = RasProcess._geometry_completion_semantics(geom)

    assert evidence["complete_geometry"] is expected
    assert evidence["success"] is expected
    if not expected:
        assert "Complete Geometry=False" in evidence["error"]


@pytest.mark.parametrize("value", ["unknown", 2, np.nan, np.array([True])])
def test_unrecognized_complete_geometry_attribute_fails(tmp_path, value):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf", value)

    evidence = RasProcess._geometry_completion_semantics(geom)

    assert evidence["success"] is False
    assert "Complete Geometry" in evidence["error"]


def test_absent_complete_geometry_attribute_keeps_product_checks(tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf")

    evidence = RasProcess._geometry_completion_semantics(geom)

    assert evidence["complete_geometry"] is None
    assert evidence["success"] is True


def test_true_attribute_does_not_replace_product_checks(tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf", True)
    with h5py.File(geom, "a") as hdf:
        del hdf["Geometry/2D Flow Areas/Area/Faces Area Elevation Values"]

    assert RasProcess._geometry_completion_semantics(geom)["success"] is False


def test_compute_geometry_rejects_complete_geometry_false(monkeypatch, tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf", np.bytes_("False"))

    result = _run_compute_geometry(
        monkeypatch, tmp_path, geom, stdout="Completed Writing Geometry\n"
    )

    assert result["success"] is False
    assert result["semantic_validation"]["complete_geometry"] is False
    assert result["error"] == (
        "Geometry HDF reports Complete Geometry=False after geometry preprocessing"
    )


def test_compute_geometry_accepts_complete_geometry_true(monkeypatch, tmp_path):
    geom = _write_complete_2d_geometry(tmp_path / "model.g01.hdf", np.bytes_("True"))

    result = _run_compute_geometry(
        monkeypatch, tmp_path, geom, stdout="Completed Writing Geometry\n"
    )

    assert result["success"] is True
    assert result["error"] is None
