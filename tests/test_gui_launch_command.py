"""HEC-RAS accepts the project on its command line only when the path is in quotes."""

import sys
from types import SimpleNamespace

import pytest

from ras_commander.gui import hecras_elements


@pytest.mark.skipif(sys.platform != "win32", reason="HEC-RAS opens only on Windows")
@pytest.mark.parametrize("project", [r"C:\models\Muncie\Muncie.prj", r"C:\my models\Muncie.prj"])
def test_project_path_is_always_quoted(monkeypatch, project):
    commands = []

    def launch(command, *args, **kwargs):
        commands.append(command)
        raise OSError("not started in a test")

    monkeypatch.setattr(hecras_elements.subprocess, "Popen", launch)
    monkeypatch.setattr(hecras_elements, "WIN32_AVAILABLE", True)
    exe = r"C:\Program Files (x86)\HEC\HEC-RAS\7.0\Ras.exe"
    ras_object = SimpleNamespace(
        ras_exe_path=exe, prj_file=project, check_initialized=lambda: None)

    hecras_elements.HecRasElements.launch_and_wait(ras_object=ras_object)

    assert commands == [f'"{exe}" "{project}"']
