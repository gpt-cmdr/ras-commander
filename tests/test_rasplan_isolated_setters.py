"""Plan setters must edit an isolated plan copy without an initialized project.

``RasPlan.set_num_cores(path, ..., refresh_dataframes=False)`` documents that
it updates an isolated plan copy, yet it called ``check_initialized()`` first
and raised "Project not initialized". ``set_1d_methodology`` and
``set_computation_reproducibility_mode`` shared the defect through
``_write_default_scope_plan_key``.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from ras_commander import RasExamples, RasPlan, RasPrj

try:
    import requests
except ImportError:  # downloads need the optional 'requests' package
    ARCHIVE_UNAVAILABLE: tuple = (ImportError,)
else:
    # Only a missing download dependency or a failed download means the
    # example archive is unavailable; any other error must fail the test.
    ARCHIVE_UNAVAILABLE = (ImportError, requests.exceptions.RequestException)

PROJECT = "Example 24 - Mannings-n-Calibration"
PLAN_FILE = "Manning'snCalibra.p03"
CORE_KEYS = ("UNET D1 Cores", "UNET D2 Cores", "PS Cores")


@pytest.fixture(scope="module")
def example_plan(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("mnc_plan")
    try:
        folder = RasExamples.extract_project(PROJECT, output_path=root)
    except ARCHIVE_UNAVAILABLE as exc:  # example archive unavailable offline
        pytest.skip(f"{PROJECT} could not be extracted: {exc}")
    if isinstance(folder, list):
        folder = folder[0]
    plan = Path(folder) / PLAN_FILE
    assert plan.is_file()
    return plan


@pytest.fixture
def isolated_copy(tmp_path, example_plan) -> Path:
    """Copy one real plan file into a folder with no project file."""
    staging = tmp_path / "staging"
    staging.mkdir()
    copy = staging / PLAN_FILE
    shutil.copy2(example_plan, copy)
    return copy


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="latin-1").splitlines()


def _core_lines(path: Path) -> list[str]:
    return [line for line in _lines(path) if line.startswith(tuple(f"{k}=" for k in CORE_KEYS))]


def _uninitialized() -> RasPrj:
    project = RasPrj()
    with pytest.raises(RuntimeError, match="not initialized"):
        project.check_initialized()
    return project


def test_set_num_cores_on_isolated_copy_without_project(isolated_copy, example_plan):
    source_before = example_plan.read_bytes()
    before = _lines(isolated_copy)

    RasPlan.set_num_cores(
        isolated_copy, 3, ras_object=_uninitialized(), refresh_dataframes=False
    )

    cores = _core_lines(isolated_copy)
    assert {line.split("=")[0] for line in cores} == set(CORE_KEYS)
    assert all(line.split("=", 1)[1] == " 3" for line in cores)
    other_before = [line for line in before if not line.startswith(tuple(f"{k}=" for k in CORE_KEYS))]
    other_after = [line for line in _lines(isolated_copy) if line not in cores]
    assert other_after == other_before
    assert example_plan.read_bytes() == source_before


def test_set_num_cores_with_global_ras_and_string_path(isolated_copy, monkeypatch):
    # The package rebinds ``ras_commander.RasPlan`` to the class, so patch
    # the module's global ``ras`` through ``sys.modules``.
    rasplan_module = sys.modules["ras_commander.RasPlan"]
    monkeypatch.setattr(rasplan_module, "ras", _uninitialized())
    RasPlan.set_num_cores(str(isolated_copy), 0, refresh_dataframes=False)

    assert sorted(_core_lines(isolated_copy)) == sorted(f"{k}= 0" for k in CORE_KEYS)


def test_default_scope_setters_on_isolated_copy_without_project(isolated_copy):
    project = _uninitialized()

    RasPlan.set_1d_methodology(
        isolated_copy, "finite volume", ras_object=project, refresh_dataframes=False
    )
    RasPlan.set_computation_reproducibility_mode(
        isolated_copy, 2, ras_object=project, refresh_dataframes=False
    )

    lines = _lines(isolated_copy)
    assert [l for l in lines if l.startswith("UNET 1D Methodology=")] == [
        "UNET 1D Methodology=Finite Volume"
    ]
    assert [l for l in lines if l.startswith("Computation Reproducibility Mode=")] == [
        "Computation Reproducibility Mode=2"
    ]


@pytest.mark.parametrize(
    "call",
    [
        lambda path, project: RasPlan.set_num_cores(path, 2, ras_object=project),
        lambda path, project: RasPlan.set_1d_methodology(
            path, "Finite Volume", ras_object=project
        ),
        lambda path, project: RasPlan.set_computation_reproducibility_mode(
            path, 1, ras_object=project
        ),
    ],
)
def test_refresh_still_requires_initialized_project(isolated_copy, call):
    before = isolated_copy.read_bytes()

    with pytest.raises(RuntimeError, match="not initialized"):
        call(isolated_copy, _uninitialized())

    assert isolated_copy.read_bytes() == before


def test_plan_number_still_requires_initialized_project():
    with pytest.raises(RuntimeError, match="not initialized"):
        RasPlan.set_num_cores(
            "03", 2, ras_object=_uninitialized(), refresh_dataframes=False
        )


def test_missing_explicit_path_is_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        RasPlan.set_num_cores(
            tmp_path / "Missing.p01",
            2,
            ras_object=_uninitialized(),
            refresh_dataframes=False,
        )


def test_missing_explicit_path_never_edits_the_project_plan(tmp_path, example_plan):
    """A missing path ending in ``.p03`` must not select the project's p03."""
    from ras_commander import init_ras_project

    project_folder = tmp_path / "project"
    shutil.copytree(example_plan.parent, project_folder)
    project = RasPrj()
    init_ras_project(project_folder, ras_object=project, hide_intro=True)
    project_plan = project_folder / PLAN_FILE
    before = project_plan.read_bytes()

    with pytest.raises(FileNotFoundError):
        RasPlan.set_num_cores(
            tmp_path / "elsewhere" / PLAN_FILE,
            7,
            ras_object=project,
            refresh_dataframes=False,
        )

    assert project_plan.read_bytes() == before
