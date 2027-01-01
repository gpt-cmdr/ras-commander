"""
GeomStorage - Storage area operations for HEC-RAS geometry files

This module provides functionality for reading and writing storage area data
in HEC-RAS plain text geometry files (.g##).

All methods are static and designed to be used without instantiation.

List of Functions:
- get_storage_areas() - List all storage areas with metadata
- get_elevation_volume() - Read elevation-volume curve for a storage area
- set_elevation_volume() - Write elevation-volume curve to a storage area
- get_storage_area_polygons() - Extract storage area polygon perimeter geometry
- repair_viewing_rectangle_from_2d_areas() - Explicitly repair pathological
  2D-only viewing/global extents from authored perimeters
- set_2d_flow_area_perimeter() - Create/update 2D flow area perimeter geometry
- plan_2d_flow_area_perimeter() - Inspect serialization and adjacent duplicate removal
- get_2d_flow_area_settings() - Read 2D flow area cell/face property settings
- get_2d_flow_area_cell_spacing() - Read persisted base mesh spacing
- lock_2d_mesh() - Keep the stored mesh during native preprocessing
- set_2d_flow_area_settings() - Write 2D flow area cell/face property settings
- get_breaklines() - Read authored breaklines and spacing from geometry text
- get_2d_computation_points() - Read authored 2D computation seed points
- set_breaklines() - Write breakline blocks into a 2D flow area geometry file
- replace_breaklines() - Atomically replace the geometry-wide breakline collection

Example Usage:
    >>> from ras_commander import GeomStorage
    >>> from pathlib import Path
    >>>
    >>> # List all storage areas
    >>> geom_file = Path("model.g01")
    >>> storage_df = GeomStorage.get_storage_areas(geom_file)
    >>> print(f"Found {len(storage_df)} storage areas")
    >>>
    >>> # Get elevation-volume curve
    >>> elev_vol = GeomStorage.get_elevation_volume(geom_file, "Reservoir Pool 1")
    >>> print(elev_vol)
    >>>
    >>> # Write modified curve back to file
    >>> GeomStorage.set_elevation_volume(
    ...     geom_file, "Reservoir Pool 1",
    ...     elevations=[1200.0, 1210.0, 1220.0],
    ...     volumes=[0.0, 500.0, 1500.0]
    ... )
"""

import hashlib
import math
import re
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Sequence, Union

import pandas as pd

if TYPE_CHECKING:
    from geopandas import GeoDataFrame
    from shapely.geometry.base import BaseGeometry

from .._ras_text import _write_ras_text
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .GeomParser import GeomParser

logger = get_logger(__name__)


