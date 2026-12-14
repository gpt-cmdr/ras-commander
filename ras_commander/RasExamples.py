"""
RasExamples - Manage and load HEC-RAS example projects for testing and development

This module is part of the ras-commander library and uses a centralized logging configuration.

Logging Configuration:
- The logging is set up in the logging_config.py file.
- A @log_call decorator is available to automatically log function calls.
- Log levels: DEBUG, INFO, WARNING, ERROR, CRITICAL
- Logs are written to both console and a rotating file handler.
- The default log file is 'ras_commander.log' in the 'logs' directory.
- The default log level is INFO.

To use logging in this module:
1. Use the @log_call decorator for automatic function call logging.
2. For additional logging, use logger.[level]() calls (e.g., logger.info(), logger.debug()).
3. Obtain the logger using: logger = logging.getLogger(__name__)

Example:
    @log_call
    def my_function():
        logger = logging.getLogger(__name__)
        logger.debug("Additional debug information")
        # Function logic here


-----

All of the methods in this class are static and are designed to be used without instantiation.

List of Functions in RasExamples:
- get_example_projects()
- list_categories()
- list_projects()
- list_sciencebase_models()
- get_sciencebase_model_info()
- inspect_sciencebase_model()
- validate_sciencebase_model()
- download_sciencebase_model()
- organize_ebfe_model()
- extract_project()
- is_project_extracted()
- clean_projects_directory()

"""
from contextlib import contextmanager
import errno
import os
import sys
import tempfile
import threading
import time
import zipfile

# Download dependencies are optional; the core install has only h5py, numpy,
# and pandas. Extracting from an already-downloaded archive needs neither.
try:
    import requests
except ImportError:
    requests = None
try:
    from tqdm import tqdm
except ImportError:
    tqdm = None
import pandas as pd
from pathlib import Path
import shutil
from typing import Union, List, Optional
import csv
from datetime import datetime
import logging
import re
from ras_commander import get_logger
from ras_commander.LoggingConfig import log_call
from ras_commander.fast_hdf import release_native_sessions
from ras_commander.RasUtils import RasUtils

logger = get_logger(__name__)


_DOWNLOAD_EXTRA_HINT = 'pip install "ras-commander[full]"'
_EXAMPLE_DOWNLOAD_TIMEOUT = (10, 60)
_example_projects_lock = threading.RLock()


def _require_requests():
    """Return ``requests`` for downloads, or raise an actionable ImportError.

    The core ``ras-commander`` install includes only h5py, numpy, and pandas.
    Extracting a project from an already-downloaded example archive needs no
    extra package; downloading one needs ``requests``.
    """
    if requests is None:
        raise ImportError(
            "Downloading HEC-RAS example projects requires the 'requests' "
            "package, which the core ras-commander install does not include. "
            f"Install it with: {_DOWNLOAD_EXTRA_HINT} (or: pip install requests)"
        )
    return requests


def _is_example_archive(path: Path) -> bool:
    """Check the ZIP central directory without decompressing cached payloads."""
    try:
        with zipfile.ZipFile(path):
            return True
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError):
        return False


