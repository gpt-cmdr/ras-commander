"""RASMapperLib sidecar and association calls must not use h5py's HDF5 DLL.

h5py 3.16 bundles HDF5 2.0.0. When that ``hdf5.dll`` is loaded before
RASMapperLib in the same process, HEC-RAS's HDF.PInvoke binds it. With
HEC-RAS 7.0.2 the ``H5E`` type initializer then fails with
``The export with name "H5E_LOGFAIL_g" doesn't exist``. These tests cover the
isolated worker path that replaced the in-process calls.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

import ras_commander._gdal_runtime as gdal_runtime
import ras_commander._landcover_native as native

REPO_ROOT = Path(__file__).resolve().parents[1]

# 7.0.2 reproduces the H5E_LOGFAIL_g failure; 6.6 is the qualified baseline.
_NATIVE_VERSIONS = ("7.0.2", "6.6")


def _installed(version: str) -> bool:
    from ras_commander.dotnet.clr_bootstrap import find_hecras_install

    try:
        find_hecras_install(version)
    except FileNotFoundError:
        return False
    return True


def _fake_worker(monkeypatch, response=None, *, returncode=0, stderr=""):
    """Replace the worker process with one that writes ``response``."""
    monkeypatch.setattr(gdal_runtime, "configure_rasmapper_gdal_bridge", lambda _: None)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        if response is not None:
            Path(request["response_path"]).write_text(
                response if isinstance(response, str) else json.dumps(response),
                encoding="utf-8",
            )
        # The launcher redirects worker output to files, not pipes.
        kwargs["stderr"].write(stderr.encode("utf-8"))
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(native.subprocess, "run", run)
    return calls


def test_request_runs_direct_worker_file_with_request_mode(tmp_path, monkeypatch):
    calls = _fake_worker(monkeypatch, {"status": "ok", "result": {"value": 1}})

    result = native.run_rasmapper_request(
        tmp_path, "set_geometry_association", {"x": 1}, cwd=tmp_path
    )

    assert result == {"value": 1}
    command, options = calls[0]
    assert command[1] == "-I"
    assert Path(command[2]).name == "_property_tables_worker.py"
    assert command[3:5] == [str(tmp_path), "--request"]
    # The request file is temporary and removed after the call.
    assert not Path(command[5]).exists()
    assert options["cwd"] == str(tmp_path)
    assert options["env"]["COMPlus_TargetFrameworkMoniker"] == (
        ".NETFramework,Version=v4.7.2"
    )


def test_request_reraises_worker_validation_error_type(tmp_path, monkeypatch):
    _fake_worker(
        monkeypatch,
        {"status": "error", "error_type": "ValueError", "message": "bad class"},
        returncode=1,
    )
    with pytest.raises(ValueError, match="^bad class$"):
        native.run_rasmapper_request(tmp_path, "edit_classification_table", {}, cwd=tmp_path)


def test_request_failure_names_call_and_stderr_tail(tmp_path, monkeypatch):
    stderr = "\n".join(f"line {index}" for index in range(100)) + (
        "\nSystem.Exception: The export with name \"H5E_LOGFAIL_g\" doesn't exist."
    )
    _fake_worker(
        monkeypatch,
        {
            "status": "error",
            "error_type": "TypeInitializationException",
            "message": "The type initializer for 'HDF.PInvoke.H5E' threw an exception.",
        },
        returncode=1,
        stderr=stderr,
    )
    with pytest.raises(RuntimeError) as raised:
        native.run_rasmapper_request(
            tmp_path, "create_infiltration_layer", {}, cwd=tmp_path
        )
    message = str(raised.value)
    assert "'create_infiltration_layer'" in message
    assert "TypeInitializationException" in message
    assert "H5E_LOGFAIL_g" in message
    assert "line 99" in message
    assert "line 10\n" not in message


def test_request_without_response_reports_exit_code(tmp_path, monkeypatch):
    _fake_worker(monkeypatch, None, returncode=3, stderr="worker crashed")
    with pytest.raises(RuntimeError, match=r"exit code 3[\s\S]*worker crashed"):
        native.run_rasmapper_request(tmp_path, "set_geometry_association", {}, cwd=tmp_path)


def test_ok_response_with_nonzero_exit_succeeds_with_warning(tmp_path, monkeypatch):
    # The operation already wrote its files; a crash during .NET shutdown
    # must not turn a completed edit into a reported failure.
    _fake_worker(
        monkeypatch,
        {"status": "ok", "result": {"geometry_hdf_path": "model.g01.hdf"}},
        returncode=-1073741819,
        stderr="fatal error during runtime shutdown",
    )
    warnings = []
    monkeypatch.setattr(
        native.logger, "warning", lambda message, *args: warnings.append(message % args)
    )

    result = native.run_rasmapper_request(
        tmp_path, "set_geometry_association", {}, cwd=tmp_path
    )

    assert result == {"geometry_hdf_path": "model.g01.hdf"}
    assert len(warnings) == 1
    assert "-1073741819" in warnings[0]
    assert "'set_geometry_association'" in warnings[0]


def test_corrupt_response_raises_runtime_error_with_stderr_tail(tmp_path, monkeypatch):
    _fake_worker(
        monkeypatch,
        '{"status": "ok", "res',
        returncode=-1073741819,
        stderr="Unhandled exception while writing the response",
    )
    with pytest.raises(RuntimeError) as raised:
        native.run_rasmapper_request(
            tmp_path, "edit_classification_table", {}, cwd=tmp_path
        )
    message = str(raised.value)
    assert "unreadable worker response (JSONDecodeError" in message
    assert "exit code -1073741819" in message
    assert "Unhandled exception while writing the response" in message


@pytest.mark.parametrize("payload", [True, False])
def test_missing_pythonnet_in_worker_raises_import_error(tmp_path, monkeypatch, payload):
    text = (
        "Native RASMapper requires pythonnet>=3.0.5. "
        "Install ras-commander[mesh] in this Windows Python environment."
    )
    if payload:
        _fake_worker(
            monkeypatch,
            {"status": "error", "error_type": "ImportError", "message": text},
            returncode=1,
        )
    else:
        # main() checks for pythonnet before a request payload exists.
        _fake_worker(
            monkeypatch,
            None,
            returncode=1,
            stderr="Traceback (most recent call last):\n  ...\nImportError: " + text,
        )
    with pytest.raises(ImportError, match=r"pythonnet>=3\.0\.5"):
        native.run_rasmapper_request(
            tmp_path, "create_infiltration_layer", {}, cwd=tmp_path
        )


def test_parent_never_loads_clr_for_sidecar_edits(tmp_path, monkeypatch):
    import pandas as pd

    sidecar = tmp_path / "Infiltration.hdf"
    sidecar.write_bytes(b"sidecar")
    monkeypatch.setattr(native, "find_hecras_install", lambda version: tmp_path)
    monkeypatch.setattr(
        native, "load_clr", lambda *_: pytest.fail("parent must not load RASMapperLib")
    )
    requests = []

    def request(install, operation, arguments, *, cwd):
        requests.append((operation, arguments))
        row = {"Name": "A", "Maximum Deficit": 2.5}
        return {"columns": list(row), "before": [row], "after": [row], "properties": {}}

    monkeypatch.setattr(native, "run_rasmapper_request", request)
    result = native.set_classification_parameters(
        sidecar,
        pd.DataFrame({"Name": ["A"], "Maximum Deficit": [2.5]}),
        layer_type="infiltration_deficit_constant",
        hecras_version="7.0.2",
    )

    assert requests[0][0] == "edit_classification_table"
    assert requests[0][1]["layer_type"] == "InfiltrationDeficitConstantLoss"
    assert result.loc[0, "Maximum Deficit"] == 2.5
    assert result.attrs["recompute_required"] is True


def test_parent_detects_unpersisted_worker_edit(tmp_path, monkeypatch):
    import pandas as pd

    sidecar = tmp_path / "Infiltration.hdf"
    sidecar.write_bytes(b"original")
    monkeypatch.setattr(native, "find_hecras_install", lambda version: tmp_path)

    def request(install, operation, arguments, *, cwd):
        sidecar.write_bytes(b"edited")
        row = {"Name": "A", "Maximum Deficit": 1.0}
        return {"columns": list(row), "before": [row], "after": [row], "properties": {}}

    monkeypatch.setattr(native, "run_rasmapper_request", request)
    with pytest.raises(RuntimeError, match="did not persist"):
        native.set_classification_parameters(
            sidecar,
            pd.DataFrame({"Name": ["A"], "Maximum Deficit": [2.5]}),
            layer_type="infiltration_deficit_constant",
            hecras_version="7.0.2",
        )
    assert sidecar.read_bytes() == b"original"


_SCENARIO = textwrap.dedent(
    r'''
    import json
    import shutil
    import sys
    from pathlib import Path

    import h5py  # load h5py's own HDF5 DLL before any RASMapperLib call

    from ras_commander import RasMap
    from ras_commander.geom import GeomMesh
    from ras_commander.hdf import HdfInfiltration, HdfLandCover
    import pandas as pd

    project = Path(sys.argv[1])
    version = sys.argv[2]
    source_landcover = project / "Land Classification" / "LandCover.hdf"
    # A fresh sidecar name makes the association check non-vacuous.
    landcover = source_landcover.with_name("LandCover_isolation.hdf")
    shutil.copy2(source_landcover, landcover)
    shutil.copy2(source_landcover.with_suffix(".tif"), landcover.with_suffix(".tif"))
    soils = project / "Soils Data" / "Hydrologic Soil Groups.hdf"
    infiltration = project / "Land Classification" / "Infiltration_isolation.hdf"
    geometry = project / "BaldEagleDamBrk.g06.hdf"

    def names(path):
        with h5py.File(path, "r") as hdf:
            return [row["Name"].decode().strip() for row in hdf["Variables"][()]]

    def value(path, name, column):
        with h5py.File(path, "r") as hdf:
            rows = hdf["Variables"][()]
        return float(next(r[column] for r in rows if r["Name"].decode().strip() == name))

    def associated(key):
        value = GeomMesh.get_geometry_association(geometry).get(key)
        return Path(value).name if value else None

    report = {"h5py_hdf5_major": h5py.version.hdf5_version_tuple[0]}
    report["landcover_before"] = associated("landcover_hdf_path")
    report["infiltration_before"] = associated("infiltration_hdf_path")
    RasMap.add_infiltration_layer(
        project,
        "deficit_constant",
        landcover_hdf_path=landcover,
        soil_layer_path=soils,
        output_hdf_path=infiltration,
        hecras_version=version,
    )
    report["infiltration_classes"] = len(names(infiltration))

    target = names(infiltration)[0]
    HdfInfiltration.set_infiltration_sidecar_parameters(
        infiltration,
        pd.DataFrame({"Name": [target], "Maximum Deficit": [2.75]}),
        hecras_version=version,
    )
    report["maximum_deficit"] = value(infiltration, target, "Maximum Deficit")

    land_class = next(name for name in names(landcover) if name != "NoData")
    HdfLandCover.set_landcover_mannings_n(
        landcover, {land_class: 0.0875}, hecras_version=version
    )
    report["mannings_n"] = value(landcover, land_class, "ManningsN")

    RasMap.associate_geometry_layers(
        project,
        geometry,
        landcover_hdf_path=landcover,
        infiltration_hdf_path=infiltration,
        hecras_version=version,
    )
    report["associated_landcover"] = associated("landcover_hdf_path")
    report["associated_infiltration"] = associated("infiltration_hdf_path")
    report["parent_loaded_clr"] = "clr" in sys.modules
    print("ISOLATION-REPORT " + json.dumps(report))
    '''
)


@pytest.mark.skipif(sys.platform != "win32", reason="RASMapperLib requires Windows")
@pytest.mark.parametrize("version", _NATIVE_VERSIONS)
def test_sidecar_and_association_apis_after_h5py_import(tmp_path, version):
    # pythonnet sets clr.__spec__ to None once loaded, so find_spec raises.
    if "clr" not in sys.modules and importlib.util.find_spec("clr") is None:
        pytest.skip("pythonnet is not installed")
    if not _installed(version):
        pytest.skip(f"HEC-RAS {version} with RasMapperLib is not installed")
    import h5py

    if h5py.version.hdf5_version_tuple[0] != 2:
        pytest.skip(
            "Isolation proof needs h5py built on HDF5 2.x, which HEC-RAS's "
            f"HDF.PInvoke cannot use; this h5py bundles HDF5 {h5py.version.hdf5_version}"
        )
    from ras_commander import RasExamples

    project = RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path, suffix="h5iso"
    )
    script = tmp_path / "scenario.py"
    script.write_text(_SCENARIO, encoding="utf-8")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(REPO_ROOT), environment.get("PYTHONPATH")])
    )
    completed = subprocess.run(
        [sys.executable, str(script), str(project), version],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        env=environment,
        check=False,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output[-6000:]
    line = next(
        line for line in completed.stdout.splitlines()
        if line.startswith("ISOLATION-REPORT ")
    )
    report = json.loads(line.removeprefix("ISOLATION-REPORT "))

    assert report["h5py_hdf5_major"] == 2
    assert report["landcover_before"] != "LandCover_isolation.hdf"
    assert report["infiltration_before"] != "Infiltration_isolation.hdf"
    assert report["infiltration_classes"] > 0
    assert report["maximum_deficit"] == pytest.approx(2.75)
    assert report["mannings_n"] == pytest.approx(0.0875)
    assert report["associated_landcover"] == "LandCover_isolation.hdf"
    assert report["associated_infiltration"] == "Infiltration_isolation.hdf"
    assert report["parent_loaded_clr"] is False
