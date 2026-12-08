"""HEC-RAS GDAL configuration must not outlive the native step that needs it.

Loading RasMapperLib points GDAL_DATA, PROJ_LIB, PROJ_DATA and PATH at the
GDAL runtime bundled with HEC-RAS. rasterio reads PROJ_DATA/PROJ_LIB once, when
it is first imported, and HEC-RAS's proj.db comes from another PROJ release.
If the configuration leaked into the caller's process, every later EPSG lookup
by rasterio (and fiona, pyogrio, pyproj) failed for the rest of the process.

These tests run the real configuration code against a synthetic HEC-RAS GDAL
tree, with stub pythonnet and worker processes, so they run on every platform.
"""

import importlib
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from ras_commander import _gdal_runtime

clr_bootstrap = importlib.import_module("ras_commander.dotnet.clr_bootstrap")
landcover_native = importlib.import_module("ras_commander._landcover_native")
geom_mesh_module = importlib.import_module("ras_commander.geom.GeomMesh")
land_classification = importlib.import_module("ras_commander._land_classification_helper")
terrain_mod_module = importlib.import_module("ras_commander.terrain.RasTerrainMod")

_CALLER_VALUES = {
    "GDAL_DATA": "caller-gdal-data",
    "PROJ_LIB": None,
    "PROJ_DATA": "caller-proj-data",
    "GDAL_DRIVER_PATH": None,
}


def _hecras_install(tmp_path: Path) -> Path:
    install = tmp_path / "HEC-RAS" / "6.6"
    (install / "GDAL" / "bin64").mkdir(parents=True)
    (install / "GDAL" / "common" / "data").mkdir(parents=True)
    for name in ("Ras.exe", "RasMapperLib.dll"):
        (install / name).write_bytes(b"fixture")
    return install


def _process_state():
    return (_gdal_runtime.capture_gdal_process_environment(), list(sys.path))


class _RecordingClr:
    """Stub pythonnet module that records the GDAL environment at load time."""

    __spec__ = None

    def __init__(self):
        self.references = []
        self.gdal_data_at_load = []

    def AddReference(self, path):
        self.references.append(Path(path).name)
        self.gdal_data_at_load.append(os.environ.get("GDAL_DATA"))


@pytest.fixture
def caller_process(monkeypatch, tmp_path):
    """A caller process with its own GDAL/PROJ settings and a stub pythonnet."""
    for name, value in _CALLER_VALUES.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", str(tmp_path / "caller-bin"))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(_gdal_runtime.platform, "system", lambda: "Windows")
    monkeypatch.setattr(os, "add_dll_directory", lambda path: object(), raising=False)
    monkeypatch.setattr(_gdal_runtime, "ensure_python_gdal_junction", lambda *a, **k: True)
    fake_clr = _RecordingClr()
    monkeypatch.setitem(sys.modules, "clr", fake_clr)
    return types.SimpleNamespace(
        install=_hecras_install(tmp_path),
        clr=fake_clr,
    )


def _hecras_gdal_data(install: Path) -> str:
    return str(install / "GDAL" / "common" / "data")


def test_preserved_environment_restores_values_after_an_error(monkeypatch):
    monkeypatch.setenv("GDAL_DATA", "caller")
    monkeypatch.delenv("PROJ_LIB", raising=False)
    before = _gdal_runtime.capture_gdal_process_environment()

    with pytest.raises(RuntimeError):
        with _gdal_runtime.preserved_gdal_process_environment():
            os.environ["GDAL_DATA"] = "hec-ras"
            os.environ["PROJ_LIB"] = "hec-ras"
            raise RuntimeError("native step failed")

    assert _gdal_runtime.capture_gdal_process_environment() == before
    assert "PROJ_LIB" not in os.environ


