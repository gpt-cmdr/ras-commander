"""TauDEM D8 terrain delineation: stream links and their catchments.

``RasTauDem`` runs the TauDEM D8 tools (PitRemove, D8FlowDir, AreaD8,
Threshold, StreamNet) as separate processes and reads their outputs into
GeoDataFrames. Two engines can run them:

- ``taudem-fast`` (https://github.com/gpt-cmdr/TauDEM-fast), a Rust port of
  these tools. It runs each tool in one multithreaded process, without MPI.
  Its rasters match C++ TauDEM, and ``streamnet --emulate-ranks N`` reproduces
  the link numbering of ``mpiexec -n N StreamNet``.
- ``taudem``, the C++ TauDEM 5 command-line tools
  (https://hydrology.usu.edu/taudem/). MPI (MS-MPI on Windows; MPICH or Open
  MPI on Linux) is optional: without ``mpiexec`` each tool runs as a single
  process.

``engine="auto"`` (the default) uses taudem-fast when it is found and C++
TauDEM otherwise. Both are GPL-3 software that only ever runs as a separate
process: never imported, linked or redistributed. On Windows x64 and Linux
x86_64 pip installs the ``taudem-fast`` package, which carries the executable.

The stream links and catchments feed :class:`ras_commander.subdomain.RasSubdomain`,
which uses the downstream end of each link as a pour point and the union of a
link's catchment and every catchment upstream as its contributing area.

Ported from fim-commander ``fim_commander.methods.rog.delineate`` (same owner),
without its container and request layers.

Example:
    >>> from ras_commander.terrain import RasTauDem
    >>> info = RasTauDem.get_taudem_info()                          # doctest: +SKIP
    >>> result = RasTauDem.delineate("Terrain/dem.tif", "work/taudem",
    ...                              stream_area_sqmi=0.5, cell_size=30.0)  # doctest: +SKIP
    >>> result.streams[["LINKNO", "DSLINKNO", "DSContArea"]].head()      # doctest: +SKIP
"""

from __future__ import annotations

import importlib.metadata
import math
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .._areal_scale import extent_points, require_area_true
from ..LoggingConfig import get_logger, log_call

logger = get_logger(__name__)

__all__ = ["RasTauDem", "TauDemDelineation", "TauDemError", "TauDemNotFoundError"]

TAUDEM_DIR_ENV_VAR = "RAS_COMMANDER_TAUDEM_DIR"
MPIEXEC_ENV_VAR = "RAS_COMMANDER_MPIEXEC"
TAUDEM_FAST_ENV_VAR = "TAUDEM_FAST_EXE"
TAUDEM_ENGINE_ENV_VAR = "TAUDEM_ENGINE"
TAUDEM_TOOLS = ("PitRemove", "D8FlowDir", "AreaD8", "Threshold", "StreamNet")
ENGINE_AUTO, ENGINE_TAUDEM, ENGINE_TAUDEM_FAST = "auto", "taudem", "taudem-fast"
ENGINES = (ENGINE_AUTO, ENGINE_TAUDEM, ENGINE_TAUDEM_FAST)
# taudem-fast subcommand for each tool. Every tool and option RasTauDem passes is ported.
TAUDEM_FAST_SUBCOMMANDS = {"PitRemove": "pitremove", "D8FlowDir": "d8flowdir", "AreaD8": "aread8",
                           "Threshold": "threshold", "StreamNet": "streamnet"}
TAUDEM_FAST_RELEASES = "https://github.com/gpt-cmdr/TauDEM-fast/releases"
_TAUDEM_FAST_NAMES = ("taudem-fast", "taudem-fast.exe")
_ENGINE_ALIASES = {"auto": ENGINE_AUTO, "taudem": ENGINE_TAUDEM, "cpp": ENGINE_TAUDEM,
                   "c++": ENGINE_TAUDEM, "taudem-fast": ENGINE_TAUDEM_FAST,
                   "taudem_fast": ENGINE_TAUDEM_FAST, "fast": ENGINE_TAUDEM_FAST}
