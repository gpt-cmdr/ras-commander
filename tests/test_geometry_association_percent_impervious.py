"""% Impervious geometry association (RASGeometry.PercentImperviousLayer)."""

import importlib.util
import os
import sys
import types
from importlib import import_module
from pathlib import Path

import h5py
import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ras_commander import RasMap
from ras_commander._geometry_association import (
    GEOMETRY_ASSOCIATION_FIELDS,
    build_set_geometry_association_args,
    read_geometry_association,
)

# ras_commander.geom re-exports the GeomMesh class under the module's name.
geom_mesh_module = import_module("ras_commander.geom.GeomMesh")
GeomMesh = geom_mesh_module.GeomMesh

_PI_ATTRS = (
    "Percent Impervious Filename",
    "Percent Impervious Layername",
    "Percent Impervious File Date",
    "Percent Impervious Date Last Modified",
)


def _make_geometry_hdf(path: Path, global_extents=None) -> Path:
    with h5py.File(path, "w") as hdf:
        geometry = hdf.create_group("Geometry")
        if global_extents is not None:
            geometry.attrs["Extents"] = np.asarray(global_extents, dtype=float)
            area = hdf.create_group("Geometry/2D Flow Areas/Cells")
            area.attrs["Extents"] = np.asarray([0.0, 100.0, 0.0, 100.0])
    return path