class GeomStorage:
    """
    Operations for parsing HEC-RAS storage areas in geometry files.

    All methods are static and designed to be used without instantiation.
    """

    @staticmethod
    @log_call
    def clip_2d_flow_area(
        geom_file: Union[str, Path],
        flow_area_name: str,
        geometry: "BaseGeometry",
        *,
        containment_tolerance: float = 0.0,
        create_backup: bool = True,
    ) -> "GeoDataFrame":
        """Clip a named area while preserving complete internal connection records.

        Args:
            geom_file: Geometry text in a disposable working project (str or Path).
            flow_area_name: Exact existing 2D area name; other areas stay unchanged.
            geometry: Child Polygon in the source geometry's horizontal CRS/units.
            containment_tolerance: Nonnegative external-separation guard in model
                units. Does not excuse a footprint crossing the child perimeter.
            create_backup: Back up the original before the final atomic write.

        Returns:
            GeoDataFrame: Affected connections, with Name, From, To, action,
            reason and physical support geometry. Fully contained records are
            kept, disjoint records dropped. The frame's attrs contain backup_path.
            Native attachment remains unverified until fresh preprocessing.

        Raises:
            FileNotFoundError: If the source geometry is absent.
            ValueError: If the child is invalid/not contained, an area is missing,
                or a connection crosses the cut or has unknown physical support.
        """
        from shapely.geometry import Polygon

        from .GeomLateral import GeomLateral

        geom_file = Path(geom_file)
        source_bytes = geom_file.read_bytes()
        if (
            not isinstance(geometry, Polygon)
            or geometry.is_empty
            or not geometry.is_valid
        ):
            raise ValueError("geometry must be a valid nonempty Polygon")
        if geometry.interiors:
            raise ValueError("Hole-aware 2D perimeter authoring is not qualified")
        if not math.isfinite(containment_tolerance) or containment_tolerance < 0:
            raise ValueError("containment_tolerance must be finite and nonnegative")
        areas = GeomStorage.get_storage_area_polygons(geom_file, exclude_2d=False)
        selected = areas[areas["Name"] == flow_area_name]
        if len(selected) != 1:
            raise ValueError(f"2D area must exist uniquely: {flow_area_name!r}")
        settings = GeomStorage.get_2d_flow_area_settings(geom_file)
        if flow_area_name not in settings["name"].values:
            raise ValueError(f"Not a 2D flow area: {flow_area_name!r}")
        if not selected.geometry.iloc[0].covers(geometry):
            raise ValueError(
                "Child perimeter must be completely contained by the source area"
            )

        data = GeomLateral.get_connection_data(geom_file)
        decisions = GeomLateral.classify_connections(
            geom_file, geometry, tolerance=containment_tolerance
        )
        affected = decisions[
            (decisions["From"] == flow_area_name) | (decisions["To"] == flow_area_name)
        ].copy()
        blocked = affected[~affected["action"].isin(["keep", "drop"])]
        if not blocked.empty:
            reasons = "; ".join(f"{r.Name}: {r.reason}" for r in blocked.itertuples())
            raise ValueError(f"Connection clipping blocked before mutation: {reasons}")
        dropped = set(affected.loc[affected["action"] == "drop", "Name"])
        retained = data[~data["Name"].isin(dropped)].copy()
        # Stage every edit and the exact record readback before touching the caller's file.
        with tempfile.TemporaryDirectory(
            prefix=".sa2d-clip-", dir=geom_file.parent
        ) as work:
            staged = Path(work) / geom_file.name
            staged.write_bytes(source_bytes)
            GeomStorage.set_2d_flow_area_perimeter(
                staged, flow_area_name, geometry=geometry, create_backup=False
            )
            GeomLateral.write_connection_data(staged, retained, create_backup=False)
            actual = GeomLateral.get_connection_data(staged)
            if dict(zip(actual["Name"], actual["RawBlock"])) != dict(
                zip(retained["Name"], retained["RawBlock"])
            ):
                raise RuntimeError(
                    "Staged clipping changed a retained connection record"
                )
            if geom_file.read_bytes() != source_bytes:
                raise RuntimeError("Source geometry changed during staged clipping")
            backup = GeomParser.create_backup(geom_file) if create_backup else None
            staged.replace(geom_file)
        affected.attrs["backup_path"] = backup
        affected.attrs["attachment_status"] = "CONNECTION_ATTACHMENT_UNVERIFIED"
        return affected

    # HEC-RAS format constants
    FIXED_WIDTH_COLUMN = 8      # Character width for numeric data in geometry files
    VALUES_PER_LINE = 10        # Number of values per line in fixed-width format
    SURFACE_LINE_COLUMN = 16
    SURFACE_LINE_VALUES_PER_LINE = 2
    SURFACE_LINE_PRECISION = 7

    DEFAULT_2D_POINT_GENERATION_DATA = ",,,"

    _INVALID_NAME_CHARS = set(',=') | {chr(c) for c in range(0, 32)} | {chr(127)}

    # Plain text keywords for 2D flow area settings
    _SETTINGS_KEYWORDS = {
        'Storage Area Mannings': 'mannings_n',
        '2D Cell Volume Filter Tolerance': 'cell_vol_tol',
        '2D Cell Minimum Area Fraction': 'cell_min_area_fraction',
        '2D Face Profile Filter Tolerance': 'face_profile_tol',
        '2D Face Area Elevation Profile Filter Tolerance': 'face_area_tol',
        '2D Face Area Elevation Conveyance Ratio': 'face_conv_ratio',
        '2D Face Area Laminar Depth': 'laminar_depth',
        '2D Face Min Length Ratio': 'min_face_length_ratio',
    }

    # Boolean keywords: present with =-1 means True, absent means False
    _BOOLEAN_KEYWORDS = {
        '2D Multiple Face Mann n': 'spatially_varied_mann_on_faces',
        '2D Composite LC': 'composite_classification',
        # HEC-RAS 7.x: keep the stored mesh instead of rebuilding it from seed points.
        '2D Locked': 'locked',
    }

    _DEFAULT_2D_SETTINGS = {
        'mannings_n': 0.04,
        'spatially_varied_mann_on_faces': False,
        'composite_classification': False,
        'locked': False,
        'cell_vol_tol': 0.01,
        'cell_min_area_fraction': 0.01,
        'face_profile_tol': 0.01,
        'face_area_tol': 0.01,
        'face_conv_ratio': 0.02,
        'laminar_depth': 0.2,
        'min_face_length_ratio': float('nan'),
        'point_generation_data': DEFAULT_2D_POINT_GENERATION_DATA,
    }

    @staticmethod
    def _extract_storage_area_name(line: str) -> str:
        """Return the storage area name from a Storage Area= header line."""
        value_str = GeomParser.extract_keyword_value(line, "Storage Area")
        parts = [p.strip() for p in value_str.split(',')]
        return parts[0] if parts else value_str

    @staticmethod
    def _extract_storage_area_header(line: str) -> dict:
        """Parse name and centroid coordinates from a Storage Area= header line."""
        value_str = GeomParser.extract_keyword_value(line, "Storage Area")
        parts = [p.strip() for p in value_str.split(',')]
        result = {
            'name': parts[0] if parts else value_str,
            'centroid_x': None,
            'centroid_y': None,
        }

        try:
            result['centroid_x'] = float(parts[1]) if len(parts) > 1 else None
            result['centroid_y'] = float(parts[2]) if len(parts) > 2 else None
        except ValueError:
            result['centroid_x'] = None
            result['centroid_y'] = None

        return result

    @staticmethod
    def _validate_flow_area_name(name: str) -> None:
        """Reject names containing characters that corrupt the .g## header format."""
        bad = GeomStorage._INVALID_NAME_CHARS.intersection(name)
        if bad:
            raise ValueError(
                f"flow_area_name contains invalid characters {bad!r}: {name!r}"
            )

    _BLOCK_TERMINATORS = (
        "Storage Area=",
        "River Reach=",
        "BreakLine Name=",
        "Connection=",
        "BC Line Name=",
        "LCMann Time=",
        "Chan Stop Cuts=",
    )

    @staticmethod
    def _iter_storage_area_blocks(lines: List[str]):
        """Yield (start_idx, end_idx, block_lines) for each storage area block."""
        i = 0
        while i < len(lines):
            if lines[i].startswith("Storage Area="):
                start_idx = i
                end_idx = i + 1
                while end_idx < len(lines):
                    if any(
                        lines[end_idx].startswith(term)
                        for term in GeomStorage._BLOCK_TERMINATORS
                    ):
                        break
                    end_idx += 1
                yield start_idx, end_idx, lines[start_idx:end_idx]
                i = end_idx
                continue
            i += 1

    @staticmethod
    def _find_storage_area_block(lines: List[str], storage_name: str):
        """Return (start_idx, end_idx, block_lines) for a named storage area."""
        for start_idx, end_idx, block_lines in GeomStorage._iter_storage_area_blocks(lines):
            if GeomStorage._extract_storage_area_name(block_lines[0]) == storage_name:
                return start_idx, end_idx, block_lines
        return None

    @staticmethod
    @log_call
    def delete_storage_areas(geom_file: Union[str, Path], names: Sequence[str]) -> Path:
        """Remove disconnected storage area blocks from a geometry file.

        Remove geometry references first. Every check runs before anything is
        written, and the method raises when any of these still names a
        requested area:

        - a geometry record: reach-end direct interface, BC line, reference
          line or point, IC point, lateral weir (``Lateral Weir End=``), or an
          SA/2D connection. Geometries with pump stations are refused.
        - an unsteady flow file referenced by a plan beside the geometry that
          uses it: a ``Boundary Location=`` whose storage area field names the
          area (remove it with :meth:`RasUnsteady.delete_boundary`), an
          ``Initial Storage Elev=`` record (rewrite the table without it with
          :meth:`RasUnsteady.set_initial_conditions`), or an
          ``Elev Controlled Gate Stage Diff=`` reference location.

        ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` text is never read as
        records; an unterminated description raises before writing. Plan and
        unsteady files are not edited. The geometry is rewritten with CRLF line
        endings, so an LF or mixed-ending file comes back as CRLF; every other
        line keeps its text. The written file must equal the expected lines
        exactly, or the original is restored and ``IOError`` is raised.
        Reinitialize any loaded project to refresh its geometry metadata.

        Args:
            geom_file: Plain-text geometry file to update in place.
            names: Unique storage area names. Each area must have an explicit non-2D flag.

        Returns:
            Path to the backup of the geometry before this edit.

        Raises:
            ValueError: An area is missing, ambiguous, referenced, or lacks the required
                flag; a description is unterminated; or the geometry has pump stations.
            IOError: The written geometry differs from the expected lines (the
                original is restored).
        """
        from .GeomLateral import GeomLateral
        from ._node_delete import visible_records, write_geometry_exactly

        if isinstance(names, str) or not names or any(
            not isinstance(name, str) or not name.strip() for name in names
        ):
            raise ValueError("Supply nonempty storage area names as a sequence of strings")
        requested = set(names)
        if len(requested) != len(names):
            raise ValueError("Supply unique storage area names")

        path = Path(geom_file)
        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            lines = stream.readlines()
        # Description text is never read as records (it is blanked, indices kept).
        visible = visible_records(lines, path)
        selected = {}
        for start, end, block in GeomStorage._iter_storage_area_blocks(visible):
            name = GeomStorage._extract_storage_area_name(block[0])
            if name not in requested:
                continue
            if name in selected:
                raise ValueError(f"Multiple storage area blocks named {name}")
            end = next(
                (i for i in range(start + 1, end)
                 if visible[i].startswith(GeomLateral.CONNECTION_BLOCK_TERMINATORS)),
                end,
            )
            flags = [GeomParser.extract_keyword_value(line, "Storage Area Is2D")
                     for line in visible[start + 1:end] if line.startswith("Storage Area Is2D=")]
            if flags != ["0"]:
                raise ValueError(f"Storage area {name} must be explicitly non-2D")
            selected[name] = start, end
        if missing := requested.difference(selected):
            raise ValueError(f"Storage area(s) absent: {sorted(missing)}")

        GeomStorage._raise_if_storage_areas_referenced(visible, path, requested)
        GeomStorage._raise_if_flow_files_reference_areas(
            GeomLateral._plans_for_geometry(path), requested, "storage area(s)"
        )

        for start, end in sorted(selected.values(), reverse=True):
            del lines[start:end]
        return write_geometry_exactly(path, lines)

    # Geometry records whose first field names a storage or 2D flow area.
    _STORAGE_AREA_REFERENCE_KEYS = (
        "Reach Upstream Storage Area", "Reach Downstream Storage Area",
        "BC Line Storage Area", "Reference Line Storage Area", "Reference Point Storage Area",
        "IC Point Storage Area",
    )

    # Connection records that name the areas a connection joins.
    _CONNECTION_ENDPOINT_KEYS = (
        "From Storage Area", "To Storage Area", "From 2D Area", "To 2D Area",
        "Connection Up SA", "Connection Dn SA",
    )

    @staticmethod
    def _raise_if_storage_areas_referenced(lines: List[str], path: Path, requested: set) -> None:
        """Raise when another geometry record still names a requested area.

        Pass ``lines`` through ``_node_delete.visible_records`` first so that
        description text is not read as records. Connection endpoints are read
        from these lines directly, independent of where a connection block ends.
        """
        for line in lines:
            key, separator, _ = line.partition("=")
            if not separator:
                continue
            if key == "Pump Station":
                raise ValueError("Storage area deletion requires a geometry without pump stations")
            if key in GeomStorage._STORAGE_AREA_REFERENCE_KEYS or key == "Lateral Weir End":
                values = GeomParser.extract_comma_list(line, key)
                references = values[3:4] if key == "Lateral Weir End" else values[:1]
                if match := requested.intersection(references):
                    raise ValueError(f"Storage area(s) {sorted(match)} still referenced by {key}")
            elif key in GeomStorage._CONNECTION_ENDPOINT_KEYS:
                endpoint = GeomParser.extract_keyword_value(line, key).strip()
                if endpoint in requested:
                    raise ValueError(
                        f"Storage area(s) {[endpoint]} still referenced by an SA/2D connection"
                    )

    # Unsteady flow records that name a storage or 2D flow area, with the comma
    # field positions that hold the name (as written in the HEC-RAS examples).
    _AREA_FLOW_REFERENCE_FIELDS = {
        "Boundary Location": (5,),
        "Initial Storage Elev": (0,),
        "Elev Controlled Gate Stage Diff": (5, 9),
    }

    @staticmethod
    def _raise_if_flow_files_reference_areas(plans: List[tuple], requested: set, noun: str) -> None:
        """Raise when an unsteady flow file of these plans names a requested area.

        ``plans`` is ``GeomLateral._plans_for_geometry`` output; unsteady files
        missing on disk are skipped.
        """
        from .GeomLateral import GeomLateral

        references = []
        for unsteady in sorted({u for _, u in plans if u is not None and u.is_file()}):
            for number, text in enumerate(GeomLateral._read_model_lines(unsteady)[1], 1):
                key, separator, payload = text.partition("=")
                positions = GeomStorage._AREA_FLOW_REFERENCE_FIELDS.get(key)
                if not separator or positions is None:
                    continue
                parts = [part.replace("\x00", "").strip() for part in payload.split(",")]
                if requested.intersection(parts[i] for i in positions if i < len(parts)):
                    references.append(f"{unsteady.name} line {number}: {key}")
        if references:
            raise ValueError(
                f"Unsteady flow records reference {noun} {sorted(requested)}: "
                f"{'; '.join(references)}. Remove them with RasUnsteady.delete_boundary or "
                "RasUnsteady.set_initial_conditions before deleting the areas."
            )

    @staticmethod
    def _validate_2d_flow_area_block(block: List[str], name: str) -> None:
        """Raise unless every keyed line of a 2D flow area block is area grammar."""
        for line in block[1:]:
            text = line.rstrip("\r\n")
            if not text.strip() or text[:1] in " -.0123456789":
                continue  # blank separator or fixed-width coordinate row
            if text.startswith(("Storage Area", "2D ")):
                continue
            raise ValueError(
                f"2D flow area {name} is followed by unrecognized record {text[:60]!r}; "
                "refusing to infer the block extent"
            )

    # Per-area records HEC-RAS writes inside a plan's ``UNET D2 Name=`` section
    # that RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS does not model (iterative solver,
    # turbulence and advanced convergence settings in the HEC-RAS example plans).
    _PLAN_2D_AREA_EXTRA_KEYS = frozenset({
        "UNET D2 Minimum Iterations",
        "UNET D2 Maximum Iterations",
        "UNET D2 Restart Number",
        "UNET D2 Relaxation Coeff",
        "UNET D2 SOR Precondition Iterations",
        "UNET D2 ILUT Maximum Fill",
        "UNET D2 ILUT Tolerance",
        "UNET D2 Convergence Tolerance",
        "UNET D2 Turbulence Formulation",
        "UNET D2 Advanced Convergence",
        "UNET D2 WS Max Tol",
        "UNET D2 WS RMS Tol",
        "UNET D2 WS Stall Tol",
    })
    # Plan-level records that may follow the last area's section.
    _PLAN_2D_SECTION_FOLLOWERS = ("UNET D1D2 ", "PS ")

    @staticmethod
    def _plan_2d_area_spans(
        texts: List[str], requested: set, source: Union[str, Path] = "plan file",
    ) -> List[tuple]:
        """Return ``(start, end, name)`` for plan ``UNET D2 Name=`` sections of requested areas.

        A section is the name line and every following ``UNET D2`` record up
        to the next ``UNET D2 Name=`` line. It must end there, at the end of
        the file, or at a ``UNET D1D2``/``PS`` plan record. A ``UNET D2`` key
        outside the known per-area set, or any other record before the section
        ends, raises ``ValueError`` naming ``source`` and the line, so no part
        of a deleted section can be left behind.
        """
        from ..RasPlan import RasPlan

        known = {
            meta["plan_key"] for meta in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.values()
        } | GeomStorage._PLAN_2D_AREA_EXTRA_KEYS
        label = Path(source).name if isinstance(source, Path) else source
        spans = []
        for index, text in enumerate(texts):
            key, value = RasPlan._split_plan_key_value(text)
            if key != "UNET D2 Name" or value not in requested:
                continue
            end = index + 1
            while end < len(texts):
                key = RasPlan._split_plan_key_value(texts[end])[0] or ""
                if key == "UNET D2 Name":
                    break
                if key.startswith("UNET D2 ") and key in known:
                    end += 1
                    continue
                if key.startswith(GeomStorage._PLAN_2D_SECTION_FOLLOWERS):
                    break
                raise ValueError(
                    f"{label} line {end + 1}: unrecognized record {texts[end][:60]!r} in the "
                    f"'UNET D2 Name={value}' section; refusing to infer the section extent"
                )
            spans.append((index, end, value))
        return spans

    @staticmethod
    def _breakline_records(lines: List[str]) -> List[tuple]:
        """Return ``(start, end, name, LineString)`` for every breakline block."""
        from shapely.geometry import LineString

        texts = [line.rstrip("\r\n") for line in lines]
        records = []
        for start, end in GeomStorage._breakline_block_ranges(lines):
            name = GeomParser.extract_keyword_value(texts[start], "BreakLine Name").strip()
            polyline = next(
                i for i in range(start + 1, end) if texts[i].startswith("BreakLine Polyline=")
            )
            count = int(GeomParser.extract_keyword_value(texts[polyline], "BreakLine Polyline"))
            coords, _ = GeomStorage._read_2d_text_coordinates(
                texts, polyline + 1, count, f"Breakline {name!r}",
            )
            records.append((start, end, name, LineString(coords) if len(set(coords)) > 1 else None))
        return records

    @staticmethod
    @log_call
    def delete_2d_flow_areas(
        geom_file: Union[str, Path],
        names: Sequence[str],
        *,
        delete_breaklines: bool = False,
    ) -> Path:
        """Remove 2D flow area blocks (perimeter, computation points, settings).

        Use :meth:`delete_storage_areas` for storage areas without
        ``Storage Area Is2D=-1``. The removed block runs from the
        ``Storage Area=`` header through its perimeter, 2D computation points
        and 2D settings to the next top-level record; every keyed line in it
        must be a ``Storage Area`` or ``2D`` record, otherwise the method
        raises without writing.

        References are checked before anything is written. The method raises
        when any of these still names a requested area:

        - a geometry record: reach-end direct interface
          (``Reach Upstream/Downstream Storage Area=``), BC line, reference
          line or point, IC point, lateral weir (``Lateral Weir End=``), or an
          SA/2D connection. Geometries with pump stations are refused, as in
          :meth:`delete_storage_areas`. Remove these first with
          :meth:`GeomLateral.delete_lateral_structures`,
          :meth:`GeomLateral.delete_connection` or
          :meth:`GeomBcLines.delete_bc_line`.
        - an unsteady flow file referenced by a plan that uses this geometry:
          a ``Boundary Location=`` whose storage/2D area field names the area
          (remove it with :meth:`RasUnsteady.delete_boundary`) or an
          ``Initial Storage Elev=`` record (rewrite the table without it with
          :meth:`RasUnsteady.set_initial_conditions`).
        - a breakline that intersects a requested area's perimeter, unless
          ``delete_breaklines`` is True. Breakline text names no area, so
          intersection with the perimeter decides membership. A breakline that
          also intersects a remaining 2D flow area is always refused.

        After the geometry write succeeds and is rechecked, the method removes
        the per-area ``UNET D2 Name=`` option sections for the removed areas
        from plans beside the geometry that use it. A section runs from its
        ``UNET D2 Name=`` line over every following ``UNET D2`` record to the
        next area, the end of the file or a ``UNET D1D2``/``PS`` record. A
        record there that is not a known per-area option raises, naming the
        plan file and line, before anything is written. Plan bytes outside
        those sections are preserved, and each edited plan receives a unique
        ``.bak`` backup. If a plan write fails, every plan already written and
        the geometry are restored from their backups, which are kept. The
        project file and ``.rasmap`` are not edited.

        ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` text is never read as
        records; an unterminated description raises before writing. The
        geometry is rewritten with CRLF line endings, so an LF or mixed-ending
        file comes back as CRLF; every other line keeps its text. The written
        file must equal the expected lines exactly, or it is restored from
        the backup and ``IOError`` is raised.

        Reinitialize any loaded project to refresh its geometry metadata, and
        preprocess the geometry again before computing: the geometry HDF still
        holds the removed areas' mesh.

        Args:
            geom_file: Plain-text geometry file to update in place.
            names: Unique 2D flow area names.
            delete_breaklines: Also remove breaklines that intersect only the
                requested areas.

        Returns:
            Path to the backup of the geometry before this edit.

        Raises:
            ValueError: An area is missing, ambiguous, not 2D, malformed,
                referenced, or has breaklines that are not removed; a
                description is unterminated; or a plan option section holds an
                unrecognized record.
            IOError: The written geometry differs from the expected lines (it
                is restored from the backup).

        Example:
            >>> GeomStorage.delete_2d_flow_areas("BaldEagleDamBrk.g06", ["193", "194"])
        """
        from .GeomLateral import GeomLateral
        from .._ras_text import _replace_ras_bytes
        from ._node_delete import visible_records, write_geometry_exactly

        if isinstance(names, str) or not names or any(
            not isinstance(name, str) or not name.strip() for name in names
        ):
            raise ValueError("Supply nonempty 2D flow area names as a sequence of strings")
        requested = set(names)
        if len(requested) != len(names):
            raise ValueError("Supply unique 2D flow area names")

        path = Path(geom_file)
        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            lines = stream.readlines()

        def locate(current: List[str]) -> dict:
            selected = {}
            for start, end, block in GeomStorage._iter_storage_area_blocks(current):
                name = GeomStorage._extract_storage_area_name(block[0])
                if name not in requested:
                    continue
                if name in selected:
                    raise ValueError(f"Multiple storage area blocks named {name}")
                end = next(
                    (i for i in range(start + 1, end)
                     if current[i].startswith(GeomLateral.CONNECTION_BLOCK_TERMINATORS)),
                    end,
                )
                flags = [GeomParser.extract_keyword_value(line, "Storage Area Is2D")
                         for line in current[start + 1:end]
                         if line.startswith("Storage Area Is2D=")]
                if flags != ["-1"]:
                    raise ValueError(
                        f"Storage area {name} is not a 2D flow area (Storage Area Is2D=-1); "
                        "use GeomStorage.delete_storage_areas"
                    )
                GeomStorage._validate_2d_flow_area_block(current[start:end], name)
                selected[name] = start, end
            return selected

        # Description text is never read as records (it is blanked, indices kept).
        visible = visible_records(lines, path)
        selected = locate(visible)
        if missing := requested.difference(selected):
            raise ValueError(f"2D flow area(s) absent: {sorted(missing)}")

        GeomStorage._raise_if_storage_areas_referenced(visible, path, requested)

        # Breaklines name no area: assign them by intersection with perimeters.
        removed_ranges = list(selected.values())
        breakline_records = GeomStorage._breakline_records(visible)
        if breakline_records:
            import shapely

            polygons = GeomStorage.get_storage_area_polygons(path, exclude_2d=False)
            polygons = polygons[polygons["is_2d"]]
            removed_shapes = [shapely.make_valid(g) for g in
                              polygons.loc[polygons["Name"].isin(requested), "geometry"]]
            kept_shapes = [shapely.make_valid(g) for g in
                           polygons.loc[~polygons["Name"].isin(requested), "geometry"]]
            owned, shared = [], []
            for start, end, name, line in breakline_records:
                if line is None or not any(line.intersects(s) for s in removed_shapes):
                    continue
                if any(line.intersects(s) for s in kept_shapes):
                    shared.append(name)
                else:
                    owned.append((start, end, name))
            if shared:
                raise ValueError(
                    f"Breakline(s) {shared} intersect a requested and a remaining 2D flow area; "
                    "edit them with GeomStorage.set_breaklines first"
                )
            if owned and not delete_breaklines:
                raise ValueError(
                    f"Breakline(s) {[name for _, _, name in owned]} lie in the requested 2D "
                    "flow area(s); pass delete_breaklines=True to remove them"
                )
            removed_ranges.extend((start, end) for start, end, _ in owned)

        plans = GeomLateral._plans_for_geometry(path)
        GeomStorage._raise_if_flow_files_reference_areas(plans, requested, "2D flow area(s)")

        plan_edits = []
        for plan_path, _ in plans:
            raw_lines, texts = GeomLateral._read_model_lines(plan_path)
            spans = GeomStorage._plan_2d_area_spans(texts, requested, plan_path)
            if spans:
                for start, end, _ in sorted(spans, reverse=True):
                    del raw_lines[start:end]
                plan_edits.append((plan_path, b"".join(raw_lines), len(spans)))

        for start, end in sorted(removed_ranges, reverse=True):
            del lines[start:end]
        backup = write_geometry_exactly(path, lines)

        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            remaining = locate(visible_records(stream.readlines(), path))
        if remaining:
            GeomParser.rollback_geometry(path, backup)
            raise IOError(f"Geometry write did not remove 2D flow area(s) {sorted(remaining)}")

        written = []
        try:
            for plan_path, data, count in plan_edits:
                plan_backup = GeomParser.create_backup(plan_path)
                _replace_ras_bytes(plan_path, data)
                written.append((plan_path, plan_backup))
                logger.info(
                    "Removed %d 2D flow area option section(s) from %s (backup %s)",
                    count, plan_path.name, plan_backup.name,
                )
        except Exception:
            for plan_path, plan_backup in written:
                _replace_ras_bytes(plan_path, plan_backup.read_bytes())
            GeomParser.rollback_geometry(path, backup)
            raise
        return backup

    @staticmethod
    def _find_section_end(block_lines: List[str], keyword_idx: int) -> int:
        """Return the exclusive end index for a fixed-width data section."""
        end_idx = keyword_idx + 1
        while end_idx < len(block_lines):
            if '=' in block_lines[end_idx]:
                break
            end_idx += 1
        return end_idx

    @staticmethod
    def _inspect_storage_area_block(block_lines: List[str]) -> dict:
        """Collect key indices and parsed settings for a storage area block."""
        info = {
            'header': GeomStorage._extract_storage_area_header(block_lines[0]),
            'surface_line_idx': None,
            'surface_line_end': None,
            'type_line_idx': None,
            'area_line_idx': None,
            'min_elev_line_idx': None,
            'is2d_line_idx': None,
            'point_generation_idx': None,
            'point_generation_data': None,
            'points_idx': None,
            'points_end': None,
            'points_time_idx': None,
            'settings_start': None,
            'settings_end': None,
            'is_2d': False,
            'settings': dict(GeomStorage._DEFAULT_2D_SETTINGS),
        }
        info['settings']['point_generation_data'] = None

        for idx, line in enumerate(block_lines):
            if line.startswith("Storage Area Surface Line="):
                info['surface_line_idx'] = idx
                info['surface_line_end'] = GeomStorage._find_section_end(block_lines, idx)
            elif line.startswith("Storage Area Type="):
                info['type_line_idx'] = idx
            elif line.startswith("Storage Area Area="):
                info['area_line_idx'] = idx
            elif line.startswith("Storage Area Min Elev="):
                info['min_elev_line_idx'] = idx
            elif line.startswith("Storage Area Is2D="):
                info['is2d_line_idx'] = idx
                is2d_str = GeomParser.extract_keyword_value(line, "Storage Area Is2D")
                try:
                    info['is_2d'] = int(is2d_str.strip()) == -1
                except ValueError:
                    info['is_2d'] = False
            elif line.startswith("Storage Area Point Generation Data="):
                info['point_generation_idx'] = idx
                info['point_generation_data'] = GeomParser.extract_keyword_value(
                    line, "Storage Area Point Generation Data"
                )
                info['settings']['point_generation_data'] = info['point_generation_data']
            elif line.startswith("Storage Area 2D Points="):
                info['points_idx'] = idx
                info['points_end'] = GeomStorage._find_section_end(block_lines, idx)
            elif line.startswith("Storage Area 2D PointsPerimeterTime="):
                info['points_time_idx'] = idx
            else:
                matched_setting = False
                for keyword, column in GeomStorage._SETTINGS_KEYWORDS.items():
                    if line.startswith(keyword + '='):
                        val_str = GeomParser.extract_keyword_value(line, keyword)
                        try:
                            info['settings'][column] = float(val_str.strip())
                        except ValueError:
                            pass
                        matched_setting = True
                        break

                if matched_setting:
                    continue

                for keyword, column in GeomStorage._BOOLEAN_KEYWORDS.items():
                    if line.startswith(keyword + '='):
                        val_str = GeomParser.extract_keyword_value(line, keyword)
                        try:
                            info['settings'][column] = int(val_str.strip()) == -1
                        except ValueError:
                            pass
                        break

        setting_prefixes = tuple(
            f"{keyword}=" for keyword in (
                list(GeomStorage._SETTINGS_KEYWORDS.keys()) +
                list(GeomStorage._BOOLEAN_KEYWORDS.keys())
            )
        )

        for idx, line in enumerate(block_lines):
            if line.startswith(setting_prefixes):
                info['settings_start'] = idx
                break

        if info['settings_start'] is not None:
            end_idx = info['settings_start']
            while end_idx < len(block_lines):
                stripped = block_lines[end_idx].strip()
                if not stripped:
                    break
                if block_lines[end_idx].startswith(setting_prefixes):
                    end_idx += 1
                    continue
                break
            info['settings_end'] = end_idx

        return info

    @staticmethod
    def _format_storage_area_header(
        name: str,
        centroid_x: float,
        centroid_y: float,
        raw_header_line: Optional[str] = None,
    ) -> str:
        """Format a Storage Area= header line with centroid coordinates.

        When raw_header_line is provided, preserves the original header text
        verbatim (keeping original centroid formatting and name padding).
        """
        if raw_header_line is not None:
            return raw_header_line if raw_header_line.endswith('\n') else raw_header_line + '\n'
        return f"Storage Area={name},{centroid_x:.7f},{centroid_y:.7f}\n"

    @staticmethod
    def _max_precision_for_field(value: float, column_width: int) -> int:
        """Compute the max decimal places that fit a value in a fixed-width field.

        Uses a fit loop: starts from an arithmetic estimate and decrements
        until the formatted string actually fits, handling rounding carry
        (e.g. 99.9999… rounding to 100).
        """
        sign_chars = 1 if value < 0 else 0
        integer_part = int(abs(value))
        int_digits = max(1, len(str(integer_part)))
        overhead = sign_chars + int_digits + 1
        prec = max(0, column_width - overhead)

        while prec > 0:
            formatted = f"{value:{column_width}.{prec}f}"
            if len(formatted) <= column_width:
                return prec
            prec -= 1

        return 0

    @staticmethod
    def _format_surface_line_lines(
        coords: List[tuple[float, float]],
        *,
        trailing_padding: str = "",
    ) -> List[str]:
        """Format perimeter XY pairs in HEC-RAS fixed-width surface line form.

        Uses adaptive precision: each value gets the maximum decimal places
        that fit within the 16-character field width, preserving more
        significant digits than a fixed 7-decimal approach.
        """
        col_w = GeomStorage.SURFACE_LINE_COLUMN
        vpl = GeomStorage.SURFACE_LINE_VALUES_PER_LINE
        lines = []
        flat_values = []
        for x_coord, y_coord in coords:
            flat_values.extend([x_coord, y_coord])

        for i in range(0, len(flat_values), vpl):
            row_values = flat_values[i:i + vpl]
            parts = []
            for val in row_values:
                prec = GeomStorage._max_precision_for_field(val, col_w)
                parts.append(f"{val:{col_w}.{prec}f}")
            lines.append("".join(parts) + trailing_padding + "\n")

        return lines

    @staticmethod
    def _current_timestamp() -> str:
        """Return a HEC-RAS style timestamp string for perimeter edits."""
        return datetime.now().strftime("%d%b%Y %H:%M:%S")

    @staticmethod
    def _normalize_perimeter_coords(
        coordinates: Optional[Sequence[Sequence[float]]] = None,
        geometry=None,
    ) -> List[tuple[float, float]]:
        """Normalize coordinate or shapely polygon input into a closed XY ring."""
        if coordinates is None and geometry is None:
            raise ValueError("Provide polygon coordinates or a shapely geometry")
        if coordinates is not None and geometry is not None:
            raise ValueError("Provide either coordinates or geometry, not both")

        if geometry is not None:
            geom_type = getattr(geometry, "geom_type", None)
            if geom_type == "Polygon":
                hole_count = len(geometry.interiors)
                if hole_count:
                    logger.warning(
                        "2D flow area perimeter uses the polygon exterior only; "
                        "%d interior ring(s) (hole(s)) are ignored and not "
                        "written as excluded areas.",
                        hole_count,
                    )
                raw_coords = list(geometry.exterior.coords)
            elif geom_type == "LinearRing":
                raw_coords = list(geometry.coords)
            else:
                raise ValueError(
                    f"Unsupported geometry type for 2D flow area perimeter: {geom_type}"
                )
        else:
            raw_coords = list(coordinates)

        normalized = []
        for pair in raw_coords:
            if len(pair) < 2:
                raise ValueError("Each perimeter coordinate must contain at least x and y values")
            normalized.append((float(pair[0]), float(pair[1])))

        if len(normalized) < 3:
            raise ValueError("At least three perimeter vertices are required")

        if normalized[0] != normalized[-1]:
            normalized.append(normalized[0])

        unique_vertices = {(x_coord, y_coord) for x_coord, y_coord in normalized[:-1]}
        if len(unique_vertices) < 3:
            raise ValueError("2D flow area perimeter must contain at least three unique vertices")

        return normalized

    @staticmethod
    def _polygon_centroid(coords: List[tuple[float, float]]) -> tuple[float, float]:
        """Compute polygon centroid from a closed XY ring."""
        if coords[0] != coords[-1]:
            raise ValueError("Polygon centroid requires a closed coordinate ring")

        twice_area = 0.0
        centroid_x = 0.0
        centroid_y = 0.0

        for (x0, y0), (x1, y1) in zip(coords[:-1], coords[1:]):
            cross = x0 * y1 - x1 * y0
            twice_area += cross
            centroid_x += (x0 + x1) * cross
            centroid_y += (y0 + y1) * cross

        if abs(twice_area) < 1e-12:
            xs = [x_coord for x_coord, _ in coords[:-1]]
            ys = [y_coord for _, y_coord in coords[:-1]]
            return sum(xs) / len(xs), sum(ys) / len(ys)

        area = twice_area / 2.0
        return centroid_x / (6.0 * area), centroid_y / (6.0 * area)

    @staticmethod
    @log_call
    def plan_2d_flow_area_perimeter(
        coordinates: Optional[Sequence[Sequence[float]]] = None, geometry=None
    ) -> dict:
        """Plan a closed native ring without mutation, in source horizontal units.

        Removes adjacent vertices whose serialized XY pairs are identical or
        within the existing native near-duplicate tolerance (1e-6 horizontal
        units). Comparison uses the last retained vertex, preventing chained
        removal from accumulating displacement. Other close vertices remain.
        Returns coordinates, original removed indexes, ring hashes, tolerance,
        boundary displacement and area change for recorded authoring. Records
        source validity; requires a valid authored polygon and at least three
        retained vertices. A numeric closing overlap can itself be repaired.
        No CRS conversion or general simplification is performed.
        """
        from shapely.geometry import Polygon
        from .GeomMesh import PERIMETER_NEAR_DUPLICATE_TOL

        coords = GeomStorage._normalize_perimeter_coords(coordinates, geometry)
        def key(point):
            return tuple(
                f"{v:.{GeomStorage._max_precision_for_field(v, GeomStorage.SURFACE_LINE_COLUMN)}f}"
                for v in point
            )
        def serialized(point):
            return tuple(float(value) for value in key(point))

        def near(a, b):
            return math.dist(serialized(a), serialized(b)) <= PERIMETER_NEAR_DUPLICATE_TOL

        kept, kept_indexes, removed = [], [], []
        near_removed = False
        for index, point in enumerate(coords[:-1]):
            if kept and near(point, kept[-1]):
                near_removed |= key(point) != key(kept[-1])
                removed.append(index)
            else:
                kept.append(point)
                kept_indexes.append(index)
        while len(kept) > 1 and near(kept[-1], kept[0]):
            near_removed |= key(kept[-1]) != key(kept[0])
            removed.append(kept_indexes.pop())
            kept.pop()
        if len({key(p) for p in kept}) < 3:
            raise ValueError("2D flow area perimeter needs three distinct serialized vertices")
        source = Polygon(coords)
        authored = Polygon([serialized(point) for point in kept])
        if not authored.is_valid or source.is_empty or authored.is_empty:
            raise ValueError("2D flow area perimeter normalization requires valid polygons")
        displacement = source.boundary.hausdorff_distance(authored.boundary)
        # Field rounding is measured separately from adjacent-vertex removal;
        # no chain may turn this numerical repair into general simplification.
        removal = source.boundary.hausdorff_distance(Polygon(kept).boundary)
        if removal > PERIMETER_NEAR_DUPLICATE_TOL:
            raise ValueError("2D flow area perimeter repair exceeds near-duplicate tolerance")
        return {
            'coordinates': kept + [kept[0]],
            'source_vertex_count': len(coords) - 1,
            'authored_vertex_count': len(kept),
            'removed_adjacent_vertex_indexes': sorted(removed),
            'serialization': 'adaptive_precision_16_character_xy_fields',
            'reason_code': ('ADJACENT_NEAR_DUPLICATE_PERIMETER' if near_removed else
                            'ADJACENT_SERIALIZED_PERIMETER_DUPLICATE' if removed else None),
            'near_duplicate_tolerance': PERIMETER_NEAR_DUPLICATE_TOL,
            'source_ring_wkb_sha256': hashlib.sha256(source.wkb).hexdigest(),
            'authored_ring_wkb_sha256': hashlib.sha256(authored.wkb).hexdigest(),
            'boundary_displacement': displacement,
            'removal_boundary_displacement': removal,
            'area_change': authored.area - source.area,
            'source_valid': bool(source.is_valid),
            'authored_valid': True,
        }

    @staticmethod
    def _format_scalar_value(value) -> str:
        """Format numeric/text values for keyword lines without forcing decimals."""
        if value is None:
            return ""
        if isinstance(value, bool):
            return "-1" if value else "0"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            return f"{value:g}"
        return str(value).strip()

    @staticmethod
    def _normalize_point_generation_data(point_generation_data) -> Optional[str]:
        """Normalize point-generation settings to the 4-field raw HEC-RAS string."""
        if point_generation_data is None:
            return None

        if isinstance(point_generation_data, str):
            parts = [part.strip() for part in point_generation_data.split(',')]
        elif isinstance(point_generation_data, Sequence):
            parts = [
                "" if value is None else GeomStorage._format_scalar_value(value)
                for value in point_generation_data
            ]
        else:
            raise TypeError(
                "point_generation_data must be a comma-delimited string or a sequence"
            )

        if len(parts) > 4:
            raise ValueError("point_generation_data may contain at most four values")

        parts.extend([""] * (4 - len(parts)))
        return ",".join(parts[:4])

    @staticmethod
    def _point_generation_data_matches(requested: str, existing: Optional[str]) -> bool:
        """Compare spacing fields without changing equivalent source formatting."""
        if existing is None:
            return False
        try:
            existing = GeomStorage._normalize_point_generation_data(existing)
            return all(
                left == right or (
                    bool(left) and bool(right) and Decimal(left) == Decimal(right)
                )
                for left, right in zip(requested.split(','), existing.split(','))
            )
        except (ValueError, InvalidOperation):
            return requested == existing

    @staticmethod
    def _build_2d_settings_lines(settings: dict) -> List[str]:
        """Render settings dict values into canonical 2D flow area keyword lines."""
        lines = []

        for keyword, column in GeomStorage._SETTINGS_KEYWORDS.items():
            value = settings.get(column)
            if value is None or pd.isna(value):
                continue
            lines.append(f"{keyword}={GeomStorage._format_scalar_value(value)}\n")

        for keyword, column in GeomStorage._BOOLEAN_KEYWORDS.items():
            if settings.get(column):
                lines.append(f"{keyword}=-1\n")

        return lines

    @staticmethod
    def _extract_block_keyword_value(
        block_lines: List[str],
        line_idx: Optional[int],
        keyword: str,
        default: str = "",
    ) -> str:
        """Read a keyword value from a block line when present."""
        if line_idx is None:
            return default
        value = GeomParser.extract_keyword_value(block_lines[line_idx], keyword)
        return value if value != "" else default

    @staticmethod
    def _parse_surface_line_coords(block_lines: List[str], info: dict) -> List[tuple[float, float]]:
        """Parse Storage Area Surface Line XY rows from a storage area block."""
        if info['surface_line_idx'] is None or info['surface_line_end'] is None:
            raise ValueError("Storage area block is missing a surface line section")

        values = []
        for line in block_lines[info['surface_line_idx'] + 1:info['surface_line_end']]:
            values.extend(
                GeomParser.parse_fixed_width(line, GeomStorage.SURFACE_LINE_COLUMN)
            )

        if len(values) % 2 != 0:
            raise ValueError("Surface line section contains an odd number of coordinate values")

        coords = []
        for idx in range(0, len(values), 2):
            coords.append((values[idx], values[idx + 1]))

        if len(coords) < 3:
            raise ValueError("Surface line section must contain at least three vertices")

        return coords

    @staticmethod
    def _storage_area_tail_start(info: dict, block_length: int) -> int:
        """Return the first line after the managed 2D flow area section."""
        if info['settings_end'] is not None:
            return info['settings_end']

        candidates = [
            info['points_time_idx'] + 1 if info['points_time_idx'] is not None else None,
            info['points_end'],
            info['points_idx'] + 1 if info['points_idx'] is not None else None,
            info['point_generation_idx'] + 1 if info['point_generation_idx'] is not None else None,
            info['is2d_line_idx'] + 1 if info['is2d_line_idx'] is not None else None,
            info['min_elev_line_idx'] + 1 if info['min_elev_line_idx'] is not None else None,
            info['area_line_idx'] + 1 if info['area_line_idx'] is not None else None,
            info['type_line_idx'] + 1 if info['type_line_idx'] is not None else None,
            info['surface_line_end'],
            info['surface_line_idx'] + 1 if info['surface_line_idx'] is not None else None,
        ]

        valid = [candidate for candidate in candidates if candidate is not None]
        if not valid:
            return min(block_length, 1)

        return min(block_length, max(valid))

    @staticmethod
    def _storage_area_insert_index(lines: List[str]) -> int:
        """Choose an insertion point for a new storage area block."""
        last_storage_end = None
        for _, end_idx, _ in GeomStorage._iter_storage_area_blocks(lines):
            last_storage_end = end_idx

        if last_storage_end is not None:
            return last_storage_end

        for idx, line in enumerate(lines):
            if line.startswith("River Reach="):
                return idx

        return len(lines)

    @staticmethod
    def _build_2d_flow_area_block(
        flow_area_name: str,
        coords: List[tuple[float, float]],
        settings: dict,
        *,
        centroid_x: float,
        centroid_y: float,
        raw_header_line: Optional[str] = None,
        type_value: str = "0",
        area_value: str = "",
        min_elev_value: str = "",
        prefix_lines: Optional[List[str]] = None,
        tail_lines: Optional[List[str]] = None,
        existing_points_lines: Optional[List[str]] = None,
        existing_points_time_line: Optional[str] = None,
    ) -> List[str]:
        """Build a canonical storage-area-backed 2D flow area block.

        When existing_points_lines and existing_points_time_line are provided
        (unchanged-perimeter path), the mesh data and timestamp are preserved.
        """
        normalized_settings = dict(GeomStorage._DEFAULT_2D_SETTINGS)
        normalized_settings.update(settings)

        point_generation_data = GeomStorage._normalize_point_generation_data(
            normalized_settings.get('point_generation_data')
        )
        if point_generation_data is None:
            point_generation_data = GeomStorage.DEFAULT_2D_POINT_GENERATION_DATA
        normalized_settings['point_generation_data'] = point_generation_data

        block_lines = [
            GeomStorage._format_storage_area_header(
                flow_area_name, centroid_x, centroid_y,
                raw_header_line=raw_header_line,
            ),
        ]
        if prefix_lines:
            block_lines.extend(prefix_lines)

        block_lines.append(f"Storage Area Surface Line= {len(coords)}\n")
        block_lines.extend(GeomStorage._format_surface_line_lines(coords))
        block_lines.append(f"Storage Area Type= {type_value or '0'}\n")
        block_lines.append(
            f"Storage Area Area={area_value}\n" if area_value else "Storage Area Area=\n"
        )
        block_lines.append(
            f"Storage Area Min Elev={min_elev_value}\n"
            if min_elev_value else
            "Storage Area Min Elev=\n"
        )
        block_lines.append("Storage Area Is2D=-1\n")
        block_lines.append(f"Storage Area Point Generation Data={point_generation_data}\n")

        if existing_points_lines is not None:
            block_lines.extend(existing_points_lines)
        else:
            block_lines.append("Storage Area 2D Points= 0\n")

        if existing_points_time_line is not None:
            time_line = existing_points_time_line
            if not time_line.endswith('\n'):
                time_line += '\n'
            block_lines.append(time_line)
        else:
            block_lines.append(
                f"Storage Area 2D PointsPerimeterTime={GeomStorage._current_timestamp()}\n"
            )

        block_lines.extend(GeomStorage._build_2d_settings_lines(normalized_settings))

        if tail_lines:
            if tail_lines[0].strip():
                block_lines.append("\n")
            block_lines.extend(tail_lines)
        else:
            block_lines.append("\n")

        return block_lines

    @staticmethod
    @log_call
    def get_storage_areas(geom_file: Union[str, Path],
                         exclude_2d: bool = True) -> pd.DataFrame:
        """
        Extract storage area metadata from geometry file.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            exclude_2d (bool): If True, exclude 2D flow areas (default True).
                2D flow areas are identified by having "Storage Area Is2D=" set to -1.

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Name (str): Storage area name
                - NumPoints (int): Number of elevation-volume points
                - MinElev (float): Minimum elevation in storage curve (if available)
                - MaxElev (float): Maximum elevation in storage curve (if available)
                - Is2D (bool): Whether this is a 2D flow area

        Raises:
            FileNotFoundError: If geometry file doesn't exist

        Example:
            >>> # Get only traditional storage areas (exclude 2D)
            >>> storage_df = GeomStorage.get_storage_areas("model.g01", exclude_2d=True)
            >>> print(f"Found {len(storage_df)} storage areas")
            >>>
            >>> # Get all storage areas including 2D flow areas
            >>> all_storage = GeomStorage.get_storage_areas("model.g01", exclude_2d=False)
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            storage_areas = []
            i = 0

            while i < len(lines):
                line = lines[i]

                # Find Storage Area definition
                if line.startswith("Storage Area="):
                    value_str = GeomParser.extract_keyword_value(line, "Storage Area")
                    # Storage Area format: Name,X,Y - extract just the name
                    parts = [p.strip() for p in value_str.split(',')]
                    sa_name = parts[0] if parts else value_str

                    # Look for elevation-volume count and 2D flag
                    num_points = 0
                    min_elev = None
                    max_elev = None
                    is_2d = False

                    # Search until next storage area (surface line data can span many lines)
                    for j in range(i+1, len(lines)):
                        # Stop at next storage area or section
                        if lines[j].startswith("Storage Area=") or lines[j].startswith("River Reach="):
                            break

                        # Check if this is a 2D flow area
                        if lines[j].startswith("Storage Area Is2D="):
                            is2d_str = GeomParser.extract_keyword_value(lines[j], "Storage Area Is2D")
                            try:
                                is_2d = int(is2d_str.strip()) == -1
                            except ValueError:
                                pass

                        # Check for elevation-volume data (two keyword variants exist)
                        elev_vol_keyword = None
                        if lines[j].startswith("Storage Area Elev Volume="):
                            elev_vol_keyword = "Storage Area Elev Volume"
                        elif lines[j].startswith("Storage Area Vol Elev="):
                            elev_vol_keyword = "Storage Area Vol Elev"

                        if elev_vol_keyword:
                            count_str = GeomParser.extract_keyword_value(lines[j], elev_vol_keyword)
                            try:
                                num_points = int(count_str.strip())
                            except ValueError:
                                pass

                            # Parse first and last elevation values
                            if num_points > 0:
                                values = []
                                k = j + 1
                                total_needed = num_points * 2
                                while len(values) < total_needed and k < len(lines):
                                    if '=' in lines[k]:
                                        break
                                    parsed = GeomParser.parse_fixed_width(lines[k], GeomStorage.FIXED_WIDTH_COLUMN)
                                    values.extend(parsed)
                                    k += 1

                                if len(values) >= 2:
                                    # Elevations are at even indices (0, 2, 4, ...)
                                    elevations = values[0::2]
                                    if elevations:
                                        min_elev = elevations[0]
                                        max_elev = elevations[-1] if len(elevations) > 1 else elevations[0]

                    storage_areas.append({
                        'Name': sa_name,
                        'NumPoints': num_points,
                        'MinElev': min_elev,
                        'MaxElev': max_elev,
                        'Is2D': is_2d
                    })

                i += 1

            df = pd.DataFrame(storage_areas)

            # Filter out 2D flow areas if requested
            if exclude_2d and not df.empty and 'Is2D' in df.columns:
                original_count = len(df)
                df = df[~df['Is2D']].reset_index(drop=True)
                if original_count != len(df):
                    logger.debug(f"Excluded {original_count - len(df)} 2D flow areas")

            logger.debug(f"Found {len(df)} storage areas in {geom_file.name}")
            return df

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error reading storage areas: {str(e)}")
            raise IOError(f"Failed to read storage areas: {str(e)}")

    @staticmethod
    @log_call
    def get_elevation_volume(geom_file: Union[str, Path],
                            storage_name: str) -> pd.DataFrame:
        """
        Extract elevation-volume curve for a storage area.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            storage_name (str): Storage area name (case-sensitive)

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Elevation (float): Storage elevation (ft or m)
                - Volume (float): Storage volume at elevation (acre-ft or m³)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If storage area not found

        Example:
            >>> elev_vol = GeomStorage.get_elevation_volume("model.g01", "Reservoir Pool 1")
            >>> print(f"Storage curve has {len(elev_vol)} points")
            >>> print(f"Elevation range: {elev_vol['Elevation'].min():.1f} to {elev_vol['Elevation'].max():.1f}")
            >>> print(f"Max volume: {elev_vol['Volume'].max():,.0f} acre-ft")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the storage area
            sa_idx = None
            for i, line in enumerate(lines):
                if line.startswith("Storage Area="):
                    value_str = GeomParser.extract_keyword_value(line, "Storage Area")
                    # Storage Area format: Name,X,Y - extract just the name
                    parts = [p.strip() for p in value_str.split(',')]
                    sa_name = parts[0] if parts else value_str
                    if sa_name == storage_name:
                        sa_idx = i
                        break

            if sa_idx is None:
                raise ValueError(f"Storage area not found: {storage_name}")

            # Find elevation-volume data (two keyword variants exist)
            # Search until next storage area (surface line data can span many lines)
            for j in range(sa_idx+1, len(lines)):
                # Stop at next storage area
                if lines[j].startswith("Storage Area="):
                    break

                elev_vol_keyword = None
                if lines[j].startswith("Storage Area Elev Volume="):
                    elev_vol_keyword = "Storage Area Elev Volume"
                elif lines[j].startswith("Storage Area Vol Elev="):
                    elev_vol_keyword = "Storage Area Vol Elev"

                if elev_vol_keyword:
                    count_str = GeomParser.extract_keyword_value(lines[j], elev_vol_keyword)
                    count = int(count_str.strip())

                    # Parse elevation-volume pairs
                    total_values = count * 2
                    values = []
                    k = j + 1
                    while len(values) < total_values and k < len(lines):
                        if '=' in lines[k]:
                            break
                        parsed = GeomParser.parse_fixed_width(lines[k], GeomStorage.FIXED_WIDTH_COLUMN)
                        values.extend(parsed)
                        k += 1

                    # Split into elevations and volumes
                    elevations = values[0::2]
                    volumes = values[1::2]

                    df = pd.DataFrame({
                        'Elevation': elevations[:count],
                        'Volume': volumes[:count]
                    })

                    logger.debug(f"Extracted {len(df)} elevation-volume points for {storage_name}")
                    return df

            raise ValueError(f"Elevation-volume data not found for {storage_name}")

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading elevation-volume: {str(e)}")
            raise IOError(f"Failed to read elevation-volume: {str(e)}")

    @staticmethod
    @log_call
    def set_elevation_volume(geom_file: Union[str, Path],
                            storage_name: str,
                            elevations: List[float],
                            volumes: List[float],
                            create_backup: bool = True) -> Path:
        """
        Write elevation-volume curve for a storage area to geometry file.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            storage_name (str): Storage area name (case-sensitive, must exist)
            elevations (List[float]): List of elevation values (must be ascending)
            volumes (List[float]): List of volume values (same length as elevations)
            create_backup (bool): If True, create .bak backup before modification (default True)

        Returns:
            Path: Path to backup file if created, or geometry file path if no backup

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If storage area not found, or if elevations/volumes invalid

        Example:
            >>> # Modify an existing storage curve
            >>> backup = GeomStorage.set_elevation_volume(
            ...     "model.g01", "Reservoir Pool 1",
            ...     elevations=[1200.0, 1210.0, 1220.0, 1230.0],
            ...     volumes=[0.0, 500.0, 1500.0, 3500.0]
            ... )
            >>> print(f"Backup created: {backup}")

            >>> # Modify without backup (not recommended)
            >>> GeomStorage.set_elevation_volume(
            ...     "model.g01", "Reservoir Pool 1",
            ...     elevations=[1200.0, 1220.0],
            ...     volumes=[0.0, 1000.0],
            ...     create_backup=False
            ... )

        Notes:
            - Elevations must be in ascending order
            - Lengths of elevations and volumes must match
            - Creates .bak backup by default (strongly recommended)
            - Supports both "Storage Area Elev Volume=" and "Storage Area Vol Elev=" keywords
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Validate inputs
        if len(elevations) != len(volumes):
            raise ValueError(
                f"Elevations and volumes must have same length: "
                f"{len(elevations)} != {len(volumes)}"
            )

        if len(elevations) < 2:
            raise ValueError("At least 2 elevation-volume points are required")

        # Check elevations are ascending
        for i in range(1, len(elevations)):
            if elevations[i] <= elevations[i-1]:
                raise ValueError(
                    f"Elevations must be strictly ascending: "
                    f"{elevations[i-1]} >= {elevations[i]} at index {i}"
                )

        # Create backup if requested
        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the storage area
            sa_idx = None
            for i, line in enumerate(lines):
                if line.startswith("Storage Area="):
                    value_str = GeomParser.extract_keyword_value(line, "Storage Area")
                    # Storage Area format: Name,X,Y - extract just the name
                    parts = [p.strip() for p in value_str.split(',')]
                    sa_name = parts[0] if parts else value_str
                    if sa_name == storage_name:
                        sa_idx = i
                        break

            if sa_idx is None:
                raise ValueError(f"Storage area not found: {storage_name}")

            # Find the elevation-volume data line and data extent
            elev_vol_line_idx = None
            data_start_idx = None
            data_end_idx = None
            elev_vol_keyword = None

            # Search until next storage area (surface line data can span many lines)
            for j in range(sa_idx + 1, len(lines)):
                # Stop at next storage area
                if lines[j].startswith("Storage Area="):
                    break

                # Check for elevation-volume keyword line
                if lines[j].startswith("Storage Area Elev Volume="):
                    elev_vol_keyword = "Storage Area Elev Volume"
                    elev_vol_line_idx = j
                    data_start_idx = j + 1
                elif lines[j].startswith("Storage Area Vol Elev="):
                    elev_vol_keyword = "Storage Area Vol Elev"
                    elev_vol_line_idx = j
                    data_start_idx = j + 1

                if elev_vol_line_idx is not None and data_start_idx is not None:
                    # Find end of data (next keyword line or next storage area)
                    for k in range(data_start_idx, len(lines)):
                        if '=' in lines[k]:
                            data_end_idx = k
                            break
                    if data_end_idx is None:
                        data_end_idx = len(lines)
                    break

            if elev_vol_line_idx is None:
                raise ValueError(f"Elevation-volume data not found for {storage_name}")

            # Format new data
            # Interleave elevations and volumes: elev1, vol1, elev2, vol2, ...
            interleaved = []
            for elev, vol in zip(elevations, volumes):
                interleaved.append(elev)
                interleaved.append(vol)

            # Format as fixed-width lines
            new_data_lines = GeomParser.format_fixed_width(
                interleaved,
                column_width=GeomStorage.FIXED_WIDTH_COLUMN,
                values_per_line=GeomStorage.VALUES_PER_LINE,
                precision=2
            )

            # Create new keyword line with updated count
            new_keyword_line = f"{elev_vol_keyword}= {len(elevations)} \n"

            # Build modified file content
            new_lines = (
                lines[:elev_vol_line_idx] +
                [new_keyword_line] +
                new_data_lines +
                lines[data_end_idx:]
            )

            # Write modified file
            _write_ras_text(geom_file, "".join(new_lines), encoding="utf-8")

            logger.info(
                f"Updated elevation-volume curve for {storage_name}: "
                f"{len(elevations)} points"
            )

            return backup_path if backup_path else geom_file

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing elevation-volume: {str(e)}")
            raise IOError(f"Failed to write elevation-volume: {str(e)}")

    @staticmethod
    @log_call
    def get_storage_area_polygons(
        geom_file: Union[str, Path],
        exclude_2d: bool = True
    ) -> "GeoDataFrame":
        """
        Extract storage area polygon perimeter geometry from plain text geometry file.

        Parses the ``Storage Area Surface Line= N`` block to build a Shapely
        Polygon from the N 16-char fixed-width XY pairs that follow it.
        The ring is returned as written. If it is a keyhole ring that encodes
        interior holes (excluded areas), a warning names the area and the
        hole count; the holes are not returned as interior rings.

        Parameters:
            geom_file: Path to .g## geometry file
            exclude_2d: If True, exclude 2D flow areas identified by
                ``Storage Area Is2D= -1`` (default True)

        Returns:
            GeoDataFrame with columns:
                - Name (str): Storage area name
                - geometry (Polygon): Perimeter polygon in project CRS
                - centroid_x (float): SA centroid X coordinate
                - centroid_y (float): SA centroid Y coordinate
                - is_2d (bool): Whether this is a 2D flow area

        Raises:
            FileNotFoundError: If geometry file doesn't exist

        Example:
            >>> sa_polygons = GeomStorage.get_storage_area_polygons("model.g01")
            >>> print(f"Found {len(sa_polygons)} storage area polygons")
            >>> for _, row in sa_polygons.iterrows():
            ...     coords = list(row.geometry.exterior.coords)
            ...     print(f"  {row['Name']}: {len(coords)-1} vertices")
        """
        import geopandas as gpd
        from shapely.geometry import Polygon as ShapelyPolygon

        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        def _parse_surface_line_coords(lines, start_idx, count):
            """Parse N XY pairs from Storage Area Surface Line data."""
            vertices = []
            for k in range(start_idx, start_idx + count):
                if k >= len(lines):
                    break
                line = lines[k].rstrip('\n')
                # Primary: 16-char fixed-width (standard HEC-RAS format, no separator)
                try:
                    x = float(line[0:16])
                    y = float(line[16:32])
                except (ValueError, IndexError):
                    # Fallback: space-separated (rare variant)
                    parts = line.split()
                    if len(parts) >= 2:
                        x, y = float(parts[0]), float(parts[1])
                    else:
                        continue  # skip malformed line
                vertices.append((x, y))
            return vertices

        def _warn_if_ring_encodes_holes(sa_name, polygon):
            """Warn when a single-ring perimeter encodes excluded areas.

            HEC-RAS can store a perimeter with holes as one keyhole ring
            whose connecting cut edges appear twice. This reader returns that
            ring as-is (an invalid Polygon without interior rings), so the
            holes would otherwise be dropped without notice. Diagnostic only:
            the returned geometry is never changed.
            """
            if polygon.is_valid:
                return
            try:
                import shapely

                domain = shapely.build_area(
                    shapely.node(shapely.LineString(polygon.exterior.coords))
                )
                parts = getattr(domain, "geoms", [domain])
                hole_count = sum(
                    len(part.interiors)
                    for part in parts
                    if part.geom_type == "Polygon"
                )
            except Exception as err:  # diagnostic must never break the read
                logger.debug(
                    f"Could not check '{sa_name}' perimeter for holes: {err}"
                )
                return
            if hole_count:
                logger.warning(
                    f"Storage area '{sa_name}' perimeter ring encodes "
                    f"{hole_count} interior hole(s) (excluded areas); "
                    f"get_storage_area_polygons() returns the raw ring and "
                    f"the hole(s) are dropped (not returned as interior rings)."
                )

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            records = []
            i = 0
            while i < len(lines):
                line = lines[i]

                if line.startswith("Storage Area="):
                    value_str = GeomParser.extract_keyword_value(line, "Storage Area")
                    # Format: Name,centroid_X,centroid_Y
                    parts = [p.strip() for p in value_str.split(',')]
                    sa_name = parts[0] if parts else value_str
                    try:
                        centroid_x = float(parts[1]) if len(parts) > 1 else None
                        centroid_y = float(parts[2]) if len(parts) > 2 else None
                    except ValueError:
                        centroid_x = None
                        centroid_y = None

                    # Scan entire SA block FIRST to record both Surface Line index
                    # and Is2D flag before processing any coordinates.
                    # Is2D= may appear AFTER Surface Line= in the file.
                    surface_line_idx = None
                    surface_line_count = 0
                    is_2d = False

                    for j in range(i + 1, len(lines)):
                        if (lines[j].startswith("Storage Area=") or
                                lines[j].startswith("River Reach=")):
                            break
                        if lines[j].startswith("Storage Area Surface Line="):
                            try:
                                count_str = GeomParser.extract_keyword_value(
                                    lines[j], "Storage Area Surface Line"
                                )
                                surface_line_count = int(count_str.strip())
                                surface_line_idx = j + 1
                            except ValueError:
                                pass
                        if lines[j].startswith("Storage Area Is2D="):
                            try:
                                is2d_str = GeomParser.extract_keyword_value(
                                    lines[j], "Storage Area Is2D"
                                )
                                is_2d = int(is2d_str.strip()) == -1
                            except ValueError:
                                pass

                    # Now parse coordinates if we found a surface line
                    polygon = None
                    if surface_line_idx is not None and surface_line_count > 0:
                        vertices = _parse_surface_line_coords(
                            lines, surface_line_idx, surface_line_count
                        )
                        if len(vertices) >= 3:
                            try:
                                polygon = ShapelyPolygon(vertices)
                            except Exception as poly_err:
                                logger.warning(
                                    f"Could not create polygon for '{sa_name}': {poly_err}"
                                )
                            if polygon is not None:
                                _warn_if_ring_encodes_holes(sa_name, polygon)

                    records.append({
                        'Name': sa_name,
                        'geometry': polygon,
                        'centroid_x': centroid_x,
                        'centroid_y': centroid_y,
                        'is_2d': is_2d,
                    })

                i += 1

            if not records:
                return gpd.GeoDataFrame(
                    columns=['Name', 'geometry', 'centroid_x', 'centroid_y', 'is_2d'],
                    geometry='geometry'
                )

            gdf = gpd.GeoDataFrame(records, geometry='geometry')

            if exclude_2d and not gdf.empty:
                original_count = len(gdf)
                gdf = gdf[~gdf['is_2d']].reset_index(drop=True)
                if original_count != len(gdf):
                    logger.debug(f"Excluded {original_count - len(gdf)} 2D flow areas")

            # Drop entries without valid polygon geometry
            valid_mask = gdf['geometry'].notna()
            if not valid_mask.all():
                dropped = (~valid_mask).sum()
                logger.warning(
                    f"Dropped {dropped} storage areas with no polygon geometry"
                )
                gdf = gdf[valid_mask].reset_index(drop=True)

            logger.debug(f"Found {len(gdf)} storage area polygons in {geom_file.name}")
            return gdf

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error reading storage area polygons: {str(e)}")
            raise IOError(f"Failed to read storage area polygons: {str(e)}")

    @staticmethod
    @log_call
    def repair_viewing_rectangle_from_2d_areas(
        geom_file: Union[str, Path],
        buffer_percent: float = 1.0,
        backup: bool = True,
        update_hdf: bool = True,
    ) -> tuple[float, float, float, float]:
        """Repair global geometry extents from the union of 2D-area perimeters.

        This is an explicit opt-in repair for 2D-only projects whose
        ``Viewing Rectangle=`` and top-level geometry-HDF ``Extents`` are
        pathological. It must not be used blindly for mixed 1D/2D projects,
        because 1D reaches or structures may extend beyond the 2D perimeters.

        Args:
            geom_file: Plain-text HEC-RAS geometry file (``.g##``).
            buffer_percent: Symmetric padding as a percentage of each union
                span. Defaults to 1 percent.
            backup: Write ``<geometry>.bak`` before changing the text file.
            update_hdf: Also update the existing sibling ``.g##.hdf`` top-level
                ``/Geometry`` Extents attribute.

        Returns:
            ``(xmin, xmax, ymin, ymax)`` written to the geometry artifacts.
        """
        import shutil

        import numpy as np

        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if buffer_percent < 0:
            raise ValueError("buffer_percent must be non-negative")

        polygons = GeomStorage.get_storage_area_polygons(
            geom_file,
            exclude_2d=False,
        )
        if polygons.empty or "is_2d" not in polygons.columns:
            raise ValueError(f"No 2D flow-area perimeters found in {geom_file}")
        two_d = polygons.loc[polygons["is_2d"] & polygons.geometry.notna()]
        if two_d.empty:
            raise ValueError(f"No 2D flow-area perimeters found in {geom_file}")

        xmin, ymin, xmax, ymax = map(float, two_d.total_bounds)
        values = np.asarray([xmin, xmax, ymin, ymax], dtype=float)
        if not np.isfinite(values).all() or xmax <= xmin or ymax <= ymin:
            raise ValueError(
                f"2D flow-area perimeters have invalid bounds in {geom_file}: "
                f"{values.tolist()}"
            )

        fraction = float(buffer_percent) / 100.0
        x_padding = (xmax - xmin) * fraction
        y_padding = (ymax - ymin) * fraction
        xmin -= x_padding
        xmax += x_padding
        ymin -= y_padding
        ymax += y_padding

        lines = geom_file.read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines(keepends=True)
        replacement = (
            f"Viewing Rectangle={xmin:g} , {xmax:g} , {ymax:g} , {ymin:g}\n"
        )
        for index, line in enumerate(lines):
            if line.strip().startswith("Viewing Rectangle="):
                lines[index] = replacement
                break
        else:
            insert_index = 1 if lines else 0
            lines.insert(insert_index, replacement)

        if backup:
            shutil.copy2(
                geom_file,
                geom_file.with_suffix(geom_file.suffix + ".bak"),
            )
        _write_ras_text(geom_file, "".join(lines), encoding="utf-8")

        if update_hdf:
            geom_hdf = Path(str(geom_file) + ".hdf")
            if geom_hdf.exists():
                import h5py

                with h5py.File(geom_hdf, "a") as hdf_file:
                    geometry = hdf_file.get("Geometry")
                    if geometry is None:
                        raise RuntimeError(
                            f"HDF is missing the /Geometry group: {geom_hdf}"
                        )
                    geometry.attrs["Extents"] = np.asarray(
                        [xmin, xmax, ymin, ymax],
                        dtype=np.float64,
                    )

        logger.info(
            "Repaired 2D-only viewing extents for %s to [%g, %g, %g, %g]",
            geom_file.name,
            xmin,
            xmax,
            ymin,
            ymax,
        )
        return xmin, xmax, ymin, ymax

    @staticmethod
    @log_call
    def get_2d_flow_area_settings(geom_file: Union[str, Path]) -> pd.DataFrame:
        """Read 2D flow area settings from storage-area-backed .g## blocks."""
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        records = []
        for _, _, block_lines in GeomStorage._iter_storage_area_blocks(lines):
            info = GeomStorage._inspect_storage_area_block(block_lines)
            if not info['is_2d']:
                continue

            settings = dict(info['settings'])
            if settings.get('point_generation_data') is None:
                settings['point_generation_data'] = (
                    info['point_generation_data'] or
                    GeomStorage.DEFAULT_2D_POINT_GENERATION_DATA
                )

            records.append({
                'name': info['header']['name'],
                **settings,
            })

        columns = [
            'name',
            'mannings_n',
            'spatially_varied_mann_on_faces',
            'composite_classification',
            'cell_vol_tol',
            'cell_min_area_fraction',
            'face_profile_tol',
            'face_area_tol',
            'face_conv_ratio',
            'laminar_depth',
            'min_face_length_ratio',
            'point_generation_data',
            'locked',
        ]

        df = pd.DataFrame(records, columns=columns)
        logger.debug(f"Found {len(df)} 2D flow area settings in {geom_file.name}")
        return df

    @staticmethod
    def get_2d_flow_area_cell_spacing(
        geom_file: Union[str, Path], flow_area_name: str
    ) -> tuple[float, float]:
        """Return persisted base ``(dx, dy)`` in the geometry's horizontal units.

        Reads the named storage-area-backed 2D area without mutation or output
        artifacts. CRS and units remain those of the source project. Missing,
        duplicate, malformed, nonfinite or nonpositive spacing fails closed.
        """
        settings = GeomStorage.get_2d_flow_area_settings(geom_file)
        selected = settings.loc[settings['name'].astype(str).eq(str(flow_area_name))]
        if len(selected) != 1:
            raise ValueError(f"Base cell spacing is unavailable for {flow_area_name!r}")
        raw = selected.iloc[0]['point_generation_data']
        parts = str(raw).split(',')
        try:
            if len(parts) != 4:
                raise ValueError('expected four point-generation values')
            dx, dy = float(parts[2]), float(parts[3])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Malformed base cell spacing for {flow_area_name!r}: {raw!r}") from exc
        if not all(math.isfinite(v) and v > 0 for v in (dx, dy)):
            raise ValueError(f"Base cell spacing must be finite and positive for {flow_area_name!r}")
        return dx, dy

    @staticmethod
    def _coords_match(coords_a: List[tuple[float, float]], coords_b: List[tuple[float, float]]) -> bool:
        """Return True if two closed coordinate rings are identical within float tolerance."""
        if len(coords_a) != len(coords_b):
            return False
        return all(
            abs(ax - bx) < 1e-6 and abs(ay - by) < 1e-6
            for (ax, ay), (bx, by) in zip(coords_a, coords_b)
        )

    @staticmethod
    @log_call
    def set_2d_flow_area_perimeter(
        geom_file: Union[str, Path],
        flow_area_name: str,
        coordinates: Optional[Sequence[Sequence[float]]] = None,
        geometry=None,
        point_generation_data: Optional[Union[str, Sequence[Optional[float]]]] = None,
        recompute_centroid: bool = False,
        create_backup: bool = True,
    ) -> Path:
        """Create or update a storage-area-backed 2D flow area perimeter in .g## text.

        Existing blocks retain unrelated records and settings in their source
        order. Unchanged perimeters retain their original coordinate records;
        changed perimeters use one XY pair per row with source trailing padding.
        A perimeter change clears stored mesh points and refreshes its timestamp.

        Args:
            recompute_centroid: When updating an existing block, recompute the
                header centroid from the polygon. Default False preserves the
                original header coordinates.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        GeomStorage._validate_flow_area_name(flow_area_name)

        hole_count = (
            len(geometry.interiors)
            if getattr(geometry, "geom_type", None) == "Polygon"
            else 0
        )
        if hole_count:
            from shapely.geometry import Polygon as ShapelyPolygon

            logger.warning(
                "2D flow area '%s' perimeter uses the polygon exterior only; "
                "%d interior ring(s) (hole(s)) are ignored and not written as "
                "excluded areas.",
                flow_area_name,
                hole_count,
            )
            # Same exterior ring; avoids repeating the unnamed warning below.
            geometry = ShapelyPolygon(geometry.exterior.coords)

        plan = GeomStorage.plan_2d_flow_area_perimeter(
            coordinates=coordinates,
            geometry=geometry,
        )
        coords = plan['coordinates']
        if plan['removed_adjacent_vertex_indexes']:
            logger.info(
                "Removed %d adjacent serialized perimeter duplicates for %s",
                len(plan['removed_adjacent_vertex_indexes']), flow_area_name,
            )
        centroid_x, centroid_y = GeomStorage._polygon_centroid(coords)
        normalized_point_generation_data = GeomStorage._normalize_point_generation_data(
            point_generation_data
        )

        with open(geom_file, 'r', encoding='utf-8', errors='surrogateescape') as f:
            lines = f.readlines()

        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        existing_block = GeomStorage._find_storage_area_block(lines, flow_area_name)

        if existing_block is None:
            settings = dict(GeomStorage._DEFAULT_2D_SETTINGS)
            settings['point_generation_data'] = (
                normalized_point_generation_data or
                GeomStorage.DEFAULT_2D_POINT_GENERATION_DATA
            )
            new_block_lines = GeomStorage._build_2d_flow_area_block(
                flow_area_name,
                coords,
                settings,
                centroid_x=centroid_x,
                centroid_y=centroid_y,
            )
            insert_idx = GeomStorage._storage_area_insert_index(lines)
            new_lines = lines[:insert_idx] + new_block_lines + lines[insert_idx:]
        else:
            start_idx, end_idx, block_lines = existing_block
            info = GeomStorage._inspect_storage_area_block(block_lines)

            if info['is2d_line_idx'] is not None and not info['is_2d']:
                raise ValueError(
                    f"Existing storage area '{flow_area_name}' is not marked as a 2D flow area"
                )

            try:
                existing_coords = GeomStorage._parse_surface_line_coords(block_lines, info)
                declared_count = int(GeomParser.extract_keyword_value(
                    block_lines[info['surface_line_idx']], "Storage Area Surface Line",
                ).strip())
                perimeter_changed = (
                    declared_count != len(existing_coords) or
                    not GeomStorage._coords_match(coords, existing_coords)
                )
            except ValueError:
                perimeter_changed = True

            # Splice only owned records; retain all other bytes and record order.
            edits = []
            missing_lines = []

            def section_data_end(index, end):
                while end > index + 1 and not block_lines[end - 1].strip():
                    end -= 1
                return end

            def replace_record(index, text, end=None):
                if index is None:
                    missing_lines.append(text)
                else:
                    raw = block_lines[index].rstrip('\r\n')
                    padding = raw[len(raw.rstrip(' \t')):]
                    replacement = text.rstrip('\n') + padding + '\n'
                    last = section_data_end(index, end) if end is not None else index + 1
                    edits.append((index, last, [replacement]))

            if recompute_centroid:
                edits.append((0, 1, [GeomStorage._format_storage_area_header(
                    flow_area_name, centroid_x, centroid_y,
                )]))

            if perimeter_changed:
                surface_idx = info['surface_line_idx']
                surface_end = info['surface_line_end']
                padding = ""
                if surface_idx is None:
                    surface_idx = surface_end = 1
                    surface_header = f"Storage Area Surface Line= {len(coords)}\n"
                else:
                    source_header = block_lines[surface_idx].rstrip('\r\n')
                    surface_header, substitutions = re.subn(
                        r"(?<==)([ \t]*)\d+(?=[ \t]*$)",
                        lambda match: match.group(1) + str(len(coords)),
                        source_header, count=1,
                    )
                    if not substitutions:
                        header_padding = source_header[len(source_header.rstrip(' \t')):]
                        surface_header = f"Storage Area Surface Line= {len(coords)}{header_padding}"
                    surface_header += '\n'
                    surface_end = section_data_end(surface_idx, surface_end)
                    for row in block_lines[surface_idx + 1:surface_end]:
                        values = GeomParser.parse_fixed_width(row, GeomStorage.SURFACE_LINE_COLUMN)
                        if values:
                            raw = row.rstrip('\r\n')
                            padding = raw[len(raw.rstrip(' \t')):]
                            break
                surface_lines = [surface_header] + GeomStorage._format_surface_line_lines(
                    coords, trailing_padding=padding,
                )
                edits.append((surface_idx, surface_end, surface_lines))

            if info['is2d_line_idx'] is None:
                missing_lines.append("Storage Area Is2D=-1\n")
            if info['point_generation_idx'] is None or (
                normalized_point_generation_data is not None and
                not GeomStorage._point_generation_data_matches(
                    normalized_point_generation_data, info['point_generation_data'],
                )
            ):
                value = (
                    normalized_point_generation_data or
                    GeomStorage.DEFAULT_2D_POINT_GENERATION_DATA
                )
                replace_record(
                    info['point_generation_idx'],
                    f"Storage Area Point Generation Data={value}\n",
                )

            if perimeter_changed or info['points_idx'] is None:
                replace_record(
                    info['points_idx'], "Storage Area 2D Points= 0\n", info['points_end'],
                )
            if perimeter_changed or info['points_time_idx'] is None:
                replace_record(
                    info['points_time_idx'],
                    f"Storage Area 2D PointsPerimeterTime={GeomStorage._current_timestamp()}\n",
                )

            if missing_lines:
                insert_idx = info['settings_start']
                if insert_idx is None:
                    insert_idx = GeomStorage._storage_area_tail_start(info, len(block_lines))
                while insert_idx > 1 and not block_lines[insert_idx - 1].strip():
                    insert_idx -= 1
                if info['surface_line_idx'] is None and insert_idx == 1:
                    surface_lines.extend(missing_lines)
                else:
                    edits.append((insert_idx, insert_idx, missing_lines))

            new_block_lines = list(block_lines)
            ordered_edits = sorted(edits, key=lambda edit: (edit[0], edit[1]))
            if any(left[1] > right[0] for left, right in zip(ordered_edits, ordered_edits[1:])):
                raise ValueError("Overlapping 2D perimeter record edits")
            for first, last, replacement in reversed(ordered_edits):
                if first and replacement and not new_block_lines[first - 1].endswith(('\n', '\r')):
                    new_block_lines[first - 1] += '\n'
                new_block_lines[first:last] = replacement
            new_lines = lines[:start_idx] + new_block_lines + lines[end_idx:]

        _write_ras_text(geom_file, "".join(new_lines), encoding="utf-8", errors="surrogateescape")

        logger.info(
            f"Upserted 2D flow area perimeter for {flow_area_name}: "
            f"{len(coords) - 1} unique edges"
        )
        return backup_path if backup_path else geom_file

    @staticmethod
    @log_call
    def lock_2d_mesh(
        geom_file: Union[str, Path],
        flow_area_names: Optional[Union[str, Sequence[str]]] = None,
    ) -> Path:
        """Lock stored meshes in all 2D flow areas or the named areas.

        Logs and skips areas without cells. Raises ValueError if no selected
        area has a mesh. HEC-RAS preprocessing with an empty, unlocked area
        alongside a locked mesh has not been verified.

        Changes the geometry text and adjacent geometry HDF in place. Keeps
        the originals together in a new sibling .bak directory. Restore both
        files together to undo the edit. Close the project before editing.

        Returns the geometry text path. Raises OSError or ValueError before
        publication for missing, incomplete or inconsistent inputs. Checks
        include the geometry title, topology, computation points, cell
        centers and perimeter, independent of the geometry file timestamp.
        Corresponding computation point and perimeter coordinates may differ
        by up to 1e-7 model units between text and HDF. No points move.
        Shapely 2 or later is required. A mesh saved in RAS Mapper needs
        no precomputed hydraulic tables. HEC-RAS can update those tables.
        Edits such as a new breakline do not reshape the locked mesh.
        Tested with HEC-RAS 6.6 and 7.0.2.
        """
        from ._mesh_lock import lock_mesh

        return lock_mesh(Path(geom_file), flow_area_names)

    @staticmethod
    @log_call
    def set_2d_flow_area_settings(
        geom_file: Union[str, Path],
        flow_area_name: str,
        spatially_varied_mann_on_faces: Optional[bool] = None,
        composite_classification: Optional[bool] = None,
        mannings_n: Optional[float] = None,
        cell_vol_tol: Optional[float] = None,
        cell_min_area_fraction: Optional[float] = None,
        face_profile_tol: Optional[float] = None,
        face_area_tol: Optional[float] = None,
        face_conv_ratio: Optional[float] = None,
        laminar_depth: Optional[float] = None,
        min_face_length_ratio: Optional[float] = None,
        point_generation_data: Optional[Union[str, Sequence[Optional[float]]]] = None,
        create_backup: bool = True,
        *,
        locked: Optional[bool] = None,
    ) -> Path:
        """Update 2D flow area text settings without making HDF the edit target.

        Use :meth:`lock_2d_mesh` to check and lock both files. Here,
        ``locked`` writes (True) or removes (False) the HEC-RAS
        ``2D Locked=-1`` key. HEC-RAS 7.0.1 rebuilds an unlocked 2D mesh from its
        seed points on every geometry preprocess; a locked area keeps the mesh
        stored in the geometry HDF, which must then contain a complete mesh group
        whose ``Attributes`` row also has ``Locked`` set.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        GeomStorage._validate_flow_area_name(flow_area_name)

        updates = {
            'spatially_varied_mann_on_faces': spatially_varied_mann_on_faces,
            'composite_classification': composite_classification,
            'locked': locked,
            'mannings_n': mannings_n,
            'cell_vol_tol': cell_vol_tol,
            'cell_min_area_fraction': cell_min_area_fraction,
            'face_profile_tol': face_profile_tol,
            'face_area_tol': face_area_tol,
            'face_conv_ratio': face_conv_ratio,
            'laminar_depth': laminar_depth,
            'min_face_length_ratio': min_face_length_ratio,
            'point_generation_data': point_generation_data,
        }

        if all(value is None for value in updates.values()):
            logger.debug("No 2D flow area settings changes requested")
            return geom_file

        with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        existing_block = GeomStorage._find_storage_area_block(lines, flow_area_name)
        if existing_block is None:
            raise ValueError(f"Flow area not found: {flow_area_name}")

        start_idx, end_idx, block_lines = existing_block
        info = GeomStorage._inspect_storage_area_block(block_lines)
        if not info['is_2d']:
            raise ValueError(f"'{flow_area_name}' is not a 2D flow area")

        normalized_settings = dict(info['settings'])
        for key, value in updates.items():
            if value is None:
                continue
            if key == 'point_generation_data':
                normalized_settings[key] = GeomStorage._normalize_point_generation_data(value)
            else:
                normalized_settings[key] = value

        if normalized_settings.get('point_generation_data') is None:
            normalized_settings['point_generation_data'] = (
                info['point_generation_data'] or
                GeomStorage.DEFAULT_2D_POINT_GENERATION_DATA
            )

        updated_block_lines = list(block_lines)

        point_generation_line = (
            "Storage Area Point Generation Data="
            f"{normalized_settings['point_generation_data']}\n"
        )
        if info['point_generation_idx'] is not None:
            updated_block_lines[info['point_generation_idx']] = point_generation_line
        else:
            point_insert_candidates = [
                info['points_idx'],
                info['points_time_idx'],
                info['settings_start'],
                info['is2d_line_idx'] + 1 if info['is2d_line_idx'] is not None else None,
                info['min_elev_line_idx'] + 1 if info['min_elev_line_idx'] is not None else None,
                info['area_line_idx'] + 1 if info['area_line_idx'] is not None else None,
                info['type_line_idx'] + 1 if info['type_line_idx'] is not None else None,
                len(updated_block_lines),
            ]
            point_insert_idx = min(
                candidate for candidate in point_insert_candidates if candidate is not None
            )
            updated_block_lines.insert(point_insert_idx, point_generation_line)

        # A previously edited area may carry this key outside its first
        # settings run. Write it once at the canonical location.
        updated_block_lines = [
            line for line in updated_block_lines if not line.startswith('2D Locked=')
        ]
        updated_info = GeomStorage._inspect_storage_area_block(updated_block_lines)
        settings_lines = GeomStorage._build_2d_settings_lines(normalized_settings)

        if updated_info['settings_start'] is not None:
            updated_block_lines = (
                updated_block_lines[:updated_info['settings_start']] +
                settings_lines +
                updated_block_lines[updated_info['settings_end']:]
            )
        else:
            settings_insert_idx = GeomStorage._storage_area_tail_start(
                updated_info,
                len(updated_block_lines),
            )
            updated_block_lines = (
                updated_block_lines[:settings_insert_idx] +
                settings_lines +
                updated_block_lines[settings_insert_idx:]
            )

        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        new_lines = lines[:start_idx] + updated_block_lines + lines[end_idx:]
        _write_ras_text(geom_file, "".join(new_lines), encoding="utf-8")

        logger.info(f"Updated 2D flow area settings for {flow_area_name}")
        return backup_path if backup_path else geom_file

    BREAKLINE_VALUES_PER_LINE = 4

    @staticmethod
    def _read_2d_text_coordinates(lines: List[str], start: int, count: int, label: str):
        """Read an exact native packed XY payload using the shared strict parser."""
        from .GeomReferenceFeatures import _parse_reference_line_coordinates

        if count < 0:
            raise ValueError(f"{label} has a negative point count")
        coords, end = _parse_reference_line_coordinates(
            lines, start, count, start - 1, feature_label=label,
        )
        if end < len(lines) and lines[end].strip() and "=" not in lines[end]:
            raise ValueError(f"{label} has extra coordinate data at line {end + 1}")
        return coords, end

    @staticmethod
    @log_call
    def get_breaklines(geom_file: Union[str, Path]) -> "GeoDataFrame":
        """Read authored breaklines from geometry text without modifying the file.

        Args:
            geom_file: Path to a plain-text HEC-RAS geometry file (.g##).

        Returns:
            GeoDataFrame with ``Name`` (str), ``cell_size_min`` and
            ``cell_size_max`` (float or None), ``declared_points`` (int), and
            ``geometry`` (LineString), in file/vertex order. Coordinates retain
            source units; CRS is unset. ``attrs["skipped_degenerate"]`` lists
            names of valid blocks with fewer than two distinct vertices.
            Empty results retain these columns. No HDF or engine is required.

        Raises:
            FileNotFoundError: The geometry file does not exist.
            ValueError: A count, spacing value, or fixed-width XY payload is
                malformed, non-finite, or inconsistent with its declaration.
        """
        import geopandas as gpd
        from shapely.geometry import LineString

        lines = Path(geom_file).read_text(encoding="utf-8", errors="replace").splitlines()
        records, skipped = [], []
        index = 0
        while index < len(lines):
            if not lines[index].startswith("BreakLine Name="):
                index += 1
                continue
            name = GeomParser.extract_keyword_value(lines[index], "BreakLine Name").strip()
            cursor = index + 1
            spacing = {"cell_size_min": None, "cell_size_max": None}
            while cursor < len(lines) and lines[cursor].startswith("BreakLine "):
                line = lines[cursor]
                if line.startswith("BreakLine Name="):
                    break
                if line.startswith("BreakLine Polyline="):
                    break
                for keyword, column in (("BreakLine CellSize Min", "cell_size_min"),
                                        ("BreakLine CellSize Max", "cell_size_max")):
                    if line.startswith(keyword + "="):
                        raw = GeomParser.extract_keyword_value(line, keyword).strip()
                        value = float(raw) if raw else None
                        if value is not None and not math.isfinite(value):
                            raise ValueError(f"Breakline {name!r} has non-finite spacing")
                        spacing[column] = value
                cursor += 1
            if cursor >= len(lines) or not lines[cursor].startswith("BreakLine Polyline="):
                raise ValueError(f"Breakline {name!r} has no polyline record")
            count = int(GeomParser.extract_keyword_value(lines[cursor], "BreakLine Polyline"))
            coords, index = GeomStorage._read_2d_text_coordinates(
                lines, cursor + 1, count, f"Breakline {name!r}",
            )
            if len(set(coords)) < 2:
                skipped.append(name)
                continue
            records.append({"Name": name, **spacing, "declared_points": count,
                            "geometry": LineString(coords)})
        frame = pd.DataFrame(records, columns=[
            "Name", "cell_size_min", "cell_size_max", "declared_points", "geometry",
        ])
        frame["Name"] = frame["Name"].astype(object)
        frame["declared_points"] = frame["declared_points"].astype("int64")
        for column in ("cell_size_min", "cell_size_max"):
            frame[column] = pd.Series([row[column] for row in records], dtype=object)
        result = gpd.GeoDataFrame(frame, geometry="geometry")
        result.attrs["skipped_degenerate"] = skipped
        return result

    @staticmethod
    @log_call
    def get_2d_computation_points(
        geom_file: Union[str, Path], flow_area_name: Optional[str] = None,
    ) -> "GeoDataFrame":
        """Read declared 2D computation seed points from geometry text.

        Args:
            geom_file: Path to a plain-text HEC-RAS geometry file (.g##).
            flow_area_name: Exact area name to select, or None for every area.

        Returns:
            GeoDataFrame with ``flow_area`` (str), zero-based ``point_index``
            (int, local to each area), and ``geometry`` (Point), in file order.
            CRS is unset; coordinates retain source units. These are authored
            seed points, not compiled mesh cells. ``attrs["declared_counts"]``
            maps every encountered area to its declared point count, including
            filtered areas. Empty results retain these columns. No file is
            modified and no HDF or engine is required.

        Raises:
            FileNotFoundError: The geometry file does not exist.
            ValueError: Counts or fixed-width coordinates are malformed,
                non-finite, or truncated; an area is missing or repeated.
                Filtered blocks are validated too.
        """
        import geopandas as gpd
        from shapely.geometry import Point

        lines = Path(geom_file).read_text(encoding="utf-8", errors="replace").splitlines()
        records, declared = [], {}
        current = None
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.startswith("Storage Area="):
                current = GeomStorage._extract_storage_area_name(line)
            if not line.startswith("Storage Area 2D Points="):
                index += 1
                continue
            if not current or current in declared:
                raise ValueError("2D computation points require a unique, nonempty storage area")
            count = int(GeomParser.extract_keyword_value(line, "Storage Area 2D Points"))
            coords, index = GeomStorage._read_2d_text_coordinates(
                lines, index + 1, count, f"2D points for {current!r}",
            )
            declared[current] = count
            if flow_area_name is None or current == flow_area_name:
                records.extend({"flow_area": current, "point_index": position,
                                "geometry": Point(x, y)}
                               for position, (x, y) in enumerate(coords))
        frame = pd.DataFrame(records, columns=["flow_area", "point_index", "geometry"])
        frame["flow_area"] = frame["flow_area"].astype(object)
        frame["point_index"] = frame["point_index"].astype("int64")
        result = gpd.GeoDataFrame(frame, geometry="geometry")
        result.attrs["declared_counts"] = declared
        return result

    @staticmethod
    def _format_breakline_value(val: float) -> str:
        """Format one breakline coordinate exactly as it is written."""
        col_w = GeomStorage.SURFACE_LINE_COLUMN
        prec = GeomStorage._max_precision_for_field(val, col_w)
        return f"{val:{col_w}.{prec}f}"

    @staticmethod
    def _format_breakline_coord_lines(coords: List[tuple]) -> List[str]:
        """Format polyline XY pairs for BreakLine Polyline blocks.

        Uses 16-char right-justified fields with 4 values per line
        (2 coordinate pairs per line), matching HEC-RAS breakline format.
        """
        vpl = GeomStorage.BREAKLINE_VALUES_PER_LINE
        lines = []
        flat_values = []
        for x_coord, y_coord in coords:
            flat_values.extend([x_coord, y_coord])

        for i in range(0, len(flat_values), vpl):
            row_values = flat_values[i:i + vpl]
            parts = [GeomStorage._format_breakline_value(val) for val in row_values]
            lines.append("".join(parts) + "\n")

        return lines

    @staticmethod
    def _format_breakline_block(
        name: str,
        coords: List[tuple],
        cell_size_near: Optional[float] = None,
        cell_size_far: Optional[float] = None,
        near_repeats: int = 0,
        protection_radius: int = 0,
    ) -> List[str]:
        """Build a complete breakline text block as a list of lines."""
        block = [f"BreakLine Name={name}\n"]
        block.append(
            f"BreakLine CellSize Min={cell_size_near}\n"
            if cell_size_near is not None
            else "BreakLine CellSize Min=\n"
        )
        block.append(
            f"BreakLine CellSize Max={cell_size_far}\n"
            if cell_size_far is not None
            else "BreakLine CellSize Max=\n"
        )
        block.append(f"BreakLine Near Repeats={near_repeats}\n")
        block.append(f"BreakLine Protection Radius={protection_radius}\n")
        block.append(f"BreakLine Polyline= {len(coords)} \n")
        block.extend(GeomStorage._format_breakline_coord_lines(coords))
        return block

    @staticmethod
    def _breakline_block_ranges(lines: List[str]) -> List[tuple[int, int]]:
        """Return exact ``[start, end)`` ranges for breakline text blocks."""
        ranges: List[tuple[int, int]] = []
        for start_idx, line in enumerate(lines):
            if not line.startswith("BreakLine Name="):
                continue

            polyline_idx = None
            point_count = None
            for idx in range(start_idx + 1, len(lines)):
                candidate = lines[idx]
                if candidate.startswith("BreakLine Name="):
                    break
                if candidate.startswith("BreakLine Polyline="):
                    try:
                        point_count = int(candidate.split("=", 1)[1].strip())
                    except (IndexError, ValueError) as exc:
                        raise ValueError(
                            f"Malformed breakline point count at line {idx + 1}"
                        ) from exc
                    polyline_idx = idx
                    break

            if polyline_idx is None or point_count is None:
                raise ValueError(
                    f"Breakline at line {start_idx + 1} has no polyline record"
                )
            coordinate_lines = (point_count + 1) // 2
            end_idx = polyline_idx + 1 + coordinate_lines
            if end_idx > len(lines):
                raise ValueError(
                    f"Breakline at line {start_idx + 1} has truncated coordinates"
                )
            ranges.append((start_idx, end_idx))
        return ranges

    @staticmethod
    def _normalize_breakline_specs(breaklines: Sequence[dict]) -> List[dict]:
        """Validate and normalize a complete replacement collection."""
        normalized: List[dict] = []
        names: set[str] = set()
        for index, raw in enumerate(breaklines):
            if not isinstance(raw, dict):
                raise TypeError(f"breaklines[{index}] must be a dict")
            name = str(raw.get("name", "")).strip()
            GeomStorage._validate_flow_area_name(name)
            key = name.casefold()
            if key in names:
                raise ValueError(f"Duplicate breakline name: {name!r}")
            names.add(key)

            raw_coords = raw.get("coords")
            if raw_coords is None:
                raise ValueError(f"Breakline {name!r} is missing coords")
            coords = []
            for point in raw_coords:
                if len(point) < 2:
                    raise ValueError(f"Breakline {name!r} has an invalid coordinate")
                x_coord, y_coord = float(point[0]), float(point[1])
                if not math.isfinite(x_coord) or not math.isfinite(y_coord):
                    raise ValueError(f"Breakline {name!r} has a non-finite coordinate")
                coords.append((x_coord, y_coord))
            if len(coords) < 2:
                raise ValueError(f"Breakline {name!r} must contain at least two points")
            # Compare the written fixed-width values so points that differ only
            # below the serialized precision cannot produce a zero-length line.
            written = [
                tuple(GeomStorage._format_breakline_value(value) for value in point)
                for point in coords
            ]
            if all(point == written[0] for point in written[1:]):
                raise ValueError(f"Breakline {name!r} must have non-zero length")

            cell_sizes = {}
            for field_name in ("cell_size_near", "cell_size_far"):
                raw_value = raw.get(field_name)
                if raw_value is None:
                    cell_sizes[field_name] = None
                    continue
                value = float(raw_value)
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(
                        f"Breakline {name!r} {field_name} must be finite and positive"
                    )
                cell_sizes[field_name] = value

            def bounded_integer(field_name: str, maximum: int, minimum: int = 0) -> int:
                raw_value = raw.get(field_name, 0)
                value = int(raw_value)
                if isinstance(raw_value, float) and not raw_value.is_integer():
                    raise ValueError(
                        f"Breakline {name!r} {field_name} must be an integer"
                    )
                if value < minimum or value > maximum:
                    raise ValueError(
                        f"Breakline {name!r} {field_name} must be between {minimum} and {maximum}"
                    )
                return value

            near_repeats = bounded_integer("near_repeats", 255)
            # Delivered HEC-RAS text uses -1 for enabled Boolean controls;
            # native HDF stores the same enabled flag as 1. Preserve text bytes.
            protection_radius = bounded_integer("protection_radius", 1, -1)

            normalized.append(
                {
                    "name": name,
                    "coords": coords,
                    **cell_sizes,
                    "near_repeats": near_repeats,
                    "protection_radius": protection_radius,
                }
            )
        return normalized

    @staticmethod
    @log_call
    def replace_breaklines(
        geom_file: Union[str, Path],
        flow_area_name: str,
        breaklines: Sequence[dict],
        *,
        expected_existing_names: Optional[Sequence[str]] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Atomically replace every breakline block in a geometry text file.

        HEC-RAS stores ``BreakLine`` blocks as a geometry-wide collection; the
        text format does not carry a 2D-area identifier on each block.
        ``flow_area_name`` therefore selects the insertion anchor, while this
        method intentionally replaces the complete collection. Callers working
        with multiple 2D areas must supply the complete retained collection.

        ``expected_existing_names`` is an optimistic-concurrency guard. When
        supplied, the existing names and order must match before any write.
        Passing an empty ``breaklines`` sequence removes the collection.
        ``protection_radius`` accepts the native Boolean text encodings -1
        (enabled), 0 (disabled), and 1 (enabled), preserving the supplied value.
        Each breakline must contain at least two distinct XY coordinates;
        invalid collections are rejected before writing or creating a backup.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        GeomStorage._validate_flow_area_name(flow_area_name)
        normalized = GeomStorage._normalize_breakline_specs(breaklines)

        with open(geom_file, "r", encoding="utf-8", errors="replace") as stream:
            lines = stream.readlines()
        existing_block = GeomStorage._find_storage_area_block(lines, flow_area_name)
        if existing_block is None:
            raise ValueError(f"Flow area not found: {flow_area_name}")

        ranges = GeomStorage._breakline_block_ranges(lines)
        existing_names = [
            lines[start].split("=", 1)[1].strip() for start, _end in ranges
        ]
        if expected_existing_names is not None:
            expected_existing = [str(name).strip() for name in expected_existing_names]
            if existing_names != expected_existing:
                raise ValueError(
                    "Existing breakline collection changed before replacement: "
                    f"expected {expected_existing!r}, found {existing_names!r}"
                )

        new_blocks: List[str] = []
        for breakline in normalized:
            new_blocks.extend(
                GeomStorage._format_breakline_block(
                    name=breakline["name"],
                    coords=breakline["coords"],
                    cell_size_near=breakline["cell_size_near"],
                    cell_size_far=breakline["cell_size_far"],
                    near_repeats=breakline["near_repeats"],
                    protection_radius=breakline["protection_radius"],
                )
            )

        if ranges:
            range_by_start = {start: end for start, end in ranges}
            replacement_lines: List[str] = []
            index = 0
            inserted = False
            while index < len(lines):
                end = range_by_start.get(index)
                if end is not None:
                    if not inserted:
                        replacement_lines.extend(new_blocks)
                        inserted = True
                    index = end
                    continue
                replacement_lines.append(lines[index])
                index += 1
        else:
            _start, end_idx, _block = existing_block
            insert_idx = end_idx
            for idx in range(end_idx, len(lines)):
                if lines[idx].startswith(
                    (
                        "BC Line Name=",
                        "Connection=",
                        "LCMann Time=",
                        "Storage Area=",
                        "River Reach=",
                    )
                ):
                    insert_idx = idx
                    break
            replacement_lines = lines[:insert_idx] + new_blocks + lines[insert_idx:]

        written_ranges = GeomStorage._breakline_block_ranges(replacement_lines)
        written_names = [
            replacement_lines[start].split("=", 1)[1].strip()
            for start, _end in written_ranges
        ]
        expected_names = [breakline["name"] for breakline in normalized]
        if written_names != expected_names:
            raise RuntimeError(
                f"Breakline replacement validation failed: {written_names!r}"
            )

        backup_path = GeomParser.safe_write_geometry(
            geom_file,
            replacement_lines,
            create_backup=create_backup,
        )
        logger.info(
            "Replaced %d breaklines with %d in %s",
            len(existing_names),
            len(expected_names),
            geom_file.name,
        )
        return backup_path

    @staticmethod
    @log_call
    def set_breaklines(
        geom_file: Union[str, Path],
        flow_area_name: str,
        breaklines: List[dict],
        create_backup: bool = True,
    ) -> Path:
        """Write breakline blocks into a .g## for a 2D flow area.

        Each dict in *breaklines* must have:
            name (str): breakline display name (unpadded).
            coords (list[tuple[float,float]]): polyline vertices.
            cell_size_near (float|None): BreakLine CellSize Min value.
            cell_size_far (float|None): BreakLine CellSize Max value.

        Breaklines are inserted after the storage-area block for
        *flow_area_name* and before BC Line / Connection / LCMann blocks.
        Any existing breakline blocks are preserved (new ones are appended).

        Returns the backup path if *create_backup* is True, else *geom_file*.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        GeomStorage._validate_flow_area_name(flow_area_name)

        with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        existing_block = GeomStorage._find_storage_area_block(lines, flow_area_name)
        if existing_block is None:
            raise ValueError(f"Flow area not found: {flow_area_name}")

        _, end_idx, _ = existing_block

        insert_idx = end_idx
        for i in range(end_idx, len(lines)):
            line = lines[i]
            if any(line.startswith(t) for t in (
                "BC Line Name=", "Connection=", "LCMann Time=",
                "Storage Area=", "River Reach=",
            )):
                insert_idx = i
                break
            if line.startswith("BreakLine Name="):
                insert_idx = i
                break
        else:
            insert_idx = len(lines)

        new_blocks = []
        for bl in breaklines:
            new_blocks.extend(GeomStorage._format_breakline_block(
                name=bl["name"],
                coords=bl["coords"],
                cell_size_near=bl.get("cell_size_near"),
                cell_size_far=bl.get("cell_size_far"),
            ))

        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        new_lines = lines[:insert_idx] + new_blocks + lines[insert_idx:]
        _write_ras_text(geom_file, "".join(new_lines), encoding="utf-8")

        logger.info(
            "Inserted %d breaklines for %s into %s",
            len(breaklines), flow_area_name, geom_file.name,
        )
        return backup_path if backup_path else geom_file
