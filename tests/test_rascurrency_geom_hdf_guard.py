"""Fail-closed guard for RasCurrency.clear_geom_hdf.

Synthetic HDF5 fixtures only; no HEC-RAS installation required. HDF-only group
paths follow docs/reference/hdf-structure.md ("HDF as Primary").
"""

from types import SimpleNamespace

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander.RasCurrency import RasCurrency


def _ras_object(tmp_path):
    return SimpleNamespace(
        project_folder=tmp_path,
        project_name="Demo",
        plan_df=pd.DataFrame([{"plan_number": "01", "geometry_number": "01"}]),
    )


def _write_geom_hdf(path, groups=()):
    """Write a regenerable-only geometry HDF plus the requested extra groups."""
    with h5py.File(path, "w") as hdf:
        hdf.create_dataset(
            "Geometry/2D Flow Areas/Area1/Cells Center Coordinate",
            data=np.zeros((4, 2)),
        )
        hdf.create_dataset("Geometry/Cross Sections/Station Elevation Info", data=[1])
        for group in groups:
            hdf.create_dataset(f"{group}/Data", data=[1.0, 2.0])


HDF_ONLY_GROUPS = (
    "Geometry/Infiltration/Base Overrides",
    "Geometry/Infiltration/Variables",
    "Geometry/Infiltration/Attributes",
    "Geometry/Infiltration/Polygon Info",
    "Geometry/Pipe Networks",
)


@pytest.fixture
def project(tmp_path):
    return _ras_object(tmp_path), tmp_path / "Demo.g01.hdf"


def test_clean_geom_hdf_deletes(project):
    ras_object, geom_hdf = project
    _write_geom_hdf(geom_hdf)

    assert RasCurrency.clear_geom_hdf("01", ras_object) is True
    assert not geom_hdf.exists()


@pytest.mark.parametrize("group", HDF_ONLY_GROUPS)
def test_hdf_only_group_raises_and_file_is_intact(project, group):
    ras_object, geom_hdf = project
    _write_geom_hdf(geom_hdf, groups=[group])
    before = geom_hdf.read_bytes()

    with pytest.raises(ValueError, match="HDF-only") as exc_info:
        RasCurrency.clear_geom_hdf("01", ras_object)

    assert group in str(exc_info.value)
    assert "force=True" in str(exc_info.value)
    assert geom_hdf.exists()
    assert geom_hdf.read_bytes() == before
    assert RasCurrency.get_hdf_only_geometry_groups(geom_hdf) == [group]


def test_constant_matches_documented_groups():
    assert set(RasCurrency.HDF_ONLY_GEOMETRY_GROUPS) == set(HDF_ONLY_GROUPS)


def test_error_lists_every_detected_group(project):
    ras_object, geom_hdf = project
    groups = ["Geometry/Infiltration/Base Overrides", "Geometry/Pipe Networks"]
    _write_geom_hdf(geom_hdf, groups=groups)

    with pytest.raises(ValueError) as exc_info:
        RasCurrency.clear_geom_hdf("01", ras_object)

    for group in groups:
        assert group in str(exc_info.value)
    assert "Geometry/Infiltration/Variables" not in str(exc_info.value)
    assert geom_hdf.exists()


def test_force_true_deletes_hdf_only_geom_hdf(project):
    ras_object, geom_hdf = project
    _write_geom_hdf(geom_hdf, groups=["Geometry/Pipe Networks"])

    assert RasCurrency.clear_geom_hdf("01", ras_object, force=True) is True
    assert not geom_hdf.exists()


def test_unreadable_geom_hdf_fails_closed_unless_forced(project):
    ras_object, geom_hdf = project
    geom_hdf.write_bytes(b"not an hdf5 file")

    with pytest.raises(ValueError, match="could not be inspected"):
        RasCurrency.clear_geom_hdf("01", ras_object)
    assert geom_hdf.exists()

    assert RasCurrency.clear_geom_hdf("01", ras_object, force=True) is True
    assert not geom_hdf.exists()


def test_missing_geom_hdf_is_a_noop(project):
    ras_object, geom_hdf = project

    assert RasCurrency.clear_geom_hdf("01", ras_object) is True
    assert not geom_hdf.exists()
