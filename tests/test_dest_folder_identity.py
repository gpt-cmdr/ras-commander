"""Destination identity checks compare real locations, not display paths.

``RasUtils.safe_resolve()`` keeps a mapped drive letter (``H:\\Model``) for
paths handed to HEC-RAS, while ``Path.resolve()`` turns the same folder into
its UNC target (``\\\\server\\share\\Model``). Two names for one folder must
still compare as the same folder before anything is deleted, overwritten or
copied. Otherwise ``overwrite_dest=True`` would delete the source project.

These tests run without HEC-RAS. A directory alias (a junction on Windows, a
symlink elsewhere) gives the project folder a second name, and
``safe_resolve`` is patched to keep that name the way it keeps a mapped drive.
"""

import logging
import os
from pathlib import Path

import pytest

from ras_commander import RasUtils
from ras_commander.ExecutionArtifacts import remove_plan_execution_artifacts
from ras_commander.RasCmdr import RasCmdr

from test_rascmdr_compute_plan_control_flow import (  # noqa: F401
    _make_skip_scenario,
    rascmdr_module,
    simulated_engine_tcu,  # autouse: never read or change the real TCU state
)


def _make_alias(target: Path, alias: Path) -> None:
    """Give ``target`` a second name, or skip when the host cannot."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(alias))
        else:
            alias.symlink_to(target, target_is_directory=True)
    except (OSError, ImportError, AttributeError) as exc:
        pytest.skip(f"cannot create a directory alias: {exc}")


def _keep_drive_safe_resolve(path):
    """safe_resolve as it behaves on a mapped drive: absolute, not resolved."""
    return Path(os.path.normpath(str(Path(path).absolute())))


@pytest.fixture
def aliased_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    _make_alias(project, alias)
    yield project, alias
    # Remove only the alias entry, never the folder it points to.
    if os.name == "nt":
        os.rmdir(alias)
    else:
        alias.unlink()


@pytest.fixture
def mapped_drive_safe_resolve(monkeypatch):
    monkeypatch.setattr(
        RasUtils, "safe_resolve", staticmethod(_keep_drive_safe_resolve)
    )


def test_same_location_matches_two_names_for_one_folder(
    aliased_project, mapped_drive_safe_resolve
):
    project, alias = aliased_project
    # The display paths differ, as H:\Model and its UNC target do.
    assert RasUtils.safe_resolve(alias) != RasUtils.safe_resolve(project)
    assert RasUtils._same_location(alias, project)
    assert RasUtils._same_location(str(project), project / "sub" / "..")
    assert not RasUtils._same_location(project, project.parent)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and UNC syntax")
def test_same_location_simulated_mapped_drive_and_unc(monkeypatch):
    """A mapped drive and its UNC target resolve to the same real location."""
    original_resolve = Path.resolve
    mapping = {
        "Q:": r"\\fileserver\share",
        r"\\fileserver\share": r"\\fileserver\share",
    }

    def fake_resolve(self, strict=False):
        text = os.path.normpath(str(self))
        for prefix, target in mapping.items():
            if text.upper().startswith(prefix.upper()):
                return Path(target + text[len(prefix):])
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    # No network lookups: the decision must come from the resolved locations.
    monkeypatch.setattr(os, "stat", _raise_oserror)
    assert RasUtils._same_location(r"Q:\Models\Muncie", r"\\fileserver\share\Models\Muncie")
    assert not RasUtils._same_location(r"Q:\Models\Muncie", r"\\fileserver\share\Models\Other")


def _raise_oserror(*args, **kwargs):
    raise OSError("stat unavailable")


def test_compute_plan_overwrite_never_deletes_aliased_project(
    monkeypatch, aliased_project, mapped_drive_safe_resolve
):
    project, alias = aliased_project
    ras_obj, calls = _make_skip_scenario(monkeypatch, project)
    removed = []

    def refuse_removal(path, *args, **kwargs):
        removed.append(Path(path))
        return False

    monkeypatch.setattr(
        rascmdr_module.RasUtils, "remove_with_retry", staticmethod(refuse_removal)
    )
    before = sorted(p.name for p in project.iterdir())

    result = RasCmdr.compute_plan(
        "01",
        dest_folder=alias,
        overwrite_dest=True,
        ras_object=ras_obj,
        dialog_watchdog=False,
    )

    assert removed == []
    assert sorted(p.name for p in project.iterdir()) == before
    # The aliased destination is the active project: it runs in place and the
    # smart skip applies, so nothing is copied or launched.
    assert result.success is True
    assert calls["ran"] is False


def test_compute_parallel_refuses_aliased_project_as_destination(
    monkeypatch, caplog, aliased_project, mapped_drive_safe_resolve
):
    project, alias = aliased_project
    (project / "Model.prj").write_text("Proj Title=Model\n", encoding="utf-8")
    removed = []

    def record_removal(path, *args, **kwargs):
        removed.append(Path(path))
        return False

    monkeypatch.setattr(
        rascmdr_module.RasUtils, "remove_with_retry", staticmethod(record_removal)
    )

    class _Ras:
        project_folder = project
        project_name = "Model"
        ras_version = "6.6"
        ras_exe_path = "Ras.exe"

        def check_initialized(self):
            return None

    with caplog.at_level(logging.ERROR, logger="ras_commander.RasCmdr"):
        with pytest.raises(ValueError, match="is the active project folder"):
            RasCmdr.compute_parallel(
                dest_folder=alias, overwrite_dest=True, ras_object=_Ras()
            )

    assert "is the active project folder" in caplog.text
    assert removed == []
    assert (project / "Model.prj").is_file()


def test_artifact_cleanup_accepts_aliased_project_folder(
    aliased_project, mapped_drive_safe_resolve
):
    """Containment compares real locations, so an alias is still inside."""
    project, alias = aliased_project
    (project / "Model.p01").write_text("Plan Title=p01\n", encoding="utf-8")
    hdf = project / "Model.p01.hdf"
    hdf.write_bytes(b"stale")

    cleanup = remove_plan_execution_artifacts(
        "01",
        result_format="hdf",
        project_folder=alias,
        project_name="Model",
    )

    assert not hdf.exists()
    assert (project / "Model.p01").is_file()
    assert len(cleanup.removed_paths) == 1


def test_reproject_destination_guard_rejects_aliased_source(
    aliased_project, mapped_drive_safe_resolve
):
    """A subst-style alias of the source is neither a new nor a sibling folder."""
    from ras_commander.geom.GeomProjection import GeomProjection

    project, alias = aliased_project
    with pytest.raises(ValueError, match="different from the source"):
        GeomProjection._validate_destination_project(project, alias)
    with pytest.raises(ValueError, match="inside the source"):
        GeomProjection._validate_destination_project(project, alias / "copy")
    GeomProjection._validate_destination_project(
        project, project.parent / "project_reprojected"
    )
