"""h5py fallback of ``fast_hdf.packed_meshes`` and the PMTiles export guidance.

Every HDF capability has an h5py path and a native path. ``packed_meshes``
packs the reference polygonizer's rings when the extension is absent, the
h5py backend is selected, or (auto mode) native assembly fails; its buffers
must equal the native ones byte for byte. PMTiles export has no h5py tiler, so
without the extension it raises one error that names both supported routes.

These tests write small HDF meshes in the HEC-RAS 2D layout (no HEC-RAS
needed). Real-project parity is in ``test_fast_hdf_packed_fallback_real.py``.
"""
import h5py
import numpy as np
import pytest
from pyproj import CRS

from ras_commander import fast_hdf
from ras_commander.hdf.HdfMesh import HdfMesh

pytest.importorskip("shapely")

MESH = "Packed Mesh"
OTHER = "Other Mesh"

# Two unit squares sharing face 1, the right one with a bent outer face, and
# two extra points for an open (unclosable) cell.
POINTS = np.array([
    [0, 0], [1, 0], [1, 1], [0, 1],   # 0-3 left square
    [2, 0], [2, 1],                   # 4-5 right square
    [3, 0], [3, 1],                   # 6-7 open chain
], dtype=float)
FACES = [
    (0, 1), (1, 2), (2, 3), (3, 0),   # 0-3 left square (1 is shared)
    (1, 4), (4, 5), (5, 2),           # 4-6 right square
    (4, 6), (6, 7),                   # 7-8 open chain
]
# Face 5 (x = 2) bulges out through (2.25, 0.5).
PERIMETER = {5: [[2.25, 0.5]]}

CLEAN = [[0, 1, 2, 3], [1, 4, 5, 6], [3], []]   # two polygons, boundary-only, zero-face
REJECTED = {
    "no_polygon": [[0, 1, 2, 3], [5, 7, 8]],
    "missing_face_reference": [[0, 1, 2, 3], [0, 1, 99]],
}


def _orientation(face, cell_faces):
    """+1 when the cell lies left of the face's A->B direction, else -1."""
    if face >= len(FACES):
        return 1  # a dangling reference has no direction
    a, b = (POINTS[i] for i in FACES[face])
    ids = sorted({p for f in cell_faces if f < len(FACES) for p in FACES[f]})
    centre = POINTS[ids].mean(axis=0)
    cross = (b[0] - a[0]) * (centre[1] - a[1]) - (b[1] - a[1]) * (centre[0] - a[0])
    return 1 if cross > 0 else -1


def _write_mesh(hdf, name, cells):
    info, values = [], []
    for faces in cells:
        info.append([len(values), len(faces)])
        values.extend([face, _orientation(face, faces)] for face in faces)
    perimeter_info, perimeter_values = [], []
    for face in range(len(FACES)):
        extra = PERIMETER.get(face, [])
        perimeter_info.append([len(perimeter_values), len(extra)])
        perimeter_values.extend(extra)
    base = f"Geometry/2D Flow Areas/{name}"
    hdf.create_dataset(f"{base}/FacePoints Coordinate", data=POINTS)
    hdf.create_dataset(f"{base}/Faces FacePoint Indexes", data=np.asarray(FACES, dtype=np.int32))
    hdf.create_dataset(f"{base}/Faces Perimeter Info", data=np.asarray(perimeter_info, dtype=np.int32))
    hdf.create_dataset(f"{base}/Faces Perimeter Values",
                       data=np.asarray(perimeter_values, dtype=float).reshape(-1, 2))
    hdf.create_dataset(f"{base}/Cells Face and Orientation Info", data=np.asarray(info, dtype=np.int32))
    hdf.create_dataset(f"{base}/Cells Face and Orientation Values",
                       data=np.asarray(values, dtype=np.int32).reshape(-1, 2))


