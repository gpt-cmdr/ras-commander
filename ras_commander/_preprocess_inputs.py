"""Resolve the selected plan's file inputs from its plan and flow files."""

import os
import re
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

from .LoggingConfig import get_logger
from .RasProject import _expand_reference_text, _resolve_reference
from .RasUnsteady import RasUnsteady
from .RasUtils import RasUtils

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


def _setting_bytes(data: bytes) -> bytes:
    """Keep the ``key=value`` and description marker lines, without scanning table rows."""
    spans = {}
    for mark in (b"=", b" DESCRIPTION:"):
        at = data.find(mark)
        while at >= 0:
            end = data.find(b"\n", at)
            end = len(data) if end < 0 else end
            spans[data.rfind(b"\n", 0, at) + 1] = end
            at = data.find(mark, end)
    return b"\n".join(data[start:end] for start, end in sorted(spans.items()))


def _input_lines(path: Path, *, settings_only: bool = False) -> list[str]:
    """Read current and legacy HEC-RAS text files.

    ``settings_only`` drops table rows before decoding, because the tables of a
    flow file can be large.
    """
    data = path.read_bytes()
    if settings_only:
        data = _setting_bytes(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.splitlines()


def _without_descriptions(lines):
    """Drop the free text between description markers."""
    in_description = False
    for line in lines:
        marker = line.strip()
        if marker in _DESCRIPTION_BEGIN:
            in_description = True
        elif marker in _DESCRIPTION_END:
            in_description = False
        elif not in_description:
            yield line


def _file_records(lines):
    """Read HEC-RAS key/value records, preserving repeated declarations."""
    for line in _without_descriptions(lines):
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


def _boundary_dss_inputs(project_file: Path, flow_path: Path, lines: list[str]):
    """Yield the DSS reference of each boundary or gate with Use DSS enabled."""
    lines = list(_without_descriptions(lines))
    for block in RasUnsteady._find_boundary_blocks(lines):
        # A boundary can hold several gates, each with its own DSS settings.
        sections = [{}]
        for label, value in _file_records(lines[block["start_idx"]:block["end_idx"]]):
            if label == "gate name":
                sections.append({})
            sections[-1 if label.startswith("gate ") else 0][label] = value
        for fields in sections:
            for prefix in ("", "Gate "):
                if fields.get((prefix + "Use DSS").casefold(), "").casefold() in _ENABLED:
                    label = prefix + "DSS File"
                    value = fields.get(label.casefold(), "")
                    if not value or (value.casefold() == "dss" and not (flow_path.parent / value).is_file()):
                        value = project_file.with_suffix(".dss").name
                    yield label, value


def _dss_references(project_file: Path, flow_path: Path) -> list[str]:
    """List the distinct DSS references an unsteady flow file has enabled."""
    lines = _input_lines(flow_path, settings_only=True)
    values = [
        value for label, value, _ in _gridded_precipitation_inputs(list(_file_records(lines)))
        if label == "Gridded DSS Filename"
    ]
    values += [value for _, value in _boundary_dss_inputs(project_file, flow_path, lines)]
    return list(dict.fromkeys(values))


def _reference_path(folder: Path, value: str) -> Path | None:
    """Resolve a reference against a project folder, or None when it cannot be."""
    if not value or "\0" in value:
        return None
    try:
        return _resolve_reference(folder / "owner", value)
    except (OSError, ValueError, RuntimeError):
        return None


class _DssInput(NamedTuple):
    """One DSS file an unsteady flow file reads. See ``_dss_inputs``."""

    name: str
    reference: str
    mtime: float | None
    is_output: bool
    readable: bool
    same_in_run: bool


def _probe_file(path: Path | None) -> tuple[float | None, bool]:
    """Return a file's modification time, and whether it can be opened."""
    mtime = None
    try:
        if path is not None and path.is_file():
            mtime = path.stat().st_mtime
            with path.open("rb"):
                return mtime, True
    except (OSError, ValueError):
        pass
    return mtime, False


def _run_reads_same_file(
    value: str, path: Path, folder: Path, run_folder: Path, remote_host: bool,
) -> bool:
    """Whether a run in ``run_folder`` reads the file the original project reads."""
    text = _expand_reference_text(value).replace("\\", "/")
    folder, run_folder = (Path(os.path.normpath(item.absolute())) for item in (folder, run_folder))
    original, used = (Path(os.path.normpath(item / text)) for item in (folder, run_folder))
    if original.is_relative_to(folder) and used == run_folder / original.relative_to(folder):
        return True  # Copied with the project.
    if remote_host and PureWindowsPath(text).drive.endswith(":"):
        return False  # The other computer has its own drives.
    return RasUtils._same_location(used, path)


def _dss_inputs(
    project_file: Path,
    plan_file: Path,
    flow_path: Path,
    run_folder: Path | None = None,
    remote_host: bool = False,
) -> list[_DssInput]:
    """List each DSS file an unsteady flow file reads, once.

    Covers boundaries and gates with ``Use DSS`` enabled and enabled gridded
    precipitation. ``project_file`` is the original project, which decides what
    every reference means. ``run_folder`` is the copy the plan would run in, on
    another computer when ``remote_host`` is set.

    ``mtime`` is None when there is no such file. ``is_output`` marks the project's
    own DSS file and the plan's ``DSS File``, which HEC-RAS also writes.
    """
    folder = project_file.parent
    references = _dss_references(project_file, flow_path)
    if not references:
        return []

    plan_dss = dict(_file_records(_input_lines(plan_file))).get("dss file", "")
    outputs = [project_file.with_suffix(".dss"), _reference_path(folder, plan_dss)]
    inputs = {}
    for value in references:
        path = _reference_path(folder, value)
        mtime, readable = _probe_file(path)
        shown = value.replace("\0", "?") or "(gridded precipitation file name is blank)"
        found = _DssInput(
            name=shown if mtime is None else path.name,
            reference=shown,
            mtime=mtime,
            is_output=path is not None
            and any(output and RasUtils._same_location(path, output) for output in outputs),
            readable=readable,
            same_in_run=path is None or run_folder is None
            or _run_reads_same_file(value, path, folder, run_folder, remote_host),
        )
        # Two references can name one file, and a copy may lose only one of them.
        identity = value if path is None else os.path.normcase(os.path.realpath(path))
        if identity not in inputs or not found.same_in_run:
            inputs[identity] = found
    return list(inputs.values())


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
    # HEC-RAS takes the restart file when both are on.
    if settings.get("use restart", "").casefold() in _ENABLED:
        add_reference(flow_path, "Restart Filename", settings.get("restart filename", ""))
    elif settings.get("use prior ws", "").casefold() in _ENABLED:
        add_reference(flow_path, "Prior WS Filename", settings.get("prior ws filename", ""))

    for label, value, directory in _gridded_precipitation_inputs(records):
        add_reference(flow_path, label, value, directory=directory)

    for label, value in _boundary_dss_inputs(project_file, flow_path, lines):
        add_reference(flow_path, label, value)

    _warn_optional_inputs(flow_path, records)
    return list(missing)
