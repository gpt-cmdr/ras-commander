"""Integration test for native ``RasProcess.compute_geometry()``.

Verifies the real RasProcess.exe path that ``force_geompre`` relies on without
selectively deleting solver-owned geometry-HDF datasets.

Opt-in (marked ``integration``) because it needs an installed HEC-RAS: RasProcess.exe
plus a real 2D land-cover project. Skips cleanly when either is unavailable.

Guards the empirical findings behind compute_geometry:
  - CompleteGeometry is the working verb (ComputePropertyTables is a stub on 7.0)
  - the CLI key is GeomFilename (GeometryFilename is rejected)
so a regression in the argument form is caught rather than silently ignored.
"""

from pathlib import Path
import sys

import pytest

from ras_commander import RasPrj, init_ras_project
from ras_commander.RasExamples import RasExamples
from ras_commander.RasProcess import RasProcess
from ras_commander.geom import GeomPipeNetwork
h5py = pytest.importorskip("h5py")
import numpy as np

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_ras,
    pytest.mark.destructive_copy,
]

PROJECT = "BaldEagleCrkMulti2D"
CELLS_CENTER_N = "Cells Center Manning's n"


@pytest.fixture(scope="module")
def geom_hdf(tmp_path_factory):
    """Extract the 2D land-cover project and return its first geometry HDF."""
    if RasProcess.find_rasprocess() is None:
        pytest.skip("RasProcess.exe not found (HEC-RAS not installed)")

    output_path = tmp_path_factory.mktemp("ras_examples")
    try:
        project = Path(
            RasExamples.extract_project(
                PROJECT, output_path=output_path, suffix="cgp_integration"
            )
        )
    except Exception as exc:
        pytest.skip(f"{PROJECT} example project unavailable: {exc}")

    geoms = sorted(project.glob("*.g??.hdf"))
    if not geoms:
        pytest.skip(f"{PROJECT} extracted without a geometry HDF")
    return geoms[0]


def _per_cell_n(hdf_path):
    """Return {mesh_dataset_path: (n_cells, min, max)} for every per-cell n table."""
    found = {}
    with h5py.File(hdf_path, "r") as f:
        def visit(name, obj):
            if isinstance(obj, h5py.Dataset) and name.endswith(CELLS_CENTER_N):
                found[name] = (obj.shape[0], float(np.min(obj[:])), float(np.max(obj[:])))

        f.visititems(visit)
    return found


def _land_cover_filename(hdf_path):
    with h5py.File(hdf_path, "r") as f:
        if "Geometry" not in f:
            return None
        return f["Geometry"].attrs.get("Land Cover Filename")


def test_compute_geometry_preserves_per_cell_n_and_land_cover_association(geom_hdf):
    """Native complete-geometry processing preserves required model content."""
    RasProcess.compute_geometry(geom_hdf)
    seeded = _per_cell_n(geom_hdf)
    assert seeded, "expected per-cell Manning's n after native geometry processing"
    lc_before = _land_cover_filename(geom_hdf)
    assert lc_before is not None, "land cover association missing before rerun"

    result = RasProcess.compute_geometry(geom_hdf)
    assert result["return_code"] == 0
    assert not (result["stderr"] or "").strip().startswith("Error:"), (
        f"CompleteGeometry reported an argument error: {result['stderr']!r}"
    )

    recomputed = _per_cell_n(geom_hdf)
    assert recomputed, "compute_geometry removed per-cell n"
    assert set(recomputed) == set(seeded), "recomputed mesh set differs from the seeded set"
    for name, (cells, lo, hi) in recomputed.items():
        assert (cells, lo, hi) == seeded[name], (
            f"recomputed per-cell n for {name} differs from seeded values"
        )
    assert _land_cover_filename(geom_hdf) == lc_before, (
        "land cover association changed across native geometry processing"
    )


