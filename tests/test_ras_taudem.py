"""Tests for RasTauDem: discovery, engine selection and argument checks always; delineation on
each installed engine (taudem-fast and C++ TauDEM)."""

from __future__ import annotations

import importlib
import math
import os
import sys
from pathlib import Path

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
pytest.importorskip("geopandas")

from ras_commander.terrain import RasTauDem, TauDemDelineation, TauDemError, TauDemNotFoundError  # noqa: E402

# The submodule shares its name with the lazily exported class, so load it explicitly.
taudem_module = importlib.import_module("ras_commander.terrain.RasTauDem")

CRS_FT = "EPSG:2277"  # NAD83 / Texas Central (ftUS)


def _write_dem(path: Path, z: np.ndarray, cell: float, crs: str = CRS_FT, north_up: bool = True) -> Path:
    from rasterio.transform import Affine

    e = -cell if north_up else cell
    transform = Affine(cell, 0.0, 2_000_000.0, 0.0, e, 13_000_000.0)
    with rasterio.open(path, "w", driver="GTiff", height=z.shape[0], width=z.shape[1], count=1,
                       dtype="float32", crs=crs, transform=transform, nodata=-9999.0) as sink:
        sink.write(z.astype("float32"), 1)
    return path


def _two_valley_dem(n: int = 120) -> np.ndarray:
    """Main valley draining south, joined by a side valley from the east."""
    rows, cols = np.mgrid[0:n, 0:n].astype(float)
    centre = n / 2.0
    main = 100.0 + 0.5 * (n - rows) + 2.0 * np.abs(cols - centre)
    side = 100.0 + 0.5 * (n - n * 0.4) + 0.5 * (cols - centre) + 2.0 * np.abs(rows - n * 0.4)
    side = np.where(cols > centre, side, np.inf)
    return np.minimum(main, side)


def _taudem_available(engine: str = "auto") -> bool:
    try:
        RasTauDem.get_taudem_info(engine=engine)
        return True
    except TauDemNotFoundError:
        return False


ENGINE_PARAMS = [
    pytest.param(engine, marks=pytest.mark.skipif(not _taudem_available(engine),
                                                  reason=f"{engine} is not installed"))
    for engine in ("taudem-fast", "taudem")
]


@pytest.fixture
def no_installed_taudem_fast(monkeypatch):
    """Hide a taudem-fast installed on this machine (package, PATH or TAUDEM_FAST_EXE)."""
    monkeypatch.delenv("TAUDEM_FAST_EXE", raising=False)
    monkeypatch.delenv("TAUDEM_ENGINE", raising=False)
    monkeypatch.setattr(taudem_module, "_installed_taudem_fast", lambda: None)
    monkeypatch.setattr(taudem_module, "_which_taudem_fast", lambda: None)


def _fake_taudem_fast(tmp_path: Path, exit_code: int = 0) -> Path:
    """A stand-in taudem-fast that answers --version and exits without writing outputs."""
    folder = tmp_path / "fake_fast"
    folder.mkdir()
    script = folder / "fake_fast.py"
    script.write_text("import sys\n"
                      "if sys.argv[1:] == ['--version']:\n"
                      "    print('taudem-fast 0.1.0'); raise SystemExit(0)\n"
                      f"sys.stderr.write('fake ' + sys.argv[1] + ' failed\\n'); raise SystemExit({exit_code})\n",
                      encoding="utf-8")
    if os.name == "nt":
        exe = folder / "taudem-fast.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0fake_fast.py" %*\r\n', encoding="utf-8")
    else:
        exe = folder / "taudem-fast"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    return exe


def test_terrain_import_does_not_load_taudem_or_geopandas():
    import subprocess
    import sys

    script = "\n".join([
        "import sys",
        "import ras_commander.terrain as t",
        "assert 'ras_commander.terrain.RasTauDem' not in sys.modules",
        "assert 'geopandas' not in sys.modules",
        "assert t.RasTauDem.__name__ == 'RasTauDem'",
        "assert 'RasTauDem' in t.__all__",
    ])
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_named_folder_raises(tmp_path):
    with pytest.raises(TauDemNotFoundError, match="TauDEM folder not found"):
        RasTauDem.get_taudem_info(taudem_dir=tmp_path / "absent")


