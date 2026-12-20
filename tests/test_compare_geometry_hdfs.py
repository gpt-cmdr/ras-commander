"""``HdfBase.compare_geometry_hdfs`` equivalence and first-difference report (#921)."""

import json

import h5py
import numpy as np
import pytest

import ras_commander
from ras_commander import HdfBase
from ras_commander.hdf._geometry_compare import _blocks

pytestmark = pytest.mark.synthetic_hdf_layout

XS = "/Geometry/Cross Sections/Attributes"
ELEVATION = "/Geometry/2D Flow Areas/Area/Cells Minimum Elevation"
XS_TYPE = np.dtype([("River", "S16"), ("Len Left", "<f4"), ("Count", "<i4")])


def _write(path, edit=None, time="18DEC2026 10:00:00"):
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Type"] = np.bytes_("HEC-RAS Geometry")
        geometry = hdf.create_group("Geometry")
        geometry.attrs["Geometry Time"] = np.bytes_(time)
        geometry.attrs["Title"] = "Base"
        geometry.attrs["Extents"] = np.array([0.0, 1.0, np.nan, 2.0])
        sections = np.zeros(3, dtype=XS_TYPE)
        sections["River"] = [b"White", b"White", b"Muncie"]
        sections["Len Left"] = [100.0, np.nan, 300.0]
        hdf[XS] = sections
        elevation = np.arange(1000, dtype="<f4")
        elevation[7] = np.nan
        hdf.create_dataset(ELEVATION, data=elevation, chunks=(64,), compression="gzip")
        hdf["/Geometry/Names"] = np.array(["a", "bé"], dtype=h5py.string_dtype())
        hdf["/Geometry/Scalar"] = 5
        hdf["/Geometry/Empty"] = np.empty((0, 2), dtype="<i4")
        if edit:
            edit(hdf)
    return path


def _replace(path, data, **kwargs):
    def edit(hdf):
        del hdf[path]
        hdf.create_dataset(path, data=data, **kwargs)
    return edit


def _edit(path, index, value):
    def edit(hdf):
        data = hdf[path][()]
        data[index] = value
        hdf[path][...] = data
    return edit


def _edit_field(path, name, index, value):
    def edit(hdf):
        data = hdf[path][()]
        data[name][index] = value
        hdf[path][...] = data
    return edit


@pytest.fixture
def compare(tmp_path):
    def run(edit=None, first_edit=None, time="18DEC2026 10:00:00", **kwargs):
        return HdfBase.compare_geometry_hdfs(
            str(_write(tmp_path / "a.g01.hdf", first_edit)),
            _write(tmp_path / "b.g01.hdf", edit, time=time),
            **kwargs,
        )
    return run


def test_same_content_is_identical(compare):
    result = compare()
    assert result and result.equivalent and result.identical
    assert result.first_difference is None
    assert result.datasets_compared == 5
    assert result.groups_compared == 5
    assert [item["state"] for item in result.ignored] == ["identical"]


def test_geometry_time_is_ignored_and_reported(compare):
    result = compare(time="19DEC2026 11:30:00")
    assert result.equivalent is True
    # Equivalence relied on the ignore list, so the files are not identical.
    assert result.identical is False
    assert result.ignored == [{
        "path": "/Geometry", "attribute": "Geometry Time", "state": "different",
        "first": "18DEC2026 10:00:00", "second": "19DEC2026 11:30:00",
    }]


def test_ignore_list_is_configurable(compare):
    strict = compare(time="19DEC2026 11:30:00", ignore_attributes=())
    assert not strict
    assert strict.first_difference.kind == "attribute_value"
    assert strict.first_difference.attribute == "Geometry Time"

    def stamp(hdf):
        hdf["Geometry/2D Flow Areas/Area"].attrs["Property Tables Last Computed"] = "x"

    assert compare(stamp).first_difference.kind == "missing_attribute"
    result = compare(stamp, ignore_attributes=["Geometry Time", "Property Tables Last Computed"])
    assert result.equivalent and not result.identical
    assert {item["state"] for item in result.ignored} == {"identical", "only_second"}


def _delete(path):
    def edit(hdf):
        del hdf[path]
    return edit


def _attribute(name, value):
    def edit(hdf):
        hdf["Geometry"].attrs[name] = value
    return edit


