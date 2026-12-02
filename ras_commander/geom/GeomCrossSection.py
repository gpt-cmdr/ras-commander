"""
GeomCrossSection - 1D Cross section operations for HEC-RAS geometry files

This module provides comprehensive functionality for reading and modifying
HEC-RAS 1D cross section data in plain text geometry files (.g##).

All methods are static and designed to be used without instantiation.

List of Functions:
- get_cross_sections() - Extract all cross section metadata
- get_station_elevation() - Read station/elevation pairs for a cross section
- set_station_elevation() - Write station/elevation with automatic bank interpolation
- get_bank_stations() - Read left and right bank station locations
- set_bank_stations() - Write left and right bank station locations
- get_expansion_contraction() - Read expansion and contraction coefficients
- set_expansion_contraction() - Write expansion and contraction coefficients
- get_blocked_obstructions() - Read blocked obstruction triplets
- set_blocked_obstructions() - Write blocked obstruction triplets
- validate_blocked_obstructions_hdf() - Cross-check text obstruction blocks against HDF flags
- interpolate_station_elevation() - Interpolate between two station/elevation profiles
- interpolate_cross_section() - Read two cross sections and interpolate a reviewable profile
- get_mannings_n() - Read Manning's roughness values with LOB/Channel/ROB classification
- get_levees() - Read left/right levee station-elevation points
- set_levees() - Write left/right levee station-elevation points
- get_ineffective_flow() - Read ineffective flow area triplets (left_sta, right_sta, elevation)
- set_ineffective_flow() - Write corrected ineffective flow area data
- set_mannings_n() - Write Manning's n breakpoints (station, n_value triplets)
- get_xs_coords() - Extract XYZ coordinates combining cut line geometry with station/elevation data

Example Usage:
    >>> from ras_commander import GeomCrossSection
    >>> from pathlib import Path
    >>>
    >>> # List all cross sections
    >>> geom_file = Path("BaldEagle.g01")
    >>> xs_df = GeomCrossSection.get_cross_sections(geom_file)
    >>> print(f"Found {len(xs_df)} cross sections")
    >>>
    >>> # Get station/elevation for specific XS
    >>> sta_elev = GeomCrossSection.get_station_elevation(
    ...     geom_file, "Bald Eagle Creek", "Reach 1", "138154.4"
    ... )
    >>> print(sta_elev.head())
    >>>
    >>> # Modify and write back
    >>> sta_elev['Elevation'] += 1.0  # Raise XS by 1 foot
    >>> GeomCrossSection.set_station_elevation(
    ...     geom_file, "Bald Eagle Creek", "Reach 1", "138154.4", sta_elev
    ... )

Technical Notes:
    - Uses FORTRAN-era fixed-width format (8-char columns for numeric data)
    - Count interpretation: "#Sta/Elev= 40" means 40 PAIRS (80 total values)
    - Always creates .bak backup before modification
"""

from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from numbers import Number
from typing import Callable, Dict, Mapping, Sequence, Union, Optional, List, Tuple, Any
import pandas as pd
import numpy as np
import math

from .._fixed_width import _format_fixed_width_value
from .._ras_text import _write_ras_text
from ..LoggingConfig import get_logger
from ..Decorators import log_call
from .GeomParser import GeomParser

logger = get_logger(__name__)


@dataclass
class CrossSectionBankStations:
    """Resolved cross-section bank stations and their profile elevations."""

    left_station: float
    right_station: float
    left_elevation: float
    right_elevation: float
    source: str = "user"


@dataclass
class CrossSectionManningsN:
    """Resolved LOB, main-channel, and ROB Manning's n values."""

    lob: float
    channel: float
    rob: float
    source: str = "user"


@dataclass
class CrossSectionReachLengths:
    """Left overbank, channel, and right overbank reach lengths."""

    left: float
    channel: float
    right: float


@dataclass
class CrossSectionBuildInput:
    """
    Optional dataclass accepted by :meth:`GeomCrossSection.build_cross_section`.

    Any field can also be supplied directly as a keyword argument to the builder.
    Keyword arguments override values from this dataclass.
    """

    river: str
    reach: str
    rs: str
    cut_line: Optional[Any] = None
    river_centerline: Optional[Any] = None
    station_elevation: Optional[pd.DataFrame] = None
    terrain_profile: Optional[pd.DataFrame] = None
    rasmap_path: Optional[Union[str, Path]] = None
    geom_hdf_path: Optional[Union[str, Path]] = None
    upstream_profile: Optional[pd.DataFrame] = None
    downstream_profile: Optional[pd.DataFrame] = None
    geom_file: Optional[Union[str, Path]] = None
    upstream_rs: Optional[str] = None
    downstream_rs: Optional[str] = None
    interpolation_ratio: float = 0.5
    bank_stations: Optional[Any] = None
    bank_left: Optional[float] = None
    bank_right: Optional[float] = None
    bank_left_elevation: Optional[float] = None
    bank_right_elevation: Optional[float] = None
    mannings_n: Optional[Any] = None
    n_lob: Optional[float] = None
    n_channel: Optional[float] = None
    n_rob: Optional[float] = None
    reach_lengths: Optional[Any] = None
    length_left: Optional[float] = None
    length_channel: Optional[float] = None
    length_right: Optional[float] = None
    landcover_samples: Optional[Any] = None
    landcover_table: Optional[pd.DataFrame] = None
    landcover_geom_file: Optional[Union[str, Path]] = None
    landcover_sampler: Optional[Callable[..., Any]] = None
    upstream_mannings: Optional[Any] = None
    downstream_mannings: Optional[Any] = None
    station_elevation_strategy: str = "auto"
    bank_strategy: str = "auto"
    mannings_strategy: str = "auto"
    strategy: Optional[str] = None
    default_main_channel_width: float = 20.0
    default_n_channel: float = 0.06
    default_n_overbank: float = 0.08
    max_points: int = 500
    terrain_filter_tolerance: float = 0.01
    include_gis_cut_line: bool = True


@dataclass
class CrossSectionBuildResult:
    """Resolved complete 1D cross-section geometry entry."""

    river: str
    reach: str
    rs: str
    station_elevation: pd.DataFrame
    bank_stations: CrossSectionBankStations
    mannings_n: pd.DataFrame
    reach_lengths: CrossSectionReachLengths
    lines: List[str]
    fallback_messages: List[str]

    @property
    def text(self) -> str:
        """Return the formatted HEC-RAS geometry entry text."""
        return "".join(self.lines)


