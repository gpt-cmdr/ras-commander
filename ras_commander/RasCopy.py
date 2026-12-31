"""Plan and make a self-contained project copy without starting HEC-RAS."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import cache
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import posixpath
import re
from typing import Iterable
from xml.parsers import expat

import h5py
import numpy as np

from ._copy_project import CopyBlocked, CopyChanged, CopyResult, _CloudFile, _observe, _read_bytes, make_copy
from ._preprocess_inputs import _without_descriptions
from ._ras_text import _split_ras_records
from .Decorators import log_call
from .fast_hdf import read_attr, read_dataset, reraise_required
from .LoggingConfig import get_logger
from .RasUtils import RasUtils

logger = get_logger(__name__)
__all__ = ["CopyPlan", "RasCopy", "CopyBlocked", "CopyChanged", "CopyResult"]


@dataclass(frozen=True)
class CopyPlan:
    """Versioned copy inventory. Sizes count source bytes before path edits."""

    files: list[dict]
    changes: list[dict]
    paths: list[dict]
    plans: dict[str, dict]
    omitted: list[dict]
    sizes: dict[str, int]
    answer: str
    results: str
    limitations: list[str]
    schema: str = "ras-commander.copy-plan"
    version: int = 1

    @property
    def fingerprint(self) -> str:
        """Identify this inventory, including choices and reasons, not file contents or dates.

        A run in the source changes prepared files and results. When they are not copied, what is
        said of them is not part of it: records marked ``excluded``, why a plan is prepared again,
        and the size of the choice for results that was not made.
        """
        known = self.to_dict()
        known["sizes"] = known["sizes"].get(self.results)
        for key in ("paths", "omitted"):
            known[key] = [record for record in known[key] if not record.get("excluded")]
        for plan in known["plans"].values():
            plan.pop("preparation_reason", None)
        payload = json.dumps(known, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    def to_dict(self) -> dict:
        """Return detached JSON-compatible records, including absolute source names."""
        return asdict(self)


_OFF, _UNKNOWN = "switched off", "not understood"
_UNCERTAIN = "not known whether HEC-RAS reads it"

# Exact keys, grouped by the reason for following them. A suffix or a file
# extension alone cannot establish what the program does with a reference.
_COMPONENTS = ("plan file", "geom file", "flow file", "unsteady file", "quasiunsteady file",
              "quasi-steady file", "quasisteady file", "sediment file", "water quality file", "wq file")
_RULES = [
    ("text", _COMPONENTS,
     "run", "The project and plan select the model inputs."),
    ("text", ("dss file", "dss filename", "gate dss file", "gate dss filename", "specific gage file"),
     "run", "Boundary and gate data are inputs. Plan and project DSS outputs must be writable."),
    ("text", ("restart filename", "prior ws filename", "hotstart file", "sediment hotstart file", "prior plan file",
              "initial conditions file", "initial condition file", "ic file"),
     "run", "Initial conditions depend on the named state or earlier result."),
    ("text", ("output dss", "dss export filename", "gradation file name"),
     "run", "The computation can write these outputs."),
    ("weather", ("gridded dss filename", "point dss filename", "gridded gdal filename", "point gdal filename"),
     "run", "Active meteorological forcing supplies the solver."),
    ("geometry", ("geom raster", "gis dtm", "gis stream layer", "gis cross section layer"),
     "history", "These GeoRAS records identify the sources of imported geometry."),
    ("project", ("dxf filename",), "map", "The DXF is a background drawing."),
    ("plan", ("adh filename",), "unknown", "The AdH boundary link has no verified read or write direction."),
    ("mapper", ("filename", "geometryhdf", "outputfilename", "storedfilename"),
     "map", "Mapper displays layers and creates stored maps independently of computation."),
    ("mapper", ("folder",), "history", "Mapper remembers file picker locations."),
    ("xml", ("dss file",), "run", "Sediment and quasi-steady XML name DSS inputs."),
    ("vrt", ("sourcefilename",), "prepare", "A virtual raster depends on the referenced tiles."),
    ("hdf", ("terrain filename", "land cover filename", "projection filename", "projection"),
     "prepare", "Geometry processing can rebuild spatial inputs and hydraulic property tables."),
    ("hdf", ("infiltration filename", "soils filename", "soil filename", "percent impervious filename",
             "sediment bed material filename", "bed material filename"),
     "prepare", "Geometry may need the source layer to rebuild cell properties."),
    ("hdf", ("file", "virtual dependencies", "external link"), "prepare", "The spatial layer depends on these external files."),
    ("hdf", ("dss filename", "dss file"), "run", "The HDF identifies an external time series."),
    ("hdf", ("gdal filename",), "run", "A meteorological raster may supply forcing."),
    ("hdf", ("project filename", "project file name", "geometry filename", "plan filename", "flow filename"),
     "history", "These identify the model that produced the HDF."),
    ("context", ("optional result",), "history", "A new computation replaces this result."),
]
_PURPOSE = {(scope, key): (purpose, why) for scope, keys, purpose, why in _RULES for key in keys}
_ROLES = dict(g="geometry", u="flow", f="flow", q="flow", s="sediment", w="water quality", p="plan")
_SLOT = re.compile(r"[gufqswp]\d{2,}", re.I)
_PATH = re.compile(r"\\|^(?:[a-z]:|\.{0,2}/)|/[\w.-]+\.[a-z]|"
                   r"\.(?:dss|hdf|tiff?|vrt|shp|prj|rst|nc|grb2?|xml|csv|txt|bin|dat|[pgufsqw]\d+)\b", re.I)
_BARE = re.compile(r"[\w.-]+(?:/[\w.-]+|\.[a-z]{2,8})", re.I)
_LAYERS = {"landcover": "land cover", "terrain": "terrain", "infiltration": "infiltration",
           "impervious": "impervious", "bedmaterial": "bed material", "soil": "soils",
           "projection": "projection", "dss": "DSS"}


_SPATIAL = {"terrain", "land cover", "infiltration", "impervious", "bed material", "soils"}


def _kind(label, value):
    ext = Path(value).suffix.lower()
    if ext in (".prj", ".dss", ".shp"):
        return {".prj": "projection", ".dss": "DSS", ".shp": "map layer"}[ext]
    if re.search(r"\.p\d+\.hdf$", value, re.I):
        return "result"
    compact = label.lower().replace(" ", "")
    return next((kind for key, kind in _LAYERS.items() if key in compact), "map layer")


def _decode(data):
    if b"\0" in data:
        data = re.sub(rb"(?<=[,=])\0+(?=,|\r|\n|$)", b"", data)
    if re.search(rb"[\x00-\x08\x0e-\x1f]", data):
        raise ValueError("binary or UTF-16 text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeError:
        return data.decode("cp1252")


def _records(text, *, flow=False):
    previous = ""
    # The shared filter yields the original lines. Keep their source positions.
    def numbered():
        nonlocal n
        for n, record in enumerate(_split_ras_records(text, keepends=False), 1):
            yield record

    n = 0
    numeric = re.compile(r"[\d .,E+\t-]*", re.I)
    for line in _without_descriptions(numbered(), flow=flow):
        if numeric.fullmatch(line):
            continue
        key, sep, val = line.partition("=")
        if not sep:
            if not _PATH.search(line):
                continue
            key, val = previous, line
        key = key.strip().lower()
        # Preserve a trailing space in a filename for Windows validation.
        if key.endswith(("file", "filename", "file name")) and _PATH.search(val):
            val = val.lstrip().strip('"')
        else:
            val = val.strip().strip('"')
        previous = "output dss" if key == "write dss file" and val.lower() in ("t", "true", "1", "-1") else ""
        if key.endswith("met bc") and "|" in val:
            variable, setting = val.split("|", 1)
            key, _, val = setting.partition("=")
            key = variable.lower() + "|" + key.strip().lower()
            val = val.strip().strip('"')
        if val and (key.endswith(("file", "filename", "file name", "folder", "mode", "source",
                                  "read hdf5 sediment hotstart", "use restart", "use prior ws", "use dss",
                                  "gate name", "boundary location", "current plan", "point interpolation"))
                    or _PATH.search(val) or _BARE.fullmatch(val)):
            yield n, line, key, val


def _weather_off(settings, variable, field=""):
    modes = settings[variable + "|mode"]
    if (variable == "precipitation" and settings["precipitation mode"] == {"disable"}
            or variable.startswith("wind ") and settings["wind mode"]
            and settings["wind mode"] <= {"no wind forces", "disable"}
            or modes in ({"none"}, {"constant"}, {"disable"})):
        return True
    parts = field.split()
    if len(parts) < 2 or parts[0] not in ("point", "gridded"):
        return False
    sources = settings[variable + "|" + parts[0] + " source"]
    return (modes in ({"point"}, {"gridded"}) and parts[0] not in modes
            or bool(sources) and all(s.split()[0] != parts[1] for s in sources))


def _weather_errors(rows, settings):
    for n, _, key, val in rows:
        variable, _, field = key.partition("|")
        if key in ("precipitation mode", "wind mode"):
            variable = key.split()[0]
            if val.lower() in ("disable", "no wind forces"):
                continue
            if variable == "wind":
                pair = {"eulerian fields": ("velocity x", "velocity y"),
                        "speed/direction": ("speed", "direction")}.get(val.lower(), ())
                if pair and all(settings[f"wind {part}|mode"] and
                                not settings[f"wind {part}|mode"] & {"none", "disable"} for part in pair):
                    continue
            elif any(k.startswith(variable) and k.endswith(("|mode", " filename")) for k in settings):
                continue
            yield dict(line=n, old="", detail=f"not understood ({variable} input)", needed_for="unknown")
        elif field == "mode" and not _weather_off(settings, variable):
            mode = val.lower()
            prefix = variable + "|" + mode + " "
            sources = {s.split()[0] for s in settings[prefix + "source"]}
            if mode == "point" and sources == {"table"} and len(settings[key]) == 1:
                continue
            if not sources:
                sources = {s for s in ("dss", "gdal") if settings[prefix + s + " filename"]}
                if not sources and mode == "point" and settings[prefix + "interpolation"] and len(settings[key]) == 1:
                    continue
            if (len(settings[key]) != 1 or mode not in ("point", "gridded")
                    or len(sources) != 1 or not sources <= {"dss", "gdal"}):
                yield dict(line=n, old="", detail=f"not understood ({variable} {mode} source)",
                           needed_for="unknown")
            else:
                source, = sources
                if not settings[prefix + source + " filename"]:
                    yield dict(line=n, old="", detail=f"missing {variable} {mode} {source} filename")


def _text(text, role, settings=None, *, unsteady=False):
    """Keep switches local to each boundary, gate and weather variable."""
    rows = list(_records(text, flow=unsteady))
    if settings is None:
        settings = defaultdict(set)
    switches = defaultdict(set)
    groups = {}
    boundary = gate = 0
    for n, _, key, val in rows:
        if key == "boundary location":
            boundary += 1
        if key == "gate name":
            gate += 1
        groups[n] = boundary, gate
        if key in ("dss filename", "gate dss filename"):
            key = key.removesuffix("name")
        if key in ("use dss", "gate use dss", "gate dss file", "dss file"):
            switches[boundary, gate if key.startswith("gate") else None, key].add(val.lower())
        else:
            settings[key].add(val.lower())
    off = {"false", "0", "no"}
    for switch, name in (("use restart", "Restart Filename"), ("use prior ws", "Prior WS Filename"),
                         ("read hdf5 sediment hotstart", "Sediment Hotstart File")):
        if settings[switch] - off and not settings[name.lower()]:
            n = next(n for n, _, k, _ in rows if k == switch)
            yield dict(line=n, old="", detail="missing " + name), "restart", _UNKNOWN
    for issue in _weather_errors(rows, settings):
        yield issue, "weather", _UNKNOWN
    inherited = {b for (b, g, k), values in switches.items()
                 if k == "gate use dss" and values - off and not switches.get((b, g, "gate dss file"))}
    for n, line, key, val in rows:
        b, g = groups[n]
        if key in ("use dss", "gate use dss") and val.lower() not in off:
            own = key.startswith("gate") and switches[b, g, "gate dss file"]
            if not own and not switches[b, None, "dss file"]:
                yield dict(line=n, old="", detail="missing DSS File"), "DSS", _UNKNOWN
            continue
        variable, _, field = key.rpartition("|")
        access, kind = "read", _kind(field, val)
        if key in ("current plan", "wind mode") or (
                key.endswith(("dss path", "pathname")) and val.startswith("/") and val.endswith("/")):
            continue
        if (field in {"river reach", "reach", "junction", "storage area", "boundary location", "river"}
                or field.rpartition(" ")[2] in {"title", "identifier", "id", "units", "station", "stations", "names"}
                or field.endswith(" name") and not field.endswith("file name")):
            continue
        if (key in _COMPONENTS or key == "prior plan file") and _SLOT.fullmatch(val):
            kind = _ROLES[val[0].lower()]
            if kind == "plan" and role != "project":
                kind = "result"
        elif key == "write dss file" and not _PATH.search(val):
            continue
        elif key == "output dss" or (role in ("plan", "project") and (
                key == "dss file" or key.endswith(("dss export filename", "gradation file name")))):
            access = "written"
        elif field.endswith(("dss file", "dss filename", "gdal filename", "gdal folder",
                             "restart filename", "prior ws filename", "hotstart file", "specific gage file")):
            if key == "restart filename":
                kind = "restart"
                if settings["use restart"] and settings["use restart"] <= off:
                    access = _OFF
            # HEC-RAS 6.6 and 7.0.2 ignore the file, even a missing one, without
            # this switch. With it, a missing file stops the computation.
            if key == "prior ws filename" and settings["use prior ws"] <= off:
                access = _OFF
            if (key == "sediment hotstart file" and settings["read hdf5 sediment hotstart"]
                    and settings["read hdf5 sediment hotstart"] <= off):
                access = _OFF
            if key in ("dss file", "gate dss file", "dss filename", "gate dss filename"):
                switch = key.removesuffix("name").replace("dss file", "use dss")
                flags = switches[b, g if key.startswith("gate") else None, switch]
                if flags and flags <= off and (key.startswith("gate") or b not in inherited):
                    access = _OFF
            if variable and _weather_off(settings, variable, field):
                access = _OFF
            if field.endswith("gdal folder") and access != _OFF:
                access = _UNKNOWN
        elif key == "geom raster":
            val = re.sub(r"(?:,\s*[-+.\d]+)+$", "", val).strip('"')
        elif ("hdf", key) in _PURPOSE and kind in _SPATIAL:
            yield dict(line=n, old=val, key=key, rule=("hdf", key)), kind, access
            continue
        elif key in ("gis dtm", "gis stream layer", "gis cross section layer", "dxf filename", "adh filename"):
            pass
        elif key.endswith((" filename", " file name")) or _PATH.search(val) or _BARE.fullmatch(val) or (
                key.endswith(" file") and not re.fullmatch(r"[-\d TF]+", val)):
            access = _UNKNOWN
        else:
            continue
        scope = "weather" if variable else role if (role, field) in _PURPOSE else "text"
        yield dict(line=n, old=val, key=key, rule=(scope, field)), kind, access


def _hdf(path):
    """Visit hard-linked objects once. Only read small path datasets."""
    found = []
    imported = False

    def visit(_, obj):
        nonlocal imported
        if isinstance(obj, h5py.Group):
            # Hard and soft links stay in this file. External links, raw
            # dataset storage and virtual dataset mappings can cross files.
            links = []

            def external(raw, info):
                if info.type == h5py.h5l.TYPE_EXTERNAL:
                    links.append(raw)

            obj.id.links.iterate(external, info=True)
            for name in links:
                filename = obj.get(name, getlink=True).filename
                label = f"{obj.name.rstrip('/')}/{name.decode()}"
                if PureWindowsPath(filename).name != filename or PureWindowsPath(filename).suffix.lower() != ".hdf":
                    raise ValueError(f"external link {label} to {filename}")
                loc = dict(object=label, attribute="External Link", old=filename, rule=("hdf", "external link"))
                found.append((loc, "map layer", "read"))
        elif isinstance(obj, h5py.Dataset):
            if obj.is_virtual:
                sources = ", ".join(s.file_name for s in obj.virtual_sources())
                raise ValueError(f"virtual dataset {obj.name} from {sources}")
            if obj.external:
                raise ValueError(f"external storage {obj.name} in {obj.external[0][0]}")
            if obj.name == "/Event Conditions/Meteorology/Precipitation/Imported Raster Data/Values" and obj.size:
                imported = True
        fields = [(name, False) for name in obj.attrs]
        if isinstance(obj, h5py.Dataset):
            label = obj.name.rsplit("/", 1)[-1]
            if ("hdf", label.lower()) in _PURPOSE and h5py.check_string_dtype(obj.dtype):
                fields.append((label, True))
        for attr, dataset in fields:
            key = attr.lower()
            if not any(word in key for word in ("file", "virtual dependencies", "projection", "terrain",
                                                "land cover", "infiltration", "impervious", "bed material")):
                continue
            info = obj.id if dataset else obj.attrs.get_id(attr)
            if info.shape is None or info.dtype.kind not in "OSU":
                continue
            if info.get_storage_size() > 65536 or info.get_space().get_simple_extent_npoints() > 256:
                raise ValueError(f"large attribute {obj.name} {attr}")
            for i, raw in enumerate(np.asarray(read_dataset(obj) if dataset else read_attr(obj, attr)).flat):
                val = (_decode(raw) if isinstance(raw, bytes) else str(raw)).strip(" \0")
                if key == "projection" and re.match(r"^\w+\s*[\[(]", val):
                    continue
                if not val or not (_PATH.search(val) or ("file" in key and _BARE.fullmatch(val))):
                    continue
                loc = dict(object=obj.name, attribute=attr, index=i, old=val, rule=("hdf", key))
                if dataset:
                    loc["dataset"] = True
                kind = _kind(key, val)
                if key == "virtual dependencies" and val.lower().endswith(".hdf"):
                    kind = "land cover"
                if key in ("project filename", "project file name", "geometry filename", "plan filename", "flow filename"):
                    access = _OFF
                elif ("hdf", key) in _PURPOSE:
                    access = "read"
                else:
                    access = _UNKNOWN
                found.append((loc, kind, access))

    with h5py.File(path, "r", locking=False) as h:
        if re.search(r"\.p\d+\.hdf$", path.name, re.I) and (
                not isinstance(h.get("Results", getlink=True), h5py.HardLink) or not isinstance(h["Results"], h5py.Group)):
            raise ValueError("plan HDF has no local Results group")
        visit("", h)
        h.visititems(visit)
        virtual = ("Dependency Classifications" in h and "Virtual Dependencies" in h.attrs
                   and "Raster Map" not in h)
    return found, imported, virtual


def _xml(text):
    """Keep exact element spans so that a removed Mapper layer takes its children."""
    data = text.encode()
    parser = expat.ParserCreate()
    stack, nodes = [], []

    def start(tag, attrs):
        node = dict(tag=tag.lower(), attrs={k.lower(): v for k, v in attrs.items()},
                    start=parser.CurrentByteIndex, line=parser.CurrentLineNumber, text="")
        stack.append(node)
        nodes.append(node)

    def end(_):
        node = stack.pop()
        at = parser.CurrentByteIndex
        opening = data[node["start"]:at]
        empty = opening.endswith(b"/>") and b"<" not in opening[1:]
        node["end"] = at if empty else data.index(b">", at) + 1

    def characters(value):
        if stack:
            stack[-1]["text"] += value

    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.CharacterDataHandler = characters
    parser.Parse(text, True)
    return data, nodes


class _Inventory:
    def __init__(self, project, selected, full, read, resolve, drives):
        self.project, self.root = project, project.parent
        self.drives = drives
        self.full, self.read, self.resolve = full, read, resolve
        self.files, self.places, self.groups = {}, {}, {}
        self.paths, self.changes, self.omitted = [], [], []
        self.plans = {n: dict(can_run=True, blockers=[], prepare_again=True) for n in selected}
        self.owners = defaultdict(set)
        self.links = defaultdict(set)
        self.faults = defaultdict(list)
        self.used = set()
        self.selected_components = set()
        self.context = {}
        self.warnings = set()
        self.missing = {}
        self.deferred = []
        self.rebuild = False
        self.mapper = resolve(self.root, project.stem + ".rasmap")

    def place(self, path, kind):
        if path not in self.places:
            shape = kind in ("map layer", "projection") and (
                self.resolve(path.parent, path.stem + ".shp").is_file() or path.name.lower().endswith(".shp.xml"))
            if path.is_relative_to(self.root) and not ((kind == "projection" or shape) and path.parent == self.root):
                dest = path.relative_to(self.root)
            else:
                # Sidecars from the same source directory must travel together.
                folder = "Map layer" if shape else "DSS" if kind == "DSS" else kind.capitalize()
                group = (folder, path.parent)
                if group not in self.groups:
                    i = len(self.groups) + 1
                    base = self.resolve(self.root, folder)
                    while (base / str(i)).exists() or Path(folder, str(i)) in self.groups.values():
                        i += 1
                    self.groups[group] = Path(folder, str(i))
                dest = self.groups[group] / path.name
            self.places[path] = dest.as_posix()
        return self.places[path]

    def omit(self, source, reason, **loc):
        self.omitted.append(dict(source=str(source), reason=reason, **loc))

    def missing_file(self, parent, row, source):
        # Group mentions for the project report. Keep the dependency edges
        # separate so two plans reading the same file see only their own lines.
        key = str(source).replace("\\", "/").casefold()
        if key not in self.missing:
            self.missing[key] = dict(source=str(source), reason="already missing", places=[])
            self.omitted.append(self.missing[key])
        self.missing[key]["places"].append(row)
        if row["needed_for"] in ("run", "prepare"):
            owner = source if parent == self.project and isinstance(source, Path) else parent
            self.faults[owner].append(dict(row, reason="already missing", source=str(source)))

    def reference(self, parent, loc, kind, access, *, excluded=False):
        if (self.deferred is not None and not excluded and access == "read"
                and _PURPOSE.get(loc.get("rule"), (None,))[0] in ("map", "history")):
            self.deferred.append((parent, loc, kind, access))
            return
        loc = loc.copy()
        rule = loc.pop("rule", None)
        if "detail" in loc:
            if not excluded:
                loc.setdefault("needed_for", "run")
                self.faults[parent].append(dict(file=str(parent), **loc, reason=loc["detail"]))
            return
        if self.context.get(parent) == "history":
            rule = ("context", "optional result")
            if access == _UNKNOWN:
                access = _OFF
        elif self.context.get(parent) == "map" and rule in _PURPOSE:
            rule = ("mapper", "filename")
        purpose, why = _PURPOSE.get(rule, ("unknown", "Unrecognized reference."))
        row = dict(file=str(parent), **loc, access=access, kind=kind, needed_for=purpose, rationale=why)
        self.paths.append(row)
        old = row["old"]
        if excluded:
            row["excluded"] = True
            return
        if rule and rule[0] == "geometry" and purpose == "history":
            self.omit(old, "import history", **row)
            return
        if access == _OFF:
            self.omit(old, "calculation history" if "object" in loc else _OFF, **row)
            return
        if purpose == "unknown" and rule in _PURPOSE:
            self.faults[parent].append(dict(row, reason=_UNCERTAIN))
        elif purpose == "unknown" or access == _UNKNOWN:
            row.update(access=_UNKNOWN, needed_for="unknown")
            self.faults[parent].append(dict(row, reason=_UNKNOWN))
            self.omit(old, _UNKNOWN, **row)
            return
        token = old.lower()
        shorthand = _SLOT.fullmatch(token) and kind in (*_ROLES.values(), "result")
        if shorthand:
            name = self.project.stem + "." + token + (".hdf" if kind == "result" else "")
            if kind != "result":
                self.used.add(token)
                if parent != self.project:
                    self.selected_components.add(token)
        elif token == "dss" and kind == "DSS":
            name = self.project.stem + ".dss"
        else:
            name = old
        win = PureWindowsPath(name)
        optional = purpose in ("map", "history") and access == "read"
        if optional and name.endswith("."):
            self.missing_file(parent, row, old)
            return
        if any(re.search(r'[\x00-\x1f<>:"|?*]', part) or part.endswith((" ", "."))
               or RasUtils.is_windows_reserved_name(part.split(".", 1)[0].rstrip())
               for part in win.parts if part not in (win.anchor, "..")):
            row.update(access=_UNKNOWN)
            if not optional:
                self.faults[parent].append(dict(row, reason="invalid Windows path"))
            self.omit(old, "invalid Windows path", **row)
            return
        foreign = win.drive and (os.name != "nt" or (
            len(win.drive) == 2 and self.drives is not None and win.drive.upper() not in self.drives))
        if foreign:
            # A Windows drive is never a relative directory on Linux.
            if access == "read":
                self.missing_file(parent, row, old)
                return
            target = Path(win.drive + "/", *win.parts[1:]) if os.name == "nt" else Path("/", win.drive, *win.parts[1:])
        else:
            target = self.resolve(parent.parent, name)
            if kind == "DSS" and not win.suffix and not target.exists():
                target = self.resolve(parent.parent, name + ".dss")
        if not win.name or win.name == ".." or (not foreign and target.is_dir()) or (
                shorthand and (target.parent != self.root or target.name.casefold() != name.casefold())):
            row.update(access=_UNKNOWN)
            if not optional:
                self.faults[parent].append(dict(row, reason="unsafe or unsupported file location"))
            self.omit(old, "unsafe or unsupported file location", **row)
            return
        if access == "read" and not target.is_file():
            if purpose in ("run", "prepare"):
                self.links[parent].add(target)
            self.missing_file(parent, row, target)
            return
        dest = self.place(target, kind)
        row.update(destination=dest, source=str(target), kind=kind)
        if not shorthand and name == old:
            new = posixpath.relpath(dest, posixpath.dirname(self.places[parent]) or ".")
            if rule == ("hdf", "external link") and old != new:
                self.faults[parent].append(dict(row, reason="not understood (external link would need rewriting)"))
                return
            if old.replace("\\", "/").removeprefix("./") != new:
                self.changes.append(dict(row, new=new.replace("/", "\\")))
        if access == "written":
            return
        if purpose in ("run", "prepare"):
            self.links[parent].add(target)
        elif target not in self.files and (purpose == "map" or parent in self.context):
            if parent == self.mapper and kind == "result" and self.full:
                self.context[target] = "history"
            else:
                self.context[target] = purpose
        self.take(target, kind, dict(file=str(parent), **loc))
        return target

    def sidecar(self, parent, name, kind, *, required=False, history=False):
        path = self.resolve(parent.parent, name)
        if path == self.project:
            self.faults[parent].append(dict(file=str(parent), old=name, reason="sidecar conflicts with project"))
        elif path.is_file():
            if not history and parent not in self.context:
                self.links[parent].add(path)
            elif path not in self.files:
                self.context[path] = "history" if history else self.context[parent]
            self.take(path, kind, dict(belongs_to=str(parent)))
        elif required:
            purpose = self.context.get(parent, "prepare" if kind in _SPATIAL else "map")
            self.missing_file(parent, dict(file=str(parent), old=name, needed_for=purpose), path)
        return path

    def take(self, path, kind, why):
        if path in self.files:
            self.files[path]["why"].append(why)
            return
        ext = path.suffix.lower()
        self.files[path] = dict(source=str(path), destination=self.place(path, kind),
                                size=path.stat().st_size, kind=kind, why=[why])
        try:
            _observe(path)
            if ext == ".hdf":
                refs, imported, virtual = self.read(path, "hdf")
                flow = path.with_suffix("")
                settings = self.read(flow, "weather") if kind == "flow HDF" else None
                for loc, child, access in refs:
                    if loc["attribute"].lower() in ("file", "external link") and child == "map layer" and kind in _SPATIAL:
                        child = kind
                    if settings and loc["object"].startswith("/Event Conditions/Meteorology/"):
                        variable = loc["object"].split("/")[3].lower()
                        mode = settings[variable + "|mode"]
                        field = loc["attribute"].lower()
                        if len(mode) == 1:
                            field = next(iter(mode)) + " " + field
                        if _weather_off(settings, variable, field):
                            access = _OFF
                    self.reference(path, loc, child, access)
                if kind in _SPATIAL:
                    suffix = ".vrt" if kind == "terrain" else ".tif"
                    if (suffix == ".tif" and not self.resolve(path.parent, path.stem + suffix).is_file()
                            and self.resolve(path.parent, path.stem + ".vrt").is_file()):
                        suffix = ".vrt"
                    # Virtual classifications derive pixels from their input rasters.
                    self.sidecar(path, path.with_suffix(suffix).name, kind, required=not virtual or kind == "terrain")
                if imported:
                    for issue in self.faults[flow] + self.faults[path]:
                        if (issue.get("key") == "precipitation|gridded gdal filename" or
                                issue.get("object", "").endswith("/Precipitation") and
                                issue.get("attribute", "").lower() == "gdal filename") and issue["reason"] == "already missing":
                            issue["reason"] = "imported precipitation values present, source raster missing"
                        if issue["reason"] == "missing precipitation gridded gdal filename":
                            issue["reason"] = "imported precipitation values present, source raster filename missing"
            elif ext == ".shp":
                for suffix in (".dbf", ".shx", ".prj", ".cpg", ".sbn", ".sbx", ".qix", ".shp.xml"):
                    self.sidecar(path, path.with_suffix(suffix).name, kind, required=suffix in (".dbf", ".shx"))
            elif ext == ".dss":
                for suffix in (".dsc", ".dsd"):
                    self.sidecar(path, path.with_suffix(suffix).name, kind)
            elif ext in (".rasmap", ".vrt") or _SLOT.fullmatch(ext[1:]):
                text = self.read(path, "text")
                if not text.strip():
                    raise ValueError("empty model text")
                if ext in (".rasmap", ".vrt") or text.lstrip().startswith("<"):
                    self.xml(path, text, kind)
                else:
                    refs = self.read(path, kind)
                    if kind == "plan" and not {"geometry", "flow"} <= {k for _, k, a in refs if a == "read"}:
                        self.faults[path].append(dict(file=str(path), reason="missing geometry or flow declaration"))
                    for ref in refs:
                        self.reference(path, *ref)
                if ext.startswith((".g", ".u")):
                    companion = self.sidecar(path, path.name + ".hdf", kind + " HDF")
                    if kind == "geometry" and ext[1:] in self.selected_components and not companion.is_file() and any(
                            re.fullmatch(r"\s*Storage Area Is2D\s*=\s*(?:-?1|true)\s*", line, re.I)
                            for line in _without_descriptions(_split_ras_records(text, keepends=False))):
                        self.rebuild = True
                        self.links[path].add(self.mapper)
        except InterruptedError:
            raise
        except _CloudFile:
            if not self.sizing:
                raise
            # Only the directory entry contributes to the unselected mode.
        except (ValueError, OSError, RuntimeError, KeyError, expat.ExpatError) as exc:
            reraise_required(exc)
            if path in self.context:
                self.files[path]["inspection_warning"] = f"could not inspect {self.context[path]} file ({exc})"
            else:
                self.faults[path].append(dict(file=str(path), reason=f"not understood ({exc})"))

    def xml(self, path, text, kind):
        data, nodes = _xml(text)
        skip = 0
        for node in nodes:
            if node["start"] < skip:
                continue
            attrs, tag = node["attrs"], node["tag"]
            label = tag + " " + attrs.get("type", "")
            location = dict(line=node["line"], element=node["start"])
            filename = attrs.get("filename", "")
            slot = re.fullmatch(re.escape(self.project.stem) + r"\.([pgu]\d+)(\.hdf)?",
                                PureWindowsPath(filename).name, re.I)
            if slot and slot[1].lower() not in self.declared | self.used:
                slot = None
            reason = None
            if (slot and slot[1].lower() not in self.used
                    and self.resolve(path.parent, filename) not in self.files):
                reason = "plan or component left out"
            elif (slot and slot[1].lower().startswith("p") and slot[2] and not self.full
                  and self.resolve(self.root, PureWindowsPath(filename).name) not in self.files):
                reason = "result left out"
            elif "appdata" in filename.lower() and any(s in label.lower() for s in ("web", "wms", "wmts")):
                reason = "personal web map"
            if reason:
                skip = node["end"]
                self.changes.append(dict(file=str(path), **location, old=data[node["start"]:skip].decode(), new=""))
                self.omit(filename, reason, file=str(path), **location)
                self.reference(path, dict(location, old=filename, rule=("mapper", "filename")), "map layer", _OFF, excluded=True)
                continue
            for key, val in [*attrs.items(), ("text", node["text"].strip())]:
                if not val or (tag == "dss" and key == "path"):
                    continue
                child, access = _kind(label, val), "read"
                rule = ("mapper", key) if path.suffix.lower() == ".rasmap" else ("xml", tag + " " + key)
                if key == "text" and tag == "sourcefilename":
                    child = kind
                    rule = ("vrt", tag)
                elif key == "text" and tag.endswith("folder"):
                    access = _OFF  # Mapper file picker history
                    rule = ("mapper", "folder")
                elif key in ("filename", "geometryhdf") or (tag == "dss" and key == "file"):
                    pass
                elif key in ("outputfilename", "storedfilename"):
                    access = "written"
                elif _PATH.search(val):
                    access = _UNKNOWN
                else:
                    continue
                if self.rebuild and path == self.mapper and key == "filename" and child in _SPATIAL:
                    layer = "percent impervious" if child == "impervious" else child
                    rule = ("hdf", layer + " filename")
                target = self.reference(path, dict(location, attribute=key, old=val, rule=rule), child, access)
                if target and rule == ("vrt", "sourcefilename") and attrs.get("relativetovrt") != "1":
                    self.changes.append(dict(file=str(path), **location, attribute="relativeToVRT",
                                             old=attrs.get("relativetovrt", ""), new="1"))

    def prepared(self, number, plan):
        geom = next((f.suffix[2:] for f in sorted(self.links[plan]) if f.suffix.lower().startswith(".g")), number)
        parts = [self.resolve(self.root, self.project.stem + "." + ext)
                 for ext in ("p" + number + ".tmp.hdf", "b" + number, "x" + geom, "c" + geom)]
        missing = [part.name for part in parts[:3] if not part.is_file()]
        cause = ("these files are missing (" + ", ".join(missing) + ")" if missing else
                 "the available files cannot be verified as one set for the current inputs")
        reason = f"HEC-RAS will prepare plan {number} again because {cause}."
        self.plans[number]["preparation_reason"] = reason
        for part in parts:
            if not part.is_file():
                continue
            self.omit(part, reason, plan=number, excluded=True)
            if part.suffix.lower().startswith(".c"):
                continue
            try:
                refs = (self.read(part, "hdf")[0] if part.suffix.lower() == ".hdf"
                        else self.read(part, "prepared"))
                for ref in refs:
                    self.reference(part, *ref, excluded=True)
            except InterruptedError:
                raise
            except _CloudFile:
                continue  # Prepared files are always omitted.
            except (ValueError, OSError, RuntimeError, KeyError) as exc:
                reraise_required(exc)
                self.omit(part, f"not understood ({exc})", excluded=True)

    def build(self, rows, subset):
        project = self.project
        self.take(project, "project", dict(selected=True))
        lines = {n: line for n, line, _, _ in rows}
        refs = list(_text(self.read(project, "text"), "project"))
        self.declared = {loc["old"].lower() for loc, _, _ in refs
                         if loc.get("key") in _COMPONENTS and _SLOT.fullmatch(loc["old"])}
        for loc, kind, access in sorted(refs, key=lambda r: r[1] != "plan"):
            token = loc["old"].lower()
            if loc.get("key") in _COMPONENTS and _SLOT.fullmatch(token):
                if (token[1:] not in self.plans if kind == "plan" else subset and token not in self.used):
                    self.changes.append(dict(file=str(project), line=loc["line"], old=lines[loc["line"]], new=""))
                    self.omit(token, "plan or component left out", file=str(project), line=loc["line"])
                    self.reference(project, loc, kind, _OFF, excluded=True)
                    continue
            self.reference(project, loc, kind, access)
            if kind == "plan":
                path = self.resolve(self.root, project.stem + "." + token)
                self.owners[path].add(token[1:])
        current = [(n, line, val) for n, line, key, val in rows if key == "current plan"]
        for n, line, val in current or [(2, "", "")]:
            if val.lower() not in {"p" + num for num in self.plans}:
                edit = dict(file=str(project), line=n, old=line, new="Current Plan=p" + next(iter(self.plans)))
                if not line:
                    edit["insert_before"] = n
                self.changes.append(edit)
        self.sidecar(project, project.stem + ".dss", "DSS")
        self.sidecar(project, self.mapper.name, "Mapper")
        # Finish the required graph, including Mapper preparation, before display and history.
        deferred, self.deferred = self.deferred, None
        for ref in deferred:
            self.reference(*ref)
        for number in self.plans:
            plan = self.resolve(self.root, project.stem + ".p" + number)
            self.prepared(number, plan)
            for suffix in ("p" + number + ".hdf", "O" + number):
                result = self.resolve(self.root, project.stem + "." + suffix)
                if result.is_file() and result not in self.files:
                    if self.full:
                        self.sidecar(plan, result.name, "result", history=True)
                    else:
                        self.omit(result, "result left out", excluded=True)
        if self.rebuild and not any(r["file"] == str(self.mapper) and r["kind"] == "terrain"
                                    and r["needed_for"] == "prepare" for r in self.paths):
            self.faults[self.mapper].append(dict(file=str(self.mapper), needed_for="prepare",
                                                 reason="missing Mapper terrain for 2D geometry preparation"))
        affected = defaultdict(set)
        for row in self.paths:
            if row["access"] == "written" and "source" in row:
                affected[Path(row["source"])].add(Path(row["file"]))
                existing = self.files.get(Path(row["source"]))
                if existing and existing["kind"] != row["kind"]:
                    self.faults[Path(row["file"])].append(dict(row, reason="output conflicts with input"))
        # Keep each group intact. Refuse conflicting files and file/directory pairs.
        destinations = defaultdict(set)
        for path, dest in self.places.items():
            destinations[PureWindowsPath(dest.casefold())].add(path)
            if path in self.files and path not in self.context:
                affected[path].add(path)
        for dest, paths in destinations.items():
            conflicts = paths.union(*(destinations.get(p, ()) for p in dest.parents))
            if len(conflicts) > 1:
                reason = "destination conflict between " + " and ".join(sorted(map(str, conflicts)))
                for path in sorted(conflicts):
                    if path in self.context:
                        self.warnings.add(reason)
                    for owner in sorted(affected[path]):
                        self.faults[owner].append(dict(file=str(owner), reason=reason))
        # Project catalogues can include components that no selected plan reads.
        # Track their reach separately from shared project or Mapper faults.
        catalogue = set()
        roots = [(path, catalogue) for path in self.links[project] if _SLOT.fullmatch(path.suffix[1:])]
        for path, numbers in list(self.owners.items()) + roots:
            if numbers is catalogue and (self.owners[path] or path in catalogue):
                continue
            pending, seen = [path], set()
            while pending:
                node = pending.pop()
                if node not in seen:
                    seen.add(node)
                    if numbers is catalogue:
                        catalogue.add(node)
                    else:
                        self.owners[node].update(numbers)
                    pending.extend(self.links[node])
        self.report_faults(catalogue)
        modes = defaultdict(set)
        for row in self.paths:
            if "destination" in row:
                modes[row["destination"]].add(row["access"])
        for row in self.paths:
            if "destination" in row and len(modes[row["destination"]]) > 1:
                row["access"] = "both"
            elif row["access"] == "written" and "source" in row and Path(row["source"]) not in self.files:
                self.omit(row["source"], "output only", file=row["file"])
        return sum(f["size"] for f in self.files.values())

    def report_faults(self, catalogue):
        grouped = defaultdict(dict)
        for owner, issues in self.faults.items():
            if owner in catalogue and not self.owners[owner]:
                continue
            for issue in issues:
                for number in self.owners[owner] or self.plans:
                    source = issue.get("source", issue.get("old"))
                    key = (str(source).replace("\\", "/").casefold() if source else
                           (issue["file"], issue.get("line"), issue["reason"]))
                    item = grouped[number].setdefault(key, dict(issue, places=[]))
                    item["places"].append(issue)
        for number, files in grouped.items():
            for item in files.values():
                path = Path(item["file"])
                suffix = path.suffix.lower()[1:]
                label = f"Flow file {suffix}" if suffix.startswith(("u", "f", "q")) else path.name
                if "line" in item:
                    label += f", line {item['line']}"
                if "object" in item:
                    label += f", {item['object']} attribute {item['attribute']}"
                value = item.get("old", "")
                if item["reason"] == "already missing":
                    detail = f"reads {value}, which isn't there"
                else:
                    detail = f"{value} ({item['reason']})".strip()
                item.setdefault("needed_for", "unknown")
                item["message"] = f"Plan {number} — {label} {detail}."
                self.plans[number]["blockers"].append(item)
                self.plans[number]["can_run"] = False


class RasCopy:
    """Plan and publish a project copy without starting HEC-RAS."""

    @staticmethod
    @log_call
    def copy(project: str | Path, destination: str | Path, *, plans=None, results="none",
             make_anyway=False, progress=None, stopped=None, reviewed=None) -> CopyResult:
        """Copy into a new directory under an existing parent.

        Only a person who reviewed CopyBlocked.report can approve make_anyway=True.
        Pass reviewed=report.fingerprint to reject a changed inventory on every attempt.
        Agents must also ask before committing disk space.
        progress(stage, relative_name_or_none) reports work. Return true from
        stopped() to interrupt before publication. No HEC-RAS run is started.
        """
        return make_copy(RasCopy.plan, project, destination, plans, results, make_anyway, progress, stopped, reviewed)

    @staticmethod
    @log_call
    def plan(project: str | Path, *, plans: Iterable[int | str] | None = None, results: str = "none") -> CopyPlan:
        """Inventory a proposed copy and identify unresolved file dependencies.

        Args:
            project: Project file or folder containing one HEC-RAS project.
            plans: Declared plan numbers, or all plans when omitted.
            results: Include optional whole results with "full", or omit with "none".

        Returns:
            CopyPlan: Source sizes, references, proposed edits, omissions and plan status.

        Raises:
            ValueError: Invalid selection, result mode or ambiguous project.
            OSError: Project declaration cannot be read.

        Examples:
            >>> report = RasCopy.plan("Model.prj", plans=[1, 3])
            >>> report.sizes["none"]
        """
        if results not in ("none", "full"):
            raise ValueError("results must be 'none' or 'full'")

        @cache
        def read(path, role):
            _observe(path)
            if role == "hdf":
                return _hdf(path)
            if role == "text":
                return _decode(_read_bytes(path))
            if role == "weather":
                return read(path, "flow records")[1]
            if role == "flow":
                return read(path, "flow records")[0]
            if role == "flow records":
                settings = defaultdict(set)
                unsteady = path.suffix.lower().startswith(".u")
                return list(_text(read(path, "text"), "flow", settings, unsteady=unsteady)), settings
            return list(_text(read(path, "text"), role))

        @cache
        def children(folder):
            names = defaultdict(list)
            if folder.is_dir():
                for entry in folder.iterdir():
                    names[entry.name.casefold()].append(entry)
            return names

        @cache
        def resolve(folder, name):
            path = Path(name.replace("\\", "/"))
            if path.drive and not path.root:
                path = (folder if path.drive.lower() == folder.drive.lower()
                        else Path(path.drive + "/")) / Path(*path.parts[1:])
            path = folder / path
            if path.exists():
                return RasUtils.safe_resolve(path)
            # On case-sensitive hosts, prefer exact names, then unique aliases.
            if path.parent != path and not path.parent.exists():
                path = resolve(path.parent.parent, path.parent.name) / path.name
            matches = children(path.parent).get(path.name.casefold(), [])
            return RasUtils.safe_resolve(matches[0] if len(matches) == 1 else path)

        project = RasUtils.safe_resolve(Path(str(project).replace("\\", "/")))
        candidates = project.iterdir() if project.is_dir() else [project]
        projects = []
        for p in candidates:
            if p.suffix.lower() == ".prj" and p.is_file():
                try:
                    if re.search(r"(?im)^Plan File\s*=", read(p, "text")):
                        projects.append(p)
                except ValueError:
                    if p == project:
                        raise
        if len(projects) != 1:
            raise ValueError("Specify one HEC-RAS project with Plan File entries")
        project = projects[0]
        rows = list(_records(read(project, "text")))
        declared = [v[1:] for _, _, k, v in rows if k == "plan file" and re.fullmatch(r"p\d{2,}", v, re.I)]
        if isinstance(plans, (int, str)):
            plans = [plans]
        wanted = declared if plans is None else [str(p).lower().removeprefix("p").zfill(2) for p in plans]
        if not wanted or set(wanted) - set(declared):
            raise ValueError("Select one or more declared plan numbers")
        sizes = {}
        drives = {d[:2].upper() for d in os.listdrives()} if hasattr(os, "listdrives") else None
        for mode in ("none", "full"):
            inventory = _Inventory(project, wanted, mode == "full", read, resolve, drives)
            inventory.sizing = mode != results
            sizes[mode] = inventory.build(rows, plans is not None)
            if mode == results:
                chosen = inventory
        ready = all(plan["can_run"] for plan in chosen.plans.values())
        return CopyPlan(list(chosen.files.values()), chosen.changes, chosen.paths, chosen.plans,
                        chosen.omitted, sizes, "Every plan can be run" if ready else "Can't be run as it is",
                        results, ["Prepared sets and Desktop records are unverified. Prepare all plans again.",
                                  "Unrecognized HDF datasets, DSS records and stored map caches are not inspected.",
                                  *sorted(chosen.warnings)])
