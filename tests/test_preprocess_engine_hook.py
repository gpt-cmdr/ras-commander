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
import pandas as pd
import pytest

from ras_commander import (
    GeomPreprocessor,
    RasCmdr,
    RustPreprocessError,
    RustPreprocessNotFoundError,
    RustPreprocessRefusedError,
)
from ras_commander.ComputeResults import GeometryPreprocessResult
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
            if os.environ.get("FAKE_RAS_PREPROCESS_PROBES"):
                with open(os.environ["FAKE_RAS_PREPROCESS_PROBES"], "a", encoding="utf-8") as log:
                    log.write("probe\n")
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
        if mode == "badjson":
            Path(report_path).write_text("{truncated", encoding="utf-8")
            return 0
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
    text = g.with_suffix("")
    text.write_text("Geom Title=Hook\n", encoding="utf-8")
    older = g.stat().st_mtime_ns - 60_000_000_000
    os.utime(text, ns=(older, older))
    return g


def _geom_df(folder: Path, name: str, numbers=("01",)) -> pd.DataFrame:
    """The geom_df rows the Rust route reconciles its write target with."""
    rows = []
    for num in numbers:
        text = Path(folder) / f"{name}.g{num}"
        rows.append({"geom_file": text.name, "geom_number": num, "full_path": str(text),
                     "hdf_path": str(text) + ".hdf"})
    return pd.DataFrame(rows)


@pytest.fixture
def ras_702(geom):
    return SimpleNamespace(ras_exe_path=RAS_702, ras_version="7.0.2",
                           project_folder=geom.parent, project_name="Hook",
                           geom_df=_geom_df(geom.parent, "Hook"))


@pytest.fixture
def fake_engine(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv(rp.ENGINE_ENV_VAR, raising=False)
    monkeypatch.delenv(rp.LEGACY_ENGINE_ENV_VAR, raising=False)
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "ok")
    return _write_fake_engine(tmp_path / "engine")


def _write_plans(folder: Path, name: str, plans: dict) -> None:
    """Write ``<name>.prj`` listing ``plans`` and each ``<name>.p##`` with its geometry.

    A plan mapped to ``None`` gets no ``Geom File=`` line; one mapped to ``...``
    is listed in the project but has no plan file.
    """
    prj = folder / f"{name}.prj"
    lines = [f"Proj Title={name}"] + [f"Plan File=p{p}" for p in plans]
    prj.write_bytes(("\r\n".join(lines) + "\r\n").encode())
    for plan, geometry in plans.items():
        plan_file = folder / f"{name}.p{plan}"
        if geometry is ...:
            plan_file.unlink(missing_ok=True)
            continue
        body = f"Plan Title=Plan {plan}\r\n" + (f"Geom File=g{geometry}\r\n" if geometry else "")
        if plan_file.exists():
            kept = [ln for ln in plan_file.read_bytes().split(b"\r\n") if ln and not ln.startswith(b"Geom File=")]
            body = (b"\r\n".join(kept) + b"\r\n").decode() + (f"Geom File=g{geometry}\r\n" if geometry else "")
        plan_file.write_bytes(body.encode())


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
    assert pe.verify_rust_tables_unchanged(sel, "Writing Geometry...\nFinished Unsteady Flow Simulation\n") and sel.tables_unchanged_by_run is True


def test_real_selector_probes_once_and_spends_one_budget(geom, ras_702, fake_engine, tmp_path, monkeypatch):
    """Review (CodeRabbit follow-up): no second 60 s probe; the engine run gets what is left."""
    probes = tmp_path / "probes.log"
    monkeypatch.setenv("FAKE_RAS_PREPROCESS_PROBES", str(probes))
    seen = []
    real_run = rp.run_engine

    def spy(engine, geom_hdf, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(engine, geom_hdf, **kwargs)

    monkeypatch.setattr(rp, "run_engine", spy)
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                                 timeout=120.0)
    assert sel.engine_used == "rust"
    assert probes.read_text(encoding="utf-8").count("probe") == 1
    assert len(seen) == 1 and 0 < seen[0] < 120.0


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


