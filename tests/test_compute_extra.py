"""Contracts for the lean RasCmdr command-line execution installation."""

from pathlib import Path
import inspect
import json
import runpy
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_metadata(monkeypatch):
    captured = {}

    def fake_setup(**kwargs):
        captured.update(kwargs)

    monkeypatch.chdir(REPO_ROOT)
    monkeypatch.setattr("setuptools.setup", fake_setup)
    runpy.run_path(str(REPO_ROOT / "setup.py"), run_name="__main__")
    return captured


def test_compute_extra_has_only_process_supervision_dependencies(monkeypatch):
    metadata = _setup_metadata(monkeypatch)

    assert metadata["install_requires"][:3] == ["h5py", "numpy", "pandas"]
    # The other three are platform-marked binary engines: fast-hdf, taudem-fast (the
    # RasTauDem default engine; its wheels carry only the executable) and fast-dss.
    assert len(metadata["install_requires"]) == 6
    assert metadata["install_requires"][3].startswith("ras-commander-fast-hdf>=")
    assert metadata["install_requires"][4] == (
        'taudem-fast>=0.1.1,<0.2; (platform_system == "Windows" and platform_machine == "AMD64")'
        ' or (platform_system == "Linux" and platform_machine == "x86_64")'
    )
    assert metadata["install_requires"][5].startswith("ras-commander-fast-dss>=")
    expected = [
        "psutil>=5.7.0",
        'pywin32>=227; sys_platform == "win32"',
    ]
    assert metadata["extras_require"]["compute"] == expected
    assert metadata["extras_require"]["execution"] == expected

    full = metadata["extras_require"]["full"]
    for dependency in (
        "geopandas",
        "rasterio",
        "matplotlib",
        "scipy",
        "xarray",
        "shapely>=2.0",
        "pyarrow>=14.0",
        "hms-commander>=0.3.1",
        *expected,
    ):
        assert dependency in full


def test_native_hdf_engine_is_a_core_dependency_on_wheel_platforms(monkeypatch):
    from packaging.requirements import Requirement

    metadata = _setup_metadata(monkeypatch)
    native = [Requirement(spec) for spec in metadata["install_requires"]
              if spec.startswith("ras-commander-fast-hdf")]
    assert len(native) == 1
    requirement = native[0]
    assert str(requirement.specifier) == "<0.6,>=0.5.0"
    assert requirement.marker is not None

    def environment(system, machine, implementation="CPython"):
        return {"platform_system": system, "platform_machine": machine,
                "platform_python_implementation": implementation}

    # Platforms with published wheels install the engine automatically.
    for system, machine in (("Windows", "AMD64"), ("Linux", "x86_64"),
                            ("Darwin", "arm64")):
        assert requirement.marker.evaluate(environment(system, machine))
    # Elsewhere pip must never be asked to build the Rust source distribution.
    for env in (environment("Windows", "ARM64"), environment("Linux", "aarch64"),
                environment("Darwin", "x86_64"),
                environment("Linux", "x86_64", "PyPy")):
        assert not requirement.marker.evaluate(env)

    # The former opt-in extras still resolve (no marker: they request a source
    # build on platforms without wheels).
    for extra in ("fast", "fast-hdf"):
        assert metadata["extras_require"][extra] == ["ras-commander-fast-hdf>=0.5.0,<0.6"]


def test_compute_facade_imports_without_full_feature_stack():
    script = r'''
import importlib.abc
import json
import sys

forbidden = {
    "geopandas", "rasterio", "matplotlib", "scipy", "xarray", "shapely",
    "pyarrow", "pyproj", "rasterstats", "rtree", "requests", "tqdm",
    "hms_commander",
}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in forbidden:
            raise ModuleNotFoundError(fullname)
        return None

sys.meta_path.insert(0, Blocker())
from ras_commander.compute import (
    ComputeParallelResult,
    ComputeResult,
    GeometryPreprocessResult,
    HdfResultsPlan,
    PreprocessResult,
    RasCmdr,
    RasPlan,
    RasPreprocess,
    RasPrj,
    ResultsParser,
    ResultsSummary,
    init_ras_project,
    ras,
)

assert "ras_commander.RasControl" not in sys.modules
assert all(name not in globals() for name in ("RasControl", "RasControlResult"))
print(json.dumps({
    "exports": [
        RasCmdr.__name__, RasPlan.__name__, RasPrj.__name__,
        RasPreprocess.__name__, PreprocessResult.__name__,
        GeometryPreprocessResult.__name__,
        ComputeResult.__name__, ComputeParallelResult.__name__,
        HdfResultsPlan.__name__, ResultsParser.__name__, ResultsSummary.__name__,
    ],
    "project_initialized": getattr(ras, "project_folder", None) is not None,
    "initializer_callable": callable(init_ras_project),
}))
'''
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(completed.stdout.strip().splitlines()[-1])

    assert payload["exports"] == [
        "RasCmdr",
        "RasPlan",
        "RasPrj",
        "RasPreprocess",
        "PreprocessResult",
        "GeometryPreprocessResult",
        "ComputeResult",
        "ComputeParallelResult",
        "HdfResultsPlan",
        "ResultsParser",
        "ResultsSummary",
    ]
    assert payload["initializer_callable"] is True


