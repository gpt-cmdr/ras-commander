"""RasTauDem engine parity on a real DEM: taudem-fast against C++ TauDEM.

Opt-in. The repository has no DEM fixture, so set ``TAUDEM_PARITY_DEM`` to a real
DEM in a projected CRS (for example ``Input/Base/logan.tif`` from
https://github.com/dtarb/TauDEM-Test-Data). Both engines must be installed:
taudem-fast on ``PATH`` or via ``TAUDEM_FAST_EXE``, and the C++ TauDEM tools.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
pytest.importorskip("geopandas")

from ras_commander.terrain import RasTauDem, TauDemNotFoundError  # noqa: E402

DEM = os.environ.get("TAUDEM_PARITY_DEM")


def _available(engine: str) -> bool:
    try:
        RasTauDem.get_taudem_info(engine=engine)
        return True
    except TauDemNotFoundError:
        return False


pytestmark = [
    pytest.mark.skipif(not DEM, reason="set TAUDEM_PARITY_DEM to a real projected DEM"),
    pytest.mark.skipif(not (_available("taudem-fast") and _available("taudem")),
                       reason="needs both taudem-fast and C++ TauDEM"),
]

INTEGER_COLUMNS = ["LINKNO", "DSLINKNO", "USLINKNO1", "USLINKNO2", "strmOrder"]
FLOAT_COLUMNS = ["Length", "Slope", "DSContArea", "contributing_area_sqmi"]


@pytest.mark.parametrize("num_processes", [1, 4])
def test_delineation_matches_cpp_taudem(tmp_path, num_processes):
    kwargs = {"stream_area_sqmi": 0.5, "num_processes": num_processes, "edge_contamination_check": True}
    fast = RasTauDem.delineate(DEM, tmp_path / "fast", engine="taudem-fast", **kwargs)
    cpp = RasTauDem.delineate(DEM, tmp_path / "cpp", engine="taudem", **kwargs)
    assert fast.engine == "taudem-fast" and cpp.engine == "taudem"

    for role in ("filled_dem", "d8", "d8_slope", "ad8", "src", "w"):
        with rasterio.open(fast.raster_paths[role]) as a, rasterio.open(cpp.raster_paths[role]) as b:
            assert (a.dtypes, a.nodata) == (b.dtypes, b.nodata), role
            assert np.array_equal(a.read(1), b.read(1)), role

    # Link numbering depends on the MPI rank count; taudem-fast emulates the C++ ranks.
    left = fast.streams.sort_values("LINKNO").reset_index(drop=True)
    right = cpp.streams.sort_values("LINKNO").reset_index(drop=True)
    assert left[INTEGER_COLUMNS].equals(right[INTEGER_COLUMNS])
    # DBF stores floats as text; C++ and Rust may round the last digit differently.
    np.testing.assert_allclose(left[FLOAT_COLUMNS], right[FLOAT_COLUMNS], rtol=0, atol=1e-9)
    assert left.geometry.geom_equals_exact(right.geometry, 0).all()

    catch_fast = fast.catchments.sort_values("LINKNO").reset_index(drop=True)
    catch_cpp = cpp.catchments.sort_values("LINKNO").reset_index(drop=True)
    assert catch_fast["LINKNO"].equals(catch_cpp["LINKNO"])
    assert catch_fast.geometry.geom_equals_exact(catch_cpp.geometry, 0).all()
