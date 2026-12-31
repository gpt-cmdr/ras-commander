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


# --- .rasmap resolution and layer classification regressions -----------------

_LANDCOVER_LAYER = (
    '<Layer Name="{name}" Type="LandCoverLayer" Filename="{filename}" '
    'SelectedParameterForSurfaceFillLabel="{parameter}" />'
)


def _write_rasmap(path: Path, name: str, filename: str, parameter: str) -> None:
    layer = _LANDCOVER_LAYER.format(name=name, filename=filename, parameter=parameter)
    path.write_text(
        f"<RASMapper><Version>2.0.0</Version><MapLayers>{layer}</MapLayers></RASMapper>",
        encoding="utf-8",
    )


def test_dotted_project_name_keeps_its_own_rasmap(tmp_path):
    """Only the ``.g##.hdf`` suffix is removed to find ``<project>.rasmap``."""
    from ras_commander._landcover_association_guard import capture_landcover_association

    _write_rasmap(tmp_path / "Muncie.Creek.rasmap", "MuncieLC", r".\LC\Muncie.hdf", "ManningsN")
    # A neighbouring project whose name is a prefix of the dotted one.
    _write_rasmap(tmp_path / "Muncie.rasmap", "WrongLC", r".\LC\Wrong.hdf", "ManningsN")

    before = capture_landcover_association(tmp_path / "Muncie.Creek.g01.hdf")
    assert before["source"] == "rasmap"
    assert before["landcover_layer"] == "MuncieLC"


def test_unrelated_rasmap_is_never_used(tmp_path):
    from ras_commander._landcover_association_guard import capture_landcover_association

    _write_rasmap(tmp_path / "A.rasmap", "OtherProject", r".\LC\A.hdf", "ManningsN")
    assert capture_landcover_association(tmp_path / "B.v2.g01.hdf") is None
    # A name that is not a geometry HDF never selects a .rasmap either.
    assert capture_landcover_association(tmp_path / "B.hdf") is None


def test_rasmap_lookup_is_case_insensitive_on_the_stem(tmp_path):
    from ras_commander._landcover_association_guard import capture_landcover_association

    _write_rasmap(tmp_path / "MODEL.rasmap", "LC", r".\LC\m.hdf", "ManningsN")
    assert capture_landcover_association(tmp_path / "Model.g03.hdf")["landcover_layer"] == "LC"


def test_explicit_rasmap_path_is_honoured(tmp_path):
    from ras_commander._landcover_association_guard import capture_landcover_association

    other = tmp_path / "elsewhere.rasmap"
    _write_rasmap(other, "Chosen", r".\LC\c.hdf", "ManningsN")
    before = capture_landcover_association(tmp_path / "Any.g01.hdf", other)
    assert before["landcover_layer"] == "Chosen"


def test_custom_filename_landcover_layer_is_identified_by_parameter(tmp_path):
    """A land-cover layer with a custom filename carries its parameter in an attribute."""
    from ras_commander._geometry_association import list_registered_rasmap_layers

    _write_rasmap(tmp_path / "P.rasmap", "Roughness", r".\Layers\Surface.hdf", "ManningsN")
    records = list_registered_rasmap_layers(tmp_path, tmp_path / "P.rasmap")
    assert [(r["name"], r["layer_kind"]) for r in records] == [("Roughness", "landcover")]


def test_selected_parameter_child_element_and_filename_precedence(tmp_path):
    from ras_commander._geometry_association import list_registered_rasmap_layers

    (tmp_path / "P.rasmap").write_text(
        "<RASMapper><MapLayers>"
        '<Layer Name="Child" Type="LandCoverLayer" Filename="./Layers/One.hdf">'
        "<SelectedParameterForSurfaceFillLabel>Percent Impervious"
        "</SelectedParameterForSurfaceFillLabel></Layer>"
        # Infiltration/soils filename checks win over the parameter label.
        '<Layer Name="Infil" Type="LandCoverLayer" Filename="./Infiltration/Infil.hdf" '
        'SelectedParameterForSurfaceFillLabel="ManningsN" />'
        '<Layer Name="Soil" Type="LandCoverLayer" Filename="./Soils/gSSURGO.hdf" '
        'SelectedParameterForSurfaceFillLabel="ManningsN" />'
        "</MapLayers></RASMapper>",
        encoding="utf-8",
    )
    kinds = {r["name"]: r["layer_kind"] for r in list_registered_rasmap_layers(tmp_path, tmp_path / "P.rasmap")}
    assert kinds == {"Child": "landcover", "Infil": "infiltration", "Soil": "soils"}


