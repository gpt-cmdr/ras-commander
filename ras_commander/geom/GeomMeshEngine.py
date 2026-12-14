"""2D mesh generation with a selectable engine: native HEC-RAS (default) or the opt-in fast-mesh engine.

``GeomMeshEngine.build_mesh`` writes a meshed copy of a HEC-RAS project and
never changes the source project:

- ``engine="native"`` (default): HEC-RAS builds the mesh. The project is copied,
  optional seed generation runs through ``GeomMesh.generate_all``, and HEC-RAS
  geometry preprocessing (``GeomPreprocessor.run_geometry_preprocessor``)
  compiles the mesh into the copy's geometry HDF.
- ``engine="fast-mesh"``: explicit opt-in to the released Rust engine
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
    """An opt-in, non-HEC engine produced or will produce a result.

    The class keeps its original name for backward compatibility; fast-mesh is
    released and opt-in, not experimental.
    """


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
    geometry_path = Path(str(geometry))
    explicit_geometry = geometry_path.resolve() if (geometry_path.suffix and geometry_path.is_file()) else None
    if explicit_geometry is not None:
        # HEC-RAS names a project's files <project stem>.gNN, so an explicit
        # geometry path identifies its owning .prj; resolve both together.
        owner = explicit_geometry.with_suffix(".prj")
        if prj_file is None:
            if not owner.is_file():
                raise ValueError(f"no owning project file {owner.name} for {explicit_geometry.name}")
            prj_file = owner
        elif Path(prj_file).stem.lower() != explicit_geometry.stem.lower():
            raise ValueError(f"geometry {explicit_geometry.name} belongs to {owner.name}, "
                             f"not the selected {Path(prj_file).name}")
    if prj_file is None:
        candidates = sorted(p for p in folder.glob("*.prj") if p.is_file())
        suffix = _geometry_suffix(geometry)
        owners = [p for p in candidates if (folder / f"{p.stem}.{suffix}").is_file()]
        if len(owners) != 1:
            raise ValueError(
                f"cannot pick one project file for {suffix} in {folder}: "
                f"{[p.name for p in owners or candidates]}; pass the .prj path")
        prj_file = owners[0]
    if explicit_geometry is not None:
        geometry_file = explicit_geometry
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
    # copytree keeps read-only attributes; HEC-RAS must write the staged geometry
    # HDF, so make the copy owner-writable (as RasQualification.stage_project
    # does). Only the copy's permissions change; the source is never touched.
    import stat

    for path in [dest, *dest.rglob("*")]:
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        wanted = stat.S_IRUSR | stat.S_IWUSR | (stat.S_IXUSR if path.is_dir() else 0)
        if mode & wanted != wanted:
            path.chmod(mode | wanted)
    if RasQualification.project_tree_fingerprint(dest) != before:
        raise RuntimeError(f"project copy does not match its source: {dest}")


def warn_experimental(context: str) -> None:
    """Emit the standard opt-in (non-HEC) engine warning and log line."""
    message = (
        f"{context}: fast-mesh is an OPT-IN mesh engine, independent of HEC and not "
        "official HEC software. HEC-RAS (engine='native') remains the default. Run "
        "RasEngineQualification.validate_mesh on your project before relying on it, and file "
        f"an issue or PR for any gap ({_engine.REPOSITORY_URL}); keep private project data out."
    )
    warnings.warn(message, ExperimentalEngineWarning, stacklevel=3)
    logger.warning(message)


class GeomMeshEngine:
    """Engine-selectable 2D mesh generation (native HEC-RAS default; fast-mesh released, opt-in).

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
        """Describe the installed fast-mesh engine.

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
            return {"engine": "fast-mesh", "reason": "requested (explicit opt-in)"}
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
        timeout: Optional[float] = None,
        project: Optional[Union[str, Path, Any]] = None,
        ras_object: Optional[Any] = None,
        threads: Optional[int] = None,
    ) -> MeshBuildResult:
        """Write a meshed copy of a project with the selected engine.

        The native HEC-RAS engine is the default. ``engine="fast-mesh"`` is an
        explicit opt-in to the released Rust engine (not HEC software).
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
                (RAS Mapper 7.0.1 seed rules). Native generated seeds run
                ``GeomMesh.generate_all(recompile_via_rasexe=True)`` on the copy, which
                first refreshes a missing or stale compiled geometry HDF through HEC-RAS,
                and loads RasMapperLib from the same HEC-RAS install as preprocessing
                (a different RasMapperLib already loaded in the process is refused).
            plan: Native only: plan used for geometry preprocessing. Default: the
                first plan in ``plan_df`` that uses the geometry.
            hecras_version: Native only: HEC-RAS version or ``Ras.exe`` path.
                Default: the initialized project's executable, else ``"7.0.1"``.
            engine_path: Explicit fast-mesh executable.
            areas: 2D area names to mesh, only with ``engine="fast-mesh"`` (an
                explicit, unqualified run). Native and ``auto`` builds mesh every area,
                and approvals cover the whole geometry, so ``areas`` raises there.
            timeout: Optional seconds allowed for the engine run (and for native
                geometry preprocessing). ``None`` (default) sets no time limit.
            project: ``RasPrj``, project folder or ``.prj`` (default: ``ras_object``).
            ras_object: Optional ``RasPrj`` for the source project.
            threads: Fast-mesh engine only: worker thread count passed to the
                fast-mesh subprocess via ``FAST_MESH_THREADS`` (without modifying
                ``os.environ``). Must be a positive integer when set. When
                ``None`` (default), ``FAST_MESH_THREADS`` is inherited if set in
                the environment; otherwise ``ras-commander-fast-mesh`` (>=0.1.1)
                defaults to 4 threads (``min(4, logical CPUs)``; ``0.1.0``
                defaulted to all logical CPUs, so pass ``threads=4`` if using a
                ``0.1.0`` binary). Raises ``ValueError`` with ``engine="native"``;
                with ``engine="auto"``, applies only when fast-mesh is selected.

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
        if areas is not None and engine != "fast-mesh":
            # Native preprocessing meshes every area, and approvals cover the whole
            # geometry; a subset is neither comparable nor qualified, so it is only
            # available as an explicit, unqualified fast-mesh run.
            raise ValueError("areas is supported only with engine='fast-mesh'; native and auto "
                             "builds mesh every 2D area of the geometry")
        if threads is not None:
            if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
                raise ValueError(f"threads must be a positive integer or None, got {threads!r}")
            if engine == "native":
                raise ValueError(
                    "threads is supported only with the fast-mesh engine "
                    "(engine='fast-mesh' or 'auto'), not engine='native'"
                )
        files = resolve_project_files(project, geometry, ras_object)
        decision = GeomMeshEngine.resolve_mesh_engine(
            files["geometry_file"], engine=engine, profile=profile, repair=repair, seeds=seeds,
            project=files["project_file"], engine_path=engine_path)
        dest = _new_destination(dest_folder, files["project_folder"])
        logger.info("Mesh engine for %s: %s (%s)", files["geometry_file"].name,
                    decision["engine"], decision["reason"])
        info = None
        if decision["engine"] == "fast-mesh" and decision.get("approved_identity"):
            # auto: run only the exact build the approval names. An install update
            # between the approval check and launch falls back to native.
            approved = decision["approved_identity"]
            try:
                info = _engine.engine_info(engine_path)
                changed = [k for k in approved if info.get(k) != approved[k]]
            except FastMeshEngineError as exc:
                changed = [f"engine unavailable ({exc.code})"]
            if changed:
                decision = {"engine": "native",
                            "reason": f"approved fast-mesh build changed before launch: {', '.join(changed)}"}
                logger.warning("Mesh engine for %s: native (%s)", files["geometry_file"].name,
                               decision["reason"])
        if decision["engine"] == "fast-mesh":
            return _build_fast_mesh(files, dest, profile=profile, repair=repair, seeds=seeds,
                                    engine_path=engine_path, areas=areas, timeout=timeout,
                                    requested=engine, reason=decision["reason"], info=info,
                                    threads=threads)
        if threads is not None:
            logger.debug("Ignoring threads=%s because engine=%r resolved to native",
                         threads, engine)
        if hecras_version is None:
            hecras_version = _inherited_ras_exe(project, ras_object)
        return _build_native(files, dest, seeds=seeds, repair=repair, plan=plan,
                             hecras_version=hecras_version or DEFAULT_REFERENCE_VERSION,
                             timeout=timeout, requested=engine, reason=decision["reason"])


