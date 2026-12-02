"""Unit tests for the geometry-preprocessing engine selector (no HEC-RAS).

``GeomPreprocessor.run_geometry_preprocessor(engine=...)`` and
``RasCmdr.compute_plan(preprocess_engine=...)`` choose between native HEC-RAS
and the experimental ``ras-preprocess`` engine. These tests run a fake engine
*executable* (a Python script behind a ``.cmd`` or shebang wrapper) on a real
``RasExamples`` geometry HDF relabelled as HEC-RAS 7.0.2. The fake engine
answers ``--version`` and ``all``: it returns the file's own 2D products
(success), the engine's geometry scope refusal (exit code 3) or a crash,
selected with ``FAKE_RAS_PREPROCESS_MODE``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from ras_commander import (
    GeomPreprocessor,
    RasCmdr,
    RustPreprocessError,
    RustPreprocessNotFoundError,
    RustPreprocessRefusedError,
)
from ras_commander.ComputeResults import GeometryPreprocessResult
from ras_commander.RasCurrency import RasCurrency
from ras_commander.RasExamples import RasExamples
from ras_commander.geom import _preprocess_engine as pe
from ras_commander.geom import _rust_preprocess as rp

pytestmark = pytest.mark.filterwarnings("ignore::ras_commander.geom._rust_preprocess.ExperimentalWarning")

V702 = "HEC-RAS 7.0.2 October 2026"
RAS_702 = r"C:\Program Files (x86)\HEC\HEC-RAS\7.0.2\Ras.exe"

FAKE_ENGINE = textwrap.dedent(
    r'''
    """Fake ras-preprocess for RAS Commander unit tests."""
    import json, os, sys
    from pathlib import Path

    import h5py
    import numpy as np

    PRODUCTS = ("Cells Center Manning's n", "Cells Minimum Elevation", "Cells Surface Area",
                "Cells Volume Elevation Info", "Cells Volume Elevation Values",
                "Faces Area Elevation Info", "Faces Area Elevation Values",
                "Faces Low Elevation Centroid", "Faces Minimum Elevation")
    AREAS = "Geometry/2D Flow Areas"
    BRIDGES = {"id": "bridges", "label": "Bridges", "count": 2, "source": "hdf",
               "location": "Geometry/Structures"}

    def arg(args, name):
        return args[args.index(name) + 1] if name in args else None

    def main(args):
        if args[:1] == ["--version"]:
            print("ras-preprocess 0.0.0-fake")
            return 0
        mode = os.environ.get("FAKE_RAS_PREPROCESS_MODE", "ok")
        geom, report_path, out = Path(args[1]), arg(args, "--report"), arg(args, "--out")
        if mode == "refuse":
            report = {"components": [BRIDGES], "refused": {
                "reason": "unqualified-geometry-components",
                "message": "geometry has components outside the qualified scope: Bridges (2)",
                "components": [BRIDGES]}}
            Path(report_path).write_text(json.dumps(report))
            print(json.dumps(report))
            print("ras-preprocess: refused", file=sys.stderr)
            return 3
        if mode == "crash":
            print("ras-preprocess: internal error: index out of bounds", file=sys.stderr)
            return 101
        out = Path(out)
        out.mkdir(parents=True)
        entries, areas = [], []
        with h5py.File(geom, "r") as f:
            for area, grp in f[AREAS].items():
                if not isinstance(grp, h5py.Group) or "Cells Volume Elevation Info" not in grp:
                    continue
                attrs = {}
                for k in ("Manning's n", "Cell Volume Tolerance", "Face Area Elevation Tolerance"):
                    if k in grp.attrs:
                        v = np.asarray(grp.attrs[k])
                        attrs[k] = int(v.ravel()[0]) if v.dtype.kind in "iu" else float(v.ravel()[0])
                areas.append({"area": area, "attributes": attrs})
                for name in PRODUCTS:
                    a = grp[name][()]
                    file = f"{len(entries)}.bin"
                    a.astype(a.dtype.newbyteorder("<")).tofile(out / file)
                    entries.append({"area": area, "dataset": name, "stage": 0,
                                    "dtype": a.dtype.newbyteorder("<").str,
                                    "shape": list(a.shape), "file": file})
        (out / "manifest.json").write_text(json.dumps({"mode": "native", "areas": areas, "datasets": entries}))
        Path(report_path).write_text(json.dumps({
            "components": [], "refused": None, "areas": [a["area"] for a in areas],
            "qualified_components": ["2d-connections"]}))
        return 0

    sys.exit(main(sys.argv[1:]))
    '''
)


def _write_fake_engine(folder: Path) -> Path:
    """A runnable fake ``ras-preprocess`` in ``folder`` (found on PATH there too)."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "fake_ras_preprocess.py"
    script.write_text(FAKE_ENGINE, encoding="utf-8")
    if sys.platform == "win32":
        exe = folder / "ras-preprocess.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = folder / "ras-preprocess"
        exe.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe


