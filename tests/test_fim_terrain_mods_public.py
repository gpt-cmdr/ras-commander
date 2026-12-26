"""Public ``RasFim.read_terrain_modifications`` against the private reader.

The public method is a thin wrapper of ``_terrain_mods.read_layers`` with the
project's HEC-RAS version and unit system resolved as
``RasFim.build_effective_terrain`` resolves them. These tests use the synthetic
terrain-modification fixtures of ``test_fim_terrain_mods``.
"""

import json
import logging
import os
from pathlib import Path

import numpy as np
import pytest

h5py = pytest.importorskip("h5py")

import ras_commander  # noqa: E402
from ras_commander.fim import RasFim, _terrain_mods  # noqa: E402
from ras_commander.fim.errors import FimUnsupportedError  # noqa: E402

from test_fim_terrain_mods import (  # noqa: E402
    _circle,
    _control_point_group,
    _ground_line,
    _hdf,
    _polygon,
    _set_attr,
)

RECORD_KEYS = {
    "schema", "terrain_hdf", "method_id", "status", "refusal", "refusal_reason", "hecras_version",
    "hecras_version_basis", "length_units", "length_units_basis", "layers", "warnings",
    "native_preparation",
    "unproven_modifications",
}
GROUND_LINE_FEATURE_KEYS = {
    "elevation_type", "top_width", "left_slope", "right_slope", "max_reach", "points",
    "profile", "system_name", "transition_percent", "elev_pt_tolerance",
}
POLYGON_FEATURE_KEYS = {
    "elevation_type", "elevation", "rings", "generate_boundary", "use_shape_z", "profile",
    "elev_pt_tolerance",
}
ELLIPSE_FEATURE_KEYS = {"elevation_type", "elevation", "center", "radius_x", "radius_y", "rotation"}


def _project(tmp_path, units_line="English Units", version="7.00"):
    """A terrain HDF inside a RAS project folder (prj + geometry file)."""
    (tmp_path / "Terrain").mkdir()
    (tmp_path / "M.prj").write_text(f"Proj Title=M\n{units_line}\n")
    (tmp_path / "M.g01").write_text(f"Geom Title=g\nProgram Version={version}\n")
    return _hdf(tmp_path / "Terrain", "Terrain.hdf")


def _qualified(hdf):
    with h5py.File(hdf, "a") as f:
        mods = f["Modifications"]
        _ground_line(mods, "HighGround", 1)
        _ground_line(mods, "Channels", 2, subtype="Channel", et=b"SetIfLower")
        cp = _polygon(mods, "Pads", 3, gen=1)
        # Outside the ring and within Elev Pt Tolerance: a perimeter point.
        _control_point_group(cp, [[-1.0, 5.0], [10.0, 10.0]], [40.0, np.nan])
        _circle(mods, "Mound", 0, rotation=30.0)


@pytest.mark.parametrize("release,expected", [("6.60", "staged"), ("7.0.1", "staged"),
                                                ("7.0.2", "refused")])
def test_ground_channel_preflight_respects_normalization_release(tmp_path, release, expected):
    from rasterio.crs import CRS

    hdf = _hdf(tmp_path)
    with h5py.File(hdf, "a") as f:
        f.attrs["Projection"] = np.bytes_(CRS.from_epsg(2275).to_wkt())
        layer = _ground_line(f["Modifications"], "Channels", 0, subtype="Channel",
                             et=b"SetIfLower", lines=[[(0, 0), (0, 0), (100, 0)]])
        for name in list(layer):
            values = layer[name][()]
            del layer[name]
            layer.create_dataset(name, data=values, compression="gzip")
    result = RasFim.read_terrain_modifications(hdf, hecras_version=release, length_units="feet")
    assert result["status"] == expected
    if expected == "staged":
        assert result["layers"][0]["features"][0]["points"] == [[0, 0], [100, 0]]
    else:
        assert "repeated vertex" in result["refusal"]


def test_public_api_is_exported():
    assert ras_commander.RasFim is RasFim
    assert callable(RasFim.read_terrain_modifications)
    assert RasFim.TERRAIN_MODIFICATIONS_SCHEMA == "ras-commander-terrain-modifications/1"


@pytest.mark.parametrize("advertises_shape_z", [False, True])
def test_shape_z_preflight_matches_engine_capability(tmp_path, monkeypatch, advertises_shape_z):
    from ras_commander.fim import _engine

    hdf = _hdf(tmp_path)
    with h5py.File(hdf, "a") as file:
        g = _set_attr(_polygon(file["Modifications"], "XYZ", 0), "Use ShapeFile Z Elevations", 1)
        ring = g["Polygon Points"][()]
        del g["Polygon Points"]
        points = g.create_dataset("Polygon Points", data=np.column_stack([ring, [3, 2, 1, 2, 3]]))
        points.attrs["Column"] = [b"X", b"Y", b"Z"]
    polygon = {"shape_z": "single-ring vertex elevations"} if advertises_shape_z else {}
    method = {"method_id": "rasmapper-effective-terrain/2", "modifications": {"supported": {"polygon": polygon}}}
    monkeypatch.setattr(_engine, "find_engine", lambda path: tmp_path / path)
    monkeypatch.setattr(_engine, "engine_method", lambda path: {"effective_terrain": method})
    result = RasFim.read_terrain_modifications(hdf, engine_path="engine.exe")
    if advertises_shape_z:
        assert result["status"] == "staged"
        assert result["layers"][0]["features"][0]["vertex_z"] == [3, 2, 1, 2, 3]
    else:
        assert result["status"] == "refused"
        assert "shapefile Z" in result["refusal"]


