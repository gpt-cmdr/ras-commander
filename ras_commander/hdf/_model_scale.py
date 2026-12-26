"""Length unit of a HEC-RAS model, for converting its areas, volumes and flows.

HEC-RAS stores them in the units of the model's own coordinates. They become acres or cubic
feet only if that unit is known, and if planar area is ground area where the model lies.
Both are read from statements in the model's own files, which must agree. Anything else raises.
"""

import math
import re
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

import h5py
import numpy as np

from .._areal_scale import extent_points, feet_per_unit, horizontal_crs, require_area_true
from ..Decorators import standardize_input
from ..fast_hdf import read_attr, read_typed
from ..LoggingConfig import get_logger
from ..RasPlan import _iter_plan_key_lines
from .HdfBase import HdfBase
from .HdfUtils import CRS_EVIDENCE_INVALID, CRS_EVIDENCE_UNREADABLE, HdfUtils

logger = get_logger(__name__)

Points = Sequence[Tuple[float, float]]

# The accepted words, in lower case: True is SI, False is US Customary.
_SYSTEMS = {"si units": True, "metric": True, "us customary": False, "english units": False}
_LENGTHS = {"m": True, "ft": False}
_FLOWS = {
    "m^3/s": True, "m3/s": True, "cms": True,
    "ft^3/s": False, "ft3/s": False, "cfs": False,
}
_LABELED = {
    "Water Surface": _LENGTHS, "Depth": _LENGTHS, "Maximum Water Surface": _LENGTHS,
    "Face Flow": _FLOWS,
}
_RESULT_AREAS = tuple(
    f"Results/{block}/2D Flow Areas"
    for block in (
        "Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series",
        "Unsteady/Output/Output Blocks/Base Output/Summary Output",
        "Steady/Output/Output Blocks/Base Output/Steady Profiles",
        "Steady/Output/Output Blocks/Base Output",
    )
)
_ROOT = "/@Units System"
_FLAG = "/Geometry/@SI Units"


@standardize_input(file_type="geom_hdf")
def model_metres_per_unit(hdf_path: Path, points: Points) -> float:
    """Return meters per length unit of the model that an HDF belongs to.

    Args:
        hdf_path: Plan or geometry HDF, in any form that the HDF readers accept.
        points: Where the model lies, from ``extent_points`` or ``perimeter_points``.

    Raises:
        ValueError: The model's files do not state the unit system or contradict each
            other, a projection cannot be read, or planar area is not within 2% of ground
            area at ``points``.
        OptionalDependencyError: The model has a projection and pyproj is not installed.
    """
    hdfs, projects, rasmaps = _model_files(hdf_path)
    projection = _projection(hdfs, rasmaps, points)
    said = _unit_statements(hdfs, projects)
    if projection is None:
        return 1.0 if _is_si(hdf_path.name, said) else 0.3048
    crs, metres = projection
    foot = feet_per_unit(metres) == 1.0  # international or US survey
    said[f"projection '{crs.name}' ({metres:.7g} m units)"] = (
        False if foot else True if math.isclose(metres, 1.0, rel_tol=1e-9) else None
    )
    _is_si(hdf_path.name, said)
    return metres


def perimeter_points(hdf_path: Path) -> List[Tuple[float, float]]:
    """Return nine points of each 2D mesh in an HDF, or none at all if a mesh has no perimeter."""
    points: List[Tuple[float, float]] = []
    with h5py.File(hdf_path, "r") as hdf:
        areas = hdf.get("Geometry/2D Flow Areas", {})
        for name in areas:
            perimeter = areas.get(f"{name}/Perimeter", ())
            if len(perimeter):
                xy = read_typed(perimeter)
                points += extent_points((*xy.min(axis=0), *xy.max(axis=0)))
            elif len(areas.get(f"{name}/Cells Surface Area", ())):
                return []
    return points


