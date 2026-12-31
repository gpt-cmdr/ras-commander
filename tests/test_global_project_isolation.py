"""A test's global project does not reach the test after it."""

import pytest

from ras_commander import ras


@pytest.mark.parametrize("turn", ["first", "second"])
def test_global_project_is_as_it_was(turn, tmp_path):
    assert not hasattr(ras, "left_by")
    ras.initialized = True
    ras.prj_file = tmp_path / "Gone.prj"
    ras.left_by = turn