def test_stale_geometry_hdf_is_refused(geom, ras_702, fake_engine):
    newer = geom.stat().st_mtime_ns + 60_000_000_000
    os.utime(geom.with_suffix(""), ns=(newer, newer))
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-hdf-stale"


def test_freshness_is_checked_on_the_geometry_being_written(geom, ras_702, fake_engine, monkeypatch):
    """Review (CodeRabbit): plan_df currency must not stand in for the written geometry."""
    from ras_commander.RasCurrency import RasCurrency

    monkeypatch.setattr(RasCurrency, "is_geom_preprocessing_current",
                        staticmethod(lambda plan, ras_obj: (True, "plan_df geometry is current")))
    newer = geom.stat().st_mtime_ns + 60_000_000_000
    os.utime(geom.with_suffix(""), ns=(newer, newer))
    before = _sha(geom)
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-hdf-stale" and _sha(geom) == before
    geom.with_suffix("").unlink()
    with pytest.raises(RustPreprocessRefusedError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert info.value.reason == "geometry-text-missing"


def test_unreadable_compute_messages_do_not_confirm_rust_tables(geom, ras_702, fake_engine, caplog):
    """Review (Greptile P2): unknown messages must not pass the post-run check."""
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert pe.verify_rust_tables_unchanged(sel, None) is False
    assert sel.tables_unchanged_by_run is True and sel.hecras_geometry_preprocessor_ran is None
    assert "could not be read" in caplog.text


@pytest.mark.parametrize("failure", ["badjson", "bundle"])
def test_auto_falls_back_on_malformed_engine_output(geom, ras_702, fake_engine, monkeypatch, failure):
    """Review (Greptile P1): output errors are engine failures, so auto falls back."""
    if failure == "badjson":
        monkeypatch.setenv("FAKE_RAS_PREPROCESS_MODE", "badjson")
    else:
        def truncated(bundle):
            raise ValueError("cannot reshape array of size 3 into shape (4,)")
        monkeypatch.setattr(rp, "load_bundle", truncated)
    before = _sha(geom)
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and sel.fallback_reason.startswith("engine failed")
    assert _sha(geom) == before
    with pytest.raises(RustPreprocessError):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert _sha(geom) == before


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
    ras_702.prj_file = geom.parent / "Hook.prj"
    _write_plans(geom.parent, "Hook", {"01": "01", "02": "01", "03": "02"})
    inventories = []
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: inventories.append(plan_number)
        or SimpleNamespace(complete=True, matched=[])))
    ras_702.inventories = inventories
    G = GeomPreprocessor
    handoffs = []
    monkeypatch.setattr(G, "_wait_for_previous_native_exit", staticmethod(
        lambda prj, plan, tmp, *, paths_to_clear, timeout_seconds: handoffs.append(
            (Path(plan).name, Path(tmp).name, timeout_seconds))))
    monkeypatch.setattr(G, "_require_closed_geometry_hdf", staticmethod(lambda path: None))
    ras_702.handoffs = handoffs
    monkeypatch.setattr(G, "_resolve_plan_path", staticmethod(lambda plan, r: geom.parent / "Hook.p01"))
    monkeypatch.setattr(G, "_extract_plan_number", staticmethod(lambda path: "01"))
    monkeypatch.setattr(G, "_resolve_geometry_number", staticmethod(lambda path, plan, r: "01"))
    monkeypatch.setattr(G, "_resolve_flow_type", staticmethod(lambda plan, r: "Unsteady"))
    native_calls = []

    def native(plan_number, **kwargs):
        native_calls.append(plan_number)
        ras_702.native_kwargs = kwargs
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


def test_rust_route_waits_for_the_previous_native_writer(stub_project, fake_engine, monkeypatch):
    """Review (CodeRabbit): the Rust route runs the native handoff before touching the HDF."""
    ras_obj, native_calls = stub_project
    assert GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=ras_obj, engine="rust", rust_engine_path=fake_engine).success
    assert ras_obj.handoffs and ras_obj.handoffs[0][:2] == ("Hook.p01", "Hook.p01.tmp.hdf")
    # Plans 01 and 02 use g01; plan 03 (g02) is not checked.
    assert sorted(ras_obj.inventories) == ["01", "02"]

    def busy(*args, **kwargs):
        raise RuntimeError("GEOMETRY_PREPROCESS_HANDOFF_TIMEOUT: previous native processes still active: 42")

    monkeypatch.setattr(GeomPreprocessor, "_wait_for_previous_native_exit", staticmethod(busy))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran during a handoff"))
    result = GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=ras_obj, engine="rust", rust_engine_path=fake_engine)
    assert not result.success and result.timed_out and "HANDOFF_TIMEOUT" in result.error
    assert not native_calls


