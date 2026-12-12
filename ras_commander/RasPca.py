"""
Area-weighted principal component / empirical orthogonal function (EOF)
analysis of 2D field snapshot matrices.

``RasPca`` decomposes a snapshot matrix ``X`` of shape ``(n_samples, n_cells)``
(one row per ensemble member or output time, one column per mesh cell) with a
plain NumPy singular value decomposition (``numpy.linalg.svd``). No dependency
beyond NumPy is required.

Why area weighting
------------------
HEC-RAS 2D meshes are unstructured, and cell areas can differ by orders of
magnitude. An unweighted decomposition counts every cell equally, so refining a
region of the mesh changes the variance spectrum even when the physical field is
unchanged. The area-weighted decomposition uses the cell-area inner product
``<a, b>_W = a^T W b`` with ``W = diag(cell_areas)``, so the explained variance
and the PC scores are an integral over the domain, not a sum over cells. Splitting
one cell into subcells that carry the same value leaves the weighted result
unchanged.

Mathematics
-----------
With centered anomalies ``X_c = X - mean`` and ``W^{1/2} = diag(sqrt(areas))``, the
economy SVD of the row-form weighted anomaly matrix is::

    X_c W^{1/2} = U S V^T            (numpy.linalg.svd)

* spatial EOF modes (unscaled, area-orthonormal): ``E = V^T W^{-1/2}`` so that
  ``E W E^T = I`` (rows of ``components`` are the modes)
* principal component scores: ``U S`` (orthogonal columns, norms ``S``)
* explained variance ratio: ``S_k^2 / sum(S^2)``
* reconstruction: ``X_hat = mean + scores[:, :k] @ E[:k]``
* projection of new snapshots: ``scores = (X_new - mean) @ W @ E^T``

With ``cell_areas=None`` every cell has unit weight and the decomposition is the
ordinary unweighted PCA.

Dry and missing cells
---------------------
Cells with a NaN in any snapshot cannot take part in an SVD. ``nan_policy="raise"``
(default) refuses such input; ``nan_policy="drop"`` removes those cells from the
decomposition and records them in ``PcaResult.cell_mask``. ``reconstruct()``
returns NaN for dropped cells, never an invented value. Cells that are constant
across all snapshots (for example cells that stay dry) have zero anomaly and add
nothing to the variance; they remain in the decomposition and are reported in
``PcaResult.constant_cell_mask``.

References
----------
Fraehr, N., Wang, Q. J., Wu, W., & Nathan, R. (2024). Assessment of surrogate
models for flood inundation: The physics-guided LSG model vs. state-of-the-art
machine learning models. Water Research. doi:10.1016/j.watres.2024.121202
(context for low-dimensional surrogate modelling of flood-inundation fields).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

import numpy as np

from .Decorators import log_call
from .LoggingConfig import get_logger

logger = get_logger(__name__)

__all__ = ["RasPca", "PcaResult"]

_NAN_POLICIES = ("raise", "drop")


@dataclass(frozen=True)
class PcaResult:
    """Result of :meth:`RasPca.fit`.

    Arrays marked *retained* have one column per cell kept in the decomposition
    (``cell_mask`` is True). ``n_cells_total`` is the width of the input.

    Attributes:
        mean: ``(n_cells_retained,)`` snapshot mean (zeros when ``center=False``).
        components: ``(k, n_cells_retained)`` unscaled spatial EOF modes,
            area-orthonormal: ``components @ diag(weights) @ components.T == I``.
        singular_values: ``(k,)`` singular values of the weighted anomaly matrix.
        explained_variance_ratio: ``(k,)`` fraction of the total weighted variance.
        scores: ``(n_samples, k)`` principal component scores (``U S``).
        weights: ``(n_cells_retained,)`` cell areas used (all ones when unweighted).
        cell_mask: ``(n_cells_total,)`` True for cells kept in the decomposition.
        constant_cell_mask: ``(n_cells_total,)`` True for cells whose value is
            identical in every snapshot (zero anomaly).
        total_variance: sum of squared singular values of the full decomposition.
        weighted: False when ``cell_areas=None`` was used.
        center: whether the mean was subtracted.
    """

    mean: np.ndarray
    components: np.ndarray
    singular_values: np.ndarray
    explained_variance_ratio: np.ndarray
    scores: np.ndarray
    weights: np.ndarray
    cell_mask: np.ndarray
    constant_cell_mask: np.ndarray
    total_variance: float
    weighted: bool
    center: bool

    @property
    def n_components(self) -> int:
        return int(self.components.shape[0])

    @property
    def n_samples(self) -> int:
        return int(self.scores.shape[0])

    @property
    def n_cells_total(self) -> int:
        return int(self.cell_mask.shape[0])

    def _expand(self, retained: np.ndarray) -> np.ndarray:
        """Place retained-cell columns in a full-width array (NaN elsewhere)."""
        full = np.full(retained.shape[:-1] + (self.n_cells_total,), np.nan)
        full[..., self.cell_mask] = retained
        return full

    def expand_components(self) -> np.ndarray:
        """EOF modes at full cell width, NaN at cells dropped by ``nan_policy``."""
        return self._expand(self.components)

    def reconstruct(
        self,
        n_components: Optional[int] = None,
        scores: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """Rebuild snapshots from the leading ``n_components`` modes.

        Args:
            n_components: Number of leading modes (default: all fitted modes).
            scores: Scores to reconstruct from, shape ``(m, >=n_components)``
                (default: the fitted scores).

        Returns:
            ``(m, n_cells_total)`` array; NaN at cells dropped from the fit.
        """
        k = self._resolve_k(n_components)
        s = self.scores if scores is None else np.asarray(scores, dtype=float)
        if s.ndim != 2 or s.shape[1] < k:
            raise ValueError(
                f"scores must be 2-D with at least {k} columns; got shape {s.shape}"
            )
        retained = self.mean + s[:, :k] @ self.components[:k]
        return self._expand(retained)

    def project(
        self,
        X_new: np.ndarray,
        n_components: Optional[int] = None,
    ) -> np.ndarray:
        """Project new snapshots onto the leading modes.

        Args:
            X_new: ``(m, n_cells_total)`` (or one 1-D snapshot) in the same cell
                order as the fitted matrix.
            n_components: Number of leading modes (default: all fitted modes).

        Returns:
            ``(m, k)`` scores. Cells dropped from the fit are ignored; any other
            non-finite value raises.
        """
        k = self._resolve_k(n_components)
        X = np.atleast_2d(np.asarray(X_new, dtype=float))
        if X.ndim != 2 or X.shape[1] != self.n_cells_total:
            raise ValueError(
                f"X_new must have {self.n_cells_total} columns (cells); "
                f"got shape {X.shape}"
            )
        Xr = X[:, self.cell_mask]
        if not np.all(np.isfinite(Xr)):
            raise ValueError("X_new has non-finite values in cells used by the fit")
        return ((Xr - self.mean) * self.weights) @ self.components[:k].T

    def _resolve_k(self, n_components: Optional[int]) -> int:
        if n_components is None:
            return self.n_components
        k = int(n_components)
        if k < 1 or k > self.n_components:
            raise ValueError(
                f"n_components must be in [1, {self.n_components}]; got {n_components}"
            )
        return k


class RasPca:
    """Area-weighted PCA / EOF decomposition (static class; do not instantiate)."""

    @staticmethod
    @log_call
    def fit(
        X: np.ndarray,
        *,
        cell_areas: Optional[Union[np.ndarray, list]] = None,
        n_components: Optional[int] = None,
        center: bool = True,
        nan_policy: str = "raise",
    ) -> PcaResult:
        """Fit an (area-weighted) EOF decomposition of a snapshot matrix.

        Args:
            X: ``(n_samples, n_cells)`` snapshot matrix.
            cell_areas: ``(n_cells,)`` positive finite cell areas. ``None`` fits
                the unweighted decomposition.
            n_components: Leading modes to keep (default ``min(n_samples, n_cells)``,
                i.e. a full-rank, exactly reconstructing decomposition). Explained
                variance ratios always refer to the total variance, not to the
                kept modes.
            center: Subtract the per-cell snapshot mean (default True).
            nan_policy: ``"raise"`` (default) rejects non-finite values;
                ``"drop"`` removes cells that are non-finite in any snapshot.

        Returns:
            :class:`PcaResult`.

        Raises:
            ValueError: invalid shapes, non-positive or non-finite ``cell_areas``,
                non-finite data under ``nan_policy="raise"``, no retained cells,
                or a field with no variance.
        """
        if nan_policy not in _NAN_POLICIES:
            raise ValueError(
                f"nan_policy must be one of {_NAN_POLICIES}; got {nan_policy!r}"
            )
        X = np.asarray(X, dtype=float)
        if X.ndim != 2:
            raise ValueError(f"X must be 2-D (n_samples, n_cells); got shape {X.shape}")
        n_samples, n_cells = X.shape
        if n_samples < 1 or n_cells < 1:
            raise ValueError(f"X must not be empty; got shape {X.shape}")

        weighted = cell_areas is not None
        if weighted:
            areas = np.asarray(cell_areas, dtype=float)
            if areas.shape != (n_cells,):
                raise ValueError(
                    f"cell_areas must have shape ({n_cells},); got {areas.shape}"
                )
            if not np.all(np.isfinite(areas)) or np.any(areas <= 0.0):
                raise ValueError("cell_areas must be finite and strictly positive")
        else:
            areas = np.ones(n_cells, dtype=float)

        finite = np.isfinite(X)
        cell_mask = np.all(finite, axis=0)
        if not cell_mask.all():
            if nan_policy == "raise":
                n_bad = int((~cell_mask).sum())
                raise ValueError(
                    f"X has non-finite values in {n_bad} of {n_cells} cells; "
                    "pass nan_policy='drop' to exclude those cells from the fit"
                )
            logger.warning(
                "Dropping %d of %d cells with non-finite values from the PCA fit",
                int((~cell_mask).sum()), n_cells,
            )
        if not cell_mask.any():
            raise ValueError("No cells with finite values in every snapshot")

        Xr = X[:, cell_mask]
        w = areas[cell_mask]
        mean = Xr.mean(axis=0) if center else np.zeros(Xr.shape[1])
        Xc = Xr - mean
        constant_retained = np.all(Xr == Xr[0], axis=0)
        # A constant column's mean can differ from its value by rounding
        # (e.g. mean of 0.1 x3), leaving a spurious ~1e-17 anomaly that would
        # pass the no-variance check below. Its true anomaly is exactly zero.
        Xc[:, constant_retained] = 0.0
        constant_cell_mask = np.zeros(n_cells, dtype=bool)
        constant_cell_mask[cell_mask] = constant_retained

        sqrt_w = np.sqrt(w)
        U, S, Vt = np.linalg.svd(Xc * sqrt_w, full_matrices=False)
        total = float(np.sum(S ** 2))
        if total <= 0.0:
            raise ValueError("Field has no variance; nothing to decompose")

        k_max = S.shape[0]
        k = k_max if n_components is None else int(n_components)
        if k < 1 or k > k_max:
            raise ValueError(f"n_components must be in [1, {k_max}]; got {n_components}")

        U, S_k, Vt = U[:, :k], S[:k], Vt[:k]
        # Deterministic sign: the largest-magnitude loading of each mode is positive.
        pivot = np.argmax(np.abs(Vt), axis=1)
        signs = np.where(Vt[np.arange(k), pivot] < 0.0, -1.0, 1.0)
        Vt = Vt * signs[:, None]
        U = U * signs[None, :]

        return PcaResult(
            mean=mean,
            components=Vt / sqrt_w,
            singular_values=S_k.copy(),
            explained_variance_ratio=(S_k ** 2) / total,
            scores=U * S_k,
            weights=w,
            cell_mask=cell_mask,
            constant_cell_mask=constant_cell_mask,
            total_variance=total,
            weighted=weighted,
            center=bool(center),
        )

    @staticmethod
    @log_call
    def project(
        result: PcaResult,
        X_new: np.ndarray,
        n_components: Optional[int] = None,
    ) -> np.ndarray:
        """Project new snapshots onto a fitted decomposition (see :meth:`PcaResult.project`)."""
        return result.project(X_new, n_components=n_components)

    @staticmethod
    @log_call
    def reconstruct(
        result: PcaResult,
        n_components: Optional[int] = None,
        scores: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """Rebuild snapshots from leading modes (see :meth:`PcaResult.reconstruct`)."""
        return result.reconstruct(n_components=n_components, scores=scores)

    @staticmethod
    def weighted_norm(
        X: np.ndarray,
        cell_areas: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """Row-wise area-weighted L2 norm ``sqrt(sum_j areas_j * X_ij^2)``.

        NaN cells are ignored. Useful for checking reconstruction error in the
        same inner product the decomposition uses.
        """
        X = np.atleast_2d(np.asarray(X, dtype=float))
        w = np.ones(X.shape[1]) if cell_areas is None else np.asarray(cell_areas, dtype=float)
        return np.sqrt(np.nansum(w * X ** 2, axis=1))
