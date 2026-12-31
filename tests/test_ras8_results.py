"""Tests for Ras8Results.

Offline tests write a small result file in the layout Ras8 0.1.0.5048
writes (group and dataset names, Face Data columns, .NET-tick start time,
time in days). The live test computes HEC's Tulsa sample and needs
``RAS_COMMANDER_RUN_RAS8_LIVE=1`` with a Ras8 install.

Every reader is compared across the h5py reference, ``auto``, and ``native``
backends of the fast-hdf engine. Native-only runs need an engine with the Ras8
additions (ras-commander-fast-hdf 0.5.2); on the older engines setup.py allows,
only the h5py and ``auto`` results are compared.
"""

from __future__ import annotations

import os
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

from ras_commander import fast_hdf
from ras_commander.ras8 import (
    Ras8Cmdr,
    Ras8Examples,
    Ras8Install,
    Ras8NotFoundError,
    Ras8ResultLayoutError,
    Ras8Results,
    SUPPORTED_BUILD,
    init_ras8_project,
)
from ras_commander.schemas import DATAFRAME_SCHEMAS

START_TICKS = 630822816000000000  # 2000-01-01 00:00 in .NET ticks
CELL_MIN = np.array([10.0, 11.0, 12.0], dtype="float32")
DEPTH = np.array([[0.0, 0.5, 1.0], [2.0, 0.0, 1.5], [1.0, 0.25, 3.0]], dtype="float32")
VELOCITY = np.array([[0.1, -0.2], [-1.5, 0.4], [0.3, 0.9]], dtype="float32")
CULVERT_FLOW = np.array([[1.0, 2.0], [5.0, 4.0], [3.0, 6.0]], dtype="float32")


def _native_ras8() -> bool:
    """True when the installed engine has the Ras8 additions of 0.5.2."""
    return fast_hdf.available() and hasattr(fast_hdf._load_native()[0].HdfSession, "read_ras8_face_lines")


needs_native_ras8 = pytest.mark.skipif(
    not _native_ras8(), reason="needs ras-commander-fast-hdf 0.5.2 or later (Ras8 native reads)"
)


def _readers(path):
    return {
        "summary": lambda: Ras8Results.get_result_summary(path),
        "times": lambda: Ras8Results.get_output_times(path),
        "areas": lambda: Ras8Results.get_flow_areas(path),
        "cells": lambda: Ras8Results.get_mesh_cells(path, include_geometry=False),
        "faces": lambda: Ras8Results.get_mesh_faces(path, include_geometry=False),
        "face_lines": lambda: [g.wkb for g in Ras8Results.get_mesh_faces(path).geometry],
        "depth": lambda: Ras8Results.get_mesh_timeseries(path, "depth"),
        "wse_ids": lambda: Ras8Results.get_mesh_timeseries(path, "water_surface", element_ids=[2, 0, 2]),
        "velocity": lambda: Ras8Results.get_mesh_timeseries(path, "velocity"),
        "depth_max": lambda: Ras8Results.get_mesh_max(path, "depth", include_geometry=False),
        "wse_max": lambda: Ras8Results.get_mesh_max(path, "water_surface", include_geometry=False),
        "velocity_max": lambda: Ras8Results.get_mesh_max(path, "velocity", include_geometry=False),
        "stats": lambda: Ras8Results.get_cell_statistics(path),
        "barrels": lambda: Ras8Results.get_culvert_barrels(path),
        "culvert_flow": lambda: Ras8Results.get_culvert_timeseries(path, "flow"),
    }


def _assert_same(expected, actual, name):
    if isinstance(expected, pd.DataFrame):
        pd.testing.assert_frame_equal(actual, expected, check_exact=True, obj=name)
    elif isinstance(expected, pd.Index):
        pd.testing.assert_index_equal(actual, expected, exact=True, obj=name)
    else:
        assert actual == expected, name


def _assert_backends_agree(path, skip=()):
    """Every reader returns exactly the h5py result under auto, and under native when the engine has Ras8 reads."""
    with fast_hdf.backend_scope("h5py"):
        reference = {name: read() for name, read in _readers(path).items() if name not in skip}
    for mode in ("auto", "native") if _native_ras8() else ("auto",):
        for name, read in _readers(path).items():
            if name in skip:
                continue
            with fast_hdf.backend_scope(mode):
                _assert_same(reference[name], read(), f"{name} ({mode})")


