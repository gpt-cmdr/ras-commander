"""Tests for area-weighted PCA/EOF analytics (RasPca, RasEnsembleFields).

The decomposition tests are pure NumPy. ``scikit-learn`` parity tests are
skipped when it is not installed (it is never a ras-commander dependency).
Collector tests use small HDF5 files written with h5py that carry the same
``Geometry/2D Flow Areas`` layout HEC-RAS stores, plus the ``RasMonteCarlo``
full-domain extractor replaced by an in-memory one; no HEC-RAS is invoked.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

import ras_commander
from ras_commander import EnsembleFieldMatrix, PcaResult, RasEnsembleFields, RasPca
from ras_commander.RasMonteCarlo import RasMonteCarlo


def _wnorm(X, areas):
    return RasPca.weighted_norm(X, areas)


def _field(n_samples=12, n_cells=40, seed=3):
    rng = np.random.default_rng(seed)
    areas = rng.uniform(1.0, 500.0, n_cells)
    return rng.normal(size=(n_samples, n_cells)) + 100.0, areas


# --------------------------------------------------------------------------
# Decomposition properties
# --------------------------------------------------------------------------

def test_full_rank_reconstruction_is_exact_in_weighted_norm():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas)
    X_hat = RasPca.reconstruct(res)
    assert res.n_components == min(X.shape)
    assert np.all(_wnorm(X - X_hat, areas) <= 1e-9 * _wnorm(X, areas))
    np.testing.assert_allclose(X_hat, X, atol=1e-8)


def test_area_weighted_eof_orthonormality():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas)
    E = res.components
    gram = E @ np.diag(res.weights) @ E.T
    np.testing.assert_allclose(gram, np.eye(E.shape[0]), atol=1e-10)


def test_scores_orthogonal_and_variance_ratios_sum_to_one():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas)
    gram = res.scores.T @ res.scores
    np.testing.assert_allclose(gram, np.diag(res.singular_values ** 2), atol=1e-8)
    assert res.explained_variance_ratio.sum() == pytest.approx(1.0)
    assert np.all(np.diff(res.explained_variance_ratio) <= 1e-12)


def test_truncated_reconstruction_error_matches_discarded_variance():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas)
    k = 3
    err = _wnorm(X - res.reconstruct(k), areas)
    expected = np.sqrt(np.sum(res.singular_values[k:] ** 2))
    assert np.sqrt(np.sum(err ** 2)) == pytest.approx(expected, rel=1e-9)


def test_project_reproduces_fitted_scores_and_handles_new_snapshots():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas)
    np.testing.assert_allclose(RasPca.project(res, X), res.scores, atol=1e-8)
    np.testing.assert_allclose(
        RasPca.project(res, X, n_components=2), res.scores[:, :2], atol=1e-8
    )
    # a snapshot made of the mean projects to zero scores
    mean_row = np.asarray(res.mean)[None, :]
    np.testing.assert_allclose(RasPca.project(res, mean_row), 0.0, atol=1e-9)


def test_recovers_analytic_rank_two_field():
    rng = np.random.default_rng(0)
    n_cells = 30
    areas = rng.uniform(5.0, 50.0, n_cells)
    # area-orthonormal modes built by hand
    raw = rng.normal(size=(2, n_cells))
    q, _ = np.linalg.qr((raw * np.sqrt(areas)).T)  # columns orthonormal in W^{1/2} space
    modes = (q.T) / np.sqrt(areas)
    amp = np.array([5.0, 2.0])
    coef = rng.normal(size=(40, 2))
    coef -= coef.mean(axis=0)
    coef, _ = np.linalg.qr(coef)  # orthonormal, still zero-mean (spans centered space)
    X = 10.0 + (coef * amp) @ modes
    res = RasPca.fit(X, cell_areas=areas)
    np.testing.assert_allclose(res.singular_values[:2], amp, rtol=1e-9)
    assert res.explained_variance_ratio[:2].sum() == pytest.approx(1.0)
    for i in range(2):
        proj = res.components[i] @ np.diag(areas) @ modes.T
        assert np.linalg.norm(proj) == pytest.approx(1.0, abs=1e-9)


def test_mesh_cell_splitting_invariance_weighted_but_not_unweighted():
    rng = np.random.default_rng(11)
    n_samples = 9
    # cells 0..3: 100-ft cells (10_000 ft^2); cell 4: a 400-ft cell (160_000 ft^2)
    base_areas = np.array([10_000.0, 10_000.0, 10_000.0, 10_000.0, 160_000.0])
    base = rng.normal(size=(n_samples, 5))
    # split the 400-ft cell into four identical 200-ft subcells (40_000 ft^2 each)
    split = np.hstack([base[:, :4], np.repeat(base[:, [4]], 4, axis=1)])
    split_areas = np.concatenate([base_areas[:4], np.full(4, 40_000.0)])
    assert split_areas.sum() == base_areas.sum()

    a = RasPca.fit(base, cell_areas=base_areas)
    b = RasPca.fit(split, cell_areas=split_areas)
    k = a.n_components  # 5; the split mesh has more cells, hence extra null modes
    assert b.n_components > k
    np.testing.assert_allclose(a.explained_variance_ratio, b.explained_variance_ratio[:k], atol=1e-12)
    np.testing.assert_allclose(b.explained_variance_ratio[k:], 0.0, atol=1e-12)
    np.testing.assert_allclose(a.singular_values, b.singular_values[:k], rtol=1e-12)
    # PC scores agree up to the sign of each mode
    np.testing.assert_allclose(np.abs(a.scores), np.abs(b.scores[:, :k]), atol=1e-9)

    ua = RasPca.fit(base)
    ub = RasPca.fit(split)
    assert not np.allclose(ua.explained_variance_ratio, ub.explained_variance_ratio[:k], atol=1e-3)


def test_unweighted_mode_has_unit_weights_and_identity_gram():
    X, _ = _field()
    res = RasPca.fit(X)
    assert not res.weighted
    assert np.all(res.weights == 1.0)
    np.testing.assert_allclose(res.components @ res.components.T, np.eye(res.n_components), atol=1e-10)


def test_center_false_keeps_mean_in_first_mode():
    X, areas = _field()
    res = RasPca.fit(X, cell_areas=areas, center=False)
    assert np.all(res.mean == 0.0)
    np.testing.assert_allclose(res.reconstruct(), X, atol=1e-8)


# --------------------------------------------------------------------------
# Dry, constant, NaN cells; input validation
# --------------------------------------------------------------------------

def test_constant_dry_cells_are_reported_and_harmless():
    X, areas = _field(n_cells=10)
    X[:, 2] = 55.0
    X[:, 7] = 0.0
    res = RasPca.fit(X, cell_areas=areas)
    assert res.constant_cell_mask.tolist() == [i in (2, 7) for i in range(10)]
    np.testing.assert_allclose(res.reconstruct(), X, atol=1e-8)
    # constant cells carry no loading in any mode that has variance
    live = res.singular_values > 1e-8 * res.singular_values[0]
    assert live.sum() == 8  # 10 cells - 2 constant; fewer than n_samples - 1
    assert np.all(np.abs(res.components[live][:, [2, 7]]) < 1e-12)


def test_nan_raises_by_default():
    X, areas = _field()
    X[3, 5] = np.nan
    with pytest.raises(ValueError, match="nan_policy='drop'"):
        RasPca.fit(X, cell_areas=areas)


def test_nan_drop_excludes_cells_and_reconstruct_returns_nan_there():
    X, areas = _field(n_cells=12)
    X[3, 5] = np.nan
    X[:, 9] = np.nan
    res = RasPca.fit(X, cell_areas=areas, nan_policy="drop")
    assert res.cell_mask.sum() == 10 and not res.cell_mask[5] and not res.cell_mask[9]
    X_hat = res.reconstruct()
    assert X_hat.shape == X.shape
    assert np.isnan(X_hat[:, [5, 9]]).all()
    keep = res.cell_mask
    np.testing.assert_allclose(X_hat[:, keep], X[:, keep], atol=1e-8)
    full_modes = res.expand_components()
    assert np.isnan(full_modes[:, ~keep]).all()
    # decomposition equals fitting the clean sub-matrix directly
    ref = RasPca.fit(X[:, keep], cell_areas=areas[keep])
    np.testing.assert_allclose(res.explained_variance_ratio, ref.explained_variance_ratio)
    # new snapshots may be NaN in dropped cells but not elsewhere
    new = X.copy()
    new[:, ~keep] = np.nan
    np.testing.assert_allclose(res.project(new), res.scores, atol=1e-8)
    new[0, 0] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        res.project(new)


def test_all_cells_nan_and_no_variance_are_rejected():
    X = np.full((4, 3), np.nan)
    with pytest.raises(ValueError, match="No cells"):
        RasPca.fit(X, nan_policy="drop")
    with pytest.raises(ValueError, match="no variance"):
        RasPca.fit(np.ones((4, 3)))


@pytest.mark.parametrize("value", [0.1, 0.7, 1.0 / 3.0, 123.456])
def test_decimal_valued_constant_field_has_no_variance(value):
    # mean(0.1, 0.1, 0.1) != 0.1 in floating point; the spurious anomaly must not count.
    with pytest.raises(ValueError, match="no variance"):
        RasPca.fit(np.full((3, 5), value))
    with pytest.raises(ValueError, match="no variance"):
        RasPca.fit(np.full((7, 4), value), cell_areas=np.array([1.0, 2.0, 3.0, 4.0]))


def test_decimal_constant_cells_are_ignored_beside_live_cells():
    X, areas = _field(n_samples=6, n_cells=5)
    X[:, 2] = 0.1
    res = RasPca.fit(X, cell_areas=areas)
    assert res.constant_cell_mask.tolist() == [False, False, True, False, False]
    np.testing.assert_allclose(res.components[:, 2][res.singular_values > 1e-9], 0.0, atol=1e-12)
    assert np.isclose(res.explained_variance_ratio.sum(), 1.0)


@pytest.mark.parametrize("bad", [0.0, -1.0, np.nan, np.inf])
def test_non_positive_or_non_finite_area_is_rejected(bad):
    X, areas = _field(n_cells=8)
    areas[4] = bad
    with pytest.raises(ValueError, match="strictly positive"):
        RasPca.fit(X, cell_areas=areas)


def test_shape_and_option_validation():
    X, areas = _field(n_cells=8)
    with pytest.raises(ValueError, match="shape"):
        RasPca.fit(X, cell_areas=areas[:-1])
    with pytest.raises(ValueError, match="2-D"):
        RasPca.fit(X[0])
    with pytest.raises(ValueError, match="nan_policy"):
        RasPca.fit(X, nan_policy="fill")
    with pytest.raises(ValueError, match="n_components"):
        RasPca.fit(X, n_components=99)
    res = RasPca.fit(X, cell_areas=areas)
    with pytest.raises(ValueError, match="n_components"):
        res.reconstruct(0)
    with pytest.raises(ValueError, match="columns"):
        res.project(X[:, :-1])


# --------------------------------------------------------------------------
# Optional scikit-learn cross-check
# --------------------------------------------------------------------------

def test_matches_sklearn_pca_unweighted_and_weighted():
    decomposition = pytest.importorskip("sklearn.decomposition")
    X, areas = _field(n_samples=15, n_cells=25)
    res = RasPca.fit(X)
    sk = decomposition.PCA(n_components=min(X.shape) - 1, svd_solver="full").fit(X)
    k = sk.n_components_
    np.testing.assert_allclose(res.explained_variance_ratio[:k], sk.explained_variance_ratio_, atol=1e-10)
    np.testing.assert_allclose(np.abs(res.components[:k]), np.abs(sk.components_), atol=1e-8)

    # weighted: PCA of X * sqrt(w) is the same problem in the W^{1/2} basis
    wres = RasPca.fit(X, cell_areas=areas)
    skw = decomposition.PCA(n_components=k, svd_solver="full").fit(X * np.sqrt(areas))
    np.testing.assert_allclose(wres.explained_variance_ratio[:k], skw.explained_variance_ratio_, atol=1e-10)
    np.testing.assert_allclose(
        np.abs(wres.components[:k] * np.sqrt(areas)), np.abs(skw.components_), atol=1e-8
    )


# --------------------------------------------------------------------------
# Dependency / export contracts
# --------------------------------------------------------------------------

def test_public_exports_resolve_and_are_in_all():
    for name in ("RasPca", "PcaResult", "RasEnsembleFields", "EnsembleFieldMatrix"):
        assert name in ras_commander.__all__
        assert getattr(ras_commander, name) is not None
    assert ras_commander.RasPca is RasPca
    assert isinstance(RasPca.fit(_field()[0]), PcaResult)
    assert EnsembleFieldMatrix is ras_commander.EnsembleFieldMatrix


def test_api_surface_inventory_still_importable_and_covers_exports():
    from ras_commander import api_surface

    assert api_surface.API_SURFACE_VERSION == 1
    # new classes are exported from the root package, which the surface enumerates
    # from __all__ (no PUBLIC_MODULES change needed); HdfMesh stays in ras_commander.hdf
    assert "ras_commander.hdf" in api_surface.PUBLIC_MODULES
    from ras_commander.hdf import HdfMesh

    assert callable(HdfMesh.get_mesh_cell_areas)


def test_no_new_core_dependency_on_scikit_learn():
    root = Path(ras_commander.__file__).parent
    for name in ("RasPca.py", "RasEnsembleFields.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from)\s+(sklearn|scipy)", text, re.M), name
    repo_root = str(root.parent)
    code = (
        f"import sys; sys.path.insert(0, {repo_root!r}); import ras_commander;"
        "from ras_commander import RasPca, RasEnsembleFields;"
        "assert 'sklearn' not in sys.modules"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


# --------------------------------------------------------------------------
# HdfMesh.get_mesh_cell_areas and the ensemble collector
# --------------------------------------------------------------------------

def _write_geometry(path: Path, meshes: dict, ghosts: int = 2) -> None:
    """Write a minimal HEC-RAS-like 2D geometry group (areas include ghost cells)."""
    attr_dtype = np.dtype([("Name", "S16"), ("Cell Count", "<i4")])
    with h5py.File(path, "w") as f:
        g = f.create_group("Geometry/2D Flow Areas")
        g.create_dataset(
            "Attributes",
            data=np.array([(n.encode(), len(a)) for n, a in meshes.items()], dtype=attr_dtype),
        )
        for name, areas in meshes.items():
            sub = g.create_group(name)
            padded = np.concatenate([areas, np.zeros(ghosts)])
            sub.create_dataset("Cells Surface Area", data=padded.astype("<f4"))


def test_get_mesh_cell_areas_excludes_ghosts_by_default(tmp_path):
    from ras_commander.hdf import HdfMesh

    path = tmp_path / "geom.g01.hdf"
    _write_geometry(path, {"Area A": np.array([4.0, 4.0, 16.0]), "Area B": np.array([1.0, 2.0])})
    df = HdfMesh.get_mesh_cell_areas(path)
    assert list(df.columns) == ["mesh_name", "cell_id", "cell_area"]
    assert df["mesh_name"].tolist() == ["Area A"] * 3 + ["Area B"] * 2
    assert df["cell_id"].tolist() == [0, 1, 2, 0, 1]
    assert df["cell_area"].tolist() == [4.0, 4.0, 16.0, 1.0, 2.0]
    assert len(HdfMesh.get_mesh_cell_areas(path, include_ghost_cells=True)) == 9


@pytest.fixture()
def synthetic_ensemble(tmp_path, monkeypatch):
    areas = np.array([4.0, 4.0, 16.0, 9.0])
    rng = np.random.default_rng(5)
    values = {}
    rows = []
    for i in range(1, 9):
        hdf = tmp_path / f"s.p{i:02d}.hdf"
        _write_geometry(hdf, {"Area A": areas})
        values[str(hdf)] = 100.0 + rng.normal(size=4)
        rows.append({"sample_id": i, "status": "completed", "hdf_path": str(hdf)})
    meta = pd.DataFrame({"mesh_name": ["Area A"] * 4, "cell_id": [0, 1, 2, 3]})

    def fake_extract(hdf_path, variable, ras_object=None):
        return meta.copy(), values[str(hdf_path)].copy()

    monkeypatch.setattr(RasMonteCarlo, "_extract_full_domain_values", staticmethod(fake_extract))
    return {"results_df": pd.DataFrame(rows)}, areas, values


def test_collect_matrix_aligns_samples_cells_and_areas(synthetic_ensemble):
    ensemble, areas, values = synthetic_ensemble
    field = RasEnsembleFields.collect_matrix(ensemble)
    assert isinstance(field, EnsembleFieldMatrix)
    assert field.X.shape == (8, 4)
    assert field.sample_ids == list(range(1, 9))
    np.testing.assert_array_equal(field.cell_areas, areas)
    assert field.cells["cell_id"].tolist() == [0, 1, 2, 3]
    assert field.status_accounting["n_samples_used"] == 8

    res = RasPca.fit(field.X, cell_areas=field.cell_areas)
    np.testing.assert_allclose(res.reconstruct(), field.X, atol=1e-8)


def test_collect_matrix_mesh_filter_and_unknown_mesh(synthetic_ensemble):
    ensemble, _, _ = synthetic_ensemble
    assert RasEnsembleFields.collect_matrix(ensemble, mesh_name="Area A").X.shape == (8, 4)
    with pytest.raises(ValueError, match="not found"):
        RasEnsembleFields.collect_matrix(ensemble, mesh_name="Nope")


def test_collect_matrix_keeps_nan_cells_for_explicit_policy(synthetic_ensemble, monkeypatch):
    ensemble, _, values = synthetic_ensemble
    first = ensemble["results_df"]["hdf_path"].iloc[0]
    values[first][1] = np.nan
    field = RasEnsembleFields.collect_matrix(ensemble)
    assert np.isnan(field.X[0, 1])
    with pytest.raises(ValueError):
        RasPca.fit(field.X, cell_areas=field.cell_areas)
    res = RasPca.fit(field.X, cell_areas=field.cell_areas, nan_policy="drop")
    assert res.cell_mask.tolist() == [True, False, True, True]


def test_collect_matrix_refuses_thinned_ensemble(synthetic_ensemble):
    ensemble, _, _ = synthetic_ensemble
    df = ensemble["results_df"].copy()
    df.loc[df.index[:4], "status"] = "failed"
    with pytest.raises(ValueError, match="Refusing"):
        RasEnsembleFields.collect_matrix({"results_df": df})
    field = RasEnsembleFields.collect_matrix({"results_df": df}, allow_low_valid_fraction=True)
    assert field.X.shape[0] == 4


def test_collect_matrix_rejects_misaligned_areas(tmp_path, synthetic_ensemble):
    ensemble, _, _ = synthetic_ensemble
    for hdf in ensemble["results_df"]["hdf_path"]:
        _write_geometry(Path(hdf), {"Area A": np.array([4.0, 4.0, 16.0])})  # one cell short
    with pytest.raises(ValueError, match="no matching stored cell area"):
        RasEnsembleFields.collect_matrix(ensemble)


def test_collect_matrix_without_sample_id_column(synthetic_ensemble):
    """results_df tables lacking sample_id are numbered by row (1-based)."""
    ensemble, areas, _ = synthetic_ensemble
    df = ensemble["results_df"].drop(columns=["sample_id"])
    field = RasEnsembleFields.collect_matrix({"results_df": df})
    assert field.sample_ids == list(range(1, 9))
    np.testing.assert_array_equal(field.cell_areas, areas)


def test_collect_matrix_reads_areas_from_first_used_sample(synthetic_ensemble):
    ensemble, areas, _ = synthetic_ensemble
    df = ensemble["results_df"].copy()
    df.loc[df.index[0], "status"] = "failed"  # first row is not used
    # Only the first *used* sample's HDF is trusted for areas; break the unused one.
    _write_geometry(Path(df["hdf_path"].iloc[0]), {"Area A": np.array([1.0])})
    field = RasEnsembleFields.collect_matrix({"results_df": df}, min_valid_fraction=0.5)
    np.testing.assert_array_equal(field.cell_areas, areas)


# --------------------------------------------------------------------------
# Engine routing contract for the new HdfMesh.get_mesh_cell_areas
# --------------------------------------------------------------------------

@pytest.fixture()
def _native_module():
    return pytest.importorskip("ras_commander_fast_hdf")


def _install_broken_session(monkeypatch):
    import contextlib

    from ras_commander import fast_hdf

    class Broken:
        calls = 0

        def __getattr__(self, name):
            def call(*args, **kwargs):
                type(self).calls += 1
                if name == "read_numeric_batch":
                    return {}
                return np.zeros(1, dtype=np.float16)

            return call

        def close(self):
            pass

    @contextlib.contextmanager
    def session(*args, **kwargs):
        yield Broken()

    monkeypatch.setattr(fast_hdf, "_session", session)
    return Broken


@pytest.mark.synthetic_hdf_layout
def test_cell_areas_equal_python_mode_when_native_fails(tmp_path, monkeypatch, _native_module):
    from ras_commander.hdf import HdfMesh

    path = tmp_path / "geom.g01.hdf"
    _write_geometry(path, {"Area A": np.array([4.0, 4.0, 16.0]), "Area B": np.array([1.0, 2.0])})
    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", "python")
    reference = HdfMesh.get_mesh_cell_areas(path)
    monkeypatch.delenv("RAS_COMMANDER_FAST_HDF")
    from ras_commander import _fast_hdf_typed

    records = []
    original_record = _fast_hdf_typed._record
    monkeypatch.setattr(
        _fast_hdf_typed, "_record",
        lambda *a, **k: (records.append(a), original_record(*a, **k))[1],
    )
    _install_broken_session(monkeypatch)
    pd.testing.assert_frame_equal(HdfMesh.get_mesh_cell_areas(path), reference)
    areas_reads = [r for r in records if r[0].endswith("/Cells Surface Area")]
    assert areas_reads and all(r[1] == "h5py-fallback" for r in areas_reads), (
        "the injected native failure was never exercised: %r" % (records,)
    )


@pytest.mark.synthetic_hdf_layout
def test_cell_areas_auto_matches_python_mode_on_healthy_engine(tmp_path, monkeypatch, _native_module):
    from ras_commander.hdf import HdfMesh

    path = tmp_path / "geom.g01.hdf"
    _write_geometry(path, {"Area A": np.array([4.0, 4.0, 16.0])})
    monkeypatch.setenv("RAS_COMMANDER_FAST_HDF", "python")
    reference = HdfMesh.get_mesh_cell_areas(path)
    monkeypatch.delenv("RAS_COMMANDER_FAST_HDF")
    pd.testing.assert_frame_equal(HdfMesh.get_mesh_cell_areas(path), reference)
