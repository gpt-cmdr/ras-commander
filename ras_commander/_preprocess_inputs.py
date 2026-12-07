"""Check the selected plan's file inputs before native preprocessing."""

import re
from pathlib import Path

from .LoggingConfig import get_logger
from .RasProject import _resolve_reference
from .RasUnsteady import RasUnsteady

logger = get_logger(__name__)

_COMPONENT = re.compile(r"[a-z]\d{1,3}", re.IGNORECASE)
_UNSTEADY = re.compile(r"\.u\d{1,3}", re.IGNORECASE)
_ENABLED = {"true", "1", "-1", "yes"}
_ADVISORY_INPUTS = (
    "ic file", "initial conditions file", "prior ws filename",
    "dss import file", "dss import filename", "dss input file", "dss input filename",
)


def _input_lines(path: Path) -> list[str]:
    """Read current and legacy HEC-RAS text files."""
    try:
        return path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return path.read_text(encoding="cp1252", errors="replace").splitlines()


def _file_records(lines):
    """Read HEC-RAS key/value records, preserving repeated declarations."""
    in_description = False
    for line in lines:
        line = line.strip()
        if line == "BEGIN DESCRIPTION:":
            in_description = True
        elif line == "END DESCRIPTION:":
            in_description = False
        elif not in_description:
            label, separator, value = line.partition("=")
            if separator:
                yield label.strip().casefold(), value.strip().strip('"').strip()


def _warn_if_missing(owner: Path, label: str, value: str, *, directory: bool = False) -> None:
    if not value:
        return
    try:
        path = _resolve_reference(owner, value)
        exists = path is not None and (path.is_dir() if directory else path.is_file())
    except (OSError, ValueError, RuntimeError):
        # A stale or inaccessible optional path must never refuse launch.
        exists = False
    if not exists:
        logger.warning("Could not locate preprocessing reference %s in %s: %s", label, owner.name, value)


def _warn_optional_inputs(owner: Path, records: list[tuple[str, str]]) -> None:
    settings = dict(records)
    for label in _ADVISORY_INPUTS:
        _warn_if_missing(owner, label, settings.get(label, ""))
    if settings.get("use restart", "").casefold() in _ENABLED:
        _warn_if_missing(owner, "restart filename", settings.get("restart filename", ""))
    if settings.get("sediment hotstart type", "0") != "0":
        _warn_if_missing(owner, "sediment hotstart file", settings.get("sediment hotstart file", ""))

    if settings.get("precipitation mode", "").casefold() != "enable":
        return
    prefix = "precipitation|"
    met = dict(_file_records(
        value[len(prefix):]
        for label, value in records
        if label == "met bc" and value.casefold().startswith(prefix)
    ))
    if met.get("mode", "").casefold() != "gridded":
        return
    source = met.get("gridded source", "").casefold()
    if source == "dss":
        _warn_if_missing(owner, "gridded dss filename", met.get("gridded dss filename", ""))
    elif source == "gdal raster file(s)":
        _warn_if_missing(owner, "gridded gdal filename", met.get("gridded gdal filename", ""))
        _warn_if_missing(owner, "gridded gdal folder", met.get("gridded gdal folder", ""), directory=True)


def _missing_preprocess_inputs(
    project_file: Path,
    plan_file: Path,
    geometry_path: Path,
    flow_path: Path | None,
) -> list[str]:
    """Find missing geometry, flow and enabled boundary DSS files for this plan."""
    missing: dict[str, None] = {}

    def add_reference(owner: Path, label: str, value: str, *, component: bool = False) -> Path | None:
        if component and _COMPONENT.fullmatch(value):
            candidate = project_file.with_suffix("." + value.lower())
        else:
            candidate = _resolve_reference(owner, value)
        if candidate is None:
            missing[f"{owner.name} ({label}={value})"] = None
        elif not candidate.is_file():
            missing[str(candidate)] = None
        return candidate

    # The project catalog lists components for all plans. Only the selected
    # plan's links identify the geometry and flow files used for this launch.
    plan_records = list(_file_records(_input_lines(plan_file)))
    plan = dict(plan_records)
    geometry_ref = plan.get("geom file")
    if geometry_ref:
        add_reference(plan_file, "geom file", geometry_ref, component=True)
    elif not geometry_path.is_file():
        missing[str(geometry_path)] = None

    flow_ref = plan.get("flow file") or plan.get("unsteady file")
    if flow_ref:
        flow_path = add_reference(plan_file, "flow file", flow_ref, component=True)
    elif flow_path is not None and not flow_path.is_file():
        missing[str(flow_path)] = None
    _warn_optional_inputs(plan_file, plan_records)

    if flow_path is None or not _UNSTEADY.fullmatch(flow_path.suffix) or not flow_path.is_file():
        return list(missing)

    lines = _input_lines(flow_path)
    for block in RasUnsteady._find_boundary_blocks(lines):
        fields = dict(_file_records(lines[block["start_idx"]:block["end_idx"]]))
        for prefix in ("", "gate "):
            label = prefix + "dss file"
            value = fields.get(label, "")
            if value and fields.get(prefix + "use dss", "").casefold() in _ENABLED:
                if value.casefold() == "dss" and not (flow_path.parent / value).is_file():
                    value = project_file.with_suffix(".dss").name
                add_reference(flow_path, label, value)

    _warn_optional_inputs(flow_path, list(_file_records(lines)))
    return list(missing)