def _write_result(path: Path, layout: str = "5048") -> Path:
    with h5py.File(path, "w") as f:
        f.attrs["Project Projection"] = np.bytes_(b"")
        plan = f.create_group("Plan Data")
        plan.attrs["Name"] = np.bytes_(b"Run")
        plan.attrs["ShortID"] = np.bytes_(b"R")
        plan.attrs["Compute Start Time"] = np.int64(START_TICKS)
        plan.attrs["Software Version"] = np.bytes_(b"0.1.0.5048-dev" if layout == "5048" else b"0.1.0.1230-dev")
        mesh = f.create_group("Geometry/2D Flow Areas/Mesh")
        table = np.array([(b"Mesh", 3, 0)], dtype=[("Name", "S4"), ("Cell Count", "<i4"), ("Property Tables Pinned", "u1")])
        f["Geometry/2D Flow Areas"].create_dataset("Attributes", data=table)
        mesh["Cell Coordinates"] = np.array([[0.5, 0.5], [1.5, 0.5], [2.5, 0.5]])
        mesh["Node Coordinates"] = np.array([[1.0, 0.0], [1.0, 1.0], [2.0, 0.0], [2.0, 1.0]])
        mesh["Face Data"] = np.array([[0, 1, 0, 1], [1, 2, 2, 3]], dtype="int32")
        internal = mesh.create_dataset("Face Internal Points", data=np.array([[1.1, 0.5]]))
        internal.attrs["Start"] = np.array([0, 1], dtype="int32")
        internal.attrs["Count"] = np.array([1, 0], dtype="int32")
        mesh["Property Tables/Cell Minimum Elevation"] = CELL_MIN
        mesh["Property Tables/Face Minimum Elevation"] = np.array([10.5, 11.5], dtype="float32")
        barrels = np.array([(b"Left", b"Box", 9.0, b"Up", 8.5, b"Down"), (b"Right", b"Box", 9.1, b"Up", 8.4, b"Down")],
                           dtype=[("Name", "S5"), ("Barrel Properties", "S3"), ("Upstream Invert", "<f8"),
                                  ("Upstream Opening", "S2"), ("Downstream Invert", "<f8"), ("Downstream Opening", "S4")])
        f.create_dataset("Geometry/Culverts/Barrels/Attributes", data=barrels)
        results = f.create_group("Results")
        results.attrs["Units"] = np.bytes_(b"USCustomary")
        summary = results.create_group("Compute Summary")
        summary.attrs["Success"] = np.uint8(1)
        summary.attrs["Software Version"] = np.bytes_(b"0.1.0.5048-dev")
        summary.attrs["Solver"] = np.bytes_(b"CPU_Explicit")
        summary.attrs["Total Duration"] = np.int64(559285131)
        summary.attrs["Compute Log"] = np.bytes_(b"Computing (CPU)...\r\nDone.\r\n")
        block = results.create_group("Output Blocks/Base Output")
        block["Time"] = np.array([0.0, 1 / 24, 2 / 24])
        area = block.create_group("2D Flow Areas/Mesh")
        if layout == "5048":
            area["Cell Depth"] = DEPTH
            stats = block.create_dataset("Summary/Cell Statistics", data=DEPTH.max(axis=0, keepdims=True).astype("float64"))
            stats.attrs["Row Value"] = np.array([b"Cell Max Depth"])
        else:
            area["Water Surface"] = DEPTH + CELL_MIN
        area["Face Velocity"] = VELOCITY
        block["Culverts/Face Flow"] = CULVERT_FLOW
    return path


@pytest.fixture
def result_file(tmp_path: Path) -> Path:
    return _write_result(tmp_path / "Run.h5")


def _schema(name):
    return [(c["name"], c["dtype"]) for c in DATAFRAME_SCHEMAS[name]["columns"]]


def test_summary_and_times(result_file):
    summary = Ras8Results.get_result_summary(result_file)
    assert summary["success"] is True
    assert summary["start_time"] == pd.Timestamp("2000-01-01")
    assert summary["end_time"] == pd.Timestamp("2000-01-01 02:00")
    assert summary["total_duration"] == pd.Timedelta(microseconds=55928513)
    assert summary["output_blocks"] == {"Base Output": 3}
    assert summary["compute_log"] == "Computing (CPU)...\nDone."
    assert summary["flow_areas"] == ["Mesh"]
    times = Ras8Results.get_output_times(result_file)
    assert list(times) == list(pd.date_range("2000-01-01", periods=3, freq="h"))
    assert str(times.dtype) == "datetime64[ns]"


