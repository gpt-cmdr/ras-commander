from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from importlib import import_module
import logging
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import h5py
import pytest


ras_process_module = import_module("ras_commander.RasProcess")
RasProcess = ras_process_module.RasProcess
LOGGER_NAME = "ras_commander.RasProcess"


@pytest.fixture(autouse=True)
def _default_to_native_helper_runtime(monkeypatch):
    """Keep generic StoreMap unit tests independent of their test host."""
    monkeypatch.setattr(
        ras_process_module,
        "_is_wine_helper_runtime",
        lambda: False,
    )


def _messages(caplog, level):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno == level
    ]


def test_add_stored_map_creates_checked_expanded_results_plan_layer(tmp_path):
    rasmap_path = tmp_path / "Demo.rasmap"
    rasmap_path.write_text("<RASMapper><Results /></RASMapper>", encoding="utf-8")

    assert RasProcess._add_stored_map_to_rasmap(
        rasmap_path,
        "Demo.p01.hdf",
        "depth",
        "Max",
        "PipePumpUpgrade",
    )

    root = ET.parse(rasmap_path).getroot()
    plan_layer = root.find("./Results/Layer[@Type='RASResults']")

    assert plan_layer is not None
    assert plan_layer.get("Name") == "PipePumpUpgrade"
    assert plan_layer.get("Filename") == r".\Demo.p01.hdf"
    assert plan_layer.get("Checked") == "True"
    assert plan_layer.get("Expanded") == "True"

    map_layer = plan_layer.find("./Layer[@Type='RASResultsMap']")
    assert map_layer is not None
    assert map_layer.get("Name") == "Depth"

    params = map_layer.find("MapParameters")
    assert params is not None
    assert params.get("MapType") == "depth"
    assert params.get("OutputMode") == "Stored Current Terrain"
    assert params.get("StoredFilename") == r".\PipePumpUpgrade\Depth (Max).vrt"


@pytest.mark.parametrize("version", ["7.0", "7.0.2", "702", r"C:\HEC\7.0.2\Ras.exe"])
def test_mapper_compatible_hdf_normalizes_temporary_copy_and_restores_source(
    tmp_path, version,
):
    hdf_path = tmp_path / "Demo.p01.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        geometry = hdf.create_group("Geometry")
        geometry.attrs["Geometry Time"] = b"15Jul2026 19:33:14"
        flow_area = geometry.create_group("2D Flow Areas/area2")
        flow_area.attrs["Data Date"] = b"15Jul2026 19:33:21"
        flow_area.create_dataset("Cells Minimum Elevation", data=[1.0, 2.0])
        pipe_network = geometry.create_group("Pipe Networks/Network")
        pipe_network.create_dataset("Cell Property Table", data=[3.0])
        pump_stations = geometry.create_group("Pump Stations")
        pump_stations.create_dataset("Attributes", data=[4.0])

    original_bytes = hdf_path.read_bytes()
    with RasProcess._mapper_compatible_result_hdf(hdf_path, version) as mapped:
        assert mapped == hdf_path
        assert hdf_path.read_bytes() != original_bytes
        with h5py.File(hdf_path, "r") as hdf:
            geometry_time = hdf["Geometry"].attrs["Geometry Time"]
            data_date = hdf["Geometry/2D Flow Areas/area2"].attrs["Data Date"]
            if isinstance(geometry_time, bytes):
                geometry_time = geometry_time.decode()
            if isinstance(data_date, bytes):
                data_date = data_date.decode()
            assert geometry_time == "15Jul2026 07:33:14"
            assert data_date == "15Jul2026 07:33:21"

    assert hdf_path.read_bytes() == original_bytes
    assert not list(tmp_path.glob(".Demo.p01.hdf.*.mapper-*"))


def test_mapper_compatible_hdf_leaves_morning_geometry_unchanged(tmp_path):
    hdf_path = tmp_path / "Demo.p01.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        geometry = hdf.create_group("Geometry")
        geometry.attrs["Geometry Time"] = b"15Jul2026 06:17:31"
        geometry.create_dataset("Attributes", data=[1.0])

    original_bytes = hdf_path.read_bytes()
    with RasProcess._mapper_compatible_result_hdf(hdf_path, "7.0"):
        assert hdf_path.read_bytes() == original_bytes
    assert hdf_path.read_bytes() == original_bytes


def test_windows_extended_length_path_conversion_is_cross_platform(monkeypatch):
    monkeypatch.setattr(ras_process_module, "IS_WINDOWS", True)

    drive_path = r"C:\projects\Demo\PlanShort\Depth (Max).tif"
    unc_path = r"\\server\share\Demo\PlanShort\Depth (Max).tif"
    prefixed_drive_path = r"\\?\C:\projects\Demo\PlanShort\Depth (Max).tif"
    prefixed_unc_path = r"\\?\UNC\server\share\Demo\PlanShort\Depth (Max).tif"

    assert ras_process_module._windows_extended_length_path(drive_path) == (
        r"\\?\C:\projects\Demo\PlanShort\Depth (Max).tif"
    )
    assert ras_process_module._windows_extended_length_path(unc_path) == (
        r"\\?\UNC\server\share\Demo\PlanShort\Depth (Max).tif"
    )
    assert (
        ras_process_module._windows_extended_length_path(prefixed_drive_path)
        == prefixed_drive_path
    )
    assert (
        ras_process_module._windows_extended_length_path(prefixed_unc_path)
        == prefixed_unc_path
    )

    monkeypatch.setattr(ras_process_module, "IS_WINDOWS", False)
    assert ras_process_module._windows_extended_length_path(unc_path) == unc_path


@pytest.mark.parametrize(
    ("directory", "expected_scan_path"),
    [
        (
            r"C:\projects\Demo\PlanShort",
            r"\\?\C:\projects\Demo\PlanShort",
        ),
        (
            r"\\server\share\Demo\PlanShort",
            r"\\?\UNC\server\share\Demo\PlanShort",
        ),
    ],
)
def test_glob_paths_scans_with_extended_length_drive_and_unc_paths(
    monkeypatch,
    directory,
    expected_scan_path,
):
    scanned_paths = []

    def fake_scandir(path):
        scanned_paths.append(path)
        return nullcontext(
            [
                SimpleNamespace(name="WSE (Max).Terrain.tif"),
                SimpleNamespace(name="Depth (Max).Terrain B.tif"),
                SimpleNamespace(name="Depth (Max).Terrain A.tif"),
            ]
        )

    monkeypatch.setattr(ras_process_module, "IS_WINDOWS", True)
    monkeypatch.setattr(ras_process_module.os, "scandir", fake_scandir)

    matches = ras_process_module._glob_paths(directory, "Depth (Max)*.tif")

    assert scanned_paths == [expected_scan_path]
    assert [path.name for path in matches] == [
        "Depth (Max).Terrain A.tif",
        "Depth (Max).Terrain B.tif",
    ]


class _DummyRas:
    def __init__(self, project_folder: Path, project_name: str = "Demo"):
        self.project_folder = project_folder
        self.project_name = project_name
        self.ras_exe_path = project_folder / "hecras" / "Ras.exe"

    def check_initialized(self):
        return None