@pytest.mark.parametrize("units_line, units, version, expected", [
    ("English Units", "feet", "7.00", "7.0.1"),
    ("English Units", "feet", "7.02", "7.0.1"),
    ("SI Units", "meters", "6.60", "6.6"),
    ("SI Units", "meters", "6.70", "6.6"),
])
def test_matches_the_private_reader_and_documented_shape(tmp_path, monkeypatch, units_line, units,
                                                         version, expected):
    # The Fast-Map 0.18.0 mapping (no advertised table); the 6.7 rule of newer
    # engines is covered by test_engine_table_selects_the_6_7_rule.
    monkeypatch.setattr(RasFim, "_engine_effective_terrain_record", staticmethod(lambda path=None: {}))
    hdf = _project(tmp_path, units_line, version)
    _qualified(hdf)
    record = RasFim.read_terrain_modifications(hdf)
    assert set(record) == RECORD_KEYS
    assert record["schema"] == RasFim.TERRAIN_MODIFICATIONS_SCHEMA
    assert record["method_id"] == "rasmapper-effective-terrain/2"
    assert record["terrain_hdf"] == str(hdf.resolve())
    assert record["status"] == "staged" and record["refusal"] is None
    assert record["warnings"] == []
    assert record["refusal_reason"] is None
    assert record["hecras_version"] == expected
    assert record["hecras_version_basis"] == f"Program Version {version} in {tmp_path.name}"
    assert record["length_units"] == units and record["length_units_basis"] == "project"
    # Identical to what the private reader stages (and the /2 request carries).
    assert record["layers"] == _terrain_mods.read_layers(
        hdf, length_units=units, hecras_version=expected)
    json.dumps(record, allow_nan=False)  # the record is plain JSON

    kinds = {layer["name"]: layer for layer in record["layers"]}
    assert {k: v["kind"] for k, v in kinds.items()} == {
        "HighGround": "ground_line", "Channels": "ground_line", "Pads": "polygon",
        "Mound": "ellipse",
    }
    for layer in record["layers"]:
        assert isinstance(layer["priority"], int)
        keys = {"ground_line": GROUND_LINE_FEATURE_KEYS, "polygon": POLYGON_FEATURE_KEYS,
                "ellipse": ELLIPSE_FEATURE_KEYS}[layer["kind"]]
        for feature in layer["features"]:
            assert keys <= set(feature)
        if layer["kind"] != "ellipse":
            assert layer["length_units"] == units
    assert kinds["Channels"]["subtype"] == "channel"
    assert kinds["Pads"]["control_points"] == [
        {"x": -1.0, "y": 5.0, "elevation": 40.0}, {"x": 10.0, "y": 10.0, "elevation": None},
    ]
    assert kinds["Mound"]["features"][0]["rotation"] == 30.0


def test_arguments_override_project_resolution(tmp_path):
    hdf = _project(tmp_path, "English Units", "7.00")
    _qualified(hdf)
    record = RasFim.read_terrain_modifications(hdf, hecras_version="6.60", length_units="meters")
    assert (record["hecras_version"], record["hecras_version_basis"]) == ("6.6", "argument")
    assert (record["length_units"], record["length_units_basis"]) == ("meters", "argument")
    assert record["layers"] == _terrain_mods.read_layers(
        hdf, length_units="meters", hecras_version="6.6")

    class Project:
        ras_version = "6.6"
        ras_exe_path = None
        prj_file = tmp_path / "SI.prj"

    (tmp_path / "SI.prj").write_text("Proj Title=SI\nSI Units\n")
    record = RasFim.read_terrain_modifications(hdf, ras_object=Project())
    assert record["hecras_version"] == "6.6"
    assert record["hecras_version_basis"] == "ras_object.ras_version 6.6"
    assert record["length_units"] == "meters"


def test_unmodified_and_skipped_terrains_are_none(tmp_path):
    hdf = tmp_path / "plain.hdf"
    with h5py.File(hdf, "w") as f:
        f.create_group("Terrain")
    record = RasFim.read_terrain_modifications(hdf)
    assert record["status"] == "none" and record["layers"] == [] and record["refusal"] is None
    assert _terrain_mods.read_layers(hdf) == []

    hdf = _hdf(tmp_path, "skipped.hdf")
    with h5py.File(hdf, "a") as f:
        old = _ground_line(f["Modifications"], "OldWriter", 0)
        old.attrs["Type"] = np.bytes_("Channel")  # RAS Mapper ignores this layer
    record = RasFim.read_terrain_modifications(hdf)
    assert record["status"] == "none" and record["layers"] == []