def test_compute_geometry_missing_hdf_raises():
    """A missing geometry HDF is a caller error, not a silent no-op."""
    with pytest.raises(FileNotFoundError):
        RasProcess.compute_geometry("does_not_exist.g01.hdf")


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows HEC-RAS 7.0.2")
def test_compute_geometry_reports_davis_pipe_writer_failure(tmp_path):
    """Reject a writer failure even when valid 2D tables remain on disk."""
    version = "7.0.2"
    if RasProcess.find_rasprocess(version) is None:
        pytest.skip(f"HEC-RAS {version} is unavailable")
    try:
        project = RasExamples.extract_project("Davis", output_path=tmp_path)
    except (FileNotFoundError, ValueError) as exc:
        pytest.skip(f"Public Davis example unavailable: {exc}")
    if project is None:
        pytest.skip("Public Davis example unavailable")

    ras = init_ras_project(project, version, ras_object=RasPrj(), load_results_summary=False)
    geom = Path(ras.geom_df.loc[ras.geom_df["geom_number"] == "02", "hdf_path"].item())
    valid = RasProcess.compute_geometry(geom, ras_object=ras, timeout=120)
    assert valid["success"], (valid["stdout"], valid["stderr"])

    # Seed the rejected shape in the disposable fixture. The pipe API updates
    # dimensions and invalidates compiled pipe tables while preserving 2D tables.
    with h5py.File(geom, "r+") as hdf:
        dataset = hdf[GeomPipeNetwork.CONDUIT_ATTRIBUTES]
        attributes = dataset[()]
        index = np.flatnonzero(attributes["Name"] == b"134").item()
        attributes["Shape"][index] = b"Conspan Arch"
        dataset.id.write(
            h5py.h5s.ALL, h5py.h5s.ALL, attributes, mtype=dataset.id.get_type(),
        )
    GeomPipeNetwork.set_conduit_dimensions(geom, {"134": (6, 13)}, create_backup=False)
    result = RasProcess.compute_geometry(geom, ras_object=ras, timeout=120)

    assert result["return_code"] == 0
    assert "Geometry Writer Failed" in result["stderr"]
    # The 2D property tables remain on disk, but HEC-RAS marks the geometry
    # incomplete, so semantic validation also rejects the run.
    semantics = result["semantic_validation"]
    assert all(area["ready"] for area in semantics["two_d_flow_areas"].values())
    assert semantics["complete_geometry"] is False
    assert semantics["success"] is False
    assert result["success"] is False
    assert result["error"].startswith("Error(s) found with Conduit")


def _davis_culvert_opening(root, version):
    """Make pipe node 4 a Culvert Opening that keeps its manhole base area."""
    try:
        project = RasExamples.extract_project("Davis", output_path=root)
    except (FileNotFoundError, ValueError) as exc:
        pytest.skip(f"Public Davis example unavailable: {exc}")
    if project is None:
        pytest.skip("Public Davis example unavailable")
    ras = init_ras_project(project, version, ras_object=RasPrj(), load_results_summary=False)
    geom = Path(ras.geom_df.loc[ras.geom_df["geom_number"] == "02", "hdf_path"].item())
    nodes = "Geometry/Pipe Nodes/Attributes"
    with h5py.File(geom, "r+") as hdf:
        dataset = hdf[nodes]
        data = dataset[()]
        # "Culvert Opening" does not fit the authored S8 field; widen only it.
        dtype = [
            (name, "S16" if name == "Node Type" else data.dtype[name])
            for name in data.dtype.names
        ]
        widened = np.zeros(data.shape, dtype=dtype)
        for name in data.dtype.names:
            widened[name] = data[name]
        attrs = dict(dataset.attrs)
        del hdf[nodes]
        dataset = hdf.create_dataset(nodes, data=widened, maxshape=(None,), chunks=True)
        for key, value in attrs.items():
            dataset.attrs[key] = value
        assert widened["Base Area"][4] > 0
        widened["Terrain Elevation Override"][4] = widened["Invert Elevation"][4] + 0.01
        widened["Node Type"][4] = b"Culvert Opening"
        dataset[4] = widened[4]
    return ras, geom


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows HEC-RAS 7.0.2")
@pytest.mark.parametrize("path", ["rasprocess", "geometry_preprocessor"])
def test_culvert_opening_base_area_warning_does_not_fail(tmp_path, path):
    """HEC-RAS 7.0.2 labels this a WARNING and writes complete products.

    Run with ``--basetemp`` on a local disk; native output can depend on location.
    """
    from ras_commander.geom import GeomPreprocessor

    version = "7.0.2"
    if RasProcess.find_rasprocess(version) is None:
        pytest.skip(f"HEC-RAS {version} is unavailable")
    ras, geom = _davis_culvert_opening(tmp_path, version)

    if path == "rasprocess":
        result = RasProcess.compute_geometry(geom, ras_object=ras, timeout=300)
        success, error, warnings = result["success"], result["error"], result["warnings"]
        assert result["return_code"] == 0
    else:
        result = GeomPreprocessor.run_geometry_preprocessor(
            "02", ras_object=ras, max_wait=600, geometry_only=True
        )
        success, error, warnings = result.success, result.error, result.warnings
        assert result.error_count == 0
        assert result.completion_contract["products_complete"] is True

    assert success is True, error
    assert error is None
    assert any(
        "Culvert Opening cannot have a base area" in warning for warning in warnings
    ), warnings
    assert all(warning.startswith("WARNING:") for warning in warnings)