def _configure_store_maps_test(monkeypatch, tmp_path):
    """Create the minimum real-file layout needed by ``store_maps``."""
    project_name = "Demo"
    output_dir = tmp_path / "PlanShort"
    custom_output_dir = tmp_path / "custom_maps"
    rasmap_path = tmp_path / f"{project_name}.rasmap"
    plan_hdf_path = tmp_path / f"{project_name}.p01.hdf"

    (tmp_path / "hecras").mkdir()
    (tmp_path / "hecras" / "Ras.exe").write_text("", encoding="utf-8")
    output_dir.mkdir()
    custom_output_dir.mkdir()
    plan_hdf_path.write_text("", encoding="utf-8")
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Results>
    <Layer Name="PlanShort" Filename="Demo.p01.hdf" />
  </Results>
</RASMapper>
""",
        encoding="utf-8",
    )

    ras_obj = _DummyRas(project_folder=tmp_path, project_name=project_name)
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_rasmap_path",
        staticmethod(lambda ras_object=None: rasmap_path),
    )
    monkeypatch.setattr(
        RasProcess,
        "_get_plan_short_id",
        staticmethod(lambda hdf_path: "PlanShort"),
    )
    monkeypatch.setattr(
        RasProcess,
        "_remove_stored_maps_from_rasmap",
        staticmethod(lambda *args, **kwargs: 0),
    )
    monkeypatch.setattr(
        RasProcess,
        "_add_stored_map_to_rasmap",
        staticmethod(lambda *args, **kwargs: True),
    )
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_water_surface_render_mode",
        staticmethod(lambda ras_object=None: "horizontal"),
    )
    return ras_obj, output_dir, custom_output_dir


def test_store_map_worker_count_respects_memory_and_cpu_limits(monkeypatch):
    memory = SimpleNamespace(
        total=32 * 1024**3,
        available=10 * 1024**3,
    )
    monkeypatch.setattr(ras_process_module.os, "cpu_count", lambda: 8)
    monkeypatch.setattr("psutil.virtual_memory", lambda: memory)

    assert (
        ras_process_module._resolve_store_map_worker_count(
            max_workers=None,
            job_count=6,
            memory_per_worker_mb=600,
            reserve_memory_mb=4096,
        )
        == 3
    )
    assert (
        ras_process_module._resolve_store_map_worker_count(
            max_workers=2,
            job_count=6,
            memory_per_worker_mb=600,
            reserve_memory_mb=4096,
        )
        == 2
    )


def test_store_map_worker_memory_estimate_uses_uncompressed_terrain_grid(
    monkeypatch,
    tmp_path,
):
    class FakeRaster:
        width = 28_916
        height = 26_316
        dtypes = ("float32",)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(ras_process_module, "HAS_RASTERIO", True)
    monkeypatch.setattr(
        ras_process_module.rasterio,
        "open",
        lambda _path: FakeRaster(),
    )

    surface_bytes = 28_916 * 26_316 * 4
    expected_mb = (surface_bytes * 4 + 512 * 1024**2 + 1024**2 - 1) // 1024**2
    assert (
        ras_process_module._estimate_store_map_worker_memory_mb(
            (tmp_path / "Terrain.tif",),
            configured_floor_mb=600,
        )
        == expected_mb
    )


def test_store_map_worker_memory_estimate_keeps_configured_floor(monkeypatch):
    monkeypatch.setattr(ras_process_module, "HAS_RASTERIO", False)

    assert (
        ras_process_module._estimate_store_map_worker_memory_mb(
            (Path("Terrain.tif"),),
            configured_floor_mb=2048,
        )
        == 2048
    )


def test_spring_river_memory_estimate_limits_32_gib_host_to_one_worker(
    monkeypatch,
    tmp_path,
):
    class FakeRaster:
        width = 28_916
        height = 26_316
        dtypes = ("float32",)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    memory = SimpleNamespace(
        total=32 * 1024**3,
        available=24 * 1024**3,
    )
    monkeypatch.setattr(ras_process_module, "HAS_RASTERIO", True)
    monkeypatch.setattr(ras_process_module.os, "cpu_count", lambda: 8)
    monkeypatch.setattr("psutil.virtual_memory", lambda: memory)
    monkeypatch.setattr(
        ras_process_module.rasterio,
        "open",
        lambda _path: FakeRaster(),
    )

    estimated_mb = ras_process_module._estimate_store_map_worker_memory_mb(
        (tmp_path / "Terrain (2).tif",),
        configured_floor_mb=600,
    )

    assert estimated_mb > 12_000
    assert (
        ras_process_module._resolve_store_map_worker_count(
            max_workers=None,
            job_count=3,
            memory_per_worker_mb=estimated_mb,
            reserve_memory_mb=4096,
        )
        == 1
    )


def test_store_maps_parallel_runs_individual_helpers_and_moves_outputs(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, custom_output_dir = _configure_store_maps_test(
        monkeypatch,
        tmp_path,
    )
    state_lock = threading.Lock()
    state = {"active": 0, "maximum": 0, "calls": []}
    # All three helpers must be running at once; a fixed sleep let a loaded
    # machine serialise them. A serial implementation breaks the barrier.
    all_running = threading.Barrier(3)

    monkeypatch.setattr(
        RasProcess,
        "estimate_store_map_resources",
        staticmethod(
            lambda *_args, **_kwargs: SimpleNamespace(
                selected_workers=3,
                estimated_worker_private_mb=600,
                effective_reserve_mb=4096,
                memory_limit=3,
            )
        ),
    )
    monkeypatch.setattr(
        ras_process_module,
        "_store_map_admission_reasons",
        lambda _estimate: (),
    )

    def fail_store_all_maps(**_kwargs):
        raise AssertionError("parallel path must not call StoreAllMaps")

    def fake_run_store_map_helper(**kwargs):
        with state_lock:
            state["active"] += 1
            state["maximum"] = max(state["maximum"], state["active"])
            state["calls"].append(kwargs)
        try:
            all_running.wait(timeout=30)
            output_base = Path(kwargs["output_base_path"])
            output_base.with_name(output_base.name + ".Terrain.tif").write_text(
                kwargs["map_type"],
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(
                args=["RasStoreMapHelper.exe"],
                returncode=0,
                stdout="RESULT_SUCCESS=True",
                stderr="",
            )
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fail_store_all_maps,
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_map_helper",
        fake_run_store_map_helper,
    )

    results = RasProcess.store_maps(
        plan_number="01",
        output_path=custom_output_dir,
        profile="Max",
        wse=True,
        depth=True,
        velocity=True,
        fix_georef=False,
        ras_object=ras_obj,
        max_workers=None,
    )

    assert state["maximum"] == 3
    assert {call["map_type"] for call in state["calls"]} == {
        "WSEL",
        "Depth",
        "Velocity",
    }
    assert all(call["gdal_num_threads"] == 1 for call in state["calls"])
    assert results == {
        "wse": [custom_output_dir / "WSE (Max).Terrain.tif"],
        "depth": [custom_output_dir / "Depth (Max).Terrain.tif"],
        "velocity": [custom_output_dir / "Velocity (Max).Terrain.tif"],
    }
    assert not list(output_dir.glob("*.tif"))


def test_store_maps_parallel_rejects_shared_postprocessing_products(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    calls = []

    def fake_store_all_maps(**kwargs):
        calls.append(kwargs)
        (output_dir / "Depth (Max).tif").write_text("depth", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 1",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_store_all_maps,
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_map_helper",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsupported parallel request must fall back")
        ),
    )

    with pytest.raises(ValueError, match="inundation boundary"):
        RasProcess.store_maps(
            plan_number="01",
            profile="Max",
            wse=False,
            depth=True,
            velocity=False,
            froude=True,
            inundation_boundary=True,
            fix_georef=False,
            ras_object=ras_obj,
            max_workers=3,
        )

    assert calls == []


def test_store_maps_caps_wine_parallel_request_to_serial(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    estimated_workers = []
    aggregate_calls = []

    def fake_estimate(_plan_number, *, map_types, performance, **_kwargs):
        assert map_types == ["wse", "depth", "velocity"]
        estimated_workers.append(performance.max_workers)
        return SimpleNamespace(selected_workers=1)

    def fake_store_all_maps(**kwargs):
        aggregate_calls.append(kwargs)
        for name in ("WSE", "Depth", "Velocity"):
            (output_dir / f"{name} (Max).Terrain.tif").write_text(
                name,
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 3",
            stderr="",
        )

    monkeypatch.setattr(ras_process_module, "_is_wine_helper_runtime", lambda: True)
    monkeypatch.setattr(
        RasProcess,
        "estimate_store_map_resources",
        staticmethod(fake_estimate),
    )
    monkeypatch.setattr(
        ras_process_module,
        "_wait_for_store_map_admission",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_store_all_maps,
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_map_helper",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Wine must use the serialized StoreAllMaps path")
        ),
    )

    with pytest.warns(RuntimeWarning, match="under Wine is serialized"):
        results = RasProcess.store_maps(
            plan_number="01",
            profile="Max",
            wse=True,
            depth=True,
            velocity=True,
            fix_georef=False,
            ras_object=ras_obj,
            max_workers=3,
        )

    # The terrain-sized estimate models independent StoreMap helpers, not the
    # aggregate StoreAllMaps helper used by the Wine fallback.
    assert estimated_workers == []
    assert len(aggregate_calls) == 1
    assert set(results) == {"wse", "depth", "velocity"}


def test_store_maps_auto_falls_back_for_shared_postprocessing_products(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    calls = []

    def fake_store_all_maps(**kwargs):
        calls.append(kwargs)
        (output_dir / "Depth (Max).tif").write_text("depth", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 1",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_store_all_maps,
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_map_helper",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("auto mode must use the ordered StoreAllMaps path")
        ),
    )
    monkeypatch.setattr(
        ras_process_module,
        "_wait_for_store_map_admission",
        lambda *_args, **_kwargs: None,
    )

    results = RasProcess.store_maps(
        plan_number="01",
        profile="Max",
        wse=False,
        depth=True,
        velocity=False,
        froude=False,
        inundation_boundary=True,
        fix_georef=False,
        ras_object=ras_obj,
        max_workers=None,
    )

    assert len(calls) == 1
    assert results["depth"] == [output_dir / "Depth (Max).tif"]


def test_store_maps_auto_adr_only_uses_nonempty_resource_request(
    monkeypatch,
    tmp_path,
):
    ras_obj, _, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    estimated_types = []

    def fake_estimate(_plan_number, map_types, **_kwargs):
        estimated_types.append(list(map_types))
        return SimpleNamespace(selected_workers=1)

    monkeypatch.setattr(
        RasProcess,
        "estimate_store_map_resources",
        staticmethod(fake_estimate),
    )
    monkeypatch.setattr(
        ras_process_module,
        "_store_map_admission_reasons",
        lambda _estimate: (),
    )
    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        lambda **_kwargs: subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 1",
            stderr="",
        ),
    )

    RasProcess.store_maps(
        plan_number="01",
        profile="Max",
        wse=False,
        depth=False,
        velocity=False,
        arrival_time=True,
        fix_georef=False,
        ras_object=ras_obj,
        performance=ras_process_module.StoreMapPerformanceOptions(
            max_workers=None
        ),
    )

    assert estimated_types == [["arrival_time"]]


def test_store_maps_explicit_serial_policy_checks_live_admission(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    estimate = SimpleNamespace(selected_workers=1)
    admitted = []
    monkeypatch.setattr(
        RasProcess,
        "estimate_store_map_resources",
        staticmethod(lambda *_args, **_kwargs: estimate),
    )
    monkeypatch.setattr(
        ras_process_module,
        "_wait_for_store_map_admission",
        lambda actual, options: admitted.append((actual, options)),
    )

    def fake_store_all_maps(**_kwargs):
        (output_dir / "Depth (Max).tif").write_text("depth", encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "ok", "")

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_store_all_maps,
    )
    performance = ras_process_module.StoreMapPerformanceOptions(max_workers=1)

    result = RasProcess.store_maps(
        plan_number="01",
        profile="Max",
        wse=False,
        depth=True,
        velocity=False,
        fix_georef=False,
        ras_object=ras_obj,
        performance=performance,
    )

    assert result["depth"] == [output_dir / "Depth (Max).tif"]
    assert admitted == [(estimate, performance)]


def test_store_maps_raises_on_helper_failure_instead_of_returning_stale_output(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, custom_output_dir = _configure_store_maps_test(
        monkeypatch,
        tmp_path,
    )
    stale_default = output_dir / "Depth (Max).tif"
    stale_custom = custom_output_dir / "Depth (Max).tif"
    stale_default.write_text("old-default", encoding="utf-8")
    stale_custom.write_text("old-custom", encoding="utf-8")

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        lambda **kwargs: subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=9,
            stdout="",
            stderr="renderer failed\nextra diagnostic",
        ),
    )

    with pytest.raises(
        RuntimeError,
        match=r"StoreAllMaps failed for plan 01 \(exit code 9\): renderer failed",
    ):
        RasProcess.store_maps(
            plan_number="01",
            output_path=custom_output_dir,
            profile="Max",
            wse=False,
            depth=True,
            velocity=False,
            fix_georef=False,
            ras_object=ras_obj,
        )

    assert stale_default.read_text(encoding="utf-8") == "old-default"
    assert stale_custom.read_text(encoding="utf-8") == "old-custom"


def test_store_maps_success_without_fresh_output_does_not_return_stale_file(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, custom_output_dir = _configure_store_maps_test(
        monkeypatch,
        tmp_path,
    )
    (output_dir / "Depth (Max).tif").write_text("old-default", encoding="utf-8")
    stale_custom = custom_output_dir / "Depth (Max).tif"
    stale_custom.write_text("old-custom", encoding="utf-8")

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        lambda **kwargs: subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 0",
            stderr="",
        ),
    )

    result = RasProcess.store_maps(
        plan_number="01",
        output_path=custom_output_dir,
        profile="Max",
        wse=False,
        depth=True,
        velocity=False,
        fix_georef=False,
        ras_object=ras_obj,
    )

    assert result == {}
    assert stale_custom.read_text(encoding="utf-8") == "old-custom"


def test_store_maps_serializes_concurrent_calls_for_same_project(
    monkeypatch,
    tmp_path,
):
    ras_obj, output_dir, first_output = _configure_store_maps_test(
        monkeypatch,
        tmp_path,
    )
    second_output = tmp_path / "custom_maps_2"
    state_lock = threading.Lock()
    state = {"active": 0, "maximum": 0, "calls": 0}

    def fake_run_store_all_maps_helper(**kwargs):
        with state_lock:
            state["active"] += 1
            state["maximum"] = max(state["maximum"], state["active"])
            state["calls"] += 1
            call_number = state["calls"]
        try:
            time.sleep(0.1)
            (output_dir / "Depth (Max).tif").write_text(
                f"depth-{call_number}",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(
                args=["RasStoreMapHelper.exe"],
                returncode=0,
                stdout="Maps generated: 1",
                stderr="",
            )
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_run_store_all_maps_helper,
    )

    def run(output_path):
        return RasProcess.store_maps(
            plan_number="01",
            output_path=output_path,
            profile="Max",
            wse=False,
            depth=True,
            velocity=False,
            fix_georef=False,
            ras_object=ras_obj,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(run, first_output),
            executor.submit(run, second_output),
        ]
        results = [future.result() for future in futures]

    assert state["maximum"] == 1
    assert results[0]["depth"] == [first_output / "Depth (Max).tif"]
    assert results[1]["depth"] == [second_output / "Depth (Max).tif"]
    assert not (tmp_path / ".Demo.storemaps.lock").exists()
    assert not list(tmp_path.glob("*.rasmap.*.bak"))


def test_store_maps_moves_overwritten_outputs_to_custom_path(
    monkeypatch, tmp_path, caplog
):
    project_folder = tmp_path
    project_name = "Demo"
    output_dir = project_folder / "PlanShort"
    custom_output_dir = project_folder / "custom_maps"
    rasmap_path = project_folder / f"{project_name}.rasmap"
    plan_hdf_path = project_folder / f"{project_name}.p01.hdf"

    (project_folder / "hecras").mkdir()
    (project_folder / "hecras" / "Ras.exe").write_text("", encoding="utf-8")
    plan_hdf_path.write_text("", encoding="utf-8")
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Results>
    <Layer Name="PlanShort" Filename="Demo.p01.hdf" />
  </Results>
</RASMapper>
""",
        encoding="utf-8",
    )

    output_dir.mkdir()
    (output_dir / "WSE (Max).tif").write_text("old", encoding="utf-8")

    ras_obj = _DummyRas(project_folder=project_folder, project_name=project_name)

    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_rasmap_path",
        staticmethod(lambda ras_object=None: rasmap_path),
    )
    monkeypatch.setattr(
        RasProcess,
        "_get_plan_short_id",
        staticmethod(lambda hdf_path: "PlanShort"),
    )
    monkeypatch.setattr(
        RasProcess,
        "_remove_stored_maps_from_rasmap",
        staticmethod(lambda *args, **kwargs: 0),
    )
    monkeypatch.setattr(
        RasProcess,
        "_add_stored_map_to_rasmap",
        staticmethod(lambda *args, **kwargs: True),
    )
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_water_surface_render_mode",
        staticmethod(lambda ras_object=None: "horizontal"),
    )

    def fake_run_store_all_maps_helper(**kwargs):
        (output_dir / "WSE (Max).tif").write_text("newer", encoding="utf-8")
        (output_dir / "Depth (Max).tif").write_text("depth-map", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 2",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_run_store_all_maps_helper,
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        results = RasProcess.store_maps(
            plan_number="01",
            output_path=custom_output_dir,
            profile="Max",
            wse=True,
            depth=True,
            velocity=False,
            clear_existing=True,
            fix_georef=False,
            ras_object=ras_obj,
        )

    assert results["wse"] == [custom_output_dir / "WSE (Max).tif"]
    assert results["depth"] == [custom_output_dir / "Depth (Max).tif"]
    assert (custom_output_dir / "WSE (Max).tif").read_text(encoding="utf-8") == "newer"
    assert (custom_output_dir / "Depth (Max).tif").read_text(
        encoding="utf-8"
    ) == "depth-map"
    assert not (output_dir / "WSE (Max).tif").exists()
    assert not (output_dir / "Depth (Max).tif").exists()
    info_messages = _messages(caplog, logging.INFO)
    assert info_messages == [
        "StoreAllMaps complete: plan=01; mode=horizontal; map_types=2; files=2"
    ]
    assert not any(str(tmp_path) in message for message in info_messages)


def test_store_maps_leaves_unchanged_files_in_default_folder(monkeypatch, tmp_path):
    project_folder = tmp_path
    project_name = "Demo"
    output_dir = project_folder / "PlanShort"
    custom_output_dir = project_folder / "custom_maps"
    rasmap_path = project_folder / f"{project_name}.rasmap"
    plan_hdf_path = project_folder / f"{project_name}.p01.hdf"

    (project_folder / "hecras").mkdir()
    (project_folder / "hecras" / "Ras.exe").write_text("", encoding="utf-8")
    plan_hdf_path.write_text("", encoding="utf-8")
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Results>
    <Layer Name="PlanShort" Filename="Demo.p01.hdf" />
  </Results>
</RASMapper>
""",
        encoding="utf-8",
    )

    output_dir.mkdir()
    benchmark_path = output_dir / "manual_benchmark.tif"
    benchmark_path.write_text("keep-me", encoding="utf-8")

    ras_obj = _DummyRas(project_folder=project_folder, project_name=project_name)

    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_rasmap_path",
        staticmethod(lambda ras_object=None: rasmap_path),
    )
    monkeypatch.setattr(
        RasProcess,
        "_get_plan_short_id",
        staticmethod(lambda hdf_path: "PlanShort"),
    )
    monkeypatch.setattr(
        RasProcess,
        "_remove_stored_maps_from_rasmap",
        staticmethod(lambda *args, **kwargs: 0),
    )
    monkeypatch.setattr(
        RasProcess,
        "_add_stored_map_to_rasmap",
        staticmethod(lambda *args, **kwargs: True),
    )
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_water_surface_render_mode",
        staticmethod(lambda ras_object=None: "horizontal"),
    )

    def fake_run_store_all_maps_helper(**kwargs):
        (output_dir / "Depth (Max).tif").write_text("depth-map", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 1",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_run_store_all_maps_helper,
    )

    results = RasProcess.store_maps(
        plan_number="01",
        output_path=custom_output_dir,
        profile="Max",
        wse=False,
        depth=True,
        velocity=False,
        clear_existing=True,
        fix_georef=False,
        ras_object=ras_obj,
    )

    assert results["depth"] == [custom_output_dir / "Depth (Max).tif"]
    assert benchmark_path.exists()
    assert benchmark_path.read_text(encoding="utf-8") == "keep-me"
    assert not (custom_output_dir / "manual_benchmark.tif").exists()


def test_store_maps_at_timesteps_routes_each_timestamp(monkeypatch, tmp_path, caplog):
    ras_obj = _DummyRas(project_folder=tmp_path)
    available = [
        "04FEB2024 00:00:00",
        "04FEB2024 01:00:00",
        "04FEB2024 02:00:00",
    ]
    calls = []

    monkeypatch.setattr(
        RasProcess,
        "get_plan_timestamps",
        staticmethod(lambda plan_number, ras_object=None: available),
    )

    def fake_store_maps(**kwargs):
        calls.append(kwargs)
        return {"depth": [tmp_path / f"{kwargs['profile']}.tif"]}

    monkeypatch.setattr(RasProcess, "store_maps", staticmethod(fake_store_maps))

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        results = RasProcess.store_maps_at_timesteps(
            plan_number="02",
            output_path=tmp_path / "depth_frames",
            timesteps=[0, "2024-02-04 02:00"],
            depth=True,
            velocity=False,
            fix_georef=False,
            ras_object=ras_obj,
        )

    assert list(results) == ["04FEB2024 00:00:00", "04FEB2024 02:00:00"]
    assert [call["profile"] for call in calls] == list(results)
    assert all(call["plan_number"] == "02" for call in calls)
    assert all(call["depth"] is True and call["velocity"] is False for call in calls)
    assert all(call["_log_summary"] is False for call in calls)
    info_messages = _messages(caplog, logging.INFO)
    assert info_messages == [
        "StoreAllMaps timesteps complete: plan=02; timesteps=2; map_types=1; files=2"
    ]
    assert not any(str(tmp_path) in message for message in info_messages)


def test_add_stored_map_rasmap_setup_logs_debug_not_info(tmp_path, caplog):
    rasmap_path = tmp_path / "Demo.rasmap"
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Geometries />
</RASMapper>
""",
        encoding="utf-8",
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        assert RasProcess._add_stored_map_to_rasmap(
            rasmap_path=rasmap_path,
            plan_hdf_filename="Demo.p01.hdf",
            map_type="depth",
            profile_name="Max",
            output_folder="PlanShort",
        )

    assert _messages(caplog, logging.INFO) == []

    caplog.clear()
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Geometries />
</RASMapper>
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        assert RasProcess._add_stored_map_to_rasmap(
            rasmap_path=rasmap_path,
            plan_hdf_filename="Demo.p01.hdf",
            map_type="depth",
            profile_name="Max",
            output_folder="PlanShort",
        )

    debug_messages = _messages(caplog, logging.DEBUG)
    assert any(
        "Created Results element in rasmap" in message for message in debug_messages
    )
    assert any(
        "Created plan layer 'PlanShort' in rasmap" in message
        for message in debug_messages
    )


def test_projection_info_discovers_all_tiffs_associated_with_terrain_hdf(tmp_path):
    terrain_dir = tmp_path / "Terrain"
    terrain_dir.mkdir()
    terrain_hdf = terrain_dir / "Composite Terrain.hdf"
    terrain_hdf.write_bytes(b"")
    expected_paths = (
        terrain_dir / "Composite Terrain.East.tif",
        terrain_dir / "Composite Terrain.West.tif",
    )
    for terrain_path in reversed(expected_paths):
        terrain_path.write_bytes(b"")
    (terrain_dir / "Unrelated Terrain.tif").write_bytes(b"")

    rasmap_path = tmp_path / "Demo.rasmap"
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Terrains>
    <Layer Name="Composite Terrain" Filename="./Terrain/Composite Terrain.hdf" />
  </Terrains>
</RASMapper>
""",
        encoding="utf-8",
    )

    projection_info = RasProcess._get_projection_info(rasmap_path)

    assert projection_info.terrain_path == expected_paths[0]
    assert projection_info.terrain_paths == expected_paths


def test_projection_info_ignores_explicitly_unchecked_terrain_layers(tmp_path):
    terrain_dir = tmp_path / "Terrain"
    terrain_dir.mkdir()
    active_hdf = terrain_dir / "Active.hdf"
    inactive_hdf = terrain_dir / "Inactive.hdf"
    active_hdf.write_bytes(b"")
    inactive_hdf.write_bytes(b"")
    active_tif = terrain_dir / "Active.Source.tif"
    inactive_tif = terrain_dir / "Inactive.Source.tif"
    active_tif.write_bytes(b"")
    inactive_tif.write_bytes(b"")
    rasmap_path = tmp_path / "Demo.rasmap"
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Terrains>
    <Layer Name="Active" Type="TerrainLayer" Checked="True"
           Filename="./Terrain/Active.hdf"><Surface On="True" /></Layer>
    <Layer Name="Inactive" Type="TerrainLayer" Checked="False"
           Filename="./Terrain/Inactive.hdf"><Surface On="False" /></Layer>
  </Terrains>
</RASMapper>
""",
        encoding="utf-8",
    )

    projection_info = RasProcess._get_projection_info(rasmap_path)

    assert projection_info.terrain_path == active_tif
    assert projection_info.terrain_paths == (active_tif,)