@pytest.fixture(scope="module")
def chippewa_hdf(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("engine_hook_chippewa")
    project = RasExamples.extract_project("Chippewa_2D", output_path=root)
    g = project / "Chippewa_2D.g01.hdf"
    assert g.is_file()
    return g


@pytest.fixture
def geom(chippewa_hdf, tmp_path) -> Path:
    """A writable HEC-RAS 7.0.2-labelled copy of the Chippewa geometry HDF."""
    g = tmp_path / "proj" / "Hook.g01.hdf"
    g.parent.mkdir()
    shutil.copy2(chippewa_hdf, g)
    with h5py.File(g, "r+") as f:
        f.attrs["File Version"] = np.bytes_(V702)
        assert f["Geometry"].attrs.get("Complete Geometry") is not None
    return g


@pytest.fixture
def ras_702(geom):
    return SimpleNamespace(ras_exe_path=RAS_702, ras_version="7.0.2",
                           project_folder=geom.parent, project_name="Hook")


@pytest.fixture
def fake_engine(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv(rp.ENGINE_ENV_VAR, raising=False)
    monkeypatch.delenv(rp.LEGACY_ENGINE_ENV_VAR, raising=False)
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "ok")
    return _write_fake_engine(tmp_path / "engine")


@pytest.fixture(autouse=True)
def _current_geometry(monkeypatch):
    """Treat the geometry HDF as current with its text (the stub project has no .g01)."""
    monkeypatch.setattr(RasCurrency, "is_geom_preprocessing_current",
                        staticmethod(lambda plan, ras_obj: (True, "current")))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _no_path_engine(monkeypatch):
    monkeypatch.delenv(rp.ENGINE_ENV_VAR, raising=False)
    monkeypatch.delenv(rp.LEGACY_ENGINE_ENV_VAR, raising=False)
    monkeypatch.setattr(rp.shutil, "which", lambda name: None)
    monkeypatch.setattr(rp, "_packaged_engine", lambda: None)


# ---------------------------------------------------------------------------
# Engine discovery
# ---------------------------------------------------------------------------


def test_fake_engine_is_a_real_executable(fake_engine):
    info = rp.resolve_engine(fake_engine)
    assert info.version == "ras-preprocess 0.0.0-fake" and info.source == "engine_exe"


def test_discovery_order_explicit_env_legacy_path(fake_engine, tmp_path, monkeypatch):
    other = _write_fake_engine(tmp_path / "other")
    monkeypatch.setenv("PATH", str(fake_engine.parent) + os.pathsep + os.environ.get("PATH", ""))
    assert rp.resolve_engine().source == "PATH"
    monkeypatch.setenv(rp.LEGACY_ENGINE_ENV_VAR, str(other))
    assert rp.resolve_engine().source == rp.LEGACY_ENGINE_ENV_VAR
    monkeypatch.setenv(rp.ENGINE_ENV_VAR, str(fake_engine))
    info = rp.resolve_engine()
    assert info.source == "RAS_COMMANDER_PREPROCESS_ENGINE" and info.path == fake_engine.resolve()
    assert rp.resolve_engine(other).source == "engine_exe"


def test_packaged_engine_hook_is_last(fake_engine, monkeypatch):
    _no_path_engine(monkeypatch)
    monkeypatch.setattr(rp, "_packaged_engine", lambda: fake_engine)
    assert rp.resolve_engine().source == rp.ENGINE_ENTRY_POINT_GROUP == "ras_commander.engines"


def test_missing_engine_message_names_the_variable(monkeypatch):
    _no_path_engine(monkeypatch)
    with pytest.raises(RustPreprocessNotFoundError, match="RAS_COMMANDER_PREPROCESS_ENGINE"):
        rp.resolve_engine()


# ---------------------------------------------------------------------------
# select_and_run_rust
# ---------------------------------------------------------------------------


def test_invalid_engine_name():
    with pytest.raises(ValueError, match="'native', 'rust', 'auto'"):
        pe.normalize_engine("fast")
    assert pe.normalize_engine(" Rust ") == "rust"


@pytest.mark.parametrize("engine", ["rust", "auto"])
def test_success_writes_tables_and_records_rust(engine, geom, ras_702, fake_engine, caplog):
    caplog.set_level("INFO", logger=pe.logger.name)
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine=engine, rust_engine_path=fake_engine)
    assert sel.engine_used == "rust" and sel.fallback_reason is None and not sel.refused_components
    assert sel.rust_engine["version"] == "ras-preprocess 0.0.0-fake"
    assert any(d.endswith("/Cells Volume Elevation Values") for d in sel.rust_written_datasets)
    assert all(sel.rust_written_hashes.values())
    # No backup is left in the project folder.
    assert not list(geom.parent.glob("*.pre-rust.bak"))
    record = sel.to_dict()
    assert record["requested"] == engine and record["engine_used"] == "rust" and record["experimental"]
    json.dumps(record)
    assert "Geometry preprocessing engine for g01: Rust" in caplog.text
    assert pe.verify_rust_tables_unchanged(sel) and sel.tables_unchanged_by_run is True