@pytest.mark.parametrize(
    ("edit", "kind", "path"),
    [
        (_delete("/Geometry/Names"), "missing_object", "/Geometry/Names"),
        (lambda hdf: hdf.create_group("Geometry/Extra"), "missing_object", "/Geometry/Extra"),
        (_replace("/Geometry/Scalar", np.int64([5, 5])), "shape", "/Geometry/Scalar"),
        (_replace("/Geometry/Scalar", 5.0), "dtype", "/Geometry/Scalar"),
        (_replace("/Geometry/Empty", np.empty((0, 3), "<i4")), "shape", "/Geometry/Empty"),
        (_replace("/Geometry/Names", np.array([b"a", b"b"])), "dtype", "/Geometry/Names"),
        (
            _replace("/Geometry/Names", np.array(["a", "b"], dtype=h5py.string_dtype("ascii"))),
            "dtype", "/Geometry/Names",
        ),
        (_attribute("Title", "Other"), "attribute_value", "/Geometry"),
        (_attribute("Title", np.bytes_("Base")), "attribute_dtype", "/Geometry"),
        (_attribute("Extents", np.zeros(3)), "attribute_shape", "/Geometry"),
    ],
)
def test_structural_differences(compare, edit, kind, path):
    result = compare(edit)
    assert result.equivalent is False and not result.identical
    assert (result.first_difference.kind, result.first_difference.path) == (kind, path)
    json.dumps(result.to_dict())


def test_fixed_string_attributes_report_text_before_length(compare):
    def file_type(value):
        def edit(hdf):
            hdf.attrs["File Type"] = value
        return edit

    difference = compare(file_type(np.bytes_("HEC-RAS Results"))).first_difference
    assert (difference.kind, difference.first, difference.second) == (
        "attribute_value", "HEC-RAS Geometry", "HEC-RAS Results",
    )
    padded = np.array(b"HEC-RAS Geometry", dtype="S20")
    assert compare(file_type(padded)).first_difference.kind == "attribute_dtype"


def test_group_and_dataset_with_the_same_name_differ(compare):
    def edit(hdf):
        del hdf["Geometry/Scalar"]
        hdf.create_group("Geometry/Scalar")

    difference = compare(edit).first_difference
    assert (difference.kind, difference.first, difference.second) == (
        "object_type", "dataset", "group",
    )


def test_missing_object_names_the_side_that_lacks_it(compare):
    difference = compare(first_edit=_delete("/Geometry/Names")).first_difference
    assert (difference.first, difference.second) == ("<absent>", "dataset")


def test_value_difference_reports_first_index_field_and_values(compare):
    difference = compare(_edit_field(XS, "Len Left", 2, 301.0)).first_difference
    assert (difference.kind, difference.path, difference.field, difference.index) == (
        "value", XS, "Len Left", (2,),
    )
    assert (difference.first, difference.second) == (300.0, 301.0)
    assert str(difference) == f"value: {XS} field 'Len Left' index [2]: 300.0 != 301.0"

    difference = compare(_edit_field(XS, "River", 1, b"Black")).first_difference
    assert (difference.field, difference.first, difference.second) == ("River", "White", "Black")

    names = np.array(["a", "be"], dtype=object)
    difference = compare(_replace("/Geometry/Names", names, dtype=h5py.string_dtype())).first_difference
    assert (difference.index, difference.first, difference.second) == ((1,), "bé", "be")

    difference = compare(_replace("/Geometry/Scalar", 6)).first_difference
    assert (difference.index, difference.first, difference.second) == (None, 5, 6)


@pytest.mark.parametrize("block_bytes", [1, 100, 1000, 16777216])
def test_blocked_reads_find_the_same_first_difference(compare, block_bytes):
    def edit(hdf):
        _edit(ELEVATION, 901, -1.0)(hdf)
        _edit(ELEVATION, 733, -1.0)(hdf)

    assert compare(block_bytes=block_bytes).identical
    difference = compare(edit, block_bytes=block_bytes).first_difference
    assert (difference.index, difference.first) == ((733,), 733.0)


def test_nan_equals_only_nan_and_signed_zeros_are_equal(compare):
    assert compare(_edit(ELEVATION, 0, -0.0)).identical
    for tolerance in (None, 1e9):
        difference = compare(_edit(ELEVATION, 7, 7.0), tolerance=tolerance).first_difference
        assert (difference.index, difference.first, difference.second) == ((7,), "nan", 7.0)