@pytest.mark.parametrize("build, reason, version", [
    (lambda m: _ground_line(m, "Bad", 0, et=b"Raise"), "elevation type 'Raise'", "7.0.1"),
    (lambda m: _ground_line(m, "Named66", 0, system=b"s"), "HEC-RAS 6.6", "6.6"),
    (lambda m: _polygon(m, "Sampled", 0, gen=1), "sampled from the terrain", "7.0.1"),
    (lambda m: _set_attr(_polygon(m, "ShapeZ", 0), "Use ShapeFile Z Elevations", 1),
     "shapefile Z", "7.0.1"),
    (lambda m: (_polygon(m, "A", 0), _polygon(m, "B", 0)), "share a Priority", "7.0.1"),
])
def test_refusals_carry_the_private_readers_reason(tmp_path, build, reason, version):
    hdf = _hdf(tmp_path)
    with h5py.File(hdf, "a") as f:
        build(f["Modifications"])
    with pytest.raises(FimUnsupportedError) as private:
        _terrain_mods.read_layers(hdf, hecras_version=version)
    record = RasFim.read_terrain_modifications(hdf, hecras_version=version, length_units="feet")
    assert set(record) == RECORD_KEYS
    assert record["status"] == "refused" and record["layers"] == []
    assert record["refusal"] == str(private.value) and reason in record["refusal"]
    assert record["refusal_reason"] == getattr(private.value, "reason", None)
    assert record["hecras_version"] == version
    with pytest.raises(FimUnsupportedError, match=reason):
        RasFim.read_terrain_modifications(hdf, hecras_version=version, strict=True)


@pytest.mark.parametrize("version", ["6.50", "6.41", "7.10", "5.07"])
def test_unqualified_project_release_is_refused(tmp_path, monkeypatch, version):
    monkeypatch.setattr(RasFim, "_engine_effective_terrain_record", staticmethod(lambda path=None: {}))
    hdf = _project(tmp_path, "English Units", version)
    _qualified(hdf)
    record = RasFim.read_terrain_modifications(hdf)
    assert set(record) == RECORD_KEYS
    assert record["status"] == "refused" and record["layers"] == []
    assert record["refusal_reason"] == _terrain_mods.UNQUALIFIED_HECRAS_VERSION
    assert record["hecras_version"] is None
    assert f"Program Version {version}" in record["refusal"]
    with pytest.raises(FimUnsupportedError) as exc:
        RasFim.read_terrain_modifications(hdf, hecras_version="6.5", strict=True)
    assert exc.value.reason == _terrain_mods.UNQUALIFIED_HECRAS_VERSION


def test_unmodified_terrain_on_an_unqualified_release_is_none(tmp_path):
    """The release gate applies to modified terrains only."""
    hdf = _project(tmp_path, "English Units", "6.50")
    record = RasFim.read_terrain_modifications(hdf)
    assert record["status"] == "none" and record["refusal"] is None and record["layers"] == []
    record = RasFim.read_terrain_modifications(hdf, hecras_version="7.1")
    assert record["status"] == "none"


def test_engine_table_selects_the_6_7_rule(tmp_path, monkeypatch):
    hdf = _project(tmp_path, "English Units", "6.70")
    _qualified(hdf)
    table = {"6.6": "6.6", "6.7": "6.7", "6.7 Beta 4": "6.7", "6.7 Beta 5": "6.7",
             "7.0": "7.0.1", "7.0.0": "7.0.1", "7.0.1": "7.0.1", "7.0.2": "7.0.1"}
    seen = []

    def advertised(path=None):
        seen.append(path)
        return {"hecras_versions": table}

    monkeypatch.setattr(RasFim, "_engine_effective_terrain_record", staticmethod(advertised))
    record = RasFim.read_terrain_modifications(hdf, engine_path="engine.exe")
    assert record["status"] == "staged" and record["hecras_version"] == "6.7"
    assert seen == ["engine.exe"]
    assert RasFim.read_terrain_modifications(hdf, hecras_version="6.7 Beta 4")["hecras_version"] == "6.7"
    assert RasFim.read_terrain_modifications(hdf, hecras_version="7.0.2")["hecras_version"] == "7.0.1"
    # Without a table (Fast-Map 0.18.0) 6.7 takes the 6.6 rule.
    monkeypatch.setattr(RasFim, "_engine_effective_terrain_record", staticmethod(lambda path=None: {}))
    assert RasFim.read_terrain_modifications(hdf)["hecras_version"] == "6.6"


def test_conflicting_project_units_refuse_only_layers_to_stage(tmp_path):
    """A units conflict refuses a terrain with layers; an unmodified one is ``"none"``.

    ``build_effective_terrain`` resolves the project units only for a modified
    terrain, so the reader does not refuse a terrain with nothing to stage.
    """
    (tmp_path / "Terrain").mkdir()
    (tmp_path / "A.prj").write_text("Proj Title=A\nEnglish Units\n")
    (tmp_path / "B.prj").write_text("Proj Title=B\nSI Units\n")
    hdf = _hdf(tmp_path / "Terrain", "Terrain.hdf")
    record = RasFim.read_terrain_modifications(hdf)
    assert record["status"] == "none" and record["refusal"] is None and record["layers"] == []
    assert record["hecras_version"] == "7.0.1"
    assert record["length_units"] is None and record["length_units_basis"] is None

    _qualified(hdf)
    record = RasFim.read_terrain_modifications(hdf)
    assert record["status"] == "refused" and "different units" in record["refusal"]
    assert record["hecras_version"] == "7.0.1" and record["length_units"] is None
    with pytest.raises(FimUnsupportedError, match="different units"):
        RasFim.read_terrain_modifications(hdf, strict=True)