def test_rust_route_refuses_while_another_plan_runs_the_geometry(stub_project, fake_engine, geom,
                                                                monkeypatch):
    """Review (CodeRabbit): another plan of the same geometry must not be running."""
    ras_obj, native_calls = stub_project
    before = _sha(geom)
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: SimpleNamespace(
            complete=True, matched=[SimpleNamespace(pid=7)] if plan_number == "02" else [])))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran on a geometry in use"))
    result = GeomPreprocessor.run_geometry_preprocessor(
        "01", ras_object=ras_obj, engine="rust", rust_engine_path=fake_engine)
    assert not result.success and "plan 02" in result.error and "g01" in result.error
    assert _sha(geom) == before and not native_calls


def test_one_budget_covers_rust_and_native_fallback(stub_project, monkeypatch):
    """Review (CodeRabbit): the fallback gets only what the Rust attempt left of max_wait."""
    import time as _time

    ras_obj, native_calls = stub_project
    seen = {}

    def slow_refusal(plan, geom_number, geom_hdf, r, *, engine, rust_engine_path, timeout):
        seen["timeout"] = timeout
        _time.sleep(0.4)
        return pe.PreprocessEngineSelection(requested=engine, engine_used="native",
                                            fallback_reason="refused (test)")

    monkeypatch.setattr(pe, "select_and_run_rust", slow_refusal)
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto", max_wait=10)
    assert native_calls == ["01"]
    assert seen["timeout"] <= 10 and ras_obj.native_kwargs["max_wait"] <= 10 - 0.4
    assert result.elapsed_seconds >= 0.4
    bad = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto", max_wait=0)
    assert not bad.success and "INVALID_TIMEOUT" in bad.error and native_calls == ["01"]


def test_completion_contract_is_never_reported_as_checked_by_rust(stub_project, fake_engine, geom):
    """Review (CodeRabbit): require_complete_products is a native check."""
    ras_obj, native_calls = stub_project
    before = _sha(geom)
    with pytest.raises(ValueError, match="require_complete_products"):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                   rust_engine_path=fake_engine,
                                                   require_complete_products=True)
    assert _sha(geom) == before and not native_calls
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto",
                                                        rust_engine_path=fake_engine,
                                                        require_complete_products=True)
    assert native_calls == ["01"] and ras_obj.native_kwargs["require_complete_products"] is True
    assert result.preprocess_engine["engine_used"] == "native"
    assert "require_complete_products" in result.preprocess_engine["fallback_reason"]
    assert _sha(geom) == before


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


# ---------------------------------------------------------------------------
# RasCmdr.compute_plan(preprocess_engine=...) run path (launcher doubles)
# ---------------------------------------------------------------------------


@pytest.fixture
def simulated_tcu(monkeypatch):
    """Launcher doubles, not installed engines: never read or change HKCU."""
    from ras_commander.RasTcu import RasTcu, TcuStatus

    monkeypatch.setattr(RasTcu, "status", staticmethod(
        lambda **kwargs: TcuStatus(True, "test", None, None, "simulated-accepted")))


def _rust_selection(geom_hdf: Path) -> "pe.PreprocessEngineSelection":
    with h5py.File(geom_hdf, "w") as f:
        f["Geometry/Table"] = np.arange(4, dtype=np.float32)
    sel = pe.PreprocessEngineSelection(requested="rust", engine_used="rust", geometry_number="01",
                                       geometry_hdf=str(geom_hdf))
    sel.rust_written_datasets = ["Geometry/Table"]
    sel.rust_written_hashes = pe._hash_datasets(geom_hdf, sel.rust_written_datasets)
    return sel