def test_dotnet_ticks_convert_without_overflow():
    # Converted relative to 1970, so pandas 2 nanosecond Timestamps do not overflow.
    from ras_commander.ras8.Ras8Results import _ticks

    assert _ticks(START_TICKS) == pd.Timestamp("2000-01-01")
    assert _ticks(639321404770715888) == pd.Timestamp("2026-12-06 07:54:37.0715888")
    assert _ticks(START_TICKS).unit == "ns"


def test_mesh_geometry(result_file):
    cells = Ras8Results.get_mesh_cells(result_file, include_geometry=False)
    assert [(c, str(d)) for c, d in cells.dtypes.items()] == _schema("ras8_mesh_cells")
    assert list(cells["min_elevation"]) == [10.0, 11.0, 12.0]
    faces = Ras8Results.get_mesh_faces(result_file, "mesh", include_geometry=False)
    assert [(c, str(d)) for c, d in faces.dtypes.items()] == _schema("ras8_mesh_faces")
    assert list(faces["cell_b"]) == [1, 2]

    pytest.importorskip("geopandas")
    lines = Ras8Results.get_mesh_faces(result_file)
    assert list(lines.geometry.iloc[0].coords) == [(1.0, 0.0), (1.1, 0.5), (1.0, 1.0)]
    assert list(lines.geometry.iloc[1].coords) == [(2.0, 0.0), (2.0, 1.0)]
    points = Ras8Results.get_mesh_cells(result_file)
    assert (points.geometry.iloc[2].x, points.geometry.iloc[2].y) == (2.5, 0.5)


def test_timeseries_and_derived_water_surface(result_file):
    depth = Ras8Results.get_mesh_timeseries(result_file, "depth")
    assert depth.shape == (3, 3) and depth.columns.name == "cell_id"
    np.testing.assert_allclose(depth.values, DEPTH)
    wse = Ras8Results.get_mesh_timeseries(result_file, "water_surface", element_ids=[2, 0, 2])
    assert list(wse.columns) == [2, 0, 2]
    np.testing.assert_allclose(wse.values, (DEPTH + CELL_MIN)[:, [2, 0, 2]])
    velocity = Ras8Results.get_mesh_timeseries(result_file, "velocity")
    assert velocity.columns.name == "face_id"
    with pytest.raises(ValueError, match="variable must be one of"):
        Ras8Results.get_mesh_timeseries(result_file, "froude")
    with pytest.raises(IndexError):
        Ras8Results.get_mesh_timeseries(result_file, "depth", element_ids=[3])


def test_max_and_statistics(result_file):
    peak = Ras8Results.get_mesh_max(result_file, "depth", include_geometry=False)
    assert [(c, str(d)) for c, d in peak.dtypes.items()] == _schema("ras8_mesh_max")
    assert list(peak["max_value"]) == [2.0, 0.5, 3.0]
    assert list(peak["max_time"]) == [pd.Timestamp("2000-01-01 01:00"), pd.Timestamp("2000-01-01"),
                                      pd.Timestamp("2000-01-01 02:00")]
    speed = Ras8Results.get_mesh_max(result_file, "velocity", include_geometry=False)
    np.testing.assert_allclose(speed["max_value"], [1.5, 0.9])  # magnitude
    stats = Ras8Results.get_cell_statistics(result_file)
    np.testing.assert_allclose(stats["Cell Max Depth"], peak["max_value"])


def test_cell_statistics_checks_the_flow_area(result_file):
    whole = Ras8Results.get_cell_statistics(result_file)
    pd.testing.assert_frame_equal(Ras8Results.get_cell_statistics(result_file, "mesh"), whole)
    with pytest.raises(ValueError, match="'Other' not found"):
        Ras8Results.get_cell_statistics(result_file, "Other")


@pytest.mark.parametrize("flow_area", [None, "Mesh", "Upper"])
def test_cell_statistics_refuses_several_flow_areas(result_file, flow_area):
    """One table covers the whole block; nothing in it says which area a column is in."""
    with h5py.File(result_file, "r+") as f:
        areas = f["Geometry/2D Flow Areas"]
        table = np.array([(b"Mesh", 2, 0), (b"Upper", 1, 0)],
                         dtype=[("Name", "S5"), ("Cell Count", "<i4"), ("Property Tables Pinned", "u1")])
        del areas["Attributes"]
        areas.create_dataset("Attributes", data=table)
        areas["Upper/Property Tables/Cell Minimum Elevation"] = CELL_MIN[2:]
    with pytest.raises(Ras8ResultLayoutError, match=r"\['Mesh', 'Upper'\].*get_mesh_max"):
        Ras8Results.get_cell_statistics(result_file, flow_area)


