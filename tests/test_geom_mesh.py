"""Unit tests for GeomMesh headless mesh generation and BC repair."""

from importlib import import_module
import logging
import os
import platform
import shutil
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

h5py = pytest.importorskip("h5py")
np = pytest.importorskip("numpy")

geom_mesh_module = import_module("ras_commander.geom.GeomMesh")
GeomMesh = geom_mesh_module.GeomMesh
_patch_text_seeds = geom_mesh_module._patch_text_seeds
_reseed_after_perimeter_fix = geom_mesh_module._reseed_after_perimeter_fix
_remove_short_perimeter_segments = geom_mesh_module._remove_short_perimeter_segments
_ensure_hdf = geom_mesh_module._ensure_hdf
_dedupe_seed_points = geom_mesh_module._dedupe_seed_points
_bad_seed_indexes = geom_mesh_module._bad_seed_indexes
_remove_seed_indexes = geom_mesh_module._remove_seed_indexes
_seed_indexes_outside_perimeter = geom_mesh_module._seed_indexes_outside_perimeter
_safe_non_virtual_cell_count = geom_mesh_module._safe_non_virtual_cell_count

HECRAS_INTEGRATION_ENV = "RAS_COMMANDER_RUN_HECRAS_INTEGRATION"


class MockPointM:
    """Mock .NET PointM with X, Y properties."""

    def __init__(self, x, y):
        self.X = x
        self.Y = y


class MockPolygon:
    """Mock .NET Polygon with Count and PointM(i)."""

    def __init__(self, coords_or_pointms):
        if isinstance(coords_or_pointms, MockPointMs):
            self._coords = [(p.X, p.Y) for p in coords_or_pointms._items]
        else:
            self._coords = coords_or_pointms

    @property
    def Count(self):
        return len(self._coords)

    def PointM(self, i):
        x, y = self._coords[i]
        return MockPointM(x, y)


class MockPointMs:
    """Mock .NET PointMs collection."""

    def __init__(self):
        self._items = []

    @property
    def Count(self):
        return len(self._items)

    def Add(self, pm):
        self._items.append(pm)

    def __getitem__(self, index):
        return self._items[index]


class FakePointCollection:
    """Small stand-in for seed collections returned from helper functions."""

    def __init__(self, count=2):
        self.Count = count

    def __getitem__(self, index):
        return MockPointM(float(index), float(index))


class FakeMeshState(int):
    """Enum-like int that preserves a readable string representation."""

    def __new__(cls, value, name):
        obj = int.__new__(cls, value)
        obj._name = name
        return obj

    def __str__(self):
        return self._name


class FakeCell:
    """Mesh cell with a point center."""

    def __init__(self, x, y):
        self.Point = MockPointM(x, y)


class FakeMesh:
    """Mesh object with the subset of properties GeomMesh.generate() uses."""

    def __init__(self):
        self.MeshCompletionState = FakeMeshState(1, "Complete")
        self.NonVirtualCellCount = 2
        self.FaceCount = 5
        self._cells = [FakeCell(10.0, 10.0), FakeCell(20.0, 20.0)]

    def Cell(self, index):
        return self._cells[index]


class FakeMeshWithUnavailableCellCount:
    @property
    def NonVirtualCellCount(self):
        raise RuntimeError("mesh cell collection is unavailable")


class FakeBadIndexes:
    def __init__(self, values):
        self._values = values

    @property
    def Count(self):
        return len(self._values)

    def __getitem__(self, index):
        return self._values[index]


class FakeMeshWithBadIndexes:
    def __init__(self, values):
        self.BadIndexes = FakeBadIndexes(values)


@pytest.fixture
def square_perimeter():
    """Simple 100x100 square polygon."""
    return MockPolygon([(0, 0), (100, 0), (100, 100), (0, 100)])


@pytest.fixture
def dense_perimeter():
    """Square with many closely-spaced points along each edge."""
    coords = []
    for i in range(0, 100, 5):
        coords.append((i, 0))
    for i in range(0, 100, 5):
        coords.append((100, i))
    for i in range(100, 0, -5):
        coords.append((i, 100))
    for i in range(100, 0, -5):
        coords.append((0, i))
    return MockPolygon(coords)


def _write_bc_lines_hdf(path, areas, bc_lines, normal_depths=()):
    """Write a geometry/plan HDF in the layout HEC-RAS writes for 2D BC lines.

    ``areas``: dicts with ``name``, ``cell_count`` (physical cells; higher cell
    indexes are ghost cells outside the perimeter), ``face_cells``,
    ``face_points``, ``fp_coords`` and optional ``perim_info``/``perim_values``.
    ``bc_lines``: ``(name, area, type, coords)`` rows of
    ``Geometry/Boundary Condition Lines``. ``normal_depths``: ``(area, line)``
    pairs written as plan ``Event Conditions`` Normal Depth entries.
    """
    with h5py.File(str(path), "w") as hf:
        bc = hf.create_group("Geometry/Boundary Condition Lines")
        bc.create_dataset(
            "Attributes",
            data=np.array(
                [(n.encode(), a.encode(), t.encode()) for n, a, t, _ in bc_lines],
                dtype=[("Name", "S32"), ("SA-2D", "S16"), ("Type", "S8")],
            ),
        )
        info, parts, points = [], [], []
        for _, _, _, coords in bc_lines:
            info.append([len(points), len(coords), len(parts), 1])
            parts.append([0, len(coords)])
            points.extend(coords)
        bc.create_dataset("Polyline Info", data=np.array(info, dtype=np.int32))
        bc.create_dataset("Polyline Parts", data=np.array(parts, dtype=np.int32))
        bc.create_dataset("Polyline Points", data=np.array(points, dtype=np.float64))

        fa = hf.create_group("Geometry/2D Flow Areas")
        fa.create_dataset(
            "Attributes",
            data=np.array(
                [(a["name"].encode(), a["cell_count"]) for a in areas],
                dtype=[("Name", "S16"), ("Cell Count", "<i4")],
            ),
        )
        for area in areas:
            grp = fa.create_group(area["name"])
            n_faces = len(area["face_points"])
            grp.create_dataset("Faces Cell Indexes", data=np.array(area["face_cells"], dtype=np.int32))
            grp.create_dataset("Faces FacePoint Indexes", data=np.array(area["face_points"], dtype=np.int32))
            grp.create_dataset("FacePoints Coordinate", data=np.array(area["fp_coords"], dtype=np.float64))
            grp.create_dataset(
                "Faces Perimeter Info",
                data=np.array(area.get("perim_info", [[0, 0]] * n_faces), dtype=np.int32),
            )
            grp.create_dataset(
                "Faces Perimeter Values",
                data=np.array(area.get("perim_values", np.zeros((0, 2))), dtype=np.float64).reshape(-1, 2),
            )

        if normal_depths:
            nd = hf.create_group("Event Conditions/Unsteady/Boundary Conditions/Normal Depths")
            for area, line in normal_depths:
                entry = nd.create_dataset(f"2D: {area} BCLine: {line}", data=np.zeros(1, dtype=np.float32))
                entry.attrs["2D Flow Area"] = np.bytes_(area)
                entry.attrs["BC Line"] = np.bytes_(line)
    return path


_MAIN_AREA = {
    "name": "MainArea",
    # Faces 0 and 1 border ghost cells 3 and 4 (Cell Count 3): perimeter faces.
    # Face 2 lies on both BC lines but joins two physical cells: not perimeter.
    # Face 3 is a perimeter face whose Faces Perimeter Values point (90, 0)
    # lies on both lines although its end points do not.
    "cell_count": 3,
    "face_cells": [[0, 3], [1, 4], [0, 1], [2, 5]],
    "face_points": [[0, 1], [2, 3], [4, 5], [6, 7]],
    "fp_coords": [
        [90.0, 0.0], [95.0, 0.0],
        [20.0, 0.0], [25.0, 0.0],
        [85.0, 0.0], [88.0, 0.0],
        [60.0, 40.0], [120.0, 40.0],
    ],
    "perim_info": [[0, 0], [0, 0], [0, 0], [0, 1]],
    "perim_values": [[90.0, 0.0]],
}
_MAIN_LINES = [
    ("NormDepth1", "MainArea", "External", [[0.0, 0.0], [50.0, 0.0], [100.0, 0.0]]),
    ("USInflow1", "MainArea", "External", [[80.0, 0.0], [150.0, 0.0], [200.0, 0.0]]),
]


@pytest.fixture
def bc_conflict_hdf(tmp_path):
    """Plan-like HDF: one 2D area, two overlapping BC lines, one Normal Depth."""
    return _write_bc_lines_hdf(
        tmp_path / "test.p01.hdf",
        [_MAIN_AREA],
        _MAIN_LINES,
        normal_depths=[("MainArea", "NormDepth1")],
    )


@pytest.fixture
def bc_conflict_geom_hdf(tmp_path):
    """Geometry-only HDF with the same lines (no hydraulic boundary types)."""
    return _write_bc_lines_hdf(tmp_path / "test.g01.hdf", [_MAIN_AREA], _MAIN_LINES)


@pytest.fixture
def multi_area_bc_conflict_hdf(tmp_path):
    """Two 2D areas; only the second has two BC lines over one perimeter face."""
    area1 = {
        "name": "Area1",
        "cell_count": 1,
        "face_cells": [[0, 1]],
        "face_points": [[0, 1]],
        "fp_coords": [[0.0, 0.0], [5.0, 0.0]],
    }
    area2 = {
        "name": "Area2",
        "cell_count": 2,
        "face_cells": [[0, 2], [1, 3]],
        "face_points": [[0, 1], [2, 3]],
        "fp_coords": [[90.0, 0.0], [95.0, 0.0], [104.0, 0.0], [108.0, 0.0]],
    }
    lines = [
        ("UpstreamOnly", "Area1", "External", [[0.0, 0.0], [25.0, 0.0], [50.0, 0.0]]),
        ("NormDepth2", "Area2", "External",
         [[90.0, 0.0], [95.0, 0.0], [100.0, 0.0], [105.0, 0.0], [110.0, 0.0]]),
        ("USInflow2", "Area2", "External", [[92.0, 0.0], [96.0, 0.0], [99.0, 0.0]]),
    ]
    return _write_bc_lines_hdf(
        tmp_path / "multi_area.p01.hdf",
        [area1, area2],
        lines,
        normal_depths=[("Area2", "NormDepth2")],
    )


@pytest.fixture
def legacy_bc_conflict_hdf(tmp_path):
    """Per-area ``BC Lines`` groups as read and written by ``fix_bc_conflicts``.

    HEC-RAS does not write this layout (it keeps 2D BC lines in
    ``Geometry/Boundary Condition Lines``); ``detect_bc_conflicts`` reads that.
    """
    hdf_path = tmp_path / "test.g01.hdf"
    with h5py.File(str(hdf_path), "w") as hf:
        fa_group = hf.create_group("Geometry/2D Flow Areas")
        area_grp = fa_group.create_group("MainArea")

        bc_grp = area_grp.create_group("BC Lines")
        nd1 = bc_grp.create_group("NormDepth1")
        nd1.create_dataset(
            "Coordinates",
            data=np.array(
                [
                    [0.0, 0.0],
                    [50.0, 0.0],
                    [100.0, 0.0],
                ],
                dtype=np.float64,
            ),
        )
        nd1.attrs["Type"] = "Normal Depth"

        us1 = bc_grp.create_group("USInflow1")
        us1.create_dataset(
            "Coordinates",
            data=np.array(
                [
                    [80.0, 0.0],
                    [150.0, 0.0],
                    [200.0, 0.0],
                ],
                dtype=np.float64,
            ),
        )
        us1.attrs["Type"] = "Flow Hydrograph"

        area_grp.create_dataset(
            "FacePoints Coordinate",
            data=np.array(
                [
                    [90.0, 0.0],
                    [95.0, 0.0],
                    [20.0, 0.0],
                    [25.0, 0.0],
                ],
                dtype=np.float64,
            ),
        )
        area_grp.create_dataset(
            "Faces FacePoint Indexes",
            data=np.array([[0, 1], [2, 3]], dtype=np.int32),
        )
        area_grp.create_dataset(
            "Faces Perimeter Info",
            data=np.array([[1, 1], [1, 1]], dtype=np.int32),
        )

    return hdf_path


@pytest.fixture
def legacy_multi_area_bc_conflict_hdf(tmp_path):
    """Per-area ``BC Lines`` layout where only the second area has a conflict."""
    hdf_path = tmp_path / "multi_area.g01.hdf"
    with h5py.File(str(hdf_path), "w") as hf:
        fa_group = hf.create_group("Geometry/2D Flow Areas")

        area1 = fa_group.create_group("Area1")
        area1_bc = area1.create_group("BC Lines")
        flow1 = area1_bc.create_group("UpstreamOnly")
        flow1.create_dataset(
            "Coordinates",
            data=np.array([[0.0, 0.0], [25.0, 0.0], [50.0, 0.0]], dtype=np.float64),
        )
        flow1.attrs["Type"] = "Flow Hydrograph"
        area1.create_dataset(
            "FacePoints Coordinate",
            data=np.array([[0.0, 0.0], [5.0, 0.0]], dtype=np.float64),
        )
        area1.create_dataset(
            "Faces FacePoint Indexes",
            data=np.array([[0, 1]], dtype=np.int32),
        )
        area1.create_dataset(
            "Faces Perimeter Info",
            data=np.array([[1, 1]], dtype=np.int32),
        )

        area2 = fa_group.create_group("Area2")
        area2_bc = area2.create_group("BC Lines")
        nd2 = area2_bc.create_group("NormDepth2")
        nd2.create_dataset(
            "Coordinates",
            data=np.array(
                [[90.0, 0.0], [95.0, 0.0], [100.0, 0.0], [105.0, 0.0], [110.0, 0.0]],
                dtype=np.float64,
            ),
        )
        nd2.attrs["Type"] = "Normal Depth"
        us2 = area2_bc.create_group("USInflow2")
        us2.create_dataset(
            "Coordinates",
            data=np.array([[92.0, 0.0], [96.0, 0.0], [99.0, 0.0]], dtype=np.float64),
        )
        us2.attrs["Type"] = "Flow Hydrograph"
        area2.create_dataset(
            "FacePoints Coordinate",
            data=np.array(
                [[90.0, 0.0], [95.0, 0.0], [104.0, 0.0], [108.0, 0.0]],
                dtype=np.float64,
            ),
        )
        area2.create_dataset(
            "Faces FacePoint Indexes",
            data=np.array([[0, 1], [2, 3]], dtype=np.int32),
        )
        area2.create_dataset(
            "Faces Perimeter Info",
            data=np.array([[1, 1], [1, 1]], dtype=np.int32),
        )

    return hdf_path


@pytest.fixture
def breakline_geom_text(tmp_path):
    """Create a minimal .g01 text file with breakline spacing lines."""
    geom_text = tmp_path / "test.g01"
    geom_text.write_text(
        "Geom Title=Test\n"
        "Storage Area=MainArea\n"
        "Storage Area Point Generation Data=,,50.000000,50.000000\n"
        "BreakLine CellSize Min=50.000000\n"
        "BreakLine CellSize Max=200.000000\n"
        "Storage Area 2D Points= 0 \n"
        "LCMann Time=0\n",
        encoding="utf-8",
    )
    return geom_text


@pytest.fixture
def storage_area_geom_text(tmp_path):
    """Geometry text containing old seed rows with spacing and negative values."""
    geom_text = tmp_path / "storage_points.g01"
    geom_text.write_text(
        "Geom Title=Test\n"
        "Storage Area=MainArea\n"
        "Storage Area 2D Points= 3 \n"
        "      -25.0000000000    10.0000000000    15.0000000000   -40.0000000000\n"
        "        5.0000000000     8.0000000000\n"
        "BreakLine CellSize Min=25.000000\n",
        encoding="utf-8",
    )
    return geom_text


def _mock_generate_success(monkeypatch, geom_text_path: Path, *, has_breaklines: bool):
    """Patch the heavy .NET entrypoints so generate() can be unit tested.

    Follows the RASDecomp-style architecture: load geometry from .NET,
    generate seeds via .NET, compute mesh, save via .NET + patch text.
    """
    captured = {}
    hdf_path = geom_text_path.with_suffix(geom_text_path.suffix + ".hdf")
    _write_mesh_hdf(
        hdf_path,
        [
            {
                "name": "MainArea",
                "spacing_dx": 50.0,
                "spacing_dy": 50.0,
                "cell_count": 0,
                "dataset_count": 2,
            },
            {
                "name": "SecondaryArea",
                "spacing_dx": 50.0,
                "spacing_dy": 50.0,
                "cell_count": 0,
                "dataset_count": 2,
            },
        ],
    )
    hdf_mtime = geom_text_path.stat().st_mtime + 1.0
    os.utime(hdf_path, (hdf_mtime, hdf_mtime))

    monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)
    monkeypatch.setattr(
        geom_mesh_module,
        "_audit_domain_containment_hdf",
        lambda hdf_path, mesh_name, base_cell_spacing, **kwargs: (
            geom_mesh_module.DomainContainmentResult(
                mesh_name=mesh_name,
                geom_hdf_path=str(hdf_path),
                base_cell_spacing=float(base_cell_spacing),
                inward_buffer_distance=float(base_cell_spacing),
                admissible_geometry_type="Polygon",
                checked_counts={
                    "breakline": 0,
                    "refinement_region": 0,
                    "structure": 0,
                },
                violations=[],
            )
        ),
    )

    # Build mock .NET geometry chain
    mock_geom_obj = MagicMock()
    mock_geom_obj.D2FlowArea.GetFeatureByName.return_value = 0
    mock_geom_obj.D2FlowArea.GetFeatureName.return_value = "MainArea"
    mock_geom_obj.D2FlowArea.FeatureCount.return_value = 1
    mock_geom_obj.D2FlowArea.Geometry.MeshPerimeters.Polygon.return_value = (
        MockPolygon([(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)])
    )
    mock_geom_obj.BreakLines = MagicMock()
    mock_geom_obj.BreakLines.FeatureCount.return_value = 1 if has_breaklines else 0

    monkeypatch.setattr(
        geom_mesh_module,
        "_imports",
        lambda: {
            "MeshStatus": type(
                "MeshStatus",
                (),
                {
                    "Complete": 1,
                    "MaxFacesPerCellExceeded": 2,
                    "FacePerimeterConnectionError": 3,
                    "PerimeterPolygonError": 4,
                },
            ),
            "RASGeometry": lambda path: mock_geom_obj,
            "PointGenerator": MagicMock(),
            "Polyline": MagicMock(),
            "PolylineFeatureLayer": MagicMock(),
            "Polygon": MockPolygon,
            "PointMs": MockPointMs,
            "Point2D": MagicMock(),
            "List": MagicMock(),
            "System": MagicMock(),
            "MeshFV2D": MagicMock(),
        },
    )

    monkeypatch.setattr(
        geom_mesh_module,
        "_build_breaklines",
        lambda d2fa, ns, **kwargs: "mock_breaklines" if has_breaklines else None,
    )
    monkeypatch.setattr(
        geom_mesh_module,
        "_generate_seeds_via_net",
        lambda hdf_path, ns, fid=0: (_ for _ in ()).throw(
            RuntimeError("mock: .NET unavailable")
        ),
    )

    def fake_generate_seeds_safe(perim, cell_size, ns):
        captured["cell_size"] = cell_size
        return FakePointCollection()

    monkeypatch.setattr(
        geom_mesh_module,
        "_generate_seeds_safe",
        fake_generate_seeds_safe,
    )
    monkeypatch.setattr(
        geom_mesh_module,
        "_compute_mesh",
        lambda perim, seeds_pm, breaklines, ratio, ns: FakeMesh(),
    )
    monkeypatch.setattr(
        geom_mesh_module,
        "_save_mesh",
        lambda geom, d2fa, fid, mesh, ns: None,
    )
    monkeypatch.setattr(
        geom_mesh_module,
        "_sync_cell_size_to_hdf",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        geom_mesh_module,
        "_sync_breakline_spacing_text_to_hdf",
        lambda *args, **kwargs: None,
    )
    captured["geom"] = mock_geom_obj
    return captured


