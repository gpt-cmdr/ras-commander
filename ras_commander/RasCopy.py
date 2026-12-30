"""Plan a self-contained project copy without initializing or running HEC-RAS."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import cache
import os
from pathlib import Path, PureWindowsPath
import posixpath
import re
from typing import Iterable
from xml.parsers import expat

import h5py
import numpy as np

from ._ras_text import _split_ras_records
from .Decorators import log_call
from .LoggingConfig import get_logger

logger = get_logger(__name__)
__all__ = ["CopyPlan", "RasCopy"]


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

    def to_dict(self) -> dict:
        """Return detached JSON-compatible records, including absolute source names."""
        return asdict(self)


_OFF, _UNKNOWN = "switched off", "not understood"
_ROLES = dict(g="geometry", u="flow", f="flow", q="flow", s="sediment", w="water quality", p="plan")
_SLOT = re.compile(r"[gufqswp]\d{2,}", re.I)
_PATH = re.compile(r"\\|^(?:[a-z]:|\.{0,2}/)|/[\w.-]+\.[a-z]|"
                   r"\.(?:dss|hdf|tiff?|vrt|shp|prj|rst|nc|grb2?|xml|csv|txt|bin|dat|[pgufsqw]\d+)\b", re.I)
_BARE = re.compile(r"[\w.-]+(?:/[\w.-]+|\.[a-z]{2,8})", re.I)
_LAYERS = {"landcover": "land cover", "terrain": "terrain", "infiltration": "infiltration",
           "impervious": "impervious", "bedmaterial": "bed material", "soil": "soils",
           "projection": "projection", "dss": "DSS"}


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
        raise ValueError("binary or UTF-16 text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeError:
        return data.decode("cp1252")


def _records(text):
    previous = ""
    description = False
    numeric = re.compile(r"[\d .,E+\t-]*", re.I)
    for n, line in enumerate(_split_ras_records(text, keepends=False), 1):
        if numeric.fullmatch(line):
            continue
        if line.strip().lower() in ("begin description:", "end description:"):
            description = line.strip().lower().startswith("begin")
            continue
        if description:
            continue
        key, sep, val = line.partition("=")
        if not sep:
            if not _PATH.search(line):
                continue
            key, val = previous, line
        key, val = key.strip().lower(), val.strip().strip('"')
        previous = "output dss" if key == "write dss file" and val.lower() in ("t", "true", "1", "-1") else ""
        if key.endswith("met bc") and "|" in val:
            variable, setting = val.split("|", 1)
            key, _, val = setting.partition("=")
            key = variable.lower() + "|" + key.strip().lower()
            val = val.strip().strip('"')
        if val and (key.endswith(("file", "filename", "file name", "folder", "mode", "source",
                                  "use restart", "use dss", "gate name", "boundary location", "current plan"))
                    or _PATH.search(val) or _BARE.fullmatch(val)):
            yield n, line, key, val


def _text(text, role):
    """Keep switches local to each boundary, gate and weather variable."""
    rows = list(_records(text))
    settings, switches = defaultdict(set), defaultdict(set)
    groups = {}
    boundary = gate = 0
    for n, _, key, val in rows:
        if key == "boundary location":
            boundary += 1
        if key == "gate name":
            gate += 1
        groups[n] = boundary, gate
        if key in ("use dss", "gate use dss", "gate dss file", "dss file"):
            switches[boundary, gate if key.startswith("gate") else None, key].add(val.lower())
        else:
            settings[key].add(val.lower())
    off = {"false", "0", "no"}
    if settings["use restart"] - off and not settings["restart filename"]:
        n = next(n for n, _, k, _ in rows if k == "use restart")
        yield dict(line=n, old="", detail="missing Restart Filename"), "restart", _UNKNOWN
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
        if key == "current plan" or (key.endswith(("dss path", "pathname")) and val.startswith("/") and val.endswith("/")):
            continue
        if val.lower() in {"ft/s", "m/s", "kg/m3", "lb/ft3", "mm/hr", "in/hr"}:
            continue
        if key.endswith(" file") and _SLOT.fullmatch(val):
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
            if key in ("dss file", "gate dss file"):
                flags = switches[b, g if key.startswith("gate") else None, key.replace("dss file", "use dss")]
                if flags and flags <= off and (key.startswith("gate") or b not in inherited):
                    access = _OFF
            if variable:
                modes, sources = settings[variable + "|mode"], settings[variable + "|gridded source"]
                if variable == "precipitation" and settings["precipitation mode"] == {"disable"}:
                    access = _OFF
                if field.startswith("gridded ") and (modes == {"point"} or
                        (modes == {"gridded"} and sources and all(
                            not s.startswith(field.split()[1]) for s in sources))):
                    access = _OFF
            if field.endswith("gdal folder") and access != _OFF:
                access = _UNKNOWN
        elif key == "geom raster":
            val = val.split(",", 1)[0]
        elif key in ("gis dtm", "gis stream layer", "gis cross section layer"):
            pass
        elif _PATH.search(val) or _BARE.fullmatch(val) or (
                key.endswith(" file") and not re.fullmatch(r"[-\d TF]+", val)):
            access = _UNKNOWN
        else:
            continue
        yield dict(line=n, old=val), kind, access


def _hdf(path):
    """Visit hard-linked objects once. Never read dataset payloads."""
    found = []

    def visit(_, obj):
        for attr in obj.attrs:
            key = attr.lower()
            if not any(word in key for word in ("file", "virtual dependencies", "projection", "terrain",
                                                "land cover", "infiltration", "impervious", "bed material")):
                continue
            info = obj.attrs.get_id(attr)
            if info.dtype.kind not in "OSU":
                continue
            if info.get_storage_size() > 65536 or info.get_space().get_simple_extent_npoints() > 256:
                raise ValueError(f"large attribute {obj.name} {attr}")
            for i, raw in enumerate(np.asarray(obj.attrs[attr]).flat):
                val = (_decode(raw) if isinstance(raw, bytes) else str(raw)).strip(" \0")
                if not val or not _PATH.search(val):
                    continue
                loc = dict(object=obj.name, attribute=attr, index=i, old=val)
                kind = _kind(key, val)
                if key in ("project filename", "project file name", "geometry filename", "plan filename", "flow filename"):
                    access = _OFF
                elif key in ("file", "virtual dependencies") or _kind(key, "") != "map layer":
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
    return found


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
        self.files, self.places, self.groups, self.reserved = {}, {}, {}, set()
        self.paths, self.changes, self.omitted = [], [], []
        self.plans = {n: dict(can_run=True, blockers=[], prepare_again=True) for n in selected}
        self.owners = defaultdict(set)
        self.links = defaultdict(set)
        self.faults = defaultdict(list)
        self.used = set()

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
            if dest.as_posix().casefold() in self.reserved:
                i = len(self.places)
                while self.resolve(self.root, str(dest.parent / str(i))).exists():
                    i += 1
                dest = dest.parent / str(i) / path.name
            self.reserved.add(dest.as_posix().casefold())
            self.places[path] = dest.as_posix()
        return self.places[path]

    def omit(self, source, reason, **loc):
        self.omitted.append(dict(source=str(source), reason=reason, **loc))

    def reference(self, parent, loc, kind, access, *, excluded=False):
        row = dict(file=str(parent), **loc, access=access)
        self.paths.append(row)
        old = row["old"]
        if excluded:
            row["excluded"] = True
            return
        if access == _OFF:
            self.omit(old, "calculation history" if "object" in loc else _OFF, **row)
            return
        if access == _UNKNOWN:
            self.faults[parent].append(dict(row, reason=_UNKNOWN))
            self.omit(old, _UNKNOWN, **row)
            return
        token = old.lower()
        shorthand = _SLOT.fullmatch(token) and kind in (*_ROLES.values(), "result")
        if shorthand:
            name = self.project.stem + "." + token + (".hdf" if kind == "result" else "")
            if kind != "result":
                self.used.add(token)
        elif token == "dss" and kind == "DSS":
            name = self.project.stem + ".dss"
        else:
            name = old
        win = PureWindowsPath(name)
        if any(re.search(r'[\x00-\x1f<>:"|?*]', part) or part.endswith((" ", "."))
               for part in win.parts if part not in (win.anchor, "..")):
            row.update(access=_UNKNOWN)
            self.faults[parent].append(dict(row, reason="invalid Windows path"))
            self.omit(old, "invalid Windows path", **row)
            return
        foreign = win.drive and (os.name != "nt" or (
            len(win.drive) == 2 and self.drives is not None and win.drive.upper() not in self.drives))
        if foreign:
            # A Windows drive is never a relative directory on Linux.
            if access == "read":
                self.omit(old, "already missing", **row)
                self.faults[parent].append(dict(row, reason="unavailable drive"))
                return
            target = Path(win.drive + "/", *win.parts[1:]) if os.name == "nt" else Path("/", win.drive, *win.parts[1:])
        else:
            target = self.resolve(parent.parent, name)
            if kind == "DSS" and not win.suffix and not target.exists():
                target = self.resolve(parent.parent, name + ".dss")
        if not win.name or win.name == ".." or (not foreign and target.is_dir()) or (
                shorthand and target.parent != self.root):
            row.update(access=_UNKNOWN)
            self.faults[parent].append(dict(row, reason="unsafe or unsupported file location"))
            return
        dest = self.place(target, kind)
        row.update(destination=dest, source=str(target), kind=kind)
        if not shorthand and name == old:
            new = posixpath.relpath(dest, posixpath.dirname(self.places[parent]) or ".")
            if old.replace("\\", "/").removeprefix("./") != new:
                self.changes.append(dict(row, new=new.replace("/", "\\")))
        if access == "written":
            return
        self.links[parent].add(target)
        if not target.is_file():
            self.omit(target, "already missing", file=str(parent), **loc)
            self.faults[target].append(dict(row, reason="already missing"))
        else:
            self.take(target, kind, dict(file=str(parent), **loc))
        return target

    def sidecar(self, parent, name, kind, *, required=False):
        path = self.resolve(parent.parent, name)
        if path == self.project:
            self.faults[parent].append(dict(file=str(parent), old=name, reason="sidecar conflicts with project"))
        elif path.is_file():
            self.links[parent].add(path)
            self.take(path, kind, dict(belongs_to=str(parent)))
        elif required:
            self.omit(path, "already missing", belongs_to=str(parent))
            self.faults[parent].append(dict(file=str(parent), old=name, reason="already missing"))

    def take(self, path, kind, why):
        if path in self.files:
            self.files[path]["why"].append(why)
            return
        ext = path.suffix.lower()
        self.files[path] = dict(source=str(path), destination=self.place(path, kind),
                                size=path.stat().st_size, kind=kind, why=[why])
        try:
            if ext == ".hdf":
                for loc, child, access in self.read(path, "hdf"):
                    if loc["attribute"].lower() == "file" and child == "map layer":
                        child = kind
                    self.reference(path, loc, child, access)
                if kind in ("terrain", "land cover"):
                    self.sidecar(path, path.with_suffix(".vrt" if kind == "terrain" else ".tif").name, kind)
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
                    self.sidecar(path, path.name + ".hdf", kind + " HDF")
        except (ValueError, OSError, RuntimeError, KeyError, expat.ExpatError) as exc:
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
            if slot and slot[1].lower() not in self.used:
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
                self.reference(path, dict(location, old=filename), "map layer", _OFF, excluded=True)
                continue
            for key, val in [*attrs.items(), ("text", node["text"].strip())]:
                if not val or (tag == "dss" and key == "path"):
                    continue
                child, access = _kind(label, val), "read"
                if key == "text" and tag == "sourcefilename":
                    child = kind
                    if attrs.get("relativetovrt") == "0":
                        self.changes.append(dict(file=str(path), **location, attribute="relativeToVRT", old="0", new="1"))
                elif key == "text" and tag.endswith("folder"):
                    access = _OFF  # Mapper file picker history
                elif key in ("filename", "geometryhdf") or (tag == "dss" and key == "file"):
                    pass
                elif key in ("outputfilename", "storedfilename"):
                    access = "written"
                elif _PATH.search(val):
                    access = _UNKNOWN
                else:
                    continue
                target = self.reference(path, dict(location, attribute=key, old=val), child, access)
                if slot and target:
                    component = self.resolve(self.root, self.project.stem + "." + slot[1])
                    self.links[component].add(target)

    def prepared(self, number, plan):
        geom = next((f.suffix[2:] for f in self.links[plan] if f.suffix.lower().startswith(".g")), number)
        parts = [self.resolve(self.root, self.project.stem + "." + ext)
                 for ext in ("p" + number + ".tmp.hdf", "b" + number, "x" + geom, "c" + geom)]
        missing = [part.name for part in parts[:3] if not part.is_file()]
        reason = "unverified prepared set"
        if missing:
            reason += ", missing " + ", ".join(missing)
        self.plans[number]["preparation_reason"] = reason
        for part in parts:
            if not part.is_file():
                continue
            self.omit(part, reason, plan=number)
            if part.suffix.lower().startswith(".c"):
                continue
            try:
                refs = (self.read(part, "hdf") if part.suffix.lower() == ".hdf"
                        else self.read(part, "prepared"))
                for ref in refs:
                    self.reference(part, *ref, excluded=True)
            except (ValueError, OSError, RuntimeError, KeyError) as exc:
                self.omit(part, f"not understood ({exc})")

    def build(self, rows, subset):
        project = self.project
        self.take(project, "project", dict(selected=True))
        lines = {n: line for n, line, _, _ in rows}
        refs = list(_text(self.read(project, "text"), "project"))
        self.declared = {loc["old"].lower() for loc, _, _ in refs if _SLOT.fullmatch(loc["old"])}
        for loc, kind, access in sorted(refs, key=lambda r: r[1] != "plan"):
            token = loc["old"].lower()
            if _SLOT.fullmatch(token):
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
        for n, line, val in current or [(1, "", "")]:
            if val.lower() not in {"p" + num for num in self.plans}:
                self.changes.append(dict(file=str(project), line=n, old=line, new="Current Plan=p" + next(iter(self.plans))))
        self.sidecar(project, project.stem + ".dss", "DSS")
        for number in self.plans:
            plan = self.resolve(self.root, project.stem + ".p" + number)
            self.prepared(number, plan)
            for suffix in ("p" + number + ".hdf", "O" + number):
                result = self.resolve(self.root, project.stem + "." + suffix)
                if result.is_file() and result not in self.files:
                    if self.full:
                        self.sidecar(plan, result.name, "result")
                    else:
                        self.omit(result, "result left out")
        self.sidecar(project, project.stem + ".rasmap", "Mapper")
        for row in self.paths:
            if row["access"] == "written" and "source" in row:
                existing = self.files.get(Path(row["source"]))
                if existing and existing["kind"] != row["kind"]:
                    self.faults[Path(row["file"])].append(dict(row, reason="output conflicts with input"))
        # Attribute faults to every plan reachable through shared dependencies.
        for path, numbers in list(self.owners.items()):
            pending, seen = [path], set()
            while pending:
                node = pending.pop()
                if node not in seen:
                    seen.add(node)
                    self.owners[node].update(numbers)
                    pending.extend(self.links[node])
        for path, issues in self.faults.items():
            for number in self.owners[path] or self.plans:
                self.plans[number]["blockers"].extend(issues)
                self.plans[number]["can_run"] = False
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


class RasCopy:
    """Read-only project copy planning. Call methods directly on the class."""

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
            if role == "hdf":
                return _hdf(path)
            if role == "text":
                return _decode(path.read_bytes())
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
                return path.resolve()
            # On case-sensitive hosts, prefer exact names, then unique aliases.
            if path.parent != path and not path.parent.exists():
                path = resolve(path.parent.parent, path.parent.name) / path.name
            matches = children(path.parent).get(path.name.casefold(), [])
            return (matches[0] if len(matches) == 1 else path).resolve()

        project = Path(str(project).replace("\\", "/")).resolve()
        candidates = project.iterdir() if project.is_dir() else [project]
        projects = [p for p in candidates if p.suffix.lower() == ".prj" and p.is_file()
                    and re.search(r"(?im)^Plan File\s*=", read(p, "text"))]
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
            sizes[mode] = inventory.build(rows, plans is not None)
            if mode == results:
                chosen = inventory
        ready = all(plan["can_run"] for plan in chosen.plans.values())
        return CopyPlan(list(chosen.files.values()), chosen.changes, chosen.paths, chosen.plans,
                        chosen.omitted, sizes, "Every plan can be run" if ready else "Can't be run as it is",
                        results, ["Prepared sets and Desktop records are unverified. Prepare all plans again.",
                                  "HDF datasets, DSS records and stored map caches are not inspected."])
