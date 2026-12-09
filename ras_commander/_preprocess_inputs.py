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
# Plain, geometry (.g##) and unsteady flow (.u##) description markers.
_DESCRIPTION_BEGIN = {"BEGIN DESCRIPTION:", "BEGIN GEOM DESCRIPTION:", "BEGIN FILE DESCRIPTION:"}
_DESCRIPTION_END = {"END DESCRIPTION:", "END GEOM DESCRIPTION:", "END FILE DESCRIPTION:"}
_ADVISORY_INPUTS = {
    "ic file", "initial conditions file",
    "dss import file", "dss import filename", "dss input file", "dss input filename",
}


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
        if line in _DESCRIPTION_BEGIN:
            in_description = True
        elif line in _DESCRIPTION_END:
            in_description = False
        elif not in_description:
            label, separator, value = line.partition("=")
            if separator:
                yield label.strip().casefold(), value.strip().strip('"').strip()


def _warn_if_missing(owner: Path, label: str, value: str) -> None:
    if not value:
        return
    path = None
    try:
        path = _resolve_reference(owner, value)
        if path is not None and path.is_file():
            return
    except (OSError, ValueError, RuntimeError):
        pass
    logger.warning(
        "Could not locate preprocessing reference %s in %s: %s", label, owner.name, path or value,
    )


def _warn_optional_inputs(owner: Path, records: list[tuple[str, str]]) -> None:
    settings = dict(records)
    advisory = set()
    for label, value in records:
        if label in _ADVISORY_INPUTS or (
            label.startswith("observed ") and label.endswith((" dss file", " dss filename"))
        ):
            advisory.add((label, value))

    # Older flow files can carry a prior water surface filename without an enable flag.
    if "use prior ws" not in settings:
        advisory.add(("prior ws filename", settings.get("prior ws filename", "")))
    if settings.get("sediment hotstart type", "0") != "0":
        advisory.add(("sediment hotstart file", settings.get("sediment hotstart file", "")))
    for label, value in sorted(advisory):
        _warn_if_missing(owner, label, value)


def _gridded_precipitation_inputs(records: list[tuple[str, str]]):
    """Yield the file or directory references for enabled gridded precipitation."""
    settings = dict(records)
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
        yield "Gridded DSS Filename", met.get("gridded dss filename", ""), False
    elif source == "gdal raster file(s)":
        filename = met.get("gridded gdal filename", "")
        folder = met.get("gridded gdal folder", "")
        if filename or not folder:
            yield "Gridded GDAL Filename", filename, False
        if folder:
            yield "Gridded GDAL Folder", folder, True


def _missing_preprocess_inputs(
    project_file: Path,
    plan_file: Path,
    geometry_path: Path,
    flow_path: Path | None,
) -> list[str]:
    """Find missing required file and directory references for the selected plan."""
    missing: dict[str, None] = {}

    def check_path(label: str, candidate: Path, *, directory: bool = False) -> bool:
        candidate = candidate.absolute()
        try:
            exists = candidate.is_dir() if directory else candidate.is_file()
            if exists:
                return True
        except OSError as exc:
            missing[f"{label}={candidate} ({exc.strerror or type(exc).__name__})"] = None
            return False
        missing[f"{label}={candidate}"] = None
        return False

    def add_reference(
        owner: Path, label: str, value: str, *, component: bool = False, directory: bool = False,
    ) -> Path | None:
        if not value:
            missing[f"{label} is unset in {owner.absolute()}"] = None
            return None
        if component and _COMPONENT.fullmatch(value):
            candidate = project_file.with_suffix("." + value.lower())
        else:
            try:
                candidate = _resolve_reference(owner, value)
            except (OSError, ValueError, RuntimeError):
                attempted = owner.parent / value.replace("\\", "/")
                missing[f"{label}={attempted.absolute()} (could not resolve path)"] = None
                return None
        if candidate is None:
            missing[f"{label}={value} (could not resolve from {owner.absolute()})"] = None
        elif check_path(label, candidate, directory=directory):
            return candidate
        return None

    # The project catalog lists components for all plans. These checks follow
    # the selected plan's geometry, active flow file and enabled flow settings.
    plan_records = list(_file_records(_input_lines(plan_file)))
    plan = dict(plan_records)
    geometry_ref = plan.get("geom file")
    if geometry_ref:
        add_reference(plan_file, "Geom File", geometry_ref, component=True)
    else:
        check_path("Geom File", geometry_path)

    if plan.get("flow file"):
        flow_path = add_reference(plan_file, "Flow File", plan["flow file"], component=True)
    elif plan.get("unsteady file"):
        flow_path = add_reference(plan_file, "Unsteady File", plan["unsteady file"], component=True)
    elif flow_path is not None and not check_path("Flow File", flow_path):
        flow_path = None
    _warn_optional_inputs(plan_file, plan_records)

    if flow_path is None or not _UNSTEADY.fullmatch(flow_path.suffix):
        return list(missing)

    lines = _input_lines(flow_path)
    records = list(_file_records(lines))
    settings = dict(records)
    if settings.get("use prior ws", "").casefold() in _ENABLED:
        add_reference(flow_path, "Prior WS Filename", settings.get("prior ws filename", ""))
    if settings.get("use restart", "").casefold() in _ENABLED:
        add_reference(flow_path, "Restart Filename", settings.get("restart filename", ""))

    for label, value, directory in _gridded_precipitation_inputs(records):
        add_reference(flow_path, label, value, directory=directory)

    for block in RasUnsteady._find_boundary_blocks(lines):
        fields = dict(_file_records(lines[block["start_idx"]:block["end_idx"]]))
        for prefix in ("", "Gate "):
            if fields.get((prefix + "Use DSS").casefold(), "").casefold() in _ENABLED:
                label = prefix + "DSS File"
                value = fields.get(label.casefold(), "")
                if not value or (value.casefold() == "dss" and not (flow_path.parent / value).is_file()):
                    value = str(project_file.with_suffix(".dss").absolute())
                add_reference(flow_path, label, value)

    _warn_optional_inputs(flow_path, records)
    return list(missing)
