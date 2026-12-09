"""Detect a land-cover association that a geometry-HDF build dropped.

HEC-RAS stores the geometry's land-cover link as ``Land Cover Filename`` and
``Land Cover Layername`` attributes on ``/Geometry`` in ``<project>.g##.hdf``.
When a geometry is compiled headlessly after its geometry HDF was deleted,
HEC-RAS can write a fresh geometry HDF without those attributes. Preprocessing
still succeeds, and every 2D cell then uses the flow area's default Manning's n.

The functions here record the association before a launch that can build the
geometry HDF and report, after the launch, whether the rebuilt file lost it.
They only read files and never raise for an unreadable file; the caller logs
the returned warning and keeps running.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional, Union

from .LoggingConfig import get_logger

logger = get_logger(__name__)

PathLike = Union[str, Path]

_FILENAME_ATTR = "Land Cover Filename"
_LAYER_ATTR = "Land Cover Layername"
_REASSOCIATE_HINT = (
    "Re-associate the land-cover layer (for example "
    "RasMap.associate_geometry_layers) and recompute the geometry before "
    "relying on the results."
)


def _read_geometry_landcover(hdf_path: Path) -> Optional[Dict[str, Optional[str]]]:
    """Return the ``/Geometry`` land-cover attributes, or None if unreadable.

    This is a warn-only guard, so it never raises and never leaves the file
    open: the two attributes are read with h5py (``backend="python"``, which
    opens no native session and cannot raise ``FastHdfError`` even in
    required-native mode or for a variable-length ``Land Cover Layername``),
    and any cached native session for the path is released before returning
    because HEC-RAS may rewrite the file next.
    """
    import h5py

    from ._geometry_association import decode_hdf_attr
    from .fast_hdf import read_attr, release_native_sessions

    try:
        with h5py.File(str(hdf_path), "r") as hdf_file:
            geometry = hdf_file.get("Geometry")
            if geometry is None:
                return {"filename": None, "layer_name": None}
            return {
                "filename": decode_hdf_attr(
                    read_attr(geometry, _FILENAME_ATTR, None, backend="python")
                ),
                "layer_name": decode_hdf_attr(
                    read_attr(geometry, _LAYER_ATTR, None, backend="python")
                ),
            }
    except Exception as exc:  # unreadable or locked file: no evidence either way
        logger.debug("Could not read land-cover attributes from %s: %s", hdf_path, exc)
        return None
    finally:
        try:
            release_native_sessions(hdf_path)
        except Exception as exc:  # releasing is best effort; never raise
            logger.debug("Could not release native sessions for %s: %s", hdf_path, exc)


_GEOMETRY_HDF_PATTERN = re.compile(r"^(?P<project>.+)\.g\d{2}\.hdf$", re.IGNORECASE)


def _rasmap_named_for_geometry_hdf(hdf_path: Path) -> Optional[Path]:
    """Return the ``<project>.rasmap`` beside a geometry HDF, or None.

    Only the ``.g##.hdf`` suffix is removed, so ``Muncie.Creek.g01.hdf`` maps to
    ``Muncie.Creek.rasmap``. No other ``.rasmap`` is ever substituted.
    """
    match = _GEOMETRY_HDF_PATTERN.match(hdf_path.name)
    if match is None:
        return None
    project = match.group("project").lower()
    for candidate in sorted(hdf_path.parent.glob("*.rasmap")):
        if candidate.stem.lower() == project:
            return candidate
    return None


def _registered_landcover_layers(project_folder: Path, rasmap_path: Optional[Path]) -> list:
    """Return land-cover layers registered in the project ``.rasmap``."""
    from ._geometry_association import list_registered_rasmap_layers

    try:
        records = list_registered_rasmap_layers(project_folder, rasmap_path)
    except Exception as exc:
        logger.debug("Could not read land-cover layers from the .rasmap: %s", exc)
        return []
    return [
        {"name": record.get("name") or "", "filename": record.get("filename")}
        for record in records
        if record.get("layer_kind") == "landcover"
    ]


def capture_landcover_association(
    hdf_path: PathLike,
    rasmap_path: Optional[PathLike] = None,
) -> Optional[Dict[str, Any]]:
    """Record the land-cover association a geometry HDF build should keep.

    Returns None when there is nothing to protect: the geometry HDF exists
    without a land-cover association, or it is missing and the project
    ``.rasmap`` registers no land-cover layer. When ``rasmap_path`` is omitted,
    only ``<project>.rasmap`` (the geometry HDF name without its ``.g##.hdf``
    suffix) is read; if it is absent the result is None. Otherwise returns a
    JSON-safe dictionary whose ``source`` is ``"geometry_hdf"`` (the existing file holds
    the association) or ``"rasmap"`` (the file is missing, so HEC-RAS will
    build it, and the project registers a land-cover layer).
    """
    hdf_path = Path(hdf_path)
    state: Dict[str, Any] = {
        "geometry_hdf": hdf_path.name,
        "geometry_hdf_existed": hdf_path.exists(),
    }
    if hdf_path.exists():
        attrs = _read_geometry_landcover(hdf_path)
        if not attrs or not attrs["filename"]:
            return None
        state.update(
            source="geometry_hdf",
            landcover_filename=attrs["filename"],
            landcover_layer=attrs["layer_name"],
        )
        return state

    if rasmap_path is None:
        rasmap_path = _rasmap_named_for_geometry_hdf(hdf_path)
        if rasmap_path is None:
            return None
    layers = _registered_landcover_layers(hdf_path.parent, Path(rasmap_path))
    if not layers:
        return None
    state.update(
        source="rasmap",
        landcover_filename=layers[0]["filename"],
        landcover_layer=layers[0]["name"],
        registered_landcover_layers=[layer["name"] for layer in layers],
    )
    return state


def check_landcover_association(
    before: Optional[Dict[str, Any]],
    hdf_path: PathLike,
    *,
    operation: str = "geometry processing",
) -> Optional[Dict[str, Any]]:
    """Compare a geometry HDF with the association captured before a build.

    Returns None when ``before`` is None or the geometry HDF is missing or
    unreadable afterwards. Otherwise returns ``before`` extended with
    ``retained`` and, when the association is gone, ``warning``. A lost
    association is logged with ``logger.warning``; nothing is raised.
    """
    if not before:
        return None
    hdf_path = Path(hdf_path)
    if not hdf_path.exists():
        return None
    attrs = _read_geometry_landcover(hdf_path)
    if attrs is None:
        return None

    record = dict(before)
    record["retained"] = bool(attrs["filename"])
    record["observed_landcover_filename"] = attrs["filename"]
    record["observed_landcover_layer"] = attrs["layer_name"]
    if record["retained"]:
        return record

    layer = before.get("landcover_layer") or before.get("landcover_filename")
    if before.get("source") == "geometry_hdf":
        cause = (
            f"held land-cover layer '{layer}' ({before.get('landcover_filename')}) "
            f"before {operation}"
        )
    else:
        cause = (
            f"was missing before {operation}, and the project .rasmap registers "
            f"land-cover layer '{layer}'"
        )
    record["warning"] = (
        f"Land-cover association lost: geometry HDF {hdf_path.name} {cause}, "
        f"but HEC-RAS wrote it without 'Land Cover Filename'. Manning's n in "
        f"this geometry falls back to the 2D flow area defaults. {_REASSOCIATE_HINT}"
    )
    logger.warning(record["warning"])
    return record


def plan_geometry_hdf(plan_number: Any, ras_object: Any) -> Optional[Path]:
    """Return ``<project>.g##.hdf`` for the plan's on-disk ``Geom File``."""
    from .RasPlan import RasPlan
    from .RasUtils import RasUtils

    try:
        plan_path = Path(RasPlan.get_plan_path(plan_number, ras_object=ras_object))
        reference = RasPlan.get_plan_value(plan_path, "Geom File", ras_object=ras_object)
        match = re.fullmatch(r"g(\d{1,2})", str(reference or "").strip(), re.IGNORECASE)
        if not match:
            return None
        number = RasUtils.normalize_ras_number(match.group(1))
        return Path(ras_object.project_folder) / f"{ras_object.project_name}.g{number}.hdf"
    except Exception as exc:
        logger.debug("Could not resolve the geometry HDF for plan %s: %s", plan_number, exc)
        return None