def test_terrain_for_stored_map_matches_each_stem_and_rejects_unmatched(tmp_path):
    east_terrain = tmp_path / "Composite Terrain.East.tif"
    west_terrain = tmp_path / "Composite Terrain.West.tif"
    terrain_paths = (east_terrain, west_terrain)

    assert (
        RasProcess._terrain_for_stored_map(
            tmp_path / "Depth (Max).Composite Terrain.East.tif",
            terrain_paths,
        )
        == east_terrain
    )
    assert (
        RasProcess._terrain_for_stored_map(
            tmp_path / "Depth (Max).Composite Terrain.West.tif",
            terrain_paths,
        )
        == west_terrain
    )
    assert (
        RasProcess._terrain_for_stored_map(
            tmp_path / "Depth (Max).Unknown Terrain.tif",
            terrain_paths,
        )
        is None
    )


def test_store_maps_applies_each_terrain_transform_to_its_output_tile(
    monkeypatch,
    tmp_path,
):
    rasterio = pytest.importorskip("rasterio")
    np = pytest.importorskip("numpy")
    from rasterio.crs import CRS
    from rasterio.transform import from_origin

    output_dir = tmp_path / "PlanShort"
    terrain_dir = tmp_path / "Terrain"
    terrain_dir.mkdir()
    (tmp_path / "hecras").mkdir()
    (tmp_path / "hecras" / "Ras.exe").write_bytes(b"")
    (tmp_path / "Demo.p01.hdf").write_bytes(b"")
    (terrain_dir / "Composite Terrain.hdf").write_bytes(b"")

    rasmap_path = tmp_path / "Demo.rasmap"
    rasmap_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<RASMapper>
  <Terrains>
    <Layer Name="Composite Terrain" Filename="./Terrain/Composite Terrain.hdf" />
  </Terrains>
  <Results>
    <Layer Name="PlanShort" Filename="Demo.p01.hdf" />
  </Results>