class GeomCrossSection:
    """
    Operations for parsing and modifying HEC-RAS 1D cross sections.

    All methods are static and designed to be used without instantiation.
    """

    # HEC-RAS format constants
    FIXED_WIDTH_COLUMN = 8      # Character width for numeric data in geometry files
    VALUES_PER_LINE = 10        # Number of values per line in fixed-width format
    MANNINGS_VALUES_PER_LINE = 9  # 3 Manning's n triplets per line
    BLOCKED_OBSTRUCTION_VALUES_PER_LINE = 9  # 3 obstructions x 3 values
    MAX_XS_POINTS = 500         # HEC-RAS computational limit on cross section points
    MAX_MANNINGS_N_BLOCKS = 20  # HEC-RAS 6.6 rejects 21+ blocks per cross section

    # Parsing constants
    MAX_PARSE_LINES = 100       # Safety limit on lines to parse for data blocks
    BLOCKED_OBSTRUCTION_KEYWORD = "#Block Obstruct="
    BLOCKED_OBSTRUCTION_COLUMNS = ["xs_id", "start_sta", "end_sta", "elevation"]
    BLOCKED_OBSTRUCTION_TERMINATORS = (
        "Bank Sta=",
        "#XS Ineff=",
        "#Mann=",
        "XS Rating Curve=",
        "XS HTab",
        "Exp/Cntr=",
    )

    # ========== PRIVATE HELPER METHODS ==========

    @staticmethod
    def _find_cross_section(lines: List[str], river: str, reach: str, rs: str) -> Optional[int]:
        """
        Find cross section in geometry file and return starting line index.

        Args:
            lines: File lines (from readlines())
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string, e.g., "138154.4")

        Returns:
            Line index where "Type RM Length L Ch R =" for matching XS starts,
            or None if not found
        """
        current_river = None
        current_reach = None

        for i, line in enumerate(lines):
            # Track current river/reach
            if line.startswith("River Reach="):
                values = GeomParser.extract_comma_list(line, "River Reach")
                if len(values) >= 2:
                    current_river = values[0]
                    current_reach = values[1]

            # Find matching cross section
            elif line.startswith("Type RM Length L Ch R ="):
                value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                values = [v.strip() for v in value_str.split(',')]

                if len(values) > 1:
                    # Format: Type, RS, Length_L, Length_Ch, Length_R
                    xs_rs = values[1]  # RS is second value

                    if (current_river == river and
                        current_reach == reach and
                        xs_rs == rs):
                        logger.debug(f"Found XS at line {i}: {river}/{reach}/RS {rs}")
                        return i

        logger.debug(f"XS not found: {river}/{reach}/RS {rs}")
        return None

    @staticmethod
    def _find_xs_section_end(lines: List[str], xs_idx: int) -> int:
        """
        Find the end of the current cross section block in geometry file lines.

        A cross section block ends at the FIRST occurrence (after xs_idx) of:
        - "Type RM Length L Ch R =" (next XS header)
        - "River Reach=" (new river/reach)
        - End of file

        Args:
            lines: File lines (from readlines())
            xs_idx: Starting index of the current XS (Type RM Length L Ch R = line)

        Returns:
            Line index of the first line PAST the current XS section
            (i.e., the start of the next section, or len(lines) if at end)
        """
        for i in range(xs_idx + 1, len(lines)):
            line = lines[i]
            if line.startswith("Type RM Length L Ch R ="):
                return i
            if line.startswith("River Reach="):
                return i
        return len(lines)

    @staticmethod
    def _read_bank_stations(lines: List[str], start_idx: int) -> Optional[Tuple[float, float]]:
        """
        Read bank stations from XS block starting at start_idx.

        Args:
            lines: File lines (from readlines())
            start_idx: Index to start searching (typically from _find_cross_section)

        Returns:
            (left_bank, right_bank) tuple or None if no banks defined
        """
        section_end = GeomCrossSection._find_xs_section_end(lines, start_idx)

        for k in range(start_idx, section_end):
            if lines[k].startswith("Bank Sta="):
                bank_str = GeomParser.extract_keyword_value(lines[k], "Bank Sta")
                bank_values = [v.strip() for v in bank_str.split(',')]
                if len(bank_values) >= 2:
                    left_bank = float(bank_values[0])
                    right_bank = float(bank_values[1])
                    logger.debug(f"Read bank stations: {left_bank}, {right_bank}")
                    return (left_bank, right_bank)

        return None

    @staticmethod
    def _parse_data_block(lines: List[str], start_idx: int, expected_count: int,
                         column_width: Optional[int] = None,
                         max_lines: Optional[int] = None) -> List[float]:
        """
        Parse fixed-width numeric data block following a count keyword.

        Args:
            lines: File lines (from readlines())
            start_idx: Index to start parsing (typically count_line + 1)
            expected_count: Number of values to read
            column_width: Character width of each column (default: FIXED_WIDTH_COLUMN)
            max_lines: Safety limit on lines to read (default: MAX_PARSE_LINES)

        Returns:
            List of parsed float values
        """
        if column_width is None:
            column_width = GeomCrossSection.FIXED_WIDTH_COLUMN
        if max_lines is None:
            max_lines = GeomCrossSection.MAX_PARSE_LINES

        values = []
        line_idx = start_idx

        while len(values) < expected_count and line_idx < len(lines):
            # Stop if hit next keyword
            if lines[line_idx].strip() and lines[line_idx].strip()[0].isupper():
                if '=' in lines[line_idx]:
                    break

            parsed = GeomParser.parse_fixed_width(lines[line_idx], column_width=column_width)
            values.extend(parsed)
            line_idx += 1

            # Safety check
            if line_idx > start_idx + max_lines:
                logger.warning(f"Exceeded max lines ({max_lines}) while parsing data block")
                break

        return values

    @staticmethod
    def _parse_paired_data(lines: List[str], start_idx: int, count: int,
                          col1_name: str = 'Station',
                          col2_name: str = 'Elevation') -> pd.DataFrame:
        """
        Parse paired data (station/elevation, elevation/volume, etc.) into DataFrame.

        Args:
            lines: File lines (from readlines())
            start_idx: Index to start parsing (typically count_line + 1)
            count: Number of PAIRS (not total values)
            col1_name: Name for first column (default: 'Station')
            col2_name: Name for second column (default: 'Elevation')

        Returns:
            DataFrame with two columns
        """
        total_values = count * 2
        values = GeomCrossSection._parse_data_block(lines, start_idx, total_values)

        if len(values) != total_values:
            logger.warning(f"Expected {total_values} values, got {len(values)}")

        # Split into pairs
        col1_data = values[0::2]  # Every other value starting at 0
        col2_data = values[1::2]  # Every other value starting at 1

        return pd.DataFrame({col1_name: col1_data, col2_name: col2_data})

    @staticmethod
    def _interpolate_at_banks(sta_elev_df: pd.DataFrame,
                             bank_left: Optional[float] = None,
                             bank_right: Optional[float] = None,
                             tolerance: float = 0.005) -> pd.DataFrame:
        """
        Interpolate elevation at bank stations and insert into station/elevation data.

        HEC-RAS REQUIRES that bank station values appear as exact points in the
        station/elevation data. This method ensures banks are interpolated and inserted.

        If an existing station is within tolerance of a bank station, its station
        value is snapped to the exact bank value (avoiding near-duplicate points).
        Otherwise, a new point is interpolated and inserted.

        Stations must be non-decreasing in the order supplied. Two consecutive
        points may share a station to describe a vertical face (for example a
        wall or channel bank), as HEC-RAS allows; their order is preserved
        because it defines whether the face rises or falls. A third point at
        the same station, or a decreasing station, raises ``ValueError``.

        Args:
            sta_elev_df: Station/elevation data
            bank_left: Left bank station
            bank_right: Right bank station
            tolerance: Snap tolerance for matching existing stations (default 0.005)

        Returns:
            Modified DataFrame with banks interpolated and inserted
        """
        result_df = sta_elev_df.copy()
        result_df['Station'] = pd.to_numeric(result_df['Station'], errors='raise')
        result_df['Elevation'] = pd.to_numeric(result_df['Elevation'], errors='raise')
        result_df = result_df.reset_index(drop=True)
        GeomCrossSection._validate_station_order(result_df['Station'].to_numpy(dtype=float))

        for bank_sta, label in [(bank_left, "left"), (bank_right, "right")]:
            if bank_sta is None:
                continue

            bank_sta = float(bank_sta)
            stations = result_df['Station'].values
            min_station = float(stations[0])
            max_station = float(stations[-1])

            if bank_sta < min_station - tolerance or bank_sta > max_station + tolerance:
                raise ValueError(
                    f"{label.title()} bank station ({bank_sta}) must be within "
                    f"station/elevation range {min_station:g} to {max_station:g}"
                )

            # Check for near-match within tolerance
            diffs = np.abs(stations - bank_sta)
            min_idx = np.argmin(diffs)

            if diffs[min_idx] <= tolerance:
                # Snap existing station to exact bank value. Both points of a
                # vertical face move together so the face stays vertical.
                old_sta = stations[min_idx]
                snap_mask = stations == old_sta
                result_df.loc[snap_mask, 'Station'] = bank_sta
                GeomCrossSection._validate_station_order(
                    result_df['Station'].to_numpy(dtype=float)
                )
                logger.debug(
                    f"Snapped {label} bank station {old_sta} -> {bank_sta} "
                    f"(diff={diffs[min_idx]:.6f})"
                )
            else:
                # Interpolate elevation at bank station and insert new point.
                # The bank is more than ``tolerance`` from every existing
                # station, so it never falls on a vertical face.
                elevations = result_df['Elevation'].values
                bank_elev = np.interp(bank_sta, stations, elevations)
                insert_at = int(np.searchsorted(stations, bank_sta, side='right'))

                new_row = pd.DataFrame({'Station': [bank_sta], 'Elevation': [bank_elev]})
                result_df = pd.concat(
                    [result_df.iloc[:insert_at], new_row, result_df.iloc[insert_at:]],
                    ignore_index=True,
                )

                logger.debug(
                    f"Interpolated {label} bank at station {bank_sta:.2f}, "
                    f"elevation {bank_elev:.2f}"
                )

        return result_df

    @staticmethod
    def _validate_station_order(stations: np.ndarray) -> None:
        """Reject decreasing stations and more than two points per station.

        HEC-RAS accepts two consecutive points at one station (a vertical
        face) but rejects a station that is lower than the preceding one.
        """
        if len(stations) == 0:
            return
        if not np.isfinite(stations).all():
            raise ValueError("Station values must be finite")
        steps = np.diff(stations)
        decreasing = np.flatnonzero(steps < 0)
        if decreasing.size:
            idx = int(decreasing[0])
            raise ValueError(
                "Stations must be in ascending order: station "
                f"{stations[idx + 1]:g} (point {idx + 2}) follows {stations[idx]:g}. "
                "HEC-RAS rejects decreasing stations; two consecutive equal "
                "stations are allowed for a vertical face."
            )
        repeated = steps == 0
        if np.any(repeated[1:] & repeated[:-1]):
            idx = int(np.flatnonzero(repeated[1:] & repeated[:-1])[0])
            raise ValueError(
                f"More than two consecutive points at station {stations[idx]:g}; "
                "a vertical face uses exactly two points at one station."
            )

    @staticmethod
    def _validate_written_stations(stations: Any) -> None:
        """Apply the station-order rules to the stations as they are written.

        ``#Sta/Elev=`` stations are written in 8-character fields with two
        decimals, so distinct input stations can round to one value.
        """
        values = [float(value) for value in stations]
        lines = GeomParser.format_fixed_width(
            values,
            column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
            values_per_line=GeomCrossSection.VALUES_PER_LINE,
            precision=2,
        )
        written = [
            value
            for line in lines
            for value in GeomParser.parse_fixed_width(
                line, GeomCrossSection.FIXED_WIDTH_COLUMN
            )
        ]
        try:
            GeomCrossSection._validate_station_order(np.asarray(written, dtype=float))
        except ValueError as exc:
            raise ValueError(
                f"{exc} (checked after rounding stations to the geometry file's "
                "two-decimal field)"
            ) from None

    @staticmethod
    def _format_numeric(value: float) -> str:
        """Format a geometry-line scalar compactly without losing useful precision."""
        value = float(value)
        if value.is_integer():
            return str(int(value))
        return f"{value:g}"

    @staticmethod
    def _format_numeric_like(value: float, original: str, min_decimals: int = 0) -> str:
        """Format a scalar using the decimal precision of an existing value string."""
        original = original.strip()
        if '.' in original:
            decimals = max(len(original.split('.', 1)[1]), int(min_decimals))
            return f"{float(value):.{decimals}f}"
        return GeomCrossSection._format_numeric(value)

    @staticmethod
    def _decimal_places_for_value(value: float) -> int:
        """Return decimal places needed by the compact formatter for a scalar."""
        text = GeomCrossSection._format_numeric(value)
        if 'e' in text.lower():
            text = f"{float(value):.12f}".rstrip('0').rstrip('.')
        if '.' not in text:
            return 0
        return len(text.split('.', 1)[1].rstrip('0'))

    @staticmethod
    def _find_keyword_index(lines: List[str], start_idx: int, keyword: str) -> Optional[int]:
        """Find a keyword line inside one cross-section block."""
        section_end = GeomCrossSection._find_xs_section_end(lines, start_idx)
        for idx in range(start_idx, section_end):
            if lines[idx].startswith(keyword):
                return idx
        return None

    @staticmethod
    def _resolve_geom_text_path(
        geom_number: Union[str, Number, Path],
        ras_object=None,
    ) -> Path:
        """Resolve a geometry number or direct path to a ``.g##`` text file."""
        candidate = None
        if isinstance(geom_number, Path):
            candidate = geom_number
        elif isinstance(geom_number, str):
            candidate = Path(geom_number)

        if candidate is not None and candidate.is_file():
            return candidate

        try:
            from ..RasPlan import RasPlan
            resolved = RasPlan.get_geom_path(geom_number, ras_object=ras_object)
            if resolved is not None and Path(resolved).is_file():
                return Path(resolved)
        except Exception as exc:
            logger.debug(f"Could not resolve geometry input via RasPlan: {exc}")

        raise FileNotFoundError(f"Geometry file not found for: {geom_number}")

    @staticmethod
    def _make_xs_id(river: str, reach: str, rs: str) -> str:
        """Build the stable cross-section identifier returned by obstruction APIs."""
        return f"{str(river).strip()}|{str(reach).strip()}|{str(rs).strip()}"

    @staticmethod
    def _resolve_xs_identifier(xs_id: Any, xs_df: pd.DataFrame) -> Tuple[str, str, str]:
        """
        Resolve a public ``xs_id`` value to ``(river, reach, rs)``.

        Accepts the ``xs_id`` string returned by ``get_blocked_obstructions()``,
        a plain RS string when unique in the geometry, a tuple/list
        ``(river, reach, rs)``, or a mapping/Series with River/Reach/RS fields.
        """
        if isinstance(xs_id, pd.Series):
            xs_id = xs_id.to_dict()

        if isinstance(xs_id, dict):
            if "xs_id" in xs_id:
                return GeomCrossSection._resolve_xs_identifier(xs_id["xs_id"], xs_df)
            river = xs_id.get("River", xs_id.get("river"))
            reach = xs_id.get("Reach", xs_id.get("reach"))
            rs = xs_id.get("RS", xs_id.get("rs", xs_id.get("station")))
            if river is not None and reach is not None and rs is not None:
                return str(river), str(reach), str(rs)

        if isinstance(xs_id, (tuple, list)) and len(xs_id) == 3:
            river, reach, rs = xs_id
            return str(river), str(reach), str(rs)

        xs_text = str(xs_id).strip()
        if "|" in xs_text:
            parts = [part.strip() for part in xs_text.split("|")]
            if len(parts) == 3 and all(parts):
                return parts[0], parts[1], parts[2]

        if xs_df.empty:
            raise ValueError(f"Cross section not found: {xs_id}")

        matches = xs_df[xs_df["RS"].astype(str).str.strip() == xs_text]
        if matches.empty:
            raise ValueError(f"Cross section not found: {xs_id}")
        if len(matches) > 1:
            raise ValueError(
                f"Cross section RS '{xs_text}' is not unique; pass the xs_id "
                "returned by get_blocked_obstructions() or a (river, reach, rs) tuple"
            )

        row = matches.iloc[0]
        return str(row["River"]), str(row["Reach"]), str(row["RS"])

    @staticmethod
    def _find_blocked_obstruction_block(
        lines: List[str],
        xs_idx: int,
    ) -> Optional[Tuple[int, int, int, int]]:
        """
        Find a ``#Block Obstruct=`` block inside one cross section.

        Returns ``(header_idx, data_start, data_end, count)`` where ``data_end``
        is the first line after the fixed-width obstruction data.
        """
        section_end = GeomCrossSection._find_xs_section_end(lines, xs_idx)

        for idx in range(xs_idx, section_end):
            if not lines[idx].strip().startswith(GeomCrossSection.BLOCKED_OBSTRUCTION_KEYWORD):
                continue

            value_str = GeomParser.extract_keyword_value(lines[idx], "#Block Obstruct")
            try:
                count = int(str(value_str).split(",", 1)[0].strip())
            except ValueError as exc:
                raise ValueError(f"Invalid #Block Obstruct count at line {idx + 1}") from exc

            data_start = idx + 1
            data_end = section_end
            for data_idx in range(data_start, section_end):
                stripped = lines[data_idx].strip()
                if stripped.startswith(GeomCrossSection.BLOCKED_OBSTRUCTION_TERMINATORS):
                    data_end = data_idx
                    break
                if stripped.startswith("Type RM Length L Ch R =") or stripped.startswith("River Reach="):
                    data_end = data_idx
                    break

            return idx, data_start, data_end, count

        return None

    @staticmethod
    def _blocked_obstruction_insert_index(lines: List[str], xs_idx: int) -> int:
        """Choose a safe insertion point for a new blocked-obstruction block."""
        section_end = GeomCrossSection._find_xs_section_end(lines, xs_idx)
        for idx in range(xs_idx, section_end):
            if lines[idx].strip().startswith(GeomCrossSection.BLOCKED_OBSTRUCTION_TERMINATORS):
                return idx
        return section_end

    @staticmethod
    def _format_blocked_obstruction_value(value: float) -> str:
        """Format one blocked-obstruction scalar into an 8-character field."""
        return _format_fixed_width_value(
            float(value), width=GeomCrossSection.FIXED_WIDTH_COLUMN,
            normalize_negative_zero=False,
        )

    @staticmethod
    def _normalize_blocked_obstructions(obstructions: Any) -> List[Any]:
        """Normalize obstruction-like input to ``BlockedObstruction`` objects."""
        from ..fixit.obstructions import BlockedObstruction

        if obstructions is None:
            return []

        normalized = []

        if isinstance(obstructions, pd.DataFrame):
            column_map = {
                "start_sta": "start_sta",
                "Start Sta": "start_sta",
                "start_station": "start_sta",
                "left_station": "start_sta",
                "end_sta": "end_sta",
                "End Sta": "end_sta",
                "end_station": "end_sta",
                "right_station": "end_sta",
                "elevation": "elevation",
                "Elevation": "elevation",
            }
            renamed = obstructions.rename(
                columns={col: column_map[col] for col in obstructions.columns if col in column_map}
            )
            required = {"start_sta", "end_sta", "elevation"}
            missing = required - set(renamed.columns)
            if missing:
                raise ValueError(
                    "obstructions DataFrame must contain start_sta, end_sta, "
                    f"and elevation columns; missing {sorted(missing)}"
                )

            for _, row in renamed.iterrows():
                normalized.append(
                    BlockedObstruction(
                        start_sta=float(row["start_sta"]),
                        end_sta=float(row["end_sta"]),
                        elevation=float(row["elevation"]),
                    )
                )
            return normalized

        if isinstance(obstructions, BlockedObstruction):
            return [obstructions]

        if isinstance(obstructions, dict):
            obstructions = [obstructions]

        elif all(
            hasattr(obstructions, attr)
            for attr in ("start_sta", "end_sta", "elevation")
        ):
            obstructions = [obstructions]

        for obs in obstructions:
            if isinstance(obs, BlockedObstruction):
                normalized.append(obs)
            elif isinstance(obs, dict):
                normalized.append(
                    BlockedObstruction(
                        start_sta=float(obs.get("start_sta", obs.get("left_station"))),
                        end_sta=float(obs.get("end_sta", obs.get("right_station"))),
                        elevation=float(obs["elevation"]),
                    )
                )
            elif all(hasattr(obs, attr) for attr in ("start_sta", "end_sta", "elevation")):
                normalized.append(
                    BlockedObstruction(
                        start_sta=float(obs.start_sta),
                        end_sta=float(obs.end_sta),
                        elevation=float(obs.elevation),
                    )
                )
            else:
                start_sta, end_sta, elevation = obs
                normalized.append(
                    BlockedObstruction(
                        start_sta=float(start_sta),
                        end_sta=float(end_sta),
                        elevation=float(elevation),
                    )
                )

        return normalized

    @staticmethod
    def _insert_xs_keyword_line(lines: List[str],
                                xs_idx: int,
                                new_line: str,
                                prefer_after: Optional[List[str]] = None,
                                prefer_before: Optional[List[str]] = None) -> int:
        """
        Insert a cross-section keyword line without splitting fixed-width data blocks.

        The caller can prefer inserting after simple one-line keywords or before
        count/data keywords. If no anchor is found, the line is appended to the
        end of the cross-section block.
        """
        section_end = GeomCrossSection._find_xs_section_end(lines, xs_idx)

        if prefer_after:
            for keyword in prefer_after:
                for idx in range(xs_idx, section_end):
                    if lines[idx].startswith(keyword):
                        lines.insert(idx + 1, new_line)
                        return idx + 1

        if prefer_before:
            for keyword in prefer_before:
                for idx in range(xs_idx, section_end):
                    if lines[idx].startswith(keyword):
                        lines.insert(idx, new_line)
                        return idx

        lines.insert(section_end, new_line)
        return section_end

    @staticmethod
    def _bank_station_line(bank_left: float,
                           bank_right: float,
                           existing_line: Optional[str] = None) -> str:
        """Build a Bank Sta= line, preserving existing precision when available."""
        if existing_line:
            existing = GeomParser.extract_keyword_value(existing_line, "Bank Sta")
            existing_vals = [v.strip() for v in existing.split(',')]
            if len(existing_vals) >= 2:
                left = GeomCrossSection._format_numeric_like(bank_left, existing_vals[0])
                right = GeomCrossSection._format_numeric_like(bank_right, existing_vals[1])
                return f"Bank Sta={left},{right}\n"

        return (
            f"Bank Sta={GeomCrossSection._format_numeric(bank_left)},"
            f"{GeomCrossSection._format_numeric(bank_right)}\n"
        )

    @staticmethod
    def _exp_cntr_line(expansion: float,
                       contraction: float,
                       existing_line: Optional[str] = None) -> str:
        """Build an Exp/Cntr= line, preserving existing precision when available."""
        if existing_line:
            existing = GeomParser.extract_keyword_value(existing_line, "Exp/Cntr")
            existing_vals = [v.strip() for v in existing.split(',')]
            if len(existing_vals) >= 2:
                exp = GeomCrossSection._format_numeric_like(
                    expansion,
                    existing_vals[0],
                    min_decimals=GeomCrossSection._decimal_places_for_value(expansion)
                )
                cntr = GeomCrossSection._format_numeric_like(
                    contraction,
                    existing_vals[1],
                    min_decimals=GeomCrossSection._decimal_places_for_value(contraction)
                )
                return f"Exp/Cntr={exp},{cntr}\n"

        return (
            f"Exp/Cntr={GeomCrossSection._format_numeric(expansion)},"
            f"{GeomCrossSection._format_numeric(contraction)}\n"
        )


    @staticmethod
    def _is_missing_number(value) -> bool:
        """Return True for scalar missing numeric inputs."""
        if value is None:
            return True
        try:
            return bool(pd.isna(value))
        except TypeError:
            return False

    @staticmethod
    def _parse_levee_line(line: str) -> Tuple[float, float, float, float]:
        """
        Parse a HEC-RAS cross-section Levee= line.

        The observed XS format is:
        ``Levee=<left_flag>,<left_sta>,<left_elev>,<right_flag>,<right_sta>,<right_elev>,,``.
        A flag of ``-1`` means active; ``0`` or blank means the side is absent.
        """
        value_str = GeomParser.extract_keyword_value(line, "Levee")
        values = [v.strip() for v in value_str.split(',')]
        values.extend([''] * (8 - len(values)))

        def parse_side(flag_idx: int, sta_idx: int, elev_idx: int) -> Tuple[float, float]:
            flag = values[flag_idx]
            if not flag or flag == '0':
                return (math.nan, math.nan)

            station = values[sta_idx]
            elevation = values[elev_idx]
            if not station:
                return (math.nan, math.nan)

            return (float(station), float(elevation) if elevation else math.nan)

        left_station, left_elevation = parse_side(0, 1, 2)
        right_station, right_elevation = parse_side(3, 4, 5)
        return left_station, left_elevation, right_station, right_elevation

    @staticmethod
    def _levee_line(left_station: Optional[float] = None,
                    left_elevation: Optional[float] = None,
                    right_station: Optional[float] = None,
                    right_elevation: Optional[float] = None,
                    existing_line: Optional[str] = None) -> str:
        """Build a Levee= line, preserving existing numeric precision when possible."""
        existing_vals = []
        if existing_line:
            existing = GeomParser.extract_keyword_value(existing_line, "Levee")
            existing_vals = [v.strip() for v in existing.split(',')]
        existing_vals.extend([''] * (8 - len(existing_vals)))

        def format_value(value: float, original: str) -> str:
            min_decimals = GeomCrossSection._decimal_places_for_value(float(value))
            if original:
                return GeomCrossSection._format_numeric_like(
                    value,
                    original,
                    min_decimals=min_decimals
                )
            return GeomCrossSection._format_numeric(value)

        def side_tokens(station, elevation, sta_idx: int, elev_idx: int) -> List[str]:
            station_missing = GeomCrossSection._is_missing_number(station)
            elevation_missing = GeomCrossSection._is_missing_number(elevation)
            if station_missing and elevation_missing:
                return ['0', '', '']
            if station_missing:
                raise ValueError("Levee elevation requires a station")
            sta_str = format_value(float(station), existing_vals[sta_idx])
            elev_str = format_value(float(elevation), existing_vals[elev_idx]) if not elevation_missing else ''
            return ['-1', sta_str, elev_str]

        values = (
            side_tokens(left_station, left_elevation, 1, 2)
            + side_tokens(right_station, right_elevation, 4, 5)
            + ['', '']
        )
        return f"Levee={','.join(values)}\n"

    @staticmethod
    def _find_mann_block_end(lines: List[str], xs_idx: int) -> Optional[int]:
        """Return the insertion index immediately after the #Mann= data block."""
        section_end = GeomCrossSection._find_xs_section_end(lines, xs_idx)

        for idx in range(xs_idx, section_end):
            if lines[idx].startswith("#Mann="):
                value_str = GeomParser.extract_keyword_value(lines[idx], "#Mann")
                parts = [p.strip() for p in value_str.split(',')]
                count = int(parts[0]) if parts and parts[0] else 0
                return GeomCrossSection._find_mann_data_end(lines, idx, section_end, count)

        return None

    @staticmethod
    def _find_mann_data_end(
        lines: List[str],
        mann_idx: int,
        section_end: int,
        count: int,
    ) -> int:
        """Find the first line after a Manning's n fixed-width data block."""
        expected_values = max(int(count), 0) * 3
        if expected_values == 0:
            return mann_idx + 1

        values_read = 0
        data_end = mann_idx + 1
        for idx in range(mann_idx + 1, section_end):
            stripped = lines[idx].strip()
            if stripped and (
                stripped.startswith("Type RM Length L Ch R =")
                or stripped.startswith("River Reach=")
                or "=" in stripped
            ):
                break

            parsed_values = GeomParser.parse_fixed_width(
                lines[idx],
                column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
            )
            values_read += len(parsed_values)
            data_end = idx + 1
            if values_read >= expected_values:
                break

        return min(data_end, section_end)

    @staticmethod
    def _format_mannings_n_lines(mann_df: pd.DataFrame) -> List[str]:
        """
        Format Manning's n triplets using HEC-RAS-compatible 3-triplet wrapping.

        Station fields request two decimals and n-values three, reducing precision
        only when needed to fit. Unrepresentable values raise ValueError. The
        per-triplet change flag is written as zero unless a ChangeFlag column is
        supplied.
        """
        lines = []
        fields = []
        for _, row in mann_df.iterrows():
            change = row["ChangeFlag"] if "ChangeFlag" in mann_df.columns else 0.0
            fields.extend([
                _format_fixed_width_value(float(row['Station']), normalize_negative_zero=False),
                _format_fixed_width_value(float(row['n_value']), max_decimals=3, normalize_negative_zero=False),
                _format_fixed_width_value(float(change), max_decimals=0, normalize_negative_zero=False),
            ])

        for idx in range(0, len(fields), GeomCrossSection.MANNINGS_VALUES_PER_LINE):
            row_fields = fields[idx:idx + GeomCrossSection.MANNINGS_VALUES_PER_LINE]
            lines.append("".join(row_fields) + "\n")

        return lines

    @staticmethod
    def _prepare_station_elevation_df(sta_elev_df: pd.DataFrame,
                                      label: str = "sta_elev_df") -> pd.DataFrame:
        """Validate and normalize station/elevation input for interpolation."""
        if not isinstance(sta_elev_df, pd.DataFrame):
            raise ValueError(f"{label} must be a pandas DataFrame")
        if 'Station' not in sta_elev_df.columns or 'Elevation' not in sta_elev_df.columns:
            raise ValueError(f"{label} must have 'Station' and 'Elevation' columns")
        if len(sta_elev_df) < 2:
            raise ValueError(f"{label} must contain at least two points")

        df = sta_elev_df[['Station', 'Elevation']].copy()
        df['Station'] = pd.to_numeric(df['Station'], errors='raise')
        df['Elevation'] = pd.to_numeric(df['Elevation'], errors='raise')
        df = df.sort_values('Station').reset_index(drop=True)

        if df['Station'].duplicated().any():
            raise ValueError(f"{label} contains duplicate Station values")
        if float(df['Station'].iloc[0]) == float(df['Station'].iloc[-1]):
            raise ValueError(f"{label} station range must be greater than zero")

        return df

    @staticmethod
    def _station_fractions(stations: np.ndarray) -> np.ndarray:
        """Map station values to normalized lateral fractions from 0 to 1."""
        station_min = float(stations[0])
        station_max = float(stations[-1])
        return (stations - station_min) / (station_max - station_min)

    @staticmethod
    def _builder_kwargs(input_spec: Optional[Any], kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Merge a builder dataclass/mapping with direct keyword overrides."""
        values: Dict[str, Any] = {}
        if input_spec is not None:
            if is_dataclass(input_spec):
                values.update({
                    field.name: getattr(input_spec, field.name)
                    for field in fields(input_spec)
                })
            elif isinstance(input_spec, Mapping):
                values.update(dict(input_spec))
            else:
                raise ValueError(
                    "input_spec must be a CrossSectionBuildInput, dataclass, mapping, or None"
                )
        values.update({key: value for key, value in kwargs.items() if value is not None})
        valid_fields = {field.name for field in fields(CrossSectionBuildInput)}
        unknown = sorted(set(values) - valid_fields)
        if unknown:
            raise ValueError(f"Unknown cross-section builder argument(s): {unknown}")
        return values

    @staticmethod
    def _builder_error(fallback_messages: List[str], xs_id: str, message: str) -> None:
        """Record and ERROR-log a builder fallback with a stable XS identifier."""
        full_message = f"{xs_id}: {message}"
        fallback_messages.append(full_message)
        logger.error(full_message)

    @staticmethod
    def _extract_xy_points(line_like: Any) -> Optional[List[Tuple[float, float]]]:
        """Normalize a shapely line or sequence of XY pairs to plain tuples."""
        if line_like is None:
            return None
        if hasattr(line_like, "coords"):
            return [(float(x), float(y)) for x, y, *_ in line_like.coords]
        points = []
        try:
            for point in line_like:
                if len(point) < 2:
                    raise ValueError("Polyline points must contain x and y values")
                points.append((float(point[0]), float(point[1])))
        except TypeError as exc:
            raise ValueError("cut_line and river_centerline must be shapely lines or XY sequences") from exc
        if len(points) < 2:
            raise ValueError("Polyline inputs must contain at least two points")
        return points

    @staticmethod
    def _profile_from_terrain(
        cut_line: Any,
        terrain_profile: Optional[pd.DataFrame],
        rasmap_path: Optional[Union[str, Path]],
        geom_hdf_path: Optional[Union[str, Path]],
        filter_tolerance: float,
    ) -> Optional[pd.DataFrame]:
        """Return a normalized terrain profile from supplied data or RasTerrainMod."""
        if terrain_profile is not None:
            return GeomCrossSection._prepare_builder_profile_df(
                terrain_profile,
                "terrain_profile",
            )

        if rasmap_path is None or geom_hdf_path is None or cut_line is None:
            return None

        points = GeomCrossSection._extract_xy_points(cut_line)
        if not points:
            return None

        try:
            from ..terrain.RasTerrainMod import RasTerrainMod
        except Exception as exc:
            raise ImportError(
                "RasTerrainMod is required to sample terrain from rasmap_path and geom_hdf_path"
            ) from exc

        x_coords = [point[0] for point in points]
        y_coords = [point[1] for point in points]
        sampled = RasTerrainMod.get_terrain_profile(
            rasmap_path,
            geom_hdf_path,
            x_coords,
            y_coords,
            filter_tolerance=filter_tolerance,
        )
        return GeomCrossSection._prepare_builder_profile_df(sampled, "terrain_profile")

    @staticmethod
    def _prepare_builder_profile_df(profile_df: pd.DataFrame, label: str) -> pd.DataFrame:
        """Normalize builder profile columns to Station/Elevation."""
        if not isinstance(profile_df, pd.DataFrame):
            raise ValueError(f"{label} must be a pandas DataFrame")

        lower_map = {str(col).lower(): col for col in profile_df.columns}
        station_col = lower_map.get("station")
        elevation_col = lower_map.get("elevation")
        if station_col is None or elevation_col is None:
            raise ValueError(f"{label} must have station/elevation columns")

        df = pd.DataFrame({
            "Station": pd.to_numeric(profile_df[station_col], errors="raise"),
            "Elevation": pd.to_numeric(profile_df[elevation_col], errors="raise"),
        })
        df = df[np.isfinite(df["Station"]) & np.isfinite(df["Elevation"])]
        df = df.sort_values("Station").drop_duplicates("Station").reset_index(drop=True)
        return GeomCrossSection._prepare_station_elevation_df(df, label)

    @staticmethod
    def _profile_from_adjacent_sections(
        geom_file: Optional[Union[str, Path]],
        river: str,
        reach: str,
        upstream_rs: Optional[str],
        downstream_rs: Optional[str],
        upstream_profile: Optional[pd.DataFrame],
        downstream_profile: Optional[pd.DataFrame],
        ratio: float,
        max_points: int,
    ) -> Optional[pd.DataFrame]:
        """Build station/elevation by interpolating adjacent cross sections."""
        if upstream_profile is not None and downstream_profile is not None:
            return GeomCrossSection.interpolate_station_elevation(
                GeomCrossSection._prepare_builder_profile_df(upstream_profile, "upstream_profile"),
                GeomCrossSection._prepare_builder_profile_df(downstream_profile, "downstream_profile"),
                ratio=ratio,
                max_points=max_points,
            )[["Station", "Elevation"]]

        if geom_file is not None and upstream_rs is not None and downstream_rs is not None:
            return GeomCrossSection.interpolate_cross_section(
                geom_file,
                river,
                reach,
                upstream_rs,
                downstream_rs,
                ratio=ratio,
                max_points=max_points,
            )[["Station", "Elevation"]]

        return None

    @staticmethod
    def _resolve_reach_lengths(
        reach_lengths: Optional[Any],
        length_left: Optional[float],
        length_channel: Optional[float],
        length_right: Optional[float],
        xs_id: str,
        fallback_messages: List[str],
    ) -> CrossSectionReachLengths:
        """Resolve reach lengths with a valid all-zero fallback."""
        if isinstance(reach_lengths, CrossSectionReachLengths):
            return reach_lengths
        if isinstance(reach_lengths, Mapping):
            length_left = reach_lengths.get("left", reach_lengths.get("Length_Left", length_left))
            length_channel = reach_lengths.get(
                "channel",
                reach_lengths.get("Length_Channel", length_channel),
            )
            length_right = reach_lengths.get("right", reach_lengths.get("Length_Right", length_right))
        elif reach_lengths is not None:
            values = list(reach_lengths)
            if len(values) != 3:
                raise ValueError("reach_lengths must contain left, channel, and right values")
            length_left, length_channel, length_right = values

        if length_left is None or length_channel is None or length_right is None:
            GeomCrossSection._builder_error(
                fallback_messages,
                xs_id,
                "reach lengths missing; using default LOB/MC/ROB lengths 0.0, 0.0, 0.0",
            )
            length_left = 0.0 if length_left is None else length_left
            length_channel = 0.0 if length_channel is None else length_channel
            length_right = 0.0 if length_right is None else length_right

        return CrossSectionReachLengths(
            left=float(length_left),
            channel=float(length_channel),
            right=float(length_right),
        )

    @staticmethod
    def _resolve_bank_input(
        bank_stations: Optional[Any],
        bank_left: Optional[float],
        bank_right: Optional[float],
        bank_left_elevation: Optional[float],
        bank_right_elevation: Optional[float],
    ) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        """Normalize bank station inputs from dataclass, mapping, sequence, or kwargs."""
        if isinstance(bank_stations, CrossSectionBankStations):
            bank_left = bank_stations.left_station
            bank_right = bank_stations.right_station
            bank_left_elevation = bank_stations.left_elevation
            bank_right_elevation = bank_stations.right_elevation
        elif isinstance(bank_stations, Mapping):
            bank_left = bank_stations.get(
                "left_station",
                bank_stations.get("bank_left", bank_stations.get("left", bank_left)),
            )
            bank_right = bank_stations.get(
                "right_station",
                bank_stations.get("bank_right", bank_stations.get("right", bank_right)),
            )
            bank_left_elevation = bank_stations.get(
                "left_elevation",
                bank_stations.get("bank_left_elevation", bank_left_elevation),
            )
            bank_right_elevation = bank_stations.get(
                "right_elevation",
                bank_stations.get("bank_right_elevation", bank_right_elevation),
            )
        elif bank_stations is not None:
            values = list(bank_stations)
            if len(values) not in (2, 4):
                raise ValueError("bank_stations must contain 2 station values or 4 station/elevation values")
            bank_left, bank_right = values[:2]
            if len(values) == 4:
                bank_left_elevation, bank_right_elevation = values[2:]

        return bank_left, bank_right, bank_left_elevation, bank_right_elevation

    @staticmethod
    def _center_station_from_intersection(
        cut_line: Any,
        river_centerline: Any,
        profile_df: pd.DataFrame,
    ) -> Optional[float]:
        """Project the river-centerline/cut-line intersection onto the XS station axis."""
        if cut_line is None or river_centerline is None:
            return None

        try:
            from shapely.geometry import LineString, Point
        except ImportError:
            return None

        def to_line(value: Any) -> LineString:
            if hasattr(value, "coords"):
                return value
            points = GeomCrossSection._extract_xy_points(value)
            return LineString(points)

        cut = to_line(cut_line)
        centerline = to_line(river_centerline)
        if cut.is_empty or centerline.is_empty:
            return None

        intersection = cut.intersection(centerline)
        if intersection.is_empty:
            return None
        if hasattr(intersection, "geoms"):
            points = [geom for geom in intersection.geoms if isinstance(geom, Point)]
            if points:
                middle = cut.interpolate(0.5, normalized=True)
                point = min(points, key=lambda item: item.distance(middle))
            else:
                point = intersection.centroid
        elif isinstance(intersection, Point):
            point = intersection
        else:
            point = intersection.centroid

        fraction = cut.project(point) / cut.length if cut.length else 0.5
        station_min = float(profile_df["Station"].iloc[0])
        station_max = float(profile_df["Station"].iloc[-1])
        return station_min + fraction * (station_max - station_min)

    @staticmethod
    def _derive_default_bank_stations(
        profile_df: pd.DataFrame,
        center_station: float,
        default_width: float,
    ) -> Tuple[float, float]:
        """Derive valid default bank stations around a center station."""
        station_min = float(profile_df["Station"].iloc[0])
        station_max = float(profile_df["Station"].iloc[-1])
        if station_max <= station_min:
            raise ValueError("station/elevation range must be greater than zero")

        width = min(float(default_width), station_max - station_min)
        if width <= 0:
            raise ValueError("default_main_channel_width must be positive")
        half_width = width / 2.0
        center = min(max(float(center_station), station_min + half_width), station_max - half_width)
        left = center - half_width
        right = center + half_width

        if left <= station_min and right >= station_max:
            margin = (station_max - station_min) * 0.001
            left = station_min + margin
            right = station_max - margin

        if left >= right:
            raise ValueError("Could not derive valid default bank stations")
        return left, right

    @staticmethod
    def _resolve_bank_stations(
        profile_df: pd.DataFrame,
        terrain_profile: Optional[pd.DataFrame],
        cut_line: Any,
        river_centerline: Any,
        bank_stations: Optional[Any],
        bank_left: Optional[float],
        bank_right: Optional[float],
        bank_left_elevation: Optional[float],
        bank_right_elevation: Optional[float],
        default_width: float,
        xs_id: str,
        fallback_messages: List[str],
    ) -> CrossSectionBankStations:
        """Resolve complete bank station/elevation values."""
        bank_left, bank_right, bank_left_elevation, bank_right_elevation = (
            GeomCrossSection._resolve_bank_input(
                bank_stations,
                bank_left,
                bank_right,
                bank_left_elevation,
                bank_right_elevation,
            )
        )

        bank_source = "user"
        if bank_left is None or bank_right is None:
            center_station = GeomCrossSection._center_station_from_intersection(
                cut_line,
                river_centerline,
                profile_df,
            )
            if center_station is None:
                center_station = float(
                    profile_df.loc[profile_df["Elevation"].idxmin(), "Station"]
                )
                GeomCrossSection._builder_error(
                    fallback_messages,
                    xs_id,
                    "bank stations missing and no river-centerline intersection was available; "
                    f"using thalweg station {center_station:g} as default center",
                )

            bank_left, bank_right = GeomCrossSection._derive_default_bank_stations(
                profile_df,
                center_station,
                default_width,
            )
            bank_source = "default_centerline"
            GeomCrossSection._builder_error(
                fallback_messages,
                xs_id,
                "bank stations missing; using river-centerline/default main-channel "
                f"width fallback with MC width {float(default_width):g}",
            )

        bank_left = float(bank_left)
        bank_right = float(bank_right)
        if bank_left >= bank_right:
            raise ValueError(f"Left bank ({bank_left}) must be < right bank ({bank_right})")

        def interp_elevation(source_profile: pd.DataFrame, station: float) -> float:
            return float(np.interp(
                station,
                source_profile["Station"].to_numpy(dtype=float),
                source_profile["Elevation"].to_numpy(dtype=float),
            ))

        if bank_left_elevation is None or bank_right_elevation is None:
            if terrain_profile is not None:
                if bank_left_elevation is None:
                    bank_left_elevation = interp_elevation(terrain_profile, bank_left)
                if bank_right_elevation is None:
                    bank_right_elevation = interp_elevation(terrain_profile, bank_right)
                if bank_source == "user":
                    bank_source = "user_station_terrain_elevation"
                GeomCrossSection._builder_error(
                    fallback_messages,
                    xs_id,
                    "bank elevations missing; interpolated LOB/ROB elevations from terrain profile",
                )
            else:
                if bank_left_elevation is None:
                    bank_left_elevation = interp_elevation(profile_df, bank_left)
                if bank_right_elevation is None:
                    bank_right_elevation = interp_elevation(profile_df, bank_right)
                if bank_source == "user":
                    bank_source = "user_station_profile_elevation"
                GeomCrossSection._builder_error(
                    fallback_messages,
                    xs_id,
                    "terrain unavailable for bank elevations; interpolated LOB/ROB elevations "
                    "from station/elevation profile",
                )

        return CrossSectionBankStations(
            left_station=bank_left,
            right_station=bank_right,
            left_elevation=float(bank_left_elevation),
            right_elevation=float(bank_right_elevation),
            source=bank_source,
        )

    @staticmethod
    def _normalize_mannings_input(
        mannings_n: Optional[Any],
        n_lob: Optional[float],
        n_channel: Optional[float],
        n_rob: Optional[float],
    ) -> Optional[CrossSectionManningsN]:
        """Normalize user Manning's n input, returning None when incomplete."""
        source = "user"
        if isinstance(mannings_n, CrossSectionManningsN):
            return mannings_n
        if isinstance(mannings_n, Mapping):
            n_lob = mannings_n.get("lob", mannings_n.get("LOB", n_lob))
            n_channel = mannings_n.get(
                "channel",
                mannings_n.get("mc", mannings_n.get("MC", mannings_n.get("main_channel", n_channel))),
            )
            n_rob = mannings_n.get("rob", mannings_n.get("ROB", n_rob))
            source = str(mannings_n.get("source", "user"))
        elif mannings_n is not None:
            values = list(mannings_n)
            if len(values) != 3:
                raise ValueError("mannings_n must contain LOB, channel, and ROB values")
            n_lob, n_channel, n_rob = values

        if n_lob is None or n_channel is None or n_rob is None:
            return None

        return CrossSectionManningsN(
            lob=float(n_lob),
            channel=float(n_channel),
            rob=float(n_rob),
            source=source,
        )

    @staticmethod
    def _lookup_landcover_n(value: Any, table: Optional[pd.DataFrame]) -> Optional[float]:
        """Map a land-cover sample value or class name to Manning's n."""
        if value is None:
            return None
        try:
            numeric = float(value)
            if numeric > 0:
                return numeric
        except (TypeError, ValueError):
            pass

        if table is None or table.empty:
            return None
        if "Land Cover Name" not in table.columns:
            return None

        n_col = None
        for candidate in (
            "Base Mannings n Value",
            "Base Manning's n Value",
            "ManningsN",
            "Manning's n",
            "n_value",
        ):
            if candidate in table.columns:
                n_col = candidate
                break
        if n_col is None:
            return None

        matches = table[
            table["Land Cover Name"].astype(str).str.casefold() == str(value).casefold()
        ]
        if matches.empty:
            return None
        return float(matches.iloc[0][n_col])

    @staticmethod
    def _mannings_from_landcover(
        landcover_samples: Optional[Any],
        landcover_table: Optional[pd.DataFrame],
        landcover_geom_file: Optional[Union[str, Path]],
        landcover_sampler: Optional[Callable[..., Any]],
        cut_line: Any,
        profile_df: pd.DataFrame,
        banks: CrossSectionBankStations,
    ) -> Optional[CrossSectionManningsN]:
        """Resolve Manning's n values from supplied land-cover samples/table."""
        samples = None
        if landcover_sampler is not None:
            samples = landcover_sampler(
                cut_line=cut_line,
                station_elevation=profile_df,
                bank_stations=banks,
            )
        elif landcover_samples is not None:
            samples = landcover_samples

        if samples is None:
            return None

        table = landcover_table
        if table is None and landcover_geom_file is not None:
            from .GeomLandCover import GeomLandCover
            table = GeomLandCover.get_base_mannings_n(landcover_geom_file)

        if isinstance(samples, Mapping):
            sample_lookup = {str(key).casefold(): value for key, value in samples.items()}
            lob_sample = sample_lookup.get("lob")
            channel_sample = sample_lookup.get(
                "channel",
                sample_lookup.get("mc", sample_lookup.get("main_channel")),
            )
            rob_sample = sample_lookup.get("rob")
        else:
            sample_values = list(samples)
            if len(sample_values) != 3:
                raise ValueError("landcover_samples must contain LOB, channel, and ROB samples")
            lob_sample, channel_sample, rob_sample = sample_values

        lob = GeomCrossSection._lookup_landcover_n(lob_sample, table)
        channel = GeomCrossSection._lookup_landcover_n(channel_sample, table)
        rob = GeomCrossSection._lookup_landcover_n(rob_sample, table)
        if lob is None or channel is None or rob is None:
            return None

        return CrossSectionManningsN(lob=lob, channel=channel, rob=rob, source="landcover")

    @staticmethod
    def _mannings_summary(mann_df: pd.DataFrame) -> Optional[CrossSectionManningsN]:
        """Collapse a Manning's n breakpoint table to LOB/Channel/ROB values."""
        if mann_df is None or mann_df.empty:
            return None

        lookup = {}
        if "Subsection" in mann_df.columns:
            for subsection, key in (("LOB", "lob"), ("Channel", "channel"), ("ROB", "rob")):
                subset = mann_df[mann_df["Subsection"].astype(str).str.casefold() == subsection.casefold()]
                if not subset.empty:
                    lookup[key] = float(subset.iloc[0]["n_value"])
        else:
            values = mann_df["n_value"].tolist() if "n_value" in mann_df.columns else []
            if len(values) >= 3:
                lookup = {"lob": values[0], "channel": values[1], "rob": values[2]}

        if {"lob", "channel", "rob"}.issubset(lookup):
            return CrossSectionManningsN(
                lob=float(lookup["lob"]),
                channel=float(lookup["channel"]),
                rob=float(lookup["rob"]),
                source="neighbor",
            )
        return None

    @staticmethod
    def _mannings_from_neighbors(
        geom_file: Optional[Union[str, Path]],
        river: str,
        reach: str,
        upstream_rs: Optional[str],
        downstream_rs: Optional[str],
        upstream_mannings: Optional[Any],
        downstream_mannings: Optional[Any],
        ratio: float,
    ) -> Optional[CrossSectionManningsN]:
        """Interpolate Manning's n values from upstream/downstream cross sections."""
        upstream = GeomCrossSection._normalize_mannings_input(upstream_mannings, None, None, None)
        downstream = GeomCrossSection._normalize_mannings_input(downstream_mannings, None, None, None)

        if upstream is None and isinstance(upstream_mannings, pd.DataFrame):
            upstream = GeomCrossSection._mannings_summary(upstream_mannings)
        if downstream is None and isinstance(downstream_mannings, pd.DataFrame):
            downstream = GeomCrossSection._mannings_summary(downstream_mannings)

        if upstream is None and geom_file is not None and upstream_rs is not None:
            upstream = GeomCrossSection._mannings_summary(
                GeomCrossSection.get_mannings_n(geom_file, river, reach, upstream_rs)
            )
        if downstream is None and geom_file is not None and downstream_rs is not None:
            downstream = GeomCrossSection._mannings_summary(
                GeomCrossSection.get_mannings_n(geom_file, river, reach, downstream_rs)
            )

        if upstream is None or downstream is None:
            return None

        ratio = float(ratio)
        return CrossSectionManningsN(
            lob=upstream.lob + ratio * (downstream.lob - upstream.lob),
            channel=upstream.channel + ratio * (downstream.channel - upstream.channel),
            rob=upstream.rob + ratio * (downstream.rob - upstream.rob),
            source="neighbor",
        )

    @staticmethod
    def _resolve_mannings_n(
        strategy: str,
        user_mannings: Optional[CrossSectionManningsN],
        landcover_mannings: Optional[CrossSectionManningsN],
        neighbor_mannings: Optional[CrossSectionManningsN],
        default_channel: float,
        default_overbank: float,
        xs_id: str,
        fallback_messages: List[str],
    ) -> CrossSectionManningsN:
        """Resolve Manning's n according to the requested strategy."""
        strategy = (strategy or "auto").lower()
        if strategy == "user":
            ordered = [user_mannings, landcover_mannings, neighbor_mannings]
        elif strategy in ("landcover", "land_cover"):
            ordered = [landcover_mannings, neighbor_mannings, user_mannings]
        elif strategy in ("neighbor", "adjacent", "interpolate"):
            ordered = [neighbor_mannings, user_mannings, landcover_mannings]
        elif strategy == "default":
            ordered = []
        else:
            ordered = [landcover_mannings, neighbor_mannings, user_mannings]

        for candidate in ordered:
            if candidate is not None:
                return candidate

        GeomCrossSection._builder_error(
            fallback_messages,
            xs_id,
            "Manning's n data missing; using default fallback "
            f"MC={float(default_channel):g}, LOB=ROB={float(default_overbank):g}",
        )
        return CrossSectionManningsN(
            lob=float(default_overbank),
            channel=float(default_channel),
            rob=float(default_overbank),
            source="default",
        )

    @staticmethod
    def _mannings_breakpoints(
        profile_df: pd.DataFrame,
        banks: CrossSectionBankStations,
        mannings: CrossSectionManningsN,
    ) -> pd.DataFrame:
        """Build the three required HEC-RAS Manning's n breakpoints."""
        station_min = float(profile_df["Station"].iloc[0])
        return pd.DataFrame({
            "Station": [station_min, banks.left_station, banks.right_station],
            "n_value": [mannings.lob, mannings.channel, mannings.rob],
            "Subsection": ["LOB", "Channel", "ROB"],
            "Source": [mannings.source] * 3,
        })

    @staticmethod
    def _insert_bank_station_elevations(
        sta_elev_df: pd.DataFrame,
        banks: CrossSectionBankStations,
        tolerance: float = 0.005,
    ) -> pd.DataFrame:
        """Ensure resolved bank stations are exact profile points with resolved elevations."""
        result_df = GeomCrossSection._prepare_station_elevation_df(sta_elev_df)

        for bank_sta, bank_elev, label in (
            (banks.left_station, banks.left_elevation, "left"),
            (banks.right_station, banks.right_elevation, "right"),
        ):
            stations = result_df["Station"].to_numpy(dtype=float)
            min_station = float(stations[0])
            max_station = float(stations[-1])
            if bank_sta < min_station - tolerance or bank_sta > max_station + tolerance:
                raise ValueError(
                    f"{label.title()} bank station ({bank_sta}) must be within "
                    f"station/elevation range {min_station:g} to {max_station:g}"
                )

            diffs = np.abs(stations - float(bank_sta))
            nearest_idx = int(np.argmin(diffs))
            if diffs[nearest_idx] <= tolerance:
                result_df.loc[nearest_idx, "Station"] = float(bank_sta)
                result_df.loc[nearest_idx, "Elevation"] = float(bank_elev)
            else:
                result_df = pd.concat(
                    [
                        result_df,
                        pd.DataFrame({
                            "Station": [float(bank_sta)],
                            "Elevation": [float(bank_elev)],
                        }),
                    ],
                    ignore_index=True,
                )
                result_df = result_df.sort_values("Station").reset_index(drop=True)

        return result_df

    @staticmethod
    def _reduce_station_elevation_points(
        sta_elev_df: pd.DataFrame,
        preserve_stations: Optional[Sequence[float]] = None,
        max_points: int = MAX_XS_POINTS,
    ) -> pd.DataFrame:
        """
        Reduce station/elevation points while preserving hydraulic control points.

        The reduction is a Douglas-Peucker-style max-error selection by station.
        It always keeps endpoints, supplied bank stations, the thalweg, and the
        strongest slope-break candidates before filling remaining points by
        largest vertical deviation from adjacent retained segments.
        """
        df = GeomCrossSection._prepare_station_elevation_df(sta_elev_df)
        max_points = int(max_points)
        if max_points < 2:
            raise ValueError("max_points must be at least 2")
        if max_points > GeomCrossSection.MAX_XS_POINTS:
            raise ValueError(
                f"max_points ({max_points}) exceeds HEC-RAS limit of "
                f"{GeomCrossSection.MAX_XS_POINTS}"
            )
        if len(df) <= max_points:
            return df.reset_index(drop=True)

        stations = df["Station"].to_numpy(dtype=float)
        elevations = df["Elevation"].to_numpy(dtype=float)
        selected = {0, len(df) - 1, int(np.argmin(elevations))}

        if preserve_stations:
            for station in preserve_stations:
                idx = int(np.argmin(np.abs(stations - float(station))))
                selected.add(idx)

        if len(df) > 2 and max_points > len(selected):
            slopes = np.diff(elevations) / np.diff(stations)
            finite = np.isfinite(slopes)
            if np.any(finite) and len(slopes) > 1:
                slope_change = np.abs(np.diff(np.where(finite, slopes, 0.0)))
                slope_budget = max(1, min(50, max_points // 10, max_points - len(selected)))
                for local_idx in np.argsort(slope_change)[::-1][:slope_budget]:
                    selected.add(int(local_idx) + 1)
                    if len(selected) >= max_points:
                        break

        if len(selected) > max_points:
            critical = [0, len(df) - 1, int(np.argmin(elevations))]
            if preserve_stations:
                for station in preserve_stations:
                    critical.append(int(np.argmin(np.abs(stations - float(station)))))
            selected = set(dict.fromkeys(critical[:max_points]))

        selected_list = sorted(selected)
        while len(selected_list) < max_points:
            best_error = -1.0
            best_idx = None

            for left_idx, right_idx in zip(selected_list[:-1], selected_list[1:]):
                if right_idx - left_idx <= 1:
                    continue
                x0 = stations[left_idx]
                x1 = stations[right_idx]
                y0 = elevations[left_idx]
                y1 = elevations[right_idx]
                interior = np.arange(left_idx + 1, right_idx)
                line_y = np.interp(stations[interior], [x0, x1], [y0, y1])
                errors = np.abs(elevations[interior] - line_y)
                local_pos = int(np.argmax(errors))
                if float(errors[local_pos]) > best_error:
                    best_error = float(errors[local_pos])
                    best_idx = int(interior[local_pos])

            if best_idx is None:
                break
            selected_list.append(best_idx)
            selected_list = sorted(set(selected_list))

        return df.iloc[selected_list].reset_index(drop=True)

    @staticmethod
    def _format_cross_section_entry(
        river: str,
        reach: str,
        rs: str,
        sta_elev_df: pd.DataFrame,
        banks: CrossSectionBankStations,
        mann_df: pd.DataFrame,
        reach_lengths: CrossSectionReachLengths,
        cut_line: Optional[Any] = None,
        include_gis_cut_line: bool = True,
    ) -> List[str]:
        """Format a complete HEC-RAS Type 1 cross-section geometry block."""
        lines = [
            (
                "Type RM Length L Ch R = 1 ,"
                f"{rs},{reach_lengths.left:8.2f},{reach_lengths.channel:8.2f},"
                f"{reach_lengths.right:8.2f}\n"
            ),
            GeomCrossSection._bank_station_line(banks.left_station, banks.right_station),
        ]

        if include_gis_cut_line and cut_line is not None:
            points = GeomCrossSection._extract_xy_points(cut_line)
            if points:
                xy_values = []
                for x_value, y_value in points:
                    xy_values.extend([x_value, y_value])
                lines.append(f"XS GIS Cut Line= {len(points)}\n")
                lines.extend(
                    GeomParser.format_fixed_width(
                        xy_values,
                        column_width=16,
                        values_per_line=4,
                        precision=2,
                    )
                )

        sta_elev_values = []
        for _, row in sta_elev_df.iterrows():
            sta_elev_values.extend([float(row["Station"]), float(row["Elevation"])])
        lines.append(f"#Sta/Elev= {len(sta_elev_df)}\n")
        lines.extend(
            GeomParser.format_fixed_width(
                sta_elev_values,
                column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
                values_per_line=GeomCrossSection.VALUES_PER_LINE,
                precision=2,
            )
        )

        mann_values = []
        for _, row in mann_df.iterrows():
            mann_values.extend([float(row["Station"]), float(row["n_value"]), 0.0])
        lines.append(f"#Mann= {len(mann_df)} , 0 , 0\n")
        lines.extend(
            GeomParser.format_fixed_width(
                mann_values,
                column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
                values_per_line=GeomCrossSection.VALUES_PER_LINE,
                precision=2,
            )
        )
        return lines

    # ========== PUBLIC API METHODS ==========

    @staticmethod
    @log_call
    def build_cross_section(
        input_spec: Optional[CrossSectionBuildInput] = None,
        **kwargs,
    ) -> CrossSectionBuildResult:
        """
        Build a complete, valid HEC-RAS Type 1 cross-section entry.

        The builder accepts either a :class:`CrossSectionBuildInput` dataclass
        or flexible keyword arguments. It resolves station/elevation data, bank
        stations/elevations, Manning's n values, and reach lengths, then returns
        formatted geometry-file lines. Fallbacks always produce complete geometry
        and are logged at ERROR level with the ``river/reach/RS`` identifier.

        Station/elevation resolution:
            1. ``station_elevation`` DataFrame when supplied.
            2. Terrain profile from ``terrain_profile`` or
               ``RasTerrainMod.get_terrain_profile(rasmap_path, geom_hdf_path)``.
            3. Interpolation from adjacent cross sections using supplied
               upstream/downstream profiles or ``geom_file`` + source RS values.

        Bank station resolution:
            1. Caller-specified station and elevation values.
            2. Caller-specified stations with elevations from terrain.
            3. River-centerline/cut-line intersection with default 20-unit
               main-channel width.
            4. Bank elevations interpolated from the station/elevation profile
               when terrain is unavailable.

        Manning's n resolution follows ``mannings_strategy``:
            - ``auto``/``landcover``: land cover, neighbor interpolation, user,
                defaults.
            - ``neighbor``/``adjacent``: neighbor interpolation, user, land cover,
                defaults.
            - ``user``: user, land cover, neighbor, defaults.
            - ``default``: logged defaults only.

        Parameters:
            input_spec: Optional dataclass or mapping of builder inputs.
            **kwargs (Any): Builder fields; see :class:`CrossSectionBuildInput`.

        Returns:
            CrossSectionBuildResult with resolved DataFrames and formatted lines.

        Raises:
            ValueError: If required geometry cannot be resolved or inputs are invalid.
        """
        values = GeomCrossSection._builder_kwargs(input_spec, kwargs)

        river = str(values.get("river", "")).strip()
        reach = str(values.get("reach", "")).strip()
        rs = str(values.get("rs", "")).strip()
        if not river or not reach or not rs:
            raise ValueError("river, reach, and rs are required")

        xs_id = GeomCrossSection._make_xs_id(river, reach, rs)
        fallback_messages: List[str] = []

        strategy = values.get("strategy")
        station_strategy = values.get("station_elevation_strategy", "auto")
        bank_strategy = values.get("bank_strategy", "auto")
        mannings_strategy = values.get("mannings_strategy", "auto")
        if strategy is not None:
            strategy_l = str(strategy).lower()
            if station_strategy == "auto" and strategy_l in ("user", "terrain", "adjacent"):
                station_strategy = strategy_l
            if bank_strategy == "auto" and strategy_l in ("user", "centerline", "auto"):
                bank_strategy = strategy_l
            if mannings_strategy == "auto" and strategy_l in (
                "user",
                "landcover",
                "neighbor",
                "adjacent",
                "default",
            ):
                mannings_strategy = strategy_l

        max_points = int(values.get("max_points", GeomCrossSection.MAX_XS_POINTS))
        if max_points > GeomCrossSection.MAX_XS_POINTS:
            raise ValueError(
                f"max_points ({max_points}) exceeds HEC-RAS limit of "
                f"{GeomCrossSection.MAX_XS_POINTS}"
            )

        explicit_profile = values.get("station_elevation")
        if explicit_profile is not None:
            profile_df = GeomCrossSection._prepare_builder_profile_df(
                explicit_profile,
                "station_elevation",
            )
        else:
            profile_df = None

        terrain_profile = GeomCrossSection._profile_from_terrain(
            values.get("cut_line"),
            values.get("terrain_profile"),
            values.get("rasmap_path"),
            values.get("geom_hdf_path"),
            float(values.get("terrain_filter_tolerance", 0.01)),
        )

        station_strategy = str(station_strategy or "auto").lower()
        if profile_df is None:
            if station_strategy in ("terrain", "auto") and terrain_profile is not None:
                profile_df = terrain_profile
            else:
                adjacent_profile = GeomCrossSection._profile_from_adjacent_sections(
                    values.get("geom_file"),
                    river,
                    reach,
                    values.get("upstream_rs"),
                    values.get("downstream_rs"),
                    values.get("upstream_profile"),
                    values.get("downstream_profile"),
                    float(values.get("interpolation_ratio", 0.5)),
                    max_points=max_points,
                )
                if adjacent_profile is not None:
                    profile_df = adjacent_profile
                    GeomCrossSection._builder_error(
                        fallback_messages,
                        xs_id,
                        "station/elevation terrain data missing; interpolated profile "
                        "from adjacent cross sections",
                    )

        if profile_df is None:
            raise ValueError(
                "station/elevation could not be resolved from explicit data, terrain, "
                "or adjacent cross sections"
            )

        force_centerline_banks = str(bank_strategy or "auto").lower() in (
            "centerline",
            "auto_centerline",
        )
        banks = GeomCrossSection._resolve_bank_stations(
            profile_df=profile_df,
            terrain_profile=terrain_profile,
            cut_line=values.get("cut_line"),
            river_centerline=values.get("river_centerline"),
            bank_stations=None if force_centerline_banks else values.get("bank_stations"),
            bank_left=None if force_centerline_banks else values.get("bank_left"),
            bank_right=None if force_centerline_banks else values.get("bank_right"),
            bank_left_elevation=None if force_centerline_banks else values.get("bank_left_elevation"),
            bank_right_elevation=None if force_centerline_banks else values.get("bank_right_elevation"),
            default_width=float(values.get("default_main_channel_width", 20.0)),
            xs_id=xs_id,
            fallback_messages=fallback_messages,
        )

        profile_with_banks = GeomCrossSection._insert_bank_station_elevations(profile_df, banks)
        reduced_profile = GeomCrossSection._reduce_station_elevation_points(
            profile_with_banks,
            preserve_stations=[banks.left_station, banks.right_station],
            max_points=max_points,
        )

        # The reduction keeps bank stations by index. Re-run exact insertion to
        # guard against any floating-point drift from simplification.
        reduced_profile = GeomCrossSection._insert_bank_station_elevations(
            reduced_profile,
            banks,
        )
        if len(reduced_profile) > max_points:
            reduced_profile = GeomCrossSection._reduce_station_elevation_points(
                reduced_profile,
                preserve_stations=[banks.left_station, banks.right_station],
                max_points=max_points,
            )

        user_mannings = GeomCrossSection._normalize_mannings_input(
            values.get("mannings_n"),
            values.get("n_lob"),
            values.get("n_channel"),
            values.get("n_rob"),
        )

        full_user_inputs = (
            explicit_profile is not None
            and values.get("reach_lengths") is not None
            and user_mannings is not None
            and values.get("bank_stations") is not None
        )
        if full_user_inputs and str(mannings_strategy).lower() == "auto":
            mannings_strategy = "user"

        landcover_mannings = GeomCrossSection._mannings_from_landcover(
            values.get("landcover_samples"),
            values.get("landcover_table"),
            values.get("landcover_geom_file"),
            values.get("landcover_sampler"),
            values.get("cut_line"),
            reduced_profile,
            banks,
        )
        neighbor_mannings = GeomCrossSection._mannings_from_neighbors(
            values.get("geom_file"),
            river,
            reach,
            values.get("upstream_rs"),
            values.get("downstream_rs"),
            values.get("upstream_mannings"),
            values.get("downstream_mannings"),
            float(values.get("interpolation_ratio", 0.5)),
        )
        resolved_mannings = GeomCrossSection._resolve_mannings_n(
            str(mannings_strategy),
            user_mannings,
            landcover_mannings,
            neighbor_mannings,
            float(values.get("default_n_channel", 0.06)),
            float(values.get("default_n_overbank", 0.08)),
            xs_id,
            fallback_messages,
        )
        mann_df = GeomCrossSection._mannings_breakpoints(
            reduced_profile,
            banks,
            resolved_mannings,
        )

        reach_lengths = GeomCrossSection._resolve_reach_lengths(
            values.get("reach_lengths"),
            values.get("length_left"),
            values.get("length_channel"),
            values.get("length_right"),
            xs_id,
            fallback_messages,
        )

        lines = GeomCrossSection._format_cross_section_entry(
            river,
            reach,
            rs,
            reduced_profile,
            banks,
            mann_df,
            reach_lengths,
            cut_line=values.get("cut_line"),
            include_gis_cut_line=bool(values.get("include_gis_cut_line", True)),
        )

        return CrossSectionBuildResult(
            river=river,
            reach=reach,
            rs=rs,
            station_elevation=reduced_profile,
            bank_stations=banks,
            mannings_n=mann_df,
            reach_lengths=reach_lengths,
            lines=lines,
            fallback_messages=fallback_messages,
        )

    @staticmethod
    @log_call
    def get_cross_sections(geom_file: Union[str, Path],
                          river: Optional[str] = None,
                          reach: Optional[str] = None) -> pd.DataFrame:
        """
        Extract cross section metadata from geometry file.

        Parses all cross sections and returns their metadata including
        river, reach, river station, type, and reach lengths.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (Optional[str]): Filter by specific river name. If None, returns all rivers.
            reach (Optional[str]): Filter by specific reach name. If None, returns all reaches.
                                  Note: If reach is specified, river must also be specified.

        Returns:
            pd.DataFrame: DataFrame with columns:
                - River (str): River name
                - Reach (str): Reach name
                - RS (str): River station
                - Type (int): Cross section type (1=natural, etc.)
                - Length_Left (float): Left overbank length to next XS
                - Length_Channel (float): Channel length to next XS
                - Length_Right (float): Right overbank length to next XS
                - NodeName (str): Node name (if specified)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If reach specified without river

        Example:
            >>> # Get all cross sections
            >>> xs_df = GeomCrossSection.get_cross_sections("BaldEagle.g01")
            >>> print(f"Total XS: {len(xs_df)}")
            >>>
            >>> # Filter by river
            >>> xs_df = GeomCrossSection.get_cross_sections("BaldEagle.g01", river="Bald Eagle Creek")
            >>>
            >>> # Filter by river and reach
            >>> xs_df = GeomCrossSection.get_cross_sections("BaldEagle.g01",
            ...                                        river="Bald Eagle Creek",
            ...                                        reach="Reach 1")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if reach is not None and river is None:
            raise ValueError("If reach is specified, river must also be specified")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            cross_sections = []
            current_river = None
            current_reach = None

            i = 0
            while i < len(lines):
                line = lines[i].strip()

                # Track current river/reach, including legacy ``Reach=`` files.
                river_reach = GeomParser.extract_river_reach(lines[i])
                if river_reach is not None:
                    current_river, current_reach = river_reach
                    logger.debug(f"Parsing {current_river} / {current_reach}")

                # Parse cross section metadata
                elif line.startswith("Type RM Length L Ch R ="):
                    if current_river is None or current_reach is None:
                        logger.warning(f"Found XS without river/reach at line {i}")
                        i += 1
                        continue

                    # Parse the metadata line
                    # Format: "Type RM Length L Ch R = TYPE, RS, Length_L, Length_Ch, Length_R"
                    value_str = GeomParser.extract_keyword_value(lines[i], "Type RM Length L Ch R")
                    values = [v.strip() for v in value_str.split(',')]

                    if len(values) >= 4:
                        xs_type_code = int(values[0]) if values[0] else 1
                        rs = values[1]  # RS is second value, not first
                        try:
                            node_name = ""

                            # Look ahead for Node Name
                            j = i + 1
                            while j < len(lines) and j < i + 10:  # Look ahead max 10 lines
                                next_line = lines[j].strip()
                                if next_line.startswith("Node Name="):
                                    node_name = GeomParser.extract_keyword_value(lines[j], "Node Name")
                                if next_line.startswith(
                                    "Type RM Length"
                                ) or GeomParser.extract_river_reach(next_line) is not None:
                                    break
                                j += 1

                            # Use the type code we already extracted
                            xs_type = xs_type_code

                            # Lengths are values[2], values[3], values[4]
                            length_left = float(values[2]) if len(values) > 2 and values[2] else 0.0
                            length_channel = float(values[3]) if len(values) > 3 and values[3] else 0.0
                            length_right = float(values[4]) if len(values) > 4 and values[4] else 0.0

                            # Apply filters
                            if river is not None and current_river != river:
                                i += 1
                                continue
                            if reach is not None and current_reach != reach:
                                i += 1
                                continue

                            cross_sections.append({
                                'River': current_river,
                                'Reach': current_reach,
                                'RS': rs,
                                'Type': xs_type,
                                'Length_Left': length_left,
                                'Length_Channel': length_channel,
                                'Length_Right': length_right,
                                'NodeName': node_name
                            })

                        except (ValueError, IndexError) as e:
                            logger.warning(f"Error parsing XS at line {i}: {e}")

                i += 1

            df = pd.DataFrame(cross_sections)
            logger.debug(f"Extracted {len(df)} cross sections from {geom_file.name}")

            if river is not None:
                logger.debug(f"Filtered to river '{river}': {len(df)} cross sections")
            if reach is not None:
                logger.debug(f"Filtered to reach '{reach}': {len(df)} cross sections")

            return df

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error extracting cross sections: {str(e)}")
            raise IOError(f"Failed to extract cross sections: {str(e)}")

    @staticmethod
    @log_call
    def parse_blocked_obstructions(data_lines: List[str], expected_count: int) -> List[Any]:
        """
        Parse blocked obstruction fixed-width data into obstruction objects.

        ``#Block Obstruct=`` data is stored in 8-character columns as
        ``start_sta, end_sta, elevation`` triplets, with up to three
        obstructions per line.

        Parameters:
            data_lines: Fixed-width data lines following ``#Block Obstruct=``.
            expected_count: Obstruction count declared in the header.

        Returns:
            List of ``BlockedObstruction`` objects.
        """
        from ..fixit.obstructions import BlockedObstruction

        expected_count = int(expected_count)
        if expected_count <= 0:
            return []

        values = []
        for line in data_lines:
            for idx in range(0, len(line.rstrip("\n\r")), GeomCrossSection.FIXED_WIDTH_COLUMN):
                token = line[idx:idx + GeomCrossSection.FIXED_WIDTH_COLUMN].strip()
                if not token:
                    continue
                try:
                    values.append(float(token))
                except ValueError:
                    logger.debug(f"Skipping non-numeric blocked obstruction token: {token!r}")

        parsed_count = len(values) // 3
        if parsed_count < expected_count:
            logger.warning(
                f"Expected {expected_count} blocked obstructions, parsed {parsed_count}"
            )
        elif parsed_count > expected_count:
            logger.debug(
                f"Parsed {parsed_count} blocked obstruction triplets; using header count "
                f"{expected_count}"
            )

        obstructions = []
        for idx in range(min(parsed_count, expected_count)):
            value_idx = idx * 3
            obstructions.append(
                BlockedObstruction(
                    start_sta=values[value_idx],
                    end_sta=values[value_idx + 1],
                    elevation=values[value_idx + 2],
                )
            )

        return obstructions

    @staticmethod
    @log_call
    def format_blocked_obstructions(obstructions: Any) -> List[str]:
        """
        Format blocked obstructions for a HEC-RAS geometry text file.

        Values are written as 8-character fixed-width fields with 9 values per
        line, matching three ``start_sta, end_sta, elevation`` triplets per
        line. Lines include trailing newlines and are ready for ``writelines``.
        """
        normalized = GeomCrossSection._normalize_blocked_obstructions(obstructions)

        values = []
        for obs in normalized:
            values.extend([obs.start_sta, obs.end_sta, obs.elevation])

        lines = []
        for idx in range(0, len(values), GeomCrossSection.BLOCKED_OBSTRUCTION_VALUES_PER_LINE):
            row_values = values[idx:idx + GeomCrossSection.BLOCKED_OBSTRUCTION_VALUES_PER_LINE]
            line = "".join(
                GeomCrossSection._format_blocked_obstruction_value(value)
                for value in row_values
            )
            lines.append(line + "\n")

        return lines

    @staticmethod
    @log_call
    def get_blocked_obstructions(
        geom_number: Union[str, Number, Path],
        xs_id: Optional[Any] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """
        Read blocked obstruction triplets from one or all cross sections.

        Parameters:
            geom_number: Geometry number (``"01"`` or ``1``) or direct path to
                a ``.g##`` text geometry file.
            xs_id: Optional cross-section identifier. Accepts the ``xs_id``
                returned by this method, a unique RS string, ``(river, reach,
                rs)``, or a mapping with River/Reach/RS fields.
            ras_object (RasPrj, optional): Optional ``RasPrj`` instance for geometry-number
                resolution.

        Returns:
            DataFrame with at least ``xs_id``, ``start_sta``, ``end_sta``, and
            ``elevation`` columns. River, Reach, RS, and obstruction_index are
            included for review and unambiguous round trips.
        """
        geom_file = GeomCrossSection._resolve_geom_text_path(
            geom_number,
            ras_object=ras_object,
        )

        with open(geom_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        xs_df = GeomCrossSection.get_cross_sections(geom_file)
        if xs_id is not None:
            river, reach, rs = GeomCrossSection._resolve_xs_identifier(xs_id, xs_df)
            xs_df = xs_df[
                (xs_df["River"].astype(str) == river)
                & (xs_df["Reach"].astype(str) == reach)
                & (xs_df["RS"].astype(str) == rs)
            ]

        rows = []
        for _, xs_row in xs_df.iterrows():
            river = str(xs_row["River"])
            reach = str(xs_row["Reach"])
            rs = str(xs_row["RS"])
            section_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
            if section_idx is None:
                continue

            block = GeomCrossSection._find_blocked_obstruction_block(lines, section_idx)
            if block is None:
                continue

            _, data_start, data_end, count = block
            data_lines = [line for line in lines[data_start:data_end] if line.strip()]
            obstructions = GeomCrossSection.parse_blocked_obstructions(data_lines, count)
            current_xs_id = GeomCrossSection._make_xs_id(river, reach, rs)

            for obs_idx, obs in enumerate(obstructions):
                rows.append({
                    "xs_id": current_xs_id,
                    "River": river,
                    "Reach": reach,
                    "RS": rs,
                    "obstruction_index": obs_idx,
                    "start_sta": obs.start_sta,
                    "end_sta": obs.end_sta,
                    "elevation": obs.elevation,
                })

        columns = [
            "xs_id",
            "River",
            "Reach",
            "RS",
            "obstruction_index",
            "start_sta",
            "end_sta",
            "elevation",
        ]
        return pd.DataFrame(rows, columns=columns)

    @staticmethod
    @log_call
    def set_blocked_obstructions(
        geom_number: Union[str, Number, Path],
        xs_id: Any,
        obstructions: Any,
        create_backup: bool = True,
        ras_object=None,
    ) -> Optional[Path]:
        """
        Write blocked obstruction triplets to a cross section.

        Parameters:
            geom_number: Geometry number (``"01"`` or ``1``) or direct path to
                a ``.g##`` text geometry file.
            xs_id: Cross-section identifier from ``get_blocked_obstructions()``,
                a unique RS string, ``(river, reach, rs)``, or a mapping with
                River/Reach/RS fields.
            obstructions: DataFrame/list containing ``start_sta``, ``end_sta``,
                and ``elevation`` values, or ``BlockedObstruction`` objects.
            create_backup: Whether to create a ``.bak`` backup before writing.
            ras_object (RasPrj, optional): Optional ``RasPrj`` instance for geometry-number
                resolution.

        Returns:
            Optional backup path if ``create_backup=True`` and the file changed.
        """
        geom_file = GeomCrossSection._resolve_geom_text_path(
            geom_number,
            ras_object=ras_object,
        )
        normalized = GeomCrossSection._normalize_blocked_obstructions(obstructions)

        with open(geom_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        xs_df = GeomCrossSection.get_cross_sections(geom_file)
        river, reach, rs = GeomCrossSection._resolve_xs_identifier(xs_id, xs_df)
        xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
        if xs_idx is None:
            raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

        block = GeomCrossSection._find_blocked_obstruction_block(lines, xs_idx)
        new_count = len(normalized)

        if block is None and new_count == 0:
            logger.info(
                f"No blocked obstruction block to clear for {river}/{reach}/RS {rs}"
            )
            return None

        modified_lines = lines.copy()
        if block is not None:
            header_idx, _, data_end, _ = block
            if new_count == 0:
                modified_lines = modified_lines[:header_idx] + modified_lines[data_end:]
            else:
                new_lines = (
                    [f"#Block Obstruct= {new_count}\n"]
                    + GeomCrossSection.format_blocked_obstructions(normalized)
                )
                modified_lines = (
                    modified_lines[:header_idx]
                    + new_lines
                    + modified_lines[data_end:]
                )
        else:
            insert_idx = GeomCrossSection._blocked_obstruction_insert_index(
                modified_lines,
                xs_idx,
            )
            new_lines = (
                [f"#Block Obstruct= {new_count}\n"]
                + GeomCrossSection.format_blocked_obstructions(normalized)
            )
            modified_lines = (
                modified_lines[:insert_idx]
                + new_lines
                + modified_lines[insert_idx:]
            )

        backup_path = GeomParser.safe_write_geometry(
            geom_file,
            modified_lines,
            create_backup=create_backup,
        )

        logger.info(
            f"Updated blocked obstructions for {river}/{reach}/RS {rs}: "
            f"{new_count} obstructions written"
        )
        return backup_path

    @staticmethod
    @log_call
    def validate_blocked_obstructions_hdf(
        geom_number: Union[str, Number, Path],
        hdf_path: Optional[Union[str, Path]] = None,
        ras_object=None,
    ) -> pd.DataFrame:
        """
        Cross-check text ``#Block Obstruct=`` data against HDF block-mode flags.

        The geometry HDF exposes ``Obstr Block Mode`` as a cross-section
        attribute. That flag does not contain the obstruction triplets, so this
        validation compares per-cross-section text obstruction presence/count
        with whether the HDF flag indicates blocked-obstruction mode.

        Parameters:
            geom_number: Geometry number or direct ``.g##`` text path.
            hdf_path: Optional explicit geometry HDF path. If omitted,
                ``<geom_file>.hdf`` is used.
            ras_object (RasPrj, optional): Optional ``RasPrj`` instance for geometry-number
                resolution.

        Returns:
            DataFrame with one row per text geometry cross section and a
            ``matches_hdf`` boolean.
        """
        geom_file = GeomCrossSection._resolve_geom_text_path(
            geom_number,
            ras_object=ras_object,
        )
        if hdf_path is None:
            hdf_file = Path(str(geom_file) + ".hdf")
        else:
            hdf_file = Path(hdf_path)
        if not hdf_file.exists():
            raise FileNotFoundError(f"Geometry HDF file not found: {hdf_file}")

        xs_df = GeomCrossSection.get_cross_sections(geom_file)
        validation = xs_df[["River", "Reach", "RS"]].copy()
        validation["xs_id"] = validation.apply(
            lambda row: GeomCrossSection._make_xs_id(row["River"], row["Reach"], row["RS"]),
            axis=1,
        )

        obs_df = GeomCrossSection.get_blocked_obstructions(
            geom_file,
            ras_object=ras_object,
        )
        counts = (
            obs_df.groupby("xs_id")
            .size()
            .rename("text_obstruction_count")
            .reset_index()
        )
        validation = validation.merge(
            counts,
            on="xs_id",
            how="left",
        )
        validation["text_obstruction_count"] = (
            validation["text_obstruction_count"].fillna(0).astype(int)
        )
        validation["text_has_blocked_obstructions"] = (
            validation["text_obstruction_count"] > 0
        )

        from ..hdf.HdfXsec import HdfXsec
        hdf_df = HdfXsec.get_cross_sections(hdf_file, ras_object=ras_object)
        if hdf_df.empty:
            validation["hdf_obstr_block_mode"] = pd.NA
            validation["hdf_has_blocked_obstructions"] = pd.NA
            validation["matches_hdf"] = False
            return validation[
                [
                    "xs_id",
                    "River",
                    "Reach",
                    "RS",
                    "text_obstruction_count",
                    "text_has_blocked_obstructions",
                    "hdf_obstr_block_mode",
                    "hdf_has_blocked_obstructions",
                    "matches_hdf",
                ]
            ]

        hdf_validation = hdf_df[["River", "Reach", "RS", "Obstr Block Mode"]].copy()
        hdf_validation["xs_id"] = hdf_validation.apply(
            lambda row: GeomCrossSection._make_xs_id(row["River"], row["Reach"], row["RS"]),
            axis=1,
        )
        hdf_validation = hdf_validation[["xs_id", "Obstr Block Mode"]].rename(
            columns={"Obstr Block Mode": "hdf_obstr_block_mode"}
        )

        validation = validation.merge(hdf_validation, on="xs_id", how="left")
        validation["hdf_has_blocked_obstructions"] = (
            validation["hdf_obstr_block_mode"].fillna(0).astype(float) != 0
        )
        validation["matches_hdf"] = (
            validation["text_has_blocked_obstructions"]
            == validation["hdf_has_blocked_obstructions"]
        )

        return validation[
            [
                "xs_id",
                "River",
                "Reach",
                "RS",
                "text_obstruction_count",
                "text_has_blocked_obstructions",
                "hdf_obstr_block_mode",
                "hdf_has_blocked_obstructions",
                "matches_hdf",
            ]
        ]

    @staticmethod
    @log_call
    def get_station_elevation(geom_file: Union[str, Path],
                             river: str,
                             reach: str,
                             rs: str) -> pd.DataFrame:
        """
        Extract station/elevation pairs for a cross section.

        Reads the cross section geometry data from the plain text geometry file.
        Uses fixed-width parsing (8-character columns) following FORTRAN conventions.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (str): River name (case-sensitive)
            reach (str): Reach name (case-sensitive)
            rs (str): River station (as string, e.g., "138154.4")

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Station (float): Station along cross section (ft or m)
                - Elevation (float): Ground elevation at station (ft or m)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If cross section not found

        Example:
            >>> sta_elev = GeomCrossSection.get_station_elevation(
            ...     "BaldEagle.g01", "Bald Eagle Creek", "Reach 1", "138154.4"
            ... )
            >>> print(f"XS has {len(sta_elev)} points")
            >>> print(f"Station range: {sta_elev['Station'].min():.1f} to {sta_elev['Station'].max():.1f}")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(
                    f"Cross section not found: {river}/{reach}/RS {rs} in {geom_file.name}"
                )

            # Find #Sta/Elev= line within XS section
            for j in range(xs_idx, GeomCrossSection._find_xs_section_end(lines, xs_idx)):
                if lines[j].startswith("#Sta/Elev="):
                    # Extract count
                    count_str = GeomParser.extract_keyword_value(lines[j], "#Sta/Elev")
                    count = int(count_str.strip())

                    logger.debug(f"#Sta/Elev= {count} (means {count} pairs)")

                    # Parse paired data using helper
                    df = GeomCrossSection._parse_paired_data(
                        lines, j + 1, count, 'Station', 'Elevation'
                    )

                    logger.debug(
                        f"Extracted {len(df)} station/elevation pairs for "
                        f"{river}/{reach}/RS {rs}"
                    )

                    return df

            # If we get here, #Sta/Elev not found for this XS
            raise ValueError(
                f"#Sta/Elev data not found for {river}/{reach}/RS {rs}"
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading station/elevation: {str(e)}")
            raise IOError(f"Failed to read station/elevation: {str(e)}")

    @staticmethod
    @log_call
    def set_station_elevation(geom_file: Union[str, Path],
                             river: str,
                             reach: str,
                             rs: str,
                             sta_elev_df: pd.DataFrame,
                             bank_left: Optional[float] = None,
                             bank_right: Optional[float] = None,
                             create_backup: bool = True) -> Optional[Path]:
        """
        Write station/elevation pairs to a cross section with automatic bank interpolation.

        Modifies the geometry file in-place, replacing the station/elevation data and
        optionally updating bank stations. Creates a .bak backup automatically.

        CRITICAL REQUIREMENTS (HEC-RAS compatibility):
        - Bank stations MUST appear as exact points in station/elevation data
        - This method automatically interpolates elevations at bank locations
        - Existing points within 0.005 units of a bank station are snapped to
          the exact bank value rather than inserting a near-duplicate point
        - Maximum 500 points per cross section (HEC-RAS hard limit)
        - Stations must be non-decreasing in the order given. Two consecutive
          points at the same station describe a vertical face (wall) and are
          written in the order supplied; a decreasing station, or a third point
          at one station, raises ``ValueError``. Input is no longer re-sorted.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (str): River name
            reach (str): Reach name
            rs (str): River station
            sta_elev_df (pd.DataFrame): DataFrame with 'Station' and 'Elevation' columns,
                                        ordered by non-decreasing station
            bank_left (Optional[float]): Left bank station. If provided, updates bank in file.
                                         If None, reads existing banks and interpolates them.
            bank_right (Optional[float]): Right bank station. If provided, updates bank in file.
            create_backup (bool): Whether to create a .bak backup before modification (default True).

        Returns:
            Optional[Path]: Backup path if create_backup=True, otherwise None.

        Raises:
            FileNotFoundError: If geometry file does not exist
            ValueError: If cross section not found, DataFrame invalid, or >500 points
            IOError: If file write fails

        Example:
            >>> # Simple elevation modification (banks auto-interpolated)
            >>> sta_elev = GeomCrossSection.get_station_elevation(geom_file, river, reach, rs)
            >>> sta_elev['Elevation'] += 1.0
            >>> GeomCrossSection.set_station_elevation(geom_file, river, reach, rs, sta_elev)
            >>>
            >>> # Modify geometry AND change bank stations
            >>> GeomCrossSection.set_station_elevation(geom_file, river, reach, rs, sta_elev,
            ...                                   bank_left=200.0, bank_right=400.0)
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Validate DataFrame
        if not isinstance(sta_elev_df, pd.DataFrame):
            raise ValueError("sta_elev_df must be a pandas DataFrame")

        if 'Station' not in sta_elev_df.columns or 'Elevation' not in sta_elev_df.columns:
            raise ValueError("DataFrame must have 'Station' and 'Elevation' columns")

        if len(sta_elev_df) == 0:
            raise ValueError("DataFrame cannot be empty")

        # Validate initial point count (before interpolation)
        if len(sta_elev_df) > GeomCrossSection.MAX_XS_POINTS:
            raise ValueError(
                f"Cross section has {len(sta_elev_df)} points, exceeds HEC-RAS "
                f"limit of {GeomCrossSection.MAX_XS_POINTS} points.\n"
                f"Reduce point count by decimating or simplifying the cross section geometry."
            )

        backup_path = None

        try:
            # Create backup
            if create_backup:
                backup_path = GeomParser.create_backup(geom_file)
                logger.debug(f"Created backup: {backup_path}")

            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            i = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if i is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            modified_lines = lines.copy()

            # Read existing bank stations if not provided (using helper)
            existing_banks = None
            if bank_left is None or bank_right is None:
                existing_banks = GeomCrossSection._read_bank_stations(lines, i)

            # Use provided banks or existing banks
            if existing_banks:
                existing_bank_left, existing_bank_right = existing_banks
            else:
                existing_bank_left = existing_bank_right = None

            final_bank_left = bank_left if bank_left is not None else existing_bank_left
            final_bank_right = bank_right if bank_right is not None else existing_bank_right

            if (bank_left is not None or bank_right is not None) and (
                final_bank_left is None or final_bank_right is None
            ):
                raise ValueError(
                    "Both bank_left and bank_right are required when no existing "
                    "Bank Sta= line supplies the missing value"
                )

            if final_bank_left is not None and final_bank_right is not None:
                if final_bank_left >= final_bank_right:
                    raise ValueError(
                        f"Left bank ({final_bank_left}) must be < right bank ({final_bank_right})"
                    )

            # Interpolate at bank stations (HEC-RAS requirement)
            sta_elev_with_banks = GeomCrossSection._interpolate_at_banks(
                sta_elev_df, final_bank_left, final_bank_right
            )

            # Validate point count AFTER interpolation (HEC-RAS limit)
            if len(sta_elev_with_banks) > GeomCrossSection.MAX_XS_POINTS:
                raise ValueError(
                    f"Cross section would have {len(sta_elev_with_banks)} points after bank interpolation, "
                    f"exceeds HEC-RAS limit of {GeomCrossSection.MAX_XS_POINTS} points.\n"
                    f"Original points: {len(sta_elev_df)}, added by interpolation: "
                    f"{len(sta_elev_with_banks) - len(sta_elev_df)}.\n"
                    f"Reduce point count before writing."
                )

            # Validate stations are in ascending order
            if not sta_elev_with_banks['Station'].is_monotonic_increasing:
                raise ValueError("Stations must be in ascending order")
            # Check the stations as they will be written: rounding to the
            # field precision can merge nearby points into a third point at
            # one station, which HEC-RAS rejects.
            GeomCrossSection._validate_written_stations(sta_elev_with_banks['Station'])

            logger.info(
                f"Prepared geometry: {len(sta_elev_with_banks)} points "
                f"(original: {len(sta_elev_df)}, interpolated: "
                f"{len(sta_elev_with_banks) - len(sta_elev_df)})"
            )

            # Find #Sta/Elev= line
            for j in range(i, GeomCrossSection._find_xs_section_end(lines, i)):
                if lines[j].startswith("#Sta/Elev="):
                    # Extract old count
                    old_count_str = GeomParser.extract_keyword_value(lines[j], "#Sta/Elev")
                    old_count = int(old_count_str.strip())
                    old_total_values = GeomParser.interpret_count("#Sta/Elev", old_count)

                    # Calculate old data line count
                    old_data_lines = (
                        old_total_values + GeomCrossSection.VALUES_PER_LINE - 1
                    ) // GeomCrossSection.VALUES_PER_LINE

                    # Prepare new data (using bank-interpolated DataFrame)
                    new_count = len(sta_elev_with_banks)

                    # Interleave station and elevation
                    new_values = []
                    for _, row in sta_elev_with_banks.iterrows():
                        new_values.append(row['Station'])
                        new_values.append(row['Elevation'])

                    # Format new data lines using constants
                    new_data_lines = GeomParser.format_fixed_width(
                        new_values,
                        column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
                        values_per_line=GeomCrossSection.VALUES_PER_LINE,
                        precision=2
                    )

                    # Replace count and data lines as one block so longer
                    # rewrites do not overwrite following geometry keywords.
                    data_start = j + 1
                    data_end = data_start + old_data_lines
                    modified_lines = (
                        modified_lines[:j]
                        + [f"#Sta/Elev= {new_count}\n"]
                        + new_data_lines
                        + modified_lines[data_end:]
                    )

                    # Update or insert Bank Sta= line when caller supplied bank values
                    if bank_left is not None or bank_right is not None:
                        # Find Bank Sta= line in the modified lines
                        bank_sta_updated = False
                        for k in range(i, GeomCrossSection._find_xs_section_end(modified_lines, i)):
                            if modified_lines[k].startswith("Bank Sta="):
                                modified_lines[k] = GeomCrossSection._bank_station_line(
                                    final_bank_left, final_bank_right, modified_lines[k]
                                )
                                bank_sta_updated = True
                                logger.debug(
                                    f"Updated Bank Sta= line: {final_bank_left:g},{final_bank_right:g}"
                                )
                                break

                        if not bank_sta_updated:
                            GeomCrossSection._insert_xs_keyword_line(
                                modified_lines,
                                i,
                                GeomCrossSection._bank_station_line(final_bank_left, final_bank_right),
                                prefer_before=["#Sta/Elev=", "#Mann="]
                            )
                            logger.debug(
                                f"Inserted Bank Sta= line: {final_bank_left:g},{final_bank_right:g}"
                            )

                    # Write modified file
                    _write_ras_text(
                        geom_file, "".join(modified_lines), encoding="utf-8"
                    )

                    logger.debug(
                        f"Updated station/elevation for {river}/{reach}/RS {rs}: "
                        f"{new_count} pairs written"
                    )

                    if bank_left is not None and bank_right is not None:
                        logger.debug(f"Updated bank stations: {bank_left:g}, {bank_right:g}")

                    return backup_path

            raise ValueError(
                f"#Sta/Elev data not found for {river}/{reach}/RS {rs}"
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing station/elevation: {str(e)}")
            # Attempt to restore from backup if write failed
            if backup_path and backup_path.exists():
                logger.info(f"Restoring from backup: {backup_path}")
                import shutil
                shutil.copy2(backup_path, geom_file)
            raise IOError(f"Failed to write station/elevation: {str(e)}")

    @staticmethod
    @log_call
    def set_bank_stations(geom_file: Union[str, Path],
                          river: str,
                          reach: str,
                          rs: str,
                          bank_left: float,
                          bank_right: float,
                          create_backup: bool = True) -> Optional[Path]:
        """
        Set left and right bank stations for a cross section.

        Updates or inserts the ``Bank Sta=`` line and rewrites the
        ``#Sta/Elev`` block so both bank stations are exact station/elevation
        points, as required by HEC-RAS. Missing bank points are linearly
        interpolated from the existing station/elevation profile.

        Parameters:
            geom_file: Path to HEC-RAS geometry file
            river: River name
            reach: Reach name
            rs: River station
            bank_left: Left bank station
            bank_right: Right bank station
            create_backup: Whether to create a .bak backup before modification (default True)

        Returns:
            Optional[Path]: Backup path if create_backup=True, otherwise None.

        Raises:
            FileNotFoundError: If geometry file does not exist
            ValueError: If cross section not found, bank stations are invalid,
                        or bank interpolation would exceed the point limit
            IOError: If file write fails
        """
        if bank_left >= bank_right:
            raise ValueError(f"Left bank ({bank_left}) must be < right bank ({bank_right})")

        sta_elev_df = GeomCrossSection.get_station_elevation(
            geom_file, river, reach, rs
        )

        return GeomCrossSection.set_station_elevation(
            geom_file,
            river,
            reach,
            rs,
            sta_elev_df,
            bank_left=bank_left,
            bank_right=bank_right,
            create_backup=create_backup
        )

    @staticmethod
    @log_call
    def get_bank_stations(geom_file: Union[str, Path],
                         river: str,
                         reach: str,
                         rs: str) -> Optional[Tuple[float, float]]:
        """
        Extract left and right bank station locations for a cross section.

        Bank stations define the boundary between overbank areas and the main channel,
        used for subsection conveyance calculations.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (str): River name
            reach (str): Reach name
            rs (str): River station

        Returns:
            Optional[Tuple[float, float]]: (left_bank, right_bank) or None if no banks defined

        Example:
            >>> banks = GeomCrossSection.get_bank_stations("BaldEagle.g01", "Bald Eagle", "Loc Hav", "138154.4")
            >>> if banks:
            ...     left, right = banks
            ...     print(f"Bank stations: Left={left}, Right={right}")
            ...     print(f"Main channel width: {right - left} ft")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            # Read bank stations using helper
            banks = GeomCrossSection._read_bank_stations(lines, xs_idx)

            if banks:
                left_bank, right_bank = banks
                logger.debug(f"Extracted bank stations for {river}/{reach}/RS {rs}: {left_bank}, {right_bank}")
                return banks
            else:
                logger.debug(f"No bank stations found for {river}/{reach}/RS {rs}")
                return None

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bank stations: {str(e)}")
            raise IOError(f"Failed to read bank stations: {str(e)}")

    @staticmethod
    @log_call
    def get_expansion_contraction(geom_file: Union[str, Path],
                                  river: str,
                                  reach: str,
                                  rs: str) -> Tuple[float, float]:
        """
        Extract expansion and contraction coefficients for a cross section.

        These coefficients account for energy losses due to flow expansion
        (downstream) and contraction (upstream) at cross sections.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (str): River name
            reach (str): Reach name
            rs (str): River station

        Returns:
            Tuple[float, float]: (expansion, contraction) coefficients

        Example:
            >>> exp, cntr = GeomCrossSection.get_expansion_contraction(
            ...     "BaldEagle.g01", "Bald Eagle", "Loc Hav", "138154.4"
            ... )
            >>> print(f"Expansion: {exp}, Contraction: {cntr}")
            >>> # Typical values: expansion=0.3, contraction=0.1
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            # Find Exp/Cntr= line within XS section
            for j in range(xs_idx, GeomCrossSection._find_xs_section_end(lines, xs_idx)):
                if lines[j].startswith("Exp/Cntr="):
                    exp_cntr_str = GeomParser.extract_keyword_value(lines[j], "Exp/Cntr")
                    values = [v.strip() for v in exp_cntr_str.split(',')]

                    if len(values) >= 2:
                        expansion = float(values[0])
                        contraction = float(values[1])

                        logger.debug(
                            f"Extracted expansion/contraction for {river}/{reach}/RS {rs}: "
                            f"{expansion}, {contraction}"
                        )
                        return (expansion, contraction)

            # XS found but no Exp/Cntr= (use defaults)
            logger.debug(f"No Exp/Cntr found for {river}/{reach}/RS {rs}, using defaults")
            return (0.3, 0.1)  # HEC-RAS defaults

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading expansion/contraction: {str(e)}")
            raise IOError(f"Failed to read expansion/contraction: {str(e)}")

    @staticmethod
    @log_call
    def set_expansion_contraction(geom_file: Union[str, Path],
                                  river: str,
                                  reach: str,
                                  rs: str,
                                  expansion: float,
                                  contraction: float,
                                  create_backup: bool = True) -> Optional[Path]:
        """
        Set expansion and contraction coefficients for a cross section.

        Updates an existing ``Exp/Cntr=`` line or inserts one into the target
        cross-section block. Creates a ``.bak`` backup before modifying by
        default.

        Parameters:
            geom_file: Path to HEC-RAS geometry file
            river: River name
            reach: Reach name
            rs: River station
            expansion: Expansion coefficient
            contraction: Contraction coefficient
            create_backup: Whether to create a .bak backup before modification (default True)

        Returns:
            Optional[Path]: Backup path if create_backup=True, otherwise None.

        Raises:
            FileNotFoundError: If geometry file does not exist
            ValueError: If cross section not found or coefficients are invalid
            IOError: If file write fails
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        expansion = float(expansion)
        contraction = float(contraction)
        if expansion < 0 or contraction < 0:
            raise ValueError("Expansion and contraction coefficients must be non-negative")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
            if xs_idx is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            modified_lines = lines.copy()
            exp_idx = GeomCrossSection._find_keyword_index(modified_lines, xs_idx, "Exp/Cntr=")

            if exp_idx is not None:
                modified_lines[exp_idx] = GeomCrossSection._exp_cntr_line(
                    expansion, contraction, modified_lines[exp_idx]
                )
            else:
                GeomCrossSection._insert_xs_keyword_line(
                    modified_lines,
                    xs_idx,
                    GeomCrossSection._exp_cntr_line(expansion, contraction),
                    prefer_after=["Bank Sta="],
                    prefer_before=["#Sta/Elev=", "#Mann="]
                )

            backup_path = GeomParser.safe_write_geometry(
                geom_file,
                modified_lines,
                create_backup=create_backup
            )

            logger.info(
                f"Updated expansion/contraction for {river}/{reach}/RS {rs}: "
                f"{expansion:g}, {contraction:g}"
            )
            return backup_path

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing expansion/contraction: {str(e)}")
            raise IOError(f"Failed to write expansion/contraction: {str(e)}")

    @staticmethod
    @log_call
    def get_levees(geom_number: Union[str, Path],
                   river: Optional[str] = None,
                   reach: Optional[str] = None,
                   rs: Optional[str] = None,
                   xs_id: Optional[str] = None,
                   ras_object=None) -> pd.DataFrame:
        """
        Read left and right levee station-elevation points from cross sections.

        Cross-section levees are stored in plain-text geometry files as a
        single ``Levee=`` line with left and right triplets:
        ``flag, station, elevation``. Active sides use flag ``-1``; inactive
        sides use flag ``0`` and blank station/elevation fields.

        Parameters:
            geom_number: Geometry number or direct path to a .g## text file
            river: Optional river filter
            reach: Optional reach filter. If supplied, ``river`` is required.
            rs: Optional river-station filter. If supplied, ``river`` and
                ``reach`` are required.
            xs_id: Optional exact ID from the returned ``xs_id`` column.
            ras_object (RasPrj, optional): Optional RasPrj instance for API consistency (unused)

        Returns:
            pd.DataFrame: Columns ``xs_id``, ``left_station``,
            ``left_elevation``, ``right_station``, ``right_elevation``.
            Matching cross sections without levees are included with NaN values.
        """
        geom_file = GeomCrossSection._resolve_geom_text_path(geom_number, ras_object=ras_object)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if reach is not None and river is None:
            raise ValueError("If reach is specified, river must also be specified")
        if rs is not None and (river is None or reach is None):
            raise ValueError("If rs is specified, river and reach must also be specified")

        columns = [
            'xs_id',
            'River',
            'Reach',
            'RS',
            'left_station',
            'left_elevation',
            'right_station',
            'right_elevation'
        ]

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            rows = []
            current_river = None
            current_reach = None

            i = 0
            while i < len(lines):
                line = lines[i]
                if line.startswith("River Reach="):
                    values = GeomParser.extract_comma_list(line, "River Reach")
                    if len(values) >= 2:
                        current_river = values[0]
                        current_reach = values[1]

                elif line.startswith("Type RM Length L Ch R ="):
                    value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                    values = [v.strip() for v in value_str.split(',')]
                    if len(values) < 2 or current_river is None or current_reach is None:
                        i += 1
                        continue

                    current_rs = values[1]
                    current_xs_id = GeomCrossSection._make_xs_id(
                        current_river,
                        current_reach,
                        current_rs
                    )

                    if river is not None and current_river != river:
                        i += 1
                        continue
                    if reach is not None and current_reach != reach:
                        i += 1
                        continue
                    if rs is not None and current_rs != rs:
                        i += 1
                        continue
                    if xs_id is not None and current_xs_id != xs_id:
                        i += 1
                        continue

                    levee_values = (math.nan, math.nan, math.nan, math.nan)
                    section_end = GeomCrossSection._find_xs_section_end(lines, i)
                    for j in range(i, section_end):
                        if lines[j].startswith("Levee="):
                            levee_values = GeomCrossSection._parse_levee_line(lines[j])
                            break

                    rows.append({
                        'xs_id': current_xs_id,
                        'River': current_river,
                        'Reach': current_reach,
                        'RS': current_rs,
                        'left_station': levee_values[0],
                        'left_elevation': levee_values[1],
                        'right_station': levee_values[2],
                        'right_elevation': levee_values[3],
                    })

                    i = section_end
                    continue

                i += 1

            df = pd.DataFrame(rows, columns=columns)
            logger.info(f"Read levee data for {len(df)} cross sections from {geom_file}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading levees: {str(e)}")
            raise IOError(f"Failed to read levees: {str(e)}")

    @staticmethod
    @log_call
    def set_levees(geom_number: Union[str, Path],
                   xs_id: Optional[str] = None,
                   left_station: Optional[float] = None,
                   left_elevation: Optional[float] = None,
                   right_station: Optional[float] = None,
                   right_elevation: Optional[float] = None,
                   *,
                   river: Optional[str] = None,
                   reach: Optional[str] = None,
                   rs: Optional[str] = None,
                   create_backup: bool = True,
                   ras_object=None) -> Optional[Path]:
        """
        Write left and right levee station-elevation points for a cross section.

        Updates an existing ``Levee=`` line or inserts one immediately after the
        target cross section's ``#Mann=`` data block. Pass station/elevation
        together for each side; omit both values for a side to write it as
        inactive.

        Parameters:
            geom_number: Geometry number or direct path to a .g## text file
            xs_id: Cross-section ID emitted by ``get_levees()``. Optional if
                ``river``, ``reach``, and ``rs`` are provided.
            left_station: Optional left levee station
            left_elevation: Optional left levee elevation
            right_station: Optional right levee station
            right_elevation: Optional right levee elevation
            river: Optional target river, used with ``reach`` and ``rs``
            reach: Optional target reach
            rs: Optional target river station
            create_backup: Whether to create a .bak backup before modification
            ras_object (RasPrj, optional): Optional RasPrj instance for API consistency (unused)

        Returns:
            Optional[Path]: Backup path if ``create_backup=True``, otherwise None.
        """
        geom_file = GeomCrossSection._resolve_geom_text_path(geom_number, ras_object=ras_object)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if xs_id is None and (river is None or reach is None or rs is None):
            raise ValueError("Provide xs_id or all of river, reach, and rs")
        if xs_id is not None and any(v is not None for v in (river, reach, rs)):
            raise ValueError("Provide either xs_id or river/reach/rs, not both")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            xs_df = GeomCrossSection.get_cross_sections(geom_file)
            if xs_id is not None:
                target_river, target_reach, target_rs = GeomCrossSection._resolve_xs_identifier(xs_id, xs_df)
            else:
                target_river, target_reach, target_rs = river, reach, rs

            xs_idx = GeomCrossSection._find_cross_section(lines, target_river, target_reach, target_rs)
            if xs_idx is None:
                raise ValueError(f"Cross section not found: {target_river}/{target_reach}/RS {target_rs}")

            modified_lines = lines.copy()
            levee_idx = GeomCrossSection._find_keyword_index(modified_lines, xs_idx, "Levee=")
            new_line = GeomCrossSection._levee_line(
                left_station=left_station,
                left_elevation=left_elevation,
                right_station=right_station,
                right_elevation=right_elevation,
                existing_line=modified_lines[levee_idx] if levee_idx is not None else None
            )

            if levee_idx is not None:
                modified_lines[levee_idx] = new_line
            else:
                insert_idx = GeomCrossSection._find_mann_block_end(modified_lines, xs_idx)
                if insert_idx is not None:
                    modified_lines.insert(insert_idx, new_line)
                else:
                    GeomCrossSection._insert_xs_keyword_line(
                        modified_lines,
                        xs_idx,
                        new_line,
                        prefer_before=[
                            "#XS Ineff=",
                            "#Block Obstruct=",
                            "Bank Sta=",
                            "XS Rating Curve=",
                            "XS HTab Starting El and Incr=",
                            "XS HTab Horizontal Distribution=",
                            "Exp/Cntr="
                        ]
                    )

            backup_path = GeomParser.safe_write_geometry(
                geom_file,
                modified_lines,
                create_backup=create_backup
            )

            logger.info(
                f"Updated levees for {target_river}/{target_reach}/RS {target_rs}"
            )
            return backup_path

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing levees: {str(e)}")
            raise IOError(f"Failed to write levees: {str(e)}")

    @staticmethod
    @log_call
    def interpolate_station_elevation(upstream_df: pd.DataFrame,
                                      downstream_df: pd.DataFrame,
                                      ratio: float = 0.5,
                                      bank_left: Optional[float] = None,
                                      bank_right: Optional[float] = None,
                                      max_points: int = MAX_XS_POINTS) -> pd.DataFrame:
        """
        Interpolate a reviewable station/elevation profile between two cross sections.

        The interpolation uses normalized lateral position so source cross
        sections can have different station ranges and point spacing. The
        returned DataFrame includes source station/elevation columns for review
        and enforces the HEC-RAS cross-section point limit.

        Parameters:
            upstream_df: Upstream station/elevation DataFrame
            downstream_df: Downstream station/elevation DataFrame
            ratio: Fraction from upstream to downstream (0=upstream, 1=downstream)
            bank_left: Optional left bank station to insert exactly
            bank_right: Optional right bank station to insert exactly
            max_points: Maximum output points, default HEC-RAS limit of 500

        Returns:
            pd.DataFrame: Reviewable interpolated profile with columns:
                Station, Elevation, UpstreamStation, UpstreamElevation,
                DownstreamStation, DownstreamElevation, InterpolationRatio,
                SourceFraction, Source, IsBankPoint
        """
        ratio = float(ratio)
        if ratio < 0.0 or ratio > 1.0:
            raise ValueError("ratio must be between 0 and 1")
        if bank_left is not None and bank_right is not None and bank_left >= bank_right:
            raise ValueError(f"Left bank ({bank_left}) must be < right bank ({bank_right})")

        max_points = int(max_points)
        if max_points < 2:
            raise ValueError("max_points must be at least 2")
        if max_points > GeomCrossSection.MAX_XS_POINTS:
            raise ValueError(
                f"max_points ({max_points}) exceeds HEC-RAS limit of "
                f"{GeomCrossSection.MAX_XS_POINTS}"
            )

        upstream = GeomCrossSection._prepare_station_elevation_df(upstream_df, "upstream_df")
        downstream = GeomCrossSection._prepare_station_elevation_df(downstream_df, "downstream_df")

        bank_values = []
        for bank in (bank_left, bank_right):
            if bank is not None and not any(
                np.isclose(float(bank), existing, atol=0.005)
                for existing in bank_values
            ):
                bank_values.append(float(bank))

        base_limit = max_points - len(bank_values)
        if base_limit < 2:
            raise ValueError("max_points is too small for endpoint and bank-point requirements")

        up_station = upstream['Station'].to_numpy(dtype=float)
        up_elevation = upstream['Elevation'].to_numpy(dtype=float)
        dn_station = downstream['Station'].to_numpy(dtype=float)
        dn_elevation = downstream['Elevation'].to_numpy(dtype=float)
        up_fraction = GeomCrossSection._station_fractions(up_station)
        dn_fraction = GeomCrossSection._station_fractions(dn_station)

        raw_fractions = np.unique(
            np.concatenate((
                np.array([0.0, 1.0]),
                np.round(up_fraction, 12),
                np.round(dn_fraction, 12)
            ))
        )
        raw_fractions.sort()

        if len(raw_fractions) > base_limit:
            source_fractions = np.linspace(0.0, 1.0, base_limit)
            source_labels = ["resampled"] * len(source_fractions)
        else:
            source_fractions = raw_fractions
            up_set = {round(float(v), 12) for v in up_fraction}
            dn_set = {round(float(v), 12) for v in dn_fraction}
            source_labels = []
            for value in source_fractions:
                rounded = round(float(value), 12)
                in_upstream = rounded in up_set
                in_downstream = rounded in dn_set
                if in_upstream and in_downstream:
                    source_labels.append("both")
                elif in_upstream:
                    source_labels.append("upstream")
                elif in_downstream:
                    source_labels.append("downstream")
                else:
                    source_labels.append("resampled")

        interp_up_station = np.interp(source_fractions, up_fraction, up_station)
        interp_up_elevation = np.interp(source_fractions, up_fraction, up_elevation)
        interp_dn_station = np.interp(source_fractions, dn_fraction, dn_station)
        interp_dn_elevation = np.interp(source_fractions, dn_fraction, dn_elevation)

        stations = interp_up_station + ratio * (interp_dn_station - interp_up_station)
        elevations = interp_up_elevation + ratio * (interp_dn_elevation - interp_up_elevation)

        result = pd.DataFrame({
            'Station': stations,
            'Elevation': elevations,
            'UpstreamStation': interp_up_station,
            'UpstreamElevation': interp_up_elevation,
            'DownstreamStation': interp_dn_station,
            'DownstreamElevation': interp_dn_elevation,
            'InterpolationRatio': ratio,
            'SourceFraction': source_fractions,
            'Source': source_labels,
            'IsBankPoint': False
        })

        result = result.sort_values('Station').reset_index(drop=True)

        for bank_sta, label in ((bank_left, "left"), (bank_right, "right")):
            if bank_sta is None:
                continue

            bank_sta = float(bank_sta)
            stations_array = result['Station'].to_numpy(dtype=float)
            min_station = float(stations_array[0])
            max_station = float(stations_array[-1])
            if bank_sta < min_station - 0.005 or bank_sta > max_station + 0.005:
                raise ValueError(
                    f"{label.title()} bank station ({bank_sta}) must be within "
                    f"interpolated station range {min_station:g} to {max_station:g}"
                )

            diffs = np.abs(stations_array - bank_sta)
            nearest_idx = int(np.argmin(diffs))
            if diffs[nearest_idx] <= 0.005:
                result.loc[nearest_idx, 'Station'] = bank_sta
                result.loc[nearest_idx, 'IsBankPoint'] = True
                continue

            numeric_columns = [
                'Elevation',
                'UpstreamStation',
                'UpstreamElevation',
                'DownstreamStation',
                'DownstreamElevation',
                'SourceFraction'
            ]
            new_row = {
                'Station': bank_sta,
                'InterpolationRatio': ratio,
                'Source': 'bank',
                'IsBankPoint': True
            }
            for column in numeric_columns:
                new_row[column] = float(np.interp(
                    bank_sta,
                    result['Station'].to_numpy(dtype=float),
                    result[column].to_numpy(dtype=float)
                ))

            result = pd.concat([result, pd.DataFrame([new_row])], ignore_index=True)
            result = result.sort_values('Station').reset_index(drop=True)

        if len(result) > max_points:
            raise ValueError(
                f"Interpolated cross section has {len(result)} points, exceeds "
                f"HEC-RAS limit of {max_points}"
            )

        return result

    @staticmethod
    @log_call
    def interpolate_cross_section(geom_file: Union[str, Path],
                                  river: str,
                                  reach: str,
                                  upstream_rs: str,
                                  downstream_rs: str,
                                  ratio: float = 0.5,
                                  bank_left: Optional[float] = None,
                                  bank_right: Optional[float] = None,
                                  max_points: int = MAX_XS_POINTS,
                                  interpolated_rs: Optional[str] = None) -> pd.DataFrame:
        """
        Read two cross sections from a geometry file and interpolate a reviewable profile.

        If bank stations are not supplied, this helper linearly interpolates
        them from the source cross sections when both source sections define
        bank stations.
        """
        ratio = float(ratio)

        upstream = GeomCrossSection.get_station_elevation(
            geom_file, river, reach, upstream_rs
        )
        downstream = GeomCrossSection.get_station_elevation(
            geom_file, river, reach, downstream_rs
        )

        final_bank_left = bank_left
        final_bank_right = bank_right
        upstream_banks = GeomCrossSection.get_bank_stations(
            geom_file, river, reach, upstream_rs
        )
        downstream_banks = GeomCrossSection.get_bank_stations(
            geom_file, river, reach, downstream_rs
        )

        if upstream_banks and downstream_banks:
            if final_bank_left is None:
                final_bank_left = (
                    upstream_banks[0] + ratio * (downstream_banks[0] - upstream_banks[0])
                )
            if final_bank_right is None:
                final_bank_right = (
                    upstream_banks[1] + ratio * (downstream_banks[1] - upstream_banks[1])
                )

        result = GeomCrossSection.interpolate_station_elevation(
            upstream,
            downstream,
            ratio=ratio,
            bank_left=final_bank_left,
            bank_right=final_bank_right,
            max_points=max_points
        )

        result['River'] = river
        result['Reach'] = reach
        result['UpstreamRS'] = upstream_rs
        result['DownstreamRS'] = downstream_rs
        if interpolated_rs is not None:
            result['InterpolatedRS'] = interpolated_rs
        if final_bank_left is not None:
            result['BankLeft'] = final_bank_left
        if final_bank_right is not None:
            result['BankRight'] = final_bank_right

        return result

    @staticmethod
    @log_call
    def get_mannings_n(geom_file: Union[str, Path],
                      river: str,
                      reach: str,
                      rs: str) -> pd.DataFrame:
        """
        Extract Manning's n roughness values for a cross section.

        Manning's n values define channel roughness and are organized by subsections
        (Left Overbank, Main Channel, Right Overbank) based on bank station locations.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (str): River name
            reach (str): Reach name
            rs (str): River station

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Station (float): Station where this Manning's n value starts
                - n_value (float): Manning's roughness coefficient
                - Subsection (str): 'LOB' (Left Overbank), 'Channel', or 'ROB' (Right Overbank)

        Example:
            ```python
            >>> mann = GeomCrossSection.get_mannings_n("BaldEagle.g01", "Bald Eagle", "Loc Hav", "138154.4")
            >>> print(mann)
               Station  n_value Subsection
            0      0.0     0.06        LOB
            1    190.0     0.04    Channel
            2    375.0     0.10        ROB
            >>>
            >>> # Calculate average channel Manning's n
            >>> channel_n = mann[mann['Subsection'] == 'Channel']['n_value'].mean()
            ```
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            # Get bank stations using helper (for subsection classification)
            banks = GeomCrossSection._read_bank_stations(lines, xs_idx)
            bank_left = bank_right = None
            if banks:
                bank_left, bank_right = banks

            # Find #Mann= line within XS section
            for j in range(xs_idx, GeomCrossSection._find_xs_section_end(lines, xs_idx)):
                if lines[j].startswith("#Mann="):
                    # Extract count
                    mann_str = GeomParser.extract_keyword_value(lines[j], "#Mann")
                    count_values = [v.strip() for v in mann_str.split(',')]

                    num_segments = int(count_values[0]) if count_values[0] else 0
                    format_flag = int(count_values[1]) if len(count_values) > 1 and count_values[1] else 0

                    logger.debug(f"Manning's n: {num_segments} segments, format={format_flag}")

                    # Calculate total values to read (triplets)
                    total_values = num_segments * 3

                    # Parse Manning's n data using helper (note: max_lines=20 for Manning's n)
                    values = GeomCrossSection._parse_data_block(
                        lines, j + 1, total_values,
                        column_width=GeomCrossSection.FIXED_WIDTH_COLUMN,
                        max_lines=20
                    )

                    # Convert triplets to DataFrame
                    segments = []
                    for seg_idx in range(0, len(values), 3):
                        if seg_idx + 2 < len(values):
                            station = values[seg_idx]
                            n_value = values[seg_idx + 1]
                            # values[seg_idx + 2] is always 0, ignore

                            # Classify subsection based on bank stations
                            if bank_left is not None and bank_right is not None:
                                if station < bank_left:
                                    subsection = 'LOB'
                                elif station < bank_right:
                                    subsection = 'Channel'
                                else:
                                    subsection = 'ROB'
                            else:
                                subsection = 'Unknown'

                            segments.append({
                                'Station': station,
                                'n_value': n_value,
                                'Subsection': subsection
                            })

                    df = pd.DataFrame(segments)

                    logger.info(
                        f"Extracted {len(df)} Manning's n segments for {river}/{reach}/RS {rs}"
                    )

                    return df

            # XS found but no Manning's n
            raise ValueError(f"No Manning's n data found for {river}/{reach}/RS {rs}")

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading Manning's n: {str(e)}")
            raise IOError(f"Failed to read Manning's n: {str(e)}")

    @staticmethod
    def _validate_ineffective_values(values: np.ndarray, fmt_flag: int) -> None:
        """Validate native blank boundary slots without inventing extents."""
        if fmt_flag not in (0, -1):
            raise ValueError("Ineffective flow format flag must be 0 or -1")
        if np.isinf(values).any():
            raise ValueError("Ineffective flow values must be finite or blank")
        if not np.isnan(values).any():
            return  # Preserve compatibility with existing full-triplet callers.
        if fmt_flag != 0 or values.shape != (2, 3):
            raise ValueError("Blank ineffective flow slots require two normal L/R rows")
        for row_number, row in enumerate(values):
            outer_column = 0 if row_number == 0 else 1
            outer_value = row[outer_column]
            missing_pair = np.isnan(row[[1 - outer_column, 2]])
            if (not np.isnan(outer_value) and outer_value != 0) or (
                missing_pair.any() and not missing_pair.all()
            ):
                raise ValueError(
                    "Normal ineffective flow needs a station and elevation per side"
                )

    @staticmethod
    def _read_ineffective_block(
        lines: list[str], header_idx: int, end_idx: int
    ) -> tuple[pd.DataFrame, int, list[bool], int, int | None, int | None]:
        """Read fixed-width slots and return their exact replacement boundaries."""
        header = GeomParser.extract_keyword_value(lines[header_idx], "#XS Ineff")
        parts = [part.strip() for part in header.split(",")]
        count = int(parts[0])
        fmt_flag = int(parts[1]) if len(parts) > 1 else 0
        if count < 0:
            raise ValueError("Ineffective flow count cannot be negative")
        total_slots = count * 3
        data_end = (
            header_idx + 1 + math.ceil(total_slots / GeomCrossSection.VALUES_PER_LINE)
        )
        if data_end > end_idx:
            raise ValueError("Incomplete ineffective flow data block")
        values = []
        for line_idx in range(header_idx + 1, data_end):
            line = lines[line_idx].rstrip("\r\n")
            slots_on_line = min(
                GeomCrossSection.VALUES_PER_LINE, total_slots - len(values)
            )
            if len(line) > slots_on_line * 8 and line[slots_on_line * 8 :].strip():
                raise ValueError("Too many ineffective flow values")
            if len(line) < slots_on_line * 8 and fmt_flag != 0:
                raise ValueError("Incomplete ineffective flow data block")
            line = line.ljust(slots_on_line * 8)
            for slot_idx in range(slots_on_line):
                slot = line[slot_idx * 8 : (slot_idx + 1) * 8]
                # The generic parser salvages embedded numbers from malformed
                # tokens; a native scalar slot must instead be wholly numeric.
                value = float(slot) if slot.strip() else np.nan
                if slot.strip() and not np.isfinite(value):
                    raise ValueError("Numeric ineffective flow slots must be finite")
                values.append(value)
        array = np.asarray(values, dtype=float).reshape(count, 3)
        GeomCrossSection._validate_ineffective_values(array, fmt_flag)
        frame = pd.DataFrame(
            array, columns=["left_station", "right_station", "elevation"]
        )

        flags = [False] * count
        permanent_idx = None
        permanent_end = None
        for line_idx in range(data_end, end_idx):
            if lines[line_idx].startswith("Permanent Ineff="):
                permanent_idx = line_idx
                permanent_end = line_idx + 1
                if count == 0:
                    if permanent_end < end_idx and not lines[permanent_end].strip():
                        permanent_end += 1
                    break
                tokens = []
                while len(tokens) < count and permanent_end < end_idx:
                    line = lines[permanent_end].rstrip("\r\n")
                    tokens.extend(
                        line[offset : offset + 8].strip()
                        for offset in range(0, len(line), 8)
                    )
                    permanent_end += 1
                if len(tokens) != count or any(
                    token not in ("T", "F") for token in tokens
                ):
                    raise ValueError(
                        "Permanent ineffective flags must contain one T/F per row"
                    )
                flags = [token == "T" for token in tokens]
                break
        return frame, fmt_flag, flags, data_end, permanent_idx, permanent_end

    @staticmethod
    @log_call
    def get_ineffective_flow(
        geom_file: str | Path, river: str, reach: str, rs: str
    ) -> tuple[pd.DataFrame | None, int | None, list[bool] | None]:
        """Read normal left/right or multiple-block ineffective flow areas.

        The returned tuple is ``(DataFrame, format_flag, permanent_flags)``.
        Columns remain ``left_station``, ``right_station`` and ``elevation``.
        Multiple blocks (flag -1) contain explicit interval endpoints. Native
        normal format (flag 0) retains two rows in left/right order: the left
        activation station is ``right_station`` in row 0, and the right
        activation station is ``left_station`` in row 1. The unbounded outer
        endpoint is NaN or a native zero placeholder. An undefined side has
        NaN activation station and elevation, retaining its outer placeholder.
        Blanks and zero placeholders must be retained when writing; no
        cross-section extents are inferred.

        Parameters:
            geom_file: Path to HEC-RAS geometry file.
            river: Exact river name.
            reach: Exact reach name.
            rs: Exact river station.

        Returns:
            DataFrame, native format flag (0 or -1), and one permanent bool per
            row. Returns ``(None, None, None)`` when there is no ineff record.
            Passing all three results to ``set_ineffective_flow`` without edits
            preserves the geometry file byte for byte.

        Raises:
            FileNotFoundError: Geometry file does not exist.
            ValueError: Cross section missing or malformed ineffective data.
        """
        geom_file = Path(geom_file)
        with geom_file.open(
            "r", encoding="utf-8", errors="surrogateescape", newline=""
        ) as stream:
            lines = stream.readlines()
        xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
        if xs_idx is None:
            raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")
        end_idx = GeomCrossSection._find_xs_section_end(lines, xs_idx)
        for header_idx in range(xs_idx, end_idx):
            if lines[header_idx].startswith("#XS Ineff="):
                frame, fmt_flag, flags, *_ = GeomCrossSection._read_ineffective_block(
                    lines, header_idx, end_idx
                )
                logger.info(
                    f"Read {len(frame)} ineffective flow rows for {river}/{reach}/RS {rs}"
                )
                return frame, fmt_flag, flags
        return None, None, None

    @staticmethod
    @log_call
    def set_ineffective_flow(
        geom_file: str | Path,
        river: str,
        reach: str,
        rs: str,
        ineff_df: pd.DataFrame,
        fmt_flag: int | None = 0,
        permanent_flags: list[bool] | None = None,
    ) -> None:
        """Write normal L/R or multiple-block ineffective flow areas.

        Parameters:
            geom_file: Path to HEC-RAS geometry file.
            river: Exact river name.
            reach: Exact reach name.
            rs: Exact river station.
            ineff_df: Columns ``left_station``, ``right_station``, ``elevation``.
                Native normal rows retain NaN outer endpoints and undefined
                sides as documented by ``get_ineffective_flow``.
            fmt_flag: Native flag (0 or -1), or None to preserve the original.
            permanent_flags: One bool per row; omitted means all False.

        Passing the unchanged reader results performs no write, preserving all
        bytes, whitespace, numeric precision and line endings. Actual edits
        create a .bak backup and use native CRLF serialization. A permanent-only
        edit retains the numeric record verbatim. Changing the block count
        replaces only its records, preserving subsequent cross-section data.

        Creating a record: when the cross section has no ``#XS Ineff=`` block,
        one is created in the layout HEC-RAS writes -- the header
        (``#XS Ineff= 2 , 0`` or ``#XS Ineff= 1 ,-1``), the 8-character
        fixed-width ``left right elevation`` triplets, then ``Permanent Ineff=``
        with one right-aligned ``T``/``F`` per row. The block is inserted
        directly after the ``#Mann=`` data (after a ``Levee=`` line when one
        follows the Manning's data), which places it before ``Bank Sta=``.
        Every other line of the file is unchanged.

        - Normal mode (``fmt_flag=0``) requires exactly two rows: row 0 is the
          left area (``right_station`` = left activation station) and row 1 the
          right area (``left_station`` = right activation station). Use NaN (or
          0) for the unbounded outer endpoint and NaN station plus elevation for
          an undefined side.
        - Blocked mode (``fmt_flag=-1``) takes one row per block with finite
          ``left_station < right_station`` and an elevation; blocks must be in
          ascending, non-overlapping station order.
        - ``fmt_flag=None`` creates a normal-mode record.
        - An empty DataFrame does not create a record (no write).

        Raises:
            FileNotFoundError: Geometry file does not exist.
            ValueError: Missing cross section, invalid fields or flags.
                Validation completes before backup creation or mutation.

        Example:
            >>> blocks = pd.DataFrame({
            ...     "left_station": [0.0, 900.0],
            ...     "right_station": [300.0, 1200.0],
            ...     "elevation": [952.5, 951.0],
            ... })
            >>> GeomCrossSection.set_ineffective_flow(
            ...     "Muncie.g01", "White", "Muncie", "15696.24", blocks,
            ...     fmt_flag=-1, permanent_flags=[False, True],
            ... )
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        with geom_file.open(
            "r", encoding="utf-8", errors="surrogateescape", newline=""
        ) as stream:
            lines = stream.readlines()
        columns = ["left_station", "right_station", "elevation"]
        if not all(column in ineff_df.columns for column in columns):
            raise ValueError(f"Ineffective flow DataFrame requires columns {columns}")
        array = ineff_df[columns].to_numpy(dtype=float)
        count = len(array)
        if permanent_flags is None:
            permanent_flags = [False] * count
        if len(permanent_flags) != count or any(
            not isinstance(flag, (bool, np.bool_)) for flag in permanent_flags
        ):
            raise ValueError("Permanent ineffective flags require one bool per row")
        permanent_flags = list(permanent_flags)
        xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
        if xs_idx is None:
            raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")
        end_idx = GeomCrossSection._find_xs_section_end(lines, xs_idx)
        for header_idx in range(xs_idx, end_idx):
            if not lines[header_idx].startswith("#XS Ineff="):
                continue
            old_frame, old_fmt, old_flags, data_end, permanent_idx, permanent_end = (
                GeomCrossSection._read_ineffective_block(lines, header_idx, end_idx)
            )
            write_fmt = old_fmt if fmt_flag is None else fmt_flag
            GeomCrossSection._validate_ineffective_values(array, write_fmt)
            same_values = np.array_equal(array, old_frame.to_numpy(), equal_nan=True)
            if same_values and write_fmt == old_fmt and permanent_flags == old_flags:
                return

            # Prepare all replacements before any destructive operation.
            replacements = []
            if not same_values:
                data_lines = GeomCrossSection._format_ineffective_data_lines(array)
                replacements.append((header_idx + 1, data_end, data_lines))
            if count != len(old_frame) or write_fmt != old_fmt:
                replacements.append(
                    (
                        header_idx,
                        header_idx + 1,
                        [GeomCrossSection._ineffective_header_line(count, write_fmt)],
                    )
                )
            if permanent_flags != old_flags or count != len(old_frame):
                flag_line = GeomCrossSection._ineffective_flag_line(permanent_flags)
                if permanent_idx is None:
                    replacements.append(
                        (data_end, data_end, ["Permanent Ineff=\n", flag_line])
                    )
                else:
                    replacements.append((permanent_idx + 1, permanent_end, [flag_line]))
            for start_idx, stop_idx, replacement in sorted(replacements, reverse=True):
                lines[start_idx:stop_idx] = replacement
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")
            _write_ras_text(
                geom_file, "".join(lines), encoding="utf-8", errors="surrogateescape"
            )
            logger.info(
                f"Updated ineffective flow for {river}/{reach}/RS {rs}: {count} rows written"
            )
            return

        # No record exists: create one in the native HEC-RAS layout.
        write_fmt = 0 if fmt_flag is None else fmt_flag
        GeomCrossSection._validate_new_ineffective_values(array, write_fmt)
        if count == 0:
            logger.info(
                f"No ineffective flow rows supplied for {river}/{reach}/RS {rs}; "
                "no record created"
            )
            return
        insert_idx = GeomCrossSection._ineffective_insert_index(lines, xs_idx)
        block = (
            [GeomCrossSection._ineffective_header_line(count, write_fmt)]
            + GeomCrossSection._format_ineffective_data_lines(array)
            + ["Permanent Ineff=\n", GeomCrossSection._ineffective_flag_line(permanent_flags)]
        )
        lines[insert_idx:insert_idx] = block
        backup_path = GeomParser.create_backup(geom_file)
        logger.debug(f"Created backup: {backup_path}")
        _write_ras_text(
            geom_file, "".join(lines), encoding="utf-8", errors="surrogateescape"
        )
        logger.info(
            f"Created ineffective flow record for {river}/{reach}/RS {rs}: "
            f"{count} rows, format flag {write_fmt}"
        )

    @staticmethod
    def _ineffective_header_line(count: int, fmt_flag: int) -> str:
        """Native header, e.g. ``#XS Ineff= 2 , 0`` or ``#XS Ineff= 1 ,-1``."""
        return f"#XS Ineff= {int(count)} ,{int(fmt_flag):2d} \n"

    @staticmethod
    def _ineffective_flag_line(permanent_flags: Sequence[bool]) -> str:
        """Native ``Permanent Ineff=`` data line: one right-aligned T/F per row."""
        return "".join(f"{'T' if flag else 'F':>8}" for flag in permanent_flags) + "\n"

    @staticmethod
    def _format_native_field(value: float, width: int = 8) -> str:
        """Format a scalar the way HEC-RAS fills a fixed-width geometry field.

        HEC-RAS writes the shortest text that fits: ``210`` not ``210.00``,
        ``81.9``, ``952.5518``, and ``.5`` without a leading zero. Digits are
        dropped only when the value does not otherwise fit the field.
        """
        value = float(value)
        if not math.isfinite(value):
            raise ValueError(f"Fixed-width value must be finite, got {value!r}")

        def _trim(text: str) -> str:
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            if text in ("-0", ""):
                text = "0"
            if text.startswith("0.") and len(text) > 2:
                text = text[1:]
            elif text.startswith("-0.") and len(text) > 3:
                text = "-" + text[2:]
            return text

        text = _trim(repr(value)) if "e" not in repr(value).lower() else ""
        if not text or len(text) > width:
            for decimals in range(width, -1, -1):
                text = _trim(f"{value:.{decimals}f}")
                if len(text) <= width:
                    break
        if len(text) > width:
            raise ValueError(
                f"Value {value!r} cannot be represented in a {width}-character field"
            )
        return text.rjust(width)

    @staticmethod
    def _format_ineffective_data_lines(array: np.ndarray) -> List[str]:
        """Format ineffective triplets into native 8-character fixed-width lines."""
        fields = []
        for value in np.asarray(array, dtype=float).ravel():
            if np.isnan(value):
                fields.append(" " * 8)
                continue
            try:
                fields.append(GeomCrossSection._format_native_field(value, 8))
            except ValueError as exc:
                raise ValueError(
                    "Ineffective flow value exceeds its 8-character field"
                ) from exc
        return [
            "".join(fields[offset : offset + GeomCrossSection.VALUES_PER_LINE]) + "\n"
            for offset in range(0, len(fields), GeomCrossSection.VALUES_PER_LINE)
        ]

    @staticmethod
    def _validate_new_ineffective_values(array: np.ndarray, fmt_flag: int) -> None:
        """Validate rows for a newly created ineffective record.

        Ordering checks use the values as written: an 8-character field can
        round two distinct endpoints to one value and collapse an interval.
        """
        GeomCrossSection._validate_ineffective_values(array, fmt_flag)
        if len(array) == 0:
            return
        array = np.array(
            [
                [
                    value if np.isnan(value)
                    else float(GeomCrossSection._format_native_field(value))
                    for value in row
                ]
                for row in array
            ],
            dtype=float,
        )
        if fmt_flag == 0:
            if array.shape != (2, 3):
                raise ValueError(
                    "Normal ineffective flow (fmt_flag=0) requires exactly two rows: "
                    "the left area (row 0) and the right area (row 1)"
                )
            left_sta, left_elev = array[0, 1], array[0, 2]
            right_sta, right_elev = array[1, 0], array[1, 2]
            if np.isnan(left_sta) and np.isnan(right_sta):
                raise ValueError("Normal ineffective flow must define at least one side")
            if np.isnan(left_sta) != np.isnan(left_elev) or np.isnan(right_sta) != np.isnan(
                right_elev
            ):
                raise ValueError(
                    "Normal ineffective flow needs a station and elevation per side"
                )
            if (
                not np.isnan(left_sta)
                and not np.isnan(right_sta)
                and left_sta > right_sta
            ):
                raise ValueError(
                    "Left ineffective station must not exceed the right ineffective station"
                )
            return
        if np.isnan(array).any():
            raise ValueError(
                "Blocked ineffective flow (fmt_flag=-1) requires finite values in every row"
            )
        if np.any(array[:, 0] >= array[:, 1]):
            raise ValueError(
                "Each blocked ineffective area needs left_station < right_station"
            )
        if np.any(array[1:, 0] < array[:-1, 1]):
            raise ValueError(
                "Blocked ineffective areas must be in ascending, non-overlapping order"
            )

    @staticmethod
    def _ineffective_insert_index(lines: List[str], xs_idx: int) -> int:
        """Return where HEC-RAS places a new ``#XS Ineff=`` block in one XS.

        Native geometry files place the block directly after the ``#Mann=``
        data, or after a ``Levee=`` line that follows it, and before
        ``Bank Sta=``.
        """
        section_end = GeomCrossSection._find_xs_section_end(lines, xs_idx)
        insert_idx = GeomCrossSection._find_mann_block_end(lines, xs_idx)
        if insert_idx is None:
            for idx in range(xs_idx, section_end):
                if lines[idx].startswith(
                    ("#Block Obstruct=", "Bank Sta=", "XS Rating Curve=", "XS HTab", "Exp/Cntr=")
                ):
                    return idx
            return section_end
        while insert_idx < section_end and lines[insert_idx].startswith("Levee="):
            insert_idx += 1
        return insert_idx

    @staticmethod
    @log_call
    def set_mannings_n(geom_file: Union[str, Path],
                       river: str,
                       reach: str,
                       rs: str,
                       mann_df: pd.DataFrame,
                       format_flag: int = 0,
                       change_flag: int = 0) -> None:
        """
        Write Manning's n data to a cross section.

        Replaces the ``#Mann=`` data block in the geometry file with new
        breakpoint data. Creates a ``.bak`` backup before modifying.

        HEC-RAS enforces a hard limit of 20 Manning's n blocks per cross
        section. Block counts of 21 or more are rejected at compute time
        with a data_errors limit violation (verified empirically on HEC-RAS
        6.6 across multiple example models).

        Parameters:
            geom_file: Path to HEC-RAS geometry file
            river: River name
            reach: Reach name
            rs: River station
            mann_df: DataFrame with 'Station' and 'n_value' columns.
                     Rows define LOB/MC/ROB breakpoints in ascending station order.
                     Maximum 20 rows (see MAX_MANNINGS_N_BLOCKS).
            format_flag: Format flag for ``#Mann=`` header (0 or -1)
            change_flag: Change flag for ``#Mann=`` header

        Raises:
            FileNotFoundError: If geometry file not found
            ValueError: If cross section or ``#Mann=`` block not found,
                        or if mann_df exceeds 20 rows

        Example:
            >>> import pandas as pd
            >>> mann = pd.DataFrame({
            ...     'Station': [18340.0, 19992.13, 20110.0],
            ...     'n_value': [0.08, 0.05, 0.08]
            ... })
            >>> GeomCrossSection.set_mannings_n(
            ...     "model.g01", "Hunting Bayou", "Mainstem", "65919", mann
            ... )
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        count = len(mann_df)
        if count > GeomCrossSection.MAX_MANNINGS_N_BLOCKS:
            raise ValueError(
                f"Manning's n block count ({count}) exceeds HEC-RAS limit of "
                f"{GeomCrossSection.MAX_MANNINGS_N_BLOCKS} per cross section"
            )

        try:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
            if xs_idx is None:
                raise ValueError(f"Cross section not found: {river}/{reach}/RS {rs}")

            end_idx = GeomCrossSection._find_xs_section_end(lines, xs_idx)

            for j in range(xs_idx, end_idx):
                if lines[j].startswith('#Mann='):
                    # Parse existing header to get old count
                    value_str = GeomParser.extract_keyword_value(lines[j], '#Mann')
                    parts = [p.strip() for p in value_str.split(',')]
                    old_count = int(parts[0]) if parts[0] else 0

                    old_data_end = GeomCrossSection._find_mann_data_end(
                        lines,
                        j,
                        end_idx,
                        old_count,
                    )
                    new_data_lines = GeomCrossSection._format_mannings_n_lines(mann_df)
                    new_header = f"#Mann= {count} ,{format_flag} ,{change_flag} \n"

                    modified_lines = (
                        lines[:j]
                        + [new_header]
                        + new_data_lines
                        + lines[old_data_end:]
                    )

                    _write_ras_text(
                        geom_file, "".join(modified_lines), encoding="utf-8"
                    )

                    logger.info(
                        f"Updated Manning's n for {river}/{reach}/RS {rs}: "
                        f"{count} breakpoints written"
                    )
                    return

            raise ValueError(f"#Mann= block not found for {river}/{reach}/RS {rs}")

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing Manning's n: {str(e)}")
            raise IOError(f"Failed to write Manning's n: {str(e)}")

    @staticmethod
    @log_call
    def get_xs_coords(geom_file: Union[str, Path],
                     river: Optional[str] = None,
                     reach: Optional[str] = None,
                     rs: Optional[str] = None,
                     ras_object=None) -> pd.DataFrame:
        """
        Extract XYZ coordinates for cross sections from plain text geometry file.

        Combines GIS cut line geometry with station-elevation data to produce
        3D point coordinates along each cross section. This is the plain text
        equivalent of HdfXsec.get_cross_sections() for extracting XYZ points
        without requiring geometry HDF files.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file (.g##)
            river (Optional[str]): Filter by specific river name. If None, returns all rivers.
            reach (Optional[str]): Filter by specific reach name. If None, returns all reaches.
            rs (Optional[str]): Filter by specific river station. If None, returns all stations.
            ras_object (RasPrj, optional): Optional RasPrj instance for multi-project workflows (unused, for API consistency)

        Returns:
            pd.DataFrame: DataFrame with columns:
                - river (str): River name
                - reach (str): Reach name
                - RS (str): River station
                - station (float): Station along cross section (from left bank)
                - x (float): X coordinate
                - y (float): Y coordinate
                - z (float): Elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ImportError: If geopandas or shapely are not installed
            ValueError: If no cross sections found matching filters

        Example:
            >>> # Extract XYZ for all cross sections
            >>> xyz = GeomCrossSection.get_xs_coords("model.g01")
            >>> print(f"Extracted {len(xyz)} total points")
            >>>
            >>> # Filter by river/reach
            >>> xyz_reach = GeomCrossSection.get_xs_coords("model.g01", river="Main River", reach="Upper")
            >>>
            >>> # Export to shapefile (LineStrings)
            >>> import geopandas as gpd
            >>> from shapely.geometry import LineString
            >>> xs_lines = []
            >>> for (r, rc, rs), group in xyz.groupby(['river', 'reach', 'RS']):
            ...     coords = list(zip(group['x'], group['y'], group['z']))
            ...     xs_lines.append({'river': r, 'reach': rc, 'RS': rs, 'geometry': LineString(coords)})
            >>> gdf = gpd.GeoDataFrame(xs_lines, crs="EPSG:26915")
            >>> gdf.to_file("cross_sections.shp")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        logger.info(f"Extracting XYZ coordinates from: {geom_file}")

        # Get GIS cut line geometries
        try:
            from shapely.geometry import LineString
        except ImportError:
            raise ImportError(
                "shapely is required for get_xs_coords(). "
                "Install with: pip install shapely"
            )

        cut_lines = GeomParser.get_xs_cut_lines(geom_file, ras_object=ras_object)

        if len(cut_lines) == 0:
            raise ValueError(f"No cross sections with GIS cut lines found in {geom_file}")

        # Apply filters
        if river:
            cut_lines = cut_lines[cut_lines['river'] == river]
        if reach:
            cut_lines = cut_lines[cut_lines['reach'] == reach]
        if rs:
            cut_lines = cut_lines[cut_lines['station'] == rs]

        if len(cut_lines) == 0:
            filter_desc = []
            if river:
                filter_desc.append(f"river='{river}'")
            if reach:
                filter_desc.append(f"reach='{reach}'")
            if rs:
                filter_desc.append(f"RS='{rs}'")
            raise ValueError(f"No cross sections found matching: {', '.join(filter_desc)}")

        logger.info(f"Processing {len(cut_lines)} cross sections")

        all_coords = []

        for idx, xs_row in cut_lines.iterrows():
            # Get station-elevation data
            try:
                sta_elev = GeomCrossSection.get_station_elevation(
                    geom_file,
                    xs_row['river'],
                    xs_row['reach'],
                    xs_row['station']
                )
            except ValueError as e:
                logger.warning(
                    f"Could not get station/elevation for "
                    f"{xs_row['river']}/{xs_row['reach']}/{xs_row['station']}: {e}"
                )
                continue

            if len(sta_elev) == 0:
                logger.warning(
                    f"Empty station/elevation data for "
                    f"{xs_row['river']}/{xs_row['reach']}/{xs_row['station']}"
                )
                continue

            # Get cut line geometry
            cut_line = xs_row['geometry']

            # Interpolate XY coordinates along cut line
            # Assumes stations increase from left to right (0 to max)
            max_station = sta_elev['Station'].max()
            min_station = sta_elev['Station'].min()

            # Handle edge case where all stations are the same
            if max_station == min_station:
                logger.warning(
                    f"All stations equal for {xs_row['river']}/{xs_row['reach']}/{xs_row['station']}, "
                    f"using cut line midpoint"
                )
                mid_pt = cut_line.interpolate(0.5, normalized=True)
                for _, pt in sta_elev.iterrows():
                    all_coords.append({
                        'river': xs_row['river'],
                        'reach': xs_row['reach'],
                        'RS': xs_row['station'],  # River Station (from cut_lines 'station' column)
                        'station': pt['Station'],  # Station along cross section (from sta/elev data)
                        'x': mid_pt.x,
                        'y': mid_pt.y,
                        'z': pt['Elevation']
                    })
                continue

            # Interpolate each point along the cut line
            for _, pt in sta_elev.iterrows():
                station = pt['Station']
                elevation = pt['Elevation']

                # Normalize station to [0, 1] range
                # Assumes cut line goes from left (station=min) to right (station=max)
                normalized_pos = (station - min_station) / (max_station - min_station)

                # Interpolate point along cut line
                interp_point = cut_line.interpolate(normalized_pos, normalized=True)

                all_coords.append({
                    'river': xs_row['river'],
                    'reach': xs_row['reach'],
                    'RS': xs_row['station'],  # River Station (from cut_lines 'station' column)
                    'station': station,  # Station along cross section (from sta/elev data)
                    'x': interp_point.x,
                    'y': interp_point.y,
                    'z': elevation
                })

        logger.info(f"Extracted {len(all_coords)} XYZ points from {len(cut_lines)} cross sections")

        return pd.DataFrame(all_coords)

    @staticmethod
    @log_call
    def get_xs_htab_params(geom_file: Union[str, Path],
                           river: str,
                           reach: str,
                           rs: str) -> dict:
        """
        Read cross section HTAB (hydraulic table) parameters from geometry file.

        HTAB parameters control how HEC-RAS pre-computes hydraulic properties
        (area, conveyance, storage) as a function of elevation. These tables are
        used during unsteady flow simulations for fast lookup via interpolation.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file (.g##)
            river (str): River name (case-sensitive)
            reach (str): Reach name (case-sensitive)
            rs (str): River station (as string, e.g., "5280")

        Returns:
            dict with keys:
                - 'starting_el' (float or None): Starting elevation for HTAB
                - 'increment' (float or None): Elevation increment between points
                - 'num_points' (int or None): Number of points in HTAB
                - 'invert' (float): Lowest elevation in cross section
                - 'top' (float): Highest elevation in cross section
                - 'has_htab_lines' (bool): True if explicit HTAB lines found in file

        Notes:
            - Handles two geometry file formats:
                1. Combined format: "XS HTab Starting El and Incr=val1,val2, val3"
                2. Separate format: "HTAB Starting El and Incr=" and "HTAB Number of Points="
            - If HTAB lines are not present, starting_el/increment/num_points will be None
                (HEC-RAS uses defaults: starting=invert+0.5-1.0, increment=1.0, points~20)
            - invert/top are always computed from station-elevation data

        Example:
            >>> params = GeomCrossSection.get_xs_htab_params(
            ...     "Muncie.g01", "White", "Muncie", "15696.24"
            ... )
            >>> print(f"Starting El: {params['starting_el']}")
            >>> print(f"Increment: {params['increment']}")
            >>> print(f"Num Points: {params['num_points']}")
            >>> print(f"Invert: {params['invert']}, Top: {params['top']}")
            >>> if not params['has_htab_lines']:
            ...     print("No HTAB lines - using HEC-RAS defaults")
        """
        import re
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Regex patterns for both HTAB formats
        # Format 1 (combined): XS HTab Starting El and Incr=937.99,0.5, 100
        XS_HTAB_COMBINED_PATTERN = re.compile(
            r'^XS HTab Starting El and Incr=\s*([\d.+-]+)\s*,\s*([\d.+-]+)\s*,\s*(\d+)\s*$'
        )

        # Format 2 (separate lines):
        # HTAB Starting El and Incr=     580.0,      0.5
        # HTAB Number of Points= 100
        HTAB_START_PATTERN = re.compile(
            r'^HTAB Starting El and Incr=\s*([\d.+-]+)\s*,\s*([\d.+-]+)\s*$'
        )
        HTAB_POINTS_PATTERN = re.compile(
            r'^HTAB Number of Points=\s*(\d+)\s*$'
        )

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section using helper
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(
                    f"Cross section not found: {river}/{reach}/RS {rs} in {geom_file.name}"
                )

            # Initialize result dict
            params = {
                'starting_el': None,
                'increment': None,
                'num_points': None,
                'invert': None,
                'top': None,
                'has_htab_lines': False
            }

            # Search forward from XS start
            # Need extended range because "XS HTab" combined format appears AFTER
            # station-elevation data, which can be 100+ lines for large XS
            max_search_range = 200  # Extended range for combined HTAB format
            for i in range(xs_idx, min(xs_idx + max_search_range, len(lines))):
                line = lines[i].rstrip('\n\r')

                # Stop at next XS or structure
                if line.startswith("River Reach=") and i > xs_idx + 5:
                    break
                if line.startswith("Type RM Length L Ch R =") and i > xs_idx + 5:
                    break

                # Try Format 1: Combined line (XS HTab Starting El and Incr=val1,val2, val3)
                match = XS_HTAB_COMBINED_PATTERN.match(line)
                if match:
                    params['starting_el'] = float(match.group(1))
                    params['increment'] = float(match.group(2))
                    params['num_points'] = int(match.group(3))
                    params['has_htab_lines'] = True
                    logger.debug(
                        f"Found combined HTAB format at line {i}: "
                        f"starting_el={params['starting_el']}, "
                        f"increment={params['increment']}, "
                        f"num_points={params['num_points']}"
                    )
                    continue

                # Try Format 2a: HTAB Starting El and Incr
                match = HTAB_START_PATTERN.match(line)
                if match:
                    params['starting_el'] = float(match.group(1))
                    params['increment'] = float(match.group(2))
                    params['has_htab_lines'] = True
                    logger.debug(
                        f"Found separate HTAB starting el at line {i}: "
                        f"starting_el={params['starting_el']}, increment={params['increment']}"
                    )
                    continue

                # Try Format 2b: HTAB Number of Points
                match = HTAB_POINTS_PATTERN.match(line)
                if match:
                    params['num_points'] = int(match.group(1))
                    params['has_htab_lines'] = True
                    logger.debug(f"Found separate HTAB num points at line {i}: {params['num_points']}")

            # Get invert/top from station-elevation data
            try:
                sta_elev_df = GeomCrossSection.get_station_elevation(
                    geom_file, river, reach, rs
                )
                if sta_elev_df is not None and len(sta_elev_df) > 0:
                    params['invert'] = float(sta_elev_df['Elevation'].min())
                    params['top'] = float(sta_elev_df['Elevation'].max())
                    logger.debug(f"Computed invert={params['invert']}, top={params['top']}")
            except Exception as e:
                logger.warning(f"Could not extract station-elevation data: {e}")
                # Continue without invert/top - they'll remain None

            logger.debug(
                f"Extracted HTAB params for {river}/{reach}/RS {rs}: "
                f"has_htab_lines={params['has_htab_lines']}, "
                f"starting_el={params['starting_el']}, "
                f"increment={params['increment']}, "
                f"num_points={params['num_points']}"
            )

            return params

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading XS HTAB params: {str(e)}")
            raise IOError(f"Failed to read XS HTAB params: {str(e)}")

    @staticmethod
    @log_call
    def set_xs_htab_params(geom_file: Union[str, Path],
                           river: str,
                           reach: str,
                           rs: str,
                           starting_el: Optional[Union[float, str]] = None,
                           increment: Optional[float] = None,
                           num_points: Optional[int] = None) -> None:
        """
        Set cross section HTAB (hydraulic table) parameters in geometry file.

        This method modifies the HTAB parameters for a specific cross section,
        either replacing existing values or inserting new HTAB lines if they
        don't exist.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file (.g##)
            river (str): River name (case-sensitive)
            reach (str): Reach name (case-sensitive)
            rs (str): River station (as string, e.g., "5280")
            starting_el (Optional[Union[float, str]]): Starting elevation:
                - float: Use this elevation value
                - 'invert': Copy the cross section's minimum elevation
                - None: No change (keep existing or HEC-RAS default)
            increment (Optional[float]): Elevation increment (0.1-2.0 typical)
                - None: No change (keep existing or HEC-RAS default)
            num_points (Optional[int]): Number of points (20-500)
                - None: No change (keep existing or HEC-RAS default)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If cross section not found, or parameters invalid
            IOError: If file write fails

        Notes:
            - Only specified parameters are modified
            - If HTAB lines don't exist in the file, they are inserted
            - Geometry file is modified in-place with backup (.bak) created
            - HTAB lines are inserted after "Type RM Length" line, before
                "XS GIS Cut Line" or "#Sta/Elev"

        File Format:
            HTAB Starting El and Incr=     580.0,      0.1
            HTAB Number of Points= 500

        Example:
            >>> # Set optimal HTAB for single XS
            >>> GeomCrossSection.set_xs_htab_params(
            ...     "model.g01", "River", "Reach", "5280",
            ...     starting_el=580.0, increment=0.1, num_points=500
            ... )

            >>> # Copy invert as starting elevation
            >>> GeomCrossSection.set_xs_htab_params(
            ...     "model.g01", "River", "Reach", "5280",
            ...     starting_el='invert', increment=0.1, num_points=500
            ... )

            >>> # Only update increment (keep other values)
            >>> GeomCrossSection.set_xs_htab_params(
            ...     "model.g01", "River", "Reach", "5280",
            ...     increment=0.2
            ... )

        See Also:
            - get_xs_htab_params(): Read current HTAB parameters
            - GeomHtabUtils.validate_xs_htab_params(): Validate parameters
            - GeomHtabUtils.calculate_optimal_xs_htab(): Calculate optimal values
        """
        from .GeomHtabUtils import GeomHtabUtils

        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Get current HTAB params (for defaults and validation)
        current_params = GeomCrossSection.get_xs_htab_params(
            geom_file, river, reach, rs
        )

        # Handle 'invert' as starting_el
        final_starting_el = None
        xs_invert = current_params.get('invert')

        if starting_el is not None:
            if isinstance(starting_el, str) and starting_el.lower() == 'invert':
                if xs_invert is not None:
                    # Round invert UP to 0.01 ft precision to ensure starting_el >= invert
                    final_starting_el = math.ceil(xs_invert * 100) / 100
                    logger.info(
                        f"Using invert elevation as starting_el: {final_starting_el} "
                        f"(rounded up from {xs_invert})"
                    )
                else:
                    raise ValueError(
                        f"Cannot use 'invert' as starting_el: invert elevation "
                        f"not available for {river}/{reach}/RS {rs}"
                    )
            else:
                final_starting_el = float(starting_el)
                # Auto-fix: If starting_el < invert, round up to ensure >= invert
                if xs_invert is not None and final_starting_el < xs_invert:
                    corrected_el = math.ceil(xs_invert * 100) / 100
                    logger.info(
                        f"HTAB starting_el ({final_starting_el}) adjusted to {corrected_el} "
                        f"(>= invert {xs_invert}) for {river}/{reach}/RS {rs}"
                    )
                    final_starting_el = corrected_el

        final_increment = increment
        final_num_points = num_points

        # If no parameters specified, nothing to do
        if final_starting_el is None and final_increment is None and final_num_points is None:
            logger.warning(
                f"No HTAB parameters specified for {river}/{reach}/RS {rs}. "
                "Geometry file unchanged."
            )
            return

        # Build final parameters dict for validation
        # Use current values for any unspecified parameters
        params_to_write = {
            'starting_el': final_starting_el if final_starting_el is not None else current_params.get('starting_el'),
            'increment': final_increment if final_increment is not None else current_params.get('increment'),
            'num_points': final_num_points if final_num_points is not None else current_params.get('num_points')
        }

        # Check if we have enough to write
        # We need at least starting_el and increment for the first line
        # and num_points for the second line
        write_start_incr = params_to_write['starting_el'] is not None and params_to_write['increment'] is not None
        write_num_points = params_to_write['num_points'] is not None

        if not write_start_incr and not write_num_points:
            logger.warning(
                f"Insufficient parameters to write HTAB for {river}/{reach}/RS {rs}. "
                "Need at least (starting_el + increment) or num_points."
            )
            return

        # Validate parameters if we have a complete set
        if all(v is not None for v in params_to_write.values()):
            # Use xs_invert already retrieved above, default to 0 if still None
            validation_invert = xs_invert if xs_invert is not None else 0
            xs_top = current_params.get('top', validation_invert + 100)

            errors, warnings = GeomHtabUtils.validate_xs_htab_params(
                params_to_write, validation_invert, xs_top
            )

            if errors:
                raise ValueError(
                    f"Invalid HTAB parameters for {river}/{reach}/RS {rs}: "
                    f"{'; '.join(errors)}"
                )

            for warning in warnings:
                logger.warning(f"HTAB validation warning: {warning}")

        try:
            # Create backup
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the cross section
            xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)

            if xs_idx is None:
                raise ValueError(
                    f"Cross section not found: {river}/{reach}/RS {rs} in {geom_file.name}"
                )

            # Find existing HTAB lines and insertion point
            # HEC-RAS has TWO possible HTAB formats:
            # 1. Separate format (early in XS block): "HTAB Starting El and Incr=" + "HTAB Number of Points="
            # 2. Combined format (later in XS block): "XS HTab Starting El and Incr=val1,val2, val3"
            htab_start_idx = None       # Line index of "HTAB Starting El and Incr="
            htab_points_idx = None      # Line index of "HTAB Number of Points="
            xs_htab_combined_idx = None # Line index of "XS HTab Starting El and Incr=" (combined format)
            insert_idx = None           # Where to insert if not found

            # Extended search range - XS blocks can be 100+ lines with station/elevation data
            max_search_range = 200

            for i in range(xs_idx, min(xs_idx + max_search_range, len(lines))):
                line = lines[i]

                # Track "Type RM Length" as potential insertion point (insert after it)
                if line.startswith("Type RM Length") and i == xs_idx:
                    insert_idx = i + 1

                # Check for existing HTAB lines - separate format (near top of XS)
                if line.startswith("HTAB Starting El and Incr="):
                    htab_start_idx = i
                    # Also note where to insert num_points if needed
                    if insert_idx is None:
                        insert_idx = i + 1
                elif line.startswith("HTAB Number of Points="):
                    htab_points_idx = i

                # Check for combined format (later in XS, after bank stations)
                if line.startswith("XS HTab Starting El and Incr="):
                    xs_htab_combined_idx = i

                # Track insertion point - should be after Type RM Length, before XS GIS Cut Line
                if line.startswith("XS GIS Cut Line") or line.startswith("#Sta/Elev"):
                    if insert_idx is None:
                        insert_idx = i

                # Stop at next XS or river reach
                if line.startswith("River Reach=") and i > xs_idx + 5:
                    break
                if line.startswith("Type RM Length L Ch R =") and i > xs_idx + 5:
                    break

            # Build the HTAB lines to write
            modified_lines = lines.copy()

            # If combined format exists, we need to update it (it takes precedence in HEC-RAS)
            if xs_htab_combined_idx is not None:
                # Update the combined format line
                combined_line = f"XS HTab Starting El and Incr={params_to_write['starting_el']},{params_to_write['increment']}, {params_to_write['num_points']} \n"
                modified_lines[xs_htab_combined_idx] = combined_line
                logger.debug(f"Updated combined format XS HTab at line {xs_htab_combined_idx}")

                # If separate format lines also exist, update them for consistency
                if write_start_incr and htab_start_idx is not None:
                    htab_start_line = f"HTAB Starting El and Incr={params_to_write['starting_el']:10.1f},{params_to_write['increment']:10.4f}\n"
                    modified_lines[htab_start_idx] = htab_start_line
                    logger.debug(f"Also updated separate format HTAB at line {htab_start_idx}")

                if write_num_points and htab_points_idx is not None:
                    htab_points_line = f"HTAB Number of Points= {params_to_write['num_points']}\n"
                    modified_lines[htab_points_idx] = htab_points_line
                    logger.debug(f"Also updated separate format HTAB points at line {htab_points_idx}")
            else:
                # No combined format - use separate format
                # Handle "HTAB Starting El and Incr=" line
                if write_start_incr:
                    htab_start_line = f"HTAB Starting El and Incr={params_to_write['starting_el']:10.1f},{params_to_write['increment']:10.4f}\n"

                    if htab_start_idx is not None:
                        # Replace existing line
                        modified_lines[htab_start_idx] = htab_start_line
                        logger.debug(f"Replaced HTAB Starting El and Incr at line {htab_start_idx}")
                    else:
                        # Insert new line
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_start_line)
                            # Adjust indices if we inserted before other HTAB line
                            if htab_points_idx is not None and htab_points_idx >= insert_idx:
                                htab_points_idx += 1
                            insert_idx += 1  # Move insertion point for next line
                            logger.debug(f"Inserted HTAB Starting El and Incr at line {insert_idx - 1}")
                        else:
                            raise ValueError(
                                f"Could not find insertion point for HTAB lines in {river}/{reach}/RS {rs}"
                            )

                # Handle "HTAB Number of Points=" line
                if write_num_points:
                    htab_points_line = f"HTAB Number of Points= {params_to_write['num_points']}\n"

                    if htab_points_idx is not None:
                        # Replace existing line
                        modified_lines[htab_points_idx] = htab_points_line
                        logger.debug(f"Replaced HTAB Number of Points at line {htab_points_idx}")
                    else:
                        # Insert new line (after HTAB Starting El and Incr if we just inserted it)
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_points_line)
                            logger.debug(f"Inserted HTAB Number of Points at line {insert_idx}")
                        else:
                            raise ValueError(
                                f"Could not find insertion point for HTAB lines in {river}/{reach}/RS {rs}"
                            )

            # Write modified file
            _write_ras_text(geom_file, "".join(modified_lines), encoding="utf-8")

            logger.info(
                f"Updated HTAB params for {river}/{reach}/RS {rs}: "
                f"starting_el={params_to_write.get('starting_el')}, "
                f"increment={params_to_write.get('increment')}, "
                f"num_points={params_to_write.get('num_points')}"
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing XS HTAB params: {str(e)}")
            # Attempt to restore from backup if write failed
            if backup_path and backup_path.exists():
                logger.info(f"Restoring from backup: {backup_path}")
                import shutil
                shutil.copy2(backup_path, geom_file)
            raise IOError(f"Failed to write XS HTAB params: {str(e)}")

    @staticmethod
    @log_call
    def set_all_xs_htab_params(geom_file: Union[str, Path],
                                starting_el: Union[float, str] = 'invert',
                                increment: float = 0.1,
                                num_points: int = 500,
                                create_backup: bool = True) -> dict:
        """
        Set HTAB parameters for ALL cross sections in geometry file.

        This method efficiently updates HTAB parameters for every cross section
        in a single file read/write cycle. It's optimized for batch operations
        on geometry files with many cross sections.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file (.g##)
            starting_el (Union[float, str]): Starting elevation for all XS:
                - float: Use this elevation for all cross sections
                - 'invert': Copy each XS's invert (minimum elevation) - RECOMMENDED
            increment (float): Elevation increment for all XS (default 0.1)
                              Typical values: 0.1-0.2 ft for fine resolution
            num_points (int): Number of points for all XS (default 500)
                             HEC-RAS maximum is 500
            create_backup (bool): Create .bak file before modifying (default True)

        Returns:
            dict: Summary of modifications with keys:
                - 'modified' (int): Number of cross sections successfully modified
                - 'skipped' (int): Number of cross sections skipped (no valid data)
                - 'backup' (Path or None): Path to backup file, or None if no backup
                - 'xs_details' (List[dict]): Per-XS details with river/reach/rs/starting_el

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If invalid parameters (increment <= 0, num_points out of range)
            IOError: If file write fails

        Notes:
            - Processes all cross sections in a SINGLE file read/write cycle
            - Much more efficient than calling set_xs_htab_params() in a loop
            - When starting_el='invert', each XS gets its own invert elevation
            - Uses safe_write_geometry() for atomic write with backup
            - Handles both HTAB formats: separate lines and combined "XS HTab" format

        Performance:
            - Target: <5 seconds for 100 cross sections
            - Single file read, single file write

        Example:
            >>> # Set optimal HTAB for all XS (recommended settings)
            >>> result = GeomCrossSection.set_all_xs_htab_params(
            ...     "model.g01",
            ...     starting_el='invert',  # Copy each XS's invert
            ...     increment=0.1,
            ...     num_points=500
            ... )
            >>> print(f"Modified {result['modified']} cross sections")
            >>> print(f"Backup at: {result['backup']}")

            >>> # Set fixed starting elevation for all XS
            >>> result = GeomCrossSection.set_all_xs_htab_params(
            ...     "model.g01",
            ...     starting_el=580.0,  # Same starting el for all
            ...     increment=0.2,
            ...     num_points=250
            ... )

        See Also:
            - set_xs_htab_params(): Set HTAB for single XS
            - get_xs_htab_params(): Read current HTAB parameters
            - get_cross_sections(): List all XS in geometry file
        """
        import re
        import time

        start_time = time.time()
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Validate parameters
        if increment <= 0:
            raise ValueError(f"increment ({increment}) must be positive")

        if num_points < 20:
            raise ValueError(f"num_points ({num_points}) must be >= 20 (HEC-RAS minimum)")

        if num_points > 500:
            raise ValueError(f"num_points ({num_points}) must be <= 500 (HEC-RAS maximum)")

        # Regex patterns for both HTAB formats
        # Format 1 (combined): XS HTab Starting El and Incr=937.99,0.5, 100
        XS_HTAB_COMBINED_PATTERN = re.compile(
            r'^XS HTab Starting El and Incr=\s*([\d.+-]+)\s*,\s*([\d.+-]+)\s*,\s*(\d+)\s*$'
        )

        # Format 2 (separate lines):
        # HTAB Starting El and Incr=     580.0,      0.5
        # HTAB Number of Points= 100
        HTAB_START_PATTERN = re.compile(
            r'^HTAB Starting El and Incr='
        )
        HTAB_POINTS_PATTERN = re.compile(
            r'^HTAB Number of Points='
        )

        # XS identifier pattern
        STA_ELEV_PATTERN = re.compile(r'^#Sta/Elev=\s*(\d+)')

        try:
            # Step 1: Read entire file ONCE
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            logger.debug(f"Read {len(lines)} lines from {geom_file.name}")

            # Step 2: Get all cross sections using existing method
            xs_df = GeomCrossSection.get_cross_sections(geom_file)
            # Filter to Type 1 (real cross sections) only - excludes lateral
            # structures (Type 6), bridges, culverts, etc. which lack #Sta/Elev data
            if 'Type' in xs_df.columns:
                xs_df = xs_df[xs_df['Type'] == 1].reset_index(drop=True)
            logger.debug(f"Found {len(xs_df)} cross sections in geometry file")

            if len(xs_df) == 0:
                logger.warning(f"No cross sections found in {geom_file.name}")
                return {
                    'modified': 0,
                    'skipped': 0,
                    'backup': None,
                    'xs_details': []
                }

            # Step 3: Build index of XS locations and compute inverts
            # This avoids re-reading the file for each XS
            xs_info = []
            for _, row in xs_df.iterrows():
                river = row['River']
                reach = row['Reach']
                rs = row['RS']

                # Find XS start index
                xs_idx = GeomCrossSection._find_cross_section(lines, river, reach, rs)
                if xs_idx is None:
                    logger.warning(f"Could not find XS {river}/{reach}/RS {rs} in lines")
                    continue

                # Get station-elevation data to compute invert
                invert = None
                top = None
                for j in range(xs_idx, GeomCrossSection._find_xs_section_end(lines, xs_idx)):
                    match = STA_ELEV_PATTERN.match(lines[j])
                    if match:
                        count = int(match.group(1))
                        # Parse station-elevation data
                        sta_elev_df = GeomCrossSection._parse_paired_data(
                            lines, j + 1, count, 'Station', 'Elevation'
                        )
                        if len(sta_elev_df) > 0:
                            invert = float(sta_elev_df['Elevation'].min())
                            top = float(sta_elev_df['Elevation'].max())
                        break

                xs_info.append({
                    'river': river,
                    'reach': reach,
                    'rs': rs,
                    'line_idx': xs_idx,
                    'invert': invert,
                    'top': top
                })

            logger.debug(f"Indexed {len(xs_info)} cross sections with location data")

            # Step 4: Process all XS and modify lines in place
            modified_count = 0
            skipped_count = 0
            xs_details = []
            modified_lines = lines.copy()

            # Track line offset due to insertions
            line_offset = 0

            for xs in xs_info:
                river = xs['river']
                reach = xs['reach']
                rs = xs['rs']
                xs_idx = xs['line_idx'] + line_offset
                xs_invert = xs['invert']
                xs_top = xs['top']

                # Determine starting elevation for this XS
                if isinstance(starting_el, str) and starting_el.lower() == 'invert':
                    if xs_invert is None:
                        logger.warning(
                            f"Cannot use 'invert' for {river}/{reach}/RS {rs}: "
                            "invert not available. Skipping."
                        )
                        skipped_count += 1
                        continue
                    # Round invert UP to 0.01 ft precision to ensure starting_el >= invert
                    final_starting_el = math.ceil(xs_invert * 100) / 100
                else:
                    final_starting_el = float(starting_el)
                    # Auto-fix: If starting_el < invert, round up to ensure >= invert
                    if xs_invert is not None and final_starting_el < xs_invert:
                        corrected_el = math.ceil(xs_invert * 100) / 100
                        logger.info(
                            f"HTAB starting_el ({final_starting_el}) adjusted to {corrected_el} "
                            f"(>= invert {xs_invert}) for {river}/{reach}/RS {rs}"
                        )
                        final_starting_el = corrected_el

                # Find HTAB lines for this XS
                htab_start_idx = None
                htab_points_idx = None
                xs_htab_combined_idx = None
                insert_idx = None

                # Extended search range
                max_search = min(xs_idx + 200, len(modified_lines))

                for i in range(xs_idx, max_search):
                    line = modified_lines[i]

                    # Track insertion point after "Type RM Length"
                    if line.startswith("Type RM Length") and i == xs_idx:
                        insert_idx = i + 1

                    # Check for existing HTAB lines
                    if HTAB_START_PATTERN.match(line):
                        htab_start_idx = i
                        if insert_idx is None:
                            insert_idx = i + 1

                    if HTAB_POINTS_PATTERN.match(line):
                        htab_points_idx = i

                    if XS_HTAB_COMBINED_PATTERN.match(line):
                        xs_htab_combined_idx = i

                    # Track insertion point before XS GIS Cut Line
                    if line.startswith("XS GIS Cut Line") or line.startswith("#Sta/Elev"):
                        if insert_idx is None:
                            insert_idx = i

                    # Stop at next XS
                    if line.startswith("River Reach=") and i > xs_idx + 5:
                        break
                    if line.startswith("Type RM Length L Ch R =") and i > xs_idx + 5:
                        break

                # Build HTAB lines to write
                htab_start_line = f"HTAB Starting El and Incr={final_starting_el:10.1f},{increment:10.4f}\n"
                htab_points_line = f"HTAB Number of Points= {num_points}\n"

                lines_added = 0

                # Handle combined format (takes precedence)
                if xs_htab_combined_idx is not None:
                    combined_line = f"XS HTab Starting El and Incr={final_starting_el},{increment}, {num_points} \n"
                    modified_lines[xs_htab_combined_idx] = combined_line

                    # Also update separate format if exists
                    if htab_start_idx is not None:
                        modified_lines[htab_start_idx] = htab_start_line
                    if htab_points_idx is not None:
                        modified_lines[htab_points_idx] = htab_points_line

                else:
                    # Use separate format
                    # Handle HTAB Starting El and Incr
                    if htab_start_idx is not None:
                        modified_lines[htab_start_idx] = htab_start_line
                    else:
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_start_line)
                            lines_added += 1
                            # Adjust indices for subsequent operations
                            if htab_points_idx is not None and htab_points_idx >= insert_idx:
                                htab_points_idx += 1
                            insert_idx += 1
                        else:
                            logger.warning(f"Could not find insertion point for {river}/{reach}/RS {rs}")
                            skipped_count += 1
                            continue

                    # Handle HTAB Number of Points
                    if htab_points_idx is not None:
                        modified_lines[htab_points_idx] = htab_points_line
                    else:
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_points_line)
                            lines_added += 1

                # Update line offset for subsequent XS
                line_offset += lines_added

                modified_count += 1
                xs_details.append({
                    'river': river,
                    'reach': reach,
                    'rs': rs,
                    'starting_el': final_starting_el,
                    'increment': increment,
                    'num_points': num_points
                })

            # Step 5: Write file ONCE using safe_write_geometry
            if modified_count > 0:
                backup_path = GeomParser.safe_write_geometry(
                    geom_file,
                    modified_lines,
                    create_backup=create_backup
                )
            else:
                backup_path = None
                logger.warning("No cross sections modified - file unchanged")

            elapsed_time = time.time() - start_time

            result = {
                'modified': modified_count,
                'skipped': skipped_count,
                'backup': backup_path,
                'xs_details': xs_details
            }

            logger.info(
                f"set_all_xs_htab_params complete: {modified_count} modified, "
                f"{skipped_count} skipped, {elapsed_time:.2f} seconds"
            )

            return result

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error in set_all_xs_htab_params: {str(e)}")
            raise IOError(f"Failed to set all XS HTAB params: {str(e)}")

    @staticmethod
    @log_call
    def optimize_xs_htab_from_results(
        geom_file: Union[str, Path],
        hdf_results_path: Union[str, Path],
        safety_factor: float = 1.3,
        increment: float = 0.1,
        num_points: int = 500,
        create_backup: bool = True
    ) -> dict:
        """
        Optimize cross section HTAB parameters based on existing HEC-RAS results.

        This method reads maximum water surface elevations from HDF results,
        computes optimal HTAB parameters for each cross section using appropriate
        safety factors, and writes the optimized parameters to the geometry file.

        Algorithm:
            1. Get all cross sections from geometry file
            2. Extract maximum WSE for each cross section from HDF results
            3. For each cross section:
               a. Get invert elevation from geometry
               b. Look up max WSE from HDF results
               c. Use GeomHtabUtils.calculate_optimal_xs_htab() to compute parameters
               d. Collect modification for batch write
            4. Write all modifications to geometry file (single write operation)
            5. Return summary statistics

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file (.g##)
            hdf_results_path (Union[str, Path]): Path to plan HDF file with results
            safety_factor (float): Multiplier on max depth to provide buffer (default 1.3 = 30%)
                                   Recommended: 1.2-1.5 for typical floods, 2.0 for dam break
            increment (float): Maximum elevation increment in feet (default 0.1)
                              Smaller increments give more accurate interpolation
            num_points (int): Maximum number of points (default 500, HEC-RAS limit)
            create_backup (bool): Whether to create a .bak backup before modification (default True).
                                  Set to False when called from an orchestrator that manages its own backup.

        Returns:
            dict: Summary statistics with keys:
                - 'modified_count' (int): Number of cross sections modified
                - 'total_xs_count' (int): Total number of cross sections in geometry
                - 'skipped_count' (int): Number of XS skipped (no results or errors)
                - 'backup_path' (Path): Path to geometry backup file
                - 'min_increment' (float): Minimum increment used
                - 'max_increment' (float): Maximum increment used
                - 'avg_increment' (float): Average increment used
                - 'modifications' (List[dict]): Details of each modification

        Raises:
            FileNotFoundError: If geometry file or HDF file doesn't exist
            ValueError: If safety_factor < 1.0 or other invalid parameters
            IOError: If file read/write fails

        Example:
            >>> from ras_commander import RasExamples, init_ras_project, RasCmdr
            >>> from ras_commander.geom import GeomCrossSection
            >>>
            >>> # Extract and run example project
            >>> path = RasExamples.extract_project("Muncie", suffix="htab_opt")
            >>> init_ras_project(path, "7.0")
            >>> RasCmdr.compute_plan("01")  # Run to get results
            >>>
            >>> # Optimize HTAB from results
            >>> summary = GeomCrossSection.optimize_xs_htab_from_results(
            ...     path / "Muncie.g01",
            ...     path / "Muncie.p01.hdf",
            ...     safety_factor=1.3,
            ...     increment=0.1,
            ...     num_points=500
            ... )
            >>> print(f"Modified {summary['modified_count']} of {summary['total_xs_count']} XS")
            >>> print(f"Increment range: {summary['min_increment']:.2f} - {summary['max_increment']:.2f}")

        Notes:
            - Creates a single backup before any modifications
            - Cross sections without matching HDF results are skipped
            - Modifications are batched to minimize file I/O
            - Safety factor is applied to depth range (max_wse - invert), not absolute elevation

        See Also:
            - GeomHtabUtils.calculate_optimal_xs_htab(): Core calculation algorithm
            - set_xs_htab_params(): Write HTAB parameters for single XS
            - get_xs_htab_params(): Read current HTAB parameters
        """
        import re
        import time
        from .GeomHtabUtils import GeomHtabUtils
        from ..hdf.HdfResultsXsec import HdfResultsXsec

        start_time = time.time()
        geom_file = Path(geom_file)
        hdf_results_path = Path(hdf_results_path)

        # Validate inputs
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if not hdf_results_path.exists():
            raise FileNotFoundError(f"HDF results file not found: {hdf_results_path}")

        if safety_factor < 1.0:
            raise ValueError(f"safety_factor ({safety_factor}) must be >= 1.0")

        if num_points < GeomHtabUtils.MIN_XS_POINTS or num_points > GeomHtabUtils.MAX_XS_POINTS:
            raise ValueError(
                f"num_points ({num_points}) must be between {GeomHtabUtils.MIN_XS_POINTS} "
                f"and {GeomHtabUtils.MAX_XS_POINTS}"
            )

        if increment <= 0:
            raise ValueError(f"increment ({increment}) must be positive")

        logger.info(
            f"Optimizing XS HTAB from results: geom={geom_file.name}, "
            f"hdf={hdf_results_path.name}, safety={safety_factor}, "
            f"increment={increment}, num_points={num_points}"
        )

        # Step 1: Get all cross sections from geometry file
        xs_df = GeomCrossSection.get_cross_sections(geom_file)
        # Filter to Type 1 (real cross sections) only - excludes lateral
        # structures (Type 6), bridges, culverts, etc. which lack #Sta/Elev data
        if 'Type' in xs_df.columns:
            xs_df = xs_df[xs_df['Type'] == 1].reset_index(drop=True)
        total_xs_count = len(xs_df)

        if total_xs_count == 0:
            logger.warning(f"No cross sections found in {geom_file.name}")
            return {
                'modified_count': 0,
                'total_xs_count': 0,
                'skipped_count': 0,
                'backup_path': None,
                'min_increment': increment,
                'max_increment': increment,
                'avg_increment': increment,
                'modifications': []
            }

        logger.debug(f"Found {total_xs_count} cross sections in geometry file")

        # Step 2: Extract maximum WSE from HDF results
        try:
            xsec_results = HdfResultsXsec.get_xsec_timeseries(hdf_results_path)

            # Build lookup dictionary with multiple key formats
            # The HDF results use format: "River Reach RS" in cross_section names
            # Plus River/Reach/Station as separate coordinate arrays
            max_wse_lookup = {}

            if 'Maximum_Water_Surface' in xsec_results.coords:
                xs_names = xsec_results.coords['cross_section'].values
                rivers = xsec_results.coords['River'].values
                reaches = xsec_results.coords['Reach'].values
                stations = xsec_results.coords['Station'].values
                max_wses = xsec_results.coords['Maximum_Water_Surface'].values

                for idx in range(len(xs_names)):
                    max_wse = float(max_wses[idx])

                    # Store by cross_section name (full string)
                    xs_name = str(xs_names[idx])
                    max_wse_lookup[xs_name] = max_wse

                    # Store by (River, Reach, Station) tuple
                    river = str(rivers[idx])
                    reach = str(reaches[idx])
                    station = str(stations[idx])
                    key = (river, reach, station)
                    max_wse_lookup[key] = max_wse

            logger.debug(f"Extracted max WSE for {len(max_wse_lookup) // 2} cross sections from HDF")

        except Exception as e:
            logger.error(f"Failed to extract cross section results from HDF: {e}")
            raise IOError(f"Failed to read HDF results: {e}")

        # Step 3: Read geometry file once and prepare for modifications
        with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        # Regex patterns for HTAB lines
        HTAB_START_PATTERN = re.compile(r'^HTAB Starting El and Incr=')
        HTAB_POINTS_PATTERN = re.compile(r'^HTAB Number of Points=')
        XS_HTAB_COMBINED_PATTERN = re.compile(
            r'^XS HTab Starting El and Incr=\s*([\d.+-]+)\s*,\s*([\d.+-]+)\s*,\s*(\d+)\s*$'
        )
        STA_ELEV_PATTERN = re.compile(r'^#Sta/Elev=\s*(\d+)')

        # Step 4: Create backup ONCE before any modifications (if requested)
        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        # Step 5: Calculate optimal parameters for each XS and collect modifications
        modifications = []
        skipped_count = 0
        increments_used = []
        modified_lines = lines.copy()
        line_offset = 0

        for _, xs_row in xs_df.iterrows():
            river = xs_row['River']
            reach = xs_row['Reach']
            rs = xs_row['RS']

            # Try multiple lookup key formats
            max_wse = None

            # Try (River, Reach, RS) tuple
            lookup_key = (river, reach, rs)
            max_wse = max_wse_lookup.get(lookup_key)

            if max_wse is None:
                # Try alternate lookup with various string formats
                for key, value in max_wse_lookup.items():
                    if isinstance(key, str):
                        # Key might be "River Reach RS" or other format
                        if river in key and reach in key and rs in key:
                            max_wse = value
                            break

            if max_wse is None:
                logger.debug(f"No HDF results for XS {river}/{reach}/RS {rs}, skipping")
                skipped_count += 1
                continue

            # Find XS in lines and get invert
            xs_idx = GeomCrossSection._find_cross_section(modified_lines, river, reach, rs)
            if xs_idx is None:
                logger.warning(f"XS {river}/{reach}/RS {rs} not found in geometry file, skipping")
                skipped_count += 1
                continue

            # Adjust for any previously inserted lines
            xs_idx_adjusted = xs_idx

            # Get invert from station-elevation data
            invert = None
            for j in range(xs_idx_adjusted, GeomCrossSection._find_xs_section_end(modified_lines, xs_idx_adjusted)):
                match = STA_ELEV_PATTERN.match(modified_lines[j])
                if match:
                    count = int(match.group(1))
                    sta_elev_df = GeomCrossSection._parse_paired_data(
                        modified_lines, j + 1, count, 'Station', 'Elevation'
                    )
                    if len(sta_elev_df) > 0:
                        invert = float(sta_elev_df['Elevation'].min())
                    break

            if invert is None:
                logger.warning(f"Could not determine invert for {river}/{reach}/RS {rs}, skipping")
                skipped_count += 1
                continue

            # Validate max_wse > invert
            if max_wse <= invert:
                logger.warning(
                    f"Max WSE ({max_wse}) <= invert ({invert}) for {river}/{reach}/RS {rs}, skipping"
                )
                skipped_count += 1
                continue

            # Calculate optimal HTAB parameters
            try:
                optimal_params = GeomHtabUtils.calculate_optimal_xs_htab(
                    invert=invert,
                    max_wse=max_wse,
                    safety_factor=safety_factor,
                    target_increment=increment,
                    max_points=num_points
                )

                final_starting_el = optimal_params['starting_el']
                final_increment = optimal_params['increment']
                final_num_points = optimal_params['num_points']

                # Find and update HTAB lines for this XS
                htab_start_idx = None
                htab_points_idx = None
                xs_htab_combined_idx = None
                insert_idx = None

                max_search = min(xs_idx_adjusted + 200, len(modified_lines))

                for i in range(xs_idx_adjusted, max_search):
                    line = modified_lines[i]

                    if line.startswith("Type RM Length") and i == xs_idx_adjusted:
                        insert_idx = i + 1

                    if HTAB_START_PATTERN.match(line):
                        htab_start_idx = i
                        if insert_idx is None:
                            insert_idx = i + 1

                    if HTAB_POINTS_PATTERN.match(line):
                        htab_points_idx = i

                    if XS_HTAB_COMBINED_PATTERN.match(line):
                        xs_htab_combined_idx = i

                    if line.startswith("XS GIS Cut Line") or line.startswith("#Sta/Elev"):
                        if insert_idx is None:
                            insert_idx = i

                    if line.startswith("River Reach=") and i > xs_idx_adjusted + 5:
                        break
                    if line.startswith("Type RM Length L Ch R =") and i > xs_idx_adjusted + 5:
                        break

                # Build HTAB lines
                htab_start_line = f"HTAB Starting El and Incr={final_starting_el:10.1f},{final_increment:10.4f}\n"
                htab_points_line = f"HTAB Number of Points= {final_num_points}\n"

                lines_added = 0

                # Handle combined format
                if xs_htab_combined_idx is not None:
                    combined_line = f"XS HTab Starting El and Incr={final_starting_el},{final_increment}, {final_num_points} \n"
                    modified_lines[xs_htab_combined_idx] = combined_line

                    if htab_start_idx is not None:
                        modified_lines[htab_start_idx] = htab_start_line
                    if htab_points_idx is not None:
                        modified_lines[htab_points_idx] = htab_points_line

                else:
                    # Use separate format
                    if htab_start_idx is not None:
                        modified_lines[htab_start_idx] = htab_start_line
                    else:
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_start_line)
                            lines_added += 1
                            if htab_points_idx is not None and htab_points_idx >= insert_idx:
                                htab_points_idx += 1
                            insert_idx += 1

                    if htab_points_idx is not None:
                        modified_lines[htab_points_idx] = htab_points_line
                    else:
                        if insert_idx is not None:
                            modified_lines.insert(insert_idx, htab_points_line)
                            lines_added += 1

                line_offset += lines_added

                modifications.append({
                    'river': river,
                    'reach': reach,
                    'rs': rs,
                    'invert': invert,
                    'max_wse': max_wse,
                    'starting_el': final_starting_el,
                    'increment': final_increment,
                    'num_points': final_num_points,
                    'actual_max_el': optimal_params['actual_max_el'],
                    'target_max_el': optimal_params['target_max_el']
                })

                increments_used.append(final_increment)

            except Exception as e:
                logger.warning(f"Error calculating optimal params for {river}/{reach}/RS {rs}: {e}")
                skipped_count += 1
                continue

        logger.debug(
            f"Calculated optimal HTAB for {len(modifications)} cross sections, "
            f"skipped {skipped_count}"
        )

        # Step 6: Write all modifications to geometry file
        if modifications:
            try:
                _write_ras_text(geom_file, "".join(modified_lines), encoding="utf-8")

                logger.debug(f"Wrote {len(modifications)} HTAB modifications to {geom_file.name}")

            except Exception as e:
                logger.error(f"Error writing modifications: {e}")
                # Restore from backup
                if backup_path and backup_path.exists():
                    import shutil
                    logger.info(f"Restoring from backup: {backup_path}")
                    shutil.copy2(backup_path, geom_file)
                raise IOError(f"Failed to write HTAB modifications: {e}")

        # Calculate summary statistics
        if increments_used:
            min_increment = min(increments_used)
            max_increment = max(increments_used)
            avg_increment = sum(increments_used) / len(increments_used)
        else:
            min_increment = max_increment = avg_increment = increment

        elapsed_time = time.time() - start_time

        summary = {
            'modified_count': len(modifications),
            'total_xs_count': total_xs_count,
            'skipped_count': skipped_count,
            'backup_path': backup_path,
            'min_increment': round(min_increment, 4),
            'max_increment': round(max_increment, 4),
            'avg_increment': round(avg_increment, 4),
            'modifications': modifications,
            'elapsed_time': round(elapsed_time, 2)
        }

        logger.info(
            f"HTAB optimization complete: {summary['modified_count']} of {summary['total_xs_count']} "
            f"XS modified, increment range {summary['min_increment']}-{summary['max_increment']}, "
            f"{elapsed_time:.2f} seconds"
        )

        return summary