def test_units_basis_reports_the_feet_default(tmp_path):
    """Feet assumed because no project file states units is ``"default"``, not ``"project"``."""
    (tmp_path / "Terrain").mkdir()
    hdf = _hdf(tmp_path / "Terrain", "Terrain.hdf")
    _qualified(hdf)
    record = RasFim.read_terrain_modifications(hdf)
    assert (record["length_units"], record["length_units_basis"]) == ("feet", "default")
    assert _terrain_mods.resolve_length_units(hdf) == ("feet", "default")
    (tmp_path / "M.prj").write_text("Proj Title=M\nEnglish Units\n")
    record = RasFim.read_terrain_modifications(hdf)
    assert (record["length_units"], record["length_units_basis"]) == ("feet", "project")
    assert _terrain_mods.project_length_units(hdf) == "feet"


def test_linked_terrain_uses_its_own_project(tmp_path):
    """A link elsewhere resolves to the HDF before the project folder is searched."""
    (tmp_path / "real").mkdir()
    hdf = _project(tmp_path / "real", "SI Units", "6.60")
    _qualified(hdf)
    elsewhere = tmp_path / "other"
    (elsewhere / "Terrain").mkdir(parents=True)
    (elsewhere / "O.prj").write_text("Proj Title=O\nEnglish Units\n")
    (elsewhere / "O.g01").write_text("Geom Title=g\nProgram Version=7.00\n")
    link = elsewhere / "Terrain" / "Terrain.hdf"
    try:
        os.symlink(hdf, link)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    record = RasFim.read_terrain_modifications(link)
    assert record["terrain_hdf"] == str(hdf.resolve())
    assert (record["hecras_version"], record["length_units"]) == ("6.6", "meters")
    assert record["hecras_version_basis"] == "Program Version 6.60 in real"


def _rasmap(folder, hdf, groups):
    """A rasmap registering ``hdf`` with ``{group name: [layer names]}`` groups."""
    body = "".join(
        f'<Layer Name="{name}" Type="ElevationModificationGroup">'
        + "".join(f'<Layer Name="{layer}" Type="X"/>' for layer in layers) + "</Layer>"
        for name, layers in groups.items())
    rasmap = folder / "M.rasmap"
    rasmap.write_text(
        f'<RASMapper><Terrains><Layer Name="T" Type="TerrainLayer" Filename=".\\Terrain\\{hdf.name}">'
        f"{body}</Layer></Terrains></RASMapper>", encoding="utf-8")
    return rasmap


def test_rasmap_registration_warnings(tmp_path):
    """Layers the rasmap lists but the HDF lacks are a warning; status is unchanged."""
    hdf = _project(tmp_path)
    _qualified(hdf)
    rasmap = _rasmap(tmp_path, hdf, {"Modifications": ["HighGround", "Pads", "Ghost"]})
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap)
    assert record["status"] == "staged" and len(record["layers"]) == 4
    assert [w["code"] for w in record["warnings"]] == ["rasmap_layer_not_in_hdf"]
    assert record["warnings"][0]["layers"] == ["Ghost"]
    assert "build_effective_terrain refuses" in record["warnings"][0]["message"]
    json.dumps(record, allow_nan=False)

    rasmap = _rasmap(tmp_path, hdf, {"Modifications": ["HighGround"]})
    assert RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap)["warnings"] == []

    rasmap = _rasmap(tmp_path, hdf, {"Terrain Mods": ["HighGround"]})
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap)
    assert [w["code"] for w in record["warnings"]] == ["modification_group_misnamed"]
    assert record["status"] == "staged"

    other = tmp_path / "Other.rasmap"
    other.write_text("<RASMapper><Terrains/></RASMapper>", encoding="utf-8")
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=other)
    assert [w["code"] for w in record["warnings"]] == ["rasmap_not_checked"]
    assert "does not register" in record["warnings"][0]["message"]


def test_skipped_layer_without_attributes_is_logged(tmp_path, caplog):
    hdf = _hdf(tmp_path)
    with h5py.File(hdf, "a") as f:
        layer = f["Modifications"].create_group("Empty")
        layer.attrs["Type"] = np.bytes_("Polygon")
        layer.attrs["Priority"] = np.int32(0)
    with caplog.at_level(logging.WARNING, logger="ras_commander.fim._terrain_mods"):
        record = RasFim.read_terrain_modifications(hdf, hecras_version="7.0.1", length_units="feet")
    assert record["status"] == "none"
    assert any("'Empty'" in r.getMessage() and "no Attributes table" in r.getMessage()
               for r in caplog.records)


def test_multi_ring_polygon_refusal_reason_from_the_reader(tmp_path):
    """The real reader's ``multi_ring_polygon`` code reaches ``refusal_reason``."""
    hdf = _hdf(tmp_path)
    with h5py.File(hdf, "a") as f:
        g = _polygon(f["Modifications"], "Pond", 0)
        ring = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
        second = [(12, 2), (14, 2), (14, 4), (12, 4), (12, 2)]
        for name in ("Polygon Info", "Polygon Parts", "Polygon Points"):
            del g[name]
        g.create_dataset("Polygon Info", data=np.array([[0, 10, 0, 2]], np.int32))
        g.create_dataset("Polygon Parts", data=np.array([[0, 5], [5, 5]], np.int32))
        g.create_dataset("Polygon Points", data=np.asarray(ring + second, float))
    record = RasFim.read_terrain_modifications(hdf, hecras_version="7.0.1", length_units="feet")
    assert record["status"] == "refused"
    assert record["refusal_reason"] == "multi_ring_polygon"


