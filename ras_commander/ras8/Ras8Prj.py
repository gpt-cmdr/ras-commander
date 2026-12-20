"""Read a Ras8 project folder.

EXPERIMENTAL: the Ras8 API is subject to change without notice or backwards
compatibility and always tracks the latest Ras8 beta
(``Ras8Install.SUPPORTED_BUILD``).

A Ras8 project is one ``<name>.ras`` XML file per folder plus HDF5
component files in fixed subfolders::

    <project>/<name>.ras
    <project>/Geometries/<geometry>.h5
    <project>/Plans/<plan>.h5
    <project>/Plans/<plan>/<plan>.r2r.h5     (ready-to-run, from ``plan prepare``)
    <project>/Boundary Conditions/<bc>.h5
    <project>/Results/<plan>.h5, "<plan> (Result).h5", or "<plan> (N).h5"
    <project>/Terrains/<terrain>.h5          (plus its source .tif inputs)
    <project>/Surface Layers/<layer>.h5      (Manning's n, classification)

The ``.ras`` file records the projection, description, default terrain, and
only the *non-default* associations (plan -> geometry/boundary conditions;
geometry -> terrain/Manning's n layer). This reader parses that file and
inventories the ``.h5`` layers without HEC software. HEC has not published
a schema; the layout was confirmed on HEC's sample projects with the
supported build. ``Ras8Cli.project_info`` returns Ras8's own view.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Union

import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger

logger = get_logger(__name__)

PROJECT_EXTENSION = ".ras"

COMPONENT_FOLDERS: Dict[str, str] = {
    "geometry": "Geometries",
    "plan": "Plans",
    "boundary_condition": "Boundary Conditions",
    "result": "Results",
    "terrain": "Terrains",
    "surface_layer": "Surface Layers",
}

FILES_COLUMNS = ["kind", "name", "path", "size_bytes", "mtime"]

PLAN_COLUMNS = [
    "plan_name",
    "plan_file",
    "geometry_name",
    "boundary_condition_name",
    "geometry_file",
    "boundary_condition_file",
    "ready_to_run_file",
    "ready_to_run_exists",
    "result_files",
]

GEOMETRY_COLUMNS = ["geometry_name", "geometry_file", "terrain_name", "n_value_layer_name"]


def _frame(rows: List[dict], columns: List[str], typed: Optional[Dict[str, str]] = None) -> pd.DataFrame:
    """Build an object-dtype frame so text columns keep ``None`` under pandas 2 and 3."""
    frame = pd.DataFrame(rows, columns=columns, dtype=object)
    return frame.astype(typed) if typed else frame


def _child(element: ET.Element, name: str) -> Optional[ET.Element]:
    """Case-insensitive direct child lookup, matching HEC's ``RoughlyEquals``."""
    lowered = name.lower()
    for child in element:
        if child.tag.lower() == lowered:
            return child
    return None


def _children(element: Optional[ET.Element], name: str) -> List[ET.Element]:
    if element is None:
        return []
    lowered = name.lower()
    return [child for child in element if child.tag.lower() == lowered]