def test_cell_statistics_refuses_a_table_of_another_width(result_file):
    with h5py.File(result_file, "r+") as f:
        block = f["Results/Output Blocks/Base Output"]
        del block["Summary/Cell Statistics"]
        stats = block.create_dataset("Summary/Cell Statistics", data=np.ones((1, 5)))
        stats.attrs["Row Value"] = np.array([b"Cell Max Depth"])
    with pytest.raises(Ras8ResultLayoutError, match="5 columns for the 3 cells"):
        Ras8Results.get_cell_statistics(result_file)


def test_culverts(result_file):
    barrels = Ras8Results.get_culvert_barrels(result_file)
    assert [(c, str(d)) for c, d in barrels.dtypes.items()] == _schema("ras8_culvert_barrels")
    flow = Ras8Results.get_culvert_timeseries(result_file)
    assert list(flow.columns) == ["Left", "Right"]
    np.testing.assert_allclose(flow.values, CULVERT_FLOW)


def test_culverts_empty_keeps_schema_dtypes(tmp_path: Path):
    path = tmp_path / "NoCulverts.h5"
    with h5py.File(path, "w"):
        pass
    barrels = Ras8Results.get_culvert_barrels(path)
    assert barrels.empty
    assert [(c, str(d)) for c, d in barrels.dtypes.items()] == _schema("ras8_culvert_barrels")


def test_backends_agree(result_file):
    pytest.importorskip("shapely")
    if not fast_hdf.available():
        pytest.skip("ras-commander-fast-hdf is not installed")
    _assert_backends_agree(result_file)


@needs_native_ras8
def test_native_reductions_run_natively(result_file):
    with fast_hdf.backend_scope("native"), fast_hdf.trace_reads() as trace:
        Ras8Results.get_mesh_max(result_file, "water_surface", include_geometry=False)
    routes = {(r["path"], r["backend"], r["route"]) for r in trace}
    depth = "/Results/Output Blocks/Base Output/2D Flow Areas/Mesh/Cell Depth"
    assert (depth, "native-typed", "temporal_reduce") in routes
    assert all(r["backend"].startswith("native") for r in trace)


@needs_native_ras8
def test_native_face_lines_and_velocity_magnitude(result_file):
    pytest.importorskip("shapely")
    with fast_hdf.backend_scope("native"), fast_hdf.trace_reads() as trace:
        speed = Ras8Results.get_mesh_max(result_file, "velocity", include_geometry=True)
    routes = {(r["path"], r["route"]) for r in trace}
    velocity = "/Results/Output Blocks/Base Output/2D Flow Areas/Mesh/Face Velocity"
    assert (velocity, "temporal_reduce") in routes
    assert ("/Geometry/2D Flow Areas/Mesh", "read_ras8_face_lines") in routes
    assert all(r["backend"].startswith("native") for r in trace)
    np.testing.assert_allclose(speed["max_value"], [1.5, 0.9])
    assert list(speed["max_time"]) == [pd.Timestamp("2000-01-01 01:00"), pd.Timestamp("2000-01-01 02:00")]
    assert list(speed.geometry.iloc[0].coords) == [(1.0, 0.0), (1.1, 0.5), (1.0, 1.0)]


def test_python_magnitude_reduction_matches_engine_rules(result_file):
    from ras_commander import fast_results

    with h5py.File(result_file, "r") as f:
        stored = f["Results/Output Blocks/Base Output/2D Flow Areas/Mesh/Face Velocity"]
        reduced = fast_results.temporal_reduce(stored, backend="h5py", magnitude=True)
    np.testing.assert_array_equal(reduced.maximum, np.float32([1.5, 0.9]))
    np.testing.assert_array_equal(reduced.peak_index, [1, 2])
    assert reduced.backend == "python"