def test_folder_without_tools_raises(tmp_path):
    with pytest.raises(TauDemNotFoundError, match="PitRemove"):
        RasTauDem.get_taudem_info(taudem_dir=tmp_path, engine="taudem")


def test_env_var_names_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("RAS_COMMANDER_TAUDEM_DIR", str(tmp_path))
    with pytest.raises(TauDemNotFoundError, match="RAS_COMMANDER_TAUDEM_DIR"):
        RasTauDem.get_taudem_info(engine="taudem")


def test_named_missing_mpiexec_raises(tmp_path):
    for tool in ("PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet"):
        (tmp_path / f"{tool}.exe").write_bytes(b"")
    info = RasTauDem.get_taudem_info(taudem_dir=tmp_path, mpiexec_path=None, engine="taudem")
    assert set(info["executables"]) == {"PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet"}
    assert info["engine"] == "taudem"
    with pytest.raises(TauDemNotFoundError, match="mpiexec_path"):
        RasTauDem.get_taudem_info(taudem_dir=tmp_path, mpiexec_path=tmp_path / "mpiexec.exe",
                                  engine="taudem")


def test_auto_prefers_taudem_fast(tmp_path, no_installed_taudem_fast):
    fast = _fake_taudem_fast(tmp_path)
    for tool in ("PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet"):
        (tmp_path / f"{tool}.exe").write_bytes(b"")
    info = RasTauDem.get_taudem_info(taudem_dir=tmp_path, taudem_fast_path=fast)
    assert info["requested_engine"] == "auto"
    assert info["engine"] == "taudem-fast"
    assert set(info["tool_engines"].values()) == {"taudem-fast"}
    assert set(info["executables"].values()) == {fast.resolve()}
    assert set(info["cpp_executables"]) == {"PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet"}
    assert info["taudem_fast_version"] == "taudem-fast 0.1.0"
    assert info["taudem_fast_source"] == "taudem_fast_path"
    # engine="taudem" keeps C++ TauDEM even when taudem-fast is available.
    cpp = RasTauDem.get_taudem_info(taudem_dir=tmp_path, taudem_fast_path=fast, engine="taudem")
    assert cpp["engine"] == "taudem" and cpp["executables"]["PitRemove"].suffix == ".exe"


def test_auto_without_cpp_uses_taudem_fast(tmp_path, monkeypatch, no_installed_taudem_fast):
    fast = _fake_taudem_fast(tmp_path)
    monkeypatch.setenv("TAUDEM_FAST_EXE", str(fast))
    empty = tmp_path / "no_cpp"
    empty.mkdir()
    info = RasTauDem.get_taudem_info(taudem_dir=empty)
    assert info["engine"] == "taudem-fast"
    assert info["taudem_fast_source"] == "TAUDEM_FAST_EXE"
    assert info["cpp_executables"] == {}


def test_taudem_fast_folder_is_searched(tmp_path, no_installed_taudem_fast):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "taudem-fast.exe").write_bytes(b"")
    info = RasTauDem.get_taudem_info(taudem_fast_path=folder, engine="taudem-fast")
    assert info["executables"]["StreamNet"] == (folder / "taudem-fast.exe").resolve()


def test_auto_falls_back_to_cpp(tmp_path, no_installed_taudem_fast):
    for tool in ("PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet"):
        (tmp_path / f"{tool}.exe").write_bytes(b"")
    info = RasTauDem.get_taudem_info(taudem_dir=tmp_path)
    assert info["engine"] == "taudem"
    assert info["taudem_fast_path"] is None


def test_neither_engine_names_both_installs(tmp_path, no_installed_taudem_fast):
    with pytest.raises(TauDemNotFoundError, match="taudem-fast.*TauDEM 5"):
        RasTauDem.get_taudem_info(taudem_dir=tmp_path)


def test_forced_taudem_fast_requires_it(tmp_path, no_installed_taudem_fast):
    with pytest.raises(TauDemNotFoundError, match="pip install taudem-fast"):
        RasTauDem.get_taudem_info(taudem_dir=tmp_path, engine="taudem-fast")


def test_named_missing_taudem_fast_raises(tmp_path, monkeypatch, no_installed_taudem_fast):
    with pytest.raises(TauDemNotFoundError, match="taudem_fast_path"):
        RasTauDem.get_taudem_info(taudem_fast_path=tmp_path / "absent.exe")
    monkeypatch.setenv("TAUDEM_FAST_EXE", str(tmp_path / "absent.exe"))
    with pytest.raises(TauDemNotFoundError, match="TAUDEM_FAST_EXE"):
        RasTauDem.get_taudem_info()


