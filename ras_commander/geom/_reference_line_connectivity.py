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
and writes the dataset on Windows. A later plan computation keeps it.
HEC-RAS 7.0.2 can omit the same records on local Wine scratch. For that
runtime the isolated RAS Mapper worker suppresses feature-table reloads
during reference-line completion and checks the repaired HDF before use.
"""

from __future__ import annotations

from collections.abc import Sequence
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
        raw = bytes(value).split(b"\x00", 1)[0]
        try:
            value = raw.decode("utf-8")
        except UnicodeDecodeError:
            value = raw.decode("cp1252", errors="replace")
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


def uses_guarded_wine_completion(executable) -> bool:
    """Identify the affected runtime inside Windows Python under Wine."""
    import os

    from .._native_helper import _is_wine_helper_runtime

    return (
        os.name == "nt"
        and executable is not None
        and Path(executable).parent.name == "7.0.2"
        and _is_wine_helper_runtime()
    )


def reference_line_runtime_warning(executable) -> Optional[str]:
    """Say why this Wine runtime cannot repair 2D reference lines, or None.

    Only HEC-RAS 7.x under Wine is judged. HEC-RAS 7.0.2 has a guarded repair,
    which runs RAS Mapper through Python.NET and the RasMapper GDAL bridge.
    """
    import importlib.util
    import os
    import sys

    from .._gdal_runtime import python_gdal_bridge_is_usable
    from .._native_helper import _is_wine_helper_runtime

    if os.name != "nt" or executable is None or not _is_wine_helper_runtime():
        return None
    version = Path(executable).parent.name
    if not version.startswith("7."):
        return None
    if not uses_guarded_wine_completion(executable):
        return (
            "The plan geometry has 2D reference lines. RAS Commander can repair "
            "incomplete reference-line face connectivity under Wine for HEC-RAS "
            f"7.0.2 only, not {version}. If the run fails for that reason, use a "
            "HEC-RAS 7.0.2 executor or native Windows."
        )
    missing = []
    # A loaded clr module has no __spec__, so find_spec would raise.
    if "clr" not in sys.modules and importlib.util.find_spec("clr") is None:
        missing.append("Python.NET")
    if not python_gdal_bridge_is_usable():
        missing.append("the RasMapper GDAL bridge")
    if not missing:
        return None
    return (
        "The plan geometry has 2D reference lines, and HEC-RAS 7.0.2 under Wine "
        "can leave their face connectivity incomplete. This runtime cannot "
        f"repair it because it lacks {' and '.join(missing)}. "
        "Use an executor image built with the current recipe or native Windows."
    )


def reference_line_bundle_errors(hdf, expected_lines: Sequence[dict] = ()) -> list[str]:
    """Check 2D reference lines in a quiescent HEC-RAS 7.0.2 HDF."""
    import numpy as np

    group = hdf.get(REFERENCE_LINES_GROUP)
    mesh_attributes = hdf.get("Geometry/2D Flow Areas/Attributes")
    mesh_names = (
        {_text(name) for name in mesh_attributes["Name"]}
        if mesh_attributes is not None and "Name" in (mesh_attributes.dtype.names or ())
        else set()
    )
    expected = {
        (line["name"], line["storage_area"]) for line in expected_lines
        if line["storage_area"] in mesh_names
    }
    if group is None or "Attributes" not in group:
        return [f"{name!r}: reference line missing" for name, _ in sorted(expected)]
    attributes = group["Attributes"][()]
    if not {"Name", "SA-2D"} <= set(attributes.dtype.names or ()):
        return ["missing reference-line identity fields"] if expected else []
    found = {
        (_text(row["Name"]), _text(row["SA-2D"])): index
        for index, row in enumerate(attributes)
        if _text(row["SA-2D"]) in mesh_names or (
            not mesh_names and _text(row["SA-2D"])
        )
    }
    if not found and not expected:
        return []
    faces = group.get(INTERNAL_FACES)
    face_rows = faces[()] if faces is not None else None
    face_fields = set(face_rows.dtype.names or ()) if face_rows is not None else set()
    id_field = next((field for field in ("Reference Line ID", "BC Line ID")
                     if field in face_fields), None)
    ids = set(face_rows[id_field]) if id_field is not None else set()
    info = group.get("Polyline Info")
    points = group.get("Polyline Points")
    errors = []
    for key in sorted(expected | found.keys()):
        name, mesh_name = key
        if key not in found:
            errors.append(f"{name!r}: reference line missing")
            continue
        index = found[key]
        if index not in ids:
            errors.append(f"{name!r}: missing Internal Faces records")
        elif "Face Index" not in face_fields:
            errors.append(f"{name!r}: missing Face Index field")
        else:
            face_indices = face_rows["Face Index"][face_rows[id_field] == index]
            mesh_faces = hdf.get(f"Geometry/2D Flow Areas/{mesh_name}/Faces FacePoint Indexes")
            if np.any(face_indices < 0) or (
                mesh_faces is not None and np.any(face_indices >= len(mesh_faces))
            ):
                errors.append(f"{name!r}: face index is outside the 2D mesh")
        if (
            info is None or points is None or info.ndim != 2
            or info.shape[1] < 2 or index >= len(info)
            or points.ndim != 2 or points.shape[1] < 2
        ):
            errors.append(f"{name!r}: missing reference-line polyline")
            continue
        start, count = map(int, info[index, :2])
        if (start < 0 or count < 2 or start + count > len(points)
                or not np.isfinite(points[start:start + count, :2]).all()):
            errors.append(f"{name!r}: invalid reference-line polyline")
    return errors


def _reference_line_errors(hdf_path: Path, expected_lines: list[dict]) -> list[str]:
    import h5py

    with h5py.File(hdf_path, "r") as hdf:
        return reference_line_bundle_errors(hdf, expected_lines)


def wine_reference_line_errors(hdf_path: Path, geom_text: Path) -> list[str]:
    from .GeomReferenceFeatures import GeomReferenceFeatures

    lines = GeomReferenceFeatures.get_reference_lines(geom_text) if geom_text.is_file() else []
    return _reference_line_errors(hdf_path, lines)


def complete_wine_reference_lines(
    hdf_path: Path, geom_text: Path, executable: Path, *, timeout=None
) -> dict:
    """Repair and verify the reference-line layer on a detached HDF copy."""
    import os
    import shutil
    import tempfile
    import time

    from .._landcover_native import run_rasmapper_request
    from .GeomReferenceFeatures import GeomReferenceFeatures

    start = time.monotonic()
    hdf_path = Path(hdf_path).resolve()
    geom_text = Path(geom_text)
    lines = GeomReferenceFeatures.get_reference_lines(geom_text) if geom_text.is_file() else []
    errors = _reference_line_errors(hdf_path, lines)
    result = {"attempted": bool(errors), "before_errors": errors, "after_errors": errors}
    if not errors:
        return result
    # Keep relative terrain paths rooted at the original project folder.
    fd, temp_name = tempfile.mkstemp(
        prefix=".reference-lines-", suffix=hdf_path.name, dir=hdf_path.parent
    )
    os.close(fd)
    temp = Path(temp_name)
    try:
        before = hdf_path.stat()
        shutil.copy2(hdf_path, temp)
        remaining = None if timeout is None else timeout - (time.monotonic() - start)
        if remaining is not None and remaining <= 0:
            raise TimeoutError("Runtime budget exhausted before reference-line completion")
        run_rasmapper_request(
            Path(executable).resolve().parent,
            "complete_reference_lines",
            {"geometry_hdf_path": str(temp), "polylines": lines},
            cwd=hdf_path.parent,
            timeout=remaining,
        )
        result["after_errors"] = _reference_line_errors(temp, lines)
        if not result["after_errors"]:
            current = hdf_path.stat()
            if not os.path.samestat(before, current) or (
                before.st_size, before.st_mtime_ns
            ) != (current.st_size, current.st_mtime_ns):
                raise RuntimeError(f"{hdf_path.name} changed during reference-line completion")
            temp.replace(hdf_path)
    finally:
        temp.unlink(missing_ok=True)
    return result


def is_hec_ras_7_file(status: Dict[str, Any]) -> bool:
    """True when the status came from a geometry HDF written by HEC-RAS 7.x."""
    version = (status.get("file_version") or "").upper()
    return version.startswith("HEC-RAS 7")


def complete_reference_line_connectivity(
    geom_hdf: Union[str, Path],
    ras_object=None,
    ras_version: Optional[str] = None,
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """Request native geometry completion when face connectivity is missing.

    Runs ``RasProcess.compute_geometry`` (``RasProcess.exe
    CompleteGeometry``) on the geometry HDF in place, then reads the file
    again. ``success`` is True only when no completion was needed, or the
    native run succeeded and the ``Internal Faces`` dataset now exists.
    A file that cannot be read back gives ``success=False`` with
    ``readback_error`` set. The returned dictionary is JSON-safe.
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
    from ..RasPrj import get_ras_exe, ras

    if ras_version is None:
        project = ras_object if ras_object is not None else ras
        executable = getattr(project, "ras_exe_path", None)
    else:
        requested = Path(ras_version)
        if requested.is_dir():
            executable = requested / "Ras.exe"
        else:
            executable = get_ras_exe(ras_version)
    geom_text = Path(geom_hdf).with_suffix("")
    guarded_runtime = uses_guarded_wine_completion(executable)
    if not before["needs_native_completion"] and not guarded_runtime:
        return report
    if guarded_runtime:
        try:
            guarded = complete_wine_reference_lines(
                Path(geom_hdf), geom_text, Path(executable), timeout=timeout
            )
            after = reference_line_connectivity(geom_hdf)
        except Exception as exc:
            report.update(attempted=True, success=False, native_success=False, native_error=str(exc))
            return report
        errors = guarded["after_errors"]
        successful = not errors and not after["needs_native_completion"]
        report.update(
            attempted=guarded["attempted"],
            success=successful,
            native_success=not errors if guarded["attempted"] else None,
            native_error=None if successful else (
                "; ".join(errors) or "Missing required reference-line face connectivity"
            ),
            guarded_completion=guarded,
            after=after,
        )
        return report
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
        # Imported here so that a missing optional dependency of RasProcess
        # becomes a failed report rather than an exception from compute_plan.
        from ..RasProcess import RasProcess
    except ImportError as error:
        report.update(
            success=False,
            native_success=False,
            native_error=(
                f"{type(error).__name__}: {error}. Native geometry completion "
                "uses RasProcess, which needs the optional geospatial "
                'dependencies: pip install "ras-commander[full]"'
            ),
        )
        logger.error("Native geometry completion is unavailable: %s", report["native_error"])
        return report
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
    try:
        after = reference_line_connectivity(geom_hdf)
    except Exception as error:  # an unreadable HDF is a failed completion
        report.update(
            success=False,
            after=None,
            readback_error=f"{type(error).__name__}: {error}",
        )
        logger.error(
            "Could not read %s after native geometry completion: %s",
            Path(geom_hdf).name,
            report["readback_error"],
        )
        return report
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


