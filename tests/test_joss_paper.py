"""Offline validation tests for the ras-commander JOSS manuscript and architecture figure."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_paper_script(rel: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / rel), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_joss_manuscript_offline_validation():
    proc = _run_paper_script("paper/validate_paper.py")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "JOSS checks passed:" in proc.stdout


def test_joss_architecture_figure_is_up_to_date():
    proc = _run_paper_script("paper/architecture.py", "--check")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