def test_tables_changed_after_run_are_detected(geom, ras_702, fake_engine):
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    name = next(d for d in sel.rust_written_datasets if d.endswith("Cells Minimum Elevation"))
    with h5py.File(geom, "r+") as f:
        f[name][0] = f[name][0] + 1.0
    assert not pe.verify_rust_tables_unchanged(sel)
    assert sel.changed_by_run == [name] and sel.tables_unchanged_by_run is False


def test_attribute_change_after_run_is_detected(geom, ras_702, fake_engine):
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    area = next(d for d in sel.rust_written_datasets if d.endswith("Cells Minimum Elevation")).rsplit("/", 1)[0]
    with h5py.File(geom, "r+") as f:
        f[area].attrs["Property Tables Last Computed"] = np.bytes_("01JAN2030 00:00:00")
    assert not pe.verify_rust_tables_unchanged(sel)
    assert sel.changed_by_run == [f"{area} (attributes)"]


def test_geometric_preprocessor_in_messages_fails_the_check(geom, ras_702, fake_engine):
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    native = "Writing Geometry...\nGeometric Preprocessor HEC-RAS 7.0.2 October 2026\nFinished Processing Geometry\n"
    assert not pe.verify_rust_tables_unchanged(sel, native)
    assert sel.hecras_geometry_preprocessor_ran is True and sel.tables_unchanged_by_run is True
    assert pe.verify_rust_tables_unchanged(sel, "Writing Geometry...\nFinished Unsteady Flow Simulation\n")
    assert sel.hecras_geometry_preprocessor_ran is False
    assert pe.geometric_preprocessor_ran(None) is None


def test_rust_refusal_raises_with_components(geom, ras_702, fake_engine, monkeypatch):
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "refuse")
    before = _sha(geom)
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    exc = info.value
    assert exc.reason == "unqualified-geometry-components"
    assert [c["id"] for c in exc.components] == ["bridges"]
    assert "bridges (2)" in str(exc) and "'native'" in str(exc)
    assert _sha(geom) == before


def test_auto_refusal_falls_back_with_reason(geom, ras_702, fake_engine, monkeypatch, caplog):
    caplog.set_level("INFO", logger=pe.logger.name)
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "refuse")
    before = _sha(geom)
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native"
    assert sel.refusal_reason == "unqualified-geometry-components"
    assert sel.refused_components[0]["id"] == "bridges"
    assert sel.fallback_reason.startswith("refused (unqualified-geometry-components)")
    assert "native HEC-RAS (requested 'auto'" in caplog.text and "bridges (2)" in caplog.text
    assert _sha(geom) == before


def test_missing_engine_rust_raises_auto_falls_back(geom, ras_702, monkeypatch):
    _no_path_engine(monkeypatch)
    with pytest.raises(RustPreprocessNotFoundError):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust")
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto")
    assert sel.engine_used == "native" and sel.fallback_reason.startswith("engine unavailable")


def test_engine_crash_rust_raises_auto_falls_back(geom, ras_702, fake_engine, monkeypatch):
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "crash")
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="index out of bounds"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and sel.fallback_reason.startswith("engine failed")
    assert _sha(geom) == before


def test_auto_never_falls_back_onto_a_changed_geometry(geom, ras_702, fake_engine, monkeypatch):
    def broken(*args, **kwargs):
        with h5py.File(geom, "r+") as f:
            f.attrs["scribble"] = 1
        raise RustPreprocessError("writer failed half way")

    monkeypatch.setattr(rp, "compute_rust_experimental", broken)
    with pytest.raises(RustPreprocessError, match="partly written"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)