def test_overlapping_scopes_in_threads_restore_the_callers_values(monkeypatch):
    """A scope entered while another is active must not capture its values.

    Thread A configures HEC-RAS values and exits before thread B. Unserialized,
    B would capture A's temporary values and restore them last.
    """
    monkeypatch.setenv("GDAL_DATA", "caller")
    a_configured = threading.Event()
    b_started = threading.Event()
    errors = []

    def thread_a():
        try:
            with _gdal_runtime.preserved_gdal_process_environment():
                os.environ["GDAL_DATA"] = "hec-ras-a"
                a_configured.set()
                # Give B the chance to enter while A's values are active.
                b_started.wait(timeout=1.0)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    def thread_b():
        try:
            a_configured.wait(timeout=5.0)
            b_started.set()
            with _gdal_runtime.preserved_gdal_process_environment() as snapshot:
                assert snapshot["GDAL_DATA"] == "caller"
                os.environ["GDAL_DATA"] = "hec-ras-b"
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=thread_a), threading.Thread(target=thread_b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert not errors
    assert os.environ["GDAL_DATA"] == "caller"


def test_nested_scope_on_one_thread_restores_the_callers_values(monkeypatch):
    monkeypatch.setenv("GDAL_DATA", "caller")
    with _gdal_runtime.preserved_gdal_process_environment():
        os.environ["GDAL_DATA"] = "outer"
        with _gdal_runtime.preserved_gdal_process_environment():
            os.environ["GDAL_DATA"] = "inner"
        assert os.environ["GDAL_DATA"] == "outer"
    assert os.environ["GDAL_DATA"] == "caller"


def test_load_clr_restores_process_environment(caller_process, monkeypatch):
    install = caller_process.install
    monkeypatch.setattr(clr_bootstrap, "_CLR_LOADED", False)
    monkeypatch.setattr(clr_bootstrap, "_CLR_INSTALL_ROOT", None)
    environment_before, sys_path_before = _process_state()

    clr_bootstrap.load_clr(install)

    # The assemblies loaded with HEC-RAS's GDAL runtime configured ...
    assert caller_process.clr.references[-1] == "RasMapperLib.dll"
    assert set(caller_process.clr.gdal_data_at_load) == {
        _hecras_gdal_data(install.resolve())
    }
    # ... and the caller's GDAL/PROJ environment is unchanged afterwards.
    assert _gdal_runtime.capture_gdal_process_environment() == environment_before
    # pythonnet resolves dependent assemblies through this entry.
    assert sys.path[0] == str(install.resolve())
    assert sys.path[1:] == [p for p in sys_path_before if p != str(install.resolve())]


def test_load_clr_restores_process_environment_when_a_load_fails(
    caller_process, monkeypatch
):
    monkeypatch.setattr(clr_bootstrap, "_CLR_LOADED", False)
    monkeypatch.setattr(clr_bootstrap, "_CLR_INSTALL_ROOT", None)

    def fail(path):
        raise OSError("assembly refused")

    monkeypatch.setattr(caller_process.clr, "AddReference", fail)
    environment_before = _gdal_runtime.capture_gdal_process_environment()

    with pytest.raises(RuntimeError, match="Cannot load"):
        clr_bootstrap.load_clr(caller_process.install)

    assert _gdal_runtime.capture_gdal_process_environment() == environment_before
    assert clr_bootstrap._CLR_LOADED is False


def test_rasmapper_worker_gets_hecras_gdal_but_caller_keeps_its_own(
    caller_process, monkeypatch
):
    install = caller_process.install
    launched = {}

    def fake_run(command, **kwargs):
        launched["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(landcover_native.subprocess, "run", fake_run)
    environment_before, sys_path_before = _process_state()

    landcover_native._launch_rasmapper_worker(
        install, ["--request", "request.json"], cwd=install, description="test"
    )

    worker_env = {key.upper(): value for key, value in launched["env"].items()}
    assert worker_env["GDAL_DATA"] == _hecras_gdal_data(install.absolute())
    assert worker_env["PROJ_LIB"] == _hecras_gdal_data(install.absolute())
    assert worker_env["PATH"].split(os.pathsep)[0] == str(
        install.absolute() / "GDAL" / "bin64"
    )
    assert _process_state() == (environment_before, sys_path_before)


@pytest.mark.parametrize("loader", ["geom_mesh", "land_classification", "terrain_mod"])
def test_in_process_rasmapper_loaders_restore_process_environment(
    caller_process, monkeypatch, loader
):
    install = caller_process.install
    if loader == "geom_mesh":
        monkeypatch.setattr(geom_mesh_module, "_dlls_loaded", False)
        load = lambda: geom_mesh_module._load_dlls(install)  # noqa: E731
    elif loader == "land_classification":
        monkeypatch.setattr(land_classification, "_dlls_loaded", False)
        load = lambda: land_classification._load_dlls(install)  # noqa: E731
    else:
        RasTerrainMod = terrain_mod_module.RasTerrainMod
        monkeypatch.setattr(RasTerrainMod, "_initialized", False)
        monkeypatch.setattr(RasTerrainMod, "_ras_path", None)
        monkeypatch.setattr(RasTerrainMod, "_find_hecras_path", staticmethod(lambda: install))
        load = RasTerrainMod._ensure_initialized
    environment_before = _gdal_runtime.capture_gdal_process_environment()

    load()

    assert "RasMapperLib.dll" in caller_process.clr.references
    assert _hecras_gdal_data(install) in caller_process.clr.gdal_data_at_load
    assert _gdal_runtime.capture_gdal_process_environment() == environment_before