def _load_worker_module():
    """Import the isolated worker file without running it as a process."""
    path = REPO_ROOT / "ras_commander" / "_property_tables_worker.py"
    spec = importlib.util.spec_from_file_location("_pi_test_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("artifact", encoding="utf-8")
    return path


def _relative(target: str, geometry_hdf: Path) -> bytes:
    return ("." + os.sep + os.path.relpath(target, geometry_hdf.parent)).encode()


def _install_fake_rasmapperlib(monkeypatch, *, persist_impervious=True):
    """Run the worker's own request operations against stub RasMapperLib types.

    The two GeomMesh helpers that launch the isolated worker are replaced by
    direct calls to the worker functions they request, so the tests cover the
    worker code without starting a process or loading HEC-RAS.

    The fake ``RASGeometry.PercentImperviousLayer`` setter writes the four
    attributes native ``WriteParameters()`` writes. With
    ``persist_impervious=False`` it writes nothing, as native does when
    ``WriteParameters()`` swallows an HDF write error.
    """
    calls = {"command": [], "rasgeometry": []}

    class FakeSetGeometryAssociationCommand:
        def __init__(self):
            self.GeometryFilename = None
            self.TerrainFilename = None
            self.NValueFilename = None
            self.InfiltrationFilename = None
            self.SedimentSoilsFilename = None

        def Execute(self, progress):
            calls["command"].append(self.NValueFilename or self.TerrainFilename)
            geometry_hdf = Path(self.GeometryFilename)
            with h5py.File(geometry_hdf, "r+") as hdf:
                attrs = hdf["Geometry"].attrs
                if self.NValueFilename:
                    attrs["Land Cover Filename"] = _relative(self.NValueFilename, geometry_hdf)
                    attrs["Land Cover Layername"] = Path(self.NValueFilename).stem.encode()

    class FakeLandCoverLayer:
        def __init__(self, filename):
            self.filename = filename

    class FakeRASGeometry:
        def __init__(self, filename):
            self._filename = Path(filename)

        @property
        def PercentImperviousLayer(self):
            return None

        @PercentImperviousLayer.setter
        def PercentImperviousLayer(self, layer):
            calls["rasgeometry"].append(layer.filename)
            if not persist_impervious:
                return
            with h5py.File(self._filename, "r+") as hdf:
                attrs = hdf["Geometry"].attrs
                attrs["Percent Impervious Filename"] = _relative(layer.filename, self._filename)
                attrs["Percent Impervious Layername"] = Path(layer.filename).stem.encode()
                attrs["Percent Impervious File Date"] = b"01JAN2026 00:00:00"
                attrs["Percent Impervious Date Last Modified"] = b"01JAN2026 00:00:00"

    scripting = types.ModuleType("RasMapperLib.Scripting")
    scripting.SetGeometryAssociationCommand = FakeSetGeometryAssociationCommand
    rasmapperlib = types.ModuleType("RasMapperLib")
    rasmapperlib.Scripting = scripting
    rasmapperlib.RASGeometry = FakeRASGeometry
    rasmapperlib.LandCoverLayer = FakeLandCoverLayer
    monkeypatch.setitem(sys.modules, "RasMapperLib", rasmapperlib)
    monkeypatch.setitem(sys.modules, "RasMapperLib.Scripting", scripting)

    worker = _load_worker_module()

    def run_command(hdf_path, command_paths, hecras_dir=None):
        worker._set_geometry_association(
            {
                "geometry_hdf_path": str(hdf_path),
                "properties": {k: str(v) for k, v in command_paths.items()},
            }
        )

    def run_layers(hdf_path, resolved_paths, hecras_dir=None):
        field = GEOMETRY_ASSOCIATION_FIELDS
        worker._set_geometry_layers(
            {
                "geometry_hdf_path": str(hdf_path),
                "layers": {
                    field[key]["geometry_property"]: str(path)
                    for key, path in resolved_paths.items()
                },
            }
        )

    monkeypatch.setattr(geom_mesh_module, "_run_geometry_association_command", run_command)
    monkeypatch.setattr(geom_mesh_module, "_set_rasgeometry_associations", run_layers)
    return calls


def test_field_table_maps_percent_impervious_attributes():
    field = GEOMETRY_ASSOCIATION_FIELDS["percent_impervious_hdf_path"]

    assert (
        field["filename_attr"],
        field["layer_attr"],
        field["date_attr"],
        *field["extra_date_attrs"],
    ) == _PI_ATTRS
    # SetGeometryAssociationCommand and RasProcess.exe have no slot for it.
    assert field["command_property"] is None
    assert field["cli_arg"] is None
    assert field["geometry_property"] == "PercentImperviousLayer"


@pytest.mark.synthetic_hdf_layout
def test_read_geometry_association_reports_percent_impervious(tmp_path):
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")
    with h5py.File(geometry_hdf, "r+") as hdf:
        attrs = hdf["Geometry"].attrs
        attrs["Percent Impervious Filename"] = b".\\Land Classification\\LandCover.hdf"
        attrs["Percent Impervious Layername"] = b"LandCover"
        attrs["Percent Impervious File Date"] = b"02JAN2026 03:04:05"
        attrs["Percent Impervious Date Last Modified"] = b"02JAN2026 03:04:06"

    association = read_geometry_association(geometry_hdf)

    assert Path(association["percent_impervious_hdf_path"]) == landcover.resolve()
    assert (
        association["percent_impervious_raw_filename"]
        == ".\\Land Classification\\LandCover.hdf"
    )
    assert association["percent_impervious_layer_name"] == "LandCover"
    assert association["percent_impervious_file_date"] == "02JAN2026 03:04:05"
    assert association["percent_impervious_date_last_modified"] == "02JAN2026 03:04:06"
    assert association["landcover_hdf_path"] is None


def test_rasprocess_args_reject_percent_impervious(tmp_path):
    geometry_hdf = tmp_path / "Model.g01.hdf"
    landcover = tmp_path / "LandCover.hdf"

    with pytest.raises(ValueError, match="percent_impervious_hdf_path"):
        build_set_geometry_association_args(
            geometry_hdf,
            {"percent_impervious_hdf_path": landcover},
        )


@pytest.mark.synthetic_hdf_layout
def test_percent_impervious_only_uses_rasgeometry_setter(monkeypatch, tmp_path):
    calls = _install_fake_rasmapperlib(monkeypatch)
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")

    result = RasMap.set_geometry_association(
        geometry_hdf,
        percent_impervious_hdf_path=landcover,
    )

    assert result == geometry_hdf.resolve()
    assert calls["command"] == []
    assert calls["rasgeometry"] == [str(landcover.resolve())]
    association = RasMap.get_hdf_geometry_association(geometry_hdf)
    assert Path(association["percent_impervious_hdf_path"]) == landcover.resolve()
    assert association["percent_impervious_layer_name"] == "LandCover"


@pytest.mark.synthetic_hdf_layout
def test_same_landcover_for_mannings_and_percent_impervious(monkeypatch, tmp_path):
    calls = _install_fake_rasmapperlib(monkeypatch)
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")

    GeomMesh.set_geometry_association(
        geometry_hdf,
        landcover_hdf_path=landcover,
        percent_impervious_hdf_path=landcover,
    )

    assert len(calls["command"]) == 1
    assert len(calls["rasgeometry"]) == 1
    association = GeomMesh.get_geometry_association(geometry_hdf)
    assert Path(association["landcover_hdf_path"]) == landcover.resolve()
    assert Path(association["percent_impervious_hdf_path"]) == landcover.resolve()


@pytest.mark.synthetic_hdf_layout
def test_landcover_update_must_preserve_percent_impervious(monkeypatch, tmp_path):
    _install_fake_rasmapperlib(monkeypatch)
    impervious = _touch(tmp_path / "Land Classification" / "Impervious.hdf")
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")
    GeomMesh.set_geometry_association(
        geometry_hdf, percent_impervious_hdf_path=impervious
    )

    GeomMesh.set_geometry_association(geometry_hdf, landcover_hdf_path=landcover)

    association = GeomMesh.get_geometry_association(geometry_hdf)
    assert Path(association["percent_impervious_hdf_path"]) == impervious.resolve()
    assert Path(association["landcover_hdf_path"]) == landcover.resolve()


@pytest.mark.synthetic_hdf_layout
def test_unpersisted_percent_impervious_write_raises(monkeypatch, tmp_path):
    _install_fake_rasmapperlib(monkeypatch, persist_impervious=False)
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")

    with pytest.raises(RuntimeError, match="Percent Impervious Filename"):
        GeomMesh.set_geometry_association(
            geometry_hdf,
            percent_impervious_hdf_path=landcover,
        )


@pytest.mark.synthetic_hdf_layout
def test_pathological_extents_reject_before_any_write(monkeypatch, tmp_path):
    calls = _install_fake_rasmapperlib(monkeypatch)
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(
        tmp_path / "Model.g01.hdf", global_extents=[-1e9, 1e9, -1e9, 1e9]
    )

    with pytest.raises(RuntimeError, match="invalid or pathological"):
        GeomMesh.set_geometry_association(
            geometry_hdf,
            landcover_hdf_path=landcover,
            percent_impervious_hdf_path=landcover,
        )

    assert calls == {"command": [], "rasgeometry": []}
    with h5py.File(geometry_hdf, "r") as hdf:
        assert "Land Cover Filename" not in hdf["Geometry"].attrs
        assert "Percent Impervious Filename" not in hdf["Geometry"].attrs


@pytest.mark.synthetic_hdf_layout
def test_containing_extents_allow_percent_impervious(monkeypatch, tmp_path):
    calls = _install_fake_rasmapperlib(monkeypatch)
    landcover = _touch(tmp_path / "Land Classification" / "LandCover.hdf")
    geometry_hdf = _make_geometry_hdf(
        tmp_path / "Model.g01.hdf", global_extents=[-10.0, 110.0, -10.0, 110.0]
    )

    GeomMesh.set_geometry_association(
        geometry_hdf, percent_impervious_hdf_path=landcover
    )

    assert calls["rasgeometry"] == [str(landcover.resolve())]


def test_worker_rejects_unknown_geometry_layer(tmp_path):
    worker = _load_worker_module()

    with pytest.raises(ValueError, match="Unknown geometry layer property"):
        worker._set_geometry_layers(
            {
                "geometry_hdf_path": str(tmp_path / "Model.g01.hdf"),
                "layers": {"TerrainLayer": str(tmp_path / "Terrain.hdf")},
            }
        )


def test_missing_percent_impervious_artifact_is_rejected(monkeypatch, tmp_path):
    _install_fake_rasmapperlib(monkeypatch)
    geometry_hdf = _make_geometry_hdf(tmp_path / "Model.g01.hdf")

    with pytest.raises(FileNotFoundError, match="percent_impervious_hdf_path"):
        GeomMesh.set_geometry_association(
            geometry_hdf,
            percent_impervious_hdf_path=tmp_path / "Missing.hdf",
        )


# ---------------------------------------------------------------------------
# Native HEC-RAS 6.6 end-to-end check on a disposable Muncie copy.
# ---------------------------------------------------------------------------

_IMPERVIOUS_BY_CLASS = {
    "Building": 100.0,
    "Developed, High Intensity": 85.0,
    "Urban": 70.0,
    "Developed, Medium Intensity": 50.0,
    "Medium Density Residential": 40.0,
    "Developed, Low Intensity": 20.0,
    "Developed, Open Space": 5.0,
}


def _hecras_66():
    if sys.platform != "win32":
        pytest.skip("native RasMapperLib association requires Windows")
    from ras_commander.dotnet import clr_bootstrap

    try:
        install = clr_bootstrap.find_hecras_install("6.6")
    except FileNotFoundError:
        pytest.skip("HEC-RAS 6.6 is not installed")
    if not (install / "Ras.exe").exists():
        pytest.skip("HEC-RAS 6.6 Ras.exe is not installed")
    loaded = clr_bootstrap._CLR_INSTALL_ROOT
    if loaded is not None and loaded.name != "6.6":
        pytest.skip(f"this worker's CLR is already bound to HEC-RAS {loaded.name}")
    return install


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.destructive_copy
@pytest.mark.slow
def test_native_percent_impervious_reaches_2d_cells(tmp_path):
    install = _hecras_66()
    import pandas as pd

    from ras_commander import RasExamples, init_ras_project
    from ras_commander._gdal_runtime import capture_gdal_process_environment
    from ras_commander.geom import GeomPreprocessor

    caller_environment = capture_gdal_process_environment()

    try:
        project_dir = RasExamples.extract_project("Muncie", output_path=tmp_path)
    except Exception as exc:  # noqa: BLE001 - download or archive unavailable
        pytest.skip(f"Muncie example unavailable: {exc}")
    geometry_hdf = project_dir / "Muncie.g02.hdf"
    area = "Geometry/2D Flow Areas/2D Interior Area"

    with h5py.File(project_dir / "LandCover" / "LandCover.hdf", "r") as hdf:
        ids = hdf["IDs"][()]
        names = [name.decode() for name in hdf["Names"][()]]
        mannings = hdf["ManningsN"][()]
    table = pd.DataFrame(
        [
            {
                "source_value": int(class_id),
                "class_id": int(class_id),
                # HEC-RAS refuses class names containing "/" at preprocessing.
                "class_name": name.replace("/", "-"),
                "mannings_n": float(n_value),
                "percent_impervious": _IMPERVIOUS_BY_CLASS.get(name, 0.0),
            }
            for class_id, name, n_value in zip(ids, names, mannings)
            if int(class_id) != 0
        ]
    )
    expected_by_id = dict(zip(table["class_id"], table["percent_impervious"]))
    landcover = RasMap.add_landcover_layer(
        project_dir,
        source_path=project_dir / "LandCover" / "LandCover.tif",
        classification_table=table,
        cell_size=5.0,
        output_hdf_path=project_dir / "Land Classification" / "LandCoverPI.hdf",
        layer_name="LandCoverPI",
        hecras_version="6.6",
    )

    RasMap.set_geometry_association(
        geometry_hdf,
        terrain_hdf_path=project_dir / "Terrain" / "Terrain.hdf",
        landcover_hdf_path=landcover,
        hecras_dir=install,
    )
    RasMap.set_geometry_association(
        geometry_hdf,
        percent_impervious_hdf_path=landcover,
        hecras_dir=install,
    )
    # Native land-cover authoring loads RasMapperLib in this process and the
    # association runs in a worker; neither may leave HEC-RAS's GDAL/PROJ
    # configuration behind, or later rasterio EPSG lookups use its proj.db.
    assert capture_gdal_process_environment() == caller_environment
    import rasterio.crs

    assert rasterio.crs.CRS.from_epsg(4326).to_epsg() == 4326

    association = RasMap.get_hdf_geometry_association(geometry_hdf)
    assert Path(association["percent_impervious_hdf_path"]) == landcover.resolve()
    assert Path(association["landcover_hdf_path"]) == landcover.resolve()
    assert association["percent_impervious_layer_name"] == landcover.stem
    for attr in _PI_ATTRS:
        assert association["hdf_attrs"].get(attr)

    project = init_ras_project(project_dir, "6.6")
    result = GeomPreprocessor.run_geometry_preprocessor(
        "03", ras_object=project, max_wait=1200
    )
    assert result.success, result.error

    with h5py.File(geometry_hdf, "r") as hdf:
        family = hdf[f"{area}/Percent Impervious"]
        values = family["Percent Impervious"][()]
        classes = family["Cell Center Classifications"][()]
        stored = family.attrs["Percent Impervious Filename"].decode()
    assert stored.endswith("LandCoverPI.hdf")
    assert values.shape == classes.shape
    expected = np.array([expected_by_id[int(code)] for code in classes])
    np.testing.assert_allclose(values, expected)
    assert values.max() > 0.0

    # The clear removes exactly what the native setter and preprocessor wrote,
    # through the same association key, and keeps the Manning's n link.
    cleared = RasMap.clear_geometry_percent_impervious(geometry_hdf)
    assert "/Geometry" in cleared["before"]
    assert f"/{area}/Percent Impervious" in cleared["before"]
    assert cleared["after"] == {}
    association = RasMap.get_hdf_geometry_association(geometry_hdf)
    assert not association["percent_impervious_hdf_path"]
    assert Path(association["landcover_hdf_path"]) == landcover.resolve()
    with h5py.File(geometry_hdf, "r") as hdf:
        np.testing.assert_array_equal(
            hdf[f"{area}/Percent Impervious/Percent Impervious"][()], values
        )
