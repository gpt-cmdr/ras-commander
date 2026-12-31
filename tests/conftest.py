"""Suite-wide isolation for process state that real HEC-RAS interop changes."""

import copy
import os
import shutil
import sys
from pathlib import Path

import pytest

# HEC-RAS's bundled proj.db is from another PROJ release, so GDAL-backed
# packages (rasterio, fiona, pyogrio) fail every EPSG lookup once GDAL_DATA,
# PROJ_LIB or PROJ_DATA point at it. The library's RasMapperLib loaders and
# worker launchers restore these variables themselves
# (_gdal_runtime.preserved_gdal_process_environment); the public
# setup_gdal_bridge() APIs still configure the process on request. Restore the
# session's starting values after each test as a backstop so test order cannot
# matter. This cannot repair a leak on its own: rasterio reads PROJ_DATA and
# PROJ_LIB once, when it is first imported.
_GDAL_ENVIRONMENT = ("GDAL_DATA", "PROJ_LIB", "PROJ_DATA")
_SESSION_GDAL_ENVIRONMENT = {name: os.environ.get(name) for name in _GDAL_ENVIRONMENT}


def pytest_collection_modifyitems(config, items):
    """Skip synthetic_hdf_layout tests when the native engine is required.

    These tests write HDF layouts (variable-length text, missing companion
    tables, malformed fixtures) that HEC-RAS does not produce. The native engine
    qualifies observed layouts only and refuses the rest by design, so under
    RAS_COMMANDER_FAST_HDF=native/required they test nothing but that refusal.
    ``@pytest.mark.synthetic_hdf_layout("id", ...)`` limits it to those
    parametrize ids.
    """
    from ras_commander import fast_hdf

    if not fast_hdf.native_required():
        return
    skip = pytest.mark.skip(
        reason="synthetic HDF layout HEC-RAS does not write; the native engine "
        "refuses unobserved layouts by design (RAS_COMMANDER_FAST_HDF required)"
    )
    for item in items:
        marker = item.get_closest_marker("synthetic_hdf_layout")
        if marker is None:
            continue
        callspec = getattr(item, "callspec", None)
        if not marker.args or (callspec is not None and callspec.id in marker.args):
            item.add_marker(skip)


_FAILED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.failed:
        item.stash[_FAILED] = True
    return report


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    """Empty the tmp_path of a test that passed.

    The offline tier writes about 26 GB of project copies, more than a CI runner
    can be relied on to have free. The empty folder stays, so no later test gets
    the same path: pytest shortens long test names, and
    ``tmp_path_retention_policy=failed`` would let two tests share a path. The
    library remembers some paths for the life of the process, for example to
    warn once per file.
    """
    folder = (getattr(item, "funcargs", None) or {}).get("tmp_path")
    result = yield
    if folder is None or item.stash.get(_FAILED, False):
        return result
    basetemp = item.config._tmp_path_factory.getbasetemp()
    if basetemp in Path(folder).parents:
        for child in Path(folder).iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    return result


def _detach_dotnet_console():
    """Point .NET Console output at a null writer once the CLR is loaded.

    .NET binds Console.Out/Error to the standard handles on first use. Under
    pytest's fd capture those are the capture file of the running test, which
    is closed afterwards, so RasMapperLib progress output in any later test of
    the same worker fails with "IOException: The handle is invalid".
    """
    bootstrap = sys.modules.get("ras_commander.dotnet.clr_bootstrap")
    if bootstrap is None or not bootstrap._CLR_LOADED:
        return
    import System  # type: ignore

    System.Console.SetOut(System.IO.TextWriter.Null)
    System.Console.SetError(System.IO.TextWriter.Null)


@pytest.fixture(scope="session", autouse=True)
def _worker_example_projects_dir(tmp_path_factory):
    """Extract example projects under this worker's basetemp, not the cwd.

    RasExamples.projects_dir defaults to ``<cwd>/example_projects``, and many
    tests extract the same project names there with delete-and-replace, so
    pytest-xdist workers (and runs sharing a cwd) raced on the same folders.
    """
    from ras_commander import RasExamples

    RasExamples.projects_dir = tmp_path_factory.getbasetemp() / "example_projects"


@pytest.fixture(scope="session", autouse=True)
def _worker_fim_validation_cache(tmp_path_factory):
    """Keep persisted FIM cell-validation records under the basetemp of this worker."""
    name = "RAS_COMMANDER_FIM_VALIDATION_CACHE"
    previous = os.environ.get(name)
    os.environ[name] = str(tmp_path_factory.getbasetemp() / "fim-cell-validation")
    yield
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _global_project_put_back():
    """Give what comes next the global project that was found here.

    A test that opens a project in its temporary folder otherwise leaves `ras`
    on files that are deleted, and a later test in the same worker that names
    no project then fails on them. The copy is a deep one, because opening a
    project also changes dictionaries and data frames of `ras` in place.
    """
    from ras_commander import ras

    before = copy.deepcopy(vars(ras))
    yield
    vars(ras).clear()
    vars(ras).update(before)


@pytest.fixture(scope="module", autouse=True)
def _restore_global_project_after_module():
    """Take away the project that a fixture of a whole module opened."""
    yield from _global_project_put_back()


@pytest.fixture(autouse=True)
def _restore_global_project():
    """Take away the project that a test opened or changed."""
    yield from _global_project_put_back()


@pytest.fixture(autouse=True)
def _restore_interop_process_state():
    yield
    for name, value in _SESSION_GDAL_ENVIRONMENT.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    _detach_dotnet_console()


@pytest.fixture
def offline_atlas14_temporal(monkeypatch):
    """Serve hms-commander's NOAA temporal curves from tests/data, not the network.

    ``Atlas14Storm`` downloads the curve on first use, then keeps it in memory
    and under the user's home folder, so a test that omits this fixture can
    pass or fail depending on test order. Starting from an empty memory cache
    makes every test parse the retained NOAA file. A curve that is not retained
    fails the test instead of being downloaded.
    """
    hms_commander = pytest.importorskip("hms_commander")
    data = Path(__file__).parent / "data" / "atlas14_temporal"

    def read_retained_csv(config, cache_dir=None):
        path = data / config.url.rsplit("/", 1)[-1]
        if not path.is_file():
            pytest.fail(f"No retained NOAA temporal curve for {config.url}")
        return path.read_text(encoding="utf-8")

    storm = hms_commander.Atlas14Storm
    monkeypatch.setattr(storm, "_temporal_cache", {})
    monkeypatch.setattr(storm, "download_temporal_csv", staticmethod(read_retained_csv))
