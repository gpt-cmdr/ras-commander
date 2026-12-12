"""
Snapshot-matrix collectors for ensemble and time-resolved 2D fields.

``RasEnsembleFields`` assembles the ``(n_samples, n_cells)`` matrices that
:class:`ras_commander.RasPca` decomposes, together with the cell areas needed for
area-weighted EOF analysis:

* :meth:`RasEnsembleFields.collect_matrix` - one row per ensemble member (for
  example one :meth:`RasMonteCarlo.run_ensemble` sample), one column per physical
  mesh cell, holding a per-cell reduction (maximum over time by default) of one
  result variable.
* :meth:`RasEnsembleFields.collect_time_matrix` - one row per output time of a
  single plan HDF, one column per physical mesh cell.

Cell areas come from ``HdfMesh.get_mesh_cell_areas`` and are aligned to result
columns by ``(mesh_name, cell_id)``. Ghost cells are never included. Cells that
are NaN in a snapshot stay NaN in the matrix; ``RasPca.fit(nan_policy="drop")``
decides how they are handled, so nothing is filled silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import numpy as np
import pandas as pd

from .Decorators import log_call
from .LoggingConfig import get_logger

logger = get_logger(__name__)

__all__ = ["RasEnsembleFields", "EnsembleFieldMatrix"]


@dataclass(frozen=True)
class EnsembleFieldMatrix:
    """A snapshot matrix with its row and column metadata.

    Attributes:
        X: ``(n_samples, n_cells)`` snapshot matrix.
        sample_ids: ``(n_samples,)`` ensemble ``sample_id`` per row (empty for a
            time matrix).
        cells: DataFrame with one row per column of ``X``: ``mesh_name``,
            ``cell_id``, ``cell_area``.
        times: row timestamps for a time matrix, else ``None``.
        status_accounting: dropped/rescued sample bookkeeping from the ensemble
            collector (empty for a time matrix).
    """

    X: np.ndarray
    sample_ids: List[int]
    cells: pd.DataFrame
    times: Optional[pd.DatetimeIndex] = None
    status_accounting: Dict[str, Any] = field(default_factory=dict)

    @property
    def cell_areas(self) -> np.ndarray:
        """``(n_cells,)`` cell areas aligned to the columns of ``X``."""
        return self.cells["cell_area"].to_numpy(dtype=float)


class RasEnsembleFields:
    """Collect snapshot matrices for PCA/EOF analysis (static class)."""

    @staticmethod
    def _align_cell_areas(
        cells: pd.DataFrame,
        areas: pd.DataFrame,
        mesh_name: Optional[str],
    ) -> pd.DataFrame:
        """Attach ``cell_area`` to ``cells`` by ``(mesh_name, cell_id)``; fail on any gap."""
        merged = cells.merge(
            areas, on=["mesh_name", "cell_id"], how="left", validate="one_to_one"
        )
        if merged["cell_area"].isna().any():
            n_missing = int(merged["cell_area"].isna().sum())
            raise ValueError(
                f"{n_missing} result cells have no matching stored cell area"
                + (f" in mesh '{mesh_name}'" if mesh_name else "")
                + "; geometry and results are not aligned"
            )
        return merged

    @staticmethod
    @log_call
    def collect_matrix(
        ensemble_result: dict,
        *,
        variable: str = "wse",
        mesh_name: Optional[str] = None,
        include_error_runs: bool = False,
        min_valid_fraction: Optional[float] = None,
        allow_low_valid_fraction: bool = False,
        ras_object: Any = None,
    ) -> EnsembleFieldMatrix:
        """Stack per-cell results of every usable ensemble member.

        The per-sample extraction, sample accounting (dropped/missing/error runs)
        and low-valid-fraction guard are those of the ``RasMonteCarlo`` statistics
        entry points, so a PCA is never fitted on a silently thinned ensemble.

        Args:
            ensemble_result: Result dict from ``RasMonteCarlo.run_ensemble``.
            variable: Result variable (default ``"wse"``, maximum water surface
                per cell); any variable ``RasMonteCarlo`` full-domain statistics
                accept.
            mesh_name: Keep only this 2D flow area (default: all meshes, in
                sorted ``(mesh_name, cell_id)`` order).
            include_error_runs: Admit ``completed_with_errors`` runs.
            min_valid_fraction: Minimum usable-sample fraction (default: the
                ``RasMonteCarlo`` default).
            allow_low_valid_fraction: Override the minimum-fraction guard.
            ras_object: RAS project object used to resolve geometry.

        Returns:
            :class:`EnsembleFieldMatrix` with ``X`` of shape
            ``(n_samples, n_cells)``.

        Raises:
            ValueError: no usable samples, unknown mesh, or cell areas that
                cannot be aligned to the result cells.
        """
        from .RasMonteCarlo import RasMonteCarlo, _DEFAULT_MIN_VALID_FRACTION

        collected = RasMonteCarlo._collect_ensemble_values(
            ensemble_result,
            variable,
            ras_object=ras_object,
            include_error_runs=include_error_runs,
            min_valid_fraction=(
                _DEFAULT_MIN_VALID_FRACTION
                if min_valid_fraction is None else float(min_valid_fraction)
            ),
            allow_low_valid_fraction=allow_low_valid_fraction,
        )
        X = np.asarray(collected["values_matrix"], dtype=float)
        cells = collected["cell_metadata"][["mesh_name", "cell_id"]].reset_index(drop=True)
        if X.shape[1] != len(cells):
            raise ValueError(
                f"Collected {X.shape[1]} columns but {len(cells)} cell identifiers"
            )

        if mesh_name is not None:
            keep = (cells["mesh_name"] == str(mesh_name)).to_numpy()
            if not keep.any():
                raise ValueError(
                    f"Mesh '{mesh_name}' not found; available: "
                    f"{sorted(cells['mesh_name'].unique())}"
                )
            X = X[:, keep]
            cells = cells.loc[keep].reset_index(drop=True)

        areas = RasEnsembleFields._read_cell_areas(
            RasEnsembleFields._first_used_hdf(collected, ensemble_result), ras_object
        )
        cells = RasEnsembleFields._align_cell_areas(cells, areas, mesh_name)

        return EnsembleFieldMatrix(
            X=X,
            sample_ids=[int(s) for s in collected["sample_ids"]],
            cells=cells,
            status_accounting=dict(collected["status_accounting"]),
        )

    @staticmethod
    def _first_used_hdf(collected: dict, ensemble_result: dict) -> Path:
        """Results HDF of the first sample that entered the matrix."""
        used = set(int(s) for s in collected["sample_ids"])
        results_df = ensemble_result["results_df"]
        # Mirror RasMonteCarlo._collect_ensemble_values: a table without a
        # sample_id column is numbered by row (1-based).
        if "sample_id" in results_df.columns:
            sample_ids = pd.to_numeric(results_df["sample_id"], errors="coerce")
        else:
            sample_ids = pd.Series(
                np.arange(1, len(results_df) + 1), index=results_df.index
            )
        for idx, row in results_df.iterrows():
            sid = sample_ids.loc[idx]
            if pd.notna(sid) and int(sid) in used and pd.notna(row["hdf_path"]):
                return Path(str(row["hdf_path"]))
        raise ValueError("No usable ensemble sample to read cell areas from")

    @staticmethod
    def _read_cell_areas(results_hdf: Path, ras_object: Any) -> pd.DataFrame:
        """Cell areas from the computed geometry stored in a results HDF.

        A plan results HDF embeds the preprocessed geometry that was actually
        solved, including ``Cells Surface Area``. A standalone geometry HDF only
        has that table after preprocessing, so it is the fallback.
        """
        from .RasMonteCarlo import RasMonteCarlo
        from .hdf import HdfMesh

        try:
            return HdfMesh.get_mesh_cell_areas(results_hdf, include_ghost_cells=False)
        except ValueError as first_error:
            logger.debug("No cell areas in results HDF %s: %s", results_hdf, first_error)
            geom = RasMonteCarlo._resolve_geometry_hdf_from_results(
                results_hdf, ras_object=ras_object
            )
            if geom is None or not Path(geom).exists():
                raise
            return HdfMesh.get_mesh_cell_areas(geom, include_ghost_cells=False)

    @staticmethod
    @log_call
    def collect_time_matrix(
        plan_hdf: Union[str, Path],
        *,
        variable: str = "Water Surface",
        mesh_name: Optional[str] = None,
        ras_object: Any = None,
    ) -> EnsembleFieldMatrix:
        """Stack one plan's cell time series as a ``(n_times, n_cells)`` matrix.

        Rows are output times, so ``RasPca.fit`` yields temporal PC scores and
        spatial EOF modes of a single simulation.

        Args:
            plan_hdf: Path to a plan results HDF file.
            variable: Cell-based result variable name (default ``"Water Surface"``).
            mesh_name: 2D flow area name (default: required when the file has
                more than one mesh).
            ras_object: RAS project object.

        Returns:
            :class:`EnsembleFieldMatrix` with ``times`` set.
        """
        from .hdf import HdfResultsMesh

        datasets = HdfResultsMesh.get_mesh_cells_timeseries(
            plan_hdf,
            mesh_names=mesh_name,
            var=variable,
            truncate=False,
            ras_object=ras_object,
            include_ghost_cells=False,
        )
        if not datasets:
            raise ValueError(f"No cell time series found for variable '{variable}'")
        if mesh_name is None:
            if len(datasets) > 1:
                raise ValueError(
                    f"Plan HDF has several meshes {sorted(datasets)}; pass mesh_name"
                )
            mesh_name = next(iter(datasets))
        if mesh_name not in datasets:
            raise ValueError(f"Mesh '{mesh_name}' not found; available: {sorted(datasets)}")
        array = datasets[mesh_name][variable]
        if "cell_id" not in array.dims:
            raise ValueError(f"Variable '{variable}' is not cell-based")
        array = array.transpose("time", "cell_id")
        X = np.asarray(array.values, dtype=float)
        cells = pd.DataFrame({
            "mesh_name": str(mesh_name),
            "cell_id": np.asarray(array.coords["cell_id"].values, dtype=np.int64),
        })
        areas = RasEnsembleFields._read_cell_areas(Path(str(plan_hdf)), ras_object)
        cells = RasEnsembleFields._align_cell_areas(cells, areas, mesh_name)
        times = pd.DatetimeIndex(pd.to_datetime(array.coords["time"].values))
        return EnsembleFieldMatrix(X=X, sample_ids=[], cells=cells, times=times)
