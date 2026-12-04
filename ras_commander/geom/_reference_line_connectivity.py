"""
Reference-line face connectivity in HEC-RAS 7.x geometry HDF files.

The HEC-RAS 7.0.x unsteady solver opens
``Geometry/Reference Lines/Internal Faces`` (subroutine
``READ_UN_HDF_REF_PROF2``) for every plan whose geometry has 2D reference
lines. When a HEC-RAS 7.0.1 or 7.0.2 plan computation writes new or changed
reference-line features into the geometry HDF, it can write ``Internal Cells``
and ``Terrain Profiles`` without ``Internal Faces``. The solver then stops
with ``HDF_ERROR`` before the first time step. The omission was observed in
every run (7 of 7) of projects on a mapped network drive and in none (0 of 5)
of the same stock example on a local disk. Both added reference lines and 6.x
reference-line tables upgraded during a 7.x run are affected.

HEC-RAS's own geometry completion (``RasProcess.exe CompleteGeometry``,
the RASMapper *Compute Geometry* pipeline) computes the face connectivity
and writes the dataset. A later plan computation keeps it.

This module detects the incomplete state and requests that native
completion. It never writes the connectivity tables itself.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from ..LoggingConfig import get_logger

logger = get_logger(__name__)

REFERENCE_LINES_GROUP = "Geometry/Reference Lines"
INTERNAL_FACES = "Internal Faces"
INTERNAL_CELLS = "Internal Cells"
#: Compute-message text HEC-RAS writes when the solver cannot open the
#: reference-line face connectivity.
SOLVER_FAILURE_SIGNATURE = "READ_UN_HDF_REF_PROF2"


def _text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "tobytes") and not isinstance(value, (bytes, bytearray)):
        try:
            value = value.item()
        except (AttributeError, ValueError):
            value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return str(value).strip()


def _line_ids(dataset: Any) -> List[int]:
    names = dataset.dtype.names or ()
    for field in ("Reference Line ID", "BC Line ID"):
        if field in names:
            return sorted({int(v) for v in dataset[field][()]})
    return []


def reference_line_connectivity(geom_hdf: Union[str, Path]) -> Dict[str, Any]:
    """Describe the reference-line connectivity tables in a geometry HDF.

    ``needs_native_completion`` is True when the file holds at least one
    reference line assigned to a 2D flow area and has no
    ``Internal Faces`` dataset. That is the state the HEC-RAS 7.0.x
    solver cannot open.
    """
    import h5py

    path = Path(geom_hdf)
    status: Dict[str, Any] = {
        "geom_hdf": str(path),
        "file_version": None,
        "line_count": 0,
        "two_d_line_names": [],
        "has_internal_cells": False,
        "has_internal_faces": False,
        "lines_with_faces": [],
        "needs_native_completion": False,
    }
    if not path.is_file():
        raise FileNotFoundError(f"Geometry HDF not found: {path}")
    with h5py.File(path, "r") as hdf:
        status["file_version"] = _text(hdf.attrs.get("File Version")) or None
        group = hdf.get(REFERENCE_LINES_GROUP)
        if group is None or "Attributes" not in group:
            return status
        attributes = group["Attributes"][()]
        fields = attributes.dtype.names or ()
        names = [_text(v) for v in attributes["Name"]] if "Name" in fields else []
        areas = [_text(v) for v in attributes["SA-2D"]] if "SA-2D" in fields else []
        status["line_count"] = int(len(attributes))
        status["two_d_line_names"] = [
            names[i] if i < len(names) else str(i)
            for i, area in enumerate(areas)
            if area
        ]
        status["has_internal_cells"] = INTERNAL_CELLS in group
        status["has_internal_faces"] = INTERNAL_FACES in group
        if status["has_internal_faces"]:
            ids = _line_ids(group[INTERNAL_FACES])
            status["lines_with_faces"] = [
                names[i] if 0 <= i < len(names) else str(i) for i in ids
            ]
    status["needs_native_completion"] = bool(
        status["two_d_line_names"] and not status["has_internal_faces"]
    )
    return status


def is_hec_ras_7_file(status: Dict[str, Any]) -> bool:
    """True when the status came from a geometry HDF written by HEC-RAS 7.x."""
    version = (status.get("file_version") or "").upper()
    return version.startswith("HEC-RAS 7")


def complete_reference_line_connectivity(
    geom_hdf: Union[str, Path],
    ras_object=None,
    ras_version: Optional[str] = None,
    timeout: int = 1800,
) -> Dict[str, Any]:
    """Request native geometry completion when face connectivity is missing.

    Runs ``RasProcess.compute_geometry`` (``RasProcess.exe
    CompleteGeometry``) on the geometry HDF in place, then reads the file
    again. ``success`` is True only when no completion was needed, or the
    native run succeeded and the ``Internal Faces`` dataset now exists.
    The returned dictionary is JSON-safe.
    """
    before = reference_line_connectivity(geom_hdf)
    report: Dict[str, Any] = {
        "geom_hdf": str(Path(geom_hdf)),
        "attempted": False,
        "success": True,
        "native_success": None,
        "native_error": None,
        "rasprocess_path": None,
        "before": before,
        "after": before,
    }
    if not before["needs_native_completion"]:
        return report

    from ..RasProcess import RasProcess

    report["attempted"] = True
    logger.warning(
        "Geometry HDF %s has %d 2D reference line(s) without the "
        "'%s/%s' dataset that the HEC-RAS 7.x solver requires. Requesting "
        "native HEC-RAS geometry completion (RasProcess CompleteGeometry).",
        Path(geom_hdf).name,
        len(before["two_d_line_names"]),
        REFERENCE_LINES_GROUP,
        INTERNAL_FACES,
    )
    try:
        native = RasProcess.compute_geometry(
            geom_hdf,
            ras_object=ras_object,
            ras_version=ras_version,
            timeout=timeout,
        )
    except Exception as error:  # report, never mask the original failure
        report.update(
            success=False,
            native_success=False,
            native_error=f"{type(error).__name__}: {error}",
        )
        logger.error("Native geometry completion could not run: %s", error)
        return report

    report["native_success"] = bool(native.get("success", False))
    report["native_error"] = (
        None if native.get("error") is None else str(native.get("error"))
    )
    report["rasprocess_path"] = (
        None if native.get("rasprocess_path") is None else str(native.get("rasprocess_path"))
    )
    after = reference_line_connectivity(geom_hdf)
    report["after"] = after
    report["success"] = bool(
        report["native_success"] and not after["needs_native_completion"]
    )
    if report["success"]:
        logger.info(
            "Native geometry completion wrote reference-line face connectivity "
            "for %d line(s) in %s",
            len(after["lines_with_faces"]),
            Path(geom_hdf).name,
        )
    else:
        logger.error(
            "Native geometry completion did not produce '%s/%s' in %s (%s)",
            REFERENCE_LINES_GROUP,
            INTERNAL_FACES,
            Path(geom_hdf).name,
            report["native_error"] or "dataset still absent",
        )
    return report


def compute_messages_report_failure(
    project_folder: Union[str, Path], project_stem: str, plan_number: str
) -> bool:
    """True when this plan's compute messages carry the solver signature."""
    import h5py

    folder = Path(project_folder)
    base = f"{project_stem}.p{plan_number}"
    for name in (f"{base}.computeMsgs.txt", f"{base}.comp_msgs.txt"):
        candidate = folder / name
        if candidate.is_file():
            try:
                if SOLVER_FAILURE_SIGNATURE in candidate.read_text(
                    encoding="utf-8", errors="replace"
                ):
                    return True
            except OSError:
                pass
    for name in (f"{base}.hdf", f"{base}.tmp.hdf"):
        candidate = folder / name
        if not candidate.is_file():
            continue
        try:
            with h5py.File(candidate, "r") as hdf:
                dataset = hdf.get("Results/Summary/Compute Messages (text)")
                if dataset is None:
                    continue
                value = dataset[()]
                if not isinstance(value, (bytes, str)):
                    value = value[0] if len(value) else b""
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="replace")
                if SOLVER_FAILURE_SIGNATURE in value:
                    return True
        except (OSError, KeyError, IndexError, TypeError):
            continue
    return False