@pytest.mark.parametrize(
    "setup, reason",
    [
        (lambda g, r: setattr(r, "ras_version", "7.0.1") or setattr(r, "ras_exe_path", RAS_702.replace("7.0.2", "7.0.1")),
         "unsupported-hecras-version"),
        (lambda g, r: g.unlink(), "geometry-hdf-missing"),
        (lambda g, r: _label(g, "HEC-RAS 7.0.1 June 2026"), "unsupported-file-version"),
        (lambda g, r: _incomplete(g), "incomplete-geometry"),
    ],
    ids=["runtime-701", "no-hdf", "label-701", "incomplete"],
)
def test_preconditions_refuse_before_the_engine(geom, ras_702, fake_engine, monkeypatch, setup, reason):
    setup(geom, ras_702)
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "crash")  # the engine must not run
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == reason
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and sel.refusal_reason == reason


def test_stale_geometry_hdf_is_refused(geom, ras_702, fake_engine, monkeypatch):
    monkeypatch.setattr(RasCurrency, "is_geom_preprocessing_current",
                        staticmethod(lambda plan, ras_obj: (False, "geometry modified after preprocessing")))
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-hdf-stale"


def _label(g: Path, value: str) -> None:
    with h5py.File(g, "r+") as f:
        f.attrs["File Version"] = np.bytes_(value)


def _incomplete(g: Path) -> None:
    with h5py.File(g, "r+") as f:
        f["Geometry"].attrs["Complete Geometry"] = np.bytes_("False")


# ---------------------------------------------------------------------------
# GeomPreprocessor.run_geometry_preprocessor(engine=...)
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_project(geom, ras_702, monkeypatch):
    """A RasPrj stand-in for run_geometry_preprocessor's plan resolution."""
    ras_702.check_initialized = lambda: None
    G = GeomPreprocessor
    monkeypatch.setattr(G, "_resolve_plan_path", staticmethod(lambda plan, r: geom.parent / "Hook.p01"))
    monkeypatch.setattr(G, "_extract_plan_number", staticmethod(lambda path: "01"))
    monkeypatch.setattr(G, "_resolve_geometry_number", staticmethod(lambda path, plan, r: "01"))
    monkeypatch.setattr(G, "_resolve_flow_type", staticmethod(lambda plan, r: "Unsteady"))
    native_calls = []

    def native(plan_number, **kwargs):
        native_calls.append(plan_number)
        return GeometryPreprocessResult(success=True, plan_number="01", geometry_number="01",
                                        elapsed_seconds=1.5)

    monkeypatch.setattr(G, "_run_native_geometry_preprocessor", staticmethod(native))
    return ras_702, native_calls


def test_run_geometry_preprocessor_default_is_native(stub_project, geom):
    ras_obj, native_calls = stub_project
    before = _sha(geom)
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj)
    assert result.success and native_calls == ["01"]
    assert result.preprocess_engine == {"requested": "native", "engine_used": "native"}
    assert _sha(geom) == before


def test_run_geometry_preprocessor_rust(stub_project, geom, fake_engine):
    ras_obj, native_calls = stub_project
    before = _sha(geom)
    result = GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=ras_obj, engine="rust", rust_engine_path=fake_engine)
    assert result.success and not native_calls
    assert result.preprocess_engine["engine_used"] == "rust"
    assert result.executable_path == fake_engine.resolve()
    assert result.input_hdf_sha256_before == before and result.input_hdf_sha256_after == _sha(geom)
    assert "all" in result.command


def test_run_geometry_preprocessor_rust_refusal_raises(stub_project, fake_engine, monkeypatch):
    ras_obj, native_calls = stub_project
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "refuse")
    with pytest.raises(RustPreprocessRefusedError, match="bridges"):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                   rust_engine_path=fake_engine)
    assert not native_calls


def test_run_geometry_preprocessor_auto_falls_back(stub_project, fake_engine, monkeypatch):
    ras_obj, native_calls = stub_project
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "refuse")
    result = GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=ras_obj, engine="auto", rust_engine_path=fake_engine)
    assert result.success and native_calls == ["01"]
    record = result.preprocess_engine
    assert record["requested"] == "auto" and record["engine_used"] == "native"
    assert record["refused_components"][0]["id"] == "bridges" and record["fallback_reason"]


def test_run_geometry_preprocessor_rejects_unknown_engine(stub_project):
    with pytest.raises(ValueError):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=stub_project[0], engine="gpu")


# ---------------------------------------------------------------------------
# RasCmdr.compute_plan(preprocess_engine=...) argument validation
# ---------------------------------------------------------------------------


def test_compute_plan_rejects_unknown_engine():
    with pytest.raises(ValueError, match="preprocess_engine"):
        RasCmdr.compute_plan("01", preprocess_engine="gpu")


@pytest.mark.parametrize("engine", ["rust", "auto"])
def test_compute_plan_rejects_force_geompre_with_rust(engine):
    with pytest.raises(ValueError, match="force_geompre"):
        RasCmdr.compute_plan("01", force_geompre=True, preprocess_engine=engine)
