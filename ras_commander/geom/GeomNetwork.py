"""
GeomNetwork - 1D river network authoring (reaches and junctions)

Adds ``River Reach=`` blocks (with their centerline and cross sections) and
``Junct Name=`` blocks to plain-text HEC-RAS geometry files (.g##), and reads
junction blocks back as a DataFrame.

The text layout matches what HEC-RAS 6.x/7.x writes, verified byte-for-byte
against the HEC-RAS example projects (for example ``JunctionHydraulics.g02``):

``River Reach=`` block::

    River Reach=<river padded to 16>,<reach padded to 16>
    Reach XY= <n>
    <x><y><x><y>          (16-character fields, two points per line)
    Rch Text X Y=<x>,<y>
    Reverse River Text= 0
    <blank line>
    <cross-section blocks, each followed by a blank line>

``Junct Name=`` block::

    Junct Name=<name padded to 16>
    Junct Desc=<description>, 0 , 0 ,-1 ,0
    Junct X Y & Text X Y=<x>,<y>,<text x>,<text y>
    Up River,Reach=<river padded to 16>,<reach>     (one per inflowing reach)
    Dn River,Reach=<river padded to 16>,<reach>     (one per outflowing reach)
    Junc L&A=<length>,<angle>                       (reaches - 1 lines)
    <blank line>

Junction blocks precede all reach blocks; new reaches are appended after the
last existing reach, before the storage-area / connection / LCMann / global
settings records. Text-only authoring does not establish hydraulic validity:
run geometry preprocessing (``GeomPreprocessor.run_geometry_preprocessor``) or
a plan to confirm HEC-RAS accepts the network.

All methods are static and are called on the class directly.

Example:
    >>> from ras_commander.geom import GeomCrossSection, GeomNetwork
    >>> xs = GeomCrossSection.build_cross_section(
    ...     river="Trib", reach="Lower", rs="1000",
    ...     station_elevation=sta_elev_df, bank_left=40, bank_right=60,
    ...     length_left=100, length_channel=100, length_right=100,
    ... )
    >>> GeomNetwork.add_reach("model.g01", "Trib", "Lower",
    ...                       [(0, 100), (0, 0)], cross_sections=[xs])
    >>> GeomNetwork.add_junction(
    ...     "model.g01", "Confluence",
    ...     upstream=[("Main", "Upper"), ("Trib", "Lower")],
    ...     downstream=[("Main", "Lower")],
    ...     lengths=[100.0, 80.0],
    ... )
    >>> GeomNetwork.get_junctions("model.g01")
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

import pandas as pd

from .._ras_text import _write_ras_text
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .GeomParser import GeomParser

logger = get_logger(__name__)

RiverReach = Tuple[str, str]

#: Top-level records that follow the 1D reach blocks in native geometry files.
#: A new reach is inserted before the first of these after the last reach.
_AFTER_REACH_KEYWORDS = (
    "Storage Area=",
    "Connection=",
    "SA/2D Area Conn=",
    "Pump Station=",
    "Stream Node=",
    "BreakLine",
    "Reference Line",
    "Reference Point",
    "BC Line",
    "IC Point",
    "LCMann",
    "Chan Stop Cuts=",
    "Use User Specified Reach Order=",
    "User Specified Reach Order=",
    "Geom Raster=",
    "GIS ",
    "Composite Channel Slope=",
)

#: Default ``Junct Desc`` flags HEC-RAS 6.5 writes for a new energy junction
#: (``Manning'snCalibra.g01`` in the example projects).
DEFAULT_JUNCTION_FLAGS = (0, 0, -1, 0)


class GeomNetwork:
    """Author 1D reaches and junctions in plain-text HEC-RAS geometry files."""

    NAME_WIDTH = 16
    COORD_WIDTH = 16
    COORDS_PER_LINE = 4

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _read_lines(geom_file: Path) -> List[str]:
        with geom_file.open(
            "r", encoding="utf-8", errors="surrogateescape", newline=""
        ) as stream:
            return stream.readlines()

    @staticmethod
    def _write_lines(geom_file: Path, lines: List[str]) -> None:
        """Replace the geometry file atomically.

        The text is written to a temporary file in the same folder and moved
        over the original, so a failed write never leaves a partial geometry.
        """
        handle, temp_name = tempfile.mkstemp(
            dir=geom_file.parent, prefix=f".{geom_file.name}.", suffix=".tmp"
        )
        os.close(handle)
        temp_path = Path(temp_name)
        try:
            _write_ras_text(
                temp_path, "".join(lines), encoding="utf-8", errors="surrogateescape"
            )
            shutil.copymode(geom_file, temp_path)
            os.replace(temp_path, geom_file)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _format_number(value: float) -> str:
        """Shortest round-trip text for a scalar, as HEC-RAS writes it (``100``, ``0.4030612``)."""
        value = float(value)
        if not math.isfinite(value):
            raise ValueError(f"Value must be finite: {value}")
        if value == int(value) and abs(value) < 1e15:
            return str(int(value))
        return repr(value)

    @staticmethod
    def _format_coord_field(value: float) -> str:
        """Format one 16-character ``Reach XY`` field.

        Uses the shortest round-trip text when it fits; otherwise reduces
        significant digits until it does (HEC-RAS fills the whole field, so
        adjacent values may touch without a separator).
        """
        width = GeomNetwork.COORD_WIDTH
        text = GeomNetwork._format_number(value)
        if len(text) <= width:
            return text.rjust(width)
        for digits in range(16, 0, -1):
            text = f"{float(value):.{digits}g}"
            if len(text) <= width:
                return text.rjust(width)
        raise ValueError(f"Coordinate cannot fit a {width}-character field: {value}")

    @staticmethod
    def _validate_name(value: str, label: str) -> str:
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
        name = value.strip()
        if not name:
            raise ValueError(f"{label} must not be empty")
        if any(ch in name for ch in ",\r\n"):
            raise ValueError(f"{label} must not contain commas or line breaks: {value!r}")
        if len(name) > GeomNetwork.NAME_WIDTH:
            logger.warning(
                f"{label} '{name}' is longer than {GeomNetwork.NAME_WIDTH} characters; "
                "HEC-RAS pads names to 16 characters and older versions truncate longer names"
            )
        return name

    @staticmethod
    def _coerce_points(points: Any, label: str) -> List[Tuple[float, float]]:
        if hasattr(points, "coords"):
            points = list(points.coords)
        try:
            coords = [(float(p[0]), float(p[1])) for p in points]
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"{label} must be a sequence of (x, y) points") from exc
        if not all(math.isfinite(x) and math.isfinite(y) for x, y in coords):
            raise ValueError(f"{label} coordinates must be finite")
        return coords

    @staticmethod
    def _midpoint(coords: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
        """Point halfway along a polyline."""
        segments = [
            math.hypot(x1 - x0, y1 - y0)
            for (x0, y0), (x1, y1) in zip(coords, coords[1:])
        ]
        target = sum(segments) / 2.0
        for (x0, y0), (x1, y1), length in zip(coords, coords[1:], segments):
            if length > 0 and target <= length:
                ratio = target / length
                return (x0 + (x1 - x0) * ratio, y0 + (y1 - y0) * ratio)
            target -= length
        return coords[-1]

    @staticmethod
    def _reach_headers(lines: Sequence[str]) -> List[Tuple[int, RiverReach]]:
        headers = []
        for idx, line in enumerate(lines):
            if line.startswith("River Reach="):
                parsed = GeomParser.extract_river_reach(line)
                if parsed is not None:
                    headers.append((idx, parsed))
        return headers

    @staticmethod
    def _reach_centerlines(lines: Sequence[str]) -> dict:
        """Map ``(river, reach)`` to its parsed ``Reach XY`` points."""
        centerlines = {}
        headers = GeomNetwork._reach_headers(lines)
        for idx, key in headers:
            for j in range(idx + 1, min(idx + 3, len(lines))):
                if not lines[j].startswith("Reach XY="):
                    continue
                count = int(GeomParser.extract_keyword_value(lines[j], "Reach XY").strip())
                values: List[float] = []
                k = j + 1
                while len(values) < count * 2 and k < len(lines):
                    values.extend(GeomParser.parse_fixed_width(lines[k], column_width=16))
                    k += 1
                values = values[: count * 2]
                centerlines[key] = list(zip(values[0::2], values[1::2]))
                break
        return centerlines

    @staticmethod
    def _junction_blocks(lines: Sequence[str]) -> List[Tuple[int, int]]:
        """Return ``(start, end)`` line spans of every ``Junct Name=`` block.

        ``end`` is the index of the blank line terminating the block (or the
        first line of the next record when no blank line separates them).
        """
        spans = []
        for idx, line in enumerate(lines):
            if not line.startswith("Junct Name="):
                continue
            end = idx + 1
            while end < len(lines):
                stripped = lines[end].strip()
                if not stripped or lines[end].startswith(("Junct Name=", "River Reach=")):
                    break
                end += 1
            spans.append((idx, end))
        return spans

    @staticmethod
    def _parse_junction(block: Sequence[str]) -> dict:
        record = {
            "name": "",
            "description": "",
            "junction_flags": [],
            "x": float("nan"),
            "y": float("nan"),
            "text_x": float("nan"),
            "text_y": float("nan"),
            "upstream": [],
            "downstream": [],
            "lengths": [],
            "angles": [],
        }
        for raw in block:
            line = raw.rstrip("\r\n")
            if line.startswith("Junct Name="):
                record["name"] = line.split("=", 1)[1].strip()
            elif line.startswith("Junct Desc="):
                tokens = line.split("=", 1)[1].split(",")
                flags: List[int] = []
                while len(tokens) > 1 and len(flags) < 4:
                    token = tokens[-1].strip()
                    try:
                        flags.insert(0, int(token))
                    except ValueError:
                        break
                    tokens.pop()
                record["description"] = ",".join(tokens).strip()
                record["junction_flags"] = flags
            elif line.startswith("Junct X Y & Text X Y="):
                values = [v.strip() for v in line.split("=", 1)[1].split(",")]
                numbers = [float(v) if v else float("nan") for v in values[:4]]
                numbers += [float("nan")] * (4 - len(numbers))
                record["x"], record["y"], record["text_x"], record["text_y"] = numbers
            elif line.startswith(("Up River,Reach=", "Dn River,Reach=")):
                values = line.split("=", 1)[1].split(",")
                key = "upstream" if line.startswith("Up") else "downstream"
                record[key].append((values[0].strip(), values[1].strip() if len(values) > 1 else ""))
            elif line.startswith("Junc L&A="):
                values = [v.strip() for v in line.split("=", 1)[1].split(",")]
                record["lengths"].append(float(values[0]) if values and values[0] else float("nan"))
                angle = values[1] if len(values) > 1 else ""
                record["angles"].append(float(angle) if angle else None)
        return record

    @staticmethod
    def _cross_section_lines(item: Any, river: str, reach: str) -> List[str]:
        """Normalize one cross-section input to native lines without trailing blanks."""
        if hasattr(item, "lines") and hasattr(item, "river"):
            if str(item.river).strip() != river or str(item.reach).strip() != reach:
                raise ValueError(
                    f"Cross section {item.river}/{item.reach}/{item.rs} does not belong "
                    f"to reach {river}/{reach}"
                )
            raw = list(item.lines)
        elif isinstance(item, str):
            raw = item.splitlines(keepends=True)
        else:
            raw = list(item)
        lines = [line if line.endswith(("\n", "\r")) else line + "\n" for line in raw]
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines or not lines[0].startswith("Type RM Length L Ch R ="):
            raise ValueError(
                "Each cross section must start with a 'Type RM Length L Ch R =' line"
            )
        return lines

    @staticmethod
    def _station_value(type_line: str) -> Optional[float]:
        parts = type_line.split("=", 1)[1].split(",")
        if len(parts) < 2:
            return None
        try:
            value = float(parts[1].strip().rstrip("*"))
        except ValueError:
            return None
        return value if math.isfinite(value) else None

    # --------------------------------------------------------------- public API

    @staticmethod
    @log_call
    def get_junctions(geom_file: Union[str, Path]) -> pd.DataFrame:
        """
        Read ``Junct Name=`` blocks from a plain-text geometry file.

        Parameters:
            geom_file (Union[str, Path]): Path to the geometry file (.g##).

        Returns:
            pd.DataFrame: One row per junction in file order with columns
            ``name``, ``description``, ``junction_flags`` (list of the integer
            ``Junct Desc`` flags), ``x``, ``y``, ``text_x``, ``text_y``,
            ``upstream`` and ``downstream`` (lists of ``(river, reach)``
            tuples), ``lengths`` (list of float) and ``angles`` (list of
            float or None). Empty with those columns when there is no junction.

        Raises:
            FileNotFoundError: If the geometry file does not exist.

        Example:
            >>> junctions = GeomNetwork.get_junctions("JunctionHydraulics.g02")
            >>> junctions.loc[0, "upstream"]
            [('Fall River', 'Upper Reach'), ('Butte Cr.', 'Butte Cr.')]
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        lines = GeomNetwork._read_lines(geom_file)
        records = [
            GeomNetwork._parse_junction(lines[start:end])
            for start, end in GeomNetwork._junction_blocks(lines)
        ]
        columns = [
            "name", "description", "junction_flags", "x", "y", "text_x", "text_y",
            "upstream", "downstream", "lengths", "angles",
        ]
        return pd.DataFrame(records, columns=columns)

    @staticmethod
    @log_call
    def add_reach(
        geom_file: Union[str, Path],
        river: str,
        reach: str,
        centerline: Any,
        cross_sections: Optional[Sequence[Any]] = None,
        text_xy: Optional[Tuple[float, float]] = None,
        reverse_text: bool = False,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Add a ``River Reach=`` block with its centerline and cross sections.

        The reach is appended after the last existing reach (before storage
        areas, connections, ``LCMann`` and the global settings records), or,
        in a geometry without reaches, before the first of those records.
        When the file lists ``User Specified Reach Order=`` entries, the new
        reach is appended to that list. The text of every other record is
        unchanged; line endings are normalized to CRLF, as HEC-RAS writes them.

        Parameters:
            geom_file (Union[str, Path]): Path to the geometry file (.g##).
            river (str): River name (no commas; HEC-RAS pads to 16 characters).
            reach (str): Reach name (no commas). ``river``/``reach`` must be new.
            centerline: Ordered upstream-to-downstream ``(x, y)`` points, or a
                shapely ``LineString``. At least two points.
            cross_sections (Optional[Sequence]): Cross sections to write under
                the reach, upstream to downstream (descending river station).
                Each item is a ``CrossSectionBuildResult`` from
                ``GeomCrossSection.build_cross_section()`` for this river/reach,
                or a native cross-section block (string or list of lines)
                starting with ``Type RM Length L Ch R =``. A blank line is
                written after each block. HEC-RAS needs at least two cross
                sections per reach to compute.
            text_xy (Optional[Tuple[float, float]]): Reach label location
                (``Rch Text X Y``). Defaults to the centerline midpoint.
            reverse_text (bool): Writes ``Reverse River Text=-1`` when True.
            create_backup (bool): Create a numbered ``.bak`` backup first.

        Returns:
            Optional[Path]: Backup path when ``create_backup`` is True.

        Raises:
            FileNotFoundError: If the geometry file does not exist.
            ValueError: Invalid names, duplicate reach, bad centerline, cross
                sections not in descending station order or belonging to
                another reach. Validation completes before any write.

        Example:
            >>> GeomNetwork.add_reach("model.g01", "Trib", "Lower",
            ...                       [(0.0, 100.0), (0.0, 0.0)],
            ...                       cross_sections=[xs_upstream, xs_downstream])
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        river = GeomNetwork._validate_name(river, "River name")
        reach = GeomNetwork._validate_name(reach, "Reach name")
        coords = GeomNetwork._coerce_points(centerline, "Centerline")
        if len(coords) < 2:
            raise ValueError("Centerline needs at least two points")
        if text_xy is None:
            text_xy = GeomNetwork._midpoint(coords)
        text_x, text_y = GeomNetwork._coerce_points([text_xy], "text_xy")[0]

        xs_blocks = [
            GeomNetwork._cross_section_lines(item, river, reach)
            for item in (cross_sections or [])
        ]
        stations = [GeomNetwork._station_value(block[0]) for block in xs_blocks]
        unreadable = [
            block[0].strip() for block, station in zip(xs_blocks, stations) if station is None
        ]
        if unreadable:
            raise ValueError(
                "Every node needs a finite river station; could not read: "
                + "; ".join(unreadable)
            )
        numeric = stations
        if any(b >= a for a, b in zip(numeric, numeric[1:])):
            raise ValueError(
                "Cross sections must be ordered upstream to downstream "
                "(strictly descending river station)"
            )

        lines = GeomNetwork._read_lines(geom_file)
        headers = GeomNetwork._reach_headers(lines)
        if any(key == (river, reach) for _, key in headers):
            raise ValueError(f"Reach already exists: {river}/{reach}")

        # Insertion index: first post-reach record after the last reach.
        search_from = headers[-1][0] + 1 if headers else 0
        insert_idx = len(lines)
        in_description = False
        for idx in range(search_from, len(lines)):
            line = lines[idx]
            # Description text is free-form: "GIS survey notes" inside a
            # BEGIN/END DESCRIPTION block is not a record.
            if in_description:
                if line.startswith("END ") and "DESCRIPTION:" in line:
                    in_description = False
                continue
            if line.startswith("BEGIN ") and "DESCRIPTION:" in line:
                in_description = True
                continue
            if line.startswith(_AFTER_REACH_KEYWORDS):
                insert_idx = idx
                break

        xy_values = [value for point in coords for value in point]
        coord_lines = [
            "".join(
                GeomNetwork._format_coord_field(value)
                for value in xy_values[offset : offset + GeomNetwork.COORDS_PER_LINE]
            )
            + "\n"
            for offset in range(0, len(xy_values), GeomNetwork.COORDS_PER_LINE)
        ]
        block = [
            f"River Reach={river:<16},{reach:<16}\n",
            f"Reach XY= {len(coords)} \n",
            *coord_lines,
            f"Rch Text X Y={GeomNetwork._format_number(text_x)},"
            f"{GeomNetwork._format_number(text_y)}\n",
            f"Reverse River Text={(-1 if reverse_text else 0):2d} \n",
            "\n",
        ]
        for xs_lines in xs_blocks:
            block.extend(xs_lines)
            block.append("\n")

        if insert_idx > 0 and lines[insert_idx - 1].strip():
            if not lines[insert_idx - 1].endswith(("\n", "\r")):
                lines[insert_idx - 1] += "\n"
            block.insert(0, "\n")

        order_idx = [
            idx for idx, line in enumerate(lines)
            if line.startswith("User Specified Reach Order=")
        ]
        new_lines = list(lines)
        if order_idx:
            new_lines.insert(
                order_idx[-1] + 1,
                f"User Specified Reach Order={river:<16},{reach:<16}\n",
            )
        new_lines[insert_idx:insert_idx] = block

        backup_path = GeomParser.create_backup(geom_file) if create_backup else None
        GeomNetwork._write_lines(geom_file, new_lines)
        logger.info(
            f"Added reach {river}/{reach} with {len(coords)} centerline points and "
            f"{len(xs_blocks)} cross sections to {geom_file.name}"
        )
        return backup_path

    @staticmethod
    @log_call
    def add_junction(
        geom_file: Union[str, Path],
        name: str,
        upstream: Sequence[RiverReach],
        downstream: Sequence[RiverReach],
        lengths: Sequence[float],
        angles: Optional[Sequence[Optional[float]]] = None,
        location: Optional[Tuple[float, float]] = None,
        text_location: Optional[Tuple[float, float]] = None,
        description: str = "",
        junction_flags: Sequence[int] = DEFAULT_JUNCTION_FLAGS,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Add a ``Junct Name=`` block connecting existing reaches.

        The block is written after the last existing junction, or before the
        first ``River Reach=`` block when the geometry has no junction, which
        is where HEC-RAS writes junctions. The text of every other record is
        unchanged; line endings are normalized to CRLF, as HEC-RAS writes them.

        Parameters:
            geom_file (Union[str, Path]): Path to the geometry file (.g##).
            name (str): Junction name (no commas; padded to 16 characters).
            upstream (Sequence[Tuple[str, str]]): ``(river, reach)`` of each
                reach flowing into the junction (its downstream end is here).
            downstream (Sequence[Tuple[str, str]]): ``(river, reach)`` of each
                reach flowing out of the junction (its upstream end is here).
                Either ``upstream`` or ``downstream`` must hold exactly one reach:
                a confluence (several in, one out) or a flow split (one in,
                several out).
            lengths (Sequence[float]): Lengths across the junction, one per
                reach on the multi-reach side, in the order given there
                (``len(upstream) + len(downstream) - 1`` values; for a 2-in /
                1-out confluence, one per upstream reach).
            angles (Optional[Sequence[Optional[float]]]): Optional tributary
                angles in degrees (used by the momentum method), aligned with
                ``lengths``; None leaves an angle blank.
            location (Optional[Tuple[float, float]]): Junction ``(x, y)``.
                Defaults to the last centerline point of the first upstream
                reach (or the first point of the downstream reach when that
                is the single side).
            text_location (Optional[Tuple[float, float]]): Label location;
                defaults to ``location``.
            description (str): ``Junct Desc`` text (no line breaks).
            junction_flags (Sequence[int]): The four integer ``Junct Desc``
                flags. The default ``(0, 0, -1, 0)`` is what HEC-RAS 6.5 writes
                for a new energy junction. The first flag is ``-1`` for the
                momentum method (``0`` energy) and the last is ``-1`` to turn
                on unsteady junction hydraulics, as in the ``Example 10 - Stream
                Junction`` and ``JunctionHydraulics`` example geometries.
            create_backup (bool): Create a numbered ``.bak`` backup first.

        Returns:
            Optional[Path]: Backup path when ``create_backup`` is True.

        Raises:
            FileNotFoundError: If the geometry file does not exist.
            ValueError: Unknown reaches, a reach end already joined to another
                junction, duplicate junction name, wrong number of lengths or
                invalid values. Validation completes before any write.

        Example:
            >>> GeomNetwork.add_junction(
            ...     "model.g01", "Sutter",
            ...     upstream=[("Fall River", "Upper Reach"), ("Butte Cr.", "Butte Cr.")],
            ...     downstream=[("Fall River", "Lower Reach")],
            ...     lengths=[100, 120],
            ... )
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        name = GeomNetwork._validate_name(name, "Junction name")
        if any(ch in str(description) for ch in "\r\n"):
            raise ValueError("Junction description must be a single line")
        description = str(description)

        def _pairs(items: Sequence[RiverReach], label: str) -> List[RiverReach]:
            pairs = []
            for item in items:
                if len(item) != 2:
                    raise ValueError(f"{label} entries must be (river, reach) pairs")
                pairs.append((
                    GeomNetwork._validate_name(item[0], f"{label} river"),
                    GeomNetwork._validate_name(item[1], f"{label} reach"),
                ))
            return pairs

        upstream = _pairs(upstream, "Upstream")
        downstream = _pairs(downstream, "Downstream")
        if not upstream or not downstream:
            raise ValueError("A junction needs at least one upstream and one downstream reach")
        if (len(upstream) != 1 and len(downstream) != 1) or (
            len(upstream) == 1 and len(downstream) == 1
        ):
            raise ValueError(
                "A junction must be a confluence (two or more upstream reaches, "
                "one downstream) or a flow split (one upstream, two or more "
                "downstream)"
            )
        all_reaches = upstream + downstream
        if len(set(all_reaches)) != len(all_reaches):
            raise ValueError("A reach may appear only once in a junction")

        expected = len(all_reaches) - 1
        lengths = [float(value) for value in lengths]
        if len(lengths) != expected:
            raise ValueError(
                f"Expected {expected} junction lengths (reaches - 1), got {len(lengths)}"
            )
        if any(not math.isfinite(v) or v < 0 for v in lengths):
            raise ValueError("Junction lengths must be finite and non-negative")
        angle_values: List[Optional[float]] = (
            [None] * expected if angles is None else list(angles)
        )
        if len(angle_values) != expected:
            raise ValueError(f"Expected {expected} junction angles, got {len(angle_values)}")
        for angle in angle_values:
            if angle is not None and not math.isfinite(float(angle)):
                raise ValueError("Junction angles must be finite or None")

        flags = [int(flag) for flag in junction_flags]
        if len(flags) != 4 or any(flag not in (0, -1) for flag in flags):
            raise ValueError("junction_flags must be four values, each 0 or -1")

        lines = GeomNetwork._read_lines(geom_file)
        headers = GeomNetwork._reach_headers(lines)
        existing = {key for _, key in headers}
        missing = [key for key in all_reaches if key not in existing]
        if missing:
            raise ValueError(
                "Reaches not found in geometry: "
                + ", ".join(f"{r}/{c}" for r, c in missing)
            )
        spans = GeomNetwork._junction_blocks(lines)
        for start, end in spans:
            other = GeomNetwork._parse_junction(lines[start:end])
            if other["name"] == name:
                raise ValueError(f"Junction already exists: {name}")
            for key in upstream:
                if key in other["upstream"]:
                    raise ValueError(
                        f"Downstream end of {key[0]}/{key[1]} already joins junction {other['name']}"
                    )
            for key in downstream:
                if key in other["downstream"]:
                    raise ValueError(
                        f"Upstream end of {key[0]}/{key[1]} already joins junction {other['name']}"
                    )

        centerlines = GeomNetwork._reach_centerlines(lines)
        if location is None:
            if len(downstream) == 1 and len(upstream) > 1 and centerlines.get(downstream[0]):
                location = centerlines[downstream[0]][0]
            elif centerlines.get(upstream[0]):
                location = centerlines[upstream[0]][-1]
            else:
                raise ValueError("location is required when reach centerlines are unavailable")
        x, y = GeomNetwork._coerce_points([location], "location")[0]
        tx, ty = GeomNetwork._coerce_points(
            [text_location if text_location is not None else (x, y)], "text_location"
        )[0]
        for key in upstream:
            points = centerlines.get(key)
            if points and math.hypot(points[-1][0] - x, points[-1][1] - y) > 1e-6 * max(1.0, abs(x), abs(y)):
                logger.warning(f"Downstream end of {key[0]}/{key[1]} is not at junction {name}")
        for key in downstream:
            points = centerlines.get(key)
            if points and math.hypot(points[0][0] - x, points[0][1] - y) > 1e-6 * max(1.0, abs(x), abs(y)):
                logger.warning(f"Upstream end of {key[0]}/{key[1]} is not at junction {name}")

        fmt = GeomNetwork._format_number
        flag_text = ",".join(f"{flag:2d} " for flag in flags[:-1]) + f",{flags[-1]}"
        block = [
            f"Junct Name={name:<16}\n",
            f"Junct Desc={description},{flag_text}\n",
            f"Junct X Y & Text X Y={fmt(x)},{fmt(y)},{fmt(tx)},{fmt(ty)}\n",
            *[f"Up River,Reach={r:<16},{c}\n" for r, c in upstream],
            *[f"Dn River,Reach={r:<16},{c}\n" for r, c in downstream],
            *[
                f"Junc L&A={fmt(length)},{'' if angle is None else fmt(angle)}\n"
                for length, angle in zip(lengths, angle_values)
            ],
            "\n",
        ]

        if spans:
            last_end = spans[-1][1]
            insert_idx = last_end + 1 if last_end < len(lines) and not lines[last_end].strip() else last_end
            if insert_idx == last_end:
                block = ["\n"] + block[:-1]
        else:
            insert_idx = headers[0][0]
            if insert_idx > 0 and lines[insert_idx - 1].strip():
                block.insert(0, "\n")

        new_lines = list(lines)
        new_lines[insert_idx:insert_idx] = block
        backup_path = GeomParser.create_backup(geom_file) if create_backup else None
        GeomNetwork._write_lines(geom_file, new_lines)
        logger.info(
            f"Added junction {name} ({len(upstream)} upstream, {len(downstream)} downstream) "
            f"to {geom_file.name}"
        )
        return backup_path