def test_terrain_and_taudem_import_on_the_core_install():
    """Issue #942: the core install has neither psutil nor the full stack."""
    script = r'''
import importlib.abc
import json
import sys

forbidden = {
    "psutil", "win32api", "win32con", "win32gui", "win32process",
    "pythoncom", "pywintypes", "clr", "pythonnet",
    "geopandas", "rasterio", "matplotlib", "scipy", "xarray", "shapely",
    "pyarrow", "pyproj", "rasterstats", "rtree", "requests", "tqdm",
    "hms_commander",
}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in forbidden:
            raise ModuleNotFoundError(fullname, name=fullname)
        return None

sys.meta_path.insert(0, Blocker())
from ras_commander.terrain import RasTauDem, RasTerrain
from ras_commander.RasterPerformance import (
    GeoTiffWriteOptions,
    ProcessTreeProfiler,
    get_system_memory_snapshot,
)
from ras_commander._optional_deps import OptionalDependencyError

assert "psutil" not in sys.modules
errors = []
for call in (get_system_memory_snapshot, ProcessTreeProfiler):
    try:
        call()
    except OptionalDependencyError as exc:
        errors.append(str(exc))
print(json.dumps({
    "classes": [RasTauDem.__name__, RasTerrain.__name__],
    "options": GeoTiffWriteOptions().compression,
    "errors": errors,
}))
'''
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(completed.stdout.strip().splitlines()[-1])

    assert payload["classes"] == ["RasTauDem", "RasTerrain"]
    assert payload["options"] == "LZW"
    assert len(payload["errors"]) == 2
    for message in payload["errors"]:
        assert "'psutil'" in message
        assert 'pip install "ras-commander[compute]"' in message


def test_representative_top_level_exports_remain_available():
    from ras_commander import (
        BenefitAreaConfig,
        HdfResultsPlan,
        RasCmdr,
        RasSteady,
        RasUnsteady,
        StoreMapPerformanceOptions,
    )
    from ras_commander.RasBenefits import BenefitAreaConfig as LegacyBenefitAreaConfig
    from ras_commander.RasterPerformance import (
        StoreMapPerformanceOptions as LegacyStoreMapPerformanceOptions,
    )
    from ras_commander.compute import RasCmdr as ComputeRasCmdr

    assert HdfResultsPlan.__name__ == "HdfResultsPlan"
    assert RasSteady.__name__ == "RasSteady"
    assert RasUnsteady.__name__ == "RasUnsteady"
    assert ComputeRasCmdr is RasCmdr
    assert BenefitAreaConfig is LegacyBenefitAreaConfig
    assert StoreMapPerformanceOptions is LegacyStoreMapPerformanceOptions
    assert BenefitAreaConfig.__module__ == "ras_commander.RasBenefits"
    assert (
        StoreMapPerformanceOptions.__module__
        == "ras_commander.RasterPerformance"
    )
    parameters = inspect.signature(RasCmdr.compute_plan).parameters
    assert "refresh_inventory" not in parameters
    assert "refresh_results" not in parameters


def test_lazy_class_exports_survive_same_named_submodule_imports():
    script = r'''
import importlib
from types import ModuleType

importlib.import_module("ras_commander.RasSteady")
importlib.import_module("ras_commander.hdf.HdfMesh")

from ras_commander import RasSteady
from ras_commander.hdf import HdfMesh

assert not isinstance(RasSteady, ModuleType)
assert not isinstance(HdfMesh, ModuleType)
assert RasSteady.__name__ == "RasSteady"
assert HdfMesh.__name__ == "HdfMesh"
'''
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )


def _fast_dss_requirements(metadata):
    """The FAST-DSS requirement of the core install and of each DSS extra, by name."""
    from packaging.requirements import Requirement

    groups = {"install_requires": metadata["install_requires"],
              **{name: metadata["extras_require"][name] for name in ("dss", "dss-native", "all")}}
    found = {}
    for name, specs in groups.items():
        native = [Requirement(spec) for spec in specs if spec.startswith("ras-commander-fast-dss")]
        assert len(native) == 1, name
        found[name] = native[0]
    return found


def _requested(requirement, system, machine, implementation="CPython"):
    return requirement.marker.evaluate({
        "platform_python_implementation": implementation,
        "platform_system": system, "platform_machine": machine})


