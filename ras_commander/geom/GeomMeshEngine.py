"""2D mesh generation with a selectable engine: native HEC-RAS (default) or experimental fast-mesh.

``GeomMeshEngine.build_mesh`` writes a meshed copy of a HEC-RAS project and
never changes the source project:

- ``engine="native"`` (default): HEC-RAS builds the mesh. The project is copied,
  optional seed generation runs through ``GeomMesh.generate_all``, and HEC-RAS
  geometry preprocessing (``GeomPreprocessor.run_geometry_preprocessor``)
  compiles the mesh into the copy's geometry HDF.
- ``engine="fast-mesh"``: explicit opt-in to the **experimental** Rust engine
  ``ras-commander-fast-mesh``. It is an independent reimplementation; it is not
  HEC software and is not endorsed by HEC. It writes the mesh and locks the
  area so HEC-RAS keeps it.
- ``engine="auto"``: fast-mesh only when the project holds a valid approval for
  this geometry and these settings (see :class:`ras_commander.RasEngineQualification`),
  otherwise native.

Before relying on fast-mesh for a project, run
``RasEngineQualification.validate_mesh`` on it, and approve the result only when
it shows full equivalence. If validation finds a gap, file an issue at
https://github.com/gpt-cmdr/ras-commander-fast-mesh or prepare a pull request with the
written gap report. Keep private project data out of public reports.
"""

from __future__ import annotations

import shutil
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from ..Decorators import log_call
from ..LoggingConfig import get_logger
from . import _fast_mesh_engine as _engine
from ._fast_mesh_engine import FastMeshEngineError, FastMeshNotFoundError

logger = get_logger(__name__)

ENGINES = ("native", "fast-mesh", "auto")
NATIVE_METHOD = "GeomPreprocessor.run_geometry_preprocessor"
DEFAULT_REFERENCE_VERSION = "7.0.1"


class ExperimentalEngineWarning(UserWarning):
    """An experimental, non-HEC engine produced or will produce a result."""


@dataclass
class MeshBuildResult:
    """Outcome of :meth:`GeomMeshEngine.build_mesh`.

    Attributes:
        engine: Engine that ran: ``"native"`` or ``"fast-mesh"``.
        requested_engine: The ``engine`` argument as given.
        resolution_reason: Why that engine ran (for ``auto``, the approval status).
        engine_version: fast-mesh version, or the HEC-RAS version label for native.
        project_folder: The written project copy.
        geometry_file: The meshed ``.g##`` text in the copy.
        geometry_hdf: The meshed ``.g##.hdf`` in the copy.
        profile: fast-mesh profile (``None`` for native).
        seeds: ``"stored"`` or ``"generated"``.
        repair: Whether seed and perimeter repair was requested.
        manifest: fast-mesh run manifest (``fast-mesh-run-manifest/v1``), unchanged; ``None`` for native.
        preprocess: Native ``GeometryPreprocessResult`` (``None`` for fast-mesh).
        engine_details: Engine identity (version, commit, executable digest) without paths.
    """

    engine: str
    requested_engine: str
    resolution_reason: str
    engine_version: Optional[str]
    project_folder: Path
    geometry_file: Path
    geometry_hdf: Path
    profile: Optional[str]
    seeds: str
    repair: bool
    manifest: Optional[Dict[str, Any]] = None
    preprocess: Any = None
    engine_details: Dict[str, Any] = field(default_factory=dict)


def _geometry_suffix(geometry: Union[str, int, Path]) -> str:
    """Return ``gNN`` for a geometry number, ``gNN`` string or ``.gNN`` path."""
    if isinstance(geometry, Path) or (isinstance(geometry, str) and ("." in geometry or "/" in geometry or "\\" in geometry)):
        suffix = Path(str(geometry)).suffix.lstrip(".").lower()
        if len(suffix) == 3 and suffix[0] == "g" and suffix[1:].isdigit():
            return suffix
        raise ValueError(f"not a .g## geometry file: {geometry}")
    text = str(geometry).strip().lower().lstrip("g")
    if not text.isdigit() or not 1 <= int(text) <= 99:
        raise ValueError(f"geometry must be a number 1-99, 'gNN' or a .g## path, got {geometry!r}")
    return f"g{int(text):02d}"