def test_compute_plan_checks_running_processes_before_the_rust_write(monkeypatch, tmp_path, simulated_tcu):
    """Review (Greptile P1): a live run of the plan stops the call before any geometry access."""
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    order = []
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: order.append("inventory")
        or SimpleNamespace(complete=True, matched=[SimpleNamespace(pid=99)])))
    monkeypatch.setattr(pe, "select_and_run_rust",
                        lambda *a, **k: order.append("rust") or pytest.fail("Rust wrote during a live run"))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    assert not result.success and order == ["inventory"] and not calls["ran"]
    details = result.execution_details
    assert details["failure_stage"] == "rust_preprocess" and "already active" in details["failure_detail"]


def test_compute_plan_runs_on_rust_tables_with_reuse_flags(monkeypatch, tmp_path, simulated_tcu):
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    plan = tmp_path / "TestProject.p01"
    original = b"Plan Title=Plan 01\r\nGeom File=g01\r\nRun HTab= 1 \r\nUNET Use Existing IB Tables= 0 \r\n"
    plan.write_bytes(original)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    assert result.success, result.execution_details
    import re

    at_launch = calls["plan_at_launch"].decode()
    assert re.search(r"^Run HTab=\s*0\s*$", at_launch, re.M), at_launch
    assert re.search(r"^UNET Use Existing IB Tables=\s*-1\s*$", at_launch, re.M), at_launch
    record = result.execution_details["preprocess_engine"]
    assert record["engine_used"] == "rust" and record["tables_unchanged_by_run"] is True
    assert record["hecras_geometry_preprocessor_ran"] is False
    assert plan.read_bytes() == original


def test_compute_plan_fails_when_messages_cannot_confirm_rust_tables(monkeypatch, tmp_path, simulated_tcu):
    from ras_commander.hdf import HdfResultsPlan
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    sel = _rust_selection(tmp_path / "TestProject.g01.hdf")
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: sel)
    monkeypatch.setattr(RasCmdr, "_fresh_compute_messages", staticmethod(lambda *a, **k: ""))
    # Messages from an earlier run in the plan HDF are not evidence for this run.
    monkeypatch.setattr(HdfResultsPlan, "get_compute_messages",
                        staticmethod(lambda *a, **k: "Finished Unsteady Flow Simulation"))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert calls["ran"] and not result.success
    assert details["failure_stage"] == "rust_preprocess_tables_recomputed"
    assert "could not be read" in details["failure_detail"]


@pytest.mark.parametrize("case", ["other-plan-running", "other-plan-unverified", "relinked-plan",
                                  "unknown-geometry", "unreadable-plan"])
def test_compute_plan_refuses_a_geometry_another_plan_may_be_solving(monkeypatch, tmp_path, simulated_tcu,
                                                                      case):
    """Review (CodeRabbit): every plan that uses the geometry must be proved idle."""
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    second = {"unknown-geometry": None, "unreadable-plan": ...}.get(case, "01")
    _write_plans(tmp_path, "TestProject", {"01": "01", "02": second})
    # plan_df is stale on purpose: it says p02 uses g02. The check reads the files.
    ras_obj.plan_df = pd.DataFrame({"plan_number": ["01", "02"], "geometry_number": ["01", "02"]})

    def inventory(plan_number, *, ras_object):
        if plan_number == "02" and case in ("other-plan-running", "relinked-plan"):
            return SimpleNamespace(complete=True, matched=[SimpleNamespace(pid=7)])
        if plan_number == "02" and case == "other-plan-unverified":
            return SimpleNamespace(complete=False, matched=[])
        return SimpleNamespace(complete=True, matched=[])

    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(inventory))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran on a geometry in use"))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  preprocess_engine="rust")
    details = result.execution_details
    assert not result.success and not calls["ran"]
    assert details["failure_stage"] == "rust_preprocess"
    assert details["failure_type"] == "GeometryInUseError"
    expected = {"other-plan-running": "plan 02", "other-plan-unverified": "incomplete",
                "relinked-plan": "plan 02", "unknown-geometry": "names no geometry",
                "unreadable-plan": "cannot read TestProject.p02"}[case]
    assert expected in details["failure_detail"]


@pytest.mark.parametrize("kwargs", [{"preprocess_engine": "rust"}, {"preprocess_engine": "auto"},
                                    {"rust_engine_path": "ras-preprocess.exe"}])
