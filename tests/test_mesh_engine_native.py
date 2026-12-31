"""Native (HEC-RAS) side of GeomMeshEngine on real RasExamples projects.

Needs HEC-RAS 7.0.1; HEC-RAS runs only through ras-commander on staged copies.
The fast-mesh executable is not needed.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import h5py
import pytest

from ras_commander import GeomMeshEngine, RasExamples, RasQualification, get_ras_exe

pytestmark = [pytest.mark.integration, pytest.mark.real_ras, pytest.mark.destructive_copy]


def _installed(version: str):
    exe = get_ras_exe(version)
    return Path(str(exe)) if exe != "Ras.exe" and Path(str(exe)).is_file() else None


requires_701 = pytest.mark.skipif(_installed("7.0.1") is None, reason="HEC-RAS 7.0.1 not installed")


@pytest.fixture
def pythonnet_runtime():
    """Skip unless Python.NET loads; probed at setup, never at collection.

    On Linux, ``import clr`` with pythonnet installed but no Mono/.NET runtime
    raises ``RuntimeError`` rather than ``ImportError``. The ``requires_701``
    skip mark is applied before fixtures run, so this probe runs only where
    HEC-RAS 7.0.1 is installed.
    """
    try:
        import clr  # noqa: F401
    except (ImportError, RuntimeError, OSError) as exc:
        pytest.skip(f"Python.NET runtime unavailable (ras-commander[mesh]): {type(exc).__name__}")


@pytest.fixture(scope="module")
def muncie_source(tmp_path_factory):
    return Path(RasExamples.extract_project("Muncie", output_path=tmp_path_factory.mktemp("src")))


@pytest.fixture
def workspace():
    path = Path(tempfile.mkdtemp(prefix="rcne-"))  # HEC-RAS needs short paths
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _file_version(hdf: Path) -> str:
    with h5py.File(hdf, "r") as f:
        value = f.attrs.get("File Version", b"")
    return value.decode() if isinstance(value, bytes) else str(value)


@requires_701
def test_native_build_uses_the_selected_prj_in_a_two_project_folder(muncie_source, workspace):
    project = workspace / "Muncie"
    shutil.copytree(muncie_source, project)
    for path in list(project.glob("Muncie.*")):
        shutil.copy2(path, project / path.name.replace("Muncie.", "Other.", 1))
    before = RasQualification.project_tree_fingerprint(project)
    muncie_version = _file_version(project / "Muncie.g02.hdf")

    result = GeomMeshEngine.build_mesh("02", workspace / "out", engine="native",
                                       hecras_version="7.0.1", project=project / "Other.prj")

    assert result.engine == "native" and result.geometry_hdf.name == "Other.g02.hdf"
    assert result.engine_details["plan"] == "03"
    assert _file_version(result.geometry_hdf).startswith("HEC-RAS 7.0.1")
    # Muncie.prj's geometry was not the one preprocessed.
    assert _file_version(workspace / "out" / "Muncie.g02.hdf") == muncie_version
    assert RasQualification.project_tree_fingerprint(project) == before


@requires_701
def test_generated_seeds_refresh_a_missing_compiled_geometry(pythonnet_runtime, muncie_source, workspace):
    from ras_commander.geom.GeomMeshEngine import _loaded_rasmapper_dir, _require_rasmapper_runtime

    project = workspace / "Muncie"
    shutil.copytree(muncie_source, project)
    (project / "Muncie.g02.hdf").unlink()  # a new or never-compiled geometry
    try:
        GeomMeshEngine.build_mesh("02", workspace / "out", engine="native", seeds="generated",
                                  hecras_version="7.0.1", project=project / "Muncie.prj")
    except RuntimeError as exc:
        # GeomMesh's own pre-mesh checks may refuse this public geometry, but the
        # refreshed copy must get past the compiled-HDF gate to seed generation.
        assert "Compiled geometry HDF is missing" not in str(exc)
        assert "native seed generation failed" in str(exc)
    hecras_701 = _installed("7.0.1").parent
    assert _loaded_rasmapper_dir().resolve() == hecras_701.resolve()
    other = _installed("6.6")
    if other is not None:
        with pytest.raises(RuntimeError, match="already loaded"):
            _require_rasmapper_runtime(other.parent)
    _require_rasmapper_runtime(hecras_701)


@requires_701
def test_native_build_from_a_read_only_source(muncie_source, workspace):
    import os
    import stat

    project = workspace / "Muncie"
    shutil.copytree(muncie_source, project)
    files = [p for p in project.rglob("*") if p.is_file()]
    for path in files:
        path.chmod(stat.S_IREAD)
    try:
        before = RasQualification.project_tree_fingerprint(project)
        result = GeomMeshEngine.build_mesh("02", workspace / "out", engine="native",
                                           hecras_version="7.0.1", project=project / "Muncie.prj")
        assert _file_version(result.geometry_hdf).startswith("HEC-RAS 7.0.1")
        assert RasQualification.project_tree_fingerprint(project) == before
        assert not any(os.access(p, os.W_OK) for p in files)  # source permissions untouched
    finally:
        for path in files:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