def _model_files(hdf_path: Path) -> Tuple[List[Path], List[Path], List[Path]]:
    """Return the files that speak for a model: its HDFs, project and RAS Mapper files.

    They are the HDF itself, the one geometry HDF named in it and in its plan file, and
    ``Model.prj`` and ``Model.rasmap`` beside them. No loaded project counts.
    """
    folder = hdf_path.parent
    stem, kind, number = _name_parts(hdf_path)
    links, geometries, names = [], [], []
    with h5py.File(hdf_path, "r") as hdf:
        plan = hdf.get("Plan Data/Plan Information")
        for key in plan.attrs if plan is not None else ():
            if key.casefold() in ("geometry filename", "geometry file", "geom file"):
                links.append(HdfBase._decode_unit_attribute(read_attr(plan, key)))
            elif key.casefold() == "project filename":
                names.append(PureWindowsPath(HdfBase._decode_unit_attribute(read_attr(plan, key))).stem)
    for path in _present(folder / f"{stem}.p{number:02d}") if kind == "p" else ():
        lines = _iter_plan_key_lines(path.read_text("utf-8-sig", "replace").splitlines())
        links += [value.strip() for _, key, value in lines if key.strip().casefold() == "geom file"]

    for link in links:  # g01 and 01 are short for Model.g01
        link = re.sub(r"(?i)^g?(\d+)$", lambda token: f"{stem}.g{int(token[1]):02d}", link)
        link = link if link.casefold().endswith(".hdf") else f"{link}.hdf"
        beside = folder / PureWindowsPath(link).name  # where it is after a move
        geometries += _present(HdfUtils.resolve_ras_relative_path(folder, link)) or _present(beside)
        names.append(_name_parts(beside)[0])
    if any(not path.samefile(geometries[0]) for path in geometries):
        raise ValueError(f"{hdf_path.name} and its plan file name different geometries. Compute the plan again.")
    hdfs = list(dict.fromkeys([hdf_path, *geometries]))

    models = dict.fromkeys(path.with_name(_name_parts(path)[0]) for path in hdfs)
    projects, rasmaps = (
        [path for model in models for path in _present(model.with_name(model.name + suffix))]
        for suffix in (".prj", ".rasmap")
    )
    for name in dict.fromkeys(names):
        for path in _present(folder / f"{name}.prj") + _present(folder / f"{name}.rasmap"):
            if not any(map(path.samefile, projects + rasmaps)):
                raise ValueError(f"{hdf_path.name} is not named after its model '{name}', but {path.name} is beside "
                                 "it. Rename the HDF after that model, or compute the plan again.")
    return hdfs, projects, rasmaps


def _name_parts(hdf_path: Path) -> Tuple[str, str, int]:
    """Split ``Model.p01.hdf`` into ``("Model", "p", 1)``. Text after the number is ignored."""
    parts = re.match(r"(.+)\.([pg])(\d+)", hdf_path.name, re.I | re.S)
    return (parts[1], parts[2].casefold(), int(parts[3])) if parts else (hdf_path.stem, "", 0)


def _present(path: Path) -> List[Path]:
    """Return the file, or on a case-sensitive disk those whose name differs only in case."""
    if path.is_file():
        return [path]
    if not path.parent.is_dir():
        return []
    return [other for other in path.parent.iterdir() if other.name.casefold() == path.name.casefold()]


def _unit_statements(hdfs: Sequence[Path], projects: Sequence[Path]) -> Dict[str, Optional[bool]]:
    """Map each statement of a unit system to SI or not, or to ``None`` if not recognized."""
    said: Dict[str, Optional[bool]] = {}
    for path in projects:  # an ESRI projection has this suffix too, but no such line
        text = path.read_text("utf-8-sig", "replace")
        text = re.sub(r"(?ims)^\s*BEGIN DESCRIPTION.*?(^\s*END DESCRIPTION|\Z)", "", text)
        for line in re.findall(r"(?im)^\s*((?:SI|English)[ \t]+Units\b.*)$", text):
            words = " ".join(line.casefold().split())
            name, legacy, value = words.partition("=")
            said[f"{path.name} '{words}'"] = (
                HdfBase._parse_si_units_attribute(value)
                if legacy and name.strip() == "si units" else _SYSTEMS.get(words)
            )
    for path in hdfs:
        with h5py.File(path, "r") as hdf:
            said.update(_hdf_unit_statements(path.name, hdf))
    return said


def _hdf_unit_statements(name: str, hdf: h5py.File) -> Dict[str, Optional[bool]]:
    said: Dict[str, Optional[bool]] = {}
    if "Units System" in hdf.attrs:
        word = HdfBase._decode_unit_attribute(read_attr(hdf, "Units System"))
        said[f"{name}{_ROOT} '{word}'"] = _SYSTEMS.get(word.casefold())
    if "Geometry" in hdf and "SI Units" in hdf["Geometry"].attrs:
        flag = read_attr(hdf["Geometry"], "SI Units")
        where = f"{name}{_FLAG} '{HdfBase._decode_unit_attribute(flag)}'"
        said[where] = HdfBase._parse_si_units_attribute(flag)
    for areas in _RESULT_AREAS:
        for area in hdf.get(areas, {}):
            for result, known in _LABELED.items():
                values = hdf.get(f"{areas}/{area}/{result}")
                if values is None or "Units" not in values.attrs:
                    continue
                labels = [
                    HdfBase._decode_unit_attribute(label).casefold()
                    for label in np.ravel(read_attr(values, "Units"))
                ]
                lengths = labels
                if result.startswith("Maximum") and labels[-1:] == ["days"]:
                    lengths = labels[:-1]  # the second row is the time of the maximum
                meanings = {known.get(label) for label in lengths}
                said[f"{result} in {labels}"] = meanings.pop() if len(meanings) == 1 else None
    return said