def test_rust_unsteady_engine_rejects_rust_preprocessing(kwargs):
    """engine="rust" (fast-unsteady) runs native preprocessing; the combination is refused."""
    with pytest.raises(ValueError, match="does not accept"):
        RasCmdr.compute_plan("01", engine="rust", **kwargs)


def test_compute_plan_checks_ownership_before_clearing_the_geometry_cache(monkeypatch, tmp_path, simulated_tcu):
    """Review (CodeRabbit): clear_geompre must not delete a .c## another run of the geometry uses."""
    from ras_commander.geom import GeomPreprocessor
    from test_rascmdr_compute_plan_control_flow import _make_skip_scenario

    ras_obj, calls = _make_skip_scenario(monkeypatch, tmp_path)
    _write_plans(tmp_path, "TestProject", {"01": "01", "02": "01"})
    monkeypatch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda plan_number, *, ras_object: SimpleNamespace(
            complete=True, matched=[SimpleNamespace(pid=7)] if plan_number == "02" else [])))
    result = RasCmdr.compute_plan("01", ras_object=ras_obj, force_rerun=True, dialog_watchdog=False,
                                  clear_geompre=True, preprocess_engine="rust")
    assert not result.success and not calls["cleared_geompre"] and not calls["ran"]
    assert result.execution_details["failure_type"] == "GeometryInUseError"


def test_backup_is_kept_until_the_baseline_is_recorded(geom, ras_702, fake_engine, monkeypatch):
    """Review (CodeRabbit): a failed baseline read restores from the backup, never after deleting it."""
    before = _sha(geom)

    def unreadable(path, names):
        raise OSError("cannot reopen the geometry HDF")

    monkeypatch.setattr(pe, "_hash_datasets", unreadable)
    with pytest.raises(RustPreprocessError, match="restored from its backup"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    assert sel.engine_used == "native" and "could not be read back" in sel.fallback_reason
    assert _sha(geom) == before


def test_tables_only_rust_route_refuses_geometry_only_false(stub_project, fake_engine, geom):
    """Review (CodeRabbit): geometry_only=False asks for a native plan run."""
    ras_obj, native_calls = stub_project
    before = _sha(geom)
    with pytest.raises(ValueError, match="geometry_only=False"):
        GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                   rust_engine_path=fake_engine, geometry_only=False)
    assert _sha(geom) == before and not native_calls
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="auto",
                                                        rust_engine_path=fake_engine, geometry_only=False)
    assert native_calls == ["01"] and ras_obj.native_kwargs["geometry_only"] is False
    assert "geometry_only=False" in result.preprocess_engine["fallback_reason"]


def test_rust_route_recovers_deferred_plan_settings(stub_project, fake_engine, geom):
    """Review (CodeRabbit): a verified deferred plan backup is restored on the Rust route too."""
    import hashlib as _hashlib
    import json as _json

    ras_obj, _ = stub_project
    plan_file = geom.parent / "Hook.p01"
    original = plan_file.read_bytes()
    modified = original + b"Run UNet=0\r\n"
    plan_file.write_bytes(modified)
    backup, manifest = GeomPreprocessor._plan_backup_paths(plan_file)
    backup.write_bytes(original)
    manifest.write_text(_json.dumps({
        "plan": plan_file.name,
        "original_sha256": _hashlib.sha256(original).hexdigest(),
        "modified_sha256": _hashlib.sha256(modified).hexdigest(),
    }), encoding="utf-8")
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine)
    assert result.success and result.preprocess_engine["engine_used"] == "rust"
    assert plan_file.read_bytes() == original
    assert not backup.exists() and not manifest.exists()



def _break_baseline_and_restore(monkeypatch, geom, failure):
    """Make the post-write baseline unreadable and the restore fail as ``failure``."""
    real_copy2 = rp.shutil.copy2

    def copy2(src, dst, *args, **kwargs):
        restoring = str(src).endswith(".pre-rust.bak") and Path(dst) == geom
        if restoring and failure == "disk":
            raise OSError(28, "No space left on device")
        out = real_copy2(src, dst, *args, **kwargs)
        if restoring and failure == "mismatch":
            with open(dst, "ab") as stream:  # the restored copy is not the original
                stream.write(b"garbage")
        return out

    def unreadable(path, names):
        raise OSError("cannot reopen the geometry HDF")

    monkeypatch.setattr(rp.shutil, "copy2", copy2)
    monkeypatch.setattr(pe, "_hash_datasets", unreadable)