</RASMapper>
""",
        encoding="utf-8",
    )

    terrain_transforms = {
        "East": from_origin(1000, 2000, 10, 10),
        "West": from_origin(5000, 8000, 25, 25),
    }
    crs = CRS.from_epsg(2871)
    data = np.arange(9, dtype="float32").reshape(3, 3)
    for tile_name, transform in terrain_transforms.items():
        terrain_path = terrain_dir / f"Composite Terrain.{tile_name}.tif"
        with rasterio.open(
            terrain_path,
            "w",
            driver="GTiff",
            height=3,
            width=3,
            count=1,
            dtype="float32",
            crs=crs,
            transform=transform,
        ) as dst:
            dst.write(data, 1)

    ras_obj = _DummyRas(project_folder=tmp_path)
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_rasmap_path",
        staticmethod(lambda ras_object=None: rasmap_path),
    )
    monkeypatch.setattr(
        RasProcess,
        "_get_plan_short_id",
        staticmethod(lambda hdf_path: "PlanShort"),
    )
    monkeypatch.setattr(
        RasProcess,
        "_remove_stored_maps_from_rasmap",
        staticmethod(lambda *args, **kwargs: 0),
    )
    monkeypatch.setattr(
        RasProcess,
        "_add_stored_map_to_rasmap",
        staticmethod(lambda *args, **kwargs: True),
    )
    monkeypatch.setattr(
        ras_process_module.RasMap,
        "get_water_surface_render_mode",
        staticmethod(lambda ras_object=None: "horizontal"),
    )

    raw_transform = from_origin(10, 20, 1, 1)

    def fake_run_store_all_maps_helper(**kwargs):
        for tile_name in terrain_transforms:
            output_path = output_dir / f"Depth (Max).Composite Terrain.{tile_name}.tif"
            with rasterio.open(
                output_path,
                "w",
                driver="GTiff",
                height=3,
                width=3,
                count=1,
                dtype="float32",
                transform=raw_transform,
            ) as dst:
                dst.write(data, 1)
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 2",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        fake_run_store_all_maps_helper,
    )

    results = RasProcess.store_maps(
        plan_number="01",
        profile="Max",
        wse=False,
        depth=True,
        velocity=False,
        clear_existing=True,
        fix_georef=True,
        ras_object=ras_obj,
    )

    expected_outputs = [
        output_dir / f"Depth (Max).Composite Terrain.{tile_name}.tif"
        for tile_name in terrain_transforms
    ]
    assert results["depth"] == expected_outputs
    for tile_name, output_path in zip(terrain_transforms, expected_outputs):
        with rasterio.open(output_path) as src:
            assert src.crs == crs
            assert src.transform == terrain_transforms[tile_name]


def test_fix_georeferencing_rewrites_compressed_tiff(tmp_path):
    rasterio = __import__("pytest").importorskip("rasterio")
    np = __import__("pytest").importorskip("numpy")
    from rasterio.crs import CRS
    from rasterio.transform import from_origin

    terrain_path = tmp_path / "terrain.tif"
    depth_path = tmp_path / "depth.tif"
    terrain_transform = from_origin(1000, 2000, 10, 10)
    raw_transform = from_origin(0, 0, 1, 1)
    data = np.arange(9, dtype="float32").reshape(3, 3)

    terrain_profile = {
        "driver": "GTiff",
        "height": 3,
        "width": 3,
        "count": 1,
        "dtype": "float32",
        "crs": CRS.from_epsg(2871),
        "transform": terrain_transform,
    }
    with rasterio.open(terrain_path, "w", **terrain_profile) as dst:
        dst.write(data, 1)

    depth_profile = dict(terrain_profile)
    depth_profile.update(
        crs=None,
        transform=raw_transform,
        compress="deflate",
        tiled=True,
        blockxsize=16,
        blockysize=16,
        nodata=-9999.0,
    )
    with rasterio.open(depth_path, "w", **depth_profile) as dst:
        dst.write(data, 1)

    assert RasProcess._fix_georeferencing(depth_path, None, terrain_path)

    with rasterio.open(depth_path) as src:
        assert src.crs == CRS.from_epsg(2871)
        assert src.transform == terrain_transform
        assert np.array_equal(src.read(1), data)


def test_drop_unreadable_tifs_removes_corrupt_stored_map(tmp_path):
    pytest = __import__("pytest")
    rasterio = pytest.importorskip("rasterio")
    np = pytest.importorskip("numpy")
    from rasterio.transform import from_origin

    valid_path = tmp_path / "Depth (04FEB2024 00 00 00).tif"
    corrupt_path = tmp_path / "Depth (04FEB2024 01 00 00).tif"

    with rasterio.open(
        valid_path,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float32",
        transform=from_origin(1000, 2000, 10, 10),
    ) as dst:
        dst.write(np.ones((2, 2), dtype="float32"), 1)

    corrupt_path.write_bytes(b"not a readable tiff")

    results = RasProcess._drop_unreadable_tifs({"depth": [valid_path, corrupt_path]})

    assert results["depth"] == [valid_path]
    assert valid_path.exists()
    assert not corrupt_path.exists()


def test_drop_unreadable_tifs_preserves_vector_outputs(tmp_path):
    boundary = tmp_path / "Inundation Boundary.shp"
    boundary.write_bytes(b"vector-output")

    results = RasProcess._drop_unreadable_tifs({"inundation_boundary": [boundary]})

    assert results["inundation_boundary"] == [boundary]
    assert boundary.read_bytes() == b"vector-output"


@pytest.mark.parametrize("hour", ["06", "19"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_mapper_staging_preserves_readonly_source_on_exit(tmp_path, monkeypatch, hour, interrupt):
    import stat
    path = tmp_path / "Readonly.p01.hdf"
    with h5py.File(path, "w") as hdf:
        hdf.create_group("Geometry").attrs["Geometry Time"] = f"15Jul2026 {hour}:33:14".encode()
    path.chmod(stat.S_IRUSR)
    original_bytes, original_mode = path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
    normalize = RasProcess._normalize_mapper_geometry_timestamps
    def checked(copy):
        # Explicit mode check reproduces the Windows write/delete restriction
        # even on POSIX hosts whose test account can bypass mode bits.
        assert copy.stat().st_mode & stat.S_IWUSR, "Mapper's private staging copy must be writable"
        return normalize(copy)
    monkeypatch.setattr(RasProcess, "_normalize_mapper_geometry_timestamps", checked)
    try:
        if interrupt:
            with pytest.raises(RuntimeError, match="Interrupted mapping"):
                with RasProcess._mapper_compatible_result_hdf(path, "7.0.1"):
                    raise RuntimeError("Interrupted mapping")
        else:
            with RasProcess._mapper_compatible_result_hdf(path, "7.0.1") as mapped:
                assert mapped == path
        assert path.read_bytes() == original_bytes
        assert stat.S_IMODE(path.stat().st_mode) == original_mode
        assert not list(tmp_path.glob("*.mapper-*"))
    finally:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_mapper_staging_keeps_original_if_swap_and_restore_fail(tmp_path, monkeypatch):
    path = tmp_path / "Original.p01.hdf"
    path.write_bytes(b"irreplaceable original")
    monkeypatch.setattr(RasProcess, "_normalize_mapper_geometry_timestamps", lambda _: 1)
    replace = ras_process_module.os.replace
    def fail_work_and_restore(source, destination):
        if str(source).endswith((".mapper-work", ".mapper-original")):
            raise PermissionError("blocked replacement")
        return replace(source, destination)
    monkeypatch.setattr(ras_process_module.os, "replace", fail_work_and_restore)
    with pytest.raises(PermissionError, match="blocked replacement"):
        with RasProcess._mapper_compatible_result_hdf(path, "7.0.1"):
            pytest.fail("Failed staging must not yield")
    backups = list(tmp_path.glob("*.mapper-original"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"irreplaceable original"
    assert not list(tmp_path.glob("*.mapper-work"))


def _write_boundary_bundle(path, *, empty=False):
    """Write a real ESRI polygon bundle, including an empty native-style product."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import Polygon

    geometry = [] if empty else [Polygon([(0, 0), (3, 0), (3, 2), (0, 2)])]
    frame = gpd.GeoDataFrame(
        {"id": list(range(len(geometry)))}, geometry=geometry, crs="EPSG:32615"
    )
    frame.to_file(path)


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("profile", ["Max", "Big"])
def test_native_serial_boundary_uses_selected_terrain_and_verified_helper(
    monkeypatch, tmp_path, verified, profile,
):
    import pandas as pd
    from ras_commander import StoreMapPerformanceOptions
    from ras_commander.hdf.HdfResultsPlan import HdfResultsPlan
    monkeypatch.setattr(HdfResultsPlan, "is_steady_plan", lambda _: profile == "Big")
    monkeypatch.setattr(HdfResultsPlan, "get_steady_profile_names", lambda _: ["Big", "Bigger", "Biggest"])

    ras_obj, output_dir, destination = _configure_store_maps_test(monkeypatch, tmp_path)
    terrain = tmp_path / "terrain.hdf"
    terrain.write_bytes(b"selected terrain")
    monkeypatch.setattr(ras_process_module.RasMap, "list_terrain_layers",
        lambda *a, **k: pd.DataFrame([dict(name="selected", resolved_path=str(terrain))]))
    monkeypatch.setattr(RasProcess, "_select_terrain_for_mapping", lambda *a, **k: None)
    monkeypatch.setattr(RasProcess, "estimate_store_map_resources", lambda *a, **k: None)
    monkeypatch.setattr(ras_process_module, "run_store_all_maps_helper",
        lambda **k: pytest.fail("Serial polygon control must reach the individual result map"))
    rasmap = tmp_path / "Demo.rasmap"
    original = rasmap.read_bytes()
    filename = f"Inundation Boundary ({profile}).shp"

    def helper(**kwargs):
        assert kwargs["native_polygon_serial"] is True
        assert kwargs["terrain_hdf_path"] == terrain.resolve()
        assert kwargs["map_type"] == "ProfileMap:depth"
        assert kwargs["output_base_path"] == output_dir / f"Inundation Boundary ({profile})"
        assert kwargs["profile_name"] == profile
        _write_boundary_bundle(output_dir / filename)
        return subprocess.CompletedProcess([], 0,
            "NATIVE_POLYGON_SERIAL_EFFECTIVE=True\n" if verified else "", "")

    monkeypatch.setattr(ras_process_module, "run_store_map_helper", helper)
    kwargs = dict(profile=profile, wse=False, depth=False, velocity=False, inundation_boundary=True,
        terrain_name="selected", output_path=destination, fix_georef=False,
        ras_object=ras_obj, performance=StoreMapPerformanceOptions(native_polygon_serial=True))
    if verified:
        assert RasProcess.store_maps("01", **kwargs) == {"inundation_boundary": [destination / filename]}
    else:
        with pytest.raises(RuntimeError, match="did not verify"):
            RasProcess.store_maps("01", **kwargs)
    assert rasmap.read_bytes() == original