def test_invalid_length_units_raise(tmp_path):
    with pytest.raises(ValueError, match="length_units"):
        RasFim.read_terrain_modifications(_hdf(tmp_path), length_units="yards")


def test_refusal_reason_code_is_surfaced(tmp_path, monkeypatch):
    """A reader refusal's ``reason`` code (for example ``multi_ring_polygon``
    from a polygon with more than one ring) is returned as ``refusal_reason``."""
    error = FimUnsupportedError("modification 'Pond' feature 0: multi-ring polygon (2 rings) "
                                "is not qualified [reason: multi_ring_polygon]")
    error.reason = "multi_ring_polygon"

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(_terrain_mods, "read_layers", refuse)
    record = RasFim.read_terrain_modifications(_hdf(tmp_path), hecras_version="7.0.1",
                                               length_units="feet")
    assert record["status"] == "refused"
    assert record["refusal_reason"] == "multi_ring_polygon"
    assert "multi-ring polygon" in record["refusal"]
    with pytest.raises(FimUnsupportedError) as raised:
        RasFim.read_terrain_modifications(_hdf(tmp_path, "b.hdf"), strict=True)
    assert raised.value.reason == "multi_ring_polygon"


# --- forms that need an engine capability, a proven single source or HEC-RAS ---

SUPPORTED = {
    "pier": {"noses": {"releases": ["6.6", "7.0.1"]}},
    "prepared_levee": {"releases": ["6.6", "7.0.1"]},
    "encroachment_polygon": {"rule": "cached"},
    "ground_line": {
        "short_profiles": {"rules": ["6.6", "7.0.1"]},
        "named_system_6_6": {"release": "6.6", "measured_beta_releases": ["6.7 Beta 4", "6.7 Beta 5"]},
    },
}
METHOD = {
    "method_id": "rasmapper-effective-terrain/2", "modifications": {"supported": SUPPORTED, "hecras_version": {}},
    "hecras_versions": {"6.6": "6.6", "6.7": "6.7", "7.0": "7.0.1", "7.0.1": "7.0.1", "7.0.2": "7.0.1"},
}


def _registered(tmp_path, monkeypatch, sources=("only",), cell=4.0, epsg=2275):
    """A registered terrain with real source TIFFs and an engine that advertises every form."""
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    from ras_commander.fim import _engine, _terrain_scope
    from test_fim_terrain_scope_adr_velocity import _terrain

    hdf = _terrain(tmp_path, list(sources), priorities=list(range(len(sources))))
    for name in sources:
        with rasterio.open(
            tmp_path / f"T.{name}.tif", "w", driver="GTiff", width=32, height=32, count=1,
            dtype="float32", crs=f"EPSG:{epsg}", transform=from_origin(0, 128, cell, cell), nodata=-9999,
        ) as dataset:
            dataset.write(np.zeros((32, 32), np.float32), 1)
    with h5py.File(hdf, "a") as file:
        file.require_group("Modifications")
    rasmap = tmp_path / "M.rasmap"
    rasmap.write_text(
        '<RASMapper><Terrains><Layer Name="T" Type="TerrainLayer" Filename=".\\T.hdf">'
        '<Layer Name="Modifications" Type="ElevationModificationGroup" />'
        "</Layer></Terrains></RASMapper>".replace("T.hdf", hdf.name), encoding="utf-8")
    monkeypatch.setattr(_engine, "find_engine", lambda path=None: tmp_path / "engine.exe")
    monkeypatch.setattr(_engine, "engine_method", lambda path: {"effective_terrain": METHOD})
    assert len(_terrain_scope.top_priority_source(hdf, rasmap)["sources"]) == len(sources)
    return hdf, rasmap


def _build_request(monkeypatch, tmp_path, hdf, rasmap, **options):
    """The layers ``build_effective_terrain`` stages, with no engine or HEC-RAS run."""
    from ras_commander.fim import _effective_terrain
    from ras_commander.native import terrain_export_host

    class Staged(Exception):
        pass

    calls = []

    def prepare(*args, **kwargs):
        calls.append((args, kwargs))
        return {"points": [], "triangles": []}

    captured = {}
    read = _terrain_mods.read_layers

    def capture(*args, **kwargs):
        captured["layers"] = read(*args, **kwargs)
        return captured["layers"]

    def stop(*args, **kwargs):
        raise Staged

    with monkeypatch.context() as patch:
        patch.setattr(terrain_export_host, "prepare_modification_tin", prepare)
        patch.setattr(_effective_terrain._terrain_mods, "read_layers", capture)
        patch.setattr(_effective_terrain, "stage", stop)
        with pytest.raises(Staged):
            RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", rasmap_path=rasmap, **options)
    return captured["layers"], calls


def _levee1(hdf):
    with h5py.File(hdf, "a") as file:
        layer = _ground_line(file["Modifications"], "levee", 0)
        layer.attrs["Type"] = np.bytes_("Levee1")
        layer.create_group("Control Cross Sections").create_dataset("Attributes", data=np.array(
            [(0, b"Trapezoidal")] * 2, dtype=[("Mod FID", "<i4"), ("Cross Section Type", "S16")]))