@pytest.mark.parametrize("macos_published", [False, True])
def test_native_dss_engine_is_a_default_dependency(monkeypatch, macos_published):
    """FAST-DSS is a core dependency on its wheel platforms.

    0.2.0 has no macOS wheels, so pip must not be sent to a Rust build there. The switch
    in setup.py raises the floor to 0.3.0 and adds macOS in one step, once that release
    is on PyPI; both states are checked here.
    """
    source = (REPO_ROOT / "setup.py").read_text(encoding="utf-8")
    switch = "\nFAST_DSS_MACOS_WHEELS_PUBLISHED = "
    assert source.count(switch) == 1
    current = source.split(switch, 1)[1].split("\n", 1)[0]
    assert current in ("False", "True")
    if current != str(macos_published):
        captured = {}
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.setattr("setuptools.setup", captured.update)
        code = compile(source.replace(switch + current, switch + str(macos_published)),
                       str(REPO_ROOT / "setup.py"), "exec")
        exec(code, {"__name__": "__main__", "__file__": str(REPO_ROOT / "setup.py")})
        metadata = captured
    else:
        metadata = _setup_metadata(monkeypatch)

    expected = "<0.4,>=0.3.0" if macos_published else "<0.3,>=0.1.3"
    for name, requirement in _fast_dss_requirements(metadata).items():
        assert str(requirement.specifier) == expected, name
        for system, machine in (("Windows", "AMD64"), ("Linux", "x86_64"), ("Linux", "aarch64")):
            assert _requested(requirement, system, machine), (name, system, machine)
        for machine in ("arm64", "x86_64"):
            assert _requested(requirement, "Darwin", machine) is macos_published, (name, machine)
        assert not _requested(requirement, "Linux", "x86_64", "PyPy"), name
        assert not _requested(requirement, "Windows", "ARM64"), name
        assert not _requested(requirement, "Linux", "ppc64le"), name


def test_default_install_does_not_pin_numpy_below_2(monkeypatch):
    """pydsstools (NumPy<2 on CPython 3.10-3.12) stays in the opt-in dss-native extra."""
    metadata = _setup_metadata(monkeypatch)
    extras = metadata["extras_require"]
    for spec in metadata["install_requires"] + extras["all"]:
        assert not spec.startswith("pydsstools"), spec
        assert "numpy<2" not in spec.replace(" ", ""), spec
    # pydsstools stays in dss-native for write_precip_grid_arrays on "java".
    assert "pydsstools>=3.1.0,<4" in extras["dss-native"]
    assert "pyjnius" in extras["dss"]


def test_fast_mesh_extra_is_published_on_wheel_platforms(monkeypatch):
    """The opt-in fast-mesh engine is published on PyPI as Windows x64 and
    Linux x86_64 wheels, stays out of core install_requires, and is included in
    ``fast-mesh``, ``full``, and ``all`` with a platform marker."""
    from packaging.requirements import Requirement

    metadata = _setup_metadata(monkeypatch)
    extras = metadata["extras_require"]
    (spec,) = extras["fast-mesh"]
    requirement = Requirement(spec)
    assert requirement.name == "ras-commander-fast-mesh"
    assert str(requirement.specifier) == "<0.2,>=0.1.1"
    assert requirement.marker is not None
    assert not any(dep.startswith("ras-commander-fast-mesh") for dep in metadata["install_requires"])

    for system, machine in (("Windows", "AMD64"), ("Linux", "x86_64")):
        assert requirement.marker.evaluate({
            "platform_system": system,
            "platform_machine": machine,
        }), (system, machine)
    for system, machine in (("Darwin", "arm64"), ("Darwin", "x86_64"),
                            ("Windows", "ARM64"), ("Linux", "aarch64")):
        assert not requirement.marker.evaluate({
            "platform_system": system,
            "platform_machine": machine,
        }), (system, machine)

    namespace = runpy.run_path(str(REPO_ROOT / "setup.py"), run_name="setup_inspection")
    assert namespace["FAST_MESH_PUBLISHED"] is True
    for name in ("full", "all"):
        matching = [Requirement(dep) for dep in extras[name]
                    if dep.startswith("ras-commander-fast-mesh")]
        assert len(matching) == 1, name
        assert str(matching[0].specifier) == "<0.2,>=0.1.1"
        assert matching[0].marker == requirement.marker


def test_fast_mesh_published_install_hint_and_repository_status(monkeypatch):
    """Install errors and gap-report repository metadata reflect the published release."""
    import pytest

    from ras_commander.geom import _fast_mesh_engine as fm

    assert "pending" not in fm.REPOSITORY_STATUS.lower()
    assert "until it exists" not in fm.REPOSITORY_STATUS.lower()
    assert fm.REPOSITORY_URL in fm.REPOSITORY_STATUS

    monkeypatch.delenv(fm.ENV_VAR, raising=False)
    monkeypatch.setattr(fm, "_installed_executable", lambda: None)
    monkeypatch.setattr(fm.shutil, "which", lambda _name: None)
    with pytest.raises(fm.FastMeshNotFoundError) as exc_info:
        fm.find_executable()
    message = str(exc_info.value)
    assert 'pip install "ras-commander[fast-mesh]"' in message
    assert "pip install ras-commander-fast-mesh" in message
    assert "once ras-commander-fast-mesh is published" not in message.lower()
