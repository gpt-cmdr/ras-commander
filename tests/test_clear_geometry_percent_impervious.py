"""Percent-impervious association clearing on a public HEC-RAS example."""

from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_commander import RasExamples, RasMap
from ras_commander._geometry_association import (
    GEOMETRY_ASSOCIATION_FIELDS,
    read_geometry_association,
)

_AREA = "/Geometry/2D Flow Areas/BaldEagleCr"
_LINK_SUFFIXES = ("Filename", "Layername", "File Date", "Date Last Modified")


def _association_attributes(handle, family):
    groups = ("/Geometry", _AREA, f"{_AREA}/{family}")
    return {
        group: {
            f"{family} {suffix}": handle[group].attrs[f"{family} {suffix}"]
            for suffix in _LINK_SUFFIXES
            if f"{family} {suffix}" in handle[group].attrs
        }
        for group in groups
    }


def _roughness_data(handle):
    area = handle[_AREA]
    links = {
        group.name: {
            key: value for key, value in group.attrs.items()
            if key.startswith("Land Cover ") or key == "Manning's n"
        }
        for group in (handle["/Geometry"], area)
    }
    values = {}

    def collect(name, obj):
        if isinstance(obj, h5py.Dataset) and "manning" in name.lower():
            values[name] = obj[()]

    area.visititems(collect)
    return links, values


def test_clear_bald_eagle_percent_impervious_preserves_roughness(tmp_path):
    # The clear is a pure h5py edit, so only the public example archive is
    # required; HEC-RAS and RasMapperLib are not.
    try:
        project = Path(
            RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=tmp_path)
        )
    except Exception as exc:
        pytest.skip(f"Official example archive unavailable: {exc}")
    geometry = project / "BaldEagleDamBrk.g09.hdf"
    landcover = project / "Land Classification" / "LandCover.hdf"
    rasmap = project / "BaldEagleDamBrk.rasmap"
    sidecar_bytes = landcover.read_bytes()
    rasmap_bytes = rasmap.read_bytes()

    with h5py.File(geometry, "r") as handle:
        infiltration = _association_attributes(handle, "Infiltration")
        impervious = _association_attributes(handle, "Percent Impervious")
        roughness_links, roughness_values = _roughness_data(handle)
        per_cell = handle[f"{_AREA}/Percent Impervious/Percent Impervious"][()]
    assert all(infiltration.values())
    assert all(impervious.values())
    assert roughness_links["/Geometry"]["Land Cover Filename"] == (
        impervious["/Geometry"]["Percent Impervious Filename"]
    )
    assert roughness_values

    assert RasMap.clear_geometry_infiltration(geometry) == geometry.resolve()
    with h5py.File(geometry, "r") as handle:
        assert _association_attributes(handle, "Percent Impervious") == impervious

    result = RasMap.clear_geometry_percent_impervious(str(geometry))
    assert result["geometry_hdf"] == geometry.resolve()
    assert result["before"] == {
        group: {
            key: value.decode() if isinstance(value, bytes) else value
            for key, value in attrs.items()
        }
        for group, attrs in impervious.items()
    }
    assert result["after"] == {}

    with h5py.File(geometry, "r") as handle:
        assert not any(_association_attributes(handle, "Infiltration").values())
        assert not any(_association_attributes(handle, "Percent Impervious").values())
        after_links, after_values = _roughness_data(handle)
        assert after_links == roughness_links
        assert after_values.keys() == roughness_values.keys()
        for key, values in roughness_values.items():
            np.testing.assert_array_equal(after_values[key], values)
        np.testing.assert_array_equal(
            handle[f"{_AREA}/Percent Impervious/Percent Impervious"][()], per_cell
        )
    assert landcover.read_bytes() == sidecar_bytes
    assert rasmap.read_bytes() == rasmap_bytes

    cleared = geometry.read_bytes()
    assert RasMap.clear_geometry_percent_impervious(geometry) == {
        "geometry_hdf": geometry.resolve(), "before": {}, "after": {}
    }
    assert geometry.read_bytes() == cleared


def test_clear_percent_impervious_restores_a_nested_only_link_on_failure(
    tmp_path, monkeypatch
):
    geometry = tmp_path / "model.g01.hdf"
    attr = "Percent Impervious Filename"
    with h5py.File(geometry, "w") as handle:
        handle.create_group(f"{_AREA}/Percent Impervious").attrs[attr] = "land-cover.hdf"
    original = geometry.read_bytes()
    delete = h5py.AttributeManager.__delitem__

    def delete_then_fail(attrs, name):
        delete(attrs, name)
        raise OSError("simulated HDF write failure")

    with monkeypatch.context() as patch:
        patch.setattr(h5py.AttributeManager, "__delitem__", delete_then_fail)
        with pytest.raises(OSError, match="simulated HDF write failure"):
            RasMap.clear_geometry_percent_impervious(geometry)
    assert geometry.read_bytes() == original
    assert list(tmp_path.iterdir()) == [geometry]

    result = RasMap.clear_geometry_percent_impervious(geometry)
    assert result["before"] == {
        f"{_AREA}/Percent Impervious": {attr: "land-cover.hdf"}
    }
    assert result["after"] == {}


def test_clear_uses_the_setter_association_key(tmp_path):
    """Set and clear share one GEOMETRY_ASSOCIATION_FIELDS entry."""
    field = GEOMETRY_ASSOCIATION_FIELDS["percent_impervious_hdf_path"]
    geometry = tmp_path / "model.g01.hdf"
    landcover = tmp_path / "LandCover.hdf"
    landcover.write_bytes(b"sidecar")
    with h5py.File(geometry, "w") as handle:
        root = handle.create_group("Geometry")
        root.attrs["Land Cover Filename"] = "LandCover.hdf"
        root.attrs[field["filename_attr"]] = "LandCover.hdf"
        root.attrs[field["layer_attr"]] = "LandCover"
        root.attrs[field["date_attr"]] = "01Jan2026 00:00:00"
        for name in field["extra_date_attrs"]:
            root.attrs[name] = "01Jan2026 00:00:00"
        handle.create_group(f"{_AREA}/Percent Impervious")
    assert read_geometry_association(geometry)["percent_impervious_hdf_path"]

    result = RasMap.clear_geometry_percent_impervious(geometry)

    assert set(result["before"]["/Geometry"]) == {
        field["filename_attr"],
        field["layer_attr"],
        field["date_attr"],
        *field["extra_date_attrs"],
    }
    assert result["after"] == {}
    association = read_geometry_association(geometry)
    assert not association["percent_impervious_hdf_path"]
    assert association["landcover_hdf_path"]
    assert landcover.read_bytes() == b"sidecar"