def _write_mesh_hdf(hdf_path: Path, areas):
    """Write minimal HEC-RAS geometry HDF mesh metadata for tests."""
    hdf_path.parent.mkdir(parents=True, exist_ok=True)
    dtype = np.dtype(
        [
            ("Name", "S64"),
            ("Spacing dx", "<f4"),
            ("Spacing dy", "<f4"),
            ("Cell Count", "<i4"),
        ]
    )
    records = []
    with h5py.File(str(hdf_path), "w") as hf:
        flow_areas = hf.create_group("Geometry/2D Flow Areas")
        for area in areas:
            name = area["name"]
            spacing_dx = float(area.get("spacing_dx", 0.0))
            spacing_dy = float(area.get("spacing_dy", spacing_dx))
            cell_count = int(area.get("cell_count", 0))
            dataset_count = int(area.get("dataset_count", cell_count))
            records.append((name.encode("utf-8"), spacing_dx, spacing_dy, cell_count))
            area_group = flow_areas.create_group(name)
            area_group.create_dataset(
                "Cells Center Coordinate",
                data=np.zeros((max(dataset_count, 0), 2), dtype=np.float64),
            )
        flow_areas.create_dataset("Attributes", data=np.array(records, dtype=dtype))


def _write_2d_perimeter_pair(tmp_path: Path, hdf_coords=None):
    text_coords = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)]
    if hdf_coords is None:
        hdf_coords = text_coords
    geom_text = tmp_path / "perimeter.g01"
    coordinate_lines = "".join(
        f"{x_coord:16.6f}{y_coord:16.6f}\n" for x_coord, y_coord in text_coords
    )
    geom_text.write_text(
        "Geom Title=Perimeter Test\n"
        "Storage Area=MainArea,5,5\n"
        "Storage Area Surface Line= 5\n"
        + coordinate_lines
        + "Storage Area Type= 0\n"
        "Storage Area Area=\n"
        "Storage Area Min Elev=\n"
        "Storage Area Is2D=-1\n"
        "Storage Area Point Generation Data=50,50,,\n"
        "Storage Area 2D Points= 3\n",
        encoding="utf-8",
    )
    hdf_path = geom_text.with_suffix(".g01.hdf")
    _write_mesh_hdf(
        hdf_path,
        [{"name": "MainArea", "spacing_dx": 50.0, "spacing_dy": 50.0, "cell_count": 0}],
    )
    with h5py.File(hdf_path, "a") as hdf:
        group = hdf["Geometry/2D Flow Areas"]
        group.create_dataset(
            "Polygon Info",
            data=np.array([[0, len(hdf_coords), 0, 1]], dtype=np.int32),
        )
        group.create_dataset(
            "Polygon Parts",
            data=np.array([[0, len(hdf_coords)]], dtype=np.int32),
        )
        group.create_dataset(
            "Polygon Points",
            data=np.asarray(hdf_coords, dtype=np.float64),
        )
    return geom_text, hdf_path


def _write_containment_fixture(
    tmp_path: Path,
    *,
    breaklines=(),
    refinement_regions=(),
    structures=(),
    bc_lines=(),
):
    """Write a one-area geometry/HDF pair for domain-containment tests."""
    perimeter = np.array(
        [[0.0, 0.0], [1000.0, 0.0], [1000.0, 1000.0], [0.0, 1000.0], [0.0, 0.0]],
        dtype=np.float64,
    )
    geom_text = tmp_path / "containment.g01"
    text = (
        "Geom Title=Containment Test\n"
        "Storage Area=MainArea,500,500\n"
        "Storage Area Surface Line= 5\n"
        + "".join(f"{x:16.6f}{y:16.6f}\n" for x, y in perimeter)
        + "Storage Area Type= 0\n"
        "Storage Area Area=\n"
        "Storage Area Min Elev=\n"
        "Storage Area Is2D=-1\n"
        "Storage Area Point Generation Data=,,100.000000,100.000000\n"
        "Storage Area 2D Points= 0 \n"
    )
    for name, coords in breaklines:
        text += (
            f"BreakLine Name={name}\n"
            "BreakLine CellSize Min=25.0\n"
            "BreakLine CellSize Max=100.0\n"
            "BreakLine Near Repeats=0\n"
            "BreakLine Protection Radius=0\n"
            f"BreakLine Polyline= {len(coords)} \n"
            + "".join(f"{x:16.6f}{y:16.6f}\n" for x, y in coords)
        )
    geom_text.write_text(text, encoding="utf-8")
    hdf_path = geom_text.with_suffix(".g01.hdf")
    _write_mesh_hdf(
        hdf_path,
        [{"name": "MainArea", "spacing_dx": 100.0, "spacing_dy": 100.0, "cell_count": 0}],
    )

    def add_polylines(hf, path, features, dtype, info_name="Polyline Info", points_name="Polyline Points"):
        if not features:
            return
        group = hf.create_group(path)
        records = []
        info = []
        parts = []
        points = []
        for index, feature in enumerate(features):
            name, coords, *extra = feature
            start = len(points)
            points.extend(coords)
            info.append((start, len(coords), index, 1))
            parts.append((0, len(coords)))
            records.append((name.encode(), *(value.encode() for value in extra)))
        group.create_dataset("Attributes", data=np.array(records, dtype=dtype))
        group.create_dataset(info_name, data=np.array(info, dtype=np.int32))
        group.create_dataset("Polyline Parts", data=np.array(parts, dtype=np.int32))
        group.create_dataset(points_name, data=np.asarray(points, dtype=np.float64))

    with h5py.File(hdf_path, "a") as hf:
        areas = hf["Geometry/2D Flow Areas"]
        areas.create_dataset("Polygon Info", data=np.array([[0, 5, 0, 1]], dtype=np.int32))
        areas.create_dataset("Polygon Parts", data=np.array([[0, 5]], dtype=np.int32))
        areas.create_dataset("Polygon Points", data=perimeter)
        add_polylines(
            hf,
            "Geometry/2D Flow Area Break Lines",
            breaklines,
            np.dtype([("Name", "S64")]),
        )
        if refinement_regions:
            group = hf.create_group("Geometry/2D Flow Area Refinement Regions")
            records = []
            info = []
            parts = []
            points = []
            for index, (name, coords) in enumerate(refinement_regions):
                start = len(points)
                points.extend(coords)
                info.append((start, len(coords), index, 1))
                parts.append((0, len(coords)))
                records.append((name.encode(),))
            group.create_dataset(
                "Attributes",
                data=np.array(records, dtype=np.dtype([("Name", "S64")])),
            )
            group.create_dataset("Polygon Info", data=np.array(info, dtype=np.int32))
            group.create_dataset("Polygon Parts", data=np.array(parts, dtype=np.int32))
            group.create_dataset("Polygon Points", data=np.asarray(points, dtype=np.float64))
        if structures:
            group = hf.create_group("Geometry/Structures")
            records = []
            info = []
            points = []
            for name, coords, structure_type, upstream, downstream in structures:
                start = len(points)
                points.extend(coords)
                info.append((start, len(coords)))
                records.append(
                    (
                        name.encode(),
                        structure_type.encode(),
                        upstream.encode(),
                        downstream.encode(),
                    )
                )
            group.create_dataset(
                "Attributes",
                data=np.array(
                    records,
                    dtype=np.dtype(
                        [
                            ("Name", "S64"),
                            ("Type", "S32"),
                            ("US SA/2D", "S64"),
                            ("DS SA/2D", "S64"),
                        ]
                    ),
                ),
            )
            group.create_dataset("Centerline Info", data=np.array(info, dtype=np.int32))
            group.create_dataset("Centerline Points", data=np.asarray(points, dtype=np.float64))
        add_polylines(
            hf,
            "Geometry/Boundary Condition Lines",
            bc_lines,
            np.dtype([("Name", "S64"), ("SA-2D", "S64"), ("Type", "S16")]),
        )
    return geom_text, hdf_path


def _install_fake_rasmapper_scripting(monkeypatch):
    """Install a stub RasMapperLib.Scripting module for helper tests."""

    fake_scripting = types.ModuleType("RasMapperLib.Scripting")

    class FakeSetGeometryAssociationCommand:
        def __init__(self):
            self.GeometryFilename = None
            self.TerrainFilename = None
            self.NValueFilename = None
            self.InfiltrationFilename = None
            self.SedimentSoilsFilename = None

        def Execute(self, progress):
            field_map = {
                "TerrainFilename": ("Terrain Filename", "Terrain Layername"),
                "NValueFilename": ("Land Cover Filename", "Land Cover Layername"),
                "InfiltrationFilename": (
                    "Infiltration Filename",
                    "Infiltration Layername",
                ),
                "SedimentSoilsFilename": (
                    "Sediment Bed Material Filename",
                    "Sediment Bed Material Layername",
                ),
            }
            geom_hdf_path = Path(self.GeometryFilename)
            with h5py.File(str(geom_hdf_path), "r+") as hf:
                geom_group = hf.require_group("Geometry")
                for prop_name, (filename_attr, layer_attr) in field_map.items():
                    value = getattr(self, prop_name)
                    if not value:
                        continue
                    value_path = Path(value)
                    relative = os.path.relpath(value_path, geom_hdf_path.parent)
                    geom_group.attrs[filename_attr] = relative.encode("utf-8")
                    geom_group.attrs[layer_attr] = value_path.stem.encode("utf-8")
                geom_group.attrs["SI Units"] = b"False"

    fake_scripting.SetGeometryAssociationCommand = FakeSetGeometryAssociationCommand

    fake_rasmapper = types.ModuleType("RasMapperLib")
    fake_rasmapper.Scripting = fake_scripting

    monkeypatch.setitem(sys.modules, "RasMapperLib", fake_rasmapper)
    monkeypatch.setitem(sys.modules, "RasMapperLib.Scripting", fake_scripting)

    def run_in_fake_worker(hdf_path, command_paths, hecras_dir=None):
        # Stand-in for the isolated worker; the real command runs out of process.
        command = FakeSetGeometryAssociationCommand()
        command.GeometryFilename = str(hdf_path)
        for name, path in command_paths.items():
            setattr(command, name, str(path))
        command.Execute(None)

    monkeypatch.setattr(
        geom_mesh_module, "_run_geometry_association_command", run_in_fake_worker
    )


class TestRemoveShortPerimeterSegments:
    """Test greedy forward pass perimeter simplification."""

    def _call(self, perim, min_length, ns=None):
        mock_rml = MagicMock()
        mock_rml.PointMs = MockPointMs
        mock_rml.Polygon = MockPolygon
        mock_rml.PointM = MockPointM
        with patch.dict("sys.modules", {"RasMapperLib": mock_rml}):
            return _remove_short_perimeter_segments(perim, min_length, ns or {})

    def test_no_removal_well_spaced(self, square_perimeter):
        result = self._call(square_perimeter, 10.0)
        assert result.Count == 4

    def test_removes_close_points(self, dense_perimeter):
        result = self._call(dense_perimeter, 30.0)
        assert result.Count < dense_perimeter.Count

    def test_degenerate_polygon_unchanged(self):
        tri = MockPolygon([(0, 0), (1, 0), (0, 1)])
        result = self._call(tri, 100.0)
        assert result.Count == 3

    def test_very_small_min_length_no_change(self, square_perimeter):
        result = self._call(square_perimeter, 0.001)
        assert result.Count == 4


class TestSetBreaklineSpacing:
    """Test text file editing for breakline spacing."""

    def test_updates_values(self, breakline_geom_text):
        backup = GeomMesh.set_breakline_spacing(
            breakline_geom_text, near=33.0, far=100.0, all_breaklines=True
        )
        assert backup.exists()
        text = breakline_geom_text.read_text(encoding="utf-8")
        assert "BreakLine CellSize Min=33.000000" in text
        assert "BreakLine CellSize Max=100.000000" in text

    def test_creates_backup(self, breakline_geom_text):
        backup = GeomMesh.set_breakline_spacing(
            breakline_geom_text, near=10.0, far=50.0, all_breaklines=True
        )
        assert backup.exists()
        assert backup.suffix == ".bak"

    def test_keeps_existing_values_with_none(self, breakline_geom_text):
        GeomMesh.set_breakline_spacing(
            breakline_geom_text, near=None, far=None, all_breaklines=True
        )
        text = breakline_geom_text.read_text(encoding="utf-8")
        assert "BreakLine CellSize Min=50.000000" in text
        assert "BreakLine CellSize Max=200.000000" in text

    @pytest.mark.parametrize(
        ("near", "far"),
        [
            (0.0, 50.0),
            (25.0, -1.0),
        ],
    )
    def test_rejects_nonpositive_values(self, breakline_geom_text, near, far):
        with pytest.raises(ValueError, match="must be greater than 0.0"):
            GeomMesh.set_breakline_spacing(
                breakline_geom_text,
                near=near,
                far=far,
                all_breaklines=True,
            )


class TestPatchTextSeeds:
    """Test robust replacement of packed Storage Area 2D seed rows."""

    def test_replaces_right_justified_and_negative_coordinate_rows(self, storage_area_geom_text):
        cell_centers = np.array(
            [
                [1.0, 2.0],
                [3.0, 4.0],
                [5.0, 6.0],
            ],
            dtype=np.float64,
        )

        _patch_text_seeds(storage_area_geom_text, cell_centers)

        text = storage_area_geom_text.read_text(encoding="utf-8")
        assert "Storage Area 2D Points= 3 " in text
        assert "-25.0000000000" not in text
        assert "-40.0000000000" not in text
        assert "BreakLine CellSize Min=25.000000" in text


