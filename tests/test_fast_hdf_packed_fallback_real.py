"""Real-project parity of the h5py ``packed_meshes`` path with the native one.

The geometry HDFs of the BaldEagleCrkMulti2D and Muncie example projects come
from ``RasExamples.extract_project`` (downloaded on first use), or from
``RAS_FAST_HDF_FIXTURE_ROOT`` when it holds extracted copies. A missing
extension or example is a skip, never a pass. No HEC-RAS run is needed.
"""
import os
from pathlib import Path

import numpy as np
import pytest

from ras_commander import fast_hdf

pytest.importorskip("shapely")
pytestmark = pytest.mark.skipif(not fast_hdf.available(),
                                reason="ras-commander-fast-hdf extension unavailable")

PROJECTS = {
    "BaldEagleCrkMulti2D": [f"BaldEagleDamBrk.g{n:02}.hdf" for n in (6, 10, 11, 12)],
    "Muncie": ["Muncie.g02.hdf"],
}
CASES = [(project, name) for project, names in PROJECTS.items() for name in names]


@pytest.fixture(scope="module")
def projects(tmp_path_factory):
    root = os.environ.get("RAS_FAST_HDF_FIXTURE_ROOT")
    found = {}
    for project in PROJECTS:
        if root and (Path(root) / project).is_dir():
            found[project] = Path(root) / project
            continue
        try:
            from ras_commander import RasExamples
            found[project] = Path(RasExamples.extract_project(
                project, output_path=tmp_path_factory.mktemp("examples")))
        except Exception as exc:  # download or extraction unavailable
            found[project] = exc
    return found


def _geometry(projects, project, name):
    folder = projects[project]
    if isinstance(folder, Exception):
        pytest.skip(f"Example project {project} unavailable: {folder}")
    path = folder / name
    if not path.is_file():
        pytest.skip(f"Example geometry unavailable: {path}")
    return path


@pytest.mark.parametrize("project,name", CASES, ids=[name for _, name in CASES])
def test_h5py_packed_meshes_equal_native_bytes(projects, project, name, record_property):
    path = _geometry(projects, project, name)
    native = fast_hdf.packed_meshes(path, backend="native", threads=2)
    fallback = fast_hdf.packed_meshes(path, backend="h5py")
    assert native, f"No 2D mesh in {path}"
    assert list(fallback) == list(native)
    cells = 0
    for mesh, expected in native.items():
        for key in ("coordinates", "offsets", "cell_ids"):
            a, b = np.asarray(fallback[mesh][key]), np.asarray(expected[key])
            assert (a.dtype, a.shape) == (b.dtype, b.shape), (mesh, key)
            assert a.tobytes() == b.tobytes(), f"{path} {mesh} {key} differs"
        cells += len(expected["cell_ids"])
    assert cells
    record_property("cells_byte_identical", cells)


def test_h5py_packed_layers_tile_identically(projects, tmp_path):
    """The native tiler writes the same archive from either packing path."""
    pytest.importorskip("pyproj")
    from ras_commander.hdf.HdfBase import HdfBase
    path = _geometry(projects, "Muncie", "Muncie.g02.hdf")
    crs = HdfBase.get_projection(path)
    archives = []
    for backend in ("native", "h5py"):
        layers = fast_hdf.packed_meshes(path, backend=backend)
        output = tmp_path / f"{backend}.pmtiles"
        fast_hdf.export_pmtiles(output, layers, source_crs=crs, min_zoom=12, max_zoom=14,
                                backend="native", threads=1)
        archives.append(output.read_bytes())
    assert len(archives[0]) > 127
    assert archives[0] == archives[1]