def test_tolerance_applies_to_floats_only_and_is_reported(compare):
    edit = _edit(ELEVATION, 10, 10.25)
    assert not compare(edit)
    assert not compare(edit, tolerance=0.1)
    for tolerance in (0.25, {"Cells Minimum Elevation": 0.5}, {ELEVATION: 0.5}, {"*": 0.5}):
        result = compare(edit, tolerance=tolerance)
        assert result.equivalent and not result.identical
        assert [(item["path"], item["max_abs_diff"]) for item in result.within_tolerance] == [
            (ELEVATION, 0.25)
        ]
    assert not compare(edit, tolerance={"Other": 1.0})
    assert not compare(_replace("/Geometry/Scalar", 6), tolerance=10.0)
    assert not compare(_attribute("Extents", np.array([0.0, 1.1, np.nan, 2.0])), tolerance=10.0)
    assert compare(_edit_field(XS, "Len Left", 0, 100.5), tolerance=1.0).equivalent
    assert not compare(_edit_field(XS, "Count", 0, 1), tolerance=10.0)


def test_storage_layout_and_byte_order_are_not_differences(compare):
    data = np.arange(1000, dtype=">f4")
    data[7] = np.nan
    assert compare(_replace(ELEVATION, data)).identical


def test_links_and_cycles(compare):
    def links(target):
        def edit(hdf):
            hdf["Geometry/Soft"] = h5py.SoftLink(target)
            hdf["Geometry/Loop"] = hdf["Geometry"]
        return edit

    assert compare(links("/Geometry/Names"), links("/Geometry/Names")).identical
    difference = compare(links("/Geometry/Scalar"), links("/Geometry/Names")).first_difference
    assert (difference.kind, difference.path) == ("link", "/Geometry/Soft")

    def external(hdf):
        hdf["Geometry/Outside"] = h5py.ExternalLink("other.hdf", "/x")

    result = compare(external, external)
    assert result.equivalent and not result.identical
    assert result.external_links == ["/Geometry/Outside"]


def test_object_references_compare_by_target(compare):
    def reference(target):
        def edit(hdf):
            hdf["Geometry"].attrs["Ref"] = hdf[target].ref
        return edit

    assert compare(reference("Geometry/Names"), reference("Geometry/Names")).identical
    assert compare(reference("Geometry/Names"), reference("Geometry/Scalar")).first_difference.attribute == "Ref"


def test_invalid_inputs(compare, tmp_path):
    with pytest.raises(TypeError, match="not one string"):
        compare(ignore_attributes="Geometry Time")
    for tolerance in (-1.0, float("nan"), {"*": -1.0}):
        with pytest.raises(ValueError, match="tolerance"):
            compare(tolerance=tolerance)
    with pytest.raises(ValueError, match="block_bytes"):
        compare(block_bytes=0)
    good, empty = _write(tmp_path / "good.hdf"), tmp_path / "empty.hdf"
    with pytest.raises(FileNotFoundError):
        HdfBase.compare_geometry_hdfs(good, tmp_path / "missing.hdf")
    h5py.File(empty, "w").close()
    # Two files without geometry must not pass as equivalent geometries.
    with pytest.raises(ValueError, match="no Geometry group"):
        HdfBase.compare_geometry_hdfs(empty, empty)


@pytest.mark.parametrize(
    ("shape", "chunks", "limit"),
    [((10, 7), None, 40), ((3, 4, 5), None, 8), ((100,), (8,), 80), ((), None, 1), ((0, 4), None, 8)],
)
def test_blocks_cover_each_element_once(shape, chunks, limit):
    seen = np.zeros(shape, dtype=int)
    for selection in _blocks(shape, 4, chunks, limit):
        seen[selection] += 1
        assert np.asarray(seen[selection]).size * 4 <= max(limit, 4)
    assert (seen == 1).all()


def test_public_exports():
    for name in ("GeometryHdfComparison", "GeometryHdfDifference"):
        assert name in ras_commander.__all__ and name in ras_commander.hdf.__all__
        assert getattr(ras_commander, name) is getattr(ras_commander.hdf, name)