class TestReseedAfterPerimeterFix:
    """Test perimeter repair requires an execution context before mutation."""

    def test_requires_external_geometry_hdf_regeneration(self, monkeypatch, tmp_path):
        from ras_commander import RasPrj

        geom_text_path = tmp_path / "test.g01"
        geom_text_path.write_text("Geom Title=Test\n", encoding="utf-8")
        monkeypatch.setattr(
            geom_mesh_module,
            "_patch_text_perimeter",
            lambda *args, **kwargs: pytest.fail("perimeter text was patched"),
        )

        with pytest.raises(RuntimeError, match="initialized RasPrj"):
            _reseed_after_perimeter_fix(
                geom_text_path,
                geom_text_path.with_suffix(".g01.hdf"),
                MockPolygon(
                    [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
                ),
                100.0,
                "SecondaryArea",
                ras_object=RasPrj(),
            )


class TestGeometryHdfAvailability:
    """Test the explicit boundary around unavailable text-to-HDF generation."""

    def test_compile_geometry_is_disabled(self, breakline_geom_text):
        with pytest.raises(RuntimeError, match="not a text-geometry compiler"):
            GeomMesh.compile_geometry(breakline_geom_text)

    def test_ensure_hdf_rejects_missing_compiled_geometry(self, breakline_geom_text):
        with pytest.raises(RuntimeError, match="Compiled geometry HDF is missing"):
            _ensure_hdf(breakline_geom_text)

    def test_ensure_hdf_rejects_stale_compiled_geometry_content(self, breakline_geom_text):
        hdf_path = breakline_geom_text.with_suffix(breakline_geom_text.suffix + ".hdf")
        _write_mesh_hdf(
            hdf_path,
            [
                {
                    "name": "MainArea",
                    "spacing_dx": 100.0,
                    "spacing_dy": 100.0,
                    "cell_count": 0,
                }
            ],
        )
        shared_mtime = breakline_geom_text.stat().st_mtime
        os.utime(hdf_path, (shared_mtime, shared_mtime))

        with pytest.raises(RuntimeError, match="text Spacing dx=50"):
            _ensure_hdf(breakline_geom_text)

    def test_ensure_hdf_rejects_stale_compiled_geometry_cell_count(
        self, storage_area_geom_text
    ):
        hdf_path = storage_area_geom_text.with_suffix(storage_area_geom_text.suffix + ".hdf")
        _write_mesh_hdf(
            hdf_path,
            [
                {
                    "name": "MainArea",
                    "spacing_dx": 25.0,
                    "spacing_dy": 25.0,
                    "cell_count": 2,
                }
            ],
        )

        with pytest.raises(RuntimeError, match="Storage Area 2D Points=3"):
            _ensure_hdf(storage_area_geom_text)

    def test_ensure_hdf_accepts_matching_content(self, breakline_geom_text):
        hdf_path = breakline_geom_text.with_suffix(breakline_geom_text.suffix + ".hdf")
        _write_mesh_hdf(
            hdf_path,
            [
                {
                    "name": "MainArea",
                    "spacing_dx": 50.0,
                    "spacing_dy": 50.0,
                    "cell_count": 0,
                }
            ],
        )

        assert _ensure_hdf(breakline_geom_text) == hdf_path

    def test_generate_gate_ignores_old_seeds_but_not_stale_perimeter(self, tmp_path):
        geom_text, hdf_path = _write_2d_perimeter_pair(tmp_path)

        strict = geom_mesh_module._mesh_hdf_consistency_issues(geom_text, hdf_path)
        regeneration = geom_mesh_module._mesh_hdf_consistency_issues(
            geom_text,
            hdf_path,
            ignore_seed_count=True,
        )

        assert any("Storage Area 2D Points=3" in issue for issue in strict)
        assert regeneration == []

        stale_coords = [
            (0.0, 0.0),
            (20.0, 0.0),
            (20.0, 20.0),
            (0.0, 20.0),
            (0.0, 0.0),
        ]
        _geom_text, stale_hdf = _write_2d_perimeter_pair(tmp_path, stale_coords)
        issues = geom_mesh_module._mesh_hdf_consistency_issues(
            geom_text,
            stale_hdf,
            ignore_seed_count=True,
        )
        assert any("does not match HDF perimeter" in issue for issue in issues)

    def test_ensure_hdf_recompiles_missing_geometry_when_opted_in(
        self, monkeypatch, breakline_geom_text
    ):
        hdf_path = breakline_geom_text.with_suffix(breakline_geom_text.suffix + ".hdf")
        calls = []

        def fake_recompile(geom_text_path, compiled_hdf_path, *, ras_object=None, require_complete_products=False, preprocess_timeout=None):
            assert require_complete_products is False
            assert preprocess_timeout is None
            calls.append((geom_text_path, compiled_hdf_path, ras_object))
            _write_mesh_hdf(
                compiled_hdf_path,
                [
                    {
                        "name": "MainArea",
                        "spacing_dx": 50.0,
                        "spacing_dy": 50.0,
                        "cell_count": 0,
                    }
                ],
            )
            return compiled_hdf_path

        monkeypatch.setattr(
            geom_mesh_module,
            "_recompile_geometry_hdf_via_rasexe",
            fake_recompile,
        )
        ras_object = object()

        assert _ensure_hdf(
            breakline_geom_text,
            ras_object=ras_object,
            recompile_via_rasexe=True,
        ) == hdf_path
        assert calls == [(breakline_geom_text, hdf_path, ras_object)]

    def test_consistency_flags_text_breaklines_missing_from_hdf(self, tmp_path):
        # Regression: set_breaklines writes breaklines to the .g01 TEXT, but
        # RegenerateMeshPoints seeds from the HDF. If the consistency check ignores
        # breakline geometry, the stale (pre-breakline) HDF is accepted and near_repeats
        # is silently dropped. The text/HDF breakline-count mismatch must be flagged.
        geom_text = tmp_path / "bl.g01"
        geom_text.write_text(
            "Geom Title=Test\n"
            "Storage Area=MainArea\n"
            "Storage Area Point Generation Data=,,50.000000,50.000000\n"
            "Storage Area 2D Points= 0 \n"
            "BreakLine Name=Channel\n"
            "BreakLine CellSize Min=12.000000\n"
            "BreakLine CellSize Max=12.000000\n"
            "BreakLine Near Repeats=2\n",
            encoding="utf-8",
        )
        hdf_path = geom_text.with_suffix(geom_text.suffix + ".hdf")
        # compiled HDF still holds the pre-breakline (uniform) mesh: no breakline group
        _write_mesh_hdf(
            hdf_path,
            [{"name": "MainArea", "spacing_dx": 50.0, "spacing_dy": 50.0, "cell_count": 0}],
        )

        issues = geom_mesh_module._mesh_hdf_consistency_issues(geom_text, hdf_path)
        assert any("breakline" in issue.lower() for issue in issues), issues
        with pytest.raises(RuntimeError, match="text defines 1 breakline"):
            _ensure_hdf(geom_text)

    def test_consistency_passes_when_breakline_counts_match(self, tmp_path):
        geom_text = tmp_path / "bl_match.g01"
        geom_text.write_text(
            "Geom Title=Test\n"
            "Storage Area=MainArea\n"
            "Storage Area Point Generation Data=,,50.000000,50.000000\n"
            "Storage Area 2D Points= 0 \n"
            "BreakLine Name=Channel\n"
            "BreakLine CellSize Min=12.000000\n",
            encoding="utf-8",
        )
        hdf_path = geom_text.with_suffix(geom_text.suffix + ".hdf")
        _write_mesh_hdf(
            hdf_path,
            [{"name": "MainArea", "spacing_dx": 50.0, "spacing_dy": 50.0, "cell_count": 0}],
        )
        # add a matching compiled breakline (1) to the HDF
        with h5py.File(str(hdf_path), "r+") as hf:
            bl = hf.create_group("Geometry/2D Flow Area Break Lines")
            bl.create_dataset(
                "Attributes",
                data=np.array([(b"Channel",)], dtype=np.dtype([("Name", "S32")])),
            )

        assert geom_mesh_module._mesh_hdf_consistency_issues(geom_text, hdf_path) == []
        assert geom_mesh_module._count_breaklines_in_text(geom_text) == 1
        assert geom_mesh_module._count_breaklines_in_hdf(hdf_path) == 1
        assert _ensure_hdf(geom_text) == hdf_path


@pytest.mark.parametrize("ghosts", [False, True])
def test_consistency_compares_coordinates_with_equal_counts(tmp_path, ghosts):
    geom = tmp_path / "coordinates.g01"
    geom.write_text("Storage Area=Area\nStorage Area 2D Points= 2\n"
                    + "".join(f"{v:<16.6f}" for v in [1., 2., 3., 4.]) + "\n")
    hdf = tmp_path / "coordinates.g01.hdf"
    _write_mesh_hdf(hdf, [{"name": "Area", "spacing_dx": 0.,
                          "spacing_dy": 0., "cell_count": 2}])
    with h5py.File(hdf, "a") as file:
        group = file.require_group("Geometry/2D Flow Areas/Area")
        points = [[1., 2.], [3., 4.]] + ([[100., 100.]] if ghosts else [])
        del group["Cells Center Coordinate"]
        group.create_dataset("Cells Center Coordinate", data=points)
    check = geom_mesh_module._mesh_hdf_consistency_issues
    assert check(geom, hdf) == []
    # BC-only text and reordered file timestamps do not change representation.
    with geom.open("a") as file:
        file.write("BC Line Name=Inlet\n")
    os.utime(hdf, (1, 1))
    assert check(geom, hdf) == []
    with h5py.File(hdf, "a") as file:
        file["Geometry/2D Flow Areas/Area/Cells Center Coordinate"][0] = [1.5, 2.]
    assert any("computation points do not match" in issue for issue in check(geom, hdf))
    assert check(geom, hdf, ignore_seed_count=True) == []


@pytest.mark.parametrize("failure", ["missing_area", "missing_centers", "nan", "short_centers", "truncated_text"])
def test_coordinate_consistency_rejects_incomplete_mesh(tmp_path, failure):
    geom = tmp_path / "incomplete.g01"
    values = [1., 2., 3., 4., 5., 6.]
    rows = "".join(
        "".join(f"{value:16.6f}" for value in values[offset:offset + 4]) + "\n"
        for offset in range(0, len(values), 4)
    )
    geom.write_text("Storage Area=Area\nStorage Area 2D Points= 3\n" + rows)
    hdf = geom.with_suffix(".g01.hdf")
    _write_mesh_hdf(hdf, [{"name": "Area", "cell_count": 3}])
    with h5py.File(hdf, "a") as file:
        file["Geometry/2D Flow Areas/Area/Cells Center Coordinate"][...] = np.array(values).reshape(3, 2)
    check = geom_mesh_module._mesh_hdf_consistency_issues
    assert check(geom, hdf) == []
    if failure == "truncated_text":
        geom.write_text("Storage Area=Area\nStorage Area 2D Points= 3\n" + rows.splitlines(True)[0])
    else:
        with h5py.File(hdf, "a") as file:
            areas = file["Geometry/2D Flow Areas"]
            if failure == "missing_area":
                del areas["Attributes"]
                del areas["Area"]
            elif failure == "missing_centers":
                del areas["Area/Cells Center Coordinate"]
            elif failure == "nan":
                areas["Area/Cells Center Coordinate"][1] = [np.nan, 4.]
            else:
                del areas["Area/Cells Center Coordinate"]
                areas["Area/Cells Center Coordinate"] = [[1., 2.], [3., 4.]]
    assert check(geom, hdf)
    with pytest.raises(RuntimeError, match="stale"):
        _ensure_hdf(geom)


@pytest.mark.parametrize("change", ["spacing", "perimeter", "breaklines"])
def test_coordinate_bypass_preserves_input_invalidation(tmp_path, change):
    geom, hdf = _write_2d_perimeter_pair(tmp_path)
    check = geom_mesh_module._mesh_hdf_consistency_issues
    assert check(geom, hdf, ignore_seed_count=True) == []
    if change == "spacing":
        geom.write_text(geom.read_text().replace("50,50,,", "50,50,25,25"))
    elif change == "perimeter":
        with h5py.File(hdf, "a") as file:
            file["Geometry/2D Flow Areas/Polygon Points"][1] = [20., 0.]
    else:
        with geom.open("a") as file:
            file.write("BreakLine Name=NewBreakline\n")
    issues = check(geom, hdf, ignore_seed_count=True)
    expected = {"spacing": "Spacing", "perimeter": "perimeter", "breaklines": "breakline"}[change]
    assert any(expected in issue for issue in issues)


class TestDomainContainmentAudit:
    """One-cell inward containment is a mandatory pre-mesh gate."""

    def test_audits_breaklines_refinements_and_target_structures(self, tmp_path):
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            breaklines=[
                ("inside", [(100.0, 100.0), (900.0, 900.0)]),
                ("crossing", [(50.0, 500.0), (500.0, 500.0)]),
                ("outside", [(20.0, 20.0), (80.0, 80.0)]),
            ],
            refinement_regions=[
                (
                    "margin-region",
                    [
                        (50.0, 300.0),
                        (150.0, 300.0),
                        (150.0, 400.0),
                        (50.0, 400.0),
                        (50.0, 300.0),
                    ],
                )
            ],
            structures=[
                (
                    "inside-connection",
                    [(200.0, 200.0), (800.0, 200.0)],
                    "SA/2D Area Connection",
                    "MainArea",
                    "",
                ),
                (
                    "crossing-connection",
                    [(50.0, 600.0), (500.0, 600.0)],
                    "SA/2D Area Connection",
                    "MainArea",
                    "",
                ),
                (
                    "other-area-connection",
                    [(-1000.0, -1000.0), (-900.0, -900.0)],
                    "SA/2D Area Connection",
                    "OtherArea",
                    "",
                ),
            ],
            # External BC lines are intentionally outside this gate.
            bc_lines=[
                (
                    "external-bc",
                    [(-500.0, 0.0), (-500.0, 1000.0)],
                    "MainArea",
                    "External",
                )
            ],
        )

        result = GeomMesh.audit_domain_containment(
            geom_text,
            mesh_name="MainArea",
            strict_refinement_containment=True,
        )

        assert result.base_cell_spacing == 100.0
        assert result.inward_buffer_distance == 100.0
        assert result.checked_counts == {
            "breakline": 3,
            "refinement_region": 1,
            "structure": 2,
        }
        assert not result.ok
        assert len(result.violations) == 4
        assert {
            (item.feature_type, item.feature_name)
            for item in result.violations
        } == {
            ("breakline", "crossing"),
            ("breakline", "outside"),
            ("refinement_region", "margin-region"),
            ("structure", "crossing-connection"),
        }
        assert all(
            item.reason == "outside_one_cell_inward_buffer"
            for item in result.violations
        )
        evidence = result.to_dict()
        assert evidence["violation_count"] == 4
        assert evidence["ok"] is False
        assert all(not hasattr(value, "geom_type") for value in evidence.values())

    def test_breaklines_of_other_areas_are_not_audited(self, tmp_path):
        # Breaklines are geometry-wide; one disjoint from this perimeter belongs
        # to another 2D area (multi-area HEC example geometries).
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            breaklines=[
                ("inside", [(200.0, 200.0), (800.0, 800.0)]),
                ("other-area", [(2000.0, 2000.0), (2500.0, 2600.0)]),
            ],
        )

        result = GeomMesh.audit_domain_containment(geom_text, mesh_name="MainArea")

        assert result.ok, result.violations
        assert result.checked_counts["breakline"] == 1

    def test_boundary_connections_are_opt_in(self, tmp_path):
        structures = [
            ("perimeter-connection", [(0.0, 200.0), (0.0, 800.0)], "Connection", "MainArea", ""),
            ("far-connection", [(1500.0, 200.0), (1500.0, 800.0)], "Connection", "MainArea", ""),
            ("perimeter-lateral", [(1000.0, 200.0), (1000.0, 800.0)], "Lateral", "MainArea", ""),
        ]
        geom_text, _hdf_path = _write_containment_fixture(tmp_path, structures=structures)

        default = GeomMesh.audit_domain_containment(geom_text, mesh_name="MainArea")
        assert {v.feature_name for v in default.violations} == {
            "perimeter-connection",
            "far-connection",
            "perimeter-lateral",
        }

        allowed = GeomMesh.audit_domain_containment(
            geom_text, mesh_name="MainArea", allow_boundary_connections=True
        )
        reasons = {v.feature_name: v.reason for v in allowed.violations}
        assert reasons == {
            "far-connection": "outside_one_cell_boundary_band",
            "perimeter-lateral": "outside_one_cell_inward_buffer",
        }

    def test_boundary_connection_option_does_not_shift_positional_arguments(self):
        import inspect

        # New options are appended in order, so existing positional calls keep
        # their meaning: allow_boundary_connections, then max_midpoint_attempts
        # (#852), then premesh_policy, then preprocess_timeout (#808), then
        # native_seed_removal_budget (#809).
        tails = {
            GeomMesh.audit_domain_containment: ["allow_boundary_connections"],
            GeomMesh.generate: [
                "allow_boundary_connections", "max_midpoint_attempts", "premesh_policy",
                "preprocess_timeout", "native_seed_removal_budget",
            ],
            GeomMesh.generate_all: [
                "allow_boundary_connections", "max_midpoint_attempts", "premesh_policy",
                "preprocess_timeout", "native_seed_removal_budget",
            ],
        }
        for fn, tail in tails.items():
            names = list(inspect.signature(fn).parameters)
            assert names[-len(tail):] == tail, fn.__name__

    def test_boundary_condition_lines_do_not_fail_mesh_feature_gate(self, tmp_path):
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            bc_lines=[
                (
                    "external-bc",
                    [(-500.0, 0.0), (-500.0, 1000.0)],
                    "MainArea",
                    "External",
                )
            ],
        )

        result = GeomMesh.audit_domain_containment(geom_text)

        assert result.ok
        assert result.checked_counts == {
            "breakline": 0,
            "refinement_region": 0,
            "structure": 0,
        }

    def test_generate_clips_breakline_before_loading_native_mesher(self, monkeypatch, tmp_path):
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            breaklines=[("too-close", [(50.0, 500.0), (500.0, 500.0)])],
        )
        loaded = []

        def stop_after_gate(hecras_dir=None):
            loaded.append(hecras_dir)
            raise RuntimeError("stop after containment gate")

        monkeypatch.setattr(
            geom_mesh_module,
            "_load_dlls",
            stop_after_gate,
        )

        result = GeomMesh.generate(geom_text, mesh_name="MainArea")

        assert not result.ok
        assert "stop after containment gate" in result.error_message
        assert result.domain_containment is not None
        assert result.domain_containment.ok
        assert result.domain_containment.checked_counts["breakline"] == 1
        assert len(loaded) == 1

    def test_one_point_breakline_of_another_area_is_not_audited(self, tmp_path):
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            breaklines=[
                ("inside", [(200.0, 500.0), (800.0, 500.0)]),
                ("other-area-stub", [(5000.0, 5000.0)]),
            ],
        )

        result = GeomMesh.audit_domain_containment(geom_text, mesh_name="MainArea")

        assert result.ok, result.violations
        assert result.checked_counts["breakline"] == 1

    def test_one_point_breakline_inside_the_area_still_fails(self, tmp_path):
        geom_text, _hdf_path = _write_containment_fixture(
            tmp_path,
            breaklines=[("inside-stub", [(500.0, 500.0)])],
        )

        result = GeomMesh.audit_domain_containment(geom_text, mesh_name="MainArea")

        assert not result.ok
        assert [(v.feature_name, v.reason) for v in result.violations] == [
            ("inside-stub", "fewer_than_two_points")
        ]

    def test_malformed_structure_collection_fails_closed(self, tmp_path):
        geom_text, hdf_path = _write_containment_fixture(tmp_path)
        with h5py.File(hdf_path, "a") as hf:
            structures = hf.create_group("Geometry/Structures")
            structures.create_dataset(
                "Attributes",
                data=np.array([(b"broken",)], dtype=np.dtype([("Name", "S32")])),
            )
            structures.create_dataset(
                "Centerline Info",
                data=np.array([[0, 2]], dtype=np.int32),
            )

        with pytest.raises(RuntimeError, match="Centerline Points"):
            GeomMesh.audit_domain_containment(geom_text)

    def test_native_zero_count_structure_group_is_empty(self, tmp_path):
        geom_text, hdf_path = _write_containment_fixture(tmp_path)
        with h5py.File(hdf_path, "a") as hf:
            structures = hf.create_group("Geometry/Structures")
            structures.attrs["Bridge/Culvert Count"] = 0
            structures.attrs["Connection Count"] = 0
            structures.attrs["Inline Structure Count"] = 0
            structures.attrs["Lateral Structure Count"] = 0

        result = GeomMesh.audit_domain_containment(geom_text)

        assert result.ok
        assert result.checked_counts["structure"] == 0

    @pytest.mark.synthetic_hdf_layout
    def test_native_multipart_collection_accepts_absolute_part_indexes(self, tmp_path):
        _geom_text, hdf_path = _write_containment_fixture(tmp_path)
        with h5py.File(hdf_path, "a") as hf:
            group = hf.create_group("Geometry/2D Flow Area Break Lines")
            group.create_dataset(
                "Attributes",
                data=np.array(
                    [(b"single",), (b"multipart",)],
                    dtype=np.dtype([("Name", "S32")]),
                ),
            )
            group.create_dataset(
                "Polyline Info",
                data=np.array([[0, 2, 0, 1], [2, 4, 1, 2]], dtype=np.int32),
            )
            group.create_dataset(
                "Polyline Parts",
                # The multipart feature uses absolute offsets 2 and 4.
                data=np.array([[0, 2], [2, 2], [4, 2]], dtype=np.int32),
            )
            group.create_dataset(
                "Polyline Points",
                data=np.array(
                    [
                        [200.0, 200.0],
                        [300.0, 300.0],
                        [200.0, 400.0],
                        [300.0, 400.0],
                        [600.0, 700.0],
                        [700.0, 700.0],
                    ],
                    dtype=np.float64,
                ),
            )

        with h5py.File(hdf_path, "r") as hf:
            features = geom_mesh_module._hdf_polyline_features(
                hf,
                "Geometry/2D Flow Area Break Lines",
            )

        multipart = features[1]["geometry"]
        assert multipart.geom_type == "MultiLineString"
        assert len(multipart.geoms) == 2
        assert list(multipart.geoms[0].coords)[0] == (200.0, 400.0)
        assert list(multipart.geoms[1].coords)[0] == (600.0, 700.0)


