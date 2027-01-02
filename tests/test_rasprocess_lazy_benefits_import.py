"""RasProcess must not load the BenefitArea raster stack at import time.

geopandas, rasterio, affine and pyproj are needed only by ``RasBenefits``.
Importing ``ras_commander.RasProcess`` must not raise an error and must not
import ``ras_commander.RasBenefits``, and the benefit-only helpers must load
the dependencies on first use.
"""

from pathlib import Path
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]

_BLOCKER = r'''
import importlib.abc
import sys

forbidden = {"geopandas", "rasterio", "affine", "pyproj"}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in forbidden:
            raise ModuleNotFoundError(f"No module named {fullname!r}")
        return None

sys.meta_path.insert(0, Blocker())
'''


def _run(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER + body],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    "statement",
    [
        "import ras_commander.RasProcess",
        "from ras_commander import RasProcess",
    ],
)
def test_importing_rasprocess_does_not_need_benefit_dependencies(statement):
    completed = _run(
        f"{statement}\n"
        "loaded = [m for m in ('geopandas', 'pyproj')"
        " if m in sys.modules]\n"
        "assert not loaded, loaded\n"
        "assert 'ras_commander.RasBenefits' not in sys.modules\n"
    )

    assert completed.returncode == 0, completed.stderr[-2000:]


def test_benefit_helper_loads_benefit_dependencies_when_called():
    completed = _run(
        "from ras_commander.RasProcess import RasProcess\n"
        "try:\n"
        "    RasProcess._resolve_benefit_terrain_name(None, 'missing.tif')\n"
        "except ModuleNotFoundError as exc:\n"
        "    assert 'geopandas' in str(exc) or 'rasterio' in str(exc), exc\n"
        "else:\n"
        "    raise AssertionError('expected the benefit dependencies to be needed')\n"
    )

    assert completed.returncode == 0, completed.stderr[-2000:]
