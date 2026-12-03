"""Read a HEC-RAS 2025 project folder.

A HEC-RAS 2025 project is one ``<name>.ras`` XML file per folder plus HDF5
component files in fixed subfolders::

    <project>/<name>.ras
    <project>/Geometries/<geometry>.h5
    <project>/Plans/<plan>.h5
    <project>/Plans/<plan>/<plan>.r2r.h5     (ready-to-run, from ``ras prepare``)
    <project>/Boundary Conditions/<bc>.h5
    <project>/Results/<plan>.h5 or "<plan> (Result).h5"
    <project>/Terrains/...
    <project>/Surface Layers/...

The ``.ras`` file records the projection, description, default terrain, and
only the *non-default* associations (plan -> geometry/boundary conditions;
geometry -> terrain/Manning's n layer). This reader parses that file and
inventories the folders without HEC software. The layout was read from the
0.1.0.2089 Alpha ``Ras.Layers.Project`` class; HEC has not published a
schema, and formats changed between betas.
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


class Ras2025Project:
    """In-memory view of one HEC-RAS 2025 project folder.

    Example:
        >>> prj = Ras2025Project("C:/models/Tabletop")
        >>> prj.plan_df[["plan_name", "geometry_name", "ready_to_run_exists"]]
    """

    @log_call
    def __init__(self, project: Union[str, Path]):
        self.project_file = self.find_project_file(project)
        self.project_folder = self.project_file.parent
        self.name = self.project_file.stem
        self.description: Optional[str] = None
        self.projection_type: Optional[str] = None
        self.projection: Optional[str] = None
        self.default_terrain: Optional[str] = None
        self.plan_associations: Dict[str, Dict[str, str]] = {}
        self.geometry_associations: Dict[str, Dict[str, str]] = {}
        self._parse_project_xml()
        self.refresh()

    @staticmethod
    def find_project_file(project: Union[str, Path]) -> Path:
        """Resolve a ``.ras`` file from a file path or its folder.

        Raises:
            FileNotFoundError: Path missing or folder has no ``.ras`` file.
            ValueError: Folder has more than one ``.ras`` file (HEC-RAS 2025
                allows one project per folder).
        """
        path = Path(project)
        if path.is_file():
            if path.suffix.lower() != PROJECT_EXTENSION:
                raise ValueError(f"Expected a {PROJECT_EXTENSION} project file: {path}")
            return path
        if not path.is_dir():
            raise FileNotFoundError(f"HEC-RAS 2025 project not found: {path}")
        matches = sorted(path.glob(f"*{PROJECT_EXTENSION}"))
        if not matches:
            raise FileNotFoundError(f"No {PROJECT_EXTENSION} project file in {path}")
        if len(matches) > 1:
            raise ValueError(f"More than one {PROJECT_EXTENSION} file in {path}: {[m.name for m in matches]}")
        return matches[0]

    def _parse_project_xml(self) -> None:
        root = ET.parse(self.project_file).getroot()
        project = root if root.tag.lower() == "project" else _child(root, "Project")
        if project is None:
            logger.warning("No <Project> element in %s", self.project_file)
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
                logger.warning("Plan association without a plan name in %s", self.project_file)
                continue
            self.plan_associations[plan] = {
                "geometry_name": item.get("Geometry", ""),
                "boundary_condition_name": item.get("BoundaryCondition", ""),
            }
        for item in _children(_child(project, "GeometryAssociations"), "GeometryAssociation"):
            geometry = item.get("Geometry", "")
            if not geometry:
                logger.warning("Geometry association without a geometry name in %s", self.project_file)
                continue
            self.geometry_associations[geometry] = {
                "terrain_name": item.get("Terrain", ""),
                "n_value_layer_name": item.get("N_Values", ""),
            }

    def folder(self, kind: str) -> Path:
        """Return the default folder for a component kind (see ``COMPONENT_FOLDERS``)."""
        return self.project_folder / COMPONENT_FOLDERS[kind]

    @log_call
    def refresh(self) -> None:
        """Rebuild ``files_df``, ``plan_df``, and ``geom_df`` from disk."""
        rows = []
        for kind, folder_name in COMPONENT_FOLDERS.items():
            folder = self.project_folder / folder_name
            if not folder.is_dir():
                continue
            pattern = "*" if kind in ("terrain", "surface_layer") else "*.h5"
            for path in sorted(folder.glob(pattern)):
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
        self.plan_df = self._build_plan_df()
        self.geom_df = self._build_geom_df()

    def _names(self, kind: str) -> List[str]:
        return list(self.files_df.loc[self.files_df["kind"] == kind, "name"])

    def _component_file(self, kind: str, name: str) -> Optional[Path]:
        if not name:
            return None
        path = self.folder(kind) / f"{name}.h5"
        return path if path.is_file() else None

    def _build_plan_df(self) -> pd.DataFrame:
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

    def _build_geom_df(self) -> pd.DataFrame:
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
        """Return root attributes of a RAS 2025 HDF5 file (for example ``Project Name``,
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
            f"Ras2025Project(name={self.name!r}, plans={len(self.plan_df)}, "
            f"geometries={len(self.geom_df)}, folder={str(self.project_folder)!r})"
        )
