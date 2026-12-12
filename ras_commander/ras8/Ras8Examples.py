"""Ras8 example projects, the Ras8 counterpart of ``RasExamples``.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta
(``Ras8Install.SUPPORTED_BUILD``).

HEC publishes Ras8 sample projects on its example-project server and serves
them through ``ras sample list``/``ras sample pull``. ``Ras8Examples``
downloads each sample once through ``Ras8Cli`` into a verified local cache,
then copies it to a working folder on every ``extract_project`` call, so the
cached copy stays pristine and repeat extractions need no network.

Storage:
    - Catalog and cache: ``<user data dir>/ras8_examples`` (Windows:
      ``%LOCALAPPDATA%/ras-commander/ras8_examples``), one folder per HEC
      manifest so a republished sample never overwrites an older download.
    - Extracted projects: ``Path.cwd() / "ras8_example_projects"`` or
      ``output_path``.

Where HEC lists several entries with the same title, the most recently
published one is used, matching ``ras sample pull``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Optional, Union

import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger
from ..RasExamples import _get_user_data_dir
from .Ras8Cli import Ras8Cli
from .Ras8Install import SUPPORTED_BUILD

logger = get_logger(__name__)

CATALOG_COLUMNS = [
    "Project",
    "Description",
    "Tags",
    "PublishDate",
    "ManifestKey",
    "Server",
    "Bucket",
    "File_Count",
    "Size_Bytes",
    "Status",
]

_INVALID_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class Ras8Examples:
    """Download and extract HEC's Ras8 sample projects.

    All methods are class methods, as in ``RasExamples``.

    Example:
        >>> from ras_commander.ras8 import Ras8Examples, init_ras8_project
        >>> Ras8Examples.list_projects()
        >>> folder = Ras8Examples.extract_project("Culverts Example - Tulsa")
        >>> ras8 = init_ras8_project(folder)
    """

    examples_dir: Path = _get_user_data_dir() / "ras8_examples"
    projects_dir: Path = Path.cwd() / "ras8_example_projects"
    catalog_file: Path = examples_dir / "catalog.json"

    #: Result of ``project solve`` on every sample with ``SUPPORTED_BUILD``
    #: (2026-12-03, 8-core CPU). Entries not starting with "ok" log a warning
    #: on extraction. Failures come from the samples' own data, not from
    #: ras-commander. Projects not listed have not been qualified.
    PROJECT_STATUS: Dict[str, str] = {
        "Culverts Example - Tulsa": "ok: 1/1 plans solve (about 20 s)",
        "Muncie 2025": "ok: 1/1 plans solve (about 6 min)",
        "Tuolumne River": "ok: 1/1 plans solve (about 7 min)",
        "Escondida Example Project": (
            "partial: 'Half Cell Size' solves; 'Base Cell Size' fails to prepare "
            "(geometry has no Manning's n layer association)"
        ),
        "Iao (with structure)": (
            "partial: 'Half Cell Size' solves; 'Original cell size' and 'Quarter Cell Size' "
            "fail to prepare (geometries lack Manning's n and/or terrain associations)"
        ),
        "Berryessa 2025 Dambreak": (
            "fails: solver unstable ('Could not honor Courant condition'; result "
            "FailureReason 'Model Unstable')"
        ),
        "Tabletop": (
            "fails: boundary condition does not cover the plan time window "
            "(prepare fails at 'Prepare Boundary Conditions')"
        ),
    }

    _catalog_df: Optional[pd.DataFrame] = None

    # --------------------------------------------------------------- catalog

    @classmethod
    @log_call
    def get_example_projects(cls, refresh: bool = False) -> pd.DataFrame:
        """Return the sample catalog, one row per project title (newest entry).

        Args:
            refresh: Query HEC's server even when a cached catalog exists.

        Returns:
            DataFrame with ``Project``, ``Description``, ``Tags``,
            ``PublishDate``, ``ManifestKey``, ``Server``, ``Bucket``,
            ``File_Count``, ``Size_Bytes`` (file data from the manifest; None
            until fetched), and ``Status`` (from ``PROJECT_STATUS``).
        """
        if cls._catalog_df is not None and not refresh:
            return cls._catalog_df
        entries = None
        if not refresh and cls.catalog_file.is_file():
            try:
                entries = json.loads(cls.catalog_file.read_text(encoding="utf-8"))["entries"]
            except (OSError, ValueError, KeyError) as exc:
                logger.warning("Ignoring unreadable Ras8 example catalog %s: %s", cls.catalog_file, exc)
        if entries is None:
            entries = Ras8Cli.sample_list()
            cls.catalog_file.parent.mkdir(parents=True, exist_ok=True)
            cls.catalog_file.write_text(
                json.dumps(
                    {"fetched_utc": datetime.now(timezone.utc).isoformat(), "build": SUPPORTED_BUILD, "entries": entries},
                    indent=1,
                ),
                encoding="utf-8",
            )
        cls._catalog_df = cls._build_catalog(entries)
        return cls._catalog_df

    @classmethod
    def _build_catalog(cls, entries: List[dict]) -> pd.DataFrame:
        newest: Dict[str, dict] = {}
        for entry in entries:
            title = entry.get("Title")
            if not title:
                continue
            if title not in newest or (entry.get("PublishDate") or "") > (newest[title].get("PublishDate") or ""):
                newest[title] = entry
        rows = []
        for title, entry in newest.items():
            manifest = cls._read_cached_manifest(entry["ManifestJSONKey"])
            files = manifest.get("Files") if manifest else None
            rows.append({
                "Project": title,
                "Description": (entry.get("Description") or "").strip() or None,
                "Tags": list(entry.get("Tags") or []),
                "PublishDate": pd.Timestamp(entry["PublishDate"]).tz_convert("UTC") if entry.get("PublishDate") else pd.NaT,
                "ManifestKey": entry["ManifestJSONKey"],
                "Server": entry.get("Server"),
                "Bucket": entry.get("Bucket"),
                "File_Count": len(files) if files is not None else None,
                "Size_Bytes": sum(int(f["Length"]) for f in files) if files is not None else None,
                "Status": cls.PROJECT_STATUS.get(title),
            })
        frame = pd.DataFrame(rows, columns=CATALOG_COLUMNS, dtype=object)
        return frame.sort_values("Project", key=lambda s: s.str.lower()).reset_index(drop=True)

    @classmethod
    @log_call
    def list_projects(cls, category: Optional[str] = None) -> List[str]:
        """List project titles, optionally only those tagged ``category`` (case-insensitive)."""
        catalog = cls.get_example_projects()
        if category is None:
            return list(catalog["Project"])
        wanted = category.lower()
        return [row.Project for row in catalog.itertuples() if any(t.lower() == wanted for t in row.Tags)]

    @classmethod
    @log_call
    def list_categories(cls) -> List[str]:
        """List the tags HEC assigns to samples (for example ``2D``)."""
        tags = sorted({t for tags in cls.get_example_projects()["Tags"] for t in tags}, key=str.lower)
        return tags

    # ---------------------------------------------------------------- cache

    @classmethod
    def _cache_folder(cls, manifest_key: str) -> Path:
        stem = manifest_key[:-5] if manifest_key.lower().endswith(".json") else manifest_key
        return cls.examples_dir / "cache" / cls._safe_name(stem)

    @classmethod
    def _read_cached_manifest(cls, manifest_key: str) -> Optional[dict]:
        path = cls._cache_folder(manifest_key) / "ras-commander-manifest.json"
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _safe_name(name: str) -> str:
        cleaned = _INVALID_FOLDER_CHARS.sub("_", name).strip().rstrip(".")
        return cleaned or "project"

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest().upper()

    @classmethod
    def _verify(cls, folder: Path, files: List[dict]) -> List[str]:
        """Return problems comparing ``folder`` with manifest file entries."""
        problems = []
        for entry in files:
            relative = PureWindowsPath(entry["Filename"])  # HEC manifests use backslashes
            if relative.anchor or ".." in relative.parts:
                problems.append(f"unsafe path {entry['Filename']}")
                continue
            path = folder.joinpath(*relative.parts)
            if not path.is_file():
                problems.append(f"missing {entry['Filename']}")
            elif path.stat().st_size != int(entry["Length"]):
                problems.append(f"size mismatch {entry['Filename']}")
            elif entry.get("SHA256") and cls._sha256(path) != entry["SHA256"].upper():
                problems.append(f"SHA-256 mismatch {entry['Filename']}")
        return problems

    @classmethod
    @log_call
    def download_project(cls, project_name: str, force: bool = False) -> Path:
        """Download a sample into the local cache and verify it against HEC's manifest.

        Returns the pristine cached folder. Do not modify it; use
        :meth:`extract_project` for a working copy.

        Raises:
            ValueError: Unknown project title.
            RuntimeError: Downloaded files do not match the manifest.
        """
        row = cls._catalog_row(project_name)
        cache = cls._cache_folder(row["ManifestKey"])
        if cache.is_dir() and cls._read_cached_manifest(row["ManifestKey"]) and not force:
            logger.debug("Using cached Ras8 example %s", cache)
            return cache

        info = Ras8Cli.run(["sample", "info", row["Project"], "--format", "Json"]).json()
        if info.get("Details", {}).get("ManifestJSONKey") != row["ManifestKey"]:
            raise RuntimeError(
                f"HEC's server now publishes a different manifest for {row['Project']!r}; "
                "refresh the catalog with get_example_projects(refresh=True)."
            )
        files = info.get("Files") or []
        # Each download stages in its own folder so concurrent downloads cannot delete each other's files.
        cache.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=cache.name + ".partial-", dir=cache.parent))
        try:
            Ras8Cli.sample_pull(row["Project"], staging, force=True)
            problems = cls._verify(staging, files)
            if problems:
                raise RuntimeError(f"Ras8 example {row['Project']!r} failed verification: {problems[:5]}")
            (staging / "ras-commander-manifest.json").write_text(
                json.dumps({"downloaded_utc": datetime.now(timezone.utc).isoformat(), "build": SUPPORTED_BUILD, **info}, indent=1),
                encoding="utf-8",
            )
            if force:
                shutil.rmtree(cache, ignore_errors=True)
            elif cache.is_dir() and cls._read_cached_manifest(row["ManifestKey"]):
                logger.debug("Another download completed %s first", cache)
                return cache
            else:
                shutil.rmtree(cache, ignore_errors=True)
            try:
                staging.rename(cache)
            except OSError:
                if not (cache.is_dir() and cls._read_cached_manifest(row["ManifestKey"])):
                    raise
                logger.debug("Another download completed %s first", cache)
                return cache
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        cls._catalog_df = None
        logger.info("Downloaded Ras8 example '%s' (%d files verified)", row["Project"], len(files))
        return cache

    @classmethod
    def _catalog_row(cls, project_name: str) -> pd.Series:
        catalog = cls.get_example_projects()
        match = catalog[catalog["Project"].str.lower() == project_name.lower()]
        if match.empty:
            raise ValueError(f"Ras8 example {project_name!r} not found. Available: {list(catalog['Project'])}")
        row = match.iloc[0]
        status = cls.PROJECT_STATUS.get(row["Project"])
        if status and not status.startswith("ok"):
            logger.warning("Ras8 example '%s' on build %s: %s", row["Project"], SUPPORTED_BUILD, status)
        return row

    # -------------------------------------------------------------- extract

    @classmethod
    @log_call
    def extract_project(
        cls,
        project_names: Union[str, List[str]],
        output_path: Optional[Union[str, Path]] = None,
        suffix: Optional[str] = None,
    ) -> Union[Path, List[Path]]:
        """Copy one or more samples to a working folder, downloading on first use.

        Args:
            project_names: Title or list of titles from :meth:`list_projects`
                (case-insensitive).
            output_path: Parent folder; relative paths resolve against the
                current directory. Defaults to ``projects_dir``.
            suffix: Appended as ``"<title>_<suffix>"`` (sanitized) so the
                same sample can be extracted several times.

        Returns:
            The project folder, or a list of folders when a list was passed.
            An existing folder of the same name is replaced.
        """
        names = [project_names] if isinstance(project_names, str) else list(project_names)
        base = cls.projects_dir if output_path is None else Path(output_path)
        if not base.is_absolute():
            base = Path.cwd() / base
        base.mkdir(parents=True, exist_ok=True)

        extracted = []
        for name in names:
            row = cls._catalog_row(name)
            cache = cls.download_project(row["Project"])
            folder = cls._safe_name(row["Project"])
            if suffix is not None:
                folder = f"{folder}_{re.sub(r'[^a-zA-Z0-9_-]', '_', suffix)}"
            target = base / folder
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(cache, target, ignore=shutil.ignore_patterns("ras-commander-manifest.json"))
            logger.info("Extracted Ras8 example '%s' to %s", row["Project"], target.name)
            extracted.append(target)
        return extracted[0] if isinstance(project_names, str) else extracted

    @classmethod
    @log_call
    def is_project_extracted(cls, project_name: str, output_path: Optional[Union[str, Path]] = None) -> bool:
        """Return True when the sample's folder exists under ``output_path`` (default ``projects_dir``)."""
        base = cls.projects_dir if output_path is None else Path(output_path)
        return (base / cls._safe_name(project_name)).is_dir()

    @classmethod
    @log_call
    def clean_projects_directory(cls) -> None:
        """Delete and recreate ``projects_dir``. The download cache is kept."""
        if cls.projects_dir.exists():
            shutil.rmtree(cls.projects_dir)
        cls.projects_dir.mkdir(parents=True, exist_ok=True)