class Ras8Prj:
    """Project object for one Ras8 project folder, the Ras8 counterpart of ``RasPrj``.

    Create it with :func:`init_ras8_project`. Like ``RasPrj``, it exposes
    ``project_folder``, ``project_name``, ``prj_file`` (here the ``.ras``
    file), ``plan_df``, and ``geom_df``, plus ``files_df`` and
    ``ras8_exe_path`` for ``Ras8Cli`` calls that pass ``ras_object``.

    Example:
        >>> ras8 = init_ras8_project("C:/models/Tabletop")
        >>> ras8.plan_df[["plan_name", "geometry_name", "ready_to_run_exists"]]
    """

    def __init__(self):
        self.initialized = False
        self.project_folder: Optional[Path] = None
        self.prj_file: Optional[Path] = None
        self.project_name: Optional[str] = None
        self.ras8_exe_path: Optional[Path] = None
        self.description: Optional[str] = None
        self.projection_type: Optional[str] = None
        self.projection: Optional[str] = None
        self.default_terrain: Optional[str] = None
        self.plan_associations: Dict[str, Dict[str, str]] = {}
        self.geometry_associations: Dict[str, Dict[str, str]] = {}
        self.files_df = _frame([], FILES_COLUMNS)
        self.plan_df = _frame([], PLAN_COLUMNS)
        self.geom_df = _frame([], GEOMETRY_COLUMNS)

    @log_call
    def initialize(
        self,
        project_folder: Union[str, Path],
        ras8_exe_path: Optional[Union[str, Path]] = None,
        prj_file: Optional[Union[str, Path]] = None,
    ) -> "Ras8Prj":
        """Load a project. External callers should use :func:`init_ras8_project`.

        Args:
            project_folder: Project folder (or the ``.ras`` file itself).
            ras8_exe_path: Resolved Ras8 ``ras.exe``; None leaves CLI
                resolution to ``Ras8Install`` at call time.
            prj_file: Explicit ``.ras`` file when the folder is ambiguous.
        """
        prj_path = self.find_ras8_prj(prj_file or project_folder)
        # From here a failure leaves the object uninitialized, not half-loaded.
        self.initialized = False
        self.files_df = _frame([], FILES_COLUMNS)
        self.plan_df = _frame([], PLAN_COLUMNS)
        self.geom_df = _frame([], GEOMETRY_COLUMNS)
        self._reset_project_xml()
        self.prj_file = prj_path
        self.project_folder = self.prj_file.parent
        self.project_name = self.prj_file.stem
        self.ras8_exe_path = Path(ras8_exe_path) if ras8_exe_path else None
        self._parse_project_xml()
        self._load_project_data()
        self.initialized = True
        return self

    def check_initialized(self) -> None:
        """Raise RuntimeError when the project has not been initialized."""
        if not self.initialized:
            raise RuntimeError("Ras8 project not initialized. Call init_ras8_project() first.")

    @staticmethod
    def find_ras8_prj(project: Union[str, Path]) -> Path:
        """Resolve a ``.ras`` file from a file path or its folder.

        Raises:
            FileNotFoundError: Path missing or folder has no ``.ras`` file.
            ValueError: Folder has more than one ``.ras`` file (Ras8
                allows one project per folder).
        """
        path = Path(project)
        if path.is_file():
            if path.suffix.lower() != PROJECT_EXTENSION:
                raise ValueError(f"Expected a {PROJECT_EXTENSION} project file: {path}")
            return path
        if not path.is_dir():
            raise FileNotFoundError(f"Ras8 project not found: {path}")
        matches = sorted(path.glob(f"*{PROJECT_EXTENSION}"))
        if not matches:
            raise FileNotFoundError(f"No {PROJECT_EXTENSION} project file in {path}")
        if len(matches) > 1:
            raise ValueError(f"More than one {PROJECT_EXTENSION} file in {path}: {[m.name for m in matches]}")
        return matches[0]

    def _reset_project_xml(self) -> None:
        """Clear every attribute read from the ``.ras`` file; its elements are optional."""
        self.description = None
        self.projection_type = None
        self.projection = None
        self.default_terrain = None
        self.plan_associations = {}
        self.geometry_associations = {}

    def _parse_project_xml(self) -> None:
        root = ET.parse(self.prj_file).getroot()
        self._reset_project_xml()
        project = root if root.tag.lower() == "project" else _child(root, "Project")
        if project is None:
            logger.warning("No <Project> element in %s", self.prj_file)
            return

        projection = _child(project, "Projection")
        if projection is not None:
            self.projection_type = projection.get("Type")
            self.projection = (projection.text or "").strip() or None
        description = _child(project, "Description")
        if description is not None:
            self.description = description.text
        terrain = _child(project, "DefaultTerrain")
        if terrain is not None:
            self.default_terrain = (terrain.text or "").strip() or None

        for item in _children(_child(project, "PlanAssociations"), "PlanAssociation"):
            plan = item.get("Plan", "")
            if not plan:
                logger.warning("Plan association without a plan name in %s", self.prj_file)
                continue
            self.plan_associations[plan] = {
                "geometry_name": item.get("Geometry", ""),
                "boundary_condition_name": item.get("BoundaryCondition", ""),
            }
        for item in _children(_child(project, "GeometryAssociations"), "GeometryAssociation"):
            geometry = item.get("Geometry", "")
            if not geometry:
                logger.warning("Geometry association without a geometry name in %s", self.prj_file)
                continue
            self.geometry_associations[geometry] = {
                "terrain_name": item.get("Terrain", ""),
                "n_value_layer_name": item.get("N_Values", ""),
            }

    def folder(self, kind: str) -> Path:
        """Return the default folder for a component kind (see ``COMPONENT_FOLDERS``)."""
        return self.project_folder / COMPONENT_FOLDERS[kind]

    def _load_project_data(self) -> None:
        """Rebuild ``files_df``, ``plan_df``, and ``geom_df`` from disk."""
        rows = []
        for kind, folder_name in COMPONENT_FOLDERS.items():
            folder = self.project_folder / folder_name
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.h5")):
                if not path.is_file() or path.name.lower().endswith(".r2r.h5"):
                    continue
                stat = path.stat()
                rows.append({
                    "kind": kind,
                    "name": path.name[: -len(".h5")] if path.name.lower().endswith(".h5") else path.stem,
                    "path": path,
                    "size_bytes": stat.st_size,
                    "mtime": pd.Timestamp(stat.st_mtime, unit="s"),
                })
        self.files_df = _frame(rows, FILES_COLUMNS, {"size_bytes": "int64", "mtime": "datetime64[ns]"})
        self.plan_df = self.get_plan_entries()
        self.geom_df = self.get_geom_entries()

    @log_call
    def refresh(self) -> None:
        """Re-read the ``.ras`` file and rebuild the DataFrames from disk."""
        self.check_initialized()
        self._parse_project_xml()
        self._load_project_data()

    def _names(self, kind: str) -> List[str]:
        return list(self.files_df.loc[self.files_df["kind"] == kind, "name"])

    def _component_file(self, kind: str, name: str) -> Optional[Path]:
        if not name:
            return None
        path = self.folder(kind) / f"{name}.h5"
        return path if path.is_file() else None

    def get_plan_entries(self) -> pd.DataFrame:
        """Return one row per plan file or plan association (``plan_df`` contract)."""
        names = sorted(set(self._names("plan")) | set(self.plan_associations))
        results = self.files_df[self.files_df["kind"] == "result"]
        rows = []
        for name in names:
            assoc = self.plan_associations.get(name, {})
            geometry = assoc.get("geometry_name", "")
            bc = assoc.get("boundary_condition_name", "")
            r2r = self.folder("plan") / name / f"{name}.r2r.h5"
            result_names = {name, f"{name} (Result)"}
            result_files = [
                p for n, p in zip(results["name"], results["path"])
                if n in result_names or (n.startswith(f"{name} (") and n[len(name) + 2:-1].isdigit())
            ]
            rows.append({
                "plan_name": name,
                "plan_file": self._component_file("plan", name),
                "geometry_name": geometry or None,
                "boundary_condition_name": bc or None,
                "geometry_file": self._component_file("geometry", geometry),
                "boundary_condition_file": self._component_file("boundary_condition", bc),
                "ready_to_run_file": r2r,
                "ready_to_run_exists": r2r.is_file(),
                "result_files": result_files,
            })
        return _frame(rows, PLAN_COLUMNS, {"ready_to_run_exists": "bool"})

    def get_geom_entries(self) -> pd.DataFrame:
        """Return one row per geometry file or geometry association (``geom_df`` contract)."""
        names = sorted(set(self._names("geometry")) | set(self.geometry_associations))
        rows = []
        for name in names:
            assoc = self.geometry_associations.get(name, {})
            terrain = assoc.get("terrain_name") or self.default_terrain
            rows.append({
                "geometry_name": name,
                "geometry_file": self._component_file("geometry", name),
                "terrain_name": terrain or None,
                "n_value_layer_name": assoc.get("n_value_layer_name") or None,
            })
        return _frame(rows, GEOMETRY_COLUMNS)

    @staticmethod
    @log_call
    def get_hdf_root_attributes(h5_file: Union[str, Path]) -> Dict[str, object]:
        """Return root attributes of a Ras8 HDF5 file (for example ``Project Name``,
        ``Project Projection``, ``Project Units``), with bytes decoded to str."""
        import h5py

        with h5py.File(h5_file, "r") as handle:
            attrs = {}
            for key, value in handle.attrs.items():
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="replace")
                attrs[key] = value
            return attrs

    def __repr__(self) -> str:
        return (
            f"Ras8Prj(project_name={self.project_name!r}, plans={len(self.plan_df)}, "
            f"geometries={len(self.geom_df)}, folder={str(self.project_folder)!r})"
        )


