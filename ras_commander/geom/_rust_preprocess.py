"""Experimental Rust geometry preprocessing and its native-equivalence harness.

The Rust engine (``ras-preprocess``, from the private
``gpt-cmdr/ras-commander-fast-preprocess`` repository) computes the 2D flow-area
property tables that native HEC-RAS 7.0.1 preprocessing writes into a geometry
HDF: face profiles, face-point elevations, Manning's n and classification
families, face area-elevation tables and cell volume-elevation tables. The
engine also reproduces HEC-RAS 7.0.2, which writes the same tables except where
it fixed the 7.0.1 ground-line ``System Name`` defect (V-1); the engine always
follows 7.0.2 there and reports a notice.

For HEC-RAS 7.0.2 geometry the engine also computes, and writes through its
own writers: the 1D tables of 1D-only geometry with its storage areas, lateral
structures and SA/SA connections, together with the compiled solver
connectivity (``Geometry/GeomPreprocess``) and ``Polygon Area``; and pipe
networks with their pump stations' ``Inlet Cells`` / ``Outlet Cells``. User
Manning's n regions are computed and compared, not written.

This module is **experimental**. It is not a replacement for native
preprocessing. Before any production use, prove equivalence on your own model
with :func:`validate_rust_equivalence`, which runs native preprocessing and the
Rust engine side by side on copies of the model and compares every product.

Public entry points are the ``GeomPreprocessor.compute_rust_experimental`` and
``GeomPreprocessor.validate_rust_equivalence`` static methods; this module
holds their implementation.

The engine binary is not bundled. It is located from an explicit path, the
``RAS_COMMANDER_PREPROCESS_ENGINE`` environment variable (legacy alias
``RAS_COMMANDER_PREPROCESS_EXE``), or ``PATH`` (``ras-preprocess``), in that
order.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from ..LoggingConfig import get_logger

logger = get_logger(__name__)

__all__ = [
    "ENGINE_ENV_VAR",
    "LEGACY_ENGINE_ENV_VAR",
    "ENGINE_ENTRY_POINT_GROUP",
    "SUPPORTED_FILE_VERSIONS",
    "CHECKED_HECRAS_VERSIONS",
    "V1_NOTICE_ID",
    "D4_NOTICE_ID",
    "CORRECTIONS_ATTR",
    "ENGINE_CORRECTIONS",
    "GEOMETRY_COMPONENTS",
    "QUALIFIED_GEOMETRY_COMPONENTS",
    "ExperimentalWarning",
    "RustPreprocessError",
    "RustPreprocessNotFoundError",
    "RustPreprocessRefusedError",
    "RustEngineInfo",
    "RustPreprocessResult",
    "RustDatasetComparison",
    "RustEquivalenceReport",
]

ENGINE_ENV_VAR = "RAS_COMMANDER_PREPROCESS_ENGINE"
# Earlier spelling, still honoured after ENGINE_ENV_VAR.
LEGACY_ENGINE_ENV_VAR = "RAS_COMMANDER_PREPROCESS_EXE"
# Entry-point group a future ``ras-commander[engines]`` package can register.
ENGINE_ENTRY_POINT_GROUP = "ras_commander.engines"
ENGINE_SCRIPTS_ENV_VAR = "RAS_COMMANDER_PREPROCESS_SCRIPTS"
ENGINE_NAMES = ("ras-preprocess",)
# The engine reproduces HEC-RAS 7.0.1 and 7.0.2 preprocessing (engine commit
# f0a8b24 and later). Where 7.0.2 fixed a 7.0.1 defect (V-1), the engine
# follows 7.0.2 and says so in a notice. A geometry HDF with another label is
# processed with a warning; ``require_supported_version=True`` refuses it
# instead (see :func:`check_file_version`).
SUPPORTED_FILE_VERSIONS = ("HEC-RAS 7.0.1 June 2026", "HEC-RAS 7.0.2 October 2026")
# HEC-RAS releases the engine has been checked against, newest first. The
# equivalence harness uses the newest one installed as its native oracle.
CHECKED_HECRAS_VERSIONS = ("7.0.2", "7.0.1")

# Engine notice of defect V-1 (HEC-RAS 7.0.1 ground-line System Name systems).
V1_NOTICE_ID = "hecras-7.0.1-groundline-system-name"
V1_URL = "https://www.hec.usace.army.mil/confluence/rasdocs/rasrn/7.0.2/resolved-issues"
V1_REASON = "HEC-RAS 7.0.1 defect V-1, fixed in 7.0.2"
# The datasets V-1 can change (engine docs/native-defects.md V-1, workstream U
# section 3): the Stage 1 face profiles and what is derived from them. Manning's
# n, cell surface areas and classification families are not among them.
V1_FACE_DATASETS = (
    "Faces Profile Info", "Faces Profile Values",
    "Faces Area Elevation Info", "Faces Area Elevation Values",
    "Faces Minimum Elevation", "Faces Low Elevation Centroid",
)
V1_FACEPOINT_DATASETS = ("FacePoints Elevation",)
V1_CELL_DATASETS = ("Cells Volume Elevation Info", "Cells Volume Elevation Values", "Cells Minimum Elevation")
# The engine joins named ground lines into a system when one ends within this
# distance (coordinate units) of the next one's start (engine ``fm.rs``).
V1_SYSTEM_SEARCH_RADIUS = 60.0
# A ground line's footprint is its centreline offset by Max Reach. The gate
# allows 50 % more for the engine's mitred offset at bends.
V1_GATE_FACTOR = 1.5

# Opt-in engine corrections of native defects HEC-RAS has not fixed (W-1 from
# engine commit 45a5804, D-4 and D-5 from 511fcb9). Maps a correction name to
# its engine flag. The engine copies each defect by default and lists the
# corrections that changed something in the report's and manifest's
# ``corrections`` (always present, ``[]`` otherwise): W-1 entries name the
# ``layers`` they changed, D-4 and D-5 entries the 2D ``areas``. The
# equivalence harness always compares the uncorrected engine output with
# native; requested corrections are run and reported separately.
W1_CORRECTION = "rotated-ellipse-crossings"
W1_CORRECTION_ID = "hecras-rotated-ellipse-face-crossings"
D4_CORRECTION = "composite-mask"
D4_CORRECTION_ID = "hecras-composite-mask-stale"
D5_CORRECTION = "face-mann-overrides"
D5_CORRECTION_ID = "hecras-face-mann-base-overrides"
# D-5 now follows local-disk HEC-RAS by default (the overrides are applied), so
# the former ``--correct-face-mann-overrides`` is a hidden no-op in current
# engines. ``--hecras-network-share-mfn-drop`` opts into an approximation of the
# override loss observed on network shares; the engine records it under this id.
D5_SHARE_DROP_FLAG = "--hecras-network-share-mfn-drop"
D5_SHARE_DROP_ID = "hecras-network-share-face-mann-drop"
# D-2 (engine workstream R2): native treats the Green-Ampt `Residual Soil Water
# Content` and `Pore Size Distribution Index` as mandatory and fails without
# them; the opt-in writes -9999 for a missing value, as SCS does for its
# optional variable. P1-7 (engine workstream P1): native classifies pipe-node
# surface connections with the terrain sampled without its modifications.
D2_CORRECTION = "green-ampt-optional"
D2_CORRECTION_ID = "hecras-green-ampt-optional-mandatory"
P17_CORRECTION = "node-terrain-mods"
P17_CORRECTION_ID = "hecras-pipe-node-terrain-mods"
ENGINE_CORRECTIONS: Dict[str, str] = {
    W1_CORRECTION: "--correct-rotated-ellipse-crossings",
    D4_CORRECTION: "--correct-composite-mask",
    D5_CORRECTION: "--correct-face-mann-overrides",
    D2_CORRECTION: "--correct-green-ampt-optional",
    P17_CORRECTION: "--correct-node-terrain-mods",
}
# Correction name -> engine correction id and the native defect it corrects.
CORRECTION_IDS: Dict[str, str] = {
    W1_CORRECTION: W1_CORRECTION_ID, D4_CORRECTION: D4_CORRECTION_ID, D5_CORRECTION: D5_CORRECTION_ID,
    D2_CORRECTION: D2_CORRECTION_ID, P17_CORRECTION: P17_CORRECTION_ID,
}
CORRECTION_DEFECTS: Dict[str, str] = {
    W1_CORRECTION: "W-1", D4_CORRECTION: "D-4", D5_CORRECTION: "D-5", D2_CORRECTION: "D-2",
    P17_CORRECTION: "P1-7",
}
# The corrections the engine's former ``--mode corrected`` turned on (with
# ``--units root``), which ``native_compatible=False`` still means.
STAGE2_CORRECTIONS = (D4_CORRECTION, D5_CORRECTION)
# D-4: the engine reproduces native's Composite LC result for a stated RAS
# Mapper worker-thread limit (``--hecras-workers``, default 1, the limit RAS
# Commander's native recompute uses) on a host with a stated logical processor
# count (``--hecras-processors``, engine workstream R2: the .NET Parallel.For
# schedule, at any worker count). This notice fires on Composite LC areas when
# D-4 is not corrected.
D4_NOTICE_ID = "hecras-composite-mask-worker-dependent"
# The engine accepts worker and processor counts up to this value.
MAX_HECRAS_WORKERS = 1024
# Root attribute marking a geometry HDF whose tables include an opt-in
# correction (the ``;``-separated correction ids), as the engine's own
# write-back marks it. Absent on native-equivalent output.
CORRECTIONS_ATTR = "ras-commander Corrections"
# No wall-clock limit by default: large geometries can legitimately run for hours.
DEFAULT_ENGINE_TIMEOUT = None
_STDERR_TAIL = 4000
AREAS = "Geometry/2D Flow Areas"

# Products of native 2D preprocessing, per 2D flow area. Classification and
# parameter families (``Infiltration/...``, ``Percent Impervious/...``,
# sediment) live in subgroups of the area and are products too.
PRODUCT_DATASETS = (
    "Cells Center Manning's n",
    "Cells Minimum Elevation",
    "Cells Surface Area",
    "Cells Volume Elevation Info",
    "Cells Volume Elevation Values",
    "Faces Area Elevation Info",
    "Faces Area Elevation Values",
    "Faces Low Elevation Centroid",
    "Faces Minimum Elevation",
    "Faces Profile Info",
    "Faces Profile Values",
    "FacePoints Elevation",
)
LONG_FACE_POINTS = 1000  # L-1: native integrates these faces with a racy parallel loop

# HEC-RAS 6.6 write-back profile. A 6.6 geometry HDF does not store the face
# profiles the engine computes for 7.0.x (``Faces Profile Info``/``Values``)
# or ``FacePoints Elevation``. Its other 2D tables matched native 6.6
# bitwise on the models checked only with ``--sort legacy`` (the default sort
# left some face and cell tables different). On a 6.6 file the write-back
# therefore skips exactly these datasets where the file has none, records
# them in the receipt, and requires ``sort="legacy"``; it never creates them.
HECRAS_66_UNSTORED_DATASETS = ("Faces Profile Info", "Faces Profile Values", "FacePoints Elevation")
HECRAS_66_REQUIRED_SORT = "legacy"
HECRAS_66_WRITEBACK_PROFILE = "hecras-6.6-unstored-face-profiles"

# Currency attributes. A native HEC-RAS 7.0.1 RAS Mapper recompute
# (``RasMap.recompute_property_tables``) changes exactly these attributes and
# nothing else outside the product datasets, as an attribute-only diff of
# every HDF object shows (Muncie g02 and Bald Eagle g09, two runs each):
#
# - ``Property Tables Last Computed`` on every recomputed 2D area: the local
#   wall-clock time at which the area's tables completed, as a fixed-length
#   ``|S18`` string ``DDMONYYYY HH:MM:SS`` with an upper-case English month.
#   The Rust write-back restamps it the same way (see ``_native_timestamp``).
# - ``Property Tables LC Hash`` (32-byte SHA-256) on areas with a land-cover
#   association. Native rewrites it only when its input-derived value differs
#   (a second recompute kept it and reported "Mesh property tables are
#   current"). Its construction (a SHA-256 over RasMapperLib's calibration-
#   region feature-layer hash, the region class maps, the land-cover names
#   and the base n values) is not specified exactly enough to reproduce, and
#   the engine does not compute it. The write-back therefore keeps the
#   source's value and warns; it never guesses a hash.
LAST_COMPUTED_ATTR = "Property Tables Last Computed"
LC_HASH_ATTR = "Property Tables LC Hash"
NOT_RESTAMPED_ATTRS = (LC_HASH_ATTR,)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
# Classification families of Stage 2 whose coverage by the engine's own
# ``--compare`` arrives with the engine's workstream P (in progress).
STAGE2_FAMILIES = ("Infiltration", "Percent Impervious")


def _native_timestamp(now: Optional[datetime] = None) -> str:
    """Return ``now`` (default: local time) as native writes currency stamps.

    Native HEC-RAS 7.0.1 writes ``Property Tables Last Computed`` as local
    time in ``DDMONYYYY HH:MM:SS`` with an upper-case English month, for
    example ``27NOV2026 22:59:52``. The month table is fixed, so the stamp
    does not depend on the process locale.
    """
    now = now or datetime.now()
    return f"{now.day:02d}{_MONTHS[now.month - 1]}{now.year:04d} {now:%H:%M:%S}"

# Engine messages that mean "input outside the qualified scope" rather than a
# crash. The engine names each refused layer and form in the message.
# Exit code of the engine's geometry scope refusal (1D, storage-area or
# pipe-network components); its report carries a ``refused`` record.
ENGINE_EXIT_REFUSED = 3
# The engine reads this when --allow-unqualified-component is absent. RAS
# Commander removes it from the engine's environment (see _engine_env).
ENGINE_ALLOW_ENV = "RAS_PREPROCESS_ALLOW_UNQUALIFIED_COMPONENTS"
# Component ids of the engine's scope check, in its report order.
GEOMETRY_COMPONENTS = (
    "river-reaches", "cross-sections", "junctions", "bridges", "culverts", "multiple-openings",
    "inline-structures", "lateral-structures", "storage-areas", "sa-connections", "2d-connections",
    "other-structures", "pipe-networks", "pipe-conduits", "pipe-nodes", "pump-stations",
)
# The engine's ``scope::QUALIFIED`` (current engines also report it as
# ``qualified_components``). Some entries are conditional: the 1D ids
# (river reaches, cross sections, junctions, storage areas, lateral structures
# and SA/SA connections) only in a 1D-only HEC-RAS 7.0.2 geometry, the pipe
# ids only under the 7.0.2 label, and pump stations only in a 7.0.2 geometry
# with pipe conduits. Any other found component is refused.
QUALIFIED_GEOMETRY_COMPONENTS = (
    "2d-connections", "river-reaches", "cross-sections", "junctions",
    "storage-areas", "lateral-structures", "sa-connections",
    "pipe-networks", "pipe-conduits", "pipe-nodes", "pump-stations",
)
# Solver connectivity groups the engine compiles for 1D geometry (engine
# workstream S2) and its 1D writer replaces whole, below ``Geometry/GeomPreprocess``.
CONNECTIVITY_GROUPS = ("IBC_CON", "NODE2ICS", "Node Info", "Reach Connections", "Skyline", "Storage Areas")
GEOM_PREPROCESS = "Geometry/GeomPreprocess"
POLYGON_AREA = "Geometry/Storage Areas/Polygon Area"
# Pump cell tables rebuilt in a 7.0.2 pipe geometry (engine workstream P1).
PUMP_CELLS = "Geometry/Pump Stations/Pump Groups/Pumps"
PUMP_CELL_SIDES = ("Inlet Cells", "Outlet Cells")
# User Manning's n regions (engine workstream R2). The engine computes them and
# lists them as ``geometry_datasets``; it has no writer for them, so RAS
# Commander compares them and keeps the stored tables.
REGIONS_GROUP = "Geometry/Land Cover (Manning's n)"

_REFUSAL_MARKERS = (
    "refused",
    "refusing",
    "not supported",
    "unsupported",
    "not traced",
    "not reproduced",
    "not tiled",
    "not a north-up",
    "non-square tiles",
    "no readable /terrain",
    "no terrain filename",
    # A layer association the engine cannot open (it does not resolve layers
    # through the .rasmap, as native does).
    "does not resolve layers",
    "which does not exist",
    # D-4 with a RAS Mapper worker count whose native partition is not
    # reproduced (--hecras-workers above 4 on a Composite LC area).
    "cell partition is reproduced for",
)

KNOWN_NATIVE_BEHAVIOURS = {
    "V-1": (
        "HEC-RAS 7.0.1 obstructs Stage 1 face profiles with a ground-line layer's features "
        "only up to the first System Name system of two or more members; HEC-RAS 7.0.2 fixed "
        "this ('Line Terrain Modifications Not Applying Profile In Multiple Systems') and the "
        "engine always follows 7.0.2. Against a native 7.0.1 oracle the faces at the skipped "
        f"features differ, and so do the face points and cells next to them. {V1_URL}"
    ),
    "D-4": (
        "Composite LC: native never clears the per-worker cell mask, so composite "
        "Manning's n and classification parameters mix in pixels of earlier cells, and "
        "the result depends on cell order, the RAS Mapper worker count and the host's "
        "processor count (unfixed in HEC-RAS 7.0.1 and 7.0.2). The engine copies it by "
        "default, following the .NET Parallel.For schedule for hecras_workers (default 1, "
        "the limit RAS Commander's recompute uses) and hecras_processors (default: this "
        f"host's logical processors), and gives notice {D4_NOTICE_ID}; "
        "--correct-composite-mask clears the mask for every cell."
    ),
    "D-2": (
        "Green-Ampt infiltration: native treats Residual Soil Water Content and Pore Size "
        "Distribution Index as mandatory and fails without writing tables when a layer lacks "
        "them (unfixed in HEC-RAS 7.0.1 and 7.0.2). The engine fails the same way by default; "
        "--correct-green-ampt-optional writes -9999 for the missing values."
    ),
    "P1-7": (
        "Pipe nodes on modified terrain: native uses the terrain with its modifications for "
        "the node volume tables but without them for the mesh's surface-connection test "
        "(HEC-RAS 7.0.2). The engine copies it by default; --correct-node-terrain-mods uses "
        "the modified terrain for both."
    ),
    "R2-1": (
        "User Manning's n regions: native lists Internal Cells tile by tile; the engine "
        "lists the same set in cell-index order. The region tables are compared, not written."
    ),
    "D-5": (
        "Multiple Face Mann n: HEC-RAS 7.0.1 and 7.0.2 run from a network share can drop "
        "LCMann Table base overrides from the face profiles when the calibration-table row "
        "count differs from the class count. Local-disk HEC-RAS applies them, and so does the "
        "engine by default; --hecras-network-share-mfn-drop approximates the share result "
        "(the former --correct-face-mann-overrides is a no-op)."
    ),
    "L-1": (
        f"Faces with more than {LONG_FACE_POINTS} profile points: native integrates "
        "them with an unsynchronized parallel loop, so native output is not reproducible."
    ),
    "N-1": (
        "Polygon terrain modifications with control points: native builds TINs from a "
        "lazily created shared quadtree; some native runs differ or abort."
    ),
    "N-2": (
        "Stage 1 tile-piece order follows thread scheduling under the default .NET pool; "
        "RAS Commander's one-worker pool matches the engine."
    ),
    "N-3": (
        "Stitch-edge order depends on a process-assigned CLR type id; observed stable."
    ),
    "W-1": (
        "Rotated non-circular ellipse modifications: native takes the face crossing in the "
        "ellipse's rotated frame and applies it to the unrotated face (unfixed in HEC-RAS 7.0.1 "
        "and 7.0.2). The engine copies it by default; --correct-rotated-ellipse-crossings uses "
        "the true crossings."
    ),
}


class ExperimentalWarning(UserWarning):
    """Warns that an experimental RAS Commander workflow is in use."""


class RustPreprocessError(RuntimeError):
    """The Rust preprocessor failed, or its output failed validation."""


class RustPreprocessNotFoundError(FileNotFoundError):
    """The ``ras-preprocess`` executable could not be located.

    RAS Commander never downloads or installs the engine.
    """


class RustPreprocessRefusedError(RustPreprocessError):
    """The engine refused an input outside its qualified scope.

    Preprocess such a geometry with native HEC-RAS (for example
    :meth:`GeomPreprocessor.run_geometry_preprocessor` or
    ``RasMap.recompute_property_tables``). RAS Commander does not fall back
    on its own: the caller chooses the native path.

    Attributes:
        refusal: The engine's message, which names what was refused (for
            example each terrain-modification layer and its form, or each
            1D, storage-area or pipe-network component with its count).
        geometry_hdf: The geometry HDF that was refused.
        reason: The engine's ``refused.reason``
            (``"unqualified-geometry-components"`` for the geometry scope
            check, or ``"no-2d-flow-areas"``), or ``None`` for a refusal the
            engine names only on stderr.
        components: The refused components as the engine reports them, one
            dict per component with ``id`` (for example ``"cross-sections"``),
            ``label``, ``count``, ``source`` (``"hdf"`` or ``"text"``) and
            ``location``. Empty for other refusals.
        report: The engine's JSON report of the refusal, when it wrote one.
    """

    def __init__(self, refusal: str, geometry_hdf: Optional[Path] = None, *,
                 reason: Optional[str] = None, components: Optional[Sequence[Mapping[str, Any]]] = None,
                 report: Optional[Mapping[str, Any]] = None):
        self.refusal = refusal
        self.geometry_hdf = geometry_hdf
        self.reason = reason
        self.components = [dict(c) for c in components or ()]
        self.report = dict(report) if report is not None else None
        where = f" ({geometry_hdf})" if geometry_hdf else ""
        super().__init__(f"Rust preprocessor refused the input{where}: {refusal}")


# ---------------------------------------------------------------------------
# Engine discovery and execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RustEngineInfo:
    """Provenance of the engine binary that was run.

    Attributes:
        path: Resolved executable path.
        version: ``ras-preprocess --version`` output.
        sha256: SHA-256 of the executable.
        source: How it was found: ``engine_exe``, ``RAS_COMMANDER_PREPROCESS_ENGINE``,
            ``RAS_COMMANDER_PREPROCESS_EXE`` (legacy), ``PATH`` or ``ras_commander.engines``.
    """

    path: Path
    version: str
    sha256: str
    source: str

    def to_dict(self) -> Dict[str, str]:
        return {"path": str(self.path), "version": self.version, "sha256": self.sha256, "source": self.source}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as s:
        for chunk in iter(lambda: s.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _packaged_engine() -> Optional[Path]:
    """An engine shipped by an installed package, or ``None``.

    Hook for a future optional extra (``ras-commander[engines]``): a package
    that ships ``ras-preprocess`` registers an entry point in the
    ``ras_commander.engines`` group named ``ras-preprocess`` whose object is a
    callable returning the executable path. No such package exists yet, so
    this normally returns ``None``. A broken entry point is logged and skipped.
    """
    try:
        from importlib.metadata import entry_points

        candidates = entry_points(group=ENGINE_ENTRY_POINT_GROUP)
    except Exception:  # pragma: no cover - metadata backends vary
        return None
    for ep in candidates:
        if ep.name not in ENGINE_NAMES:
            continue
        try:
            found = ep.load()()
        except Exception as exc:
            logger.warning("Ignoring engine entry point %s: %s", ep.name, exc)
            continue
        if found:
            return Path(os.fspath(found))
    return None


def resolve_engine(engine_exe: Union[str, Path, None] = None, *, timeout: float = 60.0) -> RustEngineInfo:
    """Locate the engine.

    Order: ``engine_exe``; the ``RAS_COMMANDER_PREPROCESS_ENGINE`` environment
    variable (``RAS_COMMANDER_PREPROCESS_EXE`` is still read as a legacy
    alias); ``ras-preprocess`` on ``PATH``; then an engine registered by an
    installed package (see :func:`_packaged_engine`).
    """
    if isinstance(engine_exe, RustEngineInfo):
        return engine_exe  # already probed by the caller; do not spend its budget again
    if engine_exe is not None:
        path, source = Path(os.fspath(engine_exe)).expanduser(), "engine_exe"
    elif os.environ.get(ENGINE_ENV_VAR):
        path, source = Path(os.environ[ENGINE_ENV_VAR]).expanduser(), ENGINE_ENV_VAR
    elif os.environ.get(LEGACY_ENGINE_ENV_VAR):
        path, source = Path(os.environ[LEGACY_ENGINE_ENV_VAR]).expanduser(), LEGACY_ENGINE_ENV_VAR
    else:
        found = next((shutil.which(n) for n in ENGINE_NAMES if shutil.which(n)), None)
        if found:
            path, source = Path(found), "PATH"
        else:
            packaged = _packaged_engine()
            if packaged is None:
                raise RustPreprocessNotFoundError(
                    "The experimental Rust preprocessor (ras-preprocess) was not found. Pass "
                    f"the executable path explicitly, set {ENGINE_ENV_VAR} to it, or put "
                    "ras-preprocess on PATH. The engine is not distributed with RAS Commander."
                )
            path, source = packaged, ENGINE_ENTRY_POINT_GROUP
    if not path.is_file():
        raise RustPreprocessNotFoundError(f"{source}: ras-preprocess executable not found: {path}")
    path = path.resolve()
    try:
        if float(timeout) <= 0:
            raise RustPreprocessError(f"no time left to probe {path}")
        out = subprocess.run([str(path), "--version"], capture_output=True, text=True,
                             timeout=float(timeout))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RustPreprocessError(f"cannot run {path} --version: {exc}") from exc
    version = (out.stdout or out.stderr).strip()
    if out.returncode != 0 or "ras-preprocess" not in version:
        raise RustPreprocessError(
            f"{path} does not look like ras-preprocess (--version exit {out.returncode}: {version[:200]!r})"
        )
    return RustEngineInfo(path=path, version=version, sha256=_sha256(path), source=source)


def _scope_refusal(stdout: str, report_path: Path, geom_hdf: Path, stderr: str) -> RustPreprocessRefusedError:
    """The geometry scope refusal (engine exit code 3) as an exception.

    The engine writes the refusal report to ``--report`` and to stdout; the
    ``refused`` record names each component with its count.
    """
    report: Optional[Dict[str, Any]] = None
    texts = (report_path.read_text(encoding="utf-8") if report_path.is_file() else "", stdout or "")
    for text in texts:
        try:
            report = json.loads(text)
            break
        except (ValueError, TypeError):
            continue
    record = (report or {}).get("refused") or {}
    message = record.get("message") or stderr.removeprefix("ras-preprocess: ") or "geometry refused"
    return RustPreprocessRefusedError(
        message, geom_hdf, reason=record.get("reason"), components=record.get("components") or [], report=report)


def _engine_env() -> Dict[str, str]:
    """The engine's environment, without the variable that lifts the scope check.

    Only :func:`validate_rust_equivalence` lifts the check, explicitly, with
    ``allow_unqualified_components``; a stray environment variable never does.
    """
    env = dict(os.environ)
    env.pop(ENGINE_ALLOW_ENV, None)
    return env


def _is_refusal(message: str) -> bool:
    low = message.lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def default_hecras_processors() -> int:
    """The logical processor count native HEC-RAS sees on this host.

    RAS Mapper's .NET ``Parallel.For`` sizes its cell ranges by it (defect
    D-4), so the engine reproduces a native run on this host with this value.
    """
    return max(1, min(os.cpu_count() or 1, MAX_HECRAS_WORKERS))


def _positive_count(name: str, value: Optional[int]) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                              or not 1 <= value <= MAX_HECRAS_WORKERS):
        raise ValueError(f"{name} must be an integer from 1 to {MAX_HECRAS_WORKERS}, or None")


def _engine_options(
    sort: str, units: Optional[str], threads: Optional[int],
    *, require_supported_version: bool = False, corrections: Sequence[str] = (),
    hecras_workers: Optional[int] = None, hecras_processors: Optional[int] = None,
    allow_unqualified_components: Sequence[str] = (),
    hecras_network_share_mfn_drop: bool = False, rebuild_pipes: bool = False,
) -> Dict[str, Any]:
    """Validated engine options. Every native defect is copied unless its correction is listed.

    The engine's hidden ``--mode`` alias is never passed: each correction is
    its own flag, and ``units`` is passed only when given (the engine's
    default is ``us``). ``hecras_workers`` and ``hecras_processors`` are
    passed only when given; the public entry points resolve
    ``hecras_processors`` to :func:`default_hecras_processors`.
    """
    if sort not in ("introsort", "legacy"):
        raise ValueError("sort must be 'introsort' or 'legacy'")
    if units not in (None, "us", "si", "root"):
        raise ValueError("units must be None, 'us', 'si' or 'root'")
    if threads is not None and (isinstance(threads, bool) or not isinstance(threads, int) or threads < 1):
        raise ValueError("threads must be a positive integer or None")
    _positive_count("hecras_workers", hecras_workers)
    _positive_count("hecras_processors", hecras_processors)
    unknown = [c for c in corrections if c not in ENGINE_CORRECTIONS]
    if unknown:
        raise ValueError(f"unknown engine corrections {unknown}; available: {sorted(ENGINE_CORRECTIONS)}")
    # Engine flag order, without duplicates.
    ordered = [c for c in ENGINE_CORRECTIONS if c in set(corrections)]
    if isinstance(allow_unqualified_components, str):
        allow_unqualified_components = [allow_unqualified_components]
    allowed = sorted({str(c).strip() for c in allow_unqualified_components if str(c).strip()})
    unknown_components = [c for c in allowed if c != "all" and c not in GEOMETRY_COMPONENTS]
    if unknown_components:
        raise ValueError(f"unknown geometry components {unknown_components}; "
                         f"known: all, {', '.join(GEOMETRY_COMPONENTS)}")
    return {
        "sort": sort,
        "units": units,
        "threads": threads,
        "hecras_workers": hecras_workers,
        "hecras_processors": hecras_processors,
        "require_supported_version": bool(require_supported_version),
        "corrections": ordered,
        "allow_unqualified_components": allowed,
        "hecras_network_share_mfn_drop": bool(hecras_network_share_mfn_drop),
        "rebuild_pipes": bool(rebuild_pipes),
    }


def _requested_corrections(
    *, rotated_ellipse_crossings: bool = False, composite_mask: bool = False, face_mann_overrides: bool = False,
    green_ampt_optional: bool = False, node_terrain_mods: bool = False,
) -> List[str]:
    flags = {W1_CORRECTION: rotated_ellipse_crossings, D4_CORRECTION: composite_mask,
             D5_CORRECTION: face_mann_overrides, D2_CORRECTION: green_ampt_optional,
             P17_CORRECTION: node_terrain_mods}
    return [name for name, on in flags.items() if on]


def _resolve_native_compatible(
    native_compatible: Optional[bool], composite_mask: bool, face_mann_overrides: bool,
    units: Optional[str], *, stacklevel: int = 3,
) -> Tuple[bool, bool, Optional[str]]:
    """Map the deprecated ``native_compatible`` onto the explicit corrections.

    ``False`` means exactly what the engine's former ``--mode corrected``
    meant: both Stage 2 corrections (D-4, D-5) and ``units="root"`` unless
    ``units`` is given. ``True`` adds nothing, like ``--mode native``. Any
    explicit value emits :class:`DeprecationWarning`.
    """
    if native_compatible is None:
        return composite_mask, face_mann_overrides, units
    warnings.warn(
        "native_compatible is deprecated: native HEC-RAS is the default, and each correction is "
        "its own argument. native_compatible=False means correct_composite_mask=True, "
        "correct_face_mann_overrides=True and units='root'.",
        DeprecationWarning, stacklevel=stacklevel,
    )
    if native_compatible:
        return composite_mask, face_mann_overrides, units
    return True, True, "root" if units is None else units


def run_engine(
    engine: RustEngineInfo,
    geom_hdf: Path,
    *,
    out_bundle: Optional[Path],
    options: Mapping[str, Any],
    compare: bool = False,
    timeout: Optional[float] = DEFAULT_ENGINE_TIMEOUT,
) -> Tuple[Dict[str, Any], List[str]]:
    """Run ``ras-preprocess all`` and return its JSON report and the command.

    The engine opens ``geom_hdf`` read-only. Raises
    :class:`RustPreprocessRefusedError` when the engine refuses the input
    (the geometry scope check's exit code 3, with the refused components, or
    a refusal named on stderr) and :class:`RustPreprocessError` on any other
    failure, including an engine that predates the scope check.
    """
    geom_hdf = Path(geom_hdf)
    with tempfile.TemporaryDirectory(prefix="ras-preprocess-") as tmp:
        report_path = Path(tmp) / "report.json"
        cmd = [str(engine.path), "all", str(geom_hdf), "--report", str(report_path)]
        if out_bundle is not None:
            cmd += ["--out", str(out_bundle)]
        if compare:
            cmd.append("--compare")
        cmd += ["--sort", options["sort"]]
        if options.get("units"):
            cmd += ["--units", options["units"]]
        if options.get("threads"):
            cmd += ["--threads", str(options["threads"])]
        if options.get("hecras_workers"):
            cmd += ["--hecras-workers", str(options["hecras_workers"])]
        if options.get("hecras_processors"):
            cmd += ["--hecras-processors", str(options["hecras_processors"])]
        if options.get("require_supported_version"):
            cmd.append("--require-supported-version")
        # Opt-in corrections of unfixed native defects. The equivalence
        # harness's compared run never sets any: it compares uncorrected output.
        cmd += [ENGINE_CORRECTIONS[c] for c in options.get("corrections") or ()
                if c != D5_CORRECTION or not options.get("hecras_network_share_mfn_drop")]
        if options.get("hecras_network_share_mfn_drop"):
            cmd.append(D5_SHARE_DROP_FLAG)
        if out_bundle is not None and options.get("rebuild_pipes"):
            cmd.append("--rebuild-pipes")
        # Validation only (validate_rust_equivalence): process the 2D tables of a
        # geometry with these unqualified components instead of refusing it.
        for c in options.get("allow_unqualified_components") or ():
            cmd += ["--allow-unqualified-component", c]
        logger.info("Running experimental Rust preprocessor on %s", geom_hdf.name)
        logger.debug("Rust preprocessor command: %s", cmd)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_engine_env())
        except subprocess.TimeoutExpired as exc:
            raise RustPreprocessError(f"ras-preprocess timed out after {timeout} s on {geom_hdf}") from exc
        except OSError as exc:
            raise RustPreprocessError(f"cannot launch {engine.path} on {geom_hdf}: {exc}") from exc
        stderr = (proc.stderr or "").strip()
        if proc.returncode == ENGINE_EXIT_REFUSED:
            raise _scope_refusal(proc.stdout, report_path, geom_hdf, stderr.splitlines()[-1] if stderr else "")
        if proc.returncode == 2 and "unexpected argument" in stderr:
            # clap's usage error: an engine older than an option RAS Commander passes.
            raise RustPreprocessError(
                f"{engine.path} does not accept an option RAS Commander passed "
                f"({stderr.splitlines()[0] if stderr else 'usage error'}); use a ras-preprocess "
                "build from the integration branch or later (2026-12-01: --hecras-processors, "
                "--correct-green-ampt-optional, --correct-node-terrain-mods)")
        if proc.returncode != 0:
            message = stderr[-_STDERR_TAIL:] or f"exit code {proc.returncode}"
            message = message.removeprefix("ras-preprocess: ")
            if _is_refusal(message):
                raise RustPreprocessRefusedError(message, geom_hdf)
            raise RustPreprocessError(f"ras-preprocess failed on {geom_hdf} (exit {proc.returncode}): {message}")
        if not report_path.is_file():
            raise RustPreprocessError("ras-preprocess exited 0 but wrote no report")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RustPreprocessError(f"ras-preprocess wrote an unreadable report for {geom_hdf}: {exc}") from exc
        if not isinstance(report, dict):
            raise RustPreprocessError(f"ras-preprocess wrote a report that is not a JSON object for {geom_hdf}")
    if "components" not in report:
        raise RustPreprocessError(
            f"{engine.path} predates the engine's geometry scope check (its report has no "
            "'components'), so it does not refuse 1D, storage-area or pipe-network geometry; "
            "use a newer ras-preprocess build")
    return report, cmd


# ---------------------------------------------------------------------------
# Guarded write-back of an engine bundle into a geometry HDF
# ---------------------------------------------------------------------------


def _has_records(geometry_hdf: Path, groups: Sequence[str]) -> bool:
    """Whether any ``Geometry/<group>/Attributes`` table has authored rows."""
    import h5py

    with h5py.File(geometry_hdf, "r") as f:
        return any(
            isinstance(table := f.get(f"Geometry/{name}/Attributes"), h5py.Dataset) and len(table)
            for name in groups
        )


def _has_pipes(geometry_hdf: Path) -> bool:
    """Whether the geometry HDF has authored pipe networks, conduits or nodes."""
    return _has_records(geometry_hdf, ("Pipe Networks", "Pipe Conduits", "Pipe Nodes"))


def _has_cross_sections(geometry_hdf: Path) -> bool:
    """Whether the geometry HDF has authored 1D cross sections."""
    return _has_records(geometry_hdf, ("Cross Sections",))


def _connectivity_paths(geometry_hdf: Path) -> List[str]:
    """Stored solver connectivity groups and ``Polygon Area`` (engine workstream S2)."""
    import h5py

    with h5py.File(geometry_hdf, "r") as f:
        paths = [f"{GEOM_PREPROCESS}/{g}" for g in CONNECTIVITY_GROUPS if f"{GEOM_PREPROCESS}/{g}" in f]
        if isinstance(f.get(POLYGON_AREA), h5py.Dataset):
            paths.append(POLYGON_AREA)
    return paths


def _strip_paths(geometry_hdf: Path, paths: Sequence[str]) -> List[str]:
    """Delete these groups or datasets, so a side that should rebuild them cannot reuse them.

    Integer and string tables cannot be poisoned with NaN; deleting them turns
    a reuse into a missing object instead.
    """
    import h5py

    removed = []
    with h5py.File(geometry_hdf, "r+") as f:
        for path in paths:
            if path in f:
                del f[path]
                removed.append(path)
    return removed


def _pump_cell_paths(geometry_hdf: Path) -> List[str]:
    import h5py

    with h5py.File(geometry_hdf, "r") as f:
        return [f"{PUMP_CELLS}/{s}" for s in PUMP_CELL_SIDES
                if isinstance(f.get(f"{PUMP_CELLS}/{s}"), h5py.Dataset)]


def _invalidate_pump_cells(geometry_hdf: Path) -> List[str]:
    """Set every stored pump cell row's ``Cell Index`` to -1 (no cell has that index).

    A side that rebuilds the pump cells replaces the rows; one that keeps them
    leaves -1 behind, which :func:`_stale_pump_cells` reports.
    """
    import h5py

    seeded = []
    with h5py.File(geometry_hdf, "r+") as f:
        for side in PUMP_CELL_SIDES:
            path = f"{PUMP_CELLS}/{side}"
            d = f.get(path)
            if isinstance(d, h5py.Dataset) and d.dtype.names and "Cell Index" in d.dtype.names and len(d):
                rows = d[()]
                rows["Cell Index"] = -1
                d[...] = rows
                seeded.append(path)
    return seeded


def _stale_pump_cells(geometry_hdf: Path, seeded: Sequence[str]) -> List[str]:
    import h5py

    stale = []
    with h5py.File(geometry_hdf, "r") as f:
        for path in seeded:
            d = f.get(path)
            if isinstance(d, h5py.Dataset) and len(d) and (d["Cell Index"][()] == -1).any():
                stale.append(path)
    return stale


def _bundle_regions(bundle: Path, manifest: Mapping[str, Any]) -> Dict[str, np.ndarray]:
    """The engine's user Manning's n region datasets (``geometry_datasets``), by full path."""
    import ast

    out: Dict[str, np.ndarray] = {}
    for entry in manifest.get("geometry_datasets") or ():
        spec = entry["dtype"]
        dtype = np.dtype(ast.literal_eval(spec) if spec.startswith("[") else spec)
        raw = (bundle / entry["file"]).read_bytes()
        out[entry["dataset"]] = np.frombuffer(raw, dtype=dtype).reshape(entry["shape"])
    return out


def compare_regions(computed: Mapping[str, np.ndarray], geometry_hdf: Path) -> Dict[str, Dict[str, Any]]:
    """Compare engine region datasets with those stored in a geometry HDF.

    Status per dataset: ``bitwise``; ``same_set`` (``Internal Cells`` holds
    the same rows in another order, the known R2-1 difference); ``different``;
    or ``missing`` (not stored in the file).
    """
    import h5py

    out: Dict[str, Dict[str, Any]] = {}
    with h5py.File(geometry_hdf, "r") as f:
        for path, mine in sorted(computed.items()):
            d = f.get(path)
            if not isinstance(d, h5py.Dataset):
                out[path] = {"status": "missing", "rows": int(len(mine))}
                continue
            stored = d[()]
            try:
                stored = stored.astype(mine.dtype) if stored.dtype != mine.dtype else stored
            except (TypeError, ValueError):
                out[path] = {"status": "different", "reason": f"dtype {stored.dtype} vs {mine.dtype}"}
                continue
            if stored.shape == mine.shape and stored.tobytes() == mine.tobytes():
                status = "bitwise"
            elif (stored.shape == mine.shape and mine.dtype.names
                  and sorted(r.tobytes() for r in stored) == sorted(r.tobytes() for r in mine)):
                status = "same_set"
            else:
                status = "different"
            out[path] = {"status": status, "rows": int(len(mine)), "stored_rows": int(len(stored))}
    return out


def _write_component_bundle(
    target: Path, bundle: Path, engine: RustEngineInfo, *,
    restore_mtime: bool = True, restamp_currency: bool = True,
    require_supported_version: bool = False, timeout: Optional[float] = DEFAULT_ENGINE_TIMEOUT,
    sort: Optional[str] = None,
) -> Dict[str, Any]:
    """Write an engine bundle into ``target``: 2D tables, 1D tables and pipe networks.

    Without 1D or pipe products this is :func:`write_bundle`. Otherwise the
    engine's own writers (``xs_tables/write_back.py``, ``pipe_networks/write_back.py``
    from the engine checkout, found next to the executable or through
    ``RAS_COMMANDER_PREPROCESS_SCRIPTS``) build a staged copy beside ``target``,
    the 2D tables are written into that copy, and the copy replaces ``target``
    only when every step succeeded. A backup of ``target`` is kept and named in
    the receipt.
    """
    deadline = None if timeout is None else time.perf_counter() + float(timeout)
    if not os.access(target, os.W_OK):
        raise RustPreprocessError(f"{target} is read-only; nothing was written")
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    one_d = (manifest.get("one_d") or {}).get("bundle")
    pipes = manifest.get("pipe_bundle")
    # User Manning's n regions: compared with the stored tables, never written
    # (the engine has no writer for them and their Internal Cells order differs, R2-1).
    regions = _bundle_regions(bundle, manifest)
    region_record = compare_regions(regions, target) if regions else {}
    if region_record and any(r["status"] not in ("bitwise", "same_set") for r in region_record.values()):
        logger.warning("%s: the stored user Manning's n region tables differ from the engine's; "
                       "they are kept as stored (recompute natively if the regions changed): %s",
                       target.name, sorted(p for p, r in region_record.items()
                                           if r["status"] not in ("bitwise", "same_set")))
    if not (one_d or pipes):
        receipt = write_bundle(target, bundle, restore_mtime=restore_mtime,
                               restamp_currency=restamp_currency,
                               require_supported_version=require_supported_version, warn_on_mismatch=False,
                               deadline=deadline, sort=sort)
        receipt["land_cover_regions"] = region_record
        return receipt

    def writer(relative: str, *args: Union[str, Path]) -> None:
        rest = None if deadline is None else deadline - time.perf_counter()
        if rest is not None and rest <= 0:
            raise RustPreprocessError(f"Engine writer {relative}: the time budget ran out")
        configured = os.environ.get(ENGINE_SCRIPTS_ENV_VAR)
        roots = [Path(configured)] if configured else [d / "scripts" for d in engine.path.parents]
        script = next((root / relative for root in roots if (root / relative).is_file()), None)
        if script is None:
            raise RustPreprocessError(
                f"Engine writer {relative} is missing. Set {ENGINE_SCRIPTS_ENV_VAR} "
                "to the scripts directory from the same engine checkout as the executable.")
        try:
            result = subprocess.run([sys.executable, str(script), *map(str, args)],
                                    capture_output=True, text=True, timeout=rest)
        except subprocess.TimeoutExpired as exc:
            raise RustPreprocessError(f"Engine writer {relative} timed out after {rest:.1f} s") from exc
        if result.returncode:
            raise RustPreprocessError(f"Engine writer {relative} failed: {result.stderr[-_STDERR_TAIL:].strip()}")

    original = target.stat()
    source_sha = _sha256(target)
    backup: Optional[Path] = None
    replaced = False
    try:
        with tempfile.TemporaryDirectory(prefix=".ras-preprocess-write-", dir=target.parent) as folder:
            work = Path(folder)
            staged = work / target.name
            products: Dict[str, List[str]] = {}
            if pipes:
                pipe_dir = bundle / pipes
                sub = json.loads((pipe_dir / "manifest.json").read_text(encoding="utf-8"))
                pipe_source = Path(sub["geometry"])
                if _sha256(pipe_source) != source_sha:
                    raise RustPreprocessError("The pipe bundle source differs from the write-back target")
                writer("pipe_networks/write_back.py", pipe_dir, staged)
                if _sha256(pipe_source) != source_sha:
                    raise RustPreprocessError("The pipe bundle source changed during write-back")
                products["pipes"] = [
                    f"Geometry/Pipe Networks/{network['name']}/{row['name']}"
                    for network in sub["networks"] for row in network["datasets"]
                ] + [f"Geometry/Pipe Conduits/{row['name']}" for row in sub["conduit_terrain_profiles"]]
                # Pump stations in a 7.0.2 pipe geometry (P1): rebuilt Inlet/Outlet Cells.
                pump_rows = sub.get("pump_cells") or []
                if pump_rows:
                    products["pumps"] = [f"{PUMP_CELLS}/{row['name']}" for row in pump_rows]
            else:
                shutil.copy2(target, staged)
            connectivity_groups: List[str] = []
            if one_d:
                written, xs_receipt = work / "1d.hdf", work / "1d-receipt.json"
                writer("xs_tables/write_back.py", staged, bundle / one_d, written, "--receipt", xs_receipt)
                xs = json.loads(xs_receipt.read_text(encoding="utf-8"))
                # Storage areas, laterals and SA/SA connections (S2): the compiled solver
                # connectivity and Polygon Area, written with the 1D tables.
                # Group names relative to Geometry/GeomPreprocess (the writer gives full paths).
                connectivity_groups = [str(g).removeprefix(GEOM_PREPROCESS + "/")
                                       for g in xs.get("connectivity_groups_replaced") or []]
                connectivity = [p for p in xs["datasets_written"]
                                if (p.startswith(GEOM_PREPROCESS + "/")
                                    and not p.startswith(GEOM_PREPROCESS + "/XSEC Properties"))
                                or p == POLYGON_AREA]
                products["1d"] = [p for p in xs["datasets_written"] if p not in set(connectivity)]
                if connectivity:
                    products["connectivity"] = connectivity
                os.replace(written, staged)
            if manifest.get("areas"):
                receipt = write_bundle(staged, bundle, restore_mtime=False, restamp_currency=restamp_currency,
                                       require_supported_version=require_supported_version, warn_on_mismatch=False,
                                       deadline=deadline, sort=sort)
            else:
                receipt = {"areas": {}, "currency": {}}
            shutil.copymode(target, staged)
            if restore_mtime:
                os.utime(staged, ns=(original.st_atime_ns, original.st_mtime_ns))
            if _sha256(target) != source_sha:
                raise RustPreprocessError(f"{target} changed during component write-back")
            if deadline is not None and time.perf_counter() > deadline:
                raise RustPreprocessError("the time budget ran out before the component write-back replaced "
                                          f"{target.name}; it was not changed")
            with tempfile.NamedTemporaryFile(prefix=target.name + ".", suffix=".pre-rust.bak",
                                             dir=target.parent, delete=False) as stream:
                backup = Path(stream.name)
            try:
                shutil.copy2(target, backup)
                if deadline is not None and time.perf_counter() > deadline:
                    raise RustPreprocessError(f"the time budget ran out while backing up {target.name}; "
                                              "it was not changed")
                os.replace(staged, target)
                replaced = True
            except BaseException:
                if not replaced:
                    backup.unlink(missing_ok=True)
                    backup = None
                raise
    except BaseException:
        # Anything that fails after the replacement, including the scratch
        # folder's cleanup, restores the target from this call's backup.
        if replaced and backup is not None:
            _restore(backup, target, source_sha)
        raise
    # Last step before success: an overrun during the replacement restores the target.
    if deadline is not None and time.perf_counter() > deadline:
        _restore(backup, target, source_sha)
        raise RustPreprocessError("the time budget ran out during the component write-back; "
                                  f"{target.name} was restored from its backup")
    receipt.update(backup=str(backup), geometry=str(target), component_datasets=products,
                   connectivity_groups=connectivity_groups, land_cover_regions=region_record,
                   notices=manifest.get("notices", []), corrections=manifest.get("corrections", []))
    return receipt


def _decode(value: Any) -> str:
    if isinstance(value, np.ndarray):
        value = value.ravel()[0] if value.size else b""
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).decode("utf-8", "replace").strip("\x00 ")
    return str(value)


def _reference_identity(ref: Any, h5file: Any) -> tuple:
    """Comparable identity of an HDF5 object or region reference.

    An object reference is its target's type and path; a region reference
    adds the dataspace selection (points or hyperslab blocks). References
    cannot be compared by their Python representation, which two different
    references can share, so one without its file, to an anonymous object, or
    with an unreadable selection raises :class:`TypeError`.
    """
    import h5py

    if not ref:
        return ("null-reference",)
    if h5file is None:
        raise TypeError("an HDF5 reference cannot be compared without the file that holds it")
    try:
        target = h5file[ref]
    except Exception as exc:
        raise TypeError(f"an HDF5 reference cannot be resolved ({exc})") from exc
    if target.name is None:
        raise TypeError("an HDF5 reference to an anonymous object cannot be compared")
    identity = ("reference", type(target).__name__, target.name)
    if isinstance(ref, h5py.RegionReference):
        try:
            space = h5py.h5r.get_region(ref, target.id)
            kind = space.get_select_type()
            if kind == h5py.h5s.SEL_POINTS:
                selection = ("points", np.asarray(space.get_select_elem_pointlist()).tolist())
            elif kind == h5py.h5s.SEL_HYPERSLABS:
                selection = ("hyperslabs", np.asarray(space.get_select_hyper_blocklist()).tolist())
            elif kind == h5py.h5s.SEL_ALL:
                selection = ("all", list(space.shape))
            else:
                selection = ("none",)
        except Exception as exc:
            raise TypeError(f"the region of an HDF5 region reference cannot be read ({exc})") from exc
        identity += ("region",) + selection
    return identity


def _value_bytes(value: Any, h5file: Any = None) -> bytes:
    """Stable bytes of an HDF value: raw bytes for fixed-width data, the
    decoded values (with dtype and shape) for object-backed data.

    HDF5 object and region references are encoded by target and region and
    need ``h5file``, the open file that holds them (see
    :func:`_reference_identity`).
    """
    import h5py

    a = np.asarray(value)
    if a.dtype.hasobject:
        def plain(v):
            if isinstance(v, (bytes, np.bytes_)):
                return bytes(v)
            if isinstance(v, h5py.h5r.Reference):  # object and region references
                return _reference_identity(v, h5file)
            if isinstance(v, np.ndarray):
                return [plain(x) for x in v.tolist()]
            if isinstance(v, (list, tuple)):
                return [plain(x) for x in v]
            return v if isinstance(v, (str, int, float, bool, type(None))) else repr(v)
        return repr((str(a.dtype), a.shape, plain(a.tolist()))).encode()
    return str(a.dtype).encode() + b"|" + str(a.shape).encode() + b"|" + a.tobytes()


def _dataset_hashes(path: Path) -> Dict[str, str]:
    import h5py

    out: Dict[str, str] = {}
    with h5py.File(path, "r") as f:
        def visit(name, obj):
            if isinstance(obj, h5py.Dataset):
                out[name] = hashlib.sha256(str(obj.dtype).encode() + str(obj.shape).encode()
                                           + _value_bytes(obj[()], f)).hexdigest()
        f.visititems(visit)
    return out


def load_bundle(bundle: Path) -> Tuple[Dict[str, Any], Dict[Tuple[str, str], np.ndarray]]:
    """Read an engine bundle: ``manifest.json`` plus raw little-endian arrays."""
    bundle = Path(bundle)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    arrays: Dict[Tuple[str, str], np.ndarray] = {}
    for entry in manifest["datasets"]:
        a = np.fromfile(bundle / entry["file"], dtype=np.dtype(entry["dtype"]))
        arrays[(entry["area"], entry["dataset"])] = a.reshape(entry["shape"])
    return manifest, arrays


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise RustPreprocessError(f"engine output failed validation: {msg}")


def _packed(info: np.ndarray, rows: int, what: str, allow_zero: bool) -> Tuple[np.ndarray, np.ndarray]:
    _check(info.ndim == 2 and info.shape[1] == 2, f"{what} Info must be [n, 2]")
    starts, counts = info[:, 0].astype(np.int64), info[:, 1].astype(np.int64)
    _check(bool(np.all(counts >= (0 if allow_zero else 1))), f"{what} Info has invalid counts")
    _check(np.array_equal(starts, np.concatenate(([0], np.cumsum(counts[:-1])))), f"{what} Info is not contiguous")
    _check(int(counts.sum()) == rows, f"{what} Info does not cover Values exactly")
    return starts, counts


def _strictly_increasing(z: np.ndarray, counts: np.ndarray, what: str) -> None:
    owner = np.repeat(np.arange(counts.size), counts)
    same = owner[1:] == owner[:-1]
    _check(bool(np.all(np.diff(z.astype(np.float64))[same] > 0)), f"{what}: elevations must strictly increase")


def _validate_area(t: Dict[str, np.ndarray], g) -> List[str]:
    """Check engine products for one area before they are written.

    HEC-RAS accepts any table without checking it, so these rules are enforced
    here: finite positive cell n, finite family parameters, contiguous and
    monotone tables, ghost-cell conventions, and every real cell's minimum at
    or below each adjacent face minimum.
    """
    checked = []
    n_cells = g["Cells Face and Orientation Info"].shape[0]
    n_faces = g["Faces FacePoint Indexes"].shape[0]
    if "Cells Center Manning's n" in t:
        n = t["Cells Center Manning's n"]
        _check(n.shape == (n_cells,), "Cells Center Manning's n: one value per cell")
        _check(bool(np.all(np.isfinite(n) & (n > 0))), "Cells Center Manning's n must be finite and positive")
        checked.append("cell Manning's n finite and positive")
    for k, v in t.items():
        if "/" not in k:
            continue
        if k.endswith("Classifications"):
            _check(bool(np.all(v >= -1)), f"{k}: class indices must be >= -1")
            if k.endswith("Face Center Classifications"):
                _check(v.shape == (n_faces,), f"{k}: one value per face")
        else:
            _check(bool(np.all(np.isfinite(v))), f"{k}: values must be finite")
    if any("/" in k for k in t):
        checked.append("family parameters finite, classes >= -1")
    if "Faces Area Elevation Info" in t:
        info, vals = t["Faces Area Elevation Info"], t["Faces Area Elevation Values"]
        _check(info.shape == (n_faces, 2) and vals.ndim == 2 and vals.shape[1] == 4, "face table shapes")
        starts, counts = _packed(info, vals.shape[0], "Faces Area Elevation", allow_zero=False)
        _check(bool(np.all(np.isfinite(vals)) and np.all(vals[:, 1:] >= 0)), "face table values non-finite or negative")
        _strictly_increasing(vals[:, 0], counts, "Faces Area Elevation Values")
        for k in ("Faces Minimum Elevation", "Faces Low Elevation Centroid"):
            _check(t[k].shape == (n_faces,), f"{k}: one value per face")
        _check(np.array_equal(t["Faces Minimum Elevation"], vals[starts, 0]), "Faces Minimum Elevation != first row")
        checked.append("face tables")
    if "Cells Volume Elevation Info" in t:
        info, vals = t["Cells Volume Elevation Info"], t["Cells Volume Elevation Values"]
        _check(info.shape == (n_cells, 2) and vals.ndim == 2 and vals.shape[1] == 2, "cell table shapes")
        starts, counts = _packed(info, vals.shape[0], "Cells Volume Elevation", allow_zero=True)
        _check(bool(np.all(np.isfinite(vals))), "cell table values must be finite")
        _strictly_increasing(vals[:, 0], counts, "Cells Volume Elevation Values")
        owner = np.repeat(np.arange(n_cells), counts)
        same = owner[1:] == owner[:-1]
        _check(bool(np.all(np.diff(vals[:, 1].astype(np.float64))[same] >= 0)), "cell volumes must not decrease")
        real = counts > 0
        _check(bool(np.all(vals[starts[real], 1] == 0)), "cell volume curves must start at 0")
        cmin = t["Cells Minimum Elevation"]
        _check(cmin.shape == (n_cells,), "Cells Minimum Elevation: one value per cell")
        _check(bool(np.all(np.isnan(cmin[~real]))), "ghost cells must have a NaN minimum")
        _check(np.array_equal(cmin[real], vals[starts[real], 0]), "Cells Minimum Elevation != first curve elevation")
        sa = t["Cells Surface Area"]
        _check(sa.shape == (n_cells,) and bool(np.all(np.isfinite(sa))), "Cells Surface Area must be finite")
        _check(bool(np.all(sa[real] > 0)), "real cells must have a positive surface area")
        checked.append("cell tables")
        fmin = t.get("Faces Minimum Elevation")
        if fmin is None:
            fmin = g["Faces Minimum Elevation"][()]
        cfi = g["Cells Face and Orientation Info"][()]
        cfv = g["Cells Face and Orientation Values"][()]
        cell_of = np.repeat(np.arange(n_cells), cfi[:, 1])
        fm = fmin[cfv[:, 0]].astype(np.float64)
        cm = cmin[cell_of].astype(np.float64)
        ok = np.isnan(fm) | np.isnan(cm) | (cm <= fm)
        _check(bool(np.all(ok)), f"cell minimum above an adjacent face minimum in {int((~ok).sum())} cell-face pairs")
        checked.append("cell minimum <= adjacent face minima")
    if "FacePoints Elevation" in t:
        fp = t["FacePoints Elevation"]
        _check(fp.shape == g["FacePoints Coordinate"].shape[:1], "FacePoints Elevation: one value per face point")
        _check(bool(np.all(np.isfinite(fp))), "FacePoints Elevation must be finite")
        checked.append("face-point elevations")
    return checked


def _attr_equal(a: Any, want: Any) -> bool:
    if want is None:
        return True
    v = np.asarray(a).ravel()
    if v.size != 1:
        return False
    v = v[0]
    if isinstance(want, bool) or (isinstance(want, int) and not isinstance(v, (float, np.floating))):
        return int(v) == int(want)
    return np.float32(v) == np.float32(want)


def geometry_preconditions(geom_hdf: Path) -> Tuple[str, bool, List[str]]:
    """Return ``(File Version, Complete Geometry, 2D area names)`` of a geometry HDF."""
    import h5py

    with h5py.File(geom_hdf, "r") as f:
        fv = _decode(f.attrs.get("File Version", b""))
        geometry = f.get("Geometry")
        complete = geometry is not None and _decode(geometry.attrs.get("Complete Geometry", b"")).lower() == "true"
        areas = []
        if AREAS in f:
            areas = [k for k, v in f[AREAS].items() if isinstance(v, h5py.Group)]
    return fv, complete, areas


def _label_hecras_version(file_version: Optional[str]) -> Optional[str]:
    """HEC-RAS version number in a ``File Version`` label (``"7.0.1"``), or ``None``."""
    parts = (file_version or "").split()
    if len(parts) >= 2 and parts[0].upper() == "HEC-RAS":
        return parts[1]
    return None


def _is_hecras_66(file_version: Optional[str]) -> bool:
    """Whether a ``File Version`` label names HEC-RAS 6.6 (``6.6`` or ``6.6.x``)."""
    version = _label_hecras_version(file_version)
    return version is not None and (version == "6.6" or version.startswith("6.6."))


def resolve_version_policy(
    require_supported_version: bool = False,
    allow_file_version_mismatch: Optional[bool] = None,
    *,
    stacklevel: int = 3,
) -> bool:
    """Return whether an unsupported ``File Version`` must be refused.

    ``require_supported_version`` is the current keyword. The older
    ``allow_file_version_mismatch`` is still accepted, with a
    :class:`DeprecationWarning`: ``False`` keeps its strict behaviour (refuse)
    and ``True`` its permissive one (warn and proceed, now the default).
    Contradictory values raise :class:`ValueError`.
    """
    if allow_file_version_mismatch is None:
        return bool(require_supported_version)
    warnings.warn(
        "allow_file_version_mismatch is deprecated; an unsupported File Version now warns by "
        "default. Pass require_supported_version=True to refuse it instead.",
        DeprecationWarning,
        stacklevel=stacklevel,
    )
    strict = not bool(allow_file_version_mismatch)
    if require_supported_version and not strict:
        raise ValueError("require_supported_version=True contradicts allow_file_version_mismatch=True")
    return strict or bool(require_supported_version)


def check_file_version(
    name: str,
    file_version: Optional[str],
    *,
    require_supported_version: bool = False,
    hint: str = "",
    emit: bool = True,
) -> Optional[str]:
    """Check a geometry HDF ``File Version`` against :data:`SUPPORTED_FILE_VERSIONS`.

    The label records the HEC-RAS version that created the geometry HDF. A
    later native recompute does not update it, so it is not proof of which
    preprocessor last ran. A missing label counts as unsupported.

    Returns ``None`` for a supported label (HEC-RAS 7.0.1 or 7.0.2). For any
    other label it returns the warning text, after logging it at WARNING and
    emitting :class:`ExperimentalWarning` (unless ``emit=False``). With
    ``require_supported_version=True`` it raises :class:`RustPreprocessError`
    instead.
    """
    if file_version in SUPPORTED_FILE_VERSIONS:
        return None
    shown = repr(file_version) if file_version else "missing"
    supported = " or ".join(repr(v) for v in SUPPORTED_FILE_VERSIONS)
    if require_supported_version:
        raise RustPreprocessError(
            f"{name}: File Version {shown} is not supported; the engine reproduces HEC-RAS "
            f"7.0.1 and 7.0.2 geometry ({supported}). {hint + ' ' if hint else ''}"
            "require_supported_version=True refuses other labels; without it the engine "
            "proceeds with a warning, and results may differ from that HEC-RAS version's "
            "native preprocessing."
        )
    msg = (
        f"{name}: File Version {shown} is not {supported}; proceeding with a warning. The "
        "Rust engine reproduces HEC-RAS 7.0.1 and 7.0.2 preprocessing, so its results may "
        "differ from this HEC-RAS version's native preprocessing. The File Version label "
        "records the version that created the geometry HDF, not the preprocessor that last "
        "ran. Establish equivalence with GeomPreprocessor.validate_rust_equivalence() "
        "against this version's native preprocessing before relying on the results."
    )
    if emit:
        logger.warning(msg)
        warnings.warn(msg, ExperimentalWarning, stacklevel=3)
    return msg


def default_hecras_version(installed: Optional[Mapping[str, Any]] = None) -> str:
    """Newest HEC-RAS in :data:`CHECKED_HECRAS_VERSIONS` that is installed.

    That is 7.0.2 when present, otherwise 7.0.1. ``installed`` defaults to
    :meth:`RasUtils.discover_ras_versions`. Raises :class:`RustPreprocessError`
    when neither is installed.
    """
    if installed is None:
        from ..RasUtils import RasUtils

        installed = RasUtils.discover_ras_versions()
    for version in CHECKED_HECRAS_VERSIONS:
        if version in installed:
            return version
    raise RustPreprocessError(
        "No checked HEC-RAS version is installed for the native side "
        f"({', '.join(CHECKED_HECRAS_VERSIONS)}); found {sorted(installed) or 'none'}. "
        "Pass hecras_version explicitly."
    )


# ---------------------------------------------------------------------------
# Engine notices and corrections
# ---------------------------------------------------------------------------


def engine_notices(report: Optional[Mapping[str, Any]], manifest: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The engine's ``notices`` (report first, else the bundle manifest), normalized.

    Each notice is ``{"id", "message", "url", "layers"}``, plus ``areas``
    when the engine names 2D areas instead of layers, and ``hecras_workers``
    for the D-4 notice (``hecras-composite-mask-worker-dependent``). An
    engine build older than the notices feature yields ``[]``.
    """
    raw = None
    for src in (report, manifest):
        if isinstance(src, Mapping) and isinstance(src.get("notices"), list):
            raw = src["notices"]
            break
    out: List[Dict[str, Any]] = []
    for n in raw or []:
        if not isinstance(n, Mapping):
            continue
        entry: Dict[str, Any] = {
            "id": str(n.get("id", "")),
            "message": str(n.get("message", "")),
            "url": n.get("url"),
            "layers": [str(x) for x in (n.get("layers") or [])],
        }
        if n.get("areas") is not None:
            entry["areas"] = [str(x) for x in (n.get("areas") or [])]
        if n.get("hecras_workers") is not None:
            entry["hecras_workers"] = n.get("hecras_workers")
        out.append(entry)
    return out


