"""Warn when a geometry HDF rebuild drops its land-cover association.

HEC-RAS can compile a geometry whose ``.g##.hdf`` was deleted into a new file
without ``Land Cover Filename``/``Land Cover Layername``. These tests use the
public BaldEagleCrkMulti2D example and edit only HDF attributes, so neither
HEC-RAS nor RasMapperLib is required. Removing the attributes reproduces the
file HEC-RAS writes in that case.
"""

import logging
import shutil
from pathlib import Path

import h5py
import pytest

from ras_commander import RasExamples, RasPrj
from ras_commander.ComputeResults import GeometryPreprocessResult, PreprocessResult
from ras_commander.geom import GeomPreprocessor
from ras_commander.hdf import HdfLandCover
from ras_commander.RasPreprocess import RasPreprocess

_GEOMETRY = "BaldEagleDamBrk.g09.hdf"
_PLAN = "03"  # BaldEagleDamBrk.p03 uses g09
_LANDCOVER_ATTRS = (
    "Land Cover Filename",
    "Land Cover Layername",
    "Land Cover File Date",
    "Land Cover Date Last Modified",
)


@pytest.fixture(scope="module")
def example_source(tmp_path_factory):
    try:
        return Path(
            RasExamples.extract_project(
                "BaldEagleCrkMulti2D", output_path=tmp_path_factory.mktemp("example")
            )
        )
    except Exception as exc:
        pytest.skip(f"Official example archive unavailable: {exc}")


@pytest.fixture
def project(example_source, tmp_path):
    """The shared example, with its g09 geometry HDF restored after each test."""
    geometry = example_source / _GEOMETRY
    backup = tmp_path / _GEOMETRY
    shutil.copy2(geometry, backup)
    yield example_source
    shutil.copy2(backup, geometry)


def _write_without_landcover(source: Path, target: Path) -> None:
    """Write the geometry HDF as HEC-RAS rebuilds it: no land-cover link."""
    if source != target:
        shutil.copy2(source, target)
    with h5py.File(target, "r+") as handle:
        for name in _LANDCOVER_ATTRS:
            if name in handle["Geometry"].attrs:
                del handle["Geometry"].attrs[name]


def test_existing_association_retained(project, caplog):
    geometry = project / _GEOMETRY
    before = HdfLandCover.capture_landcover_association(geometry)
    assert before["source"] == "geometry_hdf"
    assert before["landcover_layer"] == "LandCover"
    assert before["landcover_filename"] == r".\Land Classification\LandCover.hdf"

    with caplog.at_level(logging.WARNING):
        record = HdfLandCover.check_landcover_association_retained(before, geometry)
    assert record["retained"] is True
    assert "warning" not in record
    assert "Land-cover association lost" not in caplog.text


def test_rebuild_that_drops_existing_association_warns(project, caplog):
    geometry = project / _GEOMETRY
    before = HdfLandCover.capture_landcover_association(geometry)
    _write_without_landcover(geometry, geometry)

    with caplog.at_level(logging.WARNING):
        record = HdfLandCover.check_landcover_association_retained(before, geometry)
    assert record["retained"] is False
    assert record["observed_landcover_filename"] is None
    assert _GEOMETRY in record["warning"] and "'LandCover'" in record["warning"]
    assert "Land-cover association lost" in caplog.text
    assert _GEOMETRY in caplog.text


def test_deleted_geometry_hdf_uses_rasmap_registration(project, tmp_path, caplog):
    geometry = project / _GEOMETRY
    saved = tmp_path / "saved.g09.hdf"
    shutil.move(geometry, saved)

    before = HdfLandCover.capture_landcover_association(geometry)
    assert before["source"] == "rasmap"
    assert before["geometry_hdf_existed"] is False
    assert before["landcover_layer"] == "LandCover"
    # Soils and infiltration layers are not land-cover (Manning's n) layers.
    assert before["registered_landcover_layers"] == ["LandCover"]

    _write_without_landcover(saved, geometry)
    with caplog.at_level(logging.WARNING):
        record = HdfLandCover.check_landcover_association_retained(before, geometry)
    assert record["retained"] is False
    assert ".rasmap" in record["warning"]
    assert "Land-cover association lost" in caplog.text


def test_nothing_to_protect_returns_none(project):
    geometry = project / _GEOMETRY
    _write_without_landcover(geometry, geometry)
    assert HdfLandCover.capture_landcover_association(geometry) is None
    assert HdfLandCover.check_landcover_association_retained(None, geometry) is None


def _init(folder: Path) -> RasPrj:
    ras = RasPrj()
    ras.initialize(folder, "Ras.exe", suppress_logging=True, load_results_summary=False)
    return ras


def test_preprocess_plan_records_lost_association(project, monkeypatch, caplog):
    ras = _init(project)
    geometry = project / _GEOMETRY

    def rebuild(plan_number, ras_object, *args, **kwargs):
        _write_without_landcover(geometry, geometry)
        return PreprocessResult(success=True, plan_number=plan_number)

    monkeypatch.setattr(RasPreprocess, "_preprocess_plan_lifecycle", staticmethod(rebuild))
    with caplog.at_level(logging.WARNING):
        result = RasPreprocess.preprocess_plan(_PLAN, ras_object=ras)
    assert result.success
    assert result.landcover_association["retained"] is False
    assert "Land-cover association lost" in caplog.text


def test_native_geometry_preprocessor_records_lost_association(project, monkeypatch):
    ras = _init(project)
    geometry = project / _GEOMETRY

    def rebuild(plan_number, **kwargs):
        _write_without_landcover(geometry, geometry)
        return GeometryPreprocessResult(success=True, plan_number=plan_number)

    monkeypatch.setattr(
        GeomPreprocessor, "_run_native_geometry_preprocessor_impl", staticmethod(rebuild)
    )
    result = GeomPreprocessor.run_geometry_preprocessor(_PLAN, ras_object=ras)
    assert result.success
    assert result.landcover_association["retained"] is False
    assert result.landcover_association["geometry_hdf"] == _GEOMETRY
