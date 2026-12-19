"""Locate Ras8 installations.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta. Only
``SUPPORTED_BUILD`` is supported; older builds are not.

Ras8 ships as a portable folder (no installer, registry, or PATH
entry). Its command-line driver is named ``ras.exe`` -- the same name as the
HEC-RAS 6.x/7.x solver -- so a folder is accepted only when ``ras.exe`` sits
beside the Ras8-only ``ras.dll`` managed assembly and ``migrate.exe``.

Search order:

1. ``RAS_COMMANDER_RAS8_EXE`` -- explicit path to a Ras8 ``ras.exe``.
2. ``RAS_COMMANDER_RAS8_ROOT`` -- an install folder, or a folder whose
   immediate subfolders are install folders (one per build).
3. ``%LOCALAPPDATA%\\CLB\\hec-ras-8\\<build>`` -- the CLB side-by-side
   convention for extracted beta archives.

When several builds are present the newest is used. A build other than
``SUPPORTED_BUILD`` logs a warning.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, List, Optional, Union

import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger

logger = get_logger(__name__)

ENV_EXE = "RAS_COMMANDER_RAS8_EXE"
ENV_ROOT = "RAS_COMMANDER_RAS8_ROOT"

#: The only Ras8 build this API is aligned with (latest HEC beta, 2026-08-31).
SUPPORTED_BUILD = "0.1.0.5048"

#: Limit for the ``ras --version`` probe. Compute, map and migration calls have
#: no default limit; this one starts no model work and returns in seconds, so a
#: limit only stops a hung executable (same rule as the ``ras-preprocess``
#: version probe in ``geom._rust_preprocess.resolve_engine``).
VERSION_PROBE_SECONDS = 60.0

INSTALL_COLUMNS = ["build", "ras_exe", "migrate_exe", "install_dir", "source"]

_BUILD_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)\.(\d+)")


class Ras8NotFoundError(FileNotFoundError):
    """Raised when no Ras8 installation can be resolved."""


def _build_key(build: Optional[str]) -> tuple:
    """Sortable key for a ``major.minor.patch.build`` string; unknown sorts first."""
    if not build:
        return (-1,)
    match = _BUILD_RE.search(build)
    return tuple(int(part) for part in match.groups()) if match else (-1,)


class Ras8Install:
    """Static helpers for discovering Ras8 command-line tools."""

    @staticmethod
    def is_install_dir(path: Union[str, Path]) -> bool:
        """Return True when ``path`` holds the Ras8 CLI layout.

        Requires ``ras.exe``, ``ras.dll``, and ``migrate.exe`` side by side,
        which distinguishes a Ras8 build from a HEC-RAS 6.x/7.x ``Ras.exe``.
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
            roots.append(Path(local) / "CLB" / "hec-ras-8")
        return roots

    @staticmethod
    @log_call
    def find_installations(search_roots: Optional[Iterable[Union[str, Path]]] = None) -> pd.DataFrame:
        """List Ras8 installations, newest build first.

        Args:
            search_roots: Folders to scan. Each may be an install folder or a
                parent of install folders (searched one level deep). Defaults
                to :meth:`default_search_roots`. ``RAS_COMMANDER_RAS8_EXE``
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
            if key in seen or not Ras8Install.is_install_dir(folder):
                return
            seen.add(key)
            rows.append({
                "build": Ras8Install.build_from_path(folder),
                "ras_exe": folder / "ras.exe",
                "migrate_exe": folder / "migrate.exe",
                "install_dir": folder,
                "source": source,
            })

        explicit = os.environ.get(ENV_EXE)
        if explicit:
            add(Path(explicit).parent, ENV_EXE)

        roots = Ras8Install.default_search_roots() if search_roots is None else [Path(r) for r in search_roots]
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
    def resolve(ras_exe: Optional[Union[str, Path]] = None) -> Path:
        """Resolve a Ras8 ``ras.exe``.

        Args:
            ras_exe: Explicit ``ras.exe`` path or install folder, validated
                against the Ras8 layout. Defaults to the newest discovered
                install.

        Raises:
            Ras8NotFoundError: No installation was found.
        """
        if ras_exe is not None:
            candidate = Path(ras_exe)
            folder = candidate if candidate.is_dir() else candidate.parent
            if not Ras8Install.is_install_dir(folder):
                raise Ras8NotFoundError(
                    f"{candidate} is not a Ras8 install: expected ras.exe, ras.dll, "
                    f"and migrate.exe in {folder}."
                )
            chosen = folder / "ras.exe"
        else:
            installs = Ras8Install.find_installations()
            if installs.empty:
                searched = [str(p) for p in Ras8Install.default_search_roots()]
                raise Ras8NotFoundError(
                    f"No Ras8 installation found (supported build {SUPPORTED_BUILD}). "
                    f"Searched {searched}; set {ENV_EXE} or {ENV_ROOT}, or pass ras_exe."
                )
            chosen = Path(installs["ras_exe"].iloc[0])
        build = Ras8Install.build_from_path(chosen.parent)
        if build is not None and build != SUPPORTED_BUILD:
            logger.warning(
                "Ras8 build %s is not the supported build %s; the Ras8 API tracks only the latest beta.",
                build, SUPPORTED_BUILD,
            )
        logger.debug("Resolved Ras8 ras.exe: %s", chosen)
        return chosen

    @staticmethod
    @log_call
    def get_version(ras_exe: Optional[Union[str, Path]] = None, timeout: Optional[float] = VERSION_PROBE_SECONDS) -> str:
        """Return the build string reported by ``ras --version`` (e.g. ``0.1.0.5048-dev``).

        Args:
            ras_exe: Explicit ``ras.exe`` or install folder; None discovers one.
            timeout: Seconds allowed for the version probe, which runs no
                model work. None waits without a limit.

        Raises:
            subprocess.TimeoutExpired: The executable did not answer in time.
            RuntimeError: The output held no version.
        """
        from .Ras8Cli import Ras8Cli  # Ras8Cli imports this module

        exe = Ras8Install.resolve(ras_exe)
        completed = Ras8Cli.run(["--version"], ras_exe=exe, timeout=timeout, check=False)
        text = completed.stdout + completed.stderr
        match = re.search(r"\d+\.\d+\.\d+\.\d+(?:-[\w.]+)?", text)
        if completed.returncode != 0 or not match:
            raise RuntimeError(
                f"Could not read a Ras8 version from {exe} "
                f"(exit {completed.returncode}): {text.strip()[:500]}"
            )
        return match.group(0)
