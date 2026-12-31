"""A project that one test opens does not reach the tests after it."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

TESTS = Path(__file__).resolve().parent

LEAVES_A_PROJECT = '''
import pytest
from ras_commander import ras


@pytest.fixture(scope="module")
def project():
    ras.initialized = True
    ras.project_name = "of the module"


@pytest.mark.parametrize("turn", ["first", "second"])
def test_keeps_the_project_of_its_module_only(turn, project):
    assert ras.initialized and ras.project_name == "of the module"
    assert not hasattr(ras, "left_by")
    assert ras._plan_flow_prefixes == {}
    assert list(ras.results_df.columns) == []
    ras.project_name = turn
    ras.prj_file = "Gone.prj"
    ras.left_by = turn
    ras._plan_flow_prefixes["Gone.p01"] = "u"
    ras.results_df["left by"] = [turn]
'''

FINDS_NONE = '''
from ras_commander import ras


def test_no_project_of_another_module():
    assert not ras.initialized
    assert getattr(ras, "project_name", None) is None
    assert ras._plan_flow_prefixes == {}
    assert list(ras.results_df.columns) == []
'''


def test_global_project_is_as_it_was(tmp_path):
    """In one process of its own: pytest-xdist may give the cases to different ones."""
    shutil.copy(TESTS / "conftest.py", tmp_path)
    (tmp_path / "test_1_leaves_a_project.py").write_text(LEAVES_A_PROJECT, encoding="utf-8")
    (tmp_path / "test_2_finds_none.py").write_text(FINDS_NONE, encoding="utf-8")
    paths = [str(TESTS.parent), os.environ.get("PYTHONPATH")]
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")
    }
    environment["PYTHONPATH"] = os.pathsep.join(p for p in paths if p)

    done = subprocess.run(
        [
            sys.executable, "-B", "-m", "pytest", "-q",
            "-p", "no:xdist", "-p", "no:cacheprovider", "-p", "no:randomly",
            "--rootdir", str(tmp_path), "--basetemp", str(tmp_path / "temp"), str(tmp_path),
        ],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=300,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert "3 passed" in done.stdout