class _FakeRecord:
    def __init__(self, path: Path):
        self.name = path.name
        self._path = path

    def locate(self):
        return self._path


class _FakeDistribution:
    def __init__(self, *paths: Path):
        self.files = [_FakeRecord(p) for p in paths]


def test_installed_package_is_found_from_its_record(tmp_path, monkeypatch):
    exe = tmp_path / ("taudem-fast.exe" if os.name == "nt" else "taudem-fast")
    exe.write_bytes(b"")
    init = tmp_path / "taudem_fast" / "__init__.py"
    seen = []

    def distribution(name):
        seen.append(name)
        return _FakeDistribution(init, exe)

    monkeypatch.setattr(taudem_module.importlib.metadata, "distribution", distribution)
    assert taudem_module._installed_taudem_fast() == exe.resolve()
    assert seen == ["taudem-fast"]
    assert "taudem_fast" not in sys.modules  # located, never imported


def test_missing_package_is_not_found(monkeypatch):
    def distribution(name):
        raise taudem_module.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(taudem_module.importlib.metadata, "distribution", distribution)
    assert taudem_module._installed_taudem_fast() is None


def test_search_order_env_then_package_then_path(tmp_path, monkeypatch, no_installed_taudem_fast):
    for name in ("env", "pkg", "path"):
        (tmp_path / name).mkdir()
    env_exe, pkg_exe, path_exe = (_fake_taudem_fast(tmp_path / n) for n in ("env", "pkg", "path"))
    monkeypatch.setattr(taudem_module, "_installed_taudem_fast", lambda: pkg_exe.resolve())
    monkeypatch.setattr(taudem_module, "_which_taudem_fast", lambda: path_exe.resolve())
    monkeypatch.setenv("TAUDEM_FAST_EXE", str(env_exe))
    assert taudem_module._resolve_taudem_fast(None) == (env_exe.resolve(), "TAUDEM_FAST_EXE")
    monkeypatch.delenv("TAUDEM_FAST_EXE")
    assert taudem_module._resolve_taudem_fast(None) == (pkg_exe.resolve(), "taudem-fast package")
    monkeypatch.setattr(taudem_module, "_installed_taudem_fast", lambda: None)
    assert taudem_module._resolve_taudem_fast(None) == (path_exe.resolve(), "PATH")


def test_engine_names(monkeypatch, no_installed_taudem_fast):
    with pytest.raises(ValueError, match="not a TauDEM engine"):
        RasTauDem.get_taudem_info(engine="rust")
    monkeypatch.setenv("TAUDEM_ENGINE", "nope")
    with pytest.raises(ValueError, match="TAUDEM_ENGINE"):
        RasTauDem.get_taudem_info()


def test_taudem_fast_commands_skip_mpi_and_emulate_ranks(tmp_path, no_installed_taudem_fast):
    """Each tool runs as a taudem-fast subcommand, without mpiexec; a failure names tool and engine."""
    fast = _fake_taudem_fast(tmp_path, exit_code=3)
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(20), 10.0)
    out = tmp_path / "out"
    with pytest.raises(TauDemError, match=r"PitRemove \(taudem-fast\) exited 3"):
        RasTauDem.delineate(dem, out, taudem_fast_path=fast, num_processes=4)
    log = (out / "taudem.log").read_text(encoding="utf-8")
    assert log.startswith("# engine: taudem-fast (requested auto)")
    assert "pitremove -z" in log and "mpiexec" not in log


@pytest.mark.parametrize("kwargs, message", [
    ({"stream_area_sqmi": 0}, "stream_area_sqmi"),
    ({"stream_area_sqmi": float("nan")}, "stream_area_sqmi"),
    ({"cell_size": -1.0}, "cell_size"),
    ({"num_processes": 0}, "num_processes"),
])
def test_argument_checks(tmp_path, kwargs, message):
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(20), 10.0)
    with pytest.raises(ValueError, match=message):
        RasTauDem.delineate(dem, tmp_path / "out", **kwargs)