SQFT_PER_SQMI = 5280.0 ** 2
_FT_PER_M = 1.0 / 0.3048
_STDERR_TAIL = 4000
_DEFAULT_WINDOWS_DIRS = (
    Path(r"C:\Program Files\TauDEM\TauDEM5Exe"),
    Path(r"C:\Program Files (x86)\TauDEM\TauDEM5Exe"),
)
_DEFAULT_WINDOWS_MPIEXEC = Path(r"C:\Program Files\Microsoft MPI\Bin\mpiexec.exe")


class TauDemNotFoundError(FileNotFoundError):
    """A TauDEM or taudem-fast executable, or the requested MPI launcher, could not be found.

    RAS Commander never downloads TauDEM. taudem-fast comes from its PyPI package, a
    dependency on Windows x64 and Linux x86_64.
    """


class TauDemError(RuntimeError):
    """A TauDEM tool exited with an error or wrote unusable output."""


@dataclass(frozen=True)
class TauDemDelineation:
    """TauDEM D8 delineation of one DEM.

    Attributes:
        streams: StreamNet links (schema ``taudem_streams``), one row per link,
            in the DEM CRS. ``DSContArea`` is in DEM horizontal units squared;
            ``contributing_area_sqmi`` is the same area in square miles.
            Each LineString runs downstream to upstream: its first vertex is the
            link outlet (TauDEM ``streamnet`` convention).
        catchments: Polygonized StreamNet watershed grid (schema
            ``taudem_catchments``), one row per link.
        raster_paths: Output rasters by role (``dem``, ``filled_dem``, ``d8``,
            ``d8_slope``, ``ad8``, ``src``, ``w``).
        crs: DEM CRS (``pyproj.CRS``).
        cell_size: DEM cell size used by TauDEM, in DEM horizontal units.
        stream_area_sqmi: Contributing-area threshold that defines a stream.
        stream_threshold_cells: The same threshold in D8 cells.
        commands: Exact argument lists that were run, in order.
        edge_contamination_check: Whether AreaD8 checked edge contamination.
        engine: ``"taudem-fast"`` or ``"taudem"`` (C++ TauDEM): the engine that ran.
        tool_engines: Engine per tool, keyed by TauDEM tool name.
        stage_seconds: Elapsed seconds per TauDEM command and for polygonizing catchments.
    """

    streams: Any
    catchments: Any
    raster_paths: Dict[str, Path]
    crs: Any
    cell_size: float
    stream_area_sqmi: float
    stream_threshold_cells: float
    commands: Tuple[Tuple[str, ...], ...]
    edge_contamination_check: bool = False
    engine: str = ENGINE_TAUDEM
    tool_engines: Dict[str, str] = field(default_factory=dict)
    schema: str = field(default="ras-taudem-delineation/1")
    stage_seconds: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-ready summary (frames are summarized by row count)."""
        return {
            "schema": self.schema,
            "crs": self.crs.to_string() if self.crs is not None else None,
            "cell_size": self.cell_size,
            "stream_area_sqmi": self.stream_area_sqmi,
            "stream_threshold_cells": self.stream_threshold_cells,
            "edge_contamination_check": self.edge_contamination_check,
            "engine": self.engine,
            "tool_engines": dict(self.tool_engines),
            "stage_seconds": dict(self.stage_seconds),
            "stream_count": int(len(self.streams)),
            "catchment_count": int(len(self.catchments)),
            "raster_paths": {k: str(v) for k, v in self.raster_paths.items()},
            "commands": [list(c) for c in self.commands],
        }


def _which_tool(name: str, directory: Optional[Path]) -> Optional[Path]:
    """Find a TauDEM tool by case-insensitive name in a folder or on PATH."""
    candidates = (name, name.lower())
    if directory is not None:
        for stem in candidates:
            for suffix in ("", ".exe"):
                path = directory / f"{stem}{suffix}"
                if path.is_file():
                    return path.resolve()
        return None
    for stem in candidates:
        found = shutil.which(stem)
        if found:
            return Path(found).resolve()
    return None


def _resolve_taudem_dir(taudem_dir) -> Tuple[Optional[Path], str]:
    if taudem_dir is not None:
        return Path(os.fspath(taudem_dir)).expanduser(), "taudem_dir"
    env = os.environ.get(TAUDEM_DIR_ENV_VAR)
    if env:
        return Path(env).expanduser(), TAUDEM_DIR_ENV_VAR
    return None, "PATH"


def _resolve_mpiexec(mpiexec_path) -> Tuple[Optional[Path], str]:
    if mpiexec_path is not None:
        path = Path(os.fspath(mpiexec_path)).expanduser()
        if not path.is_file():
            raise TauDemNotFoundError(f"mpiexec_path: MPI launcher not found: {path}")
        return path.resolve(), "mpiexec_path"
    env = os.environ.get(MPIEXEC_ENV_VAR)
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise TauDemNotFoundError(f"{MPIEXEC_ENV_VAR}: MPI launcher not found: {path}")
        return path.resolve(), MPIEXEC_ENV_VAR
    found = shutil.which("mpiexec")
    if found:
        return Path(found).resolve(), "PATH"
    if os.name == "nt" and _DEFAULT_WINDOWS_MPIEXEC.is_file():
        return _DEFAULT_WINDOWS_MPIEXEC, "default MS-MPI location"
    return None, "not found"


def _normalize_engine(engine) -> str:
    source = "engine"
    if engine is None:
        engine = os.environ.get(TAUDEM_ENGINE_ENV_VAR) or ENGINE_AUTO
        source = TAUDEM_ENGINE_ENV_VAR
    key = str(engine).strip().lower()
    if key not in _ENGINE_ALIASES:
        raise ValueError(f"{source}={engine!r} is not a TauDEM engine; use one of {', '.join(ENGINES)}")
    return _ENGINE_ALIASES[key]


def _which_taudem_fast() -> Optional[Path]:
    for name in _TAUDEM_FAST_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


def _installed_taudem_fast() -> Optional[Path]:
    """The executable installed by the taudem-fast PyPI package (a dependency on Windows x64
    and Linux x86_64), found from the package's install record. Nothing from the GPL package
    is imported; the executable only ever runs as a separate process."""
    try:
        files = importlib.metadata.distribution("taudem-fast").files or []
    except importlib.metadata.PackageNotFoundError:
        return None
    for record in files:
        if record.name in _TAUDEM_FAST_NAMES:
            path = Path(record.locate())
            if path.is_file():
                return path.resolve()
    return None


def _resolve_taudem_fast(taudem_fast_path) -> Tuple[Optional[Path], str]:
    """taudem-fast from the argument, then TAUDEM_FAST_EXE (file or folder), then the
    installed taudem-fast package, then PATH."""
    for value, source in ((taudem_fast_path, "taudem_fast_path"),
                          (os.environ.get(TAUDEM_FAST_ENV_VAR), TAUDEM_FAST_ENV_VAR)):
        if value is None or value == "":
            continue
        path = Path(os.fspath(value)).expanduser()
        if path.is_dir():
            path = next((path / n for n in _TAUDEM_FAST_NAMES if (path / n).is_file()), path / "taudem-fast")
        if not path.is_file():
            raise TauDemNotFoundError(f"{source}: taudem-fast executable not found: {path}")
        return path.resolve(), source
    found = _installed_taudem_fast()
    if found:
        return found, "taudem-fast package"
    found = _which_taudem_fast()
    return (found, "PATH") if found else (None, "not found")


def _taudem_fast_version(executable: Path) -> Optional[str]:
    try:
        proc = subprocess.run([str(executable), "--version"], capture_output=True, text=True,
                              timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or "").strip()
    return text.splitlines()[0] if proc.returncode == 0 and text else None


def _ft_per_unit(crs) -> float:
    """Feet per horizontal unit of a projected CRS."""
    if crs is None or not crs.is_projected:
        raise ValueError("TauDEM delineation needs a DEM in a projected CRS; geographic or "
                         "missing CRS refused")
    unit = crs.axis_info[0].unit_conversion_factor if crs.axis_info else None
    if not unit or not math.isfinite(unit) or unit <= 0:
        raise ValueError(f"cannot determine the linear unit of CRS {crs.to_string()}")
    return float(unit) * _FT_PER_M


class RasTauDem:
    """Static wrapper around the TauDEM 5 D8 delineation tools."""

    @staticmethod
    @log_call
    def get_taudem_info(taudem_dir: Union[str, Path, None] = None,
                        mpiexec_path: Union[str, Path, None] = None,
                        *,
                        engine: Optional[str] = None,
                        taudem_fast_path: Union[str, Path, None] = None) -> Dict[str, Any]:
        """Locate the delineation engine, the TauDEM tools and the MPI launcher.

        Engine: ``engine`` (or the ``TAUDEM_ENGINE`` environment variable),
        default ``"auto"``. ``"auto"`` selects taudem-fast when it is found and
        C++ TauDEM otherwise; ``"taudem-fast"`` requires taudem-fast;
        ``"taudem"`` uses C++ TauDEM only.

        Search order for taudem-fast: ``taudem_fast_path`` (file or folder), then
        the ``TAUDEM_FAST_EXE`` environment variable, then the installed
        ``taudem-fast`` package (a dependency on Windows x64 and Linux x86_64),
        then ``PATH``. A named
        location that does not hold it raises. For the C++ tools:
        ``taudem_dir``, then ``RAS_COMMANDER_TAUDEM_DIR``, then ``PATH``, then
        the default Windows install folder. For the launcher: ``mpiexec_path``,
        then ``RAS_COMMANDER_MPIEXEC``, then ``PATH``, then the default MS-MPI
        folder. taudem-fast needs no launcher. A missing launcher is reported,
        not raised, unless one was named explicitly.

        Args:
            taudem_dir: Folder holding the C++ TauDEM executables.
            mpiexec_path: MPI launcher executable.
            engine: ``"auto"``, ``"taudem-fast"`` or ``"taudem"``.
            taudem_fast_path: taudem-fast executable or its folder.

        Returns:
            dict with ``engine`` (``"taudem-fast"`` or ``"taudem"``, the engine
            that will run), ``requested_engine``, ``tool_engines``,
            ``executables`` (tool name to the executable that runs it),
            ``cpp_executables`` (C++ tools found), ``taudem_source``,
            ``taudem_fast_path``, ``taudem_fast_source``, ``taudem_fast_version``,
            ``mpiexec_path`` (Path or None) and ``mpiexec_source``.

        Raises:
            TauDemNotFoundError: The selected engine is missing, or a named
                folder, executable or launcher is missing.
            ValueError: ``engine`` is not a known engine.
        """
        requested = _normalize_engine(engine)
        fast_path, fast_source = (None, "not requested")
        if requested != ENGINE_TAUDEM:
            fast_path, fast_source = _resolve_taudem_fast(taudem_fast_path)
        if requested == ENGINE_TAUDEM_FAST and fast_path is None:
            raise TauDemNotFoundError(
                f"engine='taudem-fast' but taudem-fast was not found via taudem_fast_path, "
                f"{TAUDEM_FAST_ENV_VAR}, the taudem-fast package or PATH. On Windows x64 and "
                f"Linux x86_64, `pip install taudem-fast`; elsewhere build it from "
                f"{TAUDEM_FAST_RELEASES} and put it on PATH or set {TAUDEM_FAST_ENV_VAR}."
            )
        use_fast = fast_path is not None

        directory, source = _resolve_taudem_dir(taudem_dir)
        if directory is not None and not directory.is_dir():
            raise TauDemNotFoundError(f"{source}: TauDEM folder not found: {directory}")
        cpp: Dict[str, Path] = {}
        missing: List[str] = []
        for tool in TAUDEM_TOOLS:
            path = _which_tool(tool, directory)
            if path is None and directory is None and os.name == "nt":
                for default in _DEFAULT_WINDOWS_DIRS:
                    path = _which_tool(tool, default) if default.is_dir() else None
                    if path is not None:
                        source = "default TauDEM location"
                        break
            if path is None:
                missing.append(tool)
            else:
                cpp[tool] = path
        if missing and not use_fast:
            raise TauDemNotFoundError(
                f"TauDEM tools not found ({', '.join(missing)}) via {source}, and taudem-fast was "
                f"not found ({fast_source}). Install taudem-fast (`pip install taudem-fast` on "
                f"Windows x64 and Linux x86_64; {TAUDEM_FAST_RELEASES}), or install "
                f"TauDEM 5 (https://hydrology.usu.edu/taudem/) and pass taudem_dir, set "
                f"{TAUDEM_DIR_ENV_VAR}, or put its executables on PATH. RAS Commander installs "
                "neither."
            )
        mpiexec, mpi_source = _resolve_mpiexec(mpiexec_path)
        selected = ENGINE_TAUDEM_FAST if use_fast else ENGINE_TAUDEM
        executables = {tool: fast_path for tool in TAUDEM_TOOLS} if use_fast else dict(cpp)
        return {
            "engine": selected,
            "requested_engine": requested,
            "tool_engines": {tool: selected for tool in TAUDEM_TOOLS},
            "executables": executables,
            "cpp_executables": cpp,
            "taudem_source": source,
            "taudem_fast_path": fast_path,
            "taudem_fast_source": fast_source,
            "taudem_fast_version": _taudem_fast_version(fast_path) if use_fast else None,
            "mpiexec_path": mpiexec,
            "mpiexec_source": mpi_source,
        }

    @staticmethod
    @log_call
    def delineate(dem_path: Union[str, Path],
                  dest_folder: Union[str, Path],
                  *,
                  stream_area_sqmi: float = 0.1,
                  cell_size: Optional[float] = None,
                  num_processes: int = 4,
                  edge_contamination_check: bool = False,
                  taudem_dir: Union[str, Path, None] = None,
                  mpiexec_path: Union[str, Path, None] = None,
                  overwrite: bool = False,
                  timeout: Optional[float] = None,
                  engine: Optional[str] = None,
                  taudem_fast_path: Union[str, Path, None] = None) -> TauDemDelineation:
        """Delineate D8 stream links and catchments from a DEM.

        Runs PitRemove, D8FlowDir, AreaD8, Threshold and StreamNet in
        ``dest_folder``, then reads the stream links and polygonizes the
        watershed grid. The source DEM is never modified. With the default
        ``engine="auto"`` the tools run on taudem-fast when it is found, and
        on C++ TauDEM otherwise (see ``get_taudem_info``).

        Args:
            dem_path: DEM raster with square, north-up cells (for example from
                ``RasTerrain.export_rasmapper_terrain``), in a projected CRS that
                preserves area, such as State Plane, UTM or Albers.
            dest_folder: Output folder. Must be empty or absent unless ``overwrite``.
            stream_area_sqmi: Contributing area, in square miles, at which a
                stream begins (Threshold on D8 accumulation).
            cell_size: Optional cell size, in DEM horizontal units, to resample
                the DEM to (average) before delineation. ``None`` keeps the
                native grid. Coarsening keeps HUC-scale runs tractable.
            num_processes: MPI ranks per C++ tool, ignored (1) without a launcher.
                On taudem-fast, which uses threads and no MPI, StreamNet emulates
                this many ranks so link numbers match ``mpiexec -n num_processes``.
            edge_contamination_check: Run AreaD8's edge check, which leaves no
                accumulation (so no streams) wherever a cell's contributing area
                touches the DEM edge or NoData. Off by default (TauDEM ``-nc``):
                a terrain clipped at its drainage divide touches the edge
                everywhere, and the check would remove every stream. Turn it on
                only for a DEM buffered well past the divide.
            taudem_dir: Folder of TauDEM executables (see ``get_taudem_info``).
            mpiexec_path: MPI launcher (see ``get_taudem_info``).
            overwrite: Allow a non-empty ``dest_folder``; existing outputs are replaced.
            timeout: Seconds allowed per tool, or ``None``.
            engine: ``"auto"`` (default, or ``TAUDEM_ENGINE``), ``"taudem-fast"``
                or ``"taudem"`` (C++ TauDEM).
            taudem_fast_path: taudem-fast executable or its folder (see ``get_taudem_info``).

        Returns:
            TauDemDelineation

        Raises:
            TauDemNotFoundError: Neither engine is installed, or the requested one is not found.
            TauDemError: A tool failed, or the threshold produced no streams.
            ValueError: The DEM is not projected, its cells are not square and north-up, or
                its CRS distorts area by more than 2% (as Web Mercator does in the US).
            FileExistsError: ``dest_folder`` is not empty and ``overwrite`` is False.
        """
        import geopandas as gpd
        import numpy as np
        import rasterio
        from rasterio.enums import Resampling
        from rasterio.features import shapes
        from shapely.geometry import shape

        if not (isinstance(stream_area_sqmi, (int, float)) and math.isfinite(stream_area_sqmi)
                and stream_area_sqmi > 0):
            raise ValueError("stream_area_sqmi must be a finite positive number")
        if cell_size is not None and not (math.isfinite(cell_size) and cell_size > 0):
            raise ValueError("cell_size must be a finite positive number or None")
        if int(num_processes) < 1:
            raise ValueError("num_processes must be at least 1")
        dem_path = Path(dem_path).resolve()
        if not dem_path.is_file():
            raise FileNotFoundError(f"DEM not found: {dem_path}")
        dest = Path(dest_folder).resolve()
        if dest == dem_path.parent or dest in dem_path.parents:
            raise ValueError("dest_folder must not contain the source DEM")
        if dest.exists() and any(dest.iterdir()) and not overwrite:
            raise FileExistsError(f"dest_folder is not empty: {dest} (pass overwrite=True)")
        dest.mkdir(parents=True, exist_ok=True)

        info = RasTauDem.get_taudem_info(taudem_dir=taudem_dir, mpiexec_path=mpiexec_path,
                                         engine=engine, taudem_fast_path=taudem_fast_path)
        tools = info["executables"]
        use_fast = info["engine"] == ENGINE_TAUDEM_FAST
        mpiexec = None if use_fast else info["mpiexec_path"]
        if use_fast:
            ranks = int(num_processes)
            logger.info("TauDEM engine: taudem-fast (%s via %s)",
                        info["taudem_fast_version"] or "version unknown", info["taudem_fast_source"])
        else:
            ranks = int(num_processes) if mpiexec is not None else 1
            logger.info("TauDEM engine: C++ TauDEM (requested %s; taudem-fast %s)",
                        info["requested_engine"], info["taudem_fast_source"])
            if mpiexec is None and int(num_processes) > 1:
                logger.warning("No MPI launcher found; running TauDEM tools as single processes")

        # Stage the DEM as a GeoTIFF on the grid TauDEM will use.
        with rasterio.open(dem_path) as src:
            crs = src.crs
            transform = src.transform
            if crs is None:
                raise ValueError("DEM has no CRS")
            if (transform.b != 0 or transform.d != 0 or transform.e >= 0
                    or not math.isclose(abs(transform.a), abs(transform.e), rel_tol=1e-8)):
                raise ValueError("DEM cells must be square and north-up")
            from pyproj import CRS
            pcrs = CRS.from_user_input(crs.to_wkt())
            ft_per_unit = _ft_per_unit(pcrs)
            require_area_true(pcrs, extent_points(src.bounds), "DEM CRS")
            native = abs(transform.a)
            target = float(cell_size) if cell_size is not None else native
            scale = target / native
            height = max(1, int(round(src.height / scale)))
            width = max(1, int(round(src.width / scale)))
            nodata = src.nodata if src.nodata is not None else -9999.0
            data = src.read(1, out_shape=(height, width), masked=True,
                            resampling=Resampling.average if scale > 1 else Resampling.bilinear)
            out_transform = src.transform * src.transform.scale(src.width / width,
                                                                src.height / height)
            staged = dest / "dem.tif"
            profile = {
                "driver": "GTiff", "height": height, "width": width, "count": 1,
                "dtype": "float32", "crs": crs, "transform": out_transform,
                "nodata": float(nodata), "tiled": True, "compress": "deflate",
                "BIGTIFF": "IF_SAFER",
            }
            with rasterio.open(staged, "w", **profile) as sink:
                sink.write(np.ma.filled(data.astype("float32"), float(nodata)), 1)
        cell = abs(out_transform.a)
        cell_area_sqft = (cell * ft_per_unit) ** 2
        threshold_cells = stream_area_sqmi * SQFT_PER_SQMI / cell_area_sqft

        def p(name: str) -> str:
            return str(dest / name)

        def cmd(tool: str, *args: str) -> Tuple[str, ...]:
            exe = str(tools[tool])
            if use_fast:
                extra = ("--emulate-ranks", str(ranks)) if tool == "StreamNet" else ()
                return (exe, TAUDEM_FAST_SUBCOMMANDS[tool], *args, *extra)
            if mpiexec is not None:
                return (str(mpiexec), "-n", str(ranks), exe, *args)
            return (exe, *args)

        nc = () if edge_contamination_check else ("-nc",)
        commands = (
            cmd("PitRemove", "-z", p("dem.tif"), "-fel", p("fel.tif")),
            cmd("D8FlowDir", "-fel", p("fel.tif"), "-p", p("p.tif"), "-sd8", p("sd8.tif")),
            cmd("AreaD8", "-p", p("p.tif"), "-ad8", p("ad8.tif"), *nc),
            cmd("Threshold", "-ssa", p("ad8.tif"), "-src", p("src.tif"),
                "-thresh", format(threshold_cells, ".17g")),
            cmd("StreamNet", "-fel", p("fel.tif"), "-p", p("p.tif"), "-ad8", p("ad8.tif"),
                "-src", p("src.tif"), "-ord", p("ord.tif"), "-tree", p("tree.dat"),
                "-coord", p("coord.dat"), "-net", p("streams.shp"), "-w", p("w.tif")),
        )
        stage_seconds = {}
        log_path = dest / "taudem.log"
        with log_path.open("w", encoding="utf-8") as log:
            log.write(f"# engine: {info['engine']} (requested {info['requested_engine']})\n")
            for tool, argv in zip(TAUDEM_TOOLS, commands):
                log.write("$ " + subprocess.list2cmdline(argv) + "\n")
                started = perf_counter()
                try:
                    proc = subprocess.run(list(argv), cwd=dest, capture_output=True, text=True,
                                          check=False, timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    raise TauDemError(f"{tool} ({info['engine']}): did not finish within {timeout} s") from exc
                except OSError as exc:
                    raise TauDemNotFoundError(f"cannot execute {argv[0]}: {exc}") from exc
                stage_seconds[tool] = perf_counter() - started
                log.write(proc.stdout)
                log.write(proc.stderr)
                log.flush()
                if proc.returncode != 0:
                    raise TauDemError(f"{tool} ({info['engine']}) exited {proc.returncode}: "
                                      f"{(proc.stderr or proc.stdout).strip()[-_STDERR_TAIL:]}")

        streams_path = dest / "streams.shp"
        if not streams_path.is_file():
            raise TauDemError("StreamNet wrote no streams.shp")
        streams = gpd.read_file(streams_path)
        if streams.empty:
            raise TauDemError(f"stream_area_sqmi={stream_area_sqmi} produced no stream links")
        if streams.crs is None:
            streams = streams.set_crs(crs.to_wkt())
        names = {c.upper(): c for c in streams.columns}
        rename = {names[k]: k for k in ("LINKNO", "DSLINKNO", "USLINKNO1", "USLINKNO2")
                  if k in names}
        order = names.get("STRMORDER", names.get("ORDER"))
        if order is not None:
            rename[order] = "strmOrder"
        for k in ("LENGTH", "SLOPE", "DSCONTAREA", "USCONTAREA", "STRMDROP", "WSNO",
                  "DOUTEND", "DOUTSTART", "DOUTMID", "MAGNITUDE"):
            if k in names:
                rename[names[k]] = {"LENGTH": "Length", "SLOPE": "Slope", "DSCONTAREA": "DSContArea",
                                    "USCONTAREA": "USContArea", "STRMDROP": "strmDrop", "WSNO": "WSNO",
                                    "DOUTEND": "DOUTEnd", "DOUTSTART": "DOUTStart", "DOUTMID": "DOUTMid",
                                    "MAGNITUDE": "Magnitude"}[k]
        streams = streams.rename(columns=rename)
        required = {"LINKNO", "DSLINKNO", "USLINKNO1", "USLINKNO2", "strmOrder", "Length",
                    "Slope", "DSContArea"}
        if not required.issubset(streams.columns):
            raise TauDemError(f"streams.shp lacks fields {sorted(required - set(streams.columns))}")
        for c in ("LINKNO", "DSLINKNO", "USLINKNO1", "USLINKNO2", "strmOrder"):
            streams[c] = streams[c].astype("int64")
        if streams["LINKNO"].duplicated().any():
            raise TauDemError("streams.shp has duplicate LINKNO values")
        streams["contributing_area_sqmi"] = (streams["DSContArea"].astype(float)
                                             * ft_per_unit ** 2 / SQFT_PER_SQMI)

        started = perf_counter()
        with rasterio.open(dest / "w.tif") as src:
            labels = src.read(1, masked=True)
            wt = src.transform
        mask = ~np.ma.getmaskarray(labels) & (labels.filled(-1) >= 0)
        records = [{"LINKNO": int(v), "geometry": shape(g)}
                   for g, v in shapes(labels.filled(-1).astype("int32"), mask=mask, transform=wt)]
        if not records:
            raise TauDemError("StreamNet watershed grid has no labelled cells")
        catchments = gpd.GeoDataFrame(records, crs=streams.crs).dissolve(by="LINKNO").reset_index()
        catchments = catchments.merge(streams[["LINKNO", "DSLINKNO", "strmOrder"]], on="LINKNO",
                                      how="left", validate="one_to_one")
        catchments["area"] = catchments.geometry.area
        catchments["area_sqmi"] = catchments["area"] * ft_per_unit ** 2 / SQFT_PER_SQMI
        catchments = catchments[["LINKNO", "DSLINKNO", "strmOrder", "area", "area_sqmi", "geometry"]]

        stage_seconds["Polygonize catchments"] = perf_counter() - started

        raster_paths = {"dem": dest / "dem.tif", "filled_dem": dest / "fel.tif",
                        "d8": dest / "p.tif", "d8_slope": dest / "sd8.tif",
                        "ad8": dest / "ad8.tif", "src": dest / "src.tif", "w": dest / "w.tif"}
        logger.info("TauDEM delineation (%s): %d links, %d catchments at %.6g units, "
                    "threshold %.6g cells", info["engine"], len(streams), len(catchments), cell,
                    threshold_cells)
        return TauDemDelineation(
            streams=streams, catchments=catchments, raster_paths=raster_paths,
            crs=streams.crs, cell_size=float(cell), stream_area_sqmi=float(stream_area_sqmi),
            stream_threshold_cells=float(threshold_cells), commands=commands,
            edge_contamination_check=bool(edge_contamination_check),
            engine=info["engine"], tool_engines=dict(info["tool_engines"]),
            stage_seconds=stage_seconds,
        )