def resolve_project_files(project=None, geometry: Union[str, int, Path] = None,
                          ras_object=None) -> Dict[str, Path]:
    """Locate the source project folder, ``.prj``, geometry text and geometry HDF.

    ``project`` may be a ``RasPrj``, a project folder, or a ``.prj`` path. When
    it is ``None``, ``ras_object`` (or the global ``ras``) is used. Nothing is
    initialized or modified.
    """
    if geometry is None:
        raise ValueError("geometry is required")
    prj_file: Optional[Path] = None
    if project is None:
        if ras_object is None:
            from ..RasPrj import ras as ras_object  # global project
        ras_object.check_initialized()
        folder = Path(ras_object.project_folder)
        prj_file = Path(ras_object.prj_file)
    elif hasattr(project, "project_folder") and hasattr(project, "prj_file"):
        project.check_initialized()
        folder = Path(project.project_folder)
        prj_file = Path(project.prj_file)
    else:
        path = Path(project)
        if path.is_file() and path.suffix.lower() == ".prj":
            folder, prj_file = path.parent, path
        elif path.is_dir():
            folder = path
        else:
            raise FileNotFoundError(f"project folder or .prj not found: {path}")
    folder = folder.resolve()
    if prj_file is None:
        candidates = sorted(p for p in folder.glob("*.prj") if p.is_file())
        suffix = _geometry_suffix(geometry)
        owners = [p for p in candidates if (folder / f"{p.stem}.{suffix}").is_file()]
        if len(owners) != 1:
            raise ValueError(
                f"cannot pick one project file for {suffix} in {folder}: "
                f"{[p.name for p in owners or candidates]}; pass the .prj path")
        prj_file = owners[0]
    geometry_path = Path(str(geometry))
    if geometry_path.suffix and geometry_path.is_file():
        geometry_file = geometry_path.resolve()
    else:
        geometry_file = folder / f"{prj_file.stem}.{_geometry_suffix(geometry)}"
    if not geometry_file.is_file():
        raise FileNotFoundError(f"geometry file not found: {geometry_file}")
    if geometry_file.parent.resolve() != folder:
        raise ValueError(f"geometry {geometry_file} is not in project folder {folder}")
    return {
        "project_folder": folder,
        "project_file": prj_file.resolve(),
        "geometry_file": geometry_file,
        "geometry_hdf": geometry_file.with_name(geometry_file.name + ".hdf"),
    }