class TestGeometryAssociation:
    """Test geometry HDF association API."""

    def _make_geometry_hdf(self, tmp_path):
        hdf_path = tmp_path / "test.g01.hdf"
        with h5py.File(str(hdf_path), "w") as hf:
            hf.create_group("Geometry")
        return hdf_path

    def _make_artifact(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("artifact", encoding="utf-8")
        return path

    @pytest.mark.synthetic_hdf_layout
    def test_sets_and_reads_all_association_paths(self, monkeypatch, tmp_path):
        geom_hdf_path = self._make_geometry_hdf(tmp_path)
        terrain = self._make_artifact(tmp_path / "Terrain" / "Terrain50.hdf")
        landcover = self._make_artifact(
            tmp_path / "Land Classification" / "LandCover.hdf"
        )
        infiltration = self._make_artifact(tmp_path / "Soils" / "Infiltration.hdf")
        sediment_soils = self._make_artifact(
            tmp_path / "Soils" / "Hydrologic Soil Groups.hdf"
        )

        _install_fake_rasmapper_scripting(monkeypatch)
        monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)

        result = GeomMesh.set_geometry_association(
            geom_hdf_path,
            terrain_hdf_path=terrain,
            landcover_hdf_path=landcover,
            infiltration_hdf_path=infiltration,
            sediment_soils_hdf_path=sediment_soils,
        )

        assert result == geom_hdf_path
        association = GeomMesh.get_geometry_association(geom_hdf_path)
        assert Path(association["terrain_hdf_path"]).resolve() == terrain.resolve()
        assert Path(association["landcover_hdf_path"]).resolve() == landcover.resolve()
        assert Path(association["infiltration_hdf_path"]).resolve() == infiltration.resolve()
        assert (
            Path(association["sediment_soils_hdf_path"]).resolve()
            == sediment_soils.resolve()
        )
        assert association["terrain_layer_name"] == "Terrain50"
        assert association["landcover_layer_name"] == "LandCover"
        assert association["infiltration_layer_name"] == "Infiltration"
        assert association["sediment_soils_layer_name"] == "Hydrologic Soil Groups"
        assert association["si_units"] == "False"

    def test_requires_at_least_one_association_path(self, tmp_path):
        geom_hdf_path = self._make_geometry_hdf(tmp_path)

        with pytest.raises(ValueError, match="at least one"):
            GeomMesh.set_geometry_association(geom_hdf_path)

    def test_rejects_missing_association_artifact(self, monkeypatch, tmp_path):
        geom_hdf_path = self._make_geometry_hdf(tmp_path)
        missing_terrain = tmp_path / "Terrain" / "Missing.hdf"
        monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)

        with pytest.raises(FileNotFoundError, match="terrain_hdf_path"):
            GeomMesh.set_geometry_association(
                geom_hdf_path,
                terrain_hdf_path=missing_terrain,
            )

    @pytest.mark.synthetic_hdf_layout
    def test_partial_update_preserves_omitted_association(
        self,
        monkeypatch,
        tmp_path,
    ):
        geom_hdf_path = self._make_geometry_hdf(tmp_path)
        terrain = self._make_artifact(tmp_path / "Terrain" / "Terrain50.hdf")
        landcover_a = self._make_artifact(
            tmp_path / "Land Classification" / "LandCoverA.hdf"
        )
        landcover_b = self._make_artifact(
            tmp_path / "Land Classification" / "LandCoverB.hdf"
        )
        _install_fake_rasmapper_scripting(monkeypatch)
        monkeypatch.setattr(
            geom_mesh_module,
            "_load_dlls",
            lambda hecras_dir=None: None,
        )

        GeomMesh.set_geometry_association(
            geom_hdf_path,
            terrain_hdf_path=terrain,
            landcover_hdf_path=landcover_a,
        )
        GeomMesh.set_geometry_association(
            geom_hdf_path,
            landcover_hdf_path=landcover_b,
        )

        association = GeomMesh.get_geometry_association(geom_hdf_path)
        assert Path(association["terrain_hdf_path"]).resolve() == terrain.resolve()
        assert (
            Path(association["landcover_hdf_path"]).resolve()
            == landcover_b.resolve()
        )


class TestDetectBcConflicts:
    """BC conflict detection on HDFs in the layout HEC-RAS writes."""

    @pytest.mark.synthetic_hdf_layout
    def test_detects_shared_perimeter_faces(self, bc_conflict_hdf):
        conflicts = GeomMesh.detect_bc_conflicts(str(bc_conflict_hdf), cell_size=50.0)
        assert [c.face_id for c in conflicts] == [0, 3]
        for conflict in conflicts:
            assert conflict.flow_area_name == "MainArea"
            assert conflict.bc_names == ["NormDepth1", "USInflow1"]
            assert conflict.bc_types == ["External", "External"]

    @pytest.mark.synthetic_hdf_layout
    def test_interior_face_is_not_a_perimeter_face(self, bc_conflict_hdf):
        # Face 2 joins physical cells 0 and 1 and lies on both lines.
        conflicts = GeomMesh.detect_bc_conflicts(str(bc_conflict_hdf), cell_size=50.0)
        assert 2 not in [c.face_id for c in conflicts]

    @pytest.mark.synthetic_hdf_layout
    def test_uses_faces_perimeter_values(self, bc_conflict_hdf):
        # Face 3's straight chord is 40 units from both lines; only its
        # Faces Perimeter Values point reaches them.
        conflicts = GeomMesh.detect_bc_conflicts(str(bc_conflict_hdf), cell_size=50.0)
        assert 3 in [c.face_id for c in conflicts]

    @pytest.mark.synthetic_hdf_layout
    def test_identifies_normal_depth_bc_from_plan_event_conditions(self, bc_conflict_hdf):
        conflicts = GeomMesh.detect_bc_conflicts(str(bc_conflict_hdf), cell_size=50.0)
        assert conflicts[0].normal_depth_bc == "NormDepth1"

    @pytest.mark.synthetic_hdf_layout
    def test_geometry_hdf_has_no_hydraulic_bc_type(self, bc_conflict_geom_hdf):
        conflicts = GeomMesh.detect_bc_conflicts(str(bc_conflict_geom_hdf), cell_size=50.0)
        assert [c.face_id for c in conflicts] == [0, 3]
        assert all(c.normal_depth_bc is None for c in conflicts)

    @pytest.mark.synthetic_hdf_layout
    def test_detects_conflicts_in_later_flow_area(self, multi_area_bc_conflict_hdf):
        conflicts = GeomMesh.detect_bc_conflicts(
            str(multi_area_bc_conflict_hdf), cell_size=50.0
        )
        assert len(conflicts) == 1
        assert conflicts[0].face_id == 0
        assert conflicts[0].flow_area_name == "Area2"
        assert conflicts[0].normal_depth_bc == "NormDepth2"
        assert conflicts[0].bc_names == ["NormDepth2", "USInflow2"]

    def test_hdf_without_bc_lines_has_no_conflicts(self, tmp_path):
        path = tmp_path / "empty.g01.hdf"
        with h5py.File(str(path), "w") as hf:
            hf.create_group("Geometry/2D Flow Areas")
        assert GeomMesh.detect_bc_conflicts(str(path), cell_size=50.0) == []


class TestFixBcConflicts:
    """BC conflict repair.

    ``fix_bc_conflicts`` still reads and writes per-area
    ``2D Flow Areas/<area>/BC Lines/<name>/Coordinates`` groups, which HEC-RAS
    does not write; these fixtures keep that layout so its trimming logic stays
    covered. Its re-checks use its own dry run.
    """

    @pytest.mark.synthetic_hdf_layout
    def test_trims_normal_depth_bc_and_updates_per_area_group(self, legacy_bc_conflict_hdf):
        result = GeomMesh.fix_bc_conflicts(str(legacy_bc_conflict_hdf), cell_size=50.0)
        assert result.conflicts_found == 1
        assert result.conflicts_fixed == 1
        assert result.modified_hdf is True

        with h5py.File(str(legacy_bc_conflict_hdf), "r") as hf:
            coords = hf["Geometry/2D Flow Areas/MainArea/BC Lines/NormDepth1/Coordinates"][:]
            assert len(coords) < 3

        recheck = GeomMesh.fix_bc_conflicts(
            str(legacy_bc_conflict_hdf), cell_size=50.0, dry_run=True
        )
        assert recheck.conflicts_found == 0

    @pytest.mark.synthetic_hdf_layout
    def test_dry_run_no_modification(self, legacy_bc_conflict_hdf):
        result = GeomMesh.fix_bc_conflicts(
            str(legacy_bc_conflict_hdf), cell_size=50.0, dry_run=True
        )
        assert result.modified_hdf is False
        assert result.conflicts_found == 1

    @pytest.mark.synthetic_hdf_layout
    def test_repairs_only_conflicted_later_flow_area(self, legacy_multi_area_bc_conflict_hdf):
        path = str(legacy_multi_area_bc_conflict_hdf)
        with h5py.File(path, "r") as hf:
            before_area1 = hf["Geometry/2D Flow Areas/Area1/BC Lines/UpstreamOnly/Coordinates"][:]
            before_area2 = hf["Geometry/2D Flow Areas/Area2/BC Lines/NormDepth2/Coordinates"][:]

        result = GeomMesh.fix_bc_conflicts(path, cell_size=50.0)

        assert result.conflicts_found == 1
        assert result.conflicts_fixed == 1
        assert result.modified_hdf is True
        assert result.trims[0][0].startswith("Area2/")

        with h5py.File(path, "r") as hf:
            after_area1 = hf["Geometry/2D Flow Areas/Area1/BC Lines/UpstreamOnly/Coordinates"][:]
            after_area2 = hf["Geometry/2D Flow Areas/Area2/BC Lines/NormDepth2/Coordinates"][:]

        assert np.array_equal(before_area1, after_area1)
        assert len(after_area2) < len(before_area2)
        assert GeomMesh.fix_bc_conflicts(path, cell_size=50.0, dry_run=True).conflicts_found == 0


class TestRasMapperLibVersionCompat:
    """RasMapperLib signatures that changed between HEC-RAS 6.0 and 6.6."""

    @pytest.mark.parametrize("parameter_count", [4, 6, 7])
    def test_regenerate_mesh_points_activates_every_refinement_region(
        self, monkeypatch, parameter_count
    ):
        class FakeNetList(list):
            @classmethod
            def __class_getitem__(cls, _item):
                return cls

            def Add(self, value):
                self.append(value)

        class FakeArray:
            @classmethod
            def __class_getitem__(cls, _item):
                return lambda values: values

        system = types.ModuleType("System")
        system.Int32 = int
        system.Object = object
        system.Array = FakeArray
        reflection = types.ModuleType("System.Reflection")
        reflection.BindingFlags = type(
            "BindingFlags", (), {"Instance": 1, "NonPublic": 2}
        )
        collections = types.ModuleType("System.Collections")
        generic = types.ModuleType("System.Collections.Generic")
        generic.List = FakeNetList
        monkeypatch.setitem(sys.modules, "System", system)
        monkeypatch.setitem(sys.modules, "System.Reflection", reflection)
        monkeypatch.setitem(sys.modules, "System.Collections", collections)
        monkeypatch.setitem(sys.modules, "System.Collections.Generic", generic)

        captured = {}

        class Method:
            @staticmethod
            def GetParameters():
                return [object()] * parameter_count

            def Invoke(self, _target, args):
                captured["args"] = args

        class PointGenerator:
            def __init__(self, _geometry):
                pass

            def GetType(self):
                return MagicMock(GetMethod=MagicMock(return_value=Method()))

        mesh_points = MagicMock()
        mesh_points.PointMCount.return_value = 2
        mesh_points.PointM.side_effect = [
            MockPointM(1.0, 2.0),
            MockPointM(3.0, 4.0),
        ]
        geometry = MagicMock()
        geometry.D2FlowArea.FeatureCount.return_value = 1
        geometry.D2FlowArea.Geometry.MeshPoints = types.SimpleNamespace(
            GetMeshEditingPoints=lambda: mesh_points
        )
        geometry.MeshPerimeters.GetDevelopmentTin.return_value.ContainsPoint.return_value = True
        # This test isolates overload/region argument compatibility; point-layer
        # normalization is covered by the multi-area regeneration regressions.
        monkeypatch.setattr(geom_mesh_module, "_replace_area_points", lambda *args: 0)
        geometry.BreakLines.FeatureCount.return_value = 2
        geometry.SA2DStructures.FeatureCount.return_value = 0
        geometry.MeshRegions.FeatureCount.return_value = 3

        seeds = geom_mesh_module._generate_seeds_via_net(
            "fixture.g01.hdf",
            {
                "RASGeometry": lambda _path: geometry,
                "PointGenerator": PointGenerator,
                "PointMs": MockPointMs,
            },
        )

        assert list(captured["args"][0]) == [0, 1]
        assert list(captured["args"][1]) == [0, 1, 2]
        assert list(captured["args"][2]) == [0]
        assert list(captured["args"][3]) == [0]
        assert len(captured["args"]) == parameter_count
        assert seeds.Count == 2

    @staticmethod
    def _fake_clr(monkeypatch, ctor_param_types):
        def ctor(types_):
            params = [
                types.SimpleNamespace(ParameterType=types.SimpleNamespace(Name=t))
                for t in types_
            ]
            return types.SimpleNamespace(GetParameters=lambda: params)

        clr_type = types.SimpleNamespace(
            GetConstructors=lambda: [ctor(t) for t in ctor_param_types]
        )
        monkeypatch.setitem(
            sys.modules, "clr", types.SimpleNamespace(GetClrType=lambda cls: clr_type)
        )

    def test_compute_mesh_passes_ratio_from_hec_ras_66(self):
        calls = []
        ns = {"MeshFV2D": lambda *args: calls.append(args), "_meshfv2d_takes_ratio": True}

        geom_mesh_module._compute_mesh("perim", "seeds", "bl", 0.1, ns)

        assert calls == [("perim", "seeds", "bl", None, 0.1)]

    def test_compute_mesh_omits_ratio_before_hec_ras_66(self):
        calls = []
        ns = {"MeshFV2D": lambda *args: calls.append(args), "_meshfv2d_takes_ratio": False}

        geom_mesh_module._compute_mesh("perim", "seeds", "bl", 0.1, ns)

        assert calls == [("perim", "seeds", "bl", None)]

    @pytest.mark.parametrize(
        ("ctor_param_types", "expected"),
        [
            ([["String", "String", "ProgressReporter"],
              ["Polygon", "IPoints", "Polyline", "ProgressReporter", "Double"]], True),
            ([["String", "String", "ProgressReporter"],
              ["Polygon", "IPoints", "Polyline", "ProgressReporter"]], False),
        ],
    )
    def test_ratio_support_detected_from_constructors(
        self, monkeypatch, ctor_param_types, expected
    ):
        self._fake_clr(monkeypatch, ctor_param_types)
        ns = {"MeshFV2D": object()}

        assert geom_mesh_module._meshfv2d_takes_min_face_ratio(ns) is expected
        assert ns["_meshfv2d_takes_ratio"] is expected

    def test_ratio_support_assumes_66_form_when_uninspectable(self, monkeypatch):
        def boom(cls):
            raise RuntimeError("no CLR")

        monkeypatch.setitem(sys.modules, "clr", types.SimpleNamespace(GetClrType=boom))

        assert geom_mesh_module._meshfv2d_takes_min_face_ratio({"MeshFV2D": object()}) is True

    def test_compute_property_tables_falls_back_to_three_argument_form(
        self, monkeypatch, tmp_path, caplog
    ):
        calls = []

        class FakeD2FlowArea:
            def FeatureCount(self):
                return 1

            def GetFeatureName(self, fid):
                return "Area 1"

            def CreatePropertyTables(self, *args):
                calls.append(len(args))
                if len(args) == 4:  # HEC-RAS 6.0-6.2 have no perTaskReporters
                    raise TypeError("No method matches given arguments")
                return True

        fake_geom = types.SimpleNamespace(D2FlowArea=FakeD2FlowArea(), Terrain=object())
        text_path = tmp_path / "model.g01"
        monkeypatch.setattr(geom_mesh_module, "_resolve_geom_text_path", lambda *a, **k: text_path)
        monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda *a, **k: None)
        monkeypatch.setattr(
            geom_mesh_module, "_ensure_hdf", lambda *a, **k: tmp_path / "model.g01.hdf"
        )
        monkeypatch.setattr(
            geom_mesh_module, "_imports", lambda: {"RASGeometry": lambda path: fake_geom}
        )

        with caplog.at_level(logging.WARNING):
            assert GeomMesh.compute_property_tables("01") is True
        assert calls == [4, 3]
        assert "Property-table completion alone does not prove" in caplog.text