def test_older_engine_falls_back_in_auto(result_file, monkeypatch):
    """An engine without the 0.5.2 Ras8 additions still gives the h5py result in auto."""
    pytest.importorskip("shapely")
    if not fast_hdf.available():
        pytest.skip("ras-commander-fast-hdf is not installed")
    real, failure, exc = fast_hdf._load_native()

    class _OldSession:  # no read_ras8_face_lines
        pass

    class _OldEngine:
        HdfSession = _OldSession

        def __getattr__(self, name):
            return getattr(real, name)

        @staticmethod
        def temporal_reduce(*args, **kwargs):
            if "magnitude" in kwargs:
                raise TypeError("temporal_reduce() got an unexpected keyword argument 'magnitude'")
            return real.temporal_reduce(*args, **kwargs)

    with fast_hdf.backend_scope("h5py"):
        expected = {name: Ras8Results.get_mesh_max(result_file, "velocity", include_geometry=geometry)
                    for name, geometry in (("plain", False), ("lines", True))}
    monkeypatch.setattr(fast_hdf, "_load_native", lambda: (_OldEngine(), failure, exc))
    with fast_hdf.backend_scope("auto"):
        pd.testing.assert_frame_equal(Ras8Results.get_mesh_max(result_file, "velocity", include_geometry=False),
                                      expected["plain"], check_exact=True)
        lines = Ras8Results.get_mesh_max(result_file, "velocity", include_geometry=True)
    assert [g.wkb for g in lines.geometry] == [g.wkb for g in expected["lines"].geometry]
    with fast_hdf.backend_scope("native"), pytest.raises(fast_hdf.FastHdfError):
        Ras8Results.get_mesh_faces(result_file)


def test_missing_samples_follow_reduction_rules(tmp_path: Path):
    path = _write_result(tmp_path / "Nan.h5")
    with h5py.File(path, "r+") as f:
        depth = f["Results/Output Blocks/Base Output/2D Flow Areas/Mesh/Cell Depth"]
        values = depth[()]
        values[:, 1] = np.nan
        values[1, 0] = np.inf
        depth[...] = values
    for mode in ("h5py", "native") if _native_ras8() else ("h5py",):
        with fast_hdf.backend_scope(mode):
            peak = Ras8Results.get_mesh_max(path, "depth", include_geometry=False)
        assert np.isnan(peak.loc[1, "max_value"]) and pd.isna(peak.loc[1, "max_time"])
        assert peak.loc[0, "max_value"] == 1.0  # infinity is a missing sample
        assert peak.loc[0, "max_time"] == pd.Timestamp("2000-01-01 02:00")


def test_older_layout_fails_clearly(tmp_path: Path):
    old = _write_result(tmp_path / "Old.h5", layout="1230")
    with pytest.raises(Ras8ResultLayoutError, match="Cell Depth.*0.1.0.1230-dev"):
        Ras8Results.get_mesh_max(old, include_geometry=False)
    with pytest.raises(FileNotFoundError):
        Ras8Results.get_output_times(tmp_path / "missing.h5")


def _live_install():
    try:
        return Ras8Install.resolve()
    except Ras8NotFoundError:
        return None


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_RAS8_LIVE") != "1" or _live_install() is None,
    reason="Set RAS_COMMANDER_RUN_RAS8_LIVE=1 with a Ras8 install to run",
)
def test_live_tulsa_results(tmp_path: Path):
    source = Ras8Examples.extract_project("Culverts Example - Tulsa", output_path=tmp_path)
    ras8 = init_ras8_project(source)
    run = Ras8Cmdr.compute_plan(ras8.plan_df.loc[0, "plan_name"], dest_folder=tmp_path / "run", ras_object=ras8)
    assert run.success, run.error

    summary = Ras8Results.get_result_summary(run)
    assert summary["software_version"].startswith(SUPPORTED_BUILD)
    assert summary["end_time"] == pd.Timestamp(run.result_info["EndTime"])
    assert summary["output_blocks"]["Base Output"] == run.result_info["ProfileCount"]

    peak = Ras8Results.get_mesh_max(run, "depth")
    stats = Ras8Results.get_cell_statistics(run)
    np.testing.assert_allclose(stats["Cell Max Depth"], peak["max_value"])  # agrees with Ras8's own summary
    assert peak["max_value"].max() > 0
    assert peak.crs is not None

    wse = Ras8Results.get_mesh_timeseries(run, "water_surface", element_ids=[int(peak["max_value"].idxmax())])
    cells = Ras8Results.get_mesh_cells(run, include_geometry=False)
    assert (wse.iloc[:, 0] >= cells.loc[wse.columns[0], "min_elevation"] - 1e-3).all()

    barrels = Ras8Results.get_culvert_barrels(run)
    flow = Ras8Results.get_culvert_timeseries(run)
    assert len(barrels) == flow.shape[1] > 0

    if fast_hdf.available():
        _assert_backends_agree(run.result_file, skip={"wse_ids"})
