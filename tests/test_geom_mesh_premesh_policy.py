"""GeomMesh.generate(premesh_policy=...): opt-in warn-only pre-mesh containment."""

import logging
from importlib import import_module
import os
import platform
from pathlib import Path

import pytest

from ras_commander import RasExamples, RasPlan, RasPrj, init_ras_project
from ras_commander.geom import GeomMesh
from ras_commander.geom.GeomMesh import _apply_premesh_policy, _check_premesh_policy
from ras_commander.geom.GeomMeshDataclasses import (
    DomainContainmentResult,
    DomainContainmentViolation,
    MeshResult,
)

geom_mesh_module = import_module("ras_commander.geom.GeomMesh")

HECRAS_INTEGRATION_ENV = "RAS_COMMANDER_RUN_HECRAS_INTEGRATION"


def _bald_eagle(tmp_path):
    project = Path(RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=tmp_path))
    return project, init_ras_project(project, "7.0.1", ras_object=RasPrj())


def test_invalid_policy_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="premesh_policy"):
        _check_premesh_policy("lenient")
    _project, ras = _bald_eagle(tmp_path)
    with pytest.raises(ValueError, match="premesh_policy"):
        GeomMesh.generate("02", ras_object=ras, premesh_policy="off")


def _snapshot(folder):
    return {
        str(path.relative_to(folder)): (path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("entry", ["generate", "generate_all"])
def test_invalid_policy_fails_fast_without_side_effects(tmp_path, monkeypatch, entry):
    """An invalid policy is rejected before native load, HDF refresh or any write.

    generate_all() used to defer the check to generate(), so the compiled
    geometry HDF could be refreshed first, and a geometry without 2D areas
    never validated the policy at all.
    """
    geom_text = tmp_path / "Model.g01"
    geom_text.write_text(
        "Geom Title=No 2D areas\nProgram Version=6.60\n", encoding="utf-8"
    )
    (tmp_path / "Model.g01.hdf").write_bytes(b"not a real hdf")
    before = _snapshot(tmp_path)

    calls = []

    def _forbidden(name):
        def _record(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} ran before premesh_policy validation")
        return _record

    for name in ("_resolve_geom_text_path", "_load_dlls", "_ensure_hdf", "_imports"):
        monkeypatch.setattr(geom_mesh_module, name, _forbidden(name))

    with pytest.raises(ValueError, match="premesh_policy"):
        getattr(GeomMesh, entry)(geom_text, premesh_policy="lenient")

    assert calls == []
    assert _snapshot(tmp_path) == before


def test_generate_clips_real_near_perimeter_breakline_and_preserves_geometry(
    monkeypatch, tmp_path
):
    project, ras = _bald_eagle(tmp_path)
    geometry = project / "BaldEagleDamBrk.g02"
    before = geometry.read_bytes()

    def stop_after_gate(hecras_dir=None):
        raise RuntimeError("stop after containment gate")

    monkeypatch.setattr(geom_mesh_module, "_load_dlls", stop_after_gate)
    result = GeomMesh.generate("02", ras_object=ras, allow_boundary_connections=True)

    assert not result.ok
    assert "stop after containment gate" in result.error_message
    assert result.domain_containment is not None and result.domain_containment.ok
    assert result.premesh_policy == "strict" and result.premesh_warnings == []
    assert geometry.read_bytes() == before


def _containment(violations):
    return DomainContainmentResult(
        mesh_name="Area", geom_hdf_path="Area.g01.hdf", base_cell_spacing=100.0,
        inward_buffer_distance=100.0, admissible_geometry_type="Polygon",
        checked_counts={"breakline": 2}, violations=violations,
    )


def test_warn_records_and_logs_every_violation(caplog):
    violations = [
        DomainContainmentViolation("breakline", "BL 1", 4, "LineString", "outside_one_cell_inward_buffer"),
        DomainContainmentViolation("breakline", "BL 2", 5, "", "fewer_than_two_points"),
    ]
    result = MeshResult(mesh_name="Area", status="error", premesh_policy="warn")
    with caplog.at_level(logging.WARNING):
        assert _apply_premesh_policy(_containment(violations), "warn", result, "initial")
    assert [w["feature_name"] for w in result.premesh_warnings] == ["BL 1", "BL 2"]
    assert {w["stage"] for w in result.premesh_warnings} == {"initial"}
    assert "fewer_than_two_points" in caplog.text and "BL 2" in caplog.text


def test_strict_stops_and_passing_audit_continues():
    violation = DomainContainmentViolation("structure", "", 0, "LineString", "outside")
    result = MeshResult(mesh_name="Area", status="error")
    assert not _apply_premesh_policy(_containment([violation]), "strict", result, "initial")
    assert _apply_premesh_policy(_containment([]), "strict", result, "initial")
    assert _apply_premesh_policy(_containment([]), "warn", result, "initial")
    assert result.premesh_warnings == []


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(
    platform.system() != "Windows" or os.environ.get(HECRAS_INTEGRATION_ENV) != "1",
    reason="Requires Windows, HEC-RAS, and explicit opt-in integration execution",
)
@pytest.mark.parametrize("geom, breakline", [("02", "Breakline 1"), ("03", "SayersDam")])
def test_warn_meshes_real_area_and_hecras_preprocesses_it(tmp_path, geom, breakline):
    from ras_commander.geom import GeomPreprocessor

    project, ras = _bald_eagle(tmp_path)
    result = GeomMesh.generate(
        geom, ras_object=ras, allow_boundary_connections=True, premesh_policy="warn"
    )
    assert result.ok, result.error_message
    assert [w["feature_name"] for w in result.premesh_warnings] == [breakline]
    ras = init_ras_project(project, "7.0.1", ras_object=RasPrj())
    plans = ras.plan_df.loc[ras.plan_df.geometry_number == geom, "plan_number"].tolist()
    if plans:
        plan = plans[0]
    else:
        plan = ras.plan_df.plan_number.iloc[0]
        RasPlan.set_geom(plan, geom, ras_object=ras)
        ras = init_ras_project(project, "7.0.1", ras_object=RasPrj())
    pre = GeomPreprocessor.run_geometry_preprocessor(plan, ras_object=ras, max_wait=3600)
    assert pre.success, pre.error