class TestSaveMesh:
    """_save_mesh() must hold RASMapper's reload suppressor across the save (#361)."""

    @pytest.fixture
    def fake_net(self, monkeypatch):
        events = []

        class FeatureLayer:
            def __init__(self, name):
                self.name = name

        class MultiLayerReloadSuppressor:
            def __init__(self, layers):
                events.append(("suppress", [layer.name for layer in layers]))

            def Dispose(self):
                events.append(("release",))

        class NetList(list):
            def __class_getitem__(cls, item):
                return cls

            def Add(self, value):
                self.append(value)

        fake_rasmapper = types.ModuleType("RasMapperLib")
        fake_rasmapper.FeatureLayer = FeatureLayer
        fake_rasmapper.MultiLayerReloadSuppressor = MultiLayerReloadSuppressor
        fake_generic = types.ModuleType("System.Collections.Generic")
        fake_generic.List = NetList
        monkeypatch.setitem(sys.modules, "RasMapperLib", fake_rasmapper)
        monkeypatch.setitem(sys.modules, "System.Collections.Generic", fake_generic)

        d2fa = MagicMock()
        for method in ("SetMeshHasBeenRecomputed", "SetFeature", "SetMeshUpToDate"):
            getattr(d2fa, method).side_effect = (
                lambda *args, _m=method: events.append((_m,))
            )
        geom = MagicMock()
        geom.Layers = [FeatureLayer("D2FlowArea"), object(), FeatureLayer("BreakLines")]
        geom.Save.side_effect = lambda: events.append(("Save",))
        return events, geom, d2fa

    def test_save_runs_inside_reload_suppressor(self, fake_net):
        events, geom, d2fa = fake_net

        geom_mesh_module._save_mesh(geom, d2fa, 0, object(), {})

        assert events == [
            ("suppress", ["D2FlowArea", "BreakLines"]),
            ("SetMeshHasBeenRecomputed",),
            ("SetFeature",),
            ("SetMeshUpToDate",),
            ("Save",),
            ("release",),
        ]

    def test_suppressor_released_when_save_raises(self, fake_net):
        events, geom, d2fa = fake_net
        geom.Save.side_effect = RuntimeError("save failed")

        with pytest.raises(RuntimeError, match="save failed"):
            geom_mesh_module._save_mesh(geom, d2fa, 0, object(), {})

        assert events[-1] == ("release",)


class TestGenerate:
    """Test generate() normalization and persistence semantics."""

    def test_safe_cell_count_handles_rasmapper_null_mesh(self):
        assert _safe_non_virtual_cell_count(FakeMeshWithUnavailableCellCount()) is None

    def test_dedupe_seed_points_removes_duplicate_coordinates(self):
        seeds = MockPointMs()
        seeds.Add(MockPointM(1.0, 2.0))
        seeds.Add(MockPointM(1.0, 2.0))
        seeds.Add(MockPointM(3.0, 4.0))

        deduped, removed = _dedupe_seed_points(
            seeds,
            {"PointMs": MockPointMs},
            tolerance=1e-6,
        )

        assert removed == 1
        assert deduped.Count == 2
        assert [(deduped[i].X, deduped[i].Y) for i in range(deduped.Count)] == [
            (1.0, 2.0),
            (3.0, 4.0),
        ]

    def test_bad_seed_indexes_filter_to_seed_range(self):
        indexes = _bad_seed_indexes(FakeMeshWithBadIndexes([-1, 0, 2, 10]), 3)
        assert indexes == {0, 2}

    def test_remove_seed_indexes_preserves_order(self):
        seeds = MockPointMs()
        seeds.Add(MockPointM(1.0, 1.0))
        seeds.Add(MockPointM(2.0, 2.0))
        seeds.Add(MockPointM(3.0, 3.0))

        filtered, removed = _remove_seed_indexes(seeds, {1}, {"PointMs": MockPointMs})

        assert removed == 1
        assert [(filtered[i].X, filtered[i].Y) for i in range(filtered.Count)] == [
            (1.0, 1.0),
            (3.0, 3.0),
        ]

    def test_seed_outside_filter_preserves_exact_perimeter(self):
        seeds = MockPointMs()
        seeds.Add(MockPointM(5.0, 5.0))
        seeds.Add(MockPointM(10.0, 5.0))
        seeds.Add(MockPointM(10.1, 5.0))
        perimeter = MockPolygon(
            [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        )

        assert _seed_indexes_outside_perimeter(seeds, perimeter) == {2}

    def test_defaults_persist_geometry_with_existing_hdf(self, monkeypatch, breakline_geom_text):
        captured = _mock_generate_success(
            monkeypatch,
            breakline_geom_text,
            has_breaklines=True,
        )

        result = GeomMesh.generate(breakline_geom_text)

        assert result.ok
        assert result.status == "complete"
        assert result.operation == "mesh_generation"
        assert result.geom_hdf_path
        assert Path(result.geom_hdf_path).exists()
        assert captured["cell_size"] == pytest.approx(50.0)

        text = breakline_geom_text.read_text(encoding="utf-8")
        assert "Storage Area Point Generation Data=,,50.000000,50.000000" in text
        assert "BreakLine CellSize Min=50.000000" in text
        assert "BreakLine CellSize Max=200.000000" in text
        assert "Storage Area 2D Points= 2 " in text

    def test_generate_internal_progress_logs_debug_not_info(
        self, monkeypatch, breakline_geom_text, caplog
    ):
        _mock_generate_success(
            monkeypatch,
            breakline_geom_text,
            has_breaklines=True,
        )

        with caplog.at_level(logging.DEBUG, logger="ras_commander.geom.GeomMesh"):
            result = GeomMesh.generate(breakline_geom_text)

        assert result.ok
        records = [
            record
            for record in caplog.records
            if record.name == "ras_commander.geom.GeomMesh"
        ]
        info_messages = [
            record.getMessage() for record in records if record.levelno == logging.INFO
        ]
        debug_messages = [
            record.getMessage() for record in records if record.levelno == logging.DEBUG
        ]

        assert any("[MainArea] Mesh complete:" in message for message in info_messages)
        noisy_details = (
            "Auto-detected cell size",
            "PointGenerator.GeneratePoints",
            "Text seeds patched",
        )
        assert not any(
            detail in message
            for message in info_messages
            for detail in noisy_details
        )
        assert any(
            "Auto-detected cell size" in message for message in debug_messages
        )
        assert any(
            "PointGenerator.GeneratePoints" in message for message in debug_messages
        )

    def test_accepts_breakline_spacing_override(self, monkeypatch, breakline_geom_text):
        _mock_generate_success(
            monkeypatch,
            breakline_geom_text,
            has_breaklines=True,
        )

        result = GeomMesh.generate(
            breakline_geom_text,
            bl_spacing_near=75.0,
            bl_spacing_far=125.0,
        )

        assert result.ok

        text = breakline_geom_text.read_text(encoding="utf-8")
        assert "BreakLine CellSize Min=75.000000" in text
        assert "BreakLine CellSize Max=125.000000" in text

    def test_short_segment_suggestion_preserves_authored_perimeter(
        self, monkeypatch, breakline_geom_text
    ):
        captured = _mock_generate_success(
            monkeypatch,
            breakline_geom_text,
            has_breaklines=True,
        )

        feature_names = ["MainArea", "SecondaryArea"]
        polygons = {
            0: MockPolygon([(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]),
            1: MockPolygon([(200.0, 0.0), (300.0, 0.0), (300.0, 100.0), (200.0, 100.0)]),
        }
        geom = captured["geom"]
        geom.D2FlowArea.FeatureCount.return_value = 2
        geom.D2FlowArea.GetFeatureName.side_effect = lambda fid: feature_names[fid]
        geom.D2FlowArea.GetFeatureByName.side_effect = (
            lambda name: feature_names.index(name) if name in feature_names else -1
        )
        geom.D2FlowArea.Geometry.MeshPerimeters.Polygon.side_effect = (
            lambda fid: polygons[fid]
        )

        seed_calls = []

        def fake_generate_seeds_via_net(hdf_path, ns, fid=0):
            seed_calls.append(fid)
            points = MockPointMs()
            points.Add(MockPointM(225.0, 25.0))
            points.Add(MockPointM(275.0, 75.0))
            return points

        monkeypatch.setattr(
            geom_mesh_module,
            "_generate_seeds_via_net",
            fake_generate_seeds_via_net,
        )
        monkeypatch.setattr(
            geom_mesh_module,
            "_remove_short_perimeter_segments",
            lambda perim, min_length, ns: MockPolygon(
                [(200.0, 0.0), (300.0, 0.0), (300.0, 100.0)]
            ),
        )
        monkeypatch.setattr(
            geom_mesh_module,
            "_set_point_generation_data",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            geom_mesh_module,
            "_patch_text_seeds",
            lambda *args, **kwargs: None,
        )

        result = GeomMesh.generate(breakline_geom_text, mesh_index=1)

        assert result.ok is True
        assert result.status == "complete"
        assert result.fixes_applied == []
        assert seed_calls == [1]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"bl_spacing_near": 0.0},
            {"bl_spacing_far": -25.0},
        ],
    )
    def test_rejects_nonpositive_breakline_spacing(self, monkeypatch, breakline_geom_text, kwargs):
        monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)
        monkeypatch.setattr(geom_mesh_module, "_imports", lambda: {})

        with pytest.raises(ValueError, match="must be greater than 0.0"):
            GeomMesh.generate(breakline_geom_text, **kwargs)

    def test_does_not_report_complete_when_geometry_hdf_missing(
        self, monkeypatch, breakline_geom_text
    ):
        monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)
        monkeypatch.setattr(geom_mesh_module, "_imports", lambda: {})

        result = GeomMesh.generate(breakline_geom_text)

        assert result.ok is False
        assert result.status == "exception"
        assert "Compiled geometry HDF is missing" in result.error_message


@pytest.mark.skipif(
    platform.system() != "Windows" or os.environ.get(HECRAS_INTEGRATION_ENV) != "1",
    reason="Requires Windows, HEC-RAS, and explicit opt-in integration execution",
)
def test_generate_smoke_persists_real_geometry(tmp_path):
    source_project = repo_root / "example_projects" / "BaldEagleCrkMulti2D"
    project_copy = tmp_path / "BaldEagleCrkMulti2D"
    shutil.copytree(source_project, project_copy)

    geom_text_path = project_copy / "BaldEagleDamBrk.g01"
    start_text_mtime = geom_text_path.stat().st_mtime
    start_hdf_path = geom_text_path.with_suffix(geom_text_path.suffix + ".hdf")
    start_hdf_mtime = start_hdf_path.stat().st_mtime if start_hdf_path.exists() else None

    result = GeomMesh.generate(geom_text_path, mesh_index=0)

    assert result.ok
    assert result.geom_hdf_path
    compiled_hdf_path = Path(result.geom_hdf_path)
    assert compiled_hdf_path.exists()
    assert geom_text_path.stat().st_mtime >= start_text_mtime
    if start_hdf_mtime is not None:
        assert compiled_hdf_path.stat().st_mtime >= start_hdf_mtime


@pytest.mark.integration
@pytest.mark.destructive_copy
@pytest.mark.slow
@pytest.mark.skipif(
    platform.system() != "Windows" or os.environ.get(HECRAS_INTEGRATION_ENV) != "1",
    reason="Requires Windows, HEC-RAS, and explicit opt-in integration execution",
)
@pytest.mark.parametrize(
    "use_rasmapper",
    [True, False],
    ids=["product_layer", "native_schema_fallback"],
)
def test_refinement_region_changes_density_on_rasexamples_chippewa(
    tmp_path, use_rasmapper
):
    """Region-only A/B gate against a disposable real RasExamples project."""
    from shapely.geometry import Point, Polygon, box

    from ras_commander import RasExamples, init_ras_project

    hecras_dir = Path(
        os.environ.get(
            "RAS_COMMANDER_HECRAS_DIR",
            r"C:\Program Files (x86)\HEC\HEC-RAS\6.6",
        )
    )
    ras_exe = hecras_dir / "Ras.exe"
    if not ras_exe.is_file():
        pytest.skip(f"HEC-RAS executable not found: {ras_exe}")

    project = RasExamples.extract_project(
        "Chippewa_2D",
        output_path=tmp_path,
        suffix=f"pytest_refinement_region_{use_rasmapper}",
    )
    ras = init_ras_project(
        project,
        ras_exe,
        hide_intro=True,
        accept_tcu=True,
    )
    geom_path = Path(
        ras.geom_df.loc[ras.geom_df["geom_number"] == "01"].iloc[0]["full_path"]
    )
    hdf_path = Path(str(geom_path) + ".hdf")
    mesh_name = "Perimeter 1"
    base_spacing = 200.0
    region_spacing = 40.0

    base = GeomMesh.generate(
        geom_path,
        mesh_name=mesh_name,
        cell_size=base_spacing,
        hecras_dir=hecras_dir,
        ras_object=ras,
        recompile_via_rasexe=True,
    )
    assert base.ok
    with h5py.File(str(hdf_path), "r") as hf:
        area = hf[f"Geometry/2D Flow Areas/{mesh_name}"]
        perimeter = Polygon(np.asarray(area["Perimeter"][:, :2], dtype=float))
        base_centers = np.asarray(
            area["Cells Center Coordinate"][:, :2], dtype=float
        )

    admissible = perimeter.buffer(-base_spacing)
    region = None
    for x, y in base_centers:
        candidate = box(x - 800.0, y - 800.0, x + 800.0, y + 800.0)
        if admissible.contains(candidate):
            region = candidate
            break
    assert region is not None, "Chippewa fixture has no 1,600-ft interior square"

    fid = GeomMesh.add_refinement_region(
        geom_path,
        list(region.exterior.coords),
        spacing_dx=region_spacing,
        name="pytest_refinement_region",
        hecras_dir=hecras_dir,
        ras_object=ras,
        use_rasmapper=use_rasmapper,
    )
    assert fid == 0
    product_regions = geom_mesh_module._mapper_refinement_regions(
        hdf_path, hecras_dir
    )
    assert product_regions == [
        {
            "fid": 0,
            "name": "pytest_refinement_region",
            "spacing_dx": pytest.approx(region_spacing),
            "spacing_dy": pytest.approx(region_spacing),
            "point_count": 5,
        }
    ]

    refined = GeomMesh.generate(
        geom_path,
        mesh_name=mesh_name,
        cell_size=base_spacing,
        hecras_dir=hecras_dir,
        ras_object=ras,
        recompile_via_rasexe=True,
    )
    assert refined.ok
    assert refined.cell_count > base.cell_count * 4
    with h5py.File(str(hdf_path), "r") as hf:
        centers = np.asarray(
            hf[f"Geometry/2D Flow Areas/{mesh_name}/Cells Center Coordinate"][:, :2],
            dtype=float,
        )
    inside_mask = np.asarray([region.contains(Point(xy)) for xy in centers])
    inside = centers[inside_mask]
    outside = centers[~inside_mask]

    def median_nn(points):
        offsets = points[:, None, :] - points[None, :, :]
        distances = np.sqrt(np.sum(offsets * offsets, axis=2))
        np.fill_diagonal(distances, np.inf)
        return float(np.median(distances.min(axis=1)))

    inside_spacing = median_nn(inside)
    outside_spacing = median_nn(outside)
    assert len(inside) >= 1000
    assert inside_spacing == pytest.approx(region_spacing, abs=1.0)
    assert outside_spacing > inside_spacing * 2


# ── Fixtures for name management / refinement region tests ──────────


@pytest.fixture
def named_breakline_geom(tmp_path):
    """Geometry with 3 named breaklines (including a duplicate pair)."""
    geom_text = tmp_path / "named.g01"
    geom_text.write_text(
        "Geom Title=NameTest\n"
        "Storage Area=MainArea\n"
        "Storage Area Point Generation Data=,,100.000000,100.000000\n"
        "BreakLine Name=River\n"
        "BreakLine CellSize Min=10.000000\n"
        "BreakLine CellSize Max=50.000000\n"
        "BreakLine Near Repeats=1\n"
        "BreakLine Protection Radius=0\n"
        "BreakLine Polyline= 2 \n"
        "     0.0  0.0\n"
        "     100.0  100.0\n"
        "BreakLine Name=River\n"
        "BreakLine CellSize Min=20.000000\n"
        "BreakLine CellSize Max=80.000000\n"
        "BreakLine Near Repeats=2\n"
        "BreakLine Protection Radius=1\n"
        "BreakLine Polyline= 2 \n"
        "     0.0  50.0\n"
        "     100.0  150.0\n"
        "BreakLine Name=\n"
        "BreakLine CellSize Min=15.000000\n"
        "BreakLine CellSize Max=60.000000\n"
        "BreakLine Near Repeats=1\n"
        "BreakLine Protection Radius=0\n"
        "BreakLine Polyline= 2 \n"
        "     0.0  100.0\n"
        "     100.0  200.0\n"
        "Storage Area 2D Points= 0 \n"
        "LCMann Time=0\n",
        encoding="utf-8",
    )
    return geom_text


@pytest.fixture
def refinement_region_hdf(tmp_path):
    """Synthetic HDF with 3 refinement regions (full polygon geometry)."""
    geom_text = tmp_path / "rr_test.g01"
    geom_text.write_text("Geom Title=RRTest\n", encoding="utf-8")
    hdf_path = tmp_path / "rr_test.g01.hdf"
    rr = "Geometry/2D Flow Area Refinement Regions"
    dt = np.dtype([
        ("Name", "S32"),
        ("Spacing dx", "<f4"),
        ("Spacing dy", "<f4"),
        ("Shift dx", "<f4"),
        ("Shift dy", "<f4"),
        ("Perimeter Spacing", "<f4"),
        ("Near Spacing Repeats", "<i4"),
        ("Far Spacing", "<f4"),
        ("Protection Radius", "u1"),
    ])
    data = np.array([
        (b"North", 50.0, 50.0, np.nan, np.nan, np.nan, 0, np.nan, 0),
        (b"North", 75.0, 75.0, np.nan, np.nan, np.nan, 0, np.nan, 0),
        (b"", 100.0, 100.0, np.nan, np.nan, np.nan, 0, np.nan, 0),
    ], dtype=dt)
    # Three simple square polygons (5 pts each, closed rings)
    pts0 = np.array([[0, 0], [100, 0], [100, 100], [0, 100], [0, 0]], dtype=np.float64)
    pts1 = np.array([[200, 0], [300, 0], [300, 100], [200, 100], [200, 0]], dtype=np.float64)
    pts2 = np.array([[400, 0], [500, 0], [500, 100], [400, 100], [400, 0]], dtype=np.float64)
    all_pts = np.vstack([pts0, pts1, pts2])
    info = np.array([[0, 5, 0, 1], [5, 5, 1, 1], [10, 5, 2, 1]], dtype=np.int32)
    parts = np.array([[0, 5], [0, 5], [0, 5]], dtype=np.int32)
    gzip_kw = dict(compression="gzip", compression_opts=1)
    with h5py.File(str(hdf_path), "w") as hf:
        hf.create_dataset(f"{rr}/Attributes", data=data, **gzip_kw)
        hf.create_dataset(f"{rr}/Polygon Info", data=info, **gzip_kw)
        hf.create_dataset(f"{rr}/Polygon Parts", data=parts, **gzip_kw)
        hf.create_dataset(f"{rr}/Polygon Points", data=all_pts, **gzip_kw)
        geom_mesh_module._set_refinement_region_dataset_metadata(hf, rr)
    return geom_text, hdf_path