def _encroachment(hdf, *existing):
    from test_fim_terrain_mods import CIRCLE_DTYPE

    results = [hdf.parent / "base.p01.hdf", hdf.parent / "encroached.p02.hdf"]
    for path in results[:len(existing)] if existing else []:
        path.write_bytes(b"results")
    with h5py.File(hdf, "a") as file:
        layer = file["Modifications"].create_group("encroachment")
        layer.attrs["Type"] = np.bytes_("Encroachment Polygon")
        layer.attrs["Priority"] = np.int32(0)
        layer.attrs["BaseResultsSourceFilename"] = np.bytes_(results[0].name)
        layer.attrs["ResultsSourceFilename"] = np.bytes_(results[1].name)
        layer.create_dataset("Attributes", data=np.array([(b"fill", 50.0, b"SetIfHigher")], dtype=CIRCLE_DTYPE))
        layer.create_dataset("Polygon Info", data=np.array([[0, 3, 0, 1]], np.int32))
        layer.create_dataset("Polygon Parts", data=np.array([[0, 3]], np.int32))
        layer.create_dataset("Polygon Points", data=np.array([[0, 0], [9, 0], [0, 9]], float))
        layer.create_dataset("TIN Info", data=np.array([[0, 3, 0, 1]], np.int32))
        layer.create_dataset("TIN Points", data=np.array([[0, 0, 1], [9, 0, 1], [0, 9, 1]], float))
        layer.create_dataset("TIN Triangles", data=np.array([[0, 1, 2]], np.int32))
    return results


def _nosed_pier(hdf):
    from test_fim_terrain_mods import _native_shape

    with h5py.File(hdf, "a") as file:
        _native_shape(file["Modifications"], "Pier", "Piers",
                      [[10, 20, 8, 12, 888, 999, 17, 6, 0, 555, 333, 16, 7, 1, 45]])


UNPROVEN = {"allow_unproven_modifications": True}


@pytest.mark.parametrize("write,form,words,operation", [
    (_levee1, "levee1", "Levee1", "prepare_levee"),
    (_encroachment, "cached_encroachment", "cached TIN", None),
    (lambda hdf: _encroachment(hdf, "base", "encroached"), "result_backed_encroachment",
     "two results files", "prepare_encroachment"),
], ids=["levee1", "cached", "result-backed"])
def test_unproven_forms_are_refused_before_hecras_or_the_engine_runs(
        tmp_path, monkeypatch, write, form, words, operation):
    from ras_commander.fim import _effective_terrain, _engine
    from ras_commander.native import terrain_export_host

    hdf, rasmap = _registered(tmp_path, monkeypatch)
    write(hdf)
    options = {"rasmap_path": rasmap, "hecras_version": "6.6"}
    with monkeypatch.context() as patch:
        for owner, name in ((terrain_export_host, "prepare_modification_tin"), (_engine, "run_engine"),
                            (_effective_terrain, "stage")):
            patch.setattr(owner, name, lambda *a, **k: pytest.fail("must not start"))
        with pytest.raises(FimUnsupportedError) as refused:
            RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", **options)
    assert words in str(refused.value) and "allow_unproven_modifications=True" in str(refused.value)
    assert refused.value.reason == "unproven_modification"
    assert not (tmp_path / "out.tif").exists()
    # The reader gives the same decision and still describes the layer.
    record = RasFim.read_terrain_modifications(hdf, **options)
    assert (record["status"], record["refusal"], record["refusal_reason"], record["layers"]) == (
        "refused", str(refused.value), "unproven_modification", [])
    [item] = record["unproven_modifications"]
    assert item["form"] == form and item["priority"] == 0
    assert (record["native_preparation"] or {}).get("operation") == operation
    with pytest.raises(FimUnsupportedError, match="allow_unproven_modifications"):
        RasFim.read_terrain_modifications(hdf, strict=True, **options)
    allowed = RasFim.read_terrain_modifications(hdf, **options, **UNPROVEN)
    assert allowed["status"] == "staged" and allowed["unproven_modifications"] == [item]
    json.dumps(record, allow_nan=False)
    # The keyword does not widen the scope: these bases and grids stay refused.
    for other in ({"basis": "stored_map"}, {"downsample_factor": 2}):
        with pytest.raises(FimUnsupportedError):
            RasFim.build_effective_terrain(hdf, tmp_path / "out.tif", **options, **other, **UNPROVEN)


@pytest.mark.parametrize("value", ["false", 1, None])
def test_allow_unproven_modifications_requires_a_boolean(tmp_path, value):
    for call in (lambda: RasFim.build_effective_terrain(
                     tmp_path / "missing.hdf", tmp_path / "out.tif", allow_unproven_modifications=value),
                 lambda: RasFim.read_terrain_modifications(
                     tmp_path / "missing.hdf", allow_unproven_modifications=value)):
        with pytest.raises(ValueError, match="must be a Boolean"):
            call()


def test_proven_forms_do_not_need_the_unproven_keyword(tmp_path, monkeypatch):
    hdf, rasmap = _registered(tmp_path, monkeypatch)
    _nosed_pier(hdf)
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="7.0.1")
    assert record["status"] == "staged" and record["unproven_modifications"] == []