def _new_destination(dest_folder: Union[str, Path], source_folder: Path) -> Path:
    dest = Path(dest_folder).absolute()
    if dest.exists():
        raise FileExistsError(f"dest_folder must be a new folder: {dest}")
    source = source_folder.resolve()
    try:
        dest.resolve().relative_to(source)
    except ValueError:
        pass
    else:
        raise ValueError(f"dest_folder must not be inside the source project: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def _copy_project(source: Path, dest: Path) -> None:
    """Copy a project tree and prove the copy matches the source."""
    from ..RasQualification import RasQualification
    from ..RasUtils import RasUtils

    before = RasQualification.project_tree_fingerprint(source)

    def ignore(directory: str, names: List[str]) -> List[str]:
        ignored = set(RasUtils.ignore_windows_reserved(directory, names))
        ignored.update(n for n in names if n == RasQualification.PROJECT_LOCK_NAME)
        return sorted(ignored)

    shutil.copytree(source, dest, ignore=ignore)
    if RasQualification.project_tree_fingerprint(dest) != before:
        raise RuntimeError(f"project copy does not match its source: {dest}")


def warn_experimental(context: str) -> None:
    """Emit the standard experimental-engine warning and log line."""
    message = (
        f"{context}: fast-mesh is an EXPERIMENTAL mesh engine, independent of HEC and not "
        "official HEC software. HEC-RAS (engine='native') remains the default. Run "
        "RasEngineQualification.validate_mesh on your project before relying on it, and file "
        f"an issue or PR for any gap ({_engine.REPOSITORY_URL}); keep private project data out."
    )
    warnings.warn(message, ExperimentalEngineWarning, stacklevel=3)
    logger.warning(message)


class GeomMeshEngine:
    """Engine-selectable 2D mesh generation (native HEC-RAS default; fast-mesh experimental).

    All methods are static; do not instantiate this class.
    """

    ENGINES = ENGINES
    PROFILES = _engine.PROFILES
    SEED_SOURCES = _engine.SEED_SOURCES

    @staticmethod
    @log_call
    def is_fast_mesh_available(engine_path: Optional[Union[str, Path]] = None) -> bool:
        """Return True when the fast-mesh executable can be located (it is not run).

        Args:
            engine_path: Explicit executable path. Otherwise
                ``RAS_COMMANDER_FAST_MESH_EXE``, the installed
                ``ras-commander-fast-mesh`` wheel, then ``PATH`` are searched.

        Returns:
            bool: Whether the executable resolves.
        """
        return _engine.is_available(engine_path)

    @staticmethod
    @log_call
    def get_engine_info(engine_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        """Describe the installed experimental fast-mesh engine.

        Args:
            engine_path: Explicit executable path (see :meth:`is_fast_mesh_available`).

        Returns:
            dict: ``engine``, ``version``, ``git_commit``, ``hdf5_feature``,
            ``executable``, ``executable_sha256`` and the engine's
            ``capabilities`` JSON (schema ``fast-mesh-capabilities/v1``).

        Raises:
            FastMeshNotFoundError: The executable is not installed.
            FastMeshEngineError: The engine is incompatible with this adapter.
        """
        info = _engine.engine_info(engine_path)
        logger.debug("fast-mesh executable: %s", info["executable"])
        return info

    @staticmethod
    @log_call
    def resolve_mesh_engine(
        geometry: Union[str, int, Path],
        engine: str = "auto",
        profile: str = "hec701-exact",
        repair: bool = False,
        seeds: str = "stored",
        project: Optional[Union[str, Path, Any]] = None,
        engine_path: Optional[Union[str, Path]] = None,
        ras_object: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Decide which mesh engine ``build_mesh`` would run, without running it.

        ``native`` and ``fast-mesh`` resolve to themselves. ``auto`` resolves to
        fast-mesh only when :meth:`RasEngineQualification.status` reports a valid
        approval for this project, geometry, profile, repair and seeds settings;
        otherwise to native.

        Args:
            geometry: Geometry number, ``"gNN"``, or ``.g##`` path.
            engine: ``"native"``, ``"fast-mesh"`` or ``"auto"``.
            profile: fast-mesh profile (``"hec701-exact"`` or ``"ras2025-exact"``).
            repair: Seed and perimeter repair flag.
            seeds: ``"stored"`` or ``"generated"``.
            project: ``RasPrj``, project folder or ``.prj`` path (default: ``ras_object``).
            engine_path: Explicit fast-mesh executable.
            ras_object: Optional ``RasPrj``.

        Returns:
            dict: ``engine`` (``"native"`` or ``"fast-mesh"``) and ``reason``.
        """
        if engine not in ENGINES:
            raise ValueError(f"engine must be one of {ENGINES}, got {engine!r}")
        if engine == "native":
            return {"engine": "native", "reason": "requested"}
        if engine == "fast-mesh":
            return {"engine": "fast-mesh", "reason": "requested (explicit experimental opt-in)"}
        if profile not in _engine.QUALIFIABLE_PROFILES:
            return {"engine": "native",
                    "reason": f"auto never selects profile {profile!r}; it has no qualification path"}
        from ..RasEngineQualification import RasEngineQualification

        files = resolve_project_files(project, geometry, ras_object)
        decision = RasEngineQualification.resolve_engine(
            files["project_file"], family="mesh", scope=_geometry_suffix(files["geometry_file"]),
            config={"profile": profile, "repair": bool(repair), "seeds": seeds},
            engine_path=engine_path,
        )
        if decision["engine"] not in ("native", "fast-mesh"):
            return {"engine": "native",
                    "reason": f"approved engine {decision['engine']!r} has no GeomMeshEngine build path"}
        return decision

    @staticmethod
    @log_call
    def build_mesh(
        geometry: Union[str, int, Path],
        dest_folder: Union[str, Path],
        engine: str = "native",
        profile: str = "hec701-exact",
        repair: bool = False,
        seeds: str = "stored",
        plan: Optional[Union[str, int]] = None,
        hecras_version: Optional[str] = None,
        engine_path: Optional[Union[str, Path]] = None,
        areas: Optional[Sequence[str]] = None,
        timeout: float = 3600,
        project: Optional[Union[str, Path, Any]] = None,
        ras_object: Optional[Any] = None,
    ) -> MeshBuildResult:
        """Write a meshed copy of a project with the selected engine.

        The native HEC-RAS engine is the default. ``engine="fast-mesh"`` is an
        explicit opt-in to the experimental Rust engine (not HEC software).
        ``engine="auto"`` uses fast-mesh only when the project holds a valid
        approval from :meth:`RasEngineQualification.approve`; any change to the
        approved inputs or engine version reverts it to native. Run
        :meth:`RasEngineQualification.validate_mesh` on your project before
        relying on fast-mesh, and file an issue or PR for any gap it finds.

        The source project is never modified: both engines write into
        ``dest_folder``, which must be new and outside the source.

        Args:
            geometry: Geometry number (``"02"``, ``2``), ``"g02"``, or ``.g##`` path.
            dest_folder: New folder for the meshed project copy.
            engine: ``"native"`` (default), ``"fast-mesh"`` or ``"auto"``.
            profile: fast-mesh profile: ``"hec701-exact"`` (HEC-RAS 7.0.1 mesher)
                or ``"ras2025-exact"`` (RAS2025 mesher; explicit fast-mesh only).
            repair: fast-mesh ``--repair``; for native with generated seeds, the
                ``GeomMesh.generate_all`` repair loop (``max_iterations=8``), else one attempt.
            seeds: ``"stored"`` (the seeds in the geometry text) or ``"generated"``
                (RAS Mapper 7.0.1 seed rules; native uses ``GeomMesh.generate_all``).
            plan: Native only: plan used for geometry preprocessing. Default: the
                first plan in ``plan_df`` that uses the geometry.
            hecras_version: Native only: HEC-RAS version or ``Ras.exe`` path.
                Default: the initialized project's executable, else ``"7.0.1"``.
            engine_path: Explicit fast-mesh executable.
            areas: fast-mesh only: 2D area names to mesh (default all).
            timeout: Seconds allowed for the engine run.
            project: ``RasPrj``, project folder or ``.prj`` (default: ``ras_object``).
            ras_object: Optional ``RasPrj`` for the source project.

        Returns:
            MeshBuildResult: Engine used, reason, version and output paths.

        Raises:
            FastMeshNotFoundError: fast-mesh requested but not installed.
            FastMeshEngineError: fast-mesh failed or refused the input.
            RuntimeError: Native preprocessing failed.
        """
        if engine not in ENGINES:
            raise ValueError(f"engine must be one of {ENGINES}, got {engine!r}")
        if seeds not in _engine.SEED_SOURCES:
            raise ValueError(f"seeds must be one of {_engine.SEED_SOURCES}, got {seeds!r}")
        files = resolve_project_files(project, geometry, ras_object)
        decision = GeomMeshEngine.resolve_mesh_engine(
            files["geometry_file"], engine=engine, profile=profile, repair=repair, seeds=seeds,
            project=files["project_file"], engine_path=engine_path)
        dest = _new_destination(dest_folder, files["project_folder"])
        logger.info("Mesh engine for %s: %s (%s)", files["geometry_file"].name,
                    decision["engine"], decision["reason"])
        if decision["engine"] == "fast-mesh":
            return _build_fast_mesh(files, dest, profile=profile, repair=repair, seeds=seeds,
                                    engine_path=engine_path, areas=areas, timeout=timeout,
                                    requested=engine, reason=decision["reason"])
        if project is None and ras_object is not None and hecras_version is None:
            hecras_version = str(ras_object.ras_exe_path)
        elif hasattr(project, "ras_exe_path") and hecras_version is None:
            hecras_version = str(project.ras_exe_path)
        return _build_native(files, dest, seeds=seeds, repair=repair, plan=plan,
                             hecras_version=hecras_version or DEFAULT_REFERENCE_VERSION,
                             timeout=timeout, requested=engine, reason=decision["reason"])


def _build_fast_mesh(files: Dict[str, Path], dest: Path, *, profile: str, repair: bool,
                     seeds: str, engine_path, areas, timeout: float, requested: str,
                     reason: str) -> MeshBuildResult:
    warn_experimental("GeomMeshEngine.build_mesh")
    info = _engine.engine_info(engine_path)
    if not info["hdf5_feature"]:
        raise FastMeshEngineError("unsupported", "this fast-mesh build cannot write HDF (no hdf5 feature)")
    logger.info("Running experimental fast-mesh %s (profile %s, seeds %s, repair %s)",
                info["version"], profile, seeds, repair)
    logger.debug("fast-mesh executable: %s", info["executable"])
    source_hdf = files["geometry_hdf"] if files["geometry_hdf"].is_file() else None
    args = _engine.mesh_command(files["geometry_file"], dest, profile=profile, seeds=seeds,
                                repair=repair, source_hdf=source_hdf, areas=areas)
    _engine.run(args, engine_path=info["executable"], timeout=timeout, what="fast-mesh mesh")
    manifest = _engine.read_manifest(dest, files["geometry_file"].name)
    hashes = _engine.verify_outputs(manifest, dest)
    if not hashes or not all(hashes.values()):
        raise FastMeshEngineError("verify", f"written outputs do not match the manifest: {hashes}",
                                  path=str(dest))
    if not manifest.get("validation_passed", False):
        raise FastMeshEngineError("validation", "fast-mesh reported mesh validation errors",
                                  path=str(dest))
    logger.info("fast-mesh wrote %s (%s)", files["geometry_file"].name, manifest.get("label"))
    return MeshBuildResult(
        engine="fast-mesh", requested_engine=requested, resolution_reason=reason,
        engine_version=info["version"], project_folder=dest,
        geometry_file=dest / files["geometry_file"].name,
        geometry_hdf=dest / files["geometry_hdf"].name, profile=profile, seeds=seeds,
        repair=bool(repair), manifest=manifest,
        engine_details={k: info[k] for k in ("engine", "version", "git_commit", "executable_sha256")},
    )


def _select_plan(ras_obj, geometry_number: str, plan) -> str:
    df = ras_obj.plan_df
    if plan is not None:
        number = f"{int(str(plan).strip().lower().lstrip('p')):02d}"
        rows = df[df["plan_number"] == number]
        if rows.empty:
            raise ValueError(f"plan {number} not found")
        if str(rows.iloc[0]["geometry_number"]) != geometry_number:
            raise ValueError(f"plan {number} uses g{rows.iloc[0]['geometry_number']}, not g{geometry_number}")
        return number
    rows = df[df["geometry_number"].astype(str) == geometry_number]
    if rows.empty:
        raise ValueError(
            f"native meshing runs HEC-RAS geometry preprocessing, which needs a plan that "
            f"uses g{geometry_number}; none exists")
    return str(sorted(rows["plan_number"].astype(str))[0])


def _build_native(files: Dict[str, Path], dest: Path, *, seeds: str, repair: bool, plan,
                  hecras_version: str, timeout: float, requested: str, reason: str) -> MeshBuildResult:
    from ..RasPrj import RasPrj, init_ras_project
    from .GeomMesh import GeomMesh
    from .GeomPreprocessor import GeomPreprocessor

    _copy_project(files["project_folder"], dest)
    copy = RasPrj()
    init_ras_project(dest, hecras_version, ras_object=copy, load_results_summary=False,
                     hide_intro=True)
    geometry_number = files["geometry_file"].suffix[2:]
    plan_number = _select_plan(copy, geometry_number, plan)
    if seeds == "generated":
        results = GeomMesh.generate_all(geometry_number, max_iterations=8 if repair else 1,
                                        ras_object=copy)
        failed = [r for r in results if not r.ok]
        if failed:
            raise RuntimeError(f"native seed generation failed for {len(failed)} area(s)")
    result = GeomPreprocessor.run_geometry_preprocessor(
        plan_number, ras_object=copy, max_wait=int(timeout))
    if not result:
        raise RuntimeError(f"native HEC-RAS geometry preprocessing failed: {getattr(result, 'error', None)}")
    label = Path(str(copy.ras_exe_path)).parent.name
    logger.info("Native HEC-RAS %s meshed %s through %s", label, files["geometry_file"].name, NATIVE_METHOD)
    return MeshBuildResult(
        engine="native", requested_engine=requested, resolution_reason=reason,
        engine_version=label, project_folder=dest, geometry_file=dest / files["geometry_file"].name,
        geometry_hdf=dest / files["geometry_hdf"].name, profile=None, seeds=seeds,
        repair=bool(repair), preprocess=result,
        engine_details={"engine": "native", "hecras_version": label, "method": NATIVE_METHOD,
                        "plan": plan_number},
    )
