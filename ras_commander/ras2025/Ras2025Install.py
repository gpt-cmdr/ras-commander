"""Locate HEC-RAS 2025 installations.

HEC-RAS 2025 ships as a portable folder (no installer, registry, or PATH
entry). Its command-line driver is named ``ras.exe`` -- the same name as the
HEC-RAS 6.x/7.x solver -- so a folder is accepted only when ``ras.exe`` sits
beside the 2025-only ``ras.dll`` managed assembly and ``migrate.exe``.

Search order:

1. ``RAS_COMMANDER_RAS2025_EXE`` -- explicit path to a 2025 ``ras.exe``.
2. ``RAS_COMMANDER_RAS2025_ROOT`` -- an install folder, or a folder whose
   immediate subfolders are install folders (one per build).
3. ``%LOCALAPPDATA%\\CLB\\hec-ras-2025\\<build>`` -- the CLB side-by-side
   convention for extracted beta archives.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Union

import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger

logger = get_logger(__name__)

ENV_EXE = "RAS_COMMANDER_RAS2025_EXE"
ENV_ROOT = "RAS_COMMANDER_RAS2025_ROOT"

INSTALL_COLUMNS = ["build", "ras_exe", "migrate_exe", "install_dir", "source"]

_BUILD_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)\.(\d+)")


class Ras2025NotFoundError(FileNotFoundError):
    """Raised when no HEC-RAS 2025 installation can be resolved."""


def _build_key(build: Optional[str]) -> tuple:
    """Sortable key for a ``major.minor.patch.build`` string; unknown sorts first."""
    if not build:
        return (-1,)
    match = _BUILD_RE.search(build)
    return tuple(int(part) for part in match.groups()) if match else (-1,)


class Ras2025Install:
    """Static helpers for discovering HEC-RAS 2025 command-line tools."""

    @staticmethod
    def is_install_dir(path: Union[str, Path]) -> bool:
        """Return True when ``path`` holds the HEC-RAS 2025 CLI layout.

        Requires ``ras.exe``, ``ras.dll``, and ``migrate.exe`` side by side,
        which distinguishes a 2025 build from a HEC-RAS 6.x/7.x ``Ras.exe``.
        """
        folder = Path(path)
        return all((folder / name).is_file() for name in ("ras.exe", "ras.dll", "migrate.exe"))

    @staticmethod
    def build_from_path(path: Union[str, Path]) -> Optional[str]:
        """Parse a ``0.1.0.NNNN`` build string from a folder or file path, if present."""
        for part in reversed(Path(path).parts):
            match = _BUILD_RE.search(part)
            if match:
                return match.group(0)
        return None

    @staticmethod
    def default_search_roots() -> List[Path]:
        """Return the folders searched when no explicit location is configured."""
        roots: List[Path] = []
        env_root = os.environ.get(ENV_ROOT)
        if env_root:
            roots.append(Path(env_root))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "CLB" / "hec-ras-2025")
        return roots

    @staticmethod
    @log_call
    def find_installations(search_roots: Optional[Iterable[Union[str, Path]]] = None) -> pd.DataFrame:
        """List HEC-RAS 2025 installations, newest build first.

        Args:
            search_roots: Folders to scan. Each may be an install folder or a
                parent of install folders (searched one level deep). Defaults
                to :meth:`default_search_roots`. ``RAS_COMMANDER_RAS2025_EXE``
                is always considered first.

        Returns:
            DataFrame with columns ``build``, ``ras_exe``, ``migrate_exe``,
            ``install_dir``, and ``source``. The build comes from the folder
            name; call :meth:`get_version` for the authoritative string.
        """
        rows = []
        seen = set()

        def add(folder: Path, source: str) -> None:
            key = os.path.normcase(str(folder.resolve()))
            if key in seen or not Ras2025Install.is_install_dir(folder):
                return
            seen.add(key)
            rows.append({
                "build": Ras2025Install.build_from_path(folder),
                "ras_exe": folder / "ras.exe",
                "migrate_exe": folder / "migrate.exe",
                "install_dir": folder,
                "source": source,
            })

        explicit = os.environ.get(ENV_EXE)
        if explicit:
            add(Path(explicit).parent, ENV_EXE)

        roots = Ras2025Install.default_search_roots() if search_roots is None else [Path(r) for r in search_roots]
        for root in roots:
            if not root.is_dir():
                continue
            add(root, str(root))
            for child in sorted(p for p in root.iterdir() if p.is_dir()):
                add(child, str(root))

        frame = pd.DataFrame(rows, columns=INSTALL_COLUMNS)
        if not frame.empty:
            frame = frame.iloc[sorted(range(len(frame)), key=lambda i: _build_key(frame["build"].iloc[i]), reverse=True)]
            frame = frame.reset_index(drop=True)
        return frame

    @staticmethod
    @log_call
    def resolve(ras_exe: Optional[Union[str, Path]] = None, build: Optional[str] = None) -> Path:
        """Resolve a HEC-RAS 2025 ``ras.exe``.

        Args:
            ras_exe: Explicit ``ras.exe`` path or install folder. Validated
                against the 2025 layout.
            build: Exact build string (for example ``"0.1.0.5048"``) to select
                among discovered installs. Defaults to the newest.

        Raises:
            Ras2025NotFoundError: No matching installation was found.
        """
        if ras_exe is not None:
            candidate = Path(ras_exe)
            folder = candidate if candidate.is_dir() else candidate.parent
            if not Ras2025Install.is_install_dir(folder):
                raise Ras2025NotFoundError(
                    f"{candidate} is not a HEC-RAS 2025 install: expected ras.exe, ras.dll, "
                    f"and migrate.exe in {folder}."
                )
            return folder / "ras.exe"

        installs = Ras2025Install.find_installations()
        if build is not None:
            installs = installs[installs["build"] == build]
        if installs.empty:
            searched = [str(p) for p in Ras2025Install.default_search_roots()]
            raise Ras2025NotFoundError(
                "No HEC-RAS 2025 installation found"
                + (f" for build {build}" if build else "")
                + f". Searched {searched}; set {ENV_EXE} or {ENV_ROOT}, or pass ras_exe."
            )
        chosen = Path(installs["ras_exe"].iloc[0])
        logger.debug("Resolved HEC-RAS 2025 ras.exe: %s", chosen)
        return chosen

    @staticmethod
    @log_call
    def get_version(ras_exe: Optional[Union[str, Path]] = None, timeout: float = 60.0) -> str:
        """Return the build string reported by ``ras --version`` (e.g. ``0.1.0.5048-dev``)."""
        exe = Ras2025Install.resolve(ras_exe)
        completed = subprocess.run(
            [str(exe), "--version"], capture_output=True, text=True, timeout=timeout, check=False
        )
        text = (completed.stdout or "") + (completed.stderr or "")
        match = re.search(r"\d+\.\d+\.\d+\.\d+(?:-[\w.]+)?", text)
        if completed.returncode != 0 or not match:
            raise RuntimeError(
                f"Could not read a HEC-RAS 2025 version from {exe} "
                f"(exit {completed.returncode}): {text.strip()[:500]}"
            )
        return match.group(0)