def _inherited_ras_exe(project, ras_object) -> Optional[str]:
    """The HEC-RAS executable of the same project object that resolved the files.

    ``resolve_project_files`` uses ``project`` when it is a ``RasPrj``, and
    ``ras_object`` (or the global ``ras``) when ``project`` is ``None``. A path
    ``project`` names no executable, so the native default applies.
    """
    source = None
    if hasattr(project, "ras_exe_path"):
        source = project
    elif project is None:
        if ras_object is None:
            from ..RasPrj import ras as ras_object  # the same global used to resolve files
        source = ras_object
    exe = getattr(source, "ras_exe_path", None) if source is not None else None
    if exe is None or str(exe) in ("", "Ras.exe") or not Path(str(exe)).is_file():
        return None
    return str(exe)


def _build_fast_mesh(files: Dict[str, Path], dest: Path, *, profile: str, repair: bool,
                     seeds: str, engine_path, areas, timeout: Optional[float], requested: str,
                     reason: str, info: Optional[Dict[str, Any]] = None,
                     threads: Optional[int] = None) -> MeshBuildResult:
    warn_experimental("GeomMeshEngine.build_mesh")
    # ``info`` is the identity already checked (for auto: against the approval);
    # the run uses that executable and re-hashes it afterwards.
    info = info if info is not None else _engine.engine_info(engine_path)
    if not info["hdf5_feature"]:
        raise FastMeshEngineError("unsupported", "this fast-mesh build cannot write HDF (no hdf5 feature)")
    logger.info("Running fast-mesh %s (profile %s, seeds %s, repair %s%s)",
                info["version"], profile, seeds, repair,
                f", threads {threads}" if threads is not None else "")
    logger.debug("fast-mesh executable: %s", info["executable"])
    source_hdf = files["geometry_hdf"] if files["geometry_hdf"].is_file() else None
    args = _engine.mesh_command(files["geometry_file"], dest, profile=profile, seeds=seeds,
                                repair=repair, source_hdf=source_hdf, areas=areas)
    env_overrides = {_engine.THREADS_ENV_VAR: str(threads)} if threads is not None else None
    _engine.run(args, engine_path=info["executable"], timeout=timeout, what="fast-mesh mesh",
                env_overrides=env_overrides)
    if _engine.executable_digest(info["executable"]) != info["executable_sha256"]:
        raise FastMeshEngineError("verify", "the fast-mesh executable changed during the run",
                                  path=str(dest))
    manifest = _engine.read_manifest(dest, files["geometry_file"].name)
    hashes = _engine.verify_outputs(manifest, dest, expected={
        "geometry_hdf": files["geometry_hdf"].name, "geometry_text": files["geometry_file"].name})
    if not hashes or not all(hashes.values()):
        raise FastMeshEngineError("verify", f"written outputs do not match the manifest: {hashes}",
                                  path=str(dest))
    if manifest.get("validation_passed") is not True:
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