@pytest.mark.parametrize("outcome", ["success", "wrong-marker", "no-marker", "exit-failure", "probe-failure", "runtime-failure"])
def test_capped_native_boundary_forwards_cap_and_restores_project(monkeypatch, tmp_path, outcome):
    import pandas as pd
    from ras_commander import StoreMapPerformanceOptions
    from ras_commander.hdf.HdfResultsPlan import HdfResultsPlan
    from ras_commander.RasterPerformance import SystemMemorySnapshot
    helper_module = import_module("ras_commander._native_helper")

    ras_obj, output_dir, destination = _configure_store_maps_test(monkeypatch, tmp_path)
    terrain = tmp_path / "terrain.hdf"
    terrain.write_bytes(b"selected terrain")
    monkeypatch.setattr(ras_process_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(HdfResultsPlan, "is_steady_plan", lambda _: False)
    monkeypatch.setattr(ras_process_module.RasMap, "list_terrain_layers", lambda *a, **k:
        pd.DataFrame([dict(name="selected", resolved_path=str(terrain))]))
    monkeypatch.setattr(RasProcess, "_select_terrain_for_mapping", lambda *a, **k: None)
    monkeypatch.setattr(RasProcess, "_get_projection_info", lambda _: ras_process_module.ProjectionInfo(None, None))
    monkeypatch.setattr(ras_process_module, "_terrain_resource_estimates", lambda _: ((), ()))
    monkeypatch.setattr(ras_process_module, "get_system_memory_snapshot",
        lambda: SystemMemorySnapshot(32768, 30000, 2000, 40000))
    calls = []

    def runtime(_):
        calls.append("runtime")
        if outcome == "runtime-failure":
            raise ValueError("unqualified runtime")
        return {"runtime_id": "6.6"}

    def probe(limit, *, timeout):
        calls.append("probe")
        assert (limit, timeout) == (8192, 15)
        if outcome == "probe-failure":
            raise RuntimeError("probe refused")
        return dict(limit_mib=limit, helper_sha256="a" * 64,
                    stdout=f"NATIVE_JOB_MEMORY_LIMIT_EFFECTIVE_MIB={limit}\n")

    monkeypatch.setattr(helper_module, "validate_native_job_memory_runtime", runtime)
    monkeypatch.setattr(helper_module, "probe_native_job_memory_limit", probe)

    def helper(**kwargs):
        calls.append("helper")
        assert kwargs["native_job_memory_limit_mb"] == 8192
        assert kwargs["native_polygon_serial"] is True
        assert kwargs["terrain_hdf_path"] == terrain.resolve()
        if outcome != "exit-failure":
            _write_boundary_bundle(output_dir / "Inundation Boundary (Max).shp")
        cap_marker = {"success": "NATIVE_JOB_MEMORY_LIMIT_EFFECTIVE_MIB=8192\n",
                      "wrong-marker": "NATIVE_JOB_MEMORY_LIMIT_EFFECTIVE_MIB=81920\n"}.get(outcome, "")
        return subprocess.CompletedProcess([], 99 if outcome == "exit-failure" else 0,
            "NATIVE_POLYGON_SERIAL_EFFECTIVE=True\n" + cap_marker, "cap exceeded" if outcome == "exit-failure" else "")

    monkeypatch.setattr(ras_process_module, "run_store_map_helper", helper)
    monkeypatch.setattr(ras_process_module, "run_store_all_maps_helper", lambda **k: pytest.fail("unbounded fallback"))
    original = (tmp_path / "Demo.rasmap").read_bytes()
    original_plan = (tmp_path / "Demo.p01.hdf").read_bytes()
    before_names = set(tmp_path.rglob("*"))
    kwargs = dict(wse=False, depth=False, velocity=False, inundation_boundary=True,
        terrain_name="selected", output_path=destination, fix_georef=False, ras_object=ras_obj,
        performance=StoreMapPerformanceOptions(native_polygon_serial=True, native_job_memory_limit_mb=8192))
    if outcome == "success":
        assert RasProcess.store_maps("01", **kwargs)["inundation_boundary"] == [destination / "Inundation Boundary (Max).shp"]
    else:
        with pytest.raises((RuntimeError, ValueError)):
            RasProcess.store_maps("01", **kwargs)
    assert (tmp_path / "Demo.rasmap").read_bytes() == original
    assert (tmp_path / "Demo.p01.hdf").read_bytes() == original_plan
    assert terrain.read_bytes() == b"selected terrain"
    assert calls.count("helper") == (0 if outcome in {"probe-failure", "runtime-failure"} else 1)
    if outcome in {"probe-failure", "runtime-failure"}:
        assert set(tmp_path.rglob("*")) == before_names


@pytest.mark.parametrize("overrides", [dict(wse=True), dict(depth=True),
    dict(inundation_boundary=False), dict(arrival_time=True)])
def test_native_serial_polygon_rejects_incompatible_products_before_project_access(overrides):
    from ras_commander import StoreMapPerformanceOptions
    options = dict(wse=False, depth=False, velocity=False, inundation_boundary=True)
    options.update(overrides)
    with pytest.raises(ValueError, match="boundary-only"):
        RasProcess.store_maps("01", performance=StoreMapPerformanceOptions(native_polygon_serial=True), **options)


@pytest.mark.parametrize("invalid", [None, 0, 1, "true"])
def test_native_polygon_serial_requires_boolean(invalid):
    from ras_commander import StoreMapPerformanceOptions
    with pytest.raises(ValueError, match="native_polygon_serial"):
        StoreMapPerformanceOptions(native_polygon_serial=invalid)


@pytest.mark.parametrize("profile", ["Max", "Min", "10JAN2000 21:00:00"])
def test_store_maps_native_boundary_collects_value_suffix_and_restores(
    monkeypatch, tmp_path, profile
):
    add_map = RasProcess._add_stored_map_to_rasmap
    ras_obj, output_dir, destination = _configure_store_maps_test(monkeypatch, tmp_path)
    monkeypatch.setattr(RasProcess, "_add_stored_map_to_rasmap", staticmethod(add_map))
    monkeypatch.setattr(
        RasProcess, "get_plan_timestamps", staticmethod(lambda *args: [profile])
    )
    rasmap = tmp_path / "Demo.rasmap"
    original = rasmap.read_bytes()
    safe = profile.replace(":", " ")
    filename = f"Inundation Boundary ({safe} Value_0).shp"

    def helper(**kwargs):
        params = ET.parse(rasmap).find(".//MapParameters")
        assert params.get("MapType") == "depth"
        assert params.get("OutputMode") == "Stored Polygon Specified Depth"
        assert params.get("ContourPolygonValue") == "0"
        assert params.get("ArrivalDepth") is None
        assert params.get("ProfileName") == profile
        expected_index = (
            -2147483648 if profile == "Min" else 2147483647 if profile == "Max" else 0
        )
        assert int(params.get("ProfileIndex")) == expected_index
        assert params.get("StoredFilename").endswith(
            f"Inundation Boundary ({safe}).shp"
        )
        _write_boundary_bundle(output_dir / filename)
        # A different profile and a nonzero depth must not be claimed.
        _write_boundary_bundle(
            output_dir / f"Inundation Boundary ({safe} extra Value_0).shp"
        )
        _write_boundary_bundle(output_dir / f"Inundation Boundary ({safe} Value_2).shp")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(ras_process_module, "run_store_all_maps_helper", helper)
    result = RasProcess.store_maps(
        "01",
        profile=profile,
        wse=False,
        depth=False,
        velocity=False,
        inundation_boundary=True,
        output_path=destination,
        fix_georef=False,
        ras_object=ras_obj,
    )
    assert result == {"inundation_boundary": [destination / filename]}
    assert rasmap.read_bytes() == original
    for ext in (".shp", ".shx", ".dbf", ".prj"):
        assert (destination / filename).with_suffix(ext).is_file()
        assert not (output_dir / filename).with_suffix(ext).exists()


@pytest.mark.parametrize(
    "product",
    [
        "missing",
        "empty",
        "truncated",
        "incomplete",
        "stale",
        "stale_sidecars",
        "legacy_name",
    ],
)
def test_store_maps_boundary_rejects_unusable_products(
    monkeypatch, tmp_path, caplog, product
):
    ras_obj, output_dir, destination = _configure_store_maps_test(monkeypatch, tmp_path)
    rasmap = tmp_path / "Demo.rasmap"
    original = rasmap.read_bytes()
    filename = (
        "Inundation Boundary (Max).shp"
        if product == "legacy_name"
        else "Inundation Boundary (Max Value_0).shp"
    )
    path = output_dir / filename
    if product in ("stale", "stale_sidecars"):
        _write_boundary_bundle(path)
    stale_bytes = path.read_bytes() if path.exists() else None

    def helper(**kwargs):
        if product == "stale_sidecars":
            # Only the SHP is refreshed; old index/attributes are not a new bundle.
            import os

            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        elif product not in ("missing", "stale"):
            _write_boundary_bundle(path, empty=product == "empty")
            if product == "truncated":
                path.write_bytes(path.read_bytes()[:104])
            if product == "incomplete":
                path.with_suffix(".dbf").unlink()
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(ras_process_module, "run_store_all_maps_helper", helper)
    result = RasProcess.store_maps(
        "01",
        wse=False,
        depth=False,
        velocity=False,
        inundation_boundary=True,
        output_path=destination,
        fix_georef=False,
        ras_object=ras_obj,
    )
    assert rasmap.read_bytes() == original
    if product == "legacy_name":
        assert result == {"inundation_boundary": [destination / filename]}
    else:
        assert result == {}
        assert "No fresh nonempty native inundation boundary" in caplog.text
    if product == "stale":
        assert path.read_bytes() == stale_bytes
        assert not (destination / filename).exists()


def test_store_maps_boundary_helper_failure_restores_rasmap(monkeypatch, tmp_path):
    ras_obj, output_dir, destination = _configure_store_maps_test(monkeypatch, tmp_path)
    rasmap = tmp_path / "Demo.rasmap"
    original = rasmap.read_bytes()

    def helper(**kwargs):
        rasmap.write_text("<changed/>")
        return subprocess.CompletedProcess([], 7, "", "native boundary failed")

    monkeypatch.setattr(ras_process_module, "run_store_all_maps_helper", helper)
    with pytest.raises(RuntimeError, match="native boundary failed"):
        RasProcess.store_maps(
            "01",
            wse=False,
            depth=False,
            velocity=False,
            inundation_boundary=True,
            fix_georef=False,
            ras_object=ras_obj,
        )
    assert rasmap.read_bytes() == original


def test_store_maps_boundary_configuration_failure_restores_rasmap(
    monkeypatch, tmp_path
):
    ras_obj, _, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    rasmap = tmp_path / "Demo.rasmap"
    original = rasmap.read_bytes()

    def fail_configuration(*args, **kwargs):
        rasmap.write_text("<changed/>")
        return False

    monkeypatch.setattr(
        RasProcess, "_add_stored_map_to_rasmap", staticmethod(fail_configuration)
    )
    with pytest.raises(
        RuntimeError, match="Could not configure native inundation boundary"
    ):
        RasProcess.store_maps(
            "01",
            wse=False,
            depth=False,
            velocity=False,
            inundation_boundary=True,
            fix_georef=False,
            ras_object=ras_obj,
        )
    assert rasmap.read_bytes() == original


def test_store_maps_propagates_helper_timeout(monkeypatch, tmp_path):
    ras_obj, _, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    rasmap_path = tmp_path / "Demo.rasmap"
    original_rasmap = rasmap_path.read_bytes()

    def time_out(**kwargs):
        raise subprocess.TimeoutExpired(
            cmd=["RasStoreMapHelper.exe"],
            timeout=kwargs["timeout"],
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        time_out,
    )

    with pytest.raises(subprocess.TimeoutExpired):
        RasProcess.store_maps(
            plan_number="01",
            wse=True,
            depth=False,
            velocity=False,
            fix_georef=False,
            ras_object=ras_obj,
            timeout=1,
        )

    assert rasmap_path.read_bytes() == original_rasmap
    assert not rasmap_path.with_suffix(".rasmap.bak").exists()


def test_store_maps_returns_all_fresh_tiles_and_excludes_stale_matches(
    monkeypatch, tmp_path
):
    ras_obj, output_dir, _ = _configure_store_maps_test(monkeypatch, tmp_path)
    stale_path = output_dir / "WSE (Max).Old Area.tif"
    stale_path.write_text("stale", encoding="utf-8")
    fresh_paths = [
        output_dir / "WSE (Max).Area A.tif",
        output_dir / "WSE (Max).Area B.tif",
    ]

    def generate_two_tiles(**kwargs):
        for index, path in enumerate(fresh_paths, start=1):
            path.write_text(f"tile-{index}", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["RasStoreMapHelper.exe"],
            returncode=0,
            stdout="Maps generated: 2",
            stderr="",
        )

    monkeypatch.setattr(
        ras_process_module,
        "run_store_all_maps_helper",
        generate_two_tiles,
    )

    results = RasProcess.store_maps(
        plan_number="01",
        wse=True,
        depth=False,
        velocity=False,
        fix_georef=False,
        ras_object=ras_obj,
    )

    assert results == {"wse": fresh_paths}
    assert stale_path.exists()