def test_plan_capture_passes_the_project_rasmap(project, tmp_path):
    """compute_plan / preprocess_plan / run_geometry_preprocessor use the ras object's .rasmap."""
    from ras_commander._landcover_association_guard import capture_for_plan, project_rasmap_path

    ras = _init(project)
    rasmap = project_rasmap_path(ras)
    assert rasmap is not None and rasmap.name == f"{ras.project_name}.rasmap"

    geometry = project / _GEOMETRY
    saved = tmp_path / "saved.g09.hdf"
    shutil.move(geometry, saved)
    # An unrelated .rasmap beside the project must not influence the result.
    _write_rasmap(project / "AAA_unrelated.rasmap", "Unrelated", r".\LC\x.hdf", "ManningsN")
    try:
        before = capture_for_plan(_PLAN, ras)
        assert before["source"] == "rasmap"
        assert before["landcover_layer"] == "LandCover"
    finally:
        (project / "AAA_unrelated.rasmap").unlink()
        shutil.move(saved, geometry)


# --- native-session release and warn-only behaviour --------------------------

def _write_vlen_geometry_hdf(path: Path, layer: str = "VlenLayer") -> None:
    """A geometry HDF whose layer name is a variable-length string attribute."""
    with h5py.File(path, "w") as handle:
        geometry = handle.create_group("Geometry")
        geometry.attrs["Land Cover Filename"] = r".\Land Classification\LandCover.hdf"
        geometry.attrs.create(
            "Land Cover Layername", layer, dtype=h5py.string_dtype(encoding="utf-8")
        )


def test_required_native_mode_variable_length_layer_name_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", "required")
    geometry = tmp_path / "Vlen.g01.hdf"
    _write_vlen_geometry_hdf(geometry)

    before = HdfLandCover.capture_landcover_association(geometry)
    assert before["source"] == "geometry_hdf"
    assert before["landcover_layer"] == "VlenLayer"
    record = HdfLandCover.check_landcover_association_retained(before, geometry)
    assert record["retained"] is True


def test_native_refusal_degrades_to_none_instead_of_raising(tmp_path, monkeypatch):
    from ras_commander import fast_hdf

    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", "required")
    geometry = tmp_path / "Refuse.g01.hdf"
    _write_vlen_geometry_hdf(geometry)

    def refuse(*args, **kwargs):
        raise fast_hdf.FastHdfError("native refused")

    monkeypatch.setattr(fast_hdf, "read_attr", refuse)
    assert HdfLandCover.capture_landcover_association(geometry) is None
    assert HdfLandCover.check_landcover_association_retained({"geometry_hdf": "x"}, geometry) is None


def test_geometry_hdf_is_released_after_capture_and_check(project, monkeypatch):
    """HEC-RAS may rewrite the file next: no handle or native session may remain."""
    from ras_commander import fast_hdf

    released = []
    real_release = fast_hdf.release_native_sessions
    monkeypatch.setattr(
        fast_hdf, "release_native_sessions",
        lambda *paths: (released.append(paths), real_release(*paths))[1],
    )
    geometry = project / _GEOMETRY
    before = HdfLandCover.capture_landcover_association(geometry)
    record = HdfLandCover.check_landcover_association_retained(before, geometry)
    assert record["retained"] is True
    assert len(released) == 2 and all(Path(p[0]) == geometry for p in released)

    # The file can be reopened for write and replaced (Windows refuses if mapped).
    with h5py.File(geometry, "r+"):
        pass
    replacement = geometry.with_name(geometry.name + ".new")
    shutil.copy2(geometry, replacement)
    replacement.replace(geometry)
    with h5py.File(geometry, "r+") as handle:
        assert "Land Cover Filename" in handle["Geometry"].attrs