def test_refuses_nonempty_dest(tmp_path):
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(20), 10.0)
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    with pytest.raises(FileExistsError):
        RasTauDem.delineate(dem, out)


@pytest.mark.skipif(not _taudem_available(), reason="TauDEM is not installed")
def test_refuses_geographic_dem(tmp_path):
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(20), 0.001, crs="EPSG:4269")
    with pytest.raises(ValueError, match="projected"):
        RasTauDem.delineate(dem, tmp_path / "out")


@pytest.mark.parametrize("form", [str, Path])
def test_refuses_a_dem_in_a_projection_without_true_area(tmp_path, no_installed_taudem_fast, form):
    """stream_area_sqmi and the catchment areas would be too large."""
    fast = _fake_taudem_fast(tmp_path)
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(20), 10.0, crs="EPSG:3857")
    with pytest.raises(ValueError, match="^DEM CRS .* does not preserve area here"):
        RasTauDem.delineate(form(dem), tmp_path / "out", taudem_fast_path=fast)
    assert not list(tmp_path.glob("out/*"))


@pytest.mark.parametrize("engine", ENGINE_PARAMS)
@pytest.mark.parametrize("num_processes", [1, 2])
def test_delineates_two_valleys(tmp_path, num_processes, engine):
    cell = 50.0  # ft
    z = _two_valley_dem(120)
    dem = _write_dem(tmp_path / "dem.tif", z, cell)
    before = dem.read_bytes()
    result = RasTauDem.delineate(dem, tmp_path / "taudem", stream_area_sqmi=0.05,
                                 num_processes=num_processes, engine=engine)
    assert isinstance(result, TauDemDelineation)
    assert result.engine == engine
    assert set(result.tool_engines.values()) == {engine}
    assert dem.read_bytes() == before
    streams, catchments = result.streams, result.catchments
    assert {"LINKNO", "DSLINKNO", "USLINKNO1", "USLINKNO2", "strmOrder", "Length", "Slope",
            "DSContArea", "contributing_area_sqmi"}.issubset(streams.columns)
    assert len(streams) >= 3  # main stem above and below the confluence, plus the side valley
    assert streams["LINKNO"].is_unique
    outlets = streams[streams["DSLINKNO"] < 0]
    assert len(outlets) == 1
    # The outlet link carries the largest contributing area and starts at the DEM's low edge.
    assert outlets["DSContArea"].iloc[0] == streams["DSContArea"].max()
    x0, y0 = outlets.geometry.iloc[0].coords[0]
    assert y0 < 13_000_000.0 - 0.8 * 120 * cell
    # Catchments: one per link, together covering (nearly) the whole DEM.
    assert set(catchments["LINKNO"]) == set(streams["LINKNO"])
    dem_area_sqmi = (120 * cell) ** 2 * (1200 / 3937) ** 2 / 0.3048 ** 2 / 5280.0 ** 2
    assert math.isclose(catchments["area_sqmi"].sum(), dem_area_sqmi, rel_tol=0.1)
    summary = result.to_dict()
    assert summary["stream_count"] == len(streams)
    assert len(summary["commands"]) == 5
    assert summary["engine"] == engine
    assert (tmp_path / "taudem" / "taudem.log").is_file()


@pytest.mark.skipif(not _taudem_available(), reason="TauDEM is not installed")
def test_cell_size_resamples(tmp_path):
    dem = _write_dem(tmp_path / "dem.tif", _two_valley_dem(120), 25.0)
    result = RasTauDem.delineate(dem, tmp_path / "taudem", stream_area_sqmi=0.05, cell_size=50.0)
    assert result.cell_size == pytest.approx(50.0)
    with rasterio.open(result.raster_paths["dem"]) as src:
        assert src.shape == (60, 60)


def test_fast_stage_timings_on_real_terrain(tmp_path):
    dem = os.environ.get("TAUDEM_TIMING_DEM")
    if not dem or not _taudem_available("taudem-fast"):
        pytest.skip("Set TAUDEM_TIMING_DEM to a real projected DEM and install taudem-fast")
    result = RasTauDem.delineate(dem, tmp_path / "timed", engine="taudem-fast")
    assert list(result.stage_seconds) == [
        "PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet",
        "Polygonize catchments",
    ]
    assert all(seconds > 0 for seconds in result.stage_seconds.values())
    assert result.to_dict()["stage_seconds"] == result.stage_seconds
