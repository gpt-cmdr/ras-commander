"""Check declared file inputs before the native preprocessing launch."""

import re
from pathlib import Path

from .RasProject import _resolve_reference
from .RasUnsteady import RasUnsteady

# Project component declarations use extensions relative to the project stem.
_COMPONENT_KEYS = {
    "plan file", "geom file", "flow file", "steady file",
    "unsteady file", "quasisteady file", "quasi-steady file", "sediment file",
    "hd file", "water quality file", "wq file", "siam file",
    "unsteady encroach base plan file",
}
_NAMED_INPUT_KEYS = {
    "ic file", "initial conditions file", "prior ws filename",
    "dss import file", "dss import filename", "dss input file", "dss input filename",
}
_FILE_LABEL = re.compile(r"(?:^|[ |])(?:file(?: ?name| path)?)$")
_COMPONENT = re.compile(r"[a-z][0-9]{1,3}", re.IGNORECASE)
_OUTPUT_LABELS = {
    "adh filename", "dss export filename", "dxf filename", "gradation file name",
}
_ENABLED = {"true", "1", "-1", "yes"}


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


def _file_declarations(records):
    """Yield file inputs while excluding paths to outputs and inactive settings."""
    settings = dict(records)
    for label, value in records:
        if not value or label.startswith(("write ", "output ", "observed ")):
            continue
        if label in _OUTPUT_LABELS or " output " in label:
            continue
        if label in _COMPONENT_KEYS or label in _NAMED_INPUT_KEYS:
            yield label, value
            continue
        if label in {"dss file", "gate dss file"}:
            # The plan/project DSS File is the output destination. Boundary
            # DSS File records are handled per block, using their Use DSS flag.
            continue
        if label == "restart filename":
            if settings.get("use restart", "true").casefold() in _ENABLED:
                yield label, value
            continue
        if label == "sediment hotstart file" and settings.get("sediment hotstart type") == "0":
            continue
        if _FILE_LABEL.search(label) and (
            "." in value or "/" in value or "\\" in value
        ):
            yield label, value


def _missing_preprocess_inputs(
    project_file: Path,
    plan_file: Path,
    geometry_path: Path,
    flow_path: Path | None,
) -> list[str]:
    """Find missing declared input files before a plan or project is changed."""
    paths = dict.fromkeys((geometry_path,))
    directories = {}
    unresolved = {}
    plan_flows = {}

    def add_reference(
        owner: Path, label: str, value: str, *, directory: bool = False,
    ) -> Path | None:
        if label in _COMPONENT_KEYS and _COMPONENT.fullmatch(value):
            candidate = project_file.with_suffix("." + value.lower())
        else:
            candidate = _resolve_reference(owner, value)
        if candidate is None:
            unresolved[f"{owner.name} ({label}={value})"] = None
        elif directory:
            directories[candidate] = None
        else:
            paths[candidate] = None
        return candidate

    for owner in (plan_file, project_file):
        records = list(_file_records(_input_lines(owner)))
        for label, value in _file_declarations(records):
            candidate = add_reference(owner, label, value)
            if owner == plan_file and label in {"flow file", "unsteady file"} and candidate:
                plan_flows[candidate] = None

    if flow_path is not None and not plan_flows:
        paths[flow_path] = None
        plan_flows[flow_path] = None

    for owner in plan_flows:
        if not re.fullmatch(r"\.u\d{1,3}", owner.suffix, flags=re.IGNORECASE) or not owner.is_file():
            continue
        lines = _input_lines(owner)
        records = list(_file_records(lines))
        for label, value in _file_declarations(records):
            add_reference(owner, label, value)
        for block in RasUnsteady._find_boundary_blocks(lines):
            fields = dict(_file_records(lines[block["start_idx"]:block["end_idx"]]))
            for prefix in ("", "gate "):
                value = fields.get(prefix + "dss file", "")
                if value and fields.get(prefix + "use dss", "").casefold() in _ENABLED:
                    if value.casefold() == "dss" and not (owner.parent / value).is_file():
                        value = project_file.with_suffix(".dss").name
                    add_reference(owner, prefix + "dss file", value)

        settings = dict(records)
        if settings.get("precipitation mode", "").casefold() == "enable":
            prefix = "precipitation|"
            met = dict(
                _file_records(
                    value[len(prefix):]
                    for key, value in records
                    if key == "met bc" and value.casefold().startswith(prefix)
                )
            )
            if met.get("mode", "").casefold() == "gridded":
                source = met.get("gridded source", "").casefold()
                if source == "dss" and met.get("gridded dss filename"):
                    add_reference(owner, "gridded dss filename", met["gridded dss filename"])
                elif source == "gdal raster file(s)":
                    if met.get("gridded gdal filename"):
                        add_reference(owner, "gridded gdal filename", met["gridded gdal filename"])
                    if met.get("gridded gdal folder"):
                        add_reference(
                            owner, "gridded gdal folder", met["gridded gdal folder"], directory=True,
                        )

    missing = [str(path) for path in paths if not path.is_file()]
    missing.extend(str(path) for path in directories if not path.is_dir())
    return missing + list(unresolved)
