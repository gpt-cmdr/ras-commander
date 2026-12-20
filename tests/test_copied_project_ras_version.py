"""A copied project keeps the source project's ``ras_version``.

The copies were opened with ``RasPrj.initialize()``, which takes only the
executable path, so the version given to ``init_ras_project()`` was lost. With
an executable path that does not name a release, compute_test_mode() could not
choose a result format and computed nothing. No HEC-RAS process is started.
"""

from pathlib import Path

import pytest

from ras_commander import RasCmdr, RasPrj

VERSION = "6.6"


class _Stop(Exception):
    """Ends the call under test once the copied project has been seen."""


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "Model"
    folder.mkdir()
    (folder / "Model.prj").write_text(
        "Proj Title=Model\nCurrent Plan=p01\nEnglish Units\n"
        "Geom File=g01\nFlow File=f01\nPlan File=p01\n", encoding="utf-8"
    )
    (folder / "Model.p01").write_text(
        "Plan Title=Base\nShort Identifier=Base\nGeom File=g01\nFlow File=f01\n",
        encoding="utf-8",
    )
    (folder / "Model.g01").write_text("Geom Title=Base\n", encoding="utf-8")
    (folder / "Model.f01").write_text(
        "Flow Title=Base\nNumber of Profiles= 1 \nProfile Names=PF1\n", encoding="utf-8"
    )
    project = RasPrj()
    # The executable folder names no release, as with a custom install path.
    project.initialize(folder, str(tmp_path / "engine" / "Ras.exe"))
    project.ras_version = VERSION
    return project


@pytest.fixture
def computed(monkeypatch):
    """Record the version each compute_plan() call receives."""
    seen = []

    def fake_compute_plan(plan_number, ras_object=None, **kwargs):
        seen.append((Path(ras_object.project_folder).name, ras_object.ras_version))
        return False

    monkeypatch.setattr(RasCmdr, "compute_plan", staticmethod(fake_compute_plan))
    return seen


def test_compute_plan_dest_folder_keeps_ras_version(source, tmp_path, monkeypatch):
    from ras_commander.RasPlan import RasPlan

    seen = []

    def stop(plan_number, ras_object=None):
        seen.append((ras_object.project_folder, getattr(ras_object, "ras_version", None)))
        raise _Stop

    monkeypatch.setattr(RasCmdr, "_tcu_blocks_launch", staticmethod(lambda ras_object: False))
    monkeypatch.setattr(RasPlan, "get_plan_path", staticmethod(stop))
    dest = tmp_path / "run"
    try:
        RasCmdr.compute_plan("01", dest_folder=dest, ras_object=source)
    except _Stop:
        pass
    assert seen and seen[0] == (dest, VERSION)


def test_compute_test_mode_keeps_ras_version(source, computed):
    RasCmdr.compute_test_mode("01", ras_object=source)
    assert computed == [("Model [Test]", VERSION)]


def test_compute_parallel_workers_and_destination_keep_ras_version(
    source, computed, tmp_path
):
    RasCmdr.compute_parallel(
        "01", max_workers=1, ras_object=source, dest_folder=tmp_path / "out"
    )
    assert [version for _, version in computed] == [VERSION]
    assert source.ras_version == VERSION


def test_fast_unsteady_copy_keeps_ras_version(source, tmp_path):
    from ras_commander.RasFastUnsteady import _copy_project

    assert _copy_project(source, tmp_path / "copy").ras_version == VERSION


def test_unset_version_is_not_invented(source, tmp_path):
    from ras_commander.RasFastUnsteady import _copy_project

    del source.ras_version
    assert not hasattr(_copy_project(source, tmp_path / "copy"), "ras_version")