def _write(path, meshes):
    attributes = np.zeros(len(meshes), dtype=[("Name", "S64")])
    attributes["Name"] = [name.encode() for name in meshes]
    with h5py.File(path, "w") as hdf:
        hdf.attrs["Projection"] = CRS.from_epsg(26915).to_wkt()
        hdf.create_dataset("Geometry/2D Flow Areas/Attributes", data=attributes)
        for name, cells in meshes.items():
            _write_mesh(hdf, name, cells)
    return path


@pytest.fixture
def clean_hdf(tmp_path):
    return _write(tmp_path / "clean.g01.hdf", {MESH: CLEAN, OTHER: CLEAN[:1]})


@pytest.fixture
def no_extension(monkeypatch):
    """Behave as if the extension failed to import."""
    monkeypatch.setattr(fast_hdf, "_native_state", (
        None, "The ras-commander-fast-hdf extension is unavailable", ImportError("absent")))


def _assert_identical(actual, expected):
    assert list(actual) == list(expected)
    for name in expected:
        assert set(actual[name]) == {"coordinates", "offsets", "cell_ids"}
        for key in ("coordinates", "offsets", "cell_ids"):
            a, b = np.asarray(actual[name][key]), np.asarray(expected[name][key])
            assert (a.dtype, a.shape) == (b.dtype, b.shape), (name, key)
            assert a.tobytes() == b.tobytes(), (name, key)


def test_h5py_fallback_packs_reference_rings(clean_hdf):
    import shapely
    packed = fast_hdf.packed_meshes(clean_hdf, backend="h5py")
    assert list(packed) == [MESH, OTHER]
    mesh = packed[MESH]
    assert mesh["coordinates"].dtype == np.float64 and mesh["coordinates"].shape[1] == 2
    assert mesh["coordinates"].flags.c_contiguous
    assert mesh["offsets"].dtype == np.int64 and mesh["cell_ids"].dtype == np.int64
    # Boundary-only (one face) and zero-face cells are omitted, IDs not renumbered.
    np.testing.assert_array_equal(mesh["cell_ids"], [0, 1])
    assert mesh["offsets"][0] == 0 and mesh["offsets"][-1] == len(mesh["coordinates"])

    reference = HdfMesh.get_mesh_cell_polygons(clean_hdf, engine="h5py")
    reference = reference[reference.mesh_name == MESH]
    for index, polygon in enumerate(reference.geometry):
        ring = mesh["coordinates"][mesh["offsets"][index]:mesh["offsets"][index + 1]]
        np.testing.assert_array_equal(ring, np.asarray(polygon.exterior.coords))
        assert np.array_equal(ring[0], ring[-1])
        assert not shapely.is_ccw(shapely.linearrings(ring))
    # The bent face keeps its perimeter vertex.
    assert [2.25, 0.5] in mesh["coordinates"].tolist()


def test_fallback_equals_native_byte_for_byte(clean_hdf):
    if not fast_hdf.available():
        pytest.skip("ras-commander-fast-hdf extension unavailable")
    _assert_identical(fast_hdf.packed_meshes(clean_hdf, backend="h5py"),
                      fast_hdf.packed_meshes(clean_hdf, backend="native"))


def test_auto_without_extension_uses_h5py_path(clean_hdf, no_extension):
    assert not fast_hdf.available()
    expected = fast_hdf.packed_meshes(clean_hdf, backend="h5py")
    _assert_identical(fast_hdf.packed_meshes(clean_hdf), expected)
    with pytest.raises(fast_hdf.FastHdfError, match="unavailable"):
        fast_hdf.packed_meshes(clean_hdf, backend="native")


def test_auto_falls_back_after_native_failure(clean_hdf, monkeypatch):
    if not fast_hdf.available():
        pytest.skip("ras-commander-fast-hdf extension unavailable")

    def fail(*args, **kwargs):
        raise RuntimeError("simulated native refusal")

    expected = fast_hdf.packed_meshes(clean_hdf, backend="h5py")
    monkeypatch.setattr(fast_hdf, "_assemble", fail)
    _assert_identical(fast_hdf.packed_meshes(clean_hdf, backend="auto"), expected)
    with pytest.raises(fast_hdf.FastHdfError, match="simulated native refusal"):
        fast_hdf.packed_meshes(clean_hdf, backend="native")