def project_rasmap_path(ras_object: Any) -> Optional[Path]:
    """Return the initialized project's ``.rasmap`` path (it may not exist)."""
    try:
        rasmap_df = getattr(ras_object, "rasmap_df", None)
        if rasmap_df is not None and not rasmap_df.empty and "rasmap_path" in rasmap_df.columns:
            value = rasmap_df.iloc[0].get("rasmap_path")
            if value is not None and str(value).strip() and str(value) != "nan":
                return Path(str(value))
        from ._rasmap_schema import expected_rasmap_path

        return expected_rasmap_path(ras_object.project_folder, ras_object.project_name)
    except Exception as exc:
        logger.debug("Could not resolve the project .rasmap: %s", exc)
        return None


def capture_for_plan(plan_number: Any, ras_object: Any) -> Optional[Dict[str, Any]]:
    """Capture the land-cover association of a plan's geometry HDF."""
    hdf_path = plan_geometry_hdf(plan_number, ras_object)
    if hdf_path is None:
        return None
    try:
        state = capture_landcover_association(hdf_path, project_rasmap_path(ras_object))
    except Exception as exc:
        logger.debug("Could not capture the land-cover association for %s: %s", hdf_path, exc)
        return None
    if state is not None:
        state["_hdf_path"] = str(hdf_path)
    return state


def check_for_plan(
    before: Optional[Dict[str, Any]],
    *,
    operation: str,
) -> Optional[Dict[str, Any]]:
    """Check the geometry HDF captured by :func:`capture_for_plan`."""
    if not before:
        return None
    hdf_path = before.get("_hdf_path")
    public = {key: value for key, value in before.items() if not key.startswith("_")}
    try:
        return check_landcover_association(public, hdf_path, operation=operation)
    except Exception as exc:
        logger.debug("Could not check the land-cover association for %s: %s", hdf_path, exc)
        return None