#: Guidance returned when the mapped-drive failure cannot be recovered.
LOCAL_NTFS_GUIDANCE = (
    "HEC-RAS 7.0.x could not complete the 2D reference-line geometry for this "
    "project folder. If the project is on a mapped drive, run it on a local NTFS "
    "disk (for example dest_folder=r'D:\\work\\run'), then copy the results back."
)


WINE_GUIDANCE = (
    "HEC-RAS 7.0.2 under Wine could not prepare complete 2D reference-line "
    "connectivity. Preprocess the same plan on native Windows before staging "
    "it for the native Linux solver, or run the plan on native Windows."
)


def geometry_text_has_2d_reference_lines(geom_text: Union[str, Path]) -> bool:
    """True when a plain-text geometry file assigns a reference line to a 2D area."""
    path = Path(geom_text)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        if line.startswith("Reference Line Storage Area="):
            if line.split("=", 1)[1].strip():
                return True
    return False


def geometry_hdf_state(geom_hdf: Union[str, Path]) -> str:
    """Return ``"present"``, ``"absent"``, or ``"unreadable"`` for a geometry HDF.

    On a mapped network drive a geometry HDF that HEC-RAS deleted and failed
    to recreate can stay listed for a few seconds in a delete-pending state:
    it exists, but opening it fails with ``Permission denied``. That state is
    reported as ``"unreadable"``.
    """
    import h5py

    path = Path(geom_hdf)
    if not path.is_file():
        return "absent"
    try:
        with h5py.File(path, "r"):
            return "present"
    except OSError:
        return "absent" if not path.exists() else "unreadable"