@contextmanager
def _example_archive_lock(archive_path: Path):
    """Serialize cache writers with an OS lock released on process exit."""
    # Keep the sidecar inode: another process may already be waiting on it.
    with archive_path.with_suffix(".zip.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _download_example_archive(url: str, archive_path: Path):
    """Download and check ZIP integrity before replacing the cache path."""
    descriptor, name = tempfile.mkstemp(
        prefix=f".{archive_path.name}.", suffix=".part", dir=archive_path.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as target:
            with requests.get(url, stream=True, timeout=_EXAMPLE_DOWNLOAD_TIMEOUT) as response:
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    target.write(chunk)
        with zipfile.ZipFile(temporary) as archive:
            bad_member = archive.testzip()
            if bad_member is not None:
                raise zipfile.BadZipFile(f"Downloaded example ZIP has a bad CRC: {bad_member}")
        os.replace(temporary, archive_path)
    finally:
        temporary.unlink(missing_ok=True)


class _NoProgress:
    """Stand-in for a tqdm progress bar when tqdm is not installed."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def update(self, n=1):
        return None


def _progress_bar(**kwargs):
    """Return a tqdm progress bar, or a no-op stand-in without tqdm."""
    if tqdm is None:
        return _NoProgress()
    return tqdm(**kwargs)


def _format_log_path(path: Union[str, Path]) -> str:
    """Return a compact path for INFO logs; keep absolute paths for DEBUG."""
    path = Path(path)
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except (OSError, RuntimeError, ValueError):
        return path.name


def _should_show_progress() -> bool:
    """Show progress bars only for interactive DEBUG sessions."""
    if not logger.isEnabledFor(logging.DEBUG):
        return False

    isatty = getattr(sys.stderr, "isatty", None)
    return bool(isatty and isatty())


def _get_user_data_dir() -> Path:
    """
    Get platform-appropriate user data directory for ras-commander.

    This function returns a user-writable directory for storing downloaded
    example projects and cache files, avoiding permission issues with
    system-wide package installations.

    Returns:
        Path: User data directory
            - Windows: %LOCALAPPDATA%/ras-commander (e.g., C:/Users/name/AppData/Local/ras-commander)
            - macOS: ~/Library/Application Support/ras-commander
            - Linux: ~/.local/share/ras-commander (XDG_DATA_HOME if set)
    """
    if sys.platform == 'win32':
        # Windows: Use LOCALAPPDATA
        base = os.environ.get('LOCALAPPDATA')
        if base:
            return Path(base) / 'ras-commander'
        # Fallback to user home
        return Path.home() / 'AppData' / 'Local' / 'ras-commander'
    elif sys.platform == 'darwin':
        # macOS: Use Application Support
        return Path.home() / 'Library' / 'Application Support' / 'ras-commander'
    else:
        # Linux/Unix: Use XDG_DATA_HOME or ~/.local/share
        xdg_data = os.environ.get('XDG_DATA_HOME')
        if xdg_data:
            return Path(xdg_data) / 'ras-commander'
        return Path.home() / '.local' / 'share' / 'ras-commander'

class RasExamples:
    """
    A class for quickly loading HEC-RAS example projects for testing and development of ras-commander.
    All methods are class methods, so no initialization is required.

    Storage Locations:
    - ZIP files and CSV cache: User data directory (writable without admin)
      - Windows: %LOCALAPPDATA%/ras-commander/examples
      - macOS: ~/Library/Application Support/ras-commander/examples
      - Linux: ~/.local/share/ras-commander/examples
    - Extracted projects: Current working directory / example_projects (or output_path)

    This design ensures RasExamples works in system-wide conda environments
    without requiring administrator privileges.
    """
    base_url = 'https://github.com/HydrologicEngineeringCenter/hec-downloads/releases/download/'
    valid_versions = [
            "7.0.2", "7.0", "6.6", "6.5", "6.4.1", "6.3.1", "6.3", "6.2", "6.1", "6.0",
            "5.0.7", "5.0.6", "5.0.5", "5.0.4", "5.0.3", "5.0.1", "5.0",
            "4.1", "4.0", "3.1.3", "3.1.2", "3.1.1", "3.0", "2.2"
        ]

    # Example-project assets HEC publishes on GitHub: version -> (release tag,
    # asset name). Earlier releases ship their examples only inside the
    # installer (Example Projects/Example_Projects.exe).
    _example_assets = {
        "6.1": ("1.0.21", "Example_Projects.zip"),
        "6.2": ("1.0.23", "HEC-RAS_62_Example_Projects.zip"),
        "6.3": ("1.0.25", "HEC-RAS_63_Example_Projects.zip"),
        "6.3.1": ("1.0.25", "HEC-RAS_63_Example_Projects.zip"),
        "6.4.1": ("1.0.28", "HEC-RAS_64_Example_Projects.zip"),
        "6.5": ("1.0.31", "Example_Projects_6_5.zip"),
        "6.6": ("1.0.33", "Example_Projects_6_6.zip"),
        "7.0": ("1.0.45", "Example_Projects_7_0.zip"),
        # Release 1.0.48 asset digest (GitHub):
        # sha256:5f6da1e2b718cb86cca35a18bc7ddd9f77be775ad6f706d4456fdf9db22411d0
        "7.0.2": ("1.0.48", "Example_Projects_7_0_2.zip"),
    }

    # User data directory for ZIP files and CSV cache (writable without admin)
    _user_data_dir = _get_user_data_dir() / 'examples'

    # Legacy directory (package location) - checked for backward compatibility
    _legacy_dir = Path(__file__).resolve().parent.parent / 'examples'

    # Active examples_dir points to user data directory (for ZIP/CSV storage)
    examples_dir = _user_data_dir

    # Default projects extraction directory
    # Note: Evaluated at import time. Use output_path parameter for different location.
    projects_dir = Path.cwd() / 'example_projects'

    # CSV cache file in user data directory
    csv_file_path = _user_data_dir / 'example_projects.csv'
    
    # Special projects that are not in the main zip file
    SPECIAL_PROJECTS = {
        'NewOrleansMetro': 'https://www.hec.usace.army.mil/confluence/rasdocs/hgt/files/latest/299502039/299502111/1/1747692522764/NewOrleansMetroPipesExample.zip',
        'BeaverLake': 'https://www.hec.usace.army.mil/confluence/rasdocs/hgt/files/latest/299501780/299502090/1/1747692179014/BeaverLake-SWMM-Import-Solution.zip',
        'Klawitter': 'https://www.hec.usace.army.mil/confluence/download/attachments/276988362/Klawitter_2D_Tutorial.zip?version=1&modificationDate=1740180410184&api=v2',
        'AustinBayouSH35Firehose': (
            'https://drive.usercontent.google.com/download?'
            'id=1xwmNVm_TyW1AWxznf6QzQPMtRHMz3qWv&export=download&confirm=t'
        ),
    }

    _folder_df = None
    _zip_file_path = None

    def __init__(self):
        """Initialize RasExamples and ensure data is loaded"""
        self._ensure_initialized()

    @property
    def folder_df(self):
        """Access the folder DataFrame"""
        self._ensure_initialized()
        return self._folder_df

    def _ensure_initialized(self):
        """Ensure the class is initialized with required data"""
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        if self._folder_df is None:
            self._load_project_data()

    def _load_project_data(self):
        """Load project data from CSV if up-to-date, otherwise extract from zip."""
        logger.debug("Loading project data")
        self._find_zip_file()
        
        if not self._zip_file_path:
            logger.debug("No example projects zip file found. Downloading...")
            self.get_example_projects()

        try:
            zip_modified_time = os.path.getmtime(self._zip_file_path)
        except FileNotFoundError:
            logger.error(f"Zip file not found at {self._zip_file_path}.")
            return

        if self.csv_file_path.exists():
            csv_modified_time = os.path.getmtime(self.csv_file_path)

            if csv_modified_time >= zip_modified_time:
                logger.debug("Loading project data from CSV...")
                try:
                    self._folder_df = pd.read_csv(self.csv_file_path)
                    logger.debug(f"Loaded {len(self._folder_df)} projects from CSV.")
                    return
                except Exception as e:
                    logger.error(f"Failed to read CSV file: {e}")
                    self._folder_df = None

        logger.debug("Extracting folder structure from zip file...")
        self._extract_folder_structure()
        self._save_to_csv()

    @classmethod
    @log_call(logger)
    def extract_project(cls, project_names: Union[str, List[str]], output_path: Union[str, Path] = None, suffix: Optional[str] = None) -> Union[Path, List[Path]]:
        """Extract one or more specific HEC-RAS projects from the zip file.

        Args:
            project_names: Single project name as string or list of project names
            output_path: Optional path where the project folder will be placed.
                        Can be a relative path (creates subfolder in current directory)
                        or an absolute path. If None, uses default 'example_projects' folder.
            suffix: Optional suffix to append to folder name using format "{project_name}_{suffix}".
                   If None (default), uses original project name.
                   Useful for extracting the same project multiple times with different configurations.
                   Suffix is sanitized to remove special characters.
                   Example: suffix="aep_30yr" with project "Davis" → "Davis_aep_30yr"

        Returns:
            Path: Single Path object if one project extracted
            List[Path]: List of Path objects if multiple projects extracted
        """
        logger.debug(f"Extracting projects: {project_names}")
        
        # Initialize if needed
        with _example_projects_lock:
            if cls._folder_df is None:
                cls._find_zip_file()
                if not cls._zip_file_path:
                    logger.debug("No example projects zip file found. Downloading...")
                    cls.get_example_projects()
                cls._load_project_data()
        
        if isinstance(project_names, str):
            project_names = [project_names]

        # Determine the output directory
        if output_path is None:
            # Use default 'example_projects' folder
            base_output_path = cls.projects_dir
        else:
            # Convert to Path object
            base_output_path = Path(output_path)
            # If relative path, make it relative to current working directory
            if not base_output_path.is_absolute():
                base_output_path = Path.cwd() / base_output_path
            # Create the directory if it doesn't exist
            base_output_path.mkdir(parents=True, exist_ok=True)

        extracted_paths = []

        for project_name in project_names:
            # Compute final folder name with optional suffix
            folder_name = cls._get_folder_name(project_name, suffix)

            # Check if this is a special project
            if project_name in cls.SPECIAL_PROJECTS:
                try:
                    special_path = cls._extract_special_project(project_name, base_output_path, suffix)
                    extracted_paths.append(special_path)
                    continue
                except Exception as e:
                    logger.debug(
                        "Special project '%s' extraction failed after detailed error logging: %s",
                        project_name,
                        e,
                    )
                    continue

            # Regular project extraction logic
            logger.debug("----- RasExamples Extracting Project -----")
            logger.debug(f"Extracting project '{project_name}'" + (f" as '{folder_name}'" if suffix else ""))
            project_path = base_output_path
            final_folder_path = project_path / folder_name

            if final_folder_path.exists():
                logger.debug(f"Folder '{folder_name}' already exists. Deleting existing folder...")
                try:
                    if not RasUtils.remove_with_retry(final_folder_path, ras_object=None):
                        raise PermissionError(f"Unable to remove existing folder: {final_folder_path}")
                    logger.debug(f"Existing folder '{folder_name}' has been deleted.")
                except Exception as e:
                    raise RuntimeError(
                        f"Cannot extract project '{project_name}': failed to delete existing "
                        f"folder '{folder_name}'. A file may be locked by another process. "
                        f"Close any running HEC-RAS instances and retry. Error: {e}"
                    ) from e

            project_info = cls._folder_df[cls._folder_df['Project'] == project_name]
            if project_info.empty:
                error_msg = f"Project '{project_name}' not found in the zip file."
                logger.error(error_msg)
                raise ValueError(error_msg)

            try:
                with zipfile.ZipFile(cls._zip_file_path, 'r') as zip_ref:
                    names = zip_ref.namelist()
                    offset = cls._archive_root_offset(names)
                    for file in names:
                        parts = Path(file).parts[offset:]
                        if len(parts) > 1 and parts[1] == project_name:
                            # Build path relative to the original project name
                            original_relative = Path(*parts[1:])
                            # Replace original project name with folder_name in the path
                            if len(original_relative.parts) > 0:
                                new_relative = Path(folder_name) / Path(*original_relative.parts[1:]) if len(original_relative.parts) > 1 else Path(folder_name)
                            else:
                                new_relative = Path(folder_name)
                            extract_path = project_path / new_relative
                            if file.endswith('/'):
                                extract_path.mkdir(parents=True, exist_ok=True)
                            else:
                                extract_path.parent.mkdir(parents=True, exist_ok=True)
                                with zip_ref.open(file) as source, open(extract_path, "wb") as target:
                                    shutil.copyfileobj(source, target)

                logger.info(
                    "Successfully extracted project '%s' to %s",
                    project_name,
                    _format_log_path(final_folder_path),
                )
                logger.debug("Full extracted project path: %s", final_folder_path)
                extracted_paths.append(final_folder_path)
            except Exception as e:
                logger.error(
                    "An error occurred while extracting project '%s' to %s: %s",
                    project_name,
                    final_folder_path,
                    e,
                )

        # Return single path if only one project was extracted, otherwise return list
        if not extracted_paths:
            raise RuntimeError(
                f"Failed to extract any projects from: {project_names}. "
                f"Check log output above for details."
            )
        return extracted_paths[0] if len(project_names) == 1 else extracted_paths

    @classmethod
    def _find_zip_file(cls):
        """
        Locate an example ZIP with a readable central directory.

        Checks multiple locations in order:
        1. User data directory (primary location for new downloads)
        2. Legacy package directory (backward compatibility for existing installations)

        This allows users with existing ZIP files in the old location to continue
        using them without re-downloading.
        """
        # Directories to search (order matters - user data first, then legacy)
        search_dirs = [cls._user_data_dir, cls._legacy_dir]

        for search_dir in search_dirs:
            if not search_dir.exists():
                continue

            for version in cls.valid_versions:
                potential_zip = search_dir / f"Example_Projects_{version.replace('.', '_')}.zip"
                if _is_example_archive(potential_zip):
                    cls._zip_file_path = potential_zip
                    if search_dir == cls._legacy_dir:
                        logger.debug(f"Found zip file in legacy location: {cls._zip_file_path}")
                        logger.debug("Note: Future downloads will use user data directory.")
                    else:
                        logger.debug(f"Found zip file: {cls._zip_file_path}")
                    return

        cls._zip_file_path = None
        logger.debug("No existing example projects zip file found.")

    @classmethod
    @log_call(logger)
    def get_example_projects(cls, version_number='7.0'):
        """
        Download and index HEC-RAS example projects for a specified version.

        Concurrent callers wait for the cache writer. Downloads are checked for
        ZIP integrity and moved into the cache only after the transfer closes.
        Connection and read inactivity timeouts are 10 and 60 seconds. Calls
        within one process serialize selection of the shared active catalog;
        the last selected catalog remains active after the call returns.
        An interrupted transfer can be retried without reusing a partial ZIP.
        The lock sidecar is retained. Forced process termination can leave an
        ignored temporary ``.part`` file, but releases the OS lock.

        Downloads the ZIP file to the user data directory, which is writable
        without administrator privileges:
        - Windows: %LOCALAPPDATA%/ras-commander/examples
        - macOS: ~/Library/Application Support/ras-commander/examples
        - Linux: ~/.local/share/ras-commander/examples

        Args:
            version_number (str): HEC-RAS version (default: '7.0')

        Returns:
            Path: Directory where projects will be extracted

        Raises:
            ValueError: If the version has no supported example download.
            ImportError: If a download needs the optional requests package.
            FileNotFoundError: If the cache directory is a dangling link.
            OSError: If the cache cannot be locked or written.
            requests.exceptions.RequestException: If an HTTP request fails.
            zipfile.BadZipFile: If the downloaded ZIP fails integrity checks.
        """
        with _example_projects_lock:
            return cls._get_example_projects(version_number)

    @classmethod
    def _get_example_projects(cls, version_number):
        """Download and select a catalog while holding the process-local lock."""
        logger.debug(f"Getting example projects for version {version_number}")
        if version_number not in cls.valid_versions:
            error_msg = f"Invalid version number. Valid versions are: {', '.join(cls.valid_versions)}"
            logger.error(error_msg)
            raise ValueError(error_msg)

        if version_number not in cls._example_assets:
            raise ValueError(
                f"HEC does not publish a separate example-project download for HEC-RAS "
                f"{version_number}; its examples ship inside the installer "
                f"(Example Projects/Example_Projects.exe). Hosted versions: "
                f"{', '.join(cls._example_assets)}"
            )
        release_tag, asset = cls._example_assets[version_number]
        zip_url = f"{cls.base_url}{release_tag}/{asset}"

        # Create user data directory for ZIP storage (writable without admin)
        try:
            cls._user_data_dir.mkdir(parents=True, exist_ok=True)
            logger.debug(f"Using user data directory: {cls._user_data_dir}")
        except FileExistsError as exc:
            if not cls._user_data_dir.exists():
                try:
                    target = cls._user_data_dir.readlink()
                except OSError:
                    pass  # Preserve the original error for non-link obstructions.
                else:
                    raise FileNotFoundError(
                        f"Example projects cache directory is a dangling link: "
                        f"{cls._user_data_dir} -> {target}. "
                        "Restore the target directory, or remove only the link "
                        "and retry."
                    ) from exc
            raise
        except PermissionError as e:
            # This should not happen with user data directory, but handle gracefully
            logger.error(f"Cannot create user data directory {cls._user_data_dir}: {e}")
            logger.error("Please check your system permissions or set RasExamples._user_data_dir manually.")
            raise

        cls._zip_file_path = cls._user_data_dir / f"Example_Projects_{version_number.replace('.', '_')}.zip"

        if _is_example_archive(cls._zip_file_path):
            logger.debug("HEC-RAS Example Projects zip file already exists. Skipping download.")
            cls._load_project_data()
            return cls.projects_dir

        with _example_archive_lock(cls._zip_file_path):
            # Recheck after waiting: the preceding writer may have filled the cache.
            if not _is_example_archive(cls._zip_file_path):
                logger.info(
                    "Downloading HEC-RAS example projects for version %s (over 400 MB; may take a few minutes).",
                    version_number,
                )
                logger.debug("Example projects download URL: %s", zip_url)
                logger.debug("Saving example projects zip to: %s", cls._zip_file_path)
                _require_requests()
                try:
                    _download_example_archive(zip_url, cls._zip_file_path)
                    logger.info("Downloaded HEC-RAS example projects for version %s", version_number)
                    logger.debug("Downloaded example projects zip to: %s", cls._zip_file_path)
                except requests.exceptions.RequestException as e:
                    logger.error(
                        "Failed to download HEC-RAS example projects version %s "
                        "from %s to %s: %s",
                        version_number,
                        zip_url,
                        cls._zip_file_path,
                        e,
                    )
                    raise
            else:
                logger.debug("HEC-RAS Example Projects zip file already exists. Skipping download.")

            cls._load_project_data()
        return cls.projects_dir

    @classmethod
    def _load_project_data(cls):
        """Validate the CSV against the selected ZIP's central-directory index.

        A newer CSV may belong to a different archive or an obsolete index. ZIP
        timestamps alone cannot establish cache identity. Listing the directory
        does not extract model files or read their payloads.
        """
        if cls._zip_file_path is None or not Path(cls._zip_file_path).is_file():
            logger.error("Example project ZIP not found: %s", cls._zip_file_path)
            return
        cached = None
        if cls.csv_file_path.exists():
            try:
                cached = pd.read_csv(cls.csv_file_path, dtype=str, keep_default_na=False)
            except Exception as exc:
                logger.debug("Refreshing unreadable example index: %s", exc)
        cls._extract_folder_structure()
        if cls._folder_df is not None and (
            cached is None
            or cls._folder_df.to_dict('records') != cached.to_dict('records')
        ):
            cls._save_to_csv()

    @staticmethod
    def _archive_root_offset(names: List[str]) -> int:
        """Return 1 when the archive wraps its categories in one folder, else 0.

        HEC archives through 7.0 put category folders at the root, so project
        files sit at ``Category/Project/file``. The 7.0.2 archive wraps them in
        ``7.0.2 Examples/``, so every file is at least four levels deep.
        """
        roots = {Path(name).parts[0] for name in names if Path(name).parts}
        if len(roots) != 1:
            return 0
        file_depths = [
            len(Path(name).parts) for name in names if not name.endswith("/")
        ]
        return 1 if file_depths and min(file_depths) >= 4 else 0

    @classmethod
    def _extract_folder_structure(cls):
        """
        Extract folder structure from the zip file.

        Populates folder_df with category and project information.
        """
        folder_data = []
        try:
            with zipfile.ZipFile(cls._zip_file_path, 'r') as zip_ref:
                names = zip_ref.namelist()
                offset = cls._archive_root_offset(names)
                for file in names:
                    parts = Path(file).parts[offset:]
                    if len(parts) > 1:
                        folder_data.append({
                            'Category': parts[0],
                            'Project': parts[1]
                        })
        
            cls._folder_df = pd.DataFrame(folder_data).drop_duplicates()
            logger.debug(f"Extracted {len(cls._folder_df)} projects.")
            logger.debug(f"folder_df:\n{cls._folder_df}")
        except zipfile.BadZipFile:
            logger.error(f"The file {cls._zip_file_path} is not a valid zip file.")
            cls._folder_df = pd.DataFrame(columns=['Category', 'Project'])
        except Exception as e:
            logger.error(
                "An error occurred while extracting the folder structure from %s: %s",
                cls._zip_file_path,
                e,
            )
            cls._folder_df = pd.DataFrame(columns=['Category', 'Project'])

    @classmethod
    def _save_to_csv(cls):
        """Save the extracted folder structure to CSV file in user data directory."""
        if cls._folder_df is not None and not cls._folder_df.empty:
            try:
                # Ensure parent directory exists
                cls.csv_file_path.parent.mkdir(parents=True, exist_ok=True)
                cls._folder_df.to_csv(cls.csv_file_path, index=False)
                logger.debug(f"Saved project data to {cls.csv_file_path}")
            except Exception as e:
                logger.error("Failed to save project data to CSV %s: %s", cls.csv_file_path, e)
        else:
            logger.warning("No folder data to save to CSV.")

    @classmethod
    @log_call(logger)
    def list_categories(cls):
        """
        List all categories of example projects.
        """
        if cls._folder_df is None or 'Category' not in cls._folder_df.columns:
            logger.warning("No categories available. Make sure the zip file is properly loaded.")
            return []
        categories = cls._folder_df['Category'].unique()
        logger.debug(f"Available categories: {', '.join(categories)}")
        return categories.tolist()

    @classmethod
    @log_call(logger)
    def list_projects(cls, category=None):
        """
        List all projects or projects in a specific category.
        
        Note: Special projects are also available but not listed in categories as they
        are downloaded separately.
        """
        if cls._folder_df is None:
            logger.warning("No projects available. Make sure the zip file is properly loaded.")
            return []
        if category:
            projects = cls._folder_df[cls._folder_df['Category'] == category]['Project'].unique()
            logger.debug(f"Projects in category '{category}': {', '.join(projects)}")
        else:
            projects = cls._folder_df['Project'].unique()
            # Add special projects to the list
            all_projects = list(projects) + list(cls.SPECIAL_PROJECTS.keys())
            logger.debug(f"All available projects: {', '.join(all_projects)}")
            return all_projects
        return projects.tolist()

    @classmethod
    @log_call(logger)
    def list_sciencebase_models(cls):
        """List validated HEC-RAS archives in the ScienceBase catalog.

        This catalog is intentionally separate from :meth:`list_projects`.
        It returns archives explicitly promoted as runnable after portable-path
        inspection. Promotion normally follows a fresh verified compute; any
        curator-accepted exception retains its incomplete-compute evidence in
        the returned metadata. Candidate and rejected releases remain available
        only through the lower-level curator API.

        Returns:
            list[ModelMetadata]: Records from the reviewed ScienceBase
                registry. No network request or large download is performed.
        """
        from ras_commander.sources.federal.usgs_sciencebase import UsgsScienceBase

        return UsgsScienceBase.list_catalog_models(validated_only=True)

    @classmethod
    @log_call(logger)
    def get_sciencebase_model_info(cls, model_key: str) -> dict:
        """Return registry metadata for a ScienceBase model slug or alias."""
        from ras_commander.sources.federal.usgs_sciencebase import UsgsScienceBase

        return UsgsScienceBase.get_model_info(model_key)

    @classmethod
    @log_call(logger)
    def inspect_sciencebase_model(
        cls,
        model_key: str,
        base_dir: Union[str, Path],
        *,
        project_file: Union[str, Path, None] = None,
        ras_version: Optional[str] = None,
    ) -> dict:
        """Inspect a local ScienceBase candidate before promotion."""
        from ras_commander.sources.federal.usgs_sciencebase import UsgsScienceBase

        return UsgsScienceBase.inspect_local_model(
            model_key,
            Path(base_dir),
            project_file=Path(project_file) if project_file is not None else None,
            ras_version=ras_version,
        )

    @classmethod
    @log_call(logger)
    def validate_sciencebase_model(
        cls,
        model_key: str,
        base_dir: Union[str, Path],
        plan_number: str,
        output_dir: Union[str, Path],
        *,
        project_file: Union[str, Path, None] = None,
        ras_version: Optional[str] = None,
        num_cores: int = 4,
    ) -> dict:
        """Run a fresh verified plan and return its promotion report."""
        from ras_commander.sources.federal.usgs_sciencebase import UsgsScienceBase

        return UsgsScienceBase.run_validation_plan(
            model_key,
            Path(base_dir),
            plan_number,
            Path(output_dir),
            project_file=Path(project_file) if project_file is not None else None,
            ras_version=ras_version,
            num_cores=num_cores,
        )

    @classmethod
    @log_call(logger)
    def download_sciencebase_model(
        cls,
        model_key: str,
        output_path: Union[str, Path] = None,
        required_only: bool = False,
        extract: bool = True,
        show_progress: bool = False,
        signed_download_urls: Optional[dict[str, str]] = None,
    ) -> Path:
        """Download a reviewed ScienceBase archive through ``RasExamples``.

        Archives are stored below ``output_path/<model-slug>``. If
        ``output_path`` is omitted, :attr:`projects_dir` is used. ScienceBase
        routes some large S3-backed archives through a public browser CAPTCHA;
        no ScienceBase account is required. For those entries this method
        raises an ``ScienceBaseInteractiveDownloadRequired`` message containing
        the official CAPTCHA page and exact placement path unless a temporary
        URL is supplied through ``signed_download_urls``.

        Args:
            model_key: Registry slug, common alias, or DOI suffix.
            output_path: Parent directory for the downloaded model folder.
            required_only: Skip optional metadata and result products.
            extract: Extract ZIP archives after download.
            show_progress: Display download progress when true.
            signed_download_urls: Optional mapping of attachment filename to a
                temporary URL issued by ScienceBase after its public CAPTCHA.

        Returns:
            Path to the ScienceBase model directory.
        """
        from ras_commander.sources.federal.usgs_sciencebase import UsgsScienceBase

        base_output_path = cls.projects_dir if output_path is None else Path(output_path)
        if not base_output_path.is_absolute():
            base_output_path = Path.cwd() / base_output_path
        base_output_path.mkdir(parents=True, exist_ok=True)

        info = UsgsScienceBase.get_model_info(model_key)
        if not info.get("runnable", False):
            raise RuntimeError(
                f"ScienceBase archive '{model_key}' has not been promoted to "
                "RasExamples. It must pass portable-path inspection and receive "
                "explicit promotion after a verified compute or documented "
                "curator acceptance. Use UsgsScienceBase directly for curator "
                "download and validation."
            )

        return UsgsScienceBase.download_model(
            model_key,
            base_output_path,
            required_only=required_only,
            extract=extract,
            show_progress=show_progress,
            signed_download_urls=signed_download_urls,
        )

    @classmethod
    @log_call(logger)
    def organize_ebfe_model(
        cls,
        model_key: str,
        output_path: Union[str, Path, None] = None,
        *,
        downloaded_folder: Union[str, Path, None] = None,
        **kwargs,
    ) -> Path:
        """Organize a public FEMA eBFE/BLE delivery through its source adapter.

        This convenience method is deliberately separate from
        :meth:`extract_project`: ``extract_project`` remains limited to the
        official HEC example release archive. ``output_path`` is the parent
        directory; the eBFE registry selects the model-specific output name.
        """
        from ras_commander.sources.federal.ebfe_models import RasEbfeModels

        output_root = cls.projects_dir if output_path is None else Path(output_path)
        if not output_root.is_absolute():
            output_root = Path.cwd() / output_root
        return RasEbfeModels.organize_model(
            model_key,
            output_root=output_root,
            downloaded_folder=(
                Path(downloaded_folder) if downloaded_folder is not None else None
            ),
            **kwargs,
        )

    @classmethod
    @log_call(logger)
    def is_project_extracted(cls, project_name):
        """
        Check if a specific project is already extracted.
        """
        project_path = cls.projects_dir / project_name
        is_extracted = project_path.exists()
        logger.debug(f"Project '{project_name}' extracted: {is_extracted}")
        return is_extracted

    @classmethod
    @log_call(logger)
    def clean_projects_directory(cls):
        """Remove all extracted projects from the example_projects directory."""
        logger.debug(f"Cleaning projects directory: {cls.projects_dir}")
        if cls.projects_dir.exists():
            try:
                release_native_sessions(cls.projects_dir)
                shutil.rmtree(cls.projects_dir)
                logger.debug("All projects have been removed.")
            except Exception as e:
                logger.error("Failed to remove projects directory %s: %s", cls.projects_dir, e)
        else:
            logger.debug("Projects directory does not exist.")
        cls.projects_dir.mkdir(parents=True, exist_ok=True)
        logger.debug("Projects directory cleaned and recreated.")

    @classmethod
    def download_fema_ble_model(cls, huc8, output_dir=None):
        """
        Download a FEMA Base Level Engineering (BLE) model for a given HUC8.

        Args:
            huc8 (str): The 8-digit Hydrologic Unit Code (HUC) for the desired watershed.
            output_dir (str, optional): The directory to save the downloaded files. If None, uses the current working directory.

        Returns:
            str: The path to the downloaded and extracted model directory.

        Note:
            This method downloads the BLE model from the FEMA website and extracts it to the specified directory.
        """
        # Method implementation...

    @classmethod
    def _make_safe_folder_name(cls, name: str) -> str:
        """
        Convert a string to a safe folder name by replacing unsafe characters with underscores.
        """
        safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', name)
        logger.debug(f"Converted '{name}' to safe folder name '{safe_name}'")
        return safe_name

    @classmethod
    def _get_folder_name(cls, project_name: str, suffix: str = None) -> str:
        """
        Compute the folder name for project extraction.

        Args:
            project_name: Original project name from zip
            suffix: Optional suffix to append

        Returns:
            Final folder name: "{project_name}" if suffix is None,
            else "{project_name}_{sanitized_suffix}"
        """
        if suffix is None:
            return project_name

        safe_suffix = cls._make_safe_folder_name(suffix)
        return f"{project_name}_{safe_suffix}"

    @classmethod
    def _download_file_with_progress(cls, url: str, dest_folder: Path, file_size: int) -> Path:
        """
        Download a file from a URL to a specified destination folder with progress bar.
        """
        local_filename = dest_folder / url.split('/')[-1]
        _require_requests()
        try:
            with requests.get(url, stream=True) as r:
                r.raise_for_status()
                with open(local_filename, 'wb') as f, _progress_bar(
                    desc=local_filename.name,
                    total=file_size,
                    unit='iB',
                    unit_scale=True,
                    unit_divisor=1024,
                    leave=False,
                    disable=not _should_show_progress(),
                ) as progress_bar:
                    for chunk in r.iter_content(chunk_size=8192):
                        size = f.write(chunk)
                        progress_bar.update(size)
            logger.debug("Successfully downloaded %s", local_filename.name)
            logger.debug("Downloaded %s to %s", url, local_filename)
            return local_filename
        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed for {url}: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to write file {local_filename}: {e}")
            raise

    @classmethod
    def _convert_size_to_bytes(cls, size_str: str) -> int:
        """
        Convert a human-readable file size to bytes.
        """
        units = {'B': 1, 'KB': 1024, 'MB': 1024**2, 'GB': 1024**3, 'TB': 1024**4}
        size_str = size_str.upper().replace(' ', '')
        if not re.match(r'^\d+(\.\d+)?[BKMGT]B?$', size_str):
            raise ValueError(f"Invalid size string: {size_str}")
        
        number, unit = float(re.findall(r'[\d\.]+', size_str)[0]), re.findall(r'[BKMGT]B?', size_str)[0]
        return int(number * units[unit])

    @classmethod
    def _extract_special_project(cls, project_name: str, output_path: Path = None, suffix: Optional[str] = None) -> Path:
        """
        Download and extract special projects that are not in the main zip file.

        Args:
            project_name: Name of a registered special project.
            output_path: Base output directory path. If None, uses cls.projects_dir
            suffix: Optional suffix to append to folder name using format "{project_name}_{suffix}".

        Returns:
            Path: Path to the extracted project directory

        Raises:
            ValueError: If the project is not a recognized special project
        """
        if project_name not in cls.SPECIAL_PROJECTS:
            raise ValueError(f"'{project_name}' is not a recognized special project")

        # Compute final folder name with optional suffix
        folder_name = cls._get_folder_name(project_name, suffix)

        logger.debug(f"----- RasExamples Extracting Special Project -----")
        logger.debug(f"Extracting special project '{project_name}'" + (f" as '{folder_name}'" if suffix else ""))

        # Use provided output_path or default
        base_path = output_path if output_path else cls.projects_dir

        # Create the project directory with suffix-aware folder name
        project_path = base_path / folder_name

        # Check if already exists
        if project_path.exists():
            logger.debug(f"Folder '{folder_name}' already exists. Deleting existing folder...")
            try:
                release_native_sessions(project_path)
                shutil.rmtree(project_path)
                logger.debug(f"Existing folder '{folder_name}' has been deleted.")
            except Exception as e:
                logger.error(
                    "Failed to delete existing special project folder '%s' at %s: %s",
                    folder_name,
                    project_path,
                    e,
                )
                raise

        # Create the project directory
        project_path.mkdir(parents=True, exist_ok=True)

        # Download the zip file
        url = cls.SPECIAL_PROJECTS[project_name]
        zip_file_path = base_path / f"{folder_name}_temp.zip"
        
        logger.info("Downloading special project '%s'...", project_name)
        logger.debug("Special project download URL: %s", url)
        
        _require_requests()
        try:
            response = requests.get(url, stream=True, timeout=300)
            response.raise_for_status()
            
            # Get total file size if available
            total_size = int(response.headers.get('content-length', 0))
            
            # Download with progress bar
            with open(zip_file_path, 'wb') as file:
                if total_size > 0:
                    with _progress_bar(
                        desc=f"Downloading {project_name}",
                        total=total_size,
                        unit='iB',
                        unit_scale=True,
                        unit_divisor=1024,
                        leave=False,
                        disable=not _should_show_progress(),
                    ) as progress_bar:
                        for chunk in response.iter_content(chunk_size=8192):
                            size = file.write(chunk)
                            progress_bar.update(size)
                else:
                    # No content length, download without progress bar
                    for chunk in response.iter_content(chunk_size=8192):
                        file.write(chunk)
            
            logger.debug("Downloaded special project zip file to %s", zip_file_path)
            
        except requests.exceptions.RequestException as e:
            logger.error(
                "Failed to download special project '%s' from %s to %s: %s",
                project_name,
                url,
                zip_file_path,
                e,
            )
            if zip_file_path.exists():
                zip_file_path.unlink()
            raise
        
        # Extract the zip file directly to the project directory
        try:
            with zipfile.ZipFile(zip_file_path, 'r') as zip_ref:
                # Extract directly to the project directory (no internal folder structure)
                zip_ref.extractall(project_path)
            logger.info(
                "Successfully extracted special project '%s' to %s",
                project_name,
                _format_log_path(project_path),
            )
            logger.debug("Full extracted special project path: %s", project_path)
            
        except Exception as e:
            logger.error(
                "Failed to extract special project '%s' from %s to %s: %s",
                project_name,
                zip_file_path,
                project_path,
                e,
            )
            if project_path.exists():
                release_native_sessions(project_path)
                shutil.rmtree(project_path)
            raise
        finally:
            # Clean up the temporary zip file
            if zip_file_path.exists():
                zip_file_path.unlink()
                logger.debug(f"Removed temporary zip file: {zip_file_path}")
        
        return project_path