def test_levee1_preparation_opens_only_scratch_copies(tmp_path, monkeypatch):
    """HEC-RAS is replaced here: this path was never run against it."""
    import xml.etree.ElementTree as ElementTree

    from ras_commander.fim import _effective_terrain
    from ras_commander.native import terrain_export_host

    hdf, rasmap = _registered(tmp_path, monkeypatch)
    _levee1(hdf)
    (tmp_path / "SP.prj").write_text("PROJCS[]", encoding="utf-8")
    (tmp_path / "M.g01.hdf").write_bytes(b"geometry")
    geometry = str(tmp_path / "M.g01.hdf")
    rasmap.write_text(rasmap.read_text(encoding="utf-8").replace(
        "<RASMapper>", "<RASMapper><Units>US Customary</Units>"
        '<RASProjectionFilename Filename=".\\SP.prj" />'
        f'<Geometries><Layer Name="G" Filename="{geometry}" /></Geometries>'), encoding="utf-8")
    project = [path for path in tmp_path.iterdir() if path.is_file()]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in project}
    requests = []

    class Prepared(Exception):
        pass

    def run_helper(helper, hecras_dir, config, request, stage, timeout, *args, **kwargs):
        scratch = stage.parent
        assert scratch.parent == tmp_path and scratch.name.startswith(".effective-terrain-")
        paths = [Path(request["rasmap_path"]), Path(request["terrain_hdf_path"]), stage]
        root = ElementTree.parse(request["rasmap_path"]).getroot()
        named = [item.get("Filename") for item in root.iter() if item.get("Filename")]
        assert len(named) == 2 and root.find("Geometries") is None
        assert root.findtext("Units") == "US Customary"
        paths += [paths[0].parent / name.replace("\\", "/") for name in named]
        for path in paths:
            assert path.exists() and path.resolve().is_relative_to(scratch.resolve())
        assert (paths[1].parent / "T.only.tif").read_bytes() == before[tmp_path / "T.only.tif"][0]
        # What a loader that writes would do.
        for path in (paths[0], paths[1], paths[1].parent / "T.only.tif", paths[-1]):
            path.write_bytes(b"changed")
        requests.append(request)
        return {"prepared_tin": {"points": [], "triangles": []}}

    def prepared(*args, **kwargs):
        raise Prepared

    monkeypatch.setattr(terrain_export_host, "_resolve_hecras_source", lambda *a: ("6.6", tmp_path, None))
    monkeypatch.setattr(terrain_export_host, "_stage_runtime", lambda stage, *a: (stage, stage, None))
    monkeypatch.setattr(terrain_export_host, "_run_helper", run_helper)
    monkeypatch.setattr(_effective_terrain, "stage", prepared)
    with pytest.raises(Prepared):
        RasFim.build_effective_terrain(
            hdf, tmp_path / "out.tif", rasmap_path=rasmap, hecras_version="6.6", **UNPROVEN)
    assert [request["operation"] for request in requests] == ["prepare_levee"]
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in project} == before
    assert not list(tmp_path.glob(".effective-terrain-*"))


def test_levee1_preflight_reports_the_native_preparation_the_build_runs(tmp_path, monkeypatch):
    hdf, rasmap = _registered(tmp_path, monkeypatch)
    _levee1(hdf)
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="6.6", **UNPROVEN)
    assert (record["status"], record["refusal"]) == ("staged", None)
    assert record["native_preparation"] == {
        "layer": "levee", "operation": "prepare_levee", "hecras_release": "6.6", "results": []}
    built, calls = _build_request(monkeypatch, tmp_path, hdf, rasmap, hecras_version="6.6", **UNPROVEN)
    assert record["layers"] == [{**built[0], "features": []}]
    # No hidden limit is added when the caller sets none.
    (args, kwargs), = calls
    assert args[3:5] == ("6.6", "prepare_levee") and args[6] is None
    assert kwargs == {"ras_object": None}
    json.dumps(record, allow_nan=False)
    # Without the rasmap, the runtime or the release, the build refuses too.
    for options in ({"hecras_version": "6.6"}, {"rasmap_path": rasmap, "hecras_version": "7.0.2"}):
        assert RasFim.read_terrain_modifications(hdf, **options)["status"] == "refused"


def test_result_backed_encroachment_preflight_matches_the_build(tmp_path, monkeypatch):
    hdf, rasmap = _registered(tmp_path, monkeypatch)
    results = _encroachment(hdf, "base", "encroached")
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="7.0.1", **UNPROVEN)
    assert record["status"] == "staged"
    assert record["native_preparation"] == {
        "layer": "encroachment", "operation": "prepare_encroachment", "hecras_release": "7.0.1",
        "results": [str(path.resolve()) for path in results]}
    assert record["layers"] == [{
        "kind": "encroachment_polygon", "name": "encroachment", "priority": 0, "features": []}]
    json.dumps(record, allow_nan=False)


def test_native_preparation_and_noses_need_survey_feet(tmp_path, monkeypatch):
    hdf, rasmap = _registered(tmp_path, monkeypatch, epsg=26915)
    _levee1(hdf)
    record = RasFim.read_terrain_modifications(
        hdf, rasmap_path=rasmap, hecras_version="6.6", length_units="feet")
    assert record["status"] == "refused" and "projected US survey feet" in record["refusal"]
    assert record["native_preparation"] is None and record["layers"] == []