# ── Breakline name management tests ─────────────────────────────────


class TestBreaklineNameManagement:

    def test_get_breakline_names(self, named_breakline_geom):
        names = GeomMesh.get_breakline_names(named_breakline_geom)
        assert len(names) == 3
        assert names[0] == (0, "River")
        assert names[1] == (1, "River")
        assert names[2] == (2, "")

    def test_get_breakline_spacing_returns_all_fields(self, named_breakline_geom):
        spacings = GeomMesh.get_breakline_spacing(named_breakline_geom)
        assert len(spacings) == 3
        fid, name, near, far, nr, pr = spacings[0]
        assert fid == 0
        assert name == "River"
        assert abs(near - 10.0) < 0.01
        assert abs(far - 50.0) < 0.01
        assert nr == 1
        assert pr == 0

    def test_unnamed_breakline_spacing(self, named_breakline_geom):
        spacings = GeomMesh.get_breakline_spacing(named_breakline_geom)
        fid, name, near, far, nr, pr = spacings[2]
        assert fid == 2
        assert name == ""
        assert abs(near - 15.0) < 0.01

    def test_set_name_by_fid(self, named_breakline_geom):
        GeomMesh.set_breakline_name(
            named_breakline_geom, new_name="Channel", breakline_fid=2,
        )
        names = GeomMesh.get_breakline_names(named_breakline_geom)
        assert names[2] == (2, "Channel")

    def test_set_name_rejects_duplicate_old_name(self, named_breakline_geom):
        with pytest.raises(ValueError, match="Multiple breaklines"):
            GeomMesh.set_breakline_name(
                named_breakline_geom, new_name="X", old_name="River",
            )

    def test_set_name_by_unique_old_name(self, named_breakline_geom):
        GeomMesh.set_breakline_name(
            named_breakline_geom, new_name="Renamed", breakline_fid=0,
        )
        GeomMesh.set_breakline_name(
            named_breakline_geom, new_name="UniqueRiver", old_name="River",
        )
        names = GeomMesh.get_breakline_names(named_breakline_geom)
        assert names[1] == (1, "UniqueRiver")

    def test_set_name_fid_out_of_range(self, named_breakline_geom):
        with pytest.raises(ValueError, match="not found"):
            GeomMesh.set_breakline_name(
                named_breakline_geom, new_name="X", breakline_fid=99,
            )

    def test_set_spacing_rejects_duplicate_name(self, named_breakline_geom):
        with pytest.raises(ValueError, match="Multiple breaklines"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0, breakline_name="River",
            )

    def test_set_spacing_by_fid_isolates_target(self, named_breakline_geom):
        GeomMesh.set_breakline_spacing(
            named_breakline_geom, near=99.0, far=199.0, breakline_fid=1,
        )
        spacings = GeomMesh.get_breakline_spacing(named_breakline_geom)
        assert abs(spacings[1][2] - 99.0) < 0.01
        assert abs(spacings[0][2] - 10.0) < 0.01

    def test_set_spacing_fid_out_of_range(self, named_breakline_geom):
        with pytest.raises(ValueError, match="not found"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0, breakline_fid=99,
            )

    def test_set_spacing_negative_fid(self, named_breakline_geom):
        with pytest.raises(ValueError, match="not found"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0, breakline_fid=-1,
            )

    def test_conflicting_all_breaklines_and_name(self, named_breakline_geom):
        with pytest.raises(ValueError, match="cannot be combined"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0,
                all_breaklines=True, breakline_name="River",
            )

    def test_conflicting_all_breaklines_and_fid(self, named_breakline_geom):
        with pytest.raises(ValueError, match="cannot be combined"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0,
                all_breaklines=True, breakline_fid=0,
            )

    def test_conflicting_name_and_fid(self, named_breakline_geom):
        with pytest.raises(ValueError, match="not both"):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0,
                breakline_name="River", breakline_fid=0,
            )

    def test_no_target_raises(self, named_breakline_geom):
        with pytest.raises(ValueError):
            GeomMesh.set_breakline_spacing(
                named_breakline_geom, near=50.0,
            )


# ── Refinement region tests ─────────────────────────────────────────


@pytest.fixture
def multipart_breakline_geom(tmp_path):
    """Text and compiled HDF with two single-part breaklines."""
    geom_text = tmp_path / "parts.g01"
    geom_text.write_text(
        "Geom Title=PartsTest\n"
        "BreakLine Name=Levee\n"
        "BreakLine CellSize Min=10.000000\n"
        "BreakLine CellSize Max=50.000000\n"
        "BreakLine Near Repeats=1\n"
        "BreakLine Protection Radius=0\n"
        "BreakLine Polyline= 2 \n"
        "     0.0  0.0\n"
        "     100.0  0.0\n"
        "BreakLine Name=Road\n"
        "BreakLine CellSize Min=20.000000\n"
        "BreakLine CellSize Max=80.000000\n"
        "BreakLine Near Repeats=0\n"
        "BreakLine Protection Radius=0\n"
        "BreakLine Polyline= 3 \n"
        "     0.0  50.0\n"
        "     50.0  60.0\n"
        "     100.0  50.0\n",
        encoding="utf-8",
    )
    hdf_path = tmp_path / "parts.g01.hdf"
    bl = "Geometry/2D Flow Area Break Lines"
    dt = np.dtype([
        ("Name", "S32"),
        ("Cell Spacing Near", "<f4"),
        ("Cell Spacing Far", "<f4"),
        ("Near Repeats", "<i4"),
        ("Protection Radius", "u1"),
    ])
    attrs = np.array([(b"Levee", 10, 50, 1, 0), (b"Road", 20, 80, 0, 0)], dtype=dt)
    points = np.array([[0, 0], [100, 0], [0, 50], [50, 60], [100, 50]], dtype=np.float64)
    info = np.array([[0, 2, 0, 1], [2, 3, 1, 1]], dtype=np.int32)
    parts = np.array([[0, 2], [0, 3]], dtype=np.int32)
    with h5py.File(str(hdf_path), "w") as hf:
        hf.create_dataset(f"{bl}/Attributes", data=attrs)
        hf.create_dataset(f"{bl}/Polyline Info", data=info)
        hf[f"{bl}/Polyline Info"].attrs["Feature Type"] = b"Polyline"
        hf.create_dataset(f"{bl}/Polyline Parts", data=parts)
        hf.create_dataset(f"{bl}/Polyline Points", data=points)
        hf.create_dataset("Geometry/Sentinel", data=np.array([7, 8, 9]))
    return geom_text, hdf_path