def _loaded_rasmapper_dir() -> Optional[Path]:
    """Folder of the RasMapperLib assembly already loaded in this process, if any."""
    import sys

    if "clr" not in sys.modules:
        return None
    try:
        import System  # type: ignore

        for assembly in System.AppDomain.CurrentDomain.GetAssemblies():
            if assembly.GetName().Name == "RasMapperLib" and assembly.Location:
                return Path(str(assembly.Location)).parent
    except Exception:  # pragma: no cover - diagnostic only
        return None
    return None


def _require_rasmapper_runtime(hecras_dir: Path) -> None:
    """Refuse seed generation when another HEC-RAS RasMapperLib is already loaded.

    .NET cannot unload an assembly, and ``GeomMesh`` reuses a loaded runtime, so
    seeds would come from one HEC-RAS version while preprocessing uses another.
    """
    loaded = _loaded_rasmapper_dir()
    if loaded is not None and loaded.resolve() != Path(hecras_dir).resolve():
        raise RuntimeError(
            f"RasMapperLib from {loaded} is already loaded in this process, but the native "
            f"reference uses {hecras_dir}. Run seeds='generated' in a fresh process.")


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
                  hecras_version: str, timeout: Optional[float], requested: str, reason: str) -> MeshBuildResult:
    from ..RasPrj import RasPrj, _matching_copied_prj_file, init_ras_project
    from .GeomMesh import GeomMesh
    from .GeomPreprocessor import GeomPreprocessor

    _copy_project(files["project_folder"], dest)
    copy = RasPrj()
    # Re-open the copy against the selected source .prj; a folder can hold several projects.
    target = _matching_copied_prj_file(dest, files["project_file"]) or dest
    init_ras_project(target, hecras_version, ras_object=copy,
                     load_results_summary=False, hide_intro=True)
    if Path(copy.prj_file).name != files["project_file"].name:
        raise RuntimeError(f"copied project opened {Path(copy.prj_file).name}, "
                           f"not {files['project_file'].name}")
    geometry_number = files["geometry_file"].suffix[2:]
    plan_number = _select_plan(copy, geometry_number, plan)
    if seeds == "generated":
        # generate_all needs a content-current compiled geometry HDF. Let it refresh
        # the copy's HDF through HEC-RAS (via ras-commander) first, so new or just
        # edited perimeters and spacing are seeded from current geometry.
        # Load RasMapperLib from the same HEC-RAS install that preprocesses the copy.
        _require_rasmapper_runtime(Path(str(copy.ras_exe_path)).parent)
        results = GeomMesh.generate_all(geometry_number, max_iterations=8 if repair else 1,
                                        ras_object=copy, recompile_via_rasexe=True,
                                        hecras_dir=Path(str(copy.ras_exe_path)).parent)
        failed = [r for r in results if not r.ok]
        if failed:
            detail = "; ".join(f"{r.mesh_name}: {r.status}: {r.error_message}" for r in failed)
            raise RuntimeError(f"native seed generation failed for {len(failed)} area(s): {detail}")
    result = GeomPreprocessor.run_geometry_preprocessor(
        plan_number, ras_object=copy, max_wait=None if timeout is None else int(timeout))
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