def _is_si(name: str, said: Dict[str, Optional[bool]]) -> bool:
    """Return whether a model is SI, if everything said about its unit system agrees."""
    # RAS Mapper writes SI Units=False into every new geometry, also into those of SI models,
    # so it is no evidence of feet. It does cast doubt on an SI attribute standing alone.
    stated = {where: si for where, si in said.items() if si is not False or _FLAG not in where}
    if True in stated.values() and all(_ROOT in where for where in stated):
        stated = {where: stated.get(where, _FLAG) for where in said}

    systems = set(stated.values())
    if systems in ({True}, {False}):
        return systems.pop()
    words = {True: "says SI", False: "says US Customary", None: "is not recognized", _FLAG: "is inconclusive"}
    text = "; ".join(f"{where} {words[si]}" for where, si in stated.items())
    raise ValueError(
        f"The unit system of {name} cannot be established: "
        f"{text or 'none of its files states it'}. Put the line 'SI Units' or 'English Units' "
        "in the project file beside it, and correct any file that says something else."
    )


def _projection(
    hdfs: Sequence[Path], rasmaps: Sequence[Path], points: Points
) -> Optional[Tuple[Any, float]]:
    """Return the horizontal CRS that the model's files agree on, and its meters per unit.

    ``None``, with a warning, means that none of them names a projection.
    """
    named: List[Path] = []
    terrains: List[Path] = []
    for rasmap in rasmaps:
        try:
            root = ET.parse(rasmap).getroot()
        except ET.ParseError as exc:
            raise ValueError(f"The RAS Mapper file {rasmap} cannot be read: {exc}") from exc
        for found, tag in ((named, ".//RASProjectionFilename"), (terrains, "./Terrains/Layer")):
            names = [item.get("Filename") for item in root.findall(tag)]
            found += [HdfUtils.resolve_ras_relative_path(rasmap.parent, name) for name in names if name]

    # Terrains count only if nothing else has a projection. Other map layers never do.
    texts = _projection_texts([*hdfs, *named]) or _projection_texts(terrains)
    if not texts:
        if named:
            raise ValueError(
                f"The projection of {hdfs[0].name} is not known: its RAS Mapper file names "
                f"{named[0]}, which is missing or empty, and neither its HDFs nor its terrains "
                "have one. Restore that file, or set the projection again."
            )
        _warn_once(hdfs[0], "no projection is known, so its areas were not checked for map distortion")
        return None
    if not points:
        raise ValueError(f"{hdfs[0].name} has a projection, but lacks a mesh perimeter to check it at.")

    model = None
    for text, path in texts.items():
        label = f"The projection in {path}"
        crs = horizontal_crs(text, label)
        metres = require_area_true(crs, points, label)
        if model is None:
            model = crs, metres, path
        elif not math.isclose(metres, model[1], rel_tol=1e-9) or not _same_place(crs, model[0], points):
            raise ValueError(
                f"The projections of {hdfs[0].name} disagree: '{model[0].name}' in {model[2].name}, "
                f"but '{crs.name}' in {path.name}. A model needs one projection, with one datum, "
                "origin, axis direction and unit."
            )
    return model[0], model[1]


def _projection_texts(paths: Sequence[Path]) -> Dict[str, Path]:
    """Map every projection written in the files to the first that has it. Blank is none."""
    texts: Dict[str, Path] = {}
    for path in paths:
        evidence = HdfUtils.read_crs_evidence(path)
        found = [evidence.wkt or ""]
        if not evidence.wkt and evidence.status in (CRS_EVIDENCE_INVALID, CRS_EVIDENCE_UNREADABLE):
            raise ValueError(f"The projection in {path} cannot be read: {evidence.detail}")
        if evidence.source == "hdf" and path.is_file():
            with h5py.File(path, "r") as hdf:  # the evidence is that of the root, if it has any
                group = read_attr(hdf.get("Geometry", hdf), "Projection", "")
            found.append(HdfBase._decode_unit_attribute(group))
        for text in found:
            if text.strip():
                texts.setdefault(text.strip(), path)
    return texts


def _same_place(first: Any, second: Any, points: Points) -> bool:
    """Return whether two projected CRSs have one datum and give the points the same coordinates.

    One CRS in WKT1, WKT2 or ESRI form does. Another origin, zone or axis direction does not.
    ``HdfUtils.crs_equivalent`` is stricter: it refuses an Albers projection whose two standard
    parallels are swapped, and one that also names heights.
    """
    from pyproj import Transformer

    if not first.geodetic_crs.equals(second.geodetic_crs, ignore_axis_order=True):
        return False
    here = np.array(points, dtype=float).T
    there = Transformer.from_crs(first, second, always_xy=True).transform(*here)
    millimeter = 0.001 / first.axis_info[0].unit_conversion_factor
    return bool(np.allclose(there, here, rtol=0, atol=millimeter))


@lru_cache(maxsize=None)
def _warn_once(hdf_path: Path, text: str) -> None:
    """Warn once per file and process, as a caller may ask for many time steps."""
    logger.warning("%s: %s", hdf_path.name, text)