@log_call
def init_ras8_project(
    ras_project_folder: Union[str, Path],
    ras8_exe: Optional[Union[str, Path]] = None,
    ras_object: Optional[Ras8Prj] = None,
) -> Ras8Prj:
    """Initialize a Ras8 project, the Ras8 counterpart of ``init_ras_project``.

    Args:
        ras_project_folder: Project folder or ``.ras`` file.
        ras8_exe: Explicit Ras8 ``ras.exe`` or install folder; defaults to
            the newest discovered install.
        ras_object: Existing ``Ras8Prj`` to (re)initialize; a new one is
            created when None. There is no global Ras8 project object.

    Returns:
        The initialized ``Ras8Prj``. Projects load without an install; when
        none is found, ``ras8_exe_path`` stays None and ``Ras8Cli`` resolves
        the executable at call time.
    """
    from .Ras8Install import Ras8Install, Ras8NotFoundError

    exe = None
    if ras8_exe is not None:
        exe = Ras8Install.resolve(ras8_exe)
    else:
        try:
            exe = Ras8Install.resolve()
        except Ras8NotFoundError:
            logger.debug("No Ras8 install found; CLI calls will resolve one at call time.")
    project = ras_object if ras_object is not None else Ras8Prj()
    return project.initialize(ras_project_folder, ras8_exe_path=exe)