@pytest.mark.parametrize("cell,sources,refusal", [
    (4.0, ("only",), None), (3.0, ("only",), "2-, 4-, or 8-ft"), (4.0, ("a", "b"), "Pier with a nose"),
])
def test_pier_nose_preflight_matches_the_build_scope(tmp_path, monkeypatch, cell, sources, refusal):
    hdf, rasmap = _registered(tmp_path, monkeypatch, sources=sources, cell=cell)
    _nosed_pier(hdf)
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="7.0.1")
    if refusal is None:
        assert record["status"] == "staged"
        built, _ = _build_request(monkeypatch, tmp_path, hdf, rasmap, hecras_version="7.0.1")
        assert record["layers"] == built
    else:
        assert record["status"] == "refused" and refusal in record["refusal"]
        with pytest.raises(FimUnsupportedError, match=refusal):
            RasFim.build_effective_terrain(
                hdf, tmp_path / "out.tif", rasmap_path=rasmap, hecras_version="7.0.1")


@pytest.mark.parametrize("sources,expected", [(("only",), "staged"), (("a", "b"), "refused")])
def test_short_profile_preflight_needs_one_source(tmp_path, monkeypatch, sources, expected):
    hdf, rasmap = _registered(tmp_path, monkeypatch, sources=sources)
    with h5py.File(hdf, "a") as file:
        layer = _ground_line(file["Modifications"], "Road", 0)
        for name, values in (("Profile Info", np.array([[0, 1]], np.int32)),
                             ("Profile Values", np.array([[0, 10]], np.float32))):
            del layer[name]
            layer.create_dataset(name, data=values)
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="7.0.1")
    assert record["status"] == expected, record["refusal"]


def test_project_beta_label_selects_the_measured_named_rule(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ras_commander.fim import _effective_terrain

    hdf, _ = _registered(tmp_path, monkeypatch)

    def named(**project):
        version, _, release, beta = _effective_terrain.resolve_release(
            METHOD, hdf, ras_object=SimpleNamespace(**project))
        options = _effective_terrain.modification_options(
            METHOD, {"sources": ["only"], "tif": "T.tif"}, version=version, release=release,
            named_beta_release=beta)
        return beta, options["can_use_legacy_named_ground"]

    assert named(ras_version="6.7 Beta 5") == ("6.7 Beta 5", True)
    assert named(ras_version="6.7", ras_exe_path=r"C:\HEC\6.7 Beta 4\Ras.exe") == ("6.7 Beta 4", True)
    assert named(ras_version="6.7") == (None, False)
    # The project's version wins over a stray executable folder.
    assert named(ras_version="6.6", ras_exe_path=r"C:\HEC\6.7 Beta 4\Ras.exe") == (None, True)


@pytest.mark.parametrize("build", [_levee1, _encroachment])
def test_scalar_attributes_are_a_refusal(tmp_path, monkeypatch, build):
    hdf, rasmap = _registered(tmp_path, monkeypatch)
    build(hdf)
    with h5py.File(hdf, "a") as file:
        layer = next(iter(file["Modifications"].values()))
        row = layer["Attributes"][0]
        del layer["Attributes"]
        layer.create_dataset("Attributes", data=row)
    record = RasFim.read_terrain_modifications(hdf, rasmap_path=rasmap, hecras_version="6.6")
    assert record["status"] == "refused" and "Attributes layout" in record["refusal"]


def test_cached_encroachment_is_not_published_once_results_appear(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ras_commander.fim import _engine
    from ras_commander.fim.errors import FimEngineError

    hdf, rasmap = _registered(tmp_path, monkeypatch)
    results = _encroachment(hdf)
    monkeypatch.setattr(_engine, "terrain_identity",
                        lambda *a, **k: {"epsg": 2275, "crs_identity": {"kind": "epsg"}})
    appear = True

    def run_engine(args, what, timeout=None):
        out = tmp_path.__class__(args[3])
        out.mkdir()
        (out / "effective_terrain.tif").write_bytes(b"tif")
        (out / "report.json").write_text(json.dumps({"status": "complete"}))
        if appear:
            results[1].write_bytes(b"new")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_engine, "run_engine", run_engine)
    output = tmp_path / "out.tif"
    with pytest.raises(FimEngineError, match="results appeared during the build"):
        RasFim.build_effective_terrain(hdf, output, rasmap_path=rasmap, hecras_version="6.6", **UNPROVEN)
    assert not output.exists()
    results[1].unlink()
    appear = False
    receipt = RasFim.build_effective_terrain(
        hdf, output, rasmap_path=rasmap, hecras_version="6.6", **UNPROVEN)
    assert output.exists()
    assert receipt["unqualified_options"] == ["allow_unproven_modifications:cached_encroachment"]


def test_exhausted_preparation_budget_is_a_timeout(tmp_path, monkeypatch):
    from ras_commander.fim import _effective_terrain
    from ras_commander.fim.errors import FimEngineError
    from ras_commander.native import terrain_export_host

    hdf, rasmap = _registered(tmp_path, monkeypatch)
    _levee1(hdf)
    monkeypatch.setattr(terrain_export_host, "prepare_modification_tin",
                        lambda *a, **k: pytest.fail("must not start"))
    clock = iter(range(0, 1000, 60))
    monkeypatch.setattr(_effective_terrain.time, "perf_counter", lambda: next(clock))
    with pytest.raises(FimEngineError, match="used the whole 30 s timeout"):
        RasFim.build_effective_terrain(
            hdf, tmp_path / "out.tif", rasmap_path=rasmap, hecras_version="6.6", timeout=30, **UNPROVEN)