def wait_for_geometry_hdf_release(
    geom_hdf: Union[str, Path], timeout: float = 30.0, interval: float = 1.0
) -> str:
    """Wait until an ``"unreadable"`` geometry HDF is gone or readable; return the state."""
    import time

    deadline = time.monotonic() + max(0.0, timeout)
    state = geometry_hdf_state(geom_hdf)
    while state == "unreadable" and time.monotonic() < deadline:
        time.sleep(interval)
        state = geometry_hdf_state(geom_hdf)
    return state


def hdf_file_version(path: Union[str, Path]) -> Optional[str]:
    """Return the ``File Version`` attribute of an HDF file, or None."""
    import h5py

    try:
        with h5py.File(Path(path), "r") as hdf:
            return _text(hdf.attrs.get("File Version")) or None
    except (OSError, KeyError):
        return None


def geometry_hdf_create_failure(
    console_log: Union[str, Path], geom_hdf: Union[str, Path]
) -> Optional[str]:
    """Return HEC-RAS's diagnostic when it could not create ``geom_hdf``.

    HEC-RAS 7.0.x writes HDF5 diagnostics to the console output that
    ``compute_plan`` captures in ``_compute_p##.log``. On a mapped network
    drive the geometry HDF can fail to be recreated, for example::

        H5Fcreate(): unable to create file
        ... unable to open file: name = 'H:\\...\\Model.g02.hdf', errno = 13,
        error message = 'Permission denied'

    Only an ``H5Fcreate`` failure whose ``name = '...'`` is this exact
    geometry HDF counts. Returns the matching diagnostic line, preferring
    the one that carries the operating-system error, else None.
    """
    path = Path(console_log)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if "H5Fcreate" not in text or "unable to create file" not in text:
        return None
    target = Path(geom_hdf).name.lower()
    matches: List[str] = []
    for line in text.splitlines():
        marker = "name = '"
        start = line.find(marker)
        if start < 0:
            continue
        end = line.find("'", start + len(marker))
        if end < 0:
            continue
        named = line[start + len(marker):end].replace("/", "\\").rsplit("\\", 1)[-1]
        if named.lower() == target:
            matches.append(line.strip())
    for line in matches:
        if "errno" in line:
            return line
    return matches[0] if matches else None