class TestMultiPartMeshFeatures:
    """Multi-part breaklines and refinement regions (RAS Mapper's HDF layout)."""

    def test_set_breakline_parts_writes_native_parts(self, multipart_breakline_geom):
        geom_text, hdf_path = multipart_breakline_geom
        text_before = geom_text.read_bytes()
        backup = GeomMesh.set_breakline_parts(
            geom_text,
            "Levee",
            [[(0, 0), (40, 0)], [(60, 0), (80, 10), (100, 0)]],
        )
        assert backup is not None and backup.is_file()
        bl = "Geometry/2D Flow Area Break Lines"
        with h5py.File(str(hdf_path), "r") as hf:
            info = hf[f"{bl}/Polyline Info"][()]
            parts = hf[f"{bl}/Polyline Parts"][()]
            points = hf[f"{bl}/Polyline Points"][()]
            names = [n.strip() for n in hf[f"{bl}/Attributes"]["Name"]]
            assert hf[f"{bl}/Polyline Info"].attrs["Feature Type"] in (b"Polyline", "Polyline")
            assert np.array_equal(hf["Geometry/Sentinel"][()], [7, 8, 9])
        assert names == [b"Levee", b"Road"]
        # Levee: 5 points in 2 parts; Road keeps its 3 points as one part.
        assert info.tolist() == [[0, 5, 0, 2], [5, 3, 2, 1]]
        assert parts.tolist() == [[0, 2], [2, 3], [0, 3]]
        assert points[:5].tolist() == [[0, 0], [40, 0], [60, 0], [80, 10], [100, 0]]
        assert points[5:].tolist() == [[0, 50], [50, 60], [100, 50]]
        # The text has no part field and stays as it was.
        assert geom_text.read_bytes() == text_before

        from ras_commander.hdf import HdfBndry

        lines = HdfBndry.get_breaklines(hdf_path)
        levee = lines.loc[lines["Name"] == "Levee", "geometry"].iloc[0]
        assert levee.geom_type == "MultiLineString"
        assert [len(g.coords) for g in levee.geoms] == [2, 3]

    def test_set_breakline_parts_preserves_legacy_global_parts_on_other_breaklines(
        self, multipart_breakline_geom
    ):
        geom_text, hdf_path = multipart_breakline_geom
        bl = "Geometry/2D Flow Area Break Lines"
        # Rewrite Road (p0=2, pn=3) with legacy global Parts offset [2, 3].
        with h5py.File(str(hdf_path), "r+") as hf:
            hf[f"{bl}/Polyline Parts"][()] = np.array([[0, 2], [2, 3]], dtype=np.int32)

        GeomMesh.set_breakline_parts(
            geom_text,
            "Levee",
            [[(0, 0), (40, 0)], [(60, 0), (80, 10), (100, 0)]],
            create_backup=False,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            info = hf[f"{bl}/Polyline Info"][()]
            parts = hf[f"{bl}/Polyline Parts"][()]
            points = hf[f"{bl}/Polyline Points"][()]
        assert info.tolist() == [[0, 5, 0, 2], [5, 3, 2, 1]]
        assert parts.tolist() == [[0, 2], [2, 3], [0, 3]]
        assert points[5:].tolist() == [[0, 50], [50, 60], [100, 50]]

        from ras_commander.hdf import HdfBndry

        lines = HdfBndry.get_breaklines(hdf_path)
        road = lines.loc[lines["Name"] == "Road", "geometry"].iloc[0]
        assert len(road.coords) == 3

    def test_set_breakline_parts_rejects_fractional_info_and_row_count_mismatch(
        self, multipart_breakline_geom
    ):
        geom_text, hdf_path = multipart_breakline_geom
        bl = "Geometry/2D Flow Area Break Lines"
        # 1) Float-valued Polyline Info with fractional offset must raise before any write.
        with h5py.File(str(hdf_path), "r+") as hf:
            del hf[f"{bl}/Polyline Info"]
            hf.create_dataset(
                f"{bl}/Polyline Info",
                data=np.array([[0.0, 2.0, 0.0, 1.0], [-0.5, 3.0, 1.0, 1.0]], dtype=np.float64),
            )
        before_frac = hdf_path.read_bytes()
        with pytest.raises(ValueError, match="finite integers"):
            GeomMesh.set_breakline_parts(geom_text, "Levee", [[(0, 0), (10, 0)]], create_backup=False)
        assert hdf_path.read_bytes() == before_frac

        # 2) Attributes vs Polyline Info row-count mismatch must raise before temp HDF copy.
        with h5py.File(str(hdf_path), "r+") as hf:
            del hf[f"{bl}/Polyline Info"]
            hf.create_dataset(f"{bl}/Polyline Info", data=np.array([[0, 2, 0, 1]], dtype=np.int32))
        before_mismatch = hdf_path.read_bytes()
        with pytest.raises(ValueError, match="row counts differ"):
            GeomMesh.set_breakline_parts(geom_text, "Levee", [[(0, 0), (10, 0)]], create_backup=False)
        assert hdf_path.read_bytes() == before_mismatch

    def test_set_breakline_parts_rejects_bad_input(self, multipart_breakline_geom):
        geom_text, hdf_path = multipart_breakline_geom
        before = hdf_path.read_bytes()
        with pytest.raises(ValueError, match="one breakline named"):
            GeomMesh.set_breakline_parts(geom_text, "Missing", [[(0, 0), (1, 1)]])
        with pytest.raises(ValueError, match="at least two"):
            GeomMesh.set_breakline_parts(geom_text, "Levee", [[(0, 0)]])
        with pytest.raises(ValueError, match="positive length"):
            GeomMesh.set_breakline_parts(geom_text, "Levee", [[(1, 1), (1, 1)]])
        assert hdf_path.read_bytes() == before

    def test_replace_refinement_regions_writes_multipolygon_parts(
        self, refinement_region_hdf
    ):
        from shapely.geometry import MultiPolygon, Polygon

        geom_text, hdf_path = refinement_region_hdf
        region = MultiPolygon([
            Polygon([(0, 0), (10, 0), (10, 10), (0, 10)]),
            Polygon([(20, 0), (30, 0), (30, 10)]),
        ])
        GeomMesh.replace_refinement_regions(
            geom_text,
            [
                {"name": "Two", "polygon": region, "spacing_dx": 5.0},
                {"name": "One", "polygon": [(40, 0), (50, 0), (50, 10)], "spacing_dx": 2.0},
            ],
            create_backup=False,
        )
        rr = "Geometry/2D Flow Area Refinement Regions"
        with h5py.File(str(hdf_path), "r") as hf:
            info = hf[f"{rr}/Polygon Info"][()]
            parts = hf[f"{rr}/Polygon Parts"][()]
            points = hf[f"{rr}/Polygon Points"][()]
        # Each part is a closed ring: 5 + 4 points, then 4 for the second region.
        assert info.tolist() == [[0, 9, 0, 2], [9, 4, 2, 1]]
        assert parts.tolist() == [[0, 5], [5, 4], [0, 4]]
        assert points[4].tolist() == points[0].tolist()
        assert points[8].tolist() == points[5].tolist() == [20, 0]

    def test_replace_refinement_regions_closes_small_ring_at_projected_coordinates(
        self, refinement_region_hdf
    ):
        """A small triangle at large UTM coordinates must still be closed (exact equality, not np.allclose)."""
        geom_text, hdf_path = refinement_region_hdf
        tri = [(500000.0, 4000000.0), (500005.0, 4000000.0), (500005.0, 4000005.0)]
        GeomMesh.replace_refinement_regions(
            geom_text,
            [{"name": "ProjectedTri", "polygon": tri, "spacing_dx": 2.0}],
            create_backup=False,
        )
        rr = "Geometry/2D Flow Area Refinement Regions"
        with h5py.File(str(hdf_path), "r") as hf:
            info = hf[f"{rr}/Polygon Info"][()]
            points = hf[f"{rr}/Polygon Points"][()]
        assert info.tolist() == [[0, 4, 0, 1]]
        assert points[0].tolist() == points[3].tolist() == [500000.0, 4000000.0]
        from ras_commander.geom.GeomMesh import _hdf_polygon_features

        with h5py.File(str(hdf_path), "r") as hf:
            parsed = _hdf_polygon_features(hf, rr)
        assert len(parsed) == 1
        assert parsed[0]["parse_error"] == ""
        assert parsed[0]["geometry"] is not None


class TestRefinementRegions:

    def test_get_names(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        names = GeomMesh.get_refinement_region_names(geom_text)
        assert len(names) == 3
        assert names[0] == (0, "North")
        assert names[1] == (1, "North")
        assert names[2] == (2, "")

    def test_get_regions_returns_spacing(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert len(regions) == 3
        assert regions[0]["fid"] == 0
        assert abs(regions[0]["spacing_dx"] - 50.0) < 0.01
        assert abs(regions[1]["spacing_dx"] - 75.0) < 0.01

    def test_set_name_by_fid(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        GeomMesh.set_refinement_region_name(geom_text, "South", region_fid=2)
        names = GeomMesh.get_refinement_region_names(geom_text)
        assert names[2] == (2, "South")

    def test_set_name_rejects_duplicate_old_name(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="Multiple"):
            GeomMesh.set_refinement_region_name(
                geom_text, "X", old_name="North",
            )

    def test_set_name_fid_out_of_range(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="not found"):
            GeomMesh.set_refinement_region_name(
                geom_text, "X", region_fid=99,
            )

    def test_set_spacing_by_fid(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        GeomMesh.set_refinement_region_spacing(
            geom_text, spacing_dx=25.0, region_fid=0,
        )
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert abs(regions[0]["spacing_dx"] - 25.0) < 0.01
        assert abs(regions[1]["spacing_dx"] - 75.0) < 0.01

    def test_set_spacing_all_regions(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        GeomMesh.set_refinement_region_spacing(
            geom_text, spacing_dx=33.0, all_regions=True,
        )
        regions = GeomMesh.get_refinement_regions(geom_text)
        for r in regions:
            assert abs(r["spacing_dx"] - 33.0) < 0.01

    def test_set_spacing_rejects_duplicate_name(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="Multiple refinement regions"):
            GeomMesh.set_refinement_region_spacing(
                geom_text, spacing_dx=25.0, region_name="North",
            )

    def test_set_spacing_fid_out_of_range(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="not found"):
            GeomMesh.set_refinement_region_spacing(
                geom_text, spacing_dx=25.0, region_fid=99,
            )

    def test_conflicting_all_regions_and_name(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="cannot be combined"):
            GeomMesh.set_refinement_region_spacing(
                geom_text, spacing_dx=25.0,
                all_regions=True, region_name="North",
            )

    def test_conflicting_all_regions_and_fid(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="cannot be combined"):
            GeomMesh.set_refinement_region_spacing(
                geom_text, spacing_dx=25.0,
                all_regions=True, region_fid=0,
            )

    def test_conflicting_name_and_fid(self, refinement_region_hdf):
        geom_text, _ = refinement_region_hdf
        with pytest.raises(ValueError, match="not both"):
            GeomMesh.set_refinement_region_spacing(
                geom_text, spacing_dx=25.0,
                region_name="North", region_fid=0,
            )

    @pytest.mark.synthetic_hdf_layout
    def test_utf8_truncation_preserves_valid_bytes(self, refinement_region_hdf):
        geom_text, hdf_path = refinement_region_hdf
        long_name = "\u00e9" * 20
        GeomMesh.set_refinement_region_name(geom_text, long_name, region_fid=0)
        names = GeomMesh.get_refinement_region_names(geom_text)
        stored = names[0][1]
        stored.encode("utf-8")
        assert "\ufffd" not in stored

    def test_replace_collection_is_atomic_and_preserves_other_hdf_content(
        self, refinement_region_hdf
    ):
        geom_text, hdf_path = refinement_region_hdf
        with h5py.File(str(hdf_path), "a") as hf:
            hf.create_dataset("Geometry/Sentinel", data=np.array([7, 8, 9]))

        backup = GeomMesh.replace_refinement_regions(
            geom_text,
            [
                {
                    "name": "Clipped",
                    "polygon": [
                        (25.0, 25.0),
                        (75.0, 25.0),
                        (75.0, 75.0),
                        (25.0, 75.0),
                    ],
                    "spacing_dx": 20.0,
                    "spacing_dy": 10.0,
                }
            ],
            expected_existing_names=["North", "North", ""],
        )

        assert backup == hdf_path.with_suffix(".hdf.bak")
        assert backup.is_file()
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert regions == [
            {
                "fid": 0,
                "name": "Clipped",
                "spacing_dx": 20.0,
                "spacing_dy": 10.0,
            }
        ]
        with h5py.File(str(hdf_path), "r") as hf:
            assert np.array_equal(hf["Geometry/Sentinel"][:], [7, 8, 9])
            rr = "Geometry/2D Flow Area Refinement Regions"
            assert hf[f"{rr}/Attributes"].dtype.names == (
                "Name",
                "Spacing dx",
                "Spacing dy",
                "Shift dx",
                "Shift dy",
                "Perimeter Spacing",
                "Near Spacing Repeats",
                "Far Spacing",
                "Protection Radius",
            )
            assert hf[f"{rr}/Polygon Info"].attrs["Feature Type"] == b"Polygon"
            points = hf[
                "Geometry/2D Flow Area Refinement Regions/Polygon Points"
            ][:]
            assert len(points) == 5
            assert np.allclose(points[0], points[-1])

    def test_replace_collection_guard_failure_preserves_hdf(
        self, refinement_region_hdf
    ):
        geom_text, hdf_path = refinement_region_hdf
        original = hdf_path.read_bytes()

        with pytest.raises(ValueError, match="collection changed"):
            GeomMesh.replace_refinement_regions(
                geom_text,
                [],
                expected_existing_names=["wrong"],
            )

        assert hdf_path.read_bytes() == original
        assert not hdf_path.with_suffix(".hdf.bak").exists()

    def test_replace_collection_with_empty_removes_group(
        self, refinement_region_hdf
    ):
        geom_text, hdf_path = refinement_region_hdf

        GeomMesh.replace_refinement_regions(
            geom_text,
            [],
            expected_existing_names=["North", "North", ""],
            create_backup=False,
        )

        with h5py.File(str(hdf_path), "r") as hf:
            assert "Geometry/2D Flow Area Refinement Regions" not in hf


# ── Add refinement region tests ───────────────────────────────────


@pytest.fixture
def empty_geom_hdf(tmp_path):
    """Geometry file + compiled HDF with no refinement regions."""
    geom_text = tmp_path / "empty.g01"
    geom_text.write_text("Geom Title=EmptyTest\n", encoding="utf-8")
    hdf_path = tmp_path / "empty.g01.hdf"
    with h5py.File(str(hdf_path), "w") as hf:
        hf.create_dataset(
            "Geometry/2D Flow Areas/Attributes",
            data=np.array(
                [(b"MainArea", 0, 0.04, 0, 0, 0.01, 0.01, 0.01, 0.01, 1.0, 0.1, 0.05, 60.96, 60.96, 0.0, 0.0, 0)],
                dtype=np.dtype([
                    ("Name", "S16"), ("Locked", "u1"), ("Mann", "<f4"),
                    ("Multiple Face Mann n", "u1"), ("Composite LC", "u1"),
                    ("Cell Vol Tol", "<f4"), ("Cell Min Area Fraction", "<f4"),
                    ("Face Profile Tol", "<f4"), ("Face Area Tol", "<f4"),
                    ("Face Conv Ratio", "<f4"), ("Laminar Depth", "<f4"),
                    ("Min Face Length Ratio", "<f4"), ("Spacing dx", "<f4"),
                    ("Spacing dy", "<f4"), ("Shift dx", "<f4"),
                    ("Shift dy", "<f4"), ("Cell Count", "<i4"),
                ]),
            ),
            compression="gzip",
            compression_opts=1,
        )
    return geom_text, hdf_path


SAMPLE_POLYGON = [
    (100.0, 100.0),
    (200.0, 100.0),
    (200.0, 200.0),
    (100.0, 200.0),
    (100.0, 100.0),
]


class TestAddRefinementRegion:

    def test_product_geometry_routes_through_rasmapper(self, empty_geom_hdf, monkeypatch):
        geom_text, hdf_path = empty_geom_hdf
        captured = {}

        def add_via_mapper(path, coords, spacing_dx, spacing_dy, name, hecras_dir):
            captured.update(
                path=path,
                coords=np.asarray(coords),
                spacing_dx=spacing_dx,
                spacing_dy=spacing_dy,
                name=name,
                hecras_dir=hecras_dir,
            )
            return 4

        monkeypatch.setattr(
            geom_mesh_module,
            "_add_refinement_region_via_mapper",
            add_via_mapper,
        )

        fid = GeomMesh.add_refinement_region(
            geom_text,
            SAMPLE_POLYGON,
            spacing_dx=25.0,
            name="Product region",
            use_rasmapper=True,
        )

        assert fid == 4
        assert captured["path"] == hdf_path
        assert captured["spacing_dx"] == 25.0
        assert captured["spacing_dy"] == 25.0
        assert captured["name"] == "Product region"
        assert len(captured["coords"]) == 5

    def test_add_first_region_creates_group(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        fid = GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=25.0, name="HighRes",
        )
        assert fid == 0
        with h5py.File(str(hdf_path), "r") as hf:
            rr = "Geometry/2D Flow Area Refinement Regions"
            assert f"{rr}/Attributes" in hf
            assert f"{rr}/Polygon Info" in hf
            assert f"{rr}/Polygon Parts" in hf
            assert f"{rr}/Polygon Points" in hf

            attrs = hf[f"{rr}/Attributes"][:]
            assert len(attrs) == 1
            assert attrs["Name"][0] == b"HighRes"
            assert abs(float(attrs["Spacing dx"][0]) - 25.0) < 0.01
            assert abs(float(attrs["Spacing dy"][0]) - 25.0) < 0.01

    def test_add_region_correct_dtypes(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=30.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            rr = "Geometry/2D Flow Area Refinement Regions"
            assert hf[f"{rr}/Attributes"].dtype["Spacing dx"] == np.dtype("<f4")
            assert hf[f"{rr}/Attributes"].dtype["Spacing dy"] == np.dtype("<f4")
            assert hf[f"{rr}/Attributes"].dtype["Name"] == np.dtype("S32")
            assert hf[f"{rr}/Attributes"].dtype.names == (
                "Name",
                "Spacing dx",
                "Spacing dy",
                "Shift dx",
                "Shift dy",
                "Perimeter Spacing",
                "Near Spacing Repeats",
                "Far Spacing",
                "Protection Radius",
            )
            assert hf[f"{rr}/Polygon Info"].dtype == np.dtype("int32")
            assert hf[f"{rr}/Polygon Parts"].dtype == np.dtype("int32")
            assert hf[f"{rr}/Polygon Points"].dtype == np.dtype("float64")
            row = hf[f"{rr}/Attributes"][0]
            assert np.isnan(row["Shift dx"])
            assert np.isnan(row["Shift dy"])
            assert np.isnan(row["Perimeter Spacing"])
            assert row["Near Spacing Repeats"] == 0
            assert np.isnan(row["Far Spacing"])
            assert row["Protection Radius"] == 0

    def test_add_region_gzip_compression(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=30.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            rr = "Geometry/2D Flow Area Refinement Regions"
            for ds_name in ("Attributes", "Polygon Info", "Polygon Parts", "Polygon Points"):
                ds = hf[f"{rr}/{ds_name}"]
                assert ds.compression == "gzip", f"{ds_name} missing gzip"

    def test_add_region_polygon_geometry(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=30.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            rr = "Geometry/2D Flow Area Refinement Regions"
            info = hf[f"{rr}/Polygon Info"][:]
            points = hf[f"{rr}/Polygon Points"][:]
            parts = hf[f"{rr}/Polygon Parts"][:]
            assert info.shape == (1, 4)
            assert info[0, 0] == 0  # pnt_start
            assert info[0, 1] == 5  # pnt_count (closed ring)
            assert info[0, 2] == 0  # part_start
            assert info[0, 3] == 1  # part_count
            assert points.shape == (5, 2)
            assert parts.shape == (1, 2)
            assert parts[0, 0] == 0
            assert parts[0, 1] == 5
            assert list(hf[f"{rr}/Polygon Points"].attrs["Column"]) == [b"X", b"Y"]
            assert hf[f"{rr}/Polygon Points"].attrs["Row"] == b"Points"
            assert hf[f"{rr}/Polygon Info"].attrs["Feature Type"] == b"Polygon"

    def test_add_multiple_regions_appends(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        fid0 = GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=25.0, name="First",
        )
        second_poly = [(300.0, 300.0), (400.0, 300.0), (400.0, 400.0), (300.0, 400.0)]
        fid1 = GeomMesh.add_refinement_region(
            geom_text, second_poly, spacing_dx=10.0, name="Second",
        )
        assert fid0 == 0
        assert fid1 == 1
        with h5py.File(str(hdf_path), "r") as hf:
            rr = "Geometry/2D Flow Area Refinement Regions"
            attrs = hf[f"{rr}/Attributes"][:]
            assert len(attrs) == 2
            assert attrs["Name"][0] == b"First"
            assert attrs["Name"][1] == b"Second"
            info = hf[f"{rr}/Polygon Info"][:]
            assert info.shape == (2, 4)
            # Second region points start after first region's 5 points
            assert info[1, 0] == 5
            # Second polygon was 4 pts, auto-closed to 5
            assert info[1, 1] == 5
            points = hf[f"{rr}/Polygon Points"][:]
            assert points.shape == (10, 2)

    def test_add_region_to_existing_fixture(self, refinement_region_hdf):
        geom_text, hdf_path = refinement_region_hdf
        rr = "Geometry/2D Flow Area Refinement Regions"
        with h5py.File(str(hdf_path), "r+") as hf:
            rows = hf[f"{rr}/Attributes"][:]
            rows["Perimeter Spacing"][0] = 88.0
            rows["Protection Radius"][0] = 1
            hf[f"{rr}/Attributes"][:] = rows
        fid = GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=15.0, name="NewRegion",
        )
        assert fid == 3  # fixture has 3 existing regions
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert len(regions) == 4
        assert regions[3]["name"] == "NewRegion"
        assert abs(regions[3]["spacing_dx"] - 15.0) < 0.01
        with h5py.File(str(hdf_path), "r") as hf:
            rows = hf[f"{rr}/Attributes"][:]
            assert rows["Perimeter Spacing"][0] == pytest.approx(88.0)
            assert rows["Protection Radius"][0] == 1

    def test_add_region_auto_closes_ring(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        open_poly = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        GeomMesh.add_refinement_region(
            geom_text, open_poly, spacing_dx=5.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            pts = hf["Geometry/2D Flow Area Refinement Regions/Polygon Points"][:]
            assert len(pts) == 5
            assert np.allclose(pts[0], pts[-1])

    def test_add_region_spacing_dy_defaults_to_dx(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=42.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            attrs = hf["Geometry/2D Flow Area Refinement Regions/Attributes"][:]
            assert abs(float(attrs["Spacing dx"][0]) - 42.0) < 0.01
            assert abs(float(attrs["Spacing dy"][0]) - 42.0) < 0.01

    def test_add_region_separate_dx_dy(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=30.0, spacing_dy=15.0,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            attrs = hf["Geometry/2D Flow Area Refinement Regions/Attributes"][:]
            assert abs(float(attrs["Spacing dx"][0]) - 30.0) < 0.01
            assert abs(float(attrs["Spacing dy"][0]) - 15.0) < 0.01

    def test_add_region_rejects_too_few_vertices(self, empty_geom_hdf):
        geom_text, _ = empty_geom_hdf
        with pytest.raises(ValueError, match="at least 3 vertices"):
            GeomMesh.add_refinement_region(
                geom_text, [(0.0, 0.0), (1.0, 1.0)], spacing_dx=10.0,
            )

    def test_add_region_rejects_non_positive_spacing(self, empty_geom_hdf):
        geom_text, _ = empty_geom_hdf
        with pytest.raises(ValueError, match="positive"):
            GeomMesh.add_refinement_region(
                geom_text, SAMPLE_POLYGON, spacing_dx=0.0,
            )
        with pytest.raises(ValueError, match="positive"):
            GeomMesh.add_refinement_region(
                geom_text, SAMPLE_POLYGON, spacing_dx=-5.0,
            )

    def test_add_region_name_truncation(self, empty_geom_hdf):
        geom_text, hdf_path = empty_geom_hdf
        long_name = "A" * 50
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=20.0, name=long_name,
        )
        with h5py.File(str(hdf_path), "r") as hf:
            stored = hf["Geometry/2D Flow Area Refinement Regions/Attributes"]["Name"][0]
            assert len(stored) <= 32

    def test_add_region_readable_by_hdfbndry_pattern(self, empty_geom_hdf):
        """Verify datasets match the schema HdfBndry.get_refinement_regions() reads."""
        geom_text, hdf_path = empty_geom_hdf
        GeomMesh.add_refinement_region(
            geom_text, SAMPLE_POLYGON, spacing_dx=25.0, name="Test",
        )
        with h5py.File(str(hdf_path), "r") as hf:
            rr = hf["Geometry/2D Flow Area Refinement Regions"]
            # Read exactly the way HdfBndry does (lines 253-269)
            attrs = rr["Attributes"][()]
            assert "Name" in attrs.dtype.names
            for pnt_start, pnt_cnt, part_start, part_cnt in rr["Polygon Info"][()]:
                points = rr["Polygon Points"][()][pnt_start:pnt_start + pnt_cnt]
                assert points.shape == (pnt_cnt, 2)
                assert part_cnt >= 1
                if part_cnt > 1:
                    parts = rr["Polygon Parts"][()][part_start:part_start + part_cnt]
                    assert parts.shape[1] == 2

    def test_add_region_shapely_polygon(self, empty_geom_hdf):
        """Accept a Shapely Polygon if available."""
        pytest.importorskip("shapely")
        from shapely.geometry import Polygon as ShapelyPolygon
        geom_text, hdf_path = empty_geom_hdf
        poly = ShapelyPolygon([(0, 0), (100, 0), (100, 100), (0, 100)])
        fid = GeomMesh.add_refinement_region(
            geom_text, poly, spacing_dx=20.0, name="ShapelyRgn",
        )
        assert fid == 0
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert regions[0]["name"] == "ShapelyRgn"


class TestFlowlineRefinementRegions:

    def test_linestring_defaults_spacing_to_buffer_width(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import LineString

        geom_text, hdf_path = empty_geom_hdf
        mappings = GeomMesh.add_flowline_refinement_regions(
            geom_text,
            LineString([(0.0, 0.0), (100.0, 0.0)]),
            buffer_width=20.0,
            name_prefix="Channel",
        )

        assert mappings == [{
            "fid": 0,
            "name": "Channel_001",
            "source_index": 0,
            "part_index": 0,
            "spacing_dx": 20.0,
            "spacing_dy": 20.0,
            "buffer_width": 20.0,
            "area": pytest.approx(4000.0),
        }]
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert regions[0]["name"] == "Channel_001"
        assert abs(regions[0]["spacing_dx"] - 20.0) < 0.01
        with h5py.File(str(hdf_path), "r") as hf:
            points = hf["Geometry/2D Flow Area Refinement Regions/Polygon Points"][:]
            assert np.isclose(points[:, 0].min(), 0.0)
            assert np.isclose(points[:, 0].max(), 100.0)
            assert np.isclose(points[:, 1].min(), -20.0)
            assert np.isclose(points[:, 1].max(), 20.0)

    def test_geodataframe_name_column(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        gpd = pytest.importorskip("geopandas")
        from shapely.geometry import LineString

        geom_text, _ = empty_geom_hdf
        flowlines = gpd.GeoDataFrame(
            {"rr_name": ["Main", "Trib"]},
            geometry=[
                LineString([(0.0, 0.0), (100.0, 0.0)]),
                LineString([(0.0, 50.0), (100.0, 50.0)]),
            ],
        )

        mappings = GeomMesh.add_flowline_refinement_regions(
            geom_text,
            flowlines,
            buffer_width=10.0,
            name_column="rr_name",
        )

        assert [m["fid"] for m in mappings] == [0, 1]
        assert [m["name"] for m in mappings] == ["Main", "Trib"]
        assert [m["source_index"] for m in mappings] == [0, 1]
        regions = GeomMesh.get_refinement_regions(geom_text)
        assert [r["name"] for r in regions] == ["Main", "Trib"]

    def test_simplifies_flowline_before_buffering(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import LineString

        geom_text, hdf_path = empty_geom_hdf
        sinuous = LineString([
            (0.0, 0.0),
            (10.0, 1.0),
            (20.0, -1.0),
            (30.0, 1.0),
            (40.0, 0.0),
        ])
        GeomMesh.add_flowline_refinement_regions(
            geom_text,
            sinuous,
            buffer_width=5.0,
            name_prefix="Raw",
        )
        GeomMesh.add_flowline_refinement_regions(
            geom_text,
            sinuous,
            buffer_width=5.0,
            name_prefix="Simple",
            simplify_tolerance=5.0,
        )

        with h5py.File(str(hdf_path), "r") as hf:
            info = hf["Geometry/2D Flow Area Refinement Regions/Polygon Info"][:]
            raw_point_count = info[0, 1]
            simplified_point_count = info[1, 1]
        assert simplified_point_count < raw_point_count

    def test_trim_geometries_split_bridge_overlap(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import LineString

        geom_text, _ = empty_geom_hdf
        mappings = GeomMesh.add_flowline_refinement_regions(
            geom_text,
            LineString([(0.0, 0.0), (100.0, 0.0)]),
            buffer_width=10.0,
            name_prefix="BridgeTrim",
            trim_geometries=LineString([(50.0, -30.0), (50.0, 30.0)]),
            trim_distance=2.0,
        )

        assert len(mappings) == 2
        assert [m["fid"] for m in mappings] == [0, 1]
        assert [m["name"] for m in mappings] == [
            "BridgeTrim_001_1",
            "BridgeTrim_001_2",
        ]
        assert all(m["area"] < 1000.0 for m in mappings)

    def test_trim_hook_can_return_custom_polygon(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import LineString, box

        geom_text, hdf_path = empty_geom_hdf

        def left_half(polygon, line, source):
            assert source["index"] == 0
            assert line.length == pytest.approx(100.0)
            return polygon.intersection(box(-1000.0, -1000.0, 50.0, 1000.0))

        mappings = GeomMesh.add_flowline_refinement_regions(
            geom_text,
            LineString([(0.0, 0.0), (100.0, 0.0)]),
            buffer_width=10.0,
            name_prefix="Hooked",
            trim_hook=left_half,
        )

        assert len(mappings) == 1
        assert mappings[0]["name"] == "Hooked_001"
        with h5py.File(str(hdf_path), "r") as hf:
            points = hf["Geometry/2D Flow Area Refinement Regions/Polygon Points"][:]
            assert points[:, 0].max() <= 50.0

    def test_trim_overlaps_skips_duplicate_flowline_region(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import LineString

        geom_text, _ = empty_geom_hdf
        line = LineString([(0.0, 0.0), (100.0, 0.0)])
        mappings = GeomMesh.add_flowline_refinement_regions(
            geom_text,
            [line, line],
            buffer_width=10.0,
            name_prefix="NoOverlap",
            trim_overlaps=True,
        )

        assert len(mappings) == 1
        assert mappings[0]["name"] == "NoOverlap_001"

    def test_rejects_non_line_geometry(self, empty_geom_hdf):
        pytest.importorskip("shapely")
        from shapely.geometry import Polygon

        geom_text, _ = empty_geom_hdf
        with pytest.raises(ValueError, match="LineString or MultiLineString"):
            GeomMesh.add_flowline_refinement_regions(
                geom_text,
                Polygon([(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)]),
                buffer_width=5.0,
            )


class _NineSidedCellMesh:
    """One cell with nine faces; face 0 lies on the perimeter y=0, x 0..20."""

    NonVirtualCellCount = 1

    def __init__(self):
        # (start, end) of each face; face 0 is the longest so it is fixed first.
        self._faces = [((0.0, 0.0), (20.0, 0.0)), ((5.0, 5.0), (15.0, 5.0))] + [
            ((6.0 + i, 6.0), (6.5 + i, 6.0)) for i in range(7)
        ]

    def CellFacesCount(self, cidx):
        return len(self._faces)

    def CellFaces(self, cidx):
        return list(range(len(self._faces)))

    def FaceSimpleLength(self, fidx):
        (ax, ay), (bx, by) = self._faces[fidx]
        return ((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5

    def PointsOnFace(self, fidx):
        return types.SimpleNamespace(Count=2)

    def FaceSegment(self, fidx):
        (ax, ay), (bx, by) = self._faces[fidx]
        mid = MockPointM((ax + bx) / 2, (ay + by) / 2)
        return types.SimpleNamespace(MidPoint=lambda: mid)


_SQUARE_PERIMETER = MockPolygon([(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)])


def test_autofix_max_faces_moves_perimeter_midpoint_inside():
    new_pts, n_added, mids = geom_mesh_module._autofix_max_faces(
        _NineSidedCellMesh(), [], {"PointM": MockPointM}, perimeter=_SQUARE_PERIMETER
    )

    assert n_added == 2
    # Perimeter face (length 20) midpoint (10, 0) moves 1% of 20 = 0.2 inward.
    assert (mids[0].X, mids[0].Y) == pytest.approx((10.0, 0.2))
    # Interior face midpoint is untouched.
    assert (mids[1].X, mids[1].Y) == pytest.approx((10.0, 5.0))
    assert new_pts == mids


def test_autofix_max_faces_without_perimeter_keeps_ras_mapper_midpoints():
    _, n_added, mids = geom_mesh_module._autofix_max_faces(
        _NineSidedCellMesh(), [], {"PointM": MockPointM}
    )

    assert n_added == 2
    assert (mids[0].X, mids[0].Y) == pytest.approx((10.0, 0.0))


def test_inset_perimeter_midpoint_handles_clockwise_perimeter_and_outside_points():
    clockwise = MockPolygon([(0.0, 0.0), (0.0, 20.0), (20.0, 20.0), (20.0, 0.0)])
    polygon = geom_mesh_module._perimeter_shapely_polygon(clockwise)

    moved, was_moved = geom_mesh_module._inset_perimeter_midpoint(
        MockPointM(10.0, -0.5), 20.0, polygon, {"PointM": MockPointM}
    )
    kept, was_kept = geom_mesh_module._inset_perimeter_midpoint(
        MockPointM(10.0, 10.0), 20.0, polygon, {"PointM": MockPointM}
    )

    assert was_moved and (moved.X, moved.Y) == pytest.approx((10.0, 0.2))
    assert not was_kept and (kept.X, kept.Y) == (10.0, 10.0)


def test_perimeter_shapely_polygon_rejects_invalid_perimeter():
    bowtie = MockPolygon([(0.0, 0.0), (10.0, 10.0), (10.0, 0.0), (0.0, 10.0)])

    assert geom_mesh_module._perimeter_shapely_polygon(bowtie) is None


def test_autofix_max_faces_reports_inset_count_and_ignores_unusable_perimeter():
    stats = {}
    geom_mesh_module._autofix_max_faces(
        _NineSidedCellMesh(), [], {"PointM": MockPointM},
        perimeter=_SQUARE_PERIMETER, stats=stats,
    )
    assert stats == {"inset": 1}

    bowtie = MockPolygon([(0.0, 0.0), (10.0, 10.0), (10.0, 0.0), (0.0, 10.0)])
    fallback_stats = {}
    _, _, mids = geom_mesh_module._autofix_max_faces(
        _NineSidedCellMesh(), [], {"PointM": MockPointM},
        perimeter=bowtie, stats=fallback_stats,
    )
    assert (mids[0].X, mids[0].Y) == pytest.approx((10.0, 0.0))
    assert fallback_stats == {"inset": 0}


def test_inset_perimeter_midpoint_uses_segment_length_when_face_length_unknown():
    polygon = geom_mesh_module._perimeter_shapely_polygon(_SQUARE_PERIMETER)

    moved, was_moved = geom_mesh_module._inset_perimeter_midpoint(
        MockPointM(10.0, 0.0), 0.0, polygon, {"PointM": MockPointM}
    )

    # Nearest perimeter segment is 20 long -> 1% = 0.2 inward.
    assert was_moved and (moved.X, moved.Y) == pytest.approx((10.0, 0.2))


@pytest.mark.parametrize("scale", [1.0, 0.3048])
def test_autofix_discards_midpoint_when_inset_crosses_narrow_perimeter(scale):
    """A 1% inset can overshoot a narrow neck; never append that seed."""
    from shapely.geometry import Point

    perimeter = MockPolygon([
        (0, 0), (20 * scale, 0), (20 * scale, .1 * scale), (0, .1 * scale)
    ])
    mesh = _NineSidedCellMesh()
    mesh._faces = [
        ((0, 0), (20 * scale, 0)),
        ((2 * scale, .05 * scale), (8 * scale, .05 * scale)),
        ((12 * scale, .05 * scale), (18 * scale, .05 * scale)),
    ] + [((scale, .04 * scale), (1.1 * scale, .04 * scale))] * 6
    stats = {}
    original = MockPointM(scale, .05 * scale)
    points, added, mids = geom_mesh_module._autofix_max_faces(
        mesh, [original], {"PointM": MockPointM}, perimeter=perimeter, stats=stats
    )
    polygon = geom_mesh_module._perimeter_shapely_polygon(perimeter)
    assert stats["discarded"] == 1
    assert added == 2  # Continue to the next eligible faces after rejecting one.
    assert points[0] is original
    assert all(polygon.contains(Point(p.X, p.Y)) for p in mids)


@pytest.mark.parametrize("requested", [.0025, .075, .25, .3])
def test_generate_uses_and_persists_exact_requested_ratio(
    monkeypatch, breakline_geom_text, requested
):
    from ras_commander.geom.GeomStorage import GeomStorage

    breakline_geom_text.write_text(
        breakline_geom_text.read_text().replace(
            "Storage Area=MainArea\n", "Storage Area=MainArea\nStorage Area Is2D=-1\n"
        )
    )
    captured = _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=True)
    ratios = []

    def compute(perimeter, seeds, breaklines, ratio, ns):
        ratios.append(ratio)
        return FakeMesh()

    monkeypatch.setattr(geom_mesh_module, "_compute_mesh", compute)
    result = GeomMesh.generate(breakline_geom_text, min_face_length_ratio=requested)
    assert result.ok
    assert ratios == [requested]
    settings = GeomStorage.get_2d_flow_area_settings(breakline_geom_text)
    assert settings.loc[settings.name == "MainArea", "min_face_length_ratio"].iloc[0] == requested
    captured["geom"].D2FlowArea.SetMinFaceLengthRatio.assert_called_once_with(0, requested)


@pytest.mark.parametrize("requested", [0, -1, float("nan"), float("inf")])
def test_generate_rejects_invalid_ratio_before_mutation(breakline_geom_text, requested):
    original = breakline_geom_text.read_bytes()
    with pytest.raises(ValueError, match="min_face_length_ratio"):
        GeomMesh.generate(breakline_geom_text, min_face_length_ratio=requested)
    assert breakline_geom_text.read_bytes() == original


def test_generate_filters_native_outside_and_boundary_seeds(
    monkeypatch, breakline_geom_text
):
    _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=True)
    seeds = MockPointMs()
    for xy in [(0, 10), (-1, 10), (10, 10), (20, 20)]:
        seeds.Add(MockPointM(*xy))
    monkeypatch.setattr(geom_mesh_module, "_generate_seeds_via_net", lambda *a, **k: seeds)
    received = []

    def compute(perimeter, points, breaklines, ratio, ns):
        received.extend((points[i].X, points[i].Y) for i in range(points.Count))
        return FakeMesh()

    monkeypatch.setattr(geom_mesh_module, "_compute_mesh", compute)
    result = GeomMesh.generate(breakline_geom_text)
    assert result.ok
    assert received == [(10, 10), (20, 20)]
    assert "removed_2_outside_or_boundary_seeds" in result.fixes_applied


@pytest.mark.parametrize("requested, expected", [(.0025, [.0025, .05]), (.075, [.075, .1])])
def test_generate_escalates_from_requested_ratio(monkeypatch, breakline_geom_text, requested, expected):
    breakline_geom_text.write_text(breakline_geom_text.read_text().replace(
        "Storage Area=MainArea\n", "Storage Area=MainArea\nStorage Area Is2D=-1\n"
    ))
    _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=True)
    monkeypatch.setattr(geom_mesh_module, "_meshfv2d_takes_min_face_ratio", lambda ns: True)
    ratios = []

    def compute(perimeter, seeds, breaklines, ratio, ns):
        ratios.append(ratio)
        mesh = FakeMesh()
        if len(ratios) == 1:
            mesh.MeshCompletionState = FakeMeshState(99, "Retry")
        return mesh

    monkeypatch.setattr(geom_mesh_module, "_compute_mesh", compute)
    result = GeomMesh.generate(breakline_geom_text, min_face_length_ratio=requested)
    assert result.ok
    assert ratios == expected
    assert f"Ratio:{expected[0]:g}->{expected[1]:g}" in result.fixes_applied


@pytest.mark.parametrize('row', [None, 'Storage Area 2D PointsPerimeterTime=0\n', '2               \n', 'x2              0               \n'])
def test_coordinate_rows_do_not_consume_following_records(tmp_path, row):
    geom = tmp_path / 'bounded.g01'
    prefix = 'Storage Area=Area\nStorage Area 2D Points= 1\n'
    geom.write_text(prefix + (row or ''))
    hdf = geom.with_suffix('.g01.hdf')
    _write_mesh_hdf(hdf, [{'name': 'Area', 'cell_count': 1}])
    with h5py.File(hdf, 'a') as file:
        file['Geometry/2D Flow Areas/Area/Cells Center Coordinate'][...] = [[2., 0.]]
    assert geom_mesh_module._mesh_hdf_consistency_issues(geom, hdf)
    with pytest.raises(RuntimeError, match='stale'):
        _ensure_hdf(geom)


def test_coordinate_check_tolerates_non_utf8_unrelated_text(tmp_path):
    geom = tmp_path / 'legacy.g01'
    text = 'Storage Area=Area\nStorage Area 2D Points= 1\n' + f'{2.:16.6f}{0.:16.6f}\n'
    geom.write_bytes(b'Geom Title=Caf\xe9\n' + text.encode('utf-8'))
    hdf = geom.with_suffix('.g01.hdf')
    _write_mesh_hdf(hdf, [{'name': 'Area', 'cell_count': 1}])
    with h5py.File(hdf, 'a') as file:
        file['Geometry/2D Flow Areas/Area/Cells Center Coordinate'][...] = [[2., 0.]]
    assert geom_mesh_module._mesh_hdf_consistency_issues(geom, hdf) == []


@pytest.mark.parametrize("budget", [None, 0, 2, 7])
def test_generate_midpoint_budget_controls_ratio_escalation(monkeypatch, breakline_geom_text, budget):
    breakline_geom_text.write_text(breakline_geom_text.read_text().replace("Storage Area=MainArea\n", "Storage Area=MainArea\nStorage Area Is2D=-1\n"))
    _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=True)
    monkeypatch.setattr(geom_mesh_module, "_meshfv2d_takes_min_face_ratio", lambda ns: True)
    ratios, repairs = [], []
    limit = 5 if budget is None else budget

    def compute(perimeter, seeds, breaklines, ratio, ns):
        ratios.append(ratio)
        mesh = FakeMesh()
        if len(ratios) <= limit + 1:
            mesh.MeshCompletionState = FakeMeshState(2, "MaxFacesPerCellExceeded")
        return mesh

    def repair(mesh, seeds, ns, **kwargs):
        repairs.append(1)
        return seeds + [MockPointM(25, 25)], 1, []

    monkeypatch.setattr(geom_mesh_module, "_compute_mesh", compute)
    monkeypatch.setattr(geom_mesh_module, "_autofix_max_faces", repair)
    kwargs = {} if budget is None else {"max_midpoint_attempts": budget}
    result = GeomMesh.generate(breakline_geom_text, max_iterations=limit + 2, **kwargs)
    assert result.ok
    assert len(repairs) == limit
    assert ratios == [.05] * (limit + 1) + [.1]
    assert result.max_midpoint_attempts == limit


@pytest.mark.parametrize("value, error", [(-1, ValueError), (True, TypeError), (1.5, TypeError), ("5", TypeError), (None, TypeError)])
def test_generate_invalid_midpoint_budget_before_path_resolution(value, error):
    with pytest.raises(error, match="max_midpoint_attempts"):
        GeomMesh.generate("missing.g01", max_midpoint_attempts=value)


def test_generate_midpoint_provenance_on_early_exception(tmp_path):
    geom = tmp_path / "missing.g01"
    geom.write_text("Geom Title=Missing workspace\n")
    result = GeomMesh.generate(geom, max_midpoint_attempts=9)
    assert result.status == "exception"
    assert result.max_midpoint_attempts == 9

@pytest.mark.parametrize("adds_points", [True, False])
def test_generate_midpoint_budget_respects_overall_limit(monkeypatch, breakline_geom_text, adds_points):
    _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=True)
    monkeypatch.setattr(geom_mesh_module, "_meshfv2d_takes_min_face_ratio", lambda ns: True)
    ratios = []
    def compute(perimeter, seeds, breaklines, ratio, ns):
        ratios.append(ratio)
        mesh = FakeMesh()
        mesh.MeshCompletionState = FakeMeshState(2, "MaxFacesPerCellExceeded")
        return mesh
    def repair(mesh, seeds, ns, **kwargs):
        return seeds + ([MockPointM(25, 25)] if adds_points else []), int(adds_points), []
    monkeypatch.setattr(geom_mesh_module, "_compute_mesh", compute)
    monkeypatch.setattr(geom_mesh_module, "_autofix_max_faces", repair)
    result = GeomMesh.generate(breakline_geom_text, max_iterations=2, max_midpoint_attempts=10)
    assert result.status == "error"
    assert result.iterations == 2
    assert result.max_midpoint_attempts == 10
    assert ratios == ([.05, .05] if adds_points else [.05, .1])


@pytest.mark.parametrize("budget", [None, 0, 3])
def test_generate_all_forwards_midpoint_budget(monkeypatch, breakline_geom_text, budget):
    from ras_commander.geom.GeomMeshDataclasses import MeshResult
    _mock_generate_success(monkeypatch, breakline_geom_text, has_breaklines=False)
    captured = []

    def generate(**kwargs):
        captured.append(kwargs)
        return MeshResult(mesh_name=kwargs["mesh_name"], status="complete")

    monkeypatch.setattr(GeomMesh, "generate", generate)
    kwargs = {} if budget is None else {"max_midpoint_attempts": budget}
    results = GeomMesh.generate_all(breakline_geom_text, **kwargs)
    assert len(results) == 1
    assert captured[0]["max_midpoint_attempts"] == (5 if budget is None else budget)


def test_generate_all_accepts_moved_seeds_that_it_replaces(monkeypatch, tmp_path):
    geom, hdf = _write_2d_perimeter_pair(tmp_path)
    geom.write_text(
        geom.read_text().replace("2D Points= 3\n", "2D Points= 1\n")
        + f"{2.:16.6f}{3.:16.6f}\n"
    )
    with h5py.File(hdf, "a") as file:
        attributes = file["Geometry/2D Flow Areas/Attributes"]
        rows = attributes[()]
        rows["Cell Count"] = 1
        attributes[...] = rows
        area = file["Geometry/2D Flow Areas/MainArea"]
        del area["Cells Center Coordinate"]
        area["Cells Center Coordinate"] = [[2., 4.]]
    with pytest.raises(RuntimeError, match="computation points do not match"):
        _ensure_hdf(geom)

    areas = MagicMock()
    areas.FeatureCount.return_value = 1
    areas.GetFeatureName.return_value = "MainArea"
    monkeypatch.setattr(geom_mesh_module, "_load_dlls", lambda hecras_dir=None: None)
    monkeypatch.setattr(
        geom_mesh_module, "_imports",
        lambda: {"RASGeometry": lambda path: MagicMock(D2FlowArea=areas)},
    )
    monkeypatch.setattr(
        GeomMesh, "generate", staticmethod(lambda **kwargs: kwargs["mesh_name"])
    )
    assert GeomMesh.generate_all(geom) == ["MainArea"]