def affected_scope(record: Mapping[str, Any]) -> str:
    """``layers X, Y`` or ``2D areas A`` for a notice or correction record."""
    parts = []
    if record.get("layers"):
        parts.append("layers " + ", ".join(map(str, record["layers"])))
    if record.get("areas"):
        parts.append("2D areas " + ", ".join(map(str, record["areas"])))
    return "; ".join(parts) or "none listed"


def log_notices(notices: Sequence[Mapping[str, Any]], where: str) -> None:
    """Log each distinct notice once at WARNING."""
    seen = set()
    for n in notices:
        key = (n.get("id"), tuple(n.get("layers") or ()), tuple(n.get("areas") or ()))
        if key in seen:
            continue
        seen.add(key)
        logger.warning("Rust preprocessor notice for %s [%s]: %s Affected %s.",
                       where, n.get("id"), n.get("message"), affected_scope(n))


def engine_corrections(report: Optional[Mapping[str, Any]], manifest: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The engine's ``corrections`` (report first, else the bundle manifest).

    Each entry is ``{"id", "name", "layers"}`` (W-1) or ``{"id", "name",
    "areas"}`` (D-4, D-5) for an opt-in correction of a native defect that
    changed this geometry's result, as the engine wrote it. ``[]`` without a
    correction flag, when the requested correction changed nothing, or from an
    engine build older than the corrections feature.
    """
    for src in (report, manifest):
        raw = src.get("corrections") if isinstance(src, Mapping) else None
        if isinstance(raw, list):
            return [dict(c) for c in raw if isinstance(c, Mapping)]
    return []


def log_corrections(corrections: Sequence[Mapping[str, Any]], where: str) -> None:
    """Log at WARNING that the output departs from native, once per correction."""
    for c in corrections:
        logger.warning(
            "Rust preprocessor correction for %s [%s]: %s changed the tables of %s. "
            "These tables intentionally depart from native HEC-RAS preprocessing.",
            where, c.get("id"), c.get("name") or c.get("id"), affected_scope(c))


def _restore(backup: Path, target: Path, expected_sha256: Optional[str] = None) -> None:
    """Restore ``target`` from ``backup``; remove the backup only once the restore is proved.

    A failed h5py close can hold the file briefly, so a ``PermissionError``
    is retried. With ``expected_sha256`` the restored file must match it. Any
    failure raises :class:`RustPreprocessError` naming the backup, which is kept.
    """
    import gc

    def keep(reason: str, cause: Optional[BaseException] = None) -> RustPreprocessError:
        error = RustPreprocessError(
            f"could not restore {target} from its backup {backup} ({reason}); the backup is kept: "
            "restore it manually")
        error.__cause__ = cause
        return error

    last: Optional[BaseException] = None
    for attempt in range(5):
        try:
            shutil.copy2(backup, target)
            break
        except PermissionError as exc:
            last = exc
            gc.collect()
            time.sleep(0.5 * (attempt + 1))
        except OSError as exc:
            raise keep(str(exc), exc)
    else:
        raise keep(str(last), last)
    if expected_sha256 is not None:
        try:
            restored = _sha256(target)
        except OSError as exc:
            raise keep(f"the restored file cannot be read: {exc}", exc)
        if restored != expected_sha256:
            raise keep("the restored file does not match the original")
    backup.unlink(missing_ok=True)


def _attribute_snapshot(path: Path) -> Dict[str, bytes]:
    """``object@attribute`` -> stored type and raw value bytes, for every HDF object."""
    import h5py

    out: Dict[str, bytes] = {}
    with h5py.File(path, "r") as f:
        def rec(name, obj):
            for k in obj.attrs:
                aid = obj.attrs.get_id(k)
                out[f"{name or '/'}@{k}"] = str(aid.dtype).encode() + b"|" + _value_bytes(obj.attrs[k], f)
        rec("", f)
        f.visititems(rec)
    return out


def _restamp_area(g, stamp: str) -> Dict[str, Any]:
    """Overwrite an area's existing ``Property Tables Last Computed`` in place.

    The attribute is written through its existing HDF5 attribute, so its
    stored type (fixed-length string size and padding) is unchanged. It is
    never created: an area without it is left without it.
    """
    import h5py

    if LAST_COMPUTED_ATTR not in g.attrs:
        return {"status": "absent", "note": "not present in the source; not created"}
    aid = g.attrs.get_id(LAST_COMPUTED_ATTR)
    tid = aid.get_type()
    if not isinstance(tid, h5py.h5t.TypeStringID) or tid.is_variable_str() or aid.shape not in ((), (1,)):
        return {"status": "kept", "note": f"stored as {aid.dtype} {aid.shape}, not a fixed-length string; kept"}
    size = tid.get_size()
    raw = stamp.encode("ascii")
    if len(raw) > size:
        return {"status": "kept", "note": f"stamp needs {len(raw)} bytes, stored type holds {size}; kept"}
    before = _decode(g.attrs[LAST_COMPUTED_ATTR])
    # Write with the stored type as the memory type: no string conversion, so
    # the bytes land as given. Native stores 18 characters in an 18-byte
    # NULLTERM type (no terminator); a NULLPAD-to-NULLTERM conversion would
    # truncate the last character.
    aid.write(np.array(raw.ljust(size, b"\x00"), dtype=f"S{size}").reshape(aid.shape), mtype=tid)
    return {"status": "restamped", "before": before, "after": stamp}


def write_bundle(
    geom_hdf: Path,
    bundle: Path,
    *,
    restore_mtime: bool = True,
    restamp_currency: bool = True,
    stamp_time: Optional[datetime] = None,
    require_supported_version: bool = False,
    warn_on_mismatch: bool = True,
    allow_file_version_mismatch: Optional[bool] = None,
    deadline: Optional[float] = None,
    sort: Optional[str] = None,
) -> Dict[str, Any]:
    """Write an engine bundle into ``geom_hdf`` in place, guarded, and return a receipt.

    ``deadline`` (a ``time.perf_counter()`` value) bounds the write-back: it
    is checked before the file is changed and again before the receipt is
    returned; expiry after the change rolls the file back.

    ``sort`` is the engine ``--sort`` the bundle was computed with (``None``
    when unknown). It matters only for HEC-RAS 6.6 geometry: a 6.6 file does
    not store :data:`HECRAS_66_UNSTORED_DATASETS`, so each of them that the
    file lacks is skipped (listed in the area's ``omitted_datasets`` and in
    ``hecras_66_writeback``), and only for ``sort="legacy"``, the order whose
    6.6 tables matched native. Any other version, or any other missing
    dataset, is refused as before: no dataset is ever created.

    Preconditions: a supported ``File Version`` (HEC-RAS 7.0.1 or 7.0.2; any
    other label is written with a warning recorded in the receipt's
    ``file_version`` and ``version_warning``, or refused with
    ``require_supported_version=True``; ``allow_file_version_mismatch`` is
    the deprecated spelling), ``Complete Geometry=True``,
    every target dataset already present with the same dtype (no dataset is
    created; one is resized only where its ``maxshape`` allows; on HEC-RAS 6.6
    geometry the unstored face profiles are skipped, see ``sort``), and the
    engine's area attributes equal to the file's. Products are validated
    first. A full-file backup is restored on any failure, every write is
    read back exactly, and the receipt proves that no dataset outside the
    bundle changed.

    With ``restamp_currency`` (the default), each written area's existing
    ``Property Tables Last Computed`` is set to the write time in native's
    format, as native recomputation does. No other attribute is written or
    created; the receipt proves it with a before/after snapshot of every
    attribute in the file. ``Property Tables LC Hash`` is kept (it cannot be
    reproduced exactly) and reported under ``currency["not_restamped"]``.
    """
    import h5py

    geom_hdf = Path(geom_hdf)
    manifest, arrays = load_bundle(bundle)
    st = geom_hdf.stat()
    rec: Dict[str, Any] = {"geometry_hdf": str(geom_hdf), "mode": manifest.get("mode"), "areas": {}}
    by_area: Dict[str, Dict[str, np.ndarray]] = {}
    for (area, ds), a in arrays.items():
        by_area.setdefault(area, {})[ds] = a
    # Every area the bundle writes must be declared, so it is validated below
    # (attributes, dtypes, product invariants) before anything is written.
    declared = {am["area"] for am in manifest.get("areas") or ()}
    undeclared = sorted(set(by_area) - declared)
    if undeclared:
        raise RustPreprocessError(f"the engine bundle writes datasets of undeclared 2D areas {undeclared}")

    def check_deadline(stage: str) -> None:
        if deadline is not None and time.perf_counter() > deadline:
            raise RustPreprocessError(f"the time budget ran out {stage}")
    strict = resolve_version_policy(require_supported_version, allow_file_version_mismatch)
    fv, complete, _ = geometry_preconditions(geom_hdf)
    rec["file_version"] = fv
    rec["version_warning"] = check_file_version(
        geom_hdf.name, fv, require_supported_version=strict, emit=warn_on_mismatch,
    )
    rec["notices"] = engine_notices(None, manifest)
    rec["corrections"] = engine_corrections(None, manifest)
    if not complete:
        raise RustPreprocessError(f"{geom_hdf.name}: Complete Geometry is not True")
    hecras_66 = _is_hecras_66(fv)
    omitted: Dict[str, List[str]] = {}
    with h5py.File(geom_hdf, "r") as f:
        for am in manifest["areas"]:
            area = am["area"]
            g = f[f"{AREAS}/{area}"]
            bad = [k for k, v in am["attributes"].items() if k not in g.attrs or not _attr_equal(g.attrs[k], v)]
            if bad:
                raise RustPreprocessError(f"{area}: engine attributes differ from the file: {bad}")
            t = by_area.get(area, {})
            for ds, a in t.items():
                if ds not in g:
                    if hecras_66 and ds in HECRAS_66_UNSTORED_DATASETS:
                        omitted.setdefault(area, []).append(ds)
                        continue
                    hint = ""
                    if ds in HECRAS_66_UNSTORED_DATASETS:
                        hint = (f"; only HEC-RAS 6.6 geometry may omit {', '.join(HECRAS_66_UNSTORED_DATASETS)}, "
                                "and this file is not labeled 6.6")
                    shown = repr(fv) if fv else "missing"
                    raise RustPreprocessError(
                        f"{area}/{ds} does not exist in {geom_hdf.name} (File Version {shown}); the write-back "
                        f"never creates datasets{hint}")
                d = g[ds]
                if d.dtype.newbyteorder("=") != a.dtype.newbyteorder("="):
                    raise RustPreprocessError(f"{area}/{ds}: dtype {a.dtype} != stored {d.dtype}")
                if d.shape != a.shape:
                    if d.ndim != a.ndim or d.shape[1:] != a.shape[1:]:
                        raise RustPreprocessError(f"{area}/{ds}: shape {a.shape} incompatible with {d.shape}")
                    if d.maxshape[0] is not None and d.maxshape[0] < a.shape[0]:
                        raise RustPreprocessError(f"{area}/{ds}: {a.shape[0]} rows exceed maxshape {d.maxshape}")
            for ds in sorted(t):
                if not (ds.endswith(" Info") or ds.endswith(" Values")):
                    continue
                stem = ds[: -len(" Info")] if ds.endswith(" Info") else ds[: -len(" Values")]
                info_name, values_name = f"{stem} Info", f"{stem} Values"
                info = t[info_name] if info_name in t else (g[info_name][()] if info_name in g else None)
                values = t[values_name] if values_name in t else (g[values_name][()] if values_name in g else None)
                if info is not None and values is not None and not _covers(info, values):
                    raise RustPreprocessError(
                        f"{area}/{info_name}: the packed layout written with {values_name} does not cover its "
                        "rows exactly once")
            # The full engine output is validated, skipped datasets included.
            skipped = sorted(omitted.get(area, ()))
            validation = _validate_area(t, g)
            if skipped:
                validation += _validate_unstored(t, g, skipped)
            rec["areas"][area] = {
                "validation": validation,
                "attributes_verified": sorted(am["attributes"]),
                "datasets": sorted(set(t) - set(skipped)),
                "omitted_datasets": skipped,
            }
    rec["hecras_66_writeback"] = None
    # Every write-back into a 6.6-labeled file needs the legacy sort, whether or not
    # the file stores the face profiles (a property-table recompute can leave the
    # 6.6 label on a file that does).
    if hecras_66 and sort != HECRAS_66_REQUIRED_SORT:
        raise RustPreprocessError(
            f"{geom_hdf.name}: a HEC-RAS 6.6 write-back needs a bundle computed with "
            f"sort='{HECRAS_66_REQUIRED_SORT}' (engine --sort {HECRAS_66_REQUIRED_SORT}), the order whose 6.6 "
            f"tables match native; got sort={sort!r}. Nothing was written.")
    if omitted:
        for area, names in omitted.items():
            for ds in names:
                by_area[area].pop(ds)
        rec["hecras_66_writeback"] = {
            "profile": HECRAS_66_WRITEBACK_PROFILE,
            "sort": sort,
            "omitted_datasets": {area: sorted(names) for area, names in sorted(omitted.items())},
        }
        logger.warning(
            "%s: HEC-RAS 6.6 geometry does not store %s; the engine's values for them were validated but not "
            "written (2D areas %s). The other tables were written as computed with --sort %s.",
            geom_hdf.name, ", ".join(sorted({ds for names in omitted.values() for ds in names})),
            ", ".join(sorted(omitted)), sort)
    rec["sha256_before"] = _sha256(geom_hdf)
    before = _dataset_hashes(geom_hdf)
    attrs_before = _attribute_snapshot(geom_hdf)
    stamp = _native_timestamp(stamp_time) if restamp_currency else None
    currency: Dict[str, Any] = {
        "restamp_currency": restamp_currency,
        "stamp": stamp,
        "clock": "local time at write-back" if restamp_currency else None,
        "format": "DDMONYYYY HH:MM:SS, upper-case English month (native HEC-RAS 7.0.1)",
        "areas": {},
        "not_restamped": {},
    }
    check_deadline("before the write-back")
    # A unique sibling backup owned by this call: an earlier retained
    # ``*.pre-rust.bak`` (for example from compute_rust_experimental(in_place=True))
    # is never overwritten, and only this call's backup is restored or removed.
    with tempfile.NamedTemporaryFile(prefix=geom_hdf.name + ".", suffix=".pre-rust.bak",
                                     dir=geom_hdf.parent, delete=False) as stream:
        backup = Path(stream.name)
    try:
        shutil.copy2(geom_hdf, backup)
        check_deadline("while backing up the geometry HDF; it was not changed")
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    try:
        with h5py.File(geom_hdf, "r+") as f:
            for area, t in by_area.items():
                g = f[f"{AREAS}/{area}"]
                for ds, a in t.items():
                    d = g[ds]
                    if d.shape != a.shape:
                        d.resize(a.shape)
                    d[...] = a.astype(d.dtype)
                if restamp_currency:
                    currency["areas"][area] = {LAST_COMPUTED_ATTR: _restamp_area(g, stamp)}
                kept = {k: _jsonable(g.attrs[k]) for k in NOT_RESTAMPED_ATTRS if k in g.attrs}
                if kept:
                    currency["not_restamped"][area] = kept
            # Corrected tables are marked; native-equivalent tables clear a stale mark.
            marker_before = _decode(f.attrs[CORRECTIONS_ATTR]) if CORRECTIONS_ATTR in f.attrs else None
            ids = ";".join(str(c.get("id", "")) for c in rec["corrections"])
            if ids:
                f.attrs[CORRECTIONS_ATTR] = np.bytes_(ids)
            elif marker_before is not None:
                del f.attrs[CORRECTIONS_ATTR]
            rec["corrections_attribute"] = {"before": marker_before, "after": ids or None}
        with h5py.File(geom_hdf, "r") as f:
            for area, t in by_area.items():
                g = f[f"{AREAS}/{area}"]
                for ds, a in t.items():
                    if g[ds][()].tobytes() != a.astype(g[ds].dtype).tobytes():
                        raise RustPreprocessError(f"{area}/{ds} failed exact readback")
                st_ = currency["areas"].get(area, {}).get(LAST_COMPUTED_ATTR, {})
                if st_.get("status") == "restamped" and _decode(g.attrs[LAST_COMPUTED_ATTR]) != stamp:
                    raise RustPreprocessError(f"{area}/{LAST_COMPUTED_ATTR} failed exact readback")
        after = _dataset_hashes(geom_hdf)
        written = {f"{AREAS}/{a}/{ds}" for a, t in by_area.items() for ds in t}
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        untouched_changed = [k for k in changed if k not in written]
        if untouched_changed:
            raise RustPreprocessError(f"datasets outside the bundle changed: {untouched_changed[:5]}")
        attrs_after = _attribute_snapshot(geom_hdf)
        stamped = {f"{AREAS}/{a}@{LAST_COMPUTED_ATTR}" for a, v in currency["areas"].items()
                   if v[LAST_COMPUTED_ATTR]["status"] == "restamped"}
        attrs_changed = sorted(k for k in attrs_before.keys() | attrs_after.keys()
                               if attrs_before.get(k) != attrs_after.get(k))
        marker = f"/@{CORRECTIONS_ATTR}"
        unexpected = [k for k in attrs_changed if k not in stamped and k != marker]
        if unexpected:
            raise RustPreprocessError(f"attributes other than the currency stamps changed: {unexpected[:5]}")
        currency["attributes_changed"] = attrs_changed
        currency["attributes_tracked"] = len(attrs_before)
        # Fallible finalization stays inside the transaction: a warning a
        # caller promotes to an error, or a failed timestamp restore, rolls
        # the file back instead of leaving written tables without a receipt.
        rec["currency"] = currency
        if currency["not_restamped"]:
            msg = (
                f"{geom_hdf.name}: {LC_HASH_ATTR} was kept from the source in "
                f"{sorted(currency['not_restamped'])}. Native HEC-RAS recomputes it from the "
                "land-cover inputs; the Rust write-back cannot reproduce it exactly and does not "
                "guess. HEC-RAS treats the tables as current only while the source's hash still "
                "matches its inputs; check the compute messages for 'Mesh property tables are current'."
            )
            logger.warning(msg)
            warnings.warn(msg, ExperimentalWarning, stacklevel=3)
        for area, v in currency["areas"].items():
            if v[LAST_COMPUTED_ATTR]["status"] != "restamped":
                logger.warning("%s/%s: %s", area, LAST_COMPUTED_ATTR, v[LAST_COMPUTED_ATTR]["note"])
        if restore_mtime:
            os.utime(geom_hdf, ns=(st.st_atime_ns, st.st_mtime_ns))
        sha_after = _sha256(geom_hdf)
        # Last step before success: an overrun anywhere above rolls back.
        check_deadline("during the write-back; the geometry HDF was restored")
        rec.update(
            datasets_tracked=len(before),
            datasets_written=len(written),
            datasets_changed=changed,
            sha256_after=sha_after,
            mtime_restored=restore_mtime,
            backup=str(backup),
        )
    except BaseException:
        _restore(backup, geom_hdf, rec.get("sha256_before"))
        raise
    return rec


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


@dataclass
class RustDatasetComparison:
    """Comparison of one dataset between a native and a Rust geometry HDF.

    Attributes:
        area: 2D flow area name, or the 1D or pipe product family.
        dataset: Path below the 2D area group, or full HDF path for a 1D or pipe product.
        category: ``product`` (a preprocessing output) or ``input`` (topology
            and other datasets neither side should change).
        status: ``bitwise``, ``within_tolerance``, ``matches_other_native_run``,
            ``expected_difference`` (every differing ID is explained by a
            known HEC-RAS defect the engine follows the fix of, such as V-1
            against a native 7.0.1 oracle), ``different``, ``missing_native``,
            ``missing_rust`` or ``missing_both`` (an expected dataset, such as
            the ``Values`` table of a product ``Info`` table, absent from both).
        passed: Whether the dataset counts as equivalent.
        values: Number of values compared.
        n_different: Values that are not bitwise equal.
        max_abs_diff: Largest absolute difference (NaN if not numeric).
        max_ulp: Largest float32 units-in-the-last-place distance (floats only).
        id_kind: ``cell``, ``face``, ``facepoint`` or ``row``.
        n_ids_different: Cells, faces or face points with any difference.
        ids_different: The first differing IDs (up to the report limit).
        tolerance: Absolute tolerance applied (``None`` = bitwise).
        labels: Known native behaviours that bear on this dataset.
    """

    area: str
    dataset: str
    category: str
    status: str
    passed: bool
    dtype: str = ""
    shape_native: Tuple[int, ...] = ()
    shape_rust: Tuple[int, ...] = ()
    values: int = 0
    n_different: int = 0
    max_abs_diff: float = 0.0
    max_ulp: int = 0
    id_kind: str = "row"
    n_ids_different: int = 0
    ids_different: List[int] = field(default_factory=list)
    tolerance: Optional[float] = None
    labels: List[str] = field(default_factory=list)

    @property
    def bitwise(self) -> bool:
        return self.status == "bitwise"


def _ordered_f32(a: np.ndarray) -> np.ndarray:
    b = np.ascontiguousarray(a, dtype=np.float32).view(np.int32).astype(np.int64)
    return np.where(b < 0, np.int64(-(2**31)) - b, b)


def _value_diffs(a: np.ndarray, b: np.ndarray) -> Tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """Per-element (not bitwise equal, abs diff, ulp or None) for same-shaped arrays."""
    if a.dtype.kind == "f" and b.dtype.kind == "f":
        a64, b64 = a.astype(np.float64), b.astype(np.float64)
        both_nan = np.isnan(a64) & np.isnan(b64)
        if a.dtype == np.float32 and b.dtype == np.float32:
            neq = np.ascontiguousarray(a).view(np.int32) != np.ascontiguousarray(b).view(np.int32)
            ulp = np.where(both_nan, 0, np.abs(_ordered_f32(a) - _ordered_f32(b)))
        elif a.dtype == b.dtype and a.dtype.itemsize in (2, 4, 8):
            iv = np.dtype(f"i{a.dtype.itemsize}")
            neq = np.ascontiguousarray(a).view(iv) != np.ascontiguousarray(b).view(iv)
            ulp = None
        else:
            neq = a64 != b64
            ulp = None
        neq = np.asarray(neq) & ~both_nan
        diff = np.where(both_nan, 0.0, np.abs(a64 - b64))
        diff = np.where(np.isnan(diff), np.inf, diff)
        return neq, diff, ulp
    if a.dtype.kind in "iub" and b.dtype.kind in "iub":
        neq = a != b
        return neq, np.abs(a.astype(np.float64) - b.astype(np.float64)), None
    # Strings, compounds: bytes only.
    flat_a = a.reshape(a.shape[0], -1) if a.ndim else a.reshape(1, -1)
    flat_b = b.reshape(b.shape[0], -1) if b.ndim else b.reshape(1, -1)
    neq = np.array([x.tobytes() != y.tobytes() for x, y in zip(flat_a, flat_b)])
    return neq, np.where(neq, np.inf, 0.0), None


def _id_kind(name: str, rows: int, counts: Mapping[str, int]) -> str:
    leaf = name.rsplit("/", 1)[-1]
    if leaf.startswith("FacePoints"):
        return "facepoint"
    if leaf.startswith("Faces") or leaf.startswith("Face Center"):
        return "face"
    if leaf.startswith("Cells") or leaf.startswith("Cell Center"):
        return "cell"
    if "/" in name:  # family parameters: one value per (interior) cell
        return "cell"
    for kind in ("cell", "face", "facepoint"):
        if counts.get(kind) == rows:
            return kind
    return "row"


def _tolerance_for(tolerance: Union[None, float, Mapping[str, float]], dataset: str) -> Optional[float]:
    if tolerance is None:
        return None
    if isinstance(tolerance, Mapping):
        if dataset in tolerance:
            return float(tolerance[dataset])
        leaf = dataset.rsplit("/", 1)[-1]
        return float(tolerance[leaf]) if leaf in tolerance else (
            float(tolerance["*"]) if "*" in tolerance else None
        )
    return float(tolerance)


def _finish(cmp: RustDatasetComparison, neq_rows: np.ndarray, neq: np.ndarray, diff: np.ndarray,
            ulp: Optional[np.ndarray], structural: np.ndarray, max_ids: int) -> RustDatasetComparison:
    """Fill difference statistics. ``neq_rows`` / ``structural`` are per owner ID."""
    cmp.n_different = int(np.count_nonzero(neq))
    finite = diff[neq] if cmp.n_different else np.zeros(0)
    cmp.max_abs_diff = float(finite.max()) if finite.size else 0.0
    if ulp is not None and cmp.n_different:
        cmp.max_ulp = int(ulp[neq].max())
    bad = neq_rows | structural
    ids = np.flatnonzero(bad)
    cmp.n_ids_different = int(ids.size)
    cmp.ids_different = [int(i) for i in ids[:max_ids]]
    if not bad.any():
        cmp.status, cmp.passed = "bitwise", True
    elif cmp.tolerance is not None and not structural.any() and cmp.max_abs_diff <= cmp.tolerance:
        cmp.status, cmp.passed = "within_tolerance", True
    else:
        cmp.status, cmp.passed = "different", False
    return cmp


def _compare_plain(area: str, name: str, category: str, a: np.ndarray, b: np.ndarray,
                   tol: Optional[float], counts: Mapping[str, int], max_ids: int) -> RustDatasetComparison:
    cmp = RustDatasetComparison(
        area=area, dataset=name, category=category, status="", passed=False,
        dtype=str(b.dtype), shape_native=tuple(a.shape), shape_rust=tuple(b.shape),
        values=int(b.size), tolerance=tol,
    )
    rows = a.shape[0] if a.ndim else 1
    cmp.id_kind = _id_kind(name, rows, counts)
    if a.shape != b.shape or a.dtype.newbyteorder("=") != b.dtype.newbyteorder("="):
        # A changed storage type is a difference even when the values agree.
        cmp.status, cmp.passed = "different", False
        cmp.n_different = max(a.size, b.size)
        cmp.max_abs_diff = math.inf
        n = max(a.shape[0] if a.ndim else 1, b.shape[0] if b.ndim else 1)
        cmp.n_ids_different = n
        cmp.ids_different = list(range(min(n, max_ids)))
        return cmp
    if a.ndim == 0:
        a, b = a.reshape(1), b.reshape(1)
    if not a.size:
        cmp.status, cmp.passed = "bitwise", True
        return cmp
    neq, diff, ulp = _value_diffs(a, b)
    neq = np.asarray(neq).reshape(a.shape[0], -1)
    diff = diff.reshape(a.shape[0], -1)
    ulp = ulp.reshape(a.shape[0], -1) if ulp is not None else None
    neq_rows = neq.any(axis=1)
    return _finish(cmp, neq_rows, neq, diff, ulp, np.zeros(a.shape[0], bool), max_ids)


def _compare_packed(area: str, name: str, category: str, info_a: np.ndarray, vals_a: np.ndarray,
                    info_b: np.ndarray, vals_b: np.ndarray, tol: Optional[float],
                    counts: Mapping[str, int], max_ids: int) -> RustDatasetComparison:
    """Compare an Info/Values ``Values`` table per owner (face or cell)."""
    cmp = RustDatasetComparison(
        area=area, dataset=name, category=category, status="", passed=False,
        dtype=str(vals_b.dtype), shape_native=tuple(vals_a.shape), shape_rust=tuple(vals_b.shape),
        values=int(vals_b.size), tolerance=tol,
    )
    cmp.id_kind = _id_kind(name, info_a.shape[0], counts)
    if (info_a.shape != info_b.shape or vals_a.shape[1:] != vals_b.shape[1:]
            or vals_a.dtype.newbyteorder("=") != vals_b.dtype.newbyteorder("=")):
        return _compare_plain(area, name, category, vals_a, vals_b, tol, counts, max_ids)
    if not (_covers(info_a, vals_a) and _covers(info_b, vals_b)):
        # A layout that leaves Values rows unaccounted for cannot be compared
        # per owner: compare the whole Values arrays instead.
        out = _compare_plain(area, name, category, vals_a, vals_b, tol, counts, max_ids)
        out.labels.append("packed Info layout does not cover its Values rows; compared whole")
        return out
    ca, cb = info_a[:, 1].astype(np.int64), info_b[:, 1].astype(np.int64)
    sa, sb = info_a[:, 0].astype(np.int64), info_b[:, 0].astype(np.int64)
    structural = ca != cb
    same = np.flatnonzero(~structural)
    lengths = ca[same]
    total = int(lengths.sum())
    within = np.arange(total) - np.repeat(np.cumsum(lengths) - lengths, lengths)
    ia = np.repeat(sa[same], lengths) + within
    ib = np.repeat(sb[same], lengths) + within
    owner = np.repeat(same, lengths)
    # Values per row; explicit so that zero shared rows (every owner changed
    # its count, or two empty tables) reshape to (0, width) instead of failing.
    width = int(np.prod(vals_a.shape[1:], dtype=np.int64)) if vals_a.ndim > 1 else 1
    if total:
        a, b = vals_a[ia], vals_b[ib]
        neq, diff, ulp = _value_diffs(a, b)
        neq = np.asarray(neq).reshape(total, width)
        diff = np.asarray(diff).reshape(total, width)
        ulp = ulp.reshape(total, width) if ulp is not None else None
    else:
        neq = np.zeros((0, width), bool)
        diff = np.zeros((0, width))
        ulp = None
    neq_rows = np.zeros(info_a.shape[0], bool)
    if total:
        neq_rows[owner[neq.any(axis=1)]] = True
    cmp.values = int(vals_b.size)
    cmp = _finish(cmp, neq_rows, neq, diff, ulp, structural, max_ids)
    if structural.any():
        cmp.n_different += int(np.abs(ca - cb)[structural].sum()) * max(1, vals_a.shape[1] if vals_a.ndim > 1 else 1)
    return cmp


def _is_product(name: str) -> bool:
    return "/" in name or name in PRODUCT_DATASETS


def _read_area(f, area: str) -> Dict[str, np.ndarray]:
    import h5py

    out: Dict[str, np.ndarray] = {}
    g = f[f"{AREAS}/{area}"]

    def visit(name, obj):
        if isinstance(obj, h5py.Dataset):
            out[name] = obj[()]
    g.visititems(visit)
    return out


def _area_counts(t: Mapping[str, np.ndarray]) -> Dict[str, int]:
    c = {}
    for kind, ds in (("cell", "Cells Face and Orientation Info"), ("face", "Faces FacePoint Indexes"),
                     ("facepoint", "FacePoints Coordinate")):
        if ds in t:
            c[kind] = int(t[ds].shape[0])
    return c


def compare_area_arrays(
    area: str,
    native: Mapping[str, np.ndarray],
    rust: Mapping[str, np.ndarray],
    *,
    tolerance: Union[None, float, Mapping[str, float]] = None,
    datasets: Optional[Sequence[str]] = None,
    max_ids: int = 20,
) -> List[RustDatasetComparison]:
    """Compare the datasets of one 2D area, given as ``{name: array}`` mappings.

    ``Values`` datasets of an ``Info``/``Values`` pair are compared per owner,
    so a face whose profile gains a point is reported as that face. Integer
    datasets and input (non-product) datasets are always compared exactly;
    ``tolerance`` (absolute, in the dataset's units) applies to floating-point
    products only. A mapping
    tolerance is looked up by dataset path, then leaf name, then ``"*"``.
    """
    counts = _area_counts(native) or _area_counts(rust)
    names = sorted(set(native) | set(rust)) if datasets is None else list(datasets)
    # A product Info table describes rows of its Values table: a pair whose
    # Values is absent from both sides is reported, never passed silently.
    for name in list(names):
        if name.endswith(" Info"):
            values = name[: -len("Info")] + "Values"
            if (_is_product(values) and values not in names
                    and values not in native and values not in rust):
                names.append(values)
    out: List[RustDatasetComparison] = []
    for name in names:
        category = "product" if _is_product(name) else "input"
        if name not in native or name not in rust:
            status = ("missing_both" if name not in native and name not in rust
                      else "missing_native" if name not in native else "missing_rust")
            out.append(RustDatasetComparison(area=area, dataset=name, category=category, status=status, passed=False))
            continue
        a, b = np.asarray(native[name]), np.asarray(rust[name])
        # Inputs (topology and other datasets neither side should change) are
        # always exact; the tolerance applies to floating-point products only.
        tol = _tolerance_for(tolerance, name) if a.dtype.kind == "f" and category == "product" else None
        info = name[: -len("Values")] + "Info" if name.endswith(" Values") else None
        if info and info in native and info in rust and a.ndim >= 1:
            out.append(_compare_packed(area, name, category, np.asarray(native[info]), a,
                                       np.asarray(rust[info]), b, tol, counts, max_ids))
        else:
            out.append(_compare_plain(area, name, category, a, b, tol, counts, max_ids))
    return out


def compare_geometry_hdfs(
    native_hdf: Path,
    rust_hdf: Path,
    *,
    tolerance: Union[None, float, Mapping[str, float]] = None,
    max_ids: int = 20,
) -> Tuple[List[RustDatasetComparison], Dict[str, Dict[str, Any]]]:
    """Compare every dataset of every 2D area of two geometry HDFs.

    Returns the comparisons and, per area, the area-attribute differences
    (informational; the Rust write-back never writes attributes).
    """
    import h5py

    comparisons: List[RustDatasetComparison] = []
    attr_diffs: Dict[str, Dict[str, Any]] = {}
    with h5py.File(native_hdf, "r") as fn, h5py.File(rust_hdf, "r") as fr:
        an = set(fn[AREAS].keys()) if AREAS in fn else set()
        ar = set(fr[AREAS].keys()) if AREAS in fr else set()
        areas = sorted(a for a in an | ar if isinstance((fn.get(f"{AREAS}/{a}") or fr.get(f"{AREAS}/{a}")), h5py.Group))
        for area in areas:
            if area not in an or area not in ar:
                comparisons.append(RustDatasetComparison(
                    area=area, dataset="(area group)", category="input",
                    status="missing_native" if area not in an else "missing_rust", passed=False))
                continue
            comparisons += compare_area_arrays(
                area, _read_area(fn, area), _read_area(fr, area), tolerance=tolerance, max_ids=max_ids)
            gn, gr = fn[f"{AREAS}/{area}"].attrs, fr[f"{AREAS}/{area}"].attrs
            diffs = {}
            for k in sorted(set(gn) | set(gr)):
                vn, vr = gn.get(k), gr.get(k)
                if vn is None or vr is None or np.asarray(vn).tobytes() != np.asarray(vr).tobytes():
                    diffs[k] = {"native": _jsonable(vn), "rust": _jsonable(vr)}
            if diffs:
                attr_diffs[area] = diffs
    return comparisons, attr_diffs


def _jsonable(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (bytes, np.bytes_)):
        return _decode(v)
    a = np.asarray(v)
    if a.dtype == np.uint8 and a.size > 1:
        return a.tobytes().hex()
    if a.dtype.kind == "S":
        return [_decode(x) for x in a.ravel()] if a.size > 1 else _decode(a)
    if a.dtype.names:
        return str(a.tolist())
    if a.size == 1:
        x = a.ravel()[0].item()
        return None if isinstance(x, float) and not math.isfinite(x) else x
    return [None if isinstance(x, float) and not math.isfinite(x) else x for x in a.ravel().tolist()]


# ---------------------------------------------------------------------------
# Expected differences: defect V-1 against a native HEC-RAS 7.0.1 oracle
# ---------------------------------------------------------------------------
#
# Method (conservative). HEC-RAS 7.0.1 obstructs Stage 1 face profiles with a
# ground-line layer's features, in ID order, only up to and including the
# first System Name system of two or more members; 7.0.2 and the engine use
# every feature. The engine's notice names the layers where this changes the
# result. A difference is explained only when all of these hold:
#
# 1. The native side is HEC-RAS 7.0.1 and the engine's V-1 notice fired.
# 2. The dataset is one V-1 can change (V1_*_DATASETS): face profiles and the
#    face tables, minima, low centroids, face-point elevations, cell volume
#    tables and cell minima derived from them.
# 3. Root faces: faces whose Faces Profile differs (values or point count) and
#    whose face line comes within V1_GATE_FACTOR x Max Reach of a feature (or
#    system) that 7.0.1 skipped. The skipped features are recomputed here from
#    the terrain HDF with the engine's rule; if that does not reproduce every
#    noticed layer, nothing is explained.
# 4. Face datasets may differ only on root faces, face points only at the ends
#    of root faces, and cells only next to root faces.
# 5. An ``Info`` table is explained only through its count column, and only
#    when both sides are contiguously packed (start offsets then follow from
#    the counts).
#
# Every other difference, including one outside the gate in an otherwise
# explained dataset, stays a mismatch and fails the run.


def _validate_unstored(t: Dict[str, np.ndarray], g, names: List[str]) -> List[str]:
    """Check the engine's face profiles that a HEC-RAS 6.6 write-back validates but does not write.

    ``_validate_area`` already checks ``FacePoints Elevation``. The face-profile
    tables must still be well formed before they are omitted: one ``Info`` row
    per face, two-dimensional ``Values``, and only finite values.
    """
    checked = []
    if "Faces Profile Info" in names or "Faces Profile Values" in names:
        n_faces = g["Faces FacePoint Indexes"].shape[0]
        info, vals = t.get("Faces Profile Info"), t.get("Faces Profile Values")
        if info is not None:
            _check(info.shape == (n_faces, 2), "Faces Profile Info: one (start, count) row per face")
            _check(bool(np.all(np.asarray(info) >= 0)), "Faces Profile Info: offsets and counts must be >= 0")
        if vals is not None:
            _check(vals.ndim == 2, "Faces Profile Values: a two-dimensional table")
            _check(bool(np.all(np.isfinite(vals))), "Faces Profile Values must be finite")
        checked.append("unstored face profiles well formed and finite")
    return checked


def _covers(info: np.ndarray, values: np.ndarray) -> bool:
    """Whether a packed ``Info`` table accounts for every ``Values`` row exactly once."""
    info = np.asarray(info)
    if info.ndim != 2 or info.shape[1] < 2:
        return False
    return _contiguous(info) and int(info[:, 1].astype(np.int64).sum()) == int(np.asarray(values).shape[0])


def _contiguous(info: np.ndarray) -> bool:
    """Packed ``Info`` rows: the first starts at offset 0 and each next row
    starts where the previous one ends. An empty table is packed."""
    info = np.asarray(info).astype(np.int64)
    if info.shape[0] == 0:
        return True
    if info.ndim != 2 or info.shape[1] < 2 or (info[:, :2] < 0).any():
        return False  # negative offsets or counts are not a packed layout
    if int(info[0, 0]) != 0:
        return False
    return info.shape[0] < 2 or bool(np.array_equal(info[1:, 0], info[:-1, 0] + info[:-1, 1]))


def _differing_owners(name: str, native: Mapping[str, np.ndarray], rust: Mapping[str, np.ndarray]) -> Optional[np.ndarray]:
    """Per owner (face, cell or face point): whether ``name`` differs bitwise. ``None`` if not decidable."""
    if name not in native or name not in rust:
        return None
    a, b = np.asarray(native[name]), np.asarray(rust[name])
    if a.dtype != b.dtype:
        # A dtype change is not a value difference V-1 can cause: never
        # attribute it to an owner (the comparison stays a mismatch).
        return None
    if name.endswith(" Info"):
        if a.shape != b.shape or a.ndim != 2 or a.shape[1] < 2 or not (_contiguous(a) and _contiguous(b)):
            return None
        values = name[: -len("Info")] + "Values"
        # A count change can only be attributed to its owner when both sides
        # have the Values table and each Info table accounts for every row of
        # it. Without both Values arrays the coverage cannot be shown.
        if values not in native or values not in rust:
            return None
        if np.asarray(native[values]).dtype != np.asarray(rust[values]).dtype:
            return None
        if not (_covers(a, np.asarray(native[values])) and _covers(b, np.asarray(rust[values]))):
            return None
        return a[:, 1] != b[:, 1]
    info = name[: -len("Values")] + "Info" if name.endswith(" Values") else None
    if info and info in native and info in rust:
        if np.asarray(native[info]).dtype != np.asarray(rust[info]).dtype:
            return None
        ia, ib = np.asarray(native[info]).astype(np.int64), np.asarray(rust[info]).astype(np.int64)
        if ia.shape != ib.shape or ia.ndim != 2 or a.shape[1:] != b.shape[1:]:
            return None
        if not (_covers(ia, a) and _covers(ib, b)):
            return None  # not a valid packed layout (negative or uncovered rows): not decidable
        mask = ia[:, 1] != ib[:, 1]
        same = np.flatnonzero(~mask)
        lengths = ia[same, 1]
        total = int(lengths.sum())
        if total:
            within = np.arange(total) - np.repeat(np.cumsum(lengths) - lengths, lengths)
            ra = np.repeat(ia[same, 0], lengths) + within
            rb = np.repeat(ib[same, 0], lengths) + within
            if ra.max() >= a.shape[0] or rb.max() >= b.shape[0]:
                return None
            neq, _, _ = _value_diffs(a[ra], b[rb])
            neq = np.asarray(neq).reshape(total, -1).any(axis=1)
            mask[np.repeat(same, lengths)[neq]] = True
        return mask
    if a.shape != b.shape or a.ndim == 0:
        return None
    neq, _, _ = _value_diffs(a, b)
    return np.asarray(neq).reshape(a.shape[0], -1).any(axis=1)


def _pt_seg(p: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    ab = b - a
    l2 = (ab * ab).sum(-1)
    safe = np.where(l2 > 0, l2, 1.0)
    t = np.where(l2 > 0, ((p - a) * ab).sum(-1) / safe, 0.0)
    t = np.clip(t, 0.0, 1.0)[..., None]
    return np.sqrt((((a + t * ab) - p) ** 2).sum(-1))


def polyline_distance(line_a: np.ndarray, line_b: np.ndarray) -> float:
    """Smallest distance between two polylines (``(n, 2)`` arrays); 0 where they cross."""
    a = np.asarray(line_a, float)[:, :2]
    b = np.asarray(line_b, float)[:, :2]
    if len(a) == 1:
        a = np.vstack([a, a])
    if len(b) == 1:
        b = np.vstack([b, b])
    a0, a1 = a[:-1, None, :], a[1:, None, :]
    b0, b1 = b[None, :-1, :], b[None, 1:, :]
    r, sv, qp = a1 - a0, b1 - b0, b0 - a0

    def cross(u, v):
        return u[..., 0] * v[..., 1] - u[..., 1] * v[..., 0]

    den = cross(r, sv)
    with np.errstate(divide="ignore", invalid="ignore"):
        t = cross(qp, sv) / den
        u = cross(qp, r) / den
    hit = (den != 0) & (t >= 0) & (t <= 1) & (u >= 0) & (u <= 1)
    if hit.any():
        return 0.0
    d = np.minimum.reduce([_pt_seg(a0, b0, b1), _pt_seg(a1, b0, b1), _pt_seg(b0, a0, a1), _pt_seg(b1, a0, a1)])
    return float(d.min())


def ground_line_systems(features: Sequence[Mapping[str, Any]]) -> Tuple[List[Optional[int]], List[List[int]]]:
    """Join named ground lines into systems as the engine does (``fm::ground_line_systems``).

    Each feature is ``{name, elevation_type, tolerance, points}``. A named
    feature joins the one whose start lies within
    :data:`V1_SYSTEM_SEARCH_RADIUS` of its end (and back from its start), with
    the same name, elevation type and float32 ``Elev Pt Tolerance`` bits.
    """
    n = len(features)
    of: List[Optional[int]] = [None] * n
    systems: List[List[int]] = []

    def first(k):
        return np.asarray(features[k]["points"][0], float)[:2]

    def last(k):
        return np.asarray(features[k]["points"][-1], float)[:2]

    def tol_bits(k):
        return np.float32(features[k].get("tolerance", np.nan)).tobytes()

    for i in range(n):
        name = str(features[i].get("name") or "").strip()
        if of[i] is not None or not name:
            continue
        sid = len(systems)
        chain = [i]
        of[i] = sid

        def joins(k, i=i, name=name):
            return (k != i and of[k] is None and str(features[k].get("name") or "").strip() == name
                    and features[k].get("elevation_type") == features[i].get("elevation_type")
                    and tol_bits(k) == tol_bits(i))

        for forward in (False, True):
            pt = last(i) if forward else first(i)
            while True:
                best = None
                for k in range(n):
                    if not joins(k):
                        continue
                    d = float(np.hypot(*(pt - (first(k) if forward else last(k)))))
                    if d < V1_SYSTEM_SEARCH_RADIUS and (best is None or d < best[1]):
                        best = (k, d)
                if best is None:
                    break
                k = best[0]
                of[k] = sid
                if forward:
                    chain.append(k)
                    pt = last(k)
                else:
                    chain.insert(0, k)
                    pt = first(k)
        systems.append(chain)
    return of, systems


def v1_skipped_features(features: Sequence[Mapping[str, Any]]) -> List[Tuple[np.ndarray, float]]:
    """Centrelines and Max Reach of the features (or systems) HEC-RAS 7.0.1 left out of face profiles.

    Rule (engine ``GroundLineSystemFix``): the cutoff is the last member, in ID
    order, of the multi-member system whose first member comes first. A lone
    feature after it, or a system whose last member is after it, was skipped.
    Units that draw nothing (no finite positive Max Reach) are omitted.
    """
    of, systems = ground_line_systems(features)
    multi = [m for m in systems if len(m) > 1]
    if not multi:
        return []
    cutoff = max(min(multi, key=min))
    out = []
    for fi in range(len(features)):
        if of[fi] is None:
            members = [fi]
        elif max(systems[of[fi]]) == fi:
            members = systems[of[fi]]
        else:
            continue
        if fi <= cutoff:
            continue
        reaches = [float(features[k].get("max_reach", np.nan)) for k in members]
        reach = max((r for r in reaches if math.isfinite(r)), default=float("nan"))
        if not (math.isfinite(reach) and reach > 0):
            continue
        pts = np.vstack([np.asarray(features[k]["points"], float)[:, :2] for k in members])
        out.append((pts, reach))
    return out


def read_ground_line_features(terrain_hdf: Path, layer: str) -> Optional[List[Dict[str, Any]]]:
    """Ground-line features of one terrain modification layer, in ID order, or ``None``."""
    import h5py

    with h5py.File(terrain_hdf, "r") as f:
        g = f.get(f"Modifications/{layer}")
        if not isinstance(g, h5py.Group) or _decode(g.attrs.get("Type", b"")) != "Levee":
            return None
        if not all(k in g for k in ("Attributes", "Polyline Info", "Polyline Points")):
            return None
        attrs = g["Attributes"][()]
        info = np.asarray(g["Polyline Info"][()]).astype(np.int64)
        pts = np.asarray(g["Polyline Points"][()], float)
    names = attrs.dtype.names or ()

    def col(row, key, default):
        return row[key] if key in names else default

    out = []
    for i, row in enumerate(attrs):
        start, count = int(info[i, 0]), int(info[i, 1])
        out.append({
            "name": _decode(col(row, "System Name", b"")).strip(),
            "elevation_type": _decode(col(row, "Elevation Type", b"")),
            "tolerance": float(col(row, "Elev Pt Tolerance", np.nan)),
            "max_reach": float(col(row, "Max Reach", np.nan)),
            "points": pts[start:start + count, :2],
        })
    return out


def _terrain_for_area(geom_hdf: Path, area: str) -> Optional[Path]:
    import h5py

    with h5py.File(geom_hdf, "r") as f:
        g = f.get(f"{AREAS}/{area}")
        tf = _decode(g.attrs.get("Terrain Filename", b"")) if g is not None else ""
        if not tf and "Geometry" in f:
            tf = _decode(f["Geometry"].attrs.get("Terrain Filename", b""))
    if not tf:
        return None
    p = Path(tf.replace("\\", "/"))
    p = p if p.is_absolute() else (Path(geom_hdf).parent / p)
    return p.resolve() if p.is_file() else None


def face_polylines(t: Mapping[str, np.ndarray], faces: Sequence[int]) -> List[np.ndarray]:
    """Face lines (end face points plus perimeter points) of ``faces``."""
    fpi = np.asarray(t["Faces FacePoint Indexes"]).astype(np.int64)
    xy = np.asarray(t["FacePoints Coordinate"], float)[:, :2]
    pinfo = t.get("Faces Perimeter Info")
    pvals = t.get("Faces Perimeter Values")
    out = []
    for j in faces:
        mid = np.zeros((0, 2))
        if pinfo is not None and pvals is not None and len(pinfo):
            s0, n = int(pinfo[j][0]), int(pinfo[j][1])
            if n > 0:
                mid = np.asarray(pvals[s0:s0 + n], float)[:, :2]
        out.append(np.vstack([xy[fpi[j, 0]], mid, xy[fpi[j, 1]]]))
    return out


def v1_face_gate(t: Mapping[str, np.ndarray], features: Sequence[Tuple[np.ndarray, float]]):
    """Return ``in_gate(faces) -> bool mask``: face lines within the skipped features' reach."""
    boxes = [(pts.min(0) - V1_GATE_FACTOR * r, pts.max(0) + V1_GATE_FACTOR * r) for pts, r in features]

    def in_gate(faces: np.ndarray) -> np.ndarray:
        faces = np.asarray(faces, dtype=np.int64)
        out = np.zeros(faces.size, bool)
        for k, line in enumerate(face_polylines(t, faces)):
            lo, hi = line.min(0), line.max(0)
            for (pts, r), (blo, bhi) in zip(features, boxes):
                if (hi < blo).any() or (lo > bhi).any():
                    continue
                if polyline_distance(line, pts) <= V1_GATE_FACTOR * r:
                    out[k] = True
                    break
        return out

    return in_gate


def classify_v1_differences(
    area: str,
    native: Mapping[str, np.ndarray],
    rust: Mapping[str, np.ndarray],
    comparisons: Sequence[RustDatasetComparison],
    in_gate,
    notice: Mapping[str, Any],
    max_ids: int = 20,
) -> List[Dict[str, Any]]:
    """Mark the V-1 differences of one area as expected (see the method above).

    ``in_gate(face_ids)`` returns which faces lie at a feature HEC-RAS 7.0.1
    skipped. Comparisons whose differing IDs are all explained become
    ``expected_difference`` and pass; partly explained ones stay failed and are
    labeled. Returns one entry per dataset with explained IDs.
    """
    if "Faces FacePoint Indexes" not in native:
        return []
    n_faces = int(np.asarray(native["Faces FacePoint Indexes"]).shape[0])
    profile = np.zeros(n_faces, bool)
    for name in ("Faces Profile Values", "Faces Profile Info"):
        m = _differing_owners(name, native, rust)
        if m is not None and m.size == n_faces:
            profile |= m
    cand = np.flatnonzero(profile)
    root = np.zeros(n_faces, bool)
    if cand.size:
        root[cand[np.asarray(in_gate(cand), bool)]] = True
    allowed: Dict[str, np.ndarray] = {"face": root}
    if "FacePoints Coordinate" in native:
        fp = np.zeros(int(np.asarray(native["FacePoints Coordinate"]).shape[0]), bool)
        ends = np.asarray(native["Faces FacePoint Indexes"]).astype(np.int64)[root].ravel()
        fp[ends[(ends >= 0) & (ends < fp.size)]] = True
        allowed["facepoint"] = fp
    if "Faces Cell Indexes" in native:
        cells = np.asarray(native["Faces Cell Indexes"]).astype(np.int64)[root].ravel()
        allowed["cell"] = cells[cells >= 0]
    kinds = {**{d: "face" for d in V1_FACE_DATASETS}, **{d: "facepoint" for d in V1_FACEPOINT_DATASETS},
             **{d: "cell" for d in V1_CELL_DATASETS}}
    url = notice.get("url") or V1_URL
    entries: List[Dict[str, Any]] = []
    for c in comparisons:
        kind = kinds.get(c.dataset)
        if c.area != area or kind is None or c.passed or c.status != "different" or c.category != "product":
            continue
        mask = _differing_owners(c.dataset, native, rust)
        if mask is None or kind not in allowed:
            c.labels.append("V-1 not classifiable (layout); reported as a mismatch")
            continue
        ok = allowed[kind]
        if kind == "cell":
            ok_mask = np.zeros(mask.size, bool)
            ok_mask[ok[ok < mask.size]] = True
        else:
            ok_mask = ok if ok.size == mask.size else np.zeros(mask.size, bool)
        explained = np.flatnonzero(mask & ok_mask)
        unexplained = np.flatnonzero(mask & ~ok_mask)
        if not explained.size:
            continue
        entry = {
            "area": area, "dataset": c.dataset, "id_kind": kind, "defect": "V-1", "reason": V1_REASON,
            "notice_id": notice.get("id", V1_NOTICE_ID), "url": url, "layers": list(notice.get("layers") or []),
            "n_explained": int(explained.size), "n_unexplained": int(unexplained.size),
            "ids": [int(i) for i in explained[:max_ids]],
            "unexplained_ids": [int(i) for i in unexplained[:max_ids]],
            "all_explained": not unexplained.size,
        }
        entries.append(entry)
        if not unexplained.size:
            c.status, c.passed = "expected_difference", True
            c.labels.append(f"expected: {V1_REASON} ({url})")
        else:
            c.labels.append(f"V-1 explains {explained.size} of {int(mask.sum())} differing {kind}s; "
                            f"{unexplained.size} unexplained")
    return entries


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def _md_scope(record: Mapping[str, Any]) -> str:
    """Markdown form of :func:`affected_scope`."""
    parts = []
    if record.get("layers"):
        parts.append("layers " + ", ".join(f"`{x}`" for x in record["layers"]))
    if record.get("areas"):
        parts.append("2D areas " + ", ".join(f"`{x}`" for x in record["areas"]))
    return "; ".join(parts) or "none listed"


@dataclass
class RustPreprocessResult:
    """Result of :func:`compute_rust_experimental`.

    Attributes:
        geometry_hdf: The geometry HDF that now holds the Rust products.
        source_geometry_hdf: The geometry HDF the engine read.
        in_place: Whether the source itself was written.
        engine: Engine provenance.
        options: Engine options (sort, units, threads, hecras_workers, the
            requested ``corrections``) and the ``correct_*`` switches.
        command: The exact engine command.
        engine_report: The engine's JSON report (per-area timings and counts).
        writeback: Write-back receipt (validation, dataset hashes, SHA-256).
        currency: Currency-attribute provenance: whether
            ``Property Tables Last Computed`` was restamped, the stamp, each
            area's before/after value, the attributes kept from the source
            (``Property Tables LC Hash``) and the attributes that changed.
        source_sha256: SHA-256 of the source geometry HDF before the run.
        elapsed_seconds: Wall time of the engine run and write-back.
        started_utc: ISO-8601 start time.
        file_version: The source's ``File Version`` label (``""`` if missing).
        version_warning: ``None`` for a supported label (HEC-RAS 7.0.1 or
            7.0.2); otherwise the warning that was issued.
        notices: The engine's notices, each ``{id, message, url, layers}``
            and, where the engine names 2D areas, ``areas`` (for example
            ``hecras-7.0.1-groundline-system-name`` when the engine applied
            HEC-RAS 7.0.2's fix of defect V-1, or
            ``hecras-composite-mask-worker-dependent`` with ``areas`` and
            ``hecras_workers`` on Composite LC areas when D-4 is not
            corrected). Logged once at WARNING.
        corrections: Opt-in corrections of unfixed native defects that
            changed the result, from the engine report:
            ``{id, name, layers}`` for W-1
            (``hecras-rotated-ellipse-face-crossings``) and
            ``{id, name, areas}`` for D-4 (``hecras-composite-mask-stale``)
            and D-5 (``hecras-face-mann-base-overrides``). Empty for
            native-equivalent output. When not empty, the written HDF carries
            the root attribute ``ras-commander Corrections``.
    """

    geometry_hdf: Path
    source_geometry_hdf: Path
    in_place: bool
    engine: RustEngineInfo
    options: Dict[str, Any]
    command: List[str]
    engine_report: Dict[str, Any]
    writeback: Dict[str, Any]
    source_sha256: str
    elapsed_seconds: float
    started_utc: str
    currency: Dict[str, Any] = field(default_factory=dict)
    file_version: str = ""
    version_warning: Optional[str] = None
    notices: List[Dict[str, Any]] = field(default_factory=list)
    corrections: List[Dict[str, Any]] = field(default_factory=list)
    experimental: bool = True

    @property
    def components(self) -> List[Dict[str, Any]]:
        return list(self.engine_report.get("components") or [])

    @property
    def refused(self) -> Optional[Dict[str, Any]]:
        return self.engine_report.get("refused")

    @property
    def qualified_components(self) -> List[str]:
        """The engine's qualified scope as it reports it (older engines: RAS Commander's copy)."""
        return list(self.engine_report.get("qualified_components") or QUALIFIED_GEOMETRY_COMPONENTS)

    @property
    def land_cover_regions(self) -> Dict[str, Dict[str, Any]]:
        """Engine user Manning's n region tables against the stored ones (compared, not written)."""
        return dict(self.writeback.get("land_cover_regions") or {})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "ras-commander-rust-preprocess/1",
            "experimental": True,
            "file_version": self.file_version,
            "version_warning": self.version_warning,
            "notices": [dict(n) for n in self.notices],
            "corrections": [dict(c) for c in self.corrections],
            "geometry_hdf": str(self.geometry_hdf),
            "source_geometry_hdf": str(self.source_geometry_hdf),
            "in_place": self.in_place,
            "engine": self.engine.to_dict(),
            "options": dict(self.options),
            "command": list(self.command),
            "source_sha256": self.source_sha256,
            "elapsed_seconds": self.elapsed_seconds,
            "started_utc": self.started_utc,
            "currency": self.currency,
            "writeback": self.writeback,
            "components": self.components,
            "qualified_components": self.qualified_components,
            "refused": self.refused,
            "land_cover_regions": self.land_cover_regions,
            "engine_report": self.engine_report,
        }


@dataclass
class RustEquivalenceReport:
    """Result of :func:`validate_rust_equivalence`.

    ``verdict`` is ``equivalent`` (every dataset bitwise, within tolerance,
    or equal to one of several disagreeing native runs), ``not equivalent``,
    or ``refused`` (the engine refused the input; nothing was compared).

    ``file_version`` is the staged geometry HDF's ``File Version`` label as
    both sides received it. ``version_warning`` is ``None`` for a supported
    label (HEC-RAS 7.0.1 or 7.0.2), otherwise the warning that was issued.

    ``notices`` are the engine's notices for the compared run.
    ``expected_differences`` lists, per dataset, the differing IDs explained
    by a known HEC-RAS defect the engine follows the fix of (today only V-1,
    against a native 7.0.1 oracle); a dataset whose differences are all
    explained has status ``expected_difference`` and passes.

    The compared engine output is always uncorrected. With any of
    ``correct_rotated_ellipse_crossings``, ``correct_composite_mask`` or
    ``correct_face_mann_overrides`` the harness also runs the engine once
    with every requested correction: ``corrections`` lists what that run
    corrected (with ``layers`` or ``areas``), ``corrections_requested`` the
    requested correction names, and ``correction_effect`` compares its
    products with the uncorrected Rust output (differing IDs and largest
    difference). None of these affects the verdict.
    """

    verdict: str
    project_folder: Path
    geometry: str
    hecras_version: str
    engine: Optional[RustEngineInfo]
    options: Dict[str, Any]
    tolerance: Union[None, float, Dict[str, float]]
    comparisons: List[RustDatasetComparison] = field(default_factory=list)
    native_runs: int = 0
    native_nondeterminism: List[Dict[str, Any]] = field(default_factory=list)
    corrected_departure: List[RustDatasetComparison] = field(default_factory=list)
    attribute_differences: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    engine_compare: Optional[Dict[str, Any]] = None
    labels: Dict[str, str] = field(default_factory=dict)
    refusal: Optional[str] = None
    refused_components: List[Dict[str, Any]] = field(default_factory=list)
    components: List[Dict[str, Any]] = field(default_factory=list)
    refused: Optional[Dict[str, Any]] = None
    work_dir: Optional[Path] = None
    native_geometry_hdfs: List[Path] = field(default_factory=list)
    rust_geometry_hdf: Optional[Path] = None
    report_json: Optional[Path] = None
    report_markdown: Optional[Path] = None
    timings: Dict[str, float] = field(default_factory=dict)
    started_utc: str = ""
    notes: List[str] = field(default_factory=list)
    currency: Dict[str, Any] = field(default_factory=dict)
    stage2_coverage: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    file_version: str = ""
    version_warning: Optional[str] = None
    notices: List[Dict[str, Any]] = field(default_factory=list)
    expected_differences: List[Dict[str, Any]] = field(default_factory=list)
    corrections: List[Dict[str, Any]] = field(default_factory=list)
    correction_effect: List[RustDatasetComparison] = field(default_factory=list)
    corrections_requested: List[str] = field(default_factory=list)
    land_cover_regions: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @property
    def equivalent(self) -> bool:
        return self.verdict == "equivalent"

    def failures(self) -> List[RustDatasetComparison]:
        return [c for c in self.comparisons if not c.passed]

    def to_dataframe(self):
        """One row per compared dataset (schema ``rust_preprocess_equivalence``)."""
        import pandas as pd

        cols = ["area", "dataset", "category", "status", "passed", "dtype", "values", "n_different",
                "max_abs_diff", "max_ulp", "id_kind", "n_ids_different", "ids_different", "tolerance", "labels"]
        rows = [{k: getattr(c, k) for k in cols} for c in self.comparisons]
        return pd.DataFrame(rows, columns=cols)

    def to_dict(self) -> Dict[str, Any]:
        def cmp(c: RustDatasetComparison) -> Dict[str, Any]:
            d = asdict(c)
            d["max_abs_diff"] = None if not math.isfinite(d["max_abs_diff"]) else d["max_abs_diff"]
            d["shape_native"], d["shape_rust"] = list(c.shape_native), list(c.shape_rust)
            return d

        return {
            "schema": "ras-commander-rust-preprocess-equivalence/1",
            "experimental": True,
            "verdict": self.verdict,
            "project_folder": str(self.project_folder),
            "geometry": self.geometry,
            "hecras_version": self.hecras_version,
            "file_version": self.file_version,
            "version_warning": self.version_warning,
            "notices": [dict(n) for n in self.notices],
            "expected_differences": [dict(e) for e in self.expected_differences],
            "corrections": [dict(c) for c in self.corrections],
            "corrections_requested": list(self.corrections_requested),
            "engine": self.engine.to_dict() if self.engine else None,
            "options": self.options,
            "tolerance": self.tolerance,
            "native_runs": self.native_runs,
            "refusal": self.refusal,
            "refused_components": [dict(c) for c in self.refused_components],
            "components": self.components,
            "refused": self.refused,
            "land_cover_regions": self.land_cover_regions,
            "summary": self.summary(),
            "comparisons": [cmp(c) for c in self.comparisons],
            "native_nondeterminism": self.native_nondeterminism,
            "corrected_departure": [cmp(c) for c in self.corrected_departure],
            "correction_effect": [cmp(c) for c in self.correction_effect],
            "attribute_differences": self.attribute_differences,
            "currency": self.currency,
            "stage2_coverage": self.stage2_coverage,
            "engine_compare": self.engine_compare,
            "labels": self.labels,
            "notes": self.notes,
            "work_dir": str(self.work_dir) if self.work_dir else None,
            "native_geometry_hdfs": [str(p) for p in self.native_geometry_hdfs],
            "rust_geometry_hdf": str(self.rust_geometry_hdf) if self.rust_geometry_hdf else None,
            "timings": self.timings,
            "started_utc": self.started_utc,
        }

    def summary(self) -> Dict[str, Any]:
        by = {}
        for c in self.comparisons:
            by[c.status] = by.get(c.status, 0) + 1
        products = [c for c in self.comparisons if c.category == "product"]
        return {
            "datasets": len(self.comparisons),
            "product_datasets": len(products),
            "by_status": by,
            "expected_differences": [f"{e['area']}/{e['dataset']}" for e in self.expected_differences
                                     if e.get("all_explained")],
            "failed": [f"{c.area}/{c.dataset}" for c in self.failures()],
        }

    def to_markdown(self) -> str:
        s = self.summary()
        lines = [
            "# Experimental Rust geometry preprocessing: equivalence report",
            "",
            "> **Experimental.** This report compares the Rust engine with native HEC-RAS "
            "preprocessing on this model only. It is evidence for this model, engine build and "
            "HEC-RAS version; it does not qualify other models, and it is not a hydraulic review.",
            "",
            f"- **Verdict:** **{self.verdict}**",
            f"- Project: `{self.project_folder}`",
            f"- Geometry: `{self.geometry}`",
            f"- HEC-RAS (native side): {self.hecras_version} through RAS Commander "
            "(2D: `RasMap.recompute_property_tables`; 1D, storage areas and connectivity: geometry-only "
            "plan compute with HTAB forced; pipes and pump cells: forced mesh rebuild with "
            "`RasProcess.compute_geometry`)",
            f"- Geometry HDF File Version: `{self.file_version or 'missing'}`",
        ]
        if self.version_warning:
            lines += ["", f"> **File Version mismatch.** {self.version_warning}", ""]
        for n in self.notices:
            lines += ["", f"> **Engine notice `{n.get('id')}`.** {n.get('message')} Affected {_md_scope(n)}.", ""]
        if self.engine:
            lines.append(f"- Engine: `{self.engine.version}`, sha256 `{self.engine.sha256}`")
        lines += [
            f"- Engine options: `{json.dumps(self.options)}`",
            f"- Tolerance: {'bitwise' if self.tolerance is None else json.dumps(self.tolerance)}",
            f"- Native runs: {self.native_runs}",
            f"- Started (UTC): {self.started_utc}",
            "",
        ]
        if self.refusal:
            lines += ["## Refused", "", "The engine refused this input; nothing was compared:", "",
                      "```text", self.refusal, "```", ""]
            if self.refused_components:
                lines += ["| Component | Count | Read from |", "|---|---:|---|"]
                lines += [f"| `{c.get('id')}` ({c.get('label')}) | {c.get('count')} | "
                          f"{c.get('source')}: `{c.get('location')}` |" for c in self.refused_components]
                lines += ["", "Preprocess this geometry with native HEC-RAS.", ""]
        if self.components:
            lines += ["## Geometry components (engine scope check)", "",
                      "| Component | Count | Read from |", "|---|---:|---|"]
            lines += [f"| `{c.get('id')}` ({c.get('label')}) | {c.get('count')} | "
                      f"{c.get('source')}: `{c.get('location')}` |" for c in self.components]
            allowed = self.options.get("allow_unqualified_components") if isinstance(self.options, Mapping) else None
            if allowed:
                lines += ["", f"Unqualified components allowed for validation only: `{', '.join(allowed)}`."]
            lines.append("")
        if self.comparisons:
            lines += [
                f"## Datasets ({s['datasets']} compared, {s['product_datasets']} products)", "",
                "| Area | Dataset | Kind | Status | Values | Differing | Max abs | Max ulp | IDs differing | Labels |",
                "|---|---|---|---|---:|---:|---:|---:|---|---|",
            ]
            for c in self.comparisons:
                ids = f"{c.n_ids_different} {c.id_kind}" + (
                    f" ({', '.join(map(str, c.ids_different[:8]))}{', …' if c.n_ids_different > 8 else ''})"
                    if c.n_ids_different else "")
                mad = "inf" if not math.isfinite(c.max_abs_diff) else f"{c.max_abs_diff:.6g}"
                lines.append(
                    f"| {c.area} | {c.dataset} | {c.category} | {c.status} | {c.values:,} | "
                    f"{c.n_different:,} | {mad} | {c.max_ulp} | {ids if c.n_ids_different else '—'} | "
                    f"{', '.join(c.labels) or '—'} |"
                )
            lines.append("")
        if self.expected_differences:
            lines += ["## Expected differences (known HEC-RAS defects)", "",
                      "The engine follows HEC-RAS 7.0.2's fix of these defects, so it is expected to "
                      "differ from this native oracle here. Only IDs located at the affected "
                      "features are explained; anything else stays a mismatch.", "",
                      "| Area | Dataset | Defect | Explained | Unexplained | Explained IDs | Reference |",
                      "|---|---|---|---:|---:|---|---|"]
            for e in self.expected_differences:
                ids = ", ".join(map(str, e["ids"][:8])) + (", …" if e["n_explained"] > 8 else "")
                lines.append(f"| {e['area']} | {e['dataset']} | {e['reason']} | {e['n_explained']} {e['id_kind']} | "
                             f"{e['n_unexplained']} | {ids or '—'} | {e['url']} |")
            lines.append("")
        if self.native_nondeterminism:
            lines += ["## Native run-to-run differences", "",
                      "Native runs on identical copies disagreed on these datasets:", ""]
            for d in self.native_nondeterminism:
                lines.append(f"- run {d['run']} vs run 1: `{d['area']}/{d['dataset']}`, "
                             f"{d['n_ids_different']} {d['id_kind']} (first: {d['ids_different'][:8]})")
            lines.append("")
        if self.corrected_departure:
            lines += ["## Corrected-mode departure from native (informational)", "",
                      "Corrected mode uses a fresh Composite LC mask and may change the units constant. It can differ "
                      "wherever those defects act. These rows do not affect the verdict.", "",
                      "| Area | Dataset | Status | Differing values | IDs differing |",
                      "|---|---|---|---:|---:|"]
            for c in self.corrected_departure:
                lines.append(f"| {c.area} | {c.dataset} | {c.status} | {c.n_different:,} | "
                             f"{c.n_ids_different} {c.id_kind} |")
            lines.append("")
        if self.corrections or self.correction_effect or self.corrections_requested:
            requested = ", ".join(f"`{ENGINE_CORRECTIONS.get(n, n)}`" for n in self.corrections_requested) or "not recorded"
            ids = ", ".join(f"`{c.get('id')}` ({_md_scope(c)})"
                            for c in self.corrections) or "none (the requested corrections changed nothing)"
            lines += ["## Opt-in correction effect (informational)", "",
                      "The verdict above compares the uncorrected engine output with native. A separate "
                      "engine run with the requested corrections gave these differences from the "
                      f"uncorrected output. Requested: {requested}. Corrections applied: {ids}.", "",
                      "| Area | Dataset | Status | Differing values | IDs differing | Max abs |",
                      "|---|---|---|---:|---:|---:|"]
            for c in self.correction_effect:
                mad = "inf" if not math.isfinite(c.max_abs_diff) else f"{c.max_abs_diff:.6g}"
                lines.append(f"| {c.area} | {c.dataset} | {c.status} | {c.n_different:,} | "
                             f"{c.n_ids_different} {c.id_kind} | {mad} |")
            lines.append("")
        if self.attribute_differences:
            lines += ["## Area attribute differences (informational)", "",
                      f"Both sides stamp `{LAST_COMPUTED_ATTR}` with their own completion time, so "
                      f"it differs by the time between runs. The Rust write-back keeps `{LC_HASH_ATTR}` "
                      "from the staged input, because the native hash cannot be reproduced exactly; "
                      "native rewrites it when its input-derived value differs.", ""]
            for area, diffs in self.attribute_differences.items():
                for k, v in diffs.items():
                    why = {LAST_COMPUTED_ATTR: " (timestamp; expected)",
                           LC_HASH_ATTR: " (kept from input by the Rust write-back; not reproduced)"}.get(k, "")
                    lines.append(f"- `{area}` `{k}`: native `{v['native']}`, Rust `{v['rust']}`{why}")
            lines.append("")
        if any(c.get("present") for c in self.stage2_coverage.values()):
            lines += ["## Stage 2 infiltration and impervious coverage", "",
                      "Infiltration and Percent Impervious datasets are present. The engine's "
                      "`--compare` checks Stage 2 only through `Cells Center Manning's n`, so it does "
                      "**not** compare these arrays; that coverage arrives with the engine's "
                      "workstream P (in progress). The dataset table above compares the arrays the "
                      "engine computed. Arrays it did not compute keep the staged input and are listed "
                      "here as not compared.", ""]
            for area, c in self.stage2_coverage.items():
                if not c.get("present"):
                    continue
                lines.append(f"- `{area}`: compared (engine output) {len(c['compared'])}: "
                             f"{', '.join(f'`{d}`' for d in c['compared']) or 'none'}")
                lines.append(f"- `{area}`: **not compared** (not computed by the engine; carried from "
                             f"the input) {len(c['not_compared'])}: "
                             f"{', '.join(f'`{d}`' for d in c['not_compared']) or 'none'}")
                lines.append(f"- `{area}`: engine `--compare`: not covered ({len(c['present'])} datasets)")
            lines.append("")
        if self.land_cover_regions:
            lines += ["## User Manning's n regions (informational)", "",
                      "The engine computes these tables but has no writer for them, so the Rust "
                      "geometry keeps the stored tables. `same_set` means the same rows in another "
                      "order (R2-1). These rows do not affect the verdict.", "",
                      "| Dataset | Status | Rows |", "|---|---|---:|"]
            lines += [f"| `{p}` | {r.get('status')} | {r.get('rows', '')} |"
                      for p, r in self.land_cover_regions.items()]
            lines.append("")
        if self.engine_compare:
            lines += ["## Engine `--compare` against native run 1", "",
                      "The engine's own per-stage parity check, run on the native output:", ""]
            for area, parity in self.engine_compare.items():
                lines.append(f"- `{area}`: " + "; ".join(_parity_summary(parity or {})))
            lines.append("")
        if self.labels:
            lines += ["## Known native behaviours referenced", ""]
            lines += [f"- **{k}.** {v}" for k, v in self.labels.items()]
            lines.append("")
        if self.notes:
            lines += ["## Notes", ""] + [f"- {n}" for n in self.notes] + [""]
        lines += ["## Files", ""]
        if self.work_dir:
            lines.append(f"- Work folder: `{self.work_dir}`")
        for p in self.native_geometry_hdfs:
            lines.append(f"- Native geometry HDF: `{p}`")
        if self.rust_geometry_hdf:
            lines.append(f"- Rust geometry HDF: `{self.rust_geometry_hdf}`")
        if self.timings:
            lines += ["", "## Timings (s)", ""] + [f"- {k}: {v:.1f}" for k, v in self.timings.items()]
        return "\n".join(lines) + "\n"

    def write(self, folder: Path, stem: str = "rust_equivalence_report") -> Tuple[Path, Path]:
        """Write the JSON and markdown reports into ``folder`` and return both paths."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.report_json = folder / f"{stem}.json"
        self.report_markdown = folder / f"{stem}.md"
        self.report_json.write_text(json.dumps(self.to_dict(), indent=2, default=str), encoding="utf-8")
        self.report_markdown.write_text(self.to_markdown(), encoding="utf-8")
        return self.report_json, self.report_markdown


def _parity_summary(parity: Mapping[str, Any]) -> List[str]:
    """One phrase per stage of an engine ``--compare`` parity block."""
    out = []
    s1 = parity.get("stage1") or {}
    if s1:
        out.append(f"stage 1 faces bitwise {s1.get('bitwise_faces_all', s1.get('bitwise_faces'))}/{s1.get('faces')}")
    s2 = parity.get("stage2_cell_n") or {}
    if "values" in s2:
        out.append(f"cell n bitwise {s2.get('bitwise')}/{s2.get('values')}")
    s3 = parity.get("stage3") or {}
    if "faces" in s3:
        out.append(f"stage 3 faces bitwise {s3.get('faces_bitwise')}/{s3.get('faces')}")
    s4 = (parity.get("stage4") or {}).get("volume_all") or {}
    if "cells" in s4:
        out.append(f"stage 4 cells bitwise {s4.get('bitwise_cells')}/{s4.get('cells')}")
    return out or ["no parity data"]


# ---------------------------------------------------------------------------
# Compute (experimental)
# ---------------------------------------------------------------------------


def _warn_experimental(what: str) -> None:
    warnings.warn(
        f"{what} uses the EXPERIMENTAL Rust geometry preprocessor. It is not a drop-in "
        "replacement for native HEC-RAS preprocessing: prove equivalence on your own model "
        "with GeomPreprocessor.validate_rust_equivalence() before any production use.",
        ExperimentalWarning,
        stacklevel=3,
    )


def _as_geometry_hdf(geom: Union[str, Path]) -> Path:
    p = Path(geom)
    if p.suffix.lower() != ".hdf":
        p = p.with_name(p.name + ".hdf")
    return p


def compute_rust_experimental(
    geom: Union[str, Path],
    *,
    engine_exe: Union[str, Path, "RustEngineInfo", None] = None,
    out_path: Union[str, Path, None] = None,
    in_place: bool = False,
    threads: Optional[int] = None,
    native_compatible: Optional[bool] = None,
    sort: str = "introsort",
    units: Optional[str] = None,
    restore_mtime: bool = True,
    restamp_currency: bool = True,
    timeout: Optional[float] = DEFAULT_ENGINE_TIMEOUT,
    keep_bundle: bool = False,
    require_supported_version: bool = False,
    allow_file_version_mismatch: Optional[bool] = None,
    correct_rotated_ellipse_crossings: bool = False,
    correct_composite_mask: bool = False,
    correct_face_mann_overrides: bool = False,
    hecras_workers: Optional[int] = None,
    hecras_network_share_mfn_drop: bool = False,
    hecras_processors: Optional[int] = None,
    correct_green_ampt_optional: bool = False,
    correct_node_terrain_mods: bool = False,
) -> RustPreprocessResult:
    """Implementation of :meth:`GeomPreprocessor.compute_rust_experimental`."""
    t0 = time.perf_counter()  # ``timeout`` covers the checks, probe, engine run and write-back
    _warn_experimental("compute_rust_experimental()")
    strict = resolve_version_policy(require_supported_version, allow_file_version_mismatch, stacklevel=4)
    correct_composite_mask, correct_face_mann_overrides, units = _resolve_native_compatible(
        native_compatible, correct_composite_mask, correct_face_mann_overrides, units, stacklevel=5)
    requested = _requested_corrections(rotated_ellipse_crossings=correct_rotated_ellipse_crossings,
                                       composite_mask=correct_composite_mask,
                                       face_mann_overrides=(correct_face_mann_overrides
                                                            and not hecras_network_share_mfn_drop),
                                       green_ampt_optional=correct_green_ampt_optional,
                                       node_terrain_mods=correct_node_terrain_mods)
    if hecras_processors is None:
        hecras_processors = default_hecras_processors()
    src = _as_geometry_hdf(geom).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"geometry HDF not found: {src}")
    if in_place and out_path is not None:
        raise ValueError("give out_path or in_place=True, not both")
    if not in_place and out_path is None:
        raise ValueError(
            "out_path is required unless in_place=True; the source geometry HDF is never "
            "modified unless asked explicitly"
        )
    target = src if in_place else Path(out_path).resolve()
    if not in_place:
        if target == src:
            raise ValueError("out_path is the source geometry HDF; pass in_place=True to write it")
        if target.exists():
            raise FileExistsError(f"out_path exists: {target}")
    fv, complete, areas = geometry_preconditions(src)
    version_warning = check_file_version(
        src.name, fv, require_supported_version=strict,
        hint=("Convert the geometry with native HEC-RAS 7.0.2 or 7.0.1 first (for example "
              "GeomPreprocessor.run_geometry_preprocessor on a project copy)."),
    )
    if not complete:
        raise RustPreprocessError(f"{src.name}: Complete Geometry is not True; run native geometry preprocessing first")
    has_pipes = _has_pipes(src)
    if not areas and not has_pipes and not _has_cross_sections(src):
        # Nothing the engine computes. The reason id predates 1D and pipe support.
        raise RustPreprocessRefusedError(
            "no 2D flow areas, 1D cross sections or pipe networks: the Rust preprocessor has "
            "nothing to compute. Preprocess this geometry with native HEC-RAS",
            src, reason="no-2d-flow-areas")
    options = _engine_options(sort, units, threads, require_supported_version=strict,
                              corrections=requested, hecras_workers=hecras_workers,
                              hecras_processors=hecras_processors,
                              hecras_network_share_mfn_drop=hecras_network_share_mfn_drop,
                              rebuild_pipes=has_pipes)
    def left() -> Optional[float]:
        if timeout is None:
            return None
        rest = float(timeout) - (time.perf_counter() - t0)
        if rest <= 0:
            raise RustPreprocessError(f"the {timeout:g} s time budget ran out before the Rust write-back finished")
        return rest

    probe_budget = left()
    engine = resolve_engine(engine_exe, timeout=min(60.0, probe_budget) if probe_budget else 60.0)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")

    source_sha = _sha256(src)
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="ras-preprocess-bundle-", dir=target.parent))
    bundle = work / "bundle"
    try:
        report, cmd = run_engine(engine, src, out_bundle=bundle, options=options, timeout=left())
        if _sha256(src) != source_sha:
            raise RustPreprocessError(f"{src} changed while computing the engine bundle")
        if not in_place:
            # Reserve the requested output before copying, so concurrent calls
            # cannot overwrite or remove another caller's HDF.
            with target.open("xb") as dest:
                try:
                    with src.open("rb") as original:
                        shutil.copyfileobj(original, dest)
                    dest.close()
                    shutil.copystat(src, target)
                    # The new copy is ours to write, even when the source is read-only.
                    os.chmod(target, os.stat(target).st_mode | stat.S_IWRITE)
                except BaseException:
                    dest.close()
                    target.unlink(missing_ok=True)
                    raise
        try:
            receipt = _write_component_bundle(target, bundle, engine, restore_mtime=restore_mtime,
                                   restamp_currency=restamp_currency,
                                   require_supported_version=strict,
                                   timeout=left(), sort=options["sort"])
        except Exception:
            if not in_place:
                target.unlink(missing_ok=True)
            raise
        if not in_place:
            Path(receipt["backup"]).unlink(missing_ok=True)
            receipt["backup"] = None
    finally:
        if keep_bundle:
            logger.info("Kept engine bundle at %s", bundle)
        else:
            shutil.rmtree(work, ignore_errors=True)
    if keep_bundle:
        receipt["bundle"] = str(bundle)
    notices = engine_notices(report) or list(receipt.get("notices") or [])
    log_notices(notices, src.name)
    corrections = engine_corrections(report) or list(receipt.get("corrections") or [])
    log_corrections(corrections, src.name)
    return RustPreprocessResult(
        geometry_hdf=target,
        source_geometry_hdf=src,
        in_place=in_place,
        engine=engine,
        options={**options, "restamp_currency": restamp_currency,
                 "allow_file_version_mismatch": not strict,
                 "correct_rotated_ellipse_crossings": bool(correct_rotated_ellipse_crossings),
                 "correct_composite_mask": bool(correct_composite_mask),
                 "correct_face_mann_overrides": bool(correct_face_mann_overrides),
                 "correct_green_ampt_optional": bool(correct_green_ampt_optional),
                 "correct_node_terrain_mods": bool(correct_node_terrain_mods)},
        command=cmd,
        engine_report=report,
        writeback=receipt,
        currency=receipt.get("currency", {}),
        source_sha256=source_sha,
        elapsed_seconds=time.perf_counter() - t0,
        started_utc=started,
        file_version=fv,
        version_warning=version_warning,
        notices=notices,
        corrections=corrections,
    )


# ---------------------------------------------------------------------------
# Equivalence harness
# ---------------------------------------------------------------------------


_COPY_IGNORE = shutil.ignore_patterns(
    "*.p[0-9][0-9].hdf", "*.p[0-9][0-9].tmp.hdf", "*.bak", "*.pre-rust.bak", "*.dss.lock",
    "*.computeMsgs.txt", "*.log",
)


def _resolve_project(project: Union[str, Path]) -> Tuple[Path, Optional[Path]]:
    p = Path(project).resolve()
    if p.is_file() and p.suffix.lower() == ".prj":
        return p.parent, p
    if p.is_dir():
        return p, None
    raise FileNotFoundError(f"project folder or .prj not found: {project}")


def _resolve_geom(ras_obj, geom: Union[str, int, Path]) -> Tuple[str, Path]:
    """Return (geometry number, plain-text geometry path) in the initialized project.

    The geometry comes from project metadata (``geom_df``), not from a path
    built from the project name. A numeric selector names a ``geom_df`` row;
    a path selector must name the text (or HDF) of that row. A selector that
    ``geom_df`` does not list, or lists more than once, raises ``ValueError``,
    as does a recorded ``hdf_path`` other than ``<geometry text>.hdf``, which
    the Rust route refuses too.
    """
    from ._preprocess_engine import _geometry_metadata_row, _metadata_paths, _recorded_hdf_mismatch

    if isinstance(geom, Path) or (isinstance(geom, str) and ("." in geom or os.sep in geom or "/" in geom)):
        g = Path(geom)
        text = g.name[:-4] if g.name.lower().endswith(".hdf") else g.name
        suffix = text.rsplit(".", 1)[-1]
        if not (suffix[:1].lower() == "g" and suffix[1:].isdigit()):
            raise ValueError(f"not a geometry file: {geom}")
        num = suffix[1:].zfill(2)
    else:
        num = str(geom).strip().lower().removeprefix("g").zfill(2)
        text = None
    row, reason = _geometry_metadata_row(ras_obj, num)
    if row is None:
        raise ValueError(f"geometry selector {geom!r}: {reason}")
    meta_text, expected_hdf, recorded_hdf = _metadata_paths(row)
    if not meta_text.name.lower().endswith(f".g{num}"):
        raise ValueError(f"geometry selector {geom!r}: geom_df names {meta_text.name} for g{num}")
    mismatch = _recorded_hdf_mismatch(meta_text, expected_hdf, recorded_hdf)
    if mismatch:
        raise ValueError(f"geometry selector {geom!r}: {mismatch}")
    if text is not None and text.lower() != meta_text.name.lower():
        raise ValueError(f"geometry selector {geom!r} does not match {meta_text.name}, the g{num} of geom_df")
    return num, Path(ras_obj.project_folder) / meta_text.name


def _plan_for_geom(ras_obj, geom_num: str, plan_number: Optional[str]) -> Optional[str]:
    if plan_number is not None:
        plan = str(plan_number).zfill(2)
        # The native reference is only valid if that plan preprocesses this
        # geometry: read its Geom File= from the staged plan file.
        import re

        plan_file = Path(ras_obj.project_folder) / f"{ras_obj.project_name}.p{plan}"
        try:
            text = plan_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RustPreprocessError(f"cannot read {plan_file.name} to check its geometry: {exc}") from exc
        match = re.search(r"^\s*Geom File\s*=\s*g?(\w+)\s*$", text, re.M | re.I)
        if match is None or match.group(1).zfill(2) != str(geom_num).zfill(2):
            found = f"g{match.group(1)}" if match else "no geometry"
            raise RustPreprocessError(
                f"plan_number={plan} uses {found}, not g{str(geom_num).zfill(2)}; its native run cannot "
                "serve as the reference for this geometry")
        return plan
    df = ras_obj.plan_df
    for col in ("geometry_number", "Geom File"):
        if col in df.columns:
            hits = df[df[col].astype(str).str.lower().str.removeprefix("g").str.zfill(2) == geom_num]
            if len(hits):
                return str(hits.iloc[0]["plan_number"]).zfill(2)
    return None


def _poison_products(geom_hdf: Path) -> List[str]:
    """Overwrite stored float products with NaN so the engine cannot use them.

    The engine documents that it reads no stored Stage 1-4 product. This
    makes that a tested fact for each harness run: any product the engine did
    read would turn its output non-finite and fail validation, and any product
    it did not rewrite stays NaN and is reported as a difference.
    """
    import h5py

    poisoned = []
    with h5py.File(geom_hdf, "r+") as f:
        if AREAS not in f:  # 1D-only or pipe-only geometry
            return poisoned
        for area, g in f[AREAS].items():
            if not isinstance(g, h5py.Group):
                continue

            def visit(name, obj):
                if isinstance(obj, h5py.Dataset) and _is_product(name) and obj.dtype.kind == "f" and obj.size:
                    obj[...] = np.nan
                    poisoned.append(f"{area}/{name}")
            g.visititems(visit)
    return poisoned


def _poison_paths(geom_hdf: Path, paths: Sequence[str]) -> List[str]:
    """Overwrite the float datasets at these full HDF paths with NaN.

    Used for the 1D cross-section products on the native side of the harness:
    a native run that skipped them would leave NaN behind, which
    :func:`_unrecomputed_paths` turns into an error instead of a silent reuse
    of the staged tables.
    """
    import h5py

    poisoned = []
    with h5py.File(geom_hdf, "r+") as f:
        for path in paths:
            d = f.get(path)
            if isinstance(d, h5py.Dataset) and d.dtype.kind == "f" and d.size:
                d[...] = np.nan
                poisoned.append(path)
    return poisoned


# Groups of the 1D cross-section products the engine's 1D writer replaces
# (engine scripts/xs_tables/write_back.py).
ONE_D_PRODUCT_GROUPS = (
    "Geometry/Cross Sections/Property Tables",
    "Geometry/Cross Sections/Flow Distribution",
    "Geometry/GeomPreprocess/XSEC Properties",
)


def _one_d_product_paths(geom_hdf: Path) -> List[str]:
    """Full paths of the stored float 1D cross-section product datasets."""
    import h5py

    out: List[str] = []
    with h5py.File(geom_hdf, "r") as f:
        for group in ONE_D_PRODUCT_GROUPS:
            g = f.get(group)
            if not isinstance(g, h5py.Group):
                continue

            def visit(name, obj, group=group):
                if isinstance(obj, h5py.Dataset) and obj.dtype.kind == "f":
                    out.append(f"{group}/{name}")
            g.visititems(visit)
    return out


def _nan_masks_paths(geom_hdf: Path, paths: Sequence[str]) -> Dict[str, np.ndarray]:
    import h5py

    with h5py.File(geom_hdf, "r") as f:
        return {p: np.isnan(f[p][()]) for p in paths
                if isinstance(f.get(p), h5py.Dataset) and f[p].dtype.kind == "f"}


def _unrecomputed_paths(geom_hdf: Path, poisoned: Sequence[str],
                        before_nan: Mapping[str, np.ndarray]) -> List[str]:
    """Poisoned full-path datasets that are missing or hold NaN where the input did not."""
    import h5py

    stale = []
    with h5py.File(geom_hdf, "r") as f:
        for path in poisoned:
            d = f.get(path)
            if not isinstance(d, h5py.Dataset):
                stale.append(f"{path} (missing)")
                continue
            nan = np.isnan(d[()])
            ref = before_nan.get(path)
            extra = nan if ref is None or ref.shape != nan.shape else nan & ~ref
            if extra.any():
                stale.append(f"{path} ({int(extra.sum())} values)")
    return stale


def _nan_masks(geom_hdf: Path) -> Dict[str, np.ndarray]:
    """NaN masks of the float products (ghost cells carry NaN by convention)."""
    import h5py

    out: Dict[str, np.ndarray] = {}
    with h5py.File(geom_hdf, "r") as f:
        if AREAS not in f:
            return out
        for area, g in f[AREAS].items():
            if not isinstance(g, h5py.Group):
                continue

            def visit(name, obj):
                if isinstance(obj, h5py.Dataset) and _is_product(name) and obj.dtype.kind == "f":
                    out[f"{area}/{name}"] = np.isnan(obj[()])
            g.visititems(visit)
    return out


def _unrecomputed(geom_hdf: Path, poisoned: Sequence[str], before_nan: Mapping[str, np.ndarray]) -> List[str]:
    """Poisoned datasets that still hold NaN where the unpoisoned input did not.

    Native preprocessing reports success when it skips an area, keeping its old
    tables (the stale-success failure). Poisoning the copy turns that into
    detectable NaN instead of a silent reuse of the input tables.
    """
    import h5py

    stale = []
    with h5py.File(geom_hdf, "r") as f:
        for item in poisoned:
            area, name = item.split("/", 1)
            v = f[f"{AREAS}/{area}/{name}"][()]
            nan = np.isnan(v)
            ref = before_nan.get(item)
            extra = nan if ref is None or ref.shape != nan.shape else nan & ~ref
            if extra.any():
                stale.append(f"{item} ({int(extra.sum())} values)")
    return stale


def _long_faces(t: Mapping[str, np.ndarray]) -> np.ndarray:
    info = t.get("Faces Profile Info")
    if info is None or not len(info):
        return np.zeros(0, int)
    return np.flatnonzero(np.asarray(info)[:, 1] > LONG_FACE_POINTS)


def _needs_native_conversion(
    file_version: Optional[str], complete: Optional[bool], hecras_version: str, strict: bool
) -> bool:
    """Whether the staged geometry HDF must be converted with native ``hecras_version``.

    Always for an incomplete or missing HDF; never for a supported label
    (HEC-RAS 7.0.1 or 7.0.2). An unsupported label is converted, unless it
    already names the native side's version and the run is not strict (for
    example a 7.1 HDF validated against native 7.1 is used as is).
    """
    if not complete:
        return True
    if file_version in SUPPORTED_FILE_VERSIONS:
        return False
    return strict or _label_hecras_version(file_version) != str(hecras_version)


def _is_hecras_701(version: Optional[str]) -> bool:
    return str(version or "").strip() == "7.0.1"


def _classify_v1_run(
    geom_hdf: Path,
    native_arrays: Mapping[str, Mapping[str, np.ndarray]],
    rust_arrays: Mapping[str, Mapping[str, np.ndarray]],
    comparisons: Sequence[RustDatasetComparison],
    notice: Mapping[str, Any],
    max_ids: int,
    notes: List[str],
) -> List[Dict[str, Any]]:
    """Expected V-1 differences of a run against native 7.0.1 (see ``classify_v1_differences``).

    The skipped features are recomputed from each area's terrain. If any
    noticed layer cannot be located, or the rule finds no skipped feature in
    it, the engine and this check disagree and nothing is explained.
    """
    layers = [str(x) for x in notice.get("layers") or []]
    per_area: Dict[str, List[Tuple[np.ndarray, float]]] = {}
    reproduced: set = set()
    for area in native_arrays:
        if area not in rust_arrays:
            continue
        terrain = _terrain_for_area(geom_hdf, area)
        if terrain is None:
            continue
        feats: List[Tuple[np.ndarray, float]] = []
        for layer in layers:
            fl = read_ground_line_features(terrain, layer)
            skipped = v1_skipped_features(fl) if fl else []
            if skipped:
                reproduced.add(layer)
                feats += skipped
        if feats:
            per_area[area] = feats
    missing = [x for x in layers if x not in reproduced]
    if missing or not layers:
        notes.append(
            f"Engine notice {V1_NOTICE_ID}: RAS Commander's check of the V-1 rule did not find skipped "
            f"ground-line features in layers {missing or layers}, so no difference is classified as "
            "expected; every difference is reported as a mismatch.")
        return []
    entries: List[Dict[str, Any]] = []
    for area, feats in per_area.items():
        entries += classify_v1_differences(area, native_arrays[area], rust_arrays[area], comparisons,
                                           v1_face_gate(native_arrays[area], feats), notice, max_ids)
    return entries


def validate_rust_equivalence(
    project: Union[str, Path],
    geom: Union[str, int, Path],
    *,
    work_dir: Union[str, Path],
    engine_exe: Union[str, Path, None] = None,
    hecras_version: Optional[str] = None,
    plan_number: Optional[str] = None,
    tolerance: Union[None, float, Mapping[str, float]] = None,
    native_repeats: int = 1,
    include_corrected: bool = False,
    engine_compare: bool = True,
    threads: Optional[int] = None,
    sort: str = "introsort",
    units: Optional[str] = None,
    isolate_inputs: bool = True,
    max_ids: int = 20,
    keep_work: bool = True,
    timeout: Optional[float] = DEFAULT_ENGINE_TIMEOUT,
    require_supported_version: bool = False,
    allow_file_version_mismatch: Optional[bool] = None,
    correct_rotated_ellipse_crossings: bool = False,
    correct_composite_mask: bool = False,
    correct_face_mann_overrides: bool = False,
    allow_unqualified_components: Sequence[str] = (),
    hecras_network_share_mfn_drop: bool = False,
    hecras_workers: Optional[int] = None,
    hecras_processors: Optional[int] = None,
    correct_green_ampt_optional: bool = False,
    correct_node_terrain_mods: bool = False,
) -> RustEquivalenceReport:
    """Implementation of :meth:`GeomPreprocessor.validate_rust_equivalence`."""
    from ..RasMap import RasMap
    from ..RasPrj import RasPrj, _matching_copied_prj_file, init_ras_project
    from .GeomPreprocessor import GeomPreprocessor

    from .._time_budget import validate_time_limit

    # Validate before any staging. Only ``timeout=None`` (the default) means
    # no time limit; zero, negative and non-numeric values are rejected.
    timeout = validate_time_limit(timeout, "timeout")
    _warn_experimental("validate_rust_equivalence()")
    # Native geometry computes and pipe rebuilds share the engine's time
    # budget; None sets no time limit on any of them.
    native_wait = timeout
    strict = resolve_version_policy(require_supported_version, allow_file_version_mismatch, stacklevel=4)
    if native_repeats < 1:
        raise ValueError("native_repeats must be >= 1")
    # Validation always compares the uncorrected engine output with native:
    # no correction (ENGINE_CORRECTIONS) is requested for the compared run.
    # The native side is RAS Commander's 1-worker recompute, the engine's
    # default --hecras-workers, so D-4 is reproduced for it.
    # Qualification only: allow_unqualified_components lets the engine process the
    # 2D tables of a geometry whose other components it would refuse.
    allow = tuple([allow_unqualified_components] if isinstance(allow_unqualified_components, str)
                  else allow_unqualified_components)
    if hecras_processors is None:
        hecras_processors = default_hecras_processors()
    # The compared run reproduces native for the worker and processor counts of
    # RAS Commander's native recompute on this host (1 worker unless given).
    options = _engine_options(sort, units, threads, require_supported_version=strict,
                              allow_unqualified_components=allow, hecras_workers=hecras_workers,
                              hecras_processors=hecras_processors)
    requested = _requested_corrections(rotated_ellipse_crossings=correct_rotated_ellipse_crossings,
                                       composite_mask=correct_composite_mask,
                                       face_mann_overrides=(correct_face_mann_overrides
                                                            and not hecras_network_share_mfn_drop),
                                       green_ampt_optional=correct_green_ampt_optional,
                                       node_terrain_mods=correct_node_terrain_mods)
    # Validated before any copy or native run.
    _engine_options(sort, units, threads, corrections=requested)
    version_notes: List[str] = []
    if hecras_version is None:
        hecras_version = default_hecras_version()
        version_notes.append(f"Native side: HEC-RAS {hecras_version}, the newest checked version installed "
                             f"(checked: {', '.join(CHECKED_HECRAS_VERSIONS)}).")
    elif str(hecras_version) not in CHECKED_HECRAS_VERSIONS:
        msg = (f"Native side: HEC-RAS {hecras_version} is not a checked version "
               f"({', '.join(CHECKED_HECRAS_VERSIONS)}); differences may be version effects.")
        logger.warning(msg)
        version_notes.append(msg)
    engine = resolve_engine(engine_exe)
    src_folder, src_prj = _resolve_project(project)
    from ..RasUtils import RasUtils

    # Keep mapped drive letters: native HEC-RAS runs in these folders.
    work = RasUtils.safe_resolve(Path(work_dir))
    # Containment compares canonical identities: on a mapped drive the source
    # resolves to UNC while ``work`` keeps the drive letter.
    work_id, src_id = Path(os.path.realpath(work)), Path(os.path.realpath(src_folder))
    if work_id == src_id or src_id in work_id.parents:
        raise ValueError("work_dir must be outside the source project folder")
    if work.exists() and any(work.iterdir()):
        raise FileExistsError(f"work_dir exists and is not empty: {work}")
    work.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    timings: Dict[str, float] = {}
    notes: List[str] = list(version_notes)
    t = time.perf_counter()

    def lap(key: str) -> None:
        nonlocal t
        timings[key] = round(time.perf_counter() - t, 2)
        t = time.perf_counter()

    # 1. Stage: one copy of the project; the original is never written.
    staged = work / "staged"
    shutil.copytree(
        src_folder, staged,
        ignore=lambda d, names: set(_COPY_IGNORE(d, names)) | set(RasUtils.ignore_windows_reserved(d, names)),
    )
    sras = init_ras_project(_matching_copied_prj_file(staged, src_prj) or staged, hecras_version, ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    geom_num, geom_text = _resolve_geom(sras, geom)
    if not geom_text.is_file():
        raise FileNotFoundError(f"geometry not found in the project: {geom_text.name}")
    g_hdf = _as_geometry_hdf(geom_text)
    fv = complete = None
    if g_hdf.is_file():
        fv, complete, _ = geometry_preconditions(g_hdf)
    if plan_number is not None:
        _plan_for_geom(sras, geom_num, plan_number)  # an explicit plan must use this geometry
    if _needs_native_conversion(fv, complete, hecras_version, strict):
        plan = _plan_for_geom(sras, geom_num, plan_number)
        if plan is None:
            raise RustPreprocessError(
                f"{geom_text.name}: the geometry HDF needs native {hecras_version} conversion "
                f"(File Version {fv!r}, complete={complete}) and no plan uses this geometry; pass plan_number"
            )
        logger.info("Converting %s with native HEC-RAS %s (plan %s) on the staged copy", geom_text.name, hecras_version, plan)
        res = GeomPreprocessor.run_geometry_preprocessor(plan, ras_object=sras, max_wait=native_wait)
        if not res.success:
            raise RustPreprocessError(f"native conversion of {geom_text.name} failed: {res.error or res.first_error_line}")
        fv, complete, _ = geometry_preconditions(g_hdf)
        if not complete:
            raise RustPreprocessError(
                f"{g_hdf.name} after native conversion: Complete Geometry is not True "
                f"(File Version {fv!r})")
        notes.append(f"The geometry HDF was converted with native HEC-RAS {hecras_version} "
                     f"(geometry-only compute of plan {plan}) before both sides ran.")
    version_warning = check_file_version(
        g_hdf.name, fv, require_supported_version=strict,
        hint='Pass hecras_version="7.0.2" or "7.0.1" so the staged copy is converted with that native version.',
    )
    if version_warning:
        notes.append(version_warning)
    lap("stage")
    staged_hdf = work / f"staged_{g_hdf.name}"
    shutil.copy2(g_hdf, staged_hdf)

    report = RustEquivalenceReport(
        verdict="not equivalent", project_folder=src_folder, geometry=g_hdf.name,
        hecras_version=hecras_version, engine=engine, options=options,
        tolerance=dict(tolerance) if isinstance(tolerance, Mapping) else tolerance,
        work_dir=work, started_utc=started, notes=notes, timings=timings,
        file_version=fv or "", version_warning=version_warning,
    )

    # 2. Rust side, on its own copy, first (it is fast and may refuse).
    rust_proj = work / "rust"
    shutil.copytree(staged, rust_proj)
    rust_hdf = rust_proj / g_hdf.name
    options["rebuild_pipes"] = _has_pipes(rust_hdf)
    if hecras_network_share_mfn_drop:
        notes.append("The main comparison uses local native behavior. A separate engine run "
                     "shows the effect of the network-share D-5 approximation.")
    poisoned = _poison_products(rust_hdf) if isolate_inputs else []
    # The stored 1D products too, when there are cross sections (2D geometry can carry
    # empty 1D placeholder tables): the engine reads only the authored 1D inputs.
    poisoned_1d = (_poison_paths(rust_hdf, _one_d_product_paths(rust_hdf))
                   if isolate_inputs and _has_cross_sections(rust_hdf) else [])
    # Integer connectivity tables and pump cells cannot hold NaN: the stored
    # connectivity (S2) is removed and the pump cells (P1) are seeded with an
    # invalid cell, so the engine provably rebuilds both from the authored inputs.
    stripped = (_strip_paths(rust_hdf, _connectivity_paths(rust_hdf))
                if isolate_inputs and _has_cross_sections(rust_hdf) else [])
    seeded_pumps = _invalidate_pump_cells(rust_hdf) if isolate_inputs and options["rebuild_pipes"] else []
    if stripped:
        notes.append(f"Rust input isolation: stored solver connectivity removed before the engine ran: {stripped}")
    bundle = work / "rust_bundle"
    try:
        rust_report, cmd = run_engine(engine, rust_hdf, out_bundle=bundle, options=options, timeout=timeout)
    except RustPreprocessRefusedError as exc:
        report.verdict, report.refusal = "refused", exc.refusal
        report.refused_components = list(exc.components)
        report.components = list((exc.report or {}).get("components") or [])
        report.refused = (exc.report or {}).get("refused")
        lap("rust")
        report.write(work)
        return report
    report.components = list(rust_report.get("components") or [])
    report.refused = rust_report.get("refused")
    receipt = _write_component_bundle(rust_hdf, bundle, engine, require_supported_version=strict, timeout=timeout,
                                      sort=options["sort"])
    Path(receipt["backup"]).unlink(missing_ok=True)
    report.notices = engine_notices(rust_report) or list(receipt.get("notices") or [])
    log_notices(report.notices, g_hdf.name)
    if engine_corrections(rust_report) or receipt.get("corrections"):
        raise RustPreprocessError("the uncorrected engine run reported corrections; it cannot serve as "
                                  "the native-compatible side of the comparison")
    unwritten = sorted(set(poisoned) - {f"{a}/{d}" for a, v in receipt["areas"].items() for d in v["datasets"]})
    if unwritten:
        notes.append(f"Products the engine did not write (left NaN by isolation): {unwritten}")
    unwritten_1d = sorted(set(poisoned_1d) - set((receipt.get("component_datasets") or {}).get("1d") or ()))
    if unwritten_1d:
        notes.append(f"1D products the engine did not write (left NaN by isolation): {unwritten_1d}")
    stale_pumps = _stale_pump_cells(rust_hdf, seeded_pumps)
    if stale_pumps:
        notes.append(f"Pump cells the engine did not rebuild (left invalid by isolation): {stale_pumps}")
    report.land_cover_regions = dict(receipt.get("land_cover_regions") or {})
    rust_regions = _bundle_regions(bundle, json.loads((bundle / "manifest.json").read_text(encoding="utf-8")))
    report.rust_geometry_hdf = rust_hdf
    report.options = {**options, "command": cmd, "isolate_inputs": isolate_inputs,
                      "hecras_network_share_mfn_drop_requested": hecras_network_share_mfn_drop,
                      "restamp_currency": True,
                      "allow_file_version_mismatch": not strict}
    report.currency = receipt.get("currency", {})
    written_sets = {a: set(v["datasets"]) for a, v in receipt["areas"].items()}
    lap("rust")

    # 3. Native side: RAS Commander only, on its own copy, repeated on request.
    native_proj = work / "native"
    shutil.copytree(staged, native_proj)
    nras = init_ras_project(_matching_copied_prj_file(native_proj, sras.prj_file) or native_proj, hecras_version, ras_object=RasPrj(), load_results_summary=False, hide_intro=True)
    native_live = native_proj / g_hdf.name
    native_hdfs: List[Path] = []
    staged_nan = _nan_masks(staged_hdf) if isolate_inputs else {}
    component_datasets = receipt.get("component_datasets", {})
    connectivity_groups = list(receipt.get("connectivity_groups") or [])
    connectivity_paths = ([f"{GEOM_PREPROCESS}/{g}" for g in connectivity_groups]
                          + ([POLYGON_AREA] if POLYGON_AREA in (component_datasets.get("connectivity") or ()) else []))
    one_d_paths = list(component_datasets.get("1d") or [])
    staged_nan_1d = _nan_masks_paths(staged_hdf, one_d_paths) if isolate_inputs and one_d_paths else {}
    for k in range(1, native_repeats + 1):
        shutil.copy2(staged_hdf, native_live)
        native_poisoned = _poison_products(native_live) if isolate_inputs else []
        native_poisoned_1d = _poison_paths(native_live, one_d_paths) if isolate_inputs and one_d_paths else []
        native_stripped = _strip_paths(native_live, connectivity_paths) if isolate_inputs and connectivity_paths else []
        native_seeded_pumps = (_invalidate_pump_cells(native_live)
                               if isolate_inputs and component_datasets.get("pumps") else [])
        if one_d_paths:
            # The 1D tables come from the geometry preprocessor of a plan compute
            # (RAS Mapper does not compute them); force=True sets Run HTab=-1.
            plan = _plan_for_geom(nras, geom_num, plan_number)
            if plan is None:
                raise RustPreprocessError(f"{geom_text.name}: native 1D validation requires a plan "
                                          "that uses this geometry; pass plan_number")
            native_result = GeomPreprocessor.run_geometry_preprocessor(
                plan, ras_object=nras, force=True, max_wait=native_wait)
            if not native_result.success:
                raise RustPreprocessError(f"native 1D run {k} failed: "
                                          f"{native_result.error or native_result.first_error_line}")
            if native_poisoned_1d:
                stale = _unrecomputed_paths(native_live, native_poisoned_1d, staged_nan_1d)
                if stale:
                    raise RustPreprocessError(
                        f"native run {k}: the geometry preprocessor reported success but left 1D "
                        f"tables unrecomputed in {stale[:5]}; the native side cannot serve as the reference")
            missing = _missing_paths(native_live, native_stripped)
            if missing:
                raise RustPreprocessError(
                    f"native run {k}: the geometry preprocessor reported success but did not "
                    f"rebuild the solver connectivity {missing}; the native side cannot serve as the reference")
        elif geometry_preconditions(native_live)[2]:
            RasMap.recompute_property_tables(nras.prj_file, native_proj / geom_text.name,
                                             hecras_version=hecras_version, ras_object=nras)
        if component_datasets.get("pipes"):
            from ..RasProcess import RasProcess
            import h5py

            # Match the pipe qualification protocol and force native to replace the mesh.
            networks = {path.split("/")[2] for path in component_datasets["pipes"]
                        if path.startswith("Geometry/Pipe Networks/")}
            _native_pipe_rebuild(native_live, networks, k, nras, hecras_version,
                                 timeout=native_wait)
            native_stale_pumps = _stale_pump_cells(native_live, native_seeded_pumps)
            if native_stale_pumps:
                raise RustPreprocessError(
                    f"native run {k}: RAS Mapper reported success but kept the stored pump cells "
                    f"{native_stale_pumps}; the native side cannot serve as the reference")
        if native_poisoned:
            stale = _unrecomputed(native_live, native_poisoned, staged_nan)
            if stale:
                raise RustPreprocessError(
                    f"native run {k}: RASMapper reported success but left stored values "
                    f"unrecomputed in {stale}; the native side cannot serve as the reference")
        out = work / f"native_{k}_{g_hdf.name}"
        shutil.copy2(native_live, out)
        native_hdfs.append(out)
        lap(f"native_{k}")
    report.native_geometry_hdfs = native_hdfs
    report.native_runs = native_repeats
    if native_repeats > 1:
        shutil.copy2(native_hdfs[0], native_live)  # engine runs below resolve layers here

    # 4. Compare (native run 1 is the reference; later runs reveal native nondeterminism).
    import h5py

    comparisons, attr_diffs = compare_geometry_hdfs(native_hdfs[0], rust_hdf, tolerance=tolerance, max_ids=max_ids)
    report.attribute_differences = attr_diffs
    areas = sorted({c.area for c in comparisons})
    with h5py.File(native_hdfs[0], "r") as fn, h5py.File(rust_hdf, "r") as fr:
        native_arrays = {a: _read_area(fn, a) for a in areas if f"{AREAS}/{a}" in fn}
        rust_arrays = {a: _read_area(fr, a) for a in areas if f"{AREAS}/{a}" in fr}
        area_meta = {
            a: {
                "composite_lc": _flag(fn[f"{AREAS}/{a}"].attrs, "Composite LC"),
                "mfn": _flag(fn[f"{AREAS}/{a}"].attrs, "Multiple Face Mann n"),
                "long_faces": set(_long_faces(native_arrays[a]).tolist()),
            }
            for a in native_arrays
        }
    other_runs: List[Dict[str, Dict[str, np.ndarray]]] = []
    for k, other in enumerate(native_hdfs[1:], start=2):
        nd, _ = compare_geometry_hdfs(native_hdfs[0], other, max_ids=max_ids)
        for c in nd:
            if not c.bitwise:
                report.native_nondeterminism.append({
                    "run": k, "area": c.area, "dataset": c.dataset, "id_kind": c.id_kind,
                    "n_ids_different": c.n_ids_different, "ids_different": c.ids_different})
        with h5py.File(other, "r") as f:
            other_runs.append({a: _read_area(f, a) for a in areas if f"{AREAS}/{a}" in f})

    nondet = {(d["area"], d["dataset"]) for d in report.native_nondeterminism}
    for c in comparisons:
        meta = area_meta.get(c.area, {})
        if (c.area, c.dataset) in nondet:
            c.labels.append("native runs disagree (N-1/N-2)")
            report.labels.setdefault("N-1", KNOWN_NATIVE_BEHAVIOURS["N-1"])
            report.labels.setdefault("N-2", KNOWN_NATIVE_BEHAVIOURS["N-2"])
            if not c.passed and c.area in rust_arrays:
                for k, run in enumerate(other_runs, start=2):
                    if c.area not in run:
                        continue
                    alt = compare_area_arrays(c.area, run[c.area], rust_arrays[c.area],
                                              tolerance=tolerance, datasets=[c.dataset], max_ids=max_ids)[0]
                    if alt.passed:
                        c.status, c.passed = "matches_other_native_run", True
                        c.labels.append(f"equals native run {k}")
                        break
        if c.category == "product" and meta.get("composite_lc") and (
                c.dataset == "Cells Center Manning's n" or "/" in c.dataset):
            c.labels.append("D-4 (Composite LC)")
            report.labels.setdefault("D-4", KNOWN_NATIVE_BEHAVIOURS["D-4"])
        if c.category == "product" and meta.get("mfn") and c.dataset.startswith("Faces Area Elevation"):
            c.labels.append("D-5 (Multiple Face Mann n)")
            report.labels.setdefault("D-5", KNOWN_NATIVE_BEHAVIOURS["D-5"])
        if c.id_kind == "face" and c.ids_different and meta.get("long_faces") and (
                set(c.ids_different) & meta["long_faces"]):
            c.labels.append("L-1 long faces among differences")
            report.labels.setdefault("L-1", KNOWN_NATIVE_BEHAVIOURS["L-1"])
    # Defects HEC-RAS fixed and the engine follows the fix of: expected
    # differences against an oracle of the defective version only.
    v1 = next((n for n in report.notices if n.get("id") == V1_NOTICE_ID), None)
    if v1 is not None:
        report.labels.setdefault("V-1", KNOWN_NATIVE_BEHAVIOURS["V-1"])
        if _is_hecras_701(hecras_version):
            saved = [(c, c.status, c.passed, list(c.labels)) for c in comparisons]
            try:
                report.expected_differences = _classify_v1_run(
                    native_live, native_arrays, rust_arrays, comparisons, v1, max_ids, notes)
            except Exception as exc:  # the classification may only ever explain less
                for c, status, passed, labels in saved:
                    c.status, c.passed, c.labels = status, passed, labels
                logger.warning("V-1 classification failed; reporting every difference: %s", exc)
                notes.append(f"V-1 classification failed ({exc}); every difference is reported as a mismatch.")
                report.expected_differences = []
            n_ok = sum(1 for e in report.expected_differences if e["all_explained"])
            notes.append(f"Engine notice {V1_NOTICE_ID} against native HEC-RAS 7.0.1: {n_ok} dataset(s) "
                         f"differ only where defect V-1 acts ({V1_REASON}; {V1_URL}).")
        else:
            notes.append(f"Engine notice {V1_NOTICE_ID}: native HEC-RAS {hecras_version} is not 7.0.1, so "
                         "defect V-1 explains no difference here (7.0.2 includes the fix).")
    d4 = next((n for n in report.notices if n.get("id") == D4_NOTICE_ID), None)
    if d4 is not None:
        report.labels.setdefault("D-4", KNOWN_NATIVE_BEHAVIOURS["D-4"])
        notes.append(
            f"Engine notice {D4_NOTICE_ID} ({affected_scope(d4)}): the compared engine output copies "
            f"defect D-4 for {d4.get('hecras_workers', 1)} RAS Mapper worker thread(s) on "
            f"{options.get('hecras_processors')} logical processors; the native side is RAS Commander's "
            "recompute on this host, which uses 1 worker.")
    for a, meta in area_meta.items():
        if meta["long_faces"]:
            notes.append(f"{a}: {len(meta['long_faces'])} faces have more than {LONG_FACE_POINTS} profile "
                         f"points (L-1); native output on them is not reproducible.")
    report.stage2_coverage = _stage2_coverage(comparisons, written_sets)
    restored_carried = _restore_carried(rust_hdf, staged_hdf, report.stage2_coverage)
    if restored_carried:
        notes.append("Carried Stage 2 datasets restored to their staged values in the kept Rust HDF "
                     f"(isolation had set them to NaN; not compared): {restored_carried}")
    for k, native in enumerate(native_hdfs, start=1):
        reference = rust_hdf if k == 1 else native_hdfs[0]
        with h5py.File(native, "r") as fn, h5py.File(reference, "r") as fr:
            for component, paths in component_datasets.items():
                for path in sorted(paths):
                    a, b = fn.get(path), fr.get(path)
                    if a is None or b is None or a.dtype != b.dtype:
                        status = "missing_native" if a is None else "missing_rust" if b is None else "different"
                        comparison = RustDatasetComparison(
                            area=component, dataset=path, category="product", status=status, passed=False,
                            dtype=str(b.dtype) if b is not None else "",
                            shape_native=tuple(a.shape) if a is not None else (),
                            shape_rust=tuple(b.shape) if b is not None else ())
                        if a is not None and b is not None:
                            comparison.labels.append(f"dtype differs (native {a.dtype}, Rust {b.dtype})")
                    else:
                        limit = _tolerance_for(tolerance, path) if a.dtype.kind == "f" else None
                        comparison = _compare_plain(component, path, "product", a[()], b[()], limit, {}, max_ids)
                    if k == 1:
                        comparisons.append(comparison)
                    elif not comparison.bitwise:
                        report.native_nondeterminism.append({
                            "run": k, "area": component, "dataset": path, "id_kind": comparison.id_kind,
                            "n_ids_different": comparison.n_ids_different,
                            "ids_different": comparison.ids_different})
    # Connectivity group attributes (int32 scalars the 1D writer writes, S2).
    if connectivity_groups:
        comparisons += _compare_group_attributes(native_hdfs[0], rust_hdf, connectivity_groups)
    # User Manning's n regions: the engine's tables against native run 1 (informational).
    if rust_regions:
        report.land_cover_regions = {
            path: {**record, "against": "native run 1"}
            for path, record in compare_regions(rust_regions, native_hdfs[0]).items()}
        if any(r["status"] == "same_set" for r in report.land_cover_regions.values()):
            report.labels.setdefault("R2-1", KNOWN_NATIVE_BEHAVIOURS["R2-1"])
    report.comparisons = comparisons
    lap("compare")

    # Optional: corrected-mode departure from native (informational only).
    corrected_bundle = None
    if include_corrected:
        corrected_bundle = work / "rust_bundle_corrected"
        # The engine's former --mode corrected: both Stage 2 corrections and,
        # unless units is given, the root Units System.
        run_engine(engine, rust_hdf, out_bundle=corrected_bundle, timeout=timeout,
                   options=_engine_options(sort, "root" if units is None else units, threads,
                                           corrections=STAGE2_CORRECTIONS,
                                           allow_unqualified_components=allow))
        _, arrays = load_bundle(corrected_bundle)
        for area in sorted({a for a, _ in arrays}):
            cor = {d: v for (a, d), v in arrays.items() if a == area}
            nat = native_arrays.get(area, {})
            # Topology the bundle does not carry comes from the native side.
            report.corrected_departure += compare_area_arrays(
                area, nat, {**{k: v for k, v in nat.items() if k not in cor}, **cor},
                datasets=sorted(cor), max_ids=max_ids)
        for c in report.corrected_departure:
            c.labels.append("corrected mode (informational)")
        triggers = [a for a, m in area_meta.items() if m["composite_lc"]]
        if triggers:
            report.labels.setdefault("D-4", KNOWN_NATIVE_BEHAVIOURS["D-4"])
        else:
            notes.append("Composite LC is off in every area, so defect D-4 does not apply here; "
                         "the corrected run can still differ through the units constant.")
        lap("rust_corrected")

    # Optional: what the opt-in corrections change (informational; never compared to native).
    correction_bundle = None
    if requested or hecras_network_share_mfn_drop:
        correction_bundle = work / "rust_bundle_opt_in_corrected"
        c_report, _ = run_engine(
            engine, rust_hdf, out_bundle=correction_bundle, timeout=timeout,
            options=_engine_options(sort, units, threads, require_supported_version=strict,
                                    corrections=requested, allow_unqualified_components=allow,
                                    hecras_workers=hecras_workers, hecras_processors=hecras_processors,
                                    hecras_network_share_mfn_drop=hecras_network_share_mfn_drop,
                                    rebuild_pipes=options.get("rebuild_pipes", False)))
        c_manifest, c_arrays = load_bundle(correction_bundle)
        report.corrections_requested = list(requested)
        if hecras_network_share_mfn_drop:
            report.corrections_requested.append("network-share-mfn-drop")
            report.labels.setdefault("D-5", KNOWN_NATIVE_BEHAVIOURS["D-5"])
        report.corrections = engine_corrections(c_report, c_manifest)
        report.correction_effect = _correction_effect(rust_arrays, c_arrays, max_ids)
        for name in requested:
            defect = CORRECTION_DEFECTS[name]
            report.labels.setdefault(defect, KNOWN_NATIVE_BEHAVIOURS[defect])
        changed = [c for c in report.correction_effect if not c.bitwise]
        flags = ", ".join(f"{ENGINE_CORRECTIONS[n]} (defect {CORRECTION_DEFECTS[n]})" for n in requested)
        applied = {c.get("id") for c in report.corrections}
        unchanged = [ENGINE_CORRECTIONS[n] for n in requested if CORRECTION_IDS[n] not in applied]
        if hecras_network_share_mfn_drop:
            flags = ", ".join(filter(None, (flags, f"{D5_SHARE_DROP_FLAG} (D-5, network-share approximation)")))
            if D5_SHARE_DROP_ID not in applied:
                unchanged.append(D5_SHARE_DROP_FLAG)
        if D5_CORRECTION in requested:
            notes.append(f"{ENGINE_CORRECTIONS[D5_CORRECTION]} is a no-op in current engines: they apply the "
                         f"Multiple Face Mann n base overrides by default, as local-disk HEC-RAS does. Use "
                         f"hecras_network_share_mfn_drop=True for the network-share approximation.")
        notes.append(
            f"Opt-in correction(s) {flags} were run separately, together; "
            + (f"they changed {len(changed)} dataset(s) of the uncorrected output (see the correction "
               "effect section). The verdict compares the uncorrected output only."
               if changed else "they changed nothing on this geometry.")
            + (f" The engine recorded no change for {', '.join(unchanged)}." if unchanged and changed else ""))
        lap("rust_opt_in_corrected")

    # Optional: the engine's own --compare against native run 1.
    if engine_compare:
        try:
            ec, _ = run_engine(engine, native_live, out_bundle=None, options=options, compare=True, timeout=timeout)
            report.engine_compare = {a["area"]: a.get("parity") for a in ec.get("areas", [])}
        except RustPreprocessError as exc:
            notes.append(f"engine --compare against native run 1 failed: {exc}")
        lap("engine_compare")

    report.verdict = "equivalent" if comparisons and all(c.passed for c in comparisons) else "not equivalent"
    if stale_pumps:
        report.verdict = "not equivalent"
    if not keep_work:
        kept = work / f"rust_{g_hdf.name}"
        shutil.copy2(rust_hdf, kept)
        report.rust_geometry_hdf = kept
        for folder in (staged, rust_proj, native_proj, bundle, corrected_bundle, correction_bundle):
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
        notes.append("Project copies were removed (keep_work=False); the geometry HDFs were kept.")
    report.write(work)
    logger.info("Rust preprocessing equivalence for %s: %s", g_hdf.name, report.verdict)
    return report


def _native_pipe_rebuild(native_live: Path, networks: Sequence[str], run: int, nras,
                         hecras_version: Optional[str], *,
                         timeout: Optional[float] = None) -> None:
    """Force native HEC-RAS to rebuild the pipe networks of ``native_live``.

    The networks' ``Version`` is set back to ``1.0.18`` so native replaces the
    mesh. A run that reports failure is never used as the reference, even if
    it already wrote ``1.0.19`` and the compared arrays. ``timeout`` is the
    caller's explicit qualification limit; ``None`` sets no time limit.
    """
    import h5py

    from ..RasProcess import RasProcess

    with h5py.File(native_live, "r+") as f:
        for name in networks:
            f[f"Geometry/Pipe Networks/{name}"].attrs["Version"] = np.bytes_("1.0.18")
    outcome = RasProcess.compute_geometry(native_live, ras_object=nras, ras_version=hecras_version,
                                          timeout=timeout)
    # compute_geometry() returns a dict whose ``success`` key is the verdict.
    if not isinstance(outcome, Mapping) or outcome.get("success") is not True:
        if not isinstance(outcome, Mapping):
            diagnostic = f"unexpected result {type(outcome).__name__}"
        else:
            diagnostic = (outcome.get("error") or outcome.get("stderr") or outcome.get("stdout")
                          or f"return code {outcome.get('return_code')}")
        raise RustPreprocessError(
            f"native run {run}: RasProcess.compute_geometry reported failure while rebuilding the pipe "
            f"networks ({str(diagnostic).strip()[-_STDERR_TAIL:]}); the native side cannot serve as the reference")
    with h5py.File(native_live, "r") as f:
        for name in networks:
            version = f[f"Geometry/Pipe Networks/{name}"].attrs["Version"]
            if _decode(version) != "1.0.19":
                raise RustPreprocessError(f"native run {run} did not rebuild pipe network {name!r}")


def _missing_paths(geometry_hdf: Path, paths: Sequence[str]) -> List[str]:
    """Paths not present in the file (a side that should have rebuilt them did not)."""
    if not paths:
        return []
    import h5py

    with h5py.File(geometry_hdf, "r") as f:
        return [p for p in paths if p not in f]


def _compare_group_attributes(native_hdf: Path, rust_hdf: Path, groups: Sequence[str]) -> List[RustDatasetComparison]:
    """Compare the attributes of each connectivity group (``Geometry/GeomPreprocess/<group>``)."""
    import h5py

    out: List[RustDatasetComparison] = []
    with h5py.File(native_hdf, "r") as fn, h5py.File(rust_hdf, "r") as fr:
        for group in groups:
            path = f"{GEOM_PREPROCESS}/{group}"
            a = {k: np.asarray(v) for k, v in fn[path].attrs.items()} if path in fn else None
            b = {k: np.asarray(v) for k, v in fr[path].attrs.items()} if path in fr else None
            differing = sorted(x for x in (a or {}).keys() | (b or {}).keys()
                               if a is None or b is None or x not in a or x not in b
                               or a[x].dtype != b[x].dtype or a[x].tobytes() != b[x].tobytes())
            status = ("missing_native" if a is None else "missing_rust" if b is None
                      else "different" if differing else "bitwise")
            c = RustDatasetComparison(area="connectivity", dataset=f"{path} (attributes)", category="product",
                                      status=status, passed=status == "bitwise", values=len(b or {}),
                                      n_different=len(differing) if a is not None and b is not None else 0)
            if differing and a is not None and b is not None:
                c.labels.append("differing attributes: " + ", ".join(differing))
            out.append(c)
    return out


def _correction_effect(
    rust_arrays: Mapping[str, Mapping[str, np.ndarray]],
    corrected: Mapping[Tuple[str, str], np.ndarray],
    max_ids: int,
) -> List[RustDatasetComparison]:
    """Compare a corrected engine bundle with the uncorrected Rust output, per dataset."""
    out: List[RustDatasetComparison] = []
    for area in sorted({a for a, _ in corrected}):
        cor = {d: v for (a, d), v in corrected.items() if a == area}
        base = rust_arrays.get(area, {})
        # Topology the bundle does not carry comes from the uncorrected side.
        rows = compare_area_arrays(area, base, {**{k: v for k, v in base.items() if k not in cor}, **cor},
                                   datasets=sorted(cor), max_ids=max_ids)
        for c in rows:
            c.labels.append("correction effect vs uncorrected (informational)")
        out += rows
    return out


def _stage2_coverage(
    comparisons: Sequence[RustDatasetComparison], written: Mapping[str, set]
) -> Dict[str, Dict[str, Any]]:
    """Per area: Stage 2 infiltration/impervious datasets present, compared and not compared.

    A family dataset that the engine bundle did not write is not an engine
    product: on the Rust side it holds the staged input, or NaN when inputs
    are isolated, so neither equality nor difference says anything about the
    engine. It is recategorized ``carried``, labeled, given the status
    ``not_compared`` and kept in the table as coverage evidence; it does not
    affect the verdict.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for c in comparisons:
        fam = c.dataset.split("/", 1)[0]
        if "/" not in c.dataset or fam not in STAGE2_FAMILIES:
            continue
        cov = out.setdefault(c.area, {"present": [], "compared": [], "not_compared": [],
                                      "engine_compare": "not covered (Stage 2 only through Cells Center Manning's n; "
                                                        "workstream P in progress)"})
        cov["present"].append(c.dataset)
        if c.dataset in written.get(c.area, set()):
            cov["compared"].append(c.dataset)
        else:
            cov["not_compared"].append(c.dataset)
            c.category = "carried"
            c.status, c.passed = "not_compared", True
            c.labels.append("not computed by the engine; carried from the input (not compared)")
    return out


def _restore_carried(rust_hdf: Path, staged_hdf: Path, coverage: Mapping[str, Mapping[str, Any]]) -> List[str]:
    """Put the staged values back into carried (not engine-written) datasets.

    Isolation sets every stored float product to NaN before the engine runs.
    A Stage 2 family dataset the engine does not write is only coverage
    evidence, so the kept Rust HDF gets its original values back. Only
    datasets listed as ``not_compared`` are touched; compared products,
    including failed ones, are left as the engine wrote them.
    """
    import h5py

    restored: List[str] = []
    with h5py.File(staged_hdf, "r") as src, h5py.File(rust_hdf, "r+") as dst:
        for area, cov in coverage.items():
            for dataset in cov.get("not_compared") or ():
                path = f"{AREAS}/{area}/{dataset}"
                if path in src and path in dst and src[path].shape == dst[path].shape \
                        and src[path].dtype == dst[path].dtype:
                    dst[path][...] = src[path][()]
                    restored.append(f"{area}/{dataset}")
    return restored


def _flag(attrs, name: str) -> bool:
    if name not in attrs:
        return False
    v = np.asarray(attrs[name]).ravel()
    return bool(v.size and int(v[0]))