@pytest.mark.parametrize("failure", ["mismatch", "disk"])
def test_failed_restore_keeps_the_backup_and_names_it(geom, ras_702, fake_engine, monkeypatch, failure):
    """Review (CodeRabbit): the backup survives a restore that fails or does not match."""
    _break_baseline_and_restore(monkeypatch, geom, failure)
    with pytest.raises(RustPreprocessError) as info:
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine)
    backups = list(geom.parent.glob("*.pre-rust.bak"))
    assert len(backups) == 1 and str(backups[0]) in str(info.value)
    assert "the backup is kept" in str(info.value)
    expected = "does not match the original" if failure == "mismatch" else "No space left on device"
    assert expected in str(info.value)



# --- Round 5 (CodeRabbit) -----------------------------------------------------------


def test_budget_is_checked_before_the_backup_is_discarded(geom, ras_702, fake_engine, monkeypatch):
    """Review (CodeRabbit): a baseline read that overruns the budget restores the geometry."""
    import time as _time

    class Clock:
        now = 0.0

        def perf_counter(self):
            return self.now

        def __getattr__(self, name):
            return getattr(_time, name)

    clock = Clock()
    monkeypatch.setattr(pe, "time", clock)
    real = pe._hash_group_attributes

    def slow(path, names):
        clock.now = 1000.0  # the baseline reads ran past the budget
        return real(path, names)

    monkeypatch.setattr(pe, "_hash_group_attributes", slow)
    before = _sha(geom)
    with pytest.raises(RustPreprocessError, match="ran out while verifying"):
        pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine,
                               timeout=60.0)
    assert _sha(geom) == before and not list(geom.parent.glob("*.pre-rust.bak"))
    clock.now = 0.0
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="auto", rust_engine_path=fake_engine,
                                 timeout=60.0)
    assert sel.engine_used == "native" and "ran out while verifying" in sel.fallback_reason
    assert _sha(geom) == before


def test_blank_compute_messages_are_not_evidence(geom, ras_702, fake_engine):
    """Review (CodeRabbit): whitespace-only messages count as unavailable."""
    sel = pe.select_and_run_rust("01", "01", geom, ras_702, engine="rust", rust_engine_path=fake_engine)
    assert pe.geometric_preprocessor_ran(" \r\n") is None
    assert pe.verify_rust_tables_unchanged(sel, " \r\n") is False
    assert sel.hecras_geometry_preprocessor_ran is None


def test_rust_route_gets_no_time_after_max_wait(stub_project, fake_engine, monkeypatch):
    """Review (CodeRabbit): no minimum timeout is granted once max_wait is used up."""
    import time as _time

    ras_obj, native_calls = stub_project
    monkeypatch.setattr(GeomPreprocessor, "_wait_for_previous_native_exit", staticmethod(
        lambda *a, **k: _time.sleep(0.3)))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("ran after max_wait"))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine, max_wait=0.2)
    assert not result.success and result.timed_out and "max_wait was used up" in result.error
    assert not native_calls


def test_deferred_plan_recovery_filesystem_error_is_a_failed_result(stub_project, fake_engine, monkeypatch):
    """Review (CodeRabbit): an unreadable plan during recovery fails the call, it does not raise."""
    ras_obj, _ = stub_project

    def unreadable(plan_path):
        raise PermissionError("plan file is locked")

    monkeypatch.setattr(GeomPreprocessor, "_adopt_deferred_plan_backup", staticmethod(unreadable))
    monkeypatch.setattr(pe, "select_and_run_rust", lambda *a, **k: pytest.fail("Rust ran"))
    result = GeomPreprocessor.run_geometry_preprocessor("01", ras_object=ras_obj, engine="rust",
                                                        rust_engine_path=fake_engine)
    assert not result.success and "plan file is locked" in result.error