def test_mesh_selection_and_open_file(clean_hdf):
    full = fast_hdf.packed_meshes(clean_hdf, backend="h5py")
    with h5py.File(clean_hdf, "r") as hdf:
        selected = fast_hdf.packed_meshes(hdf, mesh_names=OTHER, backend="h5py")
    _assert_identical(selected, {OTHER: full[OTHER]})
    with pytest.raises(ValueError, match="Unknown mesh areas"):
        fast_hdf.packed_meshes(clean_hdf, mesh_names=["absent"], backend="h5py")


@pytest.mark.parametrize("case", sorted(REJECTED))
def test_rejected_topology_raises_on_both_paths(tmp_path, case):
    path = _write(tmp_path / f"{case}.g01.hdf", {MESH: REJECTED[case], OTHER: CLEAN})
    with pytest.raises(fast_hdf.FastHdfError, match=case):
        fast_hdf.packed_meshes(path, backend="h5py")
    # A problem in an unselected mesh does not block the selected one.
    assert list(fast_hdf.packed_meshes(path, mesh_names=[OTHER], backend="h5py")) == [OTHER]
    if fast_hdf.available():
        with pytest.raises(fast_hdf.FastHdfError):
            fast_hdf.packed_meshes(path, backend="native")


def test_empty_mesh_selection(tmp_path):
    path = _write(tmp_path / "boundary.g01.hdf", {MESH: [[3], []]})
    packed = fast_hdf.packed_meshes(path, backend="h5py")[MESH]
    assert packed["coordinates"].shape == (0, 2) and packed["coordinates"].dtype == np.float64
    np.testing.assert_array_equal(packed["offsets"], np.zeros(1, dtype=np.int64))
    assert packed["offsets"].dtype == np.int64
    assert packed["cell_ids"].shape == (0,) and packed["cell_ids"].dtype == np.int64
    if fast_hdf.available():
        _assert_identical({MESH: packed}, fast_hdf.packed_meshes(path, backend="native"))


# PMTiles: no h5py tiler; the error names both supported routes.

def _assert_guidance(excinfo):
    message = str(excinfo.value)
    assert "ras-commander-fast-hdf" in message
    assert "ras-commander[fast]" in message
    assert "ras2cng pmtiles" in message
    assert "get_mesh_cell_polygons" in message


def _layer():
    return {"cells": {"coordinates": [[0, 0], [0, 1], [1, 1], [0, 0]],
                      "offsets": [0, 4], "cell_ids": [0]}}


@pytest.mark.parametrize("backend", ["auto", "native"])
def test_pmtiles_without_extension_names_both_routes(tmp_path, no_extension, backend):
    output = tmp_path / "out.pmtiles"
    with pytest.raises(fast_hdf.FastHdfError) as excinfo:
        fast_hdf.export_pmtiles(output, _layer(), backend=backend)
    _assert_guidance(excinfo)
    assert "extension is unavailable" in str(excinfo.value)
    assert not output.exists()


def test_pmtiles_with_h5py_backend_names_both_routes(tmp_path):
    with pytest.raises(fast_hdf.FastHdfError) as excinfo:
        fast_hdf.export_pmtiles(tmp_path / "out.pmtiles", _layer(), backend="h5py")
    _assert_guidance(excinfo)
    assert "h5py backend was selected" in str(excinfo.value)


@pytest.mark.parametrize("backend", ["auto", "h5py"])
def test_mesh_pmtiles_fails_before_packing(clean_hdf, tmp_path, monkeypatch, no_extension, backend):
    def unexpected(*args, **kwargs):
        raise AssertionError("meshes must not be packed when no tiler can write them")

    monkeypatch.setattr(fast_hdf, "packed_meshes", unexpected)
    output = tmp_path / "mesh.pmtiles"
    with pytest.raises(fast_hdf.FastHdfError) as excinfo:
        fast_hdf.export_mesh_pmtiles(clean_hdf, output, backend=backend)
    _assert_guidance(excinfo)
    assert not output.exists()
